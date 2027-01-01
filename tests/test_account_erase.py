"""Deleting everything stored for one person (account_erase.py).

`SHARED` and `OWN` hold one record of every kind the code writes. A test compares them with
the kinds found in the source, so a new kind of record fails here until it is added, and
once added it must be gone after an erase.
"""

import hashlib
import json

import pytest
from cryptography.fernet import Fernet

from botrbac_server.account_erase import HELD_FILES, erase_account, erase_records
from botrbac_server.auth import current_actor
from botrbac_server.bridge import Mailbox, MailboxError, as_assistant, attachments, mail
from botrbac_server.bridge.attachments import AttachmentRights, give_back_held
from botrbac_server.bridge.common import counted_as
from botrbac_server.ratelimit import AccountLimiter
from botrbac_server.server import build_app
from botrbac_server.store import MemoryStore, SignedStore, TenantDirectory
from tests.conftest import EVE, OWNER_EMAIL, make_settings
from tests.dash import client, csrf, login, post
from tests.mail import SENDER, self_pair
from tests.store_families import written_families
from tests.terminal_helpers import connect_terminal

CAROL = "carol@example.com"
KEY = Fernet.generate_key().decode()


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# Kinds kept in the person's own store: under `u:{email}:`, or at the root for the admin.
# Where a record sits there is all that matters, so each only needs one key.
OWN = {
    "teamwork:used",
    "api_key_calls:*",
    "api_key_endpoints",
    "api_key_notes",
    "api_keys",
    "delete:unconfirmed",
    "dropdeny:*",
    "drops:folder",
    "drops:index",
    "drops:off",
    "drops:outgoing:*",
    "drops:part:*",
    "drops:pending",
    "drops:saving:*",
    "drops:sent:*",
    "drops:trusted",
    "drops:upload:*",
    "events:log",
    "events:once:*",
    "events:seen",
    "events:subs",
    "files_hidden",
    "first_read_seen:*",
    "first_reads",
    "gmail:drafts:*",
    "google_calendar:events:*",
    "outlook:drafts:*",
    "outlook:events:*",
    "guestdeny:*",
    "inbox:read",
    "items:adding",
    "items:index",
    "items:log",
    "items:log:other",
    "items:value:*",
    "notify:requests",
    "notify:requests:sent",
    "once:vault:*",
    "handoffs:used",
    "handoffs:lists",
    "limits",
    "limits:any",
    "limits:n:*",
    "peer_requests:lock:*",
    "peer_requests:open:*",
    "peer_requests:rate:*",
    "peerreq:*",
    "push:sent",
    "push:sent:paired",
    "push:subs",
    "push:tried",
    "push:tried:paired",
    "req:*",
    "req:denied-cleared:*",
    "req:denied:*",
    "req:pending:*",
    "requests:index",
    "requests:pending",
    "requests:pending_ready",
    "rl:vault:*",
    "rl:vaultapp:*",
    "rl:vaultsave:*",
    "setup:*",
    "clocks",
    "monitors",
    "tasks:index",
    "tasks:item:*",
    "tasks:settings",
    "vault:gmail_token",
    "vault:google_calendar_token",
    "vault:notion_token",
    "vault:onedrive_token",
    "vault:outlook_calendar_token",
    "vault:outlook_token",
    "vault:owner_ended",
    "vault:owner_refresh_token",
    "vault:twitter_token",
    # Written through a helper whose key the source reader cannot follow.
    "agent_roles",
    "agent_roles:shared",
    "allowlist",
    "activity",
    "activity:changes",
    "ext_allowlist",
    "gmail_allowlist",
    "google_calendar_allowlist",
    "notion_allowlist",
    "onedrive_allowlist",
    "outlook_allowlist",
    "outlook_calendar_allowlist",
    "twitter_actions",
    "twitter_allowlist",
    "vault:gmail_epoch",
    "vault:google_calendar_epoch",
    "vault:notion_epoch",
    "vault:onedrive_epoch",
    "vault:outlook_calendar_epoch",
    "vault:outlook_epoch",
    "vault:twitter_epoch",
}

# Kinds that are not about a person. Nothing of one person's is in them.
SERVER = {
    "drops:blob:swept": "when the last sweep ran",
    "drops:blob:by:*": "a digest and a count that expire (see _KEPT_COUNTERS)",
    "meta:key_rotation": "how far a key change got",
    "meta:events:daily": "that the once-a-day clean-up ran, for a day",
    "site:notice": "the admin's notice to everyone",
    "metrics:*": "counts per hour",
    "metrics:job:*": "when each daily job ran",
    "oauth:bounce:*": "a two-minute ticket with a redirect and no person in it",
    "oauth:wagjti:*": "a digest of a used assertion, until it expires",
    "oauth:wagjwks:*": "an identity provider's public keys",
    "oauth:wagjwksfailed:*": "as above",
    "oauth:wagjwksfetch:*": "as above",
    "rl:*": "rate-limit counters under a digest",
    "u:*": "the prefix of every person's own store",
}

