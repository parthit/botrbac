"""Terminal: testing a role against past activity before saving it."""

import time
import uuid

import pytest

from scoped_drive_mcp.terminal import backtest
from scoped_drive_mcp.terminal.backtest import (
    NEWLY_ALLOWED,
    NEWLY_BLOCKED,
    OTHER,
    SAME_ALLOWED,
    SAME_BLOCKED,
    UNKNOWN,
    judge,
)
from tests import dash
from tests.terminal_helpers import bearer, connect_terminal, terminal_app

NOW = 1_800_000_000.0
DAY = 86400


def row(tool: str, decision: str = "allow", reason: str = "ok", **extra) -> dict:
    return {
        "event_id": uuid.uuid4().hex,
        "ts": NOW - 60,
        "tool": tool,
        "decision": decision,
        "reason": reason,
        "role": "Dev",
        "terminal_id": "t1",
        "terminal": "laptop",
        **extra,
    }


@pytest.mark.parametrize(
    ("stored", "patterns", "expected"),
    [
        # Tools, by name.
        (row("github/get_issue"), ["github/*"], SAME_ALLOWED),
        (row("github/create_issue"), ["github/get_*"], NEWLY_BLOCKED),
        (row("github/create_issue", "deny", "not in role 'Dev'"), ["github/*"], NEWLY_ALLOWED),
        (row("github/create_issue", "deny", "not in role 'Dev'"), ["fs/*"], SAME_BLOCKED),
        # Blocks no role decides never change.
        (row("claude-code/Write", "deny", "protected file"), ["*"], OTHER),
        (row("github/x", "deny", "offline for more than 7 days: connect"), ["*"], OTHER),
        # A shell whose programs were checked one by one.
        (row("claude-code/Bash", reason="ok: runs git, ls"), ["claude-code/Bash"], SAME_ALLOWED),
        (
            row("claude-code/Bash", reason="ok: runs git, ls"),
            ["claude-code/Bash", "cmd/git", "cmd/ls"],
            SAME_ALLOWED,
        ),
        (
            row("claude-code/Bash", reason="ok: runs git, ls"),
            ["claude-code/Bash", "cmd/git"],
            NEWLY_BLOCKED,
        ),
        # Allowed before with no program list: the programs it ran are unknown.
        (row("claude-code/Bash"), ["claude-code/Bash", "cmd/git"], UNKNOWN),
        # A program refused before; the new role has no program rules at all.
        (
            row("claude-code/Bash", "deny", "running cmd/curl is not in role 'Dev'"),
            ["claude-code/Bash"],
            NEWLY_ALLOWED,
        ),
        (
            row("claude-code/Bash", "deny", "running cmd/curl is not in role 'Dev'"),
            ["claude-code/Bash", "cmd/git"],
            SAME_BLOCKED,
        ),
        # The refused program is now listed, but the others it ran went unsaid.
        (
            row("claude-code/Bash", "deny", "running cmd/curl is not in role 'Dev'"),
            ["claude-code/Bash", "cmd/curl"],
            UNKNOWN,
        ),
        # Inside `botrbac run --role`: the run's own role may still block it.
        (
            row("github/create_issue", "deny", "not in role 'Reviewer'", session_id="s" * 12),
            ["github/*"],
            UNKNOWN,
        ),
        (row("github/create_issue", session_id="s" * 12), ["fs/*"], NEWLY_BLOCKED),
    ],
)
def test_judge(stored, patterns, expected) -> None:
    assert judge(stored, patterns)[0] == expected


def test_a_wider_role_names_the_programs_it_lets_run() -> None:
    blocked = row("claude-code/Bash", "deny", "running cmd/wc, cmd/curl is not in role 'Dev'")
    wider = ["claude-code/Bash", "cmd/wc", "cmd/curl"]
    assert judge(blocked, wider, "wc -l calc.py && curl -sI x")[:2] == (NEWLY_ALLOWED, "wc, curl")
    assert judge(blocked, wider)[:2] == (UNKNOWN, "wc, curl")
    assert judge(blocked, ["claude-code/Bash"])[:2] == (NEWLY_ALLOWED, "wc, curl")


def test_a_recorded_command_settles_the_programs() -> None:
    allowed = row("claude-code/Bash")
    patterns = ["claude-code/Bash", "cmd/git"]
    assert judge(allowed, patterns, "git status && ls")[:2] == (NEWLY_BLOCKED, "ls")
    assert judge(allowed, patterns, "git status")[0] == SAME_ALLOWED
    # One botrbac cannot read is blocked by any role with program rules.
    assert judge(allowed, patterns, "echo $(whoami)")[0] == NEWLY_BLOCKED


