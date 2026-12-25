"""Google Drive client behavior that the fake Drive does not exercise."""

import json
from pathlib import Path

import pytest
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError

from scoped_drive_mcp.drive_client import (
    DRIVE_RETRIES,
    DRIVE_TIMEOUT_SECONDS,
    DriveAccessError,
    DriveExportTooLargeError,
    DriveNotFoundError,
    GoogleDriveClient,
    drive_field_mask,
)


class _Resp:
    def __init__(self, status: int):
        self.status = status
        self.reason = "no"


def _http(status: int, body: bytes = b'{"error":{"message":"Insufficient Permission"}}'):
    return HttpError(_Resp(status), body)


class _Req:
    def __init__(self, outcome):
        self.outcome = outcome
        self.headers: dict[str, str] = {}

    def execute(self, num_retries=0):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class _Files:
    """Records each call's arguments (and its request, for headers) and answers with the
    next outcome: a value, or an exception to raise."""

    def __init__(self, calls: list[dict], outcomes: list):
        self.calls = calls
        self.outcomes = outcomes

    def _next(self, **kwargs) -> _Req:
        request = _Req(self.outcomes.pop(0))
        self.calls.append({**kwargs, "_request": request})
        return request

    get = list = export = get_media = _next


def _client(calls: list[dict], outcomes: list) -> GoogleDriveClient:
    client = GoogleDriveClient(credentials=object())

    class _Svc:
        def files(self):
            return _Files(calls, outcomes)

    client._local.service = _Svc()
    return client


def test_field_mask_asks_for_the_shortcut_target() -> None:
    assert drive_field_mask("id,shortcutDetails") == "id,shortcutDetails(targetId)"
    assert drive_field_mask("shortcutDetails(targetId)") == "shortcutDetails(targetId)"


@pytest.mark.parametrize("status", [403, 404])
def test_get_file_treats_a_hidden_file_as_missing(status: int) -> None:
    """drive.file hides a file this app has never opened, with 403 or 404."""
    calls: list[dict] = []
    client = _client(calls, [_http(status)])
    with pytest.raises(DriveNotFoundError):
        client.get_file("doc-from-docs", "id,name")
    assert calls[0]["fields"] == "id,name"
    with pytest.raises(HttpError):  # any other failure is not "missing"
        _client([], [_http(500)]).get_file("x", "id")


def test_list_files_retries_without_all_drives_for_drive_file() -> None:
    calls: list[dict] = []
    client = _client(calls, [_http(403), {"files": [{"id": "itinerary"}]}])
    listed = client.list_files("'root' in parents", "id,name,shortcutDetails", 10, order_by="name")
    assert listed["files"] == [{"id": "itinerary"}]
    assert calls[0]["corpora"] == "allDrives"
    assert "corpora" not in calls[1]
    assert calls[0]["includeItemsFromAllDrives"] is True
    assert calls[1]["fields"] == "nextPageToken, files(id,name,shortcutDetails(targetId))"
    assert calls[1]["orderBy"] == "name"


def test_list_files_raises_when_both_corpora_are_refused() -> None:
    client = _client([], [_http(403), _http(403)])
    with pytest.raises(DriveAccessError):
        client.list_files("trashed=false", "id", 10)
    # Other errors are not a refusal and are not retried.
    calls: list[dict] = []
    with pytest.raises(HttpError):
        _client(calls, [_http(500)]).list_files("trashed=false", "id", 10)
    assert len(calls) == 1


def test_list_files_stops_asking_for_all_drives_once_it_was_refused() -> None:
    """A drive.file sign-in is refused every time, so only the first list pays for it."""
    calls: list[dict] = []
    client = _client(calls, [_http(403), {"files": []}, {"files": [{"id": "later"}]}])
    client.list_files("trashed=false", "id", 10)
    assert client.list_files("trashed=false", "id", 10)["files"] == [{"id": "later"}]
    assert len(calls) == 3
    assert calls[0]["corpora"] == "allDrives" and "corpora" not in calls[2]


def test_a_refused_query_does_not_count_as_all_drives_refused() -> None:
    """Both attempts failing says nothing about allDrives, so the next list asks again."""
    calls: list[dict] = []
    client = _client(calls, [_http(400), _http(400), {"files": [{"id": "ok"}]}])
    with pytest.raises(DriveAccessError):
        client.list_files("not a query", "id", 10)
    assert client.list_files("trashed=false", "id", 10)["files"] == [{"id": "ok"}]
    assert calls[2]["corpora"] == "allDrives"


class _Batch:
    """Stands in for googleapiclient's BatchHttpRequest: runs each added request when
    executed and hands its answer or error to the callback, under the request's id."""

    def __init__(self, callback, sizes: list[int]):
        self.callback = callback
        self.sizes = sizes
        self.added: list[tuple[str, _Req]] = []

    def add(self, request, request_id):
        self.added.append((request_id, request))

    def execute(self):
        self.sizes.append(len(self.added))
        for request_id, request in self.added:
            try:
                answer = request.execute()
            except HttpError as exc:
                self.callback(request_id, None, exc)
            else:
                self.callback(request_id, answer, None)


def _batch_client(calls: list[dict], outcomes: list, sizes: list[int]) -> GoogleDriveClient:
    client = GoogleDriveClient(credentials=object())

    class _Svc:
        def files(self):
            return _Files(calls, outcomes)

        def new_batch_http_request(self, callback):
            return _Batch(callback, sizes)

    client._local.service = _Svc()
    return client


