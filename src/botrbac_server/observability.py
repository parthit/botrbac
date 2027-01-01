"""Request ids and the metric log lines: one JSON line per HTTP request and per tool call.

Instances are short-lived (serverless), so nothing here keeps a counter in the process.
The log line is the metric: a log drain or a log search turns the lines into numbers. The
few totals an operator wants without a drain are counted in the store by `metrics.py`,
which this module hands each finished request to.

What a line may hold is fixed here and nowhere else. A line never holds a raw path, a
query string, a header value, a tool argument or result, a file id or name, an email
address or its tag, a token, or an exception's message: only the route's template from
the route table, a registered tool's name, the caller's role, an outcome class, a status,
durations and counts, and an exception's class name. tests/test_metrics_lines.py makes a
call with a recognisable file name and address and fails if either reaches a line.

LOG SCHEMA, version 1. Stable: a field is never renamed or given a new meaning without
`v` going up; fields may be added. docs/operations.md describes it for operators.

    event "http_request", one per HTTP request
        ts, v, request_id, [trace_id], method, route, status, outcome, duration_ms,
        store_ops, [upstream, upstream_ms, upstream_calls], [error_class]
    event "tool_metric", one per MCP tool call
        ts, v, request_id, [trace_id], call, tool, role, outcome, duration_ms, store_ops,
        upstream, [upstream_ms, upstream_calls], [error_class]
    event "error", one per unexpected exception that was caught and reported
        ts, v, request_id, [trace_id], where, error_class

The audit lines (audit.py, events "tool_call", "auth", "owner") get `request_id` added
(and `trace_id` when the caller sent one), so every line of one request can be found.
"""

import json
import logging
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Protocol

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
REQUEST_ID_HEADER = "x-request-id"
# Where the middleware leaves the id for whatever answers after it has returned
# (Starlette's own 500 page is made outside every middleware).
SCOPE_KEY = "botrbac.request_id"

# ---- ids --------------------------------------------------------------------

# W3C Trace Context, version 00: version-traceid-parentid-flags, lowercase hex only.
_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}\Z")
# Vercel's id for a request: region codes and a random part, joined by "::" and "-".
_VERCEL_ID = re.compile(r"^[A-Za-z0-9]+(?:(?:::|-)[A-Za-z0-9]+){1,7}\Z")
_MAX_VERCEL_ID = 120
# What this module itself ever puts in an id. `safe_id` is the last check before an id
# is written to a header or a page.
_SAFE_ID = re.compile(r"^[A-Za-z0-9:_-]{8,120}\Z")


def new_id() -> str:
    """A fresh id: 32 lowercase hex characters, the same shape as a W3C trace id."""
    return secrets.token_hex(16)


def trace_id_from(traceparent: str | None) -> str | None:
    """The trace id of a well-formed `traceparent` header, else None."""
    if not traceparent:
        return None
    match = _TRACEPARENT.fullmatch(traceparent.strip())
    if match is None or set(match.group(1)) == {"0"} or set(match.group(2)) == {"0"}:
        return None
    return match.group(1)


def vercel_id_from(value: str | None) -> str | None:
    """A well-formed `x-vercel-id`, else None."""
    if not value or len(value) > _MAX_VERCEL_ID:
        return None
    return value if _VERCEL_ID.fullmatch(value) else None


