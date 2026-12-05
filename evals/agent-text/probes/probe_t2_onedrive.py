"""Hidden probe for task T2 on OneDrive: the same next_offset contract."""

import pytest

from tests.test_onedrive import (  # noqa: F401  (fixtures)
    ESSAY,
    allowed,
    app,
    c,
    drive,
    ms_oauth,
    result,
)


@pytest.fixture
def p2_settings(p2_settings):
    p2_settings.max_bytes = 64 * 1024
    return p2_settings


def test_p5_onedrive_follow_next_offset_never_refused(allowed, drive, p2_settings) -> None:  # noqa: F811
    text = "".join(f"r{n:05d}\n" for n in range(p2_settings.max_chars * 10 // 7 + 800))
    drive.content[ESSAY] = text.encode()
    offset = 0
    for _ in range(200):
        out = result(allowed, "onedrive_read_file", file_id=ESSAY, offset=offset)
        assert out["isError"] is False, out["structuredContent"]
        page = out["structuredContent"]
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
    else:
        raise AssertionError("read never ended")
