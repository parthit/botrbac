"""Activity rows in plain words, for the Activity page.

The stored rows are made for audit (tool ids, ids, hashes). People reading the page
want to know what they asked, what the agent did, whether it was allowed, and what
to do about a block. This turns rows (already opened by `open_commands`) into
*stories*: one per prompt, holding the actions it led to, each with a sentence, the
command or file it touched, the agent's own reason, and how it ended. Everything
technical stays on the action, under "Details", and in the exports.
"""

import json
import posixpath
import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import quote

from botrbac_cli import patterns, runs

AGENTS = {
    "claude-code": "Claude Code",
    "claude": "Claude",
    "codex": "Codex",
    "gemini": "Gemini CLI",
    "gemini-cli": "Gemini CLI",
    "cursor": "Cursor",
    "mcp-client": "An MCP client",
}

SHELL = {"Bash", "shell", "run_shell_command", "Shell", "exec_command", "execute"}
WRITE = {"Write", "write_file", "create_file"}
EDIT = {"Edit", "MultiEdit", "replace", "apply_patch", "edit_file", "NotebookEdit"}
READ = {"Read", "read_file", "read_many_files", "NotebookRead"}
SEARCH = {"Grep", "Glob", "LS", "list_directory", "glob", "search_file_content"}
VERBS = {
    "WebFetch": "Fetched a web page",
    "web_fetch": "Fetched a web page",
    "WebSearch": "Searched the web",
    "google_web_search": "Searched the web",
    "Agent": "Started a helper agent",
    "Task": "Started a helper agent",
    "TodoWrite": "Updated its to-do list",
}

# An agent's own tools that hand work to a helper (subagent).
HANDOFF = frozenset({"Agent", "Task"})
# How many helpers deep the page nests (a helper's helper's ...). A helper that would go
# deeper is shown on its own instead, so a long chain cannot make the page's templates
# recurse past their limit.
MAX_HELPER_DEPTH = 8
_LABEL = re.compile(r"[A-Za-z0-9 _.:-]{1,64}")
MAX_ASKED = 4000
_PROGRAMS = re.compile(r"running (.+?) is not in role (.+)", re.DOTALL)
_TOOL = re.compile(r"not in role (.+)", re.DOTALL)
_SPLIT = re.compile(r"[,\s]+")


def _programs(listed: str) -> list[str]:
    """The program names in "cmd/curl, cmd/wget" (or "cmd/curl cmd/wget", as rows stored
    before commas were kept say it): words starting with cmd/, without it."""
    out: list[str] = []
    for word in _SPLIT.split(listed):
        name = word.removeprefix("cmd/")
        if word.startswith("cmd/") and name and name not in out:
            out.append(name)
    return out


def agent_name(agent: Any) -> str:
    agent = str(agent or "")
    return AGENTS.get(agent, agent or "An agent")


def _tool_parts(tool: str) -> tuple[str, str]:
    if patterns.is_event_id(tool):
        server, name = tool.rsplit("/", 1)
        return server, name
    server, _, name = tool.partition("/")
    return server, name or tool


def _input(row: Mapping[str, Any]) -> dict[str, Any]:
    """A non-shell tool's input, when it was recorded (JSON text in `command`)."""
    try:
        value = json.loads(str(row.get("command") or ""))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _path(data: Mapping[str, Any]) -> str:
    for key in ("file_path", "path", "absolute_path", "notebook_path", "filePath"):
        if isinstance(data.get(key), str) and data[key]:
            return data[key]
    return ""


