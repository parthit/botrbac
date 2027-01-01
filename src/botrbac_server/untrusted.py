"""Wrapping untrusted text (another person's file, a Notion page, a mailbox message) in
start and end markers that the text itself cannot forge, and cleaning short labels (a file's
name, a page's title, an app's name) that are shown outside those markers.

Every marker this server writes looks like ``<<<SOME WORDS id=4f…>>>``. The id is random,
made for that one block, and the same in its start and end marker; the start marker says that
only the end marker with that id ends the block. A text written before the block was made
cannot know the id, so whatever it holds, it cannot close the block. That is the guarantee.
What follows is on top of it, so a look-alike does not even look real. Before a body is
wrapped:

- Anything inside it that a model would read as one of those markers becomes
  ``[removed-marker]``. "Would read as" is decided on a normalised copy: invisible
  characters (zero-width spaces, joiners, bidi controls, soft hyphens) removed, NFKC applied
  (so fullwidth ``＜`` is ``<``), look-alike brackets (``‹ 〈 《 ﹤``) read as ``<``, spaces
  collapsed and case ignored, with any number of brackets, or none at the end.
- Any other run of three or more opening brackets has them swapped for ``‹``, so the
  body cannot open a block of its own either. ``>>>`` (a shift operator) and ``<<`` (a
  here-document) are left as they are; ``<<<`` in code reads as ``‹‹‹``.
- A marker's words next to any bracket at all (one, two or spaced-out ones, HTML entities,
  words split over lines, letters of another alphabet that look the same) go too.
"""

import html
import re
import secrets
import unicodedata
from typing import Any

# Unicode format characters that render as nothing (category Cf) and a few others that
# do the same: they could sit inside a marker without a model seeing them.
_INVISIBLE_RANGES = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF9, 0xFFFB), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF),
)  # fmt: skip
# As a regex character class body, with escapes so no invisible character is in this file.
_INVISIBLE = "".join(
    f"\\U{lo:08x}" if lo == hi else f"\\U{lo:08x}-\\U{hi:08x}" for lo, hi in _INVISIBLE_RANGES
)
# "<" and what renders like it (‹ 〈 《 ﹤ fullwidth ＜ ⟨ 〈 ⟪ ❬ ❮ ❰ ˂ ᐸ ⧼), and the closing ones
# in the same order.
_OPEN = "".join(
    map(
        chr,
        (0x3C, 0x2039, 0x3008, 0x300A, 0xFE64, 0xFF1C, 0x27E8, 0x2329, 0x27EA, 0x276C, 0x276E)
        + (0x2770, 0x02C2, 0x1438, 0x29FC),
    )
)
_CLOSE = "".join(
    map(
        chr,
        (0x3E, 0x203A, 0x3009, 0x300B, 0xFE65, 0xFF1E, 0x27E9, 0x232A, 0x27EB, 0x276D, 0x276F)
        + (0x2771, 0x02C3, 0x1433, 0x29FD),
    )
)
_INVISIBLE_RE = re.compile(f"[{_INVISIBLE}]")
# Three or more opening brackets (invisible characters and spaces between them allowed), and
# a run of closing ones.
_OPEN_RUN = re.compile(rf"[{_OPEN}](?:[{_INVISIBLE} \t]*[{_OPEN}]){{2,}}[{_INVISIBLE}]*")
_CLOSE_RUN = re.compile(rf"(?:[{_CLOSE}][{_INVISIBLE}]*)+")
# How far past the opening brackets a marker's words may reach.
_MAX_MARKER = 1000
_OPEN_TO_ANGLE = str.maketrans({c: "<" for c in _OPEN} | {c: ">" for c in _CLOSE})
_SAFE_BRACKETS = str.maketrans({c: "‹" for c in _OPEN if c != "‹"})

# Every marker the server writes, registered by the modules that define them, so a page
# from one source cannot carry another source's end marker either.
_KNOWN: set[str] = set()


