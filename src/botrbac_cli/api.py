"""The website's /api/terminal endpoints, with token refresh."""

import contextlib
import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx

from . import __version__, identity, state, versions

# What `botrbac login` connects to without --server or BOTRBAC_SERVER.
DEFAULT_SERVER = "https://botrbac.com"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
TIMEOUT = 10.0


class NotLoggedIn(Exception):
    pass


class KeyChanged(NotLoggedIn):
    """The server signs roles with a key other than the one this computer pinned. Taking
    it would let whoever runs that server set this computer's role, so only a person at
    the keyboard can accept it (`botrbac login --new-key`)."""

    def __init__(self, server: str):
        super().__init__(
            f"{server} signs roles with a different key than the one this computer trusts, "
            "so its login was not saved. If you meant to switch servers or the website "
            "changed its key, run botrbac login --new-key yourself, in a terminal "
            "(not through an agent)."
        )
        self.server = server


def pinned_keys() -> set[str]:
    """Every policy key this computer keeps (policy.pinned_keys reads the same files)."""
    found = []
    for name in ("credentials.json", "state.json", identity.KEY_FILE):
        data = state.read_json(name, {})
        found.append(data.get("policy_key") if isinstance(data, dict) else None)
    return {k for k in found if isinstance(k, str) and k}


class ApiError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code


