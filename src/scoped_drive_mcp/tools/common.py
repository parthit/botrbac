"""What every tool module shares: the annotations a tool is listed with, and the helper
that runs blocking work off the event loop."""

from collections.abc import Callable
from functools import partial
from typing import Any

import anyio.to_thread
from mcp.types import ToolAnnotations
from pydantic import Field


def limits(**schema: Any) -> dict[str, Any]:
    """JSON Schema keywords (enum, maximum, maxLength, ...) shown for a parameter and not
    enforced by the schema layer: the service behind each tool checks the value itself,
    accepts what it always accepted (another letter case, for one) and answers a wrong
    one with `invalid_input` and words that say what is allowed. For a value the server
    lowers instead of refusing, say so in the description: no `maximum` there."""
    return schema


def choice(*values: str | None, description: str) -> Any:
    """A parameter with a fixed set of values (None among them when it may be null)."""
    return Field(description=description, json_schema_extra=limits(enum=list(values)))


def up_to(most: int) -> Any:
    """How many items a list or search returns, on a tool that lowers a larger number."""
    return Field(description=f"Most items to return: 1 to {most} (a larger number means {most}).")


# Parameter descriptions shown in each tool's input schema, shared so the same parameter
# reads the same in every tool.
FILE_ID = Field(description="The item's id, from a list or search tool.")
FOLDER_ID = Field(description="A folder's id. Omit to list the top-level items your human allowed.")
PARENT_ID = Field(
    description="The folder to create it in. Omit only when exactly one folder is allowed."
)
QUERY = Field(
    description="Words to look for (at most 200 characters).",
    json_schema_extra=limits(maxLength=200),
)
OWNER = Field(description="Email of the person who shares it, from list_shared_with_me.")
NEW_NAME = Field(description="The name to give it, with its extension for a file.")
CONTENT_TEXT = Field(description="The file's content as plain text. Give this or content_base64.")
CONTENT_BASE64 = Field(description="The file's bytes, base64-encoded. Give this or content_text.")
PAGE_TOKEN = Field(
    description="next_page_token of the previous page, with the same other arguments."
)
OFFSET = Field(
    description="next_offset of the previous part. Omit to start at the beginning.",
    json_schema_extra=limits(minimum=0),
)
BYTE_OFFSET = Field(
    description="next_byte_offset of the previous part. Omit to start at the beginning.",
    json_schema_extra=limits(minimum=0),
)
MAX_CHARS = Field(
    description="Most characters to return. It can only lower the server's limit (list_allowed)."
)
EXPORT_FORMAT = choice(
    "pdf",
    "docx",
    "odt",
    "rtf",
    "txt",
    "md",
    "html",
    "epub",
    "xlsx",
    "ods",
    "csv",
    "tsv",
    "pptx",
    "odp",
    description="Docs: pdf, docx, odt, rtf, txt, md, html (a zip), epub. Sheets: pdf, xlsx, "
    "ods, csv, tsv. Slides: pdf, pptx, odp, txt.",
)

# `policy.require` with the access-request handler already bound (see server.create_mcp).
Guarded = Callable[[str], Callable[[Callable[..., Any]], Callable[..., Any]]]

READ_ONLY = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)
# The same three for a tool that reaches other people or the public: a post, a mail draft,
# a file handed to someone, another person's folder, an outside address or API.
OPEN_READ = READ_ONLY.model_copy(update={"openWorldHint": True})
OPEN_WRITE = WRITE.model_copy(update={"openWorldHint": True})
OPEN_DESTRUCTIVE = DESTRUCTIVE.model_copy(update={"openWorldHint": True})


async def _run[T](fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    # googleapiclient is blocking; anyio copies contextvars into the worker thread.
    return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs))


MIME_TYPE = Field(description="The file's media type, e.g. text/markdown.")
DOC_TITLE = Field(description="The new document's title.")
DOC_CONTENT = Field(description="The text to write, as plain text.")
FOLDER_NAME = Field(description="The new folder's name.")
FILE_NAME = Field(description="The file's name, with its extension.")
SAVE_NAME = Field(description="Name for the saved file. Omit to use the original's name.")
SAVE_PARENT = Field(description="Id of the folder to save into. Omit to save beside the original.")
SHARED_PARENT = Field(description="The editable shared folder (or one inside it) to create it in.")
SHARED_FOLDER_ID = Field(
    description="A shared folder's id. Omit to list the items that person shares."
)
OWNER_FILTER = Field(description="Email of one person to search. Omit to search everyone.")
