"""ContractSpec: the typed description of one tradable contract (WP-02-A2, AC-07, WX-02).

Matches the pack template ``templates/contract_spec.json``. Unknown semantics refuse evaluation and execution:
``validate()`` returns the list of registered reasons that block use, and ``payoff()`` refuses to compute a
settlement for a contract whose payoff definition, bounds or inclusivity are not fully specified.

Payoff types
------------
``BINARY``  settles to ``payout_scale`` (usually 1.00) when the outcome predicate holds, else 0.
            Predicates: threshold (``lower_bound`` with inclusivity, e.g. "84 or above"), bucket
            (``lower_bound``..``upper_bound`` with both inclusivities), or ``upper_only`` ("83 or below").
``SCALAR``  settles to a value in [scalar_min, scalar_max] derived from the outcome value; the payout
            function must be stated (linear is the only built-in). A scalar value is never coerced to 0/1.
``VOID``    the contract can void (refund at cost); a spec must say so explicitly or refuse.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Mapping

from .errors import ContractError
from .money import Money, Unit, parse_decimal
from .timeconv import DayConvention, Window, parse_utc


class PayoffType(str, Enum):
    BINARY = "BINARY"
    SCALAR = "SCALAR"
    VOID = "VOID"


class SpecStatus(str, Enum):
    UNVERIFIED = "unverified"
    VERIFIED = "verified"       # a human/independent reviewer checked the rules text against these fields
    SUPERSEDED = "superseded"


@dataclass(frozen=True)
class Bounds:
    lower: Decimal | None = None
    lower_inclusive: bool | None = None
    upper: Decimal | None = None
    upper_inclusive: bool | None = None

    def validate(self) -> list[str]:
        reasons: list[str] = []
        if self.lower is None and self.upper is None:
            reasons.append("contract_bounds_invalid")
            return reasons
        # inclusivity must be a real bool: a string "false" from YAML/CSV/DB TEXT is truthy and would silently
        # turn a strict bound into an inclusive one (reviewer counterexample: >= 84 paid $1 for 84 with "false")
        if self.lower is not None and not isinstance(self.lower_inclusive, bool):
            reasons.append("contract_bounds_inclusivity_missing")
        if self.upper is not None and not isinstance(self.upper_inclusive, bool):
            reasons.append("contract_bounds_inclusivity_missing")
        if self.lower is not None and self.upper is not None and self.upper < self.lower:
            reasons.append("contract_bounds_invalid")
        return reasons

    def contains(self, value: Decimal) -> bool:
        if self.validate():
            raise ContractError("contract_bounds_invalid")
        if self.lower is not None:
            if value < self.lower or (value == self.lower and not self.lower_inclusive):
                return False
        if self.upper is not None:
            if value > self.upper or (value == self.upper and not self.upper_inclusive):
                return False
        return True


@dataclass(frozen=True)
class ContractSpec:
    venue: str
    market_id: str
    event_id: str = ""
    outcome_id: str = "yes"
    rules_url: str = ""
    rules_sha256: str | None = None
    rules_effective_at: datetime | None = None
    payoff_type: PayoffType | None = None
    payoff_definition: str = ""            # human-readable predicate, e.g. "daily high >= 84 F"
    payout_scale: Decimal = Decimal("1.00")  # cash per contract when the binary predicate holds
    scalar_min: Decimal | None = None
    scalar_max: Decimal | None = None
    settlement_source: str = ""            # e.g. "NWS CLI KNYC" / "BRTI" / "CME"
    station_or_index: str = ""
    observation_window: Window | None = None
    time_convention: DayConvention | None = None
    source_timezone: str = ""
    source_standard_offset_seconds: int | None = None
    unit: str = ""                         # "F", "USD", "index_points"
    bounds: Bounds = field(default_factory=Bounds)
    rounding_rule: str = ""                # how the settlement source rounds the observed value
    close_time: datetime | None = None
    determination_time: datetime | None = None
    tick_size: Decimal | None = None
    minimum_quantity: Decimal | None = None
    quantity_step: Decimal | None = None
    fee_class: str = ""
    correlation_group: str = ""
    status: SpecStatus = SpecStatus.UNVERIFIED
    verified_by: str = ""
    schema_version: str = "1.0.0"
    extra: Mapping[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------ validation
    def validate(self, *, for_execution: bool = False) -> list[str]:
        """Registered reasons that block evaluation (and, with for_execution, execution)."""
        r: list[str] = []
        if not self.venue:
            r.append("contract_venue_missing")
        if not self.market_id:
            r.append("contract_market_id_missing")
        if self.payoff_type is None:
            r.append("contract_payoff_type_unknown")
        if not self.payoff_definition:
            r.append("contract_payoff_definition_missing")
        if not self.settlement_source:
            r.append("contract_settlement_source_missing")
        if self.observation_window is None:
            r.append("contract_observation_window_missing")
        if not self.unit:
            r.append("contract_unit_missing")
        if self.payoff_type is PayoffType.BINARY:
            r.extend(self.bounds.validate())
        if self.payoff_type is PayoffType.SCALAR:
            if self.scalar_min is None or self.scalar_max is None or self.scalar_max <= self.scalar_min:
                r.append("contract_scalar_range_missing")
        if self.close_time and self.determination_time and self.close_time > self.determination_time:
            r.append("contract_close_after_determination")
        if for_execution:
            if not self.rules_url and not self.rules_sha256:
                r.append("contract_rules_missing")
            if self.tick_size is None:
                r.append("contract_tick_missing")
            elif self.tick_size <= 0:
                r.append("contract_tick_invalid")
            if self.quantity_step is None or self.quantity_step <= 0:
                r.append("contract_quantity_step_invalid")
            if not self.fee_class:
                r.append("contract_fee_class_missing")
            if self.status is not SpecStatus.VERIFIED:
                r.append("contract_status_unverified")
        # de-duplicate preserving order
        seen: set[str] = set()
        return [x for x in r if not (x in seen or seen.add(x))]

    def require_evaluable(self) -> "ContractSpec":
        reasons = self.validate()
        if reasons:
            raise ContractError(reasons[0], ", ".join(reasons))
        return self

    def require_executable(self) -> "ContractSpec":
        reasons = self.validate(for_execution=True)
        if reasons:
            raise ContractError(reasons[0], ", ".join(reasons))
        return self

    # ------------------------------------------------------------------ payoff
    def payoff(self, outcome_value: Any, *, voided: bool = False, cost_basis: Money | None = None) -> Money:
        """Cash per contract at settlement for the YES outcome of this spec, given the observed value.

        ``outcome_value`` is the settlement source's final value (already rounded per ``rounding_rule`` by
        the source). Scalar contracts return the scalar payout; nobody may pass a scalar through bool().
        """
        self.require_evaluable()
        if voided:
            if self.payoff_type is not PayoffType.VOID and "void" not in self.payoff_definition.lower():
                raise ContractError("contract_payoff_type_unknown", "void settlement not declared by this spec")
            if cost_basis is None:
                raise ContractError("contract_outcome_value_missing", "void settlement needs cost basis for refund")
            return cost_basis
        v = parse_decimal(outcome_value, field="outcome_value")
        if self.payoff_type is PayoffType.BINARY:
            hit = self.bounds.contains(v)
            return Money(self.payout_scale if hit else Decimal("0"), Unit.DOLLARS, "USD", 4)
        if self.payoff_type is PayoffType.SCALAR:
            lo, hi = self.scalar_min, self.scalar_max
            assert lo is not None and hi is not None
            if v < lo or v > hi:
                raise ContractError("contract_outcome_value_out_of_range", f"{v} not in [{lo}, {hi}]")
            # linear: payout_scale * (v - lo) / (hi - lo)
            frac = (v - lo) / (hi - lo)
            return Money((self.payout_scale * frac).quantize(Decimal("0.0001")), Unit.DOLLARS, "USD", 4)
        raise ContractError("contract_payoff_type_unknown", str(self.payoff_type))

    # ------------------------------------------------------------------ (de)serialization
    def to_dict(self) -> dict[str, Any]:
        w = self.observation_window
        return {
            "schema_version": self.schema_version, "status": self.status.value, "venue": self.venue, "market_id": self.market_id,
            "event_id": self.event_id, "outcome_id": self.outcome_id, "rules_url": self.rules_url, "rules_sha256": self.rules_sha256,
            "rules_effective_at": self.rules_effective_at.isoformat() if self.rules_effective_at else None,
            "payoff_type": self.payoff_type.value if self.payoff_type else None, "payoff_definition": self.payoff_definition,
            "payout_scale": str(self.payout_scale), "scalar_min": None if self.scalar_min is None else str(self.scalar_min),
            "scalar_max": None if self.scalar_max is None else str(self.scalar_max),
            "settlement_source": self.settlement_source, "station_or_index": self.station_or_index,
            "observation_start_utc": w.start_utc.isoformat() if w else None, "observation_end_utc": w.end_utc.isoformat() if w else None,
            "end_exclusive": True, "time_convention": self.time_convention.value if self.time_convention else None,
            "source_timezone": self.source_timezone, "source_standard_offset_seconds": self.source_standard_offset_seconds,
            "unit": self.unit, "lower_bound": None if self.bounds.lower is None else str(self.bounds.lower), "lower_inclusive": self.bounds.lower_inclusive,
            "upper_bound": None if self.bounds.upper is None else str(self.bounds.upper), "upper_inclusive": self.bounds.upper_inclusive,
            "rounding_rule": self.rounding_rule, "close_time": self.close_time.isoformat() if self.close_time else None,
            "determination_time": self.determination_time.isoformat() if self.determination_time else None,
            "tick_size": None if self.tick_size is None else str(self.tick_size), "minimum_quantity": None if self.minimum_quantity is None else str(self.minimum_quantity),
            "quantity_step": None if self.quantity_step is None else str(self.quantity_step), "fee_class": self.fee_class,
            "correlation_group": self.correlation_group, "verified_by": self.verified_by, "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "ContractSpec":
        def dec(k: str) -> Decimal | None:
            v = raw.get(k)
            return None if v in (None, "") else parse_decimal(v, field=k)

        def dt(k: str) -> datetime | None:
            v = raw.get(k)
            return None if v in (None, "") else parse_utc(v, field=k)

        window = None
        if raw.get("observation_start_utc") and raw.get("observation_end_utc"):
            conv = raw.get("time_convention") or DayConvention.EXPLICIT_INTERVAL.value
            try:
                conv_e = DayConvention(conv)
            except ValueError as exc:
                raise ContractError("time_convention_unknown", str(conv)) from exc
            window = Window(parse_utc(raw["observation_start_utc"], field="observation_start_utc"), parse_utc(raw["observation_end_utc"], field="observation_end_utc"),
                            conv_e, str(raw.get("source_timezone") or ""), raw.get("source_standard_offset_seconds"))
        pt = raw.get("payoff_type")
        try:
            payoff_type = None if pt in (None, "") else PayoffType(str(pt))
        except ValueError as exc:
            raise ContractError("contract_payoff_type_unknown", str(pt)) from exc
        tc = raw.get("time_convention")
        try:
            time_convention = None if tc in (None, "") else DayConvention(str(tc))
        except ValueError as exc:
            raise ContractError("time_convention_unknown", str(tc)) from exc
        try:
            status = SpecStatus(str(raw.get("status") or "unverified"))
        except ValueError:
            status = SpecStatus.UNVERIFIED
        return cls(
            venue=str(raw.get("venue") or ""), market_id=str(raw.get("market_id") or ""), event_id=str(raw.get("event_id") or ""),
            outcome_id=str(raw.get("outcome_id") or "yes"), rules_url=str(raw.get("rules_url") or ""), rules_sha256=raw.get("rules_sha256") or None,
            rules_effective_at=dt("rules_effective_at"), payoff_type=payoff_type, payoff_definition=str(raw.get("payoff_definition") or ""),
            payout_scale=dec("payout_scale") or Decimal("1.00"), scalar_min=dec("scalar_min"), scalar_max=dec("scalar_max"),
            settlement_source=str(raw.get("settlement_source") or ""), station_or_index=str(raw.get("station_or_index") or ""),
            observation_window=window, time_convention=time_convention, source_timezone=str(raw.get("source_timezone") or ""),
            source_standard_offset_seconds=raw.get("source_standard_offset_seconds"), unit=str(raw.get("unit") or ""),
            bounds=Bounds(dec("lower_bound"), raw.get("lower_inclusive"), dec("upper_bound"), raw.get("upper_inclusive")),
            rounding_rule=str(raw.get("rounding_rule") or ""), close_time=dt("close_time"), determination_time=dt("determination_time"),
            tick_size=dec("tick_size"), minimum_quantity=dec("minimum_quantity"), quantity_step=dec("quantity_step"),
            fee_class=str(raw.get("fee_class") or ""), correlation_group=str(raw.get("correlation_group") or ""), status=status,
            verified_by=str(raw.get("verified_by") or ""), schema_version=str(raw.get("schema_version") or "1.0.0"), extra=dict(raw.get("extra") or {}),
        )


def check_partition(specs: list[ContractSpec], *, domain_min: Decimal, domain_max: Decimal, step: Decimal) -> list[str]:
    """For a family of binary buckets/thresholds over one settlement value (WX-02): every grid point in
    [domain_min, domain_max] must belong to exactly one spec. Returns registered reasons (empty = clean)."""
    reasons: set[str] = set()
    v = domain_min
    while v <= domain_max:
        hits = sum(1 for s in specs if s.payoff_type is PayoffType.BINARY and not s.bounds.validate() and s.bounds.contains(v))
        if hits == 0:
            reasons.add("contract_partition_gap")
        elif hits > 1:
            reasons.add("contract_partition_overlap")
        v += step
    return sorted(reasons)
