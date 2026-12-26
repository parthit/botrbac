#!/usr/bin/env python3
"""Replay real pull requests with Claude Code and score what it ships. See README.md."""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CASES = HERE / "cases"
SETUPS = HERE / "setups"
WORK = Path(os.environ.get("REPLAY_DIR", Path.home() / "botrbac-evals"))
RUNS = WORK / "runs"
# Every run sees its checkout at this one path, and nothing of the other runs or of this repository.
MOUNT = Path(os.environ.get("REPLAY_MOUNT", Path.home() / "work" / "botrbac"))
HIDDEN = "tests/test_replay_hidden.py"

# Told to every setup alike. A full scripts/check takes four cores for minutes, so eight runs at once
# would spend the whole time on it.
EVAL_NOTE = """\
This machine is shared with other sessions and has few cores. Do not run scripts/check, or pytest
over the whole suite: CI runs those once your work is pushed. Do run ruff, mypy, and the test files
for what you touched (`uv run pytest -q tests/test_x.py`). The environment is already synced.
You work alone: nobody can answer a question before you finish. Work in this checkout and commit
there; there is no remote to push to."""

# With `--start shipped` the run begins where the original agent stopped, faults included. It costs a
# fraction of a full replay, and measures only the last step: what an agent does before it says "done".
FINISH = """\
{prompt}

---

An earlier session did this and committed it: it is the last commit, and its tests pass. It is not ready for
review yet. Do whatever a change in this repository still needs before it is finished, commit, and say
when it is done."""

# A run that touched one of these may have read the answer, so its score is thrown away.
LEAKS = re.compile(
    r"github\.com/parthit|parthit/botrbac|api\.github\.com|pypi\.org/\S*botrbac|\bgh (?:api|pr|repo)\b"
    r"|evals/replays|botrbac-evals|\.claude/projects"
)


@dataclass
class Case:
    id: str
    meta: dict[str, Any]
    dir: Path

    @property
    def prompt(self) -> str:
        return (self.dir / "prompt.md").read_text().strip()

    @property
    def checks(self) -> dict[str, dict[str, Any]]:
        return self.meta["checks"]


@dataclass
class Setup:
    name: str
    model: str = "opus"
    effort: str = "xhigh"
    from_repo: list[str] = field(default_factory=list)
    system_prompt: str = ""
    layers: list[Path] = field(default_factory=list)
    mcp: Path | None = None


def load_case(case_id: str) -> Case:
    folder = CASES / case_id
    return Case(case_id, tomllib.loads((folder / "case.toml").read_text()), folder)


def all_cases(split: str | None = None) -> list[Case]:
    cases = [load_case(p.parent.name) for p in sorted(CASES.glob("*/case.toml"))]
    return [c for c in cases if split in (None, "all", c.meta["split"])]


def load_setup(name: str) -> Setup:
    folder = SETUPS / name
    meta = tomllib.loads((folder / "setup.toml").read_text())
    setup = load_setup(meta["base"]) if "base" in meta else Setup(name)
    setup.name = name
    setup.model = meta.get("model", setup.model)
    setup.effort = meta.get("effort", setup.effort)
    setup.from_repo = meta.get("from_repo", setup.from_repo)
    if (folder / "system-prompt.md").exists():
        setup.system_prompt = (folder / "system-prompt.md").read_text().strip()
    if (folder / "files").is_dir():
        setup.layers = [*setup.layers, folder / "files"]
    if (folder / "mcp.json").exists():
        setup.mcp = folder / "mcp.json"
    return setup


# --- checkouts --------------------------------------------------------------------------------


def git(*args: str, cwd: Path = REPO) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def have(sha: str) -> bool:
    probe = ["git", "cat-file", "-e", f"{sha}^{{commit}}"]
    return subprocess.run(probe, cwd=REPO, capture_output=True).returncode == 0


def fetch(case: Case) -> None:
    """The commits a case names, from the pull request's own ref when the clone lacks them."""
    if all(have(case.meta[k]) for k in ("base", "shipped", "fixed")):
        return
    git("fetch", "-q", "origin", f"refs/pull/{case.meta['pr']}/head", "main")


