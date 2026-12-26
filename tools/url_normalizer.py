#!/usr/bin/env python3
"""URL Normalizer for SearXNG Retrieval Pipeline.

Provides deterministic, security-aware URL normalization for search result deduplication,
canonicalization, and citation formatting.
"""

from __future__ import annotations

import functools
import ipaddress
import re
import socket
import unicodedata
import urllib.parse
from typing import ClassVar

# Unicode full stops that UTS-46 maps to U+002E. A host registered under both
# spellings would otherwise defeat domain filters, source classification and
# same-domain deduplication.
_HOST_DOT_TRANSLATION: dict[int, str] = {0x3002: ".", 0xFF0E: ".", 0xFF61: "."}


def _normalize_host_spelling(host: str) -> str:
    """Fold Unicode full stops and strip the DNS root dot from a hostname."""
    return host.translate(_HOST_DOT_TRANSLATION).rstrip(".")


def _encode_idna_host(host: str) -> str:
    """Lowercase a host and encode non-ASCII DNS labels to ASCII Punycode (UTS-46)."""
    clean = _normalize_host_spelling(host).lower()
    if not clean or ":" in clean or clean.isascii():
        return clean
    try:
        import idna

        return idna.encode(clean, uts46=True).decode("ascii").lower()
    except ImportError, UnicodeError, ValueError:
        try:
            return clean.encode("idna").decode("ascii").lower()
        except UnicodeError, ValueError:
            return clean


def _normalize_domain_token(raw: str) -> str:
    """Extract canonical domain/host from a single domain filter token or URL."""
    cleaned = raw.strip().strip("\"'").translate(_HOST_DOT_TRANSLATION).strip()
    if not cleaned:
        return ""
    candidate = cleaned if ("://" in cleaned or cleaned.startswith("//")) else f"http://{cleaned}"
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return ""
    host = (parsed.hostname or "").strip().strip("[]").strip(".")
    if not host or any(c.isspace() for c in host):
        return ""
    encoded = _encode_idna_host(host).strip(".")
    return encoded.removeprefix("www.").strip(".")


