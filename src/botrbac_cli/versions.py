"""Which of two botrbac releases is older.

The website signs its own release into the role it sends, and this computer sends its own
with every call, so `botrbac doctor` and the Terminal page can both say when botrbac here is
behind the website. Nothing else is asked: no call to PyPI or GitHub. Releases only: two
commits of one release look the same.
"""

import re
from typing import Any

# The request header a computer names its release in (0.4.0 and later).
HEADER = "X-Botrbac-Version"
_RELEASE = re.compile(r"[0-9]{1,5}(\.[0-9]{1,5}){2}")


def release(value: Any) -> str:
    """`value` when it is a release number such as 0.4.0, else ""."""
    return value if isinstance(value, str) and _RELEASE.fullmatch(value) else ""


def older(mine: Any, theirs: Any) -> bool:
    """Whether release `mine` came before `theirs`. False when either is not a release."""
    if not release(mine) or not release(theirs):
        return False
    return [int(n) for n in mine.split(".")] < [int(n) for n in theirs.split(".")]
