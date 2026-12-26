#!/usr/bin/env python3
"""SearXNG CLI Tool for Terminal Users and Coding Agents.

Allows command-line searching, web scraping, and health checks against
SearXNG for Windows without needing an MCP host.
Useful for Codex CLI, Aider, terminal subagents, and automated scripts.

Usage:
    python tools/searxng_cli.py search "FastAPI tutorial" -n 5
    python tools/searxng_cli.py search "SearXNG" --json
    python tools/searxng_cli.py scrape "https://docs.searxng.org" --max-chars 3000
    python tools/searxng_cli.py health
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import searxng_client


def _positive_int(raw: str) -> int:
    val = int(raw)
    if val < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return val


def _page_int(raw: str) -> int:
    val = int(raw)
    if not (1 <= val <= 100):
        raise argparse.ArgumentTypeError("page must be between 1 and 100")
    return val


def _positive_timeout(raw: str) -> float:
    import math

    val = float(raw)
    if not math.isfinite(val) or val <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite positive number")
    return val


def build_parser() -> argparse.ArgumentParser:
    """Build command line argument parser."""
    parser = argparse.ArgumentParser(
        prog="searxng",
        description="SearXNG for Windows - CLI Search & Scraping Tool for Agents and Humans",
    )
    parser.add_argument(
        "--base-url",
        dest="base_url",
        default=None,
        help="SearXNG base URL (default: http://127.0.0.1:8888 or SEARXNG_BASE_URL env var)",
    )
    parser.add_argument(
        "--timeout",
        dest="timeout",
        type=_positive_timeout,
        default=None,
        help="Request timeout in seconds (default: 15.0 or SEARXNG_TIMEOUT env var)",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    # Subcommand: search (Unified Search & Scrape entrypoint)
    search_parser = subparsers.add_parser(
        "search",
        help="Unified Web Search & URL Scrape (supports json_lite fast mode, deep BM25 mode, and URL auto-detection)",
    )
    search_parser.add_argument("query", help="Search keyword(s) or target URL (https://...)")
    search_parser.add_argument(
        "-n",
        "--count",
        type=_positive_int,
        default=5,
        help="Number of results to return (default: 5)",
    )
    search_parser.add_argument(
        "--mode",
        dest="mode",
        choices=["auto", "fast", "balanced", "deep", "scrape"],
        default="auto",
        help="Execution mode: 'auto' (URL->scrape, keyword->fast/deep), 'fast' (json_lite), 'balanced' (top passages), 'deep' (BM25+scrape), 'scrape'",
    )
    search_parser.add_argument(
        "-d",
        "--depth",
        dest="depth",
        choices=["basic", "advanced", "code", "fast"],
        default=None,
        help="Search depth when running unified/deep search ('advanced', 'code', 'basic', 'fast')",
    )
    search_parser.add_argument(
        "-c",
        "--category",
        dest="category",
        default="",
        help="Category filter (e.g. 'it', 'general', 'science')",
    )
    search_parser.add_argument(
        "-e",
        "--engines",
        dest="engines",
        default="",
        help="Comma-separated engine list (e.g. 'duckduckgo,bing')",
    )
    search_parser.add_argument(
        "-t",
        "--time-range",
        dest="time_range",
        choices=["day", "week", "month", "year"],
        default="",
        help="Time range filter",
    )
    search_parser.add_argument(
        "-p",
        "--page",
        "--pageno",
        dest="page",
        type=_page_int,
        default=1,
        help="Search results page number (1-100, default: 1)",
    )
    search_parser.add_argument(
        "--site",
        dest="include_domains",
        action="append",
        default=[],
        help="Restrict search to specific domain(s) (activates unified deep pipeline)",
    )
    search_parser.add_argument(
        "--exclude-site",
        dest="exclude_domains",
        action="append",
        default=[],
        help="Exclude specific domain(s) (activates unified deep pipeline)",
    )
    search_parser.add_argument(
        "--no-highlights",
        dest="include_highlights",
        action="store_false",
        default=True,
        help="Disable passage highlight extraction (activates unified deep pipeline if applicable)",
    )
    search_parser.add_argument(
        "--max-tokens",
        dest="max_tokens",
        type=_positive_int,
        default=3000,
        help="Maximum token budget for Markdown context (default: 3000)",
    )
    search_parser.add_argument(
        "--max-chars",
        dest="max_chars",
        type=_positive_int,
        default=8000,
        help="Maximum characters when scraping a URL (default: 8000)",
    )
    search_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output raw JSON instead of Markdown",
    )
    search_parser.add_argument(
        "--ai",
        dest="as_ai",
        action="store_true",
        help="Output structured GenAI Retrieval API JSON",
    )

    # Subcommand: retrieval (GenAI Retrieval API)
    retrieval_parser = subparsers.add_parser(
        "retrieval",
        help="Execute high-quality AI retrieval returning cited evidence passages & GenAI schema",
    )
    retrieval_parser.add_argument("query", help="Search keyword(s) or question")
    retrieval_parser.add_argument(
        "-n",
        "--count",
        type=_positive_int,
        default=5,
        help="Number of results to return (default: 5)",
    )
    retrieval_parser.add_argument(
        "--mode",
        dest="mode",
        choices=["fast", "balanced", "deep"],
        default="balanced",
        help="Retrieval mode: 'fast' (no scrape), 'balanced' (top passages), 'deep' (full multi-query passages)",
    )
    retrieval_parser.add_argument("-c", "--category", dest="category", default="", help="Category filter")
    retrieval_parser.add_argument("-e", "--engines", dest="engines", default="", help="Comma-separated engine list")
    retrieval_parser.add_argument(
        "-t",
        "--time-range",
        dest="time_range",
        choices=["day", "week", "month", "year"],
        default="",
        help="Time range filter",
    )
    retrieval_parser.add_argument(
        "--site",
        dest="include_domains",
        action="append",
        default=[],
        help="Restrict search to specific domain(s)",
    )
    retrieval_parser.add_argument(
        "--exclude-site",
        dest="exclude_domains",
        action="append",
        default=[],
        help="Exclude specific domain(s)",
    )
    retrieval_parser.add_argument(
        "-p",
        "--page",
        "--pageno",
        dest="page",
        type=_page_int,
        default=1,
        help="Search results page number (1-100, default: 1)",
    )
    retrieval_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output GenAI schema JSON (schema_version 1.0)",
    )

    # Subcommand: scrape
    scrape_parser = subparsers.add_parser(
        "scrape",
        help="Extract readable main text (and optional BM25 highlights) from a target web page URL",
    )
    scrape_parser.add_argument("url", help="Target URL to extract content from")
    scrape_parser.add_argument(
        "-m",
        "--max-chars",
        dest="max_chars",
        type=_positive_int,
        default=4000,
        help="Maximum characters of extracted text to display (default: 4000)",
    )
    scrape_parser.add_argument(
        "-q",
        "--query",
        dest="focus_query",
        default="",
        help="Optional focus keywords for BM25 passage highlight extraction",
    )
    scrape_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output raw JSON instead of Markdown",
    )

    # Subcommand: deep (Exa/Tavily-like one-pass deep search)
    deep_parser = subparsers.add_parser(
        "deep",
        help="Exa/Tavily-like deep search with parallel scraping and BM25 highlights",
    )
    deep_parser.add_argument("query", help="Search query or research topic")
    deep_parser.add_argument(
        "-n",
        "--max-results",
        type=_positive_int,
        default=5,
        help="Number of results to return (default: 5)",
    )
    deep_parser.add_argument(
        "-d",
        "--depth",
        choices=["basic", "advanced", "code", "fast"],
        default="advanced",
        help="Search depth: 'basic' (snippets), 'advanced' (highlights), 'code' (tech/code priority), or 'fast' (json_lite)",
    )
    deep_parser.add_argument("-c", "--category", dest="category", default="", help="Category filter")
    deep_parser.add_argument("-e", "--engines", dest="engines", default="", help="Comma-separated engine list")
    deep_parser.add_argument(
        "-t",
        "--time-range",
        dest="time_range",
        choices=["day", "week", "month", "year"],
        default="",
        help="Time range filter",
    )
    deep_parser.add_argument(
        "-p",
        "--page",
        "--pageno",
        dest="page",
        type=_page_int,
        default=1,
        help="Search results page number (1-100, default: 1)",
    )
    deep_parser.add_argument(
        "--no-highlights",
        dest="include_highlights",
        action="store_false",
        default=True,
        help="Disable passage highlight extraction",
    )
    deep_parser.add_argument(
        "--site",
        dest="include_domains",
        action="append",
        default=[],
        help="Restrict search to specific domain(s) (can be specified multiple times)",
    )
    deep_parser.add_argument(
        "--exclude-site",
        dest="exclude_domains",
        action="append",
        default=[],
        help="Exclude specific domain(s) (can be specified multiple times)",
    )
    deep_parser.add_argument(
        "--max-tokens",
        dest="max_tokens",
        type=_positive_int,
        default=3000,
        help="Maximum token budget for Markdown context (default: 3000)",
    )
    deep_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output raw JSON instead of Markdown",
    )

    # Subcommand: health
    health_parser = subparsers.add_parser(
        "health",
        help="Check health and connectivity of the SearXNG server",
    )
    health_parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Output JSON status",
    )

    # Subcommand: extract (multi-URL Markdown/text extractor)
    extract_parser = subparsers.add_parser("extract", help="Extract Markdown/text from one or more URLs")
    extract_parser.add_argument("urls", nargs="+", help="One or more URLs to extract")
    extract_parser.add_argument("-q", "--query", dest="query", default="", help="Optional focus query")
    extract_parser.add_argument("--format", choices=["markdown", "text"], default="markdown", help="Output format")
    extract_parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    # Subcommand: crawl / map
    crawl_parser = subparsers.add_parser("crawl", help="Crawl pages under a seed URL")
    crawl_parser.add_argument("url", help="Seed URL to crawl")
    crawl_parser.add_argument("--instructions", default="", help="Focus instructions")
    crawl_parser.add_argument("--max-depth", type=_positive_int, default=1, help="Max crawl depth (1..3)")
    crawl_parser.add_argument("--limit", type=_positive_int, default=10, help="Max pages to crawl")
    crawl_parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    map_parser = subparsers.add_parser("map", help="Discover and rank URLs under a site")
    map_parser.add_argument("url", help="Seed URL to map")
    map_parser.add_argument("--instructions", default="", help="Focus instructions")
    map_parser.add_argument("--max-depth", type=_positive_int, default=1, help="Max map depth (1..3)")
    map_parser.add_argument("--limit", type=_positive_int, default=50, help="Max URLs to discover")
    map_parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    # Subcommand: similar
    similar_parser = subparsers.add_parser("similar", help="Find web pages similar to a reference URL")
    similar_parser.add_argument("url", help="Reference URL")
    similar_parser.add_argument("-n", "--count", type=_positive_int, default=10, help="Number of similar results")
    similar_parser.add_argument("--category", default="", help="Optional category filter")
    similar_parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    # Subcommand: answer
    answer_parser = subparsers.add_parser("answer", help="Get a citation-grounded answer for a question")
    answer_parser.add_argument("query", help="Question to answer")
    answer_parser.add_argument("--mode", choices=["fast", "balanced", "deep"], default="balanced")
    answer_parser.add_argument("-n", "--count", type=_positive_int, default=6)
    answer_parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    # Subcommand: research
    research_parser = subparsers.add_parser("research", help="Run multi-round iterative research with citations")
    research_parser.add_argument("query", help="Research topic or instructions")
    research_parser.add_argument("--rounds", type=_positive_int, default=2, help="Max search rounds (1..3)")
    research_parser.add_argument("-n", "--count", type=_positive_int, default=8)
    research_parser.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    return parser


def _is_url_arg(text: str) -> bool:
    try:
        from agentic_search import is_url_input

        return is_url_input(text)
    except ImportError:
        s = (text or "").strip()
        return (" " not in s) and s.lower().startswith(("http://", "https://"))


def _resolve_effective_mode(mode: str, depth: str | None, query: str) -> str:
    """Resolve the effective unified-search mode honoring an explicit ``mode``.

    Shared semantics with ``mcp_server._resolve_effective_mode``: an explicit
    ``mode`` wins over ``depth``; URL inputs resolve to ``"scrape"``;
    ``"auto"`` falls back to depth (``"fast"`` depth implies fast,
    ``"balanced"`` implies balanced).
    """
    norm = (mode or "auto").strip().lower()
    if norm == "scrape" or _is_url_arg(query):
        return "scrape"
    if norm in ("fast", "balanced", "deep"):
        return norm
    depth_norm = (depth or "").strip().lower()
    if depth_norm == "fast":
        return "fast"
    if depth_norm in ("balanced", "retrieval"):
        return "balanced"
    return "deep"


def _print_output(text: str) -> None:
    """Safely print text to stdout, falling back to character replacement and ignoring broken pipes."""
    try:
        print(text, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        with contextlib.suppress(BrokenPipeError, OSError):
            print(text.encode(encoding, errors="replace").decode(encoding), flush=True)
    except BrokenPipeError, OSError:
        pass


def _print_json(data: Any) -> None:
    """Print JSON safely with non-finite floats sanitized (RFC 8259)."""
    _print_output(searxng_client.dump_json_safe(data, indent=2))


def cmd_search(args: argparse.Namespace) -> int:
    """Handle 'search' subcommand (routes to unified_search when URL/deep/filter options are used)."""
    mode = getattr(args, "mode", "auto") or "auto"
    depth = getattr(args, "depth", None)
    inc_domains = [d.strip() for d in (getattr(args, "include_domains", None) or []) if d and d.strip()]
    exc_domains = [d.strip() for d in (getattr(args, "exclude_domains", None) or []) if d and d.strip()]
    use_unified = (
        mode in ("fast", "deep", "scrape")
        or depth is not None
        or bool(inc_domains)
        or bool(exc_domains)
        or not getattr(args, "include_highlights", True)
        or (mode == "auto" and _is_url_arg(args.query))
    )

    is_explicit_scrape = mode == "scrape" or (mode == "auto" and _is_url_arg(args.query))
    if not is_explicit_scrape and (mode == "balanced" or getattr(args, "as_ai", False)):
        if mode in ("fast", "balanced", "deep"):
            ret_mode = mode
        elif depth == "fast":
            ret_mode = "fast"
        elif depth in ("advanced", "code"):
            ret_mode = "deep"
        else:
            ret_mode = "balanced"
        res = searxng_client.retrieval_search(
            query=args.query,
            mode=ret_mode,
            count=args.count,
            categories=args.category,
            engines=args.engines,
            time_range=args.time_range,
            include_domains=inc_domains or None,
            exclude_domains=exc_domains or None,
            max_tokens=getattr(args, "max_tokens", 3000),
            pageno=getattr(args, "page", 1),
            base_url=args.base_url,
            timeout=args.timeout,
        )
        if args.as_json or getattr(args, "as_ai", False):
            _print_json(res)
        else:
            _print_output(searxng_client.format_markdown(res))
        return 1 if res.get("error") else 0

    if use_unified:
        effective_mode = _resolve_effective_mode(mode, depth, args.query)
        res = searxng_client.unified_search(
            query=args.query,
            mode=effective_mode,
            search_depth=depth or "advanced",
            max_results=args.count,
            include_highlights=getattr(args, "include_highlights", True),
            categories=args.category,
            engines=args.engines,
            time_range=args.time_range,
            include_domains=inc_domains or None,
            exclude_domains=exc_domains or None,
            max_tokens=getattr(args, "max_tokens", 3000),
            max_scrape_length=getattr(args, "max_chars", 8000),
            pageno=getattr(args, "page", 1),
            base_url=args.base_url,
            timeout=args.timeout,
        )
        if args.as_json:
            _print_json(res)
        else:
            _print_output(searxng_client.format_markdown(res))
        return 1 if res.get("error") else 0

    res = searxng_client.search(
        query=args.query,
        count=args.count,
        categories=args.category,
        engines=args.engines,
        time_range=args.time_range,
        pageno=getattr(args, "page", 1),
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    else:
        _print_output(searxng_client.format_search_markdown(res))

    return 1 if res.get("error") else 0


def cmd_scrape(args: argparse.Namespace) -> int:
    """Handle 'scrape' subcommand."""
    focus_query = getattr(args, "focus_query", "") or ""
    if focus_query.strip():
        res = searxng_client.unified_search(
            query=args.url,
            mode="scrape",
            focus_query=focus_query.strip(),
            max_scrape_length=args.max_chars,
            base_url=args.base_url,
            timeout=args.timeout,
        )
        if args.as_json:
            _print_json(res)
        else:
            _print_output(searxng_client.format_markdown(res))
        return 1 if res.get("error") else 0

    res = searxng_client.scrape(
        url=args.url,
        max_length=args.max_chars,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    else:
        _print_output(searxng_client.format_scrape_markdown(res))

    return 1 if res.get("error") else 0


def cmd_deep(args: argparse.Namespace) -> int:
    """Handle 'deep' subcommand."""
    inc_domains = [d.strip() for d in (getattr(args, "include_domains", None) or []) if d and d.strip()]
    exc_domains = [d.strip() for d in (getattr(args, "exclude_domains", None) or []) if d and d.strip()]
    res = searxng_client.search_deep(
        query=args.query,
        search_depth=args.depth,
        max_results=args.max_results,
        include_highlights=args.include_highlights,
        include_domains=inc_domains or None,
        exclude_domains=exc_domains or None,
        categories=getattr(args, "category", ""),
        engines=getattr(args, "engines", ""),
        time_range=getattr(args, "time_range", ""),
        max_tokens=args.max_tokens,
        pageno=getattr(args, "page", 1),
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    else:
        _print_output(searxng_client.format_deep_search_markdown(res))

    return 1 if res.get("error") else 0


def cmd_retrieval(args: argparse.Namespace) -> int:
    """Handle 'retrieval' subcommand."""
    inc_domains = [d.strip() for d in (getattr(args, "include_domains", None) or []) if d and d.strip()]
    exc_domains = [d.strip() for d in (getattr(args, "exclude_domains", None) or []) if d and d.strip()]
    res = searxng_client.retrieval_search(
        query=args.query,
        mode=args.mode,
        count=args.count,
        categories=args.category,
        engines=args.engines,
        time_range=args.time_range,
        include_domains=inc_domains or None,
        exclude_domains=exc_domains or None,
        pageno=getattr(args, "page", 1),
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    else:
        _print_output(searxng_client.format_markdown(res))

    return 1 if res.get("error") else 0


def cmd_health(args: argparse.Namespace) -> int:
    """Handle 'health' subcommand."""
    is_healthy, status_msg = searxng_client.check_health(
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        raw_base = (args.base_url or searxng_client.get_base_url()).strip().rstrip("/")
        safe_base = searxng_client._CREDENTIAL_IN_URL_RE.sub(searxng_client._redact_url_userinfo_match, raw_base)
        out = {
            "healthy": is_healthy,
            "status": status_msg,
            "base_url": safe_base,
        }
        _print_json(out)
    else:
        icon = "✅" if is_healthy else "❌"
        _print_output(f"{icon} {status_msg}")

    return 0 if is_healthy else 1


def cmd_extract(args: argparse.Namespace) -> int:
    res = searxng_client.extract_urls(
        args.urls,
        output_format=args.format,
        query=args.query,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    else:
        raw_results = res.get("results")
        results = raw_results if isinstance(raw_results, list) else []
        raw_failed = res.get("failed_results")
        failed = raw_failed if isinstance(raw_failed, list) else []
        blocks = [f"## {r.get('url')}\n\n{r.get('raw_content', '')}" for r in results if isinstance(r, dict)]
        if failed:
            fail_lines = [
                f"- {f.get('url') or '(unknown)'}: {f.get('error') or 'extraction failed'}"
                for f in failed
                if isinstance(f, dict)
            ]
            if fail_lines:
                blocks.append("## Failed URLs\n" + "\n".join(fail_lines))
        _print_output("\n\n---\n\n".join(blocks) if blocks else f"Error: {res.get('error', 'No content')}")
    if res.get("error"):
        return 1
    results_list = res.get("results") if isinstance(res.get("results"), list) else []
    failed_list = res.get("failed_results") if isinstance(res.get("failed_results"), list) else []
    if not results_list and failed_list:
        return 1
    return 0


def cmd_crawl(args: argparse.Namespace) -> int:
    res = searxng_client.crawl_url(
        args.url,
        instructions=args.instructions,
        max_depth=args.max_depth,
        limit=args.limit,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    elif res.get("error"):
        _print_output(f"Error: {res['error']}")
    else:
        raw_rows = res.get("results")
        rows = [r for r in raw_rows if isinstance(r, dict)] if isinstance(raw_rows, list) else []
        blocks = [f"### {r.get('url')}\n\n{str(r.get('raw_content') or '')[:1500]}" for r in rows]
        _print_output(f"## Crawl: {args.url} ({len(rows)} pages)\n\n" + "\n\n---\n\n".join(blocks))
    return 1 if res.get("error") else 0


def cmd_map(args: argparse.Namespace) -> int:
    res = searxng_client.map_url(
        args.url,
        instructions=args.instructions,
        max_depth=args.max_depth,
        limit=args.limit,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    elif res.get("error"):
        _print_output(f"Error: {res['error']}")
    else:
        raw_urls = res.get("results")
        urls_found = [u for u in raw_urls if isinstance(u, str)] if isinstance(raw_urls, list) else []
        _print_output(f"## Site Map: {args.url} ({len(urls_found)} URLs)\n" + "\n".join(f"- {u}" for u in urls_found))
    return 1 if res.get("error") else 0


def cmd_similar(args: argparse.Namespace) -> int:
    res = searxng_client.find_similar_urls(
        args.url,
        num_results=args.count,
        category=args.category,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    elif res.get("error"):
        _print_output(f"Error: {res['error']}")
    else:
        raw_rows = res.get("results")
        rows = [r for r in raw_rows if isinstance(r, dict)] if isinstance(raw_rows, list) else []
        lines: list[str] = []
        for r in rows:
            raw_url = str(r.get("url") or "")
            raw_title = str(r.get("title") or raw_url)
            safe_title, safe_url = searxng_client._escape_markdown_link(raw_title, raw_url)
            lines.append(f"- [{safe_title}]({safe_url})" if safe_url else f"- {safe_title}")
        _print_output("\n".join(lines) or "No results.")
    return 1 if res.get("error") else 0


def cmd_answer(args: argparse.Namespace) -> int:
    res = searxng_client.answer_query(
        args.query,
        mode=args.mode,
        num_results=args.count,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    elif res.get("error"):
        _print_output(f"Error: {res['error']}")
    else:
        raw_citations = res.get("citations")
        citations = raw_citations if isinstance(raw_citations, list) else []
        _print_output(
            f"{res.get('answer', '')}\n\nSources:\n"
            + "\n".join(f"- [{c.get('id')}] {c.get('url')}" for c in citations if isinstance(c, dict))
        )
    return 1 if res.get("error") else 0


def cmd_research(args: argparse.Namespace) -> int:
    res = searxng_client.research_query(
        args.query,
        max_rounds=args.rounds,
        max_results=args.count,
        base_url=args.base_url,
        timeout=args.timeout,
    )
    if args.as_json:
        _print_json(res)
    elif res.get("error"):
        _print_output(f"Error: {res['error']}")
    else:
        raw_sources = res.get("sources")
        sources = raw_sources if isinstance(raw_sources, list) else []
        _print_output(
            f"## Research: {args.query}\n\n{res.get('report', '')}\n\nSources:\n"
            + "\n".join(f"- [{s.get('id')}] {s.get('url')}" for s in sources if isinstance(s, dict))
        )
    return 1 if res.get("error") else 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    # Ensure Windows stdout/stderr handles UTF-8 correctly
    if hasattr(sys.stdout, "reconfigure"):
        with contextlib.suppress(AttributeError, ValueError, io.UnsupportedOperation):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        with contextlib.suppress(AttributeError, ValueError, io.UnsupportedOperation):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)

    exit_code = 0
    if args.command == "search":
        exit_code = cmd_search(args)
    elif args.command == "retrieval":
        exit_code = cmd_retrieval(args)
    elif args.command == "deep":
        exit_code = cmd_deep(args)
    elif args.command == "scrape":
        exit_code = cmd_scrape(args)
    elif args.command == "health":
        exit_code = cmd_health(args)
    elif args.command == "extract":
        exit_code = cmd_extract(args)
    elif args.command == "crawl":
        exit_code = cmd_crawl(args)
    elif args.command == "map":
        exit_code = cmd_map(args)
    elif args.command == "similar":
        exit_code = cmd_similar(args)
    elif args.command == "answer":
        exit_code = cmd_answer(args)
    elif args.command == "research":
        exit_code = cmd_research(args)
    else:
        parser.print_help()
        exit_code = 1

    if argv is not None:
        return exit_code
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