# Written by something the source reader cannot name the key of, and the kinds it writes.
HELPERS = {
    "handoffs/shared.py:_change_work": "handoff:tasks:*",
    "agent_roles.py:_save_shared": "agent_roles:shared",
    "agent_roles.py:save": "agent_roles",
    "agent_roles.py:set_audience": "agent_roles",
    "apikeys/service.py:_ask": "api_key_endpoints",
    "apikeys/service.py:_remember": "api_key_endpoints",
    "apikeys/service.py:save_endpoint": "api_key_endpoints",
    "bridge/attachments.py:_add_bytes": "bridge:attbytes:*",
    "bridge/attachments.py:_charge_attachments": "bridge:attbytes:*",
    "bridge/attachments.py:_give_back": "bridge:attbytes:*",
    "bridge/mail.py:_deliver": "bridge:idem:*",
    "bridge/mail.py:_finish_idem": "bridge:idem:*",
    "bridge/mail.py:_push_once": "bridge:linkmsgs:*",
    "bridge/webhooks.py:_claim_wake": "bridge:woke:*",
    # monitors.py uses these two for "monitors".
    "clocks.py:_add": "clocks",
    "clocks.py:_change": "clocks",
    "drops.py:begin": "drops:upload:*",
    "drops.py:put_piece": "drops:upload:*",
    "item_vault.py:_log": "items:log:other",
    "item_vault.py:add": "items:index",
    "item_vault.py:replace_value": "items:index",
    "org_activity.py:_push": "org:log:*",
    "org_activity.py:note_view": "org:views:*",
    "limits.py:_change": "limits",
    "limits.py:begin": "limits",
    "limits.py:_charge_one": "limits:n:*",
    "limits.py:_close": "limits:n:*",
    "limits.py:_hit": "limits",
    "limits.py:refund": "limits:n:*",
    "limits.py:set": "limits:any",
    "peer_requests.py:create": "peerreq:*",
    "store/protocol.py:log_row_in_steps": "activity",
    "store/protocol.py:log_rows_in_steps": "term:activity:*",
    "store/protocol.py:push": "activity",
    "store/records.py:__call__": "activity",
    "store/records.py:_new_epoch": "vault:notion_epoch",
    "store/records.py:_put": "vault:owner_refresh_token",
    "store/records.py:set_outlook": "vault:outlook_token",
    "store/records.py:_put_refreshed": "vault:owner_refresh_token",
    "store/records.py:add": "allowlist",
    "store/records.py:change": "allowlist",
    "store/wrappers.py:log_row": "activity",
    "store/wrappers.py:log_rows": "term:activity:*",
    "tasks.py:_change": "tasks:item:*",
    "tasks.py:_index": "tasks:index",
    "tasks.py:_put_row": "tasks:index",
    "tasks.py:add": "tasks:item:*",
    "tasks.py:set_lease_minutes": "tasks:settings",
    "terminal/device.py:poll": "term:device:*",
    "terminal/integrity.py:commit": "term:chainlink:*",
    "twitter/service.py:set": "twitter_actions",
}

Rows = dict[str, list[tuple[str, str, str]]]


