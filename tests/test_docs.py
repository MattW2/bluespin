"""Check that relative Markdown links resolve inside the repository."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKDOWN_FILES = [
    ROOT / "README.md",
    ROOT / "AGENTS.md",
    *sorted((ROOT / "docs").rglob("*.md")),
    *sorted((ROOT / "source").glob("*.md")),
]
LINK = re.compile(r"\]\(([^)]+)\)")


def _links(text: str):
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for match in LINK.finditer(line):
            yield match.group(1).strip()


def test_relative_markdown_links_exist() -> None:
    problems = []
    for path in MARKDOWN_FILES:
        assert path.is_file(), path
        for target in _links(path.read_text(encoding="utf-8")):
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            local = target.split("#", 1)[0]
            if not local:
                continue
            resolved = (path.parent / local).resolve()
            if not resolved.exists():
                problems.append(f"{path.relative_to(ROOT)} -> {target}")
    assert not problems, "Broken relative links:\n" + "\n".join(problems)


def test_no_absolute_file_urls() -> None:
    offenders = [
        f"{path.relative_to(ROOT)} -> {target}"
        for path in MARKDOWN_FILES
        for target in _links(path.read_text(encoding="utf-8"))
        if target.startswith("file:///")
    ]
    assert not offenders, f"Absolute file:/// links in {offenders}"
