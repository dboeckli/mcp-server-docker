import pytest

import mcp_server_docker.server as server_module


@pytest.mark.integration
def test_buildx_logs_returns_logs_for_full_ref(build_record):
    logs = server_module.docker_buildx_logs(build_record["ref"])
    assert logs["output"].strip()
    assert "hello.txt" in logs["output"]
    assert logs["truncated"] is False


@pytest.mark.integration
def test_buildx_logs_returns_logs_for_bare_id(build_record):
    logs = server_module.docker_buildx_logs(build_record["build_id"])
    assert logs["output"].strip()
    assert "hello.txt" in logs["output"]
    assert logs["truncated"] is False


@pytest.mark.integration
def test_buildx_logs_unknown_ref_raises(build_record):
    with pytest.raises(RuntimeError, match=r"(?i)no record found|not found|unknown"):
        server_module.docker_buildx_logs("mcp-server-docker-does-not-exist")


@pytest.mark.integration
def test_run_docker_merges_stderr_for_buildx_logs(build_record):
    output = server_module._run_docker(
        "buildx", "history", "logs", build_record["build_id"], combine_stderr=True
    )
    assert output.strip()
    assert "hello.txt" in output


@pytest.mark.integration
def test_buildx_du_reports_the_current_builder(build_record):
    usage = server_module.docker_buildx_du()
    assert usage
    current = next(item for item in usage if item["current"])
    assert "error" not in current
    assert current["total"]


@pytest.mark.integration
def test_buildx_inspect_returns_builder_details(buildx_history_ready):
    output = server_module.docker_buildx_inspect()
    assert "Driver:" in output["output"]
    assert output["truncated"] is False