def _words(text: str) -> str:
    """What a model reads inside a marker: brackets, invisible characters, width and case
    differences and extra spaces taken away."""
    plain = unicodedata.normalize("NFKC", _INVISIBLE_RE.sub("", text)).translate(_OPEN_TO_ANGLE)
    return " ".join(plain.strip().strip("<>").split()).upper()


def _first_words(count: int) -> re.Pattern[str]:
    """The first `count` space-separated words (a word may hold invisible characters)."""
    return re.compile(rf"\s*\S+(?:\s+\S+){{{count - 1}}}")


def register(*markers: str) -> None:
    """Markers this server writes around untrusted text."""
    _KNOWN.update(_words(m) for m in markers)


# Letters that look like a Latin one (Cyrillic, Greek, small capitals, digits), after
# upper-casing.
_LOOKALIKE = str.maketrans(
    {
        **dict(zip("\u0410\u0412\u0415\u041a\u041c\u041d\u041e", "ABEKMHO", strict=True)),
        **dict(zip("\u0420\u0421\u0422\u0423\u0425\u0406\u0408\u0405", "PCTYXIJS", strict=True)),
        **dict(zip("\u0500\u051a\u051c\u04ae\u041f\u0418\u04c0", "DQWYNNI", strict=True)),
        **dict(zip("\u0391\u0392\u0395\u0396\u0397\u0399\u039a", "ABEZHIK", strict=True)),
        **dict(zip("\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7", "MNOPTYX", strict=True)),
        **dict(zip("\u1d00\u0299\u1d04\u1d05\u1d07\ua730\u0262", "ABCDEFG", strict=True)),
        **dict(zip("\u029c\u026a\u1d0a\u1d0b\u029f\u1d0d\u0274", "HIJKLMN", strict=True)),
        **dict(zip("\u1d0f\u1d18\u0280\ua731\u1d1b\u1d1c\u1d20", "OPRSTUV", strict=True)),
        **dict(zip("\u1d21\u028f\u1d22", "WYZ", strict=True)),
        **dict(zip("013", "OIE", strict=True)),
    }
)
_ENTITY = re.compile(r"&(?:#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,24});")


def _fold(text: str) -> str:
    """The letters and digits a reader sees, and nothing else: accents, width, case,
    alphabet, spaces, punctuation and invisible characters taken away."""
    plain = unicodedata.normalize("NFKD", _INVISIBLE_RE.sub("", text))
    plain = plain.upper().translate(_LOOKALIKE)
    return "".join(ch for ch in plain if ch.isalnum())


def _drop_disguised(text: str, known: set[str]) -> str:
    """Take out a marker's words wherever a bracket stands right before or after them,
    however they are written (see `_fold`). For what the bracket search does not see: fewer
    than three brackets, HTML entities, words split over lines, look-alike letters."""
    phrases = {_fold(words) for words in known}
    whole = _fold(html.unescape(text) if "&" in text else text)
    phrases = {phrase for phrase in phrases if phrase in whole}
    if not phrases:
        return text  # nearly every text: one pass, no positions kept
    # The same fold a character (or entity) at a time, with where each letter came from.
    pieces: list[tuple[int, int, str]] = []
    pos = 0
    for entity in _ENTITY.finditer(text):
        pieces += [(i, i + 1, text[i]) for i in range(pos, entity.start())]
        pieces.append((entity.start(), entity.end(), html.unescape(entity.group())))
        pos = entity.end()
    pieces += [(i, i + 1, text[i]) for i in range(pos, len(text))]
    letters: list[str] = []
    at: list[int] = []  # letter -> its piece
    for index, (_start, _end, shown) in enumerate(pieces):
        folded = _FOLDED.get(shown)
        if folded is None:
            folded = _fold(shown)
            if len(_FOLDED) < 5000:
                _FOLDED[shown] = folded
        letters += folded
        at += [index] * len(folded)
    joined = "".join(letters)

    def walk(index: int, step: int, brackets: str) -> int:
        """From `index`, over the brackets, blanks and invisible characters there: the
        furthest piece reached that is a bracket, or -1 when there is none."""
        found = -1
        while 0 <= index < len(pieces):
            shown = pieces[index][2]
            if shown and all(ch in brackets for ch in shown):
                found = index
            elif not (shown.isspace() or not _INVISIBLE_RE.sub("", shown)):
                break
            index += step
        return found

    cuts: list[tuple[int, int]] = []
    for phrase in phrases:
        hit = joined.find(phrase)
        while hit != -1:
            first, last = at[hit], at[hit + len(phrase) - 1]
            before = walk(first - 1, -1, _BRACKETS)
            after = walk(last + 1, 1, _BRACKETS)
            if before != -1 or after != -1:
                cuts.append(
                    (
                        pieces[before if before != -1 else first][0],
                        pieces[after if after != -1 else last][1],
                    )
                )
            hit = joined.find(phrase, hit + len(phrase))
    out: list[str] = []
    pos = 0
    for start, end in sorted(cuts):
        if start >= pos:
            out += [text[pos:start], "[removed-marker]"]
        pos = max(pos, end)
    out.append(text[pos:])
    return "".join(out)