class URLNormalizer:
    """Normalizes web URLs for deduplication, clustering, and clean citations."""

    # Known analytics and advertising tracking query parameters
    TRACKING_PARAMS: ClassVar[set[str]] = {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "utm_reader",
        "utm_referrer",
        "utm_source_platform",
        "utm_creative_format",
        "utm_marketing_tactic",
        "fbclid",
        "gclid",
        "gclsrc",
        "dclid",
        "msclkid",
        "mc_eid",
        "yclid",
        "_ga",
        "_gl",
        "_hsenc",
        "_hsmi",
        "igshid",
        "srsltid",
        "zanpid",
        "ig_rid",
        "ref_src",
        "ref_url",
        "spm",
        "trk",
        "sc_cid",
    }

    # Query parameters that indicate a cryptographically signed or tokenized URL.
    # When present, query parameters must NEVER be stripped, or the URL will break.
    SIGNED_URL_INDICATORS: ClassVar[set[str]] = {
        "x-amz-signature",
        "x-amz-credential",
        "signature",
        "sig",
        "x-goog-signature",
        "x-goog-credential",
        "token",
        "authtoken",
    }

    # Default ports for standard schemes
    DEFAULT_PORTS: ClassVar[dict[str, int]] = {
        "http": 80,
        "https": 443,
        "ftp": 21,
    }

    UNRESERVED_PAT: ClassVar[re.Pattern[str]] = re.compile(r"%([0-9a-fA-F]{2})")

    @classmethod
    def is_signed_url(cls, query_params: dict[str, list[str]]) -> bool:
        """Check if any query parameter looks like a cryptographic signature or token."""
        lower_keys = {key.lower() for key in query_params}
        if lower_keys & cls.SIGNED_URL_INDICATORS:
            return True
        # Recognize Azure SAS multi-parameter signatures when paired with version `sv`
        return "sv" in lower_keys and bool(lower_keys & {"se", "sp", "sr", "st"})

    @classmethod
    def _unquote_unreserved(cls, match: re.Match) -> str:
        """Unquote percent-encoded bytes that represent RFC 3986 unreserved characters."""
        code = int(match.group(1), 16)
        # Unreserved characters: A-Z (65-90), a-z (97-122), 0-9 (48-57), -, ., _, ~
        if (
            (65 <= code <= 90)
            or (97 <= code <= 122)
            or (48 <= code <= 57)
            or code in (45, 46, 95, 126)  # '-', '.', '_', '~'
        ):
            return chr(code)
        # Otherwise normalize to uppercase percent encoding
        return f"%{code:02X}"

    @classmethod
    def normalize_percent_encoding(cls, path_or_query: str) -> str:
        """Normalize percent encodings: unescape unreserved characters and uppercase hex."""
        if "%" not in path_or_query:
            return path_or_query
        return cls.UNRESERVED_PAT.sub(cls._unquote_unreserved, path_or_query)

    @classmethod
    def normalize_host(cls, host: str | None, scheme: str) -> str:
        """Normalize host: lowercase, IDN punycode decode/encode safely, remove default port."""
        if not host:
            return ""

        raw = host.strip()
        if not raw:
            return ""

        _userinfo, _at_sep, hostport = raw.rpartition("@")
        h = hostport.strip()
        if not h:
            return raw

        # Handle bracketed IPv6 host like [::1]:8080
        port_suffix = ""
        if h.startswith("["):
            bracket_end = h.find("]")
            if bracket_end != -1:
                ip6_part = h[: bracket_end + 1]
                port_part = h[bracket_end + 1 :]
                if port_part:
                    if port_part.startswith(":"):
                        port_str = port_part[1:]
                        if port_str.isascii() and port_str.isdigit():
                            try:
                                p = int(port_str)
                                if p != cls.DEFAULT_PORTS.get(scheme.lower()):
                                    port_suffix = f":{p}"
                            except ValueError:
                                port_suffix = port_part
                        else:
                            port_suffix = port_part
                    else:
                        port_suffix = port_part
                norm_hostport = f"{ip6_part.lower()}{port_suffix}"
                return norm_hostport

        # Standard IPv4 or hostname with optional port
        if h.count(":") == 1:
            parts = h.split(":", 1)
            h_part = parts[0]
            if parts[1].isascii() and parts[1].isdigit():
                try:
                    p = int(parts[1])
                    if p != cls.DEFAULT_PORTS.get(scheme.lower()):
                        port_suffix = f":{p}"
                except ValueError:
                    port_suffix = f":{parts[1]}"
            else:
                port_suffix = f":{parts[1]}"
        else:
            h_part = h

        h_clean = _encode_idna_host(h_part)

        norm_hostport = f"{h_clean}{port_suffix}"
        return norm_hostport

    @classmethod
    def normalize_url(
        cls,
        url: str,
        strip_tracking: bool = True,
        remove_fragment: bool = True,
        sort_params: bool = True,
    ) -> str:
        """Deterministically normalize URL string.

        Args:
            url: The input URL.
            strip_tracking: Whether to strip analytics/tracking query params (unless signed).
            remove_fragment: Whether to strip #fragment.
            sort_params: Whether to sort query parameters alphabetically.

        Returns:
            Normalized URL string. URLs carrying a recognised signature are
            returned verbatim (only control characters and, when requested,
            the fragment are removed) because re-encoding invalidates them.
        """
        if not url or not isinstance(url, str):
            return ""
        raw = url.strip()
        if not raw:
            return ""

        # Remove ASCII control characters
        raw = _CONTROL_CHARS_PATTERN.sub("", raw)
        if not raw:
            return ""

        try:
            parsed = urllib.parse.urlsplit(raw)
        except ValueError:
            return raw

        if not parsed.scheme and not parsed.netloc:
            return raw

        # URLs carrying userinfo are rejected by the SSRF validator; never
        # canonicalise or emit embedded credentials in citations/dedup keys.
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            return ""

        parsed_params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True) if parsed.query else {}

        # Signed URLs (S3/GCS/Azure SAS, ...) are opaque: the signature covers the
        # exact path and query encoding, so any canonicalisation (trailing-slash
        # removal, percent-encoding changes, parameter sorting, scheme casing)
        # invalidates it. Preserve the original string and only honour the
        # fragment preference.
        if parsed_params and cls.is_signed_url(parsed_params):
            if remove_fragment:
                return raw.split("#", 1)[0]
            return raw

        scheme = (parsed.scheme or "http").lower()
        netloc = cls.normalize_host(parsed.netloc, scheme)

        # Normalize path (preserve embedded URL scheme separators like web.archive.org/.../https://...)
        raw_path = parsed.path or "/"
        path = re.sub(r"(?<!:)/{2,}", "/", raw_path)
        path = cls.normalize_percent_encoding(path)

        # Remove trailing slash unless it is root '/' or indicates a directory
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")

        cleaned_params: list[tuple[str, str]] = []
        for k, val_list in parsed_params.items():
            if strip_tracking and k.strip().lower() in cls.TRACKING_PARAMS:
                continue
            for v in val_list:
                cleaned_params.append((k, v))

        if sort_params:
            cleaned_params.sort(key=lambda x: (x[0], x[1]))

        new_query = urllib.parse.urlencode(cleaned_params, doseq=True)
        new_query = cls.normalize_percent_encoding(new_query)

        fragment = "" if remove_fragment else (parsed.fragment or "")

        return urllib.parse.urlunsplit((scheme, netloc, path, new_query, fragment))

    @classmethod
    def get_dedup_key(cls, url: str) -> str:
        """Generate canonical key for deduplication comparison (ignores scheme and www prefix)."""
        norm = cls.normalize_url(url, strip_tracking=True, remove_fragment=True, sort_params=True)
        try:
            parsed = urllib.parse.urlsplit(norm)
            if not parsed.netloc:
                return ""
            _, _, hostport = parsed.netloc.rpartition("@")
            netloc = hostport.lower().removeprefix("www.")
            if netloc.endswith(":80") and parsed.scheme == "http":
                netloc = netloc[:-3]
            elif netloc.endswith(":443") and parsed.scheme == "https":
                netloc = netloc[:-4]
            path = parsed.path.rstrip("/")
            query = f"?{parsed.query}" if parsed.query else ""
            return f"{netloc}{path}{query}" if netloc else ""
        except ValueError:
            return ""

    @classmethod
    def extract_domain(cls, url: str) -> str:
        """Extract lowercase domain/netloc without www. prefix or root dot.

        Uses the same host spelling rules as :meth:`normalize_host` so that a
        ``site:`` filter, source classification and same-domain deduplication
        agree on FQDN-style (``example.com.``) and full-width hosts.
        """
        try:
            if not url or not isinstance(url, str):
                return ""
            raw = url.strip()
            if not raw:
                return ""
            raw = raw.translate(_HOST_DOT_TRANSLATION)
            if "://" not in raw and not raw.startswith("//"):
                first_part = raw.split("/", 1)[0]
                if "." in first_part and not any(c.isspace() for c in first_part):
                    raw = f"http://{raw}"
            parsed = urllib.parse.urlsplit(raw)
            host = (parsed.hostname or "").strip().strip("[]").strip(".")
            if not host or any(c.isspace() for c in host):
                return ""
            netloc = _encode_idna_host(host).strip(".")
            return netloc.removeprefix("www.").strip(".")
        except ValueError:
            return ""