def shared(email: str, n: str) -> Rows:
    """One of every kind of record this person has beside other people's: {kind: [(key,
    how it is stored, field and/or value)]}. `n` tells one person's ids from another's.
    Keys and values are the shapes the code writes."""
    grant, link, msg, att = f"grant{n}", f"link{n}", f"msg{n}", f"att{n}"
    term, device, up, thread = f"t_{n}", _digest(f"device{n}"), f"up{n}", f"thr{n}"
    at, rt, rt_old = _digest(f"at{n}"), _digest(f"rt{n}"), _digest(f"rtold{n}")
    code, tenant, me = _digest(f"code{n}"), f"tenant{n}", f"{email}#{grant}"
    row = json.dumps(
        {
            "id": grant,
            "email": email,
            "access_hashes": [at],
            "refresh_hash": rt,
            "code_hash": code,
            "wag_tenant": tenant,
        }
    )
    pair = json.dumps(
        {"link_id": link, "email_a": email, "email_b": email, "invite_code": f"INV{n}"}
    )
    letter = json.dumps(
        {"msg_id": msg, "link_id": link, "from": email, "to": me, "body": "words of theirs"}
    )
    file = json.dumps({"att_id": att, "msg_id": msg, "link_id": link, "name": "their file.pdf"})
    box = json.dumps({"id": term, "email": email, "name": "their laptop"})
    org, mem = f"org_own-of-{n}", f"mem_own-of-{n}"
    member = {"email": email, "manager": None, "title": "", "admin": True, "joined": 1}
    computer = {"kind": "terminal", "ref": term, "name": "laptop", "since": 1, "ended": 0}
    own_org = json.dumps(
        {
            **{"id": org, "name": "Theirs", "created": 1, "names": 0, "former": {}, "invites": {}},
            "members": {mem: {**member, "conns": {"c1": computer}}},
        }
    )
    s = "string"
    return {
        "acct:sub:*": [(f"acct:sub:{email}", s, _digest(email))],
        "users:index": [("users:index", "hash", f"{email}=1")],
        "events:people": [("events:people", "hash", f"{email}=0")],
        "session:*": [(f"session:{_digest('s' + n)}", s, email)],
        "sessions:of:*": [(f"sessions:of:{email}", "hash", f"session:{_digest('s' + n)}=9999")],
        "reqowner:*": [(f"reqowner:req{n}", s, email)],
        "upload:*": [
            (f"upload:{up}", s, json.dumps({"email": email, "blob_path": f"uploads/9/{up}"})),
            (f"upload:{up}:c:0", s, "sealed bytes"),
            (f"upload:{up}:finishing", s, "1"),
        ],
        "upload:open:*": [(f"upload:open:{email}:0", s, up)],
        "upload:starts:*": [(f"upload:starts:{email}", s, "1")],
        "oauth:grants": [("oauth:grants", "hash", f"{grant}={row}")],
        "oauth:of:*": [(f"oauth:of:{email}", "hash", f"{grant}=1")],
        "oauth:at:*": [(f"oauth:at:{at}", s, json.dumps({"grant_id": grant}))],
        "oauth:rt:*": [(f"oauth:rt:{rt}", s, json.dumps({"grant_id": grant}))],
        "oauth:rtused:*": [(f"oauth:rtused:{rt_old}", s, grant)],
        "oauth:code:*": [(f"oauth:code:{code}", s, json.dumps({"grant_id": grant}))],
        "oauth:codeused:*": [(f"oauth:codeused:{_digest('old' + n)}", s, grant)],
        "oauth:wagtenant:*": [(f"oauth:wagtenant:{_digest(tenant)}", s, grant)],
        **{
            f"oauth:{kind}:*": [(f"oauth:{kind}:{grant}", s, "1")]
            for kind in (
                "role",
                "rolechosen",
                "rolepinned",
                "features",
                "hours",
                "org",
                "label",
                "seen",
                "revoked",
            )
        },
        "bridge:user:*": [(f"bridge:user:{email}", "hash", f"{link}=2026")],
        "bridge:link:*": [(f"bridge:link:{link}", s, pair)],
        "bridge:invite:*": [(f"bridge:invite:INV{n}", s, link)],
        "bridge:peer:*": [(f"bridge:peer:{link}", s, email)],
        "bridge:ask:*": [
            (f"bridge:ask:ask_{n}", s, json.dumps({"from": email, "to": "z@x.example"})),
        ],
        "bridge:asks:*": [(f"bridge:asks:{email}", "list", f"ask_{n}")],
        "bridge:selfclaim:*": [(f"bridge:selfclaim:{link}", s, grant)],
        "bridge:appr:*": [(f"bridge:appr:{link}", "hash", "a=1")],
        "bridge:ended:*": [(f"bridge:ended:{link}", s, "2026")],
        "bridge:revoked:*": [(f"bridge:revoked:{link}", s, "2026")],
        "bridge:linkmsgs:*": [(f"bridge:linkmsgs:{link}", "list", msg)],
        "bridge:threadmsgs:*": [(f"bridge:threadmsgs:{link}:{thread}", "list", msg)],
        "bridge:thread:*": [(f"bridge:thread:{link}:{thread}", s, link)],
        "bridge:msg:*": [(f"bridge:msg:{msg}", s, letter)],
        "bridge:row:*": [(f"bridge:row:{msg}", s, f"{msg}|{link}|2026|9999|1")],
        "bridge:sent:*": [(f"bridge:sent:{msg}", s, "1")],
        "bridge:woke:*": [(f"bridge:woke:{msg}", s, "1")],
        "bridge:wakeview:*": [(f"bridge:wakeview:{msg}", s, json.dumps({"status": "sent"}))],
        "bridge:queued:*": [(f"bridge:queued:bridge:linkmsgs:{link}:{msg}", s, "1")],
        "bridge:inbox:*": [
            (f"bridge:inbox:{me}", "list", f"{msg}|{link}|2026|9999|0"),
            (f"bridge:inbox:{email}", "list", f"{msg}|{link}|2026|9999|0"),
        ],
        "bridge:idem:*": [(f"bridge:idem:{me}:{_digest('idem' + n)}", s, msg)],
        "bridge:waiting:*": [(f"bridge:waiting:{email}|{me}", s, "1")],
        "bridge:waitacct:*": [(f"bridge:waitacct:{email}:0", s, "1")],
        "bridge:rate:*": [(f"bridge:rate:{counted_as(email)}:{link}:123", s, "1")],
        "bridge:att:*": [(f"bridge:att:{att}", s, file)],
        "bridge:attpart:*": [(f"bridge:attpart:{att}:0", s, "sealed bytes")],
        "bridge:attbytes:*": [(f"bridge:attbytes:{email}:2026-12-21", s, "10")],
        "bridge:attdl:*": [
            (f"bridge:attdl:{_digest('dl' + n)}", s, json.dumps({"a": att, "r": me, "e": 9999}))
        ],
        "bridge:passed:*": [(f"bridge:passed:{me}:file", s, json.dumps({"to": me, "msg_id": msg}))],
        "bridge:task:*": [(f"bridge:task:{link}:{thread}", s, json.dumps({"text": "theirs"}))],
        "bridge:tasks:*": [(f"bridge:tasks:{link}", "list", thread)],
        "bridge:plan:*": [(f"bridge:plan:{link}:pl{n}", s, json.dumps({"title": "theirs"}))],
        "bridge:plans:*": [(f"bridge:plans:{link}", "list", f"pl{n}")],
        "bridge:board:*": [(f"bridge:board:{link}", "hash", "todo=1")],
        "bridge:note:*": [(f"bridge:note:{link}:todo", s, json.dumps({"text": "theirs"}))],
        "bridge:noteclaim:*": [(f"bridge:noteclaim:{link}:ab12", s, "1")],
        "bridge:card:*": [(f"bridge:card:{me}", s, json.dumps({"about": "theirs"}))],
        "bridge:seen:*": [(f"bridge:seen:{me}", s, "2026")],
        "bridge:holds:*": [(f"bridge:holds:{email}", "hash", "file1={}")],
        "bridge:leases:*": [(f"bridge:leases:{email}", "hash", "pln1={}")],
        "bridge:holdturn:*": [(f"bridge:holdturn:{email}", s, "1")],
        "bridge:hook:*": [(f"bridge:hook:{me}", s, json.dumps({"url": "https://x.example"}))],
        "bridge:hookapps:*": [(f"bridge:hookapps:{email}", "hash", f"{grant}=1")],
        "bridge:hookerr:*": [(f"bridge:hookerr:{me}", s, "timeout")],
        "bridge:hookwas:*": [(f"bridge:hookwas:{email}", "hash", f"{grant}=https://x.example")],
        "bridge:hooklast:*": [(f"bridge:hooklast:{me}", s, "{}")],
        # An organization of their own. Places in other people's: tests/test_orgs.py.
        "org:rec:*": [(f"org:rec:{org}", s, own_org)],
        "org:of:*": [(f"org:of:{email}", "hash", f"{org}=in")],
        "org:notes:*": [(f"org:notes:{email}", "list", "{}")],
        "org:term:*": [(f"org:term:{term}", s, f"{org}:{mem}")],
        **{
            f"org:{kind}:*": [(f"org:{kind}:{org}:{mem}", "list", "{}")]
            for kind in ("log", "kept", "denied", "computer", "views", "exports")
        },
        "org:seen:*": [(f"org:seen:{org}", "hash", f"{mem}:-=1")],
        "org:dropped:*": [(f"org:dropped:{org}", "hash", f"{mem}:log=1")],
        "term:terminals:*": [(f"term:terminals:{email}", "hash", f"{term}=1")],
        "term:terminal:*": [
            (f"term:terminal:{term}", s, box),
            (f"term:terminal:{term}:rt", s, _digest("trt" + n)),
            (f"term:terminal:{term}:pubkey", s, "key"),
        ],
        "handoff:rec:*": [
            (f"handoff:rec:ho_{n}", s, json.dumps({"from": email, "to": "z@x.example"})),
        ],
        "handoff:of:*": [(f"handoff:of:{email}", "list", f"ho_{n}")],
        "handoff:talk:*": [(f"handoff:talk:ho_{n}", "list", "sealed words")],
        "handoff:part:*": [(f"handoff:part:ho_{n}:1.out.1", s, "sealed bytes")],
        "handoff:invite:*": [
            (f"handoff:invite:{_digest('hi' + n)}", s, json.dumps({"handoff": f"ho_{n}"}))
        ],
        "handoff:list:*": [(f"handoff:list:{link}", s, json.dumps({"link_id": link}))],
        "handoff:tasks:*": [
            (f"handoff:tasks:{link}:r{n}:index", "hash", f"tsk_{n}=1"),
            (f"handoff:tasks:{link}:r{n}:item:tsk_{n}", s, "sealed words"),
            (f"handoff:tasks:{link}:r{n}:work:tsk_{n}", s, "sealed words"),
        ],
        "handoff:key:*": [(f"handoff:key:{term}", s, json.dumps({"terminal_id": term}))],
        "term:device:*": [
            (f"term:device:{device}", s, json.dumps({"user_code": f"CODE-{n}"})),
            (f"term:device:{device}:decision", s, json.dumps({"terminal_id": term})),
        ],
        "term:usercode:*": [(f"term:usercode:CODE-{n}", s, device)],
        "term:at:*": [(f"term:at:{_digest('tat' + n)}", s, json.dumps({"terminal_id": term}))],
        "term:rt:*": [(f"term:rt:{_digest('trt' + n)}", s, term)],
        "term:nonce:*": [(f"term:nonce:{term}:abc", s, "1")],
        "term:lock:*": [(f"term:lock:{term}", s, "1")],
        "term:rowbudget:*": [(f"term:rowbudget:{term}:2026-12-21", s, "1")],
        "term:chain:*": [(f"term:chain:{email}", "hash", f"{term}={{}}")],
        "term:chainlink:*": [(f"term:chainlink:{email}:{term}:1", s, "abc")],
        "term:seen:*": [(f"term:seen:{email}:ev1", s, "1")],
        "term:answered:*": [
            (f"term:answered:{email}:p_1", s, "{}"),
            (f"term:answered:{email}:p_1:collected", s, "1"),
        ],
        "term:activity:*": [(f"term:activity:{email}", "list", '{"command": "ls ~/theirs"}')],
        "term:denies:*": [(f"term:denies:{email}", "list", "{}")],
        **{
            f"term:{kind}:*": [(f"term:{kind}:{email}", "hash", "a=1")]
            for kind in ("requests", "revoked", "roles", "settings", "tools")
        },
        **{
            f"term:{kind}:*": [(f"term:{kind}:{email}", s, "1")]
            for kind in ("trimmed", "webhook", "webhooklast")
        },
    }


