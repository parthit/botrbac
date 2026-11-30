"""Write docs/terminal-agent-setup.md from the template the website serves at
/terminal/setup.md, so the two never drift.

Run: uv run python scripts/terminal_agent_setup.py
     uv run python scripts/terminal_agent_setup.py --check   # exit 1 if the doc is out of date
"""

import argparse
import sys
from pathlib import Path

from scoped_drive_mcp.terminal.feature import setup_markdown

OUT = Path(__file__).resolve().parent.parent / "docs" / "terminal-agent-setup.md"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="write nothing; exit 1 if the doc differs"
    )
    args = parser.parse_args(argv)
    wanted = setup_markdown("https://botrbac.com")
    if args.check:
        if OUT.exists() and OUT.read_text(encoding="utf-8") == wanted:
            print(f"{OUT} is up to date")
            return 0
        print(f"{OUT} is out of date. Run: uv run python scripts/terminal_agent_setup.py")
        return 1
    OUT.write_text(wanted, encoding="utf-8")
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
