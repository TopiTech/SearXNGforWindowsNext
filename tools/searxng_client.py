#!/usr/bin/env python3
"""SearXNG Client Module for AI Coding Agents and CLI tools.

This module handles communication with a local or remote SearXNG instance,
specifically leveraging the lightweight `json_lite` format and `/scrape` endpoint.
It requires only the Python standard library so it runs without additional dependencies.
"""

from __future__ import annotations

import contextlib
import datetime
import email.utils
import hmac
import http.client
import ipaddress
import json
import logging
import math
import os
import random
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8888"
DEFAULT_TIMEOUT = 15.0
_TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})
_NON_IDEMPOTENT_RETRY_CODES = frozenset({429})
_MAX_TRANSIENT_RETRIES = 2
_MAX_RETRY_AFTER_SEC = 3.0
_MAX_HEALTH_BYTES = 64 * 1024
_MAX_ERROR_BYTES = 64 * 1024
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
_MAX_PAGENO = 100
_SENSITIVE_REDIRECT_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "x-api-key", "x-subscription-token", "x-goog-api-key", "cookie"}
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_CREDENTIAL_IN_URL_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s?#]+)@")
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"(?i)([?&](?:api_?key|key|access_?token|auth_?token|token|client_secret|secret|password|passwd|sig|signature|"
    r"x-amz-signature|x-amz-security-token|x-amz-credential|x-goog-signature)=)([^&#\s\"'<>]+)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?im)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token|apikey)\s+)([^\r\n\"',;}\]]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(bearer\s+)([^\s\"',;}\]]+)")
_API_KEY_HEADER_RE = re.compile(
    r"(?i)(\b(?:x-api-key|x-subscription-token|x-goog-api-key)[\"']?\s*[:=]\s*[\"']?)([^\r\n\"',;}\]]+)"
)
_ALIBABA_IMDS_V4 = ipaddress.IPv4Address("100.100.100.200")
DEFAULT_HEADERS = {
    "User-Agent": "SearXNG-Agent-Client/1.0",
    "Accept": "application/json",
}


def _is_loopback_host(host: str | None) -> bool:
    """Return True if *host* is a loopback hostname or loopback IP (including IPv4-mapped IPv6)."""
    if not host:
        return False
    clean = host.strip().lower().strip("[]")
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    if clean in _LOOPBACK_HOSTS or clean.rstrip(".") == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped is not None and mapped.is_loopback


def _normalize_bind_host(bind: str) -> str:
    """Normalize a bind address for use as the host part of a URL.

    IPv6 literals must be bracketed (RFC 3986); otherwise ``http://::1:8888``
    is unparseable and every client request fails. Wildcard binds
    (``0.0.0.0``/``::``) are not connectable addresses, so they map to
    loopback exactly like the existing IPv4 wildcard handling.
    """
    host = (bind or "").strip()
    while len(host) >= 2 and host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if not host or host in ("0.0.0.0", "::"):
        return "127.0.0.1"
    if host.count(":") == 1:
        name, port_part = host.rsplit(":", 1)
        if name and port_part.isascii() and port_part.isdigit():
            clean_name = name.strip()
            if clean_name == "0.0.0.0" or not clean_name:
                return "127.0.0.1"
            return clean_name
    if ":" in host:
        # RFC 6874: a zone identifier is percent-encoded inside the brackets.
        return "[" + host.replace("%", "%25") + "]"
    return host


def get_base_url() -> str:
    """Return the configured SearXNG base URL, stripped of trailing slashes."""
    custom_url = os.environ.get("SEARXNG_BASE_URL", "").strip()
    if custom_url:
        return custom_url.rstrip("/")

    port_raw = os.environ.get("SEARXNG_PORT", "").strip()
    bind_raw = os.environ.get("SEARXNG_BIND_ADDRESS", "").strip()
    if port_raw or bind_raw:
        port_num = 8888
        if port_raw and port_raw.isascii() and port_raw.isdigit():
            try:
                parsed_port = int(port_raw)
                if 1 <= parsed_port <= 65535:
                    port_num = parsed_port
            except ValueError, OverflowError:
                pass
        host = _normalize_bind_host(bind_raw)
        return f"http://{host}:{port_num}"

    return DEFAULT_BASE_URL.rstrip("/")


def _is_link_local_or_metadata_host(host: str) -> bool:
    """Return True if host literal is link-local / cloud metadata (keeps loopback allowed for local services)."""
    raw = (host or "").strip().strip("[]").lower()
    for dot in ("\u3002", "\uff0e", "\uff61"):
        raw = raw.replace(dot, ".")
    clean = raw.rstrip(".")
    if clean in ("metadata.google.internal", "metadata.goog", "metadata"):
        return True
    ip_str = clean.split("%", 1)[0] if "%" in clean else clean
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        # Handle obfuscated IPv4 literals (hex 0xa9fea9fe, octal, decimal, shorthand).
        if ip_str and all(ch in "0123456789abcdefx." for ch in ip_str):
            try:
                ip = ipaddress.IPv4Address(socket.inet_aton(ip_str))
            except OSError, ValueError:
                return False
        else:
            return False
    return _is_ip_link_local_or_metadata(ip)


def _is_v4_link_local_or_metadata(ip: ipaddress.IPv4Address) -> bool:
    return ip.is_link_local or ip == _ALIBABA_IMDS_V4


def _is_ip_link_local_or_metadata(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.version == 4 and _is_v4_link_local_or_metadata(ip):
        return True
    if ip.is_link_local:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _is_v4_link_local_or_metadata(mapped):
        return True
    s6to4 = getattr(ip, "sixtofour", None)
    if s6to4 is not None and _is_v4_link_local_or_metadata(s6to4):
        return True
    teredo = getattr(ip, "teredo", None)
    if teredo is not None and (_is_v4_link_local_or_metadata(teredo[0]) or _is_v4_link_local_or_metadata(teredo[1])):
        return True
    if ip.version == 6:
        ip_int = int(ip)
        # IPv4-compatible IPv6 ::/96 (e.g. ::a9fe:a9fe)
        if (ip_int >> 32) == 0 and _is_v4_link_local_or_metadata(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF)):
            return True
        # NAT64 Well-Known Prefix 64:ff9b::/96 (embedded IPv4 in low 32 bits)
        if (ip_int >> 32) == 0x0064FF9B0000000000000000 and _is_v4_link_local_or_metadata(
            ipaddress.IPv4Address(ip_int & 0xFFFFFFFF)
        ):
            return True
        # Local-use NAT64 prefix 64:ff9b:1::/48 (RFC 8215, e.g. 64:ff9b:1::a9fe:a9fe)
        if (ip_int >> 80) == 0x0064FF9B0001:
            return True
        if ip == ipaddress.IPv6Address("fd00:ec2::254"):
            return True
    return False


def _is_ip_non_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if _is_ip_link_local_or_metadata(ip):
        return True
    if ip.is_private or ip.is_loopback or ip.is_multicast or ip.is_reserved or ip.is_unspecified or not ip.is_global:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _is_ip_non_public(mapped):
        return True
    s6to4 = getattr(ip, "sixtofour", None)
    if s6to4 is not None and _is_ip_non_public(s6to4):
        return True
    teredo = getattr(ip, "teredo", None)
    if teredo is not None and (_is_ip_non_public(teredo[0]) or _is_ip_non_public(teredo[1])):
        return True
    if ip.version == 6:
        ip_int = int(ip)
        if (ip_int >> 32) in (0, 0x0064FF9B0000000000000000):
            return _is_ip_non_public(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF))
    return False


