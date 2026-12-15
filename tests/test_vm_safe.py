"""Safe defaults for `botrbac vm run` (vmsafe): no host sockets, no host environment beyond
`-e`, and only the project folder."""

import shlex
import socket
import sys
from pathlib import Path

import pytest

from botrbac_cli import state
from botrbac_cli.main import main
from botrbac_cli.sandbox import vmsafe
from botrbac_cli.sandbox.vm import docker_args
from botrbac_cli.sandbox.vmsafe import UnsafeArgs, check_docker_args, folder_problems


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A home folder and a botrbac folder of the test's own."""
    home = tmp_path / "home"
    home.mkdir()
    botrbac = tmp_path / "botrbac"
    botrbac.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(botrbac))
    monkeypatch.delenv("BOTRBAC_SESSION", raising=False)
    state.set_home(None)
    rules = tmp_path / "rules"
    rules.mkdir()
    (rules / "r.txt").write_text("fs/read:**\n")
    return tmp_path


def line(tmp_path: Path, env_items=(), layers=None) -> list[str]:
    folder = tmp_path / "project"
    folder.mkdir(exist_ok=True)
    return docker_args(
        engine="docker",
        image="img",
        folder=folder,
        rules=tmp_path / "rules" / "r.txt",
        audit_dir=tmp_path / "audit",
        command=["bash"],
        network=True,
        tty=False,
        env=list(env_items),
        layers=layers,
    )


def run(tmp_path: Path, *extra: str, folder: Path | None = None) -> int:
    folder = folder or tmp_path / "project"
    folder.mkdir(parents=True, exist_ok=True)
    return main(
        ["vm", "run", "--dry-run", "--engine", "docker", "--folder", str(folder),
         "--rules", str(tmp_path / "rules" / "r.txt"), "--audit-dir", str(tmp_path / "audit"),
         *extra]
    )  # fmt: skip


# -- docker_args --------------------------------------------------------------------------------


def test_docker_args_share_no_host_socket_or_environment(env, monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1/ssh-agent.sock")
    monkeypatch.setenv("SECRET_TOKEN", "x")
    args = line(env, env_items=["ANTHROPIC_API_KEY"])
    text = " ".join(args)
    assert "SSH_AUTH_SOCK" not in text
    assert "docker.sock" not in text
    assert "SECRET_TOKEN" not in text
    # Every variable is one the line names itself or `-e` named.
    names = [args[i + 1].partition("=")[0] for i, a in enumerate(args) if a == "-e"]
    assert names == ["BOTRBAC_RULES", "BOTRBAC_HOST_UID", "BOTRBAC_HOST_GID", "ANTHROPIC_API_KEY"]
    for flag in ("--privileged", "--env-file", "--pid", "--ipc", "-v", "--volume"):
        assert flag not in args
    assert "host" not in [args[i + 1] for i, a in enumerate(args) if a == "--network"]
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "--mount"]
    assert len(mounts) == 3  # the folder, the rules, the audit folder: nothing else


def test_docker_args_refuse_the_ssh_agent(env):
    for item in ("SSH_AUTH_SOCK", "SSH_AUTH_SOCK=/tmp/agent.sock", "ssh_auth_sock"):
        with pytest.raises(UnsafeArgs, match="SSH agent"):
            line(env, env_items=[item])


@pytest.mark.parametrize(
    "options",
    [
        ["--privileged"],
        ["--network", "host"],
        ["--network=host"],
        ["--net", "host"],
        ["--pid", "host"],
        ["--ipc=host"],
        ["--userns", "host"],
        ["--env-file", ".env"],
        ["-v", "/var/run/docker.sock:/var/run/docker.sock"],
        ["--volume=/run/docker.sock:/s"],
        ["--mount", "type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock"],
        ["-e", "SSH_AUTH_SOCK"],
    ],
)
def test_check_docker_args_refuses_host_access(options):
    with pytest.raises(UnsafeArgs):
        check_docker_args(["docker", "run", "--rm", *options])


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_check_docker_args_refuses_any_socket_and_a_folder_holding_the_agent(tmp_path, monkeypatch):
    path = tmp_path / "s.sock"
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(path))
        with pytest.raises(UnsafeArgs, match="socket"):
            check_docker_args(["--mount", f"type=bind,src={path},dst=/s"])
        monkeypatch.setenv("SSH_AUTH_SOCK", str(path))
        with pytest.raises(UnsafeArgs):
            check_docker_args(["--mount", f"type=bind,src={tmp_path},dst=/s"])
    finally:
        server.close()


