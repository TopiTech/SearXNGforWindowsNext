#!/usr/bin/env python3
"""Multilingual Semantic Reranking, Span Proximity, and MMR Diversity Module.

Combines:
1. Optional local CPU ONNX dense embeddings (``fastembed``, e.g. ``intfloat/multilingual-e5-small``)
   or BYO HTTP Embedding / Rerank API (OpenAI-compatible / Ollama / Jina / Cohere)
2. Zero-dependency multilingual subword + CJK character-ngram TF-IDF cosine similarity
   and span-proximity scoring (always available, zero network/PyTorch dependency)
3. Maximal Marginal Relevance (MMR) diversity selection for both result lists
   and passage chunks (``chunks_per_source``)
"""

from __future__ import annotations

import contextlib
import http.client
import importlib
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from cross_encoder_rerank import CrossEncoderConfig, CrossEncoderReranker
from cross_encoder_rerank import config_from_env as cross_encoder_env_config
from lexical_rerank import MultilingualTokenizer
from rank_fusion import ScoreComponents
from searxng_client import _is_link_local_or_metadata_host, _is_loopback_host, _origin_tuple, _safe_urlopen

logger = logging.getLogger(__name__)

_CJK_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_WORD_OR_SUB_RE = re.compile(r"[\w+#.-]{2,}", re.UNICODE)


def _strip_header_value(raw: str) -> str:
    return (raw or "").replace("\r", "").replace("\n", "").strip()


def _attach_bearer_auth(headers: dict[str, str], url: str, api_key: str, label: str) -> None:
    """Attach Authorization Bearer header only for HTTPS or loopback HTTP targets."""
    clean_key = _strip_header_value(api_key)
    if not clean_key:
        return
    origin = _origin_tuple(url)
    if origin is not None and origin[0] == "http" and not _is_loopback_host(origin[1]):
        logger.warning("Refusing to send %s API key over plaintext HTTP to non-loopback host.", label)
        return
    headers["Authorization"] = f"Bearer {clean_key}"


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "enable", "enabled")


def _subword_features(text: str) -> dict[str, float]:
    """Build weighted lexical + subword character-ngram feature vector for multilingual matching."""
    norm = unicodedata.normalize("NFKC", text or "").lower()
    if not norm.strip():
        return {}

    feats: dict[str, float] = {}
    # Word tokens from MultilingualTokenizer get higher weight
    for tok in MultilingualTokenizer.tokenize(norm):
        feats[f"w:{tok}"] = feats.get(f"w:{tok}", 0.0) + 1.0

    # Unicode subword 4-grams capture morphological roots (e.g., async/asyncio, authenticate/authentication)
    non_cjk = _CJK_CHAR_RE.sub(" ", norm)
    words = [w for w in _WORD_OR_SUB_RE.findall(non_cjk) if any(ch.isalnum() for ch in w)]
    for w in words:
        if len(w) >= 5:
            padded = f"<{w}>"
            for i in range(len(padded) - 3):
                ng = f"s:{padded[i : i + 4]}"
                feats[ng] = feats.get(ng, 0.0) + 0.35

    # Word bigrams capture multi-word concepts ("reverse proxy", "event loop")
    for i in range(len(words) - 1):
        bg = f"b:{words[i]}_{words[i + 1]}"
        feats[bg] = feats.get(bg, 0.0) + 0.85

    return feats


def _cosine_sparse(v1: dict[str, float], v2: dict[str, float]) -> float:
    if not v1 or not v2:
        return 0.0
    if len(v1) > len(v2):
        v1, v2 = v2, v1
    dot = sum(val * v2[k] for k, val in v1.items() if k in v2)
    if dot <= 0.0:
        return 0.0
    n1 = math.sqrt(sum(v * v for v in v1.values()))
    n2 = math.sqrt(sum(v * v for v in v2.values()))
    if n1 <= 0.0 or n2 <= 0.0:
        return 0.0
    return min(1.0, max(0.0, dot / (n1 * n2)))


