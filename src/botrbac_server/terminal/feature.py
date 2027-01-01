"""Bot RBAC Terminal's dashboard pages."""

import csv
import hashlib
import io
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from botrbac_cli import __version__, chain, sealing, signing, versions
from botrbac_cli.api import DEFAULT_SERVER
from botrbac_cli.identity import (
    ANSWER_PATH,
    HANDOFFS_PATH,
    REQUEST_PATH,
    SEALING_KEY_PATH,
    SEALING_KEYS_PATH,
    TIMESTAMP,
    VAULT_LIST_PATH,
    VAULT_READ_PATH,
)
from botrbac_cli.patterns import allows
from botrbac_cli.patterns import validate as validate_pattern
from botrbac_cli.patterns import validate_all as validate_patterns

from ..audit import audit_owner
from ..auth import current_actor, extract_token
from ..config import DEFAULT_SOURCE_REPO, clean_install_ref, clean_source_repo
from ..item_vault import Caller, VaultError, terminal_reader
from ..ratelimit import allow, ip_identity
from ..untrusted import safe_labels
from . import backtest, handoffs, identity, present
from . import export as otlp_export
from .approval_pages import approval_routes
from .approvals import ANSWERS, CommandRequest, CommandRequests, RequestError
from .coverage import clean_coverage, unhooked
from .device import DeviceError, Terminal, Terminals, normalize_user_code
from .ingest import (
    PAGE_ROWS,
    RETENTION_DAYS,
    RETENTION_MAX_ROWS,
    ROWS_PER_DAY,
    Busy,
    IngestError,
    OverBudget,
    TerminalActivity,
)
from .provenance import DROPPED_FIELDS, SEALED_FIELDS
from .provenance import FIELDS as PROVENANCE_FIELDS
from .roles import (
    BUILTIN,
    DEFAULT_OFFLINE_DAYS,
    FORMER_NAMES,
    READ_ONLY,
    TEMPLATES,
    RoleError,
    TerminalRoles,
)
from .sealing_keys import KeyRefused, SealingKeys
from .webhook import AuditWebhook, WebhookError

logger = logging.getLogger(__name__)

Handler = Callable[[Request], Awaitable[Response]]
FormHandler = Callable[[Request, Any], Awaitable[Response]]

# Every key this feature writes starts with this, so it never touches existing records.
KEY_PREFIX = "term:"


@dataclass
class Kit:
    """The dashboard helpers these pages use (the wrappers are made in dashboard.py,
    `render` and `flash` are in rendering.py)."""

    owner_only: Callable[[Handler], Handler]
    csrf_protected: Callable[[FormHandler], Handler]
    render: Callable[..., Response]
    flash: Callable[[Request, str, str], None]


def vault_caller(terminal: Terminal, agent: Any = "", barred: bool = False) -> Caller:
    """Who the Vault's log names for a read from a computer. It reads only the items
    that name it: a computer has no "whole Vault" switch."""
    said = _AGENT_NAME.sub("", agent if isinstance(agent, str) else "")[:40].strip()
    computer = terminal.name or "a computer"
    # The agent's name is its own word for itself; the computer's is the owner's.
    name = f"{said} on {computer}" if said else computer
    return Caller(
        name, "terminal", grant=terminal_reader(terminal.id), sees_all=False, barred=barred
    )