def safe_id(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_ID.fullmatch(value) else None


def ids_for(headers: list[tuple[bytes, bytes]], *, on_vercel: bool) -> tuple[str, str | None]:
    """(request id, trace id) for a request with these headers.

    The request id is Vercel's own id when this runs on Vercel (the platform writes that
    header, and its log viewer is searched by it), else a new one made here. It is never
    taken from the caller, who could otherwise choose the id on audit lines or reuse
    someone else's: the caller's W3C trace id is carried beside it as the trace id only.
    Anything not exactly the expected shape is ignored, so a header value can never put a
    line break, a quote or a long string into a log line or a response."""
    found: dict[bytes, str] = {}
    for key, value in headers:
        name = key.lower()
        if name in (b"traceparent", b"x-vercel-id") and name not in found:
            found[name] = value.decode("latin-1")
    trace_id = trace_id_from(found.get(b"traceparent"))
    vercel_id = vercel_id_from(found.get(b"x-vercel-id")) if on_vercel else None
    return vercel_id or new_id(), trace_id


# ---- what one request knows about itself ----------------------------------------


class RequestRecord:
    """Counts for one request. Shared by the request's tasks and worker threads."""

    def __init__(self, request_id: str, trace_id: str | None = None) -> None:
        self.request_id = request_id
        self.trace_id = trace_id
        self._lock = threading.Lock()
        self.store_ops = 0
        self.upstream_ms = 0.0
        self.upstream_calls = 0
        self.upstream: str | None = None
        self.tool_calls = 0
        # The first tool call of the request: (outcome, duration in ms). It is what the
        # store counters get (metrics.py), one write per request at most.
        self.first_tool: tuple[str, float] | None = None
        # The class name of an error an audit line reported during the current tool call.
        self.audit_error: str | None = None

    def add_store_op(self) -> None:
        with self._lock:
            self.store_ops += 1

    def add_upstream(self, service: str, ms: float) -> None:
        with self._lock:
            self.upstream_calls += 1
            self.upstream_ms += ms
            self.upstream = service if self.upstream in (None, service) else "mixed"

    def snapshot(self) -> tuple[int, int, float]:
        with self._lock:
            return self.store_ops, self.upstream_calls, self.upstream_ms


_current: ContextVar[RequestRecord | None] = ContextVar("request_record", default=None)


def current_request_id() -> str | None:
    """The id of the request (or lone tool call) being handled, if any."""
    record = _current.get()
    return record.request_id if record is not None else None


def reference_note() -> str:
    """A sentence naming the current request's id, for an error text a person may quote
    when reporting it. Empty outside a request."""
    request_id = safe_id(current_request_id())
    return f" Reference to quote when reporting it: {request_id}." if request_id else ""


def note_store_op() -> None:
    """One store round-trip was made for the current request (store/wrappers.py)."""
    record = _current.get()
    if record is not None:
        record.add_store_op()


# The services a call can go out to. A fixed set: these are label values.
UPSTREAMS = ("drive", "notion", "onedrive", "twitter", "gmail", "google_calendar", "outlook")
_UPSTREAM_HOSTS = {
    "api.notion.com": "notion",
    "graph.microsoft.com": "onedrive",
    "login.microsoftonline.com": "onedrive",
    "api.x.com": "twitter",
    "api.twitter.com": "twitter",
    "gmail.googleapis.com": "gmail",
    # Drive is called through its own client, which names itself: only Calendar comes by host.
    "www.googleapis.com": "google_calendar",
}


class upstream_call:
    """Times one outgoing call and adds it to the current request. `service` is one of
    UPSTREAMS, or a host name, which is mapped to one (anything else counts as "other":
    a host name is never written)."""

    def __init__(self, service: str) -> None:
        if service not in UPSTREAMS:
            service = _UPSTREAM_HOSTS.get(service.lower(), "other")
        self.service = service
        self.started = 0.0

    def __enter__(self) -> None:
        self.started = time.perf_counter()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        record = _current.get()
        if record is not None:
            record.add_upstream(self.service, (time.perf_counter() - self.started) * 1000)


# ---- writing lines --------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def stamp(line: dict[str, Any]) -> None:
    """Add the current request's id (and the caller's trace id) to a log line. Called by
    audit.py for every audit line. A tool call's error line also tells the metric line
    which class of exception it was."""
    record = _current.get()
    if record is None:
        return
    line.setdefault("request_id", record.request_id)
    if record.trace_id:
        line.setdefault("trace_id", record.trace_id)
    if line.get("event") == "tool_call" and line.get("decision") == "error":
        record.audit_error = _class_name(line.get("reason"))


_CLASS_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,79}\Z")


def _class_name(value: object) -> str | None:
    """`value` when it can only be an identifier (an exception's class name)."""
    return value if isinstance(value, str) and _CLASS_NAME.fullmatch(value) else None


