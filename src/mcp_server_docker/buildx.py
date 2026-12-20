"""Docker Buildx MCP tools."""

import json
import os
import re
import tempfile
from typing import Annotated, Any, Literal

from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_server_docker.helpers import (
    _CLI_ENCODING,
    _bounded_text_result,
    _clamp,
    _parse_json_stream,
    _run_docker,
    _run_docker_captured,
)
from mcp_server_docker.runtime import ToolRuntimeError, tool


@tool(
    description="List Docker Buildx builder instances",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_buildx_list() -> list[dict[str, Any]]:
    return _parse_json_stream(_run_docker("buildx", "ls", "--format", "json"))


def _resolve_builders(builder: str | None) -> list[dict[str, Any]]:
    """Return the requested builder or every builder known to Buildx."""
    if builder is not None:
        return [{"Name": builder, "Current": None}]
    return _parse_json_stream(_run_docker("buildx", "ls", "--format", "json"))


@tool(
    description="Show Docker Buildx cache usage per builder",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_buildx_du(
    builder: Annotated[
        str | None, Field(description="Builder instance to query")
    ] = None,
    verbose: Annotated[
        bool, Field(description="Include individual cache records")
    ] = False,
) -> list[dict[str, Any]]:
    builders = _resolve_builders(builder)
    results: list[dict[str, Any]] = []
    for entry in builders:
        name = entry.get("Name") or entry.get("name")
        result: dict[str, Any] = {
            "builder": name,
            "current": entry.get("Current", entry.get("current")),
        }
        try:
            result.update(
                _parse_du_summary(_run_docker("buildx", "du", "--builder", name))
            )
            if verbose:
                result["records"] = _parse_json_stream(
                    _run_docker("buildx", "du", "--builder", name, "--format", "json")
                )
        except (RuntimeError, ValueError) as exc:
            result["error"] = str(exc)
        results.append(result)
    return results


_DU_FIELDS = ("shared", "private", "reclaimable", "total")


def _parse_du_summary(output: str) -> dict[str, str | None]:
    values: dict[str, str | None] = dict.fromkeys(_DU_FIELDS)
    for line in output.splitlines():
        label, separator, value = line.partition(":")
        key = label.strip().lower()
        if separator and key in values:
            values[key] = value.strip()
    return values


@tool(
    description="Inspect a Docker Buildx builder instance",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_buildx_inspect(
    builder: Annotated[
        str | None, Field(description="Builder instance to inspect")
    ] = None,
) -> dict[str, Any]:
    args = ["buildx", "inspect"]
    if builder is not None:
        args += ["--builder", builder]
    return _bounded_text_result(_run_docker(*args, combine_stderr=True))


@tool(
    description="List Docker Buildx build records",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_buildx_history(
    builder: Annotated[
        str | None, Field(description="Builder instance to query")
    ] = None,
) -> list[dict[str, Any]]:
    args = ["buildx", "history", "ls", "--format", "json"]
    if builder is not None:
        args += ["--builder", builder]
    return _parse_json_stream(_run_docker(*args))


@tool(
    description="Show the logs of a Docker Buildx build record",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_buildx_logs(
    ref: Annotated[str, Field(description="Build record reference or build ID")],
    builder: Annotated[
        str | None, Field(description="Builder instance to query")
    ] = None,
    progress: Annotated[
        Literal["plain", "rawjson", "tty"],
        Field(description="Progress output type"),
    ] = "plain",
) -> dict[str, Any]:
    build_id = ref.rsplit("/", 1)[-1]
    if progress == "tty":
        raise RuntimeError("progress='tty' needs a terminal; use 'plain' or 'rawjson'")
    args = ["buildx", "history", "logs", build_id]
    if builder is not None:
        args += ["--builder", builder]
    args += ["--progress", progress]
    return _bounded_text_result(_run_docker(*args, combine_stderr=True))


@tool(
    description="Create a Docker Buildx builder instance",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_buildx_create(
    name: Annotated[str | None, Field(description="Builder instance name")] = None,
    driver: Annotated[
        str | None, Field(description="Builder driver (e.g. docker-container)")
    ] = None,
    platforms: Annotated[
        list[str] | None, Field(description="Target platforms for the builder")
    ] = None,
    config: Annotated[
        str | None, Field(description="Path to a Buildx builder config file")
    ] = None,
    use: Annotated[
        bool, Field(description="Select the new builder as the current one")
    ] = False,
) -> dict[str, Any]:
    args = ["buildx", "create"]
    if name is not None:
        args += ["--name", name]
    if driver is not None:
        args += ["--driver", driver]
    for platform_value in platforms or []:
        args += ["--platform", platform_value]
    if config is not None:
        args += ["--config", config]
    if use:
        args.append("--use")
    return _bounded_text_result(_run_docker(*args, combine_stderr=True))


@tool(
    description="Set the current Docker Buildx builder",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_buildx_use(
    builder: Annotated[str, Field(description="Builder instance to select")],
) -> dict[str, Any]:
    return _bounded_text_result(
        _run_docker("buildx", "use", builder, combine_stderr=True)
    )


@tool(
    description="Remove a Docker Buildx builder instance",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_buildx_rm(
    builder: Annotated[str, Field(description="Builder instance to remove")],
    force: Annotated[
        bool, Field(description="Remove the builder even if in use")
    ] = False,
) -> dict[str, Any]:
    args = ["buildx", "rm"]
    if force:
        args.append("--force")
    args.append(builder)
    return _bounded_text_result(_run_docker(*args, combine_stderr=True))


_BUILDX_BUILD_TIMEOUT_LIMITS = (1, 3600)


def _read_build_ref(path: str) -> str | None:
    """Read the Buildx build reference from a --metadata-file payload."""
    try:
        with open(path, encoding=_CLI_ENCODING) as handle:
            metadata = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    ref = metadata.get("buildx.build.ref")
    return ref if isinstance(ref, str) and ref else None


def _build_output_tail(output: str) -> str:
    """Format the bounded output tail appended to build failures."""
    tail = _bounded_text_result(output)["output"].strip()
    return tail or "<no output>"


@tool(
    description="Build an image with Docker Buildx",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_buildx_build(
    context: Annotated[str, Field(description="Build context path or URL")],
    dockerfile: Annotated[
        str | None, Field(description="Path to the Dockerfile")
    ] = None,
    tags: Annotated[list[str] | None, Field(description="Image tags")] = None,
    target: Annotated[str | None, Field(description="Target build stage")] = None,
    build_args: Annotated[
        dict[str, str] | None, Field(description="Build arguments")
    ] = None,
    builder: Annotated[str | None, Field(description="Builder instance to use")] = None,
    push: Annotated[bool, Field(description="Push the result to the registry")] = False,
    load: Annotated[
        bool, Field(description="Load the result into the local image store")
    ] = False,
    cache_from: Annotated[
        list[str] | None, Field(description="External cache sources")
    ] = None,
    cache_to: Annotated[
        list[str] | None, Field(description="Cache export destinations")
    ] = None,
    platform: Annotated[list[str] | None, Field(description="Target platforms")] = None,
    no_cache: Annotated[bool, Field(description="Do not use cache")] = False,
    timeout_seconds: Annotated[
        int, Field(description="Maximum build time in seconds (1-3600)")
    ] = 600,
) -> dict[str, Any]:
    if push and load:
        raise RuntimeError("push and load are mutually exclusive")
    if push and not tags:
        raise RuntimeError("push requires at least one tag")
    args = ["buildx", "build", "--progress", "plain"]
    if dockerfile is not None:
        args += ["--file", dockerfile]
    for tag in tags or []:
        args += ["--tag", tag]
    if target is not None:
        args += ["--target", target]
    for key, value in (build_args or {}).items():
        args += ["--build-arg", f"{key}={value}"]
    if builder is not None:
        args += ["--builder", builder]
    if push:
        args.append("--push")
    if load:
        args.append("--load")
    for source in cache_from or []:
        args += ["--cache-from", source]
    for destination in cache_to or []:
        args += ["--cache-to", destination]
    for value in platform or []:
        args += ["--platform", value]
    if no_cache:
        args.append("--no-cache")
    timeout = _clamp(timeout_seconds, _BUILDX_BUILD_TIMEOUT_LIMITS)
    with tempfile.TemporaryDirectory() as tmpdir:
        metadata_path = os.path.join(tmpdir, "metadata.json")
        args += ["--metadata-file", metadata_path, context]
        exit_code, output, timed_out = _run_docker_captured(*args, timeout=timeout)
        ref = None if timed_out else _read_build_ref(metadata_path)
    if timed_out:
        raise ToolRuntimeError(
            f"buildx build timed out after {timeout}s\n{_build_output_tail(output)}"
        )
    if exit_code != 0:
        raise ToolRuntimeError(
            f"buildx build exited with code {exit_code}\n{_build_output_tail(output)}"
        )
    if ref is None:
        raise ToolRuntimeError(
            "buildx build finished but did not report a build reference"
        )
    return {"ref": ref, **_bounded_text_result(output)}


_BUILDX_PRUNE_TOTAL = re.compile(r"^Total:[ \t]*(?P<size>\S+)[ \t]*$", re.MULTILINE)


_BUILDX_PRUNE_ROW = re.compile(r"^(?P<id>\S+)[ \t]+(?:true|false)[ \t]", re.MULTILINE)


def _parse_buildx_prune(output: str) -> dict[str, Any]:
    """Extract reclaimed space and cache record IDs from Buildx prune output."""
    total = _BUILDX_PRUNE_TOTAL.search(output)
    return {
        "reclaimed": total.group("size") if total else None,
        "deleted": _BUILDX_PRUNE_ROW.findall(output),
    }


@tool(
    description="Prune the Docker Buildx build cache",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_buildx_prune(
    builder: Annotated[
        str | None, Field(description="Builder instance to prune")
    ] = None,
    all: Annotated[bool, Field(description="Include internal/frontend images")] = True,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for entry in _resolve_builders(builder):
        name = entry.get("Name") or entry.get("name")
        result: dict[str, Any] = {
            "builder": name,
            "current": entry.get("Current", entry.get("current")),
        }
        args = ["buildx", "prune", "--builder", name, "--force"]
        if all:
            args.append("--all")
        try:
            result.update(_parse_buildx_prune(_run_docker(*args, combine_stderr=True)))
        except RuntimeError as exc:
            result["error"] = str(exc)
        results.append(result)
    return results
