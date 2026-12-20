"""Shared Docker SDK/CLI helpers, output bounds and stream processing."""

import json
import queue
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterable, Mapping
from typing import Any

import docker

from mcp_server_docker import output_schemas
from mcp_server_docker.models import ListContainersFilters
from mcp_server_docker.runtime import ToolRuntimeError


def _container_label_filters(
    filters: ListContainersFilters | None,
) -> dict[str, dict[str, bool]] | None:
    """Encode container label filters in the map form the Docker CLI uses.

    docker-py's convert_filters() sends {"label": ["key=value"]}. Docker Desktop
    only reveals the containers it hides (Kubernetes pods) for the map form
    {"label": {"key=value": true}}, so filtered listings use the raw API.
    """
    if filters is None or not filters.label:
        return None
    return {"label": dict.fromkeys(filters.label, True)}


def _normalize_ports(
    ports: dict[str, int | list[int | str] | None] | None,
) -> dict[str, Any] | None:
    """Restore docker-py's ``(host_ip, host_port)`` tuple from a JSON array.

    MCP clients can only send arrays, so the schema accepts a two-item list for
    the host-IP form and this converts it back before the SDK sees it.
    """
    if ports is None:
        return None
    normalized: dict[str, Any] = {}
    for container_port, binding in ports.items():
        if (
            isinstance(binding, list)
            and len(binding) == 2
            and isinstance(binding[0], str)
            and isinstance(binding[1], int)
        ):
            normalized[container_port] = (binding[0], binding[1])
        else:
            normalized[container_port] = binding
    return normalized


_CLI_ENCODING = "utf-8"


def _decode_cli_output(data: bytes) -> str:
    """Decode CLI or container output as UTF-8, replacing malformed bytes."""
    return data.decode(_CLI_ENCODING, errors="replace")


MAX_ATTACHED_TEXT_BYTES = 20 * 1024


