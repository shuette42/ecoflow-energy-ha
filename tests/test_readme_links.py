"""The front page and the documentation tree must not carry dead links.

The README is also the page Home Assistant shows in its Marketplace, which
strips ids and styles and rewrites relative image paths. These checks pin the
parts of that contract a file can show: every relative link and anchor
resolves, images are small `./images/` Markdown pictures, the GitHub-only
markers are balanced, and nothing the Marketplace drops is used.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
README = REPO_ROOT / "README.md"
DOC_FILES = sorted(
    [README, REPO_ROOT / "SUPPORT.md", REPO_ROOT / "CONTRIBUTING.md"]
    + list((REPO_ROOT / "documentation").rglob("*.md"))
)

_LINK_RE = re.compile(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_MAX_IMAGE_BYTES = 300 * 1024


def _lines_outside_fences(text: str) -> list[str]:
    kept: list[str] = []
    fenced = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            kept.append(line)
    return kept


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, markup and punctuation gone."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = text.replace("`", "").replace("*", "").lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    found: set[str] = set()
    for line in _lines_outside_fences(path.read_text(encoding="utf-8")):
        match = _HEADING_RE.match(line)
        if match:
            found.add(_slug(match.group(2)))
    return found


def broken_links(path: Path) -> list[str]:
    """Every relative link or anchor of `path` that does not resolve."""
    problems: list[str] = []
    text = "\n".join(_lines_outside_fences(path.read_text(encoding="utf-8")))
    for target in _LINK_RE.findall(text):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target):
            continue
        file_part, _, fragment = target.partition("#")
        resolved = path if not file_part else (path.parent / file_part).resolve()
        if not resolved.exists():
            problems.append(f"{path.name}: {target} (no such file)")
            continue
        if fragment and resolved.suffix == ".md" and fragment not in _anchors(resolved):
            problems.append(f"{path.name}: {target} (no such heading)")
    return problems


@pytest.mark.parametrize("path", DOC_FILES, ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_relative_links_and_anchors_resolve(path: Path) -> None:
    assert broken_links(path) == []


def test_link_check_catches_a_dead_file_and_a_dead_anchor(tmp_path: Path) -> None:
    """Positive control: the check must fire on known bad links."""
    (tmp_path / "other.md").write_text("# Real heading\n", encoding="utf-8")
    page = tmp_path / "page.md"
    page.write_text(
        "[ok](other.md#real-heading) [gone](missing.md) [bad](other.md#nope)\n",
        encoding="utf-8",
    )
    found = broken_links(page)
    assert len(found) == 2
    assert any("missing.md" in item for item in found)
    assert any("#nope" in item for item in found)


def test_readme_has_no_anchor_links_and_nothing_the_marketplace_strips() -> None:
    text = README.read_text(encoding="utf-8")
    assert "](#" not in text, "anchors do nothing in the Marketplace, link a file"
    assert "<svg" not in text
    assert "<img" not in text, "HACS only rewrites Markdown image syntax"
    assert not re.search(r"""\s(align|style|class|id)=["']""", text), (
        "the Marketplace strips these HTML attributes"
    )


def test_readme_github_only_markers_are_balanced() -> None:
    lines = README.read_text(encoding="utf-8").splitlines()
    depth = 0
    for line in lines:
        if "ha-marketplace:exclude-start" in line:
            assert depth == 0, "nested exclude-start"
            depth = 1
        elif "ha-marketplace:exclude-end" in line:
            assert depth == 1, "exclude-end without a start"
            depth = 0
    assert depth == 0, "an unbalanced end hides the rest of the page"


def test_readme_images_are_small_relative_markdown_pictures() -> None:
    text = README.read_text(encoding="utf-8")
    local = [t for t in re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", text) if "://" not in t]
    assert local, "the page has no pictures"
    for target in local:
        assert target.startswith("./images/"), target
        size = (REPO_ROOT / target).stat().st_size
        assert size < _MAX_IMAGE_BYTES, f"{target} is {size} bytes"
    for alt in re.findall(r"!\[([^\]]*)\]\(\./images/", text):
        assert len(alt) > 20, "a picture needs a full alt text"


def test_readme_stays_a_short_front_page() -> None:
    assert len(README.read_text(encoding="utf-8").splitlines()) <= 170
