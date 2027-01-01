"""Rules about the code that no off-the-shelf linter has, each for a kind of fault that
shipped here (docs/maintainers/guardrails.md). A rule reads the syntax tree and answers with
the lines that break it; the examples next to each one prove it still bites."""

import ast
import re
import re._constants as sre
import re._parser as sre_parse
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.store_families import lasting_families

ROOT = Path(__file__).resolve().parent.parent
SOURCES = {p: p.read_text(encoding="utf-8") for p in sorted((ROOT / "src").rglob("*.py"))}
SOURCES |= {p: p.read_text(encoding="utf-8") for p in sorted((ROOT / "api").rglob("*.py"))}

Rule = Callable[[str], Iterator[tuple[int, str]]]


def broken(rule: Rule, where: Callable[[str], bool] = lambda name: True) -> list[str]:
    return [
        f"{path.relative_to(ROOT)}:{line}: {why}"
        for path, text in SOURCES.items()
        if where(str(path.relative_to(ROOT)))
        for line, why in rule(text)
    ]


def calls(text: str) -> Iterator[ast.Call]:
    return (node for node in ast.walk(ast.parse(text)) if isinstance(node, ast.Call))


def has(call: ast.Call, *names: str) -> bool:
    return any(k.arg in names for k in call.keywords)


# ---- a check on a whole value ends in \Z --------------------------------------------------


def _pattern(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            str(part.value) if isinstance(part, ast.Constant) else "x" for part in node.values
        )
    return None


def _ends_at_dollar(parsed: object) -> bool:
    if isinstance(parsed, sre_parse.SubPattern):
        return any(_ends_at_dollar(item) for item in parsed)
    if isinstance(parsed, tuple | list):
        return tuple(parsed) == (sre.AT, sre.AT_END) or any(_ends_at_dollar(p) for p in parsed)
    return False


def dollar_ends(text: str) -> Iterator[tuple[int, str]]:
    """`^[a-z]+$` also matches "abc\\n": an id, an address or a host with a line break in it
    passed the check and broke what it was written into. `\\Z` is the end and nothing else."""
    for call in calls(text):
        if not ast.unparse(call.func).startswith("re.") or not call.args:
            continue
        pattern = _pattern(call.args[0])
        if pattern is None or "MULTILINE" in ast.unparse(call) or "re.M" in ast.unparse(call):
            continue
        try:
            parsed = sre_parse.parse(pattern)
        except re.error:
            continue  # a piece of a pattern: what it is put into is checked
        if not parsed.state.flags & re.MULTILINE and _ends_at_dollar(parsed):
            yield call.lineno, "`$` also matches before a last line break: write `\\Z`"


# ---- text files are UTF-8 ----------------------------------------------------------------


def no_encoding(text: str) -> Iterator[tuple[int, str]]:
    """Ruff's PLW1514 only sees a Path it can follow; `(folder / name).read_text()` it cannot."""
    for call in calls(text):
        name = call.func.attr if isinstance(call.func, ast.Attribute) else ""
        spots = {"read_text": 1, "write_text": 2}
        if name in spots and len(call.args) < spots[name] and not has(call, "encoding"):
            yield call.lineno, f'{name} without encoding="utf-8" reads what this computer is set to'


# ---- a swallowed exception says why ------------------------------------------------------

_SAYS = re.compile(r"(^|\.)(logger|log|logging|report_exception|warning|exception|error)\b")


def silent_catch(text: str) -> Iterator[tuple[int, str]]:
    """An outage that reads as "nothing there" began as a quiet `except Exception`. One that
    neither raises nor logs needs a reason on its line: `# noqa: BLE001 - why`."""
    lines = text.split("\n")
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.ExceptHandler):
            kinds = ast.unparse(node.type) if node.type else "Exception"
            told = any(
                isinstance(n, ast.Raise)
                or (isinstance(n, ast.Call) and _SAYS.search(ast.unparse(n.func)))
                for n in ast.walk(node)
            )
        elif isinstance(node, ast.Call) and ast.unparse(node.func).endswith("suppress"):
            kinds, told = " ".join(ast.unparse(a) for a in node.args), False
        else:
            continue
        if told or not re.search(r"\b(Base)?Exception\b", kinds):
            continue
        if not re.search(r"# noqa: BLE001(, S11[02])? - \w", lines[node.lineno - 1]):
            yield node.lineno, "catches everything and says nothing: log it, or say why not"


# ---- the CLI's settings files are replaced whole -------------------------------------------