# One counter of everyone's file bytes, with no person in it.
SERVER["bridge:attbytes-all:*"] = "everyone's file bytes in a day"
SERVER["bridge:attempts:*"] = "a digest and a count that expire (bridge/common.py counted_as)"
SERVER["bridge:boardrate:*"] = "as above"
SERVER["rl:orginvite:*"] = "as above, for invites to organizations"
SERVER["rl:orginvite:no:*"] = "that an invite was declined, under a digest, for 30 days"
SERVER["rl:handoffs:*"] = "as above"
SERVER["rl:handoffs:tasks:*"] = "a shared list's random id, a day and a count that expire"


def put(store: MemoryStore, rows: Rows) -> None:
    for kind in rows.values():
        for key, how, value in kind:
            if how == "string":
                store.set(key, value)
            elif how == "list":
                store.lpush(key, value)
            else:
                name, _, field_value = value.partition("=")
                store.hset(key, name, field_value)


def put_own(store: MemoryStore, prefix: str) -> None:
    for kind in OWN:
        name = kind.replace("*", "x1")
        if name in ("drops:index", "drops:off", "drops:pending"):
            store.hset(prefix + name, "x", "1")
        elif name in ("first_reads", "requests:index", "activity", "items:log", "items:log:other"):
            store.lpush(prefix + name, "a line")
        elif name in ("allowlist", "ext_allowlist"):
            store.hset(prefix + name, "file", "{}")
        else:
            store.set(prefix + name, "something")


