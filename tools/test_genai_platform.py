#!/usr/bin/env python3
"""Comprehensive Tests for Tavily/Exa-Grade GenAI Search Platform Upgrades."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zlib
from typing import Any
from unittest.mock import MagicMock, patch

from flask import Flask

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(TOOLS_DIR)
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import content_extractor
import crawler
import engine_router
import llm_layer
import retrieval_cache
import retrieval_service
import searxng_cli
import semantic_rerank
import telemetry
import webui_next
from retrieval_models import RetrievalResponse, RetrievalResultItem


class TestRetrievalCacheAndTelemetry(unittest.TestCase):
    """Test two-layer SQLite cache, engine weight learning, and Prometheus telemetry."""

    def test_two_layer_cache_and_adaptive_weights(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "cache.db")
            cache = retrieval_cache.RetrievalCache(db_path=db_path, search_ttl_sec=60.0, scrape_ttl_sec=60.0)
            try:
                key = cache.build_search_key("FastAPI lifespan", categories="it", count=5)
                self.assertIsNone(cache.get_search(key))

                payload = {"results": [{"url": "https://fastapi.tiangolo.com", "title": "FastAPI"}]}
                cache.put_search(key, "FastAPI lifespan", payload)
                hit = cache.get_search(key)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertTrue(hit.get("_cache_hit"))
                self.assertEqual(hit["results"][0]["title"], "FastAPI")

                # Error payloads must never be cached
                err_key = cache.build_search_key("broken query")
                cache.put_search(err_key, "broken query", {"error": "502", "results": [{"url": "https://a.com"}]})
                self.assertIsNone(cache.get_search(err_key))

                # Layer 2 page cache + 304 refresh
                cache.put_page(
                    "https://docs.python.org/3/library/asyncio.html?utm_source=x",
                    content="Asyncio guide",
                    markdown="# Asyncio\n\nAsyncio guide",
                    etag='"abc-123"',
                    last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                )
                page = cache.get_page("https://docs.python.org/3/library/asyncio.html")
                self.assertIsNotNone(page)
                assert page is not None
                self.assertEqual(page.etag, '"abc-123"')
                self.assertIn("# Asyncio", page.markdown)

                cache.refresh_page_ttl("https://docs.python.org/3/library/asyncio.html")

                # Engine reliability observation -> weights
                for _ in range(4):
                    cache.record_engine_observation(
                        "duckduckgo", latency_ms=250.0, result_count=8, avg_authority=0.9, failed=False
                    )
                    cache.record_engine_observation(
                        "broken_eng", latency_ms=8000.0, result_count=0, avg_authority=0.2, failed=True
                    )
                weights = cache.get_engine_weights()
                self.assertGreater(weights["duckduckgo"], weights["broken_eng"])

                stats = cache.stats()
                self.assertEqual(stats["search_entries"], 1)
                self.assertEqual(stats["page_entries"], 1)
                cleared = cache.clear()
                self.assertEqual(cleared["search_cleared"], 1)
                self.assertEqual(cleared["pages_cleared"], 1)
            finally:
                cache.close()

    def test_corrupt_cache_db_falls_back_to_memory(self) -> None:
        """A corrupt cache file must degrade to an in-memory cache, never raise on startup."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "corrupt.db")
            with open(db_path, "wb") as f:
                f.write(b"this is not a sqlite database" * 100)

            cache = retrieval_cache.RetrievalCache(db_path=db_path, search_ttl_sec=60.0, scrape_ttl_sec=60.0)
            try:
                self.assertEqual(cache.db_path, ":memory:")
                key = cache.build_search_key("fallback")
                cache.put_search(key, "fallback", {"results": [{"url": "https://example.com"}]})
                hit = cache.get_search(key)
                self.assertIsNotNone(hit)
                assert hit is not None
                self.assertEqual(hit["results"][0]["url"], "https://example.com")
            finally:
                cache.close()

    def test_cache_counters_are_thread_safe(self) -> None:
        """Concurrent misses must not lose telemetry counts (read-modify-write race)."""
        import threading

        cache = retrieval_cache.RetrievalCache(db_path=":memory:", enabled=True)
        try:
            per_thread = 200
            workers = 8

            def worker(worker_id: int) -> None:
                for idx in range(per_thread):
                    cache.get_search(f"missing-{worker_id}-{idx}")

            threads = [threading.Thread(target=worker, args=(n,)) for n in range(workers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(cache.stats()["search_misses"], per_thread * workers)
        finally:
            cache.close()

    def test_telemetry_prometheus_and_snapshot(self) -> None:
        reg = telemetry.TelemetryRegistry()
        reg.record_request("/tavily/search", "deep", 420.5, error=False)
        reg.record_scrape("success")
        reg.record_cache("search_hit")
        snap = reg.snapshot()
        self.assertEqual(snap["requests_total"]["/tavily/search:deep"], 1)
        self.assertEqual(snap["scrape_outcomes"]["success"], 1)
        prom = reg.to_prometheus()
        self.assertIn('searxng_genai_requests_total{endpoint="/tavily/search",mode="deep"} 1', prom)
        self.assertIn("searxng_genai_request_duration_ms_bucket", prom)


class TestContentExtractorAndSemanticRerank(unittest.TestCase):
    """Test Markdown, PDF, ISO date normalization, SimHash, and semantic/MMR reranking."""

    def test_html_markdown_assets_and_dates(self) -> None:
        html = """
        <html lang="en">
          <head>
            <title>Lifespan Events</title>
            <link rel="icon" href="/static/fav.png">
            <script type="application/ld+json">
              {"@context": "https://schema.org", "datePublished": "2026年3月15日", "dateModified": "2026-04-01T10:30:00Z"}
            </script>
          </head>
          <body>
            <article>
              <h1>Lifespan Events</h1>
              <p>Use an async context manager for startup and shutdown logic across FastAPI applications.</p>
              <pre><code class="language-python">async def lifespan(app):
    yield</code></pre>
              <table><tr><th>Hook</th><th>Phase</th></tr><tr><td>yield</td><td>startup/shutdown</td></tr></table>
              <img src="/img/diagram.png" alt="diag">
              <a href="/docs/events">More docs</a>
            </article>
          </body>
        </html>
        """
        extracted = content_extractor.extract_html_content(
            html, url="https://fastapi.tiangolo.com/events", output_format="markdown", include_images=True
        )
        self.assertIn("Lifespan Events", extracted["markdown"])
        self.assertIn("yield", extracted["markdown"])
        self.assertEqual(extracted["favicon"], "https://fastapi.tiangolo.com/static/fav.png")
        self.assertIn("https://fastapi.tiangolo.com/img/diagram.png", extracted["images"])
        self.assertIn("https://fastapi.tiangolo.com/docs/events", extracted["links"])

        pub_iso, mod_iso = content_extractor.extract_jsonld_dates(html)
        self.assertEqual(pub_iso, "2026-03-15T00:00:00Z")
        self.assertEqual(mod_iso, "2026-04-01T10:30:00Z")
        self.assertEqual(
            content_extractor.extract_date_from_url("https://blog.example.com/2025/11/09/release-notes"),
            "2025-11-09T00:00:00Z",
        )

    def test_html_title_extraction(self) -> None:
        """The <title> (or og:title fallback) must be exposed by the shared extractor."""
        html = "<html><head><title>  FastAPI &amp; Lifespan\n Events </title></head><body>x</body></html>"
        self.assertEqual(content_extractor.extract_html_title(html), "FastAPI & Lifespan Events")
        self.assertEqual(content_extractor.extract_html_title("<title>First</title><title>Second</title>"), "First")
        self.assertEqual(
            content_extractor.extract_html_title('<meta property="og:title" content="  Open Graph  Title ">'),
            "Open Graph Title",
        )
        self.assertEqual(content_extractor.extract_html_title("<body>no title here</body>"), "")
        self.assertEqual(content_extractor.extract_html_title(""), "")

        extracted = content_extractor.extract_html_content(html, url="https://example.org/")
        self.assertEqual(extracted["title"], "FastAPI & Lifespan Events")
        self.assertEqual(content_extractor.extract_html_content("")["title"], "")

    def test_pdf_extraction_stdlib_flate(self) -> None:
        stream_content = zlib.compress(b"BT /F1 12 Tf 72 720 Td (SearXNG GenAI PDF Retrieval) Tj ET")
        pdf_bytes = (
            b"%PDF-1.4\n1 0 obj\n<< /Length "
            + str(len(stream_content)).encode()
            + b" >>\nstream\n"
            + stream_content
            + b"\nendstream\n%%EOF"
        )
        self.assertTrue(content_extractor.is_pdf_payload(pdf_bytes, "application/pdf", "https://example.org/spec.pdf"))
        text = content_extractor.extract_pdf_text(pdf_bytes)
        self.assertIn("SearXNG GenAI PDF Retrieval", text)

    def test_simhash_near_duplicate_detection(self) -> None:
        doc_a = "SearXNG for Windows Next provides local GenAI retrieval with BM25, RRF, and SSRF protection across multiple search engines."
        doc_b = "SearXNG for Windows Next provides local GenAI retrieval with BM25, RRF, and SSRF protection across multiple search engines!"
        doc_c = "PostgreSQL HNSW vector indexes accelerate approximate nearest neighbor search in production databases."
        fp_a = content_extractor.compute_simhash(doc_a)
        fp_b = content_extractor.compute_simhash(doc_b)
        fp_c = content_extractor.compute_simhash(doc_c)
        self.assertLessEqual(content_extractor.hamming_distance(fp_a, fp_b), 4)
        self.assertGreater(content_extractor.hamming_distance(fp_a, fp_c), 10)

    def test_malformed_byo_embeddings_response_degrades(self) -> None:
        """A non-dict row in an embeddings response must not crash scoring."""
        reranker = semantic_rerank.SemanticReranker(
            config=semantic_rerank.SemanticConfig(embed_base_url="http://127.0.0.1:9/v1")
        )
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({"data": [None, "bad", {"embedding": "x"}]}).encode("utf-8")
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = mock_resp
            scores = reranker.score_texts("asyncio runner", ["asyncio runner guide", "cooking recipe"])
        self.assertEqual(len(scores), 2)
        self.assertTrue(all(0.0 <= s <= 1.0 for s in scores))
        self.assertGreater(scores[0], scores[1])

    def test_semantic_proximity_and_mmr(self) -> None:
        tight = "FastAPI lifespan context manager handles startup and shutdown cleanly."
        scattered = "FastAPI is a framework. " + ("unrelated filler words here. " * 20) + "Shutdown happens later."
        self.assertGreater(
            semantic_rerank.compute_span_proximity("FastAPI lifespan shutdown", tight),
            semantic_rerank.compute_span_proximity("FastAPI lifespan shutdown", scattered),
        )
        reranker = semantic_rerank.SemanticReranker()
        scores = reranker.score_texts(
            "非同期タスク例外処理", ["Python asyncio TaskGroup 例外処理 ExceptionGroup", "料理のレシピ手順"]
        )
        self.assertGreater(scores[0], scores[1])

        mmr_items = [
            {"id": "1", "score": 0.95, "text": "FastAPI lifespan asynccontextmanager setup guide"},
            {"id": "2", "score": 0.94, "text": "FastAPI lifespan asynccontextmanager setup tutorial"},
            {"id": "3", "score": 0.85, "text": "FastAPI testing lifespan events with TestClient"},
        ]
        selected = semantic_rerank.apply_mmr_diversity(
            mmr_items,
            score_getter=lambda x: x["score"],
            text_getter=lambda x: x["text"],
            limit=2,
            lambda_param=0.70,
        )
        self.assertEqual([s["id"] for s in selected], ["1", "3"])


class TestRetrievalServiceAndRouting(unittest.TestCase):
    """Test parallel execution, Round 2 gap search, max_response_bytes enforcement, and vertical routing."""

    def test_vertical_routing_and_max_response_bytes(self) -> None:
        route_paper = engine_router.resolve_vertical_route(category="research paper", query_text="colbert")
        self.assertEqual(route_paper.vertical, "academic")
        self.assertGreater(engine_router.compute_vertical_boost("https://arxiv.org/abs/2004.12832", route_paper), 0.0)

        long_items = [
            RetrievalResultItem(id=f"src_{i:02d}", title=f"Doc {i}", url=f"https://example.org/{i}", snippet="X" * 2000)
            for i in range(1, 6)
        ]
        resp = RetrievalResponse(results=long_items)
        retrieval_service.RetrievalService._enforce_max_response_bytes(resp, 2500)
        serialized = json.dumps(resp.to_dict(), ensure_ascii=False).encode("utf-8")
        self.assertLessEqual(len(serialized), 2500)
        self.assertTrue(resp.partial)

    def test_deep_mode_round2_gap_search_and_date_filter(self) -> None:
        calls: list[str] = []

        def fake_search(**kwargs: Any) -> dict[str, Any]:
            q = str(kwargs.get("query") or "")
            calls.append(q)
            if len(calls) == 1:
                # Thin single result triggers Round 2 gap search in deep mode
                return {
                    "results": [
                        {
                            "url": "https://docs.python.org/3/library/asyncio.html",
                            "title": "Asyncio Docs",
                            "content": "Asyncio core reference.",
                            "published_date": "2026-02-01",
                            "engine": "duckduckgo",
                        }
                    ]
                }
            return {
                "results": [
                    {
                        "url": "https://github.com/python/cpython",
                        "title": "CPython Repo",
                        "content": "CPython asyncio implementation.",
                        "published_date": "2020-01-01",
                        "engine": "github",
                    }
                ]
            }

        svc = retrieval_service.RetrievalService(search_func=fake_search)
        resp = svc.search(query="python asyncio architecture", mode="deep", start_date="2025-01-01")
        self.assertGreaterEqual(len(calls), 2)
        urls = [r.url for r in resp.results]
        self.assertIn("https://docs.python.org/3/library/asyncio.html", urls)
        # 2020 result filtered out by start_date=2025-01-01
        self.assertNotIn("https://github.com/python/cpython", urls)


class TestCrawlerAndLLMLayer(unittest.TestCase):
    """Test SSRF-safe map/crawl/findSimilar and optional BYO-LLM + extractive grounding."""

    def test_map_crawl_and_find_similar(self) -> None:
        pages = {
            "https://docs.example.org/": {
                "content": "Welcome to Docs",
                "raw_html": (
                    "<html><body><h1>Docs</h1>"
                    '<a href="/guide/install">Install</a>'
                    '<a href="/blog/news">Blog</a>'
                    '<a href="http://127.0.0.1/secret">Private</a>'
                    "</body></html>"
                ),
            },
            "https://docs.example.org/guide/install": {
                "content": "# Install\n\nRun pip install example-pkg to begin.",
                "raw_html": "<html><body><h1>Install</h1><p>Run pip install example-pkg to begin.</p></body></html>",
            },
            "https://docs.example.org/blog/news": {
                "content": "Blog update",
                "raw_html": "<html><body><p>Blog update</p></body></html>",
            },
        }

        def fake_scrape(url: str, **kwargs: Any) -> dict[str, Any]:
            return pages.get(url.rstrip("/") if url != "https://docs.example.org/" else url, {"error": "404"})

        def _test_ssrf_guard(u: str, resolve_dns: bool = False) -> bool:
            _ = resolve_dns
            return u.startswith("https://") and "127.0.0.1" not in u and "169.254." not in u

        with patch("crawler.is_safe_retrieval_url", side_effect=_test_ssrf_guard):
            mapped = crawler.map_site(
                "https://docs.example.org/",
                scrape_func=fake_scrape,
                select_paths=[r"^/$", r"^/guide"],
            )
            self.assertIn("https://docs.example.org/guide/install", mapped["results"])
            self.assertNotIn("http://127.0.0.1/secret", mapped["results"])
            self.assertNotIn("https://docs.example.org/blog/news", mapped["results"])

            crawled = crawler.crawl_site(
                "https://docs.example.org/",
                scrape_func=fake_scrape,
                instructions="how to install package",
                select_paths=[r"^/guide"],
            )
            self.assertEqual(len(crawled["results"]), 1)
            self.assertIn("pip install", crawled["results"][0]["raw_content"])

        # Real SSRF seed URL must be blocked without mock
        blocked_map = crawler.map_site("http://169.254.169.254/latest/meta-data", scrape_func=fake_scrape)
        self.assertIn("error", blocked_map)

        def fake_search(**kwargs: Any) -> dict[str, Any]:
            return {
                "results": [
                    {"url": "https://docs.example.org/guide/install", "title": "Seed", "content": "pip install"},
                    {
                        "url": "https://alt.example.net/guide",
                        "title": "Alternative Pkg Guide",
                        "content": "Alternative install package guide",
                    },
                ]
            }

        with patch("crawler.is_safe_retrieval_url", return_value=True):
            sim_resp = crawler.find_similar(
                "https://docs.example.org/guide/install",
                search_func=fake_search,
                scrape_func=fake_scrape,
                exclude_source_domain=True,
            )
        self.assertEqual([r.url for r in sim_resp.results], ["https://alt.example.net/guide"])

    def test_find_similar_degrades_when_seed_scrape_raises(self) -> None:
        """A failing seed scrape must degrade to a keyword query, not raise."""

        def raising_scrape(url: str, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("seed backend exploded")

        def fake_search(**kwargs: Any) -> dict[str, Any]:
            return {
                "results": [
                    {
                        "url": "https://alt.example.net/guide",
                        "title": "Alternative Package Guide",
                        "content": "Alternative install package guide",
                    }
                ]
            }

        with patch("crawler.is_safe_retrieval_url", return_value=True):
            resp = crawler.find_similar(
                "https://docs.example.org/guide/install",
                search_func=fake_search,
                scrape_func=raising_scrape,
                exclude_source_domain=True,
            )
        self.assertEqual([r.url for r in resp.results], ["https://alt.example.net/guide"])
        self.assertTrue(any("Seed page extraction failed" in w for w in resp.warnings))

    def test_find_similar_derives_seed_title_from_html(self) -> None:
        """The seed signature must use the shared <title> extractor, not a private regex."""
        captured: list[str] = []

        def fake_scrape(url: str, **kwargs: Any) -> dict[str, Any]:
            return {
                "content": "Asyncio runners execute the main coroutine.",
                "raw_html": "<html><head><title>Asyncio Runners &amp; Event Loops</title></head><body>x</body></html>",
            }

        def fake_search(**kwargs: Any) -> dict[str, Any]:
            captured.append(str(kwargs.get("query") or ""))
            return {"results": []}

        with patch("crawler.is_safe_retrieval_url", return_value=True):
            crawler.find_similar(
                "https://docs.example.org/asyncio",
                search_func=fake_search,
                scrape_func=fake_scrape,
            )
        self.assertTrue(captured)
        self.assertIn("Asyncio Runners & Event Loops", captured[0])

    def test_research_elapsed_uses_a_single_clock(self) -> None:
        """run_research() must not mix time.monotonic() with time.perf_counter()."""

        class StubService:
            def search(self, **kwargs: Any) -> RetrievalResponse:
                return RetrievalResponse(
                    results=[
                        RetrievalResultItem(
                            id="src_01",
                            title="Asyncio Runners",
                            url="https://docs.python.org/3/library/asyncio-runner.html",
                            snippet="asyncio.run() executes the main coroutine and closes the event loop.",
                        )
                    ]
                )

        layer = llm_layer.OptionalLLMLayer(llm_layer.LLMConfig(enabled=False))
        with (
            patch(
                "llm_layer.time.monotonic",
                side_effect=[1000.0, 1000.0, 1000.25],
            ),
            patch("llm_layer.time.perf_counter", side_effect=AssertionError("mixed clock")),
        ):
            res = layer.run_research("asyncio runners", retrieval_service=StubService(), max_rounds=1, max_results=2)
        self.assertGreaterEqual(res["elapsed_ms"], 0.0)
        self.assertAlmostEqual(float(res["elapsed_ms"]), 250.0, places=1)

    def test_llm_layer_extractive_and_mocked_byo_llm(self) -> None:
        item = RetrievalResultItem(
            id="src_01",
            title="FastAPI Lifespan",
            url="https://fastapi.tiangolo.com/advanced/events/",
            score=0.95,
            snippet="FastAPI uses @asynccontextmanager for lifespan startup and shutdown.",
        )
        # Default OFF extractive fallback
        off_llm = llm_layer.OptionalLLMLayer(llm_layer.LLMConfig(enabled=False))
        extractive = off_llm.synthesize_answer("How does FastAPI lifespan work?", [item])
        self.assertEqual(extractive["answer_mode"], "extractive")
        self.assertIn("[src_01]", extractive["answer"])

        # Enabled BYO-LLM verifies citations and drops hallucinated [src_99]
        on_llm = llm_layer.OptionalLLMLayer(llm_layer.LLMConfig(enabled=True, base_url="http://localhost:11434/v1"))
        with patch.object(
            on_llm,
            "_chat_completion",
            return_value="Use asynccontextmanager [src_01]. Fake claim [src_99].",
        ):
            synth = on_llm.synthesize_answer("How does FastAPI lifespan work?", [item])
        self.assertEqual(synth["answer_mode"], "llm")
        self.assertIn("[src_01]", synth["answer"])
        self.assertNotIn("[src_99]", synth["answer"])
        self.assertEqual(synth["citations"], ["src_01"])


class TestCompatAPIsAndMCPHttp(unittest.TestCase):
    """Test Tavily/Exa Flask endpoints, API key auth, /metrics, /mcp HTTP, and CLI subcommands."""

    def setUp(self) -> None:
        self.app = Flask(__name__)
        webui_next.register_next_webui(self.app, None)
        self.client = self.app.test_client()

    def test_tavily_and_exa_routes(self) -> None:
        mock_search_res = {
            "results": [
                {
                    "url": "https://docs.python.org/3/library/asyncio.html",
                    "title": "asyncio Documentation",
                    "content": "asyncio provides async/await concurrency primitives.",
                    "engine": "duckduckgo",
                    "published_date": "2026-01-10",
                }
            ]
        }
        mock_scrape_res = {
            "url": "https://docs.python.org/3/library/asyncio.html",
            "content": "# asyncio\n\n## Runners\nasyncio.run() runs the main coroutine.",
            "markdown": "# asyncio\n\n## Runners\nasyncio.run() runs the main coroutine.",
            "raw_html": "<html><head><title>Asyncio Runners</title></head><body><p>x</p></body></html>",
            "images": ["https://docs.python.org/_static/py.png"],
            "favicon": "https://docs.python.org/favicon.ico",
        }

        with (
            patch.object(webui_next, "_search_in_process", return_value=mock_search_res),
            patch.object(webui_next, "_scrape_url_direct", return_value=mock_scrape_res),
        ):
            r_tav = self.client.post(
                "/tavily/search",
                json={
                    "query": "python asyncio",
                    "search_depth": "advanced",
                    "include_answer": True,
                    "include_raw_content": True,
                    "include_images": True,
                    "include_favicon": True,
                    "auto_parameters": True,
                },
            )
            self.assertEqual(r_tav.status_code, 200)
            d_tav = r_tav.get_json()
            self.assertEqual(d_tav["query"], "python asyncio")
            self.assertTrue(d_tav["answer"])
            self.assertIn("auto_parameters", d_tav)
            self.assertEqual(d_tav["results"][0]["favicon"], "https://docs.python.org/favicon.ico")
            self.assertIn("asyncio.run()", d_tav["results"][0]["raw_content"])

            r_exa = self.client.post(
                "/exa/search",
                json={"query": "python asyncio", "contents": {"text": True, "highlights": True, "summary": True}},
            )
            self.assertEqual(r_exa.status_code, 200)
            d_exa = r_exa.get_json()
            self.assertEqual(d_exa["resolvedSearchType"], "hybrid")
            self.assertIn("highlights", d_exa["results"][0])
            self.assertIn("summary", d_exa["results"][0])

            r_cnt = self.client.post(
                "/exa/contents",
                json={"urls": ["https://93.184.216.34/doc"], "text": True},
            )
            self.assertEqual(r_cnt.status_code, 200)
            d_cnt = r_cnt.get_json()
            self.assertEqual(d_cnt["results"][0]["title"], "Asyncio Runners")

            r_ext = self.client.post(
                "/tavily/extract",
                json={"urls": ["https://93.184.216.34/doc", "http://127.0.0.1/admin"]},
            )
            self.assertEqual(r_ext.status_code, 200)
            d_ext = r_ext.get_json()
            self.assertEqual(len(d_ext["results"]), 1)
            self.assertEqual(len(d_ext["failed_results"]), 1)

            r_ans = self.client.post("/exa/answer", json={"query": "what is asyncio.run?"})
            self.assertEqual(r_ans.status_code, 200)
            self.assertIn("[src_01]", r_ans.get_json()["answer"])

            r_res = self.client.post("/api/research", json={"query": "python asyncio runners", "max_rounds": 1})
            self.assertEqual(r_res.status_code, 200)
            self.assertIn("report", r_res.get_json())

    def test_optional_api_key_auth_and_metrics_and_mcp_http(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_API_KEY": "secret-token-123"}):
            unauth = self.client.post("/tavily/search", json={"query": "test"})
            self.assertEqual(unauth.status_code, 401)
            wrong = self.client.post("/tavily/search", json={"query": "test"}, headers={"X-API-Key": "wrong"})
            self.assertEqual(wrong.status_code, 401)
            with patch.object(webui_next, "_search_in_process", return_value={"results": []}):
                authed = self.client.post(
                    "/tavily/search",
                    json={"query": "test"},
                    headers={"Authorization": "Bearer secret-token-123"},
                )
            self.assertEqual(authed.status_code, 200)

        m_resp = self.client.get("/metrics")
        self.assertEqual(m_resp.status_code, 200)
        self.assertIn("searxng_genai_requests_total", m_resp.get_data(as_text=True))

        # Streamable HTTP MCP consolidated tool list & call
        mcp_list = self.client.post(
            "/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}),
            content_type="application/json",
        )
        self.assertEqual(mcp_list.status_code, 200)
        names = [t["name"] for t in mcp_list.get_json()["result"]["tools"]]
        self.assertEqual(names, ["web_search", "web_extract", "web_crawl", "find_similar"])

        with patch(
            "searxng_client.retrieval_search",
            return_value={
                "schema_version": "1.0",
                "query": {"original": "test"},
                "results": [],
                "markdown": "## Search",
            },
        ):
            mcp_call = self.client.post(
                "/mcp",
                data=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "web_search", "arguments": {"query": "test", "mode": "fast"}},
                    }
                ),
                content_type="application/json",
            )
        self.assertEqual(mcp_call.status_code, 200)
        self.assertIn("structuredContent", mcp_call.get_json()["result"])

    def test_livecrawl_value_is_clamped_before_telemetry(self) -> None:
        """Unknown livecrawl strings must not create unbounded telemetry labels."""
        import compat_api

        self.assertEqual(compat_api._normalize_livecrawl("bogus-value"), "preferred")
        self.assertEqual(compat_api._normalize_livecrawl(None), "preferred")
        self.assertEqual(compat_api._normalize_livecrawl("  "), "preferred")
        self.assertEqual(compat_api._normalize_livecrawl("ALWAYS"), "always")
        self.assertEqual(compat_api._normalize_livecrawl(" never "), "never")

    def test_cli_new_subcommands(self) -> None:
        with patch(
            "searxng_client.extract_urls", return_value={"results": [{"url": "https://a.com", "raw_content": "ok"}]}
        ):
            rc = searxng_cli.main(["extract", "https://a.com", "--json"])
            self.assertEqual(rc, 0)
        with patch(
            "searxng_client.map_url", return_value={"base_url": "https://a.com", "results": ["https://a.com/1"]}
        ):
            rc = searxng_cli.main(["map", "https://a.com", "--json"])
            self.assertEqual(rc, 0)
        with patch("searxng_client.answer_query", return_value={"answer": "yes [src_01]", "citations": []}):
            rc = searxng_cli.main(["answer", "is it ok?", "--json"])
            self.assertEqual(rc, 0)
        with patch("searxng_client.research_query", return_value={"report": "report", "sources": []}):
            rc = searxng_cli.main(["research", "topic", "--json"])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
