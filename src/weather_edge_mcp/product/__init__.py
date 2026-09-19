"""The private product delivery loop (hosted surface): API keys, entitlements, per-user rate limiting, a request audit with secret-safe logging, per-user
cache isolation, stale-data refusal, and a payment contract exercised by a LOCAL TEST provider. Nothing here accepts a live payment, exposes a server or
claims a customer: the fake provider demonstrates the internal contract, not a real provider integration."""