def test_check_docker_args_allows_the_usual_line(env):
    check_docker_args(line(env)[:-2])  # what docker_args itself checks
    check_docker_args(["--network", "none", "-e", "FOO=--privileged"])


def test_the_agents_command_is_not_read_as_options(env, capsys):
    assert run(env, "--", "echo", "--privileged", "--network", "host") == 0
    assert shlex.split(capsys.readouterr().out)[-4:] == [
        "echo",
        "--privileged",
        "--network",
        "host",
    ]


def test_vm_run_refuses_ssh_agent_and_warns_on_other_sockets(env, capsys):
    assert run(env, "-e", "SSH_AUTH_SOCK") == 2
    assert "SSH agent" in capsys.readouterr().err
    assert run(env, "-e", "DOCKER_HOST") == 0
    assert "Warning: -e DOCKER_HOST names a socket" in capsys.readouterr().err


# -- only the project folder --------------------------------------------------------------------


def test_refuses_the_home_folder_and_what_holds_it(env, capsys):
    home = env / "home"
    assert run(env, folder=home) == 2
    assert "home folder" in capsys.readouterr().err
    assert run(env, folder=env) == 2  # holds the home folder (and the rules)


def test_unsafe_folder_overrides_and_says_so(env, capsys):
    home = env / "home"
    assert run(env, "--unsafe-folder", folder=home) == 0
    assert "Sharing anyway (--unsafe-folder)" in capsys.readouterr().err


def test_refuses_botrbac_home_and_folders_in_it(env, capsys):
    assert run(env, folder=env / "botrbac") == 2
    assert "botrbac's folder" in capsys.readouterr().err
    assert run(env, folder=env / "botrbac" / "vm-audit-copy") == 2
    assert "inside botrbac's folder" in capsys.readouterr().err


def test_rules_and_audit_folders_are_refused_even_with_unsafe_folder(env, capsys):
    project = env / "project"
    project.mkdir()
    rules_dir = project / "rules"  # a rules folder inside the shared folder
    rules_dir.mkdir()
    (rules_dir / "r.txt").write_text("fs/read:**")
    hard, _soft, _warn = folder_problems(
        project, botrbac_home=env / "botrbac", rules_dirs=[rules_dir], home=env / "home"
    )
    assert hard
    code = main(
        ["vm", "run", "--dry-run", "--unsafe-folder", "--folder", str(project), "--rules",
         str(env / "rules" / "r.txt"), "--audit-dir", str(project / "audit")]
    )  # fmt: skip
    assert code == 2


def test_folders_are_compared_by_device_and_inode_too(env):
    # Another name for the same folder (as a disk that ignores case, or a bind mount, gives).
    alias = env / "Alias"
    alias.symlink_to(env / "botrbac", target_is_directory=True)
    hard, soft, _ = folder_problems(
        alias, botrbac_home=(env / "botrbac").resolve(), home=(env / "home").resolve()
    )
    assert soft and "botrbac's folder" in soft[0]
    inner = alias / "x"
    inner.mkdir()
    _hard, soft, _ = folder_problems(
        inner, botrbac_home=(env / "botrbac").resolve(), home=(env / "home").resolve()
    )
    assert soft and "inside botrbac's folder" in soft[0]
    alias_rules = env / "rules-alias"
    alias_rules.symlink_to(env / "rules", target_is_directory=True)
    hard, _soft, _ = folder_problems(
        env / "rules", botrbac_home=env / "botrbac", rules_dirs=[alias_rules], home=env / "home"
    )
    assert hard


def test_warns_on_agent_settings_but_runs(env, capsys):
    skills = env / "home" / ".claude" / "skills" / "mine"
    skills.mkdir(parents=True)
    assert run(env, folder=skills) == 0
    assert "overlaps" in capsys.readouterr().err
    config = env / "home" / ".config"
    config.mkdir()
    assert run(env, folder=config) == 0  # holds ~/.config/opencode, even before it exists
    err = capsys.readouterr().err
    assert ".config/opencode" in err
    assert run(env, folder=env / "home" / "code") == 0
    assert "overlaps" not in capsys.readouterr().err


def test_host_sockets_include_the_ssh_agent(monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1/agent.sock")
    assert Path("/run/user/1/agent.sock") in vmsafe.host_sockets()
    assert Path("/var/run/docker.sock") in vmsafe.host_sockets()
