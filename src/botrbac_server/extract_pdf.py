"""Text from PDF files, read with pypdf inside the file's budget.

pypdf's own limits are per stream and per page; `_PdfPages` charges the work a small file
can multiply (fonts, forms drawn again and again, strings a font expands) before pypdf
does it, and a deadline covers what the operator count cannot see.
"""

import io
import threading
import time
import zlib
from typing import Any

from .extract_budget import Extracted, ExtractError, _add_block, _Budget, _clip

# PDF content-stream work across all pages and the forms they draw, in operators. A
# form is charged by size each time it is drawn, before pypdf parses it again, and a
# font by the size of its tables each time pypdf builds it (once per page or form per
# font name). One unit is roughly 3 to 10 us of pypdf's time. A larger character limit
# allows more.
_PDF_OPERATION_CAP = 500_000
_PDF_OPERATIONS_PER_CHAR = 2
# Decoded content-stream bytes per operator, roughly, for charging a form before it is
# parsed, and ToUnicode bytes and font-array entries per unit for charging a font.
_PDF_BYTES_PER_OPERATION = 8
_PDF_CMAP_BYTES_PER_OPERATION = 32
_PDF_ARRAY_ITEMS_PER_OPERATION = 16
_PDF_FONT_COST = 5
# What pypdf may decode from one stream, and how many tokens it may parse from one
# content stream. A page over either is skipped and the text is marked truncated.
_PDF_STREAM_BYTES = 4 * 1024 * 1024
_PDF_STREAM_TOKENS = 1_000_000
_PDF_RECOVERY_BYTES = 1_000_000
_PDF_PAGE_CAP = 5000
# Forms one page may draw (pypdf skips the rest). Each draw is charged by size anyway.
_PDF_FORM_CAP = 1000
# How far estimated text may run past the character limit before strings are cut.
_PDF_TEXT_SLACK = 4096
# A font's expansion is the most characters one byte may become, but most bytes become
# one: a ToUnicode map with a ligature (fi, ffi) makes it 3 for a whole LaTeX page. Up to
# this expansion, a string is let through as long as its worst case fits this many times
# the room left, so text is only cut once it is really over the limit; a font that
# expands more is cut at this many times the room.
_PDF_EXPANSION_ALLOWED = 4
# Backstop for PDF work the operator count cannot see, such as font and image decoding
# and parsing operands. It is checked between operators and, while pypdf parses a
# content stream, every few thousand tokens, so a page cannot run much past it.
_PDF_SECONDS = 8.0
# Tokens pypdf parses between two looks at the clock.
_PDF_TOKENS_PER_CLOCK_CHECK = 4096


class _PdfStop(BaseException):
    """Ends PDF extraction from inside pypdf, which catches any Exception raised while it
    reads a form XObject and carries on. Never escapes `_pdf`."""


# Operators that show text, and where their string operand is.
_PDF_TEXT_OPERAND = {b"Tj": 0, b"'": 0, b'"': 2}


def _pdf(data: bytes, char_limit: int) -> Extracted:
    from pypdf import PdfReader, apply_configuration

    budget = _Budget(char_limit)
    # pypdf's own limits are per stream and per page. Tighten the ones a small file can
    # multiply: how often a page may draw forms, how much one stream may decode to and
    # how many tokens one content stream may hold. Never run an external decoder.
    with apply_configuration(
        xform_maximum_invocations_per_extraction=_PDF_FORM_CAP,
        stream_parsing_work_maximum_count=_PDF_STREAM_TOKENS,
        zlib_maximum_output_length=_PDF_STREAM_BYTES,
        zlib_maximum_recovery_input_length=_PDF_RECOVERY_BYTES,
        lzw_maximum_output_length=_PDF_STREAM_BYTES,
        run_length_maximum_output_length=_PDF_STREAM_BYTES,
        array_based_stream_maximum_output_length=_PDF_STREAM_BYTES,
        brotli_maximum_output_length=_PDF_STREAM_BYTES,
        jbig2_maximum_output_length=_PDF_STREAM_BYTES,
        jbig2dec_binary=None,
    ):
        try:
            reader = PdfReader(io.BytesIO(data))
        except Exception as exc:
            raise ExtractError("could not read PDF") from exc
        if reader.is_encrypted:
            try:
                unlocked = reader.decrypt("")
            except Exception as exc:
                raise ExtractError("PDF is password-protected") from exc
            if unlocked == 0:
                raise ExtractError("PDF is password-protected")
        deadline = time.monotonic() + _PDF_SECONDS
        _watch_parsing()
        _parse_deadline.value = deadline
        try:
            pages = _PdfPages(budget, deadline).read(reader)
        finally:
            _parse_deadline.value = None
    return budget.result(_clip(pages, char_limit + 1), char_limit)


