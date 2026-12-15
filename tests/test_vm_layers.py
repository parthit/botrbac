"""Layers of file rules for the sandbox (fslayers): org rules that local ones cannot widen,
the signed role's fs/ rules as a layer, and `botrbac vm run`/`explain` with them."""

import errno
import os
import shlex
import sys

import pytest

from botrbac_cli import state
from botrbac_cli.main import main
from botrbac_cli.sandbox import fslayers
from botrbac_cli.sandbox.fslayers import LayeredRulesFile, LayerSource, combine, parse_role_file
from botrbac_cli.sandbox.fsrules import Access, FileRules, RuleError
from botrbac_cli.sandbox.policyfs import Audit, PolicyOps
from tests.terminal_helpers import cache_policy

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="the sandbox filesystem is Linux")

LOCAL = """
fs/write:**
fs/deny:**/.private
"""
ORG = """
fs/write:src/**
fs/read:docs/**
fs/read:README.md
fs/deny:src/secrets/**
"""


def layered(org: str = ORG, local: str = LOCAL) -> fslayers.LayeredRules:
    return combine([("org", FileRules.from_text(org)), ("local", FileRules.from_text(local))])


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "botrbac-home"
    path.mkdir()
    monkeypatch.setenv("BOTRBAC_HOME", str(path))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    monkeypatch.delenv("BOTRBAC_SESSION", raising=False)
    state.set_home(None)
    return path


# -- how layers combine ----------------------------------------------------------------------


def test_org_is_a_ceiling_local_cannot_widen():
    r = layered()
    assert r.access("src/app.py") is Access.WRITE
    assert r.access("docs/guide.md") is Access.READ  # local says write; org says read
    assert r.access("README.md") is Access.READ
    assert r.access("Makefile") is Access.NONE  # local allows it; org does not list it
    assert not r.visible("Makefile")


def test_local_can_narrow_the_org_layer():
    r = layered(local="fs/read:**\nfs/deny:docs/**")
    assert r.access("src/app.py") is Access.READ
    assert r.access("docs/guide.md") is Access.NONE
    assert not r.visible("docs")


def test_a_deny_in_any_layer_wins():
    r = layered()
    assert r.access("src/secrets/key.pem") is Access.NONE  # org deny under org write
    assert r.access("src/.private") is Access.NONE  # local deny under org write
    assert r.denied("src/.private") is not None
    assert "fs/deny:**/.private (local rules)" in r.explain("src/.private")
    # A built-in rule belongs to no layer.
    assert r.explain("src/.env") == "hidden by the built-in rule for secrets (**/.env)"
    assert "fs/deny:src/secrets/** (org rules)" in r.explain("src/secrets/key.pem")


def test_org_deny_only_needs_an_explicit_ceiling():
    # An org that only wants to forbid a few paths writes fs/write:** and its denies.
    r = layered(org="fs/write:**\nfs/deny:**/*.pem", local="fs/read:**\nfs/write:src/**")
    assert r.access("src/a.py") is Access.WRITE
    assert r.access("README.md") is Access.READ
    assert r.access("src/k.pem") is Access.NONE


def test_an_absent_layer_does_not_restrict():
    local = FileRules.from_text(LOCAL)
    r = combine([("local", local)])
    for path in ("src/app.py", "a/b", ".env", "x/.env"):
        assert r.access(path) is local.access(path)
        assert r.visible(path) is local.visible(path)


def test_no_layers_hides_everything():
    r = combine([])
    assert r.access("a") is Access.NONE
    assert not r.visible("a")


def test_listing_never_shows_more_than_one_layer_would():
    r = combine(
        [
            ("org", FileRules.from_text("fs/read:a/x/**")),
            ("local", FileRules.from_text("fs/read:a/y/**")),
        ]
    )
    assert r.visible("a")  # each layer lists it
    assert not r.visible("a/x")  # local would not show it
    assert not r.visible("a/y")  # org would not show it
    assert r.access("a/x/f") is Access.NONE


def test_explain_names_the_deciding_layer():
    r = layered()
    assert r.explain("docs/guide.md") == "read by fs/read:docs/** (org rules); local allows write"
    assert r.explain("src/app.py").endswith("(org rules)")
    assert r.explain("Makefile") == "hidden: no fs/read or fs/write rule in the org rules matches"


def test_windows_alias_names_are_hidden_in_layers_too():
    r = layered()
    assert r.access("src/app.py.") is Access.NONE


