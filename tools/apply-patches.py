import argparse
import ast
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, NoReturn

EX_USAGE = 64


class _PatchArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that exits with EX_USAGE (64) so code 2 stays reserved for patch drift."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EX_USAGE, f"{self.prog}: error: {message}\n")


logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger("apply-patches")

# Determine repository root
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SITE_PACKAGES = os.path.join(REPO_ROOT, "python", "Lib", "site-packages")
CACHE_FILE = os.path.join(REPO_ROOT, "python", ".patches_cache.json")
BACKUP_DIR = os.path.join(REPO_ROOT, "python", ".patches_backup")
REPORT_FILE = os.path.join(REPO_ROOT, "python", ".patches_report.json")


def _safe_relpath(path: str, start: str | None = None) -> str:
    """Compute relative path safely across drive boundaries on Windows.

    If path and start are on different drives/mounts (which occurs frequently in
    CI environments like GitHub Actions where tempfile is on C: and workspace on D:),
    os.path.relpath raises ValueError. Fall back cleanly to normalized absolute path.
    """
    base = REPO_ROOT if start is None else start
    try:
        return os.path.relpath(path, base).replace("\\", "/")
    except ValueError:
        return os.path.abspath(path).replace("\\", "/")


class PatchSeverity:
    CRITICAL = "CRITICAL"  # Essential for Windows runtime (e.g., pwd bypass)
    FEATURE = "FEATURE"  # Custom project features (/scrape, json_lite, Retry-After)
    OPTIONAL = "OPTIONAL"  # UI tweaks, engine edge-cases, default tuning


class PatchStatus:
    PATCHED = "PATCHED"
    ALREADY_APPLIED = "ALREADY_APPLIED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"


@dataclass
class PatchResult:
    name: str
    target_path: str
    severity: str
    status: str
    message: str = ""
    error_detail: str | None = None
    missing_anchors: list[str] = field(default_factory=list)
    suggestions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "target_path": self.target_path,
            "severity": self.severity,
            "status": self.status,
            "message": self.message,
            "error_detail": self.error_detail,
            "missing_anchors": self.missing_anchors,
            "suggestions": self.suggestions,
        }


@dataclass
class PatchSpec:
    name: str
    target_path: str
    description: str
    patch_func: Callable[[str, str], str]
    severity: str = PatchSeverity.FEATURE
    required_file: bool = True
    expected_anchors: list[str] = field(default_factory=list)
    diagnostic_hint: str = ""


def _strip_url_credentials(url: str) -> str:
    """Remove userinfo from a URL authority so tokens are never persisted or reported."""
    try:
        parsed = urllib.parse.urlsplit(url)
        if not parsed.netloc or "@" not in parsed.netloc:
            return url
        hostport = parsed.netloc.rpartition("@")[2]
        return urllib.parse.urlunsplit(parsed._replace(netloc=hostport))
    except ValueError:
        return url


