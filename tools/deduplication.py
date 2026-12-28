#!/usr/bin/env python3
"""Multi-stage Deduplication and Clustering Module for SearXNG Retrieval.

Implements phased deduplication:
1. Exact normalized URL matching
2. Canonical URL matching
3. Exact normalized title matching
4. Near-duplicate title matching (Levenshtein ratio / N-gram Jaccard)
5. Snippet and content similarity clustering
6. Mirror and reprint grouping into primary clusters
"""

from __future__ import annotations

import importlib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from url_normalizer import extract_domain, get_dedup_key, normalize_url

try:
    _rf_lev: Any = importlib.import_module("rapidfuzz.distance").Levenshtein
    _HAS_RAPIDFUZZ = True
except ImportError, AttributeError:
    _rf_lev = None
    _HAS_RAPIDFUZZ = False


# Module-level cap for O(n*m) fuzzy comparisons (see DedupConfig docstring and
# levenshtein_ratio). DedupConfig.max_fuzzy_input_chars documents the value;
# the constant is read by module-level helpers that have no config access.
_FUZZY_INPUT_CAP = 256


@dataclass(frozen=True)
class DedupConfig:
    """Centralized thresholds and parameters for deduplication."""

    # Near-duplicate title similarity threshold (0.0 to 1.0)
    title_similarity_threshold: float = 0.88
    # Lower threshold when both items originate from the same domain
    same_domain_title_threshold: float = 0.82
    # Stricter threshold for fuzzy (non-exact) title merges across DIFFERENT
    # domains: character-similarity alone cannot distinguish genuinely distinct
    # results whose titles differ by one token ("chapter 1 intro" vs "chapter 2
    # intro" scores ~0.94). Cross-domain reprints with edited titles must clear
    # this higher bar; exact-title cross-domain merges remain handled by the
    # dedicated exact-match stage.
    cross_domain_title_threshold: float = 0.98
    # Word-level bigram containment required for cross-domain fuzzy title
    # merges. Character bigrams saturate near 0.95 for long template titles
    # that differ by one number; word-level containment ("unique body 1" vs
    # "unique body 2" shares only the boilerplate words) stays far below the
    # bar for distinct results while remaining ~1.0 for true reprints.
    cross_domain_title_min_word_coverage: float = 0.95
    # Minimum title character length to apply fuzzy matching (avoids false merges on "Home", "Docs")
    min_title_length_for_fuzzy: int = 12
    # Snippet/content near-duplicate similarity threshold
    snippet_similarity_threshold: float = 0.85
    # Minimum snippet character length to apply fuzzy matching
    min_snippet_length_for_fuzzy: int = 40
    # Enable canonical URL deduplication
    enable_canonical_dedup: bool = True
    # Maximum unique-bigram share of the shorter snippet below which two
    # snippets are considered near-duplicates. Boilerplate-heavy snippets that
    # share most of their text but differ in a few unique characters (e.g.
    # templated listing pages) must NOT be merged; requiring that at least this
    # fraction of the shorter text's bigrams is shared keeps distinct results
    # apart while still catching true reprints.
    snippet_min_jaccard: float = 0.95
    # Hard cap for fuzzy comparison inputs: pure-Python Levenshtein is
    # O(len1*len2); an attacker-controlled SERP title/snippet of several KB
    # would otherwise stall the search thread for seconds per pair (CPU DoS).
    max_fuzzy_input_chars: int = 256


_NON_BRAND_SUFFIX_WORDS: frozenset[str] = frozenset(
    {
        "release",
        "notes",
        "fixes",
        "fix",
        "security",
        "changelog",
        "chapter",
        "part",
        "section",
        "guide",
        "tutorial",
        "overview",
        "introduction",
        "intro",
        "faq",
        "api",
        "reference",
        "summary",
        "update",
        "updates",
        "patch",
        "issue",
        "issues",
        "manual",
        "handbook",
        "migration",
        "install",
        "installation",
        "configuration",
        "setup",
        "quickstart",
        "benchmarks",
        "benchmark",
        "architecture",
        "internals",
    }
)


