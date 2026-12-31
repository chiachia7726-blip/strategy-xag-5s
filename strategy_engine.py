#!/usr/bin/env python3
"""
strategy_engine.py — XAG-5S-Silver v1.0.0: 5-Engine All-Weather Silver Paper Trading Engine
with Multi-Tranche Staged Dip Entry (40%/60% @ 45% SL + Auto-Cancel on TP1).

Pure Python 3 standard library (zero third-party pip dependencies).
Key Silver-native architecture & safety invariants:
  - 5 Silver-validated engines: E2 (4H Donchian, ADX>=25), E1b* (4H KC booster bound to E2),
    E3 (4H M-Top/Swing High Fakeout Short), E4 (1D EMA10/30 Core, ADX>=25), E5 (4H Bull EMA20 Pullback).
  - Multi-Tranche Staged Dip Entry for LONG (E2/E4/E5):
      * T1 enters immediately at market with 40% of allocated risk.
      * T2 rests a Maker limit order at (entry1 - 45% * sl_dist) for the remaining 60% risk,
        sharing the EXACT same stop-loss (worst-case risk strictly capped at 1.0R).
      * Zero Zombie Resurrection: T2 is PERMANENTLY cancelled if T1 hits TP1, TTL (48h) expires,
        T1 closes/stops out, or daily -6% circuit breaker triggers.
      * Strict Causality: T2 never fills on its placement bar and never earns free same-bar TP
        on its fill bar (conservative SL-first).
  - Bidirectional Macro Shield: 1D > EMA50 halves SHORTs; 1D < EMA50 halves LONGs.
  - Decoupled Hard Risk Caps: net lev <= 3.5x, gross lev <= 5.5x, same-dir naked risk <= 65 U,
    daily CB -6.0%, tiered DD throttle (-6% -> 0.65x, -10% -> 0.40x, <=3% -> 1.0x).
  - Strictly read-only refresh_live_snapshot_readonly() for --status / --daily-report.
"""
from __future__ import annotations

import bisect
import csv
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from news_calendar import check_news_blackout

TZ_TW = timezone(timedelta(hours=8))
BAR_15M_MS = 15 * 60 * 1000
BAR_1H_MS = 60 * 60 * 1000
BAR_4H_MS = 4 * 60 * 60 * 1000
BAR_1D_MS = 24 * 60 * 60 * 1000

ENGINE_ORDER = ["E2", "E1b", "E3", "E4", "E5"]


def fmt_tw(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=TZ_TW).strftime("%Y-%m-%d %H:%M")


def tw_date_str(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=TZ_TW).strftime("%Y-%m-%d")