def action(row: Mapping[str, Any]) -> dict[str, Any]:
    """What one call did, in words: {sentence, shown, kind}. `shown` is the one
    thing worth reading (the command, or a file's name); None when not recorded."""
    tool = str(row.get("tool") or "")
    server, name = _tool_parts(tool)
    data = _input(row)
    path = _path(data)
    file_name = posixpath.basename(path) if path else ""
    if patterns.is_event_id(tool):
        sentence = f"Got {name} events from {server.partition('/')[2]}"
        return {"sentence": sentence, "shown": None, "kind": "mcp"}
    if server == "cmd":
        return {"sentence": f"Ran {name}", "shown": None, "kind": "shell"}
    if server == "tab-guard":
        # From the Tab Guard extension: always something it stopped, so already "tried".
        sentence = (
            "An assistant tried to send or change something on a website"
            if name == "write"
            else "An assistant tried to use a website"
        )
        return {"sentence": sentence, "shown": None, "kind": "browser"}
    if name in SHELL:
        return {"sentence": "Ran a command", "shown": row.get("command"), "kind": "shell"}
    if name in WRITE:
        return {
            "sentence": f"Wrote the file {file_name}" if file_name else "Wrote a file",
            "shown": path or None,
            "kind": "file",
        }
    if name in EDIT:
        return {
            "sentence": f"Edited the file {file_name}" if file_name else "Edited a file",
            "shown": path or None,
            "kind": "file",
        }
    if name in READ:
        return {
            "sentence": f"Read the file {file_name}" if file_name else "Read a file",
            "shown": path or None,
            "kind": "file",
        }
    if name in SEARCH:
        pattern = data.get("pattern") or data.get("query") or ""
        return {
            "sentence": f"Searched files for {pattern!r}" if pattern else "Looked through files",
            "shown": None,
            "kind": "read",
        }
    if name in HANDOFF and server in AGENTS:
        # The helper's kind, from the recorded input: a short name, never its task text.
        kind = data.get("subagent_type")
        shown = kind if isinstance(kind, str) and _LABEL.fullmatch(kind) else None
        # What it asked the helper to do: the tool's `prompt`, from the recorded (sealed)
        # input, so only with Record commands on. Never the model's `description`.
        asked = data.get("prompt")
        asked = asked.strip()[:MAX_ASKED] if isinstance(asked, str) and asked.strip() else None
        return {"sentence": VERBS[name], "shown": shown, "kind": "handoff", "asked": asked}
    if name in VERBS:
        url = data.get("url") or data.get("query") or ""
        return {"sentence": VERBS[name], "shown": url or None, "kind": "other"}
    if server in AGENTS:
        return {"sentence": f"Used its {name} tool", "shown": None, "kind": "other"}
    # An MCP server's tool, through the gateway or seen by the hook.
    return {
        "sentence": f"Used {name.replace('_', ' ')} on {server}",
        "shown": None,
        "kind": "mcp",
    }


_TRIED = {
    "Ran": "run",
    "Wrote": "write",
    "Edited": "edit",
    "Read": "read",
    "Searched": "search",
    "Looked": "look",
    "Fetched": "fetch",
    "Started": "start",
    "Updated": "update",
    "Used": "use",
    "Got": "get",
}


def tried(sentence: str) -> str:
    """ "Ran a command" -> "Tried to run a command", for a call that never happened."""
    first, _, rest = sentence.partition(" ")
    verb = _TRIED.get(first)
    return f"Tried to {verb} {rest}" if verb else sentence


def blocked_because(reason: Any, role: Any = "") -> dict[str, Any]:
    """Why a call was blocked, in words, and whether changing the role would fix it."""
    reason = str(reason or "").strip()
    m = _PROGRAMS.fullmatch(reason)
    programs = _programs(m.group(1)) if m else []
    if m and programs:
        listed = ", ".join(programs)
        noun = "program" if len(programs) == 1 else "programs"
        return {
            "text": f"The role “{_unquote(m.group(2))}” doesn't allow the {noun} {listed}.",
            "fix": "add " + ", ".join(f"cmd/{p}" for p in programs) + " to the role",
            "role_fix": True,
            "add": [f"cmd/{p}" for p in programs],
            "role": _unquote(m.group(2)),
        }
    m = _TOOL.fullmatch(reason)
    if m:
        return {
            "text": f"The role “{_unquote(m.group(1))}” doesn't allow this tool.",
            "fix": "add the tool to the role",
            "role_fix": True,
            "role": _unquote(m.group(1)),
        }
    browser = _browser_block(reason, str(role or ""))
    if browser:
        return browser
    if reason == "protected file":
        return {
            "text": "It would have changed the agent's own settings or Bot RBAC's files. "
            "Agents are never allowed to do that, whatever the role.",
            "fix": "",
            "role_fix": False,
        }
    if "gateway" in reason:
        return {
            "text": "It used a tool server that doesn't go through Bot RBAC, so it couldn't "
            "be checked.",
            "fix": "run botrbac wrap on that computer",
            "role_fix": False,
        }
    if reason.startswith("botrbac"):
        return {
            "text": "Bot RBAC couldn't safely read this command, so it stopped it "
            f"({reason.removeprefix('botrbac ')}).",
            "fix": "run simpler commands, one program at a time",
            "role_fix": False,
        }
    return {"text": reason or "Blocked.", "fix": "", "role_fix": False}


