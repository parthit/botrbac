"""The programs a shell command runs, for `cmd/<program>` patterns.

An agent runs `gh pr list` through its shell tool (Claude Code's `Bash`), so the hook
sees one tool call holding a whole command line. `programs()` lists the programs that
line starts, conservatively: anything it cannot follow (command substitution, `eval`,
`bash -c '…'`, heredocs, $'…' quoting, unbalanced quotes) raises CommandError, and the
caller blocks the call. A `#` that starts a word is a comment to the end of its line.

Two kinds of text are inert and pass even though they hold `$(` or backticks: text in
single quotes (bash never expands it), and a commit message written the way Claude Code
writes it, `git commit -m "$(cat <<'EOF' … EOF\n)"` (a quoted heredoc is never expanded;
`cat` only prints it, and must itself be allowed). Inert text is refused as before when
it is assigned, or when the command starts a shell builtin other than `echo`, `true`,
`false` and `pwd` (bash evaluates some builtins' arguments: `test -v 'a[$(…)]'`). For the
same reason a variable is refused in a command that starts any other builtin but `cd`:
its value can hold such text, built so that it never appears in the command.

It reads names, not binaries: `/tmp/gh` counts as `gh`. And a program that starts other
programs itself (`make`, `npm run`, `find -exec`, a script) runs whatever it runs. This
limits what an agent asks the shell to do; it is not a sandbox.
"""

import re
import shlex
from typing import Any, NamedTuple

# Agent name -> the names of its shell tool. Add an agent here to check its commands.
SHELL_TOOLS: dict[str, frozenset[str]] = {
    "claude-code": frozenset({"Bash"}),
    # Codex's hooks name its shell `Bash` (codex-rs/hooks); `shell` is its older name.
    "codex": frozenset({"shell", "Bash"}),
    # Cursor's beforeShellExecution, as agents.py hands it to check.
    "cursor": frozenset({"Shell"}),
    "gemini": frozenset({"run_shell_command"}),
    "gemini-cli": frozenset({"run_shell_command"}),
}

# Programs that run the next word as the program: `sudo gh`, `env X=1 gh`, `xargs gh`.
# Both must be allowed: `sudo gh` needs cmd/sudo and cmd/gh.
WRAPPERS = frozenset(
    {"sudo", "env", "time", "nohup", "xargs", "command", "exec", "nice", "ionice", "setsid",
     "stdbuf"}
)  # fmt: skip
# Each wrapper's options: (short flags taking a value, short flags without one, long
# options taking a value, long options without one). An option not listed here makes
# the command unreadable (blocked): `sudo -u gh rm` must not read `gh` as the program.
_WRAPPER_OPTIONS: dict[str, tuple[str, str, frozenset[str], frozenset[str]]] = {
    "sudo": (
        "ughpCDrtTU",
        "EHnkKSbisPAB",
        frozenset({"user", "group", "host", "prompt", "close-from", "chdir", "role",
                   "type", "command-timeout", "other-user"}),
        frozenset({"preserve-env", "set-home", "non-interactive", "reset-timestamp",
                   "remove-timestamp", "stdin", "background", "login", "shell",
                   "preserve-groups", "askpass", "bell"}),
    ),
    "env": ("uC", "i0v", frozenset({"unset", "chdir"}),
            frozenset({"ignore-environment", "null", "debug"})),
    "xargs": (
        "nIPLsdEa",
        "0rtpxil",
        frozenset({"max-args", "max-procs", "max-lines", "max-chars", "delimiter",
                   "eof", "arg-file", "process-slot-var"}),
        frozenset({"null", "no-run-if-empty", "verbose", "interactive", "exit",
                   "open-tty"}),
    ),
    "time": ("fo", "pav", frozenset({"format", "output"}),
             frozenset({"portability", "append", "verbose", "quiet"})),
    "nohup": ("", "", frozenset(), frozenset()),
    "command": ("", "pvV", frozenset(), frozenset()),
    "exec": ("a", "cl", frozenset(), frozenset()),
    "nice": ("n", "", frozenset({"adjustment"}), frozenset()),
    "ionice": ("cn", "t", frozenset({"class", "classdata"}), frozenset({"ignore"})),
    "setsid": ("", "cfw", frozenset(), frozenset({"ctty", "fork", "wait"})),
    "stdbuf": ("ioe", "", frozenset({"input", "output", "error"}), frozenset()),
}  # fmt: skip


