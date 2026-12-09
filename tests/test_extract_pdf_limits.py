"""Hostile PDFs where the limit is a count, not a clock.

tests/test_extract.py holds the full-size cases (a 1 KB file that took 110 s, and so on) and
times them, so all of it is `wall_clock`: serial and outside the coverage run. These are the same
shapes with the allowances turned down, so each limit is reached after a few thousand units of
work and the outcome does not depend on how fast the machine is: the text read before the limit
comes back marked truncated, or the file is refused with a message that says why. Where the
limit is the deadline, the clock is a counter.
"""

import io
import types
from typing import Any

import pytest

from scoped_drive_mcp import extract_pdf
from scoped_drive_mcp.extract import Extracted, ExtractError, extract
from tests.office_files import minimal_pdf
from tests.test_extract import (
    _FONT,
    _LINES,
    _expanding_font_pdf,
    _form_page_pdf,
    _ligature_pdf,
    _pdf,
    _pdf_with_pages,
    _stream,
    _text,
)

TOO_COMPLEX = "PDF is too complex to extract"


def limit(monkeypatch: pytest.MonkeyPatch, **values: Any) -> None:
    for name, value in values.items():
        monkeypatch.setattr(extract_pdf, f"_PDF_{name}", value)


def pages_pdf(*contents: bytes, font: bytes = _FONT, more: tuple[bytes, ...] = ()) -> bytes:
    """Pages sharing font /F1; `more` objects follow the font."""
    font_ref = 3 + 2 * len(contents)
    resources = b"<< /Font << /F1 %d 0 R >> >>" % font_ref
    return _pdf_with_pages(list(contents), resources, [font, *more])


def refusal(data: bytes, char_limit: int = 1000) -> str:
    with pytest.raises(ExtractError) as raised:
        extract(data, "pdf", char_limit=char_limit)
    return str(raised.value)


# ---- work that a small file multiplies -------------------------------------------------


def test_a_page_listed_many_times_in_the_page_tree_is_read_once() -> None:
    kids = b" ".join([b"3 0 R"] * 200)
    data = _pdf(
        [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [%s] /Count 200 >>" % kids,
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 200] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            _stream(_text("hello")),
            _FONT,
        ]
    )
    assert extract(data, "pdf", char_limit=1000) == Extracted("hello")


def test_a_form_drawn_again_and_again_is_charged_each_time(monkeypatch: pytest.MonkeyPatch) -> None:
    limit(monkeypatch, OPERATION_CAP=20_000)
    form = _LINES * 500  # 500 operators, no text
    assert extract(_form_page_pdf(b"/X Do\n" * 3, form), "pdf", char_limit=1000) == Extracted("")
    assert TOO_COMPLEX in refusal(_form_page_pdf(b"/X Do\n" * 200, form))
    # Text shown before the work ran out is returned, and marked as not the whole file.
    result = extract(
        _form_page_pdf(_text("before") + b"/X Do\n" * 200, form), "pdf", char_limit=1000
    )
    assert result.text.strip() == "before" and result.truncated


def test_a_larger_character_limit_buys_more_work(monkeypatch: pytest.MonkeyPatch) -> None:
    limit(monkeypatch, OPERATION_CAP=2_000)
    data = pages_pdf(_text("start"), b"0 0 m\n" * 5_000, _text("end"))
    assert extract(data, "pdf", char_limit=100) == Extracted("start", truncated=True)
    assert extract(data, "pdf", char_limit=10_000) == Extracted("start\nend")


def test_a_page_may_draw_only_so_many_forms(monkeypatch: pytest.MonkeyPatch) -> None:
    limit(monkeypatch, FORM_CAP=5)
    page = _text("page text")
    under = extract(_form_page_pdf(page + b"/X Do\n" * 3, _text("form")), "pdf", char_limit=1000)
    assert under.text.split() == ["page", "text", "form", "form", "form"] and not under.truncated
    over = extract(_form_page_pdf(page + b"/X Do\n" * 50, _text("form")), "pdf", char_limit=1000)
    assert over.truncated and over.text.split()[:2] == ["page", "text"]
    assert over.text.count("form") <= 5


def test_a_small_form_is_read_with_its_page() -> None:
    data = _form_page_pdf(_text("page text") + b"/X Do\n", _text("form text", 50))
    text = extract(data, "pdf", char_limit=1000).text
    assert "page text" in text and "form text" in text


