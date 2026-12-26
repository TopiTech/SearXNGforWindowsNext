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
import http.client
import json
import logging
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from callable_compat import run_daemon_tasks
from searxng_client import _safe_urlopen

logger = logging.getLogger(__name__)
_HTTP_ERRORS = (OSError, urllib.error.URLError, http.client.HTTPException, json.JSONDecodeError, ValueError)
_MAX_RESPONSE_BYTES = 2_000_000


def _read_bounded_json(resp: Any, label: str) -> dict[str, Any]:
    raw = resp.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        logger.warning(
            "External search %s response exceeded %d bytes; dropping truncated payload.", label, _MAX_RESPONSE_BYTES
        )
        return {}
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else {}


def _http_get_json(url: str, headers: dict[str, str], timeout: float) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with _safe_urlopen(req, timeout=timeout, allow_redirects=False) as resp:
        return _read_bounded_json(resp, "GET")


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with _safe_urlopen(req, timeout=timeout, allow_redirects=False) as resp:
        return _read_bounded_json(resp, "POST")


def _log_provider_error(provider: str, exc: BaseException) -> None:
    if isinstance(exc, urllib.error.HTTPError):
        with contextlib.closing(exc):
            logger.warning("%s request failed (HTTPError status=%s)", provider, exc.code)
        return
    status = getattr(exc, "code", None)
    logger.warning("%s request failed (%s%s)", provider, type(exc).__name__, f" status={status}" if status else "")


