"""Authentication, entitlements, rate limiting and the request audit. API keys are shown ONCE at creation and stored only as salted SHA-256 digests; an
entitlement is granted from a payment event exactly once (by event id), carries a call quota and a validity window, and can be revoked or refunded; usage is
recorded per delivered response; the limiter is per user; the audit never records a key, an Authorization header or a signature."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

KEY_PREFIX = "we_"
SECRET_PATTERNS = (re.compile(r"we_[A-Za-z0-9_\-]{8,}"), re.compile(r"(?i)(authorization|x-api-key|signature|secret|token)([\"'=:\s]+)([^\s\"',;&]+)"))


class ProductError(Exception):
    """A documented, structured error: a stable ``code``, an HTTP status and a human message. Never carries a secret."""

    def __init__(self, code: str, status: int, message: str, **extra: Any):
        super().__init__(f"{code}: {message}")
        self.code, self.status, self.message, self.extra = code, status, message, extra

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, **self.extra}}


def redact(text: Any) -> str:
    """Secret-safe logging: API keys and anything that looks like a credential assignment are replaced before a line is written."""
    s = str(text)
    s = SECRET_PATTERNS[0].sub("we_[REDACTED]", s)
    return SECRET_PATTERNS[1].sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", s)


def _append(path: Path, row: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _rows(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


class ApiKeyStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def create(self, user_id: str, *, now: datetime, label: str = "") -> tuple[str, str]:
        """Returns (key_id, plaintext key). The plaintext is never stored and cannot be recovered."""
        if not user_id:
            raise ProductError("user_id_missing", 400, "a key belongs to a user")
        key_id = "k_" + secrets.token_hex(6)
        key = KEY_PREFIX + key_id[2:] + "_" + secrets.token_urlsafe(24)
        salt = secrets.token_hex(8)
        _append(self.path, {"event": "created", "key_id": key_id, "user_id": user_id, "salt": salt, "digest": hashlib.sha256((salt + key).encode()).hexdigest(), "label": label, "at": now.isoformat()})
        return key_id, key

    def revoke(self, key_id: str, *, now: datetime, reason: str = "") -> None:
        _append(self.path, {"event": "revoked", "key_id": key_id, "reason": reason, "at": now.isoformat()})

    def verify(self, key: str | None) -> tuple[str, str]:
        """(user_id, key_id) for a live key; a missing, malformed, unknown or revoked key is one indistinguishable 401."""
        if not key or not isinstance(key, str) or not key.startswith(KEY_PREFIX):
            raise ProductError("unauthenticated", 401, "a valid API key is required")
        rows = _rows(self.path)
        revoked = {r["key_id"] for r in rows if r["event"] == "revoked"}
        found = None
        for r in rows:
            if r["event"] == "created":
                ok = hmac.compare_digest(hashlib.sha256((r["salt"] + key).encode()).hexdigest(), r["digest"])     # every row is compared: no early exit on the key id
                if ok and r["key_id"] not in revoked:
                    found = (r["user_id"], r["key_id"])
        if found is None:
            raise ProductError("unauthenticated", 401, "a valid API key is required")
        return found


@dataclass(frozen=True)
class Entitlement:
    entitlement_id: str
    user_id: str
    plan: str
    quota_calls: int
    valid_from: datetime
    valid_until: datetime
    source_event_id: str
    provider_kind: str              # simulated | actual: what kind of provider evidence stands behind it
    status: str = "active"          # active | revoked | refunded
    used_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"entitlement_id": self.entitlement_id, "user_id": self.user_id, "plan": self.plan, "quota_calls": self.quota_calls, "used_calls": self.used_calls,
                "remaining_calls": max(0, self.quota_calls - self.used_calls), "valid_from": self.valid_from.isoformat(), "valid_until": self.valid_until.isoformat(),
                "status": self.status, "source_event_id": self.source_event_id, "provider_kind": self.provider_kind}


class EntitlementStore:
    """Append-only: grants, usage, revocations and refunds are events; the current state is their fold."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _fold(self) -> dict[str, Entitlement]:
        out: dict[str, Entitlement] = {}
        for r in _rows(self.path):
            if r["event"] == "granted":
                out[r["entitlement_id"]] = Entitlement(r["entitlement_id"], r["user_id"], r["plan"], int(r["quota_calls"]), datetime.fromisoformat(r["valid_from"]),
                                                       datetime.fromisoformat(r["valid_until"]), r["source_event_id"], r["provider_kind"])
            elif r["entitlement_id"] in out:
                e = out[r["entitlement_id"]]
                if r["event"] == "used":
                    out[e.entitlement_id] = Entitlement(**{**e.__dict__, "used_calls": e.used_calls + 1})
                elif r["event"] in ("revoked", "refunded"):
                    out[e.entitlement_id] = Entitlement(**{**e.__dict__, "status": r["event"]})
        return out

    def grant(self, *, user_id: str, plan: str, quota_calls: int, valid_for: timedelta, source_event_id: str, provider_kind: str, now: datetime) -> tuple[Entitlement, bool]:
        """Idempotent by payment event id: the same event grants nothing twice. Returns (entitlement, newly_granted)."""
        if provider_kind not in ("simulated", "actual") or quota_calls <= 0 or valid_for <= timedelta(0) or not source_event_id:
            raise ProductError("entitlement_invalid", 400, "provider_kind, a positive quota, a positive validity and a source event id are required")
        for e in self._fold().values():
            if e.source_event_id == source_event_id:
                return e, False
        eid = "ent_" + hashlib.sha256(source_event_id.encode()).hexdigest()[:16]
        _append(self.path, {"event": "granted", "entitlement_id": eid, "user_id": user_id, "plan": plan, "quota_calls": quota_calls, "valid_from": now.isoformat(),
                            "valid_until": (now + valid_for).isoformat(), "source_event_id": source_event_id, "provider_kind": provider_kind, "at": now.isoformat()})
        return self._fold()[eid], True

    def by_source_event(self, source_event_id: str) -> Entitlement | None:
        return next((e for e in self._fold().values() if e.source_event_id == source_event_id), None)

    def end(self, entitlement_id: str, *, how: str, now: datetime, reason: str = "") -> Entitlement:
        if how not in ("revoked", "refunded"):
            raise ProductError("entitlement_invalid", 400, "how must be revoked or refunded")
        if entitlement_id not in self._fold():
            raise ProductError("entitlement_unknown", 404, "no such entitlement")
        _append(self.path, {"event": how, "entitlement_id": entitlement_id, "reason": reason, "at": now.isoformat()})
        return self._fold()[entitlement_id]

    def usable(self, user_id: str, *, now: datetime) -> Entitlement:
        mine = [e for e in self._fold().values() if e.user_id == user_id]
        live = [e for e in mine if e.status == "active" and e.valid_from <= now < e.valid_until and e.used_calls < e.quota_calls]
        if live:
            return sorted(live, key=lambda e: e.valid_until)[0]
        if any(e.status in ("revoked", "refunded") for e in mine):
            raise ProductError("entitlement_ended", 403, "the entitlement was revoked or refunded")
        if any(e.status == "active" and now >= e.valid_until for e in mine):
            raise ProductError("entitlement_expired", 403, "the entitlement has expired")
        if any(e.status == "active" and e.used_calls >= e.quota_calls for e in mine):
            raise ProductError("quota_exhausted", 403, "the call quota is used up")
        raise ProductError("not_entitled", 403, "no entitlement for this user")

    def record_use(self, entitlement_id: str, *, request_id: str, endpoint: str, now: datetime) -> None:
        _append(self.path, {"event": "used", "entitlement_id": entitlement_id, "request_id": request_id, "endpoint": endpoint, "at": now.isoformat()})

    def usage(self, user_id: str) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self._fold().values() if e.user_id == user_id]


