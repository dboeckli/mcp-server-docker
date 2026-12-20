"""Docker Compose prompt and read-only inspection tools."""

import json
import subprocess
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import Field

from mcp_server_docker import output_schemas
from mcp_server_docker.helpers import (
    _CLI_ENCODING,
    _bounded_log_output,
    _bounded_text_result,
    _clamp,
    _parse_json_stream,
    _run_docker,
)
from mcp_server_docker.redaction import redact_compose_config
from mcp_server_docker.runtime import app, tool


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
{json.dumps([output_schemas.docker_to_dict(c) for c in existing_containers], indent=2)}
<END CONTAINERS>
<BEGIN VOLUMES>
{json.dumps([output_schemas.docker_to_dict(v) for v in volumes], indent=2)}
<END VOLUMES>
<BEGIN NETWORKS>
{json.dumps([output_schemas.docker_to_dict(n) for n in networks], indent=2)}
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


_COMPOSE_TIMEOUT_LIMITS = (1, 3600)
_COMPOSE_DEFAULT_TIMEOUT = 60
_COMPOSE_UP_TIMEOUT_DEFAULT = 600
_COMPOSE_DOWN_TIMEOUT_DEFAULT = 60
_COMPOSE_PULL_TIMEOUT_DEFAULT = 1800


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


def _run_compose(args: list[str], *, subcommand: str, timeout: int) -> str:
    try:
        return _run_docker(*args, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"docker compose {subcommand} timed out after {timeout}s"
        ) from exc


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
    timeout_seconds: Annotated[
        int, Field(description="Maximum Compose CLI run time in seconds (1-3600)")
    ] = _COMPOSE_DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    args = _compose_args(files, project, "ps", "--format", "json")
    if all:
        args.append("--all")
    timeout = _clamp(timeout_seconds, _COMPOSE_TIMEOUT_LIMITS)
    return _parse_json_stream(_run_compose(args, subcommand="ps", timeout=timeout))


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
    timeout_seconds: Annotated[
        int, Field(description="Maximum Compose CLI run time in seconds (1-3600)")
    ] = _COMPOSE_DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    timeout = _clamp(timeout_seconds, _COMPOSE_TIMEOUT_LIMITS)
    output = _run_compose(
        _compose_args(files, project, "config", "--format", "json"),
        subcommand="config",
        timeout=timeout,
    )
    try:
        payload = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError("docker compose config returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise TypeError("docker compose config returned unexpected JSON")
    return redact_compose_config(payload)


_COMPOSE_LOG_TAIL_LIMITS = (1, 10000)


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
        int,
        Field(description="Number of lines to show from the end (1-10000)"),
    ] = 100,
    timeout_seconds: Annotated[
        int, Field(description="Maximum Compose CLI run time in seconds (1-3600)")
    ] = _COMPOSE_DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    tail = _clamp(tail, _COMPOSE_LOG_TAIL_LIMITS)
    timeout = _clamp(timeout_seconds, _COMPOSE_TIMEOUT_LIMITS)
    args = _compose_args(
        files, project, "logs", "--no-color", "--tail", str(tail), *(services or [])
    )
    output = _run_compose(args, subcommand="logs", timeout=timeout)
    return _bounded_log_output(output.encode(_CLI_ENCODING, errors="replace"))


@tool(
    description="Start a Docker Compose project in detached mode",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
def docker_compose_up(
    files: Annotated[
        list[str] | None, Field(description="Compose file paths (host paths)")
    ] = None,
    project: Annotated[str | None, Field(description="Compose project name")] = None,
    services: Annotated[
        list[str] | None, Field(description="Services to start")
    ] = None,
    build: Annotated[
        bool, Field(description="Build images before starting containers")
    ] = False,
    timeout_seconds: Annotated[
        int, Field(description="Maximum Compose CLI run time in seconds (1-3600)")
    ] = _COMPOSE_UP_TIMEOUT_DEFAULT,
) -> dict[str, Any]:
    timeout = _clamp(timeout_seconds, _COMPOSE_TIMEOUT_LIMITS)
    args = _compose_args(files, project, "up", "-d")
    if build:
        args.append("--build")
    args += services or []
    output = _run_compose(args, subcommand="up", timeout=timeout)
    return {"status": "started", **_bounded_text_result(output)}


@tool(
    description="Stop and remove a Docker Compose project",
    annotations=ToolAnnotations(
        destructive_hint=True, idempotent_hint=False, open_world_hint=False
    ),
)
def docker_compose_down(
    files: Annotated[
        list[str] | None, Field(description="Compose file paths (host paths)")
    ] = None,
    project: Annotated[str | None, Field(description="Compose project name")] = None,
    volumes: Annotated[
        bool,
        Field(description="Also remove named volumes declared in the Compose file"),
    ] = False,
    timeout_seconds: Annotated[
        int, Field(description="Maximum Compose CLI run time in seconds (1-3600)")
    ] = _COMPOSE_DOWN_TIMEOUT_DEFAULT,
) -> dict[str, Any]:
    timeout = _clamp(timeout_seconds, _COMPOSE_TIMEOUT_LIMITS)
    args = _compose_args(files, project, "down")
    if volumes:
        args.append("--volumes")
    output = _run_compose(args, subcommand="down", timeout=timeout)
    return {"status": "removed", **_bounded_text_result(output)}


@tool(
    description="Pull images for a Docker Compose project",
    annotations=ToolAnnotations(
        destructive_hint=False, idempotent_hint=False, open_world_hint=True
    ),
)
def docker_compose_pull(
    files: Annotated[
        list[str] | None, Field(description="Compose file paths (host paths)")
    ] = None,
    project: Annotated[str | None, Field(description="Compose project name")] = None,
    services: Annotated[list[str] | None, Field(description="Services to pull")] = None,
    timeout_seconds: Annotated[
        int, Field(description="Maximum Compose CLI run time in seconds (1-3600)")
    ] = _COMPOSE_PULL_TIMEOUT_DEFAULT,
) -> dict[str, Any]:
    timeout = _clamp(timeout_seconds, _COMPOSE_TIMEOUT_LIMITS)
    args = _compose_args(files, project, "pull", *(services or []))
    output = _run_compose(args, subcommand="pull", timeout=timeout)
    return {"status": "pulled", **_bounded_text_result(output)}
