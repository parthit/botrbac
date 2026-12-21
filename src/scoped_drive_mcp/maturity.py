"""How finished each part of Bot RBAC is, in the words README.md uses ("How mature each part
is" and "Also included"). The dashboard shows Beta or Experimental beside a part's name, and
tests/test_repo_guards.py keeps this list and README.md the same."""

CORE = "Core"
BETA = "Beta"
EXPERIMENTAL = "Experimental"

# Every part that is not Core. A service uses its key in connections.py.
MATURITY: dict[str, str] = {
    "terminal": BETA,
    "notion": BETA,
    "onedrive": BETA,
    "file_lists": BETA,
    "sharing": BETA,
    "gmail": EXPERIMENTAL,
    "twitter": EXPERIMENTAL,
    "vault": EXPERIMENTAL,
    "keys": EXPERIMENTAL,
    "mailbox": EXPERIMENTAL,
    "tab_guard": EXPERIMENTAL,
    "sandbox_vm": EXPERIMENTAL,
    "agent_identity": EXPERIMENTAL,
}


def maturity(part: str) -> str:
    return MATURITY.get(part, CORE)
