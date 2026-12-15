"""Text from the older formats: RTF, and legacy Word .doc files.

RTF is read with a linear scanner of our own over striprtf's tables. A .doc is read
from its OLE compound document; the piece table is the Word 97 layout, which later
.doc files still start with.
"""

import codecs
import io
import re
import struct

from .extract_budget import _OLE_MAGIC, Extracted, ExtractError, _Budget, _OutOfBudget

_PIECE_CAP = 10_000
# RTF tokens (control words, text runs), about 0.3 us each.
_RTF_TOKEN_CAP = 1_000_000
_RTF_TOKENS_PER_CHAR = 10
# Text a legacy .doc may decode, including control characters that are thrown away.
_TEXT_CAP = 4_000_000

# RTF is read with our own linear scanner, using striprtf's tables. striprtf's
# rtf_to_text runs two regexes (hyperlinks and the font table) whose backtracking is
# quadratic or worse on crafted input: 70 KB took over a minute.
_RTF_TOKEN = re.compile(
    rb"\\([a-z]{1,32})(-?\d{1,10})?[ ]?|\\'([0-9a-f]{2})|\\([^a-z])|([{}])|[\r\n]+|([^\\{}\r\n]+)",
    re.IGNORECASE,
)


def _rtf(data: bytes, char_limit: int) -> Extracted:
    budget = _Budget(char_limit)
    try:
        text = _rtf_text(data, char_limit, budget)
    except ExtractError:
        raise
    except Exception as exc:
        raise ExtractError("could not read RTF") from exc
    return budget.result(text, char_limit)


# striprtf turns a hyperlink field into its shown text followed by the quoted target in
# parentheses, `text("url")`. Field instructions are kept to do the same, up to this
# many characters for the whole file.
_RTF_FIELD_INSTRUCTION_CAP = 65_536
_RTF_HYPERLINK = re.compile(r'HYPERLINK\s(".*")', re.IGNORECASE | re.DOTALL)


