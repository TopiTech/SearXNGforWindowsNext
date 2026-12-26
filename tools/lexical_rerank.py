#!/usr/bin/env python3
"""Multilingual Lexical Reranking (BM25 with Word + CJK N-grams) for SearXNG.

Provides auditable, dependency-free lexical ranking supporting Japanese, English,
CJK, and mixed-language queries without external dictionaries or native binaries.
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from rank_fusion import ScoreComponents

# Standard stopwords for query and document distillation
STOP_WORDS: set[str] = {
    # English
    "a",
    "an",
    "the",
    "and",
    "or",
    "but",
    "if",
    "then",
    "of",
    "to",
    "for",
    "in",
    "on",
    "at",
    "by",
    "with",
    "from",
    "about",
    "how",
    "what",
    "why",
    "when",
    "where",
    "which",
    "who",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "being",
    "do",
    "does",
    "did",
    "have",
    "has",
    "had",
    "it",
    "its",
    "this",
    "that",
    "these",
    "those",
    "can",
    "could",
    "should",
    "would",
    # Japanese particles and auxiliary verbs
    "の",
    "に",
    "は",
    "を",
    "た",
    "が",
    "で",
    "て",
    "と",
    "し",
    "れ",
    "さ",
    "ある",
    "いる",
    "も",
    "する",
    "から",
    "な",
    "こと",
    "として",
    "い",
    "や",
    "れる",
    "など",
    "なっ",
    "ない",
    "この",
    "ため",
    "その",
    "について",
    "教えて",
    "方法",
    "どうやって",
}


_JA_PARTICLES: frozenset[str] = frozenset({"の", "は", "が", "を", "に", "で", "と", "も", "へ", "や"})


def _clamp_finite_float(val: Any, *, default: float, min_val: float, max_val: float | None = None) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = float(val)
    except TypeError, ValueError, OverflowError:
        return default
    if not math.isfinite(parsed):
        return default
    if parsed < min_val:
        return min_val
    if max_val is not None and parsed > max_val:
        return max_val
    return parsed


@dataclass(frozen=True)
class LexicalConfig:
    """Parameters for BM25 lexical reranking."""

    k1: float = 1.5
    b: float = 0.75
    # Weight multipliers for different fields
    title_weight: float = 3.0
    heading_weight: float = 2.0
    url_weight: float = 1.5
    content_weight: float = 1.0
    # Bonuses for exact contiguous phrase matches
    exact_title_bonus: float = 1.5
    exact_content_bonus: float = 0.8
    exact_phrase_bonus: float = 0.9

    def __post_init__(self) -> None:
        object.__setattr__(self, "k1", _clamp_finite_float(self.k1, default=1.5, min_val=0.0))
        object.__setattr__(self, "b", _clamp_finite_float(self.b, default=0.75, min_val=0.0, max_val=1.0))
        object.__setattr__(self, "title_weight", _clamp_finite_float(self.title_weight, default=3.0, min_val=0.0))
        object.__setattr__(self, "heading_weight", _clamp_finite_float(self.heading_weight, default=2.0, min_val=0.0))
        object.__setattr__(self, "url_weight", _clamp_finite_float(self.url_weight, default=1.5, min_val=0.0))
        object.__setattr__(self, "content_weight", _clamp_finite_float(self.content_weight, default=1.0, min_val=0.0))
        object.__setattr__(
            self, "exact_title_bonus", _clamp_finite_float(self.exact_title_bonus, default=1.5, min_val=0.0)
        )
        object.__setattr__(
            self, "exact_content_bonus", _clamp_finite_float(self.exact_content_bonus, default=0.8, min_val=0.0)
        )
        object.__setattr__(
            self, "exact_phrase_bonus", _clamp_finite_float(self.exact_phrase_bonus, default=0.9, min_val=0.0)
        )


class MultilingualTokenizer:
    """Extracts words for Latin/alphanumeric scripts and character 2-grams / 3-grams for CJK text."""

    CJK_RANGE_PAT = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
    CJK_BLOCK_PAT = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]+")
    WORD_PAT = re.compile(r"[\w+#.-]+")
    LATIN_WORD_PAT = WORD_PAT

    @classmethod
    def tokenize(cls, text: str) -> list[str]:
        """Convert text into tokens using words for Latin/alphanumeric/Cyrillic and N-grams for CJK."""
        if not text or not isinstance(text, str):
            return []

        norm = unicodedata.normalize("NFKC", text.lower())
        tokens: list[str] = []

        # 1. Extract non-CJK words (supporting Latin, accented characters, Cyrillic, Greek, etc.)
        non_cjk = cls.CJK_RANGE_PAT.sub(" ", norm)
        for raw_w in cls.WORD_PAT.findall(non_cjk):
            w = raw_w.strip(".-_") or raw_w
            if any(c.isalnum() for c in w) and w not in STOP_WORDS:
                tokens.append(w)

        # 2. Extract CJK fragments and generate 2-grams & 3-grams
        # Group contiguous CJK characters
        cjk_blocks = cls.CJK_BLOCK_PAT.findall(norm)
        for block in cjk_blocks:
            b_len = len(block)
            if b_len == 1:
                if block not in STOP_WORDS:
                    tokens.append(block)
                continue

            # Bi-grams (prefer cleaner sub-tokens by dropping particle-edged ones on longer clauses;
            # keep all bigrams on short words like "たべもの" so content morphemes aren't lost).
            block_bigrams: list[str] = []
            clean_bigrams: list[str] = []
            for i in range(b_len - 1):
                bg = block[i : i + 2]
                if bg in STOP_WORDS:
                    continue
                block_bigrams.append(bg)
                if bg[0] not in _JA_PARTICLES and bg[-1] not in _JA_PARTICLES:
                    clean_bigrams.append(bg)
            if clean_bigrams and len(clean_bigrams) * 2 >= len(block_bigrams):
                tokens.extend(clean_bigrams)
            else:
                tokens.extend(block_bigrams)

            # Tri-grams for blocks of length >= 3
            if b_len >= 3:
                for i in range(b_len - 2):
                    tg = block[i : i + 3]
                    if tg[0] not in _JA_PARTICLES and tg[-1] not in _JA_PARTICLES:
                        tokens.append(tg)

        return tokens


class LexicalReranker:
    """Calculates field-weighted BM25 lexical relevance for search documents and passages."""

    def __init__(self, config: LexicalConfig | None = None) -> None:
        self.config = config or LexicalConfig()
        self.tokenizer = MultilingualTokenizer()

    @classmethod
    def _extract_url_tokens(cls, url: str) -> list[str]:
        if not url:
            return []
        path_only = url.split("?", 1)[0].split("#", 1)[0]
        # Strip scheme so "https" doesn't pollute token frequencies
        path_only = re.sub(r"^https?://", "", path_only, flags=re.IGNORECASE)
        normalized = re.sub(r"[/_.\-]+", " ", path_only)
        return MultilingualTokenizer.tokenize(normalized)

    def _score_tokenized_document(
        self,
        q_tokens: set[str],
        query: str,
        title: str,
        content: str,
        title_tokens: list[str],
        headings_tokens: list[str],
        content_tokens: list[str],
        doc_len: float,
        avgdl: float,
        df_map: dict[str, int],
        num_docs: int,
        url_tokens: list[str] | None = None,
        exact_phrases: list[str] | None = None,
        headings: str = "",
    ) -> float:
        """Calculate weighted BM25 score from pre-tokenized document fields."""
        if not q_tokens and not exact_phrases:
            return 0.0

        tf_title: dict[str, int] = {}
        for t in title_tokens:
            tf_title[t] = tf_title.get(t, 0) + 1

        tf_headings: dict[str, int] = {}
        for t in headings_tokens:
            tf_headings[t] = tf_headings.get(t, 0) + 1

        tf_url: dict[str, int] = {}
        for t in url_tokens or ():
            tf_url[t] = tf_url.get(t, 0) + 1

        tf_content: dict[str, int] = {}
        for t in content_tokens:
            tf_content[t] = tf_content.get(t, 0) + 1

        score = 0.0
        matched_q_terms = 0
        norm_avgdl = max(avgdl, 1.0)

        eff_n = max(num_docs, 1)
        for qt in q_tokens if doc_len > 0 else ():
            q_df = max(0, min(df_map.get(qt, 0), eff_n))
            idf = math.log(1.0 + (eff_n - q_df + 0.5) / (q_df + 0.5))

            w_tf = (
                tf_title.get(qt, 0) * self.config.title_weight
                + tf_headings.get(qt, 0) * self.config.heading_weight
                + tf_url.get(qt, 0) * self.config.url_weight
                + tf_content.get(qt, 0) * self.config.content_weight
            )
            if w_tf <= 0:
                continue
            matched_q_terms += 1

            numerator = w_tf * (self.config.k1 + 1.0)
            denominator = w_tf + self.config.k1 * (1.0 - self.config.b + self.config.b * (doc_len / norm_avgdl))
            score += idf * (numerator / max(denominator, 0.001))

        if matched_q_terms > 0 and len(q_tokens) > 1:
            coverage = matched_q_terms / len(q_tokens)
            score *= 0.75 + 0.25 * coverage

        title_low = unicodedata.normalize("NFKC", title).lower()
        headings_low = unicodedata.normalize("NFKC", headings).lower() if headings else ""
        content_low = unicodedata.normalize("NFKC", content).lower()
        q_clean = unicodedata.normalize("NFKC", query).strip().lower()
        if q_clean and len(q_clean) >= 3:
            if q_clean in title_low:
                score += self.config.exact_title_bonus
            if q_clean in content_low:
                score += self.config.exact_content_bonus

        if exact_phrases:
            combined_low = f"{title_low}\n{headings_low}\n{content_low}"
            for phrase in exact_phrases:
                if not isinstance(phrase, str):
                    continue
                p_norm = unicodedata.normalize("NFKC", phrase).strip().lower()
                if p_norm and p_norm in combined_low:
                    score += self.config.exact_phrase_bonus

        return max(0.0, score) if math.isfinite(score) else 0.0

    @staticmethod
    def _join_headings(headings: Any) -> str:
        """Normalize heading inputs (list, tuple, set, str, or None) to a single string."""
        if isinstance(headings, str):
            return headings
        if isinstance(headings, (list, tuple, set)):
            return " ".join(str(h) for h in headings if h is not None)
        return ""

    def score_document(
        self,
        query: str,
        title: str,
        headings: list[str] | str | None,
        content: str,
        avgdl: float,
        df_map: dict[str, int],
        num_docs: int,
        url: str = "",
        exact_phrases: list[str] | None = None,
    ) -> float:
        """Calculate weighted BM25 score for a single document against a query."""
        safe_query = query if isinstance(query, str) else ""
        q_tokens = set(self.tokenizer.tokenize(safe_query))
        if not q_tokens and not exact_phrases:
            return 0.0

        headings_str = self._join_headings(headings)
        title_tokens = self.tokenizer.tokenize(title)
        headings_tokens = self.tokenizer.tokenize(headings_str)
        url_tokens = self._extract_url_tokens(url)
        content_tokens = self.tokenizer.tokenize(content)

        doc_len = (
            len(title_tokens) * self.config.title_weight
            + len(headings_tokens) * self.config.heading_weight
            + len(url_tokens) * self.config.url_weight
            + len(content_tokens) * self.config.content_weight
        )
        return self._score_tokenized_document(
            q_tokens=q_tokens,
            query=safe_query,
            title=title,
            content=content,
            title_tokens=title_tokens,
            headings_tokens=headings_tokens,
            content_tokens=content_tokens,
            doc_len=doc_len,
            avgdl=avgdl,
            df_map=df_map,
            num_docs=num_docs,
            url_tokens=url_tokens,
            exact_phrases=exact_phrases,
            headings=headings_str,
        )

    def rerank(
        self,
        query: str,
        items: list[dict[str, Any]],
        exact_phrases: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Compute lexical scores for all items and update score_components."""
        if not items:
            return items
        safe_query = query if isinstance(query, str) else ""
        if not safe_query.strip() and not exact_phrases:
            for item in items:
                item["lexical_score"] = 0.0
                comps = item.get("score_components")
                if isinstance(comps, ScoreComponents):
                    comps.lexical_relevance = 0.0
                elif isinstance(comps, dict):
                    comps["lexical_relevance"] = 0.0
            return items

        q_tokens = set(self.tokenizer.tokenize(safe_query))
        num_docs = len(items)

        # Pre-compute document tokens and lengths (field-capped for predictable CPU cost)
        doc_data: list[tuple[list[str], list[str], list[str], list[str], float, str]] = []
        df_map: dict[str, int] = {qt: 0 for qt in q_tokens}

        total_doc_len = 0.0
        for item in items:
            headings_str = self._join_headings(item.get("headings"))[:4000]
            t_toks = self.tokenizer.tokenize(str(item.get("title") or "")[:2000])
            h_toks = self.tokenizer.tokenize(headings_str)
            u_toks = self._extract_url_tokens(str(item.get("url") or "")[:2000])
            c_toks = self.tokenizer.tokenize(str(item.get("content") or item.get("snippet") or "")[:20000])

            w_len = (
                len(t_toks) * self.config.title_weight
                + len(h_toks) * self.config.heading_weight
                + len(u_toks) * self.config.url_weight
                + len(c_toks) * self.config.content_weight
            )
            total_doc_len += w_len

            all_seen_terms = set(t_toks) | set(h_toks) | set(u_toks) | set(c_toks)
            for qt in q_tokens:
                if qt in all_seen_terms:
                    df_map[qt] += 1

            doc_data.append((t_toks, h_toks, u_toks, c_toks, w_len, headings_str))

        avgdl = total_doc_len / max(num_docs, 1)

        raw_scores: list[float] = []
        for idx, item in enumerate(items):
            title = str(item.get("title") or "")[:2000]
            content = str(item.get("content") or item.get("snippet") or "")[:20000]
            t_toks, h_toks, u_toks, c_toks, w_len, headings_str = doc_data[idx]
            s = self._score_tokenized_document(
                q_tokens=q_tokens,
                query=safe_query,
                title=title,
                content=content,
                title_tokens=t_toks,
                headings_tokens=h_toks,
                content_tokens=c_toks,
                doc_len=w_len,
                avgdl=avgdl,
                df_map=df_map,
                num_docs=num_docs,
                url_tokens=u_toks,
                exact_phrases=exact_phrases,
                headings=headings_str,
            )
            raw_scores.append(s if math.isfinite(s) and s >= 0.0 else 0.0)

        max_score = max(raw_scores) if raw_scores else 1.0
        if not math.isfinite(max_score) or max_score <= 0.0:
            max_score = 1.0

        for idx, item in enumerate(items):
            raw_val = raw_scores[idx]
            norm_lex = max(0.0, raw_val / max_score) if math.isfinite(raw_val) else 0.0
            item["lexical_score"] = norm_lex

            comps = item.get("score_components")
            if isinstance(comps, ScoreComponents):
                comps.lexical_relevance = norm_lex
            elif isinstance(comps, dict):
                comps["lexical_relevance"] = norm_lex

        return items