def test_get_files_asks_for_many_ids_in_one_request() -> None:
    uri = "https://www.googleapis.com/drive/v3/files/broken?fields=id"
    broken = HttpError(_Resp(500), b'{"error":{"message":"Backend Error"}}', uri=uri)
    calls: list[dict] = []
    sizes: list[int] = []
    outcomes = [{"id": "seen"}, _http(404), _http(403), broken]
    client = _batch_client(calls, outcomes, sizes)
    found = client.get_files(["seen", "gone", "hidden", "broken", "seen"], "id,shortcutDetails")
    assert sizes == [4]  # one batch, and the repeated id is asked for once
    assert [c["fileId"] for c in calls] == ["seen", "gone", "hidden", "broken"]
    assert all(c["fields"] == "id,shortcutDetails(targetId)" for c in calls)
    assert all(c["supportsAllDrives"] is True for c in calls)
    assert found["seen"] == {"id": "seen"}
    # As get_file: a file drive.file hides (403 or 404) is missing, not an error.
    assert found["gone"] is None and found["hidden"] is None
    # Any other failure is that id's answer, without the request URL in its text.
    assert found["broken"] is broken and "googleapis.com" not in str(found["broken"])
    assert client.get_files([], "id") == {}


def test_get_files_reports_a_throttled_lookup_as_an_error_not_as_missing() -> None:
    """Google throttles parts of a large batch and the batch is not retried. A rate-limit
    403 or a 429 must not read as "not visible", or allowing a picked file fails with
    "not found" for a file that is there."""
    user_limit = _http(
        403,
        b'{"error":{"code":403,"errors":[{"reason":"userRateLimitExceeded"}],'
        b'"message":"User rate limit exceeded."}}',
    )
    rate_limit = _http(
        403,
        b'{"error":{"code":403,"message":"Rate limit exceeded",'
        b'"details":[{"reason":"RATE_LIMIT_EXCEEDED"}]}}',
    )
    too_many = _http(429, b'{"error":{"message":"Too Many Requests"}}')
    hidden = _http(
        403,
        b'{"error":{"code":403,"errors":[{"reason":"insufficientFilePermissions"}]}}',
    )
    client = _batch_client([], [user_limit, rate_limit, too_many, hidden, _http(403, b"")], [])
    found = client.get_files(["a", "b", "c", "d", "e"], "id")
    assert found["a"] is user_limit
    assert found["b"] is rate_limit
    assert found["c"] is too_many
    # Any other 403 is still drive.file hiding the item.
    assert found["d"] is None and found["e"] is None


def test_get_files_splits_past_googles_batch_limit() -> None:
    ids = [f"file-{n}" for n in range(230)]
    sizes: list[int] = []
    client = _batch_client([], [{"id": fid} for fid in ids], sizes)
    found = client.get_files(ids, "id")
    assert sizes == [100, 100, 30]
    assert found == {fid: {"id": fid} for fid in ids}


def test_download_asks_for_only_the_bytes_it_keeps() -> None:
    calls: list[dict] = []
    client = _client(calls, [b"abcdefgh", _http(416)])
    # A server that ignores the Range header is still cut to the limit.
    assert client.download("big", 4) == b"abcd"
    assert calls[0]["_request"].headers["Range"] == "bytes=0-3"
    assert calls[0]["fileId"] == "big"
    # 416 is what Drive returns for an empty file.
    assert client.download("empty", 4) == b""


def test_export_over_drives_limit_is_its_own_error() -> None:
    too_large = _http(403, b'{"error":{"errors":[{"reason":"exportSizeLimitExceeded"}]}}')
    client = _client([], [too_large, _http(403), b"text"])
    with pytest.raises(DriveExportTooLargeError):
        client.export("huge", "text/plain")
    with pytest.raises(HttpError):  # a plain 403 is not "too large"
        client.export("hidden", "text/plain")
    assert client.export("doc", "text/plain") == b"text"


def test_a_drive_error_does_not_carry_the_search_text_into_logs() -> None:
    """HttpError prints its request URL, and a list request's URL holds `q=` with what the
    assistant searched for. docs/security.md says search text is never logged."""
    uri = "https://www.googleapis.com/drive/v3/files?q=fullText+contains+%27payroll+2026%27"
    error = HttpError(_Resp(500), b'{"error":{"message":"Backend Error"}}', uri=uri)
    assert "payroll" in str(error)
    with pytest.raises(HttpError) as raised:
        _client([], [error]).list_files("fullText contains 'payroll 2026'", "id", 10)
    text = str(raised.value) + repr(raised.value)
    assert "payroll" not in text and "googleapis.com" not in text
    assert "500" in text and "Backend Error" in text


def test_a_stalled_google_cannot_outlast_the_function() -> None:
    """Every try of one Drive request, and the waits between them, end before the platform
    stops the function, so the person gets an answer they can act on."""
    vercel = json.loads((Path(__file__).parent.parent / "vercel.json").read_text())
    limit = max(f["maxDuration"] for f in vercel["functions"].values())
    service = GoogleDriveClient(Credentials(token="t"))._service()
    timeout = service._http.http.timeout
    assert timeout == DRIVE_TIMEOUT_SECONDS
    tries = DRIVE_RETRIES + 1
    waits = sum(2**n for n in range(1, tries))
    assert timeout * tries + waits < limit
