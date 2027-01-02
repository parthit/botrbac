"""Opening a file that was handed over: the scope check, and the Drive calls behind it.

`HandoffGuard` is a `ScopeGuard` whose allowlist is, for one call, the items of one handoff.
service.py decides whether the handoff is open for this caller (its record, the pairing,
both connections, the time) and then runs the call inside `opening`. Outside one the
allowlist is empty, so nothing is in scope.

An item is a file, never a folder, and is reached by its own id only. On every call it must
still be what the sender may hand over: on their Allowed list now (`allowed`), or chosen by
the sender themselves (`picked`). Kept out, in the trash or gone ends either, and for a
shared list the file has to be under the shared folder now, by the ordinary walk up. Nothing
is cached here: both guards read the lists and the folders again each time.
"""

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from ..agent_roles import current_agent_role
from ..auth import current_guest
from ..config import Settings
from ..drive_client import FOLDER_MIME, DriveClient, get_files_from
from ..external import acting_as, guest_of
from ..scope import FileRef, ForbiddenError, OutOfScopeError, ScopeGuard
from ..service import SHORTCUT_MIME, DriveService

# What says which version of a file it is. Google's own files have only the time.
MARK_FIELDS = "id,name,mimeType,trashed,modifiedTime,headRevisionId,md5Checksum"
_MARKS = ",headRevisionId,md5Checksum"

ALLOWED, PICKED = "allowed", "picked"

Lists = Callable[[], tuple[Mapping[str, str], Any]]


def mark(meta: Mapping[str, Any]) -> dict[str, str]:
    """The revision and checksum in what Drive said about a file."""
    revision = meta.get("headRevisionId") or meta.get("modifiedTime") or ""
    return {"revision": str(revision), "checksum": str(meta.get("md5Checksum") or "")}


@dataclass
class Opening:
    """One call: whose files, for whom, and which of them."""

    owner: str
    # The other person, or None between one person's own assistants.
    guest: str | None
    items: Mapping[str, str]
    picked: frozenset[str] = frozenset()
    # For a shared list: the folder the file has to be under.
    folder: str | None = None
    # The person's own assistant it is being handed to (its tag). None: whoever is calling.
    receiver: str | None = None
    # Called with the file's mark before a write, when every check of it has passed. It may
    # raise to stop the write.
    before_write: Callable[[dict[str, str]], None] | None = None
    seen: dict[str, dict[str, str]] = field(default_factory=dict)


current_opening: ContextVar[Opening | None] = ContextVar("handoff_opening", default=None)


@contextmanager
def opening(one: Opening) -> Iterator[None]:
    """Run a Drive call as the sender, with this opening and nothing of the caller's."""
    token, role = current_opening.set(one), current_agent_role.set(None)
    try:
        if one.guest is not None:
            with guest_of(one.owner, one.guest):
                yield
        else:
            guest = current_guest.set(None)
            try:
                with acting_as(one.owner):
                    yield
            finally:
                current_guest.reset(guest)
    finally:
        current_agent_role.reset(role)
        current_opening.reset(token)


class HandoffGuard(ScopeGuard):
    def __init__(
        self,
        drive: DriveClient,
        sender_lists: Lists,
        *,
        root_folder_id: str | None,
        admin_email: str | None,
    ) -> None:
        super().__init__(
            drive, None, ttl=0, allowlist_ttl=0, admin_email=admin_email, lists=self._handed
        )
        self._sender_lists = sender_lists
        # The sender's own Allowed list, as their own assistants are checked by it.
        self.sender = ScopeGuard(
            drive,
            root_folder_id,
            ttl=0,
            allowlist_ttl=0,
            admin_email=admin_email,
            lists=sender_lists,
        )
        self._folder = ScopeGuard(
            drive, None, ttl=0, allowlist_ttl=0, admin_email=admin_email, lists=self._only_folder
        )

    def _handed(self) -> tuple[Mapping[str, str], Any]:
        one = current_opening.get()
        return (one.items, self._sender_lists()[1]) if one is not None else ({}, frozenset())

    def _only_folder(self) -> tuple[Mapping[str, str], Any]:
        one = current_opening.get()
        if one is None or one.folder is None:
            return {}, frozenset()
        return {one.folder: FOLDER_MIME}, self._sender_lists()[1]

    def assert_in_scope(
        self, file_id: str, *, allow_root: bool = True, ref: FileRef | None = None
    ) -> FileRef:
        # `allow_root` is about protecting an item from being renamed or trashed. Neither is
        # offered through a handoff.
        one = current_opening.get()
        if one is None or file_id not in one.items:
            raise OutOfScopeError(file_id)
        found = super().assert_in_scope(file_id, ref=ref)
        if found.is_folder or found.mime_type == SHORTCUT_MIME:
            raise OutOfScopeError(file_id)
        if file_id in one.picked:
            kept_out = set(self._sender_lists()[1])
            if kept_out and kept_out & set(self.chain_ids(found)[0]):
                raise OutOfScopeError(file_id)
        elif not self.sender.is_in_scope(file_id, ref=found):
            raise OutOfScopeError(file_id)
        if one.folder is not None and not self._folder.is_in_scope(file_id, ref=found):
            raise OutOfScopeError(file_id)
        return found


