"""What a handoff of code may hold, and what git makes of it: real repositories, and bundles
written by hand the way an enemy would."""

import base64
import dataclasses
import hashlib
import json
import os
import subprocess
import zlib
from pathlib import Path

import pytest

from botrbac_cli.handoffs import bundle as bundles
from botrbac_cli.handoffs import paths, worktree
from botrbac_cli.handoffs.bundle import BadBundle, Bundle, Untracked, dump, load, read_patch
from botrbac_cli.handoffs.worktree import Changed, GitError, MissingBase, Repo, Scratch
from botrbac_cli.secretfiles import RUNS_LATER_GLOBS, SECRET_GLOBS

ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Sam", "GIT_AUTHOR_EMAIL": "sam@example.com",
    "GIT_COMMITTER_NAME": "Sam", "GIT_COMMITTER_EMAIL": "sam@example.com",
    # `git commit` starts maintenance in the background, whose lock file could come or go
    # between two looks at the folder.
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
}  # fmt: skip


def run(folder: Path, *args: str) -> str:
    done = subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        cwd=folder,
        env=ENV,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def snapshot(folder: Path) -> dict[str, tuple[int, str]]:
    """Every file under a folder, `.git` too: mode and hash."""
    out = {}
    for path in sorted(folder.rglob("*")):
        if path.is_symlink():
            out[str(path.relative_to(folder))] = (0, os.readlink(path))
        elif path.is_file():
            data = hashlib.sha256(path.read_bytes()).hexdigest()
            out[str(path.relative_to(folder))] = (path.stat().st_mode, data)
    return out


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    (tmp_path / "home").mkdir()


