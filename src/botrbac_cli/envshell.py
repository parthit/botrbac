"""What a command line would write to a `.env` file Gemini CLI loads (envfile.py).

The command is read in order, the way bash runs it, and nothing is run. The text of `echo`,
`printf`, a heredoc and a copied file is known and judged as the file it makes. What only
running the command can tell is refused where it reaches a `.env`, and nowhere else. Where
a part may or may not run (`||`, `if`, a `cd` that may fail), every outcome has to be fine.
"""

import glob
import itertools
import os
import re
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path
from typing import NamedTuple

from . import protect
from .envfile import (
    LIMIT,
    NAME,
    Files,
    Refused,
    is_name,
    place_of,
    protected_lines,
    protected_variable,
    read_text,
    real_path,
    refuse_if_set,
    unclear,
)  # fmt: skip

# More text than this is not looked through for one command.
_MOST_READ = 1_500_000

# What a command writes, as the texts it may be (a part of the line after `||` may not
# run), None when only running it can tell.
Texts = tuple[str, ...] | None
_MOST_TEXTS = 8
_ANY = protect._ANY
_OPERATORS = re.compile(r"&>>|<<<|<<-|&>|>>|>\||>&|<<|<&|<>|<\(|>\(|&&|\|\||\|&|;;|[;&|()<>]")
_WRITING = frozenset({">", ">>", ">|", "&>", "&>>", ">&", "<>"})
_BREAKS = frozenset({";", ";;", "&", "&&", "|", "||", "|&", "(", ")"})
_KEYWORDS = frozenset({"then", "else", "elif", "if", "while", "until", "do", "!", "{"})
_LOOPS = frozenset({"for", "while", "until", "select", "case"})
_CLOSERS = frozenset({"}", "done", "fi", "esac"})
_WRAPPERS = frozenset({"sudo", "doas", "command", "builtin", "nohup", "time", "env", "nice"})
# Programs that write a file named among their words, in a way that is not followed.
_WRITERS = frozenset(
    {"dd", "truncate", "sponge", "patch", "ed", "ex", "tee", "cp", "mv", "install", "ln",
     "link", "rsync", "scp", "ditto"}
)  # fmt: skip
_OUTPUT_OPTION = re.compile(r"(?:-[A-Za-z]*[oO]|--out(?:put)?(?:-file|-document)?)(?:=|\Z)")
# Options of the copying programs whose next word is a value, not a file.
_VALUES = {
    "install": frozenset({"-m", "-o", "-g", "-S", "--mode", "--owner", "--group", "--suffix"}),
    "cp": protect._CP_VALUES, "mv": protect._CP_VALUES, "ln": protect._CP_VALUES,
    "rsync": protect._RSYNC_VALUES,
    "scp": frozenset({"-P", "-i", "-F", "-l", "-o", "-c", "-S", "-J"}),
}  # fmt: skip
_ESCAPES = {"n": "\n", "t": "\t", "\\": "\\", "r": "\r"}


_SCRIPTS = protect._SHELLS | {"eval"}


class _Word(NamedTuple):
    text: str  # with _ANY for what only running the command can tell
    globs: bool  # holds a `*`, `?` or `[` the shell reads


class _Piece(NamedTuple):
    kind: str  # "text", "var" or "any"
    text: str
    live: bool  # outside quotes


class _Token(NamedTuple):
    operator: str
    pieces: tuple[_Piece, ...] = ()
    heredoc: str | None = None  # the text after `<<`, None when it has parts to fill in


