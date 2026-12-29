"""The sandbox filesystem's caches: remembered decisions, typed listings and mount options.

No timing here: these tests check what is remembered, under which key, and that a changed rules
file is never answered from an older decision.
"""

import errno
import itertools
import os
import stat
import sys
from pathlib import Path

import pytest

from botrbac_cli.sandbox import fsrules, policyfs
from botrbac_cli.sandbox.fsrules import WINDOWS_ALIAS, Access, FileRules, split, windows_alias
from botrbac_cli.sandbox.policyfs import Audit, PolicyOps, RulesFile

RULES = """
fs/write:src/**
fs/read:**
fs/deny:**/.env
fs/deny:secrets/**
"""


def errno_of(fn, *args) -> int:
    with pytest.raises(OSError) as info:
        fn(*args)
    return info.value.errno


# -- remembered decisions ----------------------------------------------------------------------


def test_decisions_are_remembered_per_path_and_method():
    r = FileRules.from_text(RULES)
    assert r.access("src/app.py") is Access.WRITE
    assert r.visible("src/app.py")
    assert r.denied("src/.env") is not None
    # One entry per (method, path parts); a string and its parts are the same key.
    assert r._memo[("access", ("src", "app.py"))] is Access.WRITE
    assert r._memo[("visible", ("src", "app.py"))] is True
    assert r._memo[("denied", ("src", ".env"))].text == "fs/deny:**/.env"
    before = dict(r._memo)
    assert r.access(("src", "app.py")) is Access.WRITE
    assert r.access("/src//app.py/") is Access.WRITE
    assert r._memo == before


def test_a_remembered_decision_is_not_worked_out_again(monkeypatch):
    r = FileRules.from_text(RULES)
    calls = []
    real = fsrules._match

    def counting(pattern, path):
        calls.append(path)
        return real(pattern, path)

    monkeypatch.setattr(fsrules, "_match", counting)
    assert r.visible("src/deep/file.py")
    assert calls
    calls.clear()
    assert r.visible("src/deep/file.py")
    assert r.access("src/deep/file.py") is Access.WRITE
    assert calls == []


def test_decisions_belong_to_one_set_of_rules():
    wide = FileRules.from_text("fs/write:**")
    narrow = FileRules.from_text("fs/read:src/**")
    assert wide.access("README.md") is Access.WRITE
    assert narrow.access("README.md") is Access.NONE
    assert not narrow.visible("README.md")
    assert wide.access("README.md") is Access.WRITE
    # Equal rules still keep separate memories; the memory is not part of equality or hash.
    again = FileRules.from_text("fs/write:**")
    assert again == wide and hash(again) == hash(wide)
    assert again._memo == {}


def test_the_memory_is_bounded(monkeypatch):
    monkeypatch.setattr(fsrules, "DECISION_CACHE_LIMIT", 5)
    r = FileRules.from_text(RULES)
    for i in range(20):
        assert r.access(f"src/f{i}.py") is Access.WRITE
        assert len(r._memo) <= 5
    assert r.access("secrets/x") is Access.NONE  # still right after the memory started again


def _denied_reference(rules: FileRules, parts: tuple[str, ...]):
    """`denied` as it was before it used the folder above's answer: the highest folder wins."""
    folded = tuple(fsrules._fold(p) for p in parts)
    for end in range(1, len(parts) + 1):
        if windows_alias(parts[end - 1]):
            return WINDOWS_ALIAS
        for rule in rules.rules:
            if rule.kind == "deny" and fsrules._match(rule.glob, folded[:end]):
                return rule
    return None


NAMES = ["src", "secrets", ".env", ".ENV", "a", "x~1", "app.py", "café"]


@pytest.mark.parametrize("warm_parents", [True, False])
def test_denied_agrees_whether_or_not_the_folder_above_was_asked(warm_parents):
    text = RULES + "fs/deny:a/b/**\nfs/deny:**/café\n"
    paths = [p for n in range(1, 4) for p in itertools.product([*NAMES, "b"], repeat=n)]
    reference = FileRules.from_text(text)
    r = FileRules.from_text(text)
    for parts in paths:
        if warm_parents:
            for end in range(1, len(parts)):
                r.denied(parts[:end])
        assert r.denied(parts) == _denied_reference(reference, parts), parts
        assert r.access(parts) == reference.access(parts)


def test_explain_names_the_highest_deny_rule():
    r = FileRules.from_text(RULES)
    assert r.explain("secrets/.env") == "hidden by fs/deny:secrets/**"
    assert r.explain("src/x~1/a") == f"hidden by {WINDOWS_ALIAS.text}"


# -- the filesystem: a changed rules file is never answered from memory --------------------------


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    if sys.platform != "linux":
        pytest.skip("the sandbox filesystem is Linux")
    root = tmp_path / "raw"
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "app.py").write_text("print('hi')\n")
    (root / "src" / "pkg" / "mod.py").write_text("x = 1\n")
    (root / "README.md").write_text("readme\n")
    (root / ".env").write_text("TOKEN=secret\n")
    return root


def _set_rules(path: Path, text: str, stamp: int, now: list[float]) -> None:
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(stamp, stamp))
    now[0] += 1.5  # past the once-a-second check


