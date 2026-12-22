"""`botrbac tab-guard`: the Tab Guard browser extension's link to this computer's role.

Tab Guard (tab_guard_extension/) limits a browser tab while an assistant's extension
drives it. It holds no settings of its own: it asks this computer what the role says
about websites, through Chrome's native messaging. Chrome starts `tab-guard host` for
each message, hands it one JSON message on stdin and reads one back.

- `{"type": "rules"}` answers with patterns.browser_rules for the computer's role, after
  the same checks every tool call gets (login, signature, age), and a note for the popup
  when the Chrome policy for its never-sites is not installed. Nothing is limited until
  the role says so.
- `{"type": "event", "kind": ..., "family": ..., "host": ...}` queues one audit row for
  Activity. The row names the rule that fired, as the role spells it, never the page's
  address: where the person browses stays on this computer.

`install` writes the small file that lets Chrome start the host for this extension, in
the person's own profile folder; nothing here needs an administrator.
"""

import ipaddress
import json
import shlex
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, BinaryIO

from . import state
from .chrome import ChromePolicyError, missing_policy, role_rules
from .coverage import installed_command
from .patterns import TAB_GUARD_SERVER, host_in, limits_browser

HOST_NAME = "com.botrbac.tab_guard"
# The id Chrome gives the extension in tab_guard_extension/: fixed by the `key` in its
# manifest, so it is the same on every computer that loads the folder.
EXTENSION_ID = "nlpchjpaacoffmkghnocpogpljjbhecd"
WRAPPER = "tab-guard-host"
MAX_MESSAGE = 64 * 1024
NUMERIC = "a server named by its number"  # in a row's reason, in place of a site
SYNC_EVERY = 60  # seconds between check-ins with the website, at most
ROW_EVERY = 60  # seconds between Activity rows for the same rule, at least

# browser: the folder Chrome reads native messaging hosts from, under the home folder.
_LINUX = {
    "chrome": ".config/google-chrome",
    "chromium": ".config/chromium",
    "edge": ".config/microsoft-edge",
    "brave": ".config/BraveSoftware/Brave-Browser",
}
_MAC = {
    "chrome": "Library/Application Support/Google/Chrome",
    "chromium": "Library/Application Support/Chromium",
    "edge": "Library/Application Support/Microsoft Edge",
    "brave": "Library/Application Support/BraveSoftware/Brave-Browser",
}
BROWSERS = tuple(_LINUX)


class TabGuardError(Exception):
    pass


def extension_dir() -> Path:
    """The folder to load in chrome://extensions."""
    return Path(__file__).resolve().parent / "tab_guard_extension"


def is_extension_id(value: str) -> bool:
    return len(value) == 32 and all("a" <= c <= "p" for c in value)


def hosts_dir(browser: str, folder: str | None = None) -> Path:
    """Where this browser looks for native messaging hosts. `folder` is a profile folder
    given by hand (a browser started with --user-data-dir reads it there)."""
    if folder:
        return Path(folder).expanduser() / "NativeMessagingHosts"
    if sys.platform == "win32":
        raise TabGuardError(
            "Tab Guard's link to botrbac is not set up on Windows yet (Chrome reads it "
            "from the registry there). Inside WSL, with a browser inside WSL, it works."
        )
    table = _MAC if sys.platform == "darwin" else _LINUX
    return Path.home() / table[browser] / "NativeMessagingHosts"


def manifest_path(browser: str, folder: str | None = None) -> Path:
    return hosts_dir(browser, folder) / f"{HOST_NAME}.json"


def install(browser: str, extension_ids: list[str], folder: str | None = None) -> Path:
    """Write the wrapper and the manifest. Returns the manifest's path."""
    ids = list(dict.fromkeys(extension_ids)) or [EXTENSION_ID]
    wrong = [i for i in ids if not is_extension_id(i)]
    if wrong:
        raise TabGuardError(
            f"{wrong[0]!r} is not an extension id (32 letters, shown on chrome://extensions)."
        )
    target = manifest_path(browser, folder)
    # Chrome's manifest names one program and no arguments, so a wrapper carries them.
    # It lives in botrbac's own folder, which an agent's tools may not change.
    wrapper = state.home() / WRAPPER
    command = " ".join(shlex.quote(part) for part in [*installed_command(), "tab-guard", "host"])
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    wrapper.chmod(0o700)
    target.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": HOST_NAME,
        "description": "Bot RBAC Tab Guard: this computer's role, for the extension",
        "path": str(wrapper),
        "type": "stdio",
        "allowed_origins": [f"chrome-extension://{i}/" for i in ids],
    }
    target.write_text(json.dumps(manifest, indent=2) + "\n")
    return target


