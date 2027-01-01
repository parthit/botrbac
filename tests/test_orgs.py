"""Organizations (orgs.py, org_activity.py): who may see and change whom, and what is kept."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from botrbac_server.auth import current_principal
from botrbac_server.org_activity import (
    FORMER_DAYS,
    LISTS,
    RETENTION_DAYS,
    Filter,
    action_label,
)
from botrbac_server.orgs import APP, OrgError, below, chain, conn_id, root_of
from botrbac_server.store import MemoryStore, SignedStore
from botrbac_server.store.wrappers import signing_key
from tests.conftest import FakeClock
from tests.orgs_helpers import PAIRS, TREE, Seeded, mail, may_see

DAY = 24 * 3600


@pytest.fixture
def clock() -> FakeClock:
    clock = FakeClock()
    clock.now = 1_800_000_000.0
    return clock


@pytest.fixture
def two(clock) -> Seeded:
    return Seeded(MemoryStore(), clock)


def refused(code: str, fn, *args, **kwargs) -> str:
    with pytest.raises(OrgError) as caught:
        fn(*args, **kwargs)
    assert caught.value.code == code, caught.value.message
    return caught.value.message


def rows_of(two: Seeded, who: str, **narrow) -> list[dict]:
    org = two.record(who)
    want = Filter(frozenset({two.mid[who]}), **narrow)
    return [r for r in two.orgs.activity.find(org, want) if not r["a"].startswith("org_")]


def sees(two: Seeded, viewer: str, target: str) -> bool:
    try:
        two.orgs.access(mail(viewer), two.org_of(target), two.mid[target])
        return True
    except OrgError as exc:
        assert exc.code == "not_found"
        return False


def _logs(two: Seeded) -> list[str]:
    return [k for k in two.store.scan_keys("org:", "list") if not k.startswith("org:notes:")]


# ---- who sees whom --------------------------------------------------------------------------


@pytest.mark.parametrize(("viewer", "target"), PAIRS)
def test_every_pair(two, viewer, target) -> None:
    assert sees(two, viewer, target) is may_see(viewer, target)


@pytest.mark.parametrize("viewer", TREE)
def test_scope_is_exactly_the_people_below(two, viewer) -> None:
    found = two.orgs.access(mail(viewer), two.org_of(viewer))
    assert found.scope == {two.mid[t] for t in TREE if may_see(viewer, t)}


def test_every_refusal_says_the_same(two) -> None:
    said = {
        refused("not_found", two.orgs.access, *args)
        for args in (
            (mail("dev"), two.org["Acme"], two.mid["lead"]),  # above
            (mail("dir"), two.org["Acme"], two.mid["lead2"]),  # beside
            (mail("root"), two.org["Acme"], two.mid["gworker"]),  # elsewhere
            (mail("root"), two.org["Globex"], None),
            (mail("root"), two.org["Acme"], "mem_never_was_one"),
            (mail("root"), "org_never_was_one", None),
            (mail("root"), "org:rec:x", None),
            (mail("stranger"), two.org["Acme"], None),
            ("", two.org["Acme"], None),
        )
    }
    assert len(said) == 1


@pytest.mark.parametrize("who", ["root", "dev"])
def test_an_assistant_can_neither_read_nor_change(two, who) -> None:
    """Whatever its access level, and even for its owner's own place."""
    org, orgs = two.org["Acme"], two.orgs
    before = two.record("root")
    with two.calling(who):
        assert current_principal.get().role == "admin"
        for fn, *args in (
            (orgs.access, org),
            (orgs.access, org, two.mid["junior"]),
            (orgs.create, "New", ""),
            (orgs.send_invite, org, "x@example.com", two.mid[who], "", False),
            (orgs.move, org, two.mid["junior"], two.mid["root"]),
            (orgs.remove, org, two.mid["junior"]),
            (orgs.describe_member, org, two.mid["junior"], "Boss", True),
            (orgs.hand_over, org, two.mid["junior"]),
            (orgs.settings, org, "New", "", True),
            (orgs.leave, org),
            (orgs.unassign, org, conn_id(APP, mail(who))),
            (orgs.assign, org, conn_id(APP, mail(who))),
            (orgs.delete, org),
        ):
            refused("not_found", fn, mail(who), *args)
    assert two.record("root") == before


# ---- changing the tree ----------------------------------------------------------------------


def test_only_an_admin_above_may_change_someone(two) -> None:
    orgs = two.orgs
    for viewer, target in PAIRS:
        if viewer != target and may_see(viewer, target) and TREE[viewer][3]:
            continue
        org, mid = two.org_of(target), two.mid[target]
        # Those who see the person are told why; the others learn nothing.
        code = "forbidden" if may_see(viewer, target) else "not_found"
        me = two.mid[viewer]
        refused(code, orgs.move, mail(viewer), org, mid, me)
        refused(code, orgs.remove, mail(viewer), org, mid)
        refused(code, orgs.describe_member, mail(viewer), org, mid, "Chief", True)


