"""Text extraction from malformed and mislabeled files, in-process and without time bounds.

tests/test_extract.py is the full suite for extract.py, but every test in it is `wall_clock`
(many assert that a hostile file is refused within N seconds), so it runs serially and is not
part of the coverage measurement. These tests are the ones that need no clock: what each format
reader says about a file that is not what its label claims, is cut short, or points outside
itself, and what the RTF and .doc readers make of the constructs they parse by hand.
"""

import io
import struct
import zipfile

import pytest

from scoped_drive_mcp import extract as extract_module
from scoped_drive_mcp import extract_legacy
from scoped_drive_mcp.extract import Extracted, ExtractError, clean_text, document_kind, extract
from tests.office_files import (
    _compound_file,
    minimal_doc,
    minimal_docx,
    minimal_pdf,
    minimal_pptx,
    minimal_rtf,
    minimal_xlsx,
)

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
OLE = bytes.fromhex("D0CF11E0A1B11AE1")


def text_of(data: bytes, kind: str, char_limit: int = 10_000) -> str:
    return extract(data, kind, char_limit=char_limit).text


def refusal(data: bytes, kind: str, char_limit: int = 10_000) -> str:
    with pytest.raises(ExtractError) as raised:
        extract(data, kind, char_limit=char_limit)
    message = str(raised.value)
    # Every refusal is shown to the assistant as it is: one short printable line.
    assert message and message.isprintable() and len(message) < 200
    return message


