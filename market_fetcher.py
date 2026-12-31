#!/usr/bin/env python3
"""
market_fetcher.py — Zero-dependency Bitget USDT-M Futures OHLCV + 4H Funding Rate fetcher
with automatic OKX USDT-SWAP failover.

Fetches strictly CLOSED candles for 15m, 1h, 4h, 1d plus recent 4-hour funding rates.
All volume units are normalized to BASE asset volume (ounces of XAG), verified against
live Bitget (col 5 = baseVol) and OKX (col 6 = volCcy baseVol) API responses.

Candle format:
  [open_ts_ms, open, high, low, close, base_vol, close_ts_ms]
sorted ascending by open_ts_ms.
"""
from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Tuple

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) XAG-5S-Bot/1.0"
SSL_CTX = ssl.create_default_context()

BITGET_BASE = "https://api.bitget.com"
OKX_BASE = "https://www.okx.com"

TF_MS = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
    "1d": 24 * 60 * 60 * 1000,
}

BITGET_GRANULARITY = {
    "15m": "15m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1Dutc",
}

OKX_BAR = {
    "15m": "15m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1Dutc",
}


def _http_get_json(url: str, timeout: float = 12.0, retries: int = 3) -> Any:
    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            if e.code in (403, 451):
                break
        except Exception as e:
            last_err = e
        time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"HTTP GET failed for {url}: {last_err!r}")


# =====================================================================
# Primary Source: Bitget USDT-M Futures (v2 mix market)
# =====================================================================

def _bitget_parse_candles(rows: List[list], interval: str, now_ms: int) -> List[list]:
    step = TF_MS[interval]
    out: List[list] = []
    for k in rows:
        open_ts = int(k[0])
        close_ts = open_ts + step - 1
        if close_ts >= now_ms:
            continue
        out.append([
            open_ts,
            float(k[1]),
            float(k[2]),
            float(k[3]),
            float(k[4]),
            float(k[5]),  # Verified: col 5 = base volume (XAG)
            close_ts,
        ])
    return out


def _bitget_fetch_closed_klines(symbol: str, interval: str, limit: int) -> List[list]:
    now_ms = int(time.time() * 1000)
    gran = BITGET_GRANULARITY[interval]
    by_ts: Dict[int, list] = {}

    # 1) Fetch latest chunk from /candles (up to 200)
    batch_lim = min(200, limit + 5)
    url = (
        f"{BITGET_BASE}/api/v2/mix/market/candles"
        f"?symbol={symbol}&productType=USDT-FUTURES&granularity={gran}&limit={batch_lim}"
    )
    resp = _http_get_json(url)
    if str(resp.get("code")) != "00000":
        raise RuntimeError(f"Bitget candles error: {resp.get('code')} {resp.get('msg')}")
    raw = resp.get("data") or []
    for b in _bitget_parse_candles(raw, interval, now_ms):
        by_ts[b[0]] = b

    # 2) Paginate backward via /history-candles until we have enough closed bars
    oldest_ts = min(int(k[0]) for k in raw) if raw else 0
    pages = 0
    while len(by_ts) < limit and oldest_ts > 0 and pages < 6:
        pages += 1
        h_url = (
            f"{BITGET_BASE}/api/v2/mix/market/history-candles"
            f"?symbol={symbol}&productType=USDT-FUTURES&granularity={gran}"
            f"&limit=200&endTime={oldest_ts}"
        )
        h_resp = _http_get_json(h_url)
        if str(h_resp.get("code")) != "00000":
            break
        h_raw = h_resp.get("data") or []
        if not h_raw:
            break
        new_oldest = min(int(k[0]) for k in h_raw)
        for b in _bitget_parse_candles(h_raw, interval, now_ms):
            by_ts[b[0]] = b
        if new_oldest >= oldest_ts:
            break
        oldest_ts = new_oldest
        time.sleep(0.08)

    bars = [by_ts[k] for k in sorted(by_ts.keys())]
    return bars[-limit:]


def _bitget_fetch_funding(symbol: str, limit: int = 100) -> List[Dict[str, Any]]:
    page_sz = min(100, max(20, limit))
    url = (
        f"{BITGET_BASE}/api/v2/mix/market/history-fund-rate"
        f"?symbol={symbol}&productType=USDT-FUTURES&pageSize={page_sz}"
    )
    resp = _http_get_json(url)
    if str(resp.get("code")) != "00000":
        raise RuntimeError(f"Bitget funding error: {resp.get('code')} {resp.get('msg')}")
    raw = resp.get("data") or []
    out = [
        {"fundingTime": int(x["fundingTime"]), "fundingRate": float(x["fundingRate"])}
        for x in raw
    ]
    out.sort(key=lambda x: x["fundingTime"])
    return out[-limit:]


def _bitget_parse_index_candles(rows: List[list], interval: str, now_ms: int) -> List[list]:
    step = TF_MS[interval]
    out: List[list] = []
    for k in rows:
        open_ts = int(k[0])
        close_ts = open_ts + step - 1
        if close_ts >= now_ms:
            continue
        out.append([
            open_ts,
            float(k[1]),
            float(k[2]),
            float(k[3]),
            float(k[4]),
            0.0,
            close_ts,
        ])
    return out


