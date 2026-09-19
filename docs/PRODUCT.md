# Weather Edge: product status

Software status and commercial status are different things. This page keeps them apart.

## What it is

Typed **baseline** probability estimates for Kalshi daily-high weather markets, with executable-price valuations. The model is a fixed-sigma Gaussian around the
NWS point forecast; sigma and bias per city are stated assumptions. Nothing is fitted or evaluated on real outcomes here, and nothing promises accuracy, edge
or a return. See [MODEL_CARD.md](MODEL_CARD.md).

## Software status (verified by tests in this repository)

| Surface | Status |
|---|---|
| MCP tools over stdio (`get_weather_signals`, `get_all_signals`, `get_forecast`, `get_station_observation`, `list_cities`) | working; tool names unchanged; import and stdio are free of stray output |
| Web API (`/api/health`, `/api/signals`, `/api/all-signals`) | working; every payload carries `generated_at` and its forecast vintage |
| Private product surface (`/v1/signals`, `/v1/usage`, `/v1/webhooks/payment`) | working **against a local test payment provider only** |
| x402 gate | off by default; fails closed |

### `/v1` errors

| HTTP | `error.code` | Meaning | Charged |
|---|---|---|---|
| 401 | `unauthenticated` | missing, malformed, unknown or revoked API key (indistinguishable on purpose) | no |
| 403 | `not_entitled` / `entitlement_expired` / `entitlement_ended` / `quota_exhausted` | no usable entitlement | no |
| 429 | `rate_limited` | per-user limit; `Retry-After` is set | no |
| 400 | `city_unknown` | unsupported city (the list is returned) | no |
| 404 | `endpoint_unknown` | unsupported endpoint | no |
| 502 | `upstream_unavailable` | the data source failed | no |
| 503 | `data_unavailable` / `data_undated` / `data_stale` | no estimate, or its freshness cannot be shown, or it is older than the limit (30 min for the payload, 12 h for the forecast vintage) | no |
| 503 | `product_not_configured` / `payment_gate_unavailable` | the operator has not configured the surface, or the payment gate could not start | no |

Webhook refusals: `webhook_signature_missing`, `webhook_signature_invalid`, `webhook_timestamp_out_of_tolerance`, `webhook_body_invalid`,
`webhook_livemode_refused`, `webhook_event_type_unknown`, `webhook_plan_unknown`, `webhook_reference_unknown`. A replayed event returns the first result with
`replayed: true` and changes nothing.

## Payments: simulated only

The payment contract is exercised by `FakePaymentProvider`, a local stand-in that signs events the way a hosted provider would. Every entitlement records
`provider_kind`: today that value is always `simulated`. A real provider integration is an external dependency that has not been selected; until it exists there is
**no actual provider evidence** for any part of the payment path. Nothing in this repository accepts a live payment, and the test contract refuses live-mode events.

## Blockers that are not software

| Item | Status |
|---|---|
| Data redistribution rights | **Not cleared.** NWS data is U.S. Government work and is generally redistributable with attribution. Kalshi market data (prices, order books, market lists) is served from Kalshi's API; its terms for redistribution to third parties have not been reviewed by the owner or counsel. Paid redistribution of Kalshi-derived fields must not start before that review. |
| Payment provider | none selected; sandbox account not provisioned |
| Hosting / public exposure | the server is not exposed publicly by this repository; doing so is an owner decision |
| Regulatory review | whether selling market-data-derived estimates needs any registration or disclaimer beyond the current one has not been reviewed |
| Customer validation | **none observed.** No paid call, no subscriber, no inbound request is recorded in this repository |

## Demand-test plan (not executed)

1. Keep the product private; share the MCP package with at most a handful of developers who already build Kalshi weather tooling and ask what they would use it for.
2. Measure: installs that reach a first successful tool call, repeat use after a week, and unprompted requests for a hosted endpoint.
3. Only if there is repeat use: clear data rights, select a payment provider, run its sandbox end to end, then offer the smallest paid plan to those users.
4. A commercial claim requires real paid usage. Until then the honest statement is: working software, no validated demand.
