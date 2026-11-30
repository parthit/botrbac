"""What every tool module shares: the annotations a tool is listed with, and the helper
that runs blocking work off the event loop."""

from collections.abc import Callable
from functools import partial
from typing import Any

import anyio.to_thread
from mcp.types import ToolAnnotations
from pydantic import Field

# Parameter descriptions shown in each tool's input schema, shared so the same parameter
# reads the same in every tool.
FILE_ID = Field(description="The file's id, as returned by a list or search tool.")
FOLDER_ID = Field(
    description="A folder's id from a list or search tool. Omit to list the top-level "
    "items that were allowed."
)
PARENT_ID = Field(
    description="Id of the folder to create this in. May be omitted only when exactly one "
    "folder is allowed."
)
MAX_RESULTS = Field(
    description="Most items to return. The result's truncated flag is true when there were more."
)
QUERY = Field(description="Words to look for (at most 200 characters).")
OWNER = Field(
    description="Email of the paired person who shares the item, as listed by list_shared_with_me."
)
EXPORT_FORMAT = Field(
    description="Target format. Docs: pdf, docx, odt, rtf, txt, md, html, epub. Sheets: "
    "pdf, xlsx, ods, csv, tsv. Slides: pdf, pptx, odp, txt."
)

# `policy.require` with the access-request handler already bound (see server.create_mcp).
Guarded = Callable[[str], Callable[[Callable[..., Any]], Callable[..., Any]]]

READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)


async def _run[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    # googleapiclient is blocking; anyio copies contextvars into the worker thread.
    return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs))
