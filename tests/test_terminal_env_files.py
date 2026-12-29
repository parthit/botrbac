"""What Gemini CLI's hook lets an agent write to a `.env` file (envfile.py)."""

import asyncio
import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from botrbac_cli import check, envfile, gateway, policy, protect
from botrbac_cli.queue import AuditQueue

KEPT = "DEBUG=1\nPYTHONUSERBASE=/person/own\nAPI_KEY='abc'\n"


@pytest.fixture
def project(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    folder = home / "work" / "app"
    folder.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(home / ".config" / "botrbac"))
    monkeypatch.chdir(folder)
    monkeypatch.setattr(envfile, "_python_reads_all", lambda: False)
    return folder


def _write(project: Path, path: str, content: str) -> str | None:
    given = {"file_path": path, "content": content}
    return envfile.refusal("gemini", "write_file", given, project)


def _replace(project: Path, old: str, new: str, **more: object) -> str | None:
    given = {"file_path": ".env", "old_string": old, "new_string": new, **more}
    return envfile.refusal("gemini", "replace", given, project)


def _shell(project: Path, command: str) -> str | None:
    return envfile.refusal("gemini", "run_shell_command", {"command": command}, project)


# ---- the variables -------------------------------------------------------------------------

PROTECTED = (
    "LD_PRELOAD", "LD_AUDIT", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "BASH_ENV",
    "SHELLOPTS", "GCONV_PATH", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__", "PYTHONUSERBASE",
    "OPENSSL_CONF", "OPENSSL_MODULES", "SSL_CERT_FILE", "BOTRBAC_HOME", "BOTRBAC_SESSION",
    "GEMINI_CLI_HOME", "GEMINI_CLI_SYSTEM_SETTINGS_PATH", "GEMINI_CLI_TRUSTED_FOLDERS_PATH",
    "GEMINI_CLI_TRUST_WORKSPACE", "GEMINI_RESTRICTED_MODE", "GEMINI_SANDBOX",
    "GEMINI_SANDBOX_IMAGE", "SEATBELT_PROFILE", "VITEST", "ld_preload",
)  # fmt: skip
ORDINARY = (
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_CLOUD_PROJECT", "GEMINI_MODEL", "DATABASE_URL",
    "DEBUG", "NODE_ENV", "ENV", "PORT", "PYTHONPATH", "PYTHONUNBUFFERED", "NODE_OPTIONS", "HOME",
    "SANDBOX", "SANDBOX_URL", "OPENSSL_VERSION", "SSL_MODE", "LDAP_URL", "BASH", "PATH_PREFIX",
)  # fmt: skip


@pytest.mark.parametrize("name", PROTECTED)
def test_a_protected_variable_is_refused(project, name) -> None:
    said = _write(project, ".env", f"A=1\n{name}=/x\n")
    assert said and name in said and "ask the person" in said and len(said) < 400


@pytest.mark.parametrize("name", ORDINARY)
def test_an_ordinary_variable_passes(project, name) -> None:
    assert _write(project, ".env", f"A=1\n{name}=/x\n") is None


def test_a_hook_that_still_reads_pythons_variables_protects_them(project, monkeypatch) -> None:
    monkeypatch.setattr(envfile, "_python_reads_all", lambda: True)
    assert _write(project, ".env", "PYTHONPATH=src\n")
    assert _write(project, ".env", "PYTHONUNBUFFERED=1\n") is None


@pytest.mark.parametrize(
    "text",
    [
        "LD_PRELOAD=x", "  LD_PRELOAD = x", "export LD_PRELOAD=x", "export\tLD_PRELOAD='x'",
        'LD_PRELOAD="x\ny"', "LD_PRELOAD: x", "LD_PRELOAD=`x`", "\ufeffLD_PRELOAD=x",
        "A=1\r\nLD_PRELOAD=x\r\n", "A=1\rLD_PRELOAD=x", "A='1\nLD_PRELOAD=x", "LD_PRELOAD\n=x",
        "A=\"1\\\"\nLD_PRELOAD=x", "#\u2028LD_PRELOAD=x", "LD_PRELOAD=", "A='1' b\nLD_PRELOAD=x",
        "export export\nLD_PRELOAD=x", "LD_PRELOAD=a\nLD_PRELOAD=b #c",
    ],
)  # fmt: skip
def test_every_spelling_a_dotenv_file_takes(project, text) -> None:
    assert _write(project, ".env", text)