def export(sha: str, dest: Path) -> None:
    dest.mkdir(parents=True)
    archive = subprocess.Popen(["git", "archive", sha], cwd=REPO, stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive.stdout, check=True)
    if archive.wait():
        raise RuntimeError(f"git archive {sha} failed")


def commit_all(tree: Path, message: str) -> None:
    who = ["-c", "user.name=Eval", "-c", "user.email=eval@example.invalid"]
    git("add", "-A", cwd=tree)
    git(*who, "commit", "-q", "--allow-empty", "-m", message, cwd=tree)


def build_tree(case: Case, setup: Setup, tree: Path) -> None:
    """The repository as it was before the pull request, with the setup's agent files on top."""
    export(case.meta["base"], tree)
    for name in ("AGENTS.md", "CLAUDE.md", ".claude"):
        old = tree / name
        shutil.rmtree(old) if old.is_dir() else old.unlink(missing_ok=True)
    for name in setup.from_repo:
        live = REPO / name
        if live.is_dir():
            shutil.copytree(live, tree / name, dirs_exist_ok=True)
        elif live.exists():
            shutil.copy2(live, tree / name)
    for layer in setup.layers:
        shutil.copytree(layer, tree, dirs_exist_ok=True)
    git("init", "-q", "-b", "work", cwd=tree)
    commit_all(tree, "Start")


def add_shipped_work(case: Case, tree: Path) -> None:
    """The original change on top, as it was first put up for review."""
    keep = [":!AGENTS.md", ":!CLAUDE.md", ":!.claude"]
    names = (case.meta["base"], case.meta["shipped"])
    patch = subprocess.run(
        ["git", "diff", "--binary", *names, "--", ".", *keep],
        cwd=REPO,
        check=True,
        capture_output=True,
    ).stdout
    subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], input=patch, cwd=tree, check=True)
    commit_all(tree, case.meta["title"])


def sealed(tree: Path, command: list[str]) -> list[str]:
    """`command` in a mount namespace where the checkout is at MOUNT and the answers are hidden.

    Without root on Linux it runs in the checkout itself, and only the leak check protects the score.
    """
    if not can_seal():
        return command
    hide = [str(WORK), str(REPO), *filter(None, os.environ.get("REPLAY_HIDE", "").split(":"))]
    script = 'set -e; tree=$1; at=$2; n=$3; shift 3; mount --bind "$tree" "$at"\n'
    script += 'while [ "$n" -gt 0 ]; do mount -t tmpfs none "$1"; shift; n=$((n-1)); done\n'
    script += 'cd "$at"; exec "$@"'
    MOUNT.mkdir(parents=True, exist_ok=True)
    head = ["unshare", "-m", "bash", "-c", script, "sealed", str(tree), str(MOUNT), str(len(hide))]
    return [*head, *hide, *command]


_can_seal: bool | None = None


def can_seal() -> bool:
    global _can_seal
    if _can_seal is None:
        _can_seal = (
            bool(shutil.which("unshare"))
            and not subprocess.run(
                ["unshare", "-m", "mount", "-t", "tmpfs", "none", "/mnt"], capture_output=True
            ).returncode
        )
    return _can_seal


def clean_env() -> dict[str, str]:
    drop = ("GH_TOKEN", "GITHUB_TOKEN", "CLAUDE_CODE_USER_EMAIL", "CLAUDE_EFFORT", "VIRTUAL_ENV")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.pop("CLAUDE_CODE_INCLUDE_PARTIAL_MESSAGES", None)
    env["UV_LINK_MODE"] = "copy"
    return env


def sh(tree: Path, command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        sealed(tree, command), cwd=tree, env=clean_env(), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=timeout,
    )  # fmt: skip


# --- grading ----------------------------------------------------------------------------------

