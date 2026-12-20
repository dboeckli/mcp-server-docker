# Glossary

Domain terms used across this repo. Engineering skills should use this vocabulary when writing issues, specs, proposals, and test names.

- **Tool** — an MCP tool registered under the `docker_*` prefix (for example `docker_run_container`). Tools are defined in the modules under `src/mcp_server_docker/` and registered at import time.
- **Tool group** — a module that owns a related set of tools (`containers`, `images`, `networks_volumes`, `buildx`, `compose`, `system`).
- **Safety mode** — an import-time setting that changes the registered tool surface: `--read-only`, `--disable-destructive`, or per-tool enable/disable lists. Disabled tools are not registered at all.
- **Read-only tool** — a tool that only inspects Docker state and sets `ToolAnnotations(read_only_hint=True)`.
- **Destructive tool** — a tool that mutates or removes Docker resources and sets `destructive_hint=True`; it is absent under `--read-only` and `--disable-destructive`.
- **Summary / full format** — serializer formats for Docker models: list tools default to `summary`, single-object tools to `full`. `full` caps each `Health.Log` entry at 500 characters.
- **Redaction** — removing secrets and host details from output, especially `Config.Env` and resolved Compose environment/build-arg values. Inspect tools must use `redact_env()`.
- **Bounded output** — text output capped to a fixed size (logs and attached runs keep the last 20 KiB) with a `truncated` flag and `bytes` count.
- **Preserve mode** — `docker_recreate_container(preserve_configuration=true)` recreating a container from its inspected configuration, with image preflight, rollback on failure, running-state preservation, and rejection of explicit overrides.
- **Legacy recreate** — the default `docker_recreate_container` behavior: stop, remove, run.
- **Downstream project** — this repository continues `ckreiling/mcp-server-docker` independently; fixes are not contributed upstream.
