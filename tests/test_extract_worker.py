"""The extraction child process, without wall-clock bounds.

tests/test_extract.py runs the real child against hostile files and asserts how quickly each is
refused, so all of it is `wall_clock` and runs serially, untraced. Two things are left for here:

- The child's side (`main`, `_serve`, `_set_limits`) only ever ran inside that child, started
  with `-I` and an empty environment, where nothing can trace it. Here it runs in-process, with
  stdin, stdout and the `resource` module replaced (lowering the real limits would limit the
  test runner).
- The parent's handling of a child it must not trust: what it does with each kind of reply,
  exit and overrun. These use small stand-in children and assert outcomes, never durations.
"""

import io
import json
import logging
import subprocess
import sys
import threading
import time
import types
import warnings
from collections.abc import Iterator

import pytest

from scoped_drive_mcp import extract_worker as worker
from scoped_drive_mcp.extract import Extracted, ExtractError
from tests.office_files import minimal_docx, minimal_pdf, minimal_xlsx

# ---- the child's side, in-process ----


class FakeResource:
    """The `resource` module, recording instead of limiting."""

    RLIM_INFINITY = -1
    RLIMIT_AS, RLIMIT_DATA, RLIMIT_CPU, RLIMIT_FSIZE, RLIMIT_CORE, RLIMIT_NOFILE = range(6)

    def __init__(self, hard: dict[int, int] | None = None, refuse: tuple[int, ...] = ()) -> None:
        self.hard = hard or {}
        self.refuse = refuse
        self.set: dict[int, tuple[int, int]] = {}

    def getrlimit(self, limit: int) -> tuple[int, int]:
        hard = self.hard.get(limit, self.RLIM_INFINITY)
        return hard, hard

    def setrlimit(self, limit: int, value: tuple[int, int]) -> None:
        if limit in self.refuse:
            raise ValueError("not allowed to raise maximum limit")
        self.set[limit] = value


def _limits(monkeypatch: pytest.MonkeyPatch, fake: object) -> None:
    monkeypatch.setitem(sys.modules, "resource", fake)


def test_the_child_limits_memory_cpu_files_and_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeResource()
    _limits(monkeypatch, fake)
    worker._set_limits(300 * 1024 * 1024, 7)
    assert fake.set == {
        fake.RLIMIT_AS: (300 * 1024 * 1024, 300 * 1024 * 1024),
        fake.RLIMIT_CPU: (7, 8),  # SIGXCPU at 7 s, SIGKILL a second later
        fake.RLIMIT_FSIZE: (0, 0),  # it can create no file
        fake.RLIMIT_CORE: (0, 0),
        fake.RLIMIT_NOFILE: (worker._CHILD_FILES, worker._CHILD_FILES),
    }
    # The data segment is only the fallback: with the address space limited it stays as it was.
    assert fake.RLIMIT_DATA not in fake.set


@pytest.mark.parametrize("how", ["missing", "refused"])
def test_memory_falls_back_to_the_data_segment(monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """macOS does not enforce RLIMIT_AS; some systems do not define it."""
    fake = FakeResource(refuse=(FakeResource.RLIMIT_AS,) if how == "refused" else ())
    if how == "missing":
        fake.RLIMIT_AS = None  # type: ignore[assignment]
    _limits(monkeypatch, fake)
    worker._set_limits(64 * 1024 * 1024, 3)
    assert fake.set[fake.RLIMIT_DATA] == (64 * 1024 * 1024, 64 * 1024 * 1024)
    assert fake.set[fake.RLIMIT_CPU] == (3, 4)  # one refused limit does not stop the others


def test_a_limit_is_only_ever_lowered() -> None:
    """Raising a hard limit needs privileges and fails; a host that already allows less than
    we ask for (a 256 MB container, 32 open files) keeps its own, lower, number."""
    fake = FakeResource(hard={FakeResource.RLIMIT_AS: 100, FakeResource.RLIMIT_CPU: 5})
    assert worker._lower(fake, "RLIMIT_AS", 500, 500) is True
    assert fake.set[fake.RLIMIT_AS] == (100, 100)
    assert worker._lower(fake, "RLIMIT_CPU", 7, 8) is True
    assert fake.set[fake.RLIMIT_CPU] == (5, 5)
    assert worker._lower(fake, "RLIMIT_NOFILE", 64, 64) is True
    assert fake.set[fake.RLIMIT_NOFILE] == (64, 64)


def test_a_limit_the_system_lacks_or_refuses_is_reported_not_raised() -> None:
    fake = FakeResource(refuse=(FakeResource.RLIMIT_CORE,))
    assert worker._lower(fake, "RLIMIT_NO_SUCH_THING", 1, 1) is False
    assert worker._lower(fake, "RLIMIT_CORE", 0, 0) is False

    class Broken(FakeResource):
        def getrlimit(self, limit: int) -> tuple[int, int]:
            raise OSError("no such limit here")

    assert worker._lower(Broken(), "RLIMIT_CPU", 1, 2) is False


def test_without_a_resource_module_the_child_still_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "resource", None)  # Windows: `import resource` fails
    worker._set_limits(1, 1)  # nothing to assert but that it returns


