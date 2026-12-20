"""Network and volume MCP tools."""

from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_server_docker import output_schemas
from mcp_server_docker.helpers import _prune_result
from mcp_server_docker.models import (
    Format,
    ListNetworksFilter,
    PruneFilters,
    _engine_filters,
)
from mcp_server_docker.redaction import redact_env
from mcp_server_docker.runtime import AppContext, _client, tool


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
        output_schemas.docker_to_dict(network)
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
    return output_schemas.docker_to_dict(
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
    return output_schemas.docker_to_dict(network)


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
    description="Connect a Docker container to a network",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_network_connect(
    ctx: Context[AppContext],
    network_id: Annotated[str, Field(description="Network ID or name")],
    container_id: Annotated[str, Field(description="Container ID or name")],
    aliases: Annotated[
        list[str] | None, Field(description="Aliases for the container on this network")
    ] = None,
    driver_opt: Annotated[
        dict[str, str] | None, Field(description="Driver options for the endpoint")
    ] = None,
) -> dict[str, str]:
    network = _client(ctx).networks.get(network_id)
    options: dict[str, Any] = {}
    if aliases is not None:
        options["aliases"] = aliases
    if driver_opt is not None:
        options["driver_opt"] = driver_opt
    network.connect(container_id, **options)
    return {"status": "connected", "network": network_id, "container": container_id}


@tool(
    description="Disconnect a Docker container from a network",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_network_disconnect(
    ctx: Context[AppContext],
    network_id: Annotated[str, Field(description="Network ID or name")],
    container_id: Annotated[str, Field(description="Container ID or name")],
    force: Annotated[
        bool, Field(description="Force the container to disconnect")
    ] = False,
) -> dict[str, str]:
    network = _client(ctx).networks.get(network_id)
    network.disconnect(container_id, force=force)
    return {"status": "disconnected", "network": network_id, "container": container_id}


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
        output_schemas.docker_to_dict(volume, format=format)
        for volume in _client(ctx).volumes.list()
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
    return output_schemas.docker_to_dict(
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
    return output_schemas.docker_to_dict(volume)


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


@tool(
    description="Prune unused Docker networks",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_network_prune(
    ctx: Context[AppContext],
    filters: Annotated[
        PruneFilters | None, Field(description="Filter networks to prune")
    ] = None,
) -> dict[str, Any]:
    payload = _client(ctx).networks.prune(filters=_engine_filters(filters))
    return _prune_result(payload, "NetworksDeleted")


@tool(
    description="Prune unused Docker volumes",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_volume_prune(
    ctx: Context[AppContext],
    filters: Annotated[
        PruneFilters | None, Field(description="Filter volumes to prune")
    ] = None,
) -> dict[str, Any]:
    payload = _client(ctx).volumes.prune(filters=_engine_filters(filters))
    return _prune_result(payload, "VolumesDeleted")