@functools.lru_cache(maxsize=2048)
def normalize_url(url: str, strip_tracking: bool = True) -> str:
    """Convenience wrapper for URL normalizer."""
    return URLNormalizer.normalize_url(url, strip_tracking=strip_tracking)


@functools.lru_cache(maxsize=2048)
def get_dedup_key(url: str) -> str:
    """Convenience wrapper for dedup key extraction."""
    return URLNormalizer.get_dedup_key(url)


@functools.lru_cache(maxsize=2048)
def extract_domain(url: str) -> str:
    """Convenience wrapper for domain extraction."""
    return URLNormalizer.extract_domain(url)


def normalize_domain_list(
    value: str | list[str] | tuple[str, ...] | set[str] | None,
) -> list[str]:
    """Normalize a domain filter from a single string or an iterable.

    Accepts a comma-separated string, a list/tuple/set of strings, or ``None``.
    Entries may be full URLs; scheme, path, port, ``www.`` and surrounding
    dots/quotes are removed. Order is preserved and duplicates are dropped.
    """
    if not value:
        return []
    if isinstance(value, str):
        raw_items: list[str] = value.split(",")
    elif isinstance(value, (list, tuple, set)):
        raw_items = []
        for item in value:
            if isinstance(item, str) and item:
                raw_items.extend(item.split(","))
    else:
        return []

    cleaned: list[str] = []
    for item in raw_items:
        dom = _normalize_domain_token(item)
        if dom and dom not in cleaned:
            cleaned.append(dom)
    return cleaned