def _tokens(command: str) -> tuple[list[_Token], list[str]]:
    """(the words and operators of a command, each heredoc with its text; the commands
    inside `$(…)` and backticks)."""
    tokens: list[_Token] = []
    inner: list[str] = []
    waiting: list[tuple[int, str, bool, bool]] = []  # heredocs whose text comes next
    pieces: list[_Piece] = []
    at, size, quote, started = 0, len(command), "", False
    sums = command.find("((")  # inside `((…))` a `#` starts no comment

    def flush() -> None:
        nonlocal started
        if started:
            tokens.append(_Token("", tuple(pieces)))
        pieces.clear()
        started = False

    while at < size:
        char = command[at]
        if quote != "'" and char == "\\":
            following = command[at + 1 : at + 2]
            keeps = quote == '"' and following not in ('"', "\\", "$", "`", "\n")
            if following != "\n":
                pieces.append(_Piece("text", ("\\" if keeps else "") + following, False))
                started = True
            at += 2
        elif quote != "'" and char in "$`":
            started = True
            if char == "$" and not quote and command[at + 1 : at + 2] == "'":
                end = at + 2
                while end < size and command[end] != "'":
                    end += 2 if command[end] == "\\" else 1
                pieces.append(_Piece("text", protect._ansi_text(command[at + 2 : end]), False))
                at = end + 1
                continue
            if char == "$" and not quote and command[at + 1 : at + 2] == '"':
                at += 1
                continue
            end, name = protect._runtime(command, at)
            if end == at:
                pieces.append(_Piece("text", char, False))
                at += 1
                continue
            written = command[at:end]
            pieces.append(_Piece("var" if name else "any", name or "", not quote))
            if written.startswith("`"):
                inner.append(written[1:-1])
            elif written.startswith("$("):
                inner.append(written[2:-1])
            at = end
        elif quote:
            end = at
            while end < size and command[end] != quote and command[end] not in "\\$`":
                end += 1
            if quote == "'":
                end = command.find("'", at)
                end = size if end < 0 else end
            pieces.append(_Piece("text", command[at:end], False))
            at = end
            if command[at : at + 1] == quote:
                quote = ""
                at += 1
        elif char in "'\"":
            quote, started = char, True
            at += 1
        elif char == "\n":
            flush()
            tokens.append(_Token(";"))
            at += 1
            for index, word, tabs, quoted in waiting:
                body, at = _heredoc(command, at, word, tabs)
                tokens[index] = _Token("<<", heredoc=_filled(body, quoted))
            waiting.clear()
        elif char in " \t\r":
            flush()
            at += 1
        elif char == "#" and not started and not 0 <= sums < at:
            end = command.find("\n", at)
            at = size if end < 0 else end
        elif match := _OPERATORS.match(command, at):
            operator = match[0]
            only_digit = started and len(pieces) == 1 and pieces[0].text.isdigit()
            if only_digit and pieces[0].live and operator[0] in "<>":
                pieces.clear()  # `2>`: which output, not a word
                started = False
            flush()
            at = match.end()
            if operator in ("<<", "<<-"):
                word, quoted, at = _delimiter(command, at)
                waiting.append((len(tokens), word, operator == "<<-", quoted))
            tokens.append(_Token(operator))
        else:
            end = at + 1
            while end < size and command[end] not in " \t\r\n\\$`'\"#;&|()<>":
                end += 1
            pieces.append(_Piece("text", command[at:end], True))
            started = True
            at = end
    flush()
    return tokens, inner


def _delimiter(command: str, at: int) -> tuple[str, bool, int]:
    """The word after `<<`: (the word, whether any of it is quoted, where it ends)."""
    while command[at : at + 1] in (" ", "\t"):
        at += 1
    out, quoted, quote = "", False, ""
    while at < len(command):
        char = command[at]
        if char == quote:
            quote = ""
        elif not quote and char in "'\"":
            quote, quoted = char, True
        elif not quote and char == "\\":
            quoted = True
            at += 1
            out += command[at : at + 1]
        elif char == "\n" or (not quote and char in " \t;&|()<>"):
            break
        else:
            out += char
        at += 1
    return out, quoted, at


def _heredoc(command: str, at: int, word: str, tabs: bool) -> tuple[str, int]:
    lines = []
    while at < len(command):
        end = command.find("\n", at)
        end = len(command) if end < 0 else end
        line = command[at:end]
        at = end + 1
        line = line.lstrip("\t") if tabs else line
        if line == word:
            break
        lines.append(line + "\n")
    return "".join(lines), min(at, len(command))


def _filled(body: str, quoted: bool) -> str | None:
    if quoted:
        return body
    bare = re.sub(r"\\([\\$`])", "", body)
    if "$" in bare or "`" in bare:
        return None
    return re.sub(r"\\([\\$`\n])", lambda m: "" if m[1] == "\n" else m[1], body)


def _compound(part: list[_Token]) -> bool:
    """Whether a part of a line belongs to a group or a loop, or starts one."""
    first = part[0].pieces if part else ()
    return len(first) != 1 or first[0].text in _KEYWORDS | _CLOSERS | _LOOPS | _SCRIPTS


