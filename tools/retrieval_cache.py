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
import glob
import hashlib
import json
import logging
import math
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Self

from url_normalizer import normalize_url

logger = logging.getLogger(__name__)

DEFAULT_SEARCH_TTL_SEC = 900.0  # 15 minutes
DEFAULT_SCRAPE_TTL_SEC = 86400.0  # 24 hours
DEFAULT_MAX_SEARCH_ENTRIES = 2000
DEFAULT_MAX_PAGE_ENTRIES = 3000
DEFAULT_MAX_ENGINE_STATS = 500
DEFAULT_MAX_HTML_BYTES = 256_000
DEFAULT_MAX_CONTENT_BYTES = 512_000
DEFAULT_MAX_METADATA_BYTES = 65_536
DEFAULT_MAX_SEARCH_PAYLOAD_BYTES = 2_000_000
_CACHE_SCHEMA_VERSION = 1
_MAX_INIT_LOCK_RETRIES = 3
_MAX_QUARANTINE_FILES = 5
_ERROR_LOG_INTERVAL_SEC = 30.0
_CRITICAL_METADATA_KEYS = ("is_truncated", "scraped_max_length", "favicon")
_CORRUPT_ERROR_MARKERS = ("not a database", "malformed", "corrupt", "quick_check failed")
_LOCK_ERROR_MARKERS = ("locked", "busy")


def _coerce_finite_float(
    val: Any,
    default: float,
    *,
    minimum: float = 0.0,
    maximum: float | None = None,
) -> float:
    """Parse finite non-bool float and clamp cleanly."""
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = float(val)
    except ValueError, TypeError, OverflowError:
        return default
    if not math.isfinite(parsed):
        return default
    out = max(minimum, parsed)
    if maximum is not None:
        out = min(maximum, out)
    return out


def _parse_required_finite_float(val: Any) -> float | None:
    """Parse a DB numeric column strictly, returning None if missing/bool/non-finite."""
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except ValueError, TypeError, OverflowError:
        return None
    return parsed if math.isfinite(parsed) else None


def _coerce_bounded_int(
    val: Any,
    default: int,
    *,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    """Parse finite non-bool integer safely and clamp cleanly."""
    if val is None or isinstance(val, bool):
        out = default
    else:
        try:
            parsed = float(val)
            out = int(parsed) if math.isfinite(parsed) else default
        except ValueError, TypeError, OverflowError:
            out = default
    out = max(minimum, out)
    if maximum is not None:
        out = min(maximum, out)
    return out


def _is_sqlite_lock_error(exc: sqlite3.Error) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    return any(tok in msg for tok in _LOCK_ERROR_MARKERS)


def _is_sqlite_corrupt_error(exc: sqlite3.Error) -> bool:
    if _is_sqlite_lock_error(exc):
        return False
    if isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in _CORRUPT_ERROR_MARKERS)


