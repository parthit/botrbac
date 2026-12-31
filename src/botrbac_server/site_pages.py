"""Public content pages: the guides, FAQ and about page anyone can read without signing in.

One list, SITE_PAGES, says which pages exist. The routes, the sitemap, robots.txt and each
page's head (title, description, canonical address, structured data) are all built from it,
so a page added here is served, listed and crawlable in one step.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route


@dataclass(frozen=True)
class SitePage:
    path: str  # served address, e.g. "/docs/roles"
    template: str  # Jinja template under templates/, e.g. "site/roles.html"
    title: str  # <title> text before " · Bot RBAC"; keep the whole title under about 60 chars
    description: str  # meta description, 120 to 160 characters
    updated: dt.date  # shown on the page and used as the sitemap's lastmod
    nav_label: str = ""  # label in the guides menu; empty keeps it out of the menu

    @property
    def markdown_path(self) -> str:
        """The same page as Markdown, for AI assistants (site_markdown.py)."""
        return f"{self.path}.md"


@dataclass(frozen=True)
class FaqItem:
    question: str
    answer: str  # plain text, no HTML: it is also sent as FAQPage structured data
    anchor: str = ""  # id of the question on /faq, so a guide can link straight to it


# The day a page's text last changed. Give a page its own date when only that page changes.
_UPDATED = dt.date(2026, 12, 25)

# The order is the order of the guides menu and of the previous / next links.
SITE_PAGES: list[SitePage] = [
    SitePage(
        "/docs",
        "site/index.html",
        "Bot RBAC guides: access control for AI agents",
        "Guides to Bot RBAC, the open-source gateway that limits what Claude, ChatGPT, Grok and "
        "coding agents can reach in Google Drive, Notion and OneDrive.",
        dt.date(2026, 12, 31),
        "All guides",
    ),
    SitePage(
        "/docs/how-it-works",
        "site/how_it_works.html",
        "How Bot RBAC checks every AI assistant call",
        "How Bot RBAC checks each AI assistant call: the access level, the Allowed list, "
        "approval links for anything else, and how fast revoking takes effect.",
        _UPDATED,
        "How it works",
    ),
    SitePage(
        "/docs/access-control-for-ai-assistants",
        "site/access_control.html",
        "RBAC for AI assistants and MCP servers",
        "RBAC for AI assistants and MCP servers: role-based access control over which files and "
        "tools Claude, ChatGPT, Grok or coding agents reach, checked on each call.",
        _UPDATED,
        "RBAC for AI assistants",
    ),
    SitePage(
        "/docs/connect",
        "site/connect.html",
        "Connect Claude, ChatGPT or Grok to Bot RBAC",
        "Step by step: connect Claude, ChatGPT, Grok or Cursor to Google Drive through Bot RBAC, "
        "choose an access level, and check that unlisted files are refused.",
        _UPDATED,
        "Connect an assistant",
    ),
    SitePage(
        "/docs/limit-google-drive-access",
        "site/limit_drive.html",
        "Limit ChatGPT or Claude to some Drive files",
        "How to give ChatGPT, Claude or another AI assistant one Google Drive folder or a few "
        "files, read only, while the rest of your Drive stays closed to it.",
        _UPDATED,
        "Limit Drive access",
    ),
    SitePage(
        "/docs/notion-ai-assistant-access",
        "site/limit_notion.html",
        "Limit an AI assistant to some Notion pages",
        "How to let Claude, ChatGPT or another AI assistant read only chosen Notion pages and "
        "databases, with the rest of your workspace out of its reach.",
        _UPDATED,
        "Limit Notion access",
    ),
    SitePage(
        "/docs/onedrive-ai-assistant-access",
        "site/limit_onedrive.html",
        "Limit ChatGPT or Claude to one OneDrive folder",
        "How to give ChatGPT, Claude or another AI assistant one OneDrive folder, read only or "
        "with editing, while the rest of your OneDrive stays closed.",
        _UPDATED,
        "Limit OneDrive access",
    ),
    SitePage(
        "/docs/compare",
        "site/compare.html",
        "Bot RBAC vs other ways to limit AI Drive access",
        "Built-in connectors, Google's Drive MCP server, a second Google account and Bot RBAC "
        "compared: what an AI assistant can reach in your Google Drive.",
        _UPDATED,
        "Compare options",
    ),
    SitePage(
        "/docs/roles",
        "site/roles.html",
        "Access levels: Read only, Read and edit, Full",
        "What each Bot RBAC access level lets an AI assistant do: Read only, Read and edit or "
        "Full, plus file lists that give one assistant only part of your list.",
        _UPDATED,
        "Access levels",
    ),
    SitePage(
        "/docs/terminal",
        "site/terminal.html",
        "Bot RBAC Terminal: roles for coding agents",
        "Put Claude Code, Codex, Cursor or Gemini CLI behind a role you set on the website: "
        "allowed tools, allowed shell programs and a log of every call.",
        dt.date(2026, 12, 31),
        "Terminal",
    ),
    SitePage(
        "/docs/claude-code-permissions",
        "site/claude_code_permissions.html",
        "Claude Code permissions: allow and deny tools",
        "How Claude Code's allow and deny permission rules work, where they stop short, and how "
        "to add one role per computer with checked shell programs and a log.",
        _UPDATED,
        "Claude Code permissions",
    ),
    SitePage(
        "/docs/security",
        "site/security.html",
        "Bot RBAC security model and its limits",
        "How Bot RBAC protects your files: Google's drive.file scope, an encrypted token, a check "
        "on every call, no stored file contents, and the limits to know.",
        dt.date(2026, 12, 31),
        "Security",
    ),
    SitePage(
        "/docs/what-we-can-read",
        "site/what_we_can_read.html",
        "Exactly what Bot RBAC can read",
        "A table for each service, and for all you leave on the site: what the Bot RBAC server can "
        "read, what it cannot, and what encrypted does and does not mean.",
        dt.date(2026, 12, 31),
        "What we can read",
    ),
    SitePage(
        "/docs/prompt-injection-mcp",
        "site/prompt_injection.html",
        "Prompt injection and MCP: what a gateway stops",
        "How prompt injection steers AI assistants through MCP tools, what an access-control "
        "gateway like Bot RBAC limits, and what it can never stop.",
        _UPDATED,
        "Prompt injection",
    ),
    SitePage(
        "/docs/hand-off-a-task",
        "site/hand_off.html",
        "Hand off a task to another AI agent",
        "Give a task to another agent, yours or someone else's, with only the files, limits and "
        "end time you choose. Copy-paste steps for Google Drive and for code.",
        dt.date(2026, 12, 31),
        "Hand off a task",
    ),
    SitePage(
        "/docs/sharing",
        "site/sharing.html",
        "Share files between people and assistants",
        "Pair with another person so their assistant can read only what you share, or let your "
        "own assistants message each other. Every pairing needs your approval.",
        _UPDATED,
        "Sharing",
    ),
    SitePage(
        "/docs/self-hosting",
        "site/self_hosting.html",
        "Self-host Bot RBAC on Vercel's free plan",
        "Run your own copy of Bot RBAC: one Python function on Vercel's free plan plus Upstash "
        "Redis or Postgres, so the encrypted tokens stay with you.",
        _UPDATED,
        "Self-hosting",
    ),
    SitePage(
        "/faq",
        "site/faq.html",
        "FAQ: AI assistants, your files and Bot RBAC",
        "Answers about Bot RBAC: keeping Claude or ChatGPT out of your whole Google Drive, which "
        "assistants work, what is stored, cost, revoking and self-hosting.",
        dt.date(2026, 12, 31),
        "FAQ",
    ),
    SitePage(
        "/about",
        "site/about.html",
        "About Bot RBAC: who builds it and why",
        "Bot RBAC is an open-source project on GitHub. Why it exists, the design principles "
        "behind it, how to report a security issue, and how to contribute.",
        _UPDATED,
        "About",
    ),
]

FAQ_ITEMS: list[FaqItem] = [
    FaqItem(
        "What is Bot RBAC?",
        "Bot RBAC is an open-source access-control gateway between AI assistants and your files. "
        "RBAC stands for role-based access control. You connect Claude, ChatGPT, Grok or Cursor "
        "to one address and allow the items it may use. Every call is checked against that list "
        "before the assistant gets anything back.",
        "what-is-bot-rbac",
    ),
    FaqItem(
        "How do I stop Claude or ChatGPT from seeing my whole Google Drive?",
        "Connect the assistant to Google Drive through Bot RBAC, and disconnect its built-in Drive "
        "connector. Bot RBAC asks Google only for the drive.file permission, so Google opens just "
        "the files you pick in its file picker. The assistant then reaches only the picked files "
        "on your Allowed list.",
        "whole-drive",
    ),
    FaqItem(
        "Does Bot RBAC store my files?",
        "No. Files an assistant reads pass through; Bot RBAC does not keep, sell or train on them. "
        "The assistant's maker receives them under its own terms. Bot RBAC stores your lists, "
        "encrypted tokens and an activity log without file contents. A file sent to a person or "
        "attached to a message is held for a limited time, encrypted.",
        "store-files",
    ),
    FaqItem(
        "Can Bot RBAC’s server read my files?",
        "It can read what a service opens to it: in Google Drive the files you picked, in Notion "
        "the pages you shared, in OneDrive, Gmail, Outlook, the calendars and X (no direct messages) the whole account. "
        "It has the key to what it stores encrypted. Only sealed handoffs are closed to it. The "
        "guide Exactly what Bot RBAC can read has a table.",
        "server-read",
    ),
    FaqItem(
        "Can I hand a task to someone else's AI agent?",
        "Yes. You choose the files, read or edit, the limits and the end time, and see all of it "
        "before you send it. The other person picks the assistant that takes it. Either of you can "
        "stop it, and when it is back you see which files changed. It is experimental.",
        "hand-off",
    ),
    FaqItem(
        "Which AI assistants work with Bot RBAC?",
        "Claude, ChatGPT, Grok, Cursor and Muse connect with OAuth to one address that ends in "
        "/mcp, and each connection gets its own access level. On your computer, Bot RBAC Terminal "
        "puts Claude Code, Codex, Cursor and Gemini CLI behind a tool role you define on the "
        "website.",
        "which-assistants",
    ),
    FaqItem(
        "Can an assistant see files I didn't allow?",
        "No. Every call is checked against your Allowed list before any content is read, and "
        "anything outside the list is refused. For Google Drive there is a second limit: Google "
        "opens to Bot RBAC only the files you picked, and those Bot RBAC created.",
        "unlisted-files",
    ),
    FaqItem(
        "What happens when an assistant asks for a file I didn't allow?",
        "The call is refused. For Google Drive and OneDrive the assistant gets an approval link to "
        "show you, and you open it signed in to approve or deny. If you approve, the assistant "
        "tries again. A request expires after 7 days, and one connected app can have at most 50 "
        "waiting.",
        "approval-links",
    ),
    FaqItem(
        "How do I revoke an assistant's access?",
        "Remove the item on Files, or disconnect the assistant or the whole service under "
        "Connections. The next call is refused, within about two seconds. Connections also has "
        "Disconnect all assistants for emergencies. Anything an assistant already read is not "
        "recalled.",
        "revoke",
    ),
    FaqItem(
        "What does Bot RBAC cost?",
        "Bot RBAC is free and open source. The code is MIT-licensed and has no billing or paid "
        "features. Your own copy is designed to fit Vercel's free Hobby plan, for personal use, "
        "with storage on Upstash Redis's free plan or a Postgres database you choose. Past a "
        "provider's free tier, its own pricing applies.",
        "cost",
    ),
    FaqItem(
        "Is Bot RBAC open source?",
        "Yes. The server, the dashboard and the botrbac command-line tool are in one public GitHub "
        "repository under the MIT license. You can read the check that guards every call, run the "
        "test suite without a Google account, report issues or send pull requests.",
        "open-source",
    ),
    FaqItem(
        "Can I self-host Bot RBAC?",
        "Yes. Your own copy is one Python function on Vercel plus Upstash Redis or Postgres for "
        "storage, and takes about 30 minutes by hand. A coding agent such as Claude Code, Cursor "
        "or Codex can do most of it from the repository's setup guide. You then hold the encrypted "
        "tokens yourself.",
        "self-host",
    ),
    FaqItem(
        "What is MCP?",
        "MCP, the Model Context Protocol, is an open standard for connecting AI assistants to "
        "tools and data. An MCP server offers tools such as read_file or search_files, and the "
        "assistant calls them. Bot RBAC is an MCP server that checks each call before it returns "
        "anything.",
        "what-is-mcp",
    ),
    FaqItem(
        "Does Bot RBAC work with Notion and OneDrive?",
        "Yes. Both are optional, each with its own Allowed list. Notion opens to Bot RBAC only the "
        "pages you share on Notion's own screen, and your list narrows that. OneDrive has no "
        "per-file permission for personal accounts, so there Bot RBAC's list is the only check. "
        "Gmail, Google Calendar, Outlook and X work like OneDrive, where a site offers them.",
        "notion-onedrive",
    ),
    FaqItem(
        "How do I limit tools for Claude Code or Codex?",
        "Use Bot RBAC Terminal. Install the botrbac command, log in by approving a code in your "
        "browser, and give the computer a role on the website: a list of allowed tools and shell "
        "programs. Allowed and blocked calls are listed under Terminal, Agent activity.",
        "coding-agents",
    ),
    FaqItem(
        "Can a document trick my assistant?",
        "It can try. A file can hold text written to steer an assistant, which is called prompt "
        "injection. Bot RBAC marks file contents as untrusted, but it cannot control what a model "
        "does with text it reads. Give assistants Read only unless they must write, and allow only "
        "folders whose contents you trust.",
        "prompt-injection",
    ),
]


def nav_pages() -> list[SitePage]:
    return [p for p in SITE_PAGES if p.nav_label]


def faq_items() -> list[FaqItem]:
    return list(FAQ_ITEMS)


def site_routes() -> list[Route]:
    # Imported here: rendering imports this module for the page menu.
    from .pages.common import SESSION_COOKIES
    from .rendering import _env, cached_for_everyone, render, render_plain
    from .site_markdown import guide_markdown

    def handler(page: SitePage):  # type: ignore[no-untyped-def]
        async def endpoint(request: Request) -> Response:
            # With a session (the full app), a signed-in person keeps their dashboard menu
            # and the header marks the current page. The setup-only app has no session.
            if "session" not in request.scope:
                return render_plain(page.template, page=page, site_pages=SITE_PAGES, nav=page.path)
            if any(name in request.cookies for name in SESSION_COOKIES):
                return render(request, page.template, page=page, site_pages=SITE_PAGES)
            # No session cookie: this is the page every visitor gets, so the CDN may keep
            # it. It is built without looking at the session, because the session
            # middleware adds `Vary: Cookie` to any response that did, and the CDN keeps
            # nothing that varies by cookie. While it holds the page, a signed-in person
            # is served that copy too (the public header instead of their dashboard menu).
            return cached_for_everyone(
                render_plain(page.template, page=page, site_pages=SITE_PAGES, nav=page.path)
            )

        return endpoint

    def markdown_handler(page: SitePage):  # type: ignore[no-untyped-def]
        async def endpoint(_: Request) -> Response:
            html = render_plain(page.template, page=page, site_pages=SITE_PAGES, nav=page.path)
            base = str(_env.globals["site"]["base_url"])  # type: ignore[index]
            text = guide_markdown(
                bytes(html.body).decode(), page.path, base, page.updated.isoformat()
            )
            response = Response(text, media_type="text/markdown; charset=utf-8")
            if base:
                # The page is the one to index and to cite; this is the same text again.
                response.headers["link"] = f'<{base}{page.path}>; rel="canonical"'
            return cached_for_everyone(response)

        return endpoint

    routes = [Route(p.path, handler(p), methods=["GET"]) for p in SITE_PAGES]
    routes += [Route(p.markdown_path, markdown_handler(p), methods=["GET"]) for p in SITE_PAGES]
    if any(p.path == "/docs" for p in SITE_PAGES):
        # A hand-typed /docs/ would otherwise reach the catch-all and a 404.
        routes.append(Route("/docs/", lambda _: RedirectResponse("/docs", 308), methods=["GET"]))
        # The nav calls the guides "Help", so a guessed /help lands there too.
        routes.append(Route("/help", lambda _: RedirectResponse("/docs", 308), methods=["GET"]))
    return routes
