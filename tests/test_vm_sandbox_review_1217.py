"""Sandbox review of 2026-12-17 (X1-X6 in docs/audits/AUDIT-2026-12-17.md): each finding's
demonstration, now asserting the fixed behaviour.

The filesystem's operations are called directly, as FUSE would call them; the proxy runs
in-process against local servers on 127.0.0.1, with a fake resolver where a name is needed.
"""

import asyncio
import errno
import ipaddress
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from botrbac_cli.sandbox import vmclone
from botrbac_cli.sandbox.egress import BadRequest, EgressProxy, parse_head
from botrbac_cli.sandbox.fsrules import Access, FileRules
from botrbac_cli.sandbox.netrules import NetRules, RuleError, numeric_address
from botrbac_cli.sandbox.policyfs import Audit, PolicyOps

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="the sandbox filesystem is Linux")


def rules(text: str) -> FileRules:
    return FileRules.from_text(text)


def errno_of(fn, *args) -> int:
    with pytest.raises(OSError) as info:
        fn(*args)
    return info.value.errno


def write_file(ops: PolicyOps, path: str, data: bytes, mode: int = 0o644) -> None:
    fh = ops.create(path, mode)
    ops.write(path, data, 0, fh)
    ops.release(path, fh)


# -- X1: .git/commondir names the folder git takes config and hooks from ---------------------


@pytest.mark.parametrize(
    "path",
    [
        ".git/commondir",
        "vendor/lib/.git/commondir",
        ".git/modules/vendor/lib/commondir",
        ".git/modules/vendor/lib/worktrees/wt/commondir",
        ".git/worktrees/wt/commondir",
    ],
)
def test_git_commondir_is_read_only(path):
    r = rules("fs/write:**")
    assert r.access(path) is Access.READ
    assert r.protected(path) is not None


def test_clone_mode_refuses_a_patch_to_commondir():
    assert vmclone.protected(".git/commondir") is not None
    assert vmclone.protected(".git/worktrees/wt/commondir") is not None


@linux_only
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_cannot_be_pointed_at_a_config_the_agent_wrote(tmp_path: Path):
    root = tmp_path / "raw"
    root.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    git = shutil.which("git") or "git"
    subprocess.run([git, "init", "-q", str(root)], check=True, env=env)  # noqa: S603 - fixed args
    ops = PolicyOps(root, lambda: rules("fs/write:**"), Audit(None))
    marker = tmp_path / "RAN-ON-HOST"
    ops.mkdir("/x", 0o755)
    for sub in ("objects", "refs", "refs/heads", "hooks"):
        ops.mkdir(f"/x/{sub}", 0o755)
    write_file(ops, "/x/HEAD", b"ref: refs/heads/master\n")
    write_file(
        ops,
        "/x/config",
        b"[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        + f"\tfsmonitor = touch {marker}; false\n".encode(),
    )
    assert errno_of(ops.create, "/.git/commondir", 0o644) == errno.EACCES
    assert not (root / ".git" / "commondir").exists()
    subprocess.run([git, "-C", str(root), "status"], env=env, capture_output=True)  # noqa: S603
    assert not marker.exists()


# -- X2: a symlink must land, on the person's disk, where its check said ----------------------


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    if sys.platform != "linux":
        pytest.skip("the sandbox filesystem is Linux")
    root = tmp_path / "raw"
    (root / "secret").mkdir(parents=True)
    (root / "secret" / "key.txt").write_text("k\n")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('hi')\n")
    (root / "README.md").write_text("readme\n")
    (root / "s").mkdir()
    return root


@pytest.fixture
def ops(tree: Path) -> PolicyOps:
    return PolicyOps(tree, lambda: rules("fs/write:**\nfs/deny:secret/**"), Audit(None))


@linux_only
def test_a_symlink_may_not_point_at_a_path_no_rule_allows(tmp_path: Path):
    root = tmp_path / "raw"
    (root / "work").mkdir(parents=True)
    (root / "private").mkdir()
    (root / "private" / "notes.txt").write_text("private\n")
    ops = PolicyOps(root, lambda: rules("fs/write:work/**"), Audit(None))
    assert errno_of(ops.symlink, "/work/notes", "../private/notes.txt") == errno.EPERM
    assert errno_of(ops.symlink, "/work/up", "..") == errno.EPERM  # the folder above: hidden
    assert not (root / "work" / "notes").is_symlink()


def test_a_symlink_may_not_point_through_another_symlink(ops, tree):
    assert errno_of(ops.symlink, "/s/direct", "../secret/key.txt") == errno.EPERM
    ops.symlink("/s/up", "..")  # the shared folder itself: allowed
    assert errno_of(ops.symlink, "/s/key", "up/secret/key.txt") == errno.EPERM
    assert errno_of(ops.symlink, "/s/readme", "up/README.md") == errno.EPERM  # through, any
    assert errno_of(ops.symlink, "/s/at", "up") == errno.EPERM  # at another symlink
    assert not (tree / "s" / "key").is_symlink()


