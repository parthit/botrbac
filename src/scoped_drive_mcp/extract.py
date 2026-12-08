"""Turn downloaded Office and PDF bytes into plain text.

Extraction needs no temporary Drive copies and no native binaries such as poppler.
Dependencies are pure Python so the Vercel function stays small. Legacy .doc files are
read from the OLE compound document; the piece table is the Word 97 layout, which
later .doc files still start with.

These functions read untrusted bytes in the calling process. The service runs them in
a child process with hard memory and CPU limits instead (see extract_worker.py); the
limits here keep normal files well inside those.

Every extractor works under one `_Budget` for the whole file. The byte caps bound how
big a file is, not how much work it asks for: a part can be listed many times, an
element can be nested or repeated, and a few kilobytes can compress a million empty
rows. So each file also gets a fixed allowance of parts, XML elements, spreadsheet
rows and cells, PDF operators and output characters, shared by all its parts, and
extraction stops as soon as it has the characters the caller asked for. When an
allowance runs out after some text was read, that text is returned marked truncated.

This module chooses the extractor (`document_kind`, `extract`). The extractors are in
extract_pdf.py, extract_ooxml.py and extract_legacy.py, and what they share is in
extract_budget.py. The names they define stay importable from here, except the work
allowances: each of those is only in the module that reads it.
"""

from .extract_budget import (  # noqa: F401
    Extracted,
    ExtractError,
    _add_block,
    _Budget,
    _clip,
    _OutOfBudget,
    _sniff_kind,
    clean_text,
)
from .extract_legacy import (  # noqa: F401
    _clean_word_chars,
    _doc,
    _doc_text,
    _mostly_text,
    _rtf,
    _rtf_text,
)
from .extract_ooxml import (  # noqa: F401
    _docx,
    _join_cells,
    _load_workbook,
    _local,
    _MeteredReader,
    _MeteredZip,
    _open_zip,
    _part_blocks,
    _part_text,
    _pptx,
    _slide_names,
    _unique_sheets,
    _workbook_tabs,
    _xlsx,
    _xml_events,
    read_xlsx_tabs,
    xlsx_tabs,
)
from .extract_pdf import (  # noqa: F401
    _cut_pdf_string,
    _is_pdf_string,
    _pdf,
    _pdf_entry,
    _pdf_items,
    _pdf_object,
    _pdf_resources,
    _pdf_stream_size,
    _PdfPages,
    _PdfStop,
    _watch_parsing,
)

MIME_KIND: dict[str, str] = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-word.document.macroenabled.12": "docx",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.ms-powerpoint.presentation.macroenabled.12": "pptx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-excel.sheet.macroenabled.12": "xlsx",
    "application/rtf": "rtf",
    "text/rtf": "rtf",
    "application/x-rtf": "rtf",
}

EXT_KIND: dict[str, str] = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".docm": "docx",
    ".doc": "doc",
    ".pptx": "pptx",
    ".pptm": "pptx",
    ".xlsx": "xlsx",
    ".xlsm": "xlsx",
    ".rtf": "rtf",
}

# Mimes Drive uses when it does not know the real type. The file name is the fallback.
GENERIC_MIMES = frozenset(
    {
        "",
        "application/octet-stream",
        "application/zip",
        "application/x-zip-compressed",
        "binary/octet-stream",
    }
)


def document_kind(mime_type: str, name: str) -> str | None:
    """Which extractor to use, or None when the file should be returned as bytes."""
    mime = mime_type.lower().split(";")[0].strip()
    if mime in MIME_KIND:
        return MIME_KIND[mime]
    if mime in GENERIC_MIMES:
        ext = _extension(name)
        return EXT_KIND.get(ext)
    return None


def extract(data: bytes, kind: str, *, char_limit: int) -> Extracted:
    """Extract plain text in this process. The text may run one character past
    `char_limit` (the caller truncates); `truncated` says whether anything was left out."""
    if char_limit < 1:
        raise ExtractError("character limit is too small")
    kind = _sniff_kind(kind, data)
    if kind == "pdf":
        result = _pdf(data, char_limit)
    elif kind == "docx":
        result = _docx(data, char_limit)
    elif kind == "pptx":
        result = _pptx(data, char_limit)
    elif kind == "xlsx":
        result = _xlsx(data, char_limit)
    elif kind == "rtf":
        result = _rtf(data, char_limit)
    elif kind == "doc":
        result = _doc(data, char_limit)
    else:
        raise ExtractError(f"no text extractor for {kind}")
    text = clean_text(result.text.replace("\x00", ""))
    return Extracted(text[: char_limit + 1], result.truncated or len(text) > char_limit)


def extract_text(data: bytes, kind: str, *, char_limit: int) -> str:
    """Extract plain text. May run slightly past `char_limit`; the caller truncates."""
    return extract(data, kind, char_limit=char_limit).text


def _extension(name: str) -> str:
    dot = name.rfind(".")
    if dot < 0 or dot == len(name) - 1:
        return ""
    return name[dot:].lower()
