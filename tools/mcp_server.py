#!/usr/bin/env python3
"""SearXNG MCP (Model Context Protocol) stdio Server.

Provides a fast, zero-dependency MCP server conforming to the MCP 2024-11-05
specification. Enables AI coding agents (OpenCode, Claude Code, Cursor, Windsurf,
Cline, Roo Code, etc.) to query SearXNG for web search and content scraping.

Usage:
    python tools/mcp_server.py
"""

from __future__ import annotations

import contextlib
import datetime
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

# Ensure the tools directory is in sys.path so searxng_client can be imported
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import searxng_client
from url_normalizer import split_url_argument

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "searxng-for-windows"
SERVER_VERSION = "2.0.0"

_SEARCH_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": ["string", "object"]},
        "mode": {"type": "string"},
        "answer": {"type": ["string", "null"]},
        "report": {"type": ["string", "null"]},
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "score": {"type": "number"},
                    "snippet": {"type": "string"},
                },
            },
        },
        "sources": {"type": "array"},
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
}

_EXTRACT_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "raw_content": {"type": "string"},
                },
            },
        },
        "failed_results": {"type": "array"},
    },
}

_CRAWL_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "base_url": {"type": "string"},
        "results": {"type": "array"},
        "response_time": {"type": "number"},
    },
}

_SIMILAR_OUTPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "results": {"type": "array"},
    },
}

CONSOLIDATED_TOOLS_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "web_search",
        "description": (
            "Search the web with GenAI-grade ranking, vertical routing, and grounded evidence passages. "
            "WHEN TO USE: Open-ended keyword/question search, code/docs lookup, news, papers, compare/comparison/benchmark/vs evaluations, or multi-round research (mode='research'). "
            "WHEN NOT TO USE: If you already have specific URL(s) to read (use web_extract) or want sites similar to a known URL (use find_similar)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords or natural-language question."},
                "mode": {
                    "type": "string",
                    "description": "Search mode: 'fast' (snippets only), 'balanced' (top pages + evidence, default), 'deep' (multi-query + multi-round), or 'research' (iterative cited report).",
                    "enum": ["fast", "balanced", "deep", "research"],
                    "default": "balanced",
                },
                "count": {"type": "integer", "default": 5, "minimum": 1, "maximum": 50},
                "topic": {
                    "type": "string",
                    "description": "Vertical topic: 'general', 'news', or 'finance'.",
                    "enum": ["general", "news", "finance"],
                },
                "category": {
                    "type": "string",
                    "description": "Content vertical filter (e.g. 'code', 'research paper', 'github', 'news', 'pdf', 'it', 'science').",
                },
                "engines": {"type": "string", "description": "Optional comma-separated engine names."},
                "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                "start_date": {"type": "string", "description": "Optional ISO start date filter (YYYY-MM-DD)."},
                "end_date": {"type": "string", "description": "Optional ISO end date filter (YYYY-MM-DD)."},
                "include_domains": {"type": "array", "items": {"type": "string"}},
                "exclude_domains": {"type": "array", "items": {"type": "string"}},
                "include_answer": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include citation-grounded answer synthesis.",
                },
                "max_tokens": {"type": "integer", "default": 3000, "minimum": 500, "maximum": 16000},
                "page": {"type": "integer", "default": 1, "minimum": 1},
                "format": {"type": "string", "enum": ["markdown", "json_ai"], "default": "markdown"},
                "timeout": {
                    "type": "number",
                    "description": "Optional request timeout in seconds (default 30 for research).",
                    "minimum": 1,
                    "maximum": 120,
                },
            },
            "required": ["query"],
        },
        "outputSchema": _SEARCH_OUTPUT_SCHEMA,
    },
    {
        "name": "web_extract",
        "description": (
            "Extract clean Markdown/text and focused passages from one or more known URLs (HTML and PDF supported). "
            "WHEN TO USE: You already know the target URL(s) and want to read contents, fetch page body text, or get query-relevant highlights. "
            "WHEN NOT TO USE: You don't have URLs yet (use web_search) or want to discover pages across an entire site (use web_crawl)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "urls": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of 1 to 20 URLs to extract.",
                },
                "url": {"type": "string", "description": "Single URL shorthand when extracting one page."},
                "query": {"type": "string", "description": "Optional focus keywords to rank/select relevant passages."},
                "format": {"type": "string", "enum": ["markdown", "text"], "default": "markdown"},
                "max_length": {"type": "integer", "default": 6000, "minimum": 500, "maximum": 50000},
                "chunks_per_source": {"type": "integer", "default": 3, "minimum": 1, "maximum": 8},
            },
        },
        "outputSchema": _EXTRACT_OUTPUT_SCHEMA,
    },
    {
        "name": "web_crawl",
        "description": (
            "Discover links (map) or crawl multiple pages within a website/documentation domain safely. "
            "WHEN TO USE: Exploring documentation trees, finding subpages under a seed URL, or mapping site structure. "
            "WHEN NOT TO USE: Reading a single known page (use web_extract) or broad multi-site web search (use web_search)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Seed URL to crawl or map."},
                "mode": {"type": "string", "enum": ["crawl", "map"], "default": "crawl"},
                "instructions": {
                    "type": "string",
                    "description": "Optional natural-language focus instructions to rank pages/chunks.",
                },
                "max_depth": {"type": "integer", "default": 1, "minimum": 1, "maximum": 3},
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "minimum": 1,
                    "maximum": 100,
                    "description": "Max items (crawl: max 30, map: max 100).",
                },
                "select_paths": {"type": "array", "items": {"type": "string"}},
                "exclude_paths": {"type": "array", "items": {"type": "string"}},
                "allow_external": {"type": "boolean", "default": False},
                "format": {"type": "string", "enum": ["markdown", "text"], "default": "markdown"},
            },
            "required": ["url"],
        },
        "outputSchema": _CRAWL_OUTPUT_SCHEMA,
    },
    {
        "name": "find_similar",
        "description": (
            "Find web pages semantically and topically similar to a reference URL. "
            "WHEN TO USE: Discovering alternatives, competitors, related docs, or follow-up articles given an example URL. "
            "WHEN NOT TO USE: Searching by keywords (use web_search) or reading the URL itself (use web_extract)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Reference URL to find similar pages for."},
                "num_results": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                "exclude_source_domain": {"type": "boolean", "default": True},
                "include_domains": {"type": "array", "items": {"type": "string"}},
                "exclude_domains": {"type": "array", "items": {"type": "string"}},
                "category": {"type": "string"},
            },
            "required": ["url"],
        },
        "outputSchema": _SIMILAR_OUTPUT_SCHEMA,
    },
]

