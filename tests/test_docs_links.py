"""Check that repository-relative documentation links reach files and headings."""

import re
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt

_REPOSITORY = Path(__file__).resolve().parents[1]
_DOCS = _REPOSITORY / "docs"
_MARKDOWN = MarkdownIt()


def _link_targets(document: Path) -> list[tuple[int, str]]:
    """Return links and the starting lines of their Markdown blocks."""
    targets = []
    for token in _MARKDOWN.parse(document.read_text(encoding="utf-8")):
        if token.type != "inline" or token.map is None:
            continue
        for child in token.children or []:
            if child.type == "link_open":
                target = child.attrGet("href")
            elif child.type == "image":
                target = child.attrGet("src")
            else:
                continue
            if isinstance(target, str) and target:
                targets.append((token.map[0] + 1, target))
    return targets


@cache
def _heading_anchors(document: Path) -> set[str]:
    tokens = _MARKDOWN.parse(document.read_text(encoding="utf-8"))
    anchors: set[str] = set()
    for opening, inline in zip(tokens, tokens[1:], strict=False):
        if opening.type != "heading_open":
            continue
        text = "".join(
            child.content
            for child in inline.children or []
            if child.type in {"text", "code_inline", "image"}
        )
        slug = re.sub(r"[^\w -]", "", text.lower()).replace(" ", "-")
        anchor = slug
        suffix = 0
        while anchor in anchors:
            suffix += 1
            anchor = f"{slug}-{suffix}"
        anchors.add(anchor)
    return anchors


def test_documentation_relative_links_resolve() -> None:
    broken = []
    documents = sorted([*_DOCS.rglob("*.md"), *_REPOSITORY.glob("*.md")])
    for document in documents:
        for line, target in _link_targets(document):
            parsed = urlsplit(target)
            if parsed.scheme or parsed.netloc:
                continue
            destination = document.parent / unquote(parsed.path) if parsed.path else document
            location = f"{document.relative_to(_REPOSITORY).as_posix()}:{line}: {target}"
            if not destination.exists():
                broken.append(f"{location} (missing path)")
            elif (
                parsed.fragment
                and destination.suffix == ".md"
                and destination.is_file()
                and unquote(parsed.fragment) not in _heading_anchors(destination.resolve())
            ):
                broken.append(f"{location} (missing heading)")

    assert not broken, "Broken documentation links:\n" + "\n".join(broken)
