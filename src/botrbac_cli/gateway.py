"""`botrbac gateway`: one MCP server in front of the person's other MCP servers.

Agents (Claude Code, Codex, Cursor, Gemini CLI, ...) connect to this over stdio. It
connects to each upstream server listed in config.json, exposes their tools as
`<server>__<tool>`, hides the tools the role does not allow, checks every call before
forwarding it, and writes one audit row per call (identifiers and decisions only).
"""

import asyncio
import contextlib
import json
import logging
import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import ClientSession, types
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import __version__, approvals, envfile, handoff, policy, state
from .patterns import normalize_server, safe_tool
from .protect import refusal
from .queue import AuditQueue
from .sealing import describe, seal

logger = logging.getLogger("botrbac.gateway")
SEPARATOR = "__"
SYNC_EVERY = 60.0


def load_config() -> dict[str, Any]:
    """Raises state.Damaged when config.json is there but cannot be read: "no servers"
    would be wrong, and a command that then saved its own list would lose the rest."""
    state.require_intact("config.json")
    return {"servers": (state.read_json("config.json") or {}).get("servers") or {}}


def servers_to_run() -> dict[str, Any]:
    """The servers in config.json that can be started. Only for running them: one bad entry
    must not stop the others, and the agent's log says which was left out."""
    try:
        return dict(load_config()["servers"])
    except state.Damaged as exc:
        data = state.read_json("config.json")
        servers = data.get("servers") if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            print(f"botrbac: {exc}", file=sys.stderr)
            return {}
    usable = {}
    for name, spec in servers.items():
        why = state.server_problem(name, spec)
        if why:
            print(f"botrbac: {state.Damaged('config.json', why)} It was skipped.", file=sys.stderr)
        else:
            usable[name] = spec
    return usable


@dataclass
class Upstream:
    name: str
    session: ClientSession
    tools: list[types.Tool] = field(default_factory=list)


@dataclass
class Route:
    upstream: Upstream
    tool: types.Tool
    tool_id: str


# botrbac's own tools: the person's Vault on the website, for an agent on this computer.
# Checked against the role like any other tool, under these ids.
OWN = "botrbac"
_VAULT_TOOLS = (
    types.Tool(
        name="vault_list",
        description=(
            "List the items in your human's Bot RBAC Vault that this computer may read: "
            "id, name and description. Never a value."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    types.Tool(
        name="vault_read",
        description=(
            "Read one Vault item's value by id (from vault_list). Give a reason in a few "
            "words: your human sees it, and every read is logged. Use the value only for "
            "the task you were given; do not print it or write it to a file."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "The item's id from vault_list."},
                "reason": {"type": "string", "description": "Why you need it, in a few words."},
            },
            "required": ["item_id", "reason"],
            "additionalProperties": False,
        },
    ),
)

# Asks the person about a call the hook blocked (approvals.py). Not checked against the
# role: it runs nothing, and it is what an agent is told to call when the role says no.
_ASK_TOOL = types.Tool(
    name=approvals.TOOL,
    description=(
        "Ask your human to allow a call that Bot RBAC blocked, when the block gave you a "
        "request_id. They see the exact call and choose: just this time, add it to the role, "
        "or no. If they allow it, make exactly the same call again. If they say no, do not "
        "ask again or work around it."
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "request_id": {"type": "string", "description": "The id from the blocked call."}
        },
        "required": ["request_id"],
        "additionalProperties": False,
    },
)
# How long the question stays open in the terminal, and how long the gateway then watches for
# the click on the website, before the agent is told to come back to it.
ANSWER_WAIT = 600.0
CONFIRM_WAIT = 120.0
CONFIRM_EVERY = 5.0