# Tool schemas exposed via MCP tools/list
TOOLS_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "searxng_search",
        "description": (
            "Unified web search & URL content extraction using SearXNG. "
            "Supports fast token-optimized json_lite snippets (default), one-pass deep search "
            "(parallel scraping + BM25 highlights via mode='deep' or search_depth), and automatic "
            "URL scraping when a URL (https://...) is passed as query."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search keywords, research question, or target URL (https://...).",
                },
                "count": {
                    "type": "integer",
                    "description": "Number of top results to return (default 5, min 1, max 50).",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 50,
                },
                "mode": {
                    "type": "string",
                    "description": "Optional execution mode: 'auto' (default), 'fast' (json_lite), 'balanced' (top passages), 'deep' (BM25 + scrape), or 'scrape'.",
                    "enum": ["auto", "fast", "balanced", "deep", "scrape"],
                    "default": "auto",
                },
                "search_depth": {
                    "type": "string",
                    "description": "Optional search depth ('basic', 'advanced', 'code', 'fast'). Setting this activates the unified pipeline.",
                    "enum": ["basic", "advanced", "code", "fast"],
                },
                "categories": {
                    "type": "string",
                    "description": "Optional search category filter (e.g., 'it', 'general', 'science').",
                },
                "engines": {
                    "type": "string",
                    "description": "Optional comma-separated search engine names (e.g., 'duckduckgo', 'bing').",
                },
                "time_range": {
                    "type": "string",
                    "description": "Optional time filter.",
                    "enum": ["day", "week", "month", "year"],
                },
                "include_highlights": {
                    "type": "boolean",
                    "description": "Whether to extract relevant passage highlights (default true).",
                    "default": True,
                },
                "include_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of domains to restrict search to (e.g. ['docs.python.org', 'github.com']).",
                },
                "exclude_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of domains to exclude.",
                },
                "max_tokens": {
                    "type": "integer",
                    "description": "Maximum token budget when using deep/unified mode (default 3000).",
                    "default": 3000,
                    "minimum": 500,
                    "maximum": 16000,
                },
                "page": {
                    "type": "integer",
                    "description": "Optional search page number (default 1).",
                    "default": 1,
                    "minimum": 1,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "searxng_scrape",
        "description": (
            "Extract readable text, optional BM25 passage highlights, and article content from a web page URL. "
            "Use this when search snippets are insufficient and you need the full "
            "body text or documentation from a specific webpage."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "The URL of the webpage to scrape and extract text from.",
                },
                "max_length": {
                    "type": "integer",
                    "description": "Maximum characters to return to conserve LLM context (default 4000).",
                    "default": 4000,
                    "minimum": 500,
                    "maximum": 50000,
                },
                "query": {
                    "type": "string",
                    "description": "Optional focus keywords for BM25 highlight extraction from the scraped page.",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "searxng_deep_search",
        "description": (
            "Exa/Tavily-like one-pass deep web search. Performs meta-search, automatically "
            "fetches top web pages in parallel, extracts clean relevant highlights via BM25, "
            "and reranks results using domain authority and intent routing. Returns rich "
            "context with minimal token usage in a single turn."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search keywords, research question, or URL.",
                },
                "search_depth": {
                    "type": "string",
                    "description": (
                        "Search depth: 'basic' (snippets only), 'advanced' (speculative scrape + highlights), "
                        "'code' (prioritize code/docs), or 'fast' (json_lite)."
                    ),
                    "enum": ["basic", "advanced", "code", "fast"],
                    "default": "advanced",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Number of top results to return (default 5, min 1, max 50).",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 50,
                },
                "include_highlights": {
                    "type": "boolean",
                    "description": "Whether to extract relevant passage highlights (default true).",
                    "default": True,
                },
                "include_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of domains to restrict search to (e.g. ['docs.python.org', 'github.com'])."
                    ),
                },
                "exclude_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of domains to exclude.",
                },
                "max_tokens": {
                    "type": "integer",
                    "description": "Maximum token budget for returned markdown context (default 3000).",
                    "default": 3000,
                    "minimum": 500,
                    "maximum": 16000,
                },
                "page": {
                    "type": "integer",
                    "description": "Optional search page number (default 1).",
                    "default": 1,
                    "minimum": 1,
                },
                "categories": {
                    "type": "string",
                    "description": "Optional search category filter (e.g., 'it', 'general', 'science').",
                },
                "engines": {
                    "type": "string",
                    "description": "Optional comma-separated search engine names (e.g., 'duckduckgo', 'bing').",
                },
                "time_range": {
                    "type": "string",
                    "description": "Optional time filter ('day', 'week', 'month', 'year').",
                    "enum": ["day", "week", "month", "year"],
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "searxng_retrieval",
        "description": (
            "High-quality retrieval API for AI agents and LLMs. Returns structured evidence "
            "passages with stable source IDs, heading context, relevance scores, and prompt injection defense."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search query or research question.",
                },
                "mode": {
                    "type": "string",
                    "description": "Retrieval mode: 'fast' (no scrape), 'balanced' (top pages scraped + passages), 'deep' (full multi-query deep search).",
                    "enum": ["fast", "balanced", "deep"],
                    "default": "balanced",
                },
                "count": {
                    "type": "integer",
                    "description": "Number of top results to return (default 5, min 1, max 50).",
                    "default": 5,
                    "minimum": 1,
                    "maximum": 50,
                },
                "categories": {
                    "type": "string",
                    "description": "Optional search category filter (e.g. 'it', 'general').",
                },
                "engines": {
                    "type": "string",
                    "description": "Optional comma-separated engine list (e.g. 'bing,duckduckgo').",
                },
                "time_range": {
                    "type": "string",
                    "description": "Optional time filter.",
                    "enum": ["day", "week", "month", "year"],
                },
                "include_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of domains to restrict to.",
                },
                "exclude_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional list of domains to exclude.",
                },
                "format": {
                    "type": "string",
                    "description": "Output format: 'markdown' (default) or 'json_ai' (structured schema).",
                    "enum": ["markdown", "json_ai"],
                    "default": "markdown",
                },
                "page": {
                    "type": "integer",
                    "description": "Optional search page number (default 1).",
                    "default": 1,
                    "minimum": 1,
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "searxng_health",
        "description": (
            "[Deprecated alias — check server health] Check the health and reachability of the local SearXNG server instance."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
    *CONSOLIDATED_TOOLS_DEFINITIONS,
]


def log_debug(msg: str) -> None:
    """Log debug information to stderr so stdout is strictly preserved for JSON-RPC."""
    sys.stderr.write(f"[SearXNG MCP] {msg}\n")
    sys.stderr.flush()


_sanitize_json_value = searxng_client.sanitize_json_value


def send_response(response: dict[str, Any]) -> bool:
    """Serialize and write a JSON-RPC response to stdout followed by a newline.

    Returns False if the output pipe is closed/broken so stdio loops can exit cleanly.
    """
    body = json.dumps(_sanitize_json_value(response), ensure_ascii=False, allow_nan=False)
    try:
        sys.stdout.write(body + "\n")
        sys.stdout.flush()
        return True
    except BrokenPipeError, OSError:
        return False


def make_jsonrpc_error(msg_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    """Construct a standard JSON-RPC 2.0 error object."""
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": err}


def handle_initialize(msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Handle MCP initialize handshake."""
    log_debug("Client initialized connection")
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {
                "tools": {
                    "listChanged": False,
                },
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
            },
        },
    }


def _use_consolidated_toolset(explicit: bool | None = None) -> bool:
    if explicit is not None:
        return explicit
    raw = (os.environ.get("SEARXNG_MCP_TOOLSET") or "").strip().lower()
    return raw in ("consolidated", "v2", "clean")


def handle_tools_list(msg_id: Any, params: dict[str, Any], *, consolidated: bool | None = None) -> dict[str, Any]:
    """Handle tools/list request."""
    _ = params
    tools = CONSOLIDATED_TOOLS_DEFINITIONS if _use_consolidated_toolset(consolidated) else TOOLS_DEFINITIONS
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "result": {
            "tools": tools,
        },
    }


def _parse_bool(val: Any, default: bool = True) -> bool:
    """Parse a boolean value supporting booleans, finite numbers, and common string values."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, float):
        if not math.isfinite(val):
            return default
        return bool(val)
    if isinstance(val, int):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
        return default
    return default


def _first_present(*values: Any) -> Any:
    """Return the first value that is neither None nor an empty string."""
    for v in values:
        if v is not None and v != "":
            return v
    return None


def _parse_bounded_int(raw: Any, default: int, minimum: int, maximum: int | None = None) -> int:
    """Coerce an untrusted tool argument to a bounded int without raising OverflowError."""
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = int(raw)
    except ValueError, TypeError, OverflowError:
        return default
    if maximum is not None:
        return max(minimum, min(val, maximum))
    return max(minimum, val)


def _is_url_query(text: str) -> bool:
    try:
        from agentic_search import is_url_input

        return is_url_input(text)
    except ImportError:
        s = (text or "").strip()
        return (" " not in s) and s.lower().startswith(("http://", "https://"))


def _resolve_effective_mode(mode: str, search_depth: Any, query: str) -> str:
    """Resolve the effective unified-search mode honoring an explicit ``mode``.

    An explicit ``mode`` wins over ``search_depth``: ``mode="fast"`` stays
    fast even if a depth like ``"advanced"`` is also present, and
    ``mode="deep"`` stays deep even if ``search_depth="fast"`` is passed.
    URL inputs still resolve to ``"scrape"``. ``"auto"`` falls back to depth
    (``"fast"`` depth implies fast, ``"balanced"`` implies balanced, otherwise deep).
    """
    norm = mode.strip().lower() if isinstance(mode, str) else "auto"
    if norm == "scrape" or _is_url_query(query):
        return "scrape"
    if norm in ("fast", "balanced", "deep"):
        return norm
    depth_norm = search_depth.strip().lower() if isinstance(search_depth, str) else ""
    if depth_norm == "fast":
        return "fast"
    if depth_norm in ("balanced", "retrieval"):
        return "balanced"
    return "deep"


def _clean_domain_list(raw: Any) -> list[str] | None:
    """Normalize and clean domain filters, discarding empty or whitespace entries."""
    if not isinstance(raw, list):
        return None
    cleaned = [str(d).strip() for d in raw if d and str(d).strip()]
    return cleaned if cleaned else None


_CONSOLIDATED_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in CONSOLIDATED_TOOLS_DEFINITIONS)
_TOOL_SCHEMAS_BY_NAME: dict[str, dict[str, Any]] = {
    t["name"]: t["inputSchema"] for t in TOOLS_DEFINITIONS if isinstance(t.get("inputSchema"), dict)
}


def _is_valid_iso_date(val: str) -> bool:
    s = val.strip()
    if not s:
        return True
    try:
        datetime.date.fromisoformat(s)
        return True
    except ValueError:
        pass
    try:
        iso_cand = s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s
        datetime.datetime.fromisoformat(iso_cand)
        return True
    except ValueError:
        return False


def _validate_tool_arguments(tool_name: str, arguments: dict[str, Any]) -> str | None:
    """Validate enum, type, date, and timeout constraints against tool inputSchema."""
    schema = _TOOL_SCHEMAS_BY_NAME.get(tool_name)
    if not schema:
        return None
    props = schema.get("properties")
    if not isinstance(props, dict):
        return None
    for key, val in arguments.items():
        if val is None or key not in props:
            continue
        p_spec = props[key]
        if not isinstance(p_spec, dict):
            continue
        p_type = p_spec.get("type")
        if p_type == "string":
            if not isinstance(val, str):
                return f"Invalid params: '{key}' must be a string"
            enum_vals = p_spec.get("enum")
            if isinstance(enum_vals, list):
                cleaned_val = val.strip().lower()
                if cleaned_val and cleaned_val not in {str(ev).lower() for ev in enum_vals}:
                    return f"Invalid params: '{key}' must be one of {enum_vals}"
            if key in ("start_date", "end_date") and val.strip() and not _is_valid_iso_date(val):
                return f"Invalid params: '{key}' must be a valid ISO date (YYYY-MM-DD)"
        elif p_type == "integer":
            if isinstance(val, (bool, dict, list)):
                return f"Invalid params: '{key}' must be an integer"
            if isinstance(val, float):
                if not math.isfinite(val) or not val.is_integer():
                    return f"Invalid params: '{key}' must be an integer"
            elif isinstance(val, str):
                try:
                    int(val.strip())
                except ValueError:
                    return f"Invalid params: '{key}' must be an integer"
            elif not isinstance(val, int):
                return f"Invalid params: '{key}' must be an integer"
        elif p_type == "number":
            if isinstance(val, (bool, dict, list)):
                return f"Invalid params: '{key}' must be a number"
            try:
                num_val = float(val)
            except TypeError, ValueError, OverflowError:
                return f"Invalid params: '{key}' must be a number"
            if not math.isfinite(num_val):
                return f"Invalid params: '{key}' must be a finite number"
            min_v = p_spec.get("minimum")
            max_v = p_spec.get("maximum")
            if (isinstance(min_v, (int, float)) and num_val < float(min_v)) or (
                isinstance(max_v, (int, float)) and num_val > float(max_v)
            ):
                return f"Invalid params: '{key}' must be between {min_v} and {max_v}"
        elif p_type == "boolean":
            if not isinstance(val, (bool, int, str)):
                return f"Invalid params: '{key}' must be a boolean"
        elif p_type == "array" and not isinstance(val, list):
            return f"Invalid params: '{key}' must be an array"
    return None


def _validate_optional_str_list_arg(arguments: dict[str, Any], key: str) -> tuple[list[str] | None, str | None]:
    raw = arguments.get(key)
    if raw is None:
        return None, None
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        return None, f"Invalid params: '{key}' must be an array of strings"
    cleaned = [item.strip() for item in raw if item.strip()]
    return (cleaned or None), None


def _build_inprocess_client(
    search_func: Callable[..., dict[str, Any]] | None,
    scrape_func: Callable[..., dict[str, Any]] | None,
    cache: Any = None,
) -> Any:
    """Return a thin adapter matching searxng_client API backed by in-process callables."""
    if search_func is None and scrape_func is None:
        return searxng_client

    import agentic_search
    import compat_api

    s_fn = search_func or searxng_client.search
    sc_fn = scrape_func or searxng_client.scrape

    class _InProcessClient:
        @staticmethod
        def search(**kwargs: Any) -> dict[str, Any]:
            return s_fn(**kwargs)

        @staticmethod
        def scrape(**kwargs: Any) -> dict[str, Any]:
            from url_normalizer import is_safe_retrieval_url as _is_safe_url

            target_u = str(kwargs.get("url") or "").strip()
            if not target_u or not _is_safe_url(target_u, resolve_dns=True):
                return {"url": target_u, "content": "", "error": "Blocked unsafe URL", "error_code": "blocked"}
            from callable_compat import call_with_supported_kwargs

            return call_with_supported_kwargs(sc_fn, **kwargs)

        @staticmethod
        def unified_search(**kwargs: Any) -> dict[str, Any]:
            return agentic_search.execute_unified_search(search_func=s_fn, scrape_func=sc_fn, cache=cache, **kwargs)

        @staticmethod
        def search_deep(**kwargs: Any) -> dict[str, Any]:
            return agentic_search.execute_deep_search(search_func=s_fn, scrape_func=sc_fn, cache=cache, **kwargs)

        @staticmethod
        def retrieval_search(include_answer: bool = False, **kwargs: Any) -> dict[str, Any]:
            t0 = time.monotonic()
            resp = agentic_search.execute_retrieval_search(
                search_func=s_fn,
                scrape_func=sc_fn,
                cache=cache,
                **kwargs,
            )
            data = resp.to_dict()
            data["markdown"] = resp.to_markdown()
            if include_answer and resp.results:
                import llm_layer

                eff_timeout = searxng_client._resolve_timeout(kwargs.get("timeout"))
                rem_timeout = max(0.0, eff_timeout - (time.monotonic() - t0))
                synth = llm_layer.OptionalLLMLayer().synthesize_answer(
                    kwargs.get("query", ""), resp.results, depth="basic", timeout=rem_timeout
                )
                if synth.get("answer"):
                    data["answer"] = synth["answer"]
                    data["answer_mode"] = synth.get("answer_mode", "extractive")
                    data["citations"] = synth.get("citations", [])
                else:
                    data["answer_mode"] = synth.get("answer_mode") or "blocked"
            if not resp.results and resp.warnings:
                data["error"] = "; ".join(resp.warnings)
            return data

        @staticmethod
        def extract_urls(
            urls: Any,
            *,
            output_format: str = "markdown",
            query: str = "",
            chunks_per_source: int = 3,
            max_length: int | None = None,
            **_: Any,
        ) -> dict[str, Any]:
            payload: dict[str, Any] = {
                "urls": urls,
                "format": output_format,
                "query": query,
                "chunks_per_source": chunks_per_source,
            }
            if max_length is not None:
                payload["max_length"] = max_length
            body, _status = compat_api.handle_tavily_extract(payload, scrape_func=sc_fn, cache=cache)
            return body

        @staticmethod
        def crawl_url(url: str, *, output_format: str = "markdown", **kwargs: Any) -> dict[str, Any]:
            body, _ = compat_api.handle_tavily_crawl(
                {"url": url, "format": output_format, **kwargs}, scrape_func=sc_fn, cache=cache
            )
            return body

        @staticmethod
        def map_url(url: str, **kwargs: Any) -> dict[str, Any]:
            body, _ = compat_api.handle_tavily_map({"url": url, **kwargs}, scrape_func=sc_fn, cache=cache)
            return body

        @staticmethod
        def find_similar_urls(
            url: str,
            *,
            num_results: int = 10,
            exclude_source_domain: bool = True,
            include_domains: Any = None,
            exclude_domains: Any = None,
            category: str = "",
            **_: Any,
        ) -> dict[str, Any]:
            body, _status = compat_api.handle_exa_find_similar(
                {
                    "url": url,
                    "numResults": num_results,
                    "excludeSourceDomain": exclude_source_domain,
                    "includeDomains": include_domains,
                    "excludeDomains": exclude_domains,
                    "category": category,
                },
                search_func=s_fn,
                scrape_func=sc_fn,
                cache=cache,
            )
            return body

        @staticmethod
        def research_query(**kwargs: Any) -> dict[str, Any]:
            body, _ = compat_api.handle_research(kwargs, search_func=s_fn, scrape_func=sc_fn, cache=cache)
            return body

        @staticmethod
        def check_health() -> tuple[bool, str]:
            return True, "In-process SearXNG server active"

        format_markdown = staticmethod(searxng_client.format_markdown)
        format_search_markdown = staticmethod(searxng_client.format_search_markdown)
        format_scrape_markdown = staticmethod(searxng_client.format_scrape_markdown)
        format_deep_search_markdown = staticmethod(searxng_client.format_deep_search_markdown)

    return _InProcessClient


def _build_structured_content(data: Any, defaults: dict[str, Any]) -> dict[str, Any]:
    """Sanitize a dict payload for MCP ``structuredContent`` and ensure schema-expected keys exist."""
    raw = _sanitize_json_value(dict(data)) if isinstance(data, dict) else {}
    out: dict[str, Any] = raw if isinstance(raw, dict) else {}
    for key, val in defaults.items():
        out.setdefault(key, val)
    return out


def handle_tools_call(
    msg_id: Any,
    params: dict[str, Any],
    *,
    consolidated: bool | None = None,
    search_func: Callable[..., dict[str, Any]] | None = None,
    scrape_func: Callable[..., dict[str, Any]] | None = None,
    cache: Any = None,
) -> dict[str, Any]:
    """Handle tools/call request by executing the specified SearXNG tool."""
    tool_name = params.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        return make_jsonrpc_error(msg_id, -32602, "Invalid params: tool name must be a non-empty string")
    if _use_consolidated_toolset(consolidated) and tool_name not in _CONSOLIDATED_TOOL_NAMES:
        return make_jsonrpc_error(msg_id, -32602, f"Tool '{tool_name}' is not available in consolidated mode")
    raw_args = params.get("arguments")
    if "arguments" in params and raw_args is not None and not isinstance(raw_args, dict):
        return make_jsonrpc_error(msg_id, -32602, "Invalid params: arguments must be an object")
    arguments: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

    client = _build_inprocess_client(search_func, scrape_func, cache)

    # Validate filter array types strictly so malformed strings never widen scope silently.
    for filter_key in ("include_domains", "exclude_domains", "select_paths", "exclude_paths"):
        if filter_key in arguments:
            _, f_err = _validate_optional_str_list_arg(arguments, filter_key)
            if f_err:
                return make_jsonrpc_error(msg_id, -32602, f_err)

    schema_err = _validate_tool_arguments(tool_name, arguments)
    if schema_err:
        return make_jsonrpc_error(msg_id, -32602, schema_err)

    # Log only the tool name: full arguments can contain sensitive user
    # queries/URLs and stderr is often captured by clients.
    log_debug(f"Calling tool '{tool_name}'")

    if tool_name == "searxng_search":
        query = str(arguments.get("query") or "")
        count = _parse_bounded_int(_first_present(arguments.get("count"), 5), default=5, minimum=1, maximum=50)
        categories = str(arguments.get("categories") or "")
        engines = str(arguments.get("engines") or "")
        time_range = str(arguments.get("time_range") or "")
        mode = str(arguments.get("mode") or "auto").strip().lower()
        search_depth = arguments.get("search_depth")
        raw_hl = arguments.get("include_highlights")
        include_highlights = _parse_bool(raw_hl, default=True)
        include_domains = _clean_domain_list(arguments.get("include_domains"))
        exclude_domains = _clean_domain_list(arguments.get("exclude_domains"))
        page = _parse_bounded_int(
            _first_present(arguments.get("page"), arguments.get("pageno"), 1), default=1, minimum=1, maximum=100
        )

        use_unified = (
            mode in ("fast", "balanced", "deep", "scrape")
            or search_depth is not None
            or bool(include_domains)
            or bool(exclude_domains)
            or (raw_hl is not None and not include_highlights)
            or (mode == "auto" and _is_url_query(query))
        )

        if mode == "balanced":
            max_tokens = _parse_bounded_int(arguments.get("max_tokens", 3000), default=3000, minimum=500, maximum=16000)
            ret_kwargs: dict[str, Any] = {
                "query": query,
                "mode": "balanced",
                "count": count,
                "categories": categories,
                "engines": engines,
                "time_range": time_range,
                "include_domains": include_domains,
                "exclude_domains": exclude_domains,
                "max_tokens": max_tokens,
            }
            if page > 1:
                ret_kwargs["pageno"] = page
            data = client.retrieval_search(**ret_kwargs)
            is_error = bool(data.get("error"))
            formatted_text = client.format_markdown(data)
        elif use_unified:
            max_tokens = _parse_bounded_int(arguments.get("max_tokens", 3000), default=3000, minimum=500, maximum=16000)
            effective_mode = _resolve_effective_mode(mode, search_depth, query)
            uni_kwargs: dict[str, Any] = {
                "query": query,
                "mode": effective_mode,
                "search_depth": str(search_depth or "advanced"),
                "max_results": count,
                "include_highlights": include_highlights,
                "categories": categories,
                "engines": engines,
                "time_range": time_range,
                "include_domains": include_domains,
                "exclude_domains": exclude_domains,
                "max_tokens": max_tokens,
            }
            if page > 1:
                uni_kwargs["pageno"] = page
            data = client.unified_search(**uni_kwargs)
            is_error = bool(data.get("error"))
            formatted_text = client.format_markdown(data)
        else:
            search_kwargs: dict[str, Any] = {
                "query": query,
                "count": count,
                "categories": categories,
                "engines": engines,
                "time_range": time_range,
            }
            if page > 1:
                search_kwargs["pageno"] = page
            data = client.search(**search_kwargs)
            is_error = bool(data.get("error"))
            formatted_text = client.format_search_markdown(data)

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": formatted_text}],
                "isError": is_error,
            },
        }

    elif tool_name == "searxng_retrieval":
        query = str(arguments.get("query") or "")
        ret_mode = str(arguments.get("mode") or "balanced").strip().lower()
        if ret_mode not in ("fast", "balanced", "deep"):
            ret_mode = "balanced"
        count = _parse_bounded_int(_first_present(arguments.get("count"), 5), default=5, minimum=1, maximum=50)
        categories = str(arguments.get("categories") or "")
        engines = str(arguments.get("engines") or "")
        time_range = str(arguments.get("time_range") or "")
        include_domains = _clean_domain_list(arguments.get("include_domains"))
        exclude_domains = _clean_domain_list(arguments.get("exclude_domains"))
        out_format = str(arguments.get("format") or "markdown").strip().lower()
        page = _parse_bounded_int(
            _first_present(arguments.get("page"), arguments.get("pageno"), 1), default=1, minimum=1, maximum=100
        )

        ret_kwargs = {
            "query": query,
            "mode": ret_mode,
            "count": count,
            "categories": categories,
            "engines": engines,
            "time_range": time_range,
            "include_domains": include_domains,
            "exclude_domains": exclude_domains,
        }
        if page > 1:
            ret_kwargs["pageno"] = page
        data = client.retrieval_search(**ret_kwargs)
        is_error = bool(data.get("error"))
        if out_format == "json_ai":
            formatted_text = json.dumps(_sanitize_json_value(data), ensure_ascii=False, indent=2, allow_nan=False)
        else:
            formatted_text = client.format_markdown(data)

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": formatted_text}],
                "isError": is_error,
            },
        }

    elif tool_name == "searxng_scrape":
        url = str(arguments.get("url") or "")
        max_length = _parse_bounded_int(arguments.get("max_length", 4000), default=4000, minimum=500, maximum=50000)
        focus_query = str(arguments.get("query") or "").strip()

        if focus_query:
            data = client.unified_search(
                query=url,
                mode="scrape",
                focus_query=focus_query,
                max_scrape_length=max_length,
            )
            is_error = bool(data.get("error"))
            formatted_text = client.format_markdown(data)
        else:
            data = client.scrape(url=url, max_length=max_length)
            is_error = bool(data.get("error"))
            formatted_text = client.format_scrape_markdown(data)

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": formatted_text}],
                "isError": is_error,
            },
        }

    elif tool_name == "searxng_deep_search":
        query = str(arguments.get("query") or "")
        search_depth = str(arguments.get("search_depth") or "advanced")
        max_results = _parse_bounded_int(
            _first_present(arguments.get("max_results"), 5), default=5, minimum=1, maximum=50
        )
        raw_hl = arguments.get("include_highlights")
        include_highlights = _parse_bool(raw_hl, default=True)
        include_domains = _clean_domain_list(arguments.get("include_domains"))
        exclude_domains = _clean_domain_list(arguments.get("exclude_domains"))
        max_tokens = _parse_bounded_int(
            _first_present(arguments.get("max_tokens"), 3000), default=3000, minimum=500, maximum=16000
        )
        page = _parse_bounded_int(
            _first_present(arguments.get("page"), arguments.get("pageno"), 1), default=1, minimum=1, maximum=100
        )

        categories = str(_first_present(arguments.get("categories"), arguments.get("category"), "")).strip()
        engines = str(_first_present(arguments.get("engines"), arguments.get("engine"), "")).strip()
        time_range = str(arguments.get("time_range") or "").strip()

        deep_kwargs = {
            "query": query,
            "search_depth": search_depth,
            "max_results": max_results,
            "include_highlights": include_highlights,
            "include_domains": include_domains,
            "exclude_domains": exclude_domains,
            "max_tokens": max_tokens,
        }
        if page > 1:
            deep_kwargs["pageno"] = page
        if categories:
            deep_kwargs["categories"] = categories
        if engines:
            deep_kwargs["engines"] = engines
        if time_range:
            deep_kwargs["time_range"] = time_range
        data = client.search_deep(**deep_kwargs)
        is_error = bool(data.get("error"))
        formatted_text = client.format_deep_search_markdown(data)

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": formatted_text}],
                "isError": is_error,
            },
        }

    elif tool_name == "web_search":
        t_ws = time.monotonic()
        raw_query = arguments.get("query")
        if not isinstance(raw_query, str) or not raw_query.strip():
            return make_jsonrpc_error(msg_id, -32602, "Invalid params: missing required field 'query'")
        query = raw_query
        w_mode = str(arguments.get("mode") or "balanced").strip().lower()
        count = _parse_bounded_int(_first_present(arguments.get("count"), 5), default=5, minimum=1, maximum=50)
        topic = str(arguments.get("topic") or "").strip().lower()
        category = str(arguments.get("category") or "").strip().lower()
        engines = str(arguments.get("engines") or "").strip()
        time_range = str(arguments.get("time_range") or "").strip().lower()
        start_date = arguments.get("start_date")
        end_date = arguments.get("end_date")
        include_domains = _clean_domain_list(arguments.get("include_domains"))
        exclude_domains = _clean_domain_list(arguments.get("exclude_domains"))
        include_answer = _parse_bool(arguments.get("include_answer"), default=False)
        max_tokens = _parse_bounded_int(arguments.get("max_tokens", 3000), default=3000, minimum=500, maximum=16000)
        page = _parse_bounded_int(
            _first_present(arguments.get("page"), arguments.get("pageno"), 1), default=1, minimum=1, maximum=100
        )
        out_format = str(arguments.get("format") or "markdown").strip().lower()
        parsed_timeout: float | None = None
        raw_timeout = arguments.get("timeout")
        if raw_timeout is not None and not isinstance(raw_timeout, bool):
            try:
                t_val = float(raw_timeout)
                if math.isfinite(t_val) and 1.0 <= t_val <= 120.0:
                    parsed_timeout = t_val
            except TypeError, ValueError, OverflowError:
                pass

        if w_mode == "research":
            res_kwargs: dict[str, Any] = {"query": query, "max_results": count}
            valid_cat = (
                category if category in ("general", "it", "science", "news", "files", "images", "videos") else ""
            )
            if valid_cat:
                res_kwargs["categories"] = valid_cat
            if category:
                res_kwargs["category"] = category
            if topic:
                res_kwargs["topic"] = topic
            if engines:
                res_kwargs["engines"] = engines
            if time_range:
                res_kwargs["time_range"] = time_range
            if include_domains:
                res_kwargs["include_domains"] = include_domains
            if exclude_domains:
                res_kwargs["exclude_domains"] = exclude_domains
            if start_date:
                res_kwargs["start_date"] = str(start_date)
            if end_date:
                res_kwargs["end_date"] = str(end_date)
            if parsed_timeout is not None:
                res_kwargs["timeout"] = parsed_timeout
            data = client.research_query(**res_kwargs)
            is_error = bool(data.get("error"))
            raw_sources = data.get("sources") if isinstance(data, dict) else None
            safe_sources = [s for s in raw_sources if isinstance(s, dict)] if isinstance(raw_sources, list) else []
            structured_research = _build_structured_content(
                data,
                {
                    "query": query,
                    "mode": "research",
                    "results": safe_sources,
                },
            )
            if out_format == "json_ai":
                formatted_text = json.dumps(_sanitize_json_value(data), ensure_ascii=False, indent=2, allow_nan=False)
            elif is_error:
                formatted_text = f"Error: {data.get('error') or 'Research request failed'}"
            else:
                formatted_text = f"## Research Report: `{query}`\n\n{data.get('report') or data.get('answer') or ''}"
                if safe_sources:
                    src_lines: list[str] = []
                    for s in safe_sources:
                        sid = str(s.get("id") or "")
                        s_url = str(s.get("url") or "")
                        s_title = str(s.get("title") or s_url or sid)
                        st, su = searxng_client._escape_markdown_link(s_title, s_url)
                        prefix = f"[{sid}] " if sid else ""
                        src_lines.append(f"- {prefix}[{st}]({su})" if su else f"- {prefix}{st}")
                    formatted_text += "\n\n## Sources\n" + "\n".join(src_lines)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": formatted_text}],
                    "structuredContent": structured_research,
                    "isError": is_error,
                },
            }

        if w_mode not in ("fast", "balanced", "deep"):
            w_mode = "balanced"
        ret_kwargs = {
            "query": query,
            "mode": w_mode,
            "count": count,
            "categories": category
            if category in ("general", "it", "science", "news", "files", "images", "videos")
            else "",
            "engines": engines,
            "time_range": time_range,
            "include_domains": include_domains,
            "exclude_domains": exclude_domains,
            "topic": topic,
            "category": category,
            "start_date": str(start_date) if start_date else None,
            "end_date": str(end_date) if end_date else None,
            "max_tokens": max_tokens,
        }
        if page > 1:
            ret_kwargs["pageno"] = page
        if include_answer:
            ret_kwargs["include_answer"] = True
        if parsed_timeout is not None:
            ret_kwargs["timeout"] = parsed_timeout
        data = client.retrieval_search(**ret_kwargs)
        # Never re-synthesize over results that retrieval_search already excluded (e.g. prompt injection).
        if (
            include_answer
            and not data.get("error")
            and not data.get("answer")
            and data.get("answer_mode") not in ("blocked", "none")
            and data.get("results")
        ):
            import llm_layer
            import retrieval_models
            from passage_chunker import EvidencePassage

            def _safe_score(raw_sc: Any) -> float:
                if isinstance(raw_sc, bool) or raw_sc is None:
                    return 0.0
                try:
                    val = float(raw_sc)
                    return val if math.isfinite(val) else 0.0
                except TypeError, ValueError, OverflowError:
                    return 0.0

            r_items: list[retrieval_models.RetrievalResultItem] = []
            for idx, r in enumerate(data.get("results") or [], start=1):
                if not isinstance(r, dict):
                    continue
                ev_list: list[EvidencePassage] = []
                for ev in r.get("evidence") or []:
                    if isinstance(ev, dict) and ev.get("text"):
                        ev_flags = (
                            [f for f in (ev.get("security_flags") or []) if isinstance(f, str)]
                            if isinstance(ev.get("security_flags"), list)
                            else []
                        )
                        ev_list.append(
                            EvidencePassage(
                                id=str(ev.get("id") or ""),
                                source_id=str(ev.get("source_id") or r.get("id") or f"src_{idx:02d}"),
                                text=str(ev.get("text") or ""),
                                heading=str(ev.get("heading") or "General"),
                                score=_safe_score(ev.get("score")),
                                security_flags=ev_flags,
                            )
                        )
                raw_flags = r.get("security_flags")
                sec_flags = [f for f in raw_flags if isinstance(f, str)] if isinstance(raw_flags, list) else []
                r_items.append(
                    retrieval_models.RetrievalResultItem(
                        id=str(r.get("id") or f"src_{idx:02d}"),
                        url=str(r.get("url") or ""),
                        title=str(r.get("title") or ""),
                        snippet=str(r.get("snippet") or r.get("content") or ""),
                        score=_safe_score(r.get("score")),
                        evidence=ev_list,
                        security_flags=sec_flags,
                    )
                )
            if r_items:
                budget_ws = parsed_timeout if parsed_timeout is not None else searxng_client.get_timeout()
                rem_ws = max(0.0, budget_ws - (time.monotonic() - t_ws))
                synth = llm_layer.OptionalLLMLayer().synthesize_answer(query, r_items, depth="basic", timeout=rem_ws)
                data["answer_mode"] = synth.get("answer_mode") or "none"
                if synth.get("answer"):
                    data["answer"] = synth["answer"]
                    data["answer_mode"] = synth.get("answer_mode", "extractive")
                    data["citations"] = synth.get("citations", [])

        is_error = bool(data.get("error"))
        if out_format == "json_ai":
            formatted_text = json.dumps(_sanitize_json_value(data), ensure_ascii=False, indent=2, allow_nan=False)
        else:
            ans_prefix = f"**Answer:** {data['answer']}\n\n" if data.get("answer") else ""
            formatted_text = ans_prefix + client.format_markdown(data)

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": formatted_text}],
                "structuredContent": _build_structured_content(
                    data,
                    {"query": query, "mode": w_mode, "results": []},
                ),
                "isError": is_error,
            },
        }

    elif tool_name == "web_extract":
        raw_urls = arguments.get("urls")
        raw_single_u = arguments.get("url")
        if raw_urls is not None and not isinstance(raw_urls, (list, str)):
            return make_jsonrpc_error(msg_id, -32602, "Invalid params: 'urls' must be an array or string")
        if raw_single_u is not None and not isinstance(raw_single_u, str):
            return make_jsonrpc_error(msg_id, -32602, "Invalid params: 'url' must be a string")
        single_u = (raw_single_u or "").strip()
        if isinstance(raw_urls, list):
            if any(not isinstance(u, str) for u in raw_urls):
                return make_jsonrpc_error(msg_id, -32602, "Invalid params: 'urls' elements must be strings")
            url_list = [u.strip() for u in raw_urls if u.strip()]
        elif isinstance(raw_urls, str) and raw_urls.strip():
            url_list = split_url_argument(raw_urls)
        elif single_u:
            url_list = [single_u]
        else:
            url_list = []

        if not url_list:
            return make_jsonrpc_error(msg_id, -32602, "Invalid params: missing required field 'urls' or 'url'")

        focus_q = str(arguments.get("query") or "").strip()
        fmt = "text" if str(arguments.get("format") or "markdown").strip().lower() == "text" else "markdown"
        max_length = _parse_bounded_int(arguments.get("max_length", 6000), default=6000, minimum=500, maximum=50000)
        chunks_per_source = _parse_bounded_int(arguments.get("chunks_per_source", 3), default=3, minimum=1, maximum=8)

        # Route all web_extract requests (including single URLs) through extract_urls()
        # so caching, Markdown extraction, and prompt-injection scanning always run uniformly.
        data = client.extract_urls(
            url_list,
            output_format=fmt,
            query=focus_q,
            chunks_per_source=chunks_per_source,
            max_length=max_length,
        )
        raw_res_list = data.get("results") if isinstance(data, dict) else None
        ok_rows = [r for r in raw_res_list if isinstance(r, dict)] if isinstance(raw_res_list, list) else []
        raw_fail_list = data.get("failed_results") if isinstance(data, dict) else None
        fail_rows = [f for f in raw_fail_list if isinstance(f, dict)] if isinstance(raw_fail_list, list) else []
        is_error = bool(data.get("error") or (not ok_rows and fail_rows))
        structured_extract = _build_structured_content(
            data,
            {"results": [], "failed_results": []},
        )
        parts = [f"## {r.get('url')}\n\n{str(r.get('raw_content') or '')[:max_length]}" for r in ok_rows]
        if fail_rows:
            parts.append("### Failed\n" + "\n".join(f"- {f.get('url')}: {f.get('error')}" for f in fail_rows))
        if data.get("error") and not parts:
            parts.append(f"### Extract Error\n\n{data['error']}")
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": "\n\n---\n\n".join(parts) or "No content extracted."}],
                "structuredContent": structured_extract,
                "isError": is_error,
            },
        }

    elif tool_name == "web_crawl":
        url = str(arguments.get("url") or "").strip()
        if not url:
            return make_jsonrpc_error(msg_id, -32602, "Invalid params: missing required field 'url'")
        c_mode = str(arguments.get("mode") or "crawl").strip().lower()
        instructions = str(arguments.get("instructions") or "").strip()
        max_depth = _parse_bounded_int(arguments.get("max_depth", 1), default=1, minimum=1, maximum=3)
        limit_max = 100 if c_mode == "map" else 30
        limit = _parse_bounded_int(arguments.get("limit", 10), default=10, minimum=1, maximum=limit_max)
        select_paths = _clean_domain_list(arguments.get("select_paths"))
        exclude_paths = _clean_domain_list(arguments.get("exclude_paths"))
        allow_external = _parse_bool(arguments.get("allow_external"), default=False)
        fmt = "text" if str(arguments.get("format") or "markdown").strip().lower() == "text" else "markdown"

        if c_mode == "map":
            data = client.map_url(
                url,
                instructions=instructions,
                max_depth=max_depth,
                limit=limit,
                select_paths=select_paths,
                exclude_paths=exclude_paths,
                allow_external=allow_external,
            )
            raw_urls_found = data.get("results")
            urls_found = [u for u in raw_urls_found if isinstance(u, str)] if isinstance(raw_urls_found, list) else []
            md_out = f"## Site Map: `{url}` ({len(urls_found)} URLs)\n\n" + "\n".join(f"- {u}" for u in urls_found)
        else:
            data = client.crawl_url(
                url,
                instructions=instructions,
                max_depth=max_depth,
                limit=limit,
                select_paths=select_paths,
                exclude_paths=exclude_paths,
                allow_external=allow_external,
                output_format=fmt,
            )
            raw_crawled = data.get("results")
            crawled = [r for r in raw_crawled if isinstance(r, dict)] if isinstance(raw_crawled, list) else []
            md_blocks = [f"### {r.get('url')}\n\n{str(r.get('raw_content') or '')[:2000]}" for r in crawled]
            md_out = f"## Site Crawl: `{url}` ({len(crawled)} pages)\n\n" + "\n\n---\n\n".join(md_blocks)

        is_error = bool(data.get("error"))
        structured_crawl = _build_structured_content(
            data,
            {"base_url": url, "results": [], "response_time": 0.0},
        )
        if is_error:
            md_out = f"### Crawl Error\n\n{data.get('error')}"
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": md_out}],
                "structuredContent": structured_crawl,
                "isError": is_error,
            },
        }

    elif tool_name == "find_similar":
        url = str(arguments.get("url") or "").strip()
        if not url:
            return make_jsonrpc_error(msg_id, -32602, "Invalid params: missing required field 'url'")
        num_results = _parse_bounded_int(arguments.get("num_results", 10), default=10, minimum=1, maximum=50)
        exc_src = _parse_bool(arguments.get("exclude_source_domain"), default=True)
        include_domains = _clean_domain_list(arguments.get("include_domains"))
        exclude_domains = _clean_domain_list(arguments.get("exclude_domains"))
        category = str(arguments.get("category") or "").strip()

        data = client.find_similar_urls(
            url,
            num_results=num_results,
            exclude_source_domain=exc_src,
            include_domains=include_domains,
            exclude_domains=exclude_domains,
            category=category,
        )
        is_error = bool(data.get("error"))
        if is_error:
            md_out = f"### Similar Search Error\n\n{data.get('error')}"
        else:
            raw_rows = data.get("results")
            rows = [r for r in raw_rows if isinstance(r, dict)] if isinstance(raw_rows, list) else []
            lines = []
            for r in rows:
                st, su = searxng_client._escape_markdown_link(
                    str(r.get("title") or r.get("url") or ""), str(r.get("url") or "")
                )
                lines.append(
                    f"- [{st}]({su}) (score: {r.get('score', 0)})" if su else f"- {st} (score: {r.get('score', 0)})"
                )
            md_out = f"## Similar Pages to `{url}`\n\n" + "\n".join(lines)
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": md_out}],
                "structuredContent": _build_structured_content(data, {"results": []}),
                "isError": is_error,
            },
        }

    elif tool_name == "searxng_health":
        is_healthy, status_msg = client.check_health()
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": status_msg}],
                "isError": not is_healthy,
            },
        }

    else:
        return make_jsonrpc_error(msg_id, -32602, f"Unknown tool: '{tool_name}'")


