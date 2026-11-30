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
    pairs = (line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)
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