def test_an_admin_cannot_put_anyone_above_or_beside_themselves(two) -> None:
    org = two.org["Acme"]
    for manager in ("root", "dir2", "lead2", "gmid"):
        for do in (
            lambda m: two.orgs.move(mail("dir"), org, two.mid["dev"], m),
            lambda m: two.orgs.send_invite(mail("dir"), org, "new@example.com", m, "", False),
        ):
            refused("not_found", do, two.mid[manager])


def test_a_move_takes_everyone_under_them_and_counts_at_once(two) -> None:
    two.orgs.move(mail("root"), two.org["Acme"], two.mid["lead"], two.mid["dir2"])
    for who in ("lead", "dev", "junior"):
        assert sees(two, "dir2", who)
        assert not sees(two, "dir", who)
        assert sees(two, "root", who)
    # Those who can now be seen by someone new are told by whom.
    for who in ("lead", "dev", "junior"):
        assert [n["who"] for n in two.orgs.notes(mail(who)) if n["what"] == "viewers"] == [
            [mail("dir2")]
        ]
    assert [n for n in two.orgs.notes(mail("lead2")) if n["what"] == "viewers"] == []


def test_a_loop_is_refused(two) -> None:
    org = two.org["Acme"]
    for under in ("lead", "dev", "junior"):
        refused("cycle", two.orgs.move, mail("root"), org, two.mid["lead"], two.mid[under])


@pytest.mark.parametrize("_time", range(10))
def test_two_moves_at_once_cannot_make_a_loop(two, _time) -> None:
    """dir under dir2 and dir2 under dir: each is fine alone."""
    org, gate = two.org["Acme"], threading.Barrier(2)

    def go(pair: tuple[str, str]) -> str:
        gate.wait()
        try:
            two.orgs.move(mail("root"), org, two.mid[pair[0]], two.mid[pair[1]])
            return "moved"
        except OrgError as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        done = sorted(pool.map(go, [("dir", "dir2"), ("dir2", "dir")]))
    assert done == ["cycle", "moved"]
    record = two.record("root")
    assert below(record, root_of(record)) == set(record["members"]) - {root_of(record)}


def test_a_change_made_meanwhile_is_checked_again(two, monkeypatch) -> None:
    """dir is removed while their own removal of lead is under way."""
    real, raced = two.orgs._check, []

    def check(viewer, org, target, manage):
        found = real(viewer, org, target, manage)
        if manage and viewer == mail("dir") and not raced:
            raced.append(True)
            two.orgs.remove(mail("root"), two.org["Acme"], two.mid["dir"])
        return found

    monkeypatch.setattr(two.orgs, "_check", check)
    refused("not_found", two.orgs.remove, mail("dir"), two.org["Acme"], two.mid["lead"])
    assert two.mid["lead"] in two.record("root")["members"]


def test_reports_move_up_when_a_manager_goes(two) -> None:
    org = two.org["Acme"]
    two.orgs.leave(mail("dir"), org)
    assert two.record("root")["members"][two.mid["lead"]]["manager"] == two.mid["root"]
    two.orgs.remove(mail("root"), org, two.mid["lead"])
    assert two.record("root")["members"][two.mid["dev"]]["manager"] == two.mid["root"]
    # Nobody who left sees anything, and only those who were above them see them.
    assert not any(sees(two, gone, t) for gone in ("dir", "lead") for t in TREE)
    assert sees(two, "root", "dir") and sees(two, "root", "lead")
    assert not sees(two, "dev", "lead") and not sees(two, "dir2", "lead")


def test_there_is_always_one_root(two) -> None:
    org = two.org["Acme"]
    refused("refused", two.orgs.leave, mail("root"), org)
    two.orgs.hand_over(mail("root"), org, two.mid["dev"])
    record = two.record("root")
    assert root_of(record) == two.mid["dev"]
    assert record["members"][two.mid["dev"]]["admin"]
    assert record["members"][two.mid["root"]]["manager"] == two.mid["dev"]
    assert sees(two, "dev", "root") and not sees(two, "root", "dev")
    refused("forbidden", two.orgs.hand_over, mail("root"), org, two.mid["lead"])
    refused("forbidden", two.orgs.delete, mail("root"), org)
    # The old root may now leave like anyone else.
    two.orgs.leave(mail("root"), org)
    assert root_of(two.orgs.read(org)) == two.mid["dev"]


# ---- joining ----------------------------------------------------------------------------------


