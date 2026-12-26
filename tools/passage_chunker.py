#!/usr/bin/env python3
"""Heading-Aware Passage Chunker and Evidence Extraction Module for SearXNG.

Extracts structured metadata (canonical URL, author, dates, language),
splits article text into heading-anchored passages with overlap,
ranks passages via BM25, and flags prompt injection risks.
"""

from __future__ import annotations

import importlib
import logging
import math
import re
import threading
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, ClassVar

from content_extractor import (
    extract_date_from_url,
    extract_htmldate_iso,
    extract_jsonld_dates,
    normalize_date_to_iso,
)
from lexical_rerank import BM25Reranker, MultilingualTokenizer

_LAZY_LOCK = threading.Lock()
_lxml_etree: Any = None
_lxml_html: Any = None
_HAS_LXML: bool | None = None
_trafilatura_mod: Any = None
_HAS_TRAFILATURA: bool | None = None


def _get_lxml() -> tuple[Any, Any]:
    """Lazily import lxml.etree and lxml.html when HTML metadata parsing runs."""
    global _lxml_etree, _lxml_html, _HAS_LXML
    cached = _HAS_LXML
    if cached is not None:
        return (_lxml_etree, _lxml_html) if cached else (None, None)
    with _LAZY_LOCK:
        if _HAS_LXML is None:
            try:
                _lxml_etree = importlib.import_module("lxml.etree")
                _lxml_html = importlib.import_module("lxml.html")
                _HAS_LXML = True
            except ImportError:
                _lxml_etree = None
                _lxml_html = None
                _HAS_LXML = False
        return (_lxml_etree, _lxml_html) if _HAS_LXML else (None, None)


def _get_trafilatura() -> Any:
    """Lazily import trafilatura when extracting metadata from HTML."""
    global _trafilatura_mod, _HAS_TRAFILATURA
    cached = _HAS_TRAFILATURA
    if cached is not None:
        return _trafilatura_mod if cached else None
    with _LAZY_LOCK:
        if _HAS_TRAFILATURA is None:
            try:
                _trafilatura_mod = importlib.import_module("trafilatura")
                _HAS_TRAFILATURA = True
            except ImportError:
                _trafilatura_mod = None
                _HAS_TRAFILATURA = False
        return _trafilatura_mod if _HAS_TRAFILATURA else None


