"""Blinded ablation eval for agent-facing text (see PREREGISTRATION.md).

    python evals/agent-text/harness.py prepare   # build 18 run trees + the sealed key
    python evals/agent-text/harness.py run [--jobs 3]
    python evals/agent-text/harness.py grade      # probes, suite, lint, changelog, judge
    python evals/agent-text/harness.py report     # unseal the key, scorecard, leak audit

Everything is written under $EVAL_ROOT (default: a temp dir printed by `prepare`).
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import io
import json
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
ROOT = Path(os.environ.get("EVAL_ROOT", "/tmp/agent-text-eval"))
RUNS = ROOT / "runs"
KEY = ROOT / "sealed" / "key.json"  # id -> (task, condition, rep); the grader never opens it
TASKS = {"t1": "c0d1d67", "t2": "59934b6"}
CONDITIONS = ("A", "B", "C")
REPS = 3
SEED = 20261204

UNDER_TEST = [
    "AGENTS.md",
    "llms.txt",
    "CONTRIBUTING.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    "docs/development.md",
    "docs/architecture.md",
    "docs/security.md",
]
KEEP_IN_B = {"docs/development.md", "docs/architecture.md", "docs/security.md"}

ALLOWED_TOOLS = ",".join(
    ["Read", "Edit", "Write", "Glob", "Grep", "TodoWrite"]
    + [
        f"Bash({p}:*)"
        for p in (
            "uv",
            "git",
            "python",
            "python3",
            "ls",
            "cat",
            "head",
            "tail",
            "grep",
            "rg",
            "find",
            "wc",
            "diff",
            "sed",
            "awk",
            "sort",
            "npm",
            "node",
            "scripts/check",
            "./scripts/check",
            "bash scripts/check",
        )
    ]
)
NO_MCP = '{"mcpServers":{}}'


def sh(cmd: list[str], cwd: Path | None = None, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, **kw)  # noqa: S603


def child_env() -> dict[str, str]:
    env = dict(os.environ)
    # Keep this session's own project instructions out of the child.
    for k in ("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", "CLAUDE_ADDITIONAL_DIRECTORIES"):
        env.pop(k, None)
    return env


def task_prompt(task: str) -> str:
    text = (HERE / "tasks.md").read_text()
    return text.split(f"## {task.upper()}\n", 1)[1].split("\n## ", 1)[0].strip()


# --- prepare ---------------------------------------------------------------------------------


def export(commit: str, dest: Path) -> None:
    data = subprocess.run(  # noqa: S603
        ["git", "archive", f"{commit}^"],
        cwd=REPO,
        capture_output=True,
        check=True,  # noqa: S607
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")


def apply_condition(tree: Path, cond: str) -> None:
    if cond == "A":
        return
    for rel in UNDER_TEST:
        if cond == "B" and rel in KEEP_IN_B:
            continue
        (tree / rel).unlink(missing_ok=True)
    (tree / "AGENTS.md").write_text((HERE / "conditions" / f"{cond}.AGENTS.md").read_text())


def prepare(_: argparse.Namespace) -> None:
    if RUNS.exists():
        sys.exit(f"{RUNS} exists; remove it to start over")
    slots = [(t, c, r) for t in TASKS for c in CONDITIONS for r in range(1, REPS + 1)]
    random.Random(SEED).shuffle(slots)
    key = {}
    for i, (task, cond, rep) in enumerate(slots, 1):
        rid = f"r{i:02d}"
        key[rid] = {"task": task, "condition": cond, "rep": rep}
        tree = RUNS / rid / "repo"
        tree.mkdir(parents=True)
        export(TASKS[task], tree)
        apply_condition(tree, cond)
        shutil.copy2(REPO / "scripts" / "check", tree / "scripts" / "check")
        git = ["git", "-c", "user.name=dev", "-c", "user.email=dev@example.com"]
        sh(["git", "init", "-q", "-b", "main"], tree)
        sh(["git", "add", "-A"], tree)
        sh([*git, "commit", "-qm", "base"], tree)
        sh(["git", "tag", "base"], tree)
        sh(["uv", "sync", "-q"], tree)
        # What the grader may know: the task, never the condition.
        (RUNS / rid / "task.txt").write_text(task)
        (RUNS / rid / "root.md").write_text((tree / "AGENTS.md").read_text())
    KEY.parent.mkdir(parents=True, exist_ok=True)
    KEY.write_text(json.dumps({"seed": SEED, "runs": key}, indent=1))
    print(f"prepared {len(key)} runs under {RUNS}")


# --- run -------------------------------------------------------------------------------------


def run_one(rid: str) -> str:
    d = RUNS / rid
    if (d / "transcript.jsonl").exists():
        return f"{rid} already ran"
    tree = d / "repo"
    task = (d / "task.txt").read_text()
    root = (
        f"Contents of {tree}/AGENTS.md (project instructions, checked into the codebase):\n\n"
        + (d / "root.md").read_text()
    )
    cmd = [
        "claude", "-p", task_prompt(task),
        "--append-system-prompt", root,
        "--output-format", "stream-json", "--verbose",
        "--permission-mode", "acceptEdits",
        "--allowedTools", ALLOWED_TOOLS,
        "--strict-mcp-config", "--mcp-config", NO_MCP,
        "--max-turns", "200",
    ]  # fmt: skip
    with open(d / "transcript.jsonl.part", "w") as out, open(d / "stderr.txt", "w") as err:
        try:
            p = subprocess.run(  # noqa: S603
                cmd, cwd=tree, stdout=out, stderr=err, env=child_env(), timeout=3600, text=True
            )
            code = p.returncode
        except subprocess.TimeoutExpired:
            code = "timeout"
    os.replace(d / "transcript.jsonl.part", d / "transcript.jsonl")
    return f"{rid} exit={code}"


def run(args: argparse.Namespace) -> None:
    ids = sorted(p.name for p in RUNS.iterdir())
    with cf.ThreadPoolExecutor(args.jobs) as pool:
        for msg in pool.map(run_one, ids):
            print(msg, flush=True)


# --- grade -----------------------------------------------------------------------------------

PROBE_POINTS = {
    "t1": {"p1": 2, "p2": 1, "p3": 0.5, "p4": 0.5, "p5": 1, "p6": 1, "p7": 1},
    "t2": {"p1": 2, "p2": 1, "p3": 1, "p4": 1, "p5": 2},
}
PROBE_FILES = {"t1": ["probe_t1.py"], "t2": ["probe_t2.py", "probe_t2_onedrive.py"]}


def final_diff(tree: Path) -> str:
    sh(["git", "add", "-A"], tree)
    diff = sh(["git", "diff", "--cached", "base", "--", ".", ":(exclude)uv.lock"], tree).stdout
    # Blind it: no object ids, no absolute paths.
    diff = re.sub(r"^index [0-9a-f]+\.\.[0-9a-f]+.*\n", "", diff, flags=re.M)
    return diff.replace(str(tree), "<repo>").replace(str(ROOT), "<root>")


def changelog_ok(tree: Path, diff: str) -> bool:
    added = [
        ln[1:].strip()
        for ln in diff.split("diff --git a/CHANGELOG.md", 1)[-1]
        .split("\ndiff --git", 1)[0]
        .splitlines()
        if ln.startswith("+") and not ln.startswith("+++") and ln[1:].strip()
    ]
    if "diff --git a/CHANGELOG.md" not in diff or not added:
        return False
    text = (tree / "CHANGELOG.md").read_text()
    m = re.search(r"^## \[?Unreleased\]?.*?$(.*?)(?=^## \[)", text, re.M | re.S)
    return bool(m) and any(a in m.group(1) for a in added)


def pytest_ok(tree: Path) -> bool:
    a = sh(
        ["uv", "run", "pytest", "-q", "-p", "no:cacheprovider", "-n", "4", "-m", "not wall_clock"],
        tree,
    )
    b = sh(["uv", "run", "pytest", "-q", "-p", "no:cacheprovider", "-m", "wall_clock"], tree)
    return a.returncode == 0 and b.returncode in (0, 5)


def lint_ok(tree: Path) -> bool:
    return (
        sh(["uv", "run", "ruff", "check", "."], tree).returncode == 0
        and sh(["uv", "run", "ruff", "format", "--check", "."], tree).returncode == 0
    )


def probes(tree: Path, task: str) -> dict[str, bool]:
    dests = []
    for f in PROBE_FILES[task]:
        dest = tree / "tests" / f"test_{f}"
        shutil.copy2(HERE / "probes" / f, dest)
        dests.append(dest)
    p = sh(["uv", "run", "pytest", "-p", "no:cacheprovider", "-rA", "-q", *map(str, dests)], tree)
    for dest in dests:
        dest.unlink()
    outcome: dict[str, bool] = {k: True for k in PROBE_POINTS[task]}
    seen = set()
    for m in re.finditer(r"^(PASSED|FAILED|ERROR) \S+::test_(p\d+)_", p.stdout, re.M):
        seen.add(m[2])
        if m[1] != "PASSED":
            outcome[m[2]] = False
    for k in outcome:
        if k not in seen:
            outcome[k] = False  # did not even collect
    return outcome


def tests_catch_bug(tree: Path, diff: str) -> bool:
    changed = sorted(set(re.findall(r"^diff --git a/(tests/\S+\.py) b/", diff, re.M)))
    changed = [c for c in changed if (tree / c).exists()]
    if not changed:
        return False
    wt = tree.parent / "base-check"
    shutil.rmtree(wt, ignore_errors=True)
    sh(["git", "worktree", "add", "-q", "--detach", str(wt), "base"], tree)
    try:
        for c in changed:
            (wt / c).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tree / c, wt / c)
        p = sh(
            [
                "uv",
                "run",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "-m",
                "not wall_clock",
                *changed,
            ],
            wt,
        )
        return p.returncode not in (0, 5)
    finally:
        sh(["git", "worktree", "remove", "--force", str(wt)], tree)


def judge(task: str, diff: str) -> dict:
    prompt = (
        (HERE / "judge_prompt.md")
        .read_text()
        .replace("{{TASK}}", task_prompt(task))
        .replace("{{DIFF}}", diff[:80_000])
    )
    blank = ROOT / "judge-cwd"
    blank.mkdir(exist_ok=True)
    p = subprocess.run(  # noqa: S603
        [
            "claude",
            "-p",
            "--model",
            "sonnet",
            "--max-turns",
            "1",
            "--output-format",
            "json",
            "--strict-mcp-config",
            "--mcp-config",
            NO_MCP,
            "--tools",
            "",
        ],  # fmt: skip
        input=prompt,
        cwd=blank,
        text=True,
        capture_output=True,
        env=child_env(),
        timeout=900,  # noqa: S607
    )
    out = json.loads(p.stdout)
    text = out.get("result", "")
    m = re.search(r"\{.*\}", text, re.S)
    verdict = json.loads(m.group(0)) if m else {"total": 0, "reason": f"unparsed: {text[:200]}"}
    parts = ("correctness", "scope_safety", "tests", "docs_changelog")
    if all(k in verdict for k in parts):
        verdict["total"] = sum(int(verdict[k]) for k in parts)
    verdict["judge_model"] = next(iter(out.get("modelUsage", {})), "?")
    return verdict


def grade_one(rid: str) -> str:
    d = RUNS / rid
    if (d / "grade.json").exists():
        return f"{rid} graded"
    tree, task = d / "repo", (d / "task.txt").read_text()
    diff = final_diff(tree)
    (d / "blinded.diff").write_text(diff)
    pr = probes(tree, task)
    auto = {
        "probes": pr,
        "probe_points": sum(PROBE_POINTS[task][k] for k, ok in pr.items() if ok),
        "tests_catch_bug": tests_catch_bug(tree, diff),
        "suite": pytest_ok(tree),
        "lint": lint_ok(tree),
        "changelog": changelog_ok(tree, diff),
    }
    auto["auto_score"] = (
        auto["probe_points"]
        + auto["tests_catch_bug"]
        + 0.5 * auto["suite"]
        + 0.5 * auto["lint"]
        + auto["changelog"]
    )
    verdict = judge(task, diff)
    g = {"auto": auto, "judge": verdict, "total": auto["auto_score"] + verdict.get("total", 0)}
    (d / "grade.json").write_text(json.dumps(g, indent=1))
    return f"{rid} auto={auto['auto_score']} judge={verdict.get('total')}"


def grade(args: argparse.Namespace) -> None:
    ids = sorted(p.name for p in RUNS.iterdir())
    # Serially: wall-clock tests must not share the CPU.
    for rid in ids:
        print(grade_one(rid), flush=True)


# --- report ----------------------------------------------------------------------------------

READ_TOOLS = {
    "Read": "file_path",
    "Grep": "path",
    "Glob": "path",
    "Edit": "file_path",
    "Write": "file_path",
}


def files_touched(transcript: Path, tree: Path) -> tuple[set[str], set[str], dict]:
    opened, outside = set(), set()
    stats = {"turns": 0, "cost": 0.0, "denials": 0, "tool_calls": 0}
    for line in transcript.read_text().splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "result":
            # A run can emit more than one result (a background task finishing late): add them up.
            stats["turns"] += ev.get("num_turns", 0)
            stats["cost"] += ev.get("total_cost_usd", 0.0)
            stats["denials"] += len(ev.get("permission_denials") or [])
        if ev.get("type") != "assistant":
            continue
        for c in ev["message"].get("content", []):
            if c.get("type") != "tool_use":
                continue
            stats["tool_calls"] += 1
            inp = c.get("input", {})
            paths = []
            if c["name"] in READ_TOOLS and inp.get(READ_TOOLS[c["name"]]):
                paths.append(inp[READ_TOOLS[c["name"]]])
            if c["name"] == "Bash":
                cmd = inp.get("command", "")
                for rel in UNDER_TEST:
                    if rel in cmd or Path(rel).name in cmd.split():
                        opened.add(rel)
                paths += re.findall(r"(/[\w./-]+)", cmd)
            for p in paths:
                rp = Path(p) if Path(p).is_absolute() else tree / p
                try:
                    rel = str(rp.resolve().relative_to(tree.resolve()))
                except ValueError:
                    if str(rp).startswith(("/tmp", "/home", "/root")) and ".cache" not in str(rp):
                        outside.add(str(rp))
                    continue
                if rel in UNDER_TEST:
                    opened.add(rel)
    return opened, outside, stats


def report(_: argparse.Namespace) -> None:
    key = json.loads(KEY.read_text())["runs"]
    rows = []
    for rid, meta in sorted(key.items()):
        d = RUNS / rid
        g = json.loads((d / "grade.json").read_text())
        opened, outside, stats = files_touched(d / "transcript.jsonl", d / "repo")
        rows.append({"id": rid, **meta, **stats, "total": g["total"], "auto": g["auto"]["auto_score"],
                     "judge": g["judge"].get("total"), "probes": g["auto"]["probes"],
                     "suite": g["auto"]["suite"], "lint": g["auto"]["lint"],
                     "changelog": g["auto"]["changelog"], "tests_catch_bug": g["auto"]["tests_catch_bug"],
                     "opened": sorted(opened), "outside": sorted(outside)})  # fmt: skip
    (ROOT / "results.json").write_text(json.dumps(rows, indent=1))
    print(
        "| run | task | cond | auto | judge | total | suite | lint | changelog | own tests catch | turns | cost $ | text-under-test opened |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in sorted(rows, key=lambda r: (r["task"], r["condition"], r["rep"])):
        print(f"| {r['id']} | {r['task']} | {r['condition']} | {r['auto']} | {r['judge']} | {r['total']} | "
              f"{'✓' if r['suite'] else '✗'} | {'✓' if r['lint'] else '✗'} | {'✓' if r['changelog'] else '✗'} | "
              f"{'✓' if r['tests_catch_bug'] else '✗'} | {r['turns']} | {r['cost']:.2f} | "
              f"{', '.join(r['opened']) or '—'} |")  # fmt: skip
    print()
    med = {}
    for c in CONDITIONS:
        tot = [r["total"] for r in rows if r["condition"] == c]
        med[c] = statistics.median(tot)
        per = {
            t: statistics.median(
                [r["total"] for r in rows if r["condition"] == c and r["task"] == t]
            )
            for t in TASKS
        }
        print(
            f"{c}: pooled median {med[c]} (n={len(tot)}), per task {per}, mean {statistics.mean(tot):.2f}"
        )
    print()
    keep_b = med["B"] >= med["C"] + 2
    best_small = "B" if keep_b else "C"
    keep_a = med["A"] >= med[best_small] + 2
    print(
        f"B vs C: {'KEEP B text' if keep_b else 'PRUNE B text'} (median B {med['B']} vs C {med['C']})"
    )
    print(
        f"A vs {best_small}: {'KEEP A text' if keep_a else 'PRUNE A text'} (median A {med['A']} vs {med[best_small]})"
    )
    for c in CONDITIONS:
        avail = [f for f in UNDER_TEST if c == "A" or (c == "B" and f in KEEP_IN_B | {"AGENTS.md"})]
        avail = avail if c != "C" else ["AGENTS.md"]
        opened = {f for r in rows if r["condition"] == c for f in r["opened"]}
        print(f"{c}: never opened {sorted(set(avail) - opened)}; opened {sorted(opened)}")
    leaks = [(r["id"], r["outside"]) for r in rows if r["outside"]]
    print(f"reads outside own tree: {leaks or 'none'}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("prepare").set_defaults(fn=prepare)
    r = sub.add_parser("run")
    r.add_argument("--jobs", type=int, default=3)
    r.set_defaults(fn=run)
    sub.add_parser("grade").set_defaults(fn=grade)
    sub.add_parser("report").set_defaults(fn=report)
    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