def compute_span_proximity(query: str, text: str) -> float:
    """Measure how tightly query tokens cluster in ``text`` (0.0 .. 1.0).

    When multiple query terms appear close together in a snippet or passage,
    the span is much more likely to directly answer the query.
    """
    q_tokens = list(dict.fromkeys(MultilingualTokenizer.tokenize(query)))
    if len(q_tokens) < 2 or not text:
        return 0.0

    doc_tokens = MultilingualTokenizer.tokenize(text[:2500])
    if len(doc_tokens) < 2:
        return 0.0

    q_set = set(q_tokens)
    positions: dict[str, list[int]] = {}
    for pos, tok in enumerate(doc_tokens):
        if tok in q_set:
            positions.setdefault(tok, []).append(pos)

    matched_terms = list(positions.keys())
    if len(matched_terms) < 2:
        return 0.0

    # Compute minimum span covering at least one occurrence of matched query terms (greedy two-pointer)
    events: list[tuple[int, str]] = []
    for term, pos_list in positions.items():
        for p in pos_list[:20]:
            events.append((p, term))
    events.sort(key=lambda x: x[0])

    min_span = len(doc_tokens) + 1
    seen_counts: dict[str, int] = {}
    left = 0
    needed = len(matched_terms)
    formed = 0

    for right, (pos_r, term_r) in enumerate(events):
        seen_counts[term_r] = seen_counts.get(term_r, 0) + 1
        if seen_counts[term_r] == 1:
            formed += 1
        while formed == needed and left <= right:
            pos_l, term_l = events[left]
            span = (pos_r - pos_l) + 1
            min_span = min(min_span, span)
            seen_counts[term_l] -= 1
            if seen_counts[term_l] == 0:
                formed -= 1
            left += 1

    coverage = len(matched_terms) / len(q_tokens)
    tightness = len(matched_terms) / max(float(min_span), float(len(matched_terms)))
    return round(min(1.0, coverage * tightness), 4)


@dataclass(frozen=True)
class SemanticConfig:
    """Configuration for optional dense embedding & semantic reranking."""

    enable_fastembed: bool = False
    embed_model: str = "intfloat/multilingual-e5-small"
    embed_base_url: str = ""
    embed_api_key: str = field(default="", repr=False)
    rerank_base_url: str = ""
    rerank_api_key: str = field(default="", repr=False)
    rerank_model: str = ""
    mmr_lambda: float = 0.78
    timeout_sec: float = 4.0


def semantic_config_from_env() -> SemanticConfig:
    """Build SemanticConfig from environment variables (optional neural, zero-dep always on)."""
    return SemanticConfig(
        enable_fastembed=_env_truthy("SEARXNG_ENABLE_EMBEDDINGS", False),
        embed_model=(os.environ.get("SEARXNG_EMBED_MODEL") or "intfloat/multilingual-e5-small").strip(),
        embed_base_url=(os.environ.get("SEARXNG_EMBED_BASE_URL") or "").strip().rstrip("/"),
        embed_api_key=_strip_header_value(os.environ.get("SEARXNG_EMBED_API_KEY") or ""),
        rerank_base_url=(os.environ.get("SEARXNG_RERANK_BASE_URL") or "").strip().rstrip("/"),
        rerank_api_key=_strip_header_value(os.environ.get("SEARXNG_RERANK_API_KEY") or ""),
        rerank_model=(os.environ.get("SEARXNG_RERANK_MODEL") or "").strip(),
    )


