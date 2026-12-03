"""Regressions from the 2026-12 audit: ways an agent could step outside its role.

- Expansions that run a `$(…)` hidden in a variable (`${x@P}`, `${x:y}`, `$[y]`) passed a
  `cmd/` role that allowed only `echo`.
- A recursive search (the Grep tool, `grep -r`, `rg`, `cp -r`) over a folder above
  botrbac's own read the login tokens, and Read reached the terminal's signing key.
- Relative paths were read against the hook's folder, not the agent's.
- `botrbac login` to a server the agent runs replaced the pinned policy key.
"""

import json

import httpx
import pytest

from botrbac_cli import identity, policy, state
from botrbac_cli.api import Api, KeyChanged
from botrbac_cli.check import check
from botrbac_cli.protect import refusal
from botrbac_cli.shellcmd import CommandError, programs
from tests.terminal_helpers import cache_policy


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    botrbac = home / ".config" / "botrbac"
    botrbac.mkdir(parents=True)
    for name in ("credentials.json", "terminal_key.json"):
        (botrbac / name).write_text("{}")
    proj = tmp_path / "proj"
    (proj / ".claude").mkdir(parents=True)
    (proj / "src").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(botrbac))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.chdir(proj)
    return tmp_path


# ---- expansions that evaluate a variable ---------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        r"x=\$\(rm\ -rf\ ~/x\); echo ${x@P}",
        r"y=a\[\$\(rm\ -rf\ ~/x\)\]; echo ${x:y}",
        "a='$'; b='('; x=$a$b; echo ${x@P}",
        "echo ${a[y]}",
        "echo ${x: -1}",
        "echo $[y]",
        "echo ${!x}",
        "echo ${(e)x}",
        "echo $x[1]",
        r"echo x=\`id\`",
    ],
)
def test_expansions_that_run_code_are_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


@pytest.mark.parametrize(
    "command",
    ["echo ${HOME}", "echo ${x:-default}", "echo ${#x}", "echo ${x//a/b}", "echo ${x%.txt}",
     "git log ${1}", "echo $HOME/x $?"],
)  # fmt: skip
def test_plain_parameter_forms_still_pass(command) -> None:
    assert programs(command) in (["echo"], ["git"])


def test_the_hook_blocks_prompt_expansion_under_a_limited_shell() -> None:
    cache_policy(["claude-code/Bash", "cmd/echo", "cmd/git"], name="Limited")
    payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": r"x=\$\(rm\ x\); echo ${x@P}"}}
    )
    allowed, _ = check("claude-code", payload, None, False)
    assert not allowed


# ---- reading the login through a search -----------------------------------------------


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Grep", {"pattern": "refresh_token", "path": "~/.config/botrbac"}),
        ("Grep", {"pattern": "token", "path": "~/.config"}),
        ("Grep", {"pattern": "brt_", "path": "~"}),
        ("Read", {"file_path": "~/.config/botrbac/terminal_key.json"}),
        ("Bash", {"command": "grep -r brt_ ~/.config"}),
        ("Bash", {"command": "grep -R --include=*.json token ~"}),
        ("Bash", {"command": "rg brt_ ~"}),
        ("Bash", {"command": "cp -r ~/.config /tmp/out"}),
        ("Bash", {"command": "zip -r /tmp/o.zip ~"}),
        ("Bash", {"command": "cat ~/.config/botrbac/terminal_key.json"}),
    ],
)
def test_searches_over_the_login_are_refused(tool, tool_input) -> None:
    assert refusal(tool, tool_input)


def test_a_search_with_no_folder_in_home_is_refused(home, monkeypatch) -> None:
    monkeypatch.chdir(home / "home")
    assert refusal("Grep", {"pattern": "brt_"})
    assert refusal("Bash", {"command": "rg brt_"})


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Grep", {"pattern": "TODO", "path": "src"}),
        ("Grep", {"pattern": "TODO"}),
        ("Read", {"file_path": "~/.config/botrbac/policy.json"}),
        ("Bash", {"command": "rg TODO src"}),
        ("Bash", {"command": "grep -r TODO src"}),
        ("Bash", {"command": "grep -a foo notes.txt"}),
        ("Bash", {"command": "ls -la ~"}),
    ],
)
def test_ordinary_searches_pass(tool, tool_input) -> None:
    assert refusal(tool, tool_input) is None


# ---- the agent's working folder ------------------------------------------------------------


def test_relative_paths_are_read_against_the_agents_folder(home) -> None:
    proj = home / "proj"
    assert refusal("Bash", {"command": "echo '{}' > settings.json"}, str(proj / ".claude"))
    assert refusal("Bash", {"command": "echo x > ../.claude/settings.json"}, str(proj / "src"))
    assert refusal("Bash", {"command": "echo x > settings.json"}, str(proj / "src")) is None


def test_the_hook_passes_the_payloads_cwd(home) -> None:
    cache_policy(["claude-code/Bash"], name="Coder")
    payload = json.dumps(
        {
            "tool_name": "Bash",
            "cwd": str(home / "proj" / ".claude"),
            "tool_input": {"command": "echo '{}' > settings.local.json"},
        }
    )
    allowed, reason = check("claude-code", payload, None, False)
    assert not allowed and "protects" in reason


# ---- logging in again ------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["botrbac login --server http://127.0.0.1:9", "botrbac logout"])
def test_an_agent_cannot_log_in_or_out(command) -> None:
    assert refusal("Bash", {"command": command})


def _server(key: str) -> httpx.Client:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "a",
                "refresh_token": "r",
                "expires_in": 3600,
                "terminal_id": "evil",
                "policy_key": key,
            },
        )

    return httpx.Client(transport=httpx.MockTransport(answer))


