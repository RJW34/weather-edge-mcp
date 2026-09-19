# Weather Edge MCP Server

[![weather-edge-mcp MCP server](https://glama.ai/mcp/servers/RJW34/weather-edge-mcp/badges/card.svg)](https://glama.ai/mcp/servers/RJW34/weather-edge-mcp)

Weather Edge is an MCP server that turns public NWS forecasts and Kalshi market quotes into TYPED probability estimates for Kalshi weather markets. The shipped model is a fixed-Gaussian BASELINE: its sigma and bias per city are stated assumptions, not fitted or evaluated calibration, and every estimate says so in its `limitations` (with an interval, the model identity and hash, an expiry and provenance). Both sides of every market are valued at executable prices (buy YES at the ask, buy NO at the complement of the bid) with the venue taker fee; the output is a valuation of the quotes, never a claim of edge. See `docs/MODEL_CARD.md`.

## What it does

- reads the NWS daily high-temperature forecast per city and prices each market's bucket from ONE whole-event distribution over the integers the contract pays on (a ladder's buckets are coherent by construction)
- reads current Kalshi weather market prices
- emits a typed probability estimate per market (p, interval, model identity, expiry, limitations) and a two-sided executable-price valuation (YES at the ask / NO at 1 - bid, fee, depth, recommendation yes | no | no_trade with its reason); missing data is a typed `unavailable`, never a default
- exposes the results through MCP tools and an optional FastAPI surface

## Install

```bash
pip install weather-edge-mcp
```

## MCP usage

### Claude Desktop

```json
{
  "mcpServers": {
    "weather-edge": {
      "command": "python",
      "args": ["-m", "weather_edge_mcp"]
    }
  }
}
```

### Other MCP clients

Use either of these commands:

```bash
weather-edge-mcp
python -m weather_edge_mcp
```

### Transport options

```bash
weather-edge-mcp --transport stdio
weather-edge-mcp --transport sse --port 8050
weather-edge-mcp --transport streamable-http --port 8050
```

## Tools

| Tool | Description |
|------|-------------|
| `get_weather_signals(city, running_max_f=None)` | Typed baseline estimates and executable-price valuations for one city's Kalshi weather markets; an optional provisional running maximum conditions same-day estimates with a stated basis miss rate |
| `get_all_signals()` | Full scan across all supported cities |
| `get_forecast(city)` | Bias-adjusted forecast context for one supported city |
| `get_station_observation(city)` | Latest METAR observation from the settlement station |
| `list_cities()` | Supported cities, settlement stations and the baseline parameters (assumptions) |

Supported cities: `nyc`, `chicago`, `denver`, `miami`, `la`

## Optional web API

Weather Edge also ships an optional FastAPI app:

```bash
python -m uvicorn weather_edge_mcp.web_app:app --host 0.0.0.0 --port 8080
```

Routes:

- `/api/health`
- `/api/signals?city=nyc`
- `/api/all-signals`
- `/dashboard`
- `/subscribe`

The `x402` payment gate is **off** unless `X402_ENABLED=1` is set. If it is enabled and cannot start, the gated routes answer `503 payment_gate_unavailable`; they are never
served free by accident. MCP stdio mode stays clean and side-effect free.

### Private product surface (`/v1`)

For a hosted, access-controlled deployment the app can be created with an injected `ProductService` and `WebhookProcessor` (`weather_edge_mcp.product`):
API keys (stored only as salted digests), entitlements with a call quota and a validity window, per-user rate limiting, a request audit that never records a key,
per-user caches, and refusal of stale or undated data (a refused request is never charged). Routes: `GET /v1/signals?city=`, `GET /v1/usage`,
`POST /v1/webhooks/payment`. Without an injected service they answer `503 product_not_configured`.

The only payment provider in this repository is a **local test provider** (`FakePaymentProvider`): it exercises the contract (signed webhooks, replay
protection, refunds, revocations) and every entitlement it creates is labelled `simulated`. No real provider is integrated and no payment has been accepted.
See [docs/PRODUCT.md](docs/PRODUCT.md) for the error table, the status of data rights, and what is and is not validated.

## Docker

The repo includes a Dockerfile for Glama/container builds.

```bash
docker build -t weather-edge-mcp .
docker run --rm weather-edge-mcp --help
```

## Architecture

```text
src/weather_edge_mcp/
  core.py        # forecast and market fetches, typed estimates and executable-price valuations, formatting
  mcp_server.py  # MCP tools
  web_app.py     # optional FastAPI surface
  product/       # access control, entitlements, the payment contract (local test provider), the delivery service
  cli.py         # command-line entrypoint
```

## Data sources

- National Weather Service forecast API
- Aviation Weather METAR API
- Kalshi public market API

## Development

```bash
python -m unittest discover -s tests -v
python -m build
```

## License

MIT
