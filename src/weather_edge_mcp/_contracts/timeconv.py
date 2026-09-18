"""Time conventions (WP-02-A3, scenarios WX-03/WX-04, DT-01).

Three distinct, non-interchangeable day conventions:

* ``LOCAL_STANDARD_DAY``  midnight-to-midnight in the location's STANDARD time all year (no DST). This is what
  the NWS daily climate report uses (S09): during daylight saving time the day runs 01:00 through 00:59 of
  the next civil day. Requires an explicit ``standard_offset_seconds``; a zone name alone is not enough.
* ``CIVIL_DAY``           midnight-to-midnight in the civil (DST-aware) zone; 23 or 25 hours on transition days.
* ``EXPLICIT_INTERVAL``   the contract states its own UTC start/end.

All windows are half-open ``[start_utc, end_utc)``. Every datetime is timezone-aware UTC. Four timestamps are
kept apart on observations: ``source_time`` (when the phenomenon happened / the venue stamped it),
``received_time`` (when our system first saw it), ``information_cutoff`` (the latest source time a decision
may use) and the settlement period the observation belongs to.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ContractError


class DayConvention(str, Enum):
    LOCAL_STANDARD_DAY = "LOCAL_STANDARD_DAY"
    CIVIL_DAY = "CIVIL_DAY"
    EXPLICIT_INTERVAL = "EXPLICIT_INTERVAL"


def parse_utc(value: Any, *, field: str = "time") -> datetime:
    """Strict aware-datetime parse (ISO-8601 with offset, or 'Z'). Naive input refuses."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ContractError("time_not_timezone_aware", field)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        raise ContractError("time_missing", field)
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ContractError("time_unparseable", f"{field}={value!r}") from exc
    if parsed.tzinfo is None:
        raise ContractError("time_not_timezone_aware", f"{field}={value!r}")
    return parsed.astimezone(timezone.utc)


