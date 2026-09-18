"""WP-12-A4: the public MCP emits the SAME typed probability object, from the same vendored code, as the private shadow lane.

The probability module is vendored from piggybank-kalshi (src/weather_edge_mcp/_contracts/weather_probability.py, manifest
VENDORED.json) and the shared fixture (tests/fixtures/weather_probability_cases.json) is the file both suites run verbatim.
Every case is synthetic; nothing here is a claim about a market or a forecast.
"""
from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from weather_edge_mcp import core  # noqa: E402
from weather_edge_mcp._contracts import weather_probability as WP  # noqa: E402
from weather_edge_mcp._contracts.contract_spec import Bounds  # noqa: E402
from weather_edge_mcp._contracts.errors import ContractError  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "weather_probability_cases.json"
NY_RULES = "The high temperature recorded at Central Park (CLINYC) per the NWS Daily Climate Report."


def periods():
    return [
        {"name": "Today", "startTime": "2026-09-18T06:00:00-04:00", "endTime": "2026-09-18T18:00:00-04:00", "isDaytime": True, "temperature": 74},
        {"name": "Tonight", "startTime": "2026-09-18T18:00:00-04:00", "endTime": "2026-09-19T06:00:00-04:00", "isDaytime": False, "temperature": 61},
        {"name": "Saturday", "startTime": "2026-09-19T06:00:00-04:00", "endTime": "2026-09-19T18:00:00-04:00", "isDaytime": True, "temperature": 79},
    ]


def market(**over):
    base = {"ticker": "KXHIGHNY-26SEP18-B72.5", "event_ticker": "KXHIGHNY-26SEP18", "yes_sub_title": "72° to 73°", "strike_type": "between",
            "floor_strike": 72, "cap_strike": 73, "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.44", "yes_bid_size_fp": "25.00", "yes_ask_size_fp": "12.00", "volume_fp": "120", "rules_primary": NY_RULES}
    base.update(over)
    return base


def ladder(day: str, lo: int, hi: int) -> list[dict]:
    out = [market(ticker=f"KXHIGHNY-{day}-T{lo}L", event_ticker=f"KXHIGHNY-{day}", strike_type="less", floor_strike=None, cap_strike=lo + 1, yes_sub_title=f"{lo}° or below")]
    for k in range(lo + 1, hi, 2):
        out.append(market(ticker=f"KXHIGHNY-{day}-B{k}.5", event_ticker=f"KXHIGHNY-{day}", strike_type="between", floor_strike=k, cap_strike=k + 1, yes_sub_title=f"{k}° to {k + 1}°"))
    out.append(market(ticker=f"KXHIGHNY-{day}-T{hi}", event_ticker=f"KXHIGHNY-{day}", strike_type="greater", floor_strike=hi, cap_strike=None, yes_sub_title=f"{hi + 1}° or above"))
    return out


class SharedProbabilityFixtureTests(unittest.TestCase):
    def test_shared_fixture_cases_pass_on_the_vendored_probability_module(self):
        doc = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(doc["schema_version"], WP.SCHEMA_VERSION)
        self.assertGreaterEqual(len(doc["cases"]), 3)
        for case in doc["cases"]:
            dist = WP.gaussian_distribution(case["mean"], case["sigma"])
            if case.get("running_max") is not None:
                dist = WP.condition_on_running_maximum(dist, D(case["running_max"]), allowance=D(case["allowance"]), basis_miss_rate=case["basis_miss_rate"])
            b = case["bounds"]
            bounds = Bounds(lower=None if b["lower"] is None else D(b["lower"]), lower_inclusive=b["lower_inclusive"], upper=None if b["upper"] is None else D(b["upper"]), upper_inclusive=b["upper_inclusive"])
            self.assertEqual(round(dist.prob(bounds), 6), case["expect"]["p_yes"], case["id"])
            self.assertEqual(dist.sha256, case["expect"]["distribution_sha256"], case["id"])
            v = WP.two_sided_value(dist.prob(bounds), yes_bid=None if case["yes_bid"] is None else D(case["yes_bid"]), yes_ask=None if case["yes_ask"] is None else D(case["yes_ask"]),
                                   yes_bid_size=None if case["yes_bid_size"] is None else D(case["yes_bid_size"]), yes_ask_size=None if case["yes_ask_size"] is None else D(case["yes_ask_size"]))
            self.assertEqual((v["recommendation"], v["reason"]), (case["expect"]["recommendation"], case["expect"]["reason"]), case["id"])
            if v["buy_yes"]:
                self.assertEqual(v["buy_yes"]["ev"], case["expect"]["buy_yes_ev"], case["id"])

    def test_vendored_probability_module_is_in_the_manifest(self):
        manifest = json.loads((SRC / "weather_edge_mcp" / "_contracts" / "VENDORED.json").read_text(encoding="utf-8"))
        self.assertIn("copytrade/contracts/weather_probability.py", manifest["sources"])
        self.assertIn("tests/fixtures/weather/probability_cases.json", manifest["sources"])


class TypedEstimateTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.CITIES["nyc"]
        self.forecast = {"periods": periods(), "generated_at": "2026-09-18T08:00:00Z", "received_at": "2026-09-18T08:05:00Z"}
        self.now = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)

    def test_every_signal_carries_the_typed_estimate_with_interval_expiry_provenance_and_limitations(self):
        out = core.build_signals(self.cfg, self.forecast, [market()], now=self.now)
        self.assertEqual(out["status"], "ok")
        s = out["signals"][0]
        est = s["probability"]
        self.assertEqual(est["schema_version"], WP.SCHEMA_VERSION)
        self.assertEqual(est["status"], "ok")
        self.assertEqual(est["model_id"], core.MODEL_ID)
        self.assertEqual(est["model_version"], core.MODEL_VERSION)
        self.assertEqual(est["model_sha256"], core.model_sha256())
        self.assertIsNone(est["n_train"])
        self.assertEqual(est["interval"], [0.0, 1.0])                                        # a fixed sigma has no measured precision
        self.assertIn(WP.FIXED_SIGMA_LIMITATION, est["limitations"])
        self.assertEqual(est["expires_at"], "2026-09-19T05:00:00+00:00")                        # the contract window's end
        self.assertEqual(est["features"]["forecast_f"], 74.0)
        self.assertEqual(est["provenance"]["contract"]["station_id"], "KNYC")
        self.assertEqual(round(est["p_yes"] * 100, 1), s["nws_prob"])
        # the same distribution the private lane computes for these inputs
        dist = WP.gaussian_distribution(74.0 + self.cfg.forecast_bias, self.cfg.sigma, model_id=core.MODEL_ID)
        self.assertEqual(est["distribution_sha256"], dist.sha256)
        self.assertNotIn("verdict", s)
        self.assertNotIn("STRONG", json.dumps(out))

    def test_both_sides_are_valued_at_executable_prices_with_the_venue_fee_and_depth(self):
        out = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars="0.10", yes_ask_dollars="0.90")], now=self.now)
        s = out["signals"][0]
        v = s["valuation"]
        p = s["probability"]["p_yes"]
        self.assertEqual(v["buy_yes"]["price"], "0.90")
        self.assertEqual(v["buy_no"]["price"], "0.90")                                          # NO at 1 - bid, not the midpoint
        fee = WP.taker_fee(D("0.90"))
        self.assertEqual(D(v["buy_yes"]["ev"]), (D(str(p)) * D("0.10") - (D("1") - D(str(p))) * D("0.90") - fee).quantize(D("0.000001")))
        self.assertEqual(v["recommendation"], "no_trade")
        self.assertIsNone(s["best_ev_cents"])
        self.assertEqual(s["market_price"], 50.0)                                                # display only
        thin = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars="0.05", yes_ask_dollars="0.10", yes_ask_size_fp="0.5")], now=self.now)["signals"][0]
        self.assertEqual(thin["recommendation"], "no_trade")
        self.assertEqual(thin["valuation"]["reason"], "depth_short")
        deep = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars="0.05", yes_ask_dollars="0.10", yes_ask_size_fp="10")], now=self.now)["signals"][0]
        self.assertEqual(deep["recommendation"], "yes")
        self.assertEqual(deep["best_ev_cents"], round(float(D(deep["valuation"]["buy_yes"]["ev"])) * 100, 1))

    def test_a_ladder_is_coherent_from_one_distribution(self):
        out = core.build_signals(self.cfg, self.forecast, ladder("26SEP18", 64, 84), now=self.now)
        self.assertEqual(out["refused"], [])
        ps = [s["probability"]["p_yes"] for s in out["signals"]]
        self.assertAlmostEqual(sum(ps), 1.0, places=6)
        self.assertEqual(len({s["probability"]["distribution_sha256"] for s in out["signals"]}), 1)

    def test_missing_data_is_a_typed_unavailable_never_a_default(self):
        # a market without a quote is refused with the typed reason and still carries its estimate; a market without a vintage is refused
        out = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars=None, yes_ask_dollars=None), market(ticker="KXHIGHNY-26SEP20-B70.5", event_ticker="KXHIGHNY-26SEP20", floor_strike=70, cap_strike=71, yes_sub_title="70° to 71°")], now=self.now)
        self.assertEqual(out["signals"], [])
        reasons = {r["ticker"]: r["reason"] for r in out["refused"]}
        self.assertEqual(reasons["KXHIGHNY-26SEP18-B72.5"], "snapshot_depth_missing")
        self.assertEqual(reasons["KXHIGHNY-26SEP20-B70.5"], "weather_forecast_vintage_missing")
        self.assertEqual([r for r in out["refused"] if r["ticker"] == "KXHIGHNY-26SEP18-B72.5"][0]["probability"]["status"], "ok")
        # a city without a forecast is a typed unavailable response with an unavailable estimate
        un = core.unavailable_response("nyc", "nws_unavailable", detail="test", now=self.now)
        self.assertEqual(un["status"], "unavailable")
        self.assertEqual(un["probability"]["status"], "unavailable")
        self.assertIsNone(un["probability"]["p_yes"])
        self.assertEqual(un["probability"]["reason"], "nws_unavailable")
        self.assertIn("UNAVAILABLE", core.format_weather_signals(un))
        self.assertIn("UNAVAILABLE", core.format_all_signals([("New York City", un)]))

    def test_same_day_running_maximum_conditions_with_a_basis_rate_never_to_certainty(self):
        m = market(ticker="KXHIGHNY-26SEP18-T75", strike_type="greater", floor_strike=75, cap_strike=None, yes_sub_title="76° or above")
        plain = core.build_signals(self.cfg, self.forecast, [m], now=self.now)["signals"][0]["probability"]
        hot = core.build_signals(self.cfg, self.forecast, [m], now=self.now, running_max_f=77.0)["signals"][0]["probability"]
        self.assertGreater(hot["p_yes"], plain["p_yes"])
        self.assertLess(hot["p_yes"], 1.0)
        self.assertTrue(any("provisional running maximum" in x for x in hot["limitations"]))
        # a tomorrow market is not conditioned on today's running maximum
        tomorrow = market(ticker="KXHIGHNY-26SEP19-T75", event_ticker="KXHIGHNY-26SEP19", strike_type="greater", floor_strike=75, cap_strike=None, yes_sub_title="76° or above")
        t_plain = core.build_signals(self.cfg, self.forecast, [tomorrow], now=self.now)["signals"][0]["probability"]
        t_hot = core.build_signals(self.cfg, self.forecast, [tomorrow], now=self.now, running_max_f=77.0)["signals"][0]["probability"]
        self.assertEqual(t_plain["p_yes"], t_hot["p_yes"])

    def test_formatting_names_the_baseline_and_the_valuation_not_an_alpha_verdict(self):
        out = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars="0.05", yes_ask_dollars="0.10")], now=self.now)
        text = core.format_weather_signals(out)
        self.assertIn("BASELINE", text)
        self.assertIn("display only", text)
        self.assertNotIn("STRONG", text)
        self.assertNotIn("GOOD", text)
        self.assertIn("baseline", core.format_city_list())


