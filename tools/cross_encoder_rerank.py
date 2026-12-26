#!/usr/bin/env python3
"""Optional Cross-Encoder Reranker for SearXNG Retrieval Pipeline.

Supports lightweight CPU ONNX reranking (via ``fastembed``) as well as
``sentence-transformers`` CrossEncoder models (including multilingual models
like ``BAAI/bge-reranker-v2-m3``), with graceful fallback to a no-op when
optional neural dependencies or models are unavailable.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MULTILINGUAL_RERANK_MODEL = "BAAI/bge-reranker-v2-m3"


@dataclass(frozen=True)
class CrossEncoderConfig:
    """Configuration for optional neural Cross-Encoder reranking."""

    enabled: bool = False
    model_name: str = DEFAULT_MULTILINGUAL_RERANK_MODEL
    top_candidates: int = 12
    max_length: int = 512
    backend: str = "auto"  # "auto" | "fastembed" | "sentence_transformers"


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "enable", "enabled")


def config_from_env() -> CrossEncoderConfig:
    """Build CrossEncoderConfig from environment variables (disabled by default)."""
    enabled = _env_truthy("SEARXNG_ENABLE_CROSS_ENCODER", False) or _env_truthy("SEARXNG_ENABLE_NEURAL_RERANK", False)
    model = (os.environ.get("SEARXNG_CROSS_ENCODER_MODEL") or "").strip() or DEFAULT_MULTILINGUAL_RERANK_MODEL
    backend = (os.environ.get("SEARXNG_RERANK_BACKEND") or "auto").strip().lower()
    if backend not in ("auto", "fastembed", "sentence_transformers"):
        backend = "auto"
    return CrossEncoderConfig(enabled=enabled, model_name=model, backend=backend)


def _is_bool_like(val: Any) -> bool:
    if isinstance(val, bool):
        return True
    t = type(val)
    return t.__name__ == "bool_" and t.__module__.startswith("numpy")


class CrossEncoderReranker:
    """Optional Cross-Encoder reranker supporting ONNX (fastembed) and sentence-transformers.

    Fails gracefully to a no-op if optional packages or weights are unavailable,
    ensuring zero crashes or mandatory heavy PyTorch dependencies.
    """

    def __init__(self, config: CrossEncoderConfig | None = None) -> None:
        self.config = config or CrossEncoderConfig()
        self._model: Any = None
        self._active_backend: str = ""
        self._missing_permanently: bool = False
        self._next_retry_at: float = 0.0
        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()

    def is_available(self) -> bool:
        """Check if a configured neural reranker backend is importable without importing heavy libraries."""
        if not self.config.enabled or self._missing_permanently:
            return False
        if time.monotonic() < self._next_retry_at:
            return False
        if self._model is not None and self._active_backend:
            return True
        backend = self.config.backend
        if backend in ("auto", "fastembed"):
            try:
                if importlib.util.find_spec("fastembed") is not None:
                    return True
            except ImportError, ValueError:
                pass
            if backend == "fastembed":
                return False
        if backend in ("auto", "sentence_transformers"):
            try:
                return importlib.util.find_spec("sentence_transformers") is not None
            except ImportError, ValueError:
                return False
        return False

    def _ensure_model(self) -> tuple[Any, str] | None:
        """Lazily load fastembed ONNX or sentence-transformers CrossEncoder."""
        if not self.config.enabled or self._missing_permanently:
            return None
        model = self._model
        active_backend = self._active_backend
        if model is not None and active_backend:
            return model, active_backend
        if time.monotonic() < self._next_retry_at:
            return None

        with self._lock:
            if self._missing_permanently:
                return None
            if self._model is not None and self._active_backend:
                return self._model, self._active_backend
            if time.monotonic() < self._next_retry_at:
                return None
            backend = self.config.backend
            saw_any_pkg = False
            saw_init_error = False
            try:
                if backend in ("auto", "fastembed"):
                    try:
                        fe_mod = importlib.import_module("fastembed.rerank.cross_encoder")
                        saw_any_pkg = True
                        loaded = fe_mod.TextCrossEncoder(model_name=self.config.model_name)
                        self._active_backend = "fastembed"
                        self._model = loaded
                        return loaded, "fastembed"
                    except ImportError:
                        if backend == "fastembed":
                            self._missing_permanently = True
                            return None
                    except Exception as exc:
                        if backend == "fastembed":
                            raise
                        saw_init_error = True
                        logger.debug("fastembed TextCrossEncoder unavailable (%s); trying sentence_transformers.", exc)

                if backend in ("auto", "sentence_transformers"):
                    try:
                        mod = importlib.import_module("sentence_transformers")
                        saw_any_pkg = True
                    except ImportError:
                        if not saw_any_pkg:
                            self._missing_permanently = True
                        elif saw_init_error:
                            self._next_retry_at = time.monotonic() + 60.0
                        return None
                    cross_encoder_cls = mod.CrossEncoder
                    loaded = cross_encoder_cls(
                        self.config.model_name,
                        max_length=self.config.max_length,
                    )
                    self._active_backend = "sentence_transformers"
                    self._model = loaded
                    return loaded, "sentence_transformers"

                return None
            except Exception as exc:  # noqa: BLE001 - graceful fallback if weights or runtime fail
                logger.debug("CrossEncoder could not be initialized (%s); backing off.", exc)
                self._next_retry_at = time.monotonic() + 60.0
                self._model = None
                self._active_backend = ""
                return None

    def score_texts(self, query: str, texts: list[str]) -> list[float] | None:
        """Score arbitrary passage/document strings against ``query``; returns None if unavailable."""
        if not self.config.enabled or not texts or not isinstance(query, str) or not query.strip():
            return None
        if time.monotonic() < self._next_retry_at:
            return None
        loaded = self._ensure_model()
        if loaded is None:
            return None
        model, active_backend = loaded
        query_capped = query[:2000]
        texts_capped = [t[:4000] for t in texts]

        try:
            with self._infer_lock:
                if active_backend == "fastembed":
                    raw_scores = list(model.rerank(query_capped, texts_capped))
                else:
                    pairs = [[query_capped, t] for t in texts_capped]
                    raw_scores = list(model.predict(pairs))

            if len(raw_scores) != len(texts):
                return None
            parsed: list[float] = []
            for sc in raw_scores:
                if _is_bool_like(sc):
                    return None
                val = float(sc)
                if not math.isfinite(val):
                    return None
                parsed.append(val)
            self._next_retry_at = 0.0
            return parsed
        except Exception as exc:  # noqa: BLE001
            self._next_retry_at = time.monotonic() + 30.0
            logger.debug("CrossEncoder inference failed (%s); backing off.", type(exc).__name__)
            return None

    def rerank(
        self,
        query: str,
        items: list[dict[str, Any]],
        top_k: int | None = None,
    ) -> list[dict[str, Any]]:
        """Optionally rerank top candidate items with Cross-Encoder.

        If Cross-Encoder is disabled or unavailable, returns items unmodified.
        """
        if not self.config.enabled or not items or not isinstance(query, str) or not query.strip():
            return items

        if top_k is None or isinstance(top_k, bool):
            k = self.config.top_candidates
        elif isinstance(top_k, int) and not isinstance(top_k, bool):
            k = top_k
        else:
            try:
                k = int(top_k)
            except ValueError, TypeError, OverflowError:
                k = self.config.top_candidates

        if k <= 0:
            return items

        candidates = [dict(it) for it in items[:k]]
        texts: list[str] = []
        for it in candidates:
            title = str(it.get("title") or "")
            body = str(it.get("raw_content") or it.get("content") or it.get("snippet") or "")[:1500]
            texts.append(f"{title}. {body}")

        parsed_scores = self.score_texts(query, texts)
        if parsed_scores is None:
            return items

        for idx, val in enumerate(parsed_scores):
            candidates[idx]["cross_encoder_score"] = val
        candidates.sort(key=lambda x: float(x.get("cross_encoder_score") or 0.0), reverse=True)
        return candidates + items[k:]