def _redirect_target_allowed(old_host: str | None, new_host: str) -> bool:
    """Validate redirect destination IP addresses via DNS, failing closed on error."""
    clean_new = (new_host or "").strip().strip("[]")
    if "%" in clean_new:
        clean_new = clean_new.split("%", 1)[0]
    old_is_loopback = _is_loopback_host(old_host)
    if old_is_loopback and _is_loopback_host(clean_new):
        return True

    def _ip_blocked(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return _is_ip_link_local_or_metadata(ip_obj) if old_is_loopback else _is_ip_non_public(ip_obj)

    try:
        lit_ip = ipaddress.ip_address(clean_new)
    except ValueError:
        lit_ip = None
    if lit_ip is not None:
        return not _ip_blocked(lit_ip)

    try:
        infos = socket.getaddrinfo(clean_new, None, type=socket.SOCK_STREAM)
    except OSError, ValueError:
        return False
    if not infos:
        return False
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            return False
        ip_raw = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(ip_raw)
        except ValueError:
            return False
        if _ip_blocked(resolved_ip):
            return False
    return True


def _origin_tuple(url: str) -> tuple[str, str, int | None] | None:
    try:
        parsed = urllib.parse.urlsplit(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        port = parsed.port
        if port is None:
            port = 443 if scheme == "https" else (80 if scheme == "http" else None)
        return scheme, host, port
    except ValueError:
        return None


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that blocks unsafe schemes/metadata, downgrades, DNS rebinding, and cross-origin secret leaks."""

    def __init__(self, *, allow_redirects: bool = True) -> None:
        super().__init__()
        self._allow_redirects = allow_redirects

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not self._allow_redirects:
            return None
        if not newurl or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" or ch.isspace() for ch in newurl):
            return None
        try:
            parsed_new = urllib.parse.urlsplit(newurl)
        except ValueError:
            return None
        if parsed_new.username is not None or parsed_new.password is not None or "@" in (parsed_new.netloc or ""):
            return None
        old_origin = _origin_tuple(req.full_url)
        new_origin = _origin_tuple(newurl)
        if new_origin is None or new_origin[0] not in ("http", "https"):
            return None
        if _is_link_local_or_metadata_host(new_origin[1]):
            return None
        # Refuse HTTPS -> HTTP downgrade
        if old_origin is not None and old_origin[0] == "https" and new_origin[0] == "http":
            return None
        # Block cross-origin POST/PUT/DELETE/PATCH 307/308 forwarding when body is present
        if (
            old_origin != new_origin
            and code in (307, 308)
            and req.get_method().upper() in ("POST", "PUT", "DELETE", "PATCH")
            and req.data is not None
        ):
            return None
        if not _redirect_target_allowed(old_origin[1] if old_origin is not None else None, new_origin[1]):
            return None
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        if old_origin != new_origin:
            for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_map.keys()):
                    if key.lower() in _SENSITIVE_REDIRECT_HEADERS:
                        hdr_map.pop(key, None)
        return new_req


def _safe_urlopen(req: urllib.request.Request, *, timeout: float, allow_redirects: bool = True) -> Any:
    """Open URL with SafeRedirectHandler preventing cross-origin secret leaks and unsafe redirects."""
    handlers: list[urllib.request.BaseHandler] = [SafeRedirectHandler(allow_redirects=allow_redirects)]
    origin = _origin_tuple(req.full_url)
    if origin is not None and _is_loopback_host(origin[1]):
        # Never route local loopback requests through ambient HTTP(S)_PROXY / Windows system proxy.
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    return opener.open(req, timeout=timeout)


def _strip_header_crlf(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").strip()


def is_api_key_auth_configured() -> bool:
    """Return True when SEARXNG_API_KEY or SEARXNG_API_KEYS env var is present and non-empty."""
    return bool(os.environ.get("SEARXNG_API_KEY") or os.environ.get("SEARXNG_API_KEYS"))


def get_configured_api_keys() -> list[str]:
    """Return configured API keys from SEARXNG_API_KEY / SEARXNG_API_KEYS (empty = unauthenticated)."""
    keys: list[str] = []
    for env_name in ("SEARXNG_API_KEY", "SEARXNG_API_KEYS"):
        raw = os.environ.get(env_name) or ""
        if raw.strip():
            for part in raw.split(","):
                k = _strip_header_crlf(part)
                if k and k not in keys:
                    keys.append(k)
    return keys


def _header_get_all_ci(headers: Any, name: str) -> list[str]:
    if not headers:
        return []
    target = name.lower()
    values: list[str] = []
    if hasattr(headers, "items"):
        for k, v in headers.items():
            if isinstance(k, str) and k.lower() == target and v is not None:
                values.append(str(v).strip())
        return values
    if hasattr(headers, "get_all"):
        raw_list = headers.get_all(name)
        if raw_list:
            return [str(v).strip() for v in raw_list if v is not None]
    val = headers.get(name) if hasattr(headers, "get") else None
    return [str(val).strip()] if val is not None else []


def _header_get_ci(headers: Any, name: str) -> str:
    vals = _header_get_all_ci(headers, name)
    return vals[0] if vals else ""


def verify_api_key(
    headers: Any,
    body: dict[str, Any] | None = None,
    args: Any = None,
    *,
    allow_query_param: bool = False,
) -> tuple[bool, str]:
    """Constant-time API key verification (zero transitive imports; fails closed on misconfig)."""
    _ = args  # Query-param API keys leak into logs/Referers; ignored unless explicitly opted in.
    configured = get_configured_api_keys()
    if not configured:
        if is_api_key_auth_configured():
            return False, "API key authentication is misconfigured (empty key value)."
        return True, ""

    candidate = ""
    auth_hdr = _header_get_ci(headers, "Authorization")
    if auth_hdr.lower().startswith("bearer "):
        candidate = auth_hdr[7:].strip()
    if not candidate:
        candidate = _header_get_ci(headers, "X-API-Key")
    if not candidate and isinstance(body, dict):
        raw_bk = body.get("api_key")
        if isinstance(raw_bk, str):
            candidate = raw_bk.strip()
    if not candidate and allow_query_param and args is not None and hasattr(args, "get"):
        raw_q = args.get("api_key")
        if isinstance(raw_q, str):
            candidate = raw_q.strip()

    if not candidate:
        return False, "Missing API key (set Authorization: Bearer <key> or X-API-Key)."

    try:
        cand_bytes = candidate.encode("utf-8")
    except UnicodeEncodeError:
        return False, "Invalid API key."

    matched = False
    for expected in configured:
        try:
            exp_bytes = expected.encode("utf-8")
        except UnicodeEncodeError:
            continue
        if hmac.compare_digest(cand_bytes, exp_bytes):
            matched = True
    return (True, "") if matched else (False, "Invalid API key.")


def extract_host_port(raw_host: str) -> tuple[str, int | None]:
    """Parse an HTTP Host header strictly into ``(lowercase_host, port_or_none)``."""
    h = (raw_host or "").strip().lower()
    if not h or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in h):
        return "", None
    if h.startswith("["):
        if "]" not in h:
            return "", None
        end = h.index("]")
        name = h[1:end]
        rest = h[end + 1 :]
        if ":" not in name:
            return "", None
        if not rest:
            return name, None
        if rest.startswith(":") and rest[1:].isascii() and rest[1:].isdigit():
            p = int(rest[1:])
            return (name, p) if 1 <= p <= 65535 else ("", None)
        return "", None
    if h.count(":") == 1:
        name, port_s = h.rsplit(":", 1)
        if name and port_s.isascii() and port_s.isdigit():
            p = int(port_s)
            return (name, p) if 1 <= p <= 65535 else ("", None)
        return "", None
    if ":" in h:
        # Reject unbracketed IPv6 literals or ambiguous multiple colons.
        return "", None
    return h, None


def validate_host_and_origin(
    headers: Any,
    *,
    bind_host: str | None = None,
    bind_port: int | None = None,
) -> tuple[int, str] | None:
    """Validate Host, Sec-Fetch-Site, and Origin headers consistently across HTTP/MCP servers."""
    configured_base = (os.environ.get("SEARXNG_BASE_URL") or "").strip()
    base_host = ""
    base_scheme = ""
    base_port: int | None = None
    if configured_base:
        with contextlib.suppress(ValueError):
            bp = urllib.parse.urlsplit(configured_base)
            base_host = (bp.hostname or "").lower().strip("[]")
            base_scheme = (bp.scheme or "").lower()
            base_port = (
                bp.port
                if bp.port is not None
                else (443 if base_scheme == "https" else (80 if base_scheme == "http" else None))
            )
    env_bind = (os.environ.get("SEARXNG_BIND_ADDRESS") or "").strip().lower()
    eff_bind_raw = (bind_host or env_bind).strip().lower()
    bind_name, _ = extract_host_port(eff_bind_raw)
    eff_bind = bind_name or eff_bind_raw.strip("[]")

    host_vals = _header_get_all_ci(headers, "Host")
    if not host_vals:
        return 403, "Forbidden: Missing Host header"
    if len(host_vals) > 1:
        return 400, "Bad Request: Duplicate Host header"
    host_hdr = host_vals[0]
    host_name, host_port = extract_host_port(host_hdr)
    trusted_hosts = set(_LOOPBACK_HOSTS)
    if base_host:
        trusted_hosts.add(base_host)
    if eff_bind and eff_bind not in ("0.0.0.0", "::"):
        trusted_hosts.add(eff_bind)
    if not host_name or host_name not in trusted_hosts:
        return 403, "Forbidden: Untrusted Host header"

    sfs_vals = _header_get_all_ci(headers, "Sec-Fetch-Site")
    if len(sfs_vals) > 1:
        return 403, "Forbidden: Duplicate Sec-Fetch-Site header"
    sec_fetch_site = sfs_vals[0].lower() if sfs_vals else ""
    if sec_fetch_site == "cross-site":
        return 403, "Forbidden: Cross-site request rejected"

    origin_vals = _header_get_all_ci(headers, "Origin")
    if len(origin_vals) > 1:
        return 403, "Forbidden: Duplicate Origin header"
    origin_hdr = origin_vals[0] if origin_vals else ""
    if origin_hdr:
        if origin_hdr.lower() == "null":
            return 403, "Forbidden: Null Origin rejected"
        try:
            o_parsed = urllib.parse.urlsplit(origin_hdr)
            o_scheme = (o_parsed.scheme or "").lower()
            o_host = (o_parsed.hostname or "").lower().strip("[]")
            raw_o_port = o_parsed.port
        except ValueError:
            return 403, "Forbidden: Malformed Origin header"
        if raw_o_port == 0:
            return 403, "Forbidden: Invalid Origin port"
        o_port = (
            raw_o_port
            if raw_o_port is not None
            else (443 if o_scheme == "https" else (80 if o_scheme == "http" else None))
        )
        if (
            o_scheme not in ("http", "https")
            or not o_host
            or "@" in (o_parsed.netloc or "")
            or o_parsed.username
            or o_parsed.password
            or o_parsed.path not in ("", "/")
            or o_parsed.query
            or o_parsed.fragment
        ):
            return 403, "Forbidden: Cross-origin request rejected"
        # Match Host header strictly (same host); avoid treating localhost and 127.0.0.1 as interchangeable origins.
        allowed_origin_hosts = {host_name}
        if base_host and base_host == host_name:
            allowed_origin_hosts.add(base_host)
        if o_host not in allowed_origin_hosts:
            return 403, "Forbidden: Cross-origin request rejected"
        if base_host and o_host == base_host and base_scheme in ("http", "https") and o_scheme != base_scheme:
            return 403, "Forbidden: Cross-origin scheme downgrade rejected"
        target_port = host_port if host_port is not None else (bind_port if bind_port is not None else base_port)
        if target_port is not None and o_port != target_port:
            return 403, "Forbidden: Cross-origin port rejected"

    return None


def _validate_base_url(base_url: str | None) -> str:
    """Validate and normalize SearXNG base URL (http/https, no userinfo/query/fragment/metadata)."""
    if base_url is None or base_url == "":
        raw = get_base_url()
    elif isinstance(base_url, str):
        raw = base_url.strip()
        if not raw:
            raise ValueError("Invalid base_url: whitespace-only URL is not allowed")
    else:
        raise ValueError("Invalid base_url: must be a string")

    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError(f"Invalid base_url (contains whitespace or control characters): {raw!r}")

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Invalid base_url (must use http or https with a valid host): {raw!r}")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise ValueError("Invalid base_url: embedded credentials are not allowed")
    if parsed.query or parsed.fragment:
        raise ValueError("Invalid base_url: query strings and fragments are not allowed")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid base_url port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Invalid base_url port: {port}")
    if _is_link_local_or_metadata_host(parsed.hostname):
        raise ValueError("Invalid base_url: link-local/metadata host is blocked")
    return raw.rstrip("/")


def _read_limited(resp: Any, max_bytes: int) -> bytes:
    """Read response body up to ``max_bytes``, raising ValueError if exceeded."""
    data = resp.read(max_bytes + 1)
    if not isinstance(data, (bytes, bytearray)):
        data = bytes(data)
    if len(data) > max_bytes:
        raise ValueError(f"Response exceeds {max_bytes} byte limit")
    return bytes(data)


def _coerce_timeout(raw: Any) -> float | None:
    """Return a usable positive finite timeout, or None when invalid."""
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except TypeError, ValueError, OverflowError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value


def sanitize_json_value(val: Any, _depth: int = 0) -> Any:
    """Replace non-finite floats and lone UTF-16 surrogates so JSON is always valid RFC 8259 / UTF-8."""
    if _depth > 64:
        return None
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, str):
        try:
            val.encode("utf-8")
            return val
        except UnicodeEncodeError:
            return val.encode("utf-8", errors="replace").decode("utf-8")
    if isinstance(val, dict):
        return {
            sanitize_json_value(k, _depth + 1) if isinstance(k, str) else k: sanitize_json_value(v, _depth + 1)
            for k, v in val.items()
        }
    if isinstance(val, (list, tuple)):
        return [sanitize_json_value(v, _depth + 1) for v in val]
    return val


def _build_api_headers(extra: dict[str, str] | None = None, *, target_url: str | None = None) -> dict[str, str]:
    """Build standard headers plus optional Bearer auth when ``SEARXNG_API_KEY(S)`` is set."""
    headers = dict(DEFAULT_HEADERS)
    if extra:
        headers.update(extra)
    configured_keys = get_configured_api_keys()
    api_key = configured_keys[0] if configured_keys else ""
    if api_key:
        send_auth = True
        if target_url:
            origin = _origin_tuple(target_url)
            if origin is not None and origin[0] == "http" and not _is_loopback_host(origin[1]):
                send_auth = False
                logger.warning(
                    "Refusing to send SEARXNG_API_KEY over plaintext http:// to non-loopback host '%s'.",
                    origin[1],
                )
        if send_auth:
            headers["Authorization"] = f"Bearer {api_key}"
    return headers


def dump_json_safe(data: Any, *, indent: int | None = None) -> str:
    """Serialize *data* to RFC 8259 JSON without NaN/Infinity literals."""
    return json.dumps(sanitize_json_value(data), ensure_ascii=False, indent=indent, allow_nan=False)


def _resolve_timeout(timeout: float | None) -> float:
    """Resolve an explicit timeout, then SEARXNG_TIMEOUT, then the default.

    Zero, negative, NaN and infinite values are rejected here because
    ``urlopen`` treats them as non-blocking or raises, which would turn every
    request into a failure instead of using a sane timeout.
    """
    explicit = _coerce_timeout(timeout)
    if explicit is not None:
        return explicit
    configured = _coerce_timeout(os.environ.get("SEARXNG_TIMEOUT", "").strip())
    return configured if configured is not None else DEFAULT_TIMEOUT


def _parse_retry_after_seconds(headers: Any) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date) into non-negative float."""
    if headers is None:
        return None
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    s = str(raw).strip()
    if s.isascii() and s.isdigit():
        if len(s) > 6:
            return 900.0
        return float(int(s))
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.UTC)
            return max(0.0, (dt - datetime.datetime.now(datetime.UTC)).total_seconds())
    except TypeError, ValueError, OverflowError:
        pass
    return None


def _urlopen_with_retry(
    req: urllib.request.Request,
    timeout: float,
    max_bytes: int,
    *,
    allow_redirects: bool = True,
    idempotent: bool = True,
    retry_codes: frozenset[int] | None = None,
) -> bytes:
    """Execute urllib request with bounded backoff retry on transient HTTP statuses."""
    eff_retry_codes = (
        retry_codes
        if retry_codes is not None
        else (_TRANSIENT_HTTP_CODES if idempotent else _NON_IDEMPOTENT_RETRY_CODES)
    )
    deadline = time.monotonic() + max(0.1, timeout)
    for attempt in range(_MAX_TRANSIENT_RETRIES + 1):
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError(f"Request timed out after {timeout}s")
        try:
            with _safe_urlopen(req, timeout=max(0.05, rem), allow_redirects=allow_redirects) as resp:
                return _read_limited(resp, max_bytes)
        except urllib.error.HTTPError as exc:
            if exc.code not in eff_retry_codes or attempt >= _MAX_TRANSIENT_RETRIES:
                raise
            rem_after = deadline - time.monotonic()
            ra = _parse_retry_after_seconds(exc.headers)
            if ra is not None and (ra > _MAX_RETRY_AFTER_SEC or ra > rem_after * 0.5):
                raise
            delay = ra if ra is not None else min(1.5, 0.3 * (2**attempt))
            delay += random.uniform(0.05, 0.25)
            if rem_after <= delay + 0.2:
                raise
            with contextlib.closing(exc):
                pass
            time.sleep(delay)
    raise RuntimeError("Unreachable retry loop termination")


def get_timeout() -> float:
    """Return the configured request timeout in seconds (invalid values ignored)."""
    return _resolve_timeout(None)


def _redact_url_userinfo_match(match: re.Match[str]) -> str:
    scheme = match.group(1)
    userinfo = match.group(2)
    return f"{scheme}***:***@" if ":" in userinfo else f"{scheme}***@"


def sanitize_error_text(exc: BaseException | str) -> str:
    """Redact credentials, tokens, and local paths from client-visible error messages."""
    text = str(exc)[:4096]
    text = _AUTH_HEADER_RE.sub(r"\1***", text)
    text = _BEARER_TOKEN_RE.sub(r"\1***", text)
    text = _API_KEY_HEADER_RE.sub(r"\1***", text)
    text = _CREDENTIAL_IN_URL_RE.sub(_redact_url_userinfo_match, text)
    text = _SENSITIVE_QUERY_PARAM_RE.sub(r"\1***", text)
    text = re.sub(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s\"'<>|]{2,}", "<path>", text)
    text = re.sub(r"(?<![A-Za-z0-9_/\-])/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+", "<path>", text)
    return re.sub(r"\s+", " ", text).strip()[:300]


def _make_offline_error_message(base_url: str, error_detail: str = "") -> str:
    """Format an actionable error message when SearXNG is unreachable."""
    msg = (
        f"SearXNG サーバー ({base_url}) に接続できませんでした。\n"
        "SearXNG が起動しているか確認してください。\n"
        "Windows の場合: プロジェクトディレクトリの 'SearXNG for Windows.bat' を実行してサーバーを起動してください。\n"
        f"(詳細: {error_detail})"
        if error_detail
        else f"SearXNG サーバー ({base_url}) に接続できませんでした。"
    )
    return msg


def check_health(base_url: str | None = None, timeout: float | None = None) -> tuple[bool, str]:
    """Check if the SearXNG server is responsive.

    Returns:
        tuple[bool, str]: (is_healthy, status_message)
    """
    try:
        target_base = _validate_base_url(base_url)
    except ValueError as e:
        return False, f"SearXNG URL エラー: {e}"

    t = _resolve_timeout(timeout)
    deadline = time.monotonic() + t
    health_url = f"{target_base}/healthz"

    try:
        req = urllib.request.Request(
            health_url,
            headers={"User-Agent": "SearXNG-Client/1.0"},
        )
        with _safe_urlopen(req, timeout=t) as resp:
            status = resp.status
            body = _read_limited(resp, _MAX_HEALTH_BYTES).decode("utf-8", errors="replace").strip()
            if status == 200 and body == "OK":
                return True, f"SearXNG サーバー稼働中 ({target_base}): OK"
            if 200 <= status < 300:
                return True, f"SearXNG サーバー応答あり ({target_base}, status: {status})"
            return False, f"SearXNG 異常ステータス ({target_base}, status: {status})"
    except urllib.error.HTTPError as e:
        with contextlib.closing(e):
            if e.code in (404, 405):
                # Older SearXNG setups without /healthz: try root URL only on 404/405
                try:
                    rem = max(0.1, deadline - time.monotonic())
                    root_req = urllib.request.Request(
                        target_base,
                        headers={"User-Agent": "SearXNG-Client/1.0"},
                    )
                    with _safe_urlopen(root_req, timeout=rem) as resp:
                        resp.read(1024)
                        if 200 <= resp.status < 300:
                            return True, f"SearXNG サーバー応答あり ({target_base}, status: {resp.status})"
                except urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError:
                    pass
            return False, f"SearXNG HTTP エラー: {e.code} ({e.reason})"
    except urllib.error.URLError as e:
        return False, _make_offline_error_message(target_base, sanitize_error_text(e.reason))
    except TimeoutError:
        return False, f"SearXNG サーバー ({target_base}) への接続がタイムアウトしました ({t}秒)"
    except (OSError, http.client.HTTPException, ValueError) as e:
        return False, f"SearXNG 接続エラー: {sanitize_error_text(e)}"


def search(
    query: str,
    count: int | str = 5,
    categories: str | None = "",
    engines: str | None = "",
    time_range: str | None = "",
    pageno: int | str = 1,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Execute a web search using SearXNG's `json_lite` format.

    Args:
        query: The search query string.
        count: Maximum number of results to return (1-50, default 5).
        categories: Optional comma-separated SearXNG categories (e.g. 'it,general').
        engines: Optional comma-separated search engine names (e.g. 'duckduckgo,bing').
        time_range: Optional time range filter ('day', 'week', 'month', 'year').
        pageno: Optional page number (1-based, default 1).
        base_url: Optional SearXNG base URL override.
        timeout: Optional request timeout in seconds.

    Returns:
        dict: Standardized dictionary containing 'query', 'results', and optional 'error'.
    """
    clean_query = query.strip() if isinstance(query, str) else ""
    if not clean_query:
        return {
            "query": "",
            "results": [],
            "error": "検索クエリが空です。検索したいキーワードを指定してください。",
        }

    try:
        target_base = _validate_base_url(base_url)
    except ValueError as e:
        return {"query": clean_query, "results": [], "error": f"SearXNG URL エラー: {e}"}

    t = _resolve_timeout(timeout)

    # Cap count within safe boundaries (1 to 50)
    try:
        count = 5 if isinstance(count, bool) else int(count)
    except ValueError, TypeError, OverflowError:
        count = 5
    count = max(1, min(count, 50))

    params: dict[str, str] = {
        "q": clean_query,
        "format": "json_lite",
    }
    cats_clean = (categories or "").strip()
    if cats_clean:
        params["categories"] = cats_clean
    engs_clean = (engines or "").strip()
    if engs_clean:
        params["engines"] = engs_clean
    tr_clean = (time_range or "").strip()
    if tr_clean:
        params["time_range"] = tr_clean

    try:
        page_val = 1 if isinstance(pageno, bool) else int(pageno)
    except ValueError, TypeError, OverflowError:
        page_val = 1
    page_val = max(1, min(page_val, _MAX_PAGENO))
    if page_val > 1:
        params["pageno"] = str(page_val)

    search_url = f"{target_base}/search?{urllib.parse.urlencode(params)}"

    try:
        req = urllib.request.Request(
            search_url,
            headers=_build_api_headers(target_url=search_url),
        )
        raw_bytes = _urlopen_with_retry(req, timeout=t, max_bytes=_MAX_RESPONSE_BYTES)
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))

        raw_results = data.get("results", []) if isinstance(data, dict) else []
        results = [r for r in raw_results if isinstance(r, dict)] if isinstance(raw_results, list) else []
        if count and len(results) > count:
            results = results[:count]

        answers_val = data.get("answers", []) if isinstance(data, dict) else []
        answers = answers_val if isinstance(answers_val, list) else []
        infoboxes_val = data.get("infoboxes", []) if isinstance(data, dict) else []
        infoboxes = infoboxes_val if isinstance(infoboxes_val, list) else []
        out_payload: dict[str, Any] = {
            "query": clean_query,
            "results": results,
            "answers": answers,
            "infoboxes": infoboxes,
        }
        unresp_val = data.get("unresponsive_engines") if isinstance(data, dict) else None
        if isinstance(unresp_val, list) and unresp_val:
            out_payload["unresponsive_engines"] = unresp_val
        return out_payload

    except urllib.error.HTTPError as e:
        with contextlib.closing(e):
            err_msg = f"SearXNG HTTP エラー: {e.code} ({e.reason})"
            try:
                err_body = _read_limited(e, _MAX_ERROR_BYTES).decode("utf-8", errors="replace")
                if "No query" in err_body:
                    err_msg = "検索クエリが認識されませんでした。"
            except OSError, UnicodeDecodeError, ValueError:
                pass
            return {"query": clean_query, "results": [], "error": err_msg}

    except urllib.error.URLError as e:
        return {
            "query": clean_query,
            "results": [],
            "error": _make_offline_error_message(target_base, sanitize_error_text(e.reason)),
        }

    except TimeoutError:
        return {
            "query": clean_query,
            "results": [],
            "error": f"SearXNG への検索リクエストがタイムアウトしました ({t}秒)",
        }

    except json.JSONDecodeError:
        return {
            "query": clean_query,
            "results": [],
            "error": "SearXNG からの応答を JSON として解析できませんでした。",
        }

    except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
        return {
            "query": clean_query,
            "results": [],
            "error": f"検索処理中にエラーが発生しました: {sanitize_error_text(e)}",
        }


def scrape(
    url: str,
    max_length: int | str = 4000,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Extract readable page text from a URL using SearXNG's `/scrape` endpoint.

    Args:
        url: The web page URL to scrape.
        max_length: Maximum length of extracted text before truncating (default 4000).
        base_url: Optional SearXNG base URL override.
        timeout: Optional request timeout in seconds.

    Returns:
        dict: Standardized dictionary containing 'url', 'content', and optional 'error'.
    """
    clean_url = url.strip() if isinstance(url, str) else ""
    if not clean_url:
        return {"url": "", "content": "", "error": "URL が指定されていません。"}

    try:
        try:
            from url_normalizer import is_safe_retrieval_url
        except ImportError:
            import sys

            sys_path = os.path.dirname(os.path.abspath(__file__))
            if sys_path not in sys.path:
                sys.path.insert(0, sys_path)
            from url_normalizer import is_safe_retrieval_url
    except ImportError:
        return {
            "url": clean_url,
            "content": "",
            "error": "スクレイピング拒否 (400): SSRF 検証モジュールを読み込めないため、安全のため実行を中止しました。",
        }

    try:
        url_is_safe = is_safe_retrieval_url(clean_url, resolve_dns=True)
    except Exception:  # noqa: BLE001 - fail closed: a broken validator must never allow a request
        url_is_safe = False
    if not url_is_safe:
        return {
            "url": clean_url,
            "content": "",
            "error_code": "blocked",
            "error": (
                f"スクレイピング拒否 (400): 対象 URL ({clean_url}) はプライベートネットワーク、"
                "ループバック、または許可されていないスキームのため安全機構 (SSRF対策) によりブロックされました。"
            ),
        }

    try:
        target_base = _validate_base_url(base_url)
    except ValueError as e:
        return {"url": clean_url, "content": "", "error": f"SearXNG URL エラー: {e}"}

    t = _resolve_timeout(timeout)
    try:
        max_length = 4000 if isinstance(max_length, bool) else int(max_length)
    except ValueError, TypeError, OverflowError:
        max_length = 4000
    if max_length <= 0:
        max_length = 4000
    max_length = min(max_length, 200_000)

    params = {"url": clean_url}
    scrape_url = f"{target_base}/scrape?{urllib.parse.urlencode(params)}"

    try:
        req = urllib.request.Request(
            scrape_url,
            headers=_build_api_headers(target_url=scrape_url),
        )
        raw_bytes = _urlopen_with_retry(req, timeout=t, max_bytes=_MAX_RESPONSE_BYTES)
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))

        if isinstance(data, dict) and data.get("error"):
            err_out: dict[str, Any] = {"url": clean_url, "content": "", "error": str(data["error"])}
            if data.get("error_code"):
                err_out["error_code"] = str(data["error_code"])
            return err_out

        raw_content = data.get("content", "") if isinstance(data, dict) else ""
        content = str(raw_content) if raw_content is not None else ""
        raw_html = str(data.get("raw_html") or "") if isinstance(data, dict) else ""
        original_length = len(content)
        is_truncated = False
        if max_length and len(content) > max_length:
            content = content[:max_length]
            is_truncated = True

        out_dict: dict[str, Any] = {
            "url": clean_url,
            "content": content,
            "is_truncated": is_truncated,
            "original_length": original_length,
        }
        if raw_html:
            out_dict["raw_html"] = raw_html
        return out_dict

    except urllib.error.HTTPError as e:
        with contextlib.closing(e):
            if e.code == 400:
                err_msg = f"スクレイピング拒否または不正リクエスト (400): {clean_url}"
                with contextlib.suppress(OSError, UnicodeDecodeError, ValueError):
                    err_body = _read_limited(e, _MAX_ERROR_BYTES).decode("utf-8", errors="replace")
                    if "ssrf" in err_body.lower() or "blocked" in err_body.lower():
                        err_msg = (
                            f"スクレイピング拒否 (400): 対象 URL ({clean_url}) はプライベートネットワーク、"
                            "ループバック、または許可されていないスキームのため安全機構 (SSRF対策) によりブロックされました。"
                        )
            elif e.code == 422:
                err_msg = f"本文抽出失敗 (422): {clean_url} から本文テキストを抽出できませんでした。"
            elif e.code == 504:
                err_msg = "スクレイピングタイムアウト (504): 対象サイトからの応答が得られませんでした。"
            else:
                err_msg = f"SearXNG スクレイピング HTTP エラー: {e.code} ({e.reason})"
            err_dict: dict[str, Any] = {"url": clean_url, "content": "", "error": err_msg}
            if e.code == 400:
                err_dict["error_code"] = "blocked"
            return err_dict

    except urllib.error.URLError as e:
        return {
            "url": clean_url,
            "content": "",
            "error": _make_offline_error_message(target_base, sanitize_error_text(e.reason)),
        }

    except TimeoutError:
        return {
            "url": clean_url,
            "content": "",
            "error": f"スクレイピングリクエストがタイムアウトしました ({t}秒)",
        }

    except json.JSONDecodeError:
        return {
            "url": clean_url,
            "content": "",
            "error": "SearXNG スクレイピング応答を JSON として解析できませんでした。",
        }

    except (OSError, http.client.HTTPException, ValueError, KeyError) as e:
        return {
            "url": clean_url,
            "content": "",
            "error": f"スクレイピング処理中にエラーが発生しました: {sanitize_error_text(e)}",
        }


