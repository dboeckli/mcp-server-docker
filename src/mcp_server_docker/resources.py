"""MCP resources exposed by the Docker server."""

from typing import Any

from mcp.server.mcpserver import Context

from mcp_server_docker.helpers import (
    _bounded_text_result,
    _decode_cli_output,
    _one_shot_stats,
)
from mcp_server_docker.runtime import _client, app


@app.resource(
    "docker://containers/{container_id}/logs",
    name="Container logs",
    description="Live logs for a container",
    mime_type="text/plain",
)
def container_logs(container_id: str, ctx: Context) -> str:
    container = _client(ctx).containers.get(container_id)
    raw = _decode_cli_output(container.logs(tail=100))
    return _bounded_text_result(raw)["output"]


@app.resource(
    "docker://containers/{container_id}/stats",
    name="Container stats",
    description="Live resource usage stats for a container",
    mime_type="application/json",
)
def container_stats_resource(container_id: str, ctx: Context) -> dict[str, Any]:
    return _one_shot_stats(_client(ctx), container_id)