def test_an_invite_is_for_one_person_and_says_who_will_see_them(two) -> None:
    org, orgs = two.org["Acme"], two.orgs
    invite = orgs.send_invite(mail("dir"), org, "New@Example.com ", two.mid["dev"], "Intern", False)
    shown = orgs.invite("new@example.com", invite)
    assert [v["email"] for v in shown["viewers"]] == [
        mail(w) for w in ("dev", "lead", "dir", "root")
    ]
    assert (shown["keep_days"], shown["after_days"], shown["names"]) == (90, 30, False)
    for other in (mail("root"), mail("gworker"), "x@example.com"):
        refused("not_found", orgs.invite, other, invite)
        refused("not_found", orgs.accept, other, invite, shown["terms"])
        refused("not_found", orgs.decline, other, invite)
    orgs.accept("new@example.com", invite, shown["terms"])
    refused("not_found", orgs.accept, "new@example.com", invite, shown["terms"])
    assert chain(orgs.read(org), orgs.access("new@example.com", org).me)[0] == two.mid["dev"]


def test_terms_that_changed_must_be_read_again(two) -> None:
    org, orgs = two.org["Acme"], two.orgs
    invite = orgs.send_invite(mail("root"), org, "new@example.com", two.mid["dev"], "", False)
    read = orgs.invite("new@example.com", invite)["terms"]
    orgs.settings(mail("root"), org, "Acme", "Owner", True)
    refused("terms_changed", orgs.accept, "new@example.com", invite, read)
    read = orgs.invite("new@example.com", invite)["terms"]
    orgs.move(mail("root"), org, two.mid["lead"], two.mid["dir2"])
    refused("terms_changed", orgs.accept, "new@example.com", invite, read)
    refused("terms_changed", orgs.accept, "new@example.com", invite, None)


def test_an_invite_ends_with_its_time_and_with_whoever_sent_it(two, clock) -> None:
    org, orgs = two.org["Acme"], two.orgs
    sent = {
        who: orgs.send_invite(mail(who), org, f"by-{who}@example.com", two.mid[who], "", False)
        for who in ("dir", "lead", "dir2")
    }
    orgs.describe_member(mail("root"), org, two.mid["lead"], "", False)  # no admin any more
    orgs.remove(mail("root"), org, two.mid["dir"])
    for who in ("dir", "lead"):
        refused("not_found", orgs.invite, f"by-{who}@example.com", sent[who])
    assert orgs.menu("by-dir2@example.com") == (True, 1)
    clock.advance(7 * DAY)
    refused("not_found", orgs.invite, "by-dir2@example.com", sent["dir2"])
    assert orgs.menu("by-dir2@example.com") == (False, 0)


def test_inviting_never_says_that_someone_is_elsewhere_in_the_tree(two) -> None:
    org, orgs = two.org["Acme"], two.orgs
    refused("refused", orgs.send_invite, mail("dir"), org, mail("dev"), two.mid["dir"], "", False)
    # dir cannot see lead2, so nothing tells them apart from a stranger.
    invite = orgs.send_invite(mail("dir"), org, mail("lead2"), two.mid["dir"], "", False)
    terms = orgs.invite(mail("lead2"), invite)
    assert terms["member"]
    refused("refused", orgs.accept, mail("lead2"), invite, terms["terms"])


# ---- what is recorded ---------------------------------------------------------------------------


def test_only_the_named_fields_are_kept(two) -> None:
    secret = "do-not-keep-me"
    two.call(
        "dev",
        "search_files",
        args={"query": secret, "file_id": "drive-id-1", "content": secret},
        result={"name": secret, "content": secret},
        detail=secret,
        text=secret,
    )
    two.call("dev", "vault_read", args={"item_id": "v1"}, result={"name": secret, "value": secret})
    raw = json.dumps([two.store.lrange(k, 0, -1) for k in _logs(two)])
    assert secret not in raw and "drive-id-1" not in raw and "private reason" not in raw
    assert mail("dev") not in raw
    assert {k for r in rows_of(two, "dev") for k in r} <= {
        *("ts", "received", "c", "a", "d", "k", "i", "mid", "name")
    }


def test_a_manager_cannot_look_up_who_opened_a_file_they_know(two) -> None:
    for who in ("root", "dev", "dev"):
        two.call(who, args={"file_id": "known-file"})
    (own,), theirs = ([r["i"] for r in rows_of(two, who)] for who in ("root", "dev"))
    assert theirs[0] == theirs[1] != own


def test_nothing_from_before_joining_or_of_other_connections(two, clock) -> None:
    """The pointer only says where to look: the record decides."""
    acme_dev = f"{two.org['Acme']}:{two.mid['dev']}"
    two.call("gworker", pointer=acme_dev)  # someone else's place
    two.call("dev", app="0123456789ab")  # a connection that is not assigned
    two.call("dev", guest="x@example.com")  # the owner's copy of another person's call
    two.call("dev", pointer=f"org_nothing_here:{two.mid['dev']}")
    assert rows_of(two, "dev") == []
    two.call("dev")
    two.orgs.unassign(mail("dev"), two.org["Acme"], conn_id(APP, mail("dev")))
    two.call("dev", pointer=acme_dev)
    assert len(rows_of(two, "dev")) == 1