def _rtf_text(data: bytes, char_limit: int, budget: _Budget) -> str:
    """Plain text of an RTF document, following striprtf's rules, in one pass.

    Text runs are one token, so a long run of picture hex data is cheap. `\\binN` data is
    skipped. Stops once past `char_limit`, or with the text so far when the token
    allowance runs out.
    """
    from striprtf.striprtf import charset_map, destinations, specialchars

    token_cap = max(_RTF_TOKEN_CAP, _RTF_TOKENS_PER_CHAR * char_limit)
    encoding = "cp1252"
    fonts: dict[bytes, str] = {}
    stack: list[tuple[int, bool, bool, bytes | None, bool, bool]] = []
    ucskip = 1
    curskip = 0
    ignorable = suppress = in_fonttbl = in_fldinst = False
    current_font: bytes | None = None
    font_entry: bytes | None = None
    hexes = bytearray()
    out: list[str] = []
    depth = 0
    in_document = False
    # Open \\field groups: (the depth of the group, its instruction text so far).
    fields: list[tuple[int, list[str]]] = []
    instruction_room = _RTF_FIELD_INSTRUCTION_CAP

    def emit(text: str) -> None:
        if text:
            out.append(text)
            budget.add_chars(len(text))

    def decode_hexes() -> None:
        codec = fonts.get(current_font, encoding) if current_font is not None else encoding
        try:
            codecs.lookup(codec)
        except LookupError:
            codec = "cp1252"
        emit(bytes(hexes).decode(codec, errors="ignore"))
        hexes.clear()

    pos = 0
    end = len(data)
    while pos < end and not budget.full:
        match = _RTF_TOKEN.match(data, pos)
        if match is None:  # a lone backslash at the very end
            pos += 1
            continue
        pos = match.end()
        try:
            budget.node(cap=token_cap)
        except _OutOfBudget as exc:
            budget.stop(exc)
            break
        word, arg, hexpair, char, brace, run = match.groups()
        if hexes and hexpair is None:
            decode_hexes()
        if brace:
            curskip = 0
            if brace == b"{":
                depth += 1
                in_document = True
                stack.append((ucskip, ignorable, suppress, current_font, in_fonttbl, in_fldinst))
            else:
                depth -= 1
                if stack:
                    state = stack.pop()
                    ucskip, ignorable, suppress, current_font, in_fonttbl, in_fldinst = state
                else:
                    ucskip = 0
                    ignorable = True
                while fields and fields[-1][0] > depth:  # a field group closed
                    link = _RTF_HYPERLINK.search("".join(fields.pop()[1]))
                    if link and not ignorable and not suppress:
                        emit(f"({link.group(1)})")
                if in_document and depth <= 0:
                    break  # anything after the document group is discarded, as Word does
        elif char:
            curskip = 0
            key = char.decode("latin-1")
            if key in specialchars:
                if not ignorable:
                    emit(specialchars[key])
            elif key == "*":
                ignorable = True
        elif word:
            curskip = 0
            name = word.decode("ascii")
            if name == "bin" and arg:
                pos = min(end, pos + max(int(arg), 0))  # raw binary data, never text
                continue
            if name == "field":
                fields.append((depth, []))
            elif name == "fldinst" and fields:
                in_fldinst = True  # a destination: kept only to find a hyperlink target
            if name == "fonttbl":
                in_fonttbl = True  # a destination, so ignorable: only fonts are read in it
            elif in_fonttbl:
                if name == "f":
                    font_entry = arg
                elif name == "fcharset" and font_entry is not None and arg:
                    fonts[font_entry] = charset_map.get(int(arg), "cp1252")
            if name in destinations:
                ignorable = True
            elif name == "ansicpg" and arg:
                encoding = f"cp{int(arg)}"
                try:
                    codecs.lookup(encoding)
                except LookupError:
                    encoding = "utf8"
            if ignorable or suppress:
                pass
            elif name in specialchars:
                emit(specialchars[name])
            elif name == "uc":
                if arg:
                    ucskip = max(int(arg), 0)
            elif name == "u":
                if arg is None:
                    curskip = ucskip
                else:
                    code = int(arg)
                    if code < 0:
                        code += 0x10000
                    if 0 <= code <= 0x10FFFF:
                        emit(chr(code))
                    curskip = ucskip
            elif name == "f":
                current_font = arg
            elif name == "colortbl":
                suppress = True
        elif hexpair:
            if curskip > 0:
                curskip -= 1
            elif not ignorable:
                hexes.append(int(hexpair, 16))
                if len(hexes) > 2 * budget.char_goal:
                    decode_hexes()
        elif run:
            if curskip > 0:
                skipped = min(curskip, len(run))
                curskip -= skipped
                run = run[skipped:]
            if run and in_fldinst and fields and instruction_room > 0:
                fields[-1][1].append(run[:instruction_room].decode("latin-1"))
                instruction_room -= min(len(run), instruction_room)
            if run and not ignorable and not suppress:
                emit(run.decode("latin-1"))
    if hexes:
        decode_hexes()
    return "".join(out)


def _doc(data: bytes, char_limit: int) -> Extracted:
    import olefile

    if not data.startswith(_OLE_MAGIC):
        raise ExtractError("file is not a Word .doc document")
    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
    except Exception as exc:
        raise ExtractError("could not read Word .doc document") from exc
    try:
        if not ole.exists("WordDocument"):
            raise ExtractError("Word .doc document has no WordDocument stream")
        word = ole.openstream("WordDocument").read()
        if len(word) < 0x1AA or struct.unpack_from("<H", word, 0)[0] != 0xA5EC:
            raise ExtractError("file is not a Word .doc document")
        flags = struct.unpack_from("<H", word, 0x0A)[0]
        preferred = "1Table" if flags & 0x0200 else "0Table"
        table = b""
        for name in (preferred, "0Table" if preferred == "1Table" else "1Table"):
            if ole.exists(name):
                table = ole.openstream(name).read()
                break
        if not table:
            raise ExtractError("Word .doc document has no table stream")
    finally:
        ole.close()
    text = _doc_text(word, table, char_limit)
    if not _mostly_text(text):
        raise ExtractError("could not extract readable text from Word .doc")
    return Extracted(text, len(text) > char_limit)


