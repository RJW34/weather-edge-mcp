"""The ONE probability object both consumers emit (WP-12-A2/A4): a whole-event distribution over the integer degrees the
contract pays on, bucket probabilities read from it (coherent by construction: an exhaustive ladder sums to one), a
same-day update that conditions on a provisional running maximum WITHOUT treating it as the final official truth, the
two-sided executable-price valuation (buy YES at the ask, buy NO at the complement of the bid, the venue taker fee),
and the typed ``ProbabilityEstimate`` (probability, interval, sample size, model identity, expiry, provenance,
limitations; or a typed ``unavailable``).

Vendored verbatim into weather-edge-mcp by ``scripts/sync_weather_contracts_to_mcp.py`` (OD-04), so the public tools
and the private shadow lane compute the same numbers from the same versioned code; stdlib only, relative imports only.
A fixed Gaussian sigma is a BASELINE ASSUMPTION here, never proof of calibration: the estimate says so in its
``limitations`` until a fitted error model (``copytrade/research/weather_model.py``) supplies ``n_train``.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_UP, Decimal
from typing import Any, Mapping, Sequence

from .contract_spec import Bounds
from .errors import ContractError
from .hashes import sha256_json

ZERO, ONE, CENT = Decimal("0"), Decimal("1"), Decimal("0.01")
SCHEMA_VERSION = "weather-probability-1"
KALSHI_GENERAL_TAKER_FEE_RATE = Decimal("0.07")     # scripts/kalshi_fee_model.GENERAL_FEE_RATE (WP-05 owns the number); used for the display valuation only
SUPPORT_SIGMAS = 8                                   # integers within +- 8 sigma of the mean carry the mass; the tails fold into the end integers
FIXED_SIGMA_LIMITATION = "the error distribution is a fixed Gaussian (sigma, bias) baseline ASSUMPTION, not a fitted or evaluated calibration"
MIN_TRAIN_ROWS = 20                                  # below this many labelled training station-days a fitted estimate is not to be relied on (round-1 review D2)
FITTED_LIMITATION = "the error distribution was fitted on labelled training station-days; the interval is the training sample's Wilson interval, a stand-in for a calibration interval until real outcomes are scored"
SMALL_SAMPLE_LIMITATION = f"training sample below {MIN_TRAIN_ROWS} station-days: the estimate is not to be relied on"


def ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def taker_fee(price: Decimal, contracts: Decimal = ONE, rate: Decimal = KALSHI_GENERAL_TAKER_FEE_RATE) -> Decimal:
    """round_up_to_cent(rate * C * P * (1 - P)); zero at the price boundary or for no quantity (the WP-05 formula)."""
    p, c, r = Decimal(str(price)), Decimal(str(contracts)), Decimal(str(rate))
    if p <= ZERO or p >= ONE or c <= ZERO:
        return ZERO
    raw = r * c * p * (ONE - p)
    return raw.quantize(CENT, rounding=ROUND_UP) if raw > ZERO else ZERO


# ------------------------------------------------------------------------------------------------ the whole-event distribution
@dataclass(frozen=True)
class Distribution:
    """P(official value = k) for the integers k the contract pays on. ``pmf`` sums to one; every bucket probability is a sum
    over it, so the buckets of a ladder are coherent by construction."""
    pmf: Mapping[int, float]
    mean: float
    sigma: float
    model_id: str
    conditioning: Mapping[str, Any] = field(default_factory=dict)

    def prob(self, bounds: Bounds) -> float:
        if bounds.validate():
            raise ContractError("contract_bounds_invalid", "cannot price invalid bounds")
        return max(0.0, min(1.0, sum(p for k, p in self.pmf.items() if bounds.contains(Decimal(k)))))

    def cdf_at_or_below(self, k: int) -> float:
        return sum(p for j, p in self.pmf.items() if j <= k)

    def support(self) -> tuple[int, int]:
        ks = sorted(self.pmf)
        return ks[0], ks[-1]

    def to_dict(self) -> dict[str, Any]:
        lo, hi = self.support()
        return {"model_id": self.model_id, "mean": round(self.mean, 4), "sigma": round(self.sigma, 4), "support": [lo, hi],
                "pmf": {str(k): round(self.pmf[k], 8) for k in sorted(self.pmf)}, "conditioning": dict(self.conditioning)}

    @property
    def sha256(self) -> str:
        return sha256_json(self.to_dict())


def gaussian_distribution(mean: float | Decimal, sigma: float | Decimal, *, model_id: str = "fixed_gaussian", rounding_rule: str = "integer_degrees_F") -> Distribution:
    """The Gaussian forecast-error model discretised onto the integer grid with the half-degree continuity correction (the same
    integration weather-edge-mcp used for single buckets), the tails beyond SUPPORT_SIGMAS folded into the end integers so
    the pmf sums to exactly one."""
    if rounding_rule != "integer_degrees_F":
        raise ContractError("contract_payoff_type_unknown", f"rounding_rule {rounding_rule!r} not supported for pricing")
    m, s = float(mean), float(sigma)
    if not (s > 0.0) or not math.isfinite(m) or not math.isfinite(s):
        raise ContractError("payload_field_invalid", f"sigma must be positive and finite (mean={m}, sigma={s})")
    lo = math.floor(m - SUPPORT_SIGMAS * s)
    hi = math.ceil(m + SUPPORT_SIGMAS * s)
    pmf: dict[int, float] = {}
    for k in range(lo, hi + 1):
        upper = 1.0 if k == hi else ncdf((k + 0.5 - m) / s)
        lower = 0.0 if k == lo else ncdf((k - 0.5 - m) / s)
        pmf[k] = max(0.0, upper - lower)
    total = sum(pmf.values())
    return Distribution({k: v / total for k, v in pmf.items()}, m, s, model_id)


def condition_on_running_maximum(dist: Distribution, running_max: Decimal | float, *, allowance: Decimal | float, basis_miss_rate: float) -> Distribution:
    """Same-day update for a DAILY HIGH: a provisional (METAR/ASOS) running maximum ``running_max`` has been observed. The final
    official value is at least ``running_max - allowance`` UNLESS the official report disagrees with the provisional source
    (basis risk: rounding, sensor, revision), which happens with probability ``basis_miss_rate``. So the mass below the floor is
    scaled by ``basis_miss_rate``, never removed: the provisional maximum is evidence, not the final truth (the package's rule).
    ``basis_miss_rate`` is a recorded assumption until measured against official reports."""
    if not (0.0 <= basis_miss_rate <= 1.0):
        raise ContractError("payload_field_invalid", f"basis_miss_rate {basis_miss_rate} outside [0, 1]")
    rm, al = Decimal(str(running_max)), Decimal(str(allowance))
    if not rm.is_finite() or not al.is_finite() or al < ZERO:
        raise ContractError("payload_field_invalid", f"running_max {running_max} / allowance {allowance}: the allowance must be a finite non-negative width (round-1 review D6)")
    floor_value = float(rm - al)
    lo, hi = dist.support()
    if floor_value > hi:
        raise ContractError("payload_field_invalid", f"the running maximum floor {floor_value} lies above the distribution's support [{lo}, {hi}]: conditioning would remove every mass point")
    weighted = {k: (p if k >= floor_value else p * basis_miss_rate) for k, p in dist.pmf.items()}
    total = sum(weighted.values())
    if total <= 0.0:
        raise ContractError("payload_field_invalid", "conditioning removed every mass point; the running maximum lies outside the support")
    no_effect = floor_value <= lo
    cond = {"running_max": format(rm, "f"), "allowance": format(al, "f"), "floor": floor_value, "basis_miss_rate": basis_miss_rate,
            "mass_below_floor_before": round(sum(p for k, p in dist.pmf.items() if k < floor_value), 8),
            "no_effect": no_effect}                      # the floor at or below the support: the running maximum adds nothing the distribution did not already hold (round-1 review D4)
    return Distribution({k: v / total for k, v in weighted.items()}, dist.mean, dist.sigma, dist.model_id + "+running_max", {**dist.conditioning, **cond})


def ladder_coherence(dist: Distribution, ladder: Sequence[Bounds], *, tolerance: float = 1e-9) -> dict[str, Any]:
    """An exhaustive, non-overlapping ladder of buckets must sum to one over the distribution's support. Reports the sum, the
    integers no bucket covers and the integers two buckets cover: the caller decides whether the ladder is the full one."""
    lo, hi = dist.support()
    covered: dict[int, int] = {k: 0 for k in range(lo, hi + 1)}
    for b in ladder:
        for k in covered:
            if b.contains(Decimal(k)):
                covered[k] += 1
    total = sum(dist.prob(b) for b in ladder)
    gaps = [k for k, c in covered.items() if c == 0 and dist.pmf.get(k, 0.0) > tolerance]
    overlaps = [k for k, c in covered.items() if c > 1]
    return {"sum": round(total, 10), "coherent": abs(total - 1.0) <= 1e-6 and not gaps and not overlaps, "uncovered_integers": gaps, "double_covered_integers": overlaps}


# ------------------------------------------------------------------------------------------------ uncertainty
def probability_interval(p: float, n_train: int | None, *, z: float = 1.96) -> tuple[float, float, str]:
    """A calibration-sample interval for a stated probability: with ``n_train`` training station-days behind the error model,
    a Wilson interval at that sample size (how far the model's frequency could be off from what it saw); with none, the whole
    unit interval, because a fixed-sigma assumption has no measured precision."""
    if n_train is None or n_train <= 0:
        return 0.0, 1.0, "no training sample: the interval is the whole unit interval"
    n = float(n_train)
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2.0 * n)) / denom
    half = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half), f"Wilson interval at the error model's training sample size (n={n_train})"


# ------------------------------------------------------------------------------------------------ the two-sided valuation
def two_sided_value(p_yes: float, *, yes_bid: Decimal | None, yes_ask: Decimal | None, yes_bid_size: Decimal | None, yes_ask_size: Decimal | None,
                    contracts: Decimal = ONE, fee_rate: Decimal = KALSHI_GENERAL_TAKER_FEE_RATE, min_edge: Decimal = ZERO) -> dict[str, Any]:
    """Buy YES at the executable ASK and buy NO at the complement of the YES BID (never the midpoint), the venue taker fee on
    each, displayed depth against the size (short or unknown depth is not executable). ``recommendation`` is yes | no | no_trade;
    it is a valuation of the quotes, not a claim of edge in the world."""
    out: dict[str, Any] = {"p_yes": round(p_yes, 6), "buy_yes": None, "buy_no": None, "recommendation": "no_trade", "reason": "no_quote"}
    c = Decimal(str(contracts))
    legs = []
    if not (0.0 <= p_yes <= 1.0) or c <= ZERO:
        raise ContractError("payload_field_invalid", f"p_yes {p_yes} must lie in [0, 1] and contracts {contracts} must be positive")
    if yes_bid is not None and yes_ask is not None and yes_bid >= yes_ask:
        out["reason"] = "crossed_book"                  # a bid at or above the ask is not an executable two-sided quote: a data anomaly, never an edge (round-1 review D8)
        return out
    if yes_ask is not None and ZERO < yes_ask < ONE:
        fee = taker_fee(yes_ask, c, fee_rate)
        ev = (Decimal(str(p_yes)) * (ONE - yes_ask) - (ONE - Decimal(str(p_yes))) * yes_ask) * c - fee
        depth = None if yes_ask_size is None else bool(yes_ask_size >= c)
        out["buy_yes"] = {"price": format(yes_ask, "f"), "p_win": round(p_yes, 6), "fee": format(fee, "f"), "ev": format(ev.quantize(Decimal("0.000001")), "f"),
                          "capital": format(yes_ask * c, "f"), "depth_covers": depth, "breakeven_p": format(((yes_ask * c + fee) / c).quantize(Decimal("0.000001")), "f")}
        legs.append(("yes", ev, depth))
    if yes_bid is not None and ZERO < yes_bid < ONE:
        no_price = ONE - yes_bid
        fee = taker_fee(no_price, c, fee_rate)
        p_no = 1.0 - p_yes
        ev = (Decimal(str(p_no)) * (ONE - no_price) - (ONE - Decimal(str(p_no))) * no_price) * c - fee
        depth = None if yes_bid_size is None else bool(yes_bid_size >= c)
        out["buy_no"] = {"price": format(no_price, "f"), "p_win": round(p_no, 6), "fee": format(fee, "f"), "ev": format(ev.quantize(Decimal("0.000001")), "f"),
                         "capital": format(no_price * c, "f"), "depth_covers": depth, "breakeven_p": format(((no_price * c + fee) / c).quantize(Decimal("0.000001")), "f")}
        legs.append(("no", ev, depth))
    if not legs:
        return out
    best = max(legs, key=lambda t: t[1])
    if best[1] < Decimal(str(min_edge)):
        out["reason"] = "no_positive_ev_at_executable_prices"
    elif best[2] is not True:
        out["reason"] = "depth_unknown" if best[2] is None else "depth_short"
    else:
        out["recommendation"], out["reason"] = best[0], "ok"
    return out


# ------------------------------------------------------------------------------------------------ the typed estimate
@dataclass(frozen=True)
class ProbabilityEstimate:
    """What a consumer gets: a probability with its provenance, or a typed ``unavailable``. Never a bare number."""
    schema_version: str
    status: str                          # ok | unavailable
    market_id: str
    p_yes: float | None
    interval: tuple[float, float] | None
    interval_basis: str
    n_train: int | None
    model_id: str
    model_version: str
    model_sha256: str
    distribution_sha256: str | None
    features: Mapping[str, Any]
    generated_at: datetime
    expires_at: datetime | None
    provenance: Mapping[str, Any]
    limitations: tuple[str, ...]
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"schema_version": self.schema_version, "status": self.status, "market_id": self.market_id,
                "p_yes": None if self.p_yes is None else round(self.p_yes, 6),
                "interval": None if self.interval is None else [round(self.interval[0], 6), round(self.interval[1], 6)], "interval_basis": self.interval_basis,
                "n_train": self.n_train, "model_id": self.model_id, "model_version": self.model_version, "model_sha256": self.model_sha256,
                "distribution_sha256": self.distribution_sha256, "features": dict(self.features), "generated_at": self.generated_at.isoformat(),
                "expires_at": None if self.expires_at is None else self.expires_at.isoformat(), "provenance": dict(self.provenance),
                "limitations": list(self.limitations), "reason": self.reason}

    @property
    def sha256(self) -> str:
        d = self.to_dict()
        d.pop("generated_at", None)           # identity of the estimate is its content, not the wall clock it was made at
        return sha256_json(d)


def estimate_from_distribution(dist: Distribution, bounds: Bounds, *, market_id: str, model_version: str, model_sha256: str, n_train: int | None,
                               features: Mapping[str, Any], generated_at: datetime, expires_at: datetime | None, provenance: Mapping[str, Any],
                               limitations: Sequence[str] = ()) -> ProbabilityEstimate:
    p = dist.prob(bounds)
    lo, hi, basis = probability_interval(p, n_train)
    lim = list(limitations)
    if n_train is None:
        lim.append(FIXED_SIGMA_LIMITATION)
    else:
        lim.append(FITTED_LIMITATION)                # a fitted estimate names what it rests on too (round-1 review D3)
        if n_train < MIN_TRAIN_ROWS:
            lim.append(SMALL_SAMPLE_LIMITATION)
    if dist.conditioning:
        lim.append("same-day conditioning on a provisional running maximum with an assumed basis miss rate; the provisional value is evidence, not the final report")
        if dist.conditioning.get("no_effect"):
            lim.append("the running maximum lay at or below the distribution's support: the same-day conditioning changed nothing")
    return ProbabilityEstimate(SCHEMA_VERSION, "ok", market_id, p, (lo, hi), basis, n_train, dist.model_id, model_version, model_sha256, dist.sha256,
                               dict(features), generated_at.astimezone(timezone.utc), None if expires_at is None else expires_at.astimezone(timezone.utc),
                               dict(provenance), tuple(dict.fromkeys(lim)))


def unavailable(market_id: str, reason: str, *, model_id: str, model_version: str, model_sha256: str, generated_at: datetime, detail: str = "") -> ProbabilityEstimate:
    """The typed no-answer: the data needed for a probability is missing (a vintage, a quote, a station), so no number is emitted."""
    return ProbabilityEstimate(SCHEMA_VERSION, "unavailable", market_id, None, None, "", None, model_id, model_version, model_sha256, None, {},
                               generated_at.astimezone(timezone.utc), None, {"detail": detail}, ("no probability: the input the model needs is unavailable",), reason)
