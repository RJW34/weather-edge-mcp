"""WP-11: the public MCP evaluates the SAME weather contract semantics as the private trading code.

The resolver is vendored from piggybank-kalshi (src/weather_edge_mcp/_contracts, manifest VENDORED.json) and the
shared semantic fixture (tests/fixtures/weather_semantic_cases.json) is the same file both suites run.
"""
from __future__ import annotations

import hashlib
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
from weather_edge_mcp._contracts import weather as W  # noqa: E402
from weather_edge_mcp._contracts.errors import ContractError  # noqa: E402
from weather_edge_mcp._contracts import weather_probability as W_PROB  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "weather_semantic_cases.json"


def _strip_reasons(text: str) -> str:
    start = text.find("REASONS: frozenset[str] = frozenset({")
    end = text.find("})", start)
    return text if start < 0 or end < 0 else text[:start] + text[end + 2:]


def _reasons_of(p: Path) -> set:
    import re
    text = p.read_text(encoding="utf-8")
    start = text.find("REASONS: frozenset[str] = frozenset({")
    end = text.find("})", start)
    return set(re.findall(r'"([a-z0-9_]+)"', text[start:end])) if start >= 0 else set()


def _sha(p: Path) -> str:
    """Line-ending-normalised content hash (matches piggybank-kalshi scripts/sync_weather_contracts_to_mcp.py); for
    errors.py only the code surface is hashed, the reason registry is compared as a subset."""
    text = p.read_bytes().replace(b"\r\n", b"\n").decode("utf-8")
    if p.name == "errors.py":
        text = _strip_reasons(text)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
NY_RULES = "The high temperature recorded at Central Park (CLINYC) per the NWS Daily Climate Report."


def periods():
    return [
        {"name": "Today", "startTime": "2026-09-18T06:00:00-04:00", "endTime": "2026-09-18T18:00:00-04:00", "isDaytime": True, "temperature": 74},
        {"name": "Tonight", "startTime": "2026-09-18T18:00:00-04:00", "endTime": "2026-09-19T06:00:00-04:00", "isDaytime": False, "temperature": 61},
        {"name": "Saturday", "startTime": "2026-09-19T06:00:00-04:00", "endTime": "2026-09-19T18:00:00-04:00", "isDaytime": True, "temperature": 79},
    ]


def market(**over):
    base = {"ticker": "KXHIGHNY-26SEP18-B72.5", "event_ticker": "KXHIGHNY-26SEP18", "yes_sub_title": "72° to 73°", "strike_type": "between",
            "floor_strike": 72, "cap_strike": 73, "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.44", "volume_fp": "120", "rules_primary": NY_RULES}
    base.update(over)
    return base


class SharedSemanticsTests(unittest.TestCase):
    def test_shared_fixture_cases_pass_on_the_vendored_resolver(self):
        cases = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
        self.assertGreaterEqual(len(cases), 8)
        reg = W.load_series_registry()
        for case in cases:
            m = case["market"]
            if case.get("expect_error"):
                with self.assertRaises(ContractError, msg=case["id"]) as cm:
                    W.resolve_weather_contract(m, registry=reg, rules_text=case.get("rules_text"))
                self.assertEqual(cm.exception.reason, case["expect_error"], case["id"])
                continue
            c = W.resolve_weather_contract(m, registry=reg, rules_text=case.get("rules_text"))
            exp = case["expect"]
            if "station_id" in exp:
                self.assertEqual(c.rule.station_id, exp["station_id"], case["id"])
            self.assertEqual(c.window.start_utc.isoformat(), exp["window_start_utc"], case["id"])
            self.assertEqual(c.window.end_utc.isoformat(), exp["window_end_utc"], case["id"])
            for value, yes in exp["payoff"].items():
                self.assertIs(c.payoff_yes(D(value)), yes, (case["id"], value))
            if "forecast" in case:
                f = W.match_forecast_period(c, case["forecast"]["periods"])
                self.assertEqual(str(f.value), case["expect_forecast_value"], case["id"])
                self.assertEqual(f.period["name"], case["expect_forecast_period"], case["id"])

    def test_vendored_copy_matches_its_manifest_and_the_canonical_source_when_present(self):
        vend = SRC / "weather_edge_mcp" / "_contracts"
        manifest = json.loads((vend / "VENDORED.json").read_text(encoding="utf-8"))
        self.assertIn("copytrade/contracts/weather.py", manifest["sources"])
        for src_rel, digest in manifest["sources"].items():
            name = Path(src_rel).name
            local = vend / name if not src_rel.startswith("tests/") else ROOT / "tests" / "fixtures" / f"weather_{name}"   # tests/fixtures/weather/<x>.json -> tests/fixtures/weather_<x>.json
            self.assertTrue(local.exists(), local)
            self.assertEqual(_sha(local), digest, f"vendored {name} drifted from the manifest")
        # the canonical checkout: WEATHER_EDGE_CANONICAL_ROOT when set (a strict check against a named checkout), else the sibling
        # piggybank-kalshi. A sibling that PREDATES the vendored set (it lacks a vendored source file) is not canonical for it: the
        # comparison is skipped with the reason stated, never run against an older registry (the piggybank-side --check is the gate then).
        import os
        sibling = Path(os.environ["WEATHER_EDGE_CANONICAL_ROOT"]) if os.environ.get("WEATHER_EDGE_CANONICAL_ROOT") else ROOT.parent / "piggybank-kalshi"
        if not sibling.exists():
            # no canonical checkout to compare against: the comparison is SKIPPED with the reason, never passed vacuously (round-1 review D15)
            self.skipTest(f"no canonical checkout at {sibling}; set WEATHER_EDGE_CANONICAL_ROOT to check the vendored copies against one")
        if sibling.exists():
            missing = [src_rel for src_rel in manifest["sources"] if not (sibling / src_rel).exists()]
            if missing and not os.environ.get("WEATHER_EDGE_CANONICAL_ROOT"):
                self.skipTest(f"sibling checkout {sibling} predates the vendored set (missing {missing}); set WEATHER_EDGE_CANONICAL_ROOT to check strictly")
            for src_rel, digest in manifest["sources"].items():
                canonical = sibling / src_rel
                self.assertTrue(canonical.exists(), f"{src_rel} missing from the canonical checkout {sibling}")
                self.assertEqual(_sha(canonical), digest, f"{src_rel}: canonical source changed; re-run scripts/sync_weather_contracts_to_mcp.py")
                if canonical.name == "errors.py":
                    self.assertTrue(_reasons_of(vend / "errors.py") <= _reasons_of(canonical), "vendored REASONS must be a subset of the canonical registry")


