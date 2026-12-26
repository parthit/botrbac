"""What storing one upload of audit rows costs, and what a failure part of the way through
it leaves behind. Each store call is a network round trip in production, and the computer
gives up on an upload that takes too long, then sends the whole batch again."""

import json
import uuid

import httpx
import pytest

from botrbac_cli import api as cli_api
from botrbac_cli import chain
from botrbac_cli.queue import SEND_BATCH
from scoped_drive_mcp.store import MemoryStore
from scoped_drive_mcp.terminal import ingest
from scoped_drive_mcp.terminal.ingest import BATCH_MAX, DENIES_KEY, TerminalActivity
from tests.test_round_trips import TripCounter

NOW = 1_800_000_000.0
ME = "a@x.com"


def _rows(n: int, start: int = 1, prev: str = chain.GENESIS) -> list[dict]:
    out = []
    for seq in range(start, start + n):
        row = {
            "event_id": uuid.uuid4().hex,
            "ts": NOW - 60,
            "agent": "claude-code",
            "tool": "claude-code/Read",
            "decision": "deny" if seq % 7 == 0 else "allow",
            "reason": "ok",
            "role": "full",
        }
        chain.link(row, seq, prev)
        prev = row["row_hash"]
        out.append(row)
    return out


def _log(store) -> TerminalActivity:
    return TerminalActivity(store, clock=lambda: NOW, sleep=lambda _s: None)


def _send(log: TerminalActivity, rows: list[dict]) -> dict[str, int]:
    return log.add(ME, "t_1", "laptop", json.loads(json.dumps(rows)))


def _trips(store: TripCounter, send) -> tuple[dict[str, int], int]:
    before = len(store.trips)
    result = send()
    return result, len(store.trips) - before


@pytest.fixture
def store() -> TripCounter:
    store = TripCounter()
    _send(_log(store), _rows(1))  # the hourly trim is out of the way
    store.trips.clear()
    return store


def test_a_full_batch_costs_a_handful_of_store_calls(store) -> None:
    assert SEND_BATCH <= BATCH_MAX == 500
    log = _log(store)
    rows = _rows(BATCH_MAX, start=2, prev=log.chains.tip(ME, "t_1")[1])
    result, trips = _trips(store, lambda: _send(log, rows))
    assert result == {"accepted": 500, "duplicates": 0, "rejected": 0}
    assert trips <= 12, store.trips
    kept = log.recent(ME)
    assert len(kept) == 501 and {r["chain"] for r in kept} == {"ok"}
    blocked = store.lrange(DENIES_KEY.format(email=ME), 0, -1)
    assert len(blocked) == sum(r["decision"] == "deny" for r in rows)


def test_a_batch_that_is_already_stored_costs_even_less(store) -> None:
    log = _log(store)
    rows = _rows(BATCH_MAX, start=2, prev=log.chains.tip(ME, "t_1")[1])
    _send(log, rows)
    result, trips = _trips(store, lambda: _send(log, rows))
    assert result == {"accepted": 0, "duplicates": 500, "rejected": 0}
    assert trips <= 7, store.trips


def test_late_and_edited_rows_cost_one_more_read_at_most(store) -> None:
    log = _log(store)
    rows = _rows(400, start=2, prev=log.chains.tip(ME, "t_1")[1])
    _send(log, rows[::2])
    edited = [{**row, "reason": "edited"} for row in rows[:100:2]]
    for row in edited:
        chain.link(row, row["seq"], row["prev_hash"])
    result, trips = _trips(store, lambda: _send(log, rows[1::2] + edited))
    assert result == {"accepted": 200, "duplicates": 0, "rejected": 0, "edited": 50}
    assert trips <= 13, store.trips


class Refuses(MemoryStore):
    """`log_rows` in one step, as the real stores do it, and failing on the nth call."""

    fail_at = 0
    calls = 0

    def log_rows(self, rows, ex, also=None):
        self.calls += 1
        if self.calls == self.fail_at:
            raise httpx.ReadTimeout("The read operation timed out")
        return super().log_rows(rows, ex, also)


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_a_batch_cut_short_is_stored_whole_when_it_is_sent_again(monkeypatch, fail_at) -> None:
    """In parts, as a batch with long commands goes: what was stored keeps its place in the
    chain, what was not is taken as new, and no row is lost or taken for a gap."""
    monkeypatch.setattr(ingest, "PUSH_BYTES", 10_000)
    store = Refuses()
    log = _log(store)
    rows = _rows(100)
    store.fail_at = fail_at
    with pytest.raises(httpx.ReadTimeout):
        _send(log, rows)
    done = len(log.recent(ME))
    assert done < 100 and (done > 0) == (fail_at > 1)
    result = _send(log, rows)
    assert result == {"accepted": 100 - done, "duplicates": done, "rejected": 0}
    kept = log.recent(ME)
    assert sorted(r["seq"] for r in kept) == list(range(1, 101))
    assert {r["chain"] for r in kept} == {"ok"}
    state = log.chains.state(ME, "t_1")
    assert (state["seq"], state["ok"], state["missing"], state["forks"]) == (100, 100, 0, 0)


def test_the_computer_waits_longer_for_an_upload_than_for_anything_else(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("BOTRBAC_HOME", str(tmp_path))
    waits: list[dict] = []

    def answer(request: httpx.Request) -> httpx.Response:
        waits.append(request.extensions["timeout"])
        return httpx.Response(200, json={})

    client = httpx.Client(transport=httpx.MockTransport(answer), timeout=cli_api.TIMEOUT)
    api = cli_api.Api("https://rbac.self-hosted.test", client=client)
    monkeypatch.setattr(api, "_token", lambda force_refresh=False: "token")
    api.policy()
    api.send_audit({"rows": []})
    assert [w["read"] for w in waits] == [10.0, 30.0]
    assert waits[1]["connect"] == 10.0