def directory_of(store: MemoryStore) -> TenantDirectory:
    return TenantDirectory(store, OWNER_EMAIL, KEY)


def snapshot(store: MemoryStore) -> dict[str, object]:
    out: dict[str, object] = {}
    for kind, read in (
        ("string", store.get),
        ("hash", store.hgetall),
        ("list", lambda key: store.lrange(key, 0, -1)),
    ):
        for key in store.scan_keys("", kind):
            out[key] = read(key)
    return out


def test_every_kind_of_record_the_code_writes_is_covered_here():
    families, unnamed = written_families()
    known = OWN | set(SERVER) | set(shared(EVE, "1"))
    missing = families - known
    assert not missing, (
        f"New kinds of stored record: {sorted(missing)}. Add each to OWN, shared() or SERVER in "
        "this file, so that deleting an account is shown to delete it."
    )
    assert unnamed == set(HELPERS), "Say in HELPERS which kind of record the new place writes."
    assert set(HELPERS.values()) <= known


@pytest.mark.parametrize("gone", [EVE, OWNER_EMAIL])
def test_erasing_one_person_leaves_exactly_the_others(gone: str):
    """For the admin as for anyone else, whose own records sit at the root of the store."""
    prefix = {EVE: f"u:{EVE}:", OWNER_EMAIL: "", CAROL: f"u:{CAROL}:"}
    others = [email for email in prefix if email != gone]
    want, store = MemoryStore(), MemoryStore()
    for target, people in ((want, others), (store, others + [gone])):
        for email in people:
            put(target, shared(email, str(list(prefix).index(email))))
            put_own(target, prefix[email])
        for key in SERVER:
            if key != "u:*":
                target.set(key.replace("*", "20261221"), "1")
    directory = directory_of(store)
    result = erase_records(directory, gone)
    assert result.complete and not result.failed
    assert snapshot(store) == snapshot(want)