class SignalSemanticsTests(unittest.TestCase):
    def setUp(self):
        self.cfg = core.CITIES["nyc"]
        self.forecast = {"periods": periods(), "generated_at": "2026-09-18T08:00:00Z", "received_at": "2026-09-18T08:05:00Z"}
        self.now = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)

    def test_today_and_tomorrow_markets_are_priced_off_their_own_periods(self):
        out = core.build_signals(self.cfg, self.forecast, [market(), market(ticker="KXHIGHNY-26SEP19-B78.5", event_ticker="KXHIGHNY-26SEP19", yes_sub_title="78° to 79°", floor_strike=78, cap_strike=79)], now=self.now)
        by = {s["ticker"]: s for s in out["signals"]}
        self.assertEqual(by["KXHIGHNY-26SEP18-B72.5"]["nws_high"], 74.0)
        self.assertEqual(by["KXHIGHNY-26SEP18-B72.5"]["forecast_period"], "Today")
        self.assertEqual(by["KXHIGHNY-26SEP19-B78.5"]["nws_high"], 79.0)
        self.assertEqual(by["KXHIGHNY-26SEP19-B78.5"]["forecast_period"], "Saturday")
        self.assertEqual(by["KXHIGHNY-26SEP18-B72.5"]["window_utc"], ["2026-09-18T05:00:00+00:00", "2026-09-19T05:00:00+00:00"])
        self.assertEqual(out["refused"], [])

    def test_missing_vintage_wrong_station_and_bad_labels_are_refused_not_priced(self):
        markets = [
            market(ticker="KXHIGHNY-26SEP20-B70.5", event_ticker="KXHIGHNY-26SEP20", floor_strike=70, cap_strike=71, yes_sub_title="70° to 71°"),   # no period for Sep 20
            market(rules_primary="Resolved at Chicago Midway (CLIMDW)."),                                                                        # NY series, Chicago rules
            market(ticker="KXHIGHNY-26SEP18-X", strike_type=None, floor_strike=None, cap_strike=None, yes_sub_title="High temp 72 today"),        # bare digits
            market(ticker="KXHIGHNY-26SEP18-T98", strike_type="greater_or_equal", floor_strike=98, cap_strike=None, yes_sub_title="98° or below"),  # reversed direction
        ]
        out = core.build_signals(self.cfg, self.forecast, markets, now=self.now)
        self.assertEqual(out["signals"], [])
        reasons = {r["ticker"]: r["reason"] for r in out["refused"]}
        self.assertEqual(reasons["KXHIGHNY-26SEP20-B70.5"], "weather_forecast_vintage_missing")
        self.assertEqual(reasons["KXHIGHNY-26SEP18-B72.5"], "weather_station_rule_mismatch")
        self.assertEqual(reasons["KXHIGHNY-26SEP18-X"], "contract_bounds_invalid")
        self.assertEqual(reasons["KXHIGHNY-26SEP18-T98"], "contract_bounds_invalid")

    def test_la_station_is_pinned_by_the_live_rules_and_a_different_station_refuses(self):
        # 2026-10-08: KXHIGHLAX live rules name CLILAX (The Weather Company), so the registry pins KLAX (verified).
        # A market whose rules named downtown instead must refuse, never be priced against the wrong station.
        # (The contested-station mechanism itself is covered by the HIGHLA cases in the shared semantic fixture.)
        la = core.CITIES["la"]
        fc = {"periods": [dict(p, startTime=p["startTime"].replace("-04:00", "-07:00"), endTime=p["endTime"].replace("-04:00", "-07:00")) for p in periods()],
              "generated_at": "2026-09-18T08:00:00Z", "received_at": "2026-09-18T08:05:00Z"}
        m = market(ticker="KXHIGHLAX-26SEP18-B80.5", event_ticker="KXHIGHLAX-26SEP18", yes_sub_title="80° to 81°", floor_strike=80, cap_strike=81,
                   rules_primary="If the maximum temperature recorded at Los Angeles (CLILAX) for Sep 18, 2026 is between 80-81 according to The Weather Company")
        out = core.build_signals(la, fc, [m], now=self.now)
        self.assertEqual(out["signals"][0]["station"], "KLAX")
        self.assertEqual(out["signals"][0]["window_utc"][0], "2026-09-18T08:00:00+00:00")   # 00:00 PST = 08:00Z
        m["rules_primary"] = "Resolved on the NWS Daily Climate Report for Los Angeles Downtown (CLICQT)."
        out = core.build_signals(la, fc, [m], now=self.now)
        self.assertEqual([r["reason"] for r in out["refused"]], ["weather_station_rule_mismatch"])

    def test_probabilities_honour_inclusivity_signs_and_decimals(self):
        from weather_edge_mcp._contracts.contract_spec import Bounds

        ge64 = Bounds(lower=D("64"), lower_inclusive=True)
        gt63 = Bounds(lower=D("63"), lower_inclusive=False)
        gt64 = Bounds(lower=D("64"), lower_inclusive=False)
        self.assertAlmostEqual(core.probability_from_bounds(ge64, 64.0, 3.0), core.probability_from_bounds(gt63, 64.0, 3.0))
        self.assertLess(core.probability_from_bounds(gt64, 64.0, 3.0), core.probability_from_bounds(ge64, 64.0, 3.0))
        neg = Bounds(lower=D("-3.5"), lower_inclusive=False)                       # > -3.5 on whole degrees == >= -3
        self.assertAlmostEqual(core.probability_from_bounds(neg, -3.0, 2.0), core.probability_from_bounds(Bounds(lower=D("-3"), lower_inclusive=True), -3.0, 2.0))
        band = Bounds(lower=D("72"), lower_inclusive=True, upper=D("73"), upper_inclusive=True)
        empty = Bounds(lower=D("72"), lower_inclusive=False, upper=D("73"), upper_inclusive=False)   # no integer satisfies 72 < x < 73
        self.assertGreater(core.probability_from_bounds(band, 72.5, 3.0), 0.2)
        self.assertEqual(core.probability_from_bounds(empty, 72.5, 3.0), 0.0)
        # legacy signature stays available and inclusive
        self.assertAlmostEqual(core.compute_probability(64.0, 64, None, True, False, sigma=3.0, forecast_bias=0.0), core.probability_from_bounds(ge64, 64.0, 3.0))

    def test_net_ev_uses_the_executable_ask(self):
        out = core.build_signals(self.cfg, self.forecast, [market(yes_bid_dollars="0.10", yes_ask_dollars="0.90")], now=self.now)
        s = out["signals"][0]
        p = D(str(s["probability"]["p_yes"]))
        fee = W_PROB.taker_fee(D("0.90"))
        expected = (p * D("0.10") - (D("1") - p) * D("0.90") - fee).quantize(D("0.000001"))
        self.assertEqual(D(s["valuation"]["buy_yes"]["ev"]), expected)                       # buy YES at the ASK, the venue fee rounded up to the cent
        self.assertEqual(s["recommendation"], "no_trade")
        self.assertNotIn("verdict", s)

    def test_formatting_reports_refusals(self):
        out = core.build_signals(self.cfg, self.forecast, [market(rules_primary="Chicago Midway CLIMDW")], now=self.now)
        text = core.format_weather_signals(out)
        self.assertIn("Refused (not priced): 1", text)
        self.assertIn("weather_station_rule_mismatch", text)
        self.assertIn("settlement station=", core.format_city_list())


if __name__ == "__main__":
    unittest.main()
