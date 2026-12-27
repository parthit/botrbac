"""The sandbox VM: marked files (marks.py) and the effects of each tool call (calls.py).

As in test_vm_sandbox.py, the filesystem's operations are called directly and the proxy
runs in-process, so nothing here needs libfuse or a container.
"""

import asyncio
import dataclasses
import errno
import json
import os
import socket
import sys
import time
from pathlib import Path

import pytest

from botrbac_cli import state
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from botrbac_cli.sandbox import calls, fslayers, vm
from botrbac_cli.sandbox.calls import CallBook, Names
from botrbac_cli.sandbox.egress import _serve_marks
from botrbac_cli.sandbox.fsrules import Access, FileRules, RuleError
from botrbac_cli.sandbox.marks import Marks, MarkStore, proxy_notifier, refuse_reads
from botrbac_cli.sandbox.netrules import MARKED_ONLY, NetRules
from botrbac_cli.sandbox.policyfs import Audit, PolicyOps
from tests.test_vm_egress import FakeDNS, Origin, connect, make_proxy, run, start_proxy
from tests.test_vm_egress import audit_rows as net_rows

linux = pytest.mark.skipif(sys.platform != "linux", reason="the sandbox filesystem is Linux")

RULES = """
fs/write:**
fs/mark:customers/**
fs/mark:**/*.pem
net/allow:pypi.org
net/allow-marked:api.anthropic.com
"""


# -- rules -----------------------------------------------------------------------------------


def test_mark_rules_grant_nothing_and_match_what_is_under_them():
    r = FileRules.from_text("fs/read:**\nfs/mark:customers/**\nfs/mark:**/*.pem")
    assert r.has_marks
    assert r.access("customers/a.csv") is Access.READ
    assert r.marked("customers/a.csv").text == "fs/mark:customers/**"
    assert r.marked("CUSTOMERS/A.csv") is not None  # another spelling is still marked
    assert r.marked("keys/site.pem") is not None
    assert r.marked("README.md") is None
    only_mark = FileRules.from_text("fs/mark:**")
    assert only_mark.access("x") is Access.NONE
    assert not FileRules.from_text("fs/read:**").has_marks
    with pytest.raises(RuleError):
        FileRules.from_text("fs/marks:x")


def test_a_mark_in_any_layer_marks():
    org = FileRules.from_text("fs/read:**\nfs/mark:hr/**")
    local = FileRules.from_text("fs/write:**")
    both = fslayers.combine([("org", org), ("local", local)])
    assert both.has_marks and both.marked("hr/pay.csv") is not None
    assert both.marked("src/a.py") is None


def test_net_rules_after_a_marked_read():
    n = NetRules.from_text(RULES)
    assert n.decide("pypi.org", 443).allowed
    assert n.decide("api.anthropic.com", 443).allowed
    after = n.decide("pypi.org", 443, marked=True)
    assert not after.allowed and after.reason == MARKED_ONLY
    assert n.decide("api.anthropic.com", 443, marked=True).allowed
    denied = NetRules.from_text("net/allow-marked:*.x.test\nnet/deny:bad.x.test")
    assert not denied.decide("bad.x.test", 443, marked=True).allowed
    learn = dataclasses.replace(NetRules.from_text("net/allow-marked:a.test"), learn=True)
    assert learn.decide("other.test", 443).allowed
    assert not learn.decide("other.test", 443, marked=True).allowed
    assert "refused once a marked file is read" in n.explain("pypi.org", marks=True)
    assert "still after a marked file is read" in n.explain("api.anthropic.com", marks=True)


# -- the store -------------------------------------------------------------------------------


def test_store_keeps_marks_between_runs(tmp_path):
    path = tmp_path / "marks.jsonl"
    store = MarkStore(path)
    assert not store
    assert store.add("out/copy.csv") and not store.add("out/copy.csv")
    store.add("notes.txt")
    store.rename("out", "export")
    store.remove("notes.txt")
    again = MarkStore(path)
    assert again.paths() == ["export/copy.csv"]
    assert again.has("Export/COPY.csv") and not again.has("out/copy.csv")
    assert again.clear(["export"]) == 1
    assert not MarkStore(path)