class Command:
    """One command line, read in order: what each part would write to a `.env`."""

    def __init__(self, files: Files) -> None:
        self.files = files
        self.base = files.cwd
        self.bases = [files.cwd]  # every folder a part of the line may run in
        self.vars: dict[str, str | None] = {}
        self.disk: dict[Path, str] = {}  # each .env as it was
        self.held: dict[Path, Texts] = {}  # files this command wrote, and the .env ones
        self.folders: set[Path] = set()
        self.links: set[Path] = set()  # names this command makes for a .env
        self.cut: set[Path] = set()  # a .env this command left without a line end
        self.ran = False  # a program whose files are not followed has run
        self.repeats = False  # a loop: a part may run many times
        self.line = 0  # which pipeline of the command this is
        self.together = False  # parts of the command run side by side
        self.sources: dict[Path, int] = {}  # the pipeline that last read each file
        self.step = 0  # which simple command
        self.wrote: dict[Path, tuple[int, int]] = {}  # the last two, for each .env written
        self.odd = False  # `echo` may not be the shell's own any more
        self.looked = 0  # characters read to judge what it writes
        self.loose = False  # the command names a protected variable

    # -- words

    def word(self, token: _Token) -> list[_Word]:
        text, live, globs = "", "", False
        for piece in token.pieces:
            value: str | None = piece.text
            if piece.kind == "var":
                value = self.variable(piece.text)
            elif piece.kind == "any":
                value = None
            elif not piece.live:
                value = piece.text.replace(_ANY, "?")
            part = _ANY if value is None else value
            globs = globs or (piece.live and bool(re.search(r"[*?\[]", part)))
            text += part
            live += ("1" if piece.live and piece.kind == "text" else "0") * len(part)
        try:
            spelled = protect._braces(text, live) if "{" in text else [text]
        except (protect._TooManyNames, RecursionError):
            spelled = [_ANY]
        return [_Word(t, globs) for t in spelled]

    def variable(self, name: str) -> str | None:
        if name in self.vars:
            return self.vars[name]
        if name == "HOME":
            return str(Path.home())
        if name == "PWD":
            return str(self.base)
        return None if name in protect._SHELL_SET else os.environ.get(name)

    def assign(self, text: str) -> None:
        name, _, value = text.partition("=")
        name = name.rstrip("+")
        known = _ANY not in value and self.vars.get(name, value) == value and "+=" not in text
        self.vars[name] = value if known else None

    # -- files

    def env(self, word: _Word) -> Path | None:
        """The `.env` a word names, or could name."""
        text = word.text
        if not text or text.startswith("-"):
            return None
        path = place_of(text, self.base)
        if self.files.is_env(path) or real_path(path) in self.links:
            return path
        if _ANY not in text and not word.globs:
            return None
        last = path.name.replace(_ANY, "*")
        if re.sub(r"[*?\[\]]", "", last) and fnmatchcase(NAME, last):
            return path
        _, pattern = protect._candidates(text, self.base)
        hit = (p for p in self.files.loaded if pattern and protect._glob_matches(pattern, p))
        return next(hit, None)

    def before(self, path: Path) -> str:
        real = real_path(path)
        if real not in self.disk:
            self.disk[real] = read_text(real) or ""
        return self.disk[real]

    def text(self, path: Path) -> Texts:
        """What a file holds by now, None when that is not known (or it is not there)."""
        real = real_path(path)
        self.sources[real] = self.line
        if real in self.held:
            # What a .env held before counts too: the part that wrote it may not have run.
            was = (self.disk[real],) if real in self.disk else ()
            return _joined(was, self.held[real], False)
        if self.ran and real not in self.disk:
            return None
        now = read_text(real)
        return None if now is None else (now,)

    def write(self, word: _Word, texts: Texts, append: bool = False) -> None:
        """A write to a file, in each folder this part may run in."""
        if os.path.isabs(word.text):
            self._write(word, texts, append)
            return
        for _ in self.each_folder():
            self._write(word, texts, append)

    def each_folder(self) -> Iterator[None]:
        """Goes through the folders this part may run in, as self.base: a `cd` before it may
        not have worked."""
        now = self.base
        for base in dict.fromkeys([now, *self.bases[-_MOST_TEXTS:]]):
            self.base = base
            yield
        self.base = now

    def _write(self, word: _Word, texts: Texts, append: bool) -> None:
        env = self.env(word)
        path = env or place_of(word.text, self.base)
        real = real_path(path)
        if env is None:
            read_by = self.sources.get(real)
            if self.wrote and read_by is not None and (self.together or read_by == self.line):
                raise unclear(NAME, "two parts of the command use a file at the same time")
            old = self.held[real] if real in self.held else self._quiet(real)
            self.held[real] = _joined(old, texts, append)
            return
        if texts is None or any(_ANY in t for t in texts):
            raise unclear(path, "its text is only known when the command runs")
        if not self.files.is_env(path) and real not in self.links:
            raise unclear(path, "which file that is, is only known when the command runs")
        line, step = self.wrote.get(real, (0, self.step))
        if step != self.step and (self.together or line == self.line):
            raise unclear(path, "two parts of the command write to it at the same time")
        self.wrote[real] = (self.line, self.step)
        first = self.before(path)
        if self.repeats and append and any(not t.endswith("\n") for t in texts):
            raise unclear(path, "a loop adds to a line it left open")
        if append and real in self.cut:
            raise unclear(path, "the command adds to a line it left open")
        now = self.held.get(real, (first,)) if append else ("",)
        after = tuple(dict.fromkeys(n + t for n in now or () for t in texts))
        # Whether each part of the line runs is not known, so what is written has to be
        # fine after what was there first too, and in or out of quotes.
        self.looked += sum(map(len, after)) + (len(first) + 100) * len(texts)
        if self.looked > _MOST_READ:
            raise unclear(path, "the command writes to it too many times")
        for result in after:
            refuse_if_set(path, first, result)
        for text in texts:
            refuse_if_set(path, first, first + text if append else text)
            added = protected_lines(text) | (protected_lines(first + text) if append else set())
            added -= protected_lines(first)
            if added:
                refuse_if_set(path, "", "=".join(min(added)))
            if text and not text.endswith("\n"):
                self.cut.add(real)
        self.held[real] = after

    def _quiet(self, path: Path) -> Texts:
        """The text of a file that is no .env: one that cannot be read is only unknown."""
        try:
            return self.text(path)
        except Refused:
            return None

    # -- running

    def run(self, command: str, depth: int = 0) -> None:
        if depth > protect._MAX_DEPTH:
            raise unclear("a .env", "its commands are nested too deep to read")
        tokens, inner = _tokens(command)
        self.loose = self.loose or _names_protected(command)
        for script in inner:
            self.run(script, depth + 1)
        part: list[_Token] = []
        came_from: str = ""
        piped: Texts = None
        for token in [*tokens, _Token(";")]:
            if token.operator not in _BREAKS:
                part.append(token)
                continue
            if token.operator == "(" and part:
                self.odd = True  # `name() {`: a function may take a program's name
            if token.operator == "&" or (came_from in ("|", "|&") and _compound(part)):
                self.together = True
            if came_from not in ("|", "|&"):
                self.line += 1
            output = self.part(part, piped, came_from, depth) if part else None
            if token.operator in ("|", "|&") and (came_from == ")" or _compound(part)):
                self.together = True
            piped = output if token.operator in ("|", "|&") else None
            came_from = token.operator
            part = []

    def part(self, part: list[_Token], piped: Texts, came_from: str, depth: int) -> Texts:
        """One simple command: its files are checked, and what it prints comes back."""
        self.step += 1
        words: list[_Word] = []
        outputs: list[tuple[str, _Word]] = []
        given = piped
        strange = False
        at = 0
        while at < len(part):
            operator = part[at].operator
            following = part[at + 1] if at + 1 < len(part) else _Token("")
            if not operator:
                words += self.word(part[at])
            elif operator == "<<":
                given = None if part[at].heredoc is None else (part[at].heredoc or "",)
            elif operator in _WRITING or operator in ("<", "<<<"):
                names = self.word(following) if following.pieces else [_Word("", False)]
                if operator in _WRITING:
                    outputs += [(operator, n) for n in names]
                elif operator == "<":
                    empty = names[0].text == "/dev/null"
                    given = ("",) if empty else self._source(names[0])
                else:
                    given = (names[0].text + "\n",)
                at += 1
            else:
                strange = strange or operator != "<&"
            at += 1
        if strange:
            for word in words:
                if (env := self.env(word)) is not None:
                    raise unclear(env, "the command is too unusual to follow")
        printed = self.program(words, given, came_from, depth)
        for operator, word in outputs:
            self.write(word, printed, operator in (">>", "&>>"))
        if words and words[0].text == "exec" and outputs:
            self.odd = True  # from here on what is printed goes into the file
            for _, word in outputs:
                if (env := self.env(word)) is not None:
                    raise unclear(env, "all that follows would be written to it")
        return () if outputs and printed is not None else printed

    def program(self, words: list[_Word], given: Texts, came_from: str, depth: int) -> Texts:
        """What a program prints. What it writes to files goes through write()."""
        words = list(words)
        while words and words[0].text in _KEYWORDS:
            self.repeats = self.repeats or words[0].text in _LOOPS
            words.pop(0)
        if words and words[0].text in ("for", "select", "read", "case"):
            self.repeats = self.repeats or words[0].text in _LOOPS
            for word in words[1:]:
                self.vars[word.text] = None
                if word.text == "in":
                    break
            return None
        while words and protect._ASSIGNMENT.match(words[0].text):
            self.assign(words.pop(0).text)
        if not words:
            # `> FILE` alone empties it, but after `)` it takes all the group printed.
            return None if came_from == ")" else ("",)
        if words[0].text in _WRAPPERS and len(words) > 1 and words[1].text[:1] != "-":
            return self.program(words[1:], given, came_from, depth)
        name = os.path.basename(words[0].text)
        rest = words[1:]
        plain = [w for w in rest if not w.text.startswith("-") or w.text == "-"]
        flags = [w.text for w in rest if w.text.startswith("-") and w.text != "-"]
        if name in ("cd", "pushd"):
            if plain and plain[0].text == "-":
                self.base = self.bases[-2] if len(self.bases) > 1 else self.base
            else:
                self.base = real_path(place_of(plain[0].text, self.base)) if plain else Path.home()
            if self.bases[-1] != self.base:
                self.bases.append(self.base)
            return ("",)
        if name in ("export", "declare", "typeset", "local", "readonly"):
            for word in plain:
                if "=" in word.text:
                    self.assign(word.text)
            return ("",) if not flags else None
        if name in ("alias", "enable", "shopt", "source", ".", "function"):
            self.odd = True
            return None
        if name in ("echo", "printf"):
            return self._prints(name, rest)
        if name in (":", "true", "false", "exit"):
            return ("",)
        if name == "mkdir":
            self.folders |= {real_path(place_of(w.text, self.base)) for w in plain}
            return None
        if name in _CLOSERS:
            return None
        if name == "cat" and not flags:
            read: Texts = ("",)
            for word in plain or [_Word("-", False)]:
                more = given if word.text == "-" else self._source(word)
                read = _joined(read, more, True) if read is not None and more is not None else None
            return read
        if name == "tee" and all(f in ("-a", "--append") for f in flags):
            for word in plain:
                self.write(word, given, bool(flags))
            return given
        if name in ("rm", "unlink", "touch", "chmod", "chown", "chgrp"):
            for word in self._each(plain) if name in ("rm", "unlink") else []:
                if word.globs:
                    continue
                if self.env(word) is not None:
                    self.write(word, ("",))
                else:
                    self.held[real_path(place_of(word.text, self.base))] = None
            return ("",)
        if name in ("cp", "mv", "install", "ln", "link", "rsync", "scp"):
            for _ in self.each_folder():
                self._copies(name, words)
            return ("",)
        if name in protect._SHELLS or name == "eval":
            self._script(name, rest, given, depth)
            return None
        if name == "sed" and (edited := self._sed(rest)) is not None:
            return edited
        self._unfollowed(name, words)
        acts = any(f.startswith(protect._FIND_ACTIONS) for f in flags)
        if acts or name not in protect._LOOK_COMMANDS:
            self.ran = True
            self.held = {p: t for p, t in self.held.items() if p in self.disk}
        return None

    def _prints(self, name: str, rest: list[_Word]) -> Texts:
        if self.odd:
            return None
        if any(w.globs and _matches(w.text, self.base) for w in rest):
            return None  # the names of files that are there
        args = [w.text for w in rest]
        if name == "printf":
            text = _printf(args)
            return None if text is None else (text,)
        newline, escapes = "\n", False
        while args and re.fullmatch(r"-[neE]+", args[0]):
            option = args.pop(0)
            newline = "" if "n" in option else newline
            escapes = "E" not in option and (escapes or "e" in option)
        said: str | None = " ".join(args)
        if escapes:
            said = _unescape(said or "")
        return None if said is None else (said + newline,)

    def _source(self, word: _Word) -> Texts:
        """What a file a command reads may hold, in each folder this part may run in."""
        if _ANY in word.text or word.globs:
            return None
        found: Texts = None
        for _ in self.each_folder():
            texts = self._quiet(place_of(word.text, self.base))
            found = _joined(found, texts, False) if texts is not None else found
        return found

    def _sed(self, rest: list[_Word]) -> Texts:
        """`sed 's/^A=.*/A=1/'` and `sed '/^A=/d'`, with `-i` or without. None for all else
        sed can do."""
        in_place, edits, files = False, [], []
        words = list(rest)
        while words:
            text = words.pop(0).text
            if re.fullmatch(r"-(?:i(?:[.~][\w.~-]*)?|Ei|ri)", text):
                in_place = True
                if words and not words[0].text:
                    words.pop(0)  # `-i ''`, as macOS has it
            elif text == "-e" and words:
                edits.append(_sed_edit(words.pop(0).text))
            elif text in ("-E", "-r"):
                continue
            elif text.startswith("-"):
                return None
            elif not edits:
                edits.append(_sed_edit(text))
            else:
                files.append(_Word(text, False))
        if not files or not edits or None in edits:
            return None
        out: Texts = ("",)
        for file in files:
            texts = self._source(file)
            made = [_edited(t, [e for e in edits if e]) for t in texts or ()]
            if texts is None or None in made:
                return None
            done = tuple(dict.fromkeys(m for m in made if m is not None))
            if in_place:
                self.write(file, done)
            elif out is not None:
                out = _joined(out, done, True)
        return ("",) if in_place else out

    def _copies(self, name: str, words: list[_Word]) -> None:
        """`cp`, `mv`, `ln` and the like: what each source holds lands under the last word."""
        args = [w.text for w in words]
        values = _VALUES.get(name, frozenset())
        plain = [
            w
            for w, before in zip(words[1:], args, strict=False)
            if before not in values and (not w.text.startswith("-") or w.text == "-")
        ]
        index, inline = protect._target_dir(args) if name != "rsync" else (None, [])
        folder = inline[-1] if inline else args[index] if index and index < len(args) else None
        sources = [w for w in plain if w.text != folder]
        if folder is None:
            if len(sources) < 2:
                if name != "ln" or not sources:
                    return
                sources.append(_Word(".", False))
            target = sources.pop()
        else:
            target = _Word(folder, False)
        links = protect._links(name, args)
        place = place_of(target.text, self.base)
        real = real_path(place)
        into = (
            folder is not None
            or len(sources) > 1
            or target.text.endswith("/")
            or real in self.folders
            or real.is_dir()
        )
        if into and not real.is_dir() and real not in self.folders and self.env(target):
            into = False  # the last word is the file, however the others were read
        symbolic = (
            links and name != "link" and protect._flag(args, "s", "--symbolic-link", "--symbolic")
        )
        for source in self._each(sources):
            landing = place / os.path.basename(source.text.rstrip("/")) if into else place
            # A symbolic link's words are read from the folder the link is in.
            origin = place_of(source.text, landing.parent if symbolic else self.base)
            if name in ("rsync", "scp") and protect._remote(source.text):
                if self.env(_Word(str(landing), False)) is not None:
                    raise unclear(landing, "it comes from another computer")
                continue
            if real_path(origin).is_dir():
                self._folder(origin, landing, place, source.text)
                continue
            if symbolic:
                source = _Word(str(origin), source.globs)
            texts = self._source(source)
            exact = _ANY not in source.text and not source.globs
            if texts is None and symbolic and exact and self.env(source) is not None:
                texts = ("",)  # leads to a .env that is not there yet: checked when it is made
            if links and self.env(source) is not None:
                self.links |= {real_path(landing.parent) / landing.name, real_path(landing)}
            if links and self.env(_Word(str(landing), False)) is not None:
                self.links.add(real_path(origin))
            written = _Word(str(landing), target.globs)
            if texts is None and self.env(written) is not None:
                why = "what is copied there cannot be read yet, or an earlier command may change it"
                raise unclear(landing, why, "Run that part on its own, or ask the person")
            self.write(written, texts)
            if name == "mv" and not source.globs and self.env(source) is not None:
                self.write(source, ("",))

    def _each(self, words: list[_Word]) -> list[_Word]:
        """The words, with the files that are there now for each glob."""
        out = []
        for word in words:
            out.append(word)
            if word.globs:
                out += [_Word(p, False) for p in _matches(word.text, self.base, 200)]
        return out

    def _folder(self, origin: Path, landing: Path, place: Path, text: str) -> None:
        """A folder that is copied, with every `.env` under it."""
        spills = text.endswith(("/", "/.")) or text == "."
        for name in protect._names(real_path(origin)) or []:
            if is_name(os.path.basename(name)):
                for target in {landing / name, place / name} if spills else {landing / name}:
                    texts = self.text(origin / name)
                    if texts is None and (real_path(origin) / name).is_dir():
                        continue
                    self.write(_Word(str(target), False), texts)

    def _script(self, name: str, rest: list[_Word], given: Texts, depth: int) -> None:
        texts = [w.text for w in rest]
        if name == "eval":
            script: str | None = " ".join(texts)
        else:
            at = next((i for i, t in enumerate(texts) if re.fullmatch(r"-[a-z]*c", t)), None)
            if at is not None:
                script = texts[at + 1] if at + 1 < len(texts) else ""
            else:
                script = given[0] if given and len(given) == 1 and not texts else None
        if script:
            base = self.base
            self.run(script.replace(_ANY, "$_"), depth + 1)
            self.base = self.base if name == "eval" else base
            self.bases.append(self.base)
        if name != "eval" and script is None:
            self.ran = True

    def _unfollowed(self, name: str, words: list[_Word]) -> None:
        """A program whose writes are not followed: refused when its words say it writes a
        `.env`, or when it names one and a protected variable together."""
        args = [w.text for w in words]
        edits = name in ("sed", "perl", "awk", "gawk") and any(
            re.match(r"-[a-zA-Z]*i|--in-place", a) for a in args[1:]
        )
        looks = name in protect._LOOK_COMMANDS
        writes = edits
        for index, word in enumerate(words):
            # `-o FILE`, `--output=FILE`, `-oFILE`; `of=FILE` after a program that writes.
            output = not looks and index > 0 and bool(_OUTPUT_OPTION.match(args[index - 1]))
            _, eq, value = word.text.partition("=")
            if eq and self.env(_Word(value, word.globs)) is not None:
                output = output or bool(_OUTPUT_OPTION.match(word.text))
                word = _Word(value, word.globs)
            elif not looks:
                for attached in protect._attached(word.text):
                    if self.env(_Word(attached, False)) is not None:
                        output, word = True, _Word(attached, False)
            if os.path.basename(word.text) in _WRITERS:
                writes = True
            elif (writes or output) and (env := self.env(word)) is not None:
                raise unclear(env, f"botrbac does not follow what {name[:40]} writes")
        for copy in protect._copy(name, args, self.base, True):
            for source in copy.sources if copy.archive else []:
                found = protect._resolved(source, copy.base) if source else None
                names = protect._archive_names(found, copy.strip) if found else None
                for inside in names or []:
                    if is_name(os.path.basename(inside)):
                        raise unclear(copy.dest / inside, "it comes out of an archive")
        for text, _, _ in protect._archive_words(protect._copy(name, args, self.base, True)):
            if is_name(os.path.basename(text)):
                raise unclear(text, "a link in an archive leads to it")
        for text in protect._decompressed(name, args):
            if (env := self.env(_Word(text, False))) is not None:
                raise unclear(env, "it comes out of an archive")
        names_it = any(re.search(r"\.env(?![\w.-])", a, re.IGNORECASE) for a in args)
        if self.loose and names_it and not looks:
            raise unclear(NAME, f"botrbac does not follow what {name[:40]} does with it")