@pytest.mark.parametrize("how", ["leave", "remove", "end", "delete", "forget"])
def test_new_activity_stops_at_once(two, how) -> None:
    org, orgs = two.org["Acme"], two.orgs
    pointer = f"{org}:{two.mid['dev']}"
    two.call("dev")
    {
        "leave": lambda: orgs.leave(mail("dev"), org),
        "remove": lambda: orgs.remove(mail("lead"), org, two.mid["dev"]),
        "end": lambda: orgs.connection_ended(mail("dev"), APP, mail("dev")),
        "delete": lambda: orgs.delete(mail("root"), org),
        "forget": lambda: orgs.forget(mail("dev")),
    }[how]()
    two.call("dev", "trash_file", pointer=pointer)  # a call that had read the pointer already
    if how in ("delete", "forget"):
        assert two.store.scan_keys(f"org:log:{org}:{two.mid['dev']}") == []
        assert two.store.scan_keys(f"org:kept:{org}:{two.mid['dev']}") == []
    else:
        assert [r["a"] for r in rows_of(two, "dev")] == ["read_file"]


def test_past_activity_goes_after_its_time(two, clock) -> None:
    org, orgs = two.org["Acme"], two.orgs
    two.call("dev")
    two.call("junior")
    orgs.leave(mail("dev"), org)
    clock.advance(FORMER_DAYS * DAY)
    assert not sees(two, "lead", "dev")  # at once, before any clean-up
    assert orgs.sweep(orgs.store.scan_keys("org:")) == 1
    assert [k for k in two.store.scan_keys("org:") if two.mid["dev"] in k] == []
    assert orgs.store.hgetall(f"org:of:{mail('dev')}") == {}
    assert len(rows_of(two, "junior")) == 1
    clock.advance((RETENTION_DAYS - FORMER_DAYS) * DAY + 1)
    assert rows_of(two, "junior") == []
    orgs.sweep(orgs.store.scan_keys("org:"))
    assert two.store.lrange(f"org:log:{org}:{two.mid['junior']}", 0, -1) == []


def test_reading_a_lot_does_not_push_out_changes_and_refusals(two, monkeypatch, clock) -> None:
    monkeypatch.setitem(LISTS, "log", 20)
    two.call("dev", "trash_file", kind="change")
    two.call("dev", "read_file", "deny")
    for _ in range(60):
        two.call("dev")
    two.orgs.sweep(two.store.scan_keys("org:"))
    rows = rows_of(two, "dev")
    assert len(rows) == 22
    assert {("trash_file", "allow"), ("read_file", "deny")} <= {(r["a"], r["d"]) for r in rows}


def test_lists_stay_near_their_size_between_clean_ups(two, monkeypatch) -> None:
    monkeypatch.setattr("botrbac_server.org_activity.MAX_ROWS", 20)
    monkeypatch.setattr("botrbac_server.org_activity.CAP_CHANCE", 1)
    for _ in range(40):
        two.call("dev")
    assert len(two.store.lrange(f"org:log:{two.org['Acme']}:{two.mid['dev']}", 0, -1)) == 20


def test_names_show_only_while_they_are_on_and_never_the_past(two, clock) -> None:
    org, orgs = two.org["Acme"], two.orgs

    def names() -> list[str]:
        return [r["name"] for r in reversed(rows_of(two, "dev"))]

    def turn(on: bool) -> None:
        clock.advance(10)
        orgs.settings(mail("root"), org, "Acme", "Owner", on)
        clock.advance(10)

    def read(name: str) -> None:
        two.call("dev", result={"name": name})

    read("one.txt")
    turn(True)
    assert names() == [""]
    read("two.txt")
    assert names() == ["", "two.txt"]
    assert "two.txt" not in json.dumps(two.store.lrange(f"org:log:{org}:{two.mid['dev']}", 0, -1))
    turn(False)
    assert names() == ["", ""]
    read("three.txt")
    turn(True)
    assert names() == ["", "", ""]  # what was written before does not come back
    for who in ("root", "dev", "junior"):
        whats = [n["what"] for n in orgs.notes(mail(who)) if n["what"].startswith("names_")]
        assert whats == ["names_on", "names_off", "names_on"]


@pytest.mark.parametrize(
    ("tool", "result", "shown"),
    [
        ("gmail_read_message", {"subject": "Hi", "body": "b"}, "Hi"),
        ("outlook_read_thread", {"messages": [{"subject": "Re"}]}, "Re"),
        ("onedrive_read_file", {"name": "a.txt"}, "a.txt"),
        ("notion_read_page", {"title": "Plan"}, "Plan"),
        ("read_shared_file", {"name": "of someone else"}, ""),
        ("finish_upload", {"name": "mine.txt"}, "mine.txt"),
        ("finish_upload", {"name": "theirs.txt", "owner": "ada@example.com"}, ""),
        ("vault_read", {"name": "Bank"}, ""),
        ("check_messages", {"messages": [{"subject": "private"}]}, ""),
        ("google_calendar_read_event", {"title": "Doctor"}, ""),
    ],
)
def test_which_names_are_ever_shown(two, clock, tool, result, shown) -> None:
    two.orgs.settings(mail("root"), two.org["Acme"], "Acme", "", True)
    clock.advance(1)
    two.call("dev", tool, args={"message_id": "m1"}, result=result)
    assert [r["name"] for r in rows_of(two, "dev")] == [shown]


