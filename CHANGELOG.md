# Changelog

Notable changes in this fork. Older releases are documented on
[GitHub Releases](https://github.com/dboeckli/mcp-server-docker/releases).

## [0.17.0] - 2026-12-20

### Added

- Buildx builder lifecycle tools: `docker_buildx_create`,
  `docker_buildx_use` and `docker_buildx_rm` (`rm` is destructive and gated by
  the safety modes). Tool counts are now 60 total / 26 read-only / 44 without
  destructive tools.

### Documentation

- Added Matt Pocock skills setup: `docs/agents/` (`issue-tracker.md`,
  `triage-labels.md`, `domain.md`), `## Agent skills` block in `AGENTS.md`,
  `GLOSSARY.md` and `docs/adr/`. Triage roles map `ready-for-agent` to the
  existing `ready` label.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.17.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.17.0` for `linux/amd64`
  and `linux/arm64`

## [0.16.0] - 2026-12-20

### Added

- Compose lifecycle and image tools: `docker_compose_up` (detached, optional
  `services`/`build`, timeout), `docker_compose_down` (opt-in `volumes`,
  destructive), and `docker_compose_pull` (optional `services`, bounded
  timeout/output).
- Docker tools: `docker_network_prune`, `docker_network_connect`,
  `docker_network_disconnect`, `docker_image_tag`, `docker_container_commit`,
  and `docker_container_pause`/`docker_container_unpause`.
- Prune filters (`label`, `until`) for container, image, volume and network
  prune tools; `docker_image_prune` also accepts `all=true` for non-dangling
  unused images.
- `docker_push_image` streams progress into `{output, truncated, bytes}` and
  enforces `timeout_seconds`; Compose CLI tools accept `timeout_seconds`.
- Extended `docker_compose_config` redaction for labels, command/entrypoint,
  secret references/definitions and `x-*` extension strings.
- Tool counts are now 57 total / 26 read-only / 42 without destructive tools.

### Fixed

- Global error redaction in the shared tool wrapper (credentials, sockets,
  certificate paths and `DOCKER_*` values).
- Destructive gating tightened: `docker_build_image` and
  `docker_container_exec` are annotated destructive and absent under
  `--disable-destructive`/`--read-only`.
- Bounded remaining output paths (Buildx logs/inspect, container logs resource),
  consistent health-log truncation marker, Buildx du per-builder JSON errors,
  sub-second events window, Compose log tail clamping, and explicit detach /
  auto_remove rejection in recreate preserve mode.
- Documentation and hooks aligned; upstream tracking removed; README Buildx tool
  list completed.

### Tooling

- Added issue templates (`new-tool`, `bug`, `docs-chore`) with mandatory
  checklists, plus the `ready` Definition-of-Ready label workflow for agents.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.16.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.16.0` for `linux/amd64`
  and `linux/arm64`
- MCP Registry entry `io.github.dboeckli/mcp-server-docker`

## [0.15.1] - 2026-12-20

### Fixed

- `docker_compose_logs` now accepts the same optional `files`/`project`
  resolution as the other Compose tools, matching the documented behaviour.
- `docker_recreate_container` rejects an explicit `detach` in
  `preserve_configuration=true` mode; legacy `detach=false` now returns the
  attached `{mode, output, truncated, bytes}` shape instead of failing.
- `docker_container_health` caps its last health-log output at 500 characters
  via the shared `HEALTH_LOG_ENTRY_CAP`.
- Documentation aligned for Compose logs, Buildx raw text output, short
  `DOCKER_*` redaction values, tool response fields, Buildx du/history shapes
  and the git hooks; removed the stale Dockerfile database comment and the
  unrelated `apifirst-sb` branch exception.

### Changed

- Split `server.py` into cohesive modules (runtime, helpers, models, resources
  and tool groups); `server.py` remains the compatibility facade.
- Git hooks share the attribution pattern in `.githooks/attribution-pattern.sh`.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.15.1`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.15.1` for `linux/amd64`
  and `linux/arm64`
- MCP Registry entry `io.github.dboeckli/mcp-server-docker`

## [0.15.0] - 2026-12-20

### Added

- Read-only Docker Compose inspection tools: `docker_compose_ps` lists project
  containers (with `all` for stopped ones), `docker_compose_config` returns the
  resolved `config --format json` document with `services.*.environment` and
  `services.*.build.args` values redacted, and `docker_compose_logs` returns
  bounded `{logs, truncated, bytes}` output (last 20 KiB). All three accept
  `files` and/or `project`, stay available under `--read-only`, and surface
  Compose CLI errors unchanged. Tool counts are now 47 total / 26 read-only /
  36 without destructive tools.
- Documentation for the Compose plugin requirement and the host-path limitation
  for sandboxed servers.

### Tooling

- Renovate dependency updates: refreshed `uv.lock` lock file maintenance,
  devbox `nodejs` 26.15.0 and `uv` 0.13.13, and the updated
  `python:3.12.16-slim-bookworm` base image digest.
- Added opt-in commit-msg/pre-push git hooks and CODEOWNERS.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.15.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.15.0` for `linux/amd64`
  and `linux/arm64`
- MCP Registry entry `io.github.dboeckli/mcp-server-docker`

## [0.14.0] - 2026-11-28

### Added

- `docker_container_exec` runs an argv command in a running container without a
  shell or TTY. It returns `exit_code`, `output`, `truncated` and `bytes`,
  caps the output at the last 20 KiB, and enforces a 1-300 s timeout
  (`timeout_seconds`, default 30); a timeout is an error and the process may
  keep running. Non-zero exit codes are returned as data. Write tool, so it is
  absent under `--read-only` and stays available under `--disable-destructive`.
- `docker_build_image` and `docker_pull_image` now surface bounded progress and
  enforce total timeouts instead of blocking indefinitely. Builds keep the last
  200 `logs` chunks (`logs_truncated`, `logs_bytes`) and default to 600 s;
  pulls add a `progress` object (`output`, `truncated`, `bytes`) and default to
  1800 s. Both accept `timeout_seconds` (1-3600), report failures with the last
  20 KiB of output, and document that the daemon operation may continue after a
  timeout. `docker_build_image` also gained `no_cache`, `platform` and
  `build_args`.
- `docker_buildx_build` closes the Buildx loop: it starts builds with tags,
  target, build args, cache import/export, platform and optional `no_cache`,
  and returns the `buildx.build.ref` so `docker_buildx_logs` can follow it.
  `push` and `load` are mutually exclusive and `push` needs a tag. Builds are
  bounded by `timeout_seconds` (default 600, 1-3600); failures and timeouts
  include the last 20 KiB of output. Destructive, so it is absent under
  `--read-only` and `--disable-destructive`.
- Prune tools to reclaim disk space without leaving the agent session:
  `docker_system_prune` (stopped containers, unused networks, unused images
  and build cache, with opt-in anonymous volumes), `docker_container_prune`,
  `docker_image_prune`, `docker_volume_prune` and `docker_buildx_prune`. The
  SDK-backed tools return `deleted` and `space_reclaimed`; the Buildx tool
  reports per builder and keeps going when one builder fails. All five are
  annotated `destructiveHint=true`, so they are absent under
  `--disable-destructive` and `--read-only`.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.14.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.14.0` for `linux/amd64`
  and `linux/arm64`
- MCP Registry entry `io.github.dboeckli/mcp-server-docker`

## [0.13.0] - 2026-11-27

### Added

- `docker_status` health tool: checks the Docker daemon with a 2-second
  per-request timeout and always returns a structured result (`status: ok` or
  `degraded`) instead of raising. The payload carries the MCP server version,
  the Docker engine/API versions, latency and a UTC timestamp. Socket and
  certificate paths, URL credentials and `DOCKER_*` environment values are
  redacted from daemon errors. Read-only and idempotent, so it stays available
  under `--read-only` and is usable behind a gateway.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.13.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.13.0` for `linux/amd64`
  and `linux/arm64`
- MCP Registry entry `io.github.dboeckli/mcp-server-docker`

## [0.12.1] - 2026-11-27

### Changed

- Release images are built for `linux/amd64` and `linux/arm64`; pull requests
  stay single-architecture and each platform carries its own provenance and SBOM.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.12.1`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.12.1` for `linux/amd64`
  and `linux/arm64`
- MCP Registry entry `io.github.dboeckli/mcp-server-docker`

## [0.12.0] - 2026-11-27

### Added

- `--disable-destructive` (alias `--no-destructive`, env
  `MCP_SERVER_DOCKER_DISABLE_DESTRUCTIVE` / `MCP_SERVER_DOCKER_NO_DESTRUCTIVE`)
  registers every tool except the five annotated with `destructiveHint=true`, so
  an agent can create, pull, start and stop without being able to remove or
  recreate resources. `--read-only` stays the stricter mode and wins.
- `--enable-tools` and `--disable-tools` (repeatable or comma-separated, with
  `MCP_SERVER_DOCKER_ENABLE_TOOLS` / `MCP_SERVER_DOCKER_DISABLE_TOOLS`) override
  the modes per tool name; naming a tool in both lists aborts startup.
- `v*` tag builds publish SLSA provenance (`mode=max`) and an SPDX SBOM as OCI
  attestations for the GHCR image; the README explains how to inspect them.
- `registry-publish.yml` publishes `server.json` to the official MCP Registry
  once both tag workflows succeeded, replacing the manual `mcp-publisher` step.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.12.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.12.0` with SLSA provenance
  and an SPDX SBOM
- MCP Registry entry `io.github.dboeckli/mcp-server-docker`, published by the
  release workflow from now on

## [0.11.0] - 2026-11-27

### Added

- The server starts even when no Docker daemon is reachable: the client falls
  back to the SDK's default API version, so `initialize` and `tools/list`
  succeed and tool calls return a clear error instead of the process failing at
  startup. This lets MCP directories and gateways enumerate the tools before a
  daemon is available.

### Documentation and metadata

- The repository is reported as a standalone project (detached from the upstream
  fork network on 2026-11-27), with a maintenance-status section, status badges
  and repository topics; `AGENTS.md` and `docs/upstream-tracking.md` use
  standalone wording.
- `glama.json` carries the full server metadata used by MCP directory listings.
- The README contains the `mcp-name` token used by the official MCP Registry to
  verify ownership of the PyPI package.
- `server.json` carries the official MCP Registry metadata, and the image label
  `io.modelcontextprotocol.server.name` lets the registry verify the GHCR image
  as well.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.11.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.11.0`
- MCP Registry entry `io.github.dboeckli/mcp-server-docker`

## [0.10.0] - 2026-11-27

### Added

- `docker_recreate_container` accepts `preserve_configuration=true`: it rebuilds
  the container from its inspected configuration (environment, mounts/volume
  identity, networks, ports, labels, healthcheck, restart policy), checks the
  replacement image before stopping anything, restores the original
  configuration if replacement creation fails, and keeps the previous running
  state. The default stop/remove/run behaviour is unchanged.

### Documentation and metadata

- Added `NOTICE`, a README License section, the "Why this fork exists" rationale
  and an explicit independent-maintainer/affiliation disclaimer.
- `pyproject.toml` records the fork maintainer and the GPLv3 classifier;
  `glama.json` names the fork maintainer; the image ships `NOTICE`.
- Added `AGENTS.md` and `docs/upstream-tracking.md` for repository guidance and
  upstream/reference-fork tracking.

### Tooling

- CI runs SonarCloud analysis with coverage and JUnit reports in
  `target/reports/`, uploads the `test-reports` artifact and keeps the 90 %
  coverage gate.
- All GitHub Actions are pinned by full commit SHA; CI uses `uv sync` and
  `uv run` with `--locked --no-build`.
- Addressed the safe SonarCloud findings (uv flags, `dict.fromkeys`, a shared
  label-filter description, an unused parameter and split test assertions)
  without behaviour changes.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.10.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.10.0`

## [0.9.0] - 2026-11-27

### Breaking

- `docker_list_containers`, `docker_list_images` and `docker_list_volumes` now
  default to `format="summary"`, a compact `docker ps`-style row without
  health-check logs, the nested image object, labels or digests. Pass
  `format="full"` for the previous inspect-level rows.
- `docker_run_container` with `detach=false` now returns
  `{mode: "attached", output, truncated, bytes}`. Previously this path passed
  the Docker SDK log bytes to the container serializer and failed.

### Added

- `format: "summary" | "full"` on the list tools (upstream #66). `full` caps
  each `Health.Log` entry at 500 characters, so even a full listing is bounded.
- Attached `run_container` output and `docker_fetch_container_logs` are bounded
  to the last 20 KiB and report `truncated` plus the original byte count
  (upstream #69, #70); invalid UTF-8 is replaced.
- `ports` accepts JSON arrays for the `(host_ip, host_port)` form, and every
  array in the tool input schemas declares `items` (upstream #46).
- `docs/upstream-tracking.md` tracks the upstream base repository and the
  `X1pheR` reference fork, including branch-to-issue mappings.

### Fixed

- `docker_build_image` passes `rm=True` and `forcerm=True`, so failed or
  repeated builds no longer leave intermediate containers behind (upstream #68).
- Container label filters are sent in the Docker CLI map form, which also
  reveals Kubernetes containers on Docker Desktop.
- Unset list-filter fields are no longer forwarded to the engine as `null`.

### Packaging

- PyPI package `mcp-server-docker-dboeckli==0.9.0`
- Container image `ghcr.io/dboeckli/mcp-server-docker:0.9.0`