if __name__ == "__main__":
    unittest.main()


class RoundTwoPins(unittest.TestCase):
    """round-1 review D9: the public valuation uses the private lane's edge floor (0.02 after the fee), never 0; D8: a crossed book is refused."""

    def setUp(self):
        self.cfg = core.CITIES["nyc"]
        self.forecast = {"periods": periods(), "generated_at": "2026-09-18T08:00:00Z", "received_at": "2026-09-18T08:05:00Z"}
        self.now = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)

    def test_the_edge_floor_is_the_private_lanes_and_is_reported(self):
        self.assertEqual(core.MIN_EDGE, D("0.02"))
        out = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars="0.05", yes_ask_dollars="0.10", yes_ask_size_fp="10")], now=self.now)
        self.assertEqual(out["model"]["min_edge"], "0.02")
        deep = out["signals"][0]
        self.assertEqual(deep["recommendation"], "yes")
        # the same market priced so that the better side's ev is positive but under the floor: no_trade, never a recommendation
        p = deep["probability"]["p_yes"]
        # find an ask a cent under the fee-inclusive breakeven + 0.02: ev = p(1-a) - (1-p)a - fee(a) = p - a - fee(a); choose a with 0 < p - a - fee(a) < 0.02
        target = None
        for cents in range(1, 99):
            a = D(cents) / D(100)
            ev = D(str(p)) - a - WP.taker_fee(a)
            if D("0") < ev < D("0.02"):
                target = a
                break
        self.assertIsNotNone(target)
        under = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars=format(target - D("0.01"), "f"), yes_ask_dollars=format(target, "f"), yes_ask_size_fp="10")], now=self.now)["signals"][0]
        self.assertEqual(under["recommendation"], "no_trade")
        self.assertEqual(under["valuation"]["reason"], "no_positive_ev_at_executable_prices")
        self.assertGreater(D(under["valuation"]["buy_yes"]["ev"]), D("0"))

    def test_a_crossed_book_is_refused_as_a_quote_data_failure(self):
        out = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars="0.50", yes_ask_dollars="0.45")], now=self.now)
        self.assertEqual(out["signals"], [])
        self.assertEqual(out["refused"][0]["reason"], "quote_data_failure")
        self.assertIn("bid is at or above the ask", out["refused"][0]["detail"])

    def test_public_wording_never_claims_calibration(self):
        """round-2 review D2-R2: the pyproject description and the README are guarded, not only grepped by a reviewer: every occurrence of
        'calibrat' in them (and in the tool descriptions and the model card) must be a negation ("not ... calibration", "never calibrated")."""
        import re
        root = Path(__file__).resolve().parents[1]
        for rel in ("pyproject.toml", "README.md", "docs/MODEL_CARD.md", "src/weather_edge_mcp/mcp_server.py", "src/weather_edge_mcp/web_app.py", "src/weather_edge_mcp/core.py"):
            text = (root / rel).read_text(encoding="utf-8")
            for m in re.finditer(r"calibrat", text, flags=re.IGNORECASE):
                if text[m.start():m.start() + 30].lower().startswith(("calibration-sample interval", "calibration interval")):
                    continue                                                    # the interval's NAME (a Wilson stand-in), not a claim
                before = text[max(0, m.start() - 60):m.start()].lower()
                self.assertTrue(any(k in before for k in ("not ", "never ", "no ", "nothing ", "stand-in", "instead of", "rather than")), f"{rel}: 'calibrat' without a negation: ...{before!r}")
        self.assertNotIn("calibrated", (root / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertNotIn("calibration, formatting", (root / "README.md").read_text(encoding="utf-8"))
        card = (root / "docs/MODEL_CARD.md").read_text(encoding="utf-8")
        # round-4 review F6: the card's per-city sigma / bias table IS the code's CITIES table (a docs-vs-code drift channel closed)
        import re as _re
        rows = {m.group(1): (m.group(2), float(m.group(3)), float(m.group(4))) for m in _re.finditer(r"^\| (\w+) \| (KX\w+) \| (-?[\d.]+) \| (-?[\d.]+) \|$", card, flags=_re.M)}
        from weather_edge_mcp.core import CITIES
        self.assertEqual(set(rows), set(CITIES))
        for key, (series, sigma, bias) in rows.items():
            self.assertEqual((series, sigma, bias), (CITIES[key].kalshi_series, CITIES[key].sigma, CITIES[key].forecast_bias), key)
        for retracted in ("exact for a FOK", "an upper bound for a better fill, ", "fee rises with price"):   # round-2 D3-R2 / round-3 D3-R3 retractions
            self.assertNotIn(retracted, card)
        self.assertIn("NOT an upper bound for a better fill", card)
        self.assertIn("never falls as the price rises", card)

