"""`site/<host>` patterns and `botrbac chrome-policy`: a role's sites as a Chrome policy."""

import getpass
import json
import plistlib
import shlex

import pytest

from botrbac_cli import chrome, policy
from botrbac_cli.check import _server_part
from botrbac_cli.main import main
from botrbac_cli.patterns import (
    PatternError,
    allows,
    browser_rules,
    site_hosts,
    validate,
    validate_all,
)
from tests.terminal_helpers import cache_policy

RULES = {
    "runtime_blocked_hosts": ["*://*"],
    "runtime_allowed_hosts": ["*://*.github.com", "*://*.docs.google.com"],
}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)
    cache_policy(["claude-code/Read", "site/github.com", "site/docs.google.com"], name="Web")
    return tmp_path


# ---- the grammar -------------------------------------------------------------------


def test_site_patterns_validate() -> None:
    assert validate("site/github.com") == "site/github.com"
    assert validate(" Site/GitHub.com. ") == "site/github.com"
    assert validate("site/*") == "site/*"
    assert validate("site/localhost") == "site/localhost"


@pytest.mark.parametrize(
    "bad",
    [
        "site/https://github.com",
        "site/github.com/orgs",
        "site/github.com:443",
        "site/*.github.com",
        "site/git*",
        "site/-bad.com",
        "site/a..b",
        "site/",
    ],
)
def test_site_pattern_must_be_a_host(bad) -> None:
    with pytest.raises(PatternError, match="is not a website"):
        validate(bad)


def test_only_site_patterns_name_sites() -> None:
    assert site_hosts(["*", "*/read*", "cmd/gh", "github/*"]) == ([], False)
    assert site_hosts(["site/a.com", "site/b.com", "site/a.com"]) == (["a.com", "b.com"], False)
    assert site_hosts(["site/a.com", "site/*"]) == (["a.com"], True)
    # A role saved before site/ was checked: a line that is not a host is left out.
    assert site_hosts(["site/get_*", "site/a.com"]) == (["a.com"], False)


def test_a_role_has_at_most_100_sites() -> None:
    assert len(validate_all([f"site/s{n}.example" for n in range(100)])) == 100
    with pytest.raises(PatternError, match="at most 100 site/ patterns"):
        validate_all([f"site/s{n}.example" for n in range(101)])


def test_a_server_called_site_cannot_match_site_patterns() -> None:
    assert _server_part("site") == "site-upstream"
    assert not allows(["site/*"], "site-upstream/get_page")


def test_servers_add_refuses_the_name(capsys) -> None:
    assert main(["servers", "add", "site", "--", "true"]) == 2
    assert "reserved for websites and Tab Guard" in capsys.readouterr().err


# ---- the policy --------------------------------------------------------------------