_EDITORIAL_PREFIX_RE = re.compile(
    r"^[\[【]\s*(?:最新|更新|速報|解説|徹底解説|完全解説|入門|保存版|まとめ|特集|動画|公式|注目|新着|重要|お知らせ|"
    r"new|updated?|breaking|hot|video|official|exclusive|sponsored|pr|ad|notice|info|tip|tips)\s*[\]】]\s*",
    re.IGNORECASE,
)


def normalize_title(title: str) -> str:
    """Normalize title for comparison: NFKC, lowercase, strip site suffixes like ' - Example'."""
    if not title:
        return ""
    norm = unicodedata.normalize("NFKC", title).strip().lower()
    base = norm
    # Remove only known editorial prefixes like 【最新】 or [更新], preserving
    # distinguishing topic/framework tags such as [React] vs [Vue].
    norm = _EDITORIAL_PREFIX_RE.sub("", norm)
    # Remove common site name suffixes often appended by CMS: "Title - SiteName", "Title | SiteName",
    # but keep descriptive subtitles like "Python 3.12 - Release Notes" / "Security Fixes".
    m_suf = re.search(r"\s+([-–—|:])\s+([^-–—|:]+)$", norm)
    if m_suf:
        sep = m_suf.group(1)
        tail = m_suf.group(2).strip()
        tail_words = re.findall(r"[a-z0-9]+", tail)
        is_section_subtitle = any(w in _NON_BRAND_SUFFIX_WORDS for w in tail_words)
        is_brand_like = len(tail) <= 24 and len(tail_words) <= 3 and not is_section_subtitle
        if is_brand_like and (sep in ("|", "—", "–") or len(tail) <= 20):
            norm = norm[: m_suf.start()]
    # Remove excessive whitespace and punctuation
    norm = re.sub(r"[\s_]+", " ", norm).strip()
    return norm or base


def levenshtein_ratio(s1: str, s2: str, max_chars: int = _FUZZY_INPUT_CAP, *, min_ratio: float = 0.0) -> float:
    """Calculate normalized Levenshtein similarity ratio between 0.0 and 1.0.

    Uses rapidfuzz if available; otherwise uses an optimized pure-Python dynamic programming approach
    with length-ratio upper-bound pruning when ``min_ratio`` is provided.
    """
    cap = max(1, max_chars)
    s1 = s1[:cap]
    s2 = s2[:cap]
    if s1 == s2:
        return 1.0
    len1, len2 = len(s1), len(s2)
    if len1 == 0 or len2 == 0:
        return 0.0
    max_len = max(len1, len2)
    # Edit distance is at least |len1 - len2|, so ratio cannot exceed 1 - |len1 - len2| / max_len.
    if min_ratio > 0.0 and (1.0 - abs(len1 - len2) / max_len) < min_ratio:
        return 0.0
    if _HAS_RAPIDFUZZ and _rf_lev is not None:
        cutoff = min_ratio if min_ratio > 0.0 else None
        return float(_rf_lev.normalized_similarity(s1, s2, score_cutoff=cutoff))

    # Ensure s1 is shorter to minimize space
    if len1 > len2:
        s1, s2 = s2, s1
        len1, len2 = len2, len1

    prev_row = list(range(len1 + 1))
    max_allowed_dist = int((1.0 - min_ratio) * max_len + 1e-9) if min_ratio > 0.0 else max_len
    for i, c2 in enumerate(s2):
        curr_row = [i + 1] * (len1 + 1)
        row_min = curr_row[0]
        for j, c1 in enumerate(s1):
            insertions = prev_row[j + 1] + 1
            deletions = curr_row[j] + 1
            substitutions = prev_row[j] + (c1 != c2)
            val = min(insertions, deletions, substitutions)
            curr_row[j + 1] = val
            row_min = min(row_min, val)
        prev_row = curr_row
        if min_ratio > 0.0 and row_min > max_allowed_dist:
            return 0.0

    dist = prev_row[len1]
    return 1.0 - (dist / max_len)


