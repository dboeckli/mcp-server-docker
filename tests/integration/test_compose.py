import uuid
from pathlib import Path

import pytest

import mcp_server_docker.server as server_module

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "compose"
COMPOSE_FILE = FIXTURES / "minimal" / "docker-compose.yml"
LIFECYCLE_FILE = FIXTURES / "lifecycle" / "docker-compose.yml"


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


@pytest.mark.integration
def test_compose_up_and_down_with_lifecycle_fixture(docker_daemon):
    project = f"mcp-server-docker-it-{uuid.uuid4().hex[:12]}"
    try:
        up = server_module.docker_compose_up(
            files=[str(LIFECYCLE_FILE)], project=project
        )
        assert up["status"] == "started"
        assert up["truncated"] is False
        entries = server_module.docker_compose_ps(
            files=[str(LIFECYCLE_FILE)], project=project
        )
        assert len(entries) == 1
    finally:
        down = server_module.docker_compose_down(
            files=[str(LIFECYCLE_FILE)], project=project, volumes=True
        )
    assert down["status"] == "removed"
    assert (
        server_module.docker_compose_ps(files=[str(LIFECYCLE_FILE)], project=project)
        == []
    )


@pytest.mark.integration
def test_compose_pull_with_lifecycle_fixture(docker_daemon):
    result = server_module.docker_compose_pull(
        files=[str(LIFECYCLE_FILE)], project="mcp-server-docker-it-pull"
    )
    assert result["status"] == "pulled"
    assert result["truncated"] is False