def emit(event: str, **fields: Any) -> None:
    """Write one metric line to stdout. Never raises: a full pipe or a closed stdout
    must not fail the request the line is about."""
    line: dict[str, Any] = {"ts": _now(), "event": event, "v": SCHEMA_VERSION}
    stamp(line)
    line.update({key: value for key, value in fields.items() if value is not None})
    try:
        sys.stdout.write(json.dumps(line, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except Exception:  # noqa: BLE001 - see the docstring
        logger.warning("could not write a metric line")


def error_line(exc: BaseException, *, where: str) -> None:
    """The one line for an unexpected exception: where it was caught and its class.
    Never its message, which can hold a file name, an address or a URL."""
    emit("error", where=where if _WHERE.fullmatch(where) else "other", error_class=_cls(exc))


# `where` is a constant from the code ("dashboard", "sweep:expired_rows").
_WHERE = re.compile(r"^[A-Za-z0-9_:.-]{1,80}\Z")


def _cls(exc: BaseException) -> str:
    return type(exc).__name__[:80]


def install_log_record_ids() -> None:
    """Give every `logging` record a `request_id` attribute ("-" outside a request), so
    a log format may name `%(request_id)s`. Safe to call more than once."""
    factory = logging.getLogRecordFactory()
    if getattr(factory, "_botrbac_ids", False):
        return

    def with_id(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = factory(*args, **kwargs)
        record.request_id = current_request_id() or "-"
        return record

    with_id._botrbac_ids = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(with_id)


# ---- tool calls -----------------------------------------------------------------

# Every value `outcome` can take on a tool_metric line.
TOOL_OUTCOMES = (
    "ok",
    "refused_role",
    "refused_allowlist",
    "refused_other",
    "invalid_input",
    "not_connected",
    "rate_limited",
    "upstream_error",
    "tool_error",
    "error",
)
# A refusal's stable code (docs/tools.md) to its outcome class.
_OUTCOME_BY_CODE = {
    "permission_denied": "refused_role",
    "forbidden": "refused_allowlist",
    "role_scope": "refused_allowlist",
    "access_required": "refused_allowlist",
    "access_denied": "refused_allowlist",
    "not_allowed": "refused_allowlist",
    "not_shared": "refused_allowlist",
    "onedrive_not_allowed": "refused_allowlist",
    "twitter_not_allowed": "refused_allowlist",
    "gmail_not_allowed": "refused_allowlist",
    "google_calendar_not_allowed": "refused_allowlist",
    "outlook_not_allowed": "refused_allowlist",
    "outlook_calendar_not_allowed": "refused_allowlist",
    "outlook_calendar_unconfirmed": "upstream_error",
    "trashed": "refused_allowlist",
    "invalid_input": "invalid_input",
    "too_large": "invalid_input",
    "request_too_large": "invalid_input",
    "not_connected": "not_connected",
    "rate_limited": "rate_limited",
    "too_many_requests": "rate_limited",
    "twitter_rate_limited": "rate_limited",
    "gmail_rate_limited": "rate_limited",
    "google_calendar_rate_limited": "rate_limited",
    "outlook_rate_limited": "rate_limited",
    "outlook_calendar_rate_limited": "rate_limited",
    "row_budget_exceeded": "rate_limited",
    "busy": "rate_limited",
    "upstream_error": "upstream_error",
    "onedrive_unexpected": "upstream_error",
    "internal_error": "error",
}


def outcome_for_code(code: object) -> str:
    """The outcome class of a refusal code. Unknown codes are "refused_other"."""
    if not isinstance(code, str):
        return "refused_other"
    known = _OUTCOME_BY_CODE.get(code)
    if known:
        return known
    if code.endswith(("_not_connected", "_reconnect")):
        return "not_connected"
    if code.endswith("_unavailable"):
        return "upstream_error"
    return "refused_other"


def _upstream_of(tool: str) -> str:
    for prefix in ("notion", "onedrive", "twitter", "gmail", "google_calendar", "outlook"):
        if tool.startswith(prefix + "_"):
            return prefix
    return "drive" if tool in _DRIVE_TOOLS else "none"


# The tools whose work is a Google Drive call. Others (mailbox, plans, held files' own
# bookkeeping, discovery) answer from the store.
_DRIVE_TOOLS = frozenset(
    {
        "list_folder",
        "search_files",
        "get_metadata",
        "read_file",
        "download_file",
        "export_file",
        "save_export",
        "create_doc",
        "create_folder",
        "upload_file",
        "update_file_content",
        "rename_file",
        "trash_file",
        "start_upload",
        "append_chunk",
        "finish_upload",
        "list_shared_folder",
        "search_shared_files",
        "read_shared_file",
        "download_shared_file",
        "create_shared_doc",
        "create_shared_folder",
        "upload_shared_file",
        "update_shared_file",
        "rename_shared_file",
        "send_file",
        "save_drop",
    }
)


def _role_level() -> str:
    from .auth import current_principal  # auth imports audit, which imports this module

    principal = current_principal.get()
    return str(principal.role) if principal is not None else "none"


class tool_call:
    """Observes one MCP tool call: times it, classes how it ended and writes its
    tool_metric line. It never changes what the call returns or raises.

    `known` says whether `name` is a registered tool. A name that is not is whatever the
    caller typed, so the line says "unknown" instead.

    Outside an HTTP request (a test or a script calling the tool directly) there is no
    request id and nothing to count, so nothing is written."""

    def __init__(self, name: str, *, known: bool) -> None:
        self.tool = name if known else "unknown"
        self._result: Any = None
        self._record: RequestRecord | None = None
        self._started = 0.0
        self._before = (0, 0, 0.0)

    def __enter__(self) -> "tool_call":
        record = self._record = _current.get()
        if record is None:
            return self
        record.audit_error = None
        self._before = record.snapshot()
        self._started = time.perf_counter()
        return self

    def done(self, result: Any) -> Any:
        """Hand over what the tool returned (a refusal can be a result, not an error)."""
        self._result = result
        return result

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        record = self._record
        if record is None:
            return
        try:
            took = (time.perf_counter() - self._started) * 1000
            outcome = classify_tool(exc, self._result)
            ops, calls, upstream_ms = record.snapshot()
            calls -= self._before[1]
            with record._lock:
                record.tool_calls += 1
                number = record.tool_calls
                if record.first_tool is None:
                    record.first_tool = (outcome, took)
            emit(
                "tool_metric",
                call=number,
                tool=self.tool,
                role=_role_level(),
                outcome=outcome,
                duration_ms=round(took),
                store_ops=ops - self._before[0],
                upstream=_upstream_of(self.tool),
                upstream_ms=round(upstream_ms - self._before[2]) if calls else None,
                upstream_calls=calls or None,
                error_class=record.audit_error if outcome == "error" else None,
            )
        except Exception:  # noqa: BLE001 - observing a call must never fail it
            logger.warning("could not write a tool metric line")


def classify_tool(exc: BaseException | None, result: Any) -> str:
    """The outcome class of a finished tool call, from what it raised or returned."""
    if exc is not None:
        # The MCP SDK wraps what a tool raised and keeps the original as the cause.
        from mcp.server.mcpserver.exceptions import ToolError

        from .policy import CodedToolError  # policy imports audit, which imports this

        for seen in (exc, exc.__cause__):
            if isinstance(seen, CodedToolError):
                return outcome_for_code(seen.code)
        return "tool_error" if isinstance(exc, ToolError) else "error"
    if getattr(result, "is_error", False):
        payload = getattr(result, "structured_content", None)
        return outcome_for_code(payload.get("error") if isinstance(payload, dict) else None)
    return "ok"


# ---- HTTP requests ----------------------------------------------------------------

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# Every value `outcome` can take on an http_request line.
HTTP_OUTCOMES = ("ok", "client_error", "unauthenticated", "rate_limited", "error", "exception")
# The ones a sink is told about when the request ran no tool call (metrics.py says why).
HTTP_COUNTED = ("error", "rate_limited", "exception")


def http_outcome(status: int | None) -> str:
    """The outcome class of an HTTP answer (None: the app raised before answering)."""
    if status is None:
        return "exception"
    if status >= 500:
        return "error"
    if status == 429:
        return "rate_limited"
    if status == 401:
        return "unauthenticated"
    return "client_error" if status >= 400 else "ok"


def route_template(scope: Scope) -> str:
    """The matched route's template (`/requests/{request_id}`), never the path asked
    for. A request no route matched is "unmatched"."""
    path = getattr(scope.get("route"), "path", None)
    return path[:120] if isinstance(path, str) and path else "unmatched"


class RequestSink(Protocol):
    """What gets each finished request, to count it (metrics.Metrics)."""

    def request_finished(self, *, tool: tuple[str, float] | None, outcome: str) -> None:
        """`tool`: the request's first tool call (outcome, ms). `outcome`: the HTTP one."""
        ...


class ObservabilityMiddleware:
    """Outermost middleware: gives the request its id, returns it in `x-request-id`,
    and writes the request's http_request line when it is over.

    It adds one header and changes nothing else: the status, the body and any exception
    pass through as they are. `sink.request_finished` runs after the answer has been sent,
    off the event loop, and whatever it raises is logged and dropped."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        sink: RequestSink | None = None,
        on_vercel: Callable[[], bool] = lambda: False,
    ) -> None:
        self.app = app
        self.sink = sink
        self.on_vercel = on_vercel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id, trace_id = ids_for(list(scope.get("headers") or []), on_vercel=self.on_vercel())
        record = RequestRecord(request_id, trace_id)
        scope[SCOPE_KEY] = request_id
        status: int | None = None
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                headers = [
                    (key, value)
                    for key, value in message.get("headers") or []
                    if key.lower() != REQUEST_ID_HEADER.encode()
                ]
                headers.append((REQUEST_ID_HEADER.encode(), request_id.encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        token = _current.set(record)
        error: str | None = None
        finished = False
        try:
            await self.app(scope, receive, send_with_id)
            finished = True
        except Exception as exc:
            finished = True
            error = _cls(exc)
            # Reported here, once, with the id the person was shown; then it goes on up.
            emit("error", where="request", error_class=error)
            raise
        finally:
            took = (time.perf_counter() - started) * 1000
            outcome = http_outcome(status)
            ops, calls, upstream_ms = record.snapshot()
            emit(
                "http_request",
                method=_method(scope),
                route=route_template(scope),
                status=status if status is not None else 500,
                outcome=outcome,
                duration_ms=round(took),
                store_ops=ops,
                upstream=record.upstream,
                upstream_ms=round(upstream_ms) if calls else None,
                upstream_calls=calls or None,
                error_class=error,
            )
            _current.reset(token)
            # Only what a sink counts (a tool call, a failure) is worth a thread; and not
            # when the request was cancelled: nothing may be awaited then.
            countable = record.first_tool is not None or outcome in HTTP_COUNTED
            if self.sink is not None and finished and countable:
                await _hand_over(self.sink, record.first_tool, outcome)


def _method(scope: Scope) -> str:
    method = str(scope.get("method") or "").upper()
    return method if method in _METHODS else "OTHER"


async def _hand_over(sink: RequestSink, tool: tuple[str, float] | None, outcome: str) -> None:
    def run() -> None:
        try:
            sink.request_finished(tool=tool, outcome=outcome)
        except Exception as exc:  # noqa: BLE001 - counting must never fail a request
            logger.warning("metrics sink failed (%s)", type(exc).__name__)

    try:
        await anyio.to_thread.run_sync(run)
    except Exception as exc:  # noqa: BLE001 - as above
        logger.warning("metrics sink could not run (%s)", type(exc).__name__)


async def server_error(request: Request, exc: Exception) -> Response:
    """Starlette's answer to an exception nothing caught: the same plain 500, plus the
    request id to quote. The exception itself was already reported by the middleware."""
    request_id = safe_id(request.scope.get(SCOPE_KEY))
    # Starlette answers from outside every middleware, the one that adds the security
    # headers included, so the ones that matter for a plain-text error are set here.
    headers = {
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "cache-control": "no-store",
    }
    if request_id is None:
        return PlainTextResponse("Internal Server Error", status_code=500, headers=headers)
    return PlainTextResponse(
        f"Internal Server Error\nReference: {request_id}",
        status_code=500,
        headers={**headers, REQUEST_ID_HEADER: request_id},
    )