@pytest.fixture
def child(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.SimpleNamespace]:
    """Run `main()` here as the child would: argv, stdin and stdout are the child's, and the
    limits it asks for are recorded. Undoes what main() switches off for good in a real child."""
    fake = FakeResource()
    _limits(monkeypatch, fake)
    out = io.BytesIO()

    def run(request: object, data: bytes = b"", *, memory_mb: int = 128, cpu: int = 3) -> dict:
        header = request if isinstance(request, bytes) else json.dumps(request).encode()
        monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(header + data)))
        monkeypatch.setattr(sys, "argv", ["-c", "[]", str(memory_mb), str(cpu)])
        monkeypatch.setattr(sys, "stdout", types.SimpleNamespace(buffer=out))
        out.seek(0)
        out.truncate()
        try:
            worker.main()
        finally:
            monkeypatch.undo()
            _limits(monkeypatch, fake)
        raw = out.getvalue()
        assert raw.isascii()  # one JSON object, pure ASCII, whatever the file held
        reply = json.loads(raw)
        assert isinstance(reply, dict)
        return reply

    with warnings.catch_warnings():
        try:
            yield types.SimpleNamespace(run=run, limits=fake)
        finally:
            logging.disable(logging.NOTSET)


def _request(kind: str = "pdf", mode: str = "text", char_limit: int = 1000) -> bytes:
    return json.dumps({"mode": mode, "kind": kind, "char_limit": char_limit}).encode() + b"\n"


def test_the_child_sets_its_limits_from_argv_then_replies(child: types.SimpleNamespace) -> None:
    reply = child.run(_request(), minimal_pdf("Quarterly numbers"), memory_mb=200, cpu=9)
    assert reply == {"text": "Quarterly numbers", "truncated": False}
    assert child.limits.set[FakeResource.RLIMIT_AS] == (200 * 1024 * 1024,) * 2
    assert child.limits.set[FakeResource.RLIMIT_CPU] == (9, 10)
    assert child.limits.set[FakeResource.RLIMIT_FSIZE] == (0, 0)


def test_the_child_cuts_text_at_the_limit_and_says_so(child: types.SimpleNamespace) -> None:
    reply = child.run(_request("docx", char_limit=5), minimal_docx("abcdefghij", "more text"))
    assert reply["truncated"] is True
    assert reply["text"].startswith("abcde") and len(reply["text"]) <= 6


def test_the_child_reads_xlsx_tabs(child: types.SimpleNamespace) -> None:
    data = minimal_xlsx([["a", 1]], "First", [("Second", [["b", 2]])])
    reply = child.run(_request("xlsx", mode="tabs"), data)
    assert reply["truncated"] is False
    assert [title for title, _ in reply["tabs"]] == ["First", "Second"]
    assert "a" in reply["tabs"][0][1] and "b" in reply["tabs"][1][1]


def test_bytes_after_the_first_newline_are_the_file_not_the_request(
    child: types.SimpleNamespace,
) -> None:
    """The file is untrusted and follows the header: a newline and JSON inside it must not be
    read as a second request."""
    data = b'{"mode": "tabs", "kind": "xlsx", "char_limit": 1}\n' + minimal_pdf("x")
    reply = child.run(_request("rtf"), data)
    assert "tabs" not in reply
    assert "error" in reply or isinstance(reply.get("text"), str)