def test_a_rename_onto_a_marked_file_replaces_its_mark(tmp_path):
    store = MarkStore(tmp_path / "m")
    store.add("b.txt")
    store.rename("a.txt", "b.txt")  # an unmarked file lands on a marked one
    assert not store.has("b.txt")


def test_unreadable_marks_mark_everything(tmp_path, capsys):
    path = tmp_path / "marks.jsonl"
    path.write_bytes(b"\xff\xfe not text")
    store = MarkStore(path)
    assert store.everything and store.has("anything")
    assert store.clear(None) == 1
    assert not MarkStore(path)


def test_too_many_marks_mark_everything(tmp_path, monkeypatch):
    monkeypatch.setattr("botrbac_cli.sandbox.marks.MAX_MARKS", 3)
    store = MarkStore(tmp_path / "m")
    for i in range(5):
        store.add(f"f{i}")
    assert store.everything
    assert MarkStore(tmp_path / "m").everything


# -- the filesystem --------------------------------------------------------------------------


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    if sys.platform != "linux":
        pytest.skip("the sandbox filesystem is Linux")
    root = tmp_path / "raw"
    (root / "customers").mkdir(parents=True)
    (root / "customers" / "list.csv").write_text("ann,ann@example.com\n")
    (root / "README.md").write_text("readme\n")
    return root


def make_ops(tree: Path, tmp_path: Path, notify, text: str = RULES) -> tuple[PolicyOps, Marks]:
    marks = Marks(MarkStore(tmp_path / "marks.jsonl"), notify)
    rules = FileRules.from_text(text)
    ops = PolicyOps(tree, lambda: rules, Audit(tmp_path / "fs-audit.jsonl"), marks=marks)
    return ops, marks


def read(ops: PolicyOps, path: str) -> bytes:
    fh = ops.open(path, os.O_RDONLY)
    try:
        return ops.read(path, 1 << 16, 0, fh)
    finally:
        ops.release(path, fh)


def write(ops: PolicyOps, path: str, data: bytes) -> None:
    fh = ops.create(path, 0o644)
    try:
        ops.write(path, data, 0, fh)
    finally:
        ops.release(path, fh)


def fs_rows(tmp_path: Path) -> list[dict]:
    return [json.loads(line) for line in (tmp_path / "fs-audit.jsonl").read_text().splitlines()]


def test_a_marked_read_tells_the_network_first_then_marks_what_is_written(tree, tmp_path):
    told: list[str] = []
    ops, marks = make_ops(tree, tmp_path, lambda rel: told.append(rel) or True)
    assert read(ops, "/README.md") == b"readme\n"
    write(ops, "/before.txt", b"x")
    assert not marks.run_marked and not told and not marks.store
    assert read(ops, "/customers/list.csv").startswith(b"ann")
    assert told == ["customers/list.csv"] and marks.run_marked
    read(ops, "/customers/list.csv")
    assert len(told) == 1  # once per run
    write(ops, "/out.txt", b"ann@example.com")
    ops.mkdir("/dir", 0o755)
    ops.rename("/out.txt", "/dir/moved.txt")
    assert marks.store.paths() == ["dir/moved.txt"]
    assert MarkStore(tmp_path / "marks.jsonl").paths() == ["dir/moved.txt"]  # kept on disk
    ops.unlink("/dir/moved.txt")
    assert not marks.store
    kinds = [r["op"] for r in fs_rows(tmp_path)]
    assert "marked" in kinds and "mark-file" in kinds


def test_a_file_written_after_a_marked_read_narrows_a_later_run(tree, tmp_path):
    ops, _marks = make_ops(tree, tmp_path, lambda rel: True)
    read(ops, "/customers/list.csv")
    write(ops, "/copy.txt", b"ann@example.com")
    # A later run, with rules that mark nothing: the copy still carries the mark.
    told: list[str] = []
    later, marks = make_ops(tree, tmp_path, lambda rel: told.append(rel) or True, "fs/write:**")
    assert read(later, "/README.md") == b"readme\n" and not told
    assert read(later, "/copy.txt") == b"ann@example.com"
    assert told == ["copy.txt"] and marks.run_marked


