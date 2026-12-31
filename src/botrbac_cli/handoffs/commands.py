"""`botrbac handoff create | accept | return | apply | list | show | stop | message …`.

Each command that sends, accepts or writes shows all of it first and asks. Where there is no
one to ask (no terminal, or inside an agent's session) it stops unless `--yes` was typed, and
botrbac's hook refuses that to agents (`protect.py`). `message` and `messages` ask nobody.
"""

import argparse
import contextlib
import dataclasses
import functools
import re
import shlex
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from .. import policy, state
from ..api import Api, ApiError
from ..queue import AuditQueue
from ..secretfiles import secret_file
from . import brief, bundle, carry, keys, known, launcher, start, talk, verify, worktree
from .bundle import EDIT, MAX_OUTPUT, READ, BadBundle, Bundle, Untracked
from .carry import ENCRYPTED, SEALED, Peer, Stopped
from .report import Report
from .report import text as report_text
from .seal import BACK, OUT, Own, SealError
from .worktree import Changed, GitError, MissingBase, Repo, Scratch

FOLLOW = 5.0  # seconds between two looks at the conversation
Command = Callable[[argparse.Namespace], int]


def _guarded(command: Command) -> Command:
    """What stops a command, in words and with exit code 1."""

    @functools.wraps(command)
    def run(args: argparse.Namespace) -> int:
        try:
            return command(args)
        except known.KeyStopped as exc:
            print(exc, file=sys.stderr)
        except BadBundle as exc:
            print("Refused. Nothing was sent or changed:", file=sys.stderr)
            for problem in exc.problems[:40]:
                print(brief.theirs(problem), file=sys.stderr)
            _ways_through(exc.problems, args.handoff_cmd == "return")
        except (Stopped, GitError, SealError) as exc:
            print(f"Stopped: {exc}" + ("" if str(exc).endswith(".") else "."), file=sys.stderr)
        except ApiError as exc:
            if not exc.message:
                raise
            print(f"The website refused that: {brief.one_line(exc.message, 500)}", file=sys.stderr)
        return 1

    return run


def _ways_through(problems: list[str], returning: bool) -> None:
    if any("runs by itself" in p for p in problems):
        print("To let one of the files that run through, after looking at it: --allow-file PATH",
              file=sys.stderr)  # fmt: skip
    if any("holds secrets" in p for p in problems):
        print("To send a file of secrets anyway: --allow-secret PATH", file=sys.stderr)
    named = [
        p.rsplit(": ", 1)[0] for p in problems if "runs by itself" in p or "holds secrets" in p
    ]
    if returning and named:
        keep = " ".join(f"--leave-out {shlex.quote(brief.one_line(n, 400))}" for n in named[:10])
        print(f"To keep it here: {keep}", file=sys.stderr)


def _can_ask(args: argparse.Namespace) -> None:
    from .. import main  # it imports this module for the command line

    if not args.yes and not main._interactive():
        raise Stopped(
            "This needs a person to say yes. Run it yourself in a terminal, or add --yes there"
        )


def _ask(args: argparse.Namespace, question: str) -> bool:
    _can_ask(args)
    if args.yes:
        return True
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _api(args: argparse.Namespace) -> Api:
    from .. import main

    return main._api(args)


def _size(count: int) -> str:
    if count < 1024:
        return f"{count} bytes"
    return f"{count / 1024:.0f} KB" if count < 1024 * 1024 else f"{count / 1048576:.1f} MB"


def _files(count: int) -> str:
    return "1 file" if count == 1 else f"{count} files"


def _no_secrets(found: Bundle, allowed: list[str]) -> None:
    secret = bundle.find(found, allowed)
    if not secret:
        return
    lines = "\n".join(f"  {finding}" for finding in secret[:40])
    raise Stopped(
        f"This looks like a key or token, so nothing was sent:\n{lines}\n"
        "Take it out. If a file is fine as it is, add --allow-secret with its exact name."
    )


# ---- create ------------------------------------------------------------------------------


def until(said: str) -> int:
    """`2h`, `3d` or a date (its end, here), as a time. argparse shows the text of an error."""
    now = time.time()
    match = re.fullmatch(r"(\d{1,3})([hd])", said.strip())
    if match:
        end = now + int(match[1]) * (3600 if match[2] == "h" else 86400)
    else:
        try:
            end = time.mktime(time.strptime(f"{said.strip()} 23:59:59", "%Y-%m-%d %H:%M:%S"))
        except (ValueError, OverflowError):
            raise argparse.ArgumentTypeError(f"{said!r}: use 2h, 3d or 2030-01-31") from None
    if not now < end <= now + 31 * 86400:
        raise argparse.ArgumentTypeError("a handoff ends within the next 30 days")
    return int(end)


def _new_files(repo: Repo, named: list[str]) -> list[Untracked]:
    out = []
    for name in dict.fromkeys(named):
        # Without following a link: what is sent is this file, or nothing.
        full = Path.cwd() / name
        try:
            path = (full.parent.resolve() / full.name).relative_to(repo.top.resolve()).as_posix()
        except ValueError:
            raise Stopped(f"{brief.one_line(name)} is outside this project.") from None
        if worktree.through_link(repo.top, path) or not full.is_file():
            raise Stopped(f"{brief.one_line(name)} is not an ordinary file.")
        if repo.git("ls-files", "-z", "--", f":(top,literal){path}"):
            continue  # git knows it, so it is in the diff already
        mode = "100755" if full.stat().st_mode & 0o100 else "100644"
        out.append(Untracked(path, mode, full.read_bytes()))
    return out


