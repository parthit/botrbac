"""Text from Office Open XML packages: Word (.docx), PowerPoint (.pptx) and Excel (.xlsx).

Word and PowerPoint parts are streamed through the defused XML parser, each element
counted against the file's budget. Excel is read by openpyxl through a metered view of
the zip, so the tags it parses are counted before it parses them.
"""

import io
import re
import zipfile
import zlib
from collections.abc import Iterator
from typing import Any
from xml.etree.ElementTree import ParseError as XmlParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import iterparse as xml_iterparse

from .extract_budget import (
    _PART_CAP,
    _ZIP_MAGIC,
    Extracted,
    ExtractError,
    _add_block,
    _Budget,
    _clip,
    _OutOfBudget,
    _sniff_kind,
    clean_text,
)

# Returned text stops a little past the caller's limit so the service can mark it truncated.
_ZIP_ENTRY_CAP = 2000
_UNCOMPRESSED_CAP = 32 * 1024 * 1024
# How deep XML elements may nest. Real documents (tables in tables) stay far below it.
_XML_DEPTH_CAP = 256
# openpyxl joins every named style (<cellStyle>) with the custom number formats
# (<numFmt>), which is quadratic. Named styles add no text, so they are not read.
_XLSX_NAMED_STYLES = re.compile(
    rb"<(?:[A-Za-z_][\w.-]*:)?cellStyles\b.*?</(?:[A-Za-z_][\w.-]*:)?cellStyles\s*>", re.DOTALL
)

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG = "{http://schemas.openxmlformats.org/package/2006/relationships}"

# Reading a zip member can fail past the directory check: a bad CRC, a broken deflate
# stream, an encrypted entry or an unsupported compression method.
_ZIP_READ_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError)


def _open_zip(data: bytes) -> zipfile.ZipFile:
    if not data.startswith(_ZIP_MAGIC):
        raise ExtractError("file is not a zip package")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ExtractError("file is not a valid Office package") from exc
    infos = archive.infolist()
    if len(infos) > _ZIP_ENTRY_CAP:
        raise ExtractError("Office package has too many parts")
    total = 0
    for info in infos:
        total += max(info.file_size, 0)
        if total > _UNCOMPRESSED_CAP:
            raise ExtractError("Office package is too large to extract")
    return archive


def _local(tag: str, ns: str) -> str:
    return f"{ns}{tag}"


def _xml_events(archive: zipfile.ZipFile, name: str, budget: _Budget) -> Iterator[tuple[str, Any]]:
    """("start" | "end", element) for one package part, streamed, or nothing if it is missing.

    Every element counts against the file's budget, so a huge part stops being parsed
    once the budget is spent rather than after it is all in memory. An element is
    dropped from the tree after its end event, so read its text then, not later.
    """
    try:
        source = archive.open(name)
    except KeyError:
        return
    except _ZIP_READ_ERRORS as exc:
        raise ExtractError("file is not a valid Office package") from exc
    stack: list = []
    with source:
        try:
            for event, node in xml_iterparse(source, events=("start", "end")):
                if event == "start":
                    # Attributes are parsed too: one element can carry a million.
                    budget.node(1 + len(node.attrib))
                    stack.append(node)
                    if len(stack) > _XML_DEPTH_CAP:
                        raise ExtractError("document is too complex to extract; use download_file")
                    yield event, node
                else:
                    yield event, node
                    stack.pop()
                    node.clear()
                    if stack:
                        # Earlier siblings are gone already, so this is the parent's only child.
                        stack[-1].remove(node)
        except (XmlParseError, DefusedXmlException) as exc:
            raise ExtractError("could not parse document XML") from exc
        except _ZIP_READ_ERRORS as exc:
            raise ExtractError("file is not a valid Office package") from exc


def _part_text(archive: zipfile.ZipFile, name: str, ns: str, budget: _Budget) -> str:
    """The paragraphs of one part, a line each, in document order.

    A paragraph nested inside another (a text box in a Word paragraph) gets its own
    line after its parent's; its text is not repeated in the parent's line. Characters
    are counted here (the part's own newlines too) but not the part as a block; the
    caller counts that once it knows the part has text. If the work allowance runs out,
    the paragraphs read so far are returned and the budget is marked truncated.
    """
    paragraph_tag, text_tag = _local("p", ns), _local("t", ns)
    break_tag, tab_tag = _local("br", ns), _local("tab", ns)
    lines: list[list[str]] = []
    open_lines: list[list[str]] = []
    try:
        for event, node in _xml_events(archive, name, budget):
            tag = node.tag
            if event == "start":
                if tag == paragraph_tag:
                    if lines:
                        budget.add_chars(1)  # the newline before it
                    line: list[str] = []
                    lines.append(line)
                    open_lines.append(line)
                elif open_lines and tag == tab_tag:
                    open_lines[-1].append("\t")
                    budget.add_chars(1)
                elif open_lines and tag == break_tag:
                    open_lines[-1].append("\n")
                    budget.add_chars(1)
            elif tag == paragraph_tag:
                if open_lines:
                    open_lines.pop()
            elif tag == text_tag and open_lines:
                text = node.text
                if text:
                    open_lines[-1].append(text)
                    budget.add_chars(len(text))
            if budget.full:
                break
    except _OutOfBudget as exc:
        budget.stop(exc)
    return "\n".join("".join(line) for line in lines)


