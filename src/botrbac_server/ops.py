"""Operational endpoints: readiness and scheduled housekeeping.

* `GET /health/ready` says whether this instance can reach its store. `/health` stays a
  pure liveness check (the process answers), so a store outage does not make a platform
  restart instances that are fine.
* `GET /internal/sweep` runs the clean-up jobs. A Vercel cron calls it once a day
  (`crons` in vercel.json) with `Authorization: Bearer $CRON_SECRET`. Every job also
  runs opportunistically inside ordinary requests; the cron is what makes clean-up
  happen on a deployment nobody happens to be writing to.
* `GET /internal/tick`, with the same secret, does what has fallen due (events/due.py):
  webhook tries that failed, and what waits for a time. Any scheduler may call it as often
  as every minute, and two calls at once are fine. `botrbac serve` does it by itself.

No endpoint here says anything about configuration, counts or errors in its body: those
go to the log.
"""

import hmac
import logging
import threading
import time
from collections.abc import Callable, Mapping

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .errors import report_exception

logger = logging.getLogger(__name__)

READY_PATH = "/health/ready"
SWEEP_PATH = "/internal/sweep"
TICK_PATH = "/internal/tick"
# The readiness answer is reused for this long, so the public route cannot be used to
# make this instance send the store a request per call.
READY_TTL = 5.0
# Vercel recommends at least 16 characters; a shorter one is treated as not set.
MIN_CRON_SECRET = 16

SweepJob = Callable[[], int | None]
# Told how each run went (metrics.Metrics.record_job), so the admin page can show it.
SweepNote = Callable[..., None]


def store_check(
    ping: Callable[[], object], *, clock: Callable[[], float] = time.monotonic
) -> Callable[[], bool]:
    """Whether the store answers, asked at most once in READY_TTL seconds however often it
    is called. `ping` makes one cheap read and raises if the store cannot be reached."""
    lock = threading.Lock()
    state: dict[str, float | bool] = {"at": float("-inf"), "ok": False}

    def check() -> bool:
        with lock:
            if clock() - float(state["at"]) < READY_TTL:
                return bool(state["ok"])
            try:
                ping()
                ok = True
            except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
                # The driver's message can carry the connection URL: the type is enough.
                logger.warning("readiness check failed (%s)", type(exc).__name__)
                ok = False
            state["at"], state["ok"] = clock(), ok
            return ok

    return check


def readiness_route(
    ping: Callable[[], object], *, clock: Callable[[], float] = time.monotonic
) -> Route:
    """The readiness probe: 503 while the store cannot be reached (see `store_check`)."""
    check = store_check(ping, clock=clock)

    async def ready(_: Request) -> JSONResponse:
        if await anyio.to_thread.run_sync(check):
            return JSONResponse({"status": "ok"})
        return JSONResponse({"status": "unavailable"}, status_code=503)

    return Route(READY_PATH, ready, methods=["GET"])


def usable_cron_secret(secret: str | None) -> str | None:
    secret = (secret or "").strip()
    return secret if len(secret) >= MIN_CRON_SECRET else None


def run_sweep(jobs: Mapping[str, SweepJob]) -> tuple[dict[str, int | None], list[str]]:
    """Run every job. One failing is reported and does not stop the others. Returns what
    each job removed (None when it does not count) and the names of the ones that failed."""
    done: dict[str, int | None] = {}
    failed: list[str] = []
    for name, job in jobs.items():
        try:
            done[name] = job()
        except Exception as exc:  # noqa: BLE001 - reported; the next job still runs
            report_exception(exc, where=f"sweep:{name}")
            failed.append(name)
    return done, failed


def _is_cron(request: Request, secret: str) -> bool:
    sent = (request.headers.get("authorization") or "").encode()
    return hmac.compare_digest(sent, f"Bearer {secret}".encode())


def tick_route(secret: str, tick: Callable[[], int]) -> Route:
    """`tick` looks after everyone who has something due, and says how many that were."""

    async def run(request: Request) -> JSONResponse:
        if not _is_cron(request, secret):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            await anyio.to_thread.run_sync(tick)
        except Exception as exc:  # noqa: BLE001 - reported; the scheduler sees that it failed
            report_exception(exc, where="tick")
            return JSONResponse({"status": "failed"}, status_code=500)
        return JSONResponse({"status": "ok"})

    return Route(TICK_PATH, run, methods=["GET"])


def sweep_route(
    secret: str, jobs: Mapping[str, SweepJob], *, note: SweepNote | None = None
) -> Route:
    async def sweep(request: Request) -> JSONResponse:
        if not _is_cron(request, secret):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        started = time.perf_counter()
        done, failed = await anyio.to_thread.run_sync(run_sweep, jobs)
        if note is not None:
            took = (time.perf_counter() - started) * 1000
            # Whatever the note is, it cannot turn a run that worked into a failed one.
            try:
                await anyio.to_thread.run_sync(
                    lambda: note(
                        "sweep", ok=not failed, duration_ms=took, failed=failed, jobs=list(jobs)
                    )
                )
            except Exception as exc:  # noqa: BLE001 - see the comment above
                logger.warning("could not note the sweep run (%s)", type(exc).__name__)
        logger.info("sweep finished: removed=%s failed=%s", done, failed)
        # A failed run shows as a failed cron invocation; the body still says nothing more.
        if failed:
            return JSONResponse({"status": "failed"}, status_code=500)
        return JSONResponse({"status": "ok"})

    return Route(SWEEP_PATH, sweep, methods=["GET"])