def ngram_jaccard_similarity(s1: str, s2: str, n: int = 2, max_chars: int = _FUZZY_INPUT_CAP) -> float:
    """Compute character N-gram Jaccard similarity (well-suited for Japanese/CJK text)."""
    if n <= 0:
        return 0.0
    cap = max(1, max_chars)
    s1 = s1[:cap]
    s2 = s2[:cap]
    if s1 == s2:
        return 1.0
    if len(s1) < n or len(s2) < n:
        return levenshtein_ratio(s1, s2, max_chars=cap)

    set1 = {s1[i : i + n] for i in range(len(s1) - n + 1)}
    set2 = {s2[i : i + n] for i in range(len(s2) - n + 1)}

    intersection = len(set1 & set2)
    union = len(set1 | set2)
    if union == 0:
        return 0.0
    return intersection / union


def text_similarity(s1: str, s2: str, max_chars: int = _FUZZY_INPUT_CAP, *, min_threshold: float = 0.0) -> float:
    """Blended similarity metric combining Levenshtein ratio and character bi-gram Jaccard."""
    if not s1 or not s2:
        return 0.0
    cap = max(1, max_chars)
    a = s1[:cap]
    b = s2[:cap]
    if a == b:
        return 1.0
    # Compute cheap O(L) bigram Jaccard first so high matches or obvious mismatches skip DP.
    jac = ngram_jaccard_similarity(a, b, n=2, max_chars=cap)
    if jac >= 0.90 or (min_threshold > 0.0 and jac >= min_threshold):
        return jac
    max_len = max(len(a), len(b))
    upper_lev = 1.0 - abs(len(a) - len(b)) / max_len if max_len else 0.0
    if min_threshold > 0.0 and upper_lev < min_threshold:
        return jac
    lev = levenshtein_ratio(a, b, max_chars=cap, min_ratio=max(min_threshold, jac))
    return max(lev, jac)


def _min_coverage_ratio(s1: str, s2: str, n: int = 2, max_chars: int = _FUZZY_INPUT_CAP) -> float:
    """Return the share of the shorter string's n-grams found in the longer one.

    Used as a guard against boilerplate-only merges: two templated snippets can
    share most of their text (high Jaccard) while still describing distinct
    results ("unique body 1 ..." vs "unique body 2 ..."). If the shorter text's
    own bigrams are not almost fully contained in the longer text, the pair is
    a partial overlap, not a reprint.
    """
    cap = max(1, max_chars)
    s1 = s1[:cap]
    s2 = s2[:cap]
    if len(s1) < n or len(s2) < n:
        return 1.0
    shorter, longer = (s1, s2) if len(s1) <= len(s2) else (s2, s1)
    short_set = {shorter[i : i + n] for i in range(len(shorter) - n + 1)}
    longer_set = {longer[i : i + n] for i in range(len(longer) - n + 1)}
    if not short_set:
        return 1.0
    return len(short_set & longer_set) / len(short_set)


_CJK_CHAR_PAT = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def _is_cjk_spaceless(text: str) -> bool:
    """Return True when text contains CJK/Hangul scripts and lacks whitespace word segmentation."""
    return bool(_CJK_CHAR_PAT.search(text)) and len(text.split()) < 4


def _min_word_coverage_ratio(s1: str, s2: str, max_chars: int = _FUZZY_INPUT_CAP) -> float:
    """Return the share of the shorter string's words/tokens found in the longer one.

    Falls back to character bigram coverage for spaceless CJK/Hangul titles.
    """
    w1 = [w for w in s1.split() if w]
    w2 = [w for w in s2.split() if w]
    if not w1 or not w2 or _is_cjk_spaceless(s1) or _is_cjk_spaceless(s2):
        return _min_coverage_ratio(s1, s2, n=2, max_chars=max_chars)
    shorter, longer = (w1, w2) if len(w1) <= len(w2) else (w2, w1)
    short_set = set(shorter)
    longer_set = set(longer)
    if not short_set:
        return 1.0
    return len(short_set & longer_set) / len(short_set)


