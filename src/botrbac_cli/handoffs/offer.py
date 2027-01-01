"""When Claude Code stops because its usage limit is reached: offer the handoff.

Claude Code documents one hook for this, `StopFailure`, with the kind of error as its matcher
(https://code.claude.com/docs/en/hooks). It takes no answer from the hook except an escape code
for the terminal, so the offer is a notification with the command to type.

Only where the person turned on "Send without asking" for one receiver does anything leave by
itself. The hook does not know: it starts `botrbac handoff create --auto`, which asks the
website and sends nothing when no receiver is named, when there is a secret in the work, or when
the same work went before. `rate_limit` is also what a short "too many requests" is called, so
that is started only when the error's words speak of a usage limit.
"""

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .. import provenance, state
from ..coverage import installed_command

EVENT = "StopFailure"
_LIMIT = re.compile(
    r"(?i)(?:usage|session|weekly|daily|monthly|plan|spend\w*|\d+[- ]hour) limit"
    r"|(?:hit|reached) your\b.{0,30}\blimit|out of (?:credits|tokens|extra usage)"
    r"|credit balance"
)
OFFER = "To hand this work over: botrbac handoff create --to NAME"


def usage_limit(payload: dict[str, Any]) -> bool:
    """Does the error say that the plan's usage is used up, and not only "slow down"?"""
    if payload.get("error") == "billing_error":
        return True
    said = (payload.get("error_details"), payload.get("last_assistant_message"))
    return any(isinstance(text, str) and _LIMIT.search(text[:4000]) for text in said)


def _in_project(cwd: str | None) -> bool:
    folder = Path(cwd) if cwd else None
    return folder is not None and any((p / ".git").exists() for p in (folder, *folder.parents))


def quietly(payload: Any) -> int:
    """Exit 0 whatever happens: the turn is over, and there is nothing to refuse."""
    try:
        cwd = provenance.clean_cwd(payload.get("cwd"))
        if payload.get("error") not in ("rate_limit", "billing_error") or not _in_project(cwd):
            return 0
        if not state.read_json("credentials.json"):
            return 0
        print(json.dumps({"terminalSequence": f"\x1b]777;notify;Bot RBAC;{OFFER}\x07"}))
        if not usage_limit(payload):
            return 0
        subprocess.Popen(  # noqa: S603 - botrbac itself, with fixed words
            [*installed_command(), "handoff", "create", "--auto"],
            cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )  # fmt: skip
    except Exception as exc:  # noqa: BLE001 - said below; nothing depends on it
        print(f"botrbac: could not offer a handoff: {type(exc).__name__}", file=sys.stderr)
    return 0