def _doc_text(word: bytes, table: bytes, char_limit: int) -> str:
    """Text from the piece table. Stops once `char_limit` is passed: pieces may overlap,
    so a small crafted file could otherwise expand to pieces x stream-size characters.
    Characters decoded and then dropped (control codes) count too, against `_TEXT_CAP`.
    """
    fc_clx, lcb_clx = struct.unpack_from("<II", word, 0x1A2)
    if lcb_clx <= 0 or fc_clx < 0 or fc_clx + lcb_clx > len(table):
        raise ExtractError("Word .doc piece table is missing")
    clx = table[fc_clx : fc_clx + lcb_clx]
    offset = 0
    while offset < len(clx) and clx[offset] == 0x01:
        if offset + 3 > len(clx):
            raise ExtractError("Word .doc piece table is truncated")
        grp_len = struct.unpack_from("<H", clx, offset + 1)[0]
        offset += 3 + grp_len
    if offset >= len(clx) or clx[offset] != 0x02:
        raise ExtractError("Word .doc piece table is missing")
    if offset + 5 > len(clx):
        raise ExtractError("Word .doc piece table is truncated")
    plc_len = struct.unpack_from("<I", clx, offset + 1)[0]
    plc = clx[offset + 5 : offset + 5 + plc_len]
    if len(plc) != plc_len or plc_len < 16 or (plc_len - 4) % 12 != 0:
        raise ExtractError("Word .doc piece table is truncated")
    pieces = (plc_len - 4) // 12
    if pieces > _PIECE_CAP:
        raise ExtractError("Word .doc document has too many text pieces")
    cps = struct.unpack_from(f"<{pieces + 1}I", plc, 0)
    chars: list[str] = []
    size = 0
    decoded = 0
    for index in range(pieces):
        if size > char_limit:
            break
        count = cps[index + 1] - cps[index]
        if count < 0 or count > len(word):
            raise ExtractError("Word .doc piece table is invalid")
        pcd_at = (pieces + 1) * 4 + index * 8
        fc = struct.unpack_from("<I", plc, pcd_at + 2)[0]
        compressed = bool(fc & 0x40000000)
        byte_at = (fc & 0x3FFFFFFF) // 2 if compressed else fc
        width = 1 if compressed else 2
        end = byte_at + count * width
        if byte_at < 0 or end > len(word):
            raise ExtractError("Word .doc text is outside the document stream")
        # Read the piece a window at a time so a long piece stops at the limit too.
        window = max(char_limit + 1 - size, 4096)
        at = byte_at
        while at < end and size <= char_limit:
            stop = min(end, at + window * width)
            decoded += (stop - at) // width
            if decoded > _TEXT_CAP + 2 * char_limit:
                raise ExtractError(
                    "Word .doc document is too complex to extract; use download_file"
                )
            blob = word[at:stop]
            piece = blob.decode("cp1252" if compressed else "utf-16le", errors="replace")
            cleaned = _clean_word_chars(piece)
            chars.append(cleaned)
            size += len(cleaned)
            at = stop
    return "".join(chars)


# Paragraph, line and page marks become newlines, a cell mark a tab; other control
# characters are dropped.
_WORD_CHARS: dict[int, str | None] = {code: None for code in range(32) if chr(code) not in "\n\t"}
_WORD_CHARS.update({ord("\r"): "\n", 0x0B: "\n", 0x0C: "\n", 0x07: "\t"})


def _clean_word_chars(text: str) -> str:
    return text.translate(_WORD_CHARS)


def _mostly_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    bad = sum(1 for char in stripped if ord(char) < 32 and char not in "\n\t")
    return bad * 20 <= len(stripped)
