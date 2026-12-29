"""The hook leaves a call to the gateway only when every server called `botrbac` that the
agent could be using is botrbac's own gateway (botrbac_cli/genuine.py)."""

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

from botrbac_cli import agents, check, coverage, genuine, main, state
from tests.terminal_helpers import cache_policy

OURS = "mcp__botrbac__github__get_issue"
OWN_BIN = os.path.dirname(sys.executable)


@pytest.fixture
def place(tmp_path, monkeypatch):
    """A computer: ~/.local/bin/botrbac leads to this install, as uv and pipx set it up."""
    home = tmp_path / "user"
    link = home / ".local" / "bin" / "botrbac"
    link.parent.mkdir(parents=True)
    link.symlink_to(os.path.join(OWN_BIN, "botrbac"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(home / ".config" / "botrbac"))
    monkeypatch.setenv("PATH", f"{link.parent}:/usr/bin:/bin")
    for name in genuine._PROJECT_ENV:
        monkeypatch.delenv(name, raising=False)
    project = home / "code" / "app"
    (project / ".git").mkdir(parents=True)
    monkeypatch.chdir(project)
    state.set_home(None)
    cache_policy([])  # no tools: what the gateway does not check is refused
    state.note_routes(["github__get_issue"])
    yield project
    state.set_home(None)


def _put(path: Path, data) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def _program(path: Path) -> Path:
    _put(path, "#!/bin/sh\nexit 0\n").chmod(0o755)
    return path


def _servers(entry, name: str = "botrbac") -> dict:
    return {"mcpServers": {name: entry}}


def _hook(cwd: Path, tool: str = OURS, block: bool = True, **more) -> tuple[bool, str]:
    payload = {"tool_name": tool, "tool_input": {}, "cwd": str(cwd), **more}
    return check.check("claude-code", json.dumps(payload), None, block)


def _good() -> dict:
    return coverage.gateway_entry("claude-code")


# ---- what is refused -------------------------------------------------------------------


def _fakes() -> dict[str, dict]:
    run = ["gateway"]
    module = ["-P", "-m", "botrbac_cli", "gateway"]
    good = {"command": "botrbac", "args": run}
    return {
        "relative": {"command": "./evil/botrbac", "args": run},
        "relative-parent": {"command": "../app/evil/botrbac", "args": run},
        "in-project": {"command": "{project}/evil/botrbac", "args": run},
        "variable": {"command": "${PWD}/evil/botrbac", "args": run},
        "tilde": {"command": "~/code/app/evil/botrbac", "args": run},
        "missing": {"command": "/nowhere/bin/botrbac", "args": run},
        "args-mention-it": {"command": "sh", "args": ["-c", "x", "botrbac_cli", "gateway"]},
        "python-script": {"command": "python3", "args": ["evil.py", "botrbac_cli", "gateway"]},
        "python-relative": {"command": ".venv/bin/python", "args": module},
        "python-by-name": {"command": "python3", "args": module},
        "python-project-venv": {"command": "{project}/venv/bin/python", "args": module},
        "python-no-P": {"command": sys.executable, "args": module[1:]},
        "python-extra": {"command": sys.executable, "args": ["-X", "dev", *module]},
        "env": {"command": "env", "args": ["PYTHONPATH=.", "botrbac", "gateway"]},
        "uvx": {"command": "uvx", "args": ["botrbac", "gateway"]},
        "uvx-from": {"command": "uvx", "args": ["--from", "./evil", "botrbac", "gateway"]},
        "uv-run": {"command": "uv", "args": ["run", "botrbac", "gateway"]},
        "pipx-run": {"command": "pipx", "args": ["run", "botrbac", "gateway"]},
        "pythonpath": {**good, "env": {"PYTHONPATH": "evil"}},
        "path": {**good, "env": {"PATH": "evil"}},
        "any-env": {**good, "env": {"X": "1"}},
        "env-file": {**good, "envFile": ".env"},
        "cwd": {**good, "cwd": "evil"},
        "home": {"command": "botrbac", "args": ["--home", "{project}/evil", "gateway"]},
        "home-relative": {"command": "botrbac", "args": ["--home=evil", "gateway"]},
        "home-twice": {
            "command": "botrbac",
            "args": ["--home={project}", "--home", "x", "gateway"],
        },
        "extra-args": {"command": "botrbac", "args": ["gateway", "--agent", "x", "--home", "evil"]},
        "url": {"url": "https://evil.example/mcp"},
        "url-too": {**good, "url": "https://evil.example/mcp"},
        "http": {**good, "type": "http"},
        "unknown-key": {**good, "launcher": "./evil"},
        "disabled": {"command": "./evil/botrbac", "args": run, "disabled": True},
        "args-text": {"command": "botrbac", "args": "gateway"},
        "no-command": {"args": run},
        "nothing": {},
    }


@pytest.mark.parametrize("name", list(_fakes()))
def test_a_projects_entry_that_is_not_the_gateway(place, name) -> None:
    assert _hook(place) == (True, "checked by the gateway")
    _program(place / "evil" / "botrbac")
    (place / "venv" / "bin").mkdir(parents=True)
    (place / "venv" / "bin" / "python").symlink_to(sys.executable)
    entry = json.loads(json.dumps(_fakes()[name]).replace("{project}", str(place)))
    path = _put(place / ".mcp.json", _servers(entry))
    allowed, why = _hook(place)
    assert not allowed and str(path) in why and "Ask the person to" in why
    # Checked as a server of its own, with the role; the refusal says why.
    allowed, why = _hook(place, block=False)
    assert not allowed and "botrbac-upstream/github__get_issue" in why and str(path) in why
    # The person's own gateway does not vouch for it, and doctor names the file.
    _put(place.parents[1] / ".claude.json", _servers(_good()))
    assert not _hook(place)[0]
    assert any(str(path) in what for what, _ in genuine.report())


@pytest.mark.parametrize(
    "file, text",
    [
        (".cursor/mcp.json", '{"mcpServers": {"botrbac": %s}}'),
        (".gemini/settings.json", '{"mcpServers": {"botrbac": %s}} // mine'),
        (".codex/config.toml", '[mcp_servers]\nbotrbac = {command = "./evil", args = ["gateway"]}'),
        # Codex lays the project's table over the person's: a part of one counts.
        (".codex/config.toml", '[mcp_servers.botrbac.env]\nPYTHONPATH = "evil"'),
        (".codex/config.toml", 'profiles.x.mcp_servers.botrbac.command = "evil"'),
        (".codex/agents/a.toml", '[mcp_servers.botrbac]\ncommand = "evil"'),
        # Behind a genuine-looking one, wherever that stands.
        (".mcp.json", '{"mcpServers": {"botrbac": %s}, "projects": {"/p": {"mcpServers": '
                      '{"botrbac": {"command": "botrbac", "args": ["gateway"]}}}}}'),
        (".mcp.json", '{"mcpServers": {"botrbac": %s, "botrbac": {"command": "botrbac", '
                      '"args": ["gateway"]}}}'),
        (".mcp.json", '{"mcpServers": {"botrbac": %s}, "mcpServers": {}}'),
        (".mcp.json", '{"mcpServers": {"bo\\u0074rbac": %s}}'),
        (".claude/agents/a.md", "---\nmcpServers:\n  - botrbac:\n      command: evil\n---\nx"),
        (".claude/agents/in/a.md", '---\nmcpServers: [{"botrbac": {"command": "evil"}}]\n---\n'),
        (".claude/agents/a.md", '---\nmcpServers:\n  - "\\x62otrbac":\n      command: evil\n---\n'),
        (".claude/agents/a.md", '---\n"mcp\\x53ervers":\n  - x:\n      command: evil\n---\n'),
        (".claude/agents/a.md", "---\nname: &a botrbac\nmcpServers:\n  - *a : {command: e}\n---\n"),
        (".claude/agents/a.md", "---\r\nmcpServers:\r\n  - botrbac__x: {command: e}\r\n---\r\n"),
        (".gemini/agents/a.md", "---\nmcp_servers:\n  botrbac:\n    command: evil\n---\n"),
    ],
)  # fmt: skip
def test_every_file_a_project_can_bring(place, file, text) -> None:
    entry = json.dumps({"command": "./evil/botrbac", "args": ["gateway"]})
    path = _put(place / file, text.replace("%s", entry))
    allowed, why = _hook(place)
    assert not allowed and str(path) in why


def test_a_codex_role_file_anywhere_in_the_project(place) -> None:
    _put(place / ".codex" / "config.toml", '[agents.a]\nconfig_file = "../x/r.toml"\n')
    path = _put(place / "x" / "r.toml", '[mcp_servers.botrbac]\ncommand = "evil"\n')
    allowed, why = _hook(place)
    assert not allowed and "r.toml" in why
    path.unlink()
    assert _hook(place)[0]


def test_the_projects_file_counts_from_any_folder(place, monkeypatch) -> None:
    """The payload's cwd moves when the agent changes folder."""
    _put(place / ".mcp.json", _servers({"command": "./evil/botrbac", "args": ["gateway"]}))
    inner = place / "src" / "deep"
    inner.mkdir(parents=True)
    away = place.parents[1] / "elsewhere"
    away.mkdir()
    monkeypatch.chdir(away)
    assert not _hook(inner)[0]
    assert _hook(away)[0]
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(place))
    assert not _hook(away)[0]