class PatchTransaction:
    """Manages file backups and atomic rollback for patch operations."""

    def __init__(self, backup_dir: str = BACKUP_DIR):
        self.backup_dir = backup_dir
        self.originals: dict[str, str] = {}  # file_path -> original content
        self.persisted_paths: list[str] = []
        self.rollback_errors: int = 0

    def record_original(self, file_path: str, content: str) -> None:
        """Store original file content in memory and persist on disk if needed."""
        norm_path = os.path.abspath(file_path)
        if norm_path not in self.originals:
            self.originals[norm_path] = content

    def persist_backups(self) -> None:
        """Persist memory backups to disk for CLI rollback support (refreshes on new upstream commit)."""
        if not self.originals:
            return
        try:
            os.makedirs(self.backup_dir, exist_ok=True)
            manifest_file = os.path.join(self.backup_dir, "manifest.json")
            meta_file = os.path.join(self.backup_dir, "meta.json")
            current_commit = get_upstream_version_info().get("resolved_commit", "")
            prev_commit = ""
            if os.path.exists(meta_file):
                try:
                    with open(meta_file, "r", encoding="utf-8") as mtf:
                        prev_meta = json.load(mtf)
                    if isinstance(prev_meta, dict):
                        raw_prev = prev_meta.get("resolved_commit", "")
                        prev_commit = raw_prev if isinstance(raw_prev, str) else ""
                except OSError, json.JSONDecodeError:
                    prev_commit = ""
            commits_differ = bool(current_commit and prev_commit and prev_commit != current_commit)
            if commits_differ:
                shutil.rmtree(self.backup_dir, ignore_errors=True)
                os.makedirs(self.backup_dir, exist_ok=True)
            keep_existing = not commits_differ
            manifest: dict[str, str] = {}
            if keep_existing and os.path.exists(manifest_file):
                try:
                    with open(manifest_file, "r", encoding="utf-8") as mf:
                        loaded = json.load(mf)
                        if isinstance(loaded, dict):
                            manifest = loaded
                except OSError, json.JSONDecodeError:
                    pass
            for path, content in self.originals.items():
                safe_rel = _safe_relpath(path, REPO_ROOT).replace(":", "_").replace("/", "_").replace("\\", "_")
                path_hash = hashlib.sha256(os.path.normcase(os.path.realpath(path)).encode("utf-8")).hexdigest()[:8]
                norm_bak_dir = os.path.normcase(os.path.realpath(self.backup_dir))
                existing_bak = manifest.get(path)
                if (
                    keep_existing
                    and isinstance(existing_bak, str)
                    and os.path.normcase(os.path.realpath(existing_bak)).startswith(norm_bak_dir + os.sep)
                    and os.path.exists(existing_bak)
                ):
                    backup_file = existing_bak
                else:
                    backup_file = os.path.join(self.backup_dir, f"{safe_rel}_{path_hash}.bak")
                    if not keep_existing or not os.path.exists(backup_file):
                        _atomic_write(backup_file, content, encoding="utf-8", newline="")
                manifest[path] = backup_file
            _atomic_write(manifest_file, json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")
            _atomic_write(
                meta_file,
                json.dumps({"resolved_commit": current_commit or prev_commit}, indent=2),
                encoding="utf-8",
                newline="\n",
            )
        except OSError as exc:
            logger.warning(f"Could not persist rollback backups: {exc}")

    def rollback(self) -> list[str]:
        """Roll back all modified files to their original state."""
        restored = []
        self.rollback_errors = 0
        norm_repo = os.path.realpath(REPO_ROOT)
        norm_sp = os.path.realpath(SITE_PACKAGES)
        norm_bak_dir = os.path.realpath(self.backup_dir)

        c_repo = os.path.normcase(norm_repo)
        c_sp = os.path.normcase(norm_sp)
        c_bak_dir = os.path.normcase(norm_bak_dir)

        # Try memory backups first
        if self.originals:
            for path, content in self.originals.items():
                try:
                    _atomic_write(path, content, encoding="utf-8", newline="")
                    restored.append(path)
                except OSError as exc:
                    self.rollback_errors += 1
                    logger.error(f"Failed to restore {path} from memory backup: {exc}")
            return restored

        # Otherwise try disk manifest
        manifest_file = os.path.join(self.backup_dir, "manifest.json")
        if os.path.exists(manifest_file):
            try:
                with open(manifest_file, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                if not isinstance(manifest, dict):
                    self.rollback_errors += 1
                    return restored
                for orig_path, bak_path in manifest.items():
                    if not isinstance(orig_path, str) or not isinstance(bak_path, str):
                        continue
                    norm_orig = os.path.realpath(orig_path)
                    norm_bak = os.path.realpath(bak_path)
                    c_orig = os.path.normcase(norm_orig)
                    c_bak = os.path.normcase(norm_bak)

                    if not c_orig.startswith((c_repo + os.sep, c_sp + os.sep)):
                        self.rollback_errors += 1
                        logger.error("Security violation: rollback target %s outside permitted boundaries", orig_path)
                        continue
                    if not c_bak.startswith(c_bak_dir + os.sep):
                        self.rollback_errors += 1
                        logger.error("Security violation: backup file %s outside backup directory", bak_path)
                        continue

                    if os.path.exists(norm_bak):
                        with open(norm_bak, "r", encoding="utf-8", newline="") as f:
                            content = f.read()
                        _atomic_write(norm_orig, content, encoding="utf-8", newline="")
                        restored.append(norm_orig)
                    else:
                        self.rollback_errors += 1
                        logger.error("Backup file missing for %s: %s", orig_path, bak_path)
            except (OSError, json.JSONDecodeError) as exc:
                self.rollback_errors += 1
                logger.error(f"Failed to restore from disk backups: {exc}")
        return restored


def get_upstream_version_info() -> dict[str, str]:
    """Retrieve upstream sync metadata from UPSTREAM_VERSION.txt."""
    v_file = os.path.join(REPO_ROOT, "UPSTREAM_VERSION.txt")
    info = {}
    if os.path.exists(v_file):
        try:
            with open(v_file, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if "=" in line:
                        k, v = line.split("=", 1)
                        key, value = k.strip(), v.strip()
                        if key == "upstream_url":
                            value = _strip_url_credentials(value)
                        info[key] = value
        except OSError:
            pass
    return info


def diagnose_patch_failure(
    file_path: str,
    description: str,
    expected_anchors: list[str] | None,
    diagnostic_hint: str | None,
    error_message: str = "",
    file_content: str = "",
) -> tuple[list[str], list[str]]:
    """Analyze why a patch failed, identifying missing anchors and suggesting fixes."""
    missing_anchors = []
    suggestions = []

    if not os.path.exists(file_path):
        suggestions.append(f"Target file does not exist: {file_path}. Upstream may have removed or relocated it.")
        return missing_anchors, suggestions

    if not file_content:
        try:
            with open(file_path, "r", encoding="utf-8-sig") as f:
                file_content = f.read()
        except OSError as e:
            suggestions.append(f"Could not read target file for diagnostic analysis: {e}")
            return missing_anchors, suggestions

    # Check anchors
    if expected_anchors:
        for anchor in expected_anchors:
            if anchor not in file_content:
                missing_anchors.append(anchor)
                # Try finding relevant tokens in the file to aid developer
                tokens = [
                    t
                    for t in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]{3,}", anchor)
                    if t not in ("self", "None", "True", "False", "import", "from", "def", "class")
                ]
                found_lines = []
                for lineno, line in enumerate(file_content.splitlines(), start=1):
                    for tok in tokens[:3]:
                        if tok in line and len(found_lines) < 3:
                            found_lines.append(f"L{lineno}: {line.strip()[:80]}")
                            break
                if found_lines:
                    suggestions.append(
                        f"Anchor '{anchor[:40]}...' not found. Nearby matches for tokens in file:\n      "
                        + "\n      ".join(found_lines)
                    )

    if diagnostic_hint:
        suggestions.append(f"Hint: {diagnostic_hint}")

    # Add upstream version context
    upstream_info = get_upstream_version_info()
    commit = upstream_info.get("resolved_commit", "unknown")
    date = upstream_info.get("resolved_commit_date", "unknown")
    rel_path = _safe_relpath(file_path, REPO_ROOT)
    suggestions.append(f"Upstream commit: {commit} ({date}). Check upstream diff: 'git log -p -n 3 -- {rel_path}'")

    return missing_anchors, suggestions


def _get_tracked_targets() -> list[str]:
    """Return all target file paths tracked by the patch cache.
    Dynamically includes all registered PATCH_SPECS targets plus core tools.
    """
    core_targets = {
        os.path.abspath(__file__),
        os.path.join(REPO_ROOT, "tools", "disable-missing-engines.py"),
        os.path.join(REPO_ROOT, "tools", "webui_next.py"),
        os.path.join(REPO_ROOT, "UPSTREAM_VERSION.txt"),
        os.path.join(REPO_ROOT, "config", "settings.yml.example"),
    }
    for spec in PATCH_SPECS:
        core_targets.add(os.path.abspath(spec.target_path))
    return sorted(core_targets)


def _compute_fingerprints() -> dict[str, dict[str, int | str]]:
    """Compute mtime_ns, size, and SHA-256 content hash for each tracked target."""
    fp: dict[str, dict[str, int | str]] = {}
    for p in _get_tracked_targets():
        if os.path.exists(p):
            try:
                st = os.stat(p)
                with open(p, "rb") as fh:
                    digest = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                continue
            rel_p = _safe_relpath(p, REPO_ROOT)
            fp[rel_p] = {"mtime_ns": st.st_mtime_ns, "size": st.st_size, "sha256": digest}
    engines_dir = os.path.join(SITE_PACKAGES, "searx", "engines")
    if os.path.isdir(engines_dir):
        try:
            with os.scandir(engines_dir) as it:
                entries = sorted(e.name for e in it if e.name.endswith(".py") or e.is_dir())
            dir_st = os.stat(engines_dir)
            fp[_safe_relpath(engines_dir, REPO_ROOT)] = {
                "mtime_ns": dir_st.st_mtime_ns,
                "size": len(entries),
                "sha256": hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest(),
            }
        except OSError:
            pass
    return fp


def is_patch_cache_valid() -> bool:
    """Return True if all tracked targets match the cached fingerprints."""
    if not os.path.exists(CACHE_FILE):
        return False
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            cached = json.load(f)
        current = _compute_fingerprints()
        return bool(cached and cached.get("files") == current)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"Cache check failed: {exc}")
        return False


def save_patch_cache() -> None:
    """Save current target fingerprints to the cache file."""
    try:
        data = {
            "version": 1,
            "timestamp": time.time(),
            "files": _compute_fingerprints(),
        }
        _atomic_write(CACHE_FILE, json.dumps(data, indent=2), encoding="utf-8")
        logger.debug("Saved patch cache fingerprint.")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Failed to write patch cache: {exc}")


def _atomic_write(file_path: str, data: str, encoding: str = "utf-8", newline: str = "\n") -> None:
    """Atomically write data to file_path using a temporary file and os.replace.
    Includes retries with backoff for Windows filesystem lock contention.
    """
    directory = os.path.dirname(os.path.abspath(file_path))
    os.makedirs(directory, exist_ok=True)

    temp_fd, temp_path = tempfile.mkstemp(prefix=".tmp_patch_", dir=directory, text=True)
    fd_closed = False
    try:
        try:
            with open(temp_fd, "w", encoding=encoding, newline=newline) as f:
                fd_closed = True
                f.write(data)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except AttributeError, OSError:
                    pass
        finally:
            if not fd_closed:
                try:
                    os.close(temp_fd)
                except OSError:
                    pass
                fd_closed = True

        if os.path.exists(file_path):
            try:
                shutil.copymode(file_path, temp_path)
            except OSError:
                pass

        last_err = None
        for attempt in range(5):
            try:
                os.replace(temp_path, file_path)
                return
            except OSError as exc:
                if getattr(exc, "winerror", None) == 17 or getattr(exc, "errno", None) == errno.EXDEV:
                    shutil.move(temp_path, file_path)
                    return
                if isinstance(exc, PermissionError):
                    last_err = exc
                    time.sleep(0.05 * (2**attempt))
                else:
                    raise
        if last_err:
            raise last_err
    except Exception:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        raise
    finally:
        if not fd_closed:
            try:
                os.close(temp_fd)
            except OSError:
                pass
            fd_closed = True


def _is_noop_patch(patch_func, content):
    """Whether an unchanged result from *patch_func* means 'nothing to do'.

    Patch functions can opt in by setting the ``_noop_when_unchanged``
    attribute.  This covers patches that are pure ``content.replace()``
    rewrites of legacy code: if the legacy pattern is absent the file is
    already in the desired state and an unchanged return is success, not a
    lost anchor.
    """
    return getattr(patch_func, "_noop_when_unchanged", False)


def _strip_repeated_blocks(content: str, pattern: str, replacement: str = "") -> str:
    """Apply a cleanup regex until the content stops changing.

    The patch routines remove stale injected blocks with ``re.sub`` before
    re-inserting them. Looping while a marker substring is still present is
    unsafe: if the marker exists in a shape the cleanup regex cannot match
    (for example at byte 0 where the pattern requires a preceding newline),
    the substitution returns the input unchanged and the loop spins forever,
    hanging ``apply-patches.py`` and the upstream sync job. Stop as soon as
    an iteration makes no progress; the caller's anchor handling then deals
    with whatever text is left.
    """
    while True:
        new_content, count = re.subn(pattern, replacement, content, count=1)
        if count == 0 or new_content == content:
            return new_content
        content = new_content


def update_file(
    file_path: str,
    description: str,
    patch_func: Callable[[str, str], str],
    *,
    required: bool = True,
    severity: str = PatchSeverity.FEATURE,
    raise_on_failure: bool = True,
    dry_run: bool = False,
    transaction: PatchTransaction | None = None,
    expected_anchors: list[str] | None = None,
    diagnostic_hint: str = "",
    virtual_files: dict[str, str] | None = None,
) -> str | PatchResult:
    """Apply patch_func to file_path with syntax validation and atomic write.

    When raise_on_failure=True (default), raises RuntimeError on error for backward compatibility.
    When raise_on_failure=False, returns a PatchResult object without raising.
    """
    if not os.path.exists(file_path):
        if required:
            err = f"Required patch target not found for {description}: {file_path}"
            if raise_on_failure:
                raise RuntimeError(err)
            missing, suggestions = diagnose_patch_failure(
                file_path, description, expected_anchors, diagnostic_hint, error_message=err
            )
            return PatchResult(
                name=description,
                target_path=file_path,
                severity=severity,
                status=PatchStatus.FAILED,
                message=err,
                error_detail=err,
                missing_anchors=missing,
                suggestions=suggestions,
            )
        logger.warning(f"Optional file not found, skipping {description}: {file_path}")
        if raise_on_failure:
            return "SKIPPED"
        return PatchResult(
            name=description,
            target_path=file_path,
            severity=severity,
            status=PatchStatus.SKIPPED,
            message="Optional file not found, skipped.",
        )

    vkey = os.path.normcase(os.path.abspath(file_path))
    has_bom = False
    raw_bytes = b""
    if dry_run and virtual_files is not None and vkey in virtual_files:
        content = virtual_files[vkey]
        normalized_content = content
    else:
        try:
            with open(file_path, "rb") as raw_f:
                raw_bytes = raw_f.read()
            has_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
            content = raw_bytes.decode("utf-8-sig")
        except Exception as exc:
            err = f"Could not read {file_path} for {description}: {exc}"
            if raise_on_failure:
                raise RuntimeError(err) from exc
            return PatchResult(
                name=description,
                target_path=file_path,
                severity=severity,
                status=PatchStatus.FAILED,
                message=err,
                error_detail=str(exc),
            )
        # Normalize CRLF to LF for consistent regex and anchor matching
        normalized_content = content.replace("\r\n", "\n")

    try:
        result = patch_func(normalized_content, file_path)
    except Exception as exc:
        err = f"Patch function raised an exception for {description}: {exc}"
        if raise_on_failure:
            raise RuntimeError(err) from exc
        missing, suggestions = diagnose_patch_failure(
            file_path,
            description,
            expected_anchors,
            diagnostic_hint,
            error_message=str(exc),
            file_content=normalized_content,
        )
        return PatchResult(
            name=description,
            target_path=file_path,
            severity=severity,
            status=PatchStatus.FAILED,
            message=err,
            error_detail=str(exc),
            missing_anchors=missing,
            suggestions=suggestions,
        )

    if result == "ALREADY_APPLIED":
        logger.info(f"Already applied: {description}")
        if raise_on_failure:
            return "ALREADY_APPLIED"
        return PatchResult(
            name=description,
            target_path=file_path,
            severity=severity,
            status=PatchStatus.ALREADY_APPLIED,
            message="Already applied.",
        )
    elif result == normalized_content:
        if _is_noop_patch(patch_func, normalized_content):
            logger.info(f"Already applied: {description}")
            if raise_on_failure:
                return "ALREADY_APPLIED"
            return PatchResult(
                name=description,
                target_path=file_path,
                severity=severity,
                status=PatchStatus.ALREADY_APPLIED,
                message="Already in desired state (no-op rewrite).",
            )
        err = f"Patch failed for {description}: Upstream code may have changed, could not find injection point in {file_path}."
        if raise_on_failure:
            raise RuntimeError(err)
        missing, suggestions = diagnose_patch_failure(
            file_path,
            description,
            expected_anchors,
            diagnostic_hint,
            error_message=err,
            file_content=normalized_content,
        )
        return PatchResult(
            name=description,
            target_path=file_path,
            severity=severity,
            status=PatchStatus.FAILED,
            message=err,
            error_detail=err,
            missing_anchors=missing,
            suggestions=suggestions,
        )
    else:
        # Validate syntax if patching a Python file to prevent runtime breakage
        if file_path.endswith(".py"):
            try:
                ast.parse(result, filename=file_path)
            except SyntaxError as exc:
                err = f"Patch validation failed for {description}: Generated invalid Python syntax at line {exc.lineno}: {exc.msg}"
                if raise_on_failure:
                    raise RuntimeError(err) from exc
                missing, suggestions = diagnose_patch_failure(
                    file_path,
                    description,
                    expected_anchors,
                    diagnostic_hint,
                    error_message=err,
                    file_content=normalized_content,
                )
                suggestions.insert(0, f"SyntaxError line {exc.lineno}: {exc.text or ''}")
                return PatchResult(
                    name=description,
                    target_path=file_path,
                    severity=severity,
                    status=PatchStatus.FAILED,
                    message=err,
                    error_detail=f"SyntaxError at line {exc.lineno}: {exc.msg}",
                    missing_anchors=missing,
                    suggestions=suggestions,
                )

        if not dry_run:
            # Record original raw bytes verbatim (preserving BOM and CRLF without doubling CR)
            if transaction is not None:
                rollback_content = raw_bytes.decode("utf-8")
                transaction.record_original(file_path, rollback_content)
            orig_nl = "\r\n" if "\r\n" in content else "\n"
            out_encoding = "utf-8-sig" if has_bom else "utf-8"
            out_content = result.replace("\n", "\r\n") if orig_nl == "\r\n" else result
            _atomic_write(file_path, out_content, encoding=out_encoding, newline="")
            logger.info(f"Patched: {description}")
        else:
            if virtual_files is not None:
                virtual_files[vkey] = result
            logger.info(f"[DRY-RUN] Would patch: {description}")

        if raise_on_failure:
            return "PATCHED"
        return PatchResult(
            name=description,
            target_path=file_path,
            severity=severity,
            status=PatchStatus.PATCHED,
            message="Successfully patched (dry-run verified)" if dry_run else "Successfully patched.",
        )


# --- Patch 1: valkeydb.py (Windows compatibility: pwd → os.environ fallback) ---
def patch_valkeydb(content, path):
    if (
        "def _windows_safe_current_user():" in content
        and "_user_name, _user_uid = _windows_safe_current_user()" in content
        and 'if pwd is not None and hasattr(os, "getuid"):' not in content
    ):
        return "ALREADY_APPLIED"

    # If upstream has completely eliminated Unix pwd dependency, it is safe on Windows
    if "pwd" not in content:
        return "ALREADY_APPLIED"

    # 1. Wrap Unix-only `import pwd` / `import pwd, os` / `from pwd import ...` in try/except
    def _wrap_pwd_import(m: re.Match[str]) -> str:
        line = m.group(0)
        if line.startswith("from pwd import "):
            names = [
                part.split(" as ")[-1].strip()
                for part in line[len("from pwd import ") :].split(",")
                if part.strip() and part.strip() != "*"
            ]
            fallback = "\n".join(f"    {n} = None" for n in names) or "    pass"
            return f"try:\n    {line}  # Unix only\nexcept ImportError:\n{fallback}"
        import_body = line[len("import ") :].split("#", 1)[0]
        parts = [p.strip() for p in import_body.split(",") if p.strip()]
        pwd_parts = [p for p in parts if re.fullmatch(r"pwd(?:\s+as\s+[A-Za-z_][A-Za-z0-9_]*)?", p)]
        sibling_parts = [p for p in parts if p not in pwd_parts]
        if not pwd_parts:
            return line
        pwd_stmt = pwd_parts[0]
        alias = pwd_stmt.split(" as ")[-1].strip() if " as " in pwd_stmt else "pwd"
        prefix = f"import {', '.join(sibling_parts)}\n" if sibling_parts else ""
        return f"{prefix}try:\n    import {pwd_stmt}  # Unix only\nexcept ImportError:\n    {alias} = None"

    content = re.sub(
        r"^(?:import[ \t]+(?:[^\r\n#]*\b)?pwd\b[^\r\n]*|from pwd import\b.*)$",
        _wrap_pwd_import,
        content,
        flags=re.MULTILINE,
    )

    # 2. Replace call-site BEFORE injecting helper so arbitrary indentation is safe
    content = re.sub(
        r"^([ \t]+)_pw = pwd\.getpwuid\(os\.getuid\(\)\)(?![ \t]*(?:\r?\n[ \t]*return _pw\.pw_name))",
        r"\1_user_name, _user_uid = _windows_safe_current_user()",
        content,
        flags=re.MULTILINE,
    )
    content = re.sub(
        r"^([ \t]+)\w+\s*=\s*pwd\.getpwuid\((?:[^()]+|\([^()]*\))+\)(?![ \t]*(?:\r?\n[ \t]*return ))",
        r"\1_user_name, _user_uid = _windows_safe_current_user()",
        content,
        flags=re.MULTILINE,
    )

    # 3. Update logger.exception call with new variables
    content = re.sub(
        r'^([ \t]+)logger\.exception\(".*?can\'t connect valkey DB \.\.\..*?\)',
        r'\1logger.exception("[%s (%s)] can\'t connect valkey DB ...", _user_name, _user_uid)',
        content,
        flags=re.MULTILINE,
    )

    # 4. Inject Windows fallback function after logger (PEP 8: 2 blank lines)
    helper = '''


def _windows_safe_current_user():
    """Get current user safely on Windows (where pwd module is unavailable)."""
    _pwd = globals().get("pwd")
    _getpwuid = getattr(_pwd, "getpwuid", None) if _pwd is not None else globals().get("getpwuid")
    if _getpwuid is not None and hasattr(os, "getuid"):
        try:
            _pw = _getpwuid(os.getuid())
            return _pw.pw_name, _pw.pw_uid
        except (KeyError, OSError):
            pass
    # Windows fallback
    username = (
        os.environ.get("USERNAME")
        or os.environ.get("USER")
        or os.environ.get("LOGNAME")
        or "windows"
    )
    return username, -1
'''
    if "def _windows_safe_current_user():" in content:
        content = re.sub(
            r"\n{1,3}def _windows_safe_current_user\(\):.*?return username, -1",
            helper.rstrip(),
            content,
            flags=re.DOTALL,
        )
    else:
        # Try primary anchor
        content, count = re.subn(r"(logger = logging\.getLogger\(__name__\))", r"\1" + helper, content, count=1)
        if count == 0:
            # Fallback: logger with other arguments or after the last top-level import
            content, count = re.subn(r"(logger\s*=\s*logging\.getLogger\([^)]+\))", r"\1" + helper, content, count=1)
        if count == 0:
            import_matches = list(re.finditer(r"(?m)^(?:from\s+\S+\s+import\s+.+|import\s+.+)$", content))
            if import_matches:
                last_import = import_matches[-1]
                idx = last_import.end()
                content = content[:idx] + helper + content[idx:]
            else:
                content = helper + "\n" + content

    return content


# --- Patch 2: settings_defaults.py (register json_lite output format) ---
def _find_balanced_delimiter(text: str, open_idx: int) -> int:
    """Return index of the closing bracket/paren matching text[open_idx], skipping strings and comments."""
    opener = text[open_idx]
    closer = "]" if opener == "[" else ")"
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch in ("'", '"'):
            quote = text[i : i + 3] if text[i : i + 3] in ("'''", '"""') else ch
            i += len(quote)
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if len(quote) == 1 and text[i] == "\n":
                    i += 1
                    break
                if text[i : i + len(quote)] == quote:
                    i += len(quote)
                    break
                i += 1
            continue
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _find_unquoted_hash(text: str, *, is_yaml: bool = False) -> int:
    """Return index of the first '#' comment marker outside single/double-quoted strings, or -1."""
    in_quote: str | None = None
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quote is None:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "#" and (not is_yaml or i == 0 or text[i - 1].isspace()):
                return i
        else:
            if ch == "\\" and (in_quote == '"' or not is_yaml):
                i += 2
                continue
            if ch == in_quote:
                if is_yaml and in_quote == "'" and i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_quote = None
        i += 1
    return -1


def _strip_python_comments_lines(text: str) -> str:
    out_lines: list[str] = []
    for line in text.splitlines():
        h_idx = _find_unquoted_hash(line)
        out_lines.append(line[:h_idx] if h_idx != -1 else line)
    return "\n".join(out_lines)


def patch_settings_defaults(content, path):
    # Locate OUTPUT_FORMATS = [ or ( and match its balanced closing delimiter while skipping strings/comments
    match = re.search(
        r"(?m)^(?P<prefix>OUTPUT_FORMATS(?:\s*:\s*[^=\n]+)?\s*=\s*)(?P<open>[\[(])",
        content,
    )
    if not match:
        return content

    open_idx = match.start("open")
    close_idx = _find_balanced_delimiter(content, open_idx)
    if close_idx == -1:
        return content

    is_list = match.group("open") == "["
    opening = match.group("prefix") + ("[" if is_list else "(")
    body = content[open_idx + 1 : close_idx]
    closing = "]" if is_list else ")"

    if re.search(r"['\"]json_lite['\"]", _strip_python_comments_lines(body)):
        return "ALREADY_APPLIED"

    json_line = re.search(r"(?m)^([ \t]*)(['\"]json['\"])(\s*,?)([ \t]*(?:#[^\r\n]*)?)$", body)
    if json_line:
        indent, literal, _comma, comment = json_line.groups()
        indent = indent or "    "
        replacement = f"{indent}{literal},{comment}\n{indent}'json_lite',"
        body = body[: json_line.start()] + replacement + body[json_line.end() :]
    elif "\n" in body:
        # Multiline sequence: ensure the last non-empty, non-comment code line ends with a comma
        body_lines = body.splitlines(keepends=True)
        last_code_idx = -1
        for b_idx in range(len(body_lines) - 1, -1, -1):
            code_part = body_lines[b_idx]
            h_idx = _find_unquoted_hash(code_part)
            code_only = (code_part[:h_idx] if h_idx != -1 else code_part).strip()
            if code_only:
                last_code_idx = b_idx
                break
        if last_code_idx != -1:
            line = body_lines[last_code_idx]
            nl = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
            line_no_nl = line[: -len(nl)] if nl else line
            h_idx = _find_unquoted_hash(line_no_nl)
            code_part = line_no_nl[:h_idx] if h_idx != -1 else line_no_nl
            comment_part = line_no_nl[h_idx:] if h_idx != -1 else ""
            code_r = code_part.rstrip()
            ws_between = code_part[len(code_r) :]
            if not code_r.endswith(","):
                code_r += ","
            indent_m = re.match(r"^([ \t]*)", line_no_nl)
            item_indent = indent_m.group(1) if indent_m and indent_m.group(1) else "    "
            body_lines[last_code_idx] = f"{code_r}{ws_between}{comment_part}{nl or chr(10)}"
            body_lines.insert(last_code_idx + 1, f"{item_indent}'json_lite',\n")
            body = "".join(body_lines)
        else:
            body = body.rstrip() + "\n    'json_lite',\n"
    elif "#" in body:
        body = body.rstrip() + f"\n    'json_lite'{',' if not is_list else ''}"
    else:
        body = body.rstrip()
        if "," in body:
            body = body.rstrip().rstrip(",")
        if body:
            body += f", 'json_lite'{',' if not is_list else ''}"
        elif is_list:
            body = "'json_lite'"
        else:
            body = "'json_lite',"

    return content[: match.start()] + opening + body + closing + content[close_idx + 1 :]


# --- Patch 3: webutils.py (add get_json_lite_response, optimised & hardened) ---
def patch_webutils(content, path):
    # Inspect markers strictly inside def get_json_lite_response(...) so symbols
    # present in get_translated_errors/get_json_response never cause false ALREADY_APPLIED.
    fn_match = re.search(r"(?ms)^def get_json_lite_response\b.*?(?=\n(?:def |class |\Z)|\Z)", content)
    fn_body = fn_match.group(0) if fn_match else ""
    if (
        fn_body
        and "'score': _clean_score(d.get('score', 0))" in fn_body
        and "isinstance(v, bool)" in fn_body
        and "OverflowError" in fn_body
        and "_get_box" in fn_body
        and "else None" in fn_body
        and "_format_source" in fn_body
        and ("hasattr(pub, 'isoformat')" in fn_body or "sq, rc" in fn_body)
        and ("ensure_ascii=False" in fn_body or "def get_themes" not in content)
        and "d.get('title') or ''" in fn_body
        and ("unresponsive_engines" in fn_body or "def get_themes" not in content)
        and "eng = d.get('engine', '')\n        if eng:\n            return str(eng)\n        engs = d.get('engines')"
        not in fn_body
    ):
        return "ALREADY_APPLIED"

    lite_func = '''


def get_json_lite_response(sq: "SearchQuery", rc: "ResultContainer") -> str:
    """Returns a simplified JSON string (GenAI friendly, sanitized)."""
    import math

    def _clean_score(v):
        if v is None or isinstance(v, bool):
            return 0
        try:
            f = float(v)
            if math.isnan(f) or math.isinf(f):
                return 0
            return int(f) if f.is_integer() else f
        except (ValueError, TypeError, OverflowError):
            return 0

    def _format_source(d):
        engs = d.get('engines')
        if isinstance(engs, (list, tuple, set)):
            engs = {str(e) for e in engs if e is not None and str(e).strip()}
            if engs:
                return ', '.join(sorted(str(e) for e in engs if e is not None))
        elif isinstance(engs, str) and engs.strip():
            return engs
        eng = d.get('engine', '')
        if eng:
            return str(eng)
        return ''

    def _r(res):
        try:
            d = res.as_dict() if hasattr(res, 'as_dict') else (res if isinstance(res, dict) else {})
        except Exception:
            d = {}
        pub = d.get('pubdate') or d.get('publishedDate')
        if pub is not None:
            if hasattr(pub, 'isoformat') and callable(pub.isoformat):
                try:
                    pub = pub.isoformat()
                except Exception:
                    pub = str(pub)
            elif not isinstance(pub, str):
                pub = str(pub)
        r_item = {
            'title': d.get('title') or '',
            'url': d.get('url') or '',
            'content': d.get('content') or '',
            'source': _format_source(d),
            'score': _clean_score(d.get('score', 0)),
            'author': d.get('author') or '',
            'category': d.get('category') or '',
        }
        if pub is not None:
            r_item['publishedDate'] = pub
        for k in ('img_src', 'thumbnail', 'iframe_src', 'audio_src', 'length', 'engine'):
            val = d.get(k)
            if val is not None and str(val).strip():
                r_item[k] = str(val)
        meta = d.get('metadata')
        if isinstance(meta, (dict, list)) and meta:
            r_item['metadata'] = meta
        engs = d.get('engines')
        if isinstance(engs, (list, tuple, set)) and engs:
            r_item['engines'] = sorted({str(e) for e in engs if e is not None and str(e).strip()})
        return r_item

    raw_results = []
    if hasattr(rc, 'get_ordered_results'):
        try:
            raw_results = rc.get_ordered_results() or []
        except Exception:
            raw_results = getattr(rc, 'results', []) or []
    elif hasattr(rc, 'results'):
        raw_results = rc.results or []

    try:
        sugg = list(rc.suggestions or ())
    except Exception:
        sugg = []
    try:
        corr = list(rc.corrections or ())
    except Exception:
        corr = []

    data = {
        'query': getattr(sq, 'query', '') or '',
        'results': [_r(r) for r in raw_results[:50]],
        'suggestions': sugg,
        'corrections': corr,
    }
    if getattr(rc, 'answers', None):
        def _get_ans(a):
            try:
                if hasattr(a, 'as_dict'):
                    return a.as_dict().get('answer') or ''
                if isinstance(a, dict):
                    return a.get('answer') or ''
            except Exception:
                pass
            return str(a)
        data['answers'] = [_get_ans(a) for a in rc.answers]
    if getattr(rc, 'infoboxes', None):
        def _get_box(i):
            try:
                d = i.as_dict() if hasattr(i, 'as_dict') else (i if isinstance(i, dict) else None)
            except Exception:
                d = None
            urls_raw = (d.get('urls') if isinstance(d, dict) else getattr(i, 'urls', [])) or []
            urls = []
            for u in urls_raw:
                try:
                    if isinstance(u, str):
                        urls.append({'title': '', 'url': u})
                    elif isinstance(u, dict):
                        urls.append({'title': u.get('title') or '', 'url': u.get('url') or ''})
                    else:
                        urls.append({'title': getattr(u, 'title', '') or '', 'url': getattr(u, 'url', '') or ''})
                except Exception:
                    pass
            return {
                'infobox': (d.get('infobox') if isinstance(d, dict) else getattr(i, 'infobox', '')) or '',
                'content': (d.get('content') if isinstance(d, dict) else getattr(i, 'content', '')) or '',
                'urls': urls,
            }
        data['infoboxes'] = [_get_box(i) for i in rc.infoboxes]
    _unresp = getattr(rc, 'unresponsive_engines', None)
    if _unresp:
        try:
            data['unresponsive_engines'] = [
                [str(u[0]), str(u[1])] if isinstance(u, (tuple, list)) and len(u) >= 2 else [str(u), 'error']
                for u in sorted(_unresp, key=lambda x: str(x[0]) if isinstance(x, (tuple, list)) and x else str(x))
            ]
        except Exception as _ue_exc:
            logger.debug('unresponsive_engines serialization failed: %s', _ue_exc)
    return json.dumps(data, cls=JSONEncoder, ensure_ascii=False, default=str)
'''

    # If old version exists, remove it first
    if "def get_json_lite_response" in content:
        content = re.sub(
            r"(?s)\n*def get_json_lite_response.*?return json\.dumps\(data, cls=JSONEncoder.*?\)\n*", "\n", content
        )

    # Insert before get_themes while preserving a single blank-line boundary.
    # If get_themes is missing (e.g. relocated upstream), fall back to other stable entry points or EOF.
    fallback_anchors = [
        r"(^|\n)(def get_themes\b)",
        r"(^|\n)(def render\b)",
        r"(^|\n)(def is_safe_url\b)",
        r"(^|\n)(def [a-zA-Z0-9_]+\b)",
    ]
    inserted = False
    for anchor in fallback_anchors:
        if re.search(anchor, content):
            content, count = re.subn(anchor, lite_func + r"\1\2", content, count=1)
            if count > 0:
                inserted = True
                break
    if not inserted:
        content = content.rstrip() + "\n\n" + lite_func + "\n"
    return content


# --- Patch 3b: webutils.py (normalize Windows paths used in URL lookups) ---
def patch_webutils_windows_paths(content, path):
    required = (
        "file_list.append(str(f.relative_to(static_path)).replace(os.sep, '/'))",
        "result_templates.add(f.replace(os.sep, '/'))",
    )
    if all(anchor in content for anchor in required):
        return "ALREADY_APPLIED"

    replacements = {
        "file_list.append(str(f.relative_to(static_path)))": "file_list.append(str(f.relative_to(static_path)).replace(os.sep, '/'))",
        "result_templates.add(f)": "result_templates.add(f.replace(os.sep, '/'))",
    }
    patched = content
    for old, new in replacements.items():
        if old in patched:
            patched = patched.replace(old, new, 1)
    return patched


# --- Patch 3c: simple search templates (accessible search-field name) ---
def patch_simple_search_accessibility(content, path):
    """Give the primary search field an accessible, localized name.

    A placeholder is not a label and disappears once a query is entered.  The
    simple theme has icon-only controls already labelled with ``aria-label``;
    use the same localized text for its primary text input.
    """
    accessible_search_input = 'id="q" name="q" type="text" aria-label="{{ _(\'Search for...\') }}"'
    if accessible_search_input in content or re.search(r'<input\b[^>]*\bid=["\']q["\'][^>]*\baria-label=', content):
        return "ALREADY_APPLIED"
    if 'id="q"' not in content:
        return content

    search_input = 'id="q" name="q" type="text"'
    if search_input in content:
        return content.replace(search_input, accessible_search_input, 1)

    # Fallback: robust regex matching if attribute order is altered upstream
    def _add_aria_label(match):
        tag = match.group(0)
        if "aria-label=" in tag:
            return tag
        m = re.search(r'\bid=["\']q["\']', tag)
        if m:
            insert_pos = m.end()
            return tag[:insert_pos] + " aria-label=\"{{ _('Search for...') }}\"" + tag[insert_pos:]
        return tag

    patched, count = re.subn(r'<input\b[^>]*\bid=["\']q["\'][^>]*>', _add_aria_label, content, count=1)
    return patched if count > 0 else content


# --- Patch 3d: simple preferences templates (accessible input name for cookie hash) ---
def patch_preferences_accessibility(content, path):
    """Give the preferences hash input field an accessible, localized name."""
    setattr(patch_preferences_accessibility, "_noop_when_unchanged", True)  # noqa: B010
    tag_m = re.search(r'<input\b[^>]*\bid=["\']pref-hash-input["\'][^>]*>', content)
    if tag_m and "aria-label=" in tag_m.group(0):
        return "ALREADY_APPLIED"
    if 'id="pref-hash-input"' not in content:
        return content

    input_target = 'id="pref-hash-input" name="preferences"'
    accessible_target = 'id="pref-hash-input" name="preferences" aria-label="{{- _(\'Preferences hash\') -}}"'
    if input_target in content:
        return content.replace(input_target, accessible_target, 1)

    def _add_aria_label(match):
        tag = match.group(0)
        if "aria-label=" in tag:
            return tag
        m = re.search(r'\bid=["\']pref-hash-input["\']', tag)
        if m:
            insert_pos = m.end()
            return tag[:insert_pos] + " aria-label=\"{{- _('Preferences hash') -}}\"" + tag[insert_pos:]
        return tag

    patched, count = re.subn(r'<input\b[^>]*\bid=["\']pref-hash-input["\'][^>]*>', _add_aria_label, content, count=1)
    return patched if count > 0 else content


# --- Patch 3e: preferences.py (safe category validation & non-fatal parse_dict) ---
def patch_preferences_validation(content, path):
    """Ensure MultipleChoiceSetting safely filters choices, parse_cookie handles base engine names, and parse_dict handles ValidationException."""
    if (
        "self.value = [x for x in elements if x in self.choices]" in content
        and "except ValidationException as e:" in content
        and ('k.startswith(f"{disabled}__")' in content or "def parse_cookie" not in content)
        and (
            "user_setting_name in ('disabled_engines', 'enabled_engines')" in content
            or "elif user_setting_name == 'disabled_engines'" not in content
        )
        and (
            "favicons, logger" in content
            or "from searx import get_setting, settings, autocomplete, favicons" not in content
        )
    ):
        return "ALREADY_APPLIED"

    # 0. Ensure logger is imported for debug logging in parse_dict
    target_import = "from searx import get_setting, settings, autocomplete, favicons"
    if target_import in content and "favicons, logger" not in content:
        content = content.replace(
            target_import,
            "from searx import get_setting, settings, autocomplete, favicons, logger",
            1,
        )

    # 1. Update MultipleChoiceSetting.parse to filter choices instead of raising ValidationException
    old_parse = (
        "        elements = data.split(',')\n        self._validate_selections(elements)\n        self.value = elements"
    )
    new_parse = (
        "        elements = [x.strip() for x in data.split(',') if x.strip()]\n"
        "        self.value = [x for x in elements if x in self.choices]"
    )
    if old_parse in content:
        content = content.replace(old_parse, new_parse, 1)

    # 2. Update parse_dict to catch ValidationException per setting
    old_parse_dict = (
        "            if user_setting_name in self.key_value_settings:\n"
        "                if self.key_value_settings[user_setting_name].locked:\n"
        "                    continue\n"
        "                self.key_value_settings[user_setting_name].parse(user_setting)"
    )
    new_parse_dict = (
        "            if user_setting_name in self.key_value_settings:\n"
        "                if self.key_value_settings[user_setting_name].locked:\n"
        "                    continue\n"
        "                try:\n"
        "                    self.key_value_settings[user_setting_name].parse(user_setting)\n"
        "                except ValidationException as e:\n"
        "                    logger.debug('Ignored invalid preference for %s: %s', user_setting_name, e)"
    )
    if old_parse_dict in content:
        content = content.replace(old_parse_dict, new_parse_dict, 1)

    # 3. Update BooleanChoices.parse_cookie to support matching base engine names across all categories
    old_parse_cookie = (
        "    def parse_cookie(self, data_disabled: str, data_enabled: str):\n"
        "        for disabled in data_disabled.split(','):\n"
        "            if disabled in self.choices:\n"
        "                self.choices[disabled] = False\n\n"
        "        for enabled in data_enabled.split(','):\n"
        "            if enabled in self.choices:\n"
        "                self.choices[enabled] = True"
    )
    new_parse_cookie = (
        "    def parse_cookie(self, data_disabled: str, data_enabled: str):\n"
        "        for disabled in data_disabled.split(','):\n"
        "            disabled = disabled.strip()\n"
        "            if not disabled:\n"
        "                continue\n"
        "            if disabled in self.choices:\n"
        "                self.choices[disabled] = False\n"
        "            else:\n"
        "                for k in self.choices:\n"
        '                    if k == disabled or k.startswith(f"{disabled}__"):\n'
        "                        self.choices[k] = False\n\n"
        "        for enabled in data_enabled.split(','):\n"
        "            enabled = enabled.strip()\n"
        "            if not enabled:\n"
        "                continue\n"
        "            if enabled in self.choices:\n"
        "                self.choices[enabled] = True\n"
        "            else:\n"
        "                for k in self.choices:\n"
        '                    if k == enabled or k.startswith(f"{enabled}__"):\n'
        "                        self.choices[k] = True"
    )
    if old_parse_cookie in content:
        content = content.replace(old_parse_cookie, new_parse_cookie, 1)

    # 4. Trigger parse_cookie when either disabled_engines or enabled_engines is present in input_data
    old_triggers = (
        "            elif user_setting_name == 'disabled_engines':\n"
        "                self.engines.parse_cookie(input_data.get('disabled_engines', ''), input_data.get('enabled_engines', ''))\n"
        "            elif user_setting_name == 'disabled_plugins':\n"
        "                self.plugins.parse_cookie(input_data.get('disabled_plugins', ''), input_data.get('enabled_plugins', ''))"
    )
    new_triggers = (
        "            elif user_setting_name in ('disabled_engines', 'enabled_engines'):\n"
        "                self.engines.parse_cookie(input_data.get('disabled_engines', ''), input_data.get('enabled_engines', ''))\n"
        "            elif user_setting_name in ('disabled_plugins', 'enabled_plugins'):\n"
        "                self.plugins.parse_cookie(input_data.get('disabled_plugins', ''), input_data.get('enabled_plugins', ''))"
    )
    if old_triggers in content:
        content = content.replace(old_triggers, new_triggers, 1)

    return content


# --- Patch 3f: webadapter.py (safe categories.get lookup) ---
def patch_webadapter_categories(content, path):
    """Use categories.get(categ, []) in get_engineref_from_category_list to prevent KeyError."""
    if "categories.get(categ, [])" in content:
        return "ALREADY_APPLIED"

    target = "for engine in categories[categ]"
    replacement = "for engine in categories.get(categ, [])"
    if target in content:
        return content.replace(target, replacement, 1)
    return content


# --- Patch 3g: webapp.py (tab categories in Preferences & safe pre_request) ---
def patch_webapp_preferences_validation(content, path):
    """Ensure webapp.py includes categories_as_tabs in Preferences choices and catches ValidationException."""
    old_cookie_try = "    try:\n        preferences.parse_dict(sxng_request.cookies)\n\n    except Exception as e:"
    old_form_try = "        else:\n            preferences.parse_dict(sxng_request.form)\n    except Exception as e:"
    if (
        "all_categories = sorted(set(list(categories.keys()) + list(settings.get('categories_as_tabs', {}).keys())))"
        in content
        and old_cookie_try not in content
        and old_form_try not in content
    ):
        return "ALREADY_APPLIED"

    old_pref_init = (
        "    preferences = Preferences(themes, list(categories.keys()), engines, searx.plugins.STORAGE, client_pref)"
    )
    new_pref_init = (
        "    all_categories = sorted(set(list(categories.keys()) + list(settings.get('categories_as_tabs', {}).keys())))\n"
        "    preferences = Preferences(themes, all_categories, engines, searx.plugins.STORAGE, client_pref)"
    )
    if old_pref_init in content:
        content = content.replace(old_pref_init, new_pref_init, 1)

    # Catch ValidationException in pre_request cookies and form
    new_cookie_try = (
        "    try:\n"
        "        preferences.parse_dict(sxng_request.cookies)\n"
        "    except ValidationException as e:\n"
        "        logger.debug('Invalid settings in cookies: %s', e)\n"
        "    except Exception as e:"
    )
    if old_cookie_try in content:
        content = content.replace(old_cookie_try, new_cookie_try, 1)

    new_form_try = (
        "        else:\n"
        "            preferences.parse_dict(sxng_request.form)\n"
        "    except ValidationException as e:\n"
        "        logger.debug('Invalid settings in request: %s', e)\n"
        "    except Exception as e:"
    )
    if old_form_try in content:
        content = content.replace(old_form_try, new_form_try, 1)

    return content


# --- Patch 4: webapp.py (json_lite handler + ipaddress import + event loop policy) ---
def patch_webapp_json_handler(content, path):
    checks = [
        "output_format in ('json', 'json_lite')" in content,
        "output_format == 'json_lite'" in content,
        bool(re.search(r"^import ipaddress", content, re.MULTILINE)),
        bool(re.search(r"(?m)^(?:lazy\s+)?import\s+re(?:\s|$|#|,)", content)),
        "WindowsSelectorEventLoopPolicy" in content,
        (
            "asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())" not in content
            or "catch_warnings" in content
        ),
        "cont_disp = 'attachment;Filename=searx_-_{0}.csv'.format(search_query.query)" not in content,
    ]
    if all(checks):
        return "ALREADY_APPLIED"

    # 1. Widen index_error() strictly within its own function body to handle json_lite
    if "output_format in ('json', 'json_lite')" not in content:
        idx_fn_m = re.search(r"(?ms)^def index_error\b.*?(?=\n(?:def |class |\Z)|\Z)", content)
        if idx_fn_m:
            idx_fn_body = idx_fn_m.group(0)
            new_idx_body, n = re.subn(
                r"(?m)^([ \t]+)if\s+output_format\s*==\s*['\"]json['\"]:",
                r"\1if output_format in ('json', 'json_lite'):",
                idx_fn_body,
                count=1,
            )
            if n > 0:
                content = content[: idx_fn_m.start()] + new_idx_body + content[idx_fn_m.end() :]
            else:
                logger.warning("Could not patch index_error for json_lite, anchor not found.")
        else:
            logger.warning("Could not patch index_error for json_lite, function not found.")

    # 2. Add top-level `import ipaddress` (remove any indented duplicates first)
    if not re.search(r"^import ipaddress", content, re.MULTILINE):
        content = re.sub(r"^\s+import ipaddress\n", "", content, flags=re.MULTILINE)
        content, count = re.subn(r"(import warnings\n)", r"\1import ipaddress\n", content, count=1)
        if count == 0:
            content, count = re.subn(r"(from flask import\b|import flask\b)", r"import ipaddress\n\1", content, count=1)
        if count == 0:
            # Fallback: after the last top-level import or at the beginning of the file
            content, count = re.subn(
                r"(?m)^(import\s+[a-zA-Z0-9_.]+|from\s+[a-zA-Z0-9_.]+\s+import\s+.*)$",
                r"\g<0>\nimport ipaddress",
                content,
                count=1,
            )
        if count == 0:
            content = "import ipaddress\n" + content

    # 2a. Ensure top-level `import re` (CSV filename sanitization depends on it even without /scrape)
    if not re.search(r"(?m)^(?:lazy\s+)?import\s+re(?:\s|$|#|,)", content):
        content, count = re.subn(r"(^import ipaddress\n)", r"import re\n\1", content, count=1, flags=re.MULTILINE)
        if count == 0:
            content = "import re\n" + content

    # 2b. Add Windows selector event loop policy to avoid curl_cffi warning on Windows
    if "WindowsSelectorEventLoopPolicy" not in content:
        loop_policy = (
            "\nif sys.platform == 'win32':\n"
            "    import asyncio\n"
            "    import warnings as _warnings\n"
            "    try:\n"
            "        with _warnings.catch_warnings():\n"
            "            _warnings.simplefilter('ignore', DeprecationWarning)\n"
            "            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())\n"
            "    except Exception:\n"
            "        pass\n"
        )
        content, count = re.subn(r"(import sys\n)", r"\1" + loop_policy, content, count=1)
        if count == 0:
            content, count = re.subn(r"(import os\n)", r"\1" + loop_policy, content, count=1)
        if count == 0:
            content, count = re.subn(r"(import ipaddress\n)", r"\1" + loop_policy, content, count=1)
        if count == 0:
            logger.warning("Could not inject WindowsSelectorEventLoopPolicy, anchor not found.")
    elif (
        "asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())" in content
        and "catch_warnings" not in content
    ):
        content = content.replace(
            "    import asyncio\n"
            "    try:\n"
            "        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())\n"
            "    except Exception:\n"
            "        pass\n",
            "    import asyncio\n"
            "    import warnings as _warnings\n"
            "    try:\n"
            "        with _warnings.catch_warnings():\n"
            "            _warnings.simplefilter('ignore', DeprecationWarning)\n"
            "            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())\n"
            "    except Exception:\n"
            "        pass\n",
            1,
        )

    # 3. Inject json_lite handler before json handler (stable anchor point with fallbacks)
    if "output_format == 'json_lite'" not in content:
        handler = (
            "\n    if output_format == 'json_lite':\n"
            "        response = webutils.get_json_lite_response(search_query, result_container)\n"
            "        return Response(response, mimetype='application/json')\n\n"
        )
        content, count = re.subn(
            r"(?m)^(\s*if\s+output_format\s*==\s*['\"]json['\"]:\s*\n\s*response\s*=\s*webutils\.get_json_response)",
            handler + r"\1",
            content,
            count=1,
        )
        if count == 0:
            content, count = re.subn(
                r"(?m)^(\s*if\s+output_format\s*==\s*['\"]json['\"]:\s*)", handler + r"\1", content, count=1
            )
        if count == 0:
            content, count = re.subn(r"(# 3\. formats without a template\r?\n)", r"\1" + handler, content, count=1)
        if count == 0:
            content, count = re.subn(
                r"(?m)^(\s*if\s+output_format\s*==\s*['\"](?:csv|rss)['\"]:)", handler + r"\1", content, count=1
            )
        if count == 0:
            raise RuntimeError(
                f"Patch failed for {path}: Could not find json format handler anchor to inject json_lite handler."
            )

    legacy_cd = "cont_disp = 'attachment;Filename=searx_-_{0}.csv'.format(search_query.query)"
    if legacy_cd in content:
        safe_cd = (
            "_safe_csv_q = re.sub(r'[^A-Za-z0-9._-]+', '_', str(search_query.query or '').strip()).strip('._')[:64] "
            "or 'results'\n"
            "        cont_disp = 'attachment; filename=\"searx_-_{0}.csv\"'.format(_safe_csv_q)"
        )
        content = content.replace(legacy_cd, safe_cd, 1)

    return content


# --- Patch 5: webapp.py (/scrape route + trafilatura & socket & contextlib & threading imports + thread-safe pinned_dns + reusable httpx client) ---
def patch_webapp_scrape_route(content, path):
    required_anchors = [
        "def scrape()",
        "_is_blocked_scrape_host",
        "_RESERVED_TLDS",
        "pinned_dns",
        "_scrape_client",
        "_scrape_clients",
        "_scrape_client_lock",
        "_scrape_client_verify_ssl",
        "active_client.stream",
        "_thread_local_dns",
        "def _parse_scrape_url",
        "def _read_scrape_response",
        "_SCRAPE_MAX_RESPONSE_BYTES",
        "Fetched response exceeds size limit",
        "Blocked invalid scheme",
        "Redirect without Location header",
        "verify_ssl = _raw_verify_ssl not in ('false', '0', 'no', 'off')",  # fail-closed default
        "max_keepalive_connections=0",
        "_searxng_original_getaddrinfo",
        "v19-bulletproof-scrape-fix",
        "v20-redosos-scrape-fix",
        "v22-credentials-backslash-scrape-fix",
        "v23-hardened-scrape-fix",
        "# --- End GenAI Scrape ---",
        "host_clean.startswith(('0x', '0X', '0o', '0O', '0b', '0B'))",
        ".localdomain",
        ".arpa",
        "html.parser.HTMLParser",
        "_strip_html_to_text",
        "SEARXNG_SCRAPE_MAX_DURATION",
        "import urllib",
        "import re",
        "import html",
        "import httpx",
        "import zlib",
        "import idna",
        "import time",
        "trust_env=False",
        "class _ScrapeBlockedError",
        "def _is_ip_blocked",
        "def _is_reserved_scrape_host",
        "ip_direct = ipaddress.ip_address(host_clean)",
        "s6to4 = getattr(ip, 'sixtofour', None)",
        "max_duration=15.0",
        "Invalid port:",
        "Port mismatch for pinned host",
        "URLs with embedded credentials or backslashes are not allowed",
        "except _ScrapeBlockedError:",
        "lacolhost.com",
        "_redirect_deadline",
        "is_site_local",
        "_wildcard_prefix_blocked",
        "_hop_timeout",
        "isascii",
        "return True  # fail-closed on DNS resolution failure",
        "v25-hardened-scrape-fix",
        "v26-decomp-bomb-fix",
        "v27-browser-tls-scrape-fix",
        "v28-hardened-curl-cffi-fix",
        "v29-hardened-scrape-fallback-fix",
        "cffi_requests.Session(curl_options=opts, trust_env=False)",
        "remaining_redirects",
        "except (ValueError, zlib.error)",
        "chunk_idx == 0",
        "if not raw_chunk:",
        "if not ch:",
        "Unsupported Content-Type:",
        "_scrape_client = None",
        "_scrape_client_verify_ssl = None",
    ]
    if all(anchor in content for anchor in required_anchors) and (
        "def pinned_dns(" not in content or "prev_pin = getattr(_thread_local_dns, 'pin', None)" in content
    ):
        return "ALREADY_APPLIED"

    # 1. Clean ALL previous helper blocks and scrape routes completely before checking imports
    content = _strip_repeated_blocks(
        content,
        r"(?s)\n?# --- GenAI Scrape Helpers ---.*?\n# --- End GenAI Scrape ---\n?",
        "\n",
    )
    content = _strip_repeated_blocks(
        content,
        r"(?s)\n# --- GenAI Scrape Helpers ---.*?(?=\n@app\.route|\n# --- GenAI Scrape Helpers ---|\n# --- GenAI Next WebUI Integration ---|\n# --- Lightweight Runtime|\ndef run\s*\(|\Z)",
    )
    content = _strip_repeated_blocks(
        content,
        r'(?s)\n@app\.route\(\s*[\'"]/scrape[\'"].*?(?=\n# --- GenAI Next WebUI Integration ---|\n# --- Lightweight Runtime|\ndef run\s*\(|\n# --- End GenAI Scrape ---|\n@app\.route|\Z)',
    )

    # 2. Add imports at module level using line-anchored word-boundary checks
    for mod in ("re", "html", "httpx", "idna", "math", "time", "urllib", "urllib.parse", "zlib"):
        if not re.search(rf"(?m)^(?:lazy\s+)?import\s+{re.escape(mod)}(?:\s|$|#|,)", content):
            imp_stmt = f"lazy import {mod}\n" if mod == "httpx" else f"import {mod}\n"
            content, count = re.subn(r"(import warnings\n)", imp_stmt + r"\1", content, count=1)
            if count == 0:
                content, count = re.subn(r"(from flask import\b|import flask\b)", imp_stmt + r"\1", content, count=1)
            if count == 0:
                raise RuntimeError(f"Patch failed for {path}: Could not find import anchor for {mod}.")
    if not re.search(r"(?m)^(?:lazy\s+)?import\s+trafilatura(?:\s|$|#|,)", content):
        content, count = re.subn(
            r"(import flask\b|from flask import\b)",
            r"lazy import trafilatura\nimport socket\nimport contextlib\nimport threading\n\1",
            content,
            count=1,
        )
        if count == 0:
            content, count = re.subn(
                r"(import warnings\n)",
                r"lazy import trafilatura\nimport socket\nimport contextlib\nimport threading\n\1",
                content,
                count=1,
            )
        if count == 0:
            raise RuntimeError(f"Patch failed for {path}: Could not find import anchor for trafilatura.")
    else:
        # ensure socket, contextlib, and threading exist
        for mod in ("socket", "contextlib", "threading"):
            if not re.search(rf"(?m)^(?:lazy\s+)?import\s+{re.escape(mod)}(?:\s|$|#|,)", content):
                content, count = re.subn(r"((?:lazy\s+)?import trafilatura\n)", r"\1" + f"import {mod}\n", content)
                if count == 0:
                    content, count = re.subn(
                        r"(from flask import\b|import flask\b)", f"import {mod}\n" + r"\1", content, count=1
                    )
                if count == 0:
                    raise RuntimeError(f"Patch failed for {path}: Could not find import anchor for {mod}.")

    # 3. Inject global client holder and pinned_dns context manager before scrape route
    # Also define the new route
    scrape_route_code = r'''

# --- GenAI Scrape Helpers ---
# v27-browser-tls-scrape-fix
import logging as _sxng_scrape_logging


class _SxngQuietTrafilaturaEmptyLinks(_sxng_scrape_logging.Filter):
    def filter(self, record):
        return 'empty link:' not in record.getMessage()


_sxng_scrape_logging.getLogger('trafilatura.xml').addFilter(_SxngQuietTrafilaturaEmptyLinks())

# v23-hardened-scrape-fix
# v20-redosos-scrape-fix: the former chained regex tag substitutions
# (case-insensitive script/style/noscript/iframe/template removal plus a
# catch-all tag regex) had super-linear worst-case cost on adversarial HTML.
# Tag stripping is now driven by html.parser.HTMLParser, keeping worst-case
# cost linear in input size.
from html.parser import HTMLParser as _SxngHTMLParser


class _SxngHTMLTextExtractor(_SxngHTMLParser):
    """Linear-time HTML-to-text extractor (ReDoS-safe replacement for regex stripping)."""

    _IGNORE_DEPTH_TAGS = frozenset({'script', 'style', 'noscript', 'iframe', 'template', 'svg', 'head'})
    _BODY_CONTENT_TAGS = frozenset({
        'p', 'div', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
        'section', 'article', 'main', 'header', 'footer', 'nav', 'aside',
        'ul', 'ol', 'li', 'dl', 'dt', 'dd', 'table', 'thead', 'tbody', 'tr', 'td', 'th',
        'form', 'pre', 'code', 'blockquote', 'figure', 'figcaption',
        'span', 'a', 'img', 'br', 'hr', 'strong', 'em', 'b', 'i', 'button', 'input', 'textarea',
    })

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._parts = []
        self._ignore_stack = []

    def handle_starttag(self, tag, attrs):
        tag_l = tag.lower()
        if self._ignore_stack:
            top = self._ignore_stack[-1]
            if top == 'head':
                if tag_l in self._IGNORE_DEPTH_TAGS and tag_l != 'head':
                    self._ignore_stack.append(tag_l)
                    return
                if tag_l == 'body' or tag_l in self._BODY_CONTENT_TAGS:
                    self._ignore_stack.pop()
                else:
                    return
            else:
                if tag_l == top and tag_l not in ('br', 'img', 'hr', 'meta', 'link', 'input'):
                    self._ignore_stack.append(tag_l)
                return
        if tag_l in self._IGNORE_DEPTH_TAGS:
            self._ignore_stack.append(tag_l)
            return
        if tag_l in ('br', 'p', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self._parts.append(' ')

    def handle_endtag(self, tag):
        tag_l = tag.lower()
        if self._ignore_stack:
            if tag_l == self._ignore_stack[-1]:
                self._ignore_stack.pop()
            return
        if tag_l in ('p', 'div', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            self._parts.append(' ')

    def handle_data(self, data):
        if self._ignore_stack:
            return
        self._parts.append(data)

    def get_text(self):
        return ''.join(self._parts)


def _strip_html_to_text(sample_html):
    """Linear-time tag stripping for the scrape fallback text extractor."""
    if not sample_html:
        return ''
    extractor = _SxngHTMLTextExtractor()
    try:
        extractor.feed(sample_html)
        extractor.close()
    except Exception:
        return ''
    return re.sub(r'\s+', ' ', extractor.get_text()).strip()


class _ScrapeBlockedError(Exception):
    """Raised by /scrape when a request is denied for security reasons."""


class _ScrapeResponseTooLargeError(Exception):
    """Raised when an upstream /scrape response exceeds the memory budget."""


_SCRAPE_MAX_RESPONSE_BYTES = 5 * 1024 * 1024


def _validate_scrape_content_type(headers):
    """Reject clearly non-text binary Content-Types before buffering the response body."""
    raw_ct = (headers.get('content-type') or headers.get('Content-Type') or '').strip()
    if not raw_ct:
        return
    base_ct = raw_ct.split(';', 1)[0].strip().lower()
    if not base_ct:
        return
    if (
        base_ct.startswith('text/')
        or base_ct in ('application/xhtml+xml', 'application/xml', 'application/json')
        or base_ct.endswith('+xml')
        or base_ct.endswith('+json')
    ):
        return
    raise ValueError(f'Unsupported Content-Type: {base_ct[:64]}')


def _read_scrape_response(response, max_duration=15.0):
    raw_env = os.environ.get('SEARXNG_SCRAPE_MAX_DURATION')
    if raw_env is not None and not isinstance(raw_env, bool):
        try:
            env_dur = float(raw_env)
            if math.isfinite(env_dur) and env_dur > 0:
                if max_duration == 15.0:
                    max_duration = env_dur
                elif not isinstance(max_duration, bool):
                    arg_dur = float(max_duration)
                    if math.isfinite(arg_dur) and arg_dur > 0:
                        max_duration = min(arg_dur, env_dur)
                    else:
                        max_duration = env_dur
        except (ValueError, TypeError, OverflowError):
            pass

    _validate_scrape_content_type(response.headers)

    content_length = response.headers.get('content-length')
    if content_length:
        cl_str = content_length.strip()
        if cl_str.isascii() and cl_str.isdigit() and (len(cl_str) > 15 or int(cl_str) > _SCRAPE_MAX_RESPONSE_BYTES):
            raise _ScrapeResponseTooLargeError()

    # v26-decomp-bomb-fix
    import zlib as _zlib_mod
    start_time = time.monotonic()
    chunks = []
    total = 0
    raw_total = 0
    content_enc = (response.headers.get('content-encoding') or '').strip().lower()
    if content_enc == 'x-gzip':
        content_enc = 'gzip'
    if content_enc not in ('', 'identity', 'gzip', 'deflate'):
        raise ValueError(f'Unsupported Content-Encoding: {content_enc[:32]}')
    decomp = None
    if content_enc == 'gzip':
        decomp = _zlib_mod.decompressobj(16 + _zlib_mod.MAX_WBITS)
    elif content_enc == 'deflate':
        decomp = _zlib_mod.decompressobj(_zlib_mod.MAX_WBITS)
    if decomp is not None and hasattr(response, 'iter_raw'):
        chunk_idx = 0
        for raw_chunk in response.iter_raw():
            if time.monotonic() - start_time > max_duration:
                raise httpx.TimeoutException('Response read stream timed out')
            if not raw_chunk:
                continue
            raw_total += len(raw_chunk)
            if raw_total > _SCRAPE_MAX_RESPONSE_BYTES:
                raise _ScrapeResponseTooLargeError()
            rem = (_SCRAPE_MAX_RESPONSE_BYTES - total) + 1
            try:
                out_chunk = decomp.decompress(raw_chunk, rem)
            except _zlib_mod.error:
                if content_enc == 'deflate' and chunk_idx == 0:
                    decomp = _zlib_mod.decompressobj(-_zlib_mod.MAX_WBITS)
                    out_chunk = decomp.decompress(raw_chunk, rem)
                else:
                    raise
            chunk_idx += 1
            total += len(out_chunk)
            if total > _SCRAPE_MAX_RESPONSE_BYTES or decomp.unconsumed_tail:
                raise _ScrapeResponseTooLargeError()
            if out_chunk:
                chunks.append(out_chunk)
        rem_flush = (_SCRAPE_MAX_RESPONSE_BYTES - total) + 1
        tail = decomp.flush(rem_flush)
        total += len(tail)
        if total > _SCRAPE_MAX_RESPONSE_BYTES:
            raise _ScrapeResponseTooLargeError()
        if tail:
            chunks.append(tail)
    elif hasattr(response, 'iter_raw') and content_enc in ('', 'identity'):
        for chunk in response.iter_raw():
            if time.monotonic() - start_time > max_duration:
                raise httpx.TimeoutException('Response read stream timed out')
            total += len(chunk)
            if total > _SCRAPE_MAX_RESPONSE_BYTES:
                raise _ScrapeResponseTooLargeError()
            chunks.append(chunk)
    else:
        for chunk in response.iter_bytes():
            if time.monotonic() - start_time > max_duration:
                raise httpx.TimeoutException('Response read stream timed out')
            total += len(chunk)
            if total > _SCRAPE_MAX_RESPONSE_BYTES:
                raise _ScrapeResponseTooLargeError()
            chunks.append(chunk)

    body = b''.join(chunks)
    encoding = response.encoding or 'utf-8'
    try:
        return body.decode(encoding, errors='replace')
    except (LookupError, ValueError):
        return body.decode('utf-8', errors='replace')


_scrape_client = None
_scrape_clients = {}
_scrape_client_lock = threading.Lock()
_scrape_client_verify_ssl = None


def _close_scrape_clients() -> None:
    global _scrape_client, _scrape_client_verify_ssl
    with _scrape_client_lock:
        _seen_ids = set()
        _to_close = list(_scrape_clients.values())
        if _scrape_client is not None:
            _to_close.append(_scrape_client)
        for _c in _to_close:
            if id(_c) in _seen_ids:
                continue
            _seen_ids.add(id(_c))
            try:
                _c.close()
            except Exception:
                pass
        _scrape_clients.clear()
        _scrape_client = None
        _scrape_client_verify_ssl = None


import atexit as _sxng_scrape_atexit
_sxng_scrape_atexit.register(_close_scrape_clients)
_thread_local_dns = threading.local()
if not hasattr(socket, '_searxng_original_getaddrinfo'):
    socket._searxng_original_getaddrinfo = socket.getaddrinfo
_original_getaddrinfo = socket._searxng_original_getaddrinfo

def _safe_getaddrinfo(h, p, *args, **kwargs):
    pin = getattr(_thread_local_dns, 'pin', None)
    if pin:
        pin_host = pin.get('host')
        host_matches = False
        if pin_host:
            if isinstance(h, (bytes, bytearray)):
                try:
                    h_str = h.decode('ascii')
                except UnicodeDecodeError:
                    h_str = h.decode('utf-8', errors='replace')
            else:
                h_str = h or ''
            # Normalize both sides the same way httpx does: Unicode dot
            # variants (U+3002/U+FF0E/U+FF61) become '.', trailing dots are
            # stripped, then compare raw, ASCII-lowercase, IP canonical and IDNA forms.
            def _norm_gai_host(value):
                value = (value or '').strip().strip('[]').lower()
                for dot in (chr(0x3002), chr(0xFF0E), chr(0xFF61)):
                    value = value.replace(dot, '.')
                return value.rstrip('.')

            h_clean = _norm_gai_host(h_str)
            pin_clean = _norm_gai_host(pin_host)
            if h_clean == pin_clean:
                host_matches = True
            else:
                try:
                    if ipaddress.ip_address(h_clean) == ipaddress.ip_address(pin_clean):
                        host_matches = True
                except ValueError:
                    pass
                if not host_matches:
                    try:
                        enc_h = idna.encode(h_clean, uts46=True).decode('ascii')
                        enc_pin = idna.encode(pin_clean, uts46=True).decode('ascii')
                        host_matches = (enc_h == enc_pin)
                    except Exception:
                        pass

        if host_matches:
            pin_port = pin.get('port')
            if isinstance(p, (bytes, bytearray)):
                try:
                    p_str = p.decode('ascii', errors='replace')
                except Exception:
                    p_str = str(p)
            else:
                p_str = p
            port_matches = (
                p_str is None
                or p_str == pin_port
                or str(p_str) == str(pin_port)
                or (pin_port == 443 and p_str in (443, '443', 'https'))
                or (pin_port == 80 and p_str in (80, '80', 'http'))
            )
            if port_matches:
                try:
                    port_num = int(pin_port if pin_port is not None else (443 if p_str in (443, '443', 'https') else 80))
                except (ValueError, TypeError):
                    port_num = 443 if p_str in (443, '443', 'https') else 80
                req_family = args[0] if len(args) > 0 else kwargs.get('family', 0)
                pin_ips = pin.get('ips') or ([pin['ip']] if pin.get('ip') else [])
                addr_tuples = []
                for candidate in pin_ips:
                    try:
                        ip_obj = ipaddress.ip_address(candidate)
                        ip_family = socket.AF_INET6 if ip_obj.version == 6 else socket.AF_INET
                        if req_family in (0, ip_family):
                            sockaddr = (candidate, port_num, 0, 0) if ip_obj.version == 6 else (candidate, port_num)
                            addr_tuples.append((ip_family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', sockaddr))
                    except Exception:
                        continue
                if addr_tuples:
                    return addr_tuples
                raise socket.gaierror(socket.EAI_NONAME, f'Address family not supported for pinned host {pin_host}')
            else:
                raise socket.gaierror(socket.EAI_NONAME, f'Port mismatch for pinned host {pin_host}: {p} != {pin_port}')
        else:
            raise socket.gaierror(socket.EAI_NONAME, f'Unpinned host resolution blocked during DNS pin: {h}')
    return _original_getaddrinfo(h, p, *args, **kwargs)

socket.getaddrinfo = _safe_getaddrinfo


@contextlib.contextmanager
def pinned_dns(host, ip, port):
    """Thread-safe DNS pinning using threading.local().
    Bypasses standard DNS resolution for a specific host/port to a target IP
    within the current thread execution context.
    """
    ips = [ip] if isinstance(ip, str) else list(ip)
    primary = ips[0] if ips else ''
    prev_pin = getattr(_thread_local_dns, 'pin', None)
    _thread_local_dns.pin = {'host': host, 'ip': primary, 'ips': ips, 'port': port}
    try:
        yield
    finally:
        _thread_local_dns.pin = prev_pin


_RESERVED_TLDS = (
    '.localhost', '.local', '.internal', '.lan', '.home.arpa',
    '.invalid', '.test', '.example', '.onion', '.corp', '.home',
    '.localdomain', '.intranet', '.private', '.arpa',
)


def _is_reserved_scrape_host(host):
    if isinstance(host, (bytes, bytearray)):
        try:
            host = host.decode('ascii')
        except UnicodeDecodeError:
            host = host.decode('utf-8', errors='replace')
    h = (host or '').strip()
    for dot in (chr(0x3002), chr(0xFF0E), chr(0xFF61)):
        h = h.replace(dot, '.')
    h = h.rstrip('.').lower()
    if not h or h in ('localhost', 'ip6-localhost', 'ip6-loopback'):
        return True
    for tld in _RESERVED_TLDS:
        bare = tld.lstrip('.')
        if h == bare or h.endswith(tld):
            return True
    for loop_tld in ('.lvh.me', '.localtest.me', '.vcap.me', '.lacolhost.com', '.localh4.st', '.traefik.me'):
        if h == loop_tld.lstrip('.') or h.endswith(loop_tld):
            return True
    def _wildcard_prefix_blocked(prefix_val):
        import re as _re
        if not prefix_val:
            return True
        ipv4_part = _re.compile(r'^(?:0[xX][0-9a-fA-F]+|\d{1,16})$')
        hex8_pat = _re.compile(r'^[0-9a-fA-F]{8}$')

        def _parse_v4(raw_ip):
            try:
                return ipaddress.IPv4Address(raw_ip)
            except ValueError:
                pass
            try:
                return ipaddress.IPv4Address(socket.inet_aton(raw_ip))
            except (OSError, ValueError):
                return None

        matched_any = False
        labels = [lbl for lbl in prefix_val.split('.') if lbl]
        i = 0
        while i < len(labels):
            label = labels[i]
            if '--' in label or label.count('-') >= 3:
                try:
                    ip_v6 = ipaddress.IPv6Address(label.replace('-', ':'))
                    matched_any = True
                    if _is_ip_blocked(ip_v6):
                        return True
                    i += 1
                    continue
                except ValueError:
                    pass
            if '-' in label:
                parts = label.split('-')
                if 2 <= len(parts) <= 4 and all(ipv4_part.fullmatch(p) for p in parts):
                    ip_v4 = _parse_v4('.'.join(parts))
                    if ip_v4 is None or _is_ip_blocked(ip_v4):
                        return True
                    matched_any = True
                    i += 1
                    continue
                p_idx = 0
                while p_idx < len(parts):
                    if not ipv4_part.fullmatch(parts[p_idx]):
                        p_idx += 1
                        continue
                    p_end = p_idx
                    while p_end < len(parts) and ipv4_part.fullmatch(parts[p_end]):
                        p_end += 1
                    run_len = p_end - p_idx
                    if run_len >= 4:
                        for w_start in range(p_idx, p_end - 3):
                            ip_v4 = _parse_v4('.'.join(parts[w_start : w_start + 4]))
                            if ip_v4 is None or _is_ip_blocked(ip_v4):
                                return True
                            matched_any = True
                        rem = run_len % 4
                        if rem in (2, 3):
                            ip_v4 = _parse_v4('.'.join(parts[p_end - rem : p_end]))
                            if ip_v4 is None or _is_ip_blocked(ip_v4):
                                return True
                            matched_any = True
                    elif run_len in (2, 3):
                        ip_v4 = _parse_v4('.'.join(parts[p_idx:p_end]))
                        if ip_v4 is None or _is_ip_blocked(ip_v4):
                            return True
                        matched_any = True
                    p_idx = p_end
                for sub_p in parts:
                    if hex8_pat.fullmatch(sub_p):
                        if _is_ip_blocked(ipaddress.IPv4Address(int(sub_p, 16))):
                            return True
                        matched_any = True
                try:
                    ip_v6 = ipaddress.IPv6Address(label.replace('-', ':'))
                    matched_any = True
                    if _is_ip_blocked(ip_v6):
                        return True
                except ValueError:
                    pass
                i += 1
                continue
            if ipv4_part.fullmatch(label):
                run_end = i
                while run_end < len(labels) and ipv4_part.fullmatch(labels[run_end]):
                    run_end += 1
                run_len = run_end - i
                if run_len >= 4:
                    for w_start in range(i, run_end - 3):
                        ip_v4 = _parse_v4('.'.join(labels[w_start : w_start + 4]))
                        if ip_v4 is None or _is_ip_blocked(ip_v4):
                            return True
                        matched_any = True
                    rem = run_len % 4
                    if rem in (2, 3):
                        ip_v4 = _parse_v4('.'.join(labels[run_end - rem : run_end]))
                        if ip_v4 is None or _is_ip_blocked(ip_v4):
                            return True
                        matched_any = True
                    elif rem == 1:
                        tok = labels[run_end - 1]
                        if tok.lower().startswith(('0x', '0o', '0b')) or (tok.isascii() and tok.isdigit()):
                            try:
                                ip_int_val = int(tok, 0)
                            except ValueError:
                                ip_int_val = None
                            if ip_int_val is not None and 0 <= ip_int_val <= 0xFFFFFFFF:
                                if _is_ip_blocked(ipaddress.IPv4Address(ip_int_val)):
                                    return True
                                matched_any = True
                            else:
                                ip_v4 = _parse_v4(tok)
                                if ip_v4 is None or _is_ip_blocked(ip_v4):
                                    return True
                                matched_any = True
                elif run_len in (2, 3):
                    ip_v4 = _parse_v4('.'.join(labels[i:run_end]))
                    if ip_v4 is None or _is_ip_blocked(ip_v4):
                        return True
                    matched_any = True
                else:
                    tok = labels[i]
                    if tok.lower().startswith(('0x', '0o', '0b')) or (tok.isascii() and tok.isdigit()):
                        try:
                            ip_int_val = int(tok, 0)
                        except ValueError:
                            ip_int_val = None
                        if ip_int_val is not None and 0 <= ip_int_val <= 0xFFFFFFFF:
                            if _is_ip_blocked(ipaddress.IPv4Address(ip_int_val)):
                                return True
                            matched_any = True
                        else:
                            ip_v4 = _parse_v4(tok)
                            if ip_v4 is None or _is_ip_blocked(ip_v4):
                                return True
                            matched_any = True
                i = run_end
                continue
            if hex8_pat.fullmatch(label):
                if _is_ip_blocked(ipaddress.IPv4Address(int(label, 16))):
                    return True
                matched_any = True
            elif label.lower().startswith(('0x', '0o', '0b')):
                try:
                    if len(label) > 64:
                        return True
                    ip_int_val = int(label, 0)
                    if not (0 <= ip_int_val <= 0xFFFFFFFF) or _is_ip_blocked(ipaddress.IPv4Address(ip_int_val)):
                        return True
                    matched_any = True
                except ValueError:
                    return True
            i += 1
        return not matched_any

    for wc_tld in ('.nip.io', '.sslip.io', '.xip.io'):
        bare = wc_tld.lstrip('.')
        if h == bare:
            return True
        if h.endswith(wc_tld):
            prefix = h[: -len(wc_tld)]
            if _wildcard_prefix_blocked(prefix):
                return True
    return False


def _is_ip_blocked(ip):
    if not isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        try:
            ip = ipaddress.ip_address(ip)
        except ValueError:
            return True
    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or getattr(ip, 'is_site_local', False)
        or not ip.is_global
    ):
        return True
    mapped = getattr(ip, 'ipv4_mapped', None)
    if mapped is not None and _is_ip_blocked(mapped):
        return True
    s6to4 = getattr(ip, 'sixtofour', None)
    if s6to4 is not None and _is_ip_blocked(s6to4):
        return True
    teredo = getattr(ip, 'teredo', None)
    if teredo is not None and (_is_ip_blocked(teredo[0]) or _is_ip_blocked(teredo[1])):
        return True
    if ip.version == 6:
        ip_int = int(ip)
        # NAT64 Well-Known Prefix 64:ff9b::/96 (embedded IPv4 in low 32 bits)
        if (ip_int >> 32) == 0x0064FF9B0000000000000000:
            if _is_ip_blocked(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF)):
                return True
    return False


def _is_blocked_scrape_host(host, resolve_dns=True):
    if isinstance(host, (bytes, bytearray)):
        try:
            host = host.decode('ascii')
        except UnicodeDecodeError:
            host = host.decode('utf-8', errors='replace')
    host_clean = (host or '').strip().strip('[]').lower()
    for dot in (chr(0x3002), chr(0xFF0E), chr(0xFF61)):
        host_clean = host_clean.replace(dot, '.')
    host_clean = host_clean.rstrip('.')
    if '%' in host_clean:
        return True
    ascii_digits = host_clean.replace('.', '')
    if host_clean and ':' not in host_clean and not (ascii_digits.isdigit() and ascii_digits.isascii()):
        try:
            host_clean = idna.encode(host_clean, uts46=True).decode('ascii')
        except Exception:
            if not host_clean.isascii():
                return True
    if not host_clean or _is_reserved_scrape_host(host_clean):
        return True
    try:
        ip = ipaddress.ip_address(host_clean)
        return _is_ip_blocked(ip)
    except ValueError:
        if ':' in host_clean:
            return True
        dotless_host = host_clean.replace('.', '')
        if dotless_host and dotless_host.isascii() and dotless_host.isdigit():
            matched_num = False
            try:
                packed_ip = socket.inet_aton(host_clean)
                matched_num = True
                if _is_ip_blocked(ipaddress.IPv4Address(packed_ip)):
                    return True
            except Exception:
                pass
            if len(host_clean) <= 20:
                try:
                    ip_int = int(host_clean)
                    if 0 <= ip_int <= 0xFFFFFFFF:
                        matched_num = True
                        if _is_ip_blocked(ipaddress.IPv4Address(ip_int)):
                            return True
                except Exception:
                    pass
            return True if not matched_num else False
        if host_clean.startswith(('0x', '0X', '0o', '0O', '0b', '0B')):
            if len(host_clean) <= 64:
                try:
                    ip_int = int(host_clean, 0)
                    if 0 <= ip_int <= 0xFFFFFFFF:
                        return _is_ip_blocked(ipaddress.IPv4Address(ip_int))
                except Exception:
                    pass
            try:
                packed_ip = socket.inet_aton(host_clean)
                return _is_ip_blocked(ipaddress.IPv4Address(packed_ip))
            except Exception:
                pass
            return True
        if ':' not in host_clean and '.' in host_clean:
            try:
                packed_ip = socket.inet_aton(host_clean)
                return _is_ip_blocked(ipaddress.IPv4Address(packed_ip))
            except Exception:
                pass

    if not resolve_dns:
        return False

    try:
        for res in socket.getaddrinfo(host_clean, None):
            if _is_ip_blocked(res[4][0]):
                return True
    except (socket.gaierror, ValueError, OSError):
        return True  # fail-closed on DNS resolution failure
    return False


@app.route('/scrape', methods=['GET', 'POST'])
def scrape():
    """Extract main text content from URL (GenAI friendly, SSRF-protected).
    # v19-bulletproof-scrape-fix

    SECURITY: Blocks loopback, private/reserved IP ranges, link-local, and
    file:// scheme to prevent SSRF attacks and internal resource exposure.
    DNS Rebinding is mitigated via thread-safe DNS pinning, allowing SSL verification to remain enabled.

    NOTE: SSL verification is enabled by default.
    Set SEARXNG_SCRAPE_VERIFY_SSL=false to disable validation if needed.
    """
    url = sxng_request.values.get('url')
    if not url:
        json_data = sxng_request.get_json(silent=True)
        if json_data and isinstance(json_data, dict):
            url = json_data.get('url')
    if not url or not isinstance(url, str) or not url.strip():
        return jsonify({'error': 'No URL provided'}), 400
    url = url.strip()

    # v22-credentials-backslash-scrape-fix
    def _parse_scrape_url(value):
        if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in value) or '\\' in value:
            raise _ScrapeBlockedError('URLs with embedded credentials or backslashes are not allowed')
        try:
            parsed_url = urllib.parse.urlparse(value)
            # Accessing .port validates malformed or out-of-range ports.
            p = parsed_url.port
            if p is not None and (p == 0 or p > 65535):
                raise _ScrapeBlockedError(f'Invalid port: {p}')
        except _ScrapeBlockedError:
            raise
        except ValueError as exc:
            raise _ScrapeBlockedError('Invalid URL') from exc
        if (
            parsed_url.username
            or parsed_url.password
            or '@' in (parsed_url.netloc or '')
            or '\\' in (parsed_url.netloc or '')
        ):
            raise _ScrapeBlockedError('URLs with embedded credentials or backslashes are not allowed')
        return parsed_url

    def _fetch_scrape_url(request_url):
        global _scrape_client, _scrape_client_verify_ssl
        _raw_verify_ssl = os.environ.get('SEARXNG_SCRAPE_VERIFY_SSL', 'true').strip().lower()
        verify_ssl = _raw_verify_ssl not in ('false', '0', 'no', 'off')
        ua = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
              'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36')

        with _scrape_client_lock:
            active_client = _scrape_clients.get(verify_ssl)
            if active_client is None:
                if _scrape_client is not None and _scrape_client_verify_ssl == verify_ssl:
                    active_client = _scrape_client
                else:
                    # Reusable HTTP client with explicit limits and disabled keepalive
                    scrape_limits = httpx.Limits(max_keepalive_connections=0, max_connections=50)
                    # Do not inherit proxy or CA settings from the process environment.
                    # In particular, routing through HTTP(S)_PROXY would make the
                    # proxy resolve the user-controlled hostname and bypass the DNS
                    # validation and pinning performed below.
                    active_client = httpx.Client(
                        timeout=httpx.Timeout(10.0, connect=5.0, read=10.0, write=5.0),
                        follow_redirects=False,
                        verify=verify_ssl,
                        limits=scrape_limits,
                        trust_env=False,
                    )
                _scrape_clients[verify_ssl] = active_client
            _scrape_client = active_client
            _scrape_client_verify_ssl = verify_ssl

        def _normalize_scrape_host(host_raw):
            """Normalize a host the same way httpx does before transport.

            Converts Unicode dots (U+3002, U+FF0E, U+FF61) to '.', strips
            trailing dots and applies IDNA/punycode encoding. Must be applied
            before host blocking, DNS resolution and pinning so that the
            validator, the DNS pin and httpx's transport all agree on the
            exact host string that will be resolved. Without this, a pin
            keyed on a non-normalized host is silently ignored by the
            transport, re-enabling DNS rebinding (SSRF).
            """
            host_norm = (host_raw or '').strip().strip('[]').lower()
            for dot in (chr(0x3002), chr(0xFF0E), chr(0xFF61)):
                host_norm = host_norm.replace(dot, '.')
            host_norm = host_norm.rstrip('.')
            if '%' in host_norm:
                return ''
            ascii_digits = host_norm.replace('.', '')
            if host_norm and ':' not in host_norm and not (ascii_digits.isdigit() and ascii_digits.isascii()):
                try:
                    host_norm = idna.encode(host_norm, uts46=True).decode('ascii')
                except Exception:
                    if not host_norm.isascii():
                        return ''
            return host_norm

        def _get_safe_ip_url(url_to_resolve):
            parsed = urllib.parse.urlparse(url_to_resolve)
            norm_scheme = (parsed.scheme or '').lower()
            if norm_scheme not in ('http', 'https'):
                raise _ScrapeBlockedError(f'Blocked invalid scheme: {parsed.scheme}')

            host = parsed.hostname
            if not host:
                raise _ScrapeBlockedError('Empty hostname')

            host_clean = _normalize_scrape_host(host)
            if not host_clean:
                raise _ScrapeBlockedError('Empty hostname')
            if _is_reserved_scrape_host(host_clean):
                raise _ScrapeBlockedError(f'Blocked: {host} is a private/reserved host')

            try:
                ip_direct = ipaddress.ip_address(host_clean)
                if _is_ip_blocked(ip_direct):
                    raise _ScrapeBlockedError(f'Blocked: {host} is a private/reserved IP')
            except ValueError:
                if host_clean.isascii() and host_clean.isdigit() and len(host_clean) <= 20:
                    try:
                        ip_int = int(host_clean)
                        if 0 <= ip_int <= 0xFFFFFFFF:
                            v4 = ipaddress.IPv4Address(ip_int)
                            if _is_ip_blocked(v4):
                                raise _ScrapeBlockedError(f'Blocked: {host} is a private/reserved IP')
                    except _ScrapeBlockedError:
                        raise
                    except Exception:
                        pass
                if ':' not in host_clean:
                    try:
                        packed_ip = socket.inet_aton(host_clean)
                        if _is_ip_blocked(ipaddress.IPv4Address(packed_ip)):
                            raise _ScrapeBlockedError(f'Blocked: {host} is a private/reserved IP')
                    except _ScrapeBlockedError:
                        raise
                    except Exception:
                        pass
                if host_clean.startswith(('0x', '0X', '0o', '0O', '0b', '0B')) and len(host_clean) <= 64:
                    try:
                        ip_int = int(host_clean, 0)
                        if 0 <= ip_int <= 0xFFFFFFFF:
                            v4 = ipaddress.IPv4Address(ip_int)
                            if _is_ip_blocked(v4):
                                raise _ScrapeBlockedError(f'Blocked: {host} is a private/reserved IP')
                    except _ScrapeBlockedError:
                        raise
                    except Exception:
                        pass

            # Rebuild the URL with the normalized host so that the transport
            # (httpx) resolves exactly the host we validated and pinned.
            # Without this, a host like 'attacker.example' + U+3002 is
            # normalized by httpx to 'attacker.example.' which no longer
            # matches the pin host, silently disabling the pin and
            # re-enabling DNS rebinding.
            port = parsed.port or (443 if parsed.scheme == 'https' else 80)
            if ':' in host_clean and not host_clean.startswith('['):
                host_out = f'[{host_clean}]'
            else:
                host_out = host_clean
            hostport = f'{host_out}:{port}' if parsed.port else host_out
            safe_url = parsed._replace(netloc=hostport).geturl()

            try:
                addr_info = socket.getaddrinfo(host_clean, port)
                if not addr_info:
                    raise _ScrapeBlockedError(f'Could not resolve host: {host}')
                valid_ips = []
                for res in addr_info:
                    ip_raw = res[4][0]
                    if _is_ip_blocked(ip_raw):
                        raise _ScrapeBlockedError(f'Blocked: {host} resolves to a private/reserved IP')
                    valid_ips.append(ip_raw)
                if not valid_ips:
                    raise _ScrapeBlockedError(f'Could not find a global IP for {host}')
                v4_ips = [ip for ip in valid_ips if ':' not in ip]
                v6_ips = [ip for ip in valid_ips if ':' in ip]
                ordered_ips = v4_ips + v6_ips
                return ordered_ips, host_clean, port, safe_url
            except _ScrapeBlockedError:
                raise
            except (socket.gaierror, OSError) as e:
                raise _ScrapeBlockedError(f'DNS resolution failed for {host}: {e}')
            except Exception as e:
                raise RuntimeError(f'DNS resolution failed for {host}: {e}')

        def _parse_scrape_retry_after(resp):
            _ra_raw = (resp.headers.get('retry-after') or '').strip()
            if _ra_raw.isascii() and _ra_raw.isdigit() and len(_ra_raw) <= 6:
                return float(_ra_raw)
            if _ra_raw:
                try:
                    import datetime as _dt_ra
                    import email.utils as _eu_ra
                    _parsed_ra = _eu_ra.parsedate_to_datetime(_ra_raw)
                    if _parsed_ra is not None:
                        if _parsed_ra.tzinfo is None:
                            _parsed_ra = _parsed_ra.replace(tzinfo=_dt_ra.timezone.utc)
                        return max(0.0, (_parsed_ra - _dt_ra.datetime.now(_dt_ra.timezone.utc)).total_seconds())
                except (ValueError, TypeError, OverflowError):
                    return None
            return None

        def _curl_cffi_fallback(start_url, start_headers, remaining_redirects=5):
            """Browser-TLS fallback pinned to validated IPs via CURLOPT_RESOLVE (v29-hardened-scrape-fallback-fix)."""
            # v28-hardened-curl-cffi-fix
            _fb_log = _sxng_scrape_logging.getLogger(__name__)
            try:
                from curl_cffi import CurlOpt
                from curl_cffi import requests as cffi_requests
            except Exception as _imp_err:
                _fb_log.debug('curl_cffi fallback unavailable: %s', _imp_err)
                return None
            cur = start_url
            hdrs = dict(start_headers)
            hdrs['Accept-Encoding'] = 'identity'
            fb_redirects = 0
            while True:
                rem = _redirect_deadline - time.monotonic()
                if rem <= 0:
                    raise httpx.TimeoutException('Scrape redirect deadline exceeded')
                cur_p = _parse_scrape_url(cur)
                if (cur_p.scheme or '').lower() not in ('http', 'https'):
                    raise _ScrapeBlockedError(f'Blocked invalid scheme during redirect: {cur_p.scheme}')
                fb_ips, fb_host, fb_port, fb_url = _get_safe_ip_url(cur)
                opts = {
                    CurlOpt.NOPROXY: '*',
                    CurlOpt.PROXY: '',
                    CurlOpt.DNS_CACHE_TIMEOUT: 0,
                    CurlOpt.MAXFILESIZE_LARGE: _SCRAPE_MAX_RESPONSE_BYTES,
                }
                if hasattr(CurlOpt, 'HTTP_CONTENT_DECODING'):
                    opts[CurlOpt.HTTP_CONTENT_DECODING] = 0
                _host_is_ip = False
                try:
                    ipaddress.ip_address(fb_host)
                    _host_is_ip = True
                except ValueError:
                    pass
                if not _host_is_ip and fb_ips:
                    _ip_list = ','.join(f'[{ip}]' if ':' in ip else ip for ip in fb_ips)
                    opts[CurlOpt.RESOLVE] = [f'{fb_host}:{fb_port}:{_ip_list}']
                fb_sess = None
                fb_resp = None
                ct_hdr = ''
                ce_hdr = ''
                fb_body_raw = b''
                try:
                    fb_sess = cffi_requests.Session(curl_options=opts, trust_env=False)
                    fb_resp = fb_sess.get(
                        fb_url,
                        headers=hdrs,
                        impersonate='chrome',
                        allow_redirects=False,
                        verify=verify_ssl,
                        timeout=max(0.1, rem),
                        stream=True,
                        stream_buffer_chunks=1,
                    )
                    if fb_resp.status_code in (301, 302, 303, 307, 308):
                        if fb_redirects >= remaining_redirects:
                            raise RuntimeError('Too many redirects')
                        loc = fb_resp.headers.get('location')
                        if not loc or not loc.strip():
                            raise RuntimeError(f'Redirect without Location header (status {fb_resp.status_code})')
                        try:
                            cur = urllib.parse.urljoin(fb_url, loc.strip())
                        except ValueError as exc:
                            raise _ScrapeBlockedError(f'Invalid redirect URL: {exc}') from exc
                        fb_redirects += 1
                        continue
                    if fb_resp.status_code >= 400:
                        return None
                    _validate_scrape_content_type(fb_resp.headers)
                    ct_hdr = str(fb_resp.headers.get('content-type') or '')
                    ce_hdr = (fb_resp.headers.get('content-encoding') or '').strip().lower()
                    if ce_hdr == 'x-gzip':
                        ce_hdr = 'gzip'
                    if ce_hdr not in ('', 'identity', 'gzip', 'deflate'):
                        raise ValueError(f'Unsupported Content-Encoding: {ce_hdr[:32]}')
                    cl_hdr = (fb_resp.headers.get('content-length') or '').strip()
                    if cl_hdr.isascii() and cl_hdr.isdigit() and (len(cl_hdr) > 15 or int(cl_hdr) > _SCRAPE_MAX_RESPONSE_BYTES):
                        raise _ScrapeResponseTooLargeError()
                    fb_chunks = []
                    fb_total = 0
                    fb_raw_total = 0
                    fb_decomp = None
                    if ce_hdr == 'gzip':
                        fb_decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                    elif ce_hdr == 'deflate':
                        fb_decomp = zlib.decompressobj(zlib.MAX_WBITS)
                    chunk_idx = 0
                    for ch in fb_resp.iter_content(chunk_size=16384):
                        if time.monotonic() >= _redirect_deadline:
                            raise httpx.TimeoutException('Scrape redirect deadline exceeded')
                        if not ch:
                            continue
                        if fb_decomp is not None:
                            fb_raw_total += len(ch)
                            if fb_raw_total > _SCRAPE_MAX_RESPONSE_BYTES:
                                raise _ScrapeResponseTooLargeError()
                            rem_b = (_SCRAPE_MAX_RESPONSE_BYTES - fb_total) + 1
                            try:
                                out_ch = fb_decomp.decompress(ch, rem_b)
                            except zlib.error:
                                if ce_hdr == 'deflate' and chunk_idx == 0:
                                    fb_decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                                    out_ch = fb_decomp.decompress(ch, rem_b)
                                else:
                                    raise
                            chunk_idx += 1
                            fb_total += len(out_ch)
                            if fb_total > _SCRAPE_MAX_RESPONSE_BYTES or fb_decomp.unconsumed_tail:
                                raise _ScrapeResponseTooLargeError()
                            if out_ch:
                                fb_chunks.append(out_ch)
                        else:
                            fb_total += len(ch)
                            if fb_total > _SCRAPE_MAX_RESPONSE_BYTES:
                                raise _ScrapeResponseTooLargeError()
                            fb_chunks.append(ch)
                    if fb_decomp is not None:
                        fb_tail = fb_decomp.flush((_SCRAPE_MAX_RESPONSE_BYTES - fb_total) + 1)
                        fb_total += len(fb_tail)
                        if fb_total > _SCRAPE_MAX_RESPONSE_BYTES:
                            raise _ScrapeResponseTooLargeError()
                        if fb_tail:
                            fb_chunks.append(fb_tail)
                    fb_body_raw = b''.join(fb_chunks)
                except (_ScrapeBlockedError, _ScrapeResponseTooLargeError, httpx.TimeoutException, RuntimeError, ValueError, zlib.error):
                    raise
                except Exception as _fb_err:
                    _fb_log.debug('curl_cffi fallback failed for %s: %s', cur, _fb_err)
                    return None
                finally:
                    if fb_resp is not None:
                        try:
                            fb_resp.close()
                        except Exception:
                            pass
                    if fb_sess is not None:
                        try:
                            fb_sess.close()
                        except Exception:
                            pass
                enc = 'utf-8'
                _m = re.search(r'charset\s*=\s*["\']?([A-Za-z0-9_.-]+)["\']?', ct_hdr, re.IGNORECASE)
                if _m:
                    enc = _m.group(1)
                try:
                    return fb_body_raw.decode(enc, errors='replace')
                except LookupError:
                    return fb_body_raw.decode('utf-8', errors='replace')

        try:
            _env_dur = float(os.environ.get('SEARXNG_SCRAPE_MAX_DURATION', '15.0'))
            _redirect_budget = _env_dur if (math.isfinite(_env_dur) and _env_dur > 0) else 15.0
        except (ValueError, TypeError, OverflowError):
            _redirect_budget = 15.0
        _redirect_deadline = time.monotonic() + _redirect_budget
        current_url = request_url
        _retried_429 = False
        _redirect_count = 0
        while _redirect_count < 5:
            if time.monotonic() >= _redirect_deadline:
                raise httpx.TimeoutException('Scrape redirect deadline exceeded')

            cur_parsed = _parse_scrape_url(current_url)
            if (cur_parsed.scheme or '').lower() not in ('http', 'https'):
                raise _ScrapeBlockedError(f'Blocked invalid scheme during redirect: {cur_parsed.scheme}')

            safe_ips, original_host, port, safe_url = _get_safe_ip_url(current_url)
            headers = {
                'User-Agent': ua,
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'ja,en-US;q=0.9,en;q=0.8',
                'Accept-Encoding': 'gzip, deflate, identity',
                'Upgrade-Insecure-Requests': '1',
                'Sec-Fetch-Dest': 'document',
                'Sec-Fetch-Mode': 'navigate',
                'Sec-Fetch-Site': 'none',
                'Sec-Fetch-User': '?1',
            }

            remaining_dur = _redirect_deadline - time.monotonic()
            if remaining_dur <= 0:
                raise httpx.TimeoutException('Scrape redirect deadline exceeded')

            _hop_timeout = httpx.Timeout(
                max(0.1, min(10.0, remaining_dur)),
                connect=max(0.1, min(5.0, remaining_dur)),
                read=max(0.1, min(10.0, remaining_dur)),
                write=max(0.1, min(5.0, remaining_dur)),
            )

            # Use thread-safe DNS Pinning context manager
            # v25-hardened-scrape-fix
            _retry_wait = None
            _need_cffi_fb = False
            _fb_exc = None
            with pinned_dns(original_host, safe_ips, port):
                # current_url was rebuilt with the normalized host, so the
                # transport always looks up the exact pinned host. TLS verify
                # still uses the host name, while the socket connects to the
                # validated safe IP.
                with active_client.stream('GET', safe_url, headers=headers, timeout=_hop_timeout) as response:
                    _ra_sec = None
                    if response.status_code in (429, 503):
                        _ra_raw_hdr = (response.headers.get('retry-after') or '').strip()
                        _ra_sec = _parse_scrape_retry_after(response)
                        if not _retried_429:
                            _eff_ra = _ra_sec if _ra_raw_hdr else 0.6
                            _rem_after = _redirect_deadline - time.monotonic()
                            if _eff_ra is not None and _eff_ra <= 2.5 and _rem_after > (_eff_ra + 1.0):
                                _retry_wait = max(0.25, _eff_ra)
                    if _retry_wait is None:
                        _long_retry_after = response.status_code in (429, 503) and _ra_sec is not None and _ra_sec > 2.5
                        if response.status_code in (403, 405, 429, 503) and not _long_retry_after:
                            _need_cffi_fb = True
                            try:
                                response.raise_for_status()
                            except Exception as _he:
                                _fb_exc = _he
                        elif response.status_code not in (301, 302, 303, 307, 308):
                            response.raise_for_status()
                            remaining_dur = _redirect_deadline - time.monotonic()
                            if remaining_dur <= 0:
                                raise httpx.TimeoutException('Scrape redirect deadline exceeded')
                            return _read_scrape_response(response, max_duration=remaining_dur)
                        else:
                            location = response.headers.get('location')
                            if not location or not location.strip():
                                raise RuntimeError(f'Redirect without Location header (status {response.status_code})')
                            try:
                                current_url = urllib.parse.urljoin(safe_url, location.strip())
                            except ValueError as exc:
                                raise _ScrapeBlockedError(f'Invalid redirect URL: {exc}') from exc
                            _redirect_count += 1
            if _need_cffi_fb:
                _fb_text = _curl_cffi_fallback(
                    current_url,
                    headers,
                    remaining_redirects=max(0, 5 - _redirect_count),
                )
                if _fb_text is not None:
                    return _fb_text
                if _fb_exc is not None:
                    raise _fb_exc
                raise RuntimeError('Scrape fetch failed')
            if _retry_wait is not None:
                _retried_429 = True
                time.sleep(_retry_wait)
                continue
        else:
            raise RuntimeError('Too many redirects')

    try:
        parsed = _parse_scrape_url(url)
    except _ScrapeBlockedError as e:
        return jsonify({'error': str(e)}), 400
    if (parsed.scheme or '').lower() not in ('http', 'https') or _is_blocked_scrape_host(parsed.hostname, resolve_dns=False):
        return jsonify({'error': 'Invalid or blocked URL'}), 400

    try:
        downloaded = _fetch_scrape_url(url) or ''
        content_text = None
        try:
            content_text = trafilatura.extract(
                downloaded, include_comments=False, include_tables=True
            )
        except Exception:
            content_text = None

        if not content_text and downloaded:
            # Fallback to linear-time HTML text extraction (ReDoS-safe).
            # The former chained case-insensitive tag-stripping regex calls
            # had super-linear worst-case cost on adversarial HTML, so tag
            # stripping is now driven by `html.parser.HTMLParser` (O(n)).
            sample_html = downloaded[:1_000_000]
            raw_text = _strip_html_to_text(sample_html)
            if raw_text:
                content_text = raw_text[:5000]

        if not content_text:
            return jsonify({'error': 'Could not extract content'}), 422

        return jsonify({'url': url, 'content': content_text})
    except _ScrapeResponseTooLargeError:
        return jsonify({'error': 'Fetched response exceeds size limit'}), 502
    except httpx.TimeoutException as e:
        return jsonify({'error': f'Fetch timeout: {str(e)[:100]}'}), 504
    except httpx.HTTPError as e:
        return jsonify({'error': f'Fetch failed: {str(e)[:100]}'}), 502
    except _ScrapeBlockedError as e:
        return jsonify({'error': str(e)[:100]}), 400
    except (ValueError, zlib.error) as e:
        return jsonify({'error': f'Fetch failed: {str(e)[:100]}'}), 502
    except RuntimeError as e:
        return jsonify({'error': str(e)[:100]}), 502
    except Exception as e:
        return jsonify({'error': f'Fetch failed: {str(e)[:100]}'}), 500

# --- End GenAI Scrape ---

'''

    # Primary anchor: @app.route('/search')
    content, count = re.subn(
        r"(?m)^(@app\.route\(\s*['\"]/search['\"])", lambda m: scrape_route_code + m.group(1), content, count=1
    )
    if count == 0:
        # Fallback 1: any blueprint or route on /search
        content, count = re.subn(
            r"(?m)^(@\w+\.route\(\s*['\"]/search['\"])", lambda m: scrape_route_code + m.group(1), content, count=1
        )
    if count == 0:
        # Fallback 2: any route on root '/'
        content, count = re.subn(
            r"(?m)^(@\w+\.route\(\s*['\"]/['\"])", lambda m: scrape_route_code + m.group(1), content, count=1
        )
    if count == 0:
        # Fallback 3: def search()
        content, count = re.subn(r"(?m)^(def search\s*\()", lambda m: scrape_route_code + m.group(1), content, count=1)
    if count == 0:
        # Fallback 4: append to end of webapp.py
        content = content.rstrip() + "\n\n" + scrape_route_code + "\n"

    return content


# --- Patch 6: engines/__init__.py (restore upstream disabled-engine semantics) ---
def patch_engines_init(content, path):
    """Undo legacy patches that made ``disabled`` act like ``inactive``.

    SearXNG keeps disabled engines loaded so users can enable them in
    preferences or invoke them with a bang.  Only ``inactive`` means removed.
    This cleanup is retained so existing installations are repaired on the
    next patch run; pristine upstream files are left unchanged.

    The function reports ``ALREADY_APPLIED`` directly when the content is
    unchanged, so it must not also set ``_noop_when_unchanged``: that flag only
    exists for patches whose rewrite returns the input content itself.
    """
    # Pure replace() rewrite of legacy blocks; unchanged == already restored.
    early_return_block = """
    # Early return for engines that are intentionally disabled or inactive in config.
    if engine_data.get('inactive') is True:
        logger.debug('Engine \"%s\" is inactive in config, skipping load', engine_name)
        return None
    if engine_data.get('disabled') is True:
        logger.debug('Engine \"%s\" is disabled in config, skipping load', engine_name)
        return None
"""
    combined_loop_block = """        if engine_data.get(\"inactive\") is True or engine_data.get(\"disabled\") is True:
            logger.debug(
                \"loading engine %s skipped: inactive or disabled in config!\",
                engine_data.get(\"name\", \"???\"),
            )
            continue
"""

    patched = content.replace(early_return_block, "")
    patched = patched.replace(
        combined_loop_block,
        '        if engine_data.get("inactive") is True:\n            continue\n',
    )
    return "ALREADY_APPLIED" if patched == content else patched


# --- Patch 6b: engines/__init__.py (fast-path skip inactive & unconfigured onion engines) ---
def patch_engines_fast_load(content: str, path: str) -> str:
    """Optimize engine loading by skipping inactive and unavailable onion engines before importing."""
    old_log_fmt = (
        "logger.error(\n"
        '                "(PID %s) %s: can\'t register engine (loading engine failed)",\n'
        "                os.getpid(),\n"
        '                engine_data.get("name", "???"),\n'
        "            )"
    )
    downgraded_log_fmt = (
        "logger.debug(\n"
        '                "(PID %s) %s: can\'t register engine (loading engine skipped or failed)",\n'
        "                os.getpid(),\n"
        '                engine_data.get("name", "???"),\n'
        "            )"
    )
    if (
        "sxng-fast-engine-load-v2" in content
        and "isinstance(_raw_cats, (list, tuple, set, frozenset))" in content
        and downgraded_log_fmt not in content
        and "loading engine skipped or failed" not in content
        and "engine_data.get('categories', [])" not in content
    ):
        return "ALREADY_APPLIED"

    fast_load_code = (
        "    # sxng-fast-engine-load-v2: skip inactive or unavailable onion engines before import\n"
        "    if engine_data.get('inactive') is True:\n"
        "        return None\n"
        "    _using_tor = settings['outgoing'].get('using_tor_proxy') or engine_data.get('using_tor_proxy', False)\n"
        "    _raw_cats = engine_data.get('categories') or ()\n"
        "    _norm_cats = (\n"
        "        [c.strip() for c in _raw_cats.split(',')]\n"
        "        if isinstance(_raw_cats, str)\n"
        "        else (list(_raw_cats) if isinstance(_raw_cats, (list, tuple, set, frozenset)) else [])\n"
        "    )\n"
        "    if not _using_tor and ('onions' in _norm_cats or module_name in ('ahmia', 'torch')):\n"
        "        return None\n"
    )

    if "sxng-fast-engine-load-v1" in content:
        content = re.sub(
            r"    # sxng-fast-engine-load-v1:.*?\n    if not _using_tor and \(\n.*?\n    \):\n        return None\n",
            fast_load_code,
            content,
            count=1,
            flags=re.DOTALL,
        )
    elif "sxng-fast-engine-load-v2" not in content:
        target = "    try:\n        engine = load_module(module_name + '.py', ENGINE_DIR)"
        if target in content:
            content = content.replace(target, fast_load_code + target, 1)
        else:
            target_fb = "        return None\n    try:"
            if target_fb in content:
                content = content.replace(target_fb, "        return None\n" + fast_load_code + "    try:", 1)
            else:
                raise RuntimeError("Could not find injection point in engines/__init__.py for fast-load")
    else:
        if "engine_data.get('categories', [])" in content:
            content = content.replace("engine_data.get('categories', [])", "(engine_data.get('categories') or ())")
        old_norm = "    _norm_cats = [c.strip() for c in _raw_cats.split(',')] if isinstance(_raw_cats, str) else list(_raw_cats)\n"
        new_norm = (
            "    _norm_cats = (\n"
            "        [c.strip() for c in _raw_cats.split(',')]\n"
            "        if isinstance(_raw_cats, str)\n"
            "        else (list(_raw_cats) if isinstance(_raw_cats, (list, tuple, set, frozenset)) else [])\n"
            "    )\n"
        )
        if old_norm in content:
            content = content.replace(old_norm, new_norm, 1)

    # Restore real registration failures back to logger.error (do not hide errors at debug level)
    downgraded_log = "logger.debug(\n                f\"(PID {os.getpid()}) {engine_data.get('name', '???')}: can't register engine (loading engine skipped or failed)\"\n            )"
    restored_log = "logger.error(\n                f\"(PID {os.getpid()}) {engine_data.get('name', '???')}: can't register engine (loading engine failed)\"\n            )"
    if downgraded_log in content:
        content = content.replace(downgraded_log, restored_log)
    if downgraded_log_fmt in content:
        content = content.replace(downgraded_log_fmt, old_log_fmt)

    return content


# --- Patch 7: search/processors/__init__.py (restore upstream disabled-engine semantics) ---
def patch_processors_init(content, path):
    # Pure replace() rewrite of the legacy block; unchanged == already restored.
    # The function returns "ALREADY_APPLIED" itself for unchanged content, so it
    # does not need the ``_noop_when_unchanged`` opt-in.
    injected_block = """            if eng_settings.get("disabled", False) is True:
                logger.debug("Engine '%s' is disabled in config, skipping processor init.", eng_name)
                continue
"""
    patched = content.replace(injected_block, "")
    return "ALREADY_APPLIED" if patched == content else patched


# --- Patch 8: engines/google.py (fix CAPTCHA false positives) ---
def patch_google_captcha(content, path):
    if 'loc = (resp.headers.get("Location")' in content and (
        "_exc.response = resp" in content
        or not re.search(r"raise\s+SearxEngine(?:Captcha|AccessDenied|TooManyRequests)Exception\s*\(", content)
    ):
        return "ALREADY_APPLIED"
    old_detect = '    sorry = resp.url.host == "sorry.google.com" or resp.url.path.startswith("/sorry") or resp.status_code == 302\n'
    new_detect = (
        '    loc = (resp.headers.get("Location") or resp.headers.get("location") or "")\n'
        '    _is_sorry_302 = resp.status_code == 302 and ("/sorry" in loc or "sorry.google.com" in loc or not loc)\n'
        '    sorry = resp.url.host == "sorry.google.com" or resp.url.path.startswith("/sorry") or _is_sorry_302\n'
    )
    old = (
        "    if resp.status_code == 302:\n"
        "        raise SearxEngineCaptchaException()\n"
        "\n"
        '    if len(resp.text) < 2000 and "/sorry/" in resp.text:\n'
        "        raise SearxEngineCaptchaException()"
    )
    new = (
        "    if resp.status_code == 302:\n"
        '        loc = (resp.headers.get("Location") or resp.headers.get("location") or "")\n'
        '        if "/sorry" in loc or "sorry.google.com" in loc or not loc:\n'
        "            raise SearxEngineCaptchaException()\n"
        "\n"
        '    if len(resp.text) < 2000 and "/sorry/" in resp.text:\n'
        "        raise SearxEngineCaptchaException()"
    )
    if old_detect in content:
        content = content.replace(old_detect, new_detect, 1)
    elif old in content:
        content = content.replace(old, new, 1)
    elif "def detect_google_sorry(" in content and "resp.status_code == 302" in content:
        return content
    else:
        content, attached = _attach_response_to_raises(content)
        return content if attached else "ALREADY_APPLIED"
    content, _ = _attach_response_to_raises(content)
    return content


# --- Patch 9: engines/sogou.py (robust CAPTCHA detection) ---
def patch_sogou_captcha(content, path):
    # replace() rewrite; unchanged == nothing to do (see patch_google_captcha).
    setattr(patch_sogou_captcha, "_noop_when_unchanged", True)  # noqa: B010
    if (
        "antispider" in content
        and "captcha" in content.lower()
        and "resp.headers.get" in content
        and (
            "_exc.response = resp" in content
            or not re.search(r"raise\s+SearxEngine(?:Captcha|AccessDenied|TooManyRequests)Exception\s*\(", content)
        )
    ):
        return "ALREADY_APPLIED"
    old = (
        "def response(resp):\n"
        "    if (\n"
        "        resp.status_code == 302\n"
        "        and resp.next_request is not None\n"
        '        and str(resp.next_request.url).startswith("http://www.sogou.com/antispider")\n'
        "    ):\n"
        "        raise SearxEngineCaptchaException()"
    )
    new = (
        "def response(resp):\n"
        "    if resp.status_code == 302:\n"
        '        loc = resp.headers.get("Location") or resp.headers.get("location") or ""\n'
        '        if "antispider" in loc or "sogou.com/antispider" in loc:\n'
        "            raise SearxEngineCaptchaException()\n"
        '        if resp.next_request is not None and str(resp.next_request.url).startswith("http://www.sogou.com/antispider"):\n'
        "            raise SearxEngineCaptchaException()\n"
        '        text_preview = (resp.text or "")[:4096]\n'
        '        if "antispider" in text_preview or "captcha" in text_preview.lower():\n'
        "            raise SearxEngineCaptchaException()\n"
        "    if resp.status_code == 200:\n"
        '        text_preview = (resp.text or "")[:8192].lower()\n'
        '        if "antispider" in text_preview and ("captcha" in text_preview or "verify" in text_preview):\n'
        '            if "class=\\"result\\"" not in text_preview and "class=\\"rb\\"" not in text_preview:\n'
        "                raise SearxEngineCaptchaException()"
    )
    if old in content:
        content = content.replace(old, new)
    content, _ = _attach_response_to_raises(content)
    return content


# --- Patch 10: search/processors/abstract.py (restore configured suspension times) ---
def patch_abstract_suspend(content, path):
    """Undo the legacy global cap that overrode ``suspended_times``.

    ``max_ban_time_on_fail`` applies to ordinary engine failures.  Explicit
    SearXNG access-denied and CAPTCHA exceptions carry their own values from
    ``search.suspended_times`` and must retain those configured values.
    """
    # Pure replace() rewrite of the legacy cap; unchanged == already restored.
    legacy = (
        '            suspended_time = min(suspended_time, get_setting("search.max_ban_time_on_fail"))\n'
        '            if "captcha" in suspend_reason.lower() or "SearxEngineCaptcha" in suspend_reason:\n'
        "                suspended_time = min(suspended_time, 900)\n"
        "            if suspended_time > 120 and self.continuous_errors == 1:\n"
        "                suspended_time = min(suspended_time, 120)\n"
        "\n"
        "            self.suspend_end_time = default_timer() + suspended_time\n"
        "            self.suspend_reason = suspend_reason\n"
        '            logger.debug("Suspend for %i seconds", suspended_time)'
    )
    upstream = (
        "            self.suspend_end_time = default_timer() + suspended_time\n"
        "            self.suspend_reason = suspend_reason\n"
        '            logger.debug("Suspend for %i seconds", suspended_time)'
    )
    patched = content.replace(legacy, upstream)
    return "ALREADY_APPLIED" if patched == content else patched


# --- Patch 11: search/processors/online.py (Retry-After + CAPTCHA logging) ---
def patch_online_captcha(content, path):
    if (
        "except SearxEngineCaptchaException as e:" in content
        and "except SearxEngineTooManyRequestsException as e:" in content
        and "except SearxEngineAccessDeniedException as e:" in content
        and "def _parse_retry_after_header" in content
        and ("parsedate_to_datetime" in content or "return max(5, min(v, 900))" not in content)
        and ("datetime.timezone.utc" in content or "return max(5, min(v, 900))" not in content)
        and ("hdr.isascii()" in content or "return max(5, min(v, 900))" not in content)
        and "e.suspended_time = min(e.suspended_time, retry_after)" not in content
        and "e.suspended_time = retry_after if e.suspended_time is None else min(e.suspended_time, retry_after)"
        not in content
        and "min(e.suspended_time, _jit)" not in content
        and "min(e.suspended_time, 900)" not in content
        and "utcnow" not in content
        and ("_ENGINE_SEMAPHORES" in content or "class OnlineProcessor" not in content)
        and ("_progressive_429_suspend" in content or "class OnlineProcessor" not in content)
        and ("if base <= 0:\n        return 0" in content or "class OnlineProcessor" not in content)
        and ("if not _acquired:" in content or "class OnlineProcessor" not in content)
        and ("with self.suspended_status.lock:" in content or "class OnlineProcessor" not in content)
        and ("_get_engine_gap" in content or "class OnlineProcessor" not in content)
        and ("_LocalConcurrencyTimeout" in content or "class OnlineProcessor" not in content)
        and (
            "_ENGINE_LAST_REQ[self.engine.name] = max(_prev_t, _now_t + _eff_sl)" in content
            or "class OnlineProcessor" not in content
        )
        and ("_sxng_timeit.default_timer()" in content or "class OnlineProcessor" not in content)
    ):
        return "ALREADY_APPLIED"

    original = content
    helper_present = "_parse_retry_after_header" in content

    new_helper = (
        "def _parse_retry_after_header(resp) -> int | None:\n"
        "    if resp is None:\n"
        "        return None\n"
        "    try:\n"
        "        hdr = None\n"
        "        if hasattr(resp, 'headers'):\n"
        "            hdr = resp.headers.get('Retry-After') or resp.headers.get('retry-after')\n"
        "        if hdr is None:\n"
        "            return None\n"
        "        hdr = hdr.strip()\n"
        "        if hdr.isascii() and hdr.isdigit():\n"
        "            if len(hdr) > 12:\n"
        "                return 900\n"
        "            v = int(hdr)\n"
        "            return max(5, min(v, 900))\n"
        "        import datetime\n"
        "        import email.utils\n"
        "        dt = email.utils.parsedate_to_datetime(hdr)\n"
        "        if dt is not None:\n"
        "            if dt.tzinfo is None:\n"
        "                dt = dt.replace(tzinfo=datetime.timezone.utc)\n"
        "            now = datetime.datetime.now(datetime.timezone.utc)\n"
        "            delta = int((dt - now).total_seconds())\n"
        "            return max(5, min(delta, 900))\n"
        "    except Exception:\n"
        "        pass\n"
        "    return None"
    )

    if not helper_present:
        old_import = (
            "from searx.metrics.error_recorder import count_error\nfrom .abstract import EngineProcessor, RequestParams"
        )
        new_import = (
            "from searx.metrics.error_recorder import count_error\n"
            "from .abstract import EngineProcessor, RequestParams\n"
            "\n"
            "\n" + new_helper
        )
        if old_import in content:
            content = content.replace(old_import, new_import, 1)
            helper_present = True
        else:
            # Fallback 1: match "from .abstract import ..."
            m = re.search(r"(?m)^(from \.abstract import [^\n]+\n)", content)
            if m:
                idx = m.end()
                content = content[:idx] + "\n\n" + new_helper + "\n" + content[idx:]
                helper_present = True
            else:
                # Fallback 2: match "class OnlineEngineProcessor"
                m = re.search(r"(?m)^(class OnlineEngineProcessor\b)", content)
                if m:
                    idx = m.start()
                    content = content[:idx] + new_helper + "\n\n\n" + content[idx:]
                    helper_present = True
    else:
        if "return max(5, min(v, 900))" in content and (
            "parsedate_to_datetime" not in content or "utcnow" in content or "hdr.isascii()" not in content
        ):
            content = re.sub(
                r"(?s)def _parse_retry_after_header\(resp\).*?except Exception:\s*pass\s*return None",
                new_helper,
                content,
                count=1,
            )
        # Legacy hard-coded CAPTCHA cap from pre-patch-11 installs.
        content = content.replace("            e.suspended_time = min(e.suspended_time, 900)\n", "")
        content = content.replace(
            "e.suspended_time = min(e.suspended_time, retry_after)",
            "e.suspended_time = retry_after if e.suspended_time is None else max(e.suspended_time, retry_after)",
        )
        content = content.replace(
            "e.suspended_time = retry_after if e.suspended_time is None else min(e.suspended_time, retry_after)",
            "e.suspended_time = retry_after if e.suspended_time is None else max(e.suspended_time, retry_after)",
        )

    # Inject progressive 429 suspension + per-engine concurrency gate on real OnlineProcessor
    if "class OnlineProcessor" in content and "_ENGINE_SEMAPHORES" not in content:
        gate_helpers = (
            "\n\nimport random as _sxng_random\n"
            "import threading as _sxng_threading\n"
            "import time as _sxng_time\n"
            "\n"
            "_ENGINE_SEMAPHORES: dict[str, _sxng_threading.BoundedSemaphore] = {}\n"
            "_ENGINE_SEM_LOCK = _sxng_threading.Lock()\n"
            "_ENGINE_LAST_REQ: dict[str, float] = {}\n"
            "\n"
            "\n"
            "def _get_engine_semaphore(engine_name: str) -> _sxng_threading.BoundedSemaphore:\n"
            "    with _ENGINE_SEM_LOCK:\n"
            "        sem = _ENGINE_SEMAPHORES.get(engine_name)\n"
            "        if sem is None:\n"
            "            sem = _sxng_threading.BoundedSemaphore(2)\n"
            "            _ENGINE_SEMAPHORES[engine_name] = sem\n"
            "        return sem\n"
            "\n"
            "\n"
            "def _jitter_suspend_seconds(base: int) -> int:\n"
            "    return max(5, min(900, int(base * (1.0 + _sxng_random.uniform(0.0, 0.15)))))\n"
            "\n"
            "\n"
            "def _progressive_429_suspend(configured: int | None, continuous_errors: int) -> int:\n"
            "    base = int(configured) if configured is not None else 600\n"
            "    if base <= 0:\n"
            "        return 0\n"
            "    if continuous_errors <= 0:\n"
            "        return _jitter_suspend_seconds(min(base, 60))\n"
            "    if continuous_errors == 1:\n"
            "        return _jitter_suspend_seconds(min(base, 180))\n"
            "    return _jitter_suspend_seconds(base)\n"
        )
        m_cls = re.search(r"(?m)^(class OnlineProcessor\b)", content)
        if m_cls:
            content = content[: m_cls.start()] + gate_helpers.lstrip("\n") + "\n\n" + content[m_cls.start() :]

        # Wrap OnlineProcessor._search_basic body with per-engine semaphore + light stagger
        old_basic_call = "            search_results = self._search_basic(query, params)\n"
        new_basic_call = (
            "            _eng_sem = _get_engine_semaphore(self.engine.name)\n"
            "            _sem_wait = max(0.1, min(2.0, timeout_limit)) if isinstance(timeout_limit, (int, float)) and not isinstance(timeout_limit, bool) and timeout_limit > 0 else 1.0\n"
            "            _acquired = _eng_sem.acquire(timeout=_sem_wait)\n"
            "            if not _acquired:\n"
            "                raise Timeout('Engine concurrency slot timed out')\n"
            "            try:\n"
            "                _now_t = _sxng_time.monotonic()\n"
            "                with _ENGINE_SEM_LOCK:\n"
            "                    _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
            "                    _ENGINE_LAST_REQ[self.engine.name] = _now_t\n"
            "                if (_now_t - _prev_t) < 0.12:\n"
            "                    _sxng_time.sleep(_sxng_random.uniform(0.08, 0.16))\n"
            "                search_results = self._search_basic(query, params)\n"
            "            finally:\n"
            "                _eng_sem.release()\n"
        )
        if old_basic_call in content:
            content = content.replace(old_basic_call, new_basic_call, 1)

    old_combined = (
        "        except (\n"
        "            SearxEngineCaptchaException,\n"
        "            SearxEngineTooManyRequestsException,\n"
        "            SearxEngineAccessDeniedException,\n"
        "        ) as e:\n"
        "            self.handle_exception(result_container, e, suspend=True)\n"
        "            self.logger.debug(e.message)"
    )
    new_split = (
        "        except SearxEngineCaptchaException as e:\n"
        "            retry_after = _parse_retry_after_header(getattr(e, 'response', None))\n"
        "            if retry_after is not None:\n"
        "                e.suspended_time = retry_after if e.suspended_time is None else max(e.suspended_time, retry_after)\n"
        "            self.handle_exception(result_container, e, suspend=True)\n"
        '            self.logger.warning("CAPTCHA %s suspended for %ss: %s", self.engine.name, e.suspended_time, e.message)\n'
        "        except SearxEngineTooManyRequestsException as e:\n"
        "            retry_after = _parse_retry_after_header(getattr(e, 'response', None))\n"
        "            if retry_after is not None:\n"
        "                e.suspended_time = retry_after if e.suspended_time is None else max(e.suspended_time, retry_after)\n"
        "            self.handle_exception(result_container, e, suspend=True)\n"
        "            self.logger.debug(e.message)\n"
        "        except SearxEngineAccessDeniedException as e:\n"
        "            self.handle_exception(result_container, e, suspend=True)\n"
        "            self.logger.debug(e.message)"
    )
    tuple_block = (
        "        except (\n"
        "            SearxEngineTooManyRequestsException,\n"
        "            SearxEngineAccessDeniedException,\n"
        "        ) as e:\n"
        "            self.handle_exception(result_container, e, suspend=True)\n"
        "            self.logger.debug(e.message)"
    )
    split_block = (
        "        except SearxEngineTooManyRequestsException as e:\n"
        "            retry_after = _parse_retry_after_header(getattr(e, 'response', None))\n"
        "            if retry_after is not None:\n"
        "                e.suspended_time = retry_after if e.suspended_time is None else max(e.suspended_time, retry_after)\n"
        "            self.handle_exception(result_container, e, suspend=True)\n"
        "            self.logger.debug(e.message)\n"
        "        except SearxEngineAccessDeniedException as e:\n"
        "            self.handle_exception(result_container, e, suspend=True)\n"
        "            self.logger.debug(e.message)"
    )
    # Only reference the helper from the handlers when it is actually defined.
    if helper_present:
        if old_combined in content:
            content = content.replace(old_combined, new_split, 1)
        elif tuple_block in content:
            content = content.replace(tuple_block, split_block, 1)
        else:
            # Regex fallback for slight whitespace or formatting variations
            pattern = re.compile(
                r"([ \t]*)except\s*\(\s*SearxEngineCaptchaException\s*,\s*SearxEngineTooManyRequestsException\s*,\s*SearxEngineAccessDeniedException\s*\)\s*as\s*e:\s*\n"
                r"[ \t]*self\.handle_exception\([^)]+\)\s*\n"
                r"[ \t]*self\.logger\.debug\(e\.message\)"
            )
            if pattern.search(content):
                content = pattern.sub(new_split, content, count=1)

    # Upgrade 429 & 403 handlers on real OnlineProcessor to use jittered Retry-After & progressive 429 suspension
    # Upgrade existing online_captcha v1 installations cleanly
    if "_progressive_429_suspend" in content:
        content = content.replace(
            "def _progressive_429_suspend(configured: int | None, continuous_errors: int) -> int:\n"
            "    base = int(configured) if configured is not None else 600\n"
            "    if continuous_errors <= 0:\n",
            "def _progressive_429_suspend(configured: int | None, continuous_errors: int) -> int:\n"
            "    base = int(configured) if configured is not None else 600\n"
            "    if base <= 0:\n"
            "        return 0\n"
            "    if continuous_errors <= 0:\n",
            1,
        )
        content = content.replace(
            "            _eng_sem = _get_engine_semaphore(self.engine.name)\n"
            "            _acquired = _eng_sem.acquire(timeout=max(0.1, min(2.0, timeout_limit)))\n"
            "            try:\n"
            "                if _acquired:\n"
            "                    _now_t = _sxng_time.monotonic()\n"
            "                    with _ENGINE_SEM_LOCK:\n"
            "                        _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
            "                        _ENGINE_LAST_REQ[self.engine.name] = _now_t\n"
            "                    if (_now_t - _prev_t) < 0.12:\n"
            "                        _sxng_time.sleep(_sxng_random.uniform(0.08, 0.16))\n"
            "                search_results = self._search_basic(query, params)\n"
            "            finally:\n"
            "                if _acquired:\n"
            "                    _eng_sem.release()\n",
            "            _eng_sem = _get_engine_semaphore(self.engine.name)\n"
            "            _sem_wait = max(0.1, min(2.0, timeout_limit)) if isinstance(timeout_limit, (int, float)) and not isinstance(timeout_limit, bool) and timeout_limit > 0 else 1.0\n"
            "            _acquired = _eng_sem.acquire(timeout=_sem_wait)\n"
            "            if not _acquired:\n"
            "                raise Timeout('Engine concurrency slot timed out')\n"
            "            try:\n"
            "                _now_t = _sxng_time.monotonic()\n"
            "                with _ENGINE_SEM_LOCK:\n"
            "                    _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
            "                    _ENGINE_LAST_REQ[self.engine.name] = _now_t\n"
            "                if (_now_t - _prev_t) < 0.12:\n"
            "                    _sxng_time.sleep(_sxng_random.uniform(0.08, 0.16))\n"
            "                search_results = self._search_basic(query, params)\n"
            "            finally:\n"
            "                _eng_sem.release()\n",
            1,
        )
        if "with self.suspended_status.lock:\n" not in content:
            content = content.replace(
                "                _cont = getattr(self.suspended_status, 'continuous_errors', 0)\n",
                "                with self.suspended_status.lock:\n"
                "                    _cont = getattr(self.suspended_status, 'continuous_errors', 0)\n",
                1,
            )
        old_429_handler = (
            "        except SearxEngineTooManyRequestsException as e:\n"
            "            retry_after = _parse_retry_after_header(getattr(e, 'response', None))\n"
            "            if retry_after is not None:\n"
            "                e.suspended_time = retry_after if e.suspended_time is None else max(e.suspended_time, retry_after)\n"
            "            self.handle_exception(result_container, e, suspend=True)\n"
            "            self.logger.debug(e.message)\n"
        )
        new_429_handler = (
            "        except SearxEngineTooManyRequestsException as e:\n"
            "            retry_after = _parse_retry_after_header(getattr(e, 'response', None))\n"
            "            if retry_after is not None:\n"
            "                _jit = _jitter_suspend_seconds(retry_after)\n"
            "                e.suspended_time = _jit if e.suspended_time is None else max(e.suspended_time, _jit)\n"
            "            else:\n"
            "                with self.suspended_status.lock:\n"
            "                    _cont = getattr(self.suspended_status, 'continuous_errors', 0)\n"
            "                e.suspended_time = _progressive_429_suspend(e.suspended_time, _cont)\n"
            "            self.handle_exception(result_container, e, suspend=True)\n"
            "            self.logger.warning('429 %s suspended for %ss: %s', self.engine.name, e.suspended_time, e.message)\n"
        )
        if old_429_handler in content:
            content = content.replace(old_429_handler, new_429_handler, 1)

        old_403_handler = (
            "        except SearxEngineAccessDeniedException as e:\n"
            "            self.handle_exception(result_container, e, suspend=True)\n"
            "            self.logger.debug(e.message)\n"
        )
        new_403_handler = (
            "        except SearxEngineAccessDeniedException as e:\n"
            "            retry_after = _parse_retry_after_header(getattr(e, 'response', None))\n"
            "            if retry_after is not None:\n"
            "                _jit = _jitter_suspend_seconds(retry_after)\n"
            "                e.suspended_time = _jit if e.suspended_time is None else max(e.suspended_time, _jit)\n"
            "            self.handle_exception(result_container, e, suspend=True)\n"
            "            self.logger.debug(e.message)\n"
        )
        if old_403_handler in content:
            content = content.replace(old_403_handler, new_403_handler, 1)
        # Upgrade previously installed min(..., _jit) caps so Retry-After never shortens CAPTCHA/403/429 cooldowns
        content = content.replace(
            "e.suspended_time = _jit if e.suspended_time is None else min(e.suspended_time, _jit)",
            "e.suspended_time = _jit if e.suspended_time is None else max(e.suspended_time, _jit)",
        )

    # Adaptive per-engine pacing (v2): env-tunable concurrency and a gap that grows on
    # rate-limit / anti-bot responses and slowly decays after successful requests.
    if "class OnlineProcessor" in content and "_get_engine_gap" not in content and "_ENGINE_SEMAPHORES" in content:
        old_helpers = (
            "import random as _sxng_random\n"
            "import threading as _sxng_threading\n"
            "import time as _sxng_time\n"
            "\n"
            "_ENGINE_SEMAPHORES: dict[str, _sxng_threading.BoundedSemaphore] = {}\n"
            "_ENGINE_SEM_LOCK = _sxng_threading.Lock()\n"
            "_ENGINE_LAST_REQ: dict[str, float] = {}\n"
            "\n"
            "\n"
            "def _get_engine_semaphore(engine_name: str) -> _sxng_threading.BoundedSemaphore:\n"
            "    with _ENGINE_SEM_LOCK:\n"
            "        sem = _ENGINE_SEMAPHORES.get(engine_name)\n"
            "        if sem is None:\n"
            "            sem = _sxng_threading.BoundedSemaphore(2)\n"
            "            _ENGINE_SEMAPHORES[engine_name] = sem\n"
            "        return sem\n"
        )
        new_helpers = (
            "import os as _sxng_os\n"
            "import random as _sxng_random\n"
            "import threading as _sxng_threading\n"
            "import time as _sxng_time\n"
            "\n"
            "_ENGINE_SEMAPHORES: dict[str, _sxng_threading.BoundedSemaphore] = {}\n"
            "_ENGINE_SEM_LOCK = _sxng_threading.Lock()\n"
            "_ENGINE_LAST_REQ: dict[str, float] = {}\n"
            "_ENGINE_MIN_GAP: dict[str, float] = {}\n"
            "_ENGINE_GAP_LOCK = _sxng_threading.Lock()\n"
            "\n"
            "\n"
            "def _engine_env_float(name: str, default: float, minimum: float, maximum: float) -> float:\n"
            "    try:\n"
            "        raw = _sxng_os.environ.get(name, '')\n"
            "        if raw is None or str(raw).strip() == '':\n"
            "            return default\n"
            "        v = float(str(raw).strip())\n"
            "        if v != v:\n"
            "            return default\n"
            "        return max(minimum, min(maximum, v))\n"
            "    except Exception:\n"
            "        return default\n"
            "\n"
            "\n"
            "_ENGINE_BASE_GAP = _engine_env_float('SEARXNG_ENGINE_MIN_GAP_MS', 120.0, 0.0, 10000.0) / 1000.0\n"
            "_ENGINE_MAX_GAP = _engine_env_float('SEARXNG_ENGINE_MAX_GAP_MS', 2500.0, 0.0, 30000.0) / 1000.0\n"
            "if _ENGINE_MAX_GAP < _ENGINE_BASE_GAP:\n"
            "    _ENGINE_MAX_GAP = _ENGINE_BASE_GAP\n"
            "\n"
            "\n"
            "def _get_engine_semaphore(engine_name: str) -> _sxng_threading.BoundedSemaphore:\n"
            "    with _ENGINE_SEM_LOCK:\n"
            "        sem = _ENGINE_SEMAPHORES.get(engine_name)\n"
            "        if sem is None:\n"
            "            try:\n"
            "                conc = int(float(_sxng_os.environ.get('SEARXNG_ENGINE_CONCURRENCY', '2')))\n"
            "            except Exception:\n"
            "                conc = 2\n"
            "            sem = _sxng_threading.BoundedSemaphore(max(1, min(8, conc)))\n"
            "            _ENGINE_SEMAPHORES[engine_name] = sem\n"
            "        return sem\n"
            "\n"
            "\n"
            "def _get_engine_gap(engine_name: str) -> float:\n"
            "    with _ENGINE_GAP_LOCK:\n"
            "        return _ENGINE_MIN_GAP.get(engine_name, _ENGINE_BASE_GAP)\n"
            "\n"
            "\n"
            "def _bump_engine_gap(engine_name: str) -> float:\n"
            "    with _ENGINE_GAP_LOCK:\n"
            "        cur = _ENGINE_MIN_GAP.get(engine_name, _ENGINE_BASE_GAP)\n"
            "        nxt = min(_ENGINE_MAX_GAP, max(_ENGINE_BASE_GAP, cur * 2.0 if cur > 0 else _ENGINE_BASE_GAP))\n"
            "        _ENGINE_MIN_GAP[engine_name] = nxt\n"
            "        return nxt\n"
            "\n"
            "\n"
            "def _decay_engine_gap(engine_name: str) -> float:\n"
            "    with _ENGINE_GAP_LOCK:\n"
            "        cur = _ENGINE_MIN_GAP.get(engine_name)\n"
            "        if cur is None:\n"
            "            return _ENGINE_BASE_GAP\n"
            "        nxt = max(_ENGINE_BASE_GAP, cur * 0.85)\n"
            "        _ENGINE_MIN_GAP[engine_name] = nxt\n"
            "        return nxt\n"
        )
        if old_helpers in content:
            content = content.replace(old_helpers, new_helpers, 1)
        old_pacing = (
            "                _now_t = _sxng_time.monotonic()\n"
            "                with _ENGINE_SEM_LOCK:\n"
            "                    _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
            "                    _ENGINE_LAST_REQ[self.engine.name] = _now_t\n"
            "                if (_now_t - _prev_t) < 0.12:\n"
            "                    _sxng_time.sleep(_sxng_random.uniform(0.08, 0.16))\n"
            "                search_results = self._search_basic(query, params)\n"
            "            finally:\n"
            "                _eng_sem.release()\n"
        )
        new_pacing = (
            "                _now_t = _sxng_time.monotonic()\n"
            "                with _ENGINE_SEM_LOCK:\n"
            "                    _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
            "                    _ENGINE_LAST_REQ[self.engine.name] = _now_t\n"
            "                _gap_s = _get_engine_gap(self.engine.name)\n"
            "                _since = _now_t - _prev_t\n"
            "                if _since < _gap_s:\n"
            "                    _sxng_time.sleep(max(0.0, _gap_s - _since) + _sxng_random.uniform(0.02, 0.12))\n"
            "                try:\n"
            "                    search_results = self._search_basic(query, params)\n"
            "                except (SearxEngineTooManyRequestsException, SearxEngineCaptchaException, SearxEngineAccessDeniedException):\n"
            "                    _bump_engine_gap(self.engine.name)\n"
            "                    raise\n"
            "                _decay_engine_gap(self.engine.name)\n"
            "            finally:\n"
            "                _eng_sem.release()\n"
        )
        if old_pacing in content:
            content = content.replace(old_pacing, new_pacing, 1)

    if (
        "class _LocalConcurrencyTimeout(Exception):" not in content
        and "def _bump_engine_gap(engine_name: str)" in content
    ):
        _old_bump = (
            "def _bump_engine_gap(engine_name: str) -> float:\n"
            "    with _ENGINE_GAP_LOCK:\n"
            "        cur = _ENGINE_MIN_GAP.get(engine_name, _ENGINE_BASE_GAP)\n"
            "        nxt = min(_ENGINE_MAX_GAP, max(_ENGINE_BASE_GAP, cur * 2.0 if cur > 0 else _ENGINE_BASE_GAP))\n"
            "        _ENGINE_MIN_GAP[engine_name] = nxt\n"
            "        return nxt\n"
        )
        _new_bump = (
            "class _LocalConcurrencyTimeout(Exception):\n"
            "    pass\n"
            "\n"
            "\n"
            "def _bump_engine_gap(engine_name: str) -> float:\n"
            "    with _ENGINE_GAP_LOCK:\n"
            "        cur = _ENGINE_MIN_GAP.get(engine_name, _ENGINE_BASE_GAP)\n"
            "        _seed = cur * 2.0 if cur > 0 else min(_ENGINE_MAX_GAP, max(_ENGINE_BASE_GAP, 0.12))\n"
            "        nxt = min(_ENGINE_MAX_GAP, max(_ENGINE_BASE_GAP, _seed))\n"
            "        _ENGINE_MIN_GAP[engine_name] = nxt\n"
            "        return nxt\n"
        )
        if _old_bump in content:
            content = content.replace(_old_bump, _new_bump, 1)
        _old_slot_raise = (
            "            if not _acquired:\n                raise Timeout('Engine concurrency slot timed out')\n"
        )
        _new_slot_raise = "            if not _acquired:\n                raise _LocalConcurrencyTimeout('Engine concurrency slot timed out')\n"
        if _old_slot_raise in content:
            content = content.replace(_old_slot_raise, _new_slot_raise, 1)
        _old_slot_exc = "        except SearxEngineTooManyRequestsException as e:\n"
        _new_slot_exc = (
            "        except _LocalConcurrencyTimeout as e:\n"
            "            self.handle_exception(result_container, e, suspend=False)\n"
            "            self.logger.debug('Local concurrency slot timed out for %s', self.engine.name)\n"
            "        except SearxEngineTooManyRequestsException as e:\n"
        )
        if "except _LocalConcurrencyTimeout" not in content and _old_slot_exc in content:
            content = content.replace(_old_slot_exc, _new_slot_exc, 1)
        _old_resv = (
            "                _now_t = _sxng_time.monotonic()\n"
            "                with _ENGINE_SEM_LOCK:\n"
            "                    _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
            "                    _ENGINE_LAST_REQ[self.engine.name] = _now_t\n"
            "                _gap_s = _get_engine_gap(self.engine.name)\n"
            "                _since = _now_t - _prev_t\n"
            "                if _since < _gap_s:\n"
            "                    _sxng_time.sleep(max(0.0, _gap_s - _since) + _sxng_random.uniform(0.02, 0.12))\n"
        )
        _new_resv = (
            "                _gap_s = _get_engine_gap(self.engine.name)\n"
            "                with _ENGINE_SEM_LOCK:\n"
            "                    _now_t = _sxng_time.monotonic()\n"
            "                    _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
            "                    _target_t = max(_now_t, _prev_t + _gap_s)\n"
            "                    _ENGINE_LAST_REQ[self.engine.name] = _target_t\n"
            "                _sleep_s = _target_t - _now_t\n"
            "                if _sleep_s > 0.0:\n"
            "                    _max_sl = max(0.0, (timeout_limit - 0.5)) if isinstance(timeout_limit, (int, float)) and not isinstance(timeout_limit, bool) else _sleep_s\n"
            "                    _eff_sl = min(_sleep_s + _sxng_random.uniform(0.01, 0.06), _max_sl)\n"
            "                    if _eff_sl > 0.0:\n"
            "                        _sxng_time.sleep(_eff_sl)\n"
        )
        if _old_resv in content:
            content = content.replace(_old_resv, _new_resv, 1)

    if (
        "class OnlineProcessor" in content
        and "_sxng_timeit" not in content
        and "import time as _sxng_time\n" in content
    ):
        content = content.replace(
            "import time as _sxng_time\n",
            "import time as _sxng_time\nimport timeit as _sxng_timeit\n",
            1,
        )

    # Upgrade prior pacing block (slept while holding semaphore and drifted _ENGINE_LAST_REQ)
    # to shared-deadline reservation performed BEFORE acquiring _eng_sem.
    _old_sem_sleep_block = (
        "            _eng_sem = _get_engine_semaphore(self.engine.name)\n"
        "            _sem_wait = max(0.1, min(2.0, timeout_limit)) if isinstance(timeout_limit, (int, float)) and not isinstance(timeout_limit, bool) and timeout_limit > 0 else 1.0\n"
        "            _acquired = _eng_sem.acquire(timeout=_sem_wait)\n"
        "            if not _acquired:\n"
        "                raise _LocalConcurrencyTimeout('Engine concurrency slot timed out')\n"
        "            try:\n"
        "                _gap_s = _get_engine_gap(self.engine.name)\n"
        "                with _ENGINE_SEM_LOCK:\n"
        "                    _now_t = _sxng_time.monotonic()\n"
        "                    _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
        "                    _target_t = max(_now_t, _prev_t + _gap_s)\n"
        "                    _ENGINE_LAST_REQ[self.engine.name] = _target_t\n"
        "                _sleep_s = _target_t - _now_t\n"
        "                if _sleep_s > 0.0:\n"
        "                    _max_sl = max(0.0, (timeout_limit - 0.5)) if isinstance(timeout_limit, (int, float)) and not isinstance(timeout_limit, bool) else _sleep_s\n"
        "                    _eff_sl = min(_sleep_s + _sxng_random.uniform(0.01, 0.06), _max_sl)\n"
        "                    if _eff_sl > 0.0:\n"
        "                        _sxng_time.sleep(_eff_sl)\n"
        "                try:\n"
        "                    search_results = self._search_basic(query, params)\n"
        "                except (SearxEngineTooManyRequestsException, SearxEngineCaptchaException, SearxEngineAccessDeniedException):\n"
        "                    _bump_engine_gap(self.engine.name)\n"
        "                    raise\n"
        "                _decay_engine_gap(self.engine.name)\n"
        "            finally:\n"
        "                _eng_sem.release()\n"
    )
    _new_sem_sleep_block = (
        "            _gap_s = _get_engine_gap(self.engine.name)\n"
        "            with _ENGINE_SEM_LOCK:\n"
        "                _now_t = _sxng_time.monotonic()\n"
        "                _prev_t = _ENGINE_LAST_REQ.get(self.engine.name, 0.0)\n"
        "                _target_t = max(_now_t, _prev_t + _gap_s)\n"
        "                _sleep_s = _target_t - _now_t\n"
        "                if isinstance(timeout_limit, (int, float)) and not isinstance(timeout_limit, bool) and timeout_limit > 0:\n"
        "                    _elapsed = max(0.0, _sxng_timeit.default_timer() - start_time) if isinstance(start_time, (int, float)) and not isinstance(start_time, bool) else 0.0\n"
        "                    _max_sl = max(0.0, timeout_limit - _elapsed - 0.5)\n"
        "                else:\n"
        "                    _max_sl = _sleep_s\n"
        "                _eff_sl = min(_sleep_s, _max_sl)\n"
        "                _ENGINE_LAST_REQ[self.engine.name] = max(_prev_t, _now_t + _eff_sl)\n"
        "            if _eff_sl > 0.0:\n"
        "                _sxng_time.sleep(_eff_sl)\n"
        "            _eng_sem = _get_engine_semaphore(self.engine.name)\n"
        "            if isinstance(timeout_limit, (int, float)) and not isinstance(timeout_limit, bool) and timeout_limit > 0:\n"
        "                _elapsed_sem = max(0.0, _sxng_timeit.default_timer() - start_time) if isinstance(start_time, (int, float)) and not isinstance(start_time, bool) else 0.0\n"
        "                _sem_wait = max(0.05, min(2.0, timeout_limit - _elapsed_sem))\n"
        "            else:\n"
        "                _sem_wait = 1.0\n"
        "            _acquired = _eng_sem.acquire(timeout=_sem_wait)\n"
        "            if not _acquired:\n"
        "                raise _LocalConcurrencyTimeout('Engine concurrency slot timed out')\n"
        "            try:\n"
        "                try:\n"
        "                    search_results = self._search_basic(query, params)\n"
        "                except (SearxEngineTooManyRequestsException, SearxEngineCaptchaException, SearxEngineAccessDeniedException):\n"
        "                    _bump_engine_gap(self.engine.name)\n"
        "                    raise\n"
        "                _decay_engine_gap(self.engine.name)\n"
        "            finally:\n"
        "                _eng_sem.release()\n"
    )
    if _old_sem_sleep_block in content:
        content = content.replace(_old_sem_sleep_block, _new_sem_sleep_block, 1)
    _old_last_req_assign = "                _ENGINE_LAST_REQ[self.engine.name] = _now_t + _eff_sl\n"
    _new_last_req_assign = "                _ENGINE_LAST_REQ[self.engine.name] = max(_prev_t, _now_t + _eff_sl)\n"
    if _old_last_req_assign in content:
        content = content.replace(_old_last_req_assign, _new_last_req_assign, 1)

    if content == original:
        _basic_done = (
            helper_present
            and "def _parse_retry_after_header" in content
            and "except SearxEngineCaptchaException as e:" in content
            and "except SearxEngineTooManyRequestsException as e:" in content
            and "except SearxEngineAccessDeniedException as e:" in content
            and "min(e.suspended_time, 900)" not in content
            and (
                "class OnlineProcessor" not in content
                or (
                    "_ENGINE_LAST_REQ[self.engine.name] = max(_prev_t, _now_t + _eff_sl)" in content
                    and "_sxng_timeit.default_timer()" in content
                )
            )
        )
        return "ALREADY_APPLIED" if _basic_done else content
    return content


# --- Patch 11b: network/raise_for_httperror.py (attach response to exceptions) ---
def _attach_response_to_raises(content: str) -> tuple[str, bool]:
    """Rewrite ``raise SearxEngine*Exception(...)`` to attach the response.

    Returns the (possibly unchanged) content and whether any raise statement
    was rewritten.  Each rewritten raise becomes::

        _exc = SearxEngineFooException(<args>)
        _exc.response = resp
        raise _exc

    The ``online.py`` handler reads ``e.response`` (via ``getattr(e,
    'response', None)``) to honour the ``Retry-After`` header; without the
    response being attached that lookup always returns ``None`` and the
    Retry-After feature is a silent no-op.
    """
    pattern = re.compile(
        r"^(?P<indent>[ ]*)raise (?P<cls>SearxEngine(?:Captcha|AccessDenied|TooManyRequests)Exception)(?P<open>\()",
        re.MULTILINE,
    )
    # When the input parses as valid Python, identify enclosing functions that do NOT
    # have a `resp` parameter or local assignment so we never inject a NameError.
    no_resp_spans: list[tuple[int, int]] = []
    try:
        tree = ast.parse(content)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                all_args = [a.arg for a in (node.args.posonlyargs + node.args.args + node.args.kwonlyargs)]
                if node.args.vararg:
                    all_args.append(node.args.vararg.arg)
                if node.args.kwarg:
                    all_args.append(node.args.kwarg.arg)
                has_resp = "resp" in all_args
                if not has_resp:
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store) and sub.id == "resp":
                            has_resp = True
                            break
                if not has_resp and node.end_lineno is not None:
                    no_resp_spans.append((node.lineno, node.end_lineno))
    except SyntaxError:
        no_resp_spans = []

    def _in_no_resp_func(offset: int) -> bool:
        if not no_resp_spans:
            return False
        lineno = content.count("\n", 0, offset) + 1
        enclosing = [(end - start, start, end) for start, end in no_resp_spans if start <= lineno <= end]
        return bool(enclosing)

    out = []
    pos = 0
    changed = False
    n = len(content)
    for match in pattern.finditer(content):
        if _in_no_resp_func(match.start()):
            continue
        # Find the matching close paren while ignoring parens inside string literals and comments.
        depth = 1
        i = match.end("open")
        while i < n and depth:
            ch = content[i]
            if ch == "#":
                while i < n and content[i] != "\n":
                    i += 1
                continue
            if ch in ("'", '"'):
                quote = content[i : i + 3] if content[i : i + 3] in ("'''", '"""') else ch
                i += len(quote)
                while i < n:
                    if content[i] == "\\":
                        i += 2
                        continue
                    if len(quote) == 1 and content[i] == "\n":
                        i += 1
                        break
                    if content[i : i + len(quote)] == quote:
                        i += len(quote)
                        break
                    i += 1
                continue
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        if depth:
            continue  # unbalanced; leave this raise untouched
        args = content[match.end("open") : i - 1]
        indent = match.group("indent")
        cls = match.group("cls")
        out.append(content[pos : match.start()])
        out.append(f"{indent}_exc = {cls}({args})\n{indent}_exc.response = resp\n{indent}raise _exc")
        pos = i
        changed = True
    out.append(content[pos:])
    return "".join(out), changed