# -- reading the layers, live -----------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_each_layer_reloads_and_a_broken_one_fails_closed(tmp_path):
    org, local = tmp_path / "org.txt", tmp_path / "local.txt"
    org.write_text("fs/read:**")
    local.write_text("fs/write:**")
    clock = Clock()
    files = LayeredRulesFile([LayerSource(org, "org", clock=clock), LayerSource(local, "local")])
    assert files.current().access("a") is Access.READ
    first = files.current()
    assert files.current() is first  # unchanged files: the same object (caches stay valid)

    org.write_text("fs/read:**\nfs/deny:a")
    os.utime(org, ns=(1, 1))
    clock.now += 2
    assert files.current().access("a") is Access.NONE
    assert files.current().access("b") is Access.READ

    org.write_text("FS/read:**")  # a typo: the org layer hides everything
    clock.now += 2
    assert files.current().access("b") is Access.NONE
    assert files.error

    org.unlink()  # gone: still hides everything, never "absent"
    clock.now += 2
    assert files.current().access("b") is Access.NONE


def test_sources_put_org_first_and_local_last(tmp_path):
    for name in ("o", "r", "l"):
        (tmp_path / name).write_text("")
    files = fslayers.sources(tmp_path / "l", org=tmp_path / "o", role=tmp_path / "r")
    assert [s.name for s in files.sources] == ["org", "role", "local"]


@linux_only
def test_policyfs_enforces_the_combined_layers(tmp_path):
    tree = tmp_path / "tree"
    (tree / "src").mkdir(parents=True)
    (tree / "src" / "app.py").write_text("x")
    (tree / "Makefile").write_text("all:")
    (tree / "docs").mkdir()
    (tree / "docs" / "g.md").write_text("g")
    ops = PolicyOps(tree, layered, Audit(tmp_path / "audit.jsonl"))

    def errno_of(fn, *args):
        with pytest.raises(OSError) as info:
            fn(*args)
        return info.value.errno

    assert errno_of(ops.getattr, "/Makefile") == errno.ENOENT
    assert "Makefile" not in ops.readdir("/")
    assert errno_of(ops.open, "/docs/g.md", os.O_WRONLY) == errno.EACCES
    ops.release("/src/app.py", ops.open("/src/app.py", os.O_RDWR))
    rows = (tmp_path / "audit.jsonl").read_text()
    assert "org rules" in rows


# -- the role layer ---------------------------------------------------------------------------


def test_role_file_sections():
    text = "# note\n[role] Dev\nfs/read:*\n[role] Tools only\n[role] narrow\nfs/deny:.env\n"
    layers = parse_role_file(text)
    assert [name for name, _r in layers] == ["role 'Dev'", "role 'narrow'"]  # no rules: absent
    with pytest.raises(RuleError):
        parse_role_file("fs/read:*\n")  # outside any section
    with pytest.raises(RuleError):
        parse_role_file("[role] Dev\n!unusable: offline\n")


def test_only_patterns_with_a_colon_are_file_rules():
    patterns = ["fs/read_file", "fs/*", "github/*", "cmd/git", "fs/read:*", "FS/deny:x", 3]
    assert fslayers.file_rules_of(patterns) == ["fs/read:*", "FS/deny:x"]


def test_role_layers_from_the_cached_policy(home):
    cache_policy(
        ["fs/read:*", "fs/deny:.env", "github/*"],
        name="Dev",
        roles=[{"id": "rv", "name": "Reviewer", "patterns": ["fs/read:*.md"]}],
    )
    assert fslayers.role_layers() == [("Dev", ["fs/read:*", "fs/deny:.env"])]
    layers = fslayers.role_layers("reviewer")
    assert layers[-1] == ("Reviewer", ["fs/read:*.md"])
    rules = combine([(n, FileRules.parse(lines, strict=True)) for n, lines in layers])
    assert rules.access("a.md") is Access.READ
    assert rules.access("a.py") is Access.NONE
    assert rules.access(".env") is Access.NONE
    with pytest.raises(fslayers.LayerError):
        fslayers.role_layers("nope")


def test_role_without_file_rules_does_not_restrict(home):
    cache_policy(["*"], name="Full access")
    text = fslayers.role_file_text()
    assert "[role] Full access" in text
    assert parse_role_file(text) == []


def test_unusable_policy_gives_a_role_file_that_hides_everything(home):
    text = fslayers.role_file_text()  # not logged in
    assert "!unusable" in text
    with pytest.raises(RuleError):
        parse_role_file(text)
    with pytest.raises(fslayers.LayerError):
        fslayers.role_layers()


