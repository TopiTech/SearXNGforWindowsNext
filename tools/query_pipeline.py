#!/usr/bin/env python3
"""Deterministic Query Normalization, Intent Classification, and Expansion Module.

Processes search queries deterministically without external LLM API dependencies,
preserving search operators, versions, product names, and error codes.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, ClassVar

from url_normalizer import normalize_domain_list


@dataclass
class ProcessedQuery:
    """Represents a thoroughly normalized and classified query."""

    original: str
    normalized: str
    clean_text: str  # text stripped of operators (preserves exact-match double quotes)
    intent: str  # navigation, factual, fresh, comparison, howto, research, code, local
    language: str  # ja, en, etc.
    freshness: str | None = None  # day, week, month, year, or specific year string
    expanded_queries: list[str] = field(default_factory=list)
    include_domains: list[str] = field(default_factory=list)
    exclude_domains: list[str] = field(default_factory=list)
    filetype: str = ""
    exact_phrases: list[str] = field(default_factory=list)
    clean_no_quotes: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert query representation to GenAI Structured Response schema dict."""
        return {
            "original": self.original,
            "normalized": self.normalized,
            "intent": self.intent,
            "language": self.language,
            "freshness": self.freshness,
        }


class QueryProcessor:
    """Deterministic query normalizer, intent classifier, and expander."""

    MAX_QUERY_LENGTH: ClassVar[int] = 2000

    CODE_KEYWORDS: ClassVar[set[str]] = {
        "error",
        "exception",
        "traceback",
        "syntax",
        "def",
        "class",
        "function",
        "api",
        "method",
        "bug",
        "crash",
        "segfault",
        "module",
        "import",
        "package",
        "npm",
        "pip",
        "cargo",
        "go",
        "python",
        "typescript",
        "javascript",
        "rust",
        "react",
        "fastapi",
        "docker",
        "k8s",
        "kubernetes",
        "async",
        "await",
        "null",
        "undefined",
        "pointer",
        "regex",
        "sql",
        "hook",
        "component",
        "lifespan",
        "panic",
        "runtime",
    }

    FRESH_KEYWORDS: ClassVar[set[str]] = {
        "news",
        "latest",
        "today",
        "yesterday",
        "breaking",
        "update",
        "release",
        "released",
        "launch",
        "announced",
        "速報",
        "最新",
        "今日",
        "ニュース",
    }

    HOWTO_KEYWORDS: ClassVar[set[str]] = {
        "how to",
        "howto",
        "tutorial",
        "guide",
        "step by step",
        "install",
        "setup",
        "configuration",
        "使い方",
        "手順",
        "導入",
        "設定",
        "方法",
        "やり方",
        "構築",
    }

    COMPARISON_KEYWORDS: ClassVar[set[str]] = {
        "vs",
        "versus",
        "compared to",
        "比較",
        "違い",
        "どっち",
        "どちら",
    }

    COMPARISON_PATTERNS: ClassVar[list[re.Pattern[str]]] = [
        re.compile(
            r"(?:^|\s|[^\w])['\"「『【]?([a-z0-9_+#.\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f-]+(?:\s+[a-z0-9_+#.\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f-]+){0,3})['\"」』】]?\s+(?<![a-z0-9])(?:vs\.?|versus|compared\s+to)(?![a-z0-9])\s+['\"「『【]?([a-z0-9_+#.\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f-]+(?:\s+[a-z0-9_+#.\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u1100-\u11ff\u3130-\u318f-]+){0,3})['\"」』】]?(?:\s|[^\w]|$)",
            re.IGNORECASE,
        ),
        re.compile(
            r"([^\sと対]{1,50}+)\s*(と|VS|vs|対)\s*([^\sと対]{1,50}?)\s*(?:の\s*(?:[^\sと対の比較違いどっちどちら]{1,10}\s*)?)?(比較|違い|どっち|どちら)",
            re.IGNORECASE,
        ),
    ]

    RESEARCH_KEYWORDS: ClassVar[set[str]] = {
        "architecture",
        "deep dive",
        "survey",
        "benchmark",
        "paper",
        "arxiv",
        "internals",
        "comparison",
        "overview",
        "evaluation",
        "cve",
        "advisory",
        "security advisory",
        "vulnerability",
        "設計",
        "仕組み",
        "内部構造",
        "アーキテクチャ",
        "論文",
    }

    NAVIGATION_KEYWORDS: ClassVar[set[str]] = {
        "login",
        "signin",
        "portal",
        "homepage",
        "official site",
        "official",
        "docs",
        "documentation",
        "dashboard",
        "ログイン",
        "公式サイト",
        "ホームページ",
    }

    _OPERATOR_TOKEN_RE: ClassVar[re.Pattern[str]] = re.compile(r"(?i)(?:^|\s)[+-]?(?:site|filetype|inurl|intitle):\S*")
    _NON_DOMAIN_EXTENSIONS: ClassVar[tuple[str, ...]] = (
        ".py",
        ".pyi",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".mts",
        ".cts",
        ".tsx",
        ".java",
        ".kt",
        ".kts",
        ".scala",
        ".groovy",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".fs",
        ".rs",
        ".go",
        ".rb",
        ".php",
        ".pl",
        ".lua",
        ".zig",
        ".swift",
        ".dart",
        ".elm",
        ".ex",
        ".exs",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".bat",
        ".cmd",
        ".sql",
        ".graphql",
        ".proto",
        ".md",
        ".rst",
        ".txt",
        ".csv",
        ".tsv",
        ".log",
        ".json",
        ".jsonc",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".xml",
        ".env",
        ".html",
        ".htm",
        ".css",
        ".scss",
        ".sass",
        ".less",
        ".svg",
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".zip",
        ".tar",
        ".gz",
    )

    @classmethod
    def _quote_unquoted_operators(cls, query: str) -> str:
        """Wrap unquoted operator-like tokens in quotes so expansions cannot inject operators."""
        segments = re.findall(r'"[^"]*"|\S+', query)
        out: list[str] = []
        for seg in segments:
            if seg.startswith('"') and seg.endswith('"') and len(seg) >= 2:
                out.append(seg)
            elif cls._OPERATOR_TOKEN_RE.match(seg):
                out.append(f'"{seg}"')
            else:
                out.append(seg)
        return " ".join(out)

    @classmethod
    def detect_language(cls, text: str) -> str:
        """Lightweight language detection based on script character ranges."""
        if not isinstance(text, str) or not text:
            return "en"
        # Korean Hangul
        if re.search(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]", text):
            return "ko"
        # Japanese Hiragana or Katakana
        if re.search(r"[\u3040-\u309f\u30a0-\u30ff]", text):
            return "ja"
        # Chinese Hanzi / Kanji (without Kana or Hangul)
        if re.search(r"[\u4e00-\u9fff]", text):
            return "zh"  # Han-only text: most likely Chinese; ja requires Kana
        return "en"

    @classmethod
    def detect_freshness(cls, text: str) -> str | None:
        """Detect explicit freshness indicators such as recent years or relative time words."""
        if not isinstance(text, str) or not text:
            return None
        low = text.lower()
        # Any plausible 4-digit year 2000-2099; the retrieval service compares
        # it against published dates, so hardcoding 2024-2030 would silently
        # stop matching as time passes.
        for year_match in re.finditer(r"(?<!\d)(20\d{2})(?!\d)", low):
            prefix = low[: year_match.start()]
            suffix = low[year_match.end() :]
            # Product names / technical IDs (RFC 2045, RSA 2048, port 2022) are not freshness cues.
            if re.search(
                r"\b(?:windows|office|server|sql\s+server|exchange|autocad|rfc|pep|rsa|sha|port|http|error|cve|issue)[\s-]+$",
                prefix,
            ):
                continue
            if re.match(r"^\s*(?:bit|bits|px|kb|mb|gb|tb|hz|ms|game)\b", suffix):
                continue
            return year_match.group(1)
        if re.search(r"\b(?:today|latest)\b", low) or any(w in low for w in ("今日", "最新", "速報")):
            return "week"
        if re.search(r"\bthis\s+month\b", low) or "今月" in low:
            return "month"
        if re.search(r"\bthis\s+year\b", low) or "今年" in low:
            return "year"
        return None

    @classmethod
    def classify_intent(cls, text: str) -> str:
        """Classify search intent into one of the 8 canonical categories."""
        if not isinstance(text, str) or not text:
            return "research"
        if len(text) > cls.MAX_QUERY_LENGTH:
            text = text[: cls.MAX_QUERY_LENGTH]
        low = text.lower()

        # Check comparisons with targeted keyword pre-filters
        if any(w in low for w in ("vs", "versus", "compared to")) and cls.COMPARISON_PATTERNS[0].search(low):
            return "comparison"
        if any(w in low for w in ("比較", "違い", "どっち", "どちら")) and cls.COMPARISON_PATTERNS[1].search(low):
            return "comparison"

        words = set(re.findall(r"\b[a-z0-9_+#.-]+\b", low))
        has_code_keywords = bool(words & cls.CODE_KEYWORDS)

        def _kw_match(kw: str) -> bool:
            if kw.isascii() and " " not in kw and re.fullmatch(r"[a-z0-9_+#.-]+", kw):
                return kw in words
            if kw.isascii():
                return bool(re.search(r"\b" + re.escape(kw) + r"\b", low))
            return kw in low

        has_howto_keywords = any(_kw_match(w) for w in cls.HOWTO_KEYWORDS)
        has_research_keywords = any(_kw_match(w) for w in cls.RESEARCH_KEYWORDS)
        has_stacktrace = (
            "traceback" in low or "error:" in low or "exception" in low or bool(re.search(r"\bline\s+\d+\b", low))
        )

        # Check navigation
        nav_matches = {
            w for w in cls.NAVIGATION_KEYWORDS if (w in words if re.fullmatch(r"[a-z0-9_+#.-]+", w) else w in low)
        }
        stripped_low = low.strip()
        is_domain_like = bool(
            re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,24}", stripped_low)
        ) and not stripped_low.endswith(cls._NON_DOMAIN_EXTENSIONS)
        if nav_matches or is_domain_like:
            # Do not let generic words like "docs", "login", or "portal" override explicit
            # howto, code error, or research queries.
            if (has_code_keywords and nav_matches.issubset({"docs", "documentation"})) or (
                not is_domain_like and (has_howto_keywords or has_stacktrace or has_research_keywords)
            ):
                pass
            else:
                return "navigation"

        # Check research / security advisory
        if has_research_keywords:
            return "research"

        # Check code / stack trace
        if has_stacktrace:
            return "code"

        # Check fresh news (avoid treating SQL/code UPDATE statements as news freshness)
        fresh_hits = {w for w in cls.FRESH_KEYWORDS if _kw_match(w)}
        if fresh_hits and not (fresh_hits == {"update"} and has_code_keywords):
            return "fresh"

        # Check howto / tutorials
        if has_howto_keywords:
            return "howto"

        # Check code / programming languages
        if has_code_keywords:
            return "code"

        # Check local / geographic (avoid matching "周辺機器" as local search)
        if any(w in low for w in ("near me", "近くの", "in tokyo", "東京")) or bool(re.search(r"周辺(?!機器)", low)):
            return "local"

        # Check factual / definitions
        if any(w in low for w in ("what is", "who is", "define", "とは", "意味")):
            return "factual"

        return "research"

    @classmethod
    def parse_and_normalize(cls, raw_query: str) -> ProcessedQuery:
        """Normalize query string while preserving operators, versions, and codes."""
        orig = raw_query.strip() if isinstance(raw_query, str) else ""
        if len(orig) > cls.MAX_QUERY_LENGTH:
            orig = orig[: cls.MAX_QUERY_LENGTH].strip()
        if not orig:
            return ProcessedQuery(
                original="",
                normalized="",
                clean_text="",
                intent="factual",
                language="en",
                clean_no_quotes="",
            )

        # 1. Unicode NFKC normalization
        norm = unicodedata.normalize("NFKC", orig)
        # Normalize double quotes
        norm = re.sub(r"[\u201c\u201d\u201e\u201f\u2033\u2036\uff02«»“”″]", '"', norm)
        # Normalize single quotes
        norm = re.sub(r"[\u2018\u2019\u201a\u201b\u2032\u2035\uff07‘’′]", "'", norm)
        # Normalize dashes/hyphens
        norm = re.sub(r"[\u2013\u2014\u2015\u2212\uff0d–—]", "-", norm)
        # Collapse multiple whitespace and re-truncate after NFKC expansion (e.g. "㌀" -> 4 chars).
        norm = re.sub(r"[ \t\u3000]+", " ", norm).strip()
        if len(norm) > cls.MAX_QUERY_LENGTH:
            norm = norm[: cls.MAX_QUERY_LENGTH].strip()

        # 2. Quote-aware operator extraction: ignore site:/filetype: inside quoted phrases.
        raw_segments = re.findall(r'"[^"]*"|\S+', norm)
        clean_tokens: list[str] = []
        inc_domains: list[str] = []
        exc_domains: list[str] = []
        filetype = ""

        for t in raw_segments:
            if t.startswith('"') and t.endswith('"') and len(t) >= 2:
                clean_tokens.append(t)
                continue
            t_low = t.lower()
            if t_low.startswith("site:") and len(t) > 5:
                for dom in normalize_domain_list(t[5:]):
                    if dom and dom not in inc_domains:
                        inc_domains.append(dom)
            elif t_low.startswith("+site:") and len(t) > 6:
                for dom in normalize_domain_list(t[6:]):
                    if dom and dom not in inc_domains:
                        inc_domains.append(dom)
            elif t_low.startswith("-site:") and len(t) > 6:
                for dom in normalize_domain_list(t[6:]):
                    if dom and dom not in exc_domains:
                        exc_domains.append(dom)
            elif t_low.startswith("filetype:") and len(t) > 9:
                cand_ft = t[9:].strip().strip("\"'").lower()
                if re.fullmatch(r"[a-z0-9]{1,16}", cand_ft):
                    filetype = cand_ft
            else:
                clean_tokens.append(t)

        clean_text = " ".join(clean_tokens).strip()[: cls.MAX_QUERY_LENGTH]
        exact_phrases = [p for p in re.findall(r'"([^"]+)"', clean_text) if p.strip()]
        # Remove surrounding quotes from clean_text if any
        clean_no_quotes = re.sub(r'"([^"]+)"', r"\1", clean_text)
        clean_no_quotes = re.sub(r"\s+", " ", clean_no_quotes).strip()[: cls.MAX_QUERY_LENGTH]

        lang = cls.detect_language(clean_no_quotes)
        freshness = cls.detect_freshness(clean_no_quotes)
        intent = cls.classify_intent(clean_no_quotes)

        return ProcessedQuery(
            original=orig,
            normalized=norm,
            clean_text=clean_text,
            intent=intent,
            language=lang,
            freshness=freshness,
            include_domains=inc_domains,
            exclude_domains=exc_domains,
            filetype=filetype,
            exact_phrases=exact_phrases,
            clean_no_quotes=clean_no_quotes,
        )

    @classmethod
    def _strip_noisy_trace_tokens(cls, query: str) -> str:
        """Strip local file paths, line numbers, and hex addresses from error queries."""
        cleaned = re.sub(r"(?:[A-Za-z]:)?(?:[/\\][\w.\-]+){2,}", " ", query)
        cleaned = re.sub(r"\bline\s+\d+\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\b0x[0-9a-f]+\b", " ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        return cleaned

    @classmethod
    def expand_query(
        cls,
        processed: ProcessedQuery,
        mode: str = "balanced",
    ) -> list[str]:
        """Generate deterministic, intent- and language-aware auxiliary search queries.

        Args:
            processed: The ProcessedQuery object.
            mode: 'fast' (no expansion), 'balanced' (1 expansion), or 'deep' (1-2 expansions).

        Returns:
            List of expanded query strings (excluding the original).
        """
        norm_mode = (mode or "balanced").strip().lower()
        if norm_mode == "fast":
            return []

        # Preserve quoted operator literals like `"site:evil.com" python` so expansions
        # cannot strip quotes and inject search operators downstream.
        raw_no_quotes = processed.clean_no_quotes or processed.clean_text
        if raw_no_quotes and cls._OPERATOR_TOKEN_RE.search(raw_no_quotes):
            base = processed.clean_text or raw_no_quotes
        else:
            base = raw_no_quotes
        if not base or len(base) < 3:
            return []

        expansions: list[str] = []
        low = base.lower()

        if processed.intent == "comparison":
            if any(w in low for w in cls.COMPARISON_KEYWORDS):
                for pat in cls.COMPARISON_PATTERNS:
                    m = pat.search(base)
                    if m:
                        item_a, item_b = m.group(1).strip(), m.group(3 if len(m.groups()) >= 3 else 2).strip()
                        item_a = item_a.strip("\"'「」『』【】()[]")
                        item_b = item_b.strip("\"'「」『』【】()[]")
                        if item_b.endswith("の"):
                            item_b = item_b[:-1].strip()
                        if item_a and item_b:
                            if norm_mode == "balanced":
                                expansions.append(f"{item_a} {item_b}")
                            else:
                                expansions.append(item_a)
                                expansions.append(item_b)
                            break

        elif processed.intent == "code":
            # For stack traces / file-path errors, distill the core error message first
            core = cls._strip_noisy_trace_tokens(base)
            if core and core.lower() != low and len(core) >= 6:
                expansions.append(core)
            if "documentation" not in low and "docs" not in low:
                if processed.language == "ja":
                    expansions.append(f"{base} 公式ドキュメント")
                else:
                    expansions.append(f"{base} documentation")
            if norm_mode == "deep" and "github" not in low:
                expansions.append(f"{base} github")

        elif processed.intent == "fresh":
            if ("cve" in low or "vulnerability" in low) and "advisory" not in low:
                expansions.append(f"{base} advisory")
            elif processed.freshness and processed.freshness.isdigit() and processed.freshness not in base:
                expansions.append(f"{base} {processed.freshness}")
            else:
                suffix = "最新 リリース" if processed.language == "ja" else "release notes"
                if suffix.split()[0] not in low:
                    expansions.append(f"{base} {suffix}")

        elif processed.intent == "howto":
            ht_suffix = "使い方" if processed.language == "ja" else "教程" if processed.language == "zh" else "tutorial"
            if ht_suffix not in low and "tutorial" not in low and "guide" not in low:
                expansions.append(f"{base} {ht_suffix}")
            if norm_mode == "deep":
                ex_suffix = "実装例" if processed.language == "ja" else "example"
                if ex_suffix not in low:
                    expansions.append(f"{base} {ex_suffix}")

        elif processed.intent == "research":
            if ("cve" in low or "vulnerability" in low) and "advisory" not in low:
                expansions.append(f"{base} advisory")
            elif any(w in low for w in ("paper", "arxiv", "論文", "survey")) and "arxiv" not in low:
                expansions.append(f"{base} arxiv")
            if norm_mode == "deep":
                if "architecture" not in low:
                    expansions.append(f"{base} 仕組み 解説" if processed.language == "ja" else f"{base} architecture")
                elif "internals" not in low and "overview" not in low:
                    expansions.append(f"{base} 詳細" if processed.language == "ja" else f"{base} internals")

        elif processed.intent == "factual" and norm_mode == "deep":
            expansions.append(f"{base} 概要" if processed.language == "ja" else f"{base} overview")

        # Distill conversational filler into a keyword-focused auxiliary query
        distilled = re.sub(
            r"(?:について教えて(?:ください)?|とは何ですか|とは\?|を教えて(?:ください)?|のやり方を教えて)",
            " ",
            base,
        )
        distilled = re.sub(
            r"(?i)^(?:please\s+)?(?:explain\s+how|tell\s+me\s+about|what\s+is|can\s+you\s+explain)\s+",
            " ",
            distilled,
        )
        distilled = re.sub(r"(?i)\s+(?:works|please)\s*\??$", " ", distilled)
        distilled = re.sub(r"[?？。!！]+$", "", distilled)
        distilled = re.sub(r"\s+", " ", distilled).strip()
        if distilled and distilled.lower() != low and len(distilled) >= 3:
            expansions.insert(0, distilled)

        # Deduplicate preserving order, neutralize any unquoted operator tokens,
        # and avoid exact match with base.
        deduped: list[str] = []
        base_cmp = re.sub(r"\s+", " ", base).strip().lower()
        for q in expansions:
            q_clean = cls._quote_unquoted_operators(re.sub(r"\s+", " ", q).strip())
            if q_clean and q_clean.lower() != low and q_clean.lower() != base_cmp and q_clean not in deduped:
                deduped.append(q_clean)

        max_exp = 2 if norm_mode == "deep" else 1
        return deduped[:max_exp]

    @classmethod
    def infer_auto_parameters(cls, processed: ProcessedQuery) -> dict[str, Any]:
        """Infer Tavily-style auto_parameters (topic, search_depth, time_range) from query."""
        topic = "general"
        low = (processed.clean_no_quotes or processed.original or "").lower()
        if processed.intent == "fresh" or any(w in low for w in ("news", "速報", "ニュース", "breaking")):
            topic = "news"
        elif any(k in low for k in ("決算", "株価")) or bool(
            re.search(r"\b(?:stock|stocks|earnings|10-k|10-q|finance)\b", low)
        ):
            topic = "finance"

        search_depth = "advanced" if processed.intent in ("research", "comparison") else "basic"
        time_range = processed.freshness if processed.freshness in ("day", "week", "month", "year") else None
        out: dict[str, Any] = {"topic": topic, "search_depth": search_depth}
        if time_range:
            out["time_range"] = time_range
        return out


def process_query(raw_query: str) -> ProcessedQuery:
    """Convenience helper to process a search query."""
    return QueryProcessor.parse_and_normalize(raw_query)


def normalize_query(raw_query: str) -> str:
    """Normalize query text, preserving operators and technical tokens."""
    return QueryProcessor.parse_and_normalize(raw_query).normalized


def classify_intent(raw_query: str) -> str:
    """Classify the search intent for a query."""
    return QueryProcessor.classify_intent(raw_query)


class DeterministicQueryPipeline:
    """Deterministic query normalization, intent classification, and expansion pipeline."""

    def process(self, raw_query: str, mode: str = "balanced") -> ProcessedQuery:
        """Process and expand query for the given mode."""
        proc = QueryProcessor.parse_and_normalize(raw_query)
        proc.expanded_queries = QueryProcessor.expand_query(proc, mode=mode)
        return proc


QueryContext = ProcessedQuery