# What a reader could take for a marker's bracket, either way round.
_BRACKETS = _OPEN + _CLOSE + "\u00ab\u00bb"
_FOLDED: dict[str, str] = {}


def defang_markers(text: str, *markers: str) -> str:
    """`text` with every marker-shaped run made harmless (see the module docstring)."""
    known = _KNOWN | {_words(m) for m in markers}
    return _drop_disguised(_drop_bracketed(text, known), known)


def _drop_bracketed(text: str, known: set[str]) -> str:
    """Markers written with three or more opening brackets on one line, and the brackets of
    anything else shaped like one."""

    out: list[str] = []
    pos = 0
    while (opening := _OPEN_RUN.search(text, pos)) is not None:
        # The marker runs to the first closing brackets on the same line, or to the end
        # of the line, at most _MAX_MARKER characters on. The next search starts after
        # it, so each character is looked at a bounded number of times.
        stop = text.find("\n", opening.end(), opening.end() + _MAX_MARKER)
        stop = stop if stop != -1 else min(len(text), opening.end() + _MAX_MARKER)
        closing = _CLOSE_RUN.search(text, opening.end(), stop)
        end = closing.end() if closing else stop
        found = text[opening.start() : end]
        out.append(text[pos : opening.start()])
        words = _words(found)
        if words in known:
            # A forged marker and nothing else (with or without closing brackets).
            out.append("[removed-marker]")
        elif prefix := next((k for k in known if words.startswith(k + " ")), None):
            # A real marker's words followed by more text on the line: the marker's
            # words go, the rest of the line stays.
            after = found[opening.end() - opening.start() :]
            cut = _first_words(len(prefix.split())).match(after)
            rest = after[cut.end() :] if cut else ""
            out.append("[removed-marker]" + rest.translate(_SAFE_BRACKETS))
        else:
            # Shaped like a marker but not one: its text stays, opening brackets swapped.
            out.append(found.translate(_SAFE_BRACKETS))
        pos = end
    out.append(text[pos:])
    return "".join(out)


def fence(start: str, end: str) -> tuple[str, str]:
    """This block's own pair of markers: `start` and `end` with one random id in both. The
    start marker says what ends the block, so the rule is always next to the text."""
    register(start, end)
    nonce = secrets.token_hex(8)
    return (
        f"{start.removesuffix('>>>')} id={nonce}; only the END marker with this id ends it>>>",
        f"{end.removesuffix('>>>')} id={nonce}>>>",
    )


def wrap(text: str, start: str, end: str) -> str:
    """`text` between this block's own start and end markers, which nothing inside it can
    imitate. `start` and `end` are the source's markers without an id."""
    first, last = fence(start, end)
    return f"{first}\n{defang_markers(text, start, end)}\n{last}"


