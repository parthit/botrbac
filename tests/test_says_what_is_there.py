"""What the pages, the guides and the messages point at is there: links and the place on the
page they jump to, the buttons' addresses, `botrbac` commands, and names in code type. Each
was found by a person who followed one that led nowhere, usually after a rename.
"""

import ast
import re
import shlex
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit

import pytest
from starlette.routing import Match, Mount, Route

from botrbac_cli.main import build_parser
from tests.conftest import BASE_URL, OffLoopStore
from tests.everything import World, build, pages

ROOT = Path(__file__).resolve().parent.parent


class Page(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.links: set[str] = set()
        self.ids: set[str] = set()
        self.forms: set[tuple[str, str]] = set()
        self.fields: list[tuple[str, dict[str, str]]] = []  # each POST form: action, fields
        self.choices: dict[tuple[str, str], set[str]] = {}  # (action, name): what is offered
        self._form: dict[str, str] | None = None
        self._select = ""
        self.feed(text)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        if tag == "select":
            self._select = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        has = dict(attrs)
        if has.get("id"):
            self.ids.add(str(has["id"]))
        if tag in ("a", "area") and has.get("href") is not None:
            self.links.add(str(has["href"]))
        if tag == "form":
            self._form = {}
            if str(has.get("method") or "").upper() == "POST":
                self.fields.append((str(has.get("action") or ""), self._form))
        given = tag in ("input", "select", "textarea", "button") and has.get("name")
        if given and self._form is not None:
            self._form.setdefault(str(has["name"]), str(has.get("value") or ""))
        if self.fields and self._form is self.fields[-1][1] and self._form is not None:
            self._select = str(has["name"]) if tag == "select" and given else self._select
            name = str(has.get("name") or "") if has.get("type") == "radio" else self._select
            if name and tag in ("input", "option"):
                offered = self.choices.setdefault((self.fields[-1][0], name), set())
                offered.add(str(has.get("value") or ""))
                if "selected" in has or "checked" in has or not self._form.get(name):
                    self._form[name] = str(has.get("value") or "")
        if tag == "form":
            self.forms.add((str(has.get("method") or "get").upper(), str(has.get("action") or "")))
        if has.get("formaction"):
            self.forms.add(("POST", str(has["formaction"])))


@pytest.fixture(scope="module")
def world() -> World:
    return build(OffLoopStore())


@pytest.fixture(scope="module", params=["signed in", "signed out"])
def seen(request: pytest.FixtureRequest, world: World) -> dict[str, Page]:
    if request.param == "signed out":
        world.owner.cookies.clear()
    get = world.page if request.param == "signed in" else world.owner.get
    found = {}
    for path in pages(world.app, world.ids):
        r = get(path)
        if r.status_code == 200 and "text/html" in r.headers.get("content-type", ""):
            found[path] = Page(r.text)
    assert len(found) > 20
    return found


def _inside(page: str, link: str) -> str | None:
    """`link` on `page` as a path of this site, or None for one that leads elsewhere."""
    whole = urljoin(BASE_URL + page, link)
    if urlsplit(whole).scheme not in ("http", "https") or not whole.startswith(BASE_URL + "/"):
        return None
    return whole.removeprefix(BASE_URL)


def test_every_link_leads_somewhere(world: World, seen: dict[str, Page]) -> None:
    signed_in = "/overview" in seen
    known = dict(seen)
    wrong = []
    for page, has in seen.items():
        for link in sorted(has.links):
            target = _inside(page, link)
            if target is None:
                continue
            path, spot = urldefrag(target)
            if path not in known:
                r = (world.page if signed_in else world.owner.get)(path)
                if r.status_code >= 400:
                    wrong.append(f"{page} links to {path}, which answers {r.status_code}")
                html = "text/html" in r.headers.get("content-type", "")
                known[path] = Page(r.text if html else "")
                if r.status_code != 200 or not html:
                    known[path].ids.add("*")  # sent on, or a file: nothing to jump to here
            ids = known[path].ids
            if spot and spot not in ids and "*" not in ids:
                wrong.append(f"{page} links to #{spot} on {path}, which has no such place")
    assert not wrong, "\n".join(sorted(set(wrong)))


def _takes(routes: object, method: str, path: str) -> bool:
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}
    return any(
        isinstance(route, Route | Mount) and route.matches(scope)[0] == Match.FULL
        for route in routes  # type: ignore[attr-defined]
    )


def test_every_form_has_an_address_that_takes_it(world: World, seen: dict[str, Page]) -> None:
    wrong = []
    for page, has in seen.items():
        for method, action in has.forms:
            target = _inside(page, action)
            if target is None:
                continue
            path = urlsplit(target).path
            if not _takes(world.app.routes, method, path):
                wrong.append(f"{page}: {method} {path}")
    assert not wrong, "\n".join(sorted(set(wrong)))


def test_every_page_link_opens_the_tab_it_names(seen: dict[str, Page]) -> None:
    """`?tab=` with a name the page does not know opens the first tab without a word."""
    known = {
        value
        for path in (ROOT / "src/botrbac_server/pages").glob("*.py")
        for value in re.findall(r'"([a-z_-]+)"', path.read_text(encoding="utf-8"))
    }
    for page, has in seen.items():
        for link in has.links:
            for tab in parse_qs(urlsplit(link).query).get("tab", []):
                assert tab in known, f"{page} links to tab {tab}"


# ---- commands -------------------------------------------------------------------------------

_COMMAND = re.compile(r"(?<![\w./@~-])botrbac ((?:--home \S+ )?[a-z][^`\n<>|&;()“”]*)")