class Api:
    """`client` is injectable so tests can talk to the app in-process."""

    def __init__(self, server: str | None = None, client: httpx.Client | None = None):
        self.server = (server or str(_creds().get("server") or "")).rstrip("/")
        self.client = client or httpx.Client(timeout=TIMEOUT)

    # ---- login -------------------------------------------------------------------

    def start_login(self, hostname: str, os_name: str) -> dict[str, Any]:
        # A fresh key for this login: its public half goes with the token exchange.
        identity.new_pending()
        r = self.client.post(
            f"{self.server}/api/terminal/device",
            json={"hostname": hostname, "os": os_name, "version": __version__},
        )
        if r.status_code != 200:
            raise ApiError(r.status_code, _code(r))
        return r.json()

    def poll_login(
        self, device_code: str, confirm_new_key: Callable[[str], bool] | None = None
    ) -> dict[str, Any] | str:
        """Tokens, or the RFC 8628 error code to act on. A server whose policy key differs
        from the pinned one raises KeyChanged, and nothing is saved, unless
        `confirm_new_key(key)` (a person asked at the keyboard) says yes."""
        data = {"grant_type": DEVICE_GRANT, "device_code": device_code}
        public = identity.pending_public()
        if public:
            data["public_key"] = public
        r = self.client.post(f"{self.server}/api/terminal/token", data=data)
        if r.status_code == 200:
            issued = r.json()
            allow = False
            if self._key_changes(issued):
                if confirm_new_key is None or not confirm_new_key(str(issued["policy_key"])):
                    raise KeyChanged(self.server)
                allow = True
            identity.promote_pending()
            self._save(issued, allow_new_key=allow)
            return issued
        return _code(r)

    @staticmethod
    def _key_changes(issued: dict[str, Any]) -> bool:
        new = issued.get("policy_key")
        pinned = pinned_keys()
        return bool(new and pinned and pinned != {new})

    def _save(self, issued: dict[str, Any], allow_new_key: bool = False) -> None:
        # Never swap the pinned key silently: an agent could otherwise log in to a server
        # it runs (or answer a refresh from one) and sign itself any role.
        if self._key_changes(issued) and not allow_new_key:
            raise KeyChanged(self.server)
        key = issued.get("policy_key") or _creds().get("policy_key")
        state.write_json(
            "credentials.json",
            {
                "server": self.server,
                "access_token": issued["access_token"],
                "refresh_token": issued["refresh_token"],
                "expires_at": time.time() + int(issued.get("expires_in") or 3600) - 60,
                "terminal_id": issued.get("terminal_id"),
                # Pinned at login: later policies must be signed with its private half.
                "policy_key": key,
            },
            private=True,
        )
        identity.remember_policy_key(key)
        _forget_disconnected()

    # ---- authenticated calls -----------------------------------------------------

    def _token(self, force_refresh: bool = False) -> str:
        creds = _creds()
        if not creds.get("refresh_token"):
            raise NotLoggedIn("Not logged in. Run: botrbac login")
        if not force_refresh and time.time() < float(creds.get("expires_at") or 0):
            return str(creds["access_token"])
        # Several gateways (one per agent) share these credentials, and each refresh
        # token works once. Refresh one at a time, and use what another process got.
        with _refresh_lock():
            latest = _creds()
            if latest.get("refresh_token") != creds.get("refresh_token") and time.time() < float(
                latest.get("expires_at") or 0
            ):
                return str(latest["access_token"])
            data = {"grant_type": "refresh_token", "refresh_token": latest["refresh_token"]}
            public = _public_key()
            if public:
                # Registered only if the terminal has no key yet (logged in before keys).
                data["public_key"] = public
            r = self.client.post(f"{self.server}/api/terminal/token", data=data)
            if r.status_code != 200:
                if _code(r) == "invalid_grant":
                    again = _creds()
                    if again.get("refresh_token") != latest.get("refresh_token"):
                        return str(again["access_token"])
                    _note_disconnected()
                    raise NotLoggedIn(DISCONNECTED_TEXT)
                raise ApiError(r.status_code, _code(r))
            # The server this computer logged in to may rotate its key (ENCRYPTION_KEY
            # changed); any other server may not.
            same = self.server == str(latest.get("server") or "").rstrip("/")
            self._save(r.json(), allow_new_key=same)
            return str(r.json()["access_token"])

    def _call(
        self,
        method: str,
        path: str,
        sign: bytes | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """`sign`: the exact body to send, signed with this terminal's key."""
        for attempt in (0, 1):
            headers = {
                "Authorization": f"Bearer {self._token(force_refresh=attempt == 1)}",
                versions.HEADER: __version__,
            }
            if sign is not None:
                headers["Content-Type"] = "application/json"
                headers.update(identity.sign_request(method, path, sign))
                kwargs["content"] = sign
            r = self.client.request(method, f"{self.server}{path}", headers=headers, **kwargs)
            if r.status_code == 401 and _code(r) in identity.SIGNATURE_ERRORS:
                # The token is fine; a new one would not help.
                raise ApiError(401, _code(r))
            if r.status_code == 401 and attempt == 0:
                continue
            if r.status_code != 200:
                raise ApiError(r.status_code, _code(r))
            return r.json()
        raise ApiError(401, "invalid_token")

    def policy(self) -> dict[str, Any]:
        return self._call("GET", "/api/terminal/policy")

    def send_audit(self, body: dict[str, Any]) -> dict[str, Any]:
        content = json.dumps(body, separators=(",", ":")).encode()
        return self._call("POST", identity.AUDIT_PATH, sign=content)

    def vault_list(self, agent: str = "") -> dict[str, Any]:
        """Names and descriptions of the Vault items this computer may read. No values."""
        content = json.dumps({"agent": agent}, separators=(",", ":")).encode()
        return self._call("POST", identity.VAULT_LIST_PATH, sign=content)

    def vault_read(self, item_id: str, reason: str, agent: str = "") -> dict[str, Any]:
        """One item's value, or {"error", "message"} when it is refused."""
        body = {"item_id": item_id, "reason": reason, "agent": agent}
        content = json.dumps(body, separators=(",", ":")).encode()
        return self._call("POST", identity.VAULT_READ_PATH, sign=content)

    def checkpoint(self) -> dict[str, Any]:
        """The website's signed checkpoint of this terminal's chain (chain.py)."""
        return self._call("GET", "/api/terminal/checkpoint")


def _public_key() -> str | None:
    try:
        return str(identity.ensure()["public_key"])
    except OSError:
        return None


def _creds() -> dict[str, Any]:
    creds = state.read_json("credentials.json", {})
    return creds if isinstance(creds, dict) else {}


DISCONNECTED = "disconnected"  # in state.json: the website refused this login's tokens
DISCONNECTED_TEXT = "This terminal was disconnected on the website. Run: botrbac login"


def _note_disconnected() -> None:
    """Remember that the website ended this login, so `status` and `doctor` say so even
    while the role saved here still applies offline. A new login clears it."""
    if state.problem("state.json"):
        return
    data = state.read_json("state.json", {}) or {}
    data[DISCONNECTED] = {"at": time.time(), "terminal_id": _creds().get("terminal_id")}
    with contextlib.suppress(OSError):
        state.write_json("state.json", data)


def _forget_disconnected() -> None:
    data = state.read_json("state.json", {})
    if isinstance(data, dict) and DISCONNECTED in data:
        data.pop(DISCONNECTED)
        state.write_json("state.json", data)


def disconnected() -> bool:
    """Whether the website refused this login's tokens: the terminal was disconnected
    there (or its login ended), and only `botrbac login` brings it back."""
    data = state.read_json("state.json", {})
    mark = data.get(DISCONNECTED) if isinstance(data, dict) else None
    creds = _creds()
    return (
        isinstance(mark, dict)
        and bool(creds)
        and mark.get("terminal_id") == creds.get("terminal_id")
    )


@contextlib.contextmanager
def _refresh_lock() -> Iterator[None]:
    """An exclusive lock across processes (POSIX); without fcntl, no lock."""
    with open(state.home() / ".refresh.lock", "a") as handle:
        try:
            import fcntl
        except ImportError:  # Windows
            yield
            return
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _code(r: httpx.Response) -> str:
    try:
        return str(r.json().get("error") or r.status_code)
    except ValueError:
        return str(r.status_code)
