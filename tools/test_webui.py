#!/usr/bin/env python3
"""Comprehensive regression test suite for SearXNG Next WebUI & Accessibility Compliance.

Validates:
1. Form control labels & ARIA attributes on general settings selects (F3.1).
2. Skip-to-content link markup & CSS rules (F3.2).
3. Tablist roving tabindex pattern on .nav-tabs, .ctx-tab, and .settings-subtab (F3.3).
4. Classic mode scrape drawer button aria-expanded & aria-controls attributes (F3.4).
5. Category filter chips aria-pressed toggle state (F3.5).
6. Empty query user notice with toast & input focus (F3.6).
7. Light theme amber contrast ratio >= 4.5:1 (WCAG 2.1 AA) (F3.7).
8. Responsive 320px engines grid reflow CSS rule (F3.8).
9. Form POST parameter retention on 302 redirect (F3.9).
10. Scraper client keepalive connection pooling disabled (F3.10 / hardening).
11. Test runner Ruff executable fallback check (F3.10).
12. Smoke test harness /api/settings/engines live assertions (F3.11).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import types
import unittest
import urllib.parse
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from flask import Flask, Response

# Ensure tools directory is in sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import webui_next


def _reset_rate_buckets() -> None:
    """Clear shared rate-limit buckets safely under _RATELOCK."""
    with webui_next._RATELOCK:
        webui_next._RATE_BUCKETS.clear()


class FakeSearxEnginesModule(types.ModuleType):
    """Minimal `searx.engines` stand-in exposing the engine registry dict."""

    engines: dict[str, object]


class _HTMLTagCollector(HTMLParser):
    """Minimal HTML parser to collect tags, attributes, and relationships."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.labels: dict[str, str] = {}  # for_id -> text or element exists
        self.selects: dict[str, dict[str, str]] = {}  # id -> attrs
        self._current_label_for: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_dict = {k: (v or "") for k, v in attrs}
        self.tags.append((tag, attr_dict))

        if tag == "label" and "for" in attr_dict:
            self._current_label_for = attr_dict["for"]
            self.labels[attr_dict["for"]] = ""
        elif tag == "select" and "id" in attr_dict:
            self.selects[attr_dict["id"]] = attr_dict

    def handle_endtag(self, tag: str) -> None:
        if tag == "label":
            self._current_label_for = None


class TestWebUIAccessibilityFormControls(unittest.TestCase):
    """Test accessibility labeling and attributes on settings form controls (F3.1)."""

    def setUp(self) -> None:
        self.parser = _HTMLTagCollector()
        self.parser.feed(webui_next.AI_WORKSPACE_HTML)

    def test_settings_selects_have_explicit_labels_and_aria_labels(self) -> None:
        target_select_ids = [
            "pref-default-mode",
            "pref-safesearch",
            "pref-default-count",
            "pref-default-tokens",
        ]
        for select_id in target_select_ids:
            with self.subTest(select_id=select_id):
                # 1. Select element must exist with matching ID
                self.assertIn(
                    select_id,
                    self.parser.selects,
                    f"Select with id='{select_id}' not found in HTML",
                )
                select_attrs = self.parser.selects[select_id]

                # 2. An explicit <label for="<id>"> must exist
                self.assertIn(
                    select_id,
                    self.parser.labels,
                    f"No <label for='{select_id}'> found in HTML",
                )

                # 3. Select must have an aria-label for assistive tech
                self.assertTrue(
                    select_attrs.get("aria-label"),
                    f"Select #{select_id} lacks aria-label attribute",
                )

    def test_search_input_has_accessible_name(self) -> None:
        q_match = re.search(r'<input[^>]*id=["\']q["\'][^>]*>', webui_next.AI_WORKSPACE_HTML)
        self.assertIsNotNone(q_match, "Search input #q not found")
        assert q_match is not None
        tag_str = q_match.group(0)
        self.assertIn('aria-label="', tag_str)


