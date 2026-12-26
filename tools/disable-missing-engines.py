import errno
import os
import re
import shutil
import sys
import tempfile
import time
import types

yaml: types.ModuleType | None
try:
    import yaml
except ImportError:
    yaml = None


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

        indent = len(line) - len(line.lstrip(" \t"))

        if not in_engines:
            m = re.match(r"^engines\s*:(?:[ \t]*(?:#[^\r\n]*)?)?$", line)
            if m:
                in_engines = True
                engines_indent = 0
            continue

        # If indent is <= engines_indent and not a list item, engines section ended
        if engines_indent is not None and indent <= engines_indent and not line.lstrip().startswith("-"):
            break

        # Check for start of a new list item at the engines list level only (ignore nested lists)
        item_m = re.match(r"^([ \t]*)-[ \t]*(.*)$", line)
        if item_m and (item_indent is None or len(item_m.group(1)) == item_indent):
            if current_item is not None and "name" in current_item:
                if "engine" not in current_item:
                    current_item["engine"] = current_item["name"]
                engines.append(current_item)
            current_item = {}
            item_indent = len(item_m.group(1))
            prop_indent = None
            rest = item_m.group(2).strip()
            if rest:
                kv_m = re.match(r"^([a-zA-Z0-9_-]+)\s*:\s*(.*)$", rest)
                if kv_m:
                    k = kv_m.group(1)
                    v = _unquote(_strip_yaml_comment(kv_m.group(2)))
                    if k == "inactive":
                        current_item[k] = v.lower() in ("true", "yes", "on", "1")
                    else:
                        current_item[k] = v
            continue

        if current_item is not None and item_indent is not None and indent > item_indent:
            # Ignore nested list items inside engine properties (e.g. categories: - web)
            if line.lstrip().startswith("-"):
                continue
            if prop_indent is None:
                prop_indent = indent
            elif indent > prop_indent:
                # Ignore nested sub-mapping keys so they cannot overwrite top-level name/inactive
                continue
            kv_m = re.match(r"^[ \t]*([a-zA-Z0-9_-]+)\s*:\s*(.*)$", line)
            if kv_m:
                k = kv_m.group(1)
                v = _unquote(_strip_yaml_comment(kv_m.group(2)))
                if k == "inactive":
                    current_item[k] = v.lower() in ("true", "yes", "on", "1")
                else:
                    current_item[k] = v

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
        eng_match = re.match(r"^engines\s*:(?:[ \t]*(?:#[^\r\n]*)?)?(?:\r?\n)?$", line)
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
        cand_indent = len(cand) - len(cand.lstrip(" \t"))
        if cand_indent < engines_indent or (cand_indent == engines_indent and not cand.lstrip(" \t").startswith("-")):
            section_end = idx
            break

    item_pattern = re.compile(
        r"^(?P<indent>[ \t]*)-[ \t]*(?:name:\s*(?P<name>[^\r\n]*)|(?P<other>[^\r\n]*))(?:\r?\n)?$"
    )
    root_item_indent: int | None = None

    for start in range(engines_start_idx, section_end):
        line = lines[start]
        item_match = item_pattern.match(line)
        if not item_match:
            continue

        item_indent = item_match.group("indent")
        if root_item_indent is None:
            root_item_indent = len(item_indent)
        elif len(item_indent) > root_item_indent:
            # Skip nested sequence items (e.g., categories: - web)
            continue
        end = start + 1
        while end < section_end:
            candidate = lines[end]
            if re.match(rf"^{re.escape(item_indent)}-\s+", candidate):
                break
            if candidate.strip() and not candidate.lstrip().startswith("#"):
                candidate_indent = candidate[: len(candidate) - len(candidate.lstrip(" \t"))]
                if len(candidate_indent) <= len(item_indent):
                    break
            end += 1

        block = "".join(lines[start:end])
        block_lines = block.splitlines(keepends=True)
        child_indent = None
        for child_line in block_lines[1:]:
            if child_line.strip() and not child_line.lstrip().startswith("#"):
                child_indent = child_line[: len(child_line) - len(child_line.lstrip(" \t"))]
                if len(child_indent) > len(item_indent):
                    break
        if child_indent is None or len(child_indent) <= len(item_indent):
            child_indent = item_indent + "  "

        raw_name = item_match.group("name")
        if raw_name is None:
            # Look for a direct-child `name:` within this list item block
            name_m = re.search(rf"(?m)^{re.escape(child_indent)}name:\s*([^\r\n]*)", block)
            if name_m:
                raw_name = name_m.group(1).strip()

        if not raw_name:
            continue

        parsed_name = None
        if yaml is not None:
            try:
                parsed_name = yaml.safe_load(raw_name.strip())
            except yaml.YAMLError, ValueError, TypeError, AttributeError:
                pass
        if parsed_name is None:
            raw_uncommented = _strip_yaml_comment(raw_name)
            parsed_name = _unquote(raw_uncommented)
        if parsed_name != engine_name:
            continue

        inactive_match = re.search(rf"(?m)^{re.escape(child_indent)}inactive:[ \t]*([^\r\n]*)", block)
        inline_inactive_match = (
            re.match(rf"^({re.escape(item_indent)}-[ \t]*)inactive:[ \t]*([^\r\n]*)", block)
            if inactive_match is None
            else None
        )
        if inactive_match:
            val, comment = _split_yaml_comment(inactive_match.group(1))
            if val.lower() in ("true", "yes", "on", "1"):
                return yaml_content
            line_end = (
                "\r\n"
                if block[inactive_match.end() :].startswith("\r\n")
                else "\n"
                if block[inactive_match.end() :].startswith("\n")
                else ""
            )
            suffix = f"  {comment}" if comment else ""
            replacement = f"{child_indent}inactive: true{suffix}{line_end}"
            new_block = block[: inactive_match.start()] + replacement + block[inactive_match.end() + len(line_end) :]
        elif inline_inactive_match:
            val, comment = _split_yaml_comment(inline_inactive_match.group(2))
            if val.lower() in ("true", "yes", "on", "1"):
                return yaml_content
            line_end = (
                "\r\n"
                if block[inline_inactive_match.end() :].startswith("\r\n")
                else "\n"
                if block[inline_inactive_match.end() :].startswith("\n")
                else ""
            )
            suffix = f"  {comment}" if comment else ""
            replacement = f"{inline_inactive_match.group(1)}inactive: true{suffix}{line_end}"
            new_block = (
                block[: inline_inactive_match.start()]
                + replacement
                + block[inline_inactive_match.end() + len(line_end) :]
            )
        else:
            nl = "\r\n" if "\r\n" in block else "\n"
            insert_at = len(block_lines)
            while insert_at > 0 and not block_lines[insert_at - 1].strip():
                insert_at -= 1
            prefix = "".join(block_lines[:insert_at])
            suffix = "".join(block_lines[insert_at:])
            if prefix and not prefix.endswith(("\n", "\r")):
                prefix += nl
            new_block = prefix + f"{child_indent}inactive: true{nl}" + suffix

        return "".join(lines[:start]) + new_block + "".join(lines[end:])

    return yaml_content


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

    # newline="" keeps the file's original line endings (the rewrite preserves
    # them per engine block, and the docstring promises formatting retention).
    with open(settings_path, "r", encoding="utf-8", newline="") as f:
        raw_content = f.read()
    has_bom = raw_content.startswith("\ufeff")
    yaml_content = raw_content[1:] if has_bom else raw_content

    engines = extract_engines(yaml_content)
    if not engines:
        return False

    missing_engines = []
    for engine_entry in engines:
        if not isinstance(engine_entry, dict):
            continue
        name = engine_entry.get("name")
        if not isinstance(name, str) or not name:
            continue
        engine_mod = engine_entry.get("engine", name)

        # Skip template or complex dynamic engines
        if isinstance(engine_mod, str) and re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*", engine_mod):
            parts = engine_mod.split(".")
            mod_file = os.path.join(engines_dir, *parts) + ".py"
            pkg_init = os.path.join(engines_dir, *parts, "__init__.py")
            if not os.path.exists(mod_file) and not os.path.exists(pkg_init) and not engine_entry.get("inactive"):
                missing_engines.append((name, engine_mod))

    if not missing_engines:
        return False

    modified_content = yaml_content
    for name, engine_mod in missing_engines:
        print(f"Engine module missing: {engine_mod} (name: {name}) - marking inactive in settings.yml")
        modified_content = disable_engine_in_text(modified_content, name)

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

    changed = process_file(settings_path, engines_dir)
    if not changed:
        print("No missing engines detected.")
    sys.exit(0)


if __name__ == "__main__":
    main()
