"""Compare the key tree of config/config.toml with config/config_example.toml.

Catches the "forgot to copy the new section into config.toml" mistake after pulling an update, and stale
keys that the code no longer reads. Prints key paths and value types only, never values (the config holds
tokens), so the output is safe to paste anywhere.

    uv run python -m scripts.check_config                 # exit 1 when keys are missing or types differ
    uv run python -m scripts.check_config --strict        # keys only in config.toml fail too
    uv run python -m scripts.check_config --config other.toml --example config/config_example.toml

* Provider sections are named by you (`[api_token.<name>]`), so they are compared by shape: every key of
  every provider must be a key some example provider has. A missing provider is never reported.
* Free-form tables (`extra_body`, `[usage.daily_limits]`, `[milestones.webhooks]`) have keys only you know: not compared.
* Keys that are commented out in the example (`# [[rss.feed]]`, `# url = …`) are documented options: having
  them only in config.toml is fine, and `--strict` doesn't count them.
"""
from __future__ import annotations

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG = Path("config/config.toml")
DEFAULT_EXAMPLE = Path("config/config_example.toml")
DYNAMIC_TABLES = ("api_token",)  # children are names you choose; compared as `api_token.*`
FREEFORM = ("api_token.*.extra_body", "usage.daily_limits", "milestones.webhooks")  # nothing below these is compared

TABLE, ARRAY_OF_TABLES = "table", "array of tables"

_HEADER_RE = re.compile(r"^\s*(\[\[?)\s*([^\]#]+?)\s*\]\]?\s*(?:#.*)?$")
_COMMENTED_HEADER_RE = re.compile(r"^\s*#\s*(\[\[?)\s*([A-Za-z0-9_.\-]+)\s*\]\]?\s*$")
_COMMENTED_KEY_RE = re.compile(r"^\s*#\s*([A-Za-z0-9_\-]+)\s*=")


def type_name(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return TABLE
    if isinstance(value, list):
        return ARRAY_OF_TABLES if value and all(isinstance(v, dict) for v in value) else "array"
    return type(value).__name__  # dates and times


def normalize(path: str) -> str:
    """`api_token.ggchan.model` -> `api_token.*.model`."""
    parts = path.split(".")
    for i, part in enumerate(parts[:-1]):
        if part in DYNAMIC_TABLES and (i == 0 or parts[i - 1] != "*"):
            parts[i + 1] = "*"
    return ".".join(parts)


def is_freeform(path: str) -> bool:
    return any(path.startswith(f"{root}.") for root in FREEFORM)


def flatten(data: dict, prefix: str = "") -> dict[str, str]:
    """Normalized key path -> type, in file order. Tables are entries too; the items of an array of
    tables share one `path[]` subtree (the union of their keys)."""
    out: dict[str, str] = {}
    for key, value in data.items():
        path = normalize(f"{prefix}.{key}" if prefix else key)
        if is_freeform(path):
            continue
        kind = type_name(value)
        out.setdefault(path, kind)
        if kind == TABLE:
            out.update({k: v for k, v in flatten(value, path).items() if k not in out})
        elif kind == ARRAY_OF_TABLES:
            for item in value:
                out.update({k: v for k, v in flatten(item, f"{path}[]").items() if k not in out})
    return out


def commented_keys(text: str) -> set[str]:
    """Key paths that appear only in comments of the example (documented, optional)."""
    found: set[str] = set()
    section = ""
    for line in text.splitlines():
        if m := _HEADER_RE.match(line):
            section = m[2].replace(" ", "")
        elif m := _COMMENTED_HEADER_RE.match(line):
            section = m[2] + ("[]" if m[1] == "[[" else "")
            found.add(normalize(m[2]))
        elif m := _COMMENTED_KEY_RE.match(line):
            found.add(normalize(f"{section}.{m[1]}" if section else m[1]))
    return found


def parent(path: str) -> str | None:
    if "." not in path:
        return None
    up = path.rsplit(".", 1)[0]
    return up.removesuffix("[]")


def _under_reported(path: str, reported: set[str]) -> bool:
    up = parent(path)
    while up is not None:
        if up in reported:
            return True
        up = parent(up)
    return False


def _dynamic(path: str) -> bool:
    return any(path.startswith(f"{root}.*") for root in DYNAMIC_TABLES)


@dataclass
class Report:
    missing: list[tuple[str, str, int]] = field(default_factory=list)  # (path, type, keys below it)
    type_diffs: list[tuple[str, str, str]] = field(default_factory=list)  # (path, config type, example type)
    extra: list[tuple[str, str, bool]] = field(default_factory=list)  # (path, type, commented out in the example)

    def problems(self, *, strict: bool) -> int:
        undocumented = sum(1 for *_, documented in self.extra if not documented)
        return len(self.missing) + len(self.type_diffs) + (undocumented if strict else 0)


def compare(config: dict, example: dict, example_text: str = "") -> Report:
    have, want = flatten(config), flatten(example)
    documented = commented_keys(example_text)
    report = Report()

    reported: set[str] = set()
    for path, kind in want.items():
        if path in have or _dynamic(path) or _under_reported(path, reported):
            continue
        below = sum(1 for p in want if p.startswith((f"{path}.", f"{path}[].")))
        report.missing.append((path, kind, below))
        reported.add(path)

    reported.clear()
    for path, kind in have.items():
        if path in want:
            if kind != want[path]:
                report.type_diffs.append((path, kind, want[path]))
        elif not _under_reported(path, reported):
            report.extra.append((path, kind, path in documented))
            reported.add(path)
    return report


def render(report: Report, config_name: str, example_name: str) -> str:
    lines: list[str] = []
    if report.missing:
        lines.append(f"Missing from {config_name} (in the example; the code uses its built-in default, if it has one):")
        for path, kind, below in report.missing:
            extent = f"whole {kind}, {below} key{'s' * (below != 1)}" if below else kind
            lines.append(f"  - {path}  ({extent})")
    if report.type_diffs:
        lines.append("Type differs:")
        lines.extend(f"  - {path}: {config_name} has {mine}, the example has {theirs}"
                     for path, mine, theirs in report.type_diffs)
    if report.extra:
        lines.append(f"Only in {config_name}:")
        for path, kind, documented in report.extra:
            note = "commented out in the example (optional)" if documented else "not in the example: renamed or removed?"
            lines.append(f"  - {path}  ({kind}) — {note}")
    return "\n".join(lines) if lines else f"{config_name} has every key of {example_name}, with the same types."


def _load(path: Path) -> tuple[dict, str]:
    text = path.read_text(encoding="utf-8")
    return tomllib.loads(text), text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare config.toml's key tree with the example (values never shown).")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--example", type=Path, default=DEFAULT_EXAMPLE)
    parser.add_argument("--strict", action="store_true", help="keys only in config.toml (not commented in the example) fail too")
    args = parser.parse_args(argv)

    try:
        config, _ = _load(args.config)
        example, example_text = _load(args.example)
    except FileNotFoundError as e:
        print(f"Not found: {e.filename}", file=sys.stderr)
        return 2
    except tomllib.TOMLDecodeError as e:  # the message has line and column, not the value
        print(f"Not valid TOML: {e}", file=sys.stderr)
        return 2

    report = compare(config, example, example_text)
    print(render(report, args.config.name, args.example.name))
    return 1 if report.problems(strict=args.strict) else 0


if __name__ == "__main__":
    sys.exit(main())
