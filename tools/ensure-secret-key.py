"""Provide a stable per-install Flask secret_key without touching tracked files.

Why this script exists
----------------------
The previous design rotated ``config/settings.yml`` in place every time the
placeholder or a known-committed value was detected, which meant the freshly
generated key landed in a git-tracked file. Every rotation produced a commit
diff with a real secret in it.

The fix is to keep the key out of tracked paths entirely:

* ``config/settings.yml`` is gitignored. The launcher seeds it from
  ``config/settings.yml.example`` on first run, and the user customises it
  freely. The ``secret_key:`` line in that file is a placeholder that SearXNG
  overrides via the ``SEARXNG_SECRET`` environment variable at runtime.
* ``config/secret.key`` is also gitignored. It is the only place a real key
  is persisted, and is regenerated on demand (delete the file to rotate).

This script is called by the launcher (``SearXNG for Windows.bat``) before
the server starts. It:

1. Seeds ``config/settings.yml`` from ``config/settings.yml.example`` if the
   local copy is missing.
2. Reads ``config/secret.key``. If it is present and non-empty, the key is
   reused (this preserves Flask session cookies across restarts).
3. Otherwise, generates a fresh 32-byte random hex key, writes it to
   ``config/secret.key`` with restrictive permissions, and prints
   ``set SEARXNG_SECRET=<key>`` so the batch launcher can capture it via
   ``for /f``.

The launcher always exports ``SEARXNG_SECRET`` from whatever key this script
emits, which means the ``secret_key`` value in ``config/settings.yml`` is
never used at runtime.
"""

from __future__ import annotations

import contextlib
import csv
import io
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator, Iterable

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.normpath(os.path.join(HERE, ".."))
CONFIG_DIR = os.path.join(REPO_ROOT, "config")
SETTINGS_PATH = os.path.join(CONFIG_DIR, "settings.yml")
SETTINGS_EXAMPLE_PATH = os.path.join(CONFIG_DIR, "settings.yml.example")
SECRET_KEY_PATH = os.path.join(CONFIG_DIR, "secret.key")

# Output format understood by the Windows batch launcher:
#   for /f "delims=" %%K in ('python tools\ensure-secret-key.py') do set "SEARXNG_SECRET=%%K"
# On non-Windows the same line is a harmless `set` definition that the calling
# shell can `eval` if it wishes.
KEY_LINE_PREFIX = "set SEARXNG_SECRET="

_SAFE_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REPARSE_POINT_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_TRANSIENT_WINERRORS = frozenset({5, 32, 33})

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


class SecretKeyReadError(OSError):
    """Raised when an existing secret key cannot be safely read (fail-closed)."""