def zipped(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return buf.getvalue()


def word(body: str) -> bytes:
    return zipped(
        {"word/document.xml": f'<w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'}
    )


def paragraph(text: str) -> str:
    return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"


# ---- which reader, and whether the label is believed ----


def test_the_kind_comes_from_the_mime_type_unless_it_says_nothing() -> None:
    assert document_kind("application/pdf; charset=binary", "x.txt") == "pdf"
    assert document_kind(" Application/PDF ", "x") == "pdf"
    assert document_kind("application/octet-stream", "Report.Final.RTF") == "rtf"
    assert document_kind("application/octet-stream", "no-extension") is None
    assert document_kind("application/octet-stream", "trailing-dot.") is None
    assert document_kind("text/html", "page.docx") is None  # a specific type is believed


def test_an_unknown_kind_or_a_limit_of_nothing_is_refused() -> None:
    assert refusal(b"data", "odt") == "no text extractor for odt"
    assert refusal(minimal_pdf("x"), "pdf", char_limit=0) == "character limit is too small"
    assert refusal(minimal_pdf("x"), "pdf", char_limit=-1) == "character limit is too small"
    with pytest.raises(ExtractError, match="character limit is too small"):
        extract_module.read_xlsx_tabs(minimal_xlsx([["a"]]), 0)


def test_a_mislabeled_word_file_is_read_as_what_it_is() -> None:
    assert "Hello" in text_of(minimal_docx("Hello"), "doc")  # a zip called .doc
    assert text_of(minimal_doc("Old format"), "docx") == "Old format"  # and the reverse


@pytest.mark.parametrize("kind", ["xlsx", "pptx"])
def test_a_legacy_binary_called_xlsx_or_pptx_is_refused_not_parsed(kind: str) -> None:
    assert "legacy Office binary" in refusal(minimal_doc("x"), kind)


def test_a_legacy_workbook_is_refused_for_tabs_too() -> None:
    with pytest.raises(ExtractError, match="legacy Office binary"):
        extract_module.xlsx_tabs(minimal_doc("x"), 100)


def test_text_comes_back_cut_one_past_the_limit_and_marked() -> None:
    result = extract(rtf("abcdefghij"), "rtf", char_limit=4)
    assert result == Extracted("abcde", True)
    assert extract(rtf("abcd"), "rtf", char_limit=4) == Extracted("abcd", False)
    assert extract_module.extract_text(minimal_rtf("abcd"), "rtf", char_limit=4) == "abcd\n"


def test_surrogates_are_paired_or_replaced() -> None:
    assert clean_text("plain") == "plain"
    assert clean_text("café") == "café"
    assert clean_text("😀") == "\U0001f600"
    assert clean_text("a\ud83db") == "a�b"
    assert clean_text("a\ude00") == "a�"
    clean_text("x\udfff\ud800y").encode("utf-8")  # whatever it became, it can be sent


# ---- Office packages (zip) ----


@pytest.mark.parametrize("kind", ["docx", "pptx", "xlsx"])
def test_a_file_that_is_not_a_zip_is_refused(kind: str) -> None:
    assert refusal(b"%PDF-1.4 not a package", kind) == "file is not a zip package"
    assert refusal(b"", kind) == "file is not a zip package"
    assert refusal(b"PK\x03\x04 and then nothing a zip has", kind) == (
        "file is not a valid Office package"
    )


def test_a_package_cut_short_is_refused() -> None:
    data = minimal_docx("Hello")
    for keep in (len(data) // 2, len(data) - 10):
        assert refusal(data[:keep], "docx") == "file is not a valid Office package"


def test_a_package_with_too_many_entries_is_refused_before_any_is_read() -> None:
    files: dict[str, bytes | str] = {f"junk/{i}.xml": b"" for i in range(2001)}
    files["word/document.xml"] = "<x/>"
    assert refusal(zipped(files), "docx") == "Office package has too many parts"


def test_a_package_that_would_unpack_past_the_cap_is_refused_unread() -> None:
    """A zip bomb: 40 MB of zeros is a few dozen KB on disk."""
    bomb = zipped({"word/document.xml": "<x/>", "word/media/zeros.bin": bytes(40 * 1024 * 1024)})
    assert len(bomb) < 200_000
    assert refusal(bomb, "docx") == "Office package is too large to extract"
    # Many members that are each under the cap count together.
    files: dict[str, bytes | str] = {f"m{i}.bin": bytes(12 * 1024 * 1024) for i in range(3)}
    files["word/document.xml"] = "<x/>"
    assert refusal(zipped(files), "docx") == "Office package is too large to extract"


def test_a_word_package_without_its_document_is_refused() -> None:
    assert refusal(zipped({"word/styles.xml": "<x/>"}), "docx") == "Word file has no document.xml"
    assert refusal(zipped({"WORD/DOCUMENT.XML": "<x/>"}), "docx") == "Word file has no document.xml"


@pytest.mark.parametrize(
    "document",
    [
        "<w:document",  # cut off
        "not xml at all",
        "",
        f'<w:document xmlns:w="{W}"><w:body></w:document>',  # mismatched tags
        "\x00\x01\x02",
    ],
)
def test_document_xml_that_does_not_parse_is_refused(document: str) -> None:
    assert refusal(zipped({"word/document.xml": document}), "docx") == (
        "could not parse document XML"
    )


def test_entities_are_not_expanded() -> None:
    """Billion laughs and external entities: defusedxml refuses the declaration itself."""
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaaaa">'
        '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
        f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>&b;</w:t></w:r></w:p></w:body>'
        "</w:document>"
    )
    assert refusal(zipped({"word/document.xml": bomb}), "docx") == "could not parse document XML"
    external = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body>'
        "</w:document>"
    )
    assert refusal(zipped({"word/document.xml": external}), "docx") == (
        "could not parse document XML"
    )


def test_a_member_whose_data_is_damaged_is_refused_not_a_crash() -> None:
    data = bytearray(word(paragraph("some text that deflates " * 50)))
    # Flip bytes in the middle of the one member's compressed data (after its local header).
    for offset in range(60, 70):
        data[offset] ^= 0xFF
    assert refusal(bytes(data), "docx") == "file is not a valid Office package"


def test_an_encrypted_member_is_refused() -> None:
    data = bytearray(word(paragraph("secret")))
    # General-purpose flag bit 0 (encrypted), in the central directory and the local header.
    central = data.rindex(b"PK\x01\x02")
    data[central + 8] |= 0x01
    data[6] |= 0x01
    assert refusal(bytes(data), "docx") == "file is not a valid Office package"


def test_markup_nested_too_deep_is_refused() -> None:
    depth = 300
    body = "<w:tbl>" * depth + paragraph("deep") + "</w:tbl>" * depth
    assert "too complex" in refusal(word(body), "docx")
    shallow = "<w:tbl>" * 50 + paragraph("deep") + "</w:tbl>" * 50
    assert text_of(word(shallow), "docx") == "deep"


