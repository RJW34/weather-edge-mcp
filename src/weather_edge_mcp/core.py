"""Core weather signal logic shared by MCP and web transports.

WP-11 (2026-09-18): every market is evaluated through the vendored contract resolver (``_contracts/weather.py``,
copied verbatim from piggybank-kalshi and checked by a manifest) so the public signals and the private trading
code share ONE definition of station, product, official day (local standard time) and threshold inclusivity.

WP-12 (2026-09-18): every probability is a typed ``ProbabilityEstimate`` from the vendored ``_contracts/weather_probability``
module (the same code the private shadow lane runs): ONE whole-event distribution over the integer degrees the contract
pays on (so a ladder's buckets are coherent), read at each market's bounds, with an interval, the training sample size,
the model identity, an expiry (the contract window's end), provenance and LIMITATIONS. The model this public tool ships
is the fixed-Gaussian BASELINE (``CityConfig.sigma`` / ``forecast_bias`` are ASSUMPTIONS, not fitted or evaluated
calibration; ``n_train`` is None and the estimate says so). Both sides of every market are valued at EXECUTABLE prices
(buy YES at the ask, buy NO at the complement of the bid) with the venue taker fee and displayed depth; the midpoint is
reported for display only and never as edge. The "STRONG/GOOD" alpha verdicts are gone: the output is a valuation of the
quotes (yes | no | no_trade with its reason), not a claim of edge in the world. Missing data is a typed ``unavailable``
(a market without a matching vintage, a city without a forecast, a market without a quote), never a silent default.

The network fetchers are thin; ``build_signals`` is pure and unit-tested on fixtures shared with piggybank-kalshi.
"""
from __future__ import annotations

import hashlib
import math
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from ._contracts import weather as WC
from ._contracts import weather_probability as WP
from ._contracts.errors import ContractError
from ._contracts.hashes import sha256_json

NWS_BASE = "https://api.weather.gov"
KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
AVIATION_WEATHER_BASE = "https://aviationweather.gov/api/data/metar"
CACHE_TTL = 300
# Kalshi taker fee on a binary: round_up_to_cent(0.07 * p * (1 - p)) per contract (REPORTED rate; the fee registry in piggybank-kalshi
# is the owner of this number, see WP-05). Used for the valuation display, never for a settlement claim.
KALSHI_TAKER_FEE_RATE = WP.KALSHI_GENERAL_TAKER_FEE_RATE
MODEL_ID = "fixed_gaussian"
MODEL_VERSION = "1"
RUNNING_MAX_ALLOWANCE_F = Decimal("0.5")     # provisional METAR/ASOS rounding allowance (assumption; WP-13 records it the same way)
BASIS_MISS_RATE = 0.05                       # probability the official report disagrees with the provisional running maximum (assumption until measured)
MIN_EDGE = Decimal("0.02")                   # a recommendation needs at least this ev per contract after the fee at the executable price (the private lane's default; round-1 review D9)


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
    sigma: float            # BASELINE ASSUMPTION: the fixed forecast-error sigma (F); not fitted, not evaluated on data
    forecast_bias: float    # BASELINE ASSUMPTION: the fixed forecast bias (F)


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


def model_sha256() -> str:
    """The public model's identity: the vendored probability module's text (line endings normalised) plus every city's baseline
    parameters. A change to either is a new model."""
    text = (Path(WP.__file__).read_bytes().replace(b"\r\n", b"\n")).decode("utf-8")
    return sha256_json({"module_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "model_id": MODEL_ID, "version": MODEL_VERSION,
                        "cities": {k: {"sigma": c.sigma, "bias": c.forecast_bias} for k, c in sorted(CITIES.items())}})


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
    """P(official value satisfies ``bounds``) under the Gaussian baseline, read from the shared whole-event distribution over the
    integers the contract pays on (continuity correction at the half-degrees; ``> 63`` == ``>= 64``)."""
    return WP.gaussian_distribution(mean, sigma, model_id=MODEL_ID, rounding_rule=rounding_rule).prob(bounds)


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
def _dec(v: Any) -> Decimal | None:
    if v in (None, "", 0, "0", 0.0):
        return None
    try:
        d = Decimal(str(v))
    except Exception:  # noqa: BLE001
        return None
    return d if Decimal("0") < d < Decimal("1") else None