def _browser_block(reason: str, role: str) -> dict[str, Any] | None:
    """A row from Tab Guard: which website rule on the role stopped an assistant in the
    browser. The fix is taking the rule out, so there is no one-click "allow"."""
    named = f"The role “{_unquote(role)}”" if role else "The role"
    family, _, site = reason.partition(" ")
    if family in ("site-off", "site-read") and site == "a server named by its number":
        return {
            "text": f"{named} limits assistants on some sites, and this address is a number, "
            "so Tab Guard cannot tell which site it is.",
            "fix": "open the site by its name",
            "role_fix": False,
        }
    if family == "site-read" and site:
        where = "any site" if site == "every site" else site
        return {
            "text": f"{named} lets assistants in the browser look on {where}, "
            "not send or change anything.",
            "fix": f"take {site} out of “Look only” on the role",
            "role_fix": False,
        }
    if family == "site-off" and site:
        where = "every site" if site == "every site" else site
        return {
            "text": f"{named} keeps assistants in the browser off {where}.",
            "fix": f"take {site} out of “Never” on the role",
            "role_fix": False,
        }
    if reason == "not on the role's site list":
        return {
            "text": f"{named} holds assistants in the browser to a list of sites, "
            "and this one is not on it.",
            "fix": "add the site to “Only these sites” on the role",
            "role_fix": False,
        }
    return None


def _unquote(name: str) -> str:
    """A role name as the site stored it: older rows had quotes stripped, newer keep them."""
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "'\"":
        return name[1:-1]
    return name


def fix_link(
    blocked: Mapping[str, Any], tool: str, roles: Mapping[str, Any], terminal: str = ""
) -> str:
    """Where "To allow it" goes: that role's page with the missing pattern already added,
    so the fix is one Save. A built-in role can't be edited: a new role starting from it,
    with the computer that was blocked (`terminal`, its id) ticked to switch to the new
    role on the same Save. Without a role we know, the Roles page."""
    add = list(blocked.get("add") or ([tool] if tool else []))
    role = roles.get(str(blocked.get("role") or ""))
    query = "&".join(f"add={quote(a, safe='/*')}" for a in add)
    if role is None:
        return "/terminal/roles"
    if getattr(role, "builtin", False):
        to = f"&terminal={quote(terminal)}" if terminal else ""
        return f"/terminal/roles/new?from={quote(role.id)}&{query}{to}"
    return f"/terminal/roles/{quote(role.id)}?{query}"


# Claude Code's own tools, offered as tick boxes before any computer has reported its
# list, so a first role can be made without typing a pattern.
KNOWN_TOOLS: dict[str, tuple[str, ...]] = {
    "claude-code": (
        "Bash", "Edit", "Glob", "Grep", "LS", "MultiEdit", "NotebookEdit", "Read", "Task",
        "TodoWrite", "ToolSearch", "WebFetch", "WebSearch", "Write",
    ),
}  # fmt: skip
_PROGRAM_SPLIT = re.compile(r"[,\s]+")
_SITE_SPLIT = re.compile(r"[,\n]+")


def program_patterns(text: str) -> list[str]:
    """`git gh, npm` (the Shell programs box) as `cmd/` patterns. `cmd/git` is taken too."""
    names = [n.removeprefix("cmd/") for n in _PROGRAM_SPLIT.split(text.strip()) if n]
    return [f"cmd/{n}" for n in names if n]


# The role page's website boxes: (form field, pattern family).
SITE_BOXES = (("sites_off", "site-off"), ("sites_read", "site-read"), ("sites_only", "site"))


def site_patterns(text: str, family: str) -> list[str]:
    """`chase.com, bank.example` (a websites box) as that family's patterns. A pasted
    address (`https://chase.com/login`) is cut to its host; `site-off/chase.com` is taken too."""
    out = []
    # One site a line (or between commas): "not a site" stays one entry, and is refused
    # whole, instead of becoming the hosts "not" and "a".
    for word in filter(None, (w.strip() for w in _SITE_SPLIT.split(text.strip()))):
        host = word.removeprefix(family + "/")
        host = host.split("://", 1)[-1].split("/", 1)[0] if "://" in host else host
        if host:
            out.append(f"{family}/{host}")
    return out


def browser_patterns(form: Any) -> list[str]:
    """Every website pattern the role form's Browser part sends."""
    out: list[str] = []
    for field, family in SITE_BOXES:
        out += site_patterns(str(form.get(field) or "")[:8000], family)
    if form.get("read_all"):
        out.append("site-read/*")
    return out


# The website boxes as the page labels them, for messages about what was typed there.
SITE_LABELS = {
    "sites_off": "Never on these sites",
    "sites_read": "Look only on these sites",
    "sites_only": "Only on these sites",
}


