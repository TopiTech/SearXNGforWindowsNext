#!/usr/bin/env python3
"""Unified Opaque-Box Test Client and CLI Runner for SearXNGforWindowsNext E2E Tests.

Supports automatic test server management:
1. If a running SearXNG server is detected on SEARXNG_BASE_URL (or http://127.0.0.1:8888),
   tests communicate with it over real HTTP.
2. If no server is running, an in-process WSGI server is spun up on an ephemeral localhost port
   (e.g., http://127.0.0.1:0), providing an authentic live HTTP runtime for both API endpoints
   and CLI tools (tools/searxng_cli.py) without requiring separate process orchestration.
"""

from __future__ import annotations

import atexit
import contextlib
import ipaddress
import json
import logging
import os
import secrets
import socketserver
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import Any

# Determine workspace root
TESTS_E2E_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(TESTS_E2E_DIR, "..", ".."))
TOOLS_DIR = os.path.join(REPO_ROOT, "tools")
CONFIG_DIR = os.path.join(REPO_ROOT, "config")
SETTINGS_PATH = os.path.join(CONFIG_DIR, "settings.yml")
PYTHON_EXE = os.path.join(REPO_ROOT, "python", "python.exe")
if not os.path.exists(PYTHON_EXE):
    PYTHON_EXE = sys.executable

if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

# Shared global background test server
_SERVER_LOCK = threading.Lock()
_EPHEMERAL_SERVER: Any = None
_EPHEMERAL_SERVER_THREAD: threading.Thread | None = None
_RESOLVED_BASE_URL: str | None = None
_SAVED_ENV_KEYS = (
    "SEARXNG_SECRET",
    "SEARXNG_SETTINGS_PATH",
    "SEARXNG_LIMITER",
    "SEARXNG_RATE_LIMIT",
    "SEARXNG_BASE_URL",
)
_PREV_ENV: dict[str, str | None] = {}


class E2EResponse:
    """Standardized response container for opaque-box HTTP responses."""

    def __init__(self, status_code: int, headers: dict[str, str], text: str, data: bytes) -> None:
        self.status_code = status_code
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.text = text
        self.data = data

    def json(self) -> Any:
        """Parse response text as JSON."""
        return json.loads(self.text)

    def header(self, name: str, default: str = "") -> str:
        """Get header value case-insensitively."""
        return self.headers.get(name.lower(), default)

    def __repr__(self) -> str:
        return f"<E2EResponse [{self.status_code}] length={len(self.data)}>"


def _validate_http_url(url: str) -> urllib.parse.SplitResult:
    """Ensure target URL uses http/https scheme with a non-empty host."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported URL scheme or missing host: {url!r}")
    return parsed


def _is_loopback_url(url: str) -> bool:
    """Return True only when url resolves syntactically to a loopback host."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _merge_no_proxy_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return NO_PROXY/no_proxy entries ensuring localhost bypasses proxies."""
    base = env if env is not None else os.environ
    existing_raw = base.get("NO_PROXY") or base.get("no_proxy") or ""
    items = [tok.strip() for tok in existing_raw.split(",") if tok.strip()]
    for required in ("127.0.0.1", "localhost", "::1"):
        if required not in items:
            items.append(required)
    merged = ",".join(items)
    return {"NO_PROXY": merged, "no_proxy": merged}


def _shutdown_ephemeral_server_locked() -> None:
    """Shut down and clear any active ephemeral server (caller holds _SERVER_LOCK)."""
    global _EPHEMERAL_SERVER, _EPHEMERAL_SERVER_THREAD
    if _EPHEMERAL_SERVER:
        with contextlib.suppress(Exception):
            _EPHEMERAL_SERVER.shutdown()
        with contextlib.suppress(Exception):
            _EPHEMERAL_SERVER.server_close()
        if _EPHEMERAL_SERVER_THREAD is not None:
            with contextlib.suppress(Exception):
                _EPHEMERAL_SERVER_THREAD.join(timeout=5.0)
        _EPHEMERAL_SERVER = None
        _EPHEMERAL_SERVER_THREAD = None


def _restore_env_locked() -> None:
    """Restore saved environment variables (caller holds _SERVER_LOCK)."""
    if _PREV_ENV:
        for env_key, prev_val in _PREV_ENV.items():
            if prev_val is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = prev_val
        _PREV_ENV.clear()