def _run_result(value: Any, *, detach: bool) -> dict[str, Any]:
    """Normalize Docker SDK run results for attached and detached execution."""
    if detach:
        return output_schemas.docker_to_dict(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        total = len(raw)
        selected = (
            raw[-MAX_ATTACHED_TEXT_BYTES:] if total > MAX_ATTACHED_TEXT_BYTES else raw
        )
        return {
            "mode": "attached",
            "output": _decode_cli_output(selected),
            "truncated": total > MAX_ATTACHED_TEXT_BYTES,
            "bytes": total,
        }
    raise TypeError(f"Attached Docker run returned unexpected type: {type(value)}")


MAX_LOG_TEXT_BYTES = 20 * 1024


def _bounded_text_result(output: str) -> dict[str, Any]:
    """Return a bounded text suffix with the original byte count."""
    raw = output.encode(_CLI_ENCODING, errors="replace")
    total = len(raw)
    selected = raw[-MAX_LOG_TEXT_BYTES:] if total > MAX_LOG_TEXT_BYTES else raw
    return {
        "output": _decode_cli_output(selected),
        "truncated": total > MAX_LOG_TEXT_BYTES,
        "bytes": total,
    }


def _bounded_log_output(raw: bytes) -> dict[str, Any]:
    """Return a bounded text suffix with original size and truncation evidence."""
    total = len(raw)
    selected = raw[-MAX_LOG_TEXT_BYTES:] if total > MAX_LOG_TEXT_BYTES else raw
    return {
        "logs": _decode_cli_output(selected).split("\n"),
        "truncated": total > MAX_LOG_TEXT_BYTES,
        "bytes": total,
    }


def _run_docker(
    *args: str, combine_stderr: bool = False, timeout: float | None = None
) -> str:
    """Run the docker CLI and return stdout, raising on failure."""
    executable = shutil.which("docker")
    if executable is None:
        raise RuntimeError("docker CLI not found on PATH")
    result = subprocess.run(
        [executable, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if combine_stderr else subprocess.PIPE,
        text=True,
        encoding=_CLI_ENCODING,
        errors="replace",
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr if result.stderr is not None else result.stdout
        raise RuntimeError(detail.strip() or f"docker {' '.join(args)} failed")
    return result.stdout


def _run_docker_captured(
    *args: str, timeout: float | None = None
) -> tuple[int | None, str, bool]:
    """Run the docker CLI and return exit code, combined output and timeout flag."""
    executable = shutil.which("docker")
    if executable is None:
        raise RuntimeError("docker CLI not found on PATH")
    try:
        result = subprocess.run(
            [executable, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding=_CLI_ENCODING,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = _decode_cli_output(output)
        return None, output, True
    return result.returncode, result.stdout, False


def _parse_json_stream(output: str) -> list[dict[str, Any]]:
    """Parse buildx output from a JSON document or a JSON-lines stream."""
    text = output.strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(data, dict):
        return [data]
    if isinstance(data, list) and all(isinstance(item, dict) for item in data):
        return data
    raise RuntimeError("unexpected JSON output")


class _TailBuffer:
    """Thread-safe bounded text tail with byte accounting."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tail = bytearray()
        self._bytes = 0

    def add(self, text: str) -> None:
        if not text:
            return
        raw = text.encode(_CLI_ENCODING, errors="replace")
        with self._lock:
            self._bytes += len(raw)
            self._tail.extend(raw)
            if len(self._tail) > MAX_LOG_TEXT_BYTES:
                del self._tail[:-MAX_LOG_TEXT_BYTES]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            raw = bytes(self._tail)
            total = self._bytes
        return {
            "output": _decode_cli_output(raw),
            "truncated": total > len(raw),
            "bytes": total,
        }


def _tail_text(buffer: _TailBuffer) -> str:
    return buffer.snapshot()["output"].strip() or "<no output>"


def _stream_log_line(chunk: Mapping[str, Any]) -> str:
    if "error" in chunk:
        return str(chunk["error"])
    if "stream" in chunk:
        return str(chunk["stream"]).rstrip("\n")
    parts = [str(chunk.get("status") or ""), str(chunk.get("id") or "")]
    line = " ".join(part for part in parts if part)
    return line or json.dumps(chunk, default=str)


def _consume_stream(
    stream_factory: Callable[[], Iterable[Mapping[str, Any]]],
    buffer: _TailBuffer,
    label: str,
    on_chunk: Callable[[Mapping[str, Any]], None] | None = None,
) -> None:
    """Consume a progress stream, buffering a tail and raising on error chunks."""
    try:
        for chunk in stream_factory():
            line = _stream_log_line(chunk)
            if line:
                buffer.add(f"{line}\n")
            if on_chunk is not None:
                on_chunk(chunk)
            if "error" in chunk:
                raise ToolRuntimeError(
                    f"{label} failed: {chunk['error']}\n{_tail_text(buffer)}"
                )
    except ToolRuntimeError:
        raise
    except Exception as exc:
        raise ToolRuntimeError(f"{label} failed: {exc}\n{_tail_text(buffer)}") from exc


def _run_stream_with_timeout(
    consume: Callable[[], Any],
    timeout_seconds: int,
    timeout_message: Callable[[], str],
) -> Any:
    """Run a stream consumer in a worker thread so the caller can time out."""
    outcome: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

    def work() -> None:
        try:
            outcome.put((True, consume()))
        except Exception as exc:  # noqa: BLE001 - relay every failure to the caller
            outcome.put((False, exc))

    threading.Thread(target=work, daemon=True).start()
    try:
        succeeded, value = outcome.get(timeout=timeout_seconds)
    except queue.Empty:
        raise ToolRuntimeError(timeout_message()) from None
    if not succeeded:
        raise value
    return value


def _clamp(value: int, bounds: tuple[int, int]) -> int:
    lower, upper = bounds
    return max(lower, min(int(value), upper))


def _prune_result(payload: Mapping[str, Any], deleted_key: str) -> dict[str, Any]:
    """Normalize a Docker prune response to deleted objects and reclaimed bytes."""
    return {
        "deleted": payload.get(deleted_key) or [],
        "space_reclaimed": payload.get("SpaceReclaimed", 0),
    }


def _one_shot_stats(client: docker.DockerClient, container_id: str) -> dict[str, Any]:
    return client.containers.get(container_id).stats(stream=False)