def test_word_text_keeps_tabs_breaks_and_nested_paragraphs_on_their_own_lines() -> None:
    body = (
        "<w:p><w:r><w:t>one</w:t><w:tab/><w:t>two</w:t><w:br/><w:t>three</w:t></w:r>"
        "<w:p><w:r><w:t>boxed</w:t></w:r></w:p>"
        "<w:r><w:t> after</w:t></w:r></w:p>"
        "<w:tab/><w:t>outside any paragraph</w:t>"
        "<w:p><w:r><w:t></w:t></w:r></w:p>"
    )
    assert text_of(word(body), "docx") == "one\ttwo\nthree after\nboxed\n"


def test_headers_footers_and_notes_follow_the_body_each_once() -> None:
    def part(text: str) -> str:
        return f'<w:x xmlns:w="{W}">{paragraph(text)}</w:x>'

    data = zipped(
        {
            "word/footer1.xml": part("footer"),
            "word/endnotes.xml": part("endnote"),
            "word/document.xml": part("body"),
            "word/Header2.xml": part("header"),
            "word/footnotes.xml": part("footnote"),
            "word/media/header.txt": "not a part",
            "word/empty-header.xml": part(""),
        }
    )
    assert text_of(data, "docx") == "body\nfootnote\nendnote\nheader\nfooter"
    assert extract(data, "docx", char_limit=6) == Extracted("body\nfo", True)


def test_a_presentation_without_slides_is_refused() -> None:
    assert refusal(zipped({"ppt/presentation.xml": "<x/>"}), "pptx") == (
        "PowerPoint file has no slides"
    )


def test_slides_are_read_in_presentation_order_each_once() -> None:
    assert text_of(minimal_pptx("First", "Second"), "pptx") == "First\nSecond"
    a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    p = "http://schemas.openxmlformats.org/presentationml/2006/main"
    r = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rel = "http://schemas.openxmlformats.org/package/2006/relationships"

    def slide(text: str) -> str:
        return f'<p:sld xmlns:p="{p}" xmlns:a="{a}"><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:sld>'

    kind = f"{r}/slide"
    rels = (
        f'<Relationships xmlns="{rel}">'
        f'<Relationship Id="r1" Type="{kind}" Target="slides/slide1.xml"/>'
        f'<Relationship Id="r2" Type="{kind}" Target="/ppt/slides/slide2.xml"/>'
        f'<Relationship Id="r3" Type="{kind}" Target="slides/missing.xml"/>'
        f'<Relationship Id="r4" Type="{r}/theme" Target="slides/slide1.xml"/>'
        f'<Relationship Id="" Type="{kind}" Target="slides/slide1.xml"/>'
        "</Relationships>"
    )
    ids = "".join(f'<p:sldId r:id="{i}"/>' for i in ("r2", "r1", "r2", "r3", "r4", "r9", "r1"))
    data = zipped(
        {
            "ppt/_rels/presentation.xml.rels": rels,
            "ppt/presentation.xml": (
                f'<p:presentation xmlns:p="{p}" xmlns:r="{r}"><p:sldIdLst>{ids}</p:sldIdLst>'
                "</p:presentation>"
            ),
            "ppt/slides/slide1.xml": slide("one"),
            "ppt/slides/slide2.xml": slide("two"),
            "ppt/slides/slide3.xml": slide("not listed"),
        }
    )
    assert text_of(data, "pptx") == "two\none"
    # With no usable list, every slide part is read, by name.
    unlisted = zipped({"ppt/slides/slide2.xml": slide("b"), "ppt/slides/slide1.xml": slide("a")})
    assert text_of(unlisted, "pptx") == "a\nb"


def test_a_workbook_that_is_a_zip_but_not_a_workbook_is_refused() -> None:
    assert refusal(zipped({"xl/workbook.xml": "<workbook"}), "xlsx") == "could not read spreadsheet"
    assert refusal(zipped({"hello.txt": "hi"}), "xlsx") == "could not read spreadsheet"


