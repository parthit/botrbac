"""A few counters in the store, so an operator can see the last day without a log drain.

The log lines (observability.py) are the full record. These counters are a summary that
survives short-lived instances: how many tool calls ended in which way, how long they
took (a coarse histogram), how many requests failed, and when the clean-up last ran.

What is stored: numbers under fixed key names, and for the clean-up its time, duration
and the names of its jobs (constants from the code). Never an account, a tool name, a
file, a path or an address: nothing here can tell one person's use from another's.

Cost. One request makes at most ONE extra store round-trip, after its answer has been
sent, and most make none:

* A request that ran a tool call: one `incr` (the same atomic step the rate limiter
  uses), on the key for that call's outcome and latency bucket. Only a caller whose
  bearer was accepted and who is inside the `/mcp` rate limit gets that far, so the
  limit bounds these writes too. A request with several tool calls counts its first.
* A request that ended 5xx or 429 without a tool call: one `incr`, but no more than
  HTTP_BUDGET of them a minute per instance. Anyone can cause these (a flood of bad
  tokens ends in 429s), so past the budget they are only in the log.
* Every other request (pages, sign-in, 401s, 404s, health checks): nothing.

Nothing is read on any request path. Reads happen on the admin page, the admin JSON and
the token-protected Prometheus route, and the last one caches its answer.
"""

import hmac
import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from .observability import HTTP_COUNTED, TOOL_OUTCOMES
from .store import KeyValueStore
from .store.backends import read_many

logger = logging.getLogger(__name__)

SUMMARY_VERSION = 1
METRICS_PATH = "/internal/metrics"
ADMIN_METRICS_PATH = "/admin/metrics.json"
# The machine endpoint exists only with a secret at least this long (`openssl rand -hex 32`
# gives 64). A scraper sends it on every poll, so it is held to more than CRON_SECRET.
MIN_METRICS_TOKEN = 32

# Upper bounds of the latency buckets, in milliseconds. One more bucket holds the rest.
BUCKETS_MS = (100, 300, 1000, 3000, 10000)
# Counters are kept per UTC hour for this long, then expire on their own.
RETENTION_SECONDS = 8 * 24 * 3600
MAX_WINDOW_HOURS = 7 * 24
DEFAULT_WINDOW_HOURS = 24
# At most this many 5xx/429 answers are counted per instance per minute.
HTTP_BUDGET = 30
HTTP_BUDGET_WINDOW = 60.0
# How long the Prometheus text is reused, so a scraper cannot make this instance read
# the store on every poll.
SCRAPE_TTL = 15.0
JOB_TTL = 90 * 24 * 3600
_READ_BATCH = 800

_REFUSALS = {
    "refused_role": "role",
    "refused_allowlist": "allowlist",
    "refused_other": "other",
}


def usable_metrics_token(secret: str | None) -> str | None:
    secret = (secret or "").strip()
    return secret if len(secret) >= MIN_METRICS_TOKEN else None


def bucket_of(ms: float) -> int:
    """Which latency bucket a duration falls in: an index into BUCKETS_MS, or one past
    its end for anything slower."""
    for index, bound in enumerate(BUCKETS_MS):
        if ms <= bound:
            return index
    return len(BUCKETS_MS)