@pytest.mark.parametrize(
    ("kind", "data", "said"),
    [
        ("docx", b"PK\x03\x04 broken", "not a valid Office package"),
        ("pdf", b"%PDF-1.4 not really", None),
        ("pdf", b"", None),
        ("xlsx", b"\x00" * 64, None),
        ("no-such-kind", b"anything", None),
    ],
)
def test_a_file_it_cannot_read_gets_a_reply_safe_to_show(
    child: types.SimpleNamespace, kind: str, data: bytes, said: str | None
) -> None:
    reply = child.run(_request(kind), data)
    assert set(reply) == {"error"}
    error = reply["error"]
    # What the parent will accept and show: short, printable, none of the file's bytes.
    assert isinstance(error, str) and error.isprintable() and len(error) <= 300
    if said:
        assert said in error


@pytest.mark.parametrize(
    "header",
    [
        b"not json\n",
        b"\n",
        b"[1, 2]\n",
        b'{"mode": "text"}\n',  # no char_limit
        b'{"mode": "text", "kind": "pdf", "char_limit": "many"}\n',
        b'{"kind": "pdf", "char_limit": 10}\n',  # no mode
        b"\xff\xfe\n",
    ],
)
def test_a_request_it_cannot_understand_is_a_plain_failure(
    child: types.SimpleNamespace, header: bytes
) -> None:
    assert child.run(header, minimal_pdf("x")) == {"error": worker._FAILED}


