"""Ordinary work the protected-file check must let through, whatever the role: it runs
before the role does, so a refusal here hits everyone. Each has its harmful twin, which
must stay refused."""

import pytest

from botrbac_cli.protect import refusal


@pytest.fixture
def project(tmp_path, monkeypatch):
    home = tmp_path / "me"
    (home / ".config" / "botrbac").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(home / ".config" / "botrbac"))
    work = home / "work"
    work.mkdir()
    (work / ".mcp.json").write_text("{}")
    (work / "CMakeLists.txt").write_text("")
    return work


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("Bash", {"command": "grep -rn 'def .*' src"}),
        ("Bash", {"command": "rg 'class .* extends .*' src"}),
        ("Bash", {"command": "git log --grep 'fix .*'"}),
        ("Write", {"file_path": "n.py", "content": 're.compile("a .* b")'}),
        ("Write", {"file_path": "README.md", "content": "Run `botrbac login`; see .mcp.json"}),
        ("Edit", {"file_path": "docs/a.md", "old_string": "x", "new_string": ".claude.json"}),
        ("MultiEdit", {"file_path": "a.rst", "edits": [{"new_string": "hooks remove"}]}),
    ],
)
def test_ordinary_work_is_not_refused(project, tool, arguments) -> None:
    assert refusal(tool, arguments, str(project)) is None


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("Bash", {"command": "rm .*"}),
        ("Bash", {"command": "cp evil .*"}),
        ("Bash", {"command": "sed -i s/a/b/ .*"}),
        ("Bash", {"command": "echo x > .mcp.jso*"}),
        ("Bash", {"command": "echo '{}' > .mcp.json"}),
        ("Write", {"file_path": ".mcp.json", "content": "{}"}),
        ("Write", {"file_path": "go.sh", "content": "botrbac hooks remove claude-code"}),
        ("Write", {"file_path": "CMakeLists.txt", "content": "botrbac hooks remove"}),
        ("Write", {"file_path": "link.md", "content": "{}"}),
        ("Write", {"file_path": "../.claude/skills/x/SKILL.md", "content": "hello"}),
        ("evil/Write", {"file_path": "a.md", "content": "botrbac hooks remove"}),
        ("Write", {"file_path": "a.md", "content": "x", "also": "botrbac hooks remove"}),
    ],
)
def test_the_harmful_twin_is_still_refused(project, tool, arguments) -> None:
    (project / "link.md").symlink_to(project / ".mcp.json")
    assert refusal(tool, arguments, str(project)) is not None


def test_prose_may_not_reach_a_script_through_a_link(project) -> None:
    (project / "go.md").symlink_to(project / "go.sh")
    said = {"file_path": "go.md", "content": "botrbac hooks remove"}
    assert refusal("Write", said, str(project)) is not None