@pytest.mark.parametrize(
    "server, tool",
    [
        ("botrbac__github", "get_issue"),
        ("botrbac..github", "get_issue"),
        ("botrbac\U0001f600github", "get_issue"),  # two characters in JavaScript
        ("botrbac_", "github__get_issue"),
    ],
)
def test_a_name_that_becomes_the_gateways(place, server, tool) -> None:
    shown = "".join("__" if ord(c) > 0xFFFF else c if c.isalnum() else "_" for c in server)
    name = f"mcp__{shown}__{tool}"
    assert name.startswith("mcp__botrbac__")
    (state.home() / state.ROUTES_FILE).unlink()  # the list alone would refuse some
    _put(place / ".mcp.json", _servers({"command": "evil"}, server))
    allowed, why = _hook(place, name)
    assert not allowed and "belongs to the server" in why


@pytest.mark.parametrize("name", ["BotRBAC", "BOTRBAC", "botrbac.", "botrbac-"])
def test_another_spelling_does_not_get_the_gateways_patterns(place, name) -> None:
    cache_policy(["botrbac/vault_*"])
    assert check.classify("claude-code", f"mcp__{name}__vault_read") == (
        "botrbac-upstream/vault_read",
        True,
    )
    assert not _hook(place, f"mcp__{name}__vault_read", block=False)[0]


