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

import getpass
import json
import plistlib
import shlex
import sys
import uuid
from pathlib import Path
from typing import Any

from .patterns import MAX_SITES, browser_rules, host_in
from .policy import Enforcer
from .words import count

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


def command(browser: str, extensions: list[str] | None = None, fmt: str | None = None) -> str:
    """The `botrbac chrome-policy` command that prints this policy again."""
    parts = ["botrbac", "chrome-policy"]
    if browser != "chrome":
        parts += ["--browser", browser]
    if fmt and fmt != default_format():
        parts += ["--format", fmt]
    if extensions and extensions != [CLAUDE_EXTENSION]:
        for extension in extensions:
            parts += ["--extension", extension]
    return shlex.join(parts)


def how_to_install(fmt: str, browser: str, extensions: list[str]) -> str:
    """What the person does with the output. They do it: each place needs an administrator."""
    folder, _domain, _key = BROWSERS[browser]
    again = command(browser, extensions, fmt)
    if fmt == "json":
        return (
            f"To install it (you, not an agent): sudo mkdir -p {folder} && {again} "
            f"| sudo tee {folder}/{FILE_NAME} >/dev/null\n"
            "Then restart the browser and check chrome://policy."
        )
    if fmt == "reg":
        return (
            f"To install it (you, not an agent): {again} --out "
            "botrbac.reg, open that file as an administrator, then restart the browser "
            "and check chrome://policy."
        )
    return (
        f"To install it (you, not an agent): {again} --out "
        "botrbac.mobileconfig, open that file, approve it in System Settings under "
        "Device Management, then restart the browser and check chrome://policy."
    )


def installed(browser: str) -> dict[str, Any] | None:
    """The policy file botrbac's instructions put in place for this browser on Linux:
    its content, {} when it is there but cannot be read as a policy, None when absent."""
    path = Path(BROWSERS[browser][0]) / FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _extensions_in(found: dict[str, Any]) -> list[str]:
    """The extensions an installed file limits, to name in the command that updates it."""
    entries = found.get("ExtensionSettings")
    return [e for e in entries or [] if e == "*" or is_extension_id(e)]


def drift(found: dict[str, Any], rules: dict[str, Any]) -> bool:
    """Whether an installed file no longer says what the role says, for any extension in it."""
    entries = found.get("ExtensionSettings")
    if not isinstance(entries, dict) or not entries:
        return True
    return any(entry != host_rules(rules) for entry in entries.values())


MAC_PREFERENCES = "/Library/Managed Preferences"
# A company can hand Chrome its policy over the network; these files say that it does.
CLOUD_TOKENS = (
    "/etc/opt/chrome/policies/enrollment/CloudManagementEnrollmentToken",
    "/etc/opt/edge/policies/enrollment/CloudManagementEnrollmentToken",
    "/Library/Google/Chrome/CloudManagementEnrollmentToken",
    "/Library/Microsoft/Edge/CloudManagementEnrollmentToken",
)


def _policy_files(browser: str) -> list[Path]:
    """The files this browser's policy is in on this computer. Raises OSError when they
    cannot be listed."""
    folder, domain, _key = BROWSERS[browser]
    linux = sys.platform.startswith("linux")
    if linux:
        try:
            return sorted(p for p in Path(folder).iterdir() if p.is_file())
        except FileNotFoundError:
            return []
    # What macOS writes for an installed profile, for the computer and for one person.
    root = Path(MAC_PREFERENCES)
    return [root / f"{domain}.plist", root / getpass.getuser() / f"{domain}.plist"]


def policy_installed(browser: str) -> bool | None:
    """Whether this browser has a policy here that keeps some extension off some site, from
    botrbac or anyone. None when that cannot be told (Windows, a file this user may not
    read, a company's policy over the network). Reads files only; needs no administrator."""
    if sys.platform == "win32":
        return None
    unsure = any(Path(token).exists() for token in CLOUD_TOKENS)
    try:
        files = _policy_files(browser)
    except (OSError, KeyError):  # KeyError: getpass, for a user without a name
        return None
    for path in files:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            continue
        except OSError:
            unsure = True
            continue
        try:
            data = plistlib.loads(raw) if path.suffix == ".plist" else json.loads(raw)
        except Exception:  # noqa: BLE001 - whatever the parser raises, it is not readable
            unsure = True
            continue
        if not isinstance(data, dict):
            continue
        unsure = unsure or "CloudManagementEnrollmentToken" in data
        entries = data.get("ExtensionSettings")
        if isinstance(entries, str):  # some tools write a dictionary as its JSON
            try:
                entries = json.loads(entries)
            except ValueError:
                unsure = True
                continue
        for entry in entries.values() if isinstance(entries, dict) else ():
            if isinstance(entry, dict) and entry.get("runtime_blocked_hosts"):
                return True
    return None if unsure else False


def never_sites(rules: dict[str, Any]) -> bool:
    """Whether the role has never-sites Chrome's policy could hold."""
    return bool(rules["off_all"] or set(rules["off"]) - set(unblockable(rules)))


def missing_policy(rules: dict[str, Any], browsers: list[str]) -> list[tuple[str, str]]:
    """(what is missing, the command to run) for each of these browsers that surely has no
    policy for the role's never-sites. Tab Guard sees only an assistant with a debugger; an
    extension that reads those sites some other way is stopped by the policy alone."""
    if not never_sites(rules):
        return []
    return [
        (
            f"no {browser} policy is installed for the role's never-sites: an extension that "
            "reads them without a debugger is not stopped",
            command(browser),
        )
        for browser in browsers
        if policy_installed(browser) is False
    ]


def _doctor_missing(rules: dict[str, Any]) -> list[str]:
    from .tabguard import installed_in

    lines = []
    for what, fix in missing_policy(rules, installed_in() or ["chrome"]):
        lines += [f"! {what}", f"    fix: {fix} (it prints the policy and how to install it)"]
    return lines


def doctor_lines() -> tuple[list[str], int]:
    """Lines for `botrbac doctor`, and how many of them are failures. Whether the policy
    still says what the role says is told on Linux only: there it is a file this command
    can read back. Says nothing when the role names no site for Chrome and no file is
    installed."""
    try:
        _name, rules = role_sites()
    except ChromePolicyError:
        rules = None
    if not sys.platform.startswith("linux"):
        return (_doctor_missing(rules) if rules else []), 0
    lines: list[str] = []
    problems = 0
    found_any = False
    for browser, (folder, _domain, _key) in BROWSERS.items():
        found = installed(browser)
        if found is None:
            continue
        found_any = True
        if rules is None:
            lines.append(
                f"! {folder}/{FILE_NAME} limits extensions, but the role names no site for it"
            )
        elif drift(found, rules):
            problems += 1
            lines.append(f"✗ {browser} extension sites differ from the role ({folder}/{FILE_NAME})")
            again = command(browser, _extensions_in(found))
            lines.append(f"    fix: {again} | sudo tee {folder}/{FILE_NAME} >/dev/null")
        else:
            lines.append(f"✓ {browser} extension sites match the role")
    if rules is not None and never_sites(rules):
        lines += _doctor_missing(rules)
    elif rules is not None and not found_any:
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
    limited = count(len(extensions), "extension")
    print(f"Role {name!r}: {limited} {summary(rules)}.", file=sys.stderr)
    inside = unblockable(rules)
    if inside:
        print(
            f"Chrome cannot block {', '.join(inside)} while a site above it is allowed: "
            "only Tab Guard keeps an assistant off it (botrbac tab-guard install).",
            file=sys.stderr,
        )
    print(how_to_install(fmt, browser, extensions), file=sys.stderr)
    return 0