def _tests(args: argparse.Namespace, inside: Path | None = None) -> dict[str, Any] | None:
    """What the person says about the tests. Nothing is run."""
    if not args.test:
        if args.exit is not None:
            raise Stopped("--exit goes with --test COMMAND.")
        return None
    said: dict[str, Any] = {"command": args.test}
    if args.exit is not None:
        said["exit"] = args.exit
    output = getattr(args, "output", None)
    if output and inside is not None:
        full = Path(output).resolve()
        if inside.resolve() not in full.parents or not full.is_file() or secret_file(full.name):
            raise Stopped("--output takes a file with the test's output, in the handoff's folder.")
        said["output"] = full.read_text(encoding="utf-8", errors="replace")[-MAX_OUTPUT:]
    return said


@dataclasses.dataclass(frozen=True)
class To:
    """Who it goes to: `name` for the website, and the computer to seal to, if any."""

    name: str
    own: Own | None = None
    computer: str = ""
    email: str | None = None

    @property
    def sealed(self) -> bool:
        return self.own is not None

    def peer(self, api: Api) -> Peer | None:
        """The computer with its key checked. The website gives another person's key only
        between the two computers of a handoff, so this comes after `create` made the draft."""
        return carry.peer(api, self.own, self.computer, self.email) if self.own else None


def _receiver(args: argparse.Namespace, api: Api) -> To:
    to = args.to.strip()
    if args.not_sealed:
        return To(to)
    met = known.remembered()
    try:
        own = keys.this_computer(api)
    except ApiError as exc:
        # With computers met before, a website that knows nothing of keys is not an old one.
        if exc.status != 404 or args.sealed or args.to_computer or met:
            raise
        return To(to)  # a website from before sealed handoffs
    ids: list[str] = []
    email: str | None = to.lower() if "@" in to else None
    if args.to_computer:
        ids = [args.to_computer]
    elif to.startswith("t_"):
        ids = [to]
        email = next((c.email for c, _ in met if c.id == to), None)
        if email is None and to not in {row["id"] for row in api.sealing_keys()}:
            raise Stopped(
                f"{to} is not one of your computers. Say whose it is: "
                f"--to ADDRESS --to-computer {to}"
            )
    elif email:
        ids = [c.id for c, _ in met if c.email == email and c.id != own.computer.id]
    else:
        ids = [
            str(row["id"])
            for row in api.sealing_keys()
            if str(row.get("name", "")).lower() == to.lower() and row["id"] != own.computer.id
        ]
    if len(ids) > 1:
        raise Stopped(f"{to} has more than one computer: add --to-computer with one of "
                      f"{', '.join(sorted(ids))}.")  # fmt: skip
    if not ids:
        if args.sealed:
            raise Stopped(
                f"This computer has met no computer of {to}, so it cannot seal to one. "
                "Ask them for its id (botrbac handoff keys, on theirs) and add --to-computer"
            )
        return To(to)
    # Decided here, and never quietly undone: if its key is gone or changed, nothing is sent.
    # With no address given it is one of this person's own, and has to have their address.
    return To(email or ids[0], own, ids[0], email or own.computer.email)


def _in_words(them: Peer | None) -> None:
    print(SEALED if them else ENCRYPTED)
    if them:
        print(them.said())


def _pack(args: argparse.Namespace, repo: Repo) -> tuple[Bundle, int]:
    """The work here as a bundle, and how many commits of this branch are part of it."""
    base, ahead = (repo.commit(args.base), 0) if args.base else repo.base()
    if args.base and not repo.contains(base):
        raise Stopped("--base is not a commit that this branch started from.")
    new = _new_files(repo, args.file)
    with Scratch(repo) as scratch:
        tracked = scratch.now()
        patch = scratch.patch(base, tracked)
        for untracked in new:
            scratch.put(untracked)
        made = Bundle(
            base, scratch.write(), patch, tuple(new), may=READ if args.read_only else EDIT
        )
    changes = made.changes()
    problems = bundle.refusals(changes, args.allow_file, args.allow_secret)
    if problems:
        raise BadBundle(*problems)
    if not changes:
        raise Stopped("There is no unfinished work here: nothing differs from the base commit.")
    return made, ahead


def _left_out(repo: Repo, sent: Bundle) -> list[str]:
    named = {new.path for new in sent.untracked}
    found = repo.git("ls-files", "-z", "--others", "--exclude-standard").split("\0")
    return [name for name in found if name and name not in named]


@_guarded
def cmd_create(args: argparse.Namespace) -> int:
    from .. import main

    repo = Repo.at(Path.cwd())
    made, ahead = _pack(args, repo)
    note = args.note
    if note is None:
        note = ""
        if main._interactive() and not args.yes:
            with contextlib.suppress(EOFError):
                note = input("A short note for them (Enter for none): ").strip()
    branch, changes, tests = repo.branch(), made.changes(), _tests(args)
    asked = brief.prompts(Path.cwd()) if args.include_prompts else []
    if args.include_prompts and not asked:
        print("No Claude Code prompts were found for this folder, so none are included.")
    words = brief.write(
        branch=branch,
        base=made.base,
        ahead=ahead,
        changes=changes,
        tests=tests,
        tests_seen=brief.last_tests(AuditQueue().recent(2000), repo.top),
        note=note,
        asked=asked,
    )
    title = args.title or f"Unfinished work on {branch or made.base[:12]}"
    made = dataclasses.replace(made, title=title, brief=words, tests=tests)
    _no_secrets(made, args.allow_secret)
    text = bundle.dump(made)
    api = _api(args)
    to = _receiver(args, api)

    print(f"Hand over to {brief.one_line(to.name)}: {brief.one_line(title)}\n")
    print(brief.clean(words))
    left = _left_out(repo, made)
    if left:
        print("\nNot included, because git does not know them (add with --file):")
        for name in left[:20]:
            print(f"  {brief.one_line(name, 400)}")
        if len(left) > 20:
            print(f"  and {len(left) - 20} more")
    print(f"\nLeaves this computer: the changes to {_files(len(changes))} and the text above, "
          f"{_size(carry.travels(text, to.sealed))}.")  # fmt: skip
    print("They may look only." if args.read_only else "They may change it and send it back.")
    print(SEALED if to.sealed else ENCRYPTED)
    _can_ask(args)  # with nobody to ask there is no draft either
    # Sealed: asked in there, once the empty draft let us check their key and show its words.
    if not to.sealed and not _ask(args, "Send it?"):
        print("Not sent.")
        return 1
    answer = _send_out(api, args, repo, made, text, to)
    if answer is None:
        print("Not sent.")
        return 1
    waits = _waits(answer)
    print(f"{'Ready' if waits else 'Sent'}: {answer['id']}\nCheck code: {bundle.check_code(text)}")
    if waits and args.allow_secret and not to.sealed:
        print("If the website finds a secret in it too, it asks you for the file's name there.")
    print(f"What came back is not applied by itself: botrbac handoff apply {answer['id']}")
    return 0


