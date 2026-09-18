"""MCP transport surface for Weather Edge."""
from __future__ import annotations

import asyncio

from mcp.server.fastmcp import FastMCP

from .core import (
    CITIES,
    compute_signals,
    fetch_nws_forecast,
    fetch_station_observation,
    format_all_signals,
    format_city_list,
    format_forecast,
    format_station_observation,
    format_weather_signals,
    get_city,
)

mcp = FastMCP(
    name="weather-edge",
    instructions=(
        "Weather Edge MCP Server: typed, evaluated-baseline probabilities for Kalshi weather markets (a fixed-Gaussian baseline whose "
        "sigma/bias are stated assumptions, not fitted calibration; every estimate carries its interval, model identity, expiry and limitations; "
        "both sides are valued at executable prices). Use list_cities for supported markets, get_weather_signals for one city, "
        "get_all_signals for a full scan, get_forecast for raw forecast context, and "
        "get_station_observation for live settlement-station readings."
    ),
)


def _run(coro):
    return asyncio.run(coro)


@mcp.tool()
def get_weather_signals(city: str, running_max_f: float | None = None) -> str:
    """Typed probability estimates and two-sided executable-price valuations for one city's Kalshi weather markets.

    The model is the fixed-Gaussian BASELINE (sigma/bias are assumptions, not fitted calibration); every estimate carries an
    interval, the model identity, an expiry and its limitations; a missing forecast or quote is reported as unavailable / refused,
    never priced by default. This is a valuation of the quotes, not a claim of edge.

    Args:
        city: One of nyc, chicago, denver, miami, la.
        running_max_f: Optional provisional station running maximum (F) observed so far TODAY; same-day daily-high estimates are
            conditioned on it with a stated basis miss rate (the provisional value is evidence, never the official report).
    """
    cfg = get_city(city)
    return format_weather_signals(_run(compute_signals(cfg.key, running_max_f=running_max_f)))


@mcp.tool()
def get_all_signals() -> str:
    """Scan every supported city and rank markets by their best executable-price valuation (baseline model; not a claim of edge)."""
    items = []
    for key, cfg in CITIES.items():
        items.append((cfg.label, _run(compute_signals(key))))
    return format_all_signals(items)


@mcp.tool()
def get_forecast(city: str) -> str:
    """Get the raw NWS forecast context for one supported city (with the baseline assumptions stated).

    Args:
        city: One of nyc, chicago, denver, miami, la.
    """
    cfg = get_city(city)
    forecast = _run(fetch_nws_forecast(cfg.key))
    if not forecast:
        return "Forecast unavailable"
    return format_forecast(cfg.key, forecast)


@mcp.tool()
def get_station_observation(city: str) -> str:
    """Get the latest METAR observation from the settlement station for one city.

    Args:
        city: One of nyc, chicago, denver, miami, la.
    """
    cfg = get_city(city)
    return format_station_observation(cfg.key, _run(fetch_station_observation(cfg.key)))


@mcp.tool()
def list_cities() -> str:
    """List supported cities, settlement stations, and the baseline model parameters (assumptions)."""
    return format_city_list()