def test_what_other_people_hold_about_the_person_goes_too():
    """Shares, requests and held files that name them in somebody else's records."""
    store = MemoryStore()
    directory = directory_of(store)
    digest = _digest(EVE)[:24]
    dropped: list[str] = []
    for prefix in ("", f"u:{CAROL}:"):
        ask = json.dumps({"id": "r1", "requester": EVE, "status": "pending"})
        store.set(prefix + "peerreq:r1", ask)
        store.lpush(prefix + "peer_requests:index", "r1")
        store.set(prefix + f"peer_requests:rate:{digest}:5", "3")
        store.set(prefix + f"first_read_seen:{EVE}:file", "1")
        store.lpush(prefix + "first_reads", json.dumps({"guest": EVE, "file": "x"}))
        store.hset(prefix + "drops:index", "d1", json.dumps({"id": "d1", "from": EVE}))
        store.hset(prefix + "drops:index", "d2", json.dumps({"id": "d2", "from": "z@x.example"}))
        store.hset(prefix + "drops:off", EVE, "1")
        store.hset(prefix + "drops:trusted", EVE, "2026")
    store.hset("bridge:user:" + EVE, "pair", "2026")
    store.hset("bridge:user:" + CAROL, "pair", "2026")
    store.hset("bridge:user:" + CAROL, "other", "2026")
    store.set("bridge:link:pair", json.dumps({"link_id": "pair", "email_a": CAROL, "email_b": EVE}))
    store.set("bridge:msg:m1", json.dumps({"msg_id": "m1", "link_id": "pair", "body": "hi"}))
    store.lpush(f"bridge:inbox:{CAROL}", "m1|pair|2026|9999|0")
    store.lpush(f"bridge:inbox:{CAROL}", "m2|other|2026|9999|0")
    erase_records(directory, EVE, drop_parts=lambda row: dropped.append(row["id"]))
    left = snapshot(store)
    assert EVE not in str(left) and digest not in str(left)
    assert set(store.hgetall(f"u:{CAROL}:drops:index")) == {"d2"}
    assert dropped == ["d1", "d1"]
    assert store.hgetall("bridge:user:" + CAROL) == {"other": "2026"}
    assert store.lrange(f"bridge:inbox:{CAROL}", 0, -1) == ["m2|other|2026|9999|0"]


def test_an_address_in_someone_elses_text_deletes_nothing_of_theirs():
    """Another person's app may be named after the leaving address, and their message may
    have it as its subject: neither makes the pairing or the message the leaver's."""
    store = MemoryStore()
    carol = shared(CAROL, "3")
    link = json.loads(carol["bridge:link:*"][0][2]) | {"label_a": EVE, "label_b": EVE}
    message = json.loads(carol["bridge:msg:*"][0][2]) | {"subject": EVE}
    carol["bridge:link:*"] = [("bridge:link:link3", "string", json.dumps(link))]
    carol["bridge:msg:*"] = [("bridge:msg:msg3", "string", json.dumps(message))]
    carol["oauth:label:*"] = [("oauth:label:grant3", "string", EVE)]
    carol["bridge:hookerr:*"] = [(f"bridge:hookerr:{CAROL}#grant3", "string", EVE)]
    put(store, carol)
    before = snapshot(store)
    assert erase_records(directory_of(store), EVE).complete
    assert snapshot(store) == before


def test_a_failed_delete_keeps_the_address_tied_to_its_google_account(monkeypatch):
    store = MemoryStore()
    directory = directory_of(store)
    put(store, shared(EVE, "1"))
    put_own(store, f"u:{EVE}:")
    real = store.delete

    def refuse(key: str):
        if key.endswith("items:index"):
            raise ConnectionError("storage went away")
        return real(key)

    monkeypatch.setattr(store, "delete", refuse)
    result = erase_records(directory, EVE)
    assert not result.complete
    assert store.get(f"acct:sub:{EVE}") is not None
    monkeypatch.undo()
    assert erase_records(directory, EVE).complete
    assert store.scan_keys("") == []