def _waits(answer: dict[str, Any]) -> bool:
    """Is it still for the person to say yes on the website? Says where."""
    url = answer.get("approve_url")
    if url:
        print(f"It waits for your OK: {brief.one_line(url, 500)}")
    return bool(url)


def _send_out(
    api: Api, args: argparse.Namespace, repo: Repo, made: Bundle, text: str, to: To
) -> dict[str, Any] | None:  # fmt: skip
    body: dict[str, Any] = {
        "to": to.name, "kind": "code", "sealed": to.sealed,
        "parts": len(carry.pieces(text)), "size": carry.travels(text, to.sealed),
        "check": bundle.check_code(text),
    }  # fmt: skip
    if args.until:
        body["ends_at"] = args.until
    if to.sealed:
        body["to_terminal"] = to.computer
    else:
        body |= {
            "title": made.title, "brief": made.brief, "base": made.base,
            "files": [{"path": c.path, "change": c.what} for c in made.changes()],
            "patch_sha256": made.patch_sha256,
        }  # fmt: skip
    answer = api.handoff("create", **body)
    handoff_id = carry.checked_id(answer.get("id"))
    try:
        turn = answer.get("turn")
        if type(turn) is not int or turn < 1:
            raise Stopped("The website did not say which turn it is.")
        them = to.peer(api)
        if them:
            print(f"To the computer {them.them.id} of {them.them.email}. {them.said()}")
            if not _ask(args, "Send it?"):
                _drop(api, handoff_id)
                return None
        # Kept before it leaves: `apply` compares with this, whatever the website says later.
        carry.keep(
            handoff_id, side="sent", folder=str(repo.top), sent=text, title=made.title, to=to.name,
            sealed=to.sealed, allow_file=args.allow_file, allow_secret=args.allow_secret,
            **({"peer": carry.facts(them.them)} if them else {}),
        )  # fmt: skip
        last = carry.send(api, handoff_id, turn, OUT, text, them)
    except BaseException:
        # A draft without its work, or half of it, must not wait there.
        _drop(api, handoff_id)
        raise
    return {"id": handoff_id, **last}


def _drop(api: Api, handoff_id: str) -> None:
    try:
        api.handoff("stop", id=handoff_id)
    except (ApiError, httpx.HTTPError):
        print(f"A draft is left there. Run: botrbac handoff stop {handoff_id}", file=sys.stderr)
    state.remove(f"handoffs/{handoff_id}.json")


# ---- by itself, when the agent ran out of tokens -----------------------------------------


@_guarded
def cmd_auto(args: argparse.Namespace) -> int:
    """`create --auto`: started by the hook for a usage limit. Sends only to the one receiver
    the person set "Send without asking" for, and never the same work twice."""
    api = _api(args)
    auto = api.handoff("list").get("auto")
    if not isinstance(auto, dict) or not isinstance(auto.get("to"), str) or not auto["to"]:
        return 0
    repo = Repo.at(Path.cwd())
    # Nobody looks at this one, so the website's word alone is not enough: it goes sealed, to a
    # computer of theirs that a person here compared the words with and let in.
    theirs = [c.id for c in known.let_in() if c.email == auto["to"].lower()]
    if len(theirs) != 1:
        raise Stopped(f"Nothing goes to {brief.one_line(auto['to'])} by itself: it takes one "
                      f"computer of theirs that you allowed. {keys.HOW_TO_ALLOW}")  # fmt: skip
    args.to, args.to_computer, args.yes, args.sealed = auto["to"], theirs[0], True, True
    made, _ahead = _pack(args, repo)
    before = state.read_json("handoffs/auto.json", {}).get(str(repo.top))
    if before == [made.base, made.tree]:
        return 0
    args.note = args.note or "Sent by itself: the agent reached its usage limit."
    code = cmd_create(args)
    if code == 0:
        state.update_json(
            "handoffs/auto.json",
            lambda kept: kept.update({str(repo.top): [made.base, made.tree]}),
        )
    return code


# ---- accept ------------------------------------------------------------------------------


def _name(view: dict[str, Any], side: str) -> str:
    who = view.get(side)
    if not isinstance(who, dict):
        return "someone"
    return brief.one_line(who.get("email") or "someone", 100)


def _warn_unsealed(view: dict[str, Any], side: str) -> None:
    who = view.get(side)
    email = who.get("email") if isinstance(who, dict) else None
    if any(c.email == email for c, _ in known.remembered()):
        print(f"This one is not sealed, though you have met a computer of {_name(view, side)}. "
              "If you did not expect that, ask them.")  # fmt: skip


