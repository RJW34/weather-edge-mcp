"""WP-20: the private product delivery loop. Authentication, entitlement, per-user rate limiting, cache isolation, stale-data refusal and replayed payment
webhooks (A2); a payment-TEST event -> entitlement -> delivery -> usage -> refund / revocation, with simulated provider evidence labelled as simulated (A3);
the package's import / CLI / API produce dated outputs and documented structured errors without any private-repository dependency (A1). Everything here runs
against a local fake payment provider and an injected data function: no payment provider, no venue and no weather API is contacted; no customer exists."""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from weather_edge_mcp.product.access import ApiKeyStore, AuditLog, EntitlementStore, ProductError, RateLimiter, redact  # noqa: E402
from weather_edge_mcp.product.payments import FakePaymentProvider, WebhookProcessor, sign  # noqa: E402
from weather_edge_mcp.product.service import ProductService  # noqa: E402

UTC = timezone.utc
NOW = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)
SECRET = "whsec_local_test_only"
CITIES = {"nyc": object(), "miami": object()}


def run(coro):
    return asyncio.run(coro)


def payload(city: str, *, built: datetime, vintage: datetime, status: str = "ok") -> dict:
    if status != "ok":
        return {"city": city, "status": "unavailable", "reason": "nws_unavailable", "generated_at": built.isoformat()}
    return {"city": city, "status": "ok", "generated_at": built.isoformat(), "forecast": {"generated_at": vintage.isoformat(), "received_at": built.isoformat(), "periods": 14}, "signals": [], "refused": []}


class Harness:
    def __init__(self, tmp: Path, *, max_calls: int = 3):
        self.keys = ApiKeyStore(tmp / "keys.jsonl")
        self.ents = EntitlementStore(tmp / "entitlements.jsonl")
        self.audit = AuditLog(tmp / "audit.jsonl")
        self.calls: list[str] = []
        self.next: dict[str, dict] = {}
        self.fail = False

        async def compute(city: str):
            self.calls.append(city)
            if self.fail:
                raise RuntimeError("upstream down")
            return self.next.get(city) or payload(city, built=self.clock, vintage=self.clock - timedelta(hours=2))
        self.clock = NOW
        self.svc = ProductService(keys=self.keys, entitlements=self.ents, limiter=RateLimiter(max_calls=max_calls, window=timedelta(minutes=1)), audit=self.audit, compute=compute, cities=CITIES)
        self.provider = FakePaymentProvider(SECRET)
        self.hooks = WebhookProcessor(secret=SECRET, entitlements=self.ents, seen_path=tmp / "webhook_events.jsonl")

    def pay(self, user: str, *, plan="starter_100", at=None, event_id=None):
        body, headers = self.provider.event("payment_succeeded", user_id=user, plan=plan, now=at or self.clock, event_id=event_id)
        return self.hooks.handle(body, headers, now=at or self.clock), body, headers