def half_written(text: str) -> Iterator[tuple[int, str]]:
    """An agent that reads its settings while they are written saw half a file. The writers
    that make a new file and move it into place: coverage.write_atomic, state.write_json."""
    for call in calls(text):
        name = call.func.attr if isinstance(call.func, ast.Attribute) else ast.unparse(call.func)
        mode = next((ast.unparse(a) for a in call.args[-1:]), "")
        if name in ("write_text", "write_bytes") or (name == "open" and re.search(r"^'w", mode)):
            yield call.lineno, "writes in place: use coverage.write_atomic or state.write_json"


def unchecked_record(text: str) -> Iterator[tuple[int, str]]:
    """`X(**{...})` from stored JSON takes `id: null` for an id. jsontext.record_of checks."""
    for call in calls(text):
        for given in (k.value for k in call.keywords if k.arg is None):
            if "__dataclass_fields__" in ast.unparse(given) or (
                isinstance(given, ast.Call)
                and ast.unparse(given.func) in ("json_object", "json.loads")
            ):
                yield call.lineno, "builds a record unchecked: use jsontext.record_of"


# The sandbox writes into folders of its own, before anything reads them.
_OWN_FOLDERS = "src/botrbac_cli/sandbox/"
_NOT_SETTINGS = {"src/botrbac_cli/chrome.py"}  # a policy file for the person, where they say


# ---- requests to other services have a time limit -------------------------------------------


def no_timeout(text: str) -> Iterator[tuple[int, str]]:
    for call in calls(text):
        name = ast.unparse(call.func)
        if name in (
            "httpx.Client", "httpx.AsyncClient", "httpx.get", "httpx.post", "httpx.request",
            "httpx.stream", "urllib.request.urlopen", "socket.create_connection",
        ) and not has(call, "timeout") and (name[:5] == "httpx" or len(call.args) < 2):  # fmt: skip
            yield call.lineno, f"{name} without timeout="


RULES: list[tuple[Rule, Callable[[str], bool], list[str], list[str]]] = [
    (
        dollar_ends,
        lambda name: True,
        [r're.compile(r"^[a-z]+$")', r're.match(rf"^{x}$", y)', r're.search(r"(?:a|b$)", y)'],
        [
            r're.compile(r"^[a-z]+\Z")',
            r're.compile(r"^a$", re.MULTILINE)',
            r're.compile(r"(?m)a$")',
            r're.compile(r"[$]a\$")',
        ],
    ),
    (
        no_encoding,
        lambda name: True,
        ["(a / b).read_text()", "p.write_text(x)", "p.read_text(errors='replace')"],
        ["p.read_text(encoding='utf-8')", "p.read_text('utf-8')", "p.write_text(x, 'utf-8')"],
    ),
    (
        silent_catch,
        lambda name: True,
        [
            "try: f()\nexcept Exception: x = 1",
            "try: f()\nexcept: pass",
            "try: f()\nexcept (KeyError, Exception):  # noqa: BLE001\n  pass",
            "with contextlib.suppress(Exception): f()",
        ],
        [
            "try: f()\nexcept Exception:  # noqa: BLE001 - only a hint\n  pass",
            "try: f()\nexcept Exception:\n  logger.warning('x')",
            "try: f()\nexcept Exception as e: raise X from e",
            "try: f()\nexcept KeyError: pass",
        ],
    ),
    (
        half_written,
        lambda name: (
            name.startswith("src/botrbac_cli/")
            and not name.startswith(_OWN_FOLDERS)
            and name not in _NOT_SETTINGS
        ),
        ["p.write_text(x)", "open(p, 'w')"],
        ["write_atomic(p, x)", "open(p, 'a')", "open(p)"],
    ),
    (
        unchecked_record,
        lambda name: True,
        [
            "cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})",
            "Grant(**json_object(raw))",
        ],
        ["record_of(cls, json_object(raw))", "f(**options)"],
    ),
    (
        no_timeout,
        lambda name: True,
        ["httpx.Client()", "httpx.get(url)"],
        ["httpx.Client(timeout=5)", "socket.create_connection(address, 5)"],
    ),
]


@pytest.mark.parametrize("rule, where", [r[:2] for r in RULES], ids=lambda r: r.__name__)
def test_the_code_keeps_the_rule(rule: Rule, where: Callable[[str], bool]) -> None:
    found = broken(rule, where)
    assert not found, "\n".join(found)


@pytest.mark.parametrize("rule, _w, bad, good", RULES, ids=lambda r: getattr(r, "__name__", ""))
def test_the_rule_bites(rule: Rule, _w: object, bad: list[str], good: list[str]) -> None:
    assert [b for b in bad if not list(rule(b))] == []
    assert [g for g in good if list(rule(g))] == []


