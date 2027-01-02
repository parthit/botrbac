"""The MCP server, tool registration and the ASGI app.

The MCP endpoint creates a fresh stateless `StreamableHTTPSessionManager` per
request and runs it inside that request. The SDK's own `streamable_http_app()`
needs its session manager started by the ASGI lifespan; that works under uvicorn,
but on serverless runtimes the lifespan may be skipped or may not have finished
before the first request arrives. In stateless JSON mode no state is shared
between requests, so a per-request manager behaves identically and does not
depend on lifespan at all.
"""

import hashlib
import hmac
import inspect
import json
import logging
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import partial
from time import time
from typing import Any

import anyio.to_thread
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.extension import Extension
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceNotFoundError, ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, InputRequiredResult, TextContent
from mcp.types import Resource as MCPResource
from mcp.types import Tool as MCPTool
from pydantic import AnyUrl, ValidationError
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import Receive, Scope, Send

from botrbac_cli import __version__

from . import apps as apps_module
from . import audit as audit_module
from . import paging
from .access import OWNER_INDEX, REQUEST_TTL, AccessRequest, AccessRequests, AccessService
from .agent_roles import (
    ROLE_PATH_PARAM,
    AgentRoleMiddleware,
    AgentRoles,
    current_agent_role,
    under_role,
)
from .apikeys.http import Lookup as KeyLookup
from .apikeys.http import Sender as KeySender
from .apikeys.service import KeysService
from .asks import Asks
from .attachment_route import attachment_download_route
from .audit import audit_owner
from .auth import (
    BearerAuthMiddleware,
    Principal,
    caller_tag,
    current_actor,
    current_guest,
    current_principal,
    guest_partition,
)
from .bodylimit import DEFAULT_LIMIT, SMALL_LIMIT, BodyLimitMiddleware
from .bridge import Mailbox
from .bridge.plans import StepLeases
from .clocks import Clocks
from .config import Settings, setting_name
from .dashboard import build_dashboard
from .dashboard_context import DashboardContext
from .drive_client import (
    BotNotConnectedError,
    DriveClient,
    GoogleDriveClient,
    GoogleOwnerDriveClient,
    LazyBotDriveClient,
    OwnerDriveClient,
    RoutingDriveClient,
    drive_not_connected_message,
    oauth_credentials,
)
from .drop_storage import (
    BlobApi,
    BlobBudget,
    BlobParts,
    BlobSigner,
    VercelBlobApi,
    blob_configured,
    blob_signer_from_env,
)
from .drops import DropBox, drop_partition
from .events.extension import EventsExtension
from .events.feature import Events
from .external import ExternalShares, acting_as
from .gmail.client import GmailApi, GmailOAuth, HttpGmailApi
from .gmail.service import GmailService
from .google_calendar.client import CalendarApi, CalendarOAuth, HttpCalendarApi
from .google_calendar.service import CalendarService
from .half_characters import replace_halves
from .handoffs.guard import HandedFiles, current_opening
from .handoffs.service import Handoffs
from .handoffs.shared import Shared as SharedLists
from .item_vault import ItemVault
from .key_rotation import KeyRotation
from .limits import Limits, Subject
from .mcp_oauth import MAX_BODY as OAUTH_MAX_BODY
from .mcp_oauth import McpOAuth, protected_resource_metadata_url
from .metrics import Metrics, prometheus_route, usable_metrics_token
from .monitors import FILE as FILE_CHANGED
from .monitors import MAIL as MAIL_ARRIVED
from .monitors import Monitors, Source
from .notify import MailSettings, RequestNotifier, send_smtp
from .notify import Sender as MailSender
from .notion.client import HttpNotionApi, NotionApi, NotionOAuth
from .notion.service import NotionService
from .oauth import GoogleOAuthClient, OAuthClient
from .observability import (
    ObservabilityMiddleware,
    install_log_record_ids,
    server_error,
    tool_call,
)
from .onedrive.client import HttpOneDriveApi, OneDriveApi, OneDriveOAuth
from .onedrive.service import OneDriveService
from .ops import READY_PATH, readiness_route, sweep_route, tick_route, usable_cron_secret
from .orgs import APP, TERMINAL, Orgs, conn_id
from .outlook.calendar import OutlookCalendarService
from .outlook.client import HttpOutlookApi, OutlookApi
from .outlook.mail import OutlookService
from .pages.common import DROP_FORM_OVERHEAD, DROP_PIECE_LIMIT, DROP_UPLOAD_LIMIT
from .policy import (
    ATTACHMENT_PERMISSIONS,
    TWITTER_WRITE_TOOLS,
    CodedToolError,
    coded_error_result,
    guarded_tool,
    holds_permission,
    may_call,
    may_call_now,
    record_bad_arguments,
    require,
)
from .public_site import legal_routes
from .ratelimit import AuthFailureLimitApp, RateLimitApp
from .rendering import render_plain
from .request_memo import RequestMemoMiddleware
from .scope import NOT_IN_SCOPE, FileRef, ScopeGuard
from .security_headers import SecurityHeadersMiddleware, TimingMiddleware
from .server_card import server_card_routes
from .service import DriveService
from .setup_check import setup_steps
from .shared_sources import DriveSharedSource, SharedWithMe
from .site_notice import SiteNotice
from .store import (
    EXTERNAL_ALLOWLIST_KEY,
    GMAIL_ALLOWLIST_KEY,
    GOOGLE_CALENDAR_ALLOWLIST_KEY,
    KEY_PREFIX,
    NOTION_ALLOWLIST_KEY,
    ONEDRIVE_ALLOWLIST_KEY,
    OUTLOOK_ALLOWLIST_KEY,
    OUTLOOK_CALENDAR_ALLOWLIST_KEY,
    TWITTER_ACTIONS_KEY,
    TWITTER_ALLOWLIST_KEY,
    ActivityLog,
    Allowlist,
    FirstReads,
    HiddenFiles,
    KeyValueStore,
    MemoryStore,
    PostgresStore,
    PrefixedStore,
    SignedStore,
    TenantDirectory,
    TokenVault,
    build_store,
    signing_key,
)
from .store.change import change_key
from .store.keys import HANDOFFS_USED_KEY, SHARED_LISTS_KEY
from .tasks import Tasks
from .terminal import TerminalFeature
from .terminal.feature import MAX_BODY as TERMINAL_AUDIT_MAX_BODY
from .terminal.handoffs import agent as computer
from .terminal.sealing_keys import same_person
from .tool_families import FAMILIES, FOLDED, as_called, asked_as, left_out, merged, route
from .tool_listing import TeamworkUse, ToolListing, hidden_tools, not_set_up
from .tools import access as access_tools
from .tools import ask as ask_tools
from .tools import checkouts as checkout_tools
from .tools import discovery as discovery_tools
from .tools import drive as drive_tools
from .tools import drops as drop_tools
from .tools import gmail as gmail_tools
from .tools import google_calendar as google_calendar_tools
from .tools import handoffs as handoff_tools
from .tools import keys as keys_tools
from .tools import mailbox as mailbox_tools
from .tools import notion as notion_tools
from .tools import onedrive as onedrive_tools
from .tools import outlook as outlook_tools
from .tools import shared as shared_tools
from .tools import tasks as task_tools
from .tools import time as time_tools
from .tools import twitter as twitter_tools
from .tools import uploads as upload_tools
from .tools import vault as vault_tools
from .tools.instructions import (
    GMAIL_INSTRUCTIONS,
    GOOGLE_CALENDAR_INSTRUCTIONS,
    INSTRUCTIONS,
    KEYS_INSTRUCTIONS,
    MAILBOX_INSTRUCTIONS,
    NOTION_CREATE_INSTRUCTIONS,
    NOTION_INSTRUCTIONS,
    ONEDRIVE_INSTRUCTIONS,
    OUTLOOK_CALENDAR_INSTRUCTIONS,
    OUTLOOK_INSTRUCTIONS,
    PAIRING_INSTRUCTIONS,
    SHARED_INSTRUCTIONS,
    TEAMWORK_INSTRUCTIONS,
    TWITTER_INSTRUCTIONS,
    TWITTER_POST_INSTRUCTIONS,
)
from .twitter.client import HttpTwitterApi, TwitterApi, TwitterOAuth
from .twitter.service import TwitterActions, TwitterService
from .uploads import DirectUploads, UploadSessions
from .wag import IssuerKeys, issuer_hosts
from .wake import DEFAULT_ALLOWLIST, WakeSettings, decode_kek
from .webpush import PushError, PushNotifier, VapidKeys

logger = logging.getLogger(__name__)


MCP_PATH = "/mcp"
# The same endpoint, narrowed to one of the caller's named roles (agent_roles.py).
ROLE_MCP_PATH = f"{MCP_PATH}/role/{{{ROLE_PATH_PARAM}}}"
HEALTH_PATH = "/health"
# The names probes and load balancers try first: the same two answers.
LIVE_ALIAS = "/healthz"
READY_ALIAS = "/readyz"
# /health's "reason" when it answers 503. A setting with a value the app can't use (the
# function logs say which: search for "misconfigured"), or no database on Vercel.
HEALTH_MISCONFIGURED = "misconfigured"
HEALTH_STORAGE_MISSING = "storage_missing"


class UnguardedToolError(TypeError):
    """A tool was registered without the role check for its own name."""


# Schema keywords whose value is itself a schema, a list of them, or a map of them.
_SCHEMA_CHILD = ("items", "additionalProperties", "not", "if", "then", "else")
_SCHEMA_LIST = ("anyOf", "allOf", "oneOf", "prefixItems")
_SCHEMA_MAP = ("properties", "$defs", "definitions", "patternProperties")


def _without_titles(schema: Any) -> Any:
    """A JSON schema without its `title` annotations, and without a `null` default: an
    argument that is not required and may be null already says so. Pydantic writes one on every
    argument ("File Id" for `file_id`) and on the schema itself; they repeat the names
    and no client checks arguments against them. An argument that is itself called
    `title` is a key under `properties`, not an annotation, and stays."""
    if not isinstance(schema, dict):
        return schema
    lean: dict[str, Any] = {}
    for key, value in schema.items():
        if (key == "title" and isinstance(value, str)) or (key == "default" and value is None):
            continue
        if key in _SCHEMA_MAP and isinstance(value, dict):
            lean[key] = {name: _without_titles(sub) for name, sub in value.items()}
        elif key in _SCHEMA_LIST and isinstance(value, list):
            lean[key] = [_without_titles(sub) for sub in value]
        elif key in _SCHEMA_CHILD:
            lean[key] = _without_titles(value)
        else:
            lean[key] = value
    return lean


def _plain_optionals(schema: dict[str, Any]) -> dict[str, Any]:
    """An optional argument written as its type alone, and not as "that type, or null". Left
    out and null mean the same to every tool here, and null is still taken when it is sent."""
    needed = schema.get("required") or ()
    args = {}
    for name, arg in (schema.get("properties") or {}).items():
        kinds = arg.get("anyOf") if isinstance(arg, dict) and name not in needed else None
        if kinds and len(kinds) > 1 and {"type": "null"} in kinds:
            kinds = [kind for kind in kinds if kind != {"type": "null"}]
            rest = {k: v for k, v in arg.items() if k != "anyOf"}
            arg = {**kinds[0], **rest} if len(kinds) == 1 else {"anyOf": kinds, **rest}
            if "enum" in arg:
                arg["enum"] = [value for value in arg["enum"] if value is not None]
        args[name] = arg
    return {**schema, "properties": args} if args else schema