class SemanticReranker:
    """Hybrid semantic reranker combining subword TF-IDF cosine, proximity, optional ONNX/HTTP embeddings, and MMR."""

    def __init__(
        self,
        config: SemanticConfig | None = None,
        cross_encoder: CrossEncoderReranker | None = None,
    ) -> None:
        self.config = config or semantic_config_from_env()
        self.cross_encoder = cross_encoder or CrossEncoderReranker(cross_encoder_env_config())
        self._embedder: Any = None
        self._embed_missing: bool = False
        self._embed_next_retry_at: float = 0.0
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()

    def _effective_timeout(self) -> float:
        raw = self.config.timeout_sec
        if isinstance(raw, bool):
            return 4.0
        try:
            val = float(raw)
        except TypeError, ValueError, OverflowError:
            return 4.0
        return max(0.5, min(val, 30.0)) if math.isfinite(val) and val > 0.0 else 4.0

    @staticmethod
    def _append_api_path(base_url: str, path_suffix: str, existing_suffixes: tuple[str, ...]) -> str | None:
        if not isinstance(base_url, str) or not base_url:
            return None
        if "\\" in base_url or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in base_url):
            return None
        try:
            parts = urllib.parse.urlsplit(base_url)
        except ValueError:
            return None
        if (
            parts.scheme.lower() not in ("http", "https")
            or not parts.netloc
            or parts.username
            or parts.password
            or "@" in parts.netloc
            or parts.fragment
        ):
            return None
        try:
            port = parts.port
        except ValueError:
            return None
        if port is not None and not (1 <= port <= 65535):
            return None
        host = (parts.hostname or "").strip().strip("[]").lower()
        if not host or _is_link_local_or_metadata_host(host):
            return None
        path = parts.path.rstrip("/")
        if not path.endswith(existing_suffixes):
            path = f"{path}{path_suffix}"
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))

    def _ensure_fastembed(self) -> Any:
        if not self.config.enable_fastembed or self._embed_missing:
            return None
        if self._embedder is not None:
            return self._embedder
        if time.monotonic() < self._embed_next_retry_at:
            return None
        with self._lock:
            if self._embed_missing:
                return None
            if self._embedder is not None:
                return self._embedder
            if time.monotonic() < self._embed_next_retry_at:
                return None
            try:
                fe = importlib.import_module("fastembed")
                self._embedder = fe.TextEmbedding(model_name=self.config.embed_model)
                return self._embedder
            except ImportError as exc:
                logger.debug("fastembed not installed (%s); using built-in semantic scorer.", exc)
                self._embed_missing = True
                return None
            except Exception as exc:  # noqa: BLE001
                logger.debug("fastembed TextEmbedding unavailable (%s); backing off.", exc)
                self._embed_next_retry_at = time.monotonic() + 60.0
                self._embedder = None
                return None

    @staticmethod
    def _coerce_embedding_rows(rows: list[object], expected: int) -> list[list[float]] | None:
        """Convert untrusted embedding rows to float vectors, or None when malformed.

        Accepts both bare vectors (``embeddings`` style) and ``{embedding: [...]}``
        rows (``data`` style). Every element is type-checked because a provider
        error body can contain nulls or strings in place of vectors.
        """
        if len(rows) != expected:
            return None
        out: list[list[float]] = []
        expected_dim: int | None = None
        for row in rows:
            vec = row.get("embedding") if isinstance(row, dict) else row
            if hasattr(vec, "tolist") and not isinstance(vec, (str, bytes)):
                vec = vec.tolist()
            if not isinstance(vec, list) or not vec:
                return None
            if expected_dim is None:
                expected_dim = len(vec)
            elif len(vec) != expected_dim:
                return None
            parsed_vec: list[float] = []
            for x in vec:
                if isinstance(x, bool):
                    return None
                try:
                    val = float(x)
                except TypeError, ValueError, OverflowError:
                    return None
                if not math.isfinite(val):
                    return None
                parsed_vec.append(val)
            out.append(parsed_vec)
        return out

    def _http_embeddings(self, texts: list[str]) -> list[list[float]] | None:
        """Query optional BYO OpenAI-compatible or Ollama embeddings endpoint."""
        base = self.config.embed_base_url
        if not base or not texts:
            return None
        url = self._append_api_path(base, "/embeddings", ("/embeddings", "/embed"))
        if not url:
            return None
        body = json.dumps({"input": [t[:4000] for t in texts], "model": self.config.embed_model}).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        _attach_bearer_auth(headers, url, self.config.embed_api_key, "embeddings")

        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with _safe_urlopen(req, timeout=self._effective_timeout(), allow_redirects=False) as resp:
                data = json.loads(resp.read(2_000_000).decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            with contextlib.closing(exc):
                logger.debug("HTTP embeddings request failed (HTTP %s).", exc.code)
            return None
        except (OSError, http.client.HTTPException, json.JSONDecodeError, ValueError) as exc:
            logger.debug("HTTP embeddings request failed (%s).", type(exc).__name__)
            return None

        # The response body is untrusted: a provider error object can carry
        # null/string rows, and indexing or sorting those without a type check
        # raised AttributeError outside the request try/except.
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            rows = data["data"]
            if len(rows) == len(texts):
                if any(isinstance(r, dict) and "index" in r for r in rows):
                    slotted: list[Any] = [None] * len(texts)
                    seen_idx: set[int] = set()
                    valid = True
                    for r in rows:
                        if not isinstance(r, dict):
                            valid = False
                            break
                        ri = r.get("index")
                        if (
                            not isinstance(ri, int)
                            or isinstance(ri, bool)
                            or not (0 <= ri < len(texts))
                            or ri in seen_idx
                        ):
                            valid = False
                            break
                        seen_idx.add(ri)
                        slotted[ri] = r
                    if valid:
                        parsed = self._coerce_embedding_rows(slotted, len(texts))
                        if parsed is not None:
                            return parsed
                else:
                    parsed = self._coerce_embedding_rows(rows, len(texts))
                    if parsed is not None:
                        return parsed
        if isinstance(data, dict) and isinstance(data.get("embeddings"), list):
            parsed = self._coerce_embedding_rows(data["embeddings"], len(texts))
            if parsed is not None:
                return parsed
        return None

    def _http_rerank(self, query: str, texts: list[str]) -> list[float | None] | None:
        """Query optional BYO Jina/Cohere-compatible /rerank endpoint."""
        base = self.config.rerank_base_url
        if not base or not texts:
            return None
        url = self._append_api_path(base, "/rerank", ("/rerank",))
        if not url:
            return None
        payload: dict[str, Any] = {
            "query": query[:2000],
            "documents": [t[:4000] for t in texts],
            "top_n": len(texts),
        }
        if self.config.rerank_model:
            payload["model"] = self.config.rerank_model
        headers = {"Content-Type": "application/json"}
        _attach_bearer_auth(headers, url, self.config.rerank_api_key, "rerank")

        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
        try:
            with _safe_urlopen(req, timeout=self._effective_timeout(), allow_redirects=False) as resp:
                data = json.loads(resp.read(2_000_000).decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            with contextlib.closing(exc):
                logger.debug("HTTP rerank request failed (HTTP %s).", exc.code)
            return None
        except (OSError, http.client.HTTPException, json.JSONDecodeError, ValueError) as exc:
            logger.debug("HTTP rerank request failed (%s).", type(exc).__name__)
            return None

        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return None
        scores: list[float | None] = [None] * len(texts)
        matched_any = False
        for row in results:
            if not isinstance(row, dict):
                continue
            idx = row.get("index")
            sc = row.get("relevance_score", row.get("score"))
            idx_ok = isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(texts)
            sc_ok = isinstance(sc, (int, float)) and not isinstance(sc, bool) and math.isfinite(float(sc))
            if idx_ok and sc_ok and isinstance(idx, int) and isinstance(sc, (int, float)):
                scores[idx] = float(sc)
                matched_any = True
        return scores if matched_any else None

    @staticmethod
    def _dense_cosine(a: list[float], b: list[float]) -> float:
        if not a or not b or len(a) != len(b):
            return 0.0
        dot = sum(x * y for x, y in zip(a, b, strict=True))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(y * y for y in b))
        if not (math.isfinite(dot) and math.isfinite(na) and math.isfinite(nb)) or na <= 0.0 or nb <= 0.0:
            return 0.0
        ratio = dot / (na * nb)
        return max(0.0, min(1.0, ratio)) if math.isfinite(ratio) else 0.0

    def score_texts(self, query: str, texts: list[str], *, skip_cross_encoder: bool = False) -> list[float]:
        """Compute normalized [0.0, 1.0] hybrid semantic relevance scores for ``texts``."""
        if not texts or not isinstance(query, str) or not query.strip():
            return [0.0] * len(texts)

        safe_query = query[:2000]
        capped_texts = [t[:8000] for t in texts]

        # 1. Always-available built-in IDF-weighted subword cosine + span proximity
        q_raw = _subword_features(safe_query)
        t_raws = [_subword_features(t) for t in capped_texts]
        num_texts = len(t_raws)
        idf_map: dict[str, float] = {}
        if num_texts >= 2:
            df_counts: dict[str, int] = {}
            for tv in t_raws:
                for feat in tv:
                    if feat in q_raw or feat in df_counts or len(df_counts) < 4096:
                        df_counts[feat] = df_counts.get(feat, 0) + 1
            for feat, df in df_counts.items():
                idf_map[feat] = math.log(1.0 + (num_texts + 1.0) / (df + 1.0))
        default_idf = math.log(1.0 + (num_texts + 1.0) / 2.0) if num_texts >= 2 else 1.0
        q_vec = {k: v * idf_map.get(k, default_idf) for k, v in q_raw.items()}
        builtin_scores: list[float] = []
        for t, t_raw in zip(capped_texts, t_raws, strict=True):
            t_vec = {k: v * idf_map.get(k, default_idf) for k, v in t_raw.items()}
            cos = _cosine_sparse(q_vec, t_vec)
            prox = compute_span_proximity(safe_query, t)
            builtin_scores.append(min(1.0, 0.65 * cos + 0.35 * prox))

        # 2. Optional neural dense embedding similarity (fastembed or HTTP)
        neural_scores: list[float] | None = None
        embedder = self._ensure_fastembed()
        if embedder is not None:
            try:
                is_e5 = "e5" in self.config.embed_model.lower()
                q_str = f"query: {safe_query}" if is_e5 else safe_query
                d_strs = [f"passage: {t[:1200]}" if is_e5 else t[:1200] for t in capped_texts]
                with self._infer_lock:
                    raw_vecs = list(embedder.embed([q_str] + d_strs))
                parsed_vecs = self._coerce_embedding_rows(raw_vecs, len(capped_texts) + 1)
                if parsed_vecs is not None:
                    q_emb = parsed_vecs[0]
                    neural_scores = [self._dense_cosine(q_emb, dv) for dv in parsed_vecs[1:]]
            except (RuntimeError, ValueError, TypeError, OSError, AttributeError, LookupError) as exc:
                logger.debug("fastembed inference failed: %s", exc)

        if neural_scores is None and self.config.embed_base_url:
            vecs = self._http_embeddings([safe_query] + [t[:1200] for t in capped_texts])
            if vecs and len(vecs) == len(capped_texts) + 1:
                q_emb = vecs[0]
                neural_scores = [self._dense_cosine(q_emb, dv) for dv in vecs[1:]]

        # 3. Optional neural Cross-Encoder / HTTP Reranker
        rerank_scores: list[float | None] | None = None
        from_http_rerank = False
        if self.config.rerank_base_url:
            rerank_scores = self._http_rerank(safe_query, [t[:1500] for t in capped_texts])
            from_http_rerank = rerank_scores is not None
        if rerank_scores is None and not skip_cross_encoder and self.cross_encoder.is_available():
            ce_out = self.cross_encoder.score_texts(safe_query, [t[:1500] for t in capped_texts])
            if ce_out is not None:
                rerank_scores = list(ce_out)

        if rerank_scores is not None:
            present = [s for s in rerank_scores if s is not None]
            # Already-calibrated probabilities apply only to HTTP rerankers; local CrossEncoders emit logits.
            already_prob = from_http_rerank and bool(present) and all(0.0 <= s <= 1.0 for s in present)
            out_scores: list[float] = []
            for idx, r_val in enumerate(rerank_scores):
                b = builtin_scores[idx]
                n = neural_scores[idx] if neural_scores is not None else None
                if r_val is None:
                    out_scores.append(round(0.65 * n + 0.35 * b, 4) if n is not None else round(b, 4))
                    continue
                norm_r = r_val if already_prob else 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, r_val))))
                if n is not None:
                    out_scores.append(round(0.55 * norm_r + 0.25 * n + 0.20 * b, 4))
                else:
                    out_scores.append(round(0.65 * norm_r + 0.35 * b, 4))
            return out_scores

        if neural_scores is not None:
            return [round(0.65 * n + 0.35 * b, 4) for n, b in zip(neural_scores, builtin_scores, strict=True)]

        return [round(b, 4) for b in builtin_scores]

    def score_candidates(
        self, query: str, items: list[dict[str, Any]], *, skip_cross_encoder: bool = False
    ) -> list[dict[str, Any]]:
        """Score pre-scrape candidate items (title + snippet) and update ScoreComponents."""
        if not items or not isinstance(query, str) or not query.strip():
            return items
        texts = [f"{it.get('title') or ''} {it.get('content') or it.get('snippet') or ''}" for it in items]
        scores = self.score_texts(query, texts, skip_cross_encoder=skip_cross_encoder)
        for item, sc in zip(items, scores, strict=True):
            item["semantic_score"] = sc
            comps = item.get("score_components")
            if isinstance(comps, ScoreComponents):
                comps.semantic_relevance = sc
            elif isinstance(comps, dict):
                comps["semantic_relevance"] = sc
        return items


