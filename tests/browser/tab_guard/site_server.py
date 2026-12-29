"""The website half of pages.mjs: Bot RBAC itself on a local port, built the way the
tests build it (in-memory store, fake Google sign-in), with one person signed in.

It prints one line of JSON (the address and that person's cookies), then does what each
line on stdin asks and answers with a line of JSON:

    {"do": "role", "name": ..., "form": {...}}   save a role on the role page -> its id
    {"do": "approve", "code": ..., "role_id": ...}   approve `botrbac login`'s code
"""

import json
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from scripts.make_screenshots import Person, free_port, serve  # noqa: E402


def save_role(person: Person, name: str, form: dict[str, str]) -> str:
    token = person.csrf("/terminal/roles/new")
    r = person.c.post(
        "/terminal/roles/save", data={"csrf": token, "name": name, "offline_days": "7", **form}
    )
    assert r.status_code == 303, (r.status_code, r.text[:400])
    listing = person.c.get("/terminal/roles").text
    for role_id, block in re.findall(r'id="role-(r_[^"]+)"(.*?)(?=id="role-|\Z)', listing, re.S):
        if name in block:
            return str(role_id)
    raise AssertionError(f"role {name!r} is not on the roles page")


def approve(person: Person, code: str, role_id: str) -> None:
    token = person.csrf(f"/device?code={code}")
    r = person.c.post(
        "/device/approve",
        data={"csrf": token, "code": code, "role_id": role_id, "name": "Sam's laptop"},
    )
    assert r.status_code == 303, (r.status_code, r.text[:400])


def main() -> None:
    out = sys.stdout
    # The app writes an audit line per call to stdout; only our answers belong there.
    sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - for the life of the process
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    serve(base, port)
    person = Person(base)
    person.sign_in_and_connect_drive()
    cookies = [{"name": c.name, "value": c.value or "", "url": base} for c in person.c.cookies.jar]
    print(json.dumps({"base": base, "cookies": cookies}), file=out, flush=True)
    for line in sys.stdin:
        ask = json.loads(line)
        try:
            if ask["do"] == "role":
                answer = {"role_id": save_role(person, ask["name"], ask["form"])}
            else:
                approve(person, ask["code"], ask["role_id"])
                answer = {}
        except Exception as exc:  # noqa: BLE001 - the caller prints it and fails
            answer = {"error": repr(exc)}
        print(json.dumps(answer), file=out, flush=True)


if __name__ == "__main__":
    main()
