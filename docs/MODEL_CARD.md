# Model card: Weather Edge probability estimates (WP-12)

Status: BASELINE. Nothing in this card is a claim that the model is calibrated, has edge, or has been evaluated on real
outcomes. The code that produces every number is vendored verbatim from piggybank-kalshi
(`src/weather_edge_mcp/_contracts/weather_probability.py`, manifest `VENDORED.json`) and the same fixture
(`tests/fixtures/weather_probability_cases.json`) is run by both repositories, so the public tool and the private
shadow lane cannot silently diverge.

## What the tool emits

For every Kalshi daily-high market the contract resolver accepts (station, product, local standard day and threshold
inclusivity from the vendored registry and the rules text), a typed `ProbabilityEstimate`:

| Field | Meaning |
|---|---|
| `schema_version` | `weather-probability-1` |
| `status` | `ok`, or `unavailable` with a `reason` (no forecast vintage, no forecast at all) and no number |
| `p_yes` | P(the official value satisfies the market's bounds), read from ONE whole-event distribution over the integer degrees the contract pays on; a ladder's buckets therefore sum to one |
| `interval`, `interval_basis` | the calibration-sample interval; for this baseline `[0, 1]` because there is no training sample (`n_train` is `None`) |
| `model_id`, `model_version`, `model_sha256` | `fixed_gaussian` v1; the hash covers the vendored module text and every city's sigma/bias |
| `distribution_sha256` | identity of the distribution the number was read from (identical across surfaces for identical inputs) |
| `features` | the forecast value and vintage times, sigma, bias |
| `expires_at` | the contract window's end: the outcome is then known and the estimate is stale |
| `provenance` | the forecast source and the resolved contract |
| `limitations` | always includes the fixed-sigma assumption; the same-day conditioning note when a running maximum was supplied; the rules-text verification state |

and a two-sided valuation of the QUOTES: buy YES at the executable ask and buy NO at the complement of the YES bid, the
venue taker fee (round-up-to-cent 0.07 x p x (1 - p), the WP-05 decision-side formula) computed at the DECISION-TIME executable
price, the fill-or-kill limit: rounding up to the cent is a deliberate over-estimate of what the venue charges (to 1/100 cent), and
because 0.07 p (1 - p) peaks at p = 0.5 the fee is NOT an upper bound for a better fill; the ev at the limit is the lower bound (at the
whole-cent grid Kalshi quotes, price + fee never falls as the price rises; one step, 0.82 to 0.83 for one contract, is flat), displayed
depth against one contract, a
minimum ev of 0.02 per contract after the fee (`min_edge`, the private lane's default) and a `recommendation` of `yes`, `no` or
`no_trade` with its reason (a bid at or above the ask is `crossed_book`, refused as a quote data failure). The midpoint is reported
for display only and is never used as edge. The former `STRONG` / `GOOD` / `MARGINAL` verdicts are gone.

## The model

`fixed_gaussian`: official value ~ Normal(forecast + bias, sigma), discretised onto the integer grid with the half-degree
continuity correction (so `> 63` and `>= 64` price identically), tails folded into the end integers. Per city:

| city | series | sigma (F) | bias (F) |
|---|---|---|---|
| nyc | KXHIGHNY | 3.0 | -1.0 |
| chicago | KXHIGHCHI | 3.0 | -0.5 |
| denver | KXHIGHDEN | 4.0 | 0.0 |
| miami | KXHIGHMIA | 3.5 | -3.0 |
| la | KXHIGHLAX | 3.5 | 0.0 |

These numbers are ASSUMPTIONS carried over from the earlier version of this tool. They were not fitted on any dataset
held by this repository and no calibration, Brier score or log loss is reported for them here. piggybank-kalshi's
`copytrade/research/weather_model.py` holds the fitted alternative (a per-station error model with shrinkage, trained
on chronological training rows only and compared with this baseline on hold-out folds); when a fitted model is adopted
here it will arrive through the same vendoring path with its `n_train` and interval.

## Same-day update

With `running_max_f` (a provisional station running maximum observed so far today), same-day daily-high estimates are
conditioned: the mass below `running_max - 0.5 F` is scaled by a basis miss rate of 0.05 (the probability that the
official report disagrees with the provisional reading), never removed. The provisional value is evidence, not the
final official truth; the estimate's `limitations` say so. Both constants are assumptions until measured.

## Data and evaluation

Inputs at run time: the NWS gridpoint forecast (api.weather.gov), the Kalshi market list and quotes, optionally a METAR
reading. Nothing is stored. No forecast/outcome dataset exists in this repository, so no evaluation of this baseline on
real outcomes is claimed. The unit tests run on synthetic fixtures shared with piggybank-kalshi.

## Limitations

- A fixed sigma is not calibration. Reliability, Brier and log loss are unmeasured for this baseline.
- The forecast is a single NWS point value per period; no ensemble, no revision history, no station bias beyond the fixed number.
- Kalshi market lists may be truncated (the response says so); quotes are a point-in-time page, not a book.
- The valuation ignores capital hold, slippage beyond the displayed size and any account restriction; it is not trading advice.
- Contested settlement stations (e.g. Los Angeles) are refused without rules text; refusals are reported, not priced.
