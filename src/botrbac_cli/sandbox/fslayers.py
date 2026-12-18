"""Layers of file rules for the sandbox VM (prototype): org rules that local ones cannot widen.

`botrbac vm run` can take up to three kinds of rules, each a layer of `fs/` rules:

- **org**: `--org-rules FILE`, else `<botrbac home>/vm-rules/org.txt` when it exists;
- **role**: the `fs/` rules of the signed role in force (the computer's role, each
  `botrbac run --role` this runs inside, and `vm run --role NAME`), one layer per role;
- **local**: `--rules FILE`, the person's own file.

How they combine, as Docker's sandbox policies do:

- An `fs/deny` in any layer hides the path, whatever any other layer allows.
- Otherwise the agent gets the *least* any layer gives: a path is writable only when every
  layer lets it be written, readable only when every layer lets it be read. So a layer is an
  allowlist ceiling: what the org file does not allow is hidden, however wide the local rules.
  An org that only wants to forbid a few paths writes `fs/write:**` and its `fs/deny` rules.
- A layer that is absent restricts nothing: no org file, or a role with no `fs/` rules in it
  (most roles today only list tools), leaves the other layers to decide. A layer that is
  present but cannot be read or parsed hides everything (fails closed), like a single file.
- A folder is listed only when every layer would list it, so a listing never shows more than
  any one layer would.
- An `fs/mark` in any layer marks the path (`marks.py`): a mark only ever narrows the network.

Every layer is read again when its file changes, so each can narrow a running agent.

Pure Python, like `fsrules`: `policyfs` calls `LayeredRules` exactly as it calls `FileRules`.
"""

import contextlib
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .fsrules import _LOOKS_LIKE_RULE, Access, FileRules, Rule, RuleError, split

ORDER = ("org", "role", "local")
# The generated role file: one `[role] NAME` header per role, then that role's fs/ rules.
ROLE_HEADER = "[role] "
ROLE_FILE_NOTE = (
    "# botrbac vm: the fs/ rules of the signed role in force, rewritten while the sandbox runs.\n"
    "# Do not edit: botrbac writes it again from the role every few seconds.\n"
)


class LayerError(RuntimeError):
    """A layer that was asked for but cannot be used (no login, a role that does not check out)."""


@dataclass(frozen=True)
class LayeredRules(FileRules):
    """Several `FileRules`, outermost (org) first, combined as the module docstring says.

    It answers the same questions as `FileRules`. `rules` stays empty on purpose: code that
    reads the rules list itself instead of asking these methods sees no rules, so it hides
    more, never less.
    """

    layers: tuple[tuple[str, FileRules], ...] = ()

    def denied(self, path: str | tuple[str, ...]) -> Rule | None:
        found = self.denied_by(path)
        return found[1] if found else None

    def denied_by(self, path: str | tuple[str, ...]) -> tuple[str, Rule] | None:
        parts = split(path) if isinstance(path, str) else path
        for name, rules in self.layers:
            rule = rules.denied(parts)
            if rule:
                return name, rule
        return None

    @property
    def has_marks(self) -> bool:
        return any(rules.has_marks for _name, rules in self.layers)

    def marked(self, path: str | tuple[str, ...]) -> Rule | None:
        """A mark in any layer marks the path: marks only ever narrow."""
        parts = split(path) if isinstance(path, str) else path
        for _name, rules in self.layers:
            rule = rules.marked(parts)
            if rule:
                return rule
        return None

    def access(self, path: str | tuple[str, ...]) -> Access:
        if not self.layers:
            return Access.NONE
        parts = split(path) if isinstance(path, str) else path
        return min(rules.access(parts) for _name, rules in self.layers)

    def visible(self, path: str | tuple[str, ...]) -> bool:
        parts = split(path) if isinstance(path, str) else path
        if not parts:
            return True
        if not self.layers or self.denied(parts):
            return False
        return all(rules.visible(parts) for _name, rules in self.layers)

    def leads_somewhere(self, parts: tuple[str, ...]) -> bool:
        return bool(self.layers) and all(rules.visible(parts) for _name, rules in self.layers)

    def explain(self, path: str) -> str:
        """What the agent may do with `path`, and which layer and rule decide it."""
        parts = split(path)
        if not self.layers:
            return "hidden: no rules"
        found = self.denied_by(parts)
        if found:
            name, rule = found
            # A built-in rule (it has a note) is in every layer, unless a layer lifted it.
            if rule.note:
                return f"hidden by {rule.text}"
            return f"hidden by {rule.text} ({name} rules)"
        levels = [(name, rules, rules.access(parts)) for name, rules in self.layers]
        least = min(level for _n, _r, level in levels)
        name, rules, _level = next(item for item in levels if item[2] == least)
        if least is Access.NONE:
            if not parts:
                return "the shared folder"
            if self.visible(parts):
                return "listed (a folder on the way to allowed paths), not readable itself"
            blocker = next((n for n, r, _l in levels if not r.visible(parts)), name)
            return f"hidden: no fs/read or fs/write rule in the {blocker} rules matches"
        said = f"{rules.explain(path)} ({name} rules)"
        wider = [f"{n} allows write" for n, _r, level in levels if level > least]
        return f"{said}; {', '.join(wider)}" if wider else said

    def count(self) -> str:
        return ", ".join(f"{len(rules.rules)} {name}" for name, rules in self.layers)