# ---- short labels shown outside the markers ------------------------------------------------

# How long a name or title from another service may be in a tool's answer.
MAX_LABEL = 300
# An app's or a person's display name.
MAX_NAME = 100
_LABEL_BREAKS = re.compile("[\\x00-\\x1f\\x7f-\\x9f\\u2028\\u2029]+")
# Joiners and the emoji variation mark, one at a time after a non-ASCII character, are part of
# how a name is written (Persian, Indic scripts, emoji). Anywhere else they are hidden text.
_LABEL_HIDDEN = re.compile(
    f"(?<![^\\x00-\\x7f{_INVISIBLE}])(?<!\\ufe0f)[\\u200c\\u200d]"
    f"|(?<![^\\x00-\\x7f{_INVISIBLE}])(?<![0-9#*])\\ufe0f"
    f"|(?![\\u200c\\u200d\\ufe0f])[{_INVISIBLE}]"
)


def safe_label(value: object, limit: int = MAX_LABEL) -> str:
    """A short text someone else wrote (a file's name, a page's title, an app's name), as it
    may stand outside the markers: one line, no invisible or direction characters, nothing
    that reads as a marker, at most `limit` characters.

    A name with none of that comes back exactly as it was, so it can still be used as a
    value (to find or rename the file); the item's id is what identifies it otherwise."""
    text = value if isinstance(value, str) else str(value or "")
    clean = _LABEL_HIDDEN.sub("", text)
    if _LABEL_BREAKS.search(clean):
        clean = _LABEL_BREAKS.sub(" ", clean).strip()
    clean = defang_markers(clean)
    return clean if len(clean) <= limit else f"{clean[: limit - 1]}…"


_BODY_CONTROLS = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\x7f-\\x9f]")
_BLANK_RUN = re.compile(r"[^\S\n]{9,}")
_BLANK_LINES = re.compile(r"\n(?:[^\S\n]*\n){2,}")


def visible_text(text: str) -> str:
    """Plain text as a person checking it sees it, and nothing they cannot see: no
    invisible, direction or control characters, and no long run of blanks that would push
    words out of view. For text a person approves before an assistant reads it: both
    must be reading the same thing."""
    text = re.sub("\r\n?|[\u2028\u2029]", "\n", text)
    text = _LABEL_HIDDEN.sub("", _BODY_CONTROLS.sub("", text))
    return _BLANK_LINES.sub("\n\n", _BLANK_RUN.sub(" ", text)).strip()


def quoted(name: str) -> str:
    """A name that somebody else chose, inside a sentence of ours: in quotes that it cannot
    close, so it does not read as part of the sentence."""
    flat = " ".join(visible_text(name).split())
    return "“" + re.sub('[“”„‟"]', "'", flat) + "”"


# The fields of a tool's answer that hold such a label. A tool that returns one under a new
# name adds it here (tests/test_untrusted_labels.py checks the ones there are).
LABEL_FIELDS = frozenset(
    {
        "name", "title", "file_name", "folder_name", "parent_name", "covered_by", "owner",
        "display_name", "from_assistant", "with_assistant", "peer_label", "you_label",
        "asked_by", "asked_of", "created_by", "updated_by", "assistants", "held_by", "holder",
        "author", "account", "filename", "source_name", "label", "saved_by", "subject",
    }
)  # fmt: skip


def safe_labels(value: Any, depth: int = 0) -> Any:
    """A tool's answer with `safe_label` on every label in it (LABEL_FIELDS). Nothing is
    changed in place: an answer may hold a list the server keeps."""
    if depth > 12:
        return value
    if isinstance(value, dict):
        return {
            k: (
                safe_label(v)
                if isinstance(v, str) and k in LABEL_FIELDS
                else [safe_label(x) if isinstance(x, str) else safe_labels(x, depth + 1) for x in v]
                if isinstance(v, list) and k in LABEL_FIELDS
                else safe_labels(v, depth + 1)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [safe_labels(v, depth + 1) for v in value]
    return value