def apply_mmr_diversity(
    items: list[Any],
    *,
    score_getter: Any,
    text_getter: Any,
    limit: int,
    lambda_param: float = 0.78,
) -> list[Any]:
    """Select up to ``limit`` items using Maximal Marginal Relevance (MMR).

    Balances individual item relevance against redundancy with already selected items.
    """
    if not items or limit <= 0:
        return []
    if len(items) <= 1:
        return list(items[:limit])

    def _safe_float(raw: Any, default: float = 0.0) -> float:
        if isinstance(raw, bool) or raw is None:
            return default
        try:
            f = float(raw)
        except TypeError, ValueError, OverflowError:
            return default
        return f if math.isfinite(f) else default

    lam = max(0.0, min(1.0, _safe_float(lambda_param, 0.78)))
    raw_scores = [_safe_float(score_getter(it), 0.0) for it in items]
    max_s = max(raw_scores) if raw_scores else 1.0
    min_s = min(raw_scores) if raw_scores else 0.0
    if max_s > 0.0 and min_s >= 0.0:
        norm_scores = [s / max_s for s in raw_scores]
    elif max_s > min_s:
        span = max_s - min_s
        if math.isfinite(span) and span > 0.0:
            norm_scores = [(s - min_s) / span for s in raw_scores]
        else:
            half_min = min_s / 2.0
            half_span = (max_s / 2.0) - half_min
            if math.isfinite(half_span) and half_span > 0.0:
                norm_scores = [
                    val if math.isfinite(val) else 0.0
                    for val in (((s / 2.0) - half_min) / half_span for s in raw_scores)
                ]
            else:
                norm_scores = [0.0 for _ in raw_scores]
    else:
        norm_scores = [0.0 for _ in raw_scores]
    vecs = [_subword_features(str(text_getter(it) or "")[:800]) for it in items]

    selected_indices: list[int] = []
    remaining = list(range(len(items)))
    max_sim = [0.0] * len(items)

    while remaining and len(selected_indices) < limit:
        best_idx = remaining[0]
        best_mmr = -1e9
        for idx in remaining:
            rel = norm_scores[idx]
            div_penalty = max_sim[idx] if selected_indices else 0.0
            mmr = lam * rel - (1.0 - lam) * div_penalty
            if mmr > best_mmr:
                best_mmr = mmr
                best_idx = idx
        selected_indices.append(best_idx)
        remaining.remove(best_idx)
        if len(selected_indices) < limit:
            best_vec = vecs[best_idx]
            for idx in remaining:
                sim = _cosine_sparse(vecs[idx], best_vec)
                max_sim[idx] = max(max_sim[idx], sim)

    return [items[i] for i in selected_indices]


_SHARED_RERANKER_LOCK = threading.Lock()
_SHARED_RERANKER_CACHE: OrderedDict[tuple[SemanticConfig, CrossEncoderConfig], SemanticReranker] = OrderedDict()


def get_shared_semantic_reranker() -> SemanticReranker:
    """Return a shared SemanticReranker instance cached per active environment config."""
    sem_cfg = semantic_config_from_env()
    ce_cfg = cross_encoder_env_config()
    key = (sem_cfg, ce_cfg)
    with _SHARED_RERANKER_LOCK:
        inst = _SHARED_RERANKER_CACHE.get(key)
        if inst is not None:
            _SHARED_RERANKER_CACHE.move_to_end(key)
            return inst
        while len(_SHARED_RERANKER_CACHE) >= 8:
            _SHARED_RERANKER_CACHE.popitem(last=False)
        inst = SemanticReranker(config=sem_cfg, cross_encoder=CrossEncoderReranker(ce_cfg))
        _SHARED_RERANKER_CACHE[key] = inst
        return inst