def unavailable_response(city_key: str, reason: str, *, detail: str = "", now: datetime | None = None) -> dict[str, Any]:
    """The typed no-answer for a whole city: no forecast (or no markets) means no probabilities, never defaults."""
    now = now or datetime.now(timezone.utc)
    cfg = CITIES[city_key]
    est = WP.unavailable(cfg.kalshi_series, reason, model_id=MODEL_ID, model_version=MODEL_VERSION, model_sha256=model_sha256(), generated_at=now, detail=detail)
    return {"city": city_key, "city_label": cfg.label, "status": "unavailable", "reason": reason, "detail": detail, "probability": est.to_dict(), "signals": [], "refused": [],
            "generated_at": now.isoformat()}


def build_signals(cfg: CityConfig, forecast: dict[str, Any], markets: list[dict[str, Any]], *, now: datetime | None = None,
                  registry: dict[str, Any] | None = None, running_max_f: float | Decimal | None = None) -> dict[str, Any]:
    """Pure: periods + markets -> typed estimates, two-sided valuations and refusals. Every market goes through the contract resolver;
    any refusal is reported with its reason instead of being priced. ``running_max_f`` (a provisional station running maximum available
    NOW, e.g. from ``get_station_observation``) conditions same-day DAILY HIGH estimates with the recorded basis miss rate; it is evidence,
    never the final official truth, and the estimate's limitations say so."""
    now = now or datetime.now(timezone.utc)
    registry = registry or _REGISTRY
    msha = model_sha256()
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
        yes_bid, yes_ask = _dec(market.get("yes_bid_dollars")), _dec(market.get("yes_ask_dollars"))
        yes_bid_size = _dec_size(market.get("yes_bid_size_fp", market.get("yes_bid_size")))
        yes_ask_size = _dec_size(market.get("yes_ask_size_fp", market.get("yes_ask_size")))
        volume = float(market.get("volume_fp", market.get("volume", 0)) or 0)
        nws_high = float(match.value)
        dist = WP.gaussian_distribution(nws_high + cfg.forecast_bias, cfg.sigma, model_id=MODEL_ID, rounding_rule=contract.rule.rounding_rule)
        limitations = ["the settlement station and day come from the vendored registry; the rules text was " + ("verified" if contract.rules_verified else "NOT verified")]
        if running_max_f is not None and contract.rule.product is WC.WeatherProduct.DAILY_HIGH and contract.window.start_utc <= now < contract.window.end_utc:
            dist = WP.condition_on_running_maximum(dist, Decimal(str(running_max_f)), allowance=RUNNING_MAX_ALLOWANCE_F, basis_miss_rate=BASIS_MISS_RATE)
        est = WP.estimate_from_distribution(dist, contract.spec.bounds, market_id=ticker, model_version=MODEL_VERSION, model_sha256=msha, n_train=None,
                                            features={"forecast_f": nws_high, "forecast_period": match.period.get("name"), "vintage_generated_at": forecast.get("generated_at"),
                                                      "vintage_received_at": forecast.get("received_at"), "sigma": cfg.sigma, "bias": cfg.forecast_bias},
                                            generated_at=now, expires_at=contract.window.end_utc,
                                            provenance={"forecast_source": "NWS gridpoint forecast (api.weather.gov)", "contract": contract.to_dict(), "city": cfg.key},
                                            limitations=limitations)
        valuation = WP.two_sided_value(est.p_yes or 0.0, yes_bid=yes_bid, yes_ask=yes_ask, yes_bid_size=yes_bid_size, yes_ask_size=yes_ask_size, fee_rate=KALSHI_TAKER_FEE_RATE, min_edge=MIN_EDGE)
        if valuation["reason"] == "no_quote":
            refused.append({"ticker": ticker, "reason": "snapshot_depth_missing", "detail": "no executable bid or ask quote", "probability": est.to_dict()})
            continue
        if valuation["reason"] == "crossed_book":
            refused.append({"ticker": ticker, "reason": "quote_data_failure", "detail": "the bid is at or above the ask: not an executable two-sided quote", "probability": est.to_dict()})
            continue
        mid_price = None if yes_bid is None or yes_ask is None else float((yes_bid + yes_ask) / 2)
        best = valuation["buy_yes" if valuation["recommendation"] == "yes" else "buy_no"] if valuation["recommendation"] != "no_trade" else None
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
            "probability": est.to_dict(),                                  # the typed estimate (p, interval, n_train None, model identity, expiry, limitations)
            "nws_prob": round((est.p_yes or 0.0) * 100, 1),                # percent, display
            "market_price": None if mid_price is None else round(mid_price * 100, 1),   # the MIDPOINT in percent, DISPLAY ONLY (never edge)
            "yes_bid": None if yes_bid is None else float(yes_bid),
            "yes_ask": None if yes_ask is None else float(yes_ask),
            "volume": int(volume),
            "valuation": valuation,                                        # buy YES at the ask / buy NO at 1 - bid, fee, depth, recommendation + reason
            "recommendation": valuation["recommendation"],
            "best_ev_cents": None if best is None else round(float(Decimal(best["ev"])) * 100, 1),
            "rules_verified": contract.rules_verified,
        })
    signals.sort(key=lambda s: (s["best_ev_cents"] is None, -(s["best_ev_cents"] or 0.0)))
    return {"city": cfg.key, "city_label": cfg.label, "station": cfg.station, "status": "ok", "model": {"model_id": MODEL_ID, "version": MODEL_VERSION, "model_sha256": msha,
            "kind": "fixed-Gaussian BASELINE (sigma/bias are assumptions, not fitted or evaluated calibration)", "running_max_f": None if running_max_f is None else float(running_max_f),
            "min_edge": format(MIN_EDGE, "f")},
            "forecast": {"generated_at": forecast.get("generated_at"), "received_at": forecast.get("received_at"), "periods": len(periods)},
            "signals": signals, "refused": refused, "generated_at": now.isoformat()}


