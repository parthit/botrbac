"""The website's /api/terminal endpoints, with token refresh."""

import contextlib
import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from . import __version__, identity, state, versions

# What `botrbac login` connects to without --server or BOTRBAC_SERVER.
DEFAULT_SERVER = "https://botrbac.com"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
TIMEOUT = 10.0
# A full batch of activity (queue.SEND_BATCH) can take the website longer to store. Given
# up on too early, it would only be sent again.
UPLOAD_TIMEOUT = httpx.Timeout(TIMEOUT, read=30.0)
NOT_LOGGED_IN = "Not logged in. Run: botrbac login"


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


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(f"{status} {code}")
        self.status = status
        self.code = code
        # The website's own words for a person, where it sent some.
        self.message = message


class NotTheWebsite(ApiError):
    """Something answered, but not a Bot RBAC website: a wrong address, or the sign-in
    page a hotel's or office's network puts in the way."""

    def __init__(self, server: str):
        super().__init__(200, "not_a_bot_rbac_website")
        self.args = (
            f"{server} answered, but not as a Bot RBAC website. Check the address, and "
            "whether this network wants you to sign in first (open any page in a browser).",
        )


class Api:
    """`client` is injectable so tests can talk to the app in-process."""

    def __init__(self, server: str | None = None, client: httpx.Client | None = None):
        self.server = (server or str(_creds().get("server") or "")).rstrip("/")
        self.client = client or httpx.Client(timeout=TIMEOUT)

    def _answer(self, r: httpx.Response, *needs: str) -> dict[str, Any]:
        """What a 200 answer says. Raises NotTheWebsite when it is no JSON object, or lacks
        one of the fields the website always sends."""
        data = _object(r)
        if data is None or any(not data.get(field) for field in needs):
            raise NotTheWebsite(self.server)
        return data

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
        return self._answer(r, "device_code", "user_code", "verification_uri_complete")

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
            issued = self._answer(r, "access_token", "refresh_token")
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
        pinned = identity.pinned_keys()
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
        )
        identity.remember_policy_key(key)
        _forget_disconnected()

    # ---- authenticated calls -----------------------------------------------------

    def _token(self, force_refresh: bool = False) -> str:
        creds = _creds()
        if not creds.get("refresh_token"):
            raise NotLoggedIn(NOT_LOGGED_IN)
        if not force_refresh and time.time() < float(creds.get("expires_at") or 0):
            return str(creds["access_token"])
        # Several gateways (one per agent) share these credentials, and each refresh
        # token works once. Refresh one at a time, and use what another process got.
        with state.file_lock(".refresh.lock"):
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
            issued = self._answer(r, "access_token", "refresh_token")
            self._save(issued, allow_new_key=same)
            return str(issued["access_token"])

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
                said = (_object(r) or {}).get("message")
                raise ApiError(r.status_code, _code(r), said if isinstance(said, str) else "")
            return self._answer(r)
        raise ApiError(401, "invalid_token")

    def policy(self) -> dict[str, Any]:
        return self._call("GET", "/api/terminal/policy")

    def send_audit(self, body: dict[str, Any]) -> dict[str, Any]:
        content = json.dumps(body, separators=(",", ":")).encode()
        return self._call("POST", identity.AUDIT_PATH, sign=content, timeout=UPLOAD_TIMEOUT)

    def vault_list(self, agent: str = "") -> dict[str, Any]:
        """Names and descriptions of the Vault items this computer may read. No values."""
        content = json.dumps({"agent": agent}, separators=(",", ":")).encode()
        return self._call("POST", identity.VAULT_LIST_PATH, sign=content)

    def vault_read(self, item_id: str, reason: str, agent: str = "") -> dict[str, Any]:
        """One item's value, or {"error", "message"} when it is refused."""
        body = {"item_id": item_id, "reason": reason, "agent": agent}
        content = json.dumps(body, separators=(",", ":")).encode()
        return self._call("POST", identity.VAULT_READ_PATH, sign=content)

    def request_permission(self, body: dict[str, Any]) -> dict[str, Any]:
        """Tell the website about a blocked call the person is asked about, or look up how
        far it got: sent again with the same id it is the same request."""
        content = json.dumps(body, separators=(",", ":")).encode()
        return self._call("POST", identity.REQUEST_PATH, sign=content)

    def answer_permission(self, request_id: str, answer: str) -> dict[str, Any]:
        """What the person chose in the terminal: `once`, `role` or `no`."""
        body = {"id": request_id, "answer": answer}
        content = json.dumps(body, separators=(",", ":")).encode()
        return self._call("POST", identity.ANSWER_PATH, sign=content)

    def share_sealing_key(self) -> bool:
        """Give the website the public half of the key others seal handoffs to, once for each
        login, in a request signed by this computer. True when the website has it. Raises
        ApiError `sealing_key_taken` when it holds another one for this computer."""
        terminal_id = str(_creds().get("terminal_id") or "")
        if not terminal_id:
            return False
        public = identity.public_text(identity.sealing_key())
        if identity.sealing_registered(terminal_id):
            return True
        body = json.dumps({"key": public}, separators=(",", ":")).encode()
        self._call("POST", identity.SEALING_KEY_PATH, sign=body)
        identity.note_sealing_registered(terminal_id)
        return True

    def sealing_keys(self, terminal_id: str = "") -> list[dict[str, Any]]:
        """The public keys of the person's own computers, or of the one computer named."""
        body = json.dumps({"terminal_id": terminal_id}, separators=(",", ":")).encode()
        found = self._call("POST", identity.SEALING_KEYS_PATH, sign=body).get("computers")
        return [row for row in found if isinstance(row, dict)] if isinstance(found, list) else []

    def handoff(self, action: str, **body: Any) -> dict[str, Any]:
        """One of the handoff routes (`create`, `part`, `show` …), signed by this computer."""
        content = json.dumps(body, separators=(",", ":")).encode()
        path = identity.HANDOFFS_PATH + action
        return self._call("POST", path, sign=content, timeout=UPLOAD_TIMEOUT)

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
    mark = {"at": time.time(), "terminal_id": _creds().get("terminal_id")}
    with contextlib.suppress(OSError):
        state.update_json("state.json", lambda data: data.update({DISCONNECTED: mark}))


def _forget_disconnected() -> None:
    def change(data: dict[str, Any]) -> None:
        data.pop(DISCONNECTED, None)

    state.update_json("state.json", change)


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


def _object(r: httpx.Response) -> dict[str, Any] | None:
    """The JSON object in an answer, or None when it holds anything else."""
    try:
        data = r.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _code(r: httpx.Response) -> str:
    """The website's error code, or the status in words when the answer has none."""
    return str((_object(r) or {}).get("error") or r.reason_phrase or "error")