def _escape_markdown_link(title: str, url: str) -> tuple[str, str]:
    """Escape brackets/backslashes in Markdown title and restrict URL scheme to http/https."""
    clean_title = re.sub(r"\s+", " ", (title or url or "")).strip()
    safe_title = clean_title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    raw_url = re.sub(r"[\x00-\x1f\x7f]+", "", (url or "").strip())
    if not raw_url:
        return safe_title, ""
    try:
        parsed = urllib.parse.urlsplit(raw_url)
    except ValueError:
        return safe_title, ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return safe_title, ""
    safe_url = re.sub(r"\s+", "%20", raw_url).replace("(", "%28").replace(")", "%29")
    return safe_title, safe_url


def _as_text(value: Any) -> str:
    """Coerce an untrusted JSON field to text without assuming its type."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def format_search_markdown(search_data: dict[str, Any]) -> str:
    """Format search results into clean, AI-friendly Markdown.

    Search payloads come from SearXNG's JSON API and are not schema-validated
    upstream: ``title`` may be null and ``results`` may be a non-list. Coerce
    at this boundary so one malformed hit cannot crash the CLI or MCP server.
    """
    error = search_data.get("error")
    if error:
        return f"### 検索エラー\n\n{_as_text(error)}"

    query = _as_text(search_data.get("query"))
    raw_results = search_data.get("results")
    results = [item for item in raw_results if isinstance(item, dict)] if isinstance(raw_results, list) else []
    raw_answers = search_data.get("answers")
    answers = raw_answers if isinstance(raw_answers, list) else []

    lines: list[str] = [f"## Web 検索結果: `{query}`\n"]

    for ans in answers:
        answer_text = _as_text(ans).strip()
        if answer_text:
            lines.append(f"> 💡 **直接回答**: {answer_text}\n")

    if not results:
        lines.append("該当する検索結果が見つかりませんでした。別のキーワードをお試しください。")
        return "\n".join(lines)

    lines.append(f"**取得件数:** {len(results)} 件\n")

    for i, item in enumerate(results, 1):
        title = _as_text(item.get("title")).strip() or "無題"
        url = _as_text(item.get("url")).strip()
        content = _as_text(item.get("content")).strip()
        source = _as_text(item.get("source")).strip()

        safe_title, safe_url = _escape_markdown_link(title, url)
        source_tag = f" `[{source}]`" if source else ""
        heading = (
            f"### {i}. [{safe_title}]({safe_url}){source_tag}" if safe_url else f"### {i}. {safe_title}{source_tag}"
        )
        lines.append(heading)
        if content:
            lines.append(f"{content}\n")
        else:
            lines.append("*(スニペットなし)*\n")

    return "\n".join(lines).strip()


def format_scrape_markdown(scrape_data: dict[str, Any]) -> str:
    """Format scraped content into clean, AI-friendly Markdown."""
    error = scrape_data.get("error")
    if error:
        return f"### 本文抽出エラー\n\n{error}"

    url = _as_text(scrape_data.get("url"))
    content = _as_text(scrape_data.get("content")).strip()
    is_truncated = bool(scrape_data.get("is_truncated", False))
    raw_orig_len = scrape_data.get("original_length")
    try:
        orig_len = int(raw_orig_len) if raw_orig_len is not None else len(content)
    except TypeError, ValueError, OverflowError:
        orig_len = len(content)

    lines: list[str] = [f"## 抽出本文: {url}\n"]

    if not content:
        lines.append("抽出可能な本文が見つかりませんでした。")
        return "\n".join(lines)

    if is_truncated:
        lines.append(
            f"> ⚠️ *コンテキスト長制限のため、先頭 {len(content)} 文字を表示しています (全 {orig_len} 文字)。*\n"
        )

    lines.append(content)
    return "\n".join(lines).strip()


def _load_tool_module(module_name: str) -> Any:
    """Import and return a sibling tools module safely regardless of working directory."""
    try:
        return __import__(module_name)
    except ImportError:
        import sys

        sys_path = os.path.dirname(os.path.abspath(__file__))
        if sys_path not in sys.path:
            sys.path.insert(0, sys_path)
        return __import__(module_name)


def _load_agentic_search() -> Any:
    """Import and return the agentic_search module safely regardless of working directory."""
    return _load_tool_module("agentic_search")


def unified_search(
    query: str,
    mode: str = "auto",
    search_depth: str = "advanced",
    max_results: int = 5,
    include_highlights: bool = True,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    categories: str = "",
    engines: str = "",
    time_range: str = "",
    focus_query: str = "",
    max_tokens: int = 3000,
    max_scrape_length: int = 8000,
    pageno: int = 1,
    base_url: str | None = None,
    timeout: float | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute unified search or URL scraping (`auto`, `deep`, `fast`, or `scrape`).

    Automatically detects if `query` is a URL and extracts its content + BM25 highlights,
    or runs either fast (`json_lite`) or deep (parallel scrape + BM25) meta-search.
    """
    agentic_mod = _load_agentic_search()
    return agentic_mod.execute_unified_search(
        query=query,
        search_func=search,
        scrape_func=scrape,
        mode=mode,
        search_depth=search_depth,
        max_results=max_results,
        include_highlights=include_highlights,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        categories=categories,
        engines=engines,
        time_range=time_range,
        focus_query=focus_query,
        max_tokens=max_tokens,
        max_scrape_length=max_scrape_length,
        pageno=pageno,
        base_url=base_url,
        timeout=timeout,
        **kwargs,
    )