def _joined(old: Texts, new: Texts, append: bool) -> Texts:
    """The texts a file may hold after a write that may not have run."""
    if new is None:
        return None
    if append:
        if old is None:
            return None
        out = tuple(dict.fromkeys([o + n for o in old for n in new]))
        out = tuple(dict.fromkeys([*out, *old])) if len(old) and old != ("",) else out
    else:
        out = tuple(dict.fromkeys([*new, *(old or ())]))
    too_long = sum(map(len, out)) > 4 * LIMIT
    return None if len(out) > _MOST_TEXTS or too_long else out


def _matches(text: str, base: Path, most: int = 1) -> list[str]:
    try:
        found = glob.iglob(str(place_of(text.replace(_ANY, "*"), base)))
        return [str(p) for p in itertools.islice(found, most)]
    except (OSError, ValueError, re.error):
        return []


def _unescape(text: str) -> str | None:
    """What `echo -e` and printf make of `\\n` and `\\t`, None for a rarer escape."""
    known = True

    def one(match: re.Match[str]) -> str:
        nonlocal known
        known = known and match[1] in _ESCAPES
        return _ESCAPES.get(match[1], "")

    out = re.sub(r"\\(.|\Z)", one, text, flags=re.DOTALL)
    return out if known else None


def _printf(args: list[str]) -> str | None:
    if not args or args[0].startswith("-"):
        return None
    form = _unescape(args[0].replace('\\"', '"'))
    if form is None or re.search(r"%(?![s%])", form) or "%%" in form or len(args) > 1000:
        return None
    fields = form.count("%s")
    values = args[1:]
    if not fields:
        return form
    out = ""
    parts = form.split("%s")
    for start in range(0, max(len(values), 1), fields):
        some = values[start : start + fields]
        some += [""] * (fields - len(some))
        out += "".join(a + b for a, b in zip(parts, [*some, ""], strict=True))
        if len(out) > LIMIT:
            return None
    return out