def _hour(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y%m%d%H")


def _tool_key(hour: str, outcome: str, bucket: int) -> str:
    return f"metrics:{hour}:t:{outcome}:{bucket}"


def _http_key(hour: str, outcome: str) -> str:
    return f"metrics:{hour}:h:{outcome}"


def _job_key(name: str) -> str:
    return f"metrics:job:{name}"


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds")


class Metrics:
    """The counters. `store` is the app's own (prefixed) store; `enabled` False keeps
    every write off (METRICS_COUNTERS=0) and the summary then says so."""

    def __init__(
        self,
        store: KeyValueStore,
        *,
        enabled: bool = True,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.enabled = enabled
        self.clock = clock
        self._lock = threading.Lock()
        self._budget_started = float("-inf")
        self._budget_used = 0
        self._scrapes: dict[int, tuple[float, str]] = {}

    # -- writing ---------------------------------------------------------------

    def request_finished(self, *, tool: tuple[str, float] | None, outcome: str) -> None:
        """Count one finished request: at most one store write (observability.RequestSink)."""
        if not self.enabled:
            return
        if tool is not None:
            self.count_tool(*tool)
        elif outcome in HTTP_COUNTED and self._within_budget():
            self.store.incr(_http_key(_hour(self.clock()), outcome), RETENTION_SECONDS)

    def count_tool(self, outcome: str, ms: float) -> None:
        if not self.enabled:
            return
        if outcome not in TOOL_OUTCOMES:
            outcome = "error"
        key = _tool_key(_hour(self.clock()), outcome, bucket_of(ms))
        self.store.incr(key, RETENTION_SECONDS)

    def _within_budget(self) -> bool:
        now = time.monotonic()
        with self._lock:
            if now - self._budget_started >= HTTP_BUDGET_WINDOW:
                self._budget_started, self._budget_used = now, 0
            if self._budget_used >= HTTP_BUDGET:
                return False
            self._budget_used += 1
            return True

    def record_job(
        self, name: str, *, ok: bool, duration_ms: float, failed: list[str], jobs: list[str]
    ) -> None:
        """Remember how a scheduled job's last run went. Never raises: a job that worked
        must not be reported as failed because its note could not be saved."""
        if not self.enabled:
            return
        note = {
            "at": _iso(self.clock()),
            "ok": ok,
            "duration_ms": round(duration_ms),
            "jobs": sorted(jobs),
            "failed": sorted(failed),
        }
        try:
            self.store.set(_job_key(name), json.dumps(note, separators=(",", ":")), ex=JOB_TTL)
        except Exception as exc:  # noqa: BLE001 - see the docstring
            logger.warning("could not save the %s run note (%s)", name, type(exc).__name__)

    # -- reading ---------------------------------------------------------------

    def last_job(self, name: str) -> dict[str, Any] | None:
        raw = self.store.get(_job_key(name))
        if not raw:
            return None
        try:
            note = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(note, dict):
            return None
        return {
            "at": str(note.get("at") or "")[:40],
            "ok": note.get("ok") is True,
            "duration_ms": _count(note.get("duration_ms")),
            "jobs": _names(note.get("jobs")),
            "failed": _names(note.get("failed")),
        }

    def summary(self, hours: int = DEFAULT_WINDOW_HOURS) -> dict[str, Any]:
        """Totals for the last `hours` UTC hours, the current (unfinished) one included."""
        hours = max(1, min(int(hours), MAX_WINDOW_HOURS))
        now = self.clock()
        stamps = [_hour(now - 3600 * back) for back in range(hours)]
        buckets = range(len(BUCKETS_MS) + 1)
        keys: list[tuple[str, str, int | None]] = []  # (key, outcome, bucket or None: http)
        for stamp in stamps:
            keys += [
                (_tool_key(stamp, outcome, bucket), outcome, bucket)
                for outcome in TOOL_OUTCOMES
                for bucket in buckets
            ]
            keys += [(_http_key(stamp, outcome), outcome, None) for outcome in HTTP_COUNTED]
        by_outcome = dict.fromkeys(TOOL_OUTCOMES, 0)
        histogram = [0 for _ in buckets]
        http = dict.fromkeys(HTTP_COUNTED, 0)
        for start in range(0, len(keys), _READ_BATCH):
            batch = keys[start : start + _READ_BATCH]
            values = read_many(self.store, [(key, None) for key, _, _ in batch])
            for (_, outcome, bucket), raw in zip(batch, values, strict=True):
                count = _count(raw)
                if bucket is None:
                    http[outcome] += count
                else:
                    by_outcome[outcome] += count
                    histogram[bucket] += count
        total = sum(by_outcome.values())
        return {
            "version": SUMMARY_VERSION,
            "generated_at": _iso(now),
            "window_hours": hours,
            "counters_enabled": self.enabled,
            "tool_calls": {
                "total": total,
                "by_outcome": by_outcome,
                "refusals": {label: by_outcome[outcome] for outcome, label in _REFUSALS.items()},
                "errors": by_outcome["error"],
                "upstream_failures": by_outcome["upstream_error"],
                "rate_limited": by_outcome["rate_limited"],
                "latency": {
                    "buckets_le_ms": [*BUCKETS_MS, None],
                    "counts": histogram,
                    "p50": percentile(histogram, 0.50),
                    "p95": percentile(histogram, 0.95),
                },
            },
            "http": {
                "errors": http["error"] + http["exception"],
                "rate_limited": http["rate_limited"],
            },
            "jobs": {"sweep": self.last_job("sweep")},
        }

    def prometheus(self, hours: int = DEFAULT_WINDOW_HOURS) -> str:
        """The summary as Prometheus text. Gauges, not counters: each is a total over the
        window, which goes down again as hours leave it."""
        hours = max(1, min(int(hours), MAX_WINDOW_HOURS))
        now = time.monotonic()
        with self._lock:
            cached = self._scrapes.get(hours)
            if cached is not None and now - cached[0] < SCRAPE_TTL:
                return cached[1]
        text = prometheus_text(self.summary(hours))
        with self._lock:
            self._scrapes[hours] = (now, text)
        return text


def _count(raw: object) -> int:
    try:
        return max(0, int(str(raw))) if raw is not None else 0
    except ValueError:
        return 0


def _names(raw: object) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(name)[:60] for name in raw[:20]]


def percentile(histogram: list[int], q: float) -> dict[str, int] | None:
    """Where the q-th percentile falls, as well as buckets can say: `{"le_ms": 300}`
    (at or under 300 ms), `{"gt_ms": 10000}` (in the open last bucket), or None with no
    data."""
    total = sum(histogram)
    if total <= 0:
        return None
    need = q * total
    seen = 0
    for index, count in enumerate(histogram):
        seen += count
        if seen >= need:
            if index < len(BUCKETS_MS):
                return {"le_ms": BUCKETS_MS[index]}
            break
    return {"gt_ms": BUCKETS_MS[-1]}


def prometheus_text(summary: dict[str, Any]) -> str:
    window = f"{summary['window_hours']}h"
    tools = summary["tool_calls"]
    lines = [
        "# HELP botrbac_tool_calls Tool calls in the window, by outcome class.",
        "# TYPE botrbac_tool_calls gauge",
    ]
    for outcome, count in tools["by_outcome"].items():
        lines.append(f'botrbac_tool_calls{{window="{window}",outcome="{outcome}"}} {count}')
    lines += [
        "# HELP botrbac_tool_call_duration_ms_bucket Tool calls in the window at or under "
        "each duration (cumulative).",
        "# TYPE botrbac_tool_call_duration_ms_bucket gauge",
    ]
    running = 0
    for bound, count in zip(
        tools["latency"]["buckets_le_ms"], tools["latency"]["counts"], strict=True
    ):
        running += count
        le = "+Inf" if bound is None else str(bound)
        lines.append(
            f'botrbac_tool_call_duration_ms_bucket{{window="{window}",le="{le}"}} {running}'
        )
    lines += [
        "# HELP botrbac_http_errors Requests answered 5xx in the window (counted up to a "
        "per-instance budget).",
        "# TYPE botrbac_http_errors gauge",
        f'botrbac_http_errors{{window="{window}"}} {summary["http"]["errors"]}',
        "# HELP botrbac_http_rate_limited Requests answered 429 in the window (counted up "
        "to a per-instance budget).",
        "# TYPE botrbac_http_rate_limited gauge",
        f'botrbac_http_rate_limited{{window="{window}"}} {summary["http"]["rate_limited"]}',
    ]
    sweep = summary["jobs"].get("sweep")
    if sweep:
        at = _epoch(sweep["at"])
        lines += [
            "# HELP botrbac_sweep_last_run_timestamp_seconds When the clean-up last ran.",
            "# TYPE botrbac_sweep_last_run_timestamp_seconds gauge",
            f"botrbac_sweep_last_run_timestamp_seconds {at}",
            "# HELP botrbac_sweep_last_run_ok 1 when every clean-up job of the last run worked.",
            "# TYPE botrbac_sweep_last_run_ok gauge",
            f"botrbac_sweep_last_run_ok {1 if sweep['ok'] else 0}",
            "# HELP botrbac_sweep_last_run_duration_ms How long the last clean-up run took.",
            "# TYPE botrbac_sweep_last_run_duration_ms gauge",
            f"botrbac_sweep_last_run_duration_ms {sweep['duration_ms']}",
        ]
    return "\n".join(lines) + "\n"


def _epoch(iso: str) -> int:
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except ValueError:
        return 0


def window_hours(request: Request) -> int:
    """`?hours=` (1 to 168), else a day. Anything that is not a number is a day."""
    raw = request.query_params.get("hours", "")
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 4 else DEFAULT_WINDOW_HOURS


def prometheus_route(secret: str, metrics: Metrics) -> Route:
    """`GET /internal/metrics` for a scraper that sends `Authorization: Bearer <secret>`.
    The secret is compared before anything is read, in constant time."""
    expected = f"Bearer {secret}".encode()

    async def scrape(request: Request) -> Response:
        sent = (request.headers.get("authorization") or "").encode()
        if not hmac.compare_digest(sent, expected):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        hours = window_hours(request)
        try:
            text = await anyio.to_thread.run_sync(metrics.prometheus, hours)
        except Exception as exc:  # noqa: BLE001 - the store is away: say so, not why
            logger.warning("metrics could not be read (%s)", type(exc).__name__)
            return JSONResponse({"error": "unavailable"}, status_code=503)
        return PlainTextResponse(
            text,
            media_type="text/plain; version=0.0.4; charset=utf-8",
            headers={"cache-control": "no-store"},
        )

    return Route(METRICS_PATH, scrape, methods=["GET"])
