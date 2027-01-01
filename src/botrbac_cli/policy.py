"""Deciding whether a tool may run, from the policy cached on this computer.

The server's policy is cached with the time it was fetched. Without internet the cache
is used for the role's offline grace (days), then every tool is blocked until the
terminal can check in again. No cache at all also blocks everything.

The policy must carry the server's signature whenever a key is known on this computer
(credentials.json, terminal_key.json or state.json: removing it from one file does not
switch checking off), or the server is the default site, or nobody is logged in here
(no credentials.json blocks everything). Only a self-hosted server that has never sent
a key (one without ENCRYPTION_KEY) may hand out unsigned policies. A signed policy must
also be for this terminal and no older than the newest one this computer has accepted,
so an old, wider policy cannot be put back.
"""

import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from . import identity, signing, state
from .api import DEFAULT_SERVER
from .patterns import chain_allows, chain_allows_command, has_command_rules

SESSION_ENV = "BOTRBAC_SESSION"
REFRESH_AFTER = 300  # seconds before a gateway asks the server again
CLOCK_SKEW = 300


@dataclass
class Decision:
    """`role` is the role in force (the innermost `--role`, else the computer's). When a
    call is blocked, `blocker` says what kind of thing refused it, so the agent is told
    the fix that would work: "state" (no login, no usable policy, a revoked session:
    no role change helps), "terminal" (the computer's role), "session" (a `--role` this
    run was narrowed to; `blocked_by` names it) or "unreadable" (a shell command botrbac
    cannot check). `programs` is what the refusing role lets the shell run."""

    allowed: bool
    reason: str
    role: str
    blocker: str = ""
    blocked_by: str = ""
    programs: list[str] = field(default_factory=list)


_SITE_CACHE: dict[tuple[str, int], str] = {}


def site() -> str:
    """The site from login, scheme and host only, or "" when unknown. Cached per version of
    credentials.json, so a busy gateway does not read it on every denied call."""
    path = state.home() / "credentials.json"
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return ""
    if key not in _SITE_CACHE:
        creds = state.read_json("credentials.json") or {}
        server = str(creds.get("server") or "") if isinstance(creds, dict) else ""
        parts = urlsplit(server)
        ok = parts.scheme in ("https", "http") and parts.netloc
        _SITE_CACHE.clear()
        _SITE_CACHE[key] = f"{parts.scheme}://{parts.netloc}" if ok else ""
    return _SITE_CACHE[key]


def fix_hint(pattern: str) -> str:
    """What a blocked agent should tell its person: the pattern to add, and where. Names
    the site from login (scheme and host only), or the Terminal page when it is unknown."""
    address = site()
    roles = f"{address}/terminal/roles" if address else "the Terminal page"
    return (
        "This is the person's rule, not a fault to work around. If it is needed, ask them "
        f"to add {pattern} to this computer's role at {roles} (the blocked call on the "
        'site\'s Activity page has a "To allow it" link that does this, for a built-in '
        "role too), or to give the computer a wider role."
    )


def _shell_runs(programs: list[str], limit: int = 12) -> str:
    shown = ", ".join(programs[:limit])
    more = f", +{len(programs) - limit} more" if len(programs) > limit else ""
    return f"The shell here runs only: {shown}{more}. " if programs else ""


def _built_in(name: str) -> bool:
    """Whether the site says the role with this name is one of its own, which nobody edits."""
    roles = ((load_cached() or {}).get("policy") or {}).get("roles") or []
    return any(isinstance(r, dict) and r.get("builtin") and r.get("name") == name for r in roles)


def _ask_hint(request: dict[str, Any]) -> str:
    """The way to ask the person here, for a block that left a request (approvals.py)."""
    if request.get("refused"):
        return (
            "The person was asked about this very call and said no. Do not ask again or "
            "look for a way around it."
        )
    return (
        "This is the person's rule, not a fault to work around. If it is needed, ask them: "
        f"call the botrbac server's ask_permission tool with request_id {request['id']}. "
        "They can allow it just this time or add it to the role. Only if they allow it, "
        "make exactly the same call again."
    )


