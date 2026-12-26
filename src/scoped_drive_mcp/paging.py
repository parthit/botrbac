"""Page tokens for the list and search tools.

A token says one thing: how many items of this exact listing the caller has already been
given. It carries no upstream cursor (Google's, Microsoft's or Notion's), so it cannot
point a request anywhere. Every page runs the same code as the first page, with the same
allowlist and role checks, and then skips what was already returned.

A token is tied to the tool, to who is calling, and to the listing (the folder, the
query, the other person's email). It is signed, so one that was edited, made up, or
issued for another caller or another listing is refused as invalid input. A token is
never a way to see more than a first call would show.
"""

import base64
import binascii
import hashlib
import hmac
import json
import secrets

from .auth import current_principal
from .scope import InvalidInputError

# Replaced by `configure` when the app starts. A process that never calls it (tests, a
# script) gets a key of its own: its tokens work until it exits.
_key = secrets.token_bytes(32)

# The furthest a listing can be paged. Each page reads the listing again from its start,
# so this bounds the work one call can ask for.
MAX_OFFSET = 5000
_MAX_TOKEN_CHARS = 512
NOT_VALID = (
    "page_token is not valid for this call. Use the next_page_token from the previous "
    "page of the same listing, with the same arguments, or omit it to start again."
)


def configure(secret: bytes | str | None) -> None:
    """Derive the signing key from a server secret, so tokens outlive one process.
    Derived, so the secret itself is never used for two things."""
    global _key
    if not secret:
        return
    raw = secret.encode() if isinstance(secret, str) else secret
    _key = hmac.new(raw, b"botrbac page token v1", hashlib.sha256).digest()


def _binding(tool: str, scope: tuple[object, ...]) -> str:
    """Who is asking, for which tool and which listing, as one digest."""
    principal = current_principal.get()
    who = (
        [
            principal.email or "",
            principal.grant_id or "",
            principal.token_name,
            str(principal.role),
            principal.agent_role or "",
        ]
        if principal
        else []
    )
    raw = json.dumps([tool, who, ["" if s is None else str(s) for s in scope]])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _sign(body: bytes) -> str:
    return hmac.new(_key, body, hashlib.sha256).hexdigest()[:40]