def _bitget_fetch_closed_index_1h(symbol: str, limit: int = 72) -> List[list]:
    now_ms = int(time.time() * 1000)
    url = (
        f"{BITGET_BASE}/api/v2/mix/market/history-index-candles"
        f"?symbol={symbol}&productType=USDT-FUTURES&granularity=1H&limit={min(200, limit + 3)}"
    )
    resp = _http_get_json(url)
    if str(resp.get("code")) != "00000":
        raise RuntimeError(f"Bitget index candles error: {resp.get('code')} {resp.get('msg')}")
    bars = _bitget_parse_index_candles(resp.get("data") or [], "1h", now_ms)
    bars.sort(key=lambda x: x[0])
    return bars[-limit:]


def _to_okx_index_id(symbol: str) -> str:
    base = symbol[:-4] if symbol.endswith("USDT") else symbol.split("-")[0]
    return f"{base}-USD"


def _okx_parse_index_candles(rows: List[list], interval: str, now_ms: int) -> List[list]:
    step = TF_MS[interval]
    out: List[list] = []
    for k in rows:
        open_ts = int(k[0])
        close_ts = open_ts + step - 1
        confirm = str(k[5]) if len(k) > 5 else "1"
        if confirm != "1" or close_ts >= now_ms:
            continue
        out.append([
            open_ts,
            float(k[1]),
            float(k[2]),
            float(k[3]),
            float(k[4]),
            0.0,
            close_ts,
        ])
    return out


def _okx_fetch_closed_index_1h(symbol: str, limit: int = 72) -> List[list]:
    now_ms = int(time.time() * 1000)
    inst_id = _to_okx_index_id(symbol)
    url = f"{OKX_BASE}/api/v5/market/index-candles?instId={inst_id}&bar=1H&limit={min(100, limit + 3)}"
    resp = _http_get_json(url)
    if str(resp.get("code")) != "0":
        raise RuntimeError(f"OKX index candles error: {resp.get('code')} {resp.get('msg')}")
    bars = _okx_parse_index_candles(resp.get("data") or [], "1h", now_ms)
    bars.sort(key=lambda x: x[0])
    return bars[-limit:]


def _fetch_index_1h_safe(symbol: str, preferred: str = "bitget", limit: int = 72) -> Tuple[List[list], str]:
    """Fetch strictly closed international spot index (XAG/USD) 1H klines; never raises."""
    order = ["bitget", "okx"] if preferred == "bitget" else ["okx", "bitget"]
    for src in order:
        try:
            bars = _bitget_fetch_closed_index_1h(symbol, limit) if src == "bitget" else _okx_fetch_closed_index_1h(symbol, limit)
            if bars:
                return bars, src
        except Exception:
            continue
    return [], ""


def _fetch_bitget_symbol(
    symbol: str,
    limit_15m: int,
    limit_1h: int,
    limit_4h: int,
    limit_1d: int,
    limit_funding: int,
) -> Dict[str, Any]:
    idx_1h, idx_src = _fetch_index_1h_safe(symbol, preferred="bitget")
    return {
        "source": "bitget",
        "index_source": idx_src,
        "15m": _bitget_fetch_closed_klines(symbol, "15m", limit_15m),
        "1h": _bitget_fetch_closed_klines(symbol, "1h", limit_1h),
        "4h": _bitget_fetch_closed_klines(symbol, "4h", limit_4h),
        "1d": _bitget_fetch_closed_klines(symbol, "1d", limit_1d),
        "index_1h": idx_1h,
        "funding": _bitget_fetch_funding(symbol, limit_funding),
    }


# =====================================================================
# Fallback Source: OKX USDT-SWAP (v5 market)
# =====================================================================

def _to_okx_inst_id(symbol: str) -> str:
    if "-" in symbol:
        return symbol
    if symbol.endswith("USDT"):
        return f"{symbol[:-4]}-USDT-SWAP"
    return f"{symbol}-SWAP"


def _okx_fetch_closed_klines(symbol: str, interval: str, limit: int) -> List[list]:
    inst_id = _to_okx_inst_id(symbol)
    bar = OKX_BAR[interval]
    step = TF_MS[interval]
    now_ms = int(time.time() * 1000)
    by_ts: Dict[int, list] = {}

    after = ""
    pages = 0
    while len(by_ts) < limit and pages < 8:
        pages += 1
        ep = "candles" if pages == 1 else "history-candles"
        q = f"instId={inst_id}&bar={bar}&limit=100" + (f"&after={after}" if after else "")
        resp = _http_get_json(f"{OKX_BASE}/api/v5/market/{ep}?{q}")
        if str(resp.get("code")) != "0":
            raise RuntimeError(f"OKX {ep} error: {resp.get('code')} {resp.get('msg')}")
        raw = resp.get("data") or []
        if not raw:
            break
        oldest = None
        for k in raw:
            open_ts = int(k[0])
            close_ts = open_ts + step - 1
            confirm = str(k[8]) if len(k) > 8 else "1"
            if oldest is None or open_ts < oldest:
                oldest = open_ts
            if confirm != "1" or close_ts >= now_ms:
                continue
            by_ts[open_ts] = [
                open_ts,
                float(k[1]),
                float(k[2]),
                float(k[3]),
                float(k[4]),
                float(k[6]),  # Verified: col 6 = volCcy (base XAG), NOT col 5 (contracts)!
                close_ts,
            ]
        if oldest is None or str(oldest) == after:
            break
        after = str(oldest)
        time.sleep(0.08)

    bars = [by_ts[k] for k in sorted(by_ts.keys())]
    return bars[-limit:]