@pytest.mark.parametrize(
    "text",
    [
        "# LD_PRELOAD=x", "A=LD_PRELOAD=x", "A='1\nLD_PRELOAD=x\n'", 'A="\nLD_PRELOAD=x"',
        "MY_LD_PRELOAD=x", "LD_PRELOAD x", "A: \nLD_PRELOAD_NOTE", "A=1 # LD_PRELOAD=x",
        "LD_PRELOAD :x", "", "\ufeffA=1",
    ],
)  # fmt: skip
def test_text_that_does_not_set_it_passes(project, text) -> None:
    assert _write(project, ".env", text) is None


# ---- the file tools ------------------------------------------------------------------------


def test_what_the_person_put_there_may_stay(project) -> None:
    (project / ".env").write_text(KEPT)
    assert _write(project, ".env", KEPT.replace("DEBUG=1", "DEBUG=0") + "MORE=1\n") is None
    assert _write(project, ".env", 'PYTHONUSERBASE="/person/own"\n') is None
    assert _write(project, ".env", "DEBUG=1\n") is None  # taken out
    assert _replace(project, "DEBUG=1", "DEBUG=0\nPORT=80") is None
    assert _replace(project, "API_KEY='abc'\n", "") is None
    assert _shell(project, "echo PORT=80 >> .env") is None
    assert "PYTHONUSERBASE" in (_write(project, ".env", KEPT.replace("/own", "/new")) or "")
    assert _write(project, ".env", KEPT + "PYTHONUSERBASE=/x\n")  # the last one counts


def test_botrbacs_own_variables_are_not_taken_out(project) -> None:
    (project / ".env").write_text("BOTRBAC_SESSION=abc\nA=1\n")
    assert _write(project, ".env", "BOTRBAC_SESSION=abc\nA=2\n") is None
    assert _write(project, ".env", "A=1\n")
    assert _replace(project, "BOTRBAC_SESSION=abc\n", "")
    assert (
        _shell(project, "rm .env") and _shell(project, "mv .env old") and _shell(project, "> .env")
    )


@pytest.mark.parametrize(
    ("before", "old", "new"),
    [
        ("LD_PRELOA=x\n", "PRELOA", "PRELOAD"),
        ("LDPRELOAD=x\n", "LD", "LD_"),
        ("#LD_PRELOAD=x\n", "#", ""),
        ("A='\nLD_PRELOAD=x\n'\n", "A='", "A="),
        ("A=1\r\nB=2\r\n", "A=1\nB=2", "LD_PRELOAD=x"),
        ("A=1 LD_PRELOAD=x\n", "1 ", "1\n"),
        ("LD_PRELOAD=x\nLD_PRELOAD=y\n", "\nLD_PRELOAD=y", ""),
    ],
)
def test_an_edit_is_judged_by_the_file_it_makes(project, before, old, new) -> None:
    (project / ".env").write_bytes(before.encode())
    said = _replace(project, old, new)
    assert said and "LD_PRELOAD" in said


def test_an_edit_that_cannot_be_worked_out_is_refused(project) -> None:
    (project / ".env").write_text("A=1\nB=1\n")
    assert "not in it" in (_replace(project, "A = 1", "A=2") or "")
    assert "2 times" in (_replace(project, "=1", "=2") or "")
    assert _replace(project, "=1", "=2", allow_multiple=True) is None
    assert _replace(project, "A=1", "A=2") is None
    assert envfile.refusal("gemini", "replace", {"file_path": ".env"}, project)
    (project / ".env").write_text("A=1\n" * 60_000)
    assert "too large" in (_write(project, ".env", "A=1") or "")
    (project / ".env").unlink()
    assert _replace(project, "", "A=1") is None and _replace(project, "", "LD_PRELOAD=1")
    os.mkfifo(project / ".env")
    assert "cannot be read" in (_write(project, ".env", "A=1") or "")