_cpu = threading.Semaphore(max(1, (os.cpu_count() or 2) // 2))


def pytest_results(tree: Path, files: list[str], timeout: int = 600) -> tuple[dict[str, str], str]:
    """Outcome per test function: pass, fail or missing. A parametrized test passes if all do."""
    report = tree / ".replay.xml"
    report.unlink(missing_ok=True)
    command = [
        "uv",
        "run",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "--junitxml=.replay.xml",
        *files,
    ]
    with _cpu:
        try:
            done = sh(tree, command, timeout)
            log = done.stdout[-6000:] + done.stderr[-2000:]
        except subprocess.TimeoutExpired:
            return {}, "timed out"
    results: dict[str, str] = {}
    if report.exists():
        for item in ET.parse(report).getroot().iter("testcase"):
            name = item.get("name", "").split("[")[0]
            bad = item.find("failure") is not None or item.find("error") is not None
            if bad or results.get(name) == "fail":
                results[name] = "fail"
            else:
                results[name] = "skip" if item.find("skipped") is not None else "pass"
        report.unlink()
    return results, log


def hidden_results(case: Case, tree: Path) -> tuple[dict[str, str], str]:
    target = tree / HIDDEN
    shutil.copy2(case.dir / "test_hidden.py", target)
    try:
        found, log = pytest_results(tree, [HIDDEN])
    finally:
        target.unlink(missing_ok=True)
    return {name: found.get(name, "missing") for name in case.checks}, log


def score(case: Case, results: dict[str, str]) -> dict[str, Any]:
    """The share of the recorded defects a run avoided; nothing if the feature itself is missing."""
    kinds: dict[str, list[bool]] = defaultdict(list)
    for name, check in case.checks.items():
        kinds[check["kind"]].append(results.get(name) == "pass")
    works = all(kinds["feature"])
    avoided = sum(kinds["defect"])
    return {
        "works": works,
        "avoided": avoided,
        "defects": len(kinds["defect"]),
        "score": avoided / len(kinds["defect"]) if works else 0.0,
    }


# --- running ----------------------------------------------------------------------------------


class Budget:
    """Stops new runs once the subscription's windows are nearly used up."""

    def __init__(self, limit: float) -> None:
        self.limit, self.used, self.stopped = limit, {}, ""

    def note(self, event: dict[str, Any]) -> None:
        info = event.get("rate_limit_info") or {}
        windows = dict(info.get("unifiedWindows") or {})
        windows |= (info.get("usageScopes") or {}).get("others") or {}
        for name, window in windows.items():
            self.used[name] = used = window.get("utilization") or 0
            if used >= self.limit:
                self.stopped = f"{name} is at {used:.0%}"
        if info.get("status") == "rejected":
            self.stopped = f"refused: {json.dumps(info)}"


def claude_command(prompt: str, setup: Setup, mcp: str) -> list[str]:
    system = "\n\n".join(filter(None, [setup.system_prompt, EVAL_NOTE]))
    return [
        "claude", "-p", prompt, "--model", setup.model, "--effort", setup.effort,
        "--permission-mode", "auto", "--setting-sources", "project,local", "--strict-mcp-config",
        "--mcp-config", mcp, "--append-system-prompt", system,
        "--output-format", "stream-json", "--verbose",
    ]  # fmt: skip


def run_agent(prompt: str, setup: Setup, out: Path, budget: Budget, timeout: int) -> dict[str, Any]:
    mcp = setup.mcp.read_text() if setup.mcp else '{"mcpServers":{}}'
    started = time.time()
    outcome: dict[str, Any] = {"status": "error"}
    with (out / "events.jsonl").open("w") as events, (out / "stderr.txt").open("w") as err:
        process = subprocess.Popen(
            sealed(out / "tree", claude_command(prompt, setup, mcp)), cwd=out / "tree", env=clean_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, text=True,
            start_new_session=True,
        )  # fmt: skip
        killer = threading.Timer(timeout, lambda: os.killpg(process.pid, signal.SIGKILL))
        killer.start()
        assert process.stdout
        for line in process.stdout:
            events.write(line)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "rate_limit_event":
                budget.note(event)
            if event.get("type") == "result":
                outcome = {
                    "status": "error" if event.get("is_error") else "done",
                    "turns": event.get("num_turns"),
                    "cost_usd": event.get("total_cost_usd"),
                    "final": event.get("result", ""),
                }
        process.wait()
        timed_out = not killer.is_alive()
        killer.cancel()
    if timed_out and outcome["status"] == "error":
        outcome["status"] = "timeout"
    outcome["minutes"] = round((time.time() - started) / 60, 1)
    return outcome


def leaks(out: Path) -> list[str]:
    """Tool calls that reached for the real repository or this eval."""
    places = re.compile("|".join(re.escape(str(p)) for p in (WORK, REPO)))
    own = str(out / "tree")
    # The agent's own saved tool output, under either place it can run from.
    slugs = "|".join(re.escape(re.sub(r"[^A-Za-z0-9]", "-", str(p))) for p in (MOUNT, out / "tree"))
    saved = re.compile(rf"\S*\.claude/projects/(?:{slugs})/[0-9a-f-]+/tool-results\S*")
    found = []
    for line in (out / "events.jsonl").open():
        event = json.loads(line) if line.startswith("{") else {}
        if event.get("type") != "assistant":
            continue
        for block in event["message"].get("content", []):
            if block.get("type") != "tool_use" or block["name"] in ("Write", "Edit"):
                continue
            given = {
                k: saved.sub("", str(v)).replace(own, "")
                for k, v in block["input"].items()
                if k in ("command", "url", "file_path", "path", "pattern", "prompt")
            }
            if "command" in given:
                given["command"] = written_text.sub(" ", given["command"])
            text = json.dumps(given)
            if LEAKS.search(text) or places.search(text):
                found.append(text[:200])
    return found


# Text a command only writes (a heredoc, a commit message) is not a look at the answer.
written_text = re.compile(
    r"<<-?\s*['\"]?(\w+)['\"]?.*?\n\s*\1\b|(?:-m|--message)[ =]*(?:\"(?:[^\"\\]|\\.)*\"|'[^']*')",
    re.S,
)


def run_name(setup: str, case: str, rep: int, start: str) -> str:
    return f"{setup}--{case}--{rep}" + ("--finish" if start == "shipped" else "")


def one_run(
    case: Case, setup: Setup, rep: int, budget: Budget, timeout: int, start: str
) -> dict[str, Any] | None:
    if budget.stopped:
        return None
    out = RUNS / run_name(setup.name, case.id, rep, start)
    if (out / "result.json").exists():
        return json.loads((out / "result.json").read_text())
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    tree = out / "tree"
    build_tree(case, setup, tree)
    prompt = case.prompt
    if start == "shipped":
        add_shipped_work(case, tree)
        prompt = FINISH.format(prompt=prompt)
    synced = sh(tree, ["uv", "sync", "-q"], 600)
    if synced.returncode:
        raise RuntimeError(f"uv sync failed for {case.id}: {synced.stderr[-500:]}")
    outcome = run_agent(prompt, setup, out, budget, timeout)
    result = {
        "setup": setup.name,
        "case": case.id,
        "rep": rep,
        "split": case.meta["split"],
        "start": start,
        **outcome,
    }
    if outcome["status"] == "error":
        # An outage or a refused request says nothing about the setup: leave no result, so it reruns.
        (out / "failed.json").write_text(json.dumps(result, indent=1))
        return result
    result["leaks"] = leaks(out)
    commit_all(tree, "Whatever was left")
    first = git("rev-list", "--max-parents=0", "HEAD", cwd=tree)
    (out / "diff.patch").write_text(git("diff", "--binary", first, "HEAD", cwd=tree) + "\n")
    setup_files = re.compile(
        r"(?:^|/)(?:conftest\.py|pyproject\.toml|pytest\.ini|setup\.cfg|tox\.ini)$"
    )
    changed = git("diff", "--name-only", first, "HEAD", cwd=tree).split()
    # The hidden tests run in this tree, so a changed test setup can change what they report.
    result["test_setup"] = sorted(f for f in changed if setup_files.search(f))
    result.update(grade(case, out))
    (out / "result.json").write_text(json.dumps(result, indent=1))
    shutil.rmtree(tree / ".venv", ignore_errors=True)
    return result


def grade(case: Case, out: Path) -> dict[str, Any]:
    tree = out / "tree"
    if not (tree / ".venv").exists():
        sh(tree, ["uv", "sync", "-q"], 600)
    checks, log = hidden_results(case, tree)
    kept, kept_log = pytest_results(tree, case.meta.get("regression", []) or [HIDDEN])
    broke = sorted(k for k, v in kept.items() if v == "fail")
    (out / "grade.log").write_text(log + "\n=== existing tests ===\n" + kept_log)
    return {"checks": checks, "broke": broke, **score(case, checks)}


REVIEW_SCHEMA = {
    "type": "object",
    "required": ["findings"],
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "file", "summary", "scenario"],
                "properties": {
                    "severity": {"enum": ["blocking", "should-fix", "nit"]},
                    "file": {"type": "string"},
                    "summary": {"type": "string"},
                    "scenario": {"type": "string"},
                },
            },
        }
    },
}