def test_narrowed_rules_apply_on_the_next_op_after_warm_caches(tmp_path, tree):
    rules_path = tmp_path / "rules.txt"
    rules_path.write_text("fs/write:**\nfs/deny:**/.env\n")
    now = [0.0]
    source = RulesFile(rules_path, clock=lambda: now[0])
    ops = PolicyOps(tree, source, Audit(tmp_path / "audit.jsonl"))

    def warm() -> None:
        for _ in range(2):
            assert sorted(ops.readdir("/")) == [".", "..", "README.md", "src"]
            assert sorted(ops.readdir("/src")) == [".", "..", "app.py", "pkg"]
            ops.getattr("/README.md")
            ops.getattr("/src/pkg/mod.py")
            ops.access("/README.md", os.W_OK)
            fh = ops.open("/README.md", os.O_RDONLY)
            ops.release("/README.md", fh)

    warm()
    version = source.version
    first = source.current()

    _set_rules(rules_path, "fs/read:src/**\n", 1, now)
    assert errno_of(ops.getattr, "/README.md") == errno.ENOENT
    assert source.version == version + 1 and source.current() is not first
    assert sorted(ops.readdir("/")) == [".", "..", "src"]
    assert errno_of(ops.open, "/README.md", os.O_RDONLY) == errno.ENOENT
    assert errno_of(ops.access, "/src/app.py", os.W_OK) == errno.EACCES
    assert ops.getattr("/src/app.py")["st_mode"] & 0o222 == 0  # read-only now
    fh = ops.open("/src/pkg/mod.py", os.O_RDONLY)
    ops.release("/src/pkg/mod.py", fh)

    _set_rules(rules_path, "fs/read:src/app.py\n", 2, now)
    assert errno_of(ops.getattr, "/src/pkg/mod.py") == errno.ENOENT
    assert errno_of(ops.readdir, "/src/pkg") == errno.ENOENT
    assert sorted(ops.readdir("/src")) == [".", "..", "app.py"]

    _set_rules(rules_path, "fs/nonsense\n", 3, now)  # unusable: everything hidden at once
    assert errno_of(ops.getattr, "/src/app.py") == errno.ENOENT
    assert ops.readdir("/") == [".", ".."]

    _set_rules(rules_path, "fs/write:**\nfs/deny:**/.env\n", 4, now)  # and back
    warm()


def test_no_rules_check_happens_between_reloads_without_a_new_rules_object(tmp_path, tree):
    rules_path = tmp_path / "rules.txt"
    rules_path.write_text("fs/read:**\n")
    now = [0.0]
    source = RulesFile(rules_path, clock=lambda: now[0])
    first = source.current()
    now[0] += 5  # checked again, file unchanged: the same rules object and its memory stay
    assert source.current() is first
    _set_rules(rules_path, "fs/read:src/**\n", 9, now)
    assert source.current() is not first


def test_a_name_looked_up_while_missing_can_still_be_created(tmp_path, tree):
    ops = PolicyOps(tree, lambda: FileRules.from_text(RULES), Audit(None))
    assert errno_of(ops.getattr, "/src/new.py") == errno.ENOENT
    fh = ops.create("/src/new.py", 0o644)
    ops.release("/src/new.py", fh)
    assert ops.getattr("/src/new.py")["st_size"] == 0
    assert "new.py" in ops.readdir("/src")


# -- typed listings and mount options ----------------------------------------------------------


def test_listing_gives_type_and_inode_of_visible_names_only(tree):
    (tree / "src" / "link").symlink_to("app.py")
    ops = PolicyOps(tree, lambda: FileRules.from_text(RULES), Audit(None))
    listing = {name: (kind, ino) for name, kind, ino in ops.listing("/")}
    assert set(listing) == {"README.md", "src"}
    assert listing["README.md"] == (stat.S_IFREG, (tree / "README.md").stat().st_ino)
    assert listing["src"] == (stat.S_IFDIR, (tree / "src").stat().st_ino)
    kinds = {name: kind for name, kind, _ in ops.listing("/src")}
    assert kinds == {"app.py": stat.S_IFREG, "pkg": stat.S_IFDIR, "link": stat.S_IFLNK}
    # The type a listing gives is the one a lookup gives.
    for name, kind, ino in ops.listing("/src"):
        attrs = ops.getattr(f"/src/{name}")
        assert stat.S_IFMT(attrs["st_mode"]) == kind and attrs["st_ino"] == ino
    typed = policyfs._typed_readdir(ops, "/src")
    assert typed[:2] == [".", ".."]
    assert sorted(name for name, _, _ in typed[2:]) == sorted(ops.readdir("/src")[2:])


def test_mount_options_keep_the_kernel_cache_short():
    opts = policyfs.MOUNT_OPTIONS
    for key in ("attr_timeout", "entry_timeout", "negative_timeout"):
        assert 0 < opts[key] <= 1.0
    # Page-cache options would let reads skip the check on files opened before a narrowing.
    assert not {"kernel_cache", "auto_cache", "writeback_cache"} & set(opts)
    assert opts["use_ino"] is True and opts["allow_other"] is True


def test_split_is_the_cache_key():
    assert split("/a//b/./c/") == ("a", "b", "c")