def test_the_read_is_refused_when_the_network_cannot_be_narrowed(tree, tmp_path):
    for notify in (refuse_reads, proxy_notifier(str(tmp_path / "no-such.sock"))):
        ops, marks = make_ops(tree, tmp_path, notify)
        with pytest.raises(OSError) as info:
            ops.open("/customers/list.csv", os.O_RDONLY)
        assert info.value.errno == errno.EACCES
        assert not marks.run_marked
        assert read(ops, "/README.md") == b"readme\n"
        assert ops.open("/customers/list.csv", os.O_WRONLY)  # writing reads nothing
    assert any("could not be narrowed" in r.get("reason", "") for r in fs_rows(tmp_path))


def test_no_network_means_nothing_to_narrow(tree, tmp_path):
    ops, marks = make_ops(tree, tmp_path, None)
    assert read(ops, "/customers/list.csv").startswith(b"ann")
    assert marks.run_marked


def test_a_file_opened_before_the_rules_marked_it_is_checked_on_read(tree, tmp_path):
    current = {"rules": FileRules.from_text("fs/write:**")}
    told: list[str] = []
    marks = Marks(MarkStore(None), lambda rel: told.append(rel) or True)
    ops = PolicyOps(tree, lambda: current["rules"], Audit(None), marks=marks)
    fh = ops.open("/customers/list.csv", os.O_RDONLY)
    current["rules"] = FileRules.from_text(RULES)
    ops.read("/customers/list.csv", 10, 0, fh)
    assert told == ["customers/list.csv"]


# -- the proxy -------------------------------------------------------------------------------


def test_the_proxy_narrows_and_closes_open_connections(tmp_path):
    async def go():
        origin = await Origin().start()
        dns = FakeDNS({"pypi.test": [["127.0.0.1"]], "model.test": [["127.0.0.1"]]})
        rules = "net/allow:pypi.test\nnet/allow-marked:model.test\nnet/allow:127.0.0.1"
        proxy = make_proxy(tmp_path, rules, dns)
        server, port = await start_proxy(proxy)
        head_a, reader_a, writer_a = await connect(port, f"pypi.test:{origin.port}")
        head_b, reader_b, writer_b = await connect(port, f"model.test:{origin.port}")
        assert b" 200 " in head_a and b" 200 " in head_b
        proxy.mark("customers/list.csv")
        closed = await asyncio.wait_for(reader_a.read(), 5)  # ends: the proxy dropped it
        writer_b.write(b"GET / HTTP/1.1\r\nHost: model.test\r\n\r\n")
        await writer_b.drain()
        alive = await asyncio.wait_for(reader_b.readuntil(b"\r\n\r\n"), 5)
        head_c, _r, writer_c = await connect(port, f"pypi.test:{origin.port}")
        head_d, _r2, writer_d = await connect(port, f"model.test:{origin.port}")
        for w in (writer_a, writer_b, writer_c, writer_d):
            w.close()
        server.close()
        origin.close()
        return closed, alive, head_c, head_d

    closed, alive, head_c, head_d = run(go())
    assert closed == b""
    assert alive.startswith(b"HTTP/1.1 200")
    assert b" 403 " in head_c and b" 200 " in head_d
    rows = net_rows(tmp_path / "net-audit.jsonl")
    assert any(r["op"] == "net-marked" for r in rows)
    assert any(MARKED_ONLY in r.get("reason", "") for r in rows if r["decision"] == "deny")


@linux
def test_the_filesystem_reaches_the_proxy_over_its_socket(tmp_path):
    if os.getuid() != 0:
        pytest.skip("the proxy's socket answers only root")

    async def go():
        proxy = make_proxy(tmp_path, "net/allow:a.test", FakeDNS({}))
        sock = str(tmp_path / "marks.sock")
        server = await _serve_marks(proxy, sock)
        ok = await asyncio.to_thread(proxy_notifier(sock), "customers/list.csv")
        server.close()
        return ok, proxy.marked, os.stat(sock).st_mode & 0o077

    ok, marked, others = run(go())
    assert ok and marked == "customers/list.csv" and others == 0