def _dec_size(v: Any) -> Decimal | None:
    if v in (None, ""):
        return None
    try:
        d = Decimal(str(v))
    except Exception:  # noqa: BLE001
        return None
    return d if d >= 0 else None


async def compute_signals(city_key: str, *, running_max_f: float | None = None) -> dict[str, Any]:
    cache_key = f"signals_{city_key}_{running_max_f}"
    cached = get_cached(cache_key)
    if cached:
        return cached
    cfg = CITIES[city_key]
    forecast = await fetch_nws_forecast(city_key)
    if not forecast:
        return unavailable_response(city_key, "nws_unavailable", detail="no NWS gridpoint forecast could be fetched: no probability is emitted")
    page = await fetch_kalshi_markets(city_key)
    if page.get("error") and not page.get("markets"):
        return unavailable_response(city_key, str(page["error"]), detail="the market list could not be fetched: nothing is priced")
    result = build_signals(cfg, forecast, page.get("markets", []), running_max_f=running_max_f)
    result["markets_complete"] = bool(page.get("complete"))
    if not page.get("complete"):
        result["warning"] = "market list truncated or unavailable: signals cover only the returned page"
    set_cached(cache_key, result)
    return result


# ------------------------------------------------------------------------------------------------- formatting
def format_weather_signals(data: dict[str, Any]) -> str:
    if data.get("status") == "unavailable":
        return f"# Weather Edge — {data.get('city_label', data.get('city'))}\n\nUNAVAILABLE: {data['reason']} — {data.get('detail', '')}\nNo probability is emitted when the input is missing."
    if data.get("error"):
        return f"Error: {data['error']}"
    lines = [f"# Weather Edge — {data['city_label']}", f"Station: {data['station']}", ""]
    fc = data.get("forecast") or {}
    lines.append(f"Forecast vintage: generated {fc.get('generated_at')} received {fc.get('received_at')} ({fc.get('periods', 0)} periods)")
    mdl = data.get("model") or {}
    lines.append(f"Model: {mdl.get('model_id')} v{mdl.get('version')} — {mdl.get('kind')}; interval = [0, 1] (no training sample)")
    if data.get("warning"):
        lines.append(f"Warning: {data['warning']}")
    lines.append("")
    for signal in data.get("signals", [])[:10]:
        v = signal["valuation"]
        rec = signal["recommendation"]
        tag = f"buy {rec.upper()}" if rec != "no_trade" else f"no trade ({v['reason']})"
        yes_leg = v.get("buy_yes") or {}
        no_leg = v.get("buy_no") or {}
        lines.append(
            f"- [{tag}] {signal['date']} {signal['bucket']} @ {signal['station']} | NWS {signal['nws_high']}°F ({signal['forecast_period']}) -> p(YES) {signal['nws_prob']}% "
            f"| YES at ask {yes_leg.get('price', '-')} ev {yes_leg.get('ev', '-')} | NO at {no_leg.get('price', '-')} ev {no_leg.get('ev', '-')} | mid {signal['market_price']}% (display only)"
        )
    if not data.get("signals"):
        lines.append("No market could be priced.")
    refused = data.get("refused") or []
    if refused:
        lines.append("")
        lines.append(f"Refused (not priced): {len(refused)} market(s)")
        for r in refused[:10]:
            lines.append(f"- {r['ticker']}: {r['reason']}")
    lines.append("")
    lines.append("Limitations: the sigma/bias are baseline assumptions (not fitted calibration); executable-price valuation of the quotes, not a claim of edge; no live data is verified here.")
    return "\n".join(lines)


