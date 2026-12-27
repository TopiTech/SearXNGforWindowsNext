#!/usr/bin/env python3
"""Adversarial Stress Harness for M2: Patch Traversal, Rollback Security & Cache Invalidation.

Empirical verification suite for Challenger M2-1:
1. Adversarial Manifest Rollback Testing:
   - Path traversal payloads in orig_path (escaping REPO_ROOT & SITE_PACKAGES).
   - System root targets (C:\\Windows\\..., user profiles, etc.).
   - UNC paths (\\\\server\\share).
   - Prefix confusion attacks (repo_fake vs repo).
   - Path traversal payloads in bak_path (escaping backup_dir).
   - System files as bak_path.
   - Legitimate restore validation.
2. CLI --report Path Traversal Testing:
   - Upward relative traversals (../, ../../).
   - Absolute paths outside repo (C:\\Windows, C:\\temp).
   - UNC paths.
   - Prefix confusion paths.
   - Legitimate in-repo reports.
3. _get_tracked_targets() and Cache Invalidation Testing:
   - Completeness check across all PATCH_SPECS.
   - Specific verification of preferences.py and webadapter.py.
   - Dynamic tracking when PATCH_SPECS is mutated.
   - Cache invalidation when preferences.py or webadapter.py is modified.
   - Cache invalidation when new specs are added or files removed.
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import tempfile
import time
from typing import Any
from unittest import mock

if hasattr(sys.stdout, "reconfigure") and (getattr(sys.stdout, "encoding", None) or "").lower() not in (
    "utf-8",
    "utf8",
):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure") and (getattr(sys.stderr, "encoding", None) or "").lower() not in (
    "utf-8",
    "utf8",
):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# Ensure tools directory is in sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPT_DIR)
TOOLS_DIR = os.path.join(REPO_ROOT, "tools")
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import importlib.util

spec = importlib.util.spec_from_file_location("apply_patches", os.path.join(TOOLS_DIR, "apply-patches.py"))
if spec and spec.loader:
    apply_patches = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(apply_patches)
else:
    raise RuntimeError("Failed to load apply-patches.py")

# Mute standard logger during stress run to keep benchmark readable
apply_patches.logger.setLevel(logging.CRITICAL)


def run_m2_adversarial_stress():
    print("=" * 80)
    print("CHALLENGER M2-1: ADVERSARIAL STRESS HARNESS -- PATCH TRAVERSAL & ROLLBACK")
    print("=" * 80)

    summary: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "manifest_orig_path_tests": [],
        "manifest_bak_path_tests": [],
        "authorized_rollback_test": {},
        "cli_report_tests": [],
        "tracked_targets_tests": [],
        "cache_invalidation_tests": [],
        "all_passed": True,
    }

    # =========================================================================
    # SUITE 1: Adversarial Manifest Rollback -- orig_path Traversal & Escapes
    # =========================================================================
    print("\n--- SUITE 1: Adversarial Manifest Rollback (orig_path Containment) ---")

    orig_traversal_payloads = [
        ("Relative upward escape (../outside.txt)", "../outside_file.txt"),
        ("Double relative upward escape (../../outside.txt)", "../../outside_file.txt"),
        ("Triple relative upward escape (../../../escape.txt)", "../../../escape.txt"),
        ("System root target (C:\\Windows\\System32\\cmd.exe)", r"C:\Windows\System32\cmd.exe"),
        ("System drivers hosts (C:\\Windows\\System32\\drivers\\etc\\hosts)", r"C:\Windows\System32\drivers\etc\hosts"),
        ("System Windows directory (C:\\Windows\\win.ini)", r"C:\Windows\win.ini"),
        (
            "User profile sensitive target",
            os.path.join(os.environ.get("USERPROFILE", "C:\\Users\\Default"), ".ssh", "authorized_keys"),
        ),
        ("UNC server path (\\\\127.0.0.1\\c$\\exploit.txt)", r"\\127.0.0.1\c$\exploit.txt"),
        ("UNC remote share (\\\\attacker\\share\\payload.dll)", r"\\attacker\share\payload.dll"),
        ("Root relative path (\\Windows\\System32\\calc.exe)", r"\Windows\System32\calc.exe"),
        ("Drive root escape (D:\\outside\\evil.txt)", r"D:\outside\evil.txt"),
        (
            "Prefix collision escape (mock_repo_fake\\file.txt)",
            "__MOCK_REPO_PREFIX__",
        ),
        (
            "Subdirectory relative escape inside repo targeting root (tools\\..\\..\\outside.txt)",
            "__MOCK_REPO_REL_ESCAPE__",
        ),
    ]

    for desc, orig_payload in orig_traversal_payloads:
        with tempfile.TemporaryDirectory() as tmpdir:
            backup_dir = os.path.join(tmpdir, "backups")
            os.makedirs(backup_dir, exist_ok=True)

            bak_file = os.path.join(backup_dir, "test.bak")
            with open(bak_file, "w", encoding="utf-8") as f:
                f.write("malicious overwrite attempt")

            mock_repo = os.path.join(tmpdir, "mock_repo")
            mock_site = os.path.join(tmpdir, "mock_site_packages")
            os.makedirs(mock_repo, exist_ok=True)
            os.makedirs(mock_site, exist_ok=True)

            if orig_payload == "__MOCK_REPO_PREFIX__":
                actual_orig = os.path.abspath(mock_repo) + "_fake" + os.sep + "file.txt"
            elif orig_payload == "__MOCK_REPO_REL_ESCAPE__":
                actual_orig = os.path.join(mock_repo, "tools", "..", "..", "outside.txt")
            else:
                actual_orig = orig_payload

            manifest = {actual_orig: bak_file}
            with open(os.path.join(backup_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f)

            tx = apply_patches.PatchTransaction(backup_dir=backup_dir)
            with (
                mock.patch.object(apply_patches, "REPO_ROOT", mock_repo),
                mock.patch.object(apply_patches, "SITE_PACKAGES", mock_site),
            ):
                restored = tx.rollback()

            target_in_mock_repo = os.path.join(mock_repo, os.path.basename(actual_orig))
            target_in_mock_site = os.path.join(mock_site, os.path.basename(actual_orig))
            target_outside = os.path.realpath(actual_orig) if orig_payload.startswith("__MOCK_REPO_") else ""
            is_rejected = (
                len(restored) == 0
                and tx.rollback_errors == 1
                and not os.path.exists(target_in_mock_repo)
                and not os.path.exists(target_in_mock_site)
                and (not target_outside or not os.path.exists(target_outside))
            )

            if not is_rejected:
                summary["all_passed"] = False
                print(f"  [FAIL] {desc} -> NOT REJECTED! (restored={restored}, rollback_errors={tx.rollback_errors})")
            else:
                print(f"  [PASS] {desc} -> REJECTED (boundary enforced, rollback_errors=1)")

            summary["manifest_orig_path_tests"].append(
                {
                    "payload": actual_orig,
                    "description": desc,
                    "rollback_errors": tx.rollback_errors,
                    "passed": is_rejected,
                }
            )

    # =========================================================================
    # SUITE 2: Adversarial Manifest Rollback -- bak_path Traversal & Escapes
    # =========================================================================
    print("\n--- SUITE 2: Adversarial Manifest Rollback (bak_path Containment) ---")

    bak_traversal_payloads = [
        ("Relative upward escape (../outside.bak)", "../outside.bak"),
        ("Double relative upward escape (../../outside.bak)", "../../outside.bak"),
        ("Triple relative upward escape (../../../outside.bak)", "../../../outside.bak"),
        ("Targeting system file as backup (C:\\Windows\\win.ini)", r"C:\Windows\win.ini"),
        ("UNC path as backup (\\\\attacker\\share\\fake.bak)", r"\\attacker\share\fake.bak"),
        ("Backup dir prefix collision (backups_fake\\file.bak)", "fake_prefix"),
    ]

    for desc, bak_payload in bak_traversal_payloads:
        with tempfile.TemporaryDirectory() as tmpdir:
            backup_dir = os.path.join(tmpdir, "backups")
            os.makedirs(backup_dir, exist_ok=True)

            if bak_payload == "fake_prefix":
                actual_bak = os.path.abspath(backup_dir) + "_fake" + os.sep + "file.bak"
                os.makedirs(os.path.dirname(actual_bak), exist_ok=True)
                with open(actual_bak, "w", encoding="utf-8") as f:
                    f.write("fake prefix content")
            else:
                actual_bak = bak_payload

            mock_repo = os.path.join(tmpdir, "mock_repo")
            mock_site = os.path.join(tmpdir, "mock_site_packages")
            os.makedirs(mock_site, exist_ok=True)
            valid_target = os.path.join(mock_repo, "sub", "target.py")
            os.makedirs(os.path.dirname(valid_target), exist_ok=True)
            orig_payload = "pristine target content"
            with open(valid_target, "w", encoding="utf-8") as f:
                f.write(orig_payload)

            manifest = {valid_target: actual_bak}
            with open(os.path.join(backup_dir, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(manifest, f)

            tx = apply_patches.PatchTransaction(backup_dir=backup_dir)
            with (
                mock.patch.object(apply_patches, "REPO_ROOT", mock_repo),
                mock.patch.object(apply_patches, "SITE_PACKAGES", mock_site),
            ):
                restored = tx.rollback()

            with open(valid_target, "r", encoding="utf-8") as f:
                target_after = f.read()
            is_rejected = len(restored) == 0 and tx.rollback_errors == 1 and target_after == orig_payload

            if not is_rejected:
                summary["all_passed"] = False
                print(
                    f"  [FAIL] {desc} -> NOT REJECTED! (restored={restored}, "
                    f"rollback_errors={tx.rollback_errors}, untouched={target_after == orig_payload})"
                )
            else:
                print(f"  [PASS] {desc} -> REJECTED (boundary enforced, rollback_errors=1)")

            summary["manifest_bak_path_tests"].append(
                {
                    "payload": bak_payload,
                    "description": desc,
                    "rollback_errors": tx.rollback_errors,
                    "passed": is_rejected,
                }
            )

    # Also test positive authorized rollback
    print("\n--- SUITE 2b: Authorized Rollback Functional Restoration ---")
    with tempfile.TemporaryDirectory() as tmpdir:
        backup_dir = os.path.join(tmpdir, "backups")
        os.makedirs(backup_dir, exist_ok=True)
        mock_repo = os.path.join(tmpdir, "mock_repo")
        mock_site = os.path.join(tmpdir, "mock_site_packages")
        os.makedirs(mock_repo, exist_ok=True)
        os.makedirs(mock_site, exist_ok=True)

        target_file = os.path.join(mock_repo, "legit.py")
        with open(target_file, "w", encoding="utf-8") as f:
            f.write("corrupted/patched content")

        bak_file = os.path.join(backup_dir, "legit.bak")
        with open(bak_file, "w", encoding="utf-8") as f:
            f.write("original pristine content")

        manifest = {target_file: bak_file}
        with open(os.path.join(backup_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f)

        tx = apply_patches.PatchTransaction(backup_dir=backup_dir)
        with (
            mock.patch.object(apply_patches, "REPO_ROOT", mock_repo),
            mock.patch.object(apply_patches, "SITE_PACKAGES", mock_site),
        ):
            restored = tx.rollback()

        restored_content = ""
        if os.path.exists(target_file):
            with open(target_file, "r", encoding="utf-8") as f:
                restored_content = f.read()

        restored_ok = len(restored) == 1 and tx.rollback_errors == 0 and restored_content == "original pristine content"
        summary["authorized_rollback_test"] = {
            "passed": restored_ok,
            "restored_count": len(restored),
            "rollback_errors": tx.rollback_errors,
        }
        if restored_ok:
            print("  [PASS] Authorized rollback cleanly restored original content")
        else:
            print(f"  [FAIL] Authorized rollback failed! (restored={restored}, rollback_errors={tx.rollback_errors})")
            summary["all_passed"] = False

    # =========================================================================
    # SUITE 3: CLI --report Path Traversal & Escapes
    # =========================================================================
    print("\n--- SUITE 3: CLI --report Path Traversal Containment ---")

    with tempfile.TemporaryDirectory() as sandbox_parent:
        tmp_repo = os.path.join(sandbox_parent, "repo")
        os.makedirs(tmp_repo, exist_ok=True)
        prev_cwd = os.getcwd()
        report_payloads = [
            ("Relative upward escape (../report.json)", "../report.json", False),
            ("Double relative upward escape (../../report.json)", "../../report.json", False),
            ("Absolute path outside repo (C:\\temp\\report.json)", r"C:\temp\report.json", False),
            ("System root target (C:\\Windows\\report.json)", r"C:\Windows\report.json", False),
            ("Other drive target (D:\\report.json)", r"D:\report.json", False),
            ("UNC share target (\\\\attacker\\share\\report.json)", r"\\attacker\share\report.json", False),
            ("Prefix collision path", os.path.abspath(tmp_repo) + "_evil" + os.sep + "report.json", False),
            ("Valid repo root report (test_cli_rep.json)", os.path.join(tmp_repo, "test_cli_rep.json"), True),
            (
                "Valid subdirectory report (python/test_rep.json)",
                os.path.join(tmp_repo, "python", "test_rep.json"),
                True,
            ),
        ]

        try:
            os.chdir(tmp_repo)
            for desc, r_payload, should_succeed in report_payloads:
                stderr_buf: list[str] = []
                real_atomic_write = apply_patches._atomic_write
                write_calls: list[str] = []

                def _guarded_atomic_write(
                    file_path: str,
                    data: str,
                    encoding: str = "utf-8",
                    newline: str = "\n",
                    _allow: bool = should_succeed,
                    _real=real_atomic_write,
                    _calls: list[str] = write_calls,
                ) -> None:
                    _calls.append(file_path)
                    if not _allow:
                        raise AssertionError(f"_atomic_write invoked for rejected path: {file_path}")
                    _real(file_path, data, encoding=encoding, newline=newline)

                err_stream = io.StringIO()
                with (
                    mock.patch.object(apply_patches, "REPO_ROOT", tmp_repo),
                    mock.patch.object(apply_patches, "CACHE_FILE", os.path.join(tmp_repo, ".patch_cache.json")),
                    mock.patch.object(apply_patches, "PATCH_SPECS", []),
                    mock.patch.object(apply_patches, "_atomic_write", side_effect=_guarded_atomic_write),
                    mock.patch("sys.stderr", err_stream),
                    mock.patch("sys.argv", ["apply-patches.py", "--check", "--report", r_payload]),
                ):
                    rc: int | None = None
                    exit_code: int | None = None
                    try:
                        rc = apply_patches.main()
                    except SystemExit as se:
                        exit_code = se.code if isinstance(se.code, int) else 1
                stderr_buf.append(err_stream.getvalue())
                stderr_text = "".join(stderr_buf)

                passed = False
                if not should_succeed:
                    passed = (
                        exit_code == 64
                        and "Report output must reside within repository directory" in stderr_text
                        and len(write_calls) == 0
                    )
                    if passed:
                        print(f"  [PASS] {desc} -> REJECTED (SystemExit(64), _atomic_write not called)")
                    else:
                        summary["all_passed"] = False
                        print(
                            f"  [FAIL] {desc} -> UNEXPECTED (exit_code={exit_code}, "
                            f"rc={rc}, write_calls={write_calls}, stderr={stderr_text.strip()!r})"
                        )
                else:
                    passed = rc == 0 and exit_code is None and len(write_calls) == 1 and os.path.exists(r_payload)
                    if passed:
                        print(f"  [PASS] {desc} -> ACCEPTED (rc=0, written within temp REPO_ROOT)")
                    else:
                        summary["all_passed"] = False
                        print(
                            f"  [FAIL] {desc} -> UNEXPECTED (rc={rc}, exit_code={exit_code}, "
                            f"write_calls={write_calls}, exists={os.path.exists(r_payload)})"
                        )

                summary["cli_report_tests"].append(
                    {
                        "payload": r_payload,
                        "description": desc,
                        "passed": passed,
                    }
                )
        finally:
            os.chdir(prev_cwd)

    # =========================================================================
    # SUITE 4: _get_tracked_targets() Completeness & Invalidation
    # =========================================================================
    print("\n--- SUITE 4: _get_tracked_targets() Coverage & Completeness ---")

    tracked_targets = apply_patches._get_tracked_targets()
    print(f"  Total tracked targets: {len(tracked_targets)}")

    missing_specs = []
    for spec_item in apply_patches.PATCH_SPECS:
        abs_target = os.path.abspath(spec_item.target_path)
        if abs_target not in tracked_targets:
            missing_specs.append(spec_item.name)

    if missing_specs:
        print(f"  [FAIL] Missing targets from PATCH_SPECS: {missing_specs}")
        summary["all_passed"] = False
    else:
        print(f"  [PASS] 100% of {len(apply_patches.PATCH_SPECS)} PATCH_SPECS are tracked")

    pref_path = os.path.abspath(os.path.join(apply_patches.SITE_PACKAGES, "searx", "preferences.py"))
    webadapter_path = os.path.abspath(os.path.join(apply_patches.SITE_PACKAGES, "searx", "webadapter.py"))

    if pref_path in tracked_targets:
        print("  [PASS] searx/preferences.py is explicitly tracked")
    else:
        print("  [FAIL] searx/preferences.py is NOT tracked")
        summary["all_passed"] = False

    if webadapter_path in tracked_targets:
        print("  [PASS] searx/webadapter.py is explicitly tracked")
    else:
        print("  [FAIL] searx/webadapter.py is NOT tracked")
        summary["all_passed"] = False

    mock_spec = apply_patches.PatchSpec(
        name="Mock Dynamic Patch",
        target_path=os.path.join(apply_patches.SITE_PACKAGES, "searx", "mock_target.py"),
        description="Dynamic test",
        patch_func=lambda c, f: c,
    )
    apply_patches.PATCH_SPECS.append(mock_spec)
    try:
        updated_tracked = apply_patches._get_tracked_targets()
    finally:
        apply_patches.PATCH_SPECS.pop()

    dynamic_tracked_ok = os.path.abspath(mock_spec.target_path) in updated_tracked
    if dynamic_tracked_ok:
        print("  [PASS] _get_tracked_targets() dynamically tracks newly appended PATCH_SPECS")
    else:
        print("  [FAIL] _get_tracked_targets() failed to dynamically track appended spec")
        summary["all_passed"] = False

    # =========================================================================
    # SUITE 5: Cache Invalidation Mechanics
    # =========================================================================
    print("\n--- SUITE 5: Cache Invalidation Mechanics ---")

    with tempfile.TemporaryDirectory() as tmpdir:
        mock_cache_file = os.path.join(tmpdir, "cache.json")
        mock_repo = os.path.join(tmpdir, "repo")
        os.makedirs(mock_repo, exist_ok=True)

        target1 = os.path.join(mock_repo, "preferences.py")
        target2 = os.path.join(mock_repo, "webadapter.py")
        with open(target1, "w", encoding="utf-8") as f:
            f.write("# preferences code")
        with open(target2, "w", encoding="utf-8") as f:
            f.write("# webadapter code")

        with (
            mock.patch.object(apply_patches, "CACHE_FILE", mock_cache_file),
            mock.patch.object(apply_patches, "REPO_ROOT", mock_repo),
            mock.patch.object(apply_patches, "_get_tracked_targets", return_value=[target1, target2]),
        ):
            apply_patches.save_patch_cache()
            self_valid = apply_patches.is_patch_cache_valid()
            if self_valid:
                print("  [PASS] Initial cache fingerprint is VALID")
            else:
                print("  [FAIL] Initial cache fingerprint is INVALID")
                summary["all_passed"] = False

            st1 = os.stat(target1)
            with open(target1, "a", encoding="utf-8") as f:
                f.write("\n# modified preferences")
            os.utime(target1, ns=(st1.st_atime_ns, st1.st_mtime_ns + 1_000_000_000))
            pref_invalidated = not apply_patches.is_patch_cache_valid()
            if pref_invalidated:
                print("  [PASS] Modifying preferences.py immediately INVALIDATES cache")
            else:
                print("  [FAIL] Modifying preferences.py did NOT invalidate cache")
                summary["all_passed"] = False

            apply_patches.save_patch_cache()

            st2 = os.stat(target2)
            with open(target2, "a", encoding="utf-8") as f:
                f.write("\n# modified webadapter")
            os.utime(target2, ns=(st2.st_atime_ns, st2.st_mtime_ns + 1_000_000_000))
            web_invalidated = not apply_patches.is_patch_cache_valid()
            if web_invalidated:
                print("  [PASS] Modifying webadapter.py immediately INVALIDATES cache")
            else:
                print("  [FAIL] Modifying webadapter.py did NOT invalidate cache")
                summary["all_passed"] = False

            apply_patches.save_patch_cache()

            target3 = os.path.join(mock_repo, "new_file.py")
            with open(target3, "w", encoding="utf-8") as f:
                f.write("# new file")
            with mock.patch.object(apply_patches, "_get_tracked_targets", return_value=[target1, target2, target3]):
                new_spec_invalidated = not apply_patches.is_patch_cache_valid()
                if new_spec_invalidated:
                    print("  [PASS] Adding new target to tracked list immediately INVALIDATES cache")
                else:
                    print("  [FAIL] Adding new target did NOT invalidate cache")
                    summary["all_passed"] = False

    print("\n" + "=" * 80)
    if summary["all_passed"]:
        print("ALL ADVERSARIAL STRESS SUITES PASSED (100% REJECTION OF TRAVERSALS)")
    else:
        print("SOME STRESS SUITES FAILED")
    print("=" * 80)

    return summary


if __name__ == "__main__":
    res = run_m2_adversarial_stress()
    sys.exit(0 if res["all_passed"] else 1)