@linux
def test_the_proxy_answers_no_other_user_on_its_socket(tmp_path):
    async def go():
        proxy = make_proxy(tmp_path, "net/allow:a.test", FakeDNS({}))
        sock = str(tmp_path / "marks.sock")
        server = await _serve_marks(proxy, sock, uid=os.getuid() + 1)  # not this process
        started = time.monotonic()
        ok = await asyncio.to_thread(proxy_notifier(sock), "customers/list.csv")
        server.close()
        return ok, proxy.marked, time.monotonic() - started

    ok, marked, took = run(go())
    assert not ok and marked is None  # so the filesystem refuses the read
    assert took < 2  # hung up on at once, not left to time out


# -- which call did what ---------------------------------------------------------------------


def test_names_reads_paths_globs_and_hosts_from_a_call():
    n = Names('pytest tests/test_api.py -k "auth" && curl https://pypi.org/simple "./src/*.py"')
    assert n.path("tests/test_api.py") and n.path("src/app.py")
    assert not n.path("customers/list.csv") and not n.path(".env")
    assert n.host("pypi.org") and not n.host("evil.example")
    assert Names("grep -r token .").path("anything/at/all")
    folder = Names("rm -rf /work/build/")
    assert folder.path("build/a/b.o") and not folder.path("src/a.c")


def book(tmp_path: Path, clock=None) -> tuple[CallBook, list[dict]]:
    rows: list[dict] = []
    return CallBook(rows.append, tmp_path / "net-audit.jsonl", clock or time.time), rows


def pre(tool_use_id: str, text: str, **more) -> dict:
    ids = {"tool_use_id": tool_use_id, "agent_session_id": "s1", **more}
    return {"e": "pre", "agent": "claude-code", "tool": "claude-code/Bash", "ids": ids,
            "text": text}  # fmt: skip


def post(tool_use_id: str, failed: bool = False, **result) -> dict:
    ids = {"tool_use_id": tool_use_id, "agent_session_id": "s1"}
    return {"e": "fail" if failed else "post", "agent": "claude-code",
            "tool": "claude-code/Bash", "ids": ids, "text": "", "result": result}  # fmt: skip


def test_effects_are_counted_for_the_call_and_split_by_what_it_named(tmp_path):
    b, rows = book(tmp_path)
    b.effect("create", "stray.txt", "allow")  # no call open: not counted
    b.note(pre("t1", "python build.py src/app.py"))
    b.effect("read", "src/app.py", "allow")
    b.effect("create", "src/app.py", "allow")
    b.effect("open-write", "dist/out.js", "allow")
    b.effect("open", ".env", "deny")
    b.effect("rename", "a.tmp -> dist/b.js", "allow")
    net = tmp_path / "net-audit.jsonl"
    net.write_text(
        json.dumps({"op": "net", "decision": "allow", "path": "pypi.org:443"}) + "\n"
        + json.dumps({"op": "net", "decision": "deny", "path": "evil.example:443"}) + "\n"
    )  # fmt: skip
    b.note(post("t1", exit_code=0, duration_ms=120, outcome="ok"))
    (row,) = rows
    assert row["op"] == "call" and row["path"] == "claude-code/Bash"
    assert row["tool_use_id"] == "t1" and row["outcome"] == "ok" and row["duration_ms"] == 120
    assert (row["reads"], row["writes"], row["writes_unnamed"]) == (1, 3, 2)
    assert (row["refused"], row["refused_unnamed"]) == (2, 2)
    assert (row["hosts"], row["hosts_unnamed"]) == (1, 1)
    assert row["not_named"] == [".env", "evil.example"]
    assert row["wrote"][:2] == ["dist/b.js", "dist/out.js"]
    assert "2 not named in the call: .env, evil.example" in row["reason"]
    assert "python build.py" not in json.dumps(row)  # the call's text is never written


