# Integration Contracts

## Shared-state ownership

No shared state is assumed. A future package must name the authoritative owner for every database, file, API, account, queue, or generated artifact it touches.

## Failure and retry behavior

Retries must be bounded, idempotent where possible, and stopped when identity, authority, credentials, rate limits, or postconditions are uncertain.

## Versioning and migration

Schema or data migrations require an exact source revision, reversible steps, compatibility expectations, backup evidence, and a separately reviewed recovery path.

## Related repository boundaries

Cross-repository dependencies must use the Phase 2 relationship record and may not read, write, or operate a held repository without a later handback.