class _Edit(NamedTuple):
    find: re.Pattern[str]
    text: str | None  # what takes its place, None to take the line out
    every: bool


# A pattern that means the same to sed and here: plain characters, `.`, `.*`, `^` and `$`.
_SED_PATTERN = re.compile(r"\^?(?:[\w=/:@,\"' -]|\.\*(?!.*\.\*)|\.(?!\*))+\$?", re.ASCII)
_LONG_LINE = 2_000


def _sed_edit(script: str) -> _Edit | None:
    """One `s` or `d` command of sed's, None when it is another or uses more than
    _SED_PATTERN."""
    if match := re.fullmatch(r"/([^/\\\n]+)/d", script):
        find, text, flags = match[1], None, ""
    elif match := re.fullmatch(r"s([/|#,@])(.*)", script):
        mark = match[1]
        parts = re.sub(r"\\" + re.escape(mark), "\0", match[2]).split(mark)
        if len(parts) != 3 or parts[2] not in ("", "g") or re.search(r"[&\\]", parts[1]):
            return None
        find, text, flags = (p.replace("\0", mark) for p in parts)
    else:
        return None
    if not _SED_PATTERN.fullmatch(find) or (text is not None and _ANY in text):
        return None
    pattern = find[:-1] + r"\Z" if find.endswith("$") else find
    if flags and re.search(pattern, ""):
        return None  # how often nothing is found differs
    return _Edit(re.compile(pattern), text, bool(flags))


def _edited(text: str, edits: list[_Edit]) -> str | None:
    if "\ufffd" in text or any(len(line) > _LONG_LINE for line in text.split("\n")):
        return None
    out = []
    ends = text.endswith("\n")
    kept: str | None = None
    for line in (text[:-1] if ends else text).split("\n") if text else []:
        kept = line
        for edit in edits:
            if kept is None:
                break
            if edit.text is None:
                kept = None if edit.find.search(kept) else kept
            else:
                put = edit.text
                kept = edit.find.sub(lambda _, put=put: put, kept, count=0 if edit.every else 1)
        if kept is not None:
            out.append(kept)
    # Only the last line can be without an end, and only while it is still the last.
    open_end = not ends and kept is not None
    return "\n".join(out) + ("" if open_end or not out else "\n")


_ASSIGNED = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*(?=[\s'\"]*[=:])")


def _names_protected(command: str) -> bool:
    return any(protected_variable(m[0]) for m in _ASSIGNED.finditer(command))