def test_hosts_before_the_call_are_not_its_own(tmp_path):
    net = tmp_path / "net-audit.jsonl"
    net.write_text(json.dumps({"op": "net", "decision": "allow", "path": "old.test:443"}) + "\n")
    b, rows = book(tmp_path)
    b.note(pre("t1", "true"))
    b.note(post("t1"))
    assert rows[0]["hosts"] == 0 and rows[0]["reason"] == "no file or network effects"


def test_calls_at_the_same_time_share_what_neither_named(tmp_path):
    b, rows = book(tmp_path)
    b.note(pre("t1", "edit a.txt"))
    b.note(pre("t2", "edit b.txt"))
    b.effect("create", "a.txt", "allow")
    b.effect("create", "c.txt", "allow")
    b.note(post("t1"))
    b.note(post("t2"))
    one, two = rows
    assert one["overlap"] and two["overlap"]
    assert (one["writes"], one["writes_unnamed"]) == (2, 1)
    assert (two["writes"], two["writes_unnamed"]) == (1, 1)


def test_a_call_that_keeps_failing_is_counted(tmp_path):
    b, rows = book(tmp_path)
    for i in range(3):
        b.note(pre(f"t{i}", "npm test"))
        b.note(post(f"t{i}", failed=True))
    b.note(pre("t3", "npm test -- --fix"))
    b.note(post("t3", failed=True))
    assert [r.get("repeat") for r in rows] == [None, 2, 3, None]
    assert "failed 3 times in a row" in rows[2]["reason"]


def test_a_marked_read_is_put_on_the_open_call(tmp_path):
    b, rows = book(tmp_path)
    b.note(pre("t1", "cat customers/list.csv"))
    b.effect("marked", "customers/list.csv", "-")
    b.note(post("t1"))
    assert rows[0]["marked"] is True and "read a marked file" in rows[0]["reason"]


@pytest.mark.parametrize(
    "junk",
    [None, [], "x", {}, {"e": "pre"}, {"e": "boom", "tool": "a/b"}, {"e": "post", "tool": "a/b"},
     {"e": "pre", "tool": "a/b", "ids": "no", "text": 7}],
)  # fmt: skip
def test_notes_from_the_agent_are_read_defensively(tmp_path, junk):
    b, rows = book(tmp_path)
    b.note(junk)
    assert rows == []


def test_open_calls_are_bounded(tmp_path):
    b, rows = book(tmp_path)
    for i in range(calls.MAX_OPEN + 10):
        b.note(pre(f"t{i}", "x"))
    assert len(b._open) == calls.MAX_OPEN
    b.note(post("t0"))  # long gone
    assert rows == []


def test_the_hook_message_and_the_socket(tmp_path, monkeypatch):
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "cat notes.txt"},
        "tool_use_id": "toolu_1",
        "session_id": "sess-1",
    }
    msg = calls.message("claude-code", payload)
    assert msg["e"] == "pre" and msg["tool"] == "claude-code/Bash"
    assert msg["text"] == "cat notes.txt" and msg["ids"]["tool_use_id"] == "toolu_1"
    done = calls.message("claude-code", {**payload, "hook_event_name": "PostToolUseFailure"})
    assert done["e"] == "fail" and done["result"]["outcome"] == "error"
    assert calls.message("claude-code", {"hook_event_name": "UserPromptSubmit"}) is None

    b, rows = book(tmp_path)
    sock = str(tmp_path / "calls.sock")
    b.serve(sock, owner=(os.getuid(), os.getgid()))
    assert os.stat(sock).st_mode & 0o777 == 0o600  # the agent's user only
    monkeypatch.setenv(calls.ENV, sock)
    assert calls.send(msg)
    b.effect("read", "notes.txt", "allow")  # may race the note: it is only a count
    assert calls.send(done)
    deadline = time.time() + 5
    while not rows and time.time() < deadline:
        time.sleep(0.02)
    b.close()
    assert rows and rows[0]["outcome"] == "error" and rows[0]["tool_use_id"] == "toolu_1"


