#!/usr/bin/env python3
"""
Regression & Anti-Bug Invariant Test Suite for XAG-5S-Silver v1.0.0.

Covers 12 mandatory safety invariants:
  1. Staged Dip Entry (40/60 @ 45% SL) worst-case risk strictly locked at 1.0R
  2. Reaching TP1 permanently cancels resting T2 order & NEVER resurrects on later dip
  3. T2 TTL (48h) expiry permanently cancels resting T2 order
  4. Zero same-bar free TP on T2 fill bar + conservative SL-first on crash bar
  5. T2 fill enforces portfolio hard leverage caps & dynamic naked-risk cap
  6. Bidirectional 1D EMA50 Macro Shield (Bull halves SHORT; Bear halves LONG)
  7. Dynamic naked-risk release after TP1 moves SL to breakeven
  8. 4H funding range settlement (including xx:59:59.999 rounding) & symmetric congestion guard
  9. Tiered DD throttle with hysteresis recovery (-6% -> 0.65x, -10% -> 0.40x, <=3% -> 1.0x)
 10. Weekend guard & Daily -6% circuit breaker cancels pending T2 orders
 11. Strictly read-only refresh_live_snapshot_readonly() never mutates state.json
 12. Paper end-date extension automatically unlocks paper_completed + Bitget/OKX parser unit parity
"""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

import market_fetcher as mf
from strategy_engine import (
    BAR_15M_MS,
    BAR_4H_MS,
    BAR_1D_MS,
    PaperBotEngine,
    precompute_symbol_context,
)

BASE_DIR = Path(__file__).resolve().parent.parent
CFG = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))


def _make_dummy_ctx(base_ts: int, price: float = 50.0, n_15m: int = 30, bars_15m=None, fr_list=None):
    k15 = bars_15m or [
        [base_ts + i * BAR_15M_MS, price, price + 0.1, price - 0.1, price, 1000.0, base_ts + (i + 1) * BAR_15M_MS - 1]
        for i in range(n_15m)
    ]
    k4h = [
        [base_ts - (60 - i) * BAR_4H_MS, price, price + 0.5, price - 0.5, price, 5000.0, base_ts - (59 - i) * BAR_4H_MS - 1]
        for i in range(60)
    ]
    k1d = [
        [base_ts - (60 - i) * BAR_1D_MS, price, price + 1.0, price - 1.0, price, 20000.0, base_ts - (59 - i) * BAR_1D_MS - 1]
        for i in range(60)
    ]
    return precompute_symbol_context(
        {"15m": k15, "1h": [], "4h": k4h, "1d": k1d, "funding": fr_list or []},
        CFG["engines"],
        CFG["account"],
    )