def _reject_json_constant(const: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {const}")


def process_message(
    line: str,
    *,
    consolidated: bool | None = None,
    search_func: Callable[..., dict[str, Any]] | None = None,
    scrape_func: Callable[..., dict[str, Any]] | None = None,
    cache: Any = None,
) -> dict[str, Any] | None:
    """Process a single JSON-RPC request/notification line."""
    clean_line = line.strip()
    if not clean_line:
        return None

    try:
        req = json.loads(clean_line, parse_constant=_reject_json_constant)
    except RecursionError:
        return make_jsonrpc_error(None, -32700, "Parse error: JSON nesting too deep")
    except (json.JSONDecodeError, ValueError) as e:
        return make_jsonrpc_error(None, -32700, f"Parse error: {e}")

    if not isinstance(req, dict):
        return make_jsonrpc_error(None, -32600, "Invalid Request: root must be an object")

    has_id = "id" in req
    msg_id = req.get("id")
    if has_id and not (
        msg_id is None
        or isinstance(msg_id, str)
        or (isinstance(msg_id, int) and not isinstance(msg_id, bool))
        or (isinstance(msg_id, float) and math.isfinite(msg_id))
    ):
        return make_jsonrpc_error(None, -32600, "Invalid Request: id must be a string, number, or null")

    if req.get("jsonrpc") != "2.0":
        return make_jsonrpc_error(msg_id, -32600, "Invalid Request: jsonrpc must be '2.0'")

    method = req.get("method")
    raw_params = req.get("params")

    # Notifications (messages without id) require no response. A request with
    # an explicit JSON-RPC "id": null is still a request and MUST be answered,
    # so only a *missing* id key makes it a notification.
    if not has_id and isinstance(method, str) and method:
        if method == "notifications/initialized":
            log_debug("Notification received: initialized")
        return None

    if not isinstance(method, str) or not method:
        return make_jsonrpc_error(msg_id, -32600, "Invalid Request: missing or invalid method")

    if raw_params is not None and not isinstance(raw_params, dict):
        return make_jsonrpc_error(msg_id, -32602, "Invalid params: params must be an object")
    params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

    if method == "initialize":
        return handle_initialize(msg_id, params)
    elif method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    elif method == "tools/list":
        return handle_tools_list(msg_id, params, consolidated=consolidated)
    elif method == "tools/call":
        try:
            return handle_tools_call(
                msg_id,
                params,
                consolidated=consolidated,
                search_func=search_func,
                scrape_func=scrape_func,
                cache=cache,
            )
        except Exception as exc:  # noqa: BLE001 - keep stdio loop alive
            log_debug(f"tools/call handler failed: {searxng_client.sanitize_error_text(exc)}")
            return make_jsonrpc_error(msg_id, -32603, "Internal error")
    elif method == "resources/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}}
    elif method == "prompts/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}}
    else:
        return make_jsonrpc_error(msg_id, -32601, f"Method not found: '{method}'")


_MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
_MAX_HTTP_CONCURRENCY = 32
_MAX_CONTENT_LENGTH_DIGITS = 10


def _can_bind_http_host(host: str, *, allow_unauthenticated: bool = False) -> tuple[bool, str]:
    """Refuse non-loopback HTTP binds unless API key auth is validly configured or explicitly opted out."""
    clean_host = (host or "").strip().strip("[]")
    if searxng_client._is_loopback_host(clean_host):
        return True, ""
    if searxng_client.get_configured_api_keys():
        return True, ""
    if searxng_client.is_api_key_auth_configured():
        return False, "Refusing non-loopback HTTP bind: SEARXNG_API_KEY/SEARXNG_API_KEYS is misconfigured (empty)."
    if allow_unauthenticated:
        return True, ""
    return (
        False,
        (
            f"Refusing to bind MCP HTTP server to non-loopback host '{clean_host}' without "
            "SEARXNG_API_KEY/SEARXNG_API_KEYS configured. Set an API key or pass --allow-unauthenticated."
        ),
    )


def _validate_mcp_http_headers(
    headers: Any,
    *,
    require_json_ct: bool = False,
    bind_host: str | None = None,
    bind_port: int | None = None,
    client_ip: str | None = None,
) -> tuple[int, str] | None:
    """Validate Host, Origin, Sec-Fetch-Site, optional API key, peer loopback, and Content-Type for MCP HTTP."""
    host_err = searxng_client.validate_host_and_origin(headers, bind_host=bind_host, bind_port=bind_port)
    if host_err is not None:
        return host_err

    # When bound to a non-loopback interface, reject loopback Host headers spoofed by remote peers.
    if bind_host and not searxng_client._is_loopback_host(bind_host) and client_ip is not None:
        host_vals = searxng_client._header_get_all_ci(headers, "Host")
        if host_vals:
            host_name, _ = searxng_client.extract_host_port(host_vals[0])
            if searxng_client._is_loopback_host(host_name) and not searxng_client._is_loopback_host(client_ip):
                return 403, "Forbidden: Loopback Host header from non-loopback peer rejected"

    # Fail closed using stdlib-only auth helpers (zero risk of ImportError disabling auth).
    if searxng_client.is_api_key_auth_configured() or searxng_client.get_configured_api_keys():
        ok_auth, auth_msg = searxng_client.verify_api_key(headers)
        if not ok_auth:
            return 401, auth_msg

    if require_json_ct:
        ctype = (
            searxng_client._header_get_ci(headers, "Content-Type").split(";", 1)[0].strip().lower() if headers else ""
        )
        if ctype != "application/json":
            return 415, "Unsupported Media Type: Content-Type must be application/json"

    return None


def _create_mcp_http_handler(
    use_consolidated: bool | None,
    *,
    bind_host: str | None = None,
    bind_port: int | None = None,
) -> type[Any]:
    """Build the BaseHTTPRequestHandler subclass for ``--transport http``."""
    from http.server import BaseHTTPRequestHandler

    conn_sem = threading.BoundedSemaphore(_MAX_HTTP_CONCURRENCY)

    class _MCPHandler(BaseHTTPRequestHandler):
        timeout = 30.0

        def _safe_write(self, data: bytes) -> None:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.wfile.write(data)

        def _send_json_error(self, status_code: int, message: str, rpc_code: int = -32600) -> None:
            out_bytes = json.dumps(
                _sanitize_json_value(make_jsonrpc_error(None, rpc_code, message)),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8", errors="replace")
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(out_bytes)))
                self.end_headers()
                self.wfile.write(out_bytes)

        def do_GET(self) -> None:
            if not conn_sem.acquire(blocking=False):
                self._send_json_error(503, "Server busy: too many concurrent MCP connections")
                return
            try:
                parsed_path = urllib.parse.urlsplit(self.path)
                if parsed_path.path.rstrip("/") not in ("/mcp", ""):
                    self.send_response(404)
                    self.end_headers()
                    return
                peer_ip = self.client_address[0] if self.client_address else None
                header_err = _validate_mcp_http_headers(
                    self.headers,
                    require_json_ct=False,
                    bind_host=bind_host,
                    bind_port=bind_port,
                    client_ip=peer_ip,
                )
                if header_err is not None:
                    self._send_json_error(header_err[0], header_err[1])
                    return
                if use_consolidated is not None:
                    req_consolidated_get: bool | None = use_consolidated
                else:
                    qs = urllib.parse.parse_qs(parsed_path.query)
                    req_toolset = (qs.get("toolset") or [""])[0].strip().lower()
                    if req_toolset == "legacy":
                        req_consolidated_get = False
                    elif req_toolset == "consolidated":
                        req_consolidated_get = True
                    else:
                        req_consolidated_get = None
                effective_consolidated = _use_consolidated_toolset(req_consolidated_get)
                out_bytes = json.dumps(
                    {
                        "transport": "streamable-http",
                        "protocolVersion": PROTOCOL_VERSION,
                        "server": SERVER_NAME,
                        "toolset": "consolidated" if effective_consolidated else "full",
                    },
                    ensure_ascii=False,
                ).encode("utf-8", errors="replace")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(out_bytes)))
                self.end_headers()
                self._safe_write(out_bytes)
            finally:
                conn_sem.release()

        def do_POST(self) -> None:
            if not conn_sem.acquire(blocking=False):
                self._send_json_error(503, "Server busy: too many concurrent MCP connections")
                return
            try:
                parsed_path = urllib.parse.urlsplit(self.path)
                if parsed_path.path.rstrip("/") not in ("/mcp", ""):
                    self.send_response(404)
                    self.end_headers()
                    return

                peer_ip = self.client_address[0] if self.client_address else None
                header_err = _validate_mcp_http_headers(
                    self.headers,
                    require_json_ct=True,
                    bind_host=bind_host,
                    bind_port=bind_port,
                    client_ip=peer_ip,
                )
                if header_err is not None:
                    self._send_json_error(header_err[0], header_err[1])
                    return

                if self.headers.get("Transfer-Encoding") is not None:
                    self._send_json_error(400, "Transfer-Encoding is not supported; send Content-Length")
                    return
                cl_values = self.headers.get_all("Content-Length") if hasattr(self.headers, "get_all") else None
                if cl_values is not None and len(cl_values) > 1:
                    self._send_json_error(400, "Multiple Content-Length headers rejected")
                    return
                raw_cl = cl_values[0] if cl_values else self.headers.get("Content-Length")
                if raw_cl is None:
                    length = 0
                else:
                    cl_s = raw_cl.strip()
                    if not (cl_s.isascii() and cl_s.isdigit()):
                        self._send_json_error(400, "Invalid Content-Length header")
                        return
                    if len(cl_s) > _MAX_CONTENT_LENGTH_DIGITS:
                        self._send_json_error(413, "Request body too large")
                        return
                    length = int(cl_s)
                    if length > _MAX_HTTP_BODY_BYTES:
                        self._send_json_error(413, "Request body too large")
                        return

                raw_chunks: list[bytes] = []
                read_bytes = 0
                read_timeout = float(self.timeout) if self.timeout is not None else 30.0
                deadline = time.monotonic() + read_timeout
                while read_bytes < length:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        self._send_json_error(408, "Request body read timed out")
                        return
                    with contextlib.suppress(OSError):
                        self.connection.settimeout(max(0.05, rem))
                    try:
                        chunk = (
                            self.rfile.read1(min(65536, length - read_bytes))
                            if hasattr(self.rfile, "read1")
                            else self.rfile.read(min(65536, length - read_bytes))
                        )
                    except TimeoutError:
                        self._send_json_error(408, "Request body read timed out")
                        return
                    if not chunk:
                        self._send_json_error(400, "Incomplete request body")
                        return
                    raw_chunks.append(chunk)
                    read_bytes += len(chunk)
                with contextlib.suppress(OSError):
                    self.connection.settimeout(read_timeout)
                try:
                    raw_body = b"".join(raw_chunks).decode("utf-8", errors="strict") if length > 0 else ""
                except UnicodeDecodeError:
                    self._send_json_error(400, "Invalid UTF-8 in request body", rpc_code=-32700)
                    return

                if not raw_body.strip():
                    self._send_json_error(400, "Empty JSON-RPC body", rpc_code=-32700)
                    return

                if use_consolidated is not None:
                    req_consolidated: bool | None = use_consolidated
                else:
                    qs = urllib.parse.parse_qs(parsed_path.query)
                    req_toolset = (qs.get("toolset") or [""])[0].strip().lower()
                    if req_toolset == "legacy":
                        req_consolidated = False
                    elif req_toolset == "consolidated":
                        req_consolidated = True
                    else:
                        req_consolidated = None

                resp = process_message(raw_body, consolidated=req_consolidated)
                if resp is None:
                    self.send_response(202)
                    self.end_headers()
                    return
                out_bytes = json.dumps(_sanitize_json_value(resp), ensure_ascii=False, allow_nan=False).encode(
                    "utf-8", errors="replace"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(out_bytes)))
                self.end_headers()
                self._safe_write(out_bytes)
            finally:
                conn_sem.release()

        def log_message(self, format: str, *log_args: Any) -> None:
            rendered = format % log_args
            rendered = re.sub(r"(\s(?:/[^\s?]*))\?[^\s]*", r"\1", rendered)
            log_debug(searxng_client.sanitize_error_text(rendered))

    return _MCPHandler