def search_deep(
    query: str,
    search_depth: str = "advanced",
    max_results: int = 5,
    include_highlights: bool = True,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    categories: str = "",
    engines: str = "",
    time_range: str = "",
    focus_query: str = "",
    max_tokens: int = 3000,
    max_scrape_length: int = 8000,
    pageno: int = 1,
    base_url: str | None = None,
    timeout: float | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute deep, agentic search with speculative page fetching and BM25 highlights.

    Args:
        query: Search query or research topic.
        search_depth: 'basic'/'fast' (snippets only), 'advanced' (speculative scrape + highlights),
                      or 'code' (prioritize technical docs and code repositories).
        max_results: Number of top results to return (default 5, min 1, max 50).
        include_highlights: Whether to extract relevant passage highlights (default True).
        include_domains: Optional list of domains to restrict search to.
        exclude_domains: Optional list of domains to exclude.
        categories: Optional category filter (e.g. 'it', 'general').
        engines: Optional engine filter (e.g. 'bing,duckduckgo').
        time_range: Optional time range ('day', 'week', 'month', 'year').
        focus_query: Optional keywords for highlight extraction.
        max_tokens: Maximum tokens for packed context (default 3000).
        max_scrape_length: Maximum characters to scrape per page.
        pageno: Page number (default 1).
        base_url: Optional SearXNG base URL override.
        timeout: Optional request timeout in seconds.

    Returns:
        dict: Standardized deep search result dictionary with markdown representation.
    """
    agentic_mod = _load_agentic_search()
    return agentic_mod.execute_deep_search(
        query=query,
        search_func=search,
        scrape_func=scrape,
        search_depth=search_depth,
        max_results=max_results,
        include_highlights=include_highlights,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        categories=categories,
        engines=engines,
        time_range=time_range,
        focus_query=focus_query,
        max_tokens=max_tokens,
        max_scrape_length=max_scrape_length,
        pageno=pageno,
        base_url=base_url,
        timeout=timeout,
        **kwargs,
    )


def retrieval_search(
    query: str,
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
    include_answer: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """Execute high-quality retrieval pipeline returning structured GenAI schema dict.

    Args:
        query: Search keywords or research question.
        mode: Search mode: 'fast' (no scrape), 'balanced' (top pages scraped + passages), 'deep' (full deep search).
        count: Number of top results to return (default 5).
        categories: Optional category filter (e.g. 'it', 'general').
        engines: Optional engine filter (e.g. 'bing,duckduckgo').
        time_range: Optional time range ('day', 'week', 'month', 'year').
        include_domains: Optional list of domains to restrict to.
        exclude_domains: Optional list of domains to exclude.
        pageno: Optional page number (default 1).
        base_url: Optional base URL override.
        timeout: Optional request timeout in seconds.
        include_answer: Synthesize a cited answer directly from retrieved results when True.

    Returns:
        dict: Conforming to schema_version 1.0 with attached 'markdown'.
    """
    t0 = time.monotonic()
    eff_timeout = _resolve_timeout(timeout)
    agentic_mod = _load_agentic_search()
    resp = agentic_mod.execute_retrieval_search(
        query=query,
        search_func=search,
        scrape_func=scrape,
        mode=mode,
        count=count,
        categories=categories,
        engines=engines,
        time_range=time_range,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        pageno=pageno,
        base_url=base_url,
        timeout=timeout,
        **kwargs,
    )
    data = resp.to_dict()
    data["markdown"] = resp.to_markdown()
    if include_answer and resp.results:
        llm_mod = _load_tool_module("llm_layer")
        rem_timeout = eff_timeout - (time.monotonic() - t0)
        synth = llm_mod.OptionalLLMLayer().synthesize_answer(query, resp.results, depth="basic", timeout=rem_timeout)
        if synth.get("answer"):
            data["answer"] = synth["answer"]
            data["answer_mode"] = synth.get("answer_mode", "extractive")
            data["citations"] = synth.get("citations", [])
        else:
            # Explicit sentinel so callers (e.g. MCP web_search) do not re-synthesize
            # over prompt-injection-flagged results that were intentionally excluded.
            data["answer_mode"] = synth.get("answer_mode") or "blocked"
    if not resp.results and resp.warnings:
        data["error"] = "; ".join(resp.warnings)
    return data


def format_deep_search_markdown(deep_data: dict[str, Any]) -> str:
    """Format deep search results into high-density Markdown for AI agents."""
    error = deep_data.get("error")
    if error:
        return f"### ディープ検索エラー\n\n{error}"

    # Return packed markdown if already computed by agentic_search
    md = deep_data.get("markdown")
    if md:
        return _as_text(md)

    # Fallback to standard search markdown
    return format_search_markdown(deep_data)


def format_markdown(data: dict[str, Any]) -> str:
    """Unified Markdown formatter handling `retrieval`, `deep`, `fast` (`json_lite`), and `scrape` results."""
    # Check if this is a structured retrieval schema response
    if "schema_version" in data and "results" in data:
        md = data.get("markdown")
        if md:
            return str(md)

    mode = str(data.get("mode", "")).lower()
    if mode == "scrape" or ("url" in data and "results" not in data):
        md = data.get("markdown")
        if md and not data.get("error"):
            return str(md)
        return format_scrape_markdown(data)

    md = data.get("markdown")
    if md and not data.get("error"):
        return str(md)

    if mode in ("deep", "balanced"):
        return format_deep_search_markdown(data)

    return format_search_markdown(data)


def _post_local_json(
    endpoint_path: str,
    payload: dict[str, Any],
    *,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """POST JSON to a configured SearXNG GenAI endpoint (blocks redirects and metadata hosts)."""
    try:
        target_base = _validate_base_url(base_url)
    except ValueError as exc:
        return {"error": f"SearXNG URL エラー: {exc}"}

    t = _resolve_timeout(timeout)
    url = f"{target_base}{endpoint_path}"
    headers = _build_api_headers({"Content-Type": "application/json"}, target_url=url)

    # dump_json_safe() also replaces NaN/Infinity so this client can never put an
    # RFC 8259-invalid body on the wire, matching what it accepts from the server.
    body = dump_json_safe(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        raw_bytes = _urlopen_with_retry(req, t, _MAX_RESPONSE_BYTES, allow_redirects=False, idempotent=False)
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            return {"results": data}
        return {"error": "Invalid JSON response from server", "results": []}
    except urllib.error.HTTPError as e:
        with contextlib.closing(e):
            err_msg = f"HTTP エラー {e.code}: {e.reason}"
            with contextlib.suppress(OSError, http.client.HTTPException, json.JSONDecodeError, ValueError):
                err_body = _read_limited(e, _MAX_ERROR_BYTES).decode("utf-8", errors="replace")
                parsed_err = json.loads(err_body)
                if isinstance(parsed_err, dict) and parsed_err.get("error"):
                    err_msg = f"{err_msg} - {sanitize_error_text(parsed_err['error'])[:300]}"
            return {"error": err_msg}
    except urllib.error.URLError as e:
        return {"error": _make_offline_error_message(target_base, sanitize_error_text(e.reason))}
    except TimeoutError:
        return {"error": f"リクエストがタイムアウトしました ({t}秒)"}
    except (OSError, http.client.HTTPException, json.JSONDecodeError, ValueError) as e:
        return {"error": f"通信/解析エラー: {sanitize_error_text(e)}"}


def extract_urls(
    urls: list[str] | str,
    *,
    output_format: str = "markdown",
    query: str = "",
    chunks_per_source: int = 3,
    include_images: bool = False,
    max_length: int | str | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Extract clean Markdown/text from one or more URLs via ``/tavily/extract``."""
    if isinstance(urls, str):
        raw_list = re.split(r",\s*(?=https?://)", urls.strip(), flags=re.IGNORECASE) if urls.strip() else []
    elif isinstance(urls, (list, tuple, set)):
        raw_list = list(urls)
    else:
        return {"results": [], "failed_results": [], "error": "Invalid urls parameter: expected string or list"}
    clean_urls = [cleaned for u in raw_list if isinstance(u, str) and (cleaned := u.strip())]
    if not clean_urls:
        return {"results": [], "failed_results": [], "error": "No URLs provided"}
    payload: dict[str, Any] = {
        "urls": clean_urls,
        "format": output_format,
        "chunks_per_source": chunks_per_source,
        "include_images": include_images,
    }
    if max_length is not None and not isinstance(max_length, bool):
        try:
            coerced_ml = int(max_length)
        except ValueError, TypeError, OverflowError:
            coerced_ml = 0
        if coerced_ml > 0:
            payload["max_length"] = min(coerced_ml, 50_000)
    clean_query = query.strip() if isinstance(query, str) else ""
    if clean_query:
        payload["query"] = clean_query
    return _post_local_json("/tavily/extract", payload, base_url=base_url, timeout=timeout)


def crawl_url(
    url: str,
    *,
    instructions: str = "",
    max_depth: int = 1,
    max_breadth: int = 15,
    limit: int = 10,
    select_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
    allow_external: bool = False,
    output_format: str = "markdown",
    chunks_per_source: int = 3,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Crawl a site bounded by depth and limit via ``/tavily/crawl``."""
    payload: dict[str, Any] = {
        "url": url,
        "instructions": instructions,
        "max_depth": max_depth,
        "max_breadth": max_breadth,
        "limit": limit,
        "allow_external": allow_external,
        "format": output_format,
        "chunks_per_source": chunks_per_source,
    }
    if select_paths:
        payload["select_paths"] = select_paths
    if exclude_paths:
        payload["exclude_paths"] = exclude_paths
    return _post_local_json("/tavily/crawl", payload, base_url=base_url, timeout=timeout)


def map_url(
    url: str,
    *,
    instructions: str = "",
    max_depth: int = 1,
    max_breadth: int = 20,
    limit: int = 50,
    select_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None,
    allow_external: bool = False,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Map discovered URLs on a site via ``/tavily/map``."""
    payload: dict[str, Any] = {
        "url": url,
        "instructions": instructions,
        "max_depth": max_depth,
        "max_breadth": max_breadth,
        "limit": limit,
        "allow_external": allow_external,
    }
    if select_paths:
        payload["select_paths"] = select_paths
    if exclude_paths:
        payload["exclude_paths"] = exclude_paths
    return _post_local_json("/tavily/map", payload, base_url=base_url, timeout=timeout)


def find_similar_urls(
    url: str,
    *,
    num_results: int = 10,
    exclude_source_domain: bool = True,
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    category: str = "",
    contents: dict[str, Any] | bool | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Find web pages semantically similar to ``url`` via ``/exa/findSimilar``."""
    payload: dict[str, Any] = {
        "url": url,
        "numResults": num_results,
        "excludeSourceDomain": exclude_source_domain,
    }
    if include_domains:
        payload["includeDomains"] = include_domains
    if exclude_domains:
        payload["excludeDomains"] = exclude_domains
    if category:
        payload["category"] = category
    if contents is not None:
        payload["contents"] = contents
    return _post_local_json("/exa/findSimilar", payload, base_url=base_url, timeout=timeout)


def answer_query(
    query: str,
    *,
    mode: str = "balanced",
    num_results: int = 6,
    include_text: bool = False,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Synthesize a citation-grounded answer via ``/api/answer``."""
    return _post_local_json(
        "/api/answer",
        {"query": query, "mode": mode, "numResults": num_results, "text": include_text},
        base_url=base_url,
        timeout=timeout,
    )


def research_query(
    query: str,
    *,
    max_rounds: int = 2,
    max_results: int = 8,
    mode: str = "deep",
    categories: str = "",
    category: str = "",
    topic: str = "",
    engines: str = "",
    time_range: str = "",
    include_domains: list[str] | None = None,
    exclude_domains: list[str] | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Run multi-round iterative research via ``/api/research``."""
    payload: dict[str, Any] = {"query": query, "max_rounds": max_rounds, "max_results": max_results, "mode": mode}
    if categories:
        payload["categories"] = categories
    if category:
        payload["category"] = category
    if topic:
        payload["topic"] = topic
    if engines:
        payload["engines"] = engines
    if time_range:
        payload["time_range"] = time_range
    if include_domains:
        payload["include_domains"] = include_domains
    if exclude_domains:
        payload["exclude_domains"] = exclude_domains
    if start_date:
        payload["start_date"] = start_date
    if end_date:
        payload["end_date"] = end_date
    # The server's run_research() default budget is 25s, so the default client
    # timeout must exceed it; a valid explicit caller timeout is still honoured.
    explicit_timeout = _coerce_timeout(timeout)
    if explicit_timeout is not None:
        payload["timeout"] = max(1.0, min(explicit_timeout, 120.0))
    eff_timeout = explicit_timeout if explicit_timeout is not None else max(_resolve_timeout(None), 30.0)
    return _post_local_json(
        "/api/research",
        payload,
        base_url=base_url,
        timeout=eff_timeout,
    )
