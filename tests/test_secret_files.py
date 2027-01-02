"""The one list of secret files, and the secrets found in text and diffs (secretfiles.py).

Every made-up secret is put together at run time, so secret scanners do not read a test
value as a leaked one."""

import json
import secrets
import shutil
import string
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from botrbac_cli import secretfiles
from botrbac_cli.sandbox import fsrules
from botrbac_cli.secretfiles import (
    Finding,
    find_secrets,
    find_secrets_in_diff,
    runs_later,
    secret_file,
)

LETTERS = string.ascii_letters + string.digits
GIT = shutil.which("git") or "git"
REPO = Path(__file__).resolve().parent.parent


def rand(n: int, chars: str = LETTERS) -> str:
    """Random, and never by chance without a digit or holding a run of one character."""
    while True:
        out = "".join(secrets.choice(chars) for _ in range(n))
        if not secretfiles._MADE_UP.search(out.encode()) and secretfiles._random(out.encode()):
            return out


def not_made_up(make: Callable[[], str]) -> str:
    """A random value that does not by chance read as a made-up one (a run of one
    character, "fake"), which the scan leaves alone on purpose."""
    while True:
        out = make()
        if not secretfiles._MADE_UP.search(out.encode()):
            return out


def digits(n: int) -> str:
    return not_made_up(lambda: "".join(secrets.choice("13579") for _ in range(n)))


def urlsafe(n: int) -> str:
    return not_made_up(lambda: secrets.token_urlsafe(n))


# ---- names ---------------------------------------------------------------------------


def test_the_sandbox_and_this_list_are_one():
    assert [r.glob for r in fsrules.SECRETS] == list(secretfiles._SECRET)
    assert [r.glob for r in fsrules.PROTECTED] == list(secretfiles._RUNS_LATER)
    assert fsrules.NOT_SECRETS is secretfiles.NOT_SECRETS


@pytest.mark.parametrize(
    "path",
    [
        ".env", "app/.env", ".env.local", ".env.production", "a/b/.ENV", ".Env.Local", "id_rsa",
        "keys/id_ed25519.old", "server.PEM", "tls/site.key", "cert.p12", "x.pfx", ".netrc",
        ".npmrc", ".pypirc", ".aws/credentials", ".ssh/config", "home/.SSH/known_hosts",
        ".gnupg/x", ".ssh/.env.example",
        # Another spelling of the same name.
        "./.env", "a//.env", "a/../.env", "app\\.env", "app\\.ssh\\config", "/.env",
        # Characters nobody sees, full-width letters, a composed letter (K is the Kelvin sign).
        ".e\u200cnv", ".env\u200b", "\ufeff.env", ".\uff45\uff4e\uff56", "site.\u212aey",
        # What a Windows disk may open as `.env`.
        ".env.", ".env ", ".env::$DATA", ".env:$DATA", "ENV~1", "app/ENV~1/x", "ID_RSA~1.PUB",
        # Not a file of any project.
        "a/" * 3000 + "x",
    ],
)  # fmt: skip
def test_secret_files(path):
    assert secret_file(path)


@pytest.mark.parametrize(
    "path",
    [
        "", ".env.example", ".env.sample", "app/.ENV.Template", "env.py", "src/environment.ts",
        "docs/keys.md", "key.py", "monkey.txt", "id_card.png", "ssh/config", "pem.py",
        "docs/secretfiles.md", "a.env",
    ],
)  # fmt: skip
def test_ordinary_files(path):
    assert not secret_file(path)


@pytest.mark.parametrize(
    ("path", "later"),
    [
        (".git/hooks/pre-commit", True), (".Claude/settings.json", True), 
        (".vscode/tasks.json", True),
        ("sub\\.github\\workflows\\ci.yml", True), (".e\u200dnvrc", True), 
        (".husky/pre-push", True),
        ("src/app.py", False), ("docs/claude.md", False), (".github/README.md", False),
    ],
)  # fmt: skip
def test_files_that_run_later(path, later):
    assert runs_later(path) is later


# ---- known shapes --------------------------------------------------------------------

