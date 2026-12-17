"""`botrbac chrome-policy`: this computer's role as a Chrome policy for a browser extension.

An AI browser extension (Claude in Chrome) talks to its own service, so no hook or
gateway sees what it does. Chrome itself can limit it: the `ExtensionSettings` policy
takes, per extension, the hosts it may not touch (`runtime_blocked_hosts`) and the
exceptions (`runtime_allowed_hosts`). On a blocked site Chrome refuses the extension's
scripts, its debugger and its screenshots.

The role's `site/<host>` patterns are the list: every site is blocked, then each named
host and its subdomains is allowed. `site/*` leaves every site open. This module only
prints the policy; a person installs it, since Chrome reads mandatory policy from places
that need an administrator. It limits where the extension works, not what it does there.
"""

import json
import plistlib
import sys
import uuid
from pathlib import Path
from typing import Any

from .patterns import MAX_SITES, site_hosts
from .policy import Enforcer

# Claude in Chrome, from its Chrome Web Store address.
CLAUDE_EXTENSION = "fcoeoabgfenejglbffodgkkbkcdhcgfn"
FILE_NAME = "botrbac.json"
EVERY_SITE = "*://*"

# browser: (folder for Linux policy files, macOS preference domain, Windows registry key)
BROWSERS: dict[str, tuple[str, str, str]] = {
    "chrome": (
        "/etc/opt/chrome/policies/managed",
        "com.google.Chrome",
        r"SOFTWARE\Policies\Google\Chrome",
    ),
    "chromium": (
        "/etc/chromium/policies/managed",
        "org.chromium.Chromium",
        r"SOFTWARE\Policies\Chromium",
    ),
    "edge": (
        "/etc/opt/edge/policies/managed",
        "com.microsoft.Edge",
        r"SOFTWARE\Policies\Microsoft\Edge",
    ),
    "brave": (
        "/etc/brave/policies/managed",
        "com.brave.Browser",
        r"SOFTWARE\Policies\BraveSoftware\Brave",
    ),
}
FORMATS = ("json", "mobileconfig", "reg")


class ChromePolicyError(Exception):
    """Why no policy can be made from this computer's role."""


def default_format() -> str:
    if sys.platform == "darwin":
        return "mobileconfig"
    return "reg" if sys.platform == "win32" else "json"


def is_extension_id(value: str) -> bool:
    """A Chrome extension id: 32 letters from a to p."""
    return len(value) == 32 and all("a" <= c <= "p" for c in value)


def role_sites() -> tuple[str, list[str], bool]:
    """(the computer's role, the hosts its `site/` patterns name, whether `site/*` is
    there). The computer's own role only: a `botrbac run --role` session is one agent's
    run, and the browser is not part of it. Raises when the saved role cannot be used
    (the same checks every tool call gets) or names no site."""
    layers, name, why = Enforcer(session_id=None).layers()
    if why or not layers:
        raise ChromePolicyError(why or "no role")
    hosts, every = site_hosts(layers[0][1])
    if not hosts and not every:
        raise ChromePolicyError(
            f"role {name!r} has no site/ patterns, so there is nothing to limit the "
            "extension to. Add the sites it may use to the role on the website, one per "
            "line (site/github.com), then run botrbac sync."
        )
    if len(hosts) > MAX_SITES:
        raise ChromePolicyError(f"Chrome keeps at most {MAX_SITES} sites; the role has more")
    return name, hosts, every


def host_rules(hosts: list[str], every: bool) -> dict[str, list[str]]:
    """One extension's entry. With `site/*` it has no host lists: nothing is blocked."""
    if every:
        return {}
    return {
        "runtime_blocked_hosts": [EVERY_SITE],
        "runtime_allowed_hosts": [f"*://*.{host}" for host in hosts],
    }


def settings(hosts: list[str], every: bool, extensions: list[str]) -> dict[str, Any]:
    rules = host_rules(hosts, every)
    return {"ExtensionSettings": {ext: dict(rules) for ext in extensions}}


def render(policy: dict[str, Any], fmt: str, browser: str) -> str:
    _folder, domain, key = BROWSERS[browser]
    if fmt == "json":
        return json.dumps(policy, indent=2) + "\n"
    if fmt == "reg":
        # Chrome reads a dictionary policy from one string value holding its JSON.
        value = json.dumps(policy["ExtensionSettings"], separators=(",", ":"))
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return (
            "Windows Registry Editor Version 5.00\r\n\r\n"
            f"[HKEY_LOCAL_MACHINE\\{key}]\r\n"
            f'"ExtensionSettings"="{escaped}"\r\n'
        )
    # The same profile every time for one browser, so installing it again replaces the
    # old one instead of adding a second.
    profile_id = f"com.botrbac.chrome-policy.{browser}"
    payload = {
        "PayloadType": domain,
        "PayloadVersion": 1,
        "PayloadIdentifier": f"{profile_id}.settings",
        "PayloadUUID": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"{profile_id}.settings")).upper(),
        "PayloadDisplayName": "Bot RBAC: sites for browser extensions",
        **policy,
    }
    profile = {
        "PayloadType": "Configuration",
        "PayloadVersion": 1,
        "PayloadScope": "System",
        "PayloadIdentifier": profile_id,
        "PayloadUUID": str(uuid.uuid5(uuid.NAMESPACE_DNS, profile_id)).upper(),
        "PayloadDisplayName": "Bot RBAC: sites for browser extensions",
        "PayloadDescription": "Limits which websites the listed extensions may use.",
        "PayloadContent": [payload],
    }
    return plistlib.dumps(profile, sort_keys=False).decode()


