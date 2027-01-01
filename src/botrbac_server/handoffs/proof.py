"""Did the handoff go as they say? Worked out from Drive's own marks, with no model and no store.

`at_accept` compares what was handed over with the files now. `at_return` compares what the agent
says it changed with the edits it really made, and with the files now. Both answer with the
`Report` the terminal uses for code (`botrbac_cli/handoffs/report.py`).

What goes in:

- `sent`: the handoff's items, `{id, name, may, sent: {revision, checksum}}`.
- `ledger`: one row for each edit made through the handoff, in order, `{item, revision, checksum}`,
  and `before`, the revision the edit replaced, when it is known. A row whose revision is empty
  is an edit that began and whose end was not noted. None: the ledger could not be read.
- `claimed`: the ids (or names) the agent says it changed. None: it did not say.
- `now`: for each file id `{revision, checksum}`, or None when the file is gone or in the trash, or
  text saying why it could not be read.

A revision is whatever changes when the file does. Google's own files (Docs, Sheets) have no
checksum: they are compared by revision alone, and "put back as it was" cannot be seen for them.

Whose doing a change was is read from the ledger and nothing else. A revision that is not in it
was made by the sender or someone else, and is never put down to the agent.
"""

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from botrbac_cli.handoffs.report import Difference, Report

Mark = Mapping[str, Any]
Now = Mapping[str, "Mark | str | None"]

# A claim longer than this is not read to the end: a handoff holds 20 files.
MAX_CLAIMED = 100


def _text(mark: Mark | None, key: str) -> str:
    value = mark.get(key) if mark is not None else None
    return value if isinstance(value, str) else ""


def _same(one: Mark | None, other: Mark | None) -> bool | None:
    """Whether two marks are of the same contents. None: there is nothing to tell by."""
    sums = _text(one, "checksum"), _text(other, "checksum")
    if all(sums):
        return sums[0] == sums[1]
    revisions = _text(one, "revision"), _text(other, "revision")
    if all(revisions):
        return revisions[0] == revisions[1]
    return None


class _Names:
    """How each item is written in a report: its name, and its id too when two share a name."""

    def __init__(self, sent: Sequence[Mapping[str, Any]]):
        self.items = {str(item["id"]): str(item.get("name") or item["id"]) for item in sent}
        self._count = Counter(self.items.values())

    def __call__(self, item_id: str) -> str:
        name = self.items.get(item_id, item_id)
        return name if self._count[name] <= 1 else f"{name} ({item_id})"

    def find(self, claim: str) -> list[str]:
        """The items a claim can mean: an id, or else a name exactly as it was sent."""
        claim = claim.strip()
        if claim in self.items:
            return [claim]
        return [item_id for item_id, name in self.items.items() if name == claim]


def at_accept(sent: Sequence[Mapping[str, Any]], now: Now) -> Report:
    """Did the receiver get exactly what was handed over?"""
    names = _Names(sent)
    differences: list[Difference] = []
    skipped = [] if sent else ["No files were noted when it was sent."]
    for item in sent:
        item_id, name = str(item["id"]), names(str(item["id"]))
        found = now.get(item_id, "it was not looked at")
        if found is None:
            differences.append(Difference("gone", name))
        elif isinstance(found, str):
            skipped.append(f"{name}: {found}")
        else:
            same = _same(item.get("sent"), found)
            if same is None:
                skipped.append(f"{name}: there is no version to compare.")
            elif not same:
                differences.append(Difference("changed_since_sent", name))
    return Report.of(differences, skipped)


def at_return(
    sent: Sequence[Mapping[str, Any]],
    ledger: Iterable[Mapping[str, Any]] | None,
    claimed: Iterable[object] | None,
    now: Now,
) -> Report:
    """Did the agent change what it says it changed, and nothing else?"""
    names = _Names(sent)
    differences: list[Difference] = []
    skipped = [] if sent else ["No files were noted when it was sent."]

    edits: dict[str, list[Mapping[str, Any]]] = {}
    if ledger is None:
        skipped.append("The list of edits made through the handoff could not be read.")
    for row in ledger or ():
        edits.setdefault(str(row.get("item") or ""), []).append(row)

    said, extra = _claims(claimed, names, skipped)
    differences += extra

    for item_id in edits:
        if item_id not in names.items:
            differences.append(Difference("outside", item_id or "a file", found="changed"))
    for item in sent:
        item_id, name = str(item["id"]), names(str(item["id"]))
        rows = edits.get(item_id, [])
        start: Mark | None = item.get("sent")
        if rows and item.get("may") != "edit":
            differences.append(Difference("outside", name, "read only", "changed"))
        if ledger is not None:
            differences += _against_claim(name, start, rows, said, item_id)
        _against_now(name, start, rows, now.get(item_id, "it was not looked at"),
                     differences, skipped)  # fmt: skip
    return Report.of(differences, skipped)


def _claims(
    claimed: Iterable[object] | None, names: _Names, skipped: list[str]
) -> tuple[set[str] | None, list[Difference]]:
    if claimed is None:
        skipped.append("They did not say which files they changed.")
        return None, []
    said: set[str] = set()
    extra: list[Difference] = []
    every = list(claimed)
    if len(every) > MAX_CLAIMED:
        extra.append(Difference("claim_too_long", said=f"{len(every)} files"))
    for claim in every[:MAX_CLAIMED]:
        found = names.find(claim) if isinstance(claim, str) else []
        if len(found) == 1:
            said.add(found[0])
        elif found:
            skipped.append(f"They named {claim}, and {len(found)} files have that name.")
        else:
            extra.append(Difference("claimed_not_given", str(claim), "changed", "not handed over"))
    return said, extra


def _against_claim(
    name: str,
    start: Mark | None,
    rows: list[Mapping[str, Any]],
    said: set[str] | None,
    item_id: str,
) -> list[Difference]:
    """What they said about this file, against the edits they made."""
    if said is None:
        return []
    claims = item_id in said
    if not rows:
        return [Difference("claimed_not_changed", name, "changed", "the same")] if claims else []
    before, after = _text(start, "checksum"), _text(rows[-1], "checksum")
    if before and before == after:
        words = "changed" if claims else "not changed"
        return [Difference("changed_back", name, words, "the same as when it was sent")]
    return [] if claims else [Difference("changed_not_claimed", name, "not changed", "changed")]


def _against_now(
    name: str,
    start: Mark | None,
    rows: list[Mapping[str, Any]],
    found: Mark | str | None,
    differences: list[Difference],
    skipped: list[str],
) -> None:
    """The file as the agent left it, against the file now."""
    others = Difference("changed_by_others", name)
    # Someone else's edit between two of the agent's: each edit notes what it replaced.
    last: Mark | None = start
    for row in rows:
        before = {"revision": row.get("before")}
        known = {"revision": _text(last, "revision")}
        if _same(known, before) is False:
            differences.append(others)
        last = row
    unfinished = any(not _text(row, "revision") for row in rows)
    if unfinished:
        skipped.append(f"{name}: how one of their edits ended was not noted.")
    if found is None:
        differences.append(Difference("gone", name))
        return
    if isinstance(found, str):
        skipped.append(f"{name}: {found}")
        return
    same = _same(last, found)
    if same is None:
        if not unfinished:
            skipped.append(f"{name}: there is no version to compare.")
    elif not same and not unfinished:
        differences.append(others)
