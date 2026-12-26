"""Run the real dashboard and MCP server on your computer with made-up data, no Google account.

    uv run python scripts/demo.py              # http://127.0.0.1:8765, Ctrl+C stops it
    uv run python scripts/demo.py --port 9000
    uv run python scripts/demo.py --new-account     # nothing connected or allowed yet
    uv run python scripts/demo.py --every-service   # Notion, OneDrive, X, Gmail and Link offered

It builds the app the way scripts/make_screenshots.py does: an in-memory store, the fake
Drive from `tests/fake_drive.py` and a fake Google sign-in that finishes at once as
sam@example.com. It seeds a few days of made-up use (allowed folders, two connected
assistants, refusals, requests waiting for you), then keeps serving until you stop it.

Open the printed sign-in address: you are signed in as the demo person straight away, and
nothing is sent to Google (Sign in with Google on the home page does the same). Google's file
picker needs a real Google account, so it is left out, as on a copy without a picker key: there
is no **Add from Google Drive**; allow and remove files with the buttons in the Files page's
list. Everything is lost when it stops. The printed bearer token reaches /mcp as the "Claude"
assistant (Read only), for curl or MCP Inspector.
"""

import argparse
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from make_screenshots import seed, serve  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--new-account", action="store_true", help="start with an empty account")
    parser.add_argument(
        "--every-service",
        action="store_true",
        help="offer every optional service, connected with made-up tokens (their lists stay empty)",
    )
    args = parser.parse_args()
    base = f"http://127.0.0.1:{args.port}"
    real_stdout = sys.stdout
    # The app writes one audit line per call to stdout; they would bury the address.
    sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - for the life of the process
    # A new account sees every service offered and none connected.
    server = serve(
        base,
        args.port,
        picker=args.new_account,
        offer_services=args.new_account,
        connect_services=args.every_service,
    )
    config = {} if args.new_account else seed(base)
    print(
        f"Bot RBAC demo (made-up data, nothing sent to Google) at {base}\n"
        f"  Open {base}/auth/login to sign in as sam@example.com (no Google account needed).\n"
        + (
            "  Nothing is connected or allowed yet: this is what a new person sees.\n"
            if args.new_account
            else f"  MCP: POST {base}/mcp with  Authorization: Bearer {config['claude']}\n"
            "  Google's file picker is left out (it needs a real Google account): allow and\n"
            "  remove files with the buttons in the Files page's list.\n"
        )
        + "  Ctrl+C stops it; everything is lost when it does.",
        file=real_stdout,
        flush=True,
    )
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True


if __name__ == "__main__":
    main()
