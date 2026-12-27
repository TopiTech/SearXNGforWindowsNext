#!/usr/bin/env python3
"""Bundle tools/webui/ components into tools/webui_next.py.

Unifies HTML, CSS, and JavaScript into AI_WORKSPACE_HTML with syntax checking.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent
WEBUI_DIR = TOOLS_DIR / "webui"
WEBUI_NEXT_PY = TOOLS_DIR / "webui_next.py"

_START_MARKER = '_EMBEDDED_AI_WORKSPACE_HTML = r"""'
_END_MARKER = '"""\n\nAI_WORKSPACE_HTML = _load_ai_workspace_html()'
_START_MARKER_LEGACY = 'AI_WORKSPACE_HTML = r"""'
_END_MARKER_LEGACY = '\n"""\n\n\ndef register_next_webui'


def _check_js_syntax(js_path: Path) -> None:
    """Run ``node --check`` on *js_path* when Node.js is available."""
    node_bin = shutil.which("node")
    if not node_bin:
        return
    try:
        proc = subprocess.run(
            [node_bin, "--check", str(js_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except subprocess.SubprocessError as exc:
        raise ValueError(f"JavaScript syntax check failed for {js_path.name}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ValueError(f"JavaScript syntax check failed for {js_path.name}: {detail}")


def _validate_rstring_safety(name: str, content: str) -> None:
    if '"""' in content:
        raise ValueError(f'{name} contains \'"""\' which would break the r-string embedding in webui_next.py')
    if content.endswith(('"', "\\")):
        raise ValueError(f"{name} ends with a double quote or backslash which would break the r-string embedding")


def validate_assets(css: str, body: str, js: str, tmpl: str = "") -> None:
    """Reject assets that would corrupt the r-string embedding or inline HTML tags.

    The compiled HTML is pasted verbatim into ``_EMBEDDED_AI_WORKSPACE_HTML = r\"\"\"...\"\"\"``:
    a ``\"\"\"`` sequence would terminate the literal early, and a trailing
    quote right before the closer would break it too. Failing loudly here
    beats writing a syntactically invalid webui_next.py that kills server
    startup.
    """
    assets: list[tuple[str, str]] = [("styles.css", css), ("body.html", body), ("app.js", js)]
    if tmpl:
        assets.append(("template.html", tmpl))
    for name, content in assets:
        _validate_rstring_safety(name, content)
        if name != "template.html" and "</script" in content.lower():
            raise ValueError(f"{name} contains '</script' which would break the inline <script> block in the HTML")
        if name == "styles.css" and "</style" in content.lower():
            raise ValueError(f"{name} contains '</style' which would break the inline <style> block in the HTML")
    js_lower = js.lower()
    if "<!--" in js_lower and "<script" in js_lower:
        raise ValueError("app.js contains both '<!--' and '<script' which can trigger HTML parser double-escape states")


def validate_combined_html(html: str) -> None:
    """Validate the fully assembled workspace HTML before embedding or checking."""
    _validate_rstring_safety("combined HTML", html)
    script_opens = len(re.findall(r"<script(?:\s|>)", html, re.IGNORECASE))
    script_closes = len(re.findall(r"</script\s*>", html, re.IGNORECASE))
    if script_opens != 1 or script_closes != 1:
        raise ValueError(
            f"Combined HTML must contain exactly 1 <script>...</script> block (found {script_opens}/{script_closes})"
        )
    style_opens = len(re.findall(r"<style(?:\s|>)", html, re.IGNORECASE))
    style_closes = len(re.findall(r"</style\s*>", html, re.IGNORECASE))
    if style_opens != 1 or style_closes != 1:
        raise ValueError(
            f"Combined HTML must contain exactly 1 <style>...</style> block (found {style_opens}/{style_closes})"
        )


def build_ai_workspace_html(*, check_js: bool = False) -> str:
    """Read styles.css, body.html, app.js, and template.html and return combined HTML."""
    css = (WEBUI_DIR / "styles.css").read_text(encoding="utf-8")
    body = (WEBUI_DIR / "body.html").read_text(encoding="utf-8")
    js_path = WEBUI_DIR / "app.js"
    js = js_path.read_text(encoding="utf-8")
    tmpl = (WEBUI_DIR / "template.html").read_text(encoding="utf-8")

    validate_assets(css, body, js, tmpl)
    if check_js:
        _check_js_syntax(js_path)
    # Single-pass placeholder substitution prevents CSS/BODY/JS content containing
    # another placeholder token (e.g. "{{ JS }}") from being expanded.
    replacements = {"{{ CSS }}": css, "{{ BODY }}": body, "{{ JS }}": js}
    pat = re.compile(r"\{\{\s*(?:CSS|BODY|JS)\s*\}\}")
    html = pat.sub(lambda m: replacements["{{ " + m.group(0)[2:-2].strip() + " }}"], tmpl)
    validate_combined_html(html)
    return html


def verify_webui_next_py(py_text: str) -> None:
    """Compile-check webui_next.py after rewriting; raise on syntax errors."""
    try:
        ast.parse(py_text)
    except SyntaxError as exc:
        raise ValueError(f"webui_next.py is syntactically invalid after bundling: {exc}") from exc


def _extract_embedded_span(py_text: str) -> tuple[str, int, int, str]:
    """Return ``(start_marker, start_idx, end_idx, embedded_html)`` with strict uniqueness."""
    for start_m, end_m in ((_START_MARKER, _END_MARKER), (_START_MARKER_LEGACY, _END_MARKER_LEGACY)):
        count = py_text.count(start_m)
        if count > 1:
            raise ValueError(f"Found {count} occurrences of embedding marker {start_m!r} in webui_next.py")
        if count == 1:
            start_idx = py_text.find(start_m)
            content_start = start_idx + len(start_m)
            end_idx = py_text.find(end_m, content_start)
            if end_idx == -1:
                raise ValueError(f"Could not find closing marker {end_m!r} after {start_m!r} in webui_next.py")
            if py_text.find(end_m, end_idx + len(end_m)) != -1:
                raise ValueError(f"Found multiple closing markers {end_m!r} in webui_next.py")
            return start_m, start_idx, end_idx, py_text[content_start:end_idx]
    raise ValueError("Could not find embedding markers in webui_next.py")


def _write_text_atomic(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to *path* with LF newlines, fsync, and Windows retry."""
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_bundle_", dir=str(path.parent), text=True)
    closed = False
    try:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                closed = True
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
        finally:
            if not closed:
                os.close(fd)
        last_err: OSError | None = None
        for attempt in range(5):
            try:
                os.replace(tmp_name, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.05 * (2**attempt))
        if last_err is not None:
            raise last_err
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass
        raise


def check_webui_next_py() -> bool:
    """Return True when tools/webui_next.py embedded HTML matches tools/webui/* sources."""
    html_content = build_ai_workspace_html(check_js=True)
    py_text = WEBUI_NEXT_PY.read_text(encoding="utf-8")
    _, _, _, embedded_html = _extract_embedded_span(py_text)
    if embedded_html != html_content:
        print(
            f"[DRIFT] Embedded HTML ({len(embedded_html)} chars) differs from tools/webui/* ({len(html_content)} chars). "
            "Run tools/webui/bundle.py to regenerate.",
            file=sys.stderr,
        )
        return False
    print(f"OK: Embedded HTML matches tools/webui/* ({len(html_content)} chars).")
    return True


def update_webui_next_py() -> None:
    """Inject the compiled AI_WORKSPACE_HTML into tools/webui_next.py safely."""
    html_content = build_ai_workspace_html(check_js=True)
    py_text = WEBUI_NEXT_PY.read_text(encoding="utf-8")
    start_marker, start_idx, end_idx, _ = _extract_embedded_span(py_text)
    prefix = py_text[:start_idx]
    suffix = py_text[end_idx:]
    new_py_text = f"{prefix}{start_marker}{html_content}{suffix}"
    verify_webui_next_py(new_py_text)
    _write_text_atomic(WEBUI_NEXT_PY, new_py_text)
    print(f"Successfully compiled {len(html_content)} bytes into {start_marker.split(' = ')[0]} in {WEBUI_NEXT_PY}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bundle tools/webui/* assets into tools/webui_next.py")
    parser.add_argument("--check", action="store_true", help="Verify embedded HTML is in sync without modifying files")
    args = parser.parse_args(argv)
    try:
        if args.check:
            return 0 if check_webui_next_py() else 1
        update_webui_next_py()
        return 0
    except (ValueError, OSError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