def test_one_connection_counts_for_one_organization(two) -> None:
    other = two.orgs.create(mail("dev"), "Side", "")
    refused("refused", two.orgs.assign, mail("dev"), other, conn_id(APP, mail("dev")))
    refused("not_found", two.orgs.assign, mail("dev"), other, conn_id(APP, mail("lead")))


def test_pages_of_the_feed_miss_and_repeat_nothing(two, clock) -> None:
    for i in range(25):
        two.call("dev", f"tool{i}")
        if i % 3 == 0:
            clock.advance(1)
        two.call("junior", f"other{i}", "deny")
        clock.advance(0.001)
    org = two.record("dev")
    people = frozenset({two.mid["dev"], two.mid["junior"]})
    got, before = [], float("inf")
    while before is not None:
        rows, before = two.orgs.activity.page(org, Filter(people, before=before), 7)
        got += [r["a"] for r in rows if not r["a"].startswith("org_")]
    assert sorted(got) == sorted([f"tool{i}" for i in range(25)] + [f"other{i}" for i in range(25)])


def test_a_filter_that_matches_little_reads_a_bounded_part_at_a_time(two, clock, monkeypatch):
    """A page used to read every row of everyone below, however few matched."""
    two.call("dev", "rare")
    for _ in range(40):
        clock.advance(1)
        two.call("dev", "common")
    monkeypatch.setattr("botrbac_server.org_activity.PAGE_SCAN", 15)
    org, people = two.record("dev"), frozenset({two.mid["dev"]})
    first, before = two.orgs.activity.page(org, Filter(people, action="rare"), 7)
    assert first == []
    assert before is not None
    pages = 1
    while before is not None and not first:
        first, before = two.orgs.activity.page(org, Filter(people, action="rare", before=before), 7)
        pages += 1
    assert [r["a"] for r in first] == ["rare"]
    assert pages == 3
    monkeypatch.setattr("botrbac_server.org_activity.EXPORT_SCAN", 10)
    assert two.orgs.activity.page(org, Filter(people, before=clock.now - 30), 7) == ([], None)


def test_one_bad_organization_does_not_stop_the_daily_clean_up(two, clock, monkeypatch) -> None:
    two.orgs.remove(mail("root"), two.org["Acme"], two.mid["junior"])
    clock.advance(31 * DAY)
    edit = two.orgs._edit

    def breaks(org_id, change):
        if org_id == two.org["Globex"]:
            raise OrgError("retry", "busy")
        return edit(org_id, change)

    monkeypatch.setattr(two.orgs, "_edit", breaks)
    two.orgs.sweep([f"org:rec:{two.org[name]}" for name in ("Globex", "Acme")])
    assert two.mid["junior"] not in two.orgs._stored(two.org["Acme"])["former"]


def test_filters(two, clock) -> None:
    two.call("dev", "read_file")
    clock.advance(DAY)
    two.call("dev", "trash_file", "deny")
    assert [r["a"] for r in rows_of(two, "dev", action="read_file")] == ["read_file"]
    assert [r["a"] for r in rows_of(two, "dev", outcome="deny")] == ["trash_file"]
    assert [r["a"] for r in rows_of(two, "dev", start=clock.now - 60)] == ["trash_file"]
    assert [r["a"] for r in rows_of(two, "dev", end=clock.now - 60)] == ["read_file"]
    assert rows_of(two, "dev", agent="0123456789ab") == []


# ---- the record itself ----------------------------------------------------------------------


def test_a_forged_or_damaged_record_shows_nobody_anything(clock) -> None:
    from cryptography.fernet import Fernet

    inner = MemoryStore()
    two = Seeded(SignedStore(inner, signing_key(Fernet.generate_key().decode())), clock)
    key = f"org:rec:{two.org['Acme']}"
    assert sees(two, "root", "dev")
    signed = inner.get(key)
    inner.set(key, signed.replace(mail("lead2"), mail("gworker")))
    assert not sees(two, "root", "dev")
    inner.set(key, json.dumps({"id": two.org["Acme"], "members": {}}))
    refused("not_found", two.orgs.access, mail("root"), two.org["Acme"])


