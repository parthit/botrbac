"""The store counters (src/botrbac_server/metrics.py), the admin's view of them, the
token-protected Prometheus route, and what the clean-up run leaves for the admin page."""

import json
import threading

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from botrbac_server import metrics as m
from botrbac_server import ops
from botrbac_server.observability import TOOL_OUTCOMES
from botrbac_server.server import build_app
from botrbac_server.store import MemoryStore, PrefixedStore
from tests.conftest import OWNER_EMAIL, FakeClock, build_tree, make_settings
from tests.dash import client, login, mcp_call

TOKEN = "metrics-token-for-tests-0123456789abcdef"  # 40 characters
CRON = "cron-secret-for-tests-0123456789"
HOUR = 3600


class Trips(MemoryStore):
    """A MemoryStore that writes down each call a real store would make a round trip for."""

    def __init__(self) -> None:
        super().__init__()
        self.trips: list[str] = []
        self.fail = False

    def _note(self, what: str) -> None:
        if self.fail:
            raise ConnectionError("redis://user:hunter2@store.example is away")
        self.trips.append(what)

    def get(self, key: str) -> str | None:
        self._note(f"get {key}")
        return super().get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._note(f"set {key}")
        super().set(key, value, ex)

    def incr(self, key: str, ex: int) -> int:
        self._note(f"incr {key}")
        return super().incr(key, ex)

    def read_many(self, reads):
        self._note("read_many")
        return [MemoryStore.get(self, key) for key, _ in reads]


def metric_trips(store: Trips) -> list[str]:
    return [t for t in store.trips if ":metrics:" in t]


@pytest.fixture
def store() -> Trips:
    return Trips()


def app_with(store, **settings):
    return build_app(make_settings(**settings), build_tree(), store=store)


# ---- counting ----


def test_buckets() -> None:
    assert [m.bucket_of(ms) for ms in (0, 100, 100.1, 300, 999, 3000, 10000, 10001)] == [
        0,
        0,
        1,
        1,
        2,
        3,
        4,
        5,
    ]


def test_a_tool_call_costs_exactly_one_extra_write_and_no_read(store) -> None:
    c = TestClient(app_with(store))
    mcp_call(c, "read_file", file_id="notes-txt")  # warm: connection bookkeeping
    store.trips.clear()
    mcp_call(c, "read_file", file_id="notes-txt")
    assert [t.split()[0] for t in metric_trips(store)] == ["incr"]
    (key,) = metric_trips(store)
    # Fixed parts only: the hour, "t", an outcome class, a bucket number.
    hour, kind, outcome, bucket = key.split(":metrics:")[1].split(":")
    assert hour.isdigit() and len(hour) == 10 and kind == "t"
    assert outcome == "ok" and bucket in {"0", "1", "2", "3", "4", "5"}


def test_requests_that_are_not_tool_calls_touch_no_counter(store) -> None:
    c = TestClient(app_with(store), follow_redirects=False)
    for _ in range(50):
        assert c.get("/health").status_code == 200
        assert c.get("/login").status_code == 200
        assert c.get("/no-such-page").status_code in (303, 404)
        assert c.post("/mcp", json={}).status_code == 401  # no token
        assert c.post("/mcp", json={}, headers={"Authorization": "Bearer x"}).status_code == 401
    assert metric_trips(store) == []


def test_an_anonymous_flood_of_429s_is_counted_up_to_a_budget_per_instance(store) -> None:
    c = TestClient(app_with(store, mcp_rate_limit=2, mcp_rate_window_seconds=600))
    statuses = [
        c.post("/mcp", json={}, headers={"Authorization": "Bearer made-up"}).status_code
        for _ in range(m.HTTP_BUDGET * 3)
    ]
    assert statuses.count(429) > m.HTTP_BUDGET
    writes = metric_trips(store)
    assert len(writes) == m.HTTP_BUDGET
    assert all(t.startswith("incr ") and t.endswith(":h:rate_limited") for t in writes)