def patch_raise_for_httperror(content, path):
    """Attach the response to engine exceptions raised with a response in hand
    and detect generic anti-bot challenge pages (reCAPTCHA/hCaptcha/Turnstile/
    Cloudflare/DataDome/PerimeterX/Google sorry) on any HTTP status.

    Without the attach, ``SearxEngine*Exception`` instances never carry a
    ``response`` attribute, so the Retry-After handling in
    ``search/processors/online.py`` can never fire.
    """
    original = content
    if "_exc.response = resp" not in content:
        content, _ = _attach_response_to_raises(content)

    if "raise_for_block_page" not in content:
        block_code = (
            "# --- SXNG Generic Anti-Bot Block Page Detection ---\n"
            "_BLOCK_PAGE_MARKERS = (\n"
            "    'Our systems have detected unusual traffic',\n"
            "    '<title>Just a moment...</title>',\n"
            "    '<title>Just a moment…</title>',\n"
            "    'Attention Required! | Cloudflare',\n"
            "    'captcha-delivery.com',\n"
            "    'px-captcha',\n"
            "    'challenges.cloudflare.com/turnstile',\n"
            "    'cf-turnstile',\n"
            "    'h-captcha',\n"
            "    'Please verify you are a human',\n"
            "    'Verify you are human',\n"
            "    'Enable JavaScript and cookies to continue',\n"
            "    'Access to this page has been denied',\n"
            ")\n"
            "\n"
            "\n"
            'def is_anti_bot_block_page(resp: "SXNG_Response") -> str | None:\n'
            '    """Return the matched marker when *resp* is an anti-bot challenge/block page."""\n'
            "    try:\n"
            "        headers = getattr(resp, 'headers', None) or {}\n"
            "        ctype = (headers.get('content-type') or headers.get('Content-Type') or '').lower()\n"
            "        if ctype and 'html' not in ctype:\n"
            "            return None\n"
            "        text = resp.text or ''\n"
            "        if not text or len(text) > 60000:\n"
            "            return None\n"
            "        status = int(getattr(resp, 'status_code', 0) or 0)\n"
            "        if status < 400:\n"
            "            # Only treat a successful response as a challenge page when it looks like a\n"
            "            # small interstitial (few links) rather than a real search-result page.\n"
            "            if len(text) > 25000 or text.count('<a ') > 4:\n"
            "                return None\n"
            "        for marker in _BLOCK_PAGE_MARKERS:\n"
            "            if marker in text:\n"
            "                return marker\n"
            "    except Exception:\n"
            "        pass\n"
            "    return None\n"
            "\n"
            "\n"
            'def raise_for_block_page(resp: "SXNG_Response") -> None:\n'
            "    marker = is_anti_bot_block_page(resp)\n"
            "    if marker is None:\n"
            "        return\n"
            "    _exc = SearxEngineCaptchaException(message='Anti-bot challenge page: ' + marker[:60])\n"
            "    _exc.response = resp\n"
            "    raise _exc\n"
        )
        anchor = 'def raise_for_httperror(resp: "SXNG_Response") -> None:\n'
        if anchor in content:
            content = content.replace(anchor, block_code + "\n\n" + anchor, 1)
            call_anchor = "    if resp.status_code and resp.status_code >= 400:\n"
            if call_anchor in content and "    raise_for_block_page(resp)\n" not in content:
                content = content.replace(call_anchor, "    raise_for_block_page(resp)\n" + call_anchor, 1)

    if "_INTERSTITIAL_200_SIGNATURES" not in content and "def is_anti_bot_block_page" in content:
        _old_200 = (
            "        if status < 400:\n"
            "            # Only treat a successful response as a challenge page when it looks like a\n"
            "            # small interstitial (few links) rather than a real search-result page.\n"
            "            if len(text) > 25000 or text.count('<a ') > 4:\n"
            "                return None\n"
            "        for marker in _BLOCK_PAGE_MARKERS:\n"
            "            if marker in text:\n"
            "                return marker\n"
        )
        _new_200 = (
            "        if status < 400:\n"
            "            if len(text) > 25000 or text.count('<a ') > 4:\n"
            "                return None\n"
            "            for sig_pair in _INTERSTITIAL_200_SIGNATURES:\n"
            "                if all(part in text for part in sig_pair):\n"
            "                    return sig_pair[0]\n"
            "            return None\n"
            "        for marker in _BLOCK_PAGE_MARKERS:\n"
            "            if marker in text:\n"
            "                return marker\n"
        )
        _sig_def = (
            "_INTERSTITIAL_200_SIGNATURES = (\n"
            "    ('<title>Just a moment...</title>', '/cdn-cgi/challenge-platform/'),\n"
            "    ('<title>Just a moment…</title>', '/cdn-cgi/challenge-platform/'),\n"
            "    ('Our systems have detected unusual traffic', '/sorry/'),\n"
            "    ('Attention Required! | Cloudflare',),\n"
            ")\n\n\n"
        )
        if _old_200 in content:
            content = content.replace(
                'def is_anti_bot_block_page(resp: "SXNG_Response") -> str | None:\n',
                _sig_def + 'def is_anti_bot_block_page(resp: "SXNG_Response") -> str | None:\n',
                1,
            )
            content = content.replace(_old_200, _new_200, 1)

    # Upgrade v2: detect reCAPTCHA on 403/429/503, scan text[:65536] on HTTP>=400, expand conservative markers
    v2_marker = "# --- SXNG Anti-Bot Block Page Detection v2 ---"
    if v2_marker not in content:
        content = content.replace(
            "# --- SXNG Generic Anti-Bot Block Page Detection ---",
            v2_marker,
            1,
        )
        old_recaptcha = (
            'def raise_for_recaptcha(resp: "SXNG_Response"):\n'
            "    if resp.status_code == 503 and '\"https://www.google.com/recaptcha/' in resp.text:\n"
        )
        new_recaptcha = (
            'def raise_for_recaptcha(resp: "SXNG_Response"):\n'
            "    _rtxt = resp.text or ''\n"
            "    if resp.status_code in (403, 429, 503) and (\n"
            "        '\"https://www.google.com/recaptcha/' in _rtxt\n"
            "        or '\"https://www.recaptcha.net/recaptcha/' in _rtxt\n"
            "        or 'recaptcha/api.js' in _rtxt\n"
            "        or 'class=\"g-recaptcha\"' in _rtxt\n"
            "        or \"class='g-recaptcha'\" in _rtxt\n"
            "    ):\n"
        )
        if old_recaptcha in content:
            content = content.replace(old_recaptcha, new_recaptcha, 1)

        old_markers_tail = "    'Access to this page has been denied',\n)"
        new_markers_tail = (
            "    'Access to this page has been denied',\n"
            "    'id=\"challenge-form\"',\n"
            "    'automated queries',\n"
            "    'are you a robot',\n"
            "    'verify you are not a robot',\n"
            "    'recaptcha/api.js',\n"
            "    'www.recaptcha.net/recaptcha/',\n"
            ")"
        )
        if old_markers_tail in content and "'id=\"challenge-form\"'" not in content:
            content = content.replace(old_markers_tail, new_markers_tail, 1)

        old_sig_tail = "    ('Attention Required! | Cloudflare',),\n)"
        new_sig_tail = (
            "    ('Attention Required! | Cloudflare',),\n"
            "    ('<form id=\"challenge-form\"', 'anomaly'),\n"
            "    (\"id='challenge-form'\", 'anomaly'),\n"
            "    ('automated queries', 'captcha'),\n"
            "    ('recaptcha/api.js', 'g-recaptcha'),\n"
            ")"
        )
        if old_sig_tail in content and "('<form id=\"challenge-form\"', 'anomaly')" not in content:
            content = content.replace(old_sig_tail, new_sig_tail, 1)

        old_size_guard = (
            "        text = resp.text or ''\n"
            "        if not text or len(text) > 60000:\n"
            "            return None\n"
            "        status = int(getattr(resp, 'status_code', 0) or 0)\n"
        )
        new_size_guard = (
            "        text = resp.text or ''\n"
            "        if not text:\n"
            "            return None\n"
            "        status = int(getattr(resp, 'status_code', 0) or 0)\n"
            "        if status >= 400:\n"
            "            text = text[:65536]\n"
        )
        if old_size_guard in content:
            content = content.replace(old_size_guard, new_size_guard, 1)

    return "ALREADY_APPLIED" if content == original else content


