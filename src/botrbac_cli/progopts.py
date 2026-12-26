"""Options that make a common program run another one: `tar --to-command`, `rsync -e`,
`find -exec`, `sed e`, `rg --pre`, `gh alias set`, `ssh -o ProxyCommand`.

Under a role that lists programs, an option here is either read (`rsync -e ssh` needs
cmd/ssh, `find -exec rm` needs cmd/rm) or refused. A program that is not in this file is
checked by its name only. The ones that run anything by design (`make`, `python3`) are in
runs.py: no option check could hold them, so the person is told instead.
"""

import re
from collections.abc import Callable
from typing import NamedTuple

from .shelltypes import CommandError, Token, Values, option

# Reads a command line (or one command's words) and returns its programs: shellcmd's.
Read = Callable[[str], list[str]]


class _Spec(NamedTuple):
    # Options refused outright, and options whose value is a command to read.
    refused: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    # Short options that take a value, which ends a run of short flags.
    values: str = ""


_SPECS: dict[str, _Spec] = {
    "sort": _Spec(commands=("--compress-program",), values="kotST"),
    "split": _Spec(refused=("--filter",), values="abClnt"),
    "rg": _Spec(commands=("--pre", "--hostname-bin"), values="ABCEMTdefgjmrt"),
    "ag": _Spec(commands=("--pager",)),
    "ack": _Spec(commands=("--pager",), refused=("--ackrc",)),
    "bat": _Spec(commands=("--pager",), values="lHrm"),
    "batcat": _Spec(commands=("--pager",), values="lHrm"),
    "man": _Spec(commands=("-P", "--pager", "-H", "--html"), refused=("-C", "--config-file"),
                 values="LmMSserEp"),
    "less": _Spec(refused=("-k", "--lesskey-file", "--lesskey-src", "--lesskey-content"),
                  values="bhjoOpPtTxyzDk"),
    "curl": _Spec(refused=("-K", "--config"), values="AbcCdDeEFHKmoPQrtTuUwxXYyz"),
    "wget": _Spec(refused=("--use-askpass", "--config"), values="aoeBtOTwQPUlADIXi"),
    "zip": _Spec(refused=("--unzip-command",), values="bntsxiO"),
    "tcpdump": _Spec(refused=("-z", "--postrotate-command"), values="BcCDEFGijmMrsTVwWyz"),
    "tar": _Spec(
        refused=("--to-command", "--checkpoint-action", "-F", "--info-script",
                 "--new-volume-script", "--rmt-command", "--rsh-command"),
        commands=("-I", "--use-compress-program"),
        values="fCbTXKNgVLHIF",
    ),
    "rsync": _Spec(refused=("--daemon", "--config"), commands=("-e", "--rsh"),
                   values="eBfMT"),
    "scp": _Spec(refused=("-F", "-D"), commands=("-S",), values="cDFiJloPSX"),
}  # fmt: skip
_SPECS.update({"gtar": _SPECS["tar"], "bsdtar": _SPECS["tar"], "zless": _SPECS["less"]})
# `scp -o KEY=…`: settings of ssh's that run a program here, or read another config.
_SSH_SETTINGS = frozenset(
    {"proxycommand", "localcommand", "permitlocalcommand", "knownhostscommand", "include",
     "pkcs11provider", "securitykeyprovider", "xauthlocation", "match"}
)  # fmt: skip
# The `.wgetrc` lines `wget -e` may set.
_WGET_LINES = re.compile(r"\s*(?:robots|https?_proxy|timestamping|user_agent|recursive)\s*=.*")

CHECKED = frozenset({*_SPECS, "find", "gfind", "fd", "fdfind", "sed", "gsed", "gh"})


def _refuse(program: str, what: str) -> CommandError:
    return CommandError(
        f"botrbac does not run {program} with {what}: it makes {program} run a program the role "
        "does not allow"
    )


def _opaque(program: str) -> CommandError:
    return CommandError(
        f"botrbac does not run {program} with a variable, glob or brace that could turn into an "
        f"option, since {program} has options that run a program. Write the word out, or start a "
        "path with ./ (./*.py)"
    )


def _filled_in(program: str, words: list[Token], marker: str) -> None:
    """`xargs -I {}`: the text it fills in may only be (part of) an ordinary word, one
    that does not start with it (`./{}`) or that comes after `--`."""
    ended = False
    for token in words:
        ended = ended or token.text == "--"
        if marker not in token.text or (ended and program not in ("sed", "gsed")):
            continue
        script = program in ("sed", "gsed") and not token.text.startswith("./")
        if script or token.text.startswith(("-", marker)):
            raise CommandError(
                f"botrbac does not run {program} under xargs -I like this: what it fills in could "
                f"be an option that runs a program. Write ./{marker}"
            )


