"""`botrbac hooks install claude-code`: run `botrbac check` before every tool call.

Writes a PreToolUse hook into Claude Code's settings (the project's
.claude/settings.json, or ~/.claude/settings.json with --user), keeping everything else
in the file and a backup of it. Running it twice changes nothing. UserPromptSubmit,
PostToolUse and PostToolUseFailure hooks run the same command, which records the
prompt and each call's outcome there and never blocks.
"""

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

from . import __version__, state
from .coverage import backup_file, installed_command, write_atomic

# Claude Code hook event -> its matcher (None: the event takes none). All run the same
# `botrbac check`, which reads the event from the payload: PreToolUse checks the call;
# the others only record (the prompt, the call's outcome) and never block.
EVENTS: dict[str, str | None] = {
    "PreToolUse": "*",
    "UserPromptSubmit": None,
    "PostToolUse": "*",
    "PostToolUseFailure": "*",
}


def hook_command(block_unguarded: bool, agent: str = "claude-code") -> str:
    """The hook's command line, for any agent (agents.py uses it too). It names botrbac's
    folder with --home, so an inherited BOTRBAC_HOME cannot redirect the check."""
    parts = [*installed_command(), "check", "--agent", agent]
    if block_unguarded:
        parts.append("--block-unguarded")
    return " ".join(shlex.quote(p) for p in parts)


def _ours(entry: Any) -> bool:
    """A hook entry this command added: it runs botrbac's own `check --agent`."""
    if not isinstance(entry, dict):
        return False
    for hook in entry.get("hooks") or []:
        if not isinstance(hook, dict):
            continue
        try:
            parts = shlex.split(str(hook.get("command", "")))
        except ValueError:
            continue
        runs_botrbac = bool(parts) and (
            Path(parts[0]).name == "botrbac"
            or parts[1:3] == ["-m", "botrbac_cli"]
            or parts[1:4] == ["-P", "-m", "botrbac_cli"]
        )
        if runs_botrbac and "check" in parts and "--agent" in parts:
            return True
    return False


def remove_claude_code(path: Path) -> dict[str, Any]:
    """Take out the hooks `install_claude_code` added, leaving everything else."""
    if not path.exists():
        return {"file": str(path), "backup": None, "changed": False}
    before = path.read_text()
    try:
        data = json.loads(before or "{}")
    except ValueError as exc:
        raise ValueError(f"{path} is not valid JSON; it was left as it is") from exc
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return {"file": str(path), "backup": None, "changed": False}
    changed = False
    for event in EVENTS:
        existing = hooks.get(event)
        if not isinstance(existing, list) or not any(_ours(e) for e in existing):
            continue
        changed = True
        kept = [e for e in existing if not _ours(e)]
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not changed:
        return {"file": str(path), "backup": None, "changed": False}
    if not hooks:
        del data["hooks"]
    backup = backup_file(path)
    write_atomic(path, json.dumps(data, indent=2) + "\n")
    return {"file": str(path), "backup": backup, "changed": True}


def install_claude_code(path: Path, block_unguarded: bool = True) -> dict[str, Any]:
    """Add (or update) the hooks. Writes, and backs up, only when something changes."""
    data: dict[str, Any] = {}
    before = None
    if path.exists():
        before = path.read_text()
        try:
            data = json.loads(before or "{}")
        except ValueError as exc:
            raise ValueError(f"{path} is not valid JSON; it was left as it is") from exc
        if not isinstance(data, dict):
            raise ValueError(f"{path} is not a JSON object; it was left as it is")
    hooks = data.setdefault("hooks", {})
    odd = not isinstance(hooks, dict) or any(
        not isinstance(hooks.get(event) or [], list) for event in EVENTS
    )
    if odd:
        raise ValueError(
            f"{path} has a hooks section botrbac does not understand; it was left as it is"
        )
    command = {"type": "command", "command": hook_command(block_unguarded)}
    for event, matcher in EVENTS.items():
        entries = [e for e in hooks.get(event) or [] if not _ours(e)]
        entry: dict[str, Any] = {"matcher": matcher} if matcher is not None else {}
        entry["hooks"] = [dict(command)]
        entries.append(entry)
        hooks[event] = entries
    text = json.dumps(data, indent=2) + "\n"
    if before is not None and json.loads(before or "{}") == data:
        return {"file": str(path), "backup": None, "changed": False}
    backup = backup_file(path) if before is not None else None
    write_atomic(path, text)
    return {"file": str(path), "backup": backup, "changed": True}


