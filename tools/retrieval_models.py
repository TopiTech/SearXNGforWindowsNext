#!/usr/bin/env python3
"""Data Models, Mode Budgets, and Response Serializers for SearXNG Retrieval.

Defines:
- ModeBudget specifications for 'fast', 'balanced', and 'deep' search modes
- RetrievalResultItem and RetrievalResponse conforming to the GenAI Structured Schema
- Source type and domain authority classifications
"""

from __future__ import annotations

import math
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from passage_chunker import EvidencePassage
from query_pipeline import ProcessedQuery
from rank_fusion import ScoreComponents
from url_normalizer import extract_domain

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
_WINDOWS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\[^\s\"'<>|]{2,}")
_POSIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9_/\-])/(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+")


def _redact_url_userinfo(match: re.Match[str]) -> str:
    scheme = match.group(1)
    userinfo = match.group(2)
    return f"{scheme}***:***@" if ":" in userinfo else f"{scheme}***@"


def sanitize_error_text(exc: BaseException | str) -> str:
    """Return a client-safe error string without credentials, local paths, or stack traces.

    Short exception messages (used by tests and API consumers) are preserved,
    while sensitive tokens embedded in URLs/headers/query params/paths are
    redacted and unbounded messages are capped.
    """
    text = str(exc)[:4096]
    text = _AUTH_HEADER_RE.sub(r"\1***", text)
    text = _BEARER_TOKEN_RE.sub(r"\1***", text)
    text = _API_KEY_HEADER_RE.sub(r"\1***", text)
    text = _CREDENTIAL_IN_URL_RE.sub(_redact_url_userinfo, text)
    text = _SENSITIVE_QUERY_PARAM_RE.sub(r"\1***", text)
    text = _WINDOWS_PATH_RE.sub("<path>", text)
    text = _POSIX_PATH_RE.sub("<path>", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:300]


@dataclass(frozen=True)
class ModeBudget:
    """Explicit computational, concurrency, and time budgets for a search mode.

    Enforced by :class:`retrieval_service.RetrievalService`: query expansion is
    truncated to ``max_queries``, every search/scrape call is clamped to the
    remaining ``request_deadline_ms``, the result/page/passage/char/
    concurrency/timeout/search-round limits are applied directly, and serialized
    payload size is capped to ``max_response_bytes``.
    """

    mode: str
    max_queries: int
    max_results_per_query: int
    max_candidate_results: int
    max_pages: int
    max_passages_per_page: int
    max_total_passages: int
    max_total_chars: int
    max_response_bytes: int
    request_deadline_ms: int
    per_engine_timeout_ms: int
    scrape_timeout_ms: int
    max_concurrency: int
    max_search_rounds: int


# Every field above must be classified as enforced or advisory so an advisory
# value cannot be mistaken for a hard limit. The test suite asserts that these
# two sets exactly partition the dataclass fields (excluding ``mode``).
ENFORCED_BUDGET_FIELDS: frozenset[str] = frozenset(
    {
        "max_queries",
        "max_results_per_query",
        "max_candidate_results",
        "max_pages",
        "max_passages_per_page",
        "max_total_passages",
        "max_total_chars",
        "max_response_bytes",
        "request_deadline_ms",
        "per_engine_timeout_ms",
        "scrape_timeout_ms",
        "max_concurrency",
        "max_search_rounds",
    }
)
ADVISORY_BUDGET_FIELDS: frozenset[str] = frozenset()


BUDGETS: dict[str, ModeBudget] = {
    "fast": ModeBudget(
        mode="fast",
        max_queries=1,
        max_results_per_query=10,
        max_candidate_results=10,
        max_pages=0,  # Never scrape in fast mode
        max_passages_per_page=0,
        max_total_passages=0,
        max_total_chars=4000,
        max_response_bytes=500_000,
        request_deadline_ms=5000,
        per_engine_timeout_ms=3000,
        scrape_timeout_ms=0,
        max_concurrency=4,
        max_search_rounds=1,
    ),
    "balanced": ModeBudget(
        mode="balanced",
        max_queries=2,
        max_results_per_query=15,
        max_candidate_results=20,
        max_pages=3,
        max_passages_per_page=3,
        max_total_passages=6,
        max_total_chars=12000,
        max_response_bytes=2_000_000,
        request_deadline_ms=10000,
        per_engine_timeout_ms=5000,
        scrape_timeout_ms=5000,
        max_concurrency=5,
        max_search_rounds=1,
    ),
    "deep": ModeBudget(
        mode="deep",
        max_queries=3,
        max_results_per_query=20,
        max_candidate_results=30,
        max_pages=6,
        max_passages_per_page=4,
        max_total_passages=12,
        max_total_chars=25000,
        max_response_bytes=5_000_000,
        request_deadline_ms=18000,
        per_engine_timeout_ms=8000,
        scrape_timeout_ms=7000,
        max_concurrency=6,
        max_search_rounds=2,
    ),
}


# High-authority domains for source type classification and quality scoring
DOC_DOMAINS: set[str] = {
    "docs.python.org",
    "peps.python.org",
    "developer.mozilla.org",
    "developer.apple.com",
    "cloud.google.com",
    "docs.aws.amazon.com",
    "react.dev",
    "nextjs.org",
    "vuejs.org",
    "go.dev",
    "golang.org",
    "rust-lang.org",
    "docs.rs",
    "learn.microsoft.com",
    "kubernetes.io",
    "nodejs.org",
    "typescriptlang.org",
    "docker.com",
    "fastapi.tiangolo.com",
    "postgresql.org",
    "sqlite.org",
    "nginx.org",
    "pytorch.org",
    "huggingface.co",
    "owasp.org",
    "cisa.gov",
    "ipa.go.jp",
    "jvn.jp",
    "w3.org",
    "ietf.org",
    "rfc-editor.org",
}

SOURCE_CODE_DOMAINS: set[str] = {
    "github.com",
    "gitlab.com",
    "pypi.org",
    "crates.io",
    "npmjs.com",
}

ACADEMIC_DOMAINS: set[str] = {
    "arxiv.org",
    "wikipedia.org",
    "scholar.google.com",
    "semanticscholar.org",
    "openreview.net",
    "nature.com",
    "pubmed.ncbi.nlm.nih.gov",
    "acm.org",
    "ieee.org",
    "jst.go.jp",
}

COMMUNITY_DOMAINS: set[str] = {
    "stackoverflow.com",
    "stackexchange.com",
    "superuser.com",
    "serverfault.com",
    "askubuntu.com",
    "reddit.com",
}

SPAM_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"copypaste", re.IGNORECASE),
    re.compile(r"scraper", re.IGNORECASE),
    re.compile(r"mirror\.", re.IGNORECASE),
    re.compile(r"geeksforgeeks\.org", re.IGNORECASE),
    re.compile(r"qastack\.", re.IGNORECASE),
    re.compile(r"codeday\.me", re.IGNORECASE),
    re.compile(r"code-examples\.net", re.IGNORECASE),
    re.compile(r"tutorialspoint\.com", re.IGNORECASE),
]