def main(argv: list[str] | None = None) -> None:
    """Main entrypoint for the MCP server (stdio default, or standalone Streamable HTTP)."""
    import argparse

    parser = argparse.ArgumentParser(description="SearXNG GenAI MCP Server")
    parser.add_argument(
        "--consolidated",
        action="store_true",
        help="Expose only the 4 consolidated tools (web_search, web_extract, web_crawl, find_similar)",
    )
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio", help="MCP transport mode")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8899, help="HTTP port when --transport http")
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Explicitly allow binding --transport http to a non-loopback host without API key auth",
    )
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535):
        parser.error("--port must be between 1 and 65535")

    use_consolidated = True if args.consolidated else None

    if args.transport == "http":
        from http.server import ThreadingHTTPServer

        ok_bind, bind_err = _can_bind_http_host(args.host, allow_unauthenticated=args.allow_unauthenticated)
        if not ok_bind:
            log_debug(bind_err)
            sys.exit(2)

        handler_cls = _create_mcp_http_handler(use_consolidated, bind_host=args.host, bind_port=args.port)
        log_debug(
            f"Starting {SERVER_NAME} v{SERVER_VERSION} (Streamable HTTP on http://{args.host}:{args.port}/mcp)..."
        )
        import socket as _socket

        bind_host = args.host.strip("[]")
        if ":" in bind_host:

            class _ThreadingHTTPServerV6(ThreadingHTTPServer):
                address_family = _socket.AF_INET6
                daemon_threads = True

            srv = _ThreadingHTTPServerV6((bind_host, args.port), handler_cls)
        else:
            srv = ThreadingHTTPServer((bind_host, args.port), handler_cls)
            srv.daemon_threads = True
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return

    # Ensure Windows stdio uses UTF-8 with LF newlines (no CRLF translation)
    with contextlib.suppress(Exception):
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    with contextlib.suppress(Exception):
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")
    with contextlib.suppress(Exception):
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    log_debug(f"Starting {SERVER_NAME} v{SERVER_VERSION} (stdio mode)...")

    stdin_buf = getattr(sys.stdin, "buffer", None)
    try:
        while True:
            if stdin_buf is not None:
                raw_line = stdin_buf.readline(_MAX_HTTP_BODY_BYTES + 1)
                if not raw_line:
                    break
                if len(raw_line) > _MAX_HTTP_BODY_BYTES:
                    if not send_response(
                        make_jsonrpc_error(None, -32600, "Invalid Request: line exceeds maximum size")
                    ):
                        break
                    while raw_line and not raw_line.endswith(b"\n"):
                        raw_line = stdin_buf.readline(_MAX_HTTP_BODY_BYTES)
                    continue
                try:
                    line = raw_line.decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    if not send_response(make_jsonrpc_error(None, -32700, "Parse error: invalid UTF-8 sequence")):
                        break
                    continue
            else:
                line = sys.stdin.readline(_MAX_HTTP_BODY_BYTES + 1)
                if not line:
                    break
                if len(line.encode("utf-8", errors="replace")) > _MAX_HTTP_BODY_BYTES:
                    if not send_response(
                        make_jsonrpc_error(None, -32600, "Invalid Request: line exceeds maximum size")
                    ):
                        break
                    while line and not line.endswith("\n"):
                        line = sys.stdin.readline(_MAX_HTTP_BODY_BYTES)
                    continue
            resp = process_message(line, consolidated=use_consolidated)
            if resp is not None and not send_response(resp):
                break
    except KeyboardInterrupt:
        log_debug("Server stopped by user interrupt.")
    except (OSError, UnicodeDecodeError, ValueError) as e:
        log_debug(f"Fatal error in stdio loop: {searxng_client.sanitize_error_text(e)}")
        sys.exit(1)


if __name__ == "__main__":
    main()