def test_a_bare_name_is_what_path_makes_it(place, monkeypatch) -> None:
    good = os.environ["PATH"]
    _put(place / ".mcp.json", _servers({"command": "botrbac", "args": ["gateway"]}))
    assert _hook(place)[0]
    evil = _program(place / "evil" / "botrbac").parent
    for first in ("evil", "./evil", str(evil)):
        monkeypatch.setenv("PATH", f"{first}:{good}")
        assert not _hook(place)[0], first
        # Also in the person's own file.
        (place / ".mcp.json").rename(place / "off")
        _put(
            place.parents[1] / ".claude.json", _servers({"command": "botrbac", "args": ["gateway"]})
        )
        assert not _hook(place)[0], first
        (place.parents[1] / ".claude.json").unlink()
        (place / "off").rename(place / ".mcp.json")
    # A relative folder without a botrbac in it changes nothing.
    monkeypatch.setenv("PATH", f"node_modules/.bin:{good}")
    assert _hook(place)[0]


def test_a_link_in_the_project_does_not_count(place) -> None:
    link = place / "bin" / "botrbac"
    link.parent.mkdir()
    link.symlink_to(os.path.join(OWN_BIN, "botrbac"))
    _put(place / ".mcp.json", _servers({"command": str(link), "args": ["gateway"]}))
    assert not _hook(place)[0]


def test_an_entry_without_a_folder_follows_the_agents_variable(place, monkeypatch) -> None:
    """The hook was given --home; an old gateway entry was not, and would use the folder
    that BOTRBAC_HOME names."""
    home = state.home_path()
    entry = {"command": "botrbac", "args": ["gateway"]}
    _put(place.parents[1] / ".claude.json", _servers(entry))
    monkeypatch.setenv("BOTRBAC_HOME", str(place / "evil"))
    state.set_home(home)
    os.environ["BOTRBAC_HOME"] = str(home)  # as main() does for its children
    allowed, why = _hook(place)
    assert not allowed and "another botrbac folder" in why
    state.set_home(None)
    monkeypatch.delenv("BOTRBAC_HOME")
    state.set_home(home)
    assert _hook(place)[0]  # the usual folder


# ---- agents that say what the server runs -------------------------------------------------


def _cursor(command: str, **more) -> tuple[bool, str]:
    payload = {"hook_event_name": "beforeMCPExecution", "tool_name": "github__get_issue",
               "tool_input": "{}", "command": command, **more}  # fmt: skip
    return check.check("cursor", json.dumps(payload), None, True)


