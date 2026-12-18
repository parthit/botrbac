"""Terminal CLI bugs from the 2026-12-07 audit ("Open: bugs", Terminal) and U25 of the
2026-12-03 audit.

- A terminal disconnected on the website still showed as healthy in `status` and
  `doctor`.
- `doctor` called a fresh gateway entry "from an older botrbac" when `botrbac` was not
  on PATH (the entry runs `python -m botrbac_cli --home …`).
- A damaged state.json, credentials.json or policy.json ended in a traceback. Commands
  now name the file and the fix; the hook still blocks (exit 2).
- `verify` reported tampering after `logout`.
- U25: `sync` said "Offline" when nobody was logged in; `verify` said "Record intact"
  when it checked nothing; `hooks install <unknown>` exited 0; `check --format` had no
  help text.
"""

import io
import json
import sys
import time

import pytest

from botrbac_cli import agents, chain, coverage, policy, shell, signing, state
from botrbac_cli.api import Api, disconnected
from botrbac_cli.main import build_parser, main
from botrbac_cli.queue import AuditQueue
from tests import dash
from tests.conftest import BASE_URL, OWNER_EMAIL
from tests.terminal_helpers import cache_policy, connect_terminal, http_client, terminal_app

KEY = signing.key_from_secret("cli fixes")
PUBLIC = signing.public_key_text(KEY)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / ".config" / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return tmp_path


@pytest.fixture
def connected(world, memstore, oauth, monkeypatch):
    """A terminal logged in to the app, as `botrbac login` leaves it."""
    from botrbac_cli import main as cli

    app = terminal_app(world, memstore, oauth)
    browser = dash.client(app)
    dash.login(browser)
    issued = connect_terminal(browser, role_id="read-only")
    client = http_client(app)
    api = Api(BASE_URL, client=client)
    api._save(issued)
    policy.refresh(api)
    monkeypatch.setattr(cli, "Api", lambda server=None: Api(server, client=client))
    return app, browser, api


# ---- disconnected on the website -----------------------------------------------------


def _disconnect(app, browser) -> None:
    (terminal,) = app.state.terminal.terminals.for_person(OWNER_EMAIL)
    r = browser.post(
        f"/terminal/t/{terminal.id}/revoke", data={"csrf": dash.csrf(browser, "/terminal")}
    )
    assert r.status_code in (200, 303)


def test_status_and_doctor_say_a_disconnected_terminal_is_disconnected(connected, capsys):
    app, browser, api = connected
    assert main(["status"]) == 0
    assert "disconnected" not in capsys.readouterr().out
    main(["doctor"])  # its exit code also counts checks this test does not set up
    assert "✓ logged in to" in capsys.readouterr().out

    _disconnect(app, browser)
    assert main(["status"]) == 1
    out = capsys.readouterr().out
    assert "disconnected on the website" in out and "botrbac login" in out
    assert "online" not in out
    assert main(["status", "--json"]) == 1
    # The last line: the in-process server's own log lines share this stdout.
    report = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert report["disconnected"] is True and report["fix"] == "botrbac login"

    assert main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "✗ this terminal was disconnected on the website" in out
    assert "✓ logged in" not in out
    assert main(["doctor", "--json"]) == 1
    first = json.loads(capsys.readouterr().out.splitlines()[-1])["checks"][0]
    assert first["status"] == "fail" and first["fix"] == ["botrbac login"]

    # Logging in again clears it.
    issued = connect_terminal(browser, role_id="read-only")
    api._save(issued)
    assert not disconnected()


def test_doctor_notices_a_disconnect_on_its_own(connected, capsys):
    """Nothing else has talked to the website since: doctor asks it."""
    app, browser, _api = connected
    _disconnect(app, browser)
    assert not disconnected()
    assert main(["doctor"]) == 1
    assert "disconnected on the website" in capsys.readouterr().out


def test_doctor_carries_on_when_the_website_times_out(connected, monkeypatch, capsys):
    """Review of #170: doctor now asks the website. A timeout there must neither hang it
    nor read as a disconnect; the saved login and role are still reported."""
    import httpx

    def unreachable(self, *a, **kw):
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(Api, "policy", unreachable)
    main(["doctor"])
    out = capsys.readouterr().out
    assert "✓ logged in to" in out and "disconnected" not in out
    assert not disconnected()


# ---- a fresh gateway entry without botrbac on PATH -----------------------------------


def test_a_fresh_gateway_entry_is_not_called_old_without_botrbac_on_path(home, monkeypatch, capsys):
    monkeypatch.setattr(shell.shutil, "which", lambda _name: None)
    path = home / ".cursor" / "mcp.json"
    assert main(["add-gateway", "--agent", "cursor"]) == 0
    entry = json.loads(path.read_text())["mcpServers"]["botrbac"]
    # -P keeps the agent's folder off sys.path (red team 2026-12-17).
    assert entry["command"] == sys.executable and entry["args"][:4] == [
        "-P",
        "-m",
        "botrbac_cli",
        "--home",
    ]
    assert coverage.stale_gateways() == []
    lines: list[str] = []
    agents.doctor_report(lines.append)
    assert not any("older botrbac" in line for line in lines)
    before = path.read_text()
    capsys.readouterr()
    assert main(["add-gateway", "--agent", "cursor"]) == 0
    assert "Already set up" in capsys.readouterr().out and path.read_text() == before

    # An entry from before --home run the same way is still called old.
    old = {"command": sys.executable, "args": ["-m", "botrbac_cli", "gateway"]}
    path.write_text(json.dumps({"mcpServers": {"botrbac": old}}))
    assert [c.path for c in coverage.stale_gateways()] == [path]


