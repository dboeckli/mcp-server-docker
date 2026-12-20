"""System, events and diagnostics MCP tools."""

import json
import subprocess
import time
from datetime import UTC, datetime
from typing import Annotated, Any

import docker
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_server_docker._version import __version__
from mcp_server_docker.helpers import (
    _clamp,
    _decode_cli_output,
    _parse_json_stream,
    _prune_result,
    _run_docker,
)
from mcp_server_docker.models import ListEventsFilters
from mcp_server_docker.redaction import redact_error
from mcp_server_docker.runtime import _SERVER_NAME, AppContext, _client, tool


@tool(
    description="Show Docker disk usage, including reclaimable space",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_system_df(
    verbose: Annotated[
        bool, Field(description="Include detailed per-object usage")
    ] = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "summary": _parse_json_stream(_run_docker("system", "df", "--format", "json"))
    }
    if verbose:
        detail = _run_docker("system", "df", "-v", "--format", "json")
        result["detail"] = json.loads(detail) if detail.strip() else {}
    return result


_STATUS_TIMEOUT_SECONDS = 2.0


@tool(
    description="Prune unused Docker containers, networks, images and build cache",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_system_prune(
    ctx: Context[AppContext],
    all: Annotated[
        bool,
        Field(
            description=(
                "Remove all unused images and build cache, not just dangling ones"
            )
        ),
    ] = True,
    volumes: Annotated[bool, Field(description="Also prune anonymous volumes")] = False,
) -> dict[str, Any]:
    client = _client(ctx)
    parts = {
        "containers": _prune_result(client.containers.prune(), "ContainersDeleted"),
        "networks": _prune_result(client.networks.prune(), "NetworksDeleted"),
        "images": _prune_result(
            client.images.prune(filters={"dangling": not all}), "ImagesDeleted"
        ),
        "build_cache": _prune_result(client.api.prune_builds(all=all), "CachesDeleted"),
    }
    if volumes:
        parts["volumes"] = _prune_result(client.volumes.prune(), "VolumesDeleted")
    total = sum(part["space_reclaimed"] for part in parts.values())
    return {"space_reclaimed": total, **parts}


_EVENTS_WINDOW_LIMITS = (1, 86400)


_EVENTS_LIMIT_LIMITS = (1, 1000)


_EVENTS_TIMEOUT_MARGIN = 10


@tool(
    description=("List recent Docker events for a bounded window, newest first"),
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_events_list(
    window_seconds: Annotated[
        int, Field(description="How far back to look, in seconds (1-86400)")
    ] = 900,
    limit: Annotated[
        int, Field(description="Maximum number of events to return (1-1000)")
    ] = 100,
    filters: Annotated[
        ListEventsFilters | None, Field(description="Filter events")
    ] = None,
) -> dict[str, Any]:
    window = _clamp(window_seconds, _EVENTS_WINDOW_LIMITS)
    maximum = _clamp(limit, _EVENTS_LIMIT_LIMITS)
    # Keep sub-second precision: truncating to the current second drops events
    # from the last partial second, while rounding into the future makes the
    # CLI wait briefly for that future timestamp.
    until = round(time.time(), 6)
    since = round(until - window, 6)
    args = [
        "events",
        "--format",
        "json",
        "--since",
        f"{since:.6f}",
        "--until",
        f"{until:.6f}",
    ]
    for key, values in (
        filters.model_dump(exclude_none=True) if filters else {}
    ).items():
        for value in values:
            args += ["--filter", f"{key}={value}"]

    timed_out = False
    try:
        output = _run_docker(*args, timeout=window + _EVENTS_TIMEOUT_MARGIN)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        partial = exc.output or ""
        output = _decode_cli_output(partial) if isinstance(partial, bytes) else partial

    events = _parse_json_stream(output)
    truncated = len(events) > maximum
    result: dict[str, Any] = {
        "events": events[-maximum:],
        "count": min(len(events), maximum),
        "truncated": truncated or timed_out,
        "since": since,
        "until": until,
    }
    if timed_out:
        result["truncated_reason"] = "timeout"
    return result


_SYSTEM_INFO_KEYS = (
    "ServerVersion",
    "OperatingSystem",
    "OSType",
    "Architecture",
    "KernelVersion",
    "NCPU",
    "MemTotal",
    "Containers",
    "ContainersRunning",
    "ContainersPaused",
    "ContainersStopped",
    "Images",
    "Driver",
    "DriverStatus",
    "Plugins",
    "LoggingDriver",
    "CgroupDriver",
    "CgroupVersion",
    "DockerRootDir",
)


@tool(
    description="Show the Docker server version",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_version(ctx: Context[AppContext]) -> dict[str, Any]:
    return _client(ctx).version()


@tool(
    description="Show curated Docker host and storage-driver diagnostics",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_system_info(ctx: Context[AppContext]) -> dict[str, Any]:
    info = _client(ctx).info()
    return {key: info[key] for key in _SYSTEM_INFO_KEYS if key in info}


def _degraded_docker_status(error: str) -> dict[str, Any]:
    return {"reachable": False, "error": redact_error(error)}


def _probe_docker_daemon(client: docker.DockerClient) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        response = client.api.get(
            f"{client.api.base_url}/version", timeout=_STATUS_TIMEOUT_SECONDS
        )
        if response.status_code != 200:
            return _degraded_docker_status(
                f"docker daemon returned HTTP {response.status_code}"
            )
        version = response.json()
    except (docker.errors.DockerException, OSError, ValueError) as exc:
        return _degraded_docker_status(str(exc))
    if not isinstance(version, dict):
        return _degraded_docker_status(
            "docker daemon returned an unexpected version payload"
        )
    return {
        "reachable": True,
        "version": version.get("Version"),
        "api_version": version.get("ApiVersion"),
        "latency_ms": int((time.perf_counter() - started) * 1000),
    }


@tool(
    description=(
        "Check Docker daemon reachability and report the MCP server, engine and "
        "API versions"
    ),
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_status(ctx: Context[AppContext]) -> dict[str, Any]:
    docker_state = _probe_docker_daemon(_client(ctx))
    return {
        "status": "ok" if docker_state["reachable"] else "degraded",
        "server": {"name": _SERVER_NAME, "version": __version__},
        "docker": docker_state,
        "checked_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