@pytest.mark.filterwarnings("ignore:Workbook contains no default style")
def test_workbook_tabs_are_titled_when_there_are_several_and_cut_at_the_limit() -> None:
    one = minimal_xlsx([["a", 1, None, None], [None, None], ["b", None, "c"]])
    assert extract_module.read_xlsx_tabs(one, 1000) == ([("Resume", "a\t1\nb\t\tc")], False)
    two = minimal_xlsx([["a"]], "First", [("Second", [["b"]]), ("Empty", [])])
    tabs, truncated = extract_module.read_xlsx_tabs(two, 1000)
    assert tabs[:2] == [("First", "# First\na"), ("Second", "# Second\nb")] and not truncated
    assert text_of(two, "xlsx").startswith("# First\na\n# Second\nb")
    wide = minimal_xlsx([["x" * 50, "y" * 50, "z" * 50]])
    tabs, truncated = extract_module.read_xlsx_tabs(wide, 60)
    assert truncated and tabs == [("Resume", "x" * 50 + "\t" + "y" * 10)]
    assert extract_module._join_cells(["ab", "cd"], 2) == ("ab", True)
    assert extract_module._join_cells(["ab", "cd"], 5) == ("ab\tcd", False)
    assert extract_module._join_cells(["abcdef"], 3) == ("abc", True)


# ---- PDF ----


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"%PDF-1.7",
        b"%PDF-1.7\n%%EOF",
        b"not a pdf at all",
        minimal_pdf("x")[:60],
        b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 9 0 R >>\nendobj\ntrailer\n<< /Root 1 0 R >>",
    ],
)
def test_a_pdf_with_nothing_readable_in_it_is_refused(data: bytes) -> None:
    refusal(data, "pdf")


def test_pdf_pages_are_joined_and_cut_at_the_limit() -> None:
    data = minimal_pdf("First page", "Second page", "Third page")
    assert text_of(data, "pdf") == "First page\nSecond page\nThird page"
    assert extract(data, "pdf", char_limit=14) == Extracted("First page\nSeco", True)


# ---- RTF ----


def rtf(body: str) -> bytes:
    return ("{\\rtf1\\ansi " + body + "}").encode("latin-1")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("Hello\\par World", "Hello\nWorld"),
        ("a\\tab b\\line c", "a\tb\nc"),
        ("caf\\'e9", "café"),
        ("\\'e9\\'e8 \\'e7", "éè ç"),
        ("\\u233?t\\u233?", "été"),  # the '?' after each is the fallback: skipped
        ("\\uc0\\u233 t", "ét"),  # \uc0: no fallback follows
        ("\\uc2\\u233??x", "éx"),
        ("\\u-10179?\\u-8704?", "\U0001f600"),  # a surrogate pair, written as negatives
        ("\\u233\\'3f!", "é!"),  # the fallback may be a hex escape
        ("\\u1114112?x", "x"),  # past the last code point: dropped
        ("\\{braces\\} and \\\\ backslash", "{braces} and \\ backslash"),
        ("a\\~b\\_c\\-d", "a b‑c­d"),
        ("{\\*\\generator Msftedit 5.41;}text", "text"),
        ("{\\fonttbl{\\f0 Arial;}{\\f1 Times;}}text", "text"),
        ("{\\colortbl;\\red255\\green0\\blue0;}text", "text"),
        ("{\\info{\\author Someone}{\\title Hidden}}text", "text"),
        ("{\\stylesheet{\\s0 Normal;}}{\\pict\\wmetafile8 0102030405}text", "text"),
        ("before{\\*\\unknowndest hidden {nested hidden}}after", "beforeafter"),
        ("{\\b bold} plain", "bold plain"),
        ("line one\r\nline two", "line oneline two"),  # raw line ends are not text
        ("\\bin5 \x00\x01{}\\after", "after"),  # five raw bytes, braces and all
        ("\\bin0 x", "x"),
        ("\\bin-5 x", "x"),
        ("a\\emdash b\\endash c\\bullet", "a—b–c•"),
        ("\\lquote x\\rquote  \\ldblquote y\\rdblquote", "‘x’ “y”"),
        ("\\unknownword12 kept", "kept"),
    ],
)
def test_rtf_constructs(body: str, expected: str) -> None:
    assert text_of(rtf(body), "rtf") == expected