# ---- damaged files -------------------------------------------------------------------

DAMAGE = ["{not json", "[1, 2]", '"text"']
SHAPES = {
    "credentials.json": ['{"server": 5}', '{"refresh_token": ["r"]}'],
    "policy.json": [
        '{"policy": 5}',
        '{"policy": {"role": 5}, "fetched_at": 1}',
        '{"policy": {"role": {}}, "fetched_at": "soon"}',
    ],
    "state.json": ['{"checkpoint": 5}', '{"hooks_expected": "claude-code"}'],
}
CASES = [(name, text) for name in SHAPES for text in [*DAMAGE, *SHAPES[name]]]
FIX = {"credentials.json": "botrbac login", "policy.json": "botrbac sync", "state.json": "Rename"}


def _damage(name: str, text: str) -> None:
    cache_policy(["*"], name="Everything")  # logged in, a role that allows every tool
    (state.home() / name).write_text(text)


@pytest.mark.parametrize(("name", "text"), CASES)
@pytest.mark.parametrize("command", [["status"], ["status", "--json"], ["doctor"], ["roles"]])
def test_a_damaged_file_is_named_with_its_fix(name, text, command, capsys) -> None:
    _damage(name, text)
    assert main(command) == 1  # not a traceback
    err = capsys.readouterr().err
    assert f"botrbac's {name}" in err and "is damaged" in err and FIX[name] in err


@pytest.mark.parametrize(("name", "text"), CASES)
@pytest.mark.parametrize("fmt", ["exit", "json"])
def test_the_hook_blocks_while_a_file_is_damaged(name, text, fmt, monkeypatch, capsys) -> None:
    _damage(name, text)
    payload = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}})
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    code = main(["check", "--agent", "claude-code", "--format", fmt])
    out = capsys.readouterr()
    if fmt == "exit":
        assert code == 2 and "Blocked by Bot RBAC" in out.err and name in out.err
    else:
        answer = json.loads(out.out)
        assert answer["decision"] == "deny" and name in answer["reason"]
    decision = policy.Enforcer().decide("github/get_issue")  # the gateway too
    assert not decision.allowed and name in decision.reason


def test_damaged_files_do_not_stop_the_way_out(capsys) -> None:
    """`login` replaces a damaged login and role; `logout` removes them; `sync` writes
    a new role (here it cannot reach the website, and says what is wrong)."""
    _damage("credentials.json", "[1]")
    (state.home() / "policy.json").write_text("[1]")
    assert main(["logout"]) == 0
    assert not (state.home() / "credentials.json").exists()
    _damage("state.json", "[1]")
    assert main(["login", "--server", "https://rbac.example.test"]) == 1
    assert "state.json" in capsys.readouterr().err


# ---- verify after logout, and with nothing to check ----------------------------------


def _signed_checkpoint(row: dict) -> None:
    body = chain.checkpoint_body("t1", row["seq"], row["row_hash"], time.time())
    body["signature"] = signing.sign(KEY, body)
    data = state.read_json("state.json", {}) or {}
    state.write_json("state.json", {**data, "checkpoint": body, "policy_key": PUBLIC})


def test_verify_after_logout_is_not_tampering(capsys) -> None:
    creds = {"server": "https://botrbac.com", "refresh_token": "r", "terminal_id": "t1"}
    state.write_json("credentials.json", {**creds, "policy_key": PUBLIC}, private=True)
    queue = AuditQueue()
    row = queue.add(decision="allow", tool="github/get_issue")
    queue.mark_sent([row["event_id"]])
    _signed_checkpoint(row)
    assert main(["verify", "--offline"]) == 0
    capsys.readouterr()

    assert main(["logout"]) == 0
    capsys.readouterr()
    assert main(["verify", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "signature does not match" not in out and "✗" not in out
    assert f"✓ row {row['seq']} matches" in out

    # A forged checkpoint is still caught with the key kept here.
    data = state.read_json("state.json")
    data["checkpoint"]["row_hash"] = "f" * 64
    state.write_json("state.json", data)
    assert main(["verify", "--offline"]) == 1
    assert "signature does not match" in capsys.readouterr().out


def test_verify_without_anything_to_check_does_not_say_intact(capsys) -> None:
    assert main(["verify", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "Record intact" not in out and "Nothing to verify yet" in out


# ---- U25 -----------------------------------------------------------------------------


def test_sync_says_not_logged_in_rather_than_offline(capsys) -> None:
    AuditQueue().add(decision="allow", tool="github/get_issue")
    assert main(["sync"]) == 1
    out = capsys.readouterr().out
    assert "Offline" not in out and "Not logged in" in out and "1 rows waiting" in out


def test_sync_says_disconnected_rather_than_offline(connected, capsys) -> None:
    app, browser, _api = connected
    _disconnect(app, browser)
    assert main(["sync"]) == 1
    out = capsys.readouterr().out
    assert "Offline" not in out and "disconnected on the website" in out


def test_hooks_install_for_an_unknown_agent_fails(capsys) -> None:
    assert main(["hooks", "install", "aider"]) != 0
    err = capsys.readouterr().err
    assert "no hook was installed" in err and "botrbac check --agent aider" in err


def test_check_format_has_help_text() -> None:
    check = build_parser()._subparsers._group_actions[0].choices["check"]  # type: ignore[union-attr]
    (fmt,) = [a for a in check._actions if "--format" in a.option_strings]
    assert fmt.help and "exit" in fmt.help and "json" in fmt.help
