"""The payment contract and a LOCAL TEST provider. ``FakePaymentProvider`` signs webhook events with an HMAC secret the way a hosted provider would; it
demonstrates the internal contract (signature, timestamp tolerance, replay protection, idempotent grants, refunds and revocations) and is labelled
``simulated`` everywhere it leaves a trace. A real selected-provider integration is an explicit external dependency; nothing here accepts a live payment."""
from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping

from .access import EntitlementStore, ProductError, _append, _rows

PLANS: dict[str, dict[str, Any]] = {"starter_100": {"quota_calls": 100, "valid_for": timedelta(days=30)}, "trial_5": {"quota_calls": 5, "valid_for": timedelta(days=7)}}
EVENT_TYPES = ("payment_succeeded", "payment_refunded", "entitlement_revoked")


def sign(secret: str, timestamp: int, body: bytes) -> str:
    return hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256).hexdigest()


class FakePaymentProvider:
    """A local stand-in: builds signed events exactly as ``WebhookProcessor`` expects them. kind = "simulated", always."""
    kind = "simulated"

    def __init__(self, secret: str):
        self.secret = secret
        self._n = 0

    def event(self, event_type: str, *, user_id: str, plan: str = "starter_100", now: datetime, event_id: str | None = None, refers_to: str | None = None) -> tuple[bytes, dict[str, str]]:
        self._n += 1
        body = json.dumps({"id": event_id or f"evt_fake_{self._n:06d}", "type": event_type, "user_id": user_id, "plan": plan, "refers_to": refers_to, "created": int(now.timestamp()),
                           "livemode": False}, sort_keys=True).encode()
        ts = int(now.timestamp())
        return body, {"x-weather-edge-timestamp": str(ts), "x-weather-edge-signature": sign(self.secret, ts, body)}


class WebhookProcessor:
    """Verify, de-duplicate and apply a provider event. A replayed event (same id) returns the first result and changes nothing; a bad signature, an old
    timestamp, a live-mode event on this test contract, an unknown type or plan are structured refusals that change nothing."""

    def __init__(self, *, secret: str, entitlements: EntitlementStore, seen_path: str | Path, provider_kind: str = "simulated", tolerance: timedelta = timedelta(minutes=5)):
        if provider_kind not in ("simulated", "actual"):
            raise ValueError("provider_kind must be simulated or actual")
        self.secret, self.entitlements, self.seen_path = secret, entitlements, Path(seen_path)
        self.provider_kind, self.tolerance = provider_kind, tolerance

    def handle(self, body: bytes, headers: Mapping[str, str], *, now: datetime) -> dict[str, Any]:
        h = {k.lower(): v for k, v in headers.items()}
        try:
            ts = int(h["x-weather-edge-timestamp"])
            sig = str(h["x-weather-edge-signature"])
        except (KeyError, ValueError) as exc:
            raise ProductError("webhook_signature_missing", 400, "timestamp and signature headers are required") from exc
        if not hmac.compare_digest(sign(self.secret, ts, body), sig):
            raise ProductError("webhook_signature_invalid", 401, "the signature does not match the body")
        if abs(now.timestamp() - ts) > self.tolerance.total_seconds():
            raise ProductError("webhook_timestamp_out_of_tolerance", 400, "the signed timestamp is too old or too far ahead")
        try:
            ev = json.loads(body.decode("utf-8"))
            event_id, etype, user_id = str(ev["id"]), str(ev["type"]), str(ev["user_id"])
        except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
            raise ProductError("webhook_body_invalid", 400, "the event body is not the documented shape") from exc
        if self.provider_kind == "simulated" and ev.get("livemode"):
            raise ProductError("webhook_livemode_refused", 400, "this surface accepts test events only")
        prior = next((r for r in _rows(self.seen_path) if r["event_id"] == event_id), None)
        if prior is not None:
            return {**prior["result"], "replayed": True}
        if etype not in EVENT_TYPES:
            raise ProductError("webhook_event_type_unknown", 400, f"unsupported event type {etype!r}")
        if etype == "payment_succeeded":
            plan = PLANS.get(str(ev.get("plan")))
            if plan is None:
                raise ProductError("webhook_plan_unknown", 400, f"unknown plan {ev.get('plan')!r}")
            ent, new = self.entitlements.grant(user_id=user_id, plan=str(ev["plan"]), quota_calls=plan["quota_calls"], valid_for=plan["valid_for"], source_event_id=event_id,
                                               provider_kind=self.provider_kind, now=now)
            result = {"event_id": event_id, "type": etype, "applied": "entitlement_granted" if new else "entitlement_already_granted", "entitlement_id": ent.entitlement_id,
                      "provider_kind": self.provider_kind}
        else:
            target = self.entitlements.by_source_event(str(ev.get("refers_to") or ""))
            if target is None or target.user_id != user_id:
                raise ProductError("webhook_reference_unknown", 404, "the event refers to no payment of this user")
            ended = self.entitlements.end(target.entitlement_id, how="refunded" if etype == "payment_refunded" else "revoked", now=now, reason=event_id)
            result = {"event_id": event_id, "type": etype, "applied": f"entitlement_{ended.status}", "entitlement_id": ended.entitlement_id, "provider_kind": self.provider_kind}
        _append(self.seen_path, {"event_id": event_id, "at": now.isoformat(), "result": result})
        return {**result, "replayed": False}