def option_programs(
    program: str, words: list[Token], fed: str, marker: str, values: Values, read: Read
) -> list[str]:
    """Checks the words after `program` and returns the programs its options run. Raises
    CommandError for an option that runs one botrbac cannot name. `fed`: how xargs adds
    words to it (gitcmd.git_programs)."""
    if program not in CHECKED:
        return []
    if fed == "end" and program != "gh" and not (words and words[-1].text == "--"):
        raise CommandError(
            f"botrbac does not run {program} under xargs as it is: a word xargs adds could be an "
            f"option that runs a program. End the command with -- (xargs {program} … --)"
        )
    if fed == "replace" and program != "gh":
        _filled_in(program, words, marker)
    if program in ("find", "gfind"):
        return _find(words, values, read)
    if program in ("fd", "fdfind"):
        return _fd(words, values, read)
    if program == "gh":
        return _gh(words, fed, marker, values, read)
    if values.an_option_could_hide(words):
        raise _opaque(program)
    if program in ("sed", "gsed"):
        _sed(words)
        return []
    return _by_spec(program, _SPECS[program], words, read)


def _command(program: str, name: str, value: str, exposed: str, read: Read) -> list[str]:
    if "$" in exposed:
        raise CommandError(f"botrbac does not read a variable after {program} {name}: write it out")
    try:
        return read(value)
    except CommandError as exc:
        raise CommandError(
            f"botrbac could not read the command in {program} {name}: {exc}"
        ) from None


def _by_spec(program: str, spec: _Spec, words: list[Token], read: Read) -> list[str]:
    found: list[str] = []
    texts = [t.text for t in words]
    # Old style: tar's first word is a run of letters, each taking a later word.
    old_style = "tar" in program and bool(texts) and not texts[0].startswith("-")
    if old_style and set(texts[0]) & {"I", "F"}:
        raise _refuse(program, "I or F in its first word")
    for k, token in enumerate(words):
        word = token.text
        after = words[k + 1] if k + 1 < len(words) else None
        name, _inline = option(word, spec.refused, spec.values)
        if name:
            raise _refuse(program, name)
        name, inline = option(word, spec.commands, spec.values)
        if name:
            if inline:
                found += _command(program, name, inline, token.exposed, read)
            elif name in ("-H", "--html") or after is None:
                raise _refuse(program, name)  # man's: the value is optional
            else:
                found += _command(program, name, after.text, after.exposed, read)
        if program == "zip" and re.match(r"-[A-Za-z]*TT", word):
            raise _refuse(program, "-TT")
        if program == "less" and not re.fullmatch(r"[^+].*|\+[0-9]*[GgF]?|", word, re.DOTALL):
            raise _refuse(program, "a command to start with (+…)")
        if program == "scp":
            name, inline = option(word, ("-o",), spec.values)
            if name:
                setting = inline or (after.text if after else "")
                if re.split(r"[\s=]", setting.strip(), maxsplit=1)[0].lower() in _SSH_SETTINGS:
                    raise _refuse(program, f"-o {setting[:40]}")
        if program == "wget":
            name, inline = option(word, ("-e", "--execute"), spec.values)
            if name and not _WGET_LINES.fullmatch(inline or (after.text if after else "")):
                raise _refuse(program, name)
    return found


# ---- find, fd ------------------------------------------------------------------------


def _quoted(token: Token) -> str:
    return "'" + token.text.replace("'", "'\\''") + "'"


def _nested(program: str, name: str, words: list[Token], values: Values, read: Read) -> list[str]:
    """The program `find -exec` starts, read as a command of its own."""
    if not words:
        raise _refuse(program, f"{name} and no command")
    if any(values.could_be_option(t) for t in words if t.text != "{}") or "$" in words[0].exposed:
        raise _opaque(program)
    found = read(" ".join(_quoted(t) for t in words))
    if "git" in found and "dir" in name:
        raise _refuse(program, f"{name} git (each folder it enters can be another repository)")
    return found


def _find(words: list[Token], values: Values, read: Read) -> list[str]:
    found: list[str] = []
    i = 0
    while i < len(words):
        word = words[i].text
        i += 1
        # Any word that is not a fixed one: find reads `$X` as an action wherever it stands.
        if values.could_be_option(words[i - 1]):
            raise _opaque("find")
        if word in ("-exec", "-execdir", "-ok", "-okdir"):
            end = next(
                (
                    j
                    for j in range(i, len(words))
                    if words[j].text == ";" or (words[j].text == "+" and words[j - 1].text == "{}")
                ),
                len(words),
            )
            found += _nested("find", word, words[i:end], values, read)
            i = end + 1
        elif word == "-files0-from":
            raise _refuse("find", word)
    return found