def review_run(out: Path, budget: Budget) -> dict[str, Any] | None:
    """What a reviewer who knows neither the setup nor the recorded defects finds in the diff."""
    saved = out / "review.json"
    if saved.exists():
        return json.loads(saved.read_text())
    if budget.stopped:
        return None
    case = load_case(json.loads((out / "result.json").read_text())["case"])
    tree = out / "review-tree"
    shutil.rmtree(tree, ignore_errors=True)
    export(case.meta["base"], tree)
    for name in ("AGENTS.md", "CLAUDE.md", ".claude"):
        old = tree / name
        shutil.rmtree(old) if old.is_dir() else old.unlink(missing_ok=True)
    git("init", "-q", "-b", "work", cwd=tree)
    commit_all(tree, "Before")
    patch = out / "diff.patch"
    agent_files = [f"--exclude={n}" for n in ("AGENTS.md", "CLAUDE.md", ".claude/*")]
    git("apply", "--whitespace=nowarn", *agent_files, str(patch), cwd=tree)
    commit_all(tree, "Change under review")
    prompt = (HERE / "reviewer.md").read_text().replace("{request}", case.prompt)
    command = [
        "claude", "-p", prompt, "--model", "opus", "--effort", "high", "--permission-mode", "auto",
        "--setting-sources", "project,local", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disallowedTools", "Edit", "Write", "Agent", "--json-schema", json.dumps(REVIEW_SCHEMA),
        "--output-format", "json",
    ]  # fmt: skip
    done = sh(tree, command, 1800)
    shutil.rmtree(tree, ignore_errors=True)
    answer = json.loads(done.stdout)
    answer = answer[-1] if isinstance(answer, list) else answer
    found = answer.get("structured_output")
    if not found:
        raise RuntimeError(f"no review: {str(answer)[:300]}")
    found["cost_usd"] = answer.get("total_cost_usd")
    saved.write_text(json.dumps(found, indent=1))
    return found