def test_role_file_writer_rewrites_on_change(home, tmp_path):
    cache_policy(["fs/read:*"], name="Dev")
    path = tmp_path / "role" / "role.txt"
    path.parent.mkdir()
    writer = fslayers.RoleFileWriter(path, None)
    assert writer.write_once()
    assert not writer.write_once()
    cache_policy(["fs/read:docs"], name="Dev")
    assert writer.write_once()
    assert parse_role_file(path.read_text())[0][1].access("docs") is Access.READ


# -- the CLI ------------------------------------------------------------------------------------


def _dirs(tmp_path):
    folder = tmp_path / "project"
    folder.mkdir()
    rules_dir = tmp_path / "rules"
    rules_dir.mkdir()
    (rules_dir / "r.txt").write_text(LOCAL)
    org_dir = tmp_path / "org"
    org_dir.mkdir()
    (org_dir / "org.txt").write_text(ORG)
    return folder, rules_dir / "r.txt", org_dir / "org.txt"


def _run(tmp_path, *extra):
    """`vm run --dry-run` on the folders `_dirs` made."""
    return main(
        ["vm", "run", "--dry-run", "--engine", "docker", "--folder", str(tmp_path / "project"),
         "--rules", str(tmp_path / "rules" / "r.txt"), "--audit-dir", str(tmp_path / "audit"),
         *extra, "--", "bash"]
    )  # fmt: skip


def test_vm_run_shares_the_org_layer_read_only(home, tmp_path, capsys):
    _folder, _rules, org = _dirs(tmp_path)
    assert _run(tmp_path, "--org-rules", str(org)) == 0
    captured = capsys.readouterr()
    line = shlex.split(captured.out)
    assert f"type=bind,src={org.parent},dst=/srv/rules-org,readonly" in line
    assert "BOTRBAC_ORG_RULES=/srv/rules-org/org.txt" in line
    assert "local rules cannot widen" in captured.err


def test_vm_run_finds_the_org_file_in_botrbac_home(home, tmp_path, capsys):
    _dirs(tmp_path)
    (home / "vm-rules").mkdir()
    (home / "vm-rules" / "org.txt").write_text("fs/read:**")
    assert _run(tmp_path) == 0
    assert "BOTRBAC_ORG_RULES=/srv/rules-org/org.txt" in shlex.split(capsys.readouterr().out)


def test_vm_run_without_org_rules_is_unchanged(home, tmp_path, capsys):
    _dirs(tmp_path)
    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert "rules-org" not in out and "BOTRBAC_ROLE_RULES" not in out


def test_vm_run_refuses_bad_or_misplaced_org_rules(home, tmp_path, capsys):
    folder, _rules, org = _dirs(tmp_path)
    org.write_text("fs/read:/etc")
    assert _run(tmp_path, "--org-rules", str(org)) == 2
    assert "org rules" in capsys.readouterr().err
    inside = folder / "org.txt"
    inside.write_text("fs/read:**")
    assert _run(tmp_path, "--org-rules", str(inside)) == 2
    assert "outside the shared folder" in capsys.readouterr().err
    in_home = home / "org.txt"
    in_home.write_text("fs/read:**")
    assert _run(tmp_path, "--org-rules", str(in_home)) == 2
    assert "folder of their own" in capsys.readouterr().err


def test_vm_run_role_layer(home, tmp_path, capsys):
    _dirs(tmp_path)
    assert _run(tmp_path, "--role", "reviewer") == 2  # not logged in: refuse, never ignore
    assert "Cannot use the role's file rules" in capsys.readouterr().err
    cache_policy(["fs/read:*"], name="Dev", roles=[{"id": "rv", "name": "Reviewer",
                                                     "patterns": ["fs/read:*.md"]}])  # fmt: skip
    assert _run(tmp_path, "--role", "reviewer") == 0
    captured = capsys.readouterr()
    line = shlex.split(captured.out)
    assert "BOTRBAC_ROLE_RULES=/srv/rules-role/role.txt" in line
    assert any(a.endswith("dst=/srv/rules-role,readonly") for a in line)
    assert "File rules from role 'Dev', 'Reviewer'" in captured.err


def test_vm_explain_with_layers(home, tmp_path, capsys):
    _folder, rules, org = _dirs(tmp_path)
    code = main(
        ["vm", "explain", "--rules", str(rules), "--org-rules", str(org),
         "docs/a.md", "Makefile", "src/.private"]
    )  # fmt: skip
    assert code == 0
    out = capsys.readouterr().out
    assert "docs/a.md: read by fs/read:docs/** (org rules); local allows write" in out
    assert "Makefile: hidden: no fs/read or fs/write rule in the org rules matches" in out
    assert "src/.private: hidden by fs/deny:**/.private (local rules)" in out
