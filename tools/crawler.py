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
import html as _html_mod
import importlib
import logging
import math
import re

_sre_parser: Any = importlib.import_module("re._parser")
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
    markdown_to_plain_text,
)
from lexical_rerank import MultilingualTokenizer
from passage_chunker import HeadingPassageChunker, SecurityScanner
from retrieval_models import RetrievalResponse, RetrievalResultItem, sanitize_error_text
from retrieval_service import RetrievalService
from semantic_rerank import get_shared_semantic_reranker
from url_normalizer import (
    _encode_idna_host,
    extract_domain,
    get_dedup_key,
    is_safe_retrieval_url,
    normalize_domain_list,
    normalize_url,
)

logger = logging.getLogger(__name__)

_MAX_SAFE_LIMIT = 100
_MAX_CRAWL_PAGES = 30
_MAX_DEPTH_CAP = 3


def _coerce_bounded_int(raw: Any, *, default: int, minimum: int, maximum: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        parsed = raw if isinstance(raw, int) else int(float(str(raw).strip()))
    except TypeError, ValueError, OverflowError:
        return default
    return max(minimum, min(parsed, maximum))


def _coerce_bounded_float(raw: Any, *, default: float, minimum: float, maximum: float) -> float:
    if isinstance(raw, bool) or raw is None:
        return default
    try:
        parsed = float(raw) if isinstance(raw, (int, float)) else float(str(raw).strip())
    except TypeError, ValueError, OverflowError:
        return default
    if not math.isfinite(parsed):
        return default
    return max(minimum, min(parsed, maximum))


_HAS_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_MAX_PATH_Q_LEN = 2048
_REPEAT_OPS = (_sre_parser.MAX_REPEAT, _sre_parser.MIN_REPEAT, _sre_parser.POSSESSIVE_REPEAT)
_UNSAFE_OPS = (_sre_parser.GROUPREF, _sre_parser.GROUPREF_EXISTS)


def _branch_leading_char(branch: Any) -> tuple[bool, int | None]:
    """Return (is_simple_disjoint_literal_start, ord_char) for the first atom of a branch."""
    if not branch:
        return False, None
    op, av = branch[0]
    if op is _sre_parser.LITERAL and isinstance(av, int):
        ch = chr(av)
        # Under re.IGNORECASE, non-ASCII literals can fold onto ASCII or distinct codepoints
        # (e.g. U+212A Kelvin sign <-> 'k', U+00E9 <-> U+00C9), so reject them in repeated branches.
        if not ch.isascii():
            return False, None
        return True, ord(ch.lower())
    return False, None


def _ast_has_quantifier(nodes: Any) -> bool:
    stack: list[Any] = [nodes]
    while stack:
        cur = stack.pop()
        for op, av in cur:
            if op in _REPEAT_OPS:
                min_r, max_r, sub = av
                if max_r == _sre_parser.MAXREPEAT or max_r > 1 or min_r != max_r:
                    return True
                stack.append(sub)
            elif op in (_sre_parser.SUBPATTERN, _sre_parser.ATOMIC_GROUP):
                stack.append(av[-1])
            elif op is _sre_parser.BRANCH:
                stack.extend(av[1])
            elif op in (_sre_parser.ASSERT, _sre_parser.ASSERT_NOT):
                stack.append(av[1])
    return False


def _validate_regex_nodes(
    nodes: Any, *, depth: int, in_repeat: bool, stats: dict[str, int]
) -> tuple[bool, int, int, int]:
    if depth > 4:
        return False, 0, 0, 0
    seq_unbounded = 0
    seq_variable = 0
    seq_large_var = 0
    for op, av in nodes:
        stats["nodes"] += 1
        if stats["nodes"] > 200:
            return False, seq_unbounded, seq_variable, seq_large_var
        if op in _UNSAFE_OPS:
            return False, seq_unbounded, seq_variable, seq_large_var
        if op in (_sre_parser.ASSERT, _sre_parser.ASSERT_NOT):
            if in_repeat:
                return False, seq_unbounded, seq_variable, seq_large_var
            stats["asserts"] += 1
            if stats["asserts"] > 1:
                return False, seq_unbounded, seq_variable, seq_large_var
            ok, _, _, _ = _validate_regex_nodes(av[1], depth=depth + 1, in_repeat=in_repeat, stats=stats)
            if not ok:
                return False, seq_unbounded, seq_variable, seq_large_var
        elif op in _REPEAT_OPS:
            min_r, max_r, sub = av
            is_unbounded = max_r == _sre_parser.MAXREPEAT
            is_variable = min_r != max_r
            is_large_var = not is_unbounded and is_variable and (max_r - min_r > 20)
            if is_unbounded:
                seq_unbounded += 1
            if is_variable:
                seq_variable += 1
            if is_large_var:
                seq_large_var += 1
            if (
                seq_unbounded >= 2
                or seq_variable >= 3
                or (seq_large_var >= 1 and (seq_unbounded >= 1 or seq_variable >= 2))
            ):
                return False, seq_unbounded, seq_variable, seq_large_var
            if max_r > 1 or is_unbounded:
                if in_repeat:
                    return False, seq_unbounded, seq_variable, seq_large_var
                if _ast_has_quantifier(sub):
                    return False, seq_unbounded, seq_variable, seq_large_var
                ok, _, _, _ = _validate_regex_nodes(sub, depth=depth + 1, in_repeat=True, stats=stats)
                if not ok:
                    return False, seq_unbounded, seq_variable, seq_large_var
            else:
                ok, sub_unb, sub_var, sub_large = _validate_regex_nodes(
                    sub, depth=depth + 1, in_repeat=in_repeat, stats=stats
                )
                if not ok:
                    return False, seq_unbounded, seq_variable, seq_large_var
                # Propagate sub-counts when max_r == 1 ({1} or ?) so (.*){1}^5 x cannot evade limits.
                seq_unbounded += sub_unb
                seq_variable += sub_var
                seq_large_var += sub_large
                if (
                    seq_unbounded >= 2
                    or seq_variable >= 3
                    or (seq_large_var >= 1 and (seq_unbounded >= 1 or seq_variable >= 2))
                ):
                    return False, seq_unbounded, seq_variable, seq_large_var
        elif op in (_sre_parser.SUBPATTERN, _sre_parser.ATOMIC_GROUP):
            ok, sub_unb, sub_var, sub_large = _validate_regex_nodes(
                av[-1], depth=depth + 1, in_repeat=in_repeat, stats=stats
            )
            if not ok:
                return False, seq_unbounded, seq_variable, seq_large_var
            # Accumulate unbounded/variable quantifier counts across capturing/atomic groups
            # so payloads like (.*)(.*)(.*)(.*)x cannot bypass adjacent-quantifier limits.
            seq_unbounded += sub_unb
            seq_variable += sub_var
            seq_large_var += sub_large
            if (
                seq_unbounded >= 2
                or seq_variable >= 3
                or (seq_large_var >= 1 and (seq_unbounded >= 1 or seq_variable >= 2))
            ):
                return False, seq_unbounded, seq_variable, seq_large_var
        elif op is _sre_parser.BRANCH:
            branches = av[1]
            if in_repeat:
                # Inside a quantifier, allow alternation only if every branch starts with
                # a distinct single ASCII literal char (prevents overlapping alternations like (a|aa)+).
                seen_starts: set[int] = set()
                for br in branches:
                    ok_lit, ch_key = _branch_leading_char(br)
                    if not ok_lit or ch_key is None or ch_key in seen_starts:
                        return False, seq_unbounded, seq_variable, seq_large_var
                    seen_starts.add(ch_key)
            max_br_unb = 0
            max_br_var = 0
            max_br_large = 0
            for br in branches:
                ok, br_unb, br_var, br_large = _validate_regex_nodes(
                    br, depth=depth + 1, in_repeat=in_repeat, stats=stats
                )
                if not ok:
                    return False, seq_unbounded, seq_variable, seq_large_var
                max_br_unb = max(max_br_unb, br_unb)
                max_br_var = max(max_br_var, br_var)
                max_br_large = max(max_br_large, br_large)
            seq_unbounded += max_br_unb
            seq_variable += max_br_var
            seq_large_var += max_br_large
            if (
                seq_unbounded >= 2
                or seq_variable >= 3
                or (seq_large_var >= 1 and (seq_unbounded >= 1 or seq_variable >= 2))
            ):
                return False, seq_unbounded, seq_variable, seq_large_var
    return True, seq_unbounded, seq_variable, seq_large_var


def _is_safe_path_regex(pattern: str) -> bool:
    """Reject regex constructs prone to catastrophic backtracking (ReDoS) via AST inspection."""
    if not pattern or len(pattern) > 200:
        return False
    try:
        parsed = _sre_parser.parse(pattern, flags=re.IGNORECASE)
    except re.error:
        return False
    ok, _, _, _ = _validate_regex_nodes(parsed, depth=0, in_repeat=False, stats={"nodes": 0, "asserts": 0})
    return ok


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


def _dns_cache_key(candidate_url: str) -> str:
    """Return normalized FQDN host:port preserving subdomains such as ``www.``."""
    try:
        parsed = urllib.parse.urlsplit(candidate_url)
    except ValueError:
        return ""
    host = (parsed.hostname or "").strip("[]").rstrip(".").lower()
    if not host:
        return ""
    idna_host = _encode_idna_host(host)
    norm_host = (idna_host or host).strip("[]").rstrip(".").lower()
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    return f"{norm_host}:{port}"


def _is_safe_url_cached(
    candidate_url: str,
    host_dns_cache: dict[str, bool] | None = None,
    dns_lookups_left: list[int] | None = None,
) -> bool:
    if not is_safe_retrieval_url(candidate_url, resolve_dns=False):
        return False
    if host_dns_cache is None:
        return is_safe_retrieval_url(candidate_url, resolve_dns=True)
    key = _dns_cache_key(candidate_url)
    if not key:
        return False
    cached = host_dns_cache.get(key)
    if cached is not None:
        return cached
    if dns_lookups_left is not None and dns_lookups_left[0] <= 0:
        return False
    ok = is_safe_retrieval_url(candidate_url, resolve_dns=True)
    host_dns_cache[key] = ok
    if dns_lookups_left is not None:
        dns_lookups_left[0] -= 1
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
    dns_lookups_left: list[int] | None = None,
) -> bool:
    if not _is_safe_url_cached(candidate_url, host_dns_cache, dns_lookups_left):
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
    path_q = path_q[:_MAX_PATH_Q_LEN]

    if select_paths and not any(p.search(path_q) for p in select_paths):
        return False
    return not (exclude_paths and any(p.search(path_q) for p in exclude_paths))


