import asyncio
import copy
import functools
import gc
import hashlib
import inspect
import secrets
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from mcp.server.mcpserver.tools import base as _tool_base
from mcp.server.mcpserver.utilities.func_metadata import (
    ArgModelBase,
    FuncMetadata,
    UntitledJsonSchema,
)

from botrbac_server import auth as _auth
from botrbac_server import ratelimit as _ratelimit
from botrbac_server.access import AccessRequests, AccessService
from botrbac_server.config import Settings
from botrbac_server.drive_client import FOLDER_MIME, SHORTCUT_MIME
from botrbac_server.scope import ScopeGuard
from botrbac_server.server import build_app
from botrbac_server.service import DOC_MIME, SHEET_MIME, DriveService
from botrbac_server.store import MemoryStore, PrefixedStore
from botrbac_server.tool_families import DRIVE, FAMILIES
from botrbac_server.tool_listing import ToolListing
from tests import watch
from tests.fake_drive import FakeDrive
from tests.watch import nothing_beside_the_test_went_wrong  # noqa: F401 - on for every test

# Tests look into a built app (`app.state.dashboard...`) from outside any request, as its
# admin. Inside a request the app still raises when nobody said whose data it is after.
_auth.unset_actor_outside_requests = True
# What must hold in every test (tests/watch.py). A test it fails says what it noticed.
watch.install()


def _remember_tool_schemas() -> None:
    """Work out each tool's argument model and JSON schemas once per test process.

    Most of `build_app` is the MCP SDK turning some 66 tool signatures into pydantic models
    and schemas, and over a thousand tests build an app. The result depends only on what is
    compared here: the name, the options and the whole signature, written out with every
    setting of every field, so a tool that differs in any of them gets its own. Schemas are
    handed out as copies: a test that changes one changes only its own app. The tools
    themselves, their role checks and their registration are made anew for every app, as in
    production.
    """
    make = _tool_base.func_metadata
    made: dict[tuple[Any, ...], FuncMetadata] = {}

    def func_metadata(
        func: Callable[..., Any],
        skip_names: Sequence[str] = (),
        structured_output: bool | None = None,
    ) -> FuncMetadata:
        signature = str(inspect.signature(func, eval_str=True))
        key = (func.__name__, signature, tuple(skip_names), structured_output)
        if key not in made:
            made[key] = make(func, skip_names=skip_names, structured_output=structured_output)
        meta = made[key]
        return meta.model_copy(update={"output_schema": copy.deepcopy(meta.output_schema)})

    func_metadata.__wrapped__ = make  # the SDK's own, for tests/test_remembered_schemas.py
    _tool_base.func_metadata = func_metadata

    write_schema = ArgModelBase.model_json_schema.__func__
    written: dict[type[ArgModelBase], dict[str, Any]] = {}

    def model_json_schema(cls: type[ArgModelBase], by_alias: bool = True, **options: Any) -> Any:
        if not by_alias or options != {"schema_generator": UntitledJsonSchema}:
            return write_schema(cls, by_alias=by_alias, **options)
        if cls not in written:
            written[cls] = write_schema(cls, by_alias=True, **options)
        return copy.deepcopy(written[cls])

    ArgModelBase.model_json_schema = classmethod(model_json_schema)


_remember_tool_schemas()

ROOT = "root-folder-0001"
BASE_URL = "https://drive-test.example.com"
OWNER_EMAIL = "owner@example.com"
BOT_EMAIL = "bot@example.com"
# Generated per test run so nothing in the repo looks like a real credential.
SESSION_SECRET = secrets.token_urlsafe(48)
ENCRYPTION_KEY = Fernet.generate_key().decode()
TOKENS = {role: secrets.token_urlsafe(32) for role in ("viewer", "editor", "admin")}
CLIENT_ID = "placeholder-client-id"
CLIENT_SECRET = f"placeholder-{secrets.token_hex(8)}"
REFRESH_TOKEN = f"placeholder-{secrets.token_hex(8)}"


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


API_TOKENS = ",".join(f"{role}-tok:{role}:{sha(tok)}" for role, tok in TOKENS.items())


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


MODES = ("same_account",)