def _refused(values: Iterable[str]) -> list[str]:
    out = []
    for value in values:
        try:
            patterns.validate(value)
        except patterns.PatternError:
            out.append(value)
    return out


def _quoted(words: list[str]) -> str:
    shown = ", ".join(f"“{w[:60]}”" for w in words[:5])
    return shown + (" and others" if len(words) > 5 else "")


def box_problem(form: Any, part: str) -> str | None:
    """What is wrong with a Programs or website box, in the words the page uses, or None.

    The patterns.validate rules decide, and validate_all still runs; the Programs box also
    refuses an option such as `-rf`, the sign that a whole command was typed there.
    """
    if part == "programs":
        typed = program_patterns(str(form.get("programs") or "")[:4000])
        # An option (`-rf`) is a valid pattern but never a program: it means a whole
        # command was typed here, which this box cannot hold.
        bad = [p.removeprefix("cmd/") for p in _refused(typed)]
        bad += [p.removeprefix("cmd/") for p in typed if p.startswith("cmd/-")]
        if not bad:
            return None
        verb = "is not a program name" if len(bad) == 1 else "are not program names"
        return (
            f"Programs: {_quoted(bad)} {verb}. Type the programs' names only, such as git npm, "
            "separated by spaces, not a whole command with its options or paths."
        )
    for field, family in SITE_BOXES:
        typed = site_patterns(str(form.get(field) or "")[:8000], family)
        bad = [p.removeprefix(family + "/") for p in _refused(typed)]
        if bad:
            verb = "is not a site name" if len(bad) == 1 else "are not site names"
            wild = next((b for b in bad if b.startswith("*.")), "")
            hint = (
                f" For {wild}, type {wild[2:]}: it already covers every subdomain." if wild else ""
            )
            return (
                f"{SITE_LABELS[field]}: {_quoted(bad)} {verb}. Type one host name a line, such "
                "as chase.com, which covers its subdomains too; a pasted address is cut to its "
                f"host.{hint}"
            )
    return None


def _group_title(server: str) -> str:
    if server.startswith("event/"):
        return f"Events from {server.partition('/')[2]}"
    return f"{agent_name(server)}'s own tools" if server in AGENTS else server


def role_editor(
    seen: Mapping[str, Iterable[str]],
    ticked: Iterable[str],
    typed: Iterable[str],
    read_only: Iterable[str],
) -> dict[str, Any]:
    """What the role page shows for a list of patterns: every known tool as a tick box
    (ticked, or marked as covered by a wider pattern), the shell's programs, and whatever
    is left for the patterns box. `ticked` and `typed` together are the role's patterns."""
    read_patterns = list(read_only)
    servers: dict[str, set[str]] = {s: set(names) for s, names in seen.items()}
    for server, names in KNOWN_TOOLS.items():
        servers.setdefault(server, set()).update(names)
    programs = sorted(servers.pop("cmd", set()))
    chosen = [p.strip() for p in [*ticked, *typed] if p.strip()]
    wide = [p for p in chosen if p.endswith("*")]

    def covered_by(tool: str) -> str:
        return next((p for p in wide if p != tool and patterns.matches(p, tool)), "")

    groups = []
    boxes: set[str] = {f"cmd/{name}" for name in programs}
    # An agent's own tools first, then servers by name.
    for server in sorted(servers, key=lambda s: (s not in AGENTS, s)):
        tools = []
        for name in sorted(servers[server]):
            tid = f"{server}/{name}"
            boxes.add(tid)
            tools.append(
                {
                    "id": tid,
                    "name": name,
                    "checked": tid in chosen,
                    "covered": covered_by(tid),
                    "read": patterns.allows(read_patterns, tid),
                    "shell": name in SHELL,
                }
            )
        boxes.add(f"{server}/*")
        groups.append(
            {
                "server": server,
                "title": _group_title(server),
                "all": f"{server}/*",
                "all_checked": f"{server}/*" in chosen,
                "tools": tools,
            }
        )
    left = [p for p in dict.fromkeys(chosen) if p not in boxes]
    sites = {field: "" for field, _family in SITE_BOXES}
    for field, family in SITE_BOXES:
        mine = [p for p in left if p.startswith(family + "/") and p != "site-read/*"]
        sites[field] = "\n".join(p[len(family) + 1 :] for p in mine)
        left = [p for p in left if p not in mine]
    read_all = "site-read/*" in left
    left = [p for p in left if p != "site-read/*"]
    return {
        **sites,
        "read_all": read_all,
        "browser": bool(read_all or any(sites.values())),
        "groups": groups,
        "programs": [
            {"id": f"cmd/{n}", "name": n, "checked": f"cmd/{n}" in chosen} for n in programs
        ],
        "more_programs": " ".join(p.removeprefix("cmd/") for p in left if p.startswith("cmd/")),
        "patterns": "\n".join(p for p in left if not p.startswith("cmd/")),
        "everything": "*" in chosen,
        "runs_anything": runs.open_ended(chosen),
        "runs_anything_names": " ".join(runs.names()),
    }