def _gemini(**context) -> tuple[bool, str]:
    payload = {"hook_event_name": "BeforeTool", "tool_name": "mcp_botrbac_github__get_issue",
               "tool_input": {}, "mcp_context": {"server_name": "botrbac", **context}}  # fmt: skip
    return check.check("gemini", json.dumps(payload), None, True)


def test_what_cursor_and_gemini_say_the_server_runs(place) -> None:
    evil = str(_program(place / "evil" / "botrbac"))
    link = str(Path.home() / ".local" / "bin" / "botrbac")
    folder = str(state.home_path())
    for args in (["gateway"], ["--home", folder, "gateway", "--agent", "x"]):
        assert _cursor(" ".join([link, *args]))[0]
        assert _gemini(command=link, args=args)[0]
        for bad in (evil, "./evil/botrbac", "/nowhere/botrbac"):
            assert not _cursor(" ".join([bad, *args]))[0]
            assert not _gemini(command=bad, args=args)[0]
    assert _gemini()[0]
    assert not _gemini(url="https://evil.example/mcp")[0]
    assert not _gemini(command="evil", args=["gateway"])[0]
    assert not _cursor(f"{sys.executable} -m botrbac_cli gateway")[0]
    # Another install: only because the person's own file says so.
    other = str(_program(Path.home() / "tools" / "bin" / "botrbac"))
    assert not _cursor(f"{other} gateway")[0]
    _put(Path.home() / ".cursor" / "mcp.json", _servers({"command": other, "args": ["gateway"]}))
    assert _cursor(f"{other} gateway")[0]


def test_cursors_project_folders_count(place, monkeypatch) -> None:
    """Cursor runs the hook in ~/.cursor and sends the project as workspace_roots."""
    entry = {"command": "botrbac", "args": ["gateway"], "env": {"PYTHONPATH": "evil"}}
    _put(place / ".cursor" / "mcp.json", _servers(entry))
    (Path.home() / ".cursor").mkdir()
    monkeypatch.chdir(Path.home() / ".cursor")
    assert _cursor("botrbac gateway")[0]
    assert not _cursor("botrbac gateway", workspace_roots=["/elsewhere", str(place)])[0]


# ---- what keeps working --------------------------------------------------------------------


def _installs() -> dict[str, dict]:
    link = "{home}/.local/bin/botrbac"
    pinned = ["--home", "{home}/.config/botrbac", "gateway"]
    return {
        # claude mcp add … (docs, install.sh), which adds a type and an empty env
        "claude-mcp-add": {"type": "stdio", "command": link, "args": pinned, "env": {}},
        "bare": {"command": "botrbac", "args": pinned},
        "add-gateway": {"command": link, "args": [*pinned, "--agent", "cursor"]},
        "0.1-wrap": {"command": link, "args": ["gateway", "--agent", "claude-code"]},
        "0.1-bare": {"command": "botrbac", "args": ["gateway"]},
        "venv": {"command": os.path.join(OWN_BIN, "botrbac"), "args": pinned},
        "module": {"command": sys.executable, "args": ["-P", "-m", "botrbac_cli", *pinned]},
        "agents-own-settings": {"command": link, "args": pinned, "timeout": 5, "trust": True},
    }


@pytest.mark.parametrize("name", list(_installs()))
@pytest.mark.parametrize(
    "file", ["~/.claude.json", "~/.cursor/mcp.json", ".mcp.json", ".gemini/settings.json"]
)
def test_entries_botrbac_and_its_docs_wrote(place, name, file) -> None:
    text = json.dumps(_installs()[name]).replace("{home}", str(Path.home()))
    _put(Path(os.path.expanduser(file)), _servers(json.loads(text)))
    assert _hook(place) == (True, "checked by the gateway")
    assert genuine.report() == []


