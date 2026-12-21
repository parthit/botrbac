"""Tab Guard: the website rules on a role, botrbac's side of the extension's link, and
how the role page and Activity show them. The extension itself is tested in a real
browser by tests/browser/tab_guard/run.mjs."""

import io
import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from botrbac_cli import chrome, policy, state, tabguard
from botrbac_cli.main import main
from botrbac_cli.queue import AuditQueue
from scoped_drive_mcp.terminal import present
from tests import dash
from tests.terminal_helpers import cache_policy, terminal_app

CHECK_IN = tabguard._check_in  # the real one; the fixture below switches it off

ROLE = ["*", "site-off/chase.com", "site-read/mail.google.com", "site/google.com", "site/chase.com"]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    monkeypatch.setattr(tabguard, "_check_in", lambda: None)
    # Not this computer's own browser policy.
    folders = {b: (str(tmp_path / "etc" / b), d, k) for b, (_f, d, k) in chrome.BROWSERS.items()}
    monkeypatch.setattr(chrome, "BROWSERS", folders)
    monkeypatch.setattr(chrome, "MAC_PREFERENCES", str(tmp_path / "Managed Preferences"))
    monkeypatch.setattr(chrome, "CLOUD_TOKENS", ())
    cache_policy(ROLE, name="Careful")
    return tmp_path


def _ask(message) -> dict:
    """One message through the host, framed as Chrome frames it."""
    body = json.dumps(message).encode()
    out = io.BytesIO()
    assert tabguard.serve(io.BytesIO(struct.pack("=I", len(body)) + body), out) == 0
    raw = out.getvalue()
    (size,) = struct.unpack("=I", raw[:4])
    assert size == len(raw) - 4
    return json.loads(raw[4:])


# ---- the host ----------------------------------------------------------------------


def _install_policy(folder: Path) -> None:
    folder.mkdir(parents=True)
    blocked = {"runtime_blocked_hosts": ["*://*.chase.com"]}
    text = json.dumps({"ExtensionSettings": {chrome.CLAUDE_EXTENSION: blocked}})
    (folder / "botrbac.json").write_text(text)


def test_the_popup_is_told_when_the_never_sites_have_no_chrome_policy(home, monkeypatch) -> None:
    monkeypatch.setattr(chrome.sys, "platform", "linux")
    # chase.com is never and also listed, so the policy can hold it.
    note = _ask({"type": "rules"})["note"]
    assert "never-sites" in note and note.endswith("run: botrbac chrome-policy")
    _install_policy(home / "etc" / "chrome")
    assert _ask({"type": "rules"})["note"] == ""
    # Linked in another browser too: that one has its own policy.
    assert main(["tab-guard", "install", "--browser", "edge"]) == 0
    assert _ask({"type": "rules"})["note"].endswith("run: botrbac chrome-policy --browser edge")