def _part_blocks(archive: zipfile.ZipFile, parts: list[str], ns: str, budget: _Budget) -> str:
    blocks: list[str] = []
    for name in parts:
        if budget.full or budget.truncated:
            break
        budget.part()
        _add_block(blocks, _part_text(archive, name, ns, budget), budget, counted=True)
    return _clip(blocks, budget.char_goal)


def _docx(data: bytes, char_limit: int) -> Extracted:
    archive = _open_zip(data)
    budget = _Budget(char_limit)
    try:
        names = set(archive.namelist())
        if "word/document.xml" not in names:
            raise ExtractError("Word file has no document.xml")
        parts = ["word/document.xml", "word/footnotes.xml", "word/endnotes.xml"]
        parts += sorted(
            name for name in names if name.lower().startswith(("word/header", "word/footer"))
        )
        parts = [name for name in parts if name in names]
        return budget.result(_part_blocks(archive, parts, _W, budget), char_limit)
    finally:
        archive.close()


def _pptx(data: bytes, char_limit: int) -> Extracted:
    archive = _open_zip(data)
    budget = _Budget(char_limit)
    try:
        slides = _slide_names(archive, budget)
        if not slides:
            raise ExtractError("PowerPoint file has no slides")
        return budget.result(_part_blocks(archive, slides, _A, budget), char_limit)
    finally:
        archive.close()


def _slide_names(archive: zipfile.ZipFile, budget: _Budget) -> list[str]:
    """Slide parts in presentation order, each once, only those in the package.

    presentation.xml may list one slide relationship any number of times; reading it
    again would add no text, only work.
    """
    names = set(archive.namelist())
    targets: dict[str, str] = {}
    for event, rel in _xml_events(archive, "ppt/_rels/presentation.xml.rels", budget):
        if event != "start" or not rel.tag.endswith("Relationship"):
            continue
        attrib = rel.attrib
        rel_id = attrib.get("Id", "")
        target = attrib.get("Target", "")
        rel_type = attrib.get("Type", "")
        if rel_id and target and rel_type.endswith("/slide"):
            targets[rel_id] = target.lstrip("/")
    ordered: list[str] = []
    seen: set[str] = set()
    if targets:
        slide_tag, id_attr = _local("sldId", _P), _local("id", _R)
        for event, node in _xml_events(archive, "ppt/presentation.xml", budget):
            if event != "start" or node.tag != slide_tag:
                continue
            target = targets.get(node.attrib.get(id_attr, ""))
            if not target:
                continue
            path = target if target.startswith("ppt/") else f"ppt/{target}"
            if path in seen or path not in names:
                continue
            seen.add(path)
            ordered.append(path)
            if len(ordered) > _PART_CAP:
                raise ExtractError("PowerPoint file has too many slides to extract")
    if ordered:
        return ordered
    return sorted(
        name for name in names if name.startswith("ppt/slides/slide") and name.endswith(".xml")
    )


def _xlsx(data: bytes, char_limit: int) -> Extracted:
    tabs, truncated = read_xlsx_tabs(data, char_limit)
    text = _clip([text for _, text in tabs], char_limit + 1)
    return Extracted(text, truncated or len(text) > char_limit)


def xlsx_tabs(data: bytes, char_limit: int) -> list[tuple[str, str]]:
    """(tab title, text) for each non-empty tab, in order, stopping once past `char_limit`.

    Rows are tab-separated. With more than one tab, each tab's text starts with a
    `# <title>` line. Callers that need to know which tab a cut landed in use the titles
    here rather than searching the text, where a cell can also start with `# `.
    """
    return read_xlsx_tabs(data, char_limit)[0]


def read_xlsx_tabs(data: bytes, char_limit: int) -> tuple[list[tuple[str, str]], bool]:
    """xlsx_tabs, and whether text was left out (the limit, or a work allowance ran out)."""
    if char_limit < 1:
        raise ExtractError("character limit is too small")
    _sniff_kind("xlsx", data)  # refuses a legacy binary workbook
    archive_check = _open_zip(data)
    archive_check.close()
    budget = _Budget(char_limit)
    try:
        workbook = _load_workbook(data, budget)
    except ExtractError:
        raise
    except Exception as exc:
        raise ExtractError("could not read spreadsheet") from exc
    try:
        tabs = _workbook_tabs(workbook, budget)
    except ExtractError:
        raise
    except Exception as exc:
        raise ExtractError("could not read spreadsheet") from exc
    finally:
        workbook.close()
    if budget.truncated and not tabs:
        raise ExtractError(budget.reason)
    tabs = [(clean_text(title), clean_text(text)) for title, text in tabs]
    return tabs, budget.truncated or budget.full