def _extract_sitemap_urls(sitemap_text: str, limit: int = 50) -> list[str]:
    """Extract <loc> URLs from sitemap.xml safely without XML entity parsing."""
    if not sitemap_text:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for m in re.finditer(r"<loc>\s*(https?://[^<\s]+)\s*</loc>", sitemap_text[:300_000], re.IGNORECASE):
        u = _html_mod.unescape(m.group(1).strip())
        if u not in seen and is_safe_retrieval_url(u):
            seen.add(u)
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
    clean_seed = url.strip() if isinstance(url, str) else ""
    clean_instructions = instructions.strip() if isinstance(instructions, str) else ""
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
    seed_cache_key = _dns_cache_key(seed_norm)
    host_dns_cache: dict[str, bool] = {seed_cache_key: True} if seed_cache_key else {}
    dns_lookups_left = [64]
    sel_paths = _compile_path_patterns(select_paths)
    exc_paths = _compile_path_patterns(exclude_paths)
    sel_doms = normalize_domain_list(select_domains)
    exc_doms = normalize_domain_list(exclude_domains)

    discovered: dict[str, dict[str, Any]] = {}
    if _url_matches_filters(
        seed_norm,
        seed_domain=seed_dom,
        allow_external=allow_external,
        select_paths=sel_paths,
        exclude_paths=exc_paths,
        select_domains=sel_doms,
        exclude_domains=exc_doms,
        host_dns_cache=host_dns_cache,
        dns_lookups_left=dns_lookups_left,
    ):
        discovered[seed_norm] = {"url": seed_norm, "depth": 0, "score": 1.0}
    queue: deque[tuple[str, int]] = deque([(seed_norm, 0)])
    fetched: set[str] = set()
    page_cache: dict[str, dict[str, Any]] = {}

    def _fetch(target_u: str) -> dict[str, Any]:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return {"error": "Request deadline reached"}
        res = call_with_supported_kwargs(
            scrape_func,
            target_u,
            max_length=25000,
            timeout=min(8.0, rem),
        )
        return res if isinstance(res, dict) else {"error": "invalid scrape response"}

    # Run BFS starting from seed_norm first so large sitemaps never starve seed page fetching.
    while queue and len(discovered) < eff_limit and time.monotonic() < deadline:
        cur_url, cur_depth = queue.popleft()
        if cur_url in fetched:
            continue
        fetched.add(cur_url)

        try:
            page_res = _fetch(cur_url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Map BFS fetch failed: %s", sanitize_error_text(exc))
            page_res = {"error": sanitize_error_text(exc)}
        page_cache[cur_url] = page_res

        if cur_depth >= eff_depth:
            continue

        raw_html = str(page_res.get("raw_html") or "")
        if not raw_html:
            continue
        effective_base = str(page_res.get("final_url") or page_res.get("url") or cur_url)
        if not is_safe_retrieval_url(effective_base, resolve_dns=False):
            effective_base = cur_url
        assets = extract_links_and_assets(raw_html, base_url=effective_base)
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
                dns_lookups_left=dns_lookups_left,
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

    # Optional sitemap.xml probe on seed origin to fill remaining discovery budget
    parsed_seed = urllib.parse.urlsplit(seed_norm)
    sitemap_url = f"{parsed_seed.scheme}://{parsed_seed.netloc}/sitemap.xml"
    if (
        len(discovered) < eff_limit
        and time.monotonic() < deadline
        and _is_safe_url_cached(sitemap_url, host_dns_cache, dns_lookups_left)
        and time.monotonic() < deadline
    ):
        with contextlib.suppress(Exception):
            sm_res = _fetch(sitemap_url)
            sm_body = str(sm_res.get("raw_html") or sm_res.get("content") or "")
            for sm_u in _extract_sitemap_urls(sm_body, limit=max(eff_limit * 5, 200)):
                norm_sm = normalize_url(sm_u) or sm_u
                if len(discovered) >= eff_limit or time.monotonic() >= deadline:
                    break
                if norm_sm not in discovered and _url_matches_filters(
                    norm_sm,
                    seed_domain=seed_dom,
                    allow_external=allow_external,
                    select_paths=sel_paths,
                    exclude_paths=exc_paths,
                    select_domains=sel_doms,
                    exclude_domains=exc_doms,
                    host_dns_cache=host_dns_cache,
                    dns_lookups_left=dns_lookups_left,
                ):
                    discovered[norm_sm] = {"url": norm_sm, "depth": 1, "score": 0.6}

    links_list = list(discovered.values())
    if clean_instructions and len(links_list) > 1 and time.monotonic() < deadline:
        reranker = get_shared_semantic_reranker()
        scores = reranker.score_texts(clean_instructions, [item["url"] for item in links_list])
        for item, sc in zip(links_list, scores, strict=True):
            safe_sc = float(sc) if math.isfinite(float(sc)) else 0.0
            item["score"] = round(0.4 * item["score"] + 0.6 * safe_sc, 4)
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
    base_url_norm = str(mapped.get("base_url") or url)
    seed_dom = extract_domain(base_url_norm)
    seed_cache_key = _dns_cache_key(base_url_norm)
    crawl_dns_cache: dict[str, bool] = {seed_cache_key: True} if seed_cache_key else {}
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
    warnings: list[str] = []
    partial = False

    rem = deadline - time.monotonic()
    if missing_urls and rem > 0:

        def _make_scrape_task(target_u: str) -> Callable[[], dict[str, Any]]:
            def _run() -> dict[str, Any]:
                task_rem = deadline - time.monotonic()
                if task_rem <= 0:
                    return {"error": "Request deadline reached"}
                res = call_with_supported_kwargs(
                    scrape_func,
                    target_u,
                    max_length=eff_max_length,
                    timeout=min(8.0, task_rem),
                    output_format=output_format,
                )
                return res if isinstance(res, dict) else {"error": "invalid scrape response"}

            return _run

        completed, errors, timed_out = run_daemon_tasks(
            [(u, _make_scrape_task(u)) for u in missing_urls],
            max_workers=min(4, len(missing_urls)),
            timeout=rem,
            thread_prefix="crawl-scrape",
        )
        for u_res, p_res in completed:
            prefetched[u_res] = p_res
        for u_res, exc in errors:
            prefetched[u_res] = {"error": sanitize_error_text(exc)}
        if timed_out:
            partial = True
            warnings.append("Crawl timed out before fetching all discovered pages.")
    elif missing_urls:
        partial = True
        warnings.append("Crawl deadline reached before fetching remaining pages.")

    chunker = HeadingPassageChunker()
    reranker = get_shared_semantic_reranker()
    seen_hashes: list[int] = []
    crawled_results: list[dict[str, Any]] = []
    score_bodies: list[str] = []

    failed_pages = 0
    for u in target_urls:
        raw_p = prefetched.get(u) or {}
        if raw_p.get("error"):
            failed_pages += 1
            continue
        raw_html = str(raw_p.get("raw_html") or "")
        raw_content = str(raw_p.get("content") or "").strip()
        parsed_html = (
            extract_html_content(raw_html, url=u, output_format=output_format, include_links=True, include_images=True)
            if raw_html
            else {
                "content": markdown_to_plain_text(raw_content) if output_format == "text" else raw_content,
                "markdown": str(raw_p.get("markdown") or raw_content),
                "images": list(raw_p.get("images") or []),
                "favicon": str(raw_p.get("favicon") or ""),
            }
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
        md_full = str(parsed_html.get("markdown") or body)
        md_out = md_full[:eff_max_length]
        body_out = body[:eff_max_length]
        sec_flags_set: set[str] = set()
        for p in passages:
            sec_flags_set.update(p.security_flags)
        scan_targets = [body]
        if md_full and md_full != body:
            scan_targets.append(md_full)
        for scan_target in scan_targets:
            sec_flags_set.update(SecurityScanner.scan_for_injection(scan_target))
            if "possible_prompt_injection" in sec_flags_set:
                break
        sec_flags = sorted(sec_flags_set)
        score_bodies.append(body[:1500])

        crawled_results.append(
            {
                "url": u,
                "raw_content": body_out,
                "markdown": md_out,
                "images": list(parsed_html.get("images") or []),
                "favicon": str(parsed_html.get("favicon") or ""),
                "chunks": [p.to_dict() for p in passages],
                "score": 0.8,
                "security_flags": sec_flags,
            }
        )

    if failed_pages > 0:
        partial = True
        warnings.append(f"Failed to scrape {failed_pages} discovered page(s).")

    if clean_instructions and crawled_results and time.monotonic() < deadline:
        # Score all crawled bodies in one batch so IDF reflects the whole crawl corpus.
        batch_scores = reranker.score_texts(clean_instructions, score_bodies)
        for item, rel_score in zip(crawled_results, batch_scores, strict=True):
            safe_rel = float(rel_score) if math.isfinite(float(rel_score)) else 0.0
            item["score"] = round(safe_rel, 4)
        crawled_results.sort(key=lambda r: float(r.get("score") or 0.0), reverse=True)

    result_payload: dict[str, Any] = {
        "base_url": base_url_norm,
        "results": crawled_results,
        "response_time": round(time.perf_counter() - t0, 3),
    }
    if partial:
        result_payload["partial"] = True
    if warnings:
        result_payload["warnings"] = warnings
    return result_payload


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
        min_len = 2 if _HAS_CJK_RE.search(t) else 3
        if len(t) >= min_len and not t.isdigit():
            freq[t] = freq.get(t, 0) + 1
    top_terms = [k for k, _ in sorted(freq.items(), key=lambda kv: kv[1], reverse=True)[:8]]
    base_tokens = {t.lower() for t in MultilingualTokenizer.tokenize(" ".join(base_parts))}
    sig = " ".join(base_parts + [t for t in top_terms if t.lower() not in base_tokens])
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
    include_raw_content: bool = False,
    include_images: bool = False,
    include_favicon: bool = False,
    timeout: float = 15.0,
    cache: Any = None,
) -> RetrievalResponse:
    """Find web pages topically and semantically similar to ``url``."""
    clean_url = url.strip() if isinstance(url, str) else ""
    if not clean_url or not is_safe_retrieval_url(clean_url, resolve_dns=True):
        return RetrievalResponse(warnings=["Blocked or invalid URL for findSimilar (SSRF check failed)."])

    eff_timeout = _coerce_bounded_float(timeout, default=15.0, minimum=1.0, maximum=60.0)
    deadline = time.monotonic() + eff_timeout
    seed_norm = normalize_url(clean_url) or clean_url
    seed_dom = extract_domain(seed_norm)
    seed_scrape_error = ""
    svc = RetrievalService(search_func=search_func, scrape_func=scrape_func, cache=cache)
    try:
        seed_scrape = svc._scrape_page_cached(clean_url, max_length=6000, timeout=min(8.0, eff_timeout))
    except Exception as exc:  # noqa: BLE001 - a seed scrape failure must not fail findSimilar
        # The seed page supplies the similarity signature. A scraper backend
        # failure (network error, unexpected exception) must degrade to a
        # URL/keyword-based query, not abort the whole request with a 500.
        seed_scrape = {"error": sanitize_error_text(exc)}
        seed_scrape_error = sanitize_error_text(exc)
    seed_body = str(seed_scrape.get("content") or "") if isinstance(seed_scrape, dict) else ""
    seed_title = str(seed_scrape.get("title") or "") if isinstance(seed_scrape, dict) else ""
    if not seed_scrape_error and isinstance(seed_scrape, dict) and seed_scrape.get("error"):
        seed_scrape_error = sanitize_error_text(seed_scrape["error"])
    if not seed_title and isinstance(seed_scrape, dict) and seed_scrape.get("raw_html"):
        seed_title = extract_html_title(str(seed_scrape["raw_html"]))

    seed_query = _extract_seed_signature(seed_body, title=seed_title, url=seed_norm)

    eff_exc = normalize_domain_list(exclude_domains)
    if exclude_source_domain and seed_dom and seed_dom not in eff_exc:
        eff_exc.append(seed_dom)

    eff_num_results = _coerce_bounded_int(num_results, default=8, minimum=1, maximum=50)
    rem_timeout = deadline - time.monotonic()
    if rem_timeout <= 0.0:
        resp = RetrievalResponse(warnings=["findSimilar deadline reached after seed extraction."])
    else:
        resp = svc.search(
            query=seed_query,
            mode="balanced",
            count=max(1, min(eff_num_results + 2, 50)),
            timeout=rem_timeout,
            include_domains=include_domains,
            exclude_domains=eff_exc or None,
            start_date=start_published_date,
            end_date=end_published_date,
            category=category,
            include_raw_content=include_raw_content,
            include_images=include_images,
            include_favicon=include_favicon,
        )

    # Filter out the seed URL itself & re-rank by semantic similarity to seed document
    seed_key = get_dedup_key(seed_norm) or seed_norm
    seed_ref = f"{seed_title}\n{seed_body[:1500]}".strip() or seed_query
    filtered: list[RetrievalResultItem] = [
        r for r in resp.results if (get_dedup_key(r.url) or normalize_url(r.url)) != seed_key
    ]
    if filtered and time.monotonic() < deadline:
        reranker = get_shared_semantic_reranker()
        cand_texts = [f"{r.title}\n{r.snippet}\n{r.raw_content[:1200]}" for r in filtered]
        sim_scores = reranker.score_texts(seed_ref, cand_texts)
        for item, sim in zip(filtered, sim_scores, strict=True):
            safe_sim = float(sim) if math.isfinite(float(sim)) else 0.0
            safe_base = float(item.score) if math.isfinite(float(item.score)) else 0.0
            item.score = round(0.5 * safe_base + 0.5 * safe_sim, 4)
        filtered.sort(key=lambda x: x.score, reverse=True)

    capped = filtered[:eff_num_results]
    for idx, item in enumerate(capped, start=1):
        new_id = f"src_{idx:02d}"
        item.id = new_id
        for ev_idx, ev in enumerate(item.evidence, start=1):
            ev.source_id = new_id
            ev.id = f"{new_id}_p{ev_idx:02d}"
    resp.results = capped
    if seed_scrape_error and seed_scrape_error not in resp.warnings:
        resp.warnings.append(f"Seed page extraction failed: {seed_scrape_error[:200]}")
    return resp