def _get_thread_lock(path: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


def _is_symlink_stat(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    return bool(file_attrs & _REPARSE_POINT_ATTR)


def _is_symlink_or_reparse(path: str) -> bool:
    if os.path.islink(path):
        return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    return _is_symlink_stat(st)


def _open_read_nofollow(path: str, *, encoding: str, newline: str | None = None):
    if _is_symlink_or_reparse(path):
        raise SecretKeyReadError(f"Refusing to read symlink/reparse point: {path}")
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    if o_nofollow:
        flags = os.O_RDONLY | o_nofollow
        fd = os.open(path, flags)
        try:
            return open(fd, "r", encoding=encoding, newline=newline)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
    return open(path, "r", encoding=encoding, newline=newline)


@contextlib.contextmanager
def _file_lock(lock_path: str, timeout: float = 10.0) -> Generator[None]:
    """Acquire a thread- and process-exclusive lock without unlinking the lockfile."""
    thread_lock = _get_thread_lock(lock_path)
    deadline = time.monotonic() + timeout
    remaining = max(0.0, deadline - time.monotonic())
    if not thread_lock.acquire(timeout=remaining):
        raise TimeoutError(f"Timed out acquiring thread lock for {lock_path}")
    fd: int | None = None
    locked = False
    try:
        parent = os.path.dirname(os.path.abspath(lock_path))
        os.makedirs(parent, exist_ok=True)
        if _is_symlink_or_reparse(lock_path):
            raise OSError(f"Refusing to lock symlink/reparse point: {lock_path}")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        while True:
            try:
                if sys.platform == "win32":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring file lock for {lock_path}")
                time.sleep(0.025)
        yield
    finally:
        if fd is not None:
            if locked:
                try:
                    if sys.platform == "win32":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        thread_lock.release()


def _is_transient_read_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    return getattr(exc, "winerror", None) in _TRANSIENT_WINERRORS


def _read_key(path: str) -> str | None:
    """Read an existing secret key.

    Returns ``None`` when the file is missing or valid UTF-8 whitespace/empty,
    ``""`` when the file contains invalid UTF-8 (safe to rotate), and raises
    ``SecretKeyReadError`` on symlinks or persistent non-``FileNotFoundError``
    read errors so callers fail closed instead of rotating an existing key.
    """
    max_attempts = 5
    for attempt in range(max_attempts):
        try:
            with _open_read_nofollow(path, encoding="utf-8-sig") as f:
                value = f.read().strip()
            return value or None
        except FileNotFoundError:
            return None
        except UnicodeDecodeError as exc:
            print(f"[WARN] Secret key file {path} contains invalid UTF-8 ({exc}); rotating.", file=sys.stderr)
            return ""
        except SecretKeyReadError:
            raise
        except OSError as exc:
            if _is_transient_read_error(exc) and attempt < max_attempts - 1:
                time.sleep(0.02 * (2**attempt))
                continue
            print(f"[ERROR] Could not read {path}: {exc}", file=sys.stderr)
            raise SecretKeyReadError(f"Could not read {path}: {exc}") from exc
    return None  # pragma: no cover


def _is_allowed_principal(found_principal: str, allowed_principal: str) -> bool:
    found_cf = found_principal.casefold()
    allowed_cf = allowed_principal.casefold()
    if found_cf == allowed_cf:
        return True
    if "\\" not in allowed_principal:
        return found_cf.endswith("\\" + allowed_cf)
    return False


def _extract_other_icacls_principals(stdout: str, path: str, allowed_principal: str | Iterable[str]) -> list[str]:
    """Parse ``icacls <path> /l`` output and return non-allowed ACE principals."""
    path = os.path.normpath(path)
    path_cf = path.casefold()
    allowed_list = [allowed_principal] if isinstance(allowed_principal, str) else list(allowed_principal)
    others: list[str] = []
    seen: set[str] = set()
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.casefold().startswith(path_cf):
            candidate = line[len(path) :].strip()
        else:
            candidate = line
        if ":(" not in candidate:
            continue
        ace_principal = candidate.split(":(", 1)[0].strip()
        if not ace_principal:
            continue
        if any(_is_allowed_principal(ace_principal, allowed) for allowed in allowed_list if allowed):
            continue
        key = ace_principal.casefold()
        if key not in seen:
            seen.add(key)
            others.append(ace_principal)
    return others


def _resolve_windows_user_identity() -> tuple[str, str]:
    """Return ``(account_name, sid)`` from ``whoami /user`` or ``("", "")`` on failure."""
    try:
        proc = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
    except subprocess.SubprocessError, OSError:
        return "", ""
    if not (isinstance(proc.returncode, int) and proc.returncode == 0):
        return "", ""
    raw_out = getattr(proc, "stdout", "")
    if not isinstance(raw_out, str) or not raw_out.strip():
        return "", ""
    for row in csv.reader(io.StringIO(raw_out)):
        if len(row) >= 2:
            account = row[0].strip()
            sid = row[1].strip()
            if sid.startswith("S-1-"):
                return account, sid
    return "", ""


def _resolve_windows_principal() -> str:
    username = next(
        (
            val.strip()
            for val in (os.environ.get("USERNAME"), os.environ.get("USER"), os.environ.get("LOGNAME"))
            if val and val.strip()
        ),
        "",
    )
    if not username:
        try:
            import getpass

            username = (getpass.getuser() or "").strip()
        except ImportError, KeyError, OSError:
            username = ""
    if not username:
        return ""
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    return f"{domain}\\{username}" if domain and "\\" not in username else username


def set_file_permissions(path: str) -> bool:
    """Lock down file permissions: icacls on Windows, chmod 600 on POSIX.

    Rejects symlinks/reparse points and removes pre-existing explicit
    non-principal ACEs on Windows. Returns True only when restrictive
    permissions were successfully applied.
    """
    try:
        if _is_symlink_or_reparse(path):
            print(f"[ERROR] Refusing to modify permissions on symlink/reparse point: {path}", file=sys.stderr)
            return False
    except OSError as exc:
        print(f"[ERROR] Could not inspect {path} before applying permissions: {exc}", file=sys.stderr)
        return False

    if sys.platform == "win32":
        path = os.path.normpath(path)
        whoami_account, sid = _resolve_windows_user_identity()
        env_principal = _resolve_windows_principal()
        allowed_principals = [p for p in (whoami_account, env_principal) if p]
        if not sid and not allowed_principals:
            print(f"[ERROR] Could not determine current user for icacls on {path}", file=sys.stderr)
            return False
        grant_target = f"*{sid}" if sid else env_principal
        query_allowed = list(allowed_principals)
        if sid:
            query_allowed.append(f"*{sid}")
        try:
            result = subprocess.run(
                ["icacls", path, "/l", "/inheritance:r", "/grant:r", f"{grant_target}:(R,W,D)"],
                check=False,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
            )
            if not (isinstance(result.returncode, int) and result.returncode == 0):
                print(
                    f"[ERROR] icacls exited with status {result.returncode} for {path}",
                    file=sys.stderr,
                )
                return False

            query = subprocess.run(
                ["icacls", path, "/l"],
                check=False,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
            )
            if not (isinstance(query.returncode, int) and query.returncode == 0):
                print(
                    f"[ERROR] icacls query exited with status {query.returncode} for {path}",
                    file=sys.stderr,
                )
                return False

            query_stdout = getattr(query, "stdout", "")
            if isinstance(query_stdout, str) and query_stdout:
                other_principals = _extract_other_icacls_principals(query_stdout, path, query_allowed)
                if other_principals:
                    remove_cmd = ["icacls", path, "/l"]
                    for other in other_principals:
                        remove_cmd.extend(["/remove", other])
                    rm_result = subprocess.run(
                        remove_cmd,
                        check=False,
                        capture_output=True,
                        text=True,
                        errors="replace",
                        timeout=10,
                    )
                    if not (isinstance(rm_result.returncode, int) and rm_result.returncode == 0):
                        print(
                            f"[ERROR] icacls /remove exited with status {rm_result.returncode} for {path}",
                            file=sys.stderr,
                        )
                        return False
            return True
        except (subprocess.SubprocessError, OSError) as exc:
            print(f"[ERROR] Could not apply icacls permissions to {path}: {exc}", file=sys.stderr)
            return False
    else:
        try:
            if hasattr(os, "chmod"):
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            return True
        except OSError as exc:
            print(f"[ERROR] Could not chmod {path} to 0600: {exc}", file=sys.stderr)
            return False


def _inspect_existing_file_size(path: str) -> tuple[bool, int | None]:
    """Return ``(exists, size_bytes_or_none_on_error_or_symlink)``."""
    if os.path.islink(path):
        print(f"[ERROR] Refusing to overwrite symlink: {path}", file=sys.stderr)
        return True, None
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        print(f"[ERROR] Could not inspect {path}: {exc}", file=sys.stderr)
        return True, None
    if _is_symlink_stat(st):
        print(f"[ERROR] Refusing to overwrite symlink/reparse point: {path}", file=sys.stderr)
        return True, None
    return True, st.st_size


def _write_key_unlocked(path: str, key: str) -> bool:
    config_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(config_dir, exist_ok=True)
    if _is_symlink_or_reparse(path):
        print(f"[ERROR] Refusing to replace symlink/reparse point: {path}", file=sys.stderr)
        return False

    temp_fd, tmp_path = tempfile.mkstemp(prefix=".tmp_key_", dir=config_dir, text=True)
    fd_closed = False
    adopted_existing = False
    try:
        # Lock down the temp file ACL before writing the secret key to close the TOCTOU window.
        if not set_file_permissions(tmp_path):
            return False
        try:
            with open(temp_fd, "w", encoding="utf-8", newline="\n") as f:
                fd_closed = True
                f.write(key + "\n")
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

        replace_success = False
        last_exc: OSError | None = None
        max_attempts = 5
        for attempt in range(max_attempts):
            try:
                if _is_symlink_or_reparse(path):
                    raise OSError(f"Refusing to replace symlink/reparse point: {path}")
                os.replace(tmp_path, path)
                replace_success = True
                break
            except OSError as exc:
                last_exc = exc
                # If another process wrote a valid key, adopt it rather than overwriting.
                try:
                    existing = _read_key(path)
                except SecretKeyReadError:
                    existing = None
                if existing and _SAFE_KEY_RE.fullmatch(existing):
                    replace_success = True
                    adopted_existing = True
                    break
                if attempt < max_attempts - 1:
                    time.sleep(0.05 * (2**attempt))
                    try:
                        existing = _read_key(path)
                    except SecretKeyReadError:
                        existing = None
                    if existing and _SAFE_KEY_RE.fullmatch(existing):
                        replace_success = True
                        adopted_existing = True
                        break

        if not replace_success:
            try:
                existing = _read_key(path)
            except SecretKeyReadError:
                existing = None
            if existing and _SAFE_KEY_RE.fullmatch(existing):
                replace_success = True
                adopted_existing = True
            elif last_exc:
                raise last_exc

        legacy_tmp = f"{path}.tmp"
        if os.path.exists(legacy_tmp) and not _is_symlink_or_reparse(legacy_tmp):
            try:
                os.remove(legacy_tmp)
            except OSError:
                pass
    finally:
        if not fd_closed:
            try:
                os.close(temp_fd)
            except OSError:
                pass
            fd_closed = True
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    # When os.replace moved tmp_path into place, tmp_path's restrictive ACL moved with it.
    # Re-apply permissions only when adopting a pre-existing file written elsewhere.
    if adopted_existing:
        return set_file_permissions(path)
    return True


def _write_key(path: str, key: str, *, _lock_held: bool = False) -> bool:
    try:
        if _lock_held:
            return _write_key_unlocked(path, key)
        with _file_lock(f"{os.path.realpath(os.path.abspath(path))}.lock"):
            return _write_key_unlocked(path, key)
    except OSError as exc:
        print(f"[ERROR] Could not write {path}: {exc}", file=sys.stderr)
        return False


def _ensure_settings_file() -> bool:
    """Seed config/settings.yml from the tracked example if it is missing or empty.

    Existing users keep their customised ``settings.yml`` untouched. Fresh
    checkouts get a working default so the launcher can start without manual
    setup. The seeded file is gitignored, so the user can edit it freely
    without affecting the repository.

    Returns True when ``config/settings.yml`` is usable, False on error.
    """
    target_dir = os.path.dirname(os.path.abspath(SETTINGS_PATH))
    try:
        os.makedirs(target_dir, exist_ok=True)
        with _file_lock(f"{os.path.realpath(os.path.abspath(SETTINGS_PATH))}.lock"):
            exists, size = _inspect_existing_file_size(SETTINGS_PATH)
            if exists:
                if size is None:
                    print(
                        f"[ERROR] Refusing to overwrite {SETTINGS_PATH} because its status/size could not be verified.",
                        file=sys.stderr,
                    )
                    return False
                if size > 0:
                    return True
                print(
                    f"[WARN] {SETTINGS_PATH} exists but is empty (0 bytes). Re-seeding from {SETTINGS_EXAMPLE_PATH}...",
                    file=sys.stderr,
                )

            try:
                with _open_read_nofollow(SETTINGS_EXAMPLE_PATH, encoding="utf-8", newline="") as src:
                    content = src.read()
            except FileNotFoundError:
                print(
                    f"[ERROR] Neither {SETTINGS_PATH} nor {SETTINGS_EXAMPLE_PATH} exists. "
                    "Cannot seed a default configuration.",
                    file=sys.stderr,
                )
                return False
            except UnicodeDecodeError as exc:
                print(f"[ERROR] {SETTINGS_EXAMPLE_PATH} contains invalid UTF-8: {exc}", file=sys.stderr)
                return False
            except SecretKeyReadError as exc:
                print(f"[ERROR] {exc}", file=sys.stderr)
                return False

            temp_fd, tmp_settings = tempfile.mkstemp(prefix=".tmp_settings_", dir=target_dir, text=True)
            fd_closed = False
            try:
                try:
                    with open(temp_fd, "w", encoding="utf-8", newline="") as dst:
                        fd_closed = True
                        dst.write(content)
                        dst.flush()
                        try:
                            os.fsync(dst.fileno())
                        except AttributeError, OSError:
                            pass
                finally:
                    if not fd_closed:
                        try:
                            os.close(temp_fd)
                        except OSError:
                            pass
                        fd_closed = True

                replace_success = False
                last_exc: OSError | None = None
                max_attempts = 5
                for attempt in range(max_attempts):
                    try:
                        cur_exists, cur_size = _inspect_existing_file_size(SETTINGS_PATH)
                        if cur_exists and cur_size is None:
                            print(
                                f"[ERROR] Refusing to overwrite {SETTINGS_PATH} during seed retry.",
                                file=sys.stderr,
                            )
                            return False
                        os.replace(tmp_settings, SETTINGS_PATH)
                        replace_success = True
                        break
                    except OSError as exc:
                        last_exc = exc
                        cur_exists, cur_size = _inspect_existing_file_size(SETTINGS_PATH)
                        if cur_exists and cur_size is not None and cur_size > 0:
                            replace_success = True
                            break
                        if attempt < max_attempts - 1:
                            time.sleep(0.05 * (2**attempt))
                            cur_exists, cur_size = _inspect_existing_file_size(SETTINGS_PATH)
                            if cur_exists and cur_size is not None and cur_size > 0:
                                replace_success = True
                                break

                if not replace_success:
                    cur_exists, cur_size = _inspect_existing_file_size(SETTINGS_PATH)
                    if cur_exists and cur_size is not None and cur_size > 0:
                        replace_success = True
                    elif last_exc:
                        raise last_exc
            finally:
                if not fd_closed:
                    try:
                        os.close(temp_fd)
                    except OSError:
                        pass
                    fd_closed = True
                if os.path.exists(tmp_settings):
                    try:
                        os.remove(tmp_settings)
                    except OSError:
                        pass
    except OSError as exc:
        print(f"[ERROR] Could not seed {SETTINGS_PATH}: {exc}", file=sys.stderr)
        return False
    print(f"[INFO] Seeded {SETTINGS_PATH} from settings.yml.example", file=sys.stderr)
    return True


def _generate_key() -> str:
    # 32 bytes == 64 hex chars == 256 bits of entropy. SearXNG itself uses
    # token_hex(32) so this matches its recommended size.
    return secrets.token_hex(32)


def main() -> int:
    if not _ensure_settings_file():
        return 1

    lock_path = f"{os.path.realpath(os.path.abspath(SECRET_KEY_PATH))}.lock"
    try:
        with _file_lock(lock_path):
            try:
                existing = _read_key(SECRET_KEY_PATH)
            except SecretKeyReadError as exc:
                print(f"[ERROR] Refusing to rotate unreadable secret_key: {exc}", file=sys.stderr)
                return 1

            if existing and _SAFE_KEY_RE.fullmatch(existing):
                key = existing
                if not set_file_permissions(SECRET_KEY_PATH):
                    print(
                        "[ERROR] Refusing to emit SEARXNG_SECRET without restrictive file permissions.",
                        file=sys.stderr,
                    )
                    return 1
            else:
                generated_key = _generate_key()
                key = generated_key
                if not _write_key(SECRET_KEY_PATH, generated_key, _lock_held=True):
                    return 1
                try:
                    persisted = _read_key(SECRET_KEY_PATH)
                except SecretKeyReadError as exc:
                    print(f"[ERROR] Could not verify persisted secret_key: {exc}", file=sys.stderr)
                    return 1
                adopted = False
                if persisted and _SAFE_KEY_RE.fullmatch(persisted):
                    adopted = persisted != generated_key
                    key = persisted
                else:
                    print(
                        f"[ERROR] Persisted secret_key in {SECRET_KEY_PATH} is missing or invalid after write.",
                        file=sys.stderr,
                    )
                    return 1
                if adopted:
                    if not set_file_permissions(SECRET_KEY_PATH):
                        print(
                            "[ERROR] Refusing to emit SEARXNG_SECRET without restrictive file permissions.",
                            file=sys.stderr,
                        )
                        return 1
                    print(f"[INFO] Adopted existing secret_key from {SECRET_KEY_PATH}", file=sys.stderr)
                elif existing is None:
                    print(f"[INFO] Generated secret_key in {SECRET_KEY_PATH}", file=sys.stderr)
                else:
                    print(
                        f"[INFO] Replaced invalid or unsafe secret_key in {SECRET_KEY_PATH}",
                        file=sys.stderr,
                    )
    except OSError as exc:
        print(f"[ERROR] Could not coordinate secret_key initialization: {exc}", file=sys.stderr)
        return 1

    # The launcher parses this single line via `for /f`. Keep the format
    # stable; downstream code (and the tests) depend on it.
    print(f"{KEY_LINE_PREFIX}{key}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
