# RJW34/weather-edge-mcp — WP-AUDIT-NEXT

## Bounded objective

Add out-of-sample Brier/log-loss tracking, settlement-source reconciliation, stale-data fail-closed gates, fee/slippage modeling, signal timestamps/uncertainty, and release/security CI.

## Authority and base

Read `AGENTS.md`, `docs/CURRENT_TRUTH.md`, `docs/SOURCE_AUTHORITY.md`, and the exact package in `docs/WORK_PACKAGES.yaml`. Acquire the repository lease and pin the dispatch-time revision of `master` before work.

## Scope and prohibitions

Change only the package's allowed paths. Preserve unrelated work. Do not touch held repositories or perform a push, pull request, merge, release, deployment, account action, publication, destructive migration, or live operation without separate exact authority.

## Execution and evidence

Follow the listed implementation steps, run repository-authoritative focused checks plus every declared validation command, create the declared evidence artifacts, verify rollback, and report the exact resulting revision and remaining blockers.

## Stop boundary

Stop after `WP-AUDIT-NEXT`. Do not self-approve a gate or begin another package.