def test_a_form_pypdf_cannot_decode_costs_nothing_and_does_not_fail_the_file() -> None:
    bogus = b"<< /Length 4 /Type /XObject /Subtype /Form /Filter /Bogus >>\nstream\nabcd\nendstream"
    for content in (
        _text("still readable"),
        _text("still readable") + b"/X Do\n" + _text("after", 50),
    ):
        data = _pdf_with_pages(
            [content], b"<< /Font << /F1 6 0 R >> /XObject << /X 5 0 R >> >>", [bogus, _FONT]
        )
        result = extract(data, "pdf", char_limit=1000)
        assert result.text.startswith("still readable") and not result.truncated


def test_a_form_is_charged_by_what_it_decodes_to_not_its_size_in_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """300 KB of spaces is a few hundred bytes compressed, and no operators at all."""
    limit(monkeypatch, OPERATION_CAP=20_000)
    data = _form_page_pdf(_text("before") + b"/X Do\n", b" " * 300_000)
    assert len(data) < 3000
    result = extract(data, "pdf", char_limit=1000)
    assert result.text.strip() == "before" and result.truncated
    # The same form stored without compression, and one whose compressed bytes are damaged.
    raw = b"<< /Length 300000 /Type /XObject /Subtype /Form /BBox [0 0 1 1] >>\nstream\n"
    raw += b" " * 300_000 + b"\nendstream"
    damaged = b"<< /Length 9 /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Filter /FlateDecode >>"
    damaged += b"\nstream\nnot zlib!\nendstream"
    for form, cut_short in ((raw, True), (damaged, False)):
        data = _pdf_with_pages(
            [_text("before") + b"/X Do\n"],
            b"<< /Font << /F1 6 0 R >> /XObject << /X 5 0 R >> >>",
            [form, _FONT],
        )
        result = extract(data, "pdf", char_limit=1000)
        assert result.text.strip() == "before" and result.truncated is cut_short


def test_fonts_are_charged_for_each_name_a_page_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    """pypdf builds a font for every name in the dictionary before it reads one operator."""
    limit(monkeypatch, OPERATION_CAP=2_000)

    def naming(count: int) -> bytes:
        names = b" ".join(b"/F%d 6 0 R" % index for index in range(count))
        return _pdf_with_pages([_text("x")], b"<< /Font 5 0 R >>", [b"<< %s >>" % names, _FONT])

    assert extract(naming(20), "pdf", char_limit=100) == Extracted("x")
    assert TOO_COMPLEX in refusal(naming(1000), char_limit=100)


def test_a_font_is_charged_by_the_size_of_its_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    limit(monkeypatch, OPERATION_CAP=3_000)
    cmap = b"begincmap\n1 begincodespacerange <00> <FF> endcodespacerange\nendcmap\n"
    padded = _stream(cmap + b"% padding\n" * 3_000)  # 30 KB for pypdf to read per font
    type1 = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode %d 0 R >>"
    type0 = (
        b"<< /Type /Font /Subtype /Type0 /BaseFont /X /Encoding /Identity-H "
        b"/DescendantFonts [%d 0 R] >>"
    )
    descendant = b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /X /W [0 [%s]] >>" % (
        b" 500" * 15_000
    )
    for font, table in ((type1, padded), (type0, descendant)):
        few = pages_pdf(_text("one"), _text("two"), font=font % 8, more=(table,))
        assert not extract(few, "pdf", char_limit=100).truncated
        contents = [_text(f"page {index}") for index in range(8)]
        many = pages_pdf(*contents, font=font % (4 + 2 * 8), more=(table,))
        result = extract(many, "pdf", char_limit=100)
        assert result.truncated and 0 < len(result.text.split("\n")) < 8
    # A table that is not what the font says it is costs the flat rate; the page still reads.
    odd = (
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Widths 5 /ToUnicode 7 /Encoding 9 >>"
    )
    assert extract(pages_pdf(_text("plain"), font=odd), "pdf", char_limit=100).text == "plain"


def test_a_font_pypdf_refuses_to_build_fails_its_pages_not_the_reader() -> None:
    """pypdf allows a simple font 256 widths. The pages using a font with more are skipped."""
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /FirstChar 0 /Widths %d 0 R >>"
    widths = b"[" + b" 500" * 300 + b"]"
    data = pages_pdf(_text("one"), _text("two"), font=font % 8, more=(widths,))
    assert TOO_COMPLEX in refusal(data)


def test_resources_that_are_not_what_they_should_be_never_crash_the_reader() -> None:
    for resources in (b"<< /Font 5 >>", b"<< /Font << /F1 7 >> >>", b"7", b"<< >>"):
        data = _pdf_with_pages([_text("first"), _text("second")], resources, [_FONT])
        try:
            result = extract(data, "pdf", char_limit=100)
        except ExtractError as exc:
            assert str(exc) == "could not read PDF"
        else:
            assert len(result.text) <= 101 and result.text.count("\n") <= 1