class Asker:
    """The agent's program, as far as it can put a question to the person (MCP elicitation)."""

    def __init__(self, app: Server | None = None):
        self.session: Any = None
        self.request_id: Any = None
        self.form = self.link = False
        if app is None:
            return
        with contextlib.suppress(Exception):
            context = app.request_context
            can = context.session.client_params.capabilities.elicitation  # type: ignore[union-attr]
            if can is None:
                return
            self.session, self.request_id = context.session, context.request_id
            self.link = can.url is not None
            # A client from before the two kinds were told apart says neither: it has forms.
            self.form = can.form is not None or not self.link

    async def choose(self, message: str, choices: list[tuple[str, str]]) -> str:
        """The value chosen, "no" when the person declined, "" when nobody answered."""
        if not self.form:
            return ""
        schema = {
            "type": "object",
            "properties": {
                "answer": {
                    "type": "string",
                    "title": "Allow it?",
                    "oneOf": [{"const": value, "title": title} for value, title in choices],
                }
            },
            "required": ["answer"],
        }
        try:
            async with asyncio.timeout(ANSWER_WAIT):
                result = await self.session.elicit_form(message, schema, self.request_id)
        except Exception as exc:  # noqa: BLE001 - it can still be answered on the website
            print(f"botrbac: could not ask in the terminal: {_reason(exc)}", file=sys.stderr)
            return ""
        if result.action == "decline":
            return "no"
        answer = (result.content or {}).get("answer") if result.action == "accept" else None
        return answer if answer in [value for value, _title in choices] else ""

    async def open(self, message: str, url: str, request_id: str) -> bool:
        """Offer to open the website. False when it cannot, or the person did not want to."""
        if not self.link:
            return False
        try:
            async with asyncio.timeout(ANSWER_WAIT):
                result = await self.session.elicit_url(message, url, request_id, self.request_id)
        except Exception:  # noqa: BLE001
            return False
        return bool(result.action == "accept")