def _truncate_utf8_bytes_checked(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate text to at most ``max_bytes`` UTF-8 bytes and report whether truncation occurred."""
    if not text or max_bytes <= 0:
        return "", bool(text)
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    return raw[:max_bytes].decode("utf-8", errors="ignore"), True


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate text to at most ``max_bytes`` UTF-8 bytes without splitting code points."""
    out, _ = _truncate_utf8_bytes_checked(text, max_bytes)
    return out


def _serialize_bounded_metadata(metadata: dict[str, Any] | None, *, force_truncated: bool = False) -> str:
    """Serialize metadata JSON within ``DEFAULT_MAX_METADATA_BYTES`` while preserving critical flags."""
    eff_meta: dict[str, Any] = dict(metadata) if isinstance(metadata, dict) else {}
    if force_truncated:
        eff_meta["is_truncated"] = True
    try:
        meta_json = json.dumps(eff_meta, ensure_ascii=False, default=str)
        if len(meta_json.encode("utf-8", errors="replace")) <= DEFAULT_MAX_METADATA_BYTES:
            return meta_json
    except TypeError, ValueError:
        pass

    preserved: dict[str, Any] = {k: eff_meta[k] for k in _CRITICAL_METADATA_KEYS if k in eff_meta}
    if "favicon" in preserved:
        fav = preserved["favicon"]
        if not isinstance(fav, str) or len(fav.encode("utf-8", errors="replace")) > 4096:
            preserved.pop("favicon", None)
    try:
        shed_json = json.dumps(preserved, ensure_ascii=False, default=str)
        if len(shed_json.encode("utf-8", errors="replace")) <= DEFAULT_MAX_METADATA_BYTES:
            return shed_json
    except TypeError, ValueError:
        pass

    minimal: dict[str, Any] = {}
    if "is_truncated" in eff_meta:
        minimal["is_truncated"] = bool(eff_meta["is_truncated"])
    if "scraped_max_length" in eff_meta and not isinstance(eff_meta["scraped_max_length"], bool):
        parsed_ml = _parse_required_finite_float(eff_meta["scraped_max_length"])
        if parsed_ml is not None:
            minimal["scraped_max_length"] = int(max(0.0, parsed_ml))
    return json.dumps(minimal, ensure_ascii=False)


def _prune_old_quarantines(db_path: str, max_keep: int = _MAX_QUARANTINE_FILES) -> None:
    """Retain only the newest ``max_keep`` quarantine snapshots for ``db_path``."""
    pattern = f"{glob.escape(db_path)}.corrupt.*"
    base_files: list[str] = []
    try:
        for path in glob.glob(pattern):
            if path.endswith(("-wal", "-shm", "-journal")):
                continue
            if os.path.isfile(path):
                base_files.append(path)
    except OSError:
        return
    if len(base_files) <= max_keep:
        return

    def _mtime(p: str) -> float:
        try:
            return os.path.getmtime(p)
        except OSError:
            return 0.0

    base_files.sort(key=_mtime, reverse=True)
    for stale in base_files[max_keep:]:
        for target in (stale, f"{stale}-wal", f"{stale}-shm", f"{stale}-journal"):
            with contextlib.suppress(OSError):
                if os.path.exists(target):
                    os.remove(target)


def _safe_str_limit(val: object, limit: int, default: str = "") -> str:
    text = val if isinstance(val, str) else (default if val is None else str(val))
    return text[:limit]


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    return _coerce_finite_float(raw, default, minimum=0.0)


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
            else _coerce_finite_float(search_ttl_sec, DEFAULT_SEARCH_TTL_SEC, minimum=0.0)
        )
        self.scrape_ttl_sec = (
            _env_float("SEARXNG_SCRAPE_CACHE_TTL", DEFAULT_SCRAPE_TTL_SEC)
            if scrape_ttl_sec is None
            else _coerce_finite_float(scrape_ttl_sec, DEFAULT_SCRAPE_TTL_SEC, minimum=0.0)
        )
        self.max_search_entries = _coerce_bounded_int(max_search_entries, DEFAULT_MAX_SEARCH_ENTRIES, minimum=100)
        self.max_page_entries = _coerce_bounded_int(max_page_entries, DEFAULT_MAX_PAGE_ENTRIES, minimum=100)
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
        self._last_error_log: dict[str, float] = {}

        if self.enabled:
            self._init_db()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def _log_db_error(self, op: str, exc: object, *, level: int = logging.WARNING) -> None:
        """Emit a rate-limited log entry for SQLite/corrupt-row issues."""
        now_m = time.monotonic()
        with self._lock:
            last = self._last_error_log.get(op, -_ERROR_LOG_INTERVAL_SEC - 1.0)
            if now_m - last < _ERROR_LOG_INTERVAL_SEC:
                return
            self._last_error_log[op] = now_m
        logger.log(level, "RetrievalCache %s failed: %s", op, exc)

    def _bump(self, attr: str, amount: int = 1) -> None:
        """Increment a telemetry counter atomically.

        The cache documents itself as thread-safe, but ``x += 1`` on a plain
        int attribute is a read-modify-write race: concurrent requests can
        lose counts. Take the (reentrant) lock so counters stay exact.
        """
        with self._lock:
            setattr(self, attr, getattr(self, attr) + amount)

    def _init_db(self) -> None:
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

        def _apply_pragmas(c: sqlite3.Connection, *, file_backed: bool) -> None:
            # auto_vacuum must be configured BEFORE journal_mode=WAL / table creation.
            if file_backed:
                for pragma in (
                    "PRAGMA auto_vacuum=INCREMENTAL",
                    "PRAGMA journal_mode=WAL",
                    "PRAGMA synchronous=NORMAL",
                    "PRAGMA mmap_size=0",
                ):
                    try:
                        c.execute(pragma)
                    except sqlite3.Error as p_exc:
                        self._log_db_error(f"pragma({pragma})", p_exc, level=logging.DEBUG)
            try:
                c.execute("PRAGMA cache_size=-2000")
            except sqlite3.Error as p_exc:
                self._log_db_error("pragma(cache_size)", p_exc, level=logging.DEBUG)

        def _open_and_init_file(path: str) -> sqlite3.Connection:
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            existed_nonempty = False
            try:
                existed_nonempty = os.path.isfile(path) and os.path.getsize(path) > 0
            except OSError:
                existed_nonempty = False

            conn = sqlite3.connect(path, check_same_thread=False, timeout=5.0)
            try:
                if existed_nonempty:
                    qc = conn.execute("PRAGMA quick_check(1)").fetchone()
                    if not qc or str(qc[0]).lower() != "ok":
                        raise sqlite3.DatabaseError(f"quick_check failed: {qc}")
                _apply_pragmas(conn, file_backed=True)
                conn.executescript(schema)
                try:
                    cur_ver_row = conn.execute("PRAGMA user_version").fetchone()
                    cur_ver = int(cur_ver_row[0]) if cur_ver_row else 0
                    if cur_ver < _CACHE_SCHEMA_VERSION:
                        conn.execute(f"PRAGMA user_version = {_CACHE_SCHEMA_VERSION}")
                except (sqlite3.Error, ValueError, TypeError) as v_exc:
                    self._log_db_error("user_version", v_exc, level=logging.DEBUG)
                conn.commit()
                return conn
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.close()
                raise

        def _open_memory() -> sqlite3.Connection:
            mem_conn = sqlite3.connect(":memory:", check_same_thread=False, timeout=5.0)
            try:
                _apply_pragmas(mem_conn, file_backed=False)
                mem_conn.executescript(schema)
                mem_conn.execute(f"PRAGMA user_version = {_CACHE_SCHEMA_VERSION}")
                mem_conn.commit()
                return mem_conn
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    mem_conn.close()
                raise

        def _quarantine_file(path: str) -> None:
            suffix = f"{int(time.time() * 1000)}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
            quarantine = f"{path}.corrupt.{suffix}"
            with contextlib.suppress(OSError):
                os.replace(path, quarantine)
            for side in ("-wal", "-shm", "-journal"):
                sidecar = f"{path}{side}"
                if os.path.exists(sidecar):
                    with contextlib.suppress(OSError):
                        os.replace(sidecar, f"{quarantine}{side}")
            _prune_old_quarantines(path)

        with self._lock:
            if self._conn is not None:
                return
            target = self.db_path
            if target == ":memory:":
                self._conn = _open_memory()
                return

            last_exc: Exception | None = None
            corrupt_detected = False
            for attempt in range(_MAX_INIT_LOCK_RETRIES):
                try:
                    self._conn = _open_and_init_file(target)
                    return
                except sqlite3.Error as exc:
                    last_exc = exc
                    if _is_sqlite_lock_error(exc):
                        if attempt + 1 < _MAX_INIT_LOCK_RETRIES:
                            time.sleep(0.05 * (attempt + 1))
                            continue
                        logger.warning(
                            "Cache DB %s remained locked after retries (%s); using in-memory cache without quarantining.",
                            target,
                            exc,
                        )
                        break
                    if _is_sqlite_corrupt_error(exc):
                        corrupt_detected = True
                        break
                    logger.warning("Cache DB %s init failed (%s); falling back to in-memory cache.", target, exc)
                    break
                except OSError as exc:
                    last_exc = exc
                    logger.warning("Cache DB %s unavailable (%s); falling back to in-memory cache.", target, exc)
                    break

            if corrupt_detected:
                logger.warning(
                    "Cache DB %s failed integrity check (%s); quarantining and recreating.", target, last_exc
                )
                _quarantine_file(target)
                try:
                    self._conn = _open_and_init_file(target)
                    return
                except (OSError, sqlite3.Error) as recreate_exc:
                    logger.warning(
                        "Failed to recreate fresh cache DB %s (%s); falling back to in-memory cache.",
                        target,
                        recreate_exc,
                    )

            self.db_path = ":memory:"
            self._conn = _open_memory()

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
        safesearch: str | int | None = "",
        language: str = "",
        base_url: str = "",
        ext_providers: Collection[str] = (),
    ) -> str:
        """Compute deterministic SHA-256 cache key for a search query dispatch."""
        cat_s = categories if isinstance(categories, str) else ""
        eng_s = engines if isinstance(engines, str) else ""
        tr_s = time_range if isinstance(time_range, str) else ""
        co_s = country if isinstance(country, str) else ""
        ss_s = "" if safesearch is None or isinstance(safesearch, bool) else str(safesearch).strip().lower()
        lang_s = language.strip().lower() if isinstance(language, str) else ""
        base_s = base_url.strip().rstrip("/").lower() if isinstance(base_url, str) else ""
        if isinstance(ext_providers, str):
            raw_ext: list[str] = [ext_providers]
        elif isinstance(ext_providers, Collection):
            raw_ext = [p for p in ext_providers if isinstance(p, str)]
        else:
            raw_ext = []
        ext_sorted = sorted({p.strip().lower() for p in raw_ext if p.strip()})

        canonical = json.dumps(
            {
                "q": " ".join((query if isinstance(query, str) else "").split()).lower(),
                "cat": ",".join(sorted(c.strip().lower() for c in cat_s.split(",") if c.strip())),
                "eng": ",".join(sorted(e.strip().lower() for e in eng_s.split(",") if e.strip())),
                "tr": tr_s.strip().lower(),
                "p": pageno,
                "c": count,
                "co": co_s.strip().lower(),
                "ss": ss_s,
                "lang": lang_s,
                "base": base_s,
                "ext": ext_sorted,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()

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
        if not self.enabled or self._conn is None:
            self._bump("_misses_search")
            return None
        eff_max_age: float | None = None
        if max_age_sec is not None:
            eff_max_age = _coerce_finite_float(max_age_sec, 0.0, minimum=0.0)
            if eff_max_age <= 0 and not allow_stale:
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
            except sqlite3.Error as exc:
                self._log_db_error("get_search", exc)
                self._bump("_misses_search")
                return None

            if not row:
                self._bump("_misses_search")
                return None

            payload_json, created_at, expires_at = row
            created_ts = _parse_required_finite_float(created_at)
            expires_ts = _parse_required_finite_float(expires_at)
            if created_ts is None or expires_ts is None:
                self._log_db_error("get_search.corrupt_timestamps", f"key={cache_key[:12]}")
                try:
                    self._conn.execute("DELETE FROM search_cache WHERE cache_key = ?", (cache_key,))
                    self._conn.commit()
                except sqlite3.Error as del_exc:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.rollback()
                    self._log_db_error("get_search.delete_corrupt", del_exc)
                self._pending_search_touch.pop(cache_key, None)
                self._bump("_misses_search")
                return None

            effective_exp = expires_ts
            if eff_max_age is not None:
                effective_exp = min(effective_exp, created_ts + eff_max_age)

            # Treat backward wall-clock skew and boundary equality as stale.
            is_stale = now < created_ts or now >= effective_exp
            if is_stale and not allow_stale:
                self._bump("_misses_search")
                return None

            try:
                data = json.loads(payload_json)
            except (json.JSONDecodeError, TypeError) as exc:
                self._log_db_error("get_search.corrupt_json", f"key={cache_key[:12]} err={exc}")
                try:
                    self._conn.execute("DELETE FROM search_cache WHERE cache_key = ?", (cache_key,))
                    self._conn.commit()
                except sqlite3.Error as del_exc:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.rollback()
                    self._log_db_error("get_search.delete_corrupt_json", del_exc)
                self._pending_search_touch.pop(cache_key, None)
                self._bump("_misses_search")
                return None

            if not isinstance(data, dict):
                self._log_db_error("get_search.non_dict_payload", f"key={cache_key[:12]}")
                try:
                    self._conn.execute("DELETE FROM search_cache WHERE cache_key = ?", (cache_key,))
                    self._conn.commit()
                except sqlite3.Error as del_exc:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.rollback()
                    self._log_db_error("get_search.delete_non_dict", del_exc)
                self._pending_search_touch.pop(cache_key, None)
                self._bump("_misses_search")
                return None

            # Buffer last_accessed updates to avoid synchronous SQLite commits on every read hit
            if not is_stale:
                self._pending_search_touch[cache_key] = now
                if len(self._pending_search_touch) >= 64:
                    try:
                        self._flush_pending_touches("search_cache")
                        self._conn.commit()
                    except sqlite3.Error as fl_exc:
                        with contextlib.suppress(sqlite3.Error):
                            self._conn.rollback()
                        self._log_db_error("get_search.flush_touches", fl_exc, level=logging.DEBUG)
            data["_cache_hit"] = True
            if is_stale:
                data["_stale"] = True
            else:
                self._bump("_hits_search")
            return data

    def put_search(self, cache_key: str, query: str, payload: dict[str, Any], ttl_sec: float | None = None) -> None:
        """Store search results in Layer 1 cache if valid and non-error."""
        if not self.enabled or self._conn is None or not isinstance(payload, dict):
            return
        if payload.get("error") or payload.get("partial") or payload.get("is_partial"):
            return
        results = payload.get("results")
        if not isinstance(results, list) or not results:
            return

        ttl = self.search_ttl_sec if ttl_sec is None else _coerce_finite_float(ttl_sec, 0.0, minimum=0.0)
        if ttl <= 0:
            return

        now = time.time()
        clean_payload = {k: v for k, v in payload.items() if k not in ("_cache_hit", "_stale")}
        try:
            encoded = json.dumps(clean_payload, ensure_ascii=False, default=str)
        except TypeError, ValueError:
            return
        if len(encoded.encode("utf-8", errors="replace")) > DEFAULT_MAX_SEARCH_PAYLOAD_BYTES:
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
                    (cache_key, _safe_str_limit(query, 500), encoded, now, now + ttl, now),
                )
                self._pending_search_touch.pop(cache_key, None)
                self._evict_if_needed("search_cache", self.max_search_entries)
                self._conn.commit()
            except sqlite3.Error as exc:
                self._log_db_error("put_search", exc)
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

        eff_max_age: float | None = None
        if max_age_sec is not None:
            eff_max_age = _coerce_finite_float(max_age_sec, 0.0, minimum=0.0)
            if eff_max_age <= 0 and not allow_stale:
                self._bump("_misses_page")
                return None

        url_key = normalize_url(url) or (url.strip() if isinstance(url, str) else "")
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
            except sqlite3.Error as exc:
                self._log_db_error("get_page", exc)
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

            fetched_ts = _parse_required_finite_float(fetched_at)
            expires_ts = _parse_required_finite_float(expires_at)
            if fetched_ts is None or expires_ts is None:
                self._log_db_error("get_page.corrupt_timestamps", f"url_key={url_key[:40]}")
                try:
                    self._conn.execute("DELETE FROM page_cache WHERE url_key = ?", (url_key,))
                    self._conn.commit()
                except sqlite3.Error as del_exc:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.rollback()
                    self._log_db_error("get_page.delete_corrupt", del_exc)
                self._pending_page_touch.pop(url_key, None)
                self._bump("_misses_page")
                return None

            effective_exp = expires_ts
            if eff_max_age is not None:
                effective_exp = min(effective_exp, fetched_ts + eff_max_age)

            # Treat backward wall-clock skew and boundary equality as stale.
            is_stale = now < fetched_ts or now >= effective_exp
            if is_stale and not allow_stale:
                self._bump("_misses_page")
                return None

            meta: dict[str, Any] = {}
            if metadata_json:
                try:
                    parsed_meta = json.loads(metadata_json)
                    if isinstance(parsed_meta, dict):
                        meta = parsed_meta
                except (json.JSONDecodeError, TypeError) as meta_exc:
                    self._log_db_error("get_page.corrupt_metadata", meta_exc, level=logging.DEBUG)

            if not is_stale:
                self._pending_page_touch[url_key] = now
                if len(self._pending_page_touch) >= 64:
                    try:
                        self._flush_pending_touches("page_cache")
                        self._conn.commit()
                    except sqlite3.Error as fl_exc:
                        with contextlib.suppress(sqlite3.Error):
                            self._conn.rollback()
                        self._log_db_error("get_page.flush_touches", fl_exc, level=logging.DEBUG)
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
                fetched_at=fetched_ts,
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
        ttl = self.scrape_ttl_sec if ttl_sec is None else _coerce_finite_float(ttl_sec, 0.0, minimum=0.0)
        if ttl <= 0:
            return

        url_key = normalize_url(url) or (url.strip() if isinstance(url, str) else "")
        if not url_key:
            return

        now = time.time()
        capped_content, content_truncated = _truncate_utf8_bytes_checked(content, DEFAULT_MAX_CONTENT_BYTES)
        if markdown:
            capped_markdown, md_truncated = _truncate_utf8_bytes_checked(markdown, DEFAULT_MAX_CONTENT_BYTES)
        else:
            capped_markdown, md_truncated = "", False
        capped_html = _truncate_utf8_bytes(raw_html, DEFAULT_MAX_HTML_BYTES) if raw_html else ""
        meta_json = _serialize_bounded_metadata(metadata, force_truncated=(content_truncated or md_truncated))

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
                        capped_content,
                        capped_markdown,
                        capped_html,
                        _safe_str_limit(title, 500),
                        _safe_str_limit(content_type or "html", 40, "html"),
                        _safe_str_limit(etag, 200),
                        _safe_str_limit(last_modified, 100),
                        meta_json,
                        now,
                        now + ttl,
                        now,
                    ),
                )
                self._pending_page_touch.pop(url_key, None)
                self._evict_if_needed("page_cache", self.max_page_entries)
                self._conn.commit()
            except sqlite3.Error as exc:
                self._log_db_error("put_page", exc)
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()

    def refresh_page_ttl(self, url: str, *, ttl_sec: float | None = None) -> None:
        """Bump fetched_at/expires_at after an HTTP 304 Not Modified revalidation."""
        if not self.enabled or self._conn is None:
            return
        url_key = normalize_url(url) or (url.strip() if isinstance(url, str) else "")
        ttl = self.scrape_ttl_sec if ttl_sec is None else _coerce_finite_float(ttl_sec, 0.0, minimum=0.0)
        if not url_key or ttl <= 0:
            return
        now = time.time()
        with self._lock:
            if self._conn is None:
                return
            try:
                cur = self._conn.execute(
                    "UPDATE page_cache SET fetched_at = ?, expires_at = ?, last_accessed = ? WHERE url_key = ?",
                    (now, now + ttl, now, url_key),
                )
                self._conn.commit()
                if cur.rowcount > 0:
                    self._pending_page_touch.pop(url_key, None)
                    self._bump("_revalidations_304")
            except sqlite3.Error as exc:
                self._log_db_error("refresh_page_ttl", exc)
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
        if not self.enabled or self._conn is None or not isinstance(engine, str) or not engine:
            return
        eng = engine.strip().lower()
        if not eng:
            return
        now = time.time()
        alpha = 0.2
        eff_lat = _coerce_finite_float(latency_ms, 0.0, minimum=0.0, maximum=120_000.0)
        eff_res = float(_coerce_bounded_int(result_count, 0, minimum=0))
        eff_auth = _coerce_finite_float(avg_authority, 0.5, minimum=0.0, maximum=1.0)
        succ_inc = 0 if (failed or eff_res <= 0) else 1
        emp_inc = 1 if (not failed and eff_res <= 0) else 0
        err_inc = 1 if failed else 0
        with self._lock:
            if self._conn is None:
                return
            try:
                self._conn.execute(
                    """
                    INSERT INTO engine_stats
                    (engine, total_calls, success_calls, empty_calls, error_calls,
                     ema_latency_ms, ema_results, ema_authority, updated_at)
                    VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(engine) DO UPDATE SET
                        total_calls = total_calls + 1,
                        success_calls = success_calls + excluded.success_calls,
                        empty_calls = empty_calls + excluded.empty_calls,
                        error_calls = error_calls + excluded.error_calls,
                        ema_latency_ms = ? * ema_latency_ms + ? * excluded.ema_latency_ms,
                        ema_results = ? * ema_results + ? * excluded.ema_results,
                        ema_authority = ? * ema_authority + ? * excluded.ema_authority,
                        updated_at = excluded.updated_at
                    """,
                    (
                        eng,
                        succ_inc,
                        emp_inc,
                        err_inc,
                        eff_lat,
                        eff_res,
                        eff_auth,
                        now,
                        1.0 - alpha,
                        alpha,
                        1.0 - alpha,
                        alpha,
                        1.0 - alpha,
                        alpha,
                    ),
                )
                cnt_row = self._conn.execute("SELECT COUNT(*) FROM engine_stats").fetchone()
                if cnt_row and int(cnt_row[0]) > DEFAULT_MAX_ENGINE_STATS:
                    overflow = int(cnt_row[0]) - DEFAULT_MAX_ENGINE_STATS
                    self._conn.execute(
                        "DELETE FROM engine_stats WHERE engine IN "
                        "(SELECT engine FROM engine_stats ORDER BY updated_at ASC LIMIT ?)",
                        (overflow,),
                    )
                self._conn.commit()
            except sqlite3.Error as exc:
                self._log_db_error("record_engine_observation", exc)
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
            except sqlite3.Error as exc:
                self._log_db_error("get_engine_weights", exc)
                return {}

            weights: dict[str, float] = {}
            corrupt_engines: list[Any] = []
            for eng, total, succ, err, ema_lat, ema_auth in rows:
                total_f = _parse_required_finite_float(total)
                succ_f = _parse_required_finite_float(succ)
                err_f = _parse_required_finite_float(err)
                if total_f is None or succ_f is None or err_f is None or total_f < 0 or succ_f < 0 or err_f < 0:
                    corrupt_engines.append(eng)
                    continue
                if total_f < 3:
                    continue
                success_rate = succ_f / max(total_f, 1.0)
                error_rate = err_f / max(total_f, 1.0)
                safe_lat = _coerce_finite_float(ema_lat, 0.0, minimum=0.0, maximum=120_000.0)
                safe_auth = _coerce_finite_float(ema_auth, 0.5, minimum=0.0, maximum=1.0)
                # Latency penalty only above 2000ms
                lat_penalty = min(0.25, max(0.0, (safe_lat - 2000.0) / 12000.0))
                auth_boost = (safe_auth - 0.5) * 0.4  # -0.20 .. +0.20
                w = 0.75 + 0.50 * success_rate - 0.40 * error_rate - lat_penalty + auth_boost
                weights[str(eng)] = round(max(0.4, min(1.4, w)), 3)

            if corrupt_engines:
                self._log_db_error("get_engine_weights.corrupt_rows", f"count={len(corrupt_engines)}")
                try:
                    self._conn.executemany("DELETE FROM engine_stats WHERE engine = ?", [(e,) for e in corrupt_engines])
                    self._conn.commit()
                except sqlite3.Error as del_exc:
                    with contextlib.suppress(sqlite3.Error):
                        self._conn.rollback()
                    self._log_db_error("get_engine_weights.delete_corrupt", del_exc)
            return weights

    def _flush_pending_touches(self, table: str) -> None:
        if self._conn is None:
            return
        pending = self._pending_search_touch if table == "search_cache" else self._pending_page_touch
        if not pending:
            return
        key_col = "cache_key" if table == "search_cache" else "url_key"
        rows = [(ts, key) for key, ts in pending.items()]
        try:
            self._conn.executemany(f"UPDATE {table} SET last_accessed = ? WHERE {key_col} = ?", rows)
        except sqlite3.Error as exc:
            self._log_db_error(f"flush_touches({table})", exc, level=logging.DEBUG)
        finally:
            # Touch timestamps are best-effort LRU hints; dropping them on a
            # failed write keeps the pending buffer bounded under DB errors.
            pending.clear()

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
                try:
                    self._conn.execute("PRAGMA incremental_vacuum")
                except sqlite3.Error as vac_exc:
                    self._log_db_error("invalidate_search.vacuum", vac_exc, level=logging.DEBUG)
                return cnt
            except sqlite3.Error as exc:
                self._log_db_error("invalidate_search", exc)
                with contextlib.suppress(sqlite3.Error):
                    self._conn.rollback()
                return 0

    def _evict_if_needed(self, table: str, max_entries: int, *, stale_grace_sec: float = 7 * 86400.0) -> None:
        with self._lock:
            if self._conn is None:
                return
            self._flush_pending_touches(table)
            now = time.time()
            # Retain recently expired entries for HTTP 304 revalidation and stale outage fallback.
            self._conn.execute(f"DELETE FROM {table} WHERE expires_at <= ?", (now - stale_grace_sec,))
            cnt_row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            cnt = int(cnt_row[0]) if cnt_row else 0
            if cnt > max_entries:
                overflow = cnt - max_entries
                key_col = "cache_key" if table == "search_cache" else "url_key"
                self._conn.execute(
                    f"DELETE FROM {table} WHERE {key_col} IN "
                    f"(SELECT {key_col} FROM {table} WHERE expires_at <= ? ORDER BY last_accessed ASC LIMIT ?)",
                    (now, overflow),
                )
                cnt_row = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                cnt = int(cnt_row[0]) if cnt_row else 0
                if cnt > max_entries:
                    overflow = cnt - max_entries
                    self._conn.execute(
                        f"DELETE FROM {table} WHERE {key_col} IN "
                        f"(SELECT {key_col} FROM {table} ORDER BY last_accessed ASC LIMIT ?)",
                        (overflow,),
                    )
                try:
                    self._conn.execute("PRAGMA incremental_vacuum(64)")
                except sqlite3.Error as vac_exc:
                    self._log_db_error(f"evict_vacuum({table})", vac_exc, level=logging.DEBUG)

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
                try:
                    self._conn.execute("PRAGMA incremental_vacuum")
                except sqlite3.Error as vac_exc:
                    self._log_db_error("clear.vacuum", vac_exc, level=logging.DEBUG)
                return {"search_cleared": s_cnt, "pages_cleared": p_cnt}
            except sqlite3.Error as exc:
                self._log_db_error("clear", exc)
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
                try:
                    s_entries = int(self._conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0])
                    p_entries = int(self._conn.execute("SELECT COUNT(*) FROM page_cache").fetchone()[0])
                    e_tracked = int(self._conn.execute("SELECT COUNT(*) FROM engine_stats").fetchone()[0])
                except sqlite3.Error as exc:
                    self._log_db_error("stats", exc, level=logging.DEBUG)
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
                try:
                    self._flush_pending_touches("search_cache")
                    self._flush_pending_touches("page_cache")
                    self._conn.commit()
                except sqlite3.Error as exc:
                    self._log_db_error("close.flush", exc, level=logging.DEBUG)
                try:
                    self._conn.close()
                except sqlite3.Error as exc:
                    self._log_db_error("close", exc, level=logging.DEBUG)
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