def test_the_budget_refills_after_its_window(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: now[0])
    metrics = m.Metrics(MemoryStore())
    for _ in range(m.HTTP_BUDGET + 20):
        metrics.request_finished(tool=None, outcome="error")
    assert metrics.summary(1)["http"]["errors"] == m.HTTP_BUDGET
    now[0] += m.HTTP_BUDGET_WINDOW + 1
    metrics.request_finished(tool=None, outcome="error")
    assert metrics.summary(1)["http"]["errors"] == m.HTTP_BUDGET + 1


def test_only_failures_are_counted_for_plain_requests() -> None:
    metrics = m.Metrics(MemoryStore())
    for outcome in ("ok", "client_error", "unauthenticated"):
        metrics.request_finished(tool=None, outcome=outcome)
    metrics.request_finished(tool=None, outcome="exception")
    metrics.request_finished(tool=None, outcome="rate_limited")
    assert metrics.summary(1)["http"] == {"errors": 1, "rate_limited": 1}


def test_counters_under_concurrent_increments() -> None:
    store = MemoryStore()
    metrics = m.Metrics(PrefixedStore(store))
    threads, per_thread = 16, 240
    outcomes = ("ok", "refused_role", "refused_allowlist", "error")
    durations = (5.0, 250.0, 2500.0, 60000.0)
    start = threading.Barrier(threads)

    def work(index: int) -> None:
        start.wait()
        for n in range(per_thread):
            metrics.request_finished(
                tool=(outcomes[(index + n) % 4], durations[n % 4]), outcome="ok"
            )

    workers = [threading.Thread(target=work, args=(i,)) for i in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    summary = metrics.summary(1)["tool_calls"]
    assert summary["total"] == threads * per_thread
    assert sum(summary["latency"]["counts"]) == threads * per_thread
    assert [summary["by_outcome"][name] for name in outcomes] == [threads * per_thread // 4] * 4
    assert summary["latency"]["counts"] == [960, 960, 0, 960, 0, 960]


def test_a_store_failure_never_reaches_the_caller(store, caplog) -> None:
    c = TestClient(app_with(store))
    mcp_call(c, "read_file", file_id="notes-txt")
    real = store.incr

    def flaky(key: str, ex: int) -> int:
        if ":metrics:" in key:
            raise ConnectionError("redis://user:hunter2@store.example is away")
        return real(key, ex)

    store.incr = flaky  # type: ignore[method-assign]
    result = mcp_call(c, "read_file", file_id="notes-txt")
    assert result.get("isError") is not True
    assert "metrics sink failed (ConnectionError)" in caplog.text
    assert "hunter2" not in caplog.text


def test_counters_can_be_switched_off(store) -> None:
    c = TestClient(app_with(store, metrics_counters=False, cron_secret=CRON))
    mcp_call(c, "read_file", file_id="notes-txt")
    assert c.get("/internal/sweep", headers={"Authorization": f"Bearer {CRON}"}).status_code == 200
    assert metric_trips(store) == []
    assert c.app.state.metrics.summary()["counters_enabled"] is False


def test_an_unknown_outcome_is_counted_as_an_error_not_as_a_new_key(store) -> None:
    metrics = m.Metrics(PrefixedStore(store))
    metrics.count_tool("alice@example.com wrote payroll.txt", 5)
    (key,) = metric_trips(store)
    assert key.endswith(":t:error:0") and "alice" not in key


# ---- the summary ----


def test_summary_adds_up_hours_and_derives_percentiles() -> None:
    clock = FakeClock()
    clock.now = 1_800_000_000.0
    metrics = m.Metrics(MemoryStore(), clock=clock)
    for _ in range(90):
        metrics.count_tool("ok", 50)
    clock.advance(HOUR)
    for _ in range(6):
        metrics.count_tool("refused_allowlist", 200)
    for _ in range(2):
        metrics.count_tool("refused_role", 200)
    metrics.count_tool("upstream_error", 2000)
    metrics.count_tool("error", 20000)
    summary = metrics.summary(24)
    calls = summary["tool_calls"]
    assert summary["version"] == 1 and summary["window_hours"] == 24
    assert calls["total"] == 100
    assert calls["refusals"] == {"role": 2, "allowlist": 6, "other": 0}
    assert (calls["errors"], calls["upstream_failures"], calls["rate_limited"]) == (1, 1, 0)
    assert set(calls["by_outcome"]) == set(TOOL_OUTCOMES)
    assert calls["latency"]["buckets_le_ms"] == [100, 300, 1000, 3000, 10000, None]
    assert calls["latency"]["counts"] == [90, 8, 0, 1, 0, 1]
    assert calls["latency"]["p50"] == {"le_ms": 100} and calls["latency"]["p95"] == {"le_ms": 300}
    # One hour back only: the first hour's calls are outside the window.
    assert metrics.summary(1)["tool_calls"]["total"] == 10
    # Past the retention nothing is left to count.
    clock.advance(m.RETENTION_SECONDS + HOUR)
    assert metrics.summary(m.MAX_WINDOW_HOURS)["tool_calls"]["total"] == 0


def test_percentiles_at_the_edges() -> None:
    assert m.percentile([0, 0, 0, 0, 0, 0], 0.95) is None
    assert m.percentile([0, 0, 0, 0, 0, 3], 0.5) == {"gt_ms": 10000}
    assert m.percentile([1, 0, 0, 0, 0, 0], 0.95) == {"le_ms": 100}
    assert m.percentile([94, 0, 0, 0, 0, 6], 0.95) == {"gt_ms": 10000}


def test_summary_window_is_clamped_and_read_in_a_few_round_trips(store) -> None:
    metrics = m.Metrics(PrefixedStore(store))
    assert metrics.summary(0)["window_hours"] == 1
    assert metrics.summary(10**6)["window_hours"] == m.MAX_WINDOW_HOURS
    store.trips.clear()
    metrics.summary(24)
    assert store.trips.count("read_many") <= 3 and len(store.trips) <= 4


def test_garbage_in_the_store_reads_as_zero() -> None:
    store = MemoryStore()
    metrics = m.Metrics(store)
    metrics.count_tool("ok", 5)
    key = next(k for k in store._values if k.startswith("metrics:"))
    store.set(key, "not a number")
    store.set("metrics:job:sweep", "{broken")
    summary = metrics.summary(1)
    assert summary["tool_calls"]["total"] == 0 and summary["jobs"]["sweep"] is None


# ---- the admin's view: the same door as /admin ----


def test_admin_metrics_json_for_the_admin(p2_app) -> None:
    c = client(p2_app)
    login(c)
    r = c.get(m.ADMIN_METRICS_PATH)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["tool_calls"]["total"] == 0 and body["jobs"] == {"sweep": None}
    assert c.get(m.ADMIN_METRICS_PATH + "?hours=3").json()["window_hours"] == 3
    assert c.get(m.ADMIN_METRICS_PATH + "?hours=zebra").json()["window_hours"] == 24
    assert OWNER_EMAIL not in r.text


def test_admin_metrics_signed_out_behaves_exactly_as_admin(p2_app) -> None:
    c = client(p2_app)
    page, data = c.get("/admin"), c.get(m.ADMIN_METRICS_PATH)
    assert page.status_code == data.status_code == 303
    assert page.headers["location"] == data.headers["location"] == "/login?next=%2Fadmin"
    assert data.content == page.content


def test_admin_metrics_for_someone_else_behaves_exactly_as_admin(p2_app) -> None:
    c = client(p2_app)
    login(c, "eve-code")
    c.get("/overview")  # shows the sign-in message, so the two pages below match
    page, data = c.get("/admin"), c.get(m.ADMIN_METRICS_PATH)
    assert page.status_code == data.status_code == 404
    assert data.headers["content-type"] == page.headers["content-type"]
    assert "tool_calls" not in data.text and "Page not found" in data.text
    strip = lambda text: text.replace(m.ADMIN_METRICS_PATH, "/admin")  # noqa: E731
    assert strip(data.text) == strip(page.text)
    # No other method opens it either.
    assert c.post(m.ADMIN_METRICS_PATH).status_code in (403, 404, 405)


def test_a_bearer_token_does_not_open_the_admin_json(p2_app) -> None:
    from tests.conftest import TOKENS

    c = client(p2_app)
    r = c.get(m.ADMIN_METRICS_PATH, headers={"Authorization": f"Bearer {TOKENS['admin']}"})
    assert r.status_code == 303


def test_the_admin_page_shows_the_numbers(p2_app) -> None:
    c = client(p2_app)
    login(c)
    metrics = p2_app.state.metrics
    for _ in range(3):
        metrics.count_tool("ok", 40)
    metrics.count_tool("refused_allowlist", 40)
    metrics.record_job("sweep", ok=False, duration_ms=12, failed=["held_file_pieces"], jobs=["a"])
    page = c.get("/admin").text
    section = page[page.index('id="operations"') :]
    assert "<td>4</td>" in section
    assert "0 by access level, 1 outside the allowed list, 0 other" in section
    assert "half within 100 ms" in section
    assert "Failed" in section and "held_file_pieces" in section
    assert 'href="/admin/metrics.json"' in section


def test_the_admin_page_still_opens_when_the_counters_cannot_be_read(p2_app, monkeypatch) -> None:
    c = client(p2_app)
    login(c)

    def away(hours: int = 24):
        raise ConnectionError("redis://user:hunter2@store.example is away")

    monkeypatch.setattr(p2_app.state.metrics, "summary", away)
    page = c.get("/admin")
    assert page.status_code == 200 and "could not be read just now" in page.text
    data = c.get(m.ADMIN_METRICS_PATH)
    assert data.status_code == 503 and data.json() == {"error": "unavailable"}
    assert "hunter2" not in page.text + data.text


# ---- the Prometheus route ----


@pytest.mark.parametrize(
    "value", [None, "", "   ", "short", "x" * 31, " " * 40, "  " + "x" * 31 + "  "]
)
def test_the_metrics_route_does_not_exist_without_a_long_secret(value) -> None:
    assert m.usable_metrics_token(value) is None
    c = TestClient(app_with(MemoryStore(), metrics_token=value), follow_redirects=False)
    r = c.get(m.METRICS_PATH, headers={"Authorization": f"Bearer {value}"})
    # Falls through to the dashboard like any unknown path.
    assert r.status_code in (303, 404) and "botrbac_" not in r.text


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        "Bearer wrong-token-of-the-very-same-length-!!!!!",
        TOKEN,
        f"bearer {TOKEN}",
        f"Bearer {TOKEN} ",
        f"Bearer {TOKEN[:-1]}",
        f"Basic {TOKEN}",
        "Bearer é",
    ],
)
def test_the_metrics_route_needs_the_exact_bearer_and_reads_nothing_first(store, header) -> None:
    c = TestClient(app_with(store, metrics_token=TOKEN))
    store.trips.clear()
    headers = {} if header is None else {"Authorization": header.encode("utf-8")}
    r = c.get(m.METRICS_PATH, headers=headers)
    assert r.status_code == 401 and r.json() == {"error": "unauthorized"}
    assert store.trips == []
    assert c.get(m.METRICS_PATH + f"?token={TOKEN}").status_code == 401
    assert c.post(m.METRICS_PATH, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 405


def test_the_metrics_route_serves_prometheus_text_and_caches_it(store) -> None:
    c = TestClient(app_with(store, metrics_token=TOKEN, cron_secret=CRON))
    mcp_call(c, "read_file", file_id="notes-txt")
    assert mcp_call(c, "trash_file", file_id="notes-txt")["isError"] is True  # by role
    assert c.get("/internal/sweep", headers={"Authorization": f"Bearer {CRON}"}).status_code == 200
    good = {"Authorization": f"Bearer {TOKEN}"}
    store.trips.clear()
    r = c.get(m.METRICS_PATH, headers=good)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain; version=0.0.4")
    text = r.text
    assert 'botrbac_tool_calls{window="24h",outcome="ok"} 1' in text
    assert 'botrbac_tool_calls{window="24h",outcome="refused_role"} 1' in text
    assert 'botrbac_tool_call_duration_ms_bucket{window="24h",le="+Inf"} 2' in text
    assert "botrbac_sweep_last_run_ok 1" in text
    assert "botrbac_sweep_last_run_timestamp_seconds 1" in text
    for line in text.splitlines():
        assert line.startswith(("# HELP ", "# TYPE ", "botrbac_")), line
    reads = len(store.trips)
    assert 0 < reads <= 4
    # A scraper polling every second makes this instance read the store once per TTL.
    for _ in range(20):
        assert c.get(m.METRICS_PATH, headers=good).text == text
    assert len(store.trips) == reads
    assert c.get(m.METRICS_PATH + "?hours=1", headers=good).status_code == 200


def test_the_metrics_route_says_unavailable_when_the_store_is_down(store, caplog) -> None:
    c = TestClient(app_with(store, metrics_token=TOKEN))
    store.fail = True
    r = c.get(m.METRICS_PATH, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 503 and r.json() == {"error": "unavailable"}
    assert "hunter2" not in r.text + caplog.text


# ---- the clean-up run leaves a note ----


def test_a_sweep_run_is_recorded_with_its_result_and_duration() -> None:
    store = MemoryStore()
    c = TestClient(app_with(store, cron_secret=CRON))
    metrics = c.app.state.metrics
    assert metrics.last_job("sweep") is None
    assert c.get("/internal/sweep").status_code == 401
    assert metrics.last_job("sweep") is None  # a refused call is not a run
    assert c.get("/internal/sweep", headers={"Authorization": f"Bearer {CRON}"}).status_code == 200
    note = metrics.last_job("sweep")
    assert note is not None and note["ok"] is True and note["failed"] == []
    assert note["jobs"] == ["due", "organizations", "unlisted_connections", "unused_approvals"]
    assert note["duration_ms"] >= 0
    assert note["at"].startswith("20") and note["at"].endswith("+00:00")


def test_a_failed_sweep_is_recorded_as_failed_with_the_job_names_only() -> None:
    metrics = m.Metrics(MemoryStore())

    def broken() -> int:
        raise RuntimeError("blob store at https://user:hunter2@blob.example is away")

    route = ops.sweep_route(CRON, {"good": lambda: 3, "broken": broken}, note=metrics.record_job)
    c = TestClient(Starlette(routes=[route]))
    r = c.get("/internal/sweep", headers={"Authorization": f"Bearer {CRON}"})
    assert r.status_code == 500 and r.json() == {"status": "failed"}
    note = metrics.last_job("sweep")
    assert note == {
        "at": note["at"],
        "ok": False,
        "duration_ms": note["duration_ms"],
        "jobs": ["broken", "good"],
        "failed": ["broken"],
    }
    assert "hunter2" not in json.dumps(note)


def test_a_note_that_cannot_be_saved_does_not_fail_the_sweep(store, caplog) -> None:
    metrics = m.Metrics(PrefixedStore(store))
    route = ops.sweep_route(CRON, {"good": lambda: 1}, note=metrics.record_job)
    c = TestClient(Starlette(routes=[route]))
    store.fail = True
    r = c.get("/internal/sweep", headers={"Authorization": f"Bearer {CRON}"})
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert "could not save the sweep run note (ConnectionError)" in caplog.text
    assert "hunter2" not in caplog.text


def test_a_note_that_raises_does_not_fail_the_sweep_either(caplog) -> None:
    def note(name: str, **how: object) -> None:
        raise RuntimeError("store at https://user:hunter2@kv.example is away")

    route = ops.sweep_route(CRON, {"good": lambda: 1}, note=note)
    c = TestClient(Starlette(routes=[route]))
    r = c.get("/internal/sweep", headers={"Authorization": f"Bearer {CRON}"})
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert "could not note the sweep run (RuntimeError)" in caplog.text
    assert "hunter2" not in caplog.text
