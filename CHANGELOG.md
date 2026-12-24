# Changelog

## Unreleased

### Fixed

- Under a user id that has no name, as in a container started with `docker run --user 10001`, `migconv convert` and
  `migconv agent run` crashed before writing `manifest.json`. The manifest now records the id, as `uid-10001`.

## 0.2.0 (2026-12-02)

### Added: conversion agent (`migconv agent`)

- `migconv agent run`: for every object with `MIGCONV-TODO`s, error findings or a compile failure, Claude
  (Anthropic SDK; `ANTHROPIC_API_KEY`, `MIGCONV_AGENT_MODEL`, default `claude-opus-5-5`) proposes a full
  replacement, compiles it on a disposable PostgreSQL sandbox, runs the object's equivalence cases and
  self-corrects up to `--max-attempts`, or gives up with a reason. `--offline` uses a deterministic scripted model.
- Eight typed, pydantic-validated, allow-listed tools (`list_objects`, `convert_object`, `read_todos`,
  `explain_rule`, `propose_patch`, `compile_check`, `run_equivalence`, `write_report`) with strict schemas.
  The model never edits files.
- Banking guardrails on every proposal and again at approval: no floating point on money (`G-FLOAT`), no dynamic
  SQL except the sanctioned dblink audit-logging pattern (`G-DYNSQL`), no other objects or new DDL (`G-SCOPE`),
  no removal of business `RAISE EXCEPTION` guards, and no removal of fail-closed TODO guards without a passing
  equivalence test (`G-GUARD`).
- Proposals under `out/proposals/`; `migconv agent apply --approve ID --approver NAME [--execute]` applies one
  (maker-checker, dry run by default, SHA-256 and stale-base checks), appending it to `converted/approved.sql`.
- Hash-chained, append-only audit log (`agent/agent_audit.jsonl`) of every model call, tool call, approval and
  result, with masking of long digit runs and e-mail addresses. It is folded into the evidence manifest
  together with the proposals and metrics. `migconv agent audit` verifies the chain.
- `migconv agent proposals`, agent report (`agent/agent_report.md` / `.json`), and `--watch DIR` to re-run on new
  source drops.
- Evals (`tests/evals`): scenario suite (UPDATE alias FROM, `DELETE TOP`, `ROWNUM` with `ORDER BY`, autonomous
  audit log via dblink, `(+)` joins) scored on fixed-and-green rate, guardrail breaches (must be 0) and attempts,
  plus a red team that must be fully blocked. Runs in CI with the mock model.
- GitHub Actions: `agent-evals` CI job; `agent-pr.yml` example (propose, then approve by id and open a pull request).
- Sample agent cases and sandbox data in `examples/agent/`.
- `migconv.evidence.reattest` re-hashes all outputs into the manifest after agent runs and approvals.

### Changed

- New dependency `pydantic>=2.6`; new extra `agent` (`anthropic>=2.16`, `psycopg`).

## 0.1.0 (2026-12-02)

- First release: T-SQL and PL/SQL to PL/pgSQL conversion with fail-closed `MIGCONV-TODO`s, banking risk rules,
  cloud assessment (AWS, Google Cloud, Azure), application SQL scan, compile check on PostgreSQL, equivalence
  tests against SQL Server and Oracle, HTML/JSON/Markdown/JUnit reports and a signed evidence manifest.
