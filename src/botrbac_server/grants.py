"""Owner-side grant and revoke (server allowlist).

Grant and revoke change the allowlist. The dashboard never passes a bot address, so a tick
does not create a Drive permission. Revoke still deletes a permission id already stored on
an older entry.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from .access import APPROVED, DENIED, AccessRequest, AccessRequests
from .audit import audit_owner
from .drive_client import FOLDER_MIME, SHORTCUT_MIME, DriveNotFoundError, OwnerDriveClient
from .scope import validate_drive_id
from .store import (
    ACCESS_EDIT,
    ACCESS_READ,
    NEVER_ENDS,
    AllowEntry,
    Allowlist,
    KeptOutEntry,
)

OWNER_FIELDS = "id,name,mimeType,parents,trashed,webViewLink,shortcutDetails"
# Bounds for covering_entry's walk up the folder tree (levels, and folders looked at).
MAX_COVER_DEPTH = 25
MAX_COVER_NODES = 200


class GrantError(Exception):
    """A grant or revoke could not be completed; the message is safe to show the owner."""


class NotCoveredError(GrantError):
    """No folder on the list includes the item, so there is nothing to keep it out of."""


@dataclass(frozen=True)
class ApprovalOption:
    id: str
    name: str
    mime_type: str
    label: str


def _live(entry: AllowEntry) -> bool:
    """Whether an entry still lets someone in: not ended, and not naming nobody."""
    if entry.expired() or not entry.in_use():
        return False
    return entry.for_everyone or bool(entry.audience)


def _is_drive_id(value: str) -> bool:
    try:
        validate_drive_id(value)
    except ValueError:
        return False
    return True


class _Anyone:
    """Any live folder counts, whoever it is open to (covering_entry's `only`)."""


ANYONE = _Anyone()


class _Keep:
    """Leave this field as it is (set_audience's expires_at)."""


KEEP = _Keep()


class GrantService:
    def __init__(
        self,
        owner_drive: Callable[[], OwnerDriveClient],
        allowlist: Allowlist,
        requests: AccessRequests,
        on_change: Callable[[], None] = lambda: None,
        audience: str | None = None,
        audit_actions: tuple[str, str] = ("grant", "revoke"),
    ):
        self._owner_drive = owner_drive
        self.allowlist = allowlist
        self.requests = requests
        self._on_change = on_change
        # Stamped on new entries. Set for the external list (who may read the item).
        self.audience = audience
        # Activity-log names for grant and revoke, so the external list does not log
        # as if the person's own assistant were given access.
        self._grant_action, self._revoke_action = audit_actions
        if audience is None:
            self._keep_out_action, self._put_back_action = "keep_out", "put_back"
        else:
            self._keep_out_action, self._put_back_action = "share_keep_out", "share_put_back"
        # Answers `preload` fetched for this instance, each used once by owner_meta.
        self._preloaded: dict[str, dict[str, Any] | None] = {}

    def owner_drive(self) -> OwnerDriveClient:
        return self._owner_drive()

    def preload(self, file_ids: list[str]) -> None:
        """Look up several items in one Drive round trip, just before a run of grant()
        calls on this instance, instead of one round trip per item.

        Each answer is used by the next owner_meta call for that id and then dropped, so
        nothing here outlives the request that asked. Where the Drive client cannot batch,
        or the batch fails, nothing is kept and every lookup happens one at a time as
        before. A shortcut's target is fetched too, since allowing a shortcut stores its
        target.
        """
        many = getattr(self.owner_drive(), "get_files", None)
        if many is None:
            return
        ids = list(dict.fromkeys(validate_drive_id(fid) for fid in file_ids))
        try:
            found = many(ids, OWNER_FIELDS) if ids else {}
            targets = [
                str(meta["shortcutDetails"]["targetId"])
                for meta in found.values()
                if isinstance(meta, dict)
                and meta.get("mimeType") == SHORTCUT_MIME
                and (meta.get("shortcutDetails") or {}).get("targetId")
            ]
            targets = [
                fid for fid in dict.fromkeys(targets) if fid not in found and _is_drive_id(fid)
            ]
            if targets:
                found = {**found, **many(targets, OWNER_FIELDS)}
        except Exception:  # noqa: BLE001 - each lookup is made again on its own
            # The lookups happen one at a time instead, where a failure is reported.
            return
        self._preloaded = {
            fid: meta for fid, meta in found.items() if meta is None or isinstance(meta, dict)
        }

    def owner_meta(self, file_id: str) -> dict[str, Any] | None:
        validate_drive_id(file_id)
        if file_id in self._preloaded:
            return self._preloaded.pop(file_id)
        try:
            return self.owner_drive().get_file(file_id, fields=OWNER_FIELDS)
        except DriveNotFoundError:
            return None

    def grant(
        self,
        file_id: str,
        *,
        request_id: str | None = None,
        audience: str | tuple[str, ...] | None = None,
        expires_at: str | None = None,
        only: tuple[str, ...] | None = None,
    ) -> AllowEntry:
        """Add an item. On the person's own list, `only` names the assistants that get it
        (AllowEntry.only), and the default is all of them. An item that is already on the
        list is opened to them too, and stays open to whoever had it. `expires_at` ends it
        for the ones named here (AllowEntry.until); everyone else keeps what they have.
        On the Sharing list, `audience` (default: everyone paired) and `expires_at` say who
        may read it and until when. For an item already on the list, a given audience or
        expiry is applied with set_audience; without them it keeps what it has. An
        item that was kept out of a folder stops being kept out: the newest choice wins."""
        entry = self._grant(
            file_id, request_id=request_id, audience=audience, expires_at=expires_at, only=only
        )
        # After the entry is safely on the list, never before: a refused grant changes nothing.
        # Opened to some only, it stays kept out for the rest (Allowlist.lists_open_to): its
        # folder may be open to all of them.
        if entry.only is None and self._drop_kept_out(entry.id):
            self._on_change()
        return entry

    def _grant(
        self,
        file_id: str,
        *,
        request_id: str | None = None,
        audience: str | tuple[str, ...] | None = None,
        expires_at: str | None = None,
        only: tuple[str, ...] | None = None,
    ) -> AllowEntry:
        meta = self.owner_meta(file_id)
        if meta is None:
            raise GrantError("That item was not found in your Drive.")
        if meta.get("mimeType") == SHORTCUT_MIME:
            target = (meta.get("shortcutDetails") or {}).get("targetId")
            if not target:
                raise GrantError("That shortcut has no target.")
            meta = self.owner_meta(str(target))
            if meta is None:
                raise GrantError("The shortcut’s target was not found in your Drive.")
        if meta.get("trashed"):
            raise GrantError("That item is in the trash.")
        item_id = str(meta["id"])
        existing = self.allowlist.get(item_id)
        if existing is not None:
            if self.audience is not None and (audience is not None or expires_at is not None):
                return self.set_audience(
                    item_id,
                    audience
                    if audience is not None
                    # An item that names nobody stays that way; never widen it to everyone.
                    else (existing.audience if existing.audience is not None else self.audience),
                    expires_at if expires_at is not None else KEEP,
                )
            updated: AllowEntry | None = existing
            # On the list and kept out at once (two tabs): closed to all of them now, so it
            # opens to the ones chosen here and not to everyone the entry was for.
            shut = (
                self.audience is None
                and existing.only is None
                and item_id in self.allowlist.kept_out.ids()
            )
            if self.audience is None and (
                shut or not existing.covers(only, expires_at or NEVER_ENDS)
            ):
                updated = self.allowlist.open_more(item_id, only, expires_at, shut=shut)
                if updated is not None:
                    self._on_change()
                    self._access_changed(item_id, only)
                    audit_owner(
                        self._grant_action,
                        file_id=item_id,
                        request_id=request_id,
                        only=",".join(only) if only is not None else None,
                        until=expires_at,
                    )
            if updated is not None and request_id and not updated.request_id:
                updated = self.allowlist.change(
                    item_id, lambda e: replace(e, request_id=request_id)
                )
            if updated is not None:
                return updated
            # Taken off the list just now, and approved after that: allowed anew below.
        # My Drive itself is a folder with no parent. Anything else cannot be it, so Drive
        # is only asked for My Drive's id when the item could be.
        if (
            meta.get("mimeType") == FOLDER_MIME
            and not meta.get("parents")
            and item_id == self.my_drive_root_id()
        ):
            raise GrantError("Your whole My Drive cannot be shared; pick folders or files in it.")
        chosen = self._audience_for(audience)
        if isinstance(chosen, tuple) and not chosen:
            raise GrantError("Choose at least one person, or share the item with everyone.")
        entry = AllowEntry(
            id=item_id,
            name=str(meta.get("name", "")),
            mime_type=str(meta.get("mimeType", "")),
            permission_id=None,  # only entries from the old bot-account mode carry one
            request_id=request_id,
            audience=chosen,
            expires_at=expires_at if self.audience is not None else None,
        )
        if self.audience is None:
            entry = replace(entry, only=()).opened_to(only, expires_at)
        self.allowlist.add(entry)
        self._on_change()
        self._access_changed(item_id, only)
        audit_owner(
            self._grant_action,
            file_id=item_id,
            request_id=request_id,
            only=",".join(only) if only is not None and self.audience is None else None,
            until=expires_at if self.audience is None else None,
        )
        return entry

    def _audience_for(self, audience: str | tuple[str, ...] | None) -> str | tuple[str, ...] | None:
        if self.audience is None:
            return None
        if isinstance(audience, tuple):
            return tuple(sorted({a.strip().lower() for a in audience if a.strip()}))
        return self.audience

    def set_audience(
        self,
        file_id: str,
        audience: str | tuple[str, ...],
        expires_at: "str | None | _Keep" = None,
        access: "str | _Keep" = None,  # type: ignore[assignment]
    ) -> AllowEntry:
        """Sharing list only: change who may read an item, and until when. `expires_at`
        None clears the end date; KEEP leaves it as it is. An empty tuple is refused; use
        revoke to stop sharing with everyone."""
        if self.audience is None:
            raise GrantError("Only items on your Sharing list have an audience.")
        validate_drive_id(file_id)
        entry = self.allowlist.get(file_id)
        if entry is None:
            raise GrantError("That item is not on your Sharing list.")
        chosen = self._audience_for(audience)
        if isinstance(chosen, tuple) and not chosen:
            raise GrantError("Choose at least one person, or stop sharing the item.")
        settings: dict[str, Any] = {"audience": chosen}
        if not isinstance(expires_at, _Keep):
            settings["expires_at"] = expires_at or None
        if access is not None and not isinstance(access, _Keep):
            if access not in (ACCESS_READ, ACCESS_EDIT):
                raise GrantError("Choose read or edit.")
            settings["access"] = access
        updated = self.allowlist.change(file_id, lambda now: replace(now, **settings))
        if updated is None:
            raise GrantError("That item is not on your Sharing list.")
        self._on_change()
        who = ",".join(chosen) if isinstance(chosen, tuple) else "everyone"
        audit_owner(
            "share_audience",
            file_id=file_id,
            audience=who,
            expires_at=updated.expires_at or "",
            access=updated.access,
        )
        return updated

    def _access_changed(self, item_id: str, only: tuple[str, ...] | None = None) -> None:
        """The owner changed what the assistant may use, so an earlier denial for this
        item stops holding back new requests. The Sharing list is about other people's
        assistants and leaves those denials alone. So does opening an item to `only` some:
        a no to another assistant still stands."""
        if self.audience is None and only is None:
            self.requests.clear_denials(item_id)

    def revoke(self, file_id: str) -> None:
        validate_drive_id(file_id)
        entry = self.allowlist.get(file_id)
        if entry is None:
            raise GrantError("That item is not on the list.")
        self.allowlist.remove(file_id)
        self._on_change()
        self._access_changed(file_id)
        if entry.permission_id:
            try:
                self.owner_drive().delete_permission(file_id, entry.permission_id)
            except DriveNotFoundError:
                pass
            except Exception as exc:
                audit_owner(
                    self._revoke_action, "error", file_id=file_id, reason=type(exc).__name__
                )
                raise GrantError(
                    "Removed from the list, but Google did not end its sharing. "
                    "Remove it in the item’s Share dialog in Drive."
                ) from None
        audit_owner(self._revoke_action, file_id=file_id)

    # ---- kept out of a folder -------------------------------------------

    def _drop_kept_out(self, item_id: str) -> bool:
        return self.allowlist.kept_out.remove(item_id)

    def keep_out(
        self, file_id: str, extra: dict[str, str] | None = None
    ) -> tuple[KeptOutEntry, str]:
        """Take one item out of the folder on this list that includes it, leaving the
        folder on the list. Returns the record and that folder's name.

        Only for an item a folder on the list reaches (`extra` as for covering_entry);
        NotCoveredError otherwise. An item on the list itself is removed with revoke. A
        folder kept out takes everything inside it along, except what is on the list
        itself further down."""
        meta = self.owner_meta(file_id)
        if meta is None:
            raise GrantError("That item was not found in your Drive.")
        if meta.get("mimeType") == SHORTCUT_MIME:
            target = (meta.get("shortcutDetails") or {}).get("targetId")
            meta = self.owner_meta(str(target)) if target else None
            if meta is None:
                raise GrantError("The shortcut’s target was not found in your Drive.")
        item_id = str(meta["id"])
        if self.allowlist.get(item_id) is not None:
            raise GrantError("That item is on the list itself. Remove it first.")
        cover = self.covering_entry(item_id, extra)
        if cover is None:
            raise NotCoveredError("No folder on the list includes that item.")
        known = self.allowlist.kept_out.get(item_id)
        if known is not None:
            return known, cover[1]
        entry = KeptOutEntry(
            id=item_id, name=str(meta.get("name", "")), mime_type=str(meta.get("mimeType", ""))
        )
        self.allowlist.kept_out.add(entry)
        self._on_change()
        audit_owner(self._keep_out_action, file_id=item_id)
        return entry, cover[1]

    def kept_out_item(self, req: AccessRequest) -> KeptOutEntry | None:
        """The kept-out record for the item a request names (a shortcut's target), if the
        owner keeps it out of a folder on this list."""
        if not req.file_id:
            return None
        meta = self.owner_meta(req.file_id)
        if meta is None:
            return None
        item_id = str(meta["id"])
        if meta.get("mimeType") == SHORTCUT_MIME:
            item_id = str((meta.get("shortcutDetails") or {}).get("targetId") or item_id)
        own = self.allowlist.entries().get(item_id)
        if own is not None and own.only is not None and own.covers(self.only_for(req)):
            return None
        return self.allowlist.kept_out.get(item_id)

    def put_back(self, file_id: str) -> bool:
        """Stop keeping an item out: the folders on the list include it again. Whether it
        was being kept out."""
        validate_drive_id(file_id)
        if not self._drop_kept_out(file_id):
            return False
        self._on_change()
        self._access_changed(file_id)
        audit_owner(self._put_back_action, file_id=file_id)
        return True

    def covering_entry(
        self,
        file_id: str,
        extra: dict[str, str] | None = None,
        only: "tuple[str, ...] | None | _Anyone" = ANYONE,
    ) -> tuple[str, str] | None:
        """The nearest folder above `file_id` that is on this list, as (id, name).

        A folder on the list includes what is inside it, so after removing an item's own
        entry it can still be reachable through one of its folders. This walks every
        parent chain, the same way the scope guard does, so the dashboard can say so
        instead of claiming the item is gone. `extra` adds ids that count as allowed
        without being on the list (the server's root folder), mapped to a display name.
        Only a live entry counts: one that has ended, or names nobody, gives no access, so
        the walk goes on past it to a folder further up that still does. A folder that is
        kept out ends its chain, as in the scope guard: nothing above it reaches the item
        that way. Whether `file_id` itself is kept out plays no part. `only` counts a folder
        if all of these assistants may use it (None: every assistant).
        """
        entries = {
            fid: e
            for fid, e in self.allowlist.entries().items()
            if _live(e) and (isinstance(only, _Anyone) or e.covers(only))
        }
        kept_out = self.allowlist.kept_out.ids()
        drive = self.owner_drive()
        seen: set[str] = {file_id}
        frontier = [file_id]
        for _ in range(MAX_COVER_DEPTH):
            next_frontier: list[str] = []
            for fid in frontier:
                try:
                    meta = drive.get_file(fid, fields="id,parents")
                except DriveNotFoundError:
                    continue
                for parent in meta.get("parents") or []:
                    pid = str(parent)
                    if pid in seen:
                        continue
                    seen.add(pid)
                    if pid in kept_out and not (pid in entries and entries[pid].only is not None):
                        continue
                    if pid in entries:
                        return pid, entries[pid].name or pid
                    if extra and pid in extra:
                        return pid, extra[pid]
                    next_frontier.append(pid)
            if not next_frontier or len(seen) > MAX_COVER_NODES:
                return None
            frontier = next_frontier
        return None

    def entry_status(
        self,
        file_ids: list[str],
        fetch_many: Callable[[list[str]], dict[str, dict[str, Any] | None | Exception]],
        entries: dict[str, AllowEntry] | None = None,
    ) -> tuple[dict[str, tuple[str, str]], set[str]]:
        """covering_entry for many ids at once, plus which ids Drive no longer opens.

        Same walk as covering_entry (every parent chain, nearest live entry, the same
        bounds), but the list is read once and the walks advance level by level together,
        so each level is one `fetch_many` call (the caller can run those lookups in
        parallel) and a folder shared by several walks is looked up once.

        `fetch_many` maps each id to its metadata ("id,parents"), None when Drive says
        not found, or the exception it raised. Returns ({id: (cover id, cover name)},
        {ids not found}). An id whose own lookup failed gets neither answer.

        `entries` is the list when the caller read it a moment ago (the Allowed tab), so
        one page reads it once. Display only: it decides no access.
        """
        listed = self.allowlist.entries() if entries is None else entries
        entries = {fid: e for fid, e in listed.items() if _live(e)}
        kept_out = self.allowlist.kept_out.ids()
        metas: dict[str, dict[str, Any] | None | Exception] = {}

        def fetch(ids: set[str]) -> None:
            missing = [i for i in ids if i not in metas]
            if missing:
                metas.update(fetch_many(missing))

        fetch(set(file_ids))
        not_found = {fid for fid in file_ids if metas.get(fid) is None}
        covers: dict[str, tuple[str, str]] = {}
        # One walk per id: (seen, frontier). A walk leaves the dict when it ends.
        walks = {fid: ({fid}, [fid]) for fid in file_ids}
        for _ in range(MAX_COVER_DEPTH):
            if not walks:
                break
            # This level's folders, in one batch (the first level is already fetched).
            fetch({node for _, frontier in walks.values() for node in frontier})
            next_walks: dict[str, tuple[set[str], list[str]]] = {}
            for fid, (seen, frontier) in walks.items():
                next_frontier: list[str] = []
                found: tuple[str, str] | None = None
                for node in frontier:
                    meta = metas.get(node)
                    if not isinstance(meta, dict):
                        continue
                    for parent in meta.get("parents") or []:
                        pid = str(parent)
                        if pid in seen:
                            continue
                        seen.add(pid)
                        if pid in kept_out and not (
                            pid in entries
                            and entries[pid].only is not None
                            and fid in entries
                            and entries[pid].covers_all_of(entries[fid])
                        ):
                            continue
                        # A folder for fewer assistants does not make the entry redundant.
                        if pid in entries and (
                            fid not in entries or entries[pid].covers_all_of(entries[fid])
                        ):
                            found = (pid, entries[pid].name or pid)
                            break
                        next_frontier.append(pid)
                    if found:
                        break
                if found:
                    covers[fid] = found
                elif next_frontier and len(seen) <= MAX_COVER_NODES:
                    next_walks[fid] = (seen, next_frontier)
            walks = next_walks
        return covers, not_found

    # ---- access request decisions --------------------------------------

    def approval_options(self, req: AccessRequest) -> list[ApprovalOption]:
        """For a file request: the item itself, plus its parent folder if the owner can see it
        (and it is not the owner's My Drive root, which cannot be shared)."""
        if not req.file_id:
            return []
        meta = self.owner_meta(req.file_id)
        if meta is None:
            return []
        root_id = self.my_drive_root_id()
        item_id = str(meta["id"])
        options: list[ApprovalOption] = []
        # The item itself is not an option when it is My Drive. Sharing it would
        # give the bot the owner's whole drive; grant() refuses that too.
        if meta.get("mimeType") == SHORTCUT_MIME:
            # Approving a shortcut allows what it points to (see grant), which can be a
            # folder with another name. So the option shows the target, not the shortcut.
            target_id = (meta.get("shortcutDetails") or {}).get("targetId")
            target = self.owner_meta(str(target_id)) if target_id else None
            if target is not None and str(target["id"]) != root_id:
                options.append(
                    ApprovalOption(
                        id=str(target["id"]),
                        name=str(target.get("name", "")),
                        mime_type=str(target.get("mimeType", "")),
                        label="Allow what this shortcut points to",
                    )
                )
        elif item_id != root_id:
            options.append(
                ApprovalOption(
                    id=item_id,
                    name=str(meta.get("name", "")),
                    mime_type=str(meta.get("mimeType", "")),
                    label="Allow just this item",
                )
            )
        for parent_id in meta.get("parents") or []:
            if parent_id == root_id:
                continue
            parent = self.owner_meta(str(parent_id))
            if parent is None or parent.get("mimeType") != FOLDER_MIME:
                continue
            options.append(
                ApprovalOption(
                    id=str(parent["id"]),
                    name=str(parent.get("name", "")),
                    mime_type=FOLDER_MIME,
                    label="Allow its whole folder",
                )
            )
            break
        return options

    def my_drive_root_id(self) -> str | None:
        try:
            return str(self.owner_drive().get_file("root", fields="id")["id"])
        except DriveNotFoundError:
            return None

    def approve(
        self,
        req: AccessRequest,
        target_id: str,
        *,
        everyone: bool = False,
        expires_at: str | None = None,
    ) -> AllowEntry:
        """Allow `target_id` for the assistant that asked, or for `everyone` connected: until
        `expires_at`, or until the person removes it."""
        if req.status != "pending":
            raise GrantError(f"This request was already {req.status}.")
        validate_drive_id(target_id)
        if req.file_id:
            allowed = {o.id for o in self.approval_options(req)}
            # No safe option (item missing, or it is My Drive itself): the approval page
            # sends the owner to Browse to pick a substitute. A visible file or its
            # parent is still the only thing that may be approved for that request.
            if allowed and target_id not in allowed:
                raise GrantError("Pick the requested item or its parent folder.")
        # Approving the item itself stops keeping it out (grant does that). Approving its
        # folder does not: what the owner removed from a folder stays out of that folder
        # until they allow the item itself.
        only = self.only_for(req, everyone)
        entry = self.grant(target_id, request_id=req.id, only=only, expires_at=expires_at)
        self.requests.decide(req, APPROVED, granted_id=entry.id, granted_name=entry.name)
        audit_owner("approve_request", request_id=req.id, file_id=entry.id)
        return entry

    @staticmethod
    def only_for(req: AccessRequest, everyone: bool = False) -> tuple[str, ...] | None:
        """Who an approval of this request reaches (AllowEntry.only). A request that does not
        say which connection asked can only be answered for all of them, and its page says so."""
        return None if everyone or req.asker is None else (req.asker,)

    def already_open(self, req: AccessRequest, extra: dict[str, str] | None = None) -> str | None:
        """The allowed item through which the assistant that asked can use what this request
        names: the item itself, or a folder above it. None when it is closed. An item kept
        out of its folder is closed."""
        if not req.file_id:
            return None
        kept = req.file_id in self.allowlist.kept_out.ids()
        own = self.allowlist.entries().get(req.file_id)
        only = self.only_for(req)
        if own is not None and _live(own) and own.covers(only) and not (kept and own.only is None):
            return own.name or own.id
        if kept:
            return None
        found = self.covering_entry(req.file_id, extra, only)
        return found[1] if found else None

    def denied_inside(self, folder_id: str, asked_for: str | None = None) -> list[str]:
        """Names of items denied before that sit directly in this folder: allowing it opens
        them too. Folders further down are not looked at. `asked_for` is left out."""
        denied = {
            r.file_id: r.file_name or "an item"
            for r in self.requests.recent()
            if r.status == DENIED and not r.is_onedrive and r.file_id and r.file_id != asked_for
        }
        if not denied:
            return []
        listed = self.owner_drive().list_files(
            q=f"'{validate_drive_id(folder_id)}' in parents and trashed=false",
            fields="id",
            page_size=200,
        )
        ids = [str(f.get("id")) for f in listed.get("files") or []]
        kept_out = self.allowlist.kept_out.ids()
        return [f"“{denied[i]}”" for i in ids if i in denied and i not in kept_out]

    def deny(self, req: AccessRequest) -> None:
        if req.status != "pending":
            raise GrantError(f"This request was already {req.status}.")
        self.requests.decide(req, DENIED)
        audit_owner("deny_request", request_id=req.id, file_id=req.file_id)