def lean_tool(tool: MCPTool) -> MCPTool:
    """`tool` as tools/list sends it: the same name, description, arguments and hints,
    without what says nothing. Every assistant reads the whole list into its context each
    time it connects, so its size is paid on every session.

    Left out: the `title` annotations, `null` defaults and "or null" in the argument schema, and an
    output schema that only says "an object" (what every tool here returns). What a tool
    accepts, requires and returns is unchanged; a tool with a real output schema keeps it."""
    update: dict[str, Any] = {"input_schema": _plain_optionals(_without_titles(tool.input_schema))}
    output = tool.output_schema
    if (
        output is not None
        and set(output) <= {"type", "title", "additionalProperties"}
        and output.get("type") == "object"
        and output.get("additionalProperties") is True
    ):
        update["output_schema"] = None
    return tool.model_copy(update=update)


def _description(fn: Callable[..., Any], given: str | None) -> str | None:
    """A tool's docstring as an assistant reads it: no source indentation, and each
    paragraph on one line."""
    text = given if given is not None else fn.__doc__
    if not text:
        return None
    return "\n\n".join(" ".join(part.split()) for part in inspect.cleandoc(text).split("\n\n"))


# The requests a client may open with: up to 2025-11-25, and from 2026-07-28. The answer to
# each carries the instructions.
_OPENINGS = frozenset({"initialize", "server/discover"})


