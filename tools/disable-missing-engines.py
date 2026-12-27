import contextlib
import errno
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types

yaml: types.ModuleType | None
try:
    import yaml
except ImportError:
    yaml = None

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(path: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def _file_lock(file_path: str, timeout: float = 10.0):
    """Acquire a thread- and cross-process exclusive lock for *file_path*."""
    lock_path = f"{os.path.realpath(os.path.abspath(file_path))}.lock"
    thread_lock = _get_thread_lock(lock_path)
    deadline = time.monotonic() + timeout
    remaining = max(0.0, deadline - time.monotonic())
    if not thread_lock.acquire(timeout=remaining):
        raise TimeoutError(f"Timed out acquiring thread lock: {file_path}")
    fd: int | None = None
    locked = False
    try:
        parent = os.path.dirname(os.path.abspath(lock_path))
        os.makedirs(parent, exist_ok=True)
        if os.path.islink(lock_path):
            raise OSError(f"Refusing to follow symlink lockfile: {lock_path}")
        open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, open_flags, 0o600)
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for config lock: {file_path}") from None
                time.sleep(0.02)
        yield
    finally:
        if fd is not None:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        thread_lock.release()


def _atomic_write(file_path: str, data: str, encoding: str = "utf-8", newline: str = "\n") -> None:
    """Atomically write data to file_path using a temporary file and os.replace."""
    directory = os.path.dirname(os.path.abspath(file_path))
    os.makedirs(directory, exist_ok=True)
    temp_fd, temp_path = tempfile.mkstemp(prefix=".tmp_cfg_", dir=directory, text=True)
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
                    raise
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


def _expand_indent(line: str) -> int:
    """Return leading whitespace column width with tabs expanded to 8-column stops."""
    ws = line[: len(line) - len(line.lstrip(" \t"))]
    return len(ws.expandtabs(8))


def _is_quoted_scalar(value: str) -> bool:
    s = value.strip()
    return len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'")


def _is_yaml_doc_boundary(line: str) -> bool:
    return bool(re.match(r"^(?:---|\.\.\.)(?:[ \t]|$)", line))


def _parse_yaml_scalar(raw_val: str) -> str | bool | int | None:
    """Parse a YAML scalar consistently with PyYAML safe_load for common types."""
    val = raw_val.strip()
    if _is_quoted_scalar(val):
        return val[1:-1]
    if val in ("", "~", "null", "Null", "NULL"):
        return None
    low = val.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if val.isascii() and re.fullmatch(r"[+-]?\d+", val):
        try:
            return int(val)
        except ValueError:
            pass
    return val


def _is_inactive_value(val: object) -> bool:
    """Return True when a parsed YAML `inactive` value represents an inactive engine."""
    if val is True:
        return True
    return isinstance(val, int) and not isinstance(val, bool) and val == 1


def _is_inactive_raw_token(val: str) -> bool:
    """Return True when a raw (comment-stripped) YAML scalar denotes inactive truthiness."""
    s = val.strip()
    if _is_quoted_scalar(s):
        return False
    return s.lower() in ("true", "yes", "on", "1")


def _unquote(s):
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


def _strip_yaml_comment(value_str: str) -> str:
    """Strip an unquoted trailing YAML `# comment` while keeping `#` inside quotes."""
    in_quote: str | None = None
    i = 0
    n = len(value_str)
    while i < n:
        ch = value_str[i]
        if in_quote is None:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "#" and (i == 0 or value_str[i - 1].isspace()):
                return value_str[:i].strip()
        else:
            if in_quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                if in_quote == "'" and i + 1 < n and value_str[i + 1] == "'":
                    i += 2
                    continue
                in_quote = None
        i += 1
    return value_str.strip()


def _split_yaml_comment(value_str: str) -> tuple[str, str]:
    """Split a YAML scalar into (value, trailing comment), ignoring '#' inside quotes."""
    in_quote: str | None = None
    i = 0
    n = len(value_str)
    while i < n:
        ch = value_str[i]
        if in_quote is None:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "#" and (i == 0 or value_str[i - 1].isspace()):
                return value_str[:i].strip(), value_str[i:].rstrip()
        else:
            if in_quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                if in_quote == "'" and i + 1 < n and value_str[i + 1] == "'":
                    i += 2
                    continue
                in_quote = None
        i += 1
    return value_str.strip(), ""