def blocked_text(
    what: str,
    decision: Decision,
    pattern: str | None = None,
    request: dict[str, Any] | None = None,
) -> str:
    """The whole message a blocked agent reads. `what` is the tool id; `pattern` is what
    a role would need to gain (the tool id unless given); `request` is there when the
    person can be asked through the gateway. Each kind of block gets the fix that would
    work for it, and only that one."""
    reason = decision.reason
    head = "Blocked by Bot RBAC: "
    if decision.blocker == "state":
        return (
            f"{head}{reason}. Every tool is blocked until that is fixed, whatever the "
            "role, so do not ask for a wider one. Tell the person."
        )
    if decision.blocker == "unreadable":
        return (
            f"{head}{reason}. {_shell_runs(decision.programs)}This role limits which "
            "programs the shell runs, so botrbac must be able to read the command: plain "
            "commands joined by ; && || or |, with no $(…) or backticks outside single "
            "quotes, and no loops, heredocs or subshells. A commit message may use "
            "git commit -m \"$(cat <<'EOF' … EOF\n)\" (it needs cmd/cat). Run it again "
            "in that form; no role change is needed."
        )
    said = reason if reason.startswith("running ") else f"{what} is {reason}"
    pattern = pattern or what
    if decision.blocker == "session":
        address = site()
        roles = f"{address}/terminal/roles" if address else "the Terminal page"
        change = (
            f" ({decision.blocked_by!r} is built in and cannot be changed)"
            if _built_in(decision.blocked_by)
            else f", or to add {pattern} to {decision.blocked_by!r} at {roles}"
        )
        return (
            f"{head}{said}, a role this run was narrowed to with botrbac run --role. "
            f"{_shell_runs(decision.programs)}This is the person's rule, not a fault to "
            "work around. If it is needed, ask them to start the run again with a wider "
            f"--role{change}."
        )
    fix = _ask_hint(request) if request else fix_hint(pattern)
    return f"{head}{said}. {_shell_runs(decision.programs)}{fix}"


def load_cached() -> dict[str, Any] | None:
    """policy.json, or None when it is not there or damaged (state.problem)."""
    if state.problem("policy.json"):
        return None
    data = state.read_json("policy.json")
    return data if isinstance(data, dict) and "policy" in data else None


def _damaged(name: str, what: str) -> str:
    """The reason every tool is blocked while one of botrbac's files is damaged, or ""."""
    why = state.problem(name)
    if not why:
        return ""
    return f"{what} ({name}) is damaged ({why}). {state.FIXES[name].rstrip('.')}"


# Logged in, but no role was ever fetched here (or policy.json was removed).
NO_ROLE = "no role is saved on this computer yet: run botrbac sync"
NEWEST = "policy_issued_at"  # in state.json: the newest signed policy accepted here


def _default_server(creds: dict[str, Any]) -> bool:
    server = str(creds.get("server") or "").rstrip("/")
    return not server or server == DEFAULT_SERVER.rstrip("/")


