#!/usr/bin/env python3
"""SSRF-Hardened Site Mapping, Bounded Crawling, and Find-Similar Module.

Implements:
- ``map_site`` (Tavily ``/map`` compatible): BFS link discovery + sitemap hints + instruction ranking
- ``crawl_site`` (Tavily ``/crawl`` compatible): bounded concurrent extraction + Markdown/chunking + SimHash dedup
- ``find_similar`` (Exa ``/findSimilar`` compatible): seed extraction -> similarity query synthesis -> semantic reranking

Every URL visited or returned is strictly validated with ``is_safe_retrieval_url``.
"""

from __future__ import annotations

import contextlib
import math
import re
import time
import urllib.parse
from collections import deque
from collections.abc import Callable
from typing import Any

from callable_compat import call_with_supported_kwargs, run_daemon_tasks
from content_extractor import (
    compute_simhash,
    extract_html_content,
    extract_html_title,
    extract_links_and_assets,
    hamming_distance,
)
from lexical_rerank import MultilingualTokenizer
from passage_chunker import HeadingPassageChunker, SecurityScanner
from retrieval_models import RetrievalResponse, RetrievalResultItem
from retrieval_service import RetrievalService
from semantic_rerank import get_shared_semantic_reranker
from url_normalizer import extract_domain, is_safe_retrieval_url, normalize_domain_list, normalize_url

_MAX_SAFE_LIMIT = 100
_MAX_CRAWL_PAGES = 30
_MAX_DEPTH_CAP = 3


def _coerce_bounded_int(raw: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        parsed = raw if isinstance(raw, int) else int(float(str(raw).strip()))
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(parsed, maximum))


def _coerce_bounded_float(raw: Any, *, default: float, minimum: float, maximum: float) -> float:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        parsed = float(raw) if isinstance(raw, (int, float)) else float(str(raw).strip())
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(parsed):
        return default
    return max(minimum, min(parsed, maximum))


_REDOS_NESTED_QUANTIFIER_RE = re.compile(r"\([^()]*[+*?][^()]*\)[+*?{]|\([^()]*\{\d+,?\d*\}[^()]*\)[+*?{]")
_REDOS_BACKREF_RE = re.compile(r"\\[1-9]")


def _is_safe_path_regex(pattern: str) -> bool:
    """Reject regex constructs prone to catastrophic backtracking (ReDoS)."""
    if len(pattern) > 200:
        return False
    if _REDOS_BACKREF_RE.search(pattern):
        return False
    if _REDOS_NESTED_QUANTIFIER_RE.search(pattern):
        return False
    # Reject deeply nested groups or excessive quantifiers in a single path pattern
    depth = 0
    max_depth = 0
    for ch in pattern:
        if ch == "(":
            depth += 1
            max_depth = max(max_depth, depth)
        elif ch == ")" and depth > 0:
            depth -= 1
    return max_depth <= 4


def _compile_path_patterns(raw_patterns: list[str] | str | None) -> list[re.Pattern[str]]:
    if not raw_patterns:
        return []
    items = [raw_patterns] if isinstance(raw_patterns, str) else list(raw_patterns)
    compiled: list[re.Pattern[str]] = []
    for pat in items[:20]:
        s = (pat if isinstance(pat, str) else str(pat)).strip()
        if not s or not _is_safe_path_regex(s):
            continue
        with contextlib.suppress(re.error):
            compiled.append(re.compile(s, re.IGNORECASE))
    return compiled


def _is_safe_url_cached(candidate_url: str, host_dns_cache: dict[str, bool] | None = None) -> bool:
    if not is_safe_retrieval_url(candidate_url, resolve_dns=False):
        return False
    if host_dns_cache is None:
        return is_safe_retrieval_url(candidate_url, resolve_dns=True)
    dom = extract_domain(candidate_url).lower()
    if not dom:
        return False
    cached = host_dns_cache.get(dom)
    if cached is not None:
        return cached
    ok = is_safe_retrieval_url(candidate_url, resolve_dns=True)
    host_dns_cache[dom] = ok
    return ok