def test_json_policy_blocks_every_site_but_the_roles(capsys) -> None:
    assert main(["chrome-policy", "--format", "json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == {"ExtensionSettings": {chrome.CLAUDE_EXTENSION: RULES}}
    assert "Role 'Web'" in err and "limited to github.com, docs.google.com" in err
    assert "sudo tee /etc/opt/chrome/policies/managed/botrbac.json" in err


def test_other_extensions_and_browsers(capsys) -> None:
    other = "a" * 32
    args = ["chrome-policy", "--format", "json", "--browser", "edge"]
    assert main([*args, "--extension", other, "--extension", "*"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["ExtensionSettings"] == {other: RULES, "*": RULES}
    assert "/etc/opt/edge/policies/managed/botrbac.json" in err
    assert "chrome-policy --browser edge" in err


def test_the_install_command_makes_the_same_policy(capsys) -> None:
    """What the person copies must limit the extensions and use the format they asked for."""
    other = "a" * 32
    assert main(["chrome-policy", "--format", "json"]) == 0
    assert "--extension" not in capsys.readouterr().err  # the default needs no option
    args = ["chrome-policy", "--format", "reg", "--extension", other, "--extension", "*"]
    assert main(args) == 0
    err = capsys.readouterr().err
    assert "2 extensions" in err
    line = next(part for part in err.splitlines() if "To install it" in part)
    command = shlex.split(line.split("): ", 1)[1].split(" --out ")[0])
    assert command == ["botrbac", *args]


def test_bad_extension_id_is_refused(capsys) -> None:
    assert main(["chrome-policy", "--extension", "claude"]) == 2
    out, err = capsys.readouterr()
    assert out == "" and "is not an extension id" in err


def test_site_star_leaves_every_site_open(capsys) -> None:
    cache_policy(["site/*", "site/github.com"], name="Open")
    assert main(["chrome-policy", "--format", "json"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "nothing for Chrome to block" in err


def test_no_site_patterns_prints_no_policy(capsys) -> None:
    cache_policy(["*"], name="No limits")
    assert main(["chrome-policy"]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "nothing for Chrome to block" in err


def test_an_edited_role_prints_no_policy(home, capsys) -> None:
    (home / "botrbac" / "policy.json").write_text("{not json")
    assert main(["chrome-policy"]) == 1
    out, _err = capsys.readouterr()
    assert out == ""


def test_a_run_role_does_not_change_the_browser(monkeypatch, capsys) -> None:
    monkeypatch.setenv(policy.SESSION_ENV, "no-such-session")
    assert main(["chrome-policy", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["ExtensionSettings"][chrome.CLAUDE_EXTENSION]


def test_mobileconfig_and_reg(home, capsys) -> None:
    target = home / "p.mobileconfig"
    assert main(["chrome-policy", "--format", "mobileconfig", "--out", str(target)]) == 0
    out, err = capsys.readouterr()
    assert out == "" and "System Settings" in err
    profile = plistlib.loads(target.read_bytes())
    payload = profile["PayloadContent"][0]
    assert payload["PayloadType"] == "com.google.Chrome"
    assert payload["ExtensionSettings"] == {chrome.CLAUDE_EXTENSION: RULES}
    # The same ids each time, so installing it again replaces the old profile.
    rules = browser_rules(["site/x.com"])
    other = chrome.render(chrome.settings(rules, ["*"]), "mobileconfig", "chrome")
    again = plistlib.loads(other.encode())
    assert again["PayloadUUID"] == profile["PayloadUUID"]

    assert main(["chrome-policy", "--format", "reg"]) == 0
    reg = capsys.readouterr().out
    assert "[HKEY_LOCAL_MACHINE\\SOFTWARE\\Policies\\Google\\Chrome]" in reg
    line = next(row for row in reg.splitlines() if row.startswith('"ExtensionSettings"='))
    value = line.split("=", 1)[1][1:-1].replace('\\"', '"').replace("\\\\", "\\")
    assert json.loads(value) == {chrome.CLAUDE_EXTENSION: RULES}


def test_site_off_alone_blocks_only_those_sites(capsys) -> None:
    cache_policy(["site-off/chase.com", "site-off/bank.example", "site-read/*"], name="Careful")
    assert main(["chrome-policy", "--format", "json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["ExtensionSettings"][chrome.CLAUDE_EXTENSION] == {
        "runtime_blocked_hosts": ["*://*.chase.com", "*://*.bank.example"]
    }
    assert "blocked on chase.com, bank.example" in err


def test_site_off_wins_over_a_listed_site(capsys) -> None:
    cache_policy(["site/google.com", "site/chase.com", "site-off/chase.com"], name="Mix")
    assert main(["chrome-policy", "--format", "json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["ExtensionSettings"][chrome.CLAUDE_EXTENSION] == {
        "runtime_blocked_hosts": ["*://*"],
        "runtime_allowed_hosts": ["*://*.google.com"],
    }
    assert "Chrome cannot block" not in err


def test_a_site_off_inside_a_listed_site_is_said_out_loud(capsys) -> None:
    cache_policy(["site/google.com", "site-off/mail.google.com"], name="Mix")
    assert main(["chrome-policy", "--format", "json"]) == 0
    assert "Chrome cannot block mail.google.com" in capsys.readouterr().err


def test_site_off_star_blocks_every_site(capsys) -> None:
    cache_policy(["site-off/*", "site/github.com"], name="None")
    assert main(["chrome-policy", "--format", "json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["ExtensionSettings"][chrome.CLAUDE_EXTENSION] == {
        "runtime_blocked_hosts": ["*://*"]
    }
    assert "blocked on every site" in err


def test_the_other_site_families_validate() -> None:
    assert validate("site-off/Chase.com") == "site-off/chase.com"
    assert validate("site-read/*") == "site-read/*"
    with pytest.raises(PatternError, match="is not a website"):
        validate("site-read/https://x.com")
    assert browser_rules(["*", "cmd/gh"]) == {
        "only": None, "off": [], "off_all": False, "read": [], "read_all": False
    }  # fmt: skip
    rules = browser_rules(["site/a.com", "site-off/b.com", "site-read/c.com", "site-read/*"])
    assert rules == {
        "only": ["a.com"], "off": ["b.com"], "off_all": False, "read": ["c.com"], "read_all": True
    }  # fmt: skip
    for server in ("site-off", "site-read", "tab-guard"):
        assert _server_part(server) == f"{server}-upstream"


# ---- doctor ------------------------------------------------------------------------


@pytest.fixture
def linux_folders(home, monkeypatch):
    monkeypatch.setattr(chrome.sys, "platform", "linux")
    folders = {b: (str(home / "etc" / b), d, k) for b, (_f, d, k) in chrome.BROWSERS.items()}
    monkeypatch.setattr(chrome, "BROWSERS", folders)
    monkeypatch.setattr(chrome, "CLOUD_TOKENS", (str(home / "token"),))
    monkeypatch.setenv("HOME", str(home))  # where doctor looks for the browsers linked
    return home / "etc"


def _install(folder, policy_json) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "botrbac.json").write_text(json.dumps(policy_json))


def test_doctor_says_when_nothing_is_installed(linux_folders) -> None:
    lines, problems = chrome.doctor_lines()
    assert problems == 0
    assert lines[0].startswith("! the role names sites for browser extensions")


def test_doctor_matches_then_notices_a_changed_role(linux_folders) -> None:
    _install(linux_folders / "chrome", {"ExtensionSettings": {chrome.CLAUDE_EXTENSION: RULES}})
    assert chrome.doctor_lines() == (["✓ chrome extension sites match the role"], 0)
    cache_policy(["site/github.com"], name="Web")
    lines, problems = chrome.doctor_lines()
    assert problems == 1
    assert lines[0].startswith("✗ chrome extension sites differ from the role")
    assert "sudo tee" in lines[1]


def test_the_fix_for_a_changed_role_keeps_the_extensions(linux_folders) -> None:
    other = "a" * 32
    entries = {other: RULES, "*": RULES, "; rm -rf ~": RULES}
    _install(linux_folders / "edge", {"ExtensionSettings": entries})
    cache_policy(["site/github.com"], name="Web")
    fix = next(line for line in chrome.doctor_lines()[0] if "sudo tee" in line)
    assert "botrbac chrome-policy --browser edge " in fix
    assert f"--extension {other} --extension '*' |" in fix
    assert "rm -rf" not in fix


def test_doctor_unreadable_file_is_a_difference(linux_folders) -> None:
    (linux_folders / "chrome").mkdir(parents=True)
    (linux_folders / "chrome" / "botrbac.json").write_text("[]")
    assert chrome.doctor_lines()[1] == 1


def test_doctor_is_quiet_without_sites_or_files(linux_folders) -> None:
    cache_policy(["*"], name="No limits")
    assert chrome.doctor_lines() == ([], 0)
    _install(linux_folders / "edge", {"ExtensionSettings": {"*": RULES}})
    lines, problems = chrome.doctor_lines()
    assert problems == 0 and "the role names no site for it" in lines[0]


def test_doctor_says_when_never_sites_have_no_policy(linux_folders) -> None:
    cache_policy(["*", "site-off/chase.com"], name="Careful")
    missing = [
        "! no chrome policy is installed for the role's never-sites: an extension that reads "
        "them without a debugger is not stopped",
        "    fix: botrbac chrome-policy (it prints the policy and how to install it)",
    ]
    assert chrome.doctor_lines() == (missing, 0)
    # A policy for another browser does not cover this one; one for Chrome does.
    blocked = {"runtime_blocked_hosts": ["*://*.chase.com"]}
    policy_json = {"ExtensionSettings": {chrome.CLAUDE_EXTENSION: blocked}}
    _install(linux_folders / "edge", policy_json)
    assert chrome.doctor_lines() == (["✓ edge extension sites match the role", *missing], 0)
    _install(linux_folders / "chrome", policy_json)
    assert not any(line.startswith("!") for line in chrome.doctor_lines()[0])


def test_a_never_site_the_policy_cannot_block_is_not_blamed_on_it(linux_folders) -> None:
    rules = browser_rules(["site/google.com", "site-off/mail.google.com"])
    assert chrome.missing_policy(rules, ["chrome"]) == []
    assert chrome.missing_policy(browser_rules(["site-read/*"]), ["chrome"]) == []
    assert chrome.missing_policy(browser_rules(["site-off/*"]), ["chrome"])


def test_policy_installed_by_someone_else_or_not_to_be_told(linux_folders, home) -> None:
    folder = linux_folders / "chrome"
    assert chrome.policy_installed("chrome") is False  # no folder at all
    _install(folder, {"HomepageLocation": "https://x.example"})
    assert chrome.policy_installed("chrome") is False
    (folder / "odd.json").write_text("{not json")
    assert chrome.policy_installed("chrome") is None
    entry = {"*": {"runtime_blocked_hosts": ["*://*.chase.com"]}}
    (folder / "company.json").write_text(json.dumps({"ExtensionSettings": entry}))
    assert chrome.policy_installed("chrome") is True
    assert chrome.policy_installed("edge") is False
    (home / "token").write_text("x")  # the company sends the policy over the network
    assert chrome.policy_installed("edge") is None


def test_policy_installed_on_a_mac_and_windows(linux_folders, home, monkeypatch) -> None:
    monkeypatch.setattr(chrome.sys, "platform", "darwin")
    root = home / "Managed Preferences"
    monkeypatch.setattr(chrome, "MAC_PREFERENCES", str(root))
    cache_policy(["*", "site-off/chase.com"], name="Careful")
    assert chrome.doctor_lines()[0][0].startswith("! no chrome policy is installed")
    entry = {"*": {"runtime_blocked_hosts": ["*://*.chase.com"]}}
    for folder in (root, root / getpass.getuser()):
        folder.mkdir()
        target = folder / "com.google.Chrome.plist"
        target.write_bytes(plistlib.dumps({"ExtensionSettings": entry}, fmt=plistlib.FMT_BINARY))
        assert chrome.policy_installed("chrome") is True
        assert chrome.doctor_lines() == ([], 0)
        target.write_bytes(b"not a plist")
        assert chrome.policy_installed("chrome") is None
        target.unlink()
    monkeypatch.setattr(chrome.sys, "platform", "win32")
    assert chrome.policy_installed("chrome") is None
    assert chrome.doctor_lines() == ([], 0)
