"""The delivery service: authenticate -> entitlement -> per-user rate limit -> data (per-user cache) -> freshness -> deliver -> record usage -> audit. A
response is charged only when it is delivered; stale data is refused (HTTP 503 ``data_stale``) and never charged, so a stale forecast cannot be sold as
fresh; an upstream failure or an ``unavailable`` payload is delivered as what it is and not charged; every response carries its generation time, its age
and the provenance of the entitlement (simulated | actual). Caches are keyed by user: nothing one user was served is ever served to another."""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Mapping

from .access import ApiKeyStore, AuditLog, EntitlementStore, ProductError, RateLimiter

Compute = Callable[[str], Awaitable[Mapping[str, Any]]]
ENDPOINTS = ("signals",)


class ProductService:
    def __init__(self, *, keys: ApiKeyStore, entitlements: EntitlementStore, limiter: RateLimiter, audit: AuditLog, compute: Compute, cities: Mapping[str, Any],
                 max_data_age: timedelta = timedelta(minutes=30), max_forecast_age: timedelta = timedelta(hours=12), cache_ttl: timedelta = timedelta(minutes=5)):
        self.keys, self.entitlements, self.limiter, self.audit, self.compute, self.cities = keys, entitlements, limiter, audit, compute, cities
        self.max_data_age, self.max_forecast_age, self.cache_ttl = max_data_age, max_forecast_age, cache_ttl
        self._cache: dict[tuple[str, str, str], tuple[datetime, dict[str, Any]]] = {}

    @staticmethod
    def _time(v: Any) -> datetime | None:
        if not isinstance(v, str):
            return None
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt if dt.tzinfo is not None else None

    async def deliver(self, api_key: str | None, endpoint: str, params: Mapping[str, Any], *, now: datetime) -> dict[str, Any]:
        request_id = "req_" + secrets.token_hex(8)
        user_id = key_id = None
        charged = False
        try:
            user_id, key_id = self.keys.verify(api_key)
            if endpoint not in ENDPOINTS:
                raise ProductError("endpoint_unknown", 404, f"unknown endpoint {endpoint!r}")
            city = str(params.get("city", "")).lower().strip()
            if city not in self.cities:
                raise ProductError("city_unknown", 400, "unknown city", available=sorted(self.cities))
            ent = self.entitlements.usable(user_id, now=now)
            self.limiter.check(user_id, now=now)
            ck = (user_id, endpoint, city)                          # the user id is part of the key: caches are never shared across users
            hit = self._cache.get(ck)
            cached = hit is not None and now - hit[0] < self.cache_ttl
            if cached:
                payload = hit[1]                                     # type: ignore[index]
            else:
                try:
                    payload = dict(await self.compute(city))
                except Exception as exc:
                    raise ProductError("upstream_unavailable", 502, f"the data source failed ({type(exc).__name__}); not charged") from exc
                self._cache[ck] = (now, payload)
            if payload.get("status") == "unavailable":
                raise ProductError("data_unavailable", 503, f"no estimate is available ({payload.get('reason')}); not charged")
            generated = self._time(payload.get("generated_at"))
            fc = payload.get("forecast") if isinstance(payload.get("forecast"), Mapping) else {}
            vintage = self._time(fc.get("generated_at"))
            if generated is None or vintage is None:
                raise ProductError("data_undated", 503, "the payload does not date itself and its forecast vintage, so its freshness cannot be shown; not charged")
            age, vintage_age = now - generated, now - vintage
            if age > self.max_data_age or vintage_age > self.max_forecast_age:
                self._cache.pop(ck, None)
                raise ProductError("data_stale", 503, "the data or its forecast vintage is older than the freshness limit; not charged", data_age_s=round(age.total_seconds(), 3),
                                   forecast_vintage_age_s=round(vintage_age.total_seconds(), 3), max_age_s=self.max_data_age.total_seconds(), max_forecast_age_s=self.max_forecast_age.total_seconds())
            self.entitlements.record_use(ent.entitlement_id, request_id=request_id, endpoint=endpoint, now=now)
            charged = True
            out = {"request_id": request_id, "endpoint": endpoint, "city": city, "delivered_at": now.isoformat(), "generated_at": generated.isoformat(), "data_age_s": round(age.total_seconds(), 3),
                   "forecast_vintage_generated_at": vintage.isoformat(), "forecast_vintage_age_s": round(vintage_age.total_seconds(), 3),
                   "served_from_cache": cached, "entitlement": {"id": ent.entitlement_id, "provider_kind": ent.provider_kind, "remaining_calls": ent.quota_calls - ent.used_calls - 1},
                   "disclaimer": "baseline probability estimates and executable-price valuations; not calibrated on real outcomes, no claim of edge, not trading advice", "data": payload}
            self.audit.record(request_id=request_id, now=now, user_id=user_id, key_id=key_id, endpoint=endpoint, params=params, outcome="delivered", status=200, charged=True)
            return out
        except ProductError as exc:
            self.audit.record(request_id=request_id, now=now, user_id=user_id, key_id=key_id, endpoint=endpoint, params=params, outcome=exc.code, status=exc.status, charged=charged, detail=exc.message)
            exc.extra.setdefault("request_id", request_id)
            raise

    def usage(self, api_key: str | None) -> dict[str, Any]:
        user_id, _ = self.keys.verify(api_key)
        return {"user_id": user_id, "entitlements": self.entitlements.usage(user_id)}