# ---- is the hook still there? -----------------------------------------------------


def claude_code_settings_files(cwd: Path | None = None) -> list[Path]:
    """Every Claude Code settings file that can hold (or switch off) hooks here."""
    here = cwd or Path.cwd()
    home = Path.home() / ".claude"
    return [
        home / "settings.json",
        home / "settings.local.json",
        here / ".claude" / "settings.json",
        here / ".claude" / "settings.local.json",
    ]


def claude_code_hook_status(cwd: Path | None = None) -> str:
    """ "installed", "missing" or "disabled" (hooks switched off with disableAllHooks)."""
    found = False
    for path in claude_code_settings_files(cwd):
        try:
            data = json.loads(path.read_text() or "{}")
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("disableAllHooks") is True:
            return "disabled"
        hooks = data.get("hooks")
        entries = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
        if isinstance(entries, list) and any(_ours(e) for e in entries):
            found = True
    return "installed" if found else "missing"


def expect_hook(agent: str, expected: bool) -> None:
    """Remember that this computer should have the hook, so doctor and the website can
    say when it goes missing. Uninstalling with `hooks remove` clears it."""
    data = state.read_json("state.json", {}) or {}
    agents = set(data.get("hooks_expected") or [])
    agents = agents | {agent} if expected else agents - {agent}
    data["hooks_expected"] = sorted(agents)
    state.write_json("state.json", data)


def hook_report(cwd: Path | None = None) -> dict[str, str]:
    """{agent: status} for every agent botrbac installed a hook for."""
    data = state.read_json("state.json", {})
    expected = data.get("hooks_expected") if isinstance(data, dict) else None
    report: dict[str, str] = {}
    for agent in expected if isinstance(expected, list) else []:
        if agent == "claude-code":
            report[agent] = claude_code_hook_status(cwd)
        else:
            from .agents import OTHER_AGENTS, hook_status

            if agent in OTHER_AGENTS:
                report[agent] = hook_status(agent, cwd)
    return report


def _launcher(parts: list[str]) -> list[str]:
    """The words of a hook command that start botrbac (`/x/bin/botrbac`, or `python -P -m
    botrbac_cli`), without `--home`, `check` and what follows."""
    for i, part in enumerate(parts):
        if part in ("check", "--home") or part.startswith("--home="):
            return parts[:i]
    return parts


def hook_launchers(cwd: Path | None = None) -> list[list[str]]:
    """The programs the installed Claude Code hooks start, and the one botrbac would
    write into a hook today (other agents' hooks get that one too)."""
    from .shell import botrbac_command

    found = [botrbac_command()]
    for path in claude_code_settings_files(cwd):
        try:
            data = json.loads(path.read_text() or "{}")
        except (OSError, ValueError):
            continue
        hooks = data.get("hooks") if isinstance(data, dict) else None
        entries = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
        for entry in entries if isinstance(entries, list) else []:
            if not _ours(entry):
                continue
            for hook in entry.get("hooks") or []:
                try:
                    parts = _launcher(shlex.split(str(hook.get("command", ""))))
                except (ValueError, AttributeError):
                    continue
                if parts and parts not in found:
                    found.append(parts)
    return found


def launcher_lines(cwd: Path | None = None) -> tuple[list[str], int]:
    """`botrbac doctor`: whether each program the hooks start still runs this botrbac
    (`--version` answers `botrbac <this version>`). A program replaced by another one
    (or a virtual environment swapped) lets every call through. (lines, problems)"""
    lines, problems = [], 0
    for parts in hook_launchers(cwd):
        shown = " ".join(shlex.quote(p) for p in parts)
        try:
            answer = subprocess.run(  # noqa: S603 - botrbac's own program, no shell
                [*parts, "--version"], capture_output=True, text=True, timeout=30
            )
            said = answer.stdout.strip() if answer.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            said = ""
        if said == f"botrbac {__version__}":
            lines.append(f"✓ the hooks run botrbac {__version__} ({shown})")
            continue
        problems += 1
        what = f"answers {said!r}" if said else "does not run"
        lines.append(f"✗ the program the hooks run, {shown}, {what}: it is not this botrbac")
        lines.append(
            "    fix: install botrbac again the way you first did, then run botrbac doctor"
        )
    return lines, problems
