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
import json
import math
import os
import sys
import urllib.parse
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
            "WHEN TO USE: Open-ended keyword/question search, code/docs lookup, news, papers, or multi-round research (mode='research'). "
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
            },
            "required": ["query"],
        },
        "outputSchema": _SEARCH_OUTPUT_SCHEMA,
    },
    {
        "name": "web_extract",
        "description": (
            "Extract clean Markdown/text and focused passages from one or more known URLs (HTML and PDF supported). "
            "WHEN TO USE: You already know the target URL(s) and want their body or query-relevant highlights. "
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
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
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


def send_response(response: dict[str, Any]) -> None:
    """Serialize and write a JSON-RPC response to stdout followed by a newline."""
    body = json.dumps(_sanitize_json_value(response), ensure_ascii=False, allow_nan=False)
    sys.stdout.write(body + "\n")
    sys.stdout.flush()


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
    """Parse a boolean value supporting booleans, integers, and common string values."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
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
    except (ValueError, TypeError, OverflowError):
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
    (``"fast"`` depth implies fast, otherwise deep).
    """
    norm = (mode or "auto").strip().lower()
    if norm == "scrape" or _is_url_query(query):
        return "scrape"
    if norm in ("fast", "deep"):
        return norm
    return "fast" if search_depth == "fast" else "deep"


def _clean_domain_list(raw: Any) -> list[str] | None:
    """Normalize and clean domain filters, discarding empty or whitespace entries."""
    if not isinstance(raw, list):
        return None
    cleaned = [str(d).strip() for d in raw if d and str(d).strip()]
    return cleaned if cleaned else None


def _build_structured_content(data: Any, defaults: dict[str, Any]) -> dict[str, Any]:
    """Sanitize a dict payload for MCP ``structuredContent`` and ensure schema-expected keys exist."""
    raw = _sanitize_json_value(dict(data)) if isinstance(data, dict) else {}
    out: dict[str, Any] = raw if isinstance(raw, dict) else {}
    for key, val in defaults.items():
        out.setdefault(key, val)
    return out


def handle_tools_call(msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    """Handle tools/call request by executing the specified SearXNG tool."""
    tool_name = params.get("name")
    raw_args = params.get("arguments")
    if "arguments" in params and raw_args is not None and not isinstance(raw_args, dict):
        return make_jsonrpc_error(msg_id, -32602, "Invalid params: arguments must be an object")
    arguments: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}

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
            _first_present(arguments.get("page"), arguments.get("pageno"), 1), default=1, minimum=1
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
            ret_kwargs: dict[str, Any] = {
                "query": query,
                "mode": "balanced",
                "count": count,
                "categories": categories,
                "engines": engines,
                "time_range": time_range,
                "include_domains": include_domains,
                "exclude_domains": exclude_domains,
            }
            if page > 1:
                ret_kwargs["pageno"] = page
            data = searxng_client.retrieval_search(**ret_kwargs)
            is_error = bool(data.get("error"))
            formatted_text = searxng_client.format_markdown(data)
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
            data = searxng_client.unified_search(**uni_kwargs)
            is_error = bool(data.get("error"))
            formatted_text = searxng_client.format_markdown(data)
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
            data = searxng_client.search(**search_kwargs)
            is_error = bool(data.get("error"))
            formatted_text = searxng_client.format_search_markdown(data)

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
            _first_present(arguments.get("page"), arguments.get("pageno"), 1), default=1, minimum=1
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
        data = searxng_client.retrieval_search(**ret_kwargs)
        is_error = bool(data.get("error"))
        if out_format == "json_ai":
            formatted_text = json.dumps(_sanitize_json_value(data), ensure_ascii=False, indent=2, allow_nan=False)
        else:
            formatted_text = searxng_client.format_markdown(data)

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
            data = searxng_client.unified_search(
                query=url,
                mode="scrape",
                focus_query=focus_query,
                max_scrape_length=max_length,
            )
            is_error = bool(data.get("error"))
            formatted_text = searxng_client.format_markdown(data)
        else:
            data = searxng_client.scrape(url=url, max_length=max_length)
            is_error = bool(data.get("error"))
            formatted_text = searxng_client.format_scrape_markdown(data)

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
            _first_present(arguments.get("page"), arguments.get("pageno"), 1), default=1, minimum=1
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
        data = searxng_client.search_deep(**deep_kwargs)
        is_error = bool(data.get("error"))
        formatted_text = searxng_client.format_deep_search_markdown(data)

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": formatted_text}],
                "isError": is_error,
            },
        }

    elif tool_name == "web_search":
        query = str(arguments.get("query") or "")
        w_mode = str(arguments.get("mode") or "balanced").strip().lower()
        count = _parse_bounded_int(_first_present(arguments.get("count"), 5), default=5, minimum=1, maximum=50)
        topic = str(arguments.get("topic") or "").strip()
        category = str(arguments.get("category") or "").strip()
        engines = str(arguments.get("engines") or "").strip()
        time_range = str(arguments.get("time_range") or "").strip()
        start_date = arguments.get("start_date")
        end_date = arguments.get("end_date")
        include_domains = _clean_domain_list(arguments.get("include_domains"))
        exclude_domains = _clean_domain_list(arguments.get("exclude_domains"))
        include_answer = _parse_bool(arguments.get("include_answer"), default=False)
        max_tokens = _parse_bounded_int(arguments.get("max_tokens", 3000), default=3000, minimum=500, maximum=16000)
        page = _parse_bounded_int(
            _first_present(arguments.get("page"), arguments.get("pageno"), 1), default=1, minimum=1
        )
        out_format = str(arguments.get("format") or "markdown").strip().lower()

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
            data = searxng_client.research_query(**res_kwargs)
            is_error = bool(data.get("error"))
            structured_research = _build_structured_content(
                data,
                {
                    "query": query,
                    "mode": "research",
                    "results": (data.get("sources") or []) if isinstance(data, dict) else [],
                },
            )
            if out_format == "json_ai":
                formatted_text = json.dumps(_sanitize_json_value(data), ensure_ascii=False, indent=2, allow_nan=False)
            elif is_error:
                formatted_text = f"Error: {data.get('error') or 'Research request failed'}"
            else:
                formatted_text = f"## Research Report: `{query}`\n\n{data.get('report') or data.get('answer') or ''}"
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
        data = searxng_client.retrieval_search(**ret_kwargs)
        if include_answer and not data.get("error") and not data.get("answer") and data.get("results"):
            import llm_layer
            import retrieval_models

            def _safe_score(raw_sc: Any) -> float:
                if isinstance(raw_sc, bool) or raw_sc is None:
                    return 0.0
                try:
                    val = float(raw_sc)
                    return val if math.isfinite(val) else 0.0
                except (TypeError, ValueError, OverflowError):
                    return 0.0

            r_items = [
                retrieval_models.RetrievalResultItem(
                    id=str(r.get("id") or f"src_{idx:02d}"),
                    url=str(r.get("url") or ""),
                    title=str(r.get("title") or ""),
                    snippet=str(r.get("snippet") or r.get("content") or ""),
                    score=_safe_score(r.get("score")),
                )
                for idx, r in enumerate(data.get("results") or [], start=1)
                if isinstance(r, dict)
            ]
            if r_items:
                synth = llm_layer.OptionalLLMLayer().synthesize_answer(query, r_items, depth="basic")
                if synth.get("answer"):
                    data["answer"] = synth["answer"]
                    data["citations"] = synth.get("citations", [])

        is_error = bool(data.get("error"))
        if out_format == "json_ai":
            formatted_text = json.dumps(_sanitize_json_value(data), ensure_ascii=False, indent=2, allow_nan=False)
        else:
            ans_prefix = f"**Answer:** {data['answer']}\n\n" if data.get("answer") else ""
            formatted_text = ans_prefix + searxng_client.format_markdown(data)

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
        single_u = str(arguments.get("url") or "").strip()
        if isinstance(raw_urls, list):
            url_list = [str(u).strip() for u in raw_urls if u and str(u).strip()]
        elif isinstance(raw_urls, str) and raw_urls.strip():
            url_list = split_url_argument(raw_urls)
        elif single_u:
            url_list = [single_u]
        else:
            url_list = []

        focus_q = str(arguments.get("query") or "").strip()
        fmt = "text" if str(arguments.get("format") or "markdown").strip().lower() == "text" else "markdown"
        max_length = _parse_bounded_int(arguments.get("max_length", 6000), default=6000, minimum=500, maximum=50000)
        chunks_per_source = _parse_bounded_int(arguments.get("chunks_per_source", 3), default=3, minimum=1, maximum=8)

        if len(url_list) == 1 and not focus_q and fmt == "markdown":
            single_res = searxng_client.scrape(url=url_list[0], max_length=max_length)
            if single_res.get("error"):
                err_msg = str(single_res.get("error") or "Scrape failed")
                err_data: dict[str, Any] = {
                    "results": [],
                    "failed_results": [{"url": url_list[0], "error": err_msg}],
                    "error": err_msg,
                }
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": f"### Extract Error\n\n- {url_list[0]}: {err_msg}"}],
                        "structuredContent": _build_structured_content(err_data, {"results": [], "failed_results": []}),
                        "isError": True,
                    },
                }
            data = {
                "results": [{"url": url_list[0], "raw_content": single_res.get("content", "")}],
                "failed_results": [],
            }
            text_out = searxng_client.format_scrape_markdown(single_res)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": text_out}],
                    "structuredContent": _sanitize_json_value(data),
                    "isError": False,
                },
            }

        data = searxng_client.extract_urls(
            url_list,
            output_format=fmt,
            query=focus_q,
            chunks_per_source=chunks_per_source,
            max_length=max_length,
        )
        is_error = bool(data.get("error") or (not data.get("results") and data.get("failed_results")))
        structured_extract = _build_structured_content(
            data,
            {"results": [], "failed_results": []},
        )
        parts = [
            f"## {r.get('url')}\n\n{str(r.get('raw_content') or '')[:max_length]}" for r in data.get("results") or []
        ]
        if data.get("failed_results"):
            parts.append(
                "### Failed\n" + "\n".join(f"- {f.get('url')}: {f.get('error')}" for f in data["failed_results"])
            )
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
        c_mode = str(arguments.get("mode") or "crawl").strip().lower()
        instructions = str(arguments.get("instructions") or "").strip()
        max_depth = _parse_bounded_int(arguments.get("max_depth", 1), default=1, minimum=1, maximum=3)
        limit = _parse_bounded_int(arguments.get("limit", 10), default=10, minimum=1, maximum=50)
        select_paths = _clean_domain_list(arguments.get("select_paths"))
        exclude_paths = _clean_domain_list(arguments.get("exclude_paths"))
        allow_external = _parse_bool(arguments.get("allow_external"), default=False)
        fmt = "text" if str(arguments.get("format") or "markdown").strip().lower() == "text" else "markdown"

        if c_mode == "map":
            data = searxng_client.map_url(
                url,
                instructions=instructions,
                max_depth=max_depth,
                limit=limit,
                select_paths=select_paths,
                exclude_paths=exclude_paths,
                allow_external=allow_external,
            )
            urls_found = data.get("results") or []
            md_out = f"## Site Map: `{url}` ({len(urls_found)} URLs)\n\n" + "\n".join(f"- {u}" for u in urls_found)
        else:
            data = searxng_client.crawl_url(
                url,
                instructions=instructions,
                max_depth=max_depth,
                limit=limit,
                select_paths=select_paths,
                exclude_paths=exclude_paths,
                allow_external=allow_external,
                output_format=fmt,
            )
            crawled = data.get("results") or []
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
        num_results = _parse_bounded_int(arguments.get("num_results", 10), default=10, minimum=1, maximum=50)
        exc_src = _parse_bool(arguments.get("exclude_source_domain"), default=True)
        include_domains = _clean_domain_list(arguments.get("include_domains"))
        exclude_domains = _clean_domain_list(arguments.get("exclude_domains"))
        category = str(arguments.get("category") or "").strip()

        data = searxng_client.find_similar_urls(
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
            rows = data.get("results") or []
            md_out = f"## Similar Pages to `{url}`\n\n" + "\n".join(
                f"- [{r.get('title') or r.get('url')}]({r.get('url')}) (score: {r.get('score', 0)})" for r in rows
            )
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
        is_healthy, status_msg = searxng_client.check_health()
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": status_msg}],
                "isError": not is_healthy,
            },
        }

    else:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "content": [{"type": "text", "text": f"不明なツール名です: '{tool_name}'"}],
                "isError": True,
            },
        }


