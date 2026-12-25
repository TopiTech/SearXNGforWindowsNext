#!/usr/bin/env python3
"""Enhanced Content Extraction, PDF Parsing, Date Normalization & SimHash Module.

Provides:
- High-fidelity Markdown extraction via trafilatura + O(n) HTMLParser fallback
  preserving headings, fenced code blocks (with language tags), tables, and links
- PDF text extraction (pypdf / pymupdf when installed, stdlib zlib fallback)
- Optional Playwright JS-rendering fallback (strictly opt-in + SSRF-guarded)
- ISO 8601 date normalization from JSON-LD, meta tags, <time>, URL paths, htmldate, and dateparser
- 64-bit multilingual SimHash for near-duplicate detection across mirrors/reprints
- Safe link, image, and favicon discovery for crawl/map/Tavily/Exa compatibility
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import io
import ipaddress
import json
import os
import re
import socket
import threading
import time
import unicodedata
import urllib.parse
import zlib
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

from url_normalizer import _encode_idna_host, _is_ip_blocked, is_safe_retrieval_url

trafilatura: Any = None
_HAS_TRAFILATURA: bool | None = None
dateparser: Any = None
_HAS_DATEPARSER: bool | None = None
htmldate: Any = None
_HAS_HTMLDATE: bool | None = None
_LAZY_IMPORT_LOCK = threading.Lock()


def _get_trafilatura() -> Any:
    """Lazily import trafilatura on first extraction call."""
    global trafilatura, _HAS_TRAFILATURA
    if trafilatura is not None:
        return trafilatura
    if _HAS_TRAFILATURA is False:
        return None
    with _LAZY_IMPORT_LOCK:
        if trafilatura is not None:
            return trafilatura
        if _HAS_TRAFILATURA is False:
            return None
        try:
            trafilatura = importlib.import_module("trafilatura")
            _HAS_TRAFILATURA = True
        except ImportError:
            trafilatura = None
            _HAS_TRAFILATURA = False
        return trafilatura


def _get_dateparser() -> Any:
    """Lazily import dateparser only when standard ISO/CJK parsing fails."""
    global dateparser, _HAS_DATEPARSER
    if dateparser is not None:
        return dateparser
    if _HAS_DATEPARSER is False:
        return None
    with _LAZY_IMPORT_LOCK:
        if dateparser is not None:
            return dateparser
        if _HAS_DATEPARSER is False:
            return None
        try:
            dateparser = importlib.import_module("dateparser")
            _HAS_DATEPARSER = True
        except ImportError:
            dateparser = None
            _HAS_DATEPARSER = False
        return dateparser


def _get_htmldate() -> Any:
    """Lazily import htmldate only as a fallback HTML date detector."""
    global htmldate, _HAS_HTMLDATE
    if htmldate is not None:
        return htmldate
    if _HAS_HTMLDATE is False:
        return None
    with _LAZY_IMPORT_LOCK:
        if htmldate is not None:
            return htmldate
        if _HAS_HTMLDATE is False:
            return None
        try:
            htmldate = importlib.import_module("htmldate")
            _HAS_HTMLDATE = True
        except ImportError:
            htmldate = None
            _HAS_HTMLDATE = False
        return htmldate


_CJK_BLOCK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+")
_WORD_RE = re.compile(r"[a-z0-9_+#.-]{2,}", re.IGNORECASE)
_URL_DATE_RE = re.compile(r"/(20\d{2})[-/](0?[1-9]|1[0-2])(?:[-/](0?[1-9]|[12]\d|3[01]))?(?:/|$|[.?])")
_ISO_DATE_RE = re.compile(r"^(20\d{2}|19\d{2})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}):(\d{2}))?")


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "enable", "enabled")


# =========================================================================
# 1. O(n) Linear HTML-to-Markdown Converter & Link/Image/Favicon Extractors
# =========================================================================


class _LinearMarkdownHTMLParser(HTMLParser):
    """Linear-time HTML-to-Markdown parser preserving headings, code blocks, lists, and tables."""

    _IGNORE_TAGS = frozenset({"script", "style", "noscript", "iframe", "template", "svg", "head"})

    def __init__(self, base_url: str = "", include_links: bool = True) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.include_links = include_links
        self._out: list[str] = []
        self._ignore_depth = 0
        self._ignore_tag = ""
        self._in_pre = False
        self._in_code = False
        self._code_lang = ""
        self._link_href: str | None = None
        self._link_text: list[str] = []
        self._in_table_row = False
        self._table_cells: list[str] = []
        self._in_cell = False
        self._cell_buf: list[str] = []
        self._table_header_done = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if self._ignore_depth:
            if tag_l == self._ignore_tag and tag_l not in ("br", "img", "hr", "meta", "link", "input"):
                self._ignore_depth += 1
            return

        if tag_l in self._IGNORE_TAGS:
            self._ignore_depth = 1
            self._ignore_tag = tag_l
            return

        if tag_l in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag_l[1])
            self._out.append(f"\n\n{'#' * level} ")
        elif tag_l == "pre":
            self._in_pre = True
            self._code_lang = ""
            cls_attr = attr_map.get("class", "")
            lang_m = re.search(r"language-([a-z0-9_+-]+)", cls_attr, re.IGNORECASE)
            if lang_m:
                self._code_lang = lang_m.group(1).lower()
            self._out.append(f"\n\n```{self._code_lang}\n")
        elif tag_l == "code":
            self._in_code = True
            if self._in_pre and not self._code_lang:
                cls_attr = attr_map.get("class", "")
                lang_m = re.search(r"language-([a-z0-9_+-]+)", cls_attr, re.IGNORECASE)
                if lang_m and self._out and self._out[-1].startswith("\n\n```"):
                    self._code_lang = lang_m.group(1).lower()
                    self._out[-1] = f"\n\n```{self._code_lang}\n"
            elif not self._in_pre:
                self._out.append("`")
        elif tag_l in ("p", "div", "section", "article"):
            if not self._in_pre:
                self._out.append("\n\n")
        elif tag_l == "br":
            self._out.append("\n")
        elif tag_l == "li":
            self._out.append("\n- ")
        elif tag_l == "blockquote":
            self._out.append("\n> ")
        elif tag_l == "table":
            self._table_header_done = False
            self._out.append("\n\n")
        elif tag_l == "tr":
            self._in_table_row = True
            self._table_cells = []
        elif tag_l in ("th", "td"):
            self._in_cell = True
            self._cell_buf = []
        elif tag_l == "a" and self.include_links:
            href = attr_map.get("href", "").strip()
            if href and not href.lower().startswith(("javascript:", "mailto:", "data:", "#")):
                try:
                    self._link_href = urllib.parse.urljoin(self.base_url, href) if self.base_url else href
                except ValueError:
                    self._link_href = None
                    return
                self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._ignore_depth:
            if tag_l == self._ignore_tag:
                self._ignore_depth -= 1
            return

        if tag_l == "pre":
            self._in_pre = False
            self._code_lang = ""
            self._out.append("\n```\n\n")
        elif tag_l == "code":
            if not self._in_pre and self._in_code:
                self._out.append("`")
            self._in_code = False
        elif tag_l in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote"):
            self._out.append("\n\n")
        elif tag_l in ("th", "td"):
            if self._in_cell:
                cell_txt = re.sub(r"\s+", " ", "".join(self._cell_buf)).strip().replace("|", "\\|")
                self._table_cells.append(cell_txt)
                self._in_cell = False
                self._cell_buf = []
        elif tag_l == "tr":
            if self._in_table_row and self._table_cells:
                row_line = "| " + " | ".join(self._table_cells) + " |"
                self._out.append(row_line + "\n")
                if not self._table_header_done:
                    sep = "| " + " | ".join("---" for _ in self._table_cells) + " |"
                    self._out.append(sep + "\n")
                    self._table_header_done = True
            self._in_table_row = False
            self._table_cells = []
        elif tag_l == "table":
            self._out.append("\n")
        elif tag_l == "a" and self._link_href is not None:
            label = re.sub(r"\s+", " ", "".join(self._link_text)).strip()
            if label:
                safe_label = label.replace("[", "\\[").replace("]", "\\]")
                self._out.append(f"[{safe_label}]({self._link_href})")
            self._link_href = None
            self._link_text = []

    def handle_data(self, data: str) -> None:
        if self._ignore_depth:
            return
        if self._in_cell:
            self._cell_buf.append(data)
            return
        if self._link_href is not None:
            self._link_text.append(data)
            return
        if self._in_pre:
            self._out.append(data)
        else:
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            self._out.append(collapsed)

    def get_markdown(self) -> str:
        raw = "".join(self._out)
        # Normalize excessive blank lines outside fenced blocks cleanly
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def html_to_markdown_fallback(raw_html: str, *, base_url: str = "", include_links: bool = True) -> str:
    """Convert HTML to clean Markdown in O(n) linear time."""
    if not raw_html:
        return ""
    parser = _LinearMarkdownHTMLParser(base_url=base_url, include_links=include_links)
    try:
        parser.feed(raw_html[:1_500_000])
        parser.close()
    except Exception:  # noqa: BLE001
        return ""
    return parser.get_markdown()


def markdown_to_plain_text(md_text: str) -> str:
    """Strip light Markdown punctuation while keeping code, tables, and readable prose."""
    if not md_text:
        return ""
    text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", md_text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)
    text = re.sub(r"```[a-zA-Z0-9_+-]*\n?", "", text)
    text = text.replace("```", "")
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


class _AssetAndLinkParser(HTMLParser):
    """Single-pass HTML parser extracting safe links, images, and favicon."""

    # Document titles are short; cap the buffer so a malformed document cannot
    # make the parser retain megabytes of <title> text.
    _MAX_TITLE_CHARS = 500

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.links: list[str] = []
        self.images: list[str] = []
        self.favicon: str = ""
        self.title: str = ""
        self._seen_links: set[str] = set()
        self._seen_images: set[str] = set()
        self._in_title = False
        self._title_parts: list[str] = []

    def _resolve_http(self, raw_url: str) -> str:
        val = (raw_url or "").strip()
        if not val or val.startswith(("#", "data:", "javascript:", "mailto:", "tel:")):
            return ""
        try:
            joined = urllib.parse.urljoin(self.base_url, val) if self.base_url else val
            parsed = urllib.parse.urlsplit(joined)
        except ValueError:
            return ""
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            return ""
        return joined

    def _finish_title(self) -> None:
        """Commit the buffered <title> text as the document title once, collapsing whitespace."""
        if not self.title:
            joined = " ".join("".join(self._title_parts).split())
            if joined:
                self.title = joined[: self._MAX_TITLE_CHARS]
        self._title_parts = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag_l == "title":
            # Only the first <title> in the document counts; nested duplicates
            # (common in malformed pages) must not overwrite it.
            if not self.title and not self._in_title:
                self._in_title = True
                self._title_parts = []
            return
        if tag_l == "a":
            resolved = self._resolve_http(attr_map.get("href", ""))
            if resolved and resolved not in self._seen_links and len(self.links) < 500:
                self._seen_links.add(resolved)
                self.links.append(resolved)
        elif tag_l == "img":
            src = attr_map.get("src") or attr_map.get("data-src") or ""
            resolved = self._resolve_http(src)
            if resolved and resolved not in self._seen_images and len(self.images) < 50:
                self._seen_images.add(resolved)
                self.images.append(resolved)
        elif tag_l == "link":
            rel = attr_map.get("rel", "").lower()
            if "icon" in rel and not self.favicon:
                resolved = self._resolve_http(attr_map.get("href", ""))
                if resolved:
                    self.favicon = resolved
        elif tag_l == "meta":
            prop = attr_map.get("property", "").lower()
            if prop == "og:image":
                resolved = self._resolve_http(attr_map.get("content", ""))
                if resolved and resolved not in self._seen_images and len(self.images) < 50:
                    self._seen_images.add(resolved)
                    self.images.append(resolved)
            elif not self.title and not self._in_title and prop in ("og:title", "twitter:title"):
                # Social-card titles are used only when no <title> was present.
                social_title = " ".join(attr_map.get("content", "").split())
                if social_title:
                    self.title = social_title[: self._MAX_TITLE_CHARS]

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title" and self._in_title:
            self._in_title = False
            self._finish_title()

    def handle_data(self, data: str) -> None:
        if self._in_title and not self.title:
            self._title_parts.append(data)


def extract_html_title(raw_html: str) -> str:
    """Return the document title from ``<title>`` (or an og/twitter title fallback).

    Single linear pass over a size-capped prefix, so callers that only need the
    title do not have to run full content extraction (trafilatura + asset scan)
    just to read ``<head>``.
    """
    if not raw_html:
        return ""
    parser = _AssetAndLinkParser()
    with contextlib.suppress(Exception):
        parser.feed(raw_html[:200_000])
        parser.close()
    return parser.title


def extract_links_and_assets(raw_html: str, base_url: str = "") -> dict[str, Any]:
    """Extract safe HTTP(S) links, image URLs, favicon, and document title from raw HTML."""
    if not raw_html:
        return {"links": [], "images": [], "favicon": "", "title": ""}
    parser = _AssetAndLinkParser(base_url=base_url)
    with contextlib.suppress(Exception):
        parser.feed(raw_html[:1_000_000])
        parser.close()
    favicon = parser.favicon
    if not favicon and base_url:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            favicon = f"{parsed.scheme}://{parsed.netloc}/favicon.ico"
    return {
        "links": parser.links,
        "images": parser.images,
        "favicon": favicon,
        "title": parser.title,
    }


def extract_html_content(
    raw_html: str,
    *,
    url: str = "",
    output_format: str = "markdown",
    include_links: bool = True,
    include_images: bool = False,
) -> dict[str, Any]:
    """Extract high-fidelity Markdown/text, images, favicon, and links from HTML."""
    if not raw_html or not raw_html.strip():
        return {
            "content": "",
            "markdown": "",
            "text": "",
            "title": "",
            "images": [],
            "favicon": "",
            "links": [],
            "extraction_method": "empty",
        }

    md_text = ""
    plain_text = ""
    method = "html_fallback"

    traf = _get_trafilatura()
    if traf is not None:
        with contextlib.suppress(Exception):
            md_res = traf.extract(
                raw_html,
                url=url or None,
                output_format="markdown",
                include_comments=False,
                include_tables=True,
                include_links=include_links,
            )
            if md_res and md_res.strip():
                md_text = md_res.strip()
                method = "trafilatura_markdown"

        if output_format == "text" or not md_text:
            with contextlib.suppress(Exception):
                txt_res = traf.extract(
                    raw_html,
                    url=url or None,
                    output_format="txt",
                    include_comments=False,
                    include_tables=True,
                )
                if txt_res and txt_res.strip():
                    plain_text = txt_res.strip()
                    if not md_text:
                        md_text = plain_text
                        method = "trafilatura_txt"

    # Linear Markdown fallback when trafilatura yields little or drops fenced code/headings.
    # The replacement below can only trigger for a missing or short (< 250 chars)
    # extraction, so the extra full linear parse of up to 1.5 MB of HTML must not
    # run after a substantial trafilatura result: it was pure CPU cost on every
    # successfully extracted page.
    fallback_md = ""
    if not md_text or len(md_text) < 250:
        fallback_md = html_to_markdown_fallback(raw_html, base_url=url, include_links=include_links)
        if fallback_md and (not md_text or len(fallback_md) > len(md_text) * 1.5):
            md_text = fallback_md
            method = "linear_markdown"

    if not plain_text and md_text:
        plain_text = markdown_to_plain_text(md_text)

    assets = extract_links_and_assets(raw_html, base_url=url)
    primary_content = plain_text if output_format == "text" else md_text

    return {
        "content": primary_content,
        "markdown": md_text,
        "text": plain_text,
        "title": assets["title"],
        "images": assets["images"] if include_images else [],
        "favicon": assets["favicon"],
        "links": assets["links"],
        "extraction_method": method,
    }


# =========================================================================
# 2. PDF Extraction (pypdf / pymupdf with stdlib zlib Flate fallback)
# =========================================================================


_MAX_PDF_STREAM_BYTES = 8 * 1024 * 1024


def is_pdf_payload(data: bytes | str, content_type: str = "", url: str = "") -> bool:
    """Detect whether a fetched payload is a PDF document."""
    ct = (content_type or "").lower()
    if "application/pdf" in ct or "application/x-pdf" in ct:
        return True
    if isinstance(data, (bytes, bytearray)):
        return data[:8].lstrip().startswith(b"%PDF-")
    if isinstance(data, str) and data[:8].lstrip().startswith("%PDF-"):
        return True
    path_low = url.split("?", 1)[0].split("#", 1)[0].lower()
    return path_low.endswith(".pdf") and not (isinstance(data, str) and "<html" in data[:500].lower())


def _decode_pdf_literal_string(raw: bytes) -> str:
    """Decode PDF literal string bytes inside parentheses, handling basic escapes."""
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        b = raw[i]
        if b == 0x5C and i + 1 < n:  # backslash
            nxt = raw[i + 1]
            esc_map = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12}
            if nxt in esc_map:
                out.append(esc_map[nxt])
                i += 2
            elif nxt in (0x28, 0x29, 0x5C):
                out.append(nxt)
                i += 2
            elif 0x30 <= nxt <= 0x37:
                oct_digits = bytes([nxt])
                j = i + 2
                while j < min(n, i + 4) and 0x30 <= raw[j] <= 0x37:
                    oct_digits += bytes([raw[j]])
                    j += 1
                out.append(int(oct_digits, 8) & 0xFF)
                i = j
            else:
                i += 2
        else:
            out.append(b)
            i += 1
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin-1", errors="replace")


def _extract_pdf_text_stdlib(data: bytes, max_chars: int) -> str:
    """Zero-dependency fallback PDF text extractor handling uncompressed and FlateDecode streams."""
    chunks: list[str] = []
    # Cap scanned raw PDF payload to prevent quadratic scans on huge malformed blobs.
    bounded_data = data[: 16 * 1024 * 1024]
    # Find stream ... endstream blocks
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", bounded_data, re.DOTALL):
        stream_bytes = m.group(1)
        decoded = stream_bytes[:_MAX_PDF_STREAM_BYTES]
        if b"BT" not in stream_bytes:
            with contextlib.suppress(zlib.error):
                decoded = zlib.decompressobj().decompress(stream_bytes, _MAX_PDF_STREAM_BYTES)
        if b"BT" not in decoded and b"Tj" not in decoded and b"TJ" not in decoded:
            continue
        # Extract literal strings before Tj / TJ operators
        for str_m in re.finditer(rb"\(((?:\\.|[^\\()])*)\)\s*(?:Tj|'|\"|\])", decoded):
            txt = _decode_pdf_literal_string(str_m.group(1)).strip()
            if txt:
                chunks.append(txt)
        for arr_m in re.finditer(rb"\[([^\[\]]{0,65536})\]\s*TJ", decoded):
            parts = [
                _decode_pdf_literal_string(sub.group(1))
                for sub in re.finditer(rb"\(((?:\\.|[^\\()])*)\)", arr_m.group(1))
            ]
            joined = "".join(parts).strip()
            if joined:
                chunks.append(joined)
        if sum(len(c) for c in chunks) >= max_chars:
            break

    text = re.sub(r"[ \t]+", " ", " ".join(chunks)).strip()
    return text[:max_chars]


def extract_pdf_text(data: bytes, *, max_chars: int = 100_000) -> str:
    """Extract readable Markdown-formatted text from raw PDF bytes."""
    if not data:
        return ""

    # 1. Try pypdf if installed
    with contextlib.suppress(ImportError, Exception):
        pypdf_mod = importlib.import_module("pypdf")
        reader = pypdf_mod.PdfReader(io.BytesIO(data))
        pages_out: list[str] = []
        total_len = 0
        for idx, page in enumerate(reader.pages, start=1):
            p_txt = (page.extract_text() or "").strip()
            if p_txt:
                section = f"## Page {idx}\n\n{p_txt}"
                pages_out.append(section)
                total_len += len(section)
                if total_len >= max_chars:
                    break
        joined = "\n\n".join(pages_out).strip()
        if joined:
            return joined[:max_chars]

    # 2. Try pymupdf (fitz) if installed
    with contextlib.suppress(ImportError, Exception):
        fitz_mod = importlib.import_module("fitz")
        doc = fitz_mod.open(stream=data, filetype="pdf")
        try:
            pages_out = []
            total_len = 0
            for idx, page in enumerate(doc, start=1):
                p_txt = (page.get_text("text") or "").strip()
                if p_txt:
                    section = f"## Page {idx}\n\n{p_txt}"
                    pages_out.append(section)
                    total_len += len(section)
                    if total_len >= max_chars:
                        break
            joined = "\n\n".join(pages_out).strip()
            if joined:
                return joined[:max_chars]
        finally:
            close_fn = getattr(doc, "close", None)
            if callable(close_fn):
                close_fn()

    # 3. Zero-dependency stdlib fallback
    return _extract_pdf_text_stdlib(data, max_chars=max_chars)


# =========================================================================
# 3. Optional JS / SPA Fallback Renderer (Playwright, Opt-In, SSRF-Guarded)
# =========================================================================


def looks_like_spa_shell(raw_html: str, extracted_text: str) -> bool:
    """Detect whether an HTML document appears to be an unrendered JS SPA shell."""
    if len(extracted_text.strip()) >= 160:
        return False
    low = (raw_html or "")[:20000].lower()
    spa_markers = ('id="root"', "id='root'", 'id="app"', 'id="__next"', "__next_data__", "enable javascript")
    return any(marker in low for marker in spa_markers) and "<script" in low


_PW_DNS_LOCAL = threading.local()
_PW_PIN_LOCK = threading.Lock()
_PW_PIN_REFCOUNT = 0
_PW_ORIG_GETADDRINFO: Callable[..., list[Any]] = vars(socket).setdefault(
    "_sxng_ce_original_getaddrinfo",
    socket.getaddrinfo,
)


def _normalize_pin_host(raw_host: Any) -> str:
    h_raw = (
        raw_host.decode("utf-8", errors="replace") if isinstance(raw_host, (bytes, bytearray)) else str(raw_host or "")
    )
    h_clean = h_raw.strip("[]").rstrip(".").lower()
    if not h_clean:
        return ""
    idna_host = _encode_idna_host(h_clean)
    return (idna_host or h_clean).strip("[]").rstrip(".").lower()


def _pw_pinned_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
    pin = getattr(_PW_DNS_LOCAL, "pin", None)
    if pin:
        pin_host = _normalize_pin_host(pin.get("host"))
        h_clean = _normalize_pin_host(host)
        if pin_host and h_clean == pin_host:
            req_family = args[0] if args else kwargs.get("family", 0)
            p_raw = port.decode("ascii", errors="replace") if isinstance(port, (bytes, bytearray)) else port
            pin_port = int(pin["port"])
            if p_raw in (None, pin_port, str(pin_port), "http", "https"):
                out: list[Any] = []
                for ip_str in pin["ips"]:
                    ip_obj = ipaddress.ip_address(ip_str)
                    ip_fam = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
                    if req_family in (0, ip_fam):
                        sockaddr = (ip_str, pin_port, 0, 0) if ip_obj.version == 6 else (ip_str, pin_port)
                        out.append((ip_fam, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
                if out:
                    return out
                raise socket.gaierror(socket.EAI_NONAME, f"Address family mismatch for pinned host {pin_host}")
        # Fail closed when a DNS pin is active on this thread to prevent unpinned host resolution.
        raise socket.gaierror(socket.EAI_NONAME, f"Unpinned host resolution blocked during DNS pin: {h_clean}")
    return _PW_ORIG_GETADDRINFO(host, port, *args, **kwargs)


@contextlib.contextmanager
def _pw_dns_pin(host: str, ips: list[str], port: int) -> Generator[None]:
    global _PW_PIN_REFCOUNT
    prev_pin = getattr(_PW_DNS_LOCAL, "pin", None)
    _PW_DNS_LOCAL.pin = {"host": _normalize_pin_host(host), "ips": ips, "port": port}
    with _PW_PIN_LOCK:
        _PW_PIN_REFCOUNT += 1
        if _PW_PIN_REFCOUNT == 1:
            socket.getaddrinfo = _pw_pinned_getaddrinfo
    try:
        yield
    finally:
        with _PW_PIN_LOCK:
            _PW_PIN_REFCOUNT = max(0, _PW_PIN_REFCOUNT - 1)
            if _PW_PIN_REFCOUNT == 0:
                socket.getaddrinfo = _PW_ORIG_GETADDRINFO
        if prev_pin is None:
            if hasattr(_PW_DNS_LOCAL, "pin"):
                delattr(_PW_DNS_LOCAL, "pin")
        else:
            _PW_DNS_LOCAL.pin = prev_pin


def _pinned_fetch_for_playwright(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    timeout_sec: float = 8.0,
) -> tuple[int, dict[str, str], bytes] | None:
    """Fetch a browser subresource via DNS-pinned httpx (prevents Chromium TOCTOU DNS rebinding)."""
    try:
        httpx_mod = importlib.import_module("httpx")
    except ImportError:
        return None

    eff_method = method.upper()
    if eff_method not in ("GET", "HEAD"):
        return None

    max_bytes = 5 * 1024 * 1024
    deadline = time.monotonic() + max(1.0, float(timeout_sec))
    current = url
    req_headers = {
        k: v
        for k, v in (headers or {}).items()
        if k.lower() not in ("host", "content-length", "connection", "transfer-encoding")
    }

    with httpx_mod.Client(
        follow_redirects=False,
        trust_env=False,
        limits=httpx_mod.Limits(max_keepalive_connections=0, max_connections=16),
    ) as client:
        for _ in range(4):
            rem = deadline - time.monotonic()
            if rem <= 0 or not is_safe_retrieval_url(current, resolve_dns=True):
                return None
            parsed = urllib.parse.urlsplit(current)
            host = _normalize_pin_host(parsed.hostname)
            if not host:
                return None
            port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
            try:
                addr_info = _PW_ORIG_GETADDRINFO(host, port)
            except socket.gaierror, OSError:
                return None
            safe_ips: list[str] = []
            for res in addr_info:
                ip_raw = str(res[4][0])
                if _is_ip_blocked(ip_raw):
                    return None
                if ip_raw not in safe_ips:
                    safe_ips.append(ip_raw)
            if not safe_ips:
                return None

            try:
                with (
                    _pw_dns_pin(host, safe_ips, port),
                    client.stream(eff_method, current, headers=req_headers, timeout=rem) as resp,
                ):
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location")
                        if not loc:
                            return None
                        current = urllib.parse.urljoin(current, loc.strip())
                        continue
                    chunks: list[bytes] = []
                    total = 0
                    for ch in resp.iter_bytes():
                        total += len(ch)
                        if total > max_bytes or time.monotonic() > deadline:
                            return None
                        chunks.append(ch)
                    # iter_bytes() yields already-decompressed bytes, so drop encoding/framing headers
                    # that would cause Chromium route.fulfill() to fail with ERR_CONTENT_DECODING_FAILED.
                    resp_headers = {
                        k: v
                        for k, v in resp.headers.items()
                        if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
                    }
                    return resp.status_code, resp_headers, b"".join(chunks)
            except httpx_mod.HTTPError, OSError, ValueError:
                return None
    return None


def render_js_page_if_needed(url: str, *, timeout_sec: float = 8.0) -> str:
    """Render a JS-heavy SPA page with Playwright if explicitly enabled and installed.

    Every subresource request is fetched through DNS-pinned Python HTTP rather
    than letting Chromium resolve DNS directly (mitigating TOCTOU DNS rebinding),
    and WebSocket upgrades are blocked cleanly.
    """
    if not _env_truthy("SEARXNG_ENABLE_JS_RENDER", False):
        return ""
    if not is_safe_retrieval_url(url, resolve_dns=True):
        return ""
    try:
        pw_sync = importlib.import_module("playwright.sync_api")
    except ImportError:
        return ""

    try:
        with pw_sync.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(ignore_https_errors=False)
                try:
                    page = context.new_page()

                    if hasattr(page, "route_websocket"):
                        page.route_websocket("**/*", lambda ws: ws.close())

                    def _route_guard(route: Any) -> None:
                        req_url = str(getattr(route.request, "url", "") or "")
                        req_method = str(getattr(route.request, "method", "GET") or "GET")
                        req_headers = dict(getattr(route.request, "headers", {}) or {})
                        if not is_safe_retrieval_url(req_url, resolve_dns=True):
                            route.abort()
                            return
                        fetched = _pinned_fetch_for_playwright(
                            req_url,
                            method=req_method,
                            headers=req_headers,
                            timeout_sec=timeout_sec,
                        )
                        if fetched is None:
                            route.abort()
                            return
                        status_code, resp_headers, body_bytes = fetched
                        route.fulfill(status=status_code, headers=resp_headers, body=body_bytes)

                    page.route("**/*", _route_guard)
                    page.goto(url, wait_until="networkidle", timeout=int(max(1000, timeout_sec * 1000)))
                    html_out = page.content()
                    return str(html_out or "")
                finally:
                    context.close()
            finally:
                browser.close()
    except Exception:  # noqa: BLE001
        return ""


# =========================================================================
# 4. Rich ISO 8601 Date Normalization & Extraction
# =========================================================================


def parse_iso_datetime(val: Any) -> datetime | None:
    """Parse an arbitrary date string or datetime object into a timezone-aware UTC datetime."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, datetime):
        return val.astimezone(UTC) if val.tzinfo else val.replace(tzinfo=UTC)

    s = unicodedata.normalize("NFKC", str(val)).strip()
    if not s:
        return None

    # Fast path for ISO 8601
    iso_cand = s.replace("Z", "+00:00")
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(iso_cand)
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)

    m = _ISO_DATE_RE.match(s)
    if m:
        try:
            yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3))
            hr = int(m.group(4) or 0)
            mn = int(m.group(5) or 0)
            sc = int(m.group(6) or 0)
            return datetime(yr, mo, dy, hr, mn, sc, tzinfo=UTC)
        except ValueError:
            pass

    # CJK numeric dates like 2025年3月14日
    cjk_m = re.search(r"(20\d{2}|19\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", s)
    if cjk_m:
        try:
            return datetime(int(cjk_m.group(1)), int(cjk_m.group(2)), int(cjk_m.group(3)), tzinfo=UTC)
        except ValueError:
            pass

    dp = _get_dateparser()
    if dp is not None:
        with contextlib.suppress(Exception):
            parsed = dp.parse(s, settings={"RETURN_AS_TIMEZONE_AWARE": True, "TIMEZONE": "UTC"})
            if parsed is not None:
                return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)

    return None