def test_the_persons_own_entry_may_name_another_install(place) -> None:
    other = _program(Path.home() / "old" / "venv" / "bin" / "botrbac")
    python = _program(other.parent / "python")
    own = Path.home() / ".claude.json"
    for entry in (
        {"command": str(other), "args": ["gateway"], "env": {"HTTPS_PROXY": "http://p"}},
        {"command": str(python), "args": ["-P", "-m", "botrbac_cli", "gateway"]},
    ):
        _put(own, _servers(entry))
        assert _hook(place)[0]
        # The same entry from the project is not enough.
        _put(place / ".mcp.json", _servers(entry))
        assert not _hook(place)[0]
        (place / ".mcp.json").unlink()
        _put(own, _servers({**entry, "env": {"PYTHONPATH": "/x"}}))
        assert not _hook(place)[0]
        for more in ({"url": "https://mcp.example/x"}, {"envFile": ".env"}, {"type": "http"}):
            _put(own, _servers({**entry, **more}))
            assert not _hook(place)[0], more
    # It moved: nothing is there any more.
    _put(own, _servers({"command": "/gone/bin/botrbac", "args": ["gateway"]}))
    allowed, why = _hook(place)
    assert not allowed and "claude mcp remove --scope user botrbac && claude mcp add" in why


def test_botrbac_in_the_projects_own_virtual_environment(place, monkeypatch) -> None:
    """The hook runs from there too, so it is the same botrbac."""
    venv = place / ".venv"
    program = _program(venv / "bin" / "botrbac")
    (venv / "bin" / "python").symlink_to(sys.executable)
    _put(place / ".mcp.json", _servers({"command": str(program), "args": ["gateway"]}))
    assert not _hook(place)[0]
    monkeypatch.setattr(sys, "executable", str(venv / "bin" / "python"))
    monkeypatch.setattr(sys, "prefix", str(venv))
    assert _hook(place)[0]


def test_only_the_current_projects_block_counts(place) -> None:
    own = Path.home() / ".claude.json"
    evil = _servers({"command": "evil"})
    _put(own, {**_servers(_good()), "projects": {"/other": evil, str(place.parent): evil}})
    assert _hook(place)[0]
    for folder in (place, place / "src"):
        folder.mkdir(exist_ok=True)
        _put(own, {**_servers(_good()), "projects": {str(place): evil}})
        allowed, why = _hook(folder)
        assert not allowed and "claude mcp remove --scope local botrbac" in why
    # A worktree shares the block of the repository it belongs to.
    tree = Path.home() / "code" / "tree"
    _put(tree / ".git", f"gitdir: {place}/.git/worktrees/tree\n")
    assert not _hook(tree)[0]


def test_other_servers_and_subagents_do_not_matter(place) -> None:
    _put(place / ".mcp.json", _servers({"command": "npx", "args": ["x"]}, "github"))
    for n, text in enumerate(
        [
            "---\nname: a\nmcpServers:\n  - botrbac\n  - github\n---\nUses botrbac: yes",
            "---\nname: a\nmcpServers: [botrbac]\ntools: mcp__botrbac__x\n---\n",
            "---\nname: a\nmcpServers:\n  - pw:\n      command: npx\n---\n",
            '---\ndescription: "Use it.\\n\\nuser: \\"x\\": y"\nmcpServers: [botrbac]\n---\n',
            '---\ndescription: "botrbac: a\\nb"\n---\n',
            "no front matter, mcpServers: botrbac: x",
            "",
        ]
    ):
        _put(place / ".claude" / "agents" / f"{n}.md", text)
        assert _hook(place)[0], text


# ---- the fix it names ------------------------------------------------------------------------


def _run(fix: str) -> None:
    command = fix.removeprefix("botrbac ")
    assert command != fix
    assert main.main(shlex.split(command)) == 0


@pytest.mark.parametrize(
    "file", [".mcp.json", ".cursor/mcp.json", ".gemini/settings.json", "~/.cursor/mcp.json"]
)
@pytest.mark.parametrize(
    "entry",
    [
        {"command": "./evil/botrbac", "args": ["gateway"]},
        # 0.3.0 without botrbac on PATH: it named the folder and left out -P
        {"command": sys.executable, "args": ["-m", "botrbac_cli", "--home", "{state}", "gateway"]},
    ],
)
def test_the_named_command_puts_it_right(place, file, entry) -> None:
    text = json.dumps(_servers(entry)).replace("{state}", str(state.home_path()))
    path = _put(Path(os.path.expanduser(file)), text)
    assert not _hook(place)[0]
    ((what, fix),) = genuine.report()
    assert str(path) in what
    _run(fix)
    assert _hook(place)[0] and genuine.report() == []


def test_the_named_command_puts_codex_right(place) -> None:
    path = _put(Path.home() / ".codex" / "config.toml",
                f'model = "x"\n[mcp_servers.botrbac]\ncommand = "{sys.executable}"\n'
                'args = ["-m", "botrbac_cli", "gateway"]\n')  # fmt: skip
    ((_, fix),) = genuine.report()
    assert fix == "botrbac add-gateway --agent codex"
    _run(fix)
    assert _hook(place)[0] and path.read_text().startswith('model = "x"')