# ---- text a font multiplies ------------------------------------------------------------


def test_a_string_a_font_expands_250_times_is_cut_to_the_character_limit() -> None:
    data = _expanding_font_pdf(5_000)  # would become 1 250 000 characters
    assert extract(data, "pdf", char_limit=100) == Extracted("B" * 101, truncated=True)
    whole = extract(_expanding_font_pdf(4), "pdf", char_limit=5_000)
    assert whole == Extracted("B" * 1000)


def test_the_strings_of_an_array_operator_are_cut_the_same_way() -> None:
    cmap = b"begincmap\n1 begincodespacerange <00> <FF> endcodespacerange\n"
    cmap += b"1 beginbfchar\n<41> <" + b"0042" * 250 + b">\nendbfchar\nendcmap"
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode %d 0 R >>"
    content = b"BT /F1 12 Tf 10 10 Td [(" + b"A" * 3000 + b") -20 (" + b"A" * 3000 + b")] TJ ET"
    data = pages_pdf(content, font=font % 6, more=(_stream(cmap),))
    assert extract(data, "pdf", char_limit=100) == Extracted("B" * 101, truncated=True)
    for hex_string in (b"<" + b"41" * 3000 + b">", b"(" + b"A" * 3000 + b")"):
        shown = b"BT /F1 12 Tf 10 10 Td " + hex_string + b" Tj 1 2 " + hex_string + b' " ET'
        data = pages_pdf(shown, font=font % 6, more=(_stream(cmap),))
        assert extract(data, "pdf", char_limit=100) == Extracted("B" * 101, truncated=True)


def test_every_text_operator_is_read_and_operands_that_are_not_strings_are_left_alone() -> None:
    content = b"BT /F1 12 Tf 10 10 Td [(Hel) -20 (lo) 5 /Name] TJ (next) ' 1 2 (third) \" ET"
    assert extract(pages_pdf(content), "pdf", char_limit=100) == Extracted("Hellonextthird")
    # Operators given the wrong operands, or none: nothing to cut, and nothing breaks.
    odd = b"BT /F1 12 Tf 10 10 Td (ok) Tj /Name Tj 5 TJ TJ ' 1 \" ET"
    assert extract(pages_pdf(odd), "pdf", char_limit=100).text.startswith("ok")


def test_a_ligature_font_is_not_cut_short_of_the_limit_and_is_cut_past_it() -> None:
    """A font that may turn one byte into "ffi" mostly turns it into one character."""
    plain = extract(_ligature_pdf(2, 3000, ligature=False), "pdf", char_limit=10_000)
    result = extract(_ligature_pdf(2, 3000), "pdf", char_limit=10_000)
    assert result == plain and not result.truncated and len(result.text) > 5800
    over = extract(_ligature_pdf(1, 9000), "pdf", char_limit=1000)
    assert over.truncated and len(over.text) == 1001


def test_a_page_that_decodes_past_the_stream_cap_is_skipped_not_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit(monkeypatch, STREAM_BYTES=10_000)
    data = _expanding_font_pdf(50_000, normal_page=True)
    assert extract(data, "pdf", char_limit=1000) == Extracted("first page", truncated=True)
    assert TOO_COMPLEX in refusal(_expanding_font_pdf(50_000))


# ---- how much of a file is read --------------------------------------------------------


def test_pages_past_the_page_cap_are_not_read_and_the_text_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit(monkeypatch, PAGE_CAP=3)
    data = pages_pdf(*[_text(f"page {index}") for index in range(5)])
    assert extract(data, "pdf", char_limit=1000) == Extracted(
        "page 0\npage 1\npage 2", truncated=True
    )
    blank = pages_pdf(b"", b"", b"", b"", _text("past the cap"))
    assert refusal(blank) == "PDF has too many pages to extract"


def test_reading_stops_at_the_character_limit_and_blank_pages_do_not_count_towards_it() -> None:
    data = pages_pdf(*[b""] * 60, _text("after the blanks"))
    assert extract(data, "pdf", char_limit=50) == Extracted("after the blanks")
    data = pages_pdf(*[_text(f"page {index}") for index in range(40)])
    cut = extract(data, "pdf", char_limit=20)
    assert cut.truncated and cut.text == "page 0\npage 1\npage 2\npage 3"[:21]


def test_running_out_of_work_returns_the_pages_read_marked_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit(monkeypatch, OPERATION_CAP=5_000)
    busy = b"0 0 m\n" * 2_000  # operators, no text
    data = pages_pdf(_text("page one"), _text("page two"), busy, busy, busy, _text("last page"))
    assert extract(data, "pdf", char_limit=1000) == Extracted("page one\npage two", truncated=True)
    assert TOO_COMPLEX in refusal(pages_pdf(busy, busy, busy, _text("never reached")))


