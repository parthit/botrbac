"""How the sandbox's parts fit together: clone mode with rule layers, secrets with the safety
checks, the Lima backend's limits, and `vm why` waiting for the latest refusals."""

import sys

import pytest

from botrbac_cli import state
from botrbac_cli.main import main

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="the sandbox is Linux")


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "botrbac-home"
    path.mkdir()
    monkeypatch.setenv("BOTRBAC_HOME", str(path))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    monkeypatch.delenv("BOTRBAC_SESSION", raising=False)
    state.set_home(None)
    return path


@linux_only
def test_clone_copy_leaves_out_what_the_org_layer_hides(tmp_path, monkeypatch, home):
    src = tmp_path / "project"
    (src / "src").mkdir(parents=True)
    (src / "src" / "app.py").write_text("x = 1\n")
    (src / "private").mkdir()
    (src / "private" / "notes.txt").write_text("org says no\n")
    rules_dir, org_dir = tmp_path / "rules", tmp_path / "org"
    rules_dir.mkdir()
    org_dir.mkdir()
    (rules_dir / "r.txt").write_text("fs/write:**\n")
    (org_dir / "org.txt").write_text("fs/write:**\nfs/deny:private/**\n")
    monkeypatch.setenv("BOTRBAC_ORG_RULES", str(org_dir / "org.txt"))
    work = tmp_path / "work"
    state_dir, rules = str(tmp_path / "state"), str(rules_dir / "r.txt")
    code = main(["vm", "clone-prepare", "--src", str(src), "--work", str(work),
                 "--state", state_dir, "--rules", rules])  # fmt: skip
    assert code == 0
    assert (work / "src" / "app.py").read_text() == "x = 1\n"
    assert not (work / "private").exists()


@linux_only
def test_clone_copy_refuses_a_broken_org_layer(tmp_path, monkeypatch, home, capsys):
    src = tmp_path / "project"
    src.mkdir()
    (src / "a.txt").write_text("a\n")
    (tmp_path / "r.txt").write_text("fs/write:**\n")
    (tmp_path / "org.txt").write_text("FS/deny:oops\n")
    monkeypatch.setenv("BOTRBAC_ORG_RULES", str(tmp_path / "org.txt"))
    work, state_dir = str(tmp_path / "work"), str(tmp_path / "state")
    code = main(["vm", "clone-prepare", "--src", str(src), "--work", work,
                 "--state", state_dir, "--rules", str(tmp_path / "r.txt")])  # fmt: skip
    assert code == 1
    assert "layers could not be read" in capsys.readouterr().err
    assert not (tmp_path / "work" / "a.txt").exists()


def test_a_refused_line_removes_the_secret_file(tmp_path, monkeypatch, home, capsys):
    from botrbac_cli.sandbox import vmsafe

    def refuse(args):
        raise vmsafe.UnsafeArgs("refused for the test")

    monkeypatch.setenv("API_KEY", "sk-very-secret-value")
    monkeypatch.setattr("botrbac_cli.sandbox.vm._engine", lambda name: "docker")
    monkeypatch.setattr("botrbac_cli.sandbox.vm.vmsafe.check_docker_args", refuse)
    folder = tmp_path / "p"
    folder.mkdir()
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "r.txt").write_text("fs/read:**\nnet/allow:api.test\n")
    code = main(["vm", "run", "--folder", str(folder), "--rules", str(tmp_path / "r" / "r.txt"),
                 "--audit-dir", str(tmp_path / "a"), "--secret", "API_KEY=api.test",
                 "--", "env"])  # fmt: skip
    err = capsys.readouterr().err
    assert code == 2, err
    assert "Refused: refused for the test" in err
    secrets = home / "vm-secrets"
    assert secrets.is_dir(), err  # the run got as far as writing the secret
    assert not any(secrets.iterdir())


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--clone"], "--clone does not work with --backend lima"),
        (["--network", "rules"], "--backend lima has no network proxy"),
    ],
)
def test_lima_backend_refuses_what_it_cannot_do_yet(tmp_path, home, capsys, extra, message):
    folder = tmp_path / "p"
    folder.mkdir()
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "r.txt").write_text("fs/read:**\n")
    code = main(["vm", "run", "--folder", str(folder), "--rules", str(tmp_path / "r" / "r.txt"),
                 "--audit-dir", str(tmp_path / "a"), "--backend", "lima", "--dry-run",
                 *extra])  # fmt: skip
    assert code == 2
    assert message in capsys.readouterr().err


def test_vm_why_waits_for_a_refusal_still_being_written(tmp_path, monkeypatch, capsys):
    target = tmp_path / "denials"
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        target.write_text('# header\n23:00:00Z  ENOENT  lookup  ".env": hidden\n')

    monkeypatch.setattr("botrbac_cli.sandbox.vm.time.sleep", fake_sleep)
    assert main(["vm", "why", "--file", str(target)]) == 0
    assert slept and slept[0] >= 0.2
    assert ".env" in capsys.readouterr().out
