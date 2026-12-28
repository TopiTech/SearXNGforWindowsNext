#!/usr/bin/env python3
"""SearXNG Next — Lightweight AI-First WebUI & Server Endpoint Integration.

Provides:
1. `/ai` (and `/next`): Ultra-lightweight, zero-dependency AI Search & Context Studio
   unifying Agentic Deep Search (BM25 + parallel scraping + domain scoring),
   Fast Meta Search (`json_lite`), URL Content Extraction (`/scrape` + BM25 focus),
   and an interactive MCP / Coding Agent Configuration Hub.
2. `/deep_search`: HTTP API endpoint (GET/POST) exposing one-pass Exa/Tavily-style
   deep search in both JSON and raw Markdown (`format=markdown`) formats.
3. `/api/scrape_analyze`: Enhanced URL extraction endpoint with token estimation
   and optional BM25 passage highlight extraction for a single URL.
4. `/api/ai_info`: Instance capability and MCP/CLI configuration introspection API.
5. `/ai/embed.css` & `/ai/embed.js`: Progressive enhancement assets integrated
   directly into SearXNG's default `simple` theme (`/` and `/search`), adding
   one-click AI Markdown copy, token estimation, inline Deep Search, and
   per-result inline `/scrape` article extraction.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import importlib
import io
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
import zlib
from collections import OrderedDict
from collections.abc import Callable, Generator
from html.parser import HTMLParser
from timeit import default_timer as _monotonic_timer
from typing import Any

try:
    import msvcrt as _msvcrt
except ImportError:
    _msvcrt = None

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(TOOLS_DIR, ".."))
_MAX_QUERY_LEN = 4000
_MAX_URL_LEN = 4096
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import agentic_search
import callable_compat
import compat_api
import content_extractor
import llm_layer
import mcp_server
import retrieval_cache
import retrieval_service
import searxng_client
import telemetry
import url_normalizer

logger = logging.getLogger(__name__)


class _QuietTrafilaturaEmptyLinks(logging.Filter):
    """Drop noisy trafilatura 'empty link' warnings for icon/image anchor tags."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "empty link:" not in record.getMessage()


logging.getLogger("trafilatura.xml").addFilter(_QuietTrafilaturaEmptyLinks())


class _HTMLTextExtractor(HTMLParser):
    """Linear-time HTML-to-text extractor used by the scrape fallback path.

    Replaces the former regex-based tag stripping (case-insensitive
    ``<script>``/``<style>``-style substitutions and a catch-all tag regex)
    with a ``html.parser.HTMLParser`` driven walker so that adversarial HTML
    cannot trigger catastrophic backtracking or super-linear regex work
    (ReDoS / CPU-exhaustion DoS) while holding the scraper thread lock.
    """

    _IGNORE_DEPTH_TAGS = frozenset({"script", "style", "noscript", "iframe", "template", "svg", "head"})
    _BODY_IMPLIED_TAGS = frozenset(
        {
            "body",
            "p",
            "div",
            "article",
            "main",
            "section",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "ul",
            "ol",
            "table",
            "header",
            "footer",
            "nav",
            "aside",
            "form",
            "pre",
            "blockquote",
            "figure",
            "dl",
            "address",
            "hr",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._ignore_depth = 0
        self._ignore_tag: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if self._ignore_depth:
            if self._ignore_tag == "head" and tag_l in self._BODY_IMPLIED_TAGS:
                self._ignore_depth = 0
                self._ignore_tag = ""
            else:
                if tag_l == self._ignore_tag and tag_l not in ("br", "img", "hr", "meta", "link", "input"):
                    self._ignore_depth += 1
                return
        if tag_l in self._IGNORE_DEPTH_TAGS:
            self._ignore_depth = 1
            self._ignore_tag = tag_l
            return
        if tag_l in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._ignore_depth:
            if tag_l == self._ignore_tag:
                self._ignore_depth -= 1
            return
        if tag_l in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"):
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._ignore_depth:
            return
        self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def _strip_html_to_text(sample_html: str | None) -> str:
    """Linear-time tag stripping for the scrape fallback text extractor.

    Uses :class:`_HTMLTextExtractor` instead of chained regex substitutions so
    worst-case cost stays O(n) in the (already size-capped) input length. This
    prevents ReDoS/DoS via crafted HTML (unclosed ``<script>`` floods etc.).
    """
    if not sample_html:
        return ""
    extractor = _HTMLTextExtractor()
    try:
        extractor.feed(sample_html)
        extractor.close()
    except Exception:  # noqa: BLE001 - parser must never break scraping
        # Defensive fallback: collapse to plain whitespace-only text so the
        # caller treats it as "no extractable content" instead of crashing.
        return ""
    return re.sub(r"\s+", " ", extractor.get_text()).strip()


def _first_present(*values: Any) -> Any:
    """Return the first value that is neither None nor an empty string."""
    for v in values:
        if v is not None and v != "":
            return v
    return None


def _parse_bool(val: Any, default: bool = True) -> bool:
    """Parse boolean query/body parameter safely."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def _parse_int(val: Any, default: int, minimum: int, maximum: int) -> int:
    """Parse integer parameter within [minimum, maximum] bounds.

    ``json.loads`` accepts non-finite floats (``Infinity``/``NaN``) and
    unbounded integers, and ``int()`` raises ``OverflowError`` for values it
    cannot represent. That is the same class of invalid input as a malformed
    string and must clamp to ``default`` instead of surfacing a 500.
    """
    if val is None or val == "" or isinstance(val, bool):
        return default
    try:
        n = int(val)
    except ValueError, TypeError, OverflowError:
        return default
    return max(minimum, min(n, maximum))


def _parse_float(val: Any, default: float, minimum: float, maximum: float) -> float:
    """Parse finite float parameter within [minimum, maximum] bounds."""
    if val is None or val == "" or isinstance(val, bool):
        return default
    try:
        n = float(val)
    except ValueError, TypeError, OverflowError:
        return default
    if not math.isfinite(n):
        return default
    return max(minimum, min(n, maximum))


def _parse_domain_list(val: Any) -> list[str]:
    """Normalize comma-separated string or list of domains."""
    return agentic_search.parse_domain_list(val)


def _parse_csv_param(val: Any) -> str:
    """Normalize a query/JSON value into a comma-separated search parameter.

    Query strings and form bodies deliver ``categories``/``engines`` as text,
    while JSON clients naturally send arrays. Coercing an array with ``str()``
    produced Python-repr values such as ``"['google', 'bing']"``, which SearXNG
    silently treats as unknown engine names (zero results, no error). Accept
    both shapes and ignore non-string entries.
    """
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, (list, tuple)):
        return ",".join(part for part in (x.strip() for x in val if isinstance(x, str)) if part)
    if isinstance(val, bool) or val is None:
        return ""
    if isinstance(val, (int, float)):
        return str(val)
    return ""


def build_rag_prompt(query: str, markdown_context: str) -> str:
    """Wrap packed search markdown into a ready-to-paste LLM RAG prompt."""
    return agentic_search.build_rag_prompt(query, markdown_context)


def _parse_optional_int(val: Any, minimum: int, maximum: int) -> int | None:
    """Parse optional integer within [minimum, maximum], returning None on invalid/missing input."""
    if val is None or val == "" or isinstance(val, bool):
        return None
    try:
        n = int(val)
    except ValueError, TypeError, OverflowError:
        return None
    return max(minimum, min(n, maximum))


def _parse_csv_param_list(values: list[str]) -> str:
    """Combine repeated query/form values into a normalized deduplicated comma-separated parameter string."""
    parts: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            continue
        for item in raw.split(","):
            clean = item.strip()
            if clean and clean not in seen:
                seen.add(clean)
                parts.append(clean)
    return ",".join(parts)


class _DefaultScrapeBlockedError(Exception):
    """Private fallback exception when webapp_mod omits _ScrapeBlockedError."""


class _DefaultScrapeResponseTooLargeError(Exception):
    """Private fallback exception when webapp_mod omits _ScrapeResponseTooLargeError."""


def _same_origin(url_a: str, url_b: str) -> bool:
    """Return True only when both URLs resolve to valid, identical non-None origins."""
    orig_a = searxng_client._origin_tuple(url_a)
    orig_b = searxng_client._origin_tuple(url_b)
    return orig_a is not None and orig_b is not None and orig_a == orig_b


def _scrape_url_direct(
    webapp_mod: Any,
    url: str,
    max_length: int = 12000,
    timeout: float = 6.0,
    etag: str = "",
    last_modified: str = "",
    output_format: str = "markdown",
    include_images: bool = False,
    include_raw_html: bool = True,
    include_assets: bool = True,
) -> dict[str, Any]:
    """Thread-safe in-process URL scraper reusing webapp.py's SSRF-hardened DNS pinning.

    Falls back to searxng_client.scrape when webapp_mod is unavailable.
    """
    # Clamp max_length so 0 or negative values never disable truncation.
    if (
        isinstance(max_length, bool)
        or not isinstance(max_length, (int, float))
        or (isinstance(max_length, float) and not math.isfinite(max_length))
        or max_length <= 0
    ):
        eff_max_length = 12000
    else:
        eff_max_length = min(max_length if isinstance(max_length, int) else int(max_length), 500000)

    # Reject control/whitespace chars BEFORE stripping so trailing \x1f etc. cannot slip through.
    if not isinstance(url, str) or not url.strip():
        return {"url": "", "content": "", "error": "URL が指定されていません。"}
    if len(url) > _MAX_URL_LEN:
        return {
            "url": "",
            "content": "",
            "error": f"URL exceeds maximum length ({_MAX_URL_LEN} chars)",
            "error_code": "invalid_request",
        }
    if url_normalizer.contains_forbidden_url_chars(url):
        return {
            "url": url.strip(),
            "content": "",
            "error": "スクレイピング拒否 (400): Invalid URL: contains control characters or whitespace",
            "error_code": "blocked",
        }
    clean_url = url.strip()

    if (
        webapp_mod is None
        or not hasattr(webapp_mod, "_is_blocked_scrape_host")
        or not hasattr(webapp_mod, "pinned_dns")
    ):
        return callable_compat.call_with_supported_kwargs(
            searxng_client.scrape,
            clean_url,
            max_length=eff_max_length,
            timeout=timeout,
            etag=etag,
            last_modified=last_modified,
            output_format=output_format,
            include_images=include_images,
        )

    blocked_exc_cls = getattr(webapp_mod, "_ScrapeBlockedError", _DefaultScrapeBlockedError)
    too_large_exc_cls = getattr(webapp_mod, "_ScrapeResponseTooLargeError", _DefaultScrapeResponseTooLargeError)

    def _normalize_scrape_host(host_raw: str | None) -> str:
        """Normalize a host the same way httpx does before transport.

        Converts Unicode dots (U+3002, U+FF0E, U+FF61) to '.', strips
        trailing dots and applies IDNA/punycode encoding so the validator,
        the DNS pin and httpx's transport all agree on the host string
        that will be resolved (prevents pin bypass / DNS rebinding).
        """
        host_norm = (host_raw or "").strip().strip("[]").lower()
        for dot in (chr(0x3002), chr(0xFF0E), chr(0xFF61)):
            host_norm = host_norm.replace(dot, ".")
        host_norm = host_norm.rstrip(".")
        if "%" in host_norm:
            if ":" in host_norm:
                host_norm = host_norm.split("%", 1)[0]
            else:
                return ""
        ascii_digits = host_norm.replace(".", "")
        if host_norm and ":" not in host_norm and not (ascii_digits.isdigit() and ascii_digits.isascii()):
            try:
                import idna  # local import: only needed for IDN hosts

                host_norm = idna.encode(host_norm, uts46=True).decode("ascii")
            except ImportError, UnicodeError, ValueError, OSError:
                if not host_norm.isascii():
                    return ""
        return host_norm

    def _parse_url(value: str) -> urllib.parse.ParseResult:
        # Same rule set as url_normalizer.is_safe_retrieval_url: raw whitespace
        # and control characters are never valid in a URL.
        clean_value = value.strip()
        if url_normalizer.contains_forbidden_url_chars(clean_value):
            raise blocked_exc_cls("Invalid URL: contains control characters or whitespace")
        try:
            parsed_u = urllib.parse.urlparse(clean_value)
            p = parsed_u.port
            if p is not None and (p == 0 or p > 65535):
                raise blocked_exc_cls(f"Invalid port: {p}")
        except blocked_exc_cls:
            raise
        except ValueError as exc:
            msg = str(exc)
            if "port" in msg.lower():
                raw_netloc = urllib.parse.urlsplit(clean_value).netloc
                m_port = re.search(r":(\d+)$", raw_netloc)
                if m_port:
                    raise blocked_exc_cls(f"Invalid port: {m_port.group(1)}") from exc
            raise blocked_exc_cls("Invalid URL") from exc
        if parsed_u.username or parsed_u.password or "@" in (parsed_u.netloc or "") or "\\" in clean_value:
            raise blocked_exc_cls("URLs with embedded credentials or backslashes are not allowed")
        return parsed_u

    def _is_static_host_blocked(host: str | None) -> bool:
        host_clean = _normalize_scrape_host(host)
        if not host_clean:
            return True
        is_reserved_fn = getattr(webapp_mod, "_is_reserved_scrape_host", None)
        if callable(is_reserved_fn):
            if is_reserved_fn(host_clean):
                return True
        elif url_normalizer._is_reserved_scrape_host(host_clean):
            return True
        if callable_compat.call_with_supported_kwargs(
            webapp_mod._is_blocked_scrape_host,
            host_clean,
            resolve_dns=False,
        ):
            return True
        if "%" in host_clean:
            host_clean = host_clean.split("%", 1)[0]
        try:
            ip_direct = ipaddress.ip_address(host_clean)
            return bool(webapp_mod._is_ip_blocked(ip_direct))
        except ValueError:
            if ":" in host_clean:
                return True
            if host_clean.replace(".", "").isdigit() and host_clean.replace(".", "").isascii():
                parsed_any = False
                if "." not in host_clean:
                    with contextlib.suppress(ValueError, TypeError, OverflowError):
                        ip_int = int(host_clean)
                        if 0 <= ip_int <= 0xFFFFFFFF:
                            parsed_any = True
                            if webapp_mod._is_ip_blocked(ipaddress.IPv4Address(ip_int)):
                                return True
                with contextlib.suppress(OSError, ValueError):
                    packed = socket.inet_aton(host_clean)
                    parsed_any = True
                    if webapp_mod._is_ip_blocked(ipaddress.IPv4Address(packed)):
                        return True
                return not parsed_any
            if host_clean.startswith(("0x", "0X", "0o", "0O", "0b", "0B")):
                with contextlib.suppress(ValueError, TypeError, OverflowError):
                    ip_int = int(host_clean, 0)
                    if 0 <= ip_int <= 0xFFFFFFFF:
                        return bool(webapp_mod._is_ip_blocked(ipaddress.IPv4Address(ip_int)))
                with contextlib.suppress(OSError, ValueError):
                    packed = socket.inet_aton(host_clean)
                    return bool(webapp_mod._is_ip_blocked(ipaddress.IPv4Address(packed)))
                return True
            if ":" not in host_clean and "." in host_clean:
                with contextlib.suppress(OSError, ValueError):
                    packed = socket.inet_aton(host_clean)
                    return bool(webapp_mod._is_ip_blocked(ipaddress.IPv4Address(packed)))
        return False

    try:
        parsed = _parse_url(clean_url)
    except blocked_exc_cls as exc:
        return {"url": clean_url, "content": "", "error": f"スクレイピング拒否 (400): {exc}", "error_code": "blocked"}
    except (ValueError, RuntimeError) as exc:
        return {"url": clean_url, "content": "", "error": f"スクレイピング拒否 (400): {exc}", "error_code": "blocked"}

    if parsed.scheme not in ("http", "https") or _is_static_host_blocked(parsed.hostname):
        return {
            "url": clean_url,
            "content": "",
            "error": "スクレイピング拒否 (400): プライベートIP、ループバック、または許可されていないスキームです。",
            "error_code": "blocked",
        }

    def _resolve_safe_ip(url_to_resolve: str) -> tuple[list[str], str, int, str]:
        p_url = _parse_url(url_to_resolve)
        if p_url.scheme not in ("http", "https"):
            raise blocked_exc_cls(f"Blocked invalid scheme: {p_url.scheme}")
        host = p_url.hostname
        if not host:
            raise blocked_exc_cls("Empty hostname")
        host_clean = _normalize_scrape_host(host)
        if not host_clean or _is_static_host_blocked(host_clean):
            raise blocked_exc_cls(f"Blocked: {host} is a private/reserved host or IP")
        port = p_url.port or (443 if p_url.scheme == "https" else 80)
        # Rebuild the URL with the normalized host so the transport (httpx)
        # resolves exactly the host we validated and pinned. Without this,
        # httpx's own host normalization (Unicode dots, trailing dot,
        # IDNA) can diverge from the pin host and silently disable the
        # pin, re-enabling DNS rebinding.
        if ":" in host_clean and not host_clean.startswith("["):
            host_out = f"[{host_clean}]"
        else:
            host_out = host_clean
        hostport = f"{host_out}:{port}" if p_url.port else host_out
        safe_url = p_url._replace(netloc=hostport).geturl()
        try:
            addr_info = socket.getaddrinfo(host_clean, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, OSError) as exc:
            logger.warning("Scrape DNS resolution failed for %s: %s", host_clean, exc)
            raise blocked_exc_cls(f"DNS resolution failed for {host}") from exc
        if not addr_info:
            raise blocked_exc_cls(f"Could not resolve host: {host}")
        valid_ips: list[str] = []
        for res in addr_info:
            ip_raw = res[4][0]
            if webapp_mod._is_ip_blocked(ip_raw):
                logger.warning("Blocked scrape target %s resolving to private/reserved IP %s", host_clean, ip_raw)
                raise blocked_exc_cls(f"Blocked: {host} resolves to a private/reserved IP")
            ip_str = str(ip_raw)
            if ip_str not in valid_ips:
                valid_ips.append(ip_str)
        if not valid_ips:
            raise blocked_exc_cls(f"Could not find a global IP for {host}")
        v4_ips = [ip for ip in valid_ips if ":" not in ip]
        v6_ips = [ip for ip in valid_ips if ":" in ip]
        ordered_ips = v4_ips + v6_ips
        return ordered_ips, host_clean, port, safe_url

    try:
        httpx_mod = webapp_mod.httpx
        raw_verify = (os.environ.get("SEARXNG_SCRAPE_VERIFY_SSL", "true") or "").strip().lower()
        verify_ssl = raw_verify not in ("false", "0", "no", "off")
        ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
        )
        base_headers = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate, identity",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
        }
        with webapp_mod._scrape_client_lock:
            clients_map = getattr(webapp_mod, "_scrape_clients", None)
            if isinstance(clients_map, dict):
                active_client = clients_map.get(verify_ssl)
                if active_client is None:
                    if (
                        getattr(webapp_mod, "_scrape_client", None) is not None
                        and getattr(webapp_mod, "_scrape_client_verify_ssl", None) == verify_ssl
                    ):
                        active_client = webapp_mod._scrape_client
                    else:
                        scrape_limits = httpx_mod.Limits(max_keepalive_connections=0, max_connections=50)
                        active_client = httpx_mod.Client(
                            timeout=httpx_mod.Timeout(10.0, connect=5.0, read=10.0, write=5.0),
                            follow_redirects=False,
                            verify=verify_ssl,
                            limits=scrape_limits,
                            trust_env=False,
                        )
                    clients_map[verify_ssl] = active_client
                webapp_mod._scrape_client = active_client
                webapp_mod._scrape_client_verify_ssl = verify_ssl
            else:
                if (
                    getattr(webapp_mod, "_scrape_client", None) is None
                    or getattr(webapp_mod, "_scrape_client_verify_ssl", None) != verify_ssl
                ):
                    scrape_limits = httpx_mod.Limits(max_keepalive_connections=0, max_connections=50)
                    # Do not call .close() on the prior shared client while holding the lock:
                    # concurrent worker threads may still have an in-flight stream open on it.
                    webapp_mod._scrape_client = httpx_mod.Client(
                        timeout=httpx_mod.Timeout(10.0, connect=5.0, read=10.0, write=5.0),
                        follow_redirects=False,
                        verify=verify_ssl,
                        limits=scrape_limits,
                        trust_env=False,
                    )
                    webapp_mod._scrape_client_verify_ssl = verify_ssl
                active_client = webapp_mod._scrape_client

        eff_stream_timeout = _parse_float(timeout, 10.0, 0.5, 60.0)
        redirect_deadline = time.monotonic() + eff_stream_timeout
        current_url = clean_url
        downloaded = ""
        raw_bytes_payload: bytes | None = None
        resp_content_type = ""
        resp_etag = ""
        resp_last_modified = ""

        def _read_stream_bytes_bounded(resp_obj: Any, read_dur: float) -> bytes:
            max_bytes = 5 * 1024 * 1024
            r_headers = getattr(resp_obj, "headers", None) or {}
            cl_hdr = r_headers.get("content-length")
            if cl_hdr:
                cl_str = str(cl_hdr).strip()
                if cl_str.isascii() and cl_str.isdigit() and (len(cl_str) > 15 or int(cl_str) > max_bytes):
                    raise too_large_exc_cls()
            st = time.monotonic()
            chunks_b: list[bytes] = []
            tot_b = 0
            raw_tot_b = 0
            content_enc = str(r_headers.get("content-encoding") or "").strip().lower()
            if content_enc == "x-gzip":
                content_enc = "gzip"
            if content_enc not in ("", "identity", "gzip", "deflate"):
                raise ValueError(f"Unsupported Content-Encoding: {content_enc[:32]}")
            decomp: Any = None
            if content_enc == "gzip":
                decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            elif content_enc == "deflate":
                decomp = zlib.decompressobj(zlib.MAX_WBITS)
            if decomp is not None and hasattr(resp_obj, "iter_raw"):
                chunk_idx = 0
                for raw_ch in resp_obj.iter_raw():
                    if time.monotonic() - st > read_dur:
                        raise TimeoutError("Response read timed out")
                    if not raw_ch:
                        continue
                    raw_tot_b += len(raw_ch)
                    if raw_tot_b > max_bytes:
                        raise too_large_exc_cls()
                    rem_b = (max_bytes - tot_b) + 1
                    try:
                        out_ch = decomp.decompress(raw_ch, rem_b)
                    except zlib.error:
                        if content_enc == "deflate" and chunk_idx == 0:
                            decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                            out_ch = decomp.decompress(raw_ch, rem_b)
                        else:
                            raise
                    chunk_idx += 1
                    tot_b += len(out_ch)
                    if tot_b > max_bytes or decomp.unconsumed_tail:
                        raise too_large_exc_cls()
                    if out_ch:
                        chunks_b.append(out_ch)
                tail_b = decomp.flush((max_bytes - tot_b) + 1)
                tot_b += len(tail_b)
                if tot_b > max_bytes:
                    raise too_large_exc_cls()
                if tail_b:
                    chunks_b.append(tail_b)
                return b"".join(chunks_b)
            if content_enc in ("br", "zstd"):
                raise ValueError(f"Unsupported compressed Content-Encoding: {content_enc}")
            iterator = (
                resp_obj.iter_raw()
                if (hasattr(resp_obj, "iter_raw") and content_enc in ("", "identity"))
                else resp_obj.iter_bytes()
            )
            for ch in iterator:
                if time.monotonic() - st > read_dur:
                    raise TimeoutError("Response read timed out")
                tot_b += len(ch)
                if tot_b > max_bytes:
                    raise too_large_exc_cls()
                chunks_b.append(ch)
            return b"".join(chunks_b)

        def _parse_retry_after_seconds(raw_ra: Any) -> float | None:
            raw = str(raw_ra or "").strip()
            if not raw:
                return 0.6
            if raw.isascii() and raw.isdigit() and len(raw) <= 6:
                return float(int(raw))
            try:
                import datetime
                import email.utils

                dt = email.utils.parsedate_to_datetime(raw)
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=datetime.UTC)
                    return max(0.0, (dt - datetime.datetime.now(datetime.UTC)).total_seconds())
            except TypeError, ValueError, OverflowError:
                pass
            return None

        def _fetch_via_curl_cffi(start_url: str, start_headers: dict[str, str], remaining_redirects: int):
            """Browser-TLS fallback pinned to validated IPs via CURLOPT_RESOLVE.

            HTTP/1.1 clients with a non-browser TLS fingerprint are blocked by
            WAFs (Akamai, Varnish, Cloudflare).  curl_cffi impersonates a real
            browser TLS/JA3/JA4 profile while CURLOPT_RESOLVE + NOPROXY keep
            the SSRF DNS-validation and pinning guarantees intact.
            """
            try:
                from curl_cffi import CurlOpt
                from curl_cffi import requests as cffi_requests
                from curl_cffi.requests.exceptions import RequestException as CffiRequestException
            except ImportError:
                return None
            max_bytes = 5 * 1024 * 1024
            cur_url = start_url
            cur_headers = dict(start_headers)
            # Request identity encoding so wire bytes stay directly bounded by max_bytes
            # without risking unbounded auto-decompression inside libcurl.
            cur_headers["Accept-Encoding"] = "identity"
            hops_left = max(0, remaining_redirects)
            while True:
                remaining_s = redirect_deadline - time.monotonic()
                if remaining_s <= 0:
                    raise TimeoutError("Scrape redirect deadline exceeded")
                cur_p = _parse_url(cur_url)
                if (cur_p.scheme or "").lower() not in ("http", "https"):
                    raise blocked_exc_cls(f"Blocked invalid scheme during redirect: {cur_p.scheme}")
                fb_ips, fb_host, fb_port, fb_safe_url = _resolve_safe_ip(cur_url)
                pin_options: dict[Any, Any] = {
                    CurlOpt.NOPROXY: "*",
                    CurlOpt.PROXY: "",
                    CurlOpt.DNS_CACHE_TIMEOUT: 0,
                    CurlOpt.MAXFILESIZE_LARGE: max_bytes,
                }
                http_content_decoding = getattr(CurlOpt, "HTTP_CONTENT_DECODING", None)
                if http_content_decoding is not None:
                    pin_options[http_content_decoding] = 0
                host_is_ip = False
                with contextlib.suppress(ValueError):
                    ipaddress.ip_address(fb_host)
                    host_is_ip = True
                if not host_is_ip and fb_ips:
                    ip_csv = ",".join(f"[{ip}]" if ":" in ip else ip for ip in fb_ips)
                    pin_options[CurlOpt.RESOLVE] = [f"{fb_host}:{fb_port}:{ip_csv}"]
                fb_sess = None
                fb_resp = None
                try:
                    fb_sess = cffi_requests.Session(curl_options=pin_options, trust_env=False)
                    fb_resp = fb_sess.get(
                        fb_safe_url,
                        headers=cur_headers,
                        impersonate="chrome",
                        allow_redirects=False,
                        verify=verify_ssl,
                        timeout=remaining_s,
                        stream=True,
                    )
                    if fb_resp.status_code in (301, 302, 303, 307, 308):
                        if hops_left <= 0:
                            raise RuntimeError("Too many redirects")
                        hops_left -= 1
                        location = fb_resp.headers.get("location")
                        if not location or not location.strip():
                            return fb_resp.status_code, fb_resp.headers, b"", fb_safe_url
                        try:
                            next_url = urllib.parse.urljoin(fb_safe_url, location.strip())
                        except ValueError as exc:
                            raise blocked_exc_cls(f"Invalid redirect URL: {exc}") from exc
                        if not _same_origin(next_url, cur_url):
                            cur_headers.pop("If-None-Match", None)
                            cur_headers.pop("If-Modified-Since", None)
                        cur_url = next_url
                        continue
                    content_enc = str(fb_resp.headers.get("content-encoding") or "").strip().lower()
                    if content_enc not in ("", "identity"):
                        raise ValueError(f"Unsupported content-encoding: {content_enc[:32]}")
                    cl_hdr = str(fb_resp.headers.get("content-length") or "").strip()
                    if cl_hdr.isascii() and cl_hdr.isdigit() and (len(cl_hdr) > 15 or int(cl_hdr) > max_bytes):
                        raise too_large_exc_cls()
                    fb_chunks: list[bytes] = []
                    fb_tot = 0
                    for ch in fb_resp.iter_content(chunk_size=16384):
                        if time.monotonic() >= redirect_deadline:
                            raise TimeoutError("Scrape redirect deadline exceeded")
                        fb_tot += len(ch)
                        if fb_tot > max_bytes:
                            raise too_large_exc_cls()
                        fb_chunks.append(ch)
                    return fb_resp.status_code, fb_resp.headers, b"".join(fb_chunks), fb_safe_url
                except blocked_exc_cls, too_large_exc_cls, TimeoutError:
                    raise
                except (CffiRequestException, OSError, ValueError) as cexc:
                    logger.debug("curl_cffi scrape fallback failed for %s: %s", fb_safe_url[:120], cexc)
                    return None
                finally:
                    if fb_resp is not None:
                        with contextlib.suppress(Exception):
                            fb_resp.close()
                    if fb_sess is not None:
                        with contextlib.suppress(Exception):
                            fb_sess.close()

        cur_etag = etag
        cur_last_modified = last_modified
        _retried_429 = False
        redirects_used = 0
        max_redirects = 5
        final_url = clean_url
        while True:
            remaining_s = redirect_deadline - time.monotonic()
            if remaining_s <= 0:
                raise TimeoutError("Scrape redirect deadline exceeded")
            hop_timeout = httpx_mod.Timeout(
                remaining_s,
                connect=min(remaining_s, 5.0),
                read=remaining_s,
                write=min(remaining_s, 5.0),
            )
            cur_parsed = _parse_url(current_url)
            if (cur_parsed.scheme or "").lower() not in ("http", "https"):
                raise blocked_exc_cls(f"Blocked invalid scheme during redirect: {cur_parsed.scheme}")
            safe_ips, original_host, port, safe_url = _resolve_safe_ip(current_url)
            final_url = safe_url
            headers = dict(base_headers)
            if cur_etag:
                headers["If-None-Match"] = cur_etag
            if cur_last_modified:
                headers["If-Modified-Since"] = cur_last_modified
            need_cffi_fb = False
            fb_orig_status = 0
            fb_retry_wait: float | None = None
            with (
                webapp_mod.pinned_dns(original_host, safe_ips, port),
                active_client.stream("GET", safe_url, headers=headers, timeout=hop_timeout) as response,
            ):
                if response.status_code == 304:
                    return {"url": clean_url, "content": "", "not_modified": True}
                if response.status_code in (301, 302, 303, 307, 308):
                    if redirects_used >= max_redirects:
                        raise RuntimeError("Too many redirects")
                    redirects_used += 1
                    location = response.headers.get("location")
                    if not location or not location.strip():
                        raise RuntimeError(f"Redirect without Location header (status {response.status_code})")
                    try:
                        next_url = urllib.parse.urljoin(safe_url, location.strip())
                    except ValueError as exc:
                        return {
                            "url": clean_url,
                            "content": "",
                            "error": f"リダイレクト先URLが不正です: {exc}",
                            "error_code": "blocked",
                        }
                    # Strip conditional cache headers on cross-origin or unparseable-origin redirects.
                    if not _same_origin(next_url, current_url):
                        cur_etag = ""
                        cur_last_modified = ""
                    current_url = next_url
                    continue
                if response.status_code in (403, 405, 429, 500, 502, 503, 504):
                    need_cffi_fb = True
                    fb_orig_status = response.status_code
                    if response.status_code in (429, 503) and not _retried_429:
                        ra_sec = _parse_retry_after_seconds(response.headers.get("retry-after"))
                        rem_s = redirect_deadline - time.monotonic()
                        if ra_sec is not None and ra_sec <= 2.5 and rem_s > ra_sec + 1.0:
                            fb_retry_wait = max(0.25, ra_sec)
                else:
                    response.raise_for_status()
                    read_budget = max(0.1, redirect_deadline - time.monotonic())
                    resp_headers = getattr(response, "headers", {}) or {}
                    resp_content_type = str(resp_headers.get("content-type") or "").lower()
                    resp_etag = str(resp_headers.get("etag") or "")
                    resp_last_modified = str(resp_headers.get("last-modified") or "")
                    resp_enc_hint = str(resp_headers.get("content-encoding") or "").strip().lower()
                    is_pdf_hint = (
                        "application/pdf" in resp_content_type
                        or "application/x-pdf" in resp_content_type
                        or "application/octet-stream" in resp_content_type
                        or current_url.split("?", 1)[0].split("#", 1)[0].lower().endswith(".pdf")
                    )
                    if (is_pdf_hint or resp_enc_hint not in ("", "identity")) and (
                        hasattr(response, "iter_raw") or hasattr(response, "iter_bytes")
                    ):
                        raw_bytes_payload = _read_stream_bytes_bounded(response, min(read_budget, 15.0))
                        if not content_extractor.is_pdf_payload(raw_bytes_payload, resp_content_type, current_url):
                            resp_charset = getattr(response, "encoding", None) or "utf-8"
                            try:
                                downloaded = raw_bytes_payload.decode(resp_charset, errors="replace")
                            except LookupError, ValueError:
                                downloaded = raw_bytes_payload.decode("utf-8", errors="replace")
                            raw_bytes_payload = None
                    else:
                        downloaded = webapp_mod._read_scrape_response(response, max_duration=min(read_budget, 15.0))
                    break
            if need_cffi_fb:
                if fb_retry_wait is None:
                    fb = _fetch_via_curl_cffi(current_url, headers, max_redirects - redirects_used)
                    if fb is not None:
                        fb_status, fb_headers, fb_body, fb_url = fb
                        if fb_status == 304:
                            return {"url": clean_url, "content": "", "not_modified": True}
                        if 200 <= fb_status < 300:
                            resp_headers = fb_headers or {}
                            resp_content_type = str(resp_headers.get("content-type") or "").lower()
                            resp_etag = str(resp_headers.get("etag") or "")
                            resp_last_modified = str(resp_headers.get("last-modified") or "")
                            resp_enc_hint = ""
                            final_url = fb_url
                            if content_extractor.is_pdf_payload(fb_body, resp_content_type, fb_url):
                                raw_bytes_payload = fb_body
                            else:
                                m_charset = re.search(r"""charset=["']?([A-Za-z0-9_.-]+)""", resp_content_type)
                                fb_charset = m_charset.group(1) if m_charset else "utf-8"
                                try:
                                    downloaded = fb_body.decode(fb_charset, errors="replace")
                                except LookupError, ValueError:
                                    downloaded = fb_body.decode("utf-8", errors="replace")
                            break
                        logger.warning("Direct scrape HTTP %s for %s", fb_status, clean_url[:120])
                        return {
                            "url": clean_url,
                            "content": "",
                            "error_code": "fetch_error",
                            "status_code": fb_status,
                            "error": f"取得失敗: HTTP {fb_status} (サイト側のアクセス制限または一時エラー)。",
                        }
                if fb_retry_wait is not None:
                    _retried_429 = True
                    time.sleep(fb_retry_wait)
                    continue
                logger.warning("Direct scrape HTTP %s for %s", fb_orig_status, clean_url[:120])
                return {
                    "url": clean_url,
                    "content": "",
                    "error_code": "fetch_error",
                    "status_code": fb_orig_status,
                    "error": f"取得失敗: HTTP {fb_orig_status} (サイト側のアクセス制限または一時エラー)。",
                }

        if raw_bytes_payload is not None:
            pdf_text = content_extractor.extract_pdf_text(raw_bytes_payload, max_chars=max(50000, eff_max_length))
            if not pdf_text:
                return {
                    "url": clean_url,
                    "final_url": final_url,
                    "content": "",
                    "error": "PDFからテキストを抽出できませんでした。",
                }
            orig_len = len(pdf_text)
            is_truncated = orig_len > eff_max_length
            final_pdf = pdf_text[:eff_max_length] if is_truncated else pdf_text
            return {
                "url": clean_url,
                "final_url": final_url,
                "content": final_pdf,
                "markdown": final_pdf,
                "raw_html": "",
                "content_type": "pdf",
                "etag": resp_etag,
                "last_modified": resp_last_modified,
                "is_truncated": is_truncated,
                "original_length": orig_len,
            }

        content_text = None
        md_text = None
        if downloaded and hasattr(webapp_mod, "trafilatura"):
            try:
                if output_format == "markdown":
                    try:
                        md_text = webapp_mod.trafilatura.extract(
                            downloaded,
                            output_format="markdown",
                            include_comments=False,
                            include_tables=True,
                            include_links=True,
                        )
                    except TypeError:
                        md_text = webapp_mod.trafilatura.extract(
                            downloaded,
                            include_comments=False,
                            include_tables=True,
                        )
                    content_text = md_text
                else:
                    content_text = webapp_mod.trafilatura.extract(
                        downloaded,
                        include_comments=False,
                        include_tables=True,
                    )
            except ValueError, RuntimeError, TypeError, AttributeError:
                content_text = None

        spa_rem = redirect_deadline - time.monotonic()
        if downloaded and spa_rem > 0 and content_extractor.looks_like_spa_shell(downloaded, content_text or ""):
            rendered = content_extractor.render_js_page_if_needed(final_url, timeout_sec=min(8.0, spa_rem))
            if rendered:
                downloaded = rendered
                parsed_rendered = content_extractor.extract_html_content(
                    rendered,
                    url=final_url,
                    output_format=output_format,
                    include_links=True,
                    include_images=include_images,
                )
                content_text = parsed_rendered.get("content") or content_text
                md_text = parsed_rendered.get("markdown") or md_text

        assets = (
            content_extractor.extract_links_and_assets(downloaded, base_url=final_url)
            if downloaded and (include_assets or include_images)
            else {"links": [], "images": [], "favicon": ""}
        )

        if (not content_text or (len(content_text) < 200 and output_format == "markdown")) and downloaded:
            md_fallback = content_extractor.html_to_markdown_fallback(
                downloaded, base_url=final_url, include_links=True
            )
            if md_fallback and (not content_text or len(md_fallback) > len(content_text) * 1.5):
                md_text = md_fallback
                content_text = (
                    content_extractor.markdown_to_plain_text(md_fallback) if output_format == "text" else md_fallback
                )

        if not content_text and downloaded:
            sample_html = downloaded[:1_000_000]
            raw_text = _strip_html_to_text(sample_html)
            if raw_text:
                content_text = raw_text[: max(5000, eff_max_length)]

        if not content_text:
            return {
                "url": clean_url,
                "final_url": final_url,
                "content": "",
                "error_code": "extract_error",
                "error": "本文テキストを抽出できませんでした。",
            }

        orig_len = len(content_text)
        is_truncated = orig_len > eff_max_length
        if is_truncated:
            content_text = content_text[:eff_max_length]
        final_md = md_text or content_text
        if len(final_md) > eff_max_length:
            final_md = final_md[:eff_max_length]

        retained_html = downloaded[:1_500_000] if include_raw_html else ""
        return {
            "url": clean_url,
            "final_url": final_url,
            "content": content_text,
            "markdown": final_md,
            "raw_html": retained_html,
            "images": assets.get("images", []) if include_images else [],
            "favicon": assets.get("favicon", ""),
            "links": assets.get("links", []) if include_assets else [],
            "etag": resp_etag,
            "last_modified": resp_last_modified,
            "content_type": "html",
            "is_truncated": is_truncated,
            "original_length": orig_len,
        }
    except too_large_exc_cls:
        return {
            "url": clean_url,
            "content": "",
            "error_code": "too_large",
            "error": "レスポンスサイズが上限を超えています。",
        }
    except blocked_exc_cls as exc:
        return {
            "url": clean_url,
            "content": "",
            "error": f"スクレイピング拒否: {str(exc)[:120]}",
            "error_code": "blocked",
        }
    except TimeoutError:
        logger.warning("Direct scrape timed out for %s", clean_url[:120])
        return {
            "url": clean_url,
            "content": "",
            "error_code": "fetch_error",
            "error": "取得失敗: タイムアウトしました (deadline exceeded)。",
        }
    except Exception as exc:  # noqa: BLE001
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        status_suffix = f" HTTP {status_code}" if isinstance(status_code, int) else ""
        logger.warning("Direct scrape failed for %s (%s%s)", clean_url[:120], type(exc).__name__, status_suffix)
        return {
            "url": clean_url,
            "content": "",
            "error_code": "fetch_error",
            **({"status_code": status_code} if isinstance(status_code, int) else {}),
            "error": "取得失敗: リモートページの取得中にエラーが発生しました。",
        }


def _parse_valid_port(raw_port: str) -> int | None:
    """Parse an ASCII TCP port string within 1..65535 without Overflow or digit-length DoS."""
    clean = (raw_port or "").strip()
    if clean.isascii() and clean.isdigit() and len(clean) <= 5:
        port_num = int(clean)
        if 1 <= port_num <= 65535:
            return port_num
    return None


def _sanitize_local_base_url(base_url: str | None) -> str | None:
    """Restrict user-supplied base_url to local SearXNG URLs to prevent SSRF via HTTP fallback."""
    if not isinstance(base_url, str):
        return None
    base_clean = base_url.strip().rstrip("/")
    if not base_clean:
        return None
    configured = (os.environ.get("SEARXNG_BASE_URL") or "").strip().rstrip("/")
    port_raw = (os.environ.get("SEARXNG_PORT") or "").strip()
    allowed = {"http://127.0.0.1:8888", "http://localhost:8888"}
    cfg_port = _parse_valid_port(port_raw)
    if cfg_port is not None:
        allowed.add(f"http://127.0.0.1:{cfg_port}")
        allowed.add(f"http://localhost:{cfg_port}")
    if configured:
        allowed.add(configured)
    client_base = searxng_client.get_base_url()
    if client_base:
        allowed.add(client_base.rstrip("/"))
    return base_clean if base_clean in allowed else None


def _clone_preferences(prefs: Any) -> Any:
    """Create an isolated shallow-plus-nested copy of a SearXNG Preferences instance."""
    clone_errors = (copy.Error, TypeError, AttributeError, ValueError, RuntimeError)
    try:
        prefs_copy = copy.copy(prefs)
    except clone_errors as exc:
        logger.warning("Failed to clone Preferences instance; falling back to original: %s", exc)
        return prefs
    if hasattr(prefs, "engines"):
        try:
            eng_copy = copy.copy(prefs.engines)
            for attr in ("choices", "default_choices", "enabled_list", "disabled_list"):
                if hasattr(prefs.engines, attr):
                    val = getattr(prefs.engines, attr)
                    try:
                        setattr(eng_copy, attr, copy.deepcopy(val))
                    except clone_errors as exc:
                        logger.warning("Failed to deepcopy Preferences.engines.%s: %s", attr, exc)
            prefs_copy.engines = eng_copy
        except clone_errors as exc:
            logger.warning("Failed to clone Preferences.engines: %s", exc)
    if hasattr(prefs, "key_value_settings") and isinstance(prefs.key_value_settings, dict):
        kv_copy: dict[Any, Any] = {}
        for k_set, v_set in prefs.key_value_settings.items():
            try:
                kv_copy[k_set] = copy.deepcopy(v_set)
            except clone_errors:
                try:
                    s_copy = copy.copy(v_set)
                    for s_attr in ("value", "choices", "default_choices"):
                        if hasattr(v_set, s_attr):
                            with contextlib.suppress(*clone_errors):
                                setattr(s_copy, s_attr, copy.deepcopy(getattr(v_set, s_attr)))
                    kv_copy[k_set] = s_copy
                except clone_errors as exc:
                    logger.warning("Failed to clone Preferences.key_value_settings[%r]: %s", k_set, exc)
                    kv_copy[k_set] = v_set
        prefs_copy.key_value_settings = kv_copy
    return prefs_copy


def _capture_request_snapshot(webapp_mod: Any) -> dict[str, Any] | None:
    """Capture active Flask request state synchronously before spawning worker threads."""
    if webapp_mod is None:
        return None
    try:
        from flask import current_app, has_request_context, request

        if not has_request_context():
            return None
        sxng_req = getattr(webapp_mod, "sxng_request", None)
        prefs = getattr(sxng_req, "preferences", None)
        if prefs is None:
            return None
        app_obj = getattr(webapp_mod, "app", None)
        if app_obj is None or not hasattr(app_obj, "request_context"):
            curr_getter = getattr(current_app, "_get_current_object", None)
            app_obj = curr_getter() if callable(curr_getter) else current_app
        safe_env: dict[str, Any] = {}
        for k, v in request.environ.items():
            if k.startswith(("HTTP_", "SERVER_", "wsgi.url_scheme")) or k in (
                "REQUEST_METHOD",
                "PATH_INFO",
                "QUERY_STRING",
                "REMOTE_ADDR",
                "CONTENT_TYPE",
                "SCRIPT_NAME",
            ):
                safe_env[k] = v
        safe_env["REQUEST_METHOD"] = "GET"
        safe_env["wsgi.version"] = (1, 0)
        safe_env["wsgi.url_scheme"] = request.environ.get("wsgi.url_scheme", "http")
        safe_env["wsgi.errors"] = sys.stderr
        safe_env["wsgi.multithread"] = True
        safe_env["wsgi.multiprocess"] = False
        safe_env["wsgi.run_once"] = False
        prefs_copy = _clone_preferences(prefs)
        return {
            "app": app_obj,
            "environ": safe_env,
            "preferences": prefs_copy,
            "user_plugins": list(getattr(sxng_req, "user_plugins", []) or []),
            "errors": [],
            "start_time": _monotonic_timer(),
        }
    except RuntimeError, ImportError, AttributeError:
        return None


_INFLIGHT_SEARCH_LOCK = threading.Lock()
_INFLIGHT_SEARCHES: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
_INFLIGHT_SEARCH_MAX = 128
_KANA_RE = re.compile(r"[\u3040-\u30ff]")


def _has_accept_language(req_obj: Any) -> bool:
    hdrs = getattr(req_obj, "headers", None)
    if hdrs is None:
        return False
    with contextlib.suppress(Exception):
        return bool((hdrs.get("Accept-Language") or "").strip())
    return False


def _extract_unresponsive_engines(raw: Any) -> list[list[str]]:
    if not raw or not isinstance(raw, (list, tuple, set)):
        return []
    out: list[list[str]] = []
    for entry in raw:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            out.append([str(entry[0]), str(entry[1])])
        elif entry:
            out.append([str(entry), "error"])
    return sorted(out, key=lambda pair: pair[0])


def _extract_engines_used(results: list[Any]) -> list[str]:
    names: set[str] = set()
    for row in results:
        if not isinstance(row, dict):
            continue
        engs = row.get("engines")
        if isinstance(engs, (list, tuple, set)):
            for e in engs:
                es = str(e or "").strip()
                if es:
                    names.add(es)
        for key in ("source", "engine"):
            raw = str(row.get(key) or "").strip()
            if raw:
                for part in raw.split(","):
                    ps = part.strip()
                    if ps:
                        names.add(ps)
    return sorted(names)


def _search_in_process(
    webapp_mod: Any,
    query: str,
    count: int = 5,
    categories: str = "",
    engines: str = "",
    time_range: str = "",
    pageno: int = 1,
    base_url: str | None = None,
    timeout: float | None = None,
    request_snapshot: dict[str, Any] | None = None,
    no_fallback: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Execute SearXNG meta-search in-process when running inside webapp.py, or fallback to HTTP client."""
    clean_query = (query or "").strip()
    if not clean_query:
        return {
            "query": "",
            "results": [],
            "error": "検索クエリが空です。検索したいキーワードを指定してください。",
        }

    count_int = _parse_int(count, default=5, minimum=1, maximum=50)
    page_int = _parse_int(pageno, default=1, minimum=1, maximum=100)

    base_url = _sanitize_local_base_url(base_url)

    def _run_with_resolved_req(sxng_req: Any, prefs: Any, plugins: list[Any]) -> dict[str, Any]:
        def _run_form(form_dict: dict[str, str]) -> dict[str, Any]:
            sq, _, _, _, _ = webapp_mod.get_search_query_from_webapp(prefs, form_dict)
            if (
                not form_dict.get("language")
                and getattr(sq, "lang", "all") == "all"
                and ":all" not in clean_query.lower()
                and _KANA_RE.search(clean_query)
                and not _has_accept_language(sxng_req)
            ):
                with contextlib.suppress(Exception):
                    lang_form = dict(form_dict)
                    lang_form["language"] = "ja-JP"
                    sq, _, _, _, _ = webapp_mod.get_search_query_from_webapp(prefs, lang_form)
            if (
                not no_fallback
                and not getattr(sq, "engineref_list", None)
                and ("categories" in form_dict or "engines" in form_dict)
            ):
                fallback_form = {"q": clean_query}
                if time_range.strip():
                    fallback_form["time_range"] = time_range.strip()
                if page_int > 1:
                    fallback_form["pageno"] = str(page_int)
                sq, _, _, _, _ = webapp_mod.get_search_query_from_webapp(prefs, fallback_form)
            search_obj = webapp_mod.searx.search.SearchWithPlugins(sq, sxng_req, plugins)
            rc = search_obj.search()
            lite_raw = webapp_mod.webutils.get_json_lite_response(sq, rc)
            return json.loads(lite_raw)

        def _execute_uncached() -> dict[str, Any]:
            form: dict[str, str] = {"q": clean_query}
            if categories.strip():
                form["categories"] = categories.strip()
            if engines.strip():
                form["engines"] = engines.strip()
            if time_range.strip():
                form["time_range"] = time_range.strip()
            if page_int > 1:
                form["pageno"] = str(page_int)

            data = _run_form(form)
            results = data.get("results", [])

            # If specialized engine routing returned 0 results, retry once with user's default enabled engines
            # (Only when engines were explicitly specified without categories, never override a specific user category
            # or explicit no_fallback probes such as the Settings engine ping button)
            if not results and engines.strip() and not categories.strip() and not no_fallback:
                fallback_form = {"q": clean_query}
                if time_range.strip():
                    fallback_form["time_range"] = time_range.strip()
                if page_int > 1:
                    fallback_form["pageno"] = str(page_int)
                data = _run_form(fallback_form)
                results = data.get("results", [])

            if count_int and len(results) > count_int:
                results = results[:count_int]

            out: dict[str, Any] = {
                "query": clean_query,
                "results": results,
                "page": page_int,
                "answers": data.get("answers", []),
                "infoboxes": data.get("infoboxes", []),
                "suggestions": data.get("suggestions", []),
            }
            unresp = _extract_unresponsive_engines(data.get("unresponsive_engines"))
            if unresp:
                out["unresponsive_engines"] = unresp
            timings = data.get("timings")
            if timings is not None:
                out["timings"] = timings
            engs_used = _extract_engines_used(results)
            if engs_used:
                out["engines_used"] = engs_used
            return out

        active_cache: retrieval_cache.RetrievalCache | None = None
        cache_key = ""
        if use_cache and not no_fallback and webapp_mod is not None and hasattr(webapp_mod, "app"):
            with contextlib.suppress(Exception):
                cand_cache = retrieval_cache.get_server_cache()
                if cand_cache is not None and cand_cache.enabled:
                    active_cache = cand_cache
                    pref_lang = ""
                    pref_ss = ""
                    ext_tags: list[str] = []
                    with contextlib.suppress(Exception):
                        pref_lang = str(prefs.get_value("language") or "")
                    with contextlib.suppress(Exception):
                        pref_ss = str(prefs.get_value("safesearch"))
                    with contextlib.suppress(Exception):
                        hdrs = getattr(sxng_req, "headers", None)
                        accept_lang = (hdrs.get("Accept-Language") or "").strip() if hdrs is not None else ""
                        if accept_lang:
                            pref_lang = f"{pref_lang}|{accept_lang}"
                    with contextlib.suppress(Exception):
                        eng_prefs = getattr(prefs, "engines", None)
                        if eng_prefs is not None:
                            dis = sorted(str(e) for e in (getattr(eng_prefs, "disabled", None) or ()))
                            en = sorted(str(e) for e in (getattr(eng_prefs, "enabled", None) or ()))
                            if dis or en:
                                ext_tags.append(f"pref:{','.join(en)}|{','.join(dis)}")
                    cache_key = retrieval_cache.RetrievalCache.build_search_key(
                        clean_query,
                        categories=categories,
                        engines=engines,
                        time_range=time_range,
                        pageno=page_int,
                        count=count_int,
                        safesearch=pref_ss,
                        language=pref_lang,
                        base_url=base_url or "",
                        ext_providers=ext_tags,
                    )

        if active_cache is not None and cache_key:
            cached = active_cache.get_search(cache_key)
            if cached is not None:
                return copy.deepcopy(cached)

        if not cache_key:
            return _execute_uncached()

        is_leader = False
        event: threading.Event | None = None
        holder: dict[str, Any] | None = None
        with _INFLIGHT_SEARCH_LOCK:
            existing = _INFLIGHT_SEARCHES.get(cache_key)
            if existing is not None:
                event, holder = existing
            elif len(_INFLIGHT_SEARCHES) < _INFLIGHT_SEARCH_MAX:
                event = threading.Event()
                holder = {}
                _INFLIGHT_SEARCHES[cache_key] = (event, holder)
                is_leader = True

        if not is_leader and event is not None and holder is not None:
            wait_s = 15.0
            if (
                isinstance(timeout, (int, float))
                and not isinstance(timeout, bool)
                and math.isfinite(timeout)
                and timeout > 0
            ):
                wait_s = max(0.5, min(30.0, float(timeout)))
            if event.wait(timeout=wait_s) and "result" in holder:
                return copy.deepcopy(holder["result"])
            return _execute_uncached()

        try:
            res = _execute_uncached()
            if active_cache is not None:
                if (
                    res.get("results")
                    and not res.get("error")
                    and not res.get("partial")
                    and not res.get("unresponsive_engines")
                ):
                    active_cache.put_search(cache_key, clean_query, res)
                elif not res.get("results"):
                    stale = active_cache.get_search(cache_key, allow_stale=True)
                    if stale is not None and stale.get("results"):
                        stale_copy = copy.deepcopy(stale)
                        stale_copy["partial"] = True
                        warnings = list(stale_copy.get("warnings") or [])
                        warnings.append("上流エンジンから結果を取得できなかったためキャッシュを返しています")
                        stale_copy["warnings"] = warnings
                        if res.get("unresponsive_engines"):
                            stale_copy["unresponsive_engines"] = res["unresponsive_engines"]
                        res = stale_copy
            if holder is not None:
                holder["result"] = copy.deepcopy(res)
            return res
        except Exception as exc:
            if active_cache is not None:
                stale = active_cache.get_search(cache_key, allow_stale=True)
                if stale is not None and stale.get("results"):
                    stale_copy = copy.deepcopy(stale)
                    stale_copy["partial"] = True
                    warnings = list(stale_copy.get("warnings") or [])
                    warnings.append("上流エンジンエラーのためキャッシュを返しています")
                    stale_copy["warnings"] = warnings
                    if holder is not None:
                        holder["result"] = copy.deepcopy(stale_copy)
                    return stale_copy
            if holder is not None:
                holder["error"] = exc
            raise
        finally:
            if is_leader and event is not None:
                with _INFLIGHT_SEARCH_LOCK:
                    _INFLIGHT_SEARCHES.pop(cache_key, None)
                event.set()

    if webapp_mod is not None:
        try:
            in_ctx = False
            with contextlib.suppress(RuntimeError, ImportError):
                from flask import has_request_context

                in_ctx = has_request_context()

            if not in_ctx and request_snapshot is not None:
                app_obj = request_snapshot.get("app")
                base_env = request_snapshot.get("environ")
                snap_prefs = request_snapshot.get("preferences")
                snap_plugins = list(request_snapshot.get("user_plugins") or [])
                if app_obj is not None and isinstance(base_env, dict) and snap_prefs is not None:
                    env_copy = dict(base_env)
                    env_copy["wsgi.input"] = io.BytesIO(b"")
                    with app_obj.request_context(env_copy):
                        sxng_req = getattr(webapp_mod, "sxng_request", None)
                        worker_prefs = _clone_preferences(snap_prefs)
                        if sxng_req is not None:
                            with contextlib.suppress(AttributeError, RuntimeError):
                                sxng_req.preferences = worker_prefs
                                sxng_req.user_plugins = snap_plugins
                                sxng_req.errors = list(request_snapshot.get("errors") or [])
                                sxng_req.start_time = request_snapshot.get("start_time", _monotonic_timer())
                            return _run_with_resolved_req(sxng_req, worker_prefs, snap_plugins)

            sxng_req = getattr(webapp_mod, "sxng_request", None)
            prefs = (
                request_snapshot.get("preferences")
                if request_snapshot is not None
                else getattr(sxng_req, "preferences", None)
            )
            if prefs is not None:
                plugins = (
                    list(request_snapshot.get("user_plugins") or [])
                    if request_snapshot is not None
                    else list(getattr(sxng_req, "user_plugins", []) or [])
                )
                return _run_with_resolved_req(sxng_req, prefs, plugins)
        except Exception as exc:  # noqa: BLE001
            # Fall back to HTTP client if outside request context or any internal
            # mismatch. Log the failure so real bugs in the in-process path are
            # visible instead of silently doubling latency via the HTTP fallback.
            logger.warning("in-process search failed, falling back to HTTP client: %s", exc)

    return searxng_client.search(
        query=clean_query,
        count=count_int,
        categories=categories,
        engines=engines,
        time_range=time_range,
        pageno=page_int,
        base_url=base_url,
        timeout=timeout,
    )


def execute_server_deep_search(
    query: str,
    webapp_mod: Any = None,
    search_depth: str = "advanced",
    max_results: int = 5,
    include_highlights: bool = True,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    categories: str = "",
    engines: str = "",
    time_range: str = "",
    max_tokens: int = 3000,
    mode: str = "auto",
    focus_query: str = "",
    max_scrape_length: int = 8000,
    pageno: int = 1,
    base_url: str | None = None,
    timeout: float | None = None,
    no_fallback: bool = False,
) -> dict[str, Any]:
    """Run the unified Search & Scrape pipeline in-process with token & timing telemetry."""
    norm_mode = (
        mode.strip().lower() if isinstance(mode, str) else str(mode).strip().lower() if mode is not None else ""
    ) or "auto"
    depth = (
        search_depth.strip().lower()
        if isinstance(search_depth, str)
        else str(search_depth).strip().lower()
        if search_depth is not None
        else ""
    ) or "advanced"
    if depth not in ("basic", "advanced", "code", "fast", "balanced"):
        depth = "advanced"

    max_res = _parse_int(max_results, default=5, minimum=1, maximum=50)
    max_tok = _parse_int(max_tokens, default=3000, minimum=500, maximum=20000)
    page_num = _parse_int(pageno, default=1, minimum=1, maximum=100)
    safe_base_url = _sanitize_local_base_url(base_url)
    req_snapshot = _capture_request_snapshot(webapp_mod)

    def _s_func(
        query: str,
        count: int = 15,
        categories: str = "",
        engines: str = "",
        time_range: str = "",
        pageno: int = 1,
        base_url: str | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        eff_page = pageno if pageno > 1 else page_num
        return _search_in_process(
            webapp_mod=webapp_mod,
            query=query,
            count=count,
            categories=categories,
            engines=engines,
            time_range=time_range,
            pageno=eff_page,
            base_url=base_url,
            timeout=timeout,
            request_snapshot=req_snapshot,
            no_fallback=no_fallback,
        )

    def _sc_func(
        url: str,
        max_length: int = 12000,
        base_url: str | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        _ = base_url
        return _scrape_url_direct(
            webapp_mod=webapp_mod,
            url=url,
            max_length=max_length,
            timeout=timeout,
            include_raw_html=False,
            include_assets=False,
        )

    res = agentic_search.execute_unified_search(
        query=query,
        search_func=_s_func,
        scrape_func=_sc_func,
        mode=norm_mode,
        search_depth=depth,
        max_results=max_res,
        include_highlights=include_highlights,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        categories=categories,
        engines=engines,
        time_range=time_range,
        focus_query=focus_query,
        max_tokens=max_tok,
        max_scrape_length=max_scrape_length,
        pageno=page_num,
        base_url=safe_base_url,
        timeout=timeout,
    )
    res["page"] = page_num
    return res


def execute_server_retrieval_search(
    query: str,
    webapp_mod: Any = None,
    mode: str = "balanced",
    count: int = 5,
    categories: str = "",
    engines: str = "",
    time_range: str = "",
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    pageno: int = 1,
    base_url: str | None = None,
    timeout: float | None = None,
    topic: str = "",
    category: str = "",
    country: str = "",
    start_date: str | None = None,
    end_date: str | None = None,
    chunks_per_source: int | None = None,
    max_tokens: int | None = None,
    include_raw_content: bool = False,
    include_images: bool = False,
    include_favicon: bool = False,
    include_answer: bool = False,
    livecrawl: str = "preferred",
    max_age_hours: float | None = None,
    use_cache: bool | None = None,
    no_fallback: bool = False,
) -> dict[str, Any]:
    """Execute high-quality retrieval pipeline in-process, returning GenAI Structured Schema dict."""
    t0 = time.monotonic()
    count_int = _parse_int(count, default=5, minimum=1, maximum=50)
    page_num = _parse_int(pageno, default=1, minimum=1, maximum=100)
    safe_base_url = _sanitize_local_base_url(base_url)
    req_snapshot = _capture_request_snapshot(webapp_mod)

    def _s_func(
        query: str,
        count: int = 15,
        categories: str = "",
        engines: str = "",
        time_range: str = "",
        pageno: int = 1,
        base_url: str | None = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        eff_page = pageno if pageno > 1 else page_num
        return _search_in_process(
            webapp_mod=webapp_mod,
            query=query,
            count=count,
            categories=categories,
            engines=engines,
            time_range=time_range,
            pageno=eff_page,
            base_url=base_url,
            timeout=timeout,
            request_snapshot=req_snapshot,
            no_fallback=no_fallback,
            use_cache=False,
        )

    def _sc_func(
        url: str,
        max_length: int = 12000,
        base_url: str | None = None,
        timeout: float = 6.0,
        etag: str = "",
        last_modified: str = "",
        output_format: str = "markdown",
        include_images: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        _ = base_url
        return _scrape_url_direct(
            webapp_mod=webapp_mod,
            url=url,
            max_length=max_length,
            timeout=timeout,
            etag=etag,
            last_modified=last_modified,
            output_format=output_format,
            include_images=include_images,
        )

    cache_enabled = use_cache if use_cache is not None else (webapp_mod is not None and hasattr(webapp_mod, "app"))
    active_cache = retrieval_cache.get_server_cache() if cache_enabled else None

    svc = retrieval_service.get_retrieval_service(search_func=_s_func, scrape_func=_sc_func, cache=active_cache)
    resp = svc.search(
        query=query,
        mode=mode,
        count=count_int,
        categories=categories,
        engines=engines,
        time_range=time_range,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        pageno=page_num,
        base_url=safe_base_url,
        timeout=timeout,
        topic=topic,
        category=category,
        country=country,
        start_date=start_date,
        end_date=end_date,
        chunks_per_source=chunks_per_source,
        max_tokens=max_tokens,
        include_raw_content=include_raw_content,
        include_images=include_images,
        include_favicon=include_favicon,
        livecrawl=livecrawl,
        max_age_hours=max_age_hours,
    )
    data = resp.to_dict()
    data["markdown"] = resp.to_markdown()
    data["page"] = page_num
    data["cache_hit"] = resp.cache_hit
    if include_answer and resp.results:
        if timeout is not None:
            rem_timeout = _parse_float(timeout, 10.0, 0.5, 120.0) - (time.monotonic() - t0)
            ans_timeout = 0.0 if rem_timeout <= 0.05 else min(10.0, max(0.1, rem_timeout))
        else:
            ans_timeout = 10.0
        if ans_timeout > 0.0:
            try:
                completed, ans_errors, ans_timed_out = callable_compat.run_daemon_tasks(
                    [
                        (
                            "answer",
                            lambda: llm_layer.OptionalLLMLayer().synthesize_answer(
                                query, resp.results, depth="basic", timeout=ans_timeout
                            ),
                        )
                    ],
                    timeout=ans_timeout,
                    max_workers=1,
                )
                if ans_errors:
                    logger.debug("include_answer synthesis failed: %s", ans_errors[0][1])
                elif ans_timed_out:
                    logger.debug("include_answer synthesis timed out after %.1fs", ans_timeout)
                synth = completed[0][1] if completed else None
                if isinstance(synth, dict) and synth.get("answer"):
                    data["answer"] = synth["answer"]
                    data["answer_mode"] = synth.get("answer_mode", "extractive")
                    data["citations"] = synth.get("citations", [])
            except Exception as exc:  # noqa: BLE001
                logger.debug("include_answer synthesis skipped due to error: %s", exc)
    return data


def execute_scrape_analyze(
    url: str,
    query: str = "",
    max_length: int = 8000,
    webapp_mod: Any = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Scrape a URL, estimate tokens, and optionally extract BM25 highlights matching a focus query."""
    max_len = _parse_int(max_length, default=8000, minimum=500, maximum=50000)

    def _sc_func(
        target_url: str,
        max_length: int = 8000,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        return _scrape_url_direct(
            webapp_mod,
            target_url,
            max_length=max_length,
            timeout=timeout,
            include_raw_html=False,
            include_assets=False,
        )

    return agentic_search.execute_scrape_pipeline(
        url=url,
        scrape_func=_sc_func,
        focus_query=query,
        max_length=max_len,
        timeout=timeout,
    )


def _validate_ai_info_host_url(raw_host_url: Any) -> str:
    """Strictly validate host_url before embedding into JSON configs or shell snippets."""
    default_url = "http://127.0.0.1:8888"
    if not isinstance(raw_host_url, str):
        return default_url
    cand = raw_host_url.strip().rstrip("/")
    if not cand or any(ch in cand for ch in ("\r", "\n", "\t", " ", "'", '"', "`", "$", ";", "&", "|", "<", ">", "\\")):
        return default_url
    if url_normalizer.contains_forbidden_url_chars(cand):
        return default_url
    try:
        parsed = urllib.parse.urlsplit(cand)
        if (parsed.scheme or "").lower() not in ("http", "https"):
            return default_url
        if not parsed.hostname or parsed.username or parsed.password or "@" in (parsed.netloc or ""):
            return default_url
        if parsed.query or parsed.fragment:
            return default_url
        port = parsed.port
        if port is not None and not (1 <= port <= 65535):
            return default_url
        host_fmt = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        hostport = f"{host_fmt}:{port}" if port is not None else host_fmt
        path = parsed.path.rstrip("/")
        if path and not re.fullmatch(r"/[A-Za-z0-9._~:/@-]*", path):
            return default_url
        return f"{parsed.scheme.lower()}://{hostport}{path}"
    except ValueError:
        return default_url


def _ps_single_quote(val: str) -> str:
    """Single-quote a literal string for PowerShell."""
    return "'" + val.replace("'", "''") + "'"


def get_ai_info(webapp_mod: Any = None, host_url: str = "http://127.0.0.1:8888") -> dict[str, Any]:
    """Return instance AI capabilities, engine statistics, and MCP/CLI configuration snippets."""
    base = _validate_ai_info_host_url(host_url)
    instance_name = "SearXNG for Windows Next"
    version_str = "Next"
    enabled_engines_count = 0

    if webapp_mod is not None:
        with contextlib.suppress(Exception):
            instance_name = webapp_mod.get_setting("general.instance_name") or instance_name
            version_str = getattr(webapp_mod, "VERSION_STRING", version_str)
            eng_dict = getattr(webapp_mod, "engines", {}) or {}
            enabled_engines_count = sum(1 for e in eng_dict.values() if not getattr(e, "disabled", False))

    mcp_py = os.path.join(REPO_ROOT, "tools", "mcp_server.py").replace("\\", "/")
    cli_py = os.path.join(REPO_ROOT, "tools", "searxng_cli.py").replace("\\", "/")
    python_exe = os.path.join(REPO_ROOT, "python", "python.exe").replace("\\", "/")
    if not os.path.exists(python_exe):
        python_exe = "python"

    cursor_mcp = json.dumps(
        {
            "mcpServers": {
                "searxng": {
                    "command": python_exe,
                    "args": [mcp_py],
                    "env": {"SEARXNG_BASE_URL": base},
                }
            }
        },
        indent=2,
        ensure_ascii=False,
    )

    opencode_mcp = json.dumps(
        {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                "searxng": {
                    "type": "local",
                    "command": [python_exe, mcp_py],
                    "environment": {"SEARXNG_BASE_URL": base},
                    "enabled": True,
                }
            },
        },
        indent=2,
        ensure_ascii=False,
    )

    sh_python = shlex.quote(python_exe)
    sh_mcp = shlex.quote(mcp_py)
    sh_cli = shlex.quote(cli_py)
    sh_deep_url = shlex.quote(f"{base}/deep_search")
    sh_ret_url = shlex.quote(f"{base}/api/retrieval")
    sh_tavily_url = shlex.quote(f"{base}/tavily/search")
    sh_exa_url = shlex.quote(f"{base}/exa/search")
    pw_deep_url = _ps_single_quote(f"{base}/deep_search?q=FastAPI+lifespan&depth=advanced&max_results=5")
    pw_ret_url = _ps_single_quote(f"{base}/api/retrieval?q=FastAPI+lifespan&mode=balanced&count=5")

    return {
        "healthy": True,
        "instance_name": instance_name,
        "version": version_str,
        "base_url": base,
        "enabled_engines_count": enabled_engines_count,
        "boost_domains_count": len(agentic_search.DEFAULT_BOOST_DOMAINS),
        "endpoints": {
            "ai_workspace": "/ai",
            "deep_search": "/deep_search",
            "retrieval": "/api/retrieval",
            "answer": "/api/answer",
            "research": "/api/research",
            "crawl": "/api/crawl",
            "map": "/api/map",
            "tavily_search": "/tavily/search",
            "tavily_extract": "/tavily/extract",
            "tavily_crawl": "/tavily/crawl",
            "tavily_map": "/tavily/map",
            "exa_search": "/exa/search",
            "exa_contents": "/exa/contents",
            "exa_find_similar": "/exa/findSimilar",
            "exa_answer": "/exa/answer",
            "exa_research": "/exa/research",
            "mcp_http": "/mcp",
            "metrics": "/metrics",
            "json_lite": "/search?format=json_lite",
            "scrape": "/scrape",
            "scrape_analyze": "/api/scrape_analyze",
            "health": "/healthz",
        },
        "snippets": {
            "claude_code": f"claude mcp add searxng -- {sh_python} {sh_mcp} --consolidated",
            "cursor_mcp": cursor_mcp,
            "opencode_json": opencode_mcp,
            "mcp_http": f"{base}/mcp",
            "cli_deep": f"{sh_python} {sh_cli} deep 'FastAPI lifespan context manager' -n 5",
            "curl_deep_md": f'curl -sG {sh_deep_url} --data-urlencode "q=FastAPI lifespan" --data-urlencode "format=markdown"',
            "curl_retrieval": f'curl -sG {sh_ret_url} --data-urlencode "q=FastAPI lifespan" --data-urlencode "mode=balanced"',
            "pwsh_deep": f"Invoke-RestMethod {pw_deep_url}",
            "pwsh_retrieval": f"Invoke-RestMethod {pw_ret_url}",
            "tavily_curl": f'curl -sX POST {sh_tavily_url} -H "Content-Type: application/json" -d \'{{"query":"FastAPI lifespan","search_depth":"advanced","include_answer":true}}\'',
            "exa_curl": f'curl -sX POST {sh_exa_url} -H "Content-Type: application/json" -d \'{{"query":"FastAPI lifespan","type":"auto","contents":{{"highlights":true}}}}\'',
        },
    }


def _engine_name_from_choice(entry: Any) -> str:
    """Reduce a SearXNG engine preference value to its base engine name.

    ``Preferences`` and the ``disabled_engines``/``enabled_engines`` cookies
    identify an engine as ``("engine", "category")`` tuples or
    ``"engine__category"`` strings. The settings dashboard keys engines by
    their plain name, so comparing the raw composite value never matches and
    every engine would be reported enabled.
    """
    if isinstance(entry, (tuple, list)):
        entry = entry[0] if entry else ""
    return str(entry or "").strip().split("__", 1)[0].strip()


def _resolve_general_defaults(webapp_mod: Any = None) -> tuple[str, str]:
    """Return configured (autocomplete, safesearch) defaults from loaded SearXNG settings."""
    default_ac = "duckduckgo"
    default_ss = "1"
    search_cfg: dict[str, Any] = {}
    w_searx = getattr(webapp_mod, "searx", None) if webapp_mod is not None else None
    if w_searx is not None and isinstance(getattr(w_searx, "settings", None), dict):
        search_cfg = w_searx.settings.get("search") or {}
    if not search_cfg:
        searx_loaded = sys.modules.get("searx")
        if searx_loaded is not None and isinstance(getattr(searx_loaded, "settings", None), dict):
            search_cfg = searx_loaded.settings.get("search") or {}
    if isinstance(search_cfg, dict):
        if "autocomplete" in search_cfg:
            cfg_ac = str(search_cfg.get("autocomplete") or "").strip().lower()
            default_ac = cfg_ac or "off"
        cfg_ss = search_cfg.get("safe_search")
        if cfg_ss is not None and str(cfg_ss).strip() in ("0", "1", "2"):
            default_ss = str(cfg_ss).strip()
    return default_ac, default_ss


def _resolve_active_general_defaults(webapp_mod: Any = None, cookies: dict[str, str] | None = None) -> tuple[str, str]:
    default_ac, default_ss = _resolve_general_defaults(webapp_mod)
    req_cookies = cookies or {}

    pref_ac = ""
    pref_ss = ""
    if webapp_mod is not None:
        with contextlib.suppress(Exception):
            sxng_req = getattr(webapp_mod, "sxng_request", None)
            prefs = getattr(sxng_req, "preferences", None) if sxng_req else None
            if prefs and hasattr(prefs, "get_value"):
                raw_ac = prefs.get_value("autocomplete")
                if raw_ac is not None:
                    val_ac = str(raw_ac).strip().lower()
                    pref_ac = "off" if val_ac in ("", "off", "none", "0", "false") else val_ac
                val_ss = str(prefs.get_value("safesearch") or "").strip()
                if val_ss in ("0", "1", "2"):
                    pref_ss = val_ss

    cookie_ac_raw = req_cookies.get("autocomplete")
    if cookie_ac_raw is not None:
        val_cookie_ac = cookie_ac_raw.strip().lower()
        eff_ac = "off" if val_cookie_ac in ("", "off", "none", "0", "false") else val_cookie_ac
    else:
        eff_ac = pref_ac or default_ac
    cookie_ss = (req_cookies.get("safesearch") or "").strip()
    eff_ss = cookie_ss if cookie_ss in ("0", "1", "2") else (pref_ss or default_ss)
    return eff_ac, eff_ss


def _project_sanitized_engine_errors(raw_errors: Any) -> list[dict[str, Any]]:
    """Return minimal error metadata without leaking internal file paths, source lines, or log args."""
    if not isinstance(raw_errors, list):
        return []
    projected: list[dict[str, Any]] = []
    for entry in raw_errors:
        if not isinstance(entry, dict):
            continue
        item: dict[str, Any] = {}
        pct = entry.get("percentage")
        if pct is not None:
            with contextlib.suppress(ValueError, TypeError, OverflowError):
                pct_val = float(str(pct))
                if math.isfinite(pct_val):
                    item["percentage"] = round(pct_val, 1)
        exc_name = entry.get("exception_name")
        if isinstance(exc_name, str) and exc_name.strip():
            item["exception_name"] = exc_name.strip()[:80]
        if item:
            projected.append(item)
    return projected


def get_engines_settings_data(
    webapp_mod: Any = None,
    request_cookies: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Extract full engines health, latency, reliability, and enablement settings."""
    disabled_set: set[str] = set()
    enabled_set: set[str] = set()

    # Read cookies if available
    cookies = request_cookies or {}
    cookie_disabled = (cookies.get("disabled_engines") or "").strip()
    if cookie_disabled:
        disabled_set.update(name for name in (_engine_name_from_choice(c) for c in cookie_disabled.split(",")) if name)
    cookie_enabled = (cookies.get("enabled_engines") or "").strip()
    if cookie_enabled:
        enabled_set.update(name for name in (_engine_name_from_choice(c) for c in cookie_enabled.split(",")) if name)

    if webapp_mod is not None and not cookie_disabled and not cookie_enabled:
        with contextlib.suppress(Exception):
            sxng_req = getattr(webapp_mod, "sxng_request", None)
            prefs = getattr(sxng_req, "preferences", None) if sxng_req else None
            if prefs and hasattr(prefs, "engines"):
                with contextlib.suppress(Exception):
                    disabled_set.update(
                        name for name in (_engine_name_from_choice(e) for e in prefs.engines.get_disabled()) if name
                    )
                if hasattr(prefs.engines, "get_enabled"):
                    with contextlib.suppress(Exception):
                        enabled_set.update(
                            name for name in (_engine_name_from_choice(e) for e in prefs.engines.get_enabled()) if name
                        )

    disabled_set -= enabled_set

    # searx.search.processors.abstract stores suspend_end_time using timeit.default_timer().
    now = _monotonic_timer()
    se = None
    sp = None
    reliabilities: dict[str, Any] = {}
    histogram_func = None

    if webapp_mod is not None:
        searx_pkg = getattr(webapp_mod, "searx", None)
        if searx_pkg:
            se = getattr(searx_pkg, "engines", None)
            search_mod = getattr(searx_pkg, "search", None)
            sp = getattr(search_mod, "processors", None) if search_mod else None

    if se is None:
        with contextlib.suppress(Exception):
            import searx.engines as se_mod

            se = se_mod
    if sp is None:
        with contextlib.suppress(Exception):
            import searx.search.processors as sp_mod

            sp = sp_mod

    with contextlib.suppress(Exception):
        from searx.metrics import get_reliabilities, histogram

        histogram_func = histogram
        if se and hasattr(se, "engines"):
            reliabilities = get_reliabilities(se.engines)

    all_engines = getattr(se, "engines", {}) if se else {}
    all_categories = getattr(se, "categories", {}) if se else {}
    processors = getattr(sp, "PROCESSORS", {}) if sp else {}

    engine_items: list[dict[str, Any]] = []
    category_names = sorted(all_categories.keys()) if all_categories else []

    total_latency = 0.0
    latency_count = 0
    total_reliability = 0.0
    rel_count = 0
    suspended_count = 0

    with _SETTINGS_YML_LOCK:
        engine_snapshots: list[tuple[str, Any, bool, bool]] = []
        for name, e in sorted(all_engines.items(), key=lambda kv: kv[0]):
            cur_disabled = bool(getattr(e, "disabled", False))
            if not hasattr(e, "_sxng_default_disabled"):
                with contextlib.suppress(AttributeError, TypeError):
                    e._sxng_default_disabled = cur_disabled
            def_disabled = bool(getattr(e, "_sxng_default_disabled", cur_disabled))
            engine_snapshots.append((name, e, cur_disabled, def_disabled))

    for name, e, cur_disabled, def_disabled in engine_snapshots:
        cats = list(getattr(e, "categories", None) or [])

        # Determine enabled state
        if name in enabled_set:
            is_enabled = True
        elif name in disabled_set:
            is_enabled = False
        else:
            is_enabled = not cur_disabled

        p = processors.get(name) if processors else None
        suspend_sec = 0
        suspend_reason = ""
        raw_suspend_end = getattr(p, "suspend_end_time", None) if p is not None else None
        if raw_suspend_end is not None:
            with contextlib.suppress(ValueError, TypeError, OverflowError):
                suspend_end = float(raw_suspend_end)
                if math.isfinite(suspend_end) and suspend_end > now:
                    suspend_sec = max(1, math.ceil(suspend_end - now))
                    suspended_count += 1
                    with contextlib.suppress(Exception):
                        raw_sr = getattr(getattr(p, "suspended_status", None), "suspend_reason", "") or getattr(
                            p, "suspend_reason", ""
                        )
                        if raw_sr:
                            suspend_reason = re.sub(r"[A-Za-z]:\\[^\s]+", "<path>", " ".join(str(raw_sr).split()))[:160]

        status = "suspended" if suspend_sec > 0 else ("online" if is_enabled else "disabled")

        med_ms: float | None = None
        if histogram_func is not None:
            with contextlib.suppress(Exception):
                h = histogram_func("engine", name, "time", "total")
                if h is not None and getattr(h, "count", 0) > 0 and hasattr(h, "percentage"):
                    raw_p50 = h.percentage(50)
                    # SearXNG Histogram.percentage returns Decimal seconds; convert explicitly to float ms.
                    val_ms = float(raw_p50) * 1000.0
                    if math.isfinite(val_ms) and val_ms >= 0.0:
                        med_ms = round(val_ms, 1)
                        total_latency += val_ms
                        latency_count += 1

        rel_data = reliabilities.get(name, {}) if reliabilities else {}
        rel_pct = rel_data.get("reliability")
        if rel_pct is not None:
            with contextlib.suppress(Exception):
                rel_val = float(str(rel_pct))
                if math.isfinite(rel_val):
                    rel_pct = round(rel_val, 1)
                    total_reliability += rel_val
                    rel_count += 1
                else:
                    rel_pct = None

        errors = _project_sanitized_engine_errors(rel_data.get("errors", []))

        about_val = getattr(e, "about", "")
        about_url = ""
        if isinstance(about_val, dict):
            about_url = str(about_val.get("website", ""))
        elif isinstance(about_val, str):
            about_url = about_val

        engine_items.append(
            {
                "name": name,
                "categories": cats,
                "enabled": is_enabled,
                "default_enabled": not def_disabled,
                "status": status,
                "suspend_remaining_sec": suspend_sec,
                "suspend_reason": suspend_reason,
                "reliability": rel_pct,
                "latency_ms": med_ms,
                "shortcut": getattr(e, "shortcut", "") or "",
                "about": about_url,
                "supports": {
                    "safesearch": bool(getattr(e, "safesearch", False)),
                    "time_range": bool(getattr(e, "time_range_support", False)),
                },
                "errors": errors,
            }
        )

    active_count = sum(1 for item in engine_items if item["enabled"])
    avg_latency = round(total_latency / latency_count, 1) if latency_count > 0 else 0.0
    avg_rel: float | None = round(total_reliability / rel_count, 1) if rel_count > 0 else None
    eff_ac, eff_ss = _resolve_active_general_defaults(webapp_mod, cookies)

    return {
        "success": True,
        "total_engines": len(engine_items),
        "active_engines": active_count,
        "suspended_engines": suspended_count,
        "avg_latency_ms": avg_latency,
        "avg_reliability": avg_rel,
        "categories": category_names,
        "engines": engine_items,
        "autocomplete": eff_ac,
        "safesearch": eff_ss,
    }


# Engine names are YAML plain-scalar-interpolated when appended to
# config/settings.yml; restrict them to the character set SearXNG itself uses
# (module identifiers) so a crafted JSON body cannot inject YAML structure
# (newlines, "- name:" sequences, flow indicators).
_ENGINE_NAME_RE = re.compile(r"^[A-Za-z0-9_.\- ]{1,64}$")

_SETTINGS_YML_LOCK = threading.RLock()
_SETTINGS_FILE_WRITE_LOCK = threading.RLock()


def _clean_engine_names(raw: Any) -> list[str]:
    """Normalize a raw engine-name payload into validated unique names."""
    if not isinstance(raw, list):
        return []
    names: list[str] = []
    for x in raw:
        if not isinstance(x, str):
            continue
        name = x.strip()
        if not name or not _ENGINE_NAME_RE.fullmatch(name):
            continue
        if name not in names:
            names.append(name)
    return names


def _extract_yaml_scalar_name(raw_val: str) -> str:
    """Extract an unquoted/quoted YAML scalar value while preserving `#` inside quotes."""
    text = raw_val.strip()
    if not text:
        return ""
    if text.startswith("'"):
        idx = 1
        out: list[str] = []
        while idx < len(text):
            ch = text[idx]
            if ch == "'":
                if idx + 1 < len(text) and text[idx + 1] == "'":
                    out.append("'")
                    idx += 2
                    continue
                return "".join(out).strip()
            out.append(ch)
            idx += 1
        return text[1:].strip()
    if text.startswith('"'):
        idx = 1
        out = []
        while idx < len(text):
            ch = text[idx]
            if ch == "\\" and idx + 1 < len(text):
                out.append(text[idx + 1])
                idx += 2
                continue
            if ch == '"':
                return "".join(out).strip()
            out.append(ch)
            idx += 1
        return text[1:].strip()
    return re.split(r"\s+#", text, maxsplit=1)[0].strip()


def _format_yaml_engine_name(name: str) -> str:
    """Format an engine name for YAML emission, quoting only YAML-ambiguous scalars."""
    low = name.lower()
    needs_quote = (
        low in {"true", "false", "null", "yes", "no", "on", "off", "y", "n", "~"}
        or name.startswith(("-", ".", "+"))
        or bool(re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", name))
    )
    if needs_quote:
        escaped = name.replace("'", "''")
        return f"'{escaped}'"
    return name


class EngineSyncResult:
    """Outcome of a settings.yml engine sync.

    ``changed`` reports whether the file content was rewritten. ``error`` is set
    only when the requested state could not be persisted (missing path,
    unreadable/unwritable file, or no valid engine names). A no-op (the file
    already matches the requested state) is a successful sync with
    ``changed=False`` and ``error=None``.
    """

    __slots__ = ("changed", "error", "settings_path")

    def __init__(
        self,
        changed: bool,
        settings_path: str | None = None,
        error: str | None = None,
    ) -> None:
        self.changed = changed
        self.settings_path = settings_path
        self.error = error

    @property
    def persisted(self) -> bool:
        """True when settings.yml already matched or was successfully updated."""
        return self.error is None and self.settings_path is not None


@contextlib.contextmanager
def _cross_process_settings_lock(target_path: str) -> Generator[None]:
    """Serialize settings.yml read-modify-write across processes via a sibling lockfile."""
    real_target = os.path.realpath(os.path.abspath(target_path))
    lock_path = f"{real_target}.lock"
    locked = False
    fcntl_mod = None if os.name == "nt" else importlib.import_module("fcntl")
    flock_fn = getattr(fcntl_mod, "flock", None) if fcntl_mod is not None else None
    lock_ex = getattr(fcntl_mod, "LOCK_EX", None) if fcntl_mod is not None else None
    lock_nb = getattr(fcntl_mod, "LOCK_NB", None) if fcntl_mod is not None else None
    lock_un = getattr(fcntl_mod, "LOCK_UN", None) if fcntl_mod is not None else None
    with open(lock_path, "a+b") as fh:
        try:
            if os.name == "nt" and _msvcrt is not None:
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                deadline = time.monotonic() + 10.0
                while True:
                    try:
                        _msvcrt.locking(fh.fileno(), _msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Timed out acquiring settings.yml lock") from None
                        time.sleep(0.02)
            elif callable(flock_fn) and lock_ex is not None:
                deadline = time.monotonic() + 10.0
                eff_flags = (lock_ex | lock_nb) if lock_nb is not None else lock_ex
                while True:
                    try:
                        flock_fn(fh.fileno(), eff_flags)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Timed out acquiring settings.yml lock") from None
                        time.sleep(0.02)
            yield
        finally:
            if locked:
                with contextlib.suppress(OSError):
                    if os.name == "nt" and _msvcrt is not None:
                        fh.seek(0)
                        _msvcrt.locking(fh.fileno(), _msvcrt.LK_UNLCK, 1)
                    elif callable(flock_fn) and lock_un is not None:
                        flock_fn(fh.fileno(), lock_un)


def sync_engines_to_settings_file_result(
    enabled_engines: list[str] | None = None,
    disabled_engines: list[str] | None = None,
    settings_path: str | None = None,
) -> EngineSyncResult:
    """Update disabled: true/false for specified engines in config/settings.yml."""
    enabled_engines = _clean_engine_names(list(enabled_engines or []))
    disabled_engines = _clean_engine_names(list(disabled_engines or []))
    if not enabled_engines and not disabled_engines:
        return EngineSyncResult(changed=False, error="no engine names provided")

    # Second line of defense: only names that actually exist in the loaded
    # engine registry may be persisted. Prevents YAML pollution with unknown
    # keys even if the charset validation above is loosened later.
    registry_map: dict[str, Any] = {}
    try:
        _sx_engines = sys.modules.get("searx.engines")
        if _sx_engines is None:
            import searx.engines as _sx_engines_mod

            _sx_engines = _sx_engines_mod

        registry_map = getattr(_sx_engines, "engines", {}) or {}
        registry = set(registry_map.keys())
        if registry:
            enabled_engines = [e for e in enabled_engines if e in registry]
            disabled_engines = [e for e in disabled_engines if e in registry]
    except Exception as exc:  # noqa: BLE001 - registry unavailable (unit tests): keep charset-validated names
        logger.debug("engine registry unavailable for name validation: %s", exc)

    if not enabled_engines and not disabled_engines:
        return EngineSyncResult(changed=False, settings_path=settings_path, error="no registered engine names")

    if not settings_path:
        env_path = os.environ.get("SEARXNG_SETTINGS_PATH", "").strip().strip("\"'")
        if env_path:
            # An explicitly configured path is authoritative even when it does
            # not exist: falling back to config/settings.yml would silently
            # write a different file than the caller/deployment selected.
            settings_path = env_path
        else:
            default_path = os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "settings.yml"
            )
            if os.path.isfile(default_path):
                settings_path = default_path

    if not settings_path or not os.path.isfile(settings_path):
        return EngineSyncResult(changed=False, settings_path=settings_path, error="settings.yml not found")

    real_settings_path = os.path.realpath(os.path.abspath(settings_path))

    # Serialize file read-modify-write cycles without holding _SETTINGS_YML_LOCK
    # so concurrent GET /api/settings/engines readers never stall on disk lock waits.
    with _SETTINGS_FILE_WRITE_LOCK, _cross_process_settings_lock(real_settings_path):
        try:
            with open(real_settings_path, "r", encoding="utf-8", newline="") as f:
                content = f.read()

            lines = content.splitlines(keepends=True)
            line_ending = "\r\n" if "\r\n" in content else "\n"
            engines_start_idx: int | None = None
            engines_indent = 0
            for idx, line in enumerate(lines):
                # Anchor strictly to column 0 so nested `engines:` keys under other sections never match.
                eng_m = re.match(r"^engines[ \t]*:(?:[ \t]*(?:#[^\r\n]*)?)?(?:\r?\n)?$", line)
                if eng_m:
                    engines_start_idx = idx + 1
                    engines_indent = 0
                    break

            section_end = len(lines)
            if engines_start_idx is not None:
                for idx in range(engines_start_idx, len(lines)):
                    cand = lines[idx]
                    cand_stripped = cand.strip()
                    if not cand_stripped or cand_stripped.startswith("#"):
                        continue
                    cand_indent = len(cand) - len(cand.lstrip(" \t"))
                    if cand_indent < engines_indent or (
                        cand_indent == engines_indent and not cand.lstrip(" \t").startswith("-")
                    ):
                        section_end = idx
                        break

            found_engines: set[str] = set()
            root_item_indent: int | None = None
            if engines_start_idx is not None:
                item_pat = re.compile(r"^(?P<indent>[ \t]*)-[ \t]*(?P<rest>[^\r\n]*)(?P<eol>\r?\n)?$")
                dis_value_re = r"""(?:"(?:true|false|yes|no|on|off|0|1)"|'(?:true|false|yes|no|on|off|0|1)'|true|false|yes|no|on|off|0|1)(?=$|[ \t]+#|[ \t]*\r?$)"""
                out_lines: list[str] = list(lines[:engines_start_idx])
                cursor = engines_start_idx
                while cursor < section_end:
                    item_m = item_pat.match(lines[cursor])
                    if not item_m:
                        out_lines.append(lines[cursor])
                        cursor += 1
                        continue

                    item_indent = item_m.group("indent")
                    if root_item_indent is None:
                        root_item_indent = len(item_indent)
                    elif len(item_indent) > root_item_indent:
                        out_lines.append(lines[cursor])
                        cursor += 1
                        continue

                    end = cursor + 1
                    while end < section_end:
                        cand = lines[end]
                        if re.match(rf"^{re.escape(item_indent)}-\s+", cand):
                            break
                        if cand.strip() and not cand.lstrip().startswith("#"):
                            cand_indent = cand[: len(cand) - len(cand.lstrip(" \t"))]
                            if len(cand_indent) <= len(item_indent):
                                break
                        end += 1

                    block_lines = list(lines[cursor:end])
                    child_indent = None
                    for child_line in block_lines[1:]:
                        if child_line.strip() and not child_line.lstrip().startswith("#"):
                            ci = child_line[: len(child_line) - len(child_line.lstrip(" \t"))]
                            if len(ci) > len(item_indent) and (child_indent is None or len(ci) < len(child_indent)):
                                child_indent = ci
                    if child_indent is None:
                        child_indent = item_indent + "  "

                    header_rest = item_m.group("rest") or ""
                    if header_rest.lstrip().startswith("{"):
                        return EngineSyncResult(
                            changed=False,
                            settings_path=settings_path,
                            error="Unsupported inline flow mapping in engines list",
                        )
                    header_name_m = re.match(r"^name[ \t]*:[ \t]*([^\r\n]*)", header_rest)
                    raw_name: str | None = header_name_m.group(1) if header_name_m else None
                    if raw_name is None:
                        child_name_re = re.compile(rf"^{re.escape(child_indent)}name[ \t]*:[ \t]*([^\r\n]*)")
                        for cl in block_lines[1:]:
                            nm = child_name_re.match(cl)
                            if nm:
                                raw_name = nm.group(1)
                                break

                    parsed_name = _extract_yaml_scalar_name(raw_name) if raw_name else ""
                    if parsed_name:
                        found_engines.add(parsed_name)
                        target_disabled: bool | None = None
                        if parsed_name in enabled_engines:
                            target_disabled = False
                        elif parsed_name in disabled_engines:
                            target_disabled = True

                        if target_disabled is not None:
                            new_val = "true" if target_disabled else "false"
                            header_dis_re = re.compile(
                                rf"^({re.escape(item_indent)}-[ \t]*disabled[ \t]*:[ \t]*){dis_value_re}([^\r\n]*?)(\r?\n?)$",
                                re.IGNORECASE,
                            )
                            child_dis_re = re.compile(
                                rf"^({re.escape(child_indent)}disabled[ \t]*:[ \t]*){dis_value_re}([^\r\n]*?)(\r?\n?)$",
                                re.IGNORECASE,
                            )
                            replaced_dis = False
                            if header_dis_re.match(block_lines[0]):
                                block_lines[0] = header_dis_re.sub(
                                    rf"\g<1>{new_val}\g<2>\g<3>", block_lines[0], count=1
                                )
                                replaced_dis = True
                            if not replaced_dis:
                                for b_idx in range(1, len(block_lines)):
                                    if child_dis_re.match(block_lines[b_idx]):
                                        block_lines[b_idx] = child_dis_re.sub(
                                            rf"\g<1>{new_val}\g<2>\g<3>", block_lines[b_idx], count=1
                                        )
                                        replaced_dis = True
                                        break
                            if not replaced_dis:
                                if not block_lines[0].endswith(("\n", "\r")):
                                    block_lines[0] += line_ending
                                block_lines.insert(1, f"{child_indent}disabled: {new_val}{line_ending}")

                    out_lines.extend(block_lines)
                    cursor = end

                out_lines.extend(lines[section_end:])
                sec_delta = len(out_lines) - len(lines)
                section_end += sec_delta
                new_content = "".join(out_lines)
            else:
                out_lines = list(lines)
                new_content = content

            # Engines absent from the user config are supplied by SearXNG's default
            # settings and merged by name. Never guess `engine: <name>` when the
            # registry entry does not specify an explicit module path.
            missing_overrides: dict[str, bool] = {}
            for e in enabled_engines:
                missing_overrides.setdefault(e, False)
            for e in disabled_engines:
                missing_overrides.setdefault(e, True)
            missing_overrides = {e: disabled for e, disabled in missing_overrides.items() if e not in found_engines}
            if missing_overrides:
                ins_item_indent = " " * (
                    root_item_indent if (engines_start_idx is not None and root_item_indent is not None) else 2
                )
                ins_child_indent = ins_item_indent + "  "
                to_insert = ""
                for e, is_disabled in missing_overrides.items():
                    flag = "true" if is_disabled else "false"
                    reg_entry = registry_map.get(e)
                    raw_mod = getattr(reg_entry, "engine", "") if reg_entry is not None else ""
                    module = raw_mod.strip() if isinstance(raw_mod, str) else ""
                    yaml_name = _format_yaml_engine_name(e)
                    if module and re.fullmatch(r"[a-z0-9_.]+", module):
                        to_insert += (
                            f"{ins_item_indent}- name: {yaml_name}{line_ending}{ins_child_indent}engine: {module}"
                            f"{line_ending}{ins_child_indent}disabled: {flag}{line_ending}"
                        )
                    else:
                        to_insert += f"{ins_item_indent}- name: {yaml_name}{line_ending}{ins_child_indent}disabled: {flag}{line_ending}"

                if engines_start_idx is not None:
                    # Insert at the end of the `engines:` block, before trailing blank lines.
                    insert_idx = section_end
                    while insert_idx > engines_start_idx and not out_lines[insert_idx - 1].strip():
                        insert_idx -= 1
                    prefix_text = "".join(out_lines[:insert_idx])
                    suffix_text = "".join(out_lines[insert_idx:])
                    prefix_newline = "" if prefix_text.endswith(("\n", "\r")) else line_ending
                    new_content = prefix_text + prefix_newline + to_insert + suffix_text
                else:
                    # 2) Inline empty list: replace it instead of adding a
                    # duplicate `engines:` key that would shadow existing data.
                    inline_empty_pat = re.compile(r"(?m)^engines:[ \t]*\[[ \t]*\][ \t]*(?:#[^\r\n]*)?\r?\n?")
                    if inline_empty_pat.search(new_content):
                        new_content = inline_empty_pat.sub("engines:" + line_ending + to_insert, new_content, count=1)
                    elif not re.search(r"(?m)^engines[ \t]*:", new_content):
                        # 3) Minimal `use_default_settings` config without an
                        # engines key: create a new top-level section so the
                        # override is actually persisted.
                        prefix = new_content
                        if prefix and not prefix.endswith(("\n", "\r")):
                            prefix += line_ending
                        if prefix:
                            prefix += line_ending
                        new_content = prefix + "engines:" + line_ending + to_insert
                    else:
                        # A non-empty inline flow sequence (`engines: [..]`) cannot be safely edited inline.
                        return EngineSyncResult(
                            changed=False,
                            settings_path=settings_path,
                            error="Unsupported inline flow sequence for engines",
                        )

            if new_content != content:
                dir_name = os.path.dirname(os.path.abspath(real_settings_path))
                temp_path = None
                try:
                    with tempfile.NamedTemporaryFile(
                        "w",
                        dir=dir_name,
                        prefix=".tmp_settings_sync_",
                        suffix=".tmp",
                        delete=False,
                        encoding="utf-8",
                        newline="",
                    ) as temp_file:
                        temp_path = temp_file.name
                        temp_file.write(new_content)
                        temp_file.flush()
                        try:
                            os.fsync(temp_file.fileno())
                        except AttributeError, OSError:
                            pass
                    with contextlib.suppress(OSError):
                        shutil.copymode(real_settings_path, temp_path)

                    last_err: OSError | None = None
                    for attempt in range(5):
                        try:
                            os.replace(temp_path, real_settings_path)
                            last_err = None
                            break
                        except OSError as exc:
                            if getattr(exc, "winerror", None) == 17 or getattr(exc, "errno", None) == errno.EXDEV:
                                shutil.move(temp_path, real_settings_path)
                                last_err = None
                                break
                            if isinstance(exc, PermissionError):
                                last_err = exc
                                time.sleep(0.05 * (2**attempt))
                            else:
                                raise
                    if last_err:
                        raise last_err
                except Exception:
                    if temp_path:
                        with contextlib.suppress(Exception):
                            os.unlink(temp_path)
                    raise
                return EngineSyncResult(changed=True, settings_path=settings_path)
            return EngineSyncResult(changed=False, settings_path=settings_path)
        except Exception as exc:  # noqa: BLE001 - safely handle file I/O or parsing failures without crashing
            logger.warning("Failed to sync engines to settings.yml: %s", exc)
            if isinstance(exc, TimeoutError):
                public_error = "settings.yml lock timed out"
            elif isinstance(exc, PermissionError):
                public_error = "settings.yml is not writable"
            elif isinstance(exc, OSError):
                public_error = "settings.yml could not be read or written"
            else:
                public_error = "settings.yml could not be parsed"
            return EngineSyncResult(changed=False, settings_path=settings_path, error=public_error)


def sync_engines_to_settings_file(
    enabled_engines: list[str] | None = None,
    disabled_engines: list[str] | None = None,
    settings_path: str | None = None,
) -> bool:
    """Persist engine flags and report whether the file content changed.

    Kept as a boolean compatibility wrapper; callers that must distinguish a
    no-op from a failed write use :func:`sync_engines_to_settings_file_result`.
    """
    return sync_engines_to_settings_file_result(
        enabled_engines=enabled_engines,
        disabled_engines=disabled_engines,
        settings_path=settings_path,
    ).changed


_AUTOCOMPLETE_BACKEND_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_VALID_SAFESEARCH_VALUES = frozenset({"0", "1", "2"})
_VALID_DEFAULT_MODES = frozenset({"deep", "balanced", "classic", "scrape"})
_OFF_AUTOCOMPLETE_VALUES = frozenset({"off", "none", "0", "false", ""})
_MAX_COOKIE_VALUE_BYTES = 3500


def _validate_general_preferences_payload(payload: dict[str, Any]) -> tuple[dict[str, str], bool, str | None]:
    """Validate general preference fields strictly before mutating state or emitting cookies."""
    validated: dict[str, str] = {}
    reset_prefs = False
    if "reset_preferences" in payload:
        raw_reset = payload["reset_preferences"]
        if not isinstance(raw_reset, bool):
            return {}, False, "reset_preferences must be a boolean"
        reset_prefs = raw_reset
    if "safesearch" in payload:
        raw_ss = payload["safesearch"]
        if isinstance(raw_ss, bool) or not isinstance(raw_ss, (str, int)):
            return {}, False, "Invalid safesearch value (expected '0', '1', or '2')"
        ss_val = str(raw_ss).strip()
        if ss_val not in _VALID_SAFESEARCH_VALUES:
            return {}, False, "Invalid safesearch value (expected '0', '1', or '2')"
        validated["safesearch"] = ss_val
    if "autocomplete" in payload:
        raw_ac = payload["autocomplete"]
        if not isinstance(raw_ac, str):
            return {}, False, "Invalid autocomplete value"
        ac_val = raw_ac.strip().lower()
        if ac_val in _OFF_AUTOCOMPLETE_VALUES:
            validated["autocomplete"] = "off"
        elif _AUTOCOMPLETE_BACKEND_RE.fullmatch(ac_val):
            validated["autocomplete"] = ac_val
        else:
            return {}, False, "Invalid autocomplete backend name"
    if "default_mode" in payload:
        raw_dm = payload["default_mode"]
        if not isinstance(raw_dm, str):
            return {}, False, "Invalid default_mode value"
        dm_val = raw_dm.strip().lower()
        if dm_val not in _VALID_DEFAULT_MODES:
            return {}, False, "Invalid default_mode value"
        validated["default_mode"] = dm_val
    return validated, reset_prefs, None


def _set_cookie_bounded(
    response: Any,
    name: str,
    value: str,
    cookie_kwargs: dict[str, Any],
    *,
    clear_existing: bool | None = None,
) -> None:
    """Emit a cookie unless its encoded payload would risk overflowing the 4KB browser limit."""
    if len(value.encode("utf-8", errors="replace")) > _MAX_COOKIE_VALUE_BYTES:
        should_clear = clear_existing
        if should_clear is None:
            try:
                from flask import has_request_context, request

                should_clear = has_request_context() and name in request.cookies
            except ImportError, RuntimeError:
                should_clear = False
        if should_clear:
            logger.warning(
                "Skipping oversized %s cookie (%d bytes); deleting stale cookie so settings.yml remains authoritative",
                name,
                len(value),
            )
            del_path = cookie_kwargs.get("path", "/")
            del_samesite = cookie_kwargs.get("samesite", "Lax")
            del_httponly = cookie_kwargs.get("httponly", True)
            del_secure = bool(cookie_kwargs.get("secure", False))
            if hasattr(response, "delete_cookie"):
                response.delete_cookie(
                    name, path=del_path, samesite=del_samesite, httponly=del_httponly, secure=del_secure
                )
            elif hasattr(response, "set_cookie"):
                response.set_cookie(
                    name,
                    "",
                    max_age=0,
                    path=del_path,
                    samesite=del_samesite,
                    httponly=del_httponly,
                    secure=del_secure,
                )
        else:
            logger.warning(
                "Skipping oversized %s cookie (%d bytes); settings.yml remains authoritative", name, len(value)
            )
        return
    response.set_cookie(name, value, **cookie_kwargs)


def apply_settings_cookies(response: Any, payload: dict[str, Any]) -> None:
    """Set persistent session cookies on response from validated settings payload."""
    if response is None or not hasattr(response, "set_cookie"):
        return
    cookie_max_age = 60 * 60 * 24 * 365 * 5  # 5 years
    # SameSite=Lax + HttpOnly: these cookies only drive server-side engine
    # enablement (never read by page JS), so they must not ride along on
    # cross-site requests (CSRF via cookie-based state) nor be readable
    # from injected script.
    is_secure = (os.environ.get("SEARXNG_BASE_URL") or "").strip().lower().startswith("https://")
    if not is_secure:
        with contextlib.suppress(RuntimeError, ImportError):
            from flask import has_request_context, request

            is_secure = has_request_context() and request.is_secure
    cookie_kwargs = {
        "max_age": cookie_max_age,
        "path": "/",
        "samesite": "Lax",
        "httponly": True,
        "secure": is_secure,
    }
    validated_prefs, reset_prefs, val_err = _validate_general_preferences_payload(payload)
    if val_err is not None:
        return
    set_keys: set[str] = set()
    if "safesearch" in validated_prefs:
        set_keys.add("safesearch")
    if "autocomplete" in validated_prefs:
        set_keys.add("autocomplete")
    if "default_mode" in validated_prefs:
        set_keys.add("sxng_pref_mode")
    if reset_prefs:
        for pref_cookie in ("safesearch", "autocomplete", "sxng_pref_mode"):
            if pref_cookie in set_keys:
                continue
            if hasattr(response, "delete_cookie"):
                response.delete_cookie(pref_cookie, path="/", samesite="Lax", httponly=True, secure=is_secure)
            else:
                response.set_cookie(
                    pref_cookie, "", max_age=0, path="/", samesite="Lax", httponly=True, secure=is_secure
                )
    clean_en_ck = (
        _clean_engine_names(payload.get("enabled_engines"))
        if isinstance(payload.get("enabled_engines"), list)
        else None
    )
    clean_dis_ck = (
        _clean_engine_names(payload.get("disabled_engines"))
        if isinstance(payload.get("disabled_engines"), list)
        else None
    )
    if clean_dis_ck is not None:
        if clean_en_ck:
            en_ck_set = set(clean_en_ck)
            clean_dis_ck = [n for n in clean_dis_ck if n not in en_ck_set]
        _set_cookie_bounded(response, "disabled_engines", ",".join(clean_dis_ck), cookie_kwargs)
    if clean_en_ck is not None:
        _set_cookie_bounded(response, "enabled_engines", ",".join(clean_en_ck), cookie_kwargs)
    if "safesearch" in validated_prefs:
        _set_cookie_bounded(response, "safesearch", validated_prefs["safesearch"], cookie_kwargs)
    if "autocomplete" in validated_prefs:
        _set_cookie_bounded(response, "autocomplete", validated_prefs["autocomplete"], cookie_kwargs)
    if "default_mode" in validated_prefs:
        _set_cookie_bounded(response, "sxng_pref_mode", validated_prefs["default_mode"], cookie_kwargs)


def save_engines_settings_data(
    webapp_mod: Any,
    payload: dict[str, Any],
    response: Any = None,
) -> dict[str, Any]:
    """Persist user engine toggles and general preferences to settings.yml and session cookies."""
    validated_prefs, reset_prefs, val_err = _validate_general_preferences_payload(payload)
    if val_err is not None:
        return {
            "success": False,
            "disabled_engines_count": 0,
            "enabled_engines_count": 0,
            "synced_settings_yml": False,
            "error": val_err,
            "error_code": "invalid_request",
        }

    disabled_engines = payload.get("disabled_engines")
    enabled_engines = payload.get("enabled_engines")

    # Validate names against the engine-name charset (blocks YAML/cookie
    # injection via crafted JSON bodies) before any persistence or mutation.
    clean_dis = _clean_engine_names(disabled_engines)
    clean_en = _clean_engine_names(enabled_engines)
    en_set = set(clean_en)
    clean_dis = [name for name in clean_dis if name not in en_set]
    dis_str = ",".join(clean_dis)
    en_str = ",".join(clean_en)

    has_engine_changes = bool(clean_en or clean_dis)
    has_general_prefs = bool(validated_prefs) or reset_prefs
    default_ac, default_ss = _resolve_general_defaults(webapp_mod)
    if not has_engine_changes and not has_general_prefs:
        return {
            "success": False,
            "disabled_engines_count": 0,
            "enabled_engines_count": 0,
            "synced_settings_yml": False,
            "error": "No valid engine names or preferences provided",
            "error_code": "invalid_request",
        }
    sync_error: str | None = None
    with _SETTINGS_YML_LOCK:
        se = None
        if webapp_mod is not None:
            searx_pkg = getattr(webapp_mod, "searx", None)
            if searx_pkg:
                se = getattr(searx_pkg, "engines", None)
        if se is None:
            se = sys.modules.get("searx.engines")
        if se is not None and hasattr(se, "engines") and isinstance(se.engines, dict) and se.engines:
            unknown_names = [n for n in (*clean_en, *clean_dis) if n not in se.engines]
            if unknown_names:
                return {
                    "success": False,
                    "disabled_engines_count": 0,
                    "enabled_engines_count": 0,
                    "synced_settings_yml": False,
                    "error": f"Unknown engine(s): {', '.join(unknown_names[:5])}",
                    "error_code": "unknown_engine",
                }

    # Hold _SETTINGS_FILE_WRITE_LOCK across disk persistence and in-memory mutation
    # so concurrent saves cannot interleave into disk/memory divergence, while
    # readers holding only _SETTINGS_YML_LOCK never stall on disk lock waits.
    with _SETTINGS_FILE_WRITE_LOCK:
        if has_engine_changes or not has_general_prefs:
            sync_result = sync_engines_to_settings_file_result(clean_en, clean_dis)
            synced_yml = sync_result.persisted
            sync_error = sync_result.error
        else:
            synced_yml = True

        # Only mutate live in-memory engine state when persistence succeeded.
        with _SETTINGS_YML_LOCK:
            if synced_yml and se and hasattr(se, "engines"):
                for name in clean_en:
                    if name in se.engines:
                        eng_obj = se.engines[name]
                        if not hasattr(eng_obj, "_sxng_default_disabled"):
                            with contextlib.suppress(AttributeError, TypeError):
                                eng_obj._sxng_default_disabled = bool(getattr(eng_obj, "disabled", False))
                        eng_obj.disabled = False
                for name in clean_dis:
                    if name in se.engines:
                        eng_obj = se.engines[name]
                        if not hasattr(eng_obj, "_sxng_default_disabled"):
                            with contextlib.suppress(AttributeError, TypeError):
                                eng_obj._sxng_default_disabled = bool(getattr(eng_obj, "disabled", False))
                        eng_obj.disabled = True

    if not synced_yml:
        out_err: dict[str, Any] = {
            "success": False,
            "disabled_engines_count": 0,
            "enabled_engines_count": 0,
            "synced_settings_yml": False,
            "error": sync_error or "Failed to persist settings.yml",
        }
        if sync_error:
            out_err["sync_error"] = sync_error
        return out_err

    # 3. Update active request preferences if available
    if webapp_mod is not None:
        with contextlib.suppress(Exception):
            sxng_req = getattr(webapp_mod, "sxng_request", None)
            prefs = getattr(sxng_req, "preferences", None) if sxng_req else None
            if (
                prefs
                and (has_engine_changes or "enabled_engines" in payload or "disabled_engines" in payload)
                and hasattr(prefs, "engines")
                and hasattr(prefs.engines, "parse_cookie")
            ):
                prefs.engines.parse_cookie(dis_str, en_str)
            if prefs and hasattr(prefs, "key_value_settings"):
                if reset_prefs:
                    ss_setting = prefs.key_value_settings.get("safesearch")
                    if ss_setting and hasattr(ss_setting, "parse"):
                        ss_setting.parse(default_ss)
                    ac_setting = prefs.key_value_settings.get("autocomplete")
                    if ac_setting and hasattr(ac_setting, "parse"):
                        ac_setting.parse("" if default_ac in _OFF_AUTOCOMPLETE_VALUES else default_ac)
                if "safesearch" in validated_prefs:
                    ss_setting = prefs.key_value_settings.get("safesearch")
                    if ss_setting and hasattr(ss_setting, "parse"):
                        ss_setting.parse(validated_prefs["safesearch"])
                if "autocomplete" in validated_prefs:
                    ac_val = "" if validated_prefs["autocomplete"] == "off" else validated_prefs["autocomplete"]
                    ac_setting = prefs.key_value_settings.get("autocomplete")
                    if ac_setting and hasattr(ac_setting, "parse"):
                        ac_setting.parse(ac_val)

    # 4. Set persistent session cookies if response object provided
    if response is not None:
        apply_settings_cookies(response, payload)

    out: dict[str, Any] = {
        "success": True,
        "disabled_engines_count": len(clean_dis),
        "enabled_engines_count": len(clean_en),
        "synced_settings_yml": synced_yml,
    }
    if sync_error:
        out["sync_error"] = sync_error
    if reset_prefs:
        out["safesearch"] = default_ss
        out["autocomplete"] = default_ac
    return out


# ---------------------------------------------------------------------------
# Lightweight CSS & JS for SearXNG `simple` theme (`/` and `/search`)
# ---------------------------------------------------------------------------

SIMPLE_EMBED_CSS = """/* SearXNG Next — Lightweight AI-First Integration Styles */
:root {
  --sxng-ai-accent: #4f46e5;
  --sxng-ai-accent-hover: #4338ca;
  --sxng-ai-accent-soft: rgba(79, 70, 229, 0.10);
  --sxng-ai-border: rgba(128, 128, 128, 0.24);
  --sxng-ai-bg-card: rgba(128, 128, 128, 0.06);
  --sxng-ai-text-muted: #6b7280;
  --sxng-ai-emerald: #10b981;
}
.sxng-ai-error {
  color: #ef4444;
}
@media (prefers-color-scheme: dark) {
  :root {
    --sxng-ai-accent: #818cf8;
    --sxng-ai-accent-hover: #a5b4fc;
    --sxng-ai-accent-soft: rgba(129, 140, 248, 0.14);
    --sxng-ai-border: rgba(255, 255, 255, 0.14);
    --sxng-ai-bg-card: rgba(255, 255, 255, 0.05);
    --sxng-ai-text-muted: #9ca3af;
  }
}
html.theme-dark {
  --sxng-ai-accent: #818cf8;
  --sxng-ai-accent-hover: #a5b4fc;
  --sxng-ai-accent-soft: rgba(129, 140, 248, 0.14);
  --sxng-ai-border: rgba(255, 255, 255, 0.14);
  --sxng-ai-bg-card: rgba(255, 255, 255, 0.05);
  --sxng-ai-text-muted: #9ca3af;
}
#links_on_top a.link_on_top_ai {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.25rem 0.65rem;
  border-radius: 999px;
  background: var(--sxng-ai-accent-soft);
  color: var(--sxng-ai-accent) !important;
  font-weight: 600;
  font-size: 0.85rem;
  text-decoration: none;
  border: 1px solid var(--sxng-ai-border);
  transition: transform 0.12s ease, background 0.15s ease;
}
#links_on_top a.link_on_top_ai:hover {
  transform: translateY(-1px);
  background: rgba(79, 70, 229, 0.2);
}
.index .title {
  margin: 3.5rem auto 0.6rem !important;
}
.sxng-next-badge-wrap {
  display: flex;
  justify-content: center;
  align-items: center;
  margin: 0 auto 1.6rem;
}
.sxng-next-badge {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.2rem 0.75rem;
  font-size: 0.75rem;
  font-weight: 600;
  letter-spacing: 0.03em;
  border-radius: 999px;
  background: var(--sxng-ai-accent-soft);
  color: var(--sxng-ai-accent);
  border: 1px solid var(--sxng-ai-border);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.05);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
}
/* Fallback: If badge happens to be directly inside .title (legacy markup), prevent overlap */
.index .title > .sxng-next-badge {
  display: inline-block;
  margin-top: 2.2rem;
  position: relative;
  z-index: 10;
}
.sxng-ai-home-bar {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 0.5rem;
  margin: 0.9rem auto 0;
  max-width: 38rem;
  padding: 0 0.75rem;
}
.sxng-ai-btn {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  padding: 0.42rem 0.85rem;
  border-radius: 0.5rem;
  font-size: 0.82rem;
  font-weight: 500;
  line-height: 1.2;
  cursor: pointer;
  text-decoration: none !important;
  border: 1px solid var(--sxng-ai-border);
  background: var(--sxng-ai-bg-card);
  color: inherit !important;
  transition: background 0.15s ease, border-color 0.15s ease, transform 0.1s ease;
}
.sxng-ai-btn:hover {
  border-color: var(--sxng-ai-accent);
  background: var(--sxng-ai-accent-soft);
}
.sxng-ai-btn-primary {
  background: var(--sxng-ai-accent) !important;
  color: #ffffff !important;
  border-color: transparent !important;
  font-weight: 600;
}
html.theme-dark .sxng-ai-btn-primary {
  color: #0f172a !important;
}
.sxng-ai-btn-primary:hover {
  opacity: 0.92;
}
.sxng-ai-results-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  margin: 0.5rem 0 1rem 0;
  padding: 0.55rem 0.85rem;
  border-radius: 0.6rem;
  border: 1px solid var(--sxng-ai-border);
  background: var(--sxng-ai-bg-card);
  font-size: 0.82rem;
  grid-column: 1 / -1;
}
.sxng-ai-results-bar-left,
.sxng-ai-results-bar-right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
}
.sxng-ai-token-pill {
  display: inline-flex;
  align-items: center;
  padding: 0.18rem 0.55rem;
  border-radius: 999px;
  font-size: 0.75rem;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  background: var(--sxng-ai-accent-soft);
  color: var(--sxng-ai-accent);
  font-weight: 600;
}
.sxng-ai-deep-drawer {
  display: none;
  margin: 0 0 1.2rem 0;
  padding: 0.9rem 1rem;
  border-radius: 0.65rem;
  border: 1px solid var(--sxng-ai-accent);
  background: var(--sxng-ai-bg-card);
  grid-column: 1 / -1;
}
.sxng-ai-deep-drawer.open {
  display: block;
}
.sxng-ai-deep-pre {
  max-height: 22rem;
  overflow: auto;
  padding: 0.75rem;
  margin-top: 0.55rem;
  border-radius: 0.45rem;
  border: 1px solid var(--sxng-ai-border);
  background: rgba(0, 0, 0, 0.04);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.79rem;
  white-space: pre-wrap;
  word-break: break-word;
}
.sxng-ai-inline-action {
  display: inline-flex;
  align-items: center;
  gap: 0.2rem;
  margin-left: 0.45rem;
  padding: 0.1rem 0.45rem;
  border-radius: 0.35rem;
  border: 1px solid var(--sxng-ai-border);
  background: transparent;
  color: inherit;
  font-size: 0.74rem;
  cursor: pointer;
}
.sxng-ai-inline-action:hover {
  border-color: var(--sxng-ai-accent);
  color: var(--sxng-ai-accent);
}
.sxng-ai-btn:focus-visible,
.sxng-ai-inline-action:focus-visible,
.link_on_top_ai:focus-visible {
  outline: 2px solid var(--sxng-ai-accent);
  outline-offset: 2px;
}
.sxng-ai-scrape-box {
  margin-top: 0.55rem;
  padding: 0.65rem 0.8rem;
  border-radius: 0.45rem;
  border: 1px solid var(--sxng-ai-border);
  background: var(--sxng-ai-bg-card);
  font-size: 0.82rem;
}
.sxng-ai-scrape-box pre {
  max-height: 15rem;
  overflow: auto;
  margin: 0.45rem 0 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.78rem;
}
"""

SIMPLE_EMBED_JS = """/* SearXNG Next — Progressive AI Enhancement for Simple Theme */
(function () {
  'use strict';

  var _embedScript = document.currentScript;
  var _rawBase = (_embedScript && _embedScript.getAttribute('data-base-url')) || '';
  var _basePrefix = _rawBase.replace(/\\/+$/, '');

  function escapeHtml(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function estimateTokens(text) {
    if (!text) return 0;
    var cjk = (text.match(/[\\u3000-\\u303f\\u3040-\\u30ff\\u3400-\\u4dbf\\u4e00-\\u9fff\\uac00-\\ud7af\\uff00-\\uffef]/g) || []).length;
    var other = text.length - cjk;
    return Math.round(cjk / 1.5 + other / 4.0);
  }

  function copyText(text, btn, doneLabel) {
    if (btn && btn.dataset && btn.dataset.copying === '1') return;
    var orig = btn ? btn.innerHTML : '';
    if (btn && btn.dataset) btn.dataset.copying = '1';
    var finish = function () {
      if (!btn) return;
      btn.innerHTML = doneLabel || '✅ コピー完了';
      setTimeout(function () {
        btn.innerHTML = orig;
        if (btn.dataset) delete btn.dataset.copying;
      }, 1600);
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(finish).catch(function () {
        fallbackCopy(text);
        finish();
      });
    } else {
      fallbackCopy(text);
      finish();
    }
  }

  function fallbackCopy(text) {
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand('copy'); } catch (e) {}
    document.body.removeChild(ta);
  }

  function collectPageResults() {
    var qInput = document.getElementById('q');
    var query = qInput ? qInput.value.trim() : '';
    var articles = document.querySelectorAll('#urls article.result');
    var items = [];
    articles.forEach(function (art, idx) {
      var h3a = art.querySelector('h3 a');
      var urlLink = art.querySelector('a.url_header') || h3a;
      var contentEl = art.querySelector('p.content');
      var scrapedEl = art.querySelector('.sxng-ai-scrape-content');
      var enginesEls = art.querySelectorAll('.engines span');
      var engines = [];
      enginesEls.forEach(function (s) {
        if (!s.classList.contains('sxng-ai-inline-action')) {
          engines.push(s.textContent.trim());
        }
      });
      if (h3a && urlLink) {
        items.push({
          rank: idx + 1,
          title: h3a.textContent.trim(),
          url: urlLink.href,
          content: contentEl ? contentEl.textContent.trim() : '',
          scraped: scrapedEl ? scrapedEl.textContent.trim() : '',
          source: engines.join(', ')
        });
      }
    });
    return { query: query, items: items };
  }

  function escapeMdLink(title, url) {
    var safeTitle = String(title || url || '')
      .replace(/[\\r\\n]+/g, ' ')
      .replace(/\\\\/g, '\\\\\\\\')
      .replace(/\\[/g, '\\\\[')
      .replace(/\\]/g, '\\\\]');
    var safeUrl = String(url || '').trim().replace(/\\(/g, '%28').replace(/\\)/g, '%29').replace(/\\s+/g, '%20');
    return { title: safeTitle, url: safeUrl };
  }

  function escapeInlineCode(text) {
    var clean = String(text == null ? '' : text).replace(/[\\r\\n]+/g, ' ').replace(/`/g, '\\\\`');
    return '`' + clean + '`';
  }

  function formatBlockquote(text) {
    var lines = String(text == null ? '' : text).replace(/\\r\\n?/g, '\\n').split('\\n');
    return lines.map(function (ln) { return '> ' + ln; }).join('\\n');
  }

  function fetchWithTimeout(url, timeoutMs) {
    var ctrl = new AbortController();
    var timer = setTimeout(function () {
      try { ctrl.abort(); } catch (e) {}
    }, timeoutMs || 25000);
    return fetch(url, { signal: ctrl.signal }).finally(function () {
      clearTimeout(timer);
    });
  }

  function buildPageMarkdown(asPrompt) {
    var data = collectPageResults();
    var lines = ['## Web Search Results: ' + escapeInlineCode(data.query) + '\\n'];
    var ansEls = document.querySelectorAll('#answers .answer');
    ansEls.forEach(function (a) {
      lines.push(formatBlockquote('💡 **Direct Answer**: ' + a.textContent.trim()) + '\\n');
    });
    data.items.forEach(function (it) {
      var src = it.source ? ' ' + escapeInlineCode('[' + it.source + ']') : '';
      var safe = escapeMdLink(it.title, it.url);
      lines.push('### [' + it.rank + '] [' + safe.title + '](' + safe.url + ')' + src);
      if (it.scraped) {
        lines.push('> **抽出本文**:\\n' + formatBlockquote(it.scraped) + '\\n');
      } else if (it.content) {
        lines.push(formatBlockquote(it.content) + '\\n');
      }
    });
    var md = lines.join('\\n').trim();
    if (asPrompt) {
      return (
        '以下のWeb検索結果（引用番号 [1]〜）を根拠として、質問に正確かつ詳細に回答してください。\\n\\n' +
        '## 質問\\n' + data.query + '\\n\\n## 検索コンテキスト\\n' + md
      );
    }
    return md;
  }

  function enhanceSearchResultsPage() {
    var resultsDiv = document.getElementById('results');
    if (!resultsDiv) return;

    var articles = document.querySelectorAll('#urls article.result');
    articles.forEach(function (art) {
      if (art.dataset.sxngAiEnhanced === '1') return;
      art.dataset.sxngAiEnhanced = '1';

      var h3a = art.querySelector('h3 a');
      var urlLink = art.querySelector('a.url_header') || h3a;
      if (!urlLink || !urlLink.href) return;
      var targetUrl = urlLink.href;
      var titleText = h3a ? h3a.textContent.trim() : targetUrl;
      var contentEl = art.querySelector('p.content');
      var snippetText = contentEl ? contentEl.textContent.trim() : '';

      var enginesBar = art.querySelector('.engines');
      if (!enginesBar) return;

      var scrapeBtn = document.createElement('button');
      scrapeBtn.type = 'button';
      scrapeBtn.className = 'sxng-ai-inline-action';
      scrapeBtn.innerHTML = '📄 本文抽出';
      scrapeBtn.title = 'このURLの本文を抽出してプレビュー (/scrape)';
      scrapeBtn.setAttribute('aria-expanded', 'false');

      var citeBtn = document.createElement('button');
      citeBtn.type = 'button';
      citeBtn.className = 'sxng-ai-inline-action';
      citeBtn.innerHTML = '📋 引用コピー';
      citeBtn.title = 'AIプロンプト用にMarkdown引用形式でコピー';

      citeBtn.addEventListener('click', function () {
        var safe = escapeMdLink(titleText, targetUrl);
        var md = '### [' + safe.title + '](' + safe.url + ')\\n' + (snippetText ? formatBlockquote(snippetText) : '');
        copyText(md, citeBtn, '✅ 引用コピー済');
      });

      scrapeBtn.addEventListener('click', function () {
        var existingBox = art.querySelector('.sxng-ai-scrape-box');
        if (existingBox && existingBox.dataset.loading === '1') {
          return;
        }
        if (existingBox && existingBox.dataset.failed !== '1') {
          var isHidden = existingBox.style.display === 'none';
          existingBox.style.display = isHidden ? 'block' : 'none';
          scrapeBtn.setAttribute('aria-expanded', isHidden ? 'true' : 'false');
          return;
        }
        if (existingBox && existingBox.dataset.failed === '1' && existingBox.style.display !== 'none' && existingBox.dataset.closedByUser !== '1') {
          existingBox.style.display = 'none';
          existingBox.dataset.closedByUser = '1';
          scrapeBtn.setAttribute('aria-expanded', 'false');
          return;
        }
        var box = existingBox || document.createElement('div');
        box.className = 'sxng-ai-scrape-box';
        box.dataset.failed = '0';
        box.dataset.loading = '1';
        delete box.dataset.closedByUser;
        box.style.display = 'block';
        box.innerHTML = '<span>⏳ 本文を抽出中 (trafilatura)...</span>';
        if (!existingBox) {
          art.appendChild(box);
        }
        scrapeBtn.disabled = true;
        scrapeBtn.setAttribute('aria-expanded', 'true');

        var qInput = document.getElementById('q');
        var qVal = qInput ? qInput.value.trim() : '';
        var apiUrl = _basePrefix + '/api/scrape_analyze?url=' + encodeURIComponent(targetUrl) + '&q=' + encodeURIComponent(qVal) + '&max_length=6000';
        fetchWithTimeout(apiUrl, 25000)
          .then(function (r) {
            if (!r.ok) {
              return r.text().then(function (txt) {
                var msg = 'HTTP ' + r.status;
                try { var p = JSON.parse(txt); if (p && p.error) msg = p.error; } catch (e) {}
                var err = new Error(msg);
                err.status = r.status;
                throw err;
              });
            }
            return r.json();
          })
          .then(function (res) {
            box.dataset.loading = '0';
            scrapeBtn.disabled = false;
            if (res.error) {
              box.dataset.failed = '1';
              box.innerHTML = '';
              var errRow = document.createElement('div');
              errRow.style.display = 'flex';
              errRow.style.justifyContent = 'space-between';
              errRow.style.alignItems = 'center';
              var errSpan = document.createElement('span');
              errSpan.style.color = '#ef4444';
              errSpan.textContent = '⚠️ ' + String(res.error);
              var closeErrBtn = document.createElement('button');
              closeErrBtn.type = 'button';
              closeErrBtn.className = 'sxng-ai-inline-action';
              closeErrBtn.textContent = '閉じる';
              closeErrBtn.addEventListener('click', function () {
                box.style.display = 'none';
                box.dataset.closedByUser = '1';
                scrapeBtn.setAttribute('aria-expanded', 'false');
              });
              errRow.appendChild(errSpan);
              errRow.appendChild(closeErrBtn);
              box.appendChild(errRow);
              return;
            }
            box.dataset.failed = '0';
            var tok = res.estimated_tokens || estimateTokens(res.content || '');
            box.innerHTML = '';
            var header = document.createElement('div');
            header.style.display = 'flex';
            header.style.justifyContent = 'space-between';
            header.style.alignItems = 'center';
            header.style.gap = '0.5rem';

            var meta = document.createElement('span');
            meta.innerHTML = '<strong>📄 抽出本文</strong> <span class="sxng-ai-token-pill">' +
              escapeHtml(res.char_count || 0) + ' chars / ~' + escapeHtml(tok) + ' tokens</span>';

            var copyExtractedBtn = document.createElement('button');
            copyExtractedBtn.type = 'button';
            copyExtractedBtn.className = 'sxng-ai-inline-action';
            copyExtractedBtn.innerHTML = '📋 本文Markdownをコピー';
            copyExtractedBtn.addEventListener('click', function () {
              copyText(res.markdown || res.content || '', copyExtractedBtn, '✅ コピー完了');
            });

            header.appendChild(meta);
            header.appendChild(copyExtractedBtn);
            box.appendChild(header);

            var pre = document.createElement('pre');
            pre.className = 'sxng-ai-scrape-content';
            pre.textContent = res.content || '';
            box.appendChild(pre);
            updateTokenCounter();
          })
          .catch(function (err) {
            box.dataset.loading = '0';
            scrapeBtn.disabled = false;
            box.dataset.failed = '1';
            var label = (err && typeof err.status === 'number') ? '抽出エラー: ' : (err && err.name === 'AbortError' ? 'タイムアウト: ' : '通信エラー: ');
            var msg = (err && err.message) ? err.message : String(err || 'Unknown error');
            box.innerHTML = '';
            var errRow = document.createElement('div');
            errRow.style.display = 'flex';
            errRow.style.justifyContent = 'space-between';
            errRow.style.alignItems = 'center';
            var errSpan = document.createElement('span');
            errSpan.style.color = '#ef4444';
            errSpan.textContent = '⚠️ ' + label + msg;
            var closeErrBtn = document.createElement('button');
            closeErrBtn.type = 'button';
            closeErrBtn.className = 'sxng-ai-inline-action';
            closeErrBtn.textContent = '閉じる';
            closeErrBtn.addEventListener('click', function () {
              box.style.display = 'none';
              box.dataset.closedByUser = '1';
              scrapeBtn.setAttribute('aria-expanded', 'false');
            });
            errRow.appendChild(errSpan);
            errRow.appendChild(closeErrBtn);
            box.appendChild(errRow);
          });
      });

      enginesBar.appendChild(scrapeBtn);
      enginesBar.appendChild(citeBtn);
    });

    function updateTokenCounter() {
      var pill = document.getElementById('sxng-ai-page-tokens');
      if (!pill) return;
      var md = buildPageMarkdown(false);
      var tok = estimateTokens(md);
      pill.textContent = '~' + tok + ' tokens';
    }

    var copyMdBtn = document.getElementById('sxng-ai-copy-md-btn');
    if (copyMdBtn) {
      copyMdBtn.addEventListener('click', function () {
        copyText(buildPageMarkdown(false), copyMdBtn, '✅ Markdownコピー済');
      });
    }

    var copyPromptBtn = document.getElementById('sxng-ai-copy-prompt-btn');
    if (copyPromptBtn) {
      copyPromptBtn.addEventListener('click', function () {
        copyText(buildPageMarkdown(true), copyPromptBtn, '✅ プロンプトコピー済');
      });
    }

    var inlineDeepBtn = document.getElementById('sxng-ai-inline-deep-btn');
    var deepDrawer = document.getElementById('sxng-ai-deep-drawer');
    if (inlineDeepBtn && deepDrawer) {
      inlineDeepBtn.setAttribute('aria-expanded', 'false');
      inlineDeepBtn.setAttribute('aria-controls', 'sxng-ai-deep-drawer');
      inlineDeepBtn.addEventListener('click', function () {
        if (deepDrawer.dataset.loading === '1') return;
        if (deepDrawer.classList.contains('open') && deepDrawer.dataset.loaded === '1') {
          deepDrawer.classList.remove('open');
          inlineDeepBtn.setAttribute('aria-expanded', 'false');
          return;
        }
        deepDrawer.classList.add('open');
        inlineDeepBtn.setAttribute('aria-expanded', 'true');
        if (deepDrawer.dataset.loaded === '1') return;

        var bar = document.getElementById('sxng-ai-results-bar');
        var q = (bar && bar.dataset.query) || (document.getElementById('q') ? document.getElementById('q').value : '');
        if (!q) {
          deepDrawer.innerHTML = '<div class="sxng-ai-error">⚠️ 検索クエリが取得できませんでした。</div>';
          return;
        }

        deepDrawer.dataset.loading = '1';
        inlineDeepBtn.disabled = true;
        deepDrawer.innerHTML = '<div>⚡ <strong>Agentic Deep Search 実行中...</strong> (並列本文抽出 + BM25 ハイライト + ドメイン評価)</div>';
        fetchWithTimeout(_basePrefix + '/deep_search?q=' + encodeURIComponent(q) + '&depth=advanced&max_results=5&max_tokens=3000', 25000)
          .then(function (r) {
            if (!r.ok) {
              return r.text().then(function (txt) {
                var msg = 'HTTP ' + r.status;
                try { var p = JSON.parse(txt); if (p && p.error) msg = p.error; } catch (e) {}
                var err = new Error(msg);
                err.status = r.status;
                throw err;
              });
            }
            return r.json();
          })
          .then(function (res) {
            deepDrawer.dataset.loading = '0';
            inlineDeepBtn.disabled = false;
            if (res.error) {
              deepDrawer.innerHTML = '<div class="sxng-ai-error">⚠️ ' + escapeHtml(res.error) + '</div>';
              return;
            }
            deepDrawer.dataset.loaded = '1';
            deepDrawer.innerHTML = '';

            var topRow = document.createElement('div');
            topRow.style.display = 'flex';
            topRow.style.flexWrap = 'wrap';
            topRow.style.justifyContent = 'space-between';
            topRow.style.alignItems = 'center';
            topRow.style.gap = '0.5rem';

            var titleSpan = document.createElement('div');
            titleSpan.innerHTML = '<strong>⚡ Deep Search 完了</strong> ' +
              '<span class="sxng-ai-token-pill">Intent: ' + escapeHtml(res.intent || 'general') + '</span> ' +
              '<span class="sxng-ai-token-pill">~' + escapeHtml(res.estimated_tokens || 0) + ' tokens</span> ' +
              '<span class="sxng-ai-token-pill">' + escapeHtml(res.elapsed_ms || 0) + ' ms</span>';

            var btnGroup = document.createElement('div');
            btnGroup.style.display = 'flex';
            btnGroup.style.gap = '0.4rem';

            var copyDeepBtn = document.createElement('button');
            copyDeepBtn.type = 'button';
            copyDeepBtn.className = 'sxng-ai-btn sxng-ai-btn-primary';
            copyDeepBtn.innerHTML = '📋 Deep Search Markdownをコピー';
            copyDeepBtn.addEventListener('click', function () {
              copyText(res.markdown || '', copyDeepBtn, '✅ コピー完了');
            });

            var openWsLink = document.createElement('a');
            openWsLink.className = 'sxng-ai-btn';
            openWsLink.href = _basePrefix + '/ai?q=' + encodeURIComponent(q) + '&mode=deep';
            openWsLink.innerHTML = '🚀 AI Workspace で詳細表示';

            btnGroup.appendChild(copyDeepBtn);
            btnGroup.appendChild(openWsLink);
            topRow.appendChild(titleSpan);
            topRow.appendChild(btnGroup);
            deepDrawer.appendChild(topRow);

            var pre = document.createElement('pre');
            pre.className = 'sxng-ai-deep-pre';
            pre.textContent = res.markdown || '';
            deepDrawer.appendChild(pre);
          })
          .catch(function (err) {
            deepDrawer.dataset.loading = '0';
            inlineDeepBtn.disabled = false;
            var label = (err && typeof err.status === 'number') ? 'Deep Search エラー: ' : 'Deep Search 通信エラー: ';
            var msg = (err && err.message) ? err.message : String(err || 'Unknown error');
            deepDrawer.innerHTML = '<div class="sxng-ai-error">⚠️ ' + label + escapeHtml(msg) + '</div>';
          });
      });
    }

    updateTokenCounter();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', enhanceSearchResultsPage);
  } else {
    enhanceSearchResultsPage();
  }
})();
"""


# ---------------------------------------------------------------------------
# Dedicated SearXNG Next AI Workspace HTML (`/ai`)
# ---------------------------------------------------------------------------


def _load_ai_workspace_html() -> str:
    """Load AI Workspace HTML from tools/webui component files, falling back to embedded string.

    Never raises: this runs at import time, so a locked/partial file (common on
    Windows while editors or sync tools hold handles) must not crash webapp
    startup. Any read failure falls back to the embedded copy.
    """
    webui_dir = os.path.join(TOOLS_DIR, "webui")
    css_path = os.path.join(webui_dir, "styles.css")
    body_path = os.path.join(webui_dir, "body.html")
    js_path = os.path.join(webui_dir, "app.js")
    tmpl_path = os.path.join(webui_dir, "template.html")

    if os.path.isfile(css_path) and os.path.isfile(body_path) and os.path.isfile(js_path) and os.path.isfile(tmpl_path):
        try:
            with open(css_path, encoding="utf-8") as f:
                css_content = f.read()
            with open(body_path, encoding="utf-8") as f:
                body_content = f.read()
            with open(js_path, encoding="utf-8") as f:
                js_content = f.read()
            with open(tmpl_path, encoding="utf-8") as f:
                tmpl_content = f.read()
            replacements = {"{{ CSS }}": css_content, "{{ BODY }}": body_content, "{{ JS }}": js_content}
            pat = re.compile(r"\{\{\s*(?:CSS|BODY|JS)\s*\}\}")
            return pat.sub(lambda m: replacements["{{ " + m.group(0)[2:-2].strip() + " }}"], tmpl_content)
        except (OSError, UnicodeDecodeError) as exc:
            # Keep the server bootable; the embedded snapshot is refreshed by
            # tools/webui/bundle.py on every build. A source file saved in a
            # non-UTF-8 encoding raises UnicodeDecodeError (a ValueError, not an
            # OSError) and is just as unusable as a locked file: both must fall
            # back here instead of aborting the import that assigns
            # AI_WORKSPACE_HTML.
            logger.warning("Failed to load tools/webui sources (%s); using embedded workspace HTML", exc)

    return _EMBEDDED_AI_WORKSPACE_HTML


_EMBEDDED_AI_WORKSPACE_HTML = r"""<!DOCTYPE html>
<html lang="ja" data-theme="dark">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="referrer" content="no-referrer">
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27 viewBox=%270 0 24 24%27 fill=%27none%27 stroke=%27%234f46e5%27 stroke-width=%272.2%27 stroke-linecap=%27round%27 stroke-linejoin=%27round%27%3E%3Cpath d=%27m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z%27/%3E%3C/svg%3E">
  <title>SearXNG Next — AI Search &amp; Context Studio</title>
  <style>
/* ==========================================================================
   SearXNG Next AI-First Studio Stylesheet (Modern Minimal Design System)
   ========================================================================== */

:root, [data-theme="dark"] {
  color-scheme: dark;
  --bg-base: #0b0f19;
  --bg-surface: #111827;
  --bg-elevated: #1e293b;
  --bg-input: #0f172a;
  --border-color: #26334d;
  --border-hover: #4f46e5;
  --text-main: #f1f5f9;
  --text-secondary: #94a3b8;
  --text-muted: #8494ac;
  --accent: #4f46e5;
  --accent-hover: #4338ca;
  --accent-text: #a5b4fc;
  --accent-soft: rgba(99, 102, 241, 0.14);
  --emerald: #10b981;
  --emerald-soft: rgba(16, 185, 129, 0.14);
  --amber: #f59e0b;
  --amber-soft: rgba(245, 158, 11, 0.14);
  --danger: #dc2626;
  --danger-text: #f87171;
  --danger-soft: rgba(239, 68, 68, 0.14);
  --shadow: 0 8px 24px rgba(0, 0, 0, 0.32);
}
[data-theme="light"] {
  color-scheme: light;
  --bg-base: #f8fafc;
  --bg-surface: #ffffff;
  --bg-elevated: #f1f5f9;
  --bg-input: #ffffff;
  --border-color: #e2e8f0;
  --border-hover: #4f46e5;
  --text-main: #0f172a;
  --text-secondary: #475569;
  --text-muted: #475569;
  --accent: #4f46e5;
  --accent-hover: #4338ca;
  --accent-text: #4338ca;
  --accent-soft: rgba(79, 70, 229, 0.09);
  --emerald: #047857;
  --emerald-soft: rgba(5, 150, 105, 0.10);
  --amber: #92400e;
  --amber-soft: rgba(180, 83, 9, 0.10);
  --danger: #dc2626;
  --danger-text: #b91c1c;
  --danger-soft: rgba(220, 38, 38, 0.10);
  --shadow: 0 6px 20px rgba(15, 23, 42, 0.06);
}
[hidden] { display: none !important; }
.sr-only {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Hiragino Sans", "Noto Sans JP", sans-serif;
  background: var(--bg-base);
  color: var(--text-main);
  line-height: 1.55;
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}
a { color: var(--accent-text); text-decoration: none; }
a:hover { text-decoration: underline; }

/* Skip Link */
.skip-link {
  position: absolute;
  top: -999px;
  left: 1rem;
  z-index: 1000;
  padding: 0.5rem 1rem;
  background: var(--accent);
  color: #fff;
  border-radius: 0.4rem;
  font-weight: 700;
  text-decoration: none;
}
.skip-link:focus {
  top: 1rem;
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

/* Minimal Vector Icons (Zero-Dependency SVG) */
.ui-icon {
  width: 1rem;
  height: 1rem;
  display: inline-block;
  vertical-align: -0.15em;
  stroke-width: 2;
  stroke: currentColor;
  fill: none;
  flex-shrink: 0;
}
.ui-icon-sm { width: 0.82rem; height: 0.82rem; }
.icon-emerald { color: var(--emerald); }
.icon-amber { color: var(--amber); }
.icon-danger { color: var(--danger-text); }

/* Top Header */
header.topbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  padding: 0.75rem 1.4rem;
  background: var(--bg-surface);
  border-bottom: 1px solid var(--border-color);
  position: sticky;
  top: 0;
  z-index: 50;
}
header.topbar nav {
  min-width: 0;
  max-width: 100%;
}
.brand-group {
  display: flex;
  align-items: center;
  gap: 0.65rem;
}
.brand-logo {
  font-weight: 800;
  font-size: 1.12rem;
  letter-spacing: -0.02em;
  color: var(--text-main);
  display: flex;
  align-items: center;
  gap: 0.45rem;
  text-decoration: none !important;
}
.brand-logo .ui-icon {
  color: var(--accent-text);
  width: 1.15rem;
  height: 1.15rem;
}
.brand-badge {
  font-size: 0.72rem;
  font-weight: 700;
  padding: 0.16rem 0.55rem;
  border-radius: 999px;
  background: var(--accent-soft);
  color: var(--accent-text);
  border: 1px solid var(--border-color);
}
.status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--emerald);
  display: inline-block;
  box-shadow: 0 0 8px var(--emerald);
}
.status-dot.is-error {
  background: var(--danger);
  box-shadow: 0 0 8px var(--danger);
}
.nav-tabs {
  display: flex;
  align-items: center;
  gap: 0.25rem;
  background: var(--bg-elevated);
  padding: 0.25rem;
  border-radius: 0.55rem;
  border: 1px solid var(--border-color);
}
.nav-tab {
  background: transparent;
  border: none;
  color: var(--text-secondary);
  padding: 0.38rem 0.85rem;
  border-radius: 0.4rem;
  font-size: 0.84rem;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s ease;
  display: inline-flex;
  align-items: center;
  gap: 0.4rem;
}
.nav-tab:hover {
  color: var(--text-main);
}
.nav-tab.active {
  background: var(--bg-surface);
  color: var(--text-main);
  box-shadow: 0 1px 3px rgba(0,0,0,0.18);
}
.nav-tab:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}
.header-actions {
  display: flex;
  align-items: center;
  gap: 0.5rem;
}

/* Buttons */
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 0.35rem;
  padding: 0.45rem 0.9rem;
  border-radius: 0.45rem;
  font-size: 0.82rem;
  font-weight: 600;
  cursor: pointer;
  border: 1px solid var(--border-color);
  background: var(--bg-elevated);
  color: var(--text-main);
  transition: all 0.15s ease;
  text-decoration: none;
}
.btn:hover {
  background: var(--bg-surface);
  border-color: var(--border-hover);
}
.btn:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}
.btn-primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}
.btn-primary:hover {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
  color: #ffffff;
}
.btn-sm {
  padding: 0.32rem 0.65rem;
  font-size: 0.76rem;
}
.run-btn {
  padding: 0.72rem 1.25rem;
  font-size: 0.9rem;
}
.btn-push-end { margin-left: auto; }
.copy-offscreen {
  position: fixed;
  top: 0;
  left: 0;
  opacity: 0;
  pointer-events: none;
}
.text-muted { color: var(--text-muted); }
.text-danger { color: var(--danger-text); }
.text-amber { color: var(--amber); }
.grid-msg {
  grid-column: 1 / -1;
  text-align: center;
  padding: 2rem;
}
.hl-section-title {
  font-weight: 700;
  font-size: 0.84rem;
  margin: 0.5rem 0 0.3rem;
}
.card-left-meta {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  min-width: 0;
}
.card-badge-group {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
}
.classic-telemetry-pill {
  margin-bottom: 0.75rem;
  font-size: 0.8rem;
  color: var(--text-muted);
}
.stat-value-amber { color: var(--amber); }
.stat-value-emerald { color: var(--emerald); }
.context-title { font-size: 0.88rem; }
.context-header-actions { display: flex; gap: 0.35rem; }
.pref-select { min-width: 14rem; }
.settings-actions-row {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 0.6rem;
  margin-top: 0.5rem;
}
.opt-group-grow { flex: 1; flex-wrap: wrap; }
.opt-group-end { margin-left: auto; }
.opt-cat-label {
  font-weight: 600;
  font-size: 0.78rem;
  color: var(--text-muted);
  margin-right: 0.2rem;
}
.preset-chips-flush { margin-left: 0; }
.opt-scrape-input { width: 100%; max-width: 24rem; }
.engine-status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  display: inline-block;
  flex-shrink: 0;
  background: var(--text-muted);
}
.engine-status-dot.dot-online { background: var(--emerald); }
.engine-status-dot.dot-suspended { background: var(--amber); }
.engine-status-dot.dot-disabled { background: var(--text-muted); }
.pill-bang { font-size: 0.7rem; }
.footer-link-btn {
  background: transparent;
  border: none;
  color: var(--accent-text);
  font: inherit;
  cursor: pointer;
  padding: 0;
  text-decoration: underline;
}
.footer-link-btn:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

/* Main Container */
main.workspace {
  flex: 1;
  padding: 1.25rem 1.4rem 3rem;
  max-width: 1440px;
  width: 100%;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 1rem;
}

/* Search Panel */
.search-panel {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.75rem;
  padding: 1rem 1.25rem;
  box-shadow: var(--shadow);
  position: relative;
}
.search-bar-row {
  display: flex;
  gap: 0.6rem;
  align-items: center;
}
.search-input-wrap {
  flex: 1;
  position: relative;
  display: flex;
  align-items: center;
}
.search-input-wrap .search-icon-left {
  position: absolute;
  left: 0.85rem;
  color: var(--text-secondary);
  pointer-events: none;
}
.search-input {
  width: 100%;
  padding: 0.72rem 4rem 0.72rem 2.45rem;
  background: var(--bg-input);
  border: 1px solid var(--border-color);
  border-radius: 0.5rem;
  color: var(--text-main);
  font-size: 0.94rem;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.search-input:focus {
  outline: none;
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft);
}
.kbd-hint {
  position: absolute;
  right: 0.75rem;
  font-size: 0.72rem;
  color: var(--text-secondary);
  background: var(--bg-elevated);
  border: 1px solid var(--border-color);
  padding: 0.15rem 0.4rem;
  border-radius: 0.25rem;
  pointer-events: none;
}

/* Autocomplete Suggest Box */
.suggest-box {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  right: 0;
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.5rem;
  box-shadow: 0 12px 28px rgba(0,0,0,0.36);
  z-index: 60;
  max-height: 280px;
  overflow-y: auto;
  display: none;
}
.suggest-box.show { display: block; }
.suggest-item {
  padding: 0.6rem 1rem;
  cursor: pointer;
  font-size: 0.86rem;
  color: var(--text-main);
  display: flex;
  align-items: center;
  gap: 0.6rem;
  border-bottom: 1px solid var(--border-color);
  transition: background 0.12s ease, color 0.12s ease;
}
.suggest-item:last-child {
  border-bottom: none;
}
.suggest-item span {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.suggest-item .ui-icon {
  color: var(--text-secondary);
  flex-shrink: 0;
  transition: color 0.12s ease;
}
.suggest-item:hover, .suggest-item.active {
  background: var(--accent-soft);
  color: var(--accent-text);
}
.suggest-item:hover .ui-icon, .suggest-item.active .ui-icon {
  color: var(--accent-text);
}

/* Recent Searches */
.recent-searches-wrap {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.4rem;
  margin-top: 0.55rem;
  font-size: 0.76rem;
}
.recent-label {
  color: var(--text-secondary);
  font-weight: 600;
  margin-right: 0.2rem;
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
}
.recent-chip {
  background: var(--bg-elevated);
  border: 1px solid var(--border-color);
  color: var(--text-secondary);
  border-radius: 999px;
  padding: 0.16rem 0.6rem;
  font-size: 0.74rem;
  cursor: pointer;
  transition: all 0.12s ease;
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
}
.recent-chip:hover {
  border-color: var(--accent);
  color: var(--text-main);
  background: var(--accent-soft);
}
.recent-clear-btn {
  background: transparent;
  border: none;
  color: var(--text-secondary);
  cursor: pointer;
  font-size: 0.72rem;
  margin-left: 0.2rem;
  text-decoration: underline;
}
.recent-clear-btn:hover { color: var(--danger-text); }

/* Options Row */
.options-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.65rem;
  margin-top: 0.75rem;
  padding-top: 0.75rem;
  border-top: 1px solid var(--border-color);
}
.opt-group {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  font-size: 0.8rem;
  color: var(--text-secondary);
}
.opt-select, .opt-input {
  background: var(--bg-input);
  border: 1px solid var(--border-color);
  color: var(--text-main);
  border-radius: 0.4rem;
  padding: 0.32rem 0.6rem;
  font-size: 0.8rem;
}
.opt-select:focus-visible, .opt-input:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
  border-color: var(--accent);
}
.opt-input { min-width: 11rem; }

/* Preset Chips (Subtractive, Clean Style) */
.preset-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  margin-left: auto;
}
.chip {
  background: var(--bg-elevated);
  border: 1px solid var(--border-color);
  color: var(--text-secondary);
  font-size: 0.76rem;
  font-weight: 500;
  padding: 0.22rem 0.6rem;
  border-radius: 0.35rem;
  cursor: pointer;
  transition: all 0.12s ease;
}
.chip:hover {
  background: var(--bg-surface);
  color: var(--text-main);
  border-color: var(--accent);
}

/* Classic Category Pills */
.cat-btn {
  background: var(--bg-elevated);
  border: 1px solid var(--border-color);
  color: var(--text-secondary);
  font-size: 0.76rem;
  font-weight: 500;
  padding: 0.22rem 0.65rem;
  border-radius: 999px;
  cursor: pointer;
  transition: all 0.15s ease;
}
.cat-btn:hover {
  color: var(--text-main);
  border-color: var(--accent);
}
.cat-btn.active {
  background: var(--accent-soft);
  color: var(--accent-text);
  border-color: var(--accent);
  font-weight: 700;
}
.cat-btn:focus-visible {
  outline: 2px solid var(--accent);
}

/* Pills & Badges */
.pill {
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  font-size: 0.72rem;
  font-weight: 600;
  padding: 0.14rem 0.5rem;
  border-radius: 999px;
  background: var(--bg-elevated);
  color: var(--text-secondary);
  border: 1px solid var(--border-color);
}
.pill-accent {
  background: var(--accent-soft);
  color: var(--accent-text);
  border-color: rgba(99, 102, 241, 0.3);
}
.pill-emerald {
  background: var(--emerald-soft);
  color: var(--emerald);
  border-color: rgba(16, 185, 129, 0.3);
}
.pill-amber {
  background: var(--amber-soft);
  color: var(--amber);
  border-color: rgba(245, 158, 11, 0.3);
}

/* Telemetry Ribbon */
.telemetry-bar {
  display: none;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem;
  padding: 0.55rem 0.85rem;
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.55rem;
  opacity: 0;
  transform: translateY(-4px);
  transition: opacity 0.2s ease, transform 0.2s ease;
  pointer-events: none;
}
.telemetry-bar.visible {
  display: flex;
  opacity: 1;
  transform: translateY(0);
  pointer-events: auto;
}
.telemetry-left, .telemetry-right {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 0.45rem;
}

/* Split Grid Layout (AI Deep Search) */
.split-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.45fr) minmax(360px, 1fr);
  gap: 1.25rem;
  align-items: start;
}

/* Result Cards */
.results-list {
  display: flex;
  flex-direction: column;
  gap: 0.85rem;
  min-width: 0;
}
.result-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.75rem;
  padding: 1.1rem 1.25rem;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
  display: flex;
  flex-direction: column;
  gap: 0.55rem;
  min-width: 0;
}
.result-card:hover {
  border-color: var(--border-hover);
  box-shadow: var(--shadow);
}
.result-card.selected-card {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft);
}
.card-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
  font-size: 0.76rem;
}
.card-rank {
  font-weight: 700;
  color: var(--accent-text);
}
.card-domain-wrap {
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
}
.card-favicon {
  width: 14px;
  height: 14px;
  border-radius: 2px;
  object-fit: contain;
}
.card-domain {
  color: var(--text-secondary);
  font-weight: 500;
}
.card-badges {
  display: flex;
  align-items: center;
  gap: 0.35rem;
}
.card-title {
  font-size: 1.05rem;
  font-weight: 700;
  line-height: 1.35;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.card-title a { color: var(--text-main); }
.card-title a:hover { color: var(--accent-text); }

/* Highlights & Snippets */
.highlight-block {
  font-size: 0.84rem;
  color: var(--text-secondary);
  line-height: 1.55;
  background: var(--bg-elevated);
  border-left: 3px solid var(--accent);
  padding: 0.5rem 0.75rem;
  border-radius: 0 0.4rem 0.4rem 0;
  margin: 0.25rem 0;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.highlight-code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.78rem;
  background: var(--bg-input);
  border: 1px solid var(--border-color);
  padding: 0.6rem 0.75rem;
  border-radius: 0.4rem;
  overflow-x: auto;
  color: var(--emerald);
  margin: 0.25rem 0;
}
.card-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
  margin-top: 0.25rem;
}
.inline-scrape-drawer, .scrape-result-content {
  background: var(--bg-input);
  border: 1px solid var(--border-color);
  border-radius: 0.5rem;
  padding: 0.85rem;
  font-size: 0.82rem;
  line-height: 1.55;
  max-height: 24rem;
  overflow-y: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  word-break: break-word;
  margin-top: 0.4rem;
}
.scrape-result-content {
  max-height: 34rem;
}

/* Skeleton Loading Cards */
@keyframes skeleton-pulse {
  0% { opacity: 0.4; }
  50% { opacity: 0.85; }
  100% { opacity: 0.4; }
}
.skeleton-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.75rem;
  padding: 1.1rem 1.25rem;
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  animation: skeleton-pulse 1.4s ease-in-out infinite;
}
.skeleton-line {
  background: var(--bg-elevated);
  border-radius: 4px;
  height: 0.85rem;
}
.skeleton-line.title { height: 1.25rem; width: 68%; }
.skeleton-line.meta { height: 0.75rem; width: 32%; }
.skeleton-line.body1 { width: 95%; }
.skeleton-line.body2 { width: 85%; }

/* Spinner */
@keyframes spin {
  to { transform: rotate(360deg); }
}
.ui-spinner {
  width: 1rem;
  height: 1rem;
  border: 2px solid var(--border-color);
  border-top-color: var(--accent);
  border-radius: 50%;
  animation: spin 0.8s linear infinite;
  display: inline-block;
  vertical-align: -0.15em;
}

/* Context Panel (AI Studio Right) */
.context-panel {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.75rem;
  padding: 1.1rem 1.25rem;
  display: flex;
  flex-direction: column;
  gap: 0.75rem;
  position: sticky;
  top: 4.5rem;
  max-height: calc(100vh - 5.5rem);
  min-width: 0;
  min-height: 0;
  overflow-y: auto;
}
.ctx-output-panel {
  display: flex;
  flex: 1;
  min-height: 10rem;
}
.context-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.context-tabs {
  display: flex;
  gap: 0.25rem;
  background: var(--bg-elevated);
  padding: 0.2rem;
  border-radius: 0.45rem;
  border: 1px solid var(--border-color);
}
.ctx-tab {
  flex: 1;
  background: transparent;
  border: none;
  color: var(--text-secondary);
  padding: 0.3rem 0.5rem;
  border-radius: 0.35rem;
  font-size: 0.76rem;
  font-weight: 600;
  cursor: pointer;
  text-align: center;
  transition: all 0.15s ease;
}
.ctx-tab:hover { color: var(--text-main); }
.ctx-tab.active {
  background: var(--bg-surface);
  color: var(--text-main);
  box-shadow: 0 1px 2px rgba(0,0,0,0.15);
}
.ctx-tab:focus-visible { outline: 2px solid var(--accent); }
.context-textarea {
  width: 100%;
  flex: 1;
  min-height: 12rem;
  height: 28rem;
  max-height: 100%;
  background: var(--bg-input);
  border: 1px solid var(--border-color);
  border-radius: 0.5rem;
  color: var(--text-main);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.8rem;
  line-height: 1.5;
  padding: 0.75rem;
  resize: vertical;
}
.context-textarea:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; border-color: var(--accent); }

/* Context Markdown Preview Container */
.ctx-preview-container {
  width: 100%;
  height: 28rem;
  background: var(--bg-input);
  border: 1px solid var(--border-color);
  border-radius: 0.5rem;
  color: var(--text-main);
  font-size: 0.82rem;
  line-height: 1.6;
  padding: 0.85rem 1rem;
  overflow-y: auto;
  overflow-wrap: anywhere;
}
.ctx-preview-container h1,
.ctx-preview-container h2,
.ctx-preview-container h3,
.ctx-preview-container h4,
.ctx-preview-container h5,
.ctx-preview-container h6 {
  margin: 0.75rem 0 0.35rem;
  color: var(--accent-text);
  font-weight: 700;
}
.ctx-preview-container h1 { font-size: 1.15rem; }
.ctx-preview-container h2 { font-size: 1.02rem; }
.ctx-preview-container h3 { font-size: 0.92rem; }
.ctx-preview-container h4 { font-size: 0.86rem; }
.ctx-preview-container h5 { font-size: 0.82rem; }
.ctx-preview-container h6 { font-size: 0.78rem; }
.ctx-preview-container p { margin: 0.4rem 0; }
.ctx-preview-container blockquote {
  border-left: 3px solid var(--accent);
  padding: 0.25rem 0.75rem;
  color: var(--text-secondary);
  margin: 0.5rem 0;
  background: var(--bg-elevated);
  border-radius: 0 0.3rem 0.3rem 0;
}
.ctx-preview-container pre {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  padding: 0.6rem;
  border-radius: 0.4rem;
  overflow-x: auto;
  font-size: 0.78rem;
  margin: 0.5rem 0;
}
.ctx-preview-container ul {
  margin: 0.4rem 0;
  padding-left: 1.25rem;
}
.ctx-preview-container hr {
  border: none;
  border-top: 1px solid var(--border-color);
  margin: 0.75rem 0;
}

.token-progress-wrap {
  display: flex;
  flex-direction: column;
  gap: 0.3rem;
  font-size: 0.74rem;
  color: var(--text-secondary);
}
.token-bar-bg {
  width: 100%;
  height: 6px;
  background: var(--bg-elevated);
  border-radius: 999px;
  overflow: hidden;
}
.token-bar-fill {
  height: 100%;
  width: 0%;
  background: var(--accent);
  transition: width 0.3s ease, background 0.3s ease;
}

/* Classic Search Mode View */
.classic-view-wrap {
  max-width: 860px;
  width: 100%;
  margin: 0 auto;
}
.classic-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.75rem;
  padding: 1.1rem 1.3rem;
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  transition: border-color 0.15s ease;
  min-width: 0;
}
.classic-card:hover { border-color: var(--border-hover); }
.classic-card.selected-card {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft);
}
.classic-meta-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.5rem;
}
.classic-url-tag {
  font-size: 0.76rem;
  color: var(--text-secondary);
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.classic-title-link {
  font-size: 1.08rem;
  font-weight: 700;
  color: var(--accent-text);
  text-decoration: none;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.classic-title-link:hover { text-decoration: underline; }
.classic-snippet-text {
  font-size: 0.84rem;
  color: var(--text-secondary);
  line-height: 1.55;
  overflow-wrap: anywhere;
  word-break: break-word;
}
.classic-actions-row {
  display: flex;
  align-items: center;
  gap: 0.45rem;
  margin-top: 0.35rem;
}
.classic-pagination-row {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.75rem;
  margin-top: 1.5rem;
}
.classic-answer-box {
  background: var(--accent-soft);
  border: 1px solid var(--accent);
  border-radius: 0.6rem;
  padding: 0.85rem 1.1rem;
  font-size: 0.86rem;
  line-height: 1.55;
  color: var(--text-main);
  margin-bottom: 0.85rem;
  overflow-wrap: anywhere;
}

/* Image Grid Gallery */
.image-results-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(185px, 1fr));
  gap: 0.85rem;
  margin-top: 0.6rem;
}
.image-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.6rem;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  transition: transform 0.15s ease, border-color 0.15s ease;
}
.image-card:hover {
  transform: translateY(-2px);
  border-color: var(--border-hover);
}
.image-card.selected-card {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft);
}
.image-card-thumb-wrap {
  width: 100%;
  height: 135px;
  background: var(--bg-elevated);
  position: relative;
  overflow: hidden;
  display: block;
  text-decoration: none;
}
.image-card-thumb {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
  transition: transform 0.2s ease;
}
.image-card:hover .image-card-thumb {
  transform: scale(1.03);
}
.image-res-badge {
  position: absolute;
  bottom: 6px;
  right: 6px;
  background: rgba(0, 0, 0, 0.72);
  color: #fff;
  font-size: 0.68rem;
  font-weight: 600;
  padding: 1px 5px;
  border-radius: 4px;
  backdrop-filter: blur(4px);
  pointer-events: none;
}
.image-card-placeholder {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0.3rem;
  color: var(--text-muted);
  font-size: 0.72rem;
  background: var(--bg-elevated);
}
.image-card-placeholder svg {
  width: 1.5rem;
  height: 1.5rem;
  opacity: 0.6;
}
.image-card-body {
  padding: 0.55rem 0.7rem;
  display: flex;
  flex-direction: column;
  gap: 0.2rem;
}
.image-card-title {
  font-size: 0.76rem;
  font-weight: 600;
  line-height: 1.35;
  color: var(--text-main);
  overflow: hidden;
  text-overflow: ellipsis;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.image-card-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-top: 0.15rem;
}
.image-card-domain {
  font-size: 0.7rem;
  color: var(--text-secondary);
}
.image-full-link {
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  transition: color 0.15s ease;
}
.image-full-link:hover {
  color: var(--accent-text);
}

/* Video Results List & Cards */
.video-results-list {
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
  margin-top: 0.6rem;
}
.video-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.75rem;
  padding: 0.85rem;
  display: flex;
  gap: 1.15rem;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.video-card:hover {
  border-color: var(--border-hover);
  box-shadow: var(--shadow);
}
.video-card.selected-card {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px var(--accent-soft);
}
.video-thumb-wrap {
  width: 220px;
  min-width: 220px;
  height: 124px;
  background: var(--bg-elevated);
  border-radius: 0.55rem;
  position: relative;
  overflow: hidden;
  display: block;
  flex-shrink: 0;
  text-decoration: none;
}
.video-thumb-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
  transition: transform 0.2s ease;
}
.video-card:hover .video-thumb-img {
  transform: scale(1.03);
}
.video-thumb-placeholder {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 0.35rem;
  color: var(--text-muted);
  font-size: 0.75rem;
  background: var(--bg-elevated);
}
.video-play-overlay {
  position: absolute;
  top: 50%;
  left: 50%;
  transform: translate(-50%, -50%);
  width: 38px;
  height: 38px;
  background: rgba(0, 0, 0, 0.65);
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  opacity: 0.85;
  transition: all 0.2s ease;
  pointer-events: none;
}
.video-card:hover .video-play-overlay {
  opacity: 1;
  transform: translate(-50%, -50%) scale(1.1);
  background: var(--accent);
}
.video-play-overlay svg {
  width: 16px;
  height: 16px;
  margin-left: 2px;
}
.video-duration-badge {
  position: absolute;
  bottom: 6px;
  right: 6px;
  background: rgba(0, 0, 0, 0.8);
  color: #fff;
  font-size: 0.72rem;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
  letter-spacing: 0.02em;
  pointer-events: none;
}
.video-card-content {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 0.35rem;
}
.video-title-link {
  font-size: 1.05rem;
  font-weight: 700;
  line-height: 1.35;
  color: var(--accent-text);
  text-decoration: none;
  overflow: hidden;
  text-overflow: ellipsis;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}
.video-title-link:hover {
  text-decoration: underline;
}
.video-snippet-text {
  font-size: 0.84rem;
  color: var(--text-secondary);
  line-height: 1.5;
  overflow: hidden;
  text-overflow: ellipsis;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

/* Settings Dashboard View */
.settings-view-wrap {
  max-width: 1100px;
  width: 100%;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 1.25rem;
}
.stats-overview-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 0.85rem;
}
.stat-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.65rem;
  padding: 0.85rem 1.1rem;
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
}
.stat-card-label {
  font-size: 0.74rem;
  font-weight: 600;
  color: var(--text-secondary);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.stat-card-value {
  font-size: 1.35rem;
  font-weight: 800;
  color: var(--text-main);
}
.settings-subtabs {
  display: flex;
  gap: 0.5rem;
  border-bottom: 1px solid var(--border-color);
  padding-bottom: 0.5rem;
}
.settings-subtab {
  background: transparent;
  border: none;
  color: var(--text-secondary);
  font-size: 0.88rem;
  font-weight: 600;
  padding: 0.4rem 0.85rem;
  border-radius: 0.4rem;
  cursor: pointer;
  transition: all 0.15s ease;
  display: inline-flex;
  align-items: center;
  gap: 0.35rem;
}
.settings-subtab:hover { color: var(--text-main); }
.settings-subtab.active {
  background: var(--accent-soft);
  color: var(--accent-text);
}
.settings-subtab:focus-visible { outline: 2px solid var(--accent); }
.engine-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.75rem;
  margin-bottom: 0.85rem;
}
.engine-search-wrap { flex: 1; max-width: 22rem; }
.engine-search-input {
  width: 100%;
  padding: 0.45rem 0.8rem;
  background: var(--bg-input);
  border: 1px solid var(--border-color);
  border-radius: 0.45rem;
  color: var(--text-main);
  font-size: 0.82rem;
}
.engine-bulk-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
}
.engines-category-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 0.35rem;
  margin-bottom: 1rem;
}
.engines-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 280px), 1fr));
  gap: 0.75rem;
}
.engine-item-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.6rem;
  padding: 0.75rem 0.95rem;
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  transition: border-color 0.15s ease;
}
.engine-item-card:hover { border-color: var(--border-hover); }
.engine-item-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.45rem;
}
.engine-item-title {
  font-size: 0.88rem;
  font-weight: 700;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.45rem;
  min-width: 0;
  overflow-wrap: anywhere;
}
.engine-item-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.35rem;
  font-size: 0.72rem;
}

/* Toggle Switch */
.switch-label {
  position: relative;
  display: inline-block;
  width: 38px;
  height: 22px;
  cursor: pointer;
}
.switch-label input { opacity: 0; width: 0; height: 0; }
.switch-slider {
  position: absolute;
  top: 0; left: 0; right: 0; bottom: 0;
  background: var(--bg-elevated);
  border: 1px solid var(--border-color);
  border-radius: 999px;
  transition: all 0.2s ease;
}
[data-theme="light"] .switch-slider {
  background: #cbd5e1;
  border-color: #64748b;
}
.switch-slider:before {
  position: absolute;
  content: "";
  height: 16px;
  width: 16px;
  left: 2px;
  bottom: 2px;
  background: #ffffff;
  border-radius: 50%;
  transition: transform 0.2s ease;
}
.switch-label input:checked + .switch-slider {
  background: var(--accent);
  border-color: var(--accent);
}
.switch-label input:checked + .switch-slider:before {
  transform: translateX(16px);
}
.switch-label input:focus-visible + .switch-slider {
  outline: 2px solid var(--accent);
  outline-offset: 2px;
}

/* General Settings Form */
.general-settings-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.75rem;
  padding: 1.25rem 1.4rem;
  display: flex;
  flex-direction: column;
  gap: 1.2rem;
}
.settings-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 1rem;
  padding-bottom: 1rem;
  border-bottom: 1px solid var(--border-color);
}
.settings-row:last-child {
  border-bottom: none;
  padding-bottom: 0;
}
.settings-label-wrap {
  min-width: 0;
  flex: 1 1 16rem;
}
.settings-label-wrap h3 {
  font-size: 0.92rem;
  margin-bottom: 0.2rem;
}
.settings-label-wrap p {
  font-size: 0.78rem;
  color: var(--text-secondary);
}
.settings-control-wrap {
  max-width: 100%;
}

/* Unsaved Changes Banner */
.unsaved-bar {
  position: fixed;
  bottom: 1.5rem;
  left: 50%;
  transform: translateX(-50%) translateY(100px);
  background: var(--bg-surface);
  border: 1px solid var(--amber);
  box-shadow: 0 10px 30px rgba(0,0,0,0.45);
  padding: 0.75rem 1.4rem;
  border-radius: 0.6rem;
  display: flex;
  align-items: center;
  gap: 1rem;
  z-index: 100;
  transition: transform 0.25s ease, opacity 0.25s ease, visibility 0.25s ease;
  opacity: 0;
  visibility: hidden;
  pointer-events: none;
}
.unsaved-bar.show {
  transform: translateX(-50%) translateY(0);
  opacity: 1;
  visibility: visible;
  pointer-events: auto;
}
.unsaved-text {
  font-size: 0.84rem;
  font-weight: 600;
  color: var(--text-main);
  display: inline-flex;
  align-items: center;
  gap: 0.45rem;
}

/* Agent Hub Grid */
.hub-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr));
  gap: 1rem;
}
.hub-card {
  background: var(--bg-surface);
  border: 1px solid var(--border-color);
  border-radius: 0.75rem;
  padding: 1rem 1.1rem;
  min-width: 0;
}
.hub-card h3 {
  font-size: 0.95rem;
  margin-bottom: 0.4rem;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 0.4rem;
  min-width: 0;
}
.hub-card p {
  font-size: 0.8rem;
  color: var(--text-secondary);
  margin-bottom: 0.6rem;
  overflow-wrap: anywhere;
}
.hub-pre {
  padding: 0.65rem;
  border-radius: 0.45rem;
  background: var(--bg-input);
  border: 1px solid var(--border-color);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.76rem;
  overflow-x: auto;
  white-space: pre-wrap;
  word-break: break-all;
}

/* Empty State */
.empty-state {
  text-align: center;
  padding: 3rem 1rem;
  color: var(--text-secondary);
  background: var(--bg-surface);
  border: 1px dashed var(--border-color);
  border-radius: 0.75rem;
}
.empty-state h1,
.empty-state h2 {
  font-size: 1.15rem;
  color: var(--text-main);
  margin-bottom: 0.4rem;
}
.sample-queries {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 0.45rem;
  margin-top: 1rem;
}

/* Toast Notification */
.toast-notice {
  position: fixed;
  bottom: 2rem;
  right: 2rem;
  padding: 0.75rem 1.25rem;
  border-radius: 0.5rem;
  background: var(--accent);
  color: #ffffff;
  font-size: 0.85rem;
  font-weight: 600;
  box-shadow: 0 8px 24px rgba(0,0,0,0.35);
  z-index: 1000;
  opacity: 0;
  visibility: hidden;
  pointer-events: none;
  transition: opacity 0.25s ease, transform 0.25s ease, visibility 0.25s ease;
  transform: translateY(10px);
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
}
.toast-notice.is-error {
  background: var(--danger);
}
.toast-notice .ui-icon {
  color: #ffffff;
}
.toast-notice.show {
  opacity: 1;
  visibility: visible;
  pointer-events: auto;
  transform: translateY(0);
}
body.has-unsaved .toast-notice {
  bottom: 5.5rem;
}

@media (max-width: 1024px) {
  .split-grid {
    grid-template-columns: 1fr;
  }
  .context-panel {
    position: static;
    max-height: none;
    overflow-y: visible;
  }
}

@media (max-width: 640px) {
  header.topbar { padding: 0.65rem 0.9rem; }
  main.workspace { padding: 0.9rem 0.9rem 2rem; }
  .search-bar-row { flex-wrap: wrap; }
  .search-bar-row #run-btn { width: 100%; justify-content: center; }
  #classic-deep-btn { width: 100%; justify-content: center; }
  .options-row .opt-group { width: 100%; margin-left: 0; }
  .options-row .opt-input { min-width: 0; width: 100%; }
  .pref-select { min-width: 0; width: 100%; max-width: 100%; }
  .settings-control-wrap { width: 100%; }
  .kbd-hint { display: none; }
  .search-input { padding-right: 0.95rem; }
  .preset-chips { margin-left: 0; width: 100%; }
  header.topbar nav {
    width: 100%;
  }
  .nav-tabs {
    width: 100%;
    overflow-x: auto;
    scrollbar-width: none;
    -webkit-overflow-scrolling: touch;
  }
  .nav-tab {
    white-space: nowrap;
    flex-shrink: 0;
  }
  .context-tabs {
    overflow-x: auto;
    scrollbar-width: none;
    -webkit-overflow-scrolling: touch;
  }
  .ctx-tab {
    white-space: nowrap;
    flex-shrink: 0;
  }
  .video-card {
    flex-direction: column;
    gap: 0.75rem;
  }
  .video-thumb-wrap {
    width: 100%;
    min-width: 0;
    height: 190px;
  }
}
@media (max-width: 480px) {
  .image-results-grid {
    grid-template-columns: repeat(auto-fill, minmax(130px, 1fr));
    gap: 0.5rem;
  }
  .image-card-thumb-wrap {
    height: 105px;
  }
  #theme-toggle-btn span {
    display: none;
  }
  #theme-toggle-btn {
    padding: 0.45rem;
  }
  .toast-notice {
    right: 1rem;
    left: 1rem;
    bottom: 1rem;
    max-width: calc(100vw - 2rem);
    justify-content: center;
    text-align: center;
  }
  body.has-unsaved .toast-notice {
    bottom: 6.5rem;
  }
  .unsaved-bar {
    max-width: calc(100vw - 1.5rem);
    width: auto;
    flex-wrap: wrap;
    justify-content: center;
    padding: 0.6rem 0.9rem;
    gap: 0.6rem;
  }
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }
}

footer.ws-footer {
  text-align: center;
  padding: 1rem;
  font-size: 0.76rem;
  color: var(--text-secondary);
  border-top: 1px solid var(--border-color);
  background: var(--bg-surface);
}

  </style>
</head>
<body>
  <a href="#q" class="skip-link">検索入力へスキップ</a>
  <header class="topbar">
    <div class="brand-group">
      <a href="/" class="brand-logo" title="SearXNG Next Studio">
        <svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z"></path></svg>
        <span>SearXNG Next</span>
      </a>
      <span class="brand-badge">AI-First Edition</span>
      <span class="status-dot" id="health-dot" role="img" aria-label="Checking server status" title="Checking server status"></span>
    </div>

    <nav aria-label="Workspace Modes">
      <div class="nav-tabs" role="tablist" aria-label="Workspace Modes">
        <button type="button" class="nav-tab active" role="tab" aria-selected="true" tabindex="0" aria-controls="main-split-view" data-mode="deep" id="tab-deep">Deep Search</button>
        <button type="button" class="nav-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="classic-search-view" data-mode="classic" id="tab-classic">Classic 検索</button>
        <button type="button" class="nav-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="agent-hub-view" data-mode="agent" id="tab-agent">Agent Hub</button>
        <button type="button" class="nav-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="settings-view" data-mode="settings" id="tab-settings">設定</button>
      </div>
    </nav>

    <div class="header-actions">
      <button type="button" class="btn btn-sm" id="theme-toggle-btn" title="テーマ切替 (Dark / Light)" aria-label="テーマ切替">
        <svg class="ui-icon" id="theme-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"></path></svg>
        <span>テーマ</span>
      </button>
    </div>
  </header>

  <main class="workspace">
    <h1 class="sr-only" id="studio-page-heading">SearXNG Next — AI Search &amp; Context Studio</h1>
    <div id="search-status-announcer" class="sr-only" role="status" aria-live="polite" aria-atomic="true"></div>

    <!-- Common Search & Scrape Input Panel -->
    <section class="search-panel" id="input-panel">
      <form id="ws-form" role="search" autocomplete="off">
        <div class="search-bar-row">
          <div class="search-input-wrap">
            <svg class="ui-icon search-icon-left" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>
            <input
              id="q"
              name="q"
              type="text"
              class="search-input"
              role="combobox"
              aria-label="Search query or target URL"
              aria-autocomplete="list"
              aria-controls="suggest-box"
              aria-expanded="false"
              placeholder="キーワード・質問 または URL (https://...) を入力 — URLは自動で本文抽出モードに切替..."
              autocomplete="off"
              autofocus
            >
            <span class="kbd-hint">/ or Ctrl+K</span>
            <div id="suggest-box" class="suggest-box" role="listbox" aria-label="検索候補"></div>
          </div>
          <button type="submit" class="btn btn-primary run-btn" id="run-btn">
            検索実行
          </button>
        </div>

        <!-- Recent Searches List -->
        <div id="recent-searches-wrap" class="recent-searches-wrap" hidden></div>

        <!-- AI Deep Search Options -->
        <div class="options-row" id="search-options-row">
          <div class="opt-group" id="opt-depth-group">
            <label for="opt-depth">Depth:</label>
            <select id="opt-depth" class="opt-select">
              <option value="advanced" selected>Deep: Advanced (並列本文抽出 + BM25)</option>
              <option value="balanced">Retrieval: Balanced (証拠パッセージ抽出 + RRF)</option>
              <option value="code">Deep: Code &amp; Docs (技術・GitHub優先)</option>
              <option value="basic">Basic (スニペット + ドメイン評価)</option>
              <option value="fast">Fast: json_lite (最速スニペットのみ)</option>
            </select>
          </div>

          <div class="opt-group">
            <label for="opt-count">件数:</label>
            <select id="opt-count" class="opt-select">
              <option value="3">3件</option>
              <option value="5">5件</option>
              <option value="8">8件</option>
              <option value="10" selected>10件</option>
              <option value="15">15件</option>
              <option value="20">20件</option>
            </select>
          </div>

          <div class="opt-group" id="opt-tokens-group">
            <label for="opt-tokens">Token予算:</label>
            <select id="opt-tokens" class="opt-select">
              <option value="1500">1,500 tok</option>
              <option value="3000" selected>3,000 tok</option>
              <option value="6000">6,000 tok</option>
              <option value="10000">10,000 tok</option>
            </select>
          </div>

          <div class="opt-group" id="opt-site-group">
            <label for="opt-site">site:</label>
            <input id="opt-site" type="text" class="opt-input" placeholder="docs.python.org, github.com">
          </div>

          <div class="preset-chips" id="preset-chips">
            <button type="button" class="chip" data-preset="docs">公式Docs優先</button>
            <button type="button" class="chip" data-preset="github">GitHub &amp; SO</button>
            <button type="button" class="chip" data-preset="academic">Academic</button>
            <button type="button" class="chip" data-preset="clear">クリア</button>
          </div>
        </div>

        <!-- Classic Search Options (Category pills & Time range) -->
        <div class="options-row" id="classic-options-row" hidden>
          <div class="opt-group opt-group-grow">
            <span class="opt-cat-label">カテゴリー:</span>
            <div class="preset-chips preset-chips-flush" id="classic-cat-chips" role="group" aria-label="カテゴリー">
              <button type="button" class="cat-btn active" data-cat="" aria-pressed="true">全般</button>
              <button type="button" class="cat-btn" data-cat="it" aria-pressed="false">IT・技術</button>
              <button type="button" class="cat-btn" data-cat="news" aria-pressed="false">ニュース</button>
              <button type="button" class="cat-btn" data-cat="science" aria-pressed="false">科学</button>
              <button type="button" class="cat-btn" data-cat="files" aria-pressed="false">ファイル</button>
              <button type="button" class="cat-btn" data-cat="social media" aria-pressed="false">ソーシャル</button>
              <button type="button" class="cat-btn" data-cat="images" aria-pressed="false">画像</button>
              <button type="button" class="cat-btn" data-cat="videos" aria-pressed="false">動画</button>
            </div>
          </div>

          <div class="opt-group">
            <label for="classic-time-range">期間:</label>
            <select id="classic-time-range" class="opt-select">
              <option value="" selected>指定なし</option>
              <option value="day">24時間以内</option>
              <option value="week">1週間以内</option>
              <option value="month">1ヶ月以内</option>
              <option value="year">1年以内</option>
            </select>
          </div>

          <div class="opt-group">
            <label for="classic-count">件数:</label>
            <select id="classic-count" class="opt-select">
              <option value="5">5件</option>
              <option value="10" selected>10件</option>
              <option value="15">15件</option>
              <option value="20">20件</option>
              <option value="30">30件</option>
            </select>
          </div>

          <div class="opt-group opt-group-end">
            <button type="button" class="btn btn-primary btn-sm" id="classic-deep-btn" title="Deep Searchモードに切り替えて、本文抽出とBM25スコアリングで深掘り検索を実行します">
              <svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line><line x1="11" y1="8" x2="11" y2="14"></line><line x1="8" y1="11" x2="14" y2="11"></line></svg>
              <span>Deep Searchで深掘り</span>
            </button>
          </div>
        </div>

        <!-- Scrape Mode Options (Auto-shown when URL is entered) -->
        <div class="options-row" id="scrape-options-row" hidden>
          <div class="opt-group">
            <label for="opt-scrape-len">最大文字数:</label>
            <select id="opt-scrape-len" class="opt-select">
              <option value="4000">4,000 文字</option>
              <option value="8000" selected>8,000 文字</option>
              <option value="15000">15,000 文字</option>
              <option value="30000">30,000 文字</option>
            </select>
          </div>
          <div class="opt-group opt-group-grow">
            <label for="opt-scrape-query">BM25 抽出キーワード (任意):</label>
            <input id="opt-scrape-query" type="text" class="opt-input opt-scrape-input" placeholder="ページ内からピンポイント抽出したい語句 (空欄なら全文のみ)">
          </div>
          <span class="pill pill-emerald">URL自動検知 · DNS-Pinned &amp; SSRF Protected</span>
        </div>
      </form>
    </section>

    <!-- Telemetry & Quick Action Ribbon -->
    <section class="telemetry-bar" id="telemetry-bar">
      <div class="telemetry-left" id="telemetry-badges" role="status" aria-live="polite"></div>
      <div class="telemetry-right">
        <button type="button" class="btn btn-primary btn-sm" id="copy-md-main">
          <svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"></rect><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path></svg>
          <span>Markdownをコピー</span>
        </button>
        <button type="button" class="btn btn-sm" id="copy-prompt-main">
          <span>RAGプロンプト形式</span>
        </button>
        <button type="button" class="btn btn-sm" id="copy-json-main">
          <span>JSON形式</span>
        </button>
        <button type="button" class="btn btn-sm" id="download-md-btn">
          <svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>
          <span>.md 保存</span>
        </button>
      </div>
    </section>

    <!-- View 1: AI Deep Search (Split Grid View) -->
    <section class="split-grid" id="main-split-view" role="tabpanel" aria-labelledby="tab-deep">
      <div class="results-list" id="results-container" aria-busy="false">
        <div class="empty-state" id="initial-empty-state">
          <h2>AI-First Unified Search &amp; Context Studio</h2>
          <p>検索キーワードを入力すると Deep Search (並列本文抽出 + BM25パッセージ抽出) を実行し、URL を貼り付けると自動で単一ページ本文抽出に切り替わります。</p>
          <div class="sample-queries">
            <button type="button" class="chip sample-q" data-q="FastAPI lifespan context manager syntax">FastAPI lifespan context manager</button>
            <button type="button" class="chip sample-q" data-q="Python asyncio TaskGroup exception handling">Python asyncio.TaskGroup</button>
            <button type="button" class="chip sample-q" data-q="https://docs.searxng.org">https://docs.searxng.org (URL抽出デモ)</button>
          </div>
        </div>
      </div>

      <!-- Sticky Right Panel: AI Context Inspector -->
      <aside class="context-panel" id="context-panel">
        <div class="context-header">
          <strong class="context-title">LLM Context Inspector</strong>
          <div class="context-header-actions">
            <button type="button" class="btn btn-primary btn-sm" id="ctx-copy-btn">
              <svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"></rect><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path></svg>
              <span>コピー</span>
            </button>
          </div>
        </div>
        <div class="context-tabs" role="tablist" aria-label="Context Output Format">
          <button type="button" class="ctx-tab active" role="tab" aria-selected="true" tabindex="0" aria-controls="ctx-output-panel" data-ctx="markdown" id="ctx-tab-markdown">Markdown</button>
          <button type="button" class="ctx-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="ctx-output-panel" data-ctx="prompt" id="ctx-tab-prompt">RAG Prompt</button>
          <button type="button" class="ctx-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="ctx-preview" data-ctx="preview" id="ctx-tab-preview">Preview</button>
          <button type="button" class="ctx-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="ctx-output-panel" data-ctx="json" id="ctx-tab-json">JSON</button>
          <button type="button" class="ctx-tab" role="tab" aria-selected="false" tabindex="-1" aria-controls="ctx-output-panel" data-ctx="curl" id="ctx-tab-curl">API / CLI</button>
        </div>
        <div id="ctx-output-panel" role="tabpanel" aria-labelledby="ctx-tab-markdown" class="ctx-output-panel">
          <textarea id="ctx-output" class="context-textarea" readonly aria-label="Generated AI Context" placeholder="検索またはURL本文抽出を実行すると、ここにLLM貼り付け用の構造化Markdown・プロンプト・JSONが生成されます。"></textarea>
        </div>
        <div id="ctx-preview" role="tabpanel" aria-labelledby="ctx-tab-preview" class="ctx-preview-container" aria-label="Markdown Preview" hidden></div>
        <div class="token-progress-wrap">
          <span id="token-usage-label">0 / 3,000 tokens</span>
          <div class="token-bar-bg"><div class="token-bar-fill" id="token-bar-fill"></div></div>
        </div>
      </aside>
    </section>

    <!-- View 2: Classic Lightweight Search View (Single Column) -->
    <section id="classic-search-view" class="classic-view-wrap" role="tabpanel" aria-labelledby="tab-classic" hidden>
      <div id="classic-telemetry-pill" class="classic-telemetry-pill" hidden></div>
      <div id="classic-answers-container"></div>
      <div id="classic-results-container" class="results-list" aria-busy="false">
        <div class="empty-state">
          <h2>Classic 軽量メタ検索モード</h2>
          <p>余分なAIパッキングを省き、複数の検索エンジンからスニペットを高速取得して一覧表示します。上部のカテゴリータブで絞り込みも可能です。</p>
          <div class="sample-queries">
            <button type="button" class="chip sample-classic-q" data-q="SearXNG Windows next release">SearXNG Windows next release</button>
            <button type="button" class="chip sample-classic-q" data-q="uv python package manager">uv python package manager</button>
          </div>
        </div>
      </div>
      <div id="classic-pagination-bar" class="classic-pagination-row" hidden>
        <button type="button" class="btn btn-sm" id="classic-prev-btn" aria-label="前のページ">&larr; 前のページ</button>
        <span id="classic-page-indicator" class="pill">ページ 1</span>
        <button type="button" class="btn btn-sm" id="classic-next-btn" aria-label="次のページ">次のページ &rarr;</button>
      </div>
    </section>

    <!-- View 3: Agent & MCP Hub View -->
    <section id="agent-hub-view" role="tabpanel" aria-labelledby="tab-agent" hidden>
      <h2 class="sr-only">Agent Hub</h2>
      <div class="hub-grid" id="hub-cards-container"></div>
    </section>

    <!-- View 4: Settings Dashboard View -->
    <section id="settings-view" class="settings-view-wrap" role="tabpanel" aria-labelledby="tab-settings" hidden>
      <h2 class="sr-only">設定</h2>
      <!-- Stats Overview Cards -->
      <div class="stats-overview-grid" id="settings-stats-grid">
        <div class="stat-card">
          <span class="stat-card-label">稼働中エンジン</span>
          <span class="stat-card-value" id="stat-active-engines">-- / --</span>
        </div>
        <div class="stat-card">
          <span class="stat-card-label">一時停止 / レート制限中</span>
          <span class="stat-card-value stat-value-amber" id="stat-suspended-engines">0</span>
        </div>
        <div class="stat-card">
          <span class="stat-card-label">平均応答時間</span>
          <span class="stat-card-value" id="stat-avg-latency">-- ms</span>
        </div>
        <div class="stat-card">
          <span class="stat-card-label">全体信頼性スコア</span>
          <span class="stat-card-value stat-value-emerald" id="stat-avg-reliability">--%</span>
        </div>
      </div>

      <!-- Settings Subtabs -->
      <div class="settings-subtabs" role="tablist" aria-label="設定カテゴリ">
        <button type="button" class="settings-subtab active" role="tab" aria-selected="true" tabindex="0" aria-controls="section-settings-engines" data-subtab="engines" id="subtab-engines-btn">検索エンジン管理</button>
        <button type="button" class="settings-subtab" role="tab" aria-selected="false" tabindex="-1" aria-controls="section-settings-general" data-subtab="general" id="subtab-general-btn">一般設定</button>
      </div>

      <!-- Section: Search Engines -->
      <div id="section-settings-engines" role="tabpanel" aria-labelledby="subtab-engines-btn">
        <div class="engine-toolbar">
          <div class="engine-search-wrap">
            <input type="text" id="engine-search-input" class="engine-search-input" placeholder="エンジン名やカテゴリーで絞り込み..." aria-label="検索エンジンの絞り込み">
          </div>
          <div class="engine-bulk-actions">
            <button type="button" class="btn btn-sm" id="btn-enable-all-cat">カテゴリー内を全有効化</button>
            <button type="button" class="btn btn-sm" id="btn-disable-all-cat">カテゴリー内を全無効化</button>
            <button type="button" class="btn btn-sm" id="btn-reset-engines-def">デフォルトに戻す</button>
            <button type="button" class="btn btn-primary btn-sm" id="btn-save-settings-engines">変更を保存</button>
          </div>
        </div>

        <div class="engines-category-chips" id="settings-engine-cat-chips" role="group" aria-label="エンジンカテゴリー"></div>
        <div class="engines-grid" id="settings-engines-grid"></div>
      </div>

      <!-- Section: General Preferences -->
      <div id="section-settings-general" role="tabpanel" aria-labelledby="subtab-general-btn" hidden>
        <div class="general-settings-card">
          <div class="settings-row">
            <div class="settings-label-wrap">
              <h3><label for="pref-default-mode">デフォルト検索モード</label></h3>
              <p>検索トップ画面にアクセスした際、または外部から検索時の初期モード</p>
            </div>
            <div class="settings-control-wrap">
              <select id="pref-default-mode" class="opt-select pref-select" aria-label="デフォルト検索モード">
                <option value="deep" selected>AI Deep Search (並列抽出 + BM25)</option>
                <option value="classic">Classic 検索 (軽量メタ検索)</option>
                <option value="balanced">Retrieval (Balanced グラウンディング)</option>
              </select>
            </div>
          </div>

          <div class="settings-row">
            <div class="settings-label-wrap">
              <h3><label for="pref-safesearch">セーフサーチ (SafeSearch)</label></h3>
              <p>成人向けコンテンツのフィルタリング設定</p>
            </div>
            <div class="settings-control-wrap">
              <select id="pref-safesearch" class="opt-select pref-select" aria-label="セーフサーチ (SafeSearch)">
                <option value="0">無効 (Off)</option>
                <option value="1" selected>標準 (Moderate)</option>
                <option value="2">厳格 (Strict)</option>
              </select>
            </div>
          </div>

          <div class="settings-row">
            <div class="settings-label-wrap">
              <h3><label for="pref-autocomplete">サジェスト候補検索 (Autocomplete)</label></h3>
              <p>検索窓入力時にリアルタイムで検索キーワード候補を取得するエンジン</p>
            </div>
            <div class="settings-control-wrap">
              <select id="pref-autocomplete" class="opt-select pref-select" aria-label="サジェスト候補検索 (Autocomplete)">
                <option value="duckduckgo" selected>DuckDuckGo (推奨・プライバシー保護)</option>
                <option value="google">Google (高精度・多言語)</option>
                <option value="brave">Brave Search</option>
                <option value="wikipedia">Wikipedia</option>
                <option value="off">無効 (オフ)</option>
              </select>
            </div>
          </div>

          <div class="settings-row">
            <div class="settings-label-wrap">
              <h3><label for="pref-default-count">デフォルト取得件数</label></h3>
              <p>検索時に各エンジンから集約・選抜する結果件数の標準値</p>
            </div>
            <div class="settings-control-wrap">
              <select id="pref-default-count" class="opt-select pref-select" aria-label="デフォルト取得件数">
                <option value="5">5件</option>
                <option value="10" selected>10件</option>
                <option value="15">15件</option>
                <option value="20">20件</option>
              </select>
            </div>
          </div>

          <div class="settings-row">
            <div class="settings-label-wrap">
              <h3><label for="pref-default-tokens">トークン予算上限</label></h3>
              <p>AI Deep Search時にLLMへ渡すMarkdownコンテキストの上限</p>
            </div>
            <div class="settings-control-wrap">
              <select id="pref-default-tokens" class="opt-select pref-select" aria-label="トークン予算上限">
                <option value="1500">1,500 tok</option>
                <option value="3000" selected>3,000 tok</option>
                <option value="6000">6,000 tok</option>
                <option value="10000">10,000 tok</option>
              </select>
            </div>
          </div>

          <div class="settings-actions-row">
            <button type="button" class="btn" id="btn-reset-general-prefs">初期値に戻す</button>
            <button type="button" class="btn btn-primary" id="btn-save-general-prefs">一般設定を保存</button>
          </div>
        </div>
      </div>
    </section>
  </main>

  <!-- Unsaved Changes Floating Bar -->
  <div id="unsaved-bar" class="unsaved-bar">
    <span class="unsaved-text" role="status" aria-live="polite">
      <svg class="ui-icon icon-amber" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>
      未保存の設定変更があります
    </span>
    <button type="button" class="btn btn-sm" id="btn-discard-unsaved">変更を破棄</button>
    <button type="button" class="btn btn-primary btn-sm" id="btn-save-unsaved">変更を保存</button>
  </div>

  <div id="toast-notice" class="toast-notice" role="status" aria-live="polite"></div>

  <footer class="ws-footer">
    SearXNG for Windows Next — AI-First Dedicated Studio &middot;
    <a href="/healthz">Health (/healthz)</a> &middot;
    <a href="/api/ai_info">AI Info (/api/ai_info)</a> &middot;
    <a href="/api/settings/engines">Engines API</a> &middot;
    <button type="button" class="footer-link-btn" id="shortcuts-toggle-btn" aria-pressed="true" title="1文字ショートカット (j/k/c/s) の有効/無効">ショートカット: ON</button>
  </footer>

  <script>
    (function () {
      'use strict';

      // Minimal SVG Icons (Zero-Dependency)
      var ICONS = {
        search: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>',
        sparkles: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3Z"></path></svg>',
        copy: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"></rect><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"></path></svg>',
        check: '<svg class="ui-icon icon-emerald" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"></polyline></svg>',
        download: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path><polyline points="7 10 12 15 17 10"></polyline><line x1="12" y1="15" x2="12" y2="3"></line></svg>',
        fileText: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z"></path><polyline points="14 2 14 8 20 8"></polyline><line x1="16" y1="13" x2="8" y2="13"></line><line x1="16" y1="17" x2="8" y2="17"></line></svg>',
        externalLink: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path><polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line></svg>',
        alert: '<svg class="ui-icon icon-danger" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>',
        warning: '<svg class="ui-icon icon-amber" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>',
        clock: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg>',
        sun: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"></circle><path d="M12 2v2"></path><path d="M12 20v2"></path><path d="m4.93 4.93 1.41 1.41"></path><path d="m17.66 17.66 1.41 1.41"></path><path d="M2 12h2"></path><path d="M20 12h2"></path><path d="m6.34 17.66-1.41 1.41"></path><path d="m19.07 4.93-1.41 1.41"></path></svg>',
        moon: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"></path></svg>',
        zap: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"></polygon></svg>',
        play: '<svg class="ui-icon" viewBox="0 0 24 24" fill="currentColor" stroke="none" aria-hidden="true"><polygon points="6 3 20 12 6 21 6 3"></polygon></svg>',
        image: '<svg class="ui-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect width="18" height="18" x="3" y="3" rx="2" ry="2"></rect><circle cx="9" cy="9" r="2"></circle><path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21"></path></svg>'
      };

      function icon(name, extraClass) {
        var svg = ICONS[name] || '';
        if (extraClass && svg) {
          return svg.replace('class="ui-icon"', 'class="ui-icon ' + extraClass + '"');
        }
        return svg;
      }

      var state = {
        mode: 'deep',
        ctxTab: 'markdown',
        markdown: '',
        prompt: '',
        jsonStr: '',
        curlStr: '',
        maxTokens: 3000,
        classicCategory: '',
        classicPage: 1,
        classicCount: 10,
        settingsEngines: [],
        settingsCurrentCat: '',
        settingsSearch: '',
        togglesModified: false,
        selectedCardIndex: -1
      };
      var shortcutsEnabled = true;

      function announceStatus(msg) {
        var el = document.getElementById('search-status-announcer');
        if (!el) return;
        el.textContent = '';
        if (msg) el.textContent = String(msg);
      }

      // AbortController for cancelable requests
      var currentAbortController = null;
      var activeRequestId = 0;
      var settingsLoadController = null;
      var agentHubLoadController = null;
      var activeInlineControllers = new Set();
      var activePingControllers = new Set();
      function cancelInlineRequests() {
        activeInlineControllers.forEach(function (ctrl) {
          try { ctrl.abort(); } catch (e) {}
        });
        activeInlineControllers.clear();
        document.querySelectorAll('.inline-scrape-drawer[data-loading="1"]').forEach(function (drawer) {
          delete drawer.dataset.loading;
          drawer.dataset.failed = '1';
          drawer.textContent = '抽出が中断されました。再試行できます。';
          var card = drawer.closest('.result-card, .classic-card');
          if (card) {
            var btn = card.querySelector('[data-action="toggle-scrape"]');
            if (btn) btn.disabled = false;
          }
        });
      }
      function cancelPingRequests() {
        activePingControllers.forEach(function (ctrl) {
          try { ctrl.abort(); } catch (e) {}
        });
        activePingControllers.clear();
      }
      function cancelPendingRequest() {
        activeRequestId += 1;
        cancelInlineRequests();
        if (currentAbortController) {
          try { currentAbortController.abort(); } catch (e) {}
          currentAbortController = null;
        }
      }

      function clearContextState() {
        state.markdown = '';
        state.prompt = '';
        state.jsonStr = '';
        state.curlStr = '';
        updateContextView();
      }

      function prefersReducedMotion() {
        try {
          return Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
        } catch (e) {
          return false;
        }
      }

      function escapeHtml(str) {
        return String(str == null ? '' : str)
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;')
          .replace(/'/g, '&#39;');
      }

      function safeHttpUrl(url) {
        var s = String(url == null ? '' : url).trim();
        if (!s) return '#';
        if (!/^https?:\/\//i.test(s)) return '#';
        try {
          var parsed = new URL(s);
          if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
            return parsed.href;
          }
        } catch (e) {}
        return '#';
      }

      function safeImageUrl(url) {
        var s = String(url == null ? '' : url).trim();
        if (!s) return '';
        if (/^data:image\/(?:png|jpeg|jpg|webp|gif);base64,[a-z0-9+/=]+$/i.test(s)) {
          return s;
        }
        var http = safeHttpUrl(s);
        return (http === '#') ? '' : http;
      }

      function createFaviconElement(domain) {
        var fav = document.createElement('img');
        fav.className = 'card-favicon';
        fav.alt = '';
        fav.loading = 'lazy';
        fav.referrerPolicy = 'no-referrer';
        if (safeGetStorage('sxng_pref_ext_favicon', 'off') === 'on') {
          fav.src = 'https://www.google.com/s2/favicons?domain=' + encodeURIComponent(domain) + '&sz=32';
        } else {
          var firstChar = Array.from(String(domain || '?').replace(/^www\./i, ''))[0] || '?';
          var ch = firstChar.toUpperCase();
          var svg = '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16" aria-hidden="true">' +
            '<rect width="16" height="16" rx="3" fill="#4b5563"/>' +
            '<text x="8" y="11.5" text-anchor="middle" font-family="system-ui,sans-serif" font-size="10" font-weight="600" fill="#f9fafb">' +
            escapeHtml(ch) + '</text></svg>';
          fav.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
        }
        fav.onerror = function () { this.hidden = true; };
        return fav;
      }

      function escapeShellDoubleQuoted(str) {
        return String(str == null ? '' : str)
          .replace(/[\r\n]+/g, ' ')
          .replace(/[\\$"`]/g, function (ch) { return String.fromCharCode(92) + ch; });
      }

      function formatMarkdownLink(title, url) {
        var safeTitle = String(title || url || '').replace(/[\r\n]+/g, ' ').split('\\').join('\\\\').split('[').join('\\[').split(']').join('\\]');
        var checked = safeHttpUrl(url);
        if (checked === '#') return safeTitle;
        var safeUrl = checked.split('(').join('%28').split(')').join('%29').replace(/\s+/g, '%20');
        return '[' + safeTitle + '](' + safeUrl + ')';
      }

      function parseJsonResponse(r) {
        return r.text().then(function (txt) {
          var parsed = null;
          if (txt) {
            try {
              parsed = JSON.parse(txt);
            } catch (e) {
              parsed = null;
            }
          }
          if (!r.ok) {
            var rawErr = (parsed && parsed.error !== undefined && parsed.error !== null) ? parsed.error : null;
            var msg = '';
            if (typeof rawErr === 'string') {
              msg = rawErr;
            } else if (rawErr && typeof rawErr === 'object') {
              msg = (typeof rawErr.message === 'string' && rawErr.message) ? rawErr.message : JSON.stringify(rawErr);
            } else if (rawErr !== null) {
              msg = String(rawErr);
            }
            if (!msg) msg = 'HTTP ' + r.status;
            var err = new Error(msg);
            err.status = r.status;
            err.payload = parsed;
            throw err;
          }
          if (parsed === null) {
            throw new Error('Invalid JSON response');
          }
          return parsed;
        });
      }

      function fetchJson(url, options) {
        return fetch(url, options).then(parseJsonResponse);
      }

      function formatFetchErrorInfo(err, httpLabel, netLabel) {
        var isHttp = Boolean(err && typeof err.status === 'number');
        var heading = isHttp ? httpLabel : (netLabel || '通信エラー');
        var message = (err && err.message) ? String(err.message) : String(err || 'Unknown error');
        return { isHttp: isHttp, heading: heading, message: message };
      }

      function safeGetStorage(key, fallback) {
        try {
          var val = localStorage.getItem(key);
          return val !== null ? val : fallback;
        } catch (e) {
          return fallback;
        }
      }

      function safeSetStorage(key, value) {
        try {
          localStorage.setItem(key, value);
          return true;
        } catch (e) {
          return false;
        }
      }

      function safeRemoveStorage(key) {
        try {
          localStorage.removeItem(key);
        } catch (e) {}
      }

      var toastTimer = null;
      function showToast(msg, isError) {
        var toast = document.getElementById('toast-notice');
        if (!toast) return;
        if (toastTimer) clearTimeout(toastTimer);
        toast.innerHTML = (isError ? icon('alert') : icon('check')) + '<span>' + escapeHtml(msg) + '</span>';
        toast.classList.toggle('is-error', Boolean(isError));
        toast.classList.add('show');
        toastTimer = setTimeout(function () {
          toast.classList.remove('show');
          toastTimer = null;
        }, 2400);
      }

      function addListener(id, event, fn) {
        var el = document.getElementById(id);
        if (el) el.addEventListener(event, fn);
      }

      // Theme initialization
      var savedTheme = safeGetStorage('sxng_ai_theme', 'dark') || 'dark';
      document.documentElement.setAttribute('data-theme', savedTheme);
      function updateThemeIcon(t) {
        var btn = document.getElementById('theme-toggle-btn');
        if (!btn) return;
        var isDark = (t === 'dark');
        btn.innerHTML = (isDark ? icon('sun') : icon('moon')) + '<span>' + (isDark ? 'ライト' : 'ダーク') + '</span>';
      }
      updateThemeIcon(savedTheme);

      addListener('theme-toggle-btn', 'click', function () {
        var cur = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
        document.documentElement.setAttribute('data-theme', cur);
        safeSetStorage('sxng_ai_theme', cur);
        updateThemeIcon(cur);
      });

      // Server status indicator: verify /healthz
      (function checkServerHealth() {
        var dot = document.getElementById('health-dot');
        if (!dot) return;
        fetch('/healthz')
          .then(function (r) {
            var online = r.ok;
            dot.setAttribute('aria-label', online ? 'Server Online' : 'Server Error');
            dot.setAttribute('title', online ? 'Server Online' : 'Server Error');
            dot.classList.toggle('is-error', !online);
          })
          .catch(function () {
            dot.setAttribute('aria-label', 'Server Offline');
            dot.setAttribute('title', 'Server Offline');
            dot.classList.add('is-error');
          });
      })();

      function isUrlText(text) {
        var s = (text || '').trim();
        return /^https?:\/\/\S+$/i.test(s);
      }

      function estimateTokens(text) {
        if (!text) return 0;
        var cjk = (text.match(/[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f\uff00-\uffef]/g) || []).length;
        var other = text.length - cjk;
        return Math.round(cjk / 1.5 + other / 4.0);
      }

      function copyWithFeedback(text, btn, label) {
        if (!text || !btn) return;
        if (!btn.dataset.origHtml) {
          btn.dataset.origHtml = btn.innerHTML;
        }
        var orig = btn.dataset.origHtml;
        var done = function () {
          if (btn._copyTimer) clearTimeout(btn._copyTimer);
          btn.innerHTML = icon('check') + '<span>' + escapeHtml(label || 'コピー完了') + '</span>';
          btn._copyTimer = setTimeout(function () {
            btn.innerHTML = orig;
            btn._copyTimer = null;
          }, 1600);
        };
        var fail = function () {
          if (btn._copyTimer) clearTimeout(btn._copyTimer);
          btn.innerHTML = icon('alert') + '<span>コピー失敗</span>';
          btn._copyTimer = setTimeout(function () {
            btn.innerHTML = orig;
            btn._copyTimer = null;
          }, 2000);
        };
        var fallbackCopy = function () {
          var prevFocus = document.activeElement;
          var ta = document.createElement('textarea');
          ta.value = text;
          ta.setAttribute('readonly', '');
          ta.className = 'copy-offscreen';
          document.body.appendChild(ta);
          var ok = false;
          try {
            ta.focus();
            ta.select();
            ok = document.execCommand('copy');
          } catch (e) {
            ok = false;
          } finally {
            document.body.removeChild(ta);
            if (prevFocus && typeof prevFocus.focus === 'function') {
              try { prevFocus.focus({ preventScroll: true }); } catch (e) {}
            }
          }
          if (ok) {
            done();
          } else {
            fail();
          }
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(done).catch(fallbackCopy);
        } else {
          fallbackCopy();
        }
      }

      /* -------------------------------------------------------------
       * URL & Browser History Synchronization (pushState / popstate)
       * ------------------------------------------------------------- */
      var suppressUrlSync = false;
      var activeRequestContainer = null;
      var initialResultsEmptyHtml = (document.getElementById('results-container') || {}).innerHTML || '';
      var initialClassicEmptyHtml = (document.getElementById('classic-results-container') || {}).innerHTML || '';

      function bindSampleQueryChips() {
        document.querySelectorAll('.sample-q').forEach(function (chip) {
          if (chip.dataset.bound) return;
          chip.dataset.bound = '1';
          chip.addEventListener('click', function () {
            document.getElementById('q').value = chip.dataset.q;
            setMode('deep');
            executeCurrentAction();
          });
        });
        document.querySelectorAll('.sample-classic-q').forEach(function (chip) {
          if (chip.dataset.bound) return;
          chip.dataset.bound = '1';
          chip.addEventListener('click', function () {
            document.getElementById('q').value = chip.dataset.q;
            setMode('classic');
            executeCurrentAction();
          });
        });
      }

      function setSelectValue(id, rawValue, fallback) {
        var el = document.getElementById(id);
        if (!el) return '';
        var candidate = rawValue != null ? String(rawValue) : '';
        var hasOption = Array.prototype.some.call(el.options, function (opt) {
          return opt.value === candidate;
        });
        if (hasOption) {
          el.value = candidate;
          return candidate;
        }
        if (fallback != null && fallback !== '') {
          el.value = fallback;
          return el.value;
        }
        return el.value;
      }

      function updateUrlState(replace) {
        if (suppressUrlSync) return;
        var params = new URLSearchParams();
        var qVal = document.getElementById('q').value.trim();
        if (qVal) params.set('q', qVal);
        var prefMode = safeGetStorage('sxng_pref_mode', 'deep') || 'deep';
        var defaultTabMode = (prefMode === 'classic') ? 'classic' : 'deep';
        var defaultDepth = (prefMode === 'balanced') ? 'balanced' : 'advanced';
        var defaultCount = safeGetStorage('sxng_pref_count', '10') || '10';
        var defaultTok = safeGetStorage('sxng_pref_tokens', '3000') || '3000';
        var defaultClassicCount = defaultCount;
        if (state.mode && state.mode !== defaultTabMode) params.set('mode', state.mode);
        if (state.mode === 'deep') {
          var depth = document.getElementById('opt-depth').value;
          if (depth && depth !== defaultDepth) params.set('depth', depth);
          var countEl = document.getElementById('opt-count');
          if (countEl && countEl.value && countEl.value !== defaultCount) params.set('count', countEl.value);
          var tokEl = document.getElementById('opt-tokens');
          if (tokEl && tokEl.value && tokEl.value !== defaultTok) params.set('tokens', tokEl.value);
          var siteInput = document.getElementById('opt-site');
          var siteVal = siteInput ? siteInput.value.trim() : '';
          if (siteVal) params.set('site', siteVal);
        } else if (state.mode === 'classic') {
          if (state.classicCategory) params.set('category', state.classicCategory);
          var trEl = document.getElementById('classic-time-range');
          var trVal = trEl ? trEl.value : '';
          if (trVal) params.set('time_range', trVal);
          var cCountEl = document.getElementById('classic-count');
          if (cCountEl && cCountEl.value && cCountEl.value !== defaultClassicCount) params.set('count', cCountEl.value);
          if (state.classicPage > 1) params.set('page', String(state.classicPage));
        }

        var qs = params.toString();
        var basePath = window.location.pathname || '/';
        var targetUrl = qs ? (basePath + '?' + qs) : basePath;
        var currentSearch = window.location.search || '';
        var targetSearch = qs ? '?' + qs : '';

        if (currentSearch !== targetSearch) {
          if (replace) {
            history.replaceState({ q: qVal, mode: state.mode, cat: state.classicCategory, page: state.classicPage }, '', targetUrl);
          } else {
            history.pushState({ q: qVal, mode: state.mode, cat: state.classicCategory, page: state.classicPage }, '', targetUrl);
          }
        }
      }

      window.addEventListener('popstate', function () {
        var p = new URLSearchParams(window.location.search);
        var q = p.get('q') || p.get('url') || '';
        var qTrim = q.trim();
        var rawMode = (p.get('mode') || '').trim().toLowerCase();
        var savedPrefMode = safeGetStorage('sxng_pref_mode', null);
        var m = rawMode || (savedPrefMode && ['deep', 'classic', 'balanced'].indexOf(savedPrefMode) !== -1 ? savedPrefMode : 'deep');
        var rawDepth = (p.get('depth') || '').trim().toLowerCase();
        var depth = ['advanced', 'code', 'basic', 'fast', 'balanced'].indexOf(rawDepth) !== -1 ? rawDepth : (m === 'balanced' ? 'balanced' : 'advanced');
        if (m === 'balanced') m = 'deep';
        if (['deep', 'classic', 'agent', 'settings'].indexOf(m) === -1) m = 'deep';
        var rawCat = (p.get('category') || p.get('categories') || '').trim().toLowerCase();
        var cat = rawCat === 'general' ? '' : (p.get('category') || p.get('categories') || '').trim();
        var tr = p.get('time_range') || '';
        var pg = Math.min(100, Math.max(1, parseInt(p.get('page') || p.get('pageno') || '1', 10) || 1));
        var site = p.get('site') || '';
        var popCount = p.get('count') || p.get('max_results') || safeGetStorage('sxng_pref_count', null);
        var popTok = p.get('tokens') || p.get('max_tokens') || safeGetStorage('sxng_pref_tokens', null);

        document.getElementById('q').value = q;
        setSelectValue('opt-depth', depth, 'advanced');
        setSelectValue('opt-count', popCount, '10');
        setSelectValue('classic-count', popCount, '10');
        setSelectValue('opt-tokens', popTok, '3000');
        var popTokEl = document.getElementById('opt-tokens');
        state.maxTokens = popTokEl ? (parseInt(popTokEl.value, 10) || 3000) : 3000;
        if (document.getElementById('opt-site')) {
          document.getElementById('opt-site').value = site;
        }
        setSelectValue('classic-time-range', tr, '');
        state.classicCategory = cat;
        state.classicPage = pg;

        document.querySelectorAll('#classic-cat-chips .cat-btn').forEach(function (b) {
          var active = (b.dataset.cat === cat);
          b.classList.toggle('active', active);
          b.setAttribute('aria-pressed', active ? 'true' : 'false');
        });

        suppressUrlSync = true;
        try {
          setMode(m, true);
          if (m === 'deep' || m === 'classic') {
            if (qTrim && isUrlText(qTrim)) {
              if (m !== 'deep') setMode('deep', true);
              runScrapeMode(qTrim);
            } else if (qTrim) {
              if (m === 'classic') runClassicSearch(qTrim, pg);
              else runUnifiedSearch(qTrim);
            } else {
              cancelPendingRequest();
              activeRequestContainer = null;
              var rList = document.getElementById('results-container');
              if (rList && initialResultsEmptyHtml) {
                rList.innerHTML = initialResultsEmptyHtml;
              }
              var cList = document.getElementById('classic-results-container');
              if (cList && initialClassicEmptyHtml) {
                cList.innerHTML = initialClassicEmptyHtml;
              }
              var tBar = document.getElementById('telemetry-bar');
              if (tBar) tBar.classList.remove('visible');
              var cMeta = document.getElementById('classic-telemetry-pill');
              if (cMeta) cMeta.hidden = true;
              var cAns = document.getElementById('classic-answers-container');
              if (cAns) cAns.innerHTML = '';
              var cPag = document.getElementById('classic-pagination-bar');
              if (cPag) cPag.hidden = true;
              clearContextState();
              bindSampleQueryChips();
            }
          }
        } finally {
          suppressUrlSync = false;
        }
      });

      /* -------------------------------------------------------------
       * Search History Management (localStorage)
       * ------------------------------------------------------------- */
      var HISTORY_STORAGE_KEY = 'sxng_query_history';
      function getQueryHistory() {
        try {
          var parsed = JSON.parse(safeGetStorage(HISTORY_STORAGE_KEY, '[]') || '[]');
          if (!Array.isArray(parsed)) return [];
          return parsed.filter(function (item) { return typeof item === 'string' && item; });
        } catch (e) {
          return [];
        }
      }
      function saveQueryHistory(query) {
        var q = (query || '').trim();
        if (!q || isUrlText(q)) return;
        var hist = getQueryHistory().filter(function (item) { return item !== q; });
        hist.unshift(q);
        if (hist.length > 8) hist = hist.slice(0, 8);
        safeSetStorage(HISTORY_STORAGE_KEY, JSON.stringify(hist));
        renderQueryHistory();
      }
      function renderQueryHistory() {
        var wrap = document.getElementById('recent-searches-wrap');
        if (!wrap) return;
        var hist = getQueryHistory();
        if (!hist.length) {
          wrap.hidden = true;
          wrap.innerHTML = '';
          return;
        }
        wrap.hidden = false;
        wrap.innerHTML = '<span class="recent-label">' + icon('clock') + ' 最近の検索:</span>';
        hist.forEach(function (term) {
          var chip = document.createElement('button');
          chip.type = 'button';
          chip.className = 'recent-chip';
          chip.textContent = term;
          chip.addEventListener('click', function () {
            document.getElementById('q').value = term;
            executeCurrentAction();
          });
          wrap.appendChild(chip);
        });
        var clearBtn = document.createElement('button');
        clearBtn.type = 'button';
        clearBtn.className = 'recent-clear-btn';
        clearBtn.textContent = '履歴クリア';
        clearBtn.addEventListener('click', function () {
          safeRemoveStorage(HISTORY_STORAGE_KEY);
          renderQueryHistory();
        });
        wrap.appendChild(clearBtn);
      }
      renderQueryHistory();

      /* -------------------------------------------------------------
       * Autocompleter Suggest Dropdown (/autocompleter)
       * ------------------------------------------------------------- */
      var suggestBox = document.getElementById('suggest-box');
      var suggestDebounceTimer = null;
      var suggestAbortController = null;
      var activeSuggestIndex = -1;
      var preSuggestQuery = '';
      var isImeComposing = false;

      function closeSuggest() {
        if (suggestDebounceTimer) {
          clearTimeout(suggestDebounceTimer);
          suggestDebounceTimer = null;
        }
        if (suggestAbortController) {
          try { suggestAbortController.abort(); } catch (e) {}
          suggestAbortController = null;
        }
        suggestBox.classList.remove('show');
        suggestBox.innerHTML = '';
        activeSuggestIndex = -1;
        preSuggestQuery = '';
        var qEl = document.getElementById('q');
        if (qEl) {
          qEl.setAttribute('aria-expanded', 'false');
          qEl.removeAttribute('aria-activedescendant');
        }
      }

      function setActiveSuggestAria() {
        var qEl = document.getElementById('q');
        if (!qEl) return;
        qEl.setAttribute('aria-expanded', 'true');
        if (activeSuggestIndex >= 0) {
          var items = suggestBox.querySelectorAll('.suggest-item');
          if (items[activeSuggestIndex]) {
            qEl.setAttribute('aria-activedescendant', items[activeSuggestIndex].id);
          }
        } else {
          qEl.removeAttribute('aria-activedescendant');
        }
      }

      function extractSuggestions(data) {
        if (!data) return [];
        var raw = [];
        if (Array.isArray(data)) {
          // OpenSearch 5-tuple format: [query, [sug1, sug2, ...], ...]
          if (data.length >= 2 && Array.isArray(data[1])) {
            raw = data[1];
          } else {
            // Flat list format: [sug1, sug2, ...]
            raw = data;
          }
        } else if (typeof data === 'object' && Array.isArray(data.suggestions)) {
          raw = data.suggestions;
        }

        var results = [];
        var seen = Object.create(null);
        for (var i = 0; i < raw.length; i++) {
          var item = raw[i];
          var str = '';
          if (typeof item === 'string') {
            str = item;
          } else if (item && typeof item === 'object') {
            str = item.phrase || item.query || item.suggestion || item.text || item.value || '';
          }
          if (typeof str === 'string') {
            var trimmed = str.trim();
            if (trimmed && trimmed !== '[object Object]' && !seen[trimmed]) {
              seen[trimmed] = true;
              results.push(trimmed);
            }
          }
        }
        return results;
      }

      function getActiveAutocompleteBackend() {
        // Only send explicit user preference; unset leaves server settings.yml in charge.
        return safeGetStorage('sxng_pref_autocomplete', null);
      }

      function fetchSuggestions(query) {
        var backend = getActiveAutocompleteBackend();
        var isCjk = /[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]/.test(query || '');
        if (!query || (query.length < 2 && !isCjk) || isUrlText(query) || backend === 'off') {
          closeSuggest();
          return;
        }
        if (suggestAbortController) {
          try { suggestAbortController.abort(); } catch (e) {}
        }
        suggestAbortController = new AbortController();
        var sugSignal = suggestAbortController.signal;
        var extra = (backend && backend !== 'off') ? ('&autocomplete=' + encodeURIComponent(backend)) : '';
        fetch('/autocompleter?q=' + encodeURIComponent(query) + extra, {
          signal: sugSignal,
          headers: {
            'X-Requested-With': 'XMLHttpRequest',
            'Accept': 'application/json'
          }
        })
          .then(parseJsonResponse)
          .then(function (data) {
            if (sugSignal.aborted) return;
            var curQ = document.getElementById('q').value.trim();
            if (!curQ || isUrlText(curQ) || curQ.toLowerCase() !== query.toLowerCase()) {
              if (!curQ || isUrlText(curQ)) {
                closeSuggest();
              }
              return;
            }
            var list = extractSuggestions(data);
            if (!list.length) {
              closeSuggest();
              return;
            }
            suggestBox.innerHTML = '';
            activeSuggestIndex = -1;
            list.slice(0, 8).forEach(function (item, idx) {
              var div = document.createElement('div');
              div.className = 'suggest-item';
              div.setAttribute('role', 'option');
              div.id = 'suggest-opt-' + idx;
              div.setAttribute('aria-selected', 'false');
              div.innerHTML = icon('search') + '<span>' + escapeHtml(item) + '</span>';
              div.addEventListener('pointerdown', function (e) {
                if (e.pointerType === 'mouse' && e.button !== 0) return;
                e.preventDefault();
                document.getElementById('q').value = item;
                closeSuggest();
                executeCurrentAction();
              });
              suggestBox.appendChild(div);
            });
            suggestBox.classList.add('show');
            setActiveSuggestAria();
          })
          .catch(function (err) {
            if (err && err.name === 'AbortError') return;
            closeSuggest();
          });
      }

      function scheduleSuggestFetch(val) {
        clearTimeout(suggestDebounceTimer);
        if (isImeComposing) return;
        suggestDebounceTimer = setTimeout(function () {
          if (!isImeComposing) fetchSuggestions(val);
        }, 180);
      }

      document.getElementById('q').addEventListener('compositionstart', function () {
        isImeComposing = true;
        clearTimeout(suggestDebounceTimer);
      });
      document.getElementById('q').addEventListener('compositionend', function () {
        isImeComposing = false;
        var val = this.value.trim();
        syncInputOptionsVisibility();
        scheduleSuggestFetch(val);
      });
      document.getElementById('q').addEventListener('input', function (e) {
        preSuggestQuery = '';
        var val = this.value.trim();
        syncInputOptionsVisibility();
        if (e && e.isComposing) return;
        scheduleSuggestFetch(val);
      });
      document.getElementById('q').addEventListener('focusout', function (e) {
        if (e && e.relatedTarget && suggestBox && suggestBox.contains(e.relatedTarget)) return;
        closeSuggest();
      });

      document.getElementById('q').addEventListener('keydown', function (e) {
        if (e.isComposing || e.keyCode === 229) return;
        var items = suggestBox.querySelectorAll('.suggest-item');
        if (!items.length || !suggestBox.classList.contains('show')) return;

        function applySuggestIndex(nextIdx) {
          if (activeSuggestIndex === -1) {
            preSuggestQuery = document.getElementById('q').value;
          }
          activeSuggestIndex = nextIdx;
          items.forEach(function (el, i) {
            el.classList.toggle('active', i === activeSuggestIndex);
            el.setAttribute('aria-selected', i === activeSuggestIndex ? 'true' : 'false');
          });
          if (items[activeSuggestIndex] && items[activeSuggestIndex].scrollIntoView) {
            items[activeSuggestIndex].scrollIntoView({ block: 'nearest' });
          }
          var selSpan = items[activeSuggestIndex].querySelector('span');
          if (selSpan) document.getElementById('q').value = selSpan.textContent;
          setActiveSuggestAria();
        }

        if (e.key === 'ArrowDown') {
          e.preventDefault();
          applySuggestIndex((activeSuggestIndex + 1) % items.length);
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          applySuggestIndex(activeSuggestIndex <= 0 ? (items.length - 1) : (activeSuggestIndex - 1));
        } else if (e.key === 'Enter') {
          if (activeSuggestIndex >= 0 && items[activeSuggestIndex]) {
            e.preventDefault();
            var chosen = items[activeSuggestIndex].querySelector('span').textContent;
            document.getElementById('q').value = chosen;
            closeSuggest();
            executeCurrentAction();
          }
        } else if (e.key === 'Escape') {
          e.stopPropagation();
          var restoreQ = (activeSuggestIndex >= 0) ? preSuggestQuery : null;
          closeSuggest();
          if (restoreQ !== null) {
            document.getElementById('q').value = restoreQ;
            syncInputOptionsVisibility();
          }
        }
      });

      document.addEventListener('click', function (e) {
        if (!document.getElementById('ws-form').contains(e.target)) {
          closeSuggest();
        }
      });

      /* -------------------------------------------------------------
       * UI Mode & Visibility Sync
       * ------------------------------------------------------------- */
      function syncInputOptionsVisibility() {
        if (state.mode === 'agent' || state.mode === 'settings') return;
        var qVal = document.getElementById('q').value.trim();
        var searchOpts = document.getElementById('search-options-row');
        var classicOpts = document.getElementById('classic-options-row');
        var scrapeOpts = document.getElementById('scrape-options-row');
        var runBtn = document.getElementById('run-btn');
        var isUrl = isUrlText(qVal);

        if (isUrl) {
          searchOpts.hidden = true;
          classicOpts.hidden = true;
          scrapeOpts.hidden = false;
          runBtn.innerHTML = icon('fileText') + '<span>URL 本文抽出</span>';
        } else if (state.mode === 'classic') {
          searchOpts.hidden = true;
          classicOpts.hidden = false;
          scrapeOpts.hidden = true;
          runBtn.innerHTML = icon('search') + '<span>検索</span>';
        } else {
          searchOpts.hidden = false;
          classicOpts.hidden = true;
          scrapeOpts.hidden = true;
          var depthVal = document.getElementById('opt-depth').value;
          runBtn.innerHTML = (depthVal === 'fast')
            ? (icon('zap') + '<span>Fast Search</span>')
            : (depthVal === 'balanced'
              ? (icon('sparkles') + '<span>Retrieval Search</span>')
              : (icon('sparkles') + '<span>Deep Search</span>'));
        }
      }

      function setMode(mode) {
        var skipHistory = arguments[1];
        var prevMode = state.mode;
        closeSuggest();
        if (mode !== prevMode) {
          cancelPingRequests();
          if (settingsLoadController) {
            try { settingsLoadController.abort(); } catch (e) {}
            settingsLoadController = null;
          }
          if (agentHubLoadController) {
            try { agentHubLoadController.abort(); } catch (e) {}
            agentHubLoadController = null;
          }
        }
        if (mode !== prevMode && (!skipHistory || mode === 'agent' || mode === 'settings')) {
          activeRequestContainer = null;
          cancelPendingRequest();
        }
        state.mode = mode;
        state.selectedCardIndex = -1;
        document.querySelectorAll('.nav-tab').forEach(function (t) {
          var isSelected = (t.dataset.mode === mode);
          t.classList.toggle('active', isSelected);
          t.setAttribute('aria-selected', isSelected ? 'true' : 'false');
          t.setAttribute('tabindex', isSelected ? '0' : '-1');
        });

        var inputPanel = document.getElementById('input-panel');
        var mainSplit = document.getElementById('main-split-view');
        var classicView = document.getElementById('classic-search-view');
        var agentHub = document.getElementById('agent-hub-view');
        var settingsView = document.getElementById('settings-view');

        inputPanel.hidden = (mode === 'agent' || mode === 'settings');
        mainSplit.hidden = (mode !== 'deep');
        classicView.hidden = (mode !== 'classic');
        agentHub.hidden = (mode !== 'agent');
        settingsView.hidden = (mode !== 'settings');

        if (mode === 'agent') {
          loadAgentHub();
        } else if (mode === 'settings') {
          loadSettingsDashboard();
        } else {
          syncInputOptionsVisibility();
        }

        var tBar = document.getElementById('telemetry-bar');
        if (tBar) {
          if (mode !== 'deep') {
            tBar.classList.remove('visible');
          } else if (state.markdown) {
            tBar.classList.add('visible');
          }
        }

        if (!skipHistory) {
          updateUrlState(false);
        }
      }

      document.getElementById('opt-depth').addEventListener('change', function () {
        syncInputOptionsVisibility();
        updateUrlState(true);
      });
      addListener('opt-count', 'change', function () {
        updateUrlState(true);
      });
      addListener('opt-tokens', 'change', function () {
        state.maxTokens = parseInt(this.value, 10) || 3000;
        updateContextView();
        updateUrlState(true);
      });
      addListener('opt-site', 'change', function () {
        updateUrlState(true);
      });

      var navTabs = Array.prototype.slice.call(document.querySelectorAll('.nav-tab'));
      navTabs.forEach(function (btn, idx) {
        btn.addEventListener('click', function () {
          setMode(btn.dataset.mode);
        });
        btn.addEventListener('keydown', function (e) {
          var nextIdx = -1;
          if (e.key === 'ArrowRight') nextIdx = (idx + 1) % navTabs.length;
          else if (e.key === 'ArrowLeft') nextIdx = (idx + navTabs.length - 1) % navTabs.length;
          else if (e.key === 'Home') nextIdx = 0;
          else if (e.key === 'End') nextIdx = navTabs.length - 1;
          if (nextIdx >= 0) {
            e.preventDefault();
            navTabs[nextIdx].focus();
            setMode(navTabs[nextIdx].dataset.mode);
          }
        });
      });

      // Classic Category buttons
      document.querySelectorAll('#classic-cat-chips .cat-btn').forEach(function (btn) {
        btn.addEventListener('click', function () {
          document.querySelectorAll('#classic-cat-chips .cat-btn').forEach(function (b) {
            b.classList.remove('active');
            b.setAttribute('aria-pressed', 'false');
          });
          btn.classList.add('active');
          btn.setAttribute('aria-pressed', 'true');
          state.classicCategory = btn.dataset.cat || '';
          state.classicPage = 1;
          var qVal = document.getElementById('q').value.trim();
          if (qVal) {
            runClassicSearch(qVal, 1);
          } else {
            cancelPendingRequest();
          }
        });
      });

      document.querySelectorAll('.chip[data-preset]').forEach(function (chip) {
        chip.addEventListener('click', function () {
          var p = chip.dataset.preset;
          var siteInput = document.getElementById('opt-site');
          if (p === 'docs') siteInput.value = 'docs.python.org, developer.mozilla.org, react.dev, fastapi.tiangolo.com';
          else if (p === 'github') siteInput.value = 'github.com, stackoverflow.com';
          else if (p === 'academic') siteInput.value = 'arxiv.org, wikipedia.org';
          else if (p === 'clear') siteInput.value = '';
        });
      });

      bindSampleQueryChips();

      /* -------------------------------------------------------------
       * Lightweight Vanilla Markdown Preview Renderer
       * ------------------------------------------------------------- */
      function renderSimpleMarkdown(md) {
        if (!md) return '<p class="text-muted">(コンテキストが空です)</p>';
        var text = escapeHtml(String(md).replace(/[\u0001\u0002]/g, '')).replace(/\r\n?/g, '\n');

        // 1. Extract fenced code blocks in a single linear pass (handles unclosed fences cleanly)
        var codeBlocks = [];
        var srcLines = text.split('\n');
        var outLines = [];
        var inFence = false;
        var fenceLang = '';
        var fenceBuf = [];
        for (var li = 0; li < srcLines.length; li++) {
          var line = srcLines[li];
          if (!inFence) {
            var openMatch = /^```([a-zA-Z0-9_-]*)[ \t]*$/.exec(line);
            if (openMatch) {
              inFence = true;
              fenceLang = openMatch[1] || '';
              fenceBuf = [];
              continue;
            }
            outLines.push(line);
          } else {
            if (/^```[ \t]*$/.test(line)) {
              var token = '\u0001@@CODE_BLOCK_' + codeBlocks.length + '@@\u0001';
              codeBlocks.push('<pre><code class="lang-' + fenceLang + '">' + fenceBuf.join('\n') + '</code></pre>');
              outLines.push('', token, '');
              inFence = false;
              fenceLang = '';
              fenceBuf = [];
            } else {
              fenceBuf.push(line);
            }
          }
        }
        if (inFence) {
          var openToken = '\u0001@@CODE_BLOCK_' + codeBlocks.length + '@@\u0001';
          codeBlocks.push('<pre><code class="lang-' + fenceLang + '">' + fenceBuf.join('\n') + '</code></pre>');
          outLines.push('', openToken, '');
        }
        text = outLines.join('\n');

        // 2. Extract inline code with unique non-printable tokens
        var inlineCodes = [];
        text = text.replace(/`([^`\n]+)`/g, function (_, code) {
          var token = '\u0002@@INLINE_CODE_' + inlineCodes.length + '@@\u0002';
          inlineCodes.push('<code>' + code + '</code>');
          return token;
        });

        // 3. Normalize single-newline block transitions so packed markdown renders headings, lists, and blockquotes cleanly
        text = text.replace(/^(#{1,6} .*)$/gm, '\n\n$1\n\n');
        text = text.replace(/^(-{3,})$/gm, '\n\n$1\n\n');
        text = text.replace(/^(?!&gt;)(.+)\n(?=&gt;)/gm, '$1\n\n');
        text = text.replace(/^(&gt;.*)\n(?!&gt;|\n)/gm, '$1\n\n');
        text = text.replace(/^(?![\-\*]\s)(.+)\n(?=[\-\*]\s)/gm, '$1\n\n');
        text = text.replace(/^([\-\*]\s.*)\n(?![\-\*]\s|\n)/gm, '$1\n\n');

        var rawBlocks = text.split(/\n{2,}/);
        var htmlBlocks = [];

        for (var i = 0; i < rawBlocks.length; i++) {
          var block = rawBlocks[i].trim();
          if (!block) continue;

          // Check if block is a preserved code block token
          if (/^\u0001@@CODE_BLOCK_\d+@@\u0001$/.test(block)) {
            htmlBlocks.push(block);
            continue;
          }

          // Check if block is horizontal rule
          if (/^-{3,}$/.test(block)) {
            htmlBlocks.push('<hr>');
            continue;
          }

          // Check if block is heading (h1-h6)
          var headingMatch = /^(#{1,6}) (.*)$/.exec(block);
          if (headingMatch) {
            var hLevel = headingMatch[1].length;
            htmlBlocks.push('<h' + hLevel + '>' + headingMatch[2] + '</h' + hLevel + '>');
            continue;
          }

          // Check if block is blockquote
          if (/^&gt;\s?(.*$)/m.test(block)) {
            var bqLines = block.split(/\n/).map(function (line) {
              return line.replace(/^&gt;\s?/, '');
            });
            htmlBlocks.push('<blockquote>' + bqLines.join('<br>') + '</blockquote>');
            continue;
          }

          // Check if block is an unordered list (lines starting with - or *)
          var lines = block.split(/\n/);
          var isList = lines.length > 0 && lines.every(function (l) { return /^[\-\*]\s+/.test(l.trim()); });
          if (isList) {
            var listItems = lines.map(function (l) {
              return '<li>' + l.trim().replace(/^[\-\*]\s+/, '') + '</li>';
            });
            htmlBlocks.push('<ul>' + listItems.join('') + '</ul>');
            continue;
          }

          // Regular paragraph: replace single newlines with <br>
          htmlBlocks.push('<p>' + block.replace(/\n/g, '<br>') + '</p>');
        }

        var fullHtml = htmlBlocks.join('\n');

        // 4. Tokenize links BEFORE bold/italic so URLs containing '*' cannot be corrupted
        var linkTokens = [];
        fullHtml = fullHtml.replace(/\[((?:\\.|[^\]\\\n<>])+)\]\((https?:\/\/[^\s\)\"\'<>\u0001\u0002]+)\)/g, function (_, label, rawUrl) {
          var strippedRaw = rawUrl.split('&quot;')[0].split('&#39;')[0];
          var cleanUrl = safeHttpUrl(strippedRaw.replace(/&amp;/g, '&'));
          var displayLabel = label.replace(/\\([\\\[\]])/g, '$1')
            .replace(/\*\*([^*\n<>]+)\*\*/g, '<strong>$1</strong>')
            .replace(/\*([^*\n<>]+)\*/g, '<em>$1</em>');
          if (cleanUrl === '#') {
            return displayLabel;
          }
          var token = '\u0001@@LINK_' + linkTokens.length + '@@\u0001';
          linkTokens.push('<a href="' + escapeHtml(cleanUrl) + '" target="_blank" rel="noopener noreferrer">' + displayLabel + '</a>');
          return token;
        });

        // 5. Bold & Italic (applied outside code blocks, links, and HTML tags/newlines)
        fullHtml = fullHtml.replace(/\*\*([^*\n<>]+)\*\*/g, '<strong>$1</strong>');
        fullHtml = fullHtml.replace(/\*([^*\n<>]+)\*/g, '<em>$1</em>');

        // 6. Single-pass linear restore for links, inline code, and fenced code blocks
        fullHtml = fullHtml.replace(/\u0001@@LINK_(\d+)@@\u0001/g, function (m, idx) {
          var i = parseInt(idx, 10);
          return i < linkTokens.length ? linkTokens[i] : m;
        });
        fullHtml = fullHtml.replace(/\u0002@@INLINE_CODE_(\d+)@@\u0002/g, function (m, idx) {
          var i = parseInt(idx, 10);
          return i < inlineCodes.length ? inlineCodes[i] : m;
        });
        fullHtml = fullHtml.replace(/\u0001@@CODE_BLOCK_(\d+)@@\u0001/g, function (m, idx) {
          var i = parseInt(idx, 10);
          return i < codeBlocks.length ? codeBlocks[i] : m;
        });

        return fullHtml;
      }

      function updateContextView() {
        var ta = document.getElementById('ctx-output');
        var taPanel = document.getElementById('ctx-output-panel');
        var prev = document.getElementById('ctx-preview');

        if (state.ctxTab === 'preview') {
          ta.hidden = true;
          if (taPanel) taPanel.hidden = true;
          prev.hidden = false;
          prev.innerHTML = renderSimpleMarkdown(state.markdown || state.prompt || '');
        } else {
          prev.hidden = true;
          if (taPanel) taPanel.hidden = false;
          ta.hidden = false;
          if (state.ctxTab === 'markdown') ta.value = state.markdown || '';
          else if (state.ctxTab === 'prompt') ta.value = state.prompt || '';
          else if (state.ctxTab === 'json') ta.value = state.jsonStr || '';
          else if (state.ctxTab === 'curl') ta.value = state.curlStr || '';
        }

        var tok = estimateTokens(state.markdown || '');
        var budget = state.maxTokens || 3000;
        var pct = Math.min(100, Math.round((tok / Math.max(budget, 1)) * 100));
        document.getElementById('token-usage-label').textContent = '~' + tok + ' / ' + budget + ' tokens (' + pct + '%)';
        document.getElementById('token-bar-fill').style.width = pct + '%';
      }

      var ctxTabs = Array.prototype.slice.call(document.querySelectorAll('.ctx-tab'));
      function selectCtxTab(ctxName) {
        state.ctxTab = ctxName;
        var taPanel = document.getElementById('ctx-output-panel');
        ctxTabs.forEach(function (t) {
          var isSelected = (t.dataset.ctx === state.ctxTab);
          t.classList.toggle('active', isSelected);
          t.setAttribute('aria-selected', isSelected ? 'true' : 'false');
          t.setAttribute('tabindex', isSelected ? '0' : '-1');
          if (isSelected && ctxName !== 'preview' && taPanel && t.id) {
            taPanel.setAttribute('aria-labelledby', t.id);
          }
        });
        updateContextView();
      }
      ctxTabs.forEach(function (tab, idx) {
        tab.addEventListener('click', function () {
          selectCtxTab(tab.dataset.ctx);
        });
        tab.addEventListener('keydown', function (e) {
          var nextIdx = -1;
          if (e.key === 'ArrowRight') nextIdx = (idx + 1) % ctxTabs.length;
          else if (e.key === 'ArrowLeft') nextIdx = (idx + ctxTabs.length - 1) % ctxTabs.length;
          else if (e.key === 'Home') nextIdx = 0;
          else if (e.key === 'End') nextIdx = ctxTabs.length - 1;
          if (nextIdx >= 0) {
            e.preventDefault();
            ctxTabs[nextIdx].focus();
            selectCtxTab(ctxTabs[nextIdx].dataset.ctx);
          }
        });
      });

      document.getElementById('ctx-copy-btn').addEventListener('click', function () {
        var val = (state.ctxTab === 'preview' || state.ctxTab === 'markdown') ? state.markdown : document.getElementById('ctx-output').value;
        copyWithFeedback(val, this, 'コピー完了');
      });
      document.getElementById('copy-md-main').addEventListener('click', function () {
        copyWithFeedback(state.markdown, this, 'Markdownコピー済');
      });
      document.getElementById('copy-prompt-main').addEventListener('click', function () {
        copyWithFeedback(state.prompt, this, 'プロンプトコピー済');
      });
      document.getElementById('copy-json-main').addEventListener('click', function () {
        copyWithFeedback(state.jsonStr, this, 'JSONコピー済');
      });
      document.getElementById('download-md-btn').addEventListener('click', function () {
        if (!state.markdown) return;
        var blob = new Blob([state.markdown], { type: 'text/markdown;charset=utf-8' });
        var objUrl = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = objUrl;
        a.download = 'searxng-context.md';
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(objUrl); }, 1000);
      });

      /* -------------------------------------------------------------
       * Skeleton Loader Renderer
       * ------------------------------------------------------------- */
      function renderSkeletonCards(container, count) {
        container.innerHTML = '';
        container.setAttribute('aria-busy', 'true');
        for (var i = 0; i < (count || 4); i++) {
          var card = document.createElement('div');
          card.className = 'skeleton-card';
          card.innerHTML =
            '<div class="skeleton-line meta"></div>' +
            '<div class="skeleton-line title"></div>' +
            '<div class="skeleton-line body1"></div>' +
            '<div class="skeleton-line body2"></div>';
          container.appendChild(card);
        }
      }

      function renderHighlights(container, highlights, fallbackContent) {
        var list = (Array.isArray(highlights) && highlights.length) ? highlights : (fallbackContent ? [fallbackContent] : []);
        list.forEach(function (h) {
          if (h == null) return;
          var hStr = typeof h === 'string' ? h : (typeof h === 'object' ? (h.text || h.quote || '') : String(h));
          if (!hStr) return;
          if (hStr.indexOf('```') === 0) {
            var pre = document.createElement('pre');
            pre.className = 'highlight-code';
            pre.textContent = hStr.replace(/^```[a-zA-Z0-9_-]*\n?/, '').replace(/```$/, '');
            container.appendChild(pre);
          } else {
            var div = document.createElement('div');
            div.className = 'highlight-block';
            div.textContent = hStr;
            container.appendChild(div);
          }
        });
      }

      /* -------------------------------------------------------------
       * Deep Search Mode Result Cards
       * ------------------------------------------------------------- */
      function renderSearchResults(items, query) {
        var container = document.getElementById('results-container');
        container.innerHTML = '';
        state.selectedCardIndex = -1;

        if (!items || !items.length) {
          var empty = document.createElement('div');
          empty.className = 'empty-state';
          empty.innerHTML = '<h2>検索結果が見つかりませんでした</h2><p>別のキーワードまたはフィルタ条件でお試しください。</p>';
          container.appendChild(empty);
          return;
        }

        items.forEach(function (item, idx) {
          var card = document.createElement('article');
          card.className = 'result-card';
          card.dataset.index = String(idx);

          var top = document.createElement('div');
          top.className = 'card-top';

          var leftMeta = document.createElement('div');
          leftMeta.className = 'card-left-meta';

          var rankSpan = document.createElement('span');
          rankSpan.className = 'card-rank';
          rankSpan.textContent = '[' + (idx + 1) + ']';

          var domainWrap = document.createElement('span');
          domainWrap.className = 'card-domain-wrap';

          var domain = item.domain || (function () {
            try { return new URL(item.url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
          })();

          if (domain) {
            domainWrap.appendChild(createFaviconElement(domain));
          }

          var domSpan = document.createElement('span');
          domSpan.className = 'card-domain';
          domSpan.textContent = domain;
          domainWrap.appendChild(domSpan);

          leftMeta.appendChild(rankSpan);
          leftMeta.appendChild(domainWrap);

          var badges = document.createElement('div');
          badges.className = 'card-badges';

          if (typeof item.score === 'number' && item.score > 0) {
            var scorePill = document.createElement('span');
            scorePill.className = 'pill ' + (item.score >= 1.5 ? 'pill-emerald' : 'pill-accent');
            scorePill.textContent = 'Score ' + item.score.toFixed(2);
            badges.appendChild(scorePill);
          }
          if (item.is_scraped) {
            var scPill = document.createElement('span');
            scPill.className = 'pill pill-emerald';
            scPill.innerHTML = icon('check', 'ui-icon-sm') + '<span>本文抽出済</span>';
            badges.appendChild(scPill);
          } else if (item.source || item.engine) {
            var srcPill = document.createElement('span');
            srcPill.className = 'pill';
            srcPill.textContent = item.source || item.engine;
            badges.appendChild(srcPill);
          }

          top.appendChild(leftMeta);
          top.appendChild(badges);
          card.appendChild(top);

          var itemHref = safeHttpUrl(item.url);
          var titleEl = document.createElement('div');
          titleEl.className = 'card-title';
          var link = document.createElement('a');
          link.href = itemHref;
          if (itemHref !== '#') {
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
          }
          link.textContent = item.title || item.url || '';
          titleEl.appendChild(link);
          card.appendChild(titleEl);

          var hlWrap = document.createElement('div');
          renderHighlights(hlWrap, item.highlights, item.content);
          card.appendChild(hlWrap);

          var actions = document.createElement('div');
          actions.className = 'card-actions';

          var drawerId = 'deep-scrape-drawer-' + idx;
          var scrapeBtn = document.createElement('button');
          scrapeBtn.type = 'button';
          scrapeBtn.className = 'btn btn-sm';
          scrapeBtn.setAttribute('data-action', 'toggle-scrape');
          scrapeBtn.innerHTML = icon('fileText') + '<span>本文抽出</span>';
          scrapeBtn.setAttribute('aria-expanded', 'false');
          scrapeBtn.setAttribute('aria-controls', drawerId);
          if (itemHref === '#') {
            scrapeBtn.disabled = true;
          }
          scrapeBtn.addEventListener('click', function () {
            if (itemHref === '#') return;
            var existing = card.querySelector('.inline-scrape-drawer');
            if (existing && existing.dataset.loading === '1') {
              return;
            }
            if (existing && existing.dataset.failed !== '1') {
              var isHidden = existing.hidden;
              existing.hidden = !isHidden;
              scrapeBtn.setAttribute('aria-expanded', isHidden ? 'true' : 'false');
              return;
            }
            var drawer = existing || document.createElement('div');
            drawer.className = 'inline-scrape-drawer';
            drawer.id = drawerId;
            drawer.hidden = false;
            drawer.dataset.loading = '1';
            delete drawer.dataset.failed;
            drawer.innerHTML = '<span class="ui-spinner"></span> URLから本文を抽出中...';
            if (!existing) card.appendChild(drawer);
            scrapeBtn.disabled = true;
            scrapeBtn.setAttribute('aria-expanded', 'true');
            var inlineCtrl = new AbortController();
            activeInlineControllers.add(inlineCtrl);
            fetchJson('/api/scrape_analyze?url=' + encodeURIComponent(itemHref) + '&q=' + encodeURIComponent(query || ''), { signal: inlineCtrl.signal })
              .then(function (res) {
                if (inlineCtrl.signal.aborted || !drawer.isConnected) return;
                delete drawer.dataset.loading;
                scrapeBtn.disabled = false;
                if (res.error) {
                  drawer.dataset.failed = '1';
                  drawer.innerHTML = icon('alert') + ' 抽出失敗: ' + escapeHtml(res.error);
                  return;
                }
                drawer.textContent = res.content || '(本文なし)';
              })
              .catch(function (e) {
                if (inlineCtrl.signal.aborted || !drawer.isConnected) return;
                delete drawer.dataset.loading;
                scrapeBtn.disabled = false;
                drawer.dataset.failed = '1';
                var errInfo = formatFetchErrorInfo(e, '抽出失敗', '通信エラー');
                drawer.innerHTML = icon('alert') + ' ' + errInfo.heading + ': ' + escapeHtml(errInfo.message);
              })
              .finally(function () {
                activeInlineControllers.delete(inlineCtrl);
              });
          });

          var copyItemBtn = document.createElement('button');
          copyItemBtn.type = 'button';
          copyItemBtn.className = 'btn btn-sm';
          copyItemBtn.setAttribute('aria-label', '引用をコピー');
          copyItemBtn.setAttribute('data-action', 'copy-citation');
          copyItemBtn.innerHTML = icon('copy') + '<span>引用コピー</span>';
          copyItemBtn.addEventListener('click', function () {
            var hParts = [];
            if (Array.isArray(item.highlights)) {
              hParts = item.highlights.map(function (h) {
                if (typeof h === 'string') return h;
                if (h && typeof h === 'object') return String(h.text || h.quote || '');
                return h != null ? String(h) : '';
              }).filter(Boolean);
            }
            var hText = hParts.length ? hParts.join('\n\n') : String(item.content || '');
            var citeMd = '### [' + (idx + 1) + '] ' + formatMarkdownLink(item.title, item.url) + '\n> ' + hText.replace(/\n/g, '\n> ');
            copyWithFeedback(citeMd, copyItemBtn, 'コピー完了');
          });

          actions.appendChild(scrapeBtn);
          actions.appendChild(copyItemBtn);

          if (domain) {
            var filterDomBtn = document.createElement('button');
            filterDomBtn.type = 'button';
            filterDomBtn.className = 'btn btn-sm';
            filterDomBtn.textContent = 'site:' + domain;
            filterDomBtn.addEventListener('click', function () {
              document.getElementById('opt-site').value = domain;
              if (state.mode !== 'deep') setMode('deep');
              executeCurrentAction();
            });
            actions.appendChild(filterDomBtn);
          }

          card.appendChild(actions);
          container.appendChild(card);
        });
      }

      function normalizeSearchResponse(res, fallbackDepth, query) {
        var rawItems = Array.isArray(res && res.results)
          ? res.results.filter(function (it) { return it && typeof it === 'object'; })
          : [];
        var normalizedItems = rawItems.map(function (it) {
          var copy = {};
          for (var k in it) {
            if (Object.prototype.hasOwnProperty.call(it, k)) copy[k] = it[k];
          }
          if ((!copy.highlights || !copy.highlights.length) && Array.isArray(it.evidence) && it.evidence.length) {
            copy.highlights = it.evidence
              .map(function (ev) {
                var txt = ev && (ev.text || ev.quote || '');
                if (!txt) return '';
                return (ev.heading && ev.heading !== 'General') ? ('[' + ev.heading + '] ' + txt) : txt;
              })
              .filter(Boolean);
            if (copy.is_scraped === undefined) {
              copy.is_scraped = true;
            }
          }
          if (!copy.content && it.snippet) {
            copy.content = it.snippet;
          }
          if (!copy.source && !copy.engine && Array.isArray(it.engines) && it.engines.length) {
            copy.source = it.engines.join(', ');
          }
          return copy;
        });

        var md = (res && res.markdown) || '';
        var promptText = (res && res.rag_prompt) || '';
        if (!promptText && md) {
          promptText = '以下のWeb検索結果（引用番号 [1]〜）を根拠として、質問に正確かつ詳細に回答してください。\n\n## 質問\n' + (query || '') + '\n\n## 検索コンテキスト\n' + md;
        }
        var searchMeta = (res && res.search && typeof res.search === 'object') ? res.search : {};
        var queryMeta = (res && res.query && typeof res.query === 'object') ? res.query : {};
        var scrapedCount = (res && res.scraped_count != null)
          ? res.scraped_count
          : normalizedItems.filter(function (it) { return Boolean(it.is_scraped); }).length;

        return {
          items: normalizedItems,
          markdown: md,
          prompt: promptText,
          depthLabel: (res && res.search_depth) || searchMeta.mode || fallbackDepth,
          intentLabel: queryMeta.intent || (res && res.intent) || 'general',
          resultsCount: (res && res.results_count != null) ? res.results_count : normalizedItems.length,
          scrapedCount: scrapedCount,
          estimatedTokens: (res && res.estimated_tokens != null) ? res.estimated_tokens : estimateTokens(md),
          elapsedMs: (res && res.elapsed_ms != null) ? res.elapsed_ms : (searchMeta.elapsed_ms || 0),
          partial: Boolean((res && res.partial) || searchMeta.partial),
          warnings: Array.isArray(res && res.warnings) ? res.warnings : []
        };
      }

      function runUnifiedSearch(query) {
        cancelPendingRequest();
        var pendingTelBar = document.getElementById('telemetry-bar');
        if (pendingTelBar) pendingTelBar.classList.remove('visible');
        clearContextState();
        var urlSyncReplace = suppressUrlSync;
        var reqId = activeRequestId;
        currentAbortController = new AbortController();
        var signal = currentAbortController.signal;

        var depth = document.getElementById('opt-depth').value;
        var count = document.getElementById('opt-count').value;
        var maxTok = parseInt(document.getElementById('opt-tokens').value, 10) || 3000;
        var siteVal = document.getElementById('opt-site').value.trim();
        state.maxTokens = maxTok;

        var container = document.getElementById('results-container');
        activeRequestContainer = container;
        renderSkeletonCards(container, parseInt(count, 10) || 4);

        saveQueryHistory(query);
        closeSuggest();

        var params = new URLSearchParams({
          q: query,
          depth: depth,
          max_results: count,
          max_tokens: String(maxTok)
        });
        if (depth === 'balanced') params.set('mode', 'balanced');
        if (siteVal) params.set('site', siteVal);

        var url = '/deep_search?' + params.toString();
        var origin = window.location.origin;
        var curlModeArg = (depth === 'balanced')
          ? ' --data-urlencode "mode=balanced"'
          : ' --data-urlencode "depth=' + escapeShellDoubleQuoted(depth) + '"';
        var nextCurlStr = 'curl -sG "' + origin + '/deep_search" --data-urlencode "q=' + escapeShellDoubleQuoted(query) + '"' +
          curlModeArg +
          ' --data-urlencode "max_results=' + escapeShellDoubleQuoted(count) + '"' +
          ' --data-urlencode "max_tokens=' + escapeShellDoubleQuoted(String(maxTok)) + '"' +
          (siteVal ? (' --data-urlencode "site=' + escapeShellDoubleQuoted(siteVal) + '"') : '') +
          ' --data-urlencode "format=markdown"';

        fetchJson(url, { signal: signal })
          .then(function (res) {
            if (signal.aborted || reqId !== activeRequestId) return;
            container.setAttribute('aria-busy', 'false');
            var telBar = document.getElementById('telemetry-bar');
            if (res.error && (!res.results || !res.results.length)) {
              clearContextState();
              if (telBar) telBar.classList.remove('visible');
              container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' エラー</h2><p>' + escapeHtml(res.error) + '</p></div>';
              announceStatus('検索エラー: ' + String(res.error));
              if (state.mode === 'deep') updateUrlState(urlSyncReplace);
              return;
            }
            var norm = normalizeSearchResponse(res, depth, query);
            state.markdown = norm.markdown;
            state.prompt = norm.prompt;
            state.jsonStr = JSON.stringify(res, null, 2);
            state.curlStr = nextCurlStr;

            var badges = document.getElementById('telemetry-badges');
            if (telBar && state.mode === 'deep') telBar.classList.add('visible');
            if (badges) {
              var partialBadge = norm.partial ? '<span class="pill pill-amber">部分結果</span>' : '';
              var warnBadge = (norm.warnings && norm.warnings.length)
                ? '<span class="pill pill-amber" title="' + escapeHtml(norm.warnings.join(' / ')) + '">警告 ' + norm.warnings.length + '件</span>'
                : '';
              badges.innerHTML =
                '<span class="pill pill-accent">' + escapeHtml(norm.depthLabel) + ' (' + escapeHtml(norm.intentLabel) + ')</span>' +
                '<span class="pill pill-emerald">' + escapeHtml(norm.resultsCount) + '件 (本文抽出: ' + escapeHtml(norm.scrapedCount) + '件)</span>' +
                partialBadge +
                warnBadge +
                '<span class="pill">~' + escapeHtml(norm.estimatedTokens) + ' tokens</span>' +
                '<span class="pill">' + escapeHtml(norm.elapsedMs) + ' ms</span>';
            }

            renderSearchResults(norm.items, query);
            if (!norm.items.length && norm.warnings && norm.warnings.length) {
              container.innerHTML = '<div class="empty-state"><h2>検索結果なし</h2><p>' + escapeHtml(norm.warnings.join(' / ')) + '</p></div>';
            }
            announceStatus('検索完了: ' + norm.resultsCount + '件');
            updateContextView();
            if (state.mode === 'deep') updateUrlState(urlSyncReplace);
          })
          .catch(function (err) {
            if (signal.aborted || reqId !== activeRequestId) {
              if (activeRequestContainer !== container) {
                container.setAttribute('aria-busy', 'false');
                if (container.querySelector('.skeleton-card') && initialResultsEmptyHtml) {
                  container.innerHTML = initialResultsEmptyHtml;
                  clearContextState();
                  var abortTelBar = document.getElementById('telemetry-bar');
                  if (abortTelBar) abortTelBar.classList.remove('visible');
                  bindSampleQueryChips();
                }
              }
              return;
            }
            container.setAttribute('aria-busy', 'false');
            clearContextState();
            var telBar = document.getElementById('telemetry-bar');
            if (telBar) telBar.classList.remove('visible');
            var errInfo = formatFetchErrorInfo(err, 'エラー', '通信エラー');
            container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' ' + errInfo.heading + '</h2><p>' + escapeHtml(errInfo.message) + '</p></div>';
            announceStatus(errInfo.heading + ': ' + errInfo.message);
            if (state.mode === 'deep') updateUrlState(urlSyncReplace);
          });
      }

      /* -------------------------------------------------------------
       * Classic Search Mode Implementation (Text & Image Gallery)
       * ------------------------------------------------------------- */
      function updateClassicPagination(page, items) {
        var pagBar = document.getElementById('classic-pagination-bar');
        if (!pagBar) return;
        pagBar.hidden = false;
        var hasItems = Boolean(items && items.length > 0);
        var hasMore = hasItems && page < 100;
        var isLastPage = !hasMore;

        var indicator = document.getElementById('classic-page-indicator');
        if (indicator) {
          indicator.textContent = hasMore ? ('ページ ' + page + ' (次あり)') : ('ページ ' + page);
        }

        var prevBtn = document.getElementById('classic-prev-btn');
        if (prevBtn) prevBtn.disabled = (page <= 1);
        var nextBtn = document.getElementById('classic-next-btn');
        if (nextBtn) nextBtn.disabled = isLastPage;
      }

      function renderClassicSearchResults(items, query, page, category) {
        var activeCat = (category !== undefined && category !== null) ? category : (state.classicCategory || '');
        var container = document.getElementById('classic-results-container');
        container.innerHTML = '';
        state.selectedCardIndex = -1;

        if (!items || !items.length) {
          if (page > 1) {
            container.innerHTML = '<div class="empty-state"><h2>これ以上の検索結果はありません</h2><p>前のページに戻るか、キーワードを変更してください。</p></div>';
            updateClassicPagination(page, []);
          } else {
            container.innerHTML = '<div class="empty-state"><h2>検索結果が見つかりませんでした</h2><p>キーワードを変更するか、カテゴリーフィルターを切り替えてみてください。</p></div>';
            var pagBar = document.getElementById('classic-pagination-bar');
            if (pagBar) pagBar.hidden = true;
          }
          return;
        }

        // Image grid mode
        if (activeCat === 'images') {
          var grid = document.createElement('div');
          grid.className = 'image-results-grid';
          items.forEach(function (item) {
            var card = document.createElement('article');
            card.className = 'image-card';

            var thumbWrap = document.createElement('a');
            thumbWrap.className = 'image-card-thumb-wrap';
            var imgHref = safeHttpUrl(item.url);
            thumbWrap.href = imgHref;
            if (imgHref !== '#') {
              thumbWrap.target = '_blank';
              thumbWrap.rel = 'noopener noreferrer';
            }
            thumbWrap.title = item.title || '';

            var thumbSrc = item.thumbnail_src || item.thumbnail;
            var fullSrc = item.img_src || thumbSrc;
            var displaySrc = thumbSrc || fullSrc;
            var safeSrc = displaySrc ? safeImageUrl(displaySrc) : '';
            var safeFullSrc = fullSrc ? safeImageUrl(fullSrc) : '';

            if (safeSrc) {
              var img = document.createElement('img');
              img.className = 'image-card-thumb';
              img.src = safeSrc;
              img.alt = item.title || '';
              img.loading = 'lazy';
              img.referrerPolicy = 'no-referrer';
              img.onerror = function () {
                if (!this.dataset.retried && safeFullSrc && safeSrc !== safeFullSrc) {
                  this.dataset.retried = '1';
                  this.src = safeFullSrc;
                } else {
                  this.hidden = true;
                  if (!thumbWrap.querySelector('.image-card-placeholder')) {
                    var ph = document.createElement('div');
                    ph.className = 'image-card-placeholder';
                    ph.innerHTML = icon('image') + '<span>画像を表示できません</span>';
                    thumbWrap.appendChild(ph);
                  }
                }
              };
              thumbWrap.appendChild(img);
            } else {
              var ph = document.createElement('div');
              ph.className = 'image-card-placeholder';
              ph.innerHTML = icon('image') + '<span>画像プレビューなし</span>';
              thumbWrap.appendChild(ph);
            }

            if (item.resolution) {
              var resBadge = document.createElement('span');
              resBadge.className = 'image-res-badge';
              resBadge.textContent = item.resolution;
              thumbWrap.appendChild(resBadge);
            }

            var body = document.createElement('div');
            body.className = 'image-card-body';

            var a = document.createElement('a');
            var imgItemHref = safeHttpUrl(item.url);
            a.className = 'image-card-title';
            a.href = imgItemHref;
            if (imgItemHref !== '#') {
              a.target = '_blank';
              a.rel = 'noopener noreferrer';
            }
            a.textContent = item.title || item.url || '';

            var domRow = document.createElement('div');
            domRow.className = 'image-card-meta';

            var dom = document.createElement('span');
            dom.className = 'image-card-domain';
            dom.textContent = item.domain || (function () {
              try { return new URL(item.url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
            })();

            domRow.appendChild(dom);

            if (item.img_src) {
              var fullImgHref = safeHttpUrl(item.img_src);
              if (fullImgHref !== '#') {
                var fullLink = document.createElement('a');
                fullLink.className = 'image-full-link';
                fullLink.href = fullImgHref;
                fullLink.target = '_blank';
                fullLink.rel = 'noopener noreferrer';
                fullLink.title = '元画像を別タブで開く';
                fullLink.setAttribute('aria-label', '元画像を別タブで開く');
                fullLink.innerHTML = icon('externalLink');
                domRow.appendChild(fullLink);
              }
            }

            body.appendChild(a);
            body.appendChild(domRow);

            card.appendChild(thumbWrap);
            card.appendChild(body);
            grid.appendChild(card);
          });
          container.appendChild(grid);

          updateClassicPagination(page, items);
          return;
        }

        // Dedicated Video list mode
        if (activeCat === 'videos') {
          var vList = document.createElement('div');
          vList.className = 'video-results-list';
          items.forEach(function (item, idx) {
            var card = document.createElement('article');
            card.className = 'video-card';
            card.dataset.index = String(idx);

            var vItemHref = safeHttpUrl(item.url);
            var thumbWrap = document.createElement('a');
            thumbWrap.className = 'video-thumb-wrap';
            thumbWrap.href = vItemHref;
            if (vItemHref !== '#') {
              thumbWrap.target = '_blank';
              thumbWrap.rel = 'noopener noreferrer';
            }
            thumbWrap.title = item.title || '';

            var videoThumb = item.thumbnail || item.thumbnail_src || item.img_src;
            if (!videoThumb && item.url) {
              try {
                var parsedYt = new URL(item.url);
                var ytHost = (parsedYt.hostname || '').toLowerCase();
                var ytId = '';
                if (ytHost === 'youtu.be') {
                  ytId = (parsedYt.pathname || '').replace(/^\/+/, '').split('/')[0];
                } else if (ytHost === 'youtube.com' || ytHost === 'www.youtube.com' || ytHost === 'm.youtube.com') {
                  if (parsedYt.pathname === '/watch') ytId = parsedYt.searchParams.get('v') || '';
                  else if (parsedYt.pathname.indexOf('/shorts/') === 0) ytId = parsedYt.pathname.slice(8).split('/')[0];
                }
                if (/^[a-zA-Z0-9_-]{11}$/.test(ytId)) {
                  videoThumb = 'https://i.ytimg.com/vi/' + ytId + '/hqdefault.jpg';
                }
              } catch (e) {}
            }
            var safeVideoSrc = videoThumb ? safeImageUrl(videoThumb) : '';

            if (safeVideoSrc) {
              var img = document.createElement('img');
              img.className = 'video-thumb-img';
              img.src = safeVideoSrc;
              img.alt = item.title || '';
              img.loading = 'lazy';
              img.referrerPolicy = 'no-referrer';
              img.onerror = function () {
                this.hidden = true;
                if (!thumbWrap.querySelector('.video-thumb-placeholder')) {
                  var ph = document.createElement('div');
                  ph.className = 'video-thumb-placeholder';
                  ph.innerHTML = icon('play') + '<span>動画プレビュー</span>';
                  thumbWrap.appendChild(ph);
                }
              };
              thumbWrap.appendChild(img);
            } else {
              var ph = document.createElement('div');
              ph.className = 'video-thumb-placeholder';
              ph.innerHTML = icon('play') + '<span>動画</span>';
              thumbWrap.appendChild(ph);
            }

            var playOverlay = document.createElement('div');
            playOverlay.className = 'video-play-overlay';
            playOverlay.innerHTML = icon('play');
            thumbWrap.appendChild(playOverlay);

            if (item.length) {
              var durBadge = document.createElement('span');
              durBadge.className = 'video-duration-badge';
              durBadge.textContent = item.length;
              thumbWrap.appendChild(durBadge);
            }

            var contentDiv = document.createElement('div');
            contentDiv.className = 'video-card-content';

            var metaRow = document.createElement('div');
            metaRow.className = 'classic-meta-row';

            var urlSpan = document.createElement('span');
            urlSpan.className = 'classic-url-tag';
            var domain = item.domain || (function () {
              try { return new URL(item.url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
            })();
            if (domain) {
              urlSpan.appendChild(createFaviconElement(domain));
            }
            var dName = document.createElement('span');
            dName.textContent = domain || item.url;
            urlSpan.appendChild(dName);

            var badgeGroup = document.createElement('div');
            badgeGroup.className = 'card-badge-group';

            var engName = item.source || item.engine;
            if (engName) {
              var engPill = document.createElement('span');
              engPill.className = 'pill pill-accent';
              engPill.textContent = engName;
              badgeGroup.appendChild(engPill);
            }

            metaRow.appendChild(urlSpan);
            metaRow.appendChild(badgeGroup);
            contentDiv.appendChild(metaRow);

            var titleLink = document.createElement('a');
            titleLink.className = 'video-title-link';
            titleLink.href = vItemHref;
            if (vItemHref !== '#') {
              titleLink.target = '_blank';
              titleLink.rel = 'noopener noreferrer';
            }
            titleLink.textContent = item.title || item.url || '';
            contentDiv.appendChild(titleLink);

            if (item.content) {
              var descDiv = document.createElement('div');
              descDiv.className = 'video-snippet-text';
              descDiv.textContent = item.content;
              contentDiv.appendChild(descDiv);
            }

            var actRow = document.createElement('div');
            actRow.className = 'classic-actions-row';

            var watchBtn = document.createElement('a');
            watchBtn.className = 'btn btn-sm btn-primary';
            watchBtn.href = vItemHref;
            if (vItemHref !== '#') {
              watchBtn.target = '_blank';
              watchBtn.rel = 'noopener noreferrer';
            }
            watchBtn.setAttribute('aria-label', '動画を新しいタブで再生');
            watchBtn.innerHTML = icon('play') + '<span>動画を再生</span>';
            actRow.appendChild(watchBtn);

            var copyBtn = document.createElement('button');
            copyBtn.type = 'button';
            copyBtn.className = 'btn btn-sm';
            copyBtn.setAttribute('aria-label', '動画URLをコピー');
            copyBtn.setAttribute('data-action', 'copy-citation');
            copyBtn.innerHTML = icon('copy') + '<span>URLコピー</span>';
            copyBtn.addEventListener('click', function () {
              var citeText = formatMarkdownLink(item.title, item.url);
              copyWithFeedback(citeText, copyBtn, 'コピー済');
            });
            actRow.appendChild(copyBtn);

            contentDiv.appendChild(actRow);

            card.appendChild(thumbWrap);
            card.appendChild(contentDiv);
            vList.appendChild(card);
          });
          container.appendChild(vList);

          updateClassicPagination(page, items);
          return;
        }

        // Standard 1-column list
        items.forEach(function (item, idx) {
          var card = document.createElement('article');
          card.className = 'classic-card';
          card.dataset.index = String(idx);

          var metaRow = document.createElement('div');
          metaRow.className = 'classic-meta-row';

          var urlSpan = document.createElement('span');
          urlSpan.className = 'classic-url-tag';
          var domain = item.domain || (function () {
            try { return new URL(item.url).hostname.replace(/^www\./, ''); } catch (e) { return ''; }
          })();

          if (domain) {
            urlSpan.appendChild(createFaviconElement(domain));
          }
          var dName = document.createElement('span');
          dName.textContent = domain || item.url;
          urlSpan.appendChild(dName);

          var badgeGroup = document.createElement('div');
          badgeGroup.className = 'card-badge-group';

          var engName = item.source || item.engine;
          if (engName) {
            var engPill = document.createElement('span');
            engPill.className = 'pill pill-accent';
            engPill.textContent = engName;
            badgeGroup.appendChild(engPill);
          }

          metaRow.appendChild(urlSpan);
          metaRow.appendChild(badgeGroup);
          card.appendChild(metaRow);

          var cItemHref = safeHttpUrl(item.url);
          var titleLink = document.createElement('a');
          titleLink.className = 'classic-title-link';
          titleLink.href = cItemHref;
          if (cItemHref !== '#') {
            titleLink.target = '_blank';
            titleLink.rel = 'noopener noreferrer';
          }
          titleLink.textContent = item.title || item.url || '';
          card.appendChild(titleLink);

          var snippetDiv = document.createElement('div');
          snippetDiv.className = 'classic-snippet-text';
          snippetDiv.textContent = item.content || '(スニペットなし)';
          card.appendChild(snippetDiv);

          var actRow = document.createElement('div');
          actRow.className = 'classic-actions-row';

          var scrapeBtn = document.createElement('button');
          scrapeBtn.type = 'button';
          scrapeBtn.className = 'btn btn-sm';
          scrapeBtn.setAttribute('data-action', 'toggle-scrape');
          scrapeBtn.innerHTML = icon('fileText') + '<span>本文抽出</span>';
          var drawerId = 'classic-scrape-drawer-' + idx;
          scrapeBtn.setAttribute('aria-expanded', 'false');
          scrapeBtn.setAttribute('aria-controls', drawerId);
          if (cItemHref === '#') {
            scrapeBtn.disabled = true;
          }
          scrapeBtn.addEventListener('click', function () {
            if (cItemHref === '#') return;
            var ex = card.querySelector('.inline-scrape-drawer');
            if (ex && ex.dataset.loading === '1') {
              return;
            }
            if (ex && ex.dataset.failed !== '1') {
              var isHidden = ex.hidden;
              ex.hidden = !isHidden;
              scrapeBtn.setAttribute('aria-expanded', isHidden ? 'true' : 'false');
              return;
            }
            var d = ex || document.createElement('div');
            d.className = 'inline-scrape-drawer';
            d.id = drawerId;
            d.hidden = false;
            d.dataset.loading = '1';
            delete d.dataset.failed;
            d.innerHTML = '<span class="ui-spinner"></span> URL本文を抽出中...';
            if (!ex) card.appendChild(d);
            scrapeBtn.disabled = true;
            scrapeBtn.setAttribute('aria-expanded', 'true');
            var cInlineCtrl = new AbortController();
            activeInlineControllers.add(cInlineCtrl);
            fetchJson('/api/scrape_analyze?url=' + encodeURIComponent(cItemHref) + '&q=' + encodeURIComponent(query || ''), { signal: cInlineCtrl.signal })
              .then(function (res) {
                if (cInlineCtrl.signal.aborted || !d.isConnected) return;
                delete d.dataset.loading;
                scrapeBtn.disabled = false;
                if (res.error) {
                  d.dataset.failed = '1';
                  d.innerHTML = icon('alert') + ' 抽出エラー: ' + escapeHtml(res.error);
                } else {
                  d.textContent = res.content || '(本文なし)';
                }
              })
              .catch(function (e) {
                if (cInlineCtrl.signal.aborted || !d.isConnected) return;
                delete d.dataset.loading;
                scrapeBtn.disabled = false;
                d.dataset.failed = '1';
                var errInfo = formatFetchErrorInfo(e, '抽出エラー', '通信エラー');
                d.innerHTML = icon('alert') + ' ' + errInfo.heading + ': ' + escapeHtml(errInfo.message);
              })
              .finally(function () {
                activeInlineControllers.delete(cInlineCtrl);
              });
          });

          var copyBtn = document.createElement('button');
          copyBtn.type = 'button';
          copyBtn.className = 'btn btn-sm';
          copyBtn.setAttribute('aria-label', '引用をコピー');
          copyBtn.setAttribute('data-action', 'copy-citation');
          copyBtn.innerHTML = icon('copy') + '<span>引用コピー</span>';
          copyBtn.addEventListener('click', function () {
            var citeText = '### ' + formatMarkdownLink(item.title, item.url) + '\n> ' + (item.content || '').replace(/\n/g, '\n> ');
            copyWithFeedback(citeText, copyBtn, 'コピー済');
          });

          actRow.appendChild(scrapeBtn);
          actRow.appendChild(copyBtn);
          card.appendChild(actRow);

          container.appendChild(card);
        });

        // Pagination
        updateClassicPagination(page, items);
      }

      function runClassicSearch(query, page) {
        cancelPendingRequest();
        var urlSyncReplace = suppressUrlSync;
        var reqId = activeRequestId;
        currentAbortController = new AbortController();
        var signal = currentAbortController.signal;

        page = page || 1;
        state.classicPage = page;
        var cat = state.classicCategory || '';
        var tr = document.getElementById('classic-time-range').value || '';
        var count = document.getElementById('classic-count').value || '10';

        var container = document.getElementById('classic-results-container');
        var telPill = document.getElementById('classic-telemetry-pill');
        var ansContainer = document.getElementById('classic-answers-container');
        var pagBar = document.getElementById('classic-pagination-bar');
        if (telPill) telPill.hidden = true;
        if (ansContainer) ansContainer.innerHTML = '';
        if (pagBar) pagBar.hidden = true;
        activeRequestContainer = container;
        renderSkeletonCards(container, parseInt(count, 10) || 5);

        saveQueryHistory(query);
        closeSuggest();

        var params = new URLSearchParams({
          q: query,
          mode: 'classic',
          time_range: tr,
          count: count,
          page: String(page)
        });
        if (cat) {
          params.set('categories', cat);
        }

        fetchJson('/deep_search?' + params.toString(), { signal: signal })
          .then(function (res) {
            if (signal.aborted || reqId !== activeRequestId) return;
            container.setAttribute('aria-busy', 'false');
            var ansContainer = document.getElementById('classic-answers-container');
            var pagBar = document.getElementById('classic-pagination-bar');
            if (res.error && (!res.results || !res.results.length)) {
              if (telPill) telPill.hidden = true;
              if (ansContainer) ansContainer.innerHTML = '';
              if (pagBar) pagBar.hidden = true;
              container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' エラー</h2><p>' + escapeHtml(res.error) + '</p></div>';
              announceStatus('検索エラー: ' + String(res.error));
              if (state.mode === 'classic') updateUrlState(urlSyncReplace);
              return;
            }
            if (telPill) {
              telPill.hidden = false;
              var unrespHtml = '';
              if (res.unresponsive_engines && res.unresponsive_engines.length) {
                var unrespText = res.unresponsive_engines.map(function (u) {
                  return Array.isArray(u) ? (u[0] + (u[1] ? ' (' + u[1] + ')' : '')) : String(u);
                }).join(', ');
                unrespHtml = ' <span class="pill pill-amber" title="' + escapeHtml(unrespText) + '">一部エンジン停止: ' + escapeHtml(res.unresponsive_engines.length) + '件</span>';
              }
              telPill.innerHTML = '取得: ' + escapeHtml(res.results_count || 0) + '件 (' + escapeHtml(res.elapsed_ms || 0) + ' ms)' +
                (cat ? ' &middot; カテゴリー: ' + escapeHtml(cat) : '') +
                (tr ? ' &middot; 期間: ' + escapeHtml(tr) : '') +
                unrespHtml;
            }

            // Direct answers box
            if (ansContainer) {
              ansContainer.innerHTML = '';
              if (res.answers && res.answers.length) {
                res.answers.forEach(function (a) {
                  var ansText = '';
                  if (typeof a === 'string') {
                    ansText = a;
                  } else if (a && typeof a === 'object') {
                    ansText = a.answer || a.text || a.content || JSON.stringify(a);
                  } else {
                    ansText = String(a || '');
                  }
                  var abox = document.createElement('div');
                  abox.className = 'classic-answer-box';
                  abox.innerHTML = '<strong>ダイレクトアンサー:</strong><br>' + escapeHtml(ansText);
                  ansContainer.appendChild(abox);
                });
              }
            }

            renderClassicSearchResults(res.results || [], query, page, cat);
            announceStatus('Classic 検索完了: ' + (res.results_count || 0) + '件');
            if (state.mode === 'classic') updateUrlState(urlSyncReplace);
          })
          .catch(function (err) {
            if (signal.aborted || reqId !== activeRequestId) {
              if (activeRequestContainer !== container) {
                container.setAttribute('aria-busy', 'false');
                if (container.querySelector('.skeleton-card') && initialClassicEmptyHtml) {
                  container.innerHTML = initialClassicEmptyHtml;
                  bindSampleQueryChips();
                }
              }
              return;
            }
            container.setAttribute('aria-busy', 'false');
            if (telPill) telPill.hidden = true;
            var ansContainer = document.getElementById('classic-answers-container');
            if (ansContainer) ansContainer.innerHTML = '';
            var pagBar = document.getElementById('classic-pagination-bar');
            if (pagBar) pagBar.hidden = true;
            var errInfo = formatFetchErrorInfo(err, 'エラー', '通信エラー');
            container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' ' + errInfo.heading + '</h2><p>' + escapeHtml(errInfo.message) + '</p></div>';
            announceStatus(errInfo.heading + ': ' + errInfo.message);
            if (state.mode === 'classic') updateUrlState(urlSyncReplace);
          });
      }

      addListener('classic-prev-btn', 'click', function () {
        var prevBtn = document.getElementById('classic-prev-btn');
        if (prevBtn && prevBtn.disabled) return;
        if (state.classicPage > 1) {
          var qVal = document.getElementById('q').value.trim();
          if (qVal) {
            runClassicSearch(qVal, state.classicPage - 1);
            window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? 'auto' : 'smooth' });
          }
        }
      });
      addListener('classic-next-btn', 'click', function () {
        var nextBtn = document.getElementById('classic-next-btn');
        if (nextBtn && nextBtn.disabled) return;
        var qVal = document.getElementById('q').value.trim();
        if (qVal && state.classicPage < 100) {
          runClassicSearch(qVal, Math.min(100, state.classicPage + 1));
          window.scrollTo({ top: 0, behavior: prefersReducedMotion() ? 'auto' : 'smooth' });
        }
      });
      var classicDeepBtn = document.getElementById('classic-deep-btn');
      if (classicDeepBtn) {
        classicDeepBtn.addEventListener('click', function () {
          var qVal = document.getElementById('q').value.trim();
          if (!qVal) {
            showToast('検索キーワードを入力してください');
            document.getElementById('q').focus();
            return;
          }
          setMode('deep');
          runUnifiedSearch(qVal);
        });
      }
      addListener('classic-time-range', 'change', function () {
        var qVal = document.getElementById('q').value.trim();
        if (qVal && state.mode === 'classic') runClassicSearch(qVal, 1);
      });
      addListener('classic-count', 'change', function () {
        var qVal = document.getElementById('q').value.trim();
        if (qVal && state.mode === 'classic') runClassicSearch(qVal, 1);
      });

      /* -------------------------------------------------------------
       * Scrape Mode Implementation
       * ------------------------------------------------------------- */
      function runScrapeMode(targetUrl) {
        cancelPendingRequest();
        var pendingTelBar = document.getElementById('telemetry-bar');
        if (pendingTelBar) pendingTelBar.classList.remove('visible');
        clearContextState();
        var urlSyncReplace = suppressUrlSync;
        var reqId = activeRequestId;
        currentAbortController = new AbortController();
        var signal = currentAbortController.signal;

        var maxLen = document.getElementById('opt-scrape-len').value || '8000';
        var focusQ = document.getElementById('opt-scrape-query').value.trim();
        var container = document.getElementById('results-container');
        activeRequestContainer = container;
        container.setAttribute('aria-busy', 'true');
        container.innerHTML = '<div class="empty-state"><h2><span class="ui-spinner"></span> URL 本文抽出中...</h2><p>' + escapeHtml(targetUrl) + '</p></div>';

        closeSuggest();

        var api = '/api/scrape_analyze?url=' + encodeURIComponent(targetUrl) + '&max_length=' + encodeURIComponent(maxLen);
        if (focusQ) api += '&q=' + encodeURIComponent(focusQ);
        var nextScrapeCurl = focusQ
          ? ('curl -sG "' + window.location.origin + '/api/scrape_analyze" --data-urlencode "url=' + escapeShellDoubleQuoted(targetUrl) + '" --data-urlencode "max_length=' + escapeShellDoubleQuoted(maxLen) + '" --data-urlencode "q=' + escapeShellDoubleQuoted(focusQ) + '"')
          : ('curl -sG "' + window.location.origin + '/scrape" --data-urlencode "url=' + escapeShellDoubleQuoted(targetUrl) + '" --data-urlencode "max_length=' + escapeShellDoubleQuoted(maxLen) + '"');

        fetchJson(api, { signal: signal })
          .then(function (res) {
            if (signal.aborted || reqId !== activeRequestId) return;
            container.setAttribute('aria-busy', 'false');
            var telBar = document.getElementById('telemetry-bar');
            if (res.error) {
              clearContextState();
              if (telBar) telBar.classList.remove('visible');
              container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' 抽出エラー</h2><p>' + escapeHtml(res.error) + '</p></div>';
              announceStatus('抽出エラー: ' + String(res.error));
              if (state.mode === 'deep') updateUrlState(urlSyncReplace);
              return;
            }
            state.markdown = res.markdown || res.content || '';
            state.prompt = res.rag_prompt || ('以下のWebページ抽出本文を根拠として要点を解説してください。\n\nURL: ' + targetUrl + '\n\n' + state.markdown);
            state.jsonStr = JSON.stringify(res, null, 2);
            state.curlStr = nextScrapeCurl;

            var badges = document.getElementById('telemetry-badges');
            if (telBar && state.mode === 'deep') telBar.classList.add('visible');
            if (badges) {
              badges.innerHTML =
                '<span class="pill pill-emerald">' + icon('check', 'ui-icon-sm') + ' 本文抽出完了 (' + escapeHtml(res.char_count || 0) + ' 文字)</span>' +
                '<span class="pill pill-accent">~' + escapeHtml(res.estimated_tokens || 0) + ' tokens</span>' +
                '<span class="pill">' + escapeHtml(res.elapsed_ms || 0) + ' ms</span>';
            }

            container.innerHTML = '';
            var card = document.createElement('article');
            card.className = 'result-card';
            var title = document.createElement('div');
            title.className = 'card-title';
            var a = document.createElement('a');
            var scrapeHref = safeHttpUrl(res.url);
            a.href = scrapeHref;
            if (scrapeHref !== '#') {
              a.target = '_blank';
              a.rel = 'noopener noreferrer';
            }
            a.textContent = res.url;
            title.appendChild(a);
            card.appendChild(title);

            if (res.highlights && res.highlights.length) {
              var hlHeader = document.createElement('div');
              hlHeader.className = 'hl-section-title';
              hlHeader.textContent = 'BM25 関連ハイライト (' + (res.query || '') + ')';
              card.appendChild(hlHeader);
              renderHighlights(card, res.highlights, '');
            }

            var pre = document.createElement('div');
            pre.className = 'scrape-result-content';
            pre.textContent = res.content || '';
            card.appendChild(pre);
            container.appendChild(card);
            announceStatus('URL 本文抽出完了: ' + (res.char_count || 0) + ' 文字');
            updateContextView();
            if (state.mode === 'deep') updateUrlState(urlSyncReplace);
          })
          .catch(function (err) {
            if (signal.aborted || reqId !== activeRequestId) {
              if (activeRequestContainer !== container) {
                container.setAttribute('aria-busy', 'false');
                if (initialResultsEmptyHtml) {
                  container.innerHTML = initialResultsEmptyHtml;
                  clearContextState();
                  var scrapeAbortTelBar = document.getElementById('telemetry-bar');
                  if (scrapeAbortTelBar) scrapeAbortTelBar.classList.remove('visible');
                  bindSampleQueryChips();
                }
              }
              return;
            }
            clearContextState();
            var telBar = document.getElementById('telemetry-bar');
            if (telBar) telBar.classList.remove('visible');
            container.setAttribute('aria-busy', 'false');
            var errInfo = formatFetchErrorInfo(err, '抽出エラー', '通信エラー');
            container.innerHTML = '<div class="empty-state"><h2 class="text-danger">' + icon('alert') + ' ' + errInfo.heading + '</h2><p>' + escapeHtml(errInfo.message) + '</p></div>';
            announceStatus(errInfo.heading + ': ' + errInfo.message);
            if (state.mode === 'deep') updateUrlState(urlSyncReplace);
          });
      }

      /* -------------------------------------------------------------
       * Settings Dashboard Implementation
       * ------------------------------------------------------------- */
      function setUnsavedChanges(modified) {
        state.togglesModified = Boolean(modified);
        var bar = document.getElementById('unsaved-bar');
        if (bar) {
          bar.classList.toggle('show', state.togglesModified);
        }
        document.body.classList.toggle('has-unsaved', state.togglesModified);
      }

      function syncEngineDirtyState() {
        var isDirty = state.settingsEngines.some(function (e) {
          if (!e || typeof e !== 'object') return false;
          var origEn = (e._origEnabled !== undefined) ? !!e._origEnabled : !!e.default_enabled;
          return !!e.enabled !== origEn;
        });
        setUnsavedChanges(isDirty);
      }

      function effectiveEngineStatus(e) {
        if (!e.enabled) return 'disabled';
        if (e._origStatus === 'suspended' && (e.suspend_remaining_sec || 0) > 0) return 'suspended';
        return 'online';
      }

      var engineSettingsGeneration = 0;
      var engineMutationInFlight = false;
      var engineSearchDebounceTimer = null;
      var generalPrefsGen = 0;

      function setEngineMutationControlsDisabled(disabled) {
        engineMutationInFlight = Boolean(disabled);
        document.querySelectorAll(
          '#settings-view input[type="checkbox"], #engine-search-input, #settings-engine-cat-chips button, ' +
          '#btn-enable-all-cat, #btn-disable-all-cat, #btn-reset-engines-def, ' +
          '#btn-save-settings-engines, #btn-save-unsaved, #btn-discard-unsaved, .engine-item-card button'
        ).forEach(function (el) {
          el.disabled = engineMutationInFlight || el.dataset.pinging === '1';
        });
      }

      function setGeneralPrefsControlsDisabled(disabled) {
        var savePrefsBtn = document.getElementById('btn-save-general-prefs');
        var resetPrefsBtn = document.getElementById('btn-reset-general-prefs');
        if (savePrefsBtn) savePrefsBtn.disabled = Boolean(disabled);
        if (resetPrefsBtn) resetPrefsBtn.disabled = Boolean(disabled);
      }

      window.addEventListener('beforeunload', function (e) {
        if (state.togglesModified) {
          e.preventDefault();
          e.returnValue = '未保存の設定変更があります。ページを離れますか？';
          return e.returnValue;
        }
      });

      addListener('btn-discard-unsaved', 'click', function () {
        if (engineMutationInFlight) return;
        engineSettingsGeneration += 1;
        var capturedGen = engineSettingsGeneration;
        setEngineMutationControlsDisabled(true);
        Promise.resolve(loadSettingsDashboard(true, capturedGen))
          .then(function (ok) {
            if (engineSettingsGeneration !== capturedGen || ok === 'aborted') return;
            if (ok !== false) {
              setUnsavedChanges(false);
              showToast('変更を破棄しました');
            } else {
              showToast('設定の再読み込みに失敗したため破棄を中止しました', true);
            }
          })
          .finally(function () {
            setEngineMutationControlsDisabled(false);
          });
      });

      addListener('btn-save-unsaved', 'click', function () {
        var saveEngBtn = document.getElementById('btn-save-settings-engines');
        if (saveEngBtn) saveEngBtn.click();
      });

      function renderSettingsEngineCards() {
        var grid = document.getElementById('settings-engines-grid');
        grid.innerHTML = '';

        var filter = (state.settingsSearch || '').toLowerCase().trim();
        var cat = state.settingsCurrentCat || '';

        var list = state.settingsEngines.filter(function (e) {
          if (!e || typeof e !== 'object') return false;
          var engName = (e.name != null ? String(e.name) : '').toLowerCase();
          var engCats = Array.isArray(e.categories)
            ? e.categories.filter(function (c) { return typeof c === 'string'; })
            : [];
          var engBang = (e.shortcut != null ? String(e.shortcut) : '').toLowerCase();
          if (cat && engCats.indexOf(cat) === -1) return false;
          if (filter) {
            var matchName = engName.indexOf(filter) !== -1;
            var matchCat = engCats.some(function (c) { return c.toLowerCase().indexOf(filter) !== -1; });
            var matchBang = engBang.indexOf(filter) !== -1;
            if (!matchName && !matchCat && !matchBang) return false;
          }
          return true;
        });

        if (!list.length) {
          grid.innerHTML = '<div class="grid-msg text-muted">該当する検索エンジンがありません</div>';
          return;
        }

        var frag = document.createDocumentFragment();
        list.forEach(function (e) {
          var engName = e.name != null ? String(e.name) : '';
          var engCats = Array.isArray(e.categories)
            ? e.categories.filter(function (x) { return typeof x === 'string' && x; })
            : [];
          var engShortcut = e.shortcut != null ? String(e.shortcut) : '';

          var c = document.createElement('div');
          c.className = 'engine-item-card';

          var top = document.createElement('div');
          top.className = 'engine-item-header';

          var title = document.createElement('div');
          title.className = 'engine-item-title';

          var dot = document.createElement('span');
          function applyDotVisual() {
            dot.className = 'engine-status-dot ' + (
              e.status === 'suspended' ? 'dot-suspended' : (e.enabled ? 'dot-online' : 'dot-disabled')
            );
            if (e.status === 'suspended') {
              dot.title = '一時停止 / レート制限中 (' + (e.suspend_remaining_sec || 0) + 's 残り)' + (e.suspend_reason ? ' — ' + e.suspend_reason : '');
            } else if (e.enabled) {
              dot.title = '稼働中';
            } else {
              dot.title = '無効';
            }
          }
          applyDotVisual();

          var nameSpan = document.createElement('span');
          nameSpan.textContent = engName;

          title.appendChild(dot);
          title.appendChild(nameSpan);

          if (engShortcut) {
            var bang = document.createElement('span');
            bang.className = 'pill pill-bang';
            bang.textContent = '!' + engShortcut;
            title.appendChild(bang);
          }

          // Toggle switch
          var swLabel = document.createElement('label');
          swLabel.className = 'switch-label';
          var chk = document.createElement('input');
          chk.type = 'checkbox';
          chk.checked = !!e.enabled;
          chk.disabled = engineMutationInFlight;
          chk.setAttribute('aria-label', (engName || '検索エンジン') + ' の有効化/無効化');
          chk.addEventListener('change', function () {
            if (engineMutationInFlight) {
              chk.checked = !!e.enabled;
              return;
            }
            engineSettingsGeneration += 1;
            e.enabled = chk.checked;
            e.status = effectiveEngineStatus(e);
            applyDotVisual();
            syncEngineDirtyState();
            updateOverviewStats();
          });
          var sld = document.createElement('span');
          sld.className = 'switch-slider';
          swLabel.appendChild(chk);
          swLabel.appendChild(sld);

          top.appendChild(title);
          top.appendChild(swLabel);
          c.appendChild(top);

          // Meta info row with Ping test
          var meta = document.createElement('div');
          meta.className = 'engine-item-meta';

          engCats.forEach(function (catName) {
            var cp = document.createElement('span');
            cp.className = 'pill';
            cp.textContent = catName;
            meta.appendChild(cp);
          });

          var latPill = document.createElement('span');
          latPill.className = 'pill';
          latPill.textContent = (typeof e.latency_ms === 'number' && isFinite(e.latency_ms) && e.latency_ms > 0) ? (e.latency_ms + ' ms') : '-- ms';
          meta.appendChild(latPill);

          if (typeof e.reliability === 'number' && isFinite(e.reliability)) {
            var relPill = document.createElement('span');
            relPill.className = 'pill ' + (e.reliability >= 90 ? 'pill-emerald' : 'pill-amber');
            relPill.textContent = '信頼性 ' + e.reliability + '%';
            meta.appendChild(relPill);
          }

          // Individual Engine Test (Ping) button
          var testBtn = document.createElement('button');
          testBtn.type = 'button';
          testBtn.className = 'btn btn-sm btn-push-end';
          testBtn.disabled = engineMutationInFlight;
          testBtn.textContent = 'テスト';
          testBtn.addEventListener('click', function () {
            if (engineMutationInFlight || testBtn.dataset.pinging === '1') return;
            testBtn.dataset.pinging = '1';
            testBtn.disabled = true;
            testBtn.innerHTML = '<span class="ui-spinner"></span>';
            var t0 = performance.now();
            var pingCtrl = new AbortController();
            activePingControllers.add(pingCtrl);
            fetchJson('/deep_search?q=test&count=1&engines=' + encodeURIComponent(engName) + '&mode=classic&no_fallback=1', { signal: pingCtrl.signal })
              .then(function (res) {
                if (pingCtrl.signal.aborted || !testBtn.isConnected) return;
                var elapsed = Math.round(performance.now() - t0);
                if (res.results && res.results.length) {
                  e.latency_ms = elapsed;
                  latPill.textContent = elapsed + ' ms';
                  latPill.className = 'pill pill-emerald';
                  showToast(engName + ': 疎通成功 (' + elapsed + 'ms)');
                } else {
                  showToast(engName + ': 応答なし / 0件', true);
                }
              })
              .catch(function (err) {
                if (pingCtrl.signal.aborted || !testBtn.isConnected) return;
                showToast(engName + ': ' + (err && err.message ? err.message : '通信エラー'), true);
              })
              .finally(function () {
                delete testBtn.dataset.pinging;
                testBtn.disabled = engineMutationInFlight;
                testBtn.textContent = 'テスト';
                activePingControllers.delete(pingCtrl);
              });
          });
          meta.appendChild(testBtn);

          c.appendChild(meta);
          frag.appendChild(c);
        });
        grid.appendChild(frag);
      }

      function updateOverviewStats() {
        var active = state.settingsEngines.filter(function (e) { return e && e.enabled; }).length;
        var suspended = state.settingsEngines.filter(function (e) { return e && e.status === 'suspended'; }).length;
        document.getElementById('stat-active-engines').textContent = active + ' / ' + state.settingsEngines.length;
        document.getElementById('stat-suspended-engines').textContent = String(suspended);
      }

      function loadSettingsDashboard(forceReload, expectedGen) {
        var grid = document.getElementById('settings-engines-grid');
        if (state.settingsEngines.length && !forceReload) {
          renderSettingsEngineCards();
          return Promise.resolve(true);
        }

        cancelPingRequests();
        if (settingsLoadController) {
          try { settingsLoadController.abort(); } catch (e) {}
        }
        settingsLoadController = new AbortController();
        var loadSignal = settingsLoadController.signal;

        grid.innerHTML = '<div class="grid-msg"><span class="ui-spinner"></span> エンジン稼働状況を取得中...</div>';

        return fetchJson('/api/settings/engines', { signal: loadSignal })
          .then(function (res) {
            if (loadSignal.aborted) return 'aborted';
            if (expectedGen !== undefined && engineSettingsGeneration !== expectedGen) return false;
            if (!res || res.success === false) throw new Error((res && res.error) || 'Failed to load engines');
            state.settingsEngines = (Array.isArray(res.engines) ? res.engines : [])
              .filter(function (eng) { return eng && typeof eng === 'object'; })
              .map(function (eng) {
                eng._origEnabled = !!eng.enabled;
                eng._origStatus = eng.status || (eng.enabled ? 'online' : 'disabled');
                return eng;
              });
            if (!safeGetStorage('sxng_pref_safesearch', null) && res.safesearch !== undefined && res.safesearch !== null && document.getElementById('pref-safesearch')) {
              setSelectValue('pref-safesearch', String(res.safesearch), '1');
            }
            if (!safeGetStorage('sxng_pref_autocomplete', null) && res.autocomplete !== undefined && res.autocomplete !== null && document.getElementById('pref-autocomplete')) {
              var rawAc = String(res.autocomplete).trim().toLowerCase();
              var normAc = rawAc === '' ? 'off' : rawAc;
              var acSel = document.getElementById('pref-autocomplete');
              ensureAutocompleteOption(acSel, normAc);
              setSelectValue('pref-autocomplete', normAc, 'duckduckgo');
            }

            var totalStr = (typeof res.total_engines === 'number' && isFinite(res.total_engines)) ? String(res.total_engines) : '--';
            var activeStr = (typeof res.active_engines === 'number' && isFinite(res.active_engines)) ? String(res.active_engines) : '--';
            var suspStr = (typeof res.suspended_engines === 'number' && isFinite(res.suspended_engines)) ? String(res.suspended_engines) : '0';
            var latStr = (typeof res.avg_latency_ms === 'number' && isFinite(res.avg_latency_ms)) ? (res.avg_latency_ms + ' ms') : '-- ms';
            var relStr = (typeof res.avg_reliability === 'number' && isFinite(res.avg_reliability)) ? (res.avg_reliability + '%') : '--%';
            document.getElementById('stat-active-engines').textContent = activeStr + ' / ' + totalStr;
            document.getElementById('stat-suspended-engines').textContent = suspStr;
            document.getElementById('stat-avg-latency').textContent = latStr;
            document.getElementById('stat-avg-reliability').textContent = relStr;

            // Render category chips (preserving state.settingsCurrentCat if still present)
            var catsList = Array.isArray(res.categories)
              ? res.categories.filter(function (c) { return typeof c === 'string' && c; })
              : [];
            if (state.settingsCurrentCat && catsList.indexOf(state.settingsCurrentCat) === -1) {
              state.settingsCurrentCat = '';
            }
            var chipsContainer = document.getElementById('settings-engine-cat-chips');
            chipsContainer.innerHTML = '';
            var allBtn = document.createElement('button');
            allBtn.type = 'button';
            allBtn.disabled = engineMutationInFlight;
            var allActive = !state.settingsCurrentCat;
            allBtn.className = 'cat-btn' + (allActive ? ' active' : '');
            allBtn.setAttribute('aria-pressed', allActive ? 'true' : 'false');
            allBtn.textContent = 'すべて (' + (res.total_engines != null ? res.total_engines : state.settingsEngines.length) + ')';
            allBtn.addEventListener('click', function () {
              if (engineMutationInFlight) return;
              chipsContainer.querySelectorAll('.cat-btn').forEach(function (b) {
                b.classList.remove('active');
                b.setAttribute('aria-pressed', 'false');
              });
              allBtn.classList.add('active');
              allBtn.setAttribute('aria-pressed', 'true');
              state.settingsCurrentCat = '';
              renderSettingsEngineCards();
            });
            chipsContainer.appendChild(allBtn);

            catsList.forEach(function (cat) {
              var count = state.settingsEngines.filter(function (e) {
                return Array.isArray(e.categories) && e.categories.indexOf(cat) !== -1;
              }).length;
              var b = document.createElement('button');
              b.type = 'button';
              b.disabled = engineMutationInFlight;
              var isCatActive = state.settingsCurrentCat === cat;
              b.className = 'cat-btn' + (isCatActive ? ' active' : '');
              b.setAttribute('aria-pressed', isCatActive ? 'true' : 'false');
              b.textContent = cat + ' (' + count + ')';
              b.addEventListener('click', function () {
                if (engineMutationInFlight) return;
                chipsContainer.querySelectorAll('.cat-btn').forEach(function (btn) {
                  btn.classList.remove('active');
                  btn.setAttribute('aria-pressed', 'false');
                });
                b.classList.add('active');
                b.setAttribute('aria-pressed', 'true');
                state.settingsCurrentCat = cat;
                renderSettingsEngineCards();
              });
              chipsContainer.appendChild(b);
            });

            renderSettingsEngineCards();
            return true;
          })
          .catch(function (err) {
            if (loadSignal.aborted) return 'aborted';
            if (expectedGen !== undefined && engineSettingsGeneration !== expectedGen) return false;
            var msg = (err && err.message) ? err.message : String(err || 'Unknown error');
            grid.innerHTML = '<div class="grid-msg text-danger">' + icon('alert') + ' エンジン設定の取得に失敗しました: ' + escapeHtml(msg) + '</div>';
            return false;
          });
      }

      function selectSettingsSubtab(name) {
        var engBtn = document.getElementById('subtab-engines-btn');
        var genBtn = document.getElementById('subtab-general-btn');
        var engSec = document.getElementById('section-settings-engines');
        var genSec = document.getElementById('section-settings-general');
        if (name === 'engines') {
          engBtn.classList.add('active');
          engBtn.setAttribute('aria-selected', 'true');
          engBtn.setAttribute('tabindex', '0');
          genBtn.classList.remove('active');
          genBtn.setAttribute('aria-selected', 'false');
          genBtn.setAttribute('tabindex', '-1');
          engSec.hidden = false;
          genSec.hidden = true;
        } else if (name === 'general') {
          genBtn.classList.add('active');
          genBtn.setAttribute('aria-selected', 'true');
          genBtn.setAttribute('tabindex', '0');
          engBtn.classList.remove('active');
          engBtn.setAttribute('aria-selected', 'false');
          engBtn.setAttribute('tabindex', '-1');
          engSec.hidden = true;
          genSec.hidden = false;
        }
      }

      addListener('subtab-engines-btn', 'click', function () {
        selectSettingsSubtab('engines');
      });
      addListener('subtab-general-btn', 'click', function () {
        selectSettingsSubtab('general');
      });

      var subtabBtns = [document.getElementById('subtab-engines-btn'), document.getElementById('subtab-general-btn')].filter(Boolean);
      subtabBtns.forEach(function (btn, idx) {
        btn.addEventListener('keydown', function (e) {
          var next = null;
          if (e.key === 'ArrowRight' || e.key === 'ArrowDown') next = subtabBtns[(idx + 1) % subtabBtns.length];
          else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') next = subtabBtns[(idx - 1 + subtabBtns.length) % subtabBtns.length];
          else if (e.key === 'Home') next = subtabBtns[0];
          else if (e.key === 'End') next = subtabBtns[subtabBtns.length - 1];
          if (next) {
            e.preventDefault();
            next.focus();
            selectSettingsSubtab(next.getAttribute('data-subtab'));
          }
        });
      });

      addListener('engine-search-input', 'input', function () {
        if (engineMutationInFlight) return;
        state.settingsSearch = this.value;
        if (engineSearchDebounceTimer) clearTimeout(engineSearchDebounceTimer);
        engineSearchDebounceTimer = setTimeout(function () {
          engineSearchDebounceTimer = null;
          renderSettingsEngineCards();
        }, 120);
      });

      addListener('btn-enable-all-cat', 'click', function () {
        if (engineMutationInFlight) return;
        engineSettingsGeneration += 1;
        var cat = state.settingsCurrentCat;
        state.settingsEngines.forEach(function (e) {
          if (!e || typeof e !== 'object') return;
          if (!cat || (Array.isArray(e.categories) && e.categories.indexOf(cat) !== -1)) {
            e.enabled = true;
            e.status = effectiveEngineStatus(e);
          }
        });
        updateOverviewStats();
        renderSettingsEngineCards();
        syncEngineDirtyState();
        showToast('カテゴリー内をすべて有効化しました');
      });

      addListener('btn-disable-all-cat', 'click', function () {
        if (engineMutationInFlight) return;
        engineSettingsGeneration += 1;
        var cat = state.settingsCurrentCat;
        state.settingsEngines.forEach(function (e) {
          if (!e || typeof e !== 'object') return;
          if (!cat || (Array.isArray(e.categories) && e.categories.indexOf(cat) !== -1)) {
            e.enabled = false;
            e.status = 'disabled';
          }
        });
        updateOverviewStats();
        renderSettingsEngineCards();
        syncEngineDirtyState();
        showToast('カテゴリー内をすべて無効化しました');
      });

      addListener('btn-reset-engines-def', 'click', function () {
        if (engineMutationInFlight) return;
        engineSettingsGeneration += 1;
        state.settingsEngines.forEach(function (e) {
          if (!e || typeof e !== 'object') return;
          e.enabled = !!e.default_enabled;
          e.status = effectiveEngineStatus(e);
        });
        updateOverviewStats();
        renderSettingsEngineCards();
        syncEngineDirtyState();
        showToast('デフォルト構成を復元しました');
      });

      addListener('btn-save-settings-engines', 'click', function () {
        var saveBtn = document.getElementById('btn-save-settings-engines');
        if (engineMutationInFlight || (saveBtn && saveBtn.disabled)) return;
        var disabled = [];
        var enabled = [];
        var submittedEnabled = {};
        state.settingsEngines.forEach(function (e) {
          if (!e || typeof e !== 'object') return;
          var isEn = !!e.enabled;
          var defEn = !!e.default_enabled;
          var origEn = (e._origEnabled !== undefined) ? !!e._origEnabled : defEn;
          if (isEn !== defEn || isEn !== origEn) {
            submittedEnabled[e.name] = isEn;
            if (isEn) enabled.push(e.name);
            else disabled.push(e.name);
          }
        });

        if (!enabled.length && !disabled.length) {
          setUnsavedChanges(false);
          showToast('変更はありません');
          return;
        }

        var unsavedSaveBtn = document.getElementById('btn-save-unsaved');
        var unsavedDiscardBtn = document.getElementById('btn-discard-unsaved');
        var capturedGen = ++engineSettingsGeneration;
        setEngineMutationControlsDisabled(true);
        if (saveBtn) saveBtn.disabled = true;
        if (unsavedSaveBtn) unsavedSaveBtn.disabled = true;
        if (unsavedDiscardBtn) unsavedDiscardBtn.disabled = true;
        postSettingsJsonWithTimeout({ disabled_engines: disabled, enabled_engines: enabled })
          .then(function (res) {
            if (!res || res.success === false || res.synced_settings_yml === false) {
              throw new Error((res && res.error) || 'Failed to persist settings.yml');
            }
            if (engineSettingsGeneration !== capturedGen) return;
            state.settingsEngines.forEach(function (e) {
              if (e && Object.prototype.hasOwnProperty.call(submittedEnabled, e.name)) {
                e._origEnabled = submittedEnabled[e.name];
              }
            });
            showToast('検索エンジン構成を保存しました');
            // Clear the dirty flag only after a confirmed save and only if no
            // newer local edit occurred while the POST was in flight.
            setUnsavedChanges(false);
          })
          .catch(function (err) {
            showToast('保存に失敗しました' + (err && err.message ? ': ' + err.message : ''), true);
          })
          .finally(function () {
            setEngineMutationControlsDisabled(false);
            if (saveBtn) saveBtn.disabled = false;
            if (unsavedSaveBtn) unsavedSaveBtn.disabled = false;
            if (unsavedDiscardBtn) unsavedDiscardBtn.disabled = false;
          });
      });

      function applySearchPreferenceControls(countVal, tokVal) {
        if (countVal) {
          setSelectValue('pref-default-count', countVal);
          setSelectValue('opt-count', countVal);
          setSelectValue('classic-count', countVal);
        }
        if (tokVal) {
          setSelectValue('pref-default-tokens', tokVal);
          setSelectValue('opt-tokens', tokVal);
          state.maxTokens = parseInt(tokVal, 10) || 3000;
          if (state.markdown || state.prompt || state.jsonStr || state.curlStr) {
            updateContextView();
          }
        }
      }

      function ensureAutocompleteOption(selectEl, value) {
        if (!selectEl || !value) return;
        var normVal = String(value).trim().toLowerCase();
        if (normVal === 'off' || !/^[a-z0-9_-]{1,32}$/.test(normVal)) return;
        var hasOpt = Array.prototype.some.call(selectEl.options, function (opt) { return opt.value === normVal; });
        if (!hasOpt) {
          var dynOpt = document.createElement('option');
          dynOpt.value = normVal;
          dynOpt.textContent = normVal;
          selectEl.appendChild(dynOpt);
        }
      }

      function postSettingsJsonWithTimeout(payload, timeoutMs) {
        var ms = (typeof timeoutMs === 'number' && timeoutMs > 0) ? timeoutMs : 20000;
        var ctrl = new AbortController();
        var timedOut = false;
        var timer = setTimeout(function () {
          timedOut = true;
          try { ctrl.abort(); } catch (e) {}
        }, ms);
        return fetch('/api/settings/engines', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: ctrl.signal
        })
          .then(parseJsonResponse)
          .catch(function (err) {
            if (timedOut) {
              throw new Error('リクエストがタイムアウトしました');
            }
            throw err;
          })
          .finally(function () {
            clearTimeout(timer);
          });
      }

      function loadGeneralPreferences() {
        var mode = safeGetStorage('sxng_pref_mode', null);
        var ss = safeGetStorage('sxng_pref_safesearch', null);
        var count = safeGetStorage('sxng_pref_count', null);
        var tok = safeGetStorage('sxng_pref_tokens', null);
        var ac = safeGetStorage('sxng_pref_autocomplete', null);

        if (mode) setSelectValue('pref-default-mode', mode);
        if (ss) setSelectValue('pref-safesearch', ss);
        applySearchPreferenceControls(count, tok);
        if (ac) {
          var normSavedAc = String(ac).trim().toLowerCase() || 'off';
          ensureAutocompleteOption(document.getElementById('pref-autocomplete'), normSavedAc);
          setSelectValue('pref-autocomplete', normSavedAc);
        }
      }
      loadGeneralPreferences();

      addListener('btn-save-general-prefs', 'click', function () {
        var savePrefsBtn = document.getElementById('btn-save-general-prefs');
        if (savePrefsBtn && savePrefsBtn.disabled) return;
        var mode = document.getElementById('pref-default-mode') ? document.getElementById('pref-default-mode').value : 'deep';
        var ss = document.getElementById('pref-safesearch') ? document.getElementById('pref-safesearch').value : '1';
        var count = document.getElementById('pref-default-count') ? document.getElementById('pref-default-count').value : '10';
        var tok = document.getElementById('pref-default-tokens') ? document.getElementById('pref-default-tokens').value : '3000';
        var ac = document.getElementById('pref-autocomplete') ? document.getElementById('pref-autocomplete').value : 'duckduckgo';

        var capturedPrefsGen = ++generalPrefsGen;
        setGeneralPrefsControlsDisabled(true);
        postSettingsJsonWithTimeout({ safesearch: ss, default_mode: mode, autocomplete: ac })
          .then(function (res) {
            if (!res || res.success === false || res.synced_settings_yml === false) {
              throw new Error((res && res.error) || 'Failed to persist preferences');
            }
            if (generalPrefsGen !== capturedPrefsGen) return;
          })
          .then(function () {
            if (generalPrefsGen !== capturedPrefsGen) return;
            var ok = safeSetStorage('sxng_pref_mode', mode)
              & safeSetStorage('sxng_pref_safesearch', ss)
              & safeSetStorage('sxng_pref_count', count)
              & safeSetStorage('sxng_pref_tokens', tok)
              & safeSetStorage('sxng_pref_autocomplete', ac);
            state.maxTokens = parseInt(tok, 10) || 3000;
            applySearchPreferenceControls(count, tok);
            if (!ok) {
              showToast('サーバーに保存しましたがブラウザ記憶域の保存に失敗しました', true);
            } else {
              showToast('一般設定を保存しました');
            }
          })
          .catch(function (err) {
            if (generalPrefsGen !== capturedPrefsGen) return;
            showToast('一般設定の保存に失敗しました' + (err && err.message ? ': ' + err.message : ''), true);
          })
          .finally(function () {
            if (generalPrefsGen === capturedPrefsGen) {
              setGeneralPrefsControlsDisabled(false);
            }
          });
      });

      addListener('btn-reset-general-prefs', 'click', function () {
        var resetPrefsBtn = document.getElementById('btn-reset-general-prefs');
        if (resetPrefsBtn && resetPrefsBtn.disabled) return;
        var capturedPrefsGen = ++generalPrefsGen;
        setGeneralPrefsControlsDisabled(true);
        postSettingsJsonWithTimeout({ reset_preferences: true })
          .then(function (res) {
            if (!res || res.success === false || res.synced_settings_yml === false) {
              throw new Error((res && res.error) || 'Failed to reset preferences');
            }
            if (generalPrefsGen !== capturedPrefsGen) return;
            var defSs = (res && res.safesearch != null) ? String(res.safesearch) : '1';
            var defAc = (res && res.autocomplete !== undefined && res.autocomplete !== null) ? String(res.autocomplete).trim().toLowerCase() : 'duckduckgo';
            if (defAc === '') defAc = 'off';
            if (document.getElementById('pref-default-mode')) document.getElementById('pref-default-mode').value = 'deep';
            if (document.getElementById('pref-safesearch')) setSelectValue('pref-safesearch', defSs, '1');
            applySearchPreferenceControls('10', '3000');
            if (document.getElementById('pref-autocomplete')) {
              ensureAutocompleteOption(document.getElementById('pref-autocomplete'), defAc);
              setSelectValue('pref-autocomplete', defAc, 'duckduckgo');
            }
            safeRemoveStorage('sxng_pref_mode');
            safeRemoveStorage('sxng_pref_safesearch');
            safeRemoveStorage('sxng_pref_count');
            safeRemoveStorage('sxng_pref_tokens');
            safeRemoveStorage('sxng_pref_autocomplete');
            showToast('初期設定を復元しました');
          })
          .catch(function () {
            if (generalPrefsGen !== capturedPrefsGen) return;
            showToast('初期設定の復元に失敗しました', true);
          })
          .finally(function () {
            if (generalPrefsGen === capturedPrefsGen) {
              setGeneralPrefsControlsDisabled(false);
            }
          });
      });

      /* -------------------------------------------------------------
       * Agent & MCP Hub Implementation
       * ------------------------------------------------------------- */
      function loadAgentHub() {
        var container = document.getElementById('hub-cards-container');
        if (container.dataset.loaded === '1') return;
        if (agentHubLoadController) {
          try { agentHubLoadController.abort(); } catch (e) {}
        }
        agentHubLoadController = new AbortController();
        var hubSignal = agentHubLoadController.signal;
        container.innerHTML = '<div class="empty-state"><h2><span class="ui-spinner"></span> 連携情報を取得中...</h2></div>';

        fetchJson('/api/ai_info', { signal: hubSignal })
          .then(function (info) {
            if (hubSignal.aborted) return;
            if (!info || typeof info !== 'object' || !info.snippets || typeof info.snippets !== 'object' || !Object.keys(info.snippets).length) {
              throw new Error('Invalid AI info response');
            }
            var snippets = info.snippets;
            container.dataset.loaded = '1';
            container.innerHTML = '';
            var items = [
              {
                title: 'GenAI Retrieval API (/api/retrieval)',
                desc: 'GenAIモデル・自律エージェント向けの構造化グラウンディングAPI (schema_version: 1.0)。根拠パッセージ・検証メタデータ・BM25スコアを返します。',
                code: (snippets.curl_retrieval || '') + '\n\n# PowerShell:\n' + (snippets.pwsh_retrieval || '')
              },
              {
                title: 'HTTP Deep Search API (/deep_search)',
                desc: '1回のHTTPリクエストで検索・並列スクレイピング・BM25ハイライト抽出を実行し、MarkdownまたはJSONを返します。',
                code: (snippets.curl_deep_md || '') + '\n\n# PowerShell:\n' + (snippets.pwsh_deep || '')
              },
              {
                title: 'Tavily 互換 API (/tavily/search, /extract, /crawl, /map)',
                desc: 'LangChain, LlamaIndex, Dify, CrewAI 等から接続先URLを差し替えるだけでそのまま利用できます。',
                code: snippets.tavily_curl || ''
              },
              {
                title: 'Exa 互換 API (/exa/search, /contents, /findSimilar, /answer)',
                desc: 'Exaクライアント互換の検索・類似ページ探索・引用付き回答APIを提供します。',
                code: snippets.exa_curl || ''
              },
              {
                title: 'Claude Code (統合 MCP 登録コマンド)',
                desc: 'ターミナルで1行実行するだけで、web_search / web_extract / web_crawl / find_similar を追加します。Streamable HTTP: ' + (snippets.mcp_http || '/mcp'),
                code: snippets.claude_code || ''
              },
              {
                title: 'Cursor / Windsurf / Claude Desktop (mcp.json)',
                desc: '.cursor/mcp.json 等に貼り付けるだけでローカルMCPサーバーとして連携できます。',
                code: snippets.cursor_mcp || ''
              },
              {
                title: 'OpenCode (opencode.json)',
                desc: 'プロジェクトルートの opencode.json に設定してネイティブ検索ツールとして利用できます。',
                code: snippets.opencode_json || ''
              },
              {
                title: 'ターミナル CLI (searxng_cli.py)',
                desc: 'MCP非対応のエージェント（Codex CLI, Aider等）やスクリプトから直接ワンパス深層検索を実行できます。',
                code: snippets.cli_deep || ''
              }
            ];
            items.forEach(function (it) {
              var card = document.createElement('div');
              card.className = 'hub-card';
              var h3 = document.createElement('h3');
              var span = document.createElement('span');
              span.textContent = it.title;
              var copyBtn = document.createElement('button');
              copyBtn.type = 'button';
              copyBtn.className = 'btn btn-sm';
              copyBtn.setAttribute('aria-label', it.title + ' の設定コードをコピー');
              copyBtn.innerHTML = icon('copy') + '<span>コピー</span>';
              copyBtn.addEventListener('click', function () {
                copyWithFeedback(it.code, copyBtn, 'コピー済');
              });
              h3.appendChild(span);
              h3.appendChild(copyBtn);

              var p = document.createElement('p');
              p.textContent = it.desc;

              var pre = document.createElement('pre');
              pre.className = 'hub-pre';
              pre.textContent = it.code;

              card.appendChild(h3);
              card.appendChild(p);
              card.appendChild(pre);
              container.appendChild(card);
            });
          })
          .catch(function (err) {
            if (hubSignal.aborted) return;
            var msg = (err && err.message) ? err.message : String(err || 'Unknown error');
            container.innerHTML = '<div class="empty-state"><p class="text-danger">' + icon('alert') + ' エラー: ' + escapeHtml(msg) + '</p></div>';
          });
      }

      function executeCurrentAction() {
        var qVal = document.getElementById('q').value.trim();
        if (!qVal) {
          showToast('検索キーワードまたはURLを入力してください');
          document.getElementById('q').focus();
          return;
        }

        closeSuggest();

        if (isUrlText(qVal)) {
          if (state.mode !== 'deep') {
            setMode('deep', true);
          }
          syncInputOptionsVisibility();
          runScrapeMode(qVal);
        } else if (state.mode === 'classic') {
          syncInputOptionsVisibility();
          runClassicSearch(qVal, 1);
        } else {
          syncInputOptionsVisibility();
          runUnifiedSearch(qVal);
        }
      }

      addListener('ws-form', 'submit', function (e) {
        e.preventDefault();
        executeCurrentAction();
      });

      /* -------------------------------------------------------------
       * Keyboard Navigation & Global Shortcuts (j/k, c, s, Alt+1..4)
       * ------------------------------------------------------------- */
      function updateShortcutsToggleUi() {
        var btn = document.getElementById('shortcuts-toggle-btn');
        if (!btn) return;
        btn.setAttribute('aria-pressed', shortcutsEnabled ? 'true' : 'false');
        btn.textContent = shortcutsEnabled ? 'ショートカット: ON' : 'ショートカット: OFF';
      }
      shortcutsEnabled = safeGetStorage('sxng_pref_shortcuts', 'on') !== 'off';
      updateShortcutsToggleUi();
      addListener('shortcuts-toggle-btn', 'click', function () {
        shortcutsEnabled = !shortcutsEnabled;
        safeSetStorage('sxng_pref_shortcuts', shortcutsEnabled ? 'on' : 'off');
        updateShortcutsToggleUi();
        showToast(shortcutsEnabled ? 'ショートカット (j/k/c/s) を有効にしました' : 'ショートカット (j/k/c/s) を無効にしました');
      });

      document.addEventListener('keydown', function (e) {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === 'Escape') {
          closeSuggest();
          cancelInlineRequests();
          var toast = document.getElementById('toast-notice');
          if (toast && toast.classList.contains('show')) {
            toast.classList.remove('show');
          }
          document.querySelectorAll('.inline-scrape-drawer').forEach(function (d) {
            d.hidden = true;
          });
          document.querySelectorAll('button[aria-expanded="true"]').forEach(function (b) {
            b.setAttribute('aria-expanded', 'false');
          });
          return;
        }

        var active = document.activeElement;
        var qInput = document.getElementById('q');
        var isEditing = active && (['INPUT', 'TEXTAREA', 'SELECT'].indexOf(active.tagName) !== -1 || active.isContentEditable);

        // Alt + 1..4 Mode Switching
        if (e.altKey && !e.ctrlKey && !e.metaKey) {
          if (e.key === '1') { e.preventDefault(); setMode('deep'); return; }
          if (e.key === '2') { e.preventDefault(); setMode('classic'); return; }
          if (e.key === '3') { e.preventDefault(); setMode('agent'); return; }
          if (e.key === '4') { e.preventDefault(); setMode('settings'); return; }
        }

        if ((e.key === '/' && active !== qInput && !isEditing) ||
            ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k')) {
          e.preventDefault();
          if (state.mode === 'agent' || state.mode === 'settings') {
            setMode('deep');
          }
          qInput.focus();
          qInput.select();
          return;
        }

        if (e.ctrlKey || e.metaKey || e.altKey) return;

        // Power user j/k card navigation when not editing and single-key shortcuts are enabled
        if (shortcutsEnabled && !isEditing && (state.mode === 'deep' || state.mode === 'classic')) {
          var containerId = (state.mode === 'deep') ? 'results-container' : 'classic-results-container';
          var cards = Array.prototype.slice.call(document.querySelectorAll('#' + containerId + ' article'));
          if (!cards.length) return;

          function activateCard(targetIdx) {
            state.selectedCardIndex = targetIdx;
            cards.forEach(function (c, idx) {
              var isSel = (idx === state.selectedCardIndex);
              c.classList.toggle('selected-card', isSel);
              if (isSel) c.setAttribute('aria-current', 'true');
              else c.removeAttribute('aria-current');
            });
            var targetCard = cards[state.selectedCardIndex];
            if (targetCard) {
              targetCard.setAttribute('tabindex', '-1');
              targetCard.focus({ preventScroll: true });
              targetCard.scrollIntoView({ behavior: prefersReducedMotion() ? 'auto' : 'smooth', block: 'nearest' });
            }
          }

          if (e.key === 'j') {
            e.preventDefault();
            activateCard(Math.min(cards.length - 1, state.selectedCardIndex + 1));
          } else if (e.key === 'k') {
            e.preventDefault();
            activateCard(Math.max(0, state.selectedCardIndex - 1));
          } else if (e.key === 'c' && state.selectedCardIndex >= 0 && state.selectedCardIndex < cards.length) {
            e.preventDefault();
            var copyBtn = cards[state.selectedCardIndex].querySelector('button[data-action="copy-citation"], button[aria-label*="コピー"]');
            if (copyBtn) copyBtn.click();
          } else if (e.key === 's' && state.selectedCardIndex >= 0 && state.selectedCardIndex < cards.length) {
            e.preventDefault();
            var scrapeBtn = cards[state.selectedCardIndex].querySelector('button[data-action="toggle-scrape"], button[aria-controls*="scrape-drawer"]');
            if (scrapeBtn) scrapeBtn.click();
          } else if (e.key === 'Enter' && state.selectedCardIndex >= 0 && state.selectedCardIndex < cards.length && active === cards[state.selectedCardIndex]) {
            var link = cards[state.selectedCardIndex].querySelector('a');
            var rawHref = link ? link.getAttribute('href') : '';
            if (link && rawHref && rawHref !== '#') window.open(link.href, '_blank', 'noopener,noreferrer');
          }
        }
      });

      // Parse initial URL parameters and reconcile with saved user preferences
      var urlParams = new URLSearchParams(window.location.search);
      var rawInitMode = (urlParams.get('mode') || '').trim().toLowerCase();
      var rawInitDepth = (urlParams.get('depth') || '').trim().toLowerCase();

      var savedMode = safeGetStorage('sxng_pref_mode', null);
      if (savedMode && ['deep', 'classic', 'balanced'].indexOf(savedMode) !== -1) {
        setSelectValue('pref-default-mode', savedMode, 'deep');
      }
      var savedCount = safeGetStorage('sxng_pref_count', null);
      var savedTok = safeGetStorage('sxng_pref_tokens', null);
      applySearchPreferenceControls(savedCount, savedTok);

      var initDepth = ['advanced', 'code', 'basic', 'fast', 'balanced'].indexOf(rawInitDepth) !== -1 ? rawInitDepth : '';
      var rawInitCat = (urlParams.get('category') || urlParams.get('categories') || '').trim();
      var initCat = rawInitCat.toLowerCase() === 'general' ? '' : rawInitCat;
      var initTimeRange = urlParams.get('time_range');
      var initPage = Math.min(100, Math.max(1, parseInt(urlParams.get('page') || urlParams.get('pageno'), 10) || 1));
      var initQ = urlParams.get('q') || urlParams.get('url');
      var initSite = urlParams.get('site');
      var initCount = urlParams.get('count') || urlParams.get('max_results');
      var initTokens = urlParams.get('tokens') || urlParams.get('max_tokens');

      if (initSite && document.getElementById('opt-site')) {
        document.getElementById('opt-site').value = initSite;
      }
      if (initCount) {
        setSelectValue('opt-count', initCount);
        setSelectValue('classic-count', initCount);
      }
      if (initTokens) {
        setSelectValue('opt-tokens', initTokens);
      }
      var initTokEl = document.getElementById('opt-tokens');
      state.maxTokens = initTokEl ? (parseInt(initTokEl.value, 10) || 3000) : 3000;
      if (initDepth) {
        setSelectValue('opt-depth', initDepth, 'advanced');
      }
      if (initTimeRange && ['day', 'week', 'month', 'year'].indexOf(initTimeRange) !== -1) {
        setSelectValue('classic-time-range', initTimeRange, '');
      }
      if (initCat) {
        state.classicCategory = initCat;
        document.querySelectorAll('#classic-cat-chips .cat-btn').forEach(function (b) {
          var isCurrent = (b.dataset.cat === initCat);
          b.classList.toggle('active', isCurrent);
          b.setAttribute('aria-pressed', isCurrent ? 'true' : 'false');
        });
      }
      if (initPage > 1) {
        state.classicPage = initPage;
      }
      var effectiveInitMode = rawInitMode;
      if (!effectiveInitMode && savedMode && ['deep', 'classic', 'balanced'].indexOf(savedMode) !== -1) {
        effectiveInitMode = savedMode;
      }
      if (effectiveInitMode === 'balanced') {
        if (!initDepth) {
          setSelectValue('opt-depth', 'balanced', 'advanced');
        }
        setMode('deep', true);
      } else if (effectiveInitMode && ['deep', 'classic', 'agent', 'settings'].indexOf(effectiveInitMode) !== -1) {
        setMode(effectiveInitMode, true);
      }
      updateContextView();
      if (initQ && initQ.trim()) {
        document.getElementById('q').value = initQ;
        syncInputOptionsVisibility();
        if (state.mode === 'deep' || state.mode === 'classic') {
          suppressUrlSync = true;
          try {
            if (!isUrlText(initQ.trim()) && state.mode === 'classic' && initPage > 1) {
              runClassicSearch(initQ.trim(), initPage);
            } else {
              executeCurrentAction();
            }
          } finally {
            suppressUrlSync = false;
          }
        }
      }
    })();

  </script>
</body>
</html>
"""

AI_WORKSPACE_HTML = _load_ai_workspace_html()

# --- Tier 0: Per-client rate limiting state (module level for testability) ---
_RATE_CAPACITY: float = 15.0  # burst size
_RATE_REFILL_PER_SEC: float = 0.5  # sustained: 30 requests / minute
_AUTOCOMPLETE_RATE_CAPACITY: float = 30.0
_AUTOCOMPLETE_RATE_REFILL_PER_SEC: float = 2.0
_RATE_MAX_BUCKETS: int = 1024  # bound memory against IP spoof floods
_RATELOCK = threading.Lock()
_RATE_BUCKETS: OrderedDict[str, _TokenBucket] = OrderedDict()
_RATE_LIMITED_PATHS = frozenset(
    {
        "/deep_search",
        "/scrape",
        "/autocompleter",
        "/api/search",
        "/api/retrieval",
        "/api/scrape_analyze",
        "/api/answer",
        "/api/research",
        "/api/crawl",
        "/api/map",
        "/tavily/search",
        "/tavily/extract",
        "/tavily/crawl",
        "/tavily/map",
        "/api/tavily/search",
        "/api/tavily/extract",
        "/api/tavily/crawl",
        "/api/tavily/map",
        "/exa/search",
        "/exa/contents",
        "/exa/findSimilar",
        "/exa/find-similar",
        "/exa/answer",
        "/exa/research",
        "/api/exa/search",
        "/api/exa/contents",
        "/api/exa/findSimilar",
        "/api/exa/answer",
        "/api/exa/research",
        "/mcp",
    }
)
_POST_RATE_LIMITED_PATHS = frozenset({"/api/settings/engines", "/api/cache"})


class _TokenBucket:
    """Thread-safe token-bucket rate limiter state keyed by client IP.

    Refills continuously at ``_RATE_REFILL_PER_SEC`` tokens per second up to
    ``_RATE_CAPACITY``; each request consumes one token. Prevents
    resource-exhaustion DoS via the expensive search/scrape endpoints
    (network fan-out, HTML scraping).
    """

    __slots__ = ("tokens", "updated")

    def __init__(self, tokens: float, updated: float) -> None:
        self.tokens = tokens
        self.updated = updated


def _get_rate_capacity() -> float:
    """Get active rate limit burst capacity (clamped >= 1.0 so one request is always allowed)."""
    try:
        val = float(os.environ.get("SEARXNG_RATE_CAPACITY", _RATE_CAPACITY))
        return max(1.0, val) if math.isfinite(val) and val > 0 else _RATE_CAPACITY
    except ValueError, TypeError:
        return _RATE_CAPACITY


_MIN_RATE_REFILL_PER_SEC: float = 1e-4


def _get_rate_refill() -> float:
    """Get active rate limit refill rate in tokens/sec (env SEARXNG_RATE_REFILL overrides default)."""
    try:
        val = float(os.environ.get("SEARXNG_RATE_REFILL", _RATE_REFILL_PER_SEC))
        if math.isfinite(val) and val > 0:
            return max(_MIN_RATE_REFILL_PER_SEC, val)
        return _RATE_REFILL_PER_SEC
    except ValueError, TypeError:
        return _RATE_REFILL_PER_SEC


def _inject_csp_nonce(html: str, nonce: str) -> str:
    """Inject a per-request CSP nonce onto the single <style> and <script> tags of workspace HTML."""
    head_end = html.find("</head>")
    style_idx = html.find("<style>")
    if head_end != -1 and 0 <= style_idx < head_end:
        html = html[:style_idx] + f'<style nonce="{nonce}">' + html[style_idx + len("<style>") :]
    script_marker = "<script>"
    script_idx = html.rfind(script_marker)
    if script_idx != -1:
        html = html[:script_idx] + f'<script nonce="{nonce}">' + html[script_idx + len(script_marker) :]
    return html


def _is_rate_limiting_enabled() -> bool:
    """Return False if SEARXNG_RATE_LIMIT or SEARXNG_LIMITER is set to off/false/0/disabled."""
    val = os.environ.get("SEARXNG_RATE_LIMIT", "").strip().lower()
    if val in ("0", "false", "off", "no", "disable", "disabled"):
        return False
    limiter_val = os.environ.get("SEARXNG_LIMITER", "").strip().lower()
    return limiter_val not in ("0", "false", "off", "no", "disable", "disabled")


def _rate_limit_check(
    client_id: str,
    *,
    capacity: float | None = None,
    refill: float | None = None,
) -> bool:
    """Take one token for ``client_id``; return True when allowed."""
    if not _is_rate_limiting_enabled():
        return True
    eff_cap = _get_rate_capacity() if capacity is None else max(1.0, capacity)
    eff_refill = _get_rate_refill() if refill is None else max(_MIN_RATE_REFILL_PER_SEC, refill)
    with _RATELOCK:
        now = time.monotonic()
        bucket = _RATE_BUCKETS.get(client_id)
        if bucket is None:
            if len(_RATE_BUCKETS) >= _RATE_MAX_BUCKETS:
                stale_cutoff = now - (eff_cap / eff_refill) if eff_refill > 0 else now - 60.0
                for stale_key in [k for k, v in _RATE_BUCKETS.items() if v.updated < stale_cutoff]:
                    del _RATE_BUCKETS[stale_key]
                # O(1) LRU eviction via OrderedDict instead of sorting under _RATELOCK.
                while len(_RATE_BUCKETS) >= _RATE_MAX_BUCKETS:
                    _RATE_BUCKETS.popitem(last=False)
            bucket = _TokenBucket(eff_cap, now)
            _RATE_BUCKETS[client_id] = bucket
        else:
            _RATE_BUCKETS.move_to_end(client_id)
        elapsed = max(0.0, now - bucket.updated)
        bucket.tokens = min(eff_cap, bucket.tokens + elapsed * eff_refill)
        bucket.updated = now
        if bucket.tokens >= 1.0:
            bucket.tokens -= 1.0
            return True
        return False


def register_next_webui(app: Any, webapp_mod: Any = None) -> None:
    """Register SearXNG Next AI-First WebUI and API routes onto the Flask app idempotently."""
    # Guard against duplicate registration
    if getattr(app, "_sxng_next_registered", False):
        return
    app._sxng_next_registered = True

    # Flask ships with ``MAX_CONTENT_LENGTH = None`` (no limit), so an oversized
    # POST would be buffered in memory before any field validation runs. Every
    # documented payload is a small query object, so 2 MiB is ample headroom.
    # An explicit deployment limit is preserved.
    if app.config.get("MAX_CONTENT_LENGTH") is None:
        app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

    from flask import Response, g, jsonify, redirect, request

    def _workspace_html_response() -> Response:
        nonce = secrets.token_urlsafe(16)
        g._sxng_csp_nonce = nonce
        return Response(_inject_csp_nonce(AI_WORKSPACE_HTML, nonce), mimetype="text/html")

    orig_search: Callable[..., Any] | None = app.view_functions.get("search")
    orig_preferences: Callable[..., Any] | None = app.view_functions.get("preferences")
    orig_about: Callable[..., Any] | None = app.view_functions.get("about")
    orig_autocompleter: Callable[..., Any] | None = app.view_functions.get("autocompleter")
    orig_open_metrics: Callable[..., Any] | None = app.view_functions.get("stats_open_metrics")

    def unified_autocompleter_view() -> Any:
        q = (request.args.get("q") or request.form.get("q") or "").strip()[:200]
        if not q or len(q) < 1:
            return Response("[]", mimetype="application/json")

        req_backend = (request.args.get("backend") or request.args.get("autocomplete") or "").strip().lower()
        if req_backend in ("off", "none", "0", "false"):
            return Response("[]", mimetype="application/json")

        if "autocomplete" in request.cookies:
            cookie_ac = request.cookies.get("autocomplete", "").strip().lower()
            if not req_backend and (not cookie_ac or cookie_ac in ("off", "none", "0", "false")):
                return Response("[]", mimetype="application/json")
        else:
            cookie_ac = ""

        # Read server-configured autocomplete setting before calling upstream/fallbacks.
        has_cfg_ac = False
        cfg_ac = ""
        if webapp_mod is not None:
            w_searx = getattr(webapp_mod, "searx", None)
            w_settings = getattr(w_searx, "settings", None) if w_searx else getattr(webapp_mod, "settings", None)
            if isinstance(w_settings, dict):
                search_cfg = w_settings.get("search") or {}
                if isinstance(search_cfg, dict) and "autocomplete" in search_cfg:
                    has_cfg_ac = True
                    cfg_ac = str(search_cfg.get("autocomplete") or "").strip().lower()

        if has_cfg_ac and cfg_ac in ("", "off", "none", "0", "false") and not req_backend and not cookie_ac:
            return Response("[]", mimetype="application/json")

        explicit_backend = req_backend or (cookie_ac if cookie_ac not in ("off", "none", "0", "false") else "")
        results: list[str] = []
        upstream_ok = False
        # Skip orig_autocompleter when caller explicitly requested a backend override.
        if orig_autocompleter is not None and not req_backend:
            try:
                upstream_resp = orig_autocompleter()
                upstream_status = 200
                if isinstance(upstream_resp, tuple) and upstream_resp:
                    if len(upstream_resp) >= 2 and isinstance(upstream_resp[1], int):
                        upstream_status = upstream_resp[1]
                    upstream_resp = upstream_resp[0]
                elif hasattr(upstream_resp, "status_code") and isinstance(upstream_resp.status_code, int):
                    upstream_status = upstream_resp.status_code
                if hasattr(upstream_resp, "get_data"):
                    raw_data = upstream_resp.get_data(as_text=True)
                    parsed = json.loads(raw_data)
                    if isinstance(parsed, list):
                        if 200 <= upstream_status < 300:
                            upstream_ok = True
                        if len(parsed) >= 2 and isinstance(parsed[1], list):
                            results = [x for x in parsed[1] if isinstance(x, str) and x.strip()]
                        else:
                            results = [x for x in parsed if isinstance(x, str) and x.strip() and x != "[object Object]"]
            except Exception as exc:  # noqa: BLE001
                logger.debug("upstream autocompleter failed: %s", exc)

        if not results and not upstream_ok:
            try:
                sxng_ac = importlib.import_module("searx.autocomplete")
                backends_dict = getattr(sxng_ac, "backends", {})
                if explicit_backend:
                    # Do not leak queries to unrelated fallback backends when user explicitly chose one.
                    fallback_backends = [explicit_backend] if explicit_backend in backends_dict else []
                elif cfg_ac:
                    # Respect explicitly configured settings.yml autocomplete backend instead of leaking elsewhere.
                    fallback_backends = [cfg_ac] if cfg_ac in backends_dict else []
                else:
                    fallback_backends = [fb for fb in ("duckduckgo", "brave") if fb in backends_dict]

                raw_locale = (
                    request.args.get("locale") or request.args.get("lang") or request.cookies.get("language") or ""
                ).strip()
                if raw_locale and not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", raw_locale):
                    raw_locale = ""
                ac_locale = raw_locale.replace("_", "-")
                if not ac_locale:
                    accept_lang = (
                        (request.headers.get("Accept-Language") or "").split(",", 1)[0].split(";", 1)[0].strip()
                    )
                    if accept_lang and re.fullmatch(r"[A-Za-z0-9_-]{1,16}", accept_lang):
                        ac_locale = accept_lang.replace("_", "-")
                ac_locale = ac_locale or "all"

                for backend in fallback_backends:
                    try:
                        cand = sxng_ac.search_autocomplete(backend, q, ac_locale)
                        if cand and isinstance(cand, list):
                            clean_cand = [
                                x.strip() for x in cand if isinstance(x, str) and x.strip() and x.strip() != q
                            ]
                            if clean_cand:
                                results = clean_cand
                                break
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("autocomplete backend %s failed: %s", backend, exc)
            except Exception as exc:  # noqa: BLE001
                logger.debug("autocomplete fallback module error: %s", exc)

        is_ajax = (
            request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in (request.headers.get("Accept") or "").lower()
            or request.args.get("format") == "json"
        )
        if is_ajax:
            return Response(json.dumps(results, ensure_ascii=False), mimetype="application/json")

        relevances = {"google:suggestrelevance": [600 - i for i in range(len(results))]}
        return Response(
            json.dumps([q, results, [], [], relevances], ensure_ascii=False),
            mimetype="application/x-suggestions+json",
        )

    # --- Tier 0: Per-client rate limiting for expensive API routes ---
    def _clean_ip_address(addr: str) -> str:
        s = addr.strip()
        if not s:
            return "unknown"
        if s.startswith("[") and "]" in s:
            end = s.index("]")
            s = s[1:end]
        elif s.count(":") == 1:
            host, _ = s.split(":", 1)
            with contextlib.suppress(ValueError):
                ipaddress.IPv4Address(host)
                s = host
        if "%" in s:
            s = s.split("%", 1)[0]
        return s

    def _rate_limit_client_id() -> str:
        """Best-effort client identity: REMOTE_ADDR only.

        ``X-Forwarded-For`` is intentionally NOT trusted: this app binds to
        localhost (per DEVELOPMENT.md) and any header can be forged by a
        direct client to exhaust distinct bucket keys (memory DoS). Behind a
        trusted reverse proxy, the proxy address is the stable identity and
        the proxy itself should enforce per-client limits (see DEVELOPMENT.md
        nginx ``limit_req_zone`` guidance).
        """
        raw_addr = request.remote_addr or "unknown"
        clean_addr = _clean_ip_address(raw_addr)
        if _is_valid_ip(clean_addr):
            ip_obj = ipaddress.ip_address(clean_addr)
            if isinstance(ip_obj, ipaddress.IPv6Address):
                if ip_obj.ipv4_mapped is not None:
                    return str(ip_obj.ipv4_mapped)
                # Group IPv6 clients by /64 subnet to prevent bucket exhaustion across IIDs.
                return str(ipaddress.IPv6Network(f"{ip_obj}/64", strict=False))
            return ip_obj.compressed
        return clean_addr

    def _is_valid_ip(addr: str) -> bool:
        with contextlib.suppress(ValueError):
            ipaddress.ip_address(addr)
            return True
        return False

    # --- CSRF / DNS-rebinding guard (runs before API key / rate-limit so invalid origins cannot drain buckets) ---
    # The app binds to localhost and has no authentication, so any web page in
    # the user's browser (or a DNS-rebound attacker domain) could otherwise
    # POST JSON to /api/settings/engines and rewrite config/settings.yml or
    # toggle every engine. JSON content-type already blocks classic form CSRF,
    # but a rebinding attacker can send JSON directly — so the Host header
    # must match a locally trusted name.
    _STATE_CHANGING_PATHS = frozenset({"/api/settings/engines", "/api/cache", "/preferences", "/clear_cookies"})
    _PROTECTED_PREFIXES = ("/api/", "/tavily/", "/exa/")
    _PROTECTED_EXACT = frozenset({"/deep_search", "/scrape", "/mcp", "/autocompleter"})
    _PROTECTED_GET_PATHS = frozenset(
        {
            "/clear_cookies",
            "/autocompleter",
            "/mcp",
            "/scrape",
            "/deep_search",
            "/api/scrape_analyze",
            "/api/search",
            "/api/retrieval",
            "/api/answer",
            "/api/research",
            "/api/crawl",
            "/api/map",
            "/api/settings/engines",
            "/api/ai_info",
            "/api/cache",
            "/api/metrics",
            "/api/metrics/prometheus",
            "/metrics",
        }
    )
    _LOOPBACK_HOST_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
    _BLOCKED_FETCH_DESTS = frozenset({"image", "script", "style", "font", "audio", "video", "embed", "object"})

    def _split_host_port(raw_host: str) -> tuple[str, int | None]:
        h = (raw_host or "").strip().lower()
        if not h:
            return "", None
        if h.startswith("["):
            end = h.find("]")
            if end == -1:
                return "", None
            name = h[1:end]
            rest = h[end + 1 :]
            if not rest:
                return name, None
            if rest.startswith(":"):
                p = _parse_valid_port(rest[1:])
                return (name, p) if p is not None else ("", None)
            return "", None
        if h.count(":") == 1:
            name_part, port_part = h.rsplit(":", 1)
            p = _parse_valid_port(port_part)
            return (name_part, p) if p is not None else ("", None)
        if ":" in h:
            return "", None
        return h, None

    def _configured_base_origin() -> tuple[str, int | None, str]:
        configured = (os.environ.get("SEARXNG_BASE_URL") or "").strip()
        if not configured:
            return "", None, ""
        try:
            p = urllib.parse.urlsplit(configured)
            scheme = (p.scheme or "").lower()
            host = (p.hostname or "").lower()
            port = p.port or (443 if scheme == "https" else (80 if scheme == "http" else None))
            return host, port, scheme
        except ValueError:
            return "", None, ""

    def _request_host_trusted() -> bool:
        req_name, req_port = _split_host_port(request.host or "")
        if not req_name:
            return False
        if req_name in _LOOPBACK_HOST_NAMES:
            bind_addr = (os.environ.get("SEARXNG_BIND_ADDRESS") or "").strip().lower().strip("[]")
            if bind_addr and bind_addr not in _LOOPBACK_HOST_NAMES:
                return searxng_client._is_loopback_host(request.remote_addr or "")
            return True
        # Honor the configured public base URL (reverse-proxy TLS termination allowed)
        base_host, base_port, _base_scheme = _configured_base_origin()
        if base_host and req_name == base_host:
            return not (base_port is not None and req_port is not None and req_port != base_port)
        bind_addr = (os.environ.get("SEARXNG_BIND_ADDRESS") or "").strip().lower().strip("[]")
        return bool(bind_addr and bind_addr not in ("0.0.0.0", "::") and req_name == bind_addr)

    def _is_allowed_origin(url_val: str) -> bool:
        clean = (url_val or "").strip()
        if not clean or clean.lower() == "null":
            return False
        try:
            parsed = urllib.parse.urlsplit(clean)
        except ValueError:
            return False
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            return False
        o_name = (parsed.hostname or "").lower()
        if not o_name:
            return False
        if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
            return False
        try:
            raw_o_port = parsed.port
        except ValueError:
            # urlsplit() accepts a malformed port lazily and .port raises on
            # access. An untrusted Origin/Referer header must be rejected, not
            # turned into an unhandled 500 in the CSRF guard.
            return False
        if raw_o_port == 0:
            return False
        o_port = raw_o_port if raw_o_port is not None else (443 if scheme == "https" else 80)

        req_name, req_port = _split_host_port(request.host or "")
        if req_name in _LOOPBACK_HOST_NAMES:
            if o_name not in _LOOPBACK_HOST_NAMES:
                return False
            if req_port is not None:
                return o_port == req_port
            # Loopback Host header omitted port (standard port or Flask test_client default)
            allowed_ports = {80, 443, 8888}
            cfg_port_raw = (os.environ.get("SEARXNG_PORT") or "").strip()
            cfg_port = _parse_valid_port(cfg_port_raw)
            if cfg_port is not None:
                allowed_ports.add(cfg_port)
            return o_port in allowed_ports

        # Non-loopback deployment: strictly require matching host, scheme, & port
        # (never accept loopback Origins or scheme downgrades against SEARXNG_BASE_URL).
        base_host, base_port, base_scheme = _configured_base_origin()
        host_ok = o_name == req_name or (base_host != "" and o_name == base_host)
        if not host_ok:
            return False
        if base_host and base_scheme in ("http", "https") and o_name == base_host:
            if scheme != base_scheme:
                return False
        elif request.scheme in ("http", "https") and scheme != request.scheme:
            return False
        target_port = req_port if req_port is not None else base_port
        if target_port is not None:
            return o_port == target_port
        return o_port in (80, 443)

    def _is_search_api_request() -> bool:
        norm_p = request.path.rstrip("/") or "/"
        if norm_p != "/search":
            return False
        if request.method == "POST":
            return True
        out_fmt = (request.values.get("format") or "").strip().lower()
        if out_fmt and out_fmt != "html":
            return True
        accept = (request.headers.get("Accept") or "").lower()
        return "application/json" in accept or "text/json" in accept

    @app.before_request
    def sxng_state_change_guard() -> Any:
        norm_path = request.path.rstrip("/") or "/"
        is_search_api = _is_search_api_request()
        is_api_or_tool = norm_path.startswith(_PROTECTED_PREFIXES) or norm_path in _PROTECTED_EXACT or is_search_api
        is_mutating = request.method in ("POST", "PUT", "DELETE", "PATCH") and (
            norm_path in _STATE_CHANGING_PATHS or is_api_or_tool
        )
        is_clear_cookies_get = request.method in ("GET", "HEAD") and norm_path == "/clear_cookies"
        is_protected_get = request.method in ("GET", "HEAD") and (norm_path in _PROTECTED_GET_PATHS or is_search_api)
        if is_mutating or is_protected_get:
            sfs_vals = [
                part.strip().lower()
                for raw in request.headers.getlist("Sec-Fetch-Site")
                for part in raw.split(",")
                if part.strip()
            ]
            if len(sfs_vals) > 1:
                return jsonify({"error": "Duplicate Sec-Fetch-Site header"}), 403
            sec_fetch_site = sfs_vals[0] if sfs_vals else ""
            if sec_fetch_site == "cross-site":
                return jsonify({"error": "Cross-site request rejected"}), 403
            if is_clear_cookies_get:
                sfd_vals = [
                    part.strip().lower()
                    for raw in request.headers.getlist("Sec-Fetch-Dest")
                    for part in raw.split(",")
                    if part.strip()
                ]
                if len(sfd_vals) > 1:
                    return jsonify({"error": "Duplicate Sec-Fetch-Dest header"}), 403
                sec_fetch_dest = sfd_vals[0] if sfd_vals else ""
                if sec_fetch_dest in _BLOCKED_FETCH_DESTS:
                    return jsonify({"error": "Cross-context subresource request rejected"}), 403

            origin_vals = [
                part.strip() for raw in request.headers.getlist("Origin") for part in raw.split(",") if part.strip()
            ]
            if len(origin_vals) > 1:
                return jsonify({"error": "Duplicate Origin header"}), 403
            origin = origin_vals[0] if origin_vals else ""
            if origin:
                if not _is_allowed_origin(origin):
                    return jsonify({"error": "Cross-origin request rejected"}), 403
            elif is_mutating or is_clear_cookies_get:
                referer_vals = [raw.strip() for raw in request.headers.getlist("Referer") if raw.strip()]
                if len(referer_vals) > 1:
                    return jsonify({"error": "Duplicate Referer header"}), 403
                referer = referer_vals[0] if referer_vals else ""
                if referer and not _is_allowed_origin(referer):
                    return jsonify({"error": "Cross-origin request rejected"}), 403
            if not _request_host_trusted():
                return jsonify({"error": "Untrusted Host header"}), 403
        return None

    @app.before_request
    def sxng_rate_limit_guard() -> Any:
        norm_path = request.path.rstrip("/") or "/"
        # Optional API key guard (fail-closed whenever SEARXNG_API_KEY / SEARXNG_API_KEYS is set)
        if searxng_client.is_api_key_auth_configured() and (
            norm_path.startswith(("/api/", "/tavily/", "/exa/"))
            or norm_path in ("/deep_search", "/scrape", "/mcp", "/metrics", "/autocompleter")
            or _is_search_api_request()
        ):
            payload = request.get_json(silent=True) if request.is_json else None
            ok_auth, auth_msg = compat_api.verify_api_key(
                request.headers,
                payload if isinstance(payload, dict) else None,
                request.args,
            )
            if not ok_auth:
                return jsonify({"error": auth_msg}), 401

        if (
            norm_path in _RATE_LIMITED_PATHS
            or _is_search_api_request()
            or (request.method == "POST" and norm_path in _POST_RATE_LIMITED_PATHS)
        ):
            client_id = _rate_limit_client_id()
            if norm_path == "/autocompleter":
                bucket_key = f"ac:{client_id}"
                eff_cap = _AUTOCOMPLETE_RATE_CAPACITY
                eff_refill = _AUTOCOMPLETE_RATE_REFILL_PER_SEC
            else:
                bucket_key = client_id
                eff_cap = _get_rate_capacity()
                eff_refill = _get_rate_refill()
            if not _rate_limit_check(bucket_key, capacity=eff_cap, refill=eff_refill):
                raw_retry = (1.0 / eff_refill) if (math.isfinite(eff_refill) and eff_refill > 0) else 2.0
                retry_after = max(1, min(3600, round(raw_retry))) if math.isfinite(raw_retry) else 3600
                resp = jsonify({"error": "Rate limit exceeded", "retry_after": retry_after})
                resp.status_code = 429
                resp.headers["Retry-After"] = str(retry_after)
                return resp
        return None

    # --- Tier A: app.before_request hook (Earliest Interception) ---
    @app.before_request
    def sxng_ui_unification_guard() -> Any:
        path = getattr(request, "path", "")
        if request.method in ("GET", "HEAD"):
            # 1. Root / -> immediately serve AI-First Studio
            if path == "/":
                return _workspace_html_response()
            # 2. Browser /search -> 302 redirect to /?q=... unless data format requested
            if path == "/search":
                out_fmt = (request.args.get("format") or "").strip().lower()
                accept = (request.headers.get("Accept") or "").lower()
                if (
                    (not out_fmt or out_fmt == "html")
                    and "application/json" not in accept
                    and "text/json" not in accept
                ):
                    params = request.args.to_dict(flat=False)
                    qs = urllib.parse.urlencode(params, doseq=True)
                    return redirect(f"/?{qs}" if qs else "/", code=302)
            # 3. Browser /preferences -> redirect to Settings tab
            if path == "/preferences":
                out_fmt = (request.args.get("format") or "").strip().lower()
                accept = (request.headers.get("Accept") or "").lower()
                if not out_fmt and "application/json" not in accept:
                    return redirect("/?mode=settings", code=302)
            # 4. Browser /about -> redirect to Agent Hub
            if path == "/about":
                return redirect("/?mode=agent", code=302)
            # 5. /autocompleter -> unified autocompleter handler with resilient fallback
            if path == "/autocompleter":
                return unified_autocompleter_view()
        return None

    @app.after_request
    def sxng_security_headers(response: Any) -> Any:
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "no-referrer")
        nonce = getattr(g, "_sxng_csp_nonce", None)
        if nonce and (getattr(response, "mimetype", "") or "").lower() == "text/html":
            csp = (
                f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'nonce-{nonce}'; "
                "img-src 'self' data: https: http:; connect-src 'self'; font-src 'self' data:; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
            )
        else:
            csp = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data: https: http:; connect-src 'self'; font-src 'self' data:; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
            )
        headers.setdefault("Content-Security-Policy", csp)
        return response

    @app.errorhandler(413)
    def sxng_payload_too_large(_err: Any) -> Any:
        norm_path = request.path.rstrip("/") or "/"
        if norm_path.startswith(("/api/", "/tavily/", "/exa/")) or norm_path in ("/deep_search", "/scrape", "/mcp"):
            return jsonify({"error": "Request payload too large (max 2 MiB)"}), 413
        return Response("Request Entity Too Large", status=413, mimetype="text/plain")

    # --- Tier B: app.view_functions replacement ---

    def unified_index_view() -> Any:
        if request.method == "POST" and request.form.get("q"):
            arg_items = (
                list(request.args.items(multi=True)) if hasattr(request.args, "getlist") else list(request.args.items())
            )
            form_items = request.form.items(multi=True) if hasattr(request.form, "getlist") else request.form.items()
            existing_keys = {k for k, _ in arg_items}
            for k, v in form_items:
                if k not in existing_keys and k in (
                    "q",
                    "categories",
                    "engines",
                    "language",
                    "time_range",
                    "pageno",
                    "format",
                    "safesearch",
                ):
                    arg_items.append((k, v))
            qs = urllib.parse.urlencode(arg_items, doseq=True)
            return redirect(f"/search?{qs}" if qs else "/search", code=308)
        return _workspace_html_response()

    def unified_search_view() -> Any:
        out_fmt = (request.values.get("format") or "").strip().lower()
        accept = (request.headers.get("Accept") or "").lower()
        if ((out_fmt and out_fmt != "html") or "application/json" in accept or "text/json" in accept) and orig_search:
            return orig_search()
        params = request.values.to_dict(flat=False)
        qs = urllib.parse.urlencode(params, doseq=True)
        return redirect(f"/?{qs}" if qs else "/", code=302)

    def unified_preferences_view() -> Any:
        out_fmt = (request.values.get("format") or "").strip().lower()
        accept = (request.headers.get("Accept") or "").lower()
        if (request.method == "POST" or out_fmt or "application/json" in accept) and orig_preferences:
            return orig_preferences()
        return redirect("/?mode=settings", code=302)

    app.view_functions["index"] = unified_index_view
    if orig_search is not None:
        app.view_functions["search"] = unified_search_view
    if orig_preferences is not None:
        app.view_functions["preferences"] = unified_preferences_view
    if orig_about is not None:
        app.view_functions["about"] = lambda: redirect("/?mode=agent", code=302)
    if orig_autocompleter is not None:
        app.view_functions["autocompleter"] = unified_autocompleter_view

    @app.route("/ai", methods=["GET"])
    @app.route("/next", methods=["GET"])
    def ai_workspace() -> Any:
        """Render the lightweight AI Search & Context Studio."""
        return _workspace_html_response()

    @app.route("/favicon.ico", methods=["GET"])
    def favicon_ico() -> Any:
        """Avoid 404 noise for browsers probing /favicon.ico directly."""
        return Response("", status=204, headers={"Cache-Control": "public, max-age=86400"})

    @app.route("/ai/embed.css", methods=["GET"])
    def ai_embed_css() -> Any:
        """Serve lightweight CSS for SearXNG's native simple theme."""
        return Response(
            SIMPLE_EMBED_CSS,
            mimetype="text/css",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.route("/ai/embed.js", methods=["GET"])
    def ai_embed_js() -> Any:
        """Serve progressive AI enhancement JS for SearXNG's native simple theme."""
        return Response(
            SIMPLE_EMBED_JS,
            mimetype="application/javascript",
            headers={"Cache-Control": "public, max-age=300"},
        )

    @app.route("/api/ai_info", methods=["GET"])
    def ai_info_route() -> Any:
        """Return instance AI capabilities and ready-to-copy MCP/CLI configs."""
        host_url = request.host_url.rstrip("/") if getattr(request, "host_url", None) else "http://127.0.0.1:8888"
        # The generated snippets embed this URL as SEARXNG_BASE_URL for MCP/CLI
        # clients. Never copy an untrusted Host header (DNS rebinding, spoofed
        # proxy headers) into credentials/config the user will paste elsewhere.
        if not _request_host_trusted():
            host_url = "http://127.0.0.1:8888"
        return jsonify(get_ai_info(webapp_mod=webapp_mod, host_url=host_url))

    def _parse_optional_json_object() -> tuple[dict[str, Any], tuple[Any, int] | None]:
        """Parse an optional JSON object body, rejecting malformed non-empty JSON with HTTP 400."""
        if not request.is_json:
            return {}, None
        parsed = request.get_json(silent=True)
        if isinstance(parsed, dict):
            return parsed, None
        raw_text = request.get_data(as_text=True) or ""
        if parsed is None and not raw_text.strip():
            return {}, None
        msg = "Invalid JSON payload" if parsed is None else "JSON payload must be an object"
        return {}, (jsonify({"error": msg}), 400)

    def _extract_domain_param(payload_obj: dict[str, Any], primary: str, alias: str) -> list[str]:
        vals = [*request.values.getlist(primary), *request.values.getlist(alias)]
        if vals:
            return _parse_domain_list(vals)
        return _parse_domain_list(payload_obj.get(primary) or payload_obj.get(alias))

    @app.route("/api/settings/engines", methods=["GET", "POST"])
    def settings_engines_route() -> Any:
        """Endpoint to query and persist engine health, latency, reliability, and enablement."""
        if request.method == "POST":
            if not request.is_json:
                return jsonify({"success": False, "error": "Content-Type must be application/json"}), 400
            payload, json_err = _parse_optional_json_object()
            if json_err is not None:
                return json_err
            data = save_engines_settings_data(webapp_mod, payload)
            if not data.get("success", False):
                err_status = 400 if data.get("error_code") in ("unknown_engine", "invalid_request") else 500
                return jsonify(data), err_status
            if (
                payload.get("enabled_engines") is not None
                or payload.get("disabled_engines") is not None
                or "safesearch" in payload
                or payload.get("reset_preferences") is True
            ):
                srv_cache = _active_server_cache()
                if srv_cache is not None:
                    srv_cache.invalidate_search()
            resp = jsonify(data)
            apply_settings_cookies(resp, payload)
            return resp

        cookies = dict(request.cookies) if getattr(request, "cookies", None) else {}
        data = get_engines_settings_data(webapp_mod=webapp_mod, request_cookies=cookies)
        return jsonify(data)

    @app.route("/api/scrape_analyze", methods=["GET", "POST"])
    def scrape_analyze_route() -> Any:
        """Extract clean article text, token estimate, and optional BM25 highlights from a URL."""
        payload, json_err = _parse_optional_json_object()
        if json_err is not None:
            return json_err

        url = _first_present(request.values.get("url"), payload.get("url")) or ""
        raw_q_arg = _first_present(
            request.values.get("q"),
            request.values.get("query"),
            payload.get("q"),
            payload.get("query"),
        )
        if raw_q_arg is not None and not isinstance(raw_q_arg, str):
            return jsonify(
                {"error": "query must be a string", "error_code": "invalid_request", "url": url, "content": ""}
            ), 400
        query = raw_q_arg or ""
        max_len = _parse_int(
            _first_present(request.values.get("max_length"), payload.get("max_length")), 8000, 500, 50000
        )
        timeout = _parse_float(_first_present(request.values.get("timeout"), payload.get("timeout")), 10.0, 1.0, 60.0)

        if not isinstance(url, str) or not url.strip():
            return jsonify({"error": "No URL provided", "url": "", "content": ""}), 400
        if len(url) > _MAX_URL_LEN:
            return jsonify(
                {
                    "error": f"URL exceeds maximum length ({_MAX_URL_LEN} chars)",
                    "error_code": "invalid_request",
                    "url": "",
                    "content": "",
                }
            ), 400
        if len(query) > _MAX_QUERY_LEN:
            return jsonify(
                {
                    "error": f"query exceeds maximum length ({_MAX_QUERY_LEN} chars)",
                    "error_code": "invalid_request",
                    "url": url,
                    "content": "",
                }
            ), 400

        res = execute_scrape_analyze(
            url=url,
            query=query,
            max_length=max_len,
            webapp_mod=webapp_mod,
            timeout=timeout,
        )
        err = str(res.get("error") or "")
        code = str(res.get("error_code") or "").strip().lower()
        if code == "blocked":
            is_blocked = True
        elif code:
            # Explicit non-block failure from the scraper/pipeline
            # (fetch_error / extract_error / too_large / invalid_request).
            # Never classify these as SSRF blocks: an upstream origin can
            # legitimately return HTTP 400/403 and a public URL/path may contain
            # words like "private" or "ssrf", which broad message substrings
            # previously mislabelled as a local security rejection (HTTP 400).
            is_blocked = False
        else:
            # No machine-readable code (third-party/custom scrape_func):
            # conservative phrasing fallback. Match specific SSRF/validation
            # markers only — never bare HTTP status digits or generic words that
            # also occur in normal upstream errors and public URL paths.
            err_lower = err.lower()
            is_blocked = (
                "拒否" in err
                or "ssrf" in err_lower
                or "loopback" in err_lower
                or "private network" in err_lower
                or "private ip" in err_lower
                or "invalid port" in err_lower
                or "credentials" in err_lower
                or "backslash" in err_lower
                or "blocked unsafe" in err_lower
                or "許可されていないスキーム" in err
                or "プライベート" in err
                or "ループバック" in err
            )
        status_code = 400 if is_blocked else (422 if err else 200)
        return jsonify(res), status_code

    @app.route("/deep_search", methods=["GET", "POST"])
    @app.route("/api/search", methods=["GET", "POST"])
    def deep_search_route() -> Any:
        """Unified Search & Scrape HTTP endpoint (supports mode=auto|deep|fast|classic|scrape)."""
        payload, json_err = _parse_optional_json_object()
        if json_err is not None:
            return json_err

        query = (
            _first_present(
                request.values.get("q"),
                request.values.get("query"),
                request.values.get("url"),
                payload.get("q"),
                payload.get("query"),
                payload.get("url"),
            )
            or ""
        )
        out_fmt = _first_present(
            request.values.get("format"),
            payload.get("format"),
            "markdown" if "text/markdown" in (request.headers.get("Accept") or "").lower() else "json",
        )
        out_fmt = str(out_fmt).strip().lower()

        raw_mode = _first_present(request.values.get("mode"), payload.get("mode"), "auto")
        mode = (str(raw_mode).strip().lower() if raw_mode is not None else "") or "auto"
        max_q_len = _MAX_URL_LEN if mode == "scrape" else _MAX_QUERY_LEN
        if not isinstance(query, str) or not query.strip():
            if out_fmt in ("markdown", "md"):
                return Response("### Error\n\nNo query provided.", status=400, mimetype="text/markdown")
            return jsonify({"error": "No query", "query": "", "results": []}), 400
        if len(query) > max_q_len:
            if out_fmt in ("markdown", "md"):
                return Response(
                    f"### Error\n\nQuery exceeds maximum length ({max_q_len} chars).",
                    status=400,
                    mimetype="text/markdown",
                )
            return jsonify(
                {
                    "error": f"Query exceeds maximum length ({max_q_len} chars)",
                    "error_code": "invalid_request",
                    "query": "",
                    "results": [],
                }
            ), 400
        raw_depth = _first_present(
            request.values.get("depth"),
            request.values.get("search_depth"),
            payload.get("search_depth"),
            payload.get("depth"),
            "advanced",
        )
        depth = (str(raw_depth).strip().lower() if raw_depth is not None else "") or "advanced"
        raw_max_results = _first_present(
            request.values.get("max_results"),
            request.values.get("count"),
            request.values.get("n"),
            payload.get("max_results"),
            payload.get("count"),
            payload.get("n"),
        )
        max_results = _parse_int(raw_max_results, 5, 1, 50)
        max_tokens = _parse_int(
            _first_present(request.values.get("max_tokens"), payload.get("max_tokens")), 3000, 500, 20000
        )
        raw_page = _first_present(
            request.values.get("page"),
            request.values.get("pageno"),
            payload.get("page"),
            payload.get("pageno"),
        )
        pageno = _parse_int(raw_page, 1, 1, 100)
        focus_query = (
            _first_present(
                request.values.get("focus_query"),
                request.values.get("focus_q"),
                payload.get("focus_query"),
                payload.get("focus_q"),
            )
            or ""
        )
        if isinstance(focus_query, str) and len(focus_query) > _MAX_QUERY_LEN:
            if out_fmt in ("markdown", "md"):
                return Response(
                    f"### Error\n\nfocus_query exceeds maximum length ({_MAX_QUERY_LEN} chars).",
                    status=400,
                    mimetype="text/markdown",
                )
            return jsonify(
                {
                    "error": f"focus_query exceeds maximum length ({_MAX_QUERY_LEN} chars)",
                    "error_code": "invalid_request",
                    "query": "",
                    "results": [],
                }
            ), 400
        raw_scrape_len = _first_present(
            request.values.get("max_scrape_length"),
            request.values.get("max_length"),
            payload.get("max_scrape_length"),
            payload.get("max_length"),
        )
        max_scrape_length = _parse_int(raw_scrape_len, 8000, 500, 50000)
        cat_vals = [*request.values.getlist("categories"), *request.values.getlist("category")]
        categories = (
            _parse_csv_param_list(cat_vals)
            if cat_vals
            else _parse_csv_param(_first_present(payload.get("categories"), payload.get("category")))
        )
        eng_vals = request.values.getlist("engines")
        engines = _parse_csv_param_list(eng_vals) if eng_vals else _parse_csv_param(payload.get("engines"))
        time_range = _parse_csv_param(_first_present(request.values.get("time_range"), payload.get("time_range")))
        raw_timeout = _first_present(request.values.get("timeout"), payload.get("timeout"))
        timeout = _parse_float(raw_timeout, 15.0, 1.0, 60.0) if raw_timeout is not None else None
        raw_base_url = _first_present(request.values.get("base_url"), payload.get("base_url"))
        base_url = str(raw_base_url).strip() if raw_base_url else None
        inc_hl = _parse_bool(
            _first_present(request.values.get("include_highlights"), payload.get("include_highlights")),
            default=True,
        )
        no_fallback = _parse_bool(
            _first_present(request.values.get("no_fallback"), payload.get("no_fallback")),
            default=False,
        )

        inc_domains = _extract_domain_param(payload, "include_domains", "site")
        exc_domains = _extract_domain_param(payload, "exclude_domains", "exclude_site")

        is_retrieval_fmt = out_fmt in ("json_ai", "evidence_json", "ai")
        has_explicit_depth = (
            _first_present(
                request.values.get("depth"),
                request.values.get("search_depth"),
                payload.get("search_depth"),
                payload.get("depth"),
            )
            is not None
        )
        if mode == "fast" and depth == "balanced":
            return jsonify(
                {"error": "Conflicting parameters: mode='fast' cannot be combined with depth='balanced'"}
            ), 400
        if mode == "classic" and (is_retrieval_fmt or (has_explicit_depth and depth == "balanced")):
            return jsonify(
                {"error": "Conflicting parameters: mode='classic' cannot be combined with retrieval format/depth"}
            ), 400
        if mode == "scrape" and (is_retrieval_fmt or (has_explicit_depth and depth == "balanced")):
            return jsonify(
                {"error": "Conflicting parameters: mode='scrape' cannot be combined with retrieval format/depth"}
            ), 400

        if is_retrieval_fmt or mode in ("balanced", "retrieval") or depth == "balanced":
            unsupported = [
                name
                for name, raw in (
                    (
                        "focus_query",
                        _first_present(
                            request.values.get("focus_query"),
                            request.values.get("focus_q"),
                            payload.get("focus_query"),
                            payload.get("focus_q"),
                        ),
                    ),
                    ("max_scrape_length", raw_scrape_len),
                    (
                        "include_highlights",
                        _first_present(request.values.get("include_highlights"), payload.get("include_highlights")),
                    ),
                )
                if raw is not None and str(raw).strip() != ""
            ]
            if unsupported:
                return jsonify(
                    {"error": "Unsupported parameters for balanced/retrieval mode: " + ", ".join(unsupported)}
                ), 400
            ret_mode = "balanced" if mode in ("balanced", "retrieval", "auto") or depth == "balanced" else mode
            res = execute_server_retrieval_search(
                query=query.strip(),
                webapp_mod=webapp_mod,
                mode=ret_mode,
                count=max_results,
                categories=categories,
                engines=engines,
                time_range=time_range,
                include_domains=inc_domains or None,
                exclude_domains=exc_domains or None,
                max_tokens=max_tokens,
                pageno=pageno,
                base_url=base_url,
                timeout=timeout,
                no_fallback=no_fallback,
            )
            res_status = 400 if res.get("error_code") == "blocked" else 200
            if out_fmt in ("markdown", "md"):
                return Response(res.get("markdown", ""), status=res_status, mimetype="text/markdown")
            return jsonify(res), res_status

        res = execute_server_deep_search(
            query=query.strip(),
            webapp_mod=webapp_mod,
            search_depth=depth,
            max_results=max_results,
            include_highlights=inc_hl,
            include_domains=inc_domains or None,
            exclude_domains=exc_domains or None,
            categories=categories,
            engines=engines,
            time_range=time_range,
            max_tokens=max_tokens,
            mode=mode,
            focus_query=focus_query if isinstance(focus_query, str) else "",
            max_scrape_length=max_scrape_length,
            pageno=pageno,
            base_url=base_url,
            timeout=timeout,
            no_fallback=no_fallback,
        )
        res_status = 400 if res.get("error_code") == "blocked" else 200

        if out_fmt in ("markdown", "md"):
            return Response(res.get("markdown", ""), status=res_status, mimetype="text/markdown")

        return jsonify(res), res_status

    @app.route("/api/retrieval", methods=["GET", "POST"])
    def retrieval_api_route() -> Any:
        """Dedicated GenAI Retrieval API endpoint returning schema_version 1.0 JSON."""
        payload, json_err = _parse_optional_json_object()
        if json_err is not None:
            return json_err

        query = (
            _first_present(
                request.values.get("q"),
                request.values.get("query"),
                payload.get("q"),
                payload.get("query"),
            )
            or ""
        )
        if not isinstance(query, str) or not query.strip():
            return jsonify({"error": "No query", "schema_version": "1.0", "results": []}), 400
        if len(query) > _MAX_QUERY_LEN:
            return jsonify(
                {
                    "error": f"Query exceeds maximum length ({_MAX_QUERY_LEN} chars)",
                    "error_code": "invalid_request",
                    "schema_version": "1.0",
                    "results": [],
                }
            ), 400

        raw_mode = _first_present(request.values.get("mode"), payload.get("mode"), "balanced")
        mode = (str(raw_mode).strip().lower() if raw_mode is not None else "") or "balanced"
        raw_count = _first_present(
            request.values.get("count"),
            request.values.get("n"),
            payload.get("count"),
            payload.get("n"),
        )
        count = _parse_int(raw_count, 5, 1, 50)
        raw_page = _first_present(
            request.values.get("page"),
            request.values.get("pageno"),
            payload.get("page"),
            payload.get("pageno"),
        )
        pageno = _parse_int(raw_page, 1, 1, 100)
        cat_vals = request.values.getlist("categories")
        categories = _parse_csv_param_list(cat_vals) if cat_vals else _parse_csv_param(payload.get("categories"))
        eng_vals = request.values.getlist("engines")
        engines = _parse_csv_param_list(eng_vals) if eng_vals else _parse_csv_param(payload.get("engines"))
        time_range = _parse_csv_param(_first_present(request.values.get("time_range"), payload.get("time_range")))
        raw_timeout = _first_present(request.values.get("timeout"), payload.get("timeout"))
        timeout = _parse_float(raw_timeout, 15.0, 1.0, 60.0) if raw_timeout is not None else None
        raw_base_url = _first_present(request.values.get("base_url"), payload.get("base_url"))
        base_url = str(raw_base_url).strip() if raw_base_url else None
        inc_domains = _extract_domain_param(payload, "include_domains", "site")
        exc_domains = _extract_domain_param(payload, "exclude_domains", "exclude_site")
        out_fmt = (
            str(
                _first_present(
                    request.values.get("format"),
                    payload.get("format"),
                    "markdown" if "text/markdown" in (request.headers.get("Accept") or "").lower() else "json",
                )
            )
            .strip()
            .lower()
        )
        raw_topic = _first_present(request.values.get("topic"), payload.get("topic"))
        topic = raw_topic.strip() if isinstance(raw_topic, str) else ""
        raw_cat = _first_present(request.values.get("category"), payload.get("category"))
        category = raw_cat.strip() if isinstance(raw_cat, str) else ""
        raw_country = _first_present(request.values.get("country"), payload.get("country"))
        country = raw_country.strip() if isinstance(raw_country, str) else ""
        raw_start = _first_present(request.values.get("start_date"), payload.get("start_date"))
        start_date = raw_start.strip() if isinstance(raw_start, str) and raw_start.strip() else None
        raw_end = _first_present(request.values.get("end_date"), payload.get("end_date"))
        end_date = raw_end.strip() if isinstance(raw_end, str) and raw_end.strip() else None
        raw_max_tokens = _first_present(request.values.get("max_tokens"), payload.get("max_tokens"))
        max_tokens = _parse_optional_int(raw_max_tokens, 500, 20000)
        raw_chunks = _first_present(request.values.get("chunks_per_source"), payload.get("chunks_per_source"))
        chunks_per_source = _parse_optional_int(raw_chunks, 1, 8)
        inc_raw = _parse_bool(
            _first_present(request.values.get("include_raw_content"), payload.get("include_raw_content")), False
        )
        inc_imgs = _parse_bool(
            _first_present(request.values.get("include_images"), payload.get("include_images")), False
        )
        inc_fav = _parse_bool(
            _first_present(request.values.get("include_favicon"), payload.get("include_favicon")), False
        )
        inc_ans = _parse_bool(
            _first_present(request.values.get("include_answer"), payload.get("include_answer")), False
        )

        ret_kwargs: dict[str, Any] = {
            "query": query.strip(),
            "webapp_mod": webapp_mod,
            "mode": mode,
            "count": count,
            "categories": categories,
            "engines": engines,
            "time_range": time_range,
            "include_domains": inc_domains or None,
            "exclude_domains": exc_domains or None,
            "pageno": pageno,
            "base_url": base_url,
            "timeout": timeout,
        }
        if topic:
            ret_kwargs["topic"] = topic
        if category:
            ret_kwargs["category"] = category
        if country:
            ret_kwargs["country"] = country
        if start_date:
            ret_kwargs["start_date"] = start_date
        if end_date:
            ret_kwargs["end_date"] = end_date
        if max_tokens is not None:
            ret_kwargs["max_tokens"] = max_tokens
        if chunks_per_source is not None:
            ret_kwargs["chunks_per_source"] = chunks_per_source
        if inc_raw:
            ret_kwargs["include_raw_content"] = True
        if inc_imgs:
            ret_kwargs["include_images"] = True
        if inc_fav:
            ret_kwargs["include_favicon"] = True
        if inc_ans:
            ret_kwargs["include_answer"] = True

        res = execute_server_retrieval_search(**ret_kwargs)
        res_status = 400 if res.get("error_code") == "blocked" else 200

        if out_fmt in ("markdown", "md"):
            return Response(res.get("markdown", ""), status=res_status, mimetype="text/markdown")

        return jsonify(res), res_status

    # --- Shared in-process adapters for Tavily/Exa/Answer/Research/Crawl/Map ---
    def _build_compat_search_fn(*, use_cache: bool = False) -> Callable[..., dict[str, Any]]:
        snap = _capture_request_snapshot(webapp_mod)

        def _search_fn(**kw: Any) -> dict[str, Any]:
            kw.setdefault("use_cache", use_cache)
            return callable_compat.call_with_supported_kwargs(
                _search_in_process,
                webapp_mod=webapp_mod,
                request_snapshot=snap,
                **kw,
            )

        return _search_fn

    def _compat_scrape_fn(url: str, **kw: Any) -> dict[str, Any]:
        return callable_compat.call_with_supported_kwargs(
            _scrape_url_direct,
            webapp_mod=webapp_mod,
            url=url,
            **kw,
        )

    def _active_server_cache() -> retrieval_cache.RetrievalCache | None:
        return retrieval_cache.get_server_cache() if (webapp_mod is not None and hasattr(webapp_mod, "app")) else None

    def _json_payload_or_values() -> tuple[dict[str, Any], tuple[Any, int] | None]:
        if request.is_json:
            return _parse_optional_json_object()
        out_p: dict[str, Any] = {}
        for k in request.values:
            vals = request.values.getlist(k)
            out_p[k] = vals if len(vals) > 1 else vals[0]
        return out_p, None

    @app.route("/tavily/search", methods=["POST"])
    @app.route("/api/tavily/search", methods=["POST"])
    def tavily_search_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_tavily_search(
            payload,
            search_func=_build_compat_search_fn(),
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/tavily/extract", methods=["POST"])
    @app.route("/api/tavily/extract", methods=["POST"])
    def tavily_extract_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_tavily_extract(
            payload,
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/tavily/crawl", methods=["POST"])
    @app.route("/api/tavily/crawl", methods=["POST"])
    @app.route("/api/crawl", methods=["GET", "POST"])
    def tavily_crawl_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_tavily_crawl(
            payload,
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/tavily/map", methods=["POST"])
    @app.route("/api/tavily/map", methods=["POST"])
    @app.route("/api/map", methods=["GET", "POST"])
    def tavily_map_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_tavily_map(
            payload,
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/exa/search", methods=["POST"])
    @app.route("/api/exa/search", methods=["POST"])
    def exa_search_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_exa_search(
            payload,
            search_func=_build_compat_search_fn(),
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/exa/contents", methods=["POST"])
    @app.route("/api/exa/contents", methods=["POST"])
    def exa_contents_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_exa_contents(
            payload,
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/exa/findSimilar", methods=["POST"])
    @app.route("/exa/find-similar", methods=["POST"])
    @app.route("/api/exa/findSimilar", methods=["POST"])
    def exa_find_similar_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_exa_find_similar(
            payload,
            search_func=_build_compat_search_fn(),
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/exa/answer", methods=["POST"])
    @app.route("/api/exa/answer", methods=["POST"])
    @app.route("/api/answer", methods=["GET", "POST"])
    def answer_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_answer(
            payload,
            search_func=_build_compat_search_fn(),
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/exa/research", methods=["POST"])
    @app.route("/api/exa/research", methods=["POST"])
    @app.route("/api/research", methods=["GET", "POST"])
    def research_route() -> Any:
        payload, err_resp = _json_payload_or_values()
        if err_resp is not None:
            return err_resp
        data, code = compat_api.handle_research(
            payload,
            search_func=_build_compat_search_fn(),
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        return jsonify(data), code

    @app.route("/api/metrics/prometheus", methods=["GET"])
    def prometheus_metrics_alias_route() -> Any:
        return Response(telemetry.get_telemetry().to_prometheus(), status=200, mimetype="text/plain; version=0.0.4")

    def unified_metrics_view() -> Any:
        if orig_open_metrics is not None and webapp_mod is not None:
            w_searx = getattr(webapp_mod, "searx", None)
            w_settings = getattr(w_searx, "settings", None) if w_searx else getattr(webapp_mod, "settings", None)
            if isinstance(w_settings, dict):
                general_cfg = w_settings.get("general") or {}
                if general_cfg.get("enable_metrics") and general_cfg.get("open_metrics"):
                    return orig_open_metrics()
        return Response(telemetry.get_telemetry().to_prometheus(), status=200, mimetype="text/plain; version=0.0.4")

    if orig_open_metrics is not None:
        app.view_functions["stats_open_metrics"] = unified_metrics_view
    else:
        app.add_url_rule(
            "/metrics",
            endpoint="prometheus_metrics_route",
            view_func=unified_metrics_view,
            methods=["GET"],
        )

    @app.route("/api/metrics", methods=["GET"])
    def json_metrics_route() -> Any:
        snap = telemetry.get_telemetry().snapshot()
        snap["cache"] = retrieval_cache.get_server_cache().stats()
        return jsonify(snap), 200

    @app.route("/api/cache", methods=["GET", "POST"])
    def cache_route() -> Any:
        srv_cache = retrieval_cache.get_server_cache()
        if request.method == "POST":
            payload, err_resp = _json_payload_or_values()
            if err_resp is not None:
                return err_resp
            action = str(payload.get("action") or "").strip().lower()
            if action == "clear":
                cleared = srv_cache.clear()
                return jsonify({"success": True, **cleared, "stats": srv_cache.stats()}), 200
            return jsonify(
                {
                    "success": False,
                    "error": "Unsupported action; expected 'clear'",
                    "error_code": "invalid_request",
                }
            ), 400
        return jsonify({"success": True, "stats": srv_cache.stats()}), 200

    @app.route("/mcp", methods=["POST", "GET"])
    def mcp_streamable_http_route() -> Any:
        """MCP Streamable HTTP transport endpoint (JSON-RPC 2.0 over HTTP)."""
        if request.method == "GET":
            return jsonify(
                {
                    "transport": "streamable-http",
                    "protocolVersion": mcp_server.PROTOCOL_VERSION,
                    "server": mcp_server.SERVER_NAME,
                    "toolset": "consolidated" if request.args.get("toolset") != "legacy" else "full",
                }
            ), 200

        if (request.mimetype or "").lower() != "application/json":
            return (
                jsonify(mcp_server.make_jsonrpc_error(None, -32600, "Content-Type must be application/json")),
                415,
            )

        raw_body = request.get_data(as_text=True) or ""
        if not raw_body.strip():
            return jsonify(mcp_server.make_jsonrpc_error(None, -32700, "Empty JSON-RPC body")), 400

        toolset = (request.args.get("toolset") or "consolidated").strip().lower()
        use_consolidated = toolset != "legacy"
        resp = mcp_server.process_message(
            raw_body,
            consolidated=use_consolidated,
            search_func=_build_compat_search_fn(),
            scrape_func=_compat_scrape_fn,
            cache=_active_server_cache(),
        )
        if resp is None:
            return Response("", status=202, mimetype="application/json")
        return Response(
            searxng_client.dump_json_safe(resp),
            status=200,
            mimetype="application/json",
        )
