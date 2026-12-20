"""MCPServer v2 implementation for Docker."""

import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from typing import Annotated, Any, Literal, NoReturn

import docker
from docker.models.containers import Container
from docker.utils import parse_repository_tag
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server_docker._version import __version__
from mcp_server_docker.output_schemas import docker_to_dict
from mcp_server_docker.redaction import (
    redact_compose_config,
    redact_env,
    redact_error,
)
from mcp_server_docker.settings import ServerSettings, is_tool_enabled


@dataclass
class AppContext:
    """State made available to handlers for one running server."""

    docker: docker.DockerClient


_LABEL_FILTER_DESCRIPTION = "Filter by label, either `key` or `key=value` format"
_SERVER_NAME = "docker-server"
_STATUS_TIMEOUT_SECONDS = 2.0


class ListContainersFilters(BaseModel):
    label: list[str] | None = Field(None, description=_LABEL_FILTER_DESCRIPTION)


class ListImagesFilters(BaseModel):
    dangling: bool | None = Field(None, description="Show dangling images")
    label: list[str] | None = Field(None, description=_LABEL_FILTER_DESCRIPTION)


class ListNetworksFilter(BaseModel):
    label: list[str] | None = Field(None, description=_LABEL_FILTER_DESCRIPTION)


class ListEventsFilters(BaseModel):
    type: list[str] | None = Field(
        None, description="Filter by object type (container, image, volume, network)"
    )
    event: list[str] | None = Field(None, description="Filter by event action")
    container: list[str] | None = Field(None, description="Filter by container")
    image: list[str] | None = Field(None, description="Filter by image")
    label: list[str] | None = Field(None, description=_LABEL_FILTER_DESCRIPTION)


ContainerID = Annotated[str, Field(description="Container ID or name")]
ImageName = Annotated[str, Field(description="Docker image name")]
Detach = Annotated[bool, Field(description="Run container in the background")]
Entrypoint = Annotated[str | None, Field(description="Entrypoint to run in container")]
ContainerCommand = Annotated[
    str | None, Field(description="Command to run in container")
]
NetworkName = Annotated[
    str | None, Field(description="Network to attach the container to")
]
Environment = Annotated[
    dict[str, str] | None, Field(description="Environment variables dictionary")
]
PortBindings = Annotated[
    dict[str, int | list[int | str] | None] | None,
    Field(description="Container-to-host port bindings"),
]
VolumeMappings = Annotated[
    dict[str, dict[str, str]] | list[str] | None, Field(description="Volume mappings")
]
ContainerLabels = Annotated[
    dict[str, str] | list[str] | None, Field(description="Container labels")
]
AutoRemove = Annotated[bool, Field(description="Automatically remove the container")]
Format = Annotated[
    Literal["summary", "full"],
    Field(
        description=(
            "Output verbosity. `summary` returns a compact `docker ps`-style row "
            "(no health-check logs, labels or image digests); `full` returns the "
            "inspect-level object. Defaults to `summary` for listings."
        )
    ),
]


def _client(ctx: Context[AppContext]) -> docker.DockerClient:
    return ctx.request_context.lifespan_context.docker


def _engine_filters(model: BaseModel | None) -> dict[str, Any] | None:
    """Drop unset filter fields instead of sending them to the engine as null."""
    if model is None:
        return None
    return model.model_dump(exclude_none=True) or None


def _container_label_filters(
    filters: ListContainersFilters | None,
) -> dict[str, dict[str, bool]] | None:
    """Encode container label filters in the map form the Docker CLI uses.

    docker-py's convert_filters() sends {"label": ["key=value"]}. Docker Desktop
    only reveals the containers it hides (Kubernetes pods) for the map form
    {"label": {"key=value": true}}, so filtered listings use the raw API.
    """
    if filters is None or not filters.label:
        return None
    return {"label": dict.fromkeys(filters.label, True)}


def _normalize_ports(
    ports: dict[str, int | list[int | str] | None] | None,
) -> dict[str, Any] | None:
    """Restore docker-py's ``(host_ip, host_port)`` tuple from a JSON array.

    MCP clients can only send arrays, so the schema accepts a two-item list for
    the host-IP form and this converts it back before the SDK sees it.
    """
    if ports is None:
        return None
    normalized: dict[str, Any] = {}
    for container_port, binding in ports.items():
        if (
            isinstance(binding, list)
            and len(binding) == 2
            and isinstance(binding[0], str)
            and isinstance(binding[1], int)
        ):
            normalized[container_port] = (binding[0], binding[1])
        else:
            normalized[container_port] = binding
    return normalized


_CLI_ENCODING = "utf-8"


def _decode_cli_output(data: bytes) -> str:
    """Decode CLI or container output as UTF-8, replacing malformed bytes."""
    return data.decode(_CLI_ENCODING, errors="replace")


MAX_ATTACHED_TEXT_BYTES = 20 * 1024


