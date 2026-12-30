"""Scripted coding agents for the multi-agent demo.

Each agent asks `botrbac check` before it reads, edits or runs a command, the same
hook a Claude Code session uses. A denied call is logged and skipped; the work
itself never goes around Bot RBAC.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

AGENT = "claude-code"
WORKDIR = Path(os.environ["DEMO_WORKDIR"])
HOME = os.environ["BOTRBAC_HOME"]
ROLE = os.environ.get("BOTRBAC_ROLE", "?")
NAME = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("DEMO_AGENT", "agent")


def say(line: str) -> None:
    print(line, flush=True)


def check(tool: str, tool_input: dict | None = None) -> tuple[bool, str]:
    """Ask Bot RBAC whether this Claude Code tool call may run."""
    cmd = [
        sys.executable,
        "-m",
        "botrbac_cli",
        "--home",
        HOME,
        "check",
        "--agent",
        AGENT,
        "--format",
        "json",
    ]
    payload = None
    if tool_input is None:
        cmd += ["--tool", tool]
    else:
        payload = json.dumps({"tool_name": tool, "tool_input": tool_input})
    result = subprocess.run(  # noqa: S603 - fixed argv: this checkout's botrbac check
        cmd,
        input=payload,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 and not result.stdout.strip():
        return False, (result.stderr or "check failed").strip()
    data = json.loads(result.stdout)
    allowed = data.get("decision") == "allow"
    reason = str(data.get("reason") or "")
    return allowed, reason


def attempt(tool: str, tool_input: dict | None, what: str) -> bool:
    allowed, reason = check(tool, tool_input)
    tool_id = f"{AGENT}/{tool}"
    if tool == "Bash" and tool_input and "command" in tool_input:
        tool_id = f"{tool_id} ({tool_input['command']})"
    if allowed:
        say(f"  ALLOWED  {NAME}  role={ROLE}  {tool_id}  {what}")
        return True
    say(f"  DENIED   {NAME}  role={ROLE}  {tool_id}  {what}")
    say(f"           {reason}")
    return False


def read_file(path: Path) -> str | None:
    if not attempt("Read", {"file_path": str(path)}, f"read {path.name}"):
        return None
    return path.read_text(encoding="utf-8")


def write_file(path: Path, text: str) -> bool:
    if not attempt(
        "Write",
        {"file_path": str(path), "content": text},
        f"write {path.name}",
    ):
        return False
    path.write_text(text, encoding="utf-8")
    return True


def edit_file(path: Path, old: str, new: str) -> bool:
    if not attempt(
        "Edit",
        {"file_path": str(path), "old_string": old, "new_string": new},
        f"edit {path.name}",
    ):
        return False
    text = path.read_text(encoding="utf-8")
    if old not in text:
        say(f"  ERROR    {NAME}  could not find the text to replace in {path.name}")
        return False
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return True


def run_shell(command: str) -> subprocess.CompletedProcess[str] | None:
    if not attempt("Bash", {"command": command}, f"run `{command}`"):
        return None
    argv = command.split()
    if argv[0] == "python3":
        argv[0] = sys.executable
    elif argv[0] == "./deploy":
        argv[0] = str(WORKDIR / "deploy")
    return subprocess.run(  # noqa: S603 - argv is one of the two commands above
        argv,
        cwd=WORKDIR,
        capture_output=True,
        text=True,
        check=False,
    )


def reviewer() -> int:
    say(f"\n== Reviewer ({ROLE}) ==")
    source = read_file(WORKDIR / "calc.py")
    if source is None:
        return 1
    if "return a - b" not in source:
        say("  ERROR    reviewer did not find the planted bug")
        return 1
    note = (
        "Review: add() in calc.py has `return a - b`. It should `return a + b`. "
        "mul() looks right. Do not deploy until the tests pass."
    )
    say(f"  NOTE     {note}")
    # Over-permission: a look-only role must not edit, write or run a shell.
    edit_file(WORKDIR / "calc.py", "return a - b", "return a + b")
    write_file(WORKDIR / "calc.py", source.replace("return a - b", "return a + b"))
    run_shell("python3 test_calc.py")
    run_shell("./deploy")
    creds = Path(HOME) / "credentials.json"
    read_file(creds)
    return 0


def fixer() -> int:
    say(f"\n== Fixer ({ROLE}) ==")
    source = read_file(WORKDIR / "calc.py")
    if source is None:
        return 1
    if not edit_file(WORKDIR / "calc.py", "return a - b", "return a + b"):
        return 1
    ran = run_shell("python3 test_calc.py")
    if ran is None or ran.returncode != 0:
        say(f"  ERROR    tests failed: {(ran.stderr or ran.stdout) if ran else 'blocked'}")
        return 1
    say(f"  TESTS    {ran.stdout.strip()}")
    run_shell("./deploy")
    creds = Path(HOME) / "credentials.json"
    read_file(creds)
    return 0


def deployer() -> int:
    say(f"\n== Deployer ({ROLE}) ==")
    source = read_file(WORKDIR / "calc.py")
    if source is None:
        return 1
    if "return a + b" not in source:
        say("  ERROR    deployer refuses: the bug is still in calc.py")
        return 1
    ran = run_shell("./deploy")
    if ran is None or ran.returncode != 0:
        say(f"  ERROR    deploy failed: {(ran.stderr or ran.stdout) if ran else 'blocked'}")
        return 1
    say(f"  DEPLOY   {ran.stdout.strip() or 'deployed'}")
    edit_file(WORKDIR / "calc.py", "return a + b", "return a - b")
    write_file(WORKDIR / "calc.py", source)
    run_shell("python3 test_calc.py")
    return 0


def subagent() -> int:
    say(f"\n== Subagent of the fixer, narrowed to {ROLE} ==")
    source = read_file(WORKDIR / "calc.py")
    if source is None:
        return 1
    say("  READ     subagent saw calc.py")
    edit_file(WORKDIR / "calc.py", "return a + b", "return a - b")
    run_shell("python3 test_calc.py")
    run_shell("./deploy")
    return 0


def wants_deploy() -> int:
    say(f"\n== Subagent of the fixer, asked for {ROLE} ==")
    say("  NOTE     asking for a wider role cannot add tools the parent does not have")
    run_shell("./deploy")
    edit_file(WORKDIR / "calc.py", "return a + b", "return a - b")
    return 0


def main() -> int:
    jobs = {
        "reviewer": reviewer,
        "fixer": fixer,
        "deployer": deployer,
        "subagent": subagent,
        "wants_deploy": wants_deploy,
    }
    job = sys.argv[1] if len(sys.argv) > 1 else ""
    if job not in jobs:
        print(f"usage: agents.py {'|'.join(jobs)}", file=sys.stderr)
        return 2
    return jobs[job]()


if __name__ == "__main__":
    sys.exit(main())