def format_all_signals(items: list[tuple[str, dict[str, Any]]]) -> str:
    summaries: list[tuple[float, str, dict[str, Any]]] = []
    refused_total = 0
    unavailable = []
    for city_label, data in items:
        if data.get("status") == "unavailable":
            unavailable.append(f"{city_label}: {data.get('reason')}")
            continue
        refused_total += len(data.get("refused") or [])
        for signal in data.get("signals", [])[:5]:
            if signal.get("recommendation") != "no_trade" and signal.get("best_ev_cents") is not None:
                summaries.append((signal["best_ev_cents"], city_label, signal))
    summaries.sort(key=lambda row: row[0], reverse=True)
    lines = ["# Weather Edge — Full Scan", ""]
    for _, city_label, signal in summaries[:15]:
        lines.append(f"- {city_label}: [buy {signal['recommendation'].upper()}] {signal['date']} {signal['bucket']} | p(YES) {signal['nws_prob']}% | best executable ev {signal['best_ev_cents']:+.1f}c (interval [0, 1]: baseline assumption)")
    if len(lines) == 2:
        lines.append("No market with a positive executable-price valuation across supported cities.")
    if refused_total:
        lines.append(f"({refused_total} market(s) refused by the contract resolver or without a quote, not priced)")
    for u in unavailable:
        lines.append(f"UNAVAILABLE {u}")
    return "\n".join(lines)


def format_forecast(city_key: str, forecast: dict[str, Any]) -> str:
    cfg = CITIES[city_key]
    lines = [f"# Forecast — {cfg.label}", "", f"Grid: {forecast.get('grid')} | generated {forecast.get('generated_at')} | received {forecast.get('received_at')}",
             f"Baseline assumptions: sigma {cfg.sigma}°F | bias adjustment {cfg.forecast_bias:+.1f}°F (not fitted calibration)", ""]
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
    lines = ["# Supported Cities", "", f"Model: {MODEL_ID} v{MODEL_VERSION} (fixed-Gaussian baseline; sigma/bias are assumptions, not fitted calibration)"]
    for cfg in CITIES.values():
        rule = _REGISTRY.get(cfg.kalshi_series)
        station = rule.station_id if rule else "unregistered"
        lines.append(
            f"- {cfg.key}: {cfg.label} | series={cfg.kalshi_series} | settlement station={station} | day=local standard time | baseline sigma={cfg.sigma} | baseline bias={cfg.forecast_bias:+.1f}"
        )
    return "\n".join(lines)