def _reject_json_constant(const: str) -> Any:
    raise ValueError(f"Non-standard JSON constant not allowed: {const}")


def process_message(line: str, *, consolidated: bool | None = None) -> dict[str, Any] | None:
    """Process a single JSON-RPC request/notification line."""
    clean_line = line.strip()
    if not clean_line:
        return None

    try:
        req = json.loads(clean_line, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as e:
        return make_jsonrpc_error(None, -32700, f"Parse error: {e}")

    if not isinstance(req, dict):
        return make_jsonrpc_error(None, -32600, "Invalid Request: root must be an object")

    has_id = "id" in req
    msg_id = req.get("id")
    if has_id and not (
        msg_id is None
        or (isinstance(msg_id, str))
        or (isinstance(msg_id, (int, float)) and not isinstance(msg_id, bool) and math.isfinite(float(msg_id)))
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
            return handle_tools_call(msg_id, params)
        except Exception as exc:  # noqa: BLE001 - keep stdio loop alive
            log_debug(f"tools/call handler failed: {exc}")
            return make_jsonrpc_error(msg_id, -32603, "Internal error")
    elif method == "resources/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"resources": []}}
    elif method == "prompts/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"prompts": []}}
    else:
        return make_jsonrpc_error(msg_id, -32601, f"Method not found: '{method}'")


_MAX_HTTP_BODY_BYTES = 2 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _extract_host_port(raw_host: str) -> tuple[str, int | None]:
    h = (raw_host or "").strip().lower()
    if not h:
        return "", None
    if h.startswith("[") and "]" in h:
        end = h.index("]")
        name = h[1:end]
        rest = h[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            p = int(rest[1:])
            return (name, p) if 1 <= p <= 65535 else ("", None)
        return (name, None) if not rest else ("", None)
    if h.count(":") == 1:
        name, port_s = h.rsplit(":", 1)
        if port_s.isdigit():
            p = int(port_s)
            return (name, p) if 1 <= p <= 65535 else ("", None)
        return "", None
    return h, None


def _validate_mcp_http_headers(headers: Any, *, require_json_ct: bool = False) -> tuple[int, str] | None:
    """Validate Host, Origin, Sec-Fetch-Site, optional API key, and Content-Type for MCP HTTP."""
    configured_base = (os.environ.get("SEARXNG_BASE_URL") or "").strip()
    base_host = ""
    base_port: int | None = None
    if configured_base:
        with contextlib.suppress(ValueError):
            bp = urllib.parse.urlsplit(configured_base)
            base_host = (bp.hostname or "").lower()
            base_scheme = (bp.scheme or "").lower()
            base_port = bp.port or (443 if base_scheme == "https" else (80 if base_scheme == "http" else None))
    bind_addr = (os.environ.get("SEARXNG_BIND_ADDRESS") or "").strip().lower().strip("[]")

    host_hdr = str(headers.get("Host") or "").strip() if headers else ""
    if not host_hdr:
        return 403, "Forbidden: Missing Host header"
    host_name, host_port = _extract_host_port(host_hdr)
    trusted_hosts = set(_LOOPBACK_HOSTS)
    if base_host:
        trusted_hosts.add(base_host)
    if bind_addr and bind_addr not in ("0.0.0.0", "::"):
        trusted_hosts.add(bind_addr)
    if not host_name or host_name not in trusted_hosts:
        return 403, "Forbidden: Untrusted Host header"

    sec_fetch_site = str(headers.get("Sec-Fetch-Site") or "").strip().lower() if headers else ""
    if sec_fetch_site == "cross-site":
        return 403, "Forbidden: Cross-site request rejected"

    origin_hdr = str(headers.get("Origin") or "").strip() if headers else ""
    if origin_hdr:
        if origin_hdr.lower() == "null":
            return 403, "Forbidden: Null Origin rejected"
        try:
            o_parsed = urllib.parse.urlsplit(origin_hdr)
            o_scheme = (o_parsed.scheme or "").lower()
            o_host = (o_parsed.hostname or "").lower()
            o_port = o_parsed.port or (443 if o_scheme == "https" else (80 if o_scheme == "http" else None))
        except ValueError:
            return 403, "Forbidden: Malformed Origin header"
        allowed_origin_hosts = set(_LOOPBACK_HOSTS) if (not host_name or host_name in _LOOPBACK_HOSTS) else {host_name}
        if base_host:
            allowed_origin_hosts.add(base_host)
        if o_scheme not in ("http", "https") or o_host not in allowed_origin_hosts:
            return 403, "Forbidden: Cross-origin request rejected"
        target_port = host_port if host_port is not None else base_port
        if target_port is not None and o_port != target_port:
            return 403, "Forbidden: Cross-origin port rejected"

    try:
        import compat_api

        if compat_api.get_configured_api_keys():
            ok_auth, auth_msg = compat_api.verify_api_key(headers)
            if not ok_auth:
                return 401, auth_msg
    except ImportError:
        pass

    if require_json_ct:
        ctype = str(headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() if headers else ""
        if ctype != "application/json":
            return 415, "Unsupported Media Type: Content-Type must be application/json"

    return None


def _create_mcp_http_handler(use_consolidated: bool | None) -> type[Any]:
    """Build the BaseHTTPRequestHandler subclass for ``--transport http``."""
    from http.server import BaseHTTPRequestHandler

    class _MCPHandler(BaseHTTPRequestHandler):
        timeout = 30.0

        def _send_json_error(self, status_code: int, message: str, rpc_code: int = -32600) -> None:
            out_bytes = json.dumps(
                make_jsonrpc_error(None, rpc_code, message),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(out_bytes)))
            self.end_headers()
            self.wfile.write(out_bytes)

        def do_GET(self) -> None:
            parsed_path = urllib.parse.urlsplit(self.path)
            if parsed_path.path.rstrip("/") not in ("/mcp", ""):
                self.send_response(404)
                self.end_headers()
                return
            header_err = _validate_mcp_http_headers(self.headers, require_json_ct=False)
            if header_err is not None:
                self._send_json_error(header_err[0], header_err[1])
                return
            qs = urllib.parse.parse_qs(parsed_path.query)
            req_toolset = (qs.get("toolset") or [""])[0].strip().lower()
            if req_toolset == "legacy":
                req_consolidated_get: bool | None = False
            elif req_toolset == "consolidated":
                req_consolidated_get = True
            else:
                req_consolidated_get = use_consolidated
            effective_consolidated = _use_consolidated_toolset(req_consolidated_get)
            out_bytes = json.dumps(
                {
                    "transport": "streamable-http",
                    "protocolVersion": PROTOCOL_VERSION,
                    "server": SERVER_NAME,
                    "toolset": "consolidated" if effective_consolidated else "full",
                },
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(out_bytes)))
            self.end_headers()
            self.wfile.write(out_bytes)

        def do_POST(self) -> None:
            parsed_path = urllib.parse.urlsplit(self.path)
            if parsed_path.path.rstrip("/") not in ("/mcp", ""):
                self.send_response(404)
                self.end_headers()
                return

            header_err = _validate_mcp_http_headers(self.headers, require_json_ct=True)
            if header_err is not None:
                self._send_json_error(header_err[0], header_err[1])
                return

            raw_cl = self.headers.get("Content-Length")
            if raw_cl is None:
                length = 0
            else:
                try:
                    length = int(raw_cl.strip())
                except ValueError:
                    self._send_json_error(400, "Invalid Content-Length header")
                    return
                if length < 0:
                    self._send_json_error(400, "Negative Content-Length header")
                    return
                if length > _MAX_HTTP_BODY_BYTES:
                    self._send_json_error(413, "Request body too large")
                    return

            raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else ""
            if not raw_body.strip():
                self._send_json_error(400, "Empty JSON-RPC body", rpc_code=-32700)
                return

            qs = urllib.parse.parse_qs(parsed_path.query)
            req_toolset = (qs.get("toolset") or [""])[0].strip().lower()
            if req_toolset == "legacy":
                req_consolidated: bool | None = False
            elif req_toolset == "consolidated":
                req_consolidated = True
            else:
                req_consolidated = use_consolidated

            resp = process_message(raw_body, consolidated=req_consolidated)
            if resp is None:
                self.send_response(202)
                self.end_headers()
                return
            out_bytes = json.dumps(_sanitize_json_value(resp), ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(out_bytes)))
            self.end_headers()
            self.wfile.write(out_bytes)

        def log_message(self, format: str, *log_args: Any) -> None:
            log_debug(format % log_args)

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
    args, _ = parser.parse_known_args(argv)

    use_consolidated = True if args.consolidated else None

    if args.transport == "http":
        from http.server import ThreadingHTTPServer

        handler_cls = _create_mcp_http_handler(use_consolidated)
        log_debug(
            f"Starting {SERVER_NAME} v{SERVER_VERSION} (Streamable HTTP on http://{args.host}:{args.port}/mcp)..."
        )
        srv = ThreadingHTTPServer((args.host, args.port), handler_cls)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            srv.shutdown()
        return

    # Ensure Windows stdio uses UTF-8
    with contextlib.suppress(Exception):
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    with contextlib.suppress(Exception):
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    with contextlib.suppress(Exception):
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    log_debug(f"Starting {SERVER_NAME} v{SERVER_VERSION} (stdio mode)...")

    try:
        for line in sys.stdin:
            resp = process_message(line, consolidated=use_consolidated)
            if resp is not None:
                send_response(resp)
    except KeyboardInterrupt:
        log_debug("Server stopped by user interrupt.")
    except (OSError, UnicodeDecodeError, ValueError) as e:
        log_debug(f"Fatal error in stdio loop: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
