#!/usr/bin/env python3
"""Unified Retrieval Service for SearXNG for Windows Next.

Implements the end-to-end logical pipeline:
Query Normalization -> Intent & Vertical Routing -> Deterministic Expansion ->
Parallel Multi-Query Search (+ Speculative Early-Scrape Pipelining & 2-Layer Cache) ->
URL Normalization -> Deduplication -> Adaptive RRF -> Lexical + Semantic Reranking ->
Optional Round-2 Gap Search -> Concurrent SSRF-Safe Scraping -> SimHash Mirror Collapse ->
Heading Passage Chunking -> Hybrid Passage Reranking + MMR Diversity ->
Budget/Byte/Token Enforcement -> GenAI Structured Response (json_ai / evidence_json).
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import json
import logging
import math
import os
import random
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
from typing import Any

from callable_compat import call_with_supported_kwargs, run_daemon_tasks, supported_kwargs
from content_extractor import extract_html_content, extract_links_and_assets, parse_iso_datetime
from cross_encoder_rerank import CrossEncoderReranker
from deduplication import ResultDeduplicator, deduplicate_scraped_mirrors
from engine_router import compute_vertical_boost, resolve_vertical_route
from external_engines import fetch_official_api_results, has_official_apis_configured
from lexical_rerank import LexicalReranker, MultilingualTokenizer
from passage_chunker import EvidencePassage, HeadingPassageChunker, HTMLMetadataExtractor, SecurityScanner
from query_pipeline import QueryProcessor
from rank_fusion import FusionConfig, ReciprocalRankFusion, ScoreComponents
from retrieval_cache import RetrievalCache
from retrieval_models import (
    BUDGETS,
    RetrievalResponse,
    RetrievalResultItem,
    classify_source_type,
    compute_source_quality,
    sanitize_error_text,
)
from semantic_rerank import SemanticReranker, apply_mmr_diversity, get_shared_semantic_reranker
from telemetry import get_telemetry
from url_normalizer import extract_domain, is_safe_retrieval_url, normalize_domain_list, normalize_url

logger = logging.getLogger(__name__)

_DEFAULT_WEIGHTS: dict[str, float] = {
    "fusion": 0.34,
    "lexical": 0.30,
    "semantic": 0.16,
    "source_quality": 0.12,
    "freshness": 0.08,
}

_INTENT_WEIGHTS: dict[str, dict[str, float]] = {
    "general": {"fusion": 0.48, "lexical": 0.24, "semantic": 0.14, "source_quality": 0.06, "freshness": 0.08},
    "factual": {"fusion": 0.48, "lexical": 0.24, "semantic": 0.14, "source_quality": 0.06, "freshness": 0.08},
    "local": {"fusion": 0.48, "lexical": 0.24, "semantic": 0.14, "source_quality": 0.06, "freshness": 0.08},
    "fresh": {"fusion": 0.28, "lexical": 0.24, "semantic": 0.14, "source_quality": 0.12, "freshness": 0.22},
    "news": {"fusion": 0.28, "lexical": 0.24, "semantic": 0.14, "source_quality": 0.12, "freshness": 0.22},
    "code": {"fusion": 0.30, "lexical": 0.34, "semantic": 0.15, "source_quality": 0.15, "freshness": 0.06},
    "howto": {"fusion": 0.30, "lexical": 0.34, "semantic": 0.15, "source_quality": 0.15, "freshness": 0.06},
    "academic": {"fusion": 0.30, "lexical": 0.26, "semantic": 0.20, "source_quality": 0.18, "freshness": 0.06},
    "research": {"fusion": 0.30, "lexical": 0.26, "semantic": 0.20, "source_quality": 0.18, "freshness": 0.06},
    "navigation": {"fusion": 0.46, "lexical": 0.28, "semantic": 0.12, "source_quality": 0.08, "freshness": 0.06},
}


class RetrievalService:
    """Unified service orchestrating high-quality retrieval for AI agents and LLMs."""

    # Class-level shared stateless components to prevent GC pressure and re-allocation
    _init_lock: threading.Lock = threading.Lock()
    _shared_query_processor: QueryProcessor | None = None
    _shared_deduplicator: ResultDeduplicator | None = None
    _shared_rank_fusion: ReciprocalRankFusion | None = None
    _shared_lexical_reranker: LexicalReranker | None = None
    _shared_passage_chunker: HeadingPassageChunker | None = None
    _shared_cross_encoder: CrossEncoderReranker | None = None
    _shared_semantic_reranker: SemanticReranker | None = None

    query_processor: QueryProcessor
    deduplicator: ResultDeduplicator
    rank_fusion: ReciprocalRankFusion
    lexical_reranker: LexicalReranker
    passage_chunker: HeadingPassageChunker
    cross_encoder: CrossEncoderReranker
    semantic_reranker: SemanticReranker

    def __init__(
        self,
        search_func: Callable[..., Any] | None = None,
        scrape_func: Callable[..., dict[str, Any]] | None = None,
        cross_encoder: CrossEncoderReranker | None = None,
        semantic_reranker: SemanticReranker | None = None,
        cache: RetrievalCache | None = None,
        score_weights: dict[str, float] | None = None,
    ) -> None:
        self.search_func = search_func or (lambda **kwargs: {"results": []})
        self.scrape_func = scrape_func
        self.cache = cache
        self._has_explicit_weights = False
        self.score_weights = dict(_DEFAULT_WEIGHTS)
        if score_weights:
            for k, v in score_weights.items():
                if (
                    k in self.score_weights
                    and isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and math.isfinite(float(v))
                    and float(v) >= 0.0
                ):
                    self.score_weights[k] = float(v)
                    self._has_explicit_weights = True

        with RetrievalService._init_lock:
            if RetrievalService._shared_query_processor is None:
                RetrievalService._shared_query_processor = QueryProcessor()
                RetrievalService._shared_deduplicator = ResultDeduplicator()
                RetrievalService._shared_rank_fusion = ReciprocalRankFusion(config=FusionConfig(rrf_k=20))
                RetrievalService._shared_lexical_reranker = LexicalReranker()
                RetrievalService._shared_passage_chunker = HeadingPassageChunker()

        assert RetrievalService._shared_query_processor is not None
        assert RetrievalService._shared_deduplicator is not None
        assert RetrievalService._shared_rank_fusion is not None
        assert RetrievalService._shared_lexical_reranker is not None
        assert RetrievalService._shared_passage_chunker is not None

        self.query_processor = RetrievalService._shared_query_processor
        self.deduplicator = RetrievalService._shared_deduplicator
        self.rank_fusion = RetrievalService._shared_rank_fusion
        self.lexical_reranker = RetrievalService._shared_lexical_reranker
        self.passage_chunker = RetrievalService._shared_passage_chunker
        shared_sem = get_shared_semantic_reranker()
        self.cross_encoder = cross_encoder or shared_sem.cross_encoder
        if semantic_reranker is not None:
            self.semantic_reranker = semantic_reranker
        elif cross_encoder is not None:
            self.semantic_reranker = SemanticReranker(cross_encoder=cross_encoder)
        else:
            self.semantic_reranker = shared_sem

    @staticmethod
    def _active_ext_providers() -> tuple[str, ...]:
        """Return sorted tuple of configured official BYO-key search API provider identifiers."""
        providers: list[str] = []
        if (os.environ.get("BRAVE_SEARCH_API_KEY") or "").strip():
            providers.append("brave_api")
        if (os.environ.get("GOOGLE_CSE_API_KEY") or "").strip() and (os.environ.get("GOOGLE_CSE_CX") or "").strip():
            providers.append("google_cse")
        if (os.environ.get("SERPER_API_KEY") or "").strip():
            providers.append("serper")
        return tuple(sorted(providers))

    def _fetch_query_results(self, **kwargs: Any) -> dict[str, Any]:
        """Fetch raw results using self.search_func with a bounded wall-clock timeout."""
        eff_timeout = self._safe_float(kwargs.get("timeout"), default=15.0, minimum=0.05)
        if "timeout" not in supported_kwargs(self.search_func, {"timeout": eff_timeout}):
            completed, errors, timed_out = run_daemon_tasks(
                [("search", lambda: call_with_supported_kwargs(self.search_func, **kwargs))],
                max_workers=1,
                timeout=eff_timeout,
                thread_prefix="sxng-search-guard",
            )
            if completed:
                res = completed[0][1]
            elif timed_out:
                return {"error": "Search query timed out", "results": []}
            elif errors:
                exc = errors[0][1]
                logger.warning("Search query failed: %s", sanitize_error_text(exc))
                return {"error": sanitize_error_text(exc), "results": []}
            else:
                return {"error": "Search query failed", "results": []}
        else:
            try:
                res = call_with_supported_kwargs(self.search_func, **kwargs)
            except Exception as exc:  # noqa: BLE001 - surface backend failures as partial results
                logger.warning("Search query failed: %s", sanitize_error_text(exc))
                return {"error": sanitize_error_text(exc), "results": []}

        if isinstance(res, dict):
            return res
        if isinstance(res, list):
            return {"results": res}
        return {"results": []}

    def _fetch_query_results_cached(
        self,
        *,
        max_age_sec: float | None = None,
        livecrawl: str = "preferred",
        country: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Execute search with optional Layer-1 SQLite cache + engine telemetry."""
        telemetry = get_telemetry()
        q_val = str(kwargs.get("query") or "")
        cats = str(kwargs.get("categories") or "")
        engs = str(kwargs.get("engines") or "")
        tr = str(kwargs.get("time_range") or "")
        pageno = self._safe_int(kwargs.get("pageno"), default=1, minimum=1)
        count = self._safe_int(kwargs.get("count"), default=15, minimum=1, maximum=100)
        safesearch = kwargs.get("safesearch")
        ss_val = "" if safesearch is None or isinstance(safesearch, bool) else str(safesearch).strip()
        lang_val = kwargs.get("language") if isinstance(kwargs.get("language"), str) else ""
        base_url_val = kwargs.get("base_url") if isinstance(kwargs.get("base_url"), str) else ""

        cache_key = ""
        official_active = has_official_apis_configured()
        ext_providers = self._active_ext_providers() if official_active else ()
        cache_enabled = self.cache is not None and self.cache.enabled
        use_cache = cache_enabled and livecrawl != "always"
        if use_cache and self.cache is not None:
            cache_key = self.cache.build_search_key(
                q_val,
                categories=cats,
                engines=engs,
                time_range=tr,
                pageno=pageno,
                count=count,
                country=country if official_active else "",
                safesearch=ss_val,
                language=lang_val,
                base_url=base_url_val,
                ext_providers=ext_providers,
            )
            cached = self.cache.get_search(cache_key, max_age_sec=max_age_sec)
            if cached is not None:
                telemetry.record_cache("search_hit")
                return cached
            telemetry.record_cache("search_miss")

        if livecrawl == "never":
            return {"results": [], "partial": True, "warnings": ["Cache miss with livecrawl=never"]}

        t_q = time.perf_counter()
        raw_res = self._fetch_query_results(**kwargs)
        q_elapsed_ms = (time.perf_counter() - t_q) * 1000.0
        if isinstance(raw_res, list):
            raw_res = {"results": raw_res}
        elif not isinstance(raw_res, dict):
            raw_res = {"results": []}

        # Optionally merge official BYO-key API results if configured, honoring remaining budget
        if official_active and not raw_res.get("error"):
            q_timeout = self._safe_float(kwargs.get("timeout"), default=4.0, minimum=0.1)
            rem_official = max(0.0, q_timeout - (q_elapsed_ms / 1000.0))
            if rem_official > 0.2:
                official_hits = fetch_official_api_results(
                    q_val,
                    count=min(count, 10),
                    time_range=tr,
                    country=country,
                    timeout=min(4.0, rem_official),
                )
                if official_hits:
                    existing_list = list(raw_res.get("results") or [])
                    raw_res = dict(raw_res)
                    raw_res["results"] = existing_list + official_hits

        if use_cache and self.cache is not None and cache_key:
            self.cache.put_search(cache_key, q_val, raw_res)

        # Record per-engine reliability observations whenever cache storage is enabled,
        # decoupled from use_cache so livecrawl="always" still updates engine health.
        if cache_enabled and self.cache is not None:
            by_eng: dict[str, list[dict[str, Any]]] = {}
            raw_result_list = raw_res.get("results")
            for r in raw_result_list if isinstance(raw_result_list, list) else ():
                if not isinstance(r, dict):
                    continue
                eng_names: list[str] = []
                single_eng = str(r.get("engine") or r.get("source") or "").strip().lower()
                if single_eng:
                    eng_names.append(single_eng)
                raw_engs = r.get("engines")
                if isinstance(raw_engs, (list, tuple, set)):
                    for e_item in raw_engs:
                        e_clean = str(e_item or "").strip().lower()
                        if e_clean and e_clean not in eng_names:
                            eng_names.append(e_clean)
                for eng in eng_names:
                    by_eng.setdefault(eng, []).append(r)
            for eng, rows in by_eng.items():
                avg_auth = sum(compute_source_quality(str(r.get("url") or "")) for r in rows) / max(len(rows), 1)
                self.cache.record_engine_observation(
                    eng,
                    latency_ms=q_elapsed_ms,
                    result_count=len(rows),
                    avg_authority=avg_auth,
                    failed=bool(raw_res.get("error")),
                )
            unresp = raw_res.get("unresponsive_engines")
            if isinstance(unresp, list):
                for entry in unresp:
                    eng_name = ""
                    if isinstance(entry, (list, tuple)) and entry:
                        eng_name = str(entry[0] or "").strip().lower()
                    elif isinstance(entry, str):
                        eng_name = entry.strip().lower()
                    if eng_name and eng_name not in by_eng:
                        self.cache.record_engine_observation(
                            eng_name,
                            latency_ms=q_elapsed_ms,
                            result_count=0,
                            avg_authority=0.5,
                            failed=True,
                        )

        # Stale-cache fallback only on actual upstream errors or unresponsive engines
        # (never misreport a legitimate 0-result query as stale).
        if use_cache and self.cache is not None and cache_key:
            live_results = raw_res.get("results")
            has_unresp = bool(raw_res.get("unresponsive_engines"))
            if raw_res.get("error") or (has_unresp and not (isinstance(live_results, list) and live_results)):
                stale_res = self.cache.get_search(cache_key, allow_stale=True)
                if stale_res and isinstance(stale_res.get("results"), list) and stale_res["results"]:
                    fallback = dict(stale_res)
                    fallback["partial"] = True
                    existing_w = list(fallback.get("warnings") or [])
                    msg = "Upstream rate-limited/unavailable; returned stale cached search results."
                    if msg not in existing_w:
                        existing_w.append(msg)
                    fallback["warnings"] = existing_w
                    telemetry.record_cache("search_hit")
                    return fallback

        return raw_res

    def _scrape_page(self, url: str, **kwargs: Any) -> dict[str, Any]:
        """Scrape page content using self.scrape_func with a bounded wall-clock timeout."""
        if not self.scrape_func:
            return {"error": "no scraper configured"}
        eff_timeout = self._safe_float(kwargs.get("timeout"), default=15.0, minimum=0.05)
        forwarded = dict(kwargs)
        forwarded["timeout"] = eff_timeout
        if "timeout" not in supported_kwargs(self.scrape_func, {"timeout": eff_timeout}):
            completed, errors, timed_out = run_daemon_tasks(
                [(url, lambda: call_with_supported_kwargs(self.scrape_func, url, **kwargs))],
                max_workers=1,
                timeout=eff_timeout,
                thread_prefix="sxng-scrape-guard",
            )
            if completed:
                return completed[0][1]
            if timed_out:
                return {"error": "Scrape timed out"}
            return {"error": sanitize_error_text(errors[0][1])} if errors else {"error": "Scrape failed"}
        try:
            return call_with_supported_kwargs(self.scrape_func, url, **forwarded)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Scrape page failed: %s", sanitize_error_text(exc))
            return {"error": sanitize_error_text(exc)}

    @staticmethod
    def _format_cached_page(
        entry: Any,
        url: str,
        *,
        output_format: str,
        include_images: bool,
    ) -> dict[str, Any]:
        body = entry.markdown if (output_format == "markdown" and entry.markdown) else entry.content
        meta = entry.metadata if isinstance(entry.metadata, dict) else {}
        images: list[str] = []
        if include_images:
            raw_images = meta.get("images")
            if isinstance(raw_images, list):
                images = [img for img in raw_images if isinstance(img, str)]
            if not images and entry.raw_html:
                images = list(extract_links_and_assets(entry.raw_html, base_url=entry.url or url).get("images") or [])
        return {
            "url": entry.url or url,
            "content": body,
            "markdown": entry.markdown or body,
            "raw_html": entry.raw_html,
            "title": entry.title,
            "images": images,
            "favicon": meta.get("favicon", ""),
            "_cache_hit": True,
        }

    def _scrape_page_cached(
        self,
        url: str,
        *,
        livecrawl: str = "preferred",
        max_age_sec: float | None = None,
        output_format: str = "markdown",
        include_images: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Scrape URL with Layer-2 SQLite TTL cache, ETag/304 revalidation, and Markdown/HTML enrichment."""
        telemetry = get_telemetry()
        use_cache = self.cache is not None and self.cache.enabled
        stale_entry = None
        req_max_len = self._safe_int(kwargs.get("max_length"), default=0, minimum=0)

        if use_cache and self.cache is not None and livecrawl != "always":
            cached = self.cache.get_page(url, max_age_sec=max_age_sec, allow_stale=True)
            if cached is not None:
                c_meta = cached.metadata if isinstance(cached.metadata, dict) else {}
                c_max_len = self._safe_int(c_meta.get("scraped_max_length"), default=0, minimum=0)
                c_truncated = bool(c_meta.get("is_truncated", False))
                too_short = req_max_len > 0 and c_truncated and c_max_len < req_max_len
                if not cached.is_stale and not too_short:
                    telemetry.record_cache("page_hit")
                    telemetry.record_scrape("cache_hit")
                    return self._format_cached_page(
                        cached, url, output_format=output_format, include_images=include_images
                    )
                if cached.is_stale and not too_short:
                    stale_entry = cached

        if livecrawl == "never":
            if stale_entry is not None and (max_age_sec is None):
                telemetry.record_cache("page_hit")
                return self._format_cached_page(
                    stale_entry, url, output_format=output_format, include_images=include_images
                )
            return {"url": url, "content": "", "error": "Cache miss with livecrawl=never"}

        telemetry.record_cache("page_miss")
        scrape_kwargs = dict(kwargs)
        if stale_entry is not None:
            if stale_entry.etag:
                scrape_kwargs["etag"] = stale_entry.etag
            if stale_entry.last_modified:
                scrape_kwargs["last_modified"] = stale_entry.last_modified

        res = self._scrape_page(url, **scrape_kwargs)
        if not isinstance(res, dict):
            res = {"error": "invalid scrape response"}

        # Handle HTTP 304 Not Modified revalidation
        if res.get("not_modified") and stale_entry is not None and self.cache is not None:
            self.cache.refresh_page_ttl(url)
            telemetry.record_scrape("cache_hit")
            return self._format_cached_page(
                stale_entry, url, output_format=output_format, include_images=include_images
            )

        err = res.get("error")
        if err:
            if livecrawl == "fallback" and stale_entry is not None:
                telemetry.record_scrape("cache_hit")
                return self._format_cached_page(
                    stale_entry, url, output_format=output_format, include_images=include_images
                )
            telemetry.record_scrape("blocked" if res.get("error_code") == "blocked" else "error")
            return res

        telemetry.record_scrape("success")
        content_val = str(res.get("content") or "").strip()
        raw_html = str(res.get("raw_html") or "")
        md_val = str(res.get("markdown") or "").strip()

        # Enrich Markdown / images / favicon if raw_html is available and markdown wasn't provided
        extracted_images = list(res.get("images") or [])
        extracted_favicon = str(res.get("favicon") or "")
        if raw_html and (not md_val or (include_images and not extracted_images)):
            parsed_html = extract_html_content(
                raw_html,
                url=url,
                output_format="markdown",
                include_links=True,
                include_images=include_images,
            )
            if not md_val and parsed_html.get("markdown"):
                md_val = str(parsed_html["markdown"])
            if include_images and not extracted_images:
                extracted_images = list(parsed_html.get("images") or [])
            if not extracted_favicon:
                extracted_favicon = str(parsed_html.get("favicon") or "")

        out: dict[str, Any] = dict(res)
        if md_val:
            out["markdown"] = md_val
            if output_format == "markdown":
                # Keep whichever is richer between scraper content and markdown extraction
                out["content"] = md_val if len(md_val) >= int(len(content_val) * 0.7) else content_val
        if include_images:
            out["images"] = extracted_images
        if extracted_favicon:
            out["favicon"] = extracted_favicon

        if use_cache and self.cache is not None and out.get("content"):
            self.cache.put_page(
                url,
                content=content_val or str(out["content"]),
                markdown=md_val or str(out["content"]),
                raw_html=raw_html,
                title=str(res.get("title") or ""),
                content_type=str(res.get("content_type") or "html"),
                etag=str(res.get("etag") or ""),
                last_modified=str(res.get("last_modified") or ""),
                metadata={
                    "images": extracted_images,
                    "favicon": extracted_favicon,
                    "scraped_max_length": req_max_len,
                    "is_truncated": bool(res.get("is_truncated", False)),
                },
            )

        return out

    def execute_retrieval(
        self,
        query: str,
        mode: str = "balanced",
        **kwargs: Any,
    ) -> RetrievalResponse:
        """Alias for search()."""
        return self.search(query=query, mode=mode, **kwargs)

    def _fetch_pages_concurrent(
        self,
        items: list[dict[str, Any]],
        max_pages: int,
        scrape_length: int,
        timeout: float,
        base_url: str | None = None,
        max_concurrency: int = 5,
        prefetched_by_url: dict[str, dict[str, Any]] | None = None,
        livecrawl: str = "preferred",
        max_age_sec: float | None = None,
        output_format: str = "markdown",
        include_images: bool = False,
    ) -> int:
        """Concurrently scrape top URLs with daemon threads and timeout protection.

        ``max_concurrency`` comes from the active retrieval budget so a mode can
        bound outbound requests instead of every mode hammering with a fixed 5.
        Reuses any speculative pre-scrape futures/results in ``prefetched_by_url``.
        Returns the number of scrape tasks that timed out.
        """
        if max_pages <= 0:
            return 0

        to_scrape = items[:max_pages]
        if not to_scrape:
            return 0

        safe_conc = max_concurrency if isinstance(max_concurrency, int) and not isinstance(max_concurrency, bool) else 3
        concurrency_limit = max(1, min(safe_conc, 10))
        sem = threading.Semaphore(min(len(to_scrape), concurrency_limit))
        cancel_event = threading.Event()
        deadline = time.monotonic() + max(0.05, timeout)

        def _apply_scrape_result(it: dict[str, Any], res: Any) -> None:
            err = res.get("error") if isinstance(res, dict) else "scrape error"
            content = (res.get("content") or "").strip() if isinstance(res, dict) else ""
            raw_html = res.get("raw_html") or "" if isinstance(res, dict) else ""
            if not err and content:
                it["raw_content"] = content
                it["raw_html"] = raw_html
                it["is_scraped"] = True
                if isinstance(res, dict):
                    if res.get("images"):
                        it["images"] = list(res["images"])
                    if res.get("favicon"):
                        it["favicon"] = str(res["favicon"])
            else:
                it["raw_content"] = ""
                it["is_scraped"] = False
                it["scrape_error"] = str(err or "empty content")

        def _worker(fut: Future, url: str) -> None:
            if cancel_event.is_set() or fut.cancelled():
                return
            with sem:
                if cancel_event.is_set() or fut.cancelled():
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    try:
                        fut.set_result({"content": "", "error": "Scrape timed out"})
                    except concurrent.futures.InvalidStateError, RuntimeError:
                        pass
                    return
                try:
                    if not is_safe_retrieval_url(url, resolve_dns=True):
                        if not fut.cancelled():
                            try:
                                fut.set_result({"content": "", "error": "Blocked unsafe or non-HTTP retrieval URL"})
                            except concurrent.futures.InvalidStateError, RuntimeError:
                                pass
                        return
                    kwargs: dict[str, Any] = {
                        "max_length": scrape_length,
                        "timeout": min(timeout, max(0.05, remaining)),
                    }
                    if base_url is not None:
                        kwargs["base_url"] = base_url
                    res = self._scrape_page_cached(
                        url,
                        livecrawl=livecrawl,
                        max_age_sec=max_age_sec,
                        output_format=output_format,
                        include_images=include_images,
                        **kwargs,
                    )
                    if not fut.cancelled():
                        try:
                            fut.set_result(res)
                        except concurrent.futures.InvalidStateError, RuntimeError:
                            pass
                except Exception as exc:  # noqa: BLE001 - keep other workers alive
                    if not fut.cancelled():
                        try:
                            fut.set_exception(exc)
                        except concurrent.futures.InvalidStateError, RuntimeError:
                            pass

        fut_map: dict[Future, list[dict[str, Any]]] = {}
        in_flight_by_url: dict[str, Future] = {}
        prefetched = prefetched_by_url or {}

        for it in to_scrape:
            target_url = str(it.get("url") or "").strip()
            if not target_url:
                continue
            if not is_safe_retrieval_url(target_url, resolve_dns=False):
                it["raw_content"] = ""
                it["is_scraped"] = False
                it["scrape_error"] = "Blocked unsafe or non-HTTP retrieval URL"
                continue

            norm_u = normalize_url(target_url) or target_url
            if norm_u in prefetched:
                cached_fut_or_dict = prefetched[norm_u]
                if isinstance(cached_fut_or_dict, Future):
                    fut_map.setdefault(cached_fut_or_dict, []).append(it)
                    in_flight_by_url[norm_u] = cached_fut_or_dict
                    continue
                if isinstance(cached_fut_or_dict, dict):
                    _apply_scrape_result(it, cached_fut_or_dict)
                    continue
            if norm_u in in_flight_by_url:
                fut_map[in_flight_by_url[norm_u]].append(it)
                continue

            fut: Future = Future()
            t = threading.Thread(
                target=_worker,
                args=(fut, target_url),
                name=f"retrieval-scrape-{target_url[:30]}",
                daemon=True,
            )
            t.start()
            in_flight_by_url[norm_u] = fut
            fut_map.setdefault(fut, []).append(it)

        if not fut_map:
            return 0

        done, not_done = concurrent.futures.wait(fut_map.keys(), timeout=max(0.0, deadline - time.monotonic()))
        if not_done:
            cancel_event.set()

        for fut in done:
            items_for_fut = fut_map[fut]
            try:
                res = fut.result()
                for it in items_for_fut:
                    _apply_scrape_result(it, res)
            except Exception as exc:  # noqa: BLE001
                for it in items_for_fut:
                    it["raw_content"] = ""
                    it["is_scraped"] = False
                    it["scrape_error"] = sanitize_error_text(exc)

        for fut in not_done:
            fut.cancel()
            for it in fut_map[fut]:
                it["raw_content"] = ""
                it["is_scraped"] = False
                it["scrape_error"] = "Scrape timed out"

        return len(not_done)

    def _start_speculative_scrapes(
        self,
        raw_results: list[dict[str, Any]],
        *,
        inc_domains: list[str],
        exc_domains: list[str],
        max_speculative: int,
        scrape_length: int,
        timeout: float,
        base_url: str | None,
        livecrawl: str,
        max_age_sec: float | None,
        output_format: str,
        include_images: bool,
        max_concurrency: int = 2,
    ) -> dict[str, Any]:
        """Dispatch speculative scrapes for Query-0 top safe hits while expanded queries run."""
        spec_map: dict[str, Any] = {}
        if not self.scrape_func or max_speculative <= 0 or not raw_results:
            return spec_map

        candidates: list[str] = []
        for r in raw_results:
            if not isinstance(r, dict):
                continue
            u = str(r.get("url") or "").strip()
            if not u:
                continue
            d = extract_domain(u)
            if inc_domains and not any(d == inc or d.endswith("." + inc) for inc in inc_domains):
                continue
            if exc_domains and any(d == exc or d.endswith("." + exc) for exc in exc_domains):
                continue
            if not is_safe_retrieval_url(u, resolve_dns=False):
                continue
            norm_u = normalize_url(u) or u
            if norm_u not in spec_map:
                spec_map[norm_u] = None
                candidates.append(u)
                if len(candidates) >= max_speculative:
                    break

        if not candidates:
            return {}

        sem = threading.Semaphore(max(1, min(max_concurrency, len(candidates))))

        def _spec_worker(fut: Future, target_url: str) -> None:
            if fut.cancelled():
                return
            with sem:
                if fut.cancelled():
                    return
                try:
                    if not is_safe_retrieval_url(target_url, resolve_dns=True):
                        if not fut.cancelled():
                            with contextlib.suppress(concurrent.futures.InvalidStateError, RuntimeError):
                                fut.set_result({"content": "", "error": "Blocked unsafe or non-HTTP retrieval URL"})
                        return
                    kwargs: dict[str, Any] = {"max_length": scrape_length, "timeout": timeout}
                    if base_url is not None:
                        kwargs["base_url"] = base_url
                    res = self._scrape_page_cached(
                        target_url,
                        livecrawl=livecrawl,
                        max_age_sec=max_age_sec,
                        output_format=output_format,
                        include_images=include_images,
                        **kwargs,
                    )
                    if not fut.cancelled():
                        with contextlib.suppress(concurrent.futures.InvalidStateError, RuntimeError):
                            fut.set_result(res)
                except Exception as exc:  # noqa: BLE001
                    if not fut.cancelled():
                        with contextlib.suppress(concurrent.futures.InvalidStateError, RuntimeError):
                            fut.set_exception(exc)

        out_futures: dict[str, Any] = {}
        for u in candidates:
            norm_u = normalize_url(u) or u
            fut: Future = Future()
            t = threading.Thread(
                target=_spec_worker,
                args=(fut, u),
                name=f"spec-scrape-{u[:24]}",
                daemon=True,
            )
            t.start()
            out_futures[norm_u] = fut
        return out_futures

    @staticmethod
    def _safe_int(value: Any, *, default: int, minimum: int, maximum: int | None = None) -> int:
        if isinstance(value, bool) or value is None:
            return default
        try:
            parsed = value if isinstance(value, int) else int(float(str(value).strip()))
        except ValueError, TypeError, OverflowError:
            return default
        if maximum is not None:
            return max(minimum, min(parsed, maximum))
        return max(minimum, parsed)

    @staticmethod
    def _safe_float(value: Any, *, default: float, minimum: float, maximum: float | None = None) -> float:
        if isinstance(value, bool) or value is None:
            return default
        try:
            parsed = float(value) if isinstance(value, (int, float)) else float(str(value).strip())
        except ValueError, TypeError, OverflowError:
            return default
        if not math.isfinite(parsed):
            return default
        if maximum is not None:
            return max(minimum, min(parsed, maximum))
        return max(minimum, parsed)

    @staticmethod
    def _coerce_pub_date(raw_pub_date: Any) -> str | None:
        if isinstance(raw_pub_date, bool) or raw_pub_date is None:
            return None
        try:
            iso_fn = getattr(raw_pub_date, "isoformat", None)
            if callable(iso_fn):
                return str(iso_fn())
            s = str(raw_pub_date).strip()
            return s or None
        except TypeError, ValueError, AttributeError, OSError:
            return str(raw_pub_date).strip() or None

    @staticmethod
    def _compute_freshness_score(query_freshness: str | None, pub_date_str: str | None) -> float:
        if not query_freshness or not pub_date_str:
            return 0.0
        if query_freshness.isdigit():
            return 1.0 if re.search(r"(?<!\d)" + re.escape(query_freshness) + r"(?!\d)", pub_date_str) else 0.3

        curr_year = str(datetime.now(UTC).year)
        parsed_dt = parse_iso_datetime(pub_date_str)
        if parsed_dt is not None:
            delta_days = (datetime.now(UTC) - parsed_dt).total_seconds() / 86400.0
            if (
                (query_freshness == "day" and -1.0 <= delta_days <= 3)
                or (query_freshness == "week" and -1.0 <= delta_days <= 14)
                or (query_freshness == "month" and -1.0 <= delta_days <= 45)
                or (query_freshness == "year" and -1.0 <= delta_days <= 400)
            ):
                return 1.0
            return 0.3

        m = re.search(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)", pub_date_str)
        if m:
            try:
                dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=UTC)
                delta_days = (datetime.now(UTC) - dt).total_seconds() / 86400.0
                if (
                    (query_freshness == "day" and -1.0 <= delta_days <= 3)
                    or (query_freshness == "week" and -1.0 <= delta_days <= 14)
                    or (query_freshness == "month" and -1.0 <= delta_days <= 45)
                    or (query_freshness == "year" and -1.0 <= delta_days <= 400)
                ):
                    return 1.0
                return 0.3
            except ValueError, OverflowError:
                pass
        if re.search(r"(?<!\d)" + curr_year + r"(?!\d)", pub_date_str):
            return 1.0
        return 0.3

    @staticmethod
    def _trim_results_for_budget(resp: RetrievalResponse, max_bytes: int) -> list[RetrievalResultItem] | None:
        """Return the longest leading slice of ``resp.results`` that fits ``max_bytes``.

        Dropping one result per iteration re-serialized the whole payload on
        every step, so an oversized response cost O(n) full JSON dumps. Each
        entry is already serialized inside ``resp.to_dict()``, so measuring its
        bytes once gives the exact cost of any kept prefix: the fixed
        non-result bytes plus the sum of the kept entries. The estimate is an
        upper bound (it still counts the separators of dropped entries), so an
        extra entry is confirmed with one real dump before it is discarded.
        """
        payload = resp.to_dict()
        raw_items = payload.get("results")
        if not isinstance(raw_items, list) or len(raw_items) <= 1:
            return None

        def _dumps_bytes(value: Any) -> int:
            return len(json.dumps(value, ensure_ascii=False, default=str).encode("utf-8", errors="replace"))

        sizes = [_dumps_bytes(item) for item in raw_items]
        overhead = _dumps_bytes(payload) - sum(sizes)
        budget = max_bytes - overhead
        if budget <= 0:
            return None

        keep = 0
        used = 0
        for size in sizes:
            if used + size > budget:
                break
            used += size
            keep += 1
        if keep < 1:
            return None

        if keep < len(sizes):
            trial = dict(payload)
            trial["results"] = list(raw_items[: keep + 1])
            if _dumps_bytes(trial) <= max_bytes:
                keep += 1
        return resp.results[:keep]

    @staticmethod
    def _enforce_max_response_bytes(resp: RetrievalResponse, max_bytes: int) -> None:
        """Trim serialized payload safely if it exceeds ``max_response_bytes``.

        Each trimming step records its warning before the next size check: a
        warning appended after the final check is part of the payload and could
        push the response back over the budget, and a step that trimmed without
        reporting left the client unable to tell that content had been dropped.
        """

        def _payload_bytes() -> int:
            return len(json.dumps(resp.to_dict(), ensure_ascii=False, default=str).encode("utf-8", errors="replace"))

        def _add_warning(message: str) -> None:
            if message not in resp.warnings:
                resp.warnings.append(message)

        if max_bytes <= 0 or _payload_bytes() <= max_bytes:
            return

        def _mark_partial() -> None:
            resp.partial = True
            resp.search.partial = True

        # Step 1: Drop raw_content from serialized output and clear items directly
        if resp.include_raw_content:
            resp.include_raw_content = False
            for item in resp.results:
                item.raw_content = ""
            _mark_partial()
            _add_warning("raw_content omitted to satisfy max_response_bytes budget.")
            if _payload_bytes() <= max_bytes:
                return

        # Step 2: Trim evidence passages from lowest-ranked items upward (incremental byte accounting)
        if any(item.evidence for item in resp.results):
            popped_evidence = False
            curr_bytes = _payload_bytes()
            for item in reversed(resp.results):
                while item.evidence and curr_bytes > max_bytes:
                    ev = item.evidence.pop()
                    ev_bytes = len(
                        json.dumps(ev.to_dict(), ensure_ascii=False, default=str).encode("utf-8", errors="replace")
                    )
                    curr_bytes -= ev_bytes
                    popped_evidence = True
                if curr_bytes <= max_bytes:
                    curr_bytes = _payload_bytes()
                    if curr_bytes <= max_bytes:
                        break
            if popped_evidence:
                _mark_partial()
                _add_warning("Evidence passages trimmed to satisfy max_response_bytes budget.")
            if _payload_bytes() <= max_bytes:
                return

        # Step 3: Trim snippets and trailing results
        for item in reversed(resp.results):
            if len(item.snippet) > 120 and _payload_bytes() > max_bytes:
                item.snippet = item.snippet[:120].rstrip() + "..."
        _mark_partial()
        _add_warning("Response truncated to enforce max_response_bytes budget.")
        if len(resp.results) > 1 and _payload_bytes() > max_bytes:
            trimmed_results = RetrievalService._trim_results_for_budget(resp, max_bytes)
            if trimmed_results is not None:
                resp.results = trimmed_results
        # Safety net: the estimate above can only under-drop, never over-drop,
        # but the hard limit is enforced here regardless.
        while len(resp.results) > 1 and _payload_bytes() > max_bytes:
            resp.results.pop()

    def search(
        self,
        query: str,
        mode: str = "balanced",
        count: int | None = None,
        categories: str = "",
        engines: str = "",
        time_range: str = "",
        include_domains: list[str] | str | None = None,
        exclude_domains: list[str] | str | None = None,
        pageno: int = 1,
        base_url: str | None = None,
        timeout: float | None = None,
        topic: str = "",
        category: str = "",
        country: str = "",
        start_date: str | None = None,
        end_date: str | None = None,
        include_text: list[str] | str | None = None,
        exclude_text: list[str] | str | None = None,
        chunks_per_source: int | None = None,
        max_tokens: int | None = None,
        include_raw_content: bool = False,
        include_images: bool = False,
        include_favicon: bool = False,
        output_format: str = "markdown",
        livecrawl: str = "preferred",
        max_age_hours: float | None = None,
        **kwargs: Any,
    ) -> RetrievalResponse:
        """Execute the end-to-end structured retrieval pipeline."""
        t0 = time.perf_counter()
        telemetry = get_telemetry()

        norm_mode = mode.strip().lower() if isinstance(mode, str) else "balanced"
        if norm_mode not in BUDGETS:
            norm_mode = "balanced"
        budget = BUDGETS[norm_mode]
        eff_timeout = budget.per_engine_timeout_ms / 1000.0
        caller_timeout: float | None = None
        if timeout is not None and not isinstance(timeout, bool):
            try:
                t_val = float(timeout)
                if math.isfinite(t_val) and t_val > 0:
                    eff_timeout = min(eff_timeout, t_val)
                    caller_timeout = t_val
            except ValueError, TypeError, OverflowError:
                pass
        max_deadline_s = budget.request_deadline_ms / 1000.0
        if caller_timeout is not None:
            max_deadline_s = min(max_deadline_s, caller_timeout)
        deadline_at = t0 + max_deadline_s
        eff_out_fmt = (
            "text" if isinstance(output_format, str) and output_format.strip().lower() == "text" else "markdown"
        )
        safe_categories = categories if isinstance(categories, str) else ""
        safe_engines = engines if isinstance(engines, str) else ""
        safe_time_range = time_range if isinstance(time_range, str) else ""
        safe_topic = topic if isinstance(topic, str) else ""
        safe_category = category if isinstance(category, str) else ""
        safe_country = country if isinstance(country, str) else ""
        safe_safesearch = kwargs.get("safesearch")
        if (
            safe_safesearch is not None
            and not isinstance(safe_safesearch, (int, str))
            or isinstance(safe_safesearch, bool)
        ):
            safe_safesearch = None
        elif isinstance(safe_safesearch, str):
            safe_safesearch = safe_safesearch.strip() or None
        raw_language = kwargs.get("language")
        safe_language = raw_language.strip() if isinstance(raw_language, str) else ""
        safe_start_date = self._coerce_pub_date(start_date)
        safe_end_date = self._coerce_pub_date(end_date)

        # 1. Query Normalization & Intent Classification
        safe_query = query if isinstance(query, str) else ""
        processed_q = self.query_processor.parse_and_normalize(safe_query)
        if not processed_q.clean_text:
            telemetry.record_request("/api/retrieval", norm_mode, (time.perf_counter() - t0) * 1000.0, error=True)
            return RetrievalResponse(
                query=processed_q,
                mode=norm_mode,
                warnings=["検索クエリが空です。"],
            )

        # Resolve vertical route (topic / Exa category / inferred intent)
        route = resolve_vertical_route(
            intent=processed_q.intent,
            topic=safe_topic,
            category=safe_category,
            query_text=processed_q.clean_text,
        )
        eff_categories = safe_categories.strip()
        auto_routed_categories = False
        if not eff_categories and not safe_engines.strip() and route.searx_categories:
            eff_categories = route.searx_categories
            auto_routed_categories = True

        explicit_inc_domains = set(processed_q.include_domains + normalize_domain_list(include_domains))
        all_exc_domains: list[str] = sorted(set(processed_q.exclude_domains + normalize_domain_list(exclude_domains)))
        # Vertical hints are advisory and must never override explicit caller include/exclude filters.
        hint_domains: list[str] = (
            list(route.include_domains_hint) if not explicit_inc_domains and not all_exc_domains else []
        )
        all_inc_domains: list[str] = sorted(explicit_inc_domains | set(hint_domains))

        # 2. Deterministic Query Expansion (budget-limited)
        expanded_q_list = self.query_processor.expand_query(processed_q, mode=norm_mode)
        all_search_queries = ([processed_q.clean_text] + expanded_q_list)[: max(1, budget.max_queries)]
        expanded_q_list = all_search_queries[1:]

        # 3. Multi-Query Search Execution (Primary -> Parallel Expansions + Speculative Scraping)
        query_runs: list[dict[str, Any]] = []
        executed_queries: list[str] = []
        engines_used_set: set[str] = set()
        warnings_list: list[str] = []
        is_partial = False
        direct_answers: list[str] = []
        infoboxes: list[Any] = []
        any_cache_hit = False

        # eff_timeout and deadline_at already computed above

        if isinstance(pageno, int) and not isinstance(pageno, bool):
            eff_pageno = max(1, pageno)
        else:
            try:
                eff_pageno = max(1, int(str(pageno)))
            except ValueError, TypeError, OverflowError:
                eff_pageno = 1

        max_age_sec: float | None = None
        if max_age_hours is not None and not isinstance(max_age_hours, bool):
            try:
                mh = float(max_age_hours)
                if math.isfinite(mh):
                    # Clamp to 10 years so 1e308 * 3600.0 cannot overflow to inf.
                    max_age_sec = max(0.0, min(mh, 87600.0) * 3600.0)
            except ValueError, TypeError, OverflowError:
                max_age_sec = None
        norm_livecrawl = livecrawl.strip().lower() if isinstance(livecrawl, str) else "preferred"
        if norm_livecrawl not in ("never", "fallback", "preferred", "always"):
            norm_livecrawl = "preferred"

        eff_filetype = processed_q.filetype or route.filetype_hint
        filetype_suffix = f" filetype:{eff_filetype}" if eff_filetype else ""

        def _build_search_args(q_str: str, rem_s: float) -> dict[str, Any]:
            dispatch_query = (
                f"{q_str}{filetype_suffix}" if filetype_suffix and "filetype:" not in q_str.lower() else q_str
            )
            args: dict[str, Any] = {
                "query": dispatch_query,
                "count": budget.max_results_per_query,
                "categories": eff_categories,
                "engines": safe_engines,
                "base_url": base_url,
                "timeout": max(0.05, min(eff_timeout, rem_s)),
            }
            if safe_time_range:
                args["time_range"] = safe_time_range
            if eff_pageno > 1:
                args["pageno"] = eff_pageno
            if safe_safesearch is not None:
                args["safesearch"] = safe_safesearch
            if safe_language:
                args["language"] = safe_language
            return args

        def _ingest_run_response(q_exec: str, raw_run_res: Any) -> list[dict[str, Any]]:
            nonlocal is_partial, any_cache_hit
            if isinstance(raw_run_res, list):
                raw_run_res = {"results": raw_run_res}
            elif not isinstance(raw_run_res, dict):
                raw_run_res = {"results": []}
            if raw_run_res.get("_cache_hit"):
                any_cache_hit = True
            if raw_run_res.get("error"):
                warnings_list.append(f"Query '{q_exec}' error: {sanitize_error_text(str(raw_run_res['error']))}")
                is_partial = True
            if raw_run_res.get("partial") or raw_run_res.get("is_partial"):
                is_partial = True
            raw_warnings = raw_run_res.get("warnings")
            if isinstance(raw_warnings, list):
                for w in raw_warnings:
                    w_str = str(w).strip()
                    if w_str and w_str not in warnings_list:
                        warnings_list.append(w_str)
            raw_results = raw_run_res.get("results") or []
            if not isinstance(raw_results, list):
                raw_results = []
            raw_answers = raw_run_res.get("answers")
            if isinstance(raw_answers, list):
                for ans in raw_answers:
                    ans_str = str(ans).strip()
                    if not ans_str or ans_str in direct_answers:
                        continue
                    if SecurityScanner.scan_for_injection(ans_str):
                        warn_msg = "Direct answer excluded due to suspected prompt injection."
                        if warn_msg not in warnings_list:
                            warnings_list.append(warn_msg)
                        continue
                    direct_answers.append(ans_str)
            raw_infoboxes = raw_run_res.get("infoboxes")
            if isinstance(raw_infoboxes, list):
                for ib in raw_infoboxes:
                    if ib in infoboxes:
                        continue
                    ib_json = json.dumps(ib, ensure_ascii=False, default=str)
                    if SecurityScanner.scan_for_injection(ib_json):
                        warn_msg = "Infobox excluded due to suspected prompt injection."
                        if warn_msg not in warnings_list:
                            warnings_list.append(warn_msg)
                        continue
                    infoboxes.append(ib)
            for r in raw_results:
                if isinstance(r, dict):
                    e = r.get("engine") or r.get("source")
                    if e:
                        engines_used_set.add(str(e))
                    if isinstance(r.get("engines"), (list, tuple)):
                        for eng_item in r["engines"]:
                            if eng_item:
                                engines_used_set.add(str(eng_item))
            query_runs.append({"query": q_exec, "results": raw_results})
            return raw_results

        # Execute primary query first (deterministic deadline gate + early scrape trigger)
        speculative_futures: dict[str, Any] = {}
        try:
            primary_q = all_search_queries[0]
            remaining_s = deadline_at - time.perf_counter()
            if remaining_s <= 0:
                warnings_list.append("Request deadline reached before primary query executed.")
                is_partial = True
            else:
                executed_queries.append(primary_q)
                t_primary_start = time.perf_counter()
                primary_res = self._fetch_query_results_cached(
                    max_age_sec=max_age_sec,
                    livecrawl=norm_livecrawl,
                    country=safe_country,
                    **_build_search_args(primary_q, remaining_s),
                )
                primary_elapsed_ms = (time.perf_counter() - t_primary_start) * 1000.0
                primary_hits = _ingest_run_response(primary_q, primary_res)

                # Automatic failover: if auto-routed categories succeeded with zero results, retry unrestricted
                remaining_s = deadline_at - time.perf_counter()
                if (
                    not primary_hits
                    and not primary_res.get("error")
                    and auto_routed_categories
                    and not safe_engines.strip()
                    and remaining_s > 0.5
                ):
                    eff_categories = ""
                    retry_args = _build_search_args(primary_q, remaining_s)
                    retry_res = self._fetch_query_results_cached(
                        max_age_sec=max_age_sec,
                        livecrawl=norm_livecrawl,
                        country=safe_country,
                        **retry_args,
                    )
                    primary_hits = _ingest_run_response(primary_q, retry_res)

                # Dispatch speculative early scrapes + parallel expanded queries concurrently
                remaining_s = deadline_at - time.perf_counter()
                if len(all_search_queries) > 1:
                    if remaining_s <= 0:
                        warnings_list.append("Request deadline reached before all query variants were executed.")
                        is_partial = True
                    else:
                        if budget.max_pages > 0 and self.scrape_func is not None and primary_hits:
                            speculative_futures = self._start_speculative_scrapes(
                                primary_hits,
                                inc_domains=all_inc_domains,
                                exc_domains=all_exc_domains,
                                max_speculative=min(2, budget.max_pages),
                                scrape_length=budget.max_total_chars,
                                timeout=max(0.05, min(float(budget.scrape_timeout_ms / 1000.0), remaining_s)),
                                base_url=base_url,
                                livecrawl=norm_livecrawl,
                                max_age_sec=max_age_sec,
                                output_format=eff_out_fmt,
                                include_images=include_images,
                                max_concurrency=budget.max_concurrency,
                            )

                        tail_queries = all_search_queries[1:]
                        use_stagger = primary_elapsed_ms > 50.0
                        if len(tail_queries) == 1:
                            q_tail = tail_queries[0]
                            if use_stagger and remaining_s > 0.5:
                                time.sleep(random.uniform(0.08, 0.15))
                            executed_queries.append(q_tail)
                            tail_res = self._fetch_query_results_cached(
                                max_age_sec=max_age_sec,
                                livecrawl=norm_livecrawl,
                                country=safe_country,
                                **_build_search_args(q_tail, max(0.05, deadline_at - time.perf_counter())),
                            )
                            _ingest_run_response(q_tail, tail_res)
                        else:
                            max_w = max(1, min(len(tail_queries), budget.max_concurrency))

                            def _make_tail_task(
                                q_exec: str, search_args: dict[str, Any], idx: int
                            ) -> Callable[[], dict[str, Any]]:
                                def _run() -> dict[str, Any]:
                                    if use_stagger and idx > 0:
                                        time.sleep(idx * random.uniform(0.08, 0.15))
                                    return self._fetch_query_results_cached(
                                        max_age_sec=max_age_sec,
                                        livecrawl=norm_livecrawl,
                                        country=safe_country,
                                        **search_args,
                                    )

                                return _run

                            tail_tasks = [
                                (q_tail, _make_tail_task(q_tail, _build_search_args(q_tail, remaining_s), idx))
                                for idx, q_tail in enumerate(tail_queries)
                            ]
                            completed_runs, failed_runs, timed_out_runs = run_daemon_tasks(
                                tail_tasks,
                                max_workers=max_w,
                                timeout=max(0.05, remaining_s),
                                thread_prefix="retrieval-query",
                            )
                            for q_tail, res in completed_runs:
                                executed_queries.append(q_tail)
                                _ingest_run_response(q_tail, res)
                            for q_tail, exc in failed_runs:
                                executed_queries.append(q_tail)
                                warnings_list.append(f"Query '{q_tail}' error: {sanitize_error_text(exc)}")
                                is_partial = True
                            if timed_out_runs:
                                is_partial = True
                                warnings_list.append("Request deadline reached while executing expanded queries.")

            # 4. Domain, Safety & Text Constraint Filtering
            def _filter_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
                out_runs: list[dict[str, Any]] = []
                for run in runs:
                    f_results: list[dict[str, Any]] = []
                    for r in run["results"]:
                        if not isinstance(r, dict):
                            continue
                        u = str(r.get("url") or "").strip()
                        if not u or not is_safe_retrieval_url(u, resolve_dns=False):
                            continue
                        d = extract_domain(u)
                        if all_inc_domains and not any(d == inc or d.endswith("." + inc) for inc in all_inc_domains):
                            continue
                        if all_exc_domains and any(d == exc or d.endswith("." + exc) for exc in all_exc_domains):
                            continue
                        f_results.append(r)
                    out_runs.append({"query": run["query"], "results": f_results})
                return out_runs

            filtered_runs = _filter_runs(query_runs)
            engine_weights = (
                self.cache.get_engine_weights() if (self.cache is not None and self.cache.enabled) else None
            )

            # 5. Reciprocal Rank Fusion & Cross-Query Deduplication
            fused_items = self.rank_fusion.fuse_query_runs(filtered_runs, engine_weights=engine_weights)
            if fused_items:
                fused_items = self.deduplicator.deduplicate(fused_items)

            # Parse requested count once before Round-2 check so count="0" skips Round 2 consistently
            parsed_count: int | None
            if count is None:
                parsed_count = None
            elif isinstance(count, int) and not isinstance(count, bool):
                parsed_count = max(0, count)
            elif isinstance(count, bool):
                parsed_count = None
            else:
                try:
                    parsed_count = max(0, int(str(count).strip()))
                except ValueError, TypeError, OverflowError:
                    parsed_count = None

            # 5b. Enforced Round-2 Gap Search (deep mode when Round 1 coverage is thin)
            ranking_query = processed_q.clean_no_quotes or processed_q.clean_text
            remaining_s = deadline_at - time.perf_counter()
            if (
                budget.max_search_rounds >= 2
                and len(executed_queries) < budget.max_queries
                and remaining_s > 2.5
                and (parsed_count is None or parsed_count != 0)
            ):
                eff_count_r2 = max(1, min(parsed_count if parsed_count is not None else 5, 100))
                need_round2 = len(fused_items) < max(3, eff_count_r2)
                if not need_round2 and fused_items:
                    # Check if top-3 snippets cover key query tokens
                    q_toks = set(MultilingualTokenizer.tokenize(ranking_query))
                    top_text = " ".join(f"{it.get('title') or ''} {it.get('content') or ''}" for it in fused_items[:3])
                    covered = len(q_toks & set(MultilingualTokenizer.tokenize(top_text)))
                    if q_toks and (covered / len(q_toks)) < 0.45:
                        need_round2 = True
                if need_round2:
                    # Construct targeted gap query with uncovered query tokens while
                    # preventing quote-stripping from injecting search operators.
                    safe_gap_base = (
                        processed_q.clean_text
                        if QueryProcessor._OPERATOR_TOKEN_RE.search(ranking_query)
                        else ranking_query
                    )
                    q_toks_ordered = MultilingualTokenizer.tokenize(ranking_query)
                    seen_toks = set(
                        MultilingualTokenizer.tokenize(
                            " ".join(f"{it.get('title') or ''} {it.get('content') or ''}" for it in fused_items[:3])
                        )
                    )
                    missing_toks = [t for t in q_toks_ordered if t not in seen_toks]
                    gap_suffix = (
                        "解説" if processed_q.language == "ja" else "指南" if processed_q.language == "zh" else "guide"
                    )
                    gap_q_raw = (
                        " ".join(missing_toks[:5]) if len(missing_toks) >= 2 else f"{safe_gap_base} {gap_suffix}"
                    )
                    gap_q = QueryProcessor._quote_unquoted_operators(gap_q_raw.strip())
                    if (
                        gap_q
                        and gap_q.lower() != ranking_query.lower()
                        and gap_q.lower() != processed_q.clean_text.lower()
                        and gap_q not in executed_queries
                    ):
                        executed_queries.append(gap_q)
                        r2_res = self._fetch_query_results_cached(
                            max_age_sec=max_age_sec,
                            livecrawl=norm_livecrawl,
                            country=safe_country,
                            **_build_search_args(gap_q, remaining_s),
                        )
                        _ingest_run_response(gap_q, r2_res)
                        filtered_runs = _filter_runs(query_runs)
                        fused_items = self.rank_fusion.fuse_query_runs(filtered_runs, engine_weights=engine_weights)
                        if fused_items:
                            fused_items = self.deduplicator.deduplicate(fused_items)

            actual_expanded_q_list = executed_queries[1:]

            if not fused_items:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                telemetry.record_request("/api/retrieval", norm_mode, elapsed_ms, error=is_partial)
                return RetrievalResponse(
                    query=processed_q,
                    mode=norm_mode,
                    expanded_queries=actual_expanded_q_list,
                    engines_used=sorted(engines_used_set),
                    partial=is_partial,
                    elapsed_ms=elapsed_ms,
                    results=[],
                    warnings=warnings_list,
                    answers=direct_answers,
                    infoboxes=infoboxes,
                    cache_hit=any_cache_hit,
                )

            candidate_items = fused_items[: budget.max_candidate_results]

            # 6. Stage-1 Lexical BM25 + Semantic Pre-Scrape Candidate Reranking (all <= 30 candidates)
            self.lexical_reranker.rerank(
                ranking_query,
                candidate_items,
                exact_phrases=processed_q.exact_phrases or None,
            )
            use_dedicated_ce = self.cross_encoder.is_available()
            self.semantic_reranker.score_candidates(
                ranking_query,
                candidate_items,
                skip_cross_encoder=use_dedicated_ce,
            )

            # 7. Compute Blended Composite Score (with intent-aware weights + vertical routing boost + freshness)
            eff_freshness_q = processed_q.freshness or ("month" if route.vertical == "news" else None)
            if self._has_explicit_weights:
                w = self.score_weights
            elif route.vertical == "general" and processed_q.intent == "research":
                w = _INTENT_WEIGHTS["general"]
            else:
                w = _INTENT_WEIGHTS.get(route.vertical) or _INTENT_WEIGHTS.get(processed_q.intent) or self.score_weights
            for item in candidate_items:
                comps: ScoreComponents = item["score_components"]
                dom = item.get("domain") or extract_domain(str(item.get("url") or ""))
                sq = min(1.0, compute_source_quality(dom) + compute_vertical_boost(dom, route))
                comps.source_quality = round(sq, 4)

                pub_date = self._coerce_pub_date(
                    item.get("published_date")
                    or item.get("published_at")
                    or item.get("publishedDate")
                    or item.get("pubdate")
                )
                fresh_score = self._compute_freshness_score(processed_q.freshness, pub_date)
                if not processed_q.freshness and eff_freshness_q and pub_date:
                    # Soft freshness nudge for news vertical without changing explicit-freshness semantics
                    fresh_score = round(self._compute_freshness_score(eff_freshness_q, pub_date) * 0.6, 4)
                comps.freshness = fresh_score

                composite_score = (
                    w["fusion"] * min(comps.fusion, 2.0)
                    + w["lexical"] * comps.lexical_relevance
                    + w["semantic"] * comps.semantic_relevance
                    + (w["source_quality"] + 0.0) * comps.source_quality
                    + (w["freshness"] + route.freshness_bias) * comps.freshness
                )
                item["score"] = composite_score

            candidate_items.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)

            # Optional Cross-Encoder reranking on top candidates (avoid running it twice when
            # semantic_reranker shares the same CrossEncoder instance).
            use_dedicated_ce = self.cross_encoder.is_available()
            if use_dedicated_ce:
                candidate_items = self.cross_encoder.rerank(
                    ranking_query,
                    candidate_items,
                    top_k=min(12, len(candidate_items)),
                )
                max_base = max((float(it.get("score") or 0.0) for it in candidate_items), default=1.0) or 1.0
                scored_slice: list[dict[str, Any]] = []
                unscored_tail: list[dict[str, Any]] = []
                for item in candidate_items:
                    ce_raw = item.get("cross_encoder_score")
                    if (
                        isinstance(ce_raw, (int, float))
                        and not isinstance(ce_raw, bool)
                        and math.isfinite(float(ce_raw))
                    ):
                        ce_norm = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, float(ce_raw)))))
                        base_norm = max(0.0, float(item.get("score") or 0.0)) / max_base
                        item["score"] = round(0.60 * ce_norm + 0.40 * base_norm, 4)
                        scored_slice.append(item)
                    else:
                        unscored_tail.append(item)
                scored_slice.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
                unscored_tail.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
                if unscored_tail:
                    # Normalize unscored tail strictly onto [0, min_scored] so scale mismatch
                    # never lets unscored items past top_k leapfrog scored items.
                    min_scored = float(scored_slice[-1]["score"]) if scored_slice else 1.0
                    max_unscored = max((float(it.get("score") or 0.0) for it in unscored_tail), default=1.0) or 1.0
                    for item in unscored_tail:
                        norm_u_score = max(0.0, float(item.get("score") or 0.0)) / max_unscored
                        item["score"] = round(min_scored * norm_u_score, 4)
                candidate_items = scored_slice + unscored_tail

            # Pre-scrape date / exclude_text filtering so matching items ranked #6-#10 can surface
            start_dt = parse_iso_datetime(safe_start_date) if safe_start_date else None
            if safe_start_date and start_dt is None:
                warnings_list.append(f"Ignoring unparseable start_date: {safe_start_date[:40]}")
            end_dt = parse_iso_datetime(safe_end_date) if safe_end_date else None
            if safe_end_date and end_dt is None:
                warnings_list.append(f"Ignoring unparseable end_date: {safe_end_date[:40]}")
            if end_dt is not None and safe_end_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", safe_end_date):
                end_dt = end_dt + timedelta(days=1) - timedelta(microseconds=1)
            if start_dt and end_dt and start_dt > end_dt:
                warnings_list.append("start_date is after end_date; returning empty results.")
                telemetry.record_request("/api/retrieval", norm_mode, (time.perf_counter() - t0) * 1000.0, error=True)
                return RetrievalResponse(
                    schema_version="1.0",
                    query=processed_q,
                    mode=norm_mode,
                    expanded_queries=actual_expanded_q_list,
                    engines_used=sorted(engines_used_set),
                    partial=is_partial,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    results=[],
                    warnings=warnings_list,
                    answers=direct_answers,
                    infoboxes=infoboxes,
                    cache_hit=any_cache_hit,
                    include_raw_content=include_raw_content,
                    include_images=include_images,
                    include_favicon=include_favicon,
                )

            inc_raw = [include_text] if isinstance(include_text, str) else list(include_text or [])
            exc_raw = [exclude_text] if isinstance(exclude_text, str) else list(exclude_text or [])
            inc_phrases = [p.strip().lower() for p in inc_raw if isinstance(p, str) and p.strip()]
            exc_phrases = [p.strip().lower() for p in exc_raw if isinstance(p, str) and p.strip()]

            if start_dt or end_dt or exc_phrases:
                pre_filtered: list[dict[str, Any]] = []
                for item in candidate_items:
                    p_str = self._coerce_pub_date(
                        item.get("published_date")
                        or item.get("published_at")
                        or item.get("publishedDate")
                        or item.get("pubdate")
                    )
                    if (start_dt or end_dt) and p_str:
                        p_dt = parse_iso_datetime(p_str)
                        if p_dt is not None and ((start_dt and p_dt < start_dt) or (end_dt and p_dt > end_dt)):
                            continue
                    if exc_phrases:
                        snip_low = (
                            f"{item.get('title') or ''}\n{item.get('content') or item.get('snippet') or ''}".lower()
                        )
                        if any(p in snip_low for p in exc_phrases):
                            continue
                    pre_filtered.append(item)
                candidate_items = pre_filtered

            # Cap results to requested count or budget limit
            if parsed_count is None:
                final_count = budget.max_candidate_results
            else:
                final_count = max(0, min(parsed_count, len(candidate_items)))

            # Apply MMR diversity lightly when candidate pool exceeds final_count
            if final_count > 0 and len(candidate_items) > final_count:
                selected_candidates = apply_mmr_diversity(
                    candidate_items[: max(final_count * 2, final_count + 4)],
                    score_getter=lambda x: float(x.get("score") or 0.0),
                    text_getter=lambda x: f"{x.get('title') or ''} {x.get('content') or x.get('snippet') or ''}",
                    limit=final_count,
                    lambda_param=0.84,
                )
            else:
                selected_candidates = candidate_items[:final_count]

            # 8. Speculative Scraping & SimHash Mirror Collapse
            if budget.max_pages > 0 and selected_candidates:
                remaining_s = deadline_at - time.perf_counter()
                if remaining_s > 0:
                    timed_out = self._fetch_pages_concurrent(
                        selected_candidates,
                        max_pages=budget.max_pages,
                        scrape_length=budget.max_total_chars,
                        timeout=max(0.05, min(float(budget.scrape_timeout_ms / 1000.0), remaining_s)),
                        base_url=base_url,
                        max_concurrency=budget.max_concurrency,
                        prefetched_by_url=speculative_futures,
                        livecrawl=norm_livecrawl,
                        max_age_sec=max_age_sec,
                        output_format=eff_out_fmt,
                        include_images=include_images,
                    )
                    if timed_out > 0:
                        warnings_list.append(f"{timed_out} page scrape(s) timed out.")
                        is_partial = True
                else:
                    warnings_list.append("Request deadline reached before page scraping.")
                    is_partial = True
        finally:
            for sf in speculative_futures.values():
                if isinstance(sf, Future) and not sf.done():
                    sf.cancel()

        if len(selected_candidates) > 1:
            selected_candidates = deduplicate_scraped_mirrors(selected_candidates)

        # Resolve effective CJK-aware char & passage budgets (supporting max_tokens & chunks_per_source)
        max_chars_cap = budget.max_total_chars
        eff_max_tokens: int | None = None
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0:
            eff_max_tokens = max_tokens

        per_page_passages = budget.max_passages_per_page
        if isinstance(chunks_per_source, int) and not isinstance(chunks_per_source, bool) and chunks_per_source > 0:
            per_page_passages = min(8, chunks_per_source)

        # Build RetrievalResultItems strictly respecting budget.max_total_passages & CJK-aware token budget
        final_result_items: list[RetrievalResultItem] = []
        total_passages_budget = budget.max_total_passages
        remaining_chars_budget = max(0, max_chars_cap)
        remaining_tokens_budget: float | None = float(eff_max_tokens) if eff_max_tokens is not None else None
        _cjk_re = re.compile(
            r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\uff00-\uffef]"
        )

        def _est_tok(s: str) -> float:
            if not s:
                return 0.0
            cjk = len(_cjk_re.findall(s))
            return cjk / 1.5 + (len(s) - cjk) / 4.0

        def _trim_to_token_budget(s: str, tok_rem: float) -> str:
            if tok_rem <= 0 or not s:
                return ""
            if _est_tok(s) <= tok_rem:
                return s
            lo, hi = 0, len(s)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if _est_tok(s[:mid]) <= tok_rem:
                    lo = mid
                else:
                    hi = mid - 1
            return s[:lo].rstrip()

        collected_images: list[str] = []

        for item in selected_candidates:
            url = str(item.get("url") or "")
            if not is_safe_retrieval_url(url, resolve_dns=False):
                continue
            norm_url = normalize_url(url)
            dom = item.get("domain") or extract_domain(url)
            src_type = classify_source_type(dom)

            raw_body = item.get("raw_content") or ""
            raw_html = item.get("raw_html") or ""
            snippet = str(item.get("content") or item.get("snippet") or "").strip()
            item_title = str(item.get("title") or "Untitled").strip()

            # Metadata extraction from HTML if present
            meta = HTMLMetadataExtractor.extract_metadata(raw_html, fallback_url=norm_url)
            raw_canonical = str(meta.get("canonical_url") or item.get("canonical_url") or "")
            canonical = (
                normalize_url(raw_canonical) if raw_canonical and is_safe_retrieval_url(raw_canonical) else norm_url
            )
            pub_at = self._coerce_pub_date(
                meta.get("published_at")
                or item.get("published_date")
                or item.get("publishedDate")
                or item.get("pubdate")
                or item.get("published_at")
            )
            upd_at = self._coerce_pub_date(meta.get("updated_at") or item.get("updated_at"))
            date_src = meta.get("date_source")
            date_conf = meta.get("date_confidence")

            # Enforce start_date / end_date filter when date is available
            if (start_dt or end_dt) and pub_at:
                p_dt = parse_iso_datetime(pub_at)
                if p_dt is not None:
                    if start_dt and p_dt < start_dt:
                        continue
                    if end_dt and p_dt > end_dt:
                        continue

            # Enforce include_text / exclude_text
            full_text_low = f"{item_title}\n{snippet}\n{raw_body}".lower()
            if inc_phrases and not all(p in full_text_low for p in inc_phrases):
                continue
            if exc_phrases and any(p in full_text_low for p in exc_phrases):
                continue

            source_id = f"src_{len(final_result_items) + 1:02d}"
            evidence_list: list[EvidencePassage] = []
            security_flags: list[str] = []

            for meta_flag in SecurityScanner.scan_for_injection(f"{item_title}\n{snippet}"):
                if meta_flag not in security_flags:
                    security_flags.append(meta_flag)
            if raw_body and "possible_prompt_injection" not in security_flags:
                for raw_flag in SecurityScanner.scan_for_injection(raw_body):
                    if raw_flag not in security_flags:
                        security_flags.append(raw_flag)

            if len(snippet) > remaining_chars_budget:
                snippet = snippet[:remaining_chars_budget].rstrip()
            if remaining_tokens_budget is not None:
                snippet = _trim_to_token_budget(snippet, remaining_tokens_budget)
                remaining_tokens_budget = max(0.0, remaining_tokens_budget - _est_tok(snippet))
            remaining_chars_budget = max(0, remaining_chars_budget - len(snippet))

            if (
                raw_body
                and total_passages_budget > 0
                and remaining_chars_budget > 0
                and (remaining_tokens_budget is None or remaining_tokens_budget > 0)
                and per_page_passages > 0
            ):
                target_p = min(per_page_passages, total_passages_budget)
                # Extract 2x candidate passages, then score semantically + select via MMR diversity
                cand_passages = self.passage_chunker.extract_evidence(
                    content=raw_body,
                    query=ranking_query,
                    source_id=source_id,
                    max_passages=max(target_p * 2, target_p),
                )
                if len(cand_passages) > 1:
                    sem_p_scores = self.semantic_reranker.score_texts(
                        ranking_query,
                        [f"{p.heading}\n{p.text}" for p in cand_passages],
                    )
                    max_bm25 = max((p.score for p in cand_passages if math.isfinite(p.score)), default=1.0) or 1.0
                    for p_obj, sem_sc in zip(cand_passages, sem_p_scores, strict=True):
                        base_p = p_obj.score if math.isfinite(p_obj.score) else 0.0
                        safe_sem = (
                            float(sem_sc)
                            if isinstance(sem_sc, (int, float))
                            and not isinstance(sem_sc, bool)
                            and math.isfinite(float(sem_sc))
                            else 0.0
                        )
                        norm_bm25 = base_p / max_bm25 if max_bm25 > 0 else 0.0
                        p_obj.score = round(0.55 * base_p + 0.45 * (safe_sem * max(max_bm25, 1.0)) + 0.1 * norm_bm25, 4)
                    passages = apply_mmr_diversity(
                        cand_passages,
                        score_getter=lambda p: p.score,
                        text_getter=lambda p: p.text,
                        limit=target_p,
                        lambda_param=0.76,
                    )
                    for p_idx, p_obj in enumerate(passages, start=1):
                        p_obj.id = f"{source_id}_p{p_idx:02d}"
                else:
                    passages = cand_passages[:target_p]

                for p in passages:
                    if remaining_chars_budget <= 0 or (
                        remaining_tokens_budget is not None and remaining_tokens_budget <= 0
                    ):
                        break
                    if len(p.text) > remaining_chars_budget:
                        if remaining_chars_budget < self.passage_chunker.config.min_chunk_chars:
                            break
                        p.text = p.text[:remaining_chars_budget].rstrip()
                        p.end_char = p.start_char + len(p.text)
                    if remaining_tokens_budget is not None and _est_tok(p.text) > remaining_tokens_budget:
                        trimmed = _trim_to_token_budget(p.text, remaining_tokens_budget)
                        if len(trimmed) < self.passage_chunker.config.min_chunk_chars:
                            break
                        p.text = trimmed
                        p.end_char = p.start_char + len(p.text)
                    evidence_list.append(p)
                    remaining_chars_budget = max(0, remaining_chars_budget - len(p.text))
                    if remaining_tokens_budget is not None:
                        remaining_tokens_budget = max(0.0, remaining_tokens_budget - _est_tok(p.text))
                    total_passages_budget -= 1
                    for f in p.security_flags:
                        if f not in security_flags:
                            security_flags.append(f)

            item_images = list(item.get("images") or []) if include_images else []
            for img_u in item_images:
                if img_u not in collected_images and len(collected_images) < 12:
                    collected_images.append(img_u)

            res_item = RetrievalResultItem(
                id=source_id,
                title=item_title,
                url=norm_url,
                canonical_url=canonical,
                domain=dom,
                published_at=pub_at,
                updated_at=upd_at,
                date_source=date_src,
                date_confidence=date_conf,
                source_type=src_type,
                score=float(item.get("score") or 0.0),
                score_components=item["score_components"],
                matched_queries=item.get("matched_queries") or [processed_q.clean_text],
                engines=item.get("engines") or [],
                snippet=snippet,
                evidence=evidence_list,
                security_flags=security_flags,
                duplicate_urls=item.get("duplicate_urls") or [],
                raw_content=raw_body,
                is_scraped=bool(item.get("is_scraped", False)),
                scrape_error=str(item.get("scrape_error") or ""),
                author=str(meta.get("author") or ""),
                favicon=str(item.get("favicon") or "") if include_favicon else "",
                images=item_images,
            )
            final_result_items.append(res_item)

        # Post-scrape evidence re-ranking: reorder scraped items using full-text evidence density
        # without unfairly burying unscraped items that were capped by max_pages.
        scraped_positions = [i for i, ri in enumerate(final_result_items) if ri.is_scraped and ri.evidence]
        if len(scraped_positions) >= 2:
            q_toks_ev = set(MultilingualTokenizer.tokenize(ranking_query))
            best_ev_raw = (
                max(
                    (
                        max((p.score for p in final_result_items[i].evidence if math.isfinite(p.score)), default=0.0)
                        for i in scraped_positions
                    ),
                    default=1.0,
                )
                or 1.0
            )
            max_ri_score = (
                max(
                    (
                        final_result_items[i].score
                        for i in scraped_positions
                        if math.isfinite(final_result_items[i].score)
                    ),
                    default=1.0,
                )
                or 1.0
            )
            for i in scraped_positions:
                ri = final_result_items[i]
                ev_peak = max((p.score for p in ri.evidence if math.isfinite(p.score)), default=0.0)
                ev_max = ev_peak / best_ev_raw if best_ev_raw > 0 else 0.0
                if q_toks_ev:
                    ev_text = " ".join(p.text for p in ri.evidence)
                    ev_cov = len(q_toks_ev & set(MultilingualTokenizer.tokenize(ev_text))) / len(q_toks_ev)
                else:
                    ev_cov = 0.0
                ev_quality = min(1.0, 0.55 * ev_max + 0.45 * ev_cov)
                base_ri = ri.score if math.isfinite(ri.score) else 0.0
                ri.score = round(0.78 * base_ri + 0.22 * max_ri_score * ev_quality, 4)
            final_result_items.sort(key=lambda x: x.score, reverse=True)
            for idx_new, ri in enumerate(final_result_items, start=1):
                new_id = f"src_{idx_new:02d}"
                ri.id = new_id
                for p_idx, p_obj in enumerate(ri.evidence, start=1):
                    p_obj.source_id = new_id
                    p_obj.id = f"{new_id}_p{p_idx:02d}"

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        response = RetrievalResponse(
            schema_version="1.0",
            query=processed_q,
            mode=norm_mode,
            expanded_queries=actual_expanded_q_list,
            engines_used=sorted(engines_used_set),
            partial=is_partial,
            elapsed_ms=elapsed_ms,
            results=final_result_items,
            warnings=warnings_list,
            answers=direct_answers,
            infoboxes=infoboxes,
            images=collected_images if include_images else [],
            cache_hit=any_cache_hit,
            include_raw_content=include_raw_content,
            include_images=include_images,
            include_favicon=include_favicon,
        )
        self._enforce_max_response_bytes(response, budget.max_response_bytes)
        telemetry.record_request("/api/retrieval", norm_mode, response.elapsed_ms, error=response.partial)
        return response


_RETRIEVAL_SERVICE_SINGLETON: RetrievalService | None = None
_SINGLETON_LOCK = threading.Lock()


def get_retrieval_service(
    search_func: Callable[..., Any] | None = None,
    scrape_func: Callable[..., dict[str, Any]] | None = None,
    cache: RetrievalCache | None = None,
) -> RetrievalService:
    """Get or create RetrievalService instance.

    If custom callables (search_func or scrape_func) are provided, a fresh
    thread-safe RetrievalService instance is returned to avoid cross-thread
    state mutation in multithreaded web environments. Otherwise, a shared
    singleton instance is returned.
    """
    global _RETRIEVAL_SERVICE_SINGLETON
    if search_func is not None or scrape_func is not None or cache is not None:
        return RetrievalService(search_func=search_func, scrape_func=scrape_func, cache=cache)
    with _SINGLETON_LOCK:
        if _RETRIEVAL_SERVICE_SINGLETON is None:
            _RETRIEVAL_SERVICE_SINGLETON = RetrievalService()
        return _RETRIEVAL_SERVICE_SINGLETON