_NEWS_DOMAIN_PATTERN: re.Pattern[str] = re.compile(
    r"(?:^|[.-])(news|nytimes|ft|wsj|bbc|cnn|asahi|nikkei|mainichi|yomiuri|reuters|bloomberg|nhk|kyodo|guardian|washingtonpost|huffpost|nypost|japantimes|latimes|thetimes|time)(?:[.-]|$)",
    re.IGNORECASE,
)


def classify_source_type(domain_or_url: str) -> str:
    """Classify domain or URL into documentation, source_code, academic, community, news, or general."""
    if not domain_or_url:
        return "general"
    domain = extract_domain(domain_or_url)
    if not domain:
        return "general"
    dom = domain.lower().removeprefix("www.")
    if any(dom == d or dom.endswith("." + d) for d in DOC_DOMAINS) or dom.endswith(
        (".readthedocs.io", ".readthedocs.org")
    ):
        return "documentation"
    if any(dom == d or dom.endswith("." + d) for d in SOURCE_CODE_DOMAINS):
        return "source_code"
    if any(dom == d or dom.endswith("." + d) for d in ACADEMIC_DOMAINS):
        return "academic"
    if any(dom == d or dom.endswith("." + d) for d in COMMUNITY_DOMAINS):
        return "community"
    if _NEWS_DOMAIN_PATTERN.search(dom):
        return "news"
    return "general"


def get_mode_budget(mode: str | None) -> ModeBudget:
    """Retrieve mode budget configuration by name."""
    norm = (mode if isinstance(mode, str) else "balanced").lower().strip()
    return BUDGETS.get(norm, BUDGETS["balanced"])