def _is_url_healthy(url: str, timeout: float = 1.0) -> bool:
    """Check if a SearXNG instance responds at url/healthz."""
    try:
        _validate_http_url(url)
    except ValueError:
        return False
    health_url = f"{url.rstrip('/')}/healthz"
    headers = {"User-Agent": "SearXNG-E2E-Probe/1.0"}
    if _is_loopback_url(health_url):
        headers["X-Forwarded-For"] = "127.0.0.1"
    try:
        req = urllib.request.Request(health_url, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as exc:
        with contextlib.closing(exc):
            return False
    except urllib.error.URLError, TimeoutError, OSError, ValueError:
        return False


def start_test_server() -> str:
    """Start an ephemeral in-process WSGI server if no live server is already active."""
    global _EPHEMERAL_SERVER, _EPHEMERAL_SERVER_THREAD, _RESOLVED_BASE_URL

    with _SERVER_LOCK:
        if _RESOLVED_BASE_URL and _is_url_healthy(_RESOLVED_BASE_URL):
            return _RESOLVED_BASE_URL

        # Clean up any stale in-process server before probing or restarting
        _shutdown_ephemeral_server_locked()
        _RESOLVED_BASE_URL = None

        # 1. Check if configured SEARXNG_BASE_URL or default 8888 is active
        configured_url = os.environ.get("SEARXNG_BASE_URL", "http://127.0.0.1:8888").rstrip("/")
        if _is_url_healthy(configured_url):
            _RESOLVED_BASE_URL = configured_url
            if os.environ.get("SEARXNG_RATE_LIMIT", "").strip().lower() not in ("false", "0", "no"):
                print(
                    f"[WARN] Reusing live server at {configured_url}. "
                    "Ensure it was started with SEARXNG_RATE_LIMIT=false to avoid HTTP 429 during E2E runs.",
                    file=sys.stderr,
                )
            return _RESOLVED_BASE_URL

        # 2. Save original environment only once and configure ephemeral local SearXNG
        if not _PREV_ENV:
            for env_key in _SAVED_ENV_KEYS:
                _PREV_ENV[env_key] = os.environ.get(env_key)

        try:
            if not os.environ.get("SEARXNG_SECRET"):
                os.environ["SEARXNG_SECRET"] = secrets.token_hex(32)
            if not os.environ.get("SEARXNG_SETTINGS_PATH") and os.path.exists(SETTINGS_PATH):
                os.environ["SEARXNG_SETTINGS_PATH"] = SETTINGS_PATH
            os.environ["SEARXNG_LIMITER"] = "false"
            os.environ["SEARXNG_RATE_LIMIT"] = "false"

            # Suppress noisy logging during tests
            logging.getLogger("werkzeug").setLevel(logging.ERROR)

            from searx.webapp import app
            from werkzeug.serving import make_server

            srv = make_server("127.0.0.1", 0, app, threaded=True)
            if isinstance(srv, socketserver.ThreadingMixIn):
                srv.daemon_threads = True
            port = srv.port
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()

            _EPHEMERAL_SERVER = srv
            _EPHEMERAL_SERVER_THREAD = t
            _RESOLVED_BASE_URL = f"http://127.0.0.1:{port}"
            os.environ["SEARXNG_BASE_URL"] = _RESOLVED_BASE_URL
            return _RESOLVED_BASE_URL
        except BaseException:
            _shutdown_ephemeral_server_locked()
            _RESOLVED_BASE_URL = None
            _restore_env_locked()
            raise


def stop_test_server() -> None:
    """Shut down the ephemeral background test server and restore env if started."""
    global _RESOLVED_BASE_URL

    with _SERVER_LOCK:
        _shutdown_ephemeral_server_locked()
        _RESOLVED_BASE_URL = None
        _restore_env_locked()


atexit.register(stop_test_server)


class E2EClient:
    """Opaque-box client executing API requests via live HTTP."""

    def __init__(self, base_url: str | None = None) -> None:
        if base_url:
            _validate_http_url(base_url)
            self.base_url = base_url.rstrip("/")
        else:
            self.base_url = start_test_server()
            _validate_http_url(self.base_url)

    def _base_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        req_headers = {"User-Agent": "SearXNG-E2E-Test/1.0"}
        if _is_loopback_url(self.base_url):
            req_headers["X-Forwarded-For"] = "127.0.0.1"
            req_headers["X-Real-IP"] = "127.0.0.1"
        if extra:
            req_headers.update(extra)
        return req_headers

    def get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        follow_redirects: bool = True,
    ) -> E2EResponse:
        """Execute HTTP GET request."""
        if params:
            sep = "&" if "?" in path else "?"
            query_str = f"{sep}{urllib.parse.urlencode(params, doseq=True)}"
        else:
            query_str = ""
        full_url = f"{self.base_url}{path}{query_str}"
        req_headers = self._base_headers(headers)

        req = urllib.request.Request(full_url, headers=req_headers)
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if follow_redirects
            else urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = resp.read()
                text = data.decode("utf-8", errors="replace")
                resp_headers = dict(resp.headers)
                return E2EResponse(resp.status, resp_headers, text, data)
        except urllib.error.HTTPError as exc:
            with contextlib.closing(exc):
                data = exc.read()
                text = data.decode("utf-8", errors="replace")
                resp_headers = dict(exc.headers)
                return E2EResponse(exc.code, resp_headers, text, data)

    def post(
        self,
        path: str,
        data: dict[str, Any] | None = None,
        json_data: Any | None = None,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 20.0,
        follow_redirects: bool = True,
    ) -> E2EResponse:
        """Execute HTTP POST request."""
        full_url = f"{self.base_url}{path}"
        req_headers = self._base_headers(headers)
        has_content_type = any(k.lower() == "content-type" for k in req_headers)

        body_bytes = b""
        if raw_body is not None:
            body_bytes = raw_body
        elif json_data is not None:
            body_bytes = json.dumps(json_data).encode("utf-8")
            if not has_content_type:
                req_headers["Content-Type"] = "application/json"
        elif data is not None:
            body_bytes = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
            if not has_content_type:
                req_headers["Content-Type"] = "application/x-www-form-urlencoded"

        req = urllib.request.Request(full_url, data=body_bytes, headers=req_headers, method="POST")
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if follow_redirects
            else urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                resp_data = resp.read()
                text = resp_data.decode("utf-8", errors="replace")
                resp_headers = dict(resp.headers)
                return E2EResponse(resp.status, resp_headers, text, resp_data)
        except urllib.error.HTTPError as exc:
            with contextlib.closing(exc):
                resp_data = exc.read()
                text = resp_data.decode("utf-8", errors="replace")
                resp_headers = dict(exc.headers)
                return E2EResponse(exc.code, resp_headers, text, resp_data)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable automatic HTTP redirect following so tests can inspect 302/308 responses."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


