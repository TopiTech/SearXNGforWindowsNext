#!/usr/bin/env python3
"""Optional Official Search API Adapters (BYO-Key, Opt-In).

Supports official developer APIs only (never scrapes or bypasses anti-bot gates):
- Brave Search API (``BRAVE_SEARCH_API_KEY``)
- Google Custom Search JSON API (``GOOGLE_CSE_API_KEY`` + ``GOOGLE_CSE_CX``)
- Serper Google Search API (``SERPER_API_KEY``)

Disabled by default unless the user explicitly configures their own API key.
"""

from __future__ import annotations

import contextlib
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def _http_get_json(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(2_000_000)
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(2_000_000)
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def has_official_apis_configured() -> bool:
    """Return True if at least one official BYO-key search API is configured."""
    return bool(
        (os.environ.get("BRAVE_SEARCH_API_KEY") or "").strip()
        or ((os.environ.get("GOOGLE_CSE_API_KEY") or "").strip() and (os.environ.get("GOOGLE_CSE_CX") or "").strip())
        or (os.environ.get("SERPER_API_KEY") or "").strip()
    )


def fetch_official_api_results(
    query: str,
    *,
    count: int = 10,
    time_range: str = "",
    country: str = "",
    timeout: float = 4.0,
) -> list[dict[str, Any]]:
    """Query configured official BYO-key search APIs and normalize to SearXNG result items."""
    if not query.strip():
        return []

    out: list[dict[str, Any]] = []
    eff_count = max(1, min(int(count), 20))
    eff_timeout = max(1.0, min(float(timeout), 10.0))

    # 1. Brave Search API
    brave_key = (os.environ.get("BRAVE_SEARCH_API_KEY") or "").strip()
    if brave_key:
        params: dict[str, Any] = {"q": query, "count": eff_count}
        fresh_map = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}
        if time_range in fresh_map:
            params["freshness"] = fresh_map[time_range]
        if country:
            params["country"] = country[:2].upper()
        url = f"https://api.search.brave.com/res/v1/web/search?{urllib.parse.urlencode(params)}"
        with contextlib.suppress(OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
            data = _http_get_json(
                url,
                headers={"Accept": "application/json", "X-Subscription-Token": brave_key},
                timeout=eff_timeout,
            )
            web_results = ((data.get("web") or {}).get("results") or []) if isinstance(data.get("web"), dict) else []
            for rank_i, row in enumerate(web_results, start=1):
                if not isinstance(row, dict) or not row.get("url"):
                    continue
                out.append(
                    {
                        "url": str(row["url"]),
                        "title": str(row.get("title") or ""),
                        "content": str(row.get("description") or ""),
                        "engine": "brave_api",
                        "rank": rank_i,
                        "published_date": row.get("page_age") or row.get("age"),
                    }
                )

    # 2. Google Custom Search JSON API
    gcse_key = (os.environ.get("GOOGLE_CSE_API_KEY") or "").strip()
    gcse_cx = (os.environ.get("GOOGLE_CSE_CX") or "").strip()
    if gcse_key and gcse_cx:
        params = {"key": gcse_key, "cx": gcse_cx, "q": query, "num": min(eff_count, 10)}
        dr_map = {"day": "d1", "week": "w1", "month": "m1", "year": "y1"}
        if time_range in dr_map:
            params["dateRestrict"] = dr_map[time_range]
        if country:
            params["gl"] = country[:2].lower()
        url = f"https://www.googleapis.com/customsearch/v1?{urllib.parse.urlencode(params)}"
        with contextlib.suppress(OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
            data = _http_get_json(url, headers={"Accept": "application/json"}, timeout=eff_timeout)
            for rank_i, row in enumerate(data.get("items") or [], start=1):
                if not isinstance(row, dict) or not row.get("link"):
                    continue
                out.append(
                    {
                        "url": str(row["link"]),
                        "title": str(row.get("title") or ""),
                        "content": str(row.get("snippet") or ""),
                        "engine": "google_cse",
                        "rank": rank_i,
                    }
                )

    # 3. Serper Official JSON API
    serper_key = (os.environ.get("SERPER_API_KEY") or "").strip()
    if serper_key:
        payload: dict[str, Any] = {"q": query, "num": eff_count}
        tbs_map = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}
        if time_range in tbs_map:
            payload["tbs"] = tbs_map[time_range]
        if country:
            payload["gl"] = country[:2].lower()
        with contextlib.suppress(OSError, urllib.error.URLError, json.JSONDecodeError, ValueError):
            data = _http_post_json(
                "https://google.serper.dev/search",
                payload=payload,
                headers={"Content-Type": "application/json", "X-API-KEY": serper_key},
                timeout=eff_timeout,
            )
            for rank_i, row in enumerate(data.get("organic") or [], start=1):
                if not isinstance(row, dict) or not row.get("link"):
                    continue
                out.append(
                    {
                        "url": str(row["link"]),
                        "title": str(row.get("title") or ""),
                        "content": str(row.get("snippet") or ""),
                        "engine": "serper_api",
                        "rank": rank_i,
                        "published_date": row.get("date"),
                    }
                )

    return out
