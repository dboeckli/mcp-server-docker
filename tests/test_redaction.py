from mcp_server_docker.redaction import (
    redact_compose_config,
    redact_env,
    redact_error,
)


def test_redact_env_hides_values_without_mutating_input():
    attrs = {
        "Config": {"Env": ["SECRET=abc", "URL=http://x?token=1", "FLAG"]},
        "ContainerConfig": {"Env": ["TOKEN=a=b"]},
        "Other": {"Env": ["KEEP=1"]},
    }

    redacted = redact_env(attrs)

    assert redacted["Config"]["Env"] == [
        "SECRET=<redacted>",
        "URL=<redacted>",
        "<redacted>",
    ]
    assert redacted["ContainerConfig"]["Env"] == ["TOKEN=<redacted>"]
    assert redacted["Other"]["Env"] == ["KEEP=1"]
    assert attrs["Config"]["Env"][0] == "SECRET=abc"


def test_redact_error_hides_sockets_urls_paths_and_env_values(monkeypatch):
    monkeypatch.setenv("DOCKER_AUTH_TOKEN", "debugtokenvalue")
    message = (
        "connection to unix:///var/run/docker.sock failed "
        "for tcp://user:secret@10.0.0.5:2375 "
        "(cert /etc/docker/ca.pem, token debugtokenvalue)"
    )

    redacted = redact_error(message)

    assert "docker.sock" not in redacted
    assert "user:secret" not in redacted
    assert "debugtokenvalue" not in redacted
    assert "/etc/docker/ca.pem" not in redacted
    assert "unix://<redacted>" in redacted
    assert "tcp://<redacted>@10.0.0.5:2375" in redacted
    assert "cert <redacted-path>" in redacted
    assert "token <redacted>" in redacted


def test_redact_error_keeps_short_docker_env_values(monkeypatch):
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")

    assert redact_error("HTTP/1.1 request failed") == "HTTP/1.1 request failed"


def test_redact_error_hides_windows_paths():
    assert redact_error(r"open C:\Users\me\.docker\config.json: denied") == (
        "open <redacted-path>: denied"
    )


def test_redact_compose_config_hides_dict_and_list_values_without_mutating_input():
    config = {
        "name": "demo",
        "secrets": {"db_password": {"name": "demo_db", "file": "/run/secret"}},
        "x-extra": {"token": "x", "nested": {"list": ["y"]}, "retries": 3},
        "services": {
            "app": {
                "image": "alpine",
                "environment": {"SECRET": "abc", "EMPTY": None},
                "labels": {"com.example.token": "secret-label", "EMPTY": None},
                "command": ["sh", "-c", "echo secret"],
                "entrypoint": "sh -c",
                "secrets": [{"source": "db_password", "target": "/run/secrets/db"}],
                "x-service": ["secret"],
                "build": {
                    "context": ".",
                    "args": {"BUILD_TOKEN": "xyz", "EMPTY_ARG": None},
                },
            },
            "worker": {
                "environment": ["TOKEN=a=b", "PLAIN", None],
                "labels": ["role=secret", "PLAIN", None],
                "command": "echo secret",
                "build": {"args": ["ARG_ONE=1", "ARG_NONE", None]},
            },
            "string-build": {"build": "."},
            "scalar": "ignored",
        },
    }

    redacted = redact_compose_config(config)

    assert redacted["name"] == "demo"
    assert redacted["secrets"] == {
        "db_password": {"name": "<redacted>", "file": "<redacted>"}
    }
    assert redacted["x-extra"] == {
        "token": "<redacted>",
        "nested": {"list": ["<redacted>"]},
        "retries": 3,
    }
    assert redacted["services"]["app"]["environment"] == {
        "SECRET": "<redacted>",
        "EMPTY": None,
    }
    assert redacted["services"]["app"]["labels"] == {
        "com.example.token": "<redacted>",
        "EMPTY": None,
    }
    assert redacted["services"]["app"]["command"] == [
        "<redacted>",
        "<redacted>",
        "<redacted>",
    ]
    assert redacted["services"]["app"]["entrypoint"] == "<redacted>"
    assert redacted["services"]["app"]["secrets"] == [
        {"source": "<redacted>", "target": "<redacted>"}
    ]
    assert redacted["services"]["app"]["x-service"] == ["<redacted>"]
    assert redacted["services"]["app"]["build"]["args"] == {
        "BUILD_TOKEN": "<redacted>",
        "EMPTY_ARG": None,
    }
    assert redacted["services"]["app"]["build"]["context"] == "."
    assert redacted["services"]["worker"]["environment"] == [
        "TOKEN=<redacted>",
        "<redacted>",
        None,
    ]
    assert redacted["services"]["worker"]["labels"] == [
        "role=<redacted>",
        "<redacted>",
        None,
    ]
    assert redacted["services"]["worker"]["command"] == "<redacted>"
    assert redacted["services"]["worker"]["build"]["args"] == [
        "ARG_ONE=<redacted>",
        "<redacted>",
        None,
    ]
    assert redacted["services"]["string-build"] == {"build": "."}
    assert redacted["services"]["scalar"] == "ignored"
    assert config["services"]["app"]["environment"]["SECRET"] == "abc"
    assert config["services"]["app"]["labels"]["com.example.token"] == "secret-label"


def test_redact_compose_config_handles_missing_or_invalid_services():
    assert redact_compose_config({"name": "demo"}) == {"name": "demo"}
    assert redact_compose_config({"services": ["not-a-map"]}) == {
        "services": ["not-a-map"]
    }