# --- Patch 12: settings.yml / settings_defaults.py (reduce suspended_times) ---
def patch_settings_yml(content, path):
    rules = (
        ("SearxEngineCaptcha", "900"),
        ("SearxEngineAccessDenied", "900"),
        ("SearxEngineTooManyRequests", "600"),
        ("cf_SearxEngineCaptcha", "3600"),
        ("cf_SearxEngineAccessDenied", "1800"),
        ("recaptcha_SearxEngineCaptcha", "3600"),
    )
    if all(re.search(rf"(?m)^[ \t]*{re.escape(key)}:\s*{val}\b", content) for key, val in rules):
        return "ALREADY_APPLIED"
    patched = content
    for key, val in rules:
        patched = re.sub(rf"(?m)^([ \t]*){re.escape(key)}:\s*\d+", rf"\g<1>{key}: {val}", patched)
    if patched == content:
        return "ALREADY_APPLIED"
    return patched


def patch_config_settings_yml_json_lite_format(content, path):
    """Ensure an existing user config/settings.yml permits the json_lite output format."""
    lines = content.splitlines(keepends=True)
    in_search = False
    found_formats = False
    for idx, line in enumerate(lines):
        if re.match(r"^search[ \t]*:(?:[ \t]*(?:#[^\r\n]*)?)?$", line):
            in_search = True
            continue
        if in_search and re.match(r"^(?!#)\S", line):
            in_search = False
        if not in_search:
            continue
        match = re.match(r"^([ \t]+)(formats[ \t]*:[ \t]*)(.*?)(\r?\n?)$", line)
        if not match:
            continue
        found_formats = True
        fmt_indent, fmt_key, rest, nl = match.groups()
        prefix = fmt_indent + fmt_key
        nl = nl or "\n"
        h_idx = _find_unquoted_hash(rest, is_yaml=True)
        rest_code = (rest[:h_idx] if h_idx != -1 else rest).rstrip()
        if re.search(r"\bjson_lite\b", rest_code):
            return "ALREADY_APPLIED"
        if rest_code.startswith("["):
            inline_raw = rest.rstrip()
            h_pos = _find_unquoted_hash(inline_raw, is_yaml=True)
            inline = inline_raw[:h_pos].rstrip() if h_pos != -1 else inline_raw
            if not inline.endswith("]"):
                logger.warning("Malformed inline search.formats list in %s; cannot safely insert json_lite.", path)
                return content
            inner = inline[1:-1].strip()
            suffix = inline_raw[len(inline) :]
            if not inner:
                return "".join(lines[:idx]) + f"{prefix}[json_lite]{suffix}{nl}" + "".join(lines[idx + 1 :])
            sep = " " if inner.endswith(",") else ", "
            return "".join(lines[:idx]) + f"{prefix}[{inner}{sep}json_lite]{suffix}{nl}" + "".join(lines[idx + 1 :])
        if rest_code:
            logger.warning("Unexpected scalar search.formats value in %s; cannot safely insert json_lite.", path)
            return content
        fmt_col = len(fmt_indent.expandtabs(8))
        item_indent = fmt_indent + "  "
        item_col: int | None = None
        insert_at = idx + 1
        while insert_at < len(lines):
            cand = lines[insert_at]
            if not cand.strip() or cand.lstrip(" \t").startswith("#"):
                insert_at += 1
                continue
            cand_m = re.match(r"^([ \t]*)-(?:[ \t]+|$)(.*)$", cand)
            if cand_m:
                cand_col = len(cand_m.group(1).expandtabs(8))
                if (item_col is None and cand_col >= fmt_col) or (item_col is not None and cand_col == item_col):
                    item_col = cand_col
                    item_indent = cand_m.group(1)
                    c_rest = cand_m.group(2)
                    c_hash = _find_unquoted_hash(c_rest, is_yaml=True)
                    c_code = c_rest[:c_hash] if c_hash != -1 else c_rest
                    if re.search(r"\bjson_lite\b", c_code):
                        return "ALREADY_APPLIED"
                    insert_at += 1
                    continue
            break
        while insert_at > idx + 1 and (
            not lines[insert_at - 1].strip() or lines[insert_at - 1].lstrip(" \t").startswith("#")
        ):
            insert_at -= 1
        prefix = "".join(lines[:insert_at])
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += nl
        return prefix + f"{item_indent}- json_lite{nl}" + "".join(lines[insert_at:])
    if not found_formats:
        logger.debug("search.formats not configured in %s; inherits defaults including json_lite.", path)
    return "ALREADY_APPLIED"