def epoch_utc(value: Any, *, field: str = "time", unit: str = "s") -> datetime:
    """Integer epoch (s or ms) -> aware UTC. Unit must be stated by the caller from the venue docs."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ContractError("time_unparseable", f"{field}={value!r}")
    try:
        n = int(value)
    except ValueError as exc:
        raise ContractError("time_unparseable", f"{field}={value!r}") from exc
    if unit == "ms":
        return datetime.fromtimestamp(n / 1000, tz=timezone.utc)
    if unit == "s":
        return datetime.fromtimestamp(n, tz=timezone.utc)
    raise ContractError("time_unparseable", f"unknown epoch unit {unit}")


@dataclass(frozen=True)
class Window:
    start_utc: datetime
    end_utc: datetime
    convention: DayConvention
    zone: str = ""
    standard_offset_seconds: int | None = None

    def __post_init__(self) -> None:
        if self.start_utc.tzinfo is None or self.end_utc.tzinfo is None:
            raise ContractError("time_not_timezone_aware", "window bounds")
        if self.end_utc <= self.start_utc:
            raise ContractError("time_interval_inverted", f"{self.start_utc.isoformat()} >= {self.end_utc.isoformat()}")

    def contains(self, ts: datetime) -> bool:
        """Half-open membership: start inclusive, end exclusive."""
        ts = parse_utc(ts, field="ts")
        return self.start_utc <= ts < self.end_utc

    @property
    def hours(self) -> float:
        return (self.end_utc - self.start_utc).total_seconds() / 3600.0


def observation_window(
    day: date | str,
    convention: DayConvention | str,
    *,
    zone: str | None = None,
    standard_offset_seconds: int | None = None,
    explicit_start_utc: Any = None,
    explicit_end_utc: Any = None,
) -> Window:
    """Build the half-open UTC window for one settlement day under an explicitly specified convention.

    Nothing is inferred: LOCAL_STANDARD_DAY needs ``standard_offset_seconds`` (e.g. -18000 for New York),
    CIVIL_DAY needs an IANA ``zone``, EXPLICIT_INTERVAL needs both UTC bounds.
    """
    try:
        conv = convention if isinstance(convention, DayConvention) else DayConvention(str(convention))
    except ValueError as exc:
        raise ContractError("time_convention_unknown", str(convention)) from exc
    if isinstance(day, str):
        try:
            day = date.fromisoformat(day)
        except ValueError as exc:
            raise ContractError("time_unparseable", f"day={day!r}") from exc

    if conv is DayConvention.EXPLICIT_INTERVAL:
        if explicit_start_utc is None or explicit_end_utc is None:
            raise ContractError("time_explicit_interval_missing")
        return Window(parse_utc(explicit_start_utc, field="start"), parse_utc(explicit_end_utc, field="end"), conv, zone or "")

    if conv is DayConvention.LOCAL_STANDARD_DAY:
        if type(standard_offset_seconds) is not int:
            raise ContractError("time_standard_offset_missing", "LOCAL_STANDARD_DAY requires standard_offset_seconds")
        if abs(standard_offset_seconds) > 14 * 3600:
            raise ContractError("time_standard_offset_missing", f"implausible offset {standard_offset_seconds}")
        std = timezone(timedelta(seconds=standard_offset_seconds))
        start_local = datetime(day.year, day.month, day.day, tzinfo=std)
        end_local = start_local + timedelta(days=1)          # fixed offset: always exactly 24h
        return Window(start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), conv, zone or "", standard_offset_seconds)

    # CIVIL_DAY
    if not zone:
        raise ContractError("time_zone_unknown", "CIVIL_DAY requires an IANA zone")
    try:
        z = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ContractError("time_zone_unknown", zone) from exc
    d1 = day + timedelta(days=1)
    start_local = datetime(day.year, day.month, day.day, tzinfo=z)
    end_local = datetime(d1.year, d1.month, d1.day, tzinfo=z)   # calendar arithmetic, never +24h
    return Window(start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), conv, zone)


def standard_offset_for_zone(zone: str, *, reference_year: int) -> int:
    """Standard (non-DST) UTC offset in seconds for an IANA zone, taken from a January and a July instant:
    the smaller offset of the two is standard time in both hemispheres. Recorded, not guessed, once per
    contract spec; callers store the value they used."""
    try:
        z = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ContractError("time_zone_unknown", zone) from exc
    jan = datetime(reference_year, 1, 15, 12, tzinfo=z).utcoffset()
    jul = datetime(reference_year, 7, 15, 12, tzinfo=z).utcoffset()
    if jan is None or jul is None:
        raise ContractError("time_zone_unknown", zone)
    return int(min(jan, jul).total_seconds())


@dataclass(frozen=True)
class Timestamps:
    """Point-in-time metadata retained on every observation (DT-01/DT-02)."""
    source_time: datetime
    received_time: datetime
    information_cutoff: datetime | None = None
    settlement_period: Window | None = None
    source_time_convention: str = "utc"   # how the source expressed it, e.g. "utc", "local_standard(-18000)", "epoch_ms"

    def __post_init__(self) -> None:
        for name in ("source_time", "received_time"):
            v = getattr(self, name)
            if v.tzinfo is None:
                raise ContractError("time_not_timezone_aware", name)
        if self.received_time < self.source_time - timedelta(seconds=1):
            # received before it happened: clock skew or a backdated archive; refuse rather than reorder
            raise ContractError("time_received_before_source", f"received={self.received_time.isoformat()} source={self.source_time.isoformat()}")

    def usable_at(self, decision_time: datetime) -> bool:
        """An observation may inform a decision only once it has been RECEIVED, regardless of source time."""
        return self.received_time <= parse_utc(decision_time, field="decision_time")

    def within_cutoff(self) -> bool:
        return self.information_cutoff is None or self.source_time <= self.information_cutoff