def test_a_page_tree_that_breaks_part_way_keeps_the_pages_before_it() -> None:
    page = (
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 200] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>"
    )
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"", page, _stream(_text("only page")), _FONT]
    objects[1] = b"<< /Type /Pages /Kids [3 0 R 9 0 R] /Count 2 >>"  # 9 does not exist
    assert extract(_pdf(objects), "pdf", char_limit=100).text == "only page"
    objects[1] = b"<< /Type /Pages /Kids [3 0 R 4 0 R 5 0 R] /Count 3 >>"  # not pages
    result = extract(_pdf(objects), "pdf", char_limit=100)
    assert result.text.startswith("only page")


@pytest.mark.parametrize(
    "data",
    [
        _pdf([b"<< /Type /Catalog /Pages 7 0 R >>"]),
        _pdf([b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids 5 /Count 1 >>"]),
        _pdf([b"<< /Type /Catalog >>"]),
        b"%PDF-1.5\n%%EOF\n",
        b"",
    ],
)
def test_a_file_with_no_readable_page_tree_is_refused_as_unreadable(data: bytes) -> None:
    assert refusal(data) == "could not read PDF"


def encrypted(user_password: str) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pages_pdf(_text("secret words")))))
    writer.encrypt(user_password=user_password, owner_password="owner", algorithm="RC4-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_a_pdf_that_needs_a_password_is_refused_and_one_locked_only_for_editing_is_read() -> None:
    assert refusal(encrypted("a password")) == "PDF is password-protected"
    assert extract(encrypted(""), "pdf", char_limit=100) == Extracted("secret words")


def test_an_encrypted_pdf_whose_key_cannot_be_worked_out_is_refused_the_same_way() -> None:
    data = encrypted("")
    start = data.index(b"/Encrypt")
    assert start > 0
    damaged = data.replace(b"/V 2", b"/V 9").replace(b"/R 3", b"/R 9")
    assert damaged != data
    message = refusal(damaged)
    assert message in ("PDF is password-protected", "could not read PDF")


# ---- the deadline, with a counter for a clock ------------------------------------------


def counted_clock(monkeypatch: pytest.MonkeyPatch, good_for: int) -> list[int]:
    """Time stands still for `good_for` looks at the clock, then is far past any deadline."""
    looks = [0]

    def monotonic() -> float:
        looks[0] += 1
        return 0.0 if looks[0] <= good_for else 1_000_000.0

    monkeypatch.setattr(extract_pdf, "time", types.SimpleNamespace(monotonic=monotonic))
    return looks


def test_a_file_that_starts_past_its_deadline_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    limit(monkeypatch, SECONDS=-1.0)
    assert TOO_COMPLEX in refusal(minimal_pdf("fine in itself"))


def test_wherever_the_deadline_falls_the_answer_is_a_refusal_or_marked_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline is looked at between operators and, inside pypdf's parser, every few
    thousand tokens. Whichever look is the one that finds it passed, the result is either a
    refusal or the text so far marked truncated: never the whole text unmarked, never a crash."""
    operands = b"BT /F1 12 Tf 10 10 Td (second) Tj ET " + b"0 " * 20_000  # tokens, one operator
    data = pages_pdf(_text("first"), operands, _text("third"))
    whole = "first\nsecond\nthird"
    assert extract(data, "pdf", char_limit=1000) == Extracted(whole)
    outcomes: list[str] = []
    for good_for in range(1, 80):
        looks = counted_clock(monkeypatch, good_for)
        try:
            result = extract(data, "pdf", char_limit=1000)
        except ExtractError as exc:
            assert TOO_COMPLEX in str(exc)
            outcomes.append("refused")
            continue
        if looks[0] <= good_for:  # the clock never ran out: the file was read to the end
            assert result == Extracted(whole)
            outcomes.append("whole")
            break
        assert (
            result.truncated and whole.startswith(result.text.rstrip("\n")) and result.text != whole
        )
        outcomes.append(result.text.strip())
    assert outcomes[0] == "refused" and outcomes[-1] == "whole"
    assert "first" in outcomes  # stopped inside page two, with page one kept


def test_the_parsers_token_allowance_is_still_pypdfs_own_outside_an_extraction() -> None:
    from pypdf.generic import _data_structures

    extract(minimal_pdf("swap in the clocked allowance"), "pdf", char_limit=100)
    allowance = _data_structures.StreamParsingBudget(10_000)
    for _ in range(3):
        allowance.remaining_budget -= 4096  # crosses a clock check; no deadline is set here
    assert allowance.remaining_budget == 10_000 - 3 * 4096