def combine(layers: Iterable[tuple[str, FileRules]]) -> LayeredRules:
    return LayeredRules(layers=tuple(layers))


# -- reading the layers from files, again when they change --------------------------------


def _plain(name: str) -> Callable[[str], list[tuple[str, FileRules]]]:
    def parse(text: str) -> list[tuple[str, FileRules]]:
        return [(name, FileRules.from_text(text))]

    return parse


def parse_role_file(text: str) -> list[tuple[str, FileRules]]:
    """The generated role file: `[role] NAME` headers, each followed by that role's rules.

    A role with no rules under its header restricts nothing; any other line outside a
    section, or a line that is not a file rule, makes the whole file unusable (fail closed).
    """
    out: list[tuple[str, list[str]]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(ROLE_HEADER):
            out.append((line[len(ROLE_HEADER) :].strip() or "?", []))
            continue
        if not out:
            raise RuleError(f"{line!r} comes before any {ROLE_HEADER.strip()} header")
        out[-1][1].append(line)
    return [
        (f"role {name!r}", FileRules.from_text("\n".join(lines))) for name, lines in out if lines
    ]


class LayerSource:
    """One file that holds one layer (or, for the role file, one per role), read again at
    most once a second when it changes. Unreadable or unparsable: one empty layer, which
    hides everything."""

    def __init__(
        self,
        path: str | Path,
        name: str,
        parse: Callable[[str], list[tuple[str, FileRules]]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path)
        self.name = name
        self._parse = parse or _plain(name)
        self._clock = clock
        self._checked = float("-inf")
        self._stamp: tuple[int, int, int] | None = None
        self.layers: list[tuple[str, FileRules]] = [(name, FileRules())]
        self.error: str | None = None
        self.version = 0

    def current(self) -> list[tuple[str, FileRules]]:
        now = self._clock()
        if now - self._checked >= 1.0:
            self._checked = now
            self._reload()
        return self.layers

    def _reload(self) -> None:
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            if stamp == self._stamp:
                return
            layers = self._parse(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, RuleError) as exc:
            if self.error is None or self._stamp is not None:
                import sys

                print(
                    f"botrbac fs: {self.name} rules unusable, hiding everything: {exc}",
                    file=sys.stderr,
                )
            self.layers, self._stamp, self.error = [(self.name, FileRules())], None, str(exc)
            self.version += 1
            return
        self.layers, self._stamp, self.error = layers, stamp, None
        self.version += 1


class LayeredRulesFile:
    """The layers from several files, combined; `current` is what `PolicyOps` calls."""

    def __init__(self, sources: Sequence[LayerSource]) -> None:
        self.sources = list(sources)
        self._lock = threading.Lock()
        self._key: tuple[int, ...] | None = None
        self._rules = LayeredRules()

    def current(self) -> FileRules:
        with self._lock:
            layers = [layer for source in self.sources for layer in source.current()]
            key = tuple(source.version for source in self.sources)
            if key != self._key:
                self._key = key
                self._rules = combine(layers)
            return self._rules

    @property
    def version(self) -> int:
        return sum(source.version for source in self.sources)

    @property
    def error(self) -> str | None:
        return next((s.error for s in self.sources if s.error), None)


def sources(
    local: str | Path, org: str | Path | None = None, role: str | Path | None = None
) -> LayeredRulesFile:
    """The files `botrbac vm fs` reads, outermost first."""
    out = []
    if org:
        out.append(LayerSource(org, "org"))
    if role:
        out.append(LayerSource(role, "role", parse_role_file))
    out.append(LayerSource(local, "local"))
    return LayeredRulesFile(out)


# -- the role layer, from the signed policy Terminal already checks ------------------------


def file_rules_of(patterns: Iterable[Any]) -> list[str]:
    """A role's file rules: the patterns that look like `fs/<kind>:<glob>`.

    A role also lists tools, and a tool on an MCP server called `fs` is `fs/read_file`, so
    only a pattern with a `:` counts. One that looks like a file rule but is not a valid
    one (`FS/deny:x`) is kept, so it fails parsing and hides everything instead of being
    dropped.
    """
    out = []
    for item in patterns:
        if not isinstance(item, str):
            continue
        line = item.strip()
        if ":" in line and _LOOKS_LIKE_RULE.match(line):
            out.append(line)
    return out


def role_layers(role_name: str | None = None) -> list[tuple[str, list[str]]]:
    """(role name, its fs/ rules) for every role in force, outermost first: the computer's
    role, each `botrbac run --role` session this runs inside, then `role_name`.

    Reads only the cached policy `policy.Enforcer` already checks (signature, terminal,
    newest issue time, offline grace). Raises `LayerError` when that policy cannot be used,
    since then nobody can tell whether the role would hide more.
    """
    from .. import policy, session

    enforcer = policy.Enforcer()
    layers, _name, why = enforcer.layers()
    if why:
        raise LayerError(why)
    out = [(name, file_rules_of(patterns)) for name, patterns in layers]
    if role_name:
        verified, why = enforcer._state()
        if verified is None:
            raise LayerError(why)
        try:
            role = session.find_role(verified, role_name)
        except session.SessionError as exc:
            raise LayerError(str(exc)) from None
        if role is None:
            names = ", ".join(str(r.get("name")) for r in verified.get("roles") or [])
            raise LayerError(f"No role called {role_name!r}. Your roles: {names}")
        out.append((str(role.get("name")), file_rules_of(role.get("patterns") or [])))
    return out


def role_file_text(role_name: str | None = None) -> str:
    """The role file's contents now. A policy that cannot be used gives a file that hides
    everything (an `!unusable` line is not a rule), so a running sandbox fails closed."""
    try:
        layers = role_layers(role_name)
    except LayerError as exc:
        return f"{ROLE_FILE_NOTE}!unusable: {exc}\n"
    body = "".join(
        f"{ROLE_HEADER}{name}\n" + "".join(f"{line}\n" for line in lines) for name, lines in layers
    )
    return ROLE_FILE_NOTE + body


class RoleFileWriter:
    """Keeps the role file in step with the cached role while the sandbox runs, so a role
    narrowed on the website (and fetched by `botrbac sync` or the gateway) narrows the agent."""

    def __init__(self, path: Path, role_name: str | None, interval: float = 5.0) -> None:
        self.path = path
        self.role_name = role_name
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def write_once(self) -> bool:
        """Write the file if it changed; True when it did."""
        text = role_file_text(self.role_name)
        try:
            if self.path.read_text(encoding="utf-8") == text:
                return False
        except OSError:
            pass
        tmp = self.path.with_name(f".{self.path.name}.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(self.path)  # the folder is shared, not the file, so a rename shows
        return True

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.wait(self.interval):
                with contextlib.suppress(OSError):
                    self.write_once()

        self._thread = threading.Thread(target=loop, name="botrbac-role-rules", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
