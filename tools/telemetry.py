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

    def __init__(self, max_samples: int = 1000) -> None:
        self._lock = threading.Lock()
        eff_samples = max_samples if not isinstance(max_samples, bool) else 1000
        self._max_samples = max(50, eff_samples)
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
        ep = (endpoint or "unknown").strip()
        md = (mode or "default").strip().lower()
        try:
            raw_lat = float(elapsed_ms)
        except (TypeError, ValueError):
            raw_lat = 0.0
        lat = max(0.0, raw_lat) if math.isfinite(raw_lat) else 0.0
        with self._lock:
            key = (ep, md)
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
        idx = min(len(s) - 1, max(0, int((pct / 100.0) * (len(s) - 1))))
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
        """Escape Prometheus 0.0.4 label values (backslash, double-quote, newline)."""
        return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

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
                lines.append(
                    f'searxng_genai_request_duration_ms_sum{{endpoint="{ep_esc}"}} {self._latency_sum.get(ep, 0.0):.2f}'
                )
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