class RateLimiter:
    """A sliding window PER USER: one user's burst never consumes another's allowance."""

    def __init__(self, *, max_calls: int, window: timedelta):
        self.max_calls, self.window = max_calls, window
        self._calls: dict[str, list[datetime]] = {}

    def check(self, user_id: str, *, now: datetime) -> None:
        calls = [t for t in self._calls.get(user_id, []) if now - t < self.window]
        if len(calls) >= self.max_calls:
            retry = (calls[0] + self.window - now).total_seconds()
            self._calls[user_id] = calls
            raise ProductError("rate_limited", 429, "too many requests", retry_after_s=round(max(0.0, retry), 3))
        calls.append(now)
        self._calls[user_id] = calls


class AuditLog:
    """One line per request: who (user id and key id, never the key), what, the outcome and the usage charged. Free text is redacted before it is written."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def record(self, *, request_id: str, now: datetime, user_id: str | None, key_id: str | None, endpoint: str, params: Mapping[str, Any], outcome: str, status: int,
               charged: bool, detail: str = "") -> None:
        _append(self.path, {"request_id": request_id, "at": now.isoformat(), "user_id": user_id, "key_id": key_id, "endpoint": endpoint,
                            "params": {k: redact(v) for k, v in params.items()}, "outcome": outcome, "status": status, "charged": charged, "detail": redact(detail)})

    def rows(self) -> list[dict[str, Any]]:
        return _rows(self.path)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