def test_run_groups_counts_and_window() -> None:
    rows = [
        row("github/create_issue"),
        row("github/create_issue"),
        row("github/get_issue"),
        row("fs/write", "deny", "not in role 'Dev'"),
        row("github/create_issue", ts=NOW - 40 * DAY),  # outside 30 days
        row("github/create_issue", terminal_id="t2"),  # another computer
        {"event_id": "p" * 16, "ts": NOW, "decision": "prompt", "tool": ""},
    ]
    rows.append(dict(rows[3]))  # a blocked row listed twice (kept apart too)
    result = backtest.run(rows, ["github/get_*", "fs/*"], now=NOW, days=30, terminals={"t1"})
    assert result.calls == 4
    assert result.counts[NEWLY_BLOCKED] == 2 and result.counts[NEWLY_ALLOWED] == 1
    assert result.counts[SAME_ALLOWED] == 1
    [blocked] = result.newly_blocked
    assert (blocked.tool, blocked.calls, blocked.pattern) == (
        "github/create_issue",
        2,
        blocked.tool,
    )
    assert result.newly_allowed[0].tool == "fs/write"
    wider = backtest.run(rows, ["github/get_*", "fs/*"], now=NOW, days=90)
    assert wider.calls == 6 and wider.covered_days == 40


def test_short_log_is_said() -> None:
    result = backtest.run([row("a/b")], ["*"], now=NOW, days=90, retention_days=30)
    assert result.short
    assert not backtest.run([row("a/b")], ["*"], now=NOW, days=30, retention_days=180).short


def test_role_page_tests_without_saving(world, memstore, oauth) -> None:
    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    issued = connect_terminal(c, role_id="full")
    now = time.time()
    calls = [
        ("github/get_issue", "allow", "ok"),
        ("github/create_issue", "allow", "ok"),
        ("github/create_issue", "allow", "ok"),
        ("claude-code/Bash", "allow", "ok: runs git, curl"),
        ("fs/delete", "deny", "not in role 'Full access'"),
        ("claude-code/Write", "deny", "protected file"),
    ]
    rows = [
        {
            "event_id": uuid.uuid4().hex,
            "ts": now - 100 + i,
            "agent": "claude-code",
            "tool": tool,
            "decision": decision,
            "reason": reason,
            "role": "Full access",
        }
        for i, (tool, decision, reason) in enumerate(calls)
    ]
    sent = c.post("/api/terminal/audit", json={"rows": rows}, headers=bearer(issued))
    assert sent.json()["accepted"] == len(rows)

    token = dash.csrf(c, "/terminal/roles/new")
    form = {
        "csrf": token,
        "name": "Careful",
        "patterns": "github/get_*\nclaude-code/Bash\nfs/*",
        "programs": "git",
        "offline_days": "7",
        "test_days": "30",
    }
    assert c.post("/terminal/roles/test", data={**form, "csrf": ""}).status_code == 403
    page = c.post("/terminal/roles/test", data=form)
    assert page.status_code == 200, page.text
    html = page.text
    assert 'id="role-test"' in html
    assert "3 calls that were allowed would be blocked" in html
    assert "1 that was blocked would be allowed" in html
    blocked = html.split('id="test-newly_blocked"', 1)[1].split("</table>", 1)[0]
    assert "github/create_issue" in blocked and "claude-code/Bash running curl" in blocked
    assert "needs <code>cmd/curl</code>" in blocked
    assert "fs/delete" in html.split('id="test-newly_allowed"', 1)[1]
    assert "1 blocked for reasons a role doesn" in html
    # The form keeps what was typed, and nothing was saved.
    assert 'value="Careful"' in html and "github/get_*" in html
    assert "Careful" not in c.get("/terminal/roles").text

    bad = c.post("/terminal/roles/test", data={**form, "patterns": "gh"})
    assert bad.status_code == 400 and "Not tested." in bad.text
    assert 'id="role-test"' not in bad.text


def test_role_page_with_no_activity(world, memstore, oauth) -> None:
    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    connect_terminal(c)
    token = dash.csrf(c, "/terminal/roles/new")
    page = c.post(
        "/terminal/roles/test",
        data={"csrf": token, "name": "X", "patterns": "github/*", "test_days": "7"},
    )
    assert page.status_code == 200
    assert "No calls to test against" in page.text
