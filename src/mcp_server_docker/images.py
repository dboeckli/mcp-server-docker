"""Image MCP tools, including pull/build progress streams."""

from collections import deque
from collections.abc import Mapping
from typing import Annotated, Any

from docker.utils import parse_repository_tag
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_server_docker import output_schemas
from mcp_server_docker.helpers import (
    _clamp,
    _consume_stream,
    _prune_result,
    _run_stream_with_timeout,
    _tail_text,
    _TailBuffer,
)
from mcp_server_docker.models import (
    Format,
    ListImagesFilters,
    PruneFilters,
    _engine_filters,
)
from mcp_server_docker.redaction import redact_env
from mcp_server_docker.runtime import AppContext, _client, tool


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
        output_schemas.docker_to_dict(image, format=format)
        for image in _client(ctx).images.list(
            name=name, all=all, filters=_engine_filters(filters)
        )
    ]


_PULL_IMAGE_TIMEOUT_LIMITS = (1, 3600)


_PUSH_IMAGE_TIMEOUT_LIMITS = (1, 3600)


_BUILD_IMAGE_TIMEOUT_LIMITS = (1, 3600)


_BUILD_LOG_RECORDS = 200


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
    return {**output_schemas.docker_to_dict(image), "progress": progress}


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
    timeout_seconds: Annotated[
        int, Field(description="Maximum push time in seconds (1-3600)")
    ] = 1800,
) -> dict[str, Any]:
    client = _client(ctx)
    buffer = _TailBuffer()
    timeout = _clamp(timeout_seconds, _PUSH_IMAGE_TIMEOUT_LIMITS)

    def consume() -> dict[str, Any]:
        _consume_stream(
            lambda: client.api.push(repository, tag=tag, stream=True, decode=True),
            buffer,
            "docker push",
        )
        return buffer.snapshot()

    def timeout_message() -> str:
        return (
            f"docker push timed out after {timeout}s; "
            "it may still be running in the daemon\n"
            f"{_tail_text(buffer)}"
        )

    progress = _run_stream_with_timeout(consume, timeout, timeout_message)
    return {
        "status": "pushed",
        "repository": repository,
        "tag": tag,
        "progress": progress,
    }


@tool(
    description="Build a Docker image from a Dockerfile",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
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
        "image": output_schemas.docker_to_dict(image),
        "logs": build_logs,
        "logs_truncated": truncated,
        "logs_bytes": log_bytes,
    }


@tool(
    description="Tag an existing Docker image",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_image_tag(
    ctx: Context[AppContext],
    image: Annotated[str, Field(description="Image ID or name")],
    repository: Annotated[str, Field(description="Target repository")],
    tag: Annotated[
        str | None, Field(description="Target tag (defaults to latest)")
    ] = None,
) -> dict[str, Any]:
    client = _client(ctx)
    repo, embedded_tag = parse_repository_tag(repository)
    effective_tag = tag or embedded_tag or "latest"
    client.images.get(image).tag(repo, tag=effective_tag)
    return output_schemas.docker_to_dict(client.images.get(f"{repo}:{effective_tag}"))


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
    description="Prune unused Docker images",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_image_prune(
    ctx: Context[AppContext],
    all: Annotated[
        bool, Field(description="Prune all unused images, not just dangling ones")
    ] = False,
    filters: Annotated[
        PruneFilters | None, Field(description="Filter images to prune")
    ] = None,
) -> dict[str, Any]:
    prune_filters = _engine_filters(filters) or {}
    prune_filters.setdefault("dangling", not all)
    payload = _client(ctx).images.prune(filters=prune_filters)
    return _prune_result(payload, "ImagesDeleted")