def _guides() -> list[Path]:
    """What people and assistants are told now: not the record of what was true then."""
    then = {"CHANGELOG.md", "audits", "agent-text-audit.md"}
    guides = [*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")]
    return [path for path in guides if not then & set(path.relative_to(ROOT).parts)]


def _texts() -> Iterator[tuple[str, str]]:
    """The guides' code, and every text in the program, with where it stands."""
    for path in _guides():
        text = path.read_text(encoding="utf-8")
        for code in re.findall(r"^```[^\n]*\n(.*?)^```|`([^`\n]+)`", text, re.M | re.S):
            yield str(path.relative_to(ROOT)), "".join(code)
    for path in (ROOT / "src").rglob("*.html"):
        for code in re.findall(r"<code[^>]*>([^<{]+)</code>", path.read_text(encoding="utf-8")):
            yield str(path.relative_to(ROOT)), code
    for path in (ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                yield f"{path.relative_to(ROOT)}:{node.lineno}", node.value


def _parse(words: list[str], capsys: pytest.CaptureFixture[str]) -> str:
    """Why the command line does not take `words`, or "". One that stops short of what it
    needs ("`botrbac hooks install` adds…") is not wrong."""
    if "--" in words:
        words = words[: words.index("--")]
    try:
        build_parser().parse_args(words)
    except SystemExit:
        said = capsys.readouterr().err
        return said if "invalid choice" in said or "unrecognized" in said else ""
    return ""


def test_every_botrbac_command_named_is_one(capsys: pytest.CaptureFixture[str]) -> None:
    [sub] = [a for a in build_parser()._actions if a.dest == "cmd"]
    commands = set(sub.choices or ())
    wrong, found = [], 0
    for where, text in _texts():
        code = where.endswith(".md") or ".html" in where
        for match in _COMMAND.finditer(text):
            line = match[1].split("#")[0].strip().rstrip(".,:")
            words = line.split()
            first = words[2] if words[0] == "--home" and len(words) > 2 else words[0]
            if first not in commands:
                # In a sentence "botrbac blocks it" is a verb. In code type it is a command.
                if code and re.fullmatch(r"botrbac [a-z-]+", text.strip()):
                    wrong.append(f"{where}: botrbac {line}")
                continue
            found += 1
            if not code or re.search(r"[…─:\[\]{}]|\.\.\.| [A-Z]+\b", line):
                continue  # words run on, a drawing or an error message, or a blank to fill in
            try:
                given = shlex.split(line)
            except ValueError:
                continue
            if len(given) > 1 and (why := _parse(given, capsys)):
                wrong.append(f"{where}: botrbac {line}: {why.splitlines()[-1]}")
    assert found > 100
    assert not wrong, "\n".join(sorted(set(wrong)))


# ---- names ----------------------------------------------------------------------------------

# Names of other programs' things, which this code never spells.
OTHERS = {
    "redirect_uri_mismatch",  # Google's error page
    "require_code_owner_reviews", "required_approving_review_count",  # GitHub's settings
    "allowed_tools",  # xAI's
    "CRONCIERGE_TOKEN",  # Croncierge's setting
    "account_unreadable",  # built from two parts: signin.py, f"account_{outcome}"
    "get_exec", "get_script", "list_commands", "read_and_send",  # made-up tool names
}  # fmt: skip


def test_every_name_in_code_type_is_in_the_code() -> None:
    """`like_this` or `LIKE_THIS` in the guides is a tool, a setting, a field or an error that
    exists. After a rename the guide keeps the old one, and nobody can find it."""
    code = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for folder in ("src", "api", "scripts", ".github", "tests")
        for path in (ROOT / folder).rglob("*")
        if path.is_file() and path.suffix in {".py", ".yml", ".html", ".js", ".sh", ".json", ""}
    )
    for name in ("pyproject.toml", ".env.example"):
        code += (ROOT / name).read_text(encoding="utf-8")
    known = set(re.findall(r"\w+", code)) | OTHERS
    known |= {name.upper() for name in known}  # a setting is `lower` in Settings
    wrong = []
    for path in _guides():
        for name in re.findall(r"`([A-Za-z]\w*_\w+)`", path.read_text(encoding="utf-8")):
            if name not in known:
                wrong.append(f"{path.relative_to(ROOT)}: `{name}`")
    assert not wrong, "\n".join(sorted(set(wrong)))


@pytest.mark.parametrize("path", ["/no-such-page", "/files/no-such-page", "/terminal/nothing"])
@pytest.mark.parametrize("who", ["signed in", "signed out"])
def test_an_address_that_is_not_there_says_so(world: World, who: str, path: str) -> None:
    """Not the sign-in page, and not "something went wrong"."""
    if who == "signed out":
        world.owner.cookies.clear()
    r = (world.page if who == "signed in" else world.owner.get)(path)
    assert r.status_code == 404
    title = re.search(r"<title>(.*?)</title>", r.text)
    heading = re.search(r"<h1[^>]*>(.*?)</h1>", r.text)
    assert title and "not found" in title[1].lower(), title
    assert heading and "not found" in heading[1].lower(), heading


def test_the_menu_marks_the_page_you_are_on(world: World) -> None:
    menu = re.search(r'(?s)<nav[^>]*id="site-nav".*?</nav>', world.page("/files").text)
    assert menu
    leads = set(re.findall(r'href="(/[^"#?]*)"', menu[0]))
    assert len(leads) > 4
    for path in leads:
        text = re.search(r'(?s)<nav[^>]*id="site-nav".*?</nav>', world.page(path).text)
        if text is None:  # a page of its own, such as the docs
            continue
        marked = re.findall(r'<a [^>]*aria-current="page"[^>]*>', text[0])
        assert len(marked) == 1, f"{path} marks {marked}"
        assert f'href="{path}"' in marked[0], f"{path} marks {marked}"