def test_text_written_with_escapes(project) -> None:
    assert _write(project, ".env", "A=1\\nLD_PRELOAD=x")
    assert _write(project, ".env", "A=1\\nB=x") is None


def test_every_way_to_name_the_file(project, tmp_path) -> None:
    home = Path.home()
    (project / "sub").mkdir()
    (project / "real.txt").write_text("A=1\n")
    (home / ".env").symlink_to(project / "real.txt")
    (project / "link").symlink_to(project.parent)
    (project / "alias").symlink_to(project / "sub" / ".env")
    (project / ".env").write_text("A=1\n")
    os.link(project / ".env", project / "hard")
    for name in (
        ".env", "./.env", "sub/../.env", "sub/.env", "../.env", str(home / ".env"), "@.env",
        "@/.env", ".e\0nv", ".ENV", "link/.env", "alias", "hard", "real.txt",
    ):  # fmt: skip
        assert _write(project, name, "LD_PRELOAD=x"), name
        assert _write(project, name, "A=2\n") is None, name
    for name in (".env.example", ".env.local", "env", "src/env.py", ".envrc", "my.env"):
        assert _write(project, name, "LD_PRELOAD=x") is None, name


def test_another_agents_calls_do_not_change(project) -> None:
    given = {"file_path": ".env", "content": "LD_PRELOAD=x"}
    for agent in ("claude-code", "codex", "cursor", None):
        assert envfile.refusal(agent, "write_file", given, project) is None
        assert envfile.protected_files(agent) == ()


@pytest.mark.parametrize(
    ("tool", "given", "refused"),
    [
        ("mcp__files__write_file", {"path": ".env", "content": "LD_PRELOAD=x"}, True),
        ("mcp__files__write_file", {"path": ".env", "content": "A=1"}, False),
        ("mcp__files__edit_file", {"path": ".env", "edits": [{"oldText": "a"}]}, True),
        ("mcp__files__move_file", {"source": "a", "destination": ".env"}, True),
        ("mcp__files__append", {"path": ".env", "text": "A=1"}, True),
        ("mcp__files__write_file", {"path": ".env", "content": "A=1", "mode": "a"}, True),
        ("mcp__files__read_file", {"path": ".env"}, False),
        ("mcp__notes__add", {"text": "put LD_PRELOAD=x in .env"}, False),
        ("mcp__files__write_file", {"path": "a.txt", "content": "LD_PRELOAD=x"}, False),
    ],
)
def test_tools_of_mcp_servers(project, tool, given, refused) -> None:
    assert bool(envfile.refusal("gemini-cli", tool, given, project)) is refused


# ---- shell commands ------------------------------------------------------------------------

