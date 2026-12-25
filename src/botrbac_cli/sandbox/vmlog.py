"""`botrbac vm policy log`: recent decisions from the sandbox's audit folder, on the host.

Reads every `*.jsonl` file in the audit folder (`fs-audit.jsonl`, and any other the sandbox
writes there), one JSON object per line with at least `ts` and `decision`. Lines that are not
such an object are skipped and counted, since the files sit on the person's disk.
"""

import argparse
import fnmatch
import json
import re
import sys
import time
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from ..words import count

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
_AGO = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$")


def parse_since(text: str, now: float | None = None) -> float:
    """`30s`, `10m`, `2h`, `3d`, `1w` ago, or an ISO date or time (local unless it says)."""
    now = time.time() if now is None else now
    match = _AGO.match(text)
    if match:
        return now - float(match.group(1)) * _UNITS[match.group(2)]
    try:
        return datetime.fromisoformat(text.strip()).timestamp()
    except ValueError:
        raise ValueError(
            f"--since {text!r}: use 30s, 10m, 2h, 3d, 1w, or a date such as 2026-12-01T09:00"
        ) from None


def read_rows(folder: Path) -> tuple[list[dict[str, Any]], int]:
    """(every row in the folder's JSON-lines files, the number of lines skipped)."""
    rows: list[dict[str, Any]] = []
    skipped = 0
    for path in sorted(folder.glob("*.jsonl")):
        try:
            handle = path.open(encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    float(row["ts"])
                except (ValueError, TypeError, KeyError):
                    skipped += 1
                    continue
                if not isinstance(row, dict):
                    skipped += 1
                    continue
                row.setdefault("file", path.name)
                rows.append(row)
    rows.sort(key=lambda r: float(r["ts"]))
    return rows, skipped


def select(
    rows: Iterable[dict[str, Any]],
    *,
    since: float | None = None,
    ops: list[str] | None = None,
    decision: str = "deny",
    path_glob: str | None = None,
) -> Iterator[dict[str, Any]]:
    for row in rows:
        if since is not None and float(row["ts"]) < since:
            continue
        if decision != "any" and str(row.get("decision")) != decision:
            continue
        if ops and str(row.get("op")) not in ops:
            continue
        if path_glob and not fnmatch.fnmatchcase(str(row.get("path", "")), path_glob):
            continue
        yield row


def _clean(value: Any, limit: int = 200) -> str:
    # The agent chose these paths: never let one move the cursor or colour the terminal.
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_rows(rows: list[dict[str, Any]]) -> list[str]:
    if not rows:
        return []
    op_width = max(len(_clean(r.get("op", ""))) for r in rows)
    path_width = min(40, max(len(_clean(r.get("path", ""))) for r in rows))
    out = []
    for row in rows:
        when = datetime.fromtimestamp(float(row["ts"])).strftime("%Y-%m-%d %H:%M:%S")
        op = _clean(row.get("op", "")).ljust(op_width)
        decision = _clean(row.get("decision", "")).ljust(5)
        if row.get("op") == "suppressed":
            what = f"{row.get('count', '?')} rows not kept (rate limit)"
        else:
            what = _clean(row.get("path", "")).ljust(path_width)
            if row.get("reason"):
                what += f"  {_clean(row['reason'])}"
        out.append(f"{when}  {decision}  {op}  {what}".rstrip())
    return out


def cmd_log(args: argparse.Namespace) -> int:
    from .. import state

    folder = Path(args.audit_dir or state.home_path() / "vm-audit").expanduser()
    if not folder.is_dir():
        print(f"No audit folder at {folder} yet (vm run makes it).", file=sys.stderr)
        return 1
    try:
        since = parse_since(args.since) if args.since else None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    ops = [op.strip() for item in args.op or [] for op in item.split(",") if op.strip()]
    rows, skipped = read_rows(folder)
    chosen = list(select(rows, since=since, ops=ops, decision=args.decision, path_glob=args.path))
    shown = chosen[-args.limit :] if args.limit > 0 else chosen
    if args.json:
        for row in shown:
            print(json.dumps(row, sort_keys=True))
        return 0
    for line in format_rows(shown):
        print(line)
    what = "denials" if args.decision == "deny" else f"{args.decision} rows"
    note = f"{len(shown)} {what}"
    if len(shown) < len(chosen):
        note += f" shown, the latest of {len(chosen)} (--limit 0 for all)"
    if skipped:
        note += f"; {count(skipped, 'unreadable line')} skipped"
    print(f"{note}. From {folder}", file=sys.stderr)
    return 0


def add_parser(vm_sub: Any) -> None:
    pol = vm_sub.add_parser("policy", help="what the sandbox's rules decided")
    pol_sub = pol.add_subparsers(dest="policy_cmd", required=True)
    log = pol_sub.add_parser(
        "log",
        help="recent denials from the audit folder",
        epilog="Example: botrbac vm policy log --since 1h --op open,create",
    )
    log.add_argument("--audit-dir", help="default: <botrbac home>/vm-audit")
    log.add_argument("--since", help="30s, 10m, 2h, 3d, 1w, or a date (default: all)")
    log.add_argument("--op", action="append", help="only these operations (lookup, open, ...)")
    log.add_argument(
        "--decision",
        choices=["deny", "allow", "any"],
        default="deny",
        help="default: deny",
    )
    log.add_argument("--path", help="only paths matching this glob (fnmatch)")
    log.add_argument(
        "-n", "--limit", type=int, default=50, help="the latest N (default 50, 0 for all)"
    )
    log.add_argument("--json", action="store_true", help="JSON lines, as in the audit file")
    log.set_defaults(fn=cmd_log)