_CONTROL_CHARS_PATTERN: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f]")

# URLs must percent-encode whitespace. Both the SSRF validator and the scraping
# transport use this single rule so a URL cannot be "safe" for one and invalid
# for the other.
FORBIDDEN_URL_CHARS_PATTERN: re.Pattern[str] = re.compile(
    r"[\x00-\x20\x7f\u0085\u00a0\u1680\u2000-\u200f\u2028-\u202f\u205f\u3000\ufeff]"
)
_FORBIDDEN_FULLWIDTH_URL_CHARS: frozenset[str] = frozenset({"\uff3c", "\uff0f", "\uff20", "\uff1a"})


def contains_forbidden_url_chars(value: str) -> bool:
    """Return True when a URL contains raw/Unicode whitespace, control chars, or fullwidth delimiters."""
    if not value:
        return False
    if FORBIDDEN_URL_CHARS_PATTERN.search(value):
        return True
    return any(
        ch.isspace() or ch in _FORBIDDEN_FULLWIDTH_URL_CHARS or unicodedata.category(ch).startswith("C") for ch in value
    )


def split_url_argument(value: str) -> list[str]:
    """Split a comma-separated URL string without breaking a comma inside a URL.

    Clients send either one URL or several comma-separated URLs as a single
    string. Splitting on every comma truncates legitimate URLs whose path or
    query contains one (``https://host/a,b``), so only split before a part
    that starts a new http(s) URL.
    """
    text = (value or "").strip()
    if not text:
        return []
    return [part.strip() for part in re.split(r",\s*(?=https?://)", text, flags=re.IGNORECASE) if part.strip()]


RESERVED_TLDS: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
    ".invalid",
    ".test",
    ".example",
    ".onion",
    ".corp",
    ".home",
    ".localdomain",
    ".intranet",
    ".private",
    ".arpa",
)

KNOWN_LOOPBACK_DOMAINS: tuple[str, ...] = (
    "localtest.me",
    "lvh.me",
    "vcap.me",
    "lacolhost.com",
    "localh4.st",
    "traefik.me",
)

WILDCARD_DNS_DOMAINS: tuple[str, ...] = (
    ".nip.io",
    ".sslip.io",
    ".xip.io",
)

_WILDCARD_IPV4_PART: re.Pattern[str] = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+|\d+)$")
_WILDCARD_HEX8_PATTERN: re.Pattern[str] = re.compile(r"^[0-9a-fA-F]{8}$")


