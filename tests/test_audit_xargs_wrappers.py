"""xargs adds its input as words, so a wrapper after it (xargs, env, nice, sudo...) can be
handed a program the role never allowed. Each of these ran `rm` in real bash."""

import pytest

from botrbac_cli.check import check
from tests.test_terminal_commands import _bash, _role, home  # noqa: F401


@pytest.mark.parametrize(
    ("role", "cmd"),
    [
        (["claude-code/Bash", "cmd/xargs"], "xargs xargs <<< 'rm victim'"),
        (["claude-code/Bash", "cmd/xargs", "cmd/env"], "xargs env <<< 'rm victim'"),
        (["claude-code/Bash", "cmd/xargs", "cmd/ls"], "xargs -I ls xargs ls victim <<< rm"),
        (
            ["claude-code/Bash", "cmd/xargs", "cmd/ls", "cmd/env"],
            "xargs -I ls env ls victim <<< rm",
        ),
    ],
)
def test_a_wrapper_under_xargs_is_refused(home, role: list[str], cmd: str) -> None:  # noqa: F811
    _role(role)
    allowed, _why = check("claude-code", _bash(cmd), None, False)
    assert not allowed


def test_xargs_with_a_plain_program_still_runs(home) -> None:  # noqa: F811
    _role(["claude-code/Bash", "cmd/xargs", "cmd/ls"])
    assert check("claude-code", _bash("xargs ls <<< ."), None, False)[0]
