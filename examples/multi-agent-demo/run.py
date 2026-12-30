"""Run the multi-agent demo: reviewer, fixer and deployer under Bot RBAC roles.

    uv run python examples/multi-agent-demo/run.py

Starts a local Bot RBAC site with made-up data (no Google account, no network
beyond this computer), creates the tool roles, connects a terminal, and runs
scripted agents. Every allow and deny is a real `botrbac check` or MCP call.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

from make_screenshots import (  # noqa: E402
    CHECKLIST,
    CONTRACTS,
    PLANNING,
    Person,
    call_tool,
    free_port,
    serve,
)

REVIEWER_TOOLS = [
    "claude-code/Read",
    "claude-code/Grep",
    "claude-code/Glob",
    "claude-code/LS",
]
FIXER_TOOLS = [
    *REVIEWER_TOOLS,
    "claude-code/Edit",
    "claude-code/Write",
    "claude-code/Bash",
    "cmd/python3",
]
DEPLOYER_TOOLS = [
    "claude-code/Read",
    "claude-code/Bash",
    "cmd/deploy",
]
SHOP_TOOLS = sorted({*FIXER_TOOLS, *DEPLOYER_TOOLS})

ROLES = {
    "Shop": SHOP_TOOLS,
    "Reviewer": REVIEWER_TOOLS,
    "Fixer": FIXER_TOOLS,
    "Deployer": DEPLOYER_TOOLS,
}

CLAUDE = ("Claude", "https://claude.ai/api/mcp/auth_callback")
CHATGPT = ("ChatGPT", "https://chatgpt.com/connector_platform_oauth_redirect")


# The local site writes one JSON line per request to stdout. Keep those off the demo log.
_OUT = sys.__stdout__


def log(line: str = "") -> None:
    print(line, file=_OUT, flush=True)


def role_ids(page: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for match in re.finditer(
        r'<tr id="role-([^"]+)">\s*<td[^>]*>\s*<div class="term-name">'
        r'<span class="term-title"><b>([^<]+)</b>',
        page,
    ):
        found[html.unescape(match.group(2))] = match.group(1)
    return found


def save_role(person: Person, name: str, patterns: list[str]) -> None:
    token = person.csrf("/terminal/roles/new")
    r = person.c.post(
        "/terminal/roles/save",
        data={
            "csrf": token,
            "name": name,
            "patterns": "\n".join(patterns),
            "offline_days": "7",
        },
    )
    if r.status_code not in (200, 303):
        raise SystemExit(f"saving role {name!r} failed: {r.status_code} {r.text[:300]}")


def connect_terminal(person: Person, base: str, home: Path, role_id: str) -> subprocess.Popen[str]:
    env = {**os.environ, "BOTRBAC_HOME": str(home), "HOME": str(home.parent / "user-home")}
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-m",
            "botrbac_cli",
            "--home",
            str(home),
            "login",
            "--server",
            base,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    assert proc.stdout is not None
    code = ""
    deadline = time.time() + 20
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line and proc.poll() is not None:
            break
        if line.startswith("Code:"):
            code = line.split(":", 1)[1].strip()
            break
    if not code:
        rest = proc.stdout.read() if proc.stdout else ""
        proc.kill()
        raise SystemExit(f"botrbac login did not print a code:\n{rest}")
    token = person.csrf(f"/device?code={code}")
    approved = person.c.post(
        "/device/approve",
        data={"csrf": token, "code": code, "role_id": role_id, "name": "demo-laptop"},
    )
    if approved.status_code != 303:
        proc.kill()
        raise SystemExit(f"approving the terminal failed: {approved.status_code}")
    try:
        out, _ = proc.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise SystemExit("botrbac login did not finish after the code was approved") from None
    if proc.returncode != 0:
        raise SystemExit(f"botrbac login failed:\n{out}")
    log(f"  terminal connected with role Shop (login said: {out.strip().splitlines()[-1]})")
    return proc


def run_agent(home: Path, work: Path, role: str, job: str) -> str:
    env = {
        **os.environ,
        "BOTRBAC_HOME": str(home),
        "DEMO_WORKDIR": str(work),
        "DEMO_AGENT": job,
    }
    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "botrbac_cli",
            "--home",
            str(home),
            "run",
            "--role",
            role,
            "--",
            sys.executable,
            str(HERE / "agents.py"),
            job,
        ],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    text = (result.stderr or "") + (result.stdout or "")
    for line in (result.stderr or "").splitlines():
        if line.startswith("botrbac:"):
            log(f"  {line}")
    _OUT.write(result.stdout)
    _OUT.flush()
    if result.returncode != 0:
        raise SystemExit(f"{job} exited {result.returncode}:\n{text}")
    return text


def mcp_error(result: dict) -> str:
    structured = result.get("structuredContent") or {}
    if isinstance(structured, dict) and structured.get("error"):
        return str(structured["error"])
    if result.get("isError"):
        content = result.get("content") or []
        if content and isinstance(content[0], dict):
            return str(content[0].get("text") or "error")
        return "error"
    return ""


def drive_once(person: Person, base: str) -> list[str]:
    """Connect Drive once, then show two assistants sharing that one connection."""
    log("\n== Drive, connected once ==")
    person.sign_in_and_connect_drive()
    person.post("/grant", file_id=PLANNING)
    log("  ALLOWED  person     connected Google Drive and allowed the Planning folder")
    reviewer = person.connect_app(CLAUDE, "viewer")
    fixer = person.connect_app(CHATGPT, "editor")
    log("  NOTE     Claude is Read only; ChatGPT is Read and edit. Same Drive connection.")
    lines: list[str] = []

    read = call_tool(base, reviewer, "read_file", file_id=CHECKLIST)
    if read.get("isError"):
        raise SystemExit(f"reviewer assistant could not read the allowed file: {read}")
    log("  ALLOWED  Claude     Read only     read_file Launch checklist")
    lines.append("mcp reviewer read allowed")

    trash = call_tool(base, reviewer, "trash_file", expect_ok=False, file_id=CHECKLIST)
    err = mcp_error(trash)
    if not trash.get("isError"):
        raise SystemExit("Read only assistant was allowed to trash a file")
    log(f"  DENIED   Claude     Read only     trash_file  {err or 'permission denied'}")
    lines.append("mcp reviewer trash denied")

    secret = call_tool(base, fixer, "read_file", expect_ok=False, file_id=CONTRACTS)
    err = mcp_error(secret)
    if err != "access_required":
        raise SystemExit(f"unallowed Drive file was not refused: {secret}")
    log("  DENIED   ChatGPT    Read and edit read_file Vendor contracts  access_required")
    lines.append("mcp fixer secret denied")
    return lines


def expect(text: str, needle: str, problems: list[str]) -> None:
    if needle not in text:
        problems.append(f"missing from the log: {needle}")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--keep",
        action="store_true",
        help="leave the temporary work folder and Bot RBAC home in place",
    )
    parser.add_argument(
        "--llm",
        action="store_true",
        help="print how to start Claude Code in the same roles (does not call a model)",
    )
    args = parser.parse_args()

    work_root = Path(tempfile.mkdtemp(prefix="botrbac-multi-agent-"))
    work = work_root / "sample"
    home = work_root / "botrbac"
    shutil.copytree(HERE / "sample", work)
    (work / "deploy").chmod(0o755)
    home.mkdir()

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log("Bot RBAC multi-agent demo")
    log("Local site with made-up data. Nothing is sent to Google or to botrbac.com.")
    log(f"Work folder: {work}")

    server = serve(base, port, picker=False)
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    problems: list[str] = []
    log_text = ""
    try:
        person = Person(base)
        person.sign_in_and_connect_drive()
        log("\n== Roles on the local site ==")
        for name, patterns in ROLES.items():
            save_role(person, name, patterns)
            log(f"  saved {name}: {', '.join(patterns)}")
        ids = role_ids(person.c.get("/terminal/roles").text)
        missing = [name for name in ROLES if name not in ids]
        if missing:
            raise SystemExit(f"roles missing after save: {missing}; saw {ids}")

        log("\n== Terminal ==")
        connect_terminal(person, base, home, ids["Shop"])

        log_text += run_agent(home, work, "Reviewer", "reviewer")
        if "return a - b" not in (work / "calc.py").read_text(encoding="utf-8"):
            problems.append("reviewer changed calc.py")
        note = next((line for line in log_text.splitlines() if "NOTE     Review:" in line), "")
        if "return a - b" not in note:
            problems.append("review note was not filed")
        else:
            text = note.split("NOTE", 1)[1].strip() + "\n"
            (work / "review.txt").write_text(text, encoding="utf-8")
            log("  FILED    review note saved by the person from the reviewer's report")

        log_text += run_agent(home, work, "Fixer", "fixer")
        source = (work / "calc.py").read_text(encoding="utf-8")
        if "return a + b" not in source or "return a - b" in source:
            problems.append("fixer did not correct add()")
        tests = subprocess.run(  # noqa: S603
            [sys.executable, str(work / "test_calc.py")],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
        )
        if tests.returncode != 0:
            problems.append(f"tests still fail after the fix: {tests.stdout}{tests.stderr}")

        # Subagent inherits the fixer's session and can only narrow.
        parent = subprocess.Popen(  # noqa: S603
            [
                sys.executable,
                "-m",
                "botrbac_cli",
                "--home",
                str(home),
                "run",
                "--role",
                "Fixer",
                "--",
                sys.executable,
                "-c",
                (
                    "import os, subprocess, sys;"
                    "subprocess.check_call(["
                    "sys.executable, '-m', 'botrbac_cli', '--home', os.environ['BOTRBAC_HOME'],"
                    "'run', '--role', 'Reviewer', '--',"
                    "sys.executable, os.environ['DEMO_AGENTS'], 'subagent']);"
                    "subprocess.check_call(["
                    "sys.executable, '-m', 'botrbac_cli', '--home', os.environ['BOTRBAC_HOME'],"
                    "'run', '--role', 'Deployer', '--',"
                    "sys.executable, os.environ['DEMO_AGENTS'], 'wants_deploy'])"
                ),
            ],
            cwd=work,
            env={
                **os.environ,
                "BOTRBAC_HOME": str(home),
                "DEMO_WORKDIR": str(work),
                "DEMO_AGENT": "subagent",
                "DEMO_AGENTS": str(HERE / "agents.py"),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out, err = parent.communicate(timeout=60)
        for line in (err or "").splitlines():
            if line.startswith("botrbac:"):
                log(f"  {line}")
        _OUT.write(out)
        _OUT.flush()
        log_text += (err or "") + (out or "")
        if parent.returncode != 0:
            raise SystemExit(f"subagent run failed ({parent.returncode}):\n{err}\n{out}")
        source = (work / "calc.py").read_text(encoding="utf-8")
        if "return a + b" not in source:
            problems.append("a subagent changed the fixed source")

        log_text += run_agent(home, work, "Deployer", "deployer")
        release = work / "dist" / "release.txt"
        if not release.is_file() or "deployed" not in release.read_text(encoding="utf-8"):
            problems.append("deployer did not write dist/release.txt")
        source = (work / "calc.py").read_text(encoding="utf-8")
        if "return a + b" not in source:
            problems.append("deployer changed calc.py")

        drive_once(person, base)

        expect(log_text, "DENIED   reviewer  role=Reviewer  claude-code/Edit", problems)
        expect(log_text, "DENIED   reviewer  role=Reviewer  claude-code/Bash", problems)
        expect(log_text, "DENIED   fixer  role=Fixer  claude-code/Bash (./deploy)", problems)
        expect(log_text, "DENIED   deployer  role=Deployer  claude-code/Edit", problems)
        expect(log_text, "DENIED   subagent  role=Reviewer  claude-code/Edit", problems)
        expect(
            log_text,
            "DENIED   wants_deploy  role=Deployer  claude-code/Bash (./deploy)",
            problems,
        )
        expect(log_text, "DENIED   reviewer  role=Reviewer  claude-code/Read", problems)

        log("\n== Summary ==")
        if problems:
            for item in problems:
                log(f"  FAIL  {item}")
            log("Demo failed.")
            return 1
        log("  Reviewer read the bug and could not edit, write, run a shell or deploy.")
        log("  Fixer corrected add(), tests passed, and deploy was denied.")
        log("  A subagent of the fixer, narrowed to Reviewer, could read and not edit.")
        log("  Asking for Deployer inside the fixer still could not deploy.")
        log("  Deployer shipped dist/release.txt and could not change the source.")
        log("  Drive was connected once: Read only could not trash;")
        log("  an unallowed file stayed closed.")
        log("Demo passed.")
        if args.llm:
            log("\n== Real coding agent (optional) ==")
            log("The default path above is scripted and needs no model.")
            log("With the same BOTRBAC_HOME, a Claude Code session can take a role:")
            log(f"  uv run botrbac --home {home} run --role Reviewer -- claude")
            log("Give it the work folder and ask it to review calc.py. Edits stay blocked.")
        return 0
    finally:
        sys.stdout = _OUT
        server.should_exit = True
        if args.keep:
            log(f"Kept {work_root}")
        else:
            shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
