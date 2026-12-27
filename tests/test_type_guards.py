"""The type checks still refuse what they were switched on for. A setting that is renamed or
a plugin that stops matching would leave the whole code base green and unchecked."""

import re
from pathlib import Path

import pytest
from mypy import api

ROOT = Path(__file__).resolve().parent.parent

MISTAKES = {
    "parsed JSON used as an object": 'import json\nx = json.loads("[]").get("a")\n',
    "a file's JSON indexed": "import json\nx = json.load(open('f'))['a']\n",
    "another service's answer trusted": (
        "import httpx\ndef f(r: httpx.Response) -> object:\n    return r.json()['a']\n"
    ),
    "a request's body trusted": (
        "from starlette.requests import Request\n"
        "async def f(r: Request) -> object:\n    return (await r.json()).get('a')\n"
    ),
    "a name set on one path only": "import os\nif os.name:\n    x = 1\nprint(x)\n",
    "a case nobody handles": (
        "from typing import Literal\ndef f(a: Literal['x', 'y']) -> None:\n"
        "    match a:\n        case 'x':\n            pass\n"
    ),
    "values that can never be equal": "def f(a: int) -> bool:\n    return a == 'x'\n",
    "a coroutine nobody awaits": (
        "async def g() -> int:\n    return 1\nasync def f() -> None:\n    g()\n"
    ),
    "a function used as a truth": "def g() -> bool:\n    return True\nx = 1 if g else 2\n",
    "an ignore that names nothing": "x: int = 'a'  # type: ignore\n",
}
FINE = (
    "import json\nfrom scoped_drive_mcp.jsontext import json_object\n"
    'a = json_object("{}").get("a")\nb = json.loads("[]")\n'
    'c = b.get("a") if isinstance(b, dict) else None\n'
)


@pytest.fixture(scope="module")
def said(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """What mypy says about each piece, with this repository's own settings."""
    folder = tmp_path_factory.mktemp("typed")
    names = {}
    for n, (what, text) in enumerate([*MISTAKES.items(), ("fine", FINE)]):
        (folder / f"piece_{n}.py").write_text(text, encoding="utf-8")
        names[f"piece_{n}"] = what
    settings = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    settings = settings.replace('"scripts/mypy_json.py"', f'"{ROOT}/scripts/mypy_json.py"')
    (folder / "pyproject.toml").write_text(settings, encoding="utf-8")
    out, err, _ = api.run(
        ["--config-file", str(folder / "pyproject.toml"), "--cache-dir", str(folder / "cache")]
        + ["--follow-imports=silent", *map(str, folder.glob("piece_*.py"))]
    )
    assert "error" in out, out + err
    answers = dict.fromkeys(names.values(), "")
    for line in out.splitlines():
        if found := re.search(r"(piece_\d+)\.py:\d+: error: (.*)", line):
            answers[names[found[1]]] += found[2] + "\n"
    return answers


@pytest.mark.parametrize("what", MISTAKES)
def test_mypy_refuses(said: dict[str, str], what: str) -> None:
    assert said[what], f"mypy no longer minds: {what}"


def test_a_checked_value_passes(said: dict[str, str]) -> None:
    assert said["fine"] == ""
