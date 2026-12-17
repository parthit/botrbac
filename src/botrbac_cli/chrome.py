"""`botrbac chrome-policy`: this computer's role as a Chrome policy for a browser extension.

An AI browser extension (Claude in Chrome) talks to its own service, so no hook or
gateway sees what it does. Chrome itself can limit it: the `ExtensionSettings` policy
takes, per extension, the hosts it may not touch (`runtime_blocked_hosts`) and the
exceptions (`runtime_allowed_hosts`). On a blocked site Chrome refuses the extension's
scripts, its debugger and its screenshots.

The role's website patterns are the list. With `site/<host>` patterns every site is
blocked and each named host (and its subdomains) is allowed. Without them, only the
`site-off/<host>` sites are blocked. This module only prints the policy; a person
installs it, since Chrome reads mandatory policy from places that need an
administrator. It limits where the extension works, not what it does there: that is
Tab Guard (tabguard.py), which also applies `site-read/`.
"""

import json
import plistlib
import sys
import uuid
from pathlib import Path
from typing import Any

from .patterns import MAX_SITES, browser_rules, host_in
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


def role_rules() -> tuple[str, dict[str, Any]]:
    """(the computer's role, what it says about websites: patterns.browser_rules). The
    computer's own role only: a `botrbac run --role` session is one agent's run, and the
    browser is not part of it. Raises when the saved role cannot be used (the same
    checks every tool call gets)."""
    layers, name, why = Enforcer(session_id=None).layers()
    if why or not layers:
        raise ChromePolicyError(why or "no role")
    return name, browser_rules(layers[0][1])


def role_sites() -> tuple[str, dict[str, Any]]:
    """As role_rules, but raises when the role gives Chrome nothing to block."""
    name, rules = role_rules()
    if rules["only"] is None and not rules["off"] and not rules["off_all"]:
        raise ChromePolicyError(
            f"role {name!r} names no site to keep the extension to (site/) or away from "
            "(site-off/), so there is nothing for Chrome to block. Add them to the role "
            "on the website, then run botrbac sync."
        )
    if max(len(rules["only"] or []), len(rules["off"])) > MAX_SITES:
        raise ChromePolicyError(f"Chrome keeps at most {MAX_SITES} sites; the role has more")
    return name, rules


def unblockable(rules: dict[str, Any]) -> list[str]:
    """`site-off/` hosts Chrome's policy cannot block: ones under a `site/` host. Chrome
    lets an allowed host win over a blocked one, so only Tab Guard keeps these off."""
    if rules["only"] is None:
        return []
    return [h for h in rules["off"] if host_in(h, rules["only"]) and h not in rules["only"]]


def host_rules(rules: dict[str, Any]) -> dict[str, list[str]]:
    """One extension's entry."""
    if rules["off_all"]:
        return {"runtime_blocked_hosts": [EVERY_SITE]}
    if rules["only"] is not None:
        # A site that is both listed and off stays off: leave it out of the exceptions.
        allowed = [h for h in rules["only"] if not host_in(h, rules["off"])]
        return {
            "runtime_blocked_hosts": [EVERY_SITE],
            "runtime_allowed_hosts": [f"*://*.{host}" for host in allowed],
        }
    return {"runtime_blocked_hosts": [f"*://*.{host}" for host in rules["off"]]}


def settings(rules: dict[str, Any], extensions: list[str]) -> dict[str, Any]:
    entry = host_rules(rules)
    return {"ExtensionSettings": {ext: dict(entry) for ext in extensions}}


def summary(rules: dict[str, Any]) -> str:
    if rules["off_all"]:
        return "blocked on every site"
    if rules["only"] is not None:
        kept = [h for h in rules["only"] if not host_in(h, rules["off"])]
        return "limited to " + (", ".join(kept) or "no site")
    return "blocked on " + ", ".join(rules["off"])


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


def drift(found: dict[str, Any], rules: dict[str, Any]) -> bool:
    """Whether an installed file no longer says what the role says, for any extension in it."""
    entries = found.get("ExtensionSettings")
    if not isinstance(entries, dict) or not entries:
        return True
    return any(entry != host_rules(rules) for entry in entries.values())


def doctor_lines() -> tuple[list[str], int]:
    """Lines for `botrbac doctor`, and how many of them are failures. Linux only: there
    the policy is a file this command can read back. Says nothing when the role names no
    site for Chrome and no file is installed."""
    if not sys.platform.startswith("linux"):
        return [], 0
    try:
        _name, rules = role_sites()
    except ChromePolicyError:
        rules = None
    lines: list[str] = []
    problems = 0
    found_any = False
    for browser, (folder, _domain, _key) in BROWSERS.items():
        found = installed(browser)
        if found is None:
            continue
        found_any = True
        args = "" if browser == "chrome" else f" --browser {browser}"
        if rules is None:
            lines.append(
                f"! {folder}/{FILE_NAME} limits extensions, but the role names no site for it"
            )
        elif drift(found, rules):
            problems += 1
            lines.append(f"✗ {browser} extension sites differ from the role ({folder}/{FILE_NAME})")
            lines.append(
                f"    fix: botrbac chrome-policy{args} | sudo tee {folder}/{FILE_NAME} >/dev/null"
            )
        else:
            lines.append(f"✓ {browser} extension sites match the role")
    if rules is not None and not found_any:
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
        name, rules = role_sites()
    except ChromePolicyError as exc:
        print(f"botrbac: {exc}", file=sys.stderr)
        return 1
    text = render(settings(rules, extensions), fmt, browser)
    if out:
        # newline="" keeps the .reg file's CRLF line ends as written.
        with open(out, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
    else:
        sys.stdout.write(text)
    print(f"Role {name!r}: {len(extensions)} extension(s) {summary(rules)}.", file=sys.stderr)
    inside = unblockable(rules)
    if inside:
        print(
            f"Chrome cannot block {', '.join(inside)} while a site above it is allowed: "
            "only Tab Guard keeps an assistant off it (botrbac tab-guard install).",
            file=sys.stderr,
        )
    print(how_to_install(fmt, browser), file=sys.stderr)
    return 0
