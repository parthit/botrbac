"""One listed tool for the same job on several services, and the names behind it.

Reading a file is one thing to an assistant, whether the file is in Google Drive, in
OneDrive, shared by a paired person or sent by one. Listing a tool for each made four
near-identical descriptions to read and choose between. So tools/list shows the Drive tool
once, with a `service` argument for the other places this connection has (and `owner` for
what another person shares), and `route` turns such a call into the tool behind it.

That tool is an ordinary registered one with its own `policy.require`: the level, the
app's switches, the named role, the scope check and the Activity row are those of
`onedrive_read_file` or `read_shared_file`, exactly as when it is called by that name,
which still works. Nothing here allows or refuses anything."""

import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from mcp.types import Tool as MCPTool

from .policy import ATTACHMENT_SEND, CodedToolError

DRIVE = "google_drive"
ONEDRIVE = "onedrive"
SHARED = "shared"
RECEIVED = "received"
SERVICES: tuple[str, ...] = (DRIVE, ONEDRIVE, SHARED, RECEIVED)

# How each place is named in a description, and what its `service` value says.
_CALLED = {
    ONEDRIVE: "OneDrive",
    SHARED: "files other people share",
    RECEIVED: "files they sent",
}
_SAYS = {
    SHARED: "shared: another person's, with owner.",
    RECEIVED: "received: a drop_id from list_drops.",
}


@dataclass(frozen=True)
class Variant:
    """The tool behind `service` for one listed tool."""

    tool: str
    # The listed tool's argument -> this tool's name for it.
    renames: dict[str, str] = field(default_factory=dict)
    # Arguments only this service takes, shown when it is offered.
    adds: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Arguments the listed tool needs and this one does not.
    not_needed: tuple[str, ...] = ()
    # What is different here, in a sentence.
    note: str = ""


_ONLY_EDITABLE = "Shared ones must be marked editable."

FAMILIES: dict[str, dict[str, Variant]] = {
    "search_files": {
        ONEDRIVE: Variant("onedrive_search"),
        SHARED: Variant("search_shared_files", note="shared without owner searches everyone's."),
    },
    "list_folder": {
        ONEDRIVE: Variant("onedrive_list_folder"),
        SHARED: Variant("list_shared_folder"),
    },
    "read_file": {
        ONEDRIVE: Variant("onedrive_read_file"),
        SHARED: Variant("read_shared_file"),
        RECEIVED: Variant("read_drop", {"file_id": "drop_id"}),
    },
    "download_file": {
        ONEDRIVE: Variant("onedrive_download_file"),
        SHARED: Variant("download_shared_file"),
        RECEIVED: Variant("download_drop", {"file_id": "drop_id"}),
    },
    "create_folder": {
        ONEDRIVE: Variant("onedrive_create_folder"),
        SHARED: Variant("create_shared_folder", note=_ONLY_EDITABLE),
    },
    "create_doc": {SHARED: Variant("create_shared_doc", note=_ONLY_EDITABLE)},
    "upload_file": {
        ONEDRIVE: Variant(
            "onedrive_upload_file",
            note="On OneDrive a taken name is refused (name_taken).",
        ),
        SHARED: Variant("upload_shared_file", note=_ONLY_EDITABLE),
    },
    "update_file_content": {
        ONEDRIVE: Variant(
            "onedrive_update_file",
            {"content": "content_text"},
            {
                "content_base64": {
                    "type": "string",
                    "description": "OneDrive only: the new bytes, base64-encoded, instead of "
                    "content.",
                }
            },
            ("content",),
        ),
        SHARED: Variant("update_shared_file", note=_ONLY_EDITABLE),
    },
    "rename_file": {
        ONEDRIVE: Variant("onedrive_rename_file"),
        SHARED: Variant("rename_shared_file", note=_ONLY_EDITABLE),
    },
    # Its `owner` argument already reaches a folder another person shares.
    "start_upload": {ONEDRIVE: Variant("onedrive_start_upload")},
}

# The names tools/list shows through another tool.
FOLDED: dict[str, tuple[str, str]] = {
    variant.tool: (listed, service)
    for listed, variants in FAMILIES.items()
    for service, variant in variants.items()
}

# An argument that is any use only to a connection that may call this tool, or holds this
# permission: left out of the list for the others. The tool still checks it when it is sent.
_ONLY_WITH: dict[tuple[str, str], str] = {
    ("start_upload", "owner"): "upload_shared_file",
    ("start_upload", "for_message"): ATTACHMENT_SEND,
    ("send_message", "attachments"): ATTACHMENT_SEND,
    ("send_message", "overflow"): ATTACHMENT_SEND,
    ("reply", "attachments"): ATTACHMENT_SEND,
    ("reply", "overflow"): ATTACHMENT_SEND,
}