class AccessAndIsolationTests(unittest.TestCase):
    def test_authentication_entitlement_rate_limit_cache_isolation_and_stale_data(self):
        with TemporaryDirectory() as d:
            h = Harness(Path(d))
            kid_a, key_a = h.keys.create("alice", now=NOW)
            kid_b, key_b = h.keys.create("bob", now=NOW)
            # the key is shown once and stored only as a salted digest
            stored = (Path(d) / "keys.jsonl").read_text(encoding="utf-8")
            self.assertNotIn(key_a, stored)
            self.assertIn(kid_a, stored)
            # no key, a malformed key, an unknown key and a revoked key are ONE indistinguishable 401
            for bad in (None, "", "nope", "we_000000000000_" + "x" * 32):
                with self.assertRaises(ProductError) as cm:
                    run(h.svc.deliver(bad, "signals", {"city": "nyc"}, now=NOW))
                self.assertEqual((cm.exception.code, cm.exception.status), ("unauthenticated", 401))
            # authenticated but not entitled: 403, nothing computed, nothing charged
            with self.assertRaises(ProductError) as cm:
                run(h.svc.deliver(key_a, "signals", {"city": "nyc"}, now=NOW))
            self.assertEqual((cm.exception.code, cm.exception.status), ("not_entitled", 403))
            self.assertEqual(h.calls, [])
            h.pay("alice")
            h.pay("bob")
            out = run(h.svc.deliver(key_a, "signals", {"city": "NYC "}, now=NOW))
            self.assertEqual((out["city"], out["served_from_cache"], out["entitlement"]["provider_kind"], out["entitlement"]["remaining_calls"]), ("nyc", False, "simulated", 99))
            self.assertEqual((out["generated_at"], out["data_age_s"], out["forecast_vintage_age_s"]), (NOW.isoformat(), 0.0, 7200.0))          # dated output: when built, how old, which vintage
            self.assertIn("no claim of edge", out["disclaimer"])
            # cache isolation: alice's second call is served from HER cache; bob's first call is computed again, never served from alice's entry
            out2 = run(h.svc.deliver(key_a, "signals", {"city": "nyc"}, now=NOW + timedelta(seconds=5)))
            outb = run(h.svc.deliver(key_b, "signals", {"city": "nyc"}, now=NOW + timedelta(seconds=6)))
            self.assertEqual((out2["served_from_cache"], outb["served_from_cache"], h.calls), (True, False, ["nyc", "nyc"]))
            # per-user rate limiting: alice's third call in the window is her last; the fourth is 429 with a retry hint; bob is unaffected
            run(h.svc.deliver(key_a, "signals", {"city": "miami"}, now=NOW + timedelta(seconds=7)))
            with self.assertRaises(ProductError) as cm:
                run(h.svc.deliver(key_a, "signals", {"city": "miami"}, now=NOW + timedelta(seconds=8)))
            self.assertEqual((cm.exception.code, cm.exception.status), ("rate_limited", 429))
            self.assertGreater(cm.exception.extra["retry_after_s"], 0)
            run(h.svc.deliver(key_b, "signals", {"city": "miami"}, now=NOW + timedelta(seconds=9)))
            run(h.svc.deliver(key_a, "signals", {"city": "miami"}, now=NOW + timedelta(seconds=61)))                                  # the window slid
            # STALE data is refused and never charged: an old build, an old forecast vintage, an undated payload, an unavailable payload, an upstream failure
            used_before = h.ents.usage("bob")[0]["used_calls"]
            t = NOW + timedelta(minutes=10)
            cases = (("old build", lambda at: payload("miami", built=at - timedelta(minutes=31), vintage=at - timedelta(hours=1)), "data_stale", 503),
                     ("old vintage", lambda at: payload("miami", built=at, vintage=at - timedelta(hours=13)), "data_stale", 503),
                     ("undated", lambda at: {"city": "miami", "status": "ok", "signals": []}, "data_undated", 503),
                     ("no vintage", lambda at: {"city": "miami", "status": "ok", "generated_at": at.isoformat(), "signals": []}, "data_undated", 503),
                     ("naive time", lambda at: {"city": "miami", "status": "ok", "generated_at": "2026-09-19T12:10:00", "forecast": {"generated_at": at.isoformat()}}, "data_undated", 503),
                     ("unavailable", lambda at: payload("miami", built=at, vintage=at, status="unavailable"), "data_unavailable", 503))
            for i, (label, make, code, status) in enumerate(cases):
                at = t + timedelta(minutes=2 * i)                              # refused requests count against the rate limit too: the cases are spaced out
                h.clock = at
                h.next["miami"] = make(at)
                h.svc._cache.clear()
                with self.assertRaises(ProductError, msg=label) as cm:
                    run(h.svc.deliver(key_b, "signals", {"city": "miami"}, now=at))
                self.assertEqual((cm.exception.code, cm.exception.status), (code, status), label)
            t = t + timedelta(minutes=20)
            h.clock = t
            h.next.clear()
            h.svc._cache.clear()
            h.fail = True
            with self.assertRaises(ProductError) as cm:
                run(h.svc.deliver(key_b, "signals", {"city": "miami"}, now=t))
            self.assertEqual((cm.exception.code, cm.exception.status), ("upstream_unavailable", 502))
            h.fail = False
            self.assertEqual(h.ents.usage("bob")[0]["used_calls"], used_before)                       # none of the seven refusals was charged
            # a cached entry that AGES past the limit is refused too (a fresh response is not kept fresh by the cache)
            h.svc.cache_ttl = timedelta(hours=2)
            run(h.svc.deliver(key_b, "signals", {"city": "nyc"}, now=t + timedelta(seconds=1)))
            with self.assertRaises(ProductError) as cm:
                h.clock = t + timedelta(minutes=45)
                h.next["nyc"] = payload("nyc", built=t, vintage=t - timedelta(hours=2))
                run(h.svc.deliver(key_b, "signals", {"city": "nyc"}, now=t + timedelta(minutes=45)))
            self.assertEqual(cm.exception.code, "data_stale")
            # documented errors for a bad city and a bad endpoint; a revoked key stops working
            for params, endpoint, code in (({"city": "atlantis"}, "signals", "city_unknown"), ({"city": "nyc"}, "ledger", "endpoint_unknown")):
                with self.assertRaises(ProductError) as cm:
                    run(h.svc.deliver(key_b, endpoint, params, now=t))
                self.assertEqual(cm.exception.code, code)
            h.keys.revoke(kid_b, now=t, reason="test")
            with self.assertRaises(ProductError) as cm:
                run(h.svc.deliver(key_b, "signals", {"city": "nyc"}, now=t))
            self.assertEqual(cm.exception.code, "unauthenticated")
            # the audit: one row per request, the outcome and whether it was charged, the key id and NEVER the key; free text is redacted
            with self.assertRaises(ProductError):                                                   # a key pasted into a parameter by mistake is redacted before the audit line is written
                run(h.svc.deliver(key_a, "signals", {"city": key_a}, now=t + timedelta(hours=1)))
            rows = h.audit.rows()
            self.assertIn("we_[REDACTED]", rows[-1]["params"]["city"])
            self.assertTrue(all(r["request_id"].startswith("req_") for r in rows))
            self.assertEqual(sum(1 for r in rows if r["charged"]), sum(e["used_calls"] for u in ("alice", "bob") for e in h.ents.usage(u)))
            blob = (Path(d) / "audit.jsonl").read_text(encoding="utf-8")
            self.assertNotIn(key_a, blob)
            self.assertNotIn(key_b, blob)
            self.assertIn(kid_a, blob)
            self.assertEqual(redact(f"Authorization: Bearer abc123 key={key_a} x-api-key: {key_b}").count("[REDACTED]"), 3)
            self.assertNotIn(key_a[10:], redact(f"failed for {key_a}"))