def _run_result(value: Any, *, detach: bool) -> dict[str, Any]:
    """Normalize Docker SDK run results for attached and detached execution."""
    if detach:
        return docker_to_dict(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        total = len(raw)
        selected = (
            raw[-MAX_ATTACHED_TEXT_BYTES:] if total > MAX_ATTACHED_TEXT_BYTES else raw
        )
        return {
            "mode": "attached",
            "output": _decode_cli_output(selected),
            "truncated": total > MAX_ATTACHED_TEXT_BYTES,
            "bytes": total,
        }
    raise TypeError(f"Attached Docker run returned unexpected type: {type(value)}")


MAX_LOG_TEXT_BYTES = 20 * 1024


def _bounded_text_result(output: str) -> dict[str, Any]:
    """Return a bounded text suffix with the original byte count."""
    raw = output.encode(_CLI_ENCODING, errors="replace")
    total = len(raw)
    selected = raw[-MAX_LOG_TEXT_BYTES:] if total > MAX_LOG_TEXT_BYTES else raw
    return {
        "output": _decode_cli_output(selected),
        "truncated": total > MAX_LOG_TEXT_BYTES,
        "bytes": total,
    }


def _bounded_log_output(raw: bytes) -> dict[str, Any]:
    """Return a bounded text suffix with original size and truncation evidence."""
    total = len(raw)
    selected = raw[-MAX_LOG_TEXT_BYTES:] if total > MAX_LOG_TEXT_BYTES else raw
    return {
        "logs": _decode_cli_output(selected).split("\n"),
        "truncated": total > MAX_LOG_TEXT_BYTES,
        "bytes": total,
    }


def _run_docker(
    *args: str, combine_stderr: bool = False, timeout: float | None = None
) -> str:
    """Run the docker CLI and return stdout, raising on failure."""
    executable = shutil.which("docker")
    if executable is None:
        raise RuntimeError("docker CLI not found on PATH")
    result = subprocess.run(
        [executable, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if combine_stderr else subprocess.PIPE,
        text=True,
        encoding=_CLI_ENCODING,
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr if result.stderr is not None else result.stdout
        raise RuntimeError(detail.strip() or f"docker {' '.join(args)} failed")
    return result.stdout


def _run_docker_captured(
    *args: str, timeout: float | None = None
) -> tuple[int | None, str, bool]:
    """Run the docker CLI and return exit code, combined output and timeout flag."""
    executable = shutil.which("docker")
    if executable is None:
        raise RuntimeError("docker CLI not found on PATH")
    try:
        result = subprocess.run(
            [executable, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding=_CLI_ENCODING,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = _decode_cli_output(output)
        return None, output, True
    return result.returncode, result.stdout, False


def _parse_json_stream(output: str) -> list[dict[str, Any]]:
    """Parse buildx output from a JSON document or a JSON-lines stream."""
    text = output.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list) and all(isinstance(item, dict) for item in data):
        return data
    raise RuntimeError("unexpected JSON output")


_DU_FIELDS = ("shared", "private", "reclaimable", "total")


def _parse_du_summary(output: str) -> dict[str, str | None]:
    values: dict[str, str | None] = dict.fromkeys(_DU_FIELDS)
    for line in output.splitlines():
        label, separator, value = line.partition(":")
        key = label.strip().lower()
        if separator and key in values:
            values[key] = value.strip()
    return values


@asynccontextmanager
async def lifespan(_: MCPServer[AppContext]) -> AsyncIterator[AppContext]:
    """Create and close the Docker client for one server lifetime."""
    try:
        client = docker.from_env()
    except docker.errors.DockerException:
        client = docker.from_env(version=docker.constants.DEFAULT_DOCKER_API_VERSION)
    try:
        yield AppContext(docker=client)
    finally:
        client.close()


app = MCPServer(_SERVER_NAME, version=__version__, lifespan=lifespan)
settings = ServerSettings.from_env_and_argv()


class ToolRuntimeError(ToolError, RuntimeError):
    """A tool failure whose message is safe to surface to the model."""


def _json_list_result(items: list[Any]) -> CallToolResult:
    """Return a list as one JSON array block instead of one block per element.

    The MCP framework unrolls a list result into a text block per element, which
    leaves clients with concatenated JSON objects instead of a single document.
    Emitting one block keeps the array contract and also covers empty lists,
    which would otherwise produce no content at all.
    """
    return CallToolResult(
        content=[
            TextContent(type="text", text=json.dumps(items, indent=2, default=str))
        ],
        structured_content={"result": items},
    )


def tool(
    *args: Any, **kwargs: Any
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a tool when the current server settings allow it."""

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def call(*fn_args: Any, **fn_kwargs: Any) -> Any:
            """Call the tool body, mapping failures to model-visible errors."""
            try:
                return fn(*fn_args, **fn_kwargs)
            except (MCPError, ToolError):
                raise
            except Exception as exc:
                raise ToolRuntimeError(str(exc)) from exc

        @wraps(fn)
        def mcp_tool(*fn_args: Any, **fn_kwargs: Any) -> Any:
            """Registered entry point: shapes list results for MCP clients."""
            result = call(*fn_args, **fn_kwargs)
            return _json_list_result(result) if isinstance(result, list) else result

        if is_tool_enabled(kwargs.get("annotations"), settings, fn.__name__):
            app.tool(*args, **kwargs)(mcp_tool)
        # Direct callers keep the plain Python return value.
        return call

    return decorator


@app.prompt(
    name="docker_compose", description="Treat the LLM like a Docker Compose manager"
)
def docker_compose(ctx: Context, name: str, containers: str) -> str:
    client = ctx.request_context.lifespan_context.docker
    project_label = f"mcp-server-docker.project={name}"
    existing_containers = client.containers.list(filters={"label": project_label})
    volumes = client.volumes.list(filters={"label": project_label})
    networks = client.networks.list(filters={"label": project_label})
    return f"""
You are going to act as a Docker Compose manager, using the Docker Tools
available to you. Instead of being provided a `docker-compose.yml` file,
you will be given instructions in plain language, and interact with the
user through a plan+apply loop, akin to how Terraform operates.

Every Docker resource you create must be assigned the following label:

{project_label}

You should use this label to filter resources when possible.

Every Docker resource you create must also be prefixed with the project name, followed by a dash (`-`):

{name}-{{ResourceName}}

Here are the resources currently present in the project, based on the presence of the above label:

<BEGIN CONTAINERS>
{json.dumps([docker_to_dict(c) for c in existing_containers], indent=2)}
<END CONTAINERS>
<BEGIN VOLUMES>
{json.dumps([docker_to_dict(v) for v in volumes], indent=2)}
<END VOLUMES>
<BEGIN NETWORKS>
{json.dumps([docker_to_dict(n) for n in networks], indent=2)}
<END NETWORKS>

Do not retry the same failed action more than once. Prefer terminating your output
when presented with 3 errors in a row, and ask a clarifying question to
form better inputs or address the error.

For container images, always prefer using the `latest` image tag, unless the user specifies a tag specifically.
So if a user asks to deploy Nginx, you should pull `nginx:latest`.

Below is a description of the state of the Docker resources which the user would like you to manage:

<BEGIN DOCKER-RESOURCES>
{containers}
<END DOCKER-RESOURCES>

Respond to this message with a plan of what you will do, in the EXACT format below:

<BEGIN FORMAT>
## Introduction

I will be assisting with deploying Docker containers for project: `{name}`.

### Plan+Apply Loop

I will run in a plan+apply loop when you request changes to the project. This is
to ensure that you are aware of the changes I am about to make, and to give you
the opportunity to ask questions or make tweaks.

Instruct me to apply immediately (without confirming the plan with you) when you desire to do so.

## Commands

Instruct me with the following commands at any point:

- `help`: print this list of commands
- `apply`: apply a given plan
- `down`: stop containers in the project
- `ps`: list containers in the project
- `quiet`: turn on quiet mode (default)
- `verbose`: turn on verbose mode (I will explain a lot!)
- `destroy`: produce a plan to destroy all resources in the project

## Plan

I plan to take the following actions:

1. CREATE ...
2. READ ...
3. UPDATE ...
4. DESTROY ...
5. RECREATE ...
...
N. ...

Respond `apply` to apply this plan. Otherwise, provide feedback and I will present you with an updated plan.
<END FORMAT>

Always apply a plan in dependency order. For example, if you are creating a container that depends on a
database, create the database first, and abort the apply if dependency creation fails. Likewise, 
destruction should occur in the reverse dependency order, and be aborted if destroying a particular resource fails.

Plans should only create, update, or destroy resources in the project. Relatedly, "recreate" should
be used to indicate a destroy followed by a create; always prefer udpating a resource when possible,
only recreating it if required (e.g. for immutable resources like containers).

If the project already exists (as indicated by the presence of resources above) and your plan would
produce no changes, simply respond with "No changes to make; project is up-to-date." If the user requests
changes that would render a resource obsolete (e.g. an unused volume), you should destroy the resource.

If you produce a plan and the next user message is not `apply`, simply drop the plan and inform
the user that they must explicitly include "apply" in the message. Only
apply a plan if it is contained in your latest message, otherwise ask the user to provide
their desires for the new plan.

IMPORTANT: maintain brevvity throughout your responses, unless instructed to be verbose.

The following are guidelines for you to follow when interacting with Docker Tools:

- Always prefer `docker_run_container` for starting a container, instead of `docker_create_container`+`docker_start_container`.
- Always prefer `docker_recreate_container` for updating a container, instead of `docker_stop_container`+`docker_remove_container`+`docker_run_container`.
"""


def _compose_args(
    files: list[str] | None,
    project: str | None,
    *subcommand: str,
) -> list[str]:
    args = ["compose"]
    for file in files or []:
        args += ["-f", file]
    if project is not None:
        args += ["-p", project]
    return [*args, *subcommand]


@tool(
    description="List containers in a Docker Compose project",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_compose_ps(
    files: Annotated[
        list[str] | None, Field(description="Compose file paths (host paths)")
    ] = None,
    project: Annotated[str | None, Field(description="Compose project name")] = None,
    all: Annotated[
        bool, Field(description="Show all containers, including stopped ones")
    ] = False,
) -> list[dict[str, Any]]:
    args = _compose_args(files, project, "ps", "--format", "json")
    if all:
        args.append("--all")
    return _parse_json_stream(_run_docker(*args))


@tool(
    description=(
        "Show the resolved Docker Compose configuration with environment and "
        "build-arg values redacted"
    ),
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_compose_config(
    files: Annotated[
        list[str] | None, Field(description="Compose file paths (host paths)")
    ] = None,
    project: Annotated[str | None, Field(description="Compose project name")] = None,
) -> dict[str, Any]:
    output = _run_docker(*_compose_args(files, project, "config", "--format", "json"))
    try:
        payload = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError("docker compose config returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise TypeError("docker compose config returned unexpected JSON")
    return redact_compose_config(payload)


@tool(
    description="Fetch logs for a Docker Compose project",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_compose_logs(
    project: Annotated[str | None, Field(description="Compose project name")] = None,
    files: Annotated[
        list[str] | None, Field(description="Compose file paths (host paths)")
    ] = None,
    services: Annotated[
        list[str] | None, Field(description="Services to include")
    ] = None,
    tail: Annotated[
        int, Field(description="Number of lines to show from the end")
    ] = 100,
) -> dict[str, Any]:
    args = _compose_args(
        files, project, "logs", "--no-color", "--tail", str(tail), *(services or [])
    )
    output = _run_docker(*args)
    return _bounded_log_output(output.encode(_CLI_ENCODING, errors="replace"))


@app.resource(
    "docker://containers/{container_id}/logs",
    name="Container logs",
    description="Live logs for a container",
    mime_type="text/plain",
)
def container_logs(container_id: str, ctx: Context) -> str:
    container = ctx.request_context.lifespan_context.docker.containers.get(container_id)
    return _decode_cli_output(container.logs(tail=100))


def _one_shot_stats(client: docker.DockerClient, container_id: str) -> dict[str, Any]:
    return client.containers.get(container_id).stats(stream=False)


@app.resource(
    "docker://containers/{container_id}/stats",
    name="Container stats",
    description="Live resource usage stats for a container",
    mime_type="application/json",
)
def container_stats_resource(container_id: str, ctx: Context) -> dict[str, Any]:
    return _one_shot_stats(ctx.request_context.lifespan_context.docker, container_id)


@tool(
    description="List all Docker containers (same container set as `docker ps`)",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_list_containers(
    ctx: Context[AppContext],
    all: Annotated[
        bool, Field(description="Show all containers (default shows just running)")
    ] = False,
    filters: Annotated[
        ListContainersFilters | None, Field(description="Filter containers")
    ] = None,
    format: Format = "summary",
) -> list[dict[str, Any]]:
    client = _client(ctx)
    label_filters = _container_label_filters(filters)
    if label_filters is None:
        containers = client.containers.list(all=all, filters=None)
    else:
        api = client.api
        params = {"all": 1 if all else 0, "filters": json.dumps(label_filters)}
        hits = api._result(api.get(api._url("/containers/json"), params=params), True)
        containers = [client.containers.get(hit["Id"]) for hit in hits]
    return [docker_to_dict(container, format=format) for container in containers]


@tool(
    description="Create a new Docker container",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_create_container(
    ctx: Context[AppContext],
    image: ImageName,
    detach: Annotated[
        bool, Field(description="Run container in the background")
    ] = True,
    name: Annotated[str | None, Field(description="Container name")] = None,
    entrypoint: Annotated[
        str | None, Field(description="Entrypoint to run in container")
    ] = None,
    command: Annotated[
        str | None, Field(description="Command to run in container")
    ] = None,
    network: Annotated[
        str | None, Field(description="Network to attach the container to")
    ] = None,
    environment: Annotated[
        dict[str, str] | None, Field(description="Environment variables dictionary")
    ] = None,
    ports: Annotated[
        dict[str, int | list[int | str] | None] | None,
        Field(description="Container-to-host port bindings"),
    ] = None,
    volumes: Annotated[
        dict[str, dict[str, str]] | list[str] | None,
        Field(description="Volume mappings"),
    ] = None,
    labels: Annotated[
        dict[str, str] | list[str] | None, Field(description="Container labels")
    ] = None,
    auto_remove: Annotated[
        bool, Field(description="Automatically remove the container")
    ] = False,
) -> dict[str, Any]:
    return docker_to_dict(
        _client(ctx).containers.create(
            image=image,
            detach=detach,
            name=name,
            entrypoint=entrypoint,
            command=command,
            network=network,
            environment=environment,
            ports=_normalize_ports(ports),
            volumes=volumes,
            labels=labels,
            auto_remove=auto_remove,
        )
    )


@tool(
    description="Run an image in a new Docker container (preferred over `docker_create_container` + `docker_start_container`)",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_run_container(
    ctx: Context[AppContext],
    image: ImageName,
    detach: Annotated[
        bool, Field(description="Run container in the background")
    ] = True,
    name: Annotated[str | None, Field(description="Container name")] = None,
    entrypoint: Annotated[
        str | None, Field(description="Entrypoint to run in container")
    ] = None,
    command: Annotated[
        str | None, Field(description="Command to run in container")
    ] = None,
    network: Annotated[
        str | None, Field(description="Network to attach the container to")
    ] = None,
    environment: Annotated[
        dict[str, str] | None, Field(description="Environment variables dictionary")
    ] = None,
    ports: Annotated[
        dict[str, int | list[int | str] | None] | None,
        Field(description="Container-to-host port bindings"),
    ] = None,
    volumes: Annotated[
        dict[str, dict[str, str]] | list[str] | None,
        Field(description="Volume mappings"),
    ] = None,
    labels: Annotated[
        dict[str, str] | list[str] | None, Field(description="Container labels")
    ] = None,
    auto_remove: Annotated[
        bool, Field(description="Automatically remove the container")
    ] = False,
) -> dict[str, Any]:
    result = _client(ctx).containers.run(
        image=image,
        detach=detach,
        name=name,
        entrypoint=entrypoint,
        command=command,
        network=network,
        environment=environment,
        ports=_normalize_ports(ports),
        volumes=volumes,
        labels=labels,
        auto_remove=auto_remove,
    )
    return _run_result(result, detach=detach)


_CREATE_CONFIG_KEYS = {
    "Hostname",
    "Domainname",
    "User",
    "AttachStdin",
    "AttachStdout",
    "AttachStderr",
    "ExposedPorts",
    "Tty",
    "OpenStdin",
    "StdinOnce",
    "Env",
    "Cmd",
    "Healthcheck",
    "ArgsEscaped",
    "Image",
    "Volumes",
    "WorkingDir",
    "Entrypoint",
    "NetworkDisabled",
    "MacAddress",
    "OnBuild",
    "Labels",
    "StopSignal",
    "StopTimeout",
    "Shell",
}
_ENDPOINT_CONFIG_KEYS = {
    "IPAMConfig",
    "Links",
    "Aliases",
    "MacAddress",
    "DriverOpts",
    "GwPriority",
}


def _preserve_volume_mounts(payload: dict[str, Any], attrs: Mapping[str, Any]) -> None:
    """Ensure named and anonymous volumes keep their existing volume identity."""
    host_config = payload["HostConfig"]
    binds = list(host_config.get("Binds") or [])
    bound_destinations = {
        parts[1] for bind in binds if len(parts := bind.split(":")) >= 2
    }
    mounted_destinations = {
        mount.get("Target")
        for mount in host_config.get("Mounts") or []
        if mount.get("Target")
    }
    for mount in attrs.get("Mounts") or []:
        if mount.get("Type") != "volume":
            continue
        name = mount.get("Name")
        destination = mount.get("Destination")
        if not name or not destination:
            continue
        if destination in bound_destinations or destination in mounted_destinations:
            continue
        mode = "rw" if mount.get("RW", True) else "ro"
        binds.append(f"{name}:{destination}:{mode}")
        bound_destinations.add(destination)
    if binds:
        host_config["Binds"] = binds


def _build_recreate_payload(container: Container, image: str) -> dict[str, Any]:
    """Build a Docker create payload from inspected container configuration."""
    attrs = container.attrs
    inspected_config = attrs.get("Config")
    inspected_host_config = attrs.get("HostConfig")
    if not isinstance(inspected_config, Mapping):
        raise TypeError("Container inspect data has no usable Config object")
    if not isinstance(inspected_host_config, Mapping):
        raise TypeError("Container inspect data has no usable HostConfig object")
    payload = {
        key: deepcopy(inspected_config[key])
        for key in _CREATE_CONFIG_KEYS
        if key in inspected_config
    }
    payload["Image"] = image
    payload["HostConfig"] = deepcopy(dict(inspected_host_config))
    hostname = payload.get("Hostname")
    if isinstance(hostname, str) and hostname and container.id.startswith(hostname):
        payload["Hostname"] = ""
    _preserve_volume_mounts(payload, attrs)
    network_mode = str(payload["HostConfig"].get("NetworkMode") or "")
    if network_mode not in {"host", "none"} and not network_mode.startswith(
        "container:"
    ):
        endpoints: dict[str, dict[str, Any]] = {}
        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}
        for network_name, inspected_endpoint in networks.items():
            endpoint = {
                key: deepcopy(inspected_endpoint[key])
                for key in _ENDPOINT_CONFIG_KEYS
                if inspected_endpoint.get(key) not in (None, "", [], {})
            }
            endpoints[network_name] = endpoint
        if endpoints:
            payload["NetworkingConfig"] = {"EndpointsConfig": endpoints}
    return payload


def _reject_preserve_overrides(**overrides: Any) -> None:
    provided = sorted(
        name
        for name, value in overrides.items()
        if value is not None and value is not False
    )
    if provided:
        raise ValueError(
            "preserve_configuration uses the inspected container configuration; "
            f"omit these overrides: {', '.join(provided)}"
        )


def _remove_container_for_recreate(
    container: Container,
    attrs: dict[str, Any],
    was_running: bool,
) -> None:
    """Stop and remove the container, tolerating auto-removal while stopping."""
    if was_running:
        container.stop()
    try:
        container.remove()
    except docker.errors.NotFound:
        auto_remove = bool((attrs.get("HostConfig") or {}).get("AutoRemove"))
        if not (was_running and auto_remove):
            raise


def _create_replacement_container(
    docker_client: docker.DockerClient,
    payload: dict[str, Any],
    name: str,
) -> Container:
    created = docker_client.api.create_container_from_config(payload, name=name)
    return docker_client.containers.get(created["Id"])


def _start_if_running(container: Container, was_running: bool) -> None:
    if was_running:
        container.start()


def _discard_replacement(replacement: Container) -> None:
    try:
        replacement.remove(force=True)
    except docker.errors.DockerException:
        return


def _restore_after_failed_recreate(
    docker_client: docker.DockerClient,
    original_payload: dict[str, Any],
    name: str,
    was_running: bool,
    recreate_error: Exception,
) -> NoReturn:
    """Restore the inspected configuration, then report the failed recreate."""
    try:
        restored = docker_client.api.create_container_from_config(
            original_payload, name=name
        )
        _start_if_running(docker_client.containers.get(restored["Id"]), was_running)
    except Exception as rollback_error:
        raise RuntimeError(
            "Container recreation failed and automatic restoration also failed: "
            f"recreate={recreate_error!r}; restore={rollback_error!r}"
        ) from rollback_error
    raise RuntimeError(
        "Container recreation failed; the original inspected configuration "
        "was restored successfully"
    ) from recreate_error


def _recreated_container_result(
    replacement: Container,
    attrs: dict[str, Any],
    original_id: str,
) -> dict[str, Any]:
    labels = (attrs.get("Config") or {}).get("Labels") or {}
    return docker_to_dict(
        replacement,
        overrides={
            "status": "recreated",
            "recreated_from": original_id,
            "configuration_preserved": True,
            "compose_managed": bool(labels.get("com.docker.compose.project")),
        },
    )


def _recreate_existing_container(
    docker_client: docker.DockerClient,
    container_id: str,
    image: str | None = None,
) -> dict[str, Any]:
    """Recreate a container while preserving inspected runtime configuration."""
    container = docker_client.containers.get(container_id)
    container.reload()
    attrs = container.attrs
    original_id = container.id
    original_name = container.name
    original_image = attrs.get("Image")
    if not isinstance(original_image, str) or not original_image:
        raise ValueError("Container inspect data has no immutable image ID")
    was_running = bool((attrs.get("State") or {}).get("Running"))
    target_image = image or original_image
    # Preflight: fail before stopping/removing anything if the image is missing.
    docker_client.images.get(target_image)
    original_payload = _build_recreate_payload(container, original_image)
    replacement_payload = _build_recreate_payload(container, target_image)
    _remove_container_for_recreate(container, attrs, was_running)
    replacement: Container | None = None
    try:
        replacement = _create_replacement_container(
            docker_client, replacement_payload, original_name
        )
        _start_if_running(replacement, was_running)
        replacement.reload()
    except Exception as recreate_error:  # noqa: BLE001 - any failure must restore
        if replacement is not None:
            _discard_replacement(replacement)
        _restore_after_failed_recreate(
            docker_client, original_payload, original_name, was_running, recreate_error
        )
    return _recreated_container_result(replacement, attrs, original_id)


@tool(
    description=(
        "Stop and remove a container, then run a new container. With "
        "preserve_configuration, rebuild from the inspected configuration and "
        "restore the original if replacement creation fails."
    ),
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_recreate_container(
    ctx: Context[AppContext],
    image: ImageName | None = None,
    container_id: ContainerID | None = None,
    name: Annotated[str | None, Field(description="Container name")] = None,
    detach: Detach = True,
    entrypoint: Entrypoint = None,
    command: ContainerCommand = None,
    network: NetworkName = None,
    environment: Environment = None,
    ports: PortBindings = None,
    volumes: VolumeMappings = None,
    labels: ContainerLabels = None,
    auto_remove: AutoRemove = False,
    preserve_configuration: Annotated[
        bool,
        Field(
            description=(
                "Rebuild from the inspected container configuration (environment, "
                "mounts/volume identity, networks, ports, labels, healthcheck, "
                "restart policy) and restore the original if replacement creation "
                "fails. Use only container_id/name and optionally image in this mode."
            )
        ),
    ] = False,
) -> dict[str, Any]:
    target = container_id or name
    if target is None:
        raise ValueError(
            "container_id or name is required for identifying the container to stop+remove"
        )
    client = _client(ctx)
    if preserve_configuration:
        if container_id is not None and name is not None:
            raise ValueError(
                "preserve_configuration accepts either container_id or name, not both"
            )
        _reject_preserve_overrides(
            entrypoint=entrypoint,
            command=command,
            network=network,
            environment=environment,
            ports=ports,
            volumes=volumes,
            labels=labels,
            auto_remove=auto_remove,
        )
        return _recreate_existing_container(client, target, image)
    if image is None:
        raise ValueError("image is required unless preserve_configuration is enabled")
    old = client.containers.get(target)
    old.stop()
    old.remove()
    return docker_to_dict(
        client.containers.run(
            image=image,
            detach=detach,
            name=name,
            entrypoint=entrypoint,
            command=command,
            network=network,
            environment=environment,
            ports=_normalize_ports(ports),
            volumes=volumes,
            labels=labels,
            auto_remove=auto_remove,
        )
    )


@tool(
    description="Start a Docker container",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_start_container(
    ctx: Context[AppContext], container_id: ContainerID
) -> dict[str, Any]:
    container = _client(ctx).containers.get(container_id)
    container.start()
    return docker_to_dict(container)


@tool(
    description="Fetch logs for a Docker container",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_fetch_container_logs(
    ctx: Context[AppContext],
    container_id: ContainerID,
    tail: Annotated[
        int | Literal["all"],
        Field(description="Number of lines to show from the end"),
    ] = 100,
) -> dict[str, Any]:
    raw = _client(ctx).containers.get(container_id).logs(tail=tail)
    return _bounded_log_output(raw)


@tool(
    description="Stop a Docker container",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_stop_container(
    ctx: Context[AppContext], container_id: ContainerID
) -> dict[str, Any]:
    container = _client(ctx).containers.get(container_id)
    container.stop()
    return docker_to_dict(container)


@tool(
    description="Remove a Docker container",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_remove_container(
    ctx: Context[AppContext],
    container_id: ContainerID,
    force: Annotated[bool, Field(description="Force remove the container")] = False,
) -> dict[str, Any]:
    container = _client(ctx).containers.get(container_id)
    container.remove(force=force)
    return docker_to_dict(container, {"status": "removed"})


@tool(
    description="Inspect a Docker container with environment values redacted",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_container_inspect(
    ctx: Context[AppContext],
    container_id: ContainerID,
) -> dict[str, Any]:
    return redact_env(_client(ctx).containers.get(container_id).attrs)


_HEALTH_LOG_OUTPUT_LIMIT = 1000


@tool(
    description=(
        "Summarise container health, restart count and exit state "
        "without environment values"
    ),
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_container_health(
    ctx: Context[AppContext],
    container_id: ContainerID,
) -> dict[str, Any]:
    container = _client(ctx).containers.get(container_id)
    attrs = container.attrs
    config = attrs.get("Config") or {}
    state = attrs.get("State") or {}
    health = state.get("Health")
    last_log = None
    if isinstance(health, dict):
        entries = health.get("Log") or []
        if entries:
            entry = entries[-1]
            last_log = {
                "start": entry.get("Start"),
                "end": entry.get("End"),
                "exit_code": entry.get("ExitCode"),
                "output": (entry.get("Output") or "")[:_HEALTH_LOG_OUTPUT_LIMIT],
            }
    return {
        "id": container.id,
        "name": container.name,
        "status": container.status,
        "image": config.get("Image"),
        "command": config.get("Cmd") or config.get("Entrypoint") or [],
        "restart_count": attrs.get("RestartCount"),
        "exit_code": state.get("ExitCode"),
        "oom_killed": state.get("OOMKilled"),
        "error": state.get("Error"),
        "dead": state.get("Dead"),
        "paused": state.get("Paused"),
        "running": state.get("Running"),
        "restarting": state.get("Restarting"),
        "pid": state.get("Pid"),
        "started_at": state.get("StartedAt"),
        "finished_at": state.get("FinishedAt"),
        "health": None
        if not isinstance(health, dict)
        else {
            "status": health.get("Status"),
            "failing_streak": health.get("FailingStreak"),
            "last_log": last_log,
        },
    }


@tool(
    description="List the processes running in a Docker container",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_container_processes(
    ctx: Context[AppContext],
    container_id: ContainerID,
) -> dict[str, Any]:
    return _client(ctx).containers.get(container_id).top()


@tool(
    description=(
        "Show a one-shot CPU, memory, network and block-IO snapshot for a container"
    ),
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_container_stats(
    ctx: Context[AppContext],
    container_id: ContainerID,
) -> dict[str, Any]:
    return _one_shot_stats(_client(ctx), container_id)


MAX_EXEC_TEXT_BYTES = 20 * 1024
_EXEC_TIMEOUT_LIMITS = (1, 300)


def _collect_exec_output(
    api: Any, exec_id: str, timeout_seconds: int
) -> tuple[int, bytes]:
    """Stream exec output in a worker thread so this call can enforce a timeout."""
    outcome: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def collect() -> None:
        try:
            total = 0
            tail = bytearray()
            for chunk in api.exec_start(exec_id, stream=True):
                total += len(chunk)
                tail.extend(chunk)
                if len(tail) > MAX_EXEC_TEXT_BYTES:
                    del tail[:-MAX_EXEC_TEXT_BYTES]
            outcome.put((True, (total, bytes(tail))))
        except Exception as exc:  # noqa: BLE001 - relay every failure to the caller
            outcome.put((False, exc))

    threading.Thread(target=collect, daemon=True).start()
    try:
        succeeded, value = outcome.get(timeout=timeout_seconds)
    except queue.Empty:
        raise ToolRuntimeError(
            f"docker exec timed out after {timeout_seconds}s; "
            "the command may still be running in the container"
        ) from None
    if not succeeded:
        raise value
    return value


def _run_stream_with_timeout(
    consume: Callable[[], Any],
    timeout_seconds: int,
    timeout_message: Callable[[], str],
) -> Any:
    """Run a stream consumer in a worker thread so the caller can time out."""
    outcome: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def work() -> None:
        try:
            outcome.put((True, consume()))
        except Exception as exc:  # noqa: BLE001 - relay every failure to the caller
            outcome.put((False, exc))

    threading.Thread(target=work, daemon=True).start()
    try:
        succeeded, value = outcome.get(timeout=timeout_seconds)
    except queue.Empty:
        raise ToolRuntimeError(timeout_message()) from None
    if not succeeded:
        raise value
    return value


@tool(
    description=(
        "Execute a command in a running container (argv, no shell, bounded output)"
    ),
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_container_exec(
    ctx: Context[AppContext],
    container_id: ContainerID,
    command: Annotated[
        list[str], Field(min_length=1, description="Command and arguments to run")
    ],
    workdir: Annotated[
        str | None, Field(description="Working directory inside the container")
    ] = None,
    env: Annotated[
        dict[str, str] | None, Field(description="Extra environment variables")
    ] = None,
    timeout_seconds: Annotated[
        int, Field(description="Maximum run time in seconds (1-300)")
    ] = 30,
) -> dict[str, Any]:
    client = _client(ctx)
    container = client.containers.get(container_id)
    exec_id = client.api.exec_create(
        container.id,
        command,
        workdir=workdir,
        environment=env,
        tty=False,
        stdin=False,
    )["Id"]
    total, raw = _collect_exec_output(
        client.api, exec_id, _clamp(timeout_seconds, _EXEC_TIMEOUT_LIMITS)
    )
    info = client.api.exec_inspect(exec_id)
    return {
        "exit_code": info.get("ExitCode"),
        "output": _decode_cli_output(raw),
        "truncated": total > len(raw),
        "bytes": total,
    }


@tool(
    description="List Docker images",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_list_images(
    ctx: Context[AppContext],
    name: Annotated[
        str | None, Field(description="Filter images by repository name")
    ] = None,
    all: Annotated[
        bool, Field(description="Show all images (default hides intermediate)")
    ] = False,
    filters: Annotated[
        ListImagesFilters | None, Field(description="Filter images")
    ] = None,
    format: Format = "summary",
) -> list[dict[str, Any]]:
    return [
        docker_to_dict(image, format=format)
        for image in _client(ctx).images.list(
            name=name, all=all, filters=_engine_filters(filters)
        )
    ]


_PULL_IMAGE_TIMEOUT_LIMITS = (1, 3600)
_BUILD_IMAGE_TIMEOUT_LIMITS = (1, 3600)
_BUILD_LOG_RECORDS = 200


class _TailBuffer:
    """Thread-safe bounded text tail with byte accounting."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tail = bytearray()
        self._bytes = 0

    def add(self, text: str) -> None:
        if not text:
            return
        raw = text.encode(_CLI_ENCODING, errors="replace")
        with self._lock:
            self._bytes += len(raw)
            self._tail.extend(raw)
            if len(self._tail) > MAX_LOG_TEXT_BYTES:
                del self._tail[:-MAX_LOG_TEXT_BYTES]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            raw = bytes(self._tail)
            total = self._bytes
        return {
            "output": _decode_cli_output(raw),
            "truncated": total > len(raw),
            "bytes": total,
        }


def _tail_text(buffer: _TailBuffer) -> str:
    return buffer.snapshot()["output"].strip() or "<no output>"


def _stream_log_line(chunk: Mapping[str, Any]) -> str:
    if "error" in chunk:
        return str(chunk["error"])
    if "stream" in chunk:
        return str(chunk["stream"]).rstrip("\n")
    parts = [str(chunk.get("status") or ""), str(chunk.get("id") or "")]
    line = " ".join(part for part in parts if part)
    return line or json.dumps(chunk, default=str)


def _consume_stream(
    stream_factory: Callable[[], Iterable[Mapping[str, Any]]],
    buffer: _TailBuffer,
    label: str,
    on_chunk: Callable[[Mapping[str, Any]], None] | None = None,
) -> None:
    """Consume a progress stream, buffering a tail and raising on error chunks."""
    try:
        for chunk in stream_factory():
            line = _stream_log_line(chunk)
            if line:
                buffer.add(f"{line}\n")
            if on_chunk is not None:
                on_chunk(chunk)
            if "error" in chunk:
                raise ToolRuntimeError(
                    f"{label} failed: {chunk['error']}\n{_tail_text(buffer)}"
                )
    except ToolRuntimeError:
        raise
    except Exception as exc:
        raise ToolRuntimeError(f"{label} failed: {exc}\n{_tail_text(buffer)}") from exc


@tool(
    description="Pull a Docker image",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
def docker_pull_image(
    ctx: Context[AppContext],
    repository: Annotated[str, Field(description="Image repository")],
    tag: Annotated[str | None, Field(description="Image tag")] = "latest",
    timeout_seconds: Annotated[
        int, Field(description="Maximum pull time in seconds (1-3600)")
    ] = 1800,
) -> dict[str, Any]:
    client = _client(ctx)
    repo, embedded_tag = parse_repository_tag(repository)
    effective_tag = tag or embedded_tag or "latest"
    separator = "@" if effective_tag.startswith("sha256:") else ":"
    image_name = f"{repo}{separator}{effective_tag}"
    buffer = _TailBuffer()
    timeout = _clamp(timeout_seconds, _PULL_IMAGE_TIMEOUT_LIMITS)

    def consume() -> dict[str, Any]:
        _consume_stream(
            lambda: client.api.pull(repo, tag=effective_tag, stream=True, decode=True),
            buffer,
            "docker pull",
        )
        return buffer.snapshot()

    def timeout_message() -> str:
        return (
            f"docker pull timed out after {timeout}s; "
            "it may still be running in the daemon\n"
            f"{_tail_text(buffer)}"
        )

    progress = _run_stream_with_timeout(consume, timeout, timeout_message)
    image = client.images.get(image_name)
    return {**docker_to_dict(image), "progress": progress}


@tool(
    description="Push a Docker image",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
def docker_push_image(
    ctx: Context[AppContext],
    repository: Annotated[str, Field(description="Image repository")],
    tag: Annotated[str | None, Field(description="Image tag")] = "latest",
) -> dict[str, str | None]:
    _client(ctx).images.push(repository, tag=tag)
    return {"status": "pushed", "repository": repository, "tag": tag}


@tool(
    description="Build a Docker image from a Dockerfile",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_build_image(
    ctx: Context[AppContext],
    path: Annotated[str, Field(description="Path to build context")],
    tag: Annotated[str, Field(description="Image tag")],
    dockerfile: Annotated[str | None, Field(description="Path to Dockerfile")] = None,
    no_cache: Annotated[bool, Field(description="Do not use cache")] = False,
    platform: Annotated[str | None, Field(description="Target platform")] = None,
    build_args: Annotated[
        dict[str, str] | None, Field(description="Build arguments")
    ] = None,
    timeout_seconds: Annotated[
        int, Field(description="Maximum build time in seconds (1-3600)")
    ] = 600,
) -> dict[str, Any]:
    client = _client(ctx)
    buffer = _TailBuffer()
    logs: deque[dict[str, Any]] = deque(maxlen=_BUILD_LOG_RECORDS)
    timeout = _clamp(timeout_seconds, _BUILD_IMAGE_TIMEOUT_LIMITS)

    def consume() -> tuple[list[dict[str, Any]], bool, int]:
        chunks = 0

        def record(chunk: Mapping[str, Any]) -> None:
            nonlocal chunks
            chunks += 1
            logs.append(chunk)

        _consume_stream(
            lambda: client.api.build(
                path=path,
                tag=tag,
                dockerfile=dockerfile,
                rm=True,
                forcerm=True,
                nocache=no_cache,
                platform=platform,
                buildargs=build_args,
                decode=True,
            ),
            buffer,
            "docker build",
            record,
        )
        snapshot = buffer.snapshot()
        return (
            list(logs),
            chunks > _BUILD_LOG_RECORDS or snapshot["truncated"],
            snapshot["bytes"],
        )

    def timeout_message() -> str:
        return (
            f"docker build timed out after {timeout}s; "
            "it may still be running in the daemon\n"
            f"{_tail_text(buffer)}"
        )

    build_logs, truncated, log_bytes = _run_stream_with_timeout(
        consume, timeout, timeout_message
    )
    image = client.images.get(tag)
    return {
        "image": docker_to_dict(image),
        "logs": build_logs,
        "logs_truncated": truncated,
        "logs_bytes": log_bytes,
    }


@tool(
    description="Remove a Docker image",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_remove_image(
    ctx: Context[AppContext],
    image: Annotated[str, Field(description="Image ID or name")],
    force: Annotated[bool, Field(description="Force remove the image")] = False,
) -> dict[str, str]:
    _client(ctx).images.remove(image=image, force=force)
    return {"status": "removed", "image": image}


@tool(
    description="Inspect a Docker image with environment values redacted",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_image_inspect(
    ctx: Context[AppContext],
    image: Annotated[str, Field(description="Image ID or name")],
) -> dict[str, Any]:
    return redact_env(_client(ctx).images.get(image).attrs)


@tool(
    description="Show the layer history of a Docker image",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_image_history(
    ctx: Context[AppContext],
    image: Annotated[str, Field(description="Image ID or name")],
) -> list[dict[str, Any]]:
    return _client(ctx).images.get(image).history()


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
        except RuntimeError as exc:
            result["error"] = str(exc)
        results.append(result)
    return results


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
) -> str:
    args = ["buildx", "inspect"]
    if builder is not None:
        args += ["--builder", builder]
    return _run_docker(*args, combine_stderr=True)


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
) -> str:
    build_id = ref.rsplit("/", 1)[-1]
    if progress == "tty":
        raise RuntimeError("progress='tty' needs a terminal; use 'plain' or 'rawjson'")
    args = ["buildx", "history", "logs", build_id]
    if builder is not None:
        args += ["--builder", builder]
    args += ["--progress", progress]
    return _run_docker(*args, combine_stderr=True)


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


def _prune_result(payload: Mapping[str, Any], deleted_key: str) -> dict[str, Any]:
    """Normalize a Docker prune response to deleted objects and reclaimed bytes."""
    return {
        "deleted": payload.get(deleted_key) or [],
        "space_reclaimed": payload.get("SpaceReclaimed", 0),
    }


@tool(
    description="Prune stopped Docker containers",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_container_prune(ctx: Context[AppContext]) -> dict[str, Any]:
    payload = _client(ctx).containers.prune()
    return _prune_result(payload, "ContainersDeleted")


@tool(
    description="Prune unused Docker images",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_image_prune(ctx: Context[AppContext]) -> dict[str, Any]:
    payload = _client(ctx).images.prune(filters={"dangling": True})
    return _prune_result(payload, "ImagesDeleted")


@tool(
    description="Prune unused Docker volumes",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_volume_prune(ctx: Context[AppContext]) -> dict[str, Any]:
    payload = _client(ctx).volumes.prune()
    return _prune_result(payload, "VolumesDeleted")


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


def _clamp(value: int, bounds: tuple[int, int]) -> int:
    lower, upper = bounds
    return max(lower, min(int(value), upper))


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
    # Round the window end up: `--until` compares with sub-second precision on
    # the daemon side, so truncating to the current second drops events from the
    # last partial second. The extra wait is below one second.
    until = int(time.time()) + 1
    since = until - window
    args = [
        "events",
        "--format",
        "json",
        "--since",
        str(since),
        "--until",
        str(until),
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


@tool(
    description="List Docker networks",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_list_networks(
    ctx: Context[AppContext],
    filters: Annotated[
        ListNetworksFilter | None, Field(description="Filter networks")
    ] = None,
) -> list[dict[str, Any]]:
    return [
        docker_to_dict(network)
        for network in _client(ctx).networks.list(filters=_engine_filters(filters))
    ]


@tool(
    description="Create a Docker network",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_create_network(
    ctx: Context[AppContext],
    name: Annotated[str, Field(description="Network name")],
    driver: Annotated[str | None, Field(description="Network driver")] = "bridge",
    internal: Annotated[bool, Field(description="Create an internal network")] = False,
    labels: Annotated[
        dict[str, str] | None, Field(description="Network labels")
    ] = None,
) -> dict[str, Any]:
    return docker_to_dict(
        _client(ctx).networks.create(
            name=name, driver=driver, internal=internal, labels=labels
        )
    )


@tool(
    description="Remove a Docker network",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_remove_network(
    ctx: Context[AppContext],
    network_id: Annotated[str, Field(description="Network ID or name")],
) -> dict[str, Any]:
    network = _client(ctx).networks.get(network_id)
    network.remove()
    return docker_to_dict(network)


@tool(
    description="Inspect a Docker network with environment values redacted",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_network_inspect(
    ctx: Context[AppContext],
    network_id: Annotated[str, Field(description="Network ID or name")],
) -> dict[str, Any]:
    return redact_env(_client(ctx).networks.get(network_id).attrs)


@tool(
    description="List Docker volumes",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_list_volumes(
    ctx: Context[AppContext], format: Format = "summary"
) -> list[dict[str, Any]]:
    return [
        docker_to_dict(volume, format=format) for volume in _client(ctx).volumes.list()
    ]


@tool(
    description="Create a Docker volume",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_create_volume(
    ctx: Context[AppContext],
    name: Annotated[str, Field(description="Volume name")],
    driver: Annotated[str | None, Field(description="Volume driver")] = "local",
    labels: Annotated[dict[str, str] | None, Field(description="Volume labels")] = None,
) -> dict[str, Any]:
    return docker_to_dict(
        _client(ctx).volumes.create(name=name, driver=driver, labels=labels)
    )


@tool(
    description="Remove a Docker volume",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_remove_volume(
    ctx: Context[AppContext],
    volume_name: Annotated[str, Field(description="Volume name")],
    force: Annotated[bool, Field(description="Force remove the volume")] = False,
) -> dict[str, Any]:
    volume = _client(ctx).volumes.get(volume_name)
    volume.remove(force=force)
    return docker_to_dict(volume)


@tool(
    description="Inspect a Docker volume with environment values redacted",
    annotations=ToolAnnotations(
        read_only_hint=True, idempotent_hint=True, open_world_hint=False
    ),
)
def docker_volume_inspect(
    ctx: Context[AppContext],
    volume_name: Annotated[str, Field(description="Volume name")],
) -> dict[str, Any]:
    return redact_env(_client(ctx).volumes.get(volume_name).attrs)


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
