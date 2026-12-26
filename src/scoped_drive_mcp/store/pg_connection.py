"""A Postgres connection that stops waiting when the server does not answer.

`statement_timeout` would be the usual way. Through a pooler in transaction mode (Neon's
pooled URL) it cannot be a startup option, and set on a session it stays behind for the
pooler's next client. So the limit is kept on this side, where every pooler is alike.
"""

import time
from collections.abc import Generator
from typing import Any

import psycopg

# How long one statement may take.
PG_ANSWER_SECONDS = 10.0


class NoAnswerError(psycopg.DatabaseError):
    """The server did not answer in time. A write may still have gone through.

    Not an OperationalError: the store sends a read again after one of those, and a second
    wait would only double the first."""


def _within[T](steps: Generator[Any, Any, T], seconds: float) -> Generator[Any, Any, T]:
    """`steps`, given up on after `seconds`. psycopg resumes them ten times a second
    while it waits, so this gets to look at the clock when nothing arrives."""
    deadline = time.monotonic() + seconds
    try:
        waiting_for = next(steps)
        while True:
            ready = yield waiting_for
            if time.monotonic() > deadline:
                raise NoAnswerError(f"no answer from the database in {seconds:g} seconds")
            waiting_for = steps.send(ready)
    except StopIteration as done:
        return done.value


class Connection(psycopg.Connection[Any]):
    def wait(self, gen: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().wait(_within(gen, PG_ANSWER_SECONDS), *args, **kwargs)
        except NoAnswerError:
            # The statement is still running: nothing else may be sent, not even the
            # ROLLBACK of the transaction it was in.
            self.close()
            raise