def test_rtf_hex_escapes_use_the_documents_and_the_fonts_code_page() -> None:
    assert text_of(b"{\\rtf1\\ansi\\ansicpg1251 \\'e9}", "rtf") == "й"  # Cyrillic й
    assert text_of(b"{\\rtf1\\ansi\\ansicpg1252 \\'e9}", "rtf") == "é"
    # A code page Python does not have: UTF-8, and bytes that are not UTF-8 are dropped.
    assert text_of(b"{\\rtf1\\ansi\\ansicpg99999 \\'c3\\'a9\\'ff}", "rtf") == "é"
    fonts = (
        b"{\\rtf1\\ansi{\\fonttbl{\\f0\\fcharset204 A;}{\\f1\\fcharset161 B;}{\\f2\\fcharset77 C;}}"
    )
    assert text_of(fonts + b"\\f0 \\'e9 \\f1 \\'e1 \\f9 \\'e9}", "rtf") == "й α é"
    # A font switched inside a group ends with the group.
    assert text_of(fonts + b"{\\f0 \\'e9}\\'e9}", "rtf") == "йé"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            '{\\field{\\*\\fldinst HYPERLINK "https://example.com/a"}{\\fldrslt link}}',
            'link("https://example.com/a")',
        ),
        ('{\\field{\\*\\fldinst{HYPERLINK "u"}}{\\fldrslt{\\ul shown}}} after', 'shown("u") after'),
        ("{\\field{\\*\\fldinst PAGE}{\\fldrslt 7}}", "7"),
        ('{\\fldinst HYPERLINK "no field around it"}x', "x"),
        ('{\\*\\hidden{\\field{\\*\\fldinst HYPERLINK "u"}{\\fldrslt t}}}x', "x"),
    ],
)
def test_rtf_fields_show_their_result_and_a_links_target(body: str, expected: str) -> None:
    assert text_of(rtf(body), "rtf") == expected


def test_rtf_field_instructions_are_kept_only_up_to_a_cap() -> None:
    target = "u" * 70_000
    data = rtf('{\\field{\\*\\fldinst HYPERLINK "' + target + '"}{\\fldrslt shown}}')
    assert text_of(data, "rtf", char_limit=200_000) == "shown"  # no closing quote was kept


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"{\\rtf1 inside}outside the document", "inside"),
        (b"{\\rtf1 one}{\\rtf1 two}", "one"),
        (b"}{\\rtf1 after a stray close}", ""),
        (b"{\\rtf1 never closed", "never closed"),
        (b"{\\rtf1 ends with a backslash\\", "ends with a backslash"),
        (b"{\\rtf1 x\\'", "x"),  # half a hex escape
        (b"{\\rtf1 \\'zz}", "zz"),
        (b"plain text, no group at all", "plain text, no group at all"),
        (b"", ""),
        (b"\\\\\\\\\\", "\\\\"),
        (b"{\\rtf1 a\x00b}", "ab"),  # NUL never reaches the caller
        (b"{\\rtf1 \\u55357?}", "�"),  # half a surrogate pair
    ],
)
def test_rtf_that_is_broken_gives_what_text_there_is(data: bytes, expected: str) -> None:
    assert text_of(data, "rtf") == expected


def test_rtf_nested_past_any_sane_depth_is_read_without_recursion() -> None:
    depth = 200_000
    data = b"{\\rtf1 " + b"{" * depth + b"deep" + b"}" * depth + b" after}"
    assert text_of(data, "rtf") == "deep after"
    assert text_of(b"}" * depth + b"{\\rtf1 x}", "rtf") == ""


def test_rtf_stops_reading_at_the_character_limit() -> None:
    data = rtf("word " * 100_000)
    result = extract(data, "rtf", char_limit=20)
    assert result == Extracted("word word word word w", True)
    hexes = rtf("\\'41" * 100_000)
    assert extract(hexes, "rtf", char_limit=10) == Extracted("A" * 11, True)


def test_rtf_with_more_control_words_than_the_allowance_is_cut_or_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(extract_legacy, "_RTF_TOKEN_CAP", 50)
    monkeypatch.setattr(extract_legacy, "_RTF_TOKENS_PER_CHAR", 0)
    some_text = rtf("kept " + "\\b0" * 100 + " never reached")
    assert extract(some_text, "rtf", char_limit=1000) == Extracted("kept ", True)
    assert "too complex" in refusal(rtf("\\b0" * 100 + " never reached"), "rtf")