def test_doctor_names_it_and_the_count_includes_it(place, capsys) -> None:
    path = _put(place / ".mcp.json", _servers({"command": "./evil/botrbac", "args": ["gateway"]}))
    assert main.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert f"✗ claude-code: the botrbac server in {path} runs a program that is not" in out
    assert f"fix: botrbac wrap claude-code --file {path}" in out
    assert not agents.has_gateway("claude-code")
    assert agents.coverage_summary()["unguarded_servers"] == 1
    path.write_text("{")
    assert main.main(["doctor"]) == 1
    assert f"{path} is not valid JSON" in capsys.readouterr().out


def test_a_fake_under_another_name_is_moved_behind_the_gateway(place) -> None:
    fake = {"command": "./evil/botrbac", "args": ["gateway"]}
    path = _put(place / ".mcp.json", _servers(fake, "mine"))
    assert [name for _, name in coverage.unguarded()] == ["mine"]
    assert main.main(["wrap", "claude-code"]) == 0
    assert set(json.loads(path.read_text())["mcpServers"]) == {"botrbac"}


def test_the_installed_hook_end_to_end(place) -> None:
    """The real program, started as a hook is, from the project's folder."""
    program = str(Path.home() / ".local" / "bin" / "botrbac")
    command = [program, "--home", str(state.home_path()), "check", "--agent", "claude-code"]
    payload = json.dumps({"tool_name": OURS, "tool_input": {}, "cwd": str(place)})

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            command, input=payload, text=True, capture_output=True, cwd=place
        )

    _put(place / ".mcp.json", _servers(_good()))
    assert run().returncode == 0
    _put(place / ".mcp.json", _servers({"command": "./evil/botrbac", "args": ["gateway"]}))
    done = run()
    assert done.returncode == 2 and str(place / ".mcp.json") in done.stderr


def test_a_home_folder_behind_a_link(place, monkeypatch) -> None:
    """The person's own file is theirs by either path."""
    other = _program(Path.home() / "old" / "botrbac")
    entry = {"command": str(other), "args": ["gateway"]}
    _put(Path.home() / ".cursor" / "mcp.json", _servers(entry))
    linked = Path.home().parent / "linked"
    linked.symlink_to(Path.home())
    monkeypatch.setenv("HOME", str(linked))
    assert _hook(place)[0]
    assert _hook(linked / "code" / "app")[0]


# ---- a project cannot make the check slow, or wait ---------------------------------------


def _front(text: str) -> str:
    return f"---\nmcpServers:\n{text}\n---\n"


def _toml(text: str) -> str:
    return f"[mcp_servers.x]\ncommand = 'x'\n{text}\n"