def test_a_loop_already_in_the_record_shows_nothing(two) -> None:
    org = two.record("root")
    org["members"][two.mid["lead"]]["manager"] = two.mid["junior"]
    assert chain(org, two.mid["dev"]) == []
    assert two.mid["dev"] not in below(org, two.mid["lead"])


def test_deleting_an_account_leaves_a_root_and_no_trace(two) -> None:
    two.call("root")
    two.orgs.send_invite(mail("gtop"), two.org["Globex"], mail("root"), two.mid["gtop"], "", False)
    two.orgs.forget(mail("root"))
    record = two.orgs.read(two.org["Acme"])
    assert root_of(record) == two.mid["dir"]  # the admin who has been there longest
    assert record["members"][two.mid["dir2"]]["manager"] == two.mid["dir"]
    # Their own list of organizations and news goes with everything else under their
    # address (tests/test_account_erase.py).
    own = {f"org:of:{mail('root')}", f"org:notes:{mail('root')}"}
    left = [k for k, v in two.store._values.items() if mail("root") in f"{k}{v}" and k not in own]
    assert left == []
    # Alone in it: the organization goes too.
    alone = two.orgs.create("solo@example.com", "Solo", "")
    two.orgs.forget("solo@example.com")
    assert two.orgs.read(alone) is None
    assert two.store.scan_keys(f"org:rec:{alone}") == []


def test_someone_who_joined_meanwhile_keeps_the_organization(two, monkeypatch) -> None:
    solo, late = "solo@example.com", "late@example.com"
    org_id = two.orgs.create(solo, "Solo", "")
    root = two.orgs.access(solo, org_id).me
    invite = two.orgs.send_invite(solo, org_id, late, root, "", False)
    erase = two.orgs.activity.erase

    def joins_now(*args):  # after `forget` read the record, before it writes
        if two.orgs._member(two.orgs.read(org_id), late) is None:
            two.orgs.accept(late, invite, two.orgs.invite(late, invite)["terms"])
        erase(*args)

    monkeypatch.setattr(two.orgs.activity, "erase", joins_now)
    two.orgs.forget(solo)
    assert two.orgs.access(late, org_id).is_root


def test_labels() -> None:
    assert action_label("onedrive_read_file") == "OneDrive: read file"
    assert action_label("read_file") == "Read file"
    assert action_label("claude-code/Bash") == "claude-code/Bash"
    assert action_label("twitter_search") == "X: search"


# ---- found by attacking it --------------------------------------------------------------------


def turn_names(two, on: bool) -> None:
    two.clock.advance(1)
    two.orgs.settings(mail("root"), two.org["Acme"], "Acme", "Owner", on)
    two.clock.advance(1)


def test_turning_names_on_and_off_does_not_name_the_past_through_its_codes(two) -> None:
    """The same file had the same code before, so one look at its name named every old row."""
    opened = {"result": {"name": "Resignation.docx"}}
    two.call("dev", **opened)
    old = rows_of(two, "dev")[0]["i"]
    turn_names(two, True)
    two.call("dev", **opened)
    two.clock.advance(1)
    two.call("dev", "rename_file", "error")
    failed, named = rows_of(two, "dev")[:2]
    assert (named["name"], "i" in named, failed["i"] != old) == ("Resignation.docx", False, True)
    turn_names(two, False)
    named = rows_of(two, "dev")[1]
    assert (named["name"], named.get("i"), named["k"]) == ("", None, "File")
    two.call("dev", **opened)
    assert rows_of(two, "dev")[0]["i"] not in (old, failed["i"])


def test_a_name_with_a_broken_character_does_not_lose_the_row(two) -> None:
    turn_names(two, True)
    two.call("dev", result={"name": "a\ud800.txt"})
    assert rows_of(two, "dev")[0]["name"].endswith(".txt")


def test_refusals_do_not_push_out_changes(two, monkeypatch) -> None:
    monkeypatch.setattr("botrbac_server.org_activity.MAX_ROWS", 20)
    monkeypatch.setattr("botrbac_server.org_activity.CAP_CHANCE", 1)
    two.call("dev", "trash_file", kind="change")
    for _ in range(60):
        two.call("dev", "read_file", "deny")
    assert "trash_file" in {r["a"] for r in rows_of(two, "dev")}


def test_looking_again_does_not_push_an_export_off_the_list(two) -> None:
    org, (root, dev) = two.record("root"), (two.mid["root"], two.mid["dev"])
    two.orgs.activity.note_view(org, root, {dev}, "export")
    for _ in range(80):
        two.clock.advance(1)
        two.orgs.activity.note_view(org, root, {dev}, "view")
    looks = two.orgs.activity.looks(org["id"], [dev])
    assert [(r["what"], r["count"]) for r in looks] == [("view", 80), ("export", 1)]