def _okx_fetch_funding(symbol: str, limit: int = 100) -> List[Dict[str, Any]]:
    inst_id = _to_okx_inst_id(symbol)
    resp = _http_get_json(
        f"{OKX_BASE}/api/v5/public/funding-rate-history?instId={inst_id}&limit={min(100, limit)}"
    )
    if str(resp.get("code")) != "0":
        raise RuntimeError(f"OKX funding error: {resp.get('code')} {resp.get('msg')}")
    raw = resp.get("data") or []
    out = [
        {
            "fundingTime": int(x["fundingTime"]),
            "fundingRate": float(x.get("realizedRate") or x.get("fundingRate") or 0.0),
        }
        for x in raw
    ]
    out.sort(key=lambda x: x["fundingTime"])
    return out[-limit:]


def _fetch_okx_symbol(
    symbol: str,
    limit_15m: int,
    limit_1h: int,
    limit_4h: int,
    limit_1d: int,
    limit_funding: int,
) -> Dict[str, Any]:
    idx_1h, idx_src = _fetch_index_1h_safe(symbol, preferred="okx")
    return {
        "source": "okx",
        "index_source": idx_src,
        "15m": _okx_fetch_closed_klines(symbol, "15m", limit_15m),
        "1h": _okx_fetch_closed_klines(symbol, "1h", limit_1h),
        "4h": _okx_fetch_closed_klines(symbol, "4h", limit_4h),
        "1d": _okx_fetch_closed_klines(symbol, "1d", limit_1d),
        "index_1h": idx_1h,
        "funding": _okx_fetch_funding(symbol, limit_funding),
    }


def fetch_symbol_data(
    symbol: str,
    limit_15m: int = 96,
    limit_1h: int = 240,
    limit_4h: int = 420,
    limit_1d: int = 120,
    limit_funding: int = 100,
    primary: str = "bitget",
    fallbacks: Tuple[str, ...] = ("okx",),
) -> Dict[str, Any]:
    """Fetch strictly closed 15m/1h/4h/1d klines + XAG/USD spot index 1h + recent 4h funding rates with failover."""
    order = [primary] + [fb for fb in fallbacks if fb != primary]
    errors: List[str] = []
    for ex in order:
        try:
            if ex == "bitget":
                data = _fetch_bitget_symbol(symbol, limit_15m, limit_1h, limit_4h, limit_1d, limit_funding)
            elif ex == "okx":
                data = _fetch_okx_symbol(symbol, limit_15m, limit_1h, limit_4h, limit_1d, limit_funding)
            else:
                raise ValueError(f"Unsupported exchange: {ex}")
            if len(data["15m"]) >= 10 and len(data["4h"]) >= 60 and len(data["1d"]) >= 30:
                return data
            errors.append(f"{ex}: insufficient candles (15m={len(data['15m'])}, 4h={len(data['4h'])}, 1d={len(data['1d'])})")
        except Exception as e:
            errors.append(f"{ex}: {e!r}")
    raise RuntimeError(f"All market data sources failed for {symbol}: {' | '.join(errors)}")


def fetch_all_symbols(
    symbols: List[str],
    primary: str = "bitget",
    fallbacks: Tuple[str, ...] = ("okx",),
) -> Dict[str, Dict[str, Any]]:
    data: Dict[str, Dict[str, Any]] = {}
    for sym in symbols:
        data[sym] = fetch_symbol_data(sym, primary=primary, fallbacks=fallbacks)
    return data


if __name__ == "__main__":
    d = fetch_symbol_data("XAGUSDT")
    idx_px = d["index_1h"][-1][4] if d.get("index_1h") else 0.0
    basis = ((d["15m"][-1][4] - idx_px) / idx_px * 100.0) if idx_px > 0 else 0.0
    print(
        f"XAGUSDT [{d['source']}] fetched: 15m={len(d['15m'])}, 1h={len(d['1h'])}, "
        f"4h={len(d['4h'])}, 1d={len(d['1d'])}, index_1h={len(d.get('index_1h', []))} ({d.get('index_source','')}), "
        f"funding={len(d['funding'])}, last_px={d['15m'][-1][4]:.3f}, idx_px={idx_px:.3f} (basis={basis:+.3f}%)"
    )
