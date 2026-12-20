"""Pydantic filter models and shared tool argument aliases."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

_LABEL_FILTER_DESCRIPTION = "Filter by label, either `key` or `key=value` format"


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


class PruneFilters(BaseModel):
    label: list[str] | None = Field(None, description=_LABEL_FILTER_DESCRIPTION)
    until: str | None = Field(
        None, description="Only prune objects older than this timestamp or duration"
    )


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


def _engine_filters(model: BaseModel | None) -> dict[str, Any] | None:
    """Drop unset filter fields instead of sending them to the engine as null."""
    if model is None:
        return None
    return model.model_dump(exclude_none=True) or None