def compute_source_quality(
    domain_or_url: str,
    source_type: str = "",
    has_canonical: bool = False,
) -> float:
    """Compute an auxiliary citation suitability score (0.1 to 1.0).

    NOTE: source_quality reflects structural citation appropriateness (e.g. primary docs),
    NOT a guarantee of factual truth.
    """
    if not domain_or_url:
        return 0.5
    domain = extract_domain(domain_or_url)
    if not domain:
        return 0.5
    dom = domain.lower().removeprefix("www.")

    for pat in SPAM_PATTERNS:
        if pat.search(dom):
            return 0.1

    score = 0.50
    if (
        source_type == "documentation"
        or any(dom == d or dom.endswith("." + d) for d in DOC_DOMAINS)
        or dom.endswith((".readthedocs.io", ".readthedocs.org"))
    ):
        score = 0.95
    elif source_type == "source_code" or any(dom == d or dom.endswith("." + d) for d in SOURCE_CODE_DOMAINS):
        score = 0.90
    elif source_type == "academic" or any(dom == d or dom.endswith("." + d) for d in ACADEMIC_DOMAINS):
        score = 0.92
    elif source_type == "community" or any(dom == d or dom.endswith("." + d) for d in COMMUNITY_DOMAINS):
        score = 0.75
    elif dom.endswith((".gov", ".edu", ".go.jp", ".ac.jp")):
        score = 0.95

    if has_canonical:
        score = min(score + 0.03, 1.0)

    return round(score, 2)


def _escape_md_inline(value: str) -> str:
    """Collapse newlines/whitespace and neutralize backticks for inline Markdown fields."""
    return re.sub(r"\s+", " ", value or "").strip().replace("`", "'")


def escape_markdown_link(title: str, url: str) -> tuple[str, str]:
    """Escape brackets/backslashes in Markdown title and allow only http/https target URLs."""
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


