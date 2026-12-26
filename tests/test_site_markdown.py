"""The Markdown copies of the public guides (site_markdown.py): complete, and nothing extra."""

import html
import re

import pytest

from scoped_drive_mcp.site_markdown import guide_markdown
from scoped_drive_mcp.site_pages import SITE_PAGES
from tests.conftest import BASE_URL
from tests.dash import client

BASE = BASE_URL.rstrip("/")

PATHS = [p.path for p in SITE_PAGES]


@pytest.fixture
def c(p2_app):
    return client(p2_app)


def _plain(text: str) -> str:
    """Letters and digits only, so marks, spacing and escapes do not matter."""
    return re.sub(r"[\W_]+", "", text)


@pytest.mark.parametrize("path", PATHS)
def test_guide_is_served_as_markdown(c, path: str) -> None:
    r = c.get(f"{path}.md")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert r.headers["link"] == f'<{BASE}{path}>; rel="canonical"'
    assert "s-maxage" in r.headers["cache-control"] and "set-cookie" not in r.headers
    assert r.text.startswith("# ") and f"Page: {BASE}{path} (updated 20" in r.text
    prose = re.sub(r"```.*?```|`[^`\n]*`", "", r.text, flags=re.S)
    assert not re.search(r"(?<!\\)<", prose), "HTML left in the Markdown"
    assert "](/" not in r.text and "](#" not in r.text, "links must be absolute"
    assert f'type="text/markdown" href="{BASE}{path}.md"' in c.get(path).text


@pytest.mark.parametrize("path", PATHS)
def test_markdown_says_everything_the_page_says(c, path: str) -> None:
    page = c.get(path).text
    body = page.split('<div class="guide-body">', 1)[1].split('<section class="guide-cta"', 1)[0]
    body = re.sub(r"<nav.*?</nav>", "", body, flags=re.S)
    # Link addresses are in the Markdown only.
    copy = _plain(re.sub(r"\]\([^)\s]*\)", "]", c.get(f"{path}.md").text))
    pieces = re.findall(r"<(p|li|td|th|h2|h3|pre|caption|figcaption)\b[^>]*>(.*?)</\1>", body, re.S)
    assert pieces or path == "/docs"
    for _tag, piece in pieces:
        piece = re.sub(r'<span class="eye">.*?</span>', "", piece)
        piece = re.sub(r'<span [^>]*aria-hidden="true">.*?</span>', "", piece)
        words = _plain(html.unescape(re.sub(r"<[^>]+>", "", piece)))
        assert words in copy, piece


def test_the_marks_come_out_right() -> None:
    page = (
        "<nav>menu</nav><article><h1>Title</h1>"
        '<p>See <a href="/faq">the <b>FAQ</b></a> and <a href="#x">below</a>: 2 * 3 &lt; 7.</p>'
        "<ol><li>One <code>a_b</code></li><li>Two</li></ol><ul><li>Dot</li></ul>"
        "<table><caption>Cap</caption><thead><tr><th>A</th><th>B</th></tr></thead>"
        "<tbody><tr><th>x|y</th><td>z</td></tr></tbody></table>"
        "<pre><code>if a &lt; b:\n    c()</code></pre>"
        '<section class="guide-cta"><p>Sign in</p></section></article><p>footer</p>'
    )
    assert guide_markdown(page, "/docs/t", "https://s.example", "2026-12-22") == (
        "# Title\n\nPage: https://s.example/docs/t (updated 2026-12-22)\n\n"
        "See [the **FAQ**](https://s.example/faq) and [below](https://s.example/docs/t#x): "
        "2 \\* 3 \\< 7.\n\n"
        "1. One `a_b`\n2. Two\n- Dot\n\nCap\n\n"
        "| A | B |\n| --- | --- |\n| x\\|y | z |\n\n"
        "```\nif a < b:\n    c()\n```\n"
    )
