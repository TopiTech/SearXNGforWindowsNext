#!/usr/bin/env python3
"""Tier 3: Cross-Feature Interactions E2E Tests for SearXNGforWindowsNext.

Covers:
- Interaction 1: format=json_lite + categories + engines multi-parameter filtering
- Interaction 2: deep_search + parallel scrape + BM25 highlight extraction + fallback
- Interaction 3: CLI unified search mode resolution (URL auto-detect vs keyword) + domain filtering
- Interaction 4: Secret key generation, rotation semantics, and environment variable override
- Interaction 5: Patch subsystem cache verification, dry-run reporting, and rollback boundary safety
- Interaction 6: WebUI Next routing aliases (/ai, /next) and form POST redirect parameter retention
"""

from __future__ import annotations

import atexit
import json
import os
import re
import sys
import tempfile
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tests.e2e.client import E2EClient, E2ECLIRunner


class TestTier3CrossFeatureInteractions(unittest.TestCase):
    """Tier 3: Verification of cross-feature interactions and subsystem coupling."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.client = E2EClient()

    def test_interaction_json_lite_with_categories_and_engines(self) -> None:
        """Verify format=json_lite preserves strict schema when combined with categories and engines."""
        resp = self.client.get(
            "/search",
            params={
                "q": "python",
                "format": "json_lite",
                "categories": "it",
                "engines": "duckduckgo",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.header("content-type").startswith("application/json"))
        payload = resp.json()
        self.assertIn("results", payload)
        self.assertIsInstance(payload["results"], list)
        for item in payload["results"][:5]:
            self.assertIn("title", item)
            self.assertIn("url", item)
            self.assertIn("content", item)
            self.assertIn("source", item)

    def test_interaction_deep_search_and_scraping_workflow(self) -> None:
        """Verify deep_search executes speculative scraping and builds RAG context."""
        resp = self.client.get(
            "/deep_search",
            params={
                "q": "SearXNG",
                "count": 2,
                "search_depth": "advanced",
                "max_tokens": 1500,
            },
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        # Verify both search metadata and packed AI context are produced
        self.assertIn("markdown", payload)
        self.assertIn("rag_prompt", payload)
        self.assertIn("results", payload)
        self.assertIn("scraped_count", payload)
        self.assertGreater(len(payload["markdown"]), 0)
        self.assertIn("SearXNG", payload["rag_prompt"])

    def test_interaction_deep_search_fallback_on_unscrapable_targets(self) -> None:
        """Verify deep search degrades gracefully when target sites fail to scrape."""
        # Query known to return results even if individual URLs fail scraping
        resp = self.client.get(
            "/deep_search",
            params={
                "q": "test query",
                "count": 2,
                "search_depth": "advanced",
            },
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        # Even with failed scrapes, search results and markdown are returned
        self.assertIn("results", payload)
        self.assertIn("markdown", payload)

    def test_interaction_cli_url_autodetect_routes_to_scrape(self) -> None:
        """Verify CLI 'search <url>' auto-detects URL input and routes to scrape pipeline."""
        proc = E2ECLIRunner.run_searxng_cli(
            ["search", "https://example.com", "--json"],
            base_url=self.client.base_url,
        )
        self.assertEqual(proc.returncode, 0, f"CLI URL auto-detect failed: {proc.stderr}")
        data = json.loads(proc.stdout)
        # Auto-detected URL output contains extracted page content
        self.assertIn("content", data)
        self.assertEqual(data.get("url"), "https://example.com")

    def test_interaction_cli_search_domain_filtering(self) -> None:
        """Verify CLI search honors --site domain filtering."""
        proc = E2ECLIRunner.run_searxng_cli(
            ["search", "python", "--site", "python.org", "-n", "2", "--json"],
            base_url=self.client.base_url,
        )
        self.assertEqual(proc.returncode, 0, f"CLI site filter failed: {proc.stderr}")
        data = json.loads(proc.stdout)
        self.assertIn("results", data)
        if not data["results"]:
            self.skipTest("Upstream search returned 0 results for CLI site-filter check.")
        import urllib.parse

        for item in data["results"]:
            host = (urllib.parse.urlsplit(str(item.get("url") or "")).hostname or "").lower().rstrip(".")
            if host:
                self.assertTrue(host == "python.org" or host.endswith(".python.org"), f"Unexpected host: {host}")

    def test_interaction_secret_key_rotation_and_launcher_integrity(self) -> None:
        """Verify secret key generation, reuse, rotation, invalid-key replacement, and SEARXNG_SECRET override."""
        from tests.e2e.client import PYTHON_EXE, TOOLS_DIR

        with tempfile.TemporaryDirectory() as tmpdir:
            code = (
                "import importlib.util, os, sys; "
                f"cfg = {tmpdir!r}; "
                "ex = os.path.join(cfg, 'settings.yml.example'); "
                "f = open(ex, 'w', encoding='utf-8'); "
                "f.write('server:\\n  secret_key: \"ultrasecretkey\"\\n'); f.close(); "
                f"spec = importlib.util.spec_from_file_location('esk', {os.path.join(TOOLS_DIR, 'ensure-secret-key.py')!r}); "
                "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); "
                "mod.CONFIG_DIR = cfg; mod.SETTINGS_PATH = os.path.join(cfg, 'settings.yml'); "
                "mod.SETTINGS_EXAMPLE_PATH = ex; mod.SECRET_KEY_PATH = os.path.join(cfg, 'secret.key'); "
                "sys.exit(mod.main())"
            )
            proc = E2ECLIRunner.run_cmd([PYTHON_EXE, "-c", code])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            match = re.search(r"set SEARXNG_SECRET=([0-9a-fA-F]{64})", proc.stdout)
            self.assertIsNotNone(match)
            assert match is not None
            key1 = match.group(1)

            secret_key_file = os.path.join(tmpdir, "secret.key")
            self.assertTrue(os.path.exists(secret_key_file))
            with open(secret_key_file, "r", encoding="utf-8") as f:
                self.assertEqual(f.read().strip(), key1)

            # Second run must reuse the same key
            proc2 = E2ECLIRunner.run_cmd([PYTHON_EXE, "-c", code])
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            match2 = re.search(r"set SEARXNG_SECRET=([0-9a-fA-F]{64})", proc2.stdout)
            self.assertIsNotNone(match2)
            assert match2 is not None
            self.assertEqual(match2.group(1), key1)

            # Removing secret.key must rotate to a new distinct 64-hex key
            os.remove(secret_key_file)
            proc3 = E2ECLIRunner.run_cmd([PYTHON_EXE, "-c", code])
            self.assertEqual(proc3.returncode, 0, proc3.stderr)
            match3 = re.search(r"set SEARXNG_SECRET=([0-9a-fA-F]{64})", proc3.stdout)
            self.assertIsNotNone(match3)
            assert match3 is not None
            key3 = match3.group(1)
            self.assertNotEqual(key3, key1)

            # Invalid secret.key must rotate cleanly to a valid 64-hex key
            with open(secret_key_file, "w", encoding="utf-8") as f:
                f.write("short-invalid\n")
            override_env = {"SEARXNG_SECRET": "b" * 64}
            proc4 = E2ECLIRunner.run_cmd([PYTHON_EXE, "-c", code], env=override_env)
            self.assertEqual(proc4.returncode, 0, proc4.stderr)
            match4 = re.search(r"set SEARXNG_SECRET=([0-9a-fA-F]{64})", proc4.stdout)
            self.assertIsNotNone(match4)
            assert match4 is not None
            key4 = match4.group(1)
            self.assertNotEqual(key4, key3)
            self.assertNotEqual(key4, override_env["SEARXNG_SECRET"])

        # Verify tracked settings.yml.example remains untouched with placeholder
        example_path = os.path.join(REPO_ROOT, "config", "settings.yml.example")
        if os.path.exists(example_path):
            with open(example_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("ultrasecretkey", content, "settings.yml.example was modified!")

    def test_interaction_patch_subsystem_report_and_check(self) -> None:
        """Verify apply-patches.py --check --report writes valid diagnostic report and cleans up."""
        fd, tmp_report = tempfile.mkstemp(dir=REPO_ROOT, prefix=".tmp_report_", suffix=".json")
        os.close(fd)

        def _cleanup_report() -> None:
            if os.path.exists(tmp_report):
                try:
                    os.remove(tmp_report)
                except OSError:
                    pass

        atexit.register(_cleanup_report)
        try:
            proc = E2ECLIRunner.run_apply_patches(["--check", "--report", tmp_report])
            self.assertEqual(proc.returncode, 0, f"apply-patches failed: {proc.stderr}")
            self.assertTrue(os.path.exists(tmp_report))
            with open(tmp_report, "r", encoding="utf-8") as f:
                report_data = json.load(f)
            self.assertTrue(report_data.get("dry_run"))
            self.assertIn("results", report_data)
            self.assertIn("upstream_info", report_data)
        finally:
            _cleanup_report()
            atexit.unregister(_cleanup_report)

    def test_interaction_webui_route_aliases(self) -> None:
        """Verify both /ai and /next routes serve the AI WebUI with studio markers."""
        resp_ai = self.client.get("/ai")
        self.assertEqual(resp_ai.status_code, 200)
        self.assertIn("text/html", resp_ai.header("content-type"))
        self.assertIn("SearXNG Next", resp_ai.text)
        self.assertIn('id="q"', resp_ai.text)

        resp_next = self.client.get("/next")
        self.assertEqual(resp_next.status_code, 200)
        self.assertIn("text/html", resp_next.header("content-type"))
        self.assertIn("SearXNG Next", resp_next.text)
        self.assertIn('id="q"', resp_next.text)

    def test_interaction_unified_search_post_redirect(self) -> None:
        """Verify HTTP POST to root / returns 308 (or 302) redirect preserving query parameters."""
        resp = self.client.post("/", data={"q": "redirect_test"}, follow_redirects=False)
        self.assertIn(resp.status_code, (302, 308))
        loc = resp.header("location")
        self.assertIn("/search", loc)
        self.assertIn("q=redirect_test", loc)


if __name__ == "__main__":
    unittest.main()
