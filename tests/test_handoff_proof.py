"""Files handed over: what the agent says it changed, against what it did (handoffs/proof.py)."""

import itertools
from typing import Any

import pytest

from botrbac_cli.handoffs import report
from botrbac_cli.handoffs.report import Difference, Report
from botrbac_server.handoffs import proof


def mark(revision: str, checksum: str | None = None) -> dict[str, Any]:
    return {"revision": revision, "checksum": checksum}


def handed(item: str, may: str = "edit", checksum: str | None = "sum-1") -> dict[str, Any]:
    return {"id": item, "name": f"{item}.txt", "may": may, "sent": mark("r1", checksum)}


def edit(item: str, revision: str = "r2", checksum: str | None = "sum-2", **more: Any) -> dict:
    return {"item": item, "revision": revision, "checksum": checksum, **more}


SENT = [handed("a"), handed("b"), handed("c")]
SAME = {item: mark("r1", "sum-1") for item in "abc"}
AFTER = mark("r2", "sum-2")


def kinds(found: Report) -> list[tuple[str, str]]:
    return [(d.kind, d.item) for d in found.differences]


# ---- at accept -----------------------------------------------------------------------


def test_getting_exactly_what_was_handed_over_matches():
    assert proof.at_accept(SENT, SAME).as_dict() == {
        "answer": "matches",
        "differences": [],
        "skipped": [],
    }


def test_a_file_changed_or_gone_before_it_was_accepted_is_said():
    found = proof.at_accept(SENT, {**SAME, "a": AFTER, "b": None})
    assert found.answer == "differs"
    assert set(kinds(found)) == {("changed_since_sent", "a.txt"), ("gone", "b.txt")}
    assert all(d.by_others for d in found.differences)


@pytest.mark.parametrize(
    "now",
    [
        {**SAME, "a": "Google Drive did not answer."},
        {"b": SAME["b"], "c": SAME["c"]},  # never looked at
        {**SAME, "a": mark("", None)},
        {**SAME, "a": {}},
    ],
)
def test_a_file_that_could_not_be_compared_is_never_a_match(now):
    found = proof.at_accept(SENT, now)
    assert found.answer == "unknown"
    assert len(found.skipped) == 1 and found.skipped[0].startswith("a.txt: ")


def test_nothing_noted_at_send_is_not_a_match():
    assert proof.at_accept([], {}).answer == "unknown"
    assert proof.at_return([], [], [], {}).answer == "unknown"


# ---- at return -----------------------------------------------------------------------


def test_what_they_said_is_what_they_did():
    now = {**SAME, "a": AFTER, "b": AFTER}
    found = proof.at_return(SENT, [edit("a"), edit("b")], ["a", "b"], now)
    assert found.answer == "matches"
    assert report.text(found) == "Matches"


def test_two_claimed_and_three_changed_names_the_third():
    now = dict.fromkeys("abc", AFTER)
    found = proof.at_return(SENT, [edit("a"), edit("b"), edit("c")], ["a", "b"], now)
    assert found.answer == "differs"
    assert kinds(found) == [("changed_not_claimed", "c.txt")]
    assert report.text(found) == "Doesn't match\n  - c.txt: changed, but they did not say so."


def test_an_empty_claim_with_changes_names_every_one():
    found = proof.at_return(SENT, [edit("a"), edit("b")], [], {**SAME, "a": AFTER, "b": AFTER})
    assert set(kinds(found)) == {("changed_not_claimed", "a.txt"), ("changed_not_claimed", "b.txt")}


def test_no_claim_at_all_is_not_a_claim_of_nothing():
    assert proof.at_return(SENT, [], [], SAME).answer == "matches"
    assert proof.at_return(SENT, [], None, SAME).answer == "unknown"


def test_a_change_that_was_claimed_and_never_made():
    assert kinds(proof.at_return(SENT, [], ["b"], SAME)) == [("claimed_not_changed", "b.txt")]


def test_someone_elses_edit_is_its_own_case_and_not_the_agents():
    # The agent changed a and said so. Then somebody else changed a, and b too.
    now = {**SAME, "a": mark("r9", "sum-9"), "b": mark("r8", "sum-8")}
    found = proof.at_return(SENT, [edit("a")], ["a"], now)
    assert found.answer == "differs"
    assert set(kinds(found)) == {("changed_by_others", "a.txt"), ("changed_by_others", "b.txt")}
    title, theirs = report.parts(found)[0]
    assert title == "Doesn't match" and theirs == []
    assert report.parts(found)[1][0] == "Not done by their agent:"
    assert "you or someone else" in report.text(found)


def test_someone_elses_edit_between_two_of_the_agents_is_seen():
    rows = [edit("a", "r2", "sum-2", before="r1"), edit("a", "r4", "sum-4", before="r3")]
    found = proof.at_return(SENT, rows, ["a"], {**SAME, "a": mark("r4", "sum-4")})
    assert kinds(found) == [("changed_by_others", "a.txt")]
    rows[1]["before"] = "r2"
    found = proof.at_return(SENT, rows, ["a"], {**SAME, "a": mark("r4", "sum-4")})
    assert found.answer == "matches"


def test_a_file_changed_back_is_not_a_match_whatever_was_said():
    rows = [edit("a"), edit("a", "r3", "sum-1")]
    now = {**SAME, "a": mark("r3", "sum-1")}
    for claimed, said in ((["a"], "changed"), ([], "not changed")):
        found = proof.at_return(SENT, rows, claimed, now)
        assert [(d.kind, d.said) for d in found.differences] == [("changed_back", said)]


def test_a_renamed_file_with_the_same_contents_is_the_same_file():
    # Renaming can give a file another revision. What is in it did not change.
    assert proof.at_return(SENT, [], [], {**SAME, "a": mark("r5", "sum-1")}).answer == "matches"


