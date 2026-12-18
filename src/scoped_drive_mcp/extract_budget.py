"""What every extractor shares: the errors, the `Extracted` result and the `_Budget` of
work one file may cost, with the allowances the budget enforces.

A work allowance is defined in the module whose code reads it, and only there: the ones
here are those `_Budget` checks itself, the PDF ones are in extract_pdf.py, and so on. A
test that changes one sets it on that module.
"""

import re
from dataclasses import dataclass

# Work limits for one file, shared by all of its parts (see the module docstring).
# Parts read from one package: slides, sheets, headers and footers.
_PART_CAP = 1000
# XML elements and attributes parsed across every part, at least this many and more
# for a larger character limit. The defused parser costs about 2 us each.
_NODE_VISIT_CAP = 500_000
_NODES_PER_CHAR = 5
# Spreadsheet cells plus rows. Empty rows count: a few bytes of `<row/>` are still work.
_CELL_CAP = 2_000_000
# Element tags openpyxl reads from a workbook. It costs a few microseconds per element.
_XLSX_MARKUP_CAP = 500_000
# The shared-string table has its own allowance: a workbook of short unique strings
# keeps two or three tags per string there.
_XLSX_STRINGS_MARKUP_CAP = 2_000_000
# Tags openpyxl turns into an object it keeps: a cell format (<xf>), a number format
# (<numFmt>) and a rich-text run (<r>, <rPr>). Each costs many times a plain tag in time
# and memory, so each counts as this many tags against the allowances above. A real
# workbook has a few hundred of them; 450k <xf> in a 70 KB file cost 4 s and 235 MB.
_XLSX_OBJECT_WEIGHT = 10
_XLSX_OBJECT_TAG = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?(?:xf|numFmt|r|rPr)[\s/>]")

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAGIC = b"PK\x03\x04"


class ExtractError(Exception):
    """Text could not be extracted. The message is safe to show to the caller."""


class _OutOfBudget(ExtractError):
    """A work allowance ran out. Text read before it may still be returned, truncated."""


@dataclass(frozen=True)
class Extracted:
    """Text from a document. `truncated` is true when text past the end was not read,
    because of the character limit or because a work allowance ran out."""

    text: str
    truncated: bool = False


class _Budget:
    """The work one file may cost, shared by all of its parts.

    `full` turns true once the output has the characters the caller asked for; the
    extractors check it and stop early. Going over any other allowance raises
    `_OutOfBudget`; an extractor that has text by then returns it with `truncated` set.
    """

    def __init__(self, char_limit: int) -> None:
        self.char_goal = char_limit + 1
        self.node_cap = max(_NODE_VISIT_CAP, _NODES_PER_CHAR * char_limit)
        self.chars = 0
        self.parts = 0
        self.nodes = 0
        self.cells = 0
        self.markup = 0
        self.strings_markup = 0
        self.operations = 0
        # Set when an extractor stopped before the end for a reason other than `full`.
        self.truncated = False
        self.reason = ""

    @property
    def full(self) -> bool:
        return self.chars >= self.char_goal

    @property
    def room(self) -> int:
        """Characters still wanted."""
        return max(self.char_goal - self.chars, 0)

    def add_chars(self, count: int) -> None:
        self.chars += count

    def part(self) -> None:
        self.parts += 1
        if self.parts > _PART_CAP:
            raise ExtractError("file has too many parts to extract; use download_file")

    def node(self, count: int = 1, cap: int | None = None) -> None:
        self.nodes += count
        if self.nodes > (self.node_cap if cap is None else cap):
            raise _OutOfBudget("document is too complex to extract; use download_file")

    def cell(self, count: int) -> None:
        self.cells += count
        if self.cells > _CELL_CAP:
            raise _OutOfBudget("spreadsheet is too large to extract; use download_file")

    def xml_bytes(self, data: bytes, *, strings: bool = False) -> None:
        """Count the element tags in raw XML a library is about to parse, the costly
        ones (see `_XLSX_OBJECT_WEIGHT`) several times over."""
        tags = data.count(b"<") - data.count(b"</")
        heavy = sum(1 for _ in _XLSX_OBJECT_TAG.finditer(data))
        tags += heavy * (_XLSX_OBJECT_WEIGHT - 1)
        if strings:
            self.strings_markup += tags
            over = self.strings_markup > _XLSX_STRINGS_MARKUP_CAP
        else:
            self.markup += tags
            over = self.markup > _XLSX_MARKUP_CAP
        if over:
            raise _OutOfBudget("spreadsheet is too large to extract; use download_file")

    def stop(self, exc: ExtractError) -> None:
        """Note that an allowance ran out, so the text so far is all there will be."""
        self.truncated = True
        self.reason = self.reason or str(exc)

    def result(self, text: str, char_limit: int) -> "Extracted":
        """The text read so far. With none and an allowance spent, refuse instead."""
        if self.truncated and not text.strip():
            raise ExtractError(
                self.reason or "document is too complex to extract; use download_file"
            )
        return Extracted(text, self.truncated or len(text) > char_limit)


_SURROGATE = re.compile("[\ud800-\udfff]")


def clean_text(text: str) -> str:
    """`text` with no surrogate code points, which cannot be encoded as UTF-8 (and so
    could not be sent back). A pair, as RTF's \\u and some PDF fonts write a character
    past U+FFFF, becomes that character; a lone half becomes U+FFFD."""
    if text.isascii() or _SURROGATE.search(text) is None:
        return text
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def _sniff_kind(kind: str, data: bytes) -> str:
    """A .doc label on a zip (or the reverse) is a mislabeled Office file."""
    if kind == "doc" and data.startswith(_ZIP_MAGIC):
        return "docx"
    if kind == "docx" and data.startswith(_OLE_MAGIC):
        return "doc"
    if kind in {"pptx", "xlsx"} and data.startswith(_OLE_MAGIC):
        raise ExtractError("legacy Office binary is not a zip package; use download_file")
    return kind


def _clip(parts: list[str], limit: int) -> str:
    """Join sections with a newline so the next page, slide, or sheet does not run on."""
    out: list[str] = []
    size = 0
    for part in parts:
        if not part:
            continue
        if size >= limit:
            break
        if out:
            out.append("\n")
            size += 1
        out.append(part)
        size += len(part)
    return "".join(out)


def _add_block(blocks: list[str], text: str, budget: _Budget, *, counted: bool = False) -> None:
    """Keep a non-empty section and count it (unless its characters were `counted` as
    they were read) with the newline `_clip` puts before it."""
    if text:
        budget.add_chars((0 if counted else len(text)) + (1 if blocks else 0))
        blocks.append(text)