SHAPES = {
    "AWS access key": lambda: "AK" + "IA" + rand(16, string.ascii_uppercase + "234567"),
    "GitHub token": lambda: "gh" + "p_" + rand(36),
    "GitHub token ": lambda: "github" + "_pat_" + rand(22) + "_" + rand(59),
    "GitLab token": lambda: "gl" + "pat-" + rand(20),
    "Google API key": lambda: "AI" + "za" + rand(35),
    "Google client secret": lambda: "GOC" + "SPX-" + rand(28),
    "Google access token": lambda: "ya" + "29." + rand(120),
    "Google refresh token": lambda: "1/" + "/0" + rand(40),
    "Slack token": lambda: "xo" + "xb-" + digits(12) + "-" + digits(12) + "-" + rand(24),
    "Slack webhook": lambda: (
        "https://hooks." + "slack.com/services/T0" + "ABCDEFG/B0" + "HIJKLMN/" + rand(24)
    ),
    "Stripe key": lambda: "sk" + "_live_" + rand(24),
    "webhook secret": lambda: "wh" + "sec_" + urlsafe(32),
    "Anthropic key": lambda: "sk-" + "ant-api03-" + rand(90) + "AA",
    "OpenAI key": lambda: "sk-" + "proj-" + rand(60),
    "OpenAI key ": lambda: "sk" + "-" + rand(20) + "T3Blbk" + "FJ" + rand(20),
    "OpenAI key  ": lambda: "sk" + "-" + rand(48),
    "npm token": lambda: "np" + "m_" + rand(36),
    "PyPI token": lambda: "py" + "pi-AgE" + "IcHlwaS5vcmc" + rand(80),
    "Bot RBAC token": lambda: "brt" + "_rt_" + urlsafe(32),
    "JWT": lambda: "ey" + "J" + rand(30) + ".ey" + "J" + rand(60) + "." + rand(43),
}


def made(kind: str) -> str:
    """A random one that does not look made up by chance: `find_secrets` skips those."""
    while True:
        token = SHAPES[kind]()
        if not secretfiles._MADE_UP.search(token.encode()):
            return token


@pytest.mark.parametrize("kind", SHAPES)
@pytest.mark.parametrize(
    "around",
    ["{}", "x = '{}'", '{{"a": "{}"}}', "see {}.", "a\\n{}\\n", "?next=1&k={}", "%3D{}", "\t{}\r"],
)
def test_known_shapes_are_found_wherever_they_stand(kind, around):
    text = "first line\n" + around.format(made(kind)) + "\nlast"
    assert find_secrets(text, "a.txt") == [Finding("a.txt", 2, kind.strip())]


def _pem(kind: str = "RSA ") -> str:
    return (
        f"-----BEGIN {kind}PRIVATE" + " KEY-----\n" + "\n".join(rand(64) for _ in range(6))
        + f"\n-----END {kind}PRIVATE" + " KEY-----"
    )  # fmt: skip


@pytest.mark.parametrize("kind", ["", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "])
def test_private_key_blocks(kind):
    found = [Finding("k", 2, "private key")]
    assert find_secrets("x\n" + _pem(kind), "k") == found
    # In one line of JSON, as Google's service account files have them.
    assert find_secrets("x\n" + json.dumps({"k": _pem(kind)}), "k") == found
    assert find_secrets("x\n" + _pem(kind).replace("\n", "\r\n"), "k") == found
    # With PEM headers before the body, and PGP's own wording.
    more = _pem(kind).replace("KEY-----\n", "KEY-----\nProc-Type: 4,ENCRYPTED\n", 1)
    assert find_secrets("x\n" + more, "k") == found
    assert find_secrets("x\n" + _pem("PGP ").replace("KEY--", "KEY BLOCK--"), "k") == found


def test_the_first_line_of_a_key_alone_is_only_text():
    assert not find_secrets(
        'if "-----BEGIN PRIVATE' + ' KEY-----" in text:\n    refuse()\n', "a.py"
    )


# ---- a random string beside a word ---------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "PASSWORD={}", 'db_password: "{}"', "client_secret = '{}'", "--token {}", "api_key => {}",
        "Authorization: Bearer {}", "<Secret>{}</Secret>", '"accessKey":"{}"', "{}  # my token",
        "aws_secret_access_key = {}", "PWD='{}';",
    ],
)  # fmt: skip
@pytest.mark.parametrize(
    "make",
    [
        lambda: rand(40), lambda: secrets.token_urlsafe(32), lambda: secrets.token_hex(32),
        lambda: rand(24, string.ascii_lowercase + string.digits),
        lambda: rand(20, LETTERS + "!#$%^*"),
    ],
)  # fmt: skip
def test_a_long_random_string_beside_a_secret_word(line, make):
    (found,) = find_secrets("a\nb\n" + line.format(make()), "c")
    assert (found.line, found.kind) == (3, "long random string beside a secret word")


