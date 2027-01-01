"""`botrbac vm run --backend lima` (prototype, untested on a real VM): the Lima config it
writes and the commands it runs, checked with --dry-run and a stand-in `limactl`."""

import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from botrbac_cli import child, state
from botrbac_cli.main import main
from botrbac_cli.sandbox import vmlima

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BOTRBAC_SESSION", raising=False)
    state.set_home(None)
    (tmp_path / "project").mkdir()
    (tmp_path / "rules").mkdir()
    (tmp_path / "rules" / "r.txt").write_text("fs/read:**\n")
    return tmp_path


def run(tmp_path, *extra):
    return main(
        ["vm", "run", "--backend", "lima", "--folder", str(tmp_path / "project"), "--rules",
         str(tmp_path / "rules" / "r.txt"), "--audit-dir", str(tmp_path / "audit"), *extra]
    )  # fmt: skip


def test_the_template_file_matches_the_code():
    assert (REPO / "vm" / "lima" / "botrbac.yaml").read_text() == vmlima.TEMPLATE


def test_render_mounts_only_what_it_lists(tmp_path):
    text = vmlima.render(
        tmp_path / "p", {"local": tmp_path / "r"}, tmp_path / "a", tmp_path / "src", "darwin"
    )
    assert "vmType: vz" in text and "mountType: virtiofs" in text
    mounts_line = next(line for line in text.splitlines() if line.startswith("mounts: "))
    mounts = json.loads(mounts_line[len("mounts: ") :])
    assert {m["mountPoint"]: m["writable"] for m in mounts} == {
        "/mnt/botrbac/raw": True,
        "/mnt/botrbac/audit": True,
        "/mnt/botrbac/src": False,
        "/mnt/botrbac/rules-local": False,
    }
    assert str(Path.home()) not in [m["location"] for m in mounts]
    assert "forwardAgent: false" in text
    assert vmlima.machine("linux") == ("qemu", "9p")


def test_dry_run_prints_the_config_and_the_commands(dirs, capsys, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    assert run(dirs, "--dry-run", "-e", "ANTHROPIC_API_KEY", "--", "claude") == 0
    captured = capsys.readouterr()
    assert "has not been tested" in captured.err
    lines = captured.out.splitlines()
    name = vmlima.vm_name((dirs / "project").resolve())
    commands = [shlex.split(line) for line in lines if line.startswith("limactl ")]
    assert commands[0][:3] == ["limactl", "create", "--tty=false"]
    assert commands[1] == ["limactl", "start", "--tty=false", name]
    assert "docker build" in commands[2][-1]
    agent = commands[3]
    assert agent[:5] == ["limactl", "shell", name, "--", "sudo"]
    assert "type=bind,src=/mnt/botrbac/raw,dst=/srv/raw" in agent
    assert "type=bind,src=/mnt/botrbac/rules-local,dst=/srv/rules,readonly" in agent
    assert agent[-2:] == ["botrbac-vm", "claude"]
    assert "sk-secret" not in captured.out  # not resolved for a dry run
    assert "vmType:" in captured.out


def test_dry_run_keeps_the_safe_defaults(dirs, capsys):
    assert run(dirs, "--dry-run", "-e", "SSH_AUTH_SOCK") == 2
    assert run(dirs, "--dry-run", "--org-rules", str(dirs / "rules" / "r.txt")) == 0
    assert "/mnt/botrbac/rules-org" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="a shell script stands in for limactl")
def test_runs_limactl_in_order(dirs, monkeypatch, capsys):
    bin_dir = dirs / "bin"
    bin_dir.mkdir()
    record = dirs / "calls.txt"
    fake = bin_dir / "limactl"
    fake.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {record}\nexit 0\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TOKEN", "t0")
    through, real = [], child.call
    monkeypatch.setattr(child, "call", lambda step: through.append(step) or real(step))
    assert run(dirs, "-e", "TOKEN", "--", "bash") == 0
    assert through[-1][-1] == "bash"  # Ctrl-C is the agent's, not ours (child.py)
    calls = record.read_text().splitlines()
    assert calls[0] == "list --quiet"
    assert calls[1].startswith("create --tty=false --name=botrbac-")
    assert calls[2].startswith("start --tty=false botrbac-")
    assert "TOKEN=t0" in calls[4]  # taken from here, not from the VM's environment
    config = Path(calls[1].split()[-1])
    assert "mountType" in config.read_text(encoding="utf-8")
    assert (dirs / "audit").is_dir()