def test_someone_removed_still_sees_who_looks_until_it_is_deleted(two, clock) -> None:
    org_id, dev = two.org["Acme"], two.mid["dev"]
    refused("not_found", two.orgs.past, mail("dev"), org_id)
    two.orgs.remove(mail("root"), org_id, dev)
    two.orgs.activity.note_view(two.record("root"), two.mid["root"], {dev}, "export")
    org, mids = two.orgs.past(mail("dev"), org_id)
    assert mids == [dev]
    assert [r["by"] for r in two.orgs.activity.looks(org_id, mids)] == [two.mid["root"]]
    assert [o["id"] for o, _ in two.orgs.left(mail("dev"))] == [org_id]
    refused("not_found", two.orgs.past, mail("junior"), org_id)
    refused("not_found", two.orgs.past, mail("gtop"), org_id)
    with two.calling("dev"):
        refused("not_found", two.orgs.past, mail("dev"), org_id)
    clock.advance(FORMER_DAYS * DAY)
    refused("not_found", two.orgs.past, mail("dev"), org_id)


@pytest.mark.parametrize("step", ["create", "invite", "accept"])
def test_opening_the_page_meanwhile_does_not_lose_ones_place(two, monkeypatch, step) -> None:
    """`mine` cleans up lines that lead nowhere, and took one whose record was on its way."""
    who, org_id = "new@example.com", two.org["Acme"]

    def send() -> str:
        return two.orgs.send_invite(mail("root"), org_id, who, two.mid["root"], "", False)

    invite = send() if step == "accept" else ""
    terms = two.orgs.invite(who, invite)["terms"] if invite else ""
    push = two.store.hset

    def then_look(key, field, value):
        push(key, field, value)
        if key == f"org:of:{who}" and "@" in value:
            two.orgs.mine(who)

    monkeypatch.setattr(two.store, "hset", then_look)
    if step == "create":
        org_id = two.orgs.create(who, "New", "")
    elif step == "invite":
        send()
        assert len(two.orgs.mine(who)[1]) == 1
        return
    else:
        two.orgs.accept(who, invite, terms)
    assert [a.org["id"] for a in two.orgs.mine(who)[0]] == [org_id]
    # And a line that never got its record goes, a while later.
    push(f"org:of:{who}", "org_nothing_here", f"in@{int(two.clock.now)}")
    two.clock.advance(3600)
    two.orgs.mine(who)
    assert "org_nothing_here" not in two.store.hgetall(f"org:of:{who}")


def test_forgetting_someone_goes_on_after_a_failure_and_says_so(two, monkeypatch) -> None:
    other = two.orgs.create(mail("dir"), "Other", "")
    edit, failing = two.orgs._edit, {two.org["Acme"]}

    def fails(org_id, change):
        if org_id in failing:
            raise TimeoutError
        return edit(org_id, change)

    monkeypatch.setattr(two.orgs, "_edit", fails)
    with pytest.raises(TimeoutError):
        two.orgs.forget(mail("dir"))
    assert two.orgs.read(other) is None
    failing.clear()
    # Also when the list of their organizations is gone.
    two.store.delete(f"org:of:{mail('dir')}")
    two.orgs.forget(mail("dir"), two.store.scan_keys("org:"))
    assert mail("dir") not in {m["email"] for m in two.record("root")["members"].values()}


def test_the_daily_clean_up_finishes_a_deletion_and_takes_strays(two, monkeypatch) -> None:
    globex, acme = two.org["Globex"], two.org["Acme"]
    two.call("gworker")
    two.call("dev")
    erase = two.orgs.activity.erase

    def fails(org_id, mid):
        if mid == two.mid["gworker"]:
            raise TimeoutError
        erase(org_id, mid)

    monkeypatch.setattr(two.orgs.activity, "erase", fails)
    with pytest.raises(TimeoutError):
        two.orgs.delete(mail("gtop"), globex)
    assert two.orgs.read(globex) is None
    monkeypatch.setattr(two.orgs.activity, "erase", erase)
    two.store.lpush(f"org:log:{acme}:mem_who_was_deleted", "{}")
    two.orgs.sweep(two.store.scan_keys("org:"))
    left = two.store.scan_keys("org:")
    assert [k for k in left if globex in k or "mem_who_was_deleted" in k] == []
    assert len(rows_of(two, "dev")) == 1


def test_the_clean_up_takes_nothing_from_a_record_it_cannot_read(clock) -> None:
    from cryptography.fernet import Fernet

    inner = MemoryStore()
    two = Seeded(SignedStore(inner, signing_key(Fernet.generate_key().decode())), clock)
    two.call("dev")
    before = set(inner.scan_keys("org:"))
    two.orgs.store = SignedStore(inner, signing_key(Fernet.generate_key().decode()))
    two.orgs.sweep(sorted(before))
    assert set(inner.scan_keys("org:")) == before


def test_moving_someone_about_does_not_push_out_other_news(two) -> None:
    turn_names(two, True)
    for n in range(60):
        to = two.mid["dir2" if n % 2 == 0 else "dir"]
        two.orgs.move(mail("root"), two.org["Acme"], two.mid["lead"], to)
    news = [n["what"] for n in two.orgs.notes(mail("dev"))]
    assert "names_on" in news
    assert news.count("viewers") == 10


