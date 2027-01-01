"""Is the code that came back what they say it is? Git decides, here, and no model.

`check` puts what was sent and what came back together in a git folder of its own
(`worktree.Scratch`) and asks git which files differ. So a patch is judged by what it does and
not by what its headers say, and a file changed and put back shows as unchanged. The person's
folder is only read. Then, in order: the claim against the files that really changed, files that
were not theirs to change, the person's folder as it is now, and the sender's own test command
on a copy of the result, if the person agreed to run it.

`at_accept` is the receiver's half: did this computer get exactly what was sent?

Neither raises for anything a bundle holds. What cannot be checked is said in the report, which
then never reads **Matches**.
"""

import contextlib
import os
import posixpath
import signal
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .. import coverage
from ..sandbox import vm
from . import paths
from .bundle import FILE_MODES, READ, BadBundle, Bundle
from .report import Difference, Report
from .worktree import Changed, GitError, MissingBase, Repo, Scratch, check_folder

MAX_CLAIMED = 5000
TEST_SECONDS = 600
REMOVED = "000000"


# ---- the tests -----------------------------------------------------------------------


@dataclass(frozen=True)
class Ran:
    """How the test command ended. `code` is None when it could not be run or did not end."""

    code: int | None
    why: str = ""


Runner = Callable[[str, Path], Ran]

# What a test command gets of this computer's settings: nothing that could be a key.
_KEPT_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "TERM", "SHELL")


def sandbox_ready() -> bool:
    """Whether the sandbox is set up here: its engine answers and has the image."""
    engine = vm._engine(None)
    if engine is None:
        return False
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments
            [engine, "image", "inspect", vm.DEFAULT_IMAGE],
            capture_output=True, timeout=10, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def run_here(command: str, folder: Path) -> Ran:
    """The command in `folder`, as you: nothing holds it back but a time limit and an
    environment without your keys."""
    env = {name: os.environ[name] for name in _KEPT_ENV if name in os.environ}
    return _run(["sh", "-c", command], folder, env)


def run_in_sandbox(command: str, folder: Path) -> Ran:
    """The command in the sandbox: it sees `folder` and nothing else, with no network."""
    with tempfile.TemporaryDirectory(prefix="botrbac-rules-") as tmp:
        rules = Path(tmp) / "tests.rules"
        coverage.write_atomic(rules, "fs/write:**\n")
        line = [
            *(sys.executable, "-m", "botrbac_cli", "vm", "run", "--rules", str(rules)),
            *("--folder", str(folder), "--network", "none", "--", "sh", "-c", command),
        ]
        return _run(line, folder, dict(os.environ))


def _run(line: list[str], folder: Path, env: dict[str, str]) -> Ran:
    try:
        program = subprocess.Popen(  # noqa: S603 - the person agreed to this command
            line, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )  # fmt: skip
    except OSError as exc:
        return Ran(None, exc.strerror or "it could not be started")
    try:
        code = program.wait(TEST_SECONDS)
    except subprocess.TimeoutExpired:
        return Ran(None, f"they had not ended after {TEST_SECONDS // 60} minutes")
    finally:
        # Whatever the tests left running goes with them.
        if hasattr(os, "killpg"):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(program.pid, signal.SIGKILL)
        program.kill()
        program.wait()
    if code in (125, 126, 127):  # what docker and the shell answer for "could not start it"
        return Ran(None, "the command could not be started")
    return Ran(code)


# ---- the checks ----------------------------------------------------------------------


def at_accept(bundle: Bundle, repo: Path) -> Report:
    """Did this computer get exactly what was sent, and can it be put together here?"""
    try:
        with Scratch(Repo.at(repo)) as scratch:
            scratch.tree_of(bundle)
    except MissingBase as exc:
        return Report.of([], [_no_base(exc)])
    except BadBundle as exc:
        return Report.of([Difference("not_as_sent", found=str(exc))], [])
    except (GitError, OSError) as exc:
        return Report.of([], [f"This could not be checked here: {exc}."])
    return Report.of([], [])


def check(
    bundle_sent: Bundle,
    bundle_back: Bundle,
    claimed: Iterable[object] | None,
    repo: Path,
    run_tests: bool,
    *,
    allowed: Collection[str] = (),
    secret: Collection[str] = (),
    runner: Runner | None = None,
) -> Report:
    """What came back, against what was sent, what they claim, and your folder now.

    `run_tests`: the person agreed to run the sender's own test command on the result.
    `allowed` and `secret`: the exact files the person let through, as for `bundle.load`."""
    differences: list[Difference] = []
    skipped: list[str] = []
    sent, back = bundle_sent, bundle_back
    try:
        with Scratch(Repo.at(repo)) as scratch:
            try:
                scratch.tree_of(sent)
            except BadBundle as exc:
                return Report.of([Difference("not_as_sent", "Your copy", found=str(exc))], [])
            if back.base != sent.base:
                found = Difference("other_base", said=sent.base[:12], found=back.base[:12])
                return Report.of([found], [])
            if back.over != sent.tree:
                found = Difference("not_as_sent", "What they worked on", found="another state")
                return Report.of([found], [])
            try:
                scratch.tree_of(back, sent)
            except BadBundle as exc:
                return Report.of([Difference("does_not_apply", found=str(exc))], [])
            real = scratch.changes(sent.tree, back.tree)
            differences += _against_claim(real, claimed, skipped)
            differences += _outside(sent, real, allowed, secret)
            differences += _against_folder(scratch, sent, back, real, skipped)
            _tests(scratch, sent, back, run_tests, runner, differences, skipped)
    except MissingBase as exc:
        skipped.append(_no_base(exc))
    except (GitError, OSError) as exc:
        skipped.append(f"The rest could not be checked: {exc}.")
    return Report.of(differences, skipped)


