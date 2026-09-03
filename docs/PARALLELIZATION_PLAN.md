# Parallelization Plan

## Repository lease

Only one code-changing writer may hold `RJW34/weather-edge-mcp` at a time. Read-only review may run concurrently when it does not touch protected or secret-bearing surfaces.

## Safe parallel groups

Independent repositories may proceed in parallel. Packages in this repository remain serialized unless a later DAG proves disjoint paths and resources.

## Serial critical path

Authority and classification precede implementation; implementation precedes environment proof; release and observed operation remain last.

## Cross-repository dependencies

No cross-repository write is authorized by this packet. Any dependency discovered later must be added to the global DAG before dispatch.

## Human-session and exclusive-machine work

Authenticated sessions, special hardware, production hosts, and exclusive tools require explicit capability proof and a named human gate.