def test_a_password_in_an_address():
    text = "DB = 'postgres://ann:{}@db.example.org/x'"
    (found,) = find_secrets(text.format(rand(24)), "x")
    assert found == Finding("x", 1, "password in a web address")
    assert not find_secrets(text.format("password"), "x")
    assert not find_secrets(text.format("${THE_DATABASE_PASSWORD}"), "x")


@pytest.mark.parametrize(
    "line",
    [
        "token = refresh_the_access_token_from_the_store()",
        "from cryptography import Ed25519PrivateKey, X25519PrivateKey  # secret",
        "password: ${DATABASE_PASSWORD_FROM_THE_VAULT_2}",
        "SECRET_KEY=your-secret-key-goes-here-1234567890",
        "API_KEY=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "see https://example.org/docs/v2/oauth2/tokens-and-secrets for the token",
        "format: projects/*/secrets/*/versions/* of the secret",
        "tokenizer: 8f14e45fceea167a5a36dedd4bea2543",
        "nothing here says what 8f14e45fceea167a5a36dedd4bea2543 is",
        "js-tokens@4.0.0: {integrity: sha512-RdJUflcE3cUzKiMqQgsCu06FPu9UdIJO0beYbPhHN4k6apgJti"
        "fcoCtT9bcxOpYBtpD2kCM6Sbzg4CausW/PKQ==}",
        '{ url = "https://files.example.org/tokens-0.1.whl", hash = "sha256:'
        '9c1185a5033c7bdc4a1b5a5e8e2c0b1f3bd6b0c5f0ce9d3a41ef2b8c9e6a7d55" }',
        "AWS doc key AKIA" + "IOSFODNN7EXAMPLE",
    ],
)  # fmt: skip
def test_what_is_no_secret(line):
    assert find_secrets(line, "x") == []