# The PDF deadline of the extraction running in this thread, for pypdf's parser.
_parse_deadline = threading.local()
_watch_lock = threading.Lock()


def _watch_parsing() -> None:
    """Have pypdf's content-stream parser look at this thread's PDF deadline.

    pypdf parses a page's whole content stream (up to `_PDF_STREAM_TOKENS` tokens)
    before the first operator reaches `_PdfPages`, so a page of operands alone ran up to
    a second past the deadline, every page. The parser counts each token against a
    `StreamParsingBudget` it makes per stream; this swaps in one that also checks the
    clock every few thousand tokens. Outside `_pdf` (no deadline set in the thread) it
    counts exactly as pypdf's does. If pypdf stops making the budget this way, nothing
    is swapped and only the checks between operators remain.
    """
    try:
        from pypdf.generic import _data_structures
        from pypdf.generic._utils import StreamParsingBudget
    except ImportError:
        return
    with _watch_lock:
        current = getattr(_data_structures, "StreamParsingBudget", None)
        if current is not StreamParsingBudget:
            return  # already swapped, or pypdf changed

        class _ClockedBudget(StreamParsingBudget):
            def __init__(self, remaining_budget: int) -> None:
                self._deadline = getattr(_parse_deadline, "value", None)
                self._left = remaining_budget

            @property
            def remaining_budget(self) -> int:
                return self._left

            @remaining_budget.setter
            def remaining_budget(self, value: int) -> None:
                step = _PDF_TOKENS_PER_CLOCK_CHECK
                crossed = value // step != self._left // step
                self._left = value
                if crossed and self._deadline is not None and time.monotonic() > self._deadline:
                    raise _PdfStop

        _data_structures.StreamParsingBudget = _ClockedBudget  # type: ignore[misc]