class Gateway:
    def __init__(
        self,
        enforcer: policy.Enforcer,
        queue: AuditQueue,
        agent: str | None = None,
        api: Any = None,
    ):
        self.enforcer = enforcer
        self.queue = queue
        self.agent = agent
        self.api = api
        self.routes: dict[str, Route] = {}
        self.failed: dict[str, str] = {}
        # Exposed name -> botrbac's own tool. Only with a login to ask the website with.
        self.own: dict[str, types.Tool] = {}
        if api is not None:
            for tool in _VAULT_TOOLS:
                self.own[f"{OWN}{SEPARATOR}{tool.name}"] = tool
            state.note_seen(tools=[f"{OWN}/{t.name}" for t in _VAULT_TOOLS])
            state.note_routes(self._offered())

    # ---- upstream servers ------------------------------------------------------

    async def connect(self, stack: AsyncExitStack, servers: dict[str, Any]) -> None:
        for raw_name, spec in servers.items():
            name = normalize_server(str(raw_name))
            try:
                upstream = await _start(stack, name, spec)
            except Exception as exc:  # noqa: BLE001 - one broken server must not stop the rest
                self.failed[name] = type(exc).__name__
                print(f"botrbac: could not start {name}: {_reason(exc)}", file=sys.stderr)
                continue
            self.add(upstream)

    def add(self, upstream: Upstream) -> None:
        for tool in upstream.tools:
            exposed = f"{upstream.name}{SEPARATOR}{safe_tool(tool.name)}"[:128]
            tool_id = f"{upstream.name}/{safe_tool(tool.name)}"
            if exposed in self.routes or exposed in self.own or exposed == approvals.EXPOSED:
                # Two names that clean up the same ("a b" and "a_b"): keep the first, so
                # a role written for one never quietly applies to the other.
                print(
                    f"botrbac: skipped {upstream.name} tool {tool.name!r}: its name clashes "
                    f"with another tool as {exposed}",
                    file=sys.stderr,
                )
                continue
            self.routes[exposed] = Route(upstream, tool, tool_id)
        state.note_seen(tools=[r.tool_id for r in self.routes.values()])
        state.note_routes(self._offered())

    def _offered(self) -> list[str]:
        asks = [approvals.EXPOSED] if self.api is not None else []
        return [*self.routes, *self.own, *asks]

    # ---- MCP handlers ----------------------------------------------------------

    def visible_tools(self) -> list[types.Tool]:
        out = [
            types.Tool(
                name=exposed,
                description=f"[{OWN}] {tool.description}",
                inputSchema=tool.inputSchema,
            )
            for exposed, tool in sorted(self.own.items())
            if self.enforcer.decide(f"{OWN}/{tool.name}").allowed
        ]
        if self.api is not None:
            out.append(
                _ASK_TOOL.model_copy(
                    update={
                        "name": approvals.EXPOSED,
                        "description": f"[{OWN}] {_ASK_TOOL.description}",
                    }
                )
            )
        for exposed, route in sorted(self.routes.items()):
            if not self.enforcer.decide(route.tool_id).allowed:
                continue
            tool = route.tool
            out.append(
                types.Tool(
                    name=exposed,
                    title=tool.title,
                    description=f"[{route.upstream.name}] {tool.description or ''}".strip(),
                    inputSchema=tool.inputSchema,
                    outputSchema=tool.outputSchema,
                    annotations=tool.annotations,
                )
            )
        return out

    async def call(
        self,
        exposed: str,
        arguments: dict[str, Any],
        tool_use_id: str | None = None,
        asker: Asker | None = None,
    ) -> types.CallToolResult:
        # The agent's ids (session, prompt, call, subagent), left by its PreToolUse hook.
        # Provenance only: they never change the decision below.
        ids: dict[str, Any] = await asyncio.to_thread(handoff.take, exposed, arguments, tool_use_id)
        if exposed == approvals.EXPOSED and self.api is not None:
            return await self._ask(arguments, ids, asker or Asker())
        if exposed in self.own:
            return await self._call_own(self.own[exposed], arguments, ids)
        route = self.routes.get(exposed)
        if route is None:
            self._record(
                decision="deny",
                reason="unknown tool",
                tool=f"unknown/{safe_tool(exposed)}",
                agent=self.agent or "mcp-client",
                via="gateway",
                command=describe(arguments),
                **policy.session_fields(),
                **ids,
            )
            return _error(f"Unknown tool {exposed!r}.")
        decision = self.enforcer.decide(route.tool_id)
        row = {
            "tool": route.tool_id,
            "agent": self.agent or "mcp-client",
            "role": decision.role,
            "via": "gateway",
            "command": describe(arguments),
            **policy.session_fields(),
            **ids,
        }
        # Named as an agent names an MCP tool, so it is not read as one of the agent's own.
        named = f"mcp__{route.tool_id.replace('/', '__', 1)}"
        more = envfile.protected_files(self.agent)
        guarded = refusal(named, arguments, None, more) or envfile.refusal(
            self.agent, named, arguments, Path.cwd()
        )
        if guarded:
            self._record(decision="deny", reason="protected file", **row)
            return _error(f"Blocked by Bot RBAC: {route.tool_id}: {guarded}.")
        if not decision.allowed:
            self._record(decision="deny", reason=decision.reason, **row)
            return _error(policy.blocked_text(route.tool_id, decision))
        try:
            result = await route.upstream.session.call_tool(route.tool.name, arguments)
        except Exception as exc:  # noqa: BLE001 - report to the agent, keep the gateway up
            self._record(decision="error", reason=type(exc).__name__, **row)
            return _error(f"{route.upstream.name} failed: {type(exc).__name__}")
        self._record(decision="allow", reason="error" if result.isError else "ok", **row)
        return result

    def _record(self, **row: Any) -> None:
        """Write the audit row. A failure here (a full disk) is reported on stderr and
        changes nothing: told that a finished call failed, an agent would repeat it."""
        try:
            self.queue.add(**row)
        except Exception as exc:  # noqa: BLE001
            print(f"botrbac: could not record this call: {exc}", file=sys.stderr)

    async def _call_own(
        self, tool: types.Tool, arguments: dict[str, Any], ids: dict[str, Any]
    ) -> types.CallToolResult:
        """vault_list and vault_read: the role decides here, the website decides which
        items this computer may read, and the value is in no audit row."""
        tool_id = f"{OWN}/{tool.name}"
        decision = self.enforcer.decide(tool_id)
        agent = self.agent or "mcp-client"
        row = {
            "tool": tool_id,
            "agent": agent,
            "role": decision.role,
            "via": "gateway",
            "command": describe(arguments),
            **policy.session_fields(),
            **ids,
        }
        if not decision.allowed:
            self._record(decision="deny", reason=decision.reason, **row)
            return _error(policy.blocked_text(tool_id, decision))
        try:
            if tool.name == "vault_list":
                body = await asyncio.to_thread(self.api.vault_list, agent)
            else:
                body = await asyncio.to_thread(
                    self.api.vault_read,
                    str(arguments.get("item_id") or ""),
                    str(arguments.get("reason") or ""),
                    agent,
                )
        except Exception as exc:  # noqa: BLE001 - report to the agent, keep the gateway up
            self._record(decision="error", reason=type(exc).__name__, **row)
            return _error(f"The Vault could not be reached: {_vault_trouble(exc)}")
        refused = isinstance(body.get("error"), str)
        self._record(decision="allow", reason="error" if refused else "ok", **row)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(body))],
            structuredContent=body,
            isError=refused,
        )

    # ---- asking the person about a blocked call ----------------------------------

    async def _ask(
        self, arguments: dict[str, Any], ids: dict[str, Any], asker: Asker
    ) -> types.CallToolResult:
        """ask_permission: the question in the terminal, the record on the website. Every
        answer goes through the website, which alone can sign an approval or change a role."""
        request_id = str(arguments.get("request_id") or "")
        row = {
            "tool": f"{OWN}/{approvals.TOOL}",
            "agent": self.agent or "mcp-client",
            "via": "gateway",
            "command": describe(arguments),
            **policy.session_fields(),
            **ids,
        }
        request = await asyncio.to_thread(approvals.get, request_id)
        if request is None:
            self._record(decision="allow", reason="error", **row)
            return _error(
                "There is no open request with this id: it was used, or it is more than a day "
                "old. Make the blocked call again to get a new one."
            )
        if request.get("refused"):
            self._record(decision="allow", reason="ok", **row)
            return _said_no()
        try:
            result = await self._settle(request, asker)
        except Exception as exc:  # noqa: BLE001 - report to the agent, keep the gateway up
            self._record(decision="error", reason=type(exc).__name__, **row)
            return _error(
                f"The person could not be asked: {_ask_trouble(exc)} The call stays blocked."
            )
        self._record(decision="allow", reason="ok", **row)
        return result

    async def _settle(self, request: dict[str, Any], asker: Asker) -> types.CallToolResult:
        site = await asyncio.to_thread(self.api.request_permission, _for_site(request, asker))
        if site.get("status") == "pending" and not site.get("wants_role"):
            message, choices = _question(request, site)
            answer = await asker.choose(message, choices)
            if answer:
                site = await asyncio.to_thread(self.api.answer_permission, request["id"], answer)
        if site.get("status") == "pending" and site.get("wants_role"):
            site = await self._confirmed(request, site, asker)
        return await asyncio.to_thread(self._outcome, request, site)

    async def _confirmed(
        self, request: dict[str, Any], site: dict[str, Any], asker: Asker
    ) -> dict[str, Any]:
        """The person chose "add to role": that takes a click on the website, where only
        they are signed in. Watch for it a while, so the agent can go straight on."""
        opened = await asker.open(
            "Confirm on the Bot RBAC site to add this to the role.",
            str(site.get("url") or ""),
            request["id"],
        )
        if not opened:
            return site
        loop = asyncio.get_running_loop()
        until = loop.time() + CONFIRM_WAIT
        while site.get("status") == "pending" and loop.time() < until:
            await asyncio.sleep(CONFIRM_EVERY)
            site = await asyncio.to_thread(self.api.request_permission, _for_site(request, asker))
        return site

    def _outcome(self, request: dict[str, Any], site: dict[str, Any]) -> types.CallToolResult:
        """Put the website's answer into force here, and tell the agent what to do next."""
        status = site.get("status")
        if status == "once":
            why = approvals.accept(request, site.get("grant"))
            if not why:
                return _text(
                    "Allowed, just this time. Make exactly the same call again within "
                    f"{int(site.get('minutes') or 10)} minutes; it works once."
                )
            approvals.forget(request["id"])
            return _error(
                f"The approval cannot be used here: {why}. Make the blocked call again to get "
                "a new request."
            )
        if status == "role":
            policy.refresh(self.api)
            approvals.forget(request["id"])
            return _text(f"Added to the role {site.get('role_name')!r}. Make the call again.")
        if status == "denied":
            approvals.refuse(request["id"])
            return _said_no()
        if status == "pending":
            confirm = (
                "The person chose to add this to the role, which they confirm on the website"
                if site.get("wants_role")
                else "Nobody has answered yet. The person can answer on the website"
            )
            return _text(
                f"{confirm}. Show them this link: {site.get('url')} The call stays blocked until "
                "then. Once they say it is done, call ask_permission again with the same "
                "request_id."
            )
        approvals.forget(request["id"])
        return _error("The request has expired. Make the blocked call again to get a new one.")

    # ---- background sync -------------------------------------------------------

    async def keep_synced(self) -> None:
        from .sync import sync

        while True:
            if self.api is not None:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(sync, self.api, self.queue)
            await asyncio.sleep(SYNC_EVERY)

    def server(self) -> Server:
        app: Server = Server("botrbac", version=__version__)

        @app.list_tools()
        async def list_tools() -> list[types.Tool]:
            self._note_agent(app)
            return self.visible_tools()

        @app.call_tool(validate_input=False)
        async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
            self._note_agent(app)
            return await self.call(name, arguments, _tool_use_id(app), Asker(app))

        return app

    def _note_agent(self, app: Server) -> None:
        if self.agent:
            return
        with contextlib.suppress(Exception):
            info = app.request_context.session.client_params.clientInfo  # type: ignore[union-attr]
            self.agent = re.sub(r"[^A-Za-z0-9_.-]", "-", info.name)[:40] or None