def parse_engines_fallback(yaml_content):
    """Parse engine entries using only the standard library.

    Extracts name, engine, and inactive fields for each item in the top-level
    ``engines:`` sequence without requiring PyYAML.
    """
    lines = yaml_content.splitlines()
    in_engines = False
    engines_indent = None
    item_indent = None
    prop_indent = None
    engines = []
    current_item = None

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if in_engines and _is_yaml_doc_boundary(line):
            break

        indent = _expand_indent(line)

        if not in_engines:
            m = re.match(r"^engines[ \t]*:(?:[ \t]+&[A-Za-z0-9_-]+)?(?:[ \t]*(?:#[^\r\n]*)?)?$", line)
            if m:
                in_engines = True
                engines_indent = 0
            continue

        # If indent is <= engines_indent and not a list item, engines section ended
        if engines_indent is not None and indent <= engines_indent and not line.lstrip(" \t").startswith("-"):
            break

        # Check for start of a new list item at the engines list level only (require whitespace or EOL after '-')
        item_m = re.match(r"^([ \t]*)-(?:[ \t]+(.*)|[ \t]*)$", line)
        if item_m and (item_indent is None or _expand_indent(item_m.group(1)) == item_indent):
            if current_item is not None and "name" in current_item:
                if "engine" not in current_item:
                    current_item["engine"] = current_item["name"]
                engines.append(current_item)
            current_item = {}
            item_indent = _expand_indent(item_m.group(1))
            prop_indent = None
            rest = (item_m.group(2) or "").strip()
            rest_clean = _strip_yaml_comment(rest).strip()
            if rest_clean.startswith("{") and rest_clean.endswith("}"):
                inner = rest_clean[1:-1]
                for part in inner.split(","):
                    kv_m = re.match(r"^[ \t]*([a-zA-Z0-9_-]+)[ \t]*:[ \t]*(.*)$", part)
                    if kv_m:
                        k = kv_m.group(1)
                        raw_v = _strip_yaml_comment(kv_m.group(2))
                        current_item[k] = _parse_yaml_scalar(raw_v) if k in ("inactive", "engine") else _unquote(raw_v)
            elif rest:
                kv_m = re.match(r"^([a-zA-Z0-9_-]+)[ \t]*:[ \t]*(.*)$", rest)
                if kv_m:
                    k = kv_m.group(1)
                    raw_v = _strip_yaml_comment(kv_m.group(2))
                    if k in ("inactive", "engine"):
                        current_item[k] = _parse_yaml_scalar(raw_v)
                    else:
                        current_item[k] = _unquote(raw_v)
            continue

        if current_item is not None and item_indent is not None and indent > item_indent:
            # Ignore nested list items inside engine properties (e.g. categories: - web)
            if line.lstrip(" \t").startswith("-"):
                continue
            if prop_indent is None:
                prop_indent = indent
            elif indent > prop_indent:
                # Ignore nested sub-mapping keys so they cannot overwrite top-level name/inactive
                continue
            kv_m = re.match(r"^[ \t]*([a-zA-Z0-9_-]+)[ \t]*:[ \t]*(.*)$", line)
            if kv_m:
                k = kv_m.group(1)
                raw_v = _strip_yaml_comment(kv_m.group(2))
                if k in ("inactive", "engine"):
                    current_item[k] = _parse_yaml_scalar(raw_v)
                else:
                    current_item[k] = _unquote(raw_v)

    if current_item is not None and "name" in current_item:
        if "engine" not in current_item:
            current_item["engine"] = current_item["name"]
        engines.append(current_item)

    return engines


