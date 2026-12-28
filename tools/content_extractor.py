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
from datetime import UTC, datetime, timedelta, timezone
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
_WORD_RE = re.compile(r"[\w+#.-]{2,}", re.UNICODE)
_URL_DATE_RE = re.compile(r"/(20\d{2})[-/](0?[1-9]|1[0-2])(?:[-/](0?[1-9]|[12]\d|3[01]))?(?:/|$|[.?])")
_ISO_DATE_RE = re.compile(r"^(20\d{2}|19\d{2})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}):(\d{2}))?")
_JSONLD_TYPE_RE = re.compile(
    r'(?:^|\s)type\s*=\s*(?:"application/ld\+json"|\'application/ld\+json\'|application/ld\+json(?:\s|$|/))',
    re.IGNORECASE,
)


_TZ_ABBREVS: dict[str, timezone] = {
    "UTC": UTC,
    "GMT": UTC,
    "Z": UTC,
    "JST": timezone(timedelta(hours=9)),
    "KST": timezone(timedelta(hours=9)),
    "IST": timezone(timedelta(hours=5, minutes=30)),
    "CET": timezone(timedelta(hours=1)),
    "CEST": timezone(timedelta(hours=2)),
    "EST": timezone(timedelta(hours=-5)),
    "EDT": timezone(timedelta(hours=-4)),
    "CST": timezone(timedelta(hours=-6)),
    "CDT": timezone(timedelta(hours=-5)),
    "MST": timezone(timedelta(hours=-7)),
    "MDT": timezone(timedelta(hours=-6)),
    "PST": timezone(timedelta(hours=-8)),
    "PDT": timezone(timedelta(hours=-7)),
}
_TRAILING_TZ_ABBREV_RE = re.compile(r"\s+([A-Z]{2,5})$")
_ASCII_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _safe_http_url(raw_url: str, base_url: str = "") -> str:
    """Resolve and allow only http/https URLs (removing controls and percent-encoding spaces)."""
    val = _ASCII_CTRL_RE.sub("", raw_url or "").strip()
    if not val or val.startswith("#"):
        return ""
    try:
        joined = urllib.parse.urljoin(base_url, val) if base_url else val
        parsed = urllib.parse.urlsplit(joined)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or " " in parsed.netloc:
        return ""
    return _ASCII_CTRL_RE.sub("", joined).replace(" ", "%20")


def _escape_md_link_dest(url: str) -> str:
    """Escape characters that can break out of a Markdown inline link destination."""
    return (
        url.replace("(", "%28")
        .replace(")", "%29")
        .replace(" ", "%20")
        .replace("<", "%3C")
        .replace(">", "%3E")
        .replace("|", "%7C")
    )


def _first_attrs(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
    """Build attribute map where the first occurrence wins (matching browser HTML parsers)."""
    attr_map: dict[str, str] = {}
    for k, v in attrs:
        attr_map.setdefault(k.lower(), v or "")
    return attr_map


def _env_truthy(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "enable", "enabled")


# =========================================================================
# 1. O(n) Linear HTML-to-Markdown Converter & Link/Image/Favicon Extractors
# =========================================================================


_AUTO_UNCLOSE_TAGS = frozenset({"svg", "iframe", "noscript", "template"})
_MD_BLOCK_TAGS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "pre",
        "p",
        "div",
        "section",
        "article",
        "li",
        "blockquote",
        "table",
        "tr",
        "th",
        "td",
        "ul",
        "ol",
        "hr",
    }
)


def _compute_unclosed_ignore_meta(raw_html: str) -> tuple[dict[str, int], list[int]]:
    """Precompute last closing-tag offset per optional ignore tag and line-start offsets in O(n)."""
    low = raw_html.lower()
    last_close = {tag: low.rfind(f"</{tag}") for tag in _AUTO_UNCLOSE_TAGS}
    if all(v == -1 for v in last_close.values()):
        return last_close, []
    line_starts: list[int] = [0]
    pos = 0
    while True:
        nl = raw_html.find("\n", pos)
        if nl == -1:
            break
        line_starts.append(nl + 1)
        pos = nl + 1
    return last_close, line_starts


def _parser_offset(parser: HTMLParser, line_starts: list[int]) -> int:
    if not line_starts:
        return 0
    lineno, col = parser.getpos()
    idx = lineno - 1
    if 0 <= idx < len(line_starts):
        return line_starts[idx] + col
    return line_starts[-1] + col