def remove(browser: str, folder: str | None = None) -> bool:
    target = manifest_path(browser, folder)
    try:
        target.unlink()
    except FileNotFoundError:
        return False
    return True


def installed_in() -> list[str]:
    """The browsers whose profile folder has the host's manifest."""
    found = []
    for browser in BROWSERS:
        try:
            if manifest_path(browser).is_file():
                found.append(browser)
        except TabGuardError:
            return []
    return found


# ---- the host -----------------------------------------------------------------------


def _site() -> str:
    creds = state.read_json("credentials.json")
    server = creds.get("server") if isinstance(creds, dict) else None
    return server.rstrip("/") if isinstance(server, str) else ""


def _check_in() -> None:
    """Start `botrbac sync` (fetch the role, send waiting rows), at most once a minute, and
    do not wait for it. The browser being open is what keeps a computer without a gateway
    in step with the website; the answer to the extension comes from the saved role and
    must not wait on the network. Never raises."""
    seen = state.read_json("tab_guard.json")
    last = float(seen.get("checked_in") or 0) if isinstance(seen, dict) else 0.0
    if 0 <= time.time() - last < SYNC_EVERY:
        return
    kept = seen if isinstance(seen, dict) else {}
    state.write_json("tab_guard.json", {**kept, "checked_in": time.time()})
    try:
        subprocess.Popen(  # noqa: S603 - botrbac itself, fixed arguments
            [*installed_command(), "sync"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,  # the browser ends this program as soon as it answers
        )
    except OSError:
        return


def policy_note(rules: dict[str, Any], browsers: list[str]) -> str:
    """One line when the role has never-sites and Chrome's policy for them is surely not
    installed here, or ""."""
    return " ".join(
        f"{what[0].upper()}{what[1:]}. To add it, run: {command}"
        for what, command in missing_policy(rules, browsers)
    )


def _rules() -> dict[str, Any]:
    _check_in()
    try:
        name, rules = role_rules()
    except ChromePolicyError as exc:
        return {"ok": False, "error": str(exc)}
    return {
        "ok": True,
        "role": name,
        "rules": rules,
        "limits": limits_browser(rules),
        "site": _site(),
        # Which browser is asking is not known: every one the extension is linked in.
        "note": policy_note(rules, installed_in() or ["chrome"]),
    }


def _reason(rules: dict[str, Any], kind: str, family: str, host: str) -> str | None:
    """The row's reason for a blocked write or site, or None when the role has no such
    rule (the extension is behind the role, or the message is not from it)."""
    if kind == "write" and family == "site-read":
        if host == "*":
            return "site-read every site" if rules["read_all"] else None
        if host == "number":
            return f"site-read {NUMERIC}" if rules["read"] else None
        return f"site-read {host}" if host in rules["read"] else None
    if kind == "open" and family == "site-off":
        if host == "*":
            return "site-off every site" if rules["off_all"] else None
        if host == "number":
            return f"site-off {NUMERIC}" if rules["off"] else None
        return f"site-off {host}" if host in rules["off"] else None
    if kind == "open" and family == "site":
        return "not on the role's site list" if rules["only"] is not None else None
    return None


def _event(message: dict[str, Any]) -> dict[str, Any]:
    kind = message.get("kind")
    try:
        name, rules = role_rules()
    except ChromePolicyError as exc:
        return {"ok": False, "error": str(exc)}
    reason = _reason(rules, str(kind), str(message.get("family")), str(message.get("host")))
    if reason is None:
        return {"ok": False, "error": "no such rule in the role"}
    # One row a minute for the same rule, whoever is asking: the extension keeps to that
    # itself, but anything on this computer can start this program and repeat a message.
    seen = state.read_json("tab_guard.json")
    seen = seen if isinstance(seen, dict) else {}
    rows = seen.get("rows")
    rows = rows if isinstance(rows, dict) else {}
    now = time.time()
    key = f"{kind} {reason}"
    last = rows.get(key)
    if isinstance(last, int | float) and 0 <= now - last < ROW_EVERY:
        return {"ok": True, "repeat": True}
    rows = {
        k: v for k, v in rows.items() if isinstance(v, int | float) and 0 <= now - v < ROW_EVERY
    }
    rows[key] = now
    state.write_json("tab_guard.json", {**seen, "rows": rows})
    from .queue import AuditQueue

    AuditQueue().add(
        tool=f"{TAB_GUARD_SERVER}/{kind}",
        agent="browser",
        via="tab-guard",
        decision="deny",
        reason=reason,
        role=name,
    )
    return {"ok": True}


def answer(message: Any) -> dict[str, Any]:
    if not isinstance(message, dict):
        return {"ok": False, "error": "not a message"}
    if message.get("type") == "rules":
        return _rules()
    if message.get("type") == "event":
        return _event(message)
    return {"ok": False, "error": "unknown message"}


def serve(stdin: BinaryIO, stdout: BinaryIO) -> int:
    """One message in, one out, each as Chrome frames it: a 4-byte length in this
    computer's byte order, then JSON."""
    head = stdin.read(4)
    if len(head) < 4:
        return 0
    (size,) = struct.unpack("=I", head)
    if size > MAX_MESSAGE:
        return 2
    try:
        message = json.loads(stdin.read(size))
    except ValueError:
        message = None
    try:
        reply = answer(message)
    except Exception as exc:  # noqa: BLE001 - the extension must get an answer, not a hang
        reply = {"ok": False, "error": type(exc).__name__}
    body = json.dumps(reply).encode()
    stdout.write(struct.pack("=I", len(body)) + body)
    stdout.flush()
    return 0


# ---- what the role keeps an assistant from, in words ---------------------------------


def describe(rules: dict[str, Any]) -> list[str]:
    lines = []
    if rules["off_all"]:
        lines.append("No site: an assistant's tab is taken away everywhere.")
    else:
        if rules["only"] is not None:
            lines.append("Only these sites: " + ", ".join(rules["only"]))
        if rules["off"]:
            lines.append("Never these sites: " + ", ".join(rules["off"]))
    if rules["read_all"]:
        lines.append("Look only, on every site: nothing sent or changed.")
    elif rules["read"]:
        lines.append("Look only on: " + ", ".join(rules["read"]))
    return lines or ["Nothing is limited: the role has no website rules yet."]


def site_blocked(rules: dict[str, Any], host: str) -> bool:
    """Whether an assistant may not use this host. The extension decides the same way."""
    if rules["off_all"] or host_in(host, rules["off"]):
        return True
    if rules["only"] is not None:
        return not host_in(host, rules["only"])
    return bool(rules["off"]) and public_number(host)


def look_only(rules: dict[str, Any], host: str) -> bool:
    """Whether an assistant may only look at this host, decided as the extension does."""
    if rules["read_all"] or host_in(host, rules["read"]):
        return True
    return bool(rules["read"]) and rules["only"] is None and public_number(host)


# Addresses of this computer and of private networks, where a number is the usual name.
_PRIVATE = [
    ipaddress.ip_network(n)
    for n in ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
              "172.16.0.0/12", "192.168.0.0/16")
]  # fmt: skip
_PUBLIC_6 = [ipaddress.ip_network(n) for n in ("2000::/3", "::ffff:0:0/96", "64:ff9b::/96")]