def extract_engines(yaml_content):
    """Extract engine list (name, engine, inactive) from YAML content.

    Prefers PyYAML if installed; falls back to standard-library parser so
    bootstrap and upstream sync succeed in environments without PyYAML.
    """
    if yaml is not None:
        try:
            config = yaml.safe_load(yaml_content)
            if config and isinstance(config, dict) and "engines" in config:
                engines_val = config.get("engines")
                return engines_val if isinstance(engines_val, list) else []
        except yaml.YAMLError, ValueError, TypeError, AttributeError:
            pass
    return parse_engines_fallback(yaml_content)


def _parse_entry_name(raw_name: str) -> object:
    parsed_name = None
    if yaml is not None:
        try:
            parsed_name = yaml.safe_load(raw_name.strip())
        except yaml.YAMLError, ValueError, TypeError, AttributeError:
            pass
    if parsed_name is None:
        raw_uncommented = _strip_yaml_comment(raw_name)
        parsed_name = _unquote(raw_uncommented)
    return parsed_name


def disable_engine_in_text(yaml_content, engine_name):
    """Mark an engine as inactive without changing its user preference state.

    ``disabled`` means "off by default" in SearXNG and users may enable such
    an engine from Preferences.  A missing implementation module must instead
    be ``inactive`` so it is removed from the available engine list and cannot
    cause a startup failure.
    """
    # Scope strictly to the top-level ``engines:`` block so preceding lists
    # (e.g. a 0-indented sequence) do not poison ``root_item_indent`` and
    # subsequent sections containing ``- name: ...`` are never touched.
    lines = yaml_content.splitlines(keepends=True)
    engines_start_idx: int | None = None
    engines_indent = 0
    for idx, line in enumerate(lines):
        eng_match = re.match(
            r"^engines[ \t]*:(?:[ \t]+&[A-Za-z0-9_-]+)?(?:[ \t]*(?:#[^\r\n]*)?)?(?:\r?\n)?$",
            line,
        )
        if eng_match:
            engines_start_idx = idx + 1
            engines_indent = 0
            break
    if engines_start_idx is None:
        return yaml_content

    section_end = len(lines)
    for idx in range(engines_start_idx, len(lines)):
        cand = lines[idx]
        cand_stripped = cand.strip()
        if not cand_stripped or cand_stripped.startswith("#"):
            continue
        if _is_yaml_doc_boundary(cand):
            section_end = idx
            break
        cand_col = _expand_indent(cand)
        if cand_col < engines_indent or (cand_col == engines_indent and not cand.lstrip(" \t").startswith("-")):
            section_end = idx
            break

    item_pattern = re.compile(r"^(?P<indent>[ \t]*)-(?:[ \t]+(?P<rest>[^\r\n]*)|[ \t]*)(?:\r?\n)?$")
    inline_name_pattern = re.compile(r"^name[ \t]*:[ \t]*(?P<name>[^\r\n]*)$")
    root_item_col: int | None = None
    out_parts: list[str] = list(lines[:engines_start_idx])
    modified = False

    start = engines_start_idx
    while start < section_end:
        line = lines[start]
        item_match = item_pattern.match(line)
        if not item_match:
            out_parts.append(line)
            start += 1
            continue

        item_indent = item_match.group("indent")
        item_col = _expand_indent(item_indent)
        if root_item_col is None:
            root_item_col = item_col
        elif item_col > root_item_col:
            # Skip nested sequence items (e.g., categories: - web)
            out_parts.append(line)
            start += 1
            continue

        end = start + 1
        while end < section_end:
            candidate = lines[end]
            cand_item = item_pattern.match(candidate)
            if cand_item and _expand_indent(cand_item.group("indent")) == item_col:
                break
            if (
                candidate.strip()
                and not candidate.lstrip(" \t").startswith("#")
                and _expand_indent(candidate) <= item_col
            ):
                break
            end += 1

        block = "".join(lines[start:end])
        block_lines = block.splitlines(keepends=True)
        child_indent = None
        child_indent_col = None
        for child_line in block_lines[1:]:
            if child_line.strip() and not child_line.lstrip(" \t").startswith("#"):
                ws = child_line[: len(child_line) - len(child_line.lstrip(" \t"))]
                ws_col = _expand_indent(ws)
                if ws_col > item_col:
                    child_indent = ws
                    child_indent_col = ws_col
                    break
        if child_indent is None or child_indent_col is None:
            child_indent = item_indent + "  "
            child_indent_col = item_col + 2

        rest = item_match.group("rest") or ""
        rest_stripped = rest.lstrip(" \t")

        # Flow-style mapping entry (e.g., `- {name: foo, engine: foo}`): warn cleanly instead of corrupting
        if rest_stripped.startswith("{"):
            flow_matched = False
            if yaml is not None:
                try:
                    flow_obj = yaml.safe_load(_strip_yaml_comment(rest_stripped))
                    flow_matched = isinstance(flow_obj, dict) and flow_obj.get("name") == engine_name
                except yaml.YAMLError, ValueError, TypeError, AttributeError:
                    flow_matched = False
            else:
                flow_name_m = re.search(r"(?:^|[{,])[ \t]*name[ \t]*:[ \t]*([^,}#]+)", rest_stripped)
                if flow_name_m:
                    flow_matched = _unquote(_strip_yaml_comment(flow_name_m.group(1))) == engine_name
            if flow_matched:
                print(
                    f"Warning: flow-style engine entry '{engine_name}' cannot be modified automatically; leaving unchanged.",
                    file=sys.stderr,
                )
            out_parts.append(block)
            start = end
            continue

        raw_name = None
        inline_name_m = inline_name_pattern.match(rest_stripped)
        if inline_name_m:
            raw_name = inline_name_m.group("name")
        else:
            # Look for a direct-child `name:` within this list item block using column width
            for bl in block_lines[1:]:
                nm = re.match(r"^(?P<cindent>[ \t]*)name[ \t]*:[ \t]*(?P<val>[^\r\n]*)", bl)
                if nm and _expand_indent(nm.group("cindent")) == child_indent_col:
                    raw_name = nm.group("val").strip()
                    break

        if not raw_name or not raw_name.strip():
            out_parts.append(block)
            start = end
            continue

        if _parse_entry_name(raw_name) != engine_name:
            out_parts.append(block)
            start = end
            continue

        inactive_line_idx: int | None = None
        inactive_match: re.Match[str] | None = None
        for b_idx, bl in enumerate(block_lines[1:], start=1):
            im = re.match(r"^(?P<cindent>[ \t]*)inactive[ \t]*:[ \t]*(?P<val>[^\r\n]*)(?P<nl>\r?\n)?$", bl)
            if im and _expand_indent(im.group("cindent")) == child_indent_col:
                inactive_line_idx = b_idx
                inactive_match = im
                break

        inline_inactive_match = (
            re.match(r"^(?P<prefix>[ \t]*-[ \t]+)inactive[ \t]*:[ \t]*(?P<val>[^\r\n]*)(?P<nl>\r?\n)?$", block_lines[0])
            if inactive_match is None
            else None
        )

        if inactive_match is not None and inactive_line_idx is not None:
            val, comment = _split_yaml_comment(inactive_match.group("val"))
            if _is_inactive_raw_token(val):
                out_parts.append(block)
                start = end
                continue
            line_end = inactive_match.group("nl") or ""
            suffix = f"  {comment}" if comment else ""
            block_lines[inactive_line_idx] = f"{inactive_match.group('cindent')}inactive: true{suffix}{line_end}"
            new_block = "".join(block_lines)
        elif inline_inactive_match is not None:
            val, comment = _split_yaml_comment(inline_inactive_match.group("val"))
            if _is_inactive_raw_token(val):
                out_parts.append(block)
                start = end
                continue
            line_end = inline_inactive_match.group("nl") or ""
            suffix = f"  {comment}" if comment else ""
            block_lines[0] = f"{inline_inactive_match.group('prefix')}inactive: true{suffix}{line_end}"
            new_block = "".join(block_lines)
        else:
            nl = "\r\n" if "\r\n" in block else "\n"
            insert_at = len(block_lines)
            while insert_at > 1 and (
                not block_lines[insert_at - 1].strip() or block_lines[insert_at - 1].lstrip(" \t").startswith("#")
            ):
                insert_at -= 1
            prefix = "".join(block_lines[:insert_at])
            suffix = "".join(block_lines[insert_at:])
            if prefix and not prefix.endswith(("\n", "\r")):
                prefix += nl
            new_block = prefix + f"{child_indent}inactive: true{nl}" + suffix

        out_parts.append(new_block)
        modified = True
        start = end

    if not modified:
        return yaml_content
    out_parts.extend(lines[section_end:])
    return "".join(out_parts)


