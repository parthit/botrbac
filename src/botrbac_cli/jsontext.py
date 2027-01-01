"""Reading JSON that has to be an object (the CLI's own copy: it never imports the server).

`json.loads` answers whatever the text holds: a list, a number, null. Code that then calls
`.get` on it fails with an error nobody catches, and the command ends in a traceback. Use
`json_object` where only an object makes sense; it raises ValueError for the rest, as for
text that is not JSON. scripts/mypy_json.py makes mypy refuse an unchecked `json.loads`.
"""

import json
from typing import Any


def json_object(raw: str | bytes) -> dict[str, Any]:
    """The object in `raw`. ValueError when it is not JSON, or is JSON of another kind."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"not a JSON object: {type(data).__name__}")
    return data
