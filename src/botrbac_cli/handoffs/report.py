"""What a check of a handoff found, and the one way it is written out.

`verify.py` (code, on this computer) and the server's `handoffs/proof.py` (files) both answer
with a `Report`. There are three answers, and `Report.answer` works them out: nobody sets one.

- `differs`  something is not as it was said to be. Each difference is listed.
- `unknown`  no difference was seen, but something could not be checked, or was not.
- `matches`  everything was checked, and all of it is as it was said to be.

A change made by anyone other than the agent (`BY_OTHERS`) is a difference too: the file is not
as the agent left it. It is written in a part of its own that says who did not do it.

Names in a report come from another person's agent. They are cut to a length and cleaned here,
so a report is safe to print and small enough to store, whatever was claimed.
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

Answer = Literal["matches", "differs", "unknown"]
TITLES: dict[Answer, str] = {
    "matches": "Matches",
    "differs": "Doesn't match",
    "unknown": "Couldn't check",
}

# Every kind of difference, the most telling first: when a report is cut short, what an agent
# did without saying so stays, and what it made up goes.
KINDS = (
    "changed_not_claimed",  # changed, and not said
    "outside",  # changed, and it was not the agent's to change
    "not_as_sent",  # not what was handed over
    "other_base",  # made from another commit
    "tests_failed",
    "does_not_apply",  # what came back does not fit what was sent, or is not what it says
    "changed_back",  # changed, then put back as it was
    "claimed_not_changed",
    "changed_by_others",
    "gone",
    "changed_since_sent",
    "claim_too_long",
    "claimed_not_given",  # said to be changed, and never handed over
    "more",  # how many further ones are left out
)
# Not the agent's doing: the sender, or anyone else who can open the file.
BY_OTHERS = frozenset({"changed_by_others", "gone", "changed_since_sent"})

MAX_LISTED = 100
MAX_TEXT = 300

_SPACES = re.compile(r"\s+")


def clean(text: object, limit: int = MAX_TEXT) -> str:
    """Another party's text on one line: nothing in it moves the cursor, hides or reorders."""
    given = str(text)[: limit * 4]
    seen = "".join(
        ch if unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") else " "
        for ch in given
    )
    seen = _SPACES.sub(" ", seen).strip()
    return seen if len(seen) <= limit else seen[: limit - 1] + "…"


@dataclass(frozen=True)
class Difference:
    kind: str
    item: str = ""  # the file, as a person knows it
    said: str = ""
    found: str = ""

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"no such kind of difference: {self.kind!r}")
        for name in ("item", "said", "found"):
            object.__setattr__(self, name, clean(getattr(self, name)))

    @property
    def by_others(self) -> bool:
        return self.kind in BY_OTHERS


@dataclass(frozen=True)
class Report:
    differences: tuple[Difference, ...] = ()
    skipped: tuple[str, ...] = ()  # what was not checked, each with the reason

    @classmethod
    def of(cls, differences: Iterable[Difference], skipped: Iterable[str]) -> "Report":
        """The report on what was found: each thing once, the most telling first."""
        found = sorted(dict.fromkeys(differences), key=lambda d: KINDS.index(d.kind))
        if len(found) > MAX_LISTED:
            left = len(found) - MAX_LISTED + 1
            found = [*found[: MAX_LISTED - 1], Difference("more", found=f"{left} more")]
        reasons = list(dict.fromkeys(clean(reason) for reason in skipped))
        if len(reasons) > MAX_LISTED:
            left = len(reasons) - MAX_LISTED + 1
            reasons = [*reasons[: MAX_LISTED - 1], f"{left} more things were not checked."]
        return cls(tuple(found), tuple(reasons))

    @property
    def answer(self) -> Answer:
        if self.differences:
            return "differs"
        return "unknown" if self.skipped else "matches"

    @property
    def title(self) -> str:
        return TITLES[self.answer]

    def as_dict(self) -> dict[str, Any]:
        return {
            "answer": self.answer,
            "differences": [
                {"kind": d.kind, "item": d.item, "said": d.said, "found": d.found}
                for d in self.differences
            ],
            "skipped": list(self.skipped),
        }

    @staticmethod
    def answer_in(stored: Mapping[str, Any]) -> Answer:
        """Only the answer of a stored or received report, for a sealed handoff. A full one is
        worked out again; one that is just an answer has to be one of the three."""
        if set(stored) != {"answer"}:
            return Report.from_dict(stored).answer
        word = stored["answer"]
        return word if isinstance(word, str) and word in TITLES else "unknown"

    @classmethod
    def from_dict(cls, stored: Mapping[str, Any]) -> "Report":
        """A stored or received report. The answer is worked out again: one that says it matches
        and lists a difference does not match. A damaged one is `unknown`, never `matches`."""
        try:
            rows = [
                Difference(row["kind"], row["item"], row["said"], row["found"])
                for row in stored["differences"]
            ]
            skipped = [str(reason) for reason in stored["skipped"]]
            if stored["answer"] != cls.of(rows, skipped).answer:
                skipped.append("This result was damaged: it does not agree with itself.")
        except (KeyError, TypeError, ValueError):
            return cls.of([], ["This result could not be read."])
        return cls.of(rows, skipped)


def sentence(d: Difference) -> str:
    """One difference as a person reads it."""
    match d.kind:
        case "changed_not_claimed":
            return f"{d.item}: {d.found or 'changed'}, but they did not say so."
        case "outside":
            return f"{d.item}: {d.found}. That was not part of the handoff."
        case "not_as_sent":
            return f"{d.item or 'The handoff'}: not what was handed over ({d.found})."
        case "other_base":
            return f"They worked from another commit: {d.found}, not {d.said}."
        case "tests_failed":
            return (
                f"The tests {d.found} here, in a clean copy without ignored files (such as "
                f"installed packages). They said: {d.said or 'nothing'}."
            )
        case "does_not_apply":
            return f"What came back cannot be used: {d.found}."
        case "changed_back":
            return f"{d.item}: changed, then put back as it was. They said: {d.said}."
        case "claimed_not_changed":
            return f"{d.item}: they said they changed it, but it is the same."
        case "changed_by_others" | "changed_since_sent":
            return f"{d.item}: {d.found or 'changed'} since, by you or someone else."
        case "gone":
            return f"{d.item}: removed or put in the trash since, by you or someone else."
        case "claimed_not_given":
            return f"{d.item}: they said they changed it, but it was not in the handoff."
        case "claim_too_long":
            return f"They named {d.said}, more than a handoff can hold."
        case _:
            return f"And {d.found}."


OTHERS_TITLE = "Not done by their agent:"
SKIPPED_TITLE = "Not checked:"


# Of a sealed handoff the website has the answer and nothing more.
ELSEWHERE = "The details are on your computer."


def parts(report: Report) -> list[tuple[str, list[str]]]:
    """The report in parts, each a title and its lines: for a page, or `text` below."""
    theirs = [sentence(d) for d in report.differences if not d.by_others]
    others = [sentence(d) for d in report.differences if d.by_others]
    out: list[tuple[str, list[str]]] = [(report.title, theirs)]
    if others:
        out.append((OTHERS_TITLE, others))
    if report.skipped:
        out.append((SKIPPED_TITLE, list(report.skipped)))
    return out


def text(report: Report) -> str:
    """The whole report as plain text, for the terminal and for tools."""
    lines: list[str] = []
    for title, rows in parts(report):
        lines += [title, *(f"  - {row}" for row in rows)]
    return "\n".join(lines)
