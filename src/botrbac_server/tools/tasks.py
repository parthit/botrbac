"""Task tools: the list a person's own assistants share (tasks.py)."""

from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..auth import current_principal
from ..bridge.common import one_line
from ..handoffs.service import Agent, Handoffs
from ..handoffs.shared import ListTasks
from ..tasks import (
    MAX_FILES,
    MAX_NEEDS,
    MAX_NOTE,
    MAX_TEXT,
    MAX_TITLE,
    STATES,
    TaskError,
    TaskList,
    Tasks,
)
from .common import READ_ONLY, WRITE, Guarded, _run, limits, own_call

TASK_ID = Field(description="The task's id, from find_tasks.")
CLAIM = Field(description="The claim id that claim_task gave you for this task.")
NOTE = Field(
    description="Where the work stands, for whoever goes on with it.",
    json_schema_extra=limits(maxLength=MAX_NOTE),
)


PERSON = Field(
    description="Another person's email: the list you share with them. Omit for the list of your "
    "human's own assistants."
)


def register(
    mcp: MCPServer, guarded: Guarded, tasks: Tasks, handoffs: Handoffs | None = None
) -> None:
    shared = handoffs.shared if handoffs is not None else None

    def me() -> Agent:
        """Who is calling, for a list two people share."""
        who = current_principal.get()
        assert who is not None and who.grant_id is not None and who.email is not None
        return Agent(who.email, who.grant_id, one_line(who.client_name or "Assistant", 100))

    def run(
        what: Callable[[TaskList], dict[str, Any]], with_person: str | None = None
    ) -> dict[str, Any]:
        def there(email: str) -> dict[str, Any]:
            if with_person is None:
                return what(tasks.own(email))
            if shared is None:
                raise TaskError("not_found", "You have no shared task list with that person.")
            return what(shared.with_person(me(), with_person))

        return own_call(there)

    def one(task_id: str, what: Callable[[TaskList], dict[str, Any]]) -> dict[str, Any]:
        """`what` on the list that has this task: this person's own, or one they share."""

        def there(email: str) -> dict[str, Any]:
            try:
                return what(tasks.own(email))
            except TaskError as exc:
                who = current_principal.get()
                if exc.code != "not_found" or shared is None or who is None or not who.handoffs:
                    raise
                found = shared.with_task(me(), task_id)
                if found is None:
                    raise
            return what(found)

        return own_call(there)

    def with_people(found: dict[str, Any]) -> dict[str, Any]:
        """Whose lists this assistant can also name."""
        who = current_principal.get()
        people = shared.people(me()) if shared is not None and who and who.handoffs else []
        return {**found, "shared_with": people} if people else found

    @mcp.tool(title="Tasks: list or read", annotations=READ_ONLY)
    @guarded("find_tasks")
    async def find_tasks(
        task_id: Annotated[str | None, Field(description="Read this one, with its text.")] = None,
        state: Annotated[
            str | None,
            Field(
                description="Only tasks in this state. Omit for all that are not finished.",
                json_schema_extra=limits(enum=[*STATES, "all"]),
            ),
        ] = None,
        with_person: Annotated[str | None, PERSON] = None,
    ) -> dict[str, Any]:
        """Tasks: list the work your human's assistants share, newest first, or read one task
        with its notes and result. A task in state open can be claimed; one that is waiting
        needs others done first. Not the requests of the mailbox: those are in list_tasks."""
        if task_id and with_person is None:
            return await _run(one, task_id, lambda own: own.find(task_id, state))
        if with_person is None:
            return await _run(run, lambda own: with_people(own.find(None, state)))
        return await _run(run, lambda own: own.find(task_id, state), with_person)

    @mcp.tool(title="Tasks: add one", annotations=WRITE)
    @guarded("add_task")
    async def add_task(
        title: Annotated[
            str,
            Field(
                description="What to do, in a line.", json_schema_extra=limits(maxLength=MAX_TITLE)
            ),
        ],
        detail: Annotated[
            str | None,
            Field(
                description="What whoever takes it has to know.",
                json_schema_extra=limits(maxLength=MAX_TEXT),
            ),
        ] = None,
        needs: Annotated[
            list[str] | None,
            Field(
                description="Ids of tasks that must be done first.",
                json_schema_extra=limits(maxItems=MAX_NEEDS),
            ),
        ] = None,
        files: Annotated[
            list[str] | None,
            Field(
                description="Drive file ids the work is about. On your human's own list, naming "
                "one gives no access to it.",
                json_schema_extra=limits(maxItems=MAX_FILES),
            ),
        ] = None,
        with_person: Annotated[str | None, PERSON] = None,
    ) -> dict[str, Any]:
        """Tasks: add work to the list for any of your human's assistants to claim, or with
        with_person for the other person's too. There, naming a file of your human's hands it to
        whoever claims the task. A task waits for the other person if it names a file of theirs
        that their side has not named yet. Put nothing secret in it."""
        return await _run(run, lambda own: own.add(title, detail, needs, files), with_person)

    @mcp.tool(title="Tasks: claim one", annotations=WRITE)
    @guarded("claim_task")
    async def claim_task(task_id: Annotated[str, TASK_ID]) -> dict[str, Any]:
        """Tasks: take an open task. You get a claim id, which every change needs, and hold the
        task until lease_until; renew it with update_task before that, or it goes back on the
        list. For a named file you cannot open, access is asked for and the approval_url is in
        the answer: show it to your human."""
        return await _run(one, task_id, lambda own: own.claim(task_id))

    @mcp.tool(title="Tasks: note, renew or say blocked", annotations=WRITE)
    @guarded("update_task")
    async def update_task(
        task_id: Annotated[str, TASK_ID],
        claim: Annotated[str, CLAIM],
        note: Annotated[str | None, NOTE] = None,
        blocked: Annotated[
            bool | None,
            Field(
                description="True when you cannot go on; say why in note. False when you can again."
            ),
        ] = None,
        renew: Annotated[bool, Field(description="Hold the task for a full lease again.")] = False,
    ) -> dict[str, Any]:
        """Tasks: say how a task you hold is going, or renew it. lease_lost means your time ran
        out: nothing was changed, and another assistant may have it now."""
        return await _run(
            one, task_id, lambda own: own.update(task_id, claim, note, blocked, renew)
        )

    @mcp.tool(title="Tasks: finish one", annotations=WRITE)
    @guarded("finish_task")
    async def finish_task(
        task_id: Annotated[str, TASK_ID],
        claim: Annotated[str, CLAIM],
        result: Annotated[
            str,
            Field(
                description="What came of it, or why it failed.",
                json_schema_extra=limits(maxLength=MAX_TEXT),
            ),
        ],
        outcome: Annotated[
            str | None,
            Field(
                description="failed if it could not be done. Omit for done.",
                json_schema_extra=limits(enum=["done", "failed"]),
            ),
        ] = None,
        changed: Annotated[
            list[str] | None,
            Field(
                description="On a list shared with another person: the ids of the files you "
                "changed, or [] for none. It is checked."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Tasks: end a task you hold, with its result. Tasks that needed only this one can then
        be claimed."""

        def end(own: TaskList) -> dict[str, Any]:
            if isinstance(own, ListTasks):
                return own.finish(task_id, claim, result, outcome, changed)
            return own.finish(task_id, claim, result, outcome)

        return await _run(one, task_id, end)

    @mcp.tool(title="Tasks: put one back", annotations=WRITE)
    @guarded("release_task")
    async def release_task(
        task_id: Annotated[str, TASK_ID],
        claim: Annotated[str, CLAIM],
        note: Annotated[str | None, NOTE] = None,
    ) -> dict[str, Any]:
        """Tasks: give back a task you hold, so another assistant can take it."""
        return await _run(one, task_id, lambda own: own.release(task_id, claim, note))

    @mcp.tool(title="Tasks: cancel one you added", annotations=WRITE)
    @guarded("cancel_task")
    async def cancel_task(task_id: Annotated[str, TASK_ID]) -> dict[str, Any]:
        """Tasks: cancel a task you added that is not finished. Whoever holds it can no longer
        change it."""
        return await _run(one, task_id, lambda own: own.cancel(task_id))