# ---- what is stored for good is bounded ---------------------------------------------------

ONE = "one record for an account"
EACH = "one for each thing it names, and those are limited"
# What is written so that it stays, and what keeps it from growing without end. A new entry
# here is the moment to add an expiry, a trim or a limit: lists that only grew slowed every
# page and, once, filled the store.
LASTING = {
    "*": "allowlists and roles (MAX_ROLE_ITEMS, a person's own picks), and helpers",
    "acct:sub:*": ONE,
    "api_key_endpoints": "MAX_ENDPOINTS",
    "api_keys": "MAX_KEYS",
    "bridge:appr:*": EACH,
    "bridge:board:*": "BOARD_MAX_NOTES",
    "bridge:holds:*": "HOLD_MAX, and pruned at every checkout",
    "bridge:hook:*": EACH,
    "bridge:hookapps:*": "MAX_GRANTS_PER_ACCOUNT",
    "bridge:hookwas:*": "one for each app that had a wake-up",
    "bridge:link:*": "invites a day are counted (_charge_attempt)",
    "bridge:plans:*": "PLAN_MAX_OPEN, and pruned when listed",
    "bridge:revoked:*": EACH,
    "bridge:tasks:*": "messages a day are counted, and pruned when listed",
    "bridge:user:*": "one for each pairing",
    "delete:unconfirmed": "one field for each service",
    "drops:folder": ONE,
    "drops:index": "MAX_HELD, and expired ones are swept",
    "drops:off": ONE,
    "drops:pending": "MAX_HELD, and expired ones are swept",
    "drops:trusted": "one for each person paired with",
    "events:people": "one for each account with something due",
    "events:subs": "MAX_PER_APP for each app, and one question and one note",
    "files_hidden": "one for each file the person hides by hand",
    "items:index": "MAX_ITEMS",
    "items:value:*": "MAX_ITEMS",
    "meta:key_rotation": "one for the server",
    "notify:requests": ONE,
    "oauth:features:*": "MAX_GRANTS_PER_ACCOUNT",
    "handoff:tasks:*": "handoffs MAX_NAMED, and deleted a month after the list ended",
    "oauth:grants": "MAX_GRANTS_PER_ACCOUNT",
    "oauth:label:*": "MAX_GRANTS_PER_ACCOUNT",
    "oauth:of:*": "MAX_GRANTS_PER_ACCOUNT",
    "oauth:org:*": "MAX_GRANTS_PER_ACCOUNT",
    "oauth:role:*": "MAX_GRANTS_PER_ACCOUNT",
    "oauth:rolechosen:*": "MAX_GRANTS_PER_ACCOUNT",
    "oauth:rolepinned:*": "MAX_GRANTS_PER_ACCOUNT",
    "oauth:wagtenant:*": ONE,
    "org:dropped:*": "one for each member and kind of list",
    "org:of:*": "MAX_ORGS, and invites end after INVITE_TTL and are INVITES_PER_DAY",
    "org:rec:*": "MAX_ORGS for each person",
    "org:term:*": "MAX_TERMINALS",
    "push:subs": "MAX_SUBSCRIPTIONS",
    "requests:pending": "INDEX_MAX",
    "requests:pending_ready": ONE,
    "sessions:of:*": "MAX_SESSIONS",
    "site:notice": "one for the server",
    "teamwork:used": ONE,
    "term:revoked:*": "one for each session a person ends by hand",
    "term:roles:*": "terminal MAX_ROLES",
    "term:settings:*": ONE,
    "term:terminal:*": "MAX_TERMINALS",
    "term:terminals:*": "MAX_TERMINALS",
    "term:tools:*": "MAX_SEEN_TOOLS",
    "term:webhook:*": ONE,
    "users:index": "one for each person",
    "vault:gmail_token": ONE,
    "vault:google_calendar_token": ONE,
    "vault:notion_token": ONE,
    "vault:onedrive_token": ONE,
    "vault:owner_ended": ONE,
    "vault:twitter_token": ONE,
}


def test_what_is_stored_for_good_is_bounded() -> None:
    now = lasting_families()
    new = {family: now[family] for family in now if family not in LASTING}
    assert not new, f"no expiry, no trim, and nothing said about how many there can be: {new}"
    assert not set(LASTING) - set(now), "no longer written: take these out of LASTING"
    named = set(re.findall(r"\b[A-Z][A-Z_]+[A-Z]\b", " ".join(LASTING.values())))
    text = "\n".join(SOURCES.values())
    gone = [name for name in named if not re.search(rf"^{name} *=", text, re.MULTILINE)]
    assert not gone, f"LASTING names limits that are gone: {gone}"
