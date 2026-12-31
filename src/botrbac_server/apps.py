"""What the server shows inside a chat app that can show MCP Apps: a small page
(templates/apps/work.html) beside the answer of a tool.

The page is the same for everybody and holds nobody's data. What it shows is the answer of a
tool this assistant called, or calls again through the chat app, so it passes the same access
level, switches, hours and Activity as any other call (policy.require). It may load nothing and
connect to nothing: its content policy says so in the page and again to the chat app.

A client that did not say it can show such pages sees no trace of them in tools/list or
resources/list, and reads the same answers as text. Only the 2026-07-28 protocol says so with
each request. Before that it is said once, when the client connects, and a stateless server no
longer knows it afterwards."""

import base64
import hashlib
import re
from contextvars import ContextVar
from typing import Any

from mcp.server.apps import Apps, ResourceCsp, client_supports_apps
from mcp.server.context import ServerRequestContext
from mcp.types import Tool as MCPTool

from .auth import Principal
from .policy import may_call
from .static_assets import TEMPLATES_DIR

WORK = "ui://bot-rbac/work.html"
# The tools whose answer the page can show, and the page.
SHOWN_BY = {"find_tasks": WORK, "list_handoffs": WORK, "get_handoff": WORK}
NOTHING = ResourceCsp(
    connect_domains=[], resource_domains=[], frame_domains=[], base_uri_domains=[]
)

# Whether the client that sent this request said it can show MCP Apps (set by ScopedMCP).
shows_apps: ContextVar[bool] = ContextVar("shows_apps", default=False)


def can_show(ctx: ServerRequestContext[Any, Any]) -> bool:
    return client_supports_apps(ctx)


def pages_for(principal: Principal | None) -> frozenset[str]:
    """The pages that belong to a tool this caller may use and is told of. The handoff tools
    are listed from its person's first handoff on (tool_listing.py)."""
    handed = principal is not None and (principal.handoffs or may_call(principal, "create_handoff"))
    return frozenset(
        uri
        for tool, uri in SHOWN_BY.items()
        if may_call(principal, tool) and (handed or tool == "find_tasks")
    )


def with_page(tool: MCPTool) -> MCPTool:
    """`tool` as tools/list sends it, naming its page if it has one and the client that asked
    can show it."""
    uri = SHOWN_BY.get(tool.name)
    if uri is None or not shows_apps.get():
        return tool
    return tool.model_copy(update={"meta": {**(tool.meta or {}), "ui": {"resourceUri": uri}}})


def page(name: str) -> str:
    """A page of templates/apps with a content policy that lets its own script and style run
    and nothing else."""
    text = (TEMPLATES_DIR / "apps" / name).read_text(encoding="utf-8")

    def own(tag: str) -> str:
        parts = re.findall(rf"<{tag}>(.*?)</{tag}>", text, re.DOTALL)
        hashes = (base64.b64encode(hashlib.sha256(p.encode()).digest()).decode() for p in parts)
        return " ".join(f"'sha256-{one}'" for one in hashes)

    policy = (
        f"default-src 'none'; script-src {own('script')}; style-src {own('style')}; "
        "base-uri 'none'; form-action 'none'"
    )
    meta = f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
    return text.replace('<meta charset="utf-8">', f'<meta charset="utf-8">\n{meta}', 1)


def work_apps() -> Apps:
    """The extension for `MCPServer(extensions=...)`. The tools stay where they are registered,
    behind `guarded`; `ScopedMCP.list_tools` names the page on those that have one."""
    apps = Apps()
    apps.add_html_resource(
        WORK,
        page("work.html"),
        name="work",
        title="Tasks and handoffs",
        csp=NOTHING,
        prefers_border=True,
    )
    return apps