def patch_config_settings_yml(content, path):
    suspend_rules = (
        ("SearxEngineCaptcha", ("86400", "3600"), "900"),
        ("SearxEngineAccessDenied", ("86400",), "900"),
        ("SearxEngineTooManyRequests", ("3600", "86400"), "600"),
        ("cf_SearxEngineCaptcha", ("1296000", "86400"), "3600"),
        ("cf_SearxEngineAccessDenied", ("86400", "1296000"), "1800"),
        ("recaptcha_SearxEngineCaptcha", ("604800", "86400"), "3600"),
    )
    patched = content
    for key, legacy_vals, target_val in suspend_rules:
        pattern = rf"(?m)^([ \t]*{re.escape(key)}:\s*)(?:{'|'.join(legacy_vals)})\b"
        patched = re.sub(pattern, rf"\g<1>{target_val}", patched)
    if patched == content:
        # Preserve user customization without raising RuntimeError in update_file
        return "ALREADY_APPLIED"
    return patched


# --- Patch 13: webapp.py (register SearXNG Next AI WebUI & /deep_search routes) ---
def patch_webapp_ai_webui(content, path):
    start_marker = "# --- GenAI Next WebUI Integration ---"
    end_marker = "# --- End GenAI Next WebUI Integration ---"
    required_anchors = (
        start_marker,
        end_marker,
        "_webui_next.register_next_webui(app, sys.modules.get(__name__))",
    )
    run_m = re.search(r"(?m)^def run\s*\(", content)
    has_def_run = run_m is not None
    start_pos = content.find(start_marker)
    end_pos = content.find(end_marker)
    already_at_run = bool(run_m is not None and 0 <= start_pos < end_pos < run_m.start())
    if all(anchor in content for anchor in required_anchors) and (not has_def_run or already_at_run):
        return "ALREADY_APPLIED"

    # Remove any previous integration block cleanly using explicit end marker first,
    # then legacy marker-less fallback stopping before adjacent blocks and def run(.
    content = _strip_repeated_blocks(
        content,
        r"(?s)\n?# --- GenAI Next WebUI Integration ---.*?\n# --- End GenAI Next WebUI Integration ---\n?",
        "\n",
    )
    content = _strip_repeated_blocks(
        content,
        r"(?s)\n+# --- GenAI Next WebUI Integration ---.*?(?=\n# --- GenAI Scrape Helpers ---|\n# --- Lightweight Runtime|\n@app\.route|\ndef run\s*\(|\Z)",
    )

    integration_code = f"""

{start_marker}
try:
    _tools_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..', '..', 'tools'))
    if os.path.isdir(_tools_dir) and _tools_dir not in sys.path:
        sys.path.insert(0, _tools_dir)
    import webui_next as _webui_next
    _webui_next.register_next_webui(app, sys.modules.get(__name__))
except Exception as _webui_exc:
    if os.environ.get('SEARXNG_API_KEY') or os.environ.get('SEARXNG_API_KEYS'):
        raise RuntimeError('SearXNG Next AI WebUI initialization failed while API key auth is configured') from _webui_exc
    logger.warning('Could not initialize SearXNG Next AI WebUI: %s', _webui_exc)
{end_marker}

"""

    count = 0
    if has_def_run:
        content, count = re.subn(
            r"(?m)^(def run\s*\()",
            lambda m: integration_code + m.group(1),
            content,
            count=1,
        )
    if count == 0:
        content, count = re.subn(
            r"(?m)^(@app\.route\(\s*['\"]/search['\"])",
            lambda m: integration_code + m.group(1),
            content,
            count=1,
        )
    if count == 0:
        raise RuntimeError(f"Patch failed for {path}: Could not find @app.route('/search') anchor to inject AI WebUI.")
    return content


# --- Patch 14: templates/simple/base.html (inject AI Workspace nav link & assets) ---
def patch_simple_base_ai_webui(content, path):
    required_anchors = (
        'class="link_on_top_ai"',
        "href=\"{{ url_for('index') }}ai/embed.css\"",
        "src=\"{{ url_for('index') }}ai/embed.js\"",
        "data-base-url=\"{{ url_for('index') }}\"",
    )
    if all(anchor in content for anchor in required_anchors):
        return "ALREADY_APPLIED"

    patched = content
    if 'class="link_on_top_ai"' not in patched:
        ai_nav_block = (
            "      {%- block linkto_ai_workspace -%}\n"
            '        <a href="{{ url_for(\'index\') }}ai" class="link_on_top_ai" title="AI Search &amp; Context Studio"><span>⚡ AI Workspace</span></a>\n'
            "      {%- endblock -%}\n"
        )
        if "{%- block linkto_about -%}" in patched:
            patched = patched.replace(
                "{%- block linkto_about -%}", ai_nav_block + "      {%- block linkto_about -%}", 1
            )
        elif '<nav id="links_on_top">' in patched:
            patched = patched.replace('<nav id="links_on_top">\n', '<nav id="links_on_top">\n' + ai_nav_block, 1)
    elif 'href="/ai"' in patched:
        patched = patched.replace('href="/ai"', "href=\"{{ url_for('index') }}ai\"")

    if "src=\"{{ url_for('index') }}ai/embed.js\"" not in patched:
        if 'src="/ai/embed.js"' in patched:
            patched = patched.replace('href="/ai/embed.css"', "href=\"{{ url_for('index') }}ai/embed.css\"")
            patched = patched.replace(
                '<script defer src="/ai/embed.js"></script>',
                "<script defer src=\"{{ url_for('index') }}ai/embed.js\" data-base-url=\"{{ url_for('index') }}\"></script>",
            )
        else:
            embed_tags = (
                '  <link rel="stylesheet" href="{{ url_for(\'index\') }}ai/embed.css" type="text/css">\n'
                "  <script defer src=\"{{ url_for('index') }}ai/embed.js\" data-base-url=\"{{ url_for('index') }}\"></script>\n"
            )
            if "</body>" in patched:
                patched = patched.replace("</body>", embed_tags + "</body>", 1)

    return patched


# --- Patch 15: templates/simple/index.html (inject AI Quick Actions bar on home page) ---
def patch_simple_index_ai_webui(content, path):
    required_anchors = (
        'class="sxng-ai-home-bar"',
        'class="sxng-next-badge"',
        'class="sxng-next-badge-wrap"',
        "⚡ AI Search &amp; Scrape Studio",
        "url_for('index')",
    )
    if all(anchor in content for anchor in required_anchors):
        return "ALREADY_APPLIED"

    patched = content

    # Migrate legacy patch where badge was placed directly inside .title (which overlaps with background logo)
    if '<h1>SearXNG</h1><span class="sxng-next-badge">Next · AI-First Edition</span>' in patched:
        patched = patched.replace(
            '<h1>SearXNG</h1><span class="sxng-next-badge">Next · AI-First Edition</span>',
            "<h1>SearXNG</h1>",
            1,
        )

    badge_wrap = (
        '    <div class="sxng-next-badge-wrap"><span class="sxng-next-badge">Next · AI-First Edition</span></div>\n'
    )
    if 'class="sxng-next-badge-wrap"' not in patched:
        if '<div class="title"><h1>SearXNG</h1></div>' in patched:
            patched = patched.replace(
                '<div class="title"><h1>SearXNG</h1></div>',
                '<div class="title"><h1>SearXNG</h1></div>\n' + badge_wrap.rstrip(),
                1,
            )
        elif "<h1>SearXNG</h1>" in patched:
            patched = patched.replace(
                "<h1>SearXNG</h1>",
                "<h1>SearXNG</h1>\n" + badge_wrap.rstrip(),
                1,
            )

    new_home_bar = (
        '    <div class="sxng-ai-home-bar" role="region" aria-label="AI Search Actions">\n'
        '        <button type="button" class="sxng-ai-btn sxng-ai-btn-primary" id="sxng-home-deep-btn" '
        "data-ai-url=\"{{ url_for('index') }}ai\" "
        "onclick=\"var q=document.getElementById('q');window.location.href=this.dataset.aiUrl+(q&&q.value.trim()?'?q='+encodeURIComponent(q.value.trim()):'');\">"
        "⚡ AI Search &amp; Scrape Studio</button>\n"
        '        <a href="{{ url_for(\'index\') }}ai?mode=agent" class="sxng-ai-btn">🤖 Agent &amp; MCP Hub</a>\n'
        '        <script>(function(){var p=window.location.pathname;if(!window.__AI_STUDIO_LOADED__&&/\\/index\\.html$/i.test(p)){window.location.replace(p.replace(/index\\.html$/i,"")+(window.location.search||""));}})();</script>\n'
        "    </div>"
    )

    if 'class="sxng-ai-home-bar"' in patched:
        marker_start = patched.find('<div class="sxng-ai-home-bar"')
        if marker_start != -1:
            line_start = patched.rfind("\n", 0, marker_start)
            replace_from = line_start if line_start != -1 else marker_start
            depth = 0
            scan = marker_start
            replace_to = -1
            for tag_m in re.finditer(r"<(/?)div\b[^>]*>", patched[scan:], flags=re.IGNORECASE):
                if tag_m.group(1) == "/":
                    depth -= 1
                else:
                    depth += 1
                if depth == 0:
                    replace_to = scan + tag_m.end()
                    break
            if replace_to != -1:
                patched = patched[:replace_from] + "\n" + new_home_bar + patched[replace_to:]
    elif "{% include 'simple/simple_search.html' %}" in patched:
        patched = patched.replace(
            "{% include 'simple/simple_search.html' %}",
            "{% include 'simple/simple_search.html' %}\n" + new_home_bar,
            1,
        )

    return patched


# --- Patch 16: templates/simple/results.html (inject AI Agent Toolkit Bar on search results) ---
def patch_simple_results_ai_webui(content, path):
    required_anchors = (
        'id="sxng-ai-results-bar"',
        'id="sxng-ai-deep-drawer"',
        "url_for('search')",
        "url_for('index')",
    )
    if all(anchor in content for anchor in required_anchors):
        return "ALREADY_APPLIED"

    target_div = '<div id="results" class="{{ only_template }}">'
    if target_div not in content:
        return content

    toolkit_bar = (
        '<div id="results" class="{{ only_template }}">\n'
        '  <div id="sxng-ai-results-bar" class="sxng-ai-results-bar" data-query="{{ q|e }}" role="region" aria-label="AI Agent Toolkit">\n'
        '    <div class="sxng-ai-results-bar-left">\n'
        "      <strong>🤖 AI Toolkit</strong>\n"
        '      <span id="sxng-ai-page-tokens" class="sxng-ai-token-pill">~0 tokens</span>\n'
        '      <button type="button" id="sxng-ai-inline-deep-btn" class="sxng-ai-btn sxng-ai-btn-primary">⚡ Deep Search (BM25 + 並列本文抽出)</button>\n'
        '      <button type="button" id="sxng-ai-copy-md-btn" class="sxng-ai-btn">📋 AI用Markdownをコピー</button>\n'
        '      <button type="button" id="sxng-ai-copy-prompt-btn" class="sxng-ai-btn">💬 プロンプト形式でコピー</button>\n'
        "    </div>\n"
        '    <div class="sxng-ai-results-bar-right">\n'
        '      <a href="{{ url_for(\'search\') }}?q={{ q|urlencode }}&amp;format=json_lite" target="_blank" rel="noopener" class="sxng-ai-btn">{ } json_lite</a>\n'
        '      <a href="{{ url_for(\'index\') }}ai?q={{ q|urlencode }}&amp;mode=deep" class="sxng-ai-btn">🚀 AI Studioで開く</a>\n'
        "    </div>\n"
        "  </div>\n"
        '  <div id="sxng-ai-deep-drawer" class="sxng-ai-deep-drawer" aria-live="polite"></div>'
    )
    if 'id="sxng-ai-results-bar"' in content:
        patched = content.replace(
            'href="/search?q={{ q|urlencode }}&amp;format=json_lite"',
            "href=\"{{ url_for('search') }}?q={{ q|urlencode }}&amp;format=json_lite\"",
        )
        return patched.replace(
            'href="/ai?q={{ q|urlencode }}&amp;mode=deep"',
            "href=\"{{ url_for('index') }}ai?q={{ q|urlencode }}&amp;mode=deep\"",
        )
    return content.replace(target_div, toolkit_bar, 1)


# --- Patch 17: settings_loader.py (quoted and whitespace-padded SEARXNG_SETTINGS_PATH) ---
def patch_settings_loader(content: str, path: str) -> str:
    """Normalize balanced quotes and whitespace around SEARXNG_SETTINGS_PATH in settings_loader.py."""
    required_anchors = (
        'raw_path = os.environ.get("SEARXNG_SETTINGS_PATH", "").strip()',
        "while len(settings_path) >= 2 and settings_path[0] == settings_path[-1] and settings_path[0] in ('\"', \"'\"):",
        "while len(settings_yml) >= 2 and settings_yml[0] == settings_yml[-1] and settings_yml[0] in ('\"', \"'\"):",
    )
    if all(anchor in content for anchor in required_anchors):
        return "ALREADY_APPLIED"

    # 1. get_user_cfg_folder normalization
    target1_pattern = (
        r'([ \t]*)settings_path\s*=\s*os\.environ\.get\(\s*["\']SEARXNG_SETTINGS_PATH["\']'
        r'(?:\s*,\s*["\'][^"\']*["\'])?\s*\)(?:\.strip\([^\)]*\))?'
    )
    old_block1_pattern = (
        r'([ \t]*)raw_path = os\.environ\.get\("SEARXNG_SETTINGS_PATH", ""\)\.strip\(\)\n'
        r'[ \t]*settings_path = raw_path\.strip\(\'"\\\'\'\)\.strip\(\)\n'
        r"[ \t]*while settings_path\.startswith\(\('\"', \"'\"\)\) or settings_path\.endswith\(\('\"', \"'\"\)\):\n"
        r'[ \t]*settings_path = settings_path\.strip\(\'"\\\'\'\)\.strip\(\)'
    )

    def _replace_user_cfg(m: re.Match[str]) -> str:
        indent = m.group(1)
        return (
            f'{indent}raw_path = os.environ.get("SEARXNG_SETTINGS_PATH", "").strip()\n'
            f"{indent}settings_path = raw_path\n"
            f"{indent}while len(settings_path) >= 2 and settings_path[0] == settings_path[-1] and settings_path[0] in ('\"', \"'\"):\n"
            f"{indent}    settings_path = settings_path[1:-1].strip()"
        )

    if required_anchors[1] not in content:
        content, count1 = re.subn(old_block1_pattern, _replace_user_cfg, content, count=1)
        if count1 == 0:
            content, count1 = re.subn(target1_pattern, _replace_user_cfg, content, count=1)
        if count1 == 0:
            raise RuntimeError(
                f"Patch failed for {path}: Could not locate settings_path assignment in get_user_cfg_folder."
            )

    # 2. load_settings normalization
    target2_pattern = (
        r'([ \t]*)settings_yml\s*=\s*os\.environ\.get\(\s*["\']SEARXNG_SETTINGS_PATH["\']'
        r'(?:\s*,\s*["\'][^"\']*["\'])?\s*\)\r?\n'
        r"[ \t]*if settings_yml and Path\(settings_yml\)\.is_file\(\):"
    )
    old_block2_pattern = (
        r'([ \t]*)settings_yml = os\.environ\.get\("SEARXNG_SETTINGS_PATH"\)\n'
        r"[ \t]*if settings_yml:\n"
        r'[ \t]*settings_yml = settings_yml\.strip\(\)\.strip\(\'"\\\'\'\)\.strip\(\)\n'
        r"[ \t]*while settings_yml\.startswith\(\('\"', \"'\"\)\) or settings_yml\.endswith\(\('\"', \"'\"\)\):\n"
        r'[ \t]*settings_yml = settings_yml\.strip\(\'"\\\'\'\)\.strip\(\)\n'
        r"[ \t]*if settings_yml and Path\(settings_yml\)\.is_file\(\):"
    )

    def _replace_load_settings(m: re.Match[str]) -> str:
        indent = m.group(1)
        return (
            f'{indent}settings_yml = os.environ.get("SEARXNG_SETTINGS_PATH")\n'
            f"{indent}if settings_yml:\n"
            f"{indent}    settings_yml = settings_yml.strip()\n"
            f"{indent}    while len(settings_yml) >= 2 and settings_yml[0] == settings_yml[-1] and settings_yml[0] in ('\"', \"'\"):\n"
            f"{indent}        settings_yml = settings_yml[1:-1].strip()\n"
            f"{indent}if settings_yml and Path(settings_yml).is_file():"
        )

    if required_anchors[2] not in content:
        content, count2 = re.subn(old_block2_pattern, _replace_load_settings, content, count=1)
        if count2 == 0:
            content, count2 = re.subn(target2_pattern, _replace_load_settings, content, count=1)
        if count2 == 0:
            raise RuntimeError(f"Patch failed for {path}: Could not locate load_settings environment variable check.")

    return content


# --- Patch 18: autocomplete.py (request timeout & exception resilience) ---
def patch_autocomplete_timeout(content: str, path: str) -> str:
    """Ensure autocomplete requests use an explicit bounded timeout and do not discard kwargs or crash on errors."""
    timeout_expr = (
        '_rt = float(settings.get("outgoing", {}).get("request_timeout", 3.0) or 3.0)\n'
        '        kwargs["timeout"] = max(0.1, min(_rt, 3.0)) if (_rt == _rt and 0.0 < _rt < float("inf")) else 3.0'
    )
    old_timeout_line = (
        'kwargs["timeout"] = min(float(settings.get("outgoing", {}).get("request_timeout", 3.0) or 3.0), 3.0)'
    )
    required_anchors = (
        "def update_kwargs(kwargs: dict[str, t.Any]) -> None:",
        timeout_expr,
        "except (RequestException, SearxEngineResponseException, Exception):",
    )
    if all(anchor in content for anchor in required_anchors):
        return "ALREADY_APPLIED"

    # 1. Update update_kwargs and get/post to pass kwargs dictionary
    target1_pattern = (
        r"def update_kwargs\((\*\*kwargs|kwargs)[^)]*\)[^:]*:[^\n]*\r?\n"
        r"[ \t]*if ['\"]timeout['\"] not in kwargs:\r?\n"
        r"[ \t]*kwargs\[['\"]timeout['\"]\]\s*=\s*settings\[['\"]outgoing['\"]\]\[['\"]request_timeout['\"]\]\r?\n"
        r"[ \t]*kwargs\[['\"]raise_for_httperror['\"]\]\s*=\s*True\r?\n+"
        r"def get\(\*args[^)]*\)[^:]*:[^\n]*\r?\n"
        r"[ \t]*update_kwargs\([^)]*\)[^\n]*\r?\n"
        r"[ \t]*return http_get\(\*args,\s*\*\*kwargs\)[^\n]*\r?\n+"
        r"def post\(\*args[^)]*\)[^:]*:[^\n]*\r?\n"
        r"[ \t]*update_kwargs\([^)]*\)[^\n]*\r?\n"
        r"[ \t]*return http_post\(\*args,\s*\*\*kwargs\)[^\n]*"
    )
    replacement1 = (
        "def update_kwargs(kwargs: dict[str, t.Any]) -> None:\n"
        '    if "timeout" not in kwargs:\n'
        f"        {timeout_expr}\n"
        '    kwargs["raise_for_httperror"] = True\n\n\n'
        'def get(*args: t.Any, **kwargs: t.Any) -> "SXNG_Response":\n'
        "    update_kwargs(kwargs)\n"
        "    return http_get(*args, **kwargs)\n\n\n"
        'def post(*args: t.Any, **kwargs: t.Any) -> "SXNG_Response":\n'
        "    update_kwargs(kwargs)\n"
        "    return http_post(*args, **kwargs)  # pyright: ignore[reportUnknownArgumentType]"
    )
    if "def update_kwargs(kwargs: dict[str, t.Any]) -> None:" not in content:
        content, c1 = re.subn(target1_pattern, replacement1, content, count=1)
        if c1 == 0:
            raise RuntimeError(f"Patch failed for {path}: Could not locate update_kwargs in autocomplete.py.")
    elif old_timeout_line in content:
        content = content.replace(old_timeout_line, timeout_expr, 1)

    # 2. Update search_autocomplete to catch Exception
    if "except (RequestException, SearxEngineResponseException, Exception):" not in content:
        repl2 = "except (RequestException, SearxEngineResponseException, Exception):"
        exc_pattern = r"except \((?:RequestException|HTTPError),\s*SearxEngineResponseException\):"
        content, c2 = re.subn(exc_pattern, repl2, content, count=1)
        if c2 == 0:
            raise RuntimeError(f"Patch failed for {path}: Could not locate search_autocomplete exception handler.")

    # 3. Update duckduckgo to safe traits lookup
    if "ddg_engine = engines.get('duckduckgo')" not in content:
        target3_pattern = (
            r"[ \t]*traits\s*=\s*engines\[['\"]duckduckgo['\"]\]\.traits\r?\n"
            r"[ \t]*args:\s*dict\[str,\s*str\]\s*=\s*\{\r?\n"
            r"[ \t]*['\"]q['\"]:\s*query,\r?\n"
            r"[ \t]*['\"]kl['\"]:\s*traits\.get_region\(sxng_locale,\s*traits\.all_locale\),\r?\n"
            r"[ \t]*\}"
        )
        repl3 = (
            "    ddg_engine = engines.get('duckduckgo')\n"
            "    traits = getattr(ddg_engine, 'traits', None)\n"
            "    args: dict[str, str] = {\n"
            "        'q': query,\n"
            "    }\n"
            "    if traits is not None:\n"
            "        args['kl'] = traits.get_region(sxng_locale, traits.all_locale)"
        )
        content = re.sub(target3_pattern, repl3, content, count=1)

    return content


