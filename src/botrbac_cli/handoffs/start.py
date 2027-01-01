"""Starting an agent on work that came from someone else.

The agent gets the lower of two roles: this computer's own (or the session it is started in),
and the handoff's, "edit" or "read". The second is a session like `botrbac run`'s, so it can
only narrow. It holds for agents whose hook asks botrbac; another program is not started.

With the sandbox set up (Docker or Podman, and its image) the agent runs in there: it sees the
new folder and nothing else of this computer, and reaches its own model and no other host. What
it says to the other side goes through this program (launcher.py).
Without it, `WITHOUT_SANDBOX` says what that means, before anything is accepted.
"""

import os
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import agents, coverage, policy, session, state
from . import brief, giveback, isolated, launcher, talk, verify
from .bundle import EDIT, READ
from .carry import Stopped
from .worktree import Repo

OWN_TOOLS = ["claude-code/*", "codex/*", "gemini/*", "cursor/*"]
LOOKS = ["claude-code/Read", "claude-code/Grep", "claude-code/Glob", "claude-code/LS",
         "claude-code/ToolSearch", "gemini/read*", "gemini/glob", "gemini/list*",
         "gemini/search*", "gemini/grep*", "cursor/Read"]  # fmt: skip
ROLES: dict[str, dict[str, Any]] = {
    EDIT: {"id": "handoff-edit", "name": "Handoff, may edit", "patterns": OWN_TOOLS},
    READ: {"id": "handoff-read", "name": "Handoff, look only", "patterns": LOOKS},
}
PROGRAMS = {"claude": "claude-code", "codex": "codex", "gemini": "gemini", "cursor-agent": "cursor"}
# The tools with which each agent changes a file, as its hook names them.
_CHANGES = {
    "claude-code": ("Edit", "Write"),
    "codex": ("apply_patch",),
    "gemini": ("replace", "write_file"),
    "cursor": ("Write",),
}
# In the sandbox: the one key each agent's model takes, and the one host it goes to.
_MODEL = {
    "claude-code": ("ANTHROPIC_API_KEY", "api.anthropic.com"),
    "codex": ("OPENAI_API_KEY", "api.openai.com"),
    "gemini": ("GEMINI_API_KEY", "generativelanguage.googleapis.com"),
}
WITHOUT_SANDBOX = (
    "Not in the sandbox: what the agent runs, and what this code runs in tests or builds, runs "
    "as you. It can read your other files and use your network and logins. The role stops the "
    "agent's tools, not a program that they start."
)


def agent_of(command: list[str]) -> str:
    """Which agent `command` starts. Stopped for a program that no role covers."""
    agent = PROGRAMS.get(Path(command[0]).name)
    if agent is None:
        raise Stopped(
            f"botrbac can start {', '.join(PROGRAMS)} on a handoff. It has no hook in "
            f"{Path(command[0]).name}, so no role would hold there. Leave out the part after -- "
            "to get the folder, and start it yourself."
        )
    return agent


def without_sandbox(agent: str) -> str:
    """Why the sandbox cannot be used for this agent here, or ""."""
    if not verify.sandbox_ready():
        return "Docker or Podman with botrbac's image is not set up here"
    if agent not in _MODEL:
        return f"there is no way to sign {agent} in there"
    if not os.environ.get(_MODEL[agent][0]):
        return f"${_MODEL[agent][0]} is not set, and the agent's own login stays outside it"
    return ""


def needs_hook(agent: str, folder: Path, may_add: Callable[[str], bool]) -> None:
    """Stopped unless this agent asks botrbac before each tool: the role needs that.
    `may_add` asks the person, if there is one, whether to put the hook in now."""
    status = agents.any_hook_status(agent, folder)
    if status == "disabled":
        raise Stopped(
            f"hooks are switched off in {agent}, so the handoff's role would not hold. Take "
            "disableAllHooks out of its settings, then accept again"
        )
    if status == "installed":
        return
    # MCP tools outside the gateway are checked against the role too, not all blocked.
    line = ["hooks", "install", agent, "--user", "--allow-unguarded"]
    said = shlex.join(["botrbac", *line])
    missing = f"botrbac's hook is not in {agent}, so the handoff's role would not hold"
    if may_add(f"{missing}.\nThis puts it in, for every project of yours: {said}"):
        from .. import main

        main.main(line)
        if agents.any_hook_status(agent, folder) == "installed":
            return
    raise Stopped(f"{missing}. Run: {said}\nThen accept again")


def only_looks(agent: str) -> bool:
    """Whether the role of this computer (or session) keeps the agent from changing any file."""
    decide = policy.Enforcer().decide
    return not any(decide(f"{agent}/{tool}").allowed for tool in _CHANGES[agent])


def with_prompt(agent: str, command: list[str], prompt: str) -> list[str]:
    return [*command, *(["--prompt-interactive"] if agent == "gemini" else []), prompt]


# In the record, where the prompt was: our server can open what "Record commands" keeps.
NOT_RECORDED = "[the brief is not recorded]"


def sandbox_args(handoff_id: str, agent: str, may: str, folder: Path) -> list[str]:
    """`botrbac vm run …` for this handoff. Its rules are written to botrbac's own folder."""
    key, host = _MODEL[agent]
    rules = state.home() / "handoffs" / f"{handoff_id}.rules"
    rules.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    may_do = "read" if may == READ else "write"
    coverage.write_atomic(rules, f"fs/{may_do}:**\nnet/allow:{host}\n")
    return ["vm", "run", "--rules", str(rules), "--folder", str(folder), "--network", "rules",
            "--use-role", "--secret", f"{key}={host}"]  # fmt: skip


def start(
    handoff_id: str,
    may: str,
    folder: Path,
    command: list[str],
    api: Any,
    sandboxed: bool,
    cli: Callable[[list[str]], int],
) -> int:
    """`command` ends with the prompt (with_prompt)."""
    agent = agent_of(command)
    if sandboxed:
        return _in_sandbox(handoff_id, may, folder, command, api, agent, cli)
    role = ROLES[may]
    recorded = [*command[:-1], NOT_RECORDED]
    with isolated.outside(api, handoff_id):
        return session.run(
            str(role["name"]), command, agent, api, role=role, cwd=folder, recorded=recorded
        )


def _in_sandbox(
    handoff_id: str,
    may: str,
    folder: Path,
    command: list[str],
    api: Any,
    agent: str,
    cli: Callable[[list[str]], int],
) -> int:
    run, repo = isolated.name(), Repo.at(folder)  # before an agent can change the folder
    stopped: list[str] = []

    def give_back(asked: dict[str, Any]) -> str:
        stopped.clear()
        try:
            return giveback.for_agent(api, handoff_id, run, repo, folder, asked)
        except Exception as exc:
            stopped.append(str(exc))  # the agent has the screen: said when it is done
            raise

    def answer(asked: dict[str, Any]) -> dict[str, Any]:
        return talk.on_behalf(api, handoff_id, asked, run, give_back)

    with launcher.serving(answer) as shared:
        args = [*sandbox_args(handoff_id, agent, may, folder), "--talk", str(shared)]
        with isolated.watched(api, handoff_id, folder, shared, run) as ready:
            code = cli([*args, "--ready", str(ready), "--", *command])
    for why in stopped:
        print(f"The agent asked to send the work back. Nothing was sent:\n{brief.theirs(why)}",
              file=sys.stderr)  # fmt: skip
    return code
