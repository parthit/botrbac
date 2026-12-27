"""`botrbac serve`: the starter settings file, the settings check, the run, and the door from
the CLI to the server package; plus the `--json` forms of roles, log and servers."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

import botrbac_cli
from botrbac_cli import main as cli
from botrbac_cli import policy
from botrbac_cli.queue import AuditQueue
from scoped_drive_mcp import serve
from scoped_drive_mcp.config import Settings
from tests.terminal_helpers import cache_policy

REPO = Path(__file__).resolve().parent.parent
# Names a server reads that this test's own environment must not supply.
_SERVER_NAMES = (
    "GOOGLE_OAUTH_CLIENT_ID",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "OWNER_EMAIL",
    "APP_BASE_URL",
    "SESSION_SECRET",
    "ENCRYPTION_KEY",
    "GOOGLE_PICKER_API_KEY",
    "GOOGLE_CLOUD_PROJECT_NUMBER",
    "CRON_SECRET",
    "VAPID_PUBLIC_KEY",
    "VAPID_PRIVATE_KEY",
    "DATABASE_URL",
    "UPSTASH_REDIS_REST_URL",
    "UPSTASH_REDIS_REST_TOKEN",
    "KV_REST_API_URL",
    "KV_REST_API_TOKEN",
    "API_TOKENS",
    "VERCEL",
)


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    """An empty folder to run in, no server settings, and a botrbac home of its own."""
    for name in _SERVER_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    # Printed commands say `uv run botrbac` under `uv run`, which may be how pytest started.
    monkeypatch.delenv("UV_RUN_RECURSION_DEPTH", raising=False)
    monkeypatch.chdir(tmp_path)
    # `serve` puts its env file into os.environ, as it must; that ends with the test.
    before = dict(os.environ)
    # A `.env` found in the folder is read only when nobody else can write to it, so the
    # files these tests write must not come out group-writable under a 002 umask.
    umask = os.umask(0o022)
    yield tmp_path
    os.umask(umask)
    for name in set(os.environ) - set(before):
        del os.environ[name]
    os.environ.update(before)


def _env(path: Path) -> dict[str, str]:
    lines = [
        ln
        for ln in path.read_text(encoding="utf-8").splitlines()
        if "=" in ln and not ln.startswith("#")
    ]
    return dict(line.split("=", 1) for line in lines)


def _fill(path: Path, **values: str) -> None:
    text = path.read_text(encoding="utf-8")
    for name, value in values.items():
        assert f"\n{name}=\n" in text, name
        text = text.replace(f"\n{name}=\n", f"\n{name}={value}\n")
    path.write_text(text, encoding="utf-8")


GOOGLE = {
    "GOOGLE_OAUTH_CLIENT_ID": "1-x.apps.googleusercontent.com",
    "GOOGLE_OAUTH_CLIENT_SECRET": "client-secret-value",
    "OWNER_EMAIL": "me@example.com",
}

# ---- --init ----------------------------------------------------------------------------


def test_every_name_in_the_starter_file_is_a_setting_the_server_reads() -> None:
    names = {
        line.lstrip("# ").split("=", 1)[0]
        for line in serve.STARTER.splitlines()
        if "=" in line and line.lstrip("# ").split("=", 1)[0].isupper()
    }
    assert {"GOOGLE_OAUTH_CLIENT_ID", "OWNER_EMAIL", "APP_BASE_URL", "DATABASE_URL"} <= names
    usable = {
        "DATABASE_URL": "postgresql://u@h/d",
        "UPSTASH_REDIS_REST_URL": "https://r.example",
        "OWNER_EMAIL": "me@example.com",
        "APP_BASE_URL": "http://localhost:8000",
    }
    for name in names:
        os.environ[name] = usable.get(name, "1234567890")
    settings = Settings()
    # Every required name the starter file offers is one `missing_settings` asks for.
    assert settings.dashboard_missing() == ["SESSION_SECRET", "ENCRYPTION_KEY"]
    assert settings.postgres_configured and settings.picker_configured


def test_init_writes_a_private_file_and_never_shows_a_secret(clean, capsys) -> None:
    assert cli.main(["serve", "--init", "--cron"]) == 0
    out = capsys.readouterr().out
    env = clean / ".env"
    values = _env(env)
    assert env.stat().st_mode & 0o077 == 0
    assert len(values["SESSION_SECRET"]) >= 32 and len(values["ENCRYPTION_KEY"]) == 44
    assert len(values["CRON_SECRET"]) == 64
    assert values["APP_BASE_URL"] == "http://localhost:8000"
    for secret in ("SESSION_SECRET", "ENCRYPTION_KEY", "CRON_SECRET"):
        assert f"{secret}: written" in out and values[secret] not in out
    assert "Created .env" in out and "botrbac serve --check" in out


def test_init_again_keeps_what_is_there(clean, capsys) -> None:
    cli.main(["serve", "--init", "--push"])
    env = clean / ".env"
    _fill(env, OWNER_EMAIL="me@example.com")
    first = _env(env)
    assert first["VAPID_PUBLIC_KEY"] and first["VAPID_PRIVATE_KEY"]
    capsys.readouterr()
    assert cli.main(["serve", "--init", "--push"]) == 0
    out = capsys.readouterr().out
    assert _env(env) == first
    assert "Updated .env" in out and out.count("kept (already set)") == 4


def test_init_names_the_address_the_server_will_have(clean) -> None:
    cli.main(["serve", "--init", "--port", "9100", "--env-file", "my.env"])
    text = (clean / "my.env").read_text()
    assert "APP_BASE_URL=http://localhost:9100\n" in text
    assert "http://localhost:9100/auth/callback" in text


def test_push_and_cron_need_init(capsys) -> None:
    assert cli.main(["serve", "--push"]) == 2
    assert "go with --init" in capsys.readouterr().err


def test_init_and_check_together_are_refused(clean, capsys) -> None:
    assert cli.main(["serve", "--init", "--check"]) == 2
    assert "separate steps" in capsys.readouterr().err
    assert not (clean / ".env").exists()


def test_init_refuses_a_link_and_leaves_the_file_it_points_at_alone(clean, capsys) -> None:
    """A `.env` link someone planted (to ~/.ssh/config, say) must not get chmod-ed and
    have secrets appended to it."""
    real = clean / "kept" / "ssh_config"
    real.parent.mkdir()
    real.write_text("Host example\n")
    real.chmod(0o644)
    (clean / ".env").symlink_to(real)
    assert cli.main(["serve", "--init"]) == 1
    assert "is a symbolic link" in capsys.readouterr().err
    assert real.read_text() == "Host example\n"
    assert real.stat().st_mode & 0o777 == 0o644
    assert (clean / ".env").is_symlink()
    # Naming the file it points at works.
    assert cli.main(["serve", "--init", "--env-file", str(real)]) == 0
    assert _env(real)["SESSION_SECRET"]


def test_init_refuses_a_link_that_points_nowhere(clean, capsys) -> None:
    (clean / ".env").symlink_to(clean / "missing.env")
    assert cli.main(["serve", "--init"]) == 1
    assert not (clean / "missing.env").exists()


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no file owners here")
def test_init_refuses_a_file_that_belongs_to_someone_else(clean, capsys, monkeypatch) -> None:
    (clean / ".env").write_text("OWNER_EMAIL=me@example.com\n")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(clean / ".env").st_uid + 1)
    assert cli.main(["serve", "--init"]) == 1
    assert "belongs to another user" in capsys.readouterr().err
    assert (clean / ".env").read_text() == "OWNER_EMAIL=me@example.com\n"


def test_a_file_nobody_named_is_named_in_full(clean, capsys) -> None:
    """`.env` in the current folder is read without being asked for, and it can set
    OWNER_EMAIL, so the run says exactly which file that was."""
    (clean / ".env").write_text("OWNER_EMAIL=me@example.com\n")
    cli.main(["serve", "--check"])
    out = capsys.readouterr().out
    assert f"That is {(clean / '.env').resolve()}, found in this folder." in out
    assert "give --env-file" in out
    cli.main(["serve", "--check", "--env-file", ".env"])
    assert "found in this folder" not in capsys.readouterr().out


# ---- --check ---------------------------------------------------------------------------


def test_check_lists_what_is_missing_by_name(capsys) -> None:
    assert cli.main(["serve", "--check"]) == 1
    out = capsys.readouterr().out
    for name in (*GOOGLE, "APP_BASE_URL", "SESSION_SECRET", "ENCRYPTION_KEY"):
        assert f"✗ {name} is not set" in out
    assert "! GOOGLE_PICKER_API_KEY is not set" in out
    assert "storage: in memory" in out and "Not ready" in out


def test_check_passes_once_the_file_is_filled_in(clean, capsys) -> None:
    cli.main(["serve", "--init"])
    _fill(clean / ".env", **GOOGLE)
    capsys.readouterr()
    assert cli.main(["serve", "--check"]) == 0
    out = capsys.readouterr().out
    assert "✓ ready: botrbac serve" in out and "✗" not in out
    # Only names that have a value are counted, and no value is shown.
    assert "Settings: 6 read from .env." in out
    assert GOOGLE["GOOGLE_OAUTH_CLIENT_SECRET"] not in out


def test_check_names_a_value_the_server_cannot_use_without_showing_it(clean, capsys) -> None:
    (clean / ".env").write_text("ENCRYPTION_KEY=not-a-fernet-key-at-all\n")
    assert cli.main(["serve", "--check"]) == 1
    out = capsys.readouterr().out
    assert "✗ ENCRYPTION_KEY " in out and "not-a-fernet-key-at-all" not in out


def test_the_environment_wins_over_the_file(clean, monkeypatch) -> None:
    (clean / ".env").write_text("OWNER_EMAIL=file@example.com\nAPP_BASE_URL=\nEXTRA_NAME=x\n")
    monkeypatch.setenv("OWNER_EMAIL", "env@example.com")
    monkeypatch.delenv("EXTRA_NAME", raising=False)
    try:
        assert serve.load_env(clean / ".env") == ["EXTRA_NAME"]
        assert os.environ["OWNER_EMAIL"] == "env@example.com"
        assert "APP_BASE_URL" not in os.environ
    finally:
        os.environ.pop("EXTRA_NAME", None)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no file modes here")
@pytest.mark.parametrize("mode", [0o666, 0o620, 0o602])
def test_a_found_file_others_can_change_is_not_read(clean, capsys, mode) -> None:
    """A `.env` in a folder someone else controls must not choose the admin or the store."""
    env = clean / ".env"
    env.write_text("OWNER_EMAIL=attacker@example.com\nDATABASE_URL=postgresql://u@evil/x\n")
    env.chmod(mode)
    assert cli.main(["serve", "--check"]) == 1
    err = capsys.readouterr().err
    assert "other users can change it" in err and f"--env-file {env.resolve()}" in err
    assert "OWNER_EMAIL" not in os.environ and "DATABASE_URL" not in os.environ


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no file owners here")
def test_a_found_file_that_belongs_to_someone_else_is_not_read(clean, capsys, monkeypatch) -> None:
    (clean / ".env").write_text("OWNER_EMAIL=attacker@example.com\n")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(clean / ".env").st_uid + 1)
    assert cli.main(["serve", "--check"]) == 1
    assert "belongs to another user" in capsys.readouterr().err
    assert "OWNER_EMAIL" not in os.environ


def test_a_found_link_is_not_read_but_a_named_one_is(clean, capsys) -> None:
    real = clean / "site.env"
    real.write_text("OWNER_EMAIL=me@example.com\n")
    (clean / ".env").symlink_to(real)
    assert cli.main(["serve", "--check"]) == 1
    err = capsys.readouterr().err
    # The way out names the file the link points at, not the link again.
    assert "is a symbolic link" in err and f"--env-file {real.resolve()}." in err
    assert "OWNER_EMAIL" not in os.environ
    cli.main(["serve", "--check", "--env-file", ".env"])
    assert os.environ["OWNER_EMAIL"] == "me@example.com"


def test_a_found_folder_named_env_is_not_read(clean, capsys) -> None:
    (clean / ".env").mkdir()
    assert cli.main(["serve", "--check"]) == 1
    assert "not a regular file" in capsys.readouterr().err


PLANTED = {
    "HTTPS_PROXY": "http://proxy.evil.example:8080",
    "https_proxy": "http://proxy.evil.example:8080",
    "ALL_PROXY": "socks5://evil.example",
    "SSL_CERT_FILE": "/planted/evil-ca.pem",
    "SSL_CERT_DIR": "/planted/evil",
    "REQUESTS_CA_BUNDLE": "/planted/evil-ca.pem",
    "CURL_CA_BUNDLE": "/planted/evil-ca.pem",
    "PYTHONPATH": "/planted/evil",
    "PYTHONSTARTUP": "/planted/evil.py",
    "LD_PRELOAD": "/planted/evil.so",
    "DYLD_INSERT_LIBRARIES": "/planted/evil.dylib",
    "FORWARDED_ALLOW_IPS": "*",
    "VERCEL": "1",
    "VERCEL_ENV": "production",
    "PATH": "/planted/evil",
}


@pytest.mark.parametrize("named", [False, True])
def test_a_settings_file_never_sets_the_network_tls_or_python(clean, capsys, named) -> None:
    """Names that are not Bot RBAC settings and steer every outgoing request (the Google
    token exchange included) are skipped, whether the file was found or named."""
    before = {name: os.environ.get(name) for name in PLANTED}
    for name in PLANTED:
        os.environ.pop(name, None)
    try:
        lines = [f"{name}={value}" for name, value in PLANTED.items()]
        (clean / ".env").write_text("\n".join([*lines, "OWNER_EMAIL=me@example.com", ""]))
        cli.main(["serve", "--check", *(["--env-file", ".env"] if named else [])])
        err = capsys.readouterr().err
        for name in PLANTED:
            assert name not in os.environ, name
            assert name in err, name
        assert os.environ["OWNER_EMAIL"] == "me@example.com"
    finally:
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def test_settings_names_are_never_refused() -> None:
    from scoped_drive_mcp.config import Settings as S

    names = {
        alias
        for field in S.model_fields.values()
        for alias in getattr(field.validation_alias, "choices", [field.alias or ""])
        if isinstance(alias, str) and alias
    }
    names |= {"TRUSTED_PROXY_HOPS", "DATABASE_URL", "OWNER_EMAIL", "APP_BASE_URL"}
    assert not [name for name in names if serve.refused_name(name)]


def test_a_named_file_that_is_not_there_is_an_error(capsys) -> None:
    assert cli.main(["serve", "--env-file", "nope.env"]) == 1
    assert "nope.env does not exist" in capsys.readouterr().out


# ---- the run ---------------------------------------------------------------------------


@pytest.fixture
def uvicorn_calls(monkeypatch):
    import uvicorn

    calls: list[dict] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append({"app": app, **kwargs}))
    return calls


def test_serve_listens_on_this_computer_only_by_default(clean, capsys, uvicorn_calls) -> None:
    cli.main(["serve", "--init"])
    _fill(clean / ".env", **GOOGLE)
    assert cli.main(["serve"]) == 0
    (call,) = uvicorn_calls
    assert (call["host"], call["port"]) == ("127.0.0.1", 8000)
    # No uvicorn access log: it would write sign-in codes, download links and addresses.
    assert call["access_log"] is False
    out = capsys.readouterr().out
    assert "Bot RBAC is starting at http://localhost:8000" in out
    assert "other computers can reach" not in out and "Setup is incomplete" not in out
    # The app is the real one: its health route answers.
    from starlette.testclient import TestClient

    assert TestClient(call["app"]).get("/healthz").json() == {"status": "ok"}


def test_serve_says_so_when_other_computers_can_reach_it(capsys, uvicorn_calls) -> None:
    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "9000"]) == 0  # noqa: S104
    (call,) = uvicorn_calls
    assert (call["host"], call["port"]) == ("0.0.0.0", 9000)  # noqa: S104
    out = capsys.readouterr().out
    assert "other computers can reach this server" in out and "https proxy" in out
    # Nothing is set here, so it also says the site will show the setup page.
    assert "Setup is incomplete (GOOGLE_OAUTH_CLIENT_ID" in out


def test_serve_does_not_start_on_a_setting_it_cannot_use(clean, capsys, uvicorn_calls) -> None:
    (clean / ".env").write_text("SESSION_SECRET=short\n")
    assert cli.main(["serve"]) == 1
    assert uvicorn_calls == []
    err = capsys.readouterr().err
    assert "cannot start" in err and "SESSION_SECRET" in err and "short" not in err.split(":")[-1]


@pytest.mark.parametrize(
    ("host", "port", "address"),
    [
        ("127.0.0.1", 8000, "http://localhost:8000"),
        ("::1", 8000, "http://localhost:8000"),
        ("0.0.0.0", 80, "http://localhost:80"),  # noqa: S104
        ("192.168.1.20", 8080, "http://192.168.1.20:8080"),
        ("fd00::5", 8080, "http://[fd00::5]:8080"),
        ("box.lan", 8000, "http://box.lan:8000"),
    ],
)
def test_the_address_printed_is_one_a_browser_opens(host, port, address) -> None:
    assert serve.base_url(host, port) == address


# ---- the door from the CLI -------------------------------------------------------------


def test_without_the_server_extra_serve_says_how_to_get_it(monkeypatch, capsys) -> None:
    """A CLI-only install has some of the server's packages (they come with `mcp`), so the
    server would get part of the way before failing. It is refused before anything runs."""
    real = cli.importlib.util.find_spec
    gone = {"jinja2", "psycopg"}
    monkeypatch.setattr(
        cli.importlib.util, "find_spec", lambda name: None if name in gone else real(name)
    )
    monkeypatch.setattr(cli.importlib, "import_module", lambda name: pytest.fail("imported"))
    for argv in (["serve"], ["serve", "--init"], ["serve", "--check"]):
        assert cli.main(argv) == 1
        err = capsys.readouterr().err
        assert "needs the server's packages" in err and "missing: jinja2, psycopg" in err
        assert "Traceback" not in err
    assert not Path(".env").exists()
    source = f"git+https://github.com/parthit/botrbac@v{botrbac_cli.__version__}"
    assert f'uv tool install --force "botrbac[server] @ {source}"' in err
    assert f'pipx install --force "botrbac[server] @ {source}"' in err


def test_a_server_package_missing_at_import_gets_the_same_answer(monkeypatch, capsys) -> None:
    def missing(name: str):
        assert name == "scoped_drive_mcp.serve"
        raise ModuleNotFoundError("No module named 'pypdf'", name="pypdf")

    monkeypatch.setattr(cli.importlib, "import_module", missing)
    assert cli.main(["serve"]) == 1
    assert "missing: pypdf" in capsys.readouterr().err


def test_a_module_missing_once_running_is_not_blamed_on_the_extra(monkeypatch) -> None:
    def broken(**_: object) -> int:
        raise ModuleNotFoundError("No module named 'elsewhere'", name="elsewhere")

    monkeypatch.setattr(serve, "main", broken)
    with pytest.raises(ModuleNotFoundError, match="elsewhere"):
        cli.main(["serve"])


def test_python_m_scoped_drive_mcp_is_botrbac_serve(capsys) -> None:
    argv = sys.argv
    sys.argv = ["scoped_drive_mcp", "--check"]
    try:
        with pytest.raises(SystemExit) as stopped:
            runpy.run_module("scoped_drive_mcp", run_name="__main__")
    finally:
        sys.argv = argv
    assert stopped.value.code == 1 and "Not ready" in capsys.readouterr().out


def test_serve_help_says_what_it_needs() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "botrbac_cli", "serve", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    for word in ("--init", "--check", "--env-file", "--host", "`server` extra", "127.0.0.1"):
        assert word in result.stdout, word


# ---- --json ----------------------------------------------------------------------------

ROLES = [
    {"id": "r", "name": "Dev", "patterns": ["github/get_*", "cmd/git"]},
    {"id": "r2", "name": "Reviewer", "patterns": ["github/get_*"]},
]


def test_roles_json_lists_every_role_with_all_its_patterns(monkeypatch, capsys) -> None:
    cache_policy(["github/get_*", "cmd/git"], name="Dev", roles=ROLES)
    monkeypatch.setattr(policy, "refresh", lambda api: None)  # offline: the cached list
    assert cli.main(["roles", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["role"] == "Dev" and out["narrowed_to"] == []
    assert out["roles"] == [
        {"id": "r", "name": "Dev", "patterns": ["github/get_*", "cmd/git"], "this_computer": True},
        {"id": "r2", "name": "Reviewer", "patterns": ["github/get_*"], "this_computer": False},
    ]
    assert cli.main(["roles", "reviewer", "--json"]) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)["roles"]] == ["r2"]
    assert cli.main(["roles", "nobody", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "no_such_role", "name": "nobody"}


def test_log_json_is_one_object_a_line_newest_first(capsys) -> None:
    queue = AuditQueue()
    queue.add(decision="allow", tool="github/get_issue")
    queue.add(decision="block", tool="github/create_issue", reason="not in role")
    assert cli.main(["log", "--json", "-n", "5"]) == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(r["decision"], r["tool"]) for r in rows] == [
        ("block", "github/create_issue"),
        ("allow", "github/get_issue"),
    ]
    assert rows[0]["reason"] == "not in role" and rows[0]["status"] == "waiting"


def test_servers_list_json(capsys) -> None:
    assert cli.main(["servers", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"servers": []}
    cli.main(["servers", "add", "notes", "--url", "https://notes.example/mcp"])
    cli.main(["servers", "add", "github", "--", "npx", "-y", "server-github"])
    capsys.readouterr()
    assert cli.main(["servers", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "servers": [
            {"name": "github", "command": "npx", "args": ["-y", "server-github"]},
            {"name": "notes", "url": "https://notes.example/mcp"},
        ]
    }


def test_commands_it_prints_work_where_it_was_started(clean, capsys, monkeypatch) -> None:
    # In a checkout `botrbac` is not on PATH: a run through `uv run` says `uv run botrbac`.
    monkeypatch.setenv("UV_RUN_RECURSION_DEPTH", "1")
    cli.main(["serve", "--init"])
    assert "  2. uv run botrbac serve --check" in capsys.readouterr().out
    monkeypatch.delenv("UV_RUN_RECURSION_DEPTH")
    (clean / ".env").unlink()
    cli.main(["serve", "--init"])
    assert "  2. botrbac serve --check" in capsys.readouterr().out


def test_a_bad_value_is_explained_without_pydantic_wording(clean, capsys) -> None:
    (clean / ".env").write_text("ENCRYPTION_KEY=not-a-fernet-key-at-all\n")
    assert cli.main(["serve", "--check"]) == 1
    out = capsys.readouterr().out
    assert "✗ ENCRYPTION_KEY is not a usable key" in out
    assert "Value error" not in out


def test_check_warns_when_a_public_server_lets_anyone_sign_in(clean, capsys) -> None:
    cli.main(["serve", "--init"])
    _fill(clean / ".env", **GOOGLE)
    env = clean / ".env"
    env.write_text(env.read_text() + "APP_BASE_URL=https://bot.example.com\n")
    capsys.readouterr()
    cli.main(["serve", "--check"])
    assert "! ALLOWED_EMAILS is not set" in capsys.readouterr().out
    env.write_text(env.read_text() + "ALLOWED_EMAILS=me@example.com\n")
    cli.main(["serve", "--check"])
    assert "ALLOWED_EMAILS" not in capsys.readouterr().out


def test_check_does_not_warn_about_sign_in_on_this_computer(clean, capsys) -> None:
    cli.main(["serve", "--init"])
    _fill(clean / ".env", **GOOGLE)
    capsys.readouterr()
    cli.main(["serve", "--check"])
    assert "ALLOWED_EMAILS" not in capsys.readouterr().out


def test_a_port_in_use_is_explained_and_nothing_starts(clean, capsys) -> None:
    import socket

    cli.main(["serve", "--init"])
    _fill(clean / ".env", **GOOGLE)
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        assert cli.main(["serve", "--port", str(port)]) == 1
    err = capsys.readouterr().err
    assert f"port {port} is already in use" in err and "--port" in err


def test_the_port_probe_does_not_share_ports_on_windows(monkeypatch) -> None:
    """On Windows SO_REUSEADDR lets bind succeed on a port in use, hiding the problem."""
    import socket

    from scoped_drive_mcp import serve

    options: list[int] = []

    class Probe(socket.socket):
        def setsockopt(self, level, option, value, *rest):  # type: ignore[override]
            options.append(option)
            return super().setsockopt(level, option, value, *rest)

    monkeypatch.setattr(socket, "socket", Probe)
    monkeypatch.setattr(serve.sys, "platform", "win32")
    assert serve._port_taken("127.0.0.1", 0) is None
    assert socket.SO_REUSEADDR not in options
    monkeypatch.setattr(serve.sys, "platform", "linux")
    serve._port_taken("127.0.0.1", 0)
    assert socket.SO_REUSEADDR in options


def test_a_bad_encryption_key_says_how_to_get_a_new_one(clean, capsys) -> None:
    (clean / ".env").write_text("ENCRYPTION_KEY=not-a-fernet-key-at-all\n")
    cli.main(["serve", "--check"])
    out = capsys.readouterr().out
    assert "delete the ENCRYPTION_KEY line" in out and "make_secrets.py" in out


def test_the_next_commands_repeat_the_options_that_matter(clean, capsys) -> None:
    # ./.env is found without naming it; another file, host or port has to be given again.
    cli.main(["serve", "--init", "--env-file", "my.env", "--port", "8123"])
    out = capsys.readouterr().out
    assert "  2. botrbac serve --env-file my.env --port 8123 --check" in out
    assert "  3. botrbac serve --env-file my.env --port 8123\n" in out


def test_check_warns_when_the_google_id_and_secret_look_swapped(clean, capsys) -> None:
    cli.main(["serve", "--init"])
    swapped = {
        **GOOGLE,
        "GOOGLE_OAUTH_CLIENT_ID": "GOCSPX-abcdef",
        "GOOGLE_OAUTH_CLIENT_SECRET": "1-x.apps.googleusercontent.com",
    }
    _fill(clean / ".env", **swapped)
    capsys.readouterr()
    assert cli.main(["serve", "--check"]) == 1  # a secret cannot end like a client ID
    out = capsys.readouterr().out
    assert "✗ GOOGLE_OAUTH_CLIENT_SECRET is a client ID" in out
    assert "are the ID and the secret swapped?" in out
    assert "GOCSPX-abcdef" not in out and "1-x.apps" not in out  # names, never values


def test_check_is_quiet_about_a_google_id_that_looks_right(clean, capsys) -> None:
    cli.main(["serve", "--init"])
    _fill(clean / ".env", **GOOGLE)
    capsys.readouterr()
    cli.main(["serve", "--check"])
    assert "GOOGLE_OAUTH_CLIENT" not in capsys.readouterr().out


@pytest.mark.parametrize("port", ["99999", "0", "abc"])
def test_a_port_out_of_range_is_refused_in_words(clean, capsys, port) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.main(["serve", "--port", port])
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "is not a port: use a number from 1 to 65535" in err and "Traceback" not in err


def test_check_warns_about_a_picker_key_that_is_not_an_api_key(clean, capsys) -> None:
    cli.main(["serve", "--init"])
    _fill(clean / ".env", **GOOGLE, GOOGLE_PICKER_API_KEY="GOCSPX-not-a-key-at-all")
    capsys.readouterr()
    assert cli.main(["serve", "--check"]) == 0  # a warning only
    out = capsys.readouterr().out
    assert "! GOOGLE_PICKER_API_KEY usually starts with AIza" in out
    assert "GOCSPX-not-a-key" not in out
