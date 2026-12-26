#!/usr/bin/env python3
"""Tavily & Exa Compatible HTTP API Handlers, Answer/Research Routes, and Optional Auth.

Exposes drop-in compatibility endpoints on the SearXNG server so GenAI
frameworks (LangChain, LlamaIndex, Dify, CrewAI, n8n, Open WebUI) can point
their Tavily or Exa base URL directly at this local instance.
"""

from __future__ import annotations

import contextlib
import math
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from callable_compat import call_with_supported_kwargs, run_daemon_tasks
from content_extractor import extract_html_title, markdown_to_plain_text
from crawler import crawl_site, find_similar, map_site
from llm_layer import OptionalLLMLayer
from passage_chunker import HeadingPassageChunker, SecurityScanner
from query_pipeline import QueryProcessor
from retrieval_cache import RetrievalCache
from retrieval_models import RetrievalResponse
from retrieval_service import RetrievalService
from searxng_client import get_configured_api_keys, verify_api_key
from semantic_rerank import get_shared_semantic_reranker
from telemetry import get_telemetry
from url_normalizer import is_safe_retrieval_url, normalize_domain_list, split_url_argument

_TAVILY_TIME_MAP: dict[str, str] = {
    "d": "day",
    "day": "day",
    "w": "week",
    "week": "week",
    "m": "month",
    "month": "month",
    "y": "year",
    "year": "year",
}

# Accepted livecrawl values; the value is used as a telemetry label and as a
# cache-control switch, so unknown client input must not become a new label.
_VALID_LIVECRAWL: frozenset[str] = frozenset({"always", "preferred", "fallback", "never"})


def _normalize_livecrawl(value: Any) -> str:
    """Clamp a client-supplied livecrawl value to the supported set.

    Unknown values historically behaved like ``preferred`` in the cache layer;
    mapping them explicitly keeps that behaviour while preventing unbounded
    metric label cardinality (memory growth) from arbitrary request strings.
    """
    val = str(value or "preferred").strip().lower()
    return val if val in _VALID_LIVECRAWL else "preferred"


# Re-export get_configured_api_keys / verify_api_key from stdlib-only searxng_client
# so auth logic has a single source of truth with zero transitive dependency risk.
_API_KEY_HELPERS = (get_configured_api_keys, verify_api_key)


def _validate_str_list(val: Any, field_name: str) -> tuple[list[str] | None, str | None]:
    """Validate optional string or list[str] API field; return (list_or_none, error_msg)."""
    if val is None:
        return None, None
    if isinstance(val, str):
        items = [part.strip() for part in val.split(",") if part.strip()]
        return items or None, None
    if isinstance(val, (list, tuple)):
        if any(not isinstance(x, str) for x in val):
            return None, f"Invalid field '{field_name}': all elements must be strings"
        items = [x.strip() for x in val if x.strip()]
        return items or None, None
    return None, f"Invalid field '{field_name}': expected array of strings"


def _validate_domain_arg(val: Any, field_name: str) -> tuple[list[str] | None, str | None]:
    parsed, err = _validate_str_list(val, field_name)
    if err is not None:
        return None, err
    return (normalize_domain_list(parsed) or None) if parsed else None, None


def _first_not_none(*values: Any) -> Any:
    for v in values:
        if v is not None:
            return v
    return None


def _coerce_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _coerce_int(val: Any, default: int, minimum: int, maximum: int) -> int:
    if val is None or val == "" or isinstance(val, bool):
        return default
    try:
        n = int(val)
    except ValueError, TypeError, OverflowError:
        return default
    return max(minimum, min(n, maximum))


def _coerce_float(val: Any, default: float | None, minimum: float, maximum: float) -> float | None:
    if val is None or val == "" or isinstance(val, bool):
        return default
    try:
        n = float(val)
    except ValueError, TypeError, OverflowError:
        return default
    if not math.isfinite(n):
        return default
    return max(minimum, min(n, maximum))