@dataclass
class QueryInfo:
    """Simplified query info matching GenAI query schema."""

    original: str
    normalized: str
    clean_text: str = ""
    intent: str = "factual"
    language: str = "en"
    freshness: str | None = None

    def __post_init__(self) -> None:
        if not self.clean_text:
            self.clean_text = self.normalized or self.original

    def to_dict(self) -> dict[str, Any]:
        return {
            "original": self.original,
            "normalized": self.normalized,
            "intent": self.intent,
            "language": self.language,
            "freshness": self.freshness,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> QueryInfo:
        original = data.get("original")
        normalized = data.get("normalized")
        clean_text = data.get("clean_text")
        intent = data.get("intent")
        language = data.get("language")
        raw_fresh = data.get("freshness")
        fresh_val = None if raw_fresh is None or isinstance(raw_fresh, bool) else (str(raw_fresh).strip() or None)
        return cls(
            original="" if original is None else str(original),
            normalized="" if normalized is None else str(normalized),
            clean_text="" if clean_text is None else str(clean_text),
            intent="factual" if intent is None else str(intent),
            language="en" if language is None else str(language),
            freshness=fresh_val,
        )


@dataclass
class SearchExecutionInfo:
    """Execution telemetry and query parameters matching GenAI schema."""

    mode: str = "balanced"
    expanded_queries: list[str] = field(default_factory=list)
    engines_used: list[str] = field(default_factory=list)
    partial: bool = False
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        safe_elapsed = self.elapsed_ms if math.isfinite(self.elapsed_ms) else 0.0
        return {
            "mode": self.mode,
            "expanded_queries": list(self.expanded_queries),
            "engines_used": list(self.engines_used),
            "partial": self.partial,
            "elapsed_ms": round(safe_elapsed, 1),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SearchExecutionInfo:
        mode = data.get("mode")
        expanded = data.get("expanded_queries")
        engines = data.get("engines_used")
        elapsed = data.get("elapsed_ms")
        try:
            elapsed_val = float(elapsed) if elapsed is not None and not isinstance(elapsed, bool) else 0.0
            if not math.isfinite(elapsed_val):
                elapsed_val = 0.0
        except ValueError, TypeError, OverflowError:
            elapsed_val = 0.0
        exp_list = (
            [str(x) for x in sorted(expanded, key=str)]
            if isinstance(expanded, set)
            else [str(x) for x in expanded]
            if isinstance(expanded, (list, tuple))
            else []
        )
        eng_list = (
            [str(x) for x in sorted(engines, key=str)]
            if isinstance(engines, set)
            else [str(x) for x in engines]
            if isinstance(engines, (list, tuple))
            else []
        )
        return cls(
            mode="balanced" if mode is None else str(mode),
            expanded_queries=exp_list,
            engines_used=eng_list,
            partial=bool(data.get("partial", False)),
            elapsed_ms=elapsed_val,
        )


@dataclass
class RetrievalResultItem:
    """A single retrieved search result item matching the GenAI schema."""

    id: str  # e.g., 'src_01'
    title: str
    url: str
    canonical_url: str = ""
    domain: str = ""
    published_at: str | None = None
    updated_at: str | None = None
    date_source: str | None = None
    date_confidence: str | None = None
    source_type: str = "general"
    score: float = 0.0
    score_components: ScoreComponents = field(default_factory=ScoreComponents)
    matched_queries: list[str] = field(default_factory=list)
    engines: list[str] = field(default_factory=list)
    snippet: str = ""
    evidence: list[EvidencePassage] = field(default_factory=list)
    security_flags: list[str] = field(default_factory=list)
    duplicate_urls: list[str] = field(default_factory=list)
    raw_content: str = ""
    is_scraped: bool = False
    # Internal diagnostic: why an attempted scrape produced no body (empty when
    # it succeeded or was never attempted). Not serialized because it is not
    # part of the schema_version 1.0 payload, but evaluation needs it to count
    # attempted scrapes rather than only successes.
    scrape_error: str = ""
    author: str = ""
    favicon: str = ""
    images: list[str] = field(default_factory=list)

    def to_dict(
        self,
        *,
        include_raw_content: bool = False,
        include_images: bool = False,
        include_favicon: bool = False,
    ) -> dict[str, Any]:
        """Convert item to the required GenAI JSON structure."""
        safe_score = self.score if math.isfinite(self.score) else 0.0
        out: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "url": self.url,
            "canonical_url": self.canonical_url or self.url,
            "domain": self.domain or extract_domain(self.url),
            "published_at": self.published_at,
            "updated_at": self.updated_at,
            "date_source": self.date_source,
            "date_confidence": self.date_confidence,
            "source_type": self.source_type,
            "score": round(safe_score, 4),
            "score_components": self.score_components.to_dict(),
            "matched_queries": list(self.matched_queries),
            "engines": list(self.engines),
            "snippet": self.snippet,
            "evidence": [ev.to_dict() for ev in self.evidence],
            "security_flags": list(self.security_flags),
        }
        if include_raw_content and self.raw_content:
            out["raw_content"] = self.raw_content
        if include_images and self.images:
            out["images"] = list(self.images)
        if include_favicon and self.favicon:
            out["favicon"] = self.favicon
        if self.author:
            out["author"] = self.author
        return out


@dataclass
class RetrievalResponse:
    """The complete structured response returned to GenAI/MCP/Agents."""

    schema_version: str = "1.0"
    query: ProcessedQuery | QueryInfo = field(default_factory=lambda: ProcessedQuery("", "", "", "factual", "en"))
    mode: str = "balanced"
    expanded_queries: list[str] = field(default_factory=list)
    engines_used: list[str] = field(default_factory=list)
    partial: bool = False
    elapsed_ms: float = 0.0
    results: list[RetrievalResultItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    answers: list[str] = field(default_factory=list)
    infoboxes: list[Any] = field(default_factory=list)
    search: SearchExecutionInfo = field(default_factory=SearchExecutionInfo)
    images: list[str] = field(default_factory=list)
    cache_hit: bool = False
    include_raw_content: bool = False
    include_images: bool = False
    include_favicon: bool = False

    def __post_init__(self) -> None:
        """Reconcile the flat schema fields with the nested ``search`` view.

        Callers populate either the top-level fields (the flat GenAI schema)
        or the nested ``search`` object. The previous logic treated ``search``
        as authoritative only when ``expanded_queries`` was non-empty or the
        mode was non-default, so ``elapsed_ms``/``partial``/``engines_used``
        supplied through ``search`` alone were silently reset to defaults.
        Merge in both directions instead: nested values fill fields the
        caller left at their defaults, then the nested view is rebuilt from
        the reconciled flat fields so the two can never disagree.
        """
        nested = self.search
        if nested != SearchExecutionInfo():
            if self.mode == "balanced":
                self.mode = nested.mode
            if not self.expanded_queries:
                self.expanded_queries = list(nested.expanded_queries)
            if not self.engines_used:
                self.engines_used = list(nested.engines_used)
            if not self.partial:
                self.partial = nested.partial
            if not self.elapsed_ms:
                self.elapsed_ms = nested.elapsed_ms
        self.search = SearchExecutionInfo(
            mode=self.mode,
            expanded_queries=list(self.expanded_queries),
            engines_used=list(self.engines_used),
            partial=self.partial,
            elapsed_ms=self.elapsed_ms,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize according to the GenAI Structured Response schema."""
        query_dict = self.query.to_dict()
        search_info = SearchExecutionInfo(
            mode=self.mode,
            expanded_queries=list(self.expanded_queries),
            engines_used=list(self.engines_used),
            partial=self.partial,
            elapsed_ms=self.elapsed_ms,
        )
        out: dict[str, Any] = {
            "schema_version": self.schema_version,
            "query": query_dict,
            "search": search_info.to_dict(),
            "results": [
                r.to_dict(
                    include_raw_content=self.include_raw_content,
                    include_images=self.include_images,
                    include_favicon=self.include_favicon,
                )
                for r in self.results
            ],
            "warnings": list(self.warnings),
        }
        if self.include_images and self.images:
            out["images"] = list(self.images)
        return out

    def to_markdown(self) -> str:
        """Format the retrieval response into rich, citation-dense Markdown."""
        q_text = self.query.clean_text or self.query.normalized or self.query.original
        safe_q = _escape_md_inline(q_text)
        safe_mode = _escape_md_inline(self.mode)
        safe_intent = _escape_md_inline(self.query.intent)
        lines: list[str] = [f"## Search Retrieval: `{safe_q}` (Mode: `{safe_mode}`, Intent: `{safe_intent}`)\n"]

        # The structured payload marks truncated/degraded runs with ``partial``
        # and ``warnings``; a markdown consumer must see the same signal or it
        # will cite incomplete results as if they were complete.
        if self.partial or self.warnings:
            notices = [
                "\n".join(f"> {wline}" for wline in w.strip().splitlines()) for w in self.warnings if w and w.strip()
            ]
            if not notices:
                notices = ["> Some results may be incomplete."]
            status = "⚠️ **Partial results**" if self.partial else "⚠️ **Warnings**"
            lines.append(f"{status}\n" + "\n".join(notices) + "\n")

        if self.answers:
            for ans in self.answers:
                ans_clean = ans.strip() if ans is not None else ""
                if ans_clean:
                    ans_lines = ans_clean.splitlines()
                    quoted_ans = "\n".join(f"> {line}" for line in ans_lines[1:])
                    first = f"> 💡 **Direct Answer**: {ans_lines[0]}"
                    lines.append(f"{first}\n{quoted_ans}\n" if quoted_ans else f"{first}\n")

        if not self.results:
            lines.append("該当する検索結果が見つかりませんでした。別のキーワードをお試しください。")
            return "\n".join(lines)

        for item in self.results:
            safe_title, safe_url = escape_markdown_link(item.title, item.url)
            safe_id = _escape_md_inline(item.id)
            safe_engines = [_escape_md_inline(e) for e in item.engines if e]
            safe_engines = [e for e in safe_engines if e]
            source_tag = f" `[{', '.join(safe_engines)}]`" if safe_engines else ""
            score_tag = f" `[score: {item.score:.2f}]`" if math.isfinite(item.score) and item.score > 0 else ""
            link_md = f"[{safe_title}]({safe_url})" if safe_url else safe_title
            item_header = f"### [{safe_id}] {link_md}{source_tag}{score_tag}\n"
            lines.append(item_header)

            if item.evidence:
                for ev in item.evidence:
                    safe_ev_id = _escape_md_inline(ev.id)
                    safe_heading = _escape_md_inline(ev.heading)
                    heading_str = f"**{safe_heading}**: " if safe_heading and safe_heading != "General" else ""
                    quote_text = "\n".join(f"> {line}" for line in ev.text.splitlines())
                    lines.append(f"- **[{safe_ev_id}]** {heading_str}\n{quote_text}\n")
            elif item.snippet:
                quote_snippet = "\n".join(f"> {line}" for line in item.snippet.splitlines())
                lines.append(f"{quote_snippet}\n")
            else:
                lines.append("*(スニペットなし)*\n")

        lines.append("---\n**Citations & Sources:**")
        for item in self.results:
            safe_title, safe_url = escape_markdown_link(item.title, item.url)
            safe_id = _escape_md_inline(item.id)
            dom = _escape_md_inline(item.domain or extract_domain(item.url) or "unknown")
            dup_suffix = f" *(+ {len(item.duplicate_urls)} duplicates)*" if item.duplicate_urls else ""
            link_md = f"[{safe_title}]({safe_url})" if safe_url else safe_title
            lines.append(f"- [{safe_id}] {link_md} ({dom}){dup_suffix}")

        return "\n".join(lines).strip()