def test_this_repository_and_its_lock_files_stay_quiet():
    """The number of false alarms on real files. If your change adds one, look at it: a made-up
    value in a test is best put together at run time."""
    names = subprocess.run(  # noqa: S603 (fixed argv)
        [GIT, "ls-files", "-z"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout.split("\0")
    found = []
    for name in filter(None, names):
        try:
            text = (REPO / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        found += find_secrets(text, name)
    assert not [f for f in found if not f.file.startswith("tests/")], [str(f) for f in found]
    assert len(found) <= 10, [str(f) for f in found]


# ---- never the value -----------------------------------------------------------------


def test_a_finding_never_holds_the_value():
    token = made("GitHub token")
    (found,) = find_secrets(f"a = {token}", "a\x1b[2J.txt")
    for text in (repr(found), str(found), json.dumps(vars(found))):
        assert token[4:] not in text and token[:12] not in text
    assert "\x1b" not in str(found)
    assert str(found) == "a?[2J.txt:1: GitHub token"


# ---- diffs ---------------------------------------------------------------------------


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 (fixed argv)
        [GIT, "-c", "user.name=t", "-c", "user.email=t@t.test", *args],
        cwd=folder, capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip


def test_a_diff_names_the_file_and_line_in_the_new_file(tmp_path):
    kept, gone, new, other = (made("GitHub token") for _ in range(4))
    _git(tmp_path, "init", "-q")
    odd = 'dir/na"me é.py'
    (tmp_path / "dir").mkdir()
    old = [f"line {i}" for i in range(1, 41)]
    old[19] = f"kept = {kept}"  # line 20
    old[29] = f"gone = {gone}"  # line 30
    (tmp_path / odd).write_text("\n".join(old) + "\n")
    (tmp_path / "removed.py").write_text(f"x\ny = {other}\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "x")
    after = ["added at the top", "and another", *old]
    after[22] = "line 21 changed"  # so the kept key, now line 22, is a context line
    del after[31]
    after[5] = f"-- {new}"  # reads like a header once it has its mark
    after[6] = f"++ {new}"
    (tmp_path / odd).write_text("\n".join(after) + "\n")
    (tmp_path / "removed.py").unlink()
    _git(tmp_path, "add", "-A")
    found = find_secrets_in_diff(_git(tmp_path, "diff", "--cached"))
    text = (tmp_path / odd).read_text().split("\n")
    at = {(f.file, f.line) for f in found if not f.removed}
    assert at == {(odd, 22), (odd, 6), (odd, 7)}
    assert kept in text[21] and new in text[5] and new in text[6]
    assert [(f.file, f.line) for f in found if f.removed] == [(odd, 32), ("removed.py", 0)]


def test_a_diff_leaves_no_line_unread():
    token = SHAPES["GitHub token"]
    hunk = "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
    for patch in (
        f"Subject: use {token()}\n{hunk}",  # a commit message
        f"{hunk}after the hunk {token()}\n",
        f"--- a/x\n+++ b/x\n@@ -1 +1 @@ def f({token()}):\n-a\n+b\n",  # the line git shows
        f"diff --git a/{token()} b/x\nnew file mode 100644\n",
        f"--- a/x\n+++ b/x\n@@ -1,9 +1,9 @@\n a\n!not a diff line {token()}\n",  # counts that lie
        f"@@@ -1,2 -1,2 +1,2 @@@\n++{token()}\n",  # a merge's combined diff
        f"no diff at all {token()}",
    ):
        assert len(find_secrets_in_diff(patch)) == 1, patch


def test_a_key_block_in_a_diff():
    body = _pem().split("\n")
    patch = f"--- /dev/null\n+++ b/k\n@@ -0,0 +1,{len(body)} @@\n" + "\n".join(
        "+" + x for x in body
    )
    assert find_secrets_in_diff(patch) == [Finding("k", 1, "private key")]
    patch = f"--- a/k\n+++ /dev/null\n@@ -1,{len(body)} +0,0 @@\n" + "\n".join(
        "-" + x for x in body
    )
    assert find_secrets_in_diff(patch) == [Finding("k", 0, "private key", removed=True)]


# ---- time ----------------------------------------------------------------------------

NEAR = {
    "one letter": "a", "almost a token": "ghp_" + "a" * 35 + " ", "JWT starts": "eyJ",
    "JWT parts": "eyJaaaaaaaaaa.", "escaped starts": "\\neyJ", "percent starts": "%41eyJ",
    "key headers": "-----BEGIN PRIVATE" + " KEY-----", "words": "token", "newlines": "\n",
    "slack": "xoxb-aaaaaaaaaaaaaaaa", "slack web": "hooks.slack.com/services/T", "spaces": " ",
    "random": "aB3dE5gH", "random with a word": "aB3xE5gH1kL2mN4p token ", "dashes": "-",
    "anthropic": "sk-ant-", "slashes": "/",
    "addresses": "://a:bbbbbbbbbbbbbbbbbbbb", "digests": "sha512-", "x": "aB3!aB3!aB3!aB3!/",
}  # fmt: skip


@pytest.mark.parametrize("near", NEAR)
def test_five_megabytes_of_near_misses_take_linear_time(near):
    """Linear, by comparison: a machine under load makes any one time long."""

    def seconds(size: int) -> float:
        text = (NEAR[near] * (size // len(NEAR[near]) + 1))[:size]
        patch = f"--- a/x\n+++ b/x\n@@ -0,0 +1,{size} @@\n+" + text.replace("\n", "\n+")
        best = 1e9
        for _ in range(2):
            start = time.process_time()
            find_secrets(text, "x")
            find_secrets_in_diff(patch)
            best = min(best, time.process_time() - start)
        return best

    small, large = seconds(1_000_000), seconds(5_000_000)
    assert large < 12 * small + 0.5
    assert large < 15


def test_a_path_made_to_be_slow_is_answered_at_once():
    start = time.process_time()
    for path in ("a/" * 199 + "b", "." * 4000, "a" * 200_000, "*[" * 2000):
        secret_file(path)
        runs_later(path)
    assert time.process_time() - start < 5


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_a_token_in_a_file_saved_as_utf_16_is_found(encoding: str) -> None:
    """Older PowerShell writes such a file with `>`."""
    token = "ghp_" + "a1B2c3D4e5F6" * 3
    saved = f"caf\u00e9\r\nname = 1\r\nkey = {token}\r\n".encode(encoding)
    found = find_secrets(saved.decode("utf-8", "surrogateescape"), "notes.txt")
    assert [(one.file, one.line) for one in found] == [("notes.txt", 3)]
    plain = "nothing to see\r\nhere\r\n".encode(encoding)
    assert not find_secrets(plain.decode("utf-8", "surrogateescape"), "notes.txt")