def _url_matches_filters(
    candidate_url: str,
    *,
    seed_domain: str,
    allow_external: bool,
    select_paths: list[re.Pattern[str]],
    exclude_paths: list[re.Pattern[str]],
    select_domains: list[str],
    exclude_domains: list[str],
    host_dns_cache: dict[str, bool] | None = None,
) -> bool:
    if not _is_safe_url_cached(candidate_url, host_dns_cache):
        return False
    dom = extract_domain(candidate_url).lower().removeprefix("www.")
    if not dom:
        return False
    seed_clean = seed_domain.lower().removeprefix("www.")

    if select_domains:
        if not any(dom == sd or dom.endswith("." + sd) for sd in select_domains):
            return False
    elif not allow_external and dom != seed_clean and not dom.endswith("." + seed_clean):
        return False

    if exclude_domains and any(dom == ed or dom.endswith("." + ed) for ed in exclude_domains):
        return False

    parsed = urllib.parse.urlsplit(candidate_url)
    path_q = parsed.path or "/"
    if parsed.query:
        path_q = f"{path_q}?{parsed.query}"

    if select_paths and not any(p.search(path_q) for p in select_paths):
        return False
    return not (exclude_paths and any(p.search(path_q) for p in exclude_paths))


def _extract_sitemap_urls(sitemap_text: str, limit: int = 50) -> list[str]:
    """Extract <loc> URLs from sitemap.xml safely without XML entity parsing."""
    if not sitemap_text:
        return []
    urls: list[str] = []
    for m in re.finditer(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", sitemap_text[:300_000], re.IGNORECASE):
        u = m.group(1).strip()
        if is_safe_retrieval_url(u) and u not in urls:
            urls.append(u)
            if len(urls) >= limit:
                break
    return urls


def map_site(
    url: str,
    scrape_func: Callable[..., dict[str, Any]],
    *,
    instructions: str = "",
    max_depth: int = 1,
    max_breadth: int = 20,
    limit: int = 50,
    select_paths: list[str] | str | None = None,
    exclude_paths: list[str] | str | None = None,
    select_domains: list[str] | str | None = None,
    exclude_domains: list[str] | str | None = None,
    allow_external: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Discover and rank safe URLs under ``url`` via bounded BFS + optional sitemap hints."""
    t0 = time.perf_counter()
    clean_seed = (url or "").strip()
    if not clean_seed or not is_safe_retrieval_url(clean_seed, resolve_dns=True):
        return {
            "base_url": clean_seed,
            "results": [],
            "links": [],
            "error": "Blocked or invalid seed URL (SSRF check failed).",
            "response_time": 0.0,
        }

    eff_depth = _coerce_bounded_int(max_depth, default=1, minimum=1, maximum=_MAX_DEPTH_CAP)
    eff_breadth = _coerce_bounded_int(max_breadth, default=15, minimum=1, maximum=50)
    eff_limit = _coerce_bounded_int(limit, default=30, minimum=1, maximum=_MAX_SAFE_LIMIT)
    eff_timeout = _coerce_bounded_float(timeout, default=15.0, minimum=1.0, maximum=45.0)
    deadline = time.monotonic() + eff_timeout

    seed_norm = normalize_url(clean_seed) or clean_seed
    seed_dom = extract_domain(seed_norm)
    host_dns_cache: dict[str, bool] = {seed_dom.lower(): True} if seed_dom else {}
    sel_paths = _compile_path_patterns(select_paths)
    exc_paths = _compile_path_patterns(exclude_paths)
    sel_doms = normalize_domain_list(select_domains)
    exc_doms = normalize_domain_list(exclude_domains)

    discovered: dict[str, dict[str, Any]] = {
        seed_norm: {"url": seed_norm, "depth": 0, "score": 1.0},
    }
    queue: deque[tuple[str, int]] = deque([(seed_norm, 0)])
    fetched: set[str] = set()
    page_cache: dict[str, dict[str, Any]] = {}

    def _fetch(target_u: str) -> dict[str, Any]:
        rem = max(0.5, deadline - time.monotonic())
        res = call_with_supported_kwargs(
            scrape_func,
            target_u,
            max_length=25000,
            timeout=min(8.0, rem),
        )
        return res if isinstance(res, dict) else {"error": "invalid scrape response"}

    # Optional sitemap.xml probe on seed origin (does not block if missing)
    parsed_seed = urllib.parse.urlsplit(seed_norm)
    sitemap_url = f"{parsed_seed.scheme}://{parsed_seed.netloc}/sitemap.xml"
    if time.monotonic() < deadline and is_safe_retrieval_url(sitemap_url, resolve_dns=True):
        with contextlib.suppress(Exception):
            sm_res = _fetch(sitemap_url)
            sm_body = str(sm_res.get("raw_html") or sm_res.get("content") or "")
            for sm_u in _extract_sitemap_urls(sm_body, limit=eff_limit):
                norm_sm = normalize_url(sm_u) or sm_u
                if (
                    norm_sm not in discovered
                    and len(discovered) < eff_limit
                    and _url_matches_filters(
                        norm_sm,
                        seed_domain=seed_dom,
                        allow_external=allow_external,
                        select_paths=sel_paths,
                        exclude_paths=exc_paths,
                        select_domains=sel_doms,
                        exclude_domains=exc_doms,
                        host_dns_cache=host_dns_cache,
                    )
                ):
                    discovered[norm_sm] = {"url": norm_sm, "depth": 1, "score": 0.6}

    while queue and len(discovered) < eff_limit and time.monotonic() < deadline:
        cur_url, cur_depth = queue.popleft()
        if cur_url in fetched:
            continue
        fetched.add(cur_url)

        try:
            page_res = _fetch(cur_url)
        except Exception as exc:  # noqa: BLE001
            page_res = {"error": str(exc)}
        page_cache[cur_url] = page_res

        if cur_depth >= eff_depth:
            continue

        raw_html = str(page_res.get("raw_html") or "")
        if not raw_html:
            continue
        assets = extract_links_and_assets(raw_html, base_url=cur_url)
        added_this_node = 0
        for link in assets.get("links") or []:
            if added_this_node >= eff_breadth or len(discovered) >= eff_limit:
                break
            norm_link = normalize_url(link) or link
            if norm_link in discovered:
                continue
            if not _url_matches_filters(
                norm_link,
                seed_domain=seed_dom,
                allow_external=allow_external,
                select_paths=sel_paths,
                exclude_paths=exc_paths,
                select_domains=sel_doms,
                exclude_domains=exc_doms,
                host_dns_cache=host_dns_cache,
            ):
                continue
            discovered[norm_link] = {
                "url": norm_link,
                "depth": cur_depth + 1,
                "score": max(0.2, 1.0 - 0.2 * (cur_depth + 1)),
            }
            added_this_node += 1
            if cur_depth + 1 < eff_depth:
                queue.append((norm_link, cur_depth + 1))

        # Limit BFS page fetches during map phase
        if len(fetched) >= min(eff_breadth, 10):
            break

    links_list = list(discovered.values())
    if instructions and instructions.strip() and len(links_list) > 1:
        reranker = get_shared_semantic_reranker()
        scores = reranker.score_texts(instructions, [item["url"] for item in links_list])
        for item, sc in zip(links_list, scores, strict=True):
            item["score"] = round(0.4 * item["score"] + 0.6 * sc, 4)
        links_list.sort(key=lambda x: float(x["score"]), reverse=True)

    return {
        "base_url": seed_norm,
        "results": [it["url"] for it in links_list[:eff_limit]],
        "links": links_list[:eff_limit],
        "_prefetched_pages": page_cache,
        "response_time": round(time.perf_counter() - t0, 3),
    }


def crawl_site(
    url: str,
    scrape_func: Callable[..., dict[str, Any]],
    *,
    instructions: str = "",
    max_depth: int = 1,
    max_breadth: int = 10,
    limit: int = 10,
    select_paths: list[str] | str | None = None,
    exclude_paths: list[str] | str | None = None,
    select_domains: list[str] | str | None = None,
    exclude_domains: list[str] | str | None = None,
    allow_external: bool = False,
    output_format: str = "markdown",
    chunks_per_source: int = 3,
    max_length: int = 8000,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Crawl a site bounded by depth/limit/deadline, returning cleaned Markdown & passages."""
    t0 = time.perf_counter()
    clean_instructions = instructions.strip() if isinstance(instructions, str) else ""
    eff_limit = _coerce_bounded_int(limit, default=10, minimum=1, maximum=_MAX_CRAWL_PAGES)
    eff_timeout = _coerce_bounded_float(timeout, default=20.0, minimum=2.0, maximum=60.0)
    eff_chunks_per_source = _coerce_bounded_int(chunks_per_source, default=3, minimum=1, maximum=8)
    eff_max_length = _coerce_bounded_int(max_length, default=8000, minimum=500, maximum=50000)
    deadline = time.monotonic() + eff_timeout

    mapped = map_site(
        url,
        scrape_func=scrape_func,
        instructions=clean_instructions,
        max_depth=max_depth,
        max_breadth=max_breadth,
        limit=eff_limit,
        select_paths=select_paths,
        exclude_paths=exclude_paths,
        select_domains=select_domains,
        exclude_domains=exclude_domains,
        allow_external=allow_external,
        timeout=min(eff_timeout * 0.5, 12.0),
    )
    if mapped.get("error"):
        return {
            "base_url": mapped.get("base_url") or url,
            "results": [],
            "error": mapped["error"],
            "response_time": round(time.perf_counter() - t0, 3),
        }

    target_urls: list[str] = list(mapped.get("results") or [])[:eff_limit]
    sel_paths = _compile_path_patterns(select_paths)
    exc_paths = _compile_path_patterns(exclude_paths)
    sel_doms = normalize_domain_list(select_domains)
    exc_doms = normalize_domain_list(exclude_domains)
    seed_dom = extract_domain(mapped.get("base_url") or url)
    crawl_dns_cache: dict[str, bool] = {seed_dom.lower(): True} if seed_dom else {}
    if sel_paths or exc_paths or sel_doms or exc_doms:
        filtered_targets = [
            u
            for u in target_urls
            if _url_matches_filters(
                u,
                seed_domain=seed_dom,
                allow_external=allow_external,
                select_paths=sel_paths,
                exclude_paths=exc_paths,
                select_domains=sel_doms,
                exclude_domains=exc_doms,
                host_dns_cache=crawl_dns_cache,
            )
        ]
        target_urls = filtered_targets[:eff_limit]
    prefetched: dict[str, dict[str, Any]] = dict(mapped.get("_prefetched_pages") or {})
    missing_urls = [u for u in target_urls if u not in prefetched and _is_safe_url_cached(u, crawl_dns_cache)]

    if missing_urls and time.monotonic() < deadline:
        rem = max(0.5, deadline - time.monotonic())

        def _make_scrape_task(target_u: str) -> Callable[[], dict[str, Any]]:
            def _run() -> dict[str, Any]:
                res = call_with_supported_kwargs(
                    scrape_func,
                    target_u,
                    max_length=eff_max_length,
                    timeout=min(8.0, rem),
                )
                return res if isinstance(res, dict) else {"error": "invalid scrape response"}

            return _run

        completed, errors, _timed_out = run_daemon_tasks(
            [(u, _make_scrape_task(u)) for u in missing_urls],
            max_workers=min(4, len(missing_urls)),
            timeout=rem,
            thread_prefix="crawl-scrape",
        )
        for u_res, p_res in completed:
            prefetched[u_res] = p_res
        for u_res, exc in errors:
            prefetched[u_res] = {"error": str(exc)}

    chunker = HeadingPassageChunker()
    reranker = get_shared_semantic_reranker()
    seen_hashes: list[int] = []
    crawled_results: list[dict[str, Any]] = []

    for u in target_urls:
        raw_p = prefetched.get(u) or {}
        if raw_p.get("error"):
            continue
        raw_html = str(raw_p.get("raw_html") or "")
        raw_content = str(raw_p.get("content") or "").strip()
        parsed_html = (
            extract_html_content(raw_html, url=u, output_format=output_format, include_links=True, include_images=True)
            if raw_html
            else {"content": raw_content, "markdown": raw_content, "images": [], "favicon": ""}
        )
        body = str(parsed_html.get("content") or raw_content).strip()
        if not body:
            continue

        if len(body) >= 250:
            fp = compute_simhash(body)
            if fp != 0 and any(hamming_distance(fp, prev) <= 3 for prev in seen_hashes):
                continue
            if fp != 0:
                seen_hashes.append(fp)

        focus = clean_instructions or u
        passages = chunker.extract_evidence(
            body,
            query=focus,
            source_id=f"crawl_{len(crawled_results) + 1:02d}",
            max_passages=eff_chunks_per_source,
        )
        sec_flags = SecurityScanner.scan_for_injection(body[:20000])
        rel_score = reranker.score_texts(focus, [body[:1500]])[0] if clean_instructions else 0.8

        crawled_results.append(
            {
                "url": u,
                "raw_content": body[:eff_max_length],
                "markdown": str(parsed_html.get("markdown") or body)[:eff_max_length],
                "images": list(parsed_html.get("images") or []),
                "favicon": str(parsed_html.get("favicon") or ""),
                "chunks": [p.to_dict() for p in passages],
                "score": round(float(rel_score), 4),
                "security_flags": sec_flags,
            }
        )

    if clean_instructions:
        crawled_results.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)

    return {
        "base_url": mapped.get("base_url") or url,
        "results": crawled_results,
        "response_time": round(time.perf_counter() - t0, 3),
    }


def _extract_seed_signature(text: str, title: str = "", url: str = "") -> str:
    """Distill a clean keyword signature from a scraped seed page for findSimilar queries."""
    base_parts: list[str] = []
    if title:
        clean_title = re.sub(r"\s+[-–—|:]\s+[^-–—|:]+$", "", title).strip()
        if clean_title:
            base_parts.append(clean_title)

    tokens = MultilingualTokenizer.tokenize(f"{title} {text[:2500]}")
    freq: dict[str, int] = {}
    for t in tokens:
        if len(t) >= 3 and not t.isdigit():
            freq[t] = freq.get(t, 0) + 1
    top_terms = [k for k, _ in sorted(freq.items(), key=lambda kv: kv[1], reverse=True)[:8]]
    sig = " ".join(base_parts + [t for t in top_terms if t.lower() not in " ".join(base_parts).lower()])
    return sig.strip()[:180] or url


def find_similar(
    url: str,
    search_func: Callable[..., dict[str, Any]],
    scrape_func: Callable[..., dict[str, Any]],
    *,
    num_results: int = 10,
    exclude_source_domain: bool = True,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    start_published_date: str | None = None,
    end_published_date: str | None = None,
    category: str = "",
    timeout: float = 15.0,
    cache: Any = None,
) -> RetrievalResponse:
    """Find web pages topically and semantically similar to ``url``."""
    clean_url = (url or "").strip()
    if not clean_url or not is_safe_retrieval_url(clean_url, resolve_dns=True):
        return RetrievalResponse(warnings=["Blocked or invalid URL for findSimilar (SSRF check failed)."])

    eff_timeout = _coerce_bounded_float(timeout, default=15.0, minimum=1.0, maximum=60.0)
    seed_norm = normalize_url(clean_url) or clean_url
    seed_dom = extract_domain(seed_norm)
    seed_scrape_error = ""
    try:
        seed_scrape = call_with_supported_kwargs(scrape_func, clean_url, max_length=6000, timeout=min(8.0, eff_timeout))
    except Exception as exc:  # noqa: BLE001 - a seed scrape failure must not fail findSimilar
        # The seed page supplies the similarity signature. A scraper backend
        # failure (network error, unexpected exception) must degrade to a
        # URL/keyword-based query, not abort the whole request with a 500.
        seed_scrape = {"error": str(exc)}
        seed_scrape_error = str(exc)
    seed_body = str(seed_scrape.get("content") or "") if isinstance(seed_scrape, dict) else ""
    seed_title = str(seed_scrape.get("title") or "") if isinstance(seed_scrape, dict) else ""
    if not seed_title and isinstance(seed_scrape, dict) and seed_scrape.get("raw_html"):
        seed_title = extract_html_title(str(seed_scrape["raw_html"]))

    seed_query = _extract_seed_signature(seed_body, title=seed_title, url=seed_norm)

    eff_exc = normalize_domain_list(exclude_domains)
    if exclude_source_domain and seed_dom and seed_dom not in eff_exc:
        eff_exc.append(seed_dom)

    svc = RetrievalService(search_func=search_func, scrape_func=scrape_func, cache=cache)
    eff_num_results = _coerce_bounded_int(num_results, default=8, minimum=1, maximum=50)
    resp = svc.search(
        query=seed_query,
        mode="balanced",
        count=max(1, min(eff_num_results + 2, 25)),
        include_domains=include_domains,
        exclude_domains=eff_exc or None,
        start_date=start_published_date,
        end_date=end_published_date,
        category=category,
        timeout=eff_timeout,
    )

    # Filter out the seed URL itself & re-rank by semantic similarity to seed document
    seed_ref = f"{seed_title}\n{seed_body[:1500]}".strip() or seed_query
    filtered: list[RetrievalResultItem] = [r for r in resp.results if normalize_url(r.url) != seed_norm]
    if filtered:
        reranker = get_shared_semantic_reranker()
        cand_texts = [f"{r.title}\n{r.snippet}\n{r.raw_content[:1200]}" for r in filtered]
        sim_scores = reranker.score_texts(seed_ref, cand_texts)
        for item, sim in zip(filtered, sim_scores, strict=True):
            item.score = round(0.5 * item.score + 0.5 * sim, 4)
        filtered.sort(key=lambda x: x.score, reverse=True)

    capped = filtered[:eff_num_results]
    for idx, item in enumerate(capped, start=1):
        item.id = f"src_{idx:02d}"
    resp.results = capped
    if seed_scrape_error and seed_scrape_error not in resp.warnings:
        resp.warnings.append(f"Seed page extraction failed: {seed_scrape_error[:200]}")
    return resp
