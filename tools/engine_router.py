#!/usr/bin/env python3
"""Vertical Intent & Topic/Category Routing for SearXNG GenAI Retrieval.

Maps Tavily ``topic``, Exa ``category``, and classified query ``intent`` into:
- Safe SearXNG category selections (never overriding explicit caller filters or enabling disabled engines)
- Vertical-specific domain authority boosts (e.g., arxiv/semantic scholar for papers, github/docs for code)
- Optional query operator hints (e.g., ``filetype:pdf`` for pdf category)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from url_normalizer import extract_domain


@dataclass(frozen=True)
class VerticalRoute:
    """Routing decision for a retrieval query."""

    vertical: str  # general, code, academic, news, finance, pdf, github, company, social
    searx_categories: str = ""
    boost_domains: frozenset[str] = field(default_factory=frozenset)
    filetype_hint: str = ""
    include_domains_hint: tuple[str, ...] = ()
    freshness_bias: float = 0.0  # extra weight towards freshness when vertical demands recency


_TOPIC_MAP: dict[str, str] = {
    "general": "general",
    "news": "news",
    "finance": "finance",
    "code": "code",
    "academic": "academic",
}

_EXA_CATEGORY_MAP: dict[str, str] = {
    "company": "company",
    "research paper": "academic",
    "paper": "academic",
    "academic": "academic",
    "news": "news",
    "pdf": "pdf",
    "github": "github",
    "code": "code",
    "tweet": "social",
    "social": "social",
    "personal site": "personal",
    "financial report": "finance",
    "finance": "finance",
    "people": "people",
}

_INTENT_MAP: dict[str, str] = {
    "code": "code",
    "fresh": "news",
    "research": "research",
    "howto": "code",
    "comparison": "general",
    "navigation": "general",
    "factual": "general",
    "local": "general",
}

_VERTICAL_SPECS: dict[str, VerticalRoute] = {
    "general": VerticalRoute(vertical="general", searx_categories=""),
    "research": VerticalRoute(
        vertical="research",
        searx_categories="",
        boost_domains=frozenset(
            {
                "arxiv.org",
                "github.com",
                "docs.python.org",
                "nvd.nist.gov",
                "cve.org",
                "owasp.org",
                "cisa.gov",
                "ipa.go.jp",
                "jvn.jp",
                "wikipedia.org",
                "ietf.org",
            }
        ),
    ),
    "code": VerticalRoute(
        vertical="code",
        searx_categories="it,general",
        boost_domains=frozenset(
            {
                "github.com",
                "gitlab.com",
                "stackoverflow.com",
                "docs.python.org",
                "developer.mozilla.org",
                "fastapi.tiangolo.com",
                "react.dev",
                "vuejs.org",
                "nextjs.org",
                "rust-lang.org",
                "docs.rs",
                "go.dev",
                "kubernetes.io",
                "learn.microsoft.com",
                "developer.apple.com",
                "cloud.google.com",
                "docs.aws.amazon.com",
                "postgresql.org",
                "sqlite.org",
                "nginx.org",
                "pytorch.org",
                "huggingface.co",
                "pypi.org",
                "npmjs.com",
                "crates.io",
            }
        ),
    ),
    "github": VerticalRoute(
        vertical="github",
        searx_categories="it",
        boost_domains=frozenset({"github.com", "gist.github.com", "raw.githubusercontent.com"}),
        include_domains_hint=("github.com", "gist.github.com", "raw.githubusercontent.com"),
    ),
    "academic": VerticalRoute(
        vertical="academic",
        searx_categories="science,general",
        boost_domains=frozenset(
            {
                "arxiv.org",
                "scholar.google.com",
                "semanticscholar.org",
                "aclanthology.org",
                "openreview.net",
                "pubmed.ncbi.nlm.nih.gov",
                "ncbi.nlm.nih.gov",
                "acm.org",
                "ieee.org",
                "nature.com",
                "science.org",
                "jst.go.jp",
                "jstage.jst.go.jp",
            }
        ),
    ),
    "news": VerticalRoute(
        vertical="news",
        searx_categories="news,general",
        boost_domains=frozenset(
            {
                "reuters.com",
                "apnews.com",
                "bbc.com",
                "bloomberg.com",
                "ft.com",
                "nytimes.com",
                "nhk.or.jp",
                "nikkei.com",
                "asahi.com",
                "kyodo.co.jp",
                "techcrunch.com",
                "arstechnica.com",
            }
        ),
        freshness_bias=0.12,
    ),
    "finance": VerticalRoute(
        vertical="finance",
        searx_categories="news,general",
        boost_domains=frozenset(
            {
                "sec.gov",
                "edinet-fsa.go.jp",
                "bloomberg.com",
                "reuters.com",
                "ft.com",
                "wsj.com",
                "nikkei.com",
                "finance.yahoo.com",
                "morningstar.com",
            }
        ),
        freshness_bias=0.08,
    ),
    "pdf": VerticalRoute(
        vertical="pdf",
        searx_categories="files,science,general",
        filetype_hint="pdf",
    ),
    "social": VerticalRoute(
        vertical="social",
        searx_categories="social media,general",
        boost_domains=frozenset(
            {"x.com", "twitter.com", "reddit.com", "news.ycombinator.com", "zenn.dev", "qiita.com"}
        ),
        freshness_bias=0.05,
    ),
    "company": VerticalRoute(
        vertical="company",
        searx_categories="general",
        boost_domains=frozenset({"linkedin.com", "crunchbase.com", "github.com", "sec.gov"}),
    ),
    "personal": VerticalRoute(
        vertical="personal",
        searx_categories="general",
        boost_domains=frozenset({"substack.com", "github.io", "medium.com", "zenn.dev", "qiita.com"}),
    ),
    "people": VerticalRoute(
        vertical="people",
        searx_categories="general",
        boost_domains=frozenset({"linkedin.com", "github.com", "scholar.google.com", "x.com"}),
    ),
}


_ACADEMIC_ASCII_RE = re.compile(
    r"\b(?:arxiv|research\s+papers?|white\s?papers?|academic\s+papers?|scientific\s+papers?|paper\s+pdf|citations?\s+needed)\b|\bdoi:",
    re.IGNORECASE,
)
_FINANCE_ASCII_RE = re.compile(r"\b(?:10-[kq]|earnings|sec\s+filing)\b", re.IGNORECASE)


_RESEARCH_CUE_RE = re.compile(
    r"\b(?:architecture|deep\s+dive|survey|benchmark|internals|comparison|overview|evaluation|"
    r"cve-\d{4}-\d+|cve|advisory|vulnerability|owasp|rfc\s*\d+|protocol|spec(?:ification)?)\b|"
    r"設計|仕組み|内部構造|アーキテクチャ|脆弱性|仕様|ベンチマーク|評価",
    re.IGNORECASE,
)


def resolve_vertical_route(
    *,
    intent: str = "",
    topic: str = "",
    category: str = "",
    query_text: str = "",
) -> VerticalRoute:
    """Resolve the active vertical route from explicit topic/category or inferred intent."""
    cat_norm = category.strip().lower() if isinstance(category, str) else ""
    top_norm = topic.strip().lower() if isinstance(topic, str) else ""
    q_low = query_text.lower() if isinstance(query_text, str) else ""
    intent_norm = intent.strip().lower() if isinstance(intent, str) else ""

    vertical = ""
    if cat_norm in _EXA_CATEGORY_MAP:
        vertical = _EXA_CATEGORY_MAP[cat_norm]
    elif top_norm in _TOPIC_MAP and top_norm != "general":
        vertical = _TOPIC_MAP[top_norm]
    elif "論文" in q_low or bool(_ACADEMIC_ASCII_RE.search(q_low)):
        vertical = "academic"
    elif any(k in q_low for k in ("決算", "有価証券報告書")) or bool(_FINANCE_ASCII_RE.search(q_low)):
        vertical = "finance"
    elif intent_norm == "research":
        vertical = "research" if _RESEARCH_CUE_RE.search(q_low) else "general"
    else:
        vertical = _INTENT_MAP.get(intent_norm, "general")

    return _VERTICAL_SPECS.get(vertical, _VERTICAL_SPECS["general"])


def compute_vertical_boost(domain_or_url: str, route: VerticalRoute) -> float:
    """Return an additive authority boost [0.0 .. 0.15] when a result fits the vertical."""
    if not domain_or_url or not route.boost_domains:
        return 0.0
    dom = extract_domain(domain_or_url).lower().removeprefix("www.")
    if not dom:
        return 0.0
    if any(dom == b or dom.endswith("." + b) for b in route.boost_domains):
        return 0.12
    return 0.0