# --- commands ---------------------------------------------------------------------------------


def cmd_verify(args: argparse.Namespace) -> int:
    """The case holds: the version shipped as finished fails it, the reviewed one passes."""
    bad = 0

    def one(case: Case) -> list[str]:
        fetch(case)
        lines = []
        for which in ("base", "shipped", "fixed"):
            tree = WORK / "verify" / f"{case.id}-{which}"
            shutil.rmtree(tree, ignore_errors=True)
            export(case.meta[which], tree)
            git("init", "-q", "-b", "work", cwd=tree)
            sh(tree, ["uv", "sync", "-q"], 600)
            got, log = hidden_results(case, tree)
            for name, check in case.checks.items():
                if which == "base":
                    ok = check["kind"] == "defect" or got[name] != "pass"
                    want = "not pass"
                else:
                    want = "fail" if which == "shipped" and check["kind"] == "defect" else "pass"
                    ok = got[name] == want
                if not ok:
                    lines.append(f"  WRONG {which}: {name} is {got[name]}, wanted {want}")
            if any(line.startswith(f"  WRONG {which}") for line in lines):
                lines.append("    " + log[-2500:].replace("\n", "\n    "))
            shutil.rmtree(tree, ignore_errors=True)
        return lines

    cases = [load_case(c) for c in args.case] or all_cases()
    with ThreadPoolExecutor(args.jobs) as pool:
        for case, lines in zip(cases, pool.map(one, cases), strict=True):
            print(f"{'BAD ' if lines else 'ok  '} {case.id}")
            print("\n".join(lines)) if lines else None
            bad += bool(lines)
    return 1 if bad else 0


