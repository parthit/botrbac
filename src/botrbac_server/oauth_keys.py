"""Where the OAuth server keeps each record in the store: the key for a token, a code, a
grant's side values (role, name, switches, last use), and how the switches are written
down. Names and formats only; `mcp_oauth.py` decides when each is read and written."""

import hashlib
import json
from collections.abc import Callable
from typing import NamedTuple

from .policy import FEATURES, feature_default


def _at_key(digest: str) -> str:
    return f"oauth:at:{digest}"


def _rt_key(digest: str) -> str:
    return f"oauth:rt:{digest}"


def _code_key(digest: str) -> str:
    return f"oauth:code:{digest}"


def _retired_key(digest: str) -> str:
    return f"oauth:rtused:{digest}"


def _role_key(grant_id: str) -> str:
    return f"oauth:role:{grant_id}"


def _chosen_key(grant_id: str) -> str:
    """Set once the owner picked a role for an app from before roles existed."""
    return f"oauth:rolechosen:{grant_id}"


def _pinned_key(grant_id: str) -> str:
    """Set when the role of an app from before roles existed was written down for it."""
    return f"oauth:rolepinned:{grant_id}"


def _features_key(grant_id: str) -> str:
    """Parts of the connection the owner switched on or off for this app (policy.FEATURES).
    Missing means everything stays on, as for every app connected before the switches."""
    return f"oauth:features:{grant_id}"


def _features_json(features: dict[str, bool]) -> str:
    return json.dumps(
        {name: bool(features.get(name, feature_default(name))) for name in FEATURES},
        sort_keys=True,
    )


def _features_from(raw: str | None, saved_before: bool = False) -> dict[str, bool]:
    """The saved switches as `features_of` reads them: a missing part has its default
    (policy.FEATURE_DEFAULTS: on, except acting on X), unreadable is all off. A missing
    record has the defaults only for an app whose switches were never written down
    (`saved_before` False, from before the switches existed); for any other it was
    deleted, and every part is off."""
    if raw is None:
        if saved_before:
            return {name: False for name in FEATURES}
        return {name: feature_default(name) for name in FEATURES}
    try:
        saved = json.loads(raw)
    except (TypeError, ValueError):
        saved = None
    if not isinstance(saved, dict):
        return {name: False for name in FEATURES}
    return {
        name: saved[name] is True if name in saved else feature_default(name) for name in FEATURES
    }


def _org_key(grant_id: str) -> str:
    """The organization its owner assigned this connection to (orgs.py `pointer`)."""
    return f"oauth:org:{grant_id}"


def _hours_key(grant_id: str) -> str:
    """When the owner lets this app use what it has (hours.py). Missing means any time,
    unless the grant says hours were saved (`hours_saved`): then everything is closed."""
    return f"oauth:hours:{grant_id}"


def _label_key(grant_id: str) -> str:
    """The owner's own name for a connection. A side key, like the role, so a token refresh
    rewriting the grant record never loses it."""
    return f"oauth:label:{grant_id}"


def _seen_key(grant_id: str) -> str:
    return f"oauth:seen:{grant_id}"


class _SideValues(NamedTuple):
    """What `McpOAuth.list_grants` reads beside each grant. The fields are read by name,
    and `_side_reads` builds its keys from the same names, so the two cannot drift."""

    label: str | None
    seen: str | None
    role: str | None
    chosen: str | None
    pinned: str | None
    features: str | None
    hours: str | None
    org: str | None


_SIDE_KEYS: dict[str, Callable[[str], str]] = {
    "label": _label_key,
    "seen": _seen_key,
    "role": _role_key,
    "chosen": _chosen_key,
    "pinned": _pinned_key,
    "features": _features_key,
    "hours": _hours_key,
    "org": _org_key,
}
if tuple(_SIDE_KEYS) != _SideValues._fields:  # checked once, at import
    raise RuntimeError("_SIDE_KEYS must name exactly the fields of _SideValues")


def _side_reads(grant_id: str) -> list[tuple[str, str | None]]:
    """The store reads for one grant's side keys, in `_SideValues` field order."""
    return [(_SIDE_KEYS[name](grant_id), None) for name in _SideValues._fields]


# How many connections are read, with their side keys, per round trip.
_LIST_BATCH = 100


def _of_key(email: str) -> str:
    """The ids of one account's connections, for showing them (McpOAuth._listed)."""
    return f"oauth:of:{email}"


# In that hash beside the ids: it has every connection the account had when it was written.
_LISTED_ALL = "*"
# And this one that an app of the account asked for events at a web address (events/). Pages
# read this list anyway, so an account without any costs them nothing more.
_USES_EVENTS = "*events"


def _bounce_key(digest: str) -> str:
    return f"oauth:bounce:{digest}"


def _code_used_key(digest: str) -> str:
    return f"oauth:codeused:{digest}"


def _revoked_key(grant_id: str) -> str:
    return f"oauth:revoked:{grant_id}"


def _ended_all_key(email: str) -> str:
    """Changes each time a person presses Disconnect all (McpOAuth.before_allow).
    Kept for REFRESH_TTL, far longer than the session an open Allow page needs."""
    return f"oauth:endedall:{email}"


def _wag_tenant_key(tenant: str) -> str:
    """Which trusted issuer (grant id) an `aud_tenant` belongs to."""
    return f"oauth:wagtenant:{hashlib.sha256(tenant.encode()).hexdigest()}"