def _join_cells(cells: list[str], room: int) -> tuple[str, bool]:
    """Cells joined by tabs, cut to `room` characters before they are joined (one shared
    string can be repeated in every cell of a row), and whether anything was cut."""
    out: list[str] = []
    size = 0
    for index, cell in enumerate(cells):
        if index:
            if size >= room:
                return "".join(out), True
            out.append("\t")
            size += 1
        if size + len(cell) > room:
            out.append(cell[: max(room - size, 0)])
            return "".join(out), True
        out.append(cell)
        size += len(cell)
    return "".join(out), False


def _workbook_tabs(workbook: Any, budget: _Budget) -> list[tuple[str, str]]:
    sheets = list(workbook.worksheets)
    tabs: list[tuple[str, str]] = []
    multi = len(sheets) > 1
    for sheet in sheets:
        rows: list[str] = []
        if multi:
            rows.append(f"# {sheet.title}")
            budget.add_chars(len(rows[-1]) + (1 if tabs else 0))
        try:
            for row in sheet.iter_rows(values_only=True):
                # Every row is work, even one with no cells, and rows openpyxl fills in
                # for a gap in the row numbers are rows too.
                budget.cell(len(row) + 1)
                cells = ["" if cell is None else str(cell) for cell in row]
                while cells and cells[-1] == "":
                    cells.pop()
                if not cells:
                    continue
                # The newline before the row: after the title, an earlier row or tab.
                newline = 1 if rows or tabs else 0
                # A cut row fills the room, so the budget is full after it.
                line, _ = _join_cells(cells, budget.room - newline)
                rows.append(line)
                budget.add_chars(len(line) + newline)
                if budget.full:
                    break
        except _OutOfBudget as exc:
            budget.stop(exc)
        if rows:
            tabs.append((str(sheet.title), "\n".join(rows).replace("\x00", "")))
        if budget.full or budget.truncated:
            break
    return tabs


class _MeteredReader:
    """A zip member stream that counts the XML tags read through it."""

    def __init__(self, source: Any, budget: _Budget, strings: bool = False) -> None:
        self._source = source
        self._budget = budget
        self._strings = strings

    def read(self, size: int = -1) -> bytes:
        data = self._source.read(size)
        self._budget.xml_bytes(data, strings=self._strings)
        return data

    def close(self) -> None:
        self._source.close()

    def __enter__(self) -> "_MeteredReader":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)


class _MeteredZip:
    """The workbook's zip as openpyxl sees it: every member it reads is metered.

    openpyxl parses the XML itself, so the element count comes from the raw bytes as
    they are read, before parsing, and covers every part it touches. The shared-string
    table is counted against its own allowance, and named styles are left out of the
    stylesheet (see `_XLSX_NAMED_STYLES`).
    """

    def __init__(self, archive: zipfile.ZipFile, budget: _Budget) -> None:
        self._archive = archive
        self._budget = budget
        self.reading_strings = False

    def open(self, name: str, *args: Any, **kwargs: Any) -> _MeteredReader:
        source = self._archive.open(name, *args, **kwargs)
        return _MeteredReader(source, self._budget, strings=self.reading_strings)

    def read(self, name: str, *args: Any, **kwargs: Any) -> bytes:
        data = self._archive.read(name, *args, **kwargs)
        self._budget.xml_bytes(data)
        if name == "xl/styles.xml":  # the path openpyxl reads styles from
            data = _XLSX_NAMED_STYLES.sub(b"", data)
        return data

    def __getattr__(self, name: str) -> Any:
        return getattr(self._archive, name)


def _load_workbook(data: bytes, budget: _Budget) -> Any:
    """openpyxl.load_workbook(read_only=True, data_only=True) with the file's budget applied.

    workbook.xml may point many sheets at one part; each sheet is read once. External
    links are not loaded: they hold cached copies of other workbooks and add no text.
    """
    from openpyxl.reader.excel import ExcelReader

    class _Reader(ExcelReader):
        archive: Any  # openpyxl's zip, then the metered one below

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.archive = _MeteredZip(self.archive, budget)

        def read_strings(self) -> None:
            self.archive.reading_strings = True
            try:
                super().read_strings()
            finally:
                self.archive.reading_strings = False

        def read_worksheets(self) -> None:
            self.parser.sheets = _unique_sheets(self.parser)
            super().read_worksheets()

    reader = _Reader(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    reader.read()
    return reader.wb


def _unique_sheets(parser: Any) -> list[Any]:
    sheets = list(parser.sheets)
    if len(sheets) > _PART_CAP:
        raise ExtractError("spreadsheet has too many sheets to extract; use download_file")
    rels = parser.rels
    kept = []
    seen: set[str] = set()
    for sheet in sheets:
        rel = rels.get(sheet.id) if sheet.id else None
        if rel is None or rel.target in seen:
            continue
        seen.add(rel.target)
        kept.append(sheet)
    return kept
