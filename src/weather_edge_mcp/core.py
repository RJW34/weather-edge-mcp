"""Core weather signal logic shared by MCP and web transports.

WP-11 (2026-09-18): every market is evaluated through the vendored contract resolver (``_contracts/weather.py``,
copied verbatim from piggybank-kalshi and checked by a manifest) so the public signals and the private trading
code share ONE definition of station, product, official day (local standard time) and threshold inclusivity:

* the forecast period is matched to EACH market's own day (today and tomorrow never share the first daytime period;
  a market without a matching vintage is reported as refused, not priced);
* thresholds come from the structured strike fields, signs and decimals intact, inclusivity from ``strike_type``
  (a label may only confirm them); bare digits in a subtitle are never a threshold;
* a series whose settlement station the rules do not name (or is contested, e.g. Los Angeles) is refused;
* probabilities integrate the forecast error over the integers the contract pays on (NWS climate reports whole
  degrees F), so a strict ``> 63`` and an inclusive ``>= 64`` price identically and ``>= 64`` vs ``> 64`` differ.

The network fetchers are thin; ``build_signals`` is pure and unit-tested on fixtures.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx

from ._contracts import weather as WC
from ._contracts.errors import ContractError

NWS_BASE = "https://api.weather.gov"
KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
AVIATION_WEATHER_BASE = "https://aviationweather.gov/api/data/metar"
CACHE_TTL = 300
# Kalshi taker fee on a binary: 0.07 * p * (1 - p) per contract (REPORTED rate; the fee registry in piggybank-kalshi
# is the owner of this number, see WP-05). Used only for the net-EV display, never for a settlement claim.
KALSHI_TAKER_FEE_RATE = 0.07


@dataclass(frozen=True)
class CityConfig:
    key: str
    label: str
    station: str
    metar_station: str
    nws_office: str
    nws_grid_x: int
    nws_grid_y: int
    kalshi_series: str
    sigma: float
    forecast_bias: float


# station/metar_station are DISPLAY hints only: the settlement station is resolved per market from the rules text
# by the vendored registry (config/weather_series.json). LA and Chicago are contested there and refuse without rules.
CITIES: dict[str, CityConfig] = {
    "nyc": CityConfig("nyc", "New York City", "Central Park", "KNYC", "OKX", 33, 37, "KXHIGHNY", 3.0, -1.0),
    "chicago": CityConfig("chicago", "Chicago", "Midway", "KMDW", "LOT", 76, 73, "KXHIGHCHI", 3.0, -0.5),
    "denver": CityConfig("denver", "Denver", "Denver", "KDEN", "BOU", 62, 60, "KXHIGHDEN", 4.0, 0.0),
    "miami": CityConfig("miami", "Miami", "MIA Airport", "KMIA", "MFL", 75, 54, "KXHIGHMIA", 3.5, -3.0),
    "la": CityConfig("la", "Los Angeles", "contested (rules decide KLAX vs Downtown KCQT)", "KLAX", "LOX", 154, 44, "KXHIGHLAX", 3.5, 0.0),
}

_cache: dict[str, dict[str, Any]] = {}
_REGISTRY = WC.load_series_registry()


def list_supported_cities() -> list[str]:
    return list(CITIES.keys())


def get_city(city: str) -> CityConfig:
    key = city.lower().strip()
    if key not in CITIES:
        raise ValueError(f"Unknown city '{city}'. Valid: {', '.join(CITIES.keys())}")
    return CITIES[key]


def get_cached(key: str) -> Any | None:
    entry = _cache.get(key)
    if entry and time.time() - entry["ts"] < CACHE_TTL:
        return entry["data"]
    return None


def set_cached(key: str, data: Any) -> None:
    _cache[key] = {"data": data, "ts": time.time()}


def ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def probability_from_bounds(bounds: Any, mean: float, sigma: float, *, rounding_rule: str = "integer_degrees_F") -> float:
    """P(official value satisfies ``bounds``) for a Gaussian forecast error, integrating over the INTEGERS the
    contract pays on (continuity correction at the half-degrees). Strict and inclusive bounds map to their integer
    equivalents: ``> 63`` == ``>= 64``; ``-3.5 strict`` == ``>= -3``."""
    if rounding_rule != "integer_degrees_F":
        raise ContractError("contract_payoff_type_unknown", f"rounding_rule {rounding_rule!r} not supported for pricing")
    lo_cut = -math.inf
    hi_cut = math.inf
    if bounds.lower is not None:
        lo = Decimal(bounds.lower)
        first_int = math.ceil(lo) if bounds.lower_inclusive else math.floor(lo) + 1          # smallest paying integer
        lo_cut = first_int - 0.5
    if bounds.upper is not None:
        hi = Decimal(bounds.upper)
        last_int = math.floor(hi) if bounds.upper_inclusive else math.ceil(hi) - 1           # largest paying integer
        hi_cut = last_int + 0.5
    if hi_cut <= lo_cut:
        return 0.0
    upper = 1.0 if hi_cut == math.inf else ncdf((hi_cut - mean) / sigma)
    lower = 0.0 if lo_cut == -math.inf else ncdf((lo_cut - mean) / sigma)
    return max(0.0, min(1.0, upper - lower))


def compute_probability(nws_high: float, low_f: int | None, high_f: int | None, is_over: bool, is_under: bool, *, sigma: float, forecast_bias: float) -> float:
    """Legacy signature kept for callers; inclusive integer bounds."""
    from ._contracts.contract_spec import Bounds

    b = Bounds(lower=None if low_f is None else Decimal(low_f), lower_inclusive=None if low_f is None else True,
               upper=None if high_f is None else Decimal(high_f), upper_inclusive=None if high_f is None else True)
    if b.lower is None and b.upper is None:
        return 0.0
    return probability_from_bounds(b, nws_high + forecast_bias, sigma)


# ------------------------------------------------------------------------------------------------- fetchers (thin)
async def fetch_nws_forecast(city_key: str) -> dict[str, Any] | None:
    """All NWS periods (with generatedAt/updateTime and our receive time). Period selection is per market."""
    cached = get_cached(f"nws_{city_key}")
    if cached:
        return cached
    cfg = CITIES[city_key]
    url = f"{NWS_BASE}/gridpoints/{cfg.nws_office}/{cfg.nws_grid_x},{cfg.nws_grid_y}/forecast"
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            resp = await client.get(url, headers={"User-Agent": "weather-edge-mcp"})
            if resp.status_code != 200:
                return None
            props = resp.json().get("properties", {})
            periods = props.get("periods", [])
            if not periods:
                return None
            result = {"periods": periods, "generated_at": props.get("generatedAt") or props.get("updateTime"),
                      "received_at": datetime.now(timezone.utc).isoformat(), "grid": f"{cfg.nws_office}/{cfg.nws_grid_x},{cfg.nws_grid_y}"}
            set_cached(f"nws_{city_key}", result)
            return result
        except Exception:
            return None


async def fetch_kalshi_markets(city_key: str) -> dict[str, Any]:
    """Open markets for the series with an explicit completeness flag: a page that reports a next cursor is
    TRUNCATED and must not be read as the whole universe."""
    cached = get_cached(f"kalshi_{city_key}")
    if cached:
        return cached
    cfg = CITIES[city_key]
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            resp = await client.get(f"{KALSHI_BASE}/markets", params={"series_ticker": cfg.kalshi_series, "status": "open", "limit": 200})
            if resp.status_code == 200:
                body = resp.json()
                result = {"markets": body.get("markets", []), "complete": not body.get("cursor"), "fetched_at": datetime.now(timezone.utc).isoformat()}
                set_cached(f"kalshi_{city_key}", result)
                return result
        except Exception:
            return {"markets": [], "complete": False, "error": "kalshi_unavailable"}
    return {"markets": [], "complete": False, "error": f"kalshi_http_{resp.status_code}"}


async def fetch_station_observation(city_key: str) -> dict[str, Any]:
    cached = get_cached(f"station_{city_key}")
    if cached:
        return cached
    cfg = CITIES[city_key]
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(AVIATION_WEATHER_BASE, params={"ids": cfg.metar_station, "format": "json"})
        resp.raise_for_status()
        payload = resp.json()
        if not payload:
            raise RuntimeError(f"No METAR observation for {cfg.metar_station}")
        obs = payload[0]
        result = {
            "city": city_key,
            "station": cfg.station,
            "icao": cfg.metar_station,
            "observed_at": obs.get("obsTime") or obs.get("observationTime") or "",
            "temp_c": obs.get("temp") if obs.get("temp") is not None else obs.get("tempC"),
            "wind_speed_kt": obs.get("wspd") or obs.get("windSpeed"),
            "raw": obs.get("rawOb") or obs.get("rawText") or "",
            "note": "METAR is a preliminary intraday reading; daily markets settle on the final NWS Daily Climate Report (local standard day).",
        }
        result["temp_f"] = round((float(result["temp_c"]) * 9 / 5 + 32), 1) if result["temp_c"] is not None else None
        set_cached(f"station_{city_key}", result)
        return result


# ------------------------------------------------------------------------------------------------- pure signal builder
def build_signals(cfg: CityConfig, forecast: dict[str, Any], markets: list[dict[str, Any]], *, now: datetime | None = None,
                  registry: dict[str, Any] | None = None) -> dict[str, Any]:
    """Pure: periods + markets -> signals and refusals. Every market goes through the contract resolver; any refusal
    is reported with its reason instead of being priced."""
    now = now or datetime.now(timezone.utc)
    registry = registry or _REGISTRY
    signals: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    periods = forecast.get("periods") or []
    for market in markets:
        ticker = str(market.get("ticker") or "")
        try:
            contract = WC.resolve_weather_contract(market, registry=registry, rules_text=WC.rules_text_of(market))
            match = WC.match_forecast_period(contract, periods, generated_at=forecast.get("generated_at"), received_at=forecast.get("received_at"),
                                             decision_time=now)
        except ContractError as exc:
            refused.append({"ticker": ticker, "reason": exc.reason, "detail": exc.detail})
            continue
        yes_bid = float(market.get("yes_bid_dollars", 0) or 0)
        yes_ask = float(market.get("yes_ask_dollars", 0) or 0)
        volume = float(market.get("volume_fp", market.get("volume", 0)) or 0)
        nws_high = float(match.value)
        prob = probability_from_bounds(contract.spec.bounds, nws_high + cfg.forecast_bias, cfg.sigma, rounding_rule=contract.rule.rounding_rule)
        mid_price = (yes_bid + yes_ask) / 2 if yes_ask > 0 else yes_bid
        if mid_price <= 0:
            refused.append({"ticker": ticker, "reason": "snapshot_depth_missing", "detail": "no bid/ask quote"})
            continue
        edge = prob - mid_price
        # EV of buying YES at the EXECUTABLE ask (not the midpoint): win (1 - ask) with prob, lose ask otherwise, minus fee
        fee = KALSHI_TAKER_FEE_RATE * yes_ask * (1 - yes_ask) if yes_ask > 0 else 0.0
        net_ev = prob * (1 - yes_ask) - (1 - prob) * yes_ask - fee if yes_ask > 0 else 0.0
        verdict = "STRONG" if net_ev > 0.05 else ("GOOD" if net_ev > 0.02 else ("MARGINAL" if net_ev > 0 else ""))
        b = contract.spec.bounds
        signals.append({
            "ticker": ticker,
            "bucket": str(market.get("yes_sub_title") or market.get("subtitle") or contract.spec.payoff_definition),
            "date": contract.day.isoformat(),
            "station": contract.rule.station_id,
            "settlement_source": contract.rule.settlement_source,
            "window_utc": [contract.window.start_utc.isoformat(), contract.window.end_utc.isoformat()],
            "bounds": {"lower": None if b.lower is None else str(b.lower), "lower_inclusive": b.lower_inclusive,
                       "upper": None if b.upper is None else str(b.upper), "upper_inclusive": b.upper_inclusive},
            "forecast_period": match.period.get("name"),
            "nws_high": nws_high,
            "nws_prob": round(prob * 100, 1),
            "market_price": round(mid_price * 100, 1),
            "edge": round(edge * 100, 1),
            "net_ev_cents": round(net_ev * 100, 1),
            "volume": int(volume),
            "yes_bid": yes_bid,
            "yes_ask": yes_ask,
            "verdict": verdict,
            "rules_verified": contract.rules_verified,
        })
    signals.sort(key=lambda s: s["net_ev_cents"], reverse=True)
    return {"city": cfg.key, "city_label": cfg.label, "station": cfg.station, "forecast": {"generated_at": forecast.get("generated_at"), "received_at": forecast.get("received_at"), "periods": len(periods)},
            "signals": signals, "refused": refused, "generated_at": now.isoformat()}


async def compute_signals(city_key: str) -> dict[str, Any]:
    cached = get_cached(f"signals_{city_key}")
    if cached:
        return cached
    cfg = CITIES[city_key]
    forecast = await fetch_nws_forecast(city_key)
    if not forecast:
        return {"city": city_key, "error": "NWS unavailable", "signals": [], "refused": []}
    page = await fetch_kalshi_markets(city_key)
    result = build_signals(cfg, forecast, page.get("markets", []))
    result["markets_complete"] = bool(page.get("complete"))
    if page.get("error"):
        result["error"] = page["error"]
    if not page.get("complete"):
        result["warning"] = "market list truncated or unavailable: signals cover only the returned page"
    set_cached(f"signals_{city_key}", result)
    return result


# ------------------------------------------------------------------------------------------------- formatting
def format_weather_signals(data: dict[str, Any]) -> str:
    if data.get("error"):
        return f"Error: {data['error']}"
    lines = [f"# Weather Edge — {data['city_label']}", f"Station: {data['station']}", ""]
    fc = data.get("forecast") or {}
    lines.append(f"Forecast vintage: generated {fc.get('generated_at')} received {fc.get('received_at')} ({fc.get('periods', 0)} periods)")
    if data.get("warning"):
        lines.append(f"Warning: {data['warning']}")
    lines.append("")
    for signal in data.get("signals", [])[:10]:
        if not signal.get("verdict"):
            continue
        lines.append(
            f"- [{signal['verdict']}] {signal['date']} {signal['bucket']} @ {signal['station']} | NWS {signal['nws_high']}°F ({signal['forecast_period']}) -> {signal['nws_prob']}% vs market {signal['market_price']}% | edge {signal['edge']:+.1f} pts | EV {signal['net_ev_cents']:+.1f}c"
        )
    if len(lines) <= 5:
        lines.append("No positive-EV signals found.")
    refused = data.get("refused") or []
    if refused:
        lines.append("")
        lines.append(f"Refused (not priced): {len(refused)} market(s)")
        for r in refused[:10]:
            lines.append(f"- {r['ticker']}: {r['reason']}")
    return "\n".join(lines)


def format_all_signals(items: list[tuple[str, dict[str, Any]]]) -> str:
    summaries: list[tuple[float, str, dict[str, Any]]] = []
    refused_total = 0
    for city_label, data in items:
        refused_total += len(data.get("refused") or [])
        for signal in data.get("signals", [])[:5]:
            if signal.get("verdict"):
                summaries.append((signal["net_ev_cents"], city_label, signal))
    summaries.sort(key=lambda row: row[0], reverse=True)
    lines = ["# Weather Edge — Full Scan", ""]
    for _, city_label, signal in summaries[:15]:
        lines.append(
            f"- {city_label}: [{signal['verdict']}] {signal['date']} {signal['bucket']} | market {signal['market_price']}% | edge {signal['edge']:+.1f} pts | EV {signal['net_ev_cents']:+.1f}c"
        )
    if len(lines) == 2:
        lines.append("No positive-EV signals found across supported cities.")
    if refused_total:
        lines.append(f"({refused_total} market(s) refused by the contract resolver and not priced)")
    return "\n".join(lines)


def format_forecast(city_key: str, forecast: dict[str, Any]) -> str:
    cfg = CITIES[city_key]
    lines = [f"# Forecast — {cfg.label}", "", f"Grid: {forecast.get('grid')} | generated {forecast.get('generated_at')} | received {forecast.get('received_at')}",
             f"Sigma: {cfg.sigma}°F | bias adjustment: {cfg.forecast_bias:+.1f}°F", ""]
    for p in (forecast.get("periods") or [])[:6]:
        lines.append(f"- {p.get('name')}: {p.get('startTime')} -> {p.get('endTime')} | {'day' if p.get('isDaytime') else 'night'} | {p.get('temperature')}°{p.get('temperatureUnit', 'F')} | {p.get('shortForecast', '')}")
    lines.append("")
    lines.append("Daily markets settle on the final NWS Daily Climate Report for the LOCAL STANDARD day of the market date; a period is matched per market.")
    return "\n".join(lines)


def format_station_observation(city_key: str, obs: dict[str, Any]) -> str:
    return (
        f"# Station Observation — {CITIES[city_key].label}\n\n"
        f"Station: {obs['station']} ({obs['icao']})\n"
        f"Observed at: {obs['observed_at']}\n"
        f"Temperature: {obs['temp_f']}°F\n"
        f"Wind: {obs['wind_speed_kt']} kt\n"
        f"Raw METAR: {obs['raw']}\n"
        f"Note: {obs.get('note', '')}"
    )


def format_city_list() -> str:
    lines = ["# Supported Cities", ""]
    for cfg in CITIES.values():
        rule = _REGISTRY.get(cfg.kalshi_series)
        station = rule.station_id if rule else "unregistered"
        lines.append(
            f"- {cfg.key}: {cfg.label} | series={cfg.kalshi_series} | settlement station={station} | day=local standard time | sigma={cfg.sigma} | bias={cfg.forecast_bias:+.1f}"
        )
    return "\n".join(lines)
