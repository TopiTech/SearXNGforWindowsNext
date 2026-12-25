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
import queue
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future
from typing import Any


def supported_kwargs(func: Callable[..., Any], kwargs: dict[str, Any]) -> dict[str, Any]:
    """Return the subset of ``kwargs`` that ``func`` accepts by keyword."""
    try:
        parameters = inspect.signature(func).parameters
    except TypeError, ValueError:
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


def run_daemon_tasks[K, V](
    tasks: Sequence[tuple[K, Callable[[], V]]],
    *,
    max_workers: int,
    timeout: float | None,
    thread_prefix: str = "sxng-worker",
    cancel_event: threading.Event | None = None,
) -> tuple[list[tuple[K, V]], list[tuple[K, Exception]], list[K]]:
    """Run callables concurrently on bounded daemon threads without blocking on timeouts."""
    if not tasks:
        return [], [], []

    eff_workers = 1
    if not isinstance(max_workers, bool) and max_workers is not None:
        try:
            parsed_workers = float(max_workers)
            if math.isfinite(parsed_workers):
                eff_workers = max(1, int(parsed_workers))
        except TypeError, ValueError, OverflowError:
            eff_workers = 1
    wait_timeout: float | None = None
    max_safe_wait = min(threading.TIMEOUT_MAX, 86400.0)
    if timeout is not None and not isinstance(timeout, bool):
        try:
            t_val = float(timeout)
            if math.isfinite(t_val):
                wait_timeout = min(max(0.0, t_val), max_safe_wait)
        except TypeError, ValueError, OverflowError:
            wait_timeout = None
    deadline = None if wait_timeout is None else (time.monotonic() + wait_timeout)
    local_cancel = cancel_event if cancel_event is not None else threading.Event()

    work_queue: queue.SimpleQueue[tuple[Future[V], Callable[[], V]] | None] = queue.SimpleQueue()
    ordered_futures: list[tuple[K, Future[V]]] = []
    for key, fn in tasks:
        fut: Future[V] = Future()
        ordered_futures.append((key, fut))
        work_queue.put((fut, fn))

    worker_count = min(eff_workers, len(ordered_futures))
    for _ in range(worker_count):
        work_queue.put(None)

    def _worker_loop() -> None:
        while True:
            item = work_queue.get()
            if item is None:
                return
            fut, fn = item
            if fut.cancelled() or local_cancel.is_set():
                fut.cancel()
                continue
            if deadline is not None and time.monotonic() >= deadline:
                fut.cancel()
                continue
            try:
                res = fn()
                if not fut.cancelled():
                    try:
                        fut.set_result(res)
                    except concurrent.futures.InvalidStateError, RuntimeError:
                        pass
            except BaseException as exc:  # noqa: BLE001 - marshal all worker failures through Future
                if not fut.cancelled():
                    try:
                        fut.set_exception(exc)
                    except concurrent.futures.InvalidStateError, RuntimeError:
                        pass

    for idx in range(worker_count):
        worker = threading.Thread(
            target=_worker_loop,
            name=f"{thread_prefix}-{idx}",
            daemon=True,
        )
        try:
            worker.start()
        except Exception:
            local_cancel.set()
            for _, fut in ordered_futures:
                fut.cancel()
            raise

    remaining_wait = None if deadline is None else max(0.0, deadline - time.monotonic())
    done, not_done = concurrent.futures.wait(
        [fut for _, fut in ordered_futures],
        timeout=remaining_wait,
    )
    if not_done:
        local_cancel.set()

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
            except BaseException as exc:  # noqa: BLE001
                errors.append((key, RuntimeError(f"{type(exc).__name__}: {exc}")))
        elif fut in not_done:
            fut.cancel()
            timed_out.append(key)

    return completed, errors, timed_out