# Keys under which an MCP client may send the agent's own call id in a request's
# `_meta` (Claude Code uses the first). Used only to pair the hook's ids with the call.
_META_CALL_IDS = ("claudecode/toolUseId", "toolUseId", "tool_use_id")


def _tool_use_id(app: Server) -> str | None:
    with contextlib.suppress(Exception):
        meta = app.request_context.meta
        extra = meta.model_dump() if meta is not None else {}
        for key in _META_CALL_IDS:
            if isinstance(extra.get(key), str):
                return str(extra[key])
    return None


def _vault_trouble(exc: BaseException) -> str:
    code = str(getattr(exc, "code", "") or "")
    if code == "vault_unavailable":
        return "this Bot RBAC site has no Vault."
    if code == "signature_required":
        return "this computer has no signing key yet. Run: botrbac login"
    return code or type(exc).__name__


def _for_site(request: dict[str, Any], asker: Asker) -> dict[str, Any]:
    """What the website is told about a blocked call: the tool, the programs and the digest.
    What the call says goes only with Record commands on, sealed to the website's key."""
    body = {k: request[k] for k in ("id", "tool", "agent", "shell", "programs", "digest")}
    body["terminal"] = asker.form  # else the website notifies the person
    key = policy.command_key()
    if key and request.get("text"):
        body["command"] = seal(key, request["id"], str(request["text"]))
    return body