class ScopedMCP(MCPServer[Any]):
    """An MCPServer that only lists the tools the caller's role may use and this person has
    set up, and only registers tools that check that role.

    What is listed is about size, not safety: a tool left out because its service is not
    connected answers a call by name exactly as if it had been listed.

    The role check, the audit row and the error mapping all live in `policy.require`.
    Registration is the one place every tool passes through, so it is where a tool
    without that wrapper (or wrapped for another tool's name) is refused: the app fails
    to start instead of serving a tool nothing checks.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # (tool name, services merged into it, arguments left out) -> (the argument schema
        # it was made from, the tool as listed).
        self._lean: dict[
            tuple[str, frozenset[str], frozenset[str]], tuple[dict[str, Any], MCPTool]
        ] = {}
        # (the tools a part is about, its text); empty means the text as it was given.
        self.instruction_parts: tuple[tuple[frozenset[str], str], ...] = ()
        # What this person has set up, to list only that. None lists all a role allows.
        self.listing: ToolListing | None = None
        # (email, grant id) -> that app's unread mail, or None (Mailbox.waiting_mail).
        self.waiting_mail: Callable[[str, str], dict[str, Any] | None] | None = None
        self.middleware.append(self._opening_for_caller)

    @property
    def lowlevel(self) -> Server[Any]:
        """The SDK's server underneath. It has no public name there, and a session manager
        for one request can only be made from it; every `/mcp` test fails if it moves."""
        return self._lowlevel_server

    async def _opening_for_caller(
        self, ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        """Puts the instructions for the connection that asked into the answer to its first
        request. The caller is already signed in (BearerAuthMiddleware). What this person
        has not set up is a store read, so it is made in a thread."""
        apps_module.shows_apps.set(apps_module.can_show(ctx))
        answer = await call_next(ctx)
        if ctx.method not in _OPENINGS or not isinstance(answer, dict):
            return answer
        principal = current_principal.get()
        missing: frozenset[str] = frozenset()
        if self.listing is not None:
            missing = await anyio.to_thread.run_sync(self.missing_for, principal)
        text = self.instructions_for(principal, missing)
        return answer if text is None else {**answer, "instructions": text}

    def instructions_for(
        self, principal: Principal | None, missing: frozenset[str] = frozenset()
    ) -> str | None:
        """The instructions without the parts about tools this connection is not shown (a
        part switched off for the app, or `missing`: not set up): it is told about a tool
        only when tools/list gives it one. None: the whole text, as for a call with no
        sign-in."""
        if principal is None or not self.instruction_parts:
            return None
        hidden = hidden_tools(missing)
        return "".join(
            text
            for tools, text in self.instruction_parts
            if not tools or any(self._guarded(t) and may_call(principal, t) for t in tools - hidden)
        )

    def missing_for(self, principal: Principal | None) -> frozenset[str]:
        """What `principal` could use here and has not set up. Reads the store."""
        if self.listing is None:
            return frozenset()
        return self.listing.missing(principal, self._guarded)

    def not_set_up(self, principal: Principal | None) -> list[dict[str, str]]:
        """The same for list_allowed, in words for the human. Reads the store."""
        if self.listing is None:
            return []
        return not_set_up(principal, self.missing_for(principal), self._guarded)

    # The rest of MCPServer.add_tool's keywords pass through as they are.
    def add_tool(  # type: ignore[override]
        self, fn: Callable[..., Any], name: str | None = None, **kwargs: Any
    ) -> None:
        tool = name or fn.__name__
        if guarded_tool(fn) != tool:
            raise UnguardedToolError(
                f"tool {tool!r} must be wrapped with policy.require({tool!r}) "
                "below @mcp.tool, so its role check and audit row cannot be skipped"
            )
        kwargs["description"] = _description(fn, kwargs.get("description"))
        super().add_tool(fn, name=name, **kwargs)

    def offers(self, name: str) -> bool:
        """Whether this server has this tool at all, whoever asks."""
        return self._guarded(name)

    def _guarded(self, name: str) -> bool:
        """Registration through `add_tool` already refuses an unchecked tool. This is
        the same test at the point of use, for one put into the tool manager directly."""
        tool = self._tool_manager.get_tool(name)
        return tool is not None and guarded_tool(tool.fn) == name

    async def list_tools(self) -> list[MCPTool]:
        principal = current_principal.get()
        tools = await super().list_tools()
        if principal is None:
            return []
        hidden: frozenset[str] = frozenset()
        if self.listing is not None:
            hidden = hidden_tools(await anyio.to_thread.run_sync(self.missing_for, principal))
        shown = {
            t.name: t
            for t in tools
            if t.name not in hidden and self._guarded(t.name) and may_call(principal, t.name)
        }

        def may_use(what: str) -> bool:
            if what in ATTACHMENT_PERMISSIONS:
                return holds_permission(principal, what)
            return what in shown

        out = []
        for name, tool in shown.items():
            if name in FOLDED and FOLDED[name][0] in shown:
                continue  # an option of the tool that does the same in Google Drive
            also = {
                service: shown[variant.tool].annotations
                for service, variant in FAMILIES.get(name, {}).items()
                if variant.tool in shown
            }
            out.append(apps_module.with_page(self._listed(tool, also, left_out(name, may_use))))
        return out

    async def list_resources(self) -> list[MCPResource]:
        """The pages for chat apps (apps.py), for a client that can show them and a caller
        that may use the tool they belong to."""
        if not apps_module.shows_apps.get():
            return []
        shown = apps_module.pages_for(current_principal.get())
        return [r for r in await super().list_resources() if str(r.uri) in shown]

    async def read_resource(
        self, uri: AnyUrl | str, context: Context[Any, Any] | None = None
    ) -> Iterable[ReadResourceContents] | InputRequiredResult:
        if str(uri) not in apps_module.pages_for(current_principal.get()):
            raise ResourceNotFoundError(f"Unknown resource: {uri}")
        return await super().read_resource(uri, context)

    def _listed(
        self,
        tool: MCPTool,
        also: dict[str, Any] | None = None,
        without: frozenset[str] = frozenset(),
    ) -> MCPTool:
        """`tool` as tools/list sends it (see `lean_tool`), with the services it is merged
        with (tool_families.py), worked out once for each combination."""
        key = (tool.name, frozenset(also or ()), without)
        lean = self._lean.get(key)
        if lean is None or lean[0] is not tool.input_schema:
            full = merged(tool, also or {}, without) if also or without else tool
            lean = (tool.input_schema, lean_tool(full))
            self._lean[key] = lean
        return lean[1]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        """A call from a client comes with a `context`, and a refusal is then an answer with
        a code. Code that calls a tool directly has none, and gets the exception."""
        if context is None:
            return await self._call(name, arguments, None)
        try:
            return await self._with_mail_notice(name, await self._call(name, arguments, context))
        except CodedToolError as exc:
            return coded_error_result(f"Error executing tool {name}: {exc}", exc)
        except ToolError as exc:
            # The SDK wraps what a tool raised in "Error executing tool <name>: ..." and keeps
            # the original as `exc.__cause__`. Keep that text and add the stable code for
            # clients that read structuredContent. tests/test_instructions.py fails if an
            # SDK upgrade changes this.
            cause = exc.__cause__
            if not isinstance(cause, CodedToolError):
                known = self._tool_manager.get_tool(name) is not None
                code = "tool_error" if known else "unknown_tool"
                cause = CodedToolError(code, str(exc))
            return coded_error_result(str(exc), cause)

    async def _call(
        self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None
    ) -> CallToolResult | InputRequiredResult:
        # Observed only (observability.py): the call's result and errors pass through.
        with tool_call(name, known=self._tool_manager.get_tool(name) is not None) as seen:
            if self._tool_manager.get_tool(name) is not None and not self._guarded(name):
                logger.error("refused tool %r: it has no role check", name)
                raise ToolError(f"Permission denied: '{name}' is not available")
            # The same job on another service is another registered tool, with its own
            # role check and Activity row (tool_families.py).
            try:
                tool, arguments = route(name, arguments, self._guarded)
            except CodedToolError:
                await record_bad_arguments(name)
                raise
            unknown = self._unknown_arguments(name, tool, arguments)
            if unknown is not None:
                await record_bad_arguments(tool)
                raise unknown
            try:
                result = await super().call_tool(tool, arguments, context)
            except ToolError as exc:
                cause = exc.__cause__
                if isinstance(cause, ValidationError):
                    await record_bad_arguments(tool)
                    raise self._bad_arguments(name, tool, cause) from None
                if tool == name:
                    raise
                if isinstance(cause, CodedToolError):
                    said = as_called(str(cause), tool, name)
                    cause = CodedToolError(cause.code, said, retryable=cause.retryable)
                raise ToolError(as_called(str(exc), tool, name)) from cause
            if tool != name and isinstance(result, CallToolResult) and result.is_error:
                result = _refused_as(result, tool, name)
            seen.done(result)
            return result

    def _unknown_arguments(
        self, called: str, name: str, arguments: dict[str, Any]
    ) -> CodedToolError | None:
        """A refusal when `arguments` holds something the tool does not take, or None. Left
        alone, it would be ignored: an assistant that asks for OneDrive where only Drive is
        possible would act on Drive and not know. Left out are an argument sent as null and,
        when the service behind has none, one of the listed tool's that is at its default or
        that the list requires (`mime_type` for OneDrive, which goes by the file's name)."""
        tool = self._tool_manager.get_tool(name)
        if tool is None or not isinstance(arguments, dict):
            return None
        takes = tool.parameters.get("properties", {})
        listed = self._tool_manager.get_tool(called) if called != name else None
        usual = listed.parameters.get("properties", {}) if listed else {}
        asked_for = listed.parameters.get("required", ()) if listed else ()
        extra = [
            arg
            for arg, value in arguments.items()
            if arg not in takes
            and value is not None
            and arg not in asked_for
            and not (arg in usual and value == usual[arg].get("default"))
        ]
        if not extra:
            return None
        # Only names of this server's own are said back: another was made up by the caller.
        ours = {"service", "owner"}.union(
            *(t.parameters.get("properties", {}) for t in self._tool_manager.list_tools())
        )
        named = [arg for arg in extra if arg in ours]
        if len(named) < len(extra):
            named.append("some of the arguments it was sent")
        text = f"does not take {' or '.join(filter(None, [', '.join(named[:-1]), named[-1]]))}."
        return self._argument_error(called, name, text)

    def _bad_arguments(self, called: str, name: str, exc: ValidationError) -> CodedToolError:
        """A missing or wrong argument, said plainly. Never a value that was sent: an
        argument may be a secret."""
        tool = self._tool_manager.get_tool(name)
        takes = list((tool.parameters if tool else {}).get("properties", {}))
        problems = [
            (asked_as(name, called, str(arg)), kind, choices)
            for arg, kind, choices in bad_arguments(exc, takes)
        ]
        return self._argument_error(called, name, in_words(problems))

    def _argument_error(self, called: str, name: str, said: str) -> CodedToolError:
        tool = self._tool_manager.get_tool(name)
        takes = list((tool.parameters if tool else {}).get("properties", {}))
        by = called
        if name != called:
            by += f' with service "{FOLDED[name][1]}"'
        text = f"Invalid input: {by} {said}"
        known = [asked_as(name, called, arg) for arg in takes]
        return CodedToolError("invalid_input", f"{text} It takes: {', '.join(known)}.")

    async def _with_mail_notice(
        self, name: str, result: CallToolResult | InputRequiredResult
    ) -> CallToolResult | InputRequiredResult:
        """`result` with `unread_mail` added when the calling app has mail waiting, so it
        learns of it without a wake-up. Only the number and the senders' names, only to an
        app that may read its mailbox, and never a reason to fail or change the call."""
        principal = current_principal.get()
        if (
            self.waiting_mail is None
            or name in _MAIL_TOOLS
            or principal is None
            or not principal.email
            or not principal.grant_id
            or not may_call_now(principal, "check_messages")
            or not isinstance(result, CallToolResult)
            or result.is_error
            or not isinstance(result.structured_content, dict)
        ):
            return result
        try:
            mail = await anyio.to_thread.run_sync(
                self.waiting_mail, principal.email, principal.grant_id
            )
        except Exception:
            logger.warning("could not look for unread mail", exc_info=True)
            return result
        if mail is None:
            return result
        notice = {"unread_mail": {**mail, "next": MAIL_NOTICE}}
        # In both forms: some clients read only the text, others only structuredContent.
        # The first text stays as it was, for a client that parses it.
        text = TextContent(type="text", text=json.dumps(notice, ensure_ascii=False))
        return result.model_copy(
            update={
                "content": [*result.content, text],
                "structured_content": {**result.structured_content, **notice},
            }
        )


# Tools whose own answer is about the mailbox: no notice on top.
_MAIL_TOOLS = frozenset(
    {"check_messages", "list_inbox", "get_thread", "mark_read", "reply", "search_messages"}
)
MAIL_NOTICE = (
    "From Bot RBAC. Finish what your human asked first, then call check_messages or tell them."
)


def _refused_as(result: CallToolResult, tool: str, called: str) -> CallToolResult:
    """An error result of `tool`, in the words of the client that called `called`."""
    content = [
        c.model_copy(update={"text": as_called(c.text, tool, called)})
        if isinstance(c, TextContent)
        else c
        for c in result.content
    ]
    data = result.structured_content
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        data = {**data, "message": as_called(data["message"], tool, called)}
    return result.model_copy(update={"content": content, "structured_content": data})


# What an argument of the wrong type must be, by the start of Pydantic's error type. Its own
# text is not used: it quotes what was sent.
_MUST_BE = (
    ("string", "text"),
    ("int", "a whole number"),
    ("float", "a number"),
    ("bool", "true or false"),
    ("list", "a list"),
    ("dict", "an object"),
)


def bad_arguments(exc: ValidationError, takes: list[str]) -> list[tuple[str, str, str]]:
    """(argument, "missing" or "wrong", what it must be) for each argument at fault, once.
    Only an argument's own name: a key inside an object was sent by the caller."""
    found: dict[str, tuple[str, str, str]] = {}
    for error in exc.errors(include_url=False, include_input=False):
        arg = str(error["loc"][0]) if error["loc"] else ""
        if arg not in takes or arg in found:
            continue
        kind = error["type"]
        if kind == "missing" and len(error["loc"]) == 1:
            found[arg] = (arg, "missing", "")
        elif kind == "literal_error":
            allowed = str((error.get("ctx") or {}).get("expected") or "")
            found[arg] = (arg, "wrong", f"one of: {allowed}")
        elif len(error["loc"]) > 1 and isinstance(error["loc"][1], int):
            found[arg] = (arg, "wrong", "a list of the values its description names")
        else:
            must = next((words for start, words in _MUST_BE if kind.startswith(start)), "")
            found[arg] = (arg, "wrong", must)
    return list(found.values())


def in_words(problems: list[tuple[str, str, str]]) -> str:
    """The rest of a sentence that starts with the tool's name."""
    missing = [arg for arg, kind, _ in problems if kind == "missing"]
    parts = []
    if missing:
        parts.append("needs " + " and ".join(filter(None, [", ".join(missing[:-1]), missing[-1]])))
    for arg, kind, must in problems:
        if kind == "wrong":
            parts.append(f"needs {arg} to be {must}" if must else f"cannot use that {arg}")
    return ("; ".join(parts) or "was given arguments it cannot use") + "."


def create_mcp(
    service: DriveService,
    access: AccessService | None = None,
    mailbox: Mailbox | None = None,
    shares: ExternalShares | None = None,
    notion: NotionService | None = None,
    drops: DropBox | None = None,
    onedrive: OneDriveService | None = None,
    uploads: UploadSessions | None = None,
    notion_create: bool = False,
    twitter: TwitterService | None = None,
    twitter_post: bool = False,
    twitter_engage: bool = False,
    gmail: GmailService | None = None,
    outlook: OutlookService | None = None,
    outlook_calendar: OutlookCalendarService | None = None,
    keys: KeysService | None = None,
    item_vault: ItemVault | None = None,
    listing: ToolListing | None = None,
    asks: Asks | None = None,
    base_url: str = "",
    google_calendar: CalendarService | None = None,
    extensions: Sequence[Extension] = (),
    tasks: Tasks | None = None,
    clocks: Clocks | None = None,
    monitors: Monitors | None = None,
    handoffs: Handoffs | None = None,
) -> ScopedMCP:
    """The server with its tools. A tool that comes with an extension passes the same role
    check at registration (`ScopedMCP.add_tool`). A request method of its own does not: its
    handler checks `current_principal` itself."""
    # Each optional part of the instructions, with the tools it is about: a connection is
    # told about a part only when it may call one of them (ScopedMCP.instructions_for).
    parts: list[tuple[frozenset[str], str]] = [
        (frozenset(), INSTRUCTIONS),
        (frozenset({"request_link"}), PAIRING_INSTRUCTIONS),
        (frozenset({"send_message"}), MAILBOX_INSTRUCTIONS),
        (frozenset({"list_plans", "read_board"}), TEAMWORK_INSTRUCTIONS),
        (frozenset({"list_shared_with_me"}), SHARED_INSTRUCTIONS),
    ]
    if notion is not None:
        parts.append((frozenset({"notion_list_pages"}), NOTION_INSTRUCTIONS))
        if notion_create:
            parts.append((frozenset({"notion_create_page"}), NOTION_CREATE_INSTRUCTIONS))
    if onedrive is not None:
        parts.append((frozenset({"onedrive_list_folder"}), ONEDRIVE_INSTRUCTIONS))
    if twitter is not None:
        parts.append((frozenset({"twitter_list_allowed"}), TWITTER_INSTRUCTIONS))
        if twitter_post or twitter_engage:
            parts.append((TWITTER_WRITE_TOOLS, TWITTER_POST_INSTRUCTIONS))
    if gmail is not None:
        parts.append((frozenset({"gmail_list_allowed"}), GMAIL_INSTRUCTIONS))
    if google_calendar is not None:
        parts.append((frozenset({"google_calendar_list_allowed"}), GOOGLE_CALENDAR_INSTRUCTIONS))
    if outlook is not None:
        parts.append((frozenset({"outlook_list_allowed"}), OUTLOOK_INSTRUCTIONS))
    if outlook_calendar is not None:
        parts.append((frozenset({"outlook_calendar_list_allowed"}), OUTLOOK_CALENDAR_INSTRUCTIONS))
    if keys is not None:
        parts.append((frozenset({"keys_list"}), KEYS_INSTRUCTIONS))
    mcp = ScopedMCP(
        "bot-rbac",
        instructions="".join(text for _, text in parts),
        version=__version__,
        extensions=extensions,
        log_level="WARNING",
        # A stream of changes to the tool list would hold a request open until the hosting
        # platform's time limit, and nothing here announces a change.
        subscriptions=False,
    )
    mcp.instruction_parts = tuple(parts)
    mcp.listing = listing

    handler = access.handle_denial if access is not None else None
    onedrive_handler = access.onedrive_denial if access is not None else None
    guarded = partial(require, on_scope_denied=handler, on_onedrive_denied=onedrive_handler)
    box = mailbox or Mailbox(MemoryStore())
    mcp.waiting_mail = box.waiting_mail
    sessions = uploads or UploadSessions(MemoryStore(), service.max_bytes)
    run_shared = shared_tools.shared_runner(shares)

    # Clients see the tools in the order they are registered here.
    discovery_tools.register(
        mcp, service, notion, onedrive, twitter, gmail, google_calendar, outlook, outlook_calendar
    )
    drive_tools.register(mcp, guarded, service)
    access_tools.register(mcp, access)
    mailbox_tools.register(mcp, guarded, box, sessions)
    checkout_tools.register(mcp, guarded, service, box)
    service.write_gate = checkout_tools.write_gate(box, service.guard.is_in_scope)
    shared_tools.register(mcp, run_shared)
    upload_tools.register(mcp, guarded, service, sessions, run_shared, onedrive)
    drop_tools.register(mcp, drops)
    ask_tools.register(mcp, asks, base_url)
    notion_tools.register(mcp, notion, notion_create)
    onedrive_tools.register(mcp, guarded, onedrive)
    twitter_tools.register(mcp, twitter, twitter_post, twitter_engage)
    gmail_tools.register(mcp, gmail)
    google_calendar_tools.register(mcp, google_calendar)
    outlook_tools.register(mcp, outlook, outlook_calendar)
    keys_tools.register(mcp, keys)
    vault_tools.register(mcp, item_vault)
    if tasks is not None:
        task_tools.register(mcp, guarded, tasks, handoffs)
    if clocks is not None and monitors is not None:
        time_tools.register(mcp, guarded, clocks, monitors)
    if handoffs is not None:
        handoff_tools.register(mcp, guarded, handoffs)

    return mcp


# Requests are authenticated with bearer tokens and the server is reached through a public
# hostname, so the localhost-only Host check would just reject them.
_ANY_HOST = TransportSecuritySettings(enable_dns_rebinding_protection=False)


class StatelessMCPEndpoint:
    """ASGI endpoint that runs a one-shot stateless session manager per request.

    `max_body` is the largest request the SDK reads. It is the limit BodyLimitMiddleware
    already applied to this path: the SDK's own default is smaller than an upload may be."""

    def __init__(self, mcp: ScopedMCP, max_body: int):
        self.mcp = mcp
        self.max_body = max_body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # A stateless server has no stream to resume (GET) or session to end (DELETE); a
        # per-request manager would hold a GET open until the platform timeout.
        if scope.get("method") != "POST":
            response = JSONResponse(
                {"error": "method not allowed; send JSON-RPC requests with POST"},
                status_code=405,
                headers={"Allow": "POST"},
            )
            await response(scope, receive, send)
            return
        manager = StreamableHTTPSessionManager(
            app=self.mcp.lowlevel,
            json_response=True,
            stateless=True,
            security_settings=_ANY_HOST,
            max_request_body_size=self.max_body,
        )
        receive = await replace_halves(receive)
        async with manager.run():
            await manager.handle_request(scope, receive, send)


def _misconfigured_app(exc: ValidationError) -> Starlette:
    problems = [
        {
            "setting": setting_name(".".join(str(p) for p in err["loc"])) or "settings",
            "error": err["msg"],
        }
        for err in exc.errors(include_input=False, include_url=False)
    ]
    logger.error("scoped-drive-mcp is misconfigured: %s", problems)

    async def health(_: Request) -> JSONResponse:
        # Names and messages stay in the log. The public body is only a status and which
        # of the two startup problems it is, so the operator knows what to look for.
        return JSONResponse(
            {"status": "unavailable", "reason": HEALTH_MISCONFIGURED}, status_code=503
        )

    async def unavailable(_: Request) -> JSONResponse:
        return JSONResponse({"error": "server misconfigured"}, status_code=503)

    async def dashboard_unavailable(_: Request) -> Response:
        # Names and messages stay in the log (see health above), so say where to look.
        return Response(
            "This server can't start because one of its settings has a value it can't use. "
            "If you run it, open the function logs where it is hosted (on Vercel: the "
            'project\'s Logs tab) and look for "misconfigured": the line names the setting '
            'and what is wrong with it. Fix it, redeploy, then see "Troubleshooting" in '
            "docs/self-hosting.md if it still fails.",
            status_code=503,
        )

    return Starlette(
        routes=[
            *_probe_routes(health, health),
            Route(MCP_PATH, unavailable, methods=["GET", "POST", "DELETE"]),
            *legal_routes(),
            Route("/{path:path}", dashboard_unavailable, methods=["GET", "POST"]),
        ],
        middleware=[
            Middleware(ObservabilityMiddleware, on_vercel=running_on_vercel),
            Middleware(SecurityHeadersMiddleware),
        ],
        exception_handlers={500: server_error},
    )


def _probe_routes(live: Any, ready: Any) -> list[Route]:
    """Liveness and readiness, each under its own name and the conventional alias."""
    return [
        Route(HEALTH_PATH, live, methods=["GET"]),
        Route(LIVE_ALIAS, live, methods=["GET"]),
        Route(READY_PATH, ready, methods=["GET"]),
        Route(READY_ALIAS, ready, methods=["GET"]),
    ]


def running_on_vercel() -> bool:
    return bool(os.environ.get("VERCEL", "").strip())


STORAGE_MISSING = (
    "This site has no database yet. In the Vercel project, open Storage, create or connect "
    "Upstash for Redis (the free plan is enough) or Neon Postgres, connect it to this "
    "project, then redeploy. Vercel adds the settings for you (KV_REST_API_URL and "
    "KV_REST_API_TOKEN, or DATABASE_URL). Without a database, allowed files, requests and "
    "sign-ins would be lost between requests."
)


def _storage_missing_app(settings: Settings) -> Starlette:
    """On Vercel without Redis: refuse to serve instead of silently using per-instance memory."""
    logger.error("scoped-drive-mcp: %s", STORAGE_MISSING)

    async def health(_: Request) -> JSONResponse:
        return JSONResponse(
            {"status": "unavailable", "reason": HEALTH_STORAGE_MISSING}, status_code=503
        )

    async def unavailable(_: Request) -> JSONResponse:
        return JSONResponse(
            {"error": "server storage is not configured; see /health"}, status_code=503
        )

    async def dashboard_unavailable(_: Request) -> Response:
        # The page lists every step, so whoever sets the site up is not told of one variable
        # after another across several deployments.
        return render_plain(
            "setup.html",
            status_code=503,
            steps=setup_steps(settings, on_vercel=True),
            on_vercel=True,
            problem=STORAGE_MISSING,
        )

    return Starlette(
        routes=[
            *_probe_routes(health, health),
            Route(MCP_PATH, unavailable, methods=["GET", "POST", "DELETE"]),
            *legal_routes(),
            Route("/{path:path}", dashboard_unavailable, methods=["GET", "POST"]),
        ],
        middleware=[
            Middleware(ObservabilityMiddleware, on_vercel=running_on_vercel),
            Middleware(SecurityHeadersMiddleware, hsts=settings.secure_cookies),
        ],
        exception_handlers={500: server_error},
    )


GuardFactory = Callable[[DriveClient, Settings, Callable[[], Mapping[str, str]]], ScopeGuard]


RefreshNote = Callable[[str, bool], None]


def _drive_refresh_noter(vault: TokenVault) -> RefreshNote:
    """Notes on `vault` whether Google renewed the Drive connection, so its Services card
    says "Reconnect needed" once Google has ended it."""

    def note(token: str, ended: bool) -> None:
        if not vault.enabled:
            return
        if ended:
            vault.mark_owner_ended(token)
        else:
            vault.mark_owner_renewed(token)

    return note


def _drive_noter_for_actor(directory: TenantDirectory) -> Callable[[], RefreshNote]:
    """The note for the person a Drive client is being built for. It is bound when the
    client is built (the actor is set then, and clients are cached per person and token),
    not when it refreshes: a refresh can run where the actor is not set, such as a worker
    thread, and must still mark that person's vault, never the admin's."""

    def bind() -> RefreshNote:
        return _drive_refresh_noter(directory.vault_for(current_actor.get() or None))

    return bind


def _bot_factory(
    settings: Settings, noter: Callable[[], RefreshNote] | None = None
) -> Callable[[str], DriveClient]:
    def factory(refresh_token: str) -> DriveClient:
        if not settings.oauth_client_configured:
            raise BotNotConnectedError("GOOGLE_OAUTH_CLIENT_ID/SECRET are not set")
        note = noter() if noter is not None else None
        return GoogleDriveClient(oauth_credentials(settings, refresh_token, note))

    return factory


def _owner_factory(
    settings: Settings, noter: Callable[[], RefreshNote] | None = None
) -> Callable[[str], OwnerDriveClient]:
    def factory(refresh_token: str) -> OwnerDriveClient:
        note = noter() if noter is not None else None
        return GoogleOwnerDriveClient(oauth_credentials(settings, refresh_token, note))

    return factory


def _guest_read_guard(
    routed: DriveClient, settings: Settings, ext_allowlist: Allowlist
) -> ScopeGuard:
    # Guest reads use their own guard. Its only allowlist is the owner's external list,
    # with no ROOT_FOLDER_ID, so the owner's own-bot items never satisfy a guest's check.
    # It is built directly (not with guard_factory) so a test or phase-1 root cannot leak in.
    return ScopeGuard(
        routed,
        None,
        ttl=settings.scope_cache_ttl,
        # Only what this guest may read: shared with everyone paired, or with them by
        # name, and not expired. Cached per (owner, guest).
        # What the owner took out of a shared folder is closed to every paired person.
        lists=lambda: ext_allowlist.lists_for(current_guest.get()),
        allowlist_ttl=settings.allowlist_cache_ttl,
        admin_email=settings.owner_email,
        partition=lambda: guest_partition(current_actor.get(), current_guest.get()),
    )


def _guest_write_guard(
    routed: DriveClient, settings: Settings, ext_allowlist: Allowlist
) -> ScopeGuard:
    # Writes by a paired person's assistant use their own guard: its only allowlist is what
    # the owner marked editable for that person. Cached apart from reads (same owner key
    # prefix, so the owner's changes clear it too).
    return ScopeGuard(
        routed,
        None,
        ttl=settings.scope_cache_ttl,
        lists=lambda: ext_allowlist.lists_for(current_guest.get(), edit=True),
        allowlist_ttl=settings.allowlist_cache_ttl,
        admin_email=settings.owner_email,
        partition=lambda: guest_partition(current_actor.get(), f"w:{current_guest.get() or ''}"),
    )


def _drop_guard(
    routed: DriveClient, settings: Settings, allowed: Callable[[], Mapping[str, str]]
) -> ScopeGuard:
    # Files a paired person sends: held for a while, write-only for the sender. A recipient
    # who saves one writes it into one folder this app makes in their Drive; this guard's
    # only allowlist is that folder.
    return ScopeGuard(
        routed,
        None,
        ttl=settings.scope_cache_ttl,
        allowlist=allowed,
        allowlist_ttl=settings.allowlist_cache_ttl,
        admin_email=settings.owner_email,
        partition=drop_partition,
    )


def _drop_storage(
    settings: Settings,
    kv: KeyValueStore,
    enc_key: str | None,
    blob_api: BlobApi | None,
    blob_signer: BlobSigner | None,
) -> tuple[BlobParts | None, BlobBudget | None, BlobSigner | None]:
    # Held files go to Vercel Blob when a store is connected (tests pass `blob_api`).
    drop_blob: BlobParts | None = None
    drop_budget: BlobBudget | None = None
    if blob_api is None and blob_configured():
        try:
            blob_api = VercelBlobApi()
        except ImportError:
            logger.warning("a Blob store is connected but vercel-blob is not installed")
    if blob_api is not None:
        drop_blob = BlobParts(blob_api, enc_key)
        drop_budget = BlobBudget(
            kv,
            drop_blob,
            monthly_uploads=settings.drop_blob_monthly_uploads,
            held_bytes=settings.drop_blob_storage_mb * 1024 * 1024,
            hold_hours=settings.drop_hold_hours,
        )
        # With the signer (on Vercel, with ENCRYPTION_KEY), the browser moves the bytes
        # to and from Blob itself, sealed with a key per file, through URLs
        # api/blob-sign.mjs signs. Without it every piece goes through this app
        # (tests pass `blob_signer`).
        if blob_signer is None:
            blob_signer = blob_signer_from_env(enc_key, settings.app_base_url)
    else:
        blob_signer = None
    return drop_blob, drop_budget, blob_signer


def _notion_service(
    settings: Settings,
    vault: TokenVault,
    actor_kv: KeyValueStore,
    api_factory: Callable[[str], NotionApi] | None,
    notion_oauth: NotionOAuth | None,
) -> NotionService | None:
    # Notion: offered only when its OAuth client is configured (or a test injects one).
    if notion_oauth is None and settings.notion_configured:
        assert settings.notion_oauth_client_id is not None
        assert settings.notion_oauth_client_secret is not None
        notion_oauth = NotionOAuth(
            settings.notion_oauth_client_id.get_secret_value().strip(),
            settings.notion_oauth_client_secret.get_secret_value().strip(),
            f"{settings.app_base_url}/connect/notion/callback",
        )
    return (
        NotionService(
            lambda: vault,
            Allowlist(actor_kv, NOTION_ALLOWLIST_KEY),
            api_factory or HttpNotionApi,
            notion_oauth,
            base_url=settings.app_base_url,
            max_chars=settings.max_chars,
        )
        if notion_oauth is not None
        else None
    )


def _twitter_service(
    settings: Settings,
    vault: TokenVault,
    actor_kv: KeyValueStore,
    api_factory: Callable[[str], TwitterApi] | None,
    twitter_oauth: TwitterOAuth | None,
) -> TwitterService | None:
    # X: offered only when its OAuth client is configured (or a test injects one).
    if twitter_oauth is None and settings.twitter_configured:
        assert settings.twitter_oauth_client_id is not None
        assert settings.twitter_oauth_client_secret is not None
        twitter_oauth = TwitterOAuth(
            settings.twitter_oauth_client_id.get_secret_value().strip(),
            settings.twitter_oauth_client_secret.get_secret_value().strip(),
            f"{settings.app_base_url}/connect/twitter/callback",
        )
    return (
        TwitterService(
            lambda: vault,
            Allowlist(actor_kv, TWITTER_ALLOWLIST_KEY),
            api_factory or HttpTwitterApi,
            twitter_oauth,
            actions=TwitterActions(actor_kv, TWITTER_ACTIONS_KEY),
            base_url=settings.app_base_url,
            allow_post=settings.twitter_allow_post,
            allow_engage=settings.twitter_allow_engage,
            max_chars=settings.max_chars,
        )
        if twitter_oauth is not None
        else None
    )


def _gmail_service(
    settings: Settings,
    vault: TokenVault,
    actor_kv: KeyValueStore,
    api_factory: Callable[[str], GmailApi] | None,
    gmail_oauth: GmailOAuth | None,
) -> GmailService | None:
    # Gmail: offered only when its own OAuth client is configured (or a test injects one).
    if gmail_oauth is None and settings.gmail_configured:
        assert settings.gmail_oauth_client_id is not None
        assert settings.gmail_oauth_client_secret is not None
        gmail_oauth = GmailOAuth(
            settings.gmail_oauth_client_id.get_secret_value().strip(),
            settings.gmail_oauth_client_secret.get_secret_value().strip(),
            f"{settings.app_base_url}/connect/gmail/callback",
        )
    return (
        GmailService(
            lambda: vault,
            Allowlist(actor_kv, GMAIL_ALLOWLIST_KEY),
            api_factory or HttpGmailApi,
            gmail_oauth,
            base_url=settings.app_base_url,
            max_chars=settings.max_chars,
        )
        if gmail_oauth is not None
        else None
    )


def _google_calendar_service(
    settings: Settings,
    vault: TokenVault,
    actor_kv: KeyValueStore,
    api_factory: Callable[[str], CalendarApi] | None,
    oauth: CalendarOAuth | None,
) -> CalendarService | None:
    # Offered only when its own OAuth client is configured (or a test injects one).
    if oauth is None and settings.google_calendar_configured:
        assert settings.google_calendar_oauth_client_id is not None
        assert settings.google_calendar_oauth_client_secret is not None
        oauth = CalendarOAuth(
            settings.google_calendar_oauth_client_id.get_secret_value().strip(),
            settings.google_calendar_oauth_client_secret.get_secret_value().strip(),
            f"{settings.app_base_url}/connect/google_calendar/callback",
        )
    if oauth is None:
        return None
    return CalendarService(
        lambda: vault,
        Allowlist(actor_kv, GOOGLE_CALENDAR_ALLOWLIST_KEY),
        api_factory or HttpCalendarApi,
        oauth,
        base_url=settings.app_base_url,
        max_chars=settings.max_chars,
    )


def _outlook_services(
    settings: Settings,
    vault: TokenVault,
    actor_kv: KeyValueStore,
    api_factory: Callable[[str], OutlookApi] | None,
    oauth: OneDriveOAuth | None,
) -> tuple[OutlookService, OutlookCalendarService] | tuple[None, None]:
    # Outlook: both are offered only when their OAuth client is configured (or a test injects
    # one). One client, and an address for Microsoft to come back to for each.
    if oauth is None and not settings.outlook_configured:
        return None, None

    def sign_in(key: str) -> OneDriveOAuth:
        if oauth is not None:
            return oauth
        assert settings.outlook_oauth_client_id is not None
        assert settings.outlook_oauth_client_secret is not None
        return OneDriveOAuth(
            settings.outlook_oauth_client_id.get_secret_value().strip(),
            settings.outlook_oauth_client_secret.get_secret_value().strip(),
            f"{settings.app_base_url}/connect/{key}/callback",
        )

    return (
        OutlookService(
            lambda: vault,
            Allowlist(actor_kv, OUTLOOK_ALLOWLIST_KEY),
            api_factory or HttpOutlookApi,
            sign_in("outlook"),
            base_url=settings.app_base_url,
            max_chars=settings.max_chars,
        ),
        OutlookCalendarService(
            lambda: vault,
            Allowlist(actor_kv, OUTLOOK_CALENDAR_ALLOWLIST_KEY),
            api_factory or HttpOutlookApi,
            sign_in("outlook_calendar"),
            base_url=settings.app_base_url,
            max_chars=settings.max_chars,
        ),
    )


def _onedrive_service(
    settings: Settings,
    vault: TokenVault,
    actor_kv: KeyValueStore,
    api_factory: Callable[[str], OneDriveApi] | None,
    onedrive_oauth: OneDriveOAuth | None,
) -> OneDriveService | None:
    # OneDrive: offered only when its OAuth client is configured (or a test injects one).
    if onedrive_oauth is None and settings.onedrive_configured:
        assert settings.onedrive_oauth_client_id is not None
        assert settings.onedrive_oauth_client_secret is not None
        onedrive_oauth = OneDriveOAuth(
            settings.onedrive_oauth_client_id.get_secret_value().strip(),
            settings.onedrive_oauth_client_secret.get_secret_value().strip(),
            f"{settings.app_base_url}/connect/onedrive/callback",
        )
    return (
        OneDriveService(
            lambda: vault,
            Allowlist(actor_kv, ONEDRIVE_ALLOWLIST_KEY),
            api_factory or HttpOneDriveApi,
            onedrive_oauth,
            base_url=settings.app_base_url,
            max_chars=settings.max_chars,
            max_bytes=settings.max_bytes,
            extract_isolation=settings.extract_isolation,
            extract_memory_mb=settings.extract_memory_mb,
        )
        if onedrive_oauth is not None
        else None
    )


def _mcp_endpoint(
    mcp: ScopedMCP,
    settings: Settings,
    kv: KeyValueStore,
    agent_roles: AgentRoles,
    mcp_oauth: McpOAuth | None,
    base_url: str | None,
) -> AuthFailureLimitApp:
    endpoint = StatelessMCPEndpoint(mcp, max_body=body_limit_for(settings.max_bytes)(MCP_PATH))
    resource_metadata: str | None = None
    if mcp_oauth is not None:
        assert base_url is not None  # create_app builds McpOAuth only with a base URL
        resource_metadata = protected_resource_metadata_url(base_url)
    # Outside auth: bearers that are refused (401) are counted per address, and only
    # those are turned away once an address keeps failing. Inside auth: every accepted
    # caller is counted per connection, so a shared address never throttles a valid token,
    # and all of one person's connections together (`account_limit`).
    return AuthFailureLimitApp(
        BearerAuthMiddleware(
            RateLimitApp(
                AgentRoleMiddleware(endpoint, agent_roles),
                kv,
                name="mcp",
                limit=settings.mcp_rate_limit,
                window=settings.mcp_rate_window_seconds,
                account_limit=max(settings.mcp_account_rate_limit, settings.mcp_rate_limit),
            ),
            tokens=settings.api_tokens,
            exempt_paths=(),
            oauth_resolve=None if mcp_oauth is None else mcp_oauth.resolve_access,
            resource_metadata=resource_metadata,
            owner_email=settings.owner_email,
        ),
        kv,
        name="mcp",
        limit=settings.mcp_rate_limit,
        window=settings.mcp_rate_window_seconds,
    )


_DROP_PIECE_PATH = re.compile(r"^/shared/send/[^/]+/piece/[^/]+\Z")
# One megabyte of JSON-RPC around a tool call's arguments.
_MCP_OVERHEAD = 1024 * 1024


def body_limit_for(max_bytes: int) -> Callable[[str], int]:
    """The largest request body each path is read up to (bodylimit.py).

    Routes that already refuse a large body with an answer of their own (held files,
    terminal audit batches, the OAuth endpoints) get twice their own limit here, so a
    body a little over still gets that answer and only a far larger one is cut off."""

    def limit(path: str) -> int:
        if path == MCP_PATH or path.startswith(MCP_PATH + "/"):
            # upload_file carries up to MAX_BYTES of content. As base64 that is 4/3 the
            # size; as text, JSON may escape one byte into six characters.
            return 6 * max_bytes + _MCP_OVERHEAD
        if path == "/shared/send":
            return 2 * (DROP_UPLOAD_LIMIT + DROP_FORM_OVERHEAD)
        if _DROP_PIECE_PATH.fullmatch(path):
            return 2 * (DROP_PIECE_LIMIT + DROP_FORM_OVERHEAD)
        if path == "/api/terminal/audit":
            return 2 * TERMINAL_AUDIT_MAX_BODY
        if path in ("/api/terminal/device", "/api/terminal/token"):
            return SMALL_LIMIT
        if path in ("/oauth/register", "/oauth/token"):
            return 2 * OAUTH_MAX_BODY
        return DEFAULT_LIMIT

    return limit


def _request_notifier(
    settings: Settings, actor_kv: KeyValueStore, send: MailSender | None
) -> RequestNotifier | None:
    # Access request emails: on only when a mail server and a From address are set.
    if not settings.notify_configured:
        return None
    assert settings.smtp_host and settings.notify_from and settings.app_base_url
    mail = MailSettings(
        host=settings.smtp_host,
        port=settings.smtp_port,
        username=settings.smtp_username,
        password=settings.smtp_password.get_secret_value() if settings.smtp_password else None,
        sender=settings.notify_from,
    )
    return RequestNotifier(
        actor_kv,
        send or (lambda message: send_smtp(mail, message)),
        sender=mail.sender,
        app_base_url=settings.app_base_url,
        # The person whose requests these are: the same account `actor_kv` writes to.
        recipient=lambda: current_actor.get() or settings.owner_email,
    )


def _push_notifier(settings: Settings, directory: TenantDirectory) -> PushNotifier | None:
    # Browser push notifications: on only when a VAPID key pair and a contact are set. A
    # pair that does not match leaves them off and says so in the log.
    if not settings.push_configured:
        return None
    assert settings.vapid_public_key and settings.vapid_private_key and settings.vapid_subject
    try:
        keys = VapidKeys(
            settings.vapid_public_key,
            settings.vapid_private_key.get_secret_value(),
            settings.vapid_subject,
        )
    except PushError as exc:
        logger.error("push notifications are off: %s", exc)
        return None
    return PushNotifier(keys, directory.store_for)


def _connect_orgs(orgs: Orgs, mcp_oauth: McpOAuth | None, terminal: TerminalFeature) -> None:
    """What organizations need to know of a person's connections."""

    def connections(email: str) -> list[dict[str, str]]:
        grants = mcp_oauth.list_grants(email) if mcp_oauth is not None else []
        held = [(APP, g.id, g.client_name) for g in grants]
        held += [(TERMINAL, t.id, t.name) for t in terminal.terminals.for_person(email)]
        return [
            {"id": conn_id(kind, ref), "kind": kind, "ref": ref, "name": name}
            for kind, ref, name in held
        ]

    orgs.connections_of = connections
    terminal.on_rows = lambda email, tid, rows: orgs.activity.record_terminal(
        email, tid, conn_id(TERMINAL, tid), rows
    )
    if mcp_oauth is not None:
        orgs.set_app_org = mcp_oauth.set_org


def _principal_lookup(mcp_oauth: McpOAuth, roles: AgentRoles) -> Callable[[str], Principal | None]:
    """What a connected app may do now, cut down by the named role it is bound to, or None
    when it may do nothing any more."""

    def lookup(grant_id: str) -> Principal | None:
        principal = mcp_oauth.caller_now(grant_id)
        if principal is None or principal.bound_role is None:
            return principal
        with acting_as(str(principal.email)):
            role = roles.effective(principal.bound_role)
        return under_role(principal, role) if role is not None else None

    return lookup


def build_app(
    settings: Settings | None = None,
    drive_client: DriveClient | None = None,
    *,
    guard_factory: GuardFactory | None = None,
    store: KeyValueStore | None = None,
    owner_drive_factory: Callable[[str], OwnerDriveClient] | None = None,
    oauth: OAuthClient | None = None,
    bot_drive_factory: Callable[[str], DriveClient] | None = None,
    notion_api_factory: Callable[[str], NotionApi] | None = None,
    notion_oauth: NotionOAuth | None = None,
    onedrive_api_factory: Callable[[str], OneDriveApi] | None = None,
    onedrive_oauth: OneDriveOAuth | None = None,
    twitter_api_factory: Callable[[str], TwitterApi] | None = None,
    twitter_oauth: TwitterOAuth | None = None,
    gmail_api_factory: Callable[[str], GmailApi] | None = None,
    gmail_oauth: GmailOAuth | None = None,
    google_calendar_api_factory: Callable[[str], CalendarApi] | None = None,
    google_calendar_oauth: CalendarOAuth | None = None,
    outlook_api_factory: Callable[[str], OutlookApi] | None = None,
    outlook_oauth: OneDriveOAuth | None = None,
    keys_lookup: KeyLookup | None = None,
    keys_sender: KeySender | None = None,
    blob_api: BlobApi | None = None,
    blob_signer: BlobSigner | None = None,
    mail_sender: MailSender | None = None,
) -> Starlette:
    """Build the ASGI app. Tests inject `settings`, fake Drive clients, a store and OAuth."""
    if settings is None:
        try:
            settings = Settings()
        except ValidationError as exc:
            return _misconfigured_app(exc)

    if (
        store is None
        and not settings.redis_configured
        and not settings.postgres_configured
        and running_on_vercel()
    ):
        return _storage_missing_app(settings)

    prefixed = PrefixedStore(store) if store is not None else build_store(settings)
    backend = prefixed.inner  # the store itself, under the key prefix and the signing
    kv: KeyValueStore = prefixed
    # The current key; it also carries the ones it replaced (ENCRYPTION_KEY_PREVIOUS).
    enc_key = settings.key_ring()
    if enc_key:
        # Everything below reads and writes through this, whichever account it is for.
        kv = SignedStore(
            kv,
            signing_key(enc_key),
            require=settings.require_signed_records,
            previous=tuple(signing_key(key) for key in enc_key.previous),
        )
    # Operational counters (metrics.py): numbers only, under the app's own key prefix.
    metrics = Metrics(kv, enabled=settings.metrics_counters)
    install_log_record_ids()
    directory = TenantDirectory(kv, settings.owner_email, enc_key)
    # Who the call is for must always be said once there is an admin to mistake it for.
    strict_actor = bool(settings.owner_email)
    actor_kv = directory.actor_store(strict=strict_actor)
    allowlist = Allowlist(actor_kv)
    agent_roles = AgentRoles(actor_kv)

    def own_lists() -> tuple[dict[str, str], frozenset[str]]:
        """What the calling assistant may use of the allowlist, or under a named role only
        what that role lists of it; and what the owner took out of an allowed folder, which
        is closed under every role. A call from no assistant gets what all of them may use."""
        items, kept_out = allowlist.lists_open_to(caller_tag())
        role = current_agent_role.get()
        if role is None:
            return items, kept_out
        return {fid: mime for fid, mime in items.items() if fid in role.items}, kept_out

    def own_allowlist() -> dict[str, str]:
        return own_lists()[0]

    def own_partition() -> str:
        actor = current_actor.get() or ""
        role, tag = current_agent_role.get(), caller_tag()
        parts = [f"r:{role.slug}"] if role is not None else []
        if tag is not None:
            parts.append(f"a:{tag}")
        return guest_partition(actor, " ".join(parts)) if parts else actor

    def own_protected() -> frozenset[str]:
        # Items the owner allowed one by one keep their protection even when a role reaches
        # them through a folder it lists, or they are on the list for another assistant.
        return frozenset(allowlist.mime_map())

    def handed_lists() -> tuple[dict[str, str], frozenset[str]]:
        """The sender's list for a handoff. To another person it is all of it, since the
        sender sent it themselves. Between the person's own assistants nobody was asked, so a
        file is handed on only to one that may use it anyway."""
        one = current_opening.get()
        if one is not None and one.guest is not None:
            return allowlist.lists()
        receiver = one.receiver if one is not None else None
        return allowlist.lists_open_to(receiver or caller_tag())

    ext_allowlist = Allowlist(actor_kv, EXTERNAL_ALLOWLIST_KEY)
    vault = TokenVault(
        actor_kv, enc_key, expected=lambda: current_actor.get() or settings.owner_email
    )

    def note_request_owner(rid: str) -> None:
        who = current_actor.get() or settings.owner_email
        if who:
            kv.set(f"{OWNER_INDEX}{rid}", who, ex=REQUEST_TTL)

    requests = AccessRequests(actor_kv, on_create=note_request_owner)
    # What happened, for assistants that listen (events/). None with EVENTS_ENABLED=0.
    events = (
        Events(
            kv,
            directory.store_for,
            known=directory.is_known_user,
            key=enc_key
            or (settings.session_secret.get_secret_value() if settings.session_secret else None),
        )
        if settings.events_enabled
        else None
    )

    def whose_request() -> str:
        return current_actor.get() or settings.owner_email or ""

    if events is not None:
        requests.on_decide = lambda req: events.answered(whose_request(), req)
    notifier = _request_notifier(settings, actor_kv, mail_sender)
    pusher = _push_notifier(settings, directory)

    def request_filed(req: AccessRequest) -> None:
        # The event, the email and the push each never raise; the request is saved either way.
        if events is not None:
            events.asked(whose_request(), req)
        if notifier is not None:
            notifier.request_created(req)
        if pusher is not None:
            pusher.notify(whose_request(), f"request:{req.id}")

    activity = ActivityLog(actor_kv)
    first_reads = FirstReads(actor_kv)
    hidden_files = HiddenFiles(actor_kv)
    # A refusal with nobody signed in (an account that may not sign in) has no person of
    # its own: it goes to the admin's list, on purpose and nowhere else.
    nobody_log = ActivityLog(directory.store_for(settings.owner_email))

    def own_activity(record: dict[str, Any]) -> None:
        (activity if current_actor.get() else nobody_log)(record)

    audit_module.set_sinks([own_activity])

    drive_noted = _drive_noter_for_actor(directory)

    def stored_owner_token() -> str | None:
        # Tools act as the signed-in user, limited only by the allowlist.
        # The actor is the admin here; other people never use this client.
        if not vault.enabled:
            return None
        record = vault.owner()
        return record.get("t") if record else None

    def user_owner_token(email: str) -> str | None:
        record = directory.vault_for(email).owner()
        return record.get("t") if record else None

    not_connected = drive_not_connected_message(settings.app_base_url)
    if drive_client is None:
        drive_client = LazyBotDriveClient(
            settings.env_bot_refresh_token,
            stored_owner_token,
            bot_drive_factory or _bot_factory(settings, drive_noted),
            not_connected_message=not_connected,
        )
    routed = RoutingDriveClient(
        drive_client,
        settings.owner_email,
        user_owner_token,
        bot_drive_factory or _bot_factory(settings, drive_noted),
        not_connected_message=not_connected,
        strict=strict_actor,
    )

    if guard_factory is None:
        guard = ScopeGuard(
            routed,
            settings.root_folder_id,
            ttl=settings.scope_cache_ttl,
            allowlist=own_allowlist,
            allowlist_ttl=settings.allowlist_cache_ttl,
            admin_email=settings.owner_email,
        )
    else:
        guard = guard_factory(routed, settings, own_allowlist)
    # One read for the list and what is kept out of it (also for a guard a test built).
    guard.lists_source = own_lists
    # A role sees part of the list, so it must not share the whole list's cache.
    guard.partition_by(
        own_partition,
        protected=own_protected,
        with_root=lambda: current_agent_role.get() is None,
    )
    service = DriveService(routed, guard, settings)
    webhook_hosts = (
        tuple(
            host.strip().lower()
            for host in settings.webhook_host_allowlist.split(",")
            if host.strip()
        )
        or DEFAULT_ALLOWLIST
    )
    mailbox = Mailbox(
        kv,
        base_url=settings.app_base_url or "",
        strict=isinstance(kv, SignedStore) and kv.require,
        encryption_key=enc_key,
        wake=WakeSettings(
            kek=decode_kek(
                settings.webhook_kek.get_secret_value() if settings.webhook_kek else None
            ),
            allowlist=webhook_hosts,
        ),
    )

    def can_open(file_id: str) -> bool:
        """Whether the calling assistant's own list has this file (not a folder), so a
        message naming it passes it on. Drive not answering passes nothing, and never
        stops the message."""
        if not may_call_now(current_principal.get(), "read_file"):
            # Outside its hours for Files it cannot open the file, so it cannot pass it.
            return False
        try:
            return not guard.assert_in_scope(file_id).is_folder
        except Exception:  # noqa: BLE001 - the message still goes, without the file
            return False

    def passed_to_caller(file_id: str, ref: FileRef) -> bool:
        """Whether another of the person's assistants passed this file to the caller, and
        the person's whole Allowed list still has it."""
        principal = current_principal.get()
        if principal is None or not principal.grant_id or not principal.email:
            return False
        if current_agent_role.get() is None or not may_call_now(principal, "list_inbox"):
            # Not limited to a file list, or its mailbox is off or outside its hours.
            return False
        if not mailbox.was_passed(principal.email, principal.grant_id, file_id):
            return False
        whole_list = current_agent_role.set(None)
        try:
            return guard.is_in_scope(file_id, ref=ref, fresh=True)
        finally:
            current_agent_role.reset(whole_list)

    # How much an assistant, or a person paired with, may still do (limits.py).
    limits = Limits(
        kv,
        settings.owner_email,
        on_asked=(
            (lambda person, period: pusher.notify(person, f"limit:{period}"))
            if pusher is not None
            else None
        ),
    )
    limits.marks["peer"] = lambda subject: mailbox.mark_limited(subject.email, subject.id)
    mailbox.can_open = can_open
    service.passed = passed_to_caller
    ext_guard = _guest_read_guard(routed, settings, ext_allowlist)

    def forget_each_other(a: str, b: str) -> None:
        """Two people are no longer paired: neither Sharing list names the other any more,
        so approving a new pairing later starts from what is shared with everyone."""
        failed = None
        for owner, guest in ((a, b), (b, a)):
            # Each side on its own: one failing must not leave the other side's names.
            try:
                with acting_as(owner):
                    # Nor may either's assistants open the other's files without asking.
                    drop_box.set_trusted(guest, False)
                    # A new pairing starts with no limit.
                    limits.forget(Subject(owner, "peer", guest))
                    changed = ext_allowlist.forget_person(guest)
                    if changed:
                        invalidate_ext_guards()
                        audit_owner("share_unpaired", count=str(len(changed)))
            except Exception as exc:  # noqa: BLE001 - re-raised below, after both sides
                failed = exc
        if failed is not None:
            raise failed

    mailbox.on_unpaired = forget_each_other
    ext_write_guard = _guest_write_guard(routed, settings, ext_allowlist)

    def invalidate_ext_guards() -> None:
        ext_guard.invalidate_allowlist()
        ext_write_guard.invalidate_allowlist()

    shares = ExternalShares(
        ext_allowlist,
        DriveService(routed, ext_guard, settings),
        is_linked=mailbox.is_linked,
        active_peers=mailbox.active_peers,
        is_known_user=directory.is_known_user,
        once=lambda key, ttl: actor_kv.set_if_absent(f"once:{key}", "1", ex=ttl),
        first_read=first_reads.add,
        write_service=DriveService(
            routed, ext_write_guard, settings, writer=lambda: current_guest.get()
        ),
        charge_write=lambda guest: actor_kv.incr(f"guestwrites:{guest}", 3600),
        # Read as the owner: what the owner's own assistants were given (plus the admin's
        # ROOT_FOLDER_ID). A paired person may not rename or overwrite those.
        owner_protected=lambda: {*allowlist.mime_map(), *filter(None, [guard.root_to_protect()])},
        limits=limits,
        limited_by=mailbox.limited_by,
    )
    # The human side of the same shares: the dashboard's "Shared with me" page. Each
    # source runs through the same guest checks as the MCP tools above.
    shared_with_me = SharedWithMe([DriveSharedSource(shares)], mailbox.active_peers)
    drop_guard = _drop_guard(routed, settings, lambda: drop_box.allowed_map())

    def drop_folder_changed() -> None:
        drop_guard.invalidate_allowlist()
        guard.invalidate_allowlist()

    drop_blob, drop_budget, blob_signer = _drop_storage(
        settings, kv, enc_key, blob_api, blob_signer
    )

    drop_box = DropBox(
        actor_kv,
        routed,
        DriveService(
            routed,
            drop_guard,
            settings,
            writer=lambda: current_guest.get(),
            created_note="Sent by {who} through Bot RBAC, saved by its recipient.",
        ),
        allowlist,
        is_linked=mailbox.is_linked,
        is_known_user=directory.is_known_user,
        once=lambda key, ttl: actor_kv.set_if_absent(f"once:{key}", "1", ex=ttl),
        on_folder_change=drop_folder_changed,
        encryption_key=enc_key,
        hold_hours=settings.drop_hold_hours,
        max_bytes=settings.drop_max_mb * 1024 * 1024,
        blob=drop_blob,
        budget=drop_budget,
        signer=blob_signer,
        on_received=(
            (lambda person, drop_id: pusher.notify(person, f"drop:{drop_id}"))
            if pusher is not None
            else None
        ),
    )
    if not enc_key:
        logger.warning(
            "ENCRYPTION_KEY is not set: files paired people send are held unencrypted "
            "until they are saved or expire"
        )

    def caller_email() -> str | None:
        principal = current_principal.get()
        return (principal.email if principal else None) or settings.owner_email

    def sharer_of(file_id: str) -> str | None:
        email = caller_email()
        return shares.sharer_of(email, file_id) if email else None

    def limited_sign_in() -> bool:
        # Drive access is per file (drive.file): a file this app cannot see may still
        # exist, so the approval page offers to pick it.
        return True

    onedrive = _onedrive_service(settings, vault, actor_kv, onedrive_api_factory, onedrive_oauth)
    access = (
        AccessService(
            requests,
            settings.app_base_url,
            guard,
            service.peek_name,
            probe=service.probe,
            item_kind=service.item_kind,
            sharer_of=sharer_of,
            limited_sign_in=limited_sign_in,
            max_pending=settings.max_pending_requests,
            onedrive_allowed=onedrive.is_covered if onedrive is not None else None,
            notify=request_filed if notifier or pusher or events else None,
        )
        if settings.app_base_url
        else None
    )
    notion = _notion_service(settings, vault, actor_kv, notion_api_factory, notion_oauth)
    twitter = _twitter_service(settings, vault, actor_kv, twitter_api_factory, twitter_oauth)
    gmail = _gmail_service(settings, vault, actor_kv, gmail_api_factory, gmail_oauth)
    google_calendar = _google_calendar_service(
        settings, vault, actor_kv, google_calendar_api_factory, google_calendar_oauth
    )
    outlook, outlook_calendar = _outlook_services(
        settings, vault, actor_kv, outlook_api_factory, outlook_oauth
    )
    # The Vault needs a key to encrypt with: without ENCRYPTION_KEY it is not offered.
    item_vault = (
        ItemVault(
            actor_kv,
            enc_key,
            owner=lambda: current_actor.get() or settings.owner_email or "",
        )
        if enc_key
        else None
    )
    # Keys: API keys kept in the Vault that assistants use and never read. Offered only
    # when the deployment turned it on, and only where there is a Vault to keep them in.
    keys = (
        KeysService(
            actor_kv,
            item_vault,
            base_url=settings.app_base_url,
            default_daily_cap=settings.keys_daily_calls,
            timeout=settings.keys_timeout_seconds,
            max_chars=settings.max_chars,
            lookup=keys_lookup,
            sender=keys_sender,
        )
        if settings.keys_configured and item_vault is not None
        else None
    )
    # Upload links (start_upload with direct): the same Blob store and signer as held
    # files, inside the same free-tier budget.
    direct_uploads = (
        DirectUploads(drop_blob.api, blob_signer, drop_budget)
        if drop_blob is not None and blob_signer is not None
        else None
    )
    uploads = UploadSessions(kv, settings.max_bytes, direct=direct_uploads)
    # Page tokens are signed. With a server secret they work across instances; without
    # one (a token-only setup) each process signs with a key of its own.
    page_secret = settings.session_secret or settings.encryption_key
    paging.configure(page_secret.get_secret_value() if page_secret else None)
    teamwork = TeamworkUse(actor_kv, mailbox)

    def apps_by_list(email: str) -> dict[str, list[str]]:
        """The names of this person's apps connected through each of their file lists."""
        found: dict[str, list[str]] = {}
        for grant in mcp_oauth.list_grants(email) if mcp_oauth is not None else []:
            if grant.agent_role:
                found.setdefault(grant.agent_role, []).append(grant.client_name)
        return found

    # Questions between paired people (asks.py). Their words are only kept encrypted.
    asks = (
        Asks(
            mailbox,
            enc_key,
            roles=agent_roles,
            apps_by_list=apps_by_list,
            notify=pusher.notify if pusher is not None else None,
        )
        if enc_key
        else None
    )
    # Work handed to another assistant (handoffs/). Its words are only kept encrypted.
    handoffs = (
        Handoffs(
            kv,
            enc_key,
            mailbox=mailbox,
            limits=limits,
            files=HandedFiles(routed, settings, handed_lists),
            clock=time,
            base_url=settings.app_base_url or "",
            known=directory.is_known_user,
            has_drive=directory.has_owner_refresh,
            may_sign_in=settings.sign_in_allowed,
            drops=drop_box,
            notify=pusher.notify if pusher is not None else None,
            charge_write=lambda guest: actor_kv.incr(f"guestwrites:{guest}", 3600),
        )
        if enc_key
        else None
    )
    if handoffs is not None:
        handoffs.files.held_by_others = checkout_tools.write_gate(mailbox, guard.is_in_scope)

        def handoffs_used(email: str) -> None:
            store = directory.store_for(email)
            change_key(store, HANDOFFS_USED_KEY, lambda old: None if old == "1" else "1")

        handoffs.used = handoffs_used

    def pairing_ended(link_id: str, people: tuple[str, str]) -> None:
        """A pairing ended: what was only possible because of it ends too."""
        try:
            if asks is not None:
                asks.forget(link_id, people)
        finally:
            if handoffs is not None:
                handoffs.forget_link(link_id, people)

    mailbox.on_link_ended = pairing_ended

    def access_to_named_file(
        file_id: str, tool: str, token_name: str | None
    ) -> dict[str, Any] | None:
        """For claim_task: None when the caller can open the file, or the refusal it would
        get for opening it, with the same access request. A task gives no access."""
        if not may_call_now(current_principal.get(), "read_file"):
            return {"error": "forbidden", "message": "You cannot open Drive files now."}
        if guard.is_in_scope(file_id, fresh=True):
            return None
        if access is None:
            return {"error": "forbidden", "message": NOT_IN_SCOPE}
        return access.handle_denial(file_id, tool, token_name)

    tasks = Tasks(actor_kv, clock=time, encryption_key=enc_key, check_file=access_to_named_file)
    mailbox.lease_minutes = tasks.lease_minutes
    if handoffs is not None:
        handoffs.shared = SharedLists(handoffs, tasks)

        def lists_noted(email: str) -> None:
            store = directory.store_for(email)
            change_key(store, SHARED_LISTS_KEY, lambda old: None if old == "1" else "1")

        handoffs.shared.listed = lists_noted
    clocks = Clocks(actor_kv, clock=time, encryption_key=enc_key)
    # What can be watched, each through its own service's check (monitors.py).
    sources = {"drive": Source(FILE_CHANGED, "get_metadata", service.revision)}
    if onedrive is not None:
        sources["onedrive"] = Source(FILE_CHANGED, "onedrive_read_file", onedrive.revision)
    if notion is not None:
        sources["notion"] = Source(FILE_CHANGED, "notion_read_page", notion.revision)
    if gmail is not None:
        sources["gmail"] = Source(MAIL_ARRIVED, "gmail_search", gmail.newest)
    if outlook is not None:
        sources["outlook"] = Source(MAIL_ARRIVED, "outlook_search", outlook.newest)
    monitors = Monitors(actor_kv, clock=time, encryption_key=enc_key, sources=sources)
    mcp = create_mcp(
        service,
        access,
        mailbox,
        shares,
        notion,
        drop_box,
        onedrive,
        uploads,
        notion_create=settings.notion_allow_create,
        twitter=twitter,
        twitter_post=settings.twitter_allow_post,
        twitter_engage=settings.twitter_allow_engage,
        gmail=gmail,
        google_calendar=google_calendar,
        outlook=outlook,
        outlook_calendar=outlook_calendar,
        keys=keys,
        item_vault=item_vault,
        listing=ToolListing(
            vault, mailbox, drop_box, item_vault, teamwork, ask_offered=asks is not None
        ),
        asks=asks,
        base_url=settings.app_base_url or "",
        tasks=tasks,
        clocks=clocks,
        monitors=monitors,
        handoffs=handoffs,
        extensions=[
            *([EventsExtension(events)] if events is not None else []),
            apps_module.work_apps(),
        ],
    )
    if events is not None:
        events.offered = mcp.offers
        for part in (tasks, clocks, monitors, mailbox):
            part.emit = events.emit
            part.on_waiting = events.runner.watch
        for due in (tasks, clocks, monitors, StepLeases(mailbox)):
            events.runner.register(due)
        if handoffs is not None:
            handoffs.emit = events.emit
            handoffs.on_waiting = events.runner.watch
            events.runner.register(handoffs)
            events.runner.daily.append(handoffs.forget_old)

    if oauth is None and settings.oauth_client_configured and settings.app_base_url:
        assert settings.google_oauth_client_id is not None
        assert settings.google_oauth_client_secret is not None
        oauth = GoogleOAuthClient(
            settings.google_oauth_client_id.get_secret_value(),
            settings.google_oauth_client_secret.get_secret_value(),
            f"{settings.app_base_url}/auth/callback",
        )
    base_url = settings.app_base_url
    mcp_oauth = (
        McpOAuth(
            kv,
            base_url,
            settings.owner_email,
            # Removing someone from ALLOWED_EMAILS also ends their assistants' access.
            signed_in=lambda email: (
                settings.sign_in_allowed(email) and directory.has_owner_refresh(email)
            ),
            rate_limit=(settings.mcp_rate_limit, settings.mcp_rate_window_seconds),
            test_callback=settings.oauth_test_callback,
            loopback_callback=settings.oauth_loopback_callback,
            strict=isinstance(kv, SignedStore) and kv.require,
            encryption_key=enc_key,
            # Client ids are signed, not stored. Derived, so the session key is never used
            # for two things.
            client_key=hmac.new(
                settings.session_secret.get_secret_value().encode(),
                b"botrbac oauth client id v1",
                hashlib.sha256,
            ).digest()
            if settings.session_secret
            else None,
            # Agents that connect with their own identity (Workload Authorization Grants).
            wag_keys=IssuerKeys(kv, issuer_hosts(settings.wag_issuer_hosts)),
            limits=limits,
        )
        if base_url and not settings.dashboard_missing()
        else None
    )
    orgs = (
        Orgs(kv, enc_key, notify=pusher.notify if pusher is not None else None) if enc_key else None
    )
    if mcp_oauth is not None:
        if item_vault is not None:
            item_vault.standing = mcp_oauth.may_read_vault
        monitors.principal_now = mcp_oauth.principal_now
        if handoffs is not None:
            handoffs.connection = mcp_oauth.connection
            handoffs.grants = mcp_oauth.list_grants
            handoffs.switch = lambda email, grant, part, on: mcp_oauth.switch_part(
                grant, email, part, on
            )

        def assistant_gone(email: str, grant_id: str) -> None:
            """Disconnecting an app (or its grant being dropped) ends its own-assistant
            pairings and events, puts its tasks back on the list, ends its alarms and
            watches, and its part in an organization."""
            ends = (
                *([events.forget_app] if events is not None else []),
                mailbox.end_assistant_links,
                tasks.forget_assistant,
                clocks.forget_assistant,
                monitors.forget_assistant,
                *([handoffs.forget_assistant] if handoffs is not None else []),
                *([orgs.app_ended] if orgs is not None else []),
            )
            for end in ends:
                try:
                    end(email, grant_id)
                except Exception:  # noqa: BLE001 - the others still have to end
                    logger.exception("clean-up after an ended connection failed")

        mcp_oauth.on_revoke = assistant_gone
        mcp_oauth.file_list_made = agent_roles.made_at
        if events is not None and enc_key:
            webhooks = events.use_webhooks(
                enc_key, mailbox.wake, _principal_lookup(mcp_oauth, agent_roles), base_url or ""
            )
            webhooks.note_use = mcp_oauth.note_events
            events.uses_webhooks = mcp_oauth.uses_events
        # Whether "work without asking" covers a message depends on what each side may do.
        mailbox.access_of = mailbox_tools.access_lookup(mcp_oauth.connection, agent_roles)
    if events is not None:
        events.share_wakes(mailbox)
    # A download link checks its reader's attachment rights again when it is opened. With
    # no connected apps there is no reader whose rights can be found, so none opens.
    mailbox.reader_rights = mailbox_tools.reader_rights_lookup(
        mcp_oauth.standing if mcp_oauth is not None else (lambda _grant: None), agent_roles
    )
    terminal = TerminalFeature(
        kv,
        base_url,
        signed_in=lambda email: settings.sign_in_allowed(email) and directory.is_known_user(email),
        signing_secret=enc_key,
        activity_days=settings.terminal_activity_days,
        activity_max_rows=settings.terminal_activity_max_rows,
        activity_rows_per_day=settings.terminal_activity_rows_per_day,
        source_repo=settings.source_repo_url,
        install_ref=settings.install_ref,
        install_from_pypi=settings.terminal_install_from_pypi,
        item_vault=item_vault,
    )
    if orgs is not None:
        _connect_orgs(orgs, mcp_oauth, terminal)
        audit_module.set_sinks([own_activity, orgs.activity.record_call])
    if handoffs is not None:
        handoffs.computer = terminal.terminals.connected
        handoffs.computers = terminal.terminals.for_person
        code = handoffs.code
        terminal.handoffs = code
        # The two ends of a handoff may have each other's public keys, to seal to them.
        terminal.sealing_keys.may_read = lambda caller, other: (
            same_person(caller, other) or code.knows(computer(caller), computer(other))
        )

    def computer_gone(email: str, terminal_id: str) -> None:
        ends = (
            *([handoffs.forget_assistant] if handoffs is not None else []),
            *([orgs.computer_ended] if orgs is not None else []),
        )
        for end in ends:
            try:
                end(email, terminal_id)
            except Exception:  # noqa: BLE001 - the others still have to end
                logger.exception("clean-up after a disconnected computer failed")

    terminal.terminals.on_revoked = computer_gone
    # Only while ENCRYPTION_KEY_PREVIOUS names an old key.
    rotation = (
        KeyRotation(kv, enc_key)
        if enc_key is not None and enc_key.previous and isinstance(kv, SignedStore)
        else None
    )
    ctx = DashboardContext(
        settings=settings,
        store=kv,
        allowlist=allowlist,
        vault=vault,
        requests=requests,
        activity=activity,
        first_reads=first_reads,
        hidden=hidden_files,
        oauth=oauth,
        owner_drive_factory=owner_drive_factory or _owner_factory(settings, drive_noted),
        bot_drive=drive_client,
        on_allowlist_change=guard.invalidate_allowlist,
        mcp_oauth=mcp_oauth,
        directory=directory,
        drive_router=routed,
        mailbox=mailbox,
        teamwork=teamwork,
        tasks=tasks,
        clocks=clocks,
        monitors=monitors,
        agent_roles=agent_roles,
        ext_allowlist=ext_allowlist,
        on_ext_change=invalidate_ext_guards,
        shared_with_me=shared_with_me,
        sharer_of=shares.sharer_of,
        notion=notion,
        notion_create=notion is not None and settings.notion_allow_create,
        onedrive=onedrive,
        twitter=twitter,
        twitter_post=twitter is not None and settings.twitter_allow_post,
        twitter_engage=twitter is not None and settings.twitter_allow_engage,
        gmail=gmail,
        google_calendar=google_calendar,
        outlook=outlook,
        outlook_calendar=outlook_calendar,
        keys=keys,
        item_vault=item_vault,
        drops=drop_box,
        asks=asks,
        orgs=orgs,
        handoffs=handoffs,
        events=events,
        limits=limits,
        terminal=terminal,
        notifier=notifier,
        pusher=pusher,
        folder_memo_ttl=settings.scope_cache_ttl,
        notice=SiteNotice(kv),
        key_rotation=rotation,
    )
    dashboard = build_dashboard(ctx)
    dashboard.state.metrics = metrics  # /admin's Operations section and /admin/metrics.json

    async def health(_: Request) -> JSONResponse:
        # Liveness only. Configuration and connection flags stay off this public route.
        return JSONResponse({"status": "ok"})

    mcp_endpoint = _mcp_endpoint(mcp, settings, kv, agent_roles, mcp_oauth, base_url)
    ready = readiness_route(lambda: backend.get(f"{KEY_PREFIX}meta:ready"))
    routes: list[Any] = [
        *_probe_routes(health, ready.endpoint),
        Route(MCP_PATH, mcp_endpoint),
        Route(ROLE_MCP_PATH, mcp_endpoint),
        # get_attachment's short-lived download links (attachment_route.py).
        attachment_download_route(mailbox),
    ]
    cron_secret = usable_cron_secret(
        settings.cron_secret.get_secret_value() if settings.cron_secret else None
    )
    if not cron_secret and running_on_vercel():
        # vercel.json schedules a daily call to /internal/sweep, which only exists with a
        # secret: without one that cron gets a 404 every day.
        logger.warning(
            "scoped-drive-mcp: CRON_SECRET is not set (or shorter than 16 characters), so "
            "the daily clean-up cron (/internal/sweep) gets a 404. Set it to the output of "
            "`openssl rand -hex 32` and redeploy."
        )
    if cron_secret:
        # Each of these also runs inside ordinary requests. The cron covers a deployment
        # nobody is writing to: expired rows, held-file pieces and dead approvals still go.
        jobs: dict[str, Callable[[], int | None]] = {}
        if isinstance(backend, PostgresStore):
            jobs["expired_rows"] = backend.sweep_all
        if drop_budget is not None:
            jobs["held_file_pieces"] = drop_budget.sweep_now
        if mcp_oauth is not None:
            jobs["unused_approvals"] = mcp_oauth.prune
            jobs["unlisted_connections"] = mcp_oauth.relist_grants
        if orgs is not None:
            jobs["organizations"] = lambda: orgs.sweep(prefixed.scan_keys("org:"))
        if rotation is not None:
            jobs["old_key_records"] = rotation.job
        if events is not None:
            jobs["due"] = events.runner.tick
            routes.append(tick_route(cron_secret, events.runner.tick))
        elif handoffs is not None:
            # With events on, the first tick of a day does this (events/due.py).
            jobs["old_handoffs"] = handoffs.forget_old
        routes.append(sweep_route(cron_secret, jobs, note=metrics.record_job))
    metrics_token = usable_metrics_token(
        settings.metrics_token.get_secret_value() if settings.metrics_token else None
    )
    if metrics_token:
        # For a scraper, in Prometheus text. Off unless METRICS_TOKEN is a long secret.
        routes.append(prometheus_route(metrics_token, metrics))
    if mcp_oauth is not None:
        routes.extend(mcp_oauth.routes())
    if base_url:
        # What a directory may read without signing in (server_card.py). The card names
        # this copy's address, so a copy with no APP_BASE_URL has none to serve.
        routes.extend(server_card_routes(base_url))
    routes.extend(terminal.api_routes())
    routes.append(Mount("/", app=dashboard))
    # The dashboard sets these on its own pages. /mcp, /health, the OAuth endpoints and
    # the discovery documents sit outside it and get the same headers here.
    app = Starlette(
        routes=routes,
        middleware=[
            # Outermost: every request gets its id and its metric line (observability.py).
            Middleware(ObservabilityMiddleware, sink=metrics, on_vercel=running_on_vercel),
            # Every request, on every route, starts with an empty memo.
            Middleware(RequestMemoMiddleware),
            Middleware(TimingMiddleware),
            # Inside the timing: writing the rows is part of what the caller waited for.
            Middleware(audit_module.AuditRowsMiddleware),
            Middleware(SecurityHeadersMiddleware, hsts=settings.secure_cookies),
            # Innermost, so its 413 carries the security headers like any other answer.
            Middleware(BodyLimitMiddleware, limit_for=body_limit_for(settings.max_bytes)),
        ],
        # The plain 500 for an exception nothing caught, with the request id to quote.
        exception_handlers={500: server_error},
    )
    app.state.metrics = metrics
    app.state.mcp = mcp
    app.state.mailbox = mailbox
    app.state.service = service
    app.state.dashboard = ctx
    app.state.guard = guard
    app.state.shares = shares
    app.state.shared_with_me = shared_with_me
    app.state.drops = drop_box
    app.state.asks = asks
    app.state.orgs = orgs
    app.state.handoffs = handoffs
    app.state.events = events
    app.state.pusher = pusher
    app.state.terminal = terminal
    return app