@pytest.fixture
def project(tmp_path) -> Path:
    top = tmp_path / "ann" / "project"
    top.mkdir(parents=True)
    run(top, "init", "-q", "-b", "main")
    (top / "src").mkdir()
    (top / "src" / "add.py").write_text("def add(a, b):\n    return a - b\n")
    (top / "src" / "old.py").write_text("gone = 1\n")
    (top / "logo.bin").write_bytes(bytes(range(256)) * 40)
    (top / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (top / "latin.txt").write_bytes(b"caf\xe9\n")
    (top / ".gitignore").write_text("ignored/\n")
    run(top, "add", "-A")
    run(top, "commit", "-qm", "start")
    return top


@pytest.fixture
def other(project, tmp_path) -> Path:
    """The same project on another computer."""
    (tmp_path / "ben").mkdir()
    run(tmp_path, "clone", "-q", str(project), str(tmp_path / "ben" / "project"))
    return tmp_path / "ben" / "project"


ADDED = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n"


def half_finished(project: Path) -> None:
    (project / "src" / "add.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n"
    )
    (project / "src" / "old.py").unlink()
    (project / "logo.bin").write_bytes(bytes(range(256)) * 40 + b"more")
    (project / "run.sh").chmod(0o755)
    (project / "latin.txt").write_bytes(b"caf\xe9 au lait\n")
    (project / "src" / "new file.py").write_text("x = 1\n")
    run(project, "add", "src/new file.py")
    (project / "notes.txt").write_text("todo\n")


def pack(project: Path, untracked: tuple[str, ...] = ("notes.txt",)) -> Bundle:
    repo = Repo.at(project)
    base, _ = repo.base()
    with Scratch(repo) as scratch:
        tracked = scratch.now()
        new = tuple(Untracked(p, "100644", (project / p).read_bytes()) for p in untracked)
        return Bundle(base, scratch.now(untracked), scratch.patch(base, tracked), new)


def give_back(repo: Repo, sent: Bundle, folder: Path) -> Bundle:
    with Scratch(repo) as scratch:
        scratch.tree_of(sent)
        tree, _ = scratch.folder(folder, sent.tree)
        patch = scratch.patch(sent.tree, tree)
    names = tuple(c.path for c in read_patch(patch))
    return Bundle(sent.base, tree, patch, over=sent.tree, claimed=names)


# ---- there and back ----------------------------------------------------------------------------


def test_half_finished_work_goes_over_and_comes_back(project, other, tmp_path):
    half_finished(project)
    before, there = snapshot(project), snapshot(other)
    sent = load(dump(pack(project)))
    assert {c.path: c.what for c in sent.changes()} == {
        "src/add.py": "changed", "src/old.py": "removed", "logo.bin": "changed",
        "run.sh": "changed", "latin.txt": "changed", "src/new file.py": "added",
        "notes.txt": "added",
    }  # fmt: skip
    ben = Repo.at(other)
    place = worktree.place_for(ben, "abc123")
    assert place == other.parent / "project-handoff-abc123"
    worktree.add_worktree(ben, sent, place, "handoff/abc123")
    files = {k: v for k, v in snapshot(place).items() if k != ".git"}
    mine = {k: v for k, v in before.items() if not k.startswith(".git/")}
    assert {k: v[1] for k, v in files.items()} == {k: v[1] for k, v in mine.items()}
    assert os.access(place / "run.sh", os.X_OK) and not os.access(place / "notes.txt", os.X_OK)
    # Ben's own folder is untouched, and git there sees the unfinished work.
    assert {k: v for k, v in snapshot(other).items() if not k.startswith(".git/")} == {
        k: v for k, v in there.items() if not k.startswith(".git/")
    }
    assert run(other, "status", "--porcelain") == ""
    assert "src/add.py" in run(place, "status", "--porcelain")

    (place / "src" / "add.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
    )
    (place / "tests").mkdir()
    (place / "tests" / "test_add.py").write_text("assert True\n")
    (place / "ignored").mkdir()
    (place / "ignored" / "x").write_text("no\n")
    (place / "notes.txt").unlink()
    run(place, "add", "src")
    run(place, "commit", "-qm", "done")  # committed or not makes no difference
    back = load(dump(give_back(ben, sent, place)), back=True)
    assert set(back.claimed) == {"src/add.py", "tests/test_add.py", "notes.txt"}

    assert snapshot(project) == before  # not one byte, index and refs included
    ann = Repo.at(project)
    done = ["notes.txt", "src/add.py", "tests/test_add.py"]
    assert worktree.put_in_place(ann, sent, back) == done
    after = snapshot(project)
    changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
    assert changed == set(done)
    assert list((tmp_path / "tmp").iterdir()) == []
    assert not [p for p in (tmp_path / "home").iterdir() if "undo" in p.name]


def test_the_base_is_a_commit_the_other_side_can_have(project, other):
    (other / "src" / "add.py").write_text("one\n")
    run(other, "commit", "-qam", "only here")
    (other / "src" / "add.py").write_text("two\n")
    run(other, "commit", "-qam", "only here too")
    repo = Repo.at(other)
    assert repo.base() == (run(project, "rev-parse", "HEAD"), 2)
    assert [c.path for c in pack(other, ()).changes()] == ["src/add.py"]
    assert Repo.at(project).base()[1] == 0  # no remote: its own HEAD


def test_a_commit_that_is_not_there_stops_it(project, other, tmp_path):
    (project / "src" / "add.py").write_text("later\n")
    run(project, "commit", "-qam", "later")
    half = pack(project, ())
    ben = Repo.at(other)
    before = snapshot(other)
    with pytest.raises(MissingBase, match=half.base[:12]):
        worktree.add_worktree(ben, half, tmp_path / "ben" / "w", "handoff/x")
    assert snapshot(other) == before and not (tmp_path / "ben" / "w").exists()


def test_nothing_of_the_repository_runs(project, other, tmp_path):
    mark = tmp_path / "ran"
    for top in (project, other):
        evil = f"touch {mark}; cat"
        for key, value in {
            "filter.x.clean": evil, "filter.x.smudge": evil, "filter.x.process": evil,
            "diff.x.command": evil, "diff.x.textconv": evil, "core.fsmonitor": evil,
            "diff.external": evil, "core.pager": evil, "alias.apply": f"!{evil}",
            "alias.diff": f"!{evil}", "core.hooksPath": str(tmp_path / "hooks"),
        }.items():  # fmt: skip
            run(top, "config", key, value)
        (top / ".git" / "info" / "attributes").write_text("* filter=x diff=x\n")
        (top / ".gitattributes").write_text("* filter=x diff=x\n")
        for folder in (top / ".git" / "hooks", tmp_path / "hooks"):
            folder.mkdir(exist_ok=True)
            for hook in ("post-checkout", "post-index-change", "reference-transaction",
                         "pre-commit", "applypatch-msg"):  # fmt: skip
                (folder / hook).write_text(f"#!/bin/sh\ntouch {mark}\n")
                (folder / hook).chmod(0o755)
    (project / "src" / "add.py").write_text("a\r\nb\n")
    mark.unlink(missing_ok=True)
    sent = load(dump(pack(project, ())))
    ben = Repo.at(other)
    place = worktree.place_for(ben, "h1")
    worktree.add_worktree(ben, sent, place, "handoff/h1")
    assert (place / "src" / "add.py").read_bytes() == b"a\r\nb\n"
    (place / "src" / "add.py").write_text("c\n")
    back = load(dump(give_back(ben, sent, place)), back=True)
    worktree.put_in_place(Repo.at(project), sent, back)
    worktree.remove_worktree(ben, place, "handoff/h1")
    assert (project / "src" / "add.py").read_text() == "c\n"
    assert not mark.exists() and not place.exists()


# ---- names -------------------------------------------------------------------------------------

ZWNJ, FULLWIDTH_G = "\u200c", "\uff27"
NEVER = [
    "/etc/passwd", "../x", "a/../../x", "a/./b", "a//b", "", "a/", "..", "a\x00b", "a\nb", "a\rb",
    "a\x1b[2Jb", "a\x7f", "a\u202eb", "a\\b", "..\\x", "C:/x", "C:x", "CON", "con.txt", "a/NUL",
    "aux.py", "COM1", "lpt9.log", "COM\u00b9", "CONIN$", "a.", "a ", "a./b", "a::$DATA",
    "x:stream", "GIT~1", "git~1/config", "a/GIT~2/hooks/x", "NOTES~1.TXT", ".git", ".git/config",
    ".GIT/hooks/pre-commit", ".Git/x", "sub/.git/config", ".git./x", ".git /x", f".g{ZWNJ}it/x",
    f".{FULLWIDTH_G}IT/config", ".gitmodules", ".GITMODULES", "sub/.gitmodules", "a|b", "a?b",
    "a*b", 'a"b', "a<b", "x" * 2000, "a/" * 150 + "b", "\udcff",
]  # fmt: skip
ONLY_IF_ALLOWED = [
    ".gitattributes", "docs/.GitAttributes", ".claude/settings.json", ".mcp.json", ".codex/x.md",
    ".gemini/settings.json", ".cursor/rules/a.mdc", ".cursorrules", "CLAUDE.md", "sub/agents.md",
    "GEMINI.md", ".github/workflows/ci.yml", ".github/actions/a/action.yml", ".GITHUB/x.yml",
    ".gitlab-ci.yml", ".circleci/config.yml", "Jenkinsfile", ".travis.yml", "azure-pipelines.yml",
    ".husky/pre-commit", ".githooks/pre-push", ".vscode/tasks.json", ".envrc",
    ".pre-commit-config.yaml", ".devcontainer/devcontainer.json",
    "lefthook.yaml", "lefthook.toml", "lefthook-local.yaml", ".lefthook-local.json",
    ".devcontainer.json", ".mise/config.toml", "mise.local.toml", "sub/.MISE.dev.toml",
    ".config/mise/config.toml", "AGENT.md", "opencode.json", "opencode.jsonc",
    ".opencode/plugin/x.js", ".kiro/settings/mcp.json", ".roo/mcp.json", "a/b/.Roo/rules/x.md",
    ".zed/settings.json", ".gitea/workflows/a.yml", ".forgejo/workflows/a.yml", ".cirrus.yml",
    ".gitlab-ci.yaml", "x.code-workspace", ".nvim.lua", ".exrc", ".dir-locals.el",
    ".aider.conf.yml",
    ".junie/guidelines.md", "deep/down/Qwen.md", ".lintstagedrc.json", ".overcommit.yml",
]  # fmt: skip


@pytest.mark.parametrize("path", NEVER)
def test_a_name_that_is_never_let_through(path):
    assert paths.never(path) and paths.refused(path, allowed=[path], secrets=[path])


@pytest.mark.parametrize("path", ONLY_IF_ALLOWED)
def test_a_file_that_runs_needs_its_exact_name_allowed(path):
    assert paths.refused(path)
    assert paths.refused(path, allowed=[path.upper() + "x", "*", "**/*"])
    assert paths.refused(path, secrets=[path])
    assert paths.refused(path, allowed=[path]) is None


@pytest.mark.parametrize("path", [".env", "a/.ENV.local", "id_rsa", "k/server.pem", ".aws/config"])
def test_a_file_of_secrets_needs_its_exact_name_allowed(path):
    assert "secrets" in paths.refused(path, allowed=[path])
    assert paths.refused(path, secrets=[path]) is None


def test_the_shared_lists_are_all_refused():
    for glob in (*RUNS_LATER_GLOBS, *SECRET_GLOBS):
        path = glob.replace("**/", "sub/").replace("**", "x").replace("*", "x")
        assert paths.refused(path), path


@pytest.mark.parametrize(
    "path", ["src/a.py", "a b/c-d_e.txt", "\u00e9t\u00e9.md", ".gitignore", ".env.example",
             "config/con_figure.py", "a..b", "...x", "git/x", "console.py", "\u65e5\u672c.txt",
             "misc.toml", "agent.py", "docs/agents.txt", "rules.md", "lefthook/readme.md"]
)  # fmt: skip
def test_ordinary_names_are_fine(path):
    assert paths.refused(path) is None


def test_two_names_for_one_file():
    assert paths.twice(["a.py", "A.py", "b"]) == ["A.py"]
    assert paths.twice(["\u00e9", "e\u0301"]) == ["e\u0301"]


# ---- patches written by hand -------------------------------------------------------------------


def text_patch(path: str, body: str = "+x\n", mode: str = "100644") -> bytes:
    lines = body.count("\n")
    return (
        f"diff --git a/{path} b/{path}\nnew file mode {mode}\nindex 0000000..1111111\n"
        f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{lines} @@\n{body}"
    ).encode()


def packed(kind: str, said: int, data: bytes) -> bytes:
    raw, out = zlib.compress(data), []
    for at in range(0, len(raw), 52):
        part = raw[at : at + 52]
        n = len(part)
        padded = part + b"\0" * (-n % 4)
        letter = chr(64 + n) if n <= 26 else chr(70 + n)
        out.append(letter.encode() + base64.b85encode(padded))
    return f"{kind} {said}\n".encode() + b"\n".join(out) + b"\n\n"


def binary_patch(path: str, first: bytes, second: bytes) -> bytes:
    return (
        (
            f"diff --git a/{path} b/{path}\nindex {'1' * 40}..{'2' * 40} 100644\nGIT binary patch\n"
        ).encode()
        + first
        + second
    )


def number(value: int) -> bytes:
    out = bytearray()
    while value > 127:
        out.append(value & 127 | 128)
        value >>= 7
    return bytes([*out, value])


SMALL = packed("literal", 1, b"x")
BAD_PATCHES = {
    "a link": text_patch("a", mode="120000"),
    "a submodule": text_patch("a", mode="160000"),
    "a mode of its own": text_patch("a", mode="104755"),
    "a change to a link": b"diff --git a/a b/a\nindex 1111111..2222222 120000\n--- a/a\n+++ b/a\n"
    b"@@ -1 +1 @@\n-x\n+y\n",
    "a file made a link": b"diff --git a/a b/a\nold mode 100644\nnew mode 120000\n",
    "a rename": b"diff --git a/a b/b\nsimilarity index 100%\nrename from a\nrename to b\n",
    "a copy": b"diff --git a/a b/a\nsimilarity index 100%\ncopy from a\ncopy to b\n",
    "two names": b"diff --git a/a b/a\nindex 1111111..2222222 100644\n--- a/a\n+++ b/.git/config\n"
    b"@@ -1 +1 @@\n-x\n+y\n",
    "a name in quotes": b'diff --git "a/a\\n" "b/a\\n"\nnew file mode 100644\n',
    "text before it": b"From: someone\n" + text_patch("a"),
    "text after it": text_patch("a") + b"--- a/z\n+++ b/z\n@@ -1 +1 @@\n-x\n+y\n",
    "a hunk that is short": text_patch("a").replace(b"+1,1", b"+1,2"),
    "no line end": text_patch("a")[:-1],
    "binary without contents": b"diff --git a/a b/a\nBinary files a/a and b/a differ\n",
    "a lie about the size": binary_patch("a", packed("literal", 9, b"x" * 90000), SMALL),
    "a big size": binary_patch("a", packed("literal", 2**31, b"x"), SMALL),
    "a delta that grows": binary_patch(
        "a", packed("delta", 7, (number(5) + number(2**34) + b"\0" * 7)[:7]), SMALL
    ),
    "damaged packing": binary_patch("a", b"literal 5\nFAAAAAAAA\n\n", SMALL),
    "one side only": binary_patch("a", SMALL, b""),
}


@pytest.mark.parametrize("what", BAD_PATCHES)
def test_a_patch_that_is_more_than_plain_files(what):
    with pytest.raises(BadBundle) as refused:
        read_patch(BAD_PATCHES[what])
    assert "\n" not in str(refused.value)


def test_a_bomb_costs_little_memory():
    import tracemalloc

    bomb = binary_patch("a", packed("literal", 1000, b"\0" * 200_000_000), SMALL)
    assert len(bomb) < 400_000
    tracemalloc.start()
    with pytest.raises(BadBundle, match="damaged"):
        read_patch(bomb)
    assert tracemalloc.get_traced_memory()[1] < 5_000_000
    tracemalloc.stop()


def test_too_many_files():
    many = b"".join(text_patch(f"f{n}") for n in range(bundles.MAX_FILES + 1))
    with pytest.raises(BadBundle, match="more than 1000 files"):
        read_patch(many)


def written(patch: bytes = b"", **more) -> str:
    """A bundle's text as someone writes it who does not use `dump`'s checks."""
    data = json.loads(dump(Bundle("a" * 40, "b" * 40, b"")))
    data["patch"] = patch.decode("utf-8", "surrogateescape")
    data["patch_sha256"] = hashlib.sha256(patch).hexdigest()
    return json.dumps({**data, **more})


def test_the_written_form_is_read_strictly():
    good = json.loads(written(text_patch("a.py")))
    assert load(json.dumps(good)).changes()[0].path == "a.py"
    new = {"path": "n", "mode": "100644", "sha256": hashlib.sha256(b"x").hexdigest(),
           "content": base64.b64encode(b"x").decode()}  # fmt: skip
    assert load(json.dumps({**good, "untracked": [new]})).untracked[0].content == b"x"
    bad = [
        {"v": 2}, {"v": True}, {"v": "1"}, {"more": 1}, {"base": "HEAD"}, {"base": "--help"},
        {"tree": "a" * 41}, {"patch": 5}, {"patch": "\ud800"}, {"patch_sha256": "0" * 64},
        {"brief": None}, {"brief": "x" * 70000}, {"may": "all"}, {"over": "a" * 40},
        {"claimed": ["a"]}, {"tests": {"exit": 0}}, {"tests": {"command": "x", "exit": True}},
        {"untracked": {}}, {"untracked": [{**new, "mode": "120000"}]},
        {"untracked": [{**new, "content": "eQ=="}]}, {"untracked": [{**new, "path": 5}]},
        {"untracked": [{**new, "extra": 1}]}, {"untracked": [{**new, "path": "../n"}]},
        {"untracked": [{**new, "path": "a.py"}]}, {"untracked": [{**new, "path": "A.PY"}]},
        {"untracked": [new, new]}, {"untracked": [{**new, "path": ".env"}]},
    ]  # fmt: skip
    for change in bad:
        with pytest.raises(BadBundle):
            load(json.dumps({**good, **change}))
    for text in ("", "[]", "null", "{", "[" * 100000, '{"v":1,"v":1}', " " * (6 * 1024 * 1024)):
        with pytest.raises(BadBundle):
            load(text)
    for name in good:
        with pytest.raises(BadBundle):
            load(json.dumps({k: v for k, v in good.items() if k != name}))
    with pytest.raises(BadBundle):  # one that went out is not one that came back
        load(json.dumps(good), back=True)


def test_more_than_five_megabytes_does_not_leave():
    with pytest.raises(BadBundle, match="5 MB"):
        dump(Bundle("a" * 40, "b" * 40, b"x" * (5 * 1024 * 1024)))


def test_a_patch_or_file_that_differs_from_what_was_sealed_in(project):
    half_finished(project)
    sent = pack(project)
    data = json.loads(dump(sent))
    data["patch"] = data["patch"].replace("return a + b", "return a * b")
    with pytest.raises(BadBundle, match="hash"):
        load(json.dumps(data))
    # With the hash put right as well, what git makes of it is not what it says it makes.
    data["patch_sha256"] = hashlib.sha256(
        data["patch"].encode("utf-8", "surrogateescape")
    ).hexdigest()
    with Scratch(Repo.at(project)) as scratch, pytest.raises(BadBundle, match="not what it says"):
        scratch.tree_of(load(json.dumps(data)))


def test_git_is_not_led_out_of_the_project(project, tmp_path):
    """Whatever got past the reading: git's own checks stand behind it, in a folder of ours."""
    base = run(project, "rev-parse", "HEAD")
    for path in ("../evil", ".git/hooks/x", "/abs"):
        with Scratch(Repo.at(project)) as scratch, pytest.raises(BadBundle):
            scratch.tree_of(Bundle(base, "b" * 40, b"", (Untracked(path, "100644", b"x"),)))
    assert not (project.parent / "evil").exists()


# ---- links -------------------------------------------------------------------------------------


def test_a_changed_link_or_submodule_is_not_sent(project):
    (project / "link").symlink_to("/etc/passwd")
    run(project, "add", "link")
    with pytest.raises(BadBundle, match="link to another file"):
        pack(project, ()).changes()
    run(project, "rm", "-q", "--cached", "link")
    (project / "link").unlink()
    inner = project / "inner"
    inner.mkdir()
    run(inner, "init", "-q")
    run(inner, "commit", "-q", "--allow-empty", "-m", "x")
    run(project, "add", "inner")
    with pytest.raises(BadBundle, match="submodule"):
        pack(project, ()).changes()


def test_a_folder_made_a_link_by_the_same_patch(project):
    """A link and a file behind it, in one patch: the link alone refuses all of it."""
    patch = text_patch("out", body="+/tmp\n", mode="120000") + text_patch("out/evil")
    with pytest.raises(BadBundle, match="link"):
        read_patch(patch)


def test_a_link_already_there_is_not_written_through(project, other, tmp_path):
    """The folder on disk has a link where the sent state has a folder: nothing goes out by it."""
    half_finished(project)
    sent = pack(project)
    with Scratch(Repo.at(project)) as scratch:
        scratch.tree_of(sent)
        scratch.put(Untracked("fresh/evil.txt", "100644", b"x\n"))
        tree = scratch.write()
        back = Bundle(sent.base, tree, scratch.patch(sent.tree, tree), over=sent.tree)
    outside = tmp_path / "outside"
    outside.mkdir()
    (project / "fresh").symlink_to(outside)
    with pytest.raises(GitError, match="link"):
        worktree.put_in_place(Repo.at(project), sent, back)
    assert list(outside.iterdir()) == []


def test_an_agent_that_leaves_links_or_repositories_cannot_return_them(project, other):
    half_finished(project)
    sent, ben = pack(project), Repo.at(other)
    place = worktree.place_for(ben, "h")
    worktree.add_worktree(ben, sent, place, "handoff/h")
    (place / "keys").symlink_to("/etc")
    with pytest.raises(BadBundle, match="keys: a link"):
        give_back(ben, sent, place)
    (place / "keys").unlink()
    (place / "nested").mkdir()
    run(place / "nested", "init", "-q")
    (place / "nested" / "f").write_text("x")
    with Scratch(ben) as scratch:
        scratch.tree_of(sent)
        tree, nested = scratch.folder(place, sent.tree)
        assert (tree, nested) == (sent.tree, ["nested/"])
        (place / "src" / "add.py").write_text("changed\n")
        assert scratch.folder(place, sent.tree, leave=["src/add.py"])[0] == sent.tree


def test_the_new_folder_is_never_one_that_is_there(project, other, tmp_path):
    sent, ben = pack(project, ()), Repo.at(other)
    beside = other.parent / "project-handoff-x"
    beside.symlink_to(tmp_path / "nowhere")
    with pytest.raises(GitError, match="there already"):
        worktree.place_for(ben, "x")
    linked = tmp_path / "linked"
    linked.symlink_to(other.parent)
    (tmp_path / "file").write_text("")
    for target in (linked / "w", other / "src" / "w", tmp_path / "no" / "w", tmp_path / "file"):
        with pytest.raises(GitError):
            worktree.add_worktree(ben, sent, target, "handoff/x")
    assert run(other, "branch", "--list", "handoff/*") == ""
    assert run(other, "worktree", "list").count("\n") == 0


def test_a_failure_half_way_leaves_no_worktree(project, other, monkeypatch):
    sent, ben = pack(project, ()), Repo.at(other)
    place = worktree.place_for(ben, "x")

    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(worktree.shutil, "copy2", full)
    with pytest.raises(OSError, match="No space"):
        worktree.add_worktree(ben, sent, place, "handoff/x")
    assert not place.exists() and run(other, "branch", "--list", "handoff/*") == ""
    assert run(other, "worktree", "list").count("\n") == 0


# ---- putting it in place -----------------------------------------------------------------------


@pytest.fixture
def returned(project, other):
    half_finished(project)
    sent, ben = pack(project), Repo.at(other)
    place = worktree.place_for(ben, "h")
    worktree.add_worktree(ben, sent, place, "handoff/h")
    (place / "src" / "add.py").write_text("finished\n")
    (place / "deep" / "er").mkdir(parents=True)
    (place / "deep" / "er" / "new.py").write_text("new\n")
    (place / "logo.bin").unlink()
    return sent, give_back(ben, sent, place)


def test_a_folder_that_changed_since_is_left_alone(project, returned):
    sent, back = returned
    repo = Repo.at(project)
    whole = {p: (project / p).read_bytes() for p in ("src/add.py", "run.sh", "notes.txt")}

    def refused(*files: str) -> None:
        before = snapshot(project)
        with pytest.raises(Changed) as why:
            worktree.put_in_place(repo, sent, back)
        assert why.value.files == list(files) and snapshot(project) == before

    (project / "src" / "add.py").write_text("mine\n")
    (project / "run.sh").write_text("mine\n")
    refused("run.sh", "src/add.py")
    for name, data in whole.items():
        (project / name).write_bytes(data)
    (project / "notes.txt").unlink()
    refused("notes.txt")
    (project / "notes.txt").write_bytes(whole["notes.txt"])
    # A file git does not know, where a new one should go.
    (project / "deep" / "er").mkdir(parents=True)
    (project / "deep" / "er" / "new.py").write_text("mine\n")
    refused("deep/er/new.py")
    (project / "deep" / "er" / "new.py").unlink()
    # Committed since, in files that did not come back: fine. In one that did: not.
    run(project, "add", "-A")
    run(project, "commit", "-qm", "saved")
    (project / "run.sh").write_text("mine\n")
    run(project, "commit", "-qam", "mine")
    assert "src/add.py" in worktree.put_in_place(repo, sent, back)


def test_handed_over_work_that_was_stashed_is_a_change(project, returned):
    sent, back = returned
    run(project, "stash", "-u", "-q")
    with pytest.raises(Changed) as why:
        worktree.put_in_place(Repo.at(project), sent, back)
    assert "run.sh" in why.value.files and why.value.came == ["logo.bin", "src/add.py"]
    run(project, "stash", "pop", "-q")
    assert "src/add.py" in worktree.put_in_place(Repo.at(project), sent, back)


def test_another_commit_checked_out_is_another_base(project, returned):
    sent, back = returned
    run(project, "stash", "-u", "-q")
    run(project, "checkout", "-q", "--orphan", "else")
    run(project, "commit", "-qm", "unrelated")
    before = snapshot(project)
    with pytest.raises(GitError, match="not part of what is checked out"):
        worktree.put_in_place(Repo.at(project), sent, back)
    assert snapshot(project) == before


def test_what_was_made_from_something_else_is_refused(project, returned):
    sent, back = returned
    for wrong in ({"base": "c" * 40}, {"over": "c" * 40}, {"tree": "c" * 40}):
        with pytest.raises(BadBundle):
            worktree.put_in_place(Repo.at(project), sent, dataclasses.replace(back, **wrong))


@pytest.mark.parametrize("fails_at", [1, 2, 3])
def test_a_failure_while_writing_puts_everything_back(
    project, returned, monkeypatch, fails_at, tmp_path
):
    sent, back = returned
    before = snapshot(project)
    times = {p: p.stat().st_mtime_ns for p in project.rglob("*.py")}
    write, calls = worktree._write, []

    def sometimes(*args):
        calls.append(args)
        if len(calls) == fails_at:
            raise KeyboardInterrupt if fails_at == 2 else OSError(28, "No space left on device")
        write(*args)

    monkeypatch.setattr(worktree, "_write", sometimes)
    with pytest.raises((OSError, KeyboardInterrupt)):
        worktree.put_in_place(Repo.at(project), sent, back)
    assert snapshot(project) == before and not (project / "deep").exists()
    assert {p: p.stat().st_mtime_ns for p in project.rglob("*.py")} == times
    assert not [p for p in (tmp_path / "home").iterdir() if "undo" in p.name]


# ---- secrets -----------------------------------------------------------------------------------

TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


def test_a_secret_is_found_wherever_it_is_and_never_shown(project):
    (project / "src" / "old.py").write_text(f"key = '{TOKEN}'\n")
    (project / "blob.bin").write_bytes(b"\0" * 50 + TOKEN.encode() + b"\0" * 50)
    run(project, "add", "-A")
    run(project, "commit", "-qm", "with a key")
    (project / "src" / "old.py").write_text("clean\n")
    (project / "src" / "add.py").write_text(f"one\ntwo = '{TOKEN}'\n")
    (project / "blob.bin").write_bytes(b"\0" * 60)
    (project / "notes.txt").write_text(f"\n\nsee {TOKEN}\n")
    sent = dataclasses.replace(
        pack(project), brief=f"use {TOKEN}", notes=f"x\n{TOKEN}", title=TOKEN,
        tests={"command": f"T={TOKEN} pytest", "output": TOKEN},
    )  # fmt: skip
    found = bundles.find(sent)
    where = {(f.file, f.line) for f in found}
    assert where >= {
        ("src/add.py", 2), ("notes.txt", 3), ("the brief", 1), ("the note", 2), ("the title", 1),
        ("the test command", 1), ("the test output", 1),
    }  # fmt: skip
    assert [f for f in found if f.file == "src/old.py" and f.removed]
    assert "blob.bin" in {f.file for f in found}
    assert not any(TOKEN in str(f) or TOKEN in repr(f) for f in found)
    files = {"src/add.py", "src/old.py", "notes.txt", "blob.bin"}
    left = {f.file for f in bundles.find(sent, secret=files)}
    assert left == {"the brief", "the note", "the title", "the test command", "the test output"}


def test_a_project_with_long_ids(tmp_path):
    top = tmp_path / "sha256"
    top.mkdir()
    run(top, "init", "-q", "--object-format=sha256")
    (top / "a").write_text("one\n")
    run(top, "add", "a")
    run(top, "commit", "-qm", "x")
    (top / "a").write_text("two\n")
    sent = load(dump(pack(top, ())))
    assert len(sent.base) == len(sent.tree) == 64
    worktree.add_worktree(Repo.at(top), sent, tmp_path / "w", "handoff/w")
    assert (tmp_path / "w" / "a").read_text() == "two\n"
