"""docs/refusals.md lists every error code a tool can answer an assistant with.

The codes are read from the source, so a new one fails here until the page has it, and
the page cannot keep one the source dropped. The `action` beside each code is checked
against the server's own answer.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from botrbac_server import policy

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "src" / "botrbac_server"
PAGE = REPO / "docs" / "refusals.md"

_CODE = re.compile(r"^[a-z][a-z0-9_]*$")
_ROW = re.compile(r"^\| `([a-z0-9_]+)` \| (.+) \| `([a-z_]+)` \|$", re.M)

# Errors that become a tool's answer. Others (a service client's, the sign-in's, a
# dashboard form's) are turned into one of these or never reach an assistant.
_RAISED = {
    "AskError",
    "CodedToolError",
    "HandoffError",
    "LimitError",
    "MailboxError",
    "SharedAccessError",
    "TaskError",
    "UploadError",
    "VaultError",
    "_refusal",
    "_refuse",
}
# Not a tool's: the dashboard, organizations, sign-in, events and Terminal answer in their
# own ways, and two files answer over HTTP before any tool runs.
_ELSEWHERE = (
    "auth.py",
    "bodylimit.py",
    "pages/",
    "terminal/",
    "events/",
    "mcp_oauth.py",
    "metrics.py",
    "ops.py",
    "orgs.py",
    "org_pages.py",
)
# Outlook builds its codes from the part that refused: mail, calendar, or either.
_OUTLOOK = {
    "outlook/mail.py": ("outlook",),
    "outlook/calendar.py": ("outlook_calendar",),
    "outlook/account.py": ("outlook", "outlook_calendar"),
}
# Only a person on the dashboard gets these: each is about a page they have open.
_DASHBOARD_ONLY = {
    "access_changed",
    "access_differs",
    "changed",
    "peer_changed",
    "waiting_for_peer",
}


def _strings(call: ast.Call) -> list[str]:
    args = [*call.args[:2], *(k.value for k in call.keywords if k.arg == "code")]
    return [a.value for a in args if isinstance(a, ast.Constant) and isinstance(a.value, str)]


def _codes_in_source() -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(SERVER.rglob("*.py")):
        rel = path.relative_to(SERVER).as_posix()
        if rel.startswith(_ELSEWHERE):
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                func = node.func
                name = getattr(func, "id", None) or getattr(func, "attr", "")
                if name not in _RAISED:
                    continue
                for text in _strings(node):
                    if rel in _OUTLOOK and name == "_refusal" and re.fullmatch(r"[a-z_]+", text):
                        for kind in _OUTLOOK[rel]:
                            found[f"{kind}_{text}"] = rel
                    elif _CODE.match(text):
                        found[text] = rel
            elif isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "error"
                        and isinstance(value, ast.Constant)
                        and isinstance(value.value, str)
                        and _CODE.match(value.value)
                    ):
                        found[value.value] = rel
    for code in (*policy._CODE_ACTIONS, *policy.DENIED_PAYLOAD_CODES):
        found.setdefault(code, "policy.py")
    return {c: where for c, where in found.items() if c not in _DASHBOARD_ONLY}


def _rows() -> dict[str, str]:
    rows = [row for row in _ROW.findall(PAGE.read_text()) if row[0] != "error"]
    codes = [code for code, _, _ in rows]
    twice = sorted({c for c in codes if codes.count(c) > 1})
    assert not twice, f"docs/refusals.md lists these twice: {twice}"
    return {code: action for code, _, action in rows}


def test_the_scan_finds_the_codes_it_should() -> None:
    found = _codes_in_source()
    assert len(found) > 150
    for code in ("access_required", "checked_out", "outlook_calendar_not_owner", "tasks_full"):
        assert code in found


def test_every_code_a_tool_can_answer_is_on_the_refusals_page() -> None:
    found = _codes_in_source()
    missing = {c: where for c, where in found.items() if c not in _rows()}
    assert not missing, f"add to docs/refusals.md (code: where it is raised): {missing}"


def test_the_refusals_page_lists_no_code_the_source_dropped() -> None:
    gone = sorted(set(_rows()) - set(_codes_in_source()))
    assert not gone, f"docs/refusals.md lists codes nothing answers with any more: {gone}"


def test_the_action_beside_each_code_is_the_one_the_server_sends() -> None:
    wrong = {
        code: (action, policy.complete_error({"error": code})["action"])
        for code, action in _rows().items()
        if action != policy.complete_error({"error": code})["action"]
    }
    assert not wrong, f"docs/refusals.md (code: page says, server sends): {wrong}"


def test_the_page_describes_every_action() -> None:
    text = PAGE.read_text()
    for action in policy.ERROR_ACTIONS:
        assert f"| `{action}` |" in text, action
