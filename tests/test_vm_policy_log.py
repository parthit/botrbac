"""`botrbac vm policy log`: recent denials from the sandbox's audit folder."""

import json
import time

import pytest

from botrbac_cli.main import main
from botrbac_cli.sandbox import vmlog


@pytest.fixture
def audit(tmp_path):
    folder = tmp_path / "audit"
    folder.mkdir()
    now = time.time()
    rows = [
        {"op": "lookup", "path": ".env", "decision": "deny", "reason": "hidden by fs/deny:**/.env",
         "ts": now - 7200},
        {"op": "open", "path": "README.md", "decision": "deny", "reason": "read-only: read by …",
         "ts": now - 60},
        {"op": "create", "path": "src/new.py", "decision": "allow", "ts": now - 30},
        {"op": "lookup", "path": "secrets/\x1b[31mkey", "decision": "deny", "ts": now - 10},
        {"op": "suppressed", "count": 12, "decision": "-", "ts": now - 5},
    ]  # fmt: skip
    text = "".join(json.dumps(r) + "\n" for r in rows) + "not json\n[1, 2]\n\n"
    (folder / "fs-audit.jsonl").write_text(text)
    (folder / "fs.log").write_text("not read\n")
    return folder


def log(audit, *extra):
    return main(["vm", "policy", "log", "--audit-dir", str(audit), *extra])


def test_shows_recent_denials_by_default(audit, capsys):
    assert log(audit) == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 3
    assert "deny" in lines[0] and ".env" in lines[0] and "hidden by fs/deny:**/.env" in lines[0]
    assert "src/new.py" not in captured.out
    assert "3 denials" in captured.err
    assert "2 unreadable lines skipped" in captured.err


def test_never_prints_control_characters(audit, capsys):
    assert log(audit) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out
    assert "secrets/?[31mkey" in out


def test_filters(audit, capsys):
    assert log(audit, "--since", "1h") == 0
    out = capsys.readouterr().out
    assert ".env" not in out and "README.md" in out
    assert log(audit, "--op", "open,create", "--decision", "any") == 0
    out = capsys.readouterr().out
    assert "README.md" in out and "src/new.py" in out and ".env" not in out
    assert log(audit, "--decision", "allow") == 0
    assert capsys.readouterr().out.count("\n") == 1
    assert log(audit, "--path", "secrets/*") == 0
    assert capsys.readouterr().out.count("\n") == 1
    assert log(audit, "--decision", "any") == 0
    assert "12 rows not kept (rate limit)" in capsys.readouterr().out


def test_limit_keeps_the_latest(audit, capsys):
    assert log(audit, "-n", "1") == 0
    captured = capsys.readouterr()
    assert captured.out.count("\n") == 1 and "secrets" in captured.out
    assert "the latest of 3" in captured.err


def test_json_lines(audit, capsys):
    assert log(audit, "--json", "--op", "lookup") == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [r["path"] for r in rows] == [".env", "secrets/\x1b[31mkey"]
    assert all(r["decision"] == "deny" and r["file"] == "fs-audit.jsonl" for r in rows)


def test_since_forms():
    now = 1_000_000.0
    assert vmlog.parse_since("10m", now) == now - 600
    assert vmlog.parse_since("2h", now) == now - 7200
    assert vmlog.parse_since("1w", now) == now - 7 * 86400
    assert vmlog.parse_since("2026-12-01T09:00+00:00") == 1796115600.0
    with pytest.raises(ValueError):
        vmlog.parse_since("yesterday")


def test_errors(tmp_path, capsys):
    assert main(["vm", "policy", "log", "--audit-dir", str(tmp_path / "none")]) == 1
    assert "No audit folder" in capsys.readouterr().err
    assert main(["vm", "policy", "log", "--audit-dir", str(tmp_path), "--since", "x"]) == 2
