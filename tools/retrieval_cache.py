#!/usr/bin/env python3
"""Two-Layer SQLite + TTL Cache & Engine Health Store for SearXNG GenAI Retrieval.

Provides:
- Layer 1: Query/search results cache (normalized query + filters -> raw SERP results)
- Layer 2: Extracted page content cache (canonical URL -> content, markdown, ETag, Last-Modified, metadata)
- Layer 3: Adaptive engine reliability & latency statistics across searches

Designed to be thread-safe (WAL mode + per-operation lock) and Windows-safe.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Any

from url_normalizer import normalize_url

DEFAULT_SEARCH_TTL_SEC = 900.0  # 15 minutes
DEFAULT_SCRAPE_TTL_SEC = 86400.0  # 24 hours
DEFAULT_MAX_SEARCH_ENTRIES = 2000
DEFAULT_MAX_PAGE_ENTRIES = 3000
DEFAULT_MAX_HTML_BYTES = 256_000


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val >= 0 else default
    except ValueError, TypeError:
        return default


def _env_bool(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on", "enable", "enabled"):
        return True
    if raw in ("0", "false", "no", "off", "disable", "disabled"):
        return False
    return default


def _default_cache_db_path() -> str:
    env_path = (os.environ.get("SEARXNG_CACHE_DB") or "").strip()
    if env_path:
        return env_path
    env_dir = (os.environ.get("SEARXNG_CACHE_DIR") or "").strip()
    if env_dir:
        return os.path.join(env_dir, "retrieval_cache.db")
    repo_root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    return os.path.join(repo_root, "data", "retrieval_cache.db")


@dataclass
class CachedPage:
    """Cached extracted webpage payload with HTTP revalidation validators."""

    url: str
    content: str
    markdown: str = ""
    raw_html: str = ""
    title: str = ""
    content_type: str = "html"
    etag: str = ""
    last_modified: str = ""
    metadata: dict[str, Any] | None = None
    fetched_at: float = 0.0
    expires_at: float = 0.0
    is_stale: bool = False


class RetrievalCache:
    """Thread-safe two-layer SQLite cache for GenAI search and extraction."""

    def __init__(
        self,
        db_path: str | None = None,
        search_ttl_sec: float | None = None,
        scrape_ttl_sec: float | None = None,
        max_search_entries: int = DEFAULT_MAX_SEARCH_ENTRIES,
        max_page_entries: int = DEFAULT_MAX_PAGE_ENTRIES,
        enabled: bool | None = None,
    ) -> None:
        self.enabled = _env_bool("SEARXNG_CACHE_ENABLED", True) if enabled is None else enabled
        self.search_ttl_sec = (
            _env_float("SEARXNG_SEARCH_CACHE_TTL", DEFAULT_SEARCH_TTL_SEC)
            if search_ttl_sec is None
            else max(0.0, float(search_ttl_sec))
        )
        self.scrape_ttl_sec = (
            _env_float("SEARXNG_SCRAPE_CACHE_TTL", DEFAULT_SCRAPE_TTL_SEC)
            if scrape_ttl_sec is None
            else max(0.0, float(scrape_ttl_sec))
        )
        eff_max_s = max_search_entries if not isinstance(max_search_entries, bool) else DEFAULT_MAX_SEARCH_ENTRIES
        eff_max_p = max_page_entries if not isinstance(max_page_entries, bool) else DEFAULT_MAX_PAGE_ENTRIES
        self.max_search_entries = max(100, eff_max_s)
        self.max_page_entries = max(100, eff_max_p)
        self.db_path = db_path or _default_cache_db_path()
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._hits_search = 0
        self._misses_search = 0
        self._hits_page = 0
        self._misses_page = 0
        self._revalidations_304 = 0
        self._pending_search_touch: dict[str, float] = {}
        self._pending_page_touch: dict[str, float] = {}

        if self.enabled:
            self._init_db()

    def _bump(self, attr: str, amount: int = 1) -> None:
        """Increment a telemetry counter atomically.

        The cache documents itself as thread-safe, but ``x += 1`` on a plain
        int attribute is a read-modify-write race: concurrent requests can
        lose counts. Take the (reentrant) lock so counters stay exact.
        """
        with self._lock:
            setattr(self, attr, getattr(self, attr) + amount)

    def _init_db(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            target = self.db_path
            try:
                if target != ":memory:":
                    parent = os.path.dirname(os.path.abspath(target))
                    os.makedirs(parent, exist_ok=True)
                conn = sqlite3.connect(target, check_same_thread=False, timeout=5.0)
            except OSError, sqlite3.Error:
                # Fall back to temp directory or in-memory if repo data dir is read-only
                try:
                    fallback = os.path.join(tempfile.gettempdir(), "searxng_retrieval_cache.db")
                    conn = sqlite3.connect(fallback, check_same_thread=False, timeout=5.0)
                    self.db_path = fallback
                except sqlite3.Error:
                    conn = sqlite3.connect(":memory:", check_same_thread=False)
                    self.db_path = ":memory:"

            with contextlib.suppress(sqlite3.Error):
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA cache_size=-2000")
                conn.execute("PRAGMA mmap_size=0")
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")

            schema = """
                CREATE TABLE IF NOT EXISTS search_cache (
                    cache_key TEXT PRIMARY KEY,
                    query TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    last_accessed REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_search_expires ON search_cache(expires_at);
                CREATE INDEX IF NOT EXISTS idx_search_accessed ON search_cache(last_accessed);

                CREATE TABLE IF NOT EXISTS page_cache (
                    url_key TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    content TEXT NOT NULL,
                    markdown TEXT NOT NULL,
                    raw_html TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    etag TEXT NOT NULL,
                    last_modified TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    fetched_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    last_accessed REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_page_expires ON page_cache(expires_at);
                CREATE INDEX IF NOT EXISTS idx_page_accessed ON page_cache(last_accessed);

                CREATE TABLE IF NOT EXISTS engine_stats (
                    engine TEXT PRIMARY KEY,
                    total_calls INTEGER NOT NULL DEFAULT 0,
                    success_calls INTEGER NOT NULL DEFAULT 0,
                    empty_calls INTEGER NOT NULL DEFAULT 0,
                    error_calls INTEGER NOT NULL DEFAULT 0,
                    ema_latency_ms REAL NOT NULL DEFAULT 0.0,
                    ema_results REAL NOT NULL DEFAULT 0.0,
                    ema_authority REAL NOT NULL DEFAULT 0.5,
                    updated_at REAL NOT NULL
                );
                """
            try:
                conn.executescript(schema)
                conn.commit()
            except sqlite3.Error:
                # A corrupt or concurrently-deleted cache file is an
                # optimization failure, not a request failure: never let it
                # take the API down. Retry with a private in-memory database.
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
                conn = sqlite3.connect(":memory:", check_same_thread=False, timeout=5.0)
                self.db_path = ":memory:"
                conn.executescript(schema)
                conn.commit()
            self._conn = conn

    @staticmethod
    def build_search_key(
        query: str,
        *,
        categories: str = "",
        engines: str = "",
        time_range: str = "",
        pageno: int = 1,
        count: int = 15,
        country: str = "",
    ) -> str:
        """Compute deterministic SHA-256 cache key for a search query dispatch."""
        canonical = json.dumps(
            {
                "q": " ".join((query or "").split()).lower(),
                "cat": ",".join(sorted(c.strip().lower() for c in categories.split(",") if c.strip())),
                "eng": ",".join(sorted(e.strip().lower() for e in engines.split(",") if e.strip())),
                "tr": time_range.strip().lower(),
                "p": pageno,
                "c": count,
                "co": country.strip().lower(),
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def get_search(
        self,
        cache_key: str,
        *,
        max_age_sec: float | None = None,
        allow_stale: bool = False,
    ) -> dict[str, Any] | None:
        """Retrieve cached search results if fresh; returns None on miss or expiry.

        When ``allow_stale=True``, expired entries are returned with ``_stale=True``
        so callers can fall back gracefully during upstream 429/outages.
        """
        if not self.enabled or (self.search_ttl_sec <= 0 and not allow_stale) or self._conn is None:
            self._bump("_misses_search")
            return None
        if max_age_sec is not None and max_age_sec <= 0 and not allow_stale:
            self._bump("_misses_search")
            return None

        now = time.time()
        with self._lock:
            if self._conn is None:
                self._bump("_misses_search")
                return None
            try:
                row = self._conn.execute(
                    "SELECT payload_json, created_at, expires_at FROM search_cache WHERE cache_key = ?",
                    (cache_key,),
                ).fetchone()
            except sqlite3.Error:
                self._bump("_misses_search")
                return None

            if not row:
                self._bump("_misses_search")
                return None

            payload_json, created_at, expires_at = row
            effective_exp = expires_at
            if max_age_sec is not None:
                effective_exp = min(expires_at, float(created_at) + max_age_sec)

            is_stale = now > effective_exp
            if is_stale and not allow_stale:
                self._bump("_misses_search")
                return None

            # Buffer last_accessed updates to avoid synchronous SQLite commits on every read hit
            if not is_stale:
                self._pending_search_touch[cache_key] = now
                if len(self._pending_search_touch) >= 64:
                    with contextlib.suppress(sqlite3.Error):
                        self._flush_pending_touches("search_cache")
                        self._conn.commit()
            try:
                data = json.loads(payload_json)
            except json.JSONDecodeError, TypeError:
                self._bump("_misses_search")
                return None
            if isinstance(data, dict):
                data["_cache_hit"] = True
                if is_stale:
                    data["_stale"] = True
            self._bump("_hits_search")
            return data

    def put_search(self, cache_key: str, query: str, payload: dict[str, Any], ttl_sec: float | None = None) -> None:
        """Store search results in Layer 1 cache if valid and non-error."""
        if not self.enabled or self._conn is None:
            return
        if payload.get("error") or payload.get("partial"):
            return
        results = payload.get("results")
        if not isinstance(results, list) or not results:
            return

        ttl = self.search_ttl_sec if ttl_sec is None else max(0.0, float(ttl_sec))
        if ttl <= 0:
            return

        now = time.time()
        clean_payload = {k: v for k, v in payload.items() if k != "_cache_hit"}
        try:
            encoded = json.dumps(clean_payload, ensure_ascii=False, default=str)
        except TypeError, ValueError:
            return

        with self._lock:
            if self._conn is None:
                return
            try:
                self._flush_pending_touches("search_cache")
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO search_cache
                    (cache_key, query, payload_json, created_at, expires_at, last_accessed)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (cache_key, query[:500], encoded, now, now + ttl, now),
                )
                self._pending_search_touch.pop(cache_key, None)
                self._evict_if_needed("search_cache", self.max_search_entries)
                self._conn.commit()
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()

    def get_page(
        self,
        url: str,
        *,
        max_age_sec: float | None = None,
        allow_stale: bool = False,
    ) -> CachedPage | None:
        """Fetch cached extracted page by normalized URL.

        If ``allow_stale`` is True, expired entries are returned with ``is_stale=True``
        so callers can attach ``If-None-Match`` / ``If-Modified-Since`` or use fallback.
        """
        if not self.enabled or self._conn is None:
            self._bump("_misses_page")
            return None

        url_key = normalize_url(url) or url.strip()
        if not url_key:
            self._bump("_misses_page")
            return None

        now = time.time()
        with self._lock:
            if self._conn is None:
                self._bump("_misses_page")
                return None
            try:
                row = self._conn.execute(
                    """
                    SELECT url, content, markdown, raw_html, title, content_type,
                           etag, last_modified, metadata_json, fetched_at, expires_at
                    FROM page_cache WHERE url_key = ?
                    """,
                    (url_key,),
                ).fetchone()
            except sqlite3.Error:
                self._bump("_misses_page")
                return None

            if not row:
                self._bump("_misses_page")
                return None

            (
                orig_url,
                content,
                markdown,
                raw_html,
                title,
                content_type,
                etag,
                last_modified,
                metadata_json,
                fetched_at,
                expires_at,
            ) = row

            effective_exp = float(expires_at)
            if max_age_sec is not None:
                effective_exp = min(effective_exp, float(fetched_at) + max(0.0, float(max_age_sec)))

            is_stale = now > effective_exp
            if is_stale and not allow_stale:
                self._bump("_misses_page")
                return None

            meta: dict[str, Any] = {}
            if metadata_json:
                with contextlib.suppress(json.JSONDecodeError, TypeError):
                    parsed_meta = json.loads(metadata_json)
                    if isinstance(parsed_meta, dict):
                        meta = parsed_meta

            if not is_stale:
                self._pending_page_touch[url_key] = now
                if len(self._pending_page_touch) >= 64:
                    with contextlib.suppress(sqlite3.Error):
                        self._flush_pending_touches("page_cache")
                        self._conn.commit()
                self._bump("_hits_page")

            return CachedPage(
                url=orig_url,
                content=content,
                markdown=markdown,
                raw_html=raw_html,
                title=title,
                content_type=content_type,
                etag=etag,
                last_modified=last_modified,
                metadata=meta,
                fetched_at=float(fetched_at),
                expires_at=effective_exp,
                is_stale=is_stale,
            )

    def put_page(
        self,
        url: str,
        *,
        content: str,
        markdown: str = "",
        raw_html: str = "",
        title: str = "",
        content_type: str = "html",
        etag: str = "",
        last_modified: str = "",
        metadata: dict[str, Any] | None = None,
        ttl_sec: float | None = None,
    ) -> None:
        """Store extracted webpage content and revalidation validators in Layer 2 cache."""
        if not self.enabled or self._conn is None or not content:
            return
        ttl = self.scrape_ttl_sec if ttl_sec is None else max(0.0, float(ttl_sec))
        if ttl <= 0:
            return

        url_key = normalize_url(url) or url.strip()
        if not url_key:
            return

        now = time.time()
        capped_html = raw_html[:DEFAULT_MAX_HTML_BYTES] if raw_html else ""
        meta_json = json.dumps(metadata or {}, ensure_ascii=False, default=str)

        with self._lock:
            if self._conn is None:
                return
            try:
                self._flush_pending_touches("page_cache")
                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO page_cache
                    (url_key, url, content, markdown, raw_html, title, content_type,
                     etag, last_modified, metadata_json, fetched_at, expires_at, last_accessed)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        url_key,
                        url,
                        content,
                        markdown,
                        capped_html,
                        title[:500],
                        content_type[:40],
                        etag[:200],
                        last_modified[:100],
                        meta_json,
                        now,
                        now + ttl,
                        now,
                    ),
                )
                self._pending_page_touch.pop(url_key, None)
                self._evict_if_needed("page_cache", self.max_page_entries)
                self._conn.commit()
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()

    def refresh_page_ttl(self, url: str, *, ttl_sec: float | None = None) -> None:
        """Bump fetched_at/expires_at after an HTTP 304 Not Modified revalidation."""
        if not self.enabled or self._conn is None:
            return
        url_key = normalize_url(url) or url.strip()
        ttl = self.scrape_ttl_sec if ttl_sec is None else max(0.0, float(ttl_sec))
        if not url_key or ttl <= 0:
            return
        now = time.time()
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    "UPDATE page_cache SET fetched_at = ?, expires_at = ?, last_accessed = ? WHERE url_key = ?",
                    (now, now + ttl, now, url_key),
                )
                self._conn.commit()
                self._bump("_revalidations_304")
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()

    def record_engine_observation(
        self,
        engine: str,
        *,
        latency_ms: float = 0.0,
        result_count: int = 0,
        avg_authority: float = 0.5,
        failed: bool = False,
    ) -> None:
        """Update persistent EMA stats for a search engine to support adaptive RRF weights."""
        if not self.enabled or self._conn is None or not engine:
            return
        eng = engine.strip().lower()
        if not eng:
            return
        now = time.time()
        alpha = 0.2
        with self._lock:
            if self._conn is None:
                return
            try:
                row = self._conn.execute(
                    """
                    SELECT total_calls, success_calls, empty_calls, error_calls,
                           ema_latency_ms, ema_results, ema_authority
                    FROM engine_stats WHERE engine = ?
                    """,
                    (eng,),
                ).fetchone()
                if row is None:
                    total = 1
                    succ = 0 if (failed or result_count <= 0) else 1
                    emp = 1 if (not failed and result_count <= 0) else 0
                    err = 1 if failed else 0
                    ema_lat = max(0.0, float(latency_ms))
                    ema_res = float(max(0, result_count))
                    ema_auth = max(0.0, min(1.0, float(avg_authority)))
                else:
                    total = int(row[0]) + 1
                    succ = int(row[1]) + (0 if (failed or result_count <= 0) else 1)
                    emp = int(row[2]) + (1 if (not failed and result_count <= 0) else 0)
                    err = int(row[3]) + (1 if failed else 0)
                    ema_lat = (1 - alpha) * float(row[4]) + alpha * max(0.0, float(latency_ms))
                    ema_res = (1 - alpha) * float(row[5]) + alpha * float(max(0, result_count))
                    ema_auth = (1 - alpha) * float(row[6]) + alpha * max(0.0, min(1.0, float(avg_authority)))

                self._conn.execute(
                    """
                    INSERT OR REPLACE INTO engine_stats
                    (engine, total_calls, success_calls, empty_calls, error_calls,
                     ema_latency_ms, ema_results, ema_authority, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (eng, total, succ, emp, err, ema_lat, ema_res, ema_auth, now),
                )
                self._conn.commit()
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()

    def get_engine_weights(self) -> dict[str, float]:
        """Compute bounded adaptive reliability multipliers (0.4 .. 1.4) per engine."""
        if not self.enabled:
            return {}
        with self._lock:
            if self._conn is None:
                return {}
            try:
                rows = self._conn.execute(
                    "SELECT engine, total_calls, success_calls, error_calls, ema_latency_ms, ema_authority FROM engine_stats"
                ).fetchall()
            except sqlite3.Error:
                return {}

        weights: dict[str, float] = {}
        for eng, total, succ, err, ema_lat, ema_auth in rows:
            if total < 3:
                continue
            success_rate = succ / max(total, 1)
            error_rate = err / max(total, 1)
            # Latency penalty only above 2000ms
            lat_penalty = min(0.25, max(0.0, (ema_lat - 2000.0) / 12000.0))
            auth_boost = (float(ema_auth) - 0.5) * 0.4  # -0.16 .. +0.20
            w = 0.75 + 0.50 * success_rate - 0.40 * error_rate - lat_penalty + auth_boost
            weights[str(eng)] = round(max(0.4, min(1.4, w)), 3)
        return weights

    def _flush_pending_touches(self, table: str) -> None:
        if self._conn is None:
            return
        pending = self._pending_search_touch if table == "search_cache" else self._pending_page_touch
        if not pending:
            return
        key_col = "cache_key" if table == "search_cache" else "url_key"
        rows = [(ts, key) for key, ts in pending.items()]
        pending.clear()
        with contextlib.suppress(sqlite3.Error):
            self._conn.executemany(f"UPDATE {table} SET last_accessed = ? WHERE {key_col} = ?", rows)

    def invalidate_search(self) -> int:
        """Clear cached search results while leaving scraped page cache and engine stats intact."""
        with self._lock:
            if self._conn is None:
                return 0
            try:
                cnt = int(self._conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0])
                self._conn.execute("DELETE FROM search_cache")
                self._pending_search_touch.clear()
                self._conn.commit()
                return cnt
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()
                return 0

    def _evict_if_needed(self, table: str, max_entries: int) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._flush_pending_touches(table)
            now = time.time()
            self._conn.execute(f"DELETE FROM {table} WHERE expires_at < ?", (now,))
            cnt_row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            cnt = int(cnt_row[0]) if cnt_row else 0
            if cnt > max_entries:
                overflow = cnt - max_entries
                key_col = "cache_key" if table == "search_cache" else "url_key"
                self._conn.execute(
                    f"DELETE FROM {table} WHERE {key_col} IN "
                    f"(SELECT {key_col} FROM {table} ORDER BY last_accessed ASC LIMIT ?)",
                    (overflow,),
                )
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("PRAGMA incremental_vacuum(64)")

    def clear(self) -> dict[str, int]:
        """Clear both search and page cache tables and return removed counts."""
        with self._lock:
            if self._conn is None:
                return {"search_cleared": 0, "pages_cleared": 0}
            try:
                s_cnt = int(self._conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0])
                p_cnt = int(self._conn.execute("SELECT COUNT(*) FROM page_cache").fetchone()[0])
                self._conn.execute("DELETE FROM search_cache")
                self._conn.execute("DELETE FROM page_cache")
                self._pending_search_touch.clear()
                self._pending_page_touch.clear()
                self._conn.commit()
                return {"search_cleared": s_cnt, "pages_cleared": p_cnt}
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()
                return {"search_cleared": 0, "pages_cleared": 0}

    def stats(self) -> dict[str, Any]:
        """Return cache telemetry and storage counts."""
        s_entries = 0
        p_entries = 0
        e_tracked = 0
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    s_entries = int(self._conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0])
                    p_entries = int(self._conn.execute("SELECT COUNT(*) FROM page_cache").fetchone()[0])
                    e_tracked = int(self._conn.execute("SELECT COUNT(*) FROM engine_stats").fetchone()[0])
            s_hits = self._hits_search
            s_misses = self._misses_search
            p_hits = self._hits_page
            p_misses = self._misses_page
            reval_304 = self._revalidations_304
        return {
            "enabled": self.enabled,
            "db_path": self.db_path,
            "search_ttl_sec": self.search_ttl_sec,
            "scrape_ttl_sec": self.scrape_ttl_sec,
            "search_entries": s_entries,
            "page_entries": p_entries,
            "engines_tracked": e_tracked,
            "search_hits": s_hits,
            "search_misses": s_misses,
            "page_hits": p_hits,
            "page_misses": p_misses,
            "revalidations_304": reval_304,
        }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._flush_pending_touches("search_cache")
                    self._flush_pending_touches("page_cache")
                    self._conn.commit()
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None


_SERVER_CACHE_SINGLETON: RetrievalCache | None = None
_SERVER_CACHE_LOCK = threading.Lock()
_ATEXIT_REGISTERED = False


def _close_server_cache() -> None:
    """Flush and close the shared server cache singleton at interpreter exit."""
    global _SERVER_CACHE_SINGLETON
    with _SERVER_CACHE_LOCK:
        if _SERVER_CACHE_SINGLETON is not None:
            _SERVER_CACHE_SINGLETON.close()
            _SERVER_CACHE_SINGLETON = None


def get_server_cache() -> RetrievalCache:
    """Return shared server-level RetrievalCache instance."""
    global _SERVER_CACHE_SINGLETON, _ATEXIT_REGISTERED
    with _SERVER_CACHE_LOCK:
        if _SERVER_CACHE_SINGLETON is None:
            _SERVER_CACHE_SINGLETON = RetrievalCache()
            if not _ATEXIT_REGISTERED:
                atexit.register(_close_server_cache)
                _ATEXIT_REGISTERED = True
        return _SERVER_CACHE_SINGLETON
