"""Weather contract resolver: the official contract, not a plausible neighbouring measurement (WP-11).

One resolver for public (MCP) and private (trading/replay/grading) consumers. It turns a Kalshi weather market
payload plus the registered series rule into a ``WeatherContract`` whose semantics are all explicit:

* station / product / settlement source come from the SERIES REGISTRY (``config/weather_series.json``) and are
  verified against the market's own rules text when that text is supplied (``rules_match`` substrings); a mismatch
  refuses (``weather_station_rule_mismatch``), an unregistered series refuses (``weather_series_unknown``);
* the market DATE comes from the event ticker token (``KXHIGHNY-26SEP18`` -> 2026-09-18), never from "today";
* the observation WINDOW is built with the registered day convention: daily high/low products settle on the NWS
  Daily Climate Report, which uses LOCAL STANDARD TIME (S09: during DST the day runs 01:00 to 00:59 local next day),
  so LOCAL_STANDARD_DAY with the zone's standard offset; hourly products need an EXPLICIT_INTERVAL from the rules;
* the THRESHOLD comes from structured strike fields (floor_strike/cap_strike/strike_type) first; a label
  (``yes_sub_title``/``subtitle``) is parsed only with a strict grammar that keeps the sign, decimals and the
  inclusivity word, and only when it does not contradict the structured fields;
* forecast periods are matched to the contract date (today and tomorrow never share a period); a missing matching
  vintage refuses (``weather_forecast_vintage_missing``);
* settlement evaluation refuses a preliminary or wrong-product report (``weather_report_not_final`` /
  ``weather_report_product_mismatch``).

Nothing here contacts a network. Source timestamps without an offset are never relabelled as UTC: callers pass
the documented zone of that source explicitly (``local_time_in_zone``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contract_spec import Bounds, ContractSpec, PayoffType, SpecStatus
from .errors import ContractError
from .hashes import sha256_json
from .timeconv import DayConvention, Window, observation_window, parse_utc, standard_offset_for_zone

MONTHS = {"JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12}
_HERE = Path(__file__).resolve()
# canonical location (piggybank-kalshi/config) or a copy next to a vendored module (weather-edge-mcp)
DEFAULT_REGISTRY_PATH = next((p for p in (_HERE.parents[2] / "config" / "weather_series.json", _HERE.with_name("weather_series.json")) if p.exists()),
                             _HERE.parents[2] / "config" / "weather_series.json")


class WeatherProduct(str, Enum):
    DAILY_HIGH = "daily_high"
    DAILY_LOW = "daily_low"
    HOURLY_TEMP = "hourly_temp"


@dataclass(frozen=True)
class SeriesRule:
    series: str
    product: WeatherProduct
    station_id: str                  # the settlement station as the rules name it (CLI site code or ICAO)
    station_label: str
    settlement_source: str           # "NWS Daily Climate Report" | "The Weather Company"
    zone: str                        # IANA zone of the station
    day_convention: DayConvention
    unit: str = "F"
    rounding_rule: str = "integer_degrees_F"
    rules_match: tuple[str, ...] = ()   # aliases of the SAME station; the rules text must contain at least one (case-insensitive)
    provenance: str = "reported"     # reported | verified | conflict
    notes: str = ""
    station_candidates: tuple[tuple[str, tuple[str, ...]], ...] = ()   # (station_id, rules_match) when the station is contested


def load_series_registry(path: str | Path | None = None) -> dict[str, SeriesRule]:
    p = Path(path) if path is not None else DEFAULT_REGISTRY_PATH
    raw = json.loads(p.read_text(encoding="utf-8"))
    out: dict[str, SeriesRule] = {}
    for row in raw.get("series", []):
        try:
            conv = DayConvention(row["day_convention"])
            product = WeatherProduct(row["product"])
        except (KeyError, ValueError) as exc:
            raise ContractError("contract_rules_missing", f"weather_series.json: {row.get('series')}: {exc}") from exc
        out[str(row["series"]).upper()] = SeriesRule(
            series=str(row["series"]).upper(), product=product, station_id=str(row["station_id"]), station_label=str(row.get("station_label", "")),
            settlement_source=str(row["settlement_source"]), zone=str(row["zone"]), day_convention=conv, unit=str(row.get("unit", "F")),
            rounding_rule=str(row.get("rounding_rule", "integer_degrees_F")), rules_match=tuple(row.get("rules_match") or ()),
            provenance=str(row.get("provenance", "reported")), notes=str(row.get("notes", "")),
            station_candidates=tuple((str(c["station_id"]), tuple(c.get("rules_match") or ())) for c in (row.get("station_candidates") or ())),
        )
    return out


def resolve_station(rule: SeriesRule, rules_text: str | None) -> SeriesRule:
    """A contested station (``station_candidates``) is resolved ONLY by the market's rules text naming exactly one
    candidate; otherwise the market refuses. A single-station rule is returned unchanged."""
    if not rule.station_candidates:
        return rule
    text = (rules_text or "").lower()
    if not text.strip():
        raise ContractError("contract_rules_missing", f"{rule.series}: station is contested ({[c[0] for c in rule.station_candidates]}); rules text required")
    hits = [sid for sid, needles in rule.station_candidates if needles and any(n.lower() in text for n in needles)]
    if len(hits) != 1:
        raise ContractError("weather_station_rule_mismatch", f"{rule.series}: rules text names {hits or 'no'} candidate station(s); need exactly one")
    sid = hits[0]
    needles = dict(rule.station_candidates)[sid]
    return SeriesRule(rule.series, rule.product, sid, f"{rule.station_label} -> {sid}", rule.settlement_source, rule.zone, rule.day_convention,
                      rule.unit, rule.rounding_rule, needles, "verified" if rule.provenance == "verified" else "reported", rule.notes, ())


# ------------------------------------------------------------------------------------------------- date / window
def parse_event_date(event_ticker: str) -> date:
    """``KXHIGHNY-26SEP18`` -> 2026-09-18. Anything else refuses; no other field is consulted."""
    parts = str(event_ticker or "").upper().split("-")
    if len(parts) < 2:
        raise ContractError("contract_market_id_missing", f"event ticker {event_ticker!r} has no date token")
    tok = parts[1]
    m = re.fullmatch(r"(\d{2})([A-Z]{3})(\d{2})", tok)
    if not m or m.group(2) not in MONTHS:
        raise ContractError("time_unparseable", f"event date token {tok!r}")
    try:
        return date(2000 + int(m.group(1)), MONTHS[m.group(2)], int(m.group(3)))
    except ValueError as exc:
        raise ContractError("time_unparseable", f"event date token {tok!r}") from exc


def contract_window(rule: SeriesRule, day: date, *, explicit_start_utc: Any = None, explicit_end_utc: Any = None) -> Window:
    if rule.day_convention is DayConvention.LOCAL_STANDARD_DAY:
        offset = standard_offset_for_zone(rule.zone, reference_year=day.year)
        return observation_window(day, rule.day_convention, zone=rule.zone, standard_offset_seconds=offset)
    if rule.day_convention is DayConvention.CIVIL_DAY:
        return observation_window(day, rule.day_convention, zone=rule.zone)
    return observation_window(day, rule.day_convention, zone=rule.zone, explicit_start_utc=explicit_start_utc, explicit_end_utc=explicit_end_utc)


def local_time_in_zone(value: str, zone: str) -> datetime:
    """A source timestamp WITHOUT an offset, interpreted in the zone the source documents (e.g. IEM ``local_valid``).
    Never call this to relabel an ambiguous time as UTC; an offset-bearing input is parsed as such."""
    if not isinstance(value, str) or not value.strip():
        raise ContractError("time_missing", "local timestamp")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError("time_unparseable", value) from exc
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc)
    try:
        z = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ContractError("time_zone_unknown", zone) from exc
    local = parsed.replace(tzinfo=z)
    # a nonexistent or ambiguous wall-clock time on a DST changeover cannot be mapped honestly
    if local.utcoffset() != (local + timedelta(hours=1)).utcoffset() and local.fold == 0:
        back = local.astimezone(timezone.utc).astimezone(z)
        if back.replace(tzinfo=None) != parsed:
            raise ContractError("time_unparseable", f"{value} does not exist in {zone} (DST gap)")
        alt = parsed.replace(tzinfo=z, fold=1)
        if alt.utcoffset() != local.utcoffset():
            raise ContractError("time_unparseable", f"{value} is ambiguous in {zone} (DST overlap)")
    return local.astimezone(timezone.utc)


# ------------------------------------------------------------------------------------------------- thresholds
_NUM = r"([+-]?\d+(?:\.\d+)?)"
_LABEL_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(rf"^\s*{_NUM}\s*°?\s*(?:F)?\s*(?:to|-|–)\s*{_NUM}\s*°?\s*(?:F)?\s*$", re.I), "between"),
    (re.compile(rf"^\s*{_NUM}\s*°?\s*(?:F)?\s*or\s+(?:above|higher|more|greater)\s*$", re.I), "greater_or_equal"),
    (re.compile(rf"^\s*{_NUM}\s*°?\s*(?:F)?\s*or\s+(?:below|lower|less)\s*$", re.I), "less_or_equal"),
    (re.compile(rf"^\s*(?:above|higher than|greater than|more than)\s*{_NUM}\s*°?\s*(?:F)?\s*$", re.I), "greater"),
    (re.compile(rf"^\s*(?:below|lower than|less than|under)\s*{_NUM}\s*°?\s*(?:F)?\s*$", re.I), "less"),
]


def _dec(v: Any, field_name: str) -> Decimal:
    if isinstance(v, bool) or v is None:
        raise ContractError("contract_bounds_invalid", f"{field_name}={v!r}")
    try:
        return Decimal(str(v))
    except InvalidOperation as exc:
        raise ContractError("contract_bounds_invalid", f"{field_name}={v!r}") from exc


def bounds_from_strike_fields(market: Mapping[str, Any]) -> tuple[Bounds, str] | None:
    """Structured strike fields -> Bounds with explicit inclusivity. None when the payload has no strike fields.
    An unknown strike_type yields bounds with inclusivity None (the caller may resolve it from a validated label)."""
    st = str(market.get("strike_type") or "").lower()
    lo, hi = market.get("floor_strike"), market.get("cap_strike")
    if lo in (None, "") and hi in (None, ""):
        return None
    lo_d = None if lo in (None, "") else _dec(lo, "floor_strike")
    hi_d = None if hi in (None, "") else _dec(hi, "cap_strike")
    if st == "greater":
        return Bounds(lower=lo_d, lower_inclusive=False), "greater"
    if st == "greater_or_equal":
        return Bounds(lower=lo_d, lower_inclusive=True), "greater_or_equal"
    if st == "less":
        return Bounds(upper=hi_d if hi_d is not None else lo_d, upper_inclusive=False), "less"
    if st == "less_or_equal":
        return Bounds(upper=hi_d if hi_d is not None else lo_d, upper_inclusive=True), "less_or_equal"
    if st == "between":
        return Bounds(lower=lo_d, lower_inclusive=True, upper=hi_d, upper_inclusive=True), "between"
    return Bounds(lower=lo_d, upper=hi_d), st or "unknown"


def bounds_from_label(label: str) -> tuple[Bounds, str] | None:
    """Strict label grammar. Keeps sign and decimals; the inclusivity word decides the bound type. Returns None when
    the label does not match any known form (the caller then refuses; nothing is guessed from bare digits)."""
    if not isinstance(label, str) or not label.strip():
        return None
    for pat, kind in _LABEL_PATTERNS:
        m = pat.match(label)
        if not m:
            continue
        if kind == "between":
            lo, hi = Decimal(m.group(1)), Decimal(m.group(2))
            if hi < lo:
                raise ContractError("contract_bounds_invalid", f"label {label!r}: reversed range")
            return Bounds(lower=lo, lower_inclusive=True, upper=hi, upper_inclusive=True), kind
        v = Decimal(m.group(1))
        if kind == "greater_or_equal":
            return Bounds(lower=v, lower_inclusive=True), kind
        if kind == "less_or_equal":
            return Bounds(upper=v, upper_inclusive=True), kind
        if kind == "greater":
            return Bounds(lower=v, lower_inclusive=False), kind
        return Bounds(upper=v, upper_inclusive=False), kind
    return None


def integer_bounds(b: Bounds) -> tuple[int | None, int | None]:
    """(smallest, largest) whole-degree value that satisfies the bounds; None for an open side. Strict bounds are
    shifted with math.floor/math.ceil (Decimal // truncates toward zero and must not be used here)."""
    import math

    lo = None if b.lower is None else (math.ceil(b.lower) if b.lower_inclusive else math.floor(b.lower) + 1)
    hi = None if b.upper is None else (math.floor(b.upper) if b.upper_inclusive else math.ceil(b.upper) - 1)
    return lo, hi


def resolve_bounds(market: Mapping[str, Any]) -> tuple[Bounds, str]:
    """Structured fields first; the label may only CONFIRM them or supply inclusivity a custom strike_type left
    unknown. A label that contradicts the structured fields refuses (``contract_bounds_invalid``)."""
    structured = bounds_from_strike_fields(market)
    label = market.get("yes_sub_title") or market.get("subtitle") or ""
    from_label = bounds_from_label(str(label)) if label else None
    if structured is None:
        if from_label is None:
            raise ContractError("contract_bounds_invalid", "no strike fields and no parseable label")
        return from_label[0], f"label:{from_label[1]}"
    b, kind = structured
    problems = b.validate()
    if "contract_bounds_invalid" in problems:
        raise ContractError("contract_bounds_invalid", f"strike fields {kind} {b.lower}..{b.upper}")
    if problems == []:
        if from_label is not None:
            lb = from_label[0]
            # direction: a lower-only structured bound with an upper-only label (or vice versa) is a reversed threshold
            if ((b.lower is not None and b.upper is None) and (lb.lower is None and lb.upper is not None)) or                ((b.upper is not None and b.lower is None) and (lb.upper is None and lb.lower is not None)):
                raise ContractError("contract_bounds_invalid", f"label {label!r} reverses the direction of strike_type {kind}")
            if (lb.lower is not None and b.lower is not None and lb.lower != b.lower) or (lb.upper is not None and b.upper is not None and lb.upper != b.upper):
                # the same contract may be worded differently on whole degrees ("above 83" == "84 or above"): accept
                # when both describe the same set of whole-degree values; otherwise it is a real contradiction
                if integer_bounds(lb) != integer_bounds(b):
                    raise ContractError("contract_bounds_invalid", f"label {label!r} contradicts strike fields {kind} {b.lower}..{b.upper}")
        return b, f"strike_type:{kind}"
    # inclusivity unknown from the payload: a validated label may resolve it, if its numbers agree
    if from_label is not None:
        lb = from_label[0]
        if (b.lower is None or lb.lower == b.lower) and (b.upper is None or lb.upper == b.upper):
            return lb, f"label_resolved_inclusivity:{from_label[1]}"
        raise ContractError("contract_bounds_invalid", f"label {label!r} does not match strike fields {b.lower}..{b.upper}")
    raise ContractError("contract_bounds_inclusivity_missing", f"strike_type={kind!r} and no label")


# ------------------------------------------------------------------------------------------------- the contract
@dataclass(frozen=True)
class WeatherContract:
    spec: ContractSpec
    rule: SeriesRule
    day: date
    window: Window
    bounds_provenance: str
    rules_verified: bool
    rules_sha256: str | None = None

    @property
    def market_id(self) -> str:
        return self.spec.market_id

    def payoff_yes(self, value: Decimal) -> bool:
        return self.spec.bounds.contains(value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "market_id": self.market_id, "series": self.rule.series, "product": self.rule.product.value, "station_id": self.rule.station_id,
            "settlement_source": self.rule.settlement_source, "zone": self.rule.zone, "day": self.day.isoformat(),
            "day_convention": self.rule.day_convention.value, "window_start_utc": self.window.start_utc.isoformat(),
            "window_end_utc": self.window.end_utc.isoformat(), "unit": self.rule.unit, "rounding_rule": self.rule.rounding_rule,
            "bounds": {"lower": None if self.spec.bounds.lower is None else str(self.spec.bounds.lower), "lower_inclusive": self.spec.bounds.lower_inclusive,
                       "upper": None if self.spec.bounds.upper is None else str(self.spec.bounds.upper), "upper_inclusive": self.spec.bounds.upper_inclusive},
            "bounds_provenance": self.bounds_provenance, "rules_verified": self.rules_verified, "rules_sha256": self.rules_sha256,
            "station_provenance": self.rule.provenance,
        }


def series_of(market: Mapping[str, Any]) -> str:
    ev = str(market.get("event_ticker") or "")
    tk = str(market.get("ticker") or "")
    base = (ev or tk).upper().split("-")[0]
    if not base:
        raise ContractError("contract_market_id_missing")
    return base


def rules_text_of(market: Mapping[str, Any]) -> str | None:
    """The market's own rules material: rules_primary, rules_secondary and settlement_sources (names and URLs).
    Never the title or subtitle: those are marketing labels, not the contract."""
    parts: list[str] = []
    for key in ("rules_primary", "rules_secondary"):
        v = market.get(key)
        if isinstance(v, str) and v.strip():
            parts.append(v.strip())
    src = market.get("settlement_sources")
    if isinstance(src, list):
        for s in src:
            if isinstance(s, Mapping):
                parts.extend(str(s.get(k)) for k in ("name", "url") if s.get(k))
            elif isinstance(s, str):
                parts.append(s)
    return "\n".join(parts) if parts else None


def verify_rules_text(rule: SeriesRule, rules_text: str | None) -> tuple[bool, str | None]:
    """True when at least one registered alias of the station (``rules_match``) appears in the market's rules text."""
    if rules_text is None or not str(rules_text).strip():
        return False, None
    text = str(rules_text)
    digest = sha256_json({"rules_text": text})
    low = text.lower()
    if not rule.rules_match:
        return False, digest
    return any(s.lower() in low for s in rule.rules_match), digest


def resolve_weather_contract(market: Mapping[str, Any], *, registry: Mapping[str, SeriesRule], rules_text: str | None = None,
                             require_verified_rules: bool = False, explicit_start_utc: Any = None, explicit_end_utc: Any = None) -> WeatherContract:
    if not isinstance(market, Mapping):
        raise ContractError("payload_schema_unknown", "market payload not an object")
    series = series_of(market)
    rule = registry.get(series)
    if rule is None:
        raise ContractError("weather_series_unknown", series)
    rule = resolve_station(rule, rules_text)
    day = parse_event_date(str(market.get("event_ticker") or market.get("ticker") or ""))
    verified, digest = verify_rules_text(rule, rules_text)
    if rules_text is not None and str(rules_text).strip() and not verified:
        raise ContractError("weather_station_rule_mismatch", f"{series}: rules text names none of {rule.rules_match}")
    if require_verified_rules and not verified:
        raise ContractError("contract_rules_missing", f"{series}: rules text required to verify station/product")
    if rule.product is WeatherProduct.HOURLY_TEMP and rule.day_convention is not DayConvention.EXPLICIT_INTERVAL:
        raise ContractError("time_convention_unknown", f"{series}: hourly product needs EXPLICIT_INTERVAL")
    window = contract_window(rule, day, explicit_start_utc=explicit_start_utc, explicit_end_utc=explicit_end_utc)
    bounds, provenance = resolve_bounds(market)
    close_time = market.get("close_time")
    exp_time = market.get("expiration_time")
    lo, hi = bounds.lower, bounds.upper
    if lo is not None and hi is not None:
        payoff = f"{lo} {'<=' if bounds.lower_inclusive else '<'} {rule.product.value} {'<=' if bounds.upper_inclusive else '<'} {hi} {rule.unit}"
    elif lo is not None:
        payoff = f"{rule.product.value} {'>=' if bounds.lower_inclusive else '>'} {lo} {rule.unit}"
    else:
        payoff = f"{rule.product.value} {'<=' if bounds.upper_inclusive else '<'} {hi} {rule.unit}"
    spec = ContractSpec(
        venue="kalshi", market_id=str(market.get("ticker") or "").upper(), event_id=str(market.get("event_ticker") or "").upper(),
        rules_url=str(market.get("rules_primary") or ""), rules_sha256=digest, payoff_type=PayoffType.BINARY, payoff_definition=payoff,
        settlement_source=rule.settlement_source, station_or_index=rule.station_id, observation_window=window,
        time_convention=rule.day_convention, source_timezone=rule.zone, source_standard_offset_seconds=window.standard_offset_seconds,
        unit=rule.unit, bounds=bounds, rounding_rule=rule.rounding_rule,
        close_time=parse_utc(close_time, field="close_time") if close_time else None,
        determination_time=parse_utc(exp_time, field="expiration_time") if exp_time else None,
        status=SpecStatus.VERIFIED if verified and rule.provenance == "verified" else SpecStatus.UNVERIFIED,
        extra={"series": series, "product": rule.product.value, "station_label": rule.station_label, "bounds_provenance": provenance},
    )
    return WeatherContract(spec=spec, rule=rule, day=day, window=window, bounds_provenance=provenance, rules_verified=verified, rules_sha256=digest)


# ------------------------------------------------------------------------------------------------- forecasts
@dataclass(frozen=True)
class ForecastMatch:
    period: Mapping[str, Any]
    value: Decimal
    period_start_utc: datetime
    period_end_utc: datetime
    generated_at: datetime | None
    received_at: datetime | None
    local_date: date


def match_forecast_period(contract: WeatherContract, periods: list[Mapping[str, Any]], *, generated_at: Any = None, received_at: Any = None,
                          decision_time: datetime | None = None) -> ForecastMatch:
    """The NWS period that covers THIS contract's local day for its product: the daytime period whose local start
    date equals the contract date (daily high) or the night period ending on the contract date (daily low). The
    first daytime period in the feed is NOT "the" forecast: for a tomorrow market it belongs to today. Missing ->
    ``weather_forecast_vintage_missing``. A ``decision_time`` earlier than ``received_at`` refuses (DT-02)."""
    try:
        z = ZoneInfo(contract.rule.zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ContractError("time_zone_unknown", contract.rule.zone) from exc
    gen = parse_utc(generated_at, field="generated_at") if generated_at else None
    rec = parse_utc(received_at, field="received_at") if received_at else None
    if decision_time is not None:
        dt = parse_utc(decision_time, field="decision_time")
        if rec is not None and rec > dt:
            raise ContractError("time_received_before_source", f"forecast received {rec.isoformat()} after decision time {dt.isoformat()}")
    want_daytime = contract.rule.product is WeatherProduct.DAILY_HIGH
    for p in periods:
        if not isinstance(p, Mapping) or "startTime" not in p or "endTime" not in p:
            continue
        start = parse_utc(p["startTime"], field="startTime")
        end = parse_utc(p["endTime"], field="endTime")
        is_day = bool(p.get("isDaytime"))
        if want_daytime:
            if is_day and start.astimezone(z).date() == contract.day:
                return ForecastMatch(p, _dec(p.get("temperature"), "temperature"), start, end, gen, rec, contract.day)
        else:
            if (not is_day) and end.astimezone(z).date() == contract.day:
                return ForecastMatch(p, _dec(p.get("temperature"), "temperature"), start, end, gen, rec, contract.day)
    raise ContractError("weather_forecast_vintage_missing", f"{contract.market_id}: no {'daytime' if want_daytime else 'night'} period for {contract.day.isoformat()} in {contract.rule.zone}")


# ------------------------------------------------------------------------------------------------- settlement
@dataclass(frozen=True)
class OfficialReading:
    source: str            # "NWS Daily Climate Report" | "The Weather Company" | ...
    station_id: str
    product: WeatherProduct
    day: date
    value: Decimal
    final: bool
    report_time: datetime | None = None
    reference: str = ""


def evaluate_settlement(contract: WeatherContract, reading: OfficialReading) -> bool:
    """YES/NO from an OFFICIAL final reading of the SAME source/station/product/day. Anything else refuses."""
    if reading.source != contract.rule.settlement_source:
        raise ContractError("weather_report_product_mismatch", f"source {reading.source!r} != {contract.rule.settlement_source!r}")
    if reading.station_id.upper() != contract.rule.station_id.upper():
        raise ContractError("weather_station_rule_mismatch", f"reading station {reading.station_id} != {contract.rule.station_id}")
    if reading.product is not contract.rule.product:
        raise ContractError("weather_report_product_mismatch", f"reading product {reading.product.value} != {contract.rule.product.value}")
    if reading.day != contract.day:
        raise ContractError("weather_report_product_mismatch", f"reading day {reading.day} != {contract.day}")
    if not reading.final:
        raise ContractError("weather_report_not_final", reading.reference or "preliminary")
    return contract.payoff_yes(reading.value)


def observation_counts(contract: WeatherContract, observed_at: datetime) -> bool:
    """Does an observation at ``observed_at`` (aware) fall inside this contract's official window?"""
    return contract.window.contains(observed_at)


# ------------------------------------------------------------------------------------------------- intraday locks
def certain_sides(contract: WeatherContract, running_max: Decimal, *, margin: Decimal = Decimal("0")) -> list[str]:
    """Which sides are already CERTAIN from a running intraday maximum (daily-high products only), honouring the
    bounds' inclusivity: YES when the bucket has no upper bound and ``running_max - margin`` satisfies the lower bound;
    NO when the bucket has an upper bound that ``running_max - margin`` already exceeds. The margin is the caller's
    basis-risk buffer between intraday observations and the official climate report; it never loosens a bound."""
    if contract.rule.product is not WeatherProduct.DAILY_HIGH:
        raise ContractError("contract_payoff_type_unknown", f"certain_sides needs daily_high, got {contract.rule.product.value}")
    if margin < Decimal("0"):
        raise ContractError("contract_bounds_invalid", "margin must be >= 0")
    b = contract.spec.bounds
    v = running_max - margin
    sides: list[str] = []
    if b.upper is None and b.lower is not None and b.contains(v):
        sides.append("yes")
    if b.upper is not None and (v > b.upper or (v == b.upper and not b.upper_inclusive)):
        sides.append("no")
    return sides