def test_pieces_that_cannot_be_deleted_are_reported_and_do_not_stop_the_rest():
    store = MemoryStore()
    put(store, shared(EVE, "1"))

    def no_blob(_path: str) -> None:
        raise ConnectionError("Blob is down")

    result = erase_records(directory_of(store), EVE, drop_blob=no_blob)
    assert result.failed == [HELD_FILES] and result.complete
    assert store.scan_keys("") == []


# ---- the whole app -----------------------------------------------------------------------


@pytest.fixture
def full(world, memstore, oauth):
    from botrbac_server.drive_client import FOLDER_MIME

    world.roots[EVE] = "eve-home"
    world.add("eve-home", "My Drive", FOLDER_MIME, [], owner=EVE)
    world.add("eve-doc", "eve plan.txt", "text/plain", ["eve-home"], b"plan", owner=EVE)

    def drive_for(token: str):
        return world.as_user(token.removeprefix("rt-"))

    app = build_app(
        make_settings(google_oauth_refresh_token=None, allowlist_cache_ttl=0, keys_enabled=True),
        store=memstore,
        owner_drive_factory=drive_for,
        bot_drive_factory=drive_for,
        oauth=oauth,
    )
    return app, memstore


def use_everything(app) -> object:
    """Eve and the admin both use the app; what they save goes through the app itself."""
    admin, eve = client(app), client(app)
    login(admin)
    login(eve, "eve-code")
    for person, name in ((admin, "ADMIN"), (eve, "EVE")):
        token = csrf(person, "/connections")
        added = person.post(
            "/vault/add",
            data={"csrf": token, "name": f"{name}_DB", "value": f"{name}-value", "description": ""},
        )
        assert added.status_code == 303
        item = {"ADMIN": "proj", "EVE": "eve-doc"}[name]
        person.post("/grant", data={"csrf": token, "file_id": item})
        saved = person.post(
            "/roles/save",
            data={"csrf": token, "name": "research", "level": "viewer", "item": item},
        )
        assert saved.status_code == 303
        connect_terminal(person, name=f"{name} laptop")
    ctx = app.state.dashboard
    box = ctx.mailbox
    pair = box.request_link(OWNER_EMAIL, new_invite=True)
    box.request_link(EVE, pair["invite_code"])
    for email in (OWNER_EMAIL, EVE):
        box.decide(email, pair["link_id"], "approve")
    acting = current_actor.set(EVE)
    try:
        ctx.vault.set_notion("notion-token", None, EVE)
        ctx.vault.set_gmail("gmail-token", "gmail-refresh", EVE, 9e9, "")
        for service in ("outlook", "outlook_calendar"):
            ctx.vault.set_outlook(service, "o-token", "o-refresh", EVE, 9e9, "ms", EVE, "")
    finally:
        current_actor.reset(acting)
    return admin, eve, pair["link_id"]


def about_eve(store: MemoryStore) -> dict[str, object]:
    """What the store still says about her, but for lines in the admin's own Activity."""
    marks = (EVE, "eve-doc", "eve plan", "EVE_DB", "EVE laptop", _digest(EVE)[:24])
    return {
        key: value
        for key, value in snapshot(store).items()
        if any(mark in f"{key} {value}" for mark in marks) and "activity" not in key
    }


def test_reset_deletes_what_the_account_stored_through_the_app(full):
    app, store = full
    admin, eve, link_id = use_everything(app)
    assert len(about_eve(store)) > 15
    r = admin.post(
        "/admin/reset-account", data={"csrf": csrf(admin, "/admin"), "email": EVE, "confirm": "yes"}
    )
    assert r.status_code == 303
    page = admin.get("/admin").text
    assert "Everything stored for" in page
    assert about_eve(store) == {}
    assert eve.get("/overview").status_code == 303
    # The admin's own half of the pairing went at once; the rest of theirs did not.
    links = app.state.dashboard.mailbox.list_links(OWNER_EMAIL)
    assert link_id not in json.dumps(links)
    assert "ADMIN_DB" in admin.get("/files?tab=vault").text


def test_the_next_holder_of_the_address_finds_nothing(full, oauth):
    app, store = full
    use_everything(app)
    erase_account(app.state.dashboard, EVE)
    oauth.accounts["next-code"] = (EVE, True)
    oauth.subs["next-code"] = "another-google-account"
    nxt = client(app)
    login(nxt, "next-code")
    assert "EVE_DB" not in nxt.get("/files?tab=vault").text
    assert "laptop" not in nxt.get("/terminal").text