def build_tree(mode: str | None = None) -> FakeDrive:
    """The phase-1 tree. With `mode`, every file belongs to the owner and the result is
    that owner's view: the tools can see the whole Drive, and the allowlist is the limit."""
    d = FakeDrive()
    d.add(ROOT, "Shared With Grok", FOLDER_MIME, ["bot-my-drive-root"])
    d.add("bot-my-drive-root", "My Drive", FOLDER_MIME, [])
    d.add("sub-a", "Projects", FOLDER_MIME, [ROOT])
    d.add("sub-a-deep", "Deep", FOLDER_MIME, ["sub-a"])
    d.add("doc-deep", "Deep plan", DOC_MIME, ["sub-a-deep"], b"the deep secret plan")
    d.add("notes-txt", "notes.txt", "text/plain", ["sub-a"], b"plan notes inside")
    d.add("sheet-1", "Budget", SHEET_MIME, [ROOT], b"a,b\n1,2\n")
    d.add("image-png", "photo.png", "image/png", [ROOT], b"\x89PNG\r\n\x1a\n\x00\x00")
    d.add("trashed-txt", "old plan.txt", "text/plain", [ROOT], b"plan trashed", trashed=True)
    d.add("shortcut-1", "link to outside", SHORTCUT_MIME, [ROOT], shortcut_target="outside-file")
    d.add("outside-folder", "Private", FOLDER_MIME, ["bot-my-drive-root"])
    d.add("outside-file", "plan outside.txt", "text/plain", ["outside-folder"], b"outside plan")
    d.add("multi-parent", "plan both.txt", "text/plain", ["outside-folder", "sub-a"], b"plan x")
    d.add("cycle-a", "Cycle A", FOLDER_MIME, ["cycle-b"])
    d.add("cycle-b", "Cycle B", FOLDER_MIME, ["cycle-a"])
    d.add("cycle-file", "plan cycle.txt", "text/plain", ["cycle-a"], b"cycle plan")
    d.add("orphan-file", "plan orphan.txt", "text/plain", [], b"orphan plan")
    d.add("dangling-file", "plan dangling.txt", "text/plain", ["missing-parent"], b"dangling")
    if mode is None:
        return d
    for f in d.files.values():
        f.owner = OWNER_EMAIL
    d.default_owner = OWNER_EMAIL
    return d.as_user(OWNER_EMAIL)


def make_settings(**overrides) -> Settings:
    values = {
        "root_folder_id": ROOT,
        "api_tokens": API_TOKENS,
        "google_oauth_client_id": CLIENT_ID,
        "google_oauth_client_secret": CLIENT_SECRET,
        "google_oauth_refresh_token": REFRESH_TOKEN,
        "scope_cache_ttl": 60,
        "max_bytes": 4096,
        "max_chars": 2000,
        "owner_email": OWNER_EMAIL,
        "app_base_url": BASE_URL,
        "session_secret": SESSION_SECRET,
        "encryption_key": ENCRYPTION_KEY,
        "oauth_test_callback": True,
    }
    values.update(overrides)
    return Settings(**values)


def offered(tools: list[dict[str, Any]]) -> set[str]:
    """The tools a tools/list result offers: those it names, and those it offers as a
    `service` of the Drive tool that does the same job (tool_families.py)."""
    names = {tool["name"] for tool in tools}
    for tool in tools:
        service = tool["inputSchema"].get("properties", {}).get("service", {})
        for value in service.get("enum", []) if tool["name"] in FAMILIES else []:
            if value != DRIVE:
                names.add(FAMILIES[tool["name"]][value].tool)
    return names


@pytest.fixture(autouse=True)
def _a_whole_rate_limit_window(monkeypatch) -> None:
    """Start every rate-limit window when the test starts.

    Limits count per minute (or hour) of the clock. A test whose requests ran as one minute
    turned into the next got a second allowance and failed."""
    late = time.time() % 86400

    def clock() -> float:
        return time.time() - late

    monkeypatch.setattr(_ratelimit, "time", SimpleNamespace(time=clock))
    monkeypatch.setitem(_ratelimit.AccountLimiter.__init__.__kwdefaults__, "clock", clock)


