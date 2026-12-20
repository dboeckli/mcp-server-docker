"""Container MCP tools."""

import json
import queue
import threading
from typing import Annotated, Any, Literal

from docker.utils import parse_repository_tag
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_server_docker import output_schemas
from mcp_server_docker.helpers import (
    _bounded_log_output,
    _clamp,
    _container_label_filters,
    _decode_cli_output,
    _normalize_ports,
    _one_shot_stats,
    _prune_result,
    _run_result,
)
from mcp_server_docker.models import (
    ContainerID,
    Format,
    ImageName,
    ListContainersFilters,
    PruneFilters,
    _engine_filters,
)
from mcp_server_docker.output_schemas import _cap_text
from mcp_server_docker.redaction import redact_env
from mcp_server_docker.runtime import AppContext, ToolRuntimeError, _client, tool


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
    return [
        output_schemas.docker_to_dict(container, format=format)
        for container in containers
    ]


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
    return output_schemas.docker_to_dict(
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
    return output_schemas.docker_to_dict(container)


@tool(
    description="Pause a Docker container",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_container_pause(
    ctx: Context[AppContext], container_id: ContainerID
) -> dict[str, Any]:
    container = _client(ctx).containers.get(container_id)
    container.pause()
    return output_schemas.docker_to_dict(container)


@tool(
    description="Unpause a Docker container",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_container_unpause(
    ctx: Context[AppContext], container_id: ContainerID
) -> dict[str, Any]:
    container = _client(ctx).containers.get(container_id)
    container.unpause()
    return output_schemas.docker_to_dict(container)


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
    return output_schemas.docker_to_dict(container)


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
    return output_schemas.docker_to_dict(container, {"status": "removed"})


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
                "output": _cap_text(entry.get("Output") or ""),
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


@tool(
    description=(
        "Execute a command in a running container (argv, no shell, bounded output)"
    ),
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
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
    description="Prune stopped Docker containers",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_container_prune(
    ctx: Context[AppContext],
    filters: Annotated[
        PruneFilters | None, Field(description="Filter containers to prune")
    ] = None,
) -> dict[str, Any]:
    payload = _client(ctx).containers.prune(filters=_engine_filters(filters))
    return _prune_result(payload, "ContainersDeleted")


@tool(
    description="Commit a Docker container to a new image",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_container_commit(
    ctx: Context[AppContext],
    container_id: ContainerID,
    repository: Annotated[str, Field(description="Target repository")],
    tag: Annotated[
        str | None, Field(description="Target tag (defaults to latest)")
    ] = None,
    message: Annotated[str | None, Field(description="Commit message")] = None,
    changes: Annotated[
        list[str] | None,
        Field(description="Dockerfile instructions to apply while committing"),
    ] = None,
) -> dict[str, Any]:
    repo, embedded_tag = parse_repository_tag(repository)
    effective_tag = tag or embedded_tag or "latest"
    image = (
        _client(ctx)
        .containers.get(container_id)
        .commit(
            repository=repo,
            tag=effective_tag,
            message=message,
            changes=changes,
        )
    )
    return output_schemas.docker_to_dict(image)