class TestWebUISkipToContentLink(unittest.TestCase):
    """Test presence and styling of skip-to-content link (F3.2)."""

    def test_skip_link_element_in_body(self) -> None:
        body_match = re.search(
            r"<body>\s*(<a[^>]+class=[\"'][^\"']*skip-link[^\"']*[\"'][^>]*>.*?</a>)",
            webui_next.AI_WORKSPACE_HTML,
            re.DOTALL,
        )
        self.assertIsNotNone(body_match, "Skip link not found immediately inside <body>")
        assert body_match is not None
        link_html = body_match.group(1)
        self.assertIn('href="#q"', link_html, "Skip link must point to #q")

    def test_skip_link_css_positioning_and_focus(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(".skip-link {", html)
        self.assertIn("top: -999px", html)
        self.assertIn(".skip-link:focus {", html)
        self.assertIn("top: 1rem", html)


class TestWebUITablistRovingTabindex(unittest.TestCase):
    """Test WAI-ARIA tablist roving tabindex initialization and JS handling (F3.3)."""

    def test_nav_tabs_markup_roving_tabindex(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        nav_tablist_match = re.search(
            r'<nav[^>]*>\s*<div[^>]*class=["\'][^"\']*nav-tabs[^"\']*["\'][^>]*role=["\']tablist["\'][^>]*>(.*?)</div>\s*</nav>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(nav_tablist_match, "nav-tabs tablist not found")
        assert nav_tablist_match is not None
        tabs_html = nav_tablist_match.group(1)

        active_tab_match = re.search(
            r'<button[^>]*class=["\'][^"\']*active[^"\']*["\'][^>]*tabindex=["\']0["\']',
            tabs_html,
        )
        self.assertIsNotNone(active_tab_match, "Active nav-tab must have tabindex='0'")

        inactive_tab_matches = re.findall(
            r'<button[^>]*class=["\']nav-tab(?!\s*active)[^"\']*["\'][^>]*tabindex=["\']-1["\']',
            tabs_html,
        )
        self.assertGreaterEqual(len(inactive_tab_matches), 3, "All inactive nav-tabs must have tabindex='-1'")

    def test_context_tabs_markup_roving_tabindex(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        ctx_tablist_match = re.search(
            r'<div[^>]*class=["\'][^"\']*context-tabs[^"\']*["\'][^>]*role=["\']tablist["\'][^>]*>(.*?)</div>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(ctx_tablist_match, "context-tabs tablist not found")
        assert ctx_tablist_match is not None
        tabs_html = ctx_tablist_match.group(1)

        self.assertRegex(tabs_html, r'<button[^>]*class=["\'][^"\']*active[^"\']*["\'][^>]*tabindex=["\']0["\']')
        inactive_matches = re.findall(
            r'<button[^>]*class=["\']ctx-tab(?!\s*active)[^"\']*["\'][^>]*tabindex=["\']-1["\']',
            tabs_html,
        )
        self.assertGreaterEqual(len(inactive_matches), 3)

    def test_settings_subtabs_markup_roving_tabindex(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        subtabs_match = re.search(
            r'<div[^>]*class=["\'][^"\']*settings-subtabs[^"\']*["\'][^>]*role=["\']tablist["\'][^>]*>(.*?)</div>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(subtabs_match, "settings-subtabs tablist not found")
        assert subtabs_match is not None
        subtabs_html = subtabs_match.group(1)

        self.assertRegex(
            subtabs_html,
            r'id=["\']subtab-engines-btn["\']',
        )
        self.assertRegex(
            subtabs_html,
            r'class=["\'][^"\']*settings-subtab active[^"\']*["\'][^>]*tabindex=["\']0["\']',
        )
        self.assertRegex(
            subtabs_html,
            r'id=["\']subtab-general-btn["\']',
        )
        self.assertRegex(
            subtabs_html,
            r'id=["\']subtab-general-btn["\'][^>]*tabindex=["\']-1["\']|tabindex=["\']-1["\'][^>]*id=["\']subtab-general-btn["\']',
        )

    def test_javascript_tab_switching_updates_roving_tabindex(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML

        # 1. setMode updates tabindex
        set_mode_match = re.search(r"function setMode\(mode\)\s*\{(.*?)\n\s{6}\}", html, re.DOTALL)
        self.assertIsNotNone(set_mode_match, "setMode function not found in JS")
        assert set_mode_match is not None
        set_mode_body = set_mode_match.group(1)
        self.assertIn("t.setAttribute('tabindex', isSelected ? '0' : '-1')", set_mode_body)

        # 2. selectCtxTab updates tabindex
        select_ctx_match = re.search(r"function selectCtxTab\(ctxName\)\s*\{(.*?)\n\s{6}\}", html, re.DOTALL)
        self.assertIsNotNone(select_ctx_match, "selectCtxTab function not found in JS")
        assert select_ctx_match is not None
        select_ctx_body = select_ctx_match.group(1)
        self.assertIn("t.setAttribute('tabindex', isSelected ? '0' : '-1')", select_ctx_body)

        # 3. selectSettingsSubtab updates tabindex
        select_subtab_match = re.search(r"function selectSettingsSubtab\(name\)\s*\{(.*?)\n\s{6}\}", html, re.DOTALL)
        self.assertIsNotNone(select_subtab_match, "selectSettingsSubtab function not found in JS")
        assert select_subtab_match is not None
        subtab_body = select_subtab_match.group(1)
        self.assertIn("engBtn.setAttribute('tabindex', '0')", subtab_body)
        self.assertIn("genBtn.setAttribute('tabindex', '-1')", subtab_body)
        self.assertIn("genBtn.setAttribute('tabindex', '0')", subtab_body)
        self.assertIn("engBtn.setAttribute('tabindex', '-1')", subtab_body)


class TestWebUIClassicScrapeDrawer(unittest.TestCase):
    """Test classic mode scrape drawer ARIA attributes (F3.4)."""

    def test_classic_scrape_button_aria_attributes_in_js(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        render_classic_match = re.search(
            r"function renderClassicSearchResults\(.*?\{(.*?)\n\s{6}function",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(render_classic_match, "renderClassicSearchResults not found")
        assert render_classic_match is not None
        body = render_classic_match.group(1)

        # Initial ARIA setup
        self.assertIn("scrapeBtn.setAttribute('aria-expanded', 'false')", body)
        self.assertIn("scrapeBtn.setAttribute('aria-controls', drawerId)", body)
        self.assertIn("d.id = drawerId", body)

        # On toggle
        self.assertIn("scrapeBtn.setAttribute('aria-expanded', isHidden ? 'true' : 'false')", body)
        self.assertIn("scrapeBtn.setAttribute('aria-expanded', 'true')", body)


class TestWebUICategoryChips(unittest.TestCase):
    """Test category chips aria-pressed attributes (F3.5)."""

    def test_initial_html_category_chips_aria_pressed(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        chips_container_match = re.search(
            r'<div[^>]*id=["\']classic-cat-chips["\'][^>]*>(.*?)</div>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(chips_container_match, "#classic-cat-chips container not found")
        assert chips_container_match is not None
        chips_html = chips_container_match.group(1)

        active_chip = re.search(
            r'<button[^>]*class=["\'][^"\']*active[^"\']*["\'][^>]*aria-pressed=["\']true["\']',
            chips_html,
        )
        self.assertIsNotNone(active_chip, "Active cat-btn must have aria-pressed='true'")

        inactive_chips = re.findall(
            r'<button[^>]*class=["\']cat-btn(?!\s*active)[^"\']*["\'][^>]*aria-pressed=["\']false["\']',
            chips_html,
        )
        self.assertGreaterEqual(len(inactive_chips), 7, "All inactive cat-btns must have aria-pressed='false'")

    def test_js_category_chips_aria_pressed_updates(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML

        # Click handler in classic mode
        self.assertIn("b.setAttribute('aria-pressed', 'false');", html)
        self.assertIn("btn.setAttribute('aria-pressed', 'true');", html)

        # Settings dynamic category chips
        self.assertIn("allBtn.setAttribute('aria-pressed', 'true');", html)
        self.assertIn("b.setAttribute('aria-pressed', 'false');", html)

        # URL initialization
        self.assertIn("b.setAttribute('aria-pressed', isCurrent ? 'true' : 'false');", html)


class TestWebUIEmptyQueryNotice(unittest.TestCase):
    """Test user feedback on empty query submission (F3.6)."""

    def test_execute_current_action_empty_query_feedback(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        exec_match = re.search(r"function executeCurrentAction\(\)\s*\{(.*?)\n\s{6}\}", html, re.DOTALL)
        self.assertIsNotNone(exec_match, "executeCurrentAction function not found")
        assert exec_match is not None
        body = exec_match.group(1)

        self.assertIn("showToast('検索キーワードまたはURLを入力してください');", body)
        self.assertIn("document.getElementById('q').focus();", body)
        self.assertIn("return;", body)


class TestWebUIColorContrast(unittest.TestCase):
    """Test light theme amber contrast ratio (F3.7)."""

    @staticmethod
    def _relative_luminance(hex_color: str) -> float:
        """Calculate relative luminance according to WCAG 2.1 specs."""
        hex_clean = hex_color.lstrip("#")
        r, g, b = (int(hex_clean[i : i + 2], 16) / 255.0 for i in (0, 2, 4))

        def _linearize(c: float) -> float:
            return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

        lr = _linearize(r)
        lg = _linearize(g)
        lb = _linearize(b)
        return 0.2126 * lr + 0.7152 * lg + 0.0722 * lb

    @classmethod
    def _contrast_ratio(cls, hex1: str, hex2: str) -> float:
        l1 = cls._relative_luminance(hex1)
        l2 = cls._relative_luminance(hex2)
        lighter = max(l1, l2)
        darker = min(l1, l2)
        return (lighter + 0.05) / (darker + 0.05)

    def test_light_theme_muted_text_contrast(self) -> None:
        """Light theme --text-muted must meet WCAG AA (>= 4.5:1) against light backgrounds."""
        html = webui_next.AI_WORKSPACE_HTML
        light_theme_match = re.search(r'\[data-theme=["\']light["\']\]\s*\{(.*?)\}', html, re.DOTALL)
        self.assertIsNotNone(light_theme_match, "Light theme CSS block not found")
        assert light_theme_match is not None
        theme_css = light_theme_match.group(1)

        muted_match = re.search(r"--text-muted:\s*(#[0-9a-fA-F]{6});", theme_css)
        self.assertIsNotNone(muted_match, "--text-muted variable not defined in light theme")
        assert muted_match is not None
        muted_hex = muted_match.group(1).lower()
        self.assertEqual(muted_hex, "#475569", f"Expected #475569, got {muted_hex}")

        for bg in ("#ffffff", "#f8fafc", "#f1f5f9"):
            ratio = self._contrast_ratio(muted_hex, bg)
            self.assertGreaterEqual(
                ratio,
                4.5,
                f"--text-muted {muted_hex} on {bg} contrast ratio {ratio:.2f}:1 must meet WCAG AA (>= 4.5:1)",
            )

        # The old value must stay non-compliant on #f1f5f9 so a regression is detectable.
        old_ratio = self._contrast_ratio("#64748b", "#f1f5f9")
        self.assertLess(old_ratio, 4.5, f"Old muted #64748b on #f1f5f9 should fail AA, got {old_ratio:.2f}:1")

    def test_dark_theme_muted_text_contrast(self) -> None:
        """Dark theme --text-muted must meet WCAG AA (>= 4.5:1) against dark backgrounds."""
        html = webui_next.AI_WORKSPACE_HTML
        dark_match = re.search(r':root,\s*\[data-theme=["\']dark["\']\]\s*\{(.*?)\}', html, re.DOTALL)
        self.assertIsNotNone(dark_match, "Dark theme CSS block not found")
        assert dark_match is not None
        theme_css = dark_match.group(1)

        muted_match = re.search(r"--text-muted:\s*(#[0-9a-fA-F]{6});", theme_css)
        self.assertIsNotNone(muted_match, "--text-muted variable not defined in dark theme")
        assert muted_match is not None
        muted_hex = muted_match.group(1).lower()
        self.assertEqual(muted_hex, "#8494ac", f"Expected #8494ac, got {muted_hex}")

        for bg in ("#0b0f19", "#111827", "#1e293b"):
            ratio = self._contrast_ratio(muted_hex, bg)
            self.assertGreaterEqual(
                ratio,
                4.5,
                f"--text-muted {muted_hex} on {bg} contrast ratio {ratio:.2f}:1 must meet WCAG AA (>= 4.5:1)",
            )

        # The old value must stay non-compliant on #1e293b so a regression is detectable.
        old_ratio = self._contrast_ratio("#64748b", "#1e293b")
        self.assertLess(old_ratio, 4.5, f"Old muted #64748b on #1e293b should fail AA, got {old_ratio:.2f}:1")

    def test_light_theme_amber_value(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        light_theme_match = re.search(r'\[data-theme=["\']light["\']\]\s*\{(.*?)\}', html, re.DOTALL)
        self.assertIsNotNone(light_theme_match, "Light theme CSS block not found")
        assert light_theme_match is not None
        theme_css = light_theme_match.group(1)

        amber_match = re.search(r"--amber:\s*(#[0-9a-fA-F]{6});", theme_css)
        self.assertIsNotNone(amber_match, "--amber variable not defined in light theme")
        assert amber_match is not None
        amber_hex = amber_match.group(1).lower()

        self.assertEqual(amber_hex, "#92400e", f"Expected #92400e, got {amber_hex}")
        self.assertGreaterEqual(self._contrast_ratio(amber_hex, "#ffffff"), 4.5)

    def test_amber_contrast_ratio_against_white(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        light_theme_match = re.search(r'\[data-theme=["\']light["\']\]\s*\{(.*?)\}', html, re.DOTALL)
        self.assertIsNotNone(light_theme_match, "Light theme CSS block not found")
        assert light_theme_match is not None
        amber_match = re.search(r"--amber:\s*(#[0-9a-fA-F]{6});", light_theme_match.group(1))
        self.assertIsNotNone(amber_match, "--amber variable not defined in light theme")
        assert amber_match is not None
        amber_new = amber_match.group(1).lower()
        amber_old = "#d97706"
        white = "#ffffff"

        contrast_new = self._contrast_ratio(amber_new, white)
        contrast_old = self._contrast_ratio(amber_old, white)

        self.assertGreaterEqual(
            contrast_new,
            4.5,
            f"New amber {amber_new} contrast ratio {contrast_new:.2f}:1 must meet WCAG AA (>= 4.5:1)",
        )
        self.assertLess(
            contrast_old,
            4.5,
            f"Old amber {amber_old} should have failed WCAG AA (< 4.5:1)",
        )


class TestWebUIResponsiveGrid(unittest.TestCase):
    """Test responsive 320px engines grid minmax CSS rule (F3.8)."""

    def test_engines_grid_minmax_rule(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        grid_css_match = re.search(r"\.engines-grid\s*\{(.*?)\}", html, re.DOTALL)
        self.assertIsNotNone(grid_css_match, ".engines-grid CSS block not found")
        assert grid_css_match is not None
        css = grid_css_match.group(1)

        self.assertIn("minmax(min(100%, 280px), 1fr)", css)


class TestWebUIPostParameterRetention(unittest.TestCase):
    """Test retention of POST form parameters in unified_search_view 302 redirect (F3.9)."""

    def setUp(self) -> None:
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()
        self.app = Flask(__name__)

        @self.app.route("/search", methods=["GET", "POST"])
        def search() -> Any:
            return Response("ORIGINAL_SEARCH_INVOKED", mimetype="text/plain")

        webui_next.register_next_webui(self.app, None)
        self.client = self.app.test_client()

    def test_post_search_redirects_302_and_retains_form_parameters(self) -> None:
        form_data = {
            "q": "rust async",
            "category": "it",
            "time_range": "month",
        }
        resp = self.client.post("/search", data=form_data)
        self.assertEqual(resp.status_code, 302)
        location = resp.headers.get("Location", "")
        self.assertTrue(location.startswith("/?"))

        # Parse query params from redirect Location
        parsed = urllib.parse.urlparse(location)
        qs = urllib.parse.parse_qs(parsed.query)

        self.assertEqual(qs.get("q"), ["rust async"])
        self.assertEqual(qs.get("category"), ["it"])
        self.assertEqual(qs.get("time_range"), ["month"])

    def test_post_search_with_format_json_delegates_to_orig_search(self) -> None:
        resp = self.client.post("/search", data={"q": "test", "format": "json"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(as_text=True), "ORIGINAL_SEARCH_INVOKED")

    def test_post_search_with_accept_json_header_delegates_to_orig_search(self) -> None:
        resp = self.client.post(
            "/search",
            data={"q": "test"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(as_text=True), "ORIGINAL_SEARCH_INVOKED")

    def test_post_search_preserves_multi_value_parameters(self) -> None:
        """Verify duplicate keys (e.g. category=it&category=science) are preserved in 302 redirect."""
        from werkzeug.datastructures import MultiDict

        form_data = MultiDict(
            [
                ("q", "machine learning"),
                ("category", "it"),
                ("category", "science"),
            ]
        )
        resp = self.client.post("/search", data=form_data)
        self.assertEqual(resp.status_code, 302)
        location = resp.headers.get("Location", "")
        parsed = urllib.parse.urlparse(location)
        qs = urllib.parse.parse_qs(parsed.query)

        self.assertEqual(qs.get("q"), ["machine learning"])
        self.assertEqual(qs.get("category"), ["it", "science"])

    def test_get_search_preserves_multi_value_parameters(self) -> None:
        """Verify GET /search with multi-value query params preserves all values in 302 redirect."""
        resp = self.client.get("/search?q=test&category=it&category=news")
        self.assertEqual(resp.status_code, 302)
        location = resp.headers.get("Location", "")
        parsed = urllib.parse.urlparse(location)
        qs = urllib.parse.parse_qs(parsed.query)

        self.assertEqual(qs.get("q"), ["test"])
        self.assertEqual(qs.get("category"), ["it", "news"])


class TestWebUIScraperLimits(unittest.TestCase):
    """Test scraper HTTP keepalive pooling hardening (F3.10 / keepalive)."""

    def test_scraper_limits_max_keepalive_connections_is_zero(self) -> None:
        src_path = os.path.join(SCRIPT_DIR, "webui_next.py")
        with open(src_path, encoding="utf-8") as f:
            content = f.read()

        match = re.search(r"httpx_mod\.Limits\((.*?)\)", content)
        self.assertIsNotNone(match, "httpx_mod.Limits definition not found in webui_next.py")
        assert match is not None
        limits_args = match.group(1)
        self.assertIn(
            "max_keepalive_connections=0",
            limits_args,
            "In-process scraper client must disable keepalive connections",
        )

    def test_scrape_url_direct_blocks_embedded_credentials(self) -> None:
        """Verify _scrape_url_direct rejects URLs with embedded credentials to prevent SSRF bypass."""
        mock_mod = MagicMock()
        mock_mod._is_blocked_scrape_host = lambda h: False
        mock_mod.pinned_dns = MagicMock()
        mock_mod._ScrapeBlockedError = ValueError

        res = webui_next._scrape_url_direct(mock_mod, "http://user:pass@example.com/page")
        self.assertIn("URLs with embedded credentials or backslashes are not allowed", res.get("error", ""))
        self.assertEqual(res.get("content"), "")

        res_at = webui_next._scrape_url_direct(mock_mod, "http://admin@example.com/page")
        self.assertIn("URLs with embedded credentials or backslashes are not allowed", res_at.get("error", ""))
        self.assertEqual(res_at.get("content"), "")

        res_bs = webui_next._scrape_url_direct(mock_mod, "http://127.0.0.1\\example.com/page")
        self.assertIn("URLs with embedded credentials or backslashes are not allowed", res_bs.get("error", ""))
        self.assertEqual(res_bs.get("content"), "")


class TestRunTestsHarnessRuffFallback(unittest.TestCase):
    """Test tools/run-tests.ps1 Ruff executable fallback (F3.10)."""

    def test_run_tests_ps1_contains_ruff_fallback_path(self) -> None:
        ps1_path = os.path.join(SCRIPT_DIR, "run-tests.ps1")
        with open(ps1_path, encoding="utf-8") as f:
            content = f.read()

        self.assertIn(r'Join-Path $repoRoot "python\Scripts\ruff.exe"', content)
        self.assertIn("Test-Path -LiteralPath $fallbackRuff", content)


class TestSmokeTestHarnessEnginesAssertion(unittest.TestCase):
    """Test tools/smoke-test.ps1 live /api/settings/engines assertion (F3.11)."""

    def test_smoke_test_ps1_contains_engines_settings_test(self) -> None:
        ps1_path = os.path.join(SCRIPT_DIR, "smoke-test.ps1")
        with open(ps1_path, encoding="utf-8") as f:
            content = f.read()

        self.assertIn('"$base/api/settings/engines"', content)


class TestWebUIEmojiElimination(unittest.TestCase):
    """Test elimination of visual emoji clutter across AI_WORKSPACE_HTML."""

    def test_no_emojis_in_workspace_html(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        emoji_pattern = re.compile(
            "["
            "\U0001f1e0-\U0001f1ff"
            "\U0001f300-\U0001f5ff"
            "\U0001f600-\U0001f64f"
            "\U0001f680-\U0001f6ff"
            "\U0001f700-\U0001f77f"
            "\U0001f780-\U0001f7ff"
            "\U0001f800-\U0001f8ff"
            "\U0001f900-\U0001f9ff"
            "\U0001fa00-\U0001fa6f"
            "\U0001fa70-\U0001faff"
            "\U00002702-\U000027b0"
            "\U00002600-\U000026ff"
            "]+",
            flags=re.UNICODE,
        )
        found = emoji_pattern.findall(html)
        self.assertEqual(
            found,
            [],
            f"AI_WORKSPACE_HTML should not contain visual emojis; found: {set(found)}",
        )


class TestWebUISVGAccessibility(unittest.TestCase):
    """Test SVG icons accessibility and class definitions."""

    def test_all_svg_icons_have_aria_hidden(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        svg_tags = re.findall(r"<svg[^>]*>", html)
        self.assertGreater(len(svg_tags), 5, "Should define inline SVG icons")
        for tag in svg_tags:
            self.assertIn(
                'aria-hidden="true"',
                tag,
                f"SVG icon missing aria-hidden='true': {tag}",
            )

    def test_ui_icon_css_rules_exist(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(".ui-icon {", html)
        self.assertIn("stroke: currentColor;", html)
        self.assertIn("fill: none;", html)


class TestWebUIBrowserHistorySync(unittest.TestCase):
    """Test browser URL and history state synchronization."""

    def test_query_history_storage_shape_validation_in_js(self) -> None:
        """Verify a corrupted/legacy localStorage value cannot break history rendering."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("if (!Array.isArray(parsed)) return [];", html)
        self.assertIn("typeof item === 'string'", html)

    def test_url_sync_and_popstate_bindings_in_js(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("function updateUrlState(", html)
        self.assertIn("history.pushState(", html)
        self.assertIn("history.replaceState(", html)
        self.assertIn("window.addEventListener('popstate'", html)


class TestWebUIAbortController(unittest.TestCase):
    """Test AbortController for cancelable requests to prevent race conditions."""

    def test_abort_controller_management_in_js(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("var currentAbortController = null;", html)
        self.assertIn("function cancelPendingRequest()", html)
        self.assertIn("currentAbortController.abort()", html)
        self.assertIn("new AbortController()", html)
        self.assertIn("signal: signal", html)


class TestWebUISkeletonLoading(unittest.TestCase):
    """Test skeleton loading cards and pulse animation."""

    def test_skeleton_markup_and_css(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(".skeleton-card {", html)
        self.assertIn("skeleton-pulse", html)
        self.assertIn("function renderSkeletonCards(", html)


class TestWebUIAutocompleter(unittest.TestCase):
    """Test autocompleter suggestion dropdown and aria attributes."""

    def test_suggest_box_markup_and_attributes(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('id="suggest-box"', html)
        self.assertIn('role="listbox"', html)
        self.assertIn('aria-autocomplete="list"', html)
        self.assertIn('aria-controls="suggest-box"', html)
        self.assertIn("fetch('/autocompleter?q='", html)
        self.assertIn("extractSuggestions(", html)
        self.assertIn("'X-Requested-With': 'XMLHttpRequest'", html)

    def test_combobox_aria_pattern(self) -> None:
        """Input must expose combobox pattern with expand state and activedescendant sync (F3.x)."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('role="combobox"', html)
        self.assertIn('aria-expanded="false"', html)
        self.assertIn("aria-expanded', 'true'", html)
        self.assertIn("aria-activedescendant", html)
        self.assertIn("'suggest-opt-'", html)
        self.assertIn("aria-selected", html)
        self.assertIn("function setActiveSuggestAria()", html)
        self.assertGreaterEqual(html.count("setActiveSuggestAria()"), 3)

    def test_extract_suggestions_supports_object_structures(self) -> None:
        """Verify extractSuggestions handles object arrays with phrase/query/suggestion keys."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("item.phrase || item.query || item.suggestion", html)

    def test_keyboard_shortcuts_include_s_drawer_toggle(self) -> None:
        """Verify 's' shortcut toggles scrape drawer on selected card."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("e.key === 's'", html)
        self.assertIn('data-action="toggle-scrape"', html)

    def test_autocomplete_general_settings_markup(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('id="pref-autocomplete"', html)
        self.assertIn('value="duckduckgo"', html)
        self.assertIn('value="google"', html)
        self.assertIn('value="off"', html)
        self.assertIn("sxng_pref_autocomplete", html)

    def test_autocompleter_endpoint_with_app(self) -> None:
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()

        def _clear_buckets() -> None:
            with webui_next._RATELOCK:
                webui_next._RATE_BUCKETS.clear()

        self.addCleanup(_clear_buckets)
        app = Flask("test_autocompleter_app")
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        # Empty query returns []
        resp_empty = client.get("/autocompleter?q=")
        self.assertEqual(resp_empty.status_code, 200)
        self.assertEqual(resp_empty.get_json(), [])

        # Disabled via cookie returns []
        client.set_cookie("autocomplete", "off")
        resp_off = client.get("/autocompleter?q=claude", headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(resp_off.status_code, 200)
        self.assertEqual(resp_off.get_json(), [])

        # Disabled via backend query param returns []
        resp_param_off = client.get(
            "/autocompleter?q=claude&backend=off", headers={"X-Requested-With": "XMLHttpRequest"}
        )
        self.assertEqual(resp_param_off.status_code, 200)
        self.assertEqual(resp_param_off.get_json(), [])


class TestWebUIQueryHistory(unittest.TestCase):
    """Test search query history persistence via localStorage."""

    def test_recent_searches_markup_and_storage(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('id="recent-searches-wrap"', html)
        self.assertIn("sxng_query_history", html)
        self.assertIn("saveQueryHistory(", html)
        self.assertIn("renderQueryHistory(", html)


class TestWebUIUnsavedChangesAlert(unittest.TestCase):
    """Test unsaved changes banner and beforeunload alert."""

    def test_unsaved_banner_and_listener(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('id="unsaved-bar"', html)
        self.assertIn('id="btn-discard-unsaved"', html)
        self.assertIn('id="btn-save-unsaved"', html)
        self.assertIn("window.addEventListener('beforeunload'", html)


class TestWebUIMarkdownPreview(unittest.TestCase):
    """Test Markdown preview tab and renderer."""

    def test_preview_tab_and_container(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('data-ctx="preview"', html)
        self.assertIn('id="ctx-preview"', html)
        self.assertIn("function renderSimpleMarkdown(", html)

    def test_markdown_preview_link_sanitization_and_bracket_escaping(self) -> None:
        """Verify markdown link sanitization prevents quote breakout and citations escape brackets."""
        html = webui_next.AI_WORKSPACE_HTML
        # Double-backslash bracket escaping regression
        self.assertIn(r"split('[').join('\\[').split(']').join('\\]')", html)
        # Markdown link sanitization routing through safeHttpUrl (stripping HTML-escaped quotes first)
        self.assertIn(r"safeHttpUrl(strippedRaw.replace(/&amp;/g, '&'))", html)

    def test_markdown_preview_code_block_tokenization_and_list_grouping(self) -> None:
        """Verify code blocks and inline code are protected by placeholders and list items are grouped."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("@@CODE_BLOCK_", html)
        self.assertIn("@@INLINE_CODE_", html)
        self.assertIn("'<ul>' + listItems.join('') + '</ul>'", html)


class TestWebUIClassicPaginationAndListenerHygiene(unittest.TestCase):
    """Test classic pagination state synchronization and resilient listener attachment."""

    def test_pagination_state_sync_on_init(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("state.classicPage = initPage", html)
        self.assertIn("runClassicSearch(initQ.trim(), initPage)", html)

    def test_add_listener_null_guard_helper(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("function addListener(id, event, fn)", html)
        self.assertIn("el.addEventListener(event, fn)", html)


class TestWebUIRouteParameterForwarding(unittest.TestCase):
    """Test query and payload parameter forwarding (base_url, timeout) in API routes."""

    def setUp(self) -> None:
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()
        self.addCleanup(self._clear_rate_buckets)
        self.app = Flask(__name__)
        webui_next.register_next_webui(self.app, None)
        self.client = self.app.test_client()

    @staticmethod
    def _clear_rate_buckets() -> None:
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()

    def test_deep_search_forwards_base_url_and_timeout(self) -> None:
        recorded_args: dict[str, Any] = {}

        def mock_deep(*args: Any, **kwargs: Any) -> dict[str, Any]:
            recorded_args.update(kwargs)
            return {"query": kwargs.get("query"), "results": []}

        with patch.object(webui_next, "execute_server_deep_search", side_effect=mock_deep):
            resp = self.client.get("/deep_search?q=test_query&base_url=http://127.0.0.1:9999&timeout=12.5")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(recorded_args.get("base_url"), "http://127.0.0.1:9999")
            self.assertEqual(recorded_args.get("timeout"), 12.5)

    def test_retrieval_api_forwards_base_url_and_timeout(self) -> None:
        recorded_args: dict[str, Any] = {}

        def mock_ret(*args: Any, **kwargs: Any) -> dict[str, Any]:
            recorded_args.update(kwargs)
            return {"query": kwargs.get("query"), "schema_version": "1.0", "results": []}

        with patch.object(webui_next, "execute_server_retrieval_search", side_effect=mock_ret):
            resp = self.client.post(
                "/api/retrieval",
                json={"q": "rag test", "base_url": "http://127.0.0.1:7777", "timeout": 8.0},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(recorded_args.get("base_url"), "http://127.0.0.1:7777")
            self.assertEqual(recorded_args.get("timeout"), 8.0)

    def test_retrieval_api_forwards_pageno(self) -> None:
        recorded_args: dict[str, Any] = {}

        def mock_ret(*args: Any, **kwargs: Any) -> dict[str, Any]:
            recorded_args.update(kwargs)
            return {
                "query": kwargs.get("query"),
                "schema_version": "1.0",
                "page": kwargs.get("pageno", 1),
                "results": [],
            }

        with patch.object(webui_next, "execute_server_retrieval_search", side_effect=mock_ret):
            resp = self.client.get("/api/retrieval?q=rag+test&page=4")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(recorded_args.get("pageno"), 4)

            resp = self.client.post("/api/retrieval", json={"q": "rag test", "pageno": 3})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(recorded_args.get("pageno"), 3)

    def test_deep_search_accepts_json_list_filters(self) -> None:
        """JSON arrays for engines/categories must be joined, not str()-ed.

        Regression: str(["google", "bing"]) produced "['google', 'bing']",
        which SearXNG silently treats as an unknown engine (zero results).
        """
        recorded_args: dict[str, Any] = {}

        def mock_deep(*args: Any, **kwargs: Any) -> dict[str, Any]:
            recorded_args.update(kwargs)
            return {"query": kwargs.get("query"), "results": []}

        with patch.object(webui_next, "execute_server_deep_search", side_effect=mock_deep):
            resp = self.client.post(
                "/deep_search",
                json={
                    "q": "list filters",
                    "engines": ["google", "bing"],
                    "categories": ["general", "it"],
                    "time_range": "week",
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(recorded_args.get("engines"), "google,bing")
            self.assertEqual(recorded_args.get("categories"), "general,it")
            self.assertEqual(recorded_args.get("time_range"), "week")

    def test_retrieval_api_accepts_json_list_engines(self) -> None:
        recorded_args: dict[str, Any] = {}

        def mock_ret(*args: Any, **kwargs: Any) -> dict[str, Any]:
            recorded_args.update(kwargs)
            return {"query": kwargs.get("query"), "schema_version": "1.0", "results": []}

        with patch.object(webui_next, "execute_server_retrieval_search", side_effect=mock_ret):
            resp = self.client.post(
                "/api/retrieval",
                json={"q": "list engines", "engines": ["duckduckgo", "brave"], "categories": ["general"]},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(recorded_args.get("engines"), "duckduckgo,brave")
            self.assertEqual(recorded_args.get("categories"), "general")

    def test_non_finite_and_overflowing_numbers_do_not_500(self) -> None:
        """Non-finite/overflowing JSON numbers must clamp to documented defaults.

        ``json.loads`` accepts ``1e400``/``Infinity`` and unbounded integers,
        but ``int()``/``float()`` raise ``OverflowError`` for them. That used to
        surface as HTTP 500 on every documented numeric parameter.
        """
        deep_args: dict[str, Any] = {}
        retrieval_args: dict[str, Any] = {}

        def mock_deep(*args: Any, **kwargs: Any) -> dict[str, Any]:
            deep_args.update(kwargs)
            return {"query": kwargs.get("query"), "results": []}

        def mock_retrieval(*args: Any, **kwargs: Any) -> dict[str, Any]:
            retrieval_args.update(kwargs)
            return {"query": kwargs.get("query"), "schema_version": "1.0", "results": []}

        with patch.object(webui_next, "execute_server_deep_search", side_effect=mock_deep):
            resp = self.client.post(
                "/deep_search",
                data=(
                    '{"q": "overflow", "max_results": 1e400, "max_tokens": Infinity,'
                    ' "page": 1e400, "max_length": 1e400, "timeout": ' + "9" * 400 + "}"
                ),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(deep_args.get("max_results"), 5)
            self.assertEqual(deep_args.get("max_tokens"), 3000)
            self.assertEqual(deep_args.get("pageno"), 1)
            self.assertEqual(deep_args.get("max_scrape_length"), 8000)
            self.assertEqual(deep_args.get("timeout"), 15.0)

        with patch.object(webui_next, "execute_server_retrieval_search", side_effect=mock_retrieval):
            resp = self.client.post(
                "/api/retrieval",
                data='{"q": "overflow", "count": 1e400, "page": Infinity, "timeout": ' + "9" * 400 + "}",
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(retrieval_args.get("count"), 5)
            self.assertEqual(retrieval_args.get("pageno"), 1)
            self.assertEqual(retrieval_args.get("timeout"), 15.0)

        with patch.object(webui_next, "execute_scrape_analyze", return_value={"content": "ok"}) as scrape_call:
            resp = self.client.post(
                "/api/scrape_analyze",
                data='{"url": "https://example.com/", "max_length": 1e400}',
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(scrape_call.call_args.kwargs.get("max_length"), 8000)

    def test_oversized_request_body_is_rejected_before_parsing(self) -> None:
        """A single request must not be able to buffer an unbounded body."""
        limit = self.app.config["MAX_CONTENT_LENGTH"]
        self.assertGreater(limit, 0)
        body = '{"q": "' + "a" * (limit + 1) + '"}'
        resp = self.client.post("/deep_search", data=body, content_type="application/json")
        self.assertEqual(resp.status_code, 413)

    def test_scrape_analyze_forwards_timeout(self) -> None:
        recorded_args: dict[str, Any] = {}

        def mock_sc(*args: Any, **kwargs: Any) -> dict[str, Any]:
            recorded_args.update(kwargs)
            return {"url": kwargs.get("url"), "content": "mock text", "error": ""}

        with patch.object(webui_next, "execute_scrape_analyze", side_effect=mock_sc):
            resp = self.client.get("/api/scrape_analyze?url=https://example.com/article&timeout=14.0")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(recorded_args.get("timeout"), 14.0)

    def test_scrape_analyze_upstream_http_error_is_not_ssrf_block(self) -> None:
        """An origin HTTP 4xx (e.g. 400) is a fetch failure, not an SSRF block.

        The route used to classify errors with broad message substrings, so an
        upstream ``400 Bad Request`` (or a public URL/path containing words such
        as ``private``/``ssrf``) was returned as HTTP 400 with security-block
        semantics. Built-in scrapers now emit an explicit non-block
        ``error_code``; the route must map those to 422 and reserve 400 for
        ``error_code='blocked'`` / specific SSRF phrasing.
        """
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()
        upstream_400 = "Fetch failed: Client error '400 Bad Request' for url 'https://example.com/'"

        # Explicit machine-readable fetch failure from the in-process scraper.
        with patch.object(
            webui_next,
            "execute_scrape_analyze",
            return_value={
                "url": "https://example.com/",
                "content": "",
                "error": upstream_400,
                "error_code": "fetch_error",
            },
        ):
            resp = self.client.get("/api/scrape_analyze?url=https://example.com/")
            self.assertEqual(resp.status_code, 422)

        # Code-less backend with the same neutral upstream text must also avoid
        # the old bare "400" heuristic (no SSRF marker in this message).
        with patch.object(
            webui_next,
            "execute_scrape_analyze",
            return_value={"url": "https://example.com/", "content": "", "error": upstream_400},
        ):
            resp = self.client.get("/api/scrape_analyze?url=https://example.com/")
            self.assertEqual(resp.status_code, 422)

    def test_scrape_analyze_genuine_block_still_returns_400(self) -> None:
        """SSRF blocks (explicit code or specific phrasing) still map to HTTP 400."""
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()

        with patch.object(
            webui_next,
            "execute_scrape_analyze",
            return_value={
                "url": "http://127.0.0.1/",
                "content": "",
                "error": "Scrape rejected: loopback/private address (SSRF protection)",
                "error_code": "blocked",
            },
        ):
            resp = self.client.get("/api/scrape_analyze?url=http://127.0.0.1/")
            self.assertEqual(resp.status_code, 400)

        # Legacy/custom backend that emits no error_code but a clear SSRF phrase.
        with patch.object(
            webui_next,
            "execute_scrape_analyze",
            return_value={
                "url": "http://127.0.0.1/",
                "content": "",
                "error": "Scrape blocked: loopback and private network destinations are not allowed (ssrf)",
            },
        ):
            resp = self.client.get("/api/scrape_analyze?url=http://127.0.0.1/")
            self.assertEqual(resp.status_code, 400)


class TestScrapeUrlValidation(unittest.TestCase):
    """The scraping transport must reject the same characters as the SSRF validator."""

    def test_scrape_path_rejects_whitespace_control_and_backslash(self) -> None:
        fake_webapp = types.SimpleNamespace(
            _is_blocked_scrape_host=lambda host: False,
            pinned_dns=object(),
        )
        for url in (
            "https://exa mple.com/",
            "https://example.com/a\tb",
            "https://example.com/\x7f",
            "https://example.com/a\\b",
        ):
            with self.subTest(url=url):
                result = webui_next._scrape_url_direct(fake_webapp, url)
                self.assertTrue(result.get("error"), result)
        self.assertIn(
            "control characters or whitespace",
            webui_next._scrape_url_direct(fake_webapp, "https://exa mple.com/")["error"],
        )


class TestWebUIRateLimiting(unittest.TestCase):
    """Test per-client token-bucket rate limiting on expensive API routes (F3.12)."""

    LIMITED_DUMMY = "/_rl_limited_dummy"
    FREE_DUMMY = "/_rl_free_dummy"

    def setUp(self) -> None:
        self.app = Flask(__name__)
        self.app.route(self.LIMITED_DUMMY)(self._limited_view)
        self.app.route(self.FREE_DUMMY)(self._free_view)
        self._original_paths = webui_next._RATE_LIMITED_PATHS
        webui_next._RATE_LIMITED_PATHS = frozenset({self.LIMITED_DUMMY})
        self._original_buckets = dict(webui_next._RATE_BUCKETS)
        webui_next.register_next_webui(self.app, None)
        self.client = self.app.test_client()

    def _limited_view(self) -> str:
        return "ok"

    def _free_view(self) -> str:
        return "ok"

    def tearDown(self) -> None:
        webui_next._RATE_LIMITED_PATHS = self._original_paths
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()
            webui_next._RATE_BUCKETS.update(self._original_buckets)

    def test_rate_limited_paths_cover_expensive_routes(self) -> None:
        self.assertIn(
            "/deep_search",
            self._original_paths,
            "/deep_search must be rate limited (expensive network fan-out)",
        )
        self.assertIn(
            "/api/search",
            self._original_paths,
            "/api/search must be rate limited (expensive network fan-out)",
        )
        self.assertIn(
            "/api/retrieval",
            self._original_paths,
            "/api/retrieval must be rate limited (expensive network fan-out)",
        )
        self.assertIn(
            "/api/scrape_analyze",
            self._original_paths,
            "/api/scrape_analyze must be rate limited (expensive HTML scraping)",
        )

    def _exhaust_then_verify_429(self, path: str, max_requests: int) -> None:
        """Send requests until 429 appears, and assert it does within bounds."""
        codes = []
        for _ in range(max_requests):
            resp = self.client.get(path)
            codes.append(resp.status_code)
            if resp.status_code == 429:
                break
        self.assertIn(
            429,
            codes,
            f"Expected a 429 response within {max_requests} requests to {path}",
        )
        last_resp = self.client.get(path)
        self.assertEqual(last_resp.status_code, 429)
        self.assertIn("Retry-After", last_resp.headers)
        self.assertGreaterEqual(int(last_resp.headers["Retry-After"]), 1)

    def test_rate_limit_bounded_burst_then_429(self) -> None:
        self._exhaust_then_verify_429(self.LIMITED_DUMMY, 25)

    def test_rate_limit_recovers_after_refill(self) -> None:
        # Drain the bucket
        for _ in range(25):
            resp = self.client.get(self.LIMITED_DUMMY)
            if resp.status_code == 429:
                break
        # Force token refill by back-dating the bucket timestamp
        buckets = webui_next._RATE_BUCKETS
        self.assertTrue(buckets, "Expected at least one rate bucket to exist")
        for bucket in buckets.values():
            bucket.updated -= 100.0  # 100s * 0.5 tokens/s = +50 tokens (capped)
        resp = self.client.get(self.LIMITED_DUMMY)
        self.assertEqual(resp.status_code, 200)

    def test_rate_limit_scope_is_only_limited_routes(self) -> None:
        # Unlisted (cheap) routes must never be rate limited and must not consume tokens
        tokens_before = [bucket.tokens for bucket in webui_next._RATE_BUCKETS.values()]
        for _ in range(30):
            resp = self.client.get(self.FREE_DUMMY)
            self.assertEqual(resp.status_code, 200)
        tokens_after = [bucket.tokens for bucket in webui_next._RATE_BUCKETS.values()]
        self.assertEqual(tokens_before, tokens_after, "Free routes must not consume rate-limit tokens")

    def test_rate_limit_ignores_forwarded_for_header(self) -> None:
        # Forged X-Forwarded-For must not grant fresh buckets (identity = REMOTE_ADDR)
        seen_429 = False
        for i in range(30):
            resp = self.client.get(
                self.LIMITED_DUMMY,
                headers={"X-Forwarded-For": f"10.0.0.{i}"},
            )
            if resp.status_code == 429:
                seen_429 = True
                break
        self.assertTrue(seen_429, "Spoofed XFF headers must not bypass the limiter")

    def test_rate_limit_applies_to_trailing_slash_path(self) -> None:
        """Trailing slash on rate limited routes must NOT bypass token bucket limits."""
        self._exhaust_then_verify_429(f"{self.LIMITED_DUMMY}/", 25)

    def test_rate_limit_normalizes_remote_addr_with_port(self) -> None:
        """Remote address with ephemeral port or IPv6 brackets must share the same rate bucket."""
        seen_429 = False
        for port in range(50000, 50030):
            resp = self.client.get(
                self.LIMITED_DUMMY,
                environ_base={"REMOTE_ADDR": f"127.0.0.1:{port}"},
            )
            if resp.status_code == 429:
                seen_429 = True
                break
        self.assertTrue(seen_429, "Ephemeral ports on same IP must share rate bucket and trigger 429")


class TestWebUIImageGrid(unittest.TestCase):
    """Test responsive image gallery grid for image category."""

    def test_image_grid_css_and_handling(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(".image-results-grid {", html)
        self.assertIn(".image-card-thumb", html)
        self.assertIn("activeCat === 'images'", html)


class TestWebUIVideoCards(unittest.TestCase):
    """Test dedicated video cards layout for video category."""

    def test_video_cards_css_and_handling(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(".video-results-list {", html)
        self.assertIn(".video-card {", html)
        self.assertIn(".video-thumb-wrap", html)
        self.assertIn("activeCat === 'videos'", html)


class TestWebUIAccessibilityAndResponsiveHygiene(unittest.TestCase):
    """Test HTML5 validity, screen-reader compliance, and responsive touch layout."""

    def test_no_headings_nested_inside_labels(self) -> None:
        """HTML5 phrasing content rule: <label> elements must not wrap <h1-6> headings."""
        html = webui_next.AI_WORKSPACE_HTML
        # Match <label ...> ... <h[1-6]> pattern
        heading_inside_label = re.search(r"<label\b[^>]*>\s*<h[1-6]\b", html, re.IGNORECASE)
        self.assertIsNone(
            heading_inside_label,
            f"Found invalid heading nested inside <label>: {heading_inside_label.group(0) if heading_inside_label else ''}",
        )

    def test_mobile_tabs_horizontal_touch_scroll(self) -> None:
        """Verify nav-tabs and context-tabs have touch-friendly overflow-x scrolling for narrow viewports."""
        html = webui_next.AI_WORKSPACE_HTML
        # Verify overflow-x: auto and touch scrolling are present in tab styles
        self.assertIn("overflow-x: auto", html)
        self.assertIn("-webkit-overflow-scrolling: touch", html)


class TestWebUIMarkdownAndSanitization(unittest.TestCase):
    """Test Markdown preview rendering resilience and image URI sanitization."""

    def test_render_simple_markdown_preserves_dollar_signs_in_bundle(self) -> None:
        """Verify renderSimpleMarkdown uses function replacement to prevent $ pattern substitution."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(r"fullHtml.replace(/\u0001@@CODE_BLOCK_(\d+)@@\u0001/g, function (m, idx)", html)
        self.assertIn(r"fullHtml.replace(/\u0002@@INLINE_CODE_(\d+)@@\u0002/g, function (m, idx)", html)

    def test_safe_image_url_patterns_in_bundle(self) -> None:
        """Verify safeImageUrl helper handles raster data:image and rejects insecure schemes including SVG."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("function safeImageUrl(url)", html)
        self.assertIn(r"data:image\/(?:png|jpeg|jpg|webp|gif);base64,[a-z0-9+/=]+", html)
        # Verify SVG data URI is explicitly excluded from allowed regex to prevent XSS
        self.assertNotIn(r"svg\+xml", html)

    def test_node_execution_markdown_and_image_safety(self) -> None:
        """If node is available, execute JS functions directly to verify edge-case outputs."""
        import json
        import shutil
        import subprocess

        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node runtime not found in PATH")

        app_js = Path(os.path.join(os.path.dirname(__file__), "webui", "app.js")).read_text(encoding="utf-8")

        def _extract_js_fn(name: str) -> str:
            start = app_js.find(f"function {name}(")
            self.assertGreaterEqual(start, 0, f"Could not find function {name} in app.js")
            brace = app_js.find("{", start)
            depth = 0
            for idx in range(brace, len(app_js)):
                if app_js[idx] == "{":
                    depth += 1
                elif app_js[idx] == "}":
                    depth -= 1
                    if depth == 0:
                        return app_js[start : idx + 1]
            self.fail(f"Unclosed function {name} in app.js")
            return ""

        js_code = "\n".join(
            [
                _extract_js_fn("escapeHtml"),
                _extract_js_fn("safeHttpUrl"),
                _extract_js_fn("safeImageUrl"),
                _extract_js_fn("renderSimpleMarkdown"),
                r"""
        const outMd = renderSimpleMarkdown('```bash\necho $1 $2 $& $$ $price\n```\nPrice is `$100` and `$PATH`');
        const imgSafe1 = safeImageUrl('https://example.com/pic.jpg');
        const imgSafe2 = safeImageUrl('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=');
        const imgBad1 = safeImageUrl('javascript:alert(1)');
        const imgBad2 = safeImageUrl('data:text/html;base64,PHNjcmlwdD4=');
        console.log(JSON.stringify({
          md: outMd,
          imgSafe1: imgSafe1,
          imgSafe2: imgSafe2,
          imgBad1: imgBad1,
          imgBad2: imgBad2,
        }));
            """,
            ]
        )
        # Node writes UTF-8; decode explicitly so the test does not depend on the
        # Windows console code page (cp932 cannot decode UTF-8 multi-byte text).
        proc = subprocess.run(
            [node_bin, "-e", js_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertIn("echo $1 $2 $&amp; $$ $price", data["md"])
        self.assertIn("<code>$100</code>", data["md"])
        self.assertIn("<code>$PATH</code>", data["md"])
        self.assertEqual(data["imgSafe1"], "https://example.com/pic.jpg")
        self.assertTrue(data["imgSafe2"].startswith("data:image/png;base64,"))
        self.assertEqual(data["imgBad1"], "")
        self.assertEqual(data["imgBad2"], "")


class TestWebUIAccessibilityDeepSearchAndKeybindings(unittest.TestCase):
    """Test accessibility patterns and keyboard shortcuts in WebUI."""

    def test_deep_search_drawer_has_aria_controls(self) -> None:
        """Deep search scrape drawer button must set aria-controls attribute to drawer id."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("deep-scrape-drawer-", html)
        self.assertIn("scrapeBtn.setAttribute('aria-controls', drawerId)", html)

    def test_escape_key_resets_aria_expanded(self) -> None:
        """Escape key listener must reset aria-expanded to false on expanded buttons."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("b.setAttribute('aria-expanded', 'false')", html)

    def test_enter_navigation_safe_window_open(self) -> None:
        """Opening card link via Enter key must use noopener,noreferrer."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("window.open(link.href, '_blank', 'noopener,noreferrer')", html)

    def test_error_handlers_clear_telemetry_bar(self) -> None:
        """Unified, Classic, and Scrape error handlers must hide telemetry bar while cleaning dead oldBar logic."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertNotIn("if (oldBar) oldBar.remove();", html)
        self.assertIn("telBar.classList.remove('visible');", html)

    def test_copy_buttons_have_aria_label_and_data_action(self) -> None:
        """Deep, classic, video, and image result actions must declare ARIA and data-action attributes."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("copyItemBtn.setAttribute('aria-label', '引用をコピー')", html)
        self.assertIn("copyItemBtn.setAttribute('data-action', 'copy-citation')", html)
        self.assertIn("copyBtn.setAttribute('aria-label', '引用をコピー')", html)
        self.assertIn("copyBtn.setAttribute('data-action', 'copy-citation')", html)
        self.assertIn("copyBtn.setAttribute('aria-label', '動画URLをコピー')", html)
        self.assertIn("watchBtn.setAttribute('aria-label', '動画を新しいタブで再生')", html)
        self.assertIn("fullLink.setAttribute('aria-label', '元画像を別タブで開く')", html)

    def test_keyboard_shortcut_c_targets_copy_citation_button(self) -> None:
        """Pressing 'c' key must target copy-citation button specifically without hijacking domain filter buttons."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(
            'querySelector(\'button[data-action="copy-citation"], button[aria-label*="コピー"]\')',
            html,
        )
        # Ensure the old fragile selector '.btn:last-of-type' is no longer used for 'c' key shortcut
        self.assertNotIn('button[aria-label*="コピー"], .btn:last-of-type', html)

    def test_classic_pagination_next_button_disabled_when_under_limit(self) -> None:
        """Classic search next page button must be disabled only when empty or max pages reached, not on under-limit items."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("var hasMore = hasItems && page < 100;", html)
        self.assertIn("var isLastPage = !hasMore;", html)
        self.assertIn("nextBtn.disabled = isLastPage;", html)
        self.assertNotIn("classic-next-btn').disabled = (items.length < countVal)", html)

    def test_responsive_options_row_reflow_css(self) -> None:
        """Mobile stylesheet must include width 100% reflow for .options-row .opt-group on <=640px viewports."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(".options-row .opt-group { width: 100%; margin-left: 0; }", html)
        self.assertIn(".options-row .opt-input { min-width: 0; width: 100%; }", html)

    def test_responsive_image_grid_mobile_css(self) -> None:
        """Mobile stylesheet must include narrow 2-column image gallery reflow on <=480px viewports."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("@media (max-width: 480px)", html)
        self.assertIn("grid-template-columns: repeat(auto-fill, minmax(130px, 1fr))", html)

    def test_search_focus_shortcut_switches_mode_from_agent_or_settings(self) -> None:
        """Focusing search input via '/' or Ctrl+K from agent/settings tabs must switch to deep mode."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("if (state.mode === 'agent' || state.mode === 'settings')", html)

    def test_url_scrape_switches_mode_to_deep(self) -> None:
        """Entering a URL to scrape must switch to deep mode so the split-view and drawer are visible."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("if (state.mode !== 'deep')", html)
        self.assertIn("setMode('deep', true)", html)

    def test_ime_composition_guard_in_suggest(self) -> None:
        """Verify IME composition guard (e.isComposing || e.keyCode === 229) is present in suggest keydown."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("if (e.isComposing || e.keyCode === 229) return;", html)

    def test_enter_key_selection_on_active_suggestion(self) -> None:
        """Verify Enter key explicitly commits and submits the active suggestion item."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("activeSuggestIndex >= 0 && items[activeSuggestIndex]", html)

    def test_markdown_escaped_brackets_link_parsing(self) -> None:
        """Verify markdown link regex handles escaped brackets AND trailing backslashes properly."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(r"\[((?:\\.|[^\]\\\n<>])+)\]", html)
        self.assertIn(r"label.replace(/\\([\\\[\]])/g, '$1')", html)

        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "Node.js is required to execute WebUI markdown parser tests")
        assert node_bin is not None
        with open(os.path.join(os.path.dirname(__file__), "webui", "app.js"), encoding="utf-8") as fh:
            js_src = fh.read()
        escape_m = re.search(r"(^      function escapeHtml\(str\) \{.*?^      \})", js_src, re.MULTILINE | re.DOTALL)
        safe_url_m = re.search(r"(^      function safeHttpUrl\(url\) \{.*?^      \})", js_src, re.MULTILINE | re.DOTALL)
        fmt_m = re.search(
            r"(^      function formatMarkdownLink\(title, url\) \{.*?^      \})", js_src, re.MULTILINE | re.DOTALL
        )
        render_m = re.search(
            r"(^      function renderSimpleMarkdown\(md\) \{.*?^      \})",
            js_src,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(escape_m)
        self.assertIsNotNone(safe_url_m)
        self.assertIsNotNone(fmt_m)
        self.assertIsNotNone(render_m)
        assert escape_m and safe_url_m and fmt_m and render_m
        driver = (
            "\n".join([escape_m.group(1), safe_url_m.group(1), fmt_m.group(1), render_m.group(1)])
            + r"""
const mdLine = '[dir\\\\](https://a.example) and [second \\[tag\\]](https://b.example)';
const out1 = renderSimpleMarkdown(mdLine);
const built = formatMarkdownLink('C:\\dir\\[v1]', 'https://c.example') + ' + ' + formatMarkdownLink('plain', 'https://d.example');
const out2 = renderSimpleMarkdown(built);
console.log(JSON.stringify({ out1: out1, out2: out2 }));
"""
        )
        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=True,
        )
        parsed = json.loads(proc.stdout)
        self.assertEqual(parsed["out1"].count("<a "), 2)
        self.assertIn(">dir\\</a>", parsed["out1"])
        self.assertIn(">second [tag]</a>", parsed["out1"])
        self.assertEqual(parsed["out2"].count("<a "), 2)
        self.assertIn(">C:\\dir\\[v1]</a>", parsed["out2"])

    def test_card_navigation_focus_and_aria_attributes(self) -> None:
        """Verify j/k card navigation marks the active card with aria-current and focuses it without scroll hijack."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("if (isSel) c.setAttribute('aria-current', 'true');", html)
        self.assertIn("else c.removeAttribute('aria-current');", html)
        self.assertIn("targetCard.setAttribute('tabindex', '-1')", html)
        self.assertIn("targetCard.focus({ preventScroll: true })", html)

    def test_selected_card_video_and_image_styles(self) -> None:
        """Verify .video-card.selected-card and .image-card.selected-card styles exist in CSS."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn(".video-card.selected-card {", html)
        self.assertIn(".image-card.selected-card {", html)

    def test_classic_pagination_fraction_indicator_format(self) -> None:
        """Verify classic-page-indicator avoids hard-coded '/ 10' total and updates dynamically."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('id="classic-page-indicator" class="pill">ページ 1</span>', html)
        self.assertIn("indicator.textContent = hasMore ? ('ページ ' + page + ' (次あり)') : ('ページ ' + page);", html)
        self.assertIn("updateClassicPagination(page, items)", html)

    def test_classic_pagination_empty_subsequent_page_retains_prev_button(self) -> None:
        """Verify page > 1 with empty results displays exhaustion state while preserving pagination navigation."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("if (page > 1)", html)
        self.assertIn("これ以上の検索結果はありません", html)
        self.assertIn("updateClassicPagination(page, []);", html)

    def test_btn_save_general_prefs_error_handling(self) -> None:
        """Verify btn-save-general-prefs handles HTTP errors and displays error toast on failure."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("addListener('btn-save-general-prefs'", html)
        self.assertIn("showToast('一般設定の保存に失敗しました'", html)
        self.assertIn("showToast('一般設定を保存しました');", html)
        self.assertNotIn(
            "}).finally(function () {\n          showToast('一般設定を保存しました');\n        });",
            html,
        )

    def test_direct_answers_safe_object_extraction(self) -> None:
        """Verify direct answers extract text from object payloads before rendering."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("a.answer || a.text || a.content || JSON.stringify(a)", html)
        self.assertIn("classic-answer-box", html)

    def test_classic_scrape_error_formatting(self) -> None:
        """Verify classic scrape drawer presents errors with alert icon rather than plain text."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("icon('alert') + ' 抽出エラー: ' + escapeHtml(res.error)", html)


class TestWebUIRefinedBehaviors(unittest.TestCase):
    """Test rate limiter configurability, single persistence execution, and autocompleter unicode."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)

    def test_apply_settings_cookies_sets_cookie_attributes(self) -> None:
        """apply_settings_cookies sets disabled_engines, enabled_engines, safesearch, autocomplete."""

        class MockResp:
            def __init__(self) -> None:
                self.cookies: dict[str, str] = {}

            def set_cookie(self, key: str, value: str, **kwargs: Any) -> None:
                self.cookies[key] = value

        resp = MockResp()
        payload = {
            "disabled_engines": ["duckduckgo", "brave"],
            "enabled_engines": ["google", "bing"],
            "safesearch": 1,
            "autocomplete": "off",
        }
        webui_next.apply_settings_cookies(resp, payload)
        self.assertEqual(resp.cookies.get("disabled_engines"), "duckduckgo,brave")
        self.assertEqual(resp.cookies.get("enabled_engines"), "google,bing")
        self.assertEqual(resp.cookies.get("safesearch"), "1")
        self.assertEqual(resp.cookies.get("autocomplete"), "off")

    def test_rate_limiter_bypass_via_env(self) -> None:
        """SEARXNG_RATE_LIMIT=0/false disables rate limiter completely."""
        with patch.dict(os.environ, {"SEARXNG_RATE_LIMIT": "false"}):
            self.assertFalse(webui_next._is_rate_limiting_enabled())
            # Rapid requests should never be blocked
            for _ in range(50):
                self.assertTrue(webui_next._rate_limit_check("test-bypass-ip"))

    def test_rate_limiter_env_capacity_and_refill(self) -> None:
        """SEARXNG_RATE_CAPACITY and SEARXNG_RATE_REFILL override defaults."""
        with patch.dict(os.environ, {"SEARXNG_RATE_CAPACITY": "42.0", "SEARXNG_RATE_REFILL": "2.5"}):
            self.assertEqual(webui_next._get_rate_capacity(), 42.0)
            self.assertEqual(webui_next._get_rate_refill(), 2.5)

    def test_rate_limiter_lru_eviction_under_capacity(self) -> None:
        """When bucket table reaches _RATE_MAX_BUCKETS, oldest buckets are evicted so new clients are served."""
        with webui_next._RATELOCK:
            orig_max = webui_next._RATE_MAX_BUCKETS
            orig_buckets = webui_next._RATE_BUCKETS.copy()
        try:
            with webui_next._RATELOCK:
                webui_next._RATE_MAX_BUCKETS = 3
                webui_next._RATE_BUCKETS.clear()

            # Fill to max capacity
            self.assertTrue(webui_next._rate_limit_check("client-1"))
            self.assertTrue(webui_next._rate_limit_check("client-2"))
            self.assertTrue(webui_next._rate_limit_check("client-3"))
            self.assertEqual(len(webui_next._RATE_BUCKETS), 3)

            # Fourth client should succeed via LRU eviction, and table size remains bounded
            self.assertTrue(webui_next._rate_limit_check("client-4"))
            self.assertLessEqual(len(webui_next._RATE_BUCKETS), 3)
            self.assertIn("client-4", webui_next._RATE_BUCKETS)
            self.assertNotIn("client-1", webui_next._RATE_BUCKETS)
        finally:
            with webui_next._RATELOCK:
                webui_next._RATE_MAX_BUCKETS = orig_max
                webui_next._RATE_BUCKETS.clear()
                webui_next._RATE_BUCKETS.update(orig_buckets)

    def test_settings_engines_post_calls_save_once(self) -> None:
        """POST /api/settings/engines should call save_engines_settings_data once and apply cookies."""
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with (
            patch("webui_next.save_engines_settings_data") as mock_save,
            patch("webui_next.apply_settings_cookies") as mock_apply,
        ):
            mock_save.return_value = {"success": True, "synced_settings_yml": True}
            resp = client.post("/api/settings/engines", json={"enabled_engines": ["google"]})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(mock_save.call_count, 1)
            self.assertEqual(mock_apply.call_count, 1)

    def test_settings_engines_post_rejects_cross_origin(self) -> None:
        """CSRF guard: a POST with a foreign Origin header must be rejected with 403.

        Regression test for the DNS-rebinding / cross-site state-change vector:
        without this guard any web page in the user's browser could POST JSON
        to /api/settings/engines and rewrite config/settings.yml.
        """
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with patch("webui_next.save_engines_settings_data") as mock_save:
            resp = client.post(
                "/api/settings/engines",
                json={"enabled_engines": ["google"]},
                headers={"Origin": "https://evil.example.com"},
            )
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(mock_save.call_count, 0)

    def test_settings_engines_post_rejects_untrusted_host(self) -> None:
        """CSRF guard: a POST whose Host header names a non-local host must be rejected.

        Blocks DNS rebinding, where an attacker-controlled domain resolves to
        127.0.0.1 and thus bypasses same-origin policy entirely.
        """
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with patch("webui_next.save_engines_settings_data") as mock_save:
            resp = client.post(
                "/api/settings/engines",
                json={"enabled_engines": ["google"]},
                headers={"Host": "attacker.example.com"},
            )
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(mock_save.call_count, 0)

    def test_settings_engines_post_accepts_configured_bind_address(self) -> None:
        """CSRF guard: a POST to a non-loopback SEARXNG_BIND_ADDRESS must be trusted."""
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with (
            patch.dict(os.environ, {"SEARXNG_BIND_ADDRESS": "192.168.1.100"}),
            patch("webui_next.save_engines_settings_data") as mock_save,
            patch("webui_next.apply_settings_cookies"),
        ):
            mock_save.return_value = {"success": True}
            resp = client.post(
                "/api/settings/engines",
                json={"enabled_engines": ["google"]},
                headers={"Host": "192.168.1.100:8888"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(mock_save.call_count, 1)

    def test_settings_engines_post_accepts_local_origin(self) -> None:
        """CSRF guard: same-origin POSTs from the local UI keep working."""
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with (
            patch("webui_next.save_engines_settings_data") as mock_save,
            patch("webui_next.apply_settings_cookies"),
        ):
            mock_save.return_value = {"success": True}
            resp = client.post(
                "/api/settings/engines",
                json={"enabled_engines": ["google"]},
                headers={"Origin": "http://127.0.0.1:8888"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(mock_save.call_count, 1)

    def test_settings_engines_post_trailing_slash_rejects_cross_origin(self) -> None:
        """Trailing slash on state-changing routes must NOT bypass CSRF Origin check."""
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with patch("webui_next.save_engines_settings_data") as mock_save:
            resp = client.post(
                "/api/settings/engines/",
                json={"enabled_engines": ["google"]},
                headers={"Origin": "https://evil.example.com"},
            )
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(mock_save.call_count, 0)

    def test_save_engines_rejects_yaml_injection_names(self) -> None:
        """Engine names with YAML structure characters must never reach settings.yml or cookies."""
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        payload = {
            "enabled_engines": ["google", "x\n- name: injected_engine\n    disabled: false"],
            "disabled_engines": ["  ", "a" * 200],
        }
        with patch("webui_next.sync_engines_to_settings_file_result") as mock_sync:
            mock_sync.return_value = webui_next.EngineSyncResult(changed=False, settings_path="settings.yml")
            resp = client.post("/api/settings/engines", json=payload)
            self.assertEqual(resp.status_code, 200)
            saved_call = mock_sync.call_args
            enabled_names = saved_call.args[0] if saved_call.args else saved_call.kwargs.get("enabled_engines", [])
            self.assertEqual(enabled_names, ["google"])
            set_cookies = "\n".join(resp.headers.getlist("Set-Cookie"))
            self.assertNotIn("injected_engine", set_cookies)
            self.assertIn("google", set_cookies)

    def test_apply_settings_cookies_flags(self) -> None:
        """Settings cookies are set with SameSite=Lax and HttpOnly (CSRF hardening)."""

        class FakeResponse:
            def __init__(self) -> None:
                self.cookies: dict[str, dict[str, Any]] = {}

            def set_cookie(self, key: str, value: str, **kwargs: Any) -> None:
                self.cookies[key] = kwargs

        resp = FakeResponse()
        webui_next.apply_settings_cookies(resp, {"enabled_engines": ["google"], "safesearch": "1"})
        for name in ("enabled_engines", "safesearch"):
            self.assertEqual(resp.cookies[name].get("samesite"), "Lax", name)
            self.assertTrue(resp.cookies[name].get("httponly"), name)

    def test_scrape_pipeline_blocks_private_urls(self) -> None:
        """execute_scrape_pipeline must validate URLs before invoking scrape_func (SSRF defense-in-depth)."""
        called: list[str] = []

        def fake_scrape(url: str, **kwargs: Any) -> dict[str, Any]:
            called.append(url)
            return {"content": "x"}

        res = webui_next.agentic_search.execute_scrape_pipeline("http://127.0.0.1:8888/admin", fake_scrape)
        self.assertTrue(res.get("error"))
        self.assertEqual(called, [], "scrape_func must not be invoked for loopback URLs")

        res2 = webui_next.agentic_search.execute_scrape_pipeline("http://169.254.169.254/latest/meta-data", fake_scrape)
        self.assertTrue(res2.get("error"))
        self.assertEqual(called, [], "scrape_func must not be invoked for link-local URLs")

    def test_retrieval_service_count_semantics(self) -> None:
        """RetrievalService.search honors count=0 (no results) and never returns negative slices."""

        def fake_search(**kwargs: Any) -> dict[str, Any]:
            return {
                "results": [
                    {"url": f"https://example{i}.com/", "title": f"t{i}", "content": f"c{i}", "engine": "bing"}
                    for i in range(5)
                ]
            }

        svc = webui_next.retrieval_service.RetrievalService(search_func=fake_search, scrape_func=None)
        resp = svc.search(query="test", mode="fast", count=0)
        self.assertEqual(len(resp.results), 0, "count=0 must return 0 results (was 1 via '0 or X' fallback)")

        resp_neg = svc.search(query="test", mode="fast", count=-3)
        self.assertEqual(len(resp_neg.results), 0, "negative count must not slice candidates negatively")

        resp_two = svc.search(query="test", mode="fast", count=2)
        self.assertEqual(len(resp_two.results), 2)

    def test_dedup_does_not_collapse_boilerplate_results(self) -> None:
        """Distinct results sharing boilerplate-heavy snippets must survive deduplication.

        Regression test: bigram Jaccard of templated snippets differing by one
        character scored ~0.93 > the 0.85 threshold, collapsing 10 distinct
        SERP results into 1.
        """
        items = [
            {
                "url": f"https://example{i}.com/page",
                "title": f"Result {i}: Distinct topic number {i}",
                "content": (f"unique body {i} ") * 5,
                "engine": "bing",
            }
            for i in range(10)
        ]
        import deduplication

        deduped = deduplication.deduplicate_results(items, query="test")
        self.assertEqual(len(deduped), 10)

        # True duplicates must still merge
        dup_items = [
            {
                "url": "https://a.com/x",
                "title": "Python 3.13 release notes",
                "content": "Python 3.13 was released with many new features and improvements for developers.",
                "engine": "bing",
            },
            {
                "url": "https://a.com/x?utm_source=t",
                "title": "Python 3.13 release notes",
                "content": "Python 3.13 was released with many new features and improvements for developers.",
                "engine": "google",
            },
        ]
        deduped2 = deduplication.deduplicate_results(dup_items, query="python")
        self.assertEqual(len(deduped2), 1)

    def test_dedup_fuzzy_inputs_are_capped(self) -> None:
        """Levenshtein inputs are truncated so untrusted 4KB titles cannot stall the pipeline (CPU DoS)."""
        import time

        import deduplication

        a = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do " * 70)[:4000]
        b = a[:-1] + "X"
        t0 = time.perf_counter()
        for _ in range(10):
            deduplication.text_similarity(a, b)
        elapsed = (time.perf_counter() - t0) / 10
        self.assertLess(elapsed, 0.05, f"fuzzy compare took {elapsed * 1000:.1f}ms avg; input cap regressed?")

    def test_workspace_html_load_failure_falls_back_to_embedded(self) -> None:
        """_load_ai_workspace_html must not raise when a webui source file is unreadable."""
        with (
            patch("builtins.open", side_effect=OSError("file locked by another process")),
            patch("webui_next.logger") as mock_logger,
        ):
            html = webui_next._load_ai_workspace_html()
        self.assertIn("<!DOCTYPE html>", html)
        mock_logger.warning.assert_called_once()

    def test_mcp_rejects_non_dict_params(self) -> None:
        """MCP tools/call with non-object params returns -32602, not -32603 with leaked internals."""
        import mcp_server

        resp = mcp_server.process_message(
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": 123})
        )
        self.assertIsNotNone(resp)
        self.assertEqual(resp["error"]["code"], -32602)

    def test_mcp_internal_error_is_sanitized(self) -> None:
        """MCP tools/call handler failures must not echo raw exception text to the client."""
        import mcp_server

        with patch.object(mcp_server, "handle_tools_call", side_effect=RuntimeError("secret /etc/passwd path")):
            resp = mcp_server.process_message(
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "searxng_search"}})
            )
        assert resp is not None
        err = resp.get("error") or {}
        self.assertEqual(err.get("code"), -32603)
        self.assertNotIn("secret", str(err.get("message")))

    def test_mcp_id_null_request_gets_response(self) -> None:
        """A JSON-RPC request with explicit id:null is a request, not a notification."""
        import mcp_server

        resp = mcp_server.process_message(json.dumps({"jsonrpc": "2.0", "id": None, "method": "ping"}))
        self.assertIsNotNone(resp)
        self.assertIsNone(resp.get("id"))

    def test_search_in_process_rejects_foreign_base_url(self) -> None:
        """_search_in_process drops non-local base_url values (SSRF via HTTP fallback)."""
        with patch("webui_next.searxng_client.search") as mock_client_search:
            mock_client_search.return_value = {"query": "q", "results": []}
            webui_next._search_in_process(
                webapp_mod=None,
                query="test",
                base_url="http://192.168.1.10:8080/internal",
            )
            passed_base = mock_client_search.call_args.kwargs.get("base_url")
            self.assertIsNone(passed_base, "foreign base_url must be dropped before the HTTP fallback")

            mock_client_search.reset_mock()
            webui_next._search_in_process(
                webapp_mod=None,
                query="test",
                base_url="http://127.0.0.1:8888",
            )
            passed_base_ok = mock_client_search.call_args.kwargs.get("base_url")
            self.assertEqual(passed_base_ok, "http://127.0.0.1:8888", "loopback base_url must still be honored")

            # Custom SEARXNG_PORT is honored
            mock_client_search.reset_mock()
            with patch.dict(os.environ, {"SEARXNG_PORT": "9000"}):
                webui_next._search_in_process(
                    webapp_mod=None,
                    query="test",
                    base_url="http://127.0.0.1:9000",
                )
                passed_custom_port = mock_client_search.call_args.kwargs.get("base_url")
                self.assertEqual(passed_custom_port, "http://127.0.0.1:9000", "configured SEARXNG_PORT must be honored")

    def test_query_language_zh_not_ja(self) -> None:
        """Han-only queries are classified as Chinese, not Japanese."""
        from query_pipeline import QueryProcessor

        self.assertEqual(QueryProcessor.detect_language("机器学习 教程"), "zh")
        self.assertEqual(QueryProcessor.detect_language("機械学習の使い方"), "ja")

    def test_detect_freshness_accepts_any_year(self) -> None:
        """Freshness year detection must not be hardcoded to 2024-2030."""
        from query_pipeline import QueryProcessor

        self.assertEqual(QueryProcessor.detect_freshness("best gpu 2031"), "2031")
        self.assertEqual(QueryProcessor.detect_freshness("best gpu 2026"), "2026")
        self.assertIsNone(QueryProcessor.detect_freshness("best gpu ever"))

    def test_autocompleter_cjk_raw_response_encoding(self) -> None:
        """Unified autocompleter JSON output preserves non-ASCII characters directly without \\uXXXX escapes."""
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        class MockSearxAutocomplete:
            def __init__(self) -> None:
                self.backends: dict[str, Any] = {"duckduckgo": None}

            @staticmethod
            def search_autocomplete(backend: str, q: str, lang: str) -> list[str]:
                return ["検索エンジン", "検索結果"]

        mock_ac = MockSearxAutocomplete()
        with (
            patch.dict("sys.modules", {"searx.autocomplete": mock_ac}),
            patch("searx.autocomplete", mock_ac, create=True),
        ):
            resp = client.get("/autocompleter?q=検&format=json")
            self.assertEqual(resp.status_code, 200)
            raw_text = resp.get_data(as_text=True)
            self.assertIn("検索エンジン", raw_text)
            self.assertNotIn(r"\u691c", raw_text)

    def test_ai_info_does_not_reflect_untrusted_host(self) -> None:
        """Generated MCP configs must never embed an attacker-controlled Host header."""
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        resp = client.get("/api/ai_info", headers={"Host": "attacker.example.com"})
        self.assertEqual(resp.status_code, 403)

        trusted = client.get("/api/ai_info", headers={"Host": "127.0.0.1:8888"})
        self.assertEqual(trusted.status_code, 200)
        trusted_cfg = json.loads(trusted.get_json()["snippets"]["opencode_json"])
        self.assertEqual(
            trusted_cfg["mcp"]["searxng"]["environment"]["SEARXNG_BASE_URL"],
            "http://127.0.0.1:8888",
        )


class TestSyncEnginesSettingsFile(unittest.TestCase):
    """Test sync_engines_to_settings_file atomic write, retry backoff, and EXDEV fallback."""

    def test_sync_engines_enables_and_disables_in_yaml(self) -> None:
        import tempfile

        import yaml

        initial_yaml = (
            "engines:\n"
            "  - name: google\n"
            "    engine: google\n"
            "    disabled: false\n"
            "  - name: bing\n"
            "    engine: bing\n"
            "    disabled: true\n"
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            changed = webui_next.sync_engines_to_settings_file(
                enabled_engines=["bing"],
                disabled_engines=["google"],
                settings_path=cfg_path,
            )
            self.assertTrue(changed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                content = f.read()
            parsed = yaml.safe_load(content)
            by_name = {entry["name"]: entry["disabled"] for entry in parsed["engines"]}
            self.assertTrue(by_name["google"])
            self.assertFalse(by_name["bing"])

    def test_sync_engines_retries_on_transient_permission_error(self) -> None:
        import tempfile

        initial_yaml = "engines:\n  - name: google\n    disabled: false\n"
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            real_replace = os.replace
            attempts = 0

            def faulty_replace(src: str, dst: str) -> None:
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise PermissionError("Access is denied (transient lock)")
                real_replace(src, dst)

            with patch("webui_next.os.replace", side_effect=faulty_replace):
                changed = webui_next.sync_engines_to_settings_file(
                    disabled_engines=["google"],
                    settings_path=cfg_path,
                )
            self.assertTrue(changed)
            self.assertEqual(attempts, 3)
            with open(cfg_path, "r", encoding="utf-8") as f:
                self.assertIn("disabled: true", f.read())

    def test_sync_engines_fallback_on_cross_device_exdev(self) -> None:
        import errno
        import tempfile

        initial_yaml = "engines:\n  - name: google\n    disabled: false\n"
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            def exdev_replace(src: str, dst: str) -> None:
                err = OSError(errno.EXDEV, "Invalid cross-device link")
                err.winerror = 17
                raise err

            with (
                patch("webui_next.os.replace", side_effect=exdev_replace),
                patch("webui_next.shutil.move", wraps=shutil.move) as spy_move,
            ):
                changed = webui_next.sync_engines_to_settings_file(
                    disabled_engines=["google"],
                    settings_path=cfg_path,
                )
            self.assertTrue(changed)
            self.assertGreaterEqual(spy_move.call_count, 1)
            with open(cfg_path, "r", encoding="utf-8") as f:
                self.assertIn("disabled: true", f.read())

    def test_sync_engines_appends_enabled_engine_without_guessing_module(self) -> None:
        """A newly enabled default engine gets a name-only override, never a guessed module."""
        import tempfile

        initial_yaml = "engines:\n  - name: google\n    engine: google\n    disabled: false\n"
        fake_engines = FakeSearxEnginesModule("searx.engines")
        fake_engines.engines = {"google": object(), "arch linux wiki": object()}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            with patch.dict(sys.modules, {"searx.engines": fake_engines}):
                changed = webui_next.sync_engines_to_settings_file(
                    enabled_engines=["google", "arch linux wiki"],
                    settings_path=cfg_path,
                )
            self.assertTrue(changed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertEqual(content.count("- name: arch linux wiki"), 1)
            self.assertIn("disabled: false", content)
            # A display name is not an engine module path.
            self.assertNotIn("engine: arch linux wiki", content)
            self.assertEqual(content.count("- name: google"), 1)

    def test_sync_engines_persists_disabled_default_engine_as_name_only_override(self) -> None:
        """A disabled default engine missing from the user config needs a name-only override."""
        import tempfile

        initial_yaml = "engines:\n  - name: google\n    engine: google\n    disabled: false\n"
        fake_engines = FakeSearxEnginesModule("searx.engines")
        fake_engines.engines = {"google": object(), "arch linux wiki": object()}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            with patch.dict(sys.modules, {"searx.engines": fake_engines}):
                changed = webui_next.sync_engines_to_settings_file(
                    disabled_engines=["arch linux wiki"],
                    settings_path=cfg_path,
                )
            self.assertTrue(changed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertEqual(content.count("- name: arch linux wiki"), 1)
            self.assertIn("disabled: true", content)
            # A display name is not an engine module path.
            self.assertNotIn("engine: arch linux wiki", content)
            self.assertEqual(content.count("- name: google"), 1)

    def test_sync_engines_matches_headers_with_inline_comments(self) -> None:
        """An inline YAML comment must not hide an engine from matching."""
        import tempfile

        initial_yaml = "engines:\n  - name: google  # main engine\n    engine: google\n    disabled: false\n"
        fake_engines = FakeSearxEnginesModule("searx.engines")
        fake_engines.engines = {"google": object()}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            with patch.dict(sys.modules, {"searx.engines": fake_engines}):
                changed = webui_next.sync_engines_to_settings_file(
                    disabled_engines=["google"],
                    settings_path=cfg_path,
                )
            self.assertTrue(changed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertEqual(content.count("- name: google"), 1)
            self.assertIn("- name: google  # main engine", content)
            self.assertIn("disabled: true", content)

    def test_sync_engines_creates_engines_section_for_merged_config(self) -> None:
        """`use_default_settings` configs without an engines key still persist overrides."""
        import tempfile

        import yaml

        initial_yaml = "use_default_settings: true\ngeneral:\n  instance_name: test\n"
        fake_engines = FakeSearxEnginesModule("searx.engines")
        fake_engines.engines = {"arch linux wiki": object(), "bing images": object()}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            with patch.dict(sys.modules, {"searx.engines": fake_engines}):
                changed = webui_next.sync_engines_to_settings_file(
                    disabled_engines=["arch linux wiki", "bing images"],
                    settings_path=cfg_path,
                )
                self.assertTrue(changed)
                with open(cfg_path, "r", encoding="utf-8") as f:
                    content = f.read()
                data = yaml.safe_load(content)
                self.assertTrue(data["use_default_settings"])
                self.assertEqual(
                    data["engines"],
                    [
                        {"name": "arch linux wiki", "disabled": True},
                        {"name": "bing images", "disabled": True},
                    ],
                )
                # Entries are separated by a single newline, not a blank line.
                self.assertNotIn("\n\n  - name:", content)

                # A second save must be a no-op (no duplicated entries).
                self.assertFalse(
                    webui_next.sync_engines_to_settings_file(
                        disabled_engines=["arch linux wiki", "bing images"], settings_path=cfg_path
                    )
                )

    def test_sync_engines_replaces_inline_empty_engines_list(self) -> None:
        """`engines: []` must be expanded in place, not shadowed by a duplicate key."""
        import tempfile

        import yaml

        initial_yaml = "use_default_settings: true\nengines: []\n"
        fake_engines = FakeSearxEnginesModule("searx.engines")
        fake_engines.engines = {"arch linux wiki": object()}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            with patch.dict(sys.modules, {"searx.engines": fake_engines}):
                changed = webui_next.sync_engines_to_settings_file(
                    enabled_engines=["arch linux wiki"],
                    settings_path=cfg_path,
                )
            self.assertTrue(changed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertEqual(content.count("engines:"), 1)
            data = yaml.safe_load(content)
            self.assertEqual(data["engines"], [{"name": "arch linux wiki", "disabled": False}])

    def test_sanitize_local_base_url_blocks_remote_hosts(self) -> None:
        """Verify _sanitize_local_base_url allows loopback SearXNG URLs and rejects remote SSRF targets."""
        self.assertEqual(webui_next._sanitize_local_base_url("http://127.0.0.1:8888/"), "http://127.0.0.1:8888")
        self.assertEqual(webui_next._sanitize_local_base_url("http://localhost:8888"), "http://localhost:8888")
        self.assertIsNone(webui_next._sanitize_local_base_url("http://169.254.169.254"))
        self.assertIsNone(webui_next._sanitize_local_base_url("https://evil.example.com:8888"))
        self.assertIsNone(webui_next._sanitize_local_base_url(None))

    def test_sync_engines_rejects_yaml_injection_names(self) -> None:
        """Verify sync_engines_to_settings_file ignores engine names with newlines or YAML structure characters."""
        import tempfile

        initial_yaml = "engines:\n  - name: google\n    engine: google\n    disabled: false\n"
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            changed = webui_next.sync_engines_to_settings_file(
                enabled_engines=["evil\n  - name: pwned\n    disabled: false"],
                disabled_engines=["bad: [1, 2]"],
                settings_path=cfg_path,
            )
            self.assertFalse(changed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertNotIn("pwned", content)
            self.assertNotIn("bad:", content)

    def test_save_engines_noop_is_reported_as_synced(self) -> None:
        """An already-matching settings.yml is a success, not a write failure."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write("engines:\n  - name: google\n    engine: google\n    disabled: false\n")
            payload = {"enabled_engines": ["google"], "disabled_engines": []}
            with patch.dict(os.environ, {"SEARXNG_SETTINGS_PATH": cfg_path}):
                first = webui_next.save_engines_settings_data(None, payload)
                second = webui_next.save_engines_settings_data(None, payload)
            self.assertTrue(first["synced_settings_yml"])
            self.assertTrue(second["synced_settings_yml"])

    def test_save_engines_reports_missing_settings_file(self) -> None:
        """A missing settings.yml must be reported as an unsynced write."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            missing = os.path.join(tmp_dir, "missing.yml")
            with patch.dict(os.environ, {"SEARXNG_SETTINGS_PATH": missing}):
                result = webui_next.save_engines_settings_data(None, {"enabled_engines": ["google"]})
            self.assertFalse(result["synced_settings_yml"])

    def test_engine_save_ui_reports_settings_sync_failure(self) -> None:
        """Engine save failures must surface err.message, re-enable controls, and keep the unsaved flag."""
        html = webui_next.AI_WORKSPACE_HTML
        start = html.find("addListener('btn-save-settings-engines'")
        end = html.find("function applySearchPreferenceControls", start)
        self.assertNotEqual(start, -1)
        self.assertNotEqual(end, -1)
        handler = html[start:end]
        self.assertIn("postSettingsJsonWithTimeout(", handler)
        self.assertIn("fetch('/api/settings/engines'", html)
        self.assertIn(".then(parseJsonResponse)", html)
        self.assertIn("if (unsavedSaveBtn) unsavedSaveBtn.disabled = true;", handler)
        self.assertIn("if (unsavedDiscardBtn) unsavedDiscardBtn.disabled = true;", handler)
        self.assertIn("保存に失敗しました", handler)
        self.assertIn("err.message", handler)
        catch_idx = handler.find(".catch(")
        self.assertNotEqual(catch_idx, -1)
        then_body = handler[:catch_idx]
        catch_body = handler[catch_idx:]
        self.assertIn("setUnsavedChanges(false)", then_body)
        self.assertNotIn("setUnsavedChanges(false)", catch_body)
        self.assertIn("if (unsavedSaveBtn) unsavedSaveBtn.disabled = false;", catch_body)
        self.assertIn("if (unsavedDiscardBtn) unsavedDiscardBtn.disabled = false;", catch_body)

    def test_frontend_xss_and_accessibility_bundle_invariants(self) -> None:
        """Verify bundled WebUI includes image URL sanitization, separated unsaved live status, and modifier guards."""
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("function safeImageUrl(", html)
        self.assertIn('id="unsaved-bar" class="unsaved-bar"', html)
        self.assertIn('<span class="unsaved-text" role="status" aria-live="polite">', html)
        self.assertIn("t.setAttribute('aria-selected'", html)
        self.assertIn("if (e.altKey && !e.ctrlKey && !e.metaKey)", html)

    def test_general_preferences_save_updates_storage_on_success_only(self) -> None:
        """Verify general preferences POST updates localStorage only after server acknowledgment."""
        html = webui_next.AI_WORKSPACE_HTML
        start = html.find("addListener('btn-save-general-prefs'")
        end = html.find("addListener('btn-reset-general-prefs'")
        self.assertNotEqual(start, -1)
        self.assertNotEqual(end, -1)
        btn_handler = html[start:end]
        self.assertIn("postSettingsJsonWithTimeout(", btn_handler)
        helper_start = html.find("function postSettingsJsonWithTimeout(")
        helper_end = html.find("function loadGeneralPreferences(", helper_start)
        self.assertNotEqual(helper_start, -1)
        self.assertIn("fetch('/api/settings/engines'", html[helper_start:helper_end])
        then_idx = btn_handler.find(".then(function () {")
        self.assertNotEqual(then_idx, -1)
        then_block = btn_handler[then_idx:]
        self.assertIn("safeSetStorage('sxng_pref_mode', mode)", then_block)
        self.assertIn("safeSetStorage('sxng_pref_safesearch', ss)", then_block)


class TestUnit5RegressionFixes(unittest.TestCase):
    """Regression coverage for Unit 5 WebUI backend and frontend fixes."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)

    def test_sync_engines_quotes_only_yaml_ambiguous_names(self) -> None:
        import tempfile

        import yaml

        initial_yaml = "engines:\n  - name: google\n    engine: google\n    disabled: false\n"
        fake_engines = FakeSearxEnginesModule("searx.engines")
        fake_engines.engines = {"true": object(), "arch linux wiki": object()}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)
            with patch.dict(sys.modules, {"searx.engines": fake_engines}):
                changed = webui_next.sync_engines_to_settings_file(
                    enabled_engines=["true", "arch linux wiki"],
                    settings_path=cfg_path,
                )
            self.assertTrue(changed)
            with open(cfg_path, "r", encoding="utf-8") as f:
                content = f.read()
            self.assertIn("- name: 'true'", content)
            self.assertIn("- name: arch linux wiki", content)
            parsed = yaml.safe_load(content)
            names = [entry["name"] for entry in parsed["engines"]]
            self.assertIn("true", names)

    def test_state_change_guard_rejects_malformed_origin_and_referer(self) -> None:
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with patch("webui_next.save_engines_settings_data") as mock_save:
            r1 = client.post(
                "/api/settings/engines", json={"enabled_engines": ["google"]}, headers={"Origin": "http://[invalid"}
            )
            r2 = client.post(
                "/api/settings/engines", json={"enabled_engines": ["google"]}, headers={"Referer": "http://[::1"}
            )
            self.assertEqual(r1.status_code, 403)
            self.assertEqual(r2.status_code, 403)
            self.assertEqual(mock_save.call_count, 0)

    def test_parse_helpers_and_per_ssl_scrape_clients_isolation(self) -> None:
        import contextlib
        import socket

        self.assertEqual(webui_next._parse_int(True, 5, 1, 10), 5)
        self.assertEqual(webui_next._parse_float("nan", 2.5, 1.0, 10.0), 2.5)
        self.assertEqual(webui_next._parse_float(False, 2.5, 1.0, 10.0), 2.5)

        fake_client_true = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {}
        fake_client_true.stream.return_value.__enter__.return_value = mock_resp

        fake_client_false = MagicMock()
        fake_webapp = types.SimpleNamespace(
            _is_blocked_scrape_host=lambda h: False,
            _is_reserved_scrape_host=lambda h: False,
            _is_ip_blocked=lambda ip: False,
            _scrape_clients={True: fake_client_true, False: fake_client_false},
            _scrape_client=fake_client_false,
            _scrape_client_verify_ssl=False,
            _scrape_client_lock=contextlib.nullcontext(),
            _read_scrape_response=lambda resp, max_duration=15.0: "<html><body>hi</body></html>",
            pinned_dns=lambda h, ips, p: contextlib.nullcontext(),
            httpx=MagicMock(),
            trafilatura=types.SimpleNamespace(extract=lambda html, **kw: "hi"),
        )
        addrs = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            patch.dict(os.environ, {"SEARXNG_SCRAPE_VERIFY_SSL": "true"}),
            patch("webui_next.socket.getaddrinfo", return_value=addrs),
        ):
            res = webui_next._scrape_url_direct(fake_webapp, "https://example.com/")
        self.assertEqual(res.get("content"), "hi")
        fake_client_false.close.assert_not_called()
        fake_client_true.stream.assert_called_once()

    def test_csrf_guard_port_non_loopback_and_clear_cookies_get(self) -> None:
        """CSRF guard must validate ports, reject localhost Origin on non-loopback targets, and protect GET /clear_cookies."""
        app = Flask(__name__)

        @app.route("/clear_cookies")
        def clear_cookies() -> str:
            return "cleared"

        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with patch("webui_next.save_engines_settings_data") as mock_save:
            mock_save.return_value = {"success": True}
            # Different loopback port against explicit Host:port must be rejected
            r_port = client.post(
                "/api/settings/engines",
                json={"enabled_engines": ["google"]},
                headers={"Host": "127.0.0.1:8888", "Origin": "http://localhost:9999"},
            )
            self.assertEqual(r_port.status_code, 403)

            # Same loopback port against explicit Host:port is allowed
            r_ok = client.post(
                "/api/settings/engines",
                json={"enabled_engines": ["google"]},
                headers={"Host": "127.0.0.1:8888", "Origin": "http://localhost:8888"},
            )
            self.assertEqual(r_ok.status_code, 200)

            # Non-loopback deployment must NEVER accept Origin: http://localhost:8888
            with patch.dict(os.environ, {"SEARXNG_BASE_URL": "https://search.example.com"}):
                r_non_local = client.post(
                    "/api/settings/engines",
                    json={"enabled_engines": ["google"]},
                    headers={"Host": "search.example.com", "Origin": "http://localhost:8888"},
                )
                self.assertEqual(r_non_local.status_code, 403)

                r_same_public = client.post(
                    "/api/settings/engines",
                    json={"enabled_engines": ["google"]},
                    headers={"Host": "search.example.com", "Origin": "https://search.example.com"},
                )
                self.assertEqual(r_same_public.status_code, 200)

        # GET /clear_cookies subresource or cross-site requests must be rejected
        r_img = client.get("/clear_cookies", headers={"Host": "127.0.0.1:8888", "Sec-Fetch-Dest": "image"})
        self.assertEqual(r_img.status_code, 403)
        r_ref = client.get(
            "/clear_cookies",
            headers={"Host": "127.0.0.1:8888", "Referer": "https://evil.example.com/csrf.html"},
        )
        self.assertEqual(r_ref.status_code, 403)
        # Same-origin navigation GET /clear_cookies still works
        r_nav = client.get(
            "/clear_cookies",
            headers={
                "Host": "127.0.0.1:8888",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Dest": "document",
                "Referer": "http://127.0.0.1:8888/preferences",
            },
        )
        self.assertEqual(r_nav.status_code, 200)

    def test_autocompleter_runs_fallback_when_upstream_returns_empty(self) -> None:
        """Fallback autocomplete must trigger when orig_autocompleter exists but returns empty/errors."""
        app = Flask(__name__)

        @app.route("/autocompleter")
        def autocompleter() -> tuple[str, int, dict[str, str]]:
            return "[]", 200, {"Content-Type": "application/json"}

        webui_next.register_next_webui(app, None)
        client = app.test_client()

        fake_ac = types.SimpleNamespace(
            backends={"duckduckgo": object(), "google": object()},
            search_autocomplete=lambda backend, q, loc: [f"{q} docs", f"{q} tutorial"],
        )
        with patch.dict(sys.modules, {"searx.autocomplete": fake_ac}):
            resp = client.get("/autocompleter?q=fastapi", headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), ["fastapi docs", "fastapi tutorial"])

    def test_general_prefs_roundtrip_reset_and_falsy_zero_routing(self) -> None:
        """General prefs save/read/reset and falsy-zero JSON param prioritization behave cleanly."""
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        # General prefs POST without engine lists must succeed without settings.yml error
        save_resp = client.post(
            "/api/settings/engines",
            json={"safesearch": "2", "autocomplete": "google", "default_mode": "classic"},
        )
        self.assertEqual(save_resp.status_code, 200)
        save_data = save_resp.get_json()
        self.assertTrue(save_data["synced_settings_yml"])

        get_resp = client.get("/api/settings/engines")
        self.assertEqual(get_resp.status_code, 200)
        get_data = get_resp.get_json()
        self.assertEqual(get_data.get("safesearch"), "2")
        self.assertEqual(get_data.get("autocomplete"), "google")

        # Reset preferences deletes HttpOnly preference cookies cleanly
        reset_resp = client.post("/api/settings/engines", json={"reset_preferences": True})
        self.assertEqual(reset_resp.status_code, 200)
        set_cookies = reset_resp.headers.getlist("Set-Cookie")
        self.assertTrue(any(c.startswith("safesearch=;") for c in set_cookies))

        # Falsy-zero JSON key must NOT fall through to alias key
        captured: dict[str, Any] = {}

        def mock_deep(*args: Any, **kwargs: Any) -> dict[str, Any]:
            captured.update(kwargs)
            return {"query": "test", "results": []}

        with patch.object(webui_next, "execute_server_deep_search", side_effect=mock_deep):
            zero_resp = client.post("/deep_search", json={"q": "test", "max_results": 0, "count": 40})
        self.assertEqual(zero_resp.status_code, 200)
        self.assertEqual(captured.get("max_results"), 1)

    def test_scrape_url_direct_non_dict_client_no_close_race_and_redirect_deadline(self) -> None:
        """Non-dict legacy _scrape_client must not be closed mid-flight, and redirect loop stops at deadline."""
        import contextlib
        import socket

        old_client = MagicMock()
        new_client = MagicMock()
        mock_ok = MagicMock(status_code=200, headers={})
        new_client.stream.return_value.__enter__.return_value = mock_ok

        fake_httpx = MagicMock()
        fake_httpx.Client.return_value = new_client
        fake_httpx.Limits.return_value = object()
        fake_httpx.Timeout.side_effect = lambda *a, **kw: ("timeout", a, kw)

        fake_webapp = types.SimpleNamespace(
            _is_blocked_scrape_host=lambda h: False,
            _is_reserved_scrape_host=lambda h: False,
            _is_ip_blocked=lambda ip: False,
            _scrape_clients=None,
            _scrape_client=old_client,
            _scrape_client_verify_ssl=False,
            _scrape_client_lock=contextlib.nullcontext(),
            _read_scrape_response=lambda resp, max_duration=15.0: "<html><body>ok</body></html>",
            pinned_dns=lambda h, ips, p: contextlib.nullcontext(),
            httpx=fake_httpx,
            trafilatura=types.SimpleNamespace(extract=lambda html, **kw: "ok"),
        )
        addrs = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with (
            patch.dict(os.environ, {"SEARXNG_SCRAPE_VERIFY_SSL": "true"}),
            patch("webui_next.socket.getaddrinfo", return_value=addrs),
        ):
            res = webui_next._scrape_url_direct(fake_webapp, "https://example.com/")
        self.assertEqual(res.get("content"), "ok")
        old_client.close.assert_not_called()

        # Expired redirect deadline should abort immediately
        mock_redir = MagicMock(status_code=302, headers={"location": "https://example.com/hop2"})
        new_client.stream.return_value.__enter__.return_value = mock_redir
        fake_webapp._scrape_clients = {True: new_client}
        with (
            patch.dict(os.environ, {"SEARXNG_SCRAPE_VERIFY_SSL": "true"}),
            patch("webui_next.socket.getaddrinfo", return_value=addrs),
            patch("webui_next.time.monotonic", side_effect=[100.0, 100.1, 200.0]),
        ):
            res_timeout = webui_next._scrape_url_direct(fake_webapp, "https://example.com/", timeout=1.0)
        self.assertIn("deadline", res_timeout.get("error", "").lower())

    def test_frontend_bundle_favicon_privacy_state_and_settings_diff(self) -> None:
        """Verify favicon no-referrer helper, removal of dead state.lastData/state.raw, and minimal engine settings diff."""
        html = webui_next.AI_WORKSPACE_HTML
        # All Google favicon requests must go through createFaviconElement with no-referrer
        self.assertEqual(html.count("google.com/s2/favicons"), 1)
        fn_start = html.find("function createFaviconElement(domain)")
        self.assertNotEqual(fn_start, -1)
        fn_end = html.find("return fav;", fn_start)
        self.assertNotEqual(fn_end, -1)
        self.assertIn("fav.referrerPolicy = 'no-referrer'", html[fn_start:fn_end])

        # Dead state.raw typo and unused state.lastData must both be gone
        self.assertNotIn("state.raw =", html)
        self.assertNotIn("state.lastData", html)

        # Engine save uses override/diff tracking instead of posting all engines unconditionally
        self.assertIn("_origEnabled", html)
        self.assertIn("reset_preferences: true", html)
        # Consistent reset count without conflicting '#opt-count = 5' override
        reset_start = html.find("addListener('btn-reset-general-prefs'")
        self.assertNotEqual(reset_start, -1)
        toast_idx = html.find("showToast('初期設定を復元しました'", reset_start)
        self.assertNotEqual(toast_idx, -1)
        reset_block = html[reset_start:toast_idx]
        self.assertNotIn("opt-count').value = '5'", reset_block)

    def test_reset_preferences_resets_server_prefs_and_returns_defaults(self) -> None:
        """ISSUE-06: reset_preferences resets server-side key_value_settings and awaits fetch in UI."""
        ss_setting = MagicMock()
        ac_setting = MagicMock()
        fake_prefs = types.SimpleNamespace(
            key_value_settings={"safesearch": ss_setting, "autocomplete": ac_setting},
        )
        fake_webapp = types.SimpleNamespace(
            sxng_request=types.SimpleNamespace(preferences=fake_prefs),
            searx=types.SimpleNamespace(settings={"search": {"safe_search": 0, "autocomplete": "google"}}),
        )
        res = webui_next.save_engines_settings_data(fake_webapp, {"reset_preferences": True})
        self.assertTrue(res["success"])
        self.assertEqual(res["safesearch"], "0")
        self.assertEqual(res["autocomplete"], "google")
        ss_setting.parse.assert_called_once_with("0")
        ac_setting.parse.assert_called_once_with("google")

        html = webui_next.AI_WORKSPACE_HTML
        reset_start = html.find("addListener('btn-reset-general-prefs'")
        reset_end = html.find("loadAgentHub()", reset_start)
        self.assertNotEqual(reset_start, -1)
        self.assertNotEqual(reset_end, -1)
        reset_js = html[reset_start:reset_end]
        self.assertIn("postSettingsJsonWithTimeout({ reset_preferences: true })", reset_js)
        then_idx = reset_js.find(".then(function (res)")
        toast_idx = reset_js.find("showToast('初期設定を復元しました'")
        self.assertNotEqual(then_idx, -1)
        self.assertNotEqual(toast_idx, -1)
        self.assertLess(then_idx, toast_idx)
        self.assertIn("初期設定の復元に失敗しました", reset_js)


class TestReviewBatch4WebUIFixes(unittest.TestCase):
    """Regression tests for Batch 4 YAML scoping, ASCII port bounds, Balanced UI, and markdown fixes."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)

    def test_webui_bundle_matches_embedded_html(self) -> None:
        from webui import bundle

        self.assertEqual(bundle.build_ai_workspace_html(), webui_next._EMBEDDED_AI_WORKSPACE_HTML)

    def test_sync_engines_non_first_key_and_section_scope(self) -> None:
        import tempfile

        import yaml

        initial_yaml = (
            "prior:\n"
            "- decoy_item\n"
            "engines:\n"
            "  - engine: duckduckgo\n"
            "    headers:\n"
            "      name: decoy_subkey\n"
            "    name: 'duckduckgo'  # inline note\n"
            "    disabled: true  # keep note\n"
            "other_section:\n"
            "  - name: duckduckgo\n"
            "    disabled: true\n"
        )
        fake_engines = FakeSearxEnginesModule("searx.engines")
        fake_engines.engines = {"duckduckgo": object()}
        with tempfile.TemporaryDirectory() as tmp_dir:
            cfg_path = os.path.join(tmp_dir, "settings.yml")
            with open(cfg_path, "w", encoding="utf-8") as f:
                f.write(initial_yaml)

            with patch.dict(sys.modules, {"searx.engines": fake_engines}):
                changed = webui_next.sync_engines_to_settings_file(
                    enabled_engines=["duckduckgo"],
                    settings_path=cfg_path,
                )
            self.assertTrue(changed)
            with open(cfg_path, encoding="utf-8") as fh:
                updated = fh.read()
            self.assertEqual(updated.count("name: 'duckduckgo'") + updated.count("name: duckduckgo"), 2)
            parsed = yaml.safe_load(updated)
            self.assertFalse(parsed["engines"][0]["disabled"])
            self.assertTrue(parsed["other_section"][0]["disabled"])
            self.assertIn("# keep note", updated)

    def test_non_ascii_and_out_of_range_port_guards(self) -> None:
        with patch.dict(os.environ, {"SEARXNG_PORT": "\u00b2"}):
            self.assertIsNone(webui_next._sanitize_local_base_url("http://127.0.0.1:\u00b2"))
        with patch.dict(os.environ, {"SEARXNG_PORT": "99999"}):
            self.assertIsNone(webui_next._sanitize_local_base_url("http://127.0.0.1:99999"))
        with patch.dict(os.environ, {"SEARXNG_PORT": "9" * 50}):
            self.assertIsNone(webui_next._sanitize_local_base_url("http://127.0.0.1:8889"))

        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client(use_cookies=False)
        resp_unicode_port = client.post(
            "/api/settings/engines",
            json={"enabled_engines": ["google"]},
            headers={"Host": "127.0.0.1:\u00b2"},
        )
        self.assertEqual(resp_unicode_port.status_code, 403)
        for bad_host in ("127.0.0.1:\u00b2", "127.0.0.1:99999", "[::1]:bad", "127.0.0.1:" + "9" * 5000):
            with app.test_request_context(
                "/api/settings/engines",
                method="POST",
                json={"enabled_engines": ["google"]},
                headers={"Host": bad_host},
            ):
                guard_resp = app.preprocess_request()
            self.assertIsNotNone(guard_resp, f"Expected 403 guard response for Host={bad_host[:24]!r}")
            assert guard_resp is not None
            resp_obj = app.make_response(guard_resp)
            self.assertEqual(resp_obj.status_code, 403, f"Expected 403 for Host={bad_host[:24]!r}")

    def test_deep_search_and_retrieval_mode_case_insensitive_and_balanced_option(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('<option value="balanced">', html)
        self.assertIn("function normalizeSearchResponse(", html)
        self.assertIn("effectiveInitMode === 'balanced'", html)

        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        seen_modes: list[str] = []

        def fake_ret(**kwargs: Any) -> dict[str, Any]:
            seen_modes.append(str(kwargs.get("mode")))
            return {"schema_version": "1.0", "results": [], "search": {"mode": kwargs.get("mode")}, "warnings": []}

        with patch.object(webui_next, "execute_server_retrieval_search", side_effect=fake_ret):
            r1 = client.get("/deep_search?q=test&mode=%20BALANCED%20")
            r2 = client.get("/api/retrieval?q=test&mode=%20DEEP%20")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(seen_modes, ["balanced", "deep"])

        recorded: list[tuple[str, str]] = []

        def fake_unified(**kwargs: Any) -> dict[str, Any]:
            recorded.append((str(kwargs.get("mode")), str(kwargs.get("search_depth"))))
            return {"query": "test", "results": [], "markdown": ""}

        with patch.object(webui_next.agentic_search, "execute_unified_search", side_effect=fake_unified):
            webui_next.execute_server_deep_search("test", mode=" BALANCED ", search_depth=" BALANCED ")
        self.assertEqual(recorded, [("balanced", "balanced")])

    def test_js_syntax_and_node_normalization_and_embed_helpers(self) -> None:
        import subprocess

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "Node.js is required for JS syntax and behavior checks")
        assert node_bin is not None
        app_js_path = os.path.join(os.path.dirname(__file__), "webui", "app.js")
        subprocess.run([node_bin, "--check", app_js_path], timeout=30, check=True)

        # Verify SIMPLE_EMBED_JS Hangul tokens and clean escapeMdLink
        self.assertIn(r"\uac00-\ud7af", webui_next.SIMPLE_EMBED_JS)
        self.assertNotIn(r"'\\\]'", webui_next.SIMPLE_EMBED_JS)
        embed_script = (
            webui_next.SIMPLE_EMBED_JS[
                webui_next.SIMPLE_EMBED_JS.find("function estimateTokens(") : webui_next.SIMPLE_EMBED_JS.find(
                    "function copyText("
                )
            ]
            + "\n"
            + webui_next.SIMPLE_EMBED_JS[
                webui_next.SIMPLE_EMBED_JS.find("function escapeMdLink(") : webui_next.SIMPLE_EMBED_JS.find(
                    "function buildPageMarkdown("
                )
            ]
            + "\nconsole.log(JSON.stringify({ tok: estimateTokens('안녕하세요'), md: escapeMdLink('a\\\\[b]', 'https://e.co/(x)') }));"
        )
        proc1 = subprocess.run(
            [node_bin, "-e", embed_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=True,
        )
        out1 = json.loads(proc1.stdout)
        self.assertGreaterEqual(out1["tok"], 3)
        self.assertEqual(out1["md"]["title"], "a\\\\\\[b\\]")
        self.assertEqual(out1["md"]["url"], "https://e.co/%28x%29")

        # Verify app.js normalizeSearchResponse on Retrieval v1.0 schema
        with open(app_js_path, encoding="utf-8") as fh:
            js_src = fh.read()
        est_m = re.search(r"(^      function estimateTokens\(text\) \{.*?^      \})", js_src, re.MULTILINE | re.DOTALL)
        norm_m = re.search(
            r"(^      function normalizeSearchResponse\(res, fallbackDepth, query\) \{.*?^      \})",
            js_src,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(est_m)
        self.assertIsNotNone(norm_m)
        assert est_m and norm_m
        norm_script = (
            est_m.group(1)
            + "\n"
            + norm_m.group(1)
            + """
const retrievalSample = {
  schema_version: '1.0',
  query: { original: 'q', normalized: 'q', intent: 'code' },
  search: { mode: 'balanced', partial: true, elapsed_ms: 42 },
  warnings: ['timeout'],
  markdown: '## Result\\nhello',
  results: [
    {
      title: 'Doc',
      url: 'https://example.org/doc',
      domain: 'example.org',
      score: 1.8,
      engines: ['google', 'github'],
      snippet: 'Fallback snippet',
      evidence: [{ heading: 'Install', text: 'Run pip install' }]
    }
  ]
};
console.log(JSON.stringify(normalizeSearchResponse(retrievalSample, 'balanced', 'q')));
"""
        )
        proc2 = subprocess.run(
            [node_bin, "-e", norm_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=True,
        )
        norm_out = json.loads(proc2.stdout)
        self.assertEqual(norm_out["depthLabel"], "balanced")
        self.assertEqual(norm_out["intentLabel"], "code")
        self.assertEqual(norm_out["resultsCount"], 1)
        self.assertEqual(norm_out["scrapedCount"], 1)
        self.assertEqual(norm_out["elapsedMs"], 42)
        self.assertTrue(norm_out["partial"])
        self.assertEqual(norm_out["items"][0]["source"], "google, github")
        self.assertEqual(norm_out["items"][0]["content"], "Fallback snippet")
        self.assertEqual(norm_out["items"][0]["highlights"], ["[Install] Run pip install"])

        # Verify bundle matches _EMBEDDED_AI_WORKSPACE_HTML and formatFetchErrorInfo classifies HTTP vs network errors
        from webui import bundle as webui_bundle

        self.assertEqual(webui_bundle.build_ai_workspace_html(), webui_next._EMBEDDED_AI_WORKSPACE_HTML)
        parse_m = re.search(
            r"(^      function parseJsonResponse\(r\) \{.*?^      \})", js_src, re.MULTILINE | re.DOTALL
        )
        fmt_err_m = re.search(
            r"(^      function formatFetchErrorInfo\(err, httpLabel, netLabel\) \{.*?^      \})",
            js_src,
            re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(parse_m)
        self.assertIsNotNone(fmt_err_m)
        assert parse_m and fmt_err_m
        err_script = (
            parse_m.group(1)
            + "\n"
            + fmt_err_m.group(1)
            + """
Promise.all([
  parseJsonResponse({ ok: false, status: 400, text: async () => JSON.stringify({ error: 'SSRF blocked' }) })
    .catch((e) => formatFetchErrorInfo(e, '抽出エラー', '通信エラー')),
  Promise.resolve(formatFetchErrorInfo(new TypeError('Failed to fetch'), '抽出エラー', '通信エラー'))
]).then(([httpRes, netRes]) => console.log(JSON.stringify({ httpRes, netRes })));
"""
        )
        proc_err = subprocess.run(
            [node_bin, "-e", err_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=True,
        )
        err_out = json.loads(proc_err.stdout)
        self.assertTrue(err_out["httpRes"]["isHttp"])
        self.assertEqual(err_out["httpRes"]["heading"], "抽出エラー")
        self.assertEqual(err_out["httpRes"]["message"], "SSRF blocked")
        self.assertFalse(err_out["netRes"]["isHttp"])
        self.assertEqual(err_out["netRes"]["heading"], "通信エラー")

        # Verify _scrape_url_direct static check passes resolve_dns=False when supported by 2-arg host blocker
        seen_resolve_dns: list[bool | None] = []

        def _fake_blocked_host(host: str, *, resolve_dns: bool = True) -> bool:
            _ = host
            seen_resolve_dns.append(resolve_dns)
            return True

        fake_webapp = types.SimpleNamespace(
            _normalize_scrape_host=lambda h: str(h or "").strip().lower(),
            _is_blocked_scrape_host=_fake_blocked_host,
            pinned_dns=MagicMock(),
            BlockedScrapeHostError=ValueError,
        )
        blocked_res = webui_next._scrape_url_direct(fake_webapp, "https://example.org/test")
        self.assertEqual(seen_resolve_dns, [False])
        self.assertEqual(blocked_res.get("error_code"), "blocked")

    def test_deep_search_never_forces_disabled_google_and_autocompleter_avoids_google_fallback(self) -> None:
        """Deep Search without explicit `engines` must respect disabled engines and autocomplete avoids Google."""
        recorded_forms: list[dict[str, str]] = []

        def fake_get_sq(prefs: Any, form: dict[str, str]) -> tuple[Any, Any, list[Any], list[Any], str]:
            recorded_forms.append(dict(form))
            disabled = set(prefs.engines.get_disabled()) if hasattr(prefs, "engines") else set()
            selected: list[Any] = []
            if "engines" in form:
                for eng in [x.strip() for x in form["engines"].split(",") if x.strip()]:
                    selected.append(types.SimpleNamespace(name=eng, category="general"))
            else:
                for eng in ("bing", "brave", "google", "duckduckgo"):
                    if (eng, "general") not in disabled:
                        selected.append(types.SimpleNamespace(name=eng, category="general"))
            return types.SimpleNamespace(engineref_list=selected), None, [], [], "all"

        class DummyPrefs:
            class _Engines:
                @staticmethod
                def get_disabled() -> list[tuple[str, str]]:
                    return [("google", "general")]

            engines = _Engines()

        class DummySearch:
            def __init__(self, sq: Any, req: Any, plugins: Any) -> None:
                self.sq = sq

            def search(self) -> dict[str, Any]:
                return {"results": []}

        fake_webapp = types.SimpleNamespace(
            sxng_request=types.SimpleNamespace(preferences=DummyPrefs(), user_plugins=[]),
            get_search_query_from_webapp=fake_get_sq,
            searx=types.SimpleNamespace(search=types.SimpleNamespace(SearchWithPlugins=DummySearch)),
            webutils=types.SimpleNamespace(
                get_json_lite_response=lambda sq, rc: json.dumps(
                    {
                        "results": [
                            {
                                "title": "Result",
                                "url": "https://example.com",
                                "content": "Snippet",
                                "source": "mock",
                            }
                        ]
                        if any(e.name == "google" for e in sq.engineref_list)
                        else [],
                        "engines_selected": [e.name for e in sq.engineref_list],
                    }
                )
            ),
        )

        # Track what engines get_search_query_from_webapp selected during default Deep Search
        selected_engines_runs: list[list[str]] = []
        orig_get_lite = fake_webapp.webutils.get_json_lite_response

        def spy_lite(sq: Any, rc: Any) -> str:
            selected_engines_runs.append([e.name for e in sq.engineref_list])
            return orig_get_lite(sq, rc)

        fake_webapp.webutils.get_json_lite_response = spy_lite

        webui_next.execute_server_deep_search("antigravity", webapp_mod=fake_webapp)
        self.assertEqual(len(recorded_forms), 1)
        self.assertNotIn("engines", recorded_forms[0])
        self.assertEqual(selected_engines_runs, [["bing", "brave", "duckduckgo"]])

        # Explicit engine test (e.g. Settings UI Ping button) must still honor explicit engines=google
        recorded_forms.clear()
        selected_engines_runs.clear()
        webui_next.execute_server_deep_search("test", webapp_mod=fake_webapp, mode="classic", engines="google")
        self.assertEqual(recorded_forms[0].get("engines"), "google")
        self.assertEqual(selected_engines_runs, [["google"]])

        # Autocompleter fallback must not call Google when DuckDuckGo/Brave are configured
        app = Flask(__name__)

        @app.route("/autocompleter")
        def autocompleter() -> tuple[str, int, dict[str, str]]:
            return "[]", 200, {"Content-Type": "application/json"}

        webui_next.register_next_webui(app, None)
        client = app.test_client()
        called_backends: list[str] = []

        def fake_search_ac(backend: str, q: str, loc: str) -> list[str]:
            called_backends.append(backend)
            return []

        fake_ac = types.SimpleNamespace(
            backends={"duckduckgo": object(), "brave": object(), "google": object()},
            search_autocomplete=fake_search_ac,
        )
        with patch.dict(sys.modules, {"searx.autocomplete": fake_ac}):
            resp = client.get("/autocompleter?q=antigravity", headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("google", called_backends)
        self.assertEqual(called_backends, ["duckduckgo", "brave"])


class TestEngineSettingsEnablementNormalization(unittest.TestCase):
    """The Settings dashboard must understand SearXNG's composite engine keys."""

    @staticmethod
    def _engine(name: str, disabled: bool = False) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            name=name,
            disabled=disabled,
            categories=["general"],
            shortcut="",
            about="",
            safesearch=False,
            time_range_support=False,
        )

    def _webapp(self, engines: dict[str, Any], disabled_choices: list[Any]) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            searx=types.SimpleNamespace(engines=types.SimpleNamespace(engines=engines)),
            sxng_request=types.SimpleNamespace(
                preferences=types.SimpleNamespace(
                    engines=types.SimpleNamespace(get_disabled=lambda: list(disabled_choices))
                )
            ),
        )

    def test_preferences_tuple_engine_keys_matched_by_base_name(self) -> None:
        """EnginesSetting.get_disabled() returns (engine, category) tuples."""
        engines = {"google": self._engine("google"), "duckduckgo": self._engine("duckduckgo")}
        data = webui_next.get_engines_settings_data(webapp_mod=self._webapp(engines, [("google", "general")]))
        by_name = {e["name"]: e for e in data["engines"]}
        self.assertFalse(by_name["google"]["enabled"])
        self.assertTrue(by_name["duckduckgo"]["enabled"])
        self.assertEqual(data["active_engines"], 1)

    def test_cookie_composite_engine_keys_matched_by_base_name(self) -> None:
        """Upstream cookies store 'engine__category'; enabled must still win over disabled."""
        engines = {"google": self._engine("google"), "duckduckgo": self._engine("duckduckgo")}
        data = webui_next.get_engines_settings_data(
            webapp_mod=self._webapp(engines, []),
            request_cookies={
                "disabled_engines": "google__general,duckduckgo",
                "enabled_engines": "duckduckgo__general",
            },
        )
        by_name = {e["name"]: e for e in data["engines"]}
        self.assertFalse(by_name["google"]["enabled"])
        self.assertTrue(by_name["duckduckgo"]["enabled"])


class TestStateChangeGuardOriginPorts(unittest.TestCase):
    """Malformed Origin/Referer ports must be rejected as 403, never raise a 500."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)

    def test_invalid_origin_ports_are_rejected(self) -> None:
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with patch("webui_next.save_engines_settings_data") as mock_save:
            for origin in (
                "http://localhost:abc",
                "http://127.0.0.1:999999999999999999999",
                "https://127.0.0.1:-1",
            ):
                with self.subTest(origin=origin):
                    resp = client.post(
                        "/api/settings/engines",
                        json={"enabled_engines": ["google"]},
                        headers={"Origin": origin},
                    )
                    self.assertEqual(resp.status_code, 403)
            mock_save.assert_not_called()


class TestCleanCachePreservesTrackedFiles(unittest.TestCase):
    """clean-cache.ps1 is documented as safe: it must never delete git-tracked files."""

    def test_tracked_translations_and_source_maps_survive_cleanup(self) -> None:
        import subprocess
        import tempfile

        pwsh_bin = shutil.which("pwsh") or shutil.which("powershell")
        git_bin = shutil.which("git")
        if pwsh_bin is None or git_bin is None:
            self.skipTest("pwsh and git are required to execute the cleanup script")
            return

        with tempfile.TemporaryDirectory() as tmp:
            tools_dir = os.path.join(tmp, "tools")
            os.makedirs(tools_dir)
            shutil.copy(os.path.join(SCRIPT_DIR, "clean-cache.ps1"), tools_dir)

            searx_dir = os.path.join(tmp, "python", "Lib", "site-packages", "searx")
            tracked_po = os.path.join(searx_dir, "translations", "en", "LC_MESSAGES", "messages.po")
            tracked_map = os.path.join(searx_dir, "static", "app.js.map")
            untracked_po = os.path.join(searx_dir, "translations", "ja", "LC_MESSAGES", "messages.po")
            pycache = os.path.join(tmp, "python", "__pycache__")
            for path, body in (
                (tracked_po, "msgid 'tracked'\n"),
                (tracked_map, "{}\n"),
                (untracked_po, "msgid 'untracked'\n"),
            ):
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(body)
            os.makedirs(pycache, exist_ok=True)
            with open(os.path.join(pycache, "cached.pyc"), "wb") as fh:
                fh.write(b"bytecode")

            def git(*git_args: str) -> None:
                subprocess.run([git_bin, *git_args], cwd=tmp, timeout=30, check=True, capture_output=True)

            git("init", "-q")
            git("config", "user.email", "test@example.com")
            git("config", "user.name", "Test")
            git("add", os.path.relpath(tracked_po, tmp), os.path.relpath(tracked_map, tmp))
            git("commit", "-qm", "init")

            ps_env = {**os.environ, "POWERSHELL_UPDATECHECK": "Off", "POWERSHELL_TELEMETRY_OPTOUT": "1"}
            proc = subprocess.run(
                [
                    pwsh_bin,
                    "-NonInteractive",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    os.path.join(tools_dir, "clean-cache.ps1"),
                ],
                cwd=tmp,
                stdin=subprocess.DEVNULL,
                env=ps_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(os.path.exists(tracked_po), "tracked .po translation source was deleted")
            self.assertTrue(os.path.exists(tracked_map), "tracked source map was deleted")
            self.assertFalse(os.path.exists(untracked_po), "untracked cache .po should be removed")
            self.assertFalse(os.path.exists(pycache), "__pycache__ should be removed")


class TestAIWorkspaceSourceLoading(unittest.TestCase):
    """AI_WORKSPACE_HTML is built at import time and must never raise."""

    def test_source_decode_error_falls_back_to_embedded_snapshot(self) -> None:
        """A non-UTF-8 source file must not abort the import that serves /ai.

        ``open(..., encoding='utf-8').read()`` raises UnicodeDecodeError (a
        ValueError, not an OSError) for a corrupted or re-encoded file. That
        failure mode has the same consequence as a locked file and must take the
        same embedded-snapshot fallback instead of crashing webapp startup.
        """
        webui_dir = os.path.join(SCRIPT_DIR, "webui")
        with tempfile.TemporaryDirectory() as tmp_dir:
            copy_dir = os.path.join(tmp_dir, "webui")
            shutil.copytree(webui_dir, copy_dir)
            with open(os.path.join(copy_dir, "app.js"), "wb") as f:
                f.write(b"/* \xff\xfe not utf-8 */\n")
            with patch.object(webui_next, "TOOLS_DIR", tmp_dir):
                html = webui_next._load_ai_workspace_html()
        self.assertEqual(html, webui_next._EMBEDDED_AI_WORKSPACE_HTML)

    def test_embedded_snapshot_matches_webui_sources(self) -> None:
        """The fallback copy must stay identical to the tools/webui sources."""
        from webui import bundle

        composed = bundle.build_ai_workspace_html()
        self.assertEqual(
            composed,
            webui_next._EMBEDDED_AI_WORKSPACE_HTML,
            "embedded snapshot is stale; run python tools/webui/bundle.py",
        )


class TestPhase3ApiBoundariesAndSsrfGuards(unittest.TestCase):
    """Phase 3 regressions for rate-limits, CORS/Host guards, redirects, max_tokens, and params."""

    def setUp(self) -> None:
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()

    def tearDown(self) -> None:
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()

    def test_scrape_endpoint_is_rate_limited(self) -> None:
        self.assertIn("/scrape", webui_next._RATE_LIMITED_PATHS)
        app = Flask(__name__)

        @app.route("/scrape", methods=["GET", "POST"])
        def _fake_scrape() -> tuple[str, int]:
            return "ok", 200

        webui_next.register_next_webui(app, None)
        client = app.test_client()
        with (
            webui_next._RATELOCK,
        ):
            webui_next._RATE_BUCKETS.clear()
        with patch.dict(os.environ, {"SEARXNG_RATE_CAPACITY": "1", "SEARXNG_RATE_REFILL": "0.1"}):
            r1 = client.get("/scrape?url=https://example.org")
            self.assertEqual(r1.status_code, 200)
            r2 = client.get("/scrape?url=https://example.org")
            self.assertEqual(r2.status_code, 429)
            self.assertIn("Retry-After", r2.headers)
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()

    def test_api_and_mcp_routes_enforce_host_origin_sec_fetch_and_content_type(self) -> None:
        app = Flask(__name__)

        @app.route("/scrape", methods=["GET", "POST"])
        def _fake_scrape() -> tuple[str, int]:
            return "ok", 200

        webui_next.register_next_webui(app, None)
        client = app.test_client()

        for path in ("/api/scrape_analyze", "/tavily/search", "/exa/search", "/deep_search", "/mcp"):
            r_host = client.post(path, json={"q": "x"}, headers={"Host": "attacker.example.com"})
            self.assertEqual(r_host.status_code, 403, f"Untrusted Host must fail on {path}")
            r_origin = client.post(path, json={"q": "x"}, headers={"Origin": "https://evil.example.com"})
            self.assertEqual(r_origin.status_code, 403, f"Foreign Origin must fail on {path}")
            r_sfs = client.post(path, json={"q": "x"}, headers={"Sec-Fetch-Site": "cross-site"})
            self.assertEqual(r_sfs.status_code, 403, f"cross-site must fail on {path}")

        self.assertEqual(client.get("/scrape", headers={"Host": "attacker.example.com"}).status_code, 403)
        self.assertEqual(client.get("/mcp", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)

        r_ct = client.post("/mcp", data="{}", content_type="text/plain")
        self.assertEqual(r_ct.status_code, 415)

    def test_malformed_json_rejected_and_domain_getlist_and_accept_markdown(self) -> None:
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        for ep in ("/api/settings/engines", "/deep_search", "/api/retrieval", "/api/scrape_analyze"):
            resp = client.post(ep, data="{bad json", content_type="application/json")
            self.assertEqual(resp.status_code, 400, f"Malformed JSON must return 400 on {ep}")

        with patch(
            "webui_next.execute_server_deep_search",
            return_value={"query": "x", "results": [], "markdown": "## OK"},
        ) as mock_ds:
            r_ds = client.get(
                "/deep_search?q=x&include_domains=a.com&include_domains=b.com&exclude_domains=c.com&exclude_site=d.com"
            )
            self.assertEqual(r_ds.status_code, 200)
            self.assertEqual(mock_ds.call_args.kwargs["include_domains"], ["a.com", "b.com"])
            self.assertEqual(mock_ds.call_args.kwargs["exclude_domains"], ["c.com", "d.com"])

        with patch(
            "webui_next.execute_server_retrieval_search",
            return_value={"schema_version": "1.0", "results": [], "markdown": "## Retrieved"},
        ) as mock_ret:
            r_ret = client.get(
                "/api/retrieval?q=x&include_domains=e.com&site=f.com&exclude_domains=g.com",
                headers={"Accept": "text/markdown"},
            )
            self.assertEqual(r_ret.status_code, 200)
            self.assertIn("text/markdown", r_ret.content_type)
            self.assertEqual(r_ret.get_data(as_text=True), "## Retrieved")
            self.assertEqual(mock_ret.call_args.kwargs["include_domains"], ["e.com", "f.com"])
            self.assertEqual(mock_ret.call_args.kwargs["exclude_domains"], ["g.com"])

    def test_scrape_url_direct_propagates_post_redirect_final_url(self) -> None:
        import contextlib
        import threading
        from unittest.mock import MagicMock

        @contextlib.contextmanager
        def _noop_dns(*_args: Any, **_kwargs: Any):
            yield

        class _Resp:
            def __init__(self, status_code: int, headers: dict[str, str], body: str = "") -> None:
                self.status_code = status_code
                self.headers = headers
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *_a: object) -> None:
                return None

            def raise_for_status(self) -> None:
                return None

        fake_client = types.SimpleNamespace(
            stream=MagicMock(
                side_effect=[
                    _Resp(302, {"location": "https://target.example.org/app/article"}),
                    _Resp(200, {"content-type": "text/html"}, '<html><div id="root"></div><script></script></html>'),
                ]
            )
        )
        fake_webapp = types.SimpleNamespace(
            httpx=types.SimpleNamespace(Timeout=lambda *a, **kw: None),
            _scrape_client=fake_client,
            _scrape_client_lock=threading.Lock(),
            _scrape_client_verify_ssl=True,
            _is_blocked_scrape_host=lambda *_a, **_kw: False,
            _is_ip_blocked=lambda *_a, **_kw: False,
            _normalize_scrape_host=lambda h: h,
            pinned_dns=_noop_dns,
            _read_scrape_response=lambda *_a, **_kw: '<html><div id="root"></div><script></script></html>',
            _ScrapeBlockedError=ValueError,
            _ScrapeResponseTooLargeError=ValueError,
        )

        with (
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]),
            patch("content_extractor.looks_like_spa_shell", return_value=True),
            patch("content_extractor.render_js_page_if_needed", return_value="<p>Final SPA text</p>") as mock_js,
            patch(
                "content_extractor.extract_html_content",
                return_value={"content": "Final SPA text", "markdown": "Final SPA text"},
            ) as mock_ehc,
            patch(
                "content_extractor.extract_links_and_assets",
                return_value={"links": [], "images": [], "favicon": ""},
            ) as mock_links,
        ):
            res = webui_next._scrape_url_direct(fake_webapp, "https://short.example.org/go", output_format="markdown")

        final = "https://target.example.org/app/article"
        self.assertEqual(res.get("final_url"), final)
        self.assertEqual(mock_js.call_args.args[0], final)
        self.assertEqual(mock_ehc.call_args.kwargs["url"], final)
        self.assertEqual(mock_links.call_args.kwargs["base_url"], final)

    def test_execute_server_deep_search_allows_20000_max_tokens(self) -> None:
        with patch("agentic_search.execute_unified_search", return_value={"results": []}) as mock_exec:
            webui_next.execute_server_deep_search("test query", max_tokens=20000)
        self.assertEqual(mock_exec.call_args.kwargs["max_tokens"], 20000)


class TestPhase4ContextPreferencesAndAutocompleter(unittest.TestCase):
    """Phase 4 regressions: worker-thread request context, /preferences JSON, and autocompleter locale."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)

    def test_worker_thread_search_reuses_request_context_without_http_fallback(self) -> None:
        from flask import copy_current_request_context, request
        from werkzeug.local import LocalProxy

        app = Flask(__name__)

        class _FakeRC:
            pass

        recorded_prefs: list[Any] = []

        class _FakeSearchWithPlugins:
            def __init__(self, _sq: Any, req: Any, plugins: list[Any]) -> None:
                self.req_obj = req._get_current_object() if hasattr(req, "_get_current_object") else req
                self.plugins = list(plugins)

            def search(self) -> _FakeRC:
                @copy_current_request_context
                def _sub() -> None:
                    recorded_prefs.append(getattr(request, "preferences", None))

                _sub()
                return _FakeRC()

        def _fake_get_sq(prefs: Any, form: dict[str, str]) -> tuple[Any, None, None, None, None]:
            self.assertEqual(prefs, "USER_PREFS")
            return types.SimpleNamespace(query=form.get("q", ""), engineref_list=["mock"]), None, None, None, None

        def _fake_json_lite(sq: Any, _rc: Any) -> str:
            return json.dumps(
                {
                    "results": [
                        {"url": "https://docs.python.org/3/", "title": "Python Docs", "content": f"Info {sq.query}"}
                    ],
                    "answers": [],
                    "infoboxes": [],
                    "suggestions": [],
                }
            )

        fake_webapp = types.SimpleNamespace(
            app=app,
            sxng_request=LocalProxy(lambda: request),
            get_search_query_from_webapp=_fake_get_sq,
            searx=types.SimpleNamespace(search=types.SimpleNamespace(SearchWithPlugins=_FakeSearchWithPlugins)),
            webutils=types.SimpleNamespace(get_json_lite_response=_fake_json_lite),
        )

        with (
            app.test_request_context("/api/retrieval?q=asyncio", headers={"Cookie": "language=ja"}),
            patch("searxng_client.search", side_effect=AssertionError("HTTP fallback must not fire")),
            patch.object(
                webui_next,
                "_scrape_url_direct",
                return_value={"url": "https://docs.python.org/3/", "content": "asyncio documentation body"},
            ),
        ):
            req_getter = getattr(request, "_get_current_object", None)
            req_target = req_getter() if callable(req_getter) else request
            vars(req_target)["preferences"] = "USER_PREFS"
            vars(req_target)["user_plugins"] = ["plug1"]
            res = webui_next.execute_server_retrieval_search(
                query="asyncio",
                webapp_mod=fake_webapp,
                mode="deep",
                count=2,
                use_cache=False,
            )
            self.assertEqual(len(res["results"]), 1)
            self.assertTrue(recorded_prefs)
            self.assertTrue(all(p == "USER_PREFS" for p in recorded_prefs))

    def test_preferences_json_passthrough_and_autocompleter_locale(self) -> None:
        app = Flask(__name__)

        @app.route("/preferences", methods=["GET", "POST"])
        def orig_preferences() -> tuple[Any, int]:
            return app.response_class('{"preferences": true}', mimetype="application/json"), 200

        webui_next.register_next_webui(app, None)
        client = app.test_client()

        r_json = client.get("/preferences?format=json")
        self.assertEqual(r_json.status_code, 200)
        self.assertEqual(r_json.get_json(), {"preferences": True})

        r_accept = client.get("/preferences", headers={"Accept": "application/json"})
        self.assertEqual(r_accept.status_code, 200)

        r_html = client.get("/preferences", headers={"Accept": "text/html"})
        self.assertEqual(r_html.status_code, 302)

        from unittest.mock import MagicMock

        mock_ac = MagicMock(return_value=["python 3"])
        fake_ac = types.SimpleNamespace(
            backends={"duckduckgo": object(), "bing": object()},
            search_autocomplete=mock_ac,
        )
        with patch.dict(sys.modules, {"searx.autocomplete": fake_ac}):
            r_ac1 = client.get("/autocompleter?q=py&locale=ja-JP&backend=duckduckgo")
            self.assertEqual(r_ac1.status_code, 200)
            self.assertEqual(mock_ac.call_args.args, ("duckduckgo", "py", "ja-JP"))

            r_ac2 = client.get(
                "/autocompleter?q=py&backend=bing",
                headers={"Accept-Language": "de-DE,en-US;q=0.8"},
            )
            self.assertEqual(r_ac2.status_code, 200)
            self.assertEqual(mock_ac.call_args.args, ("bing", "py", "de-DE"))


class TestPhase5UiSubpathAndPrivacyFixes(unittest.TestCase):
    """Phase 5 regressions: favicon privacy default, shell escaper cleanup, popstate bounds, embed subpath."""

    def test_favicon_defaults_privacy_preserving_and_popstate_clamps_page(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        fn_start = html.find("function createFaviconElement(domain)")
        self.assertNotEqual(fn_start, -1)
        fn_end = html.find("return fav;", fn_start)
        self.assertNotEqual(fn_end, -1)
        fn_body = html[fn_start:fn_end]
        self.assertIn("safeGetStorage('sxng_pref_ext_favicon', 'off') === 'on'", fn_body)
        self.assertIn("data:image/svg+xml;charset=utf-8,", fn_body)

        esc_start = html.find("function escapeShellDoubleQuoted(str)")
        self.assertNotEqual(esc_start, -1)
        esc_end = html.find("function formatMarkdownLink", esc_start)
        self.assertNotEqual(esc_end, -1)
        esc_body = html[esc_start:esc_end]
        self.assertIn(".replace(/[\\r\\n]+/g, ' ')", esc_body)
        self.assertIn(r'[\\$"`]', esc_body)

        pop_start = html.find("window.addEventListener('popstate'")
        self.assertNotEqual(pop_start, -1)
        pop_end = html.find("suppressUrlSync", pop_start)
        self.assertNotEqual(pop_end, -1)
        pop_slice = html[pop_start:pop_end]
        self.assertIn("Math.max(1, parseInt(p.get('page') || p.get('pageno') || '1', 10) || 1)", pop_slice)

        self.assertIn("_basePrefix", webui_next.SIMPLE_EMBED_JS)


class TestComprehensiveReviewWebUIRegressions(unittest.TestCase):
    """Regression tests for WebUI API boundary, metrics Host guard, malformed JSON, MCP, and client errors."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)

    def test_metrics_endpoints_reject_untrusted_host(self) -> None:
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        for path in ("/api/metrics", "/api/metrics/prometheus", "/metrics"):
            resp = client.get(path, headers={"Host": "attacker.example.com"})
            self.assertEqual(resp.status_code, 403, f"Expected 403 for {path}")

    def test_compat_and_cache_routes_return_400_on_malformed_json(self) -> None:
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        headers = {"Host": "127.0.0.1:8888", "Content-Type": "application/json"}
        for path in ("/api/cache", "/tavily/search", "/exa/search"):
            resp = client.post(path, data="{not valid json", headers=headers)
            self.assertEqual(resp.status_code, 400, f"Expected 400 for malformed JSON on {path}")

    def test_deep_search_forwards_max_tokens_in_balanced_mode(self) -> None:
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with patch("webui_next.execute_server_retrieval_search", return_value={"results": [], "markdown": ""}) as m:
            resp = client.get(
                "/deep_search?q=python&mode=balanced&max_tokens=1500",
                headers={"Host": "127.0.0.1:8888"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(m.call_args.kwargs["max_tokens"], 1500)

    def test_mcp_http_rejects_missing_host_and_client_extracts_http_error_detail(self) -> None:
        import email.message
        import http.client
        import io
        import urllib.error

        import mcp_server
        import searxng_client

        err = mcp_server._validate_mcp_http_headers({}, require_json_ct=False)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertEqual(err[0], 403)

        import contextlib

        http_err = urllib.error.HTTPError(
            "http://127.0.0.1:8888/tavily/search",
            400,
            "Bad Request",
            email.message.Message(),
            io.BytesIO(b'{"error":"Invalid query syntax"}'),
        )
        with contextlib.closing(http_err), patch("searxng_client._safe_urlopen", side_effect=http_err):
            out = searxng_client._post_local_json("/tavily/search", {"query": ""})
        self.assertIn("Invalid query syntax", out["error"])

        with patch("searxng_client._safe_urlopen", side_effect=http.client.BadStatusLine("broken")):
            out2 = searxng_client._post_local_json("/tavily/search", {"query": "ok"})
        self.assertIn("通信/解析エラー", out2["error"])


class TestAutonomousFixCyclePhase56Regressions(unittest.TestCase):
    """Regression coverage for Phase 5 backend security & Phase 6 frontend/bundler fixes."""

    def setUp(self) -> None:
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()
        self.addCleanup(self._clear_rate_buckets)

    @staticmethod
    def _clear_rate_buckets() -> None:
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()

    def test_security_headers_and_metrics_api_key_guard(self) -> None:
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        resp = client.get("/ai")
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(resp.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("frame-ancestors 'none'", resp.headers.get("Content-Security-Policy", ""))

        with patch.dict(os.environ, {"SEARXNG_API_KEY": "secret-k"}, clear=False):
            self.assertEqual(client.get("/metrics").status_code, 401)
            self.assertEqual(client.get("/metrics", headers={"X-API-Key": "secret-k"}).status_code, 200)

    def test_settings_engines_non_json_and_write_failure_handling(self) -> None:
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        non_json = client.post("/api/settings/engines", data="not json", content_type="text/plain")
        self.assertEqual(non_json.status_code, 400)

        with patch("webui_next.sync_engines_to_settings_file_result") as mock_sync:
            mock_sync.return_value = webui_next.EngineSyncResult(
                changed=False, settings_path="settings.yml", error="disk full"
            )
            err_resp = client.post("/api/settings/engines", json={"disabled_engines": ["google"]})
            self.assertEqual(err_resp.status_code, 500)

    def test_frontend_modifier_guard_and_scrape_escape_safety(self) -> None:
        app_js = Path(os.path.join(os.path.dirname(__file__), "webui", "app.js")).read_text(encoding="utf-8")
        self.assertIn("if (e.ctrlKey || e.metaKey || e.altKey) return;", app_js)
        self.assertIn("clearContextState()", app_js)
        self.assertIn("scrape-result-content", app_js)

    def test_post_root_redirects_308_with_form_query_and_persists_default_mode(self) -> None:
        app = Flask(__name__)

        @app.route("/", methods=["GET", "POST"])
        def index() -> str:
            return "legacy"

        webui_next.register_next_webui(app, None)
        client = app.test_client()

        r = client.post("/", data={"q": "redirect_test"}, follow_redirects=False)
        self.assertEqual(r.status_code, 308)
        loc = r.headers.get("Location", "")
        self.assertIn("/search", loc)
        self.assertIn("q=redirect_test", loc)

        resp = Response("ok")
        webui_next.apply_settings_cookies(resp, {"default_mode": "classic"})
        self.assertIn("sxng_pref_mode=classic", "\n".join(resp.headers.getlist("Set-Cookie")))

    def test_bundle_py_prevents_placeholder_injection_and_style_breakout(self) -> None:
        import importlib.util

        bundle_path = os.path.join(os.path.dirname(__file__), "webui", "bundle.py")
        spec = importlib.util.spec_from_file_location("webui_bundle", bundle_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with self.assertRaises(ValueError):
            mod.validate_assets("body { color: red; }</style><script>alert(1)</script>", "<div></div>", "var x = 1;")

        orig_read = Path.read_text

        def _fake_read(self_path: Path, encoding: str | None = None, errors: str | None = None) -> str:
            if self_path.name == "styles.css":
                return "/* {{ JS }} */"
            if self_path.name == "body.html":
                return "<p>ok</p>"
            if self_path.name == "app.js":
                return "var a = 1;"
            return orig_read(self_path, encoding=encoding, errors=errors)

        with patch.object(Path, "read_text", _fake_read):
            out = mod.build_ai_workspace_html()
        self.assertIn("/* {{ JS }} */", out)
        self.assertNotIn("/* var a = 1; */", out)


class TestWebUIScrapeBrowserTLSFallback(unittest.TestCase):
    def test_trafilatura_empty_link_filter(self) -> None:
        import logging

        flt = webui_next._QuietTrafilaturaEmptyLinks()
        empty = logging.LogRecord("trafilatura.xml", logging.WARNING, "", 0, "empty link: %s", ("<a/>",), None)
        other = logging.LogRecord("trafilatura.xml", logging.WARNING, "", 0, "invalid XML: %s", ("x",), None)
        self.assertFalse(flt.filter(empty))
        self.assertTrue(flt.filter(other))

    def test_direct_scrape_curl_cffi_fallback_pins_dns(self) -> None:
        import contextlib
        import socket
        import threading

        import httpx
        from curl_cffi import CurlOpt

        class _FakeResponse:
            def __init__(self):
                self.status_code = 403
                self.headers: dict[str, str] = {}

            def raise_for_status(self):
                raise httpx.HTTPStatusError("403 Forbidden", request=MagicMock(), response=MagicMock())

        class _FakeClient:
            @contextlib.contextmanager
            def stream(self, *args, **kwargs):
                yield _FakeResponse()

        fake_webapp = types.SimpleNamespace(
            httpx=httpx,
            _scrape_client_lock=threading.Lock(),
            _scrape_clients={},
            _scrape_client=None,
            _scrape_client_verify_ssl=True,
            pinned_dns=lambda *a: contextlib.nullcontext(),
            _read_scrape_response=MagicMock(),
            _is_blocked_scrape_host=MagicMock(return_value=False),
            _is_reserved_scrape_host=MagicMock(return_value=False),
            _is_ip_blocked=MagicMock(return_value=False),
            _ScrapeBlockedError=ValueError,
            _ScrapeResponseTooLargeError=RuntimeError,
            trafilatura=None,
        )
        body_bytes = b"<html><body>fallback body</body></html>"
        fb_resp = types.SimpleNamespace(
            status_code=200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=body_bytes,
            iter_content=lambda chunk_size=16384: iter([body_bytes]),
            close=lambda: None,
        )
        fake_session = MagicMock()
        fake_session.get.return_value = fb_resp
        addr = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        with (
            patch.object(httpx, "Client", return_value=_FakeClient()),
            patch("curl_cffi.requests.Session", return_value=fake_session) as mock_session_cls,
            patch.object(socket, "getaddrinfo", return_value=[addr]),
        ):
            result = webui_next._scrape_url_direct(fake_webapp, "https://example.com/page", max_length=200, timeout=5.0)
        self.assertIn("fallback body", result.get("content") or "")
        self.assertEqual(result.get("error_code"), None)
        mock_session_cls.assert_called_once()
        opts = mock_session_cls.call_args.kwargs["curl_options"]
        self.assertIs(mock_session_cls.call_args.kwargs.get("trust_env"), False)
        fake_session.get.assert_called_once()
        self.assertNotIn("curl_options", fake_session.get.call_args.kwargs)
        self.assertIn("example.com:443:93.184.216.34", opts[CurlOpt.RESOLVE])
        self.assertEqual(opts[CurlOpt.NOPROXY], "*")
        self.assertIn(CurlOpt.MAXFILESIZE_LARGE, opts)
        self.assertTrue(fake_session.get.call_args.kwargs["stream"])
        self.assertEqual(fake_session.get.call_args.kwargs["impersonate"], "chrome")
        self.assertFalse(fake_session.get.call_args.kwargs["allow_redirects"])
        fake_session.close.assert_called_once()


class TestUnit5And6WebUIRegressions(unittest.TestCase):
    """Regression tests for WebUI backend security, YAML sync, HTML5 extraction, and bundled app.js invariants."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)

    def test_api_key_misconfigured_fails_closed_and_head_csrf_blocked(self) -> None:
        app = Flask(__name__)
        fake_webapp = types.SimpleNamespace(app=app)
        with patch.dict(os.environ, {"SEARXNG_API_KEY": "short"}):
            webui_next.register_next_webui(app, fake_webapp)
            client = app.test_client()
            resp = client.get("/api/retrieval?q=test")
            self.assertIn(resp.status_code, (401, 503))

        app2 = Flask(__name__)
        fake_webapp2 = types.SimpleNamespace(app=app2)
        with patch.dict(os.environ, {"SEARXNG_API_KEY": "a" * 32}):
            webui_next.register_next_webui(app2, fake_webapp2)
            client2 = app2.test_client()
            r_head = client2.head(
                "/api/settings/engines",
                headers={"X-API-Key": "a" * 32, "Origin": "https://evil.example"},
            )
            self.assertEqual(r_head.status_code, 403)
            r_search = client2.get("/search?q=test&format=json")
            self.assertEqual(r_search.status_code, 401)
            r_ac = client2.get("/autocompleter?q=py")
            self.assertEqual(r_ac.status_code, 401)

    def test_sync_engines_rejects_inline_flow_sequence_and_preserves_indent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            flow_path = os.path.join(td, "flow.yml")
            with open(flow_path, "w", encoding="utf-8") as fh:
                fh.write("engines: [{name: google, disabled: false}]\n")
            res = webui_next.sync_engines_to_settings_file_result(disabled_engines=["google"], settings_path=flow_path)
            self.assertFalse(res.persisted)

            nested_path = os.path.join(td, "nested.yml")
            with open(nested_path, "w", encoding="utf-8") as fh:
                fh.write("engines:\n  - name: google\n    engine: google\n")
            res2 = webui_next.sync_engines_to_settings_file_result(
                disabled_engines=["google"], settings_path=nested_path
            )
            self.assertTrue(res2.persisted)
            updated = Path(nested_path).read_text(encoding="utf-8")
            self.assertIn("    disabled: true", updated)

    def test_html_text_extractor_omitted_head_and_rate_limit_threads(self) -> None:
        import threading

        ext = webui_next._HTMLTextExtractor()
        ext.feed("<html><head><title>Ignored</title><body><p>Visible Body</p></body></html>")
        ext.close()
        self.assertIn("Visible Body", ext.get_text())
        self.assertNotIn("Ignored", ext.get_text())

        results: list[bool] = []
        lock = threading.Lock()

        def worker() -> None:
            ok = webui_next._rate_limit_check("127.0.0.1")
            with lock:
                results.append(ok)

        with patch.dict(os.environ, {"SEARXNG_RATE_CAPACITY": "3", "SEARXNG_RATE_REFILL": "0.0001"}):
            threads = [threading.Thread(target=worker) for _ in range(10)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
        self.assertEqual(len(results), 10)
        self.assertEqual(results.count(True), 3)
        self.assertEqual(results.count(False), 7)

    def test_stacked_content_encoding_rejected(self) -> None:
        import contextlib
        import socket

        import httpx

        class _BombResp:
            status_code = 200

            def __init__(self) -> None:
                self.headers = {"content-type": "text/html", "content-encoding": "gzip, gzip"}

            def raise_for_status(self) -> None:
                return None

            def iter_raw(self):
                yield b"\x1f\x8b"

        class _BombClient:
            @contextlib.contextmanager
            def stream(self, *args, **kwargs):
                yield _BombResp()

        fake_webapp = types.SimpleNamespace(
            httpx=httpx,
            _scrape_client_lock=contextlib.nullcontext(),
            _scrape_clients={},
            _scrape_client=None,
            _scrape_client_verify_ssl=True,
            pinned_dns=lambda *a: contextlib.nullcontext(),
            _read_scrape_response=MagicMock(),
            _is_blocked_scrape_host=MagicMock(return_value=False),
            _is_reserved_scrape_host=MagicMock(return_value=False),
            _is_ip_blocked=MagicMock(return_value=False),
            _ScrapeBlockedError=ValueError,
            _ScrapeResponseTooLargeError=RuntimeError,
            trafilatura=None,
        )
        addr = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        with (
            patch.object(httpx, "Client", return_value=_BombClient()),
            patch.object(socket, "getaddrinfo", return_value=[addr]),
        ):
            out = webui_next._scrape_url_direct(fake_webapp, "https://example.com/bomb", timeout=5.0)
        self.assertEqual(out.get("error_code"), "blocked")

    def test_bundled_app_js_unit6_invariants(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn("if (hubSignal.aborted) return;", html)
        self.assertIn("[^*\\n<>]+", html)
        self.assertIn("ctx-output-panel", html)
        self.assertIn("state.maxTokens", html)


class TestLayerDFixes(unittest.TestCase):
    """Regression coverage for WebUI async state, preference introspection, error and API boundaries."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)
        orig_path = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), orig_path))

    def test_explicit_autocomplete_off_is_not_reported_as_enabled(self) -> None:
        class _Prefs:
            def __init__(self, value: str | None) -> None:
                self._value = value

            def get_value(self, name: str) -> str | None:
                return self._value if name == "autocomplete" else None

        default_ss = webui_next._resolve_general_defaults(None)[1]
        fake = types.SimpleNamespace(sxng_request=types.SimpleNamespace(preferences=_Prefs("")))
        self.assertEqual(webui_next._resolve_active_general_defaults(fake, {}), ("off", default_ss))
        self.assertEqual(
            webui_next._resolve_active_general_defaults(fake, {"autocomplete": "off"}), ("off", default_ss)
        )
        self.assertEqual(webui_next._resolve_active_general_defaults(None, {"autocomplete": ""}), ("off", default_ss))
        enabled = types.SimpleNamespace(sxng_request=types.SimpleNamespace(preferences=_Prefs("duckduckgo")))
        self.assertEqual(webui_next._resolve_active_general_defaults(enabled, {}), ("duckduckgo", default_ss))

    def test_settings_sync_error_does_not_leak_filesystem_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "settings.yml")
            with open(path, "w", encoding="utf-8") as f:
                f.write("search:\n  formats: [html, json]\n")
            with patch("webui_next.os.replace", side_effect=PermissionError(13, "Permission denied", path)):
                res = webui_next.sync_engines_to_settings_file_result(disabled_engines=["google"], settings_path=path)
            self.assertFalse(res.changed)
            self.assertNotIn(tmpdir, res.error or "")
            self.assertNotIn("Permission denied", res.error or "")

    def test_deep_search_balanced_rejects_unsupported_deep_only_params(self) -> None:
        app = Flask(__name__)
        fake_webapp = types.SimpleNamespace(app=app, sxng_request=None)
        webui_next.register_next_webui(app, fake_webapp)
        client = app.test_client()
        with patch.object(webui_next, "execute_server_retrieval_search") as mock_exec:
            resp = client.post("/deep_search", json={"query": "python", "mode": "balanced", "focus_query": "asyncio"})
            self.assertEqual(resp.status_code, 400)
            self.assertIn("focus_query", resp.get_json()["error"])
            self.assertEqual(mock_exec.call_count, 0)
        with patch.object(
            webui_next, "execute_server_retrieval_search", return_value={"error_code": "blocked", "error": "x"}
        ):
            resp2 = client.post("/deep_search", json={"query": "python", "mode": "balanced"})
            self.assertEqual(resp2.status_code, 400)

    def test_frontend_async_cleanup_and_state_guard_invariants(self) -> None:
        html = webui_next.AI_WORKSPACE_HTML
        self.assertIn('.inline-scrape-drawer[data-loading="1"]', html)
        self.assertIn("engineSettingsGeneration !== capturedGen", html)
        self.assertIn("var urlSyncReplace = suppressUrlSync;", html)
        self.assertIn("if (ansContainer) ansContainer.innerHTML = '';", html)
        self.assertIn("setEngineMutationControlsDisabled(true);", html)
        self.assertIn("setEngineMutationControlsDisabled(false);", html)

    def test_deployed_scrape_html_extractor_handles_omitted_head_close(self) -> None:
        import ast
        import importlib.util
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        webapp_src = (root / "python" / "Lib" / "site-packages" / "searx" / "webapp.py").read_text(encoding="utf-8")
        patch_src = (root / "tools" / "apply-patches.py").read_text(encoding="utf-8")
        for label, src in (("webapp.py", webapp_src), ("apply-patches.py", patch_src)):
            has_body_exit = "if self._ignore_tag == 'head' and tag_l == 'body':" in src or "_BODY_CONTENT_TAGS" in src
            self.assertTrue(has_body_exit, f"Missing head-exit handling in {label}")

        # Load _SxngHTMLTextExtractor via importlib from an isolated temp module so this test
        # never triggers searx.webapp.init() side effects or depends on test ordering.
        tree = ast.parse(webapp_src)
        cls_node = next(
            (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "_SxngHTMLTextExtractor"),
            None,
        )
        self.assertIsNotNone(cls_node, "_SxngHTMLTextExtractor not found in deployed webapp.py")
        assert cls_node is not None
        cls_src = ast.get_source_segment(webapp_src, cls_node)
        self.assertIsNotNone(cls_src)
        assert cls_src is not None
        with tempfile.TemporaryDirectory() as td:
            mod_path = os.path.join(td, "sxng_ext_only.py")
            Path(mod_path).write_text(
                "from html.parser import HTMLParser as _SxngHTMLParser\n\n" + cls_src + "\n",
                encoding="utf-8",
            )
            spec = importlib.util.spec_from_file_location("sxng_ext_only", mod_path)
            assert spec and spec.loader
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            extractor = mod._SxngHTMLTextExtractor()
        extractor.feed("<html><head><title>Ignored</title><body><p>Visible Body</p></body></html>")
        extractor.close()
        self.assertIn("Visible Body", extractor.get_text())
        self.assertNotIn("Ignored", extractor.get_text())


class TestLayer6And7Fixes(unittest.TestCase):
    """Targeted regression tests for Layer 6 (webui_next.py) and Layer 7 (tools/webui/*) root-cause fixes."""

    def setUp(self) -> None:
        _reset_rate_buckets()
        self.addCleanup(_reset_rate_buckets)

    # --- Layer 6: Security, CSRF, Cache Invalidation, Timers, Decimal Latency, Privacy ---

    def test_f6_01_autocompleter_csrf_host_guard_and_patch_method(self) -> None:
        app = Flask(__name__)

        @app.route("/autocompleter")
        def autocompleter() -> Any:
            return Response('["py", ["python"]]', mimetype="application/json")

        webui_next.register_next_webui(app, None)
        client = app.test_client()

        with patch.dict(os.environ, {"SEARXNG_RATE_CAPACITY": "1", "SEARXNG_RATE_REFILL": "0.0001"}):
            self.assertEqual(
                client.get("/autocompleter?q=py", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403
            )
            self.assertEqual(
                client.get("/autocompleter?q=py", headers={"Origin": "https://evil.example"}).status_code, 403
            )
            self.assertEqual(client.get("/autocompleter?q=py", headers={"Host": "attacker.example"}).status_code, 403)
            # Rejected requests must not have consumed the single rate-limit token.
            ok = client.get("/autocompleter?q=py", headers={"Host": "127.0.0.1:8888", "Sec-Fetch-Site": "same-origin"})
            self.assertEqual(ok.status_code, 200)

        # Defensively reject cross-origin PATCH on protected paths.
        r_patch = client.patch(
            "/api/settings/engines",
            json={"safesearch": "2"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(r_patch.status_code, 403)

    def test_f6_02_safesearch_and_reset_invalidate_search_cache(self) -> None:
        app = Flask(__name__)
        fake_webapp = types.SimpleNamespace(app=app)
        webui_next.register_next_webui(app, fake_webapp)
        client = app.test_client()
        mock_cache = MagicMock()

        with (
            patch.object(webui_next.retrieval_cache, "get_server_cache", return_value=mock_cache),
            patch("webui_next.save_engines_settings_data", return_value={"success": True, "synced_settings_yml": True}),
        ):
            r1 = client.post("/api/settings/engines", json={"safesearch": "2"})
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(mock_cache.invalidate_search.call_count, 1)

            r2 = client.post("/api/settings/engines", json={"reset_preferences": True})
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(mock_cache.invalidate_search.call_count, 2)

    def test_f6_03_04_05_15_engine_stats_timer_decimal_error_projection_and_lock(self) -> None:
        from decimal import Decimal
        from timeit import default_timer

        eng_ok = types.SimpleNamespace(
            name="alpha",
            disabled=False,
            categories=["general"],
            shortcut="a",
            about="",
            safesearch=True,
            time_range_support=False,
        )
        eng_susp = types.SimpleNamespace(
            name="beta",
            disabled=False,
            categories=["general"],
            shortcut="",
            about="",
            safesearch=False,
            time_range_support=False,
        )
        proc_ok = types.SimpleNamespace(suspend_end_time=float("nan"))
        proc_susp = types.SimpleNamespace(suspend_end_time=default_timer() + 60.0)
        fake_webapp = types.SimpleNamespace(
            searx=types.SimpleNamespace(
                engines=types.SimpleNamespace(engines={"alpha": eng_ok, "beta": eng_susp}, categories={"general": []}),
                search=types.SimpleNamespace(
                    processors=types.SimpleNamespace(PROCESSORS={"alpha": proc_ok, "beta": proc_susp})
                ),
            ),
            sxng_request=None,
        )

        class _FakeHist:
            def __init__(self, count: int, sec: Decimal) -> None:
                self.count = count
                self._sec = sec

            def percentage(self, _p: int) -> Decimal:
                return self._sec

        def _fake_histogram(_k1: str, name: str, _k2: str, _k3: str) -> _FakeHist:
            return _FakeHist(3, Decimal("0.42")) if name == "alpha" else _FakeHist(0, Decimal(0))

        raw_rels = {
            "alpha": {
                "reliability": 98.5,
                "errors": [
                    {
                        "percentage": 12.34,
                        "exception_name": "TimeoutException",
                        "filename": "C:/secret/path/engine.py",
                        "line_no": 42,
                        "code": "api_key = 'secret'",
                        "log_parameters": ("Bearer tok",),
                    }
                ],
            }
        }
        fake_metrics = types.SimpleNamespace(get_reliabilities=lambda _e: raw_rels, histogram=_fake_histogram)
        with patch.dict(sys.modules, {"searx.metrics": fake_metrics}):
            data = webui_next.get_engines_settings_data(webapp_mod=fake_webapp)

        # Must serialize cleanly under stdlib json.dumps (no Decimal / NaN leakage).
        dumped = json.dumps(data, allow_nan=False)
        self.assertIn("TimeoutException", dumped)
        for leak in ("secret/path", "line_no", "api_key = 'secret'", "log_parameters"):
            self.assertNotIn(leak, dumped)

        by_name = {e["name"]: e for e in data["engines"]}
        self.assertEqual(by_name["beta"]["status"], "suspended")
        self.assertGreater(by_name["beta"]["suspend_remaining_sec"], 0)
        self.assertEqual(data["suspended_engines"], 1)
        self.assertIsInstance(by_name["alpha"]["latency_ms"], float)
        self.assertEqual(by_name["alpha"]["latency_ms"], 420.0)
        self.assertIsInstance(data["avg_latency_ms"], float)
        self.assertEqual(data["avg_latency_ms"], 420.0)
        self.assertEqual(by_name["alpha"]["errors"], [{"percentage": 12.3, "exception_name": "TimeoutException"}])

        # Empty reliability stats report None instead of misleading 100.0%.
        fake_metrics_empty = types.SimpleNamespace(
            get_reliabilities=lambda _e: {}, histogram=lambda *_a: _FakeHist(0, Decimal(0))
        )
        with patch.dict(sys.modules, {"searx.metrics": fake_metrics_empty}):
            empty_data = webui_next.get_engines_settings_data(webapp_mod=fake_webapp)
        self.assertIsNone(empty_data["avg_reliability"])
        self.assertEqual(empty_data["avg_latency_ms"], 0.0)
        self.assertIsInstance(empty_data["avg_latency_ms"], float)

    def test_f6_05_get_ai_info_validates_and_quotes_host_url(self) -> None:
        evil = "http://evil.example;rm -rf / #'\r\nX-Bad: 1"
        info = webui_next.get_ai_info(host_url=evil)
        self.assertEqual(info["base_url"], "http://127.0.0.1:8888")
        self.assertNotIn("evil.example", json.dumps(info))
        self.assertNotIn("\r", json.dumps(info))

        ok = webui_next.get_ai_info(host_url="https://search.example.com:8443")
        self.assertEqual(ok["base_url"], "https://search.example.com:8443")
        self.assertIn("https://search.example.com:8443/deep_search", ok["snippets"]["curl_deep_md"])
        self.assertIn("'https://search.example.com:8443/deep_search?", ok["snippets"]["pwsh_deep"])

    def test_f6_06_07_15_scrape_private_fallback_exceptions_redirects_charset_and_max_len(self) -> None:
        import contextlib
        import socket

        import httpx

        class _EncResp:
            status_code = 200

            def __init__(self, enc: str) -> None:
                self.headers = {"content-type": "text/html", "content-encoding": enc}

            def raise_for_status(self) -> None:
                return None

            def iter_raw(self):
                yield b"br-bytes"

        # Partial mock WITHOUT _ScrapeBlockedError / _ScrapeResponseTooLargeError
        addr = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        seen_sock_types: list[Any] = []

        def _spy_getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any):
            seen_sock_types.append(kwargs.get("type"))
            return [addr]

        fake_client = MagicMock()
        fake_client.stream.return_value.__enter__.return_value = _EncResp("br")
        partial_webapp = types.SimpleNamespace(
            httpx=httpx,
            _scrape_client_lock=contextlib.nullcontext(),
            _scrape_clients={True: fake_client},
            _scrape_client=fake_client,
            _scrape_client_verify_ssl=True,
            pinned_dns=lambda *a: contextlib.nullcontext(),
            _read_scrape_response=MagicMock(),
            _is_blocked_scrape_host=MagicMock(return_value=False),
            _is_reserved_scrape_host=MagicMock(return_value=False),
            _is_ip_blocked=MagicMock(return_value=False),
            trafilatura=None,
        )
        with patch("webui_next.socket.getaddrinfo", side_effect=_spy_getaddrinfo):
            br_res = webui_next._scrape_url_direct(partial_webapp, "https://example.com/br", timeout=5.0)
        self.assertEqual(br_res.get("error_code"), "fetch_error")
        self.assertEqual(seen_sock_types, [socket.SOCK_STREAM])

        # Port error reports the actual invalid port value.
        bad_port_res = webui_next._scrape_url_direct(partial_webapp, "https://example.com:70000/", timeout=5.0)
        self.assertEqual(bad_port_res.get("error_code"), "blocked")
        self.assertIn("70000", bad_port_res.get("error", ""))

        # _same_origin must reject None == None.
        with patch.object(webui_next.searxng_client, "_origin_tuple", return_value=None):
            self.assertFalse(webui_next._same_origin("https://a.example", "https://b.example"))

        # 5th redirect hop returning 429 retries once without 'Too many redirects',
        # and curl_cffi shares remaining redirect budget and requests Accept-Encoding: identity.
        cffi_headers_seen: list[str] = []
        seq = [MagicMock(status_code=302, headers={"location": f"https://example.com/h{i}"}) for i in range(1, 5)]
        seq.append(MagicMock(status_code=403, headers={}))
        fake_client.stream.return_value.__enter__.side_effect = seq

        class _FakeCurlOpt:
            NOPROXY = 1
            PROXY = 2
            DNS_CACHE_TIMEOUT = 3
            MAXFILESIZE_LARGE = 4
            RESOLVE = 5

        cffi_hops = [
            types.SimpleNamespace(
                status_code=302,
                headers={"location": "https://example.com/c1"},
                iter_content=lambda chunk_size=16384: iter([]),
                close=lambda: None,
            ),
            types.SimpleNamespace(
                status_code=302,
                headers={"location": "https://example.com/c2"},
                iter_content=lambda chunk_size=16384: iter([]),
                close=lambda: None,
            ),
        ]
        cffi_idx = 0

        class _FakeCffiSession:
            def __init__(self, **_kw: Any) -> None:
                pass

            def get(self, _url: str, headers: dict[str, str] | None = None, **_kw: Any) -> Any:
                nonlocal cffi_idx
                cffi_headers_seen.append((headers or {}).get("Accept-Encoding", ""))
                resp = cffi_hops[cffi_idx]
                cffi_idx += 1
                return resp

            def close(self) -> None:
                pass

        fake_cffi_req = types.SimpleNamespace(Session=_FakeCffiSession)
        fake_curl_cffi = types.SimpleNamespace(CurlOpt=_FakeCurlOpt, requests=fake_cffi_req)
        fake_cffi_exc = types.SimpleNamespace(RequestException=RuntimeError)
        with (
            patch("webui_next.socket.getaddrinfo", return_value=[addr]),
            patch.dict(
                sys.modules,
                {
                    "curl_cffi": fake_curl_cffi,
                    "curl_cffi.requests": fake_cffi_req,
                    "curl_cffi.requests.exceptions": fake_cffi_exc,
                },
            ),
        ):
            redir_res = webui_next._scrape_url_direct(partial_webapp, "https://example.com/start", timeout=5.0)
        # 4 httpx hops + 1 curl_cffi hop = 5 total; 2nd curl_cffi redirect must fail with fetch_error (not 9 hops).
        self.assertEqual(redir_res.get("error_code"), "fetch_error")
        self.assertEqual(cffi_headers_seen, ["identity", "identity"])

        # Quoted charset="shift_jis" must decode correctly and max_length <= 0 clamps to default 12000.
        sjis_body = "<html><body><p>日本語テキスト</p></body></html>".encode("shift_jis")
        fake_client2 = MagicMock()
        fake_client2.stream.return_value.__enter__.return_value = MagicMock(status_code=403, headers={})
        partial_webapp._scrape_clients = {True: fake_client2}
        ok_sjis = types.SimpleNamespace(
            status_code=200,
            headers={"content-type": 'text/html; charset="shift_jis"'},
            iter_content=lambda chunk_size=16384: iter([sjis_body]),
            close=lambda: None,
        )

        class _FakeCffiSjSession:
            def __init__(self, **_kw: Any) -> None:
                pass

            def get(self, _url: str, **_kw: Any) -> Any:
                return ok_sjis

            def close(self) -> None:
                pass

        fake_cffi_req.Session = _FakeCffiSjSession
        with (
            patch("webui_next.socket.getaddrinfo", return_value=[addr]),
            patch.dict(
                sys.modules,
                {
                    "curl_cffi": fake_curl_cffi,
                    "curl_cffi.requests": fake_cffi_req,
                    "curl_cffi.requests.exceptions": fake_cffi_exc,
                },
            ),
        ):
            sjis_res = webui_next._scrape_url_direct(
                partial_webapp, "https://example.com/sjis", max_length=0, timeout=5.0
            )
        self.assertIn("日本語テキスト", sjis_res.get("content", ""))

        # max_length <= 0 must still truncate content larger than 12000 chars.
        long_text = "A" * 15000
        partial_webapp.trafilatura = types.SimpleNamespace(extract=lambda _h, **_kw: long_text)
        fake_client2.stream.return_value.__enter__.return_value = MagicMock(status_code=200, headers={})
        partial_webapp._read_scrape_response = lambda _r, max_duration=15.0: f"<html><body>{long_text}</body></html>"
        with patch("webui_next.socket.getaddrinfo", return_value=[addr]):
            trunc_res = webui_next._scrape_url_direct(
                partial_webapp, "https://example.com/long", max_length=-5, timeout=5.0
            )
        self.assertTrue(trunc_res["is_truncated"])
        self.assertEqual(len(trunc_res["content"]), 12000)

    def test_f6_08_sync_engines_bare_name_flow_item_and_no_module_guess(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig_cwd = os.getcwd()
            os.chdir(td)
            try:
                Path("settings.yml").write_text("engines:\n  - name: google\n    disabled: false\n", encoding="utf-8")
                res = webui_next.sync_engines_to_settings_file_result(
                    disabled_engines=["google"], settings_path="settings.yml"
                )
                self.assertTrue(res.persisted)
                self.assertTrue(res.changed)

                flow_item = Path("flow_item.yml")
                flow_item.write_text("engines:\n  - {name: google, disabled: false}\n", encoding="utf-8")
                res_flow = webui_next.sync_engines_to_settings_file_result(
                    disabled_engines=["google"], settings_path=str(flow_item)
                )
                self.assertFalse(res_flow.persisted)

                fake_engines = FakeSearxEnginesModule("searx.engines")
                fake_engines.engines = {"customengine": types.SimpleNamespace()}
                no_guess = Path("noguess.yml")
                no_guess.write_text("engines:\n  - name: google\n    disabled: false\n", encoding="utf-8")
                with patch.dict(sys.modules, {"searx.engines": fake_engines}):
                    res_ng = webui_next.sync_engines_to_settings_file_result(
                        enabled_engines=["customengine"], settings_path=str(no_guess)
                    )
                self.assertTrue(res_ng.persisted)
                self.assertNotIn("engine: customengine", no_guess.read_text(encoding="utf-8"))
            finally:
                os.chdir(orig_cwd)

    def test_f6_09_strict_validation_cookies_and_cache_action(self) -> None:
        ac_setting = MagicMock()
        ss_setting = MagicMock()
        fake_prefs = types.SimpleNamespace(key_value_settings={"safesearch": ss_setting, "autocomplete": ac_setting})
        fake_webapp = types.SimpleNamespace(
            app=Flask(__name__),
            sxng_request=types.SimpleNamespace(preferences=fake_prefs),
        )
        webui_next.register_next_webui(fake_webapp.app, fake_webapp)
        client = fake_webapp.app.test_client()

        for bad_payload in (
            {"safesearch": "9"},
            {"safesearch": True},
            {"autocomplete": "bad;value!"},
            {"default_mode": "unknown_mode"},
            {"reset_preferences": "yes"},
        ):
            with self.subTest(bad_payload=bad_payload):
                r = client.post("/api/settings/engines", json=bad_payload)
                self.assertEqual(r.status_code, 400)
        ac_setting.parse.assert_not_called()

        # POST /api/cache with bogus action must return 400.
        r_cache = client.post("/api/cache", json={"action": "bogus"})
        self.assertEqual(r_cache.status_code, 400)

        # Reset + safesearch in same payload must NOT emit duplicate delete+set Set-Cookie for safesearch.
        resp = Response("ok")
        webui_next.apply_settings_cookies(resp, {"reset_preferences": True, "safesearch": "2"})
        ss_cookies = [c for c in resp.headers.getlist("Set-Cookie") if c.startswith("safesearch=")]
        self.assertEqual(len(ss_cookies), 1)
        self.assertTrue(ss_cookies[0].startswith("safesearch=2;"))

        # Oversized cookie (>3500B) must be skipped instead of overflowing browser 4KB limit.
        huge_engines = [f"eng_{i:04d}" for i in range(600)]
        resp2 = Response("ok")
        with self.assertLogs("webui_next", level="WARNING"):
            webui_next.apply_settings_cookies(resp2, {"disabled_engines": huge_engines})
        self.assertFalse(any(c.startswith("disabled_engines=") for c in resp2.headers.getlist("Set-Cookie")))

    def test_f6_10_autocompleter_respects_disabled_and_no_backend_leak(self) -> None:
        called: list[str] = []
        fake_ac = types.SimpleNamespace(
            backends={"wikipedia": object(), "duckduckgo": object(), "brave": object()},
            search_autocomplete=lambda backend, _q, _loc: called.append(backend) or [],
        )
        # 1. Explicit search.autocomplete: "" returns [] with zero upstream calls.
        app_off = Flask(__name__)
        fake_webapp_off = types.SimpleNamespace(
            app=app_off,
            searx=types.SimpleNamespace(settings={"search": {"autocomplete": ""}}),
        )
        webui_next.register_next_webui(app_off, fake_webapp_off)
        with patch.dict(sys.modules, {"searx.autocomplete": fake_ac}):
            r_off = app_off.test_client().get("/autocompleter?q=secret", headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(r_off.status_code, 200)
        self.assertEqual(r_off.get_json(), [])
        self.assertEqual(called, [])

        # 2. Explicit ?autocomplete=wikipedia returning [] must NOT leak to duckduckgo/brave.
        app_exp = Flask(__name__)
        webui_next.register_next_webui(app_exp, None)
        with patch.dict(sys.modules, {"searx.autocomplete": fake_ac}):
            r_exp = app_exp.test_client().get(
                "/autocompleter?q=private&autocomplete=wikipedia", headers={"X-Requested-With": "XMLHttpRequest"}
            )
        self.assertEqual(r_exp.status_code, 200)
        self.assertEqual(called, ["wikipedia"])

    def test_f6_11_multi_value_params_xml_format_conflicts_and_sentinels(self) -> None:
        app = Flask(__name__)

        @app.route("/search")
        def orig_search() -> Any:
            return Response("<xml/>", mimetype="application/xml")

        webui_next.register_next_webui(app, None)
        client = app.test_client()

        # /search?format=xml must NOT redirect to HTML.
        r_xml = client.get("/search?q=py&format=xml", follow_redirects=False)
        self.assertEqual(r_xml.status_code, 200)
        self.assertEqual(r_xml.mimetype, "application/xml")

        # Repeated categories/engines must be merged via getlist.
        with patch.object(webui_next, "execute_server_deep_search", return_value={"results": []}) as m_deep:
            r_deep = client.get("/deep_search?q=py&categories=it&categories=science&engines=google&engines=bing")
        self.assertEqual(r_deep.status_code, 200)
        self.assertEqual(m_deep.call_args.kwargs["categories"], "it,science")
        self.assertEqual(m_deep.call_args.kwargs["engines"], "google,bing")

        with patch.object(webui_next, "execute_server_retrieval_search", return_value={"results": []}) as m_ret:
            r_ret = client.get(
                "/api/retrieval?q=py&categories=it&categories=news&engines=brave&engines=bing&max_tokens=abc&chunks_per_source=xyz"
            )
        self.assertEqual(r_ret.status_code, 200)
        self.assertEqual(m_ret.call_args.kwargs["categories"], "it,news")
        self.assertEqual(m_ret.call_args.kwargs["engines"], "brave,bing")
        self.assertNotIn("max_tokens", m_ret.call_args.kwargs)
        self.assertNotIn("chunks_per_source", m_ret.call_args.kwargs)

        # Conflicting mode/depth/format return 400.
        self.assertEqual(client.get("/deep_search?q=py&mode=fast&depth=balanced").status_code, 400)
        self.assertEqual(client.get("/deep_search?q=py&mode=classic&format=json_ai").status_code, 400)

        # Non-string query in /api/scrape_analyze returns 400.
        r_bad_q = client.post("/api/scrape_analyze", json={"url": "https://example.com", "query": ["a", "b"]})
        self.assertEqual(r_bad_q.status_code, 400)

    def test_f6_12_13_14_15_snapshot_rate_overflow_scheme_html5_and_favicon(self) -> None:
        # F6-12: _capture_request_snapshot sets REQUEST_METHOD=GET and deep-copies choices/default_choices.
        app = Flask(__name__)
        orig_choices = {"google": ["general"]}
        orig_defaults = ["google"]
        fake_setting = types.SimpleNamespace(value="1", choices=["0", "1", "2"])
        fake_prefs = types.SimpleNamespace(
            engines=types.SimpleNamespace(choices=orig_choices, default_choices=orig_defaults),
            key_value_settings={"safesearch": fake_setting},
        )
        fake_webapp = types.SimpleNamespace(
            app=app,
            sxng_request=types.SimpleNamespace(preferences=fake_prefs, user_plugins=[]),
        )
        with app.test_request_context("/deep_search", method="POST"):
            snap = webui_next._capture_request_snapshot(fake_webapp)
        assert snap is not None
        self.assertEqual(snap["environ"]["REQUEST_METHOD"], "GET")
        self.assertEqual(snap["errors"], [])
        self.assertIn("start_time", snap)
        snap["preferences"].engines.choices["google"].append("news")
        snap["preferences"].engines.default_choices.append("bing")
        snap["preferences"].key_value_settings["safesearch"].choices.append("9")
        self.assertEqual(orig_choices["google"], ["general"])
        self.assertEqual(orig_defaults, ["google"])
        self.assertEqual(fake_setting.choices, ["0", "1", "2"])

        # F6-13: ultra-tiny SEARXNG_RATE_REFILL must never raise OverflowError and must clamp retry_after.
        webui_next.register_next_webui(app, None)
        client = app.test_client()
        with patch.dict(os.environ, {"SEARXNG_RATE_CAPACITY": "1", "SEARXNG_RATE_REFILL": "1e-320"}):
            self.assertEqual(client.get("/deep_search?q=one").status_code, 200)
            r_lim = client.get("/deep_search?q=two")
            self.assertEqual(r_lim.status_code, 429)
            self.assertEqual(r_lim.get_json()["retry_after"], 3600)

        # F6-14: Origin scheme downgrade rejected while TLS-terminating proxy stays allowed.
        _reset_rate_buckets()
        with patch.dict(os.environ, {"SEARXNG_BASE_URL": "https://search.example.com"}):
            r_downgrade = client.post(
                "/api/settings/engines",
                json={"safesearch": "1"},
                headers={"Host": "search.example.com", "Origin": "http://search.example.com"},
            )
            self.assertEqual(r_downgrade.status_code, 403)
            with patch(
                "webui_next.save_engines_settings_data", return_value={"success": True, "synced_settings_yml": True}
            ):
                r_tls_proxy = client.post(
                    "/api/settings/engines",
                    json={"safesearch": "1"},
                    headers={"Host": "search.example.com", "Origin": "https://search.example.com"},
                )
            self.assertEqual(r_tls_proxy.status_code, 200)

        # F6-14: _HTMLTextExtractor recovers on omitted </body> tag.
        ext = webui_next._HTMLTextExtractor()
        ext.feed("<html><head><title>Ignored</title><main><p>Recovered Body</p></main></html>")
        ext.close()
        self.assertIn("Recovered Body", ext.get_text())
        self.assertNotIn("Ignored", ext.get_text())

        # F6-15: /favicon.ico returns 204 cleanly.
        self.assertEqual(client.get("/favicon.ico").status_code, 204)

    # --- Layer 7: Contrast, Media Order, CSP Nonce, Async Guards, Bundler, Markdown ---

    def test_f7_01_02_07_wcag_contrast_media_order_and_color_scheme(self) -> None:
        css = Path(os.path.join(SCRIPT_DIR, "webui", "styles.css")).read_text(encoding="utf-8")

        def _vars(sel: str) -> dict[str, str]:
            m = re.search(re.escape(sel) + r"\s*\{([^}]*)\}", css, re.DOTALL)
            self.assertIsNotNone(m, sel)
            assert m is not None
            return {
                k: v.strip().lower() for k, v in re.findall(r"(--[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})\s*;", m.group(1))
            }

        for sel in (':root, [data-theme="dark"]', '[data-theme="light"]'):
            tok = _vars(sel)
            for fg_key in ("--accent-text", "--danger-text", "--text-muted", "--amber", "--emerald"):
                for bg_key in ("--bg-base", "--bg-surface", "--bg-elevated"):
                    ratio = TestWebUIColorContrast._contrast_ratio(tok[fg_key], tok[bg_key])
                    self.assertGreaterEqual(ratio, 4.5, f"{sel} {fg_key} on {bg_key} = {ratio:.2f}:1")

        self.assertIn("color-scheme: dark;", css)
        self.assertIn("color-scheme: light;", css)
        self.assertIn('[data-theme="light"] .switch-slider', css)

        # @media (max-width: 1024px) must come AFTER base .context-panel definition.
        base_idx = css.find(".context-panel {")
        mq_idx = css.find("@media (max-width: 1024px)")
        self.assertNotEqual(base_idx, -1)
        self.assertNotEqual(mq_idx, -1)
        self.assertGreater(mq_idx, base_idx)
        self.assertIn("max-height: none;", css[mq_idx : mq_idx + 220])
        self.assertIn("overflow-y: visible;", css[mq_idx : mq_idx + 220])
        self.assertEqual(css.count("@media (max-width: 640px)"), 1)

    def test_f7_03_no_inline_styles_and_per_request_csp_nonce(self) -> None:
        body_html = Path(os.path.join(SCRIPT_DIR, "webui", "body.html")).read_text(encoding="utf-8")
        app_js = Path(os.path.join(SCRIPT_DIR, "webui", "app.js")).read_text(encoding="utf-8")
        self.assertNotIn('style="', body_html)
        self.assertNotIn('style="', app_js)

        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()

        nonces: list[str] = []
        for route in ("/", "/ai", "/next"):
            resp = client.get(route)
            self.assertEqual(resp.status_code, 200)
            csp = resp.headers.get("Content-Security-Policy", "")
            self.assertNotIn("unsafe-inline", csp)
            m = re.search(r"script-src 'self' 'nonce-([^']+)'", csp)
            self.assertIsNotNone(m, csp)
            assert m is not None
            nonce = m.group(1)
            nonces.append(nonce)
            self.assertIn(f"style-src 'self' 'nonce-{nonce}'", csp)
            body = resp.get_data(as_text=True)
            self.assertIn(f'<style nonce="{nonce}">', body)
            self.assertIn(f'<script nonce="{nonce}">', body)
        self.assertEqual(len(set(nonces)), 3)

    def test_f7_04_05_06_08_09_10_13_frontend_and_bundle_invariants(self) -> None:
        import subprocess

        body_html = Path(os.path.join(SCRIPT_DIR, "webui", "body.html")).read_text(encoding="utf-8")
        app_js = Path(os.path.join(SCRIPT_DIR, "webui", "app.js")).read_text(encoding="utf-8")
        self.assertIn('id="studio-page-heading"', body_html)
        self.assertEqual(len(re.findall(r"<h1[\s>]", body_html)), 1)
        self.assertNotIn("<h4>", body_html)
        self.assertIn('role="group" aria-label="カテゴリー"', body_html)
        self.assertIn('aria-labelledby="ctx-tab-markdown"', body_html)
        self.assertIn('id="shortcuts-toggle-btn"', body_html)

        for marker in (
            "var engineMutationInFlight = false;",
            "loadSettingsDashboard(true, capturedGen)",
            "res.synced_settings_yml === false",
            "var generalPrefsGen = 0;",
            "if (signal.aborted || reqId !== activeRequestId) return;",
            "preSuggestQuery",
            "e.button !== 0",
            "compositionend",
            "cancelInlineRequests();",
            "_origStatus",
            "syncEngineDirtyState()",
            "safeRemoveStorage('sxng_pref_mode')",
        ):
            self.assertIn(marker, app_js)

        # bundle.py --check and validation guards.
        bundle_path = os.path.join(SCRIPT_DIR, "webui", "bundle.py")
        check_proc = subprocess.run(
            [sys.executable, bundle_path, "--check"], capture_output=True, text=True, timeout=30, check=False
        )
        self.assertEqual(check_proc.returncode, 0, check_proc.stderr)

        from webui import bundle as webui_bundle

        with self.assertRaises(ValueError):
            webui_bundle.validate_assets("", "", "var a = '<!--'; var b = '<script';")
        with self.assertRaises(ValueError):
            webui_bundle.validate_assets("", "", "", tmpl='<html>"""bad</html>')

        # renderSimpleMarkdown handles lone \r, h4-h6, and unclosed fenced code blocks linearly via Node.
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin)
        assert node_bin is not None
        esc_m = re.search(r"(^      function escapeHtml\(str\) \{.*?^      \})", app_js, re.MULTILINE | re.DOTALL)
        safe_m = re.search(r"(^      function safeHttpUrl\(url\) \{.*?^      \})", app_js, re.MULTILINE | re.DOTALL)
        md_m = re.search(
            r"(^      function renderSimpleMarkdown\(md\) \{.*?^      \})", app_js, re.MULTILINE | re.DOTALL
        )
        self.assertTrue(esc_m and safe_m and md_m)
        assert esc_m and safe_m and md_m
        script = (
            esc_m.group(1)
            + "\n"
            + safe_m.group(1)
            + "\n"
            + md_m.group(1)
            + "\nconsole.log(renderSimpleMarkdown('#### H4\\r##### H5\\r###### H6\\r```py\\nprint(1)'));"
        )
        proc = subprocess.run(
            [node_bin, "-e", script], capture_output=True, text=True, encoding="utf-8", timeout=30, check=True
        )
        self.assertIn("<h4>H4</h4>", proc.stdout)
        self.assertIn("<h5>H5</h5>", proc.stdout)
        self.assertIn("<h6>H6</h6>", proc.stdout)
        self.assertIn('<pre><code class="lang-py">print(1)</code></pre>', proc.stdout)

        # SIMPLE_EMBED_JS passes node --check and uses AbortController + escapeInlineCode + formatBlockquote.
        embed_js = webui_next.SIMPLE_EMBED_JS
        with tempfile.TemporaryDirectory() as td:
            ep = os.path.join(td, "embed.js")
            Path(ep).write_text(embed_js, encoding="utf-8")
            p2 = subprocess.run([node_bin, "--check", ep], capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertIn("function escapeInlineCode(", embed_js)
        self.assertIn("function formatBlockquote(", embed_js)
        self.assertIn("function fetchWithTimeout(", embed_js)

    def test_scrape_url_direct_leading_empty_chunk_raw_deflate(self) -> None:
        """Audit polish: leading empty chunk must not disable raw-deflate fallback."""
        import contextlib
        import types
        import zlib
        from typing import Self
        from unittest import mock

        comp = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw_deflate = comp.compress(b"<html><body><p>Hello deflate body content.</p></body></html>") + comp.flush()

        class _FakeResp:
            status_code = 200

            def __init__(self) -> None:
                self.headers = {"content-encoding": "deflate", "content-type": "text/html; charset=utf-8"}

            def raise_for_status(self) -> None:
                return None

            def iter_raw(self):
                yield b""
                yield raw_deflate

        class _FakeClient:
            def __init__(self, **_kwargs: Any) -> None:
                pass

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            @contextlib.contextmanager
            def stream(self, _method: str, _url: str, **_kwargs: Any):
                yield _FakeResp()

        fake_httpx = types.SimpleNamespace(
            Client=_FakeClient,
            Limits=lambda **_kwargs: None,
            Timeout=lambda *_args, **_kwargs: None,
        )
        fake_webapp = types.SimpleNamespace(
            _is_blocked_scrape_host=lambda _h: False,
            _is_reserved_scrape_host=lambda _h: False,
            _is_ip_blocked=lambda _ip: False,
            _scrape_client_lock=contextlib.nullcontext(),
            pinned_dns=lambda *_args, **_kwargs: contextlib.nullcontext(),
            httpx=fake_httpx,
            trafilatura=types.SimpleNamespace(extract=lambda *_args, **_kwargs: "Hello deflate body content."),
        )
        with (
            mock.patch.dict(sys.modules, {"httpx": fake_httpx}),
            mock.patch.object(
                webui_next.socket,
                "getaddrinfo",
                return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
            ),
        ):
            res = webui_next._scrape_url_direct(fake_webapp, "https://example.com/", max_length=2000)
        self.assertIsNone(res.get("error"), res)
        self.assertIn("Hello deflate body content.", res.get("content", ""))

    def test_unit4_audit_regressions(self) -> None:
        # 1) POST /autocompleter rejects cross-site requests via sxng_state_change_guard
        app = Flask(__name__)
        webui_next.register_next_webui(app, None)
        client = app.test_client()
        resp = client.post(
            "/autocompleter",
            data={"q": "python"},
            headers={"Host": "127.0.0.1:8888", "Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(resp.status_code, 403)

        # 2) _set_cookie_bounded deletes stale cookie when present, skips emitting when absent
        from unittest import mock

        cookie_opts = {"max_age": 100, "path": "/", "samesite": "Lax", "httponly": True}
        oversized = "x" * (webui_next._MAX_COOKIE_VALUE_BYTES + 10)
        fake_resp_stale = mock.MagicMock()
        with app.test_request_context("/api/settings/engines", headers={"Cookie": "disabled_engines=google"}):
            webui_next._set_cookie_bounded(fake_resp_stale, "disabled_engines", oversized, cookie_opts)
        fake_resp_stale.delete_cookie.assert_called_once_with(
            "disabled_engines", path="/", samesite="Lax", httponly=True, secure=False
        )
        fake_resp_stale.set_cookie.assert_not_called()

        fake_resp_clean = mock.MagicMock()
        webui_next._set_cookie_bounded(fake_resp_clean, "disabled_engines", oversized, cookie_opts)
        fake_resp_clean.delete_cookie.assert_not_called()
        fake_resp_clean.set_cookie.assert_not_called()

        # 3) _parse_csv_param_list deduplicates preserving order
        self.assertEqual(webui_next._parse_csv_param_list(["images,it", "images", "news,it"]), "images,it,news")

        # 4) SIMPLE_EMBED_JS avoids inline style="color:#ef4444;" (CSP clean)
        self.assertNotIn('style="color:#ef4444;"', webui_next.SIMPLE_EMBED_JS)
        self.assertIn(".sxng-ai-error", webui_next.SIMPLE_EMBED_CSS)

        # 5) app.js cancelInlineRequests matches .classic-card and runClassicSearch avoids duplicate category param
        app_js = (Path(__file__).resolve().parent / "webui" / "app.js").read_text(encoding="utf-8")
        self.assertIn("drawer.closest('.result-card, .classic-card')", app_js)
        self.assertNotIn("category: cat,", app_js)

    def test_search_in_process_cache_coalescing_kana_hint_and_unresponsive(self) -> None:
        import json
        import threading
        import types

        import retrieval_cache

        calls: list[dict[str, Any]] = []
        call_lock = threading.Lock()
        gate = threading.Event()
        t1_entered = threading.Event()
        unresp_mode = {"on": False}

        class _FakeRC:
            def __init__(self, unresp: list[list[str]]) -> None:
                self.unresponsive_engines = unresp

        class _FakeSearch:
            def __init__(self, sq: Any, _req: Any, _plugins: Any) -> None:
                self.sq = sq

            def search(self) -> _FakeRC:
                with call_lock:
                    calls.append({"q": self.sq.query, "lang": self.sq.lang})
                if len(calls) == 1:
                    t1_entered.set()
                    gate.wait(timeout=2.0)
                return _FakeRC([["mojeek", "Access denied"]] if unresp_mode["on"] else [])

        def _fake_get_sq(_prefs: Any, form_dict: dict[str, str]) -> tuple[Any, None, None, None, None]:
            return (
                types.SimpleNamespace(
                    query=form_dict["q"],
                    lang=form_dict.get("language", "all"),
                    engineref_list=[object()],
                ),
                None,
                None,
                None,
                None,
            )

        def _fake_json_lite(sq: Any, rc: Any) -> str:
            payload: dict[str, Any] = {
                "query": sq.query,
                "results": [
                    {
                        "title": "OK",
                        "url": "https://example.com/",
                        "content": "ok",
                        "source": "bing, keenable",
                        "engines": ["bing", "keenable"],
                    }
                ],
                "answers": [],
                "infoboxes": [],
                "suggestions": [],
            }
            if rc.unresponsive_engines:
                payload["unresponsive_engines"] = rc.unresponsive_engines
            return json.dumps(payload, ensure_ascii=False)

        fake_prefs = types.SimpleNamespace(
            get_value=lambda k: "all" if k == "language" else (0 if k == "safesearch" else ""),
            engines=None,
        )
        fake_req = types.SimpleNamespace(preferences=fake_prefs, user_plugins=[], headers={})
        fake_webapp = types.SimpleNamespace(
            app=object(),
            sxng_request=fake_req,
            get_search_query_from_webapp=_fake_get_sq,
            searx=types.SimpleNamespace(search=types.SimpleNamespace(SearchWithPlugins=_FakeSearch)),
            webutils=types.SimpleNamespace(get_json_lite_response=_fake_json_lite),
        )
        tmp_cache = retrieval_cache.RetrievalCache(db_path=":memory:")
        self.addCleanup(tmp_cache.close)

        with patch.object(retrieval_cache, "get_server_cache", return_value=tmp_cache):
            # 1) Kanji-only query does NOT get forced ja-JP; Kana query DOES get ja-JP when Accept-Language absent.
            gate.set()
            r_kanji = webui_next._search_in_process(fake_webapp, "山岡家", count=5)
            self.assertEqual(calls[-1]["lang"], "all")
            self.assertEqual(r_kanji["engines_used"], ["bing", "keenable"])
            # Second identical clean request hits Layer-1 cache
            prev_n = len(calls)
            r_cached = webui_next._search_in_process(fake_webapp, "山岡家", count=5)
            self.assertEqual(len(calls), prev_n)
            self.assertTrue(r_cached.get("_cache_hit"))

            r_kana = webui_next._search_in_process(fake_webapp, "ラーメン", count=5)
            self.assertEqual(calls[-1]["lang"], "ja-JP")
            self.assertEqual(r_kana["results"][0]["source"], "bing, keenable")

            # 2) Partial/unresponsive response is preserved and NOT stored in cache.
            unresp_mode["on"] = True
            prev_n = len(calls)
            r_part = webui_next._search_in_process(fake_webapp, "test partial", count=5)
            self.assertEqual(r_part.get("unresponsive_engines"), [["mojeek", "Access denied"]])
            _ = webui_next._search_in_process(fake_webapp, "test partial", count=5)
            self.assertEqual(len(calls), prev_n + 2)

            # 3) Concurrent identical requests coalesce into a single backend search.
            unresp_mode["on"] = False
            calls.clear()
            gate.clear()
            t1_entered.clear()
            t2_waiting = threading.Event()
            out_list: list[dict[str, Any]] = []
            t1 = threading.Thread(
                target=lambda: out_list.append(webui_next._search_in_process(fake_webapp, "coalesce q", count=5))
            )
            t2 = threading.Thread(
                target=lambda: out_list.append(webui_next._search_in_process(fake_webapp, "coalesce q", count=5))
            )
            t1.start()
            self.assertTrue(t1_entered.wait(timeout=2.0), "t1 did not enter backend search in time")
            with webui_next._INFLIGHT_SEARCH_LOCK:
                inflight_entries = list(webui_next._INFLIGHT_SEARCHES.values())
            self.assertEqual(len(inflight_entries), 1)
            inflight_evt = inflight_entries[0][0]
            orig_wait = inflight_evt.wait

            def _notify_wait(timeout: float | None = None) -> bool:
                t2_waiting.set()
                return orig_wait(timeout=timeout)

            with patch.object(inflight_evt, "wait", side_effect=_notify_wait):
                t2.start()
                self.assertTrue(t2_waiting.wait(timeout=2.0), "t2 did not join inflight wait in time")
                gate.set()
                t1.join(timeout=2.0)
                t2.join(timeout=2.0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(out_list), 2)

    def test_autocompleter_uses_separate_rate_bucket_and_settings_exposes_suspend_reason(self) -> None:
        import time
        import types

        from flask import Flask

        app = Flask("test_ac_bucket")
        webui_next.register_next_webui(app, webapp_mod=None)
        client = app.test_client()
        self.assertIn("/autocompleter", webui_next._RATE_LIMITED_PATHS)
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()
        with patch.dict(os.environ, {"SEARXNG_RATE_CAPACITY": "2", "SEARXNG_RATE_REFILL": "0.01"}, clear=False):
            for _ in range(5):
                _ = client.get("/autocompleter?q=")
            # Separate ac: bucket must not starve main /deep_search bucket.
            r_ds = client.get("/deep_search?q=")
            self.assertNotEqual(r_ds.status_code, 429)

        # Settings exposes sanitized suspend_reason when engine is suspended.
        fake_proc = types.SimpleNamespace(
            suspend_end_time=time.time() + 120.0,
            suspended_status=types.SimpleNamespace(suspend_reason="CAPTCHA C:\\secret\\path.py"),
        )
        fake_eng = types.SimpleNamespace(categories=["general"], disabled=False, shortcut="bi", about="")
        fake_webapp = types.SimpleNamespace(
            searx=types.SimpleNamespace(
                engines=types.SimpleNamespace(engines={"bing": fake_eng}),
                search=types.SimpleNamespace(processors=types.SimpleNamespace(PROCESSORS={"bing": fake_proc})),
            )
        )
        with patch.object(webui_next, "get_engines_settings_data", wraps=webui_next.get_engines_settings_data):
            data = webui_next.get_engines_settings_data(webapp_mod=fake_webapp)
        bing_row = next(item for item in data["engines"] if item["name"] == "bing")
        self.assertEqual(bing_row["status"], "suspended")
        self.assertIn("CAPTCHA", bing_row["suspend_reason"])
        self.assertNotIn("secret\\path.py", bing_row["suspend_reason"])

    def test_batch4_backend_security_and_contract_regressions(self) -> None:
        import socket
        import threading
        import types

        import httpx

        # 1) _resolve_safe_ip does not leak resolved private IP or raw socket error string
        fake_webapp = types.SimpleNamespace(
            _is_blocked_scrape_host=lambda _h: False,
            _is_ip_blocked=lambda _ip: True,
            _scrape_client_lock=threading.Lock(),
            pinned_dns=lambda *_a, **_kw: None,
            httpx=httpx,
        )
        with (
            patch.object(
                webui_next.socket,
                "getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 80))],
            ),
            self.assertLogs("webui_next", level="WARNING"),
        ):
            res_priv = webui_next._scrape_url_direct(webapp_mod=fake_webapp, url="http://internal.corp-probe.com/")
        self.assertEqual(res_priv.get("error_code"), "blocked")
        self.assertNotIn("10.20.30.40", str(res_priv.get("error", "")))

        with (
            patch.object(webui_next.socket, "getaddrinfo", side_effect=socket.gaierror(11001, "secret resolver text")),
            self.assertLogs("webui_next", level="WARNING"),
        ):
            res_dns = webui_next._scrape_url_direct(webapp_mod=fake_webapp, url="http://missing.corp-probe.com/")
        self.assertEqual(res_dns.get("error_code"), "blocked")
        self.assertNotIn("secret resolver text", str(res_dns.get("error", "")))

        # 2) _clone_preferences isolates mutable nested structures
        orig_prefs = types.SimpleNamespace(
            engines=types.SimpleNamespace(choices={"google": True}, enabled_list=["google"]),
            key_value_settings={"safesearch": types.SimpleNamespace(value=1)},
        )
        cloned = webui_next._clone_preferences(orig_prefs)
        cloned.engines.choices["google"] = False
        cloned.engines.enabled_list.append("bing")
        cloned.key_value_settings["safesearch"].value = 2
        self.assertTrue(orig_prefs.engines.choices["google"])
        self.assertEqual(orig_prefs.engines.enabled_list, ["google"])
        self.assertEqual(orig_prefs.key_value_settings["safesearch"].value, 1)

        # 3) unified_autocompleter_view skips fallback on valid empty upstream & honors cfg_ac privacy
        app = Flask(__name__)
        ac_webapp = types.SimpleNamespace(
            searx=types.SimpleNamespace(settings={"search": {"autocomplete": "wikipedia"}})
        )
        with app.test_request_context("/autocompleter?q=py"):
            app.view_functions["autocompleter"] = lambda: app.response_class("[]", mimetype="application/json")
            webui_next.register_next_webui(app, ac_webapp)
            client = app.test_client()
            with patch("searx.autocomplete.search_autocomplete") as mock_ac:
                r_empty = client.get("/autocompleter?q=py", headers={"Accept": "application/json"})
            self.assertEqual(r_empty.status_code, 200)
            self.assertEqual(r_empty.get_json(), [])
            mock_ac.assert_not_called()

        # 4) Oversized query/URL rejected with HTTP 400 invalid_request
        r_long_q = client.get("/deep_search", query_string={"q": "x" * (webui_next._MAX_QUERY_LEN + 1)})
        self.assertEqual(r_long_q.status_code, 400)
        self.assertEqual(r_long_q.get_json().get("error_code"), "invalid_request")
        r_long_ret = client.get("/api/retrieval", query_string={"q": "x" * (webui_next._MAX_QUERY_LEN + 1)})
        self.assertEqual(r_long_ret.status_code, 400)
        self.assertEqual(r_long_ret.get_json().get("error_code"), "invalid_request")
        r_long_url = client.get(
            "/api/scrape_analyze", query_string={"url": "https://example.com/" + ("a" * webui_next._MAX_URL_LEN)}
        )
        self.assertEqual(r_long_url.status_code, 400)
        self.assertEqual(r_long_url.get_json().get("error_code"), "invalid_request")

        # 5) apply_settings_cookies sets secure=True over HTTPS
        resp_https = app.make_response("ok")
        with app.test_request_context(
            "/api/settings/engines",
            method="POST",
            base_url="https://search.example.com",
        ):
            webui_next.apply_settings_cookies(resp_https, {"safesearch": "1", "reset_preferences": True})
        set_cookies = resp_https.headers.getlist("Set-Cookie")
        self.assertTrue(any("safesearch=1" in c and "Secure" in c for c in set_cookies))

        # 6) retrieval_api_route returns HTTP 400 on error_code == "blocked"
        with patch.object(
            webui_next,
            "execute_server_retrieval_search",
            return_value={"error": "blocked", "error_code": "blocked", "results": [], "schema_version": "1.0"},
        ):
            r_blk = client.get("/api/retrieval?q=test")
        self.assertEqual(r_blk.status_code, 400)

    def test_batch5_frontend_and_bundle_regressions(self) -> None:
        import importlib.util
        import re
        import shutil
        import subprocess
        from pathlib import Path

        webui_dir = Path(__file__).resolve().parent / "webui"
        app_js = (webui_dir / "app.js").read_text(encoding="utf-8")
        styles_css = (webui_dir / "styles.css").read_text(encoding="utf-8")

        # 1) Static checks for telemetry clearing, combobox, pinging flag, mobile nav, initial URL guard
        self.assertIn("pendingTelBar.classList.remove('visible');", app_js)
        self.assertIn("testBtn.dataset.pinging = '1';", app_js)
        self.assertIn("el.disabled = engineMutationInFlight || el.dataset.pinging === '1';", app_js)
        self.assertNotIn("} else if (e.key === 'Home') {", app_js)
        self.assertIn("header.topbar nav {", styles_css)
        self.assertIn("if (!isUrlText(initQ.trim()) && state.mode === 'classic' && initPage > 1)", app_js)
        self.assertIn("setSelectValue('pref-safesearch', defSs, '1');", app_js)

        # 2) Node behavioral check for renderSimpleMarkdown cross-paragraph link safety & updateClassicPagination bounds
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node runtime is required for frontend behavioral checks")
        assert node_bin is not None
        escape_fn = re.search(r"(^      function escapeHtml\(.*?^      \})", app_js, re.MULTILINE | re.DOTALL)
        safe_fn = re.search(r"(^      function safeHttpUrl\(.*?^      \})", app_js, re.MULTILINE | re.DOTALL)
        md_fn = re.search(
            r"(^      function renderSimpleMarkdown\(md\) \{.*?^      \})", app_js, re.MULTILINE | re.DOTALL
        )
        pag_fn = re.search(
            r"(^      function updateClassicPagination\(page, items\) \{.*?^      \})",
            app_js,
            re.MULTILINE | re.DOTALL,
        )
        assert escape_fn and safe_fn and md_fn and pag_fn
        script = (
            escape_fn.group(1)
            + "\n"
            + safe_fn.group(1)
            + "\n"
            + md_fn.group(1)
            + "\n"
            + pag_fn.group(1)
            + "\n"
            + """
const out = renderSimpleMarkdown('[unclosed\\n\\nnext](https://example.com)');
if (out.includes('<a ')) { throw new Error('Link crossed paragraph boundary: ' + out); }
const els = {
  'classic-pagination-bar': { hidden: true },
  'classic-page-indicator': { textContent: '' },
  'classic-prev-btn': { disabled: false },
  'classic-next-btn': { disabled: false },
};
global.document = { getElementById: (id) => els[id] || null };
updateClassicPagination(1, [{ title: 'only one' }]);
if (els['classic-next-btn'].disabled !== false) { throw new Error('Next disabled when < pageSize'); }
updateClassicPagination(100, [{ title: 'cap' }]);
if (els['classic-next-btn'].disabled !== true) { throw new Error('Next enabled at page 100 cap'); }
console.log('OK');
"""
        )
        proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

        # 3) bundle.py wraps subprocess.TimeoutExpired as ValueError
        bundle_spec = importlib.util.spec_from_file_location("webui_bundle_test", webui_dir / "bundle.py")
        assert bundle_spec is not None and bundle_spec.loader is not None
        bundle_mod = importlib.util.module_from_spec(bundle_spec)
        bundle_spec.loader.exec_module(bundle_mod)
        with (
            patch.object(bundle_mod.shutil, "which", return_value="node"),
            patch.object(
                bundle_mod.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(cmd=["node"], timeout=30),
            ),
            self.assertRaises(ValueError),
        ):
            bundle_mod._check_js_syntax(webui_dir / "app.js")

    def test_batch3_host_origin_accept_timeout_and_scrape_conflict(self) -> None:
        from pathlib import Path

        from flask import Flask

        app = Flask("test_batch3_guards")
        webui_next.register_next_webui(app, webapp_mod=None)
        client = app.test_client()
        with webui_next._RATELOCK:
            webui_next._RATE_BUCKETS.clear()

        def _clear_buckets() -> None:
            with webui_next._RATELOCK:
                webui_next._RATE_BUCKETS.clear()

        self.addCleanup(_clear_buckets)

        # 1) Loopback Host spoof from non-loopback peer when bound to 0.0.0.0 is rejected
        with patch.dict(os.environ, {"SEARXNG_BIND_ADDRESS": "0.0.0.0", "SEARXNG_RATE_LIMIT": "false"}):
            r_spoof = client.get(
                "/api/retrieval?q=hello",
                headers={"Host": "127.0.0.1:8888"},
                environ_base={"REMOTE_ADDR": "203.0.113.10"},
            )
            self.assertEqual(r_spoof.status_code, 403)
            r_local = client.get(
                "/api/retrieval?q=",
                headers={"Host": "127.0.0.1:8888"},
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
            self.assertEqual(r_local.status_code, 400)

        # 2) Origin port 0, userinfo, and duplicate Origin/Sec-Fetch-Site headers are rejected
        with patch.dict(os.environ, {"SEARXNG_RATE_LIMIT": "false"}):
            for hdrs in (
                {"Host": "127.0.0.1:80", "Origin": "http://127.0.0.1:0"},
                {"Host": "127.0.0.1:8888", "Origin": "http://evil@127.0.0.1:8888"},
                [("Host", "127.0.0.1:8888"), ("Origin", "http://127.0.0.1:8888"), ("Origin", "http://evil.example")],
                [("Host", "127.0.0.1:8888"), ("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "cross-site")],
            ):
                r_bad = client.get("/api/retrieval?q=hello", headers=hdrs)
                self.assertEqual(r_bad.status_code, 403, f"Expected 403 for headers={hdrs!r}, got {r_bad.status_code}")

            # 2b) Duplicate Sec-Fetch-Dest and duplicate Referer headers on /clear_cookies are rejected
            r_dup_sfd = client.get(
                "/clear_cookies",
                headers=[
                    ("Host", "127.0.0.1:8888"),
                    ("Sec-Fetch-Dest", "document"),
                    ("Sec-Fetch-Dest", "image"),
                ],
            )
            self.assertEqual(r_dup_sfd.status_code, 403)
            with patch(
                "werkzeug.datastructures.EnvironHeaders.getlist",
                side_effect=lambda name: (
                    ["http://127.0.0.1:8888/", "https://evil.example/"] if name.lower() == "referer" else []
                ),
            ):
                r_dup_ref = client.get("/clear_cookies", headers={"Host": "127.0.0.1:8888"})
                self.assertEqual(r_dup_ref.status_code, 403)

            # 3) mode=scrape + format=json_ai / depth=balanced returns 400
            r_conf1 = client.get("/deep_search?q=https://example.com&mode=scrape&format=json_ai")
            self.assertEqual(r_conf1.status_code, 400)
            r_conf2 = client.get("/deep_search?q=https://example.com&mode=scrape&depth=balanced")
            self.assertEqual(r_conf2.status_code, 400)

            # 4) Uppercase Accept: APPLICATION/JSON on /search is NOT redirected to /
            r_acc = client.get("/search?q=test", headers={"Accept": "APPLICATION/JSON"})
            self.assertNotEqual(r_acc.status_code, 302)

        # 5) execute_server_retrieval_search forwards timeout to synthesize_answer
        from retrieval_models import ProcessedQuery, RetrievalResponse, RetrievalResultItem

        seen_synth_timeouts: list[float | None] = []
        fake_resp = RetrievalResponse(
            query=ProcessedQuery(original="q", normalized="q", clean_text="q", intent="general", language="en"),
            mode="balanced",
            results=[
                RetrievalResultItem(
                    id="src_01",
                    title="Doc",
                    url="https://example.com",
                    domain="example.com",
                    snippet="Snippet",
                    score=1.0,
                )
            ],
        )

        def _fake_synth(_q: str, _res: Any, depth: str = "basic", timeout: float | None = None) -> dict[str, Any]:
            seen_synth_timeouts.append(timeout)
            return {"answer": "ok", "answer_mode": "extractive", "citations": []}

        with (
            patch.object(webui_next.retrieval_service.RetrievalService, "search", return_value=fake_resp),
            patch.object(webui_next.llm_layer.OptionalLLMLayer, "synthesize_answer", side_effect=_fake_synth),
        ):
            data = webui_next.execute_server_retrieval_search(
                "q", webapp_mod=None, include_answer=True, timeout=2.0, use_cache=False
            )
        self.assertEqual(data.get("answer"), "ok")
        self.assertEqual(len(seen_synth_timeouts), 1)
        assert seen_synth_timeouts[0] is not None
        self.assertLessEqual(seen_synth_timeouts[0], 2.0)

        # 6) Frontend pagination clamp & engine ping latency persistence
        app_js = (Path(__file__).resolve().parent / "webui" / "app.js").read_text(encoding="utf-8")
        self.assertIn(
            "var initPage = Math.min(100, Math.max(1, parseInt(urlParams.get('page') || urlParams.get('pageno'), 10) || 1));",
            app_js,
        )
        self.assertIn(
            "var pg = Math.min(100, Math.max(1, parseInt(p.get('page') || p.get('pageno') || '1', 10) || 1));",
            app_js,
        )
        self.assertIn("e.latency_ms = elapsed;", app_js)

    def test_autonomous_audit_webui_and_compat_regressions(self) -> None:
        from unittest import mock

        from flask import Flask

        # 1) _set_cookie_bounded preserves secure=True when deleting oversized stale cookie
        app = Flask(__name__)
        secure_opts = {"max_age": 100, "path": "/", "samesite": "Lax", "httponly": True, "secure": True}
        oversized = "x" * (webui_next._MAX_COOKIE_VALUE_BYTES + 10)
        fake_resp_secure = mock.MagicMock()
        with app.test_request_context("/api/settings/engines", headers={"Cookie": "disabled_engines=google"}):
            webui_next._set_cookie_bounded(fake_resp_secure, "disabled_engines", oversized, secure_opts)
        fake_resp_secure.delete_cookie.assert_called_once_with(
            "disabled_engines", path="/", samesite="Lax", httponly=True, secure=True
        )
        # Lone surrogate does not raise UnicodeEncodeError in _set_cookie_bounded
        fake_resp_surr = mock.MagicMock()
        webui_next._set_cookie_bounded(fake_resp_surr, "disabled_engines", "ok\ud800val", secure_opts)
        fake_resp_surr.set_cookie.assert_called_once()

        # 2) get_engines_settings_data honors prefs.engines.get_enabled() when cookies are absent
        fake_eng = types.SimpleNamespace(name="multi_eng", categories=["general", "it"], disabled=False, timeout=5.0)
        fake_prefs = types.SimpleNamespace(
            engines=types.SimpleNamespace(
                get_disabled=lambda: [("multi_eng", "it")],
                get_enabled=lambda: [("multi_eng", "general")],
            )
        )
        fake_webapp = types.SimpleNamespace(
            searx=types.SimpleNamespace(
                engines=types.SimpleNamespace(engines={"multi_eng": fake_eng}, categories={}),
                search=types.SimpleNamespace(processors=types.SimpleNamespace(PROCESSORS={})),
            ),
            sxng_request=types.SimpleNamespace(preferences=fake_prefs),
        )
        with app.test_request_context("/api/settings/engines"):
            settings_data = webui_next.get_engines_settings_data(fake_webapp)
        eng_entry = next(e for e in settings_data["engines"] if e["name"] == "multi_eng")
        self.assertTrue(eng_entry["enabled"])

        # 3) compat/MCP adapters filter kwargs and default use_cache=False
        captured_search_calls: list[dict[str, Any]] = []
        captured_scrape_calls: list[dict[str, Any]] = []
        fake_compat_app = Flask(__name__)
        fake_compat_webapp = types.SimpleNamespace(app=fake_compat_app, engines={})
        with (
            mock.patch.object(
                webui_next,
                "_search_in_process",
                autospec=True,
                side_effect=lambda *a, **kw: captured_search_calls.append(kw) or {"results": []},
            ),
            mock.patch.object(
                webui_next,
                "_scrape_url_direct",
                autospec=True,
                side_effect=lambda webapp_mod, url, *a, **kw: (
                    captured_scrape_calls.append({"url": url, **kw}) or {"content": "ok"}
                ),
            ),
        ):
            webui_next.register_next_webui(fake_compat_app, fake_compat_webapp)
            client = fake_compat_app.test_client()
            with (
                mock.patch.object(
                    webui_next.compat_api,
                    "handle_tavily_search",
                    side_effect=lambda payload, search_func, scrape_func, cache: (
                        (
                            search_func(query="python", count=2, unexpected_kwarg="ignored"),
                            scrape_func("https://example.com", base_url="http://127.0.0.1:8888", max_length=500),
                        )
                        and ({"results": []}, 200)
                    ),
                ),
            ):
                resp = client.post("/tavily/search", json={"query": "python"})
                self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(captured_search_calls), 1)
        self.assertIs(captured_search_calls[0].get("use_cache"), False)
        self.assertNotIn("unexpected_kwarg", captured_search_calls[0])
        self.assertEqual(len(captured_scrape_calls), 1)
        self.assertNotIn("base_url", captured_scrape_calls[0])

        # 4) Frontend app.js guards for all 6 UI findings
        app_js = (Path(__file__).resolve().parent / "webui" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function ensureAutocompleteOption(", app_js)
        self.assertIn("function postSettingsJsonWithTimeout(", app_js)
        self.assertIn("function renderClassicSearchResults(items, query, page, category)", app_js)
        self.assertIn("if (loadSignal.aborted) return 'aborted';", app_js)
        self.assertIn("if (imgHref !== '#')", app_js)
        self.assertIn("if (scrapeHref !== '#')", app_js)
        self.assertIn("rawInitCat.toLowerCase() === 'general' ? '' : rawInitCat", app_js)


if __name__ == "__main__":
    unittest.main()