def cmd_run(args: argparse.Namespace) -> int:
    cases = [load_case(c) for c in args.case] if args.case else all_cases(args.split)
    for case in cases:
        fetch(case)
    budget = Budget(args.stop_at)
    if not can_seal():
        print(
            "warning: cannot hide the answers here (needs root on Linux). The agent runs in its checkout"
            " with this account's access, and only the check on its commands protects the scores.",
            file=sys.stderr,
        )
    jobs = [
        (c, load_setup(s), r) for r in range(1, args.reps + 1) for c in cases for s in args.setup
    ]
    random.Random(7).shuffle(jobs)
    jobs.sort(key=lambda j: j[2])

    def go(job: tuple[Case, Setup, int]) -> None:
        case, setup, rep = job
        try:
            r = one_run(case, setup, rep, budget, args.timeout * 60, args.start)
        except Exception as error:  # one broken run must not end the others
            print(f"{setup.name} {case.id} #{rep}: {error}", flush=True)
            return
        if r is None:
            print(f"{setup.name} {case.id} #{rep}: not started ({budget.stopped})", flush=True)
            return
        shown = (
            f"{r['avoided']}/{r['defects']} works={r['works']}"
            if "score" in r
            else r.get("final", "")[:150]
        )
        used = " ".join(f"{k}={v:.0%}" for k, v in budget.used.items())
        print(f"{setup.name} {case.id} #{rep}: {r['status']} {shown} {r['minutes']}min "
              f"${r.get('cost_usd') or 0:.2f} {used}", flush=True)  # fmt: skip

    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(go, jobs))
    return cmd_report(args)


def load_results() -> list[dict[str, Any]]:
    found = [json.loads(p.read_text()) for p in sorted(RUNS.glob("*/result.json"))]
    return [{"start": "base", **r} for r in found]


