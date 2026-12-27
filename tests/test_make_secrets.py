"""scripts/make_secrets.py --write-env: secrets go into the file, never to the screen."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "make_secrets.py"


def _load():
    spec = importlib.util.spec_from_file_location("make_secrets", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _env(path: Path) -> dict[str, str]:
    pairs = (
        line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line
    )
    return {name: value for name, value in pairs}


def test_write_env_fills_empty_names_and_prints_no_secret(tmp_path, capsys) -> None:
    env = tmp_path / ".env"
    env.write_text("# comment\nOWNER_EMAIL=a@example.com\nSESSION_SECRET=\nENCRYPTION_KEY=\n")
    _load().main(["--write-env", str(env)])
    out = capsys.readouterr().out
    values = _env(env)
    assert len(values["SESSION_SECRET"]) >= 32 and len(values["ENCRYPTION_KEY"]) == 44
    assert values["OWNER_EMAIL"] == "a@example.com" and "# comment" in env.read_text()
    assert out == "SESSION_SECRET: written\nENCRYPTION_KEY: written\n"
    assert values["SESSION_SECRET"] not in out and values["ENCRYPTION_KEY"] not in out
    assert env.stat().st_mode & 0o077 == 0


def test_write_env_keeps_existing_values_on_a_second_run(tmp_path, capsys) -> None:
    env = tmp_path / ".env"
    module = _load()
    module.main(["--write-env", str(env)])  # the file does not exist yet: both are added
    first = _env(env)
    capsys.readouterr()
    module.main(["--write-env", str(env)])
    assert _env(env) == first
    assert capsys.readouterr().out.count("kept (already set)") == 2


def test_without_the_flag_both_lines_are_printed(capsys) -> None:
    _load().main([])
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("SESSION_SECRET=") and out[1].startswith("ENCRYPTION_KEY=")


def test_a_new_file_is_created_private_whatever_the_umask(tmp_path) -> None:
    import os

    env = tmp_path / "new.env"
    old = os.umask(0)  # the loosest umask: the mode must come from the open call
    try:
        _load().write_env(env, {"SESSION_SECRET": "s"})
    finally:
        os.umask(old)
    assert env.stat().st_mode & 0o777 == 0o600


def test_an_existing_loose_file_is_tightened(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("SESSION_SECRET=\n")
    env.chmod(0o644)
    _load().write_env(env, {"SESSION_SECRET": "s"})
    assert env.stat().st_mode & 0o777 == 0o600


def test_export_lines_are_the_same_variable(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("export SESSION_SECRET=already\nexport ENCRYPTION_KEY=\n")
    done = _load().write_env(env, {"SESSION_SECRET": "new", "ENCRYPTION_KEY": "key"})
    assert done == {"SESSION_SECRET": "kept", "ENCRYPTION_KEY": "written"}
    assert env.read_text() == "export SESSION_SECRET=already\nexport ENCRYPTION_KEY=key\n"


def test_a_comment_only_value_is_not_a_value(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("SESSION_SECRET= # fill me\nENCRYPTION_KEY=''\n")
    done = _load().write_env(env, {"SESSION_SECRET": "new", "ENCRYPTION_KEY": "key"})
    assert done == {"SESSION_SECRET": "written", "ENCRYPTION_KEY": "written"}
    assert env.read_text() == "SESSION_SECRET=new\nENCRYPTION_KEY=key\n"


def test_a_failed_write_leaves_the_old_file_whole(tmp_path, monkeypatch) -> None:
    """The new content goes to a temp file first: if moving it into place fails, the
    file that was there is untouched and no temp file with secrets is left behind."""
    import os

    import pytest

    env = tmp_path / ".env"
    env.write_text("OWNER_EMAIL=a@example.com\nSESSION_SECRET=\n")

    def refuse(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError, match="disk full"):
        _load().write_env(env, {"SESSION_SECRET": "s3cret"})
    assert env.read_text() == "OWNER_EMAIL=a@example.com\nSESSION_SECRET=\n"
    assert [p.name for p in tmp_path.iterdir()] == [".env"]


def test_push_writes_a_vapid_pair_once_and_never_half_of_one(tmp_path, capsys) -> None:
    from scoped_drive_mcp.webpush import VapidKeys

    env = tmp_path / ".env"
    _load().main(["--push", "--write-env", str(env)])
    values = _env(env)
    VapidKeys(values["VAPID_PUBLIC_KEY"], values["VAPID_PRIVATE_KEY"], "mailto:a@example.com")
    assert values["VAPID_PRIVATE_KEY"] not in capsys.readouterr().out
    # One half already set: both are kept, so the pair still matches.
    env.write_text(f"VAPID_PUBLIC_KEY={values['VAPID_PUBLIC_KEY']}\nVAPID_PRIVATE_KEY=\n")
    _load().main(["--push", "--write-env", str(env)])
    assert _env(env)["VAPID_PRIVATE_KEY"] == ""
    assert "VAPID_PRIVATE_KEY: kept" in capsys.readouterr().out


def test_write_env_refuses_a_link_and_leaves_its_target_alone(tmp_path) -> None:
    """Red-team S4: a planted `.env -> ~/.ssh/config` must not be chmod-ed or get secrets."""
    import pytest

    from scoped_drive_mcp.envfile import write_env

    victim = tmp_path / "ssh_config"
    victim.write_text("Host example\n")
    victim.chmod(0o644)
    env = tmp_path / ".env"
    env.symlink_to(victim)
    with pytest.raises(ValueError, match="symbolic link"):
        write_env(env, {"SESSION_SECRET": "s3cret"})
    assert victim.read_text() == "Host example\n" and victim.stat().st_mode & 0o777 == 0o644
    dangling = tmp_path / "other.env"
    dangling.symlink_to(tmp_path / "nowhere")
    with pytest.raises(ValueError, match="symbolic link"):
        write_env(dangling, {"SESSION_SECRET": "s3cret"})
    assert not (tmp_path / "nowhere").exists()


def test_write_env_refuses_a_file_that_belongs_to_someone_else(tmp_path, monkeypatch) -> None:
    import os

    import pytest

    from scoped_drive_mcp.envfile import write_env

    if not hasattr(os, "getuid"):
        pytest.skip("no file owners here")
    env = tmp_path / ".env"
    env.write_text("SESSION_SECRET=\n")
    env.chmod(0o644)
    monkeypatch.setattr(os, "getuid", lambda: env.stat().st_uid + 1)
    with pytest.raises(ValueError, match="belongs to another user"):
        write_env(env, {"SESSION_SECRET": "s3cret"})
    assert env.read_text() == "SESSION_SECRET=\n" and env.stat().st_mode & 0o777 == 0o644


def test_write_env_refuses_something_that_is_not_a_file(tmp_path) -> None:
    import pytest

    from scoped_drive_mcp.envfile import write_env

    (tmp_path / ".env").mkdir()
    with pytest.raises(ValueError, match="not a regular file"):
        write_env(tmp_path / ".env", {"SESSION_SECRET": "s3cret"})