def test_a_folder_on_a_links_way_cannot_become_a_symlink_afterwards(ops, tree):
    # The same two links, made the other way round: the link first, through real folders.
    ops.mkdir("/s/up", 0o755)
    ops.mkdir("/s/up/secret", 0o755)
    ops.symlink("/s/key", "up/secret/key.txt")  # lands on s/up/secret/key.txt: allowed
    ops.rmdir("/s/up/secret")
    ops.rmdir("/s/up")
    assert errno_of(ops.symlink, "/s/up", "..") == errno.EPERM
    # Nor by moving a symlink there.
    ops.symlink("/elsewhere", ".")
    assert errno_of(ops.rename, "/elsewhere", "/s/up") == errno.EPERM
    assert not (tree / "s" / "up").exists()
    # Once that link is gone, the folder is free again.
    ops.unlink("/s/key")
    ops.symlink("/s/up", "..")
    assert os.readlink(tree / "s" / "up") == ".."


def test_a_folder_move_may_not_bring_a_link_through_another(ops, tree):
    # Links already on disk (made by the person, or before this session), moved together.
    (tree / "d").mkdir()
    os.symlink("..", tree / "d" / "up")
    os.symlink("up/secret/key.txt", tree / "d" / "key")
    assert errno_of(ops.rename, "/d", "/d2") == errno.EPERM
    assert (tree / "d" / "key").is_symlink() and not (tree / "d2").exists()


def test_links_to_plain_allowed_files_and_folders_still_work(ops, tree):
    ops.symlink("/s/readme", "../README.md")
    ops.symlink("/s/src", "../src")
    ops.symlink("/s/app", "../src/app.py")
    ops.mkdir("/s/sub", 0o755)
    ops.symlink("/s/sub/app", "../../src/app.py")
    ops.symlink("/s/later", "../build/out/app")  # nothing there yet
    ops.mkdir("/build", 0o755)
    ops.mkdir("/build/out", 0o755)  # real folders on its way: fine
    assert (tree / "s" / "app").read_text() == "print('hi')\n"
    assert (tree / "s" / "sub" / "app").read_text() == "print('hi')\n"
    ops.rename("/s/sub", "/s/sub2")  # moving a link whose target climbs out of the folder
    assert (tree / "s" / "sub2" / "app").read_text() == "print('hi')\n"


# -- X3: truncate(path) only on a regular file, never blocking ------------------------------


@linux_only
def test_truncate_refuses_a_fifo_without_blocking(tmp_path: Path):
    root = tmp_path / "raw"
    root.mkdir()
    os.mkfifo(root / "pipe")
    (root / "file").write_text("12345")
    ops = PolicyOps(root, lambda: rules("fs/write:**"), Audit(None))
    result: list[int] = []

    def call() -> None:
        try:
            ops.truncate("/pipe", 0)
            result.append(0)
        except OSError as exc:
            result.append(exc.errno or -1)

    t = threading.Thread(target=call, daemon=True)
    t.start()
    t.join(5.0)
    if t.is_alive():  # unblock the thread before failing
        fd = os.open(root / "pipe", os.O_RDONLY | os.O_NONBLOCK)
        t.join(2.0)
        os.close(fd)
        pytest.fail("truncate blocked on a FIFO")
    assert result == [errno.EACCES]
    ops.truncate("/file", 2)
    assert (root / "file").read_text() == "12"
    os.symlink("file", root / "link")
    assert errno_of(ops.truncate, "/link", 0) == errno.EACCES
    assert (root / "file").read_text() == "12"


# -- X4: an IPv4 address written as one number, in hex or octal, is not a name ---------------


NUMERIC = ("16843009", "0x1010101", "1.1.257", "1.65793", "01.1.1.1", "0x01.1.1.1", "foo.123")


@pytest.mark.parametrize("host", NUMERIC)
def test_numeric_address_forms_match_no_name_rule(host):
    assert numeric_address(host)
    r = NetRules.from_text("net/allow:*\nnet/allow:1.1.1.1")
    assert not r.decide(host, 443).allowed
    assert not NetRules(learn=True).decide(host, 443).allowed
    with pytest.raises(RuleError):
        NetRules.from_text(f"net/allow:{host}")


@pytest.mark.parametrize(
    "host", ["1password.com", "123.example", "0xdead.beef.com", "1e100.net", "a.b.c.d"]
)
def test_names_with_digits_are_still_names(host):
    assert not numeric_address(host)
    assert NetRules.from_text("net/allow:*").decide(host, 443).allowed
    assert NetRules.from_text(f"net/allow:{host}").decide(host, 443).allowed


def test_addresses_still_need_and_take_an_address_rule():
    r = NetRules.from_text("net/allow:*\nnet/allow:1.1.1.1\nnet/allow:2606:4700::1111")
    assert r.decide("1.1.1.1", 443).allowed
    assert r.decide("[2606:4700::1111]", 443).allowed
    assert not r.decide("8.8.8.8", 443).allowed
    assert not numeric_address("2606:4700::1111")


