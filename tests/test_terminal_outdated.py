"""A computer whose botrbac is an older release than the website's is told so, on the
Terminal page and by `botrbac doctor`."""

import re

import pytest

from botrbac_cli import api, main, policy, state, versions
from scoped_drive_mcp.terminal import feature
from tests import dash
from tests.conftest import BASE_URL
from tests.terminal_helpers import (
    bearer,
    cache_policy,
    connect_terminal,
    http_client,
    terminal_app,
)


@pytest.fixture(autouse=True)
def botrbac_home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path / "botrbac"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv(policy.SESSION_ENV, raising=False)


@pytest.fixture
def browser(world, memstore, oauth, monkeypatch):
    """Signed in to a site that runs 0.4.0. connect_terminal names no release, as a
    computer from before releases were sent does."""
    monkeypatch.setattr(feature, "__version__", "0.4.0")
    c = dash.client(terminal_app(world, memstore, oauth))
    dash.login(c)
    return c


def _check_in(browser, issued, version: str | None) -> dict:
    named = {} if version is None else {versions.HEADER: version}
    r = browser.get("/api/terminal/policy", headers={**bearer(issued), **named})
    assert r.status_code == 200
    return r.json()


@pytest.mark.parametrize(
    ("mine", "theirs", "expected"),
    [
        ("0.3.0", "0.4.0", True),
        ("0.9.0", "0.10.0", True),
        ("0.4.0", "0.4.0", False),
        ("0.10.0", "0.9.0", False),
        ("", "0.4.0", False),
        ("0.3.0", None, False),
        ("0.3.0rc1", "0.4.0", False),
        ("0.3.0\n", "0.4.0", False),
        ("٠.٣.٠", "0.4.0", False),
    ],
)
def test_older(mine, theirs, expected) -> None:
    assert versions.older(mine, theirs) is expected


def test_the_page_says_when_a_computer_is_behind_until_it_is_updated(browser) -> None:
    issued = connect_terminal(browser)
    _check_in(browser, issued, "0.3.0")
    page = browser.get("/terminal").text
    assert f'id="outdated-{issued["terminal_id"]}"' in page and "botrbac 0.3.0" in page
    assert ">Protected<" not in page

    _check_in(browser, issued, "0.4.0")
    page = browser.get("/terminal").text
    assert 'id="outdated-' not in page and "botrbac 0.4.0" in page
    assert ">Protected<" in page


def test_a_computer_that_sends_no_release_keeps_the_one_from_its_login(browser) -> None:
    """Every botrbac before 0.4.0 names its release only when it logs in."""
    started = browser.post(
        "/api/terminal/device", json={"hostname": "laptop", "os": "Linux", "version": "0.3.0"}
    ).json()
    token = dash.csrf(browser, f"/device?code={started['user_code']}")
    browser.post(
        "/device/approve",
        data={"csrf": token, "code": started["user_code"], "role_id": "read-only", "name": "old"},
    )
    issued = browser.post(
        "/api/terminal/token",
        data={
            "grant_type": api.DEVICE_GRANT,
            "device_code": started["device_code"],
        },
    ).json()
    _check_in(browser, issued, None)
    assert 'id="outdated-' in browser.get("/terminal").text


@pytest.mark.parametrize("sent", ["9.9.9<script>", "latest", "0.4.0-dev", "1" * 200])
def test_a_release_that_is_not_one_is_ignored(browser, sent) -> None:
    issued = connect_terminal(browser)
    _check_in(browser, issued, "0.4.0")
    _check_in(browser, issued, sent)
    assert "botrbac 0.4.0" in browser.get("/terminal").text


def test_the_role_keeps_its_version_when_only_the_site_is_newer(browser, monkeypatch) -> None:
    issued = connect_terminal(browser)
    before = _check_in(browser, issued, "0.4.0")
    monkeypatch.setattr(feature, "__version__", "0.5.0")
    after = _check_in(browser, issued, "0.4.0")
    assert (before["site_version"], after["site_version"]) == ("0.4.0", "0.5.0")
    assert before["version"] == after["version"]


def test_the_cli_names_its_release_and_doctor_compares(browser, monkeypatch, capsys) -> None:
    """Through the real client: a signed role, checked and cached, then doctor."""
    issued = connect_terminal(browser)
    client = http_client(browser.app)
    monkeypatch.setattr(main, "Api", lambda server=None: api.Api(server, client=client))
    api.Api(BASE_URL, client=client)._save(issued)

    for name in (main, api):
        monkeypatch.setattr(name, "__version__", "0.3.9")
    main.main(["doctor"])
    out = capsys.readouterr().out
    assert f"! botrbac 0.3.9 is older than {BASE_URL}, which runs 0.4.0" in out
    assert re.search(rf"fix: run the install command from {re.escape(BASE_URL)}/terminal", out)
    assert "botrbac 0.3.9" in browser.get("/terminal").text

    for name in (main, api):
        monkeypatch.setattr(name, "__version__", "0.4.0")
    main.main(["doctor"])
    assert "is older than" not in capsys.readouterr().out
    assert 'id="outdated-' not in browser.get("/terminal").text


def test_doctor_says_nothing_when_the_site_names_no_release(capsys) -> None:
    cache_policy(["*"])  # what a site from before 0.4.0 sends
    assert "site_version" not in state.read_json("policy.json")["policy"]
    main.main(["doctor"])
    assert "is older than" not in capsys.readouterr().out