def _wrapper_option(wrapper: str, word: str) -> int:
    """How many following words belong to this option (0 or 1). Raises for an option
    botrbac does not know, since it could hide which program runs."""
    value_short, plain_short, value_long, plain_long = _WRAPPER_OPTIONS[wrapper]
    if word.startswith("--"):
        name, eq, _ = word[2:].partition("=")
        if name in value_long:
            return 0 if eq else 1
        if name in plain_long and not eq:
            return 0
    elif word == "-":
        if wrapper == "env":
            return 0  # `env -` is env -i
    else:
        letters = word[1:]
        for i, letter in enumerate(letters):
            if letter in value_short:
                return 0 if letters[i + 1 :] else 1
            if letter not in plain_short:
                break
        else:
            return 0
    raise CommandError(f"botrbac cannot read the {wrapper} option {word.split('=')[0]!r}")


# Shell control flow: the commands inside `if …; then …; fi` or `for … do …` would read
# as arguments of the keyword, so they are refused rather than left unchecked.
KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "fi", "for", "while", "until", "do", "done", "case",
     "esac", "select", "function", "!", "{", "}", "[[", "]]", "coproc"}
)  # fmt: skip
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "ash"})
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# One shell operator. _tokens hands back a run of operator characters as one token
# (`;>` in `gh;>f rm`), so the run is split into these, longest first, as bash does.
_OPERATOR = re.compile(r"&>>|&>|>>|>&|<&|<<<|<<-|<<|<>|>\||;;&|;;|;&|&&|\|\||\|&|[;&|\n<>()]")
_SEPARATORS = frozenset({";;&", ";;", ";&", "&&", "||", "|&", ";", "&", "|", "\n"})
_PROGRAM = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
MAX_COMMAND = 100_000
# Never followed: they run text that is only known when the shell runs it.
_UNCHECKABLE = (
    ("$(", "command substitution $(…)"),
    ("`", "command substitution with backticks"),
    ("<(", "process substitution <(…)"),
    (">(", "process substitution >(…)"),
    ("$[", "arithmetic expansion $[…]"),
)
# `$x[…]`: zsh subscripts an unbraced name, and a subscript is arithmetic, which runs any
# `$(…)` hidden in a variable's value.
_SUBSCRIPT = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-])\[")
# What `${…}` may hold: a name (or `#name`, its length), optionally one operator that
# only substitutes or trims text. Refused: `${x:1}` and `${a[i]}` (arithmetic, which
# evaluates a variable's value as an expression and so runs a `$(…)` stored in it),
# `${x@P}` (prompt expansion, which runs it too), `${!x}` (indirection, whose name can
# carry a subscript) and zsh's `${(e)x}` flags.
_SAFE_PARAMETER = re.compile(
    r"#?(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])"
    r"(?:(?::?[-=+?]|\#\#?|%%?|//?|\^\^?|,,?)[^\[\]()@!]*)?"
)


# The shells' own builtins (bash's `compgen -b`, and zsh's). The shell reads their
# arguments itself, and many evaluate one: `let`, `test -v 'a[…]'`, `printf -v`, `read`,
# `trap`, `getopts`… An external program only receives the text. So inert `$(` text is
# allowed only when every program the command starts is external or one of
# _VETTED_BUILTINS, an allowlist: a builtin missing from it is refused, never trusted.
_BUILTINS = frozenset(
    {".", ":", "[", "alias", "bg", "bind", "break", "builtin", "caller", "cd", "command",
     "compgen", "complete", "compopt", "continue", "declare", "dirs", "disown", "echo",
     "enable", "eval", "exec", "exit", "export", "false", "fc", "fg", "getopts", "hash",
     "help", "history", "jobs", "kill", "let", "local", "logout", "mapfile", "popd",
     "printf", "pushd", "pwd", "read", "readarray", "readonly", "return", "set", "shift",
     "shopt", "source", "suspend", "test", "times", "trap", "true", "type", "typeset",
     "ulimit", "umask", "unalias", "unset", "wait",
     # zsh's, beyond bash's
     "-", "autoload", "bindkey", "bye", "cap", "chdir", "clone", "compadd", "compcall",
     "compctl", "compdef", "compdescribe", "compfiles", "compgroups", "compquote",
     "comptags", "comptry", "compvalues", "disable", "echotc", "echoti", "emulate",
     "float", "functions", "getcap", "getln", "integer", "limit", "log", "nocorrect",
     "noglob", "print", "private", "pushln", "r", "rehash", "sched", "setcap", "setopt",
     "stat", "strftime", "ttyctl", "unfunction", "unhash", "unlimit", "unsetopt", "vared",
     "whence", "where", "which", "zcompile", "zformat", "zle", "zmodload", "zparseopts",
     "zprof", "zpty", "zregexparse", "zsocket", "zstyle", "ztcp"}
)  # fmt: skip
# Builtins that only print or do nothing, whatever their arguments: checked in bash.
_VETTED_BUILTINS = frozenset({"echo", "true", "false", "pwd"})
# Builtins that read a variable's value only as text. Others may evaluate it: with
# v='a[$(…)]', `test -v "$v"`, `[ -v "$v" ]`, `let "$v"`, `read "$v"`, `printf -v "$v"`,
# `declare "$v=1"` and `trap "$v" EXIT` all run the command, and the value can be built
# without a literal `$(` (`p=\$; v=a[${p}\(…\)]`). Checked in bash 5.2.
_VARIABLE_SAFE_BUILTINS = _VETTED_BUILTINS | {"cd"}
# A parameter expansion bash performs: an unescaped `$` before a name, `{`, a digit or a
# special parameter. Run on `masked`, where single-quoted text is already blanked. The
# lookbehind cannot see where a run of backslashes starts, so an escaped `$` after an odd
# run can still match: that only refuses more, never less. `$'…'`, `$"…"`, backticks and
# `$(` are refused before this is reached.
_EXPANSION = re.compile(r"(?<!\\)(?:\\\\)*\$[A-Za-z_{0-9@*#?$!-]")
# NAME= or NAME[…]= or NAME+=, as bash reads an assignment (or `env` and `export` take it).
_ASSIGNMENT_SHAPED = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")
# Claude Code's commit message: `"$(cat <<'EOF'` and a newline, just inside a double
# quote. The marker must be quoted, so bash expands nothing in the text.
_COMMIT_HEREDOC = re.compile(r"\$\(cat <<[ \t]?(['\"])([A-Za-z_][A-Za-z0-9_]{0,31})\1\n")
# Stands in for that text in the word: it can never read as a program name.
HEREDOC_TEXT = "<heredoc text>"


# Variables the shell evaluates as arithmetic when one is assigned (bash: OPTIND, RANDOM,
# SRANDOM and HISTCMD are integers from the start; zsh has many more). Arithmetic reads a
# name in the value as another variable and runs a `$(…)` in its subscript, so
# `p=$; x=a[${p}\(touch f\)]; OPTIND=x` runs `touch` with no `$(` in the text. An
# assignment to one of these is refused unless the value is a plain number. Checked in
# bash 5.2; zsh's from zshparam(1), plus the bash ones that hold numbers.
_ARITHMETIC_NAMES = frozenset(
    {"OPTIND", "RANDOM", "SRANDOM", "HISTCMD", "SECONDS", "LINENO", "BASHPID", "EPOCHSECONDS",
     "EPOCHREALTIME", "HISTSIZE", "HISTFILESIZE", "COLUMNS", "LINES", "TMOUT", "MAILCHECK",
     "OPTERR", "SHLVL", "PPID", "UID", "EUID", "GID", "EGID", "BASH_SUBSHELL", "COMP_CWORD",
     "COMP_POINT", "COMP_TYPE", "COMP_KEY", "READLINE_POINT", "READLINE_MARK", "FUNCNEST",
     "BASH_XTRACEFD", "IGNOREEOF", "PROMPT_DIRTRIM", "BASH_COMPAT", "ARGC", "ERRNO",
     "TTYIDLE", "BAUD", "DIRSTACKSIZE", "KEYTIMEOUT", "LISTMAX", "LOGCHECK", "PERIOD",
     "REPORTMEMORY", "REPORTTIME", "SAVEHIST", "ZLE_RPROMPT_INDENT", "TRY_BLOCK_ERROR",
     "TRY_BLOCK_INTERRUPT", "ZSH_SUBSHELL"}
)  # fmt: skip
_PLAIN_NUMBER = re.compile(r"[+-]?[0-9]{1,18}")
# Builtins that declare variables. An attribute that makes a later assignment evaluate
# (`-i`, zsh's float `-E`/`-F`, a name reference `-n` that can point at OPTIND) is refused:
# only these letters pass. zsh's `integer` and `float` are refused outright.
_DECLARATIONS = frozenset({"declare", "typeset", "local", "export", "readonly", "builtin"})
_SAFE_DECLARATION_FLAGS = frozenset("aAfglprtux")
# `let` evaluates its arguments as arithmetic, and a bare name there is read as another
# variable whose value is evaluated too (`read x < f; let x` runs a `$(…)` stored in f).
_ARITHMETIC_DECLARATIONS = frozenset({"integer", "float", "let"})
# A subscript in a builtin's argument is arithmetic (`read 'a[x]'`, `declare a[x]=1`,
# `test -v 'a[x]'`, `unset 'a[x]'`), and so is a name the builtin assigns to that is an
# integer variable (`read OPTIND < f`, `printf -v RANDOM …`).
# Also refused as a builtin's argument: variables the shell itself expands or runs
# later (`read -r PS4 < f; set -x` runs a `$(…)` stored in f at the next command).
_EVALUATED_NAMES = _ARITHMETIC_NAMES | {
    "PS0", "PS1", "PS2", "PS3", "PS4", "PROMPT_COMMAND", "BASH_ENV", "ENV", "HOME", "PATH",
    "PROMPT", "PROMPT2", "PROMPT3", "PROMPT4", "RPROMPT", "RPROMPT2", "RPS1", "RPS2",
    "SPROMPT", "BASH_XTRACEFD", "SHELLOPTS", "BASHOPTS", "CDPATH", "GLOBIGNORE",
}  # fmt: skip
_NAME_SUBSCRIPT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\[")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A wrapper's option or its value that the shell could split into more words (brace
# expansion, a variable, a glob, `~`) moves which word is the program: `env -u{X,} ls rm`
# is `env -uX -u ls rm`. `{}` alone is literal (`xargs -I {}`).
_SPLITTABLE = re.compile(r"[$*?\[\]{}]")
# Bash opens these itself for a redirect: `cat f > /dev/tcp/host/80` is a network call.
_SOCKETS = ("/dev/tcp/", "/dev/udp/")


class CommandError(ValueError):
    """A command botrbac cannot check; the message says why (never the command)."""


def is_shell_tool(agent: str, tool: str) -> bool:
    return tool in SHELL_TOOLS.get(agent, frozenset())


def command_text(payload: Any) -> str | None:
    """The command line from a hook's JSON, or None when there is none.

    Codex sends argv, often `["bash", "-lc", "<script>"]`: that outer shell is the
    tool's own, so the script inside it is what gets checked."""
    if not isinstance(payload, dict):
        return None
    for key in ("tool_input", "toolInput", "input", "args", "arguments", "parameters"):
        block = payload.get(key)
        if isinstance(block, dict) and "command" in block:
            value = block["command"]
            break
    else:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        if len(value) == 3 and _base(value[0]) in SHELLS and _is_c_flag(value[1]):
            return value[2]
        return shlex.join(value)
    return None


def _base(word: str) -> str:
    return word.rstrip("/").rsplit("/", 1)[-1]


def _is_c_flag(word: str) -> bool:
    """-c, -lc, -ic, -ec …: the shell runs the next argument as a script."""
    return word.startswith("-") and not word.startswith("--") and "c" in word[1:]


_OPERATOR_CHARS = frozenset(";&|<>()\n")
_BLANKS = frozenset(" \t")


class _Token(NamedTuple):
    text: str
    is_op: bool
    # A word: whether any of it was quoted or escaped. An operator: whether it follows
    # a word with nothing between them (`2>f`), which is what makes `2` a file descriptor.
    quoted_or_glued: bool
    # A word: its text without the parts in single quotes and without a commit heredoc,
    # the parts bash may still expand. Equal to `text` for an operator.
    exposed: str = ""
    # A word: whether it holds a commit heredoc (`"$(cat <<'EOF' … )"`), which runs cat.
    heredoc: bool = False


class _Scan(NamedTuple):
    tokens: list[_Token]
    # The command with single-quoted text and commit heredocs blanked out: what bash may
    # expand. The checks for `$(`, backticks and the rest read this.
    masked: str


def _reads_the_same_in_old_bash(text: str) -> bool:
    """Whether a commit heredoc's text ends the `$(…)` where bash 5 ends it in every
    bash. Before bash 4, the closing `)` of `$(…)` is found by scanning the heredoc's
    text as shell text: a stray quote or `)` there makes old bash end it elsewhere and
    run what botrbac read as text. So: no `$`, backticks or backslashes, and quotes and
    parentheses balanced, whether or not that scan treats `#` as a comment."""
    if any(c in text for c in "$`\\"):
        return False
    for comments in (False, True):
        depth, quote, in_comment, previous = 0, "", False, "\n"
        for c in text:
            if in_comment:
                in_comment = c != "\n"
            elif quote:
                quote = "" if c == quote else quote
            elif c in "'\"":
                quote = c
            elif comments and c == "#" and previous in " \t\n;&|()":
                in_comment = True
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth < 0:
                    return False
            previous = c
        if quote or depth:
            return False
    return True


def _commit_heredoc(command: str, i: int) -> int | None:
    """At command[i], just inside a double quote: `$(cat <<'EOF'`, a newline, the text,
    a line holding only the marker, then `)"`. The index just past that closing quote,
    or None when the command does not have exactly that shape, or its text could read
    differently in an older bash (_reads_the_same_in_old_bash)."""
    match = _COMMIT_HEREDOC.match(command, i)
    if not match:
        return None
    marker, line = match.group(2), match.end()
    while True:  # bash ends the text at the first line that is exactly the marker
        newline = command.find("\n", line)
        if newline < 0:
            return None
        if command[line:newline] == marker:
            if not command.startswith(')"', newline + 1):
                return None
            text = command[match.end() : line]
            return newline + 3 if _reads_the_same_in_old_bash(text) else None
        if command.startswith(marker, line):
            # Inside $(…), bash 5 also ends the text at a line that only starts with
            # the marker (`EOF)"; rm …`) and reads the rest of that line as shell.
            return None
        line = newline + 1


def _parameter(command: str, i: int) -> int:
    """`${…}` starting at command[i]: the index just past its `}`. Inside one, bash
    allows nested quotes (`"${x:-"a"}"`), which would throw the quote tracking off, so
    anything but plain text there is refused."""
    close = command.find("}", i + 2)
    if close < 0:
        raise CommandError("botrbac could not read this command (unclosed ${)")
    inner = command[i + 2 : close]
    if any(c in inner for c in "'\"\\$`{\n"):
        raise CommandError("botrbac does not read quotes or nesting inside ${…}")
    if not _SAFE_PARAMETER.fullmatch(inner):
        raise CommandError(
            "botrbac reads only ${NAME} and its plain forms (${NAME:-text}, ${#NAME}): "
            "not offsets, subscripts, ${!…} or @ operators"
        )
    return close + 1


def _tokens(command: str) -> _Scan:
    """The command's words and operator runs, read the way bash reads them: quotes and
    backslashes, and a `#` that starts a word begins a comment running to the end of the
    line (the newline after it still separates commands). Quoting botrbac cannot follow
    exactly ($'…', $"…") raises CommandError."""
    out: list[_Token] = []
    word: list[str] = []
    exposed: list[str] = []  # the word without its single-quoted parts
    in_word = False  # a word has started (it may still be empty: `''`)
    quoted = False
    heredoc = False
    blank: list[tuple[int, int]] = []  # inert spans of the command, for `masked`
    i, n = 0, len(command)

    def add(text: str) -> None:
        word.append(text)
        exposed.append(text)

    def finish() -> None:
        nonlocal in_word, quoted, heredoc
        if in_word:
            out.append(_Token("".join(word), False, quoted, "".join(exposed), heredoc))
        word.clear()
        exposed.clear()
        in_word, quoted, heredoc = False, False, False

    while i < n:
        c = command[i]
        if c in _BLANKS:
            finish()
            i += 1
        elif c in _OPERATOR_CHARS:
            glued = in_word
            finish()
            j = i
            while j < n and command[j] in _OPERATOR_CHARS:
                j += 1
            out.append(_Token(command[i:j], True, glued, command[i:j]))
            i = j
        elif c == "#" and not in_word:
            newline = command.find("\n", i)
            i = n if newline < 0 else newline  # the newline itself is read next
        elif c == "\\":
            if i + 1 >= n:
                raise CommandError("botrbac could not read this command (trailing backslash)")
            if command[i + 1] != "\n":  # backslash-newline: the line continues
                add(command[i + 1])
                in_word, quoted = True, True
            i += 2
        elif c == "'":
            close = command.find("'", i + 1)
            if close < 0:
                raise CommandError("botrbac could not read this command (unbalanced quotes)")
            word.append(command[i + 1 : close])  # inert: not in `exposed`
            blank.append((i + 1, close))
            in_word, quoted = True, True
            i = close + 1
        elif c == '"' and (end := _commit_heredoc(command, i + 1)) is not None:
            word.append(HEREDOC_TEXT)  # inert: not in `exposed`
            blank.append((i + 1, end - 1))
            in_word, quoted, heredoc = True, True, True
            i = end
        elif c == '"':
            i += 1
            while True:
                if i >= n:
                    raise CommandError("botrbac could not read this command (unbalanced quotes)")
                d = command[i]
                if d == '"':
                    i += 1
                    break
                if d == "\\" and i + 1 < n and command[i + 1] in '$`"\\\n':
                    if command[i + 1] != "\n":
                        add(command[i + 1])
                    i += 2
                elif d == "$" and command.startswith("${", i):
                    end = _parameter(command, i)
                    add(command[i:end])
                    i = end
                else:
                    add(d)
                    i += 1
            in_word, quoted = True, True
        elif c == "$" and i + 1 < n and command[i + 1] in "'\"":
            raise CommandError("botrbac does not read $'…' or $\"…\" quoting: use plain quotes")
        elif c == "$" and command.startswith("${", i):
            end = _parameter(command, i)
            add(command[i:end])
            in_word = True
            i = end
        else:
            add(c)
            in_word = True
            i += 1
    finish()
    masked = list(command)
    for start, end in blank:
        masked[start:end] = "_" * (end - start)
    return _Scan(out, "".join(masked))


def _operators(run: str) -> list[str]:
    ops = _OPERATOR.findall(run)
    if "".join(ops) != run:
        raise CommandError("botrbac could not read this command")
    return ops


def _inert(tokens: list[_Token], found: list[str]) -> None:
    """Refuses inert `$(` text (see the module docstring) that is kept or evaluated
    rather than passed: in an assignment, or in a command that starts a builtin that
    can run it (`found`, the programs the command starts)."""
    holders = [
        t for t in tokens
        if not t.is_op and (t.heredoc or any(n in t.text for n, _ in _UNCHECKABLE))
    ]  # fmt: skip
    if not holders:
        return
    if any(_ASSIGNMENT_SHAPED.match(t.text) for t in holders):
        raise CommandError(
            "botrbac does not store $(…) or backticks in a variable, even in single quotes"
        )
    risky = [n for n in found if (n in _BUILTINS or n in SHELLS) and n not in _VETTED_BUILTINS]
    if risky:
        raise CommandError(
            "botrbac passes $(…) or backticks in single quotes only to programs, not to "
            f"shell builtins or shells, which can run them ({risky[0]})"
        )


def _evaluated_variables(masked: str, found: list[str]) -> None:
    """Refuses a variable in a command that starts a builtin which may evaluate its
    value (see _VARIABLE_SAFE_BUILTINS): its value is only known when the shell runs."""
    risky = [n for n in found if n in _BUILTINS and n not in _VARIABLE_SAFE_BUILTINS]
    if risky and _EXPANSION.search(masked):
        raise CommandError(
            f"botrbac does not pass variables ($name) to shell builtins such as {risky[0]}, "
            "which can run a command held in the value: write the value out"
        )


def _assignment(word: str) -> None:
    """Refuses `NAME=value` that the shell would evaluate as arithmetic (_ARITHMETIC_NAMES)."""
    name, _, value = word.partition("=")
    # `OPTIND[0]=x` and `OPTIND+=x` assign OPTIND too.
    if re.split(r"[\[+]", name, maxsplit=1)[0] in _ARITHMETIC_NAMES and not (
        _PLAIN_NUMBER.fullmatch(value)
    ):
        raise CommandError(
            f"botrbac does not set {name} to anything but a number: the shell evaluates "
            "what it is given as arithmetic, which can run a command"
        )


def _declaration_word(word: str) -> None:
    """A word after `declare`, `typeset`, `local`, `export` or `readonly`: no attribute
    that makes a later assignment evaluate (`-i`, `-n`, zsh's `-E`/`-F`)."""
    if word[:1] in "-+" and word != "--":
        if set(word[1:]) - _SAFE_DECLARATION_FLAGS:
            raise CommandError(
                f"botrbac does not run declarations with the option {word!r}: an integer "
                "or reference variable evaluates what is assigned to it"
            )
    elif _ASSIGNMENT_SHAPED.match(word):
        _assignment(word)


def _wrapper_word(exposed: str) -> None:
    """A wrapper's option, or the value it takes: refused when the shell could turn it
    into more words (or none), which moves the program word (see _SPLITTABLE)."""
    if _SPLITTABLE.search(exposed.replace("{}", "")) or exposed.startswith("~"):
        raise CommandError(
            "botrbac does not read a wrapper option that uses $, a glob, braces or ~: write it out"
        )


def _redirect_target(word: str, op: str) -> None:
    """Refuses a redirect to bash's network paths (/dev/tcp/…, /dev/udp/…), also when
    the shell could build one: a target that starts with an expansion or with `~` (a
    `HOME` set in the same command), or whose text before its first `$` could still
    become one."""
    if op == "<<<":
        return  # a here-string is text, not a file
    head = word.split("$", 1)[0]
    if (
        word.startswith(_SOCKETS)
        or word.startswith("~")
        or ("$" in word and any(s.startswith(head) for s in _SOCKETS))
    ):
        raise CommandError(
            "botrbac does not run redirects to /dev/tcp or /dev/udp (or to a variable or ~ "
            "that could be one): bash opens a network connection for them"
        )


def _builtin_argument(builtin: str, word: str) -> None:
    """Refuses a subscript, or the name of a variable the shell evaluates
    (_EVALUATED_NAMES), as an argument of a builtin that may evaluate or set it: the
    value can come from a file, so nothing in the command shows the `$(…)` it runs."""
    # The name alone, or glued to its option (`printf -vRANDOM`).
    special = word in _EVALUATED_NAMES or (
        re.fullmatch(r"-[A-Za-z0-9_]+", word) is not None
        and any(word.endswith(name) for name in _EVALUATED_NAMES)
    )
    if special or _NAME_SUBSCRIPT.search(word):
        raise CommandError(
            f"botrbac does not pass a subscript (a[…]) or a variable the shell evaluates "
            f"(OPTIND, PS4 …) to the shell builtin {builtin}: a value read into it can run "
            "a command"
        )


def programs(command: str) -> list[str]:
    """Every program the command line starts, in order, without repeats."""
    if len(command) > MAX_COMMAND:
        raise CommandError("the command is too long to check")
    scan = _tokens(command)
    for needle, what in _UNCHECKABLE:
        if needle in scan.masked:
            raise CommandError(f"botrbac does not run commands that use {what}")
    if _SUBSCRIPT.search(scan.masked):
        raise CommandError("botrbac does not run commands that subscript a variable ($x[…])")
    found: list[str] = []
    expect_program = True
    skip_next = ""  # the redirect operator whose file name comes next
    declaring = False  # the words after declare/typeset/local/export/readonly
    builtin = ""  # the builtin whose arguments come next, if it may evaluate them
    in_wrapper: str | None = None  # the wrapper whose options come next
    wrapper_skip = 0  # option values still to skip
    shell_running: str | None = None
    tokens = scan.tokens
    # Escaping hides `$(` from the check above (`x=\$\(rm …\)`), and the value can be
    # run later. Look at every word as the shell leaves it, too: only single quotes and
    # a commit heredoc make such text inert.
    for token in tokens:
        if token.is_op:
            continue
        for needle, what in _UNCHECKABLE:
            if needle in token.exposed:
                raise CommandError(f"botrbac does not run commands that use {what}")
    for index, (word, is_op, quoted_or_glued, exposed, heredoc) in enumerate(tokens):
        if heredoc and "cat" not in found:
            found.append("cat")  # it prints the commit message: cmd/cat must allow it
        # An option's value (`xargs -n 1 >f rm`) is consumed below, never read as an fd.
        if not is_op and not quoted_or_glued and not wrapper_skip and word.isdigit():
            after = tokens[index + 1] if index + 1 < len(tokens) else None
            if after and after.is_op and after.quoted_or_glued and after.text[:1] in "<>":
                # `2>f rm`: a file descriptor number, not a program. Only when the number
                # touches the operator, as in bash: in `2 >f` (spaced) or `"2">f`
                # (quoted), 2 is the program.
                continue
        if is_op:
            for op in _operators(word):
                if op in ("(", ")"):
                    raise CommandError("botrbac does not check commands in ( … ) subshells")
                if op in ("<<", "<<-"):
                    raise CommandError(
                        "botrbac does not check heredocs (<<): write the text to a file "
                        "first, or pass it with <<< or a pipe"
                    )
                if op in _SEPARATORS:
                    expect_program, in_wrapper, shell_running = True, None, None
                    wrapper_skip = 0
                    skip_next, declaring, builtin = "", False, ""
                else:
                    skip_next = op  # a redirect: the next word is a file name
            continue
        if skip_next:
            _redirect_target(word, skip_next)
            skip_next = ""
            continue
        if word == "eval":
            raise CommandError("botrbac does not run commands that use eval")
        if shell_running and _is_c_flag(word):
            raise CommandError(
                f"botrbac does not run {shell_running} -c: the script inside is not checked"
            )
        if declaring and not expect_program:
            _declaration_word(word)
        if builtin and not expect_program:
            _builtin_argument(builtin, word)
        if not expect_program:
            continue
        # An option's value first, whatever it looks like: `sudo -u A=b rm` must not
        # read A=b as an assignment and then take `rm` for the value.
        if wrapper_skip:
            _wrapper_word(exposed)
            wrapper_skip -= 1  # sudo -u USER, xargs -I {}
            continue
        # Only where a program would be: `echo done` and `git commit -m fi` are fine.
        if word in KEYWORDS:
            raise CommandError(
                "botrbac does not check shell control flow (if, for, while …): "
                "run the commands one by one"
            )
        if _ASSIGNMENT.match(word):
            if in_wrapper not in (None, "env", "sudo", "time"):
                # `xargs X=1 ls` runs a program called `X=1`, not `ls`.
                raise CommandError(f"botrbac cannot tell which program {in_wrapper} runs")
            _assignment(word)
            continue  # FOO=1 gh …
        if in_wrapper and word == "--":
            in_wrapper = None  # end of the wrapper's options: the program is next
            continue
        if in_wrapper and word.startswith("-"):
            _wrapper_word(exposed)
            wrapper_skip = _wrapper_option(in_wrapper, word)
            continue
        name = _base(word)
        if "$" in word or not _PROGRAM.fullmatch(name):
            raise CommandError("botrbac cannot tell which program this command runs")
        if name in WRAPPERS:
            # Checked itself (cmd/sudo) and as the program it runs.
            if name not in found:
                found.append(name)
            in_wrapper = name
            continue
        if name in _ARITHMETIC_DECLARATIONS:
            raise CommandError(
                f"botrbac does not run {name}: it evaluates arithmetic, which can run a "
                "command held in a variable"
            )
        if name not in found:
            found.append(name)
        expect_program, in_wrapper = False, None
        shell_running = name if name in SHELLS else None
        declaring = name in _DECLARATIONS
        builtin = name if name in _BUILTINS and name not in _VARIABLE_SAFE_BUILTINS else ""
    if not found:
        raise CommandError("botrbac found no program in this command")
    _inert(tokens, found)
    _evaluated_variables(scan.masked, found)
    return found