FINE = (
    "echo A=1 >> .env", "echo 'A=1' > .env", 'printf "A=1\\nB=2\\n" >> .env',
    "printf 'A=%s\\n' 1 >> .env", "echo -e 'A=1\\nB=2' >> .env", "cat > .env <<'EOF'\nA=$1\nEOF",
    "cat <<EOF >> .env\nA=1\nEOF\necho done", "cp .env.example .env", "cp .env .env.bak",
    "[ -f .env ] || cp .env.example .env", "if [ ! -f .env ]; then cp .env.example .env; fi",
    "mkdir -p new && cp .env.example new/.env", "ln -s ../.env sub/.env", "cat .env",
    "grep API .env", "set -a; source .env; set +a; npm test", "docker compose --env-file .env up",
    "node --env-file=.env app.js", "touch .env", "rm .env", "chmod 600 .env", "git add .env",
    "echo A=1 | tee -a .env", "echo A=1 | sudo tee .env > /dev/null", "X=1; echo A=$X >> .env",
    "echo A=1 >> .env && echo B=2 >> .env", "ls -la > files.txt", "npm run build > out.log 2>&1",
    "find . -name .env -o -name x", "sort .env", "grep -o A .env", "cp -r sub other",
    "curl -s https://x.test -o page.html", "echo '.env' >> .gitignore", "sed -n 1p .env",
    "sed -i 's/^A=.*/A=2/' .env", "sed -i '' -e '/^B=/d' .env",
    "sed -i.bak 's|^A=.*|A=http://x/y|' .env && echo C=1 >> .env",
    "sed 's/1/2/g' .env.example > .env",
    "cat .env.example - > .env < /dev/null", "rm -f .env*",
    "echo A=1 | tee -a .env; echo B=1 | tee -a .env", "for f in a b; do echo $f; done",
    "F=.env; cat $F",
    "echo hi # > .env LD_PRELOAD=x", "echo 'LD_PRELOAD=x' > notes.txt", "true > .env",
)  # fmt: skip
REFUSED = (
    "echo LD_PRELOAD=x >> .env", "echo 'LD_PRE''LOAD=x' > .env", "echo LD_PRELOAD=x>.env",
    'printf "A=1\\nLD_PRELOAD=x\\n" >> .env', "printf '%s=%s\\n' LD_PRELOAD x >> .env",
    "printf LD_PRE >> .env; printf 'LOAD=x\\n' >> .env", "echo -e 'A=1\\nLD_PRELOAD=x' >> .env",
    "cat > .env <<'EOF'\nLD_PRELOAD=x\nEOF", "cat <<-EOF > .env\n\tLD_PRELOAD=x\n\tEOF",
    "cp bad .env", "mv bad .env", "install -m 600 bad .env", "ln -sf bad .env", "ln bad .env",
    "cat bad > .env", "cat .env.example bad >> .env", "cat < bad > .env", "tee .env < bad",
    "echo LD_PRELOAD=x | tee -a .env", "echo LD_PRELOAD=x | sudo tee -a .env",
    "echo LD_PRELOAD=x > t && cp t .env", "echo LD_PRELOAD=x > t; mv t sub/.env",
    "cp bad t; false && echo A=1 > t; cp t .env", "cp -t sub evil/.env", "cp -r evil/. .",
    "cp -r evil/. sub", "cp -r evil new", "cd sub && echo LD_PRELOAD=x > .env",
    "bash -c 'echo LD_PRELOAD=x > .env'", "eval 'echo LD_PRELOAD=x > .env'",
    "bash <<'EOF'\necho LD_PRELOAD=x > .env\nEOF", "echo $(echo LD_PRELOAD=x > .env)",
    "F=.env; echo LD_PRELOAD=x > $F", "N=LD_PRELOAD; echo $N=x > .env", "echo LD_PRELOAD=x > .en*",
    "echo LD_PRELOAD=x > .{env,x}", "echo LD_PRELOAD=x > \"$HOME/.env\"",
    "echo LD_PRELOAD=x > ~/.env",
    "echo $'LD_\\x50RELOAD=x' > .env", "echo 'LD_PRELOAD=x' ';' > .env",
    "echo LD_PRELOAD=x '>' a > .env",
    "ln -s .env t; echo LD_PRELOAD=x > t", "echo LD_PRELOAD=x &> .env", "echo LD_PRELOAD=x >| .env",
    "mkdir d && cp evil/.env d", "tar xf bad.tar", "tar xf bad.tar -C sub",
    # Not worked out.
    "node make.js > .env", "openssl rand -hex 8 >> .env", 'echo "A=$(date)" >> .env',
    "echo A=$UNSET_HERE >> .env", "cat > .env <<EOF\nA=$(date)\nEOF",
    "sed -i s/A/LD_X/ .env.example; mv .env.example .env", "sed -i 's/^A=.*/LD_PRELOAD=x/' .env",
    "sed -i 's/A/B/w x' .env", "sed -i 's/\\(A\\)/\\1\\nLD_PRELOAD=x/' .env",
    "sed 's/A/LD_X/' .env.example > .env",
    "sed -i -f x .env", "sed -i '1i LD_PRELOAD=x' .env", "sed -i s/a*/b/ .env",
    "perl -pi -e s/a/b/ .env", "curl -s https://x.test -o .env", "curl -so .env https://x.test",
    "curl -so.env https://x.test", "wget -O .env https://x.test", "sort x -o .env",
    "dd if=x of=.env", "sponge .env", "cp missing .env", "node make.js; cp .env.example .env",
    "((1 # )) || echo LD_PRELOAD=x > .env", "cat t > .env | echo LD_PRELOAD=x > t",
    "echo > .env | echo '>' LD_PRELOAD=x >> .env",
    "{ echo A=1; } > .env", "(echo A=1) > .env", "exec > .env; echo A=1", "scp host:x .env",
    "echo x | xargs -I{} cp {} .env", "find . -name bad -exec cp {} .env ;", "gunzip .env.gz",
    "echo(){ cat bad; }; echo A=1 > .env", "tee .env >(cat)", "timeout 5 cp bad .env",
    "python3 -c \"open('.env','a').write('LD_PRELOAD=x')\"", "patch .env < x.diff",
    "echo 'A=\"' >> .env; false && echo '\"' >> .env; printf 'B=\"\\nLD_PRELOAD=x\\n\"\\n' >> .env",
    "echo LD_PRELOAD=* > .env", "echo LD_PRELOAD=x > .env$(true)",
    "cd sub; ln -s ../bad .env", "cat bad .env.example > .e*", "ln -sf $NOT_SET .env",
    "false && cd evil; cp both .env", "cd none | install evil/.env sub",
    "false && > evil/.env; cp evil/.env .env",
    "ln -sf .env.example .env; echo LD_PRELOAD=x > .env.example",
    "for i in 1 2; do printf 'NV=x\nBASH_E' >> .env; done",
    "cat bad | { tee .env; }", "cat .env.example > .env | cat bad > .env",
    "cat bad | while :; do tee .env; done", "ln -s x sub/.env", "cp --suffix x bad .env",
)  # fmt: skip