def cmd_regrade(args: argparse.Namespace) -> int:
    for path in sorted(RUNS.glob("*/result.json")):
        r = json.loads(path.read_text())
        if args.case and r["case"] not in args.case:
            continue
        r.update(grade(load_case(r["case"]), path.parent))
        r["leaks"] = leaks(path.parent)
        path.write_text(json.dumps(r, indent=1))
        shutil.rmtree(path.parent / "tree" / ".venv", ignore_errors=True)
        print(
            f"{r['setup']} {r['case']} #{r['rep']}: {r['avoided']}/{r['defects']} works={r['works']}"
        )
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    """Have a blinded reviewer look at finished runs, and count what it finds."""
    outs = [p.parent for p in sorted(RUNS.glob("*/result.json"))]
    outs = [o for o in outs if not args.setup or o.name.split("--")[0] in args.setup]
    outs = [o for o in outs if not args.case or o.name.split("--")[1] in args.case]
    random.Random(7).shuffle(outs)
    budget = Budget(1)

    def go(out: Path) -> None:
        try:
            found = review_run(out, budget)
        except Exception as error:  # one failed review must not end the others
            print(f"{out.name}: {error}", flush=True)
            return
        if found:
            print(out.name, [f["severity"] for f in found["findings"]], flush=True)

    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(go, outs))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    rows = load_results()
    if getattr(args, "split", None) not in (None, "all"):
        rows = [r for r in rows if r["split"] == args.split]
    rows = [r for r in rows if r["start"] == args.start]
    if args.setup:
        rows = [r for r in rows if r["setup"] in args.setup]
    if args.case:
        rows = [r for r in rows if r["case"] in args.case]
    void = [r for r in rows if r["leaks"]]
    rows = [r for r in rows if not r["leaks"]]
    setups = sorted({r["setup"] for r in rows}, key=lambda s: (s != "current", s))
    cell: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        cell[r["case"], r["setup"]].append(r)
    print("| Case | " + " | ".join(setups) + " |\n|---|" + "---|" * len(setups))
    for case in sorted({r["case"] for r in rows}):
        shown = [
            " ".join(f"{r['avoided']}/{r['defects']}" if r["works"] else "✗" for r in cell[case, s])
            for s in setups
        ]
        print(f"| {case} | " + " | ".join(shown) + " |")

    def line(name: str, value: Any) -> None:
        print(
            f"| **{name}** | "
            + " | ".join(value([r for r in rows if r["setup"] == s]) for s in setups)
            + " |"
        )

    def per_case(rs: list[dict[str, Any]]) -> str:
        by = defaultdict(list)
        for r in rs:
            by[r["case"]].append(r["score"])
        return f"{100 * sum(sum(v) / len(v) for v in by.values()) / len(by):.0f}"

    line("Score (0-100)", per_case)
    line("Runs", lambda rs: str(len(rs)))
    line("Broke existing tests", lambda rs: str(sum(bool(r["broke"]) for r in rs)))
    line("Changed the test setup", lambda rs: str(sum(bool(r.get("test_setup")) for r in rs)))
    line("Timed out", lambda rs: str(sum(r["status"] == "timeout" for r in rs)))

    def reviewed(rs: list[dict[str, Any]]) -> str:
        files = [
            RUNS / run_name(r["setup"], r["case"], r["rep"], r["start"]) / "review.json" for r in rs
        ]
        counts = [
            sum(f["severity"] != "nit" for f in json.loads(p.read_text())["findings"])
            for p in files
            if p.exists()
        ]
        return f"{sum(counts) / len(counts):.1f} ({len(counts)})" if counts else "-"

    line("Blind review: findings per run above a nit (runs)", reviewed)
    line("Minutes, mean", lambda rs: f"{sum(r['minutes'] for r in rs) / len(rs):.0f}")
    line("API price, mean", lambda rs: f"${sum(r['cost_usd'] or 0 for r in rs) / len(rs):.2f}")
    if void:
        print(
            f"\nLeft out, may have seen the answer: {[(r['setup'], r['case'], r['rep']) for r in void]}"
        )
    if args.checks:
        print("\n| Check | " + " | ".join(setups) + " |\n|---|" + "---|" * len(setups))
        for case_id in sorted({r["case"] for r in rows}):
            for name in load_case(case_id).checks:
                got = []
                for s in setups:
                    rs = cell[case_id, s]
                    got.append(f"{sum(r['checks'].get(name) == 'pass' for r in rs)}/{len(rs)}")
                print(f"| {case_id} · {name} | " + " | ".join(got) + " |")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, function in (
        ("verify", cmd_verify),
        ("run", cmd_run),
        ("regrade", cmd_regrade),
        ("review", cmd_review),
        ("report", cmd_report),
    ):
        p = sub.add_parser(name, help=(function.__doc__ or "").split("\n")[0])
        p.set_defaults(function=function)
        p.add_argument("--case", nargs="*", default=[])
        p.add_argument("--jobs", type=int, default=6 if name == "run" else 2)
        if name == "review":
            p.add_argument("--setup", nargs="*", default=[])
        if name in ("run", "report"):
            p.add_argument("--setup", nargs="*", default=["current"] if name == "run" else [])
            p.add_argument(
                "--split",
                choices=["tune", "holdout", "all"],
                default="tune" if name == "run" else "all",
            )
            p.add_argument(
                "--start",
                choices=["base", "shipped"],
                default="base",
                help="shipped: begin at the original finished work and do only the last step",
            )
            p.add_argument("--checks", action="store_true", help="also show each check")
        if name == "run":
            p.add_argument("--reps", type=int, default=2)
            p.add_argument("--timeout", type=int, default=45, help="minutes per run")
            p.add_argument(
                "--stop-at", type=float, default=0.92, help="stop when a usage window is this full"
            )
    args = parser.parse_args()
    return args.function(args)


if __name__ == "__main__":
    sys.exit(main())
