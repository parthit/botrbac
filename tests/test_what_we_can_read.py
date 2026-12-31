"""/docs/what-we-can-read says, for each service and each part, what the server can read. The
lists it is held to come from the code, so a new service or part without a row fails here."""

import re
from pathlib import Path

import pytest

from botrbac_server.connections import CONNECTIONS
from botrbac_server.handoffs import code, records, service
from botrbac_server.policy import HOUR_PARTS
from tests.dash import client

PATH = "/docs/what-we-can-read"


@pytest.fixture
def page(p2_app) -> str:
    return client(p2_app).get(PATH).text


def _rows(page: str) -> dict[str, list[str]]:
    """What each row is about (its data-reads) -> the words in its cells."""
    rows: dict[str, list[str]] = {}
    for about, row in re.findall(r'<tr data-reads="([^"]+)">(.*?)</tr>', page, re.S):
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row)]
        assert cells and all(cells), f"{about}: an empty cell"
        for name in about.split():
            assert name not in rows, f"{name} has two rows"
            rows[name] = cells
    return rows


def test_every_service_and_part_has_a_row(page: str) -> None:
    # Every service a person can connect, and every part an assistant's tools belong to
    # (policy.py: a tool that is in none of them fails a test of its own).
    missing = (set(CONNECTIONS) | set(HOUR_PARTS)) - set(_rows(page))
    assert not missing, f"say on {PATH} what the server can read of: {sorted(missing)}"


def test_a_service_that_opens_the_whole_account_says_so(page: str) -> None:
    rows = _rows(page)
    for key, connection in CONNECTIONS.items():
        opens = rows[key][0]
        says_whole = re.search(r"whole|\ball your|your account can see", opens, re.I)
        assert bool(says_whole) == bool(connection.whole), f"{key}: {opens}"


def test_the_page_says_that_the_server_can_open_what_it_encrypts(page: str) -> None:
    assert "encrypted does not mean that we can’t read it" in page


def test_the_home_page_links_to_it(p2_app) -> None:
    home = client(p2_app).get("/").text
    assert f'href="{PATH}">See exactly what we can read</a>' in home


def test_every_kind_of_handoff_has_a_row_with_its_label(page: str) -> None:
    """The kinds are the ones the server writes a record of, the labels the ones it shows."""
    written = "".join(Path(m.__file__).read_text(encoding="utf-8") for m in (service, code))
    kinds = set(re.findall(r'\b_blank\(.*"(\w+)"\)', written))
    assert {"files", "code"} <= kinds, "no kinds found; read handoffs/service.py"
    rows = _rows(page)
    # HOUR_PARTS has a "files" too, the files an assistant reads: a handoff's row says its own.
    said = {
        about.removeprefix("handoff-"): cells[0]
        for about, cells in rows.items()
        if about.startswith("handoff-")
    }
    assert {name.removesuffix("-sealed") for name in said} == kinds
    for name, label in said.items():
        assert label == records.protection({"sealed": name.endswith("-sealed")}), name
    labels = {v for v in vars(records).values() if isinstance(v, str) and "can open it" in v}
    assert set(said.values()) == labels


# Everything the handoff code keeps, by the name in its key, and the row that speaks of it.
KEPT = {
    "rec": "handoff-files",
    "of": "handoff-files",
    "talk": "handoff-files",
    "invite": "handoff-files",
    "part": "handoff-code",
    "list": "shared-list",
    "tasks": "shared-list",
}


def test_all_that_handoffs_keep_has_a_row(page: str) -> None:
    folder = Path(service.__file__).parent
    source = "".join(one.read_text(encoding="utf-8") for one in sorted(folder.glob("*.py")))
    kept = set(re.findall(r'"handoff:(\w+):', source)) - {"key"}  # public keys: nothing to read
    assert kept == set(KEPT), f"say on {PATH} what the server can read of: {kept ^ set(KEPT)}"
    assert set(KEPT.values()) <= set(_rows(page))