def _fd(words: list[Token], values: Values, read: Read) -> list[str]:
    if values.an_option_could_hide(words):
        raise _opaque("fd")
    for k, token in enumerate(words):
        name, inline = option(token.text, ("-x", "--exec", "-X", "--exec-batch"), "djtegEcSo")
        if name:
            rest = words[k + 1 :]
            if inline:
                raise _refuse("fd", f"{name} and its command in one word")
            end = next((j for j, t in enumerate(rest) if t.text == ";"), len(rest))
            return _nested("fd", name, rest[:end], values, read) + _fd(
                rest[end + 1 :], values, read
            )
    return []


# ---- sed -----------------------------------------------------------------------------

_SED_PLAIN = frozenset("nrEsuzb")
_SED_LONG = ("--quiet", "--silent", "--regexp-extended", "--separate", "--unbuffered",
             "--null-data", "--posix", "--debug", "--sandbox", "--follow-symlinks", "--version",
             "--help", "--binary", "--zero-terminated")  # fmt: skip
_SED_ADDRESS = re.compile(r"[0-9$~+]+|\s+")


def _sed(words: list[Token]) -> None:
    """GNU sed's `e` command and `s///e` run a program, and its `w` writes any file: a
    script is read for them, and one botrbac cannot read is refused."""
    scripts: list[Token | str] = []
    plain: list[Token] = []
    i = 0
    while i < len(words):
        token, word = words[i], words[i].text
        i += 1
        if word == "--":
            plain += words[i:]
            break
        if word.startswith("--"):
            name, eq, value = word.partition("=")
            if "--expression".startswith(name) and len(name) > 2:
                scripts.append(value if eq else (words[i] if i < len(words) else ""))
                i += 0 if eq else 1
                if "$" in token.exposed:
                    raise _sed_variable()
            elif "--in-place".startswith(name) and len(name) > 3:
                pass
            elif "--line-length".startswith(name) and len(name) > 3:
                i += 0 if eq else 1
            elif not any(o.startswith(name) for o in _SED_LONG):
                raise CommandError(f"botrbac cannot read the sed option {name[:40]!r}")
            continue
        if word[:1] != "-" or word == "-":
            plain.append(token)
            continue
        for k, letter in enumerate(word[1:], 2):
            if letter in _SED_PLAIN:
                continue
            if letter == "i":  # the rest is a suffix; macOS takes the next word, often ''
                if not word[k:] and i < len(words) and not words[i].text:
                    i += 1
            elif letter == "e":
                if word[k:]:
                    scripts.append(Token(word[k:], False, True, token.exposed))
                elif i < len(words):
                    scripts.append(words[i])
                    i += 1
            elif letter == "l":
                i += 0 if word[k:] else 1
            else:
                raise CommandError(
                    f"botrbac does not run sed with -{letter}: it cannot see what the script does"
                )
            break
    if not scripts and plain:
        scripts = [plain[0]]
    for script in scripts:
        text = script if isinstance(script, str) else script.text
        if not isinstance(script, str) and re.search(r"\$[A-Za-z_{]", script.exposed):
            raise _sed_variable()
        sed_script(text)


def _sed_variable() -> CommandError:
    return CommandError(
        "botrbac does not run sed with a variable in its script, which can hold a command for "
        "sed to run: write the text out, in single quotes"
    )


def _sed_until(script: str, i: int, delimiter: str, regex: bool = True) -> int:
    """The index just past the next `delimiter`, backslash escapes skipped. A delimiter
    inside `[…]` is refused: some versions of sed end the regex there and some do not."""
    in_set = False
    while i < len(script):
        c = script[i]
        if c == "\\":
            i += 2 if not in_set or script[i + 1 : i + 2] == delimiter else 1
        elif in_set and c == "[" and script[i + 1 : i + 2] in (":", ".", "="):
            close = script.find(script[i + 1] + "]", i + 2)
            i = len(script) if close < 0 else close + 2
        elif c == delimiter and not in_set:
            return i + 1
        elif c in (delimiter, "\n"):
            break
        elif regex and c == "[" and not in_set:
            in_set = True
            i += 2 if script[i + 1 : i + 2] == "^" else 1
            i += 1 if script[i : i + 1] == "]" else 0
        else:
            in_set = in_set and c != "]"
            i += 1
    raise CommandError(
        "botrbac could not read this sed script. In a […] set, write the character that ends "
        "the regex with a backslash, or use another one (s|a|b|)"
    )