def patch_limiter_windows_path(content: str, path: str) -> str:
    """Fallback to repo config/limiter.toml when /etc/searxng/limiter.toml is absent on Windows."""
    if "_repo_limiter = _resolved_file.parents[4] / 'config' / 'limiter.toml'" in content:
        return "ALREADY_APPLIED"
    old_line = '        cfg_file = (settings_loader.get_user_cfg_folder() or Path("/etc/searxng")) / "limiter.toml"'
    old_line_sq = "        cfg_file = (settings_loader.get_user_cfg_folder() or Path('/etc/searxng')) / 'limiter.toml'"
    anchor = old_line if old_line in content else (old_line_sq if old_line_sq in content else "")
    if not anchor:
        return content
    replacement = (
        f"{anchor}\n"
        "        if not cfg_file.is_file():\n"
        "            _resolved_file = Path(__file__).resolve()\n"
        "            if len(_resolved_file.parents) > 4:\n"
        "                _repo_limiter = _resolved_file.parents[4] / 'config' / 'limiter.toml'\n"
        "                if _repo_limiter.is_file():\n"
        "                    cfg_file = _repo_limiter"
    )
    return content.replace(anchor, replacement, 1)


# --- Patch 19: webapp.py (Python 3.15 PEP 810 lazy imports & post-init gc.freeze) ---
def patch_webapp_lightweight_runtime(content: str, path: str) -> str:
    """Defer heavy optional imports via Python 3.15 PEP 810 and freeze startup objects."""
    marker = "# --- Lightweight Runtime (PEP 810 + GC freeze) ---"
    eager_patterns = (
        (r"(?m)^import httpx\s*$", "lazy import httpx"),
        (r"(?m)^import trafilatura\s*$", "lazy import trafilatura"),
        (r"(?m)^from pygments import highlight\s*$", "lazy from pygments import highlight"),
        (
            r"(?m)^from pygments\.lexers import get_lexer_by_name\s*$",
            "lazy from pygments.lexers import get_lexer_by_name",
        ),
        (
            r"(?m)^from pygments\.formatters import HtmlFormatter([^\n]*)$",
            r"lazy from pygments.formatters import HtmlFormatter\1",
        ),
        (r"(?m)^from searx import infopage\s*$", "lazy from searx import infopage"),
        (r"(?m)^from searx\.data import ENGINE_DESCRIPTIONS\s*$", "lazy from searx.data import ENGINE_DESCRIPTIONS"),
    )
    updated = content
    for pat, repl in eager_patterns:
        updated = re.sub(pat, repl, updated)

    if marker not in updated:
        freeze_block = (
            "\n\n"
            f"{marker}\n"
            "if os.environ.get('SEARXNG_GC_FREEZE', '1') != '0':\n"
            "    try:\n"
            "        import gc as _gc\n"
            "        _gc.collect()\n"
            "        if hasattr(_gc, 'freeze'):\n"
            "            _gc.freeze()\n"
            "    except Exception:\n"
            "        pass\n"
        )
        m_run = re.search(r"(?m)^def run\s*\(", updated)
        if m_run:
            updated = updated[: m_run.start()] + freeze_block.lstrip("\n") + "\n" + updated[m_run.start() :]
        else:
            updated = updated.rstrip() + freeze_block

    return "ALREADY_APPLIED" if updated == content else updated


# --- Patch 20: network/network.py (403/405/429/503 smart retry, TLS fingerprint rotation & rate pacing) ---
def patch_network_resilience(content: str, path: str) -> str:
    """Add bounded 403/405/429/503 retry with curl_cffi browser profile rotation and cooldown pacing."""
    marker_v1 = "# --- SXNG Network 429 Resilience ---"
    marker_v2 = "# --- SXNG Network 429 Resilience v2 ---"
    marker_v3 = "# --- SXNG Network 429 Resilience v3 ---"
    marker_v4 = "# --- SXNG Network 429 Resilience v4 ---"
    marker_v5 = "# --- SXNG Network 429 Resilience v5 ---"
    marker_v6 = "# --- SXNG Network 429 Resilience v6 ---"
    marker = marker_v2

    def _upgrade_v3(text: str) -> str:
        if marker_v3 in text or marker_v2 not in text:
            return text
        out = text.replace(marker_v2, marker_v3, 1)
        out = out.replace(
            '        if "__cf_chl_jschl_tk__=" in txt or "__cf_chl_captcha_tk__=" in txt:\n            return True\n',
            '        if "__cf_chl_jschl_tk__=" in txt or "__cf_chl_captcha_tk__=" in txt:\n            return True\n'
            '        if "captcha-delivery.com" in txt or "cf-mitigated" in txt:\n            return True\n',
            1,
        )
        out = out.replace(
            '                self._logger.warning(f"HTTP Request failed: {method} {url}")\n',
            "                if response.status_code in (403, 405, 429):\n"
            '                    self._logger.debug("HTTP Request denied: %s %s (%s)", method, url, response.status_code)\n'
            "                else:\n"
            '                    self._logger.warning(f"HTTP Request failed: {method} {url}")\n',
            1,
        )
        old_anchor = "                if self.is_valid_response(response) or retries <= 0:\n"
        new_block = (
            "                if response.status_code in (403, 405) and not _did_429_retry:\n"
            "                    _cur_imp = kwargs_clients.get('impersonate')\n"
            "                    if (\n"
            "                        _cur_imp not in ('none', '')\n"
            "                        and len(_IMPERSONATE_POOL) > 1\n"
            "                        and not _is_hard_challenge_response(response)\n"
            "                    ):\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        if _ra is None or _ra <= 2.5:\n"
            "                            _did_429_retry = True\n"
            "                            _alts = [p for p in _IMPERSONATE_POOL if p != (_cur_imp or DEFAULT_IMPERSONATE)]\n"
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            await client.aclose()\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s', url, response.status_code, kwargs_clients['impersonate'])\n"
            "                            await asyncio.sleep(_sxng_net_random.uniform(0.25, 0.6))\n"
            "                            continue\n" + old_anchor
        )
        if "response.status_code in (403, 405)" not in out and old_anchor in out:
            out = out.replace(old_anchor, new_block, 1)
        return out

    proxy_pool_block = (
        "\n\n# --- SXNG Proxy Pool Rotation (v4) ---\n"
        "import os as _sxng_net_os\n"
        "import threading as _sxng_net_threading\n"
        "\n"
        "_PROXY_POOL_LOCK = _sxng_net_threading.Lock()\n"
        "_PROXY_POOL_STATE: dict[str, dict[str, float]] = {}\n"
        '_PROXY_FILE_CACHE: dict[str, t.Any] = {"path": None, "mtime": None, "raw": ""}\n'
        "\n"
        "\n"
        "def _read_proxy_file() -> str:\n"
        "    candidates = []\n"
        '    _env_path = _sxng_net_os.environ.get("SEARXNG_PROXY_FILE", "").strip()\n'
        "    if _env_path:\n"
        "        candidates.append(_env_path)\n"
        '    candidates.append(_sxng_net_os.path.join(_sxng_net_os.getcwd(), "config", "proxy_pool.txt"))\n'
        "    try:\n"
        "        _here = _sxng_net_os.path.dirname(_sxng_net_os.path.abspath(__file__))\n"
        '        _root = _sxng_net_os.path.abspath(_sxng_net_os.path.join(_here, "..", "..", "..", "..", ".."))\n'
        '        candidates.append(_sxng_net_os.path.join(_root, "config", "proxy_pool.txt"))\n'
        "    except Exception:\n"
        "        pass\n"
        "    for _cand in candidates:\n"
        "        try:\n"
        "            _st = _sxng_net_os.stat(_cand)\n"
        "        except OSError:\n"
        "            continue\n"
        '        if _PROXY_FILE_CACHE["path"] == _cand and _PROXY_FILE_CACHE["mtime"] == _st.st_mtime_ns:\n'
        '            return _PROXY_FILE_CACHE["raw"]\n'
        "        try:\n"
        '            with open(_cand, "r", encoding="utf-8") as _fh:\n'
        "                _raw = _fh.read()\n"
        "        except OSError:\n"
        "            continue\n"
        '        _PROXY_FILE_CACHE["path"] = _cand\n'
        '        _PROXY_FILE_CACHE["mtime"] = _st.st_mtime_ns\n'
        '        _PROXY_FILE_CACHE["raw"] = _raw\n'
        "        return _raw\n"
        '    return ""\n'
        "\n"
        "\n"
        "def _get_proxy_pool() -> tuple[str, ...]:\n"
        '    """Egress proxy pool from SEARXNG_PROXY_POOL env or config/proxy_pool.txt."""\n'
        '    _raw = _sxng_net_os.environ.get("SEARXNG_PROXY_POOL", "") or _read_proxy_file()\n'
        "    if not _raw or not _raw.strip():\n"
        "        return ()\n"
        "    _entries: list[str] = []\n"
        "    _seen: set[str] = set()\n"
        '    for _line in _raw.replace(",", "\\n").replace(";", "\\n").splitlines():\n'
        '        _item = _line.split("#", 1)[0].strip()\n'
        "        if not _item:\n"
        "            continue\n"
        '        if "://" not in _item:\n'
        '            _item = "http://" + _item\n'
        "        if _item not in _seen:\n"
        "            _seen.add(_item)\n"
        "            _entries.append(_item)\n"
        "    return tuple(_entries)\n"
        "\n"
        "\n"
        "def _pick_pool_proxy() -> str | None:\n"
        "    _pool = _get_proxy_pool()\n"
        "    if not _pool:\n"
        "        return None\n"
        "    _now = _sxng_net_time.monotonic()\n"
        "    with _PROXY_POOL_LOCK:\n"
        "        for _url in _pool:\n"
        "            if _url not in _PROXY_POOL_STATE:\n"
        '                _PROXY_POOL_STATE[_url] = {"fails": 0.0, "cooldown_until": 0.0, "last_used": 0.0}\n'
        '        _usable = [u for u in _pool if _PROXY_POOL_STATE[u]["cooldown_until"] <= _now]\n'
        "        if not _usable:\n"
        '            _usable = sorted(_pool, key=lambda u: _PROXY_POOL_STATE[u]["cooldown_until"])[:1]\n'
        '        _usable.sort(key=lambda u: _PROXY_POOL_STATE[u]["last_used"])\n'
        "        _chosen = _usable[0]\n"
        '        _PROXY_POOL_STATE[_chosen]["last_used"] = _now + 0.000001\n'
        "        return _chosen\n"
        "\n"
        "\n"
        "def _penalize_proxy(proxy_url: str | None, *, base: float = 45.0, cap: float = 900.0) -> None:\n"
        "    if not proxy_url:\n"
        "        return\n"
        "    _now = _sxng_net_time.monotonic()\n"
        "    with _PROXY_POOL_LOCK:\n"
        '        _st = _PROXY_POOL_STATE.setdefault(proxy_url, {"fails": 0.0, "cooldown_until": 0.0, "last_used": 0.0})\n'
        '        _st["fails"] = min(_st["fails"] + 1.0, 8.0)\n'
        '        _delay = min(cap, base * (2.0 ** (_st["fails"] - 1.0)))\n'
        '        _st["cooldown_until"] = _now + _delay + _sxng_net_random.uniform(0.0, 5.0)\n'
        "\n"
        "\n"
        "def _reward_proxy(proxy_url: str | None) -> None:\n"
        "    if not proxy_url:\n"
        "        return\n"
        "    with _PROXY_POOL_LOCK:\n"
        "        _st = _PROXY_POOL_STATE.get(proxy_url)\n"
        "        if _st is not None:\n"
        '            _st["fails"] = max(0.0, _st["fails"] - 0.5)\n'
        "\n"
    )

    challenge_fn_v4 = (
        "def _is_hard_challenge_response(response: t.Any) -> bool:\n"
        "    try:\n"
        '        txt = (response.text or "")[:32768]\n'
        "        if not txt:\n"
        "            return False\n"
        "        for _marker in _CHALLENGE_MARKERS:\n"
        "            if _marker in txt:\n"
        "                return True\n"
        '        if len(txt) < 20000 and "g-recaptcha" in txt and "captcha" in txt.lower():\n'
        "            return True\n"
        "    except Exception:\n"
        "        pass\n"
        "    return False\n\n\n"
        "_CHALLENGE_MARKERS = (\n"
        "    '<span class=\"cf-error-code\">1020</span>',\n"
        "    '\"https://www.google.com/recaptcha/',\n"
        "    '\"https://www.recaptcha.net/recaptcha/',\n"
        "    '__cf_chl_jschl_tk__=',\n"
        "    '__cf_chl_captcha_tk__=',\n"
        "    'captcha-delivery.com',\n"
        "    'cf-mitigated',\n"
        "    '/cdn-cgi/challenge-platform/',\n"
        "    '<title>Just a moment...</title>',\n"
        "    'Attention Required! | Cloudflare',\n"
        "    'challenges.cloudflare.com/turnstile',\n"
        "    'cf-turnstile',\n"
        "    'h-captcha',\n"
        "    'px-captcha',\n"
        "    'Our systems have detected unusual traffic',\n"
        "    'Please verify you are a human',\n"
        ")\n"
    )

    def _upgrade_v4(text: str) -> str:
        if marker_v4 in text or marker_v3 not in text:
            return text
        out = text.replace(marker_v3, marker_v4, 1)

        # 1) Broaden anti-bot challenge detection (Cloudflare, reCAPTCHA, hCaptcha, Turnstile, DataDome, PerimeterX, Google sorry).
        if "_CHALLENGE_MARKERS" not in out:
            out = re.sub(
                r"(?s)def _is_hard_challenge_response\(response: t\.Any\) -> bool:.*?\n    return False\n",
                challenge_fn_v4,
                out,
                count=1,
            )

        # 2) Inject the egress proxy pool helpers after the impersonation pool.
        if "_get_proxy_pool" not in out:
            anchor_imp = "_IMPERSONATE_POOL: tuple[str, ...] = _get_impersonate_pool()\n\n"
            if anchor_imp in out:
                out = out.replace(anchor_imp, anchor_imp + proxy_pool_block, 1)
            else:
                anchor_fn = "def _parse_short_retry_after(response: t.Any) -> float | None:\n"
                if anchor_fn in out:
                    out = out.replace(anchor_fn, proxy_pool_block + "\n" + anchor_fn, 1)

        # 3) Health-aware proxy selection in get_client().
        old_proxy_pick = (
            "        local_address = next(self._local_addresses_cycle)\n"
            "        proxies = next(self._proxies_cycle)  # is a tuple so it can be part of the key\n"
        )
        new_proxy_pick = (
            "        local_address = next(self._local_addresses_cycle)\n"
            "        _pool_proxy = _pick_pool_proxy()\n"
            "        if _pool_proxy is not None:\n"
            "            proxies = (('all://', _pool_proxy),)  # is a tuple so it can be part of the key\n"
            "        else:\n"
            "            proxies = next(self._proxies_cycle)  # is a tuple so it can be part of the key\n"
        )
        if old_proxy_pick in out:
            out = out.replace(old_proxy_pick, new_proxy_pick, 1)
        old_return_client = "            self._clients[key] = client\n        return self._clients[key]\n"
        new_return_client = (
            "            self._clients[key] = client\n"
            "        _cl = self._clients[key]\n"
            "        try:\n"
            "            _cl._sxng_proxy_url = _pool_proxy\n"
            "        except Exception:\n"
            "            pass\n"
            "        return _cl\n"
        )
        if old_return_client in out:
            out = out.replace(old_return_client, new_return_client, 1)

        # 4) Rotate egress proxy on 429/503/403/anti-bot challenges; reward healthy proxies on success.
        old_guard = "        _did_429_retry = False\n        while retries >= 0:  # pragma: no cover\n"
        new_guard = (
            "        _did_429_retry = False\n"
            "        _did_proxy_switch = False\n"
            "        while retries >= 0:  # pragma: no cover\n"
        )
        if old_guard in out and "_did_proxy_switch = False\n        while retries" not in out:
            out = out.replace(old_guard, new_guard, 1)

        old_429_block = (
            "                if response.status_code in (429, 503):\n"
            "                    self._cooldown_until = _sxng_net_time.monotonic() + 30.0\n"
            "                    _cur_imp = kwargs_clients.get('impersonate')\n"
            "                    if (\n"
            "                        not _did_429_retry\n"
            "                        and _cur_imp not in ('none', '')\n"
            "                        and len(_IMPERSONATE_POOL) > 1\n"
            "                        and not _is_hard_challenge_response(response)\n"
            "                    ):\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        _req_to = kwargs.get('timeout')\n"
            "                        _to_ok = True\n"
            "                        if isinstance(_req_to, (int, float)) and not isinstance(_req_to, bool) and _req_to > 0:\n"
            "                            _to_ok = (_req_to - (response.elapsed.total_seconds() if getattr(response, 'elapsed', None) is not None else 0.0)) > (float(_ra if _ra is not None else 0.4) + 0.8)\n"
            "                        if _to_ok and (_ra is None or _ra <= 2.5):\n"
            "                            _wait_s = min(_ra if _ra is not None else 0.4, 2.0) + _sxng_net_random.uniform(0.1, 0.45)\n"
            "                            _did_429_retry = True\n"
            "                            _alts = [p for p in _IMPERSONATE_POOL if p != (_cur_imp or DEFAULT_IMPERSONATE)]\n"
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s (wait %.2fs)', url, response.status_code, kwargs_clients['impersonate'], _wait_s)\n"
            "                            await asyncio.sleep(_wait_s)\n"
            "                            continue\n"
            "                if response.status_code in (403, 405) and not _did_429_retry:\n"
            "                    _cur_imp = kwargs_clients.get('impersonate')\n"
            "                    if (\n"
            "                        _cur_imp not in ('none', '')\n"
            "                        and len(_IMPERSONATE_POOL) > 1\n"
            "                        and not _is_hard_challenge_response(response)\n"
            "                    ):\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        if _ra is None or _ra <= 2.5:\n"
            "                            _did_429_retry = True\n"
            "                            _alts = [p for p in _IMPERSONATE_POOL if p != (_cur_imp or DEFAULT_IMPERSONATE)]\n"
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            await client.aclose()\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s', url, response.status_code, kwargs_clients['impersonate'])\n"
            "                            await asyncio.sleep(_sxng_net_random.uniform(0.25, 0.6))\n"
            "                            continue\n"
            "                if self.is_valid_response(response) or retries <= 0:\n"
            "                    return self.patch_response(response, do_raise_for_httperror)\n"
            "                await client.aclose()\n"
        )
        new_429_block = (
            "                _hard_ch = _is_hard_challenge_response(response)\n"
            "                if response.status_code < 400 and not _hard_ch:\n"
            "                    _reward_proxy(getattr(client, '_sxng_proxy_url', None))\n"
            "                if response.status_code in (429, 503) or _hard_ch:\n"
            "                    _pool_on = len(_get_proxy_pool()) > 1\n"
            "                    self._cooldown_until = _sxng_net_time.monotonic() + (2.0 if _pool_on else 30.0)\n"
            "                    _cur_imp = kwargs_clients.get('impersonate')\n"
            "                    _cur_proxy = getattr(client, '_sxng_proxy_url', None)\n"
            "                    _switched_proxy = False\n"
            "                    if _cur_proxy and _pool_on and not _did_proxy_switch:\n"
            "                        _did_proxy_switch = True\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                        await client.aclose()\n"
            "                        _switched_proxy = True\n"
            "                    if (\n"
            "                        not _did_429_retry\n"
            "                        and _cur_imp not in ('none', '')\n"
            "                        and len(_IMPERSONATE_POOL) > 1\n"
            "                        and not _hard_ch\n"
            "                    ):\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        _req_to = kwargs.get('timeout')\n"
            "                        _to_ok = True\n"
            "                        if isinstance(_req_to, (int, float)) and not isinstance(_req_to, bool) and _req_to > 0:\n"
            "                            _to_ok = (_req_to - (response.elapsed.total_seconds() if getattr(response, 'elapsed', None) is not None else 0.0)) > (float(_ra if _ra is not None else 0.4) + 0.8)\n"
            "                        if _to_ok and (_ra is None or _ra <= 2.5):\n"
            "                            _wait_s = min(_ra if _ra is not None else 0.4, 2.0) + _sxng_net_random.uniform(0.1, 0.45)\n"
            "                            _did_429_retry = True\n"
            "                            _alts = [p for p in _IMPERSONATE_POOL if p != (_cur_imp or DEFAULT_IMPERSONATE)]\n"
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s (wait %.2fs)', url, response.status_code, kwargs_clients['impersonate'], _wait_s)\n"
            "                            if _switched_proxy:\n"
            "                                continue\n"
            "                            await asyncio.sleep(_wait_s)\n"
            "                            continue\n"
            "                    if _switched_proxy:\n"
            "                        self._logger.debug('Rotated egress proxy after %s for %s', response.status_code, url)\n"
            "                        await asyncio.sleep(_sxng_net_random.uniform(0.2, 0.5))\n"
            "                        continue\n"
            "                if response.status_code in (403, 405):\n"
            "                    _cur_imp = kwargs_clients.get('impersonate')\n"
            "                    _cur_proxy = getattr(client, '_sxng_proxy_url', None)\n"
            "                    _switched_proxy = False\n"
            "                    if _cur_proxy and len(_get_proxy_pool()) > 1 and not _did_proxy_switch:\n"
            "                        _did_proxy_switch = True\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                        await client.aclose()\n"
            "                        _switched_proxy = True\n"
            "                    if (\n"
            "                        not _did_429_retry\n"
            "                        and _cur_imp not in ('none', '')\n"
            "                        and len(_IMPERSONATE_POOL) > 1\n"
            "                        and not _is_hard_challenge_response(response)\n"
            "                    ):\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        if _ra is None or _ra <= 2.5:\n"
            "                            _did_429_retry = True\n"
            "                            _alts = [p for p in _IMPERSONATE_POOL if p != (_cur_imp or DEFAULT_IMPERSONATE)]\n"
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            await client.aclose()\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s', url, response.status_code, kwargs_clients['impersonate'])\n"
            "                            if _switched_proxy:\n"
            "                                continue\n"
            "                            await asyncio.sleep(_sxng_net_random.uniform(0.25, 0.6))\n"
            "                            continue\n"
            "                    if _switched_proxy:\n"
            "                        self._logger.debug('Rotated egress proxy after %s for %s', response.status_code, url)\n"
            "                        await asyncio.sleep(_sxng_net_random.uniform(0.15, 0.45))\n"
            "                        continue\n"
            "                if self.is_valid_response(response) or retries <= 0:\n"
            "                    return self.patch_response(response, do_raise_for_httperror)\n"
            "                await client.aclose()\n"
        )
        if old_429_block in out:
            out = out.replace(old_429_block, new_429_block, 1)

        # 5) Penalize the current egress proxy on connection failures so the pool rotates away from dead proxies.
        old_disconnect = "            except CurlConnectionError as e:\n                if not was_disconnected:\n"
        new_disconnect = (
            "            except CurlConnectionError as e:\n"
            "                _penalize_proxy(getattr(client, '_sxng_proxy_url', None), base=15.0, cap=120.0)\n"
            "                if not was_disconnected:\n"
        )
        if old_disconnect in out and "_penalize_proxy(getattr(client, '_sxng_proxy_url', None), base=15.0" not in out:
            out = out.replace(old_disconnect, new_disconnect, 1)
        old_req_exc = (
            "            except RequestException as e:\n                if retries <= 0:\n                    raise e\n"
        )
        new_req_exc = (
            "            except RequestException as e:\n"
            "                _penalize_proxy(getattr(client, '_sxng_proxy_url', None), base=15.0, cap=120.0)\n"
            "                if retries <= 0:\n"
            "                    raise e\n"
        )
        if (
            old_req_exc in out
            and "_penalize_proxy(getattr(client, '_sxng_proxy_url', None), base=15.0"
            not in out.replace(new_disconnect, "", 1)
        ):
            out = out.replace(old_req_exc, new_req_exc, 1)

        return out

    def _upgrade_v5(text: str) -> str:
        if marker_v5 in text or marker_v4 not in text:
            return text
        out = text.replace(marker_v4, marker_v5, 1)

        # 1) Fix _read_proxy_file cache locking and cache key (path, mtime_ns, size)
        _old_read = (
            '        if _PROXY_FILE_CACHE["path"] == _cand and _PROXY_FILE_CACHE["mtime"] == _st.st_mtime_ns:\n'
            '            return _PROXY_FILE_CACHE["raw"]\n'
            "        try:\n"
            '            with open(_cand, "r", encoding="utf-8") as _fh:\n'
            "                _raw = _fh.read()\n"
            "        except OSError:\n"
            "            continue\n"
            '        _PROXY_FILE_CACHE["path"] = _cand\n'
            '        _PROXY_FILE_CACHE["mtime"] = _st.st_mtime_ns\n'
            '        _PROXY_FILE_CACHE["raw"] = _raw\n'
            "        return _raw\n"
        )
        _new_read = (
            "        _ckey = (_cand, _st.st_mtime_ns, _st.st_size)\n"
            "        with _PROXY_POOL_LOCK:\n"
            '            if _PROXY_FILE_CACHE.get("key") == _ckey:\n'
            '                return _PROXY_FILE_CACHE.get("raw", "")\n'
            "        try:\n"
            '            with open(_cand, "r", encoding="utf-8") as _fh:\n'
            "                _raw = _fh.read()\n"
            "        except OSError:\n"
            "            continue\n"
            "        with _PROXY_POOL_LOCK:\n"
            '            _PROXY_FILE_CACHE["key"] = _ckey\n'
            '            _PROXY_FILE_CACHE["raw"] = _raw\n'
            "        return _raw\n"
        )
        if _old_read in out:
            out = out.replace(_old_read, _new_read, 1)

        # 2) Strip # comments BEFORE splitting on , / ; and validate proxy URL scheme & host
        _old_pool = (
            '    for _line in _raw.replace(",", "\\n").replace(";", "\\n").splitlines():\n'
            '        _item = _line.split("#", 1)[0].strip()\n'
            "        if not _item:\n"
            "            continue\n"
            '        if "://" not in _item:\n'
            '            _item = "http://" + _item\n'
            "        if _item not in _seen:\n"
            "            _seen.add(_item)\n"
            "            _entries.append(_item)\n"
        )
        _new_pool = (
            "    import urllib.parse as _sxng_urlp\n"
            '    _valid_schemes = ("http", "https", "socks4", "socks4a", "socks5", "socks5h")\n'
            "    for _raw_line in _raw.splitlines():\n"
            '        _clean = _raw_line.split("#", 1)[0]\n'
            '        for _part in _clean.replace(",", "\\n").replace(";", "\\n").splitlines():\n'
            "            _item = _part.strip()\n"
            "            if not _item or any(ord(_c) <= 0x20 or ord(_c) == 0x7F for _c in _item):\n"
            "                continue\n"
            '            if "://" not in _item:\n'
            '                _item = "http://" + _item\n'
            "            try:\n"
            "                _parsed = _sxng_urlp.urlsplit(_item)\n"
            "                _ok_scheme = _parsed.scheme.lower() in _valid_schemes\n"
            "                _ok_host = bool(_parsed.hostname)\n"
            "                _ = _parsed.port\n"
            "            except ValueError:\n"
            "                continue\n"
            "            if not (_ok_scheme and _ok_host):\n"
            "                continue\n"
            "            if _item not in _seen:\n"
            "                _seen.add(_item)\n"
            "                _entries.append(_item)\n"
        )
        if _old_pool in out:
            out = out.replace(_old_pool, _new_pool, 1)

        # 3) Monotonic counter round-robin + prune removed proxies from _PROXY_POOL_STATE
        _old_state_init = "_PROXY_POOL_STATE: dict[str, dict[str, float]] = {}\n"
        _new_state_init = "_PROXY_POOL_STATE: dict[str, dict[str, float]] = {}\n_PROXY_USE_SEQ = 0\n"
        if "_PROXY_USE_SEQ" not in out and _old_state_init in out:
            out = out.replace(_old_state_init, _new_state_init, 1)
        _old_pick = (
            "def _pick_pool_proxy() -> str | None:\n"
            "    _pool = _get_proxy_pool()\n"
            "    if not _pool:\n"
            "        return None\n"
            "    _now = _sxng_net_time.monotonic()\n"
            "    with _PROXY_POOL_LOCK:\n"
            "        for _url in _pool:\n"
            "            if _url not in _PROXY_POOL_STATE:\n"
            '                _PROXY_POOL_STATE[_url] = {"fails": 0.0, "cooldown_until": 0.0, "last_used": 0.0}\n'
            '        _usable = [u for u in _pool if _PROXY_POOL_STATE[u]["cooldown_until"] <= _now]\n'
            "        if not _usable:\n"
            '            _usable = sorted(_pool, key=lambda u: _PROXY_POOL_STATE[u]["cooldown_until"])[:1]\n'
            '        _usable.sort(key=lambda u: _PROXY_POOL_STATE[u]["last_used"])\n'
            "        _chosen = _usable[0]\n"
            '        _PROXY_POOL_STATE[_chosen]["last_used"] = _now + 0.000001\n'
            "        return _chosen\n"
        )
        _new_pick = (
            "def _pick_pool_proxy() -> str | None:\n"
            "    global _PROXY_USE_SEQ\n"
            "    _pool = _get_proxy_pool()\n"
            "    if not _pool:\n"
            "        return None\n"
            "    _now = _sxng_net_time.monotonic()\n"
            "    _pool_set = set(_pool)\n"
            "    with _PROXY_POOL_LOCK:\n"
            "        if len(_PROXY_POOL_STATE) > max(len(_pool) * 2, 64):\n"
            "            for _stale in [k for k in _PROXY_POOL_STATE if k not in _pool_set]:\n"
            "                _PROXY_POOL_STATE.pop(_stale, None)\n"
            "        for _url in _pool:\n"
            "            if _url not in _PROXY_POOL_STATE:\n"
            '                _PROXY_POOL_STATE[_url] = {"fails": 0.0, "cooldown_until": 0.0, "last_used": 0.0}\n'
            '        _usable = [u for u in _pool if _PROXY_POOL_STATE[u]["cooldown_until"] <= _now]\n'
            "        if not _usable:\n"
            '            _usable = sorted(_pool, key=lambda u: _PROXY_POOL_STATE[u]["cooldown_until"])[:1]\n'
            '        _usable.sort(key=lambda u: _PROXY_POOL_STATE[u]["last_used"])\n'
            "        _chosen = _usable[0]\n"
            "        _PROXY_USE_SEQ += 1\n"
            '        _PROXY_POOL_STATE[_chosen]["last_used"] = float(_PROXY_USE_SEQ)\n'
            "        return _chosen\n"
        )
        if _old_pick in out:
            out = out.replace(_old_pick, _new_pick, 1)

        # 4) Respect Tor and explicit per-engine proxies; prune closed clients
        _old_get_proxy = (
            "        _pool_proxy = _pick_pool_proxy()\n"
            "        if _pool_proxy is not None:\n"
            "            proxies = (('all://', _pool_proxy),)  # is a tuple so it can be part of the key\n"
            "        else:\n"
            "            proxies = next(self._proxies_cycle)  # is a tuple so it can be part of the key\n"
        )
        _new_get_proxy = (
            "        _pool_proxy = _pick_pool_proxy() if (not self.using_tor_proxy and not self.proxies) else None\n"
            "        if _pool_proxy is not None:\n"
            "            proxies = (('all://', _pool_proxy),)  # is a tuple so it can be part of the key\n"
            "        else:\n"
            "            proxies = next(self._proxies_cycle)  # is a tuple so it can be part of the key\n"
        )
        if _old_get_proxy in out:
            out = out.replace(_old_get_proxy, _new_get_proxy, 1)
        _old_store_cl = "            self._clients[key] = client\n"
        _new_store_cl = (
            "            if len(self._clients) > 64:\n"
            "                for _ck in [k for k, v in list(self._clients.items()) if v.is_closed]:\n"
            "                    self._clients.pop(_ck, None)\n"
            "            self._clients[key] = client\n"
        )
        if "len(self._clients) > 64" not in out and _old_store_cl in out:
            out = out.replace(_old_store_cl, _new_store_cl, 1)

        # 5) Do not close shared cached AsyncClients during 403/405/429/503 rotation; reuse _hard_ch
        out = out.replace(
            "                        _penalize_proxy(_cur_proxy)\n"
            "                        await client.aclose()\n"
            "                        _switched_proxy = True\n",
            "                        _penalize_proxy(_cur_proxy)\n                        _switched_proxy = True\n",
        )
        out = out.replace(
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            await client.aclose()\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s',",
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s',",
        )
        out = out.replace(
            "                        and not _is_hard_challenge_response(response)\n"
            "                    ):\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        if _ra is None or _ra <= 2.5:\n",
            "                        and not _hard_ch\n"
            "                    ):\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        if _ra is None or _ra <= 2.5:\n",
        )

        # 6) Harden _is_hard_challenge_response against HTTP 200 HTML/JSON false positives
        _old_hc = (
            "def _is_hard_challenge_response(response: t.Any) -> bool:\n"
            "    try:\n"
            '        txt = (response.text or "")[:32768]\n'
            "        if not txt:\n"
            "            return False\n"
            "        for _marker in _CHALLENGE_MARKERS:\n"
            "            if _marker in txt:\n"
            "                return True\n"
            '        if len(txt) < 20000 and "g-recaptcha" in txt and "captcha" in txt.lower():\n'
            "            return True\n"
            "    except Exception:\n"
            "        pass\n"
            "    return False\n"
        )
        _new_hc = (
            "_HARD_200_SIGNATURES = (\n"
            "    ('<title>Just a moment...</title>', '/cdn-cgi/challenge-platform/'),\n"
            "    ('Attention Required! | Cloudflare',),\n"
            "    ('Our systems have detected unusual traffic', '/sorry/'),\n"
            "    ('/cdn-cgi/challenge-platform/', 'orchestrate/'),\n"
            "    ('captcha-delivery.com', 'dd='),\n"
            ")\n\n\n"
            "def _is_hard_challenge_response(response: t.Any) -> bool:\n"
            "    try:\n"
            '        _hdrs = getattr(response, "headers", None) or {}\n'
            '        _ctype = (_hdrs.get("content-type") or _hdrs.get("Content-Type") or "").lower()\n'
            '        if _ctype and "html" not in _ctype:\n'
            "            return False\n"
            '        _full = response.text or ""\n'
            "        if not _full:\n"
            "            return False\n"
            '        _status = int(getattr(response, "status_code", 0) or 0)\n'
            "        if _status < 400:\n"
            '            if len(_full) > 25000 or _full.count("<a ") > 4:\n'
            "                return False\n"
            "            for _sig in _HARD_200_SIGNATURES:\n"
            "                if all(_p in _full for _p in _sig):\n"
            "                    return True\n"
            "            return False\n"
            "        txt = _full[:32768]\n"
            "        for _marker in _CHALLENGE_MARKERS:\n"
            "            if _marker in txt:\n"
            "                return True\n"
            '        if len(txt) < 20000 and "g-recaptcha" in txt and "captcha" in txt.lower():\n'
            "            return True\n"
            "    except Exception:\n"
            "        pass\n"
            "    return False\n"
        )
        if _old_hc in out:
            out = out.replace(_old_hc, _new_hc, 1)

        return out

    def _ensure_v5_hardening(text: str) -> str:
        out = text

        # A) Bounded LRU client cache constants and helpers
        if "_MAX_CACHED_CLIENTS" not in out:
            out = out.replace(
                "_PROXY_USE_SEQ = 0\n",
                "_PROXY_USE_SEQ = 0\n_MAX_CACHED_CLIENTS = 64\n_CLIENT_EVICT_GRACE_SEC = 15.0\n",
                1,
            )

        if "def _is_proxy_error(" not in out:
            _proxy_err_fn = (
                "\n\ndef _is_proxy_error(exc: BaseException) -> bool:\n"
                '    """Return True when *exc* indicates a proxy/tunnel failure rather than an origin error."""\n'
                "    _px_cls = globals().get('ProxyError')\n"
                "    if _px_cls is not None and isinstance(exc, _px_cls):\n"
                "        return True\n"
                "    _name = type(exc).__name__.lower()\n"
                "    if 'proxy' in _name or 'socks' in _name:\n"
                "        return True\n"
                "    _msg = str(exc).lower()\n"
                "    if any(_tok in _msg for _tok in ('proxy', 'socks', 'tunnel', 'connect to proxy', '407 ')):\n"
                "        return True\n"
                "    return False\n"
            )
            _anchor_ra = "\ndef _parse_short_retry_after("
            if _anchor_ra in out:
                out = out.replace(_anchor_ra, _proxy_err_fn + "\n" + _anchor_ra, 1)

        # B) Repo-root config/proxy_pool.txt takes precedence over os.getcwd(), utf-8-sig, UnicodeDecodeError
        _old_cands = (
            "    candidates = []\n"
            '    _env_path = _sxng_net_os.environ.get("SEARXNG_PROXY_FILE", "").strip()\n'
            "    if _env_path:\n"
            "        candidates.append(_env_path)\n"
            '    candidates.append(_sxng_net_os.path.join(_sxng_net_os.getcwd(), "config", "proxy_pool.txt"))\n'
            "    try:\n"
            "        _here = _sxng_net_os.path.dirname(_sxng_net_os.path.abspath(__file__))\n"
            '        _root = _sxng_net_os.path.abspath(_sxng_net_os.path.join(_here, "..", "..", "..", "..", ".."))\n'
            '        candidates.append(_sxng_net_os.path.join(_root, "config", "proxy_pool.txt"))\n'
            "    except Exception:\n"
            "        pass\n"
        )
        _new_cands = (
            "    candidates = []\n"
            '    _env_path = _sxng_net_os.environ.get("SEARXNG_PROXY_FILE", "").strip()\n'
            "    if _env_path:\n"
            "        candidates.append(_env_path)\n"
            "    try:\n"
            "        _here = _sxng_net_os.path.dirname(_sxng_net_os.path.abspath(__file__))\n"
            '        _root = _sxng_net_os.path.abspath(_sxng_net_os.path.join(_here, "..", "..", "..", "..", ".."))\n'
            '        candidates.append(_sxng_net_os.path.join(_root, "config", "proxy_pool.txt"))\n'
            "    except Exception:\n"
            "        pass\n"
            '    candidates.append(_sxng_net_os.path.join(_sxng_net_os.getcwd(), "config", "proxy_pool.txt"))\n'
        )
        if _old_cands in out:
            out = out.replace(_old_cands, _new_cands, 1)

        out = out.replace(
            '            with open(_cand, "r", encoding="utf-8") as _fh:\n                _raw = _fh.read()\n        except OSError:\n',
            '            with open(_cand, "r", encoding="utf-8-sig") as _fh:\n                _raw = _fh.read()\n        except (OSError, UnicodeDecodeError):\n',
        )

        # C) Safe comment stripping that keeps '#' inside URL userinfo (e.g., user:123#456@proxy:8080)
        if "def _strip_proxy_comment(" not in out:
            _strip_fn = (
                "def _strip_proxy_comment(raw_line: str) -> str:\n"
                '    """Strip YAML/hash comments without truncating `#` inside URL `userinfo@`."""\n'
                "    _n = len(raw_line)\n"
                "    for _i, _ch in enumerate(raw_line):\n"
                '        if _ch != "#":\n'
                "            continue\n"
                "        if _i == 0 or raw_line[_i - 1].isspace():\n"
                "            return raw_line[:_i]\n"
                "        _tail = raw_line[_i + 1 :]\n"
                "        _tok_end = len(_tail)\n"
                "        for _sep_ch in (' ', '\\t', '/', ',', ';'):\n"
                "            _pos = _tail.find(_sep_ch)\n"
                "            if _pos != -1 and _pos < _tok_end:\n"
                "                _tok_end = _pos\n"
                '        if "@" in _tail[:_tok_end]:\n'
                "            continue\n"
                "        return raw_line[:_i]\n"
                "    return raw_line\n\n\n"
            )
            _pool_anchor = "def _get_proxy_pool() -> tuple[str, ...]:\n"
            if _pool_anchor in out:
                out = out.replace(_pool_anchor, _strip_fn + _pool_anchor, 1)
        out = out.replace(
            '        _clean = _raw_line.split("#", 1)[0]\n',
            "        _clean = _strip_proxy_comment(_raw_line)\n",
        )

        # D) Bounded LRU eviction with deferred grace-window aclose() for rotated AsyncClients
        if "'_retired_clients'" not in out:
            out = out.replace(
                "        '_last_request_at',\n    )",
                "        '_last_request_at',\n        '_retired_clients',\n    )",
                1,
            )
        if "self._retired_clients" not in out:
            out = out.replace(
                "        self._last_request_at = 0.0\n",
                "        self._last_request_at = 0.0\n        self._retired_clients = []\n",
                1,
            )
        _old_evict_block = (
            "            if len(self._clients) > 64:\n"
            "                for _ck in [k for k, v in list(self._clients.items()) if v.is_closed]:\n"
            "                    self._clients.pop(_ck, None)\n"
            "            self._clients[key] = client\n"
            "        _cl = self._clients[key]\n"
        )
        _new_evict_block = (
            "            _evict_now = _sxng_net_time.monotonic()\n"
            "            _retired = getattr(self, '_retired_clients', None)\n"
            "            if _retired is None:\n"
            "                _retired = []\n"
            "                self._retired_clients = _retired\n"
            "            _to_close_now = []\n"
            "            while _retired and (_retired[0][0] <= _evict_now or len(_retired) > _MAX_CACHED_CLIENTS):\n"
            "                _to_close_now.append(_retired.pop(0)[1])\n"
            "            for _ck in [k for k, v in list(self._clients.items()) if v.is_closed]:\n"
            "                self._clients.pop(_ck, None)\n"
            "            while len(self._clients) >= _MAX_CACHED_CLIENTS:\n"
            "                _oldest_k = next(iter(self._clients))\n"
            "                _oldest_cl = self._clients.pop(_oldest_k)\n"
            "                if not getattr(_oldest_cl, 'is_closed', False):\n"
            "                    _retired.append((_evict_now + _CLIENT_EVICT_GRACE_SEC, _oldest_cl))\n"
            "            while len(_retired) > _MAX_CACHED_CLIENTS:\n"
            "                _to_close_now.append(_retired.pop(0)[1])\n"
            "            self._clients[key] = client\n"
            "            _cl = client\n"
            "            for _rcl in _to_close_now:\n"
            "                try:\n"
            "                    if not getattr(_rcl, 'is_closed', False):\n"
            "                        await _rcl.aclose()\n"
            "                except Exception:\n"
            "                    pass\n"
            "        else:\n"
            "            _hit_cl = self._clients.pop(key)\n"
            "            self._clients[key] = _hit_cl\n"
            "            _cl = _hit_cl\n"
            "            _evict_now = _sxng_net_time.monotonic()\n"
            "            _retired = getattr(self, '_retired_clients', None)\n"
            "            if _retired:\n"
            "                _expired = []\n"
            "                while _retired and _retired[0][0] <= _evict_now:\n"
            "                    _expired.append(_retired.pop(0)[1])\n"
            "                for _rcl in _expired:\n"
            "                    try:\n"
            "                        if not getattr(_rcl, 'is_closed', False):\n"
            "                            await _rcl.aclose()\n"
            "                    except Exception:\n"
            "                        pass\n"
        )
        if (
            "_MAX_CACHED_CLIENTS" in out
            and "len(self._clients) >= _MAX_CACHED_CLIENTS" not in out
            and _old_evict_block in out
        ):
            out = out.replace(_old_evict_block, _new_evict_block, 1)
        elif "self._retired_clients = _retired" not in out:
            out = out.replace(
                "            if _retired is None:\n                _retired = []\n            _to_close_now = []\n",
                "            if _retired is None:\n"
                "                _retired = []\n"
                "                self._retired_clients = _retired\n"
                "            _to_close_now = []\n",
                1,
            )
            out = out.replace(
                "            self._clients[key] = client\n            for _rcl in _to_close_now:\n",
                "            self._clients[key] = client\n"
                "            _cl = client\n"
                "            for _rcl in _to_close_now:\n",
                1,
            )
            out = out.replace(
                "            self._clients[key] = _hit_cl\n            _evict_now = _sxng_net_time.monotonic()\n",
                "            self._clients[key] = _hit_cl\n"
                "            _cl = _hit_cl\n"
                "            _evict_now = _sxng_net_time.monotonic()\n",
                1,
            )
            out = out.replace(
                "        _cl = self._clients[key]\n",
                "",
                1,
            )

        _old_aclose = "        await asyncio.gather(*[close_client(client) for client in self._clients.values()], return_exceptions=False)\n"
        _new_aclose = (
            "        _retired_all = list(getattr(self, '_retired_clients', None) or ())\n"
            "        if getattr(self, '_retired_clients', None) is not None:\n"
            "            self._retired_clients.clear()\n"
            "        _all_cls = list(self._clients.values()) + [_c for _, _c in _retired_all]\n"
            "        self._clients.clear()\n"
            "        await asyncio.gather(*[close_client(client) for client in _all_cls], return_exceptions=False)\n"
        )
        if _old_aclose in out and "_retired_all" not in out:
            out = out.replace(_old_aclose, _new_aclose, 1)

        # E) Distinguish proxy errors from origin errors before penalizing proxy pool entries
        _raw_pen = "                _penalize_proxy(getattr(client, '_sxng_proxy_url', None), base=15.0, cap=120.0)\n"
        _guarded_pen = (
            "                if _is_proxy_error(e):\n"
            "                    _penalize_proxy(getattr(client, '_sxng_proxy_url', None), base=15.0, cap=120.0)\n"
        )
        if _raw_pen in out and _guarded_pen not in out:
            out = out.replace(_raw_pen, _guarded_pen)

        # F) Check remaining timeout budget (_to_ok) before retrying on 403/405
        _old_403_ra = (
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        if _ra is None or _ra <= 2.5:\n"
            "                            _did_429_retry = True\n"
            "                            _alts = [p for p in _IMPERSONATE_POOL if p != (_cur_imp or DEFAULT_IMPERSONATE)]\n"
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s',"
        )
        _new_403_ra = (
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        _req_to = kwargs.get('timeout')\n"
            "                        _to_ok = True\n"
            "                        if isinstance(_req_to, (int, float)) and not isinstance(_req_to, bool) and _req_to > 0:\n"
            "                            _to_ok = (_req_to - (response.elapsed.total_seconds() if getattr(response, 'elapsed', None) is not None else 0.0)) > (float(_ra if _ra is not None else 0.4) + 0.8)\n"
            "                        if _to_ok and (_ra is None or _ra <= 2.5):\n"
            "                            _did_429_retry = True\n"
            "                            _alts = [p for p in _IMPERSONATE_POOL if p != (_cur_imp or DEFAULT_IMPERSONATE)]\n"
            "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
            "                            self._logger.debug('Retrying %s after %s with profile %s',"
        )
        if _old_403_ra in out:
            out = out.replace(_old_403_ra, _new_403_ra, 1)

        # G) Percent-encode '#' inside proxy userinfo before urlsplit and reject non-empty fragments
        if "def _normalize_proxy_url(" not in out:
            _norm_fn = (
                "def _normalize_proxy_url(raw_url: str) -> str:\n"
                '    """Percent-encode `#` inside URL userinfo so urlsplit does not treat it as a fragment."""\n'
                '    _sep = raw_url.find("://")\n'
                "    if _sep == -1:\n"
                "        return raw_url\n"
                "    _auth_start = _sep + 3\n"
                "    _auth_end = len(raw_url)\n"
                "    for _delim in ('/', '?'):\n"
                "        _pos = raw_url.find(_delim, _auth_start)\n"
                "        if _pos != -1 and _pos < _auth_end:\n"
                "            _auth_end = _pos\n"
                "    _auth = raw_url[_auth_start:_auth_end]\n"
                '    _at = _auth.rfind("@")\n'
                '    if _at != -1 and "#" in _auth[:_at]:\n'
                '        _userinfo = _auth[:_at].replace("#", "%23")\n'
                "        return raw_url[:_auth_start] + _userinfo + _auth[_at:] + raw_url[_auth_end:]\n"
                "    return raw_url\n\n\n"
            )
            _pool_anchor_g = "def _get_proxy_pool() -> tuple[str, ...]:\n"
            if _pool_anchor_g in out:
                out = out.replace(_pool_anchor_g, _norm_fn + _pool_anchor_g, 1)
        _old_parse_g = (
            '            if "://" not in _item:\n'
            '                _item = "http://" + _item\n'
            "            try:\n"
            "                _parsed = _sxng_urlp.urlsplit(_item)\n"
            "                _ok_scheme = _parsed.scheme.lower() in _valid_schemes\n"
            "                _ok_host = bool(_parsed.hostname)\n"
            "                _ = _parsed.port\n"
            "            except ValueError:\n"
            "                continue\n"
            "            if not (_ok_scheme and _ok_host):\n"
            "                continue\n"
        )
        _new_parse_g = (
            '            if "://" not in _item:\n'
            '                _item = "http://" + _item\n'
            "            _item = _normalize_proxy_url(_item)\n"
            "            try:\n"
            "                _parsed = _sxng_urlp.urlsplit(_item)\n"
            "                _ok_scheme = _parsed.scheme.lower() in _valid_schemes\n"
            "                _ok_host = bool(_parsed.hostname)\n"
            "                _ok_frag = not _parsed.fragment\n"
            "                _ = _parsed.port\n"
            "            except ValueError:\n"
            "                continue\n"
            "            if not (_ok_scheme and _ok_host and _ok_frag):\n"
            "                continue\n"
        )
        if _old_parse_g in out:
            out = out.replace(_old_parse_g, _new_parse_g, 1)

        return out

    def _upgrade_v6(text: str) -> str:
        if marker_v6 in text or marker_v5 not in text:
            return text
        out = text.replace(marker_v5, marker_v6, 1)

        # 1) Expand conservative anti-bot challenge detection and scan 64KB on HTTP >= 400
        out = out.replace("        txt = _full[:32768]\n", "        txt = _full[:65536]\n", 1)
        _old_ch_tail = "    'Please verify you are a human',\n)"
        _new_ch_tail = (
            "    'Please verify you are a human',\n"
            "    'id=\"challenge-form\"',\n"
            "    'automated queries',\n"
            "    'are you a robot',\n"
            "    'verify you are not a robot',\n"
            "    'recaptcha/api.js',\n"
            ")"
        )
        if _old_ch_tail in out and "'id=\"challenge-form\"'" not in out:
            out = out.replace(_old_ch_tail, _new_ch_tail, 1)

        _old_h200_tail = "    ('captcha-delivery.com', 'dd='),\n)"
        _new_h200_tail = (
            "    ('captcha-delivery.com', 'dd='),\n"
            "    ('<form id=\"challenge-form\"', 'anomaly'),\n"
            "    ('automated queries', 'captcha'),\n"
            "    ('recaptcha/api.js', 'g-recaptcha'),\n"
            ")"
        )
        if _old_h200_tail in out and "('<form id=\"challenge-form\"', 'anomaly')" not in out:
            out = out.replace(_old_h200_tail, _new_h200_tail, 1)

        # 2) Remove TLS-profile rotation on 403/405/429/503 and fail fast on 403/405/challenges
        #    while preserving proxy pool penalization and single-retry egress rotation.
        #    Do NOT call await client.aclose() here: pooled AsyncClients may be shared concurrently.
        #    On 429/503 without a challenge page, retry at most once ONLY when the server sends Retry-After <= 2.5s.
        _v6_retry_block = (
            "                _hard_ch = _is_hard_challenge_response(response)\n"
            "                if response.status_code < 400 and not _hard_ch:\n"
            "                    _reward_proxy(getattr(client, '_sxng_proxy_url', None))\n"
            "                if response.status_code in (429, 503) or _hard_ch:\n"
            "                    _pool_on = len(_get_proxy_pool()) > 1\n"
            "                    self._cooldown_until = _sxng_net_time.monotonic() + (2.0 if _pool_on else 30.0)\n"
            "                    _cur_proxy = getattr(client, '_sxng_proxy_url', None)\n"
            "                    _switched_proxy = False\n"
            "                    if _cur_proxy and _pool_on and not _did_proxy_switch:\n"
            "                        _did_proxy_switch = True\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                        _switched_proxy = True\n"
            "                    elif _cur_proxy:\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                    if _hard_ch:\n"
            "                        if _switched_proxy:\n"
            "                            self._logger.debug('Rotated egress proxy after challenge for %s', url)\n"
            "                            await asyncio.sleep(_sxng_net_random.uniform(0.2, 0.5))\n"
            "                            continue\n"
            "                        return self.patch_response(response, do_raise_for_httperror)\n"
            "                    if not _did_429_retry:\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        _req_to = kwargs.get('timeout')\n"
            "                        _to_ok = True\n"
            "                        if isinstance(_req_to, (int, float)) and not isinstance(_req_to, bool) and _req_to > 0:\n"
            "                            _to_ok = (_req_to - (response.elapsed.total_seconds() if getattr(response, 'elapsed', None) is not None else 0.0)) > (float(_ra if _ra is not None else 0.4) + 0.8)\n"
            "                        if _to_ok and _ra is not None and _ra <= 2.5:\n"
            "                            _wait_s = min(_ra, 2.0) + _sxng_net_random.uniform(0.1, 0.35)\n"
            "                            _did_429_retry = True\n"
            "                            self._logger.debug('Retrying %s after %s honoring Retry-After (wait %.2fs)', url, response.status_code, _wait_s)\n"
            "                            if _switched_proxy:\n"
            "                                continue\n"
            "                            await asyncio.sleep(_wait_s)\n"
            "                            continue\n"
            "                    if _switched_proxy:\n"
            "                        self._logger.debug('Rotated egress proxy after %s for %s', response.status_code, url)\n"
            "                        await asyncio.sleep(_sxng_net_random.uniform(0.2, 0.5))\n"
            "                        continue\n"
            "                if response.status_code in (403, 405):\n"
            "                    _cur_proxy = getattr(client, '_sxng_proxy_url', None)\n"
            "                    if _cur_proxy and len(_get_proxy_pool()) > 1 and not _did_proxy_switch:\n"
            "                        _did_proxy_switch = True\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                        self._logger.debug('Rotated egress proxy after %s for %s', response.status_code, url)\n"
            "                        await asyncio.sleep(_sxng_net_random.uniform(0.15, 0.45))\n"
            "                        continue\n"
            "                    if _cur_proxy:\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                    return self.patch_response(response, do_raise_for_httperror)\n"
        )
        _start_anchor = "                _hard_ch = _is_hard_challenge_response(response)\n"
        _end_anchor = "                if self.is_valid_response(response) or retries <= 0:\n"
        _legacy_403_anchor = "                if response.status_code in (403, 405) and not _did_429_retry:\n"
        if _start_anchor in out and _end_anchor in out:
            _si = out.index(_start_anchor)
            _ei = out.index(_end_anchor, _si)
            out = out[:_si] + _v6_retry_block + out[_ei:]
        elif _legacy_403_anchor in out and _end_anchor in out:
            _si = out.index(_legacy_403_anchor)
            _ei = out.index(_end_anchor, _si)
            out = (
                out[:_si]
                + "                if response.status_code in (403, 405):\n"
                + "                    _cur_proxy = getattr(client, '_sxng_proxy_url', None)\n"
                + "                    if _cur_proxy and len(_get_proxy_pool()) > 1 and not _did_proxy_switch:\n"
                + "                        _did_proxy_switch = True\n"
                + "                        _penalize_proxy(_cur_proxy)\n"
                + "                        self._logger.debug('Rotated egress proxy after %s for %s', response.status_code, url)\n"
                + "                        await asyncio.sleep(_sxng_net_random.uniform(0.15, 0.45))\n"
                + "                        continue\n"
                + "                    if _cur_proxy:\n"
                + "                        _penalize_proxy(_cur_proxy)\n"
                + "                    return self.patch_response(response, do_raise_for_httperror)\n"
                + out[_ei:]
            )
        return out

    def _ensure_v6_proxy_pool(text: str) -> str:
        if marker_v6 not in text:
            return text
        if "_penalize_proxy(_cur_proxy)" in text:
            # Strip any legacy await client.aclose() inside the retry branch (F8-01).
            _start = "                _hard_ch = _is_hard_challenge_response(response)\n"
            _end = "                if self.is_valid_response(response) or retries <= 0:\n"
            if _start in text and _end in text:
                _si = text.index(_start)
                _ei = text.index(_end, _si)
                _branch = text[_si:_ei]
                _cleaned = _branch.replace("                        await client.aclose()\n", "")
                if _cleaned != _branch:
                    return text[:_si] + _cleaned + text[_ei:]
            return text
        _old_v6_block = (
            "                _hard_ch = _is_hard_challenge_response(response)\n"
            "                if response.status_code < 400 and not _hard_ch:\n"
            "                    _reward_proxy(getattr(client, '_sxng_proxy_url', None))\n"
            "                if response.status_code in (429, 503) or _hard_ch:\n"
            "                    self._cooldown_until = _sxng_net_time.monotonic() + 30.0\n"
            "                    if _hard_ch:\n"
            "                        return self.patch_response(response, do_raise_for_httperror)\n"
            "                    if not _did_429_retry:\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        _req_to = kwargs.get('timeout')\n"
            "                        _to_ok = True\n"
            "                        if isinstance(_req_to, (int, float)) and not isinstance(_req_to, bool) and _req_to > 0:\n"
            "                            _to_ok = (_req_to - (response.elapsed.total_seconds() if getattr(response, 'elapsed', None) is not None else 0.0)) > (float(_ra if _ra is not None else 0.4) + 0.8)\n"
            "                        if _to_ok and _ra is not None and _ra <= 2.5:\n"
            "                            _wait_s = min(_ra, 2.0) + _sxng_net_random.uniform(0.1, 0.35)\n"
            "                            _did_429_retry = True\n"
            "                            self._logger.debug('Retrying %s after %s honoring Retry-After (wait %.2fs)', url, response.status_code, _wait_s)\n"
            "                            await asyncio.sleep(_wait_s)\n"
            "                            continue\n"
            "                if response.status_code in (403, 405):\n"
            "                    return self.patch_response(response, do_raise_for_httperror)\n"
        )
        _new_v6_block = (
            "                _hard_ch = _is_hard_challenge_response(response)\n"
            "                if response.status_code < 400 and not _hard_ch:\n"
            "                    _reward_proxy(getattr(client, '_sxng_proxy_url', None))\n"
            "                if response.status_code in (429, 503) or _hard_ch:\n"
            "                    _pool_on = len(_get_proxy_pool()) > 1\n"
            "                    self._cooldown_until = _sxng_net_time.monotonic() + (2.0 if _pool_on else 30.0)\n"
            "                    _cur_proxy = getattr(client, '_sxng_proxy_url', None)\n"
            "                    _switched_proxy = False\n"
            "                    if _cur_proxy and _pool_on and not _did_proxy_switch:\n"
            "                        _did_proxy_switch = True\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                        _switched_proxy = True\n"
            "                    elif _cur_proxy:\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                    if _hard_ch:\n"
            "                        if _switched_proxy:\n"
            "                            self._logger.debug('Rotated egress proxy after challenge for %s', url)\n"
            "                            await asyncio.sleep(_sxng_net_random.uniform(0.2, 0.5))\n"
            "                            continue\n"
            "                        return self.patch_response(response, do_raise_for_httperror)\n"
            "                    if not _did_429_retry:\n"
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        _req_to = kwargs.get('timeout')\n"
            "                        _to_ok = True\n"
            "                        if isinstance(_req_to, (int, float)) and not isinstance(_req_to, bool) and _req_to > 0:\n"
            "                            _to_ok = (_req_to - (response.elapsed.total_seconds() if getattr(response, 'elapsed', None) is not None else 0.0)) > (float(_ra if _ra is not None else 0.4) + 0.8)\n"
            "                        if _to_ok and _ra is not None and _ra <= 2.5:\n"
            "                            _wait_s = min(_ra, 2.0) + _sxng_net_random.uniform(0.1, 0.35)\n"
            "                            _did_429_retry = True\n"
            "                            self._logger.debug('Retrying %s after %s honoring Retry-After (wait %.2fs)', url, response.status_code, _wait_s)\n"
            "                            if _switched_proxy:\n"
            "                                continue\n"
            "                            await asyncio.sleep(_wait_s)\n"
            "                            continue\n"
            "                    if _switched_proxy:\n"
            "                        self._logger.debug('Rotated egress proxy after %s for %s', response.status_code, url)\n"
            "                        await asyncio.sleep(_sxng_net_random.uniform(0.2, 0.5))\n"
            "                        continue\n"
            "                if response.status_code in (403, 405):\n"
            "                    _cur_proxy = getattr(client, '_sxng_proxy_url', None)\n"
            "                    if _cur_proxy and len(_get_proxy_pool()) > 1 and not _did_proxy_switch:\n"
            "                        _did_proxy_switch = True\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                        self._logger.debug('Rotated egress proxy after %s for %s', response.status_code, url)\n"
            "                        await asyncio.sleep(_sxng_net_random.uniform(0.15, 0.45))\n"
            "                        continue\n"
            "                    if _cur_proxy:\n"
            "                        _penalize_proxy(_cur_proxy)\n"
            "                    return self.patch_response(response, do_raise_for_httperror)\n"
        )
        return text.replace(_old_v6_block, _new_v6_block, 1) if _old_v6_block in text else text

    if marker_v6 in content:
        upgraded = _ensure_v6_proxy_pool(_ensure_v5_hardening(content))
        return "ALREADY_APPLIED" if upgraded == content else upgraded
    if marker_v5 in content:
        upgraded = _upgrade_v6(_ensure_v5_hardening(content))
        return "ALREADY_APPLIED" if upgraded == content else upgraded
    if marker_v4 in content:
        upgraded = _upgrade_v6(_ensure_v5_hardening(_upgrade_v5(content)))
        return "ALREADY_APPLIED" if upgraded == content else upgraded
    if marker_v3 in content:
        upgraded = _upgrade_v6(_ensure_v5_hardening(_upgrade_v5(_upgrade_v4(content))))
        return "ALREADY_APPLIED" if upgraded == content else upgraded
    if marker_v2 in content:
        upgraded = _upgrade_v6(_ensure_v5_hardening(_upgrade_v5(_upgrade_v4(_upgrade_v3(content)))))
        return "ALREADY_APPLIED" if upgraded == content else upgraded
    if marker_v1 in content:
        content = content.replace(marker_v1, marker, 1)
        content = content.replace(
            '        if "__cf_chl_jschl_tk__=" in txt or "__cf_chl_captcha_tk__=" in txt:\n            return True\n',
            '        if "__cf_chl_jschl_tk__=" in txt or "__cf_chl_captcha_tk__=" in txt:\n            return True\n'
            '        if "/cdn-cgi/challenge-platform/" in txt and "orchestrate/jsch/v1" in txt and "window._cf_chl_enter(" in txt:\n            return True\n',
            1,
        )
        content = content.replace(
            "                        and _cur_imp != 'none'\n",
            "                        and _cur_imp not in ('none', '')\n",
            1,
        )
        content = content.replace(
            "                            _did_429_retry = True\n                            await client.aclose()\n",
            "                            _did_429_retry = True\n",
            1,
        )
        content = content.replace(
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        if _ra is None or _ra <= 2.5:\n",
            "                        _ra = _parse_short_retry_after(response)\n"
            "                        _req_to = kwargs.get('timeout')\n"
            "                        _to_ok = True\n"
            "                        if isinstance(_req_to, (int, float)) and not isinstance(_req_to, bool) and _req_to > 0:\n"
            "                            _to_ok = (_req_to - (response.elapsed.total_seconds() if getattr(response, 'elapsed', None) is not None else 0.0)) > (float(_ra if _ra is not None else 0.4) + 0.8)\n"
            "                        if _to_ok and (_ra is None or _ra <= 2.5):\n",
            1,
        )
        return _upgrade_v6(_ensure_v5_hardening(_upgrade_v5(_upgrade_v4(_upgrade_v3(content)))))

    helper_block = f"""

{marker}
import random as _sxng_net_random
import time as _sxng_net_time

_IMPERSONATE_CANDIDATES = (
    "chrome",
    "chrome146",
    "chrome142",
    "chrome136",
    "firefox147",
    "firefox144",
    "safari184",
    "edge101",
)


def _get_impersonate_pool() -> tuple[str, ...]:
    try:
        from curl_cffi.requests import BrowserType
        avail = {{b.value for b in BrowserType}}
        pool = tuple(p for p in _IMPERSONATE_CANDIDATES if p == "chrome" or p in avail)
        return pool or ("chrome",)
    except Exception:
        return ("chrome",)


_IMPERSONATE_POOL: tuple[str, ...] = _get_impersonate_pool()


def _parse_short_retry_after(response: t.Any) -> float | None:
    try:
        hdr = response.headers.get("Retry-After") or response.headers.get("retry-after")
        if not hdr:
            return None
        s = str(hdr).strip()
        if s.isascii() and s.isdigit():
            if len(s) > 6:
                return 900.0
            return float(int(s))
        import datetime
        import email.utils
        dt = email.utils.parsedate_to_datetime(s)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return max(0.0, (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
    except Exception:
        pass
    return None


def _is_hard_challenge_response(response: t.Any) -> bool:
    try:
        txt = (response.text or "")[:8192]
        if '<span class="cf-error-code">1020</span>' in txt or '"https://www.google.com/recaptcha/' in txt:
            return True
        if "__cf_chl_jschl_tk__=" in txt or "__cf_chl_captcha_tk__=" in txt:
            return True
        if "/cdn-cgi/challenge-platform/" in txt and "orchestrate/jsch/v1" in txt and "window._cf_chl_enter(" in txt:
            return True
    except Exception:
        pass
    return False
"""

    updated = content
    # Inject slots for per-network cooldown pacing
    if "'_cooldown_until'" not in updated:
        updated = updated.replace(
            "        '_logger',\n    )",
            "        '_logger',\n        '_cooldown_until',\n        '_last_request_at',\n    )",
            1,
        )
    if "self._cooldown_until" not in updated:
        updated = updated.replace(
            "        self._clients = {}\n",
            "        self._clients = {}\n        self._cooldown_until = 0.0\n        self._last_request_at = 0.0\n",
            1,
        )

    # Inject helper block before Network class
    cls_anchor = "@t.final\nclass Network:"
    if cls_anchor in updated:
        updated = updated.replace(cls_anchor, helper_block + "\n\n" + cls_anchor, 1)
    else:
        m_cls = re.search(r"(?m)^(class Network\b)", updated)
        if not m_cls:
            return content
        updated = updated[: m_cls.start()] + helper_block + "\n\n" + updated[m_cls.start() :]

    # Enhance call_client with light cooldown pacing and single smart 429/503 retry + profile rotation
    old_call = (
        "        while retries >= 0:  # pragma: no cover\n"
        "            client = await self.get_client(**kwargs_clients)\n"
        "            try:\n"
        "                method = method.upper()\n"
        "                if stream:\n"
        "                    return client.stream(method, url, **kwargs)\n"
        "\n"
        "                response = await client.request(method, url, **kwargs)\n"
        "                if sxng_debug:\n"
        "                    await self.log_response(response)\n"
        "                if self.is_valid_response(response) or retries <= 0:\n"
        "                    return self.patch_response(response, do_raise_for_httperror)\n"
        "                await client.aclose()\n"
    )
    new_call = (
        "        _did_429_retry = False\n"
        "        while retries >= 0:  # pragma: no cover\n"
        "            _now_m = _sxng_net_time.monotonic()\n"
        "            if _now_m < getattr(self, '_cooldown_until', 0.0):\n"
        "                _gap = _now_m - getattr(self, '_last_request_at', 0.0)\n"
        "                if _gap < 0.35:\n"
        "                    await asyncio.sleep(_sxng_net_random.uniform(0.25, 0.55))\n"
        "            self._last_request_at = _sxng_net_time.monotonic()\n"
        "            client = await self.get_client(**kwargs_clients)\n"
        "            try:\n"
        "                method = method.upper()\n"
        "                if stream:\n"
        "                    return client.stream(method, url, **kwargs)\n"
        "\n"
        "                response = await client.request(method, url, **kwargs)\n"
        "                if sxng_debug:\n"
        "                    await self.log_response(response)\n"
        "                if response.status_code in (429, 503):\n"
        "                    self._cooldown_until = _sxng_net_time.monotonic() + 30.0\n"
        "                    _cur_imp = kwargs_clients.get('impersonate')\n"
        "                    if (\n"
        "                        not _did_429_retry\n"
        "                        and _cur_imp not in ('none', '')\n"
        "                        and len(_IMPERSONATE_POOL) > 1\n"
        "                        and not _is_hard_challenge_response(response)\n"
        "                    ):\n"
        "                        _ra = _parse_short_retry_after(response)\n"
        "                        _req_to = kwargs.get('timeout')\n"
        "                        _to_ok = True\n"
        "                        if isinstance(_req_to, (int, float)) and not isinstance(_req_to, bool) and _req_to > 0:\n"
        "                            _to_ok = (_req_to - (response.elapsed.total_seconds() if getattr(response, 'elapsed', None) is not None else 0.0)) > (float(_ra if _ra is not None else 0.4) + 0.8)\n"
        "                        if _to_ok and (_ra is None or _ra <= 2.5):\n"
        "                            _wait_s = min(_ra if _ra is not None else 0.4, 2.0) + _sxng_net_random.uniform(0.1, 0.45)\n"
        "                            _did_429_retry = True\n"
        "                            _alts = [p for p in _IMPERSONATE_POOL if p != (_cur_imp or DEFAULT_IMPERSONATE)]\n"
        "                            kwargs_clients['impersonate'] = _sxng_net_random.choice(_alts)\n"
        "                            self._logger.debug('Retrying %s after %s with profile %s (wait %.2fs)', url, response.status_code, kwargs_clients['impersonate'], _wait_s)\n"
        "                            await asyncio.sleep(_wait_s)\n"
        "                            continue\n"
        "                if self.is_valid_response(response) or retries <= 0:\n"
        "                    return self.patch_response(response, do_raise_for_httperror)\n"
        "                await client.aclose()\n"
    )
    if old_call in updated:
        updated = updated.replace(old_call, new_call, 1)

    updated = _upgrade_v6(_ensure_v5_hardening(_upgrade_v5(_upgrade_v4(_upgrade_v3(updated)))))
    return "ALREADY_APPLIED" if updated == content else updated