def next_token(tool: str, offset: int, *scope: object) -> str:
    """The token for the page that starts after `offset` items of this listing."""
    body = json.dumps({"o": int(offset), "b": _binding(tool, scope)}, separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return f"{encoded}.{_sign(encoded.encode())}"


def start_offset(tool: str, token: str | None, *scope: object) -> int:
    """How many items to skip: 0 without a token. A token that is malformed, forged, or
    was issued to another caller or for another listing raises InvalidInputError."""
    if token is None or token == "":
        return 0
    if not isinstance(token, str) or len(token) > _MAX_TOKEN_CHARS or "." not in token:
        raise InvalidInputError(NOT_VALID)
    encoded, _, signature = token.partition(".")
    if not hmac.compare_digest(_sign(encoded.encode()), signature):
        raise InvalidInputError(NOT_VALID)
    try:
        body = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise InvalidInputError(NOT_VALID) from None
    if not isinstance(body, dict):
        raise InvalidInputError(NOT_VALID)
    offset, binding = body.get("o"), body.get("b")
    if not isinstance(offset, int) or isinstance(offset, bool) or not isinstance(binding, str):
        raise InvalidInputError(NOT_VALID)
    if not hmac.compare_digest(binding, _binding(tool, scope)):
        raise InvalidInputError(NOT_VALID)
    if offset < 1 or offset > MAX_OFFSET:
        raise InvalidInputError(NOT_VALID)
    return offset


def add_next(
    result: dict[str, object],
    tool: str,
    offset: int,
    items_key: str,
    *scope: object,
    furthest: int = MAX_OFFSET,
) -> dict[str, object]:
    """Put `next_page_token` on a result that says more follows. Nothing is added when
    the listing ended, returned nothing, or would pass the furthest page. `furthest` is
    the furthest offset the tool itself accepts (a search stops sooner than a folder
    listing), so a token is never one that the next call refuses."""
    items = result.get(items_key)
    count = len(items) if isinstance(items, list) else 0
    if result.get("truncated") and count:
        following = offset + count
        if following <= min(furthest, MAX_OFFSET):
            result["next_page_token"] = next_token(tool, following, *scope)
        else:
            add_note(result, PAGED_TO_THE_END)
    return result


def add_note(result: dict[str, object], text: str) -> None:
    """Add `text` to the result's note, after any note it already has."""
    before = result.get("note")
    result["note"] = f"{before} {text}" if isinstance(before, str) and before else text


# Said when a listing has more but has been paged as far as it can go.
PAGED_TO_THE_END = (
    "More matches exist than can be paged through. Narrow the request (a more specific "
    "query, or a folder inside this one) to see the rest."
)


def window(
    text: str,
    result: dict[str, object],
    offset: int,
    limit: int,
    *,
    more: bool = False,
    furthest: int | None = None,
    rest: str | None = None,
) -> str:
    """The part of `text` from `offset`, at most `limit` characters. Marks the result
    truncated, with `next_offset`, when text follows that a later call can reach.
    `more` says the text handed in was itself cut short of the whole. `furthest` is the
    furthest offset the read tool accepts (`read_reach`): past it there is no
    `next_offset`, because the next call would refuse it, only a note: `rest`, which
    names the calling service's own tools (READ_TO_THE_END, for Drive, by default)."""
    end = offset + limit
    if offset:
        result["offset"] = offset
    if len(text) > end:
        result["truncated"] = True
        if furthest is None or end <= furthest:
            result["next_offset"] = end
        else:
            add_note(result, rest or READ_TO_THE_END)
    elif more:
        result["truncated"] = True
    if offset and offset >= len(text):
        result.setdefault("note", "offset is at or past the end of the readable text")
    return text[offset:end]


def part_length(text: str, start: int, limit: int) -> int:
    """How many characters to return from `start`: `limit`, or fewer so that a part with
    more after it ends at the end of a line (when one is in its second half)."""
    end = start + limit
    if len(text) <= end:
        return limit
    newline = text.rfind("\n", start + limit // 2, end)
    return newline + 1 - start if newline != -1 else limit


def read_window(offset: object, max_chars: object, cap: int) -> tuple[int, int]:
    """Validate a read tool's `offset` and `max_chars`: (offset, limit). The limit can
    only be lowered below the server's cap, and the offset has a furthest point."""
    if offset is None:
        offset = 0
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise InvalidInputError("offset must be a whole number, 0 or more")
    if offset > read_reach(cap):
        raise InvalidInputError(f"offset must be at most {read_reach(cap)}")
    if max_chars is None:
        return offset, cap
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 1:
        raise InvalidInputError("max_chars must be a whole number, 1 or more")
    return offset, min(max_chars, cap)


# How far past the first chunk a read can go, in multiples of the server's max_chars.
READ_REACH = 10


def read_reach(cap: int) -> int:
    """The furthest offset a read tool accepts, for a server whose max_chars is `cap`."""
    return READ_REACH * cap


# Said when a file has more text than can be reached by reading it in parts, one for
# each service, so the note names a tool that service has.
READ_TO_THE_END = (
    "The rest of this file is further than it can be read in parts. Use download_file "
    "with byte_offset for its bytes (export_file for a Google file)."
)
READ_TO_THE_END_ONEDRIVE = (
    "The rest of this file is further than it can be read in parts. Use download_file with "
    'service="onedrive" and byte_offset for its bytes.'
)
READ_TO_THE_END_NOTION = (
    "The rest of this page is further than it can be read in parts. Ask your human to "
    "open it in Notion."
)
