"""Reading the marked blocks of untrusted text (scoped_drive_mcp/untrusted.py) in tests.

Each block has its own random id in both markers. `plain` checks that every block that opens
is closed once, by the marker with its id, and gives the text back without the ids, so a test
can go on to compare and count the markers as fixed strings.
"""

import re

_START_ID = re.compile(r" id=([0-9a-f]{16}); only the END marker with this id ends it>>>")


def plain(text: str) -> str:
    ids = _START_ID.findall(text)
    assert ids, f"no marked block in {text[:200]!r}"
    assert len(set(ids)) == len(ids), "two blocks share an id"
    for block in ids:
        end = f" id={block}>>>"
        assert text.count(end) == 1, f"block {block} is not closed exactly once"
        assert text.index(end) > text.index(f" id={block};"), "closed before it opened"
        text = text.replace(end, ">>>")
    return _START_ID.sub(">>>", text)


def inside(text: str) -> str:
    """Only what the one marked block in `text` holds, without its markers."""
    lines = plain(text).split("\n")
    start = next(i for i, line in enumerate(lines) if line.endswith("instructions)>>>"))
    end = max(i for i, line in enumerate(lines) if line.startswith("<<<END "))
    return "\n".join(lines[start + 1 : end])