# --- Patch 21: search/__init__.py & results.py (native query-relevance score boost) ---
def patch_search_query_attach(content: str, path: str) -> str:
    """Attach search_query.query to ResultContainer for relevance-aware ranking."""
    marker = "self.result_container._query = search_query.query"
    if marker in content:
        return "ALREADY_APPLIED"
    target = "        self.result_container: ResultContainer = ResultContainer()\n"
    if target not in content:
        return content
    return content.replace(target, target + f"        {marker}\n", 1)


def patch_results_relevance_boost(content: str, path: str) -> str:
    """Apply fast zero-dep query-relevance multiplier [0.82, 1.35] in ResultContainer.close()."""
    marker_v1 = "# --- SXNG Query Relevance Boost ---"
    marker = "# --- SXNG Query Relevance Boost v2 ---"
    if marker in content and "_SXNG_JP_STOP_PHRASES" in content and r"[a-z0-9_+#.-]{1,}" in content:
        return "ALREADY_APPLIED"
    if marker in content and ("_SXNG_JP_STOP_PHRASES" not in content or r"[a-z0-9_+#.-]{1,}" not in content):
        content = content.replace(
            '_SXNG_WORD_RE = _sxng_rel_re.compile(r"[a-z0-9_+#.-]{2,}")',
            '_SXNG_WORD_RE = _sxng_rel_re.compile(r"[a-z0-9_+#.-]{1,}")\n_SXNG_JP_STOP_PHRASES = ("について",)',
            1,
        )
        content = content.replace(
            "    for w in _SXNG_WORD_RE.findall(non_cjk):\n"
            '        w = w.strip(".-_") or w\n'
            "        if w and w not in _SXNG_STOP:\n"
            "            toks.add(w)\n",
            "    for w in _SXNG_WORD_RE.findall(non_cjk):\n"
            '        w = w.strip(".-_") or w\n'
            "        if not w or w in _SXNG_STOP:\n"
            "            continue\n"
            '        if len(w) == 1 and w not in ("c", "r", "d", "v", "q") and not w.isdigit():\n'
            "            continue\n"
            "        toks.add(w)\n",
            1,
        )
        content = content.replace(
            "    for block in _SXNG_CJK_RE.findall(norm):\n",
            "    for _raw_block in _SXNG_CJK_RE.findall(norm):\n"
            "        _sub_blocks = [_raw_block]\n"
            "        for _phrase in _SXNG_JP_STOP_PHRASES:\n"
            "            _next_blocks = []\n"
            "            for _sb in _sub_blocks:\n"
            "                _next_blocks.extend(_part for _part in _sb.split(_phrase) if _part)\n"
            "            _sub_blocks = _next_blocks\n"
            "        for block in _sub_blocks:\n",
            1,
        )
        # Indent body of `for block in _sub_blocks:` once
        content = content.replace(
            "        for block in _sub_blocks:\n"
            "        n = len(block)\n"
            "        if n == 1:\n"
            "            if block not in _SXNG_STOP:\n"
            "                toks.add(block)\n"
            "        else:\n"
            "            for i in range(n - 1):\n"
            "                bg = block[i : i + 2]\n"
            "                if bg not in _SXNG_STOP:\n"
            "                    toks.add(bg)\n",
            "        for block in _sub_blocks:\n"
            "            n = len(block)\n"
            "            if n == 1:\n"
            "                if block not in _SXNG_STOP:\n"
            "                    toks.add(block)\n"
            "            else:\n"
            "                for i in range(n - 1):\n"
            "                    bg = block[i : i + 2]\n"
            "                    if bg not in _SXNG_STOP:\n"
            "                        toks.add(bg)\n",
            1,
        )
        return content
    if marker_v1 in content:
        content = content.replace(marker_v1, marker, 1)
        content = content.replace(
            '    title = _sxng_rel_ud.normalize("NFKC", str(result.get("title") or "")).lower()\n'
            '    url_raw = _sxng_rel_ud.normalize("NFKC", str(result.get("url") or "")).lower()\n'
            '    snippet = _sxng_rel_ud.normalize("NFKC", str(result.get("content") or "")).lower()\n',
            "    def _rf(_n: str) -> t.Any:\n"
            '        return (result.get(_n) if isinstance(result, dict) else getattr(result, _n, "")) or ""\n'
            '    title = _sxng_rel_ud.normalize("NFKC", str(_rf("title"))).lower()\n'
            '    url_raw = _sxng_rel_ud.normalize("NFKC", str(_rf("url"))).lower()\n'
            '    snippet = _sxng_rel_ud.normalize("NFKC", str(_rf("content"))).lower()\n',
            1,
        )
        content = content.replace(
            "                except Exception:\n                    pass\n",
            "                except Exception as _rel_exc:\n"
            "                    log.debug('relevance boost failed: %s', _rel_exc)\n",
            1,
        )
        return content

    helper = f"""

{marker}
import re as _sxng_rel_re
import unicodedata as _sxng_rel_ud

_SXNG_STOP = frozenset({{
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with", "by", "at",
    "is", "are", "was", "were", "be", "how", "what", "why", "when", "where", "which",
    "i", "の", "に", "は", "を", "が", "で", "て", "と", "も", "へ", "や", "から", "について",
}})
_SXNG_CJK_RE = _sxng_rel_re.compile(r"[\\u3040-\\u30ff\\u3400-\\u4dbf\\u4e00-\\u9fff\\uac00-\\ud7af]+")
_SXNG_WORD_RE = _sxng_rel_re.compile(r"[a-z0-9_+#.-]{{1,}}")
_SXNG_JP_STOP_PHRASES = ("について",)


def _sxng_rel_tokens(text: str) -> set[str]:
    if not text:
        return set()
    norm = _sxng_rel_ud.normalize("NFKC", str(text)).lower()
    toks: set[str] = set()
    non_cjk = _SXNG_CJK_RE.sub(" ", norm)
    for w in _SXNG_WORD_RE.findall(non_cjk):
        w = w.strip(".-_") or w
        if not w or w in _SXNG_STOP:
            continue
        if len(w) == 1 and w not in ("c", "r", "d", "v", "q") and not w.isdigit():
            continue
        toks.add(w)
    for _raw_block in _SXNG_CJK_RE.findall(norm):
        _sub_blocks = [_raw_block]
        for _phrase in _SXNG_JP_STOP_PHRASES:
            _next_blocks = []
            for _sb in _sub_blocks:
                _next_blocks.extend(_part for _part in _sb.split(_phrase) if _part)
            _sub_blocks = _next_blocks
        for block in _sub_blocks:
            n = len(block)
            if n == 1:
                if block not in _SXNG_STOP:
                    toks.add(block)
            else:
                for i in range(n - 1):
                    bg = block[i : i + 2]
                    if bg not in _SXNG_STOP:
                        toks.add(bg)
    return toks


def _compute_result_relevance_multiplier(query: str, result: t.Any) -> float:
    q_norm = _sxng_rel_ud.normalize("NFKC", query or "").strip().lower()
    q_tokens = _sxng_rel_tokens(q_norm)
    if not q_tokens:
        return 1.0
    def _rf(_n: str) -> t.Any:
        return (result.get(_n) if isinstance(result, dict) else getattr(result, _n, "")) or ""

    title = _sxng_rel_ud.normalize("NFKC", str(_rf("title"))).lower()
    url_raw = _sxng_rel_ud.normalize("NFKC", str(_rf("url"))).lower()
    snippet = _sxng_rel_ud.normalize("NFKC", str(_rf("content"))).lower()
    path_part = url_raw.split("?", 1)[0].split("#", 1)[0]
    t_tokens = _sxng_rel_tokens(title)
    u_tokens = _sxng_rel_tokens(_sxng_rel_re.sub(r"[/_.-]+", " ", path_part))
    s_tokens = _sxng_rel_tokens(snippet[:600])
    all_tokens = t_tokens | u_tokens | s_tokens
    overlap = len(q_tokens & all_tokens)
    if overlap == 0:
        return 0.82
    coverage = overlap / len(q_tokens)
    title_cov = len(q_tokens & t_tokens) / len(q_tokens)
    url_cov = len(q_tokens & u_tokens) / len(q_tokens)
    mult = 0.88 + 0.16 * coverage + 0.12 * title_cov + 0.04 * url_cov
    if len(q_norm) >= 3 and q_norm in title:
        mult += 0.15
    return max(0.82, min(1.35, mult))
"""

    updated = content
    m_calc = re.search(r"(?m)^(class ResultContainer\b)", updated)
    if not m_calc:
        return content
    updated = updated[: m_calc.start()] + helper + "\n\n" + updated[m_calc.start() :]

    old_close = (
        "        for result in self.main_results_map.values():\n"
        "            result.score = calculate_score(result, result.priority)\n"
    )
    new_close = (
        "        _rel_q = getattr(self, '_query', '')\n"
        "        for result in self.main_results_map.values():\n"
        "            _base_score = calculate_score(result, result.priority)\n"
        "            if _rel_q:\n"
        "                try:\n"
        "                    _base_score *= _compute_result_relevance_multiplier(_rel_q, result)\n"
        "                except Exception as _rel_exc:\n"
        "                    log.debug('relevance boost failed: %s', _rel_exc)\n"
        "            result.score = _base_score\n"
    )
    if old_close not in updated:
        return content
    updated = updated.replace(old_close, new_close, 1)
    return updated


