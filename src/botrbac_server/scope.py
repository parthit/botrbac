"""Scope guard: every file the server touches must be allowlisted or live under an
allowlisted folder.

The allowlist is what that person ticked in the dashboard. ROOT_FOLDER_ID is added
only for the admin (and for an unset actor, which single-tenant tests use).

Rules:
- A file is in scope if its own id is allowlisted, or if walking up its `parents`
  chain (with the bot's credentials) reaches an allowlisted id. If the walk stops
  because a parent is missing or not visible to the bot, the file is out of scope.
- Multiple parents: in scope if ANY parent chain reaches an allowlisted id. The bot
  can only see a file at all if the owner shared it (directly or through a folder),
  so this does not widen what Google already allows.
- The target file itself is always fetched fresh; only ancestor folders are cached
  (for `ttl` seconds), so a folder moved out of the tree drops out of scope once its
  cache entry expires. The allowlist is re-read every `allowlist_ttl` seconds
  (default 2), so a revoke takes effect within that time on every instance. Something let
  in holds at once: a refusal that a cached list decided is checked against the list read
  again, at most once per request (`assert_in_scope`).
- Trashed files and files Drive reports as missing are treated as out of scope.
  An allowlisted folder that is itself trashed does not keep its descendants in scope.
- The walk is breadth-first over all parents, tracks visited IDs (cycles) and is
  capped in depth and total lookups.
- Allowlisted items are in scope for reads and (if folders) as parents for creates,
  but callers pass `allow_root=False` for rename/trash so Grok cannot rename or
  trash something the owner granted. Trash also refuses a folder that is an ancestor
  of an allowlisted item (`assert_not_above_allowed`), since trashing a folder trashes
  what is inside it.
- Kept out: the owner can take one item out of an allowlisted folder while the folder
  stays on the list (`kept_out`). Such an item is out of scope, and it ends every walk
  that reaches it, so what is inside it is out of scope too. The nearest decision wins:
  an item allowlisted on its own below a kept-out folder is in scope. An id on both
  lists counts as kept out. Kept-out ids are read and cached with the allowlist.
- Shortcuts are ordinary files here: the guard never follows `shortcutDetails`.
- Search never forwards user-written Drive queries: the user text is escaped and
  placed into a fixed template restricted to folders in scope, and every result is
  re-checked with `assert_in_scope`.
"""

import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .auth import GUEST_PARTITION_SEP, current_actor
from .drive_client import FOLDER_MIME, DriveClient, DriveNotFoundError
from .request_memo import LIST_READ_AGAIN, first

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}\Z")
# Drive resolves these to a different item for each caller. They must never be stored
# on an access request: the owner would then be shown their own My Drive or app-data folder.
_DRIVE_ALIASES = frozenset({"root", "appDataFolder"})
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_INDIVIDUAL_SEARCH_PAGE_SIZE = 100
_INDIVIDUAL_SEARCH_MAX_PAGES = 10

REF_FIELDS = "id,parents,trashed,mimeType"
NOT_IN_SCOPE = "file not found or not shared with the assistant"
PROTECTED = "items the owner granted directly cannot be renamed or trashed"
HOLDS_PROTECTED = "this folder holds an item the owner granted directly, so it cannot be trashed"
HOLDS_KEPT_OUT = "this folder holds an item the owner keeps out of reach, so it cannot be trashed"
# Cache partitions (an actor, or an actor and a guest) a guard keeps; the least recently
# stored goes first. Each keeps at most max_folders + max_lookups folders.
MAX_PARTITIONS = 64


def _lru_put[K, V](cache: OrderedDict[K, V], key: K, value: V, limit: int) -> None:
    """Store `key` as the newest entry, dropping the oldest entries past `limit`."""
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


class ForbiddenError(Exception):
    """The request is not allowed (e.g. modifying an allowlisted item itself)."""


class OutOfScopeError(ForbiddenError):
    """The file is outside the allowlist. The owner can approve access to it."""

    def __init__(self, file_id: str, message: str = NOT_IN_SCOPE):
        super().__init__(message)
        self.file_id = file_id


TRASHED = (
    "this item is in the trash, so it cannot be used. Ask your human to restore it "
    "from the Google Drive trash if you need it"
)