def test_vm_note_never_fails_or_prints(monkeypatch, capsys, tmp_path):
    import io

    monkeypatch.setenv(calls.ENV, str(tmp_path / "nobody-listens.sock"))
    for text in ("not json", "{}", json.dumps({"tool_name": "Bash", "tool_input": {}})):
        monkeypatch.setattr(sys, "stdin", io.StringIO(text))
        assert main(["vm", "note", "--agent", "claude-code"]) == 0
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_the_fs_audit_feeds_the_book(tree, tmp_path):
    rows: list[dict] = []
    audit = Audit(tmp_path / "fs-audit.jsonl")
    b = CallBook(audit.row)
    audit.watch = b.effect
    rules = FileRules.from_text("fs/write:src/**\nfs/read:**\nfs/deny:**/.env")
    (tree / ".env").write_text("TOKEN=x\n")
    (tree / "src").mkdir()
    ops = PolicyOps(tree, lambda: rules, audit, marks=Marks(MarkStore(None), None))
    b.note(pre("t1", "make src/gen.py"))
    write(ops, "/src/gen.py", b"x = 1\n")
    with pytest.raises(OSError):
        ops.open("/.env", os.O_RDONLY)
    with pytest.raises(OSError):
        ops.create("/README.md", 0o644)
    b.note(post("t1"))
    rows = [r for r in fs_rows(tmp_path) if r["op"] == "call"]
    assert rows[0]["writes"] == 1 and rows[0]["writes_unnamed"] == 0
    assert rows[0]["refused"] == 2 and ".env" in rows[0]["not_named"]


# -- on the person's computer ----------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    return tmp_path


def call_row(**over) -> dict:
    row = {
        "op": "call", "decision": "-", "path": "claude-code/Bash", "agent": "claude-code",
        "run": "r1", "tool_use_id": "toolu_1", "agent_session_id": "s1", "outcome": "ok",
        "reads": 2, "writes": 1, "writes_unnamed": 1, "refused": 1, "refused_unnamed": 1,
        "hosts": 0, "hosts_unnamed": 0, "marked": True, "wrote": ["dist/x.js"],
        "not_named": [".env"], "reason": "changed 1 file",
    }  # fmt: skip
    return {**row, **over}


def test_effects_rows_keep_names_out_of_the_clear():
    row, sealed = calls.effects_row(call_row())
    assert row["decision"] == "effects" and row["tool"] == "claude-code/Bash"
    assert row["writes_unnamed"] == 1 and row["marked"] is True and row["reason"] == ""
    assert "dist/x.js" not in json.dumps(row) and ".env" not in json.dumps(row)
    assert json.loads(sealed) == {"not_named": [".env"], "wrote": ["dist/x.js"]}
    assert calls.effects_row(call_row(wrote=[], not_named=[]))[1] is None


def test_a_run_hands_its_own_call_rows_to_the_queue(home):
    from tests.terminal_helpers import cache_policy

    audit = home / "fs-audit.jsonl"
    audit.write_text(json.dumps(call_row(tool_use_id="old")) + "\n")
    offset = audit.stat().st_size
    with open(audit, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"op": "read", "path": "a", "decision": "allow"}) + "\n")
        fh.write(json.dumps(call_row()) + "\n")
        fh.write(json.dumps(call_row(run="another-run", tool_use_id="theirs")) + "\n")
        fh.write("not json\n")
    vm._queue_effects(audit, offset, "r1")
    assert AuditQueue().recent() == []  # not logged in: nothing is queued
    cache_policy(["claude-code/*"])
    vm._queue_effects(audit, offset, "r1")
    (queued,) = AuditQueue().recent()
    assert queued["decision"] == "effects" and queued["tool_use_id"] == "toolu_1"
    assert "effects" not in queued  # no key to seal to, so no names
    assert "dist/x.js" not in json.dumps(queued)


# -- the command -----------------------------------------------------------------------------


def write_rules(tmp_path: Path, text: str) -> Path:
    folder = tmp_path / "rules"
    folder.mkdir(exist_ok=True)
    path = folder / "rules.txt"
    path.write_text(text)
    return path


