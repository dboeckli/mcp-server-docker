from pathlib import Path

import pytest

import mcp_server_docker.server as server_module

COMPOSE_FILE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "compose"
    / "minimal"
    / "docker-compose.yml"
)


@pytest.mark.integration
def test_compose_config_redacts_secrets_and_ps_uses_project(docker_daemon):
    config = server_module.docker_compose_config(
        files=[str(COMPOSE_FILE)], project="mcp-server-docker-it"
    )
    assert config["services"]["app"]["environment"]["SECRET_TOKEN"] == "<redacted>"
    assert config["services"]["app"]["build"]["args"]["BUILD_SECRET"] == "<redacted>"
    assert "super-secret" not in str(config)
    assert "build-secret" not in str(config)

    entries = server_module.docker_compose_ps(
        files=[str(COMPOSE_FILE)], project="mcp-server-docker-it"
    )
    assert entries == []

    logs = server_module.docker_compose_logs(
        project="mcp-server-docker-it", files=[str(COMPOSE_FILE)]
    )
    assert logs == {"logs": [""], "truncated": False, "bytes": 0}
