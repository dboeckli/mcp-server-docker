"""Shared MCP server runtime: app, settings, lifespan and tool registration."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Any

import docker
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult, TextContent

from mcp_server_docker._version import __version__
from mcp_server_docker.redaction import redact_error
from mcp_server_docker.settings import ServerSettings, is_tool_enabled


@dataclass
class AppContext:
    """State made available to handlers for one running server."""

    docker: docker.DockerClient


_SERVER_NAME = "docker-server"


def _client(ctx: Context[AppContext]) -> docker.DockerClient:
    return ctx.request_context.lifespan_context.docker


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
            except MCPError:
                raise
            except ToolRuntimeError as exc:
                message = redact_error(str(exc))
                if message == str(exc):
                    raise
                raise ToolRuntimeError(message) from exc
            except ToolError:
                raise
            except Exception as exc:
                raise ToolRuntimeError(redact_error(str(exc))) from exc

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