def utc_date_str(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def fmt_price(px: float) -> str:
    if px == 0:
        return "0"
    ap = abs(px)
    if ap >= 1000:
        return f"{px:,.2f}"
    if ap >= 10:
        return f"{px:,.3f}"
    return f"{px:,.4f}"


def is_weekend_utc(ts_ms: int, start_utc_hour: int = 21, end_utc_hour: int = 23) -> bool:
    """COMEX/Silver low-liquidity weekend window: Fri start_utc_hour -> Sun end_utc_hour UTC."""
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    wd = dt.weekday()
    if wd == 5:
        return True
    if wd == 4 and dt.hour >= start_utc_hour:
        return True
    if wd == 6 and dt.hour < end_utc_hour:
        return True
    return False


def compute_ema(vals: List[float], period: int) -> List[float]:
    n = len(vals)
    out = [0.0] * n
    if n == 0:
        return out
    k = 2.0 / (period + 1.0)
    out[0] = vals[0]
    for i in range(1, n):
        out[i] = vals[i] * k + out[i - 1] * (1.0 - k)
    return out


def compute_atr(bars: List[list], period: int = 14) -> List[float]:
    n = len(bars)
    out = [0.0] * n
    trs = []
    for i in range(n):
        h, l = bars[i][2], bars[i][3]
        tr = (h - l) if i == 0 else max(h - l, abs(h - bars[i - 1][4]), abs(l - bars[i - 1][4]))
        trs.append(tr)
        if i == period - 1:
            out[i] = sum(trs[:period]) / period
        elif i >= period:
            out[i] = (out[i - 1] * (period - 1) + tr) / period
        else:
            out[i] = sum(trs) / (i + 1)
    return out


def compute_adx(bars: List[list], period: int = 14) -> List[float]:
    n = len(bars)
    adx = [0.0] * n
    if n < period + 2:
        return adx
    tr_l = [0.0] * n
    pdm = [0.0] * n
    mdm = [0.0] * n
    for i in range(1, n):
        h, l, pc = bars[i][2], bars[i][3], bars[i - 1][4]
        ph, pl = bars[i - 1][2], bars[i - 1][3]
        tr_l[i] = max(h - l, abs(h - pc), abs(l - pc))
        up = h - ph
        dn = pl - l
        pdm[i] = up if (up > dn and up > 0) else 0.0
        mdm[i] = dn if (dn > up and dn > 0) else 0.0

    sm_tr = sum(tr_l[1 : period + 1])
    sm_p = sum(pdm[1 : period + 1])
    sm_m = sum(mdm[1 : period + 1])
    dx_list = []
    for i in range(period, n):
        if i > period:
            sm_tr = sm_tr - sm_tr / period + tr_l[i]
            sm_p = sm_p - sm_p / period + pdm[i]
            sm_m = sm_m - sm_m / period + mdm[i]
        pdi = 100.0 * sm_p / sm_tr if sm_tr > 0 else 0.0
        mdi = 100.0 * sm_m / sm_tr if sm_tr > 0 else 0.0
        dx = 100.0 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0 else 0.0
        dx_list.append(dx)
        if len(dx_list) == period:
            adx[i] = sum(dx_list) / period
        elif len(dx_list) > period:
            adx[i] = (adx[i - 1] * (period - 1) + dx) / period
    return adx


def find_4h_equal_high_or_swing(bars4: List[list], end_idx: int, lookback: int = 30) -> Optional[Tuple[float, str]]:
    """Detect strict M-top equal high or prominent untouched swing high within [end_idx - lookback, end_idx - 1]."""
    start = max(2, end_idx - lookback)
    if end_idx - start < 10:
        return None
    swings = []
    for i in range(start + 2, end_idx - 2):
        h = bars4[i][2]
        if h >= bars4[i - 1][2] and h >= bars4[i - 2][2] and h >= bars4[i + 1][2] and h >= bars4[i + 2][2]:
            swings.append((i, h))
    if not swings:
        return None

    best_m = None
    for a in range(len(swings)):
        for b in range(a + 1, len(swings)):
            i1, h1 = swings[a]
            i2, h2 = swings[b]
            if i2 - i1 < 3:
                continue
            avg_h = 0.5 * (h1 + h2)
            if abs(h1 - h2) / avg_h > 0.005:
                continue
            valley = min(bars4[k][3] for k in range(i1 + 1, i2))
            if (avg_h - valley) / avg_h < 0.012:
                continue
            between_max = max(bars4[k][2] for k in range(i1 + 1, i2))
            if between_max > avg_h * 1.005:
                continue
            after_max = max(bars4[k][2] for k in range(i2 + 1, end_idx)) if i2 + 1 < end_idx else 0.0
            if after_max > avg_h * 1.006:
                continue
            best_m = (max(h1, h2), "M_TOP")
    if best_m:
        return best_m

    top_i, top_h = max(swings, key=lambda x: x[1])
    if end_idx - top_i >= 4:
        return (top_h, "SWING_HIGH")
    return None


def compute_4h_liquidity_radar(
    bars4: List[List[float]],
    current_px: float,
    vp_bars: int = 84,
    pool_bars: int = 120,
) -> Dict[str, Any]:
    """
    Pure informational 4H Liquidity Radar calibrated for Silver price granularity:
      - Rolling 14-day (84 x 4H) Volume Profile: POC, VAH, VAL (70% Value Area)
      - Rolling 20-day (120 x 4H) unswept swing high/low Stop-Loss Liquidity Pools (BSL / SSL)
    """
    n = len(bars4)
    if n < 10 or current_px <= 0:
        return {}

    dec = 3 if current_px < 1000 else 2
    w_start = max(0, n - vp_bars)
    bin_sz = max(current_px * 0.0015, 0.01)
    bins: Dict[int, float] = {}
    for j in range(w_start, n):
        jb = bars4[j]
        lo_b = int(jb[3] / bin_sz)
        hi_b = int(jb[2] / bin_sz)
        span = max(1, hi_b - lo_b + 1)
        v_each = jb[5] / span
        for bn in range(lo_b, hi_b + 1):
            bins[bn] = bins.get(bn, 0.0) + v_each

    poc = vah = val = 0.0
    if bins:
        poc_b = max(bins.items(), key=lambda x: x[1])[0]
        tot_v = sum(bins.values())
        target_v = tot_v * 0.70
        acc_v = bins[poc_b]
        lo_k = hi_k = poc_b
        min_k, max_k = min(bins.keys()), max(bins.keys())
        while acc_v < target_v and (lo_k > min_k or hi_k < max_k):
            v_up = bins.get(hi_k + 1, 0.0) if hi_k < max_k else -1.0
            v_dn = bins.get(lo_k - 1, 0.0) if lo_k > min_k else -1.0
            if v_up >= v_dn and hi_k < max_k:
                hi_k += 1
                acc_v += bins.get(hi_k, 0.0)
            elif lo_k > min_k:
                lo_k -= 1
                acc_v += bins.get(lo_k, 0.0)
            else:
                break
        poc = round((poc_b + 0.5) * bin_sz, dec)
        vah = round((hi_k + 0.5) * bin_sz, dec)
        val = round((lo_k + 0.5) * bin_sz, dec)

    p_start = max(2, n - pool_bars)
    unswept_hi: List[Tuple[float, float]] = []
    unswept_lo: List[Tuple[float, float]] = []
    for p in range(p_start, n - 2):
        hp = bars4[p][2]
        lp = bars4[p][3]
        if all(hp >= bars4[j][2] for j in (p - 2, p - 1, p + 1, p + 2)):
            later_hi = max(bars4[k][2] for k in range(p + 1, n))
            if hp > max(later_hi, current_px):
                unswept_hi.append((hp, bars4[p][5]))
        if all(lp <= bars4[j][3] for j in (p - 2, p - 1, p + 1, p + 2)):
            later_lo = min(bars4[k][3] for k in range(p + 1, n))
            if lp < min(later_lo, current_px):
                unswept_lo.append((lp, bars4[p][5]))

    step = max(current_px * 0.003, 0.02)

    def _cluster(pts: List[Tuple[float, float]], ascending: bool) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        if not pts:
            return None, None
        grouped: Dict[int, List[Tuple[float, float]]] = {}
        for px, vol in pts:
            k = int(px / step)
            grouped.setdefault(k, []).append((px, vol))
        clusters = []
        for items in grouped.values():
            avg_px = round(sum(x[0] for x in items) / len(items), dec)
            cnt = len(items)
            tot_vol = sum(x[1] for x in items)
            dist_pct = round((avg_px - current_px) / current_px * 100.0, 2)
            clusters.append({"price": avg_px, "touches": cnt, "score": cnt * 1e6 + tot_vol, "dist_pct": dist_pct})
        by_dist = sorted(clusters, key=lambda x: x["price"], reverse=(not ascending))
        by_heat = sorted(clusters, key=lambda x: x["score"], reverse=True)
        near = by_dist[0]
        heaviest = by_heat[0]
        return (
            {"price": near["price"], "touches": near["touches"], "dist_pct": near["dist_pct"]},
            {"price": heaviest["price"], "touches": heaviest["touches"], "dist_pct": heaviest["dist_pct"]},
        )

    bsl_near, bsl_max = _cluster(unswept_hi, ascending=True)
    ssl_near, ssl_max = _cluster(unswept_lo, ascending=False)

    zone = "價值區內"
    if vah > 0 and current_px > vah:
        zone = "VAH上方(強勢區)"
    elif val > 0 and current_px < val:
        zone = "VAL下方(弱勢區)"
    elif poc > 0:
        zone = "VA內偏強(POC上)" if current_px >= poc else "VA內偏弱(POC下)"

    return {
        "poc": poc,
        "vah": vah,
        "val": val,
        "zone": zone,
        "bsl_near": bsl_near,
        "bsl_max": bsl_max,
        "ssl_near": ssl_near,
        "ssl_max": ssl_max,
    }


def precompute_symbol_context(
    raw_sym: Dict[str, Any],
    cfg_engines: Dict[str, Any],
    cfg_account: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Precompute all 15m/1H/4H/1D indicators strictly from closed candles."""
    k15 = raw_sym["15m"]
    k1h = raw_sym.get("1h", [])
    k4h = raw_sym["4h"]
    k1d = raw_sym["1d"]
    k_idx1h = raw_sym.get("index_1h", [])
    fr_list = raw_sym.get("funding", [])

    e2_cfg = cfg_engines["E2"]
    e1b_cfg = cfg_engines["E1b"]
    e4_cfg = cfg_engines["E4"]
    e5_cfg = cfg_engines.get("E5", {})
    bs_cfg = (cfg_account or {}).get("bull_short_shield", {})
    bls_cfg = (cfg_account or {}).get("bear_long_shield", {})
    clx_cfg = (cfg_account or {}).get("short_climax_tp", {})
    shield_1d_p = int(bs_cfg.get("ema1d_period", bls_cfg.get("ema1d_period", 50)))
    vol_ma_p = max(1, int(clx_cfg.get("vol_ma_bars", 20)))

    c4h = [b[4] for b in k4h]
    c1d = [b[4] for b in k1d]

    funding_map: Dict[int, float] = {}
    for x in fr_list:
        ts = int(x["fundingTime"])
        ts_round = int(round(ts / BAR_15M_MS)) * BAR_15M_MS
        funding_map[ts_round] = float(x["fundingRate"])
    funding_ts_sorted = sorted(funding_map.keys())

    vol4h_ma20: List[float] = []
    v_sum = 0.0
    for idx_v, b4 in enumerate(k4h):
        v_sum += b4[5]
        if idx_v >= vol_ma_p:
            v_sum -= k4h[idx_v - vol_ma_p][5]
        vol4h_ma20.append(v_sum / min(idx_v + 1, vol_ma_p))

    idx1h_close = [
        int(b[6]) if len(b) > 6 else (int(b[0]) + BAR_1H_MS - 1)
        for b in k_idx1h
    ]

    return {
        "source": raw_sym.get("source", "bitget"),
        "index_source": raw_sym.get("index_source", ""),
        "15m": k15,
        "1h": k1h,
        "4h": k4h,
        "1d": k1d,
        "index_1h": k_idx1h,
        "1h_close": [b[6] for b in k1h],
        "4h_close": [b[6] for b in k4h],
        "1d_close": [b[6] for b in k1d],
        "index_1h_close": idx1h_close,
        "funding_map": funding_map,
        "funding_ts_sorted": funding_ts_sorted,
        "ema4h_mid": compute_ema(c4h, int(e1b_cfg.get("kc_ema_period", 20))),
        "ema4h_e5_fast": compute_ema(c4h, int(e5_cfg.get("ema_fast_period", 20))),
        "ema4h_50": compute_ema(c4h, int(e5_cfg.get("ema_mid_period", 50))),
        "ema4h_e2_macro": compute_ema(c4h, int(e2_cfg.get("macro_ema_period", 100))),
        "ema4h_e1b_macro": compute_ema(c4h, int(e1b_cfg.get("macro_ema_period", 200))),
        "ema4h_e5_macro": compute_ema(c4h, int(e5_cfg.get("macro_ema_period", 200))),
        "atr4h": compute_atr(k4h, int(e1b_cfg.get("kc_atr_period", 14))),
        "adx4h": compute_adx(k4h, 14),
        "vol4h_ma20": vol4h_ma20,
        "ema1d_fast": compute_ema(c1d, int(e4_cfg.get("ema_fast", 10))),
        "ema1d_slow": compute_ema(c1d, int(e4_cfg.get("ema_slow", 30))),
        "ema1d_shield": compute_ema(c1d, shield_1d_p),
        "atr1d": compute_atr(k1d, 14),
        "adx1d": compute_adx(k1d, 14),
    }


def _closed_idx(close_times: List[int], ref_ts: int) -> int:
    """Return index of most recently closed HTF bar with close_time < ref_ts."""
    return bisect.bisect_left(close_times, ref_ts) - 1


def _recent_funding_avg(ctx: Dict[str, Any], ref_ts: int, lookback_records: int = 3) -> float:
    ts_list = ctx.get("funding_ts_sorted", [])
    if not ts_list:
        return 0.0
    end_i = bisect.bisect_right(ts_list, ref_ts)
    start_i = max(0, end_i - lookback_records)
    if end_i <= start_i:
        return 0.0
    vals = [ctx["funding_map"][ts_list[k]] for k in range(start_i, end_i)]
    return sum(vals) / len(vals)


class PaperBotEngine:
    def __init__(self, config: Dict[str, Any], data_dir: Path):
        self.cfg = config
        self.acc = config["account"]
        self.eng_cfg = config["engines"]
        self.news_cfg = config.get("news_guard", {})
        self.staged_cfg = self.acc.get("staged_entry", {})
        self.risk_scale = max(0.1, float(self.acc.get("risk_scale", 1.0)))
        self.symbols: List[str] = list(config["symbols"])
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.trades_csv = self.data_dir / "trades.csv"
        self.state = self._load_or_init_state()

    def _default_state(self) -> Dict[str, Any]:
        init_eq = float(self.acc.get("initial_equity_usdt", 1000.0))
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        return {
            "strategy_name": self.cfg.get("strategy_name", "XAG-5S-Silver"),
            "version": self.cfg.get("version", "1.0.0"),
            "created_ts": now_ms,
            "initial_equity": init_eq,
            "equity": init_eq,
            "peak_equity": init_eq,
            "max_dd_pct": 0.0,
            "dd_throttle_scale": 1.0,
            "total_trades": 0,
            "total_wins": 0,
            "total_losses": 0,
            "gross_win": 0.0,
            "gross_loss": 0.0,
            "total_fees": 0.0,
            "total_funding": 0.0,
            "t2_fills": 0,
            "t2_cancels": 0,
            "engine_stats": {
                e: {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "fees": 0.0, "funding": 0.0}
                for e in ENGINE_ORDER
            },
            "cur_utc_day": "",
            "day_start_equity": init_eq,
            "day_pnl": 0.0,
            "day_halted": False,
            "cur_tw_day": "",
            "days_completed": 0,
            "paper_completed": False,
            "last_daily_report_tw_day": "",
            "last_heartbeat_ts": now_ms,
            "last_processed_15m_ts": {sym: 0 for sym in self.symbols},
            "last_htf_ts": {sym: {"1h": 0, "4h": 0, "1d": 0} for sym in self.symbols},
            "settled_funding_ts": {sym: 0 for sym in self.symbols},
            "cooldowns": {},    # key "SYM:ENG" -> ts_ms
            "positions": {},    # key "SYM:ENG" -> pos dict
            "pending_t2": {},   # key "SYM:ENG" -> resting Maker T2 dip limit order
            "last_snapshot": {},
        }

    def _load_or_init_state(self) -> Dict[str, Any]:
        if self.state_path.exists():
            with self.state_path.open("r", encoding="utf-8") as f:
                st = json.load(f)
            st["strategy_name"] = self.cfg.get("strategy_name", st.get("strategy_name", "XAG-5S-Silver"))
            st["version"] = self.cfg.get("version", st.get("version", "1.0.0"))
            st.setdefault("dd_throttle_scale", 1.0)
            st.setdefault("pending_t2", {})
            st.setdefault("t2_fills", 0)
            st.setdefault("t2_cancels", 0)
            for sym in self.symbols:
                st.setdefault("last_processed_15m_ts", {}).setdefault(sym, 0)
                st.setdefault("last_htf_ts", {}).setdefault(sym, {"1h": 0, "4h": 0, "1d": 0})
                st.setdefault("settled_funding_ts", {}).setdefault(sym, 0)
            for e in ENGINE_ORDER:
                st.setdefault("engine_stats", {}).setdefault(
                    e, {"trades": 0, "wins": 0, "losses": 0, "net_pnl": 0.0, "fees": 0.0, "funding": 0.0}
                )
            if st.get("paper_completed"):
                end_d = str(self.acc.get("paper_end_date_tw", "")).strip()
                cur_d = str(st.get("cur_tw_day", "")).strip()
                p_days = int(self.acc.get("paper_days", 30))
                done_d = int(st.get("days_completed", 0))
                if end_d:
                    if not cur_d or cur_d <= end_d:
                        st["paper_completed"] = False
                elif p_days <= 0 or done_d < p_days:
                    st["paper_completed"] = False
            return st
        st = self._default_state()
        self.save_state(st)
        return st

    def paper_progress_label(self, short: bool = False) -> str:
        st = self.state
        done_d = int(st.get("days_completed", 0))
        end_d = str(self.acc.get("paper_end_date_tw", "")).strip()
        p_days = int(self.acc.get("paper_days", 30))
        completed = bool(st.get("paper_completed"))

        if end_d:
            if completed:
                return f"已結案（至 {end_d}）" if short else f"已完成 {done_d} 天（已於 {end_d} 結案，停開新單）"
            cur_d = str(st.get("cur_tw_day", "")).strip() or datetime.now(TZ_TW).strftime("%Y-%m-%d")
            rem_txt = ""
            try:
                rem = max(0, (date.fromisoformat(end_d) - date.fromisoformat(cur_d)).days)
                rem_txt = f"，剩 {rem} 天"
            except ValueError:
                pass
            if short:
                return f"第 {done_d} 天｜至 {end_d}"
            return f"已運行 {done_d} 天｜至 {end_d}（含當日{rem_txt}）"

        if p_days > 0:
            if short:
                return f"第 {done_d}/{p_days} 天"
            return f"已完成 {done_d} / {p_days} 天" + ("（已結案，停開新單）" if completed else "")
        return f"第 {done_d} 天（無期限）" if short else f"已運行 {done_d} 天（無期限）"

    def reset_state(self) -> None:
        self.state = self._default_state()
        if self.trades_csv.exists():
            self.trades_csv.unlink()
        self.save_state()

    def save_state(self, st: Optional[Dict[str, Any]] = None) -> None:
        data = st if st is not None else self.state
        tmp = self.state_path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.state_path)

    def _append_trade_csv(self, row: Dict[str, Any]) -> None:
        exists = self.trades_csv.exists()
        cols = [
            "exit_time_tw", "entry_time_tw", "symbol", "engine", "side",
            "entry_px", "exit_px", "init_qty", "risk_u", "t2_filled",
            "gross_pnl", "fees", "funding", "net_pnl", "r_mult", "reason", "equity_after",
        ]
        with self.trades_csv.open("a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            if not exists:
                w.writeheader()
            w.writerow({k: row.get(k, "") for k in cols})

    def current_pf(self) -> float:
        gl = float(self.state.get("gross_loss", 0.0))
        gw = float(self.state.get("gross_win", 0.0))
        if gl <= 0:
            return 99.99 if gw > 0 else 0.0
        return gw / gl

    def unrealized_pnl(self, mark_prices: Dict[str, float]) -> float:
        tot = 0.0
        for pos in self.state["positions"].values():
            px = mark_prices.get(pos["symbol"], pos["entry_px"])
            if pos["side"] == "LONG":
                tot += (px - pos["entry_px"]) * pos["qty"]
            else:
                tot += (pos["entry_px"] - px) * pos["qty"]
        return tot

    def current_leverage(self, add_side: str = "", add_notional: float = 0.0) -> Tuple[float, float]:
        ln = sn = 0.0
        for p in self.state["positions"].values():
            nt = p["qty"] * p["entry_px"]
            if p["side"] == "LONG":
                ln += nt
            else:
                sn += nt
        if add_side == "LONG":
            ln += add_notional
        elif add_side == "SHORT":
            sn += add_notional
        ref = max(float(self.state["equity"]), 200.0)
        return abs(ln - sn) / ref, (ln + sn) / ref

    def same_dir_naked_risk(self, side: str) -> float:
        """Exact remaining downside-to-entry naked risk across open positions in `side`."""
        tot = 0.0
        for p in self.state["positions"].values():
            if p["side"] != side or p.get("tp1_hit", False):
                continue
            qty = float(p.get("qty", 0.0))
            entry = float(p.get("entry_px", 0.0))
            sl = float(p.get("sl", entry))
            if qty > 0 and entry > 0:
                rem = (entry - sl) * qty if side == "LONG" else (sl - entry) * qty
                tot += max(0.0, rem)
            else:
                tot += float(p.get("risk_u", 0.0))
        return tot

    def current_dd_throttle(self) -> float:
        dd_cfg = self.acc.get("dd_throttle", {})
        if not dd_cfg.get("enabled", False):
            return 1.0
        return float(self.state.get("dd_throttle_scale", 1.0))

    def _update_drawdown(self, mtm_equity: float) -> None:
        if mtm_equity > self.state["peak_equity"]:
            self.state["peak_equity"] = mtm_equity
        peak = float(self.state["peak_equity"])
        cur_dd = ((peak - mtm_equity) / peak * 100.0) if peak > 0 else 0.0
        if cur_dd > self.state["max_dd_pct"]:
            self.state["max_dd_pct"] = cur_dd

        dd_cfg = self.acc.get("dd_throttle", {})
        if dd_cfg.get("enabled", False):
            t1_dd = float(dd_cfg.get("tier1_dd_pct", 6.0))
            t1_sc = float(dd_cfg.get("tier1_scale", 0.65))
            t2_dd = float(dd_cfg.get("tier2_dd_pct", 10.0))
            t2_sc = float(dd_cfg.get("tier2_scale", 0.40))
            rec_dd = float(dd_cfg.get("recover_dd_pct", 3.0))
            cur_sc = float(self.state.get("dd_throttle_scale", 1.0))
            if cur_dd >= t2_dd:
                new_sc = min(cur_sc, t2_sc)
            elif cur_dd >= t1_dd:
                new_sc = min(cur_sc, t1_sc)
            elif cur_dd <= rec_dd:
                new_sc = 1.0
            else:
                new_sc = cur_sc
            self.state["dd_throttle_scale"] = new_sc
        else:
            self.state["dd_throttle_scale"] = 1.0

    def _funding_congestion_scale(self, ctx: Dict[str, Any], ref_ts: int, side: str) -> Tuple[float, str]:
        fc = self.acc.get("funding_congestion_guard", {})
        if not fc.get("enabled", True):
            return 1.0, ""
        avg_fr = _recent_funding_avg(ctx, ref_ts, int(fc.get("lookback_records", 3)))
        pay_rate = avg_fr if side == "LONG" else -avg_fr
        skip_th = float(fc.get("skip_entry_4h_rate", 0.0004))
        half_th = float(fc.get("half_size_4h_rate", 0.0002))
        if pay_rate >= skip_th:
            return 0.0, f"極端資金費({avg_fr*100:+.3f}%/4h)跳過"
        if pay_rate >= half_th:
            return 0.5, f" (高資金費{avg_fr*100:+.3f}%減半倉)"
        return 1.0, ""

    def _basis_guard_check(self, ctx: Dict[str, Any], ref_ts: int, px_now: float, side: str) -> Tuple[bool, str]:
        """v1.1.0: Blocks chasing when perp trades at extreme adverse basis vs international XAG/USD spot index.
        Gracefully degrades (allows trade) if index data is missing or stale beyond max_index_age_minutes."""
        bg = self.acc.get("basis_guard", {})
        if not bg.get("enabled", True) or px_now <= 0:
            return True, ""
        k_idx = ctx.get("index_1h") or []
        idx_closes = ctx.get("index_1h_close") or []
        if not k_idx or not idx_closes:
            return True, ""
        i_idx = _closed_idx(idx_closes, ref_ts)
        if i_idx < 0:
            return True, ""
        max_age_ms = int(float(bg.get("max_index_age_minutes", 120)) * 60 * 1000)
        age_ms = ref_ts - int(idx_closes[i_idx])
        if age_ms < 0 or age_ms > max_age_ms:
            return True, ""
        idx_px = float(k_idx[i_idx][4])
        if idx_px <= 0:
            return True, ""
        basis = (px_now - idx_px) / idx_px
        adverse = basis if side == "LONG" else -basis
        max_adv = float(bg.get("max_adverse_basis_pct", 0.005))
        if adverse >= max_adv:
            return False, f"極端不利基差({basis*100:+.2f}% vs 國際銀價{fmt_price(idx_px)})跳過追單"
        return True, ""

    def _macro_shield_scale(self, ctx: Dict[str, Any], idx1d: int, side: str) -> Tuple[float, str]:
        """Bidirectional 1D EMA50 macro shield: halves counter-trend entries in strong bull/bear markets."""
        if side == "SHORT":
            bs = self.acc.get("bull_short_shield", {})
            if bs.get("enabled", False):
                min_bars = int(bs.get("ema1d_period", 50))
                if idx1d >= min_bars and ctx.get("ema1d_shield") and ctx["1d"][idx1d][4] > ctx["ema1d_shield"][idx1d]:
                    sc = float(bs.get("short_size_scale", 0.5))
                    return sc, f" (1D>EMA{min_bars}牛市空單{sc:.1f}x)"
        elif side == "LONG":
            bls = self.acc.get("bear_long_shield", {})
            if bls.get("enabled", False):
                min_bars = int(bls.get("ema1d_period", 50))
                if idx1d >= min_bars and ctx.get("ema1d_shield") and ctx["1d"][idx1d][4] < ctx["ema1d_shield"][idx1d]:
                    sc = float(bls.get("long_size_scale", 0.5))
                    return sc, f" (1D<EMA{min_bars}熊市多單{sc:.1f}x)"
        return 1.0, ""

    def _cancel_pending_t2(
        self,
        key: str,
        reason: str,
        ts: int,
        events: Optional[List[Dict[str, Any]]] = None,
        emit_event: bool = False,
    ) -> None:
        pend = self.state.get("pending_t2", {}).pop(key, None)
        if pend is None:
            return
        self.state["t2_cancels"] = int(self.state.get("t2_cancels", 0)) + 1
        if emit_event and events is not None:
            events.append({
                "type": "T2_CANCEL",
                "ts": ts,
                "symbol": pend["symbol"],
                "engine": pend["engine"],
                "engine_label": self.eng_cfg[pend["engine"]].get("label", pend["engine"]),
                "side": pend["side"],
                "limit_px": pend["limit_px"],
                "reason": reason,
                "equity": self.state["equity"],
            })

    def _open_position(
        self,
        sym: str,
        eng: str,
        side: str,
        ts: int,
        raw_px: float,
        sl: float,
        tp1_r: Optional[float],
        tp1_frac: float,
        tp2_r: Optional[float],
        be_buf: float,
        risk_u: float,
        max_lev_single: float,
        trail_type: Optional[str] = None,
        trail_mult: float = 3.2,
        fixed_notional: Optional[float] = None,
        size_mult: float = 1.0,
        signal_note: str = "",
        events: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        key = f"{sym}:{eng}"
        if key in self.state["positions"] or self.state["day_halted"] or self.state["paper_completed"]:
            return False

        # Determine whether Staged Dip Entry (T1 market + T2 Maker limit) applies
        sc = self.staged_cfg
        use_staged = (
            bool(sc.get("enabled", False))
            and eng in set(sc.get("targets", ["E2", "E4", "E5"]))
            and side in set(sc.get("sides", ["LONG"]))
        )
        f1 = float(sc.get("tranche1_risk_ratio", 0.40)) if use_staged else 1.0
        f1 = min(max(f1, 0.1), 1.0)
        f2 = 1.0 - f1

        slip = float(self.acc.get("taker_slippage", 0.0002))
        taker_fee = float(self.acc.get("taker_fee", 0.0005))
        fill = raw_px * (1.0 + slip) if side == "LONG" else raw_px * (1.0 - slip)

        if side == "LONG" and sl >= fill:
            return False
        if side == "SHORT" and sl <= fill:
            return False
        sl_dist = abs(fill - sl)
        if sl_dist <= 0:
            return False

        tp1 = ((fill + tp1_r * sl_dist) if side == "LONG" else (fill - tp1_r * sl_dist)) if tp1_r is not None else None
        tp2 = ((fill + tp2_r * sl_dist) if side == "LONG" else (fill - tp2_r * sl_dist)) if tp2_r is not None else None

        dd_sc = self.current_dd_throttle()
        eff_mult_t1 = self.risk_scale * dd_sc * size_mult * f1
        if eff_mult_t1 <= 0:
            return False

        eq_ref = max(float(self.state["equity"]), 200.0)
        if fixed_notional is not None:
            notional = min(fixed_notional * dd_sc * size_mult * f1, eq_ref * max_lev_single)
            qty = notional / fill
        else:
            desired_risk = risk_u * eff_mult_t1
            qty = desired_risk / sl_dist
            notional = qty * fill
            cap = eq_ref * max_lev_single
            if notional > cap:
                notional = cap
                qty = notional / fill

        naked_cap = float(self.acc.get("max_same_dir_naked_risk_usdt", 0.0))
        actual_risk = qty * sl_dist
        if naked_cap > 0:
            used_naked = self.same_dir_naked_risk(side)
            headroom = naked_cap - used_naked
            if headroom <= 0:
                return False
            if actual_risk > headroom:
                if headroom < actual_risk * 0.30:
                    return False
                qty = headroom / sl_dist
                notional = qty * fill
                actual_risk = qty * sl_dist
                signal_note += f" (裸風險上限縮倉至{actual_risk:.1f}U)"

        max_net = float(self.acc.get("max_net_leverage", 3.5))
        max_gross = float(self.acc.get("max_gross_leverage", 5.5))
        n_lev, g_lev = self.current_leverage(side, notional)
        if n_lev > max_net or g_lev > max_gross:
            return False

        fee = notional * taker_fee
        self.state["equity"] -= fee
        self.state["day_pnl"] -= fee
        self.state["total_fees"] += fee
        self.state["engine_stats"][eng]["fees"] += fee

        # Schedule resting T2 dip Maker limit order if staged entry is active
        t2_info: Optional[Dict[str, Any]] = None
        if use_staged and f2 > 0.01:
            dip_frac = float(sc.get("dip_sl_fraction", 0.45))
            ttl_hrs = float(sc.get("ttl_hours", 48.0))
            lim_px = (fill - dip_frac * sl_dist) if side == "LONG" else (fill + dip_frac * sl_dist)
            dist2 = abs(lim_px - sl)
            if dist2 > 0:
                mode = str(sc.get("mode", "dip_eq_risk"))
                if mode == "dip_eq_qty":
                    qty2 = qty * (f2 / f1)
                else:
                    # Equal-risk allocation: risk2 = actual_risk * (f2 / f1), sharing same SL!
                    risk2 = actual_risk * (f2 / f1)
                    qty2 = risk2 / dist2
                max_add_nt = max(0.0, eq_ref * max_lev_single - notional)
                qty2 = min(qty2, max_add_nt / lim_px) if lim_px > 0 else 0.0
                if qty2 > 0:
                    t2_info = {
                        "symbol": sym,
                        "engine": eng,
                        "side": side,
                        "placed_ts": ts,
                        "expire_ts": ts + int(ttl_hrs * 3600 * 1000),
                        "limit_px": lim_px,
                        "qty2": qty2,
                        "risk2_u": qty2 * dist2,
                        "sl": sl,
                        "tp1_r": tp1_r,
                        "tp2_r": tp2_r,
                        "max_lev_single": max_lev_single,
                    }
                    self.state["pending_t2"][key] = t2_info
                    signal_note += f"｜兩段式T1({int(round(f1*100))}%)＋T2埋伏@{fmt_price(lim_px)}"

        pos = {
            "symbol": sym,
            "engine": eng,
            "side": side,
            "entry_ts": ts,
            "entry_px": fill,
            "qty": qty,
            "init_qty": qty,
            "sl": sl,
            "init_sl": sl,
            "tp1": tp1,
            "tp1_frac": tp1_frac,
            "tp1_hit": False,
            "tp2": tp2,
            "be_buffer": be_buf,
            "risk_u": actual_risk,
            "realized_gross": 0.0,
            "realized_fees": fee,
            "funding_paid": 0.0,
            "trail_type": trail_type,
            "trail_mult": trail_mult,
            "peak_px": fill,
            "climax_tp_done": False,
            "t2_filled": False,
            "signal_note": signal_note,
        }
        self.state["positions"][key] = pos

        if events is not None:
            events.append({
                "type": "OPEN",
                "ts": ts,
                "symbol": sym,
                "engine": eng,
                "engine_label": self.eng_cfg[eng].get("label", eng),
                "side": side,
                "entry_px": fill,
                "sl": sl,
                "sl_pct": sl_dist / fill * 100.0,
                "tp1": tp1,
                "tp2": tp2,
                "notional": notional,
                "lev": notional / eq_ref,
                "net_lev": n_lev,
                "risk_u": actual_risk,
                "dd_scale": dd_sc,
                "staged": bool(t2_info),
                "t1_pct": int(round(f1 * 100)),
                "t2_limit_px": t2_info["limit_px"] if t2_info else None,
                "t2_risk_u": t2_info["risk2_u"] if t2_info else 0.0,
                "t2_expire_ts": t2_info["expire_ts"] if t2_info else None,
                "signal_note": signal_note,
                "equity": self.state["equity"],
                "open_count": len(self.state["positions"]),
            })
        return True

    def _close_slice(
        self,
        key: str,
        frac: float,
        exit_px: float,
        is_maker: bool,
        reason: str,
        ts: int,
        events: Optional[List[Dict[str, Any]]] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        pos = self.state["positions"][key]
        close_qty = pos["qty"] * frac
        if close_qty <= 0:
            return

        slip = float(self.acc.get("taker_slippage", 0.0002))
        maker_fee = float(self.acc.get("maker_fee", 0.0002))
        taker_fee = float(self.acc.get("taker_fee", 0.0005))

        if not is_maker:
            fill = exit_px * (1.0 - slip) if pos["side"] == "LONG" else exit_px * (1.0 + slip)
            fee = fill * close_qty * taker_fee
        else:
            fill = exit_px
            fee = fill * close_qty * maker_fee

        gross = (fill - pos["entry_px"]) * close_qty if pos["side"] == "LONG" else (pos["entry_px"] - fill) * close_qty
        cash_delta = gross - fee

        pos["realized_gross"] += gross
        pos["realized_fees"] += fee
        pos["qty"] -= close_qty

        self.state["equity"] += cash_delta
        self.state["day_pnl"] += cash_delta
        self.state["total_fees"] += fee
        self.state["engine_stats"][pos["engine"]]["fees"] += fee

        if pos["qty"] <= 1e-12:
            # Position fully closed -> cancel any resting T2 immediately (zero zombie order!)
            self._cancel_pending_t2(key, f"T1平倉({reason})", ts, events=events, emit_event=False)
            net = pos["realized_gross"] - pos["realized_fees"] - pos["funding_paid"]
            r_mult = net / pos["risk_u"] if pos["risk_u"] > 0 else 0.0
            eng = pos["engine"]
            self.state["total_trades"] += 1
            es = self.state["engine_stats"][eng]
            es["trades"] += 1
            es["net_pnl"] += net
            if net > 0:
                self.state["total_wins"] += 1
                self.state["gross_win"] += net
                es["wins"] += 1
            else:
                self.state["total_losses"] += 1
                self.state["gross_loss"] += abs(net)
                es["losses"] += 1

            self._append_trade_csv({
                "exit_time_tw": fmt_tw(ts),
                "entry_time_tw": fmt_tw(pos["entry_ts"]),
                "symbol": pos["symbol"],
                "engine": eng,
                "side": pos["side"],
                "entry_px": f"{pos['entry_px']:.4f}",
                "exit_px": f"{fill:.4f}",
                "init_qty": f"{pos['init_qty']:.6f}",
                "risk_u": f"{pos['risk_u']:.2f}",
                "t2_filled": "Y" if pos.get("t2_filled") else "N",
                "gross_pnl": f"{pos['realized_gross']:.4f}",
                "fees": f"{pos['realized_fees']:.4f}",
                "funding": f"{pos['funding_paid']:.4f}",
                "net_pnl": f"{net:.4f}",
                "r_mult": f"{r_mult:.3f}",
                "reason": reason,
                "equity_after": f"{self.state['equity']:.2f}",
            })
            del self.state["positions"][key]

            if events is not None:
                events.append({
                    "type": "CLOSE",
                    "ts": ts,
                    "symbol": pos["symbol"],
                    "engine": eng,
                    "engine_label": self.eng_cfg[eng].get("label", eng),
                    "side": pos["side"],
                    "entry_px": pos["entry_px"],
                    "exit_px": fill,
                    "net_pnl": net,
                    "fees": pos["realized_fees"],
                    "funding": pos["funding_paid"],
                    "r_mult": r_mult,
                    "t2_filled": bool(pos.get("t2_filled")),
                    "reason": reason,
                    "equity": self.state["equity"],
                    "pf": self.current_pf(),
                })
        else:
            if events is not None:
                ev_type = "CLIMAX_PARTIAL_TP" if reason == "CLIMAX_TP" else "PARTIAL_TP1"
                events.append({
                    "type": ev_type,
                    "ts": ts,
                    "symbol": pos["symbol"],
                    "engine": pos["engine"],
                    "engine_label": self.eng_cfg[pos["engine"]].get("label", pos["engine"]),
                    "side": pos["side"],
                    "tp1_px": fill,
                    "close_ratio_pct": int(round(frac * 100)),
                    "rem_ratio_pct": int(round((1.0 - frac) * 100)),
                    "partial_net": cash_delta,
                    "new_sl": pos["sl"],
                    "equity": self.state["equity"],
                    "reason": reason,
                    "detail": detail,
                })

    def refresh_live_snapshot_readonly(
        self,
        raw_market: Dict[str, Dict[str, Any]],
        news_events: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        """Strictly read-only in-memory snapshot refresh for CLI reports (never writes state.json)."""
        news_events = news_events or []
        for sym in self.symbols:
            if sym not in raw_market:
                continue
            ctx = precompute_symbol_context(raw_market[sym], self.eng_cfg, self.acc)
            if len(ctx["15m"]) >= 5:
                self._record_snapshot(sym, ctx, news_events)

    def process_live_market(
        self,
        raw_market: Dict[str, Dict[str, Any]],
        news_events: Optional[List[Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        events: List[Dict[str, Any]] = []
        mark_prices: Dict[str, float] = {}
        news_events = news_events or []

        for sym in self.symbols:
            if sym not in raw_market:
                continue
            ctx = precompute_symbol_context(raw_market[sym], self.eng_cfg, self.acc)
            k15 = ctx["15m"]
            if len(k15) < 5:
                continue
            mark_prices[sym] = k15[-1][4]

            self._record_snapshot(sym, ctx, news_events)

            last_ts = int(self.state["last_processed_15m_ts"].get(sym, 0))
            if last_ts == 0:
                anchor = k15[-1][0]
                anchor_end = anchor + BAR_15M_MS
                self.state["last_processed_15m_ts"][sym] = anchor
                idx1 = _closed_idx(ctx["1h_close"], anchor_end)
                idx4 = _closed_idx(ctx["4h_close"], anchor_end)
                idx1d = _closed_idx(ctx["1d_close"], anchor_end)
                self.state["last_htf_ts"][sym] = {
                    "1h": ctx["1h"][idx1][0] if idx1 >= 0 else 0,
                    "4h": ctx["4h"][idx4][0] if idx4 >= 0 else 0,
                    "1d": ctx["1d"][idx1d][0] if idx1d >= 0 else 0,
                }
                self.state["settled_funding_ts"][sym] = anchor_end
                if not self.state["cur_utc_day"]:
                    self.state["cur_utc_day"] = utc_date_str(anchor_end)
                    self.state["cur_tw_day"] = tw_date_str(anchor_end)
                continue

            for i in range(len(k15)):
                if k15[i][0] <= last_ts:
                    continue
                self._step_15m_bar(sym, ctx, i, events, news_events=news_events)
                self.state["last_processed_15m_ts"][sym] = k15[i][0]

        if mark_prices:
            mtm = self.state["equity"] + self.unrealized_pnl(mark_prices)
            self._update_drawdown(mtm)

        self.save_state()
        return events

    def _record_snapshot(
        self,
        sym: str,
        ctx: Dict[str, Any],
        news_events: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        k15 = ctx["15m"]
        k4h = ctx["4h"]
        k1d = ctx["1d"]
        last_fr = 0.0
        if ctx["funding_ts_sorted"]:
            last_fr = ctx["funding_map"][ctx["funding_ts_sorted"][-1]]
        now_bar_ts = k15[-1][0] + BAR_15M_MS
        active_news = None
        next_news = None
        if self.news_cfg.get("enabled", True) and news_events:
            active_news, next_news = check_news_blackout(
                now_bar_ts,
                news_events,
                int(self.news_cfg.get("before_minutes", 180)),
                int(self.news_cfg.get("after_minutes", 30)),
            )
        wk_start = int(self.acc.get("weekend_start_utc_hour", 21))
        wk_end = int(self.acc.get("weekend_end_utc_hour", 23))
        bs_cfg = self.acc.get("bull_short_shield", {})
        bls_cfg = self.acc.get("bear_long_shield", {})
        bull_1d_above = bool(k1d and ctx.get("ema1d_shield") and k1d[-1][4] > ctx["ema1d_shield"][-1])
        bear_1d_below = bool(k1d and ctx.get("ema1d_shield") and k1d[-1][4] < ctx["ema1d_shield"][-1])
        e5_armed = bool(
            k4h and k1d and bull_1d_above
            and ctx["ema1d_fast"][-1] > ctx["ema1d_slow"][-1]
            and ctx["ema4h_e5_fast"][-1] > ctx["ema4h_50"][-1] > ctx["ema4h_e5_macro"][-1]
        )
        intl_index_px = None
        intl_basis_pct = None
        k_idx1h = ctx.get("index_1h") or []
        idx_closes = ctx.get("index_1h_close") or []
        max_age_ms = int(float(self.acc.get("basis_guard", {}).get("max_index_age_minutes", 120)) * 60 * 1000)
        if k_idx1h and idx_closes and k15:
            last_idx_close = int(idx_closes[-1])
            if abs(now_bar_ts - last_idx_close) <= max_age_ms and float(k_idx1h[-1][4]) > 0:
                intl_index_px = float(k_idx1h[-1][4])
                intl_basis_pct = round((float(k15[-1][4]) - intl_index_px) / intl_index_px * 100.0, 4)

        self.state["last_snapshot"][sym] = {
            "source": ctx.get("source", "bitget"),
            "index_source": ctx.get("index_source", ""),
            "ts": k15[-1][0],
            "price": k15[-1][4],
            "intl_index_px": intl_index_px,
            "intl_basis_pct": intl_basis_pct,
            "adx4h": round(ctx["adx4h"][-1], 2) if ctx["adx4h"] else 0.0,
            "atr4h_pct": round(ctx["atr4h"][-1] / k4h[-1][4] * 100.0, 3) if k4h else 0.0,
            "adx1d": round(ctx["adx1d"][-1], 2) if ctx["adx1d"] else 0.0,
            "ema1d_trend": "LONG" if (k1d and ctx["ema1d_fast"][-1] > ctx["ema1d_slow"][-1]) else "SHORT",
            "e3_below_ema200": bool(k4h and k4h[-1][4] < ctx["ema4h_e1b_macro"][-1]),
            "e5_bull_armed": e5_armed,
            "bull_short_shield_active": bool(bs_cfg.get("enabled", False) and bull_1d_above),
            "bear_long_shield_active": bool(bls_cfg.get("enabled", False) and bear_1d_below),
            "last_funding_4h_pct": round(last_fr * 100.0, 4),
            "weekend_guard": is_weekend_utc(now_bar_ts, wk_start, wk_end),
            "news_blackout": active_news,
            "next_news": next_news,
            "liquidity": compute_4h_liquidity_radar(k4h, k15[-1][4]),
        }

    def _step_15m_bar(
        self,
        sym: str,
        ctx: Dict[str, Any],
        i15: int,
        events: List[Dict[str, Any]],
        track_days: bool = True,
        news_events: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        bar = ctx["15m"][i15]
        ts, o, h, l, c, _, _ = bar
        bar_end_ts = ts + BAR_15M_MS

        # 0. Day rollovers
        u_day = utc_date_str(bar_end_ts)
        if self.state["cur_utc_day"] != u_day:
            self.state["cur_utc_day"] = u_day
            self.state["day_start_equity"] = self.state["equity"]
            self.state["day_pnl"] = 0.0
            self.state["day_halted"] = False

        if track_days:
            t_day = tw_date_str(bar_end_ts)
            if not self.state["cur_tw_day"]:
                self.state["cur_tw_day"] = t_day
            elif self.state["cur_tw_day"] != t_day:
                self.state["cur_tw_day"] = t_day
                self.state["days_completed"] = int(self.state.get("days_completed", 0)) + 1
                end_d = str(self.acc.get("paper_end_date_tw", "")).strip()
                p_days = int(self.acc.get("paper_days", 30))
                done_now = (t_day > end_d) if end_d else (p_days > 0 and self.state["days_completed"] >= p_days)
                if done_now and not self.state["paper_completed"]:
                    self.state["paper_completed"] = True
                    # Cancel all pending T2 orders upon paper completion
                    for pkey in list(self.state["pending_t2"].keys()):
                        self._cancel_pending_t2(pkey, "紙上模擬到期結案", bar_end_ts, events=events, emit_event=False)
                    events.append({
                        "type": "PAPER_COMPLETED",
                        "ts": bar_end_ts,
                        "days_completed": self.state["days_completed"],
                        "paper_days": p_days,
                        "paper_end_date_tw": end_d,
                        "equity": self.state["equity"],
                    })

        # 1. Range-based 4H funding settlement (last_settled < f_ts <= bar_end_ts)
        last_settled = int(self.state["settled_funding_ts"].get(sym, 0))
        f_list = ctx.get("funding_ts_sorted", [])
        if f_list:
            start_fi = bisect.bisect_right(f_list, last_settled)
            end_fi = bisect.bisect_right(f_list, bar_end_ts)
            for fi in range(start_fi, end_fi):
                f_ts = f_list[fi]
                fr = ctx["funding_map"][f_ts]
                ref_px = o if f_ts <= ts else c
                for key, pos in self.state["positions"].items():
                    if pos["symbol"] != sym or int(pos["entry_ts"]) >= f_ts:
                        continue
                    pay = pos["qty"] * ref_px * fr * (1.0 if pos["side"] == "LONG" else -1.0)
                    pos["funding_paid"] += pay
                    self.state["equity"] -= pay
                    self.state["day_pnl"] -= pay
                    self.state["total_funding"] += pay
                    self.state["engine_stats"][pos["engine"]]["funding"] += pay
                last_settled = max(last_settled, f_ts)
            self.state["settled_funding_ts"][sym] = last_settled

        # 1.5. Evaluate resting T2 Maker Dip Limit orders strictly on bars AFTER placement
        # Strict invariants:
        #   - Cancel immediately if T1 closed, T1 already hit TP1, TTL expired, or day halted.
        #   - If T2 fills on this bar, temporarily hold TP1/TP2 until next bar (zero free same-bar TP!),
        #     while STILL allowing Step 2 to evaluate SL on this bar (conservative SL-first!).
        t2_filled_saved_tps: Dict[str, Tuple[Optional[float], Optional[float]]] = {}
        cancel_on_tp1 = bool(self.staged_cfg.get("cancel_on_tp1", True))
        for key in list(self.state.get("pending_t2", {}).keys()):
            pend = self.state["pending_t2"][key]
            if pend["symbol"] != sym:
                continue
            if key not in self.state["positions"]:
                self._cancel_pending_t2(key, "母單已平倉", bar_end_ts, events=events, emit_event=False)
                continue
            pos = self.state["positions"][key]
            if self.state["day_halted"] or self.state["paper_completed"]:
                self._cancel_pending_t2(key, "當日熔斷／停開新單", bar_end_ts, events=events, emit_event=True)
                continue
            if cancel_on_tp1 and pos.get("tp1_hit", False):
                self._cancel_pending_t2(key, "T1 已達 TP1 自動撤單", bar_end_ts, events=events, emit_event=True)
                continue
            if ts > int(pend["expire_ts"]):
                self._cancel_pending_t2(key, "逾 48H 有效期自動撤單", bar_end_ts, events=events, emit_event=False)
                continue
            # Strictly require bar_open_ts >= placed_ts (zero same-bar look-ahead!)
            if int(pend["placed_ts"]) > ts:
                continue

            lim = float(pend["limit_px"])
            filled = (l <= lim) if pend["side"] == "LONG" else (h >= lim)
            if filled:
                fill2 = min(o, lim) if pend["side"] == "LONG" else max(o, lim)
                qty2 = float(pend["qty2"])
                dist2 = abs(fill2 - float(pos["sl"]))

                # Respect hard portfolio leverage & naked risk caps at fill time
                naked_cap = float(self.acc.get("max_same_dir_naked_risk_usdt", 0.0))
                if naked_cap > 0 and dist2 > 0:
                    used_naked = self.same_dir_naked_risk(pend["side"])
                    headroom = max(0.0, naked_cap - used_naked)
                    if qty2 * dist2 > headroom:
                        qty2 = headroom / dist2 if headroom >= qty2 * dist2 * 0.30 else 0.0

                notional2 = qty2 * fill2
                n_lev, g_lev = self.current_leverage(pend["side"], notional2)
                max_net = float(self.acc.get("max_net_leverage", 3.5))
                max_gross = float(self.acc.get("max_gross_leverage", 5.5))

                if qty2 > 0 and n_lev <= max_net and g_lev <= max_gross:
                    maker_fee = float(self.acc.get("maker_fee", 0.0002))
                    fee2 = notional2 * maker_fee
                    self.state["equity"] -= fee2
                    self.state["day_pnl"] -= fee2
                    self.state["total_fees"] += fee2
                    self.state["engine_stats"][pend["engine"]]["fees"] += fee2

                    old_q = float(pos["qty"])
                    old_entry = float(pos["entry_px"])
                    new_q = old_q + qty2
                    new_avg = (old_entry * old_q + fill2 * qty2) / new_q
                    pos["entry_px"] = new_avg
                    pos["qty"] = new_q
                    pos["init_qty"] = new_q
                    pos["realized_fees"] += fee2
                    pos["t2_filled"] = True
                    new_sl_dist = abs(new_avg - float(pos["sl"]))
                    pos["risk_u"] = new_q * new_sl_dist

                    tp1_r = pend.get("tp1_r")
                    tp2_r = pend.get("tp2_r")
                    new_tp1 = (
                        (new_avg + float(tp1_r) * new_sl_dist) if pend["side"] == "LONG" else (new_avg - float(tp1_r) * new_sl_dist)
                    ) if tp1_r is not None else None
                    new_tp2 = (
                        (new_avg + float(tp2_r) * new_sl_dist) if pend["side"] == "LONG" else (new_avg - float(tp2_r) * new_sl_dist)
                    ) if tp2_r is not None else None

                    # Zero free same-bar TP on T2 fill bar; restored after Step 2!
                    t2_filled_saved_tps[key] = (new_tp1, new_tp2)
                    pos["tp1"] = None
                    pos["tp2"] = None
                    self.state["t2_fills"] = int(self.state.get("t2_fills", 0)) + 1

                    events.append({
                        "type": "T2_FILL",
                        "ts": bar_end_ts,
                        "symbol": sym,
                        "engine": pend["engine"],
                        "engine_label": self.eng_cfg[pend["engine"]].get("label", pend["engine"]),
                        "side": pend["side"],
                        "fill2_px": fill2,
                        "old_entry_px": old_entry,
                        "new_avg_px": new_avg,
                        "sl": pos["sl"],
                        "new_tp1": new_tp1,
                        "total_risk_u": pos["risk_u"],
                        "notional2": notional2,
                        "net_lev": n_lev,
                        "equity": self.state["equity"],
                    })
                    del self.state["pending_t2"][key]
                else:
                    self._cancel_pending_t2(key, "風控上限略過T2補倉", bar_end_ts, events=events, emit_event=False)

        # 2. Manage open positions intrabar on [ts..bar_end_ts] (conservative SL first!)
        for key in list(self.state["positions"].keys()):
            pos = self.state["positions"][key]
            if pos["symbol"] != sym:
                continue
            pos["peak_px"] = max(pos["peak_px"], h) if pos["side"] == "LONG" else min(pos["peak_px"], l)

            sl_hit = (l <= pos["sl"]) if pos["side"] == "LONG" else (h >= pos["sl"])
            if sl_hit:
                ep = min(o, pos["sl"]) if pos["side"] == "LONG" else max(o, pos["sl"])
                reason = "SL" if not pos["tp1_hit"] else "TRAIL_BE"
                self._close_slice(key, 1.0, ep, False, reason, bar_end_ts, events)
                cd_bars = int(self.eng_cfg[pos["engine"]].get("cooldown_15m_bars", 16))
                self.state["cooldowns"][key] = bar_end_ts + cd_bars * BAR_15M_MS
                continue

            if pos["tp1"] is not None and not pos["tp1_hit"]:
                tp1_hit = (h > pos["tp1"]) if pos["side"] == "LONG" else (l < pos["tp1"])
                if tp1_hit:
                    be_buf = float(pos["be_buffer"])
                    if pos["side"] == "LONG":
                        pos["sl"] = max(pos["sl"], pos["entry_px"] * (1.0 + be_buf))
                    else:
                        pos["sl"] = min(pos["sl"], pos["entry_px"] * (1.0 - be_buf))
                    pos["tp1_hit"] = True
                    # Explicit user rule: reaching TP1 permanently cancels resting T2 order!
                    if cancel_on_tp1 and key in self.state.get("pending_t2", {}):
                        self._cancel_pending_t2(key, "達 TP1 自動撤銷 T2 掛單", bar_end_ts, events=events, emit_event=True)
                    self._close_slice(key, float(pos["tp1_frac"]), float(pos["tp1"]), True, "TP1", bar_end_ts, events)

            if key in self.state["positions"] and pos["tp2"] is not None:
                tp2_hit = (h > pos["tp2"]) if pos["side"] == "LONG" else (l < pos["tp2"])
                if tp2_hit:
                    self._close_slice(key, 1.0, float(pos["tp2"]), True, "TP2", bar_end_ts, events)
                    continue

        # Restore recalculated TP1/TP2 for any position whose T2 filled on this bar (if still open)
        for key, (new_tp1, new_tp2) in t2_filled_saved_tps.items():
            if key in self.state["positions"]:
                self.state["positions"][key]["tp1"] = new_tp1
                self.state["positions"][key]["tp2"] = new_tp2

        # 3. Check daily circuit breaker (EXPLICIT hard cap, decoupled from risk_scale)
        unrl = self.unrealized_pnl({sym: c})
        mtm = self.state["equity"] + unrl
        self._update_drawdown(mtm)
        daily_stop = float(self.acc.get("daily_stop_loss_pct", 0.06))
        day_start = max(float(self.state["day_start_equity"]), 100.0)
        if not self.state["day_halted"] and (mtm - day_start) / day_start <= -daily_stop:
            self.state["day_halted"] = True
            for pkey in list(self.state.get("pending_t2", {}).keys()):
                self._cancel_pending_t2(pkey, "觸發單日 -6% 熔斷撤單", bar_end_ts, events=events, emit_event=False)
            events.append({
                "type": "DAILY_CB",
                "ts": bar_end_ts,
                "equity": mtm,
                "day_dd_pct": (mtm - day_start) / day_start * 100.0,
            })

        # 4. Strictly closed HTF detection at bar_end_ts (zero 15m delay)
        idx4 = _closed_idx(ctx["4h_close"], bar_end_ts)
        idx1d = _closed_idx(ctx["1d_close"], bar_end_ts)

        htf_state = self.state["last_htf_ts"][sym]
        new_4h = idx4 >= 50 and ctx["4h"][idx4][0] > htf_state["4h"]
        new_1d = idx1d >= 22 and ctx["1d"][idx1d][0] > htf_state["1d"]

        # 5. Update Chandelier trails & 1D trend exits on closed HTF bars
        if new_4h:
            htf_state["4h"] = ctx["4h"][idx4][0]
            a4 = ctx["atr4h"][idx4]
            for eng_tr in ("E2", "E5"):
                k_tr = f"{sym}:{eng_tr}"
                if k_tr in self.state["positions"] and self.state["positions"][k_tr]["tp1_hit"]:
                    p = self.state["positions"][k_tr]
                    m = float(p["trail_mult"])
                    p["sl"] = max(p["sl"], p["peak_px"] - m * a4) if p["side"] == "LONG" else min(p["sl"], p["peak_px"] + m * a4)

            # Optional short selling-climax 50% TP (disabled by default for Silver based on empirical ablation)
            clx = self.acc.get("short_climax_tp", {})
            if clx.get("enabled", False):
                lb = int(clx.get("lookback_4h_bars", 30))
                if idx4 >= lb + 2:
                    b4 = ctx["4h"][idx4]
                    bo, bh, bl, bc, bv = b4[1], b4[2], b4[3], b4[4], b4[5]
                    rng4 = max(bh - bl, 1e-9)
                    low_w = (min(bo, bc) - bl) / rng4
                    v_ma = max(ctx["vol4h_ma20"][idx4 - 1], 1e-9)
                    v_mult = bv / v_ma
                    prev_lo = min(ctx["4h"][j][3] for j in range(idx4 - lb, idx4))
                    if (
                        bl < prev_lo
                        and bc > prev_lo
                        and low_w >= float(clx.get("min_lower_wick_ratio", 0.45))
                        and v_mult >= float(clx.get("min_vol_mult", 1.3))
                    ):
                        c_ratio = float(clx.get("close_ratio", 0.5))
                        min_prof = float(clx.get("min_profit_pct", 0.003))
                        detail = {"prev_lo": prev_lo, "sweep_lo": bl, "low_wick_pct": low_w * 100.0, "vol_mult": v_mult}
                        for key in list(self.state["positions"].keys()):
                            p = self.state["positions"][key]
                            if p["symbol"] != sym or p["side"] != "SHORT" or p.get("climax_tp_done", False) or int(p["entry_ts"]) >= bar_end_ts:
                                continue
                            prof_pct = (p["entry_px"] - c) / p["entry_px"]
                            if prof_pct >= min_prof and 0.0 < c_ratio < 1.0:
                                p["climax_tp_done"] = True
                                self._close_slice(key, c_ratio, c, False, "CLIMAX_TP", bar_end_ts, events, detail=detail)

        if new_1d:
            htf_state["1d"] = ctx["1d"][idx1d][0]
            k_e4 = f"{sym}:E4"
            if k_e4 in self.state["positions"]:
                p = self.state["positions"][k_e4]
                cd = ctx["1d"][idx1d][4]
                ad = ctx["atr1d"][idx1d]
                e4_cfg = self.eng_cfg["E4"]
                e4_mode = str(e4_cfg.get("mode", "EMA_ADX25_GATE"))
                exit_sig = False
                if e4_mode in ("DON20_10", "DON30_15"):
                    don_ex = int(e4_cfg.get("don_exit", 15))
                    lo_ex = min(ctx["1d"][k][3] for k in range(idx1d - don_ex, idx1d))
                    hi_ex = max(ctx["1d"][k][2] for k in range(idx1d - don_ex, idx1d))
                    if (p["side"] == "LONG" and cd < lo_ex) or (p["side"] == "SHORT" and cd > hi_ex):
                        exit_sig = True
                else:
                    if (p["side"] == "LONG" and ctx["ema1d_fast"][idx1d] < ctx["ema1d_slow"][idx1d]) or (
                        p["side"] == "SHORT" and ctx["ema1d_fast"][idx1d] > ctx["ema1d_slow"][idx1d]
                    ):
                        exit_sig = True

                if exit_sig:
                    self._close_slice(k_e4, 1.0, c, False, "TREND_EXIT", bar_end_ts, events)
                else:
                    tm = float(e4_cfg.get("trail_atr_mult", 3.0))
                    p["sl"] = max(p["sl"], p["peak_px"] - tm * ad) if p["side"] == "LONG" else min(p["sl"], p["peak_px"] + tm * ad)

        # 6. Entry guards
        if self.state["day_halted"] or self.state["paper_completed"]:
            return
        wk_start = int(self.acc.get("weekend_start_utc_hour", 21))
        wk_end = int(self.acc.get("weekend_end_utc_hour", 23))
        if self.acc.get("weekend_block_enabled", True) and is_weekend_utc(bar_end_ts, wk_start, wk_end):
            return

        news_blocked_engines: set = set()
        if self.news_cfg.get("enabled", True) and news_events:
            active_news, _ = check_news_blackout(
                bar_end_ts,
                news_events,
                int(self.news_cfg.get("before_minutes", 180)),
                int(self.news_cfg.get("after_minutes", 30)),
            )
            if active_news is not None:
                news_blocked_engines = set(self.news_cfg.get("block_engines", []))

        px_now = c

        # =====================================================================
        # ENGINE E2 (4H 42-Bar Donchian Breakout | Silver Gate: 4H ADX >= 25)
        # =====================================================================
        e2 = self.eng_cfg["E2"]
        k_e2 = f"{sym}:E2"
        d_len = int(e2.get("donchian_len", 42))
        if (
            e2.get("enabled", True)
            and "E2" not in news_blocked_engines
            and new_4h
            and idx4 >= d_len + 2
            and k_e2 not in self.state["positions"]
            and bar_end_ts >= self.state["cooldowns"].get(k_e2, 0)
            and ctx["adx4h"][idx4] >= float(e2.get("min_4h_adx", 25.0))
        ):
            c4 = ctx["4h"][idx4][4]
            a4 = ctx["atr4h"][idx4]
            d_hi = max(ctx["4h"][k][2] for k in range(idx4 - d_len, idx4))
            d_lo = min(ctx["4h"][k][3] for k in range(idx4 - d_len, idx4))
            mac = ctx["ema4h_e2_macro"][idx4]
            sl_m = float(e2.get("sl_atr_mult", 2.4))
            tp1_r = float(e2.get("tp1_r", 1.5))
            tp1_f = float(e2.get("tp1_close_ratio", 0.4))
            be_b = float(e2.get("be_buffer_pct", 0.0012))
            ch_m = float(e2.get("chandelier_atr_mult", 3.2))
            min_adx = float(e2.get("min_4h_adx", 25.0))
            note = f"4H ADX={ctx['adx4h'][idx4]:.1f}≥{min_adx:.0f}｜收破近{d_len}根週通道 順 EMA100"

            side = None
            if c4 > d_hi and c4 > mac:
                side = "LONG"
            elif c4 < d_lo and c4 < mac:
                side = "SHORT"
            if side:
                bg_ok, _ = self._basis_guard_check(ctx, bar_end_ts, px_now, side)
                f_sc, f_note = self._funding_congestion_scale(ctx, bar_end_ts, side)
                m_sc, m_note = self._macro_shield_scale(ctx, idx1d, side)
                tot_sc = f_sc * m_sc
                if bg_ok and tot_sc > 0:
                    sl = (px_now - sl_m * a4) if side == "LONG" else (px_now + sl_m * a4)
                    self._open_position(
                        sym, "E2", side, bar_end_ts, px_now, sl, tp1_r, tp1_f, None,
                        be_b, float(e2["risk_usdt"]), float(e2["max_single_leverage"]),
                        "chandelier_4h", ch_m, size_mult=tot_sc, signal_note=note + f_note + m_note, events=events,
                    )

        # =====================================================================
        # ENGINE E1b* (4H KC2.5 Distilled Booster: ONLY when E2 open same side)
        # =====================================================================
        e1b = self.eng_cfg["E1b"]
        k_e1b = f"{sym}:E1b"
        if (
            e1b.get("enabled", True)
            and "E1b" not in news_blocked_engines
            and new_4h
            and k_e1b not in self.state["positions"]
            and bar_end_ts >= self.state["cooldowns"].get(k_e1b, 0)
        ):
            c4 = ctx["4h"][idx4][4]
            pc4 = ctx["4h"][idx4 - 1][4]
            a4 = ctx["atr4h"][idx4]
            pa4 = ctx["atr4h"][idx4 - 1]
            km = float(e1b.get("kc_mult", 2.5))
            up = ctx["ema4h_mid"][idx4] + km * a4
            p_up = ctx["ema4h_mid"][idx4 - 1] + km * pa4
            dn = ctx["ema4h_mid"][idx4] - km * a4
            p_dn = ctx["ema4h_mid"][idx4 - 1] - km * pa4
            mac = ctx["ema4h_e1b_macro"][idx4]

            sig = None
            if c4 > up and pc4 <= p_up and c4 > mac:
                sig = "LONG"
            elif c4 < dn and pc4 >= p_dn and c4 < mac:
                sig = "SHORT"

            req_e2 = bool(e1b.get("require_e2_same_side", True))
            e2_ok = (not req_e2) or (k_e2 in self.state["positions"] and self.state["positions"][k_e2]["side"] == sig)
            if sig and e2_ok:
                bg_ok, _ = self._basis_guard_check(ctx, bar_end_ts, px_now, sig)
                f_sc, f_note = self._funding_congestion_scale(ctx, bar_end_ts, sig)
                m_sc, m_note = self._macro_shield_scale(ctx, idx1d, sig)
                tot_sc = f_sc * m_sc
                if bg_ok and tot_sc > 0:
                    sl_m = float(e1b.get("sl_atr_mult", 2.4))
                    sl = (px_now - sl_m * a4) if sig == "LONG" else (px_now + sl_m * a4)
                    tp1_r = float(e1b.get("tp1_r", 1.2))
                    tp2_r = float(e1b.get("tp2_r", 2.4))
                    note = f"E2同向持倉確認｜4H KC±{km}ATR 加速短收割 (1.2R/2.4R)" + f_note + m_note
                    self._open_position(
                        sym, "E1b", sig, bar_end_ts, px_now, sl, tp1_r,
                        float(e1b.get("tp1_close_ratio", 0.5)), tp2_r,
                        float(e1b.get("be_buffer_pct", 0.0012)), float(e1b["risk_usdt"]),
                        float(e1b["max_single_leverage"]), None, 0.0, size_mult=tot_sc,
                        signal_note=note, events=events,
                    )

        # =====================================================================
        # ENGINE E3 (4H M-Top / Swing High Fakeout Short — Silver Bear Hero)
        # =====================================================================
        e3 = self.eng_cfg["E3"]
        k_e3 = f"{sym}:E3"
        e3_macro_ok = (not e3.get("require_below_4h_ema200", True)) or (
            idx4 >= 50 and ctx["4h"][idx4][4] < ctx["ema4h_e1b_macro"][idx4]
        )
        if (
            e3.get("enabled", True)
            and "E3" not in news_blocked_engines
            and new_4h
            and e3_macro_ok
            and k_e3 not in self.state["positions"]
            and bar_end_ts >= self.state["cooldowns"].get(k_e3, 0)
        ):
            b4 = ctx["4h"][idx4]
            res = find_4h_equal_high_or_swing(ctx["4h"], idx4, lookback=int(e3.get("lookback_bars", 30)))
            if res is not None:
                lvl, ptype = res
                pen = (b4[2] - lvl) / lvl
                if float(e3.get("min_sweep_pct", 0.0015)) <= pen <= float(e3.get("max_sweep_pct", 0.05)) and b4[4] < lvl and b4[4] < b4[1]:
                    sl = b4[2] * (1.0 + float(e3.get("sl_buffer_pct", 0.004)))
                    sl_pct = (sl - px_now) / px_now
                    if float(e3.get("min_sl_pct", 0.008)) <= sl_pct <= float(e3.get("max_sl_pct", 0.085)):
                        bg_ok, _ = self._basis_guard_check(ctx, bar_end_ts, px_now, "SHORT")
                        f_sc, f_note = self._funding_congestion_scale(ctx, bar_end_ts, "SHORT")
                        m_sc, m_note = self._macro_shield_scale(ctx, idx1d, "SHORT")
                        tot_sc = f_sc * m_sc
                        if bg_ok and tot_sc > 0:
                            pat_zh = "嚴格M頭平行頂" if ptype == "M_TOP" else "5日前高阻力位"
                            mac_tag = "｜4H<EMA200" if e3.get("require_below_4h_ema200", True) else ""
                            note = f"{pat_zh} {fmt_price(lvl)} 假突破插針+{pen*100:.2f}%收回{mac_tag}{f_note}{m_note}"
                            self._open_position(
                                sym, "E3", "SHORT", bar_end_ts, px_now, sl,
                                float(e3.get("tp1_r", 1.3)), float(e3.get("tp1_close_ratio", 0.5)),
                                float(e3.get("tp2_r", 3.0)), float(e3.get("be_buffer_pct", 0.0012)),
                                float(e3["risk_usdt"]), float(e3["max_single_leverage"]),
                                None, 0.0, size_mult=tot_sc, signal_note=note, events=events,
                            )

        # =====================================================================
        # ENGINE E4 (1D Bidirectional Trend Core | Silver Gate: 1D ADX >= 25)
        # =====================================================================
        e4 = self.eng_cfg["E4"]
        k_e4 = f"{sym}:E4"
        if (
            e4.get("enabled", True)
            and "E4" not in news_blocked_engines
            and new_1d
            and k_e4 not in self.state["positions"]
        ):
            cd = ctx["1d"][idx1d][4]
            ad = ctx["atr1d"][idx1d]
            atr_pct = ad / cd if cd > 0 else 0.025
            e4_mode = str(e4.get("mode", "EMA_ADX25_GATE"))
            side = None
            note = ""

            if e4_mode in ("DON20_10", "DON30_15"):
                don_en = int(e4.get("don_entry", 30))
                if idx1d >= don_en:
                    hi_d = max(ctx["1d"][k][2] for k in range(idx1d - don_en, idx1d))
                    lo_d = min(ctx["1d"][k][3] for k in range(idx1d - don_en, idx1d))
                    if cd > hi_d:
                        side = "LONG"
                        note = f"1D 突破近{don_en}日高點 {fmt_price(hi_d)}"
                    elif cd < lo_d:
                        side = "SHORT"
                        note = f"1D 跌破近{don_en}日低點 {fmt_price(lo_d)}"
            else:
                min_adx = float(e4.get("min_1d_adx", 25.0))
                if ctx["adx1d"][idx1d] >= min_adx:
                    if cd > ctx["ema1d_fast"][idx1d] and ctx["ema1d_fast"][idx1d] > ctx["ema1d_slow"][idx1d]:
                        side = "LONG"
                        note = f"1D ADX={ctx['adx1d'][idx1d]:.1f}≥{min_adx:.0f}｜EMA10/30 多頭排列"
                    elif cd < ctx["ema1d_fast"][idx1d] and ctx["ema1d_fast"][idx1d] < ctx["ema1d_slow"][idx1d]:
                        side = "SHORT"
                        note = f"1D ADX={ctx['adx1d'][idx1d]:.1f}≥{min_adx:.0f}｜EMA10/30 空頭排列"

            if side:
                bg_ok, _ = self._basis_guard_check(ctx, bar_end_ts, px_now, side)
                if bg_ok:
                    avg_fr = _recent_funding_avg(ctx, bar_end_ts, 18)
                    pay_fr = avg_fr if side == "LONG" else -avg_fr
                    eq_ref = max(float(self.state["equity"]), 200.0)
                    vol_u = float(e4.get("daily_vol_target_usdt", 10.0)) * self.risk_scale
                    max_l = float(e4.get("max_single_leverage", 2.5))
                    notional = min(vol_u / max(atr_pct, 0.008), eq_ref * max_l)
                    if pay_fr > float(e4.get("high_funding_4h_threshold", 0.0002)):
                        notional *= float(e4.get("high_funding_long_scale", 0.5))
                        note += " (高資金費自動減半倉)"
                    m_sc, m_note = self._macro_shield_scale(ctx, idx1d, side)
                    if m_sc != 1.0:
                        notional *= m_sc
                        note += m_note
                    sl_m = float(e4.get("sl_atr_mult", 3.0))
                    sl = (px_now - sl_m * ad) if side == "LONG" else (px_now + sl_m * ad)
                    self._open_position(
                        sym, "E4", side, bar_end_ts, px_now, sl, None, 0.0, None,
                        0.0, 0.0, max_l, "atr_1d", float(e4.get("trail_atr_mult", 3.0)),
                        fixed_notional=notional, signal_note=note, events=events,
                    )

        # =====================================================================
        # ENGINE E5 (4H Bull-Trend EMA20 Pullback LONG — Silver Bull Hero)
        # =====================================================================
        e5 = self.eng_cfg.get("E5", {})
        k_e5 = f"{sym}:E5"
        if (
            e5.get("enabled", True)
            and "E5" not in news_blocked_engines
            and new_4h
            and idx4 >= 205
            and idx1d >= 50
            and k_e5 not in self.state["positions"]
            and bar_end_ts >= self.state["cooldowns"].get(k_e5, 0)
        ):
            b4 = ctx["4h"][idx4]
            pb4 = ctx["4h"][idx4 - 1]
            e20 = ctx["ema4h_e5_fast"][idx4]
            e50 = ctx["ema4h_50"][idx4]
            e200 = ctx["ema4h_e5_macro"][idx4]
            a4 = ctx["atr4h"][idx4]
            d_bull = (
                ctx["ema1d_fast"][idx1d] > ctx["ema1d_slow"][idx1d]
                and ctx["1d"][idx1d][4] > ctx["ema1d_shield"][idx1d]
            )
            touch_buf = float(e5.get("pullback_touch_buffer_pct", 0.002))
            if (
                d_bull
                and e20 > e50 > e200
                and b4[3] <= e20 * (1.0 + touch_buf)
                and b4[4] > e20
                and b4[4] > b4[1]
            ):
                sl = min(b4[3], pb4[3]) - float(e5.get("sl_atr_mult", 0.8)) * a4
                sl_pct = (px_now - sl) / px_now
                if float(e5.get("min_sl_pct", 0.008)) <= sl_pct <= float(e5.get("max_sl_pct", 0.085)):
                    bg_ok, _ = self._basis_guard_check(ctx, bar_end_ts, px_now, "LONG")
                    f_sc, f_note = self._funding_congestion_scale(ctx, bar_end_ts, "LONG")
                    if bg_ok and f_sc > 0:
                        note = f"1D牛市確認｜4H多頭排列(EMA20>50>200)回踩EMA20收陽{f_note}"
                        self._open_position(
                            sym, "E5", "LONG", bar_end_ts, px_now, sl,
                            float(e5.get("tp1_r", 1.5)), float(e5.get("tp1_close_ratio", 0.4)), None,
                            float(e5.get("be_buffer_pct", 0.0012)), float(e5.get("risk_usdt", 12.0)),
                            float(e5.get("max_single_leverage", 2.5)),
                            "chandelier_4h", float(e5.get("chandelier_atr_mult", 3.2)),
                            size_mult=f_sc, signal_note=note, events=events,
                        )