def _is_ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address | str) -> bool:
    """Validate if an IP address is blocked (private, loopback, multicast, reserved, etc.)."""
    if not isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        try:
            ip = ipaddress.ip_address(ip)
        except ValueError:
            return True

    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
        or not ip.is_global
    ):
        return True

    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _is_ip_blocked(mapped):
        return True
    s6to4 = getattr(ip, "sixtofour", None)
    if s6to4 is not None and _is_ip_blocked(s6to4):
        return True
    teredo = getattr(ip, "teredo", None)
    if teredo is not None and (_is_ip_blocked(teredo[0]) or _is_ip_blocked(teredo[1])):
        return True
    if ip.version == 6:
        ip_int = int(ip)
        # NAT64 Well-Known Prefix 64:ff9b::/96 (embedded IPv4 in low 32 bits)
        if (ip_int >> 32) == 0x0064FF9B0000000000000000 and _is_ip_blocked(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF)):
            return True
    return False


def _parse_ipv4_candidate(raw_ip: str) -> ipaddress.IPv4Address | None:
    """Parse strict dotted, shorthand, octal, hex, or integer IPv4 token."""
    try:
        return ipaddress.IPv4Address(raw_ip)
    except ValueError:
        pass
    try:
        return ipaddress.IPv4Address(socket.inet_aton(raw_ip))
    except OSError, ValueError:
        return None


