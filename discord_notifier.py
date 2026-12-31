#!/usr/bin/env python3
"""
discord_notifier.py — Zero-dependency Traditional Chinese Discord Webhook Embed pusher
for XAG-5S-Silver v1.0.0 (Bitget XAGUSDT 5-Engine All-Weather Silver Paper Bot).

Reads XAG5S_DISCORD_WEBHOOK_URL (priority) or DISCORD_WEBHOOK_URL from environment.
Never prints or logs the webhook URL.
"""
from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from strategy_engine import ENGINE_ORDER, PaperBotEngine, fmt_price, fmt_tw

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) XAG-5S-Bot/1.0"
SSL_CTX = ssl.create_default_context()

WEBHOOK_USERNAME = "⚪ XAG-5S 白銀5引擎"
CATEGORY_AUTHOR = {"name": "XAG-5S｜Bitget 白銀 5 引擎＋兩段式回踩（紙上模擬）"}


def _get_webhook() -> str:
    return (
        os.environ.get("XAG5S_DISCORD_WEBHOOK_URL", "").strip()
        or os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    )


def _post_embed(embed: Dict[str, Any], retries: int = 3) -> bool:
    webhook_url = _get_webhook()
    if not webhook_url:
        return False
    decorated = dict(embed)
    decorated.setdefault("author", CATEGORY_AUTHOR)
    payload = json.dumps(
        {"username": WEBHOOK_USERNAME, "embeds": [decorated]},
        ensure_ascii=False,
    ).encode("utf-8")
    for attempt in range(retries):
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=12.0, context=SSL_CTX) as resp:
                if 200 <= resp.status < 300:
                    return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2.0 * (attempt + 1))
                continue
            print(f"[DISCORD] HTTP error {e.code}", flush=True)
            return False
        except Exception as e:
            print(f"[DISCORD] Push error: {e!r}", flush=True)
            time.sleep(1.5 * (attempt + 1))
    return False


def _fmt_liquidity_lines(liq: Dict[str, Any]) -> str:
    if not liq or not liq.get("poc"):
        return "（4H 數據載入中）"
    lines = [
        f"價值區 `{liq.get('zone', '')}`｜POC `{fmt_price(liq['poc'])}`｜VA `{fmt_price(liq['val'])} ~ {fmt_price(liq['vah'])}`"
    ]
    bsl_n = liq.get("bsl_near")
    ssl_n = liq.get("ssl_near")
    bsl_s = f"`{fmt_price(bsl_n['price'])}` ({bsl_n['dist_pct']:+.2f}%, {bsl_n['touches']}次)" if bsl_n else "無未掃高點"
    ssl_s = f"`{fmt_price(ssl_n['price'])}` ({ssl_n['dist_pct']:+.2f}%, {ssl_n['touches']}次)" if ssl_n else "無未掃低點"
    lines.append(f"上方空單止損池 BSL：{bsl_s}")
    lines.append(f"下方多單止損池 SSL：{ssl_s}")
    return "\n".join(lines)


def _fmt_shield_status(snap: Dict[str, Any]) -> str:
    tags = []
    if snap.get("bull_short_shield_active"):
        tags.append("🟢 1D>EMA50 牛市空單 0.5x")
    if snap.get("bear_long_shield_active"):
        tags.append("🔴 1D<EMA50 熊市多單 0.5x")
    if snap.get("e5_bull_armed"):
        tags.append("E5牛市待命")
    if snap.get("e3_below_ema200"):
        tags.append("E3熊市待命")
    if snap.get("weekend_guard"):
        tags.append("🌙 週末禁開")
    return "｜".join(tags) if tags else "中性監控中"


