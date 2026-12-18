"""A single place for unexpected errors.

`report_exception` logs the traceback. A Drive connection that Google ended is the one
exception: every caller handles it by asking the person to reconnect, so it is a
one-line warning, not an error. Assign `sink` to a callable
`(exc, where) -> None` if you later add an error tracker. Nothing here phones
home, and no paid service is wired up.
"""

import logging
from collections.abc import Callable

from .drive_client import is_connection_ended
from .observability import error_line

logger = logging.getLogger(__name__)

sink: Callable[[BaseException, str], None] | None = None


def report_exception(exc: BaseException, *, where: str) -> None:
    if is_connection_ended(exc):
        # Expected (Google expires and people revoke connections), and nothing here can
        # fix it. Logged as an error it buried the real ones under "unhandled error".
        logger.warning("Google ended a Drive connection (seen in %s): its owner reconnects", where)
        return
    logger.exception("unhandled error in %s", where)
    # One structured line too: the request id and the error's class, never its message.
    error_line(exc, where=where)
    hook = sink
    if hook is None:
        return
    try:
        hook(exc, where)
    except Exception:
        logger.warning("error sink failed in %s", where)