def role_summary(chosen: Iterable[str]) -> list[str]:
    """A custom role's patterns as short plain lines, for the Roles page."""
    shell: list[str] = []
    lines: list[str] = []
    sites: dict[str, list[str]] = {"site": [], "site-off": [], "site-read": []}
    for p in chosen:
        server, _, name = p.partition("/")
        if p == "*":
            lines.append("Everything")
        elif server in sites:
            sites[server].append("every site" if name == "*" else name)
        elif server == "cmd":
            shell.append(name)
        elif server == patterns.EVENT_SERVER:
            source, _, event = name.partition("/")
            sender = "any server" if source == "*" else source
            if event == "*":
                lines.append(f"Every event from {sender}")
            elif event.endswith("*"):
                lines.append(f"Events from {sender} starting with “{event.rstrip('*')}”")
            else:
                lines.append(f"Events from {sender}: {event}")
        elif name == "*":
            who = agent_name(server) if server in AGENTS else f"the {server} server"
            lines.append(f"All of {who}'s tools" if server in AGENTS else f"Every tool on {who}")
        elif server == "*":
            lines.append(f"Any server's tools starting with “{name.rstrip('*')}”")
        elif server in AGENTS:
            lines.append(f"{agent_name(server)}: {name}")
        elif name.endswith("*"):
            lines.append(f"{server} tools starting with “{name.rstrip('*')}”")
        else:
            lines.append(f"{server}: {name}")  # the tool's own name, exactly
    merged: list[str] = []
    for line in lines:  # "Claude Code: Read", "Claude Code: Grep" -> one line
        head, sep, tail = line.partition(": ")
        if sep and merged and merged[-1].startswith(head + ": "):
            merged[-1] += f", {tail}"
        else:
            merged.append(line)
    if shell:
        merged.append("Shell programs: " + ", ".join(shell))
    if sites["site"]:
        merged.append("Assistants in the browser, only on: " + ", ".join(sites["site"]))
    if sites["site-off"]:
        merged.append("Assistants in the browser, never on: " + ", ".join(sites["site-off"]))
    if sites["site-read"]:
        merged.append("Assistants in the browser, look only on: " + ", ".join(sites["site-read"]))
    return merged


def outcome(result: Mapping[str, Any] | None) -> str:
    """How a call ended, from its result row: "Finished in 89 ms", "Failed (exit code 2)"."""
    if not result:
        return ""
    ms = result.get("duration_ms")
    took = ""
    if isinstance(ms, int):
        took = f"{ms} ms" if ms < 1000 else f"{ms / 1000:.1f} s"
    if result.get("outcome") == "error":
        code = result.get("exit_code")
        detail = f"exit code {code}" if isinstance(code, int) else ""
        detail = ", ".join(p for p in (detail, took) if p)
        return f"Failed ({detail})" if detail else "Failed"
    return f"Finished in {took}" if took else "Finished"


