"""Markdown copies of the public guides, for AI assistants: /docs/roles.md for /docs/roles.

Made from the rendered page, so a copy says what the page says and cannot fall behind it.
Only our own templates (templates/site/) go through this: it knows the tags they use and is
not a general HTML converter.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

_VOID = frozenset({"br", "hr", "img", "input", "link", "meta", "wbr"})
_HEADINGS = {"h1": "# ", "h2": "## ", "h3": "### "}
_MARKS = {"b": "**", "strong": "**", "i": "*", "em": "*", "code": "`"}
# Menus, the sign-in box, step numbers and the date (written separately) are not the guide.
_SKIP_CLASSES = frozenset({"guide-cta", "guide-updated", "eye"})
_SPECIAL = re.compile(r"([\\*<\[\]])")


class _Guide(HTMLParser):
    def __init__(self, base: str, path: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base, self.path = base, path
        self.blocks: list[str] = []
        self.text = ""  # the block being read
        self.prefix = ""  # what the block starts with: a heading mark or a list marker
        self.open: list[tuple[str, bool]] = []  # every open tag, and whether it hides its text
        self.inside = False  # within the guide's <article>
        self.pre = False
        self.lists: list[int | None] = []  # the next number of each open list; None is a bullet
        self.links: list[str] = []
        self.row: list[str] | None = None

    def _hidden(self) -> bool:
        return not self.inside or any(hides for _, hides in self.open)

    def _address(self, href: str) -> str:
        if href.startswith("#"):
            return f"{self.base}{self.path}{href}"
        return self.base + href if href.startswith("/") else href

    def _flush(self) -> None:
        text = self.text.strip("\n") if self.pre else " ".join(self.text.split())
        if text:
            self.blocks.append(f"```\n{text}\n```" if self.pre else self.prefix + text)
        self.text = self.prefix = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        at = {name: value or "" for name, value in attrs}
        classes = set(at.get("class", "").split())
        if tag == "article":
            self.inside = True
        if tag not in _VOID:
            hides = tag == "nav" or bool(classes & _SKIP_CLASSES) or at.get("aria-hidden") == "true"
            self.open.append((tag, hides))
        if self._hidden():
            return
        if tag in _HEADINGS:
            self._flush()
            self.prefix = _HEADINGS[tag]
        elif tag in ("p", "table", "caption", "figcaption", "div", "section", "figure"):
            if self.row is None and not (self.lists and tag == "p"):
                self._flush()
        elif tag in ("ul", "ol"):
            self._flush()
            self.lists.append(1 if tag == "ol" else None)
        elif tag == "li":
            self._flush()
            number = self.lists[-1]
            self.prefix = "   " * (len(self.lists) - 1) + (
                "- " if number is None else f"{number}. "
            )
            if number is not None:
                self.lists[-1] = number + 1
        elif tag == "pre":
            self._flush()
            self.pre = True
        elif tag == "tr":
            self._flush()
            self.row = []
        elif tag == "a":
            if "guide-card" in classes:  # a card is one link with a title and a sentence
                self._flush()
                self.prefix = "- "
            self.links.append(self._address(at.get("href", "")))
            self.text += "["
        elif tag in _MARKS and not self.pre:
            self.text += _MARKS[tag]
        elif tag == "span" and "muted" in classes and self.links:
            self.text = f"{self.text.rstrip()}]({self.links[-1]}): "
            self.links[-1] = ""
        elif tag == "br":
            self.text += " "

    def handle_endtag(self, tag: str) -> None:
        shown = not self._hidden()
        while self.open and self.open.pop()[0] != tag:
            pass
        if tag == "article":
            self._flush()
            self.inside = False
        if not shown:
            return
        if tag in ("td", "th") and self.row is not None:
            self.row.append(" ".join(self.text.split()).replace("|", "\\|"))
            self.text = ""
        elif tag == "tr" and self.row is not None:
            self.blocks.append("| " + " | ".join(self.row) + " |")
            self.row = None
        elif tag == "thead" and self.blocks:
            columns = self.blocks[-1].replace("\\|", "").count("|") - 1
            self.blocks.append("|" + " --- |" * columns)
        elif tag == "pre":
            self._flush()
            self.pre = False
        elif tag in ("ul", "ol"):
            self._flush()
            self.lists.pop()
        elif tag == "a":
            address = self.links.pop()
            if address:
                self.text += f"]({address})"
            else:
                self._flush()  # the end of a card
        elif tag in _MARKS and not self.pre:
            self.text += _MARKS[tag]
        elif tag in {*_HEADINGS, "li", "caption", "figcaption"} or (
            tag == "p" and self.row is None and not self.lists
        ):
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._hidden():
            return
        literal = self.pre or any(tag == "code" for tag, _ in self.open)
        self.text += data if literal else _SPECIAL.sub(r"\\\1", data)


def _tight(block: str) -> str:
    """Which kind of line this is; two of one kind in a row need no blank line between them."""
    if block.startswith("|"):
        return "table"
    return "list" if re.match(r" *(-|\d+\.) ", block) else ""


def guide_markdown(page_html: str, path: str, base: str = "", updated: str = "") -> str:
    """The guide in a rendered page as Markdown. Links are absolute when `base` is known."""
    parser = _Guide(base, path)
    parser.feed(page_html)
    parser.close()
    blocks = parser.blocks
    note = f"Page: {base}{path}" + (f" (updated {updated})" if updated else "")
    out = f"{blocks[0]}\n\n{note}"
    previous = ""
    for block in blocks[1:]:
        kind = _tight(block)
        out += ("\n" if kind and kind == previous else "\n\n") + block
        previous = kind
    return out + "\n"