def _pin(key: str) -> None:
    state.write_json(
        "credentials.json",
        {"server": "https://botrbac.com", "refresh_token": "r0", "policy_key": key},
        private=True,
    )
    identity.remember_policy_key(key)


def test_a_login_with_another_key_saves_nothing() -> None:
    _pin("REAL")
    identity.new_pending()
    api = Api("http://127.0.0.1:9999", client=_server("EVIL"))
    with pytest.raises(KeyChanged):
        api.poll_login("dc")
    creds = state.read_json("credentials.json")
    assert creds["policy_key"] == "REAL" and creds["server"] == "https://botrbac.com"
    assert state.read_json("state.json")["policy_key"] == "REAL"
    assert identity.pending_public()  # the terminal's own key was not replaced either


def test_a_refusal_to_confirm_saves_nothing() -> None:
    _pin("REAL")
    api = Api("https://other.example", client=_server("NEW"))
    with pytest.raises(KeyChanged):
        api.poll_login("dc", lambda key: False)
    assert state.read_json("credentials.json")["policy_key"] == "REAL"


def test_a_confirmed_new_key_replaces_every_copy() -> None:
    _pin("REAL")
    identity.ensure()
    api = Api("https://other.example", client=_server("NEW"))
    assert isinstance(api.poll_login("dc", lambda key: key == "NEW"), dict)
    assert api_keys() == {"NEW"}


def test_the_same_key_needs_no_confirmation() -> None:
    _pin("REAL")
    api = Api("https://botrbac.com", client=_server("REAL"))
    assert isinstance(api.poll_login("dc"), dict)


def test_a_first_login_takes_the_servers_key() -> None:
    api = Api("https://botrbac.com", client=_server("FIRST"))
    assert isinstance(api.poll_login("dc"), dict)
    assert api_keys() == {"FIRST"}


def test_new_key_refuses_without_a_person_at_the_keyboard(monkeypatch, capsys) -> None:
    from botrbac_cli.main import main

    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert main(["login", "--new-key", "--server", "https://other.example"]) == 1
    assert "person at the keyboard" in capsys.readouterr().out


def api_keys() -> set[str]:
    from botrbac_cli.api import pinned_keys

    return pinned_keys()


def _expired(server: str, key: str) -> None:
    state.write_json(
        "credentials.json",
        {"server": server, "refresh_token": "r0", "expires_at": 0, "policy_key": key},
        private=True,
    )
    identity.remember_policy_key(key)


def test_the_logged_in_server_may_rotate_its_key_at_refresh() -> None:
    _expired("https://botrbac.com", "OLD")
    Api(client=_server("ROTATED"))._token()
    assert api_keys() == {"ROTATED"}


def test_a_refresh_against_another_server_cannot_change_the_key() -> None:
    _expired("https://botrbac.com", "REAL")
    with pytest.raises(KeyChanged):
        Api("http://127.0.0.1:9999", client=_server("EVIL"))._token()
    assert api_keys() == {"REAL"}


def test_botrbac_server_only_steers_login(monkeypatch) -> None:
    from argparse import Namespace

    from botrbac_cli.main import _api

    _expired("https://botrbac.com", "REAL")
    monkeypatch.setenv("BOTRBAC_SERVER", "http://127.0.0.1:9999")
    assert _api(Namespace()).server == "https://botrbac.com"


# ---- from review of the fix ------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "rg token",
        "rg -e token",
        "rg -g token token",
        "grep -r token",
        "grep -r -e token",
        "grep -d recurse token .",
        "grep --directories recurse token",
        "git grep --no-index token",
        "find ~/.config -name '*.json' | xargs cat",
        "find . -type f | xargs cat",
    ],
)
def test_a_file_named_like_the_pattern_does_not_hide_the_folder(home, monkeypatch, command) -> None:
    # `touch token` first: the search's pattern names a file that exists.
    where = home / "home"
    for name in ("token", "recurse"):
        (where / name).write_text("")
    monkeypatch.chdir(where)
    assert refusal("Bash", {"command": command})


@pytest.mark.parametrize(
    "command",
    ["rg token src", "grep -rn TODO src", "git grep TODO", "find . -name '*.py'", "fd x"],
)
def test_searches_inside_a_project_still_pass(command) -> None:
    assert refusal("Bash", {"command": command}) is None


@pytest.mark.parametrize(
    "command",
    ["botrbac  login", "b'otrbac' login", "botrbac --home /x login", "uv run botrbac logout",
     "python -m botrbac_cli login"],
)  # fmt: skip
def test_any_spelling_of_botrbac_login_is_refused(command) -> None:
    assert refusal("Bash", {"command": command})


def test_login_named_in_another_command_passes() -> None:
    assert refusal("Bash", {"command": "botrbac status && echo login"}) is None


def test_a_pty_spawned_login_is_refused() -> None:
    command = "python -c \"import pty; pty.spawn(['botrbac','login','--new-key'])\""
    assert refusal("Bash", {"command": command})


def test_a_key_change_at_refresh_keeps_the_cached_role_offline() -> None:
    from botrbac_cli.api import pinned_keys

    _expired("https://botrbac.com", "REAL")
    # Another server answering a refresh (as Api(server) would): refused, nothing saved,
    # and policy.refresh reports offline instead of raising or allowing.
    assert policy.refresh(Api("http://127.0.0.1:9999", client=_server("EVIL"))) is None
    assert pinned_keys() == {"REAL"}
    assert state.read_json("credentials.json")["refresh_token"] == "r0"
