#!/usr/bin/env python3
"""
bot_daemon.py — 24/7 Daemon for XAG-5S-Silver v1.0.0 Paper Trading Bot (Bitget XAGUSDT).

Production safety features:
  - fcntl.flock exclusive lock (data/.daemon.lock) preventing multi-process races
  - Strictly read-only --status / --daily-report / --test-discord (never mutates state.json/trades.csv)
  - Consecutive market-fetch failure Discord alert + recovery notification
  - Immediate run_cycle(push_discord=True) upon startup
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Iterator

from discord_notifier import (
    notify_events,
    send_daily_report,
    send_error_alert,
    send_heartbeat,
    send_startup_card,
)
from market_fetcher import fetch_all_symbols
from news_calendar import fetch_and_cache_news
from strategy_engine import ENGINE_ORDER, PaperBotEngine, TZ_TW, fmt_price, fmt_tw, tw_date_str

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
ENV_PATH = BASE_DIR / ".env"
DATA_DIR = BASE_DIR / "data"
LOCK_PATH = DATA_DIR / ".daemon.lock"

_STOP = False


def _handle_signal(signum, _frame):
    global _STOP
    print(f"[DAEMON] Received signal {signum}, shutting down cleanly...", flush=True)
    _STOP = True


@contextlib.contextmanager
def daemon_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


def load_config() -> dict:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        cfg = json.load(f)
    if os.environ.get("XAG5S_INITIAL_EQUITY"):
        cfg["account"]["initial_equity_usdt"] = float(os.environ["XAG5S_INITIAL_EQUITY"])
    if os.environ.get("XAG5S_PAPER_DAYS"):
        cfg["account"]["paper_days"] = int(os.environ["XAG5S_PAPER_DAYS"])
    if os.environ.get("XAG5S_PAPER_END_DATE_TW") is not None:
        cfg["account"]["paper_end_date_tw"] = os.environ["XAG5S_PAPER_END_DATE_TW"].strip()
    if os.environ.get("XAG5S_RISK_SCALE"):
        cfg["account"]["risk_scale"] = float(os.environ["XAG5S_RISK_SCALE"])
    if os.environ.get("XAG5S_E4_MODE"):
        cfg["engines"]["E4"]["mode"] = os.environ["XAG5S_E4_MODE"].strip()
    if os.environ.get("XAG5S_EXCHANGE_MODE"):
        cfg["exchange_mode"] = os.environ["XAG5S_EXCHANGE_MODE"].strip().lower()
    return cfg


def _fetch_market(cfg: dict) -> dict:
    primary = str(cfg.get("exchange_mode", "bitget")).lower()
    fallbacks = tuple(str(x).lower() for x in cfg.get("exchange_fallbacks", ["okx"]))
    return fetch_all_symbols(cfg["symbols"], primary=primary, fallbacks=fallbacks)


def print_status(engine: PaperBotEngine) -> None:
    st = engine.state
    prog = engine.paper_progress_label(short=False)
    mark_px = {sym: snap["price"] for sym, snap in st.get("last_snapshot", {}).items() if "price" in snap}
    unrl = engine.unrealized_pnl(mark_px)
    mtm = st["equity"] + unrl
    n_lev, g_lev = engine.current_leverage()
    max_n = float(engine.acc.get("max_net_leverage", 3.5))
    max_g = float(engine.acc.get("max_gross_leverage", 5.5))
    init_eq = float(st["initial_equity"])
    ret_pct = (mtm - init_eq) / init_eq * 100.0 if init_eq > 0 else 0.0
    trades = int(st.get("total_trades", 0))
    wr = (st.get("total_wins", 0) / trades * 100.0) if trades else 0.0

    print("=" * 68)
    print(f"  {st['strategy_name']} (v{st['version']})")
    print(f"  進度：{prog}")
    print("=" * 68)
    print(f"  實現權益   : {st['equity']:,.2f} U | 未實現 : {unrl:+.2f} U | MTM : {mtm:,.2f} U ({ret_pct:+.2f}%)")
    print(f"  歷史高點   : {st['peak_equity']:,.2f} U | 最大回撤 : {st['max_dd_pct']:.2f}% | 水下降檔 : {engine.current_dd_throttle():.2f}x")
    print(f"  槓桿使用   : 淨 {n_lev:.2f}x / {max_n:.1f}x | 總 {g_lev:.2f}x / {max_g:.1f}x | 同向裸風險 L={engine.same_dir_naked_risk('LONG'):.1f}U S={engine.same_dir_naked_risk('SHORT'):.1f}U")
    print(f"  成交統計   : {trades} 筆 | 勝率 {wr:.1f}% | PF {engine.current_pf():.2f} | 手續費 -{st['total_fees']:.2f}U | 淨資金費 {-st['total_funding']:+.2f}U")
    print(f"  兩段式 T2  : 補倉成交 {st.get('t2_fills', 0)} 次 | 自動撤單 {st.get('t2_cancels', 0)} 次 | 待成交掛單 {len(st.get('pending_t2', {}))} 筆")
    print("-" * 68)
    print("  5 引擎分項歸因：")
    for e in ENGINE_ORDER:
        es = st["engine_stats"].get(e, {})
        n = int(es.get("trades", 0))
        ewr = (es.get("wins", 0) / n * 100.0) if n else 0.0
        print(f"    {e:4s} : {es.get('net_pnl', 0.0):+7.2f} U | {n:3d} 筆 | 勝率 {ewr:5.1f}%")
    print("-" * 68)
    print(f"  即時持倉 ({len(st.get('positions', {}))})：")
    if not st.get("positions"):
        print("    （目前空倉）")
    else:
        for k, p in st["positions"].items():
            px = mark_px.get(p["symbol"], p["entry_px"])
            upnl = (px - p["entry_px"]) * p["qty"] if p["side"] == "LONG" else (p["entry_px"] - px) * p["qty"]
            print(
                f"    {k:12s} {p['side']:5s} | 均 {fmt_price(p['entry_px'])} | SL {fmt_price(p['sl'])} | "
                f"TP1 {fmt_price(p['tp1']) if p['tp1'] else 'N/A'} | 浮盈 {upnl:+.2f} U | T2={'已補' if p.get('t2_filled') else '未補'}"
            )
    if st.get("pending_t2"):
        print(f"  待成交 T2 埋伏掛單 ({len(st['pending_t2'])})：")
        for k, pend in st["pending_t2"].items():
            print(
                f"    {k:12s} {pend['side']:5s} | 限價 {fmt_price(pend['limit_px'])} | "
                f"預留風險 {pend['risk2_u']:.1f}U | 有效至 {fmt_tw(pend['expire_ts'])}"
            )
    print("-" * 68)
    for sym, snap in st.get("last_snapshot", {}).items():
        print(
            f"  [{sym} @ {snap.get('source','bitget').upper()}] 現價={fmt_price(snap.get('price',0))} | "
            f"4H ADX={snap.get('adx4h',0):.1f} | 1D ADX={snap.get('adx1d',0):.1f} | "
            f"4H ATR={snap.get('atr4h_pct',0):.2f}% | 4H費率={snap.get('last_funding_4h_pct',0):+.4f}%"
        )
        idx_px = snap.get("intl_index_px")
        basis_pct = snap.get("intl_basis_pct")
        idx_src = str(snap.get("index_source") or "").upper()
        if idx_px and basis_pct is not None:
            print(f"    國際銀價 ({idx_src or 'XAG/USD'}): {fmt_price(idx_px)} | 基差={basis_pct:+.3f}% (防呆門檻 ±{float(engine.acc.get('basis_guard',{}).get('max_adverse_basis_pct',0.005))*100:.2f}%)")
        print(
            f"    護盾: 牛空減半={'ON' if snap.get('bull_short_shield_active') else 'OFF'} | "
            f"熊多減半={'ON' if snap.get('bear_long_shield_active') else 'OFF'} | "
            f"E5待命={'YES' if snap.get('e5_bull_armed') else 'NO'} | "
            f"E3待命={'YES' if snap.get('e3_below_ema200') else 'NO'}"
        )
        liq = snap.get("liquidity", {})
        if liq.get("poc"):
            print(
                f"    4H 流動性雷達: {liq.get('zone','')} | POC={fmt_price(liq['poc'])} "
                f"VA=[{fmt_price(liq['val'])}, {fmt_price(liq['vah'])}]"
            )
    print("=" * 68)


def run_cycle(engine: PaperBotEngine, cfg: dict, push_discord: bool = True) -> int:
    raw_market = _fetch_market(cfg)
    news_events = fetch_and_cache_news(
        DATA_DIR / "news_calendar.json",
        cfg.get("news_guard", {}),
        manual_override_path=BASE_DIR / "news_blackout.json",
    )
    events = engine.process_live_market(raw_market, news_events=news_events)
    if events:
        print(f"[CYCLE] Generated {len(events)} event(s): {[e['type'] for e in events]}", flush=True)
        if push_discord:
            notify_events(events, engine)
    return len(events)


def _sleep_until_next_15m(poll_offset_seconds: int) -> None:
    now = time.time()
    next_slot = ((int(now) // 900) + 1) * 900 + poll_offset_seconds
    wait = max(2.0, next_slot - now)
    end_t = time.time() + wait
    while not _STOP and time.time() < end_t:
        time.sleep(min(1.0, max(0.1, end_t - time.time())))


def main() -> None:
    load_dotenv(ENV_PATH)
    parser = argparse.ArgumentParser(description="XAG-5S-Silver v1.0.0 Paper Trading Bot")
    parser.add_argument("--once", action="store_true", help="Run a single market cycle and exit")
    parser.add_argument("--status", action="store_true", help="Read-only status printout")
    parser.add_argument("--daily-report", action="store_true", help="Read-only Discord daily report push")
    parser.add_argument("--test-discord", action="store_true", help="Read-only Discord test card push")
    parser.add_argument("--reset", action="store_true", help="Reset paper trading state & trades.csv")
    args = parser.parse_args()

    cfg = load_config()

    if args.reset:
        with daemon_lock(LOCK_PATH):
            eng = PaperBotEngine(cfg, DATA_DIR)
            eng.reset_state()
            print("[RESET] State and trades.csv cleared cleanly.")
        return

    if args.status or args.daily_report or args.test_discord:
        # Strictly read-only (never acquires mutating lock or saves state.json)
        eng = PaperBotEngine(cfg, DATA_DIR)
        try:
            raw = _fetch_market(cfg)
            news = fetch_and_cache_news(
                DATA_DIR / "news_calendar.json",
                cfg.get("news_guard", {}),
                manual_override_path=BASE_DIR / "news_blackout.json",
            )
            eng.refresh_live_snapshot_readonly(raw, news_events=news)
        except Exception as e:
            print(f"[READONLY] Live snapshot refresh skipped (using saved state): {e!r}", flush=True)
        if args.status:
            print_status(eng)
        elif args.daily_report:
            ok = send_daily_report(eng)
            print(f"[DAILY-REPORT] Pushed={ok}")
        elif args.test_discord:
            ok = send_daily_report(eng, title_prefix="🧪 測試卡片快照")
            print(f"[TEST-DISCORD] Pushed={ok}")
        return

    if args.once:
        with daemon_lock(LOCK_PATH):
            eng = PaperBotEngine(cfg, DATA_DIR)
            run_cycle(eng, cfg, push_discord=True)
            print_status(eng)
        return

    # 24/7 Daemon Loop
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    sched = cfg.get("schedule", {})
    poll_offset = int(sched.get("poll_offset_seconds", 12))
    daily_hr = int(sched.get("daily_report_hour_tw", 8))
    hb_hrs = float(sched.get("heartbeat_every_hours", 0))
    fail_th = int(sched.get("fetch_fail_alert_threshold", 3))

    consec_fail = 0
    alerted_down = False

    with daemon_lock(LOCK_PATH):
        eng = PaperBotEngine(cfg, DATA_DIR)
        print(f"[DAEMON] Starting {eng.state['strategy_name']} v{eng.state['version']} ({eng.paper_progress_label()})", flush=True)
        try:
            run_cycle(eng, cfg, push_discord=True)
            send_startup_card(eng)
        except Exception:
            traceback.print_exc()

        while not _STOP:
            _sleep_until_next_15m(poll_offset)
            if _STOP:
                break
            try:
                run_cycle(eng, cfg, push_discord=True)
                if alerted_down:
                    send_error_alert("XAGUSDT 行情抓取與計算循環已恢復正常。", recovered=True)
                    alerted_down = False
                consec_fail = 0

                # Daily report at daily_hr TW
                now_tw = datetime.now(TZ_TW)
                today_tw = now_tw.strftime("%Y-%m-%d")
                if now_tw.hour >= daily_hr and eng.state.get("last_daily_report_tw_day") != today_tw:
                    send_daily_report(eng)
                    eng.state["last_daily_report_tw_day"] = today_tw
                    eng.save_state()

                # Optional heartbeat (disabled by default: 0)
                if hb_hrs > 0:
                    now_ms = int(time.time() * 1000)
                    if (now_ms - int(eng.state.get("last_heartbeat_ts", 0))) >= int(hb_hrs * 3600 * 1000):
                        send_heartbeat(eng)
                        eng.state["last_heartbeat_ts"] = now_ms
                        eng.save_state()
            except Exception as e:
                consec_fail += 1
                print(f"[DAEMON] Cycle error #{consec_fail}: {e!r}", flush=True)
                traceback.print_exc()
                if consec_fail >= fail_th and not alerted_down:
                    send_error_alert(f"連續 `{consec_fail}` 次抓取 XAGUSDT 行情失敗：{e!r}")
                    alerted_down = True


if __name__ == "__main__":
    main()