@_guarded
def cmd_accept(args: argparse.Namespace) -> int:
    api, handoff_id = _api(args), carry.checked_id(args.id)
    view = carry.view(api, handoff_id)
    kept = carry.record(handoff_id)
    if kept.get("side") == "received" and Path(str(kept.get("place"))).is_dir():
        print(f"You accepted this already. The work is in {kept['place']}")
        for note in talk.notes(api, view)[-1:]:
            print(f"They sent it back:\n{brief.theirs(note)}")
        if kept.get("sealed"):
            _say_if_recording()
        return _start(args, api, handoff_id, kept) if args.command_line else 0
    if view.get("yours") != "received":
        raise Stopped("You sent this one. What came back: botrbac handoff apply " + handoff_id)
    if view.get("state") not in ("offered", "accepted", "working"):
        raise Stopped(f"This handoff is {brief.one_line(view.get('state'))}.")
    agent = start.agent_of(args.command_line) if args.command_line else ""
    repo = Repo.at(Path.cwd())
    sender = _from(api, handoff_id, kept, view)
    text = carry.fetch(api, handoff_id, view["turn"], OUT, view.get("parts"), sender)
    if view.get("check") and view["check"] != bundle.check_code(text):
        raise Stopped("What came is not what its check code is of. Ask for it to be sent again.")
    sent = bundle.load(text, allowed=args.allow_file, secret=args.allow_secret)
    _no_secrets_in(sent, args.allow_secret)
    place = Path(args.into).expanduser().absolute() if args.into else None
    if place:
        worktree.free(place)
    else:
        place = worktree.place_for(repo, handoff_id)
    branch = f"handoff/{handoff_id}"
    with Scratch(repo) as scratch:
        try:
            scratch.tree_of(sent)  # before anything is accepted: does it fit here?
        except MissingBase as exc:
            raise Stopped(_get_base(repo, exc.commit)) from None
    inside = _sandbox(args, agent) if agent else False

    who = sender.them.email if sender else _name(view, "from")
    print(f"From {who}:\n{brief.theirs(f'{sent.title}\n\n{sent.brief}')}")
    print(f"\n{SEALED if sender else ENCRYPTED}")
    if sender:
        print(sender.said())
        _say_if_recording()
    else:
        _warn_unsealed(view, "from")
    print(f"Check code: {bundle.check_code(text)}")
    print(f"A new folder: {place}\nOn a new branch: {branch}\nThis folder is not touched.")
    if agent:
        role = start.ROLES[sent.may]["name"]
        print(f"Starts there: {shlex.join(args.command_line)}\n"
              f"Its role: this computer's, and no wider than: {role}")  # fmt: skip
        print("In the sandbox." if inside else start.WITHOUT_SANDBOX)
        if not inside and sent.may != READ and start.only_looks(agent):
            print(f"This computer's role lets {agent} look, and it cannot change files. So it "
                  "cannot finish this work. First give this computer a wider role on the website "
                  "(Terminal, Terminals), then run: botrbac sync")  # fmt: skip
    if not _agent_may(args, view, sender) and not _ask(args, "Accept it?"):
        print("Not accepted.")
        return 1
    if view["state"] == "offered":
        api.handoff("accept", id=handoff_id, turn=view["turn"])
    worktree.add_worktree(repo, sent, place, branch)
    kept = {
        "side": "received", "place": str(place), "branch": branch, "sent": text,
        "sealed": sender is not None, "from": who, "title": sent.title,
        "allow_file": args.allow_file, "allow_secret": args.allow_secret,
    }  # fmt: skip
    carry.keep(handoff_id, **kept)
    print(f"The work is in {place}")
    if agent:
        return _start(args, api, handoff_id, kept)
    print(f"When it is done, in that folder: botrbac handoff return {handoff_id}")
    return 0


def _from(api: Api, handoff_id: str, kept: dict[str, Any], view: dict[str, Any]) -> Peer | None:
    """The computer that sealed it, kept from the first time it is looked at, or None."""
    if kept.get("peer"):
        return carry.other_end(api, {"side": "received", "sealed": True, **kept}, view)
    if view.get("protection") != SEALED:
        return None
    who = view.get("from")
    who = who if isinstance(who, dict) else {}
    them = carry.peer(api, keys.this_computer(api), who.get("terminal"), who.get("email"))
    carry.keep(handoff_id, peer=carry.facts(them.them))
    return them


def _say_if_recording() -> None:
    """The words of the handoff are never recorded (unrecorded.py). What an agent here runs is."""
    if policy.command_key():
        print("Record commands is on: what your agent runs on these files, their names too, is "
              "kept where our server can read it.")  # fmt: skip


def _agent_may(args: argparse.Namespace, view: dict[str, Any], sender: Peer | None) -> bool:
    """May this be accepted with nobody at the keyboard? Only sealed, from a computer whose words
    a person here compared and that they let in; and it is the person's own, or their rule on the
    website took it. The website's word is never enough: it could have written the work."""
    if _person() or args.yes:
        return False  # `_ask` settles it
    if sender and sender.compared and sender.them in known.let_in():
        if carry.by_itself(view, sender):
            return True
        raise Stopped("This waits for a person: Accept by itself did not take it on the website. "
                      "Run it yourself in a terminal")  # fmt: skip
    raise Stopped(f"This needs a person to say yes: run it yourself in a terminal. "
                  f"{keys.HOW_TO_ALLOW}")  # fmt: skip


def _no_secrets_in(sent: Bundle, allowed: list[str]) -> None:
    """The sender's computer checked too. What it let through is only said here."""
    for finding in bundle.find(sent, allowed)[:20]:
        print(f"Looks like a key or token:\n{brief.theirs(finding)}")


def _get_base(repo: Repo, commit: str) -> str:
    remotes = repo.git("remote").split()
    get = f"git fetch {remotes[0]}" if remotes else "git fetch from the place they push to"
    return (
        f"The work starts from commit {commit[:12]}, and this copy of the project does not have "
        f"it. Run: {get}. If it is still missing, ask them to push that commit. Then accept "
        "again. Nothing was accepted."
    )