def _question(request: dict[str, Any], site: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    """The question as the person reads it, and what they can choose."""
    agent = str(request.get("agent") or "An agent")
    shared = [str(name) for name in site.get("others") or []]
    role = str(site.get("role_name") or "")
    used = f" (also used by {', '.join(shared)})" if shared else ""
    what = "run a command" if request.get("shell") else f"use {request['tool']}"
    lines = [
        f"{agent} wants to {what} that the role {role!r}{used} does not allow:",
        "",
        approvals.shown(request),
        "",
        f"In {request.get('folder')}",
    ]
    if request.get("programs"):
        lines.append(f"Programs it runs: {', '.join(request['programs'])}")
    choices = [("once", "Just this time")]
    add = ", ".join(str(p) for p in site.get("add") or [])
    if add:
        to = f"a copy of {role}, for this computer" if site.get("copies") else role
        lines.append(f"Add to role would add: {add}")
        choices.append(("role", f"Add to {to} (confirm on the site)"))
    choices.append(("no", "No"))
    return "\n".join(lines), choices


def _ask_trouble(exc: BaseException) -> str:
    code = str(getattr(exc, "code", "") or "")
    if code == "signature_required":
        return "this computer has no signing key yet. They can run: botrbac login."
    if code == "too_many_requests":
        return "too many requests are waiting. They can answer those first, in the Inbox."
    if code == "paused":
        return "this computer is paused: its role is No tools."
    if code in ("answered", "expired"):
        return "the request was answered or has expired. Call ask_permission again to see."
    if code == "Not Found":
        return "this Bot RBAC site is older than botrbac here and cannot take requests."
    return f"the Bot RBAC site could not be reached ({code or type(exc).__name__})."


def _said_no() -> types.CallToolResult:
    return _error(
        "The person said no. Do not ask again or look for a way around it; carry on without "
        "this call, or tell them what you cannot do."
    )


def _text(message: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=message)])


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=message)], isError=True
    )