def how_to_install(fmt: str, browser: str) -> str:
    """What the person does with the output. They do it: each place needs an administrator."""
    folder, _domain, _key = BROWSERS[browser]
    args = "" if browser == "chrome" else f" --browser {browser}"
    if fmt == "json":
        return (
            f"To install it (you, not an agent): sudo mkdir -p {folder} && botrbac "
            f"chrome-policy{args} | sudo tee {folder}/{FILE_NAME} >/dev/null\n"
            "Then restart the browser and check chrome://policy."
        )
    if fmt == "reg":
        return (
            f"To install it (you, not an agent): botrbac chrome-policy{args} --out "
            "botrbac.reg, open that file as an administrator, then restart the browser "
            "and check chrome://policy."
        )
    return (
        f"To install it (you, not an agent): botrbac chrome-policy{args} --out "
        "botrbac.mobileconfig, open that file, approve it in System Settings under "
        "Device Management, then restart the browser and check chrome://policy."
    )


def installed(browser: str) -> dict[str, Any] | None:
    """The policy file botrbac's instructions put in place for this browser on Linux:
    its content, {} when it is there but cannot be read as a policy, None when absent."""
    path = Path(BROWSERS[browser][0]) / FILE_NAME
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def drift(found: dict[str, Any], hosts: list[str], every: bool) -> bool:
    """Whether an installed file no longer says what the role says, for any extension in it."""
    entries = found.get("ExtensionSettings")
    if not isinstance(entries, dict) or not entries:
        return True
    return any(entry != host_rules(hosts, every) for entry in entries.values())


def doctor_lines() -> tuple[list[str], int]:
    """Lines for `botrbac doctor`, and how many of them are failures. Linux only: there
    the policy is a file this command can read back. Says nothing when the role names no
    site and no file is installed."""
    if not sys.platform.startswith("linux"):
        return [], 0
    try:
        _name, hosts, every = role_sites()
        wanted = True
    except ChromePolicyError:
        hosts, every, wanted = [], False, False
    lines: list[str] = []
    problems = 0
    found_any = False
    for browser, (folder, _domain, _key) in BROWSERS.items():
        found = installed(browser)
        if found is None:
            continue
        found_any = True
        args = "" if browser == "chrome" else f" --browser {browser}"
        if not wanted:
            lines.append(
                f"! {folder}/{FILE_NAME} limits extensions, but the role has no site/ patterns"
            )
        elif drift(found, hosts, every):
            problems += 1
            lines.append(f"✗ {browser} extension sites differ from the role ({folder}/{FILE_NAME})")
            lines.append(
                f"    fix: botrbac chrome-policy{args} | sudo tee {folder}/{FILE_NAME} >/dev/null"
            )
        else:
            lines.append(f"✓ {browser} extension sites match the role")
    if wanted and not found_any:
        lines.append("! the role names sites for browser extensions, but no policy is installed")
        lines.append("    fix: botrbac chrome-policy (it prints the policy and how to install it)")
    return lines, problems


def run(browser: str, fmt: str | None, extensions: list[str], out: str | None) -> int:
    fmt = fmt or default_format()
    extensions = list(dict.fromkeys(extensions)) or [CLAUDE_EXTENSION]
    wrong = [e for e in extensions if e != "*" and not is_extension_id(e)]
    if wrong:
        print(
            f"{wrong[0]!r} is not an extension id (32 letters, from the extension's "
            "Chrome Web Store address or chrome://extensions).",
            file=sys.stderr,
        )
        return 2
    try:
        name, hosts, every = role_sites()
    except ChromePolicyError as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
        return 1
    text = render(settings(hosts, every, extensions), fmt, browser)
    if out:
        # newline="" keeps the .reg file's CRLF line ends as written.
        with open(out, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)
    allowed = "every site" if every else ", ".join(hosts)
    print(f"Role {name!r}: {len(extensions)} extension(s) limited to {allowed}.", file=sys.stderr)
    print(how_to_install(fmt, browser), file=sys.stderr)
    return 0