class E2ECLIRunner:
    """Helper for executing workspace CLI tools in subprocesses."""

    @staticmethod
    def run_cmd(
        args: list[str],
        env: Mapping[str, str] | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess:
        """Run an arbitrary command with python executable."""
        cmd_env = os.environ.copy()
        cmd_env.setdefault("PYTHONUTF8", "1")
        cmd_env.setdefault("PYTHONIOENCODING", "utf-8")
        if env:
            cmd_env.update(env)

        return subprocess.run(
            args,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=cmd_env,
            timeout=timeout,
            check=False,
        )

    @staticmethod
    def run_searxng_cli(subcommand_args: list[str], base_url: str | None = None) -> subprocess.CompletedProcess:
        """Execute tools/searxng_cli.py with optional base_url."""
        cli_py = os.path.join(TOOLS_DIR, "searxng_cli.py")
        url = base_url or os.environ.get("SEARXNG_BASE_URL") or start_test_server()
        _validate_http_url(url)
        args = [PYTHON_EXE, cli_py, "--base-url", url] + subcommand_args
        extra_env = _merge_no_proxy_env() if _is_loopback_url(url) else None
        return E2ECLIRunner.run_cmd(args, env=extra_env)

    @staticmethod
    def run_apply_patches(patch_args: list[str]) -> subprocess.CompletedProcess:
        """Execute tools/apply-patches.py."""
        script_py = os.path.join(TOOLS_DIR, "apply-patches.py")
        args = [PYTHON_EXE, script_py] + patch_args
        return E2ECLIRunner.run_cmd(args)

    @staticmethod
    def run_ensure_secret_key(
        key_args: list[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        """Execute tools/ensure-secret-key.py."""
        script_py = os.path.join(TOOLS_DIR, "ensure-secret-key.py")
        args = [PYTHON_EXE, script_py] + (key_args or [])
        return E2ECLIRunner.run_cmd(args, env=env)
