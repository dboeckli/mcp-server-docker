---
name: New tool or feature
about: Propose a new Docker, Compose or Buildx tool or feature
title: ""
labels: enhancement, area:mcp
assignees: ""
---

<!-- Definition of Ready: after Pocock/grill review, add the `ready` label (the `ready-for-agent` triage role; see `docs/agents/triage-labels.md`) once scope, checklist and acceptance criteria are complete. -->

## Proposal

<!-- What should be added and why? Include tool name, purpose and read-only vs destructive behavior. -->

## Design notes

<!-- Inputs, outputs, annotations, error handling, safety-mode behavior, overlap with existing tools. -->

## Checklist

Mark items that do not apply as `N/A`.

- [ ] Tool added in the appropriate module under `src/mcp_server_docker/`
- [ ] `README.md`: tool-group list and “What this repository adds” updated
- [ ] `README.md`: safety-mode table/lists and tool counts updated (total / read-only / without destructive)
- [ ] `ToolAnnotations` set correctly (`read_only_hint`, `destructive_hint`, `open_world_hint`, `idempotent_hint`)
- [ ] `AGENTS.md`: tool counts and architecture notes updated where relevant
- [ ] Production stdio tool-list assertions and any tool-count tests updated
- [ ] Unit tests added; integration test/fixture added where applicable
- [ ] `README.md`: behavior, error and redaction documentation updated
- [ ] `CHANGELOG.md` / release-notes impact checked

## Acceptance

- [ ] Behavior is covered by tests
- [ ] Documentation and tool counts match the implementation
