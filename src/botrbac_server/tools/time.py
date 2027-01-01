"""Alarms (clocks.py) and watches (monitors.py): being told at a time, or when something changed."""

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from ..clocks import LEAST_MINUTES, MAX_NOTE, MOST_MINUTES, Clocks
from ..monitors import Monitors
from .common import READ_ONLY, WRITE, Guarded, _run, limits, own_call


def register(mcp: MCPServer, guarded: Guarded, clocks: Clocks, monitors: Monitors) -> None:
    @mcp.tool(title="Alarms: set one", annotations=WRITE)
    @guarded("set_alarm")
    async def set_alarm(
        note: Annotated[
            str,
            Field(
                description="What to do when it rings. You read it with list_alarms.",
                json_schema_extra=limits(maxLength=MAX_NOTE),
            ),
        ],
        zone: Annotated[
            str, Field(description="Time zone name the times are in, e.g. Europe/Paris or UTC.")
        ],
        when: Annotated[
            str | None,
            Field(description="Once: local date and time, e.g. 2027-03-05T09:30."),
        ] = None,
        every_minutes: Annotated[
            int | None,
            Field(
                description="Again and again: minutes between two rings.",
                json_schema_extra=limits(minimum=LEAST_MINUTES, maximum=MOST_MINUTES),
            ),
        ] = None,
        at: Annotated[
            str | None, Field(description="Again and again: a local time of day, e.g. 09:30.")
        ] = None,
        days: Annotated[
            list[int] | None,
            Field(
                description="With at: weekdays, 0 is Monday and 6 is Sunday. Omit for every day."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Alarms: be told at a time, once or again and again. Give one of when, every_minutes
        and at. It reaches you as the event clock.due, if your app listens for events;
        list_alarms shows when it last rang either way. It can ring late."""
        return await _run(
            own_call, lambda email: clocks.set(email, note, zone, when, every_minutes, at, days)
        )

    @mcp.tool(title="Alarms: list yours", annotations=READ_ONLY)
    @guarded("list_alarms")
    async def list_alarms() -> dict[str, Any]:
        """Alarms: list the ones you set, with your note, when each rings next and when it last
        rang. missed counts the rings that were skipped because it was late."""
        return await _run(own_call, lambda email: {"alarms": clocks.mine(email)})

    @mcp.tool(title="Alarms: delete one", annotations=WRITE)
    @guarded("delete_alarm")
    async def delete_alarm(
        alarm_id: Annotated[str, Field(description="The alarm's id, from list_alarms.")],
    ) -> dict[str, Any]:
        """Alarms: delete one you set."""
        return await _run(own_call, lambda email: clocks.delete(email, alarm_id))

    @mcp.tool(title="Watches: watch a file or mail", annotations=WRITE)
    @guarded("watch_item")
    async def watch_item(
        service: Annotated[
            str,
            Field(
                description="Where the item is.",
                json_schema_extra=limits(enum=sorted(monitors.sources)),
            ),
        ],
        item: Annotated[
            str,
            Field(
                description="Id of an item you were allowed: a Drive or OneDrive file, a Notion "
                "page, a Gmail label or an Outlook folder. Never a web address."
            ),
        ],
        note: Annotated[
            str | None,
            Field(
                description="What to do when it changes. You read it with list_watches.",
                json_schema_extra=limits(maxLength=MAX_NOTE),
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Watches: be told when an allowed file or page changes, or when mail arrives under an
        allowed label or in an allowed folder. It reaches you as the event file.changed or
        message.arrived, if your app listens for events; read the item yourself then. Looked at
        every 5 minutes at most. It stops when your human removes the item."""
        return await _run(own_call, lambda email: monitors.watch(email, service, item, note))

    @mcp.tool(title="Watches: list yours", annotations=READ_ONLY)
    @guarded("list_watches")
    async def list_watches() -> dict[str, Any]:
        """Watches: list the ones you set, with your note and when each last changed. stopped
        says why one no longer looks."""
        return await _run(own_call, lambda email: {"watches": monitors.mine(email)})

    @mcp.tool(title="Watches: stop one", annotations=WRITE)
    @guarded("stop_watch")
    async def stop_watch(
        watch_id: Annotated[str, Field(description="The watch's id, from list_watches.")],
    ) -> dict[str, Any]:
        """Watches: delete one you set."""
        return await _run(own_call, lambda email: monitors.delete(email, watch_id))
