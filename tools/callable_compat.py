#!/usr/bin/env python3
"""Keyword-argument compatibility for pluggable search/scrape backends.

The retrieval pipeline accepts arbitrary callables (``search_func`` and
``scrape_func``). Some expose a narrower signature than the pipeline's full
option set. Retrying on ``TypeError`` cannot tell a signature mismatch apart
from a genuine ``TypeError`` raised inside the backend: it re-runs side-effecting
requests and hides real bugs. Inspecting the signature once lets the pipeline
pass exactly the keyword arguments the backend declares, exactly once.
"""

from __future__ import annotations

import concurrent.futures
import inspect
import math
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from typing import Any, TypeVar

K = TypeVar("K")
V = TypeVar("V")


def supported_kwargs(func: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Return the subset of ``kwargs`` that ``func`` accepts by keyword."""
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        # Builtins and other callables without an introspectable signature:
        # forward everything and let Python report a genuine binding error.
        return dict(kwargs)

    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return dict(kwargs)

    accepted = {
        name
        for name, param in parameters.items()
        if param.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD or param.kind is inspect.Parameter.KEYWORD_ONLY
    }
    return {key: value for key, value in kwargs.items() if key in accepted}


def call_with_supported_kwargs(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Call ``func`` once, passing only the keyword arguments it declares."""
    return func(*args, **supported_kwargs(func, kwargs))


def run_daemon_tasks(
    tasks: Sequence[tuple[K, Callable[[], V]]],
    *,
    max_workers: int,
    timeout: float | None,
    thread_prefix: str = "sxng-worker",
) -> tuple[list[tuple[K, V]], list[tuple[K, Exception]], list[K]]:
    """Run callables concurrently on bounded daemon threads without blocking on timeouts."""
    if not tasks:
        return [], [], []

    eff_workers = max(1, max_workers if not isinstance(max_workers, bool) else 1)
    sem = threading.Semaphore(eff_workers)
    wait_timeout: float | None = None
    if timeout is not None and not isinstance(timeout, bool):
        try:
            t_val = float(timeout)
            if math.isfinite(t_val):
                wait_timeout = max(0.0, t_val)
        except (TypeError, ValueError, OverflowError):
            wait_timeout = None
    deadline = None if wait_timeout is None else (time.monotonic() + wait_timeout)

    def _runner(fut: Future[V], fn: Callable[[], V]) -> None:
        with sem:
            if fut.cancelled():
                return
            if deadline is not None and time.monotonic() >= deadline:
                fut.cancel()
                return
            try:
                res = fn()
                if not fut.cancelled():
                    try:
                        fut.set_result(res)
                    except (concurrent.futures.InvalidStateError, RuntimeError):
                        pass
            except Exception as exc:  # noqa: BLE001 - marshal worker errors through Future
                if not fut.cancelled():
                    try:
                        fut.set_exception(exc)
                    except (concurrent.futures.InvalidStateError, RuntimeError):
                        pass

    ordered_futures: list[tuple[K, Future[V]]] = []
    for idx, (key, fn) in enumerate(tasks):
        fut: Future[V] = Future()
        worker = threading.Thread(
            target=_runner,
            args=(fut, fn),
            name=f"{thread_prefix}-{idx}",
            daemon=True,
        )
        worker.start()
        ordered_futures.append((key, fut))

    done, not_done = concurrent.futures.wait(
        [fut for _, fut in ordered_futures],
        timeout=wait_timeout,
    )

    completed: list[tuple[K, V]] = []
    errors: list[tuple[K, Exception]] = []
    timed_out: list[K] = []
    for key, fut in ordered_futures:
        if fut in done:
            if fut.cancelled():
                timed_out.append(key)
                continue
            try:
                completed.append((key, fut.result()))
            except Exception as exc:  # noqa: BLE001
                errors.append((key, exc))
        elif fut in not_done:
            fut.cancel()
            timed_out.append(key)

    return completed, errors, timed_out
