"""A client on the MCP SDK from before 2.0, run with that SDK in a process of its own:

    uv run --no-project --with mcp==1.30.0 python tests/journeys/old_client.py URL TOKEN OPEN SHUT

It lists the tools, reads the file OPEN and tries SHUT. Prints one JSON object.
"""

import asyncio
import json
import sys
from importlib.metadata import version

from mcp import ClientSession  # type: ignore[attr-defined]
from mcp.client.streamable_http import streamablehttp_client  # type: ignore[attr-defined]


async def main(url: str, token: str, opened: str, shut: str) -> None:
    async with (
        streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (
            read,
            write,
            _,
        ),
        ClientSession(read, write) as session,
    ):
        hello = await session.initialize()
        tools = [tool.name for tool in (await session.list_tools()).tools]
        good = await session.call_tool("read_file", {"file_id": opened})
        bad = await session.call_tool("read_file", {"file_id": shut})
        print(json.dumps({
            "sdk": version("mcp"), "protocol": hello.protocolVersion, "tools": tools,
            "read": [good.isError, good.content[0].text],
            "refused": [bad.isError, bad.content[0].text],
        }))  # fmt: skip


asyncio.run(main(*sys.argv[1:]))