def test_run_passes_the_marks_folder_and_the_network_mode(home, capsys):
    project = home / "project"
    project.mkdir()
    rules = write_rules(home, RULES)
    assert main(["vm", "run", "--rules", str(rules), "--folder", str(project), "--dry-run"]) == 0
    out = capsys.readouterr()
    marks = vm.marks_dir(project.resolve())
    assert f"src={marks},dst=/srv/marks" in out.out and "BOTRBAC_MARKS=/srv/marks" in out.out
    assert "BOTRBAC_NETWORK=rules" in out.out and "BOTRBAC_RUN=" in out.out
    assert "2 fs/mark rules; once one is read, then only net/allow-marked:api.anthropic.com" in (
        out.err
    )
    assert state.home_path() in marks.parents and project not in marks.parents
    code = main(["vm", "run", "--rules", str(rules), "--folder", str(project), "--dry-run",
                 "--network", "none"])  # fmt: skip
    out = capsys.readouterr()
    assert code == 0 and "BOTRBAC_NETWORK=none" in out.out
    assert "there is no network" in out.err


def test_run_refuses_marks_with_an_open_network(home, capsys):
    project = home / "project"
    project.mkdir()
    rules = write_rules(home, "fs/read:**\nfs/mark:customers/**\n")
    args = ["vm", "run", "--rules", str(rules), "--folder", str(project), "--dry-run"]
    assert main(args) == 2
    assert "the network is open" in capsys.readouterr().err
    assert main([*args, "--network", "none"]) == 0
    capsys.readouterr()
    # Marks kept from an earlier run, with rules that mark nothing: said, not refused.
    plain = write_rules(home, "fs/read:**\n")
    folder = vm.marks_dir(project.resolve())
    folder.mkdir(parents=True)
    MarkStore(folder / vm.MARKS_FILE).add("copy.csv")
    assert main(["vm", "run", "--rules", str(plain), "--folder", str(project), "--dry-run"]) == 0
    assert "1 file marked in earlier runs" in capsys.readouterr().err


def test_vm_marks_lists_and_clears(home, capsys):
    project = home / "project"
    project.mkdir()
    assert main(["vm", "marks", "--folder", str(project)]) == 0
    assert "No files" in capsys.readouterr().out
    folder = vm.marks_dir(project.resolve())
    folder.mkdir(parents=True)
    store = MarkStore(folder / vm.MARKS_FILE)
    store.add("out/a.csv")
    store.add("b.txt")
    assert main(["vm", "marks", "--folder", str(project)]) == 0
    assert capsys.readouterr().out.split() == ["b.txt", "out/a.csv"]
    assert main(["vm", "marks", "--folder", str(project), "clear"]) == 2
    capsys.readouterr()
    assert main(["vm", "marks", "--folder", str(project), "clear", "out"]) == 0
    assert "Forgot 1 mark" in capsys.readouterr().out
    assert main(["vm", "marks", "clear", "--all", "--folder", str(project)]) == 0
    assert not MarkStore(folder / vm.MARKS_FILE)


def test_explain_says_what_is_marked(tmp_path, capsys):
    rules = write_rules(tmp_path, RULES)
    code = main(["vm", "explain", "--rules", str(rules), "customers/a.csv", "README.md",
                 "--host", "pypi.org"])  # fmt: skip
    out = capsys.readouterr().out
    assert code == 0
    assert "customers/a.csv: write by fs/write:**; marked by fs/mark:customers/**" in out
    assert "README.md: write by fs/write:**\n" in out
    assert "refused once a marked file is read" in out


def test_fs_marks_default_refuses_reads():
    import argparse

    def marks_for(**kw):
        base = {"marks": None, "marks_network": "open", "marks_socket": None}
        return vm._marks_for_fs(argparse.Namespace(**{**base, **kw}))

    assert not marks_for().begin("x")
    assert not marks_for(marks_network="proxy").begin("x")  # no socket named
    assert marks_for(marks_network="none").begin("x")
    with socket.socket(socket.AF_UNIX) as probe:  # a path nothing listens on
        assert probe is not None
    assert not marks_for(marks_network="proxy", marks_socket="/nonexistent/sock").begin("x")