class _PdfPages:
    """Reads a PDF's pages within one budget.

    Before pypdf does work the operator count cannot see, it is charged here: building
    a page's or form's fonts (pypdf builds every font a resource dictionary names, used
    or not) and parsing a form each time it is drawn. Text-showing operators have their
    strings cut so that, at the most a font can expand a byte, the page cannot produce
    much more than `_PDF_EXPANSION_ALLOWED` times the characters still wanted; what
    pypdf reports replaces the estimate as it goes, so a string is only cut once the
    real text is over the limit (or the font expands more than that). A page pypdf
    cannot read is skipped; running out of work or time ends the file with the text so
    far, marked truncated.
    """

    def __init__(self, budget: _Budget, deadline: float) -> None:
        self.budget = budget
        self.deadline = deadline
        self.operation_cap = max(_PDF_OPERATION_CAP, _PDF_OPERATIONS_PER_CHAR * budget.char_goal)
        # Per stream or font object: (the object, kept so its id is not reused, its cost).
        self.costs: dict[int, tuple[object, int]] = {}
        self.expansions: dict[int, int] = {}
        self.resource_expansions: dict[int, tuple[object, int]] = {}
        # The most characters one string byte may become, for the page and each form
        # being read (pypdf reads a form with only the form's own fonts).
        self.expansion: list[int] = [1]
        self.page_chars = 0
        # Estimated characters of the strings fitted but not yet reported through
        # `text`, and of those fitted for the operator pypdf is processing now.
        self.pending = 0
        self.operator_pending = 0
        self.pieces: list[str] = []

    def read(self, reader: Any) -> list[str]:
        pages: list[str] = []
        seen: set[tuple[int, int]] = set()
        try:
            for index, page in enumerate(reader.pages):
                if self.budget.full:
                    break
                if index >= _PDF_PAGE_CAP:
                    self.budget.stop(ExtractError("PDF has too many pages to extract"))
                    break
                ref = page.indirect_reference
                if ref is not None:
                    key = (ref.idnum, ref.generation)
                    if key in seen:  # one page object listed again in the page tree
                        continue
                    seen.add(key)
                _add_block(pages, self.page_text(page), self.budget)
        except _PdfStop:
            _add_block(pages, "".join(self.pieces), self.budget)
            self.budget.stop(ExtractError("PDF is too complex to extract; use download_file"))
        except Exception as exc:  # the page tree itself is broken past this point
            if not pages:
                raise ExtractError("could not read PDF") from exc
            self.budget.stop(ExtractError("could not read PDF"))
        return pages

    def page_text(self, page: Any) -> str:
        self.page_chars = 0
        self.pending = 0
        self.operator_pending = 0
        self.pieces = []
        self.charge(1)  # a page costs something even with no content
        draws = 0
        try:
            self.expansion = [self.resource_cost(_pdf_resources(page))]
            original = page.extract_xform_text

            def xform_text(xform: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal draws
                draws += 1
                if draws >= _PDF_FORM_CAP:  # pypdf skips any form drawn after this one
                    self.budget.stop(ExtractError("PDF is too complex to extract"))
                self.charge(self.stream_cost(xform))
                self.expansion.append(self.resource_cost(_pdf_resources(xform)))
                try:
                    return original(xform, *args, **kwargs)
                finally:
                    self.expansion.pop()

            # pypdf reads a drawn form through this method of the page.
            page.extract_xform_text = xform_text
            text = page.extract_text(visitor_operand_before=self.operator, visitor_text=self.text)
            return text or ""
        except _PdfStop:
            raise
        except Exception as exc:  # noqa: BLE001 - the other pages can still be read
            # A page over one of pypdf's limits, or broken: the rest can still be read.
            from pypdf.errors import LimitReachedError

            if isinstance(exc, LimitReachedError):
                self.budget.stop(ExtractError("PDF is too complex to extract; use download_file"))
            else:
                self.budget.stop(ExtractError("could not read PDF"))
            return ""

    def charge(self, cost: int) -> None:
        self.budget.operations += cost
        if self.budget.operations > self.operation_cap or time.monotonic() > self.deadline:
            raise _PdfStop

    def operator(self, operator: bytes, operands: list, *_args: object) -> None:
        self.charge(1)
        self.operator_pending = 0
        if operator == b"TJ":
            if operands and isinstance(operands[0], list):
                items = operands[0]
                for index, item in enumerate(items):
                    if _is_pdf_string(item):
                        items[index] = self.fit(item)
        elif operator in _PDF_TEXT_OPERAND:
            index = _PDF_TEXT_OPERAND[operator]
            if len(operands) > index and _is_pdf_string(operands[index]):
                operands[index] = self.fit(operands[index])

    def text(self, text: str, *_args: object) -> None:
        """pypdf reports the text it collected: everything from the strings fitted so
        far, except perhaps some of the operator in progress (a `'` reports the line
        before its own string). The estimate for the rest is replaced by the real count,
        so a font that may expand a byte (a ligature such as "ffi") but mostly does not
        cuts nothing short of the limit."""
        if text:
            self.page_chars += len(text)
            self.pieces.append(text)
        self.pending = self.operator_pending

    def fit(self, value: Any) -> Any:
        """The string, cut so the text it may become fits what is still wanted."""
        expansion = self.expansion[-1]
        allowed = min(expansion, _PDF_EXPANSION_ALLOWED)
        room = (self.budget.room - self.page_chars + _PDF_TEXT_SLACK) * allowed - self.pending
        cost = len(value) * expansion
        if cost <= room:
            self.pending += cost
            self.operator_pending += cost
            return value
        keep = max(room, 0) // expansion
        self.pending += keep * expansion
        self.operator_pending += keep * expansion
        self.budget.truncated = True
        self.budget.reason = self.budget.reason or "PDF text was cut"
        return _cut_pdf_string(value, keep)

    def resource_cost(self, resources: Any) -> int:
        """Charge for the fonts pypdf will build from `resources`; their expansion."""
        fonts = _pdf_entry(resources, "/Font")
        if not isinstance(fonts, dict):
            return 1
        cached = self.resource_expansions.get(id(fonts))
        expansion = 1
        for value in list(fonts.values()):
            font = _pdf_object(value)
            if not isinstance(font, dict):
                continue
            self.charge(1 + self.font_cost(font))
            if cached is None:
                expansion = max(expansion, self.font_expansion(font))
        if cached is not None:
            return cached[1]
        self.resource_expansions[id(fonts)] = (fonts, expansion)
        return expansion

    def font_cost(self, font: dict) -> int:
        """What pypdf's building of the font costs, from the size of its tables."""
        known = self.costs.get(id(font))
        if known is not None:
            return known[1]
        cost = _PDF_FONT_COST
        try:
            to_unicode = _pdf_object(font.get("/ToUnicode"))
            if isinstance(to_unicode, dict):
                cost += _pdf_stream_size(to_unicode) // _PDF_CMAP_BYTES_PER_OPERATION
            items = _pdf_items(font.get("/Widths"))
            encoding = _pdf_object(font.get("/Encoding"))
            if isinstance(encoding, dict):
                items += _pdf_items(encoding.get("/Differences"))
            descendants = _pdf_object(font.get("/DescendantFonts"))
            if isinstance(descendants, list):
                for descendant in descendants[:4]:
                    descendant = _pdf_object(descendant)
                    if isinstance(descendant, dict):
                        items += _pdf_items(descendant.get("/W"))
            cost += items // _PDF_ARRAY_ITEMS_PER_OPERATION
        except Exception:  # noqa: BLE001 - pypdf raises anything
            cost = _PDF_FONT_COST  # pypdf will fail on it too, then skip the font or the page
        self.costs[id(font)] = (font, cost)
        return cost

    def font_expansion(self, font: Any) -> int:
        """The most characters pypdf may turn one string byte into with this font: an
        encoding entry may name a glyph, and a ToUnicode entry may map each character
        of that to up to 256 more."""
        known = self.expansions.get(id(font))
        if known is not None:
            return known
        expansion = 1
        try:
            from pypdf.generic._font import Font

            built = Font.from_font_resource(font)
            encoding = built.encoding
            by_byte = 1
            if isinstance(encoding, dict):
                by_byte = max((len(v) for v in encoding.values() if isinstance(v, str)), default=1)
            by_char = max(
                (len(v) for v in built.character_map.values() if isinstance(v, str)), default=1
            )
            expansion = max(by_byte, 1) * max(by_char, 1)
        except Exception:  # noqa: BLE001 - pypdf raises anything
            expansion = 1  # pypdf skips a font it cannot build, or fails the page
        self.expansions[id(font)] = expansion
        self.costs.setdefault(id(font), (font, _PDF_FONT_COST))
        return expansion

    def stream_cost(self, stream: Any) -> int:
        """What parsing a form's content stream costs, from its decoded size."""
        known = self.costs.get(id(stream))
        if known is not None:
            return known[1]
        cost = 1 + _pdf_stream_size(stream) // _PDF_BYTES_PER_OPERATION
        self.costs[id(stream)] = (stream, cost)
        return cost


def _pdf_object(value: Any) -> Any:
    try:
        return value.get_object() if value is not None else None
    except Exception:  # noqa: BLE001 - pypdf raises anything
        return None


def _pdf_resources(obj: Any) -> Any:
    """The /Resources pypdf reads text with, inherited from the page tree as it does."""
    try:
        return obj.get_inherited("/Resources", None)
    except Exception:  # noqa: BLE001 - pypdf raises anything
        return None


def _pdf_entry(dictionary: Any, key: str) -> Any:
    dictionary = _pdf_object(dictionary)
    if not isinstance(dictionary, dict):
        return None
    return _pdf_object(dictionary.get(key))


def _pdf_items(array: Any) -> int:
    """Entries in an array, counting one level of nested arrays (as in a /W array)."""
    array = _pdf_object(array)
    if not isinstance(array, list):
        return 0
    return len(array) + sum(len(item) for item in array if isinstance(item, list))


def _pdf_stream_size(stream: Any) -> int:
    """How many bytes a stream decodes to, at most `_PDF_STREAM_BYTES`.

    A Flate stream (nearly all of them) is inflated from its raw bytes into a buffer
    that is dropped at once; pypdf caches what it decodes, so asking it would keep
    every stream looked at in memory. Other filters are left to pypdf, under its caps.
    """
    raw = getattr(stream, "_data", None)
    if not isinstance(raw, bytes):
        return 0
    filters = _pdf_object(stream.get("/Filter"))
    if isinstance(filters, list):
        filters = [_pdf_object(item) for item in filters]
    else:
        filters = [] if filters is None else [filters]
    if not filters:
        return min(len(raw), _PDF_STREAM_BYTES)
    if getattr(stream, "decoded_self", None) is None and filters in (["/FlateDecode"], ["/Fl"]):
        try:
            inflater = zlib.decompressobj()
            return len(inflater.decompress(raw, _PDF_STREAM_BYTES))
        except zlib.error:
            return min(len(raw), _PDF_STREAM_BYTES)
    try:
        return min(len(stream.get_data()), _PDF_STREAM_BYTES)
    except Exception:  # noqa: BLE001 - pypdf raises anything
        return 0


def _is_pdf_string(value: Any) -> bool:
    from pypdf.generic import NameObject

    return isinstance(value, (str, bytes)) and not isinstance(value, NameObject)


def _cut_pdf_string(value: Any, keep: int) -> Any:
    from pypdf.generic import ByteStringObject, TextStringObject

    if isinstance(value, ByteStringObject):
        return ByteStringObject(bytes(value[:keep]))
    if isinstance(value, TextStringObject):
        return TextStringObject(str(value[:keep]))
    return value[:keep]