def notify_events(events: List[Dict[str, Any]], engine: PaperBotEngine) -> int:
    sent = 0
    for ev in events:
        etype = ev.get("type")
        if etype == "OPEN":
            side_zh = "開多" if ev["side"] == "LONG" else "開空"
            color = 0x2ECC71 if ev["side"] == "LONG" else 0xE74C3C
            staged_tag = f" (T1 {ev['t1_pct']}%＋T2埋伏)" if ev.get("staged") else ""
            tp1_s = fmt_price(ev["tp1"]) if ev.get("tp1") else "吊燈追蹤 / 趨勢反叉"
            tp2_s = fmt_price(ev["tp2"]) if ev.get("tp2") else "吊燈追蹤"
            fields = [
                {"name": "進場價 / 止損", "value": f"`{fmt_price(ev['entry_px'])}` / `{fmt_price(ev['sl'])}` (`{ev['sl_pct']:.2f}%`)", "inline": True},
                {"name": "TP1 / TP2", "value": f"`{tp1_s}` / `{tp2_s}`", "inline": True},
                {"name": "T1 名目 / 風險", "value": f"`{ev['notional']:.0f} U` (`{ev['lev']:.2f}x`)｜風險 `{ev['risk_u']:.1f} U`", "inline": False},
            ]
            if ev.get("staged") and ev.get("t2_limit_px"):
                fields.append({
                    "name": "🎯 T2 洗盤埋伏限價單（達 TP1 自動撤單）",
                    "value": (
                        f"限價 **`{fmt_price(ev['t2_limit_px'])}`**｜預留風險 `{ev['t2_risk_u']:.1f} U`（共用原止損，總風險封死 1.0R）\n"
                        f"有效期至 `{fmt_tw(ev['t2_expire_ts'])}` 台北"
                    ),
                    "inline": False,
                })
            fields.append({"name": "觸發條件", "value": ev.get("signal_note", "—"), "inline": False})
            embed = {
                "title": f"⚪ {ev['symbol']} • {side_zh} [{ev['engine']}]{staged_tag}",
                "description": f"引擎：**{ev['engine_label']}**｜淨槓桿 `{ev['net_lev']:.2f}x`｜持倉 `{ev['open_count']}` 筆",
                "color": color,
                "fields": fields,
                "footer": {"text": f"XAG-5S v{engine.state['version']}｜權益 {ev['equity']:,.2f} U｜{fmt_tw(ev['ts'])} 台北"},
            }
            if _post_embed(embed):
                sent += 1

        elif etype == "T2_FILL":
            tp1_s = fmt_price(ev["new_tp1"]) if ev.get("new_tp1") else "趨勢追蹤"
            embed = {
                "title": f"⚪ {ev['symbol']} • T2 洗盤補倉成交 [{ev['engine']}]",
                "description": f"Maker 限價成功接住洗盤回踩，均價下移、總風險維持原定 1.0R 上限。",
                "color": 0x1ABC9C,
                "fields": [
                    {"name": "T2 成交價", "value": f"`{fmt_price(ev['fill2_px'])}` (Maker 0.02%)", "inline": True},
                    {"name": "均價優化", "value": f"`{fmt_price(ev['old_entry_px'])}` → **`{fmt_price(ev['new_avg_px'])}`**", "inline": True},
                    {"name": "新 TP1 / 共用止損", "value": f"`{tp1_s}` / `{fmt_price(ev['sl'])}`", "inline": True},
                    {"name": "合併總風險 / 淨槓桿", "value": f"`{ev['total_risk_u']:.1f} U`｜淨槓桿 `{ev['net_lev']:.2f}x`", "inline": False},
                ],
                "footer": {"text": f"XAG-5S v{engine.state['version']}｜權益 {ev['equity']:,.2f} U｜{fmt_tw(ev['ts'])} 台北"},
            }
            if _post_embed(embed):
                sent += 1

        elif etype == "T2_CANCEL":
            embed = {
                "title": f"⚪ {ev['symbol']} • 撤銷 T2 掛單 [{ev['engine']}]",
                "description": f"原因：**{ev['reason']}**（原掛單價 `{fmt_price(ev['limit_px'])}`，永久作廢防過期復活）",
                "color": 0x95A5A6,
                "footer": {"text": f"XAG-5S v{engine.state['version']}｜權益 {ev['equity']:,.2f} U｜{fmt_tw(ev['ts'])} 台北"},
            }
            if _post_embed(embed):
                sent += 1

        elif etype == "PARTIAL_TP1":
            embed = {
                "title": f"⚪ {ev['symbol']} • TP1 落袋推保本 [{ev['engine']}]",
                "description": f"平倉 `{ev['close_ratio_pct']}%`（剩餘 `{ev['rem_ratio_pct']}%` 移保本追蹤）",
                "color": 0x3498DB,
                "fields": [
                    {"name": "TP1 成交價", "value": f"`{fmt_price(ev['tp1_px'])}`", "inline": True},
                    {"name": "本段淨利", "value": f"`{ev['partial_net']:+.2f} U`", "inline": True},
                    {"name": "新止損（保本）", "value": f"`{fmt_price(ev['new_sl'])}`", "inline": True},
                ],
                "footer": {"text": f"XAG-5S v{engine.state['version']}｜權益 {ev['equity']:,.2f} U｜{fmt_tw(ev['ts'])} 台北"},
            }
            if _post_embed(embed):
                sent += 1

        elif etype == "CLOSE":
            win = ev["net_pnl"] > 0
            tag = "獲利結倉" if win else "止損結倉"
            color = 0x27AE60 if win else 0xC0392B
            t2_tag = "｜含T2補倉" if ev.get("t2_filled") else ""
            embed = {
                "title": f"⚪ {ev['symbol']} • {tag} [{ev['engine']}] ({ev['reason']})",
                "description": f"方向：`{ev['side']}`{t2_tag}｜淨損益：**`{ev['net_pnl']:+.2f} U`** (`{ev['r_mult']:+.2f}R`)",
                "color": color,
                "fields": [
                    {"name": "均價 → 出場價", "value": f"`{fmt_price(ev['entry_px'])}` → `{fmt_price(ev['exit_px'])}`", "inline": True},
                    {"name": "手續費 / 資金費", "value": f"`-{ev['fees']:.2f} U` / `{-ev['funding']:+.2f} U`", "inline": True},
                    {"name": "帳戶權益 / PF", "value": f"`{ev['equity']:,.2f} U`｜PF `{ev['pf']:.2f}`", "inline": True},
                ],
                "footer": {"text": f"XAG-5S v{engine.state['version']}｜{fmt_tw(ev['ts'])} 台北"},
            }
            if _post_embed(embed):
                sent += 1

        elif etype == "DAILY_CB":
            embed = {
                "title": "🚨 XAGUSDT • 觸發單日 -6.0% 熔斷鎖倉",
                "description": f"當日淨值回撤達 `{ev['day_dd_pct']:.2f}%`，已自動撤銷所有待成交 T2 掛單並鎖定新開倉至次日 UTC 00:00。",
                "color": 0xE74C3C,
                "footer": {"text": f"XAG-5S v{engine.state['version']}｜MTM 權益 {ev['equity']:,.2f} U｜{fmt_tw(ev['ts'])} 台北"},
            }
            if _post_embed(embed):
                sent += 1

        elif etype == "PAPER_COMPLETED":
            embed = {
                "title": "🏁 XAG-5S 白銀紙上模擬到期結案",
                "description": (
                    f"模擬期間已完成（{engine.paper_progress_label(short=False)}），已停止新開倉並撤銷待成交 T2 掛單。\n"
                    f"最終實現權益：**`{ev['equity']:,.2f} U`**（起始 `{engine.state['initial_equity']:,.2f} U`）"
                ),
                "color": 0x9B59B6,
                "footer": {"text": f"XAG-5S v{engine.state['version']}｜{fmt_tw(ev['ts'])} 台北"},
            }
            if _post_embed(embed):
                sent += 1
    return sent


