import copy
import os
import re
from typing import Any

_REDACTED = "<redacted>"
_REDACTED_PATH = "<redacted-path>"
_ENV_SECTIONS = ("Config", "ContainerConfig")
_URL_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")
_SOCKET = re.compile(r"(?P<scheme>unix|npipe)://[^\s)'\",]+")
_PATH = re.compile(r"(?<![\w:/])(?:[A-Za-z]:[\\/]|/)[^\s)'\":,]+")
_ENV_PREFIX = "DOCKER_"
_MIN_ENV_VALUE_LENGTH = 4


def _redact_entry(entry: Any) -> str:
    if not isinstance(entry, str) or "=" not in entry:
        return _REDACTED
    key, _, _ = entry.partition("=")
    return f"{key}={_REDACTED}"


def redact_env(attrs: dict[str, Any]) -> dict[str, Any]:
    redacted = copy.deepcopy(attrs)
    for section in _ENV_SECTIONS:
        config = redacted.get(section)
        if not isinstance(config, dict):
            continue
        env = config.get("Env")
        if isinstance(env, list):
            config["Env"] = [_redact_entry(entry) for entry in env]
    return redacted


def _redact_compose_values(section: Any) -> Any:
    if isinstance(section, dict):
        return {
            key: None if value is None else _REDACTED for key, value in section.items()
        }
    if isinstance(section, list):
        return [None if entry is None else _redact_entry(entry) for entry in section]
    return section


def _redact_compose_tree(value: Any) -> Any:
    if isinstance(value, str):
        return _REDACTED
    if isinstance(value, dict):
        return {key: _redact_compose_tree(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_compose_tree(item) for item in value]
    return value


def _redact_compose_extensions(mapping: dict[str, Any]) -> None:
    for key in list(mapping):
        if key.startswith("x-"):
            mapping[key] = _redact_compose_tree(mapping[key])


def redact_compose_config(config: dict[str, Any]) -> dict[str, Any]:
    redacted = copy.deepcopy(config)
    _redact_compose_extensions(redacted)
    if "secrets" in redacted:
        redacted["secrets"] = _redact_compose_tree(redacted["secrets"])
    services = redacted.get("services")
    if not isinstance(services, dict):
        return redacted
    for service in services.values():
        if not isinstance(service, dict):
            continue
        _redact_compose_extensions(service)
        for field in ("environment", "labels"):
            if field in service:
                service[field] = _redact_compose_values(service[field])
        build = service.get("build")
        if isinstance(build, dict) and "args" in build:
            build["args"] = _redact_compose_values(build["args"])
        for field in ("command", "entrypoint", "secrets"):
            if field in service:
                service[field] = _redact_compose_tree(service[field])
    return redacted


def redact_error(message: str) -> str:
    """Remove host, socket, certificate paths and Docker env values from errors.

    Docker env values shorter than four characters are kept to avoid replacing
    ordinary error text such as small numbers.
    """
    redacted = message
    for name, value in os.environ.items():
        if name.startswith(_ENV_PREFIX) and len(value) >= _MIN_ENV_VALUE_LENGTH:
            redacted = redacted.replace(value, _REDACTED)
    redacted = _URL_USERINFO.sub(r"\g<scheme>" + _REDACTED + "@", redacted)
    redacted = _SOCKET.sub(r"\g<scheme>://" + _REDACTED, redacted)
    return _PATH.sub(_REDACTED_PATH, redacted)
