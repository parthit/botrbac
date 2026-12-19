"""Run the real dashboard and /mcp on a local port with made-up data, for trying a change by hand.

    uv run python scripts/demo_server.py                 # http://127.0.0.1:<free port>
    uv run python scripts/demo_server.py --port 8765 --info /tmp/demo.json

Nothing here talks to Google: it is the app `scripts/make_screenshots.py` builds (an in-memory
store, the fake Drive and the fake Google sign-in from the tests), seeded the same way. It writes
what you need to drive it to --info as JSON: the base URL, the signed-in owner's cookies (for a
browser or httpx) and a Read only assistant's bearer token for /mcp. Stop it with Ctrl-C.
Everything is lost when it stops.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import make_screenshots as demo  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--port", type=int, default=0, help="default: a free port")
    parser.add_argument("--info", type=Path, help="write the URL, cookies and token here")
    args = parser.parse_args()

    port = args.port or demo.free_port()
    base = f"http://127.0.0.1:{port}"
    out = sys.stdout
    sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - the app's audit lines, for the process's life
    server = demo.serve(base, port)
    try:
        config = demo.seed(base)
        info = {
            "base": base,
            "owner": demo.OWNER,
            "cookies": config["cookies"],
            "viewer_token": config["claude"],
            "consent_url": config["consent_url"],
        }
        if args.info:
            args.info.write_text(json.dumps(info, indent=2))
        print(f"serving {base} (signed in as {demo.OWNER})", file=out, flush=True)
        while not server.should_exit:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.should_exit = True


if __name__ == "__main__":
    main()