def test_keep_leaves_the_records_for_the_same_person(full, oauth):
    app, store = full
    admin, eve, _ = use_everything(app)
    post(admin, "/admin/reset-account", email=EVE, confirm="yes", keep="yes")
    assert eve.get("/overview").status_code == 303
    oauth.accounts["moved-code"] = (EVE, True)
    oauth.subs["moved-code"] = "their-new-google-account"
    moved = client(app)
    login(moved, "moved-code")
    assert "EVE_DB" in moved.get("/files?tab=vault").text


def test_the_admin_cannot_erase_their_own_address_from_the_reset_form(full):
    app, store = full
    admin, _eve, _ = use_everything(app)
    before = len(store.scan_keys(""))
    post(admin, "/admin/reset-account", email=OWNER_EMAIL, confirm="yes")
    assert "your own address" in admin.get("/admin").text
    assert len(store.scan_keys("")) >= before - 2


# ---- allowances --------------------------------------------------------------------------


def _mail_of(email: str, store: MemoryStore) -> tuple[Mailbox, TenantDirectory]:
    directory = TenantDirectory(SignedStore(store, b"k" * 32), OWNER_EMAIL, KEY)
    return Mailbox(directory.store, encryption_key=KEY), directory


def _attach(box: Mailbox, email: str, size: int = 100, link: str = "") -> str:
    link = link or self_pair(box, email=email)
    file = {"filename": "a.txt", "mime_type": "text/plain", "content_text": "x" * size}
    with as_assistant(SENDER):
        box.send_message(
            email, link, "here", attachments=[file], rights=AttachmentRights(send=True)
        )
    return link


def _held_by_all(store: MemoryStore) -> int:
    return sum(int(store.get(key) or 0) for key in store.scan_keys("bridge:attbytes-all:"))


def test_deleting_an_account_does_not_give_its_allowances_back(monkeypatch) -> None:
    store = MemoryStore()
    monkeypatch.setattr(attachments, "ATTACHMENT_BYTES_PER_DAY", 250)
    monkeypatch.setattr(mail, "PER_USER_PER_HOUR", 2)
    box, directory = _mail_of(EVE, store)
    limiter = AccountLimiter(directory.store)
    assert limiter.allow({"dash": 1}, EVE)
    for _ in range(2):
        _attach(box, EVE)
        assert erase_records(directory, EVE).complete
        assert EVE not in str(snapshot(store))
    assert not AccountLimiter(directory.store).allow({"dash": 1}, EVE)
    link = self_pair(box, email=EVE)
    with pytest.raises(MailboxError, match="attach in a day"):
        _attach(box, EVE, link=link)
    with as_assistant(SENDER), pytest.raises(MailboxError, match="hourly message cap"):
        box.send_message(EVE, link, "one more")
    # Nobody else pays for it.
    _attach(box, CAROL)


def test_deleted_files_leave_the_room_everyone_shares(monkeypatch) -> None:
    """Sending, deleting the account and coming back used up everybody's allowance."""
    store = MemoryStore()
    box, directory = _mail_of(EVE, store)
    link = _attach(box, CAROL, 70)
    _attach(box, EVE, 100)
    assert _held_by_all(store) == 170
    assert erase_records(directory, EVE).complete
    assert _held_by_all(store) == 70
    box.revoke(CAROL, link)
    box.delete_messages(CAROL, link)
    assert _held_by_all(store) == 0


def test_bytes_are_given_back_once_and_only_while_they_are_counted() -> None:
    day, key = 20_000, "bridge:att:att_x_0"
    now = day * 86400.0
    record = {"size": 40, "charged": day}

    def after(record: dict, counters: dict[int, int], times: int = 1) -> dict[int, int | None]:
        store = MemoryStore()
        store.set(key, json.dumps(record))
        for d, held in counters.items():
            store.set(f"bridge:attbytes-all:{d}", str(held))
        for _ in range(times):
            give_back_held(store, key, now)
        return {d: int(store.get(f"bridge:attbytes-all:{d}") or 0) for d in counters}

    assert after(record, {day: 100}, times=3) == {day: 60}
    # Counted on another day, or on a day that no longer counts; or never counted.
    assert after({**record, "charged": day - 3}, {day: 100, day - 3: 50}) == {day: 100, day - 3: 10}
    assert after({**record, "charged": day - 15}, {day: 100, day - 15: 50})[day - 15] == 50
    assert after({"size": 40}, {day: 100}) == {day: 100}
    # A counter that expired is not started again.
    store = MemoryStore()
    store.set(key, json.dumps(record))
    give_back_held(store, key, now)
    assert store.get(f"bridge:attbytes-all:{day}") is None
