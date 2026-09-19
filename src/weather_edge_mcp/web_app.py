"""Optional FastAPI surface for Weather Edge."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .core import CACHE_TTL, CITIES, compute_signals
from .product.access import ProductError, utcnow

logger = logging.getLogger(__name__)
VERSION = "0.3.0"
WALLET_ADDRESS = os.environ.get("X402_WALLET", "0x1D61dB3cB15472D7aec995Da956A7cDF022a29e7")
PRICE_PER_CALL = os.environ.get("X402_PRICE", "$0.01")
NETWORK = os.environ.get("X402_NETWORK", "eip155:84532")
X402_ENABLED = os.environ.get("X402_ENABLED", "0") == "1"      # off unless explicitly enabled: no payment surface by default
PAID_ROUTES = ("/api/signals", "/api/all-signals")
_metrics = {"total_calls": 0, "paid_calls": 0, "free_calls": 0, "started_at": datetime.now(timezone.utc).isoformat()}


def track_call(*, paid: bool = False) -> None:
    _metrics["total_calls"] += 1
    _metrics["paid_calls" if paid else "free_calls"] += 1


def build_x402_middleware(enabled: bool | None = None) -> tuple[str, Any | None]:
    """("disabled" | "active" | "failed", middleware). A gate that was asked for and cannot start is FAILED: the paid routes close (503); they never become free."""
    if not (X402_ENABLED if enabled is None else enabled):
        return "disabled", None
    try:
        from x402 import x402ResourceServer
        from x402.http import HTTPFacilitatorClient
        from x402.http.middleware.fastapi import payment_middleware
        from x402.mechanisms.evm.exact import ExactEvmServerScheme

        routes = {
            "GET /api/signals": {
                "accepts": {"scheme": "exact", "payTo": WALLET_ADDRESS, "price": PRICE_PER_CALL, "network": NETWORK}
            },
            "GET /api/all-signals": {
                "accepts": {"scheme": "exact", "payTo": WALLET_ADDRESS, "price": PRICE_PER_CALL, "network": NETWORK}
            },
        }
        facilitator = HTTPFacilitatorClient()
        server = x402ResourceServer(facilitator)
        server.register(NETWORK, ExactEvmServerScheme())
        logger.info("x402 enabled for Weather Edge web API")
        return "active", payment_middleware(routes, server)
    except Exception as exc:
        logger.warning("x402 init failed; the paid routes are CLOSED (never free): %s", type(exc).__name__)
        return "failed", None


def create_app(*, product: Any | None = None, webhooks: Any | None = None, x402: bool | None = None) -> FastAPI:
    """``product`` (a ProductService) and ``webhooks`` (a WebhookProcessor) are injected by the operator; without them the /v1 routes answer 503
    ``product_not_configured``. Nothing here reads a key file, a payment secret or a wallet on its own."""
    app = FastAPI(
        title="Weather Edge API",
        version=VERSION,
        description="Typed baseline probability estimates and executable-price valuations for Kalshi weather markets (not a claim of edge).",
    )
    x402_state, middleware_fn = build_x402_middleware(x402)
    x402_active = x402_state == "active"

    if middleware_fn:
        @app.middleware("http")
        async def x402_gate(request: Request, call_next):
            return await middleware_fn(request, call_next)
    elif x402_state == "failed":
        @app.middleware("http")
        async def x402_closed(request: Request, call_next):
            if request.url.path in PAID_ROUTES:
                return JSONResponse({"error": {"code": "payment_gate_unavailable", "message": "the payment gate could not start; the paid routes are closed, not free"}}, status_code=503)
            return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    async def home():
        return HTMLResponse(
            "<h1>Weather Edge</h1>"
            "<p>Typed baseline probability estimates for Kalshi weather markets: sigma/bias are stated assumptions, not fitted calibration.</p>"
            "<p><a href='/api/health'>Health</a> | <a href='/dashboard'>Dashboard</a> | <a href='/docs'>API Docs</a></p>"
        )

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "version": VERSION,
            "x402_enabled": x402_active,
            "x402_state": x402_state,
            "product_configured": product is not None,
            "price": PRICE_PER_CALL if x402_active else ("closed" if x402_state == "failed" else "free"),
            "network": NETWORK if x402_active else None,
            "wallet": WALLET_ADDRESS[:12] + "..." if x402_active else None,
            "cities": list(CITIES.keys()),
            "cache_ttl": CACHE_TTL,
            "metrics": _metrics,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @app.get("/subscribe")
    async def subscribe():
        return {
            "protocol": "x402",
            "price": PRICE_PER_CALL,
            "network": NETWORK,
            "wallet": WALLET_ADDRESS,
            "endpoints": {
                "/api/signals?city=nyc": "Signals for one city ($0.01)",
                "/api/all-signals": "All cities ($0.01)",
            },
            "free": ["/", "/api/health", "/subscribe", "/dashboard", "/docs"],
        }

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard():
        summary = []
        for city_key, cfg in CITIES.items():
            try:
                data = await compute_signals(city_key)
                if data.get("status") == "unavailable":
                    summary.append(f"<li><b>{cfg.label}</b>: unavailable ({data.get('reason')})</li>")
                    continue
                actionable = len([signal for signal in data.get("signals", []) if signal.get("recommendation") != "no_trade"])
                summary.append(f"<li><b>{cfg.label}</b>: {actionable} with a positive executable-price valuation / {len(data.get('signals', []))} priced (baseline model)</li>")
            except Exception:
                summary.append(f"<li><b>{cfg.label}</b>: error</li>")
        return HTMLResponse(
            "<h1>Weather Edge Dashboard</h1>"
            "<p>Signal summary (full details via API):</p>"
            f"<ul>{''.join(summary)}</ul>"
            "<p><a href='/subscribe'>Payment Info</a> | <a href='/docs'>API Docs</a></p>"
        )

    @app.get("/api/signals")
    async def api_signals(city: str = "nyc"):
        track_call(paid=x402_active)
        key = city.lower().strip()
        if key not in CITIES:
            return JSONResponse({"error": f"Unknown city: {city}", "available": list(CITIES.keys())}, status_code=400)
        return JSONResponse(await compute_signals(key))

    @app.get("/api/all-signals")
    async def api_all_signals():
        track_call(paid=x402_active)
        results = {}
        for city_key in CITIES:
            results[city_key] = await compute_signals(city_key)
        return JSONResponse(results)

    # ---- the private product surface (/v1): API key, entitlement, per-user rate limit, audit, stale-data refusal; structured errors only
    def _err(exc: ProductError) -> JSONResponse:
        headers = {"Retry-After": str(int(exc.extra["retry_after_s"]) + 1)} if exc.code == "rate_limited" else None
        return JSONResponse(exc.to_dict(), status_code=exc.status, headers=headers)

    _unconfigured = ProductError("product_not_configured", 503, "the product surface is not configured on this server")

    @app.get("/v1/signals")
    async def v1_signals(city: str = "nyc", x_api_key: str | None = Header(default=None)):
        if product is None:
            return _err(_unconfigured)
        try:
            return JSONResponse(await product.deliver(x_api_key, "signals", {"city": city}, now=utcnow()))
        except ProductError as exc:
            return _err(exc)

    @app.get("/v1/usage")
    async def v1_usage(x_api_key: str | None = Header(default=None)):
        if product is None:
            return _err(_unconfigured)
        try:
            return JSONResponse(product.usage(x_api_key))
        except ProductError as exc:
            return _err(exc)

    @app.post("/v1/webhooks/payment")
    async def v1_payment_webhook(request: Request):
        if webhooks is None:
            return _err(_unconfigured)
        try:
            return JSONResponse(webhooks.handle(await request.body(), dict(request.headers), now=utcnow()))
        except ProductError as exc:
            return _err(exc)

    return app


app = create_app()