def rerank_lexical(
    query: str,
    items: list[dict[str, Any]],
    config: LexicalConfig | None = None,
) -> list[dict[str, Any]]:
    """Convenience helper to apply multilingual lexical BM25 reranking."""
    reranker = LexicalReranker(config=config)
    return reranker.rerank(query, items)


class BM25Reranker:
    """Standard BM25 corpus ranker for tokenized document lists."""

    def __init__(self, corpus: list[list[str]], k1: float = 1.5, b: float = 0.75) -> None:
        self.corpus = corpus
        self.k1 = _clamp_finite_float(k1, default=1.5, min_val=0.0)
        self.b = _clamp_finite_float(b, default=0.75, min_val=0.0, max_val=1.0)
        self.num_docs = len(corpus)
        self.avgdl = sum(len(doc) for doc in corpus) / max(self.num_docs, 1)
        self.df_map: dict[str, int] = {}
        for doc in corpus:
            for term in set(doc):
                self.df_map[term] = self.df_map.get(term, 0) + 1

    def score(self, query_tokens: list[str]) -> list[float]:
        """Compute BM25 score for all documents against query tokens."""
        if not query_tokens:
            return [0.0] * self.num_docs
        scores: list[float] = []
        for doc in self.corpus:
            doc_len = len(doc)
            tf_map: dict[str, int] = {}
            for t in doc:
                tf_map[t] = tf_map.get(t, 0) + 1
            doc_score = 0.0
            for qt in set(query_tokens):
                tf = tf_map.get(qt, 0)
                if tf <= 0:
                    continue
                df = self.df_map.get(qt, 0)
                idf = math.log(1.0 + (self.num_docs - df + 0.5) / (df + 0.5))
                num = tf * (self.k1 + 1.0)
                den = tf + self.k1 * (1.0 - self.b + self.b * (doc_len / max(self.avgdl, 1.0)))
                doc_score += idf * (num / max(den, 0.001))
            scores.append(max(0.0, doc_score) if math.isfinite(doc_score) else 0.0)
        return scores


def tokenize_for_bm25(text: str) -> list[str]:
    """Tokenize text into words and CJK character N-grams."""
    return MultilingualTokenizer.tokenize(text)


CJKTokenizer = MultilingualTokenizer


def compute_field_lexical_score(
    query: str,
    title: str,
    headings: list[str] | None = None,
    content: str = "",
) -> float:
    """Calculate field-weighted BM25 lexical score for a single document."""
    reranker = LexicalReranker()
    q_toks = MultilingualTokenizer.tokenize(query)
    df_map = {qt: 1 for qt in q_toks}
    return reranker.score_document(
        query=query,
        title=title,
        headings=headings,
        content=content,
        avgdl=100.0,
        df_map=df_map,
        num_docs=1,
    )