async def _all_tools(session: ClientSession) -> list[types.Tool]:
    tools: list[types.Tool] = []
    cursor = None
    for _ in range(50):
        page = await session.list_tools(cursor) if cursor else await session.list_tools()
        tools.extend(page.tools)
        cursor = page.nextCursor
        if not cursor:
            break
    return tools


@contextlib.asynccontextmanager
async def _open(spec: dict[str, Any]) -> AsyncIterator[ClientSession]:
    """A client session to one upstream: {command, args, env} or {url, headers}."""
    if spec.get("url"):
        async with (
            streamablehttp_client(str(spec["url"]), headers=dict(spec.get("headers") or {})) as (
                read,
                write,
                _,
            ),
            ClientSession(read, write) as session,
        ):
            yield session
        return
    params = StdioServerParameters(
        command=str(spec["command"]),
        args=[str(a) for a in spec.get("args") or []],
        env={**os.environ, **{str(k): str(v) for k, v in (spec.get("env") or {}).items()}},
        cwd=spec.get("cwd"),
    )
    async with (
        stdio_client(params, errlog=sys.stderr) as (read, write),
        ClientSession(read, write) as session,
    ):
        yield session


def _reason(exc: BaseException) -> str:
    """One line for a failure, looking inside the group a transport's tasks raise."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return str(exc) or type(exc).__name__


async def _start(stack: AsyncExitStack, name: str, spec: dict[str, Any]) -> Upstream:
    """Open one upstream in a task of its own and wait until it has listed its tools.

    A transport runs background tasks, and one that fails (a web server that cannot be
    reached) cancels whatever task opened it. Opened in the gateway's own task, that took
    every other server down with it. In its own task, only that upstream is lost. The
    task stays until the gateway closes, so the transport is closed where it was opened.
    """
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[Upstream] = loop.create_future()
    done = asyncio.Event()

    async def run() -> None:
        try:
            async with _open(spec) as session:
                await session.initialize()
                upstream = Upstream(name, session, await _all_tools(session))
                if not ready.done():
                    ready.set_result(upstream)
                await done.wait()
        except BaseException as exc:  # noqa: BLE001 - reported below, never raised into the gateway
            if not ready.done():
                # Cancelled by its own transport's failure, or failed outright.
                ready.set_exception(RuntimeError(_reason(exc)))
            elif not done.is_set() and not isinstance(exc, asyncio.CancelledError):
                print(f"botrbac: lost {name}: {_reason(exc)}", file=sys.stderr)
            if isinstance(exc, asyncio.CancelledError):
                raise  # cancelled stays cancelled: `close` below, or the loop shutting down

    task = asyncio.create_task(run(), name=f"botrbac-upstream-{name}")

    async def close() -> None:
        done.set()
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(task, 5)
        if ready.done() and not ready.cancelled():
            ready.exception()  # read, so one nobody waited for is not reported at exit

    stack.push_async_callback(close)
    return await ready


async def serve(agent: str | None, api: Any) -> None:
    gateway = Gateway(policy.Enforcer(), AuditQueue(), agent, api)
    if api is not None and gateway.enforcer.stale():
        await asyncio.to_thread(policy.refresh, api)
    async with AsyncExitStack() as stack:
        # Without any server the agent still has the Vault tools.
        await gateway.connect(stack, servers_to_run())
        app = gateway.server()
        syncer = asyncio.create_task(gateway.keep_synced())
        try:
            async with stdio_server() as (read, write):
                await app.run(read, write, app.create_initialization_options())
        finally:
            syncer.cancel()
            if api is not None:
                from .sync import sync

                with contextlib.suppress(Exception):
                    await asyncio.to_thread(sync, api, gateway.queue)