class _Marked:
    """The Drive client of this module's service. It asks for each file's version together
    with what the service asks for, so what is written down is what that very answer said."""

    def __init__(self, drive: DriveClient) -> None:
        self._drive = drive

    def __getattr__(self, name: str) -> Any:
        return getattr(self._drive, name)

    @staticmethod
    def _see(data: dict[str, Any]) -> dict[str, Any]:
        one = current_opening.get()
        if one is not None and "modifiedTime" in data:
            one.seen[str(data.get("id"))] = mark(data)
        return data

    def get_file(self, file_id: str, fields: str) -> dict[str, Any]:
        return self._see(self._drive.get_file(file_id, fields + _MARKS))

    def update(
        self,
        file_id: str,
        metadata: dict[str, Any] | None,
        content: bytes | None,
        content_mime: str | None,
        fields: str,
    ) -> dict[str, Any]:
        one = current_opening.get()
        if one is None:
            raise OutOfScopeError(file_id)
        if one.before_write is not None:
            one.before_write(one.seen.get(file_id, {"revision": "", "checksum": ""}))
        return self._see(
            self._drive.update(file_id, metadata, content, content_mime, fields + _MARKS)
        )


Gate = Callable[[Callable[[], tuple[list[str], bool]], str | None], None]


class HandedFiles:
    """The two things that can be done with a handed file."""

    def __init__(self, drive: DriveClient, settings: Settings, sender_lists: Lists) -> None:
        self.guard = HandoffGuard(
            drive,
            sender_lists,
            root_folder_id=settings.root_folder_id,
            admin_email=settings.owner_email,
        )
        self.drive = drive
        # What another person's assistant writes is stamped with that person, as in a share.
        self.service = DriveService(
            _Marked(drive),
            self.guard,
            settings,
            writer=lambda: current_guest.get(),
        )
        self.service.write_gate = self._gate
        # Refuses a write to what another of the person's own assistants has checked out
        # (tools/checkouts.py). server.py sets it.
        self.held_by_others: Gate | None = None

    def _gate(self, ids: Callable[[], tuple[list[str], bool]], inside: str | None) -> None:
        one = current_opening.get()
        # A checkout is between one person's own assistants, as for any other write.
        if self.held_by_others is not None and one is not None and one.guest is None:
            self.held_by_others(ids, inside)

    def reaches(self, one: Opening, file_id: str) -> bool:
        """Whether the sender may hand this file over now."""
        with opening(one):
            try:
                self.guard.assert_in_scope(file_id)
            except ForbiddenError:
                return False
            return True

    def on_list(self, email: str, file_id: str) -> bool:
        """Whether this is on the person's Allowed list, whatever kind of item it is."""
        with opening(Opening(email, None, {})):
            return self.guard.sender.is_in_scope(file_id)

    def read(self, one: Opening, file_id: str, offset: int) -> dict[str, Any]:
        with opening(one):
            return self.service.read_file(file_id, offset=offset)

    def edit(self, one: Opening, file_id: str, content: str) -> dict[str, str]:
        """Writes the file. Answers its new mark."""
        with opening(one):
            self.service.update_file_content(file_id, content)
        return one.seen[file_id]

    def marks(self, email: str, ids: list[str]) -> dict[str, dict[str, Any] | str | None]:
        """What Drive says about each file now: its name, kind and version, None when it is
        gone or in the trash, or why it could not be asked."""
        out: dict[str, dict[str, Any] | str | None] = {}
        with acting_as(email):
            try:
                found = get_files_from(self.drive, ids, MARK_FIELDS)
            except Exception:  # noqa: BLE001 - said in the report
                found = dict.fromkeys(ids, RuntimeError())
        for file_id in ids:
            meta = found.get(file_id)
            if meta is None or (isinstance(meta, dict) and meta.get("trashed")):
                out[file_id] = None
            elif isinstance(meta, dict):
                out[file_id] = {
                    "name": str(meta.get("name") or ""),
                    "mime": str(meta.get("mimeType") or ""),
                    **mark(meta),
                }
            else:
                out[file_id] = "Google Drive did not answer."
        return out