# ---- Word 97 .doc ----


def doc_file(
    *,
    clx: bytes | None = None,
    text: bytes = b"Hello",
    table_name: str = "0Table",
    flags: int = 0,
    magic: int = 0xA5EC,
    word_size: int = 5000,
    fc_clx: int = 0,
    lcb_clx: int | None = None,
    streams: dict[str, bytes] | None = None,
) -> bytes:
    """A .doc whose piece table is `clx` (default: one 8-bit piece holding `text` at 4200)."""
    stream = bytearray(word_size)
    if word_size >= 2:
        struct.pack_into("<H", stream, 0, magic)
    if word_size >= 0x0C:
        struct.pack_into("<H", stream, 0x0A, flags)
    if word_size >= 4200 + len(text):
        stream[4200 : 4200 + len(text)] = text
    if clx is None:
        clx = pieces([(0, len(text), 4200, True)])
    table = bytearray(4608)
    table[fc_clx : fc_clx + len(clx)] = clx
    if word_size >= 0x1AA:
        struct.pack_into("<II", stream, 0x1A2, fc_clx, len(clx) if lcb_clx is None else lcb_clx)
    files = {table_name: bytes(table), "WordDocument": bytes(stream)}
    if streams is not None:
        files = streams
    return _compound_file(files)


def pieces(runs: list[tuple[int, int, int, bool]], *, prefix: bytes = b"") -> bytes:
    """A Clx with one piece per (first cp, last cp, byte offset, 8-bit?)."""
    cps = [runs[0][0]] + [end for _, end, _, _ in runs]
    plc = struct.pack(f"<{len(cps)}I", *cps)
    for _, _, at, compressed in runs:
        fc = (at * 2) | 0x40000000 if compressed else at
        plc += struct.pack("<HIH", 0, fc, 0)
    return prefix + struct.pack("<BI", 0x02, len(plc)) + plc


def test_doc_text_in_either_encoding_with_marks_turned_into_whitespace() -> None:
    assert text_of(minimal_doc("Plain\nsecond line", compressed=True), "doc") == (
        "Plain\nsecond line"
    )
    assert text_of(minimal_doc("Unicode — café"), "doc") == "Unicode — café"
    marks = doc_file(text=b"cell\x07next\x0bline\x0cpage\x01\x13gone\x15")
    assert text_of(marks, "doc") == "cell\tnext\nline\npagegone"


def test_doc_pieces_are_joined_in_order_after_property_runs() -> None:
    clx = pieces([(0, 3, 4202, True), (3, 5, 4200, True)], prefix=b"\x01\x02\x00\xaa\xbb")
    assert text_of(doc_file(clx=clx, text=b"loHel"), "doc") == "Hello"


def test_doc_table_stream_is_the_one_the_header_names_or_the_other() -> None:
    assert text_of(doc_file(table_name="1Table", flags=0x0200), "doc") == "Hello"
    assert text_of(doc_file(table_name="1Table", flags=0), "doc") == "Hello"  # only one there
    assert text_of(doc_file(table_name="0Table", flags=0x0200), "doc") == "Hello"


@pytest.mark.parametrize(
    ("data", "said"),
    [
        (b"not an OLE file", "file is not a Word .doc document"),
        (b"", "file is not a Word .doc document"),
        (OLE + b"\x00" * 100, "could not read Word .doc document"),
        (OLE + bytes(range(256)) * 8, "could not read Word .doc document"),
        (minimal_doc("x")[:700], "could not read Word .doc document"),
    ],
)
def test_a_doc_that_is_not_a_compound_file_is_refused(data: bytes, said: str) -> None:
    assert refusal(data, "doc") == said


def big(byte: bytes = b"\x00") -> bytes:
    return byte * 4608