def is_near_duplicate_title(t1: str, t2: str, threshold: float = 0.88) -> bool:
    """Check if two titles are near duplicates after normalization."""
    norm1 = normalize_title(t1)
    norm2 = normalize_title(t2)
    if not norm1 or not norm2:
        return False
    if norm1 == norm2:
        return True
    return text_similarity(norm1, norm2) >= threshold


@dataclass
class DeduplicatedCluster:
    """A primary document cluster containing the best representative item and its duplicates."""

    primary_item: dict[str, Any]
    duplicate_urls: list[str] = field(default_factory=list)
    engines: list[str] = field(default_factory=list)
    matched_queries: list[str] = field(default_factory=list)
    dedup_reason: str = ""
    dedup_url_key: str = ""
    canonical_key: str = ""
    norm_title: str = ""
    norm_snippet: str = ""
    domain: str = ""


class ResultDeduplicator:
    """Phased deduplication engine for search results."""

    def __init__(self, config: DedupConfig | None = None) -> None:
        self.config = config or DedupConfig()

    def deduplicate(
        self,
        items: list[dict[str, Any]],
        query: str = "",
    ) -> list[dict[str, Any]]:
        """Deduplicate a list of raw search result dictionaries.

        Preserves primary item with all contributing engines and matched queries recorded.
        """
        if not items:
            return []

        clusters: list[DeduplicatedCluster] = []
        url_index: dict[str, DeduplicatedCluster] = {}
        exact_title_index: dict[str, list[DeduplicatedCluster]] = {}
        title_bg_index: dict[str, list[int]] = {}
        snip_bg_index: dict[str, list[int]] = {}
        cluster_tit_bg_len: list[int] = []
        cluster_snip_bg_len: list[int] = []
        cluster_snip_bgs: list[set[str]] = []
        cluster_idx_map: dict[int, int] = {}
        fuzzy_cap = max(1, self.config.max_fuzzy_input_chars)

        def _bigrams(text: str) -> set[str]:
            if len(text) < 2:
                return set()
            return {text[i : i + 2] for i in range(len(text) - 1)}

        def _index_cluster_snippet(idx: int, norm_snip_text: str) -> None:
            old_bgs = cluster_snip_bgs[idx]
            new_bgs: set[str] = (
                _bigrams(norm_snip_text[: min(300, fuzzy_cap)])
                if len(norm_snip_text) >= self.config.min_snippet_length_for_fuzzy
                else set()
            )
            for stale_bg in old_bgs - new_bgs:
                postings = snip_bg_index.get(stale_bg)
                if postings and idx in postings:
                    postings.remove(idx)
                    if not postings:
                        del snip_bg_index[stale_bg]
            cluster_snip_bgs[idx] = new_bgs
            cluster_snip_bg_len[idx] = len(new_bgs)
            for bg in new_bgs - old_bgs:
                postings = snip_bg_index.setdefault(bg, [])
                if len(postings) < 256 and idx not in postings:
                    postings.append(idx)

        def _index_cluster(idx: int, c: DeduplicatedCluster) -> None:
            cluster_idx_map[id(c)] = idx
            if c.norm_title:
                exact_title_index.setdefault(c.norm_title, []).append(c)
            t_bgs: set[str] = (
                _bigrams(c.norm_title[:fuzzy_cap])
                if len(c.norm_title) >= self.config.min_title_length_for_fuzzy
                else set()
            )
            cluster_tit_bg_len.append(len(t_bgs))
            for bg in t_bgs:
                postings = title_bg_index.setdefault(bg, [])
                if len(postings) < 256:
                    postings.append(idx)
            cluster_snip_bg_len.append(0)
            cluster_snip_bgs.append(set())
            _index_cluster_snippet(idx, c.norm_snippet)

        for item in items:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url:
                continue

            norm_url = normalize_url(url)
            dedup_url_key = get_dedup_key(url)
            canonical_url = str(item.get("canonical_url") or "").strip()
            norm_canonical = normalize_url(canonical_url) if canonical_url else ""
            canonical_key = get_dedup_key(canonical_url) if canonical_url else ""

            raw_title = str(item.get("title") or "").strip()
            norm_tit = normalize_title(raw_title)

            raw_snippet = str(item.get("content") or item.get("snippet") or "").strip()
            norm_snip = unicodedata.normalize("NFKC", raw_snippet).strip().lower()
            dom1 = str(item.get("domain") or "").strip().lower().rstrip(".").removeprefix("www.") or extract_domain(
                url
            ).lower().rstrip(".").removeprefix("www.")

            item_engines: list[str] = []
            eng = item.get("engine") or item.get("source")
            if eng:
                eng_norm = str(eng).strip().lower()
                if eng_norm:
                    item_engines.append(eng_norm)
            engs = item.get("engines")
            if isinstance(engs, (list, tuple, set, frozenset)):
                for e in engs:
                    e_str = str(e).strip().lower() if e is not None else ""
                    if e_str and e_str not in item_engines:
                        item_engines.append(e_str)

            item_matched_q: list[str] = []
            if query:
                item_matched_q.append(query)
            extra_q = item.get("matched_queries")
            if isinstance(extra_q, (list, tuple, set)):
                for q in extra_q:
                    if q and str(q) not in item_matched_q:
                        item_matched_q.append(str(q))

            item_dups: list[str] = []
            raw_dups = item.get("duplicate_urls")
            if isinstance(raw_dups, list):
                for dup in raw_dups:
                    dup_s = str(dup or "").strip()
                    if dup_s and dup_s != url and dup_s not in item_dups:
                        item_dups.append(dup_s)

            # Check matching against existing clusters (O(1) exact/canonical URL first)
            matched_cluster: DeduplicatedCluster | None = None
            match_reason = ""

            if dedup_url_key and dedup_url_key in url_index:
                matched_cluster = url_index[dedup_url_key]
                match_reason = "exact_url"
            elif self.config.enable_canonical_dedup and canonical_key and canonical_key in url_index:
                matched_cluster = url_index[canonical_key]
                match_reason = "canonical_url"

            is_cross_domain_title_eligible = (len(norm_tit) >= 28 and len(norm_tit.split()) >= 4) or (
                _is_cjk_spaceless(norm_tit) and len(norm_tit) >= 14
            )
            if matched_cluster is None and norm_tit:
                # 3. Exact normalized title match via O(1) index
                for cluster in exact_title_index.get(norm_tit, ()):
                    dom2 = cluster.domain
                    if dom1 and dom2 and dom1 == dom2:
                        matched_cluster = cluster
                        match_reason = "exact_title_same_domain"
                        break
                    if is_cross_domain_title_eligible:
                        matched_cluster = cluster
                        match_reason = "exact_title_cross_domain"
                        break

            if matched_cluster is None and clusters:
                # Build candidate cluster set via bigram inverted indices to avoid O(n^2) DP DoS.
                tit_hits: dict[int, int] = {}
                snip_hits: dict[int, int] = {}
                tit_bgs: set[str] = set()
                if len(norm_tit) >= self.config.min_title_length_for_fuzzy:
                    tit_bgs = _bigrams(norm_tit[:fuzzy_cap])
                    for bg in tit_bgs:
                        for c_idx in title_bg_index.get(bg, ()):
                            tit_hits[c_idx] = tit_hits.get(c_idx, 0) + 1
                snip_bgs: set[str] = set()
                if len(norm_snip) >= self.config.min_snippet_length_for_fuzzy:
                    snip_bgs = _bigrams(norm_snip[: min(300, fuzzy_cap)])
                    for bg in snip_bgs:
                        for c_idx in snip_bg_index.get(bg, ()):
                            snip_hits[c_idx] = snip_hits.get(c_idx, 0) + 1

                cand_scores: dict[int, int] = {}
                tit_bg_len = len(tit_bgs)
                for c_idx, hit in tit_hits.items():
                    c_t_len = cluster_tit_bg_len[c_idx]
                    if c_t_len and tit_bg_len and hit >= max(1, int(0.45 * min(tit_bg_len, c_t_len))):
                        cand_scores[c_idx] = cand_scores.get(c_idx, 0) + hit * 2
                snip_bg_len = len(snip_bgs)
                for c_idx, hit in snip_hits.items():
                    c_s_len = cluster_snip_bg_len[c_idx]
                    if c_s_len and snip_bg_len and hit >= max(1, int(0.75 * min(snip_bg_len, c_s_len))):
                        cand_scores[c_idx] = cand_scores.get(c_idx, 0) + hit

                # Bound fuzzy candidates per item while checking highest-overlap clusters first.
                top_candidates = sorted(cand_scores, key=lambda idx: cand_scores[idx], reverse=True)[:64]
                snip_sim_cache: dict[int, float] = {}
                norm_snip_300 = norm_snip[:300]

                for c_idx in top_candidates:
                    cluster = clusters[c_idx]
                    c_norm_tit = cluster.norm_title
                    c_snip = cluster.norm_snippet
                    dom2 = cluster.domain

                    # 4. Near-duplicate title match
                    if (
                        len(norm_tit) >= self.config.min_title_length_for_fuzzy
                        and len(c_norm_tit) >= self.config.min_title_length_for_fuzzy
                    ):
                        same_domain = bool(dom1 and dom1 == dom2)
                        threshold = (
                            self.config.same_domain_title_threshold
                            if same_domain
                            else self.config.title_similarity_threshold
                        )
                        sim = text_similarity(norm_tit, c_norm_tit, max_chars=fuzzy_cap, min_threshold=threshold)
                        if sim >= threshold:
                            title_match_ok = True
                            # If domains differ, never merge short/generic titles across different sites
                            if not same_domain and not is_cross_domain_title_eligible:
                                title_match_ok = False
                            # Cross-domain fuzzy merges need stronger evidence
                            elif not same_domain and (
                                sim < self.config.cross_domain_title_threshold
                                or _min_word_coverage_ratio(norm_tit, c_norm_tit, max_chars=fuzzy_cap)
                                < self.config.cross_domain_title_min_word_coverage
                            ):
                                if not (norm_snip and len(norm_snip) >= 20 and c_snip and len(c_snip) >= 20):
                                    title_match_ok = False
                                else:
                                    snip_chk_sim = snip_sim_cache.get(c_idx)
                                    if snip_chk_sim is None:
                                        snip_chk_sim = text_similarity(
                                            norm_snip_300,
                                            c_snip[:300],
                                            max_chars=fuzzy_cap,
                                            min_threshold=self.config.snippet_similarity_threshold,
                                        )
                                        snip_sim_cache[c_idx] = snip_chk_sim
                                    if (
                                        snip_chk_sim < self.config.snippet_similarity_threshold
                                        or _min_coverage_ratio(norm_snip_300, c_snip[:300], max_chars=fuzzy_cap)
                                        < self.config.snippet_min_jaccard
                                    ):
                                        title_match_ok = False

                            # Extra validation: check if snippets are also somewhat aligned
                            if title_match_ok:
                                if norm_snip and len(norm_snip) >= 20 and c_snip and len(c_snip) >= 20:
                                    snip_sim = (
                                        0.0
                                        if same_domain
                                        else text_similarity(
                                            norm_snip[:150], c_snip[:150], max_chars=fuzzy_cap, min_threshold=0.40
                                        )
                                    )
                                    if same_domain or snip_sim >= 0.40:
                                        matched_cluster = cluster
                                        match_reason = f"fuzzy_title(sim={sim:.2f})"
                                        break
                                else:
                                    matched_cluster = cluster
                                    match_reason = f"fuzzy_title(sim={sim:.2f})"
                                    break

                    # 5. Near-duplicate snippet / mirror match
                    if (
                        len(norm_snip) >= self.config.min_snippet_length_for_fuzzy
                        and len(c_snip) >= self.config.min_snippet_length_for_fuzzy
                    ):
                        snip_sim = snip_sim_cache.get(c_idx)
                        if snip_sim is None:
                            snip_sim = text_similarity(
                                norm_snip_300,
                                c_snip[:300],
                                max_chars=fuzzy_cap,
                                min_threshold=self.config.snippet_similarity_threshold,
                            )
                            snip_sim_cache[c_idx] = snip_sim
                        if snip_sim >= self.config.snippet_similarity_threshold:
                            coverage = _min_coverage_ratio(norm_snip_300, c_snip[:300], max_chars=fuzzy_cap)
                            if coverage >= self.config.snippet_min_jaccard:
                                matched_cluster = cluster
                                match_reason = f"fuzzy_snippet(sim={snip_sim:.2f})"
                                break

            if matched_cluster:
                if match_reason and not matched_cluster.dedup_reason:
                    matched_cluster.dedup_reason = match_reason
                # Merge into existing cluster
                p_item = matched_cluster.primary_item
                p_url = str(p_item.get("url") or "").strip()
                if url != p_url and url not in matched_cluster.duplicate_urls:
                    matched_cluster.duplicate_urls.append(url)
                for dup in item_dups:
                    if dup != p_url and dup not in matched_cluster.duplicate_urls:
                        matched_cluster.duplicate_urls.append(dup)
                if dedup_url_key and dedup_url_key not in url_index:
                    url_index[dedup_url_key] = matched_cluster
                if self.config.enable_canonical_dedup and canonical_key and canonical_key not in url_index:
                    url_index[canonical_key] = matched_cluster
                for eng in item_engines:
                    if eng not in matched_cluster.engines:
                        matched_cluster.engines.append(eng)
                for q in item_matched_q:
                    if q not in matched_cluster.matched_queries:
                        matched_cluster.matched_queries.append(q)

                # Prefer canonical URL or longer content if the new item is better quality
                if not p_item.get("canonical_url") and norm_canonical:
                    p_item["canonical_url"] = norm_canonical
                p_snip_len = len(str(p_item.get("content") or p_item.get("snippet") or ""))
                if len(raw_snippet) > p_snip_len:
                    p_item["content"] = raw_snippet
                    if "snippet" in p_item:
                        p_item["snippet"] = raw_snippet
                    matched_cluster.norm_snippet = norm_snip
                    mc_idx = cluster_idx_map.get(id(matched_cluster))
                    if mc_idx is not None:
                        _index_cluster_snippet(mc_idx, norm_snip)
            else:
                # Create a new cluster
                new_cluster = DeduplicatedCluster(
                    primary_item=dict(item),
                    duplicate_urls=list(item_dups),
                    engines=list(item_engines),
                    matched_queries=list(item_matched_q),
                    dedup_reason=match_reason,
                    dedup_url_key=dedup_url_key,
                    canonical_key=canonical_key,
                    norm_title=norm_tit,
                    norm_snippet=norm_snip,
                    domain=dom1,
                )
                # Store normalized URL
                new_cluster.primary_item["normalized_url"] = norm_url
                if norm_canonical:
                    new_cluster.primary_item["canonical_url"] = norm_canonical
                _index_cluster(len(clusters), new_cluster)
                clusters.append(new_cluster)
                if dedup_url_key:
                    url_index.setdefault(dedup_url_key, new_cluster)
                if self.config.enable_canonical_dedup and canonical_key:
                    url_index.setdefault(canonical_key, new_cluster)

        # Build output items with consolidated metadata
        deduped_results: list[dict[str, Any]] = []
        for cluster in clusters:
            out_item = cluster.primary_item
            out_item["duplicate_urls"] = cluster.duplicate_urls
            clean_engines = sorted({e.lower() for e in cluster.engines if e})
            if not clean_engines:
                src = str(out_item.get("source") or "").strip().lower()
                clean_engines = [src] if src else []
            out_item["engines"] = clean_engines
            out_item["matched_queries"] = sorted(set(cluster.matched_queries))
            deduped_results.append(out_item)

        return deduped_results


