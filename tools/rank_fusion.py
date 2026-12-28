#!/usr/bin/env python3
"""Reciprocal Rank Fusion (RRF) and Multi-Signal Scoring Module for SearXNG.

Implements:
- Standard RRF: sum(1 / (k + rank)) across multiple queries and engines
- Multi-engine consensus bonus
- Detailed score breakdown tracking (score_components)
- Partial results and engine failure resilience
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from deduplication import deduplicate_results
from url_normalizer import extract_domain, get_dedup_key


@dataclass
class ScoreComponents:
    """Individual explainable score factors contributing to final retrieval rank."""

    fusion: float = 0.0
    lexical_relevance: float = 0.0
    semantic_relevance: float = 0.0
    freshness: float = 0.0
    source_quality: float = 0.0
    engine_consensus: float = 0.0

    def to_dict(self) -> dict[str, float]:
        """Convert score components to rounded float dictionary."""

        def _safe_r(v: float) -> float:
            return round(v, 4) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else 0.0

        return {
            "fusion": _safe_r(self.fusion),
            "lexical_relevance": _safe_r(self.lexical_relevance),
            "semantic_relevance": _safe_r(self.semantic_relevance),
            "freshness": _safe_r(self.freshness),
            "source_quality": _safe_r(self.source_quality),
            "engine_consensus": _safe_r(self.engine_consensus),
        }


@dataclass(frozen=True)
class FusionConfig:
    """Configuration for Reciprocal Rank Fusion and consensus weighting."""

    # Standard RRF smoothing constant (default: 60)
    rrf_k: int = 60
    # Bonus multiplier per additional agreeing search engine
    consensus_bonus_per_engine: float = 0.15
    # Maximum consensus bonus cap
    max_consensus_bonus: float = 0.45
    # Bonus multiplier when an item matches multiple expanded queries
    multi_query_bonus: float = 0.20
    # Maximum multi-query bonus cap
    max_multi_query_bonus: float = 0.40

    def __init__(
        self,
        rrf_k: int = 60,
        consensus_bonus_per_engine: float = 0.15,
        max_consensus_bonus: float = 0.45,
        multi_query_bonus: float = 0.20,
        max_multi_query_bonus: float = 0.40,
        k: float | None = None,
        consensus_weight: float | None = None,
    ) -> None:
        raw_k = rrf_k if isinstance(rrf_k, int) and not isinstance(rrf_k, bool) else 60
        if k is not None and not isinstance(k, bool):
            try:
                raw_k = int(k)
            except ValueError, TypeError, OverflowError:
                pass

        def _finite_nonneg(val: Any, default: float) -> float:
            if isinstance(val, bool) or val is None:
                return default
            try:
                f = float(val)
            except TypeError, ValueError, OverflowError:
                return default
            return max(0.0, f) if math.isfinite(f) else default

        object.__setattr__(self, "rrf_k", max(1, raw_k))
        object.__setattr__(
            self,
            "consensus_bonus_per_engine",
            _finite_nonneg(consensus_weight if consensus_weight is not None else consensus_bonus_per_engine, 0.15),
        )
        object.__setattr__(self, "max_consensus_bonus", _finite_nonneg(max_consensus_bonus, 0.45))
        object.__setattr__(self, "multi_query_bonus", _finite_nonneg(multi_query_bonus, 0.20))
        object.__setattr__(self, "max_multi_query_bonus", _finite_nonneg(max_multi_query_bonus, 0.40))


@dataclass
class EngineRankItem:
    """Input rank record from an engine or query."""

    url: str
    title: str = ""
    snippet: str = ""
    engine: str = "unknown"
    rank: int = 1
    query: str = ""
    canonical_url: str = ""


@dataclass
class FusedItem:
    """Output fused document with consensus scores."""

    url: str
    title: str
    snippet: str
    score: float
    engines: list[str]
    matched_queries: list[str]
    score_components: ScoreComponents
    raw_item: dict[str, Any] = field(default_factory=dict)


RRFConfig = FusionConfig


class ReciprocalRankFusion:
    """Aggregates and ranks search results across multiple queries and search engines."""

    def __init__(self, config: FusionConfig | None = None) -> None:
        self.config = config or FusionConfig()

    def fuse_query_runs(
        self,
        query_runs: list[dict[str, Any]],
        engine_weights: dict[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        """Fuse search results across multiple query executions and engines.

        Args:
            query_runs: List of query results, each formatted as:
                {
                    "query": str,
                    "results": list[dict[str, Any]],
                    "failed_engines": list[str] (optional),
                }

        Returns:
            Deduplicated, RRF-scored list of document dictionaries.
        """
        if not query_runs:
            return []

        # Map dedup_key -> aggregated item state
        # State: {
        #   "item": dict,
        #   "rrf_score": float,
        #   "engine_ranks": dict[str, int],  # engine -> best rank
        #   "query_ranks": dict[str, int],   # query -> best rank
        #   "matched_queries": set[str],
        #   "engines": set[str],
        # }
        norm_weights: dict[str, float] = {}
        if isinstance(engine_weights, dict):
            for wk, wv in engine_weights.items():
                if not isinstance(wk, str) or isinstance(wv, bool) or wv is None:
                    continue
                try:
                    wf = float(wv)
                except TypeError, ValueError, OverflowError:
                    continue
                if math.isfinite(wf):
                    norm_weights[wk.strip().lower()] = wf

        doc_states: dict[str, dict[str, Any]] = {}
        key_to_primary: dict[str, str] = {}

        for run in query_runs:
            if not isinstance(run, dict):
                continue
            q_text = str(run.get("query") or "").strip()
            raw_results = run.get("results") or []
            if not isinstance(raw_results, list):
                continue

            dict_results = [r for r in raw_results if isinstance(r, dict)]

            # Record each item's earliest original 1-based position within the run so
            # distinct multi-engine combinations keep their relative ordering after grouping.
            orig_pos_by_key: dict[str, int] = {}
            for orig_idx, item in enumerate(dict_results, start=1):
                u_raw = str(item.get("url") or "").strip()
                if not u_raw:
                    continue
                u_k = get_dedup_key(u_raw)
                if u_k and u_k not in orig_pos_by_key:
                    orig_pos_by_key[u_k] = orig_idx

            # Deduplicate per engine within the query run so spam from the same engine
            # collapses without prematurely discarding distinct engines' ranks before RRF.
            engine_groups: dict[str, list[dict[str, Any]]] = {}
            for item in dict_results:
                raw_eng = item.get("engine") or item.get("source")
                raw_engines_val = item.get("engines")
                if raw_eng:
                    eng_key = str(raw_eng).strip().lower()
                elif isinstance(raw_engines_val, str):
                    eng_key = raw_engines_val.strip().lower()
                elif isinstance(raw_engines_val, (list, tuple, set, frozenset)):
                    eng_key = "|".join(
                        sorted({str(e).strip().lower() for e in raw_engines_val if e is not None and str(e).strip()})
                    )
                else:
                    eng_key = ""
                engine_groups.setdefault(eng_key, []).append(item)

            deduped_entries: list[tuple[int, int, dict[str, Any]]] = []
            for group_items in engine_groups.values():
                deduped_group = deduplicate_results(group_items, query=q_text)
                for pos_idx, item in enumerate(deduped_group, start=1):
                    u_raw = str(item.get("url") or "").strip()
                    u_k = get_dedup_key(u_raw) if u_raw else ""
                    orig_idx = orig_pos_by_key.get(u_k, pos_idx)
                    deduped_entries.append((orig_idx, pos_idx, item))

            deduped_entries.sort(key=lambda entry: entry[0])
            eng_next_rank: dict[str, int] = {}

            for _orig_idx, pos_idx, item in deduped_entries:
                url = str(item.get("url") or "").strip()
                if not url:
                    continue

                raw_rank = item.get("rank")
                explicit_rank: int | None = None
                try:
                    if raw_rank is not None and not isinstance(raw_rank, bool):
                        explicit_rank = max(1, int(raw_rank))
                except ValueError, TypeError, OverflowError:
                    explicit_rank = None

                canonical_url = str(item.get("canonical_url") or "").strip()
                url_key = get_dedup_key(url)
                canon_key = get_dedup_key(canonical_url) if canonical_url else ""
                d_key = canon_key or url_key
                if not d_key:
                    continue
                primary_key = key_to_primary.get(canon_key) or key_to_primary.get(url_key) or d_key
                raw_engines = item.get("engines")
                item_engines: list[str] = []
                if isinstance(raw_engines, (list, tuple, set, frozenset)):
                    for e in raw_engines:
                        en = str(e).strip().lower() if e is not None else ""
                        if en and en not in item_engines:
                            item_engines.append(en)
                elif isinstance(raw_engines, str) and raw_engines.strip():
                    item_engines = [raw_engines.strip().lower()]
                single_eng = str(item.get("engine") or item.get("source") or "").strip().lower()
                if single_eng and single_eng not in item_engines:
                    item_engines.append(single_eng)

                item_matched_queries: set[str] = {q_text} if q_text else set()
                raw_mq = item.get("matched_queries")
                if isinstance(raw_mq, (list, tuple, set, frozenset)):
                    for mq in raw_mq:
                        mq_s = str(mq or "").strip()
                        if mq_s:
                            item_matched_queries.add(mq_s)

                # Track the best rank per (query, engine) so mixed engine="..." and
                # engines=["...", "..."] rows never double-count the same engine's RRF term.
                def _eng_weight(eng_name: str) -> float:
                    if not norm_weights or not eng_name:
                        return 1.0
                    return max(0.3, min(1.5, norm_weights.get(eng_name, 1.0)))

                contrib_engines = item_engines if item_engines else [""]
                per_engine_rank: dict[str, int] = {}
                for e in contrib_engines:
                    next_r = eng_next_rank.get(e, 0) + 1
                    eng_next_rank[e] = next_r
                    per_engine_rank[e] = explicit_rank if explicit_rank is not None else next_r
                rank_idx = min(per_engine_rank.values()) if per_engine_rank else pos_idx

                if primary_key not in doc_states:
                    qe_ranks: dict[tuple[str, str], tuple[int, float]] = {
                        (q_text, e): (per_engine_rank[e], _eng_weight(e)) for e in contrib_engines
                    }
                    doc_states[primary_key] = {
                        "item": dict(item),
                        "qe_ranks": qe_ranks,
                        "rrf_score": 0.0,
                        "engine_ranks": {e: per_engine_rank[e] for e in item_engines},
                        "query_ranks": {q_text: rank_idx} if q_text else {},
                        "matched_queries": set(item_matched_queries),
                        "engines": set(item_engines),
                    }
                    if url_key:
                        key_to_primary.setdefault(url_key, primary_key)
                    if canon_key:
                        key_to_primary.setdefault(canon_key, primary_key)
                else:
                    state = doc_states[primary_key]
                    if url_key:
                        key_to_primary.setdefault(url_key, primary_key)
                    if canon_key:
                        key_to_primary.setdefault(canon_key, primary_key)
                    state["matched_queries"].update(item_matched_queries)
                    if q_text and (q_text not in state["query_ranks"] or rank_idx < state["query_ranks"][q_text]):
                        state["query_ranks"][q_text] = rank_idx

                    qe_ranks = state["qe_ranks"]
                    for e in contrib_engines:
                        e_rank = per_engine_rank[e]
                        qe_key = (q_text, e)
                        prev_qe = qe_ranks.get(qe_key)
                        if prev_qe is None or e_rank < prev_qe[0]:
                            qe_ranks[qe_key] = (e_rank, _eng_weight(e))
                    for e in item_engines:
                        state["engines"].add(e)
                        e_rank = per_engine_rank[e]
                        if e not in state["engine_ranks"] or e_rank < state["engine_ranks"][e]:
                            state["engine_ranks"][e] = e_rank

                    # Merge duplicate URLs and content
                    curr_item = state["item"]
                    raw_existing = curr_item.get("duplicate_urls")
                    # Always own the list. Adopting the source item's list would
                    # append to input the caller still holds, and sharing one
                    # list between fused items leaks duplicates across results.
                    existing_dups = list(raw_existing) if isinstance(raw_existing, list) else []
                    curr_item["duplicate_urls"] = existing_dups
                    if url not in existing_dups and url != curr_item.get("url"):
                        existing_dups.append(url)
                    raw_dups = item.get("duplicate_urls")
                    if isinstance(raw_dups, list):
                        for dup in raw_dups:
                            if dup and dup not in existing_dups and dup != curr_item.get("url"):
                                existing_dups.append(dup)

                    # Update content if new item has longer snippet
                    new_text = str(item.get("content") or item.get("snippet") or "")
                    cur_text = str(curr_item.get("content") or curr_item.get("snippet") or "")
                    if len(new_text) > len(cur_text):
                        curr_item["content"] = new_text
                        if "snippet" in curr_item:
                            curr_item["snippet"] = new_text

        if not doc_states:
            return []

        for state in doc_states.values():
            qe_ranks = state["qe_ranks"]
            state["rrf_score"] = sum(
                weight_mult / (self.config.rrf_k + best_rank) for best_rank, weight_mult in qe_ranks.values()
            )

        # Find max raw RRF score to normalize between 0.0 and 1.0
        max_raw_rrf = max(s["rrf_score"] for s in doc_states.values()) or 1.0

        fused_items: list[dict[str, Any]] = []
        for state in doc_states.values():
            base_item = state["item"]
            normalized_rrf = state["rrf_score"] / max_raw_rrf

            # Calculate multi-engine consensus bonus
            engine_count = len(state["engines"])
            if engine_count > 1:
                consensus_bonus = min(
                    (engine_count - 1) * self.config.consensus_bonus_per_engine,
                    self.config.max_consensus_bonus,
                )
            else:
                consensus_bonus = 0.0

            # Calculate multi-query match bonus
            query_count = len(state["matched_queries"])
            if query_count > 1:
                query_bonus = min(
                    (query_count - 1) * self.config.multi_query_bonus,
                    self.config.max_multi_query_bonus,
                )
            else:
                query_bonus = 0.0

            total_fusion_score = normalized_rrf + consensus_bonus + query_bonus

            base_item["engines"] = sorted(state["engines"])
            base_item["engine_ranks"] = state["engine_ranks"]
            base_item["matched_queries"] = sorted(state["matched_queries"])
            base_item["domain"] = base_item.get("domain") or extract_domain(str(base_item.get("url") or ""))

            # Attach initial score components
            comps = ScoreComponents(
                fusion=total_fusion_score,
                lexical_relevance=0.0,
                freshness=0.0,
                source_quality=0.0,
                engine_consensus=consensus_bonus,
            )
            base_item["score"] = total_fusion_score
            base_item["score_components"] = comps

            fused_items.append(base_item)

        # Sort by total fusion score descending
        fused_items.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
        return fused_items


def fuse_results(
    query_runs: list[dict[str, Any]],
    config: FusionConfig | None = None,
) -> list[dict[str, Any]]:
    """Convenience helper for Reciprocal Rank Fusion."""
    fusion = ReciprocalRankFusion(config=config)
    return fusion.fuse_query_runs(query_runs)


def reciprocal_rank_fusion(
    candidates: list[EngineRankItem],
    config: FusionConfig | None = None,
) -> list[FusedItem]:
    """Apply Reciprocal Rank Fusion on candidates from multiple queries and engines."""
    cfg = config or FusionConfig()
    query_runs_map: dict[str, list[dict[str, Any]]] = {}
    for c in candidates:
        q = c.query or ""
        item_dict = {
            "url": c.url,
            "title": c.title,
            "content": c.snippet,
            "snippet": c.snippet,
            "engine": c.engine,
            "source": c.engine,
            "rank": max(1, c.rank),
            "canonical_url": c.canonical_url,
        }
        query_runs_map.setdefault(q, []).append(item_dict)

    query_runs = [{"query": q, "results": res} for q, res in query_runs_map.items()]
    fused_dicts = ReciprocalRankFusion(config=cfg).fuse_query_runs(query_runs)

    out: list[FusedItem] = []
    for d in fused_dicts:
        comps = d.get("score_components")
        if not isinstance(comps, ScoreComponents):
            comps = ScoreComponents()
        out.append(
            FusedItem(
                url=str(d.get("url") or ""),
                title=str(d.get("title") or ""),
                snippet=str(d.get("content") or d.get("snippet") or ""),
                score=float(d.get("score") or 0.0),
                engines=list(d.get("engines") or []),
                matched_queries=list(d.get("matched_queries") or []),
                score_components=comps,
                raw_item=d,
            )
        )
    return out