async def _run(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return await anyio.to_thread.run_sync(lambda: fn(*args, **kwargs))


def epoch_iso(value: Any) -> str:
    """Seconds since 1970 as ISO 8601, for the dashboard's `when` filter."""
    try:
        return datetime.fromtimestamp(float(value), UTC).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _me() -> str:
    email = current_actor.get()
    assert email, "owner_only sets the actor"
    return email


API_WINDOW = 600
# Per address, per 10 minutes. A login polls every 5 seconds for up to 10 minutes
# (120 polls), so token calls get room for a few logins behind one address.
DEVICE_LIMIT = 30
TOKEN_LIMIT = 600
# Per signed-in person, per 10 minutes: approving or refusing codes on /device.
APPROVE_LIMIT = 30
# ... and looking codes up on /device (a hit shows the other computer's name).
LOOKUP_LIMIT = 60
# ... and testing a role against past activity (each test reads the whole log).
BACKTEST_LIMIT = 60
# Calls by one signed-in terminal (policy checks and audit batches).
TERMINAL_LIMIT = 240
# Refreshes by one terminal, per 10 minutes: it refreshes about once an hour, and once
# per agent process at most when several start together.
REFRESH_LIMIT = 30
MAX_BODY = 2 * 1024 * 1024
# A Vault request is an id, a reason and an agent's name.
VAULT_BODY = 4096
# A blocked call: ids, program names, and the command when it is recorded, sealed.
REQUEST_BODY = 64 * 1024
SEALING_KEY_BODY = 1024
_AGENT_NAME = re.compile(r"[^A-Za-z0-9 _.-]")
MAX_UNGUARDED = 50
# Activity links that narrow the page to one thing by its id: one prompt, one agent
# session, one helper agent (subagent), or the helpers one agent started.
# "Stop repeats": how many times in a row a call may fail before the next identical one is
# blocked (signed into the policy as `repeat_limit`; botrbac_cli.repeats).
REPEAT_LIMIT = 5
LINK_FILTERS = ("prompt_id", "agent_session_id", "agent_id", "parent_agent_id")
ACTIVITY_PAGE = PAGE_ROWS
# Newest rows read to fill the agent filter and tell whether there is any activity.
ACTIVITY_SAMPLE = 500
_TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
SETUP_MD = _TEMPLATES / "terminal_setup.md"
INSTALL_SH = _TEMPLATES / "terminal_install.sh"
# A site address that is safe to bake into a shell script and markdown as is: https, or
# http only on this computer (as APP_BASE_URL allows). Used with fullmatch. `[::1]` is
# left out: brackets are glob characters to the shell and to curl.
_SAFE_SITE = re.compile(
    r"(https://[A-Za-z0-9.-]+|http://(localhost|127\.0\.0\.1))"
    r"(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?"
)
AGENTS = (
    ("claude-code", "Claude Code"),
    ("cursor", "Cursor"),
    ("codex", "Codex"),
    ("gemini", "Gemini CLI"),
)


WEBHOOK_HOST_REFUSED = (
    "That host could not be used. Use a public https address whose name can be looked up."
)
WEBHOOK_ERRORS = {
    "invalid_webhook_url": "Use an https address on port 443, with no user, query or fragment.",
    # One answer for a name that does not resolve and for one that resolves to a private
    # address, so the form does not say which names exist inside this server's network.
    "webhook_host_unknown": WEBHOOK_HOST_REFUSED,
    "webhook_host_not_public": WEBHOOK_HOST_REFUSED,
    "webhook_disabled": "This site has no ENCRYPTION_KEY, so it cannot send audit webhooks.",
    "": "That webhook could not be saved.",
}


def safe_site(base: str) -> str:
    base = base.rstrip("/")
    return base if _SAFE_SITE.fullmatch(base) else DEFAULT_SERVER


def install_command(base: str, agent: str = "claude-code") -> str:
    return f"curl -fsSL {safe_site(base)}/terminal/install.sh | sh -s -- --agent {agent}"


def safe_repo(repo: str | None) -> str:
    """The source repository, checked again where it is written into a script or a page
    (Settings already refused anything else), so no caller can bake in something odd."""
    return clean_source_repo(repo or "") or DEFAULT_SOURCE_REPO


def safe_ref(ref: str | None) -> str:
    """The git ref the installer is pinned to, or "" for the default branch."""
    return clean_install_ref(ref or "") or ""


def install_source(repo: str | None = None, ref: str | None = None) -> str:
    """What uv and pipx are told to install: `git+<repo>`, at `@<ref>` when pinned."""
    source = f"git+{safe_repo(repo)}"
    pinned = safe_ref(ref)
    return f"{source}@{pinned}" if pinned else source


# The name botrbac is published under on PyPI, and the shape of a release tag there.
PYPI_NAME = "botrbac"
_RELEASE_TAG = re.compile(r"v(\d{1,5}\.\d{1,5}\.\d{1,5})")


def pypi_requirement(
    repo: str | None = None, ref: str | None = None, from_pypi: bool = False
) -> str:
    """The same version as a PyPI requirement (`botrbac==0.2.0`), or "" when there is none.

    Off unless the deployment says so (TERMINAL_INSTALL_FROM_PYPI): whoever holds the
    `botrbac` name on PyPI decides what such an install runs, so a site turns this on only
    once the release it names is published there by this project. Even then only the
    upstream repository's tagged releases (`vX.Y.Z`) qualify: a fork, a branch, a single
    commit or no version at all is installed from git."""
    if not from_pypi or safe_repo(repo) != DEFAULT_SOURCE_REPO:
        return ""
    match = _RELEASE_TAG.fullmatch(safe_ref(ref))
    return f"{PYPI_NAME}=={match.group(1)}" if match else ""


def install_script(
    base: str, repo: str | None = None, ref: str | None = None, from_pypi: bool = False
) -> str:
    """/terminal/install.sh with this site's address, repository and version filled in.
    Every value has passed a pattern with no quote, space or shell character in it, and
    the script holds each one in single quotes."""
    return (
        INSTALL_SH.read_text(encoding="utf-8")
        .replace("{{ server }}", safe_site(base))
        .replace("{{ source }}", install_source(repo, ref))
        .replace("{{ pypi }}", pypi_requirement(repo, ref, from_pypi))
        .replace("{{ ref }}", safe_ref(ref))
    )


def login_command(base: str) -> str:
    """`botrbac login`, with --server only when this site is not the CLI's default."""
    base = safe_site(base)
    return "botrbac login" if base == DEFAULT_SERVER else f"botrbac login --server {base}"


def setup_markdown(
    base: str, repo: str | None = None, ref: str | None = None, from_pypi: bool = False
) -> str:
    """The setup steps a coding agent follows (/terminal/setup.md), for this site."""
    base = safe_site(base)
    pinned = safe_ref(ref)
    source = install_source(repo, ref)
    # From PyPI first only where the site opted in and names a release published there,
    # with git as the way on. Otherwise git alone, always at the site's version.
    primary = pypi_requirement(repo, ref, from_pypi)
    mark = primary.removeprefix(PYPI_NAME) or f"@{pinned}"
    note = (
        f" (`{mark}` is the version this site runs; keep it, so botrbac matches the site)"
        if pinned
        else ""
    )
    fallback = (
        f"\nIf PyPI does not have `{primary}`, install the same code from the repository "
        f"instead:\n`uv tool install {source}` (or `pipx install {source}`).\n"
        if primary
        else ""
    )
    text = SETUP_MD.read_text(encoding="utf-8")
    return (
        text.replace("{{ server }}", base)
        .replace("{{ login }}", login_command(base))
        .replace("{{ install }}", primary or source)
        .replace("{{ install_fallback }}", fallback)
        .replace("{{ source }}", source)
        .replace("{{ repo }}", safe_repo(repo))
        .replace("{{ pin_note }}", note)
    )


async def _body(request: Request) -> dict[str, Any]:
    """JSON or a form, as OAuth clients send either. Anything else is empty."""
    kind = request.headers.get("content-type", "")
    try:
        if kind.startswith("application/json"):
            data = await request.json()
            return data if isinstance(data, dict) else {}
        form = await request.form()
        return {k: str(v) for k, v in form.items()}
    except Exception:  # noqa: BLE001 - a malformed body is just empty
        return {}


async def _read_capped(request: Request, limit: int) -> bytes | None:
    """The body, or None when it is (or claims to be) larger than `limit`. Counted while
    streaming, so a chunked request without Content-Length is capped too."""
    try:
        if int(request.headers.get("content-length") or 0) > limit:
            return None
    except ValueError:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _listed(names: list[str]) -> str:
    """`a`, `a and b`, `a, b and c`."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _oauth_error(code: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status, headers={"cache-control": "no-store"})


def _too_many() -> JSONResponse:
    # Not RFC 8628's slow_down: that tells a client to poll more slowly, not to wait.
    return JSONResponse(
        {"error": "rate_limited"},
        status_code=429,
        headers={"cache-control": "no-store", "retry-after": "60"},
    )


@dataclass
class TerminalFeature:
    store: Any
    base_url: str | None = None
    signed_in: Callable[[str], bool] = lambda _email: True
    # ENCRYPTION_KEY: policies are signed with a key derived from it, and recorded
    # commands are sealed to another. None: unsigned, and commands are never recorded.
    signing_secret: str | None = None
    # TERMINAL_ACTIVITY_DAYS, TERMINAL_ACTIVITY_MAX_ROWS, TERMINAL_ACTIVITY_ROWS_PER_DAY.
    activity_days: int = RETENTION_DAYS
    activity_max_rows: int = RETENTION_MAX_ROWS
    activity_rows_per_day: int = ROWS_PER_DAY
    # SOURCE_REPO_URL, and what the installer is pinned to (Settings.install_ref).
    source_repo: str = DEFAULT_SOURCE_REPO
    install_ref: str | None = None
    # TERMINAL_INSTALL_FROM_PYPI: try PyPI first for a pinned upstream release.
    install_from_pypi: bool = False
    # The Vault (item_vault.ItemVault), where the deployment has one. A computer reads
    # only the items its owner chose it for (docs/vault.md).
    item_vault: Any = None
    # Tells a person's browsers about an Inbox item (webpush.py): (address, item key).
    notify: Callable[[str, str], Any] | None = None
    # Handoffs of code between computers (handoffs/code.py), where the deployment has them.
    handoffs: Any = None
    roles: TerminalRoles = field(init=False)
    terminals: Terminals = field(init=False)
    requests: CommandRequests = field(init=False)
    activity: TerminalActivity = field(init=False)
    # (email, terminal id, new rows): for the organization it is assigned to (orgs.py).
    on_rows: Callable[[str, str, list[dict[str, Any]]], None] | None = field(
        init=False, default=None
    )
    webhook: AuditWebhook = field(init=False)

    def __post_init__(self) -> None:
        self._signing_key = (
            signing.key_from_secret(self.signing_secret) if self.signing_secret else None
        )
        self._command_key = (
            sealing.key_from_secret(self.signing_secret) if self.signing_secret else None
        )
        self.roles = TerminalRoles(self.store)
        self.terminals = Terminals(self.store, self.roles, self.signed_in)
        self.requests = CommandRequests(self.store, self.roles, self.terminals)
        self.sealing_keys = SealingKeys(self.store, self.terminals)
        self.activity = TerminalActivity(
            self.store,
            retention_days=self.activity_days,
            max_rows=self.activity_max_rows,
            rows_per_day=self.activity_rows_per_day,
        )
        self.webhook = AuditWebhook(self.store, self.signing_secret)

    def site(self, request: Request) -> str:
        return safe_site(self.base_url or str(request.base_url))

    def own_site(self, request: Request) -> str | None:
        """This site's address for the install script and setup guide, or None when it
        cannot be written into them safely. Those two send a computer's login somewhere,
        so they are refused then, never pointed at the default site instead."""
        base = (self.base_url or str(request.base_url)).rstrip("/")
        return base if _SAFE_SITE.fullmatch(base) else None

    def policy_for(self, terminal: Terminal) -> dict[str, Any]:
        """What the CLI enforces: this terminal's role, every role it may narrow to with
        --role, and sessions revoked on the website."""
        email = terminal.email
        role = self.roles.effective(email, terminal.role_id)
        body: dict[str, Any] = {
            "email": email,
            "terminal": {"id": terminal.id, "name": terminal.name},
            "role": role.public(),
            "roles": [r.public() for r in self.roles.all(email)],
            "revoked_sessions": self.activity.revoked_sessions(email),
        }
        if self._command_key is not None and self.activity.records_commands(email):
            # "Record commands" is on: the CLI seals what agents run to this key.
            body["command_key"] = sealing.public_key_text(self._command_key)
        if self.activity.stops_repeats(email):
            # "Stop repeats" is on: the hook blocks a call that already failed this
            # many times in a row (botrbac_cli.repeats).
            body["repeat_limit"] = REPEAT_LIMIT
        digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        body["version"] = digest[:16]
        body["issued_at"] = time.time()
        # Not part of `version` above, which names the role. `botrbac doctor` compares it
        # with the release on the computer.
        body["site_version"] = __version__
        if self._signing_key is not None:
            # The CLI checks this against the key it pinned at login, so an edited
            # policy cache on the computer blocks every tool instead of widening a role.
            body["signature"] = signing.sign(self._signing_key, body)
        return body

    # ---- blocked calls the person is asked about (approvals.py) -----------------

    def request_body(self, terminal: Terminal, asked: CommandRequest) -> dict[str, Any]:
        """What the computer is told about its request: the question's facts while it is
        open, then the answer. An approval for one call is signed like a policy."""
        base = (self.base_url or "").rstrip("/")
        body: dict[str, Any] = {
            "status": "pending",
            "url": f"{base}/terminal/requests/{asked.id}",
            "wants_role": asked.wants_role,
        }
        if asked.answer == "no":
            body["status"] = "denied"
        elif asked.answer == "role":
            body.update(status="role", role_name=asked.role_name)
        elif asked.answer == "once":
            until = self.requests.collect(terminal.email, asked)
            if until is None:
                body["status"] = "expired"
                return body
            grant: dict[str, Any] = {
                "kind": "once",
                "request": asked.id,
                "terminal": terminal.id,
                "digest": asked.digest,
                "expires_at": until,
            }
            if self._signing_key is not None:
                grant["signature"] = signing.sign(self._signing_key, grant)
            left = max(1, round((until - time.time()) / 60))
            body.update(status="once", grant=grant, minutes=left)
        elif self.requests.expired(asked):
            body["status"] = "expired"
        else:
            plan = self.requests.plan(terminal.email, asked)
            if plan is not None:
                body.update(
                    role_name=plan.role.name, add=plan.add, copies=plan.copies, others=plan.others
                )
        return body

    def terminal_answer(self, terminal: Terminal, data: dict[str, Any]) -> dict[str, Any]:
        """What the person chose in the terminal. It never changes a role."""
        request_id, answer = str(data.get("id") or ""), str(data.get("answer") or "")
        asked = self.requests.get(terminal.email, request_id)
        if asked is None or asked.terminal_id != terminal.id or answer not in ANSWERS:
            raise RequestError("invalid_request")
        if answer == "role":
            return self.request_body(terminal, self.requests.wish(terminal.email, request_id))
        done = self.requests.answer(terminal.email, request_id, answer, "terminal")
        audit_owner(f"command_{answer}", computer=terminal.name, tool=done.tool, via="terminal")
        return self.request_body(terminal, done)

    def request_command(self, asked: CommandRequest) -> str | None:
        """The blocked call's text for its owner, or None when it was not recorded."""
        if not asked.command or self._command_key is None:
            return None
        try:
            return sealing.open_sealed(self._command_key, asked.id, asked.command)
        except sealing.SealError:
            return None

    def command_key_for(self, email: str) -> Any:
        """The key that opens this person's sealed commands, while recording is on."""
        if self._command_key is None or not self.activity.records_commands(email):
            return None
        return self._command_key

    def open_commands(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Copies of `rows` with each sealed command and task opened, for the owner's eyes
        only. One that will not open (ENCRYPTION_KEY changed) says so with
        `<field>_unreadable`. A `description` stored before it was dropped (the model's
        own summary of its command, not evidence) is left out of pages and exports."""
        out = []
        for row in rows:
            if not DROPPED_FIELDS.isdisjoint(row):
                row = {k: v for k, v in row.items() if k not in DROPPED_FIELDS}
            event_id = str(row.get("event_id", ""))
            fields = [("command", event_id)] + [(n, f"{event_id}:{n}") for n in SEALED_FIELDS]
            for name, aad in fields:
                sealed = row.get(name)
                if not sealed:
                    continue
                text = None
                if self._command_key is not None:
                    try:
                        text = sealing.open_sealed(self._command_key, aad, sealed)
                    except sealing.SealError:
                        text = None
                row = {**row, name: text, f"{name}_unreadable": text is None}
            out.append(row)
        return out

    def backtest(
        self,
        email: str,
        patterns: list[str],
        days: int,
        terminal_ids: list[str],
    ) -> backtest.Backtest:
        """Replay this person's kept activity against `patterns` (backtest.py). Only the
        computers in `terminal_ids` (their own), or every one of theirs when empty."""
        mine = self.terminals.for_person(email)
        picked = [t for t in mine if t.id in set(terminal_ids)] or mine
        rows = list(self.activity.everything(email))
        key = self.command_key_for(email)

        def command_of(row: Any) -> str | None:
            sealed = row.get("command")
            if key is None or not isinstance(sealed, str) or not sealed:
                return None
            try:
                return sealing.open_sealed(key, str(row.get("event_id") or ""), sealed)
            except sealing.SealError:
                return None

        return backtest.run(
            rows,
            patterns,
            now=time.time(),
            days=days,
            terminals={t.id for t in picked},
            computer_names=[t.name for t in picked],
            retention_days=self.activity.retention_days,
            command_of=command_of,
            log_full=len(rows) >= self.activity.max_rows,
        )

    def open_tree(self, tree: dict[str, Any]) -> dict[str, Any]:
        """A session tree (TerminalActivity.session) with each start row opened."""
        return {
            **tree,
            "start": self.open_commands([tree["start"]])[0],
            "children": [self.open_tree(c) for c in tree.get("children") or []],
        }

    def checkpoint_for(self, email: str, terminal_id: str) -> dict[str, Any] | None:
        """The newest chained row accepted from this terminal, signed with the policy
        key (integrity.py, botrbac_cli.chain). None before its first chained row."""
        tip = self.activity.chains.tip(email, terminal_id)
        if tip is None:
            return None
        body = chain.checkpoint_body(terminal_id, tip[0], tip[1], time.time())
        if self._signing_key is not None:
            body["signature"] = signing.sign(self._signing_key, body)
        return body

    @property
    def policy_key(self) -> str | None:
        """The public key the CLI pins at login, or None when policies are not signed."""
        if self._signing_key is None:
            return None
        return signing.public_key_text(self._signing_key)

    # ---- API (no cookies; mounted outside the dashboard) -----------------------

    def api_routes(self) -> list[Route]:
        async def limited(request: Request, name: str, limit: int) -> bool:
            who = ip_identity(request.scope)
            return not await _run(allow, self.store, name, who, limit, API_WINDOW)

        async def device(request: Request) -> Response:
            if await limited(request, "termdevice", DEVICE_LIMIT):
                return _too_many()
            data = await _body(request)
            started = await _run(self.terminals.start, data)
            base = (self.base_url or str(request.base_url)).rstrip("/")
            started["verification_uri"] = f"{base}/device"
            started["verification_uri_complete"] = f"{base}/device?code={started['user_code']}"
            return JSONResponse(started, headers={"cache-control": "no-store"})

        async def token(request: Request) -> Response:
            if await limited(request, "termtoken", TOKEN_LIMIT):
                return _too_many()
            data = await _body(request)
            grant = str(data.get("grant_type") or "")
            if grant == "urn:ietf:params:oauth:grant-type:device_code":
                try:
                    issued = await _run(self.terminals.poll, str(data.get("device_code") or ""))
                except DeviceError as exc:
                    return _oauth_error(exc.code)
            elif grant == "refresh_token":
                refresh_token = str(data.get("refresh_token") or "")
                owner = await _run(self.terminals.refresh_owner, refresh_token)
                if owner and not await _run(
                    allow, self.store, "termrefresh", owner, REFRESH_LIMIT, API_WINDOW
                ):
                    return _too_many()
                issued = await _run(self.terminals.refresh, refresh_token)
                if issued is None:
                    return _oauth_error("invalid_grant")
            else:
                return _oauth_error("unsupported_grant_type")
            if data.get("public_key"):
                # This terminal's signing key: kept at login, or at the first refresh of
                # a terminal that has none. Never replaced (terminal.identity).
                added = await _run(
                    self.terminals.register_key, issued["terminal_id"], data.get("public_key")
                )
                if added:
                    via = "login" if grant != "refresh_token" else "refresh"
                    await _run(
                        self.terminals.touch,
                        issued["terminal_id"],
                        key_registered={"at": time.time(), "via": via},
                    )
                    # In the terminal owner's Activity, not whoever the request runs as.
                    owner_terminal = await _run(self.terminals.get, issued["terminal_id"])
                    actor = current_actor.set(owner_terminal.email if owner_terminal else None)
                    try:
                        audit_owner(
                            "terminal_key_registered", terminal=issued["terminal_id"], via=via
                        )
                    finally:
                        current_actor.reset(actor)
            if self.policy_key:
                issued["policy_key"] = self.policy_key
            return JSONResponse(issued, headers={"cache-control": "no-store"})

        async def caller(request: Request) -> Terminal | Response:
            raw = extract_token(request.headers.get("authorization"))
            terminal = await _run(self.terminals.resolve, raw) if raw else None
            if terminal is None:
                return JSONResponse(
                    {"error": "invalid_token"},
                    status_code=401,
                    headers={"www-authenticate": 'Bearer error="invalid_token"'},
                )
            if not await _run(
                allow, self.store, "termcall", terminal.id, TERMINAL_LIMIT, API_WINDOW
            ):
                return JSONResponse({"error": "rate_limited"}, status_code=429)
            return terminal

        async def signed_body(
            request: Request, terminal: Terminal, limit: int
        ) -> dict[str, Any] | Response:
            """The JSON object in a request this terminal signed with its own key, once. An
            unsigned one is refused too: a copied access token alone does nothing here."""
            raw = await _read_capped(request, limit)
            if raw is None:
                return JSONResponse({"error": "too_large"}, status_code=413)
            public_key = await _run(self.terminals.public_key, terminal.id)
            try:
                signed = await _run(
                    identity.verify_request,
                    self.store,
                    public_key,
                    terminal.id,
                    request.url.path,
                    request.headers,
                    raw,
                    time.time(),
                )
            except identity.SignatureRejected as exc:
                return JSONResponse({"error": exc.code}, status_code=401)
            if not signed:
                # Logged in before computers had keys: `botrbac login` again gives it one.
                return JSONResponse({"error": "signature_required"}, status_code=401)
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                data = None
            if not isinstance(data, dict):
                return JSONResponse({"error": "invalid_request"}, status_code=400)
            return data

        async def sealing_key(request: Request) -> Response:
            """Registers this computer's public sealing key (`botrbac_cli.handoffs`)."""
            terminal = await caller(request)
            if isinstance(terminal, Response):
                return terminal
            data = await signed_body(request, terminal, SEALING_KEY_BODY)
            if isinstance(data, Response):
                return data
            try:
                added = await _run(self.sealing_keys.register, terminal, data.get("key"))
            except KeyRefused as exc:
                return JSONResponse({"error": exc.code}, status_code=exc.status)
            if added:
                actor = current_actor.set(terminal.email)
                try:
                    audit_owner("sealing_key_registered", terminal=terminal.id)
                finally:
                    current_actor.reset(actor)
            return JSONResponse({"registered": True}, headers={"cache-control": "no-store"})

        async def sealing_keys(request: Request) -> Response:
            """The person's own computers' public keys, or those of the one computer named
            when `sealing_keys.may_read` lets this one have them."""
            terminal = await caller(request)
            if isinstance(terminal, Response):
                return terminal
            data = await signed_body(request, terminal, SEALING_KEY_BODY)
            if isinstance(data, Response):
                return data
            wanted = data.get("terminal_id")
            if wanted:
                one = await _run(self.sealing_keys.read_for, terminal, str(wanted))
                if one is None:
                    return JSONResponse({"error": "not_found"}, status_code=404)
                found = [one]
            else:
                found = await _run(self.sealing_keys.of_person, terminal.email)
            return JSONResponse({"computers": found}, headers={"cache-control": "no-store"})

        async def handoff(request: Request) -> Response:
            """One request about a handoff (terminal/handoffs.py). Signed, like the rest."""
            terminal = await caller(request)
            if isinstance(terminal, Response):
                return terminal
            data = await signed_body(request, terminal, handoffs.MAX_BODY)
            if isinstance(data, Response):
                return data
            if self.handoffs is None:
                return JSONResponse({"error": "handoffs_unavailable"}, status_code=404)
            action = request.path_params["action"]
            signed_at = int(request.headers[TIMESTAMP])  # signed_body checked it
            status, said = await _run(
                handoffs.answer, self.handoffs, terminal, action, data, signed_at
            )
            return JSONResponse(said, status_code=status, headers={"cache-control": "no-store"})

        async def policy(request: Request) -> Response:
            terminal = await caller(request)
            if isinstance(terminal, Response):
                return terminal
            seen: dict[str, Any] = {"last_seen": time.time()}
            # Before 0.4.0 a computer named its release only at login, which then stands.
            version = versions.release(request.headers.get(versions.HEADER))
            if version:
                seen["version"] = version
            await _run(self.terminals.touch, terminal.id, **seen)
            body = await _run(self.policy_for, terminal)
            return JSONResponse(body, headers={"cache-control": "no-store"})

        async def audit(request: Request) -> Response:
            terminal = await caller(request)
            if isinstance(terminal, Response):
                return terminal
            raw = await _read_capped(request, MAX_BODY)
            if raw is None:
                return JSONResponse({"error": "too_large"}, status_code=413)
            public_key = await _run(self.terminals.public_key, terminal.id)
            try:
                signed = await _run(
                    identity.verify_batch,
                    self.store,
                    public_key,
                    terminal.id,
                    request.headers,
                    raw,
                    time.time(),
                )
            except identity.SignatureRejected as exc:
                return JSONResponse({"error": exc.code}, status_code=401)
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                data = None
            if not isinstance(data, dict):
                return JSONResponse({"error": "invalid_request"}, status_code=400)
            command_key = await _run(self.command_key_for, terminal.email)
            # The role and policy the site has for this terminal now: `grant` is built
            # from these, not from the role names the computer wrote into its rows.
            policy = await _run(self.policy_for, terminal)
            assigned = {"role": policy["role"]["name"], "policy_version": policy["version"]}
            stored: list[dict[str, Any]] = []
            try:
                result = await _run(
                    self.activity.add,
                    terminal.email,
                    terminal.id,
                    terminal.name,
                    data.get("rows"),
                    command_key,
                    stamp=identity.stamper(terminal, signed, stored, assigned),
                )
            except IngestError as exc:
                return JSONResponse({"error": "invalid_request", "message": str(exc)}, 400)
            except Busy:
                # Another upload from this terminal is being stored. The CLI keeps the
                # rows and sends them again at its next sync (409 is not permanent).
                return JSONResponse(
                    {"error": "busy"}, status_code=409, headers={"retry-after": "5"}
                )
            except OverBudget as exc:
                # This terminal sent its rows for today: they wait on the computer.
                return JSONResponse(
                    {"error": "row_budget_exceeded"},
                    status_code=429,
                    headers={"retry-after": str(exc.retry_after)},
                )
            if stored and self.on_rows is not None:
                try:
                    await _run(self.on_rows, terminal.email, terminal.id, stored)
                except Exception:
                    # The upload stands: the computer would only send the same rows again.
                    logger.exception("an organization's rows from a terminal were not saved")
            if stored:
                # Best effort, short timeout; never fails the upload (terminal.webhook).
                await _run(self.webhook.deliver, terminal.email, stored, command_key)
            tools = data.get("tools")
            seen = present.tools_in(stored)  # what hooks saw: offered as tick boxes too
            if isinstance(tools, list) or seen:
                listed = tools[:500] if isinstance(tools, list) else []
                await _run(self.roles.note_tools, terminal.email, [*listed, *seen])
            changes: dict[str, Any] = {"last_seen": time.time()}
            queued = data.get("queued")
            if isinstance(queued, int) and queued >= 0:
                changes["queued"] = min(queued, 10**9)
            hooks = data.get("hooks")
            if isinstance(hooks, dict):
                changes["hook_missing"] = sorted(
                    str(agent)[:40]
                    for agent, status in list(hooks.items())[:10]
                    if status in ("missing", "disabled")
                )
            unguarded = data.get("unguarded")
            if isinstance(unguarded, list):
                changes["unguarded"] = sorted(
                    {str(u)[:64] for u in unguarded if isinstance(u, str) and u.strip()}
                )[:MAX_UNGUARDED]
            coverage = clean_coverage(data.get("coverage"))
            if coverage is not None:
                changes["coverage"] = coverage
            await _run(self.terminals.touch, terminal.id, **changes)
            checkpoint = await _run(self.checkpoint_for, terminal.email, terminal.id)
            if checkpoint is not None:
                result = {**result, "checkpoint": checkpoint}
            return JSONResponse(result)

        async def checkpoint(request: Request) -> Response:
            terminal = await caller(request)
            if isinstance(terminal, Response):
                return terminal
            body = await _run(self.checkpoint_for, terminal.email, terminal.id)
            return JSONResponse({"checkpoint": body}, headers={"cache-control": "no-store"})

        async def permission(request: Request) -> Response:
            """A blocked call the person is asked about, and what they chose in the
            terminal (terminal/approvals.py). Signed with the computer's own key."""
            terminal = await caller(request)
            if isinstance(terminal, Response):
                return terminal
            data = await signed_body(request, terminal, REQUEST_BODY)
            if isinstance(data, Response):
                return data
            answering = request.url.path == ANSWER_PATH

            def work() -> dict[str, Any]:
                actor = current_actor.set(terminal.email)
                try:
                    if answering:
                        return self.terminal_answer(terminal, data)
                    asked, new = self.requests.ask(terminal, data)
                    if new and data.get("terminal") is not True and self.notify is not None:
                        # The agent's program cannot ask in the terminal.
                        self.notify(terminal.email, f"command:{asked.id}")
                    return self.request_body(terminal, asked)
                finally:
                    current_actor.reset(actor)

            try:
                body = await _run(work)
            except RequestError as exc:
                status = 400 if exc.code == "invalid_request" else 409
                return JSONResponse({"error": exc.code}, status_code=status)
            return JSONResponse(body, headers={"cache-control": "no-store"})

        async def vault(request: Request) -> Response:
            """vault_list and vault_read for an agent on this computer (the CLI's
            gateway calls this). Signed with the computer's own key, so a copied access
            token alone reads nothing."""
            terminal = await caller(request)
            if isinstance(terminal, Response):
                return terminal
            if self.item_vault is None:
                return JSONResponse({"error": "vault_unavailable"}, status_code=404)
            data = await signed_body(request, terminal, VAULT_BODY)
            if isinstance(data, Response):
                return data
            reading = request.url.path == VAULT_READ_PATH

            def caller_now() -> Caller | None:
                # The gateway checks the role too, on the computer. An agent there could
                # sign a request without the gateway, so it is decided here as well.
                now = self.terminals.get(terminal.id)
                if now is None or now.email != terminal.email:
                    return None
                role = self.roles.effective(now.email, now.role_id)
                tool = "botrbac/vault_read" if reading else "botrbac/vault_list"
                return vault_caller(now, data.get("agent"), not allows(role.patterns, tool))

            asked = await _run(caller_now)
            if asked is None:
                return JSONResponse({"error": "invalid_token"}, status_code=401)
            who = replace(asked, again=caller_now)

            def work() -> dict[str, Any]:
                # The Vault is kept per person: this computer's owner, nobody else.
                actor = current_actor.set(terminal.email)
                try:
                    if not reading:
                        return dict(safe_labels(self.item_vault.list_for_assistant(who)))
                    item_id = str(data.get("item_id") or "")
                    out = dict(
                        safe_labels(
                            self.item_vault.read_for_assistant(
                                item_id, str(data.get("reason") or ""), who
                            )
                        )
                    )
                    # A refusal is in the Vault's own log; a value handed out is on
                    # the person's Activity too, as an app's read is.
                    audit_owner(
                        "vault_terminal_read",
                        item=item_id,
                        name=str(out.get("name") or ""),
                        computer=who.name,
                    )
                    return out
                finally:
                    current_actor.reset(actor)

            try:
                body = await _run(work)
            except VaultError as exc:
                # 200 with the refusal inside, as the MCP tools answer: the agent is
                # told why in words.
                body = exc.payload()
            return JSONResponse(body, headers={"cache-control": "no-store"})

        def no_address() -> Response:
            return PlainTextResponse(
                "This site's address cannot be written into the installer. Whoever runs "
                "it: set APP_BASE_URL to a plain https://host address (letters, digits, "
                "dots and dashes, an optional port and path).\n",
                status_code=503,
                headers={"cache-control": "no-store"},
            )

        async def setup_md(request: Request) -> Response:
            site = self.own_site(request)
            if site is None:
                return no_address()
            text = await _run(
                setup_markdown, site, self.source_repo, self.install_ref, self.install_from_pypi
            )
            return PlainTextResponse(
                text, media_type="text/markdown", headers={"cache-control": "no-cache"}
            )

        async def install_sh(request: Request) -> Response:
            site = self.own_site(request)
            if site is None:
                return no_address()
            text = await _run(
                install_script, site, self.source_repo, self.install_ref, self.install_from_pypi
            )
            return PlainTextResponse(
                text, media_type="text/x-shellscript", headers={"cache-control": "no-cache"}
            )

        return [
            # Public: the instructions a coding agent reads to set a computer up.
            Route("/terminal/setup.md", setup_md, methods=["GET"]),
            Route("/terminal/install.sh", install_sh, methods=["GET"]),
            Route("/api/terminal/device", device, methods=["POST"]),
            Route("/api/terminal/token", token, methods=["POST"]),
            Route("/api/terminal/policy", policy, methods=["GET"]),
            Route("/api/terminal/audit", audit, methods=["POST"]),
            Route("/api/terminal/checkpoint", checkpoint, methods=["GET"]),
            Route(VAULT_LIST_PATH, vault, methods=["POST"]),
            Route(VAULT_READ_PATH, vault, methods=["POST"]),
            Route(REQUEST_PATH, permission, methods=["POST"]),
            Route(ANSWER_PATH, permission, methods=["POST"]),
            Route(SEALING_KEY_PATH, sealing_key, methods=["POST"]),
            Route(SEALING_KEYS_PATH, sealing_keys, methods=["POST"]),
            Route(HANDOFFS_PATH + "{action}", handoff, methods=["POST"]),
        ]

    def page_routes(self, kit: Kit) -> list[Route]:
        render = kit.render

        async def overview(request: Request) -> Response:
            email = _me()
            terminals = await _run(self.terminals.for_person, email)
            roles = await _run(self.roles.all, email)
            names = {r.id: r.name for r in roles}
            chains = await _run(self.activity.chains.summary, email)
            site = self.site(request)
            return render(
                request,
                "terminal.html",
                terminals=terminals,
                roles=roles,
                role_names=names,
                summary=present.role_summary,
                chains=chains,
                site_url=site,
                login_cmd=login_command(site),
                install_source=install_source(self.source_repo, self.install_ref),
                agents=AGENTS,
                install_cmds={a: install_command(site, a) for a, _ in AGENTS},
                unhooked=unhooked,
                agent_name=present.agent_name,
                outdated=lambda t: versions.older(t.version, __version__),
            )

        async def device_page(request: Request) -> Response:
            email = _me()
            code = normalize_user_code(request.query_params.get("code") or "")
            if code and not await _run(
                allow, self.store, "termlookup", email, LOOKUP_LIMIT, API_WINDOW
            ):
                kit.flash(request, "error", "Too many codes tried. Wait a few minutes.")
                code = ""
            found = await _run(self.terminals.pending, code) if code else None
            roles = await _run(self.roles.all, email)
            return render(
                request,
                "terminal_device.html",
                code=code,
                typed=request.query_params.get("code") or "",
                found=found[1] if found else None,
                roles=roles,
                summary=present.role_summary,
            )

        async def device_decide(request: Request, form: Any) -> Response:
            email = _me()
            code = str(form.get("code") or "")
            action = request.path_params["action"]
            if action not in ("approve", "deny"):
                return render(request, "error.html", 404, message="Page not found.")
            if not await _run(allow, self.store, "termapprove", email, APPROVE_LIMIT, API_WINDOW):
                kit.flash(request, "error", "Too many codes tried. Wait a few minutes.")
                return RedirectResponse("/device", status_code=303)
            if action == "deny":
                if await _run(self.terminals.deny, code):
                    kit.flash(request, "ok", "Login refused. The terminal was not connected.")
                else:
                    kit.flash(request, "error", "That code has expired or was already used.")
                return RedirectResponse("/terminal", status_code=303)
            try:
                terminal = await _run(
                    self.terminals.approve,
                    email,
                    code,
                    str(form.get("role_id") or ""),
                    str(form.get("name") or ""),
                )
            except ValueError as exc:
                kit.flash(request, "error", str(exc))
                return RedirectResponse("/terminal", status_code=303)
            if terminal is None:
                kit.flash(request, "error", "That code has expired. Run botrbac login again.")
                return RedirectResponse("/device", status_code=303)
            audit_owner("terminal_connected", terminal=terminal.id, role=terminal.role_id)
            kit.flash(request, "ok", f"Connected {terminal.name}. You can close this page.")
            return RedirectResponse("/terminal", status_code=303)

        async def terminal_act(request: Request, form: Any) -> Response:
            email = _me()
            tid = request.path_params["terminal_id"]
            action = request.path_params["action"]
            if action == "revoke":
                done = await _run(self.terminals.revoke, email, tid)
                message = "Terminal disconnected. Its agents can no longer use Bot RBAC tools."
            elif action == "rename":
                name = " ".join(str(form.get("name") or "").split())[:80]
                done = bool(name) and bool(await _run(self.terminals.update, email, tid, name=name))
                message = "Renamed."
            elif action == "role":
                role = await _run(self.roles.get, email, str(form.get("role_id") or ""))
                done = role is not None and bool(
                    await _run(self.terminals.update, email, tid, role_id=role.id)
                )
                message = "Role changed. The terminal picks it up the next time it checks in."
            else:
                done, message = False, ""
            if done:
                audit_owner(f"terminal_{action}", terminal=tid)
                kit.flash(request, "ok", message)
            else:
                kit.flash(request, "error", "That terminal could not be changed.")
            return RedirectResponse("/terminal", status_code=303)

        async def roles_page(request: Request) -> Response:
            email = _me()
            roles = await _run(self.roles.all, email)
            terminals = await _run(self.terminals.for_person, email)
            used: dict[str, int] = {}
            for t in terminals:
                used[t.role_id] = used.get(t.role_id, 0) + 1
            return render(
                request,
                "terminal_roles.html",
                roles=roles,
                summary=present.role_summary,
                used=used,
                has_terminals=bool(terminals),
            )

        async def role_edit(request: Request) -> Response:
            email = _me()
            role_id = request.path_params.get("role_id")
            role = None
            if role_id:
                role = await _run(self.roles.get, email, role_id)
                if role is None:
                    return render(request, "error.html", 404, message="Page not found.")
            # "To allow it" on Activity links here with ?add=cmd/curl (and ?from=<built-in>
            # for a new role starting from one): the form opens with it already added.
            add = []
            for value in request.query_params.getlist("add")[:10]:
                try:
                    add.append(validate_pattern(value))
                except ValueError:
                    continue
            base = role
            if role is None and request.query_params.get("from"):
                base = await _run(self.roles.get, email, request.query_params["from"])
            if not add or (role is not None and role.builtin):
                return await role_form(request, email, role)
            current = list(base.patterns) if base else []
            new = [p for p in add if p not in current]
            name = role.name if role else ""
            if base and not role:
                # Names are unique; a long list of programs makes a poor one.
                plus = f"{base.name}, plus {', '.join(new)}"
                name = plus if len(plus) <= 60 else f"{base.name} (custom)"
            typed = {
                "name": name[:60],
                "patterns": current + new,
                "offline_days": str(base.offline_days if base else DEFAULT_OFFLINE_DAYS),
                "field": "",
                # The computer the call was blocked on: ticked, so one Save also moves it.
                "terminals": request.query_params.getlist("terminal")[:20],
            }
            return await role_form(request, email, role, typed=typed, adding=new)

        async def role_form(
            request: Request,
            email: str,
            role: Any,
            error: str = "",
            typed: dict[str, Any] | None = None,
            adding: list[str] | None = None,
            tested: dict[str, Any] | None = None,
            test_days: int = backtest.DEFAULT_WINDOW,
        ) -> Response:
            """The role page. After a refused save it shows the error next to the field
            and keeps everything the person typed and ticked; after a test, the test's
            result above the form, with the form as it was."""
            seen = await _run(self.roles.seen_tools, email)
            terminals = await _run(self.terminals.for_person, email)
            if typed is not None:
                chosen = [str(p) for p in typed.get("patterns") or []]
                using = set(typed.get("terminals") or [])
            else:
                chosen = list(role.patterns) if role else []
                using = set()
            if role is not None:
                using |= {t.id for t in terminals if t.role_id == role.id}
            return render(
                request,
                "terminal_role.html",
                400 if error else 200,
                role=role,
                editor=present.role_editor(seen, chosen, [], BUILTIN[READ_ONLY].patterns),
                terminals=terminals,
                using=using,
                role_names={r.id: r.name for r in await _run(self.roles.all, email)},
                default_offline=DEFAULT_OFFLINE_DAYS,
                error=error,
                typed=typed,
                adding=adding or [],
                starters=TEMPLATES,
                tested=tested,
                test_days=test_days,
                test_windows=backtest.WINDOWS,
                max_listed=backtest.MAX_LISTED,
                when=epoch_iso,
            )

        def role_fields(form: Any) -> dict[str, Any]:
            """The role form as sent: shared by Save and Test."""
            role_id = str(form.get("role_id") or "") or None
            typed = str(form.get("patterns") or "")[:20_000].splitlines()
            ticked = [str(v) for v in form.getlist("tool")][:1000]
            programs = present.program_patterns(str(form.get("programs") or "")[:4000])
            browser = present.browser_patterns(form)
            try:
                days = int(str(form.get("offline_days") or DEFAULT_OFFLINE_DAYS))
            except ValueError:
                days = 0
            return {
                "role_id": role_id,
                "name": str(form.get("name") or ""),
                "patterns": ticked + programs + browser + typed,
                "programs": programs,
                "browser": browser,
                "terminals": [str(v) for v in form.getlist("terminal")][:50],
                "offline_days": days,
                "offline_days_typed": str(form.get("offline_days") or "")[:4],
            }

        async def role_test(request: Request, _form: Any) -> Response:
            """Test the role as it is on the page against past activity. Saves nothing."""
            email = _me()
            form = await request.form()
            fields = role_fields(form)
            role_id = fields["role_id"]
            existing = await _run(self.roles.get, email, role_id) if role_id else None
            if role_id and existing is None:
                kit.flash(request, "error", "That role no longer exists.")
                return RedirectResponse("/terminal/roles", status_code=303)
            try:
                window = int(str(form.get("test_days") or backtest.DEFAULT_WINDOW))
            except ValueError:
                window = backtest.DEFAULT_WINDOW
            if window not in backtest.WINDOWS:
                window = backtest.DEFAULT_WINDOW
            typed_form = {
                "name": fields["name"][:200],
                "patterns": fields["patterns"],
                "offline_days": fields["offline_days_typed"],
                "terminals": fields["terminals"],
                "field": "",
            }
            try:
                # Both boxes in one message, so a second save does not bring up the next one.
                problems = [
                    (part, text)
                    for part in ("programs", "browser")
                    if (text := present.box_problem(form, part))
                ]
                if problems:
                    raise RoleError(" ".join(text for _, text in problems), problems[0][0])
                try:
                    validate_patterns(fields["programs"])
                except ValueError as exc:
                    raise RoleError(str(exc), "programs") from None
                try:
                    validate_patterns(fields["browser"])
                except ValueError as exc:
                    raise RoleError(str(exc), "browser") from None
                try:
                    checked = validate_patterns(fields["patterns"])
                except ValueError as exc:
                    raise RoleError(str(exc), "patterns") from None
            except RoleError as exc:
                typed_form["field"] = exc.field
                return await role_form(
                    request, email, existing, f"Not tested. {exc}", typed_form, test_days=window
                )
            if not await _run(allow, self.store, "termbacktest", email, BACKTEST_LIMIT, API_WINDOW):
                kit.flash(request, "error", "Too many tests in a row. Wait a minute.")
                return await role_form(request, email, existing, typed=typed_form)
            result = await _run(self.backtest, email, checked, window, fields["terminals"])
            return await role_form(
                request,
                email,
                existing,
                typed=typed_form,
                tested=result.as_dict(),
                test_days=window,
            )

        async def role_save(request: Request, _form: Any) -> Response:
            email = _me()
            form = await request.form()
            fields = role_fields(form)
            role_id = fields["role_id"]
            programs = fields["programs"]
            wanted_on = fields["terminals"]
            days = fields["offline_days"]
            try:
                # Both boxes in one message, so a second save does not bring up the next one.
                problems = [
                    (part, text)
                    for part in ("programs", "browser")
                    if (text := present.box_problem(form, part))
                ]
                if problems:
                    raise RoleError(" ".join(text for _, text in problems), problems[0][0])
                try:
                    validate_patterns(programs)
                except ValueError as exc:
                    raise RoleError(str(exc), "programs") from None
                try:
                    validate_patterns(fields["browser"])
                except ValueError as exc:
                    raise RoleError(str(exc), "browser") from None
                role = await _run(
                    self.roles.save,
                    email,
                    role_id,
                    str(form.get("name") or ""),
                    fields["patterns"],
                    days,
                )
            except RoleError as exc:
                existing = await _run(self.roles.get, email, role_id) if role_id else None
                if role_id and existing is None:
                    kit.flash(request, "error", str(exc))
                    return RedirectResponse("/terminal/roles", status_code=303)
                typed_form = {
                    "name": str(form.get("name") or "")[:200],
                    "patterns": fields["patterns"],
                    "offline_days": fields["offline_days_typed"],
                    "terminals": wanted_on,
                    "field": exc.field or "form",
                }
                return await role_form(request, email, existing, str(exc), typed_form)
            audit_owner("terminal_role_saved", role=role.id)
            # Computers ticked on the page switch to this role now. Only the person's own
            # (update checks the owner); one already on the role is left as it is.
            moved: list[str] = []
            for tid in dict.fromkeys(wanted_on):
                terminal = await _run(self.terminals.owned, email, tid)
                if terminal is None or terminal.role_id == role.id:
                    continue
                if await _run(self.terminals.update, email, tid, role_id=role.id):
                    audit_owner("terminal_role", terminal=tid)
                    moved.append(terminal.name)
            message = f"Saved {role.name}."
            if moved:
                message += f" {_listed(moved)} now use{'s' if len(moved) == 1 else ''} it."
            else:
                in_use = any(
                    t.role_id == role.id for t in await _run(self.terminals.for_person, email)
                )
                if not in_use:
                    message += " No computer uses it yet: open it and tick one under “Use on”."
            kit.flash(request, "ok", message)
            return RedirectResponse("/terminal/roles", status_code=303)

        async def role_delete(request: Request, _form: Any) -> Response:
            role_id = request.path_params["role_id"]
            if await _run(self.roles.delete, _me(), role_id):
                audit_owner("terminal_role_deleted", role=role_id)
                kit.flash(
                    request,
                    "ok",
                    "Role deleted. Terminals that used it now have no tools until you give "
                    "them a role.",
                )
            else:
                kit.flash(request, "error", "That role cannot be deleted.")
            return RedirectResponse("/terminal/roles", status_code=303)

        def wanted(request: Request) -> Callable[[dict[str, Any]], bool]:
            q = request.query_params

            def keep(r: dict[str, Any]) -> bool:
                if q.get("terminal") and r.get("terminal_id") != q["terminal"]:
                    return False
                if q.get("agent") and r.get("agent") != q["agent"]:
                    return False
                if q.get("blocked") == "1" and r.get("decision") != "deny":
                    return False
                return all(r.get(k) == q[k] for k in LINK_FILTERS if q.get(k))

            return keep

        def filtered(request: Request, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            keep = wanted(request)
            return [r for r in rows if keep(r)]

        async def activity_page(request: Request) -> Response:
            email = _me()
            q = request.query_params
            after = str(q.get("after") or "")[:200] or None
            # One page at a time, read from the store with the filters applied, so the
            # page costs the same however many rows are kept.
            shown, cursor = await _run(
                self.activity.page,
                email,
                wanted(request),
                after=after,
                count=ACTIVITY_PAGE,
                blocked=q.get("blocked") == "1",
            )
            # A small sample of the newest rows: whether there is any activity at all,
            # and the agents to offer in the filter.
            sample = await _run(self.activity.recent, email, ACTIVITY_SAMPLE)
            terminals = await _run(self.terminals.for_person, email)
            agents = sorted({r["agent"] for r in [*sample, *shown] if r.get("agent")})
            recording = await _run(self.activity.records_commands, email)
            hook = await _run(self.webhook.get, email)
            opened = await _run(self.open_commands, shown)
            filters = [(k, v) for k, v in q.multi_items() if k not in ("after", "show")]
            return render(
                request,
                "terminal_activity.html",
                delegation=identity.chain_text,
                webhook=hook,
                can_webhook=self.webhook.ready,
                stories=present.stories(opened),
                fix_link=present.fix_link,
                roles_by_name={
                    **{old: BUILTIN[role_id] for old, role_id in FORMER_NAMES.items()},
                    **{r.name: r for r in await _run(self.roles.all, email)},
                },
                trouble=present.trouble,
                agent_name=present.agent_name,
                recording=recording,
                stopping_repeats=await _run(self.activity.stops_repeats, email),
                repeat_limit=REPEAT_LIMIT,
                can_record=self._command_key is not None,
                older_query=urlencode([*filters, ("after", cursor)]) if cursor else None,
                newest_query=urlencode(filters) if after else None,
                total=len(sample) + len(shown),
                terminals=terminals,
                agents=agents,
                q=request.query_params,
                export_query=urlencode(filters),
                link_filters=LINK_FILTERS,
                max_helper_depth=present.MAX_HELPER_DEPTH,
            )

        async def activity_export(request: Request) -> Response:
            # Everything kept (TERMINAL_ACTIVITY_DAYS), newest received first, read and
            # sent a chunk at a time: not just the rows the Activity page shows.
            keep = wanted(request)
            source = self.activity.everything(_me())
            fields = [
                "ts", "terminal", "terminal_id", "agent", "tool", "command",
                "command_error", "decision", "reason", "role", "session_id",
                "parent_session_id", "via", "event_id", "received", "seq", "chain",
                "row_hash", "signed", "subject", "actor", "grant", "policy_version",
                *PROVENANCE_FIELDS,
            ]  # fmt: skip
            fmt = request.query_params.get("format")
            if fmt == "otlp":
                # One OTLP/JSON document: read what is kept, then build it. Unlike CSV
                # and JSONL this holds every kept row in memory (at most
                # TERMINAL_ACTIVITY_MAX_ROWS), accepted for one owner-only download.
                site = self.site(request)

                def build() -> str:
                    rows = self.open_commands([r for r in source if keep(r)])
                    return json.dumps(otlp_export.otlp_logs(rows, site), separators=(",", ":"))

                return PlainTextResponse(
                    await _run(build),
                    media_type="application/json",
                    headers={
                        "content-disposition": 'attachment; filename="terminal-activity.otlp.json"',
                        "cache-control": "no-store",
                    },
                )
            jsonl = fmt == "jsonl"

            def lines() -> Any:
                if not jsonl:
                    out = io.StringIO()
                    csv.DictWriter(out, fieldnames=fields).writeheader()
                    yield out.getvalue()
                for r in source:
                    if not keep(r):
                        continue
                    (r,) = self.open_commands([r])
                    if jsonl:
                        yield json.dumps(r, separators=(",", ":")) + "\n"
                        continue
                    out = io.StringIO()
                    writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
                    # The delegation fields are objects: JSON in their cells.
                    r = {k: json.dumps(v) if isinstance(v, dict) else v for k, v in r.items()}
                    # A cell starting with = + - @ would run as a formula in a spreadsheet.
                    writer.writerow(
                        {k: ("'" + v if isinstance(v, str) and v and v[0] in "=+-@\t\r" else v)
                         for k, v in r.items()}
                    )  # fmt: skip
                    yield out.getvalue()

            kind, ext = ("application/x-ndjson", "jsonl") if jsonl else ("text/csv", "csv")
            return StreamingResponse(
                lines(),
                media_type=kind,
                headers={
                    "content-disposition": f'attachment; filename="terminal-activity.{ext}"',
                    "cache-control": "no-store",
                },
            )

        async def checkpoints_export(request: Request) -> Response:
            """Each terminal's latest signed checkpoint, and the key to check them with."""
            email = _me()
            terminals = await _run(self.terminals.for_person, email)
            chains = await _run(self.activity.chains.summary, email)
            out = []
            for t in terminals:
                body = await _run(self.checkpoint_for, email, t.id)
                state = chains.get(t.id) or {}
                out.append(
                    {
                        "terminal": t.name,
                        "terminal_id": t.id,
                        "checkpoint": body,
                        "chain": {
                            k: state.get(k) for k in ("start", "missing", "forks", "unchained")
                        },
                    }
                )
            text = json.dumps(
                {"policy_key": self.policy_key, "generated_at": time.time(), "terminals": out},
                indent=2,
            )
            return PlainTextResponse(
                text,
                media_type="application/json",
                headers={
                    "content-disposition": 'attachment; filename="terminal-checkpoints.json"',
                    "cache-control": "no-store",
                },
            )

        async def record_commands(request: Request, form: Any) -> Response:
            on = str(form.get("record") or "") == "1"
            if on and self._command_key is None:
                kit.flash(request, "error", "This site has no ENCRYPTION_KEY, so it cannot.")
                return RedirectResponse("/terminal/activity", status_code=303)
            await _run(self.activity.set_records_commands, _me(), on)
            audit_owner("terminal_record_commands", on="1" if on else "0")
            kit.flash(
                request,
                "ok",
                "Recording commands. Each computer starts the next time it checks in "
                "(within about a minute while online)."
                if on
                else "Commands are no longer recorded. Ones already recorded stay until "
                "they age out of the log.",
            )
            return RedirectResponse("/terminal/activity", status_code=303)

        async def stop_repeats(request: Request, form: Any) -> Response:
            on = str(form.get("stop") or "") == "1"
            await _run(self.activity.set_stops_repeats, _me(), on)
            audit_owner("terminal_stop_repeats", on="1" if on else "0")
            kit.flash(
                request,
                "ok",
                f"A call that failed {REPEAT_LIMIT} times in a row is now blocked until the "
                "agent changes it. Each computer starts the next time it checks in."
                if on
                else "Repeats are no longer stopped. Activity still counts them.",
            )
            return RedirectResponse("/terminal/activity", status_code=303)

        async def webhook_save(request: Request, form: Any) -> Response:
            email = _me()
            back = RedirectResponse("/terminal/activity#audit-webhook", status_code=303)
            if str(form.get("action") or "") == "remove":
                if await _run(self.webhook.clear, email):
                    audit_owner("terminal_webhook_removed")
                    kit.flash(request, "ok", "Audit webhook removed. Nothing more is sent.")
                return back
            url = str(form.get("url") or "").strip()
            include = str(form.get("include_commands") or "") == "1"
            rotate = str(form.get("rotate") or "") == "1"
            try:
                secret = await _run(self.webhook.save, email, url, include, rotate)
            except WebhookError as exc:
                kit.flash(request, "error", WEBHOOK_ERRORS.get(str(exc), WEBHOOK_ERRORS[""]))
                return back
            audit_owner("terminal_webhook_saved", commands="1" if include else "0")
            if secret is None:
                kit.flash(request, "ok", "Audit webhook saved. The secret is unchanged.")
                return back
            # Shown on this page only, once: it is stored encrypted and never shown again.
            page = render(
                request,
                "terminal_webhook_secret.html",
                url=url,
                secret=secret,
                include_commands=include,
            )
            page.headers["cache-control"] = "no-store"
            return page

        async def session_page(request: Request) -> Response:
            # A session whose start row is no longer among the newest rows still has a
            # (minimal) page, so it can be seen and revoked: `aged_out` is set.
            tree = await _run(
                self.activity.session, _me(), request.path_params["session_id"], stub=True
            )
            if tree is None:
                return render(request, "error.html", 404, message="Session not found.")
            opened = await _run(self.open_tree, tree)
            return render(
                request,
                "terminal_session.html",
                tree=opened,
                agent_name=present.agent_name,
                blocked_because=present.blocked_because,
                describe=present.action,
                tried=present.tried,
            )

        async def session_revoke(request: Request, _form: Any) -> Response:
            sid = request.path_params["session_id"]
            # Any well-formed id, even one whose rows aged out: revocations are this
            # person's own, so revoking an id affects only their terminals.
            if not await _run(self.activity.revoke_session, _me(), sid):
                return render(request, "error.html", 404, message="Session not found.")
            audit_owner("terminal_session_revoked", session=sid)
            kit.flash(
                request,
                "ok",
                "Session revoked. It and everything started under it are blocked the next "
                "time the terminal checks in (within about a minute while online).",
            )
            return RedirectResponse(f"/terminal/sessions/{sid}", status_code=303)

        own = kit.owner_only
        csrf = kit.csrf_protected
        return [
            *approval_routes(self, kit),
            Route("/terminal", own(overview), methods=["GET"]),
            Route("/device", own(device_page), methods=["GET"]),
            Route("/device/{action:str}", csrf(device_decide), methods=["POST"]),
            Route("/terminal/t/{terminal_id}/{action}", csrf(terminal_act), methods=["POST"]),
            Route("/terminal/roles", own(roles_page), methods=["GET"]),
            Route("/terminal/activity", own(activity_page), methods=["GET"]),
            Route("/terminal/activity/export", own(activity_export), methods=["GET"]),
            Route("/terminal/activity/checkpoints", own(checkpoints_export), methods=["GET"]),
            Route("/terminal/activity/record", csrf(record_commands), methods=["POST"]),
            Route("/terminal/activity/repeats", csrf(stop_repeats), methods=["POST"]),
            Route("/terminal/activity/webhook", csrf(webhook_save), methods=["POST"]),
            Route("/terminal/sessions/{session_id}", own(session_page), methods=["GET"]),
            Route("/terminal/sessions/{session_id}/revoke", csrf(session_revoke), methods=["POST"]),
            Route("/terminal/roles/new", own(role_edit), methods=["GET"]),
            Route("/terminal/roles/save", csrf(role_save), methods=["POST"]),
            Route("/terminal/roles/test", csrf(role_test), methods=["POST"]),
            Route("/terminal/roles/{role_id}", own(role_edit), methods=["GET"]),
            Route("/terminal/roles/{role_id}/delete", csrf(role_delete), methods=["POST"]),
        ]


__all__ = ["BUILTIN", "Kit", "TerminalFeature"]
