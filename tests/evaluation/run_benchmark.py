#!/usr/bin/env python3
"""Retrieval Quality, Groundedness & Performance Evaluation Benchmark for SearXNG.

Evaluates:
- Precision@5, Recall@10, MRR, nDCG@10
- GenAI Groundedness Metrics: Answerability, Passage Precision, Citation Support, Token Efficiency
- Deduplication rate, Official source presence rate, Citable evidence passage rate, Extraction success rate
- Latency (mean, p50, p95), Payload size, Partial failure rate
- Optional: Live comparison vs Tavily / Exa, BYO-LLM-as-judge, Weight tuning, CI regression gates
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import ipaddress
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

# Ensure workspace tools directory is in sys.path
EVAL_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(EVAL_DIR))
TOOLS_DIR = os.path.join(REPO_ROOT, "tools")
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

from lexical_rerank import MultilingualTokenizer
from llm_layer import LLMConfig, OptionalLLMLayer
from retrieval_models import RetrievalResponse, RetrievalResultItem, sanitize_error_text
from retrieval_service import RetrievalService
from url_normalizer import extract_domain, normalize_url


@dataclass
class QueryBenchmarkResult:
    """Telemetry and metrics for a single evaluated query execution."""

    query_id: str
    query_text: str
    language: str
    mode: str
    elapsed_ms: float
    total_chars: int
    precision_at_5: float
    recall_at_10: float
    mrr: float
    ndcg_at_10: float
    dedup_rate: float | None
    official_source_present: bool
    evidence_rate: float
    extract_success_rate: float
    is_partial: bool
    answerability: float = 0.0
    passage_precision: float = 0.0
    citation_support: float = 0.0
    token_efficiency: float = 0.0


def calculate_dcg(relevance_scores: list[float], k: int) -> float:
    """Compute Discounted Cumulative Gain at rank k."""
    dcg = 0.0
    for i, rel in enumerate(relevance_scores[:k], start=1):
        if rel > 0:
            dcg += (2.0**rel - 1.0) / math.log2(i + 1.0)
    return dcg


def calculate_ndcg(
    relevance_scores: list[float],
    k: int,
    ideal_scores: list[float] | None = None,
) -> float:
    """Compute Normalized Discounted Cumulative Gain at rank k."""
    dcg = calculate_dcg(relevance_scores, k)
    ref_ideal = sorted(relevance_scores if ideal_scores is None else ideal_scores, reverse=True)
    idcg = calculate_dcg(ref_ideal, k)
    if idcg <= 0.0:
        return 0.0
    return min(1.0, dcg / idcg)


def compute_citation_support(
    answer_text: str,
    cited_ids: list[str],
    result_by_id: dict[str, RetrievalResultItem],
) -> float:
    """Measure fraction of cited claims whose content is lexically grounded in valid cited sources."""
    if not answer_text or not cited_ids:
        return 0.0
    cite_re = re.compile(r"\[([A-Za-z]+_\d+(?:\s*,\s*[A-Za-z]+_\d+)*)\]")
    raw_segments = [
        s.strip() for s in re.split(r"(?<=[.!?。！？])\s+(?!\[[A-Za-z]+_\d+)|\n+", answer_text) if s.strip()
    ]
    segments: list[str] = []
    for raw_seg in raw_segments:
        if segments and not cite_re.sub("", raw_seg).strip() and cite_re.search(raw_seg):
            segments[-1] = f"{segments[-1]} {raw_seg}"
        else:
            segments.append(raw_seg)
    claim_scores: list[float] = []
    for seg in segments:
        ids_in_seg: list[str] = []
        for grp in cite_re.findall(seg):
            for tok in grp.split(","):
                cid = tok.strip()
                if cid:
                    ids_in_seg.append(cid)
        if not ids_in_seg:
            continue
        clean_claim = cite_re.sub("", seg).strip()
        claim_tokens = {t.lower() for t in MultilingualTokenizer.tokenize(clean_claim) if len(t) >= 2}
        valid_texts: list[str] = []
        for cid in ids_in_seg:
            item = result_by_id.get(cid)
            if item is not None:
                valid_texts.append(" ".join([item.title, item.snippet, *(e.text for e in item.evidence)]))
        if not valid_texts:
            claim_scores.append(0.0)
            continue
        if not claim_tokens:
            claim_scores.append(0.0)
            continue
        src_tokens = {t.lower() for t in MultilingualTokenizer.tokenize(" ".join(valid_texts)) if len(t) >= 2}
        id_ratio = len(valid_texts) / len(ids_in_seg)
        overlap = len(claim_tokens & src_tokens) / len(claim_tokens)
        claim_scores.append(id_ratio * min(1.0, overlap / 0.4))
    if claim_scores:
        return round(sum(claim_scores) / len(claim_scores), 4)
    # Fallback when cited_ids are provided without inline bracket markers
    valid_count = sum(1 for cid in cited_ids if cid in result_by_id)
    if valid_count == 0:
        return 0.0
    claim_tokens = {t.lower() for t in MultilingualTokenizer.tokenize(answer_text) if len(t) >= 2}
    if not claim_tokens:
        return round(valid_count / len(cited_ids), 4)
    src_blob = " ".join(
        " ".join([result_by_id[cid].title, result_by_id[cid].snippet, *(e.text for e in result_by_id[cid].evidence)])
        for cid in cited_ids
        if cid in result_by_id
    )
    src_tokens = {t.lower() for t in MultilingualTokenizer.tokenize(src_blob) if len(t) >= 2}
    overlap = len(claim_tokens & src_tokens) / len(claim_tokens)
    return round((valid_count / len(cited_ids)) * min(1.0, overlap / 0.4), 4)


def compute_extract_success_rate(results: list[RetrievalResultItem]) -> float:
    """Fraction of attempted page scrapes that produced usable body text."""
    attempts = sum(1.0 for r in results if r.is_scraped or r.scrape_error)
    if attempts <= 0:
        return 0.0
    successes = sum(1.0 for r in results if r.is_scraped and r.raw_content)
    return successes / attempts


def _compute_groundedness_metrics(
    resp: RetrievalResponse,
    expected_facts: list[str],
    llm_judge: OptionalLLMLayer | None = None,
) -> tuple[float, float, float, float]:
    """Compute (answerability, passage_precision, citation_support, token_efficiency)."""
    if not resp.results:
        return 0.0, 0.0, 0.0, 0.0

    # Aggregate evidence and snippet text
    all_evidence_texts: list[str] = []
    snippet_and_ev_texts: list[str] = []
    useful_chars = 0
    for r in resp.results:
        if r.title:
            snippet_and_ev_texts.append(r.title)
        if r.snippet:
            snippet_and_ev_texts.append(r.snippet)
        for ev in r.evidence:
            all_evidence_texts.append(ev.text)
            snippet_and_ev_texts.append(ev.text)
            useful_chars += len(ev.text)

    combined_low = "\n".join(snippet_and_ev_texts).lower()
    fact_terms = [f.lower() for f in expected_facts if f]
    if not fact_terms:
        # Derive fallback terms via MultilingualTokenizer so CJK queries retain content terms
        fact_terms = [t.lower() for t in MultilingualTokenizer.tokenize(resp.query.original) if len(t) >= 2]
        if not fact_terms:
            fact_terms = [w.lower() for w in re.findall(r"[A-Za-z0-9_+#.-]{3,}", resp.query.original)]

    if fact_terms:
        matched_facts = sum(1 for ft in fact_terms if ft in combined_low)
        answerability = matched_facts / len(fact_terms)
    else:
        answerability = 1.0 if snippet_and_ev_texts else 0.0

    if all_evidence_texts:
        rel_passages = 0
        q_words = {t.lower() for t in MultilingualTokenizer.tokenize(resp.query.original) if len(t) >= 2}
        if not q_words:
            q_words = {w.lower() for w in re.findall(r"[A-Za-z0-9_+#.-]{3,}", resp.query.original)}
        for pt in all_evidence_texts:
            p_low = pt.lower()
            if any(ft in p_low for ft in fact_terms) or any(qw in p_low for qw in q_words):
                rel_passages += 1
        passage_precision = rel_passages / len(all_evidence_texts)
    else:
        passage_precision = 0.0

    # Citation support: verify both citation ID validity AND lexical grounding of cited claims
    synth = (llm_judge or OptionalLLMLayer(config=LLMConfig(enabled=False))).synthesize_answer(
        resp.query.original, resp.results, depth="basic"
    )
    ans_txt = str(synth.get("answer") or "")
    cited = synth.get("citations") or []
    result_by_id = {r.id: r for r in resp.results}
    if ans_txt:
        citation_support = compute_citation_support(ans_txt, cited, result_by_id)
    else:
        citation_support = 0.0

    # Optional LLM-as-judge refinement if --llm-judge enabled and BYO-LLM configured
    if llm_judge is not None and llm_judge.is_llm_enabled():
        judge_prompt = (
            "Rate the search retrieval from 0.0 to 1.0 on answerability and passage precision. "
            'Return ONLY JSON: {"answerability": 0.0, "passage_precision": 0.0}.\n'
            f"Query: {resp.query.original}\n"
            f"Evidence:\n{combined_low[:3000]}"
        )
        raw_j = llm_judge._chat_completion([{"role": "user", "content": judge_prompt}], max_tokens=100, temperature=0.0)
        if raw_j:
            decoder = json.JSONDecoder()
            jd: dict[str, Any] | None = None
            idx_brace = raw_j.find("{")
            while idx_brace != -1:
                try:
                    cand, _ = decoder.raw_decode(raw_j, idx_brace)
                    if isinstance(cand, dict) and ("answerability" in cand or "passage_precision" in cand):
                        jd = cand
                        break
                except json.JSONDecodeError, ValueError, TypeError:
                    pass
                idx_brace = raw_j.find("{", idx_brace + 1)
            if jd is not None:
                raw_ans_j = jd.get("answerability")
                if (
                    isinstance(raw_ans_j, (int, float))
                    and not isinstance(raw_ans_j, bool)
                    and math.isfinite(float(raw_ans_j))
                ):
                    answerability = 0.5 * answerability + 0.5 * max(0.0, min(1.0, float(raw_ans_j)))
                raw_pp_j = jd.get("passage_precision")
                if (
                    isinstance(raw_pp_j, (int, float))
                    and not isinstance(raw_pp_j, bool)
                    and math.isfinite(float(raw_pp_j))
                ):
                    passage_precision = 0.5 * passage_precision + 0.5 * max(0.0, min(1.0, float(raw_pp_j)))

    serialized_len = max(1, len(json.dumps(resp.to_dict(), ensure_ascii=False)))
    if useful_chars == 0:
        useful_chars = sum(len(r.snippet) for r in resp.results)
    token_efficiency = min(1.0, useful_chars / serialized_len)

    return (
        round(answerability, 4),
        round(passage_precision, 4),
        round(citation_support, 4),
        round(token_efficiency, 4),
    )


class OfflineRetrievalEvaluator:
    """Executes deterministic offline benchmark using frozen fixtures."""

    def __init__(
        self,
        fixtures_path: str = "",
        expected_path: str = "",
        *,
        fixtures: dict[str, Any] | None = None,
        expected: dict[str, Any] | None = None,
    ) -> None:
        if fixtures is not None:
            self.fixtures: dict[str, Any] = fixtures
        elif fixtures_path:
            with open(fixtures_path, encoding="utf-8") as f:
                self.fixtures = json.load(f)
        else:
            self.fixtures = {}

        if expected is not None:
            self.expected: dict[str, Any] = expected
        elif expected_path:
            with open(expected_path, encoding="utf-8") as f:
                self.expected = json.load(f)
        else:
            self.expected = {}

    def run_evaluation(
        self,
        queries: list[dict[str, str]],
        mode: str = "balanced",
        score_weights: dict[str, float] | None = None,
        llm_judge: OptionalLLMLayer | None = None,
    ) -> list[QueryBenchmarkResult]:
        """Run benchmark across specified queries in the target mode."""
        results: list[QueryBenchmarkResult] = []

        for q_entry in queries:
            q_id = q_entry["id"]
            q_text = q_entry["query"]
            q_lang = "ja" if q_id.startswith("ja") else "en"

            fixture_data = self.fixtures.get(q_id, {})
            raw_search_results = fixture_data.get("search_results", [])
            scraped_pages_map = fixture_data.get("scraped_pages", {})
            expected_info = self.expected.get(q_id, {})

            rel_domains: set[str] = {str(d) for d in expected_info.get("relevant_domains", [])}
            off_domains: set[str] = {str(d) for d in expected_info.get("official_domains", [])}
            expected_facts = list(expected_info.get("expected_facts", []))

            def mock_search_func(_raw=raw_search_results, **kwargs: Any) -> dict[str, Any]:
                return {"results": list(_raw)}

            def mock_scrape_func(url: str, _pages=scraped_pages_map, **kwargs: Any) -> dict[str, Any]:
                norm = normalize_url(url)
                for k, v in _pages.items():
                    if norm == normalize_url(k):
                        return {"success": True, "url": url, "content": v}
                for k, v in _pages.items():
                    k_norm = normalize_url(k)
                    k_base = k_norm.rstrip("/")
                    if urllib.parse.urlsplit(k_norm).path not in ("", "/") and norm.startswith(
                        (k_base + "/", k_base + "?")
                    ):
                        return {"success": True, "url": url, "content": v}
                return {"success": False, "url": url, "error": "not in fixtures"}

            svc = RetrievalService(
                search_func=mock_search_func,
                scrape_func=mock_scrape_func,
                score_weights=score_weights,
            )

            t0 = time.perf_counter()
            with patch("retrieval_service.is_safe_retrieval_url", return_value=True):
                resp: RetrievalResponse = svc.search(query=q_text, mode=mode)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            seen_fixture_urls: set[str] = set()
            fixture_ideal_scores: list[float] = []
            for raw_item in raw_search_results:
                if not isinstance(raw_item, dict):
                    continue
                raw_url = str(raw_item.get("url") or "")
                u_norm = normalize_url(raw_url) if raw_url else ""
                if not u_norm or u_norm in seen_fixture_urls:
                    continue
                seen_fixture_urls.add(u_norm)
                raw_dom = extract_domain(raw_url)
                if raw_dom in off_domains or any(raw_dom.endswith("." + d) for d in off_domains):
                    fixture_ideal_scores.append(2.0)
                elif raw_dom in rel_domains or any(raw_dom.endswith("." + d) for d in rel_domains):
                    fixture_ideal_scores.append(1.0)
                else:
                    fixture_ideal_scores.append(0.0)

            relevance_list: list[float] = []
            matched_rel_domains: set[str] = set()
            mrr_rank = 0
            official_found = False

            top_results = resp.results
            for idx, res_item in enumerate(top_results[:10], start=1):
                item_domain = extract_domain(res_item.url)
                matched_off = [d for d in off_domains if item_domain == d or item_domain.endswith("." + d)]
                matched_rel = [d for d in rel_domains if item_domain == d or item_domain.endswith("." + d)]

                if matched_off:
                    relevance_list.append(2.0)
                    official_found = True
                    # Count only the longest matching domain to avoid double-counting parent/subdomain pairs
                    best_dom = max(matched_rel + matched_off, key=len)
                    matched_rel_domains.add(best_dom)
                    if mrr_rank == 0:
                        mrr_rank = idx
                elif matched_rel:
                    relevance_list.append(1.0)
                    best_dom = max(matched_rel, key=len)
                    matched_rel_domains.add(best_dom)
                    if mrr_rank == 0:
                        mrr_rank = idx
                else:
                    relevance_list.append(0.0)

            # True Precision@5 always uses fixed denominator 5.0
            p_at_5 = sum(1.0 for s in relevance_list[:5] if s > 0) / 5.0
            target_domains = rel_domains | off_domains
            recall_at_10 = min(1.0, len(matched_rel_domains) / max(len(target_domains), 1))
            mrr = 1.0 / mrr_rank if mrr_rank > 0 else 0.0
            ndcg_10 = calculate_ndcg(relevance_list, 10, ideal_scores=fixture_ideal_scores or None)

            raw_counts: dict[str, int] = {}
            for raw_item in raw_search_results:
                if not isinstance(raw_item, dict):
                    continue
                u_norm = normalize_url(str(raw_item.get("url") or ""))
                if u_norm:
                    raw_counts[u_norm] = raw_counts.get(u_norm, 0) + 1
            returned_counts: dict[str, int] = {}
            for r in resp.results:
                u_norm = normalize_url(r.url) if r.url else ""
                if u_norm:
                    returned_counts[u_norm] = returned_counts.get(u_norm, 0) + 1
            eligible_dups = sum(max(0, raw_counts.get(u, 0) - 1) for u in returned_counts)
            remaining_dups = sum(max(0, c - 1) for c in returned_counts.values())
            if eligible_dups > 0:
                dedup_rate: float | None = max(0.0, min(1.0, (eligible_dups - remaining_dups) / eligible_dups))
            elif remaining_dups > 0:
                dedup_rate = 0.0
            else:
                dedup_rate = None

            has_evidence_count = sum(1.0 for r in resp.results if len(r.evidence) > 0)
            evidence_rate = has_evidence_count / max(len(resp.results), 1)

            total_chars = sum(len(r.snippet) for r in resp.results)
            for r in resp.results:
                total_chars += sum(len(e.text) for e in r.evidence)

            extract_success_rate = compute_extract_success_rate(resp.results)
            ans_score, pass_prec, cit_supp, tok_eff = _compute_groundedness_metrics(
                resp, expected_facts, llm_judge=llm_judge
            )

            results.append(
                QueryBenchmarkResult(
                    query_id=q_id,
                    query_text=q_text,
                    language=q_lang,
                    mode=mode,
                    elapsed_ms=elapsed_ms,
                    total_chars=total_chars,
                    precision_at_5=p_at_5,
                    recall_at_10=recall_at_10,
                    mrr=mrr,
                    ndcg_at_10=ndcg_10,
                    dedup_rate=dedup_rate,
                    official_source_present=official_found,
                    evidence_rate=evidence_rate,
                    extract_success_rate=extract_success_rate,
                    is_partial=resp.partial,
                    answerability=ans_score,
                    passage_precision=pass_prec,
                    citation_support=cit_supp,
                    token_efficiency=tok_eff,
                )
            )

        return results


_ROUTING_SYNONYMS: dict[str, str] = {
    "read": "extract",
    "reads": "extract",
    "reading": "extract",
    "content": "extract",
    "contents": "extract",
    "compare": "search",
    "comparing": "search",
    "comparison": "search",
    "vs": "search",
    "versus": "search",
    "benchmark": "search",
    "benchmarks": "search",
    "discover": "find",
    "discovering": "find",
    "website": "page",
    "websites": "page",
    "pages": "page",
    "urls": "url",
}


def _normalize_routing_tokens(text: str) -> set[str]:
    """Tokenize with light suffix stemming and domain synonym normalization for MCP routing."""
    out: set[str] = set()
    for raw in MultilingualTokenizer.tokenize(text):
        tok = raw.lower()
        if len(tok) < 2:
            continue
        out.add(_ROUTING_SYNONYMS.get(tok, tok))
        if tok.isascii() and tok.isalpha() and len(tok) > 4:
            for suffix in ("ing", "ed", "es", "s"):
                if tok.endswith(suffix) and len(tok) - len(suffix) >= 3:
                    stem = tok[: -len(suffix)]
                    out.add(_ROUTING_SYNONYMS.get(stem, stem))
                    break
    return out


def evaluate_mcp_tool_routing() -> dict[str, Any]:
    """Score MCP tool descriptions via weighted lexical similarity against routing scenarios."""
    import mcp_server

    scenarios: list[tuple[str, str]] = [
        ("Search latest React 19 release notes", "web_search"),
        ("Compare FastAPI vs Litestar async performance", "web_search"),
        ("Read the contents of https://docs.python.org/3/library/asyncio.html", "web_extract"),
        ("Extract markdown from these two URLs: https://a.com and https://b.com", "web_extract"),
        ("Crawl all docs pages under https://docs.searxng.org/dev/", "web_crawl"),
        ("Map the site structure of https://fastapi.tiangolo.com", "web_crawl"),
        ("Find similar websites to https://tavily.com", "find_similar"),
        ("Discover competitors similar to https://exa.ai", "find_similar"),
    ]
    tool_defs = mcp_server.CONSOLIDATED_TOOLS_DEFINITIONS
    tool_features: dict[str, tuple[set[str], set[str], set[str]]] = {}
    for t in tool_defs:
        name = str(t.get("name") or "")
        desc = str(t.get("description") or "")
        split_parts = re.split(r"WHEN\s+NOT\s+TO\s+USE\s*:", desc, maxsplit=1, flags=re.IGNORECASE)
        pos_desc = split_parts[0]
        neg_desc = split_parts[1] if len(split_parts) > 1 else ""
        name_tokens = _normalize_routing_tokens(name.replace("_", " "))
        pos_tokens = _normalize_routing_tokens(pos_desc)
        neg_tokens = _normalize_routing_tokens(neg_desc) - name_tokens - pos_tokens
        tool_features[name] = (name_tokens, pos_tokens, neg_tokens)
    tool_names = set(tool_features.keys())
    missing_tools = sorted({expected for _, expected in scenarios} - tool_names)
    correct = 0
    misrouted: list[dict[str, Any]] = []
    for prompt, expected_tool in scenarios:
        p_tokens = _normalize_routing_tokens(prompt)
        scored = sorted(
            (
                (
                    3.0 * len(p_tokens & name_toks) + 1.0 * len(p_tokens & pos_toks) - 0.5 * len(p_tokens & neg_toks),
                    tname,
                )
                for tname, (name_toks, pos_toks, neg_toks) in tool_features.items()
            ),
            key=lambda pair: (-pair[0], pair[1]),
        )
        chosen = scored[0][1] if scored and scored[0][0] > 0 else ""
        if chosen == expected_tool and expected_tool in tool_names:
            correct += 1
        else:
            misrouted.append({"prompt": prompt, "expected": expected_tool, "chosen": chosen})

    return {
        "evaluation_kind": "description_lexical_overlap_heuristic",
        "consolidated_tool_count": len(tool_defs),
        "scenarios": len(scenarios),
        "correct": correct,
        "missing_tools": missing_tools,
        "misrouted": misrouted,
        "accuracy": round(correct / len(scenarios), 4),
    }


def _validate_http_url(url: str) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported URL scheme or missing host: {url!r}")
    return parsed


def _is_loopback_host(host: str | None) -> bool:
    clean = (host or "").strip().strip("[]").lower().rstrip(".")
    if not clean:
        return False
    if clean in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _live_compare(
    queries: list[dict[str, str]], *, base_url: str, compare_tavily: bool, compare_exa: bool, limit: int = 10
) -> dict[str, Any]:
    """Run live comparison against local SearXNG and optionally Tavily / Exa APIs."""
    _validate_http_url(base_url)
    sample = queries[:limit]
    report: dict[str, Any] = {
        "queries_tested": len(sample),
        "local": [],
        "tavily": [],
        "exa": [],
        "errors": [],
        "warnings": [],
    }
    max_response_bytes = 2_000_000

    def _post_json(url: str, body: dict[str, Any], headers: dict[str, str]) -> tuple[dict[str, Any], float]:
        parsed = _validate_http_url(url)
        t0 = time.perf_counter()
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        if _is_loopback_host(parsed.hostname):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            ctx = opener.open(req, timeout=20.0)
        else:
            ctx = urllib.request.urlopen(req, timeout=20.0)
        with ctx as resp:
            raw_bytes = resp.read(max_response_bytes + 1)
            if len(raw_bytes) > max_response_bytes:
                raise ValueError(f"Response exceeded {max_response_bytes} bytes truncation limit")
            data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            raise TypeError(
                f"Expected JSON object response from {parsed.hostname or 'endpoint'}, got {type(data).__name__}"
            )
        return data, round((time.perf_counter() - t0) * 1000.0, 2)

    local_api_key = (os.environ.get("SEARXNG_API_KEY") or "").strip()
    local_headers: dict[str, str] = {"Content-Type": "application/json"}
    if local_api_key:
        local_headers["X-API-Key"] = local_api_key

    tavily_key = (os.environ.get("TAVILY_API_KEY") or "").strip()
    exa_key = (os.environ.get("EXA_API_KEY") or "").strip()
    if compare_tavily and not tavily_key:
        msg = "TAVILY_API_KEY is not set; skipping Tavily live comparison."
        print(f"WARNING: {msg}", file=sys.stderr)
        report["warnings"].append(msg)
    if compare_exa and not exa_key:
        msg = "EXA_API_KEY is not set; skipping Exa live comparison."
        print(f"WARNING: {msg}", file=sys.stderr)
        report["warnings"].append(msg)

    for q_entry in sample:
        q = q_entry["query"]
        try:
            loc_data, loc_ms = _post_json(
                f"{base_url.rstrip('/')}/api/retrieval",
                {"query": q, "mode": "balanced", "count": 5},
                local_headers,
            )
            loc_results = loc_data.get("results")
            report["local"].append(
                {
                    "id": q_entry["id"],
                    "latency_ms": loc_ms,
                    "count": len(loc_results) if isinstance(loc_results, list) else 0,
                }
            )
        except urllib.error.HTTPError as exc:
            with contextlib.closing(exc):
                report["errors"].append(
                    {
                        "target": "local",
                        "id": q_entry["id"],
                        "error": f"{type(exc).__name__}: {sanitize_error_text(exc)}",
                    }
                )
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            ValueError,
            TypeError,
        ) as exc:
            report["errors"].append(
                {"target": "local", "id": q_entry["id"], "error": f"{type(exc).__name__}: {sanitize_error_text(exc)}"}
            )

        if compare_tavily and tavily_key:
            try:
                tav_data, tav_ms = _post_json(
                    "https://api.tavily.com/search",
                    {"query": q, "search_depth": "basic", "max_results": 5},
                    {"Content-Type": "application/json", "Authorization": f"Bearer {tavily_key}"},
                )
                tav_results = tav_data.get("results")
                report["tavily"].append(
                    {
                        "id": q_entry["id"],
                        "latency_ms": tav_ms,
                        "count": len(tav_results) if isinstance(tav_results, list) else 0,
                    }
                )
            except urllib.error.HTTPError as exc:
                with contextlib.closing(exc):
                    report["errors"].append(
                        {
                            "target": "tavily",
                            "id": q_entry["id"],
                            "error": f"{type(exc).__name__}: {sanitize_error_text(exc)}",
                        }
                    )
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                ValueError,
                TypeError,
            ) as exc:
                report["errors"].append(
                    {
                        "target": "tavily",
                        "id": q_entry["id"],
                        "error": f"{type(exc).__name__}: {sanitize_error_text(exc)}",
                    }
                )

        if compare_exa and exa_key:
            try:
                exa_data, exa_ms = _post_json(
                    "https://api.exa.ai/search",
                    {"query": q, "numResults": 5, "contents": {"highlights": True}},
                    {"Content-Type": "application/json", "x-api-key": exa_key},
                )
                exa_results = exa_data.get("results")
                report["exa"].append(
                    {
                        "id": q_entry["id"],
                        "latency_ms": exa_ms,
                        "count": len(exa_results) if isinstance(exa_results, list) else 0,
                    }
                )
            except urllib.error.HTTPError as exc:
                with contextlib.closing(exc):
                    report["errors"].append(
                        {
                            "target": "exa",
                            "id": q_entry["id"],
                            "error": f"{type(exc).__name__}: {sanitize_error_text(exc)}",
                        }
                    )
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                TimeoutError,
                OSError,
                json.JSONDecodeError,
                ValueError,
                TypeError,
            ) as exc:
                report["errors"].append(
                    {"target": "exa", "id": q_entry["id"], "error": f"{type(exc).__name__}: {sanitize_error_text(exc)}"}
                )

    return report


def _parse_unit_float(raw: str) -> float:
    """Parse a CLI threshold float and verify it lies within [0.0, 1.0]."""
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected float in [0.0, 1.0], got {raw!r}") from exc
    if not math.isfinite(value) or value < 0.0 or value > 1.0:
        raise argparse.ArgumentTypeError(f"Threshold must be finite and within [0.0, 1.0], got {raw!r}")
    return value


def _atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically write JSON report using mkstemp + fsync + os.replace."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_report_", suffix=".json", dir=parent or None)
    fd_closed = False
    try:
        with open(fd, "w", encoding="utf-8", newline="\n") as rf:
            fd_closed = True
            json.dump(payload, rf, indent=2, ensure_ascii=False)
            rf.flush()
            with contextlib.suppress(AttributeError, OSError):
                os.fsync(rf.fileno())
        os.replace(tmp_path, abs_path)
    finally:
        if not fd_closed:
            with contextlib.suppress(OSError):
                os.close(fd)
        if os.path.exists(tmp_path):
            with contextlib.suppress(OSError):
                os.remove(tmp_path)


def percentile(data: list[float], pct: float) -> float:
    """Calculate percentile from a sorted data list."""
    if not data:
        return 0.0
    sorted_d = sorted(data)
    idx = math.ceil((pct / 100.0) * len(sorted_d)) - 1
    return sorted_d[max(0, min(idx, len(sorted_d) - 1))]


def _load_suite(suite_name: str) -> tuple[list[dict[str, str]], dict[str, Any], dict[str, Any]]:
    queries: list[dict[str, str]] = []
    fixtures: dict[str, Any] = {}
    expected: dict[str, Any] = {}

    packs: list[tuple[str, str, str, str]] = []
    if suite_name == "core":
        packs.append(("queries_ja.jsonl", "queries_en.jsonl", "expected_sources.json", "offline_fixtures.json"))
    elif suite_name == "expanded":
        packs.append(("suite_160_ja.jsonl", "suite_160_en.jsonl", "suite_160_expected.json", "suite_160_fixtures.json"))
    elif suite_name == "all":
        packs.append(("queries_ja.jsonl", "queries_en.jsonl", "expected_sources.json", "offline_fixtures.json"))
        packs.append(("suite_160_ja.jsonl", "suite_160_en.jsonl", "suite_160_expected.json", "suite_160_fixtures.json"))

    for ja_fn, en_fn, exp_fn, fix_fn in packs:
        for fn in (ja_fn, en_fn):
            fp = os.path.join(EVAL_DIR, fn)
            if os.path.exists(fp):
                with open(fp, encoding="utf-8") as f:
                    for line in f:
                        if line.strip():
                            queries.append(json.loads(line.strip()))
        exp_fp = os.path.join(EVAL_DIR, exp_fn)
        if os.path.exists(exp_fp):
            with open(exp_fp, encoding="utf-8") as f:
                expected.update(json.load(f))
        fix_fp = os.path.join(EVAL_DIR, fix_fn)
        if os.path.exists(fix_fp):
            with open(fix_fp, encoding="utf-8") as f:
                fixtures.update(json.load(f))

    return queries, expected, fixtures


def main() -> int:
    parser = argparse.ArgumentParser(description="SearXNG Retrieval Benchmark")
    parser.add_argument("--mode", choices=["fast", "balanced", "deep", "all"], default="all")
    parser.add_argument("--suite", choices=["core", "expanded", "all"], default="core")
    parser.add_argument("--json", action="store_true", help="Output results in JSON format")
    parser.add_argument("--eval-mcp-routing", action="store_true", help="Evaluate MCP tool routing accuracy")
    parser.add_argument(
        "--tune-weights", action="store_true", help="Run weight ablation over composite scoring weights"
    )
    parser.add_argument(
        "--llm-judge", action="store_true", help="Include BYO-LLM-as-judge groundedness scoring when configured"
    )
    parser.add_argument("--live", action="store_true", help="Run live queries against local server")
    parser.add_argument(
        "--compare-tavily", action="store_true", help="Compare live against Tavily API (requires TAVILY_API_KEY)"
    )
    parser.add_argument(
        "--compare-exa", action="store_true", help="Compare live against Exa API (requires EXA_API_KEY)"
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8888")
    parser.add_argument("--save-report", default="", help="Optional path to save JSON report")
    parser.add_argument("--baseline", default="", help="Optional baseline JSON report path for regression check")
    parser.add_argument(
        "--min-ndcg", type=_parse_unit_float, default=0.0, help="CI gate: fail if nDCG@10 drops below threshold"
    )
    parser.add_argument(
        "--min-precision",
        type=_parse_unit_float,
        default=0.0,
        help="CI gate: fail if Precision@5 drops below threshold",
    )
    parser.add_argument(
        "--min-answerability",
        type=_parse_unit_float,
        default=0.0,
        help="CI gate: fail if Answerability drops below threshold",
    )
    parser.add_argument(
        "--min-mcp-accuracy",
        type=_parse_unit_float,
        default=None,
        help="CI gate: fail if MCP tool routing accuracy drops below threshold (0.0-1.0)",
    )
    args = parser.parse_args()

    if hasattr(sys.stdout, "reconfigure"):
        with contextlib.suppress(AttributeError, ValueError, OSError):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    queries, expected, fixtures = _load_suite(args.suite)
    if not queries:
        print(f"No benchmark queries found for suite {args.suite!r} in {EVAL_DIR}", file=sys.stderr)
        return 1
    evaluator = OfflineRetrievalEvaluator(fixtures=fixtures, expected=expected)

    modes_to_test = ["fast", "balanced", "deep"] if args.mode == "all" else [args.mode]
    llm_judge = OptionalLLMLayer() if args.llm_judge else None

    if args.tune_weights:
        ignored_flags: list[str] = []
        if args.live or args.compare_tavily or args.compare_exa:
            ignored_flags.append("--live/--compare-*")
        if args.baseline:
            ignored_flags.append("--baseline")
        if args.eval_mcp_routing or args.min_mcp_accuracy is not None:
            ignored_flags.append("--eval-mcp-routing/--min-mcp-accuracy")
        if args.mode not in ("all", "balanced"):
            ignored_flags.append(f"--mode={args.mode}")
        if ignored_flags:
            print(
                f"WARNING: --tune-weights ignores {', '.join(ignored_flags)}.",
                file=sys.stderr,
            )

        candidates = [
            {"fusion": 0.40, "lexical": 0.35, "semantic": 0.00, "source_quality": 0.15, "freshness": 0.10},
            {"fusion": 0.34, "lexical": 0.30, "semantic": 0.16, "source_quality": 0.12, "freshness": 0.08},
            {"fusion": 0.30, "lexical": 0.25, "semantic": 0.25, "source_quality": 0.12, "freshness": 0.08},
            {"fusion": 0.25, "lexical": 0.25, "semantic": 0.25, "source_quality": 0.15, "freshness": 0.10},
        ]
        tuning_out = []
        for cw in candidates:
            res = evaluator.run_evaluation(queries, mode="balanced", score_weights=cw, llm_judge=llm_judge)
            nd = sum(r.ndcg_at_10 for r in res) / len(res)
            p5 = sum(r.precision_at_5 for r in res) / len(res)
            ans = sum(r.answerability for r in res) / len(res)
            tuning_out.append(
                {
                    "weights": cw,
                    "ndcg_at_10": round(nd, 4),
                    "precision_at_5": round(p5, 4),
                    "answerability": round(ans, 4),
                }
            )
        tuning_payload = {"weight_tuning": tuning_out}
        if args.save_report:
            _atomic_write_json(args.save_report, tuning_payload)
        if args.json:
            print(json.dumps(tuning_payload, indent=2))
        else:
            for row in tuning_out:
                print(
                    f"Weights {row['weights']} -> P@5={row['precision_at_5']:.4f}, nDCG@10={row['ndcg_at_10']:.4f}, Answerability={row['answerability']:.4f}"
                )
        meets_gate = any(
            (args.min_ndcg <= 0 or row["ndcg_at_10"] >= args.min_ndcg)
            and (args.min_precision <= 0 or row["precision_at_5"] >= args.min_precision)
            and (args.min_answerability <= 0 or row["answerability"] >= args.min_answerability)
            for row in tuning_out
        )
        if not meets_gate:
            print("REGRESSION: No weight candidate met the requested --min-* gates.", file=sys.stderr)
            return 1
        return 0

    summary_data: dict[str, Any] = {}
    ja_count = sum(1 for q in queries if q["id"].startswith("ja"))
    en_count = len(queries) - ja_count

    if not args.json:
        print("=" * 80)
        print(" SearXNG for Windows Next -- Retrieval Quality & Performance Benchmark")
        print(f" Suite: {args.suite} | Total Queries: {len(queries)} (JA: {ja_count}, EN: {en_count})")
        print("=" * 80)

    for m in modes_to_test:
        run_results = evaluator.run_evaluation(queries, mode=m, llm_judge=llm_judge)

        latencies = [r.elapsed_ms for r in run_results]
        chars = [r.total_chars for r in run_results]
        p5 = sum(r.precision_at_5 for r in run_results) / len(run_results)
        r10 = sum(r.recall_at_10 for r in run_results) / len(run_results)
        mrr_avg = sum(r.mrr for r in run_results) / len(run_results)
        ndcg_avg = sum(r.ndcg_at_10 for r in run_results) / len(run_results)
        dedup_samples = [r.dedup_rate for r in run_results if r.dedup_rate is not None]
        dedup_avg = (sum(dedup_samples) / len(dedup_samples)) if dedup_samples else 0.0
        official_rate = sum(1.0 for r in run_results if r.official_source_present) / len(run_results)
        evidence_rate = sum(r.evidence_rate for r in run_results) / len(run_results)
        extract_success = sum(r.extract_success_rate for r in run_results) / len(run_results)
        partial_rate = sum(1.0 for r in run_results if r.is_partial) / len(run_results)
        ans_avg = sum(r.answerability for r in run_results) / len(run_results)
        pass_prec_avg = sum(r.passage_precision for r in run_results) / len(run_results)
        cit_avg = sum(r.citation_support for r in run_results) / len(run_results)
        tok_eff_avg = sum(r.token_efficiency for r in run_results) / len(run_results)

        mean_latency = sum(latencies) / len(latencies)
        p50_latency = percentile(latencies, 50.0)
        p95_latency = percentile(latencies, 95.0)
        mean_chars = sum(chars) / len(chars)

        summary_data[m] = {
            "mode": m,
            "queries_evaluated": len(run_results),
            "precision_at_5": round(p5, 4),
            "recall_at_10": round(r10, 4),
            "mrr": round(mrr_avg, 4),
            "ndcg_at_10": round(ndcg_avg, 4),
            "answerability": round(ans_avg, 4),
            "passage_precision": round(pass_prec_avg, 4),
            "citation_support": round(cit_avg, 4),
            "token_efficiency": round(tok_eff_avg, 4),
            "dedup_rate_pct": round(dedup_avg * 100, 2),
            "official_source_rate_pct": round(official_rate * 100, 2),
            "evidence_passage_rate_pct": round(evidence_rate * 100, 2),
            "content_extract_success_rate_pct": round(extract_success * 100, 2),
            "mean_latency_ms": round(mean_latency, 2),
            "p50_latency_ms": round(p50_latency, 2),
            "p95_latency_ms": round(p95_latency, 2),
            "mean_response_chars": int(mean_chars),
            "partial_failure_rate_pct": round(partial_rate * 100, 2),
        }

        if not args.json:
            print(f"\n[Mode: {m.upper()}]")
            print(f"  * Precision@5:              {p5:.4f}  |  Recall@10: {r10:.4f}")
            print(f"  * MRR:                      {mrr_avg:.4f}  |  nDCG@10:   {ndcg_avg:.4f}")
            print(f"  * Answerability:            {ans_avg:.4f}  |  Passage Precision: {pass_prec_avg:.4f}")
            print(f"  * Citation Support:         {cit_avg:.4f}  |  Token Efficiency:  {tok_eff_avg:.4f}")
            print(f"  * Dedup Rate (Top 10):      {dedup_avg * 100.0:.1f}%")
            print(f"  * Official Source Presence: {official_rate * 100.0:.1f}%")
            print(f"  * Citable Evidence Passages:{evidence_rate * 100.0:.1f}%")
            print(f"  * Extraction Success Rate:  {extract_success * 100.0:.1f}%")
            print(
                f"  * Latency:                  Mean: {mean_latency:.2f} ms  |  p50: {p50_latency:.2f} ms  |  p95: {p95_latency:.2f} ms"
            )
            print(f"  * Mean Payload Chars:       {int(mean_chars):,} chars")
            print(f"  * Partial Failure Rate:     {partial_rate * 100.0:.1f}%")

    if args.eval_mcp_routing or args.min_mcp_accuracy is not None:
        summary_data["mcp_routing"] = evaluate_mcp_tool_routing()

    if args.live or args.compare_tavily or args.compare_exa:
        try:
            summary_data["live_comparison"] = _live_compare(
                queries,
                base_url=args.base_url,
                compare_tavily=args.compare_tavily,
                compare_exa=args.compare_exa,
            )
        except ValueError as exc:
            print(f"LIVE COMPARE ERROR: {exc}", file=sys.stderr)
            return 1

    if args.save_report:
        _atomic_write_json(args.save_report, summary_data)

    if not args.json:
        print("\n" + "=" * 80)
        print(" Benchmark Summary Table:")
        print(" Mode      | P@5    | R@10   | MRR    | nDCG@10 | Ans    | Official% | Passages% | Latency(ms)")
        print("-----------+--------+--------+--------+---------+--------+-----------+-----------+------------")
        for _m in modes_to_test:
            d = summary_data[_m]
            print(
                f" {_m:<9} | {d['precision_at_5']:<6.4f} | {d['recall_at_10']:<6.4f} | "
                f"{d['mrr']:<6.4f} | {d['ndcg_at_10']:<7.4f} | {d['answerability']:<6.4f} | "
                f"{d['official_source_rate_pct']:<8.1f}% | {d['evidence_passage_rate_pct']:<8.1f}% | "
                f"{d['mean_latency_ms']:<8.2f}"
            )
        if "mcp_routing" in summary_data:
            mr = summary_data["mcp_routing"]
            print(f" MCP Tool Routing Accuracy: {mr['correct']}/{mr['scenarios']} ({mr['accuracy'] * 100:.1f}%)")
            if mr.get("missing_tools"):
                print(f" MCP routing references missing tools: {', '.join(mr['missing_tools'])}")
            for miss in mr.get("misrouted") or []:
                print(f"   MISROUTED: {miss['prompt']!r} -> got {miss['chosen']!r}, expected {miss['expected']!r}")
        if "live_comparison" in summary_data:
            lc = summary_data["live_comparison"]
            print(
                f" Live Comparison (tested={lc['queries_tested']}): "
                f"local={len(lc['local'])}, tavily={len(lc['tavily'])}, "
                f"exa={len(lc['exa'])}, errors={len(lc['errors'])}"
            )
            for warn in lc.get("warnings") or []:
                print(f"   WARN: {warn}")
            for err in lc.get("errors") or []:
                print(f"   ERROR [{err['target']}:{err['id']}]: {err['error']}")
        print("=" * 80)
    else:
        print(json.dumps(summary_data, indent=2, ensure_ascii=False))

    # CI Regression Gates
    exit_code = 0
    if "live_comparison" in summary_data and summary_data["live_comparison"].get("errors"):
        print(
            f"LIVE COMPARE FAILURE: {len(summary_data['live_comparison']['errors'])} error(s) occurred.",
            file=sys.stderr,
        )
        exit_code = 1
    for m in modes_to_test:
        d = summary_data[m]
        if args.min_ndcg > 0 and d["ndcg_at_10"] < args.min_ndcg:
            print(f"REGRESSION: {m} nDCG@10 {d['ndcg_at_10']} < {args.min_ndcg}", file=sys.stderr)
            exit_code = 1
        if args.min_precision > 0 and d["precision_at_5"] < args.min_precision:
            print(f"REGRESSION: {m} P@5 {d['precision_at_5']} < {args.min_precision}", file=sys.stderr)
            exit_code = 1
        if args.min_answerability > 0 and d["answerability"] < args.min_answerability:
            print(f"REGRESSION: {m} Answerability {d['answerability']} < {args.min_answerability}", file=sys.stderr)
            exit_code = 1

    if "mcp_routing" in summary_data:
        mr = summary_data["mcp_routing"]
        if mr.get("missing_tools"):
            print(f"REGRESSION: MCP routing missing tools: {', '.join(mr['missing_tools'])}", file=sys.stderr)
            exit_code = 1
        if args.min_mcp_accuracy is not None and mr["accuracy"] < args.min_mcp_accuracy:
            print(
                f"REGRESSION: MCP tool routing accuracy {mr['accuracy']:.4f} < {args.min_mcp_accuracy:.4f}",
                file=sys.stderr,
            )
            exit_code = 1

    if args.baseline:
        if not os.path.exists(args.baseline):
            print(f"BASELINE ERROR: baseline file not found: {args.baseline}", file=sys.stderr)
            exit_code = 1
        else:
            try:
                with open(args.baseline, encoding="utf-8") as bf:
                    base_data = json.load(bf)
            except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
                print(f"BASELINE ERROR: failed to parse {args.baseline}: {exc}", file=sys.stderr)
                base_data = None
                exit_code = 1
            if base_data is not None and not isinstance(base_data, dict):
                print(f"BASELINE ERROR: expected JSON object in {args.baseline}", file=sys.stderr)
                base_data = None
                exit_code = 1
            if isinstance(base_data, dict):
                for m in modes_to_test:
                    mode_entry = base_data.get(m)
                    if not isinstance(mode_entry, dict):
                        print(
                            f"BASELINE ERROR: required mode {m!r} missing or invalid in {args.baseline}",
                            file=sys.stderr,
                        )
                        exit_code = 1
                        continue
                    for metric_key, tolerance in (
                        ("ndcg_at_10", 0.02),
                        ("precision_at_5", 0.02),
                        ("recall_at_10", 0.02),
                        ("answerability", 0.02),
                    ):
                        if metric_key not in mode_entry or metric_key not in summary_data[m]:
                            print(
                                f"BASELINE ERROR: missing metric {m}.{metric_key} in {args.baseline} or current summary",
                                file=sys.stderr,
                            )
                            exit_code = 1
                            continue
                        try:
                            base_val = float(mode_entry[metric_key])
                            curr_val = float(summary_data[m][metric_key])
                        except (TypeError, ValueError) as exc:
                            print(
                                f"BASELINE ERROR: invalid metric {m}.{metric_key} in {args.baseline}: {exc}",
                                file=sys.stderr,
                            )
                            exit_code = 1
                            continue
                        if not (math.isfinite(base_val) and math.isfinite(curr_val)):
                            print(
                                f"BASELINE ERROR: non-finite metric {m}.{metric_key} "
                                f"(baseline={base_val}, current={curr_val})",
                                file=sys.stderr,
                            )
                            exit_code = 1
                            continue
                        if curr_val + tolerance < base_val:
                            print(
                                f"BASELINE REGRESSION: {m} {metric_key} {curr_val:.4f} < {base_val:.4f} (tol {tolerance})",
                                file=sys.stderr,
                            )
                            exit_code = 1

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