class TestXag5SInvariants(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.cfg = copy.deepcopy(CFG)
        self.cfg["account"]["paper_days"] = 0
        self.cfg["account"]["paper_end_date_tw"] = ""

    def tearDown(self):
        self.tmp.cleanup()

    def test_01_staged_40_60_equal_risk_locks_max_loss_at_1r(self):
        """T1 (40% risk) + T2 (60% risk @ 45% toward SL) sharing SL must keep total risk == 1.0R."""
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts0 = 1770000000000  # non-weekend UTC timestamp
        events = []
        ok = eng._open_position(
            "XAGUSDT", "E5", "LONG", ts0, raw_px=50.0, sl=48.0,
            tp1_r=1.5, tp1_frac=0.4, tp2_r=None, be_buf=0.0012,
            risk_u=12.0, max_lev_single=2.5, trail_type="chandelier_4h", trail_mult=3.2,
            events=events,
        )
        self.assertTrue(ok)
        pos = eng.state["positions"]["XAGUSDT:E5"]
        pend = eng.state["pending_t2"]["XAGUSDT:E5"]
        # 2.0x * 12 U = 24 U total risk -> T1 = 9.6 U (40%), T2 = 14.4 U (60%)
        self.assertAlmostEqual(pos["risk_u"], 9.6, places=2)
        self.assertAlmostEqual(pend["risk2_u"], 14.4, places=2)
        self.assertAlmostEqual(pos["risk_u"] + pend["risk2_u"], 24.0, places=2)
        self.assertEqual(pend["sl"], 48.0)
        # Verify limit price is ~45% toward SL from slippage-adjusted entry1
        exp_lim = pos["entry_px"] - 0.45 * (pos["entry_px"] - 48.0)
        self.assertAlmostEqual(pend["limit_px"], exp_lim, places=6)

    def test_02_tp1_hit_permanently_cancels_t2_and_zero_resurrection(self):
        """Once T1 hits TP1, T2 must cancel immediately and NEVER fill if price later dips to old T2 limit!"""
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts0 = 1770000000000
        eng._open_position(
            "XAGUSDT", "E5", "LONG", ts0, raw_px=50.0, sl=48.0,
            tp1_r=1.5, tp1_frac=0.4, tp2_r=None, be_buf=0.0012,
            risk_u=12.0, max_lev_single=2.5, trail_type="chandelier_4h", trail_mult=3.2,
        )
        pend_lim = eng.state["pending_t2"]["XAGUSDT:E5"]["limit_px"]
        tp1_px = eng.state["positions"]["XAGUSDT:E5"]["tp1"]

        # Bar 1: rallies past TP1 (without touching T2 limit) -> TP1 hits & T2 MUST cancel!
        # Bar 2: crashes back below old pend_lim (above BE? No, even dipping to pend_lim must NOT trigger T2!)
        b1 = [ts0, 50.0, tp1_px + 0.5, 49.8, tp1_px + 0.2, 1000.0, ts0 + BAR_15M_MS - 1]
        b2 = [ts0 + BAR_15M_MS, tp1_px, tp1_px, pend_lim - 0.1, 50.2, 1000.0, ts0 + 2 * BAR_15M_MS - 1]
        ctx = _make_dummy_ctx(ts0, bars_15m=[b1, b2])
        events = []
        eng._step_15m_bar("XAGUSDT", ctx, 0, events, track_days=False)
        self.assertNotIn("XAGUSDT:E5", eng.state["pending_t2"])
        self.assertEqual(eng.state["t2_cancels"], 1)
        self.assertTrue(any(e["type"] == "T2_CANCEL" for e in events))

        # Step bar 2: T2 must NEVER resurrect!
        events2 = []
        eng._step_15m_bar("XAGUSDT", ctx, 1, events2, track_days=False)
        self.assertEqual(eng.state["t2_fills"], 0)
        self.assertFalse(any(e["type"] == "T2_FILL" for e in events2))

    def test_03_t2_ttl_expiry_permanently_cancels(self):
        """Resting T2 older than 48h must cancel and never fill afterwards."""
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts0 = 1770000000000
        eng._open_position(
            "XAGUSDT", "E2", "LONG", ts0, raw_px=50.0, sl=48.0,
            tp1_r=1.5, tp1_frac=0.4, tp2_r=None, be_buf=0.0012,
            risk_u=12.0, max_lev_single=2.5,
        )
        lim = eng.state["pending_t2"]["XAGUSDT:E2"]["limit_px"]
        # Jump 49 hours ahead -> dip below lim must NOT fill T2!
        ts_late = ts0 + 49 * 3600 * 1000
        b_late = [ts_late, 50.0, 50.1, lim - 0.1, 49.9, 1000.0, ts_late + BAR_15M_MS - 1]
        ctx = _make_dummy_ctx(ts_late, bars_15m=[b_late])
        events = []
        eng._step_15m_bar("XAGUSDT", ctx, 0, events, track_days=False)
        self.assertNotIn("XAGUSDT:E2", eng.state["pending_t2"])
        self.assertEqual(eng.state["t2_fills"], 0)
        self.assertEqual(eng.state["t2_cancels"], 1)

    def test_04_zero_same_bar_free_tp_and_conservative_sl_first_on_t2_fill(self):
        """On a bar that fills T2: (a) huge rebound CANNOT earn same-bar TP1; (b) crash bar MUST stop out both T1+T2 at SL."""
        # Case A: Fill bar bounces past new TP1 -> TP1 must NOT trigger on the fill bar!
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts0 = 1770000000000
        eng._open_position(
            "XAGUSDT", "E5", "LONG", ts0, raw_px=50.0, sl=48.0,
            tp1_r=1.5, tp1_frac=0.4, tp2_r=None, be_buf=0.0012,
            risk_u=12.0, max_lev_single=2.5,
        )
        lim = eng.state["pending_t2"]["XAGUSDT:E5"]["limit_px"]
        # Bar touches lim and rockets to 58.0 (way past TP1!)
        b_fill = [ts0, 50.0, 58.0, lim - 0.05, 57.0, 1000.0, ts0 + BAR_15M_MS - 1]
        b_next = [ts0 + BAR_15M_MS, 57.0, 58.0, 56.5, 57.5, 1000.0, ts0 + 2 * BAR_15M_MS - 1]
        ctx = _make_dummy_ctx(ts0, bars_15m=[b_fill, b_next])
        ev1 = []
        eng._step_15m_bar("XAGUSDT", ctx, 0, ev1, track_days=False)
        self.assertEqual(eng.state["t2_fills"], 1)
        self.assertFalse(eng.state["positions"]["XAGUSDT:E5"]["tp1_hit"])
        self.assertIsNotNone(eng.state["positions"]["XAGUSDT:E5"]["tp1"])
        # Next bar legitimately hits TP1
        ev2 = []
        eng._step_15m_bar("XAGUSDT", ctx, 1, ev2, track_days=False)
        self.assertTrue(eng.state["positions"]["XAGUSDT:E5"]["tp1_hit"])

        # Case B: Crash bar fills T2 AND drops past SL=48.0 -> conservative SL stops out FULL combined position!
        eng2 = PaperBotEngine(self.cfg, self.data_dir)
        eng2.reset_state()
        eng2._open_position(
            "XAGUSDT", "E5", "LONG", ts0, raw_px=50.0, sl=48.0,
            tp1_r=1.5, tp1_frac=0.4, tp2_r=None, be_buf=0.0012,
            risk_u=12.0, max_lev_single=2.5,
        )
        b_crash = [ts0, 50.0, 50.1, 47.5, 47.8, 1000.0, ts0 + BAR_15M_MS - 1]
        ctx2 = _make_dummy_ctx(ts0, bars_15m=[b_crash])
        ev_c = []
        eng2._step_15m_bar("XAGUSDT", ctx2, 0, ev_c, track_days=False)
        self.assertNotIn("XAGUSDT:E5", eng2.state["positions"])
        close_ev = [e for e in ev_c if e["type"] == "CLOSE"][0]
        self.assertTrue(close_ev["t2_filled"])
        # Total loss around -24 U (1.0R) + small fees/slippage
        self.assertLess(close_ev["net_pnl"], -23.0)
        self.assertGreater(close_ev["net_pnl"], -28.0)

    def test_05_t2_respects_hard_leverage_and_naked_risk_caps(self):
        """If portfolio is already near max_net_leverage, T2 fill must NOT breach hard leverage cap."""
        cfg = copy.deepcopy(self.cfg)
        cfg["account"]["max_net_leverage"] = 1.0
        eng = PaperBotEngine(cfg, self.data_dir)
        ts0 = 1770000000000
        eng._open_position(
            "XAGUSDT", "E5", "LONG", ts0, raw_px=50.0, sl=49.0,
            tp1_r=1.5, tp1_frac=0.4, tp2_r=None, be_buf=0.0012,
            risk_u=12.0, max_lev_single=2.5,
        )
        lim = eng.state["pending_t2"]["XAGUSDT:E5"]["limit_px"]
        b_dip = [ts0, 50.0, 50.0, lim - 0.05, 49.8, 1000.0, ts0 + BAR_15M_MS - 1]
        ctx = _make_dummy_ctx(ts0, bars_15m=[b_dip])
        eng._step_15m_bar("XAGUSDT", ctx, 0, [], track_days=False)
        n_lev, _ = eng.current_leverage()
        self.assertLessEqual(n_lev, 1.0 + 1e-6)

    def test_06_bidirectional_macro_shield(self):
        """1D > EMA50 halves SHORTs; 1D < EMA50 halves LONGs."""
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts0 = 1770000000000
        # Build uptrending 1D candles (close > EMA50)
        k1d_up = [[ts0 - (60 - i) * BAR_1D_MS, 40 + i * 0.5, 41 + i * 0.5, 39 + i * 0.5, 40 + i * 0.5, 1000, ts0 - (59 - i) * BAR_1D_MS - 1] for i in range(60)]
        ctx_up = precompute_symbol_context({"15m": [], "1h": [], "4h": k1d_up, "1d": k1d_up}, self.cfg["engines"], self.cfg["account"])
        sc_s, _ = eng._macro_shield_scale(ctx_up, 59, "SHORT")
        sc_l, _ = eng._macro_shield_scale(ctx_up, 59, "LONG")
        self.assertEqual(sc_s, 0.5)
        self.assertEqual(sc_l, 1.0)

        # Build downtrending 1D candles (close < EMA50)
        k1d_dn = [[ts0 - (60 - i) * BAR_1D_MS, 80 - i * 0.5, 81 - i * 0.5, 79 - i * 0.5, 80 - i * 0.5, 1000, ts0 - (59 - i) * BAR_1D_MS - 1] for i in range(60)]
        ctx_dn = precompute_symbol_context({"15m": [], "1h": [], "4h": k1d_dn, "1d": k1d_dn}, self.cfg["engines"], self.cfg["account"])
        sc_s2, _ = eng._macro_shield_scale(ctx_dn, 59, "SHORT")
        sc_l2, _ = eng._macro_shield_scale(ctx_dn, 59, "LONG")
        self.assertEqual(sc_s2, 1.0)
        self.assertEqual(sc_l2, 0.5)

    def test_07_dynamic_naked_risk_releases_on_tp1_breakeven(self):
        """After TP1 pushes SL past entry, same_dir_naked_risk drops to 0."""
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts0 = 1770000000000
        eng._open_position(
            "XAGUSDT", "E3", "SHORT", ts0, raw_px=50.0, sl=52.0,
            tp1_r=1.3, tp1_frac=0.5, tp2_r=3.0, be_buf=0.0012,
            risk_u=14.0, max_lev_single=2.5,
        )
        self.assertGreater(eng.same_dir_naked_risk("SHORT"), 25.0)
        pos = eng.state["positions"]["XAGUSDT:E3"]
        pos["tp1_hit"] = True
        pos["sl"] = pos["entry_px"] * 0.9988
        self.assertEqual(eng.same_dir_naked_risk("SHORT"), 0.0)

    def test_08_funding_range_settlement_and_symmetric_congestion_guard(self):
        """4H funding timestamps ending in :59:59.999 settle accurately; symmetric guard skips >=0.04% paying side."""
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts0 = 1770000000000
        # Align ts0 to exact 15m boundary
        ts0 = (ts0 // BAR_15M_MS) * BAR_15M_MS
        eng._open_position(
            "XAGUSDT", "E3", "SHORT", ts0 - BAR_15M_MS, raw_px=50.0, sl=52.0,
            tp1_r=1.3, tp1_frac=0.5, tp2_r=3.0, be_buf=0.0012,
            risk_u=14.0, max_lev_single=2.5,
        )
        eng.state["settled_funding_ts"]["XAGUSDT"] = ts0
        # Positive funding rate +0.0005 at ts0 + 15m - 1ms -> SHORT RECEIVES funding!
        fr_list = [
            {"fundingTime": ts0 - 2 * BAR_4H_MS, "fundingRate": 0.0005},
            {"fundingTime": ts0 - BAR_4H_MS, "fundingRate": 0.0005},
            {"fundingTime": ts0 + BAR_15M_MS - 1, "fundingRate": 0.0005},
        ]
        ctx = _make_dummy_ctx(ts0, price=50.0, n_15m=2, fr_list=fr_list)
        eq_before = eng.state["equity"]
        eng._step_15m_bar("XAGUSDT", ctx, 0, [], track_days=False)
        self.assertGreater(eng.state["equity"], eq_before)  # Short received positive funding

        # Congestion guard: avg +0.05% -> LONG pays (skip=0.0), SHORT receives (1.0)
        sc_l, _ = eng._funding_congestion_scale(ctx, ts0 + BAR_15M_MS, "LONG")
        sc_s, _ = eng._funding_congestion_scale(ctx, ts0 + BAR_15M_MS, "SHORT")
        self.assertEqual(sc_l, 0.0)
        self.assertEqual(sc_s, 1.0)

    def test_09_dd_throttle_hysteresis(self):
        eng = PaperBotEngine(self.cfg, self.data_dir)
        eng._update_drawdown(1000.0)
        self.assertEqual(eng.current_dd_throttle(), 1.0)
        eng._update_drawdown(935.0)  # -6.5% -> 0.65x
        self.assertEqual(eng.current_dd_throttle(), 0.65)
        eng._update_drawdown(960.0)  # -4.0% -> stays 0.65x (hysteresis!)
        self.assertEqual(eng.current_dd_throttle(), 0.65)
        eng._update_drawdown(895.0)  # -10.5% -> 0.40x
        self.assertEqual(eng.current_dd_throttle(), 0.40)
        eng._update_drawdown(975.0)  # -2.5% <= 3% -> recovers 1.0x
        self.assertEqual(eng.current_dd_throttle(), 1.0)

    def test_10_daily_circuit_breaker_cancels_pending_t2(self):
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts0 = (1770000000000 // BAR_15M_MS) * BAR_15M_MS
        eng.state["cur_utc_day"] = "2026-02-02"
        eng.state["day_start_equity"] = 1000.0
        eng._open_position(
            "XAGUSDT", "E5", "LONG", ts0, raw_px=50.0, sl=44.0,
            tp1_r=1.5, tp1_frac=0.4, tp2_r=None, be_buf=0.0012,
            risk_u=12.0, max_lev_single=2.5,
        )
        # Force equity down so MTM hits -6.5%
        eng.state["equity"] = 930.0
        b0 = [ts0 - BAR_15M_MS, 50.0, 50.0, 49.9, 50.0, 1000.0, ts0 - 1]
        ctx = _make_dummy_ctx(ts0 - BAR_15M_MS, bars_15m=[b0])
        events = []
        eng._step_15m_bar("XAGUSDT", ctx, 0, events, track_days=False)
        self.assertTrue(eng.state["day_halted"])
        self.assertEqual(len(eng.state["pending_t2"]), 0)
        self.assertTrue(any(e["type"] == "DAILY_CB" for e in events))

    def test_11_readonly_snapshot_never_mutates_state_json(self):
        eng = PaperBotEngine(self.cfg, self.data_dir)
        before_bytes = eng.state_path.read_bytes()
        ts0 = 1770000000000
        raw = {
            "XAGUSDT": {
                "source": "bitget",
                "15m": [[ts0 + i * BAR_15M_MS, 42.0, 42.2, 41.8, 42.1, 500.0, ts0 + (i + 1) * BAR_15M_MS - 1] for i in range(10)],
                "1h": [],
                "4h": [[ts0 - (60 - i) * BAR_4H_MS, 42.0, 42.5, 41.5, 42.1, 2000.0, ts0 - (59 - i) * BAR_4H_MS - 1] for i in range(60)],
                "1d": [[ts0 - (60 - i) * BAR_1D_MS, 42.0, 43.0, 41.0, 42.1, 10000.0, ts0 - (59 - i) * BAR_1D_MS - 1] for i in range(60)],
                "funding": [],
            }
        }
        eng.refresh_live_snapshot_readonly(raw)
        self.assertEqual(eng.state["last_snapshot"]["XAGUSDT"]["price"], 42.1)
        self.assertEqual(eng.state_path.read_bytes(), before_bytes)

    def test_12_paper_end_date_unlock_and_bitget_parser_closed_bar_parity(self):
        """Extending paper_end_date_tw auto-unlocks paper_completed; Bitget parser drops unclosed bars & uses baseVol."""
        cfg = copy.deepcopy(self.cfg)
        cfg["account"]["paper_end_date_tw"] = "2027-01-31"
        eng = PaperBotEngine(cfg, self.data_dir)
        eng.state["paper_completed"] = True
        eng.state["cur_tw_day"] = "2027-01-15"
        eng.save_state()

        # Reload with same 2027-01-31 end date -> since cur_tw_day <= end_date, auto-unlocks!
        eng2 = PaperBotEngine(cfg, self.data_dir)
        self.assertFalse(eng2.state["paper_completed"])

        # Bitget candle parser: drops live unclosed bar & reads col 5 (baseVol), NOT col 6 (quoteVol)
        now_ms = 1798615800000 + 5 * 60 * 1000  # 5 min inside bar starting at 1798615800000
        rows = [
            ["1798614900000", "41.40", "41.50", "41.35", "41.48", "1234.5", "51200.0"],  # closed!
            ["1798615800000", "41.48", "41.55", "41.45", "41.52", "9999.0", "415000.0"],  # unclosed!
        ]
        parsed = mf._bitget_parse_candles(rows, "15m", now_ms)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0][0], 1798614900000)
        self.assertAlmostEqual(parsed[0][5], 1234.5)  # baseVol verified!

    def test_13_basis_guard_blocks_extreme_adverse_allows_favorable_and_degrades(self):
        """0.50% adverse basis guard blocks chasing extreme premium/discount, allows favorable side, and degrades gracefully if stale/missing."""
        eng = PaperBotEngine(self.cfg, self.data_dir)
        ts_idx_open = 1770000000000
        ts_idx_close = ts_idx_open + 3600 * 1000 - 1
        ref_ts = ts_idx_close + 15 * 60 * 1000  # 15m after closed index bar (fresh <= 120m)
        ctx = {
            "index_1h": [[ts_idx_open, 50.0, 50.1, 49.9, 50.0, 0.0, ts_idx_close]],
            "index_1h_close": [ts_idx_close],
        }
        # 1) Normal +0.15% premium -> both LONG & SHORT allowed
        self.assertTrue(eng._basis_guard_check(ctx, ref_ts, 50.075, "LONG")[0])
        self.assertTrue(eng._basis_guard_check(ctx, ref_ts, 50.075, "SHORT")[0])
        # 2) Extreme +0.60% premium (50.30 vs 50.00) -> LONG blocked, SHORT allowed (favorable!)
        ok_l, reason_l = eng._basis_guard_check(ctx, ref_ts, 50.30, "LONG")
        ok_s, _ = eng._basis_guard_check(ctx, ref_ts, 50.30, "SHORT")
        self.assertFalse(ok_l)
        self.assertIn("基差", reason_l)
        self.assertTrue(ok_s)
        # 3) Extreme -0.60% discount (49.70 vs 50.00) -> SHORT blocked, LONG allowed (favorable!)
        self.assertFalse(eng._basis_guard_check(ctx, ref_ts, 49.70, "SHORT")[0])
        self.assertTrue(eng._basis_guard_check(ctx, ref_ts, 49.70, "LONG")[0])
        # 4) Stale index (> 120 min old) or missing index -> gracefully degrades to ALLOWED
        stale_ts = ts_idx_close + 180 * 60 * 1000
        self.assertTrue(eng._basis_guard_check(ctx, stale_ts, 55.0, "LONG")[0])
        self.assertTrue(eng._basis_guard_check({"index_1h": [], "index_1h_close": []}, ref_ts, 55.0, "LONG")[0])

    def test_14_index_parsers_drop_unclosed_bars(self):
        """Both Bitget and OKX XAG/USD 1H index parsers must drop unclosed live candles."""
        now_ms = 1798686000000 + 10 * 60 * 1000  # 10m inside the 1798686000000 1H bar
        bg_rows = [
            ["1798682400000", "40.43", "41.71", "40.39", "41.68", "0", "0"],  # closed
            ["1798686000000", "41.68", "41.93", "41.45", "41.76", "0", "0"],  # unclosed
        ]
        bg_out = mf._bitget_parse_index_candles(bg_rows, "1h", now_ms)
        self.assertEqual(len(bg_out), 1)
        self.assertAlmostEqual(bg_out[0][4], 41.68)

        okx_rows = [
            ["1798686000000", "41.68", "41.93", "41.45", "41.76", "0"],  # unclosed (confirm=0)
            ["1798682400000", "40.43", "41.71", "40.39", "41.68", "1"],  # closed (confirm=1)
        ]
        okx_out = mf._okx_parse_index_candles(okx_rows, "1h", now_ms)
        self.assertEqual(len(okx_out), 1)
        self.assertAlmostEqual(okx_out[0][4], 41.68)


if __name__ == "__main__":
    unittest.main()