def normalize_date_to_iso(raw_date: Any) -> str | None:
    """Normalize a date string/object to UTC ISO 8601 (``YYYY-MM-DDTHH:MM:SSZ``)."""
    dt = parse_iso_datetime(raw_date)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_date_from_url(url: str) -> str | None:
    """Extract an ISO date string if embedded cleanly in URL path (e.g. /2025/03/14/)."""
    if not url:
        return None
    path = url.split("?", 1)[0].split("#", 1)[0]
    m = _URL_DATE_RE.search(path)
    if not m:
        return None
    yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)
    try:
        dt = datetime(yr, mo, dy, tzinfo=UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def extract_jsonld_dates(raw_html: str) -> tuple[str | None, str | None]:
    """Extract (published_at, updated_at) ISO strings from JSON-LD script blocks."""
    if not raw_html or "ld+json" not in raw_html.lower():
        return None, None
    pub_raw: str | None = None
    mod_raw: str | None = None

    def _walk(node: Any) -> None:
        nonlocal pub_raw, mod_raw
        if isinstance(node, dict):
            if not pub_raw:
                for k in ("datePublished", "dateCreated", "uploadDate"):
                    v = node.get(k)
                    if isinstance(v, str) and v.strip():
                        pub_raw = v.strip()
                        break
            if not mod_raw:
                v = node.get("dateModified")
                if isinstance(v, str) and v.strip():
                    mod_raw = v.strip()
            for child in node.values():
                if isinstance(child, (dict, list)):
                    _walk(child)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    for m in re.finditer(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        raw_html[:500_000],
        re.IGNORECASE | re.DOTALL,
    ):
        body = m.group(1).strip()
        if not body:
            continue
        with contextlib.suppress(json.JSONDecodeError, TypeError, ValueError):
            parsed = json.loads(body)
            _walk(parsed)
        if pub_raw and mod_raw:
            break

    return normalize_date_to_iso(pub_raw), normalize_date_to_iso(mod_raw)


def extract_htmldate_iso(raw_html: str, url: str = "") -> str | None:
    """Use ``htmldate`` as a fallback date detector when meta/JSON-LD tags are absent."""
    if not raw_html:
        return None
    hd = _get_htmldate()
    if hd is None:
        return None
    with contextlib.suppress(Exception):
        found = hd.find_date(raw_html[:400_000], url=url or None, outputformat="%Y-%m-%d")
        if found:
            return normalize_date_to_iso(found)
    return None


# =========================================================================
# 5. 64-bit Multilingual SimHash for Near-Duplicate Detection
# =========================================================================


def _simhash_tokens(text: str) -> list[str]:
    norm = unicodedata.normalize("NFKC", text or "").lower()
    tokens: list[str] = []
    non_cjk = _CJK_BLOCK_RE.sub(" ", norm)
    tokens.extend(_WORD_RE.findall(non_cjk))
    for blk in _CJK_BLOCK_RE.findall(norm):
        if len(blk) < 3:
            tokens.append(blk)
        else:
            for i in range(len(blk) - 2):
                tokens.append(blk[i : i + 3])
    return tokens


def compute_simhash(text: str) -> int:
    """Compute a 64-bit multilingual SimHash fingerprint for near-duplicate clustering."""
    tokens = _simhash_tokens(text[:30000])
    if not tokens:
        return 0
    tf: dict[str, int] = {}
    for t in tokens:
        tf[t] = tf.get(t, 0) + 1

    vec = [0] * 64
    for tok, weight in tf.items():
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "big")
        for bit in range(64):
            if (h >> bit) & 1:
                vec[bit] += weight
            else:
                vec[bit] -= weight

    fp = 0
    for bit in range(64):
        if vec[bit] > 0:
            fp |= 1 << bit
    return fp


def hamming_distance(a: int, b: int) -> int:
    """Compute Hamming distance between two 64-bit SimHash integers."""
    return (a ^ b).bit_count()


def simhash_similarity(a: int, b: int) -> float:
    """Normalized SimHash similarity in [0.0, 1.0]."""
    if a == 0 or b == 0:
        return 0.0
    return 1.0 - (hamming_distance(a, b) / 64.0)