def test_install_says_when_the_never_sites_have_no_chrome_policy(home, capsys, monkeypatch) -> None:
    monkeypatch.setattr(chrome.sys, "platform", "linux")
    assert main(["tab-guard", "install"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("run: botrbac chrome-policy")
    _install_policy(home / "etc" / "chrome")
    assert main(["tab-guard", "install"]) == 0
    assert "chrome-policy" not in capsys.readouterr().out
    cache_policy(["*", "site-read/mail.google.com"], name="Look")
    assert main(["tab-guard", "install", "--browser", "edge"]) == 0
    assert "chrome-policy" not in capsys.readouterr().out


def test_rules_come_from_the_computers_role(monkeypatch) -> None:
    monkeypatch.setattr(chrome, "policy_installed", lambda browser: None)
    reply = _ask({"type": "rules"})
    assert reply == {
        "ok": True,
        "role": "Careful",
        "limits": True,
        "site": "https://rbac.self-hosted.test",
        "note": "",  # cannot be told: nothing is said
        "rules": {
            "only": ["google.com", "chase.com"],
            "off": ["chase.com"],
            "off_all": False,
            "read": ["mail.google.com"],
            "read_all": False,
        },
    }


def test_a_role_without_website_rules_limits_nothing() -> None:
    cache_policy(["*"], name="Full access")
    reply = _ask({"type": "rules"})
    assert reply["ok"] and reply["limits"] is False
    assert reply["rules"] == {
        "only": None, "off": [], "off_all": False, "read": [], "read_all": False
    }  # fmt: skip
    assert tabguard.describe(reply["rules"]) == [
        "Nothing is limited: the role has no website rules yet."
    ]


def test_a_run_role_is_not_the_browsers(monkeypatch) -> None:
    monkeypatch.setenv(policy.SESSION_ENV, "no-such-session")
    assert _ask({"type": "rules"})["ok"]


def test_an_unusable_role_gives_no_rules_and_says_why(home) -> None:
    (home / "botrbac" / "policy.json").write_text("{not json")
    reply = _ask({"type": "rules"})
    assert reply["ok"] is False and reply["error"]
    assert "rules" not in reply


@pytest.mark.parametrize(
    ("message", "tool", "reason"),
    [
        (
            {"kind": "write", "family": "site-read", "host": "mail.google.com"},
            "tab-guard/write",
            "site-read mail.google.com",
        ),
        (
            {"kind": "open", "family": "site-off", "host": "chase.com"},
            "tab-guard/open",
            "site-off chase.com",
        ),
        (
            {"kind": "open", "family": "site", "host": ""},
            "tab-guard/open",
            "not on the role's site list",
        ),
    ],
)
def test_a_block_becomes_a_row_naming_the_rule(message, tool, reason) -> None:
    assert _ask({"type": "event", **message}) == {"ok": True}
    row = AuditQueue().pending()[-1]
    assert (row["tool"], row["decision"], row["reason"]) == (tool, "deny", reason)
    assert (row["role"], row["agent"], row["via"]) == ("Careful", "browser", "tab-guard")


@pytest.mark.parametrize(
    "message",
    [
        # A rule the role does not have: no row can be made up for it.
        {"kind": "write", "family": "site-read", "host": "evil.example"},
        {"kind": "write", "family": "site-read", "host": "*"},
        {"kind": "open", "family": "site-off", "host": "https://chase.com/accounts?id=1"},
        {"kind": "take", "family": "", "host": ""},
        {"kind": "write", "family": "site-off", "host": "chase.com"},
    ],
)
def test_no_row_for_a_rule_the_role_does_not_have(message) -> None:
    assert _ask({"type": "event", **message})["ok"] is False
    assert AuditQueue().pending() == []


def test_the_same_block_is_one_row_a_minute_whoever_repeats_it() -> None:
    message = {"type": "event", "kind": "open", "family": "site-off", "host": "chase.com"}
    assert _ask(message) == {"ok": True}
    for _ in range(5):
        assert _ask(message) == {"ok": True, "repeat": True}
    # Another rule is its own row; a minute later the first may be told again.
    assert _ask({**message, "kind": "write", "family": "site-read", "host": "mail.google.com"}) == {
        "ok": True
    }
    assert [row["reason"] for row in AuditQueue().pending()] == [
        "site-off chase.com",
        "site-read mail.google.com",
    ]
    seen = state.read_json("tab_guard.json")
    state.write_json("tab_guard.json", {"rows": {k: v - 61 for k, v in seen["rows"].items()}})
    assert _ask(message) == {"ok": True}
    assert len(AuditQueue().pending()) == 3
    state.write_json("tab_guard.json", {"rows": "nonsense"})  # a damaged file is not fatal
    assert _ask({**message, "host": "*"})["ok"] is False


def test_every_site_rules_have_their_own_words() -> None:
    cache_policy(["site-read/*", "site-off/*"], name="Locked")
    assert _ask({"type": "event", "kind": "write", "family": "site-read", "host": "*"})["ok"]
    assert _ask({"type": "event", "kind": "open", "family": "site-off", "host": "*"})["ok"]
    reasons = [row["reason"] for row in AuditQueue().pending()]
    assert reasons == ["site-read every site", "site-off every site"]


def test_the_host_always_answers() -> None:
    assert _ask({"type": "nope"})["ok"] is False
    assert _ask(["not", "a", "message"])["ok"] is False
    out = io.BytesIO()
    assert tabguard.serve(io.BytesIO(struct.pack("=I", 5) + b"{oops"), out) == 0
    assert json.loads(out.getvalue()[4:])["ok"] is False
    # Nothing on stdin (the browser closed), and a message too big to be the extension's.
    assert tabguard.serve(io.BytesIO(b""), io.BytesIO()) == 0
    assert tabguard.serve(io.BytesIO(struct.pack("=I", 10**7)), io.BytesIO()) == 2


def test_site_blocked_decides_as_the_extension_does() -> None:
    rules = _ask({"type": "rules"})["rules"]
    assert tabguard.site_blocked(rules, "chase.com")  # off wins over the list
    assert tabguard.site_blocked(rules, "www.chase.com")
    assert tabguard.site_blocked(rules, "example.com")  # not on the list
    assert not tabguard.site_blocked(rules, "docs.google.com")
    cache_policy(["site-off/*"], name="None")
    assert tabguard.site_blocked(_ask({"type": "rules"})["rules"], "docs.google.com")


def _chrome_rules(rules: dict, hosts: list[str]) -> dict:
    """The Chrome rules the extension's rules.js makes, run in Node."""
    if not shutil.which("node"):
        pytest.skip("needs node")
    script = """
        const vm = require("vm");
        const ctx = {};
        vm.createContext(ctx);
        vm.runInContext(require("fs").readFileSync(process.argv[1], "utf8"), ctx);
        const R = ctx.TabGuardRules;
        const rules = { ...R.NO_RULES, ...JSON.parse(process.argv[2]) };
        const tabs = R.tabRules(rules, { excludedTabIds: [-1, 7] }, 1);
        const workers = R.workerRules(rules, JSON.parse(process.argv[3]), 100);
        const plain = (made) => made.map((m) => m.rule);
        console.log(JSON.stringify({ tabs: plain(tabs), workers: plain(workers) }));
    """
    rules_js = tabguard.extension_dir() / "rules.js"
    node = shutil.which("node") or "node"
    out = subprocess.run(  # noqa: S603 (our own files and values)
        [node, "-e", script, str(rules_js), json.dumps(rules), json.dumps(hosts)],
        capture_output=True, text=True, check=True, timeout=30,
    )  # fmt: skip
    return json.loads(out.stdout)


def test_new_tabs_are_held_before_anyone_has_seen_them() -> None:
    # A tab a page opens has an id nobody knows yet: the rules name the tabs they leave
    # alone (the person's, and requests of no tab) rather than the ones they hold.
    made = _chrome_rules({"read": ["mail.test"]}, [])
    assert made["tabs"] and made["workers"] == []
    for rule in made["tabs"]:
        assert rule["condition"]["excludedTabIds"] == [-1, 7]
        assert "tabIds" not in rule["condition"]
    # The worker watches which tab opened a new one, and does not take the opener's word
    # from the tab strip (Chrome sets that to whichever tab was in front).
    worker = (tabguard.extension_dir() / "sw.js").read_text()
    assert "onCreatedNavigationTarget" in worker and "openerTabId" not in worker
    manifest = json.loads((tabguard.extension_dir() / "manifest.json").read_text())
    assert "webNavigation" in manifest["permissions"]


def test_a_sites_service_worker_is_held_by_that_sites_rules() -> None:
    made = _chrome_rules({"read": ["mail.test"]}, ["mail.test", "other.test"])
    workers = made["workers"]
    assert all(r["condition"]["tabIds"] == [-1] for r in workers)
    # Every kind of write; and, whatever the method, connections that stay open and addresses
    # that say they change something.
    for condition in (r["condition"] for r in workers):
        assert (
            condition.get("excludedRequestMethods") == ["get", "head", "options"]
            or condition["resourceTypes"] == ["websocket", "webtransport"]
            or condition["regexFilter"]
        )
    # Any held site's worker writing to the look-only site, and the look-only site's own
    # worker writing anywhere; other.test's worker may still write elsewhere.
    conds = [r["condition"] for r in workers]
    assert {
        "initiatorDomains": ["mail.test", "other.test"],
        "requestDomains": ["mail.test"],
    }.items() <= conds[0].items()
    assert conds[1]["initiatorDomains"] == ["mail.test"] and "requestDomains" not in conds[1]

    only = _chrome_rules({"only": ["mail.test"], "off": ["bank.test"]}, ["mail.test"])["workers"]
    assert [r["condition"].get("excludedRequestDomains") for r in only] == [["mail.test"], None]
    assert only[1]["condition"]["requestDomains"] == ["bank.test"]
    assert all(
        "requestMethods" not in r["condition"] and "excludedRequestMethods" not in r["condition"]
        for r in only
    )
    # Nothing open in a held tab: no worker is held.
    assert _chrome_rules({"read_all": True}, [])["workers"] == []
    every = _chrome_rules({"read_all": True}, ["a.test"])["workers"]
    assert every and all(r["condition"]["initiatorDomains"] == ["a.test"] for r in every)
    assert any("excludedRequestMethods" in r["condition"] for r in every)


VECTORS = json.loads((Path(__file__).parent / "tab_guard_vectors.json").read_text())["cases"]


@pytest.mark.parametrize("case", VECTORS, ids=[c["name"] for c in VECTORS])
def test_the_same_cases_the_extension_is_held_to(case) -> None:
    """tests/node/tab-guard-rules.test.mjs runs these against the extension's rules.js."""
    rules, host = case["rules"], case["host"]
    assert tabguard.site_blocked(rules, host) is case["blocked"]
    assert tabguard.look_only(rules, host) is case["look_only"]


def test_check_in_starts_a_sync_at_most_once_a_minute_and_does_not_wait(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(tabguard.subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
    CHECK_IN()
    CHECK_IN()
    assert len(calls) == 1
    cmd, kw = calls[0]
    assert cmd[-1] == "sync" and "--home" in cmd  # this botrbac folder, whatever the env says
    assert kw["start_new_session"] and kw["stdout"] == tabguard.subprocess.DEVNULL
    state.write_json("tab_guard.json", {"checked_in": 0, "rows": {"x": 1}})

    def gone(cmd, **kw):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(tabguard.subprocess, "Popen", gone)
    CHECK_IN()  # botrbac moved or removed: never raises
    assert state.read_json("tab_guard.json")["rows"] == {"x": 1}  # the row times are kept


# ---- install -------------------------------------------------------------------------


def test_install_links_the_shipped_extension(home, capsys, monkeypatch) -> None:
    monkeypatch.setattr(tabguard.sys, "platform", "linux")
    assert main(["tab-guard", "install"]) == 0
    out = capsys.readouterr().out
    target = home / ".config/google-chrome/NativeMessagingHosts/com.botrbac.tab_guard.json"
    manifest = json.loads(target.read_text())
    assert manifest["name"] == "com.botrbac.tab_guard" and manifest["type"] == "stdio"
    assert manifest["allowed_origins"] == [f"chrome-extension://{tabguard.EXTENSION_ID}/"]
    wrapper = home / "botrbac" / "tab-guard-host"
    assert manifest["path"] == str(wrapper)
    script = wrapper.read_text()
    assert script.startswith("#!/bin/sh\nexec ") and script.endswith(' tab-guard host "$@"\n')
    assert f"--home {home / 'botrbac'}" in script  # an inherited BOTRBAC_HOME cannot move it
    assert wrapper.stat().st_mode & 0o777 == 0o700
    assert "Load unpacked" in out and str(tabguard.extension_dir()) in out
    assert "Never these sites: chase.com" in out
    assert tabguard.installed_in() == ["chrome"]
    assert tabguard.doctor_lines() == ["✓ Tab Guard is linked in chrome"]

    assert main(["tab-guard", "remove"]) == 0
    assert not target.exists() and tabguard.installed_in() == []
    assert main(["tab-guard", "remove"]) == 0
    assert "It was not installed." in capsys.readouterr().out


def test_the_shipped_extension_has_the_id_botrbac_links(capsys) -> None:
    import base64
    import hashlib

    assert main(["tab-guard", "path"]) == 0
    folder = tabguard.extension_dir()
    assert capsys.readouterr().out.strip() == str(folder)
    manifest = json.loads((folder / "manifest.json").read_text())
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    assert "".join(chr(ord("a") + int(c, 16)) for c in digest) == tabguard.EXTENSION_ID
    # No remote code, and the worker's files are all there.
    for name in (
        "sw.js",
        "rules.js",
        "guard.js",
        "webrtc.js",
        "popup.html",
        "popup.js",
        "blocked.html",
    ):
        assert (folder / name).is_file()
    assert "http" not in (folder / "popup.html").read_text()


def test_install_for_another_browser_profile_and_id(home, capsys, monkeypatch) -> None:
    monkeypatch.setattr(tabguard.sys, "platform", "darwin")
    other = "a" * 32
    assert main(["tab-guard", "install", "--browser", "edge", "--extension-id", other]) == 0
    target = (
        home / "Library/Application Support/Microsoft Edge/NativeMessagingHosts"
        / "com.botrbac.tab_guard.json"
    )  # fmt: skip
    assert json.loads(target.read_text())["allowed_origins"] == [f"chrome-extension://{other}/"]
    profile = home / "profile"
    assert main(["tab-guard", "install", "--dir", str(profile)]) == 0
    assert (profile / "NativeMessagingHosts" / "com.botrbac.tab_guard.json").is_file()
    capsys.readouterr()
    assert main(["tab-guard", "install", "--extension-id", "claude"]) == 2
    assert "is not an extension id" in capsys.readouterr().err


def test_windows_is_said_plainly(monkeypatch, capsys) -> None:
    monkeypatch.setattr(tabguard.sys, "platform", "win32")
    assert main(["tab-guard", "install"]) == 2
    assert "not set up on Windows yet" in capsys.readouterr().err
    assert tabguard.installed_in() == []


def test_doctor_points_at_tab_guard_only_when_the_role_needs_it(monkeypatch) -> None:
    monkeypatch.setattr(tabguard.sys, "platform", "linux")
    assert tabguard.doctor_lines()[0].startswith("! the role says where assistants may only look")
    cache_policy(["*", "site-off/chase.com"], name="Chrome can do this")
    assert tabguard.doctor_lines()[0].startswith("! the role has website rules for assistants")
    cache_policy(["*"], name="Full access")
    assert tabguard.doctor_lines() == []


def test_install_before_login_still_links(home, capsys, monkeypatch) -> None:
    monkeypatch.setattr(tabguard.sys, "platform", "linux")
    (home / "botrbac" / "policy.json").unlink()
    assert main(["tab-guard", "install"]) == 0
    assert "role cannot be read yet" in capsys.readouterr().out


def _lines(textarea: str) -> list[str]:
    """What a textarea holds, from the page from its name= on: the text after the tag."""
    return textarea.split(">", 1)[1].split()


# ---- the website ---------------------------------------------------------------------


def test_the_role_page_keeps_website_rules_in_their_own_boxes(world, memstore, oauth) -> None:
    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    new = c.get("/terminal/roles/new").text
    assert "Assistants in the browser" in new and "Nothing is limited until you add a site" in new
    token = dash.csrf(c, "/terminal/roles/new")
    saved = c.post(
        "/terminal/roles/save",
        data={
            "csrf": token,
            "name": "Careful",
            "patterns": "github/get_*",
            "sites_off": "chase.com\nhttps://Bank.example/login",
            "sites_read": "mail.google.com",
            "read_all": "",
            "offline_days": "7",
        },
    )
    assert saved.status_code == 303, saved.text
    listing = c.get("/terminal/roles").text
    assert "Assistants in the browser, never on: chase.com, bank.example" in listing
    assert "Assistants in the browser, look only on: mail.google.com" in listing
    role_id = listing.split('id="role-r_', 1)[1].split('"', 1)[0]
    page = c.get(f"/terminal/roles/r_{role_id}").text
    box = lambda name: page.split(f'name="{name}"', 1)[1].split("</textarea>", 1)[0]  # noqa: E731
    assert _lines(box("sites_off")) == ["chase.com", "bank.example"]
    assert _lines(box("sites_read")) == ["mail.google.com"]
    # They are not left in the patterns box as well, or saving again would double them.
    assert "site-" not in box("patterns") and "github/get_*" in box("patterns")

    every = c.post(
        "/terminal/roles/save",
        data={
            "csrf": token,
            "role_id": f"r_{role_id}",
            "name": "Careful",
            "read_all": "1",
            "sites_only": "github.com",
            "offline_days": "7",
        },
    )
    assert every.status_code == 303, every.text
    page = c.get(f"/terminal/roles/r_{role_id}").text
    assert 'name="read_all" value="1" checked' in page
    only = page.split('name="sites_only"', 1)[1].split("</textarea>", 1)[0]
    assert _lines(only) == ["github.com"]
    listing = c.get("/terminal/roles").text
    assert "look only on: every site" in listing and "only on: github.com" in listing


def test_a_bad_site_is_shown_next_to_the_boxes(world, memstore, oauth) -> None:
    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    token = dash.csrf(c, "/terminal/roles/new")
    bad = c.post(
        "/terminal/roles/save",
        data={"csrf": token, "name": "Bad", "sites_off": "chase.com:8443", "offline_days": "7"},
    )
    assert bad.status_code == 400
    assert 'id="browser-error"' in bad.text
    assert "Never on these sites: “chase.com:8443” is not a site name" in bad.text
    assert "site-off/" not in bad.text.split('id="browser-error"', 1)[1].split("</", 1)[0]
    assert "Check the sites" in bad.text
    typed = bad.text.split('name="sites_off"', 1)[1].split("</textarea>", 1)[0]
    assert _lines(typed) == ["chase.com:8443"]  # what was typed is still in the box


def test_a_whole_command_in_the_programs_box_is_explained_in_its_words(
    world, memstore, oauth
) -> None:
    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    token = dash.csrf(c, "/terminal/roles/new")
    bad = c.post(
        "/terminal/roles/save",
        data={"csrf": token, "name": "Bad", "programs": "git rm -rf /", "offline_days": "7"},
    )
    assert bad.status_code == 400
    assert 'id="programs-error"' in bad.text
    assert "Programs: “/”, “-rf” are not program names" in bad.text
    assert "cmd/" not in bad.text.split('id="programs-error"', 1)[1].split("</", 1)[0]


def test_site_boxes_take_what_people_paste() -> None:
    assert present.site_patterns("chase.com, www.bank.example\nsite-off/x.org", "site-off") == [
        "site-off/chase.com",
        "site-off/www.bank.example",
        "site-off/x.org",
    ]
    assert present.site_patterns("https://Mail.Google.com/mail/u/0/#inbox", "site-read") == [
        "site-read/Mail.Google.com"
    ]


def test_activity_says_what_tab_guard_stopped_in_words() -> None:
    write = present.action({"tool": "tab-guard/write"})
    assert write["sentence"] == "An assistant tried to send or change something on a website"
    assert present.tried(write["sentence"]) == write["sentence"]  # already says "tried"
    assert present.action({"tool": "tab-guard/open"})["sentence"] == (
        "An assistant tried to use a website"
    )
    why = present.blocked_because("site-read mail.google.com", "Careful")
    assert why["text"] == (
        "The role “Careful” lets assistants in the browser look on mail.google.com, "
        "not send or change anything."
    )
    assert not why["role_fix"] and "Look only" in why["fix"]
    assert "look on any site" in present.blocked_because("site-read every site", "R")["text"]
    off = present.blocked_because("site-off chase.com", "Careful")
    assert off["text"] == "The role “Careful” keeps assistants in the browser off chase.com."
    listed = present.blocked_because("not on the role's site list", "")
    assert listed["text"].startswith("The role holds assistants in the browser to a list")
    # Tab Guard's rows are not tools to tick on a role.
    rows = [
        {"tool": "tab-guard/write", "decision": "deny"},
        {"tool": "fs/read", "decision": "allow"},
    ]
    assert present.tools_in(rows) == ["fs/read"]


def test_a_site_line_with_spaces_is_one_entry_and_a_wildcard_gets_a_hint() -> None:
    form = {"sites_off": "not a site!!\n*.bank.com"}
    assert present.site_patterns(form["sites_off"], "site-off") == [
        "site-off/not a site!!",
        "site-off/*.bank.com",
    ]
    problem = present.box_problem(form, "browser")
    assert problem and "“not a site!!”" in problem
    assert "For *.bank.com, type bank.com" in problem


def test_an_option_in_the_programs_box_is_refused() -> None:
    problem = present.box_problem({"programs": "git rm -rf"}, "programs")
    assert problem and "“-rf” is not a program name" in problem
    assert present.box_problem({"programs": "git rm"}, "programs") is None


def test_both_boxes_are_explained_in_one_save(world, memstore, oauth) -> None:
    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    token = dash.csrf(c, "/terminal/roles/new")
    data = {"csrf": token, "name": "Bad", "programs": "rm -rf", "sites_off": "x!!"}
    bad = c.post("/terminal/roles/save", data={**data, "offline_days": "7"})
    assert bad.status_code == 400
    assert "Programs: “-rf”" in bad.text and "Never on these sites: “x!!”" in bad.text


def test_a_block_on_a_numeric_address_is_recorded_without_the_address() -> None:
    from scoped_drive_mcp.terminal.present import _browser_block

    cache_policy(["site-off/chase.com", "site-read/mail.google.com"], name="Named")
    for kind, family in (("open", "site-off"), ("write", "site-read")):
        assert _ask({"type": "event", "kind": kind, "family": family, "host": "number"})["ok"]
    reasons = [str(r["reason"]) for r in AuditQueue().recent(5)]
    assert len(reasons) == 2 and all(tabguard.NUMERIC in r for r in reasons)
    for reason in reasons:
        said = _browser_block(reason, "Named")
        assert said and "this address is a number" in said["text"]
    cache_policy(["site/docs.google.com"], name="Only")  # no such rule: no row
    assert not _ask({"type": "event", "kind": "open", "family": "site-off", "host": "number"})["ok"]