def send_daily_report(engine: PaperBotEngine, title_prefix: str = "📊 每日戰報快照") -> bool:
    st = engine.state
    mark_px = {sym: snap["price"] for sym, snap in st.get("last_snapshot", {}).items() if "price" in snap}
    unrl = engine.unrealized_pnl(mark_px)
    mtm = st["equity"] + unrl
    init_eq = float(st["initial_equity"])
    ret_pct = (mtm - init_eq) / init_eq * 100.0 if init_eq > 0 else 0.0
    n_lev, g_lev = engine.current_leverage()
    trades = int(st.get("total_trades", 0))
    wr = (st.get("total_wins", 0) / trades * 100.0) if trades else 0.0
    dd_sc = engine.current_dd_throttle()

    eng_lines = []
    for e in ENGINE_ORDER:
        es = st["engine_stats"].get(e, {})
        n = int(es.get("trades", 0))
        ewr = (es.get("wins", 0) / n * 100.0) if n else 0.0
        eng_lines.append(f"`{e:3s}`：{es.get('net_pnl', 0.0):+6.1f} U｜{n} 筆 (勝率 {ewr:.0f}%)")

    pos_lines = []
    for k, p in st.get("positions", {}).items():
        px = mark_px.get(p["symbol"], p["entry_px"])
        upnl = (px - p["entry_px"]) * p["qty"] if p["side"] == "LONG" else (p["entry_px"] - px) * p["qty"]
        t2_tag = " [T2已補]" if p.get("t2_filled") else (" [T2掛單中]" if k in st.get("pending_t2", {}) else "")
        tp_tag = " [已過TP1]" if p.get("tp1_hit") else ""
        pos_lines.append(
            f"• **{p['symbol']} {p['side']} [{p['engine']}]**{t2_tag}{tp_tag}｜均 `{fmt_price(p['entry_px'])}` / SL `{fmt_price(p['sl'])}`｜浮盈 `{upnl:+.2f} U`"
        )
    if not pos_lines:
        pos_lines = ["（目前空倉觀望中）"]

    t2_lines = []
    for k, pend in st.get("pending_t2", {}).items():
        t2_lines.append(
            f"• `{pend['symbol']} [{pend['engine']}]` 限價 `{fmt_price(pend['limit_px'])}`｜風險 `{pend['risk2_u']:.1f} U`｜至 `{fmt_tw(pend['expire_ts'])}`"
        )

    sym = engine.symbols[0]
    snap = st.get("last_snapshot", {}).get(sym, {})
    px_now = snap.get("price", 0.0)
    src = snap.get("source", "bitget").upper()
    news_blk = snap.get("news_blackout")
    next_news = snap.get("next_news")
    if news_blk:
        news_s = f"⚠️ 避雷中：{news_blk['title']} ({fmt_tw(news_blk['ts_ms'])})"
    elif next_news:
        news_s = f"下一事件：{next_news['title']} ({fmt_tw(next_news['ts_ms'])} 台北)"
    else:
        news_s = "本週無高衝擊美元事件"

    fields = [
        {
            "name": "💰 帳戶淨值與風控狀態",
            "value": (
                f"MTM 權益：**`{mtm:,.2f} U`** (`{ret_pct:+.2f}%`)｜未實現 `{unrl:+.2f} U`\n"
                f"最大回撤 MDD：`{st['max_dd_pct']:.2f}%`｜水下降檔：`{dd_sc:.2f}x`\n"
                f"槓桿：淨 `{n_lev:.2f}x / {engine.acc['max_net_leverage']:.1f}x`｜總 `{g_lev:.2f}x / {engine.acc['max_gross_leverage']:.1f}x`"
            ),
            "inline": False,
        },
        {
            "name": "📈 累計績效與分段統計",
            "value": (
                f"已結 `{trades}` 筆｜勝率 `{wr:.1f}%`｜PF `{engine.current_pf():.2f}`\n"
                f"手續費 `-{st['total_fees']:.2f} U`｜淨資金費 `{-st['total_funding']:+.2f} U`\n"
                f"兩段式 T2：補倉成交 `{st.get('t2_fills', 0)}` 次｜自動撤單 `{st.get('t2_cancels', 0)}` 次"
            ),
            "inline": False,
        },
        {"name": "⚙️ 5 引擎歸因", "value": "\n".join(eng_lines), "inline": False},
        {"name": f"📌 即時持倉 ({len(st.get('positions', {}))})", "value": "\n".join(pos_lines), "inline": False},
    ]
    if t2_lines:
        fields.append({"name": f"🎯 待成交 T2 洗盤掛單 ({len(t2_lines)})", "value": "\n".join(t2_lines), "inline": False})

    idx_px = snap.get("intl_index_px")
    basis_pct = snap.get("intl_basis_pct")
    idx_src = str(snap.get("index_source") or "").upper()
    if idx_px and basis_pct is not None:
        bg_th = float(engine.acc.get("basis_guard", {}).get("max_adverse_basis_pct", 0.005)) * 100.0
        bg_flag = " ⚠️極端基差防呆觸發區" if abs(basis_pct) >= bg_th else "（正常）"
        idx_line = f"國際銀價 ({idx_src or 'XAG/USD'})：**`{fmt_price(idx_px)}`**｜基差 **`{basis_pct:+.3f}%`**{bg_flag}\n"
    else:
        idx_line = "國際銀價 (XAG/USD)：暫缺（自動降級純合約）\n"

    fields.append({
        "name": f"📡 {sym} 即時盤況（{src}）與護盾",
        "value": (
            f"現價 **`{fmt_price(px_now)}`**｜4H ADX `{snap.get('adx4h', 0):.1f}`｜1D ADX `{snap.get('adx1d', 0):.1f}`｜4H ATR `{snap.get('atr4h_pct', 0):.2f}%`\n"
            f"{idx_line}"
            f"近 4H 資金費：`{snap.get('last_funding_4h_pct', 0):+.4f}%`｜護盾：{_fmt_shield_status(snap)}\n"
            f"財經日曆：{news_s}"
        ),
        "inline": False,
    })
    fields.append({
        "name": "🧲 4H 流動性雷達（純資訊參考）",
        "value": _fmt_liquidity_lines(snap.get("liquidity", {})),
        "inline": False,
    })

    embed = {
        "title": f"{title_prefix}｜XAGUSDT ({engine.paper_progress_label(short=True)})",
        "color": 0xBDC3C7 if ret_pct >= 0 else 0xE67E22,
        "fields": fields,
        "footer": {"text": f"XAG-5S v{st['version']}｜本金 {init_eq:,.0f} U｜風險倍率 {engine.risk_scale:.1f}x"},
    }
    return _post_embed(embed)


def send_startup_card(engine: PaperBotEngine) -> bool:
    return send_daily_report(engine, title_prefix="🚀 機器人啟動快照")


def send_heartbeat(engine: PaperBotEngine) -> bool:
    return send_daily_report(engine, title_prefix="💓 定期巡檢快照")


def send_error_alert(msg: str, recovered: bool = False) -> bool:
    embed = {
        "title": "✅ XAG-5S 行情連線已恢復" if recovered else "⚠️ XAG-5S 行情抓取異常告警",
        "description": msg,
        "color": 0x2ECC71 if recovered else 0xE74C3C,
    }
    return _post_embed(embed)
