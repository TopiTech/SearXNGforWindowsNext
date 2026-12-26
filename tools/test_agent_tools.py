#!/usr/bin/env python3
"""Unit tests for AI Coding Agent integration tools (Client, MCP Server, CLI)."""

from __future__ import annotations

import email.message
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from typing import Any, Self
from unittest.mock import MagicMock, patch

# Ensure tools directory is in sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import agentic_search
import mcp_server
import searxng_cli
import searxng_client
from query_pipeline import QueryProcessor
from retrieval_service import RetrievalService


class TestSearXNGClient(unittest.TestCase):
    """Test the shared SearXNG client functions."""

    def test_get_base_url_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            url = searxng_client.get_base_url()
            self.assertEqual(url, "http://127.0.0.1:8888")

    def test_get_base_url_env_override(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_BASE_URL": "http://localhost:9000/"}):
            url = searxng_client.get_base_url()
            self.assertEqual(url, "http://localhost:9000")

    def test_get_base_url_port_override(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_PORT": "9000"}, clear=True):
            url = searxng_client.get_base_url()
            self.assertEqual(url, "http://127.0.0.1:9000")

    def test_get_base_url_port_and_bind_override(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_PORT": "9000", "SEARXNG_BIND_ADDRESS": "192.168.1.50"}, clear=True):
            url = searxng_client.get_base_url()
            self.assertEqual(url, "http://192.168.1.50:9000")

    def test_get_base_url_port_wildcard_bind_override(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_PORT": "9000", "SEARXNG_BIND_ADDRESS": "0.0.0.0"}, clear=True):
            url = searxng_client.get_base_url()
            self.assertEqual(url, "http://127.0.0.1:9000")

    def test_get_base_url_invalid_port_fallback(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_PORT": "not_a_number"}, clear=True):
            url = searxng_client.get_base_url()
            self.assertEqual(url, "http://127.0.0.1:8888")

    def test_get_timeout_env_override(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_TIMEOUT": "25.5"}):
            self.assertEqual(searxng_client.get_timeout(), 25.5)

    def test_get_base_url_ipv6_loopback_is_bracketed(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_PORT": "9000", "SEARXNG_BIND_ADDRESS": "::1"}, clear=True):
            self.assertEqual(searxng_client.get_base_url(), "http://[::1]:9000")

    def test_get_base_url_already_bracketed_ipv6(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_PORT": "9000", "SEARXNG_BIND_ADDRESS": "[::1]"}, clear=True):
            self.assertEqual(searxng_client.get_base_url(), "http://[::1]:9000")

    def test_get_base_url_ipv6_wildcard_maps_to_loopback(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_PORT": "9000", "SEARXNG_BIND_ADDRESS": "::"}, clear=True):
            self.assertEqual(searxng_client.get_base_url(), "http://127.0.0.1:9000")

    def test_get_timeout_rejects_invalid_values(self) -> None:
        for bad in ("0", "-5", "nan", "inf", "-inf", "not-a-number", ""):
            with patch.dict(os.environ, {"SEARXNG_TIMEOUT": bad}, clear=True):
                self.assertEqual(
                    searxng_client.get_timeout(),
                    searxng_client.DEFAULT_TIMEOUT,
                    f"SEARXNG_TIMEOUT={bad!r} must fall back to the default",
                )

    def test_resolve_timeout_rejects_explicit_invalid_values(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(searxng_client._resolve_timeout(0), searxng_client.DEFAULT_TIMEOUT)
            self.assertEqual(searxng_client._resolve_timeout(-3.0), searxng_client.DEFAULT_TIMEOUT)
            self.assertEqual(searxng_client._resolve_timeout(float("nan")), searxng_client.DEFAULT_TIMEOUT)
        with patch.dict(os.environ, {"SEARXNG_TIMEOUT": "9.0"}, clear=True):
            self.assertEqual(searxng_client._resolve_timeout(0), 9.0)
            self.assertEqual(searxng_client._resolve_timeout(4.0), 4.0)

    def test_search_empty_query(self) -> None:
        res = searxng_client.search("")
        self.assertIn("error", res)
        self.assertEqual(res["results"], [])

    @patch("searxng_client._safe_urlopen")
    def test_search_mocked_success(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_payload = {
            "query": "python async",
            "results": [
                {
                    "title": "Python Asyncio Docs",
                    "url": "https://docs.python.org/3/library/asyncio.html",
                    "content": "Asynchronous I/O support...",
                    "source": "duckduckgo",
                },
                {
                    "title": "Asyncio Tutorial",
                    "url": "https://example.com/async",
                    "content": "Step by step tutorial...",
                    "source": "bing",
                },
            ],
            "answers": ["async/await was added in Python 3.5"],
            "infoboxes": [],
        }
        mock_resp.read.return_value = json.dumps(mock_payload).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = searxng_client.search("python async", count=1)
        self.assertNotIn("error", res)
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["title"], "Python Asyncio Docs")
        self.assertEqual(res["answers"], ["async/await was added in Python 3.5"])

    @patch("searxng_client._safe_urlopen")
    def test_post_local_json_never_sends_non_finite_numbers(self, mock_urlopen: MagicMock) -> None:
        """A NaN/Infinity payload value must not reach the wire as invalid JSON."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"ok": true}'
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = searxng_client._post_local_json(
            "/api/answer",
            {"query": "q", "n": float("nan"), "i": float("inf"), "s": "keep"},
        )
        self.assertEqual(res, {"ok": True})

        request = mock_urlopen.call_args[0][0]
        body = request.data.decode("utf-8")
        self.assertNotIn("NaN", body)
        self.assertNotIn("Infinity", body)
        parsed = json.loads(body)
        self.assertIsNone(parsed["n"])
        self.assertIsNone(parsed["i"])
        self.assertEqual(parsed["s"], "keep")

    @patch("searxng_client._safe_urlopen")
    def test_search_mocked_offline(self, mock_urlopen: MagicMock) -> None:
        import urllib.error

        mock_urlopen.side_effect = urllib.error.URLError("Connection refused")
        res = searxng_client.search("test")
        self.assertIn("error", res)
        self.assertIn("SearXNG for Windows.bat", res["error"])

    @patch("searxng_client._safe_urlopen")
    def test_scrape_mocked_success_with_truncation(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_payload = {
            "url": "https://example.com/article",
            "content": "A" * 5000,
        }
        mock_resp.read.return_value = json.dumps(mock_payload).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        with patch(
            "socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        ):
            res = searxng_client.scrape("https://example.com/article", max_length=1000)
        self.assertNotIn("error", res)
        self.assertEqual(len(res["content"]), 1000)
        self.assertTrue(res["is_truncated"])
        self.assertEqual(res["original_length"], 5000)

    @patch("searxng_client._safe_urlopen")
    def test_scrape_mocked_ssrf_block(self, mock_urlopen: MagicMock) -> None:
        import urllib.error

        err = urllib.error.HTTPError(
            "http://127.0.0.1:8888/scrape?url=http://127.0.0.1",
            400,
            "Bad Request",
            hdrs=email.message.Message(),
            fp=io.BytesIO(b"Blocked"),
        )
        mock_urlopen.side_effect = err

        res = searxng_client.scrape("http://127.0.0.1")
        self.assertIn("error", res)
        self.assertIn("SSRF対策", res["error"])

    @patch("searxng_client._safe_urlopen")
    def test_health_mocked_ok(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b"OK"
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        healthy, msg = searxng_client.check_health()
        self.assertTrue(healthy)
        self.assertIn("稼働中", msg)

    @patch("searxng_client._safe_urlopen")
    def test_health_mocked_offline(self, mock_urlopen: MagicMock) -> None:
        import urllib.error

        mock_urlopen.side_effect = urllib.error.URLError("Target machine refused")
        healthy, msg = searxng_client.check_health()
        self.assertFalse(healthy)
        self.assertIn("接続できませんでした", msg)

    @patch("searxng_client._safe_urlopen")
    def test_search_count_sanitization(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"query": "test", "results": []}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res_str = searxng_client.search("test", count="3")
        self.assertNotIn("error", res_str)
        res_invalid = searxng_client.search("test", count="invalid")
        self.assertNotIn("error", res_invalid)

    @patch("searxng_client._safe_urlopen")
    def test_search_pageno_forwarding(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"query": "test", "results": []}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        searxng_client.search("test", pageno=1)
        req1 = mock_urlopen.call_args[0][0]
        self.assertNotIn("pageno", req1.full_url)

        searxng_client.search("test", pageno=3)
        req2 = mock_urlopen.call_args[0][0]
        self.assertIn("pageno=3", req2.full_url)

    @patch("searxng_client._safe_urlopen")
    def test_scrape_max_length_sanitization(self, mock_urlopen: MagicMock) -> None:
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"url": "https://example.com", "content": "A" * 100}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        with patch(
            "socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        ):
            res_str = searxng_client.scrape("https://example.com", max_length="50")
        self.assertNotIn("error", res_str)
        self.assertEqual(len(res_str["content"]), 50)
        self.assertTrue(res_str["is_truncated"])

    @patch("searxng_client._safe_urlopen")
    def test_health_404_fallback_to_root(self, mock_urlopen: MagicMock) -> None:
        import urllib.error
        from email.message import Message

        err_404 = urllib.error.HTTPError("http://127.0.0.1:8888/healthz", 404, "Not Found", Message(), None)
        root_resp = MagicMock()
        root_resp.status = 200
        root_resp.read.return_value = b"<html>SearXNG</html>"
        root_resp.__enter__.return_value = root_resp

        mock_urlopen.side_effect = [err_404, root_resp]
        healthy, msg = searxng_client.check_health()
        self.assertTrue(healthy)
        self.assertIn("サーバー応答あり", msg)

    def test_format_search_markdown(self) -> None:
        data = {
            "query": "SearXNG",
            "results": [
                {
                    "title": "SearXNG Docs",
                    "url": "https://docs.searxng.org",
                    "content": "Free metasearch engine",
                    "source": "duckduckgo",
                }
            ],
            "answers": ["SearXNG is open source"],
        }
        md = searxng_client.format_search_markdown(data)
        self.assertIn("## Web 検索結果: `SearXNG`", md)
        self.assertIn("[SearXNG Docs](https://docs.searxng.org)", md)
        self.assertIn("`[duckduckgo]`", md)
        self.assertIn("Free metasearch engine", md)
        self.assertIn("SearXNG is open source", md)

    def test_format_search_markdown_escapes_brackets_and_parens(self) -> None:
        data = {
            "query": "C (programming language)",
            "results": [
                {
                    "title": "[Solved] C (programming language) [Standard]",
                    "url": "https://en.wikipedia.org/wiki/C_(programming_language)",
                    "content": "C language overview",
                    "source": "wikipedia",
                }
            ],
        }
        md = searxng_client.format_search_markdown(data)
        self.assertIn("[\\[Solved\\] C (programming language) \\[Standard\\]]", md)
        self.assertIn("(https://en.wikipedia.org/wiki/C_%28programming_language%29)", md)

    def test_format_scrape_markdown(self) -> None:
        data = {
            "url": "https://example.com",
            "content": "Hello World Article",
            "is_truncated": True,
            "original_length": 50,
        }
        md = searxng_client.format_scrape_markdown(data)
        self.assertIn("## 抽出本文: https://example.com", md)
        self.assertIn("Hello World Article", md)
        self.assertIn("コンテキスト長制限のため", md)

    @patch("agentic_search.execute_deep_search")
    def test_search_deep_invokes_agentic_search(self, mock_deep: MagicMock) -> None:
        mock_deep.return_value = {
            "query": "fastapi",
            "results": [],
            "markdown": "## Deep Search Results: `fastapi`",
        }
        res = searxng_client.search_deep("fastapi", search_depth="advanced", max_results=3)
        self.assertEqual(res["query"], "fastapi")
        mock_deep.assert_called_once()

    def test_format_deep_search_markdown(self) -> None:
        data = {
            "query": "fastapi",
            "markdown": "## Deep Search Results: `fastapi`\n\n### [1] [Docs](https://fastapi.tiangolo.com)",
        }
        md = searxng_client.format_deep_search_markdown(data)
        self.assertIn("Deep Search Results", md)


class TestMCPServer(unittest.TestCase):
    """Test the MCP stdio server protocol handling."""

    def test_initialize_handshake(self) -> None:
        raw_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertEqual(resp["id"], 1)
        self.assertEqual(resp["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(resp["result"]["serverInfo"]["name"], "searxng-for-windows")
        self.assertIn("tools", resp["result"]["capabilities"])

    def test_notification_initialized(self) -> None:
        raw_msg = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNone(resp)

    def test_ping(self) -> None:
        raw_msg = json.dumps({"jsonrpc": "2.0", "id": "p1", "method": "ping"})
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertEqual(resp["id"], "p1")
        self.assertEqual(resp["result"], {})

    def test_tools_list(self) -> None:
        raw_msg = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        tools = resp["result"]["tools"]
        tool_names = [t["name"] for t in tools]
        self.assertIn("searxng_search", tool_names)
        self.assertIn("searxng_scrape", tool_names)
        self.assertIn("searxng_health", tool_names)

        # Check search tool schema
        search_tool = next(t for t in tools if t["name"] == "searxng_search")
        self.assertIn("query", search_tool["inputSchema"]["required"])
        self.assertIn("include_highlights", search_tool["inputSchema"]["properties"])
        self.assertEqual(search_tool["inputSchema"]["properties"]["include_highlights"]["type"], "boolean")
        self.assertEqual(search_tool["inputSchema"]["properties"]["count"]["maximum"], 50)

        # Check deep search tool schema
        self.assertIn("searxng_deep_search", tool_names)
        deep_tool = next(t for t in tools if t["name"] == "searxng_deep_search")
        self.assertIn("query", deep_tool["inputSchema"]["required"])
        self.assertIn("search_depth", deep_tool["inputSchema"]["properties"])
        self.assertEqual(deep_tool["inputSchema"]["properties"]["max_results"]["maximum"], 50)

    @patch("searxng_client.search_deep")
    def test_tools_call_deep_search(self, mock_deep: MagicMock) -> None:
        mock_deep.return_value = {
            "query": "fastapi lifespan",
            "results": [],
            "markdown": "## Deep Search Results: `fastapi lifespan`\n\n### [1] [FastAPI](https://fastapi.tiangolo.com)",
        }
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {"name": "searxng_deep_search", "arguments": {"query": "fastapi lifespan"}},
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertEqual(resp["id"], 15)
        self.assertFalse(resp["result"]["isError"])
        text = resp["result"]["content"][0]["text"]
        self.assertIn("Deep Search Results", text)

    @patch("searxng_client.search")
    def test_tools_call_search(self, mock_search: MagicMock) -> None:
        mock_search.return_value = {
            "query": "fastapi",
            "results": [
                {
                    "title": "FastAPI",
                    "url": "https://fastapi.tiangolo.com",
                    "content": "Modern Python web framework",
                    "source": "bing",
                }
            ],
        }
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "searxng_search", "arguments": {"query": "fastapi"}},
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertEqual(resp["id"], 10)
        self.assertFalse(resp["result"]["isError"])
        text = resp["result"]["content"][0]["text"]
        self.assertIn("FastAPI", text)
        self.assertIn("Modern Python web framework", text)

    @patch("searxng_client.scrape")
    def test_tools_call_scrape(self, mock_scrape: MagicMock) -> None:
        mock_scrape.return_value = {
            "url": "https://docs.searxng.org",
            "content": "SearXNG is a privacy metasearch...",
            "is_truncated": False,
        }
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "searxng_scrape", "arguments": {"url": "https://docs.searxng.org"}},
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        self.assertIn("SearXNG is a privacy", resp["result"]["content"][0]["text"])

    @patch("searxng_client.check_health")
    def test_tools_call_health(self, mock_health: MagicMock) -> None:
        mock_health.return_value = (True, "SearXNG 稼働中")
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "searxng_health", "arguments": {}},
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        self.assertIn("SearXNG 稼働中", resp["result"]["content"][0]["text"])

    @patch("searxng_client.search")
    def test_tools_call_search_with_string_arguments(self, mock_search: MagicMock) -> None:
        mock_search.return_value = {"query": "fastapi", "results": []}
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 15,
                "method": "tools/call",
                "params": {"name": "searxng_search", "arguments": {"query": "fastapi", "count": "10"}},
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        mock_search.assert_called_once_with(query="fastapi", count=10, categories="", engines="", time_range="")

    def test_tools_call_unknown_tool(self) -> None:
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {"name": "unknown_tool", "arguments": {}},
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertIn("error", resp)
        self.assertEqual(resp["error"]["code"], -32602)
        self.assertIn("unknown_tool", resp["error"]["message"])

    def test_unknown_method(self) -> None:
        raw_msg = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "invalid/method"})
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertEqual(resp["error"]["code"], -32601)

    def test_parse_error(self) -> None:
        resp = mcp_server.process_message("{invalid json")
        self.assertIsNotNone(resp)
        self.assertEqual(resp["error"]["code"], -32700)

    def test_invalid_request(self) -> None:
        resp = mcp_server.process_message(json.dumps([1, 2, 3]))
        self.assertIsNotNone(resp)
        self.assertEqual(resp["error"]["code"], -32600)


class TestSearXNGCLI(unittest.TestCase):
    """Test the SearXNG CLI commands and options."""

    @patch("searxng_client.check_health")
    def test_cmd_health_success(self, mock_health: MagicMock) -> None:
        mock_health.return_value = (True, "SearXNG Server OK")
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["health"])

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            code = searxng_cli.cmd_health(args)
            self.assertEqual(code, 0)
            self.assertIn("✅ SearXNG Server OK", mock_out.getvalue())

    @patch("searxng_client.check_health")
    def test_cmd_health_json(self, mock_health: MagicMock) -> None:
        mock_health.return_value = (True, "SearXNG Server OK")
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["health", "--json"])

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            code = searxng_cli.cmd_health(args)
            self.assertEqual(code, 0)
            data = json.loads(mock_out.getvalue())
            self.assertTrue(data["healthy"])
            self.assertEqual(data["status"], "SearXNG Server OK")

    @patch("searxng_client.search")
    def test_cmd_search_markdown(self, mock_search: MagicMock) -> None:
        mock_search.return_value = {
            "query": "python",
            "results": [
                {
                    "title": "Python Language",
                    "url": "https://python.org",
                    "content": "Python is a programming language",
                    "source": "duckduckgo",
                }
            ],
        }
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["search", "python", "-n", "3"])

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            code = searxng_cli.cmd_search(args)
            self.assertEqual(code, 0)
            self.assertIn("Python Language", mock_out.getvalue())

    @patch("searxng_client.search")
    def test_cmd_search_page_arg(self, mock_search: MagicMock) -> None:
        mock_search.return_value = {"query": "python", "results": []}
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["search", "python", "-p", "3"])
        with patch("sys.stdout", new_callable=io.StringIO):
            code = searxng_cli.cmd_search(args)
        self.assertEqual(code, 0)
        mock_search.assert_called_once()
        self.assertEqual(mock_search.call_args[1].get("pageno"), 3)

    @patch("searxng_client.search")
    def test_cmd_search_cp1252_stdout_resilience(self, mock_search: MagicMock) -> None:
        """Verify cmd_search does not crash when stdout cannot encode Japanese characters."""
        mock_search.return_value = {"query": "python", "results": []}
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["search", "python"])

        class MockCP1252Stream(io.StringIO):
            encoding = "cp1252"

            def write(self, s: str) -> int:
                s.encode("cp1252")
                return super().write(s)

        with patch("sys.stdout", new_callable=MockCP1252Stream):
            code = searxng_cli.cmd_search(args)
            self.assertEqual(code, 0)

    @patch("searxng_client.scrape")
    def test_cmd_scrape_markdown(self, mock_scrape: MagicMock) -> None:
        mock_scrape.return_value = {
            "url": "https://example.com",
            "content": "Scraped article text",
            "is_truncated": False,
        }
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["scrape", "https://example.com", "-m", "2000"])

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            code = searxng_cli.cmd_scrape(args)
            self.assertEqual(code, 0)
            self.assertIn("Scraped article text", mock_out.getvalue())

    @patch("searxng_client.search_deep")
    def test_cmd_deep_markdown(self, mock_deep: MagicMock) -> None:
        mock_deep.return_value = {
            "query": "fastapi",
            "results": [],
            "markdown": "## Deep Search Results: `fastapi`",
        }
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["deep", "fastapi", "-n", "3", "-d", "advanced"])

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            code = searxng_cli.cmd_search(args) if args.command == "search" else searxng_cli.cmd_deep(args)
            self.assertEqual(code, 0)
            self.assertIn("Deep Search Results", mock_out.getvalue())

    @patch("searxng_client.unified_search")
    def test_cmd_search_url_auto_detect_and_deep_mode(self, mock_unified: MagicMock) -> None:
        mock_unified.return_value = {
            "mode": "scrape",
            "url": "https://docs.searxng.org",
            "markdown": "## Extracted Content: https://docs.searxng.org\n\nSearXNG documentation body.",
        }
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["search", "https://docs.searxng.org"])

        with patch("sys.stdout", new_callable=io.StringIO) as mock_out:
            code = searxng_cli.cmd_search(args)
            self.assertEqual(code, 0)
            self.assertIn("Extracted Content", mock_out.getvalue())
            mock_unified.assert_called_once()

    @patch("searxng_client.unified_search")
    def test_mcp_search_with_deep_mode_or_url(self, mock_unified: MagicMock) -> None:
        mock_unified.return_value = {
            "mode": "deep",
            "query": "fastapi",
            "markdown": "## Deep Search Results: `fastapi`",
        }
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {
                    "name": "searxng_search",
                    "arguments": {"query": "fastapi", "mode": "deep", "search_depth": "code"},
                },
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        self.assertIn("Deep Search Results", resp["result"]["content"][0]["text"])
        mock_unified.assert_called_once()

    @patch("searxng_client.unified_search")
    def test_mcp_search_with_no_highlights_routes_unified(self, mock_unified: MagicMock) -> None:
        mock_unified.return_value = {
            "mode": "deep",
            "query": "fastapi",
            "markdown": "## Deep Search Results: `fastapi`",
        }
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 45,
                "method": "tools/call",
                "params": {
                    "name": "searxng_search",
                    "arguments": {"query": "fastapi", "include_highlights": False},
                },
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        mock_unified.assert_called_once()
        self.assertFalse(mock_unified.call_args[1]["include_highlights"])

    def test_resolve_effective_mode_prefers_explicit_mode(self) -> None:
        # Explicit mode wins over a conflicting search_depth.
        self.assertEqual(mcp_server._resolve_effective_mode("fast", "advanced", "fastapi"), "fast")
        self.assertEqual(mcp_server._resolve_effective_mode("deep", "fast", "fastapi"), "deep")
        # Auto falls back to depth; URL inputs always scrape.
        self.assertEqual(mcp_server._resolve_effective_mode("auto", "fast", "fastapi"), "fast")
        self.assertEqual(mcp_server._resolve_effective_mode("auto", "advanced", "fastapi"), "deep")
        self.assertEqual(mcp_server._resolve_effective_mode("fast", "advanced", "https://example.com"), "scrape")
        # CLI helper shares the same semantics.
        self.assertEqual(searxng_cli._resolve_effective_mode("fast", "advanced", "fastapi"), "fast")
        self.assertEqual(searxng_cli._resolve_effective_mode("deep", "fast", "fastapi"), "deep")
        self.assertEqual(searxng_cli._resolve_effective_mode("fast", "advanced", "https://example.com"), "scrape")

    @patch("searxng_client.search")
    def test_mcp_search_fast_mode_routes_unified(self, mock_search: MagicMock) -> None:
        # mode="fast" is a unified mode: it must not fall through to the raw
        # json_lite search path.
        with patch("searxng_client.unified_search") as mock_unified:
            mock_unified.return_value = {"mode": "fast", "query": "q", "markdown": "## Fast Search Results"}
            raw_msg = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 43,
                    "method": "tools/call",
                    "params": {"name": "searxng_search", "arguments": {"query": "q", "mode": "fast"}},
                },
            )
            resp = mcp_server.process_message(raw_msg)
            self.assertIsNotNone(resp)
            self.assertFalse(resp["result"]["isError"])
            mock_unified.assert_called_once()
            mock_search.assert_not_called()

    def test_tools_call_handler_exception_returns_internal_error(self) -> None:
        # A crashing tool handler must produce a JSON-RPC error, not kill stdio.
        with patch.object(mcp_server, "handle_tools_call", side_effect=RuntimeError("boom")):
            resp = mcp_server.process_message(
                json.dumps({"jsonrpc": "2.0", "id": 44, "method": "tools/call", "params": {}})
            )
        self.assertIsNotNone(resp)
        self.assertEqual(resp["id"], 44)
        self.assertEqual(resp["error"]["code"], -32603)

    @patch("searxng_client.unified_search")
    def test_cli_search_fast_mode_uses_unified(self, mock_unified: MagicMock) -> None:
        mock_unified.return_value = {"mode": "fast", "query": "q", "markdown": "## Fast Search Results"}
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["search", "q", "--mode", "fast"])
        with patch("sys.stdout", new_callable=io.StringIO):
            code = searxng_cli.cmd_search(args)
        self.assertEqual(code, 0)
        mock_unified.assert_called_once()
        self.assertEqual(mock_unified.call_args[1]["mode"], "fast")

    @patch("searxng_client.unified_search")
    def test_cli_search_fast_mode_not_overridden_by_depth(self, mock_unified: MagicMock) -> None:
        mock_unified.return_value = {"mode": "fast", "query": "q", "markdown": "## Fast Search Results"}
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["search", "q", "--mode", "fast", "-d", "advanced"])
        with patch("sys.stdout", new_callable=io.StringIO):
            searxng_cli.cmd_search(args)
        self.assertEqual(mock_unified.call_args[1]["mode"], "fast")
        self.assertEqual(mock_unified.call_args[1]["search_depth"], "advanced")

    @patch("searxng_client._safe_urlopen")
    def test_client_search_handles_none_parameters(self, mock_urlopen: MagicMock) -> None:
        """Verify searxng_client.search gracefully handles None for categories, engines, and time_range."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"query": "test", "results": []}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = searxng_client.search(
            "test",
            categories=None,
            engines=None,
            time_range=None,
        )
        self.assertNotIn("error", res)
        self.assertEqual(res["query"], "test")

    @patch("searxng_client.unified_search")
    def test_mcp_handles_null_optional_arguments(self, mock_unified: MagicMock) -> None:
        """Verify MCP server handles null JSON parameters without turning them into 'None' strings."""
        mock_unified.return_value = {
            "mode": "deep",
            "query": "python",
            "markdown": "## Results",
        }
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "searxng_search",
                    "arguments": {
                        "query": "python",
                        "mode": "deep",
                        "categories": None,
                        "engines": None,
                        "time_range": None,
                        "include_highlights": None,
                    },
                },
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        mock_unified.assert_called_once()
        call_kwargs = mock_unified.call_args[1]
        self.assertEqual(call_kwargs["categories"], "")
        self.assertEqual(call_kwargs["engines"], "")
        self.assertEqual(call_kwargs["time_range"], "")
        self.assertTrue(call_kwargs["include_highlights"])

    @patch("searxng_client.search")
    def test_mcp_basic_search_handles_null_arguments(self, mock_search: MagicMock) -> None:
        """Verify standard MCP searxng_search handles null parameters safely."""
        mock_search.return_value = {
            "query": "python",
            "results": [],
        }
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {
                    "name": "searxng_search",
                    "arguments": {
                        "query": "python",
                        "categories": None,
                        "engines": None,
                        "time_range": None,
                    },
                },
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        mock_search.assert_called_once_with(query="python", count=5, categories="", engines="", time_range="")

    @patch("searxng_client.search_deep")
    def test_mcp_deep_search_null_highlights_defaults_to_true(self, mock_deep: MagicMock) -> None:
        """Verify searxng_deep_search with include_highlights=null preserves default True."""
        mock_deep.return_value = {
            "query": "python",
            "markdown": "## Deep Results",
        }
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 100,
                "method": "tools/call",
                "params": {
                    "name": "searxng_deep_search",
                    "arguments": {
                        "query": "python",
                        "include_highlights": None,
                    },
                },
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        mock_deep.assert_called_once()
        self.assertTrue(mock_deep.call_args[1]["include_highlights"])

    def test_webui_next_ai_info_opencode_snippet_has_environment(self) -> None:
        """Verify get_ai_info provides complete opencode config with environment."""
        import webui_next

        info = webui_next.get_ai_info(host_url="http://127.0.0.1:8888")
        opencode_raw = info["snippets"]["opencode_json"]
        opencode_cfg = json.loads(opencode_raw)
        self.assertIn("mcp", opencode_cfg)
        self.assertIn("environment", opencode_cfg["mcp"]["searxng"])
        self.assertEqual(opencode_cfg["mcp"]["searxng"]["environment"]["SEARXNG_BASE_URL"], "http://127.0.0.1:8888")

    @patch("searxng_client._safe_urlopen")
    def test_search_malformed_payload_resilience(self, mock_urlopen: MagicMock) -> None:
        """Verify searxng_client.search gracefully filters non-dict items and handles None fields."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps(
            {
                "results": [{"title": "Valid", "url": "https://example.com"}, None, "string-result", 42],
                "answers": None,
                "infoboxes": None,
            }
        ).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = searxng_client.search("python")
        self.assertNotIn("error", res)
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["results"][0]["title"], "Valid")
        self.assertEqual(res["answers"], [])
        self.assertEqual(res["infoboxes"], [])

    @patch("searxng_client._safe_urlopen")
    def test_scrape_null_content_resilience(self, mock_urlopen: MagicMock) -> None:
        """Verify searxng_client.scrape handles null content field without crashing."""
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"content": None}).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        with patch(
            "socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        ):
            res = searxng_client.scrape("https://example.com")
        self.assertNotIn("error", res)
        self.assertEqual(res["content"], "")
        self.assertFalse(res["is_truncated"])
        self.assertEqual(res["original_length"], 0)

    def test_format_search_markdown_tolerates_null_and_non_list_fields(self) -> None:
        """Verify the formatter coerces null fields and non-list results instead of raising."""
        md = searxng_client.format_search_markdown(
            {"query": None, "results": [{"title": None, "url": None, "content": None}], "answers": None}
        )
        self.assertIn("無題", md)
        self.assertNotIn("None", md)

        md_bad_results = searxng_client.format_search_markdown({"results": "not-a-list", "answers": {}})
        self.assertIn("見つかりませんでした", md_bad_results)

    def test_format_scrape_markdown_tolerates_null_fields(self) -> None:
        """Verify the scrape formatter handles null url/content/original_length."""
        md = searxng_client.format_scrape_markdown({"url": None, "content": None, "original_length": None})
        self.assertIn("抽出可能な本文が見つかりませんでした", md)

        md_truncated = searxng_client.format_scrape_markdown(
            {"url": "https://example.com", "content": "abc", "is_truncated": True, "original_length": None}
        )
        self.assertIn("全 3 文字", md_truncated)

    @patch("searxng_client._safe_urlopen")
    @patch("url_normalizer.is_safe_retrieval_url", side_effect=RuntimeError("validator exploded"))
    def test_scrape_ssrf_guard_fails_closed_on_validator_error(
        self, mock_validator: MagicMock, mock_urlopen: MagicMock
    ) -> None:
        """Verify a broken SSRF validator blocks the request instead of allowing it."""
        res = searxng_client.scrape("https://example.com/page")
        self.assertIn("error", res)
        self.assertEqual(res["content"], "")
        mock_validator.assert_called_once()
        mock_urlopen.assert_not_called()

    def test_mcp_parse_bool_and_is_url_query(self) -> None:
        """Verify MCP boolean parser and URL query detection."""
        self.assertTrue(mcp_server._parse_bool("true"))
        self.assertTrue(mcp_server._parse_bool("1"))
        self.assertTrue(mcp_server._parse_bool(True))
        self.assertFalse(mcp_server._parse_bool("false"))
        self.assertFalse(mcp_server._parse_bool("0"))
        self.assertFalse(mcp_server._parse_bool("no"))
        self.assertFalse(mcp_server._parse_bool(False))
        self.assertTrue(mcp_server._parse_bool(None, default=True))

        self.assertTrue(mcp_server._is_url_query("https://example.com/page"))
        self.assertFalse(mcp_server._is_url_query("https://example.com keyword"))
        self.assertFalse(mcp_server._is_url_query("plain query"))

    @patch("searxng_client.search_deep")
    def test_mcp_deep_search_string_false_highlights(self, mock_deep: MagicMock) -> None:
        """Verify searxng_deep_search with include_highlights='false' parses as False."""
        mock_deep.return_value = {"query": "python", "markdown": "## Deep Results"}
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 101,
                "method": "tools/call",
                "params": {
                    "name": "searxng_deep_search",
                    "arguments": {
                        "query": "python",
                        "include_highlights": "false",
                    },
                },
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        mock_deep.assert_called_once()
        self.assertFalse(mock_deep.call_args[1]["include_highlights"])

    @patch("searxng_client.search_deep")
    def test_mcp_deep_search_forwards_category_engine_time_range(self, mock_deep: MagicMock) -> None:
        """Verify searxng_deep_search forwards categories, engines, and time_range."""
        mock_deep.return_value = {"query": "python", "markdown": "## Deep Results"}
        raw_msg = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 102,
                "method": "tools/call",
                "params": {
                    "name": "searxng_deep_search",
                    "arguments": {
                        "query": "python",
                        "categories": "it",
                        "engines": "duckduckgo,bing",
                        "time_range": "week",
                    },
                },
            }
        )
        resp = mcp_server.process_message(raw_msg)
        self.assertIsNotNone(resp)
        self.assertFalse(resp["result"]["isError"])
        mock_deep.assert_called_once()
        kwargs = mock_deep.call_args[1]
        self.assertEqual(kwargs.get("categories"), "it")
        self.assertEqual(kwargs.get("engines"), "duckduckgo,bing")
        self.assertEqual(kwargs.get("time_range"), "week")

    def test_cli_search_no_highlights_flag(self) -> None:
        """Verify CLI search subcommand supports --no-highlights flag."""
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["search", "python", "--depth", "advanced", "--no-highlights"])
        self.assertFalse(args.include_highlights)

        with patch("searxng_client.unified_search") as mock_unified:
            mock_unified.return_value = {"markdown": "results"}
            with patch("sys.stdout", new_callable=io.StringIO):
                ret = searxng_cli.cmd_search(args)
            self.assertEqual(ret, 0)
            mock_unified.assert_called_once()
            self.assertFalse(mock_unified.call_args[1]["include_highlights"])

    def test_cli_is_url_arg_delegation(self) -> None:
        """Verify CLI _is_url_arg properly detects single URLs vs query text."""
        self.assertTrue(searxng_cli._is_url_arg("https://example.com/test"))
        self.assertFalse(searxng_cli._is_url_arg("https://example.com test query"))
        self.assertFalse(searxng_cli._is_url_arg("normal text"))


class TestWebUINextRegression(unittest.TestCase):
    """Regression tests for SearXNG Next WebUI fixes."""

    def test_save_engines_settings_data_preserves_unspecified_cookies(self) -> None:
        """Saving general preferences must not overwrite/clear disabled_engines or enabled_engines."""
        import webui_next

        class MockResponse:
            def __init__(self) -> None:
                self.cookies: dict[str, str] = {}

            def set_cookie(self, key: str, value: str, **kwargs: Any) -> None:
                self.cookies[key] = value

        resp = MockResponse()
        payload = {"safesearch": 2}
        result = webui_next.save_engines_settings_data(None, payload, response=resp)

        self.assertTrue(result["success"])
        self.assertIn("safesearch", resp.cookies)
        self.assertEqual(resp.cookies["safesearch"], "2")
        self.assertNotIn("disabled_engines", resp.cookies)
        self.assertNotIn("enabled_engines", resp.cookies)

    def test_save_engines_settings_data_sets_specified_engine_cookies(self) -> None:
        """Explicitly passed engine settings must set the corresponding cookies."""
        import webui_next

        class MockResponse:
            def __init__(self) -> None:
                self.cookies: dict[str, str] = {}

            def set_cookie(self, key: str, value: str, **kwargs: Any) -> None:
                self.cookies[key] = value

        resp = MockResponse()
        payload = {"disabled_engines": ["duckduckgo", "brave"], "enabled_engines": ["google"]}
        with patch("webui_next.sync_engines_to_settings_file_result") as mock_sync:
            mock_sync.return_value = webui_next.EngineSyncResult(changed=False, settings_path="test-settings.yml")
            result = webui_next.save_engines_settings_data(None, payload, response=resp)

        self.assertTrue(result["success"])
        self.assertEqual(resp.cookies.get("disabled_engines"), "duckduckgo,brave")
        self.assertEqual(resp.cookies.get("enabled_engines"), "google")

    def test_ui_toast_and_preferences_script_integrity(self) -> None:
        """Verify DOM IDs and JavaScript event bindings in WebUI Next HTML template."""
        import webui_next

        html = webui_next.AI_WORKSPACE_HTML
        # 1. Toast notice DOM element exists
        self.assertIn('id="toast-notice"', html)
        # 2. Escape shortcut operates on toast-notice
        self.assertIn("document.getElementById('toast-notice')", html)
        # 3. Preferences reset handler cleans localStorage
        self.assertIn("localStorage.removeItem('sxng_pref_mode')", html)
        self.assertIn("localStorage.removeItem('sxng_pref_safesearch')", html)

    def test_sync_engines_to_settings_file_updates_yaml(self) -> None:
        """Verify sync_engines_to_settings_file safely modifies YAML without destroying comments."""
        import tempfile

        import webui_next

        sample_yaml = (
            "# Top comment\n"
            "engines:\n"
            "  # Bing engine\n"
            "  - name: bing\n"
            "    engine: bing\n"
            "    disabled: false\n"
            "\n"
            "  # DuckDuckGo engine\n"
            "  - name: duckduckgo\n"
            "    engine: duckduckgo\n"
            "    shortcut: ddg\n"
            "    disabled: true\n"
            "\n"
            "doi_resolvers:\n"
            "  oadoi.org: 'https://oadoi.org/'\n"
        )
        with tempfile.NamedTemporaryFile("w+", delete=False, encoding="utf-8", suffix=".yml") as tmp:
            tmp.write(sample_yaml)
            tmp_path = tmp.name

        try:
            # Enable duckduckgo, disable bing, add new engine brave
            changed = webui_next.sync_engines_to_settings_file(
                enabled_engines=["duckduckgo", "brave"],
                disabled_engines=["bing"],
                settings_path=tmp_path,
            )
            self.assertTrue(changed)

            with open(tmp_path, "r", encoding="utf-8") as f:
                updated = f.read()

            self.assertIn(
                "# DuckDuckGo engine\n  - name: duckduckgo\n    engine: duckduckgo\n    shortcut: ddg\n    disabled: false",
                updated,
            )
            self.assertIn("# Bing engine\n  - name: bing\n    engine: bing\n    disabled: true", updated)
            self.assertIn("- name: brave\n    engine: brave\n    disabled: false", updated)
            self.assertIn("# Top comment", updated)
            self.assertIn("doi_resolvers:", updated)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def test_save_engines_settings_data_updates_in_memory_and_settings_file(self) -> None:
        """Verify save_engines_settings_data updates in-memory engine objects immediately."""
        import types

        import webui_next

        class MockEngine:
            def __init__(self, name: str, disabled: bool) -> None:
                self.name = name
                self.disabled = disabled

        ddg_engine = MockEngine("duckduckgo", disabled=True)
        bing_engine = MockEngine("bing", disabled=False)

        mock_webapp = types.SimpleNamespace(
            searx=types.SimpleNamespace(
                engines=types.SimpleNamespace(engines={"duckduckgo": ddg_engine, "bing": bing_engine})
            )
        )

        payload = {"enabled_engines": ["duckduckgo"], "disabled_engines": ["bing"]}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(
                    "engines:\n"
                    "  - name: duckduckgo\n"
                    "    engine: duckduckgo\n"
                    "    disabled: true\n"
                    "  - name: bing\n"
                    "    engine: bing\n"
                    "    disabled: false\n"
                )
            with patch.dict(os.environ, {"SEARXNG_SETTINGS_PATH": cfg_path}):
                res = webui_next.save_engines_settings_data(mock_webapp, payload)
            with open(cfg_path, "r", encoding="utf-8") as f:
                updated = f.read()

        self.assertTrue(res["success"])
        self.assertTrue(res["synced_settings_yml"])
        self.assertFalse(ddg_engine.disabled, "duckduckgo should be live updated to disabled=False")
        self.assertTrue(bing_engine.disabled, "bing should be live updated to disabled=True")
        self.assertIn("- name: duckduckgo\n    engine: duckduckgo\n    disabled: false", updated)
        self.assertIn("- name: bing\n    engine: bing\n    disabled: true", updated)

    def test_preferences_parse_cookie_and_dict_handle_bare_engine_names(self) -> None:
        """Verify Preferences and BooleanChoices parse bare engine names to enable all categories."""
        import searx.plugins
        from searx.preferences import BooleanChoices, Preferences

        choices = {
            "duckduckgo__general": False,
            "duckduckgo__images": False,
            "bing__general": True,
        }
        bc = BooleanChoices("engines", dict(choices))

        # Bare engine name 'duckduckgo' should enable both duckduckgo__general and duckduckgo__images
        bc.parse_cookie(data_disabled="bing", data_enabled="duckduckgo")
        self.assertTrue(bc.choices["duckduckgo__general"])
        self.assertTrue(bc.choices["duckduckgo__images"])
        self.assertFalse(bc.choices["bing__general"])

        # Test Preferences.parse_dict with only enabled_engines
        import types

        import searx.favicons.proxy

        with patch.object(searx.favicons.proxy, "CFG", types.SimpleNamespace(resolver_map={})):
            prefs = Preferences(["simple"], ["general", "images"], {}, searx.plugins.STORAGE)
            prefs.engines.choices = dict(choices)
            prefs.parse_dict({"enabled_engines": "duckduckgo"})
            self.assertTrue(prefs.engines.choices["duckduckgo__general"])
            self.assertTrue(prefs.engines.choices["duckduckgo__images"])


class TestAgentQueryPipelineIntegration(unittest.TestCase):
    """Regression tests for agent tool integration with QueryProcessor and RetrievalService."""

    def test_redos_catastrophic_backtracking_mitigated(self) -> None:
        """Verify 20,000 adversarial comparison-prefix payload finishes in < 50ms without ReDoS."""
        payload = "item と item " * 1450 + "比較"
        t0 = time.perf_counter()
        m = QueryProcessor.COMPARISON_PATTERNS[1].search(payload)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        self.assertIsNotNone(m)
        self.assertLess(elapsed_ms, 50.0, f"ReDoS risk detected: regex took {elapsed_ms:.2f}ms")

    def test_query_length_boundary_protection(self) -> None:
        """Verify inputs exceeding 2,000 characters are bounded by QueryProcessor."""
        oversized_query = "searxng query " * 300  # 4200 chars
        proc = QueryProcessor.parse_and_normalize(oversized_query)

        self.assertLessEqual(len(proc.original), QueryProcessor.MAX_QUERY_LENGTH)
        self.assertLessEqual(len(proc.clean_text), QueryProcessor.MAX_QUERY_LENGTH)
        self.assertEqual(len(proc.original), 2000)

    def test_exact_phrase_quote_preservation_in_retrieval(self) -> None:
        """Verify exact phrase quotes are retained through query pipeline into search dispatch."""
        raw_query = '"Python 3.12" site:docs.python.org'
        proc = QueryProcessor.parse_and_normalize(raw_query)

        self.assertEqual(proc.clean_text, '"Python 3.12"')
        self.assertEqual(proc.clean_no_quotes, "Python 3.12")
        self.assertIn("Python 3.12", proc.exact_phrases)

        dispatched: list[str] = []

        def mock_search(**kwargs: Any) -> dict[str, Any]:
            if "query" in kwargs:
                dispatched.append(str(kwargs["query"]))
            return {"results": []}

        service = RetrievalService(search_func=mock_search)
        service.search(raw_query, mode="fast")

        self.assertGreater(len(dispatched), 0)
        self.assertEqual(dispatched[0], '"Python 3.12"')

    def test_searxng_client_base_url_validation_and_scrape_ssrf_guard(self) -> None:
        """Verify searxng_client blocks unsafe target URLs in scrape before making network requests."""
        res = searxng_client.scrape("http://127.0.0.1:8888/internal")
        self.assertIn("error", res)
        self.assertEqual(res.get("content"), "")

        res_meta = searxng_client.scrape("http://169.254.169.254/latest/meta-data/")
        self.assertIn("error", res_meta)
        self.assertEqual(res_meta.get("content"), "")

    def test_mcp_server_non_dict_params_and_null_id_handling(self) -> None:
        """Verify mcp_server rejects non-dict params with -32602 and responds to explicit id: null."""
        import json

        bad_req = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": ["invalid"]})
        bad_resp = mcp_server.process_message(bad_req)
        self.assertIsNotNone(bad_resp)
        assert bad_resp is not None
        self.assertEqual(bad_resp["error"]["code"], -32602)

        null_id_req = json.dumps({"jsonrpc": "2.0", "id": None, "method": "ping"})
        null_id_resp = mcp_server.process_message(null_id_req)
        self.assertIsNotNone(null_id_resp)
        assert null_id_resp is not None
        self.assertIsNone(null_id_resp["id"])
        self.assertEqual(null_id_resp["result"], {})

    def test_unified_and_deep_search_pagination_passthrough(self) -> None:
        """Verify pageno and kwargs passthrough in execute_unified_search and execute_deep_search."""
        captured_kwargs: dict[str, Any] = {}

        def mock_search(**kwargs: Any) -> dict[str, Any]:
            captured_kwargs.update(kwargs)
            return {"results": [{"title": "Page 2 Result", "url": "https://example.com/p2", "content": "Sample"}]}

        def mock_scrape(url: str, **kwargs: Any) -> dict[str, Any]:
            return {"title": "Page", "content": "Full content", "url": url}

        # 1. execute_unified_search with pageno=2
        res1 = agentic_search.execute_unified_search(
            query="python async",
            search_func=mock_search,
            scrape_func=mock_scrape,
            mode="fast",
            pageno=2,
        )
        self.assertEqual(res1.get("page"), 2)
        self.assertEqual(captured_kwargs.get("pageno"), 2)

        # 2. execute_deep_search with categories, engines, time_range, pageno, and extra kwargs
        captured_kwargs.clear()
        res2 = agentic_search.execute_deep_search(
            query="python generators",
            search_func=mock_search,
            scrape_func=mock_scrape,
            search_depth="fast",
            categories="it",
            engines="duckduckgo",
            time_range="month",
            pageno=3,
            custom_extra_param="safe_passthrough",
        )
        self.assertEqual(res2.get("page"), 3)
        self.assertEqual(captured_kwargs.get("pageno"), 3)
        self.assertEqual(captured_kwargs.get("categories"), "it")
        self.assertEqual(captured_kwargs.get("engines"), "duckduckgo")
        self.assertEqual(captured_kwargs.get("time_range"), "month")

    @patch("searxng_client.unified_search")
    def test_cli_search_pagination_unified_mode(self, mock_unified: MagicMock) -> None:
        """Verify CLI search command forwards page argument when running in unified mode."""
        mock_unified.return_value = {
            "mode": "deep",
            "query": "searxng",
            "page": 4,
            "markdown": "## Deep Search Results: `searxng`",
        }
        parser = searxng_cli.build_parser()
        args = parser.parse_args(["search", "searxng", "--mode", "deep", "-p", "4"])

        with patch("sys.stdout", new_callable=io.StringIO):
            code = searxng_cli.cmd_search(args)
            self.assertEqual(code, 0)
            mock_unified.assert_called_once()
            _, kwargs = mock_unified.call_args
            self.assertEqual(kwargs.get("pageno"), 4)

    def test_mcp_server_pagination_support(self) -> None:
        """Verify MCP tools declare page property in schema and forward pageno in execution."""
        # Check tool schemas
        tools_resp = mcp_server.process_message(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        )
        self.assertIsNotNone(tools_resp)
        assert tools_resp is not None
        tools = tools_resp["result"]["tools"]
        tool_map = {t["name"]: t for t in tools}

        self.assertIn("page", tool_map["searxng_search"]["inputSchema"]["properties"])
        self.assertIn("page", tool_map["searxng_deep_search"]["inputSchema"]["properties"])
        self.assertIn("page", tool_map["searxng_retrieval"]["inputSchema"]["properties"])

        # Test tool call with page=5
        with patch("searxng_client.unified_search") as mock_unified:
            mock_unified.return_value = {"mode": "deep", "query": "pytest", "markdown": "Results", "page": 5}
            msg = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "searxng_search",
                        "arguments": {"query": "pytest", "mode": "deep", "page": 5},
                    },
                }
            )
            resp = mcp_server.process_message(msg)
            self.assertIsNotNone(resp)
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])
            mock_unified.assert_called_once()
            _, kwargs = mock_unified.call_args
            self.assertEqual(kwargs.get("pageno"), 5)

        # Test tool call with pageno=7 alias
        with patch("searxng_client.unified_search") as mock_unified:
            mock_unified.return_value = {"mode": "deep", "query": "pytest", "markdown": "Results", "page": 7}
            msg = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "searxng_search",
                        "arguments": {"query": "pytest", "mode": "deep", "pageno": 7},
                    },
                }
            )
            resp = mcp_server.process_message(msg)
            self.assertIsNotNone(resp)
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])
            mock_unified.assert_called_once()
            _, kwargs = mock_unified.call_args
            self.assertEqual(kwargs.get("pageno"), 7)

    def test_cli_retrieval_and_deep_pagination_support(self) -> None:
        """Verify CLI retrieval and deep subcommands accept -p/--page and forward pageno."""
        with patch("searxng_client.retrieval_search") as mock_retrieval:
            mock_retrieval.return_value = {"results": [], "query": "test"}
            code = searxng_cli.main(["retrieval", "test", "-p", "3", "--json"])
            self.assertEqual(code, 0)
            mock_retrieval.assert_called_once()
            _, kwargs = mock_retrieval.call_args
            self.assertEqual(kwargs.get("pageno"), 3)

        with patch("searxng_client.search_deep") as mock_deep:
            mock_deep.return_value = {"results": [], "query": "test"}
            code = searxng_cli.main(["deep", "test", "--page", "2", "--json"])
            self.assertEqual(code, 0)
            mock_deep.assert_called_once()
            _, kwargs = mock_deep.call_args
            self.assertEqual(kwargs.get("pageno"), 2)


class TestAgentToolsRegressionFixes(unittest.TestCase):
    """Regression coverage for Unit 3 client, CLI, and MCP fixes."""

    def test_client_validates_base_url_and_no_fallback_on_500(self) -> None:
        with self.assertRaises(ValueError):
            searxng_client._validate_base_url("file:///etc/passwd")

        bad_search = searxng_client.search("python", base_url="ftp://bad.local:8888")
        self.assertIn("error", bad_search)

        import email.message
        import io
        import urllib.error

        with patch(
            "searxng_client._safe_urlopen",
            side_effect=urllib.error.HTTPError(
                "http://127.0.0.1:8888/healthz",
                500,
                "Err",
                email.message.Message(),
                io.BytesIO(b"fail"),
            ),
        ) as mock_open:
            ok, msg = searxng_client.check_health("http://127.0.0.1:8888")
            self.assertFalse(ok)
            self.assertIn("500", msg)
            self.assertEqual(mock_open.call_count, 1)

    def test_cli_ai_does_not_override_scrape_or_url_and_deep_accepts_filters(self) -> None:
        with patch("searxng_client.unified_search") as mock_unified:
            mock_unified.return_value = {"mode": "scrape", "url": "https://example.com", "content": "ok"}
            code = searxng_cli.main(["search", "https://example.com", "--ai", "--mode", "scrape", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(mock_unified.call_args.kwargs.get("mode"), "scrape")

        with patch("searxng_client.search_deep") as mock_deep:
            mock_deep.return_value = {"results": [], "query": "python"}
            code = searxng_cli.main(["deep", "python", "-c", "it", "-e", "google", "-t", "week", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(mock_deep.call_args.kwargs.get("categories"), "it")
            self.assertEqual(mock_deep.call_args.kwargs.get("engines"), "google")
            self.assertEqual(mock_deep.call_args.kwargs.get("time_range"), "week")

    def test_mcp_rejects_nan_non_dict_arguments_and_parses_bool_default(self) -> None:
        self.assertTrue(mcp_server._parse_bool("invalid", default=True))
        self.assertEqual(mcp_server.TOOLS_DEFINITIONS[1]["name"], "searxng_scrape")
        self.assertEqual(mcp_server.TOOLS_DEFINITIONS[1]["inputSchema"]["properties"]["max_length"]["maximum"], 50000)

        nan_resp = mcp_server.process_message(
            '{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "searxng_search", "arguments": {"query": NaN}}}'
        )
        self.assertIsNotNone(nan_resp)
        assert nan_resp is not None
        self.assertEqual(nan_resp["error"]["code"], -32700)

        bad_args_resp = mcp_server.process_message(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "searxng_search", "arguments": ["bad"]},
                }
            )
        )
        self.assertIsNotNone(bad_args_resp)
        assert bad_args_resp is not None
        self.assertEqual(bad_args_resp["error"]["code"], -32602)

    @patch("searxng_client.search")
    def test_mcp_page_zero_does_not_fall_back_to_pageno(self, mock_search: MagicMock) -> None:
        """Explicit page=0 in MCP arguments must clamp to 1 instead of falling through to pageno."""
        mock_search.return_value = {"query": "python", "results": []}
        resp = mcp_server.process_message(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "searxng_search", "arguments": {"query": "python", "page": 0, "pageno": 4}},
                }
            )
        )
        self.assertIsNotNone(resp)
        mock_search.assert_called_once()
        self.assertNotIn("pageno", mock_search.call_args.kwargs)

    @patch("searxng_client._safe_urlopen")
    def test_client_scrape_zero_max_length_defaults_safely(self, mock_urlopen: MagicMock) -> None:
        """max_length=0 should normalize to default 4000 and truncate oversized content rather than passing unlimited body."""
        huge = "X" * 5000

        class _FakeResp:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                return json.dumps({"content": huge}).encode("utf-8")

        mock_urlopen.return_value = _FakeResp()
        res = searxng_client.scrape("https://93.184.216.34/", max_length=0)
        self.assertEqual(len(res["content"]), 4000)
        self.assertTrue(res["is_truncated"])

    def test_cli_json_sanitizes_non_finite_floats_and_client_rejects_bool_timeout(self) -> None:
        self.assertIsNone(searxng_client._coerce_timeout(True))
        self.assertIsNone(searxng_client._coerce_timeout(10**400))
        with patch.dict(os.environ, {"SEARXNG_PORT": "²²"}, clear=True):
            self.assertEqual(searxng_client.get_base_url(), "http://127.0.0.1:8888")

        with patch(
            "searxng_client.search",
            return_value={"query": "nan", "results": [{"title": "T", "score": float("nan")}]},
        ):
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = searxng_cli.main(["search", "nan", "--json"])
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertNotIn("NaN", out)
            parsed = json.loads(out, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
            self.assertIsNone(parsed["results"][0]["score"])

    @patch("searxng_client._safe_urlopen")
    def test_client_scrape_forwards_api_key_header(self, mock_urlopen: MagicMock) -> None:
        """scrape() must forward Bearer auth just like _post_local_json when SEARXNG_API_KEY is set."""

        class _FakeResp:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                return json.dumps({"content": "Authed body"}).encode("utf-8")

        mock_urlopen.return_value = _FakeResp()
        with patch.dict(os.environ, {"SEARXNG_API_KEY": "my-secret-key"}, clear=False):
            res = searxng_client.scrape("https://93.184.216.34/private")
        self.assertEqual(res["content"], "Authed body")
        sent_req = mock_urlopen.call_args.args[0]
        self.assertEqual(sent_req.get_header("Authorization"), "Bearer my-secret-key")

    @patch("searxng_client._safe_urlopen")
    def test_client_search_forwards_api_key_header(self, mock_urlopen: MagicMock) -> None:
        """search() must forward Bearer auth via _build_api_headers() when SEARXNG_API_KEY is set."""

        class _FakeResp:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                return json.dumps({"results": [], "answers": [], "suggestions": []}).encode("utf-8")

        mock_urlopen.return_value = _FakeResp()
        with patch.dict(os.environ, {"SEARXNG_API_KEY": "search-secret-key"}, clear=False):
            res = searxng_client.search("test query")
        self.assertEqual(res["results"], [])
        sent_req = mock_urlopen.call_args.args[0]
        self.assertEqual(sent_req.get_header("Authorization"), "Bearer search-secret-key")

    @patch("searxng_client._post_local_json")
    def test_client_extract_urls_forwards_max_length(self, mock_post: MagicMock) -> None:
        """extract_urls(..., max_length=...) must forward max_length in /tavily/extract payload."""
        mock_post.return_value = {"results": [], "failed_results": []}
        searxng_client.extract_urls("https://example.org/p", max_length=2400)
        sent_payload = mock_post.call_args.args[1]
        self.assertEqual(sent_payload["max_length"], 2400)

    def test_render_js_page_uses_dns_pinned_fetch_and_blocks_websocket(self) -> None:
        """ISSUE-08: Playwright subresources must fulfill via DNS-pinned HTTP and close WebSockets."""
        from types import SimpleNamespace

        import content_extractor

        events: dict[str, Any] = {"continued": 0, "aborted": 0, "fulfilled": 0, "ws_closed": 0}

        class _FakeRoute:
            def __init__(self, url: str) -> None:
                self.request = SimpleNamespace(url=url, method="GET", headers={"Accept": "*/*"})

            def continue_(self) -> None:
                events["continued"] += 1

            def abort(self) -> None:
                events["aborted"] += 1

            def fulfill(self, **kwargs: Any) -> None:
                events["fulfilled"] += 1
                self.last_fulfill = kwargs

        class _FakeWs:
            def close(self) -> None:
                events["ws_closed"] += 1

        class _FakePage:
            def __init__(self) -> None:
                self.route_handler: Any = None
                self.ws_handler: Any = None

            def route_websocket(self, _pattern: str, handler: Any) -> None:
                self.ws_handler = handler

            def route(self, _pattern: str, handler: Any) -> None:
                self.route_handler = handler

            def goto(self, _url: str, **_kwargs: Any) -> None:
                if self.ws_handler is not None:
                    self.ws_handler(_FakeWs())
                if self.route_handler is not None:
                    self.route_handler(_FakeRoute("http://127.0.0.1/secret"))
                    self.route_handler(_FakeRoute("https://example.org/app.js"))

            def content(self) -> str:
                return "<html><body>Rendered</body></html>"

        class _FakeSyncPlaywrightCM:
            def __enter__(self) -> SimpleNamespace:
                return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **_kw: fake_browser))

            def __exit__(self, *_a: object) -> None:
                return None

        fake_page = _FakePage()
        fake_ctx = SimpleNamespace(
            new_page=lambda: fake_page,
            route=fake_page.route,
            route_websocket=fake_page.route_websocket,
            close=lambda: None,
        )
        fake_browser = SimpleNamespace(new_context=lambda **_kw: fake_ctx, close=lambda: None)
        fake_pw_mod = SimpleNamespace(sync_playwright=lambda: _FakeSyncPlaywrightCM())

        with (
            patch.dict(os.environ, {"SEARXNG_ENABLE_JS_RENDER": "true"}, clear=False),
            patch.object(content_extractor, "is_safe_retrieval_url", side_effect=lambda u, **_kw: "127.0.0.1" not in u),
            patch.object(content_extractor.importlib, "import_module", return_value=fake_pw_mod),
            patch.object(
                content_extractor,
                "_pinned_fetch_for_playwright",
                return_value=(200, {"content-type": "text/html"}, b"console.log(1)"),
            ),
        ):
            rendered = content_extractor.render_js_page_if_needed("https://example.org/spa")

        self.assertIn("Rendered", rendered)
        self.assertEqual(events["continued"], 0)
        self.assertEqual(events["aborted"], 1)
        self.assertEqual(events["fulfilled"], 1)
        self.assertEqual(events["ws_closed"], 1)

    def test_mcp_web_search_research_filters_and_include_answer_single_search(self) -> None:
        """ISSUE-11: research mode forwards filters & include_answer must not trigger a second unfiltered search."""
        with patch(
            "searxng_client.research_query",
            return_value={"report": "Filtered research [src_01]", "sources": []},
        ) as mock_res:
            resp = mcp_server.process_message(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 50,
                        "method": "tools/call",
                        "params": {
                            "name": "web_search",
                            "arguments": {
                                "query": "fastapi",
                                "mode": "research",
                                "category": "it",
                                "engines": "bing",
                                "time_range": "week",
                                "include_domains": ["fastapi.tiangolo.com"],
                                "exclude_domains": ["spam.example"],
                                "start_date": "2025-01-01",
                                "end_date": "2025-12-31",
                            },
                        },
                    }
                )
            )
        assert resp is not None
        self.assertFalse(resp["result"]["isError"])
        rk = mock_res.call_args.kwargs
        self.assertEqual(rk["categories"], "it")
        self.assertEqual(rk["engines"], "bing")
        self.assertEqual(rk["time_range"], "week")
        self.assertEqual(rk["include_domains"], ["fastapi.tiangolo.com"])
        self.assertEqual(rk["exclude_domains"], ["spam.example"])
        self.assertEqual(rk["start_date"], "2025-01-01")
        self.assertEqual(rk["end_date"], "2025-12-31")

        # Verify handle_research forwards those filters to search_func as well
        import compat_api

        captured_search_kw: list[dict[str, Any]] = []

        def fake_search(**kw: Any) -> dict[str, Any]:
            captured_search_kw.append(kw)
            return {
                "results": [
                    {
                        "url": "https://fastapi.tiangolo.com/",
                        "title": "FastAPI",
                        "content": "FastAPI async docs.",
                    }
                ]
            }

        with patch("compat_api.is_safe_retrieval_url", return_value=True):
            r_data, r_code = compat_api.handle_research(
                {
                    "query": "fastapi",
                    "max_rounds": 1,
                    "engines": "bing",
                    "include_domains": ["fastapi.tiangolo.com"],
                },
                search_func=fake_search,
                scrape_func=lambda u, **_k: {"url": u, "content": "FastAPI docs"},
            )
        self.assertEqual(r_code, 200)
        self.assertIn("FastAPI", r_data.get("report", ""))
        self.assertEqual(captured_search_kw[0]["engines"], "bing")

        # Verify include_answer uses single filtered retrieval_search and never calls answer_query
        with (
            patch(
                "searxng_client.retrieval_search",
                return_value={
                    "schema_version": "1.0",
                    "query": {"original": "fastapi"},
                    "results": [
                        {
                            "id": "src_01",
                            "url": "https://fastapi.tiangolo.com/",
                            "title": "FastAPI",
                            "snippet": "FastAPI is a modern web framework.",
                            "score": 1.0,
                        }
                    ],
                    "markdown": "## Search",
                },
            ) as mock_ret,
            patch("searxng_client.answer_query", side_effect=AssertionError("answer_query must not be called")),
        ):
            ans_resp = mcp_server.process_message(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 51,
                        "method": "tools/call",
                        "params": {
                            "name": "web_search",
                            "arguments": {
                                "query": "fastapi",
                                "mode": "balanced",
                                "include_answer": True,
                                "include_domains": ["fastapi.tiangolo.com"],
                            },
                        },
                    }
                )
            )
        assert ans_resp is not None
        self.assertTrue(mock_ret.call_args.kwargs.get("include_answer"))
        self.assertIn("FastAPI", ans_resp["result"]["structuredContent"].get("answer", ""))

    def test_mcp_web_extract_no_duplicate_on_error_and_forwards_max_length(self) -> None:
        """ISSUE-11: single-URL scrape errors must not re-invoke extract_urls, and extract_urls must receive max_length."""
        with (
            patch(
                "searxng_client.scrape", return_value={"url": "https://example.org/p", "content": "", "error": "422"}
            ),
            patch("searxng_client.extract_urls", side_effect=AssertionError("duplicate request on single-URL error")),
        ):
            err_resp = mcp_server.process_message(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 52,
                        "method": "tools/call",
                        "params": {"name": "web_extract", "arguments": {"url": "https://example.org/p"}},
                    }
                )
            )
        assert err_resp is not None
        self.assertTrue(err_resp["result"]["isError"])

        with patch("searxng_client.extract_urls", return_value={"results": [], "failed_results": []}) as mock_ext:
            mcp_server.process_message(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 53,
                        "method": "tools/call",
                        "params": {
                            "name": "web_extract",
                            "arguments": {
                                "urls": ["https://example.org/a", "https://example.org/b"],
                                "max_length": 1800,
                            },
                        },
                    }
                )
            )
        self.assertEqual(mock_ext.call_args.kwargs.get("max_length"), 1800)

    def test_mcp_web_search_research_schema_conformance(self) -> None:
        with patch(
            "searxng_client.research_query",
            return_value={"report": "Deep synthesis [src_01]", "sources": [{"url": "https://example.org"}]},
        ):
            resp = mcp_server.process_message(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 42,
                        "method": "tools/call",
                        "params": {"name": "web_search", "arguments": {"query": "asyncio", "mode": "research"}},
                    }
                )
            )
        assert resp is not None
        sc = resp["result"]["structuredContent"]
        self.assertEqual(sc["mode"], "research")
        self.assertEqual(sc["query"], "asyncio")
        self.assertIsInstance(sc["results"], list)
        self.assertIn("object", mcp_server._SEARCH_OUTPUT_SCHEMA["properties"]["query"]["type"])

    def test_search_retries_on_429_and_preserves_unresponsive_engines(self) -> None:
        import email.message
        import io
        import urllib.error

        headers_429 = email.message.Message()
        headers_429["Retry-After"] = "0"
        err_429 = urllib.error.HTTPError(
            "http://127.0.0.1:8888/search?q=test",
            429,
            "Too Many Requests",
            headers_429,
            io.BytesIO(b""),
        )
        ok_body = json.dumps(
            {
                "query": "test",
                "results": [{"title": "OK", "url": "https://example.org", "content": "ok", "source": "brave"}],
                "unresponsive_engines": [["bing", "SearxEngineTooManyRequestsException"]],
            }
        ).encode("utf-8")

        class _FakeResp:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                return ok_body

        with (
            patch("searxng_client._safe_urlopen", side_effect=[err_429, _FakeResp()]) as mock_open,
            patch("searxng_client.time.sleep"),
        ):
            res = searxng_client.search("test", base_url="http://127.0.0.1:8888", timeout=5.0)
        self.assertEqual(mock_open.call_count, 2)
        self.assertEqual(len(res["results"]), 1)
        self.assertEqual(res["unresponsive_engines"], [["bing", "SearxEngineTooManyRequestsException"]])


class TestUnit1SearxngClientRegressions(unittest.TestCase):
    """Regression tests for SSRF host checks, duplicate headers, health fallback, and scrape errors."""

    def test_is_link_local_or_metadata_host_variants(self) -> None:
        for bad in (
            "169.254.169.254.",
            "169\u3002254\uff0e169\uff61254",
            "[fe80::1%eth0]",
            "[64:ff9b::169.254.169.254]",
            "[2002:a9fe:a9fe::1]",
            "metadata.google.internal.",
        ):
            self.assertTrue(searxng_client._is_link_local_or_metadata_host(bad), f"Expected blocked: {bad}")
        self.assertFalse(searxng_client._is_link_local_or_metadata_host("example.com"))

    def test_validate_host_and_origin_rejects_duplicates_port_zero_and_origin_parts(self) -> None:
        class _MultiHeaders:
            def __init__(self, pairs: list[tuple[str, str]]) -> None:
                self._pairs = pairs

            def get_all(self, name: str) -> list[str]:
                nl = name.lower()
                return [v for k, v in self._pairs if k.lower() == nl]

            def get(self, name: str, default: str = "") -> str:
                vals = self.get_all(name)
                return vals[0] if vals else default

        self.assertIsNotNone(
            searxng_client.validate_host_and_origin(
                _MultiHeaders([("Host", "127.0.0.1:8888"), ("Host", "evil.example")])
            )
        )
        self.assertIsNotNone(
            searxng_client.validate_host_and_origin(
                _MultiHeaders([("Origin", "http://127.0.0.1:8888"), ("Origin", "https://evil.example")])
            )
        )
        self.assertIsNotNone(
            searxng_client.validate_host_and_origin(
                _MultiHeaders([("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")])
            )
        )
        self.assertIsNotNone(searxng_client.validate_host_and_origin(_MultiHeaders([("Host", "127.0.0.1:0")])))
        self.assertIsNotNone(
            searxng_client.validate_host_and_origin(
                _MultiHeaders([("Host", "127.0.0.1:8888"), ("Origin", "http://user@127.0.0.1:8888")])
            )
        )
        self.assertIsNotNone(
            searxng_client.validate_host_and_origin(
                _MultiHeaders([("Host", "127.0.0.1:8888"), ("Origin", "http://127.0.0.1:8888/path")])
            )
        )
        self.assertIsNotNone(
            searxng_client.validate_host_and_origin(
                _MultiHeaders([("Host", "127.0.0.1:8888"), ("Origin", "http://127.0.0.1:8888?x=1")])
            )
        )
        self.assertIsNotNone(
            searxng_client.validate_host_and_origin(
                _MultiHeaders([("Host", "127.0.0.1:8888"), ("Origin", "http://127.0.0.1:8888#frag")])
            )
        )

    def test_check_health_root_fallback_handles_large_homepage(self) -> None:
        import email.message
        import io
        import urllib.error

        class _BigRootResp:
            status = 200

            def read(self, n: int = -1) -> bytes:
                body = b"x" * 100_000
                return body if n < 0 else body[:n]

            def __enter__(self) -> object:
                return self

            def __exit__(self, *args: object) -> None:
                return None

        err_404 = urllib.error.HTTPError(
            "http://127.0.0.1:8888/healthz", 404, "Not Found", email.message.Message(), io.BytesIO(b"")
        )
        try:
            with patch("searxng_client._safe_urlopen", side_effect=[err_404, _BigRootResp()]):
                ok, msg = searxng_client.check_health(base_url="http://127.0.0.1:8888", timeout=2.0)
        finally:
            err_404.close()
        self.assertTrue(ok, msg)

    def test_scrape_propagates_http200_error_and_http400_blocked_code(self) -> None:
        import email.message
        import io
        import urllib.error

        payload = json.dumps({"url": "https://example.com", "content": "", "error": "upstream failed"}).encode("utf-8")
        with (
            patch("searxng_client._urlopen_with_retry", return_value=payload),
            patch("url_normalizer.is_safe_retrieval_url", return_value=True),
        ):
            res200 = searxng_client.scrape("https://example.com", base_url="http://127.0.0.1:8888", timeout=2.0)
        self.assertEqual(res200.get("error"), "upstream failed")

        hdrs = email.message.Message()
        err_400 = urllib.error.HTTPError(
            "http://127.0.0.1:8888/scrape", 400, "Bad Request", hdrs, io.BytesIO(b'{"error":"blocked"}')
        )
        try:
            with (
                patch("searxng_client._urlopen_with_retry", side_effect=err_400),
                patch("url_normalizer.is_safe_retrieval_url", return_value=True),
            ):
                res400 = searxng_client.scrape("https://example.com", base_url="http://127.0.0.1:8888", timeout=2.0)
        finally:
            err_400.close()
        self.assertEqual(res400.get("error_code"), "blocked")


class TestLayerCFixes(unittest.TestCase):
    """Regression coverage for API client, MCP, and patched upstream security boundaries."""

    def test_post_local_json_retries_transient_without_redirects(self) -> None:
        import urllib.error
        import urllib.request
        from contextlib import nullcontext

        hdrs = email.message.Message()
        err_503 = urllib.error.HTTPError("http://127.0.0.1:8888/api/answer", 503, "Unavailable", hdrs, io.BytesIO(b""))
        ok_body = io.BytesIO(b'{"answer": "ok"}')

        attempts = 0

        def _fake_urlopen(req: Any, *, timeout: float, allow_redirects: bool = True) -> Any:
            nonlocal attempts
            attempts += 1
            self.assertFalse(allow_redirects)
            if attempts == 1:
                raise err_503
            return nullcontext(ok_body)

        try:
            with (
                patch("searxng_client._safe_urlopen", side_effect=_fake_urlopen),
                patch("searxng_client.time.sleep"),
            ):
                res = searxng_client._post_local_json("/api/answer", {"query": "q"}, timeout=5.0)
            self.assertEqual(attempts, 2)
            self.assertEqual(res, {"answer": "ok"})
        finally:
            err_503.close()

    def test_post_local_json_truncates_oversized_upstream_error(self) -> None:
        import urllib.error

        hdrs = email.message.Message()
        huge = json.dumps({"error": "E" * 5000}).encode("utf-8")
        err_400 = urllib.error.HTTPError("http://127.0.0.1:8888/api/answer", 400, "Bad Request", hdrs, io.BytesIO(huge))
        try:
            with patch("searxng_client._safe_urlopen", side_effect=err_400):
                res = searxng_client._post_local_json("/api/answer", {"query": "q"}, timeout=5.0)
            self.assertLess(len(res.get("error", "")), 400)
        finally:
            err_400.close()

    def test_research_query_default_timeout_exceeds_server_budget(self) -> None:
        captured: dict[str, Any] = {}

        def _fake_post(path: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            captured["timeout"] = kwargs.get("timeout")
            return {"report": "ok"}

        with patch("searxng_client._post_local_json", side_effect=_fake_post):
            searxng_client.research_query("python")
        self.assertGreaterEqual(captured["timeout"], 30.0)

    def test_deployed_scrape_and_webui_guards_match_patch_generator(self) -> None:
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        patch_src = (root / "tools" / "apply-patches.py").read_text(encoding="utf-8")
        webapp_src = (root / "python" / "Lib" / "site-packages" / "searx" / "webapp.py").read_text(encoding="utf-8")
        for src in (patch_src, webapp_src):
            self.assertIn("norm_scheme = (parsed.scheme or '').lower()", src)
            self.assertIn("(parsed.scheme or '').lower() not in ('http', 'https')", src)
            self.assertIn(
                "raise RuntimeError('SearXNG Next AI WebUI initialization failed while API key auth is configured')",
                src,
            )

    def test_web_search_mcp_exposes_and_forwards_timeout(self) -> None:
        tool = next(t for t in mcp_server.CONSOLIDATED_TOOLS_DEFINITIONS if t["name"] == "web_search")
        self.assertIn("timeout", tool["inputSchema"]["properties"])

        captured: dict[str, Any] = {}

        class _Client:
            def research_query(self, **kwargs: Any) -> dict[str, Any]:
                captured.update(kwargs)
                return {"report": "ok", "sources": []}

        with patch("mcp_server._build_inprocess_client", return_value=_Client()):
            mcp_server.handle_tools_call(
                1, {"name": "web_search", "arguments": {"query": "python", "mode": "research", "timeout": 45}}
            )
        self.assertEqual(captured.get("timeout"), 45.0)


if __name__ == "__main__":
    unittest.main()