def test_a_no_is_not_asked_again_and_nobody_takes_all_the_places(two, clock) -> None:
    org, who = two.org["Acme"], "new@example.com"

    def ask(by: str, to: str) -> str:
        return two.orgs.send_invite(mail(by), org, to, two.mid[by], "", False)

    two.orgs.decline(who, ask("dir", who))
    refused("refused", ask, "dir", who)
    ask("root", who)  # by someone they did not refuse
    for key in two.store.scan_keys("rl:orginvite:no:"):
        two.store.delete(key)  # its 30 days are over
    ask("dir", who)
    for n in range(24):
        ask("dir", f"p{n}@example.com")
    refused("refused", ask, "dir", "more@example.com")
    ask("root", "more@example.com")


def test_dropped_rows_are_said_to_those_above_and_nobody_else(two, monkeypatch, clock) -> None:
    monkeypatch.setattr("botrbac_server.org_activity.MAX_ROWS", 20)
    monkeypatch.setattr("botrbac_server.org_activity.CAP_CHANCE", 1)
    activity, org = two.orgs.activity, two.org["Acme"]

    def said(viewer: str, **wanted) -> list[tuple[str, str]]:
        scope = two.orgs.access(mail(viewer), org).scope
        return [(m, kind) for m, kind, _ in activity.dropped(org, Filter(scope, **wanted))]

    for _ in range(20):
        two.call("dev", "read_file", "deny")
        clock.advance(1)
    assert said("root") == []  # full, and nothing is gone
    two.call("dev", "read_file", "deny")
    lost = [(two.mid["dev"], "denied")]
    assert said("root") == said("lead") == said("dev") == lost
    assert said("junior") == said("dir2") == []
    assert said("root", start=clock.now) == []  # complete for these days
    clock.advance(RETENTION_DAYS * DAY)
    assert said("root") == []  # too old to be here anyway
    two.orgs.forget(mail("dev"))
    assert two.store.hgetall(f"org:dropped:{org}") == {}


def test_the_daily_clean_up_says_what_it_dropped_too(two, monkeypatch) -> None:
    monkeypatch.setattr("botrbac_server.org_activity.CAP_CHANCE", 0)
    monkeypatch.setitem(LISTS, "log", 5)
    for _ in range(9):
        two.call("dev")
    two.orgs.sweep(two.store.scan_keys("org:"))
    scope = frozenset({two.mid["dev"]})
    found = two.orgs.activity.dropped(two.org["Acme"], Filter(scope))
    assert [kind for _, kind, _ in found] == ["log"]


def test_a_refused_accept_can_be_tried_again_and_loses_nothing(two, clock) -> None:
    """tests/watch.py fails this too if the second try writes over the first."""
    org, who = two.org["Acme"], mail("dev")
    listed = lambda: two.store.hget(f"org:of:{who}", org)  # noqa: E731
    two.orgs.remove(mail("root"), org, two.mid["dev"])
    invite = two.orgs.send_invite(mail("root"), org, who, two.mid["lead"], "Dev", False)
    for _ in range(2):
        clock.advance(2)
        refused("terms_changed", two.orgs.accept, who, invite, "old")
        assert listed() == "left"
        assert [o["id"] for o, _ in two.orgs.left(who)] == [org]  # who looked is still there
    two.orgs.accept(who, invite, two.orgs.invite(who, invite)["terms"])
    assert listed() == "in" and two.orgs.left(who) == []

    late = mail("late")
    invite = two.orgs.send_invite(mail("root"), org, late, two.mid["lead"], "", False)
    for _ in range(2):
        clock.advance(2)
        refused("terms_changed", two.orgs.accept, late, invite, "old")
    clock.advance(2)
    two.orgs.accept(late, invite, two.orgs.invite(late, invite)["terms"])
    assert two.store.hget(f"org:of:{late}", org) == "in"


def test_removed_while_still_joining_stays_removed(two, monkeypatch) -> None:
    org, late = two.org["Acme"], mail("late")
    invite = two.orgs.send_invite(mail("root"), org, late, two.mid["lead"], "", False)
    edit = two.orgs._edit

    def then_removed(org_id, change):
        monkeypatch.setattr(two.orgs, "_edit", edit)
        saved = edit(org_id, change)
        mid = next(m for m, row in saved["members"].items() if row["email"] == late)
        two.orgs.remove(mail("root"), org, mid)
        return saved

    terms = two.orgs.invite(late, invite)["terms"]
    monkeypatch.setattr(two.orgs, "_edit", then_removed)
    two.orgs.accept(late, invite, terms)
    assert two.store.hget(f"org:of:{late}", org) == "left"
    assert two.orgs.left(late)