def _build_cached_scraper(
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None,
) -> Callable[..., dict[str, Any]]:
    """Wrap raw scrape_func with Layer-2 SQLite TTL cache for extract/crawl/findSimilar."""
    svc = RetrievalService(scrape_func=scrape_func, cache=cache)

    def _wrapped(
        url: str,
        *,
        livecrawl: str = "preferred",
        max_age_sec: float | None = None,
        output_format: str = "markdown",
        include_images: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return svc._scrape_page_cached(
            url,
            livecrawl=livecrawl,
            max_age_sec=max_age_sec,
            output_format=output_format,
            include_images=include_images,
            **kwargs,
        )

    return _wrapped


def handle_tavily_search(
    payload: dict[str, Any],
    *,
    search_func: Callable[..., dict[str, Any]],
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle Tavily ``POST /tavily/search`` requests."""
    t0 = time.perf_counter()
    req_id = uuid.uuid4().hex
    query = str(payload.get("query") or payload.get("q") or "").strip()
    if not query:
        return {"error": "Missing required field 'query'", "results": [], "request_id": req_id}, 400

    auto_params = _coerce_bool(payload.get("auto_parameters"), False)
    processed = QueryProcessor.parse_and_normalize(query)
    inferred = QueryProcessor.infer_auto_parameters(processed) if auto_params else {}

    raw_depth = str(payload.get("search_depth") or inferred.get("search_depth") or "basic").strip().lower()
    depth_to_mode = {
        "ultra-fast": "fast",
        "fast": "fast",
        "basic": "balanced",
        "balanced": "balanced",
        "advanced": "deep",
        "deep": "deep",
    }
    mode = depth_to_mode.get(raw_depth, "balanced")

    topic = str(payload.get("topic") or inferred.get("topic") or "general").strip().lower()
    max_results = _coerce_int(payload.get("max_results"), 5, 1, 50)
    chunks_per_source = _coerce_int(payload.get("chunks_per_source"), 3, 1, 8)
    max_tokens = _coerce_int(payload.get("max_tokens"), 0, 0, 32000) or None

    raw_inc_ans = payload.get("include_answer")
    ans_low = str(raw_inc_ans).strip().lower() if raw_inc_ans is not None else ""
    want_answer = bool(raw_inc_ans) and ans_low not in ("false", "0", "no", "off")
    ans_depth = "advanced" if ans_low == "advanced" else "basic"

    raw_inc_raw = payload.get("include_raw_content")
    raw_low = str(raw_inc_raw).strip().lower() if raw_inc_raw is not None else ""
    raw_fmt = "text" if raw_low == "text" else "markdown"
    want_raw = bool(raw_inc_raw) and raw_low not in ("false", "0", "no", "off")
    want_images = _coerce_bool(payload.get("include_images"), False)
    want_favicon = _coerce_bool(payload.get("include_favicon"), False)

    raw_tr = str(payload.get("time_range") or inferred.get("time_range") or "").strip().lower()
    time_range = _TAVILY_TIME_MAP.get(raw_tr, "")
    start_date = payload.get("start_date")
    end_date = payload.get("end_date")
    if not start_date and payload.get("days") is not None and not isinstance(payload.get("days"), bool):
        with contextlib.suppress(ValueError, TypeError, OverflowError):
            raw_days = float(payload["days"])
            if math.isfinite(raw_days):
                if raw_days <= 0:
                    return {
                        "error": "Invalid field 'days': must be a positive number",
                        "results": [],
                        "request_id": req_id,
                    }, 400
                days_val = min(int(raw_days), 3650)
                start_date = (datetime.now(UTC) - timedelta(days=days_val)).strftime("%Y-%m-%d")

    inc_doms, inc_err = _validate_domain_arg(payload.get("include_domains"), "include_domains")
    if inc_err:
        return {"error": inc_err, "results": [], "request_id": req_id}, 400
    exc_doms, exc_err = _validate_domain_arg(payload.get("exclude_domains"), "exclude_domains")
    if exc_err:
        return {"error": exc_err, "results": [], "request_id": req_id}, 400
    country = str(payload.get("country") or "").strip()

    svc = RetrievalService(search_func=search_func, scrape_func=scrape_func, cache=cache)
    resp: RetrievalResponse = svc.search(
        query=query,
        mode=mode,
        count=max_results,
        time_range=time_range,
        include_domains=inc_doms or None,
        exclude_domains=exc_doms or None,
        topic=topic,
        country=country,
        start_date=str(start_date) if start_date else None,
        end_date=str(end_date) if end_date else None,
        chunks_per_source=chunks_per_source,
        max_tokens=max_tokens,
        include_raw_content=want_raw,
        include_images=want_images,
        include_favicon=want_favicon,
    )

    answer_text: str | None = None
    if want_answer:
        llm = OptionalLLMLayer()
        synth = llm.synthesize_answer(query, resp.results, depth=ans_depth)
        answer_text = synth.get("answer") or None

    tavily_results: list[dict[str, Any]] = []
    for r in resp.results:
        content_str = "\n...\n".join(ev.text for ev in r.evidence) if r.evidence else r.snippet
        row: dict[str, Any] = {
            "title": r.title,
            "url": r.url,
            "content": content_str,
            "score": round(r.score, 4),
        }
        if r.published_at:
            row["published_date"] = r.published_at
        if want_raw:
            raw_body = r.raw_content or r.snippet
            row["raw_content"] = markdown_to_plain_text(raw_body) if raw_fmt == "text" else raw_body
        if want_favicon and r.favicon:
            row["favicon"] = r.favicon
        if r.security_flags:
            row["security_flags"] = list(r.security_flags)
        tavily_results.append(row)

    elapsed_sec = round(time.perf_counter() - t0, 3)
    get_telemetry().record_request("/tavily/search", mode, elapsed_sec * 1000.0, error=resp.partial)

    out: dict[str, Any] = {
        "query": query,
        "answer": answer_text,
        "images": list(resp.images) if want_images else [],
        "results": tavily_results,
        "response_time": elapsed_sec,
        "request_id": req_id,
    }
    if auto_params:
        out["auto_parameters"] = inferred
    if resp.partial:
        out["partial"] = True
    if resp.warnings:
        out["warnings"] = list(resp.warnings)
    return out, 200


def handle_tavily_extract(
    payload: dict[str, Any],
    *,
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle Tavily ``POST /tavily/extract`` requests for up to 20 URLs."""
    t0 = time.perf_counter()
    req_id = uuid.uuid4().hex
    raw_urls = payload.get("urls") or payload.get("url")
    if isinstance(raw_urls, str):
        url_list = split_url_argument(raw_urls)
    elif isinstance(raw_urls, list):
        url_list = [str(u).strip() for u in raw_urls if u and str(u).strip()]
    else:
        url_list = []

    if not url_list:
        return {
            "error": "Missing required field 'urls'",
            "results": [],
            "failed_results": [],
            "request_id": req_id,
        }, 400

    overflow_urls = url_list[20:]
    dedup_urls: list[str] = []
    seen_urls: set[str] = set()
    for u in url_list[:20]:
        if u not in seen_urls:
            seen_urls.add(u)
            dedup_urls.append(u)
    url_list_req = url_list[:20]
    fmt = "text" if str(payload.get("format") or "markdown").strip().lower() == "text" else "markdown"
    want_images = _coerce_bool(payload.get("include_images"), False)
    want_favicon = _coerce_bool(payload.get("include_favicon"), False)
    focus_q = str(payload.get("query") or "").strip()
    chunks_per_source = _coerce_int(payload.get("chunks_per_source"), 3, 1, 8)
    max_length = _coerce_int(payload.get("max_length"), 25000, 500, 50000)
    cached_scraper = _build_cached_scraper(scrape_func, cache)
    chunker = HeadingPassageChunker()
    reranker = get_shared_semantic_reranker()

    def _extract_one(target_u: str) -> dict[str, Any]:
        if not is_safe_retrieval_url(target_u, resolve_dns=True):
            return {"error": "Blocked unsafe or non-HTTP URL (SSRF protection)"}
        res = cached_scraper(
            target_u,
            output_format=fmt,
            include_images=want_images,
            max_length=max_length,
            timeout=10.0,
        )
        return res if isinstance(res, dict) else {"error": "invalid scrape response"}

    fetched: dict[str, dict[str, Any]] = {}
    batch_timeout = min(30.0, max(12.5, 5.0 + 2.0 * len(dedup_urls)))
    completed, errors, timed_out = run_daemon_tasks(
        [(u, lambda target_u=u: _extract_one(target_u)) for u in dedup_urls],
        max_workers=min(5, len(dedup_urls)),
        timeout=batch_timeout,
        thread_prefix="tavily-extract",
    )
    for u_res, data_res in completed:
        fetched[u_res] = data_res
    for u_res, _exc in errors:
        fetched[u_res] = {"error": "Extract failed due to internal error"}
    for u_res in timed_out:
        fetched[u_res] = {"error": "Extract timed out"}

    ok_results: list[dict[str, Any]] = []
    failed_results: list[dict[str, Any]] = []
    for u in url_list_req:
        res = fetched.get(u, {"error": "Extract failed"})
        err = res.get("error")
        content = str(res.get("content") or "").strip()
        if err or not content:
            failed_results.append({"url": u, "error": str(err or "No extractable content")})
            continue

        if fmt == "text":
            content = markdown_to_plain_text(content)
        if focus_q:
            passages = chunker.extract_evidence(content, query=focus_q, source_id="ext", max_passages=chunks_per_source)
            if passages:
                scores = reranker.score_texts(focus_q, [p.text for p in passages])
                ranked = [p for p, _ in sorted(zip(passages, scores, strict=True), key=lambda x: x[1], reverse=True)]
                content = "\n\n---\n\n".join(p.text for p in ranked)

        content = content[:max_length]
        sec_flags = SecurityScanner.scan_for_injection(content)
        row: dict[str, Any] = {"url": u, "raw_content": content}
        if want_images:
            row["images"] = list(res.get("images") or [])
        if want_favicon and res.get("favicon"):
            row["favicon"] = str(res["favicon"])
        if sec_flags:
            row["security_flags"] = sec_flags
        ok_results.append(row)
    for u_over in overflow_urls:
        failed_results.append({"url": u_over, "error": "Exceeds maximum of 20 URLs per request"})

    elapsed_sec = round(time.perf_counter() - t0, 3)
    get_telemetry().record_request(
        "/tavily/extract", fmt, elapsed_sec * 1000.0, error=bool(failed_results and not ok_results)
    )
    return {
        "results": ok_results,
        "failed_results": failed_results,
        "response_time": elapsed_sec,
        "request_id": req_id,
    }, 200


def handle_tavily_crawl(
    payload: dict[str, Any],
    *,
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle Tavily ``POST /tavily/crawl`` requests."""
    req_id = uuid.uuid4().hex
    url = str(payload.get("url") or "").strip()
    if not url:
        return {"error": "Missing required field 'url'", "results": [], "request_id": req_id}, 400

    sel_paths, err_sp = _validate_str_list(payload.get("select_paths"), "select_paths")
    if err_sp:
        return {"error": err_sp, "results": [], "request_id": req_id}, 400
    exc_paths, err_ep = _validate_str_list(payload.get("exclude_paths"), "exclude_paths")
    if err_ep:
        return {"error": err_ep, "results": [], "request_id": req_id}, 400
    sel_doms, err_sd = _validate_domain_arg(payload.get("select_domains"), "select_domains")
    if err_sd:
        return {"error": err_sd, "results": [], "request_id": req_id}, 400
    exc_doms, err_ed = _validate_domain_arg(payload.get("exclude_domains"), "exclude_domains")
    if err_ed:
        return {"error": err_ed, "results": [], "request_id": req_id}, 400

    cached_scraper = _build_cached_scraper(scrape_func, cache)
    fmt = "text" if str(payload.get("format") or "markdown").strip().lower() == "text" else "markdown"
    res = crawl_site(
        url,
        scrape_func=cached_scraper,
        instructions=str(payload.get("instructions") or ""),
        max_depth=_coerce_int(payload.get("max_depth"), 1, 1, 3),
        max_breadth=_coerce_int(payload.get("max_breadth"), 15, 1, 50),
        limit=_coerce_int(payload.get("limit"), 10, 1, 30),
        select_paths=sel_paths,
        exclude_paths=exc_paths,
        select_domains=sel_doms,
        exclude_domains=exc_doms,
        allow_external=_coerce_bool(payload.get("allow_external"), False),
        output_format=fmt,
        chunks_per_source=_coerce_int(payload.get("chunks_per_source"), 3, 1, 8),
    )
    res["request_id"] = req_id
    status = 400 if res.get("error") and "SSRF" in str(res.get("error")) else 200
    get_telemetry().record_request(
        "/tavily/crawl", fmt, float(res.get("response_time") or 0.0) * 1000.0, error=status != 200
    )
    return res, status


def handle_tavily_map(
    payload: dict[str, Any],
    *,
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle Tavily ``POST /tavily/map`` requests."""
    req_id = uuid.uuid4().hex
    url = str(payload.get("url") or "").strip()
    if not url:
        return {"error": "Missing required field 'url'", "results": [], "request_id": req_id}, 400

    sel_paths, err_sp = _validate_str_list(payload.get("select_paths"), "select_paths")
    if err_sp:
        return {"error": err_sp, "results": [], "request_id": req_id}, 400
    exc_paths, err_ep = _validate_str_list(payload.get("exclude_paths"), "exclude_paths")
    if err_ep:
        return {"error": err_ep, "results": [], "request_id": req_id}, 400
    sel_doms, err_sd = _validate_domain_arg(payload.get("select_domains"), "select_domains")
    if err_sd:
        return {"error": err_sd, "results": [], "request_id": req_id}, 400
    exc_doms, err_ed = _validate_domain_arg(payload.get("exclude_domains"), "exclude_domains")
    if err_ed:
        return {"error": err_ed, "results": [], "request_id": req_id}, 400

    cached_scraper = _build_cached_scraper(scrape_func, cache)
    res = map_site(
        url,
        scrape_func=cached_scraper,
        instructions=str(payload.get("instructions") or ""),
        max_depth=_coerce_int(payload.get("max_depth"), 1, 1, 3),
        max_breadth=_coerce_int(payload.get("max_breadth"), 20, 1, 50),
        limit=_coerce_int(payload.get("limit"), 50, 1, 100),
        select_paths=sel_paths,
        exclude_paths=exc_paths,
        select_domains=sel_doms,
        exclude_domains=exc_doms,
        allow_external=_coerce_bool(payload.get("allow_external"), False),
    )
    res.pop("_prefetched_pages", None)
    res["request_id"] = req_id
    status = 400 if res.get("error") and "SSRF" in str(res.get("error")) else 200
    get_telemetry().record_request(
        "/tavily/map", "map", float(res.get("response_time") or 0.0) * 1000.0, error=status != 200
    )
    return res, status


def _format_exa_results(
    resp: RetrievalResponse,
    *,
    contents_cfg: dict[str, Any] | bool | None,
    query: str,
) -> list[dict[str, Any]]:
    want_text = False
    want_highlights = False
    want_summary = False
    text_max_chars = 12000
    highlights_per_url = 3

    if contents_cfg is True:
        want_text = True
    elif isinstance(contents_cfg, dict):
        t_cfg = contents_cfg.get("text")
        if t_cfg is True or isinstance(t_cfg, dict):
            want_text = True
            if isinstance(t_cfg, dict) and t_cfg.get("maxCharacters"):
                text_max_chars = _coerce_int(t_cfg.get("maxCharacters"), 12000, 200, 50000)
        h_cfg = contents_cfg.get("highlights")
        if h_cfg is True or isinstance(h_cfg, dict):
            want_highlights = True
            if isinstance(h_cfg, dict) and h_cfg.get("numSentences"):
                highlights_per_url = _coerce_int(h_cfg.get("numSentences"), 3, 1, 8)
        s_cfg = contents_cfg.get("summary")
        if s_cfg is True or isinstance(s_cfg, dict):
            want_summary = True

    llm = OptionalLLMLayer() if want_summary else None
    sum_deadline = time.monotonic() + 20.0
    out: list[dict[str, Any]] = []
    for r in resp.results:
        item: dict[str, Any] = {
            "id": r.url,
            "url": r.url,
            "title": r.title,
            "score": round(r.score, 4),
            "publishedDate": r.published_at,
            "author": r.author or None,
        }
        if want_text:
            item["text"] = (r.raw_content or r.snippet)[:text_max_chars]
        if want_highlights:
            if r.evidence:
                item["highlights"] = [ev.text for ev in r.evidence[:highlights_per_url]]
                item["highlightScores"] = [round(ev.score, 4) for ev in r.evidence[:highlights_per_url]]
            elif r.snippet:
                item["highlights"] = [r.snippet]
                item["highlightScores"] = [round(r.score, 4)]
        if want_summary and llm is not None and "possible_prompt_injection" not in (r.security_flags or []):
            sum_q = ""
            if isinstance(contents_cfg, dict) and isinstance(contents_cfg.get("summary"), dict):
                sum_q = str(contents_cfg["summary"].get("query") or query)
            sum_rem = max(0.0, sum_deadline - time.monotonic())
            item["summary"] = llm.summarize_text(r.raw_content or r.snippet, query=sum_q or query, timeout=sum_rem)
        if r.favicon:
            item["favicon"] = r.favicon
        if r.images:
            item["image"] = r.images[0]
        if r.security_flags:
            item["security_flags"] = list(r.security_flags)
        out.append(item)
    return out


def handle_exa_search(
    payload: dict[str, Any],
    *,
    search_func: Callable[..., dict[str, Any]],
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle Exa ``POST /exa/search`` requests."""
    t0 = time.perf_counter()
    req_id = uuid.uuid4().hex
    query = str(payload.get("query") or payload.get("q") or "").strip()
    if not query:
        return {"error": "Missing required field 'query'", "results": [], "requestId": req_id}, 400

    search_type = str(payload.get("type") or "auto").strip().lower()
    contents_cfg = payload.get("contents")
    wants_scrape = contents_cfg is True or (
        isinstance(contents_cfg, dict)
        and any(
            v is True or isinstance(v, dict)
            for k, v in contents_cfg.items()
            if k in ("text", "highlights", "summary", "subpages")
        )
    )
    if search_type == "fast":
        mode = "fast"
    elif search_type == "deep":
        mode = "deep"
    elif search_type == "keyword":
        mode = "balanced" if wants_scrape else "fast"
    else:
        mode = "deep" if (isinstance(contents_cfg, dict) and contents_cfg.get("subpages")) else "balanced"

    num_results = _coerce_int(_first_not_none(payload.get("numResults"), payload.get("num_results")), 10, 1, 50)
    inc_doms, inc_err = _validate_domain_arg(
        _first_not_none(payload.get("includeDomains"), payload.get("include_domains")), "includeDomains"
    )
    if inc_err:
        return {"error": inc_err, "results": [], "requestId": req_id}, 400
    exc_doms, exc_err = _validate_domain_arg(
        _first_not_none(payload.get("excludeDomains"), payload.get("exclude_domains")), "excludeDomains"
    )
    if exc_err:
        return {"error": exc_err, "results": [], "requestId": req_id}, 400
    inc_text, err_it = _validate_str_list(payload.get("includeText"), "includeText")
    if err_it:
        return {"error": err_it, "results": [], "requestId": req_id}, 400
    exc_text, err_et = _validate_str_list(payload.get("excludeText"), "excludeText")
    if err_et:
        return {"error": err_et, "results": [], "requestId": req_id}, 400
    start_pub = payload.get("startPublishedDate") or payload.get("startCrawlDate")
    end_pub = payload.get("endPublishedDate") or payload.get("endCrawlDate")
    category = str(payload.get("category") or "").strip()
    country = str(payload.get("country") or "").strip()

    livecrawl = "preferred"
    max_age_hours: float | None = None
    chunks_per_source: int | None = None
    if isinstance(contents_cfg, dict):
        if contents_cfg.get("livecrawl") is not None:
            livecrawl = _normalize_livecrawl(contents_cfg.get("livecrawl"))
        max_age_hours = _coerce_float(contents_cfg.get("maxAgeHours"), None, 0.0, 8760.0)
        if (
            isinstance(contents_cfg.get("highlights"), dict)
            and contents_cfg["highlights"].get("numSentences") is not None
        ):
            chunks_per_source = _coerce_int(contents_cfg["highlights"].get("numSentences"), 3, 1, 8)

    svc = RetrievalService(search_func=search_func, scrape_func=scrape_func, cache=cache)
    resp = svc.search(
        query=query,
        mode=mode,
        count=num_results,
        include_domains=inc_doms,
        exclude_domains=exc_doms,
        category=category,
        country=country,
        start_date=str(start_pub) if start_pub else None,
        end_date=str(end_pub) if end_pub else None,
        include_text=inc_text,
        exclude_text=exc_text,
        chunks_per_source=chunks_per_source,
        include_images=True,
        include_favicon=True,
        livecrawl=livecrawl,
        max_age_hours=max_age_hours,
    )
    exa_results = _format_exa_results(resp, contents_cfg=contents_cfg, query=query)
    get_telemetry().record_request("/exa/search", mode, (time.perf_counter() - t0) * 1000.0, error=resp.partial)
    exa_out: dict[str, Any] = {
        "requestId": req_id,
        "resolvedSearchType": "hybrid" if mode != "fast" else "keyword",
        "results": exa_results,
    }
    if resp.partial:
        exa_out["partial"] = True
    if resp.warnings:
        exa_out["warnings"] = list(resp.warnings)
    return exa_out, 200


def handle_exa_contents(
    payload: dict[str, Any],
    *,
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle Exa ``POST /exa/contents`` requests."""
    t0 = time.perf_counter()
    req_id = uuid.uuid4().hex
    raw_urls = payload.get("urls") or payload.get("ids")
    if isinstance(raw_urls, str):
        url_list = [raw_urls.strip()] if raw_urls.strip() else []
    elif isinstance(raw_urls, list):
        url_list = [str(u).strip() for u in raw_urls if u and str(u).strip()]
    else:
        url_list = []

    if not url_list:
        return {"error": "Missing required field 'urls' or 'ids'", "results": [], "requestId": req_id}, 400

    overflow_urls = url_list[20:]
    dedup_urls: list[str] = []
    seen_urls: set[str] = set()
    for u in url_list[:20]:
        if u not in seen_urls:
            seen_urls.add(u)
            dedup_urls.append(u)
    url_list_req = url_list[:20]
    livecrawl = _normalize_livecrawl(payload.get("livecrawl"))
    max_age_h = _coerce_float(payload.get("maxAgeHours"), None, 0.0, 8760.0)
    max_age_sec = max_age_h * 3600.0 if max_age_h is not None else None

    raw_text_cfg = payload.get("text", True)
    want_text = True if isinstance(raw_text_cfg, dict) else _coerce_bool(raw_text_cfg, True)
    text_max_chars = 15000
    if isinstance(raw_text_cfg, dict) and raw_text_cfg.get("maxCharacters") is not None:
        text_max_chars = _coerce_int(raw_text_cfg["maxCharacters"], 15000, 200, 50000)

    hl_cfg = payload.get("highlights")
    want_highlights = hl_cfg is True or isinstance(hl_cfg, dict)
    hl_query = str(hl_cfg.get("query") or "") if isinstance(hl_cfg, dict) else ""
    hl_num = _coerce_int(hl_cfg.get("numSentences") if isinstance(hl_cfg, dict) else None, 3, 1, 8)

    sum_cfg = payload.get("summary")
    want_summary = sum_cfg is True or isinstance(sum_cfg, dict)
    sum_query = str(sum_cfg.get("query") or "") if isinstance(sum_cfg, dict) else ""

    cached_scraper = _build_cached_scraper(scrape_func, cache)
    chunker = HeadingPassageChunker()
    llm = OptionalLLMLayer() if want_summary else None

    def _fetch_one(target_u: str) -> dict[str, Any]:
        if not is_safe_retrieval_url(target_u, resolve_dns=True):
            return {"error": "Blocked unsafe URL"}
        res = cached_scraper(
            target_u,
            livecrawl=livecrawl,
            max_age_sec=max_age_sec,
            output_format="markdown",
            include_images=True,
            max_length=text_max_chars,
            timeout=10.0,
        )
        return res if isinstance(res, dict) else {"error": "invalid scrape response"}

    fetched: dict[str, dict[str, Any]] = {}
    batch_timeout = min(30.0, max(12.5, 5.0 + 2.0 * len(dedup_urls)))
    completed, errors, timed_out = run_daemon_tasks(
        [(u, lambda target_u=u: _fetch_one(target_u)) for u in dedup_urls],
        max_workers=min(5, len(dedup_urls)),
        timeout=batch_timeout,
        thread_prefix="exa-contents",
    )
    for u_res, d_res in completed:
        fetched[u_res] = d_res
    for u_res, _exc in errors:
        fetched[u_res] = {"error": "Contents fetch failed due to internal error"}
    for u_res in timed_out:
        fetched[u_res] = {"error": "Contents fetch timed out"}

    sum_deadline = time.monotonic() + 20.0
    results: list[dict[str, Any]] = []
    statuses: list[dict[str, Any]] = []
    for u in url_list_req:
        res = fetched.get(u, {"error": "Failed"})
        body = str(res.get("content") or "").strip()
        if res.get("error") or not body:
            statuses.append(
                {
                    "id": u,
                    "status": "error",
                    "error": {"tag": "CRAWL_ERROR", "message": str(res.get("error") or "empty")},
                }
            )
            continue
        statuses.append({"id": u, "status": "success"})
        raw_html = str(res.get("raw_html") or "")
        title = str(res.get("title") or "").strip()
        if not title and raw_html:
            # Scrapers do not always report a title; derive it from the fetched HTML
            # instead of returning the raw URL as the Exa result title.
            title = extract_html_title(raw_html)
        item: dict[str, Any] = {"id": u, "url": u, "title": title or u}
        if want_text:
            item["text"] = body[:text_max_chars]
        if want_highlights:
            passages = chunker.extract_evidence(
                body, query=hl_query or title or u, source_id="cnt", max_passages=hl_num
            )
            item["highlights"] = [p.text for p in passages]
            item["highlightScores"] = [round(p.score, 4) for p in passages]
        sec_flags = SecurityScanner.scan_for_injection(body[: max(text_max_chars, 20000)])
        if sec_flags:
            item["security_flags"] = sec_flags
        if want_summary and llm is not None and "possible_prompt_injection" not in sec_flags:
            sum_rem = max(0.0, sum_deadline - time.monotonic())
            item["summary"] = llm.summarize_text(body, query=sum_query or hl_query, timeout=sum_rem)
        if res.get("favicon"):
            item["favicon"] = res["favicon"]
        results.append(item)
    for u_over in overflow_urls:
        statuses.append(
            {
                "id": u_over,
                "status": "error",
                "error": {"tag": "LIMIT_EXCEEDED", "message": "Exceeds maximum of 20 URLs per request"},
            }
        )

    get_telemetry().record_request("/exa/contents", livecrawl, (time.perf_counter() - t0) * 1000.0, error=not results)
    return {"requestId": req_id, "results": results, "statuses": statuses}, 200


def handle_exa_find_similar(
    payload: dict[str, Any],
    *,
    search_func: Callable[..., dict[str, Any]],
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle Exa ``POST /exa/findSimilar`` requests."""
    t0 = time.perf_counter()
    req_id = uuid.uuid4().hex
    url = str(payload.get("url") or "").strip()
    if not url:
        return {"error": "Missing required field 'url'", "results": [], "requestId": req_id}, 400
    if not is_safe_retrieval_url(url, resolve_dns=True):
        return {"error": "Blocked unsafe URL (SSRF check failed)", "results": [], "requestId": req_id}, 400

    num_results = _coerce_int(_first_not_none(payload.get("numResults"), payload.get("num_results")), 10, 1, 50)
    exc_src = _coerce_bool(payload.get("excludeSourceDomain"), True)
    inc_doms, inc_err = _validate_domain_arg(
        _first_not_none(payload.get("includeDomains"), payload.get("include_domains")), "includeDomains"
    )
    if inc_err:
        return {"error": inc_err, "results": [], "requestId": req_id}, 400
    exc_doms, exc_err = _validate_domain_arg(
        _first_not_none(payload.get("excludeDomains"), payload.get("exclude_domains")), "excludeDomains"
    )
    if exc_err:
        return {"error": exc_err, "results": [], "requestId": req_id}, 400
    start_pub = payload.get("startPublishedDate")
    end_pub = payload.get("endPublishedDate")
    category = str(payload.get("category") or "").strip()
    resp = find_similar(
        url,
        search_func=search_func,
        scrape_func=scrape_func,
        num_results=num_results,
        exclude_source_domain=exc_src,
        include_domains=inc_doms,
        exclude_domains=exc_doms,
        start_published_date=str(start_pub) if start_pub else None,
        end_published_date=str(end_pub) if end_pub else None,
        category=category,
        cache=cache,
    )
    exa_results = _format_exa_results(resp, contents_cfg=payload.get("contents"), query=url)
    get_telemetry().record_request(
        "/exa/findSimilar", "similar", (time.perf_counter() - t0) * 1000.0, error=resp.partial
    )
    sim_out: dict[str, Any] = {"requestId": req_id, "results": exa_results}
    if resp.partial:
        sim_out["partial"] = True
    if resp.warnings:
        sim_out["warnings"] = list(resp.warnings)
    return sim_out, 200


def handle_answer(
    payload: dict[str, Any],
    *,
    search_func: Callable[..., dict[str, Any]],
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle ``/exa/answer`` and ``/api/answer`` requests."""
    t0 = time.perf_counter()
    req_id = uuid.uuid4().hex
    query = str(payload.get("query") or payload.get("q") or "").strip()
    if not query:
        return {"error": "Missing required field 'query'", "answer": "", "citations": [], "requestId": req_id}, 400

    num_results = _coerce_int(
        _first_not_none(payload.get("numResults"), payload.get("count"), payload.get("max_results")), 6, 1, 20
    )
    include_text = _coerce_bool(payload.get("text"), False)
    mode = str(payload.get("mode") or "balanced").strip().lower()
    if mode not in ("fast", "balanced", "deep"):
        mode = "balanced"

    svc = RetrievalService(search_func=search_func, scrape_func=scrape_func, cache=cache)
    resp = svc.search(query=query, mode=mode, count=num_results)
    llm = OptionalLLMLayer()
    synth = llm.synthesize_answer(query, resp.results, depth="advanced")

    citations: list[dict[str, Any]] = []
    for r in resp.results:
        if "possible_prompt_injection" in (r.security_flags or []):
            continue
        c: dict[str, Any] = {
            "id": r.id,
            "url": r.url,
            "title": r.title,
            "publishedDate": r.published_at,
            "author": r.author or None,
        }
        if include_text:
            c["text"] = r.raw_content or r.snippet
        citations.append(c)

    get_telemetry().record_request("/api/answer", mode, (time.perf_counter() - t0) * 1000.0, error=resp.partial)
    ans_out: dict[str, Any] = {
        "requestId": req_id,
        "query": query,
        "answer": synth["answer"],
        "answer_mode": synth["answer_mode"],
        "citations": citations,
        "cited_ids": synth["citations"],
    }
    if resp.partial:
        ans_out["partial"] = True
    if resp.warnings:
        ans_out["warnings"] = list(resp.warnings)
    return ans_out, 200


def handle_research(
    payload: dict[str, Any],
    *,
    search_func: Callable[..., dict[str, Any]],
    scrape_func: Callable[..., dict[str, Any]],
    cache: RetrievalCache | None = None,
) -> tuple[dict[str, Any], int]:
    """Handle ``/api/research`` and ``/exa/research`` requests."""
    req_id = uuid.uuid4().hex
    query = str(payload.get("query") or payload.get("q") or payload.get("instructions") or "").strip()
    if not query:
        return {"error": "Missing required field 'query' or 'instructions'", "requestId": req_id}, 400

    max_rounds = _coerce_int(payload.get("max_rounds"), 2, 1, 3)
    max_results = _coerce_int(_first_not_none(payload.get("max_results"), payload.get("count")), 8, 1, 20)
    mode = str(payload.get("mode") or "deep").strip().lower()
    if mode not in ("fast", "balanced", "deep"):
        mode = "deep"

    def _csv(v: Any) -> str:
        if isinstance(v, (list, tuple)):
            return ",".join(x.strip() for x in v if isinstance(x, str) and x.strip())
        return str(v or "").strip()

    inc_doms, inc_err = _validate_domain_arg(
        _first_not_none(payload.get("include_domains"), payload.get("includeDomains"), payload.get("site")),
        "include_domains",
    )
    if inc_err:
        return {"error": inc_err, "requestId": req_id}, 400
    exc_doms, exc_err = _validate_domain_arg(
        _first_not_none(payload.get("exclude_domains"), payload.get("excludeDomains"), payload.get("exclude_site")),
        "exclude_domains",
    )
    if exc_err:
        return {"error": exc_err, "requestId": req_id}, 400
    categories = _csv(payload.get("categories"))
    category = str(payload.get("category") or "").strip()
    topic = str(payload.get("topic") or "").strip()
    engines = _csv(payload.get("engines"))
    time_range = str(payload.get("time_range") or payload.get("timeRange") or "").strip().lower()
    start_date = payload.get("start_date") or payload.get("startDate") or payload.get("startPublishedDate")
    end_date = payload.get("end_date") or payload.get("endDate") or payload.get("endPublishedDate")

    svc = RetrievalService(search_func=search_func, scrape_func=scrape_func, cache=cache)
    llm = OptionalLLMLayer()
    res = llm.run_research(
        query,
        retrieval_service=svc,
        max_rounds=max_rounds,
        max_results=max_results,
        mode=mode,
        categories=categories,
        category=category,
        topic=topic,
        engines=engines,
        time_range=time_range,
        include_domains=inc_doms or None,
        exclude_domains=exc_doms or None,
        start_date=str(start_date).strip() if start_date else None,
        end_date=str(end_date).strip() if end_date else None,
    )
    res["requestId"] = req_id
    has_err = bool(res.get("error") or not str(res.get("report") or "").strip())
    get_telemetry().record_request("/api/research", mode, float(res.get("elapsed_ms") or 0.0), error=has_err)
    status = 502 if (res.get("error") and not str(res.get("report") or "").strip()) else 200
    return res, status


def call_compat_callable(fn: Callable[..., Any], **kwargs: Any) -> Any:
    return call_with_supported_kwargs(fn, **kwargs)