def public_number(host: str) -> bool:
    """A server on the internet named by its number: no rule for a site can tell which
    site it is."""
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    if address.version == 6:
        return any(address in n for n in _PUBLIC_6)
    return not any(address in n for n in _PRIVATE)


def doctor_lines() -> list[str]:
    """For `botrbac doctor`: a note when the role limits assistants in the browser beyond
    what Chrome's policy does, and nothing links the extension to this computer."""
    try:
        _name, rules = role_rules()
    except ChromePolicyError:
        return []
    found = installed_in()
    if found:
        return [f"✓ Tab Guard is linked in {', '.join(found)}"]
    if rules["read"] or rules["read_all"]:
        return [
            "! the role says where assistants may only look, but Tab Guard is not set up",
            "    fix: botrbac tab-guard install",
        ]
    if limits_browser(rules):
        # The Chrome policy can hold these lists by itself, so this is a note, not a fault.
        return [
            "! the role has website rules for assistants, and Tab Guard is not set up here",
            "    fix: botrbac tab-guard install (or rely on botrbac chrome-policy alone)",
        ]
    return []


def run(args: Any) -> int:
    action = args.action
    if action == "host":
        return serve(sys.stdin.buffer, sys.stdout.buffer)
    if action == "path":
        print(extension_dir())
        return 0
    try:
        if action == "remove":
            gone = remove(args.browser, args.dir)
            print("Removed." if gone else "It was not installed.")
            return 0
        target = install(args.browser, args.extension_id or [], args.dir)
    except TabGuardError as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
        return 2
    print(f"Linked Tab Guard to this computer's role ({target}).")
    print("Now load the extension, once:")
    print("  1. Open chrome://extensions and turn on Developer mode.")
    print(f"  2. Load unpacked: {extension_dir()}")
    print("  3. Pin Tab Guard. Its popup shows the role's rules.")
    try:
        _name, rules = role_rules()
    except ChromePolicyError as exc:
        print(f"This computer's role cannot be read yet: {exc}")
        return 0
    for line in describe(rules):
        print(f"  {line}")
    note = policy_note(rules, [args.browser])
    if note:
        print(note)
    return 0