def _wildcard_prefix_is_blocked(prefix: str) -> bool:
    """Validate embedded IPs in a wildcard-DNS subdomain prefix (fail-closed if unresolved)."""
    if not prefix:
        return True

    matched_any = False
    labels = [lbl for lbl in prefix.split(".") if lbl]
    i = 0
    while i < len(labels):
        label = labels[i]

        # 1. IPv6 dash-encoded label (e.g., --1, fe80--1, 2001-4860-4860--8888)
        if "--" in label or label.count("-") >= 3:
            try:
                ip_v6 = ipaddress.IPv6Address(label.replace("-", ":"))
                matched_any = True
                if _is_ip_blocked(ip_v6):
                    return True
                i += 1
                continue
            except ValueError:
                pass

        # 2. Hyphen-separated IPv4 / IPv6 inside a single label (e.g., 127-0-0-1, 0177-0-0-1, 0x7f-1)
        if "-" in label:
            parts = label.split("-")
            if 2 <= len(parts) <= 4 and all(_WILDCARD_IPV4_PART.fullmatch(p) for p in parts):
                ip_v4 = _parse_ipv4_candidate(".".join(parts))
                if ip_v4 is None or _is_ip_blocked(ip_v4):
                    return True
                matched_any = True
                i += 1
                continue
            # Also check any embedded dash-separated IPv4/hex substrings inside mixed labels (e.g., app-127-0-0-1)
            p_idx = 0
            while p_idx < len(parts):
                if not _WILDCARD_IPV4_PART.fullmatch(parts[p_idx]):
                    p_idx += 1
                    continue
                p_end = p_idx
                while p_end < len(parts) and _WILDCARD_IPV4_PART.fullmatch(parts[p_end]):
                    p_end += 1
                run_len = p_end - p_idx
                if run_len >= 4:
                    # Check every sliding 4-part window so prepended public octets cannot hide
                    # a trailing private/loopback IPv4 (e.g., 8-8-169-254-169-254.nip.io).
                    for w_start in range(p_idx, p_end - 3):
                        ip_v4 = _parse_ipv4_candidate(".".join(parts[w_start : w_start + 4]))
                        if ip_v4 is None or _is_ip_blocked(ip_v4):
                            return True
                        matched_any = True
                    rem = run_len % 4
                    if rem in (2, 3):
                        ip_v4 = _parse_ipv4_candidate(".".join(parts[p_end - rem : p_end]))
                        if ip_v4 is None or _is_ip_blocked(ip_v4):
                            return True
                        matched_any = True
                elif run_len in (2, 3):
                    ip_v4 = _parse_ipv4_candidate(".".join(parts[p_idx:p_end]))
                    if ip_v4 is None or _is_ip_blocked(ip_v4):
                        return True
                    matched_any = True
                p_idx = p_end
            for sub_p in parts:
                sub_low = sub_p.lower()
                if _WILDCARD_HEX8_PATTERN.fullmatch(sub_p):
                    ip_int = int(sub_p, 16)
                    if _is_ip_blocked(ipaddress.IPv4Address(ip_int)):
                        return True
                    matched_any = True
                elif sub_low.startswith(("0x", "0o", "0b")):
                    try:
                        ip_int = int(sub_low, 0)
                    except ValueError:
                        return True
                    if not (0 <= ip_int <= 0xFFFFFFFF) or _is_ip_blocked(ipaddress.IPv4Address(ip_int)):
                        return True
                    matched_any = True
                elif (
                    sub_low.isascii()
                    and sub_low.isdigit()
                    and (len(sub_low) >= 8 or (len(sub_low) > 1 and sub_low.startswith("0")))
                ):
                    try:
                        ip_int = int(sub_low, 0)
                        if 0 <= ip_int <= 0xFFFFFFFF and _is_ip_blocked(ipaddress.IPv4Address(ip_int)):
                            return True
                    except ValueError:
                        pass
                    ip_v4_sub = _parse_ipv4_candidate(sub_low)
                    if ip_v4_sub is not None and _is_ip_blocked(ip_v4_sub):
                        return True
                    if len(sub_low) >= 8:
                        return True
            candidate_v6 = label.replace("-", ":")
            try:
                ip_v6 = ipaddress.IPv6Address(candidate_v6)
                matched_any = True
                if _is_ip_blocked(ip_v6):
                    return True
            except ValueError:
                pass
            i += 1
            continue

        # 3. Contiguous dot-separated IPv4 numeric/hex run (e.g., 8.8.8.8.127.1 or 0177.0.0.1)
        if _WILDCARD_IPV4_PART.fullmatch(label):
            run_end = i
            while run_end < len(labels) and _WILDCARD_IPV4_PART.fullmatch(labels[run_end]):
                run_end += 1
            run_len = run_end - i
            if run_len >= 4:
                # Check every sliding 4-label window so prepended public octets cannot mask
                # a rightmost private/loopback IPv4 (e.g., 8.8.169.254.169.254.nip.io).
                for w_start in range(i, run_end - 3):
                    ip_v4 = _parse_ipv4_candidate(".".join(labels[w_start : w_start + 4]))
                    if ip_v4 is None or _is_ip_blocked(ip_v4):
                        return True
                    matched_any = True
                rem = run_len % 4
                if rem in (2, 3):
                    ip_v4 = _parse_ipv4_candidate(".".join(labels[run_end - rem : run_end]))
                    if ip_v4 is None or _is_ip_blocked(ip_v4):
                        return True
                    matched_any = True
                elif rem == 1:
                    tok = labels[run_end - 1]
                    if tok.lower().startswith(("0x", "0o", "0b")) or (tok.isascii() and tok.isdigit()):
                        ip_int_val: int | None = None
                        try:
                            ip_int_val = int(tok, 0)
                        except ValueError:
                            ip_int_val = None
                        if ip_int_val is not None and 0 <= ip_int_val <= 0xFFFFFFFF:
                            if _is_ip_blocked(ipaddress.IPv4Address(ip_int_val)):
                                return True
                            matched_any = True
                        else:
                            ip_v4 = _parse_ipv4_candidate(tok)
                            if ip_v4 is None or _is_ip_blocked(ip_v4):
                                return True
                            matched_any = True
            elif run_len in (2, 3):
                ip_v4 = _parse_ipv4_candidate(".".join(labels[i:run_end]))
                if ip_v4 is None or _is_ip_blocked(ip_v4):
                    return True
                matched_any = True
            else:
                tok = labels[i]
                if tok.lower().startswith(("0x", "0o", "0b")) or (tok.isascii() and tok.isdigit()):
                    ip_int_val_single: int | None = None
                    try:
                        ip_int_val_single = int(tok, 0)
                    except ValueError:
                        ip_int_val_single = None
                    if ip_int_val_single is not None and 0 <= ip_int_val_single <= 0xFFFFFFFF:
                        if _is_ip_blocked(ipaddress.IPv4Address(ip_int_val_single)):
                            return True
                        matched_any = True
                    else:
                        ip_v4 = _parse_ipv4_candidate(tok)
                        if ip_v4 is None or _is_ip_blocked(ip_v4):
                            return True
                        matched_any = True
            i = run_end
            continue

        # 4. Single-label 8-hex IPv4 or 0x/0o/0b integer encoding
        if _WILDCARD_HEX8_PATTERN.fullmatch(label):
            ip_int = int(label, 16)
            if _is_ip_blocked(ipaddress.IPv4Address(ip_int)):
                return True
            matched_any = True
        elif label.lower().startswith(("0x", "0o", "0b")):
            try:
                ip_int = int(label, 0)
                if not (0 <= ip_int <= 0xFFFFFFFF) or _is_ip_blocked(ipaddress.IPv4Address(ip_int)):
                    return True
                matched_any = True
            except ValueError:
                return True

        i += 1

    return not matched_any


