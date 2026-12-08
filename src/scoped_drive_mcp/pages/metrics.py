"""The admin's view of the store counters (metrics.py): `/admin/metrics.json`, and the
numbers the "Operations" section of `/admin` shows. For OWNER_EMAIL only."""

import logging
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from ..metrics import Metrics, window_hours
from .kit import Handler, Kit

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MetricsPages:
    """What dashboard.py routes to."""

    admin_metrics: Handler


def metrics_of(request: Request) -> Metrics | None:
    """The app's counters. server.py puts them on the dashboard app's state."""
    found = getattr(request.app.state, "metrics", None)
    return found if isinstance(found, Metrics) else None


def operations_summary(metrics: Metrics | None, hours: int = 24) -> dict[str, Any] | None:
    """The summary for the admin page, or None when it cannot be read: the page still
    opens when the counters do not."""
    if metrics is None:
        return None
    try:
        return metrics.summary(hours)
    except Exception as exc:  # noqa: BLE001 - shown as "not available"; the type is enough
        logger.warning("metrics could not be read (%s)", type(exc).__name__)
        return None


def metrics_pages(kit: Kit) -> MetricsPages:
    settings = kit.settings
    signed_in_user = kit.signed_in_user
    render = kit.render
    blocking = kit.blocking

    async def admin_metrics(request: Request) -> Response:
        # The same three answers as /admin (pages/admin.py), in the same order.
        email = await signed_in_user(request)
        if not email:
            return RedirectResponse("/login?next=%2Fadmin", status_code=303)
        if email != settings.owner_email:
            return render(request, "error.html", 404, message="Page not found.")
        summary = await blocking(operations_summary, metrics_of(request), window_hours(request))
        if summary is None:
            return JSONResponse(
                {"error": "unavailable"}, status_code=503, headers={"cache-control": "no-store"}
            )
        return JSONResponse(summary, headers={"cache-control": "no-store"})

    return MetricsPages(admin_metrics=admin_metrics)