def deduplicate_results(
    items: list[dict[str, Any]],
    query: str = "",
    config: DedupConfig | None = None,
) -> list[dict[str, Any]]:
    """Convenience helper to deduplicate search results."""
    deduplicator = ResultDeduplicator(config=config)
    return deduplicator.deduplicate(items, query=query)


def _engine_name_list(value: Any) -> list[str]:
    """Normalize an ``engines`` field (list/tuple/set/str/None) to lowercase names."""
    if isinstance(value, str):
        norm = value.strip().lower()
        return [norm] if norm else []
    if isinstance(value, (list, tuple, set, frozenset)):
        out: list[str] = []
        for e in value:
            if e is not None:
                norm = str(e).strip().lower()
                if norm:
                    out.append(norm)
        return out
    return []


def deduplicate_scraped_mirrors(
    items: list[dict[str, Any]],
    *,
    max_hamming: int = 4,
    min_chars: int = 250,
) -> list[dict[str, Any]]:
    """Cluster near-identical scraped pages (mirrors/syndicated copies) using 64-bit SimHash.

    Preserves the highest-ranked primary item of each near-duplicate cluster and
    appends collapsed mirror URLs to ``duplicate_urls`` without dropping unique sources.
    """
    if len(items) <= 1:
        return [dict(item) for item in items]

    from content_extractor import compute_simhash, hamming_distance

    kept: list[dict[str, Any]] = []
    kept_hashes: list[tuple[int, dict[str, Any]]] = []

    for item in items:
        item_copy = dict(item)
        body = str(item_copy.get("raw_content") or item_copy.get("content") or "").strip()
        if len(body) < min_chars:
            kept.append(item_copy)
            continue

        fp = compute_simhash(body)
        if fp == 0:
            kept.append(item_copy)
            continue

        matched_primary: dict[str, Any] | None = None
        for existing_fp, primary in kept_hashes:
            if hamming_distance(fp, existing_fp) <= max_hamming:
                matched_primary = primary
                break

        if matched_primary is None:
            if isinstance(item_copy.get("duplicate_urls"), list):
                item_copy["duplicate_urls"] = list(item_copy["duplicate_urls"])
            kept.append(item_copy)
            kept_hashes.append((fp, item_copy))
        else:
            dup_url = str(item_copy.get("url") or "").strip()
            p_url = str(matched_primary.get("url") or "").strip()
            p_key = (get_dedup_key(p_url) or p_url) if p_url else ""
            raw_p_dups = matched_primary.get("duplicate_urls")
            dups = list(raw_p_dups) if isinstance(raw_p_dups, (list, tuple, set)) else []
            seen_dup_keys = {get_dedup_key(str(d).strip()) or str(d).strip() for d in dups if d}
            if dup_url:
                dup_key = get_dedup_key(dup_url) or dup_url
                if dup_key != p_key and dup_key not in seen_dup_keys:
                    dups.append(dup_url)
                    seen_dup_keys.add(dup_key)
            raw_item_dups = item_copy.get("duplicate_urls")
            if isinstance(raw_item_dups, (list, tuple, set)):
                for extra_dup in raw_item_dups:
                    extra_s = str(extra_dup or "").strip()
                    if not extra_s:
                        continue
                    extra_key = get_dedup_key(extra_s) or extra_s
                    if extra_key != p_key and extra_key not in seen_dup_keys:
                        dups.append(extra_s)
                        seen_dup_keys.add(extra_key)
            matched_primary["duplicate_urls"] = dups

            merged_engines = sorted(
                set(_engine_name_list(matched_primary.get("engines")) + _engine_name_list(item_copy.get("engines")))
            )
            if merged_engines:
                matched_primary["engines"] = merged_engines

            merged_queries: list[str] = []
            for mq_src in (matched_primary.get("matched_queries"), item_copy.get("matched_queries")):
                if isinstance(mq_src, (list, tuple, set)):
                    for mq in mq_src:
                        mq_s = str(mq).strip() if mq is not None else ""
                        if mq_s and mq_s not in merged_queries:
                            merged_queries.append(mq_s)
            if merged_queries:
                matched_primary["matched_queries"] = merged_queries

    return kept