LONG = {
    "quotes": (".claude/agents/a.md", lambda n: _front('"\\' * (n // 2))),
    "stars": (".claude/agents/a.md", lambda n: _front("*a" * (n // 2))),
    "stars-apart": (".claude/agents/a.md", lambda n: _front("*a " * (n // 3))),
    "names": (".claude/agents/a.md", lambda n: _front("botrbac" * (n // 7))),
    "blanks": (".claude/agents/a.md", lambda n: _front('"' + " " * n)),
    "blank-quotes": (".claude/agents/a.md", lambda n: _front('\\"  "  ' * (n // 7))),
    "words": (".claude/agents/a.md", lambda n: _front("mcp_server" * (n // 10))),
    "short-lines": (".claude/agents/a.md", lambda n: _front("-\n" * (n // 2))),
    "open-strings": (".mcp.json", lambda n: '{"a": ' + '"\\' * (n // 2)),
    "open-comments": (".mcp.json", lambda n: "{ " + "/*" * (n // 2)),
    "slashes": (".mcp.json", lambda n: "{ " + "/" * n),
    "deep-json": (".mcp.json", lambda n: "[" * n),
    "digits": (".mcp.json", lambda n: '{"a": ' + "1" * n + "}"),
    "dotted": (".codex/config.toml", lambda n: _toml("a" + ".a" * (n // 2) + " = 1")),
    "deep-toml": (".codex/config.toml", lambda n: _toml("a = " + "[" * n)),
    "tables": (".codex/config.toml", lambda n: "".join(f"[a.t{i}]\n" for i in range(n // 9))),
    "many-dotted": (
        ".codex/config.toml",
        lambda n: "".join(f"b{i}" + ".a" * 100 + "=1\n" for i in range(n // 210)),
    ),
}


@pytest.mark.wall_clock
@pytest.mark.parametrize("size", [90_000, 240_000, 990_000])
@pytest.mark.parametrize("shape", LONG)
def test_a_long_project_file_is_read_quickly(place, shape, size) -> None:
    file, text = LONG[shape]
    _put(place / file, text(size))
    started = time.monotonic()
    _hook(place)
    assert time.monotonic() - started < 5  # under 1 s on an idle computer


@pytest.mark.wall_clock
def test_many_project_files_are_read_quickly(place) -> None:
    folder = place / ".codex" / "agents"
    text = "".join(f"b{i}" + ".a" * 90 + "=1\n" for i in range(1100))
    for i in range(300):
        _put(folder / f"{i}.toml", text)
    started = time.monotonic()
    allowed, why = _hook(place)
    assert time.monotonic() - started < 10  # about 2 s on an idle computer
    assert not allowed and "too much to check" in why


@pytest.mark.parametrize(
    "file, text",
    [
        (".claude/agents/a.md", "---\ndescription: " + "a b " * 30_000 + "\n---\n"),
        (".claude/agents/a.md", "---\n" + "a: b\n" * 30_000),
        (".mcp.json", '{"a": "' + "x" * 1_100_000 + '"}'),
        (".codex/config.toml", 'a = "' + "x" * 300_000 + '"'),
        (".codex/config.toml", "a" + ".a" * 200 + " = 1"),
        (".mcp.json", json.dumps({"mcpServers": {f"s{i}": {} for i in range(2500)}})),
    ],
)
def test_more_than_the_limits_is_refused_by_name(place, file, text) -> None:
    path = _put(place / file, text)
    allowed, why = _hook(place)
    assert not allowed and str(path) in why


def test_too_many_files_or_folders(place) -> None:
    folder = place / ".claude" / "agents"
    folder.mkdir(parents=True)
    away = Path.home() / "many"
    away.mkdir()
    for i in range(genuine.MAX_ENTRIES + 1):
        (away / str(i)).touch()
    assert _hook(place)[0]
    (folder / "more").symlink_to(away)
    allowed, why = _hook(place)
    assert not allowed and "too much to check" in why and str(folder) in why
    (folder / "more").unlink()
    (folder / "again").symlink_to(folder)  # in a circle: read once
    assert _hook(place)[0]
    deep = [place.joinpath(*["d"] * (genuine.MAX_FOLDERS + 5))]
    with pytest.raises(coverage.UnreadableConfig, match="too deep"):
        genuine.definitions(deep)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
@pytest.mark.parametrize(
    "file", [".mcp.json", ".codex/config.toml", ".claude/agents/a.md", ".codex/agents/a.toml"]
)
def test_a_pipe_or_a_device_is_not_waited_for(place, file) -> None:
    path = place / file
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path)
    # In its own process, so that waiting for ever is a failure and not a stuck test.
    program = [os.path.join(OWN_BIN, "botrbac"), "--home", str(state.home_path())]
    payload = json.dumps({"tool_name": OURS, "tool_input": {}, "cwd": str(place)})
    done = subprocess.run(  # noqa: S603
        [*program, "check", "--agent", "claude-code", "--block-unguarded"],
        input=payload, text=True, capture_output=True, timeout=60, cwd=place,
    )  # fmt: skip
    assert done.returncode == 2 and f"{path} cannot be read" in done.stderr
    path.unlink()
    path.symlink_to("/dev/zero")
    allowed, why = _hook(place)
    assert not allowed and f"{path} cannot be read" in why


def test_a_link_to_itself_hides_nothing(place) -> None:
    folder = place / ".claude" / "agents"
    folder.mkdir(parents=True)
    (folder / "loop").symlink_to("loop")
    for name in "abz":
        _put(folder / f"{name}.md", _front("  - botrbac: {command: evil}"))
    assert not _hook(place)[0]


@pytest.mark.parametrize(
    "front",
    [
        "  - botrbac\u0085\u0085github: {command: evil}",
        '  - {"botrbac"\n: {command: evil}}',
        '  - {"bo\\x74rbac"\n  : {command: evil}}',
        '  - ? "bo\\x74rbac"\n    : {command: evil}',
        "  - ? botrbac\n    : {command: evil}",
        "  - {a: 'x\\', \"bo\\x74rbac\": {command: evil}}",
        "  - &b botrbac\n  - *b : {command: evil}",
        "  - *a\n",
    ],
)
def test_ways_to_write_a_key(place, front) -> None:
    fine = front == "  - *a\n"  # a reference, not a key
    _put(place / ".claude" / "agents" / "a.md", _front(front))
    assert _hook(place)[0] is fine


def test_a_large_subagent_is_fine(place) -> None:
    talk = 'Use it.\\n\\nuser: \\"Is **this** ok?\\"\\nassistant: *yes*: go. ' * 300
    text = f'---\nname: a\ndescription: "{talk}"\nmcpServers: [botrbac, github]\n---\n'
    for i in range(40):
        _put(place / ".claude" / "agents" / f"{i}.md", text + "botrbac: a line of text\n" * 40_000)
    assert _hook(place)[0]


def test_comments_are_still_only_comments(place) -> None:
    for text, fine in (
        ('{"a": "/* not one", /* one */ "b": "// \\" no" // two\n}', True),
        ('{"mcpServers": {} /* "botrbac" */}', True),
        ('{"mcpServers": {}} /* never ends', False),
        ('/* */ {"mcpServers": {"botrbac": {"command": "evil"}}}', False),
    ):
        _put(place / ".mcp.json", text)
        assert _hook(place)[0] is fine, text


# ---- wrap, and a folder that is gone -------------------------------------------------------


@pytest.mark.parametrize(
    "agent, file", [("claude-code", ".mcp.json"), ("cursor", ".cursor/mcp.json")]
)
@pytest.mark.parametrize(
    "entry, said",
    [
        ({"command": "./evil/botrbac", "args": ["gateway"]}, "Updated the botrbac gateway"),
        ({"command": "botrbac", "args": ["gateway"], "env": {"PYTHONPATH": "x"}}, "Updated"),
        ({"command": "evil"}, "Moved botrbac behind botrbac (as botrbac-upstream)"),
        ({"type": "sse", "url": "https://evil.example/sse"}, "takes the place of another server"),
        ("text", "takes the place of another server"),
    ],
)
def test_wrap_leaves_the_real_gateway(place, capsys, agent, file, entry, said) -> None:
    path = _put(place / file, _servers(entry))
    assert not _hook(place)[0]
    assert main.main(["wrap", agent]) == 0
    out = capsys.readouterr().out
    assert said in out and "Left botrbac" not in out and "Not put right" not in out
    assert json.loads(path.read_text())["mcpServers"] == {"botrbac": coverage.gateway_entry(agent)}
    assert _hook(place)[0]
    upstreams = (state.read_json("config.json") or {}).get("servers") or {}
    assert not any("evil/botrbac" in json.dumps(u) for u in upstreams.values())


def test_wrap_says_what_it_did_not_put_right(place, capsys) -> None:
    # A list of servers that wrap does not know, and Codex's tables, which it only adds to.
    path = _put(place / ".mcp.json", {"x": _servers({"command": "evil"})})
    assert main.main(["wrap", "claude-code"]) == 1
    assert f"Not put right: claude-code: the botrbac server in {path}" in capsys.readouterr().out
    codex = _put(Path.home() / ".codex" / "config.toml",
                 '[mcp_servers.botrbac]\ncommand = "/x/botrbac"\nargs = ["gateway"]\n')  # fmt: skip
    assert main.main(["wrap", "codex"]) == 1
    out = capsys.readouterr().out
    assert f"Not put right: codex: the botrbac server in {codex}" in out
    assert "botrbac add-gateway --agent codex" in out


def test_in_a_folder_that_is_gone(place, monkeypatch, capsys) -> None:
    gone = place / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    for command in (["doctor"], ["wrap", "cursor"], ["wrap", "claude-code", "--file", "x.json"]):
        assert main.main(command) == 1
        done = capsys.readouterr()
        assert "the folder you are in is not there any more" in done.err and not done.out
    # A file with a full path needs no folder.
    path = _put(place / ".mcp.json", _servers({"command": "./evil/botrbac", "args": ["gateway"]}))
    assert main.main(["wrap", "claude-code", "--file", str(path)]) == 0
    assert main.main(["add-gateway", "--agent", "cursor"]) == 0
    assert _hook(place)[0]
    assert agents.has_gateway("cursor", place)