def _is_reserved_scrape_host(host: str) -> bool:
    """Check if host is a local, reserved, loopback, or private wildcard domain name."""
    h = _normalize_host_spelling((host or "").strip()).lower()
    if not h or h in ("localhost", "ip6-localhost", "ip6-loopback"):
        return True
    for tld in RESERVED_TLDS:
        bare = tld.lstrip(".")
        if h == bare or h.endswith(tld):
            return True
    for loopback_dom in KNOWN_LOOPBACK_DOMAINS:
        if h == loopback_dom or h.endswith("." + loopback_dom):
            return True
    for wc_dom in WILDCARD_DNS_DOMAINS:
        bare_wc = wc_dom.lstrip(".")
        if h == bare_wc:
            return True
        if h.endswith(wc_dom):
            return _wildcard_prefix_is_blocked(h[: -len(wc_dom)])
    return False


def is_safe_retrieval_url(url: str, resolve_dns: bool = False) -> bool:
    """Validate that a URL is safe for external retrieval and scraping (SSRF protection).

    Enforces:
    - Only 'http' and 'https' schemes
    - Valid port (1-65535, rejects port 0)
    - No credentials (user:pass@host)
    - Rejects raw whitespace and ASCII control characters (0x00-0x20, 0x7F)
    - Rejects backslash characters anywhere in the URL (SSRF parser differential mitigation)
    - Rejects localhost, loopback, private, link-local, multicast, transition IPv4 and IPv6
    - Rejects hex/octal/decimal obfuscated IP formats
    - Rejects reserved TLDs and bare intranet hostnames
    - Optional active DNS resolution to detect private/loopback resolved IPs
    """
    if not url or not isinstance(url, str):
        return False

    if contains_forbidden_url_chars(url) or "\\" in url:
        return False

    clean_url = url.strip()
    if not clean_url:
        return False

    try:
        parsed = urllib.parse.urlsplit(clean_url)
    except ValueError:
        return False

    if parsed.scheme.lower() not in ("http", "https"):
        return False

    try:
        port = parsed.port
        if port is not None and (port <= 0 or port > 65535):
            return False
    except ValueError:
        return False

    # Block credentials or userinfo in URL (mitigates SSRF parser confusion)
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        return False

    # Backslashes were rejected for the whole URL above; keep this guard as a
    # second line of defence for callers that construct a ParseResult directly.
    if "\\" in (parsed.netloc or ""):
        return False

    raw_host = parsed.hostname or ""
    host = raw_host.strip().strip("[]").lower()
    for dot in (chr(0x3002), chr(0xFF0E), chr(0xFF61)):
        host = host.replace(dot, ".")
    host = host.rstrip(".")

    # Zone IDs (%) are only valid on link-local IPv6 scopes (RFC 4007), which
    # are always blocked for external retrieval, and HTTP URL zone IDs cause
    # parser differentials between urllib, socket, and httpx. Reject any URL host
    # containing '%' (even after validating IPv6 base structure).
    if "%" in host:
        return False

    if host and ":" not in host and not host.isascii():
        try:
            import idna

            host = idna.encode(host, uts46=True).decode("ascii").lower()
        except ImportError:
            try:
                host = host.encode("idna").decode("ascii").lower()
            except UnicodeError, ValueError:
                return False
        except UnicodeError, ValueError:
            return False
        if (
            "\\" in host
            or "@" in host
            or "%" in host
            or "/" in host
            or ":" in host
            or contains_forbidden_url_chars(host)
        ):
            return False

    if not host or _is_reserved_scrape_host(host):
        return False

    # Check direct IP addresses
    try:
        ip = ipaddress.ip_address(host)
        return not _is_ip_blocked(ip)
    except ValueError:
        if ":" in host:
            return False

    # Check numeric or obfuscated IP representations (e.g. 2130706433, 017700000001, or 0x7f000001)
    host_nodots = host.replace(".", "")
    if host_nodots.isascii() and host_nodots.isdigit():
        if host.isascii() and host.isdigit():
            try:
                ip_int = int(host)
                if not (0 <= ip_int <= 0xFFFFFFFF) or _is_ip_blocked(ipaddress.IPv4Address(ip_int)):
                    return False
            except ValueError:
                return False
            try:
                packed = socket.inet_aton(host)
                if _is_ip_blocked(ipaddress.IPv4Address(packed)):
                    return False
            except OSError, ValueError:
                pass
            return True

        try:
            packed = socket.inet_aton(host)
            ip_v4 = ipaddress.IPv4Address(packed)
            return not _is_ip_blocked(ip_v4)
        except OSError, ValueError:
            pass

        # An all-numeric host (with or without dots) that cannot be parsed as a valid IPv4 address
        # is invalid (RFC 3696 / ICANN forbids all-numeric TLDs) and must be rejected.
        return False

    if host.startswith(("0x", "0X", "0o", "0O", "0b", "0B")):
        labels = host.split(".")
        all_numeric_labels = len(labels) == 1 or all(_WILDCARD_IPV4_PART.fullmatch(lbl) for lbl in labels if lbl)
        if all_numeric_labels:
            try:
                ip_int = int(host, 0)
                if 0 <= ip_int <= 0xFFFFFFFF:
                    ip_v4 = ipaddress.IPv4Address(ip_int)
                    return not _is_ip_blocked(ip_v4)
            except ValueError:
                pass

            try:
                packed = socket.inet_aton(host)
                ip_v4 = ipaddress.IPv4Address(packed)
                return not _is_ip_blocked(ip_v4)
            except OSError, ValueError:
                pass

            return False

    if ":" not in host and "." not in host:
        # Bare single-label intranet hostname (e.g., 'payroll', 'nas', 'router')
        # All public web URLs require a dot-separated domain (RFC 3986 / ICANN prohibition of dotless domains).
        return False

    if ":" not in host and "." in host:
        try:
            packed = socket.inet_aton(host)
            ip_v4 = ipaddress.IPv4Address(packed)
            return not _is_ip_blocked(ip_v4)
        except OSError, ValueError:
            pass

    if resolve_dns:
        try:
            addr_info = socket.getaddrinfo(host, None)
            if not addr_info:
                return False
            for res in addr_info:
                ip_raw = str(res[4][0])
                if _is_ip_blocked(ip_raw):
                    return False
        except socket.gaierror, ValueError, OSError:
            return False

    return True