def sed_script(script: str) -> None:
    """Refuses a sed script that runs a program (`e`, `s///e`) or writes a file (`w`,
    `s///w`), or that botrbac cannot follow command by command."""
    i, size = 0, len(script)
    while i < size:
        c = script[i]
        if c in " \t\n;}{!,":
            i += 1
        elif match := _SED_ADDRESS.match(script, i):
            i = match.end()
        elif c == "/" or (c == "\\" and i + 1 < size):
            start = i + 1 if c == "/" else i + 2
            i = _sed_until(script, start, "/" if c == "/" else script[i + 1])
            while i < size and script[i] in "IM":
                i += 1
        elif c in "=dDgGhHnNpPxzFlqQ":
            i += 1
        elif c in "aicrR":
            # Its text runs to the end of the line, and on after a backslash.
            i += 1
            while i < size and script[i] != "\n":
                i += 2 if script[i] == "\\" else 1
        elif c in ":btTv":
            while i < size and script[i] not in "\n;}":
                i += 1
            if script[i : i + 1] == "}" and script[i + 1 : i + 2] not in ("", ";", "}", " ", "\n"):
                raise CommandError("botrbac could not read this sed script (a label with })")
        elif c == "#":
            newline = script.find("\n", i)
            i = size if newline < 0 else newline
        elif c in "sy" and i + 1 < size and script[i + 1] not in "\n\\":
            delimiter = script[i + 1]
            middle = _sed_until(script, i + 2, delimiter, regex=c == "s")
            i = _sed_until(script, middle, delimiter, regex=False)
            while c == "s" and i < size and script[i] in "gpiIm0123456789":
                i += 1
            if i < size and script[i] in "ew":
                raise _refuse("sed", f"the s///{script[i]} flag")
        elif c in "ewW":
            raise _refuse("sed", f"its {c} command")
        else:
            raise CommandError("botrbac could not read this sed script")


# ---- gh ------------------------------------------------------------------------------

_GH_COMMANDS = frozenset(
    {"agent-task", "api", "attestation", "auth", "browse", "cache", "completion", "config",
     "gist", "gpg-key", "help", "issue", "label", "licenses", "org", "pr", "preview", "project",
     "release", "repo", "ruleset", "run", "search", "secret", "ssh-key", "status", "variable",
     "version", "workflow", "alias", "extension", "extensions", "ext"}
)  # fmt: skip
# Settings of gh's that name a program.
_GH_SETTINGS = frozenset({"pager", "editor", "browser", "http_unix_socket"})


def _gh(words: list[Token], fed: str, marker: str, values: Values, read: Read) -> list[str]:
    """`gh repo clone X -- FLAGS` hands git its flags; `gh alias set` and `gh extension
    install` make gh run a program under a new name; `gh codespace ssh` runs ssh. A command
    gh does not have itself is an extension or an alias: a program, `gh-<name>`."""
    i = 0
    while i < len(words) and words[i].text.startswith("-"):
        name, eq, _ = words[i].text.partition("=")
        if name in ("-R", "--repo", "--hostname") and not eq:
            i += 1
        elif name not in ("-R", "--repo", "--hostname", "--help", "-h", "--version"):
            raise CommandError(f"botrbac cannot read the gh option {name[:40]!r}")
        i += 1
    if i >= len(words):
        if fed:
            raise _refuse("gh", "its command given by xargs")
        return []
    command = words[i]
    rest = words[i + 1 :]
    filled = fed == "replace" and any(marker in t.text for t in words[: i + 1])
    if "$" in command.exposed or values.could_be_option(command) or filled:
        raise CommandError("botrbac cannot tell which gh command this runs")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", command.text):
        raise CommandError("botrbac cannot tell which gh command this runs")
    if command.text in ("codespace", "cs", "copilot", "skill"):
        raise _refuse("gh", command.text)
    if command.text not in _GH_COMMANDS:
        return [f"gh-{command.text}"]
    texts = [t.text for t in rest]
    if command.text in ("alias", "extension", "extensions", "ext", "config", "repo"):
        filled = fed == "replace" and any(marker in t.text for t in rest[:1])
        ends = fed == "end" and command.text != "repo"
        if filled or ends or any("$" in t.exposed for t in rest[:1]):
            raise CommandError(f"botrbac cannot tell which gh {command.text} command this runs")
        action = next((t for t in texts if not t.startswith("-")), "")
        if command.text == "alias" and action not in ("list", "ls", "delete", ""):
            raise _refuse("gh", f"alias {action[:20]}")
        if command.text.startswith("ext") and action not in ("list", "ls", "search", "remove", ""):
            raise _refuse("gh", f"extension {action[:20]}")
        if (
            command.text == "config"
            and action == "set"
            and (_GH_SETTINGS & {t.lower() for t in texts} or any("$" in t.exposed for t in rest))
        ):
            raise _refuse("gh", "config set and a setting that names a program")
        if command.text == "repo" and "--" in texts and action in ("clone", "fork"):
            flags = rest[texts.index("--") + 1 :]
            if fed:
                raise _refuse("gh", "git flags under xargs")
            if any(values.could_be_option(t) and "$" in t.exposed for t in flags):
                raise _opaque("gh")
            read("git clone " + " ".join(_quoted(t) for t in flags))
            return ["git"] if flags else []
    return []