class PaymentContractTests(unittest.TestCase):
    def test_payment_test_event_to_entitlement_delivery_usage_refund_and_replays(self):
        with TemporaryDirectory() as d:
            h = Harness(Path(d), max_calls=50)
            _, key = h.keys.create("carol", now=NOW)
            res, body, headers = h.pay("carol", plan="trial_5", event_id="evt_1")
            self.assertEqual((res["applied"], res["provider_kind"], res["replayed"]), ("entitlement_granted", "simulated", False))
            # a REPLAYED webhook (the same signed bytes again, or a new delivery of the same event id) grants nothing twice
            again = h.hooks.handle(body, headers, now=NOW + timedelta(seconds=30))
            self.assertEqual((again["replayed"], again["entitlement_id"]), (True, res["entitlement_id"]))
            res2, _, _ = h.pay("carol", plan="trial_5", event_id="evt_1", at=NOW + timedelta(seconds=40))
            self.assertTrue(res2["replayed"])
            self.assertEqual(len(h.ents.usage("carol")), 1)
            self.assertEqual(h.ents.usage("carol")[0]["quota_calls"], 5)
            # the STORE is idempotent on its own too (a second layer under the webhook's replay record): the same payment event id grants nothing twice
            same, newly = h.ents.grant(user_id="carol", plan="trial_5", quota_calls=5, valid_for=timedelta(days=7), source_event_id="evt_1", provider_kind="simulated", now=NOW)
            self.assertEqual((same.entitlement_id, newly, len(h.ents.usage("carol"))), (res["entitlement_id"], False, 1))
            # a forged signature, a tampered body, an old timestamp, missing headers, a live-mode event, an unknown type / plan: structured refusals, nothing granted
            for label, b, hd, at, code in (("forged", body, {**headers, "x-weather-edge-signature": "0" * 64}, NOW, "webhook_signature_invalid"),
                                           ("tampered", body.replace(b"trial_5", b"starter_100"), headers, NOW, "webhook_signature_invalid"),
                                           ("old", body, headers, NOW + timedelta(minutes=6), "webhook_timestamp_out_of_tolerance"),
                                           ("no headers", body, {}, NOW, "webhook_signature_missing")):
                with self.assertRaises(ProductError, msg=label) as cm:
                    h.hooks.handle(b, hd, now=at)
                self.assertEqual(cm.exception.code, code, label)
            ts = int(NOW.timestamp())
            for label, ev, code in (("livemode", {"id": "evt_live", "type": "payment_succeeded", "user_id": "carol", "plan": "trial_5", "livemode": True}, "webhook_livemode_refused"),
                                    ("type", {"id": "evt_t", "type": "invoice.created", "user_id": "carol"}, "webhook_event_type_unknown"),
                                    ("plan", {"id": "evt_p", "type": "payment_succeeded", "user_id": "carol", "plan": "enterprise"}, "webhook_plan_unknown"),
                                    ("shape", ["not", "an", "event"], "webhook_body_invalid"),
                                    ("refund of nothing", {"id": "evt_r0", "type": "payment_refunded", "user_id": "carol", "refers_to": "evt_404"}, "webhook_reference_unknown"),
                                    ("refund of another user's payment", {"id": "evt_r1", "type": "payment_refunded", "user_id": "mallory", "refers_to": "evt_1"}, "webhook_reference_unknown")):
                raw = json.dumps(ev).encode()
                with self.assertRaises(ProductError, msg=label) as cm:
                    h.hooks.handle(raw, {"x-weather-edge-timestamp": str(ts), "x-weather-edge-signature": sign(SECRET, ts, raw)}, now=NOW)
                self.assertEqual(cm.exception.code, code, label)
            self.assertEqual(len(h.ents.usage("carol")), 1)
            # delivery consumes the quota one delivered response at a time; usage is visible to the user; the sixth call is quota_exhausted
            for i in range(5):
                out = run(h.svc.deliver(key, "signals", {"city": "nyc" if i % 2 else "miami"}, now=NOW + timedelta(seconds=i)))
                self.assertEqual(out["entitlement"]["remaining_calls"], 4 - i)
            self.assertEqual(h.svc.usage(key)["entitlements"][0]["used_calls"], 5)
            with self.assertRaises(ProductError) as cm:
                run(h.svc.deliver(key, "signals", {"city": "nyc"}, now=NOW + timedelta(seconds=9)))
            self.assertEqual((cm.exception.code, cm.exception.status), ("quota_exhausted", 403))
            # a refund ends the entitlement at once (and a replay of the refund changes nothing); a revocation does the same for another payment; expiry is its own error
            _, key_d = h.keys.create("dave", now=NOW)
            h.pay("dave", event_id="evt_2")
            run(h.svc.deliver(key_d, "signals", {"city": "nyc"}, now=NOW))
            rb, rh = h.provider.event("payment_refunded", user_id="dave", now=NOW, event_id="evt_2r", refers_to="evt_2")
            self.assertEqual(h.hooks.handle(rb, rh, now=NOW)["applied"], "entitlement_refunded")
            self.assertTrue(h.hooks.handle(rb, rh, now=NOW)["replayed"])
            with self.assertRaises(ProductError) as cm:
                run(h.svc.deliver(key_d, "signals", {"city": "nyc"}, now=NOW + timedelta(seconds=1)))
            self.assertEqual((cm.exception.code, cm.exception.status), ("entitlement_ended", 403))
            self.assertEqual(h.ents.usage("dave")[0]["status"], "refunded")
            _, key_e = h.keys.create("erin", now=NOW)
            h.pay("erin", event_id="evt_3")
            vb, vh = h.provider.event("entitlement_revoked", user_id="erin", now=NOW, event_id="evt_3v", refers_to="evt_3")
            self.assertEqual(h.hooks.handle(vb, vh, now=NOW)["applied"], "entitlement_revoked")
            with self.assertRaises(ProductError) as cm:
                run(h.svc.deliver(key_e, "signals", {"city": "nyc"}, now=NOW))
            self.assertEqual(cm.exception.code, "entitlement_ended")
            _, key_f = h.keys.create("fay", now=NOW)
            h.pay("fay", plan="trial_5", event_id="evt_4")
            with self.assertRaises(ProductError) as cm:
                run(h.svc.deliver(key_f, "signals", {"city": "nyc"}, now=NOW + timedelta(days=7)))
            self.assertEqual(cm.exception.code, "entitlement_expired")
            # simulated versus actual provider evidence is explicit on every trace, and the test provider never marks an event live
            self.assertTrue(all(e["provider_kind"] == "simulated" for u in ("carol", "dave", "erin", "fay") for e in h.ents.usage(u)))
            self.assertFalse(json.loads(body)["livemode"])
            self.assertEqual(FakePaymentProvider.kind, "simulated")
            with self.assertRaises(ValueError):
                WebhookProcessor(secret=SECRET, entitlements=h.ents, seen_path=Path(d) / "x.jsonl", provider_kind="real")