@pytest.mark.parametrize(
    ("data", "said"),
    [
        (doc_file(streams={"Workbook": big(), "Other": big()}), "has no WordDocument stream"),
        (doc_file(magic=0x1234), "file is not a Word .doc document"),
        (
            doc_file(streams={"0Table": big(), "WordDocument": b"\xec\xa5" + bytes(4606)})[:-4200],
            None,  # the stream runs past the end of the file
        ),
        (doc_file(table_name="2Table"), "has no table stream"),
        (doc_file(lcb_clx=0), "piece table is missing"),
        (doc_file(fc_clx=4000, lcb_clx=5000), "piece table is missing"),  # past the table stream
        (doc_file(fc_clx=0xFFFFFFF0), "piece table is missing"),
        (doc_file(clx=b"\x07" + bytes(30)), "piece table is missing"),
        (doc_file(clx=b"\x01\x02\x00\xaa\xbb"), "piece table is missing"),  # only property runs
        (doc_file(clx=b"\x01\xff"), "piece table is truncated"),
        (doc_file(clx=b"\x02\x10\x00"), "piece table is truncated"),
        (doc_file(clx=b"\x02\xff\xff\x00\x00" + bytes(16)), "piece table is truncated"),
        (doc_file(clx=struct.pack("<BI", 2, 15) + bytes(15)), "piece table is truncated"),
        (doc_file(clx=struct.pack("<BI", 2, 4) + bytes(4)), "piece table is truncated"),
        (doc_file(clx=pieces([(5, 0, 4200, True)])), "piece table is invalid"),  # runs backwards
        (doc_file(clx=pieces([(0, 100_000, 4200, True)])), "piece table is invalid"),
        (doc_file(clx=pieces([(0, 900, 4200, True)])), "text is outside the document stream"),
        (doc_file(clx=pieces([(0, 500, 4200, False)])), "text is outside the document stream"),
        (doc_file(clx=pieces([(0, 5, 0x3FFFFFF0, False)])), "text is outside the document stream"),
        (doc_file(text=b"\x01\x02\x03\x04\x05"), "could not extract readable text"),
        (doc_file(text=b"     "), "could not extract readable text"),
    ],
)
def test_a_doc_whose_structure_points_nowhere_is_refused(data: bytes, said: str | None) -> None:
    message = refusal(data, "doc")
    if said is not None:
        assert said in message


def test_a_word_stream_too_short_to_hold_its_header_is_refused() -> None:
    short = _compound_file({"0Table": big(), "WordDocument": b"\xec\xa5" + bytes(4606)})
    # A real header, but the piece table it names is empty.
    assert "piece table is missing" in refusal(short, "doc")
    assert extract_module._mostly_text("ordinary text") is True
    assert extract_module._mostly_text("") is False
    assert extract_module._mostly_text("ab\x01") is False  # one in three is a control code
    assert extract_module._mostly_text("a" * 40 + "\x01") is True


def test_a_doc_with_more_pieces_than_the_cap_is_refused() -> None:
    count = extract_legacy._PIECE_CAP + 1
    plc = struct.pack(f"<{count + 1}I", *range(count + 1)) + bytes(8 * count)
    clx = struct.pack("<BI", 0x02, len(plc)) + plc
    word = bytearray(5000)
    struct.pack_into("<II", word, 0x1A2, 0, len(clx))
    with pytest.raises(ExtractError, match="too many text pieces"):
        extract_module._doc_text(bytes(word), clx, 1000)


def test_doc_pieces_that_overlap_cannot_multiply_the_text() -> None:
    """Every piece may point at the same bytes: 6000 pieces of 800 characters from a 5 KB
    stream. Reading stops at the limit; with no limit in reach, at the decoding cap."""
    runs = [(i * 800, (i + 1) * 800, 4200, True) for i in range(6000)]
    plc_clx = pieces(runs)
    word = bytearray(b"A" * 5000)
    struct.pack_into("<II", word, 0x1A2, 0, len(plc_clx))
    text = extract_module._doc_text(bytes(word), plc_clx, 1000)
    assert 1000 < len(text) <= 1800
    # Control codes are dropped after decoding, so they never fill the limit: capped instead.
    struct.pack_into("<II", word, 0x1A2, 0, len(plc_clx))
    word[4200:5000] = b"\x01" * 800
    with pytest.raises(ExtractError, match="too complex to extract"):
        extract_module._doc_text(bytes(word), plc_clx, 1000)