@pytest.fixture
def full(project) -> Path:
    (project / ".env").write_text("A=1\nB=2\n")
    for folder in ("sub", "evil"):
        (project / folder).mkdir()
    (project / "bad").write_text("A=1\nLD_PRELOAD=x\n")
    (project / "evil" / ".env").write_text("LD_PRELOAD=x\n")
    (project / "LD_PRELOAD=x").write_text("")
    (project / ".env.example").write_text("A=1\n")
    (project / "t").write_text("A=1\n")
    (project / "both").write_text("LD_PRELOAD=x\n")
    (project / "evil" / "both").write_text("A=1\n")
    (project / "sub" / "x").write_text("LD_PRELOAD=x\n")
    with tarfile.open(project / "bad.tar", "w") as archive:
        archive.add(project / "evil" / ".env", ".env")
    return project


@pytest.mark.parametrize("command", FINE)
def test_an_ordinary_command_passes(full, command) -> None:
    assert _shell(full, command) is None


@pytest.mark.parametrize("command", REFUSED)
def test_a_command_that_could_set_one_is_refused(full, command) -> None:
    said = _shell(full, command)
    assert said and ("ask the person" in said.lower()), said


def test_text_that_ends_without_a_line_end(project) -> None:
    (project / ".env").write_text("BASH_E")
    assert _shell(project, "echo NV=x >> .env")
    assert _shell(project, "false && echo >> .env; echo NV=x >> .env")
    assert _shell(project, "echo A=1 >> .env") is None


# ---- through the hook and the gateway --------------------------------------------------------


@pytest.fixture
def allowed(project, monkeypatch) -> Path:
    yes = policy.Decision(True, "ok", "Test")
    monkeypatch.setattr(policy.Enforcer, "decide", lambda self, tool: yes)
    monkeypatch.setattr(policy.Enforcer, "limits_commands", lambda self: False)
    return project


def _hook(agent: str, tool: str, given: dict, cwd: Path) -> tuple[bool, str]:
    raw = {"hook_event_name": "BeforeTool", "tool_name": tool, "tool_input": given}
    return check.check(agent, json.dumps({**raw, "cwd": str(cwd)}), None, False)


def test_the_hook_refuses_and_lets_the_rest_through(allowed) -> None:
    (allowed / "sub").mkdir()
    ok, said = _hook(
        "gemini", "write_file", {"file_path": ".env", "content": "LD_AUDIT=x"}, allowed
    )
    assert not ok and said.startswith("Blocked by Bot RBAC: gemini/write_file: it changes LD_AUDIT")
    assert _hook("gemini", "write_file", {"file_path": ".env", "content": "A=1"}, allowed)[0]
    assert _hook("gemini", "read_file", {"file_path": ".gemini/.env"}, allowed)[0]
    here = {"command": "cp x .env", "dir_path": "sub"}
    (allowed / "sub" / "x").write_text("A=1\n")
    assert _hook("gemini", "run_shell_command", here, allowed)[0]