def _sandbox(args: argparse.Namespace, agent: str) -> bool:
    """Is it started in the sandbox? Otherwise its hook has to be there. Says why not."""
    why = "--no-sandbox" if args.no_sandbox else start.without_sandbox(agent)
    if not why:
        return True

    def may_add(what: str) -> bool:
        if args.yes or not _person():
            return False
        print(what)
        return _ask(args, "Put it in now?")

    start.needs_hook(agent, Path.cwd(), may_add)
    print(f"The sandbox is not used: {why}.")
    return False


def _start(args: argparse.Namespace, api: Api, handoff_id: str, kept: dict[str, Any]) -> int:
    from .. import main

    command, place = list(args.command_line), Path(str(kept["place"]))
    agent = start.agent_of(command)
    sent = bundle.load(str(kept["sent"]), allowed=kept["allow_file"], secret=kept["allow_secret"])
    inside = _sandbox(args, agent)
    asked = talk.notes(api, carry.view(api, handoff_id))
    # Without a shell, which "look only" does not give outside the sandbox, it cannot type them.
    talks = inside or sent.may != READ
    prompt = brief.for_agent(sent, str(kept["from"]), handoff_id, asked, talks)
    command = start.with_prompt(agent, command, prompt)
    code = start.start(handoff_id, sent.may, place, command, api, inside, main.main)
    if inside and code == 127:  # what the sandbox ends with when there is no such program
        print(f"The sandbox's image may not have {command[0]} in it. To build it with the agents: "
              "docker build --build-arg INSTALL_AGENTS=1 (docs/sandbox-vm.md). Then run the "
              "same accept again.", file=sys.stderr)  # fmt: skip
    print(f"To send it back: botrbac handoff return {handoff_id}", file=sys.stderr)
    return code


# ---- return ------------------------------------------------------------------------------


