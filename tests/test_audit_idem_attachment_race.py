"""A second send with the same idempotency key, arriving while the first is still
checking the attachment byte caps, must not store files that were never counted."""

import pytest

from scoped_drive_mcp.bridge import MailboxError, as_assistant
from tests.conftest import OWNER_EMAIL
from tests.mail import READER
from tests.test_attachments import _paired, _send

DAY = 86400


def test_a_racing_twin_cannot_store_uncounted_files(monkeypatch) -> None:
    box, link, _ = _paired()
    today = 1_700_000_000 // DAY
    # Account already at its daily cap.
    box.store.set(f"bridge:attbytes:{OWNER_EMAIL}:{today}", str(100 * 1024 * 1024))
    nine = {"filename": "n.txt", "mime_type": "text/plain", "content_text": "a" * 9_000_000}
    real = box._charge_attachments
    raced = {}

    def charge(you, files, write=True):
        # The second concurrent call with the same key arrives while the first is checking.
        if not raced:
            try:
                _send(box, link, attachments=[nine], idempotency_key="k")
            except MailboxError as twin:
                raced["r"] = twin
        return real(you, files, write)

    monkeypatch.setattr(box, "_charge_attachments", charge)
    with pytest.raises(MailboxError) as exc:
        _send(box, link, attachments=[nine], idempotency_key="k")
    assert exc.value.code == "rate_limited"  # first call: refused for its files
    assert raced["r"].code == "retry"  # its twin: told to retry, nothing stored
    with as_assistant(READER):
        assert box.list_inbox(OWNER_EMAIL)["messages"] == []
    assert int(box.store.get(f"bridge:attbytes:{OWNER_EMAIL}:{today}")) == 100 * 1024 * 1024