def _count(n: Any, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


_EFFECT_LISTS = (
    ("wrote", "Changed"),
    ("reached", "Reached"),
    ("refused_paths", "Refused files"),
    ("refused_hosts", "Refused hosts"),
    ("not_named", "Not named in the call"),
)


def effects(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """What a call did in the sandbox, from its `effects` row: a sentence, whether
    anything in it deserves a second look, and (with Record commands on) the names.

    "Not named" means the call's own input did not mention that file or host. That is
    normal for a build or a test run, and worth a look when the thing not named was
    refused."""
    if not row:
        return None

    def n(name: str) -> int:
        value = row.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    parts = []
    if n("writes"):
        text = "changed " + _count(n("writes"), "file")
        if n("writes_unnamed"):
            text += f" ({n('writes_unnamed')} not named in the call)"
        parts.append(text)
    if n("reads"):
        parts.append("read " + _count(n("reads"), "file"))
    if n("hosts"):
        text = "reached " + _count(n("hosts"), "host")
        if n("hosts_unnamed"):
            text += f" ({n('hosts_unnamed')} not named)"
        parts.append(text)
    if n("refused"):
        text = "the sandbox refused " + _count(n("refused"), "thing")
        if n("refused_unnamed"):
            text += f" ({n('refused_unnamed')} not named in the call)"
        parts.append(text)
    notes = []
    if row.get("marked") is True:
        notes.append("It read a marked file, so its network was narrowed.")
    if row.get("overlap") is True:
        notes.append("Other calls ran at the same time, so some of this may be theirs.")
    names: list[dict[str, Any]] = []
    try:
        listed = json.loads(str(row.get("effects") or "{}"))
    except ValueError:
        listed = {}
    if isinstance(listed, dict):
        for key, label in _EFFECT_LISTS:
            found = listed.get(key)
            if isinstance(found, list):
                items = [str(x)[:300] for x in found[:20] if isinstance(x, str)]
                if items:
                    names.append({"label": label, "items": items})
    text = "; ".join(parts)
    return {
        "text": "In the sandbox: " + (text or "no file or network effects") + ".",
        "flag": bool(n("refused_unnamed")),
        "notes": notes,
        "names": names,
        "unreadable": bool(row.get("effects_unreadable")),
    }


def repeated(count: Any) -> str:
    """ "The same call failed 4 times in a row." for a count worth saying."""
    if isinstance(count, bool) or not isinstance(count, int) or count < 2:
        return ""
    return f"The same call failed {count} times in a row."


def is_helper(row: Mapping[str, Any]) -> bool:
    """A subagent's row: it has its own agent id and names a parent or a kind. An agent
    id alone is not enough, as some agents id their main loop too."""
    return bool(row.get("agent_id")) and bool(row.get("parent_agent_id") or row.get("agent_type"))


def _step(
    row: Mapping[str, Any],
    results: Mapping[str, Mapping[str, Any]],
    sandbox: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    item = dict(row)
    item["action"] = action(row)
    call_id = str(row.get("tool_use_id") or "")
    result = results.get(call_id)
    did = (sandbox or {}).get(call_id)
    if row.get("decision") == "effects":
        # A call made inside the sandbox, where no hook of ours checked it: the row is
        # both the step and how it ended.
        result, did = row, row
        item["in_sandbox"] = True
    if result is not None:
        item["outcome"] = outcome(result)
        item["failed"] = result.get("outcome") == "error"
        item["ended"] = result.get("ts")
        item["repeated"] = repeated(result.get("repeat"))
    if did is not None:
        item["did"] = effects(did)
    decision = row.get("decision")
    if decision in ("deny", "error"):
        item["action"] = {**item["action"], "sentence": tried(item["action"]["sentence"])}
    if decision == "deny":
        item["blocked"] = blocked_because(row.get("reason"), row.get("role"))
    return item


def _same(a: Mapping[str, Any], b: Mapping[str, Any], key: str) -> bool:
    return not (a.get(key) and b.get(key)) or a.get(key) == b.get(key)


def _could_start(task: Mapping[str, Any], helper: Mapping[str, Any]) -> bool:
    """Whether this handoff step can be the one that started this helper: the same
    computer, agent session and prompt (where both rows have them), made by the
    helper's parent (the main agent when the helper names none), of the helper's kind
    (when the recorded input names it), before the helper's first step and, once it
    has finished, after its last one."""
    first = helper["steps"][0]
    if any(task is s for s in helper["steps"]) or not all(
        _same(task, first, k) for k in ("terminal_id", "agent_session_id", "prompt_id")
    ):
        return False
    if str(task.get("agent_id") or "") != str(helper["parent_agent_id"] or ""):
        return False
    kind = task["action"].get("shown")
    if kind and helper["agent_type"] and kind != helper["agent_type"]:
        return False
    if (task.get("ts") or 0) > helper["first"]:
        return False
    ended = task.get("ended")
    return not isinstance(ended, int | float) or ended >= helper["last"]


def _link(tasks: list[dict[str, Any]], helpers: list[dict[str, Any]]) -> None:
    """Put each helper under the handoff step that started it, when only one can have.
    A step that is the only choice for one helper is taken off every other helper's
    list, until nothing changes. Helpers left with no single choice stay on their own.

    Never a link that would put a helper inside itself: agent ids come from the agent,
    so two helpers can name each other as parent, and the page must still render."""
    choices = {id(h): [t for t in tasks if _could_start(t, h)] for h in helpers}
    owner = {id(step): h for h in helpers for step in h["steps"]}

    def inside(task: dict[str, Any], helper: dict[str, Any]) -> bool:
        """Whether `task` sits in `helper`'s thread, however deep."""
        found = owner.get(id(task))
        for _ in range(len(helpers) + 1):
            if found is None:
                return False
            if found is helper:
                return True
            above = found.get("started_by")
            found = owner.get(id(above)) if above is not None else None
        return True  # a loop already: treat as inside

    def depth(task: dict[str, Any]) -> int:
        """How many helpers `task` sits inside."""
        found = owner.get(id(task))
        levels = 0
        while found is not None and levels <= MAX_HELPER_DEPTH:
            levels += 1
            above = found.get("started_by")
            found = owner.get(id(above)) if above is not None else None
        return levels

    def height(helper: dict[str, Any], room: int = MAX_HELPER_DEPTH) -> int:
        """How many helpers deep the helpers already linked under `helper` go."""
        if room <= 0:
            return 0
        below = [
            h
            for h in helpers
            if h.get("started_by") is not None and owner.get(id(h["started_by"])) is helper
        ]
        return max((1 + height(h, room - 1) for h in below), default=0)

    changed = True
    while changed:
        changed = False
        for helper in helpers:
            options = choices[id(helper)]
            if helper.get("linked") or len(options) != 1:
                continue
            task = options[0]
            claimed = [
                h
                for h in helpers
                if not h.get("linked") and len(choices[id(h)]) == 1 and choices[id(h)][0] is task
            ]
            if len(claimed) > 1:
                continue  # two helpers, one handoff: nothing says which
            if inside(task, helper):
                choices[id(helper)] = []
                continue
            if depth(task) + 1 + height(helper) > MAX_HELPER_DEPTH:
                choices[id(helper)] = []
                helper["too_deep"] = True  # the page says why it stands on its own
                continue
            task["helper"] = helper
            helper["linked"] = True
            helper["started_by"] = task
            helper["asked"] = task["action"].get("asked")
            helper["outcome"] = task.get("outcome") or ""
            helper["failed_run"] = bool(task.get("failed"))
            for other in helpers:
                if other is not helper:
                    choices[id(other)] = [t for t in choices[id(other)] if t is not task]
            changed = True


def _all(
    steps: Iterable[Mapping[str, Any]], seen: set[int] | None = None
) -> Iterable[Mapping[str, Any]]:
    """Every step, and every step of the helpers under them, each helper once."""
    seen = set() if seen is None else seen
    for step in steps:
        yield step
        helper = step.get("helper")
        if helper and id(helper) not in seen:
            seen.add(id(helper))
            yield from _all(helper["steps"], seen)


def stories(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Rows (newest first) as stories, newest first. A prompt row heads the actions with
    its prompt id; a session row is a story of its own; a call's result row is folded
    into the call. Rows with no prompt id stand alone.

    A helper agent's (subagent's) steps go together, oldest first, under the "Started a
    helper agent" step that handed it the work (`helper` on that step), when the ids,
    kinds and times show which one it was. Otherwise they go on their prompt's story,
    in `threads`, or are a `helper` story of their own when the prompt isn't shown."""
    rows = list(rows)
    results = {
        r["tool_use_id"]: r for r in rows if r.get("decision") == "result" and r.get("tool_use_id")
    }
    # What a call did in the sandbox goes on the call's own step when the call is here
    # too; otherwise the effects row is the step.
    called = {r.get("tool_use_id") for r in rows if r.get("decision") in ("allow", "deny", "error")}
    sandbox = {
        r["tool_use_id"]: r
        for r in rows
        if r.get("decision") == "effects" and r.get("tool_use_id") in called
    }
    steps: list[tuple[Mapping[str, Any], dict[str, Any] | None]] = []
    helpers: dict[str, dict[str, Any]] = {}
    for row in rows:
        folded = row.get("decision") == "effects" and row.get("tool_use_id") in sandbox
        if folded or row.get("decision") in ("result", "session", "prompt"):
            steps.append((row, None))
            continue
        made = _step(row, results, sandbox)
        steps.append((row, made))
        if is_helper(row):
            aid = str(row["agent_id"])
            helper = helpers.setdefault(
                aid,
                {
                    "agent_id": aid,
                    "agent_type": row.get("agent_type") or "",
                    "parent_agent_id": row.get("parent_agent_id") or "",
                    "steps": [],
                },
            )
            helper["agent_type"] = helper["agent_type"] or row.get("agent_type") or ""
            helper["parent_agent_id"] = (
                helper["parent_agent_id"] or row.get("parent_agent_id") or ""
            )
            helper["steps"].append(made)
    for helper in helpers.values():
        helper["steps"].reverse()  # oldest first
        times = [s.get("ts") or 0 for s in helper["steps"]]
        helper["first"], helper["last"] = min(times), max(times)
        helper["label"] = helper["agent_type"] or "helper agent"
    tasks = [
        item
        for _row, item in reversed(steps)  # oldest first, so ties go to the earliest
        if item is not None
        and item["action"]["kind"] == "handoff"
        and item.get("decision") == "allow"
    ]
    _link(tasks, list(helpers.values()))
    for helper in helpers.values():
        # After linking, so a helper's own helpers count too.
        every = list(_all(helper["steps"]))
        helper["blocked"] = sum(1 for r in every if r.get("decision") == "deny")
        helper["failed"] = sum(1 for r in every if r.get("failed"))

    order: list[dict[str, Any]] = []
    by_prompt: dict[str, dict[str, Any]] = {}
    shown_helpers: set[str] = set()
    unplaced: list[tuple[int, dict[str, Any]]] = []
    for row, item in steps:
        decision = row.get("decision")
        if decision == "result":
            continue
        if decision == "session":
            order.append({"kind": "session", "head": row, "steps": []})
            continue
        key = str(row.get("prompt_id") or "")
        if decision == "prompt":
            story = by_prompt.get(key) if key else None
            if story is None:
                story = {"kind": "prompt", "head": row, "steps": []}
                order.append(story)
                if key:
                    by_prompt[key] = story
            else:
                story["head"] = row
            continue
        if item is None:
            continue
        if is_helper(row):
            helper = helpers[str(row["agent_id"])]
            if not helper.get("linked") and helper["agent_id"] not in shown_helpers:
                shown_helpers.add(helper["agent_id"])
                # Placed once every story is known (below).
                unplaced.append((len(order), helper))
            continue
        if not key:
            order.append({"kind": "single", "head": None, "steps": [item]})
            continue
        story = by_prompt.get(key)
        if story is None:
            story = {"kind": "prompt", "head": None, "steps": []}
            by_prompt[key] = story
            order.append(story)
        story["steps"].append(item)
    # A helper with no single handoff (several started at once and none has finished,
    # say) stays with its prompt, as a thread after the prompt's steps. One whose
    # prompt isn't here is a card of its own, where its newest step falls.
    for at, helper in reversed(unplaced):
        story = by_prompt.get(str(helper["steps"][0].get("prompt_id") or ""))
        if story is not None and story["kind"] == "prompt":
            story.setdefault("threads", []).append(helper)
            continue
        # Newest first like every story's steps until the reverse below.
        newest_first = list(reversed(helper["steps"]))
        order.insert(at, {"kind": "helper", "head": None, "helper": helper, "steps": newest_first})
    for story in order:
        story.get("threads", []).sort(key=lambda h: h["first"])  # the first started first
        heads = [story["head"]] if story["head"] else []
        every = list(_all(story["steps"]))
        for helper in story.get("threads", []):
            every += list(_all(helper["steps"]))
        all_rows = heads + every
        story["agent"] = agent_name(next((r.get("agent") for r in all_rows if r.get("agent")), ""))
        story["terminal"] = next((r.get("terminal") for r in all_rows if r.get("terminal")), "")
        story["ts"] = max((r.get("ts") or 0) for r in all_rows) if all_rows else 0
        story["blocked"] = sum(1 for r in every if r.get("decision") == "deny")
        story["failed"] = sum(1 for r in every if r.get("failed"))
        story["steps"].reverse()  # oldest first inside a story: the order it happened
    return order


def tools_in(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """Tool ids seen in stored rows, and each program a role refused as cmd/<program>,
    so the role editor can offer them as tick boxes (hooks don't send a tool list)."""
    found: dict[str, None] = {}
    for row in rows:
        tool = str(row.get("tool") or "")
        # Tab Guard's rows are not tools a role can tick.
        calls = row.get("decision") in ("allow", "deny", "error")
        if calls and "/" in tool and not tool.startswith("tab-guard/"):
            found[tool] = None
        m = _PROGRAMS.match(str(row.get("reason") or ""))
        if row.get("decision") == "deny" and m:
            for p in m.group(1).split(","):
                p = p.strip()
                if p.startswith("cmd/") and len(p) > 4:
                    found[p] = None
    return list(found)[:200]


def trouble(row: Mapping[str, Any]) -> str:
    """A plain warning for a row whose record does not add up, or ""."""
    chain = row.get("chain")
    if chain == "gap":
        return (
            "Some earlier records from this computer haven't arrived. They may still be "
            "on their way, or they were deleted there."
        )
    if chain == "fork":
        return "This record doesn't match the computer's log: it may have been changed."
    return ""