def left_out(tool: str, may_use: Callable[[str], bool]) -> frozenset[str]:
    """The arguments of `tool` that are no use to this connection."""
    return frozenset(
        arg for (name, arg), needs in _ONLY_WITH.items() if name == tool and not may_use(needs)
    )


def _bad(message: str) -> CodedToolError:
    return CodedToolError("invalid_input", f"Invalid input: {message}")


def route(
    name: str, arguments: dict[str, Any], registered: Callable[[str], bool]
) -> tuple[str, dict[str, Any]]:
    """The tool that answers this call, and its arguments. Any other tool, and a call for
    Google Drive, comes back as it was."""
    variants = FAMILIES.get(name)
    if not variants or not isinstance(arguments, dict):
        return name, arguments
    # Sent empty is left out: some clients fill in every argument of the listed tool.
    arguments = {k: v for k, v in arguments.items() if v or k not in ("service", "owner")}
    service, owner = arguments.get("service"), arguments.get("owner")
    if not service and not (owner and SHARED in variants):
        return name, arguments
    offered = [s for s in SERVICES if s == DRIVE or s in variants]
    if name == "start_upload":
        offered.append(SHARED)
    wanted = service.strip().lower() if isinstance(service, str) else service or SHARED
    if wanted not in offered:
        raise _bad(f"for {name}, service must be one of: {', '.join(offered)}.")
    if owner and wanted == DRIVE:
        wanted = SHARED  # naming whose file it is says where it is
    if owner and wanted != SHARED:
        raise _bad(f'owner goes with service "{SHARED}", not "{wanted}".')
    rest = {k: v for k, v in arguments.items() if k != "service"}
    if name == "start_upload" and wanted == SHARED:
        if not owner:
            raise _bad('start_upload with service "shared" needs owner.')
        return name, rest
    if wanted == DRIVE:
        return name, rest
    variant = variants[wanted]
    if not registered(variant.tool):
        raise _bad(f"{_CALLED[wanted]}: not set up on this server.")
    return variant.tool, {variant.renames.get(k, k): v for k, v in rest.items()}


def asked_as(tool: str, called: str, argument: str) -> str:
    """The name the caller knows an argument of `tool` by, when it called `called`."""
    if tool == called:
        return argument
    listed, service = FOLDED[tool]
    renames = FAMILIES[listed][service].renames
    return next((ours for ours, theirs in renames.items() if theirs == argument), argument)


def as_called(text: str, tool: str, called: str) -> str:
    """A refusal of `tool` in the words of a client that called `called`, whose list does not
    have `tool`: the start of the message, and the name where it stands in quotes."""
    start = f"Error executing tool {tool}:"
    if text.startswith(start):
        text = f"Error executing tool {called}:{text[len(start) :]}"
    return text.replace(f"'{tool}'", f"'{called}' (service {FOLDED[tool][1]})")


def merged(tool: MCPTool, hints: dict[str, Any], dropped: frozenset[str]) -> MCPTool:
    """`tool` as it is listed for a connection that also has the places in `hints`
    (service -> the annotations of the tool behind it), without the `dropped` arguments."""
    schema = copy.deepcopy(tool.input_schema)
    args = schema.setdefault("properties", {})
    for name in dropped:
        args.pop(name, None)
    update: dict[str, Any] = {"input_schema": schema}
    if hints:
        # No longer about Drive alone.
        update["title"] = (tool.title or "").replace("Drive: ", "Files: ")
        variants = {s: FAMILIES[tool.name][s] for s in SERVICES if s in hints}
        for variant in variants.values():
            args.update(copy.deepcopy(variant.adds))
            if variant.not_needed and "required" in schema:
                schema["required"] = [r for r in schema["required"] if r not in variant.not_needed]
        says = [f"Default {DRIVE}.", *(_SAYS[s] for s in variants if s in _SAYS)]
        args["service"] = {
            "type": "string",
            "enum": [DRIVE, *variants],
            "description": " ".join(says),
        }
        if SHARED in variants:
            args["owner"] = {
                "type": "string",
                "description": "With shared: that person's email.",
            }
        places = [_CALLED[s] for s in variants]
        many = " and ".join([", ".join(places[:-1]), places[-1]] if places[1:] else places)
        notes = dict.fromkeys(v.note for v in variants.values() if v.note)
        update["description"] = " ".join(
            [str(tool.description or ""), f"Also for {many}: see service.", *notes]
        )
        update["annotations"] = _union(tool.annotations, list(hints.values()))
    return tool.model_copy(update=update)


def _union(own: Any, others: list[Any]) -> Any:
    """The hints of a tool that can do what each of these can: it is read-only only when
    all are, and it may destroy or reach out when any may."""
    if own is None:
        return own
    every = [own, *(o for o in others if o is not None)]
    return own.model_copy(
        update={
            "read_only_hint": all(h.read_only_hint for h in every),
            "destructive_hint": any(h.destructive_hint for h in every),
            "open_world_hint": any(h.open_world_hint for h in every),
        }
    )
