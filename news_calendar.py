#!/usr/bin/env python3
"""
news_calendar.py — Zero-dependency USD High-Impact Economic Calendar fetcher & blackout guard.

Fetches weekly public JSON feed from ForexFactory (nfs.faireconomy.media/ff_calendar_thisweek.json),
caches locally in data/news_calendar.json (refreshes every 6 hours by default), and optionally
merges manual overrides from news_blackout.json.
"""
from __future__ import annotations

import json
import ssl
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) XAG-5S-Bot/1.0"
SSL_CTX = ssl.create_default_context()
DEFAULT_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"

DEFAULT_KEYWORDS = [
    "CPI",
    "Non-Farm",
    "NFP",
    "FOMC",
    "Federal Funds Rate",
    "Fed Chair",
    "PCE",
    "GDP",
    "Unemployment",
    "Retail Sales",
    "ISM",
    "PPI",
]


def _parse_iso_to_ms(dt_str: str) -> Optional[int]:
    if not dt_str:
        return None
    try:
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def _matches_keywords(title: str, keywords: List[str]) -> bool:
    if not keywords:
        return True
    low = title.lower()
    return any(k.lower() in low for k in keywords)


def fetch_and_cache_news(
    cache_path: Path,
    news_cfg: Dict[str, Any],
    manual_override_path: Optional[Path] = None,
    force_refresh: bool = False,
) -> List[Dict[str, Any]]:
    """Return filtered list of high-impact USD news events [{title, country, impact, ts_ms, iso}]."""
    if not news_cfg.get("enabled", True):
        return []

    refresh_sec = float(news_cfg.get("refresh_hours", 6.0)) * 3600.0
    now_s = time.time()
    cached_events: List[Dict[str, Any]] = []
    cache_fresh = False

    if cache_path.exists():
        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            fetched_at = float(payload.get("fetched_at", 0.0))
            cached_events = list(payload.get("events", []))
            if not force_refresh and (now_s - fetched_at) < refresh_sec:
                cache_fresh = True
        except Exception:
            cached_events = []

    events: List[Dict[str, Any]] = cached_events
    if not cache_fresh:
        feed_url = str(news_cfg.get("feed_url", DEFAULT_FEED_URL))
        countries = {c.upper() for c in news_cfg.get("countries", ["USD"])}
        impacts = {imp.lower() for imp in news_cfg.get("impacts", ["High"])}
        keywords = list(news_cfg.get("keywords", DEFAULT_KEYWORDS))
        try:
            req = urllib.request.Request(
                feed_url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=12.0, context=SSL_CTX) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            parsed: List[Dict[str, Any]] = []
            for item in raw if isinstance(raw, list) else []:
                c = str(item.get("country", "")).upper()
                imp = str(item.get("impact", "")).lower()
                title = str(item.get("title", "")).strip()
                if countries and c not in countries:
                    continue
                if impacts and imp not in impacts:
                    continue
                if not _matches_keywords(title, keywords):
                    continue
                ts_ms = _parse_iso_to_ms(str(item.get("date", "")))
                if ts_ms is None:
                    continue
                parsed.append({
                    "title": title,
                    "country": c,
                    "impact": item.get("impact", "High"),
                    "ts_ms": ts_ms,
                    "iso": str(item.get("date", "")),
                })
            parsed.sort(key=lambda x: x["ts_ms"])
            events = parsed
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({"fetched_at": now_s, "events": events}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            print(f"[NEWS] Calendar fetch failed (using cached {len(cached_events)} events): {e!r}", flush=True)

    # Merge optional manual overrides
    if manual_override_path and manual_override_path.exists():
        try:
            mraw = json.loads(manual_override_path.read_text(encoding="utf-8"))
            manual_list = mraw.get("events", mraw) if isinstance(mraw, dict) else mraw
            if isinstance(manual_list, list):
                merged = list(events)
                seen = {(e["title"], e["ts_ms"]) for e in merged}
                for item in manual_list:
                    ts_ms = item.get("ts_ms") or _parse_iso_to_ms(str(item.get("date", "")))
                    title = str(item.get("title", "Manual High-Impact Event")).strip()
                    if ts_ms and (title, int(ts_ms)) not in seen:
                        merged.append({
                            "title": title,
                            "country": str(item.get("country", "USD")).upper(),
                            "impact": "Manual",
                            "ts_ms": int(ts_ms),
                            "iso": str(item.get("date", "")),
                        })
                        seen.add((title, int(ts_ms)))
                merged.sort(key=lambda x: x["ts_ms"])
                events = merged
        except Exception as e:
            print(f"[NEWS] Failed to parse manual override {manual_override_path}: {e!r}", flush=True)

    return events


def check_news_blackout(
    now_ts_ms: int,
    events: List[Dict[str, Any]],
    before_minutes: int = 180,
    after_minutes: int = 30,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Return (active_blackout_event, next_upcoming_event) relative to now_ts_ms."""
    before_ms = before_minutes * 60 * 1000
    after_ms = after_minutes * 60 * 1000
    active: Optional[Dict[str, Any]] = None
    upcoming: Optional[Dict[str, Any]] = None

    for ev in events:
        ets = int(ev["ts_ms"])
        if (ets - before_ms) <= now_ts_ms <= (ets + after_ms):
            active = ev
            break
        if ets > now_ts_ms and upcoming is None:
            upcoming = ev

    if active is not None and upcoming is None:
        for ev in events:
            if int(ev["ts_ms"]) > int(active["ts_ms"]):
                upcoming = ev
                break

    return active, upcoming