def process_file(settings_path, engines_dir):
    """Check a settings YAML file and mark any missing engine modules as inactive.

    Returns True if the file was modified, False otherwise.
    """
    settings_path = os.path.abspath(settings_path)
    engines_dir = os.path.abspath(engines_dir)

    if not os.path.exists(settings_path):
        return False

    if not os.path.exists(engines_dir):
        raise FileNotFoundError(f"Engines directory not found: {engines_dir}")

    with _file_lock(settings_path):
        if not os.path.exists(settings_path):
            return False

        # newline="" keeps the file's original line endings (the rewrite preserves
        # them per engine block, and the docstring promises formatting retention).
        try:
            with open(settings_path, "r", encoding="utf-8", newline="") as f:
                raw_content = f.read()
        except UnicodeDecodeError as exc:
            raise ValueError(f"Invalid UTF-8 encoding in {settings_path}: {exc}") from exc

        has_bom = raw_content.startswith("\ufeff")
        yaml_content = raw_content[1:] if has_bom else raw_content

        engines = extract_engines(yaml_content)
        if not engines:
            return False

        missing_engines = []
        seen_names: set[str] = set()
        for engine_entry in engines:
            if not isinstance(engine_entry, dict):
                continue
            name = engine_entry.get("name")
            if not isinstance(name, str) or not name:
                continue
            if "engine" in engine_entry and engine_entry["engine"] is None:
                print(
                    f"Warning: engine entry '{name}' has explicit null 'engine:' value; skipping.",
                    file=sys.stderr,
                )
                continue
            engine_mod = engine_entry.get("engine", name)

            # Skip template or complex dynamic engines
            if isinstance(engine_mod, str) and re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", engine_mod):
                parts = engine_mod.split(".")
                mod_file = os.path.join(engines_dir, *parts) + ".py"
                pkg_init = os.path.join(engines_dir, *parts, "__init__.py")
                if (
                    not os.path.exists(mod_file)
                    and not os.path.exists(pkg_init)
                    and not _is_inactive_value(engine_entry.get("inactive"))
                    and name not in seen_names
                ):
                    seen_names.add(name)
                    missing_engines.append((name, engine_mod))

        if not missing_engines:
            return False

        modified_content = yaml_content
        for name, engine_mod in missing_engines:
            updated = disable_engine_in_text(modified_content, name)
            if updated != modified_content:
                print(f"Engine module missing: {engine_mod} (name: {name}) - marked inactive in settings.yml")
                modified_content = updated

        if modified_content != yaml_content:
            # Write back updated content while preserving all formatting, comments and BOM
            out_content = ("\ufeff" if has_bom else "") + modified_content
            _atomic_write(settings_path, out_content, encoding="utf-8", newline="")
            print(f"settings.yml updated successfully (comments preserved): {settings_path}")
            return True

        return False


def main():
    if len(sys.argv) < 3:
        print("Usage: disable-missing-engines.py <settings_path> <engines_dir>")
        sys.exit(1)

    settings_path = os.path.abspath(sys.argv[1])
    engines_dir = os.path.abspath(sys.argv[2])

    if not os.path.exists(settings_path):
        print(f"settings.yml not found at: {settings_path}")
        sys.exit(0)

    if not os.path.exists(engines_dir):
        print(f"engines directory not found at: {engines_dir}")
        sys.exit(1)

    try:
        changed = process_file(settings_path, engines_dir)
    except (ValueError, TimeoutError, OSError) as exc:
        print(f"Error processing {settings_path}: {exc}", file=sys.stderr)
        sys.exit(1)
    if not changed:
        print("No missing engines detected.")
    sys.exit(0)


if __name__ == "__main__":
    main()