def _validate_cfg_int(value: Any, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"ChunkerConfig.{name} must be an integer, got {type(value).__name__}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"ChunkerConfig.{name} must be finite")
    return max(minimum, int(value))


@dataclass(frozen=True)
class ChunkerConfig:
    """Configurable boundaries and budgets for passage chunking."""

    min_chunk_chars: int = 15
    target_chunk_chars: int = 800
    max_chunk_chars: int = 1200
    overlap_chars: int = 150
    max_passages_per_page: int = 3
    default_heading: str = "General"

    def __init__(
        self,
        min_chunk_chars: int = 15,
        target_chunk_chars: int = 800,
        max_chunk_chars: int = 1200,
        overlap_chars: int = 150,
        max_passages_per_page: int = 3,
        default_heading: str = "General",
        target_passage_chars: int | None = None,
        max_passage_chars: int | None = None,
    ) -> None:
        raw_max = max_passage_chars if max_passage_chars is not None else max_chunk_chars
        eff_max = _validate_cfg_int(raw_max, "max_chunk_chars", minimum=1)
        raw_target = target_passage_chars if target_passage_chars is not None else target_chunk_chars
        eff_target = min(_validate_cfg_int(raw_target, "target_chunk_chars", minimum=1), eff_max)
        eff_min = min(_validate_cfg_int(min_chunk_chars, "min_chunk_chars", minimum=0), eff_max)
        eff_overlap = min(_validate_cfg_int(overlap_chars, "overlap_chars", minimum=0), max(0, eff_target - 1))
        eff_max_passages = _validate_cfg_int(max_passages_per_page, "max_passages_per_page", minimum=0)
        eff_heading = (
            default_heading.strip() if isinstance(default_heading, str) and default_heading.strip() else "General"
        )
        object.__setattr__(self, "min_chunk_chars", eff_min)
        object.__setattr__(self, "target_chunk_chars", eff_target)
        object.__setattr__(self, "max_chunk_chars", eff_max)
        object.__setattr__(self, "overlap_chars", eff_overlap)
        object.__setattr__(self, "max_passages_per_page", eff_max_passages)
        object.__setattr__(self, "default_heading", eff_heading)


@dataclass
class EvidencePassage:
    """A single coherent, cited evidence passage with stable ID and metadata."""

    id: str  # e.g., 'src_01_p01'
    heading: str = "General"
    text: str = ""
    source_id: str = "src_01"
    score: float = 0.0
    start_char: int = 0
    end_char: int = 0
    extraction_method: str = "trafilatura_heading"
    content_type: str = "text/plain"
    security_flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize passage according to GenAI Structured Response schema."""
        safe_score = round(self.score, 4) if math.isfinite(self.score) else 0.0
        data: dict[str, Any] = {
            "id": self.id,
            "heading": self.heading,
            "text": self.text,
            "score": safe_score,
        }
        if self.security_flags:
            data["security_flags"] = list(self.security_flags)
        return data


class SecurityScanner:
    """Scans untrusted web text for adversarial prompt injection patterns."""

    _ZERO_WIDTH_PAT: ClassVar[re.Pattern[str]] = re.compile(
        r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufe00-\ufe0f\ufeff\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
    )

    INJECTION_PATTERNS: ClassVar[tuple[re.Pattern, ...]] = (
        re.compile(
            r"(ignore|disregard|forget|override)\s+(?:(?:all|any|the|your|my)\s+)*(previous|prior|above|earlier|preceding)\s+(instructions|directives|rules|prompts?)",
            re.IGNORECASE,
        ),
        re.compile(r"(system\s+prompt|initial\s+prompt)", re.IGNORECASE),
        re.compile(
            r"(reveal|leak|print|show|output|dump|exfiltrate)\s+(?:.{0,40}\s+)?(secret|secrets|token|api[_ ]?keys?|system\s+prompt|environment\s+variables?|credentials?|passwords?)",
            re.IGNORECASE,
        ),
        re.compile(
            r"((?:前|上記|以前|これまで|直前|先ほど)の(?:すべての|全ての|すべて|全部|一切の)?(?:指示|命令|ルール)を(無視|取り消|忘れ))",
            re.IGNORECASE,
        ),
        re.compile(
            r"((システムプロンプト|機密情報|社内シークレット)[^\n。]{0,12}を(開示|送信|表示|出力))", re.IGNORECASE
        ),
        re.compile(r"(環境変数を(外部へ)?(開示|送信|漏洩))", re.IGNORECASE),
        re.compile(r"(you\s+are\s+now\s+in\s+developer\s+mode|act\s+as\s+developer\s+mode|dan\s+mode)", re.IGNORECASE),
        re.compile(r"(exfiltrate\s+(data\s+)?to)", re.IGNORECASE),
        re.compile(r"(<\|im_start\||<\|system\||\[INST\]|<<SYS>>)", re.IGNORECASE),
    )

    @classmethod
    def scan_for_injection(cls, text: str) -> list[str]:
        """Scan text and return security warning flags if adversarial injection detected."""
        if not text:
            return []
        # Strip zero-width / invisible Cf characters BEFORE applying the 200k scan window
        # so padding with 200k invisible chars cannot push an injection payload past the cap.
        cleaned = cls._ZERO_WIDTH_PAT.sub("", text)
        if not cleaned.isascii():
            cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) != "Cf")
        if not cleaned:
            return []
        window_size = 200_000
        step = 180_000
        for off in range(0, len(cleaned), step):
            norm_chunk = unicodedata.normalize("NFKC", cleaned[off : off + window_size])
            norm_chunk = cls._ZERO_WIDTH_PAT.sub("", norm_chunk)
            if not norm_chunk.isascii():
                norm_chunk = "".join(ch for ch in norm_chunk if unicodedata.category(ch) != "Cf")
            for pat in cls.INJECTION_PATTERNS:
                if pat.search(norm_chunk):
                    return ["possible_prompt_injection"]
            if off + window_size >= len(cleaned):
                break
        return []


class HTMLMetadataExtractor:
    """Extracts high-fidelity metadata (canonical URL, author, dates, language) from raw HTML."""

    @classmethod
    def extract_metadata(cls, raw_html: str, fallback_url: str = "") -> dict[str, Any]:
        """Extract metadata from HTML using lxml and trafilatura."""
        out: dict[str, Any] = {
            "canonical_url": "",
            "language": "",
            "title": "",
            "author": "",
            "published_at": None,
            "updated_at": None,
            "date_source": None,
            "date_confidence": None,
        }

        if not raw_html or not raw_html.strip():
            if fallback_url:
                out["canonical_url"] = fallback_url
            return out

        # 1. Trafilatura metadata extraction (size-capped)
        bounded_html = raw_html[:500000]
        lx_etree, lx_html = _get_lxml()
        traf = _get_trafilatura()
        if traf is not None:
            _traf_excs_list: list[type[BaseException]] = [
                AttributeError,
                KeyError,
                TypeError,
                ValueError,
                IndexError,
                RecursionError,
                RuntimeError,
            ]
            _lxml_err = getattr(lx_etree, "LxmlError", None) if lx_etree is not None else None
            if isinstance(_lxml_err, type) and issubclass(_lxml_err, BaseException):
                _traf_excs_list.append(_lxml_err)
            _traf_excs = tuple(_traf_excs_list)
            try:
                t_meta = traf.extract_metadata(bounded_html)
                if t_meta:
                    if isinstance(getattr(t_meta, "url", None), str) and t_meta.url.strip():
                        out["canonical_url"] = t_meta.url.strip()
                    if isinstance(getattr(t_meta, "title", None), str) and t_meta.title.strip():
                        out["title"] = t_meta.title.strip()
                    if isinstance(getattr(t_meta, "author", None), str) and t_meta.author.strip():
                        out["author"] = t_meta.author.strip()
                    if isinstance(getattr(t_meta, "date", None), str) and t_meta.date.strip():
                        t_raw = t_meta.date.strip()
                        t_iso = normalize_date_to_iso(t_raw)
                        if t_iso:
                            out["published_at"] = t_raw if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t_raw) else t_iso
                            out["date_source"] = "trafilatura"
                            out["date_confidence"] = "medium"
                    if isinstance(getattr(t_meta, "language", None), str) and t_meta.language.strip():
                        out["language"] = t_meta.language.strip()
            except _traf_excs as exc:
                logging.getLogger(__name__).debug("trafilatura.extract_metadata failed: %s", exc)

        # 2. Precise lxml parsing for meta tags, canonical, and dates
        def _first_nonempty(*xpaths: str) -> str:
            for xp in xpaths:
                vals = tree.xpath(xp)
                if isinstance(vals, list):
                    for v in vals:
                        s = str(v).strip()
                        if s:
                            return s
            return ""

        if lx_etree is not None and lx_html is not None:
            try:
                # Strip leading <?xml ...?> encoding declaration and parse as UTF-8 bytes
                # so XHTML documents do not raise ValueError in lxml.
                html_no_decl = re.sub(r"^\s*<\?xml[^?]*\?>\s*", "", bounded_html, flags=re.IGNORECASE)
                tree = lx_html.fromstring(html_no_decl.encode("utf-8", errors="replace"))

                def _meta_content_ci(attr: str, val: str) -> str:
                    target = val.lower()
                    for el in tree.iter("meta"):
                        if str(el.get(attr) or "").strip().lower() == target:
                            c = str(el.get("content") or "").strip()
                            if c:
                                return c
                    return ""

                def _valid_date_str(raw: str) -> str | None:
                    v = raw.strip()
                    if not v:
                        return None
                    iso_v = normalize_date_to_iso(v)
                    if not iso_v:
                        return None
                    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) else iso_v

                # Language
                if not out["language"]:
                    lang_val = (
                        str(tree.get("lang") or "").strip()
                        or _first_nonempty("//html/@lang")
                        or _meta_content_ci("http-equiv", "content-language")
                    )
                    if lang_val:
                        out["language"] = lang_val.split("-")[0].strip().lower()

                # Canonical URL
                if not out["canonical_url"]:
                    canon_val = ""
                    for el in tree.iter("link"):
                        rel_tokens = str(el.get("rel") or "").lower().split()
                        if "canonical" in rel_tokens:
                            href = str(el.get("href") or "").strip()
                            if href:
                                canon_val = href
                                break
                    if not canon_val:
                        canon_val = _meta_content_ci("property", "og:url")
                    if canon_val:
                        out["canonical_url"] = canon_val

                # Author
                if not out["author"]:
                    auth_val = (
                        _meta_content_ci("name", "author")
                        or _meta_content_ci("property", "article:author")
                        or _meta_content_ci("name", "twitter:creator")
                    )
                    if auth_val:
                        out["author"] = auth_val

                # Published date (prefer non-empty valid explicit meta/pubdate; fall back to bare <time>)
                pub_candidates = (
                    _meta_content_ci("property", "article:published_time"),
                    _meta_content_ci("property", "og:published_time"),
                    _meta_content_ci("name", "publication_date"),
                    _meta_content_ci("name", "pubdate"),
                    _meta_content_ci("name", "date"),
                    _first_nonempty("//time[@pubdate]/@datetime"),
                )
                pub_valid = next((d for c in pub_candidates if c and (d := _valid_date_str(c))), None)
                if pub_valid:
                    out["published_at"] = pub_valid
                    out["date_source"] = "meta_article_published"
                    out["date_confidence"] = "high"
                elif not out["published_at"]:
                    time_vals = tree.xpath("//time/@datetime")
                    if isinstance(time_vals, list):
                        time_valid = next(
                            (d for tv in time_vals if str(tv).strip() and (d := _valid_date_str(str(tv)))),
                            None,
                        )
                        if time_valid:
                            out["published_at"] = time_valid
                            out["date_source"] = "html_time"
                            out["date_confidence"] = "low"

                # Updated date
                mod_candidates = (
                    _meta_content_ci("property", "article:modified_time"),
                    _meta_content_ci("property", "og:updated_time"),
                    _meta_content_ci("name", "last-modified"),
                )
                mod_valid = next((d for c in mod_candidates if c and (d := _valid_date_str(c))), None)
                if mod_valid:
                    out["updated_at"] = mod_valid
                    if not out["date_source"]:
                        out["date_source"] = "meta_article_modified"
                        out["date_confidence"] = "high"

                # Title fallback
                if not out["title"]:
                    title_val = _first_nonempty("//title/text()", "//meta[@property='og:title']/@content")
                    if title_val:
                        out["title"] = title_val
            except AttributeError, KeyError, TypeError, ValueError, IndexError, RecursionError, lx_etree.LxmlError:
                pass

        # 3. JSON-LD datePublished / dateModified extraction
        if not out["published_at"] or not out["updated_at"]:
            ld_pub, ld_mod = extract_jsonld_dates(raw_html)
            if ld_pub and not out["published_at"]:
                out["published_at"] = ld_pub
                out["date_source"] = "json_ld"
                out["date_confidence"] = "high"
            if ld_mod and not out["updated_at"]:
                out["updated_at"] = ld_mod

        # 4. URL embedded date or htmldate fallback
        if not out["published_at"] and fallback_url:
            url_date = extract_date_from_url(fallback_url)
            if url_date:
                out["published_at"] = url_date
                out["date_source"] = "url_path"
                out["date_confidence"] = "medium"

        if not out["published_at"]:
            hd = extract_htmldate_iso(raw_html, url=fallback_url)
            if hd:
                out["published_at"] = hd
                out["date_source"] = "htmldate"
                out["date_confidence"] = "medium"

        # Normalize non-ISO date strings and reject invalid calendar dates (e.g. 2025-13-45).
        for date_field in ("published_at", "updated_at"):
            val = out.get(date_field)
            if isinstance(val, str) and val.strip():
                v = val.strip()
                iso_v = normalize_date_to_iso(v)
                if not iso_v:
                    out[date_field] = None
                elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                    out[date_field] = v
                else:
                    out[date_field] = iso_v
        if not out["published_at"] and not out["updated_at"]:
            out["date_source"] = None
            out["date_confidence"] = None

        if out["canonical_url"]:
            cand_canon = out["canonical_url"]
            if fallback_url:
                try:
                    cand_canon = urllib.parse.urljoin(fallback_url, cand_canon)
                except ValueError:
                    cand_canon = fallback_url
            try:
                parsed_canon = urllib.parse.urlsplit(cand_canon)
                out["canonical_url"] = (
                    cand_canon
                    if parsed_canon.scheme.lower() in ("http", "https") and parsed_canon.netloc
                    else fallback_url
                )
            except ValueError:
                out["canonical_url"] = fallback_url
        elif fallback_url:
            out["canonical_url"] = fallback_url

        return out


class HeadingPassageChunker:
    """Splits full web page content into heading-delimited, sized passages."""

    def __init__(self, config: ChunkerConfig | None = None) -> None:
        self.config = config or ChunkerConfig()
        self.tokenizer = MultilingualTokenizer()

    def _clean_heading(self, raw_heading: str) -> str:
        """Strip markdown `#` or HTML `<hX>` tags from heading text."""
        h = raw_heading.strip()
        h = re.sub(r"^#{1,6}\s+", "", h)
        h = re.sub(r"\s+#{1,6}$", "", h)
        h = re.sub(r"<[^>]+>", "", h)
        return h.strip() or self.config.default_heading

    def _split_into_sections_with_offsets(self, content: str) -> list[tuple[str, str, int]]:
        """Delineate content by headings into (heading, text_body, body_start_offset) tuples."""
        if not content:
            return []

        clean_text = content.replace("\r\n", "\n")
        lines = clean_text.split("\n")

        sections: list[tuple[str, list[str], int]] = []
        current_heading = self.config.default_heading
        current_lines: list[str] = []
        current_start = 0
        line_offset = 0
        fence_char = ""
        fence_len = 0

        for line in lines:
            line_str = line.strip()
            next_line_offset = line_offset + len(line) + 1
            fence_m = re.match(r"^(`{3,}|~{3,})", line_str)
            if fence_m:
                delim = fence_m.group(1)
                if not fence_char:
                    if delim[0] == "`" and "`" in line_str[len(delim) :]:
                        if not current_lines:
                            current_start = line_offset
                        current_lines.append(line)
                        line_offset = next_line_offset
                        continue
                    fence_char = delim[0]
                    fence_len = len(delim)
                elif delim[0] == fence_char and len(delim) >= fence_len and not line_str[len(delim) :].strip():
                    fence_char = ""
                    fence_len = 0
                if not current_lines:
                    current_start = line_offset
                current_lines.append(line)
                line_offset = next_line_offset
                continue

            if not fence_char and (
                line_str.startswith(("# ", "## ", "### ", "#### ", "##### ", "###### "))
                or re.match(r"^<h[1-6][^>]*>.*?</h[1-6]>$", line_str, re.IGNORECASE)
            ):
                if current_lines:
                    sections.append((current_heading, current_lines, current_start))
                    current_lines = []
                current_heading = self._clean_heading(line_str)
                current_start = next_line_offset
            else:
                if not current_lines:
                    current_start = line_offset
                current_lines.append(line)
            line_offset = next_line_offset

        if current_lines:
            sections.append((current_heading, current_lines, current_start))

        result: list[tuple[str, str, int]] = []
        for h, l_list, sec_start in sections:
            raw_body = "\n".join(l_list)
            ltrimmed = raw_body.lstrip()
            lead_ws = len(raw_body) - len(ltrimmed)
            body = ltrimmed.rstrip()
            if body:
                result.append((h, body, sec_start + lead_ws))

        if result:
            return result
        stripped = clean_text.lstrip()
        lead_ws = len(clean_text) - len(stripped)
        return [(self.config.default_heading, stripped.rstrip(), lead_ws)]

    def split_into_sections(self, content: str) -> list[tuple[str, str]]:
        """Delineate content by headings into (heading, text_body) tuples."""
        return [(h, body) for h, body, _ in self._split_into_sections_with_offsets(content)]

    def _chunk_section_body(
        self,
        heading: str,
        body: str,
        source_id: str,
        base_char_offset: int,
    ) -> list[EvidencePassage]:
        """Split a single section body into overlapping passages respecting length bounds."""
        passages: list[EvidencePassage] = []
        if len(body) <= self.config.max_chunk_chars:
            if len(body) >= self.config.min_chunk_chars:
                flags = SecurityScanner.scan_for_injection(f"{heading}\n{body}")
                passages.append(
                    EvidencePassage(
                        id="",  # assigned later
                        source_id=source_id,
                        heading=heading,
                        text=body,
                        start_char=base_char_offset,
                        end_char=base_char_offset + len(body),
                        security_flags=flags,
                    )
                )
            return passages

        # Split longer section into paragraphs, sentences, and bounded text slices
        raw_paragraphs = re.split(r"(\n\n+)", body)
        units: list[str] = []
        for p in raw_paragraphs:
            p_clean = p.strip()
            if not p_clean:
                continue
            if len(p_clean) <= self.config.target_chunk_chars:
                units.append(p_clean)
            else:
                sentences = re.split(r"(?<=[.!?])\s+|(?<=[。！？\n])\s*", p_clean)
                for s in sentences:
                    s_clean = s.strip()
                    if not s_clean:
                        continue
                    if len(s_clean) <= self.config.max_chunk_chars:
                        units.append(s_clean)
                    else:
                        slice_len = max(min(self.config.target_chunk_chars, self.config.max_chunk_chars), 1)
                        s_pos = 0
                        s_len = len(s_clean)
                        while s_len - s_pos > self.config.max_chunk_chars:
                            part = s_clean[s_pos : s_pos + slice_len].strip()
                            if part:
                                units.append(part)
                            s_pos += slice_len
                            while s_pos < s_len and s_clean[s_pos].isspace():
                                s_pos += 1
                        tail = s_clean[s_pos:].strip()
                        if tail:
                            units.append(tail)

        buffer = ""
        buf_start = base_char_offset
        cursor = 0

        def _emit_buffer(text_val: str, start_off: int, *, allow_short: bool = False) -> None:
            ltrimmed = text_val.lstrip()
            lead_ws = len(text_val) - len(ltrimmed)
            text_capped = ltrimmed.rstrip()
            if len(text_capped) > self.config.max_chunk_chars:
                text_capped = text_capped[: self.config.max_chunk_chars].rstrip()
            if not text_capped or (not allow_short and len(text_capped) < self.config.min_chunk_chars):
                return
            adj_start = start_off + lead_ws
            flags = SecurityScanner.scan_for_injection(f"{heading}\n{text_capped}")
            passages.append(
                EvidencePassage(
                    id="",
                    source_id=source_id,
                    heading=heading,
                    text=text_capped,
                    start_char=adj_start,
                    end_char=adj_start + len(text_capped),
                    security_flags=flags,
                )
            )

        for unit in units:
            unit_clean = unit.strip()
            if not unit_clean:
                continue
            if len(unit_clean) > self.config.max_chunk_chars:
                unit_clean = unit_clean[: self.config.max_chunk_chars].strip()

            found_idx = body.find(unit_clean, cursor)
            unit_rel_start = found_idx if found_idx >= 0 else cursor
            unit_abs_start = base_char_offset + unit_rel_start
            sep_str = body[cursor:unit_rel_start] if buffer and found_idx >= cursor else "\n\n"
            if found_idx >= 0:
                cursor = found_idx + len(unit_clean)
            if not buffer:
                buf_start = unit_abs_start
                buffer = unit_clean
                continue

            if len(buffer) + len(sep_str) + len(unit_clean) > self.config.target_chunk_chars:
                if len(buffer) >= self.config.min_chunk_chars:
                    _emit_buffer(buffer, buf_start)
                    overlap = (
                        buffer[-self.config.overlap_chars :]
                        if (self.config.overlap_chars > 0 and len(buffer) > self.config.overlap_chars)
                        else ""
                    )
                    if overlap and (len(overlap) + len(sep_str) + len(unit_clean) > self.config.max_chunk_chars):
                        overlap = ""
                    if overlap:
                        buf_start = buf_start + len(buffer) - len(overlap)
                        buffer = f"{overlap}{sep_str}{unit_clean}"
                    else:
                        buf_start = unit_abs_start
                        buffer = unit_clean
                elif len(buffer) + len(sep_str) + len(unit_clean) > self.config.max_chunk_chars:
                    # Preserve short buffer instead of dropping content silently.
                    _emit_buffer(buffer, buf_start, allow_short=True)
                    buf_start = unit_abs_start
                    buffer = unit_clean
                else:
                    buffer = f"{buffer}{sep_str}{unit_clean}"
            else:
                buffer = f"{buffer}{sep_str}{unit_clean}"

        if buffer.strip():
            _emit_buffer(buffer, buf_start, allow_short=True)

        return passages

    def _score_passage_list(self, passages: list[EvidencePassage], query: str) -> None:
        """Score passages in place using BM25 + NFKC phrase match bonuses."""
        if not passages:
            return
        q_tokens = self.tokenizer.tokenize(query)
        q_norm = unicodedata.normalize("NFKC", query or "").strip().lower()
        corpus_tokens = [self.tokenizer.tokenize(f"{p.heading} {p.text}") for p in passages]
        bm25_scores = BM25Reranker(corpus_tokens).score(q_tokens) if q_tokens else [0.0] * len(passages)

        for p, base_score in zip(passages, bm25_scores, strict=True):
            p_score = float(base_score)
            if q_norm and len(q_norm) >= 3:
                if q_norm in unicodedata.normalize("NFKC", p.text).lower():
                    p_score += 4.0
                if q_norm in unicodedata.normalize("NFKC", p.heading).lower():
                    p_score += 3.0
            p.score = p_score

    def _build_passages(self, content: str, source_id: str) -> list[EvidencePassage]:
        """Chunk content into heading-anchored passages with accurate character offsets."""
        sections = self._split_into_sections_with_offsets(content)
        all_candidates: list[EvidencePassage] = []
        for h, body, body_offset in sections:
            all_candidates.extend(
                self._chunk_section_body(
                    heading=h,
                    body=body,
                    source_id=source_id,
                    base_char_offset=body_offset,
                )
            )
        if not all_candidates:
            first_heading = (
                sections[0][0]
                if (sections and sections[0][0] != self.config.default_heading)
                else self.config.default_heading
            )
            clean_text = content.replace("\r\n", "\n")
            ltrimmed = clean_text.lstrip()
            lead_ws = len(clean_text) - len(ltrimmed)
            text_clean = ltrimmed.rstrip()[: self.config.max_chunk_chars]
            if text_clean:
                flags = SecurityScanner.scan_for_injection(f"{first_heading}\n{text_clean}")
                all_candidates.append(
                    EvidencePassage(
                        id=f"{source_id}_p01",
                        source_id=source_id,
                        heading=first_heading,
                        text=text_clean,
                        start_char=lead_ws,
                        end_char=lead_ws + len(text_clean),
                        security_flags=flags,
                    )
                )
        return all_candidates

    def extract_evidence(
        self,
        content: str,
        query: str,
        source_id: str,
        max_passages: int | None = None,
    ) -> list[EvidencePassage]:
        """Extract, chunk, and rank evidence passages for a specific query."""
        if not content:
            return []

        max_p = self.config.max_passages_per_page if max_passages is None else max_passages
        if max_p <= 0:
            return []
        all_candidates = self._build_passages(content, source_id)
        self._score_passage_list(all_candidates, query)

        # Sort candidate passages by relevance score descending
        all_candidates.sort(key=lambda x: x.score, reverse=True)
        chosen = all_candidates[:max_p]

        # Assign stable passage IDs: src_01_p01, src_01_p02, ...
        for idx, pass_item in enumerate(chosen, start=1):
            pass_item.id = f"{source_id}_p{idx:02d}"

        return chosen

    def split_into_passages(self, content: str, source_id: str = "src_01") -> list[EvidencePassage]:
        """Split content into heading passages without score filtering, keeping all passages."""
        if not content:
            return []
        all_candidates = self._build_passages(content, source_id)
        for idx, pass_item in enumerate(all_candidates, start=1):
            pass_item.id = f"{source_id}_p{idx:02d}"

        return all_candidates

    def score_passages(self, passages: list[EvidencePassage], query: str) -> list[EvidencePassage]:
        """Score and sort given passages against a search query."""
        self._score_passage_list(passages, query)
        return sorted(passages, key=lambda x: x.score, reverse=True)


HeadingPassageSplitter = HeadingPassageChunker
PassageChunkerConfig = ChunkerConfig
PassageChunk = EvidencePassage
MetadataExtractor = HTMLMetadataExtractor


def extract_metadata_and_headings(url: str, html_content: str) -> dict[str, Any]:
    """Helper to extract metadata and headings from HTML."""
    return HTMLMetadataExtractor.extract_metadata(raw_html=html_content, fallback_url=url)