class _LinearMarkdownHTMLParser(HTMLParser):
    """Linear-time HTML-to-Markdown parser preserving headings, code blocks, lists, and tables."""

    _IGNORE_TAGS = frozenset({"script", "style", "noscript", "iframe", "template", "svg", "head"})

    def __init__(
        self,
        base_url: str = "",
        include_links: bool = True,
        *,
        last_close_offsets: dict[str, int] | None = None,
        line_starts: list[int] | None = None,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.include_links = include_links
        self._last_close_offsets = last_close_offsets
        self._line_starts = line_starts or []
        self._out: list[str] = []
        self._ignore_depth = 0
        self._ignore_tag = ""
        self._pre_depth = 0
        self._pre_open_idx = -1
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
        attr_map = _first_attrs(attrs)

        if self._ignore_depth:
            if tag_l == "body" and (self._ignore_tag == "head" or self._ignore_tag in _AUTO_UNCLOSE_TAGS):
                self._ignore_depth = 0
                self._ignore_tag = ""
            else:
                if tag_l == self._ignore_tag and tag_l not in ("br", "img", "hr", "meta", "link", "input"):
                    self._ignore_depth += 1
                return

        if tag_l in self._IGNORE_TAGS:
            if tag_l in _AUTO_UNCLOSE_TAGS and self._last_close_offsets is not None:
                last_close = self._last_close_offsets.get(tag_l, -1)
                if last_close == -1 or _parser_offset(self, self._line_starts) > last_close:
                    return
            self._ignore_depth = 1
            self._ignore_tag = tag_l
            return

        if tag_l in _MD_BLOCK_TAGS:
            self._flush_link()

        if tag_l in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(tag_l[1])
            self._out.append(f"\n\n{'#' * level} ")
        elif tag_l == "pre":
            self._pre_depth += 1
            if self._pre_depth == 1:
                self._code_lang = ""
                cls_attr = attr_map.get("class", "")
                lang_m = re.search(r"language-([a-z0-9_+-]+)", cls_attr, re.IGNORECASE)
                if lang_m:
                    self._code_lang = lang_m.group(1).lower()
                self._pre_open_idx = len(self._out)
                self._out.append(f"\n\n```{self._code_lang}\n")
        elif tag_l == "code":
            self._in_code = True
            if self._pre_depth > 0 and not self._code_lang:
                cls_attr = attr_map.get("class", "")
                lang_m = re.search(r"language-([a-z0-9_+-]+)", cls_attr, re.IGNORECASE)
                if (
                    lang_m
                    and 0 <= self._pre_open_idx < len(self._out)
                    and self._out[self._pre_open_idx].startswith("\n\n```")
                ):
                    self._code_lang = lang_m.group(1).lower()
                    self._out[self._pre_open_idx] = f"\n\n```{self._code_lang}\n"
            elif self._pre_depth == 0:
                if self._link_href is not None:
                    self._link_text.append("`")
                elif self._in_cell:
                    self._cell_buf.append("`")
                else:
                    self._out.append("`")
        elif tag_l in ("p", "div", "section", "article"):
            if self._pre_depth == 0:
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
            self._flush_cell()
            self._flush_row()
            self._in_table_row = True
            self._table_cells = []
        elif tag_l in ("th", "td"):
            self._flush_cell()
            self._in_table_row = True
            self._in_cell = True
            self._cell_buf = []
        elif tag_l == "a" and self.include_links:
            self._flush_link()
            safe_href = _safe_http_url(attr_map.get("href", ""), self.base_url)
            if safe_href:
                self._link_href = safe_href
                self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._ignore_depth:
            if tag_l == self._ignore_tag:
                self._ignore_depth -= 1
                if self._ignore_depth == 0:
                    self._ignore_tag = ""
            elif tag_l in ("head", "body", "html") and (
                self._ignore_tag == "head" or self._ignore_tag in _AUTO_UNCLOSE_TAGS
            ):
                self._ignore_depth = 0
                self._ignore_tag = ""
            return

        if tag_l == "pre":
            if self._pre_depth > 0:
                self._pre_depth -= 1
                if self._pre_depth == 0:
                    self._code_lang = ""
                    self._pre_open_idx = -1
                    self._out.append("\n```\n\n")
        elif tag_l == "code":
            if self._pre_depth == 0 and self._in_code:
                if self._link_href is not None:
                    self._link_text.append("`")
                elif self._in_cell:
                    self._cell_buf.append("`")
                else:
                    self._out.append("`")
            self._in_code = False
        elif tag_l in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote"):
            self._flush_link()
            self._out.append("\n\n")
        elif tag_l in ("div", "section", "article", "li"):
            self._flush_link()
        elif tag_l in ("th", "td"):
            self._flush_cell()
        elif tag_l == "tr":
            self._flush_cell()
            self._flush_row()
        elif tag_l == "table":
            self._flush_cell()
            self._flush_row()
            self._out.append("\n")
        elif tag_l == "a" and self._link_href is not None:
            self._flush_link()

    def handle_data(self, data: str) -> None:
        if self._ignore_depth:
            return
        if self._link_href is not None:
            self._link_text.append(data)
            return
        if self._in_cell:
            self._cell_buf.append(data)
            return
        if self._pre_depth > 0:
            self._out.append(data)
        else:
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            self._out.append(collapsed)

    def _flush_cell(self) -> None:
        if self._in_cell:
            self._flush_link()
            cell_txt = re.sub(r"\s+", " ", "".join(self._cell_buf)).strip().replace("|", "\\|")
            self._table_cells.append(cell_txt)
            self._in_cell = False
            self._cell_buf = []

    def _flush_row(self) -> None:
        if self._in_table_row and self._table_cells:
            row_line = "| " + " | ".join(self._table_cells) + " |"
            self._out.append(row_line + "\n")
            if not self._table_header_done:
                sep = "| " + " | ".join("---" for _ in self._table_cells) + " |"
                self._out.append(sep + "\n")
                self._table_header_done = True
        self._in_table_row = False
        self._table_cells = []

    def _flush_link(self) -> None:
        if self._link_href is not None:
            label = re.sub(r"\s+", " ", "".join(self._link_text)).strip()
            if label:
                safe_label = label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
                md_link = f"[{safe_label}]({_escape_md_link_dest(self._link_href)})"
                if self._in_cell:
                    self._cell_buf.append(md_link)
                else:
                    self._out.append(md_link)
            self._link_href = None
            self._link_text = []

    def close(self) -> None:
        super().close()
        self._flush_link()
        self._flush_cell()
        self._flush_row()
        if self._pre_depth > 0:
            self._pre_depth = 0
            self._code_lang = ""
            self._pre_open_idx = -1
            self._out.append("\n```\n\n")

    def get_markdown(self) -> str:
        self._flush_link()
        self._flush_cell()
        self._flush_row()
        if self._pre_depth > 0:
            self._pre_depth = 0
            self._code_lang = ""
            self._pre_open_idx = -1
            self._out.append("\n```\n\n")
        raw = "".join(self._out)
        # Preserve blank lines inside fenced code blocks; collapse excessive blanks outside.
        lines = raw.split("\n")
        cleaned: list[str] = []
        in_fence = False
        blank_run = 0
        for line in lines:
            stripped = line.lstrip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                blank_run = 0
                cleaned.append(line)
                continue
            if in_fence:
                cleaned.append(line)
                continue
            if line.strip() == "":
                blank_run += 1
                if blank_run <= 1:
                    cleaned.append("")
            else:
                blank_run = 0
                cleaned.append(line)
        if in_fence:
            cleaned.append("```")
        return "\n".join(cleaned).strip()


def html_to_markdown_fallback(raw_html: str, *, base_url: str = "", include_links: bool = True) -> str:
    """Convert HTML to clean Markdown in O(n) linear time."""
    if not raw_html:
        return ""
    bounded = raw_html[:1_500_000]
    last_close, line_starts = _compute_unclosed_ignore_meta(bounded)
    parser = _LinearMarkdownHTMLParser(
        base_url=base_url,
        include_links=include_links,
        last_close_offsets=last_close,
        line_starts=line_starts,
    )
    try:
        parser.feed(bounded)
        parser.close()
    except Exception:  # noqa: BLE001
        return ""
    return parser.get_markdown()


def _strip_markdown_links_linear(text: str) -> str:
    """Replace inline ``![alt](url)`` and ``[label](url)`` with label text in O(n) time."""
    out: list[str] = []
    i = 0
    n = len(text)
    # Monotonic cached search indices (-2 = uninitialized, -1 = EOF miss) ensure strict O(n) worst case.
    next_cb = -2
    next_op = -2
    next_cp = -2
    while i < n:
        ch = text[i]
        is_img = ch == "!" and i + 1 < n and text[i + 1] == "["
        if is_img or ch == "[":
            label_start = i + 2 if is_img else i + 1
            if next_cb != -1 and next_cb < label_start:
                next_cb = text.find("]", label_start)
            close_bracket = next_cb
            if close_bracket != -1 and close_bracket + 1 < n and text[close_bracket + 1] == "(":
                if next_op != -1 and next_op < label_start:
                    next_op = text.find("[", label_start)
                has_nested_open = next_op != -1 and next_op < close_bracket
                if not has_nested_open:
                    paren_start = close_bracket + 2
                    if next_cp != -1 and next_cp < paren_start:
                        next_cp = text.find(")", paren_start)
                    close_paren = next_cp
                    if close_paren != -1 and close_paren > paren_start:
                        out.append(text[label_start:close_bracket])
                        i = close_paren + 1
                        continue
            if is_img:
                out.append("![")
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def markdown_to_plain_text(md_text: str) -> str:
    """Strip light Markdown punctuation while keeping code, tables, and readable prose."""
    if not md_text:
        return ""
    text = _strip_markdown_links_linear(md_text)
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
    _IGNORE_TAGS = frozenset({"script", "style", "noscript", "iframe", "template", "svg"})

    def __init__(
        self,
        base_url: str = "",
        *,
        last_close_offsets: dict[str, int] | None = None,
        line_starts: list[int] | None = None,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._last_close_offsets = last_close_offsets
        self._line_starts = line_starts or []
        self.links: list[str] = []
        self.images: list[str] = []
        self.favicon: str = ""
        self.title: str = ""
        self._social_title: str = ""
        self._seen_links: set[str] = set()
        self._seen_images: set[str] = set()
        self._in_title = False
        self._title_parts: list[str] = []
        self._title_buf_len = 0
        self._ignore_depth = 0
        self._ignore_tag = ""

    def _resolve_http(self, raw_url: str) -> str:
        return _safe_http_url(raw_url, self.base_url)

    def _finish_title(self) -> None:
        """Commit the buffered <title> text as the document title once, collapsing whitespace."""
        if not self.title:
            joined = " ".join("".join(self._title_parts).split())
            if joined:
                self.title = joined[: self._MAX_TITLE_CHARS]
        self._title_parts = []
        self._title_buf_len = 0

    def close(self) -> None:
        super().close()
        if self._in_title:
            self._in_title = False
            self._finish_title()
        if not self.title and self._social_title:
            self.title = self._social_title

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if self._ignore_depth:
            if tag_l == "body" and self._ignore_tag in _AUTO_UNCLOSE_TAGS:
                self._ignore_depth = 0
                self._ignore_tag = ""
            else:
                if tag_l == self._ignore_tag:
                    self._ignore_depth += 1
                return
        if tag_l in self._IGNORE_TAGS:
            if tag_l in _AUTO_UNCLOSE_TAGS and self._last_close_offsets is not None:
                last_close = self._last_close_offsets.get(tag_l, -1)
                if last_close == -1 or _parser_offset(self, self._line_starts) > last_close:
                    return
            self._ignore_depth = 1
            self._ignore_tag = tag_l
            return
        attr_map = _first_attrs(attrs)
        if tag_l == "title":
            # Only the first <title> in the document counts; nested duplicates
            # (common in malformed pages) must not overwrite it.
            if not self.title and not self._in_title:
                self._in_title = True
                self._title_parts = []
                self._title_buf_len = 0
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
            rel_tokens = attr_map.get("rel", "").lower().split()
            if "icon" in rel_tokens and not self.favicon:
                resolved = self._resolve_http(attr_map.get("href", ""))
                if resolved:
                    self.favicon = resolved
        elif tag_l == "meta":
            prop = attr_map.get("property", "").lower()
            meta_name = attr_map.get("name", "").lower()
            if prop == "og:image":
                resolved = self._resolve_http(attr_map.get("content", ""))
                if resolved and resolved not in self._seen_images and len(self.images) < 50:
                    self._seen_images.add(resolved)
                    self.images.append(resolved)
            elif not self._social_title and (
                prop in ("og:title", "twitter:title") or meta_name in ("twitter:title", "og:title")
            ):
                # Social-card titles are used only when no <title> was present.
                social_title = " ".join(attr_map.get("content", "").split())
                if social_title:
                    self._social_title = social_title[: self._MAX_TITLE_CHARS]

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if self._ignore_depth:
            if tag_l == self._ignore_tag:
                self._ignore_depth -= 1
                if self._ignore_depth == 0:
                    self._ignore_tag = ""
            elif tag_l in ("head", "body", "html") and self._ignore_tag in _AUTO_UNCLOSE_TAGS:
                self._ignore_depth = 0
                self._ignore_tag = ""
            return
        if tag_l == "title" and self._in_title:
            self._in_title = False
            self._finish_title()

    def handle_data(self, data: str) -> None:
        if self._ignore_depth:
            return
        if self._in_title and not self.title and self._title_buf_len < self._MAX_TITLE_CHARS * 4:
            take = data[: self._MAX_TITLE_CHARS * 4 - self._title_buf_len]
            self._title_parts.append(take)
            self._title_buf_len += len(take)


def extract_html_title(raw_html: str) -> str:
    """Return the document title from ``<title>`` (or an og/twitter title fallback).

    Single linear pass over a size-capped prefix, so callers that only need the
    title do not have to run full content extraction (trafilatura + asset scan)
    just to read ``<head>``.
    """
    if not raw_html:
        return ""
    bounded = raw_html[:200_000]
    last_close, line_starts = _compute_unclosed_ignore_meta(bounded)
    parser = _AssetAndLinkParser(last_close_offsets=last_close, line_starts=line_starts)
    with contextlib.suppress(Exception):
        parser.feed(bounded)
        parser.close()
    return parser.title


def extract_links_and_assets(raw_html: str, base_url: str = "") -> dict[str, Any]:
    """Extract safe HTTP(S) links, image URLs, favicon, and document title from raw HTML."""
    if not raw_html:
        return {"links": [], "images": [], "favicon": "", "title": ""}
    bounded = raw_html[:1_000_000]
    last_close, line_starts = _compute_unclosed_ignore_meta(bounded)
    parser = _AssetAndLinkParser(base_url=base_url, last_close_offsets=last_close, line_starts=line_starts)
    with contextlib.suppress(Exception):
        parser.feed(bounded)
        parser.close()
    favicon = parser.favicon
    if not favicon and base_url:
        with contextlib.suppress(ValueError):
            parsed = urllib.parse.urlsplit(base_url)
            if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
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

    bounded_html = raw_html[:1_500_000]
    traf = _get_trafilatura()
    if traf is not None:
        with contextlib.suppress(Exception):
            md_res = traf.extract(
                bounded_html,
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
                    bounded_html,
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
    fallback_md = ""
    if not md_text or len(md_text) < 250:
        fallback_md = html_to_markdown_fallback(bounded_html, base_url=url, include_links=include_links)
        if fallback_md and (not md_text or len(fallback_md) > len(md_text) * 1.5):
            md_text = fallback_md
            plain_text = ""
            method = "linear_markdown"

    if output_format == "text" and not plain_text and md_text:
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
_MAX_PDF_INPUT_BYTES = 16 * 1024 * 1024
_MAX_PDF_TOTAL_DECOMPRESSED_BYTES = 16 * 1024 * 1024
_MAX_PDF_STREAMS = 200
_MAX_PDF_PAGES = 100
_MAX_PDF_TIME_SEC = 3.0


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
            elif nxt == 0x0D:
                # Line continuation: \<CR><LF> or \<CR> yields nothing
                i += 3 if (i + 2 < n and raw[i + 2] == 0x0A) else 2
            elif nxt == 0x0A:
                # Line continuation: \<LF> yields nothing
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
    if out.startswith((b"\xfe\xff", b"\xff\xfe")):
        return out.decode("utf-16", errors="replace")
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin-1", errors="replace")


def _decode_pdf_hex_string(raw_hex: bytes) -> str:
    """Decode PDF hex string bytes inside angle brackets (supporting UTF-16BE/LE BOM)."""
    cleaned = re.sub(rb"\s+", b"", raw_hex)
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        out = bytes.fromhex(cleaned.decode("ascii"))
    except ValueError:
        return ""
    if out.startswith((b"\xfe\xff", b"\xff\xfe")):
        return out.decode("utf-16", errors="replace")
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return out.decode("latin-1", errors="replace")


def _iter_pdf_streams(bounded_data: bytes) -> Generator[tuple[bytes, bytes]]:
    """Yield (header_window, stream_bytes) pairs in linear time using bytes.find."""
    pos = 0
    n = len(bounded_data)
    while pos < n:
        idx = bounded_data.find(b"stream", pos)
        if idx == -1:
            break
        # Ensure standalone 'stream' keyword (not 'endstream' or identifier suffix)
        if idx > 0 and bounded_data[idx - 1 : idx].isalnum():
            pos = idx + 6
            continue
        after = idx + 6
        if after < n and bounded_data[after : after + 2] == b"\r\n":
            data_start = after + 2
        elif after < n and bounded_data[after : after + 1] in (b"\n", b"\r"):
            data_start = after + 1
        else:
            pos = after
            continue
        end_idx = bounded_data.find(b"endstream", data_start)
        if end_idx == -1:
            break
        stream_end = end_idx
        if stream_end >= data_start + 2 and bounded_data[stream_end - 2 : stream_end] == b"\r\n":
            stream_end -= 2
        elif stream_end >= data_start + 1 and bounded_data[stream_end - 1 : stream_end] in (b"\n", b"\r"):
            stream_end -= 1
        win_start = max(0, idx - 4096)
        dict_start = bounded_data.rfind(b"<<", win_start, idx)
        header = bounded_data[dict_start:idx] if dict_start != -1 else bounded_data[win_start:idx]
        yield header, bounded_data[data_start:stream_end]
        pos = end_idx + 9


_MAX_PDF_DECOMPRESSED_RATIO = 200
_PDF_HEX_BYTES = frozenset(b"0123456789ABCDEFabcdef \t\r\n\f\x00")
_PDF_HEX_ESCAPE_RE = re.compile(rb"#([0-9A-Fa-f]{2})")
_PDF_FILTER_ARRAY_RE = re.compile(rb"/Filter\s*\[([^\]]*)\]")
_PDF_FILTER_NAME_RE = re.compile(rb"/Filter\s*/([A-Za-z][A-Za-z0-9]*)")
_PDF_FILTER_TOKEN_RE = re.compile(rb"/([A-Za-z][A-Za-z0-9]*)")
_PDF_DECOMP_FILTERS = frozenset(
    {
        b"FlateDecode",
        b"Fl",
        b"LZWDecode",
        b"LZW",
        b"RunLengthDecode",
        b"RL",
        b"CCITTFaxDecode",
        b"CCF",
        b"JBIG2Decode",
    }
)
_PDF_NON_FLATE_DECOMP_FILTERS = frozenset(
    {
        b"LZWDecode",
        b"LZW",
        b"RunLengthDecode",
        b"RL",
        b"CCITTFaxDecode",
        b"CCF",
        b"JBIG2Decode",
    }
)


def _pdf_exceeds_decompression_limits(data: bytes, deadline: float) -> bool:
    """Pre-scan PDF Flate streams to guard pypdf/fitz against decompression bombs."""
    stream_count = 0
    total_decompressed = 0
    for header, stream_bytes in _iter_pdf_streams(data):
        if time.monotonic() > deadline:
            return True
        stream_count += 1
        if stream_count > _MAX_PDF_STREAMS:
            return True
        if b"<<" not in header:
            return True
        norm_header = _PDF_HEX_ESCAPE_RE.sub(lambda m: bytes([int(m.group(1), 16)]), header)
        has_flate = False
        filter_arr_m = _PDF_FILTER_ARRAY_RE.search(norm_header)
        if filter_arr_m is not None:
            raw_arr = filter_arr_m.group(1)
            if b"#" in raw_arr:
                return True
            tokens = _PDF_FILTER_TOKEN_RE.findall(raw_arr)
            decomp_tokens = [tok for tok in tokens if tok in _PDF_DECOMP_FILTERS]
            if len(decomp_tokens) > 1:
                return True
            if any(tok in _PDF_NON_FLATE_DECOMP_FILTERS for tok in tokens):
                return True
            has_flate = any(tok in (b"FlateDecode", b"Fl") for tok in tokens)
        else:
            filter_name_m = _PDF_FILTER_NAME_RE.search(norm_header)
            if filter_name_m is not None:
                tok = filter_name_m.group(1)
                if tok in _PDF_NON_FLATE_DECOMP_FILTERS:
                    return True
                has_flate = tok in (b"FlateDecode", b"Fl")
            elif b"/Filter" in norm_header:
                # Malformed or hex-broken /Filter entry: fail closed.
                return True
        if not has_flate:
            continue
        rem_budget = min(_MAX_PDF_STREAM_BYTES, _MAX_PDF_TOTAL_DECOMPRESSED_BYTES - total_decompressed)
        if rem_budget <= 0:
            return True
        try:
            decomp = zlib.decompressobj()
            out = decomp.decompress(stream_bytes, rem_budget + 1)
            if len(out) > rem_budget or decomp.unconsumed_tail:
                return True
            if (
                len(out) > 1_048_576
                and len(stream_bytes) > 0
                and (len(out) / len(stream_bytes)) > _MAX_PDF_DECOMPRESSED_RATIO
            ):
                return True
            total_decompressed += len(out)
        except zlib.error:
            continue
    return False


def _scan_pdf_text_operators(decoded: bytes, max_chars: int) -> list[str]:
    """Single-pass linear scanner extracting PDF Tj / ' / \" / TJ text in operator order."""
    chunks: list[str] = []
    total_chars = 0
    n = len(decoded)
    i = 0
    last_operand: tuple[str, bytes] | None = None
    in_array = False
    array_parts: list[tuple[str, bytes]] = []
    last_array: list[tuple[str, bytes]] | None = None

    def _decode_op(kind: str, raw: bytes) -> str:
        return _decode_pdf_literal_string(raw) if kind == "lit" else _decode_pdf_hex_string(raw)

    def _append_text(txt: str) -> bool:
        nonlocal total_chars
        cleaned = txt.strip()
        if not cleaned:
            return total_chars >= max_chars
        chunks.append(cleaned)
        total_chars += len(cleaned) + 1
        return total_chars >= max_chars

    while i < n and total_chars < max_chars:
        b = decoded[i]
        if b in (0x20, 0x09, 0x0D, 0x0A, 0x0C, 0x00):
            i += 1
            continue
        if b == 0x25:  # '%' comment to EOL
            nl_n = decoded.find(b"\n", i + 1)
            nl_r = decoded.find(b"\r", i + 1)
            if nl_n == -1 and nl_r == -1:
                break
            candidates = [p for p in (nl_n, nl_r) if p != -1]
            i = min(candidates) + 1
            continue
        if b == 0x28:  # '(' balanced literal string
            start = i + 1
            j = start
            depth = 1
            while j < n and depth > 0:
                cb = decoded[j]
                if cb == 0x5C and j + 1 < n:
                    j += 2
                    continue
                if cb == 0x28:
                    depth += 1
                elif cb == 0x29:
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if depth == 0:
                lit_raw = decoded[start:j]
                if in_array:
                    array_parts.append(("lit", lit_raw))
                else:
                    last_operand = ("lit", lit_raw)
                i = j + 1
            else:
                break
            continue
        if b == 0x3C:  # '<' hex string or '<<' dict
            if i + 1 < n and decoded[i + 1] == 0x3C:
                i += 2
                continue
            if i + 1 < n and decoded[i + 1] == 0x3E:
                i += 2
                continue
            end_hex = decoded.find(b">", i + 1, min(n, i + 65538))
            if end_hex != -1:
                hex_raw = decoded[i + 1 : end_hex]
                if all(hb in _PDF_HEX_BYTES for hb in hex_raw):
                    if in_array:
                        array_parts.append(("hex", hex_raw))
                    else:
                        last_operand = ("hex", hex_raw)
                i = end_hex + 1
            else:
                i += 1
            continue
        if b == 0x3E and i + 1 < n and decoded[i + 1] == 0x3E:  # '>>'
            i += 2
            continue
        if b == 0x5B:  # '['
            in_array = True
            array_parts = []
            i += 1
            continue
        if b == 0x5D:  # ']'
            in_array = False
            last_array = array_parts
            array_parts = []
            i += 1
            continue
        if b in (0x27, 0x22):  # "'" or '"' text-showing operators
            if not in_array and last_operand is not None:
                _append_text(_decode_op(last_operand[0], last_operand[1]))
                last_operand = None
            i += 1
            continue
        if (0x41 <= b <= 0x5A) or (0x61 <= b <= 0x7A):
            j = i + 1
            while j < n and (
                (0x41 <= decoded[j] <= 0x5A) or (0x61 <= decoded[j] <= 0x7A) or (0x30 <= decoded[j] <= 0x39)
            ):
                j += 1
            tok = decoded[i:j]
            if not in_array:
                if tok == b"Tj" and last_operand is not None:
                    _append_text(_decode_op(last_operand[0], last_operand[1]))
                    last_operand = None
                elif tok == b"TJ" and last_array is not None:
                    joined = "".join(_decode_op(k, raw) for k, raw in last_array)
                    _append_text(joined)
                    last_array = None
            i = j
            continue
        i += 1
    return chunks


def _extract_pdf_text_stdlib(data: bytes, max_chars: int, *, deadline: float | None = None) -> str:
    """Zero-dependency fallback PDF text extractor handling uncompressed and FlateDecode streams."""
    if max_chars <= 0 or not data:
        return ""
    eff_deadline = deadline if deadline is not None else (time.monotonic() + _MAX_PDF_TIME_SEC)
    if time.monotonic() > eff_deadline:
        return ""
    chunks: list[str] = []
    total_chars = 0
    total_decompressed = 0
    stream_count = 0
    bounded_data = data[:_MAX_PDF_INPUT_BYTES]

    for header, stream_bytes in _iter_pdf_streams(bounded_data):
        if stream_count >= _MAX_PDF_STREAMS or time.monotonic() > eff_deadline:
            break
        if total_decompressed >= _MAX_PDF_TOTAL_DECOMPRESSED_BYTES:
            break
        stream_count += 1
        rem_budget = min(_MAX_PDF_STREAM_BYTES, _MAX_PDF_TOTAL_DECOMPRESSED_BYTES - total_decompressed)
        if rem_budget <= 0:
            break
        decoded = stream_bytes[:rem_budget]
        if b"/FlateDecode" in header or b"/Fl" in header or b"BT" not in stream_bytes:
            with contextlib.suppress(zlib.error):
                cand = zlib.decompressobj().decompress(stream_bytes, rem_budget)
                if cand:
                    decoded = cand
        total_decompressed += len(decoded)
        if b"BT" not in decoded and b"Tj" not in decoded and b"TJ" not in decoded:
            continue
        op_chunks = _scan_pdf_text_operators(decoded, max_chars - total_chars)
        for txt in op_chunks:
            chunks.append(txt)
            total_chars += len(txt) + 1
            if total_chars >= max_chars:
                break
        if total_chars >= max_chars:
            break

    text = re.sub(r"[ \t]+", " ", " ".join(chunks)).strip()
    return text[:max_chars]


def extract_pdf_text(data: bytes, *, max_chars: int = 100_000) -> str:
    """Extract readable Markdown-formatted text from raw PDF bytes."""
    if not data or max_chars <= 0:
        return ""
    if len(data) > _MAX_PDF_INPUT_BYTES:
        return _extract_pdf_text_stdlib(data[:_MAX_PDF_INPUT_BYTES], max_chars=max_chars)
    deadline = time.monotonic() + _MAX_PDF_TIME_SEC

    if _pdf_exceeds_decompression_limits(data, deadline):
        return ""

    # 1. Try pypdf if installed
    with contextlib.suppress(ImportError, Exception):
        pypdf_mod = importlib.import_module("pypdf")
        reader = pypdf_mod.PdfReader(io.BytesIO(data))
        pages_out: list[str] = []
        total_len = 0
        for idx, page in enumerate(reader.pages, start=1):
            if idx > _MAX_PDF_PAGES or time.monotonic() > deadline:
                break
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
                if idx > _MAX_PDF_PAGES or time.monotonic() > deadline:
                    break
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
    return _extract_pdf_text_stdlib(data, max_chars=max_chars, deadline=deadline)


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
_PW_CAPTURED_GETADDRINFO: Callable[..., list[Any]] | None = None
_PW_ORIG_GETADDRINFO: Callable[..., list[Any]] = vars(socket).setdefault(
    "_sxng_ce_original_getaddrinfo",
    socket.getaddrinfo,
)


def _get_delegate_getaddrinfo() -> Callable[..., list[Any]]:
    with _PW_PIN_LOCK:
        captured = _PW_CAPTURED_GETADDRINFO
    if callable(captured) and captured is not _pw_pinned_getaddrinfo:
        return captured
    live = socket.getaddrinfo
    if callable(live) and live is not _pw_pinned_getaddrinfo:
        return live
    return _PW_ORIG_GETADDRINFO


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
            p_norm: Any = 80 if p_raw == "http" else 443 if p_raw == "https" else p_raw
            if p_norm in (None, pin_port, str(pin_port)):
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
    return _get_delegate_getaddrinfo()(host, port, *args, **kwargs)


@contextlib.contextmanager
def _pw_dns_pin(host: str, ips: list[str], port: int) -> Generator[None]:
    global _PW_PIN_REFCOUNT, _PW_CAPTURED_GETADDRINFO
    prev_pin = getattr(_PW_DNS_LOCAL, "pin", None)
    _PW_DNS_LOCAL.pin = {"host": _normalize_pin_host(host), "ips": ips, "port": port}
    with _PW_PIN_LOCK:
        if _PW_PIN_REFCOUNT == 0:
            # Capture the currently active hook (e.g. webapp.py's _safe_getaddrinfo) at 0 -> 1.
            _PW_CAPTURED_GETADDRINFO = (
                socket.getaddrinfo if socket.getaddrinfo is not _pw_pinned_getaddrinfo else _PW_ORIG_GETADDRINFO
            )
            socket.getaddrinfo = _pw_pinned_getaddrinfo
        _PW_PIN_REFCOUNT += 1
    try:
        yield
    finally:
        with _PW_PIN_LOCK:
            _PW_PIN_REFCOUNT = max(0, _PW_PIN_REFCOUNT - 1)
            if _PW_PIN_REFCOUNT == 0:
                if socket.getaddrinfo is _pw_pinned_getaddrinfo and _PW_CAPTURED_GETADDRINFO is not None:
                    socket.getaddrinfo = _PW_CAPTURED_GETADDRINFO
                _PW_CAPTURED_GETADDRINFO = None
        if prev_pin is None:
            if hasattr(_PW_DNS_LOCAL, "pin"):
                delattr(_PW_DNS_LOCAL, "pin")
        else:
            _PW_DNS_LOCAL.pin = prev_pin


def _origin_key(url: str) -> tuple[str, str, int]:
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    host = _normalize_pin_host(parsed.hostname)
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _coerce_pw_timeout(raw: float, default: float = 8.0) -> float:
    try:
        val = float(raw)
    except TypeError, ValueError, OverflowError:
        return default
    if not (val > 0 and val < float("inf")):
        return default
    return max(0.5, min(val, 30.0))


def _pinned_fetch_for_playwright(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    timeout_sec: float = 8.0,
    client: Any = None,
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
    deadline = time.monotonic() + _coerce_pw_timeout(timeout_sec)
    current = url
    req_headers = {
        k: v
        for k, v in (headers or {}).items()
        if k.lower() not in ("host", "content-length", "connection", "transfer-encoding", "accept-encoding")
    }
    req_headers["Accept-Encoding"] = "identity"
    sensitive_headers = frozenset(
        {
            "authorization",
            "cookie",
            "proxy-authorization",
            "x-api-key",
            "x-subscription-token",
            "x-goog-api-key",
        }
    )

    def _decompress_bounded(raw_iter: Any, content_encoding: str) -> bytes | None:
        enc = content_encoding.strip().lower()
        chunks: list[bytes] = []
        total = 0
        if enc in ("", "identity"):
            for ch in raw_iter:
                total += len(ch)
                if total > max_bytes or time.monotonic() > deadline:
                    return None
                chunks.append(ch)
            return b"".join(chunks)
        if enc in ("gzip", "x-gzip"):
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif enc == "deflate":
            decomp = zlib.decompressobj(zlib.MAX_WBITS)
        else:
            # Fail closed on unsupported encodings without bounded decoder (e.g. br/zstd)
            return None
        raw_total = 0
        try:
            chunk_idx = 0
            for ch in raw_iter:
                if time.monotonic() > deadline:
                    return None
                if not ch:
                    continue
                raw_total += len(ch)
                if raw_total > max_bytes:
                    return None
                try:
                    out = decomp.decompress(ch, max_bytes - total + 1)
                except zlib.error:
                    if enc == "deflate" and chunk_idx == 0:
                        decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                        out = decomp.decompress(ch, max_bytes - total + 1)
                    else:
                        return None
                chunk_idx += 1
                total += len(out)
                if total > max_bytes or decomp.unconsumed_tail:
                    return None
                chunks.append(out)
            tail = decomp.flush(max_bytes - total + 1)
            total += len(tail)
            if total > max_bytes:
                return None
            chunks.append(tail)
            return b"".join(chunks)
        except zlib.error:
            return None

    def _run_with_client(active_client: Any) -> tuple[int, dict[str, str], bytes] | None:
        nonlocal current, req_headers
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
                addr_info = _get_delegate_getaddrinfo()(host, port)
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
                    active_client.stream(eff_method, current, headers=req_headers, timeout=rem) as resp,
                ):
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location")
                        if not loc:
                            return None
                        nxt = urllib.parse.urljoin(current, loc.strip())
                        cur_origin = _origin_key(current)
                        nxt_origin = _origin_key(nxt)
                        if cur_origin[0] == "https" and nxt_origin[0] == "http":
                            return None
                        if nxt_origin != cur_origin:
                            req_headers = {k: v for k, v in req_headers.items() if k.lower() not in sensitive_headers}
                        current = nxt
                        continue
                    body_bytes = _decompress_bounded(resp.iter_raw(), resp.headers.get("content-encoding", ""))
                    if body_bytes is None:
                        return None
                    resp_headers = {
                        k: v
                        for k, v in resp.headers.items()
                        if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
                    }
                    return resp.status_code, resp_headers, body_bytes
            except httpx_mod.HTTPError, OSError, ValueError:
                return None
        return None

    if client is not None:
        return _run_with_client(client)
    with httpx_mod.Client(
        follow_redirects=False,
        trust_env=False,
        limits=httpx_mod.Limits(max_keepalive_connections=0, max_connections=16),
    ) as owned_client:
        return _run_with_client(owned_client)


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
        httpx_mod = importlib.import_module("httpx")
    except ImportError:
        return ""
    if httpx_mod is None or not hasattr(httpx_mod, "Client"):
        return ""

    eff_timeout = _coerce_pw_timeout(timeout_sec)
    deadline = time.monotonic() + eff_timeout
    chromium_args = [
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        "--disable-dns-prefetch",
        "--disable-features=AsyncDns,DnsOverHttps",
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        "--disable-webrtc",
        "--disable-background-networking",
    ]
    try:
        with (
            httpx_mod.Client(
                follow_redirects=False,
                trust_env=False,
                limits=httpx_mod.Limits(max_keepalive_connections=0, max_connections=16),
            ) as http_client,
            pw_sync.sync_playwright() as p,
        ):
            browser = p.chromium.launch(headless=True, args=chromium_args)
            try:
                context = browser.new_context(ignore_https_errors=False, service_workers="block")
                try:
                    if hasattr(context, "route_websocket"):
                        context.route_websocket("**/*", lambda ws: ws.close())

                    def _route_guard(route: Any) -> None:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            route.abort()
                            return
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
                            timeout_sec=rem,
                            client=http_client,
                        )
                        if fetched is None:
                            route.abort()
                            return
                        status_code, resp_headers, body_bytes = fetched
                        route.fulfill(status=status_code, headers=resp_headers, body=body_bytes)

                    context.route("**/*", _route_guard)
                    page = context.new_page()
                    if hasattr(page, "on"):
                        page.on("popup", lambda popup_page: popup_page.close())
                    page.goto(url, wait_until="networkidle", timeout=int(max(1000, eff_timeout * 1000)))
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

    # Fast path for ISO 8601 (handling trailing TZ abbreviations such as JST/EST/GMT)
    explicit_tz: timezone | None = None
    tz_m = _TRAILING_TZ_ABBREV_RE.search(s)
    iso_base = s
    if tz_m:
        abbr = tz_m.group(1)
        if abbr in _TZ_ABBREVS:
            explicit_tz = _TZ_ABBREVS[abbr]
            iso_base = s[: tz_m.start()].strip()
    iso_cand = iso_base.replace("Z", "+00:00")
    with contextlib.suppress(ValueError, OverflowError):
        dt = datetime.fromisoformat(iso_cand)
        if dt.tzinfo is not None:
            return dt.astimezone(UTC)
        return dt.replace(tzinfo=explicit_tz or UTC).astimezone(UTC)

    m = _ISO_DATE_RE.match(iso_base)
    if m:
        try:
            yr, mo, dy = int(m.group(1)), int(m.group(2)), int(m.group(3))
            hr = int(m.group(4) or 0)
            mn = int(m.group(5) or 0)
            sc = int(m.group(6) or 0)
            return datetime(yr, mo, dy, hr, mn, sc, tzinfo=explicit_tz or UTC).astimezone(UTC)
        except ValueError, OverflowError:
            pass

    # CJK numeric dates like 2025年3月14日
    cjk_m = re.search(r"(20\d{2}|19\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", s)
    if cjk_m:
        try:
            return datetime(int(cjk_m.group(1)), int(cjk_m.group(2)), int(cjk_m.group(3)), tzinfo=UTC)
        except ValueError, OverflowError:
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
    """Extract (published_at, updated_at) ISO strings from JSON-LD script blocks in O(n) time."""
    if not raw_html:
        return None, None
    bounded = raw_html[:500_000]
    low = bounded.lower()
    if "ld+json" not in low:
        return None, None
    pub_iso: str | None = None
    mod_iso: str | None = None
    visited = 0
    max_nodes = 5000
    pos = 0
    n = len(low)

    while pos < n:
        start = low.find("<script", pos)
        if start == -1:
            break
        after_name = start + 7
        if after_name >= n or not (low[after_name].isspace() or low[after_name] == ">"):
            pos = after_name
            continue
        tag_end = low.find(">", after_name)
        if tag_end == -1:
            break
        open_attrs = low[after_name:tag_end]
        pos = tag_end + 1
        if "ld+json" not in open_attrs or not _JSONLD_TYPE_RE.search(open_attrs):
            continue
        close_search = pos
        close_idx = -1
        while close_search < n:
            cand_close = low.find("</script", close_search)
            if cand_close == -1:
                break
            after_close = cand_close + 8
            if after_close >= n or low[after_close].isspace() or low[after_close] in (">", "/"):
                close_idx = cand_close
                break
            close_search = after_close
        if close_idx == -1:
            break
        body = bounded[pos:close_idx].strip()
        close_gt = low.find(">", close_idx + 8)
        pos = close_gt + 1 if close_gt != -1 else n
        if not body:
            continue
        with contextlib.suppress(json.JSONDecodeError, TypeError, ValueError, RecursionError):
            parsed = json.loads(body)
            stack: list[Any] = [parsed]
            while stack and visited < max_nodes:
                node = stack.pop()
                visited += 1
                if isinstance(node, dict):
                    if not pub_iso:
                        for k in ("datePublished", "dateCreated", "uploadDate"):
                            v = node.get(k)
                            if isinstance(v, str) and v.strip():
                                cand = normalize_date_to_iso(v.strip())
                                if cand:
                                    pub_iso = cand
                                    break
                    if not mod_iso:
                        v = node.get("dateModified")
                        if isinstance(v, str) and v.strip():
                            cand = normalize_date_to_iso(v.strip())
                            if cand:
                                mod_iso = cand
                    if pub_iso and mod_iso:
                        break
                    for child in reversed(list(node.values())):
                        if isinstance(child, (dict, list)):
                            stack.append(child)
                elif isinstance(node, list):
                    for item in reversed(node):
                        if isinstance(item, (dict, list)):
                            stack.append(item)
        if pub_iso and mod_iso:
            break

    return pub_iso, mod_iso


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
    tokens.extend(t for t in _WORD_RE.findall(non_cjk) if any(ch.isalnum() for ch in t))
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
        digest = hashlib.blake2b(tok.encode("utf-8", errors="replace"), digest_size=8).digest()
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