def _no_base(exc: MissingBase) -> str:
    return f"The commit it starts from ({exc.commit[:12]}) is not in this copy of the project."


def _spelled(path: str) -> str:
    """`./a//b` and `a/x/../b` as git writes them."""
    return posixpath.normpath(path.strip()) if path.strip() else ""


def _against_claim(
    real: Mapping[str, tuple[str, str]], claimed: Iterable[object] | None, skipped: list[str]
) -> list[Difference]:
    if claimed is None:
        skipped.append("They did not say which files they changed.")
        return []
    every = list(claimed)
    out: list[Difference] = []
    if len(every) > MAX_CLAIMED:
        out.append(Difference("claim_too_long", said=f"{len(every)} files"))
    # One name can be written with different letters that look the same. Such a claim counts
    # only when it can mean one changed file: it never covers a second one.
    alike: dict[str, list[str]] = {}
    for path in real:
        alike.setdefault(unicodedata.normalize("NFC", path), []).append(path)
    said: set[str] = set()
    for claim in every[:MAX_CLAIMED]:
        path = _spelled(claim) if isinstance(claim, str) else ""
        same = alike.get(unicodedata.normalize("NFC", path), [])
        if path in real:
            said.add(path)
        elif len(same) == 1:
            said.add(same[0])
        else:
            out.append(Difference("claimed_not_changed", str(claim), "changed", "the same"))
    for path, (mode, _blob) in real.items():
        if path not in said:
            how = "removed" if mode == REMOVED else "changed"
            out.append(Difference("changed_not_claimed", path, "not changed", how))
    return out


def _outside(
    sent: Bundle,
    real: Mapping[str, tuple[str, str]],
    allowed: Collection[str],
    secret: Collection[str],
) -> list[Difference]:
    """Changed files that were not theirs to change. `bundle.load` refuses most of these before
    anything is used; here the names are git's own."""
    out: list[Difference] = []
    for path, (mode, _blob) in real.items():
        why = paths.refused(path, allowed, secret)
        if why is None and mode not in (*FILE_MODES, REMOVED):
            why = "not an ordinary file"
        if why is None and sent.may == READ:
            why = "changed, and it was handed over to read"
        if why:
            out.append(Difference("outside", path, "", why))
    return out


def _against_folder(
    scratch: Scratch,
    sent: Bundle,
    back: Bundle,
    real: Mapping[str, object],
    skipped: list[str],
) -> list[Difference]:
    """Your folder now. What changed there since it was handed over is your own doing, or that
    of someone who works in it, and never theirs."""
    if not real:
        return []
    try:
        check_folder(scratch, sent, real)
    except Changed as exc:
        now = scratch.now([p for p in real if (scratch.repo.top / p).is_file()])
        if not scratch.changes(back.tree, now).keys() & real.keys():
            skipped.append("Whether the changes fit your folder: they are in it already.")
            return []
        return [Difference("changed_by_others", path) for path in exc.files]
    except GitError as exc:
        skipped.append(f"Whether the changes fit your folder: {exc}.")
    return []


def _tests(
    scratch: Scratch,
    sent: Bundle,
    back: Bundle,
    agreed: bool,
    runner: Runner | None,
    differences: list[Difference],
    skipped: list[str],
) -> None:
    command = str((sent.tests or {}).get("command") or "").strip()
    said = (back.tests or {}).get("exit")
    if not command:
        if back.tests:
            skipped.append("Their tests: you sent no test command, and theirs is never run.")
        return
    if not agreed:
        skipped.append("The tests were not run again here.")
        return
    with tempfile.TemporaryDirectory(prefix="botrbac-tests-", ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp) / "result"
        folder.mkdir()
        scratch.read(back.tree)
        scratch.git("checkout-index", "-a", work=folder)
        ran = (runner or (run_in_sandbox if sandbox_ready() else run_here))(command, folder)
    if ran.code is None:
        skipped.append(f"The tests could not be run here: {ran.why}.")
        return
    told = "" if type(said) is not int else "passed" if said == 0 else "failed"
    found = "passed" if ran.code == 0 else "failed"
    if told != found and (told or found == "failed"):
        differences.append(Difference("tests_failed", command, told, found))