@pytest.fixture
def everything_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """tools/list as for a person who has set up every feature: for tests about what an
    access level, a role or a switch lists (what is set up: test_tool_surface.py)."""
    monkeypatch.setattr(ToolListing, "missing", lambda self, principal, registered: frozenset())


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(params=MODES)
def mode(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def drive(mode: str) -> FakeDrive:
    return build_tree(mode)


@pytest.fixture
def settings(mode: str) -> Settings:
    return make_settings()


@pytest.fixture
def guard(drive: FakeDrive, clock: FakeClock) -> ScopeGuard:
    return ScopeGuard(drive, ROOT, ttl=60, clock=clock)


@pytest.fixture
def service(drive: FakeDrive, guard: ScopeGuard, settings: Settings) -> DriveService:
    return DriveService(drive, guard, settings)


@pytest.fixture
def requests_store() -> AccessRequests:
    return AccessRequests(PrefixedStore(MemoryStore()))


@pytest.fixture
def access(requests_store: AccessRequests, guard: ScopeGuard, service: DriveService):
    return AccessService(requests_store, BASE_URL, guard, service.peek_name)


@pytest.fixture
def app(drive: FakeDrive, settings: Settings, clock: FakeClock):
    return build_app(
        settings,
        drive,
        guard_factory=lambda d, s, allow: ScopeGuard(
            d,
            s.root_folder_id,
            ttl=s.scope_cache_ttl,
            allowlist=allow,
            clock=clock,
            admin_email=s.owner_email,
        ),
        store=MemoryStore(),
    )


# ---- phase 2: one Drive seen by the owner and by the bot -------------------

EVE = "eve@example.com"


class FakeOAuth:
    """Google OAuth stand-in: the code says which account signed in."""

    def __init__(self) -> None:
        self.revoked: list[str] = []
        self.hints: list[str | None] = []
        # (scopes, offline) for each consent URL, in order: step 1 then step 2.
        self.requested: list[tuple[tuple[str, ...], bool]] = []
        self.accounts = {
            "owner-code": (OWNER_EMAIL, True),
            "bot-code": (BOT_EMAIL, True),
            "eve-code": (EVE, True),
            "unverified-owner-code": (OWNER_EMAIL, False),
        }
        self.scopes = frozenset({"openid", "email", "https://www.googleapis.com/auth/drive.file"})
        self.subs: dict[str, str | None] = {}

    def authorization_url(
        self,
        state: str,
        login_hint: str | None = None,
        scopes: tuple[str, ...] = ("openid", "email"),
        offline: bool = False,
    ) -> str:
        self.hints.append(login_hint)
        self.requested.append((tuple(scopes), offline))
        return f"https://accounts.google.com/o/oauth2/v2/auth?state={state}"

    def picker_url(self, state: str, login_hint: str | None = None) -> str:
        self.hints.append(login_hint)
        self.requested.append((("https://www.googleapis.com/auth/drive.file",), False))
        return f"https://accounts.google.com/o/oauth2/v2/auth?trigger_onepick=true&state={state}"

    def drive_account(self, access_token: str) -> str | None:
        if getattr(self, "drive_account_unknown", False):
            return None
        return self.accounts[access_token.removeprefix("at:")][0]

    def exchange_code(self, code: str):
        from botrbac_server.oauth import OAuthError, OAuthTokens

        if code not in self.accounts:
            raise OAuthError("Google rejected the sign-in code")
        email = self.accounts[code][0]
        # Like Google: you get what was asked for and allowed, and a refresh token
        # only from an offline (connect) request.
        asked, offline = self.requested[-1] if self.requested else ((), True)
        return OAuthTokens(
            access_token=f"at:{code}",
            refresh_token=f"rt-{email}" if offline else None,
            scopes=self.scopes & frozenset(asked) if asked else self.scopes,
        )

    def userinfo(self, access_token: str) -> dict:
        code = access_token.removeprefix("at:")
        email, verified = self.accounts[code]
        # Google's account id: one per account, whatever address it uses. A test sets
        # `subs[code]` for an account that is not the one its address first belonged to,
        # or to None for an answer with no id.
        sub = self.subs.get(code, "sub-" + hashlib.sha256(email.lower().encode()).hexdigest()[:20])
        info = {"email": email, "email_verified": verified}
        if sub is not None:
            info["sub"] = sub
        return info

    def revoke(self, token: str) -> bool:
        self.revoked.append(token)
        return not getattr(self, "revoke_fails", False)


def build_world() -> FakeDrive:
    """The owner's My Drive. Nothing is shared with the bot yet, except one stray file a
    third party shared with it (which must still be refused: it is not on the allowlist)."""
    w = FakeDrive()
    w.roots[OWNER_EMAIL] = "owner-root"
    w.roots[BOT_EMAIL] = "bot-root"
    o = {"owner": OWNER_EMAIL}
    w.add("owner-root", "My Drive", FOLDER_MIME, [], **o)
    w.add("bot-root", "My Drive", FOLDER_MIME, [], owner=BOT_EMAIL)
    w.add("proj", "Projects", FOLDER_MIME, ["owner-root"], **o)
    w.add("proj-sub", "Sub", FOLDER_MIME, ["proj"], **o)
    w.add("proj-deep-doc", "Deep roadmap", DOC_MIME, ["proj-sub"], b"roadmap secret", **o)
    w.add("proj-notes", "notes.txt", "text/plain", ["proj"], b"project notes alpha", **o)
    w.add(
        "proj-shortcut",
        "link to payroll",
        SHORTCUT_MIME,
        ["proj"],
        shortcut_target="priv-secret",
        **o,
    )
    w.add("priv", "Private", FOLDER_MIME, ["owner-root"], **o)
    w.add("priv-secret", "payroll.txt", "text/plain", ["priv"], b"TOP SECRET payroll", **o)
    w.add("priv-other", "other.txt", "text/plain", ["priv"], b"other private", **o)
    w.add("loose-doc", "Loose memo", DOC_MIME, ["owner-root"], b"memo beta", **o)
    w.add("loose-two", "Second memo", DOC_MIME, ["owner-root"], b"memo gamma", **o)
    w.add("eve-root", "My Drive", FOLDER_MIME, [], owner=EVE)
    w.add(
        "stray-shared", "secret from eve.txt", "text/plain", ["eve-root"], b"eve secret", owner=EVE
    )
    w.share("stray-shared", BOT_EMAIL, "reader")
    return w


@pytest.fixture
def world() -> FakeDrive:
    return build_world()


@pytest.fixture
def oauth() -> FakeOAuth:
    return FakeOAuth()


class OffLoopStore(MemoryStore):
    """A MemoryStore that writes down each call made on the event loop. In production a call
    is a network round trip, and one made there holds up every other request the instance
    is serving. A page or an endpoint makes it in a thread (`blocking`)."""

    def __init__(self) -> None:
        super().__init__()
        self.on_loop: list[str] = []


def _watched(name: str, call: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(call)
    def watched(self: OffLoopStore, *args: Any, **kwargs: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return call(self, *args, **kwargs)
        callers = [f for f in traceback.extract_stack() if "/botrbac_server/" in f.filename]
        by = next((f for f in reversed(callers) if "/store/" not in f.filename), None)
        self.on_loop.append(f"{name} in {by.filename}:{by.lineno}" if by else name)
        return call(self, *args, **kwargs)

    return watched


for _name, _call in inspect.getmembers(MemoryStore, inspect.isfunction):
    if not _name.startswith("_"):
        setattr(OffLoopStore, _name, _watched(_name, _call))


@pytest.fixture
def memstore() -> Iterator[MemoryStore]:
    store = OffLoopStore()
    yield store
    assert store.on_loop == [], "store calls on the event loop: wrap them in blocking()"


@pytest.fixture
def p2_settings() -> Settings:
    return make_settings(root_folder_id=None, allowlist_cache_ttl=0)


# A deployment with records saved before signing existed, run with
# REQUIRE_SIGNED_RECORDS=0 until /admin has signed them. Apply to a test that uses p2_app.
before_signing = pytest.mark.parametrize(
    "p2_settings",
    [make_settings(root_folder_id=None, allowlist_cache_ttl=0, require_signed_records=False)],
    ids=["unsigned-accepted"],
)


@pytest.fixture
def p2_app(world: FakeDrive, p2_settings: Settings, memstore: MemoryStore, oauth: FakeOAuth):
    owner_tokens: list[str] = []

    def owner_factory(token: str) -> FakeDrive:
        owner_tokens.append(token)
        return world.as_user(OWNER_EMAIL)

    app = build_app(
        p2_settings,
        world.as_user(OWNER_EMAIL),
        store=memstore,
        owner_drive_factory=owner_factory,
        oauth=oauth,
    )
    app.state.owner_tokens = owner_tokens
    return app


def unsealed(stored):
    """What a signed record says, for tests that look straight at the store. Records that
    decide access are stored as `s1.<signature>.<value>` (store.SignedStore)."""
    if isinstance(stored, dict):
        return {key: unsealed(value) for key, value in stored.items()}
    if isinstance(stored, str) and stored.startswith("s1."):
        return stored.split(".", 2)[2]
    return stored


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Wall-clock tests measure elapsed time and fail when parallel workers share the CPU.

    Under pytest-xdist they are skipped, with the command that runs them on their own.
    """
    # Collection runs on each worker, where numprocesses is not set: workerinput marks one.
    parallel = getattr(config.option, "numprocesses", None) or hasattr(config, "workerinput")
    if not parallel:
        return
    skip = pytest.mark.skip(reason="wall_clock: run serially with `uv run pytest -q -m wall_clock`")
    for item in items:
        if "wall_clock" in item.keywords:
            item.add_marker(skip)


def pytest_collection_finish() -> None:
    """Leave what collecting made (every module and test, for the whole run) out of garbage
    collection. Going over it again and again took about 9% of the suite's CPU time."""
    gc.collect()
    gc.freeze()