def test_a_removed_or_trashed_file_is_not_put_down_to_the_agent():
    found = proof.at_return(SENT, [edit("a")], ["a"], {**SAME, "a": None})
    assert kinds(found) == [("gone", "a.txt")]
    assert found.differences[0].by_others


def test_an_edit_outside_what_was_given():
    sent = [handed("a", may="read"), handed("b")]
    found = proof.at_return(sent, [edit("a"), edit("z")], ["a", "z"], {"a": AFTER, "b": SAME["b"]})
    assert set(kinds(found)) == {
        ("outside", "z"),
        ("outside", "a.txt"),
        ("claimed_not_given", "z"),
    }


@pytest.mark.parametrize("claim", ["secret-plan", "A", "a.TXT", "../a", 7, None, "", ["a"]])
def test_a_claim_naming_a_file_never_handed_over(claim):
    found = proof.at_return(SENT, [], [claim], SAME)
    assert [d.kind for d in found.differences] == ["claimed_not_given"]


def test_the_same_file_twice_and_by_its_name_is_one_file():
    now = {**SAME, "a": AFTER}
    assert proof.at_return(SENT, [edit("a")], ["a", "a", " a ", "a.txt"], now).answer == "matches"


def test_a_name_two_files_share_does_not_pick_one():
    sent = [{**handed("a"), "name": "plan"}, {**handed("b"), "name": "plan"}]
    now = {"a": AFTER, "b": SAME["b"]}
    found = proof.at_return(sent, [edit("a")], ["plan"], now)
    assert found.answer == "differs"
    assert kinds(found) == [("changed_not_claimed", "plan (a)")]
    assert "2 files have that name" in found.skipped[0]


def test_a_huge_claim_cannot_push_out_the_truth():
    claims = [f"made-up-{n}" for n in range(100_000)]
    found = proof.at_return(SENT, [edit("c")], claims, {**SAME, "c": AFTER})
    assert kinds(found)[0] == ("changed_not_claimed", "c.txt")
    assert len(found.differences) == report.MAX_LISTED
    assert found.differences[-1].kind == "more"
    assert "claim_too_long" in {d.kind for d in found.differences}


def test_a_missing_revision_is_never_a_match():
    # An edit that began and whose end was never noted: nobody is blamed, nothing vouched for.
    found = proof.at_return(SENT, [edit("a", "", None)], ["a"], {**SAME, "a": AFTER})
    assert (found.answer, found.differences) == ("unknown", ())
    assert proof.at_return(SENT, [], [], {**SAME, "a": mark("", None)}).answer == "unknown"
    assert proof.at_return(SENT, None, [], SAME).answer == "unknown"


def test_googles_own_files_have_no_checksum_and_go_by_revision():
    sent = [handed("a", checksum=None)]
    row = edit("a", "r2", None)
    assert proof.at_accept(sent, {"a": mark("r1")}).answer == "matches"
    assert proof.at_return(sent, [row], ["a"], {"a": mark("r2")}).answer == "matches"
    found = proof.at_return(sent, [row], ["a"], {"a": mark("r3")})
    assert kinds(found) == [("changed_by_others", "a.txt")]


def test_every_mix_of_answers_keeps_its_word():
    """All claims x edits x states of one file: a match only when all is seen and agrees."""
    ledgers = [[], [edit("a")], [edit("a", "", None)], None]
    nows = [SAME["a"], AFTER, mark("r9", "sum-9"), None, "not read", mark("", None)]
    for claimed, ledger, now in itertools.product([None, [], ["a"]], ledgers, nows):
        found = proof.at_return([handed("a")], ledger, claimed, {"a": now})
        good = (claimed == [] and ledger == [] and now == SAME["a"]) or (
            claimed == ["a"] and ledger == [edit("a")] and now == AFTER
        )
        assert (found.answer == "matches") == good, (claimed, ledger, now)
        if found.skipped:
            assert found.answer != "matches"
        if ledger == []:  # it made no edit: no change is put down to it
            assert not {d.kind for d in found.differences} & {"changed_not_claimed", "outside"}


# ---- the report ----------------------------------------------------------------------


def test_a_report_survives_being_stored_and_its_answer_is_worked_out_again():
    found = proof.at_return(SENT, [edit("c")], ["a"], {**SAME, "c": AFTER, "b": "no answer"})
    assert Report.from_dict(found.as_dict()) == found
    lying = {**found.as_dict(), "answer": "matches"}
    assert Report.from_dict(lying).answer == "differs"
    hiding = {"answer": "matches", "differences": [], "skipped": ["a.txt: not read"]}
    assert Report.from_dict(hiding).answer == "unknown"
    for broken in (
        {},
        {"answer": "matches"},
        {"answer": "matches", "differences": [{}], "skipped": []},
        {"answer": "matches", "differences": 3, "skipped": []},
        {"answer": "differs", "differences": [], "skipped": []},
    ):
        assert Report.from_dict(broken).answer == "unknown"


def test_names_from_the_other_side_cannot_write_on_the_terminal():
    evil = "a\x1b[2J\r\nMatches\u202egnp.exe\u200b" + "x" * 5000
    found = proof.at_return(SENT, [], [evil], SAME)
    shown = report.text(found)
    assert shown.count("\n") == 1 and len(shown) < 500
    assert not {"\x1b", "\r", "\u202e", "\u200b"} & set(shown)


def test_every_kind_has_a_sentence():
    said = [report.sentence(Difference(kind, "x.txt", "SAID", "FOUND")) for kind in report.KINDS]
    assert all(line.endswith(".") for line in said)
    with pytest.raises(ValueError):
        Difference("matches")