def _issued(policy: dict[str, Any]) -> float:
    try:
        return float(policy.get("issued_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def genuine(body: dict[str, Any], creds: dict[str, Any]) -> bool:
    """Whether the website this computer logged in to signed `body` (a policy, or an
    approval: approvals.py). A self-hosted server without a signing key, never seen with
    one, is taken at its word."""
    keys = identity.pinned_keys(creds)
    if not (keys or body.get("signature") or _default_server(creds)):
        return True
    # Signed with no key to check it against means the key was removed.
    return bool(keys) and all(signing.verify(k, body) for k in keys)


def check_policy(policy: Any, creds: Any = None) -> str:
    """ "" when `policy` may be used here, else why not."""
    if creds is None:
        creds = state.read_json("credentials.json")
    if not isinstance(creds, dict):
        return "not logged in: run botrbac login"
    if not isinstance(policy, dict):
        return NO_ROLE
    # It keeps a copy of the website's key and the newest role accepted here: while it
    # cannot be read, neither can be checked.
    damaged = _damaged("state.json", "botrbac's state file")
    if damaged:
        return damaged
    keys = identity.pinned_keys(creds)
    if not (keys or policy.get("signature") or _default_server(creds)):
        return ""  # a self-hosted server without a signing key, never seen with one
    tampered = (
        "botrbac's saved role was changed on this computer, so every tool is "
        "blocked: run botrbac sync"
    )
    # A signed policy with no key to check it against means the key was removed.
    if not keys or not all(signing.verify(k, policy) for k in keys):
        return tampered
    terminal = policy.get("terminal")
    tid = creds.get("terminal_id")
    if tid and (not isinstance(terminal, dict) or terminal.get("id") != tid):
        return (
            "botrbac's saved role is for another terminal, so every tool is blocked: "
            "run botrbac sync"
        )
    newest = (state.read_json("state.json", {}) or {}).get(NEWEST)
    try:
        newest = float(newest or 0)
    except (TypeError, ValueError):
        return tampered
    if _issued(policy) < newest:
        return (
            "botrbac's saved role is older than one this computer already had, so every "
            "tool is blocked: run botrbac sync"
        )
    return ""


def save(policy: dict[str, Any]) -> str:
    """Cache a policy from the server. One that does not check out is not cached (the
    one already here stays), and a good signed one moves the newest-seen mark. Returns
    "" when cached, else why not."""
    with state.file_lock(".policy.lock"):
        refused = check_policy(policy)
        if refused:
            return refused
        state.write_json("policy.json", {"policy": policy, "fetched_at": time.time()})
        if policy.get("signature"):
            issued = _issued(policy)

            def change(data: dict[str, Any]) -> None:
                if issued > float(data.get(NEWEST) or 0):
                    data[NEWEST] = issued

            state.update_json("state.json", change)
    return ""


def refresh(api: Any) -> dict[str, Any] | None:
    """Fetch and cache the policy; None when the server cannot be reached. A policy
    that does not check out here is returned but not cached (save)."""
    try:
        policy = api.policy()
    except Exception:  # noqa: BLE001 - offline, server down, or logged out
        return None
    if not isinstance(policy, dict) or not isinstance(policy.get("role", {}), dict):
        return None
    refused = save(policy)
    if refused and state.problem("state.json"):
        print(f"botrbac: {refused}", file=sys.stderr)
    elif refused:
        # Most often the site's signing key changed (its ENCRYPTION_KEY was replaced),
        # so this computer no longer recognises it. Say so rather than fail quietly.
        print(
            "botrbac: the role the website sent could not be checked against the key "
            "this computer saved at login, so the role saved earlier is still used. If "
            "the website's ENCRYPTION_KEY changed, run botrbac login again.",
            file=sys.stderr,
        )
    return policy


def load_session(session_id: str | None) -> dict[str, Any] | None:
    if not session_id:
        return None
    if not session_id.replace("-", "").isalnum():
        return None
    data = state.read_json(f"sessions/{session_id}.json")
    # One that does not say which roles narrow it is damaged. Read as a session without
    # any, it would give the run back everything the computer's own role allows.
    whole = isinstance(data, dict) and data.get("id") == session_id and data.get("chain")
    return data if whole else None


@dataclass
class Enforcer:
    """Checks tools against the terminal's role plus any `botrbac run --role` narrowing."""

    session_id: str | None = field(default_factory=lambda: os.environ.get(SESSION_ENV))
    clock: Any = time.time

    def _state(self) -> tuple[dict[str, Any] | None, str]:
        damaged = _damaged("credentials.json", "botrbac's login file")
        if damaged:
            return None, damaged
        creds = state.read_json("credentials.json")
        if not isinstance(creds, dict):
            return None, "not logged in: run botrbac login"
        cached = load_cached()
        if cached is None:
            damaged = _damaged("policy.json", "botrbac's saved role")
            return None, damaged or NO_ROLE
        policy = cached["policy"]
        why = check_policy(policy, creds)
        if why:
            return None, why
        pinned = bool(policy.get("signature"))
        days = int(policy.get("role", {}).get("offline_days") or 7)
        age = self.clock() - float(cached.get("fetched_at") or 0)
        if pinned:
            # The fetch time is not signed, so editing it could stretch the offline
            # grace. The server's issue time is signed: count from it too, allowing a
            # day for this computer's clock being off.
            age = max(age, self.clock() - float(policy.get("issued_at") or 0) - 86400)
        if age > days * 86400:
            return (
                None,
                f"offline for more than {days} days: run botrbac sync (it needs the internet)",
            )
        if age < -CLOCK_SKEW:
            # Fetched "in the future": the clock was moved back. Don't let that keep an
            # old policy alive; check in again.
            return (
                None,
                "this computer's clock moved back: run botrbac sync (it needs the internet)",
            )
        return policy, ""

    def stale(self) -> bool:
        cached = load_cached()
        return cached is None or self.clock() - float(cached.get("fetched_at") or 0) > REFRESH_AFTER

    def layers(self) -> tuple[list[tuple[str, list[str]]], str, str]:
        """(every role in force as (name, patterns), outermost first: the computer's
        role, then each `--role`; the innermost name; the reason when nothing is allowed)."""
        policy, why = self._state()
        if policy is None:
            return [], "", why
        role = policy.get("role") or {}
        name = str(role.get("name") or role.get("id") or "")
        layers = [(name, list(role.get("patterns") or []))]
        if self.session_id:
            session = load_session(self.session_id)
            if session is None:
                return [], name, "unknown session"
            lineage = [str(s) for s in session.get("lineage") or [self.session_id]]
            if set(lineage) & set(policy.get("revoked_sessions") or []):
                return [], name, "this session was revoked on the website"
            name = str(session.get("role_name") or name)
            chain = [list(p) for p in session.get("chain") or []]
            # Sessions started by an older botrbac did not keep each role's name.
            names = session.get("role_names")
            if not isinstance(names, list) or len(names) != len(chain):
                names = [name] * len(chain)
            # Each role as it was when the run started, and as it is now: one made narrower
            # on the website counts for a run that is under way, one made wider does not.
            ids = session.get("role_ids")
            if not isinstance(ids, list) or len(ids) != len(chain):
                ids = [None] * (len(chain) - 1) + [session.get("role_id")]
            now = {
                r.get("id"): list(r.get("patterns") or [])
                for r in policy.get("roles") or []
                if isinstance(r, dict) and r.get("id")
            }
            for n, patterns, role_id in zip(names, chain, ids, strict=True):
                layers.append((str(n), patterns))
                if now.get(role_id, patterns) != patterns:
                    layers.append((str(n), now[role_id]))
        return layers, name, ""

    def chain(self) -> tuple[list[list[str]], str, str]:
        """(pattern lists, role name, reason when nothing is allowed)."""
        layers, name, why = self.layers()
        return [patterns for _name, patterns in layers], name, why

    def decide(self, tool: str) -> Decision:
        layers, name, why = self.layers()
        if why:
            return Decision(False, why, name, blocker="state")
        if chain_allows([patterns for _n, patterns in layers], tool):
            return Decision(True, "ok", name)
        # Name the role that refuses (the outermost one that does): it is the one to change.
        at = next((i for i, (_n, p) in enumerate(layers) if not chain_allows([p], tool)), 0)
        by = layers[at][0] if layers else name
        return Decision(
            False,
            f"not in role {by!r}",
            name,
            blocker="session" if at else "terminal",
            blocked_by=by,
        )

    def limits_commands(self) -> bool:
        """Whether any role in force has `cmd/` patterns (so a shell tool's command is
        checked program by program). Without any, the shell tool is all or nothing."""
        chain, _name, _why = self.chain()
        return any(has_command_rules(patterns) for patterns in chain)

    def shell_programs(self) -> list[str]:
        """The programs every role in force lets the shell run, to tell an agent whose
        command could not be read. Names listed outright only: a pattern such as
        `cmd/git*` is left out rather than guessed at."""
        layers, _name, _why = self.layers()
        chain = [patterns for _layer, patterns in layers]
        named = dict.fromkeys(
            program
            for patterns in chain
            for program in _programs_of(patterns)
            if "*" not in program
        )
        return [program for program in named if chain_allows_command(chain, program)]

    def decide_programs(self, programs: list[str]) -> Decision:
        layers, name, why = self.layers()
        if why:
            return Decision(False, why, name, blocker="state")
        if not layers:
            return Decision(False, f"not in role {name!r}", name, blocker="terminal")
        for at, (by, patterns) in enumerate(layers):
            if not has_command_rules(patterns):
                continue
            refused = [p for p in programs if not chain_allows_command([patterns], p)]
            if refused:
                listed = ", ".join(f"cmd/{p}" for p in refused[:5])
                return Decision(
                    False,
                    f"running {listed} is not in role {by!r}",
                    name,
                    blocker="session" if at else "terminal",
                    blocked_by=by,
                    programs=_programs_of(patterns),
                )
        return Decision(True, "ok", name)


def _programs_of(patterns: list[str]) -> list[str]:
    return [p[len("cmd/") :] for p in patterns if p.startswith("cmd/")]


def command_key() -> str | None:
    """The website's public key for sealing commands, when the person turned on
    "Record commands". Only from a policy whose signature checks out, so an edited
    cache cannot point the commands at another key (and blocks every tool anyway)."""
    pol, _why = Enforcer()._state()
    key = (pol or {}).get("command_key")
    return key if isinstance(key, str) and key else None


def repeat_limit() -> int:
    """With "Stop repeats" on: how many times in a row the same call may fail before the
    next identical one is blocked (repeats.py). 0 when it is off. Only from a policy
    whose signature checks out, like the command key."""
    pol, _why = Enforcer()._state()
    limit = (pol or {}).get("repeat_limit")
    if isinstance(limit, bool) or not isinstance(limit, int):
        return 0
    return limit if 2 <= limit <= 100 else 0


def session_fields() -> dict[str, Any]:
    """Session ids for an audit row, when running inside `botrbac run`."""
    session = load_session(os.environ.get(SESSION_ENV))
    if not session:
        return {}
    out = {"session_id": session.get("id")}
    if session.get("parent"):
        out["parent_session_id"] = session["parent"]
    return out