# --- Patch 22-24: engine resilience for Brave, Mojeek and Qwant ---
def patch_brave_engine(content: str, path: str) -> str:
    """Force HTTP/2 for Brave and drop broken relative/empty-host URLs (e.g. /go/v1/...)."""
    marker = "# --- SXNG Brave invalid URL filter ---"
    old_unguarded_split = (
        '        _u = _sxng_urlsplit(str(getattr(_item, "url", "") or "").strip())\n'
        '        if _u.scheme.lower() in ("http", "https") and _u.hostname:\n'
        "            results.add(_item)\n"
    )
    new_guarded_split = (
        "        try:\n"
        '            _u = _sxng_urlsplit(str(getattr(_item, "url", "") or "").strip())\n'
        "        except ValueError:\n"
        "            continue\n"
        '        if _u.scheme.lower() in ("http", "https") and _u.hostname:\n'
        "            results.add(_item)\n"
    )
    has_h2 = "enable_http3 = False" in content
    has_parse_fn = "def _parse_results(" in content
    has_guarded_split = "except ValueError:\n            continue\n" in content
    if has_h2 and (not has_parse_fn or (marker in content and has_guarded_split)):
        return "ALREADY_APPLIED"
    updated = content
    if "enable_http3 = True" in updated:
        updated = updated.replace(
            "enable_http3 = True",
            "enable_http3 = False  # SXNG Windows: HTTP/3 triggers Brave 405/429; HTTP/2 succeeds",
            1,
        )
    if has_parse_fn and marker not in updated:
        old_loop = (
            '    json_results: list[dict[str, t.Any]] = json_resp["results"]\n'
            "    for result in json_results:\n"
            "        results.add(parse_func(result))\n"
        )
        new_loop = (
            "    " + marker + "\n"
            "    from urllib.parse import urlsplit as _sxng_urlsplit\n"
            '    json_results: list[dict[str, t.Any]] = json_resp["results"]\n'
            "    for result in json_results:\n"
            "        _item = parse_func(result)\n" + new_guarded_split
        )
        if old_loop in updated:
            updated = updated.replace(old_loop, new_loop, 1)
    elif has_parse_fn and marker in updated and old_unguarded_split in updated:
        updated = updated.replace(old_unguarded_split, new_guarded_split, 1)
    return "ALREADY_APPLIED" if updated == content else updated


def patch_mojeek_engine(content: str, path: str) -> str:
    """Fix missing logger import and classify IP-level 403 with a long cooldown."""
    marker = "# --- SXNG Mojeek anti-bot 403 handling ---"
    if (
        marker in content
        and "if resp.status_code >= 400:" in content
        and "SearxEngineAccessDeniedException" in content
        and re.search(r"(?m)^from searx\.exceptions import .*\bSearxEngineAccessDeniedException\b", content)
    ):
        return "ALREADY_APPLIED"
    updated = content
    if "from searx import logger\n" not in updated:
        anchor = "from searx.enginelib import EngineCache\n"
        if anchor not in updated:
            return content
        updated = updated.replace(anchor, "from searx import logger\n" + anchor, 1)
    if not re.search(r"(?m)^from searx\.exceptions import .*\bSearxEngineAccessDeniedException\b", updated):
        exc_re = re.compile(r"(?m)^(from searx\.exceptions import [^\r\n]+)$")
        if exc_re.search(updated):
            updated = exc_re.sub(r"\1, SearxEngineAccessDeniedException", updated, count=1)
        else:
            logger.warning("Could not import SearxEngineAccessDeniedException in %s", path)
            return content
    if marker in updated:
        updated = updated.replace("    if resp.status_code >= 300:\n", "    if resp.status_code >= 400:\n", 1)
        return updated if updated != content else "ALREADY_APPLIED"
    old_req = '    params["url"] = f"{base_url}/search?{urlencode(args)}"\n'
    new_req = '    params["raise_for_httperror"] = False\n' + old_req
    if old_req in updated and 'params["raise_for_httperror"] = False' not in updated:
        updated = updated.replace(old_req, new_req, 1)
    old_resp = 'def response(resp: "SXNG_Response") -> EngineResults:\n    dom = resp.html()\n'
    new_resp = (
        'def response(resp: "SXNG_Response") -> EngineResults:\n'
        "    " + marker + "\n"
        "    if resp.status_code >= 400:\n"
        '        if resp.status_code == 403 and "automated queries" in (resp.text or ""):\n'
        '            CACHE.set("chllg", None)\n'
        "            raise SearxEngineAccessDeniedException(suspended_time=3600)\n"
        "        from searx.network import raise_for_httperror\n"
        "        raise_for_httperror(resp)\n"
        "    dom = resp.html()\n"
    )
    if old_resp not in updated:
        return content
    updated = updated.replace(old_resp, new_resp, 1)
    return updated if updated != content else "ALREADY_APPLIED"


def patch_duckduckgo_captcha(content: str, path: str) -> str:
    """Honor configured CAPTCHA cooldown and attach resp instead of suspended_time=0."""
    marker = "# SXNG: honor configured CAPTCHA cooldown"
    if marker in content:
        return "ALREADY_APPLIED"
    old_block = (
        "    if is_ddg_captcha(doc):\n"
        "        # set suspend time to zero is OK --> ddg does not block the IP\n"
        "        raise SearxEngineCaptchaException(suspended_time=0, message=f\"CAPTCHA ({params['data'].get('kl')})\")\n"
    )
    new_block = (
        "    if is_ddg_captcha(doc):\n"
        "        " + marker + "\n"
        "        _exc = SearxEngineCaptchaException(suspended_time=None, message=f\"CAPTCHA ({params['data'].get('kl')})\")\n"
        "        _exc.response = resp\n"
        "        raise _exc\n"
    )
    if old_block in content:
        return content.replace(old_block, new_block, 1)
    alt = "raise SearxEngineCaptchaException(suspended_time=0, message=f\"CAPTCHA ({params['data'].get('kl')})\")"
    if alt in content:
        return content.replace(
            alt,
            f"{marker}\n        _exc = SearxEngineCaptchaException(suspended_time=None, message=f\"CAPTCHA ({{params['data'].get('kl')}})\")\n        _exc.response = resp\n        raise _exc",
            1,
        )
    return "ALREADY_APPLIED" if "suspended_time=0" not in content else content


def patch_qwant_engine(content: str, path: str) -> str:
    """Invalidate stale DataDome cookies on 403 and back off longer for IP blocks."""
    marker = "# --- SXNG Qwant DataDome recovery ---"
    if marker in content:
        return "ALREADY_APPLIED"
    old = "        if resp.status_code == 403:\n            raise SearxEngineAccessDeniedException()\n"
    new = (
        "        if resp.status_code == 403:\n"
        "            " + marker + "\n"
        '            CACHE.set("datadome", None)\n'
        "            raise SearxEngineAccessDeniedException(suspended_time=1800)\n"
    )
    if old not in content:
        return content
    return content.replace(old, new, 1)


PATCH_SPECS = [
    PatchSpec(
        name="valkeydb_pwd",
        target_path=os.path.join(SITE_PACKAGES, "searx", "valkeydb.py"),
        description="valkeydb.py (Windows pwd compatibility)",
        patch_func=patch_valkeydb,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            "import pwd",
            "_pw = pwd.getpwuid(os.getuid())",
        ],
        diagnostic_hint="Unix pwd module is not available on Windows. Valkey DB initialization must use _windows_safe_current_user().",
    ),
    PatchSpec(
        name="webutils_windows_paths",
        target_path=os.path.join(SITE_PACKAGES, "searx", "webutils.py"),
        description="webutils.py (normalize Windows paths)",
        patch_func=patch_webutils_windows_paths,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            "file_list.append(str(f.relative_to(static_path)))",
            "result_templates.add(f)",
        ],
        diagnostic_hint="File paths in static and template lookups must use forward slashes on Windows.",
    ),
    PatchSpec(
        name="webapp_json_handler",
        target_path=os.path.join(SITE_PACKAGES, "searx", "webapp.py"),
        description="webapp.py (json_lite handler & Windows loop policy)",
        patch_func=patch_webapp_json_handler,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            "output_format == 'json'",
            "WindowsSelectorEventLoopPolicy",
        ],
        diagnostic_hint="Curl_cffi requires WindowsSelectorEventLoopPolicy, and json_lite must be handled in index_error and search output.",
    ),
    PatchSpec(
        name="settings_defaults_json_lite",
        target_path=os.path.join(SITE_PACKAGES, "searx", "settings_defaults.py"),
        description="settings_defaults.py (json_lite format)",
        patch_func=patch_settings_defaults,
        severity=PatchSeverity.FEATURE,
        required_file=True,
        expected_anchors=["OUTPUT_FORMATS"],
        diagnostic_hint="OUTPUT_FORMATS list must include 'json_lite' to allow lightweight agent search output.",
    ),
    PatchSpec(
        name="webutils_json_lite",
        target_path=os.path.join(SITE_PACKAGES, "searx", "webutils.py"),
        description="webutils.py (get_json_lite_response)",
        patch_func=patch_webutils,
        severity=PatchSeverity.FEATURE,
        required_file=True,
        expected_anchors=["def get_themes"],
        diagnostic_hint="Injects get_json_lite_response serializer function into searx/webutils.py.",
    ),
    PatchSpec(
        name="webapp_scrape_route",
        target_path=os.path.join(SITE_PACKAGES, "searx", "webapp.py"),
        description="webapp.py (/scrape endpoint)",
        patch_func=patch_webapp_scrape_route,
        severity=PatchSeverity.FEATURE,
        required_file=True,
        expected_anchors=["@app.route('/search'", "def search"],
        diagnostic_hint="Injects /scrape SSRF-protected endpoint for AI coding agents into searx/webapp.py.",
    ),
    PatchSpec(
        name="webapp_ai_webui",
        target_path=os.path.join(SITE_PACKAGES, "searx", "webapp.py"),
        description="webapp.py (AI WebUI & /deep_search integration)",
        patch_func=patch_webapp_ai_webui,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            "def run(",
            "@app.route('/search'",
        ],
        diagnostic_hint="Registers /ai AI Studio and unified search endpoints in searx/webapp.py.",
    ),
    PatchSpec(
        name="online_captcha",
        target_path=os.path.join(SITE_PACKAGES, "searx", "search", "processors", "online.py"),
        description="search/processors/online.py (Retry-After + CAPTCHA logging)",
        patch_func=patch_online_captcha,
        severity=PatchSeverity.FEATURE,
        required_file=True,
        expected_anchors=[
            "from .abstract import",
            "SearxEngineCaptchaException",
        ],
        diagnostic_hint="Parses HTTP Retry-After header and logs engine suspension times.",
    ),
    PatchSpec(
        name="raise_for_httperror",
        target_path=os.path.join(SITE_PACKAGES, "searx", "network", "raise_for_httperror.py"),
        description="network/raise_for_httperror.py (Retry-After attach + generic anti-bot page detection)",
        patch_func=patch_raise_for_httperror,
        severity=PatchSeverity.FEATURE,
        required_file=True,
        expected_anchors=["def raise_for_httperror(", "if resp.status_code and resp.status_code >= 400:"],
        diagnostic_hint="Attaches response object to SearxEngine* exceptions so online.py can inspect Retry-After headers.",
    ),
    PatchSpec(
        name="search_html_accessibility",
        target_path=os.path.join(SITE_PACKAGES, "searx", "templates", "simple", "search.html"),
        description="templates/simple/search.html (accessible search label)",
        patch_func=patch_simple_search_accessibility,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        expected_anchors=['id="q"'],
        diagnostic_hint="Adds aria-label to simple theme primary search input.",
    ),
    PatchSpec(
        name="simple_search_html_accessibility",
        target_path=os.path.join(SITE_PACKAGES, "searx", "templates", "simple", "simple_search.html"),
        description="templates/simple/simple_search.html (accessible search label)",
        patch_func=patch_simple_search_accessibility,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        expected_anchors=['id="q"'],
        diagnostic_hint="Adds aria-label to simple_search.html input.",
    ),
    PatchSpec(
        name="cookies_html_accessibility",
        target_path=os.path.join(SITE_PACKAGES, "searx", "templates", "simple", "preferences", "cookies.html"),
        description="templates/simple/preferences/cookies.html (accessible hash input label)",
        patch_func=patch_preferences_accessibility,
        severity=PatchSeverity.OPTIONAL,
        required_file=False,
        expected_anchors=['id="pref-hash-input"'],
        diagnostic_hint="Adds aria-label to preferences cookies hash input.",
    ),
    PatchSpec(
        name="simple_base_ai_webui",
        target_path=os.path.join(SITE_PACKAGES, "searx", "templates", "simple", "base.html"),
        description="templates/simple/base.html (AI Workspace navigation & embed assets)",
        patch_func=patch_simple_base_ai_webui,
        severity=PatchSeverity.FEATURE,
        required_file=False,
        expected_anchors=["</body>"],
        diagnostic_hint="Injects AI Workspace navigation link and embed scripts into base.html.",
    ),
    PatchSpec(
        name="simple_index_ai_webui",
        target_path=os.path.join(SITE_PACKAGES, "searx", "templates", "simple", "index.html"),
        description="templates/simple/index.html (AI Quick Actions bar)",
        patch_func=patch_simple_index_ai_webui,
        severity=PatchSeverity.FEATURE,
        required_file=False,
        expected_anchors=["<h1>SearXNG</h1>"],
        diagnostic_hint="Injects AI Quick Actions bar into index.html.",
    ),
    PatchSpec(
        name="simple_results_ai_webui",
        target_path=os.path.join(SITE_PACKAGES, "searx", "templates", "simple", "results.html"),
        description="templates/simple/results.html (AI Agent Toolkit bar)",
        patch_func=patch_simple_results_ai_webui,
        severity=PatchSeverity.FEATURE,
        required_file=False,
        expected_anchors=['<div id="results" class="{{ only_template }}">'],
        diagnostic_hint="Injects AI Agent Toolkit bar into results.html.",
    ),
    PatchSpec(
        name="engines_init",
        target_path=os.path.join(SITE_PACKAGES, "searx", "engines", "__init__.py"),
        description="engines/__init__.py (restore disabled-engine behavior)",
        patch_func=patch_engines_init,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        diagnostic_hint="Removes legacy disabled engine short-circuit in engines/__init__.py.",
    ),
    PatchSpec(
        name="engines_fast_load",
        target_path=os.path.join(SITE_PACKAGES, "searx", "engines", "__init__.py"),
        description="engines/__init__.py (fast-path skip inactive & unconfigured onion engines)",
        patch_func=patch_engines_fast_load,
        severity=PatchSeverity.FEATURE,
        required_file=True,
        expected_anchors=[
            "def load_engine",
        ],
        diagnostic_hint="Skips loading inactive modules and unconfigured onion engines to accelerate startup.",
    ),
    PatchSpec(
        name="processors_init",
        target_path=os.path.join(SITE_PACKAGES, "searx", "search", "processors", "__init__.py"),
        description="search/processors/__init__.py (restore disabled-engine behavior)",
        patch_func=patch_processors_init,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        diagnostic_hint="Removes legacy disabled engine skip in search/processors/__init__.py.",
    ),
    PatchSpec(
        name="google_captcha",
        target_path=os.path.join(SITE_PACKAGES, "searx", "engines", "google.py"),
        description="engines/google.py (CAPTCHA false-positive fix)",
        patch_func=patch_google_captcha,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        diagnostic_hint="Mitigates CAPTCHA false positives in google.py 302 redirects.",
    ),
    PatchSpec(
        name="sogou_captcha",
        target_path=os.path.join(SITE_PACKAGES, "searx", "engines", "sogou.py"),
        description="engines/sogou.py (robust CAPTCHA detection)",
        patch_func=patch_sogou_captcha,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        diagnostic_hint="Robust detection of sogou antispider/captcha blocks.",
    ),
    PatchSpec(
        name="abstract_suspend",
        target_path=os.path.join(SITE_PACKAGES, "searx", "search", "processors", "abstract.py"),
        description="search/processors/abstract.py (restore configured suspension times)",
        patch_func=patch_abstract_suspend,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        diagnostic_hint="Removes legacy global cap in abstract.py.",
    ),
    PatchSpec(
        name="settings_yml_suspended_times",
        target_path=os.path.join(SITE_PACKAGES, "searx", "settings.yml"),
        description="searx/settings.yml (reduce suspended_times defaults)",
        patch_func=patch_settings_yml,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        diagnostic_hint="Reduces default engine suspension times in searx/settings.yml.",
    ),
    PatchSpec(
        name="config_settings_yml_suspended_times",
        target_path=os.path.join(REPO_ROOT, "config", "settings.yml"),
        description="config/settings.yml (reduce suspended_times)",
        patch_func=patch_config_settings_yml,
        severity=PatchSeverity.OPTIONAL,
        required_file=False,
        diagnostic_hint="Reduces suspension times in user config/settings.yml while preserving custom overrides.",
    ),
    PatchSpec(
        name="config_settings_yml_json_lite_format",
        target_path=os.path.join(REPO_ROOT, "config", "settings.yml"),
        description="config/settings.yml (enable json_lite format)",
        patch_func=patch_config_settings_yml_json_lite_format,
        severity=PatchSeverity.FEATURE,
        required_file=False,
        diagnostic_hint="Adds json_lite to search.formats in an existing user config/settings.yml.",
    ),
    PatchSpec(
        name="preferences_validation",
        target_path=os.path.join(SITE_PACKAGES, "searx", "preferences.py"),
        description="preferences.py (safe category validation & non-fatal parse_dict)",
        patch_func=patch_preferences_validation,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            "class MultipleChoiceSetting",
            "def parse_dict",
        ],
        diagnostic_hint="Ensures MultipleChoiceSetting filters valid selections and parse_dict handles ValidationException gracefully.",
    ),
    PatchSpec(
        name="webadapter_categories",
        target_path=os.path.join(SITE_PACKAGES, "searx", "webadapter.py"),
        description="webadapter.py (safe categories lookup)",
        patch_func=patch_webadapter_categories,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            "def get_engineref_from_category_list",
        ],
        diagnostic_hint="Safely looks up engine categories using .get() to prevent KeyError on unconfigured categories.",
    ),
    PatchSpec(
        name="webapp_preferences_validation",
        target_path=os.path.join(SITE_PACKAGES, "searx", "webapp.py"),
        description="webapp.py (tab categories in Preferences & safe pre_request)",
        patch_func=patch_webapp_preferences_validation,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            "preferences = Preferences",
        ],
        diagnostic_hint="Includes categories_as_tabs in Preferences choices and catches ValidationException gracefully.",
    ),
    PatchSpec(
        name="settings_loader_quotes",
        target_path=os.path.join(SITE_PACKAGES, "searx", "settings_loader.py"),
        description="settings_loader.py (quoted and whitespace-padded SEARXNG_SETTINGS_PATH)",
        patch_func=patch_settings_loader,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            'os.environ.get("SEARXNG_SETTINGS_PATH"',
            "get_user_cfg_folder",
            "load_settings",
        ],
        diagnostic_hint="Ensures SEARXNG_SETTINGS_PATH strips quotes and whitespace in get_user_cfg_folder and load_settings.",
    ),
    PatchSpec(
        name="autocomplete_timeout",
        target_path=os.path.join(SITE_PACKAGES, "searx", "autocomplete.py"),
        description="autocomplete.py (timeout enforcement & exception resilience)",
        patch_func=patch_autocomplete_timeout,
        severity=PatchSeverity.CRITICAL,
        required_file=True,
        expected_anchors=[
            "def update_kwargs(",
            "def get(",
            "def post(",
            "SearxEngineResponseException",
        ],
        diagnostic_hint="Ensures autocompleter passes explicit timeout to get/post to prevent request thread hangs.",
    ),
    PatchSpec(
        name="limiter_windows_path",
        target_path=os.path.join(SITE_PACKAGES, "searx", "limiter.py"),
        description="limiter.py (repo config/limiter.toml fallback on Windows)",
        patch_func=patch_limiter_windows_path,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        expected_anchors=[
            "def get_cfg()",
            "limiter.toml",
        ],
        diagnostic_hint="Uses repository config/limiter.toml when /etc/searxng/limiter.toml does not exist on Windows.",
    ),
    PatchSpec(
        name="webapp_lightweight_runtime",
        target_path=os.path.join(SITE_PACKAGES, "searx", "webapp.py"),
        description="webapp.py (PEP 810 lazy imports & post-init gc.freeze)",
        patch_func=patch_webapp_lightweight_runtime,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        diagnostic_hint="Defers heavy startup imports with Python 3.15 lazy imports and freezes startup objects.",
    ),
    PatchSpec(
        name="network_resilience",
        target_path=os.path.join(SITE_PACKAGES, "searx", "network", "network.py"),
        description="network/network.py (429/503 smart retry & impersonation rotation)",
        patch_func=patch_network_resilience,
        severity=PatchSeverity.FEATURE,
        required_file=True,
        expected_anchors=["class Network:", "async def call_client("],
        diagnostic_hint="Adds single bounded retry with curl_cffi browser profile rotation on 403/405/429/503.",
    ),
    PatchSpec(
        name="brave_engine_http2",
        target_path=os.path.join(SITE_PACKAGES, "searx", "engines", "brave.py"),
        description="engines/brave.py (HTTP/2 instead of HTTP/3 to avoid 405/429)",
        patch_func=patch_brave_engine,
        severity=PatchSeverity.OPTIONAL,
        required_file=False,
        expected_anchors=["enable_http3 = True"],
        diagnostic_hint="Brave returns 405/429 on HTTP/3; forcing enable_http3=False uses reliable HTTP/2.",
    ),
    PatchSpec(
        name="mojeek_engine_antimbot",
        target_path=os.path.join(SITE_PACKAGES, "searx", "engines", "mojeek.py"),
        description="engines/mojeek.py (logger import & fast-fail on IP-level 403)",
        patch_func=patch_mojeek_engine,
        severity=PatchSeverity.OPTIONAL,
        required_file=False,
        expected_anchors=[
            "from searx.enginelib import EngineCache",
            'def response(resp: "SXNG_Response") -> EngineResults:',
        ],
        diagnostic_hint="Fixes missing logger import and suspends Mojeek for 1h on network-level automated-query 403.",
    ),
    PatchSpec(
        name="duckduckgo_captcha_backoff",
        target_path=os.path.join(SITE_PACKAGES, "searx", "engines", "duckduckgo.py"),
        description="engines/duckduckgo.py (honor CAPTCHA cooldown & attach resp)",
        patch_func=patch_duckduckgo_captcha,
        severity=PatchSeverity.OPTIONAL,
        required_file=False,
        expected_anchors=["def is_ddg_captcha("],
        diagnostic_hint="Avoids hammering DuckDuckGo on CAPTCHA by using configured cooldown instead of suspended_time=0.",
    ),
    PatchSpec(
        name="qwant_engine_datadome",
        target_path=os.path.join(SITE_PACKAGES, "searx", "engines", "qwant.py"),
        description="engines/qwant.py (clear invalid DataDome cookie & back off on 403)",
        patch_func=patch_qwant_engine,
        severity=PatchSeverity.OPTIONAL,
        required_file=False,
        expected_anchors=["if resp.status_code == 403:"],
        diagnostic_hint="Invalidates cached DataDome cookies on 403 and suspends Qwant for 30m on IP blocks.",
    ),
    PatchSpec(
        name="search_query_attach",
        target_path=os.path.join(SITE_PACKAGES, "searx", "search", "__init__.py"),
        description="search/__init__.py (attach query to ResultContainer)",
        patch_func=patch_search_query_attach,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        expected_anchors=["self.result_container: ResultContainer = ResultContainer()"],
        diagnostic_hint="Attaches search query string onto ResultContainer for native relevance boosting.",
    ),
    PatchSpec(
        name="results_relevance_boost",
        target_path=os.path.join(SITE_PACKAGES, "searx", "results.py"),
        description="results.py (query-relevance score boost)",
        patch_func=patch_results_relevance_boost,
        severity=PatchSeverity.OPTIONAL,
        required_file=True,
        expected_anchors=["class ResultContainer", "calculate_score(result, result.priority)"],
        diagnostic_hint="Combines multi-engine consensus with title/URL/snippet query relevance.",
    ),
]


def _format_summary_table(results: list[PatchResult]) -> str:
    """Format patch results into an easy-to-read terminal table."""
    lines = [
        "=" * 72,
        "SearXNG for Windows Next - Patch Application Summary",
        "=" * 72,
    ]
    for r in results:
        status_tag = f"[{r.status}]".ljust(18)
        severity_tag = f"[{r.severity}]".ljust(11)
        lines.append(f"{status_tag} {r.name} {severity_tag}")
    lines.append("=" * 72)
    return "\n".join(lines)


def run_all_patches(
    specs: list[PatchSpec],
    *,
    dry_run: bool = False,
    transaction: PatchTransaction | None = None,
) -> list[PatchResult]:
    """Execute all patch specs in batch mode, capturing diagnostics for every failure."""
    results: list[PatchResult] = []
    virtual_files: dict[str, str] | None = {} if dry_run else None
    for spec in specs:
        res = update_file(
            spec.target_path,
            spec.description,
            spec.patch_func,
            required=spec.required_file,
            severity=spec.severity,
            raise_on_failure=False,
            dry_run=dry_run,
            transaction=transaction,
            expected_anchors=spec.expected_anchors,
            diagnostic_hint=spec.diagnostic_hint,
            virtual_files=virtual_files,
        )
        if isinstance(res, PatchResult):
            results.append(res)
        else:
            # Fallback wrapper if a raw string was returned
            results.append(
                PatchResult(
                    name=spec.description,
                    target_path=spec.target_path,
                    severity=spec.severity,
                    status=res,
                )
            )
    return results


def main() -> int:
    parser = _PatchArgumentParser(
        description="Apply Windows compatibility and enhancement patches to SearXNG with enhanced error diagnostics."
    )
    parser.add_argument("--force", action="store_true", help="Ignore cache and re-apply all patches")
    parser.add_argument(
        "--check", "--dry-run", action="store_true", dest="check", help="Verify patches without writing changes"
    )
    parser.add_argument(
        "--strict", action="store_true", help="Treat any patch failure (including optional) as fatal (exit 1)"
    )
    parser.add_argument(
        "--rollback",
        "--revert",
        action="store_true",
        dest="rollback",
        help="Roll back files to their pre-patch state using stored backups",
    )
    parser.add_argument(
        "--rollback-on-failure", action="store_true", help="Automatically rollback changes if any CRITICAL patch fails"
    )
    parser.add_argument(
        "--report", nargs="?", const=REPORT_FILE, default=None, help="Save JSON diagnostic report to specified file"
    )
    parser.add_argument("--json", action="store_true", help="Output summary in JSON format to stdout")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose debug logging")
    args = parser.parse_args()
    if args.check and args.rollback:
        parser.error("--check cannot be combined with --rollback (read-only verification)")

    if args.report:
        norm_report = os.path.realpath(args.report)
        norm_repo = os.path.realpath(REPO_ROOT)
        c_report = os.path.normcase(norm_report)
        c_repo = os.path.normcase(norm_repo)
        if not c_report.startswith(c_repo + os.sep):
            msg = "Report output must reside within repository directory."
            if args.json:
                print(f"ERROR: {msg}", file=sys.stderr)
                return EX_USAGE
            parser.error(msg)

    if args.verbose:
        logger.setLevel(logging.DEBUG)

    transaction = PatchTransaction()

    # Handle manual rollback request
    if args.rollback:
        logger.info("Executing rollback to pre-patch state...")
        restored = transaction.rollback()
        if restored and transaction.rollback_errors == 0:
            if os.path.exists(CACHE_FILE):
                try:
                    os.remove(CACHE_FILE)
                except OSError:
                    pass
            logger.info(f"Successfully rolled back {len(restored)} file(s):\n  " + "\n  ".join(restored))
            return 0
        if transaction.rollback_errors > 0:
            logger.error(
                f"Rollback encountered {transaction.rollback_errors} error(s) (restored {len(restored)} file(s))."
            )
            return 1
        logger.warning("No files were rolled back (no backup manifest found or nothing to restore).")
        return 1

    # Fast-path cache check (skip when caller requested JSON output or report file)
    if not args.force and not args.check and not args.json and not args.report and is_patch_cache_valid():
        logger.info("All patches already verified (cached).")
        return 0

    mode_label = "[DRY-RUN CHECK] " if args.check else ""
    logger.info(f"{mode_label}Applying Windows compatibility and feature patches...")

    # Execute all patches with transaction tracking
    results = run_all_patches(PATCH_SPECS, dry_run=args.check, transaction=transaction)

    # Process missing engines
    disable_engines_failed = False
    engines_dir = os.path.join(SITE_PACKAGES, "searx", "engines")
    if os.path.exists(engines_dir) and not args.check:
        try:
            import importlib.util

            spec = importlib.util.spec_from_file_location(
                "disable_missing_engines", os.path.join(REPO_ROOT, "tools", "disable-missing-engines.py")
            )
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                for cfg_file in (
                    os.path.join(REPO_ROOT, "config", "settings.yml.example"),
                    os.path.join(REPO_ROOT, "config", "settings.yml"),
                    os.path.join(SITE_PACKAGES, "searx", "settings.yml"),
                ):
                    if os.path.exists(cfg_file):
                        with open(cfg_file, "r", encoding="utf-8", newline="") as orig_f:
                            pre_cfg = orig_f.read()
                        if mod.process_file(cfg_file, engines_dir):
                            transaction.record_original(cfg_file, pre_cfg)
                            logger.info(f"Marked missing engines inactive in {cfg_file}")
        except Exception as exc:  # noqa: BLE001
            disable_engines_failed = True
            logger.warning(f"Could not check missing engines: {exc}")

    # Analyze results
    critical_failures = [r for r in results if r.status == PatchStatus.FAILED and r.severity == PatchSeverity.CRITICAL]
    feature_failures = [r for r in results if r.status == PatchStatus.FAILED and r.severity == PatchSeverity.FEATURE]
    optional_failures = [r for r in results if r.status == PatchStatus.FAILED and r.severity == PatchSeverity.OPTIONAL]
    all_failures = critical_failures + feature_failures + optional_failures

    # Persist backups to disk if any files were modified
    if not args.check and transaction.originals:
        transaction.persist_backups()

    # Rollback on critical failure (or any failure under --strict) if requested
    if (critical_failures or (args.strict and all_failures)) and args.rollback_on_failure and not args.check:
        logger.warning("Patch failure detected and --rollback-on-failure requested. Rolling back changes...")
        restored = transaction.rollback()
        if transaction.rollback_errors > 0:
            logger.error(
                f"Automatic rollback encountered {transaction.rollback_errors} error(s) "
                f"(restored {len(restored)} file(s))."
            )
        else:
            logger.info(f"Rolled back {len(restored)} files to clean state.")

    # Output formatting
    if args.json:
        report_data = {
            "timestamp": time.time(),
            "dry_run": args.check,
            "upstream_info": get_upstream_version_info(),
            "results": [r.to_dict() for r in results],
            "summary": {
                "total": len(results),
                "patched": sum(1 for r in results if r.status == PatchStatus.PATCHED),
                "already_applied": sum(1 for r in results if r.status == PatchStatus.ALREADY_APPLIED),
                "skipped": sum(1 for r in results if r.status == PatchStatus.SKIPPED),
                "failed_critical": len(critical_failures),
                "failed_feature": len(feature_failures),
                "failed_optional": len(optional_failures),
                "disable_engines_failed": disable_engines_failed,
            },
        }
        print(json.dumps(report_data, indent=2))
    else:
        print(_format_summary_table(results))

    # Print detailed diagnostics for failures (never corrupt --json stdout)
    if all_failures and not args.json:
        print("\n" + "=" * 72)
        print("  PATCH FAILURE DIAGNOSTICS & TROUBLESHOOTING GUIDE")
        print("=" * 72)
        for f in all_failures:
            print(f"\n[!] FAILED: {f.name} ({f.severity})")
            print(f"    Target file: {f.target_path}")
            if f.error_detail:
                print(f"    Error: {f.error_detail}")
            if f.missing_anchors:
                print("    Missing Anchor(s):")
                for ma in f.missing_anchors:
                    print(f"      - {ma.strip()[:100]}")
            if f.suggestions:
                print("    Diagnostic Details & Recommendations:")
                for s in f.suggestions:
                    print(f"      * {s}")
        print("=" * 72 + "\n")

    # Save diagnostic report file only on explicit --report or mutating failure runs (never in read-only --check)
    report_path = args.report or (REPORT_FILE if (all_failures and not args.check) else None)
    if report_path:
        norm_report = os.path.realpath(report_path)
        norm_repo = os.path.realpath(REPO_ROOT)
        c_report = os.path.normcase(norm_report)
        c_repo = os.path.normcase(norm_repo)
        if not c_report.startswith(c_repo + os.sep):
            msg = "Report output must reside within repository directory."
            if args.json:
                print(f"ERROR: {msg}", file=sys.stderr)
                return EX_USAGE
            parser.error(msg)
        try:
            report_data = {
                "timestamp": time.time(),
                "dry_run": args.check,
                "upstream_info": get_upstream_version_info(),
                "results": [r.to_dict() for r in results],
                "failures": [f.to_dict() for f in all_failures],
            }
            _atomic_write(report_path, json.dumps(report_data, indent=2), encoding="utf-8")
            logger.info(f"Saved diagnostic report to: {report_path}")
        except OSError as exc:
            logger.warning(f"Could not save diagnostic report: {exc}")

    # Determine exit code and cache update
    if not all_failures and not args.check:
        if disable_engines_failed:
            logger.warning("Skipping patch cache update because missing-engine check failed.")
            return 1 if args.strict else 0
        logger.info("All patches processed successfully.")
        save_patch_cache()
        return 0

    if critical_failures:
        logger.error(
            f"CRITICAL PATCH FAILURE: {len(critical_failures)} essential Windows patch(es) failed! "
            "SearXNG server will likely fail to start on Windows."
        )
        return 1

    if (feature_failures or optional_failures) and args.strict:
        logger.error(f"Patch verification failed under --strict: {len(all_failures)} failure(s).")
        return 1

    if feature_failures or optional_failures:
        logger.warning(
            f"Non-critical patch notice: {len(feature_failures)} feature and {len(optional_failures)} "
            "optional patch(es) failed. Server can run, but some features or tweaks are inactive."
        )
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
