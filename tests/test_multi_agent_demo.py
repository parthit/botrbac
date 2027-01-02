"""The multi-agent demo denies over-permission and finishes the review-fix-deploy path."""

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
RUN = REPO / "examples" / "multi-agent-demo" / "run.py"


def test_multi_agent_demo_denies_over_permission_and_succeeds() -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(RUN)],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert "Demo passed." in result.stdout
    assert "DENIED   reviewer  role=Reviewer  claude-code/Edit" in result.stdout
    assert "DENIED   reviewer  role=Reviewer  claude-code/Bash" in result.stdout
    assert "DENIED   fixer  role=Fixer  claude-code/Bash (./deploy)" in result.stdout
    assert "DENIED   deployer  role=Deployer  claude-code/Edit" in result.stdout
    assert "DENIED   subagent  role=Reviewer  claude-code/Edit" in result.stdout
    assert "DENIED   wants_deploy  role=Deployer  claude-code/Bash (./deploy)" in result.stdout
    assert "access_required" in result.stdout
    assert "permission_denied" in result.stdout
    assert "tests passed" in result.stdout
    assert "deployed" in result.stdout