def test_running_out_of_memory_in_the_child_is_reported_as_too_big(
    child: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def too_much(request: dict, data: bytes) -> dict:
        raise MemoryError

    monkeypatch.setattr(worker, "_serve", too_much)
    assert child.run(_request(), minimal_pdf("x")) == {"error": worker._TOO_BIG}


def test_a_parser_crash_in_the_child_names_nothing_from_the_file(
    child: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(request: dict, data: bytes) -> dict:
        raise KeyError("/Secret-Object-Name from the document")

    monkeypatch.setattr(worker, "_serve", crash)
    assert child.run(_request(), minimal_pdf("x")) == {"error": worker._FAILED}


def test_the_child_logs_and_warns_nothing(child: types.SimpleNamespace) -> None:
    """Library warnings quote names from the file, and the child's stderr ends up in the log."""
    child.run(_request(), minimal_pdf("x"))
    assert logging.root.manager.disable >= logging.CRITICAL
    assert warnings.filters[0][0] == "ignore"


def test_text_the_reply_cannot_carry_as_is_is_escaped(child: types.SimpleNamespace) -> None:
    reply = child.run(_request("docx"), minimal_docx("naïve café ☕ \U0001f600"))
    assert reply["text"].startswith("naïve café ☕ \U0001f600")


# ---- the parent's side: a reply it must not trust ----


@pytest.fixture(autouse=True)
def _no_slots_left_behind() -> Iterator[None]:
    yield
    assert worker._running == 0 and worker._running_for == set()


def _replies(monkeypatch: pytest.MonkeyPatch, out: bytes) -> list[tuple[bytes, int]]:
    """Make every child 'reply' `out`; returns what was sent to it and its reply cap."""
    sent: list[tuple[bytes, int]] = []

    def spawn(payload: bytes, memory_mb: int, timeout: float, reply_cap: int) -> bytes:
        sent.append((payload, reply_cap))
        return out

    monkeypatch.setattr(worker, "_spawn", spawn)
    monkeypatch.setattr(worker, "_warm_bytecode", lambda: None)
    return sent


def test_the_request_is_one_json_line_then_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _replies(monkeypatch, b'{"text": "hello", "truncated": false}')
    data = b"line one\nline two\n\x00\xff"
    assert worker.extract_isolated(data, "pdf", char_limit=50) == Extracted("hello", False)
    [(payload, reply_cap)] = sent
    header, _, rest = payload.partition(b"\n")
    assert json.loads(header) == {"mode": "text", "kind": "pdf", "char_limit": 50}
    assert rest == data
    # A reply is at most the text, escaped, plus a fixed allowance: never the size of the file.
    assert reply_cap == 12 * 51 + worker._REPLY_OVERHEAD


def test_a_reply_longer_than_asked_for_is_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child taken over by a parser bug could send megabytes; the caller asked for ten."""
    _replies(monkeypatch, json.dumps({"text": "x" * 5000, "truncated": False}).encode())
    assert len(worker.extract_isolated(b"x", "pdf", char_limit=10).text) == 11


@pytest.mark.parametrize(
    "out",
    [
        b"",
        b"not json",
        b"\xff\xfe",
        b"[1, 2]",
        b'"text"',
        b"null",
        b"{}",
        b'{"text": "x"}',  # no `truncated`
        b'{"text": "x", "truncated": "no"}',
        b'{"text": "x", "truncated": 0}',
        b'{"text": 5, "truncated": false}',
        b'{"text": ["x"], "truncated": false}',
        b'{"text": null, "truncated": false}',
        b'{"tabs": [["a", "b"]], "truncated": false}',  # the answer to another question
    ],
)
def test_a_garbled_text_reply_is_a_plain_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, out: bytes
) -> None:
    _replies(monkeypatch, out)
    with caplog.at_level(logging.WARNING, logger=worker.__name__), pytest.raises(ExtractError) as e:
        worker.extract_isolated(b"x", "pdf", char_limit=10)
    assert str(e.value) == worker._FAILED
    assert "bad reply" in caplog.text
    # Nothing the child sent is quoted in the log line.
    assert out.decode("utf-8", "replace") not in caplog.text or not out


@pytest.mark.parametrize(
    "error",
    [
        5,
        ["a list"],
        {"nested": "object"},
        True,
        "x" * 301,
        "line one\nline two",
        "bell \x07",
        "escape \x1b[31mred",
    ],
)
def test_an_error_the_child_did_not_write_itself_is_not_shown(
    monkeypatch: pytest.MonkeyPatch, error: object
) -> None:
    """The message goes to the assistant as it is, so only a short printable line may pass."""
    _replies(monkeypatch, json.dumps({"error": error}).encode())
    with pytest.raises(ExtractError) as raised:
        worker.extract_isolated(b"x", "pdf", char_limit=10)
    assert str(raised.value) == worker._FAILED


def test_an_error_in_the_expected_shape_is_passed_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _replies(monkeypatch, b'{"error": "not a valid Office package", "text": "ignored"}')
    with pytest.raises(ExtractError, match="^not a valid Office package$"):
        worker.extract_isolated(b"x", "docx", char_limit=10)
    with pytest.raises(ExtractError, match="^not a valid Office package$"):
        worker.xlsx_tabs_isolated(b"x", char_limit=10)


def test_tabs_come_back_as_pairs_with_surrogates_cleaned(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _replies(
        monkeypatch,
        json.dumps(
            {"tabs": [["Sheet\ud800", "a,b"], ["Two", "c\udfff"]], "truncated": True}
        ).encode(),
    )
    tabs, truncated = worker.xlsx_tabs_isolated(b"PK", char_limit=20)
    assert tabs == [("Sheet�", "a,b"), ("Two", "c�")] and truncated is True
    header = json.loads(sent[0][0].partition(b"\n")[0])
    assert header == {"mode": "tabs", "kind": "xlsx", "char_limit": 20}


@pytest.mark.parametrize(
    "reply",
    [
        {"tabs": "Sheet1", "truncated": False},
        {"tabs": None, "truncated": False},
        {"tabs": [], "truncated": None},
        {"tabs": [["only a title"]], "truncated": False},
        {"tabs": [["a", "b", "c"]], "truncated": False},
        {"tabs": [[1, "text"]], "truncated": False},
        {"tabs": [["title", None]], "truncated": False},
        {"tabs": ["ab"], "truncated": False},  # a two-character string is not a pair
        {"tabs": [{"title": "a", "text": "b"}], "truncated": False},
        {"tabs": [["good", "tab"], ["bad"]], "truncated": False},
        {"text": "x", "truncated": False},
    ],
)
def test_a_garbled_tabs_reply_is_a_plain_failure(
    monkeypatch: pytest.MonkeyPatch, reply: dict
) -> None:
    _replies(monkeypatch, json.dumps(reply).encode())
    with pytest.raises(ExtractError) as raised:
        worker.xlsx_tabs_isolated(b"x", char_limit=10)
    assert str(raised.value) == worker._FAILED


def test_the_slot_is_given_back_when_the_child_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def spawn(*args: object) -> bytes:
        assert worker._running == 1 and worker._running_for == {"user:a"}
        raise ExtractError(worker._TOO_SLOW)

    monkeypatch.setattr(worker, "_spawn", spawn)
    monkeypatch.setattr(worker, "_warm_bytecode", lambda: None)
    for _ in range(worker.MAX_CHILDREN + 1):  # would run out of slots if one leaked
        with pytest.raises(ExtractError, match="took too long"):
            worker.extract_isolated(b"x", "pdf", char_limit=10, caller="user:a")


# ---- slots (no child processes, no waiting) ----


def test_a_caller_holds_one_slot_and_the_server_a_fixed_number() -> None:
    assert worker.MAX_CHILDREN == 2
    worker._acquire("user:a", 0)
    try:
        with pytest.raises(worker.ExtractBusy) as own:
            worker._acquire("user:a", 0)
        assert str(own.value) == worker._OWN_BUSY
        worker._acquire("user:b", 0)
        try:
            with pytest.raises(worker.ExtractBusy) as full:
                worker._acquire("user:c", 0)
            assert str(full.value) == worker._BUSY
            # Told about their own file even when the server is full as well.
            with pytest.raises(worker.ExtractBusy) as both:
                worker._acquire("user:a", 0)
            assert str(both.value) == worker._OWN_BUSY
        finally:
            worker._release("user:b")
        worker._acquire("user:c", 0)
        worker._release("user:c")
    finally:
        worker._release("user:a")


def test_busy_is_an_extract_error_so_read_file_reports_it() -> None:
    assert issubclass(worker.ExtractBusy, ExtractError)


def test_calls_outside_a_request_share_only_the_server_limit() -> None:
    """With no caller (a script, a test) there is no per-caller rule, only the total."""
    worker._acquire(None, 0)
    worker._acquire(None, 0)
    try:
        with pytest.raises(worker.ExtractBusy, match="busy reading other files"):
            worker._acquire(None, 0)
    finally:
        worker._release(None)
        worker._release(None)


def test_a_waiting_read_gets_the_slot_when_it_is_released() -> None:
    worker._acquire("user:a", 0)
    got = threading.Event()

    def second() -> None:
        worker._acquire("user:a", 30)
        got.set()

    thread = threading.Thread(target=second)
    thread.start()
    try:
        assert not got.wait(0.05)  # still held by the first
    finally:
        worker._release("user:a")
    assert got.wait(30)
    thread.join()
    worker._release("user:a")


def test_the_caller_comes_from_the_request_when_not_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scoped_drive_mcp.auth import current_actor, current_guest

    seen: list[set[str]] = []

    def spawn(*args: object) -> bytes:
        seen.append(set(worker._running_for))
        return b'{"text": "", "truncated": false}'

    monkeypatch.setattr(worker, "_spawn", spawn)
    monkeypatch.setattr(worker, "_warm_bytecode", lambda: None)
    actor = current_actor.set("owner@example.com")
    try:
        worker.extract_isolated(b"x", "pdf", char_limit=1)
        # Someone reading another person's shared files is limited as themselves, not as the
        # owner whose files they read.
        guest = current_guest.set("guest@example.com")
        try:
            worker.extract_isolated(b"x", "pdf", char_limit=1)
        finally:
            current_guest.reset(guest)
    finally:
        current_actor.reset(actor)
    worker.extract_isolated(b"x", "pdf", char_limit=1)
    assert seen == [{"user:owner@example.com"}, {"user:guest@example.com"}, set()]


# ---- the parent's side: a child process that misbehaves ----


def _child(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    monkeypatch.setattr(
        worker, "_child_command", lambda memory_mb: [sys.executable, "-I", "-c", code]
    )


_READ = "import sys; data = sys.stdin.buffer.read(); "


def _spawn(payload: bytes = b"x", *, timeout: float = 60.0, reply_cap: int = 4096) -> bytes:
    return worker._spawn(payload, 128, timeout, reply_cap)


def test_a_large_file_goes_in_and_the_reply_comes_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """More than a pipe holds, both ways: stdin and stdout are pumped together."""
    _child(monkeypatch, _READ + "sys.stdout.write(str(len(data)) + ':' + 'r' * 300000)")
    payload = bytes(range(256)) * 8192  # 2 MiB
    out = _spawn(payload, reply_cap=400_000)
    assert out == f"{len(payload)}:".encode() + b"r" * 300_000


def test_a_child_that_never_answers_is_killed_at_the_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _child(monkeypatch, "import time; time.sleep(600)")
    with pytest.raises(ExtractError) as raised:
        _spawn(timeout=0.3)
    assert str(raised.value) == worker._TOO_SLOW


def test_a_child_that_closes_its_pipes_and_lingers_is_still_timed_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing stdout early must not turn into 'done' with the process left running."""
    code = (
        "import os, time; os.close(0); os.write(1, b'{}'); os.close(1); os.close(2); "
        "time.sleep(600)"
    )
    _child(monkeypatch, code)
    with pytest.raises(ExtractError) as raised:
        _spawn(timeout=0.5)
    assert str(raised.value) == worker._TOO_SLOW


def test_no_timeout_left_means_no_reply_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _child(monkeypatch, _READ + "print('{}')")
    for timeout in (0.0, -5.0):
        with pytest.raises(ExtractError) as raised:
            _spawn(timeout=timeout)
        assert str(raised.value) == worker._TOO_SLOW


def test_a_child_that_writes_past_the_cap_is_stopped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _child(monkeypatch, "import sys\nwhile True: sys.stdout.write('x' * 65536)")
    with caplog.at_level(logging.WARNING, logger=worker.__name__), pytest.raises(ExtractError) as e:
        _spawn(reply_cap=100_000)
    assert str(e.value) == worker._FAILED
    assert "wrote more than 100000 bytes" in caplog.text


def test_a_reply_of_exactly_the_cap_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _child(monkeypatch, _READ + "sys.stdout.write('x' * 5000)")
    assert _spawn(reply_cap=5000) == b"x" * 5000
    with pytest.raises(ExtractError):
        _spawn(reply_cap=4999)


def test_a_child_that_stops_reading_its_input_does_not_hang_the_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It exits without reading 4 MiB of stdin: the write fails, and that is a failed child,
    not an error of the parent's."""
    _child(monkeypatch, "import sys; sys.exit(0)")
    with pytest.raises(ExtractError) as raised:
        _spawn(b"x" * (4 * 1024 * 1024))
    assert str(raised.value) == worker._BROKEN


@pytest.mark.parametrize(
    ("code", "message"),
    [
        # Signs of running out of memory on stderr: the file's doing.
        (_READ + "sys.stderr.write('MemoryError'); sys.exit(1)", worker._TOO_BIG),
        (_READ + "sys.stderr.write('mmap: Cannot allocate memory'); sys.exit(1)", worker._TOO_BIG),
        (_READ + "sys.stderr.write('Fatal: out of memory'); sys.exit(120)", worker._TOO_BIG),
        # Killed by a signal: the CPU limit (SIGXCPU, SIGKILL) or a crash in a C parser.
        ("import os, signal; os.kill(os.getpid(), signal.SIGXCPU)", worker._TOO_BIG),
        ("import os, signal; os.kill(os.getpid(), signal.SIGSEGV)", worker._TOO_BIG),
        # A reply but a failing exit status: not trusted.
        (_READ + 'print(\'{"text": "x", "truncated": false}\'); sys.exit(1)', worker._BROKEN),
        # A clean exit with nothing said.
        (_READ, worker._BROKEN),
        (
            _READ + "sys.stderr.write('ImportError: No module named pypdf'); sys.exit(1)",
            worker._BROKEN,
        ),
    ],
)
def test_how_the_child_ended_decides_what_the_reader_is_told(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
    message: str,
) -> None:
    _child(monkeypatch, code)
    with caplog.at_level(logging.INFO, logger=worker.__name__), pytest.raises(ExtractError) as e:
        _spawn()
    assert str(e.value) == message
    # A broken deployment is an error in the log; a hard file is not.
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert bool(errors) is (message == worker._BROKEN)


def test_only_the_end_of_a_long_stderr_is_kept_for_the_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A child can write any amount to stderr; the parent keeps a fixed tail, and logs less."""
    code = _READ + "sys.stderr.write('A' * 3_000_000 + 'the-end'); sys.exit(2)"
    _child(monkeypatch, code)
    with caplog.at_level(logging.ERROR, logger=worker.__name__), pytest.raises(ExtractError):
        _spawn()
    [record] = caplog.records
    logged = record.getMessage()
    assert logged.endswith("the-end") and len(logged) < 700


def test_an_out_of_memory_sign_is_found_in_the_tail_that_was_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = _READ + "sys.stderr.write('A' * 500_000 + '\\nMemoryError\\n'); sys.exit(1)"
    _child(monkeypatch, code)
    with pytest.raises(ExtractError) as raised:
        _spawn()
    assert str(raised.value) == worker._TOO_BIG


def test_without_an_interpreter_to_run_extraction_fails_plainly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    """An embedded Python has no sys.executable: no child, and no attempt to compile for one."""
    monkeypatch.setattr(sys, "executable", "")
    ran: list[object] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: ran.append(a))
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: ran.append(a))
    worker._compile_into(str(tmp_path))
    with pytest.raises(ExtractError) as raised:
        _spawn()
    assert str(raised.value) == worker._FAILED
    assert ran == []


def test_a_host_that_forbids_processes_is_logged_with_the_way_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise PermissionError("fork: operation not permitted")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with caplog.at_level(logging.WARNING, logger=worker.__name__), pytest.raises(ExtractError) as e:
        _spawn()
    assert str(e.value) == worker._FAILED
    assert "EXTRACT_ISOLATION=0" in caplog.text


def test_a_bytecode_cache_that_cannot_be_made_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A read-only temporary directory: children compile from source, as without the cache."""
    monkeypatch.setattr(worker, "_warm_started", False)
    monkeypatch.setattr(worker, "_bytecode_dir", None)

    def read_only(*args: object, **kwargs: object) -> str:
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(worker.tempfile, "mkdtemp", read_only)
    started: list[object] = []
    monkeypatch.setattr(worker.threading, "Thread", lambda **kw: started.append(kw))
    with caplog.at_level(logging.INFO, logger=worker.__name__):
        worker._warm_bytecode()
        worker._warm_bytecode()  # not tried again on every read
    assert worker._bytecode_dir is None and started == []
    assert caplog.text.count("no bytecode cache") == 1
    assert "pycache_prefix" not in " ".join(worker._child_command(128))


def test_a_failed_compile_run_is_not_an_error_of_the_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: object
) -> None:
    def slow(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="python", timeout=worker._WARM_SECONDS)

    monkeypatch.setattr(subprocess, "run", slow)
    with caplog.at_level(logging.INFO, logger=worker.__name__):
        worker._compile_into(str(tmp_path))
    assert "could not compile" in caplog.text


def test_the_compile_run_gets_no_secrets_either(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("ENCRYPTION_KEY", "not-for-any-child")
    monkeypatch.setenv("PYTHONPATH", "/somewhere/else")
    calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(subprocess, "run", lambda command, **kw: calls.append((command, kw)))
    worker._compile_into(str(tmp_path))
    [(command, kwargs)] = calls
    assert command[:2] == [sys.executable, "-I"]
    assert f"pycache_prefix={tmp_path}" in command
    assert set(kwargs["env"]) <= set(worker._ENV_KEEP)
    assert kwargs["stdin"] is subprocess.DEVNULL


# ---- where pipes cannot be polled (Windows): communicate() with a deadline ----


def _popen(code: str) -> subprocess.Popen:
    return subprocess.Popen(  # noqa: S603 (this interpreter, fixed arguments)
        [sys.executable, "-I", "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def test_communicate_returns_the_reply_and_stderr() -> None:
    code = "import sys; sys.stdout.write(sys.stdin.read().upper()); sys.stderr.write('note')"
    with _popen(code) as process:
        result = worker._communicate(process, b"reply", time.monotonic() + 60)
    assert result == (b"REPLY", b"note", "done")


def test_communicate_gives_up_at_the_deadline() -> None:
    with _popen("import time; time.sleep(600)") as process:
        try:
            assert worker._communicate(process, b"x", time.monotonic() - 1) == (b"", b"", "timeout")
        finally:
            process.kill()


def test_on_windows_the_child_is_read_with_communicate(monkeypatch: pytest.MonkeyPatch) -> None:
    _child(monkeypatch, _READ + "sys.stdout.write('via communicate')")
    monkeypatch.setattr(worker.os, "name", "nt")
    pumped: list[object] = []
    monkeypatch.setattr(worker, "_pump", lambda *a: pumped.append(a))
    assert _spawn() == b"via communicate"
    assert pumped == []