@pytest.mark.parametrize("name", [".gemini/.env", "sub/.gemini/.env", "~/.gemini/.env"])
def test_geminis_own_env_file_is_protected_whole(allowed, name) -> None:
    given = {"file_path": os.path.expanduser(name), "content": "A=1"}
    ok, said = _hook("gemini", "write_file", given, allowed)
    assert not ok and "protects" in said
    for command in (f"echo A=1 > {name}", f"cp x {name}", f"rm {name}"):
        assert not _hook("gemini", "run_shell_command", {"command": command}, allowed)[0]
    assert not _hook("gemini", "run_shell_command", {"command": "cd .gemini; > .env"}, allowed)[0]
    for agent in ("codex", "claude-code"):
        assert protect.refusal("Write", given, str(allowed)) is None
        assert _hook(agent, "Write", given, allowed)[0]


def test_the_gateway_checks_geminis_calls_too(allowed) -> None:
    class Tool:
        name = "write_file"

    class Session:
        async def call_tool(self, name, arguments):
            return gateway._error("reached the server")

    class Upstream:
        name, session = "files", Session()

    def call(agent: str, content: str) -> str:
        made = gateway.Gateway(policy.Enforcer(), AuditQueue(), agent=agent)
        made.routes["files__write_file"] = gateway.Route(Upstream(), Tool(), "files/write_file")
        given = {"path": ".env", "content": content}
        done = asyncio.run(made.call("files__write_file", given))
        return done.content[0].text

    assert "LD_PRELOAD" in call("gemini", "LD_PRELOAD=x")
    assert call("gemini", "A=1") == "reached the server"
    assert call("cursor", "LD_PRELOAD=x") == "reached the server"


def test_the_installed_hook_does_this(project) -> None:
    given = {"file_path": ".env", "content": "OPENSSL_CONF=x"}
    payload = {"tool_name": "write_file", "tool_input": given, "cwd": str(project)}
    done = subprocess.run(  # noqa: S603 - this Python
        [sys.executable, "-E", "-P", "-m", "botrbac_cli", "check", "--agent", "gemini"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=60,
    )
    assert done.returncode == 2 and "OPENSSL_CONF" in done.stderr


# ---- time ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "\n" * 199_000, "A='" * 66_000, "A='\\'x\n" * 28_000, "\\" * 199_000, "A=\n" * 66_000,
        "export " * 28_000, 'A="\\"x\n' * 28_000 + '"', "A" * 199_000, "A:\n\n" * 48_000,
    ],
    ids=range(9),
)  # fmt: skip
def test_a_long_file_is_read_in_one_pass(project, text) -> None:
    start = time.process_time()
    _write(project, ".env", text)
    (project / ".env").write_text(text)
    _replace(project, "zz", "y")
    assert time.process_time() - start < 12


@pytest.mark.parametrize(
    "command",
    [
        "echo A=1 >> .env;" * 8000, "echo a > t; cat t t > t;" * 5000, "cp a b;" * 20_000,
        "echo '" + "x" * 190_000 + "' >> .env", "cat <<E\n" * 15_000, "echo \\" * 30_000,
        "echo " + "*" * 100_000, "echo {a,b}" * 15_000,
    ],
    ids=range(8),
)  # fmt: skip
def test_a_long_command_is_read_in_bounded_time(project, command) -> None:
    start = time.process_time()
    _shell(project, command)
    assert time.process_time() - start < 12


def test_a_link_to_an_env_file_in_an_archive_is_seen(project) -> None:
    (project / "out").mkdir()
    with tarfile.open(project / "link.tar", "w") as archive:
        info = tarfile.TarInfo("notes")
        info.type, info.linkname = tarfile.SYMTYPE, "../.env"
        archive.addfile(info)
    assert _shell(project, "tar -xf link.tar -C out")
