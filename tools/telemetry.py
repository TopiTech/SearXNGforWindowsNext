#!/usr/bin/env python3
"""Lightweight Thread-Safe Telemetry & Prometheus Metrics for SearXNG GenAI Retrieval.

Tracks request counts, errors, latency distributions, scrape outcomes,
cache hit rates, and per-endpoint stats without external dependencies.
"""

from __future__ import annotations

import math
import threading
from collections import deque
from typing import Any


class TelemetryRegistry:
    """In-memory thread-safe telemetry registry with Prometheus exposition."""

    _LATENCY_BUCKETS_MS = (100.0, 250.0, 500.0, 1000.0, 2000.0, 5000.0, 10000.0, 20000.0)

    @staticmethod
    def _coerce_bounded_int(val: Any, default: int, minimum: int) -> int:
        if isinstance(val, bool) or val is None:
            return max(minimum, default)
        try:
            parsed = float(val)
            if math.isfinite(parsed):
                return max(minimum, int(parsed))
        except TypeError, ValueError, OverflowError:
            pass
        return max(minimum, default)

    def __init__(self, max_samples: int = 1000, *, max_endpoints: int = 256, max_series: int = 1024) -> None:
        self._lock = threading.Lock()
        self._max_samples = self._coerce_bounded_int(max_samples, 1000, 50)
        self._max_endpoints = self._coerce_bounded_int(max_endpoints, 256, 16)
        self._max_series = self._coerce_bounded_int(max_series, 1024, 32)
        self._requests_total: dict[tuple[str, str], int] = {}
        self._errors_total: dict[tuple[str, str], int] = {}
        self._latencies: dict[str, deque[float]] = {}
        # Per-endpoint histogram bucket counters in Prometheus semantics: bucket
        # ``i`` counts every observation <= ``_LATENCY_BUCKETS_MS[i]`` so the
        # values are cumulative and non-decreasing. The last slot is the +Inf
        # bucket and therefore equals the total observation count.
        self._latency_buckets: dict[str, list[int]] = {}
        self._latency_sum: dict[str, float] = {}
        self._latency_count: dict[str, int] = {}
        self._scrape_outcomes: dict[str, int] = {"success": 0, "error": 0, "cache_hit": 0, "blocked": 0}
        self._cache_events: dict[str, int] = {"search_hit": 0, "search_miss": 0, "page_hit": 0, "page_miss": 0}

    def record_request(self, endpoint: str, mode: str, elapsed_ms: float, *, error: bool = False) -> None:
        ep = (endpoint.strip() if isinstance(endpoint, str) else "") or "unknown"
        md = (mode.strip().lower() if isinstance(mode, str) else "") or "default"
        if isinstance(elapsed_ms, bool):
            raw_lat = 0.0
        else:
            try:
                raw_lat = float(elapsed_ms)
            except TypeError, ValueError, OverflowError:
                raw_lat = 0.0
        lat = max(0.0, raw_lat) if math.isfinite(raw_lat) else 0.0
        with self._lock:
            # Reserve one slot for "__other__" so cardinalities never exceed configured caps.
            if ep not in self._latencies and len(self._latencies) >= max(1, self._max_endpoints - 1):
                ep = "__other__"
            key = (ep, md)
            if key not in self._requests_total and len(self._requests_total) >= max(1, self._max_series - 1):
                key = (ep, "__other__")
                if key not in self._requests_total and len(self._requests_total) >= max(1, self._max_series - 1):
                    key = ("__other__", "__other__")
            # Keep request series endpoint and latency endpoint identical.
            ep = key[0]
            self._requests_total[key] = self._requests_total.get(key, 0) + 1
            if error:
                self._errors_total[key] = self._errors_total.get(key, 0) + 1
            buf = self._latencies.get(ep)
            if buf is None:
                buf = deque(maxlen=self._max_samples)
                self._latencies[ep] = buf
            buf.append(lat)
            buckets = self._latency_buckets.get(ep)
            if buckets is None:
                buckets = [0] * (len(self._LATENCY_BUCKETS_MS) + 1)
                self._latency_buckets[ep] = buckets
            # Prometheus ``le`` buckets are cumulative: an observation counts
            # in every bucket whose upper bound is >= its value (plus +Inf).
            # Counting it only in the first matching bucket exported a
            # histogram whose buckets were pairwise-disjoint, which breaks
            # ``histogram_quantile`` and any rate() over ``_bucket`` values.
            for idx, bound in enumerate(self._LATENCY_BUCKETS_MS):
                if lat <= bound:
                    buckets[idx] += 1
            buckets[-1] += 1
            self._latency_sum[ep] = self._latency_sum.get(ep, 0.0) + lat
            self._latency_count[ep] = self._latency_count.get(ep, 0) + 1

    def record_scrape(self, outcome: str) -> None:
        with self._lock:
            if outcome in self._scrape_outcomes:
                self._scrape_outcomes[outcome] += 1
            else:
                self._scrape_outcomes["error"] += 1

    def record_cache(self, event: str) -> None:
        with self._lock:
            if event in self._cache_events:
                self._cache_events[event] += 1

    @staticmethod
    def _percentile(values: list[float], pct: float) -> float:
        if not values:
            return 0.0
        s = sorted(values)
        rank = math.ceil((pct / 100.0) * len(s))
        idx = min(len(s) - 1, max(0, rank - 1))
        return round(s[idx], 2)

    def snapshot(self) -> dict[str, Any]:
        """Return JSON-serializable telemetry summary."""
        with self._lock:
            endpoints: dict[str, Any] = {}
            for ep, samples in self._latencies.items():
                vals = list(samples)
                cnt = self._latency_count.get(ep, len(vals))
                total_lat = self._latency_sum.get(ep, sum(vals))
                endpoints[ep] = {
                    "count": cnt,
                    "mean_ms": round(total_lat / max(cnt, 1), 2),
                    "p50_ms": self._percentile(vals, 50.0),
                    "p95_ms": self._percentile(vals, 95.0),
                }
            req_summary = {f"{ep}:{md}": cnt for (ep, md), cnt in sorted(self._requests_total.items())}
            err_summary = {f"{ep}:{md}": cnt for (ep, md), cnt in sorted(self._errors_total.items())}
            return {
                "requests_total": req_summary,
                "errors_total": err_summary,
                "latency_by_endpoint": endpoints,
                "scrape_outcomes": dict(self._scrape_outcomes),
                "cache_events": dict(self._cache_events),
            }

    @staticmethod
    def _escape_prom_label(value: str) -> str:
        """Escape Prometheus 0.0.4 label values (backslash, double-quote, CR/LF)."""
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "\\r").replace("\n", "\\n")

    def to_prometheus(self) -> str:
        """Render metrics in Prometheus text exposition format (0.0.4)."""
        lines: list[str] = [
            "# HELP searxng_genai_requests_total Total GenAI retrieval/API requests",
            "# TYPE searxng_genai_requests_total counter",
        ]
        with self._lock:
            for (ep, md), cnt in sorted(self._requests_total.items()):
                ep_esc = self._escape_prom_label(ep)
                md_esc = self._escape_prom_label(md)
                lines.append(f'searxng_genai_requests_total{{endpoint="{ep_esc}",mode="{md_esc}"}} {cnt}')

            lines.extend(
                [
                    "# HELP searxng_genai_errors_total Total failed GenAI retrieval/API requests",
                    "# TYPE searxng_genai_errors_total counter",
                ]
            )
            for (ep, md), cnt in sorted(self._errors_total.items()):
                ep_esc = self._escape_prom_label(ep)
                md_esc = self._escape_prom_label(md)
                lines.append(f'searxng_genai_errors_total{{endpoint="{ep_esc}",mode="{md_esc}"}} {cnt}')

            lines.extend(
                [
                    "# HELP searxng_genai_request_duration_ms Request latency histogram in milliseconds",
                    "# TYPE searxng_genai_request_duration_ms histogram",
                ]
            )
            for ep in sorted(self._latency_count.keys()):
                ep_esc = self._escape_prom_label(ep)
                total_count = self._latency_count.get(ep, 0)
                buckets = self._latency_buckets.get(ep)
                for idx, b in enumerate(self._LATENCY_BUCKETS_MS):
                    c = buckets[idx] if buckets is not None else 0
                    lines.append(f'searxng_genai_request_duration_ms_bucket{{endpoint="{ep_esc}",le="{int(b)}"}} {c}')
                inf_count = buckets[-1] if buckets is not None else total_count
                lines.append(f'searxng_genai_request_duration_ms_bucket{{endpoint="{ep_esc}",le="+Inf"}} {inf_count}')
                raw_sum = self._latency_sum.get(ep, 0.0)
                sum_str = f"{raw_sum:.2f}" if math.isfinite(raw_sum) else "+Inf"
                lines.append(f'searxng_genai_request_duration_ms_sum{{endpoint="{ep_esc}"}} {sum_str}')
                lines.append(f'searxng_genai_request_duration_ms_count{{endpoint="{ep_esc}"}} {total_count}')

            lines.extend(
                [
                    "# HELP searxng_genai_scrape_total Scrape outcomes by status",
                    "# TYPE searxng_genai_scrape_total counter",
                ]
            )
            for k, v in sorted(self._scrape_outcomes.items()):
                k_esc = self._escape_prom_label(k)
                lines.append(f'searxng_genai_scrape_total{{outcome="{k_esc}"}} {v}')

            lines.extend(
                [
                    "# HELP searxng_genai_cache_events_total Two-layer retrieval cache events",
                    "# TYPE searxng_genai_cache_events_total counter",
                ]
            )
            for k, v in sorted(self._cache_events.items()):
                k_esc = self._escape_prom_label(k)
                lines.append(f'searxng_genai_cache_events_total{{event="{k_esc}"}} {v}')

        return "\n".join(lines) + "\n"


_TELEMETRY_SINGLETON = TelemetryRegistry()


def get_telemetry() -> TelemetryRegistry:
    """Return the global telemetry registry singleton."""
    return _TELEMETRY_SINGLETON
