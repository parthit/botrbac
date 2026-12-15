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
NEW_NAME = Field(description="The name to give it, with its extension for a file.")
CONTENT_TEXT = Field(description="The file's content as plain text. Give this or content_base64.")
CONTENT_BASE64 = Field(description="The file's bytes, base64-encoded. Give this or content_text.")
PAGE_TOKEN = Field(
    description="To continue a listing: the next_page_token from the previous page of the "
    "same call with the same arguments. Omit for the first page."
)
OFFSET = Field(
    description="Character position to start reading from: the next_offset of the "
    "previous chunk. Omit (0) to start at the beginning."
)
BYTE_OFFSET = Field(
    description="Byte position to start from: the next_byte_offset of the previous part. "
    "Omit (0) to start at the beginning."
)
MAX_CHARS = Field(
    description="Most characters of text to return. It can only lower the server's own "
    "limit (see list_allowed), never raise it."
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


MIME_TYPE = Field(description="The file's media type, e.g. text/markdown or application/pdf.")
DOC_TITLE = Field(description="The new document's title.")
DOC_CONTENT = Field(description="The text to write, as plain text.")
FOLDER_NAME = Field(description="The new folder's name.")
FILE_NAME = Field(description="The file's name, with its extension.")
SAVE_NAME = Field(
    description="Name for the saved file. Omit to use the original's name plus the "
    "format's extension."
)
SAVE_PARENT = Field(description="Id of the folder to save into. Omit to save beside the original.")
SHARED_PARENT = Field(
    description="Id of the editable shared folder (or a folder inside it) to create this in."
)
SHARED_FOLDER_ID = Field(
    description="Id of a shared folder to list inside. Omit to list the items that person shares."
)
OWNER_FILTER = Field(
    description="Email of one paired person to search. Omit to search everyone who shares "
    "with your human."
)