class HttpSurfaceTests(unittest.TestCase):
    def test_http_routes_structured_errors_and_the_payment_gate_is_off_and_fails_closed(self):
        from starlette.testclient import TestClient

        import weather_edge_mcp.web_app as web
        with TemporaryDirectory() as d:
            h = Harness(Path(d))
            _, key = h.keys.create("gina", now=NOW)
            body, headers = h.provider.event("payment_succeeded", user_id="gina", plan="trial_5", now=datetime.now(UTC), event_id="evt_http")

            async def compute(city):
                now = datetime.now(UTC)
                return payload(city, built=now, vintage=now - timedelta(hours=1))
            h.svc.compute = compute
            client = TestClient(web.create_app(product=h.svc, webhooks=h.hooks, x402=False))
            health = client.get("/api/health").json()
            self.assertEqual((health["x402_state"], health["x402_enabled"], health["product_configured"], health["price"]), ("disabled", False, True, "free"))
            self.assertEqual(client.get("/v1/signals?city=nyc").status_code, 401)
            self.assertEqual(client.get("/v1/signals?city=nyc", headers={"X-API-Key": key}).json()["error"]["code"], "not_entitled")
            hook = client.post("/v1/webhooks/payment", content=body, headers=headers)
            self.assertEqual((hook.status_code, hook.json()["applied"], hook.json()["provider_kind"]), (200, "entitlement_granted", "simulated"))
            self.assertTrue(client.post("/v1/webhooks/payment", content=body, headers=headers).json()["replayed"])
            self.assertEqual(client.post("/v1/webhooks/payment", content=body, headers={**headers, "x-weather-edge-signature": "bad"}).status_code, 401)
            ok = client.get("/v1/signals?city=nyc", headers={"X-API-Key": key})
            self.assertEqual((ok.status_code, ok.json()["city"], ok.json()["entitlement"]["remaining_calls"]), (200, "nyc", 4))
            self.assertIn("generated_at", ok.json())
            self.assertEqual(client.get("/v1/signals?city=atlantis", headers={"X-API-Key": key}).json()["error"]["code"], "city_unknown")
            self.assertEqual(client.get("/v1/usage", headers={"X-API-Key": key}).json()["entitlements"][0]["used_calls"], 1)
            for _ in range(2):
                client.get("/v1/signals?city=nyc", headers={"X-API-Key": key})
            limited = client.get("/v1/signals?city=nyc", headers={"X-API-Key": key})
            self.assertEqual((limited.status_code, limited.json()["error"]["code"]), (429, "rate_limited"))
            self.assertIn("retry-after", {k.lower() for k in limited.headers})
            # without an injected product the /v1 routes say so (503), they do not serve anything
            bare = TestClient(web.create_app(x402=False))
            self.assertEqual(bare.get("/v1/signals?city=nyc", headers={"X-API-Key": key}).json()["error"]["code"], "product_not_configured")
            self.assertEqual(bare.post("/v1/webhooks/payment", content=b"{}").status_code, 503)
            # the x402 gate is OFF unless explicitly enabled, and a gate that cannot start CLOSES the paid routes instead of serving them free
            self.assertFalse(web.X402_ENABLED)
            real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

            def no_x402(name, *a, **k):
                if name == "x402" or name.startswith("x402."):
                    raise ImportError("x402 not installed")
                return real_import(name, *a, **k)
            import builtins
            builtins.__import__ = no_x402
            try:
                closed = TestClient(web.create_app(x402=True))
            finally:
                builtins.__import__ = real_import
            self.assertEqual(closed.get("/api/health").json()["x402_state"], "failed")
            gate = closed.get("/api/signals?city=nyc")
            self.assertEqual((gate.status_code, gate.json()["error"]["code"]), (503, "payment_gate_unavailable"))
            self.assertEqual(closed.get("/api/all-signals").status_code, 503)


if __name__ == "__main__":
    unittest.main()