def _clean_result_url(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    url = raw.strip()
    if not url or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return url


def _clean_published_date(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in val):
        return None
    return val[:100]


def has_official_apis_configured() -> bool:
    """Return True if at least one official BYO-key search API is configured."""
    return bool(
        (os.environ.get("BRAVE_SEARCH_API_KEY") or "").strip()
        or ((os.environ.get("GOOGLE_CSE_API_KEY") or "").strip() and (os.environ.get("GOOGLE_CSE_CX") or "").strip())
        or (os.environ.get("SERPER_API_KEY") or "").strip()
    )


def _sanitize_country_code(country: Any) -> str:
    raw = country.strip() if isinstance(country, str) else ""
    if len(raw) == 2 and raw.isascii() and raw.isalpha():
        return raw
    return ""


def fetch_official_api_results(
    query: str,
    *,
    count: int = 10,
    time_range: str = "",
    country: str = "",
    timeout: float = 4.0,
) -> list[dict[str, Any]]:
    """Query configured official BYO-key search APIs and normalize to SearXNG result items."""
    clean_query = query.strip() if isinstance(query, str) else ""
    if not clean_query:
        return []

    eff_count = 10
    if not isinstance(count, bool) and count is not None:
        try:
            parsed_cnt = float(count)
            if math.isfinite(parsed_cnt):
                eff_count = max(1, min(int(parsed_cnt), 20))
        except TypeError, ValueError, OverflowError:
            eff_count = 10

    eff_timeout = 4.0
    if not isinstance(timeout, bool) and timeout is not None:
        try:
            parsed_to = float(timeout)
        except TypeError, ValueError, OverflowError:
            return []
        if not math.isfinite(parsed_to) or parsed_to <= 0.0:
            return []
        eff_timeout = min(parsed_to, 10.0)

    clean_country = _sanitize_country_code(country)
    clean_time_range = time_range.strip().lower() if isinstance(time_range, str) else ""
    deadline = time.monotonic() + eff_timeout

    provider_tasks: list[tuple[str, Callable[[], list[dict[str, Any]]]]] = []

    # 1. Brave Search API
    brave_key = (os.environ.get("BRAVE_SEARCH_API_KEY") or "").strip()
    if brave_key:

        def _fetch_brave() -> list[dict[str, Any]]:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return []
            params: dict[str, Any] = {"q": clean_query, "count": eff_count}
            fresh_map = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}
            if clean_time_range in fresh_map:
                params["freshness"] = fresh_map[clean_time_range]
            if clean_country:
                params["country"] = clean_country.upper()
            url = f"https://api.search.brave.com/res/v1/web/search?{urllib.parse.urlencode(params)}"
            items_out: list[dict[str, Any]] = []
            try:
                data = _http_get_json(
                    url,
                    headers={"Accept": "application/json", "X-Subscription-Token": brave_key},
                    timeout=rem,
                )
                web_obj = data.get("web")
                raw_web_results = web_obj.get("results") if isinstance(web_obj, dict) else None
                web_results = raw_web_results if isinstance(raw_web_results, list) else []
                for rank_i, row in enumerate(web_results, start=1):
                    if not isinstance(row, dict):
                        continue
                    clean_url = _clean_result_url(row.get("url"))
                    if not clean_url:
                        continue
                    items_out.append(
                        {
                            "url": clean_url,
                            "title": str(row.get("title") or ""),
                            "content": str(row.get("description") or ""),
                            "engine": "brave_api",
                            "rank": rank_i,
                            "published_date": _clean_published_date(row.get("page_age") or row.get("age")),
                        }
                    )
            except _HTTP_ERRORS as exc:
                _log_provider_error("brave_api", exc)
            return items_out

        provider_tasks.append(("brave_api", _fetch_brave))

    # 2. Google Custom Search JSON API
    gcse_key = (os.environ.get("GOOGLE_CSE_API_KEY") or "").strip()
    gcse_cx = (os.environ.get("GOOGLE_CSE_CX") or "").strip()
    if gcse_key and gcse_cx:

        def _fetch_gcse() -> list[dict[str, Any]]:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return []
            params: dict[str, Any] = {"cx": gcse_cx, "q": clean_query, "num": min(eff_count, 10)}
            dr_map = {"day": "d1", "week": "w1", "month": "m1", "year": "y1"}
            if clean_time_range in dr_map:
                params["dateRestrict"] = dr_map[clean_time_range]
            if clean_country:
                params["gl"] = clean_country.lower()
            url = f"https://www.googleapis.com/customsearch/v1?{urllib.parse.urlencode(params)}"
            items_out: list[dict[str, Any]] = []
            try:
                data = _http_get_json(
                    url,
                    headers={"Accept": "application/json", "X-Goog-Api-Key": gcse_key},
                    timeout=rem,
                )
                raw_items = data.get("items")
                items_list = raw_items if isinstance(raw_items, list) else []
                for rank_i, row in enumerate(items_list, start=1):
                    if not isinstance(row, dict):
                        continue
                    clean_url = _clean_result_url(row.get("link"))
                    if not clean_url:
                        continue
                    items_out.append(
                        {
                            "url": clean_url,
                            "title": str(row.get("title") or ""),
                            "content": str(row.get("snippet") or ""),
                            "engine": "google_cse",
                            "rank": rank_i,
                        }
                    )
            except _HTTP_ERRORS as exc:
                _log_provider_error("google_cse", exc)
            return items_out

        provider_tasks.append(("google_cse", _fetch_gcse))

    # 3. Serper Official JSON API
    serper_key = (os.environ.get("SERPER_API_KEY") or "").strip()
    if serper_key:

        def _fetch_serper() -> list[dict[str, Any]]:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return []
            payload: dict[str, Any] = {"q": clean_query, "num": eff_count}
            tbs_map = {"day": "qdr:d", "week": "qdr:w", "month": "qdr:m", "year": "qdr:y"}
            if clean_time_range in tbs_map:
                payload["tbs"] = tbs_map[clean_time_range]
            if clean_country:
                payload["gl"] = clean_country.lower()
            items_out: list[dict[str, Any]] = []
            try:
                data = _http_post_json(
                    "https://google.serper.dev/search",
                    payload=payload,
                    headers={"Content-Type": "application/json", "X-API-KEY": serper_key},
                    timeout=rem,
                )
                raw_organic = data.get("organic")
                organic_list = raw_organic if isinstance(raw_organic, list) else []
                for rank_i, row in enumerate(organic_list, start=1):
                    if not isinstance(row, dict):
                        continue
                    clean_url = _clean_result_url(row.get("link"))
                    if not clean_url:
                        continue
                    items_out.append(
                        {
                            "url": clean_url,
                            "title": str(row.get("title") or ""),
                            "content": str(row.get("snippet") or ""),
                            "engine": "serper_api",
                            "rank": rank_i,
                            "published_date": _clean_published_date(row.get("date")),
                        }
                    )
            except _HTTP_ERRORS as exc:
                _log_provider_error("serper_api", exc)
            return items_out

        provider_tasks.append(("serper_api", _fetch_serper))

    if not provider_tasks:
        return []

    # Always run through the bounded daemon task runner so even a single slow or
    # RecursionError-raising provider honors eff_timeout and never leaks errors.
    completed, errors, timed_out = run_daemon_tasks(
        provider_tasks,
        max_workers=len(provider_tasks),
        timeout=eff_timeout,
        thread_prefix="ext-engine",
    )
    for err_name, err_exc in errors:
        logger.warning("External search provider %s failed: %s", err_name, type(err_exc).__name__)
    if timed_out:
        logger.warning("External search provider(s) timed out: %s", ", ".join(timed_out))
    out: list[dict[str, Any]] = []
    for _name, batch in completed:
        out.extend(batch)
    return out
