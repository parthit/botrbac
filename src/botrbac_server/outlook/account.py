"""What Outlook email and Outlook Calendar share: the stored connection, renewing it, the
refusals an assistant gets, and wrapping what other people wrote."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..onedrive.client import (
    OneDriveOAuth,
    OneDriveOAuthError,
    OneDriveOAuthUnavailableError,
    normalize_scopes,
)
from ..paging import part_length
from ..policy import PayloadToolError
from ..store import AllowEntry, Allowlist, TokenVault
from ..untrusted import wrap
from .client import (
    OutlookApi,
    OutlookApiError,
    OutlookRateLimitedError,
    OutlookUnauthorizedError,
    address_of,
    scopes_acceptable,
    valid_id,
)


@dataclass(frozen=True)
class Kind:
    """One of the two connections."""

    key: str
    """`outlook` or `outlook_calendar`: its address, tab, tools and error codes."""
    name: str
    read_scope: str
    write_scope: str
    read_scopes: tuple[str, ...]
    """What Microsoft is asked for, to read."""
    write_scopes: tuple[str, ...]
    """What it is asked for once the person allowed the one write."""


@dataclass(frozen=True)
class OutlookAccount:
    id: str
    address: str


class OutlookConnection:
    """One of the two connections, for whoever `current_actor` is."""

    kind: Kind
    item_type: str  # the mime type and id prefix of its allowlist's entries

    def __init__(
        self,
        vault: Callable[[], TokenVault],
        allowlist: Allowlist,
        api_factory: Callable[[str], OutlookApi],
        oauth: OneDriveOAuth | None = None,
        *,
        base_url: str | None = None,
        max_chars: int = 100_000,
    ) -> None:
        self._vault = vault
        self.allowlist = allowlist
        self.api_factory = api_factory
        self.oauth = oauth
        self.base_url = (base_url or "").rstrip("/")
        self.max_chars = max_chars

    # ---- refusals --------------------------------------------------------------------

    def _files_url(self) -> str:
        if self.base_url:
            return f"{self.base_url}/files?tab={self.kind.key}"
        return f"Files, {self.kind.name}"

    def _refusal(self, code: str, message: str, **more: Any) -> PayloadToolError:
        return PayloadToolError({"error": f"{self.kind.key}_{code}", "message": message, **more})

    def _not_connected(self) -> PayloadToolError:
        where = f"{self.base_url}/connections#services" if self.base_url else "Connections"
        return self._refusal(
            "not_connected",
            f"{self.kind.name} is not connected for this person. Ask them to choose Connect "
            f"{self.kind.name} at {where}.",
        )

    def _reconnect(self) -> PayloadToolError:
        return self._refusal(
            "reconnect",
            f"Microsoft no longer accepts this {self.kind.name} connection. Ask your human to "
            f"choose Reconnect {self.kind.name} at {self._files_url()}.",
        )

    # ---- the connection --------------------------------------------------------------

    def _acceptable(self, scopes: object) -> bool:
        granted = scopes.split() if isinstance(scopes, str) else scopes
        return isinstance(granted, list | tuple) and scopes_acceptable(
            granted, self.kind.read_scope, self.kind.write_scope
        )

    def record(self) -> dict[str, str] | None:
        """The stored connection, when it still carries acceptable scopes."""
        record = self._vault().outlook(self.kind.key)
        return record if record and self._acceptable(record.get("scp")) else None

    def can_write(self, record: dict[str, str] | None = None) -> bool:
        """The person let assistants make this connection's one kind of write."""
        record = record or self.record()
        scopes = str((record or {}).get("scp") or "").split()
        return self.kind.write_scope in normalize_scopes(scopes)

    def kept_scopes(self, granted: tuple[str, ...], write: bool) -> str:
        """What to store for a new connection: only this connection's own permission. The
        write is kept only when the person chose it just now, even if Microsoft lists it
        because they approved it once before."""
        names = normalize_scopes(granted)
        if write and self.kind.write_scope in names:
            return f"{self.kind.read_scope} {self.kind.write_scope}"
        return self.kind.read_scope

    def acceptable(self, granted: tuple[str, ...]) -> bool:
        return self._acceptable(granted)

    def _run[T](self, fn: Callable[[OutlookApi], T]) -> T:
        """Call Microsoft with the stored token, renewing it when it has expired or
        Microsoft rejects it."""
        vault = self._vault()
        record = self.record()
        if not record:
            raise self._not_connected()
        token = record["t"]
        try:
            expires_at = float(record.get("exp") or 0)
        except ValueError:
            expires_at = 0
        if expires_at and time.time() >= expires_at:
            token = self._refreshed(vault, record)
        try:
            return self._call(fn, token)
        except OutlookUnauthorizedError:
            token = self._refreshed(vault, record)
            try:
                return self._call(fn, token)
            except OutlookUnauthorizedError:
                raise self._reconnect() from None

    def _refreshed(self, vault: TokenVault, record: dict[str, str]) -> str:
        # The epoch is read before the record: a disconnect (or a new connection) that
        # lands from here on changes it, and the renewed token is then not written.
        epoch = vault.outlook_epoch(self.kind.key)
        current = vault.outlook(self.kind.key)
        if not current:
            raise self._not_connected()
        if current.get("t") != record.get("t"):
            # Another call renewed it (or the person reconnected) since this one read it.
            return current["t"]
        refresh = current.get("r")
        if not refresh or self.oauth is None:
            raise self._reconnect()
        scopes = self.kind.write_scopes if self.can_write(current) else self.kind.read_scopes
        try:
            tokens = self.oauth.refresh(refresh, scopes)
        except OneDriveOAuthUnavailableError:
            raise self._refusal(
                "unavailable", "Microsoft isn’t answering right now. Try again in a minute."
            ) from None
        except OneDriveOAuthError:
            raise self._reconnect() from None
        # Microsoft may leave the scopes out; when it says them, they must still be acceptable.
        if tokens.scopes and not self._acceptable(tokens.scopes):
            raise self._reconnect()
        kept = vault.set_outlook(
            self.kind.key,
            tokens.access_token,
            tokens.refresh_token or refresh,
            current.get("email", ""),
            tokens.expires_at,
            current.get("account_id", ""),
            current.get("account", ""),
            # Never more than before: a renewal turns nothing on.
            current.get("scp", ""),
            epoch=epoch,
        )
        if not kept:
            raise self._not_connected()
        return tokens.access_token

    def _call[T](self, fn: Callable[[OutlookApi], T], token: str) -> T:
        api = self.api_factory(token)
        try:
            return fn(api)
        except OutlookRateLimitedError:
            raise self._refusal(
                "rate_limited",
                "Microsoft is limiting how often Bot RBAC may call Outlook. Try again later.",
            ) from None
        finally:
            api.close()

    def account_for(self, access_token: str) -> OutlookAccount:
        """The account a new token belongs to (used once, when connecting)."""

        def run(api: OutlookApi) -> OutlookAccount:
            me = api.me()
            account_id = me.get("id")
            if not isinstance(account_id, str) or not account_id:
                raise OutlookApiError(200, "bad_response")
            address = me.get("mail") or me.get("userPrincipalName") or me.get("displayName")
            return OutlookAccount(account_id[:200], str(address or "")[:320])

        return self._call(run, access_token)

    # ---- the list --------------------------------------------------------------------

    def _key(self, item_id: str) -> str:
        return f"{self.item_type.rpartition('/')[2]}:{item_id}"

    def _item_id(self, raw: object) -> str | None:
        """An id as a list tool or the page gives it, with or without its prefix."""
        text = raw.strip() if isinstance(raw, str) else ""
        return valid_id(text.removeprefix(self._key("")))

    def _allowed(self) -> dict[str, AllowEntry]:
        """item id -> its allowlist entry."""
        prefix = self._key("")
        return {
            e.id.removeprefix(prefix): e
            for e in self.allowlist.entries().values()
            if e.mime_type == self.item_type and e.id.startswith(prefix)
        }

    def _listed(self) -> list[dict[str, Any]]:
        return [
            {
                "id": e.id,
                "name": e.name,
                "type": self.item_type.rpartition("/")[2],
                "allowed_at": e.granted_at,
            }
            for e in sorted(self._allowed().values(), key=lambda e: e.name.lower())
        ]

    def choices(self, allowed_ids: Callable[[], set[str]] | None = None) -> list[dict[str, Any]]:
        """What the person can allow, for its tab on Files."""
        raise NotImplementedError

    def allow(self, raw: str) -> AllowEntry | None:
        """Add one of those to the list. None for anything else."""
        raise NotImplementedError

    def remove(self, entry_id: str) -> AllowEntry | None:
        item_id = self._item_id(entry_id)
        entry = self.allowlist.get(self._key(item_id)) if item_id else None
        if entry is not None:
            self.allowlist.remove(entry.id)
        return entry

    def clear(self) -> int:
        """Empty the list (on disconnect, or when another account is connected)."""
        ids = list(self.allowlist.entries())
        for entry_id in ids:
            self.allowlist.remove(entry_id)
        return len(ids)

    # ---- writes ----------------------------------------------------------------------

    def _count_write(self, used: int, most: int, what: str, hour: int) -> None:
        if used > most:
            raise PayloadToolError(
                {
                    "error": "rate_limited",
                    "message": (
                        f"At most {most} {what} an hour. Nothing was saved. Tell your human, "
                        "and try again later."
                    ),
                    "retry_after_seconds": max(1, (hour + 1) * 3600 - int(time.time())),
                }
            )


def one_line(raw: object, most: int = 500) -> str:
    return " ".join(str(raw or "").split())[:most]


def whole_blocks(
    entries: list[tuple[dict[str, Any], str]], most: int, start: str, end: str
) -> tuple[list[dict[str, Any]], str, bool]:
    """Whole entries up to `most` characters, as one wrapped block. A first one longer on
    its own is cut, and says where reading it alone continues."""
    out: list[dict[str, Any]] = []
    lines: list[str] = []
    size = 0
    truncated = False
    for meta, block in entries:
        if size + len(block) + bool(lines) > most:
            truncated = True
            if lines:
                break
            block = block[: part_length(block, 0, most)]
            meta = {**meta, "truncated": True, "next_offset": len(block)}
        size += len(block) + bool(lines)
        lines.append(block)
        out.append(meta)
        if truncated:
            break
    return out, wrap("\n".join(lines), start, end), truncated


__all__ = ["Kind", "OutlookAccount", "OutlookConnection", "address_of", "one_line", "whole_blocks"]
