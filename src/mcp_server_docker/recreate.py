"""Container recreation and rollback logic."""

from collections.abc import Mapping
from copy import deepcopy
from typing import Annotated, Any, NoReturn

import docker
from docker.models.containers import Container
from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_server_docker import output_schemas
from mcp_server_docker.helpers import _normalize_ports, _run_result
from mcp_server_docker.models import (
    ContainerCommand,
    ContainerID,
    ContainerLabels,
    Entrypoint,
    Environment,
    ImageName,
    NetworkName,
    PortBindings,
    VolumeMappings,
)
from mcp_server_docker.runtime import AppContext, _client, tool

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


def _reject_preserve_overrides(*, detach: bool | None = None, **overrides: Any) -> None:
    provided = sorted(name for name, value in overrides.items() if value is not None)
    if detach is not None:
        provided = sorted([*provided, "detach"])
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
    return output_schemas.docker_to_dict(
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
    detach: Annotated[
        bool | None,
        Field(
            description=(
                "Run container in the background (default true; legacy mode only)"
            )
        ),
    ] = None,
    entrypoint: Entrypoint = None,
    command: ContainerCommand = None,
    network: NetworkName = None,
    environment: Environment = None,
    ports: PortBindings = None,
    volumes: VolumeMappings = None,
    labels: ContainerLabels = None,
    auto_remove: Annotated[
        bool | None,
        Field(
            description=(
                "Automatically remove the container (default false; legacy mode only)"
            )
        ),
    ] = None,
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
            detach=detach,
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
    effective_detach = True if detach is None else detach
    effective_auto_remove = False if auto_remove is None else auto_remove
    old = client.containers.get(target)
    old.stop()
    old.remove()
    result = client.containers.run(
        image=image,
        detach=effective_detach,
        name=name,
        entrypoint=entrypoint,
        command=command,
        network=network,
        environment=environment,
        ports=_normalize_ports(ports),
        volumes=volumes,
        labels=labels,
        auto_remove=effective_auto_remove,
    )
    return _run_result(result, detach=effective_detach)