class TrashedError(ForbiddenError):
    """The item is in the trash inside what the assistant may reach. No access request is
    filed for it: approving one would not bring it back."""

    def __init__(self, file_id: str):
        super().__init__(TRASHED)
        self.file_id = file_id


class InvalidInputError(ValueError):
    """A tool argument is malformed."""


def validate_drive_id(value: Any, what: str = "file_id") -> str:
    if isinstance(value, str) and value in _DRIVE_ALIASES:
        raise InvalidInputError(
            f"{what} must be a canonical Drive file id, not an alias such as 'root' "
            "or 'appDataFolder'"
        )
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise InvalidInputError(f"{what} must be a Google Drive ID (letters, digits, - and _)")
    return value


def escape_query_value(value: str) -> str:
    """Escape a string for use inside single quotes in a Drive `q` expression."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def clean_search_text(text: str) -> str:
    return escape_query_value(_CONTROL_CHARS.sub(" ", text).strip())


def parents_clause(folder_ids: Iterable[str]) -> str:
    return " or ".join(f"'{escape_query_value(fid)}' in parents" for fid in folder_ids)


def chunked(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


@dataclass(frozen=True)
class FileRef:
    id: str
    parents: tuple[str, ...]
    trashed: bool
    mime_type: str

    @property
    def is_folder(self) -> bool:
        return self.mime_type == FOLDER_MIME

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "FileRef":
        return cls(
            id=str(data["id"]),
            parents=tuple(str(p) for p in data.get("parents") or ()),
            trashed=bool(data.get("trashed", False)),
            mime_type=str(data.get("mimeType", "")),
        )


AllowlistSource = Callable[[], Mapping[str, str]]
# Ids that must not be renamed or trashed even though they are not in `allowed()`.
ProtectedSource = Callable[[], Collection[str]]
# The allowlist and the ids the owner took out of an allowlisted folder (store.KeptOut),
# from one read, so the two always belong together.
ListsSource = Callable[[], tuple[Mapping[str, str], Collection[str]]]


class ScopeGuard:
    def __init__(
        self,
        drive: DriveClient,
        root_folder_id: str | None = None,
        ttl: float = 60.0,
        *,
        allowlist: AllowlistSource | None = None,
        allowlist_ttl: float = 2.0,
        admin_email: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_depth: int = 64,
        max_lookups: int = 256,
        max_folders: int = 5000,
        parents_chunk_size: int = 40,
        partition: Callable[[], str] | None = None,
        lists: ListsSource | None = None,
    ):
        self.drive = drive
        # Which cache a call uses. Default: the actor. The guest guard partitions by
        # (owner, guest) too, since each guest may see a different part of the list.
        self._partition = partition
        self.root_id = root_folder_id
        self.ttl = ttl
        self.allowlist_source = allowlist
        # Used in place of `allowlist` when given: it also says what is kept out.
        self.lists_source = lists
        self.allowlist_ttl = allowlist_ttl
        self.admin_email = admin_email
        self._clock = clock
        self.max_depth = max_depth
        self.max_lookups = max_lookups
        self.max_folders = max_folders
        self.parents_chunk_size = parents_chunk_size
        self._protected: ProtectedSource | None = None
        self._with_root: Callable[[], bool] | None = None
        self._lock = threading.Lock()
        # Caches are partitioned by the actor email. An unset actor shares one cache so
        # single-tenant tests keep their current behavior. User A's allowlist must not
        # satisfy user B's scope check.
        # Each is bounded (MAX_PARTITIONS partitions, least recently stored out first), so a
        # warm instance that sees many people does not grow without end.
        self._ancestors: OrderedDict[str, OrderedDict[str, tuple[float, FileRef | None]]] = (
            OrderedDict()
        )
        self._folders: OrderedDict[
            str, tuple[float, tuple[frozenset[str], frozenset[str]], tuple[str, ...]]
        ] = OrderedDict()
        self._allowed: OrderedDict[str, tuple[float, dict[str, str], frozenset[str]]] = (
            OrderedDict()
        )
        self.max_partitions = MAX_PARTITIONS

    def partition_by(
        self,
        partition: Callable[[], str],
        *,
        protected: ProtectedSource | None = None,
        with_root: Callable[[], bool] | None = None,
    ) -> None:
        """Cache per `partition()` instead of per actor, for a guard whose allowlist
        source returns less for some calls (a named role sees part of the list, and an item
        can be open to one assistant only).

        `partition()` must return the actor itself when the call sees the whole list,
        and `actor|...` otherwise, so the actor's own changes clear every part.
        `protected` names ids that stay un-renamable and un-trashable for a call that
        reaches them through a folder: under a role, a file the owner allowed on its own
        is still protected when the role only lists the folder around it.
        `with_root()` says whether the admin's call reaches the deployment root although its
        partition is not the actor itself."""
        self._partition = partition
        self._with_root = with_root
        self._protected = protected

    def _who(self) -> str:
        if self._partition is not None:
            return self._partition()
        return current_actor.get() or ""

    def _owned_keys(self, cache: dict[str, Any]) -> list[str]:
        """Every cache key of the current actor: with partitions, all of its guests."""
        who = self._who()
        if self._partition is None:
            return [who]
        actor = current_actor.get() or ""
        prefix = actor + GUEST_PARTITION_SEP
        return [key for key in cache if key == who or key.startswith(prefix)]

    # ---- allowlist -----------------------------------------------------

    def _root_for_actor(self) -> str | None:
        """The deployment root, only for the admin.

        `ROOT_FOLDER_ID` is an extra folder on the admin's Drive. Other tenants must
        not inherit it. An unset actor is the admin (single-tenant tests and calls
        that have not entered the middleware). When no admin email was given, the
        root stays in scope so those tests keep working.
        """
        if not self.root_id:
            return None
        if self.admin_email is None:
            return self.root_id
        full = self._with_root is not None and self._with_root()
        who = (current_actor.get() or "") if full else self._who()
        if not who or who == self.admin_email:
            return self.root_id
        return None

    def root_to_protect(self) -> str | None:
        """The deployment root when the caller is the admin, whatever partition the call
        runs in. Under a named role the root is not added to what the role reaches
        (`_root_for_actor` goes by the partition), but a role only narrows: the admin's
        root stays protected from rename and trash there too."""
        if not self.root_id:
            return None
        if self.admin_email is None:
            return self.root_id
        actor = current_actor.get() or ""
        return self.root_id if not actor or actor == self.admin_email else None

    def allowed(self) -> dict[str, str]:
        """Allowlisted id -> mime type, plus the admin's ROOT_FOLDER_ID, cached. An id
        that is also kept out is left out: it gives no access."""
        return self._lists()[0]

    def kept_out(self) -> frozenset[str]:
        """Ids the owner took out of an allowlisted folder, cached with the allowlist."""
        return self._lists()[1]

    def _lists(self) -> tuple[dict[str, str], frozenset[str]]:
        return self._kept_lists() or self._read_lists()

    def _kept_lists(self) -> tuple[dict[str, str], frozenset[str]] | None:
        """The lists as this instance read them a moment ago, if it did."""
        with self._lock:
            cached = self._allowed.get(self._who())
            if cached is not None and cached[0] > self._clock():
                return cached[1], cached[2]
        return None

    def _read_lists(self) -> tuple[dict[str, str], frozenset[str]]:
        who = self._who()
        now = self._clock()
        items: dict[str, str] = {}
        out: frozenset[str] = frozenset()
        if self.lists_source is not None:
            listed, kept = self.lists_source()
            items.update(listed)
            out = frozenset(kept)
        elif self.allowlist_source is not None:
            items.update(self.allowlist_source())
        root = self._root_for_actor()
        if root:
            items[root] = FOLDER_MIME
        for file_id in out:
            items.pop(file_id, None)
        with self._lock:
            _lru_put(
                self._allowed, who, (now + self.allowlist_ttl, items, out), self.max_partitions
            )
        return items, out

    def invalidate_allowlist(self) -> None:
        with self._lock:
            for key in self._owned_keys(self._allowed):
                self._allowed.pop(key, None)
            for key in self._owned_keys(self._folders):
                self._folders.pop(key, None)
            for key in self._owned_keys(self._ancestors):
                self._forget_unseen(key)

    def _forget_unseen(self, who: str) -> None:
        """Under the lock: drop the folders this sign-in could not see. Allowing an item can
        be what makes the folders around it visible."""
        folders = self._ancestors.get(who, OrderedDict())
        for folder_id in [key for key, (_, ref) in folders.items() if ref is None]:
            del folders[folder_id]

    def default_parent(self) -> str | None:
        """Where creates go without a parent_id: the admin's root, else the only folder."""
        root = self._root_for_actor()
        if root:
            return root
        folders = [fid for fid, mime in self.allowed().items() if mime == FOLDER_MIME]
        return folders[0] if len(folders) == 1 else None

    # ---- lookups -------------------------------------------------------

    def _fetch(self, file_id: str) -> FileRef | None:
        try:
            data = self.drive.get_file(file_id, fields=REF_FIELDS)
        except DriveNotFoundError:
            return None
        return FileRef.from_api(data)

    def _ancestor(self, folder_id: str) -> FileRef | None:
        who = self._who()
        now = self._clock()
        with self._lock:
            cached = self._ancestors.get(who, OrderedDict()).get(folder_id)
            if cached is not None and cached[0] > now:
                return cached[1]
        ref = self._fetch(folder_id)
        with self._lock:
            self._put_ancestor(who, folder_id, (now + self.ttl, ref))
        return ref

    def _put_ancestor(self, who: str, folder_id: str, entry: tuple[float, FileRef | None]) -> None:
        """Under the lock: cache one folder, within the partition and folder bounds."""
        bucket = self._ancestors.get(who)
        if bucket is None:
            bucket = OrderedDict()
        _lru_put(self._ancestors, who, bucket, self.max_partitions)
        _lru_put(bucket, folder_id, entry, self.max_folders + self.max_lookups)

    def remember(self, ref: FileRef) -> None:
        """Seed the ancestor cache with a folder we just saw from Drive."""
        if ref.is_folder:
            with self._lock:
                self._put_ancestor(self._who(), ref.id, (self._clock() + self.ttl, ref))

    def invalidate(self, file_id: str | None = None) -> None:
        with self._lock:
            if file_id is not None:
                for key in self._owned_keys(self._ancestors):
                    self._ancestors.get(key, OrderedDict()).pop(file_id, None)
            for key in self._owned_keys(self._folders):
                self._folders.pop(key, None)

    def resolve(self, file_id: str) -> FileRef:
        """Fetch a file fresh (never cached). Missing files are reported as out of scope."""
        validate_drive_id(file_id)
        ref = self._fetch(file_id)
        if ref is None:
            raise OutOfScopeError(file_id)
        return ref

    def chain_above(self, folder_id: str) -> tuple[list[str], bool]:
        """`chain_ids` for a folder known only by id (the parent of a new file)."""
        folder = self._ancestor(folder_id)
        return self.chain_ids(folder) if folder is not None else ([], True)

    def chain_ids(self, ref: FileRef) -> tuple[list[str], bool]:
        """The ids of the folders above an item, nearest first, as far up as this sign-in
        can see, and whether that is all of them. The walk is bounded like the scope
        walk; False means it stopped early, so a folder further up may be missing. For
        checkouts: a hold on a folder covers what is in it."""
        seen = {ref.id}
        chain: list[str] = []
        frontier = list(ref.parents)
        lookups = 0
        for _depth in range(self.max_depth):
            next_frontier: list[str] = []
            for parent_id in frontier:
                if parent_id in seen:
                    continue
                seen.add(parent_id)
                chain.append(parent_id)
                lookups += 1
                if lookups > self.max_lookups:
                    return chain, False
                parent = self._ancestor(parent_id)
                if parent is not None and parent.id == parent_id:
                    next_frontier.extend(parent.parents)
            frontier = [item for item in next_frontier if item not in seen]
            if not frontier:
                return chain, True
        return chain, False

    # ---- scope checks --------------------------------------------------

    def _reaches_allowed(
        self,
        ref: FileRef,
        allowed: Mapping[str, str],
        kept_out: Collection[str],
        *,
        through_trash: bool = False,
    ) -> bool:
        """`through_trash` also walks through trashed folders (and trashed allowlisted
        anchors). Only for telling a trashed in-scope item from one outside the scope;
        it never grants access. A kept-out id ends its chain, in either mode."""
        if ref.id in kept_out:
            return False
        if ref.id in allowed:
            return True
        visited = {ref.id}
        frontier = list(ref.parents)
        lookups = 0
        for _depth in range(self.max_depth):
            if not frontier:
                return False
            next_frontier: list[str] = []
            for parent_id in frontier:
                if parent_id in visited:
                    continue
                visited.add(parent_id)
                if parent_id in kept_out:
                    # Taken out of the folder above it, with everything inside it.
                    continue
                if parent_id in allowed:
                    if through_trash or not self._allowlisted_anchor_unusable(parent_id):
                        return True
                    continue
                lookups += 1
                if lookups > self.max_lookups:
                    return False
                parent = self._ancestor(parent_id)
                if parent is None or parent.id != parent_id:
                    continue
                if parent.trashed and not through_trash:
                    continue
                next_frontier.extend(parent.parents)
            frontier = next_frontier
        return False

    def _allowlisted_anchor_unusable(self, file_id: str) -> bool:
        """Whether an allowlisted ancestor must not grant scope.

        A trashed allowlisted folder (or an id Drive rewrites to something else) does not
        cover descendants. If the bot cannot see the folder at all, the allowlisted id
        still counts: the owner chose it, and a missing lookup is not evidence it is trashed.
        """
        ref = self._ancestor(file_id)
        if ref is None:
            return False
        return ref.trashed or ref.id != file_id

    def parent_in_scope(self, parent_id: str) -> bool:
        """Whether a folder id may be shown to the assistant (it is allowed or inside an
        allowed item). Ids outside the scope would leak the owner's folder structure."""
        allowed, kept_out = self._lists()
        if parent_id in kept_out:
            return False
        if parent_id in allowed:
            # Same rule as the scope walk: a trashed allowlisted folder, or an id Drive
            # rewrites to a different item, must not be shown as an in-scope parent.
            return not self._allowlisted_anchor_unusable(parent_id)
        ref = self._ancestor(parent_id)
        if ref is None or ref.trashed or ref.id != parent_id:
            return False
        return self._reaches_allowed(ref, allowed, kept_out)

    def assert_in_scope(
        self, file_id: str, *, allow_root: bool = True, ref: FileRef | None = None
    ) -> FileRef:
        """Return the file's FileRef, or raise if it is outside the allowlist.

        `allow_root=False` additionally refuses allowlisted items themselves (used for
        rename/trash).

        A cached list may be from before the person's yes on another instance, so a refusal
        it decides is checked once more with the list as it is now. That costs a refused
        call the one read an empty cache would have cost it, and an allowed call nothing."""
        validate_drive_id(file_id)
        if ref is None:
            ref = self.resolve(file_id)
        if ref.id != file_id:
            # Drive aliases such as "root" resolve to a different item for the bot than
            # for the owner. Report the canonical id so an access request is not filed
            # under the alias (which the owner would load as their own My Drive).
            raise OutOfScopeError(ref.id)
        kept = self._kept_lists()
        if kept is None:
            return self._decide(ref, self._read_lists(), allow_root)
        try:
            return self._decide(ref, kept, allow_root)
        except OutOfScopeError:
            who = self._who()
            if not first((LIST_READ_AGAIN, id(self), who)):
                raise
            now = self._read_lists()
            if now == kept:
                raise
            with self._lock:
                self._forget_unseen(who)
        return self._decide(ref, now, allow_root)

    def _decide(
        self, ref: FileRef, lists: tuple[dict[str, str], frozenset[str]], allow_root: bool
    ) -> FileRef:
        """`assert_in_scope` by these lists."""
        file_id = ref.id
        allowed, kept_out = lists
        if ref.id in kept_out:
            # Taken out of an allowed folder: the same answer as any item outside the list.
            raise OutOfScopeError(file_id)
        if ref.trashed:
            # In the trash inside the scope: say so, instead of filing a request nobody
            # can approve. Outside the scope it stays "not found or not shared".
            if self._reaches_allowed(ref, allowed, kept_out, through_trash=True):
                raise TrashedError(file_id)
            raise OutOfScopeError(file_id)
        if ref.id in allowed:
            if not allow_root:
                raise ForbiddenError(PROTECTED)
            return ref
        if not self._reaches_allowed(ref, allowed, kept_out):
            raise OutOfScopeError(file_id)
        if not allow_root and self._protected is not None and ref.id in self._protected():
            raise ForbiddenError(PROTECTED)
        if not allow_root and ref.id == self.root_to_protect():
            raise ForbiddenError(PROTECTED)
        return ref

    def assert_not_above_allowed(self, folder_id: str) -> None:
        """Refuse when `folder_id` is an ancestor of an allowlisted item (trash guard).

        Trashing a folder trashes everything below it, so a folder that holds an item the
        owner granted directly is protected like that item. Each allowlisted item's parent
        chain is walked up (the item fetched fresh, its ancestors through the folder
        cache), with the same depth and lookup caps as the scope walk. A walk that hits a
        cap refuses (fails closed). A parent the signed-in account cannot see ends that
        chain, as it does in the scope walk: nothing above it can be known."""
        validate_drive_id(folder_id)
        # Under a named role allowed() is only the role's items, and it never holds what is
        # open to another assistant only. But that only narrows:
        # an item the owner allowed on its own (or the admin's root) is protected too.
        items = set(self.allowed())
        if self._protected is not None:
            items |= set(self._protected())
        root = self.root_to_protect()
        if root:
            items.add(root)
        if folder_id in items:
            raise ForbiddenError(PROTECTED)
        # A kept-out item is not the assistant's to trash either, alone or with its folder.
        kept_out = self.kept_out() - items
        # Folders whose whole ancestry is known not to contain folder_id.
        cleared: set[str] = set()
        for item_id in sorted(items | kept_out):
            ref = self._fetch(item_id)
            if ref is None or ref.trashed or ref.id != item_id:
                continue
            if self._chain_may_reach(ref, folder_id, cleared):
                raise ForbiddenError(HOLDS_KEPT_OUT if item_id in kept_out else HOLDS_PROTECTED)

    def _chain_may_reach(self, ref: FileRef, target: str, cleared: set[str]) -> bool:
        """True if walking up from `ref` reaches `target`, or the walk hit a cap."""
        visited = {ref.id}
        frontier = list(ref.parents)
        lookups = 0
        for _depth in range(self.max_depth):
            if not frontier:
                cleared.update(visited)
                return False
            next_frontier: list[str] = []
            for parent_id in frontier:
                if parent_id == target:
                    return True
                if parent_id in visited or parent_id in cleared:
                    continue
                visited.add(parent_id)
                lookups += 1
                if lookups > self.max_lookups:
                    return True
                parent = self._ancestor(parent_id)
                # Trashed folders are walked through: what is above them still counts.
                if parent is None or parent.id != parent_id:
                    continue
                next_frontier.extend(parent.parents)
            frontier = next_frontier
        if frontier:
            return True
        cleared.update(visited)
        return False

    def is_in_scope(self, file_id: str, *, ref: FileRef | None = None, fresh: bool = False) -> bool:
        """For filters and hints, by the lists as cached. `fresh` is for a check that decides
        whether to refuse: it takes the second look `assert_in_scope` takes."""
        try:
            if fresh:
                self.assert_in_scope(file_id, ref=ref)
            else:
                validate_drive_id(file_id)
                found = ref or self.resolve(file_id)
                if found.id != file_id:
                    return False
                self._decide(found, self._lists(), True)
        except (ForbiddenError, InvalidInputError):
            return False
        return True

    def assert_parent_in_scope(self, parent_id: str) -> FileRef:
        """A create/upload target: must be an in-scope, non-trashed folder (allowlisted ok)."""
        validate_drive_id(parent_id, "parent_id")
        ref = self.assert_in_scope(parent_id, allow_root=True)
        if not ref.is_folder:
            raise InvalidInputError("parent_id must be a folder")
        return ref

    # ---- folder tree and search ---------------------------------------

    def folders_in_scope(self) -> tuple[str, ...]:
        """All non-trashed folders under allowlisted folders (included), BFS, cached for `ttl`."""
        who = self._who()
        allowed, kept_out = self._lists()
        roots = [fid for fid, mime in allowed.items() if mime in (FOLDER_MIME, "")]
        key = (frozenset(roots), kept_out)
        now = self._clock()
        with self._lock:
            cached = self._folders.get(who)
            if cached is not None and cached[0] > now and cached[1] == key:
                return cached[2]

        live_roots: list[str] = []
        for fid in roots:
            if len(live_roots) >= self.max_folders:
                break
            ref = self._ancestor(fid)
            # A trashed allowlisted folder is not a search root. An id the bot cannot
            # see is kept: we cannot tell whether it is trashed.
            if ref is not None and (ref.trashed or ref.id != fid or not ref.is_folder):
                continue
            live_roots.append(fid)
        seen: dict[str, None] = dict.fromkeys(live_roots)
        level = list(live_roots)
        while level and len(seen) < self.max_folders:
            next_level: list[str] = []
            for group in chunked(level, self.parents_chunk_size):
                if len(seen) >= self.max_folders:
                    break
                q = f"mimeType='{FOLDER_MIME}' and trashed=false and ({parents_clause(group)})"
                page_token: str | None = None
                while len(seen) < self.max_folders:
                    resp = self.drive.list_files(
                        q, fields=REF_FIELDS, page_size=1000, page_token=page_token
                    )
                    for item in resp.get("files", []):
                        if len(seen) >= self.max_folders:
                            break
                        ref = FileRef.from_api(item)
                        if ref.id in seen or not ref.is_folder or ref.trashed:
                            continue
                        if ref.id in kept_out:
                            # Not searched, and nothing below it is reached through it.
                            continue
                        if not any(p in seen for p in ref.parents):
                            continue
                        seen[ref.id] = None
                        next_level.append(ref.id)
                        self.remember(ref)
                    page_token = resp.get("nextPageToken")
                    if not page_token or len(seen) >= self.max_folders:
                        break
            level = next_level

        folders = tuple(seen)
        with self._lock:
            _lru_put(self._folders, who, (now + self.ttl, key, folders), self.max_partitions)
        return folders

    def folder_cap_reached(self) -> bool:
        """Whether folders_in_scope stopped at `max_folders`: a search then misses what is
        in the folders past it."""
        return len(self.folders_in_scope()) >= self.max_folders

    def individual_files(self) -> set[str]:
        """Allowlisted ids that are not folders (searched separately)."""
        return {fid for fid, mime in self.allowed().items() if mime not in (FOLDER_MIME, "")}

    def search_queries(self, text: str) -> list[str]:
        """Build the fixed-template Drive queries for a user search string."""
        term = clean_search_text(text)
        match = f"(fullText contains '{term}' or name contains '{term}')"
        folders = list(self.folders_in_scope())
        return [
            f"trashed=false and {match} and ({parents_clause(group)})"
            for group in chunked(folders, self.parents_chunk_size)
        ]

    def individual_query(self, text: str) -> str:
        """Query for individually allowlisted files. Drive's `q` cannot filter by id, so
        this is not parent-restricted; results are only accepted if their id is one of
        the individually allowlisted files."""
        term = clean_search_text(text)
        return f"trashed=false and (fullText contains '{term}' or name contains '{term}')"

    def search(self, text: str, max_results: int, fields: str) -> list[dict[str, Any]]:
        all_fields = ",".join(dict.fromkeys([*REF_FIELDS.split(","), *fields.split(",")]))
        results: list[dict[str, Any]] = []
        seen: set[str] = set()

        def collect(
            q: str,
            accept: Callable[[FileRef], bool],
            max_pages: int,
            *,
            page_size: int | None = None,
        ) -> None:
            size = min(100, max_results) if page_size is None else page_size
            page_token: str | None = None
            pages = 0
            while len(results) < max_results and pages < max_pages:
                pages += 1
                resp = self.drive.list_files(
                    q, fields=all_fields, page_size=size, page_token=page_token
                )
                for item in resp.get("files", []):
                    if "id" not in item:
                        continue
                    ref = FileRef.from_api(item)
                    if ref.id in seen or not accept(ref):
                        continue
                    if not self.is_in_scope(ref.id, ref=ref):
                        continue
                    seen.add(ref.id)
                    results.append(item)
                    if len(results) >= max_results:
                        return
                page_token = resp.get("nextPageToken")
                if not page_token:
                    return

        for q in self.search_queries(text):
            collect(q, lambda _ref: True, max_pages=50)
            if len(results) >= max_results:
                return results

        individual = self.individual_files()
        if individual:
            # Parent-scoped queries can use a small page, because those hits are in
            # scope. This query is not: most hits are unrelated Drive files, so a small
            # max_results must not shrink the page, and a large allowlist must not skip
            # the scan.
            collect(
                self.individual_query(text),
                lambda ref: ref.id in individual,
                max_pages=_INDIVIDUAL_SEARCH_MAX_PAGES,
                page_size=_INDIVIDUAL_SEARCH_PAGE_SIZE,
            )
        return results