def _here(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """The received handoff named, or the one whose folder this is."""
    if args.id:
        kept = carry.record(args.id)
        if kept.get("side") != "received":
            raise Stopped("That handoff was not accepted on this computer.")
        return args.id, kept
    here = Path.cwd().resolve()
    for handoff_id, kept in carry.records().items():
        if kept["side"] == "received":
            place = Path(str(kept["place"])).resolve()
            if place == here or place in here.parents:
                return handoff_id, kept
    raise Stopped("This folder is not a handoff's. Name one: botrbac handoff return ID")


@_guarded
def cmd_return(args: argparse.Namespace) -> int:
    handoff_id, kept = _here(args)
    place = Path(str(kept["place"]))
    if not place.is_dir():
        raise Stopped(f"Its folder is gone: {place}.")
    sent = bundle.load(str(kept["sent"]), allowed=kept["allow_file"], secret=kept["allow_secret"])
    allowed = [*kept["allow_file"], *args.allow_file]
    secret = [*kept["allow_secret"], *args.allow_secret]
    repo = Repo.at(place)
    with Scratch(repo) as scratch:
        scratch.tree_of(sent)
        tree, nested = scratch.folder(place, sent.tree, args.leave_out)
        if nested:
            raise Stopped(f"{brief.one_line(nested[0])} is a git project of its own, which cannot "
                          "go back. Take it out, or name it in .gitignore")  # fmt: skip
        patch = scratch.patch(sent.tree, tree)
    back = Bundle(
        sent.base, tree, patch, title=sent.title, notes=args.note or "",
        tests=_tests(args, place), may=sent.may, over=sent.tree,
        claimed=tuple(dict.fromkeys(args.changed)) if args.changed else None,
    )  # fmt: skip
    changes = back.changes()
    problems = bundle.refusals(changes, allowed, secret)
    if problems:
        raise BadBundle(*problems)
    if sent.may == READ and changes:
        raise Stopped("This handoff is to look only, and files were changed. Undo that, or keep "
                      "them out with --leave-out. Notes go back with --note.")  # fmt: skip
    if not changes and not back.notes:
        raise Stopped("Nothing was changed. To send only words: --note TEXT.")
    _no_secrets(back, secret)
    if back.claimed is None and changes and (args.yes or not _person()):
        # Not what git found: compared with itself it would prove nothing.
        raise Stopped("Say which files you changed, each with its own --changed: botrbac handoff "
                      f"return {handoff_id} --changed FILE")  # fmt: skip
    api = _api(args)
    view = carry.view(api, handoff_id)
    to = carry.other_end(api, kept, view)

    print(f"Changed files: {len(changes)}")
    for line in brief.file_lines(changes):
        print(f"  {line}")
    back = _claimed(args, back, [change.path for change in changes])
    text = bundle.dump(back)
    print(f"Back to {to.them.email if to else _name(view, 'from')}:\n{brief.theirs(sent.title)}")
    if back.tests:
        print(f"Tests, as you say: {brief.one_line(back.tests['command'])}, "
              f"exit code {back.tests.get('exit', 'not said')}")  # fmt: skip
    if back.notes:
        print(f"Note: {brief.clean(back.notes)}")
    print(f"Leaves this computer: {_size(carry.travels(text, to is not None))}.")
    _in_words(to)
    by_itself = carry.own_work(view, to) or view.get("mode") == "free"
    if not (by_itself and not _person()) and not _ask(args, "Send it back?"):
        print("Not sent.")
        return 1
    turn = view.get("turn")
    if type(turn) is not int:
        raise Stopped("The website did not say which turn it is.")
    carry.send(api, handoff_id, turn, BACK, text, to)
    body: dict[str, Any] = {
        "id": handoff_id, "turn": turn, "parts": len(carry.pieces(text)),
        "size": carry.travels(text, to is not None),
    }  # fmt: skip
    if to is None:
        body |= {
            "summary": back.notes,
            "patch_sha256": back.patch_sha256,
        }  # fmt: skip
        if back.claimed is not None:  # left out: they did not say. [] would say "nothing"
            body["claimed"] = list(back.claimed)
        if back.tests:
            body["tests"] = brief.clean(back.tests["command"])
    if not _waits(api.handoff("return", **body)):
        print("Sent back.")
    print(f"The folder stays: {place}")
    return 0


def _claimed(args: argparse.Namespace, back: Bundle, changed: list[str]) -> Bundle:
    """What the person says they changed: --changed, or a yes to the list they just saw."""
    if back.claimed is not None:
        return back
    if changed and not _ask(args, "Are these the files you changed?"):
        raise Stopped("Not sent. Say which ones you did change, each with --changed FILE. To keep "
                      "a change here: --leave-out FILE")  # fmt: skip
    return dataclasses.replace(back, claimed=tuple(changed))


def _person() -> bool:
    from .. import main

    return main._interactive()


# ---- apply -------------------------------------------------------------------------------


def _changed_text(exc: Changed) -> str:
    lines = [brief.theirs(brief.one_line(name, 400)) for name in exc.files[:40]]
    others = [name for name in exc.files if name not in exc.came]
    out = ["This folder changed since you handed it over. Nothing was applied. What differs:"]
    out += lines
    if others:
        out.append("Commit these, or put them aside with git stash push -- FILE, then apply.")
    if exc.came:
        out.append(
            "These also came back, so put them back as they were when you handed them over "
            "(keep your version somewhere else first), then apply:\n"
            + "\n".join(brief.theirs(brief.one_line(n, 400)) for n in exc.came[:20])
        )
    return "\n".join(out)


@_guarded
def cmd_apply(args: argparse.Namespace) -> int:
    handoff_id = carry.checked_id(args.id)
    kept = carry.record(handoff_id)
    if kept.get("side") != "sent":
        raise Stopped("This computer did not send that handoff.")
    api = _api(args)
    view = carry.view(api, handoff_id)
    if kept.get("applied") == view.get("turn"):
        print("This was applied already.")
        return 0 if view.get("state") == "closed" else _close(api, handoff_id, kept)
    result, where = view.get("result"), brief.one_line(view.get("state"))
    if where in ("declined", "cancelled", "expired"):
        raise Stopped(f"Nothing came back that can be applied: it is {where}.")
    # Closed: the person accepted the result on the website. It is still there for a while.
    if where not in ("returned", "closed") or not isinstance(result, dict):
        raise Stopped(f"Nothing came back yet: it is {where}.")
    them = carry.other_end(api, kept, view)
    sent = bundle.load(str(kept["sent"]), allowed=kept["allow_file"], secret=kept["allow_secret"])
    try:
        text = carry.fetch(api, handoff_id, view["turn"], BACK, result.get("parts"), them)
    except ApiError as exc:
        if where != "closed" or exc.status not in (404, 409):
            raise
        raise Stopped("It is too late: this was accepted on the website, which keeps the files for "
                      f"7 days after that. Ask {_name(view, 'to')} to send it again as a new "
                      "handoff. Their folder is still on their computer, unless they deleted "
                      "it") from None  # fmt: skip
    allowed = [*kept["allow_file"], *args.allow_file]
    secret = [*kept["allow_secret"], *args.allow_secret]
    back = bundle.load(text, back=True, allowed=allowed, secret=secret)
    repo = Repo.at(Path(str(kept["folder"])))
    changes = back.changes()
    if sent.may == READ and changes:
        raise Stopped("You let them look only, and files came back. Nothing was applied.")
    with Scratch(repo) as scratch:
        scratch.tree_of(back, sent)
        try:
            worktree.check_folder(scratch, sent, [c.path for c in changes])
        except Changed as exc:
            print(_changed_text(exc), file=sys.stderr)
            return 1

    print(f"From {them.them.email if them else _name(view, 'to')}:\n{brief.theirs(sent.title)}")
    print(SEALED if them else ENCRYPTED)
    if back.notes:
        print(f"\nTheir note:\n{brief.theirs(back.notes)}")
    if back.tests:
        print(f"\nTheir tests, as they say (exit code {back.tests.get('exit', 'not said')}):\n"
              f"{brief.theirs(brief.one_line(back.tests['command']))}")  # fmt: skip
        if back.tests.get("output"):
            print(brief.theirs(back.tests["output"][-4000:]))
    print(f"\n{brief.clean(back.patch.decode('utf-8', 'replace'))}")
    for finding in bundle.find(back, secret)[:20]:
        print(f"Looks like a key or token:\n{brief.theirs(finding)}")
    if args.run_tests and sent.tests:
        print(f"Running your test command on a copy: {brief.one_line(sent.tests['command'])}")
        if not verify.sandbox_ready():
            print("The sandbox is not set up, so the code that came back runs as you, and can "
                  "read your files and use your network.")  # fmt: skip
        if not _ask(args, "Run it?"):
            args.run_tests = False
    report = verify.check(
        sent, back, list(back.claimed) if back.claimed is not None else None, repo.top,
        args.run_tests, allowed=allowed, secret=secret,
    )  # fmt: skip
    print(report_text(report))
    print(f"\nChanges in {repo.top}: {_files(len(changes))}")
    print(brief.theirs("\n".join(brief.file_lines(changes))))
    if not _ask(args, "Apply it?"):
        print("Not applied. Nothing changed.")
        return 1
    try:
        done = worktree.put_in_place(repo, sent, back)
    except Changed as exc:
        print(_changed_text(exc), file=sys.stderr)
        return 1
    kept["proof"] = report.as_dict()
    carry.keep(handoff_id, applied=view["turn"], proof=kept["proof"])
    print(f"Applied: {_files(len(done))}. Nothing was run or committed.")
    try:
        return _close(api, handoff_id, kept)
    except ApiError as exc:
        if where != "closed" or exc.status != 409:
            raise
        return 0  # the website had deleted the files in between, and it is over there already


def _close(api: Api, handoff_id: str, kept: dict[str, Any]) -> int:
    """Tell the website what the check found. It deletes the files then."""
    proof = kept.get("proof") or {}
    if kept["sealed"]:
        # The report names files, which were sealed. `show` prints it on this computer.
        proof = {"answer": Report.answer_in(proof)}
    api.handoff("close", id=handoff_id, proof=proof)
    return 0


# ---- list, show, stop, decline, again ----------------------------------------------------


@_guarded
def cmd_list(args: argparse.Namespace) -> int:
    rows = _api(args).handoff("list").get("handoffs")
    views = [v for v in rows if isinstance(v, dict)] if isinstance(rows, list) else []
    carry.note_seen(views)
    if not views:
        print("No handoffs.")
    for view in views:
        mine = view.get("yours") == "sent"
        who = ("to " if mine else "from ") + _name(view, "to" if mine else "from")
        print(f"{brief.one_line(view.get('id'), 64)}  {brief.one_line(view.get('state')):9}  "
              f"{who}\n{brief.theirs(_title(view))}")  # fmt: skip
        _why_it_waits(view)
    return 0


def _why_it_waits(view: dict[str, Any]) -> None:
    """The website's sentence for when Run freely is on and this side still needs its person."""
    free = view.get("free")
    if isinstance(free, dict) and free.get("note"):
        print(brief.one_line(free["note"], 300))


def _title(view: dict[str, Any]) -> str:
    """A sealed one's title is only known where it was opened."""
    kept = carry.record(view.get("id"))
    return brief.one_line(kept.get("title") or view.get("title") or "", 120)


@_guarded
def cmd_show(args: argparse.Namespace) -> int:
    api = _api(args)
    view = carry.view(api, args.id)
    kept = carry.record(args.id)
    if kept.get("side"):
        carry.other_end(api, kept, view)  # stops when it is with someone else now
    print(f"{brief.theirs(_title(view))}\nFrom {_name(view, 'from')} to {_name(view, 'to')}")
    print(f"State: {brief.one_line(view.get('state'))}")
    print(brief.one_line(view.get("protection")))
    if view.get("ends_at"):
        with contextlib.suppress(ValueError, TypeError, OverflowError, OSError):
            end = datetime.fromtimestamp(float(view["ends_at"])).astimezone()
            print(f"Ends: {end.strftime('%Y-%m-%d %H:%M')}")
    if view.get("apply_until") and not kept.get("applied"):
        until = brief.one_line(view["apply_until"], 40)
        print(f"Accepted on the website. To put it in your folder, until {until}: "
              f"botrbac handoff apply {args.id}")  # fmt: skip
    _why_it_waits(view)
    _waits(view)
    if view.get("paused"):
        print("Paused.")
    for note in talk.notes(api, view):
        print(f"Sent back:\n{brief.theirs(note)}")
    words = view.get("brief")
    if kept.get("sent"):
        with contextlib.suppress(BadBundle):
            sent = bundle.load(str(kept["sent"]), allowed=kept["allow_file"],
                               secret=kept["allow_secret"])  # fmt: skip
            words = sent.brief
        print(f"Check code: {bundle.check_code(str(kept['sent']))}")
    if kept.get("place"):
        print(f"Folder: {kept['place']}")
    print(f"\nThe brief:\n{brief.theirs(words)}" if words
          else "\nThe brief is sealed: accept shows it before it asks.")  # fmt: skip
    result = view.get("result")
    if isinstance(result, dict) and result.get("summary"):
        print(f"\nCame back:\n{brief.theirs(result['summary'])}")
    if kept.get("proof"):
        print(f"\n{report_text(Report.from_dict(kept['proof']))}")
    return 0


@_guarded
def cmd_end(args: argparse.Namespace) -> int:
    api, action = _api(args), args.handoff_cmd
    view = carry.view(api, args.id)
    mine = view.get("yours") == "sent"
    who = _name(view, "to" if mine else "from")
    print(brief.theirs(_title(view)))
    if not _ask(args, f"{'Stop' if action == 'stop' else 'Decline'} this handoff with {who}?"):
        print("Nothing changed.")
        return 1
    api.handoff(action, id=args.id)
    print("Stopped." if action == "stop" else "Declined.")
    place = carry.record(args.id).get("place")
    if place and Path(str(place)).is_dir():
        print(f"The folder stays: {place}\nTo delete it and what is in it: "
              f"git worktree remove --force {shlex.quote(str(place))}")  # fmt: skip
    return 0


@_guarded
def cmd_again(args: argparse.Namespace) -> int:
    from .. import main

    note = args.note
    if note is None:
        if not main._interactive():
            raise Stopped("Say what is missing: add --note TEXT")
        with contextlib.suppress(EOFError):
            note = input("What is missing? ")
    note = talk.checked(note or "", "the note")
    api = _api(args)
    view, kept = carry.view(api, args.id), carry.record(args.id)
    if kept.get("side") != "sent":
        raise Stopped("This computer did not send that handoff.")
    them = carry.other_end(api, kept, view)
    if type(view.get("turn")) is not int:
        raise Stopped("The website did not say which turn it is.")
    _in_words(them)
    if not _ask(args, f"Send it back to them with: {brief.one_line(note)!r}?"):
        print("Nothing changed.")
        return 1
    if not _waits(talk.send_back(api, args.id, view["turn"], note, them)):
        print("Sent back to them.")
    return 0


# ---- the conversation --------------------------------------------------------------------


@_guarded
def cmd_message(args: argparse.Namespace) -> int:
    """Asks nobody: an agent uses it. Whether it goes at once or waits for a person is decided
    on the website, as for an assistant's messages."""
    folder = launcher.outside()
    if folder is None:
        print(talk.say(_api(args), args.id, args.kind, args.text))
    else:
        done = launcher.ask(folder, do="message", id=args.id, kind=args.kind, text=args.text)
        print("\n".join(done["lines"]))
    return 0


@_guarded
def cmd_messages(args: argparse.Namespace) -> int:
    folder = launcher.outside()
    api = _api(args) if folder is None else None
    shown = 0
    print(talk.THEIR_WORDS)
    while True:
        if api is not None:
            lines, now = talk.conversation(api, args.id)
        else:
            assert folder is not None
            done = launcher.ask(folder, do="messages", id=args.id)
            lines, now = done["lines"], done["state"]
        for line in lines[shown:]:
            print(f"\n{line}", flush=True)
        if not lines and not args.follow:
            print("\nNothing was said yet.")
        shown = len(lines)
        if not args.follow or now == "closed":
            return 0
        try:
            time.sleep(FOLLOW)
        except KeyboardInterrupt:
            return 0


# ---- the command line --------------------------------------------------------------------


THE_ID = "the handoff's id (botrbac handoff list)"


def add_parser(sub: Any) -> None:
    p = sub.add_parser("handoff", help="hand unfinished work to another agent or person, and back")
    parts = p.add_subparsers(dest="handoff_cmd", required=True)

    def command(name: str, fn: Command, text: str, asks: bool = True) -> argparse.ArgumentParser:
        # No shortened options: the hook looks for them as they are written here.
        made: argparse.ArgumentParser = parts.add_parser(
            name, help=text, description=text[0].upper() + text[1:] + ".", allow_abbrev=False
        )
        made.set_defaults(fn=fn)
        if asks:
            made.add_argument("--yes", action="store_true", help="do not ask (not for agents)")
        return made

    def lets_through(made: argparse.ArgumentParser) -> None:
        made.add_argument("--allow-file", action="append", default=[], metavar="PATH",
                          help="let this exact file through though it runs by itself, or steers "
                          "agents or CI")  # fmt: skip
        made.add_argument("--allow-secret", action="append", default=[], metavar="PATH",
                          help="let this exact file through though it looks secret")  # fmt: skip

    c = command("create", _create, "show the unfinished work here, ask, and hand it over")
    c.add_argument("--to", metavar="WHO", help="an address, one of your assistants, or a computer")
    c.add_argument("--to-computer", metavar="ID", help="which computer of theirs to seal it to")
    c.add_argument("--note", help="a short note for them")
    c.add_argument("--title", help="default: the branch's name")
    c.add_argument("--file", action="append", default=[], metavar="PATH",
                   help="also send this file, which git does not know yet")  # fmt: skip
    c.add_argument("--test", metavar="COMMAND", help="how to test it. It is only passed on")
    c.add_argument("--exit", type=int, metavar="N", help="how --test ended here")
    c.add_argument("--base", metavar="COMMIT", help="start from this commit")
    c.add_argument("--until", type=until, metavar="WHEN", help="2h, 3d or a date")
    c.add_argument("--read-only", action="store_true", help="they may look, not change")
    c.add_argument("--include-prompts", action="store_true",
                   help="also send what you asked Claude Code in this folder")  # fmt: skip
    sealing = c.add_mutually_exclusive_group()
    sealing.add_argument("--sealed", action="store_true", help="stop when it cannot be sealed")
    sealing.add_argument("--not-sealed", action="store_true", help="the website can read it")
    c.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    lets_through(c)

    a = command("accept", cmd_accept, "put the work in a new folder; with -- claude, start there")
    a.add_argument("id", help=THE_ID)
    a.add_argument("--into", metavar="FOLDER", help="default: beside the project")
    a.add_argument("--no-sandbox", action="store_true", help="start the agent without the sandbox")
    lets_through(a)

    r = command("return", cmd_return, "send the finished work back")
    r.add_argument("id", nargs="?", help="default: the handoff of this folder")
    r.add_argument("--note", help="what was done, and what is left")
    r.add_argument("--changed", action="append", default=[], metavar="PATH",
                   help="a file you say you changed: they see whether that is so")  # fmt: skip
    r.add_argument("--leave-out", action="append", default=[], metavar="PATH",
                   help="keep the change to this file here")  # fmt: skip
    r.add_argument("--test", metavar="COMMAND", help="how you tested it. It is not run")
    r.add_argument("--exit", type=int, metavar="N", help="how --test ended")
    r.add_argument("--output", metavar="FILE", help="its output, from a file in this folder")
    lets_through(r)

    b = command("apply", cmd_apply, "show and check what came back, ask, and put it in your folder")
    b.add_argument("id", help=THE_ID)
    b.add_argument("--run-tests", action="store_true",
                   help="also run your own test command on what came back")  # fmt: skip
    lets_through(b)

    command("list", cmd_list, "your handoffs", asks=False)
    command("show", cmd_show, "one handoff and its brief", asks=False).add_argument(
        "id", help=THE_ID
    )
    command("stop", cmd_end, "end a handoff").add_argument("id", help=THE_ID)
    command("decline", cmd_end, "say no to one that was offered to you").add_argument(
        "id", help=THE_ID
    )
    g = command("again", cmd_again, "send it back to them for more work")
    g.add_argument("id", help=THE_ID)
    g.add_argument("--note", help="what is missing. Without it, you are asked")
    m = command("message", cmd_message, "say something to the other side", asks=False)
    m.add_argument("id", help=THE_ID)
    m.add_argument("text", help="what to say")
    m.add_argument("--kind", choices=talk.KINDS, default="message", help="default: message")
    n = command("messages", cmd_messages, "what the two sides said to each other", asks=False)
    n.add_argument("id", help=THE_ID)
    n.add_argument("--follow", action="store_true", help="stay, and show what is said next")
    keys.add_parser(parts)


def _create(args: argparse.Namespace) -> int:
    if args.auto:
        return cmd_auto(args)
    if not args.to:
        print("Say who: botrbac handoff create --to WHO", file=sys.stderr)
        return 1
    return cmd_create(args)