def test_the_proxy_never_dials_a_numeric_address_form(tmp_path: Path):
    async def go():
        r = NetRules.from_text("net/allow:*\nnet/deny:one.one.one.one")
        proxy = EgressProxy(lambda: r, Audit(tmp_path / "a.jsonl"))
        dialled: list[str] = []

        async def spy(addr: str, port: int):
            dialled.append(addr)
            raise OSError("not dialling out in a test")

        proxy.connect_direct = spy  # type: ignore[method-assign]
        server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"CONNECT 16843009:443 HTTP/1.1\r\nHost: 16843009:443\r\n\r\n")
        await writer.drain()
        reply = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        server.close()
        return reply, dialled

    reply, dialled = asyncio.run(asyncio.wait_for(go(), 20))
    assert reply.startswith(b"HTTP/1.1 403")
    assert dialled == []


# -- X5 and X6: the plain-HTTP path sends one checked request, as the proxy read it ----------


class RecordingOrigin:
    """Keeps reading after `Connection: close` (some servers do) and records every byte."""

    def __init__(self) -> None:
        self.raw = b""
        self.port = 0

    async def start(self) -> "RecordingOrigin":
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def handle(self, reader, writer):
        try:
            while chunk := await reader.read(65536):
                self.raw += chunk
                if b"\r\n\r\n" in chunk:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()


async def _through_proxy(tmp_path: Path, origin: RecordingOrigin, data: bytes) -> bytes:
    async def dns(host: str, port: int):
        if host == "allowed.test":
            return [ipaddress.ip_address("127.0.0.1")]
        raise OSError("no such name")

    r = NetRules.from_text("net/allow:allowed.test\nnet/allow:127.0.0.1")
    proxy = EgressProxy(lambda: r, Audit(tmp_path / "a.jsonl"), resolve=dns)
    server = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    try:
        back = await asyncio.wait_for(reader.read(65536), 5)  # the origin may keep it open
    except TimeoutError:
        back = b"(no answer)"
    writer.close()
    server.close()
    await asyncio.sleep(0.05)
    return back


@pytest.mark.parametrize(
    "head",
    [
        b"GET / HTTP/1.1\r\nHost: a\r\nX-Note: a\nX-Smuggled: yes\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: a\r\nX-Note: a\rX-Smuggled: yes\r\n\r\n",
        b"GET / HTTP/1.1\nX: y\r\nHost: a\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: a\r\nX-Note: a\0b\r\n\r\n",
        b"GET / HTTP/1.1\r\nHost: a\r\nX-Note: a\r\n b\r\n\r\n",  # obs-fold
    ],
)
def test_a_bare_line_break_in_a_head_is_refused(head):
    with pytest.raises(BadRequest):
        parse_head(head)


def test_the_proxy_does_not_forward_a_bare_lf_in_a_header(tmp_path: Path):
    async def go():
        origin = await RecordingOrigin().start()
        back = await _through_proxy(
            tmp_path,
            origin,
            f"GET http://allowed.test:{origin.port}/ HTTP/1.1\r\nHost: allowed.test\r\n"
            "X-Note: a\nX-Smuggled: yes\r\n\r\n".encode(),
        )
        origin.server.close()
        return back, origin.raw

    back, raw = asyncio.run(asyncio.wait_for(go(), 20))
    assert back.startswith(b"HTTP/1.1 400")
    assert raw == b""


def test_plain_http_sends_one_request_per_connection(tmp_path: Path):
    async def go():
        origin = await RecordingOrigin().start()
        back = await _through_proxy(
            tmp_path,
            origin,
            f"GET http://allowed.test:{origin.port}/ HTTP/1.1\r\n".encode()
            + b"Host: allowed.test\r\n\r\nGET / HTTP/1.1\r\nHost: forbidden.test\r\n\r\n",
        )
        origin.server.close()
        return back, origin.raw

    _back, raw = asyncio.run(asyncio.wait_for(go(), 20))
    assert raw.startswith(b"GET / HTTP/1.1\r\nHost: allowed.test\r\n")
    assert b"forbidden.test" not in raw


def test_plain_http_body_framed_by_the_headers_that_go_out(tmp_path: Path):
    async def go():
        origin = await RecordingOrigin().start()
        url = f"http://allowed.test:{origin.port}/"
        ok = await _through_proxy(
            tmp_path,
            origin,
            f"POST {url} HTTP/1.1\r\nHost: allowed.test\r\nContent-Length: 5\r\n\r\nhello".encode(),
        )
        first = origin.raw
        origin.raw = b""
        # A Content-Length named in Connection is dropped, so the body would be a second request.
        cut = await _through_proxy(
            tmp_path,
            origin,
            f"POST {url} HTTP/1.1\r\nHost: allowed.test\r\nConnection: content-length\r\n"
            "Content-Length: 40\r\n\r\nGET / HTTP/1.1\r\nHost: forbidden.test\r\n\r\n".encode(),
        )
        origin.server.close()
        return ok, first, cut, origin.raw

    ok, first, _cut, second = asyncio.run(asyncio.wait_for(go(), 20))
    assert ok.startswith(b"HTTP/1.1 200") and first.endswith(b"\r\n\r\nhello")
    assert b"forbidden.test" not in second
