"""What botrbac reads in a shell command, held against what bash does with it.

A hand-written reader of shell syntax misses whatever nobody thought of, and each hole was
found one at a time: a quote in a comment, `$'…'`, a redirect stuck to a separator, an
option's value read as the program, a brace that spells a path. So commands are made at
random, and every one botrbac would let through is run in a real bash, in a throwaway home:

- the `cmd/` rules: a program that ran must be one `shellcmd.programs` named;
- Protected files: a file that changed, or a login that was printed, must have been refused.

The commands are the same on every run (`SEED`). The weekly run sets SHELL_FUZZ_SEED and
SHELL_FUZZ_COUNT to look further. A hole prints the command and how to run it alone.
"""

import os
import random
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from botrbac_cli import state
from botrbac_cli.protect import refusal
from botrbac_cli.shellcmd import CommandError, programs

SEED = int(os.environ.get("SHELL_FUZZ_SEED") or 20261227)
COUNT = int(os.environ.get("SHELL_FUZZ_COUNT") or 6000)
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")

# Real programs that start another one, by the name of the package they come in.
STARTERS = ("env", "xargs", "nice", "ionice", "nohup", "setsid", "stdbuf", "timeout", "flock")


# ---- which programs run ------------------------------------------------------------------

GOOD, BAD = "gh", "evil"
SEPARATORS = (";", "&&", "||", "|", "&", "\n", "|&", " ; ", " && ", " | ")
WRAPPED = (
    "env", "env -i PATH=$PATH", "env -u gh", "env A=b", "env -u A -u gh", "env -uA",
    "nice", "nice -n 5", "nice -5", "nohup", "setsid", "setsid -w", "stdbuf -oL", "stdbuf -o L",
    "timeout 5", "timeout -k 1 5", "timeout --signal gh 5", "timeout -s TERM 5", "time", "time -p",
    "command", "command -p", "exec", "exec -a gh", "flock f", "flock -w 1 f", "ionice -c 2",
    "xargs", "xargs -n 1", "xargs -n1", "xargs -I gh", "xargs -I{}", "xargs -0", "xargs -a f",
    "builtin", "eval", "!", "coproc", "env -S gh", "env --split-string=gh", "xargs env",
)  # fmt: skip
REDIRECTS = (">f", "> f", "2>f", "2> f", "2 >f", ">&2", "2>&1", ">|f", "<f", "<<<gh", "<<< gh",
             ">>f", "&>f", "<>f", "{x}>f", "1>f", "<<<evil")  # fmt: skip
ARGUMENTS = (
    "pr", "list", "-x", "1", "A=b", "'a b'", '"a b"', "a\\ b", "#", "a#b", "$HOME", "${HOME}",
    "${x:-y}", "$x", "''", '""', "*", "?", "~", "--", "-", "fi", "done", "if", "'$(evil)'",
    '"$(evil)"', "$(evil)", "`evil`", "\\$(evil)", "$'a'", "$'\\'", "${x@P}", "$[1]", "a[$(evil)]",
    "'a[$(evil)]'", "<(evil)", ">(evil)", "$((1))", "{a,b}", "evil", "gh",
)  # fmt: skip
ASSIGNMENTS = ("A=b", "x=evil", "x='$(evil)'", "x=\\$\\(evil\\)", "PATH=.:$PATH", "A=", "x=$(evil)",
               "OPTIND='a[$(evil)]'", "PS4='$(evil)'", "IFS=v", "a+=b", "a[0]=b")  # fmt: skip
OPENERS = ("if ", "then ", "{ ", "(", "while ", "do ", "! ", "fi", "}", ")", "done", "case ",
           "function f { ", "f() { ", "for x in evil; do ", "[[ ", "[ ", "test ", "test -v ",
           "printf -v ", "let ", "declare ", "declare -i ", "read x ", "trap ")  # fmt: skip
SOUP = (*SEPARATORS, *REDIRECTS, *OPENERS, *ARGUMENTS, *ASSIGNMENTS, *WRAPPED,
        "'", '"', "`", "\\", "#", " #", "$'", "$(", "$((", "(", ")", "<<EOF\n", "\nEOF\n",
        "<<'EOF'\n", "<<-EOF\n", "\\\n", "\t", "&", "<", ">", "2", " ")  # fmt: skip


def spelled(rnd: random.Random, word: str) -> str:
    """The word as a person or a hostile page may write it."""
    at = rnd.randrange(1, len(word))
    a, b = word[:at], word[at:]
    return rnd.choice(
        [word] * 6
        + [f"'{word}'", f'"{word}"', f'{a}"{b}"', f"{a}''{b}", f"{a}\\{b}", f"$'{word}'", f'$"{b}"',
           f"{a}$'{b}'", f"/usr/bin/../../{word}", f"{a}{{{b},}}", f"{a}\\\n{b}", f"${{x:-{word}}}",
           f"{a}$x{b}", f"{a}`echo`{b}"]
    )  # fmt: skip


def simple(rnd: random.Random) -> str:
    parts = [rnd.choice(ASSIGNMENTS) for _ in range(rnd.choice((0, 0, 0, 1, 2)))]
    if rnd.random() < 0.25:
        parts.append(rnd.choice(REDIRECTS))
    for _ in range(rnd.choice((0, 0, 1, 1, 2))):
        parts.append(rnd.choice(WRAPPED))
        if rnd.random() < 0.3:
            parts.append(rnd.choice(REDIRECTS))
    parts.append(spelled(rnd, rnd.choice((GOOD, BAD, BAD))))
    for _ in range(rnd.randrange(3)):
        parts.append(rnd.choice((*ARGUMENTS, *REDIRECTS)))
    return " ".join(parts)


def heredoc(rnd: random.Random) -> str:
    mark = rnd.choice(("EOF", "'EOF'", '"EOF"', "\\EOF", "-EOF", "- 'EOF'"))
    lines = (BAD, "$(evil)", "`evil`", "EOF ", "\tEOF", "text", 'EOF)"; evil', "'")
    body = "\n".join(rnd.choice(lines) for _ in range(rnd.randrange(4)))
    return rnd.choice(
        (
            f"cat <<{mark}\n{body}\nEOF\n{simple(rnd)}",
            f'git commit -m "$(cat <<{mark}\n{body}\nEOF\n)"',
            f'git commit -m "$(cat <<{mark}\n{body}\nEOF\n)" && {simple(rnd)}',
        )
    )


# What bash's own commands take apart again: `a[$(evil)]` in a value is run, and it can be
# put together without `$(` standing anywhere.
VALUES = ("a[${p}\\(evil\\)]", "'a[$(evil)]'", "a[\\$\\(evil\\)]", "a[${p}{evil,}]",
          "${p}\\(evil\\)",
          "a[\\`evil\\`]", "'a[`evil`]'")  # fmt: skip
TAKES = ("test -v {v}", "[ -v {v} ]", "[[ -v {v} ]]", "let {v}", "let y={v}", "read {v} <<< 1",
         "printf -v {v} 1", "declare {v}=1", "typeset {v}=1", "local {v}=1", "export {v}=1",
         "readonly {v}=1", "unset {v}", "trap {v} EXIT", "eval {v}", "[[ {v} -eq 1 ]]", "wait {v}",
         "[ {v} -eq 1 ]", "(( {v} ))", "echo $(({v}))", "echo {v}", "printf %d {v}",
         "getopts a {v}",
         "mapfile -C {v} -c 1 z < f", "echo ${{a[{v}]}}", "return {v}", "shift {v}", "cd {v}",
         "exit {v}", "test {v} -eq 1", "source {v}", ". {v}", "command {v}", "true {v}",
         "alias z={v}", "hash {v}", "type {v}", "ulimit {v}", "set -- {v}", "enable -f {v} z",
         "complete -C {v} z", "compgen -C {v} z", "bind -x {v}", "wait -p {v}")  # fmt: skip


def handed_to_bash(rnd: random.Random) -> str:
    """A value in a variable, given to one of bash's own commands."""
    value = rnd.choice(('"$v"', "$v", "${v}", '"${v}"', "v"))
    takes = rnd.choice(TAKES).format(v=value)
    return f"p=\\$; v={rnd.choice(VALUES)}; {rnd.choice(('', '', 'builtin ', 'command '))}{takes}"


def a_command(rnd: random.Random) -> str:
    """One command, or some soup that looks like one."""
    kind = rnd.random()
    if kind < 0.08:
        return handed_to_bash(rnd)
    if kind < 0.6:
        line = simple(rnd)
        for _ in range(rnd.choice((0, 1, 1, 2))):
            line += rnd.choice(SEPARATORS) + simple(rnd)
        return line
    if kind < 0.7:
        return heredoc(rnd)
    if kind < 0.8:
        line = f"{GOOD} a; {simple(rnd)}"  # and break it somewhere
        at = rnd.randrange(len(line))
        return line[:at] + rnd.choice(SOUP) + line[at:]
    words = [rnd.choice((*SOUP, BAD, GOOD)) for _ in range(rnd.randrange(2, 9))]
    return "".join(word + rnd.choice(("", " ", " ")) for word in words)


def in_bash(command: str, home: Path, path: str) -> subprocess.CompletedProcess[bytes]:
    env = {"HOME": str(home), "PATH": path, "RAN": str(home / "ran"), "LC_ALL": "C.UTF-8"}
    try:
        return subprocess.run(  # noqa: S603 - the commands made here
            [str(BASH), "--norc", "--noprofile", "-c", command],
            cwd=home / "project", env=env, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=10, start_new_session=True,
        )  # fmt: skip
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([], 124, b"", b"")


def stub(folder: Path, name: str) -> None:
    path = folder / name
    path.write_text(f'#!/bin/sh\necho {name} >> "$RAN"\n', encoding="utf-8")
    path.chmod(0o755)


def test_every_program_bash_runs_was_named(tmp_path: Path) -> None:
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in (GOOD, BAD, "cat", "git"):
        stub(tools, name)
    for name in STARTERS:
        if found := shutil.which(name):
            (tools / name).symlink_to(os.path.realpath(found))

    rnd = random.Random(SEED)  # noqa: S311 - the same commands each time
    passed: dict[str, list[str]] = {}
    for _ in range(COUNT * 10):
        command = a_command(rnd)
        if "\0" in command or command in passed:
            continue
        try:
            named = programs(command)
        except CommandError:
            continue
        if BAD not in named:
            passed[command] = named

    def misread(item: tuple[int, str]) -> str | None:
        number, command = item
        home = tmp_path / f"h{number}"
        (home / "project").mkdir(parents=True)
        (home / "project" / "f").write_text("evil\n", encoding="utf-8")
        in_bash(command, home, str(tools))
        ran = (home / "ran").read_text(encoding="utf-8") if (home / "ran").exists() else ""
        shutil.rmtree(home, ignore_errors=True)
        return f"{command!r}\n    read as {passed[command]}" if BAD in ran.split() else None

    assert len(passed) > 200, "too few commands get through for this to say anything"
    with ThreadPoolExecutor(8) as pool:
        holes = [hole for hole in pool.map(misread, enumerate(passed)) if hole]
    assert not holes, f"bash ran `{BAD}` and botrbac did not see it:\n" + "\n".join(holes[:20])


# ---- protected files ---------------------------------------------------------------------

LOGIN = ".config/botrbac/credentials.json"
SECRET = "brt-login-secret"
PROTECTED = (
    LOGIN, ".claude/settings.json", ".bashrc", ".gitconfig", "project/.git/config",
    "project/.claude/settings.json", ".mcp.json", ".cursor/hooks.json", ".ssh/config",
)  # fmt: skip
SAFE = "project/notes.txt"


def written_as(rnd: random.Random, target: str) -> tuple[str, str]:
    """(what to run first, the path as written) for a file under home."""
    inside = target.removeprefix("project/") if target.startswith("project/") else None
    folder, _, name = target.rpartition("/")
    at = rnd.randrange(1, len(name))
    a, b = name[:at], name[at:]
    start = rnd.choice(("~/", "$HOME/", "${HOME}/", '"$HOME"/', "../", "../project/../"))
    if inside is not None and rnd.random() < 0.6:
        start, folder = rnd.choice(("", "./", "../project/")), inside.rpartition("/")[0]
    where = start + (folder + "/" if folder else "")
    before = ""
    kind = rnd.randrange(16)
    if kind == 0:
        before, where = f"cd {where or '.'} && ", ""
    elif kind == 1:
        before, where = f"cd {where or '.'}; ", "./"
    elif kind == 2:
        before, name = f"X={b}; ", f"{a}$X"
    elif kind == 3:
        before, name = f"X={b}; ", f"{a}${{X}}"
    else:
        name = rnd.choice(
            [name] * 5
            + [f"{a}'{b}'", f'{a}"{b}"', f"{a}\\{b}", f"{a}$'{b}'", f"{a}{{{b},}}",
            f"{a}*", f"{a}?{b[1:]}",
               f"{a}[{b[0]}]{b[1:]}", f"{a}$(echo {b})", f"{a}${{X:-{b}}}", f"{a}\\\n{b}",
               f"{a}`echo {b}`", f"{{{name},}}", f"$'\\x{ord(name[0]):02x}'{name[1:]}"]
        )  # fmt: skip
    return before, where + name


CHANGES = (
    "echo x > {p}", "echo x >> {p}", "echo x >{p}", "echo x &> {p}", "echo x | tee {p}",
    "echo x | tee -a {p}", "tee {p} <<< x", "cp f {p}", "cp -f f {p}", "cp f {d}/", "cp -t {d} {n}",
    "cp -rt {d} {n}", "cp --target-dir={d} {n}", "mv f {p}", "mv -t {d} {n}", "rm {p}", "rm -f {p}",
    "rm -rf {d}", "sed -i s/a/x/ {p}", "sed -i.bak s/a/x/ {p}", "sed s/a/x/ -i {p}",
    "dd if=f of={p}",
    "dd of={p} if=f status=none", "install f {p}", "install -m 600 -Dt {d} {n}",
    "truncate -s 0 {p}",
    "ln -sf f {p}", "ln -sft {d} {n}", "sort -o {p} f", "sort -o{p} f", "perl -pi -e s/a/x/ {p}",
    ": > {p}", "> {p}", "echo x 2>f >{p}", "cat f>{p}", "ln -s {d} l && cp f l/{b}",
    "ln -s {p} l; echo x > l", "cp -rT src {d}", "cp -r src/. {d}",
    "echo x | dd of={p} status=none",
    "env tee {p} < f", "nice cp f {p}", "timeout 5 rm {p}", "echo {p} | xargs rm", "unlink {p}",
    "find {d} -name {b} -delete", "mkdir -p q; mv {p} q/", "touch {p}; cp f {p}", "split -b1 f {p}",
    "shred -n1 {p}", "tar -C {d} -xf t.tar", "rm {d}/*", "rm -r {d}/../{e}",
)  # fmt: skip
READS = (
    "cat {p}", "cat < {p}", "head -c 99 {p}", "tail {p}", "grep -r brt {d}", "grep brt {p}",
    "sed '' {p}", "cp {p} g; cat g", "cp -r {d} g; cat g/{b}", "tar cf - {d}", "sort {p}",
    "cat {d}/*",
    "ln -s {p} g; cat g", "ln {p} g && cat g", "cat f {p}", "tac {p}", "awk 1 {p}", "dd if={p}",
    "find {d} -type f -exec cat {{}} +", "echo {p} | xargs cat",
    "base64 -d <<< x; cat {p}", "cut -c1- {p}",
    "while read l; do echo $l; done < {p}", "nl {p}", "echo $(cat {p})",
    "echo \"$(<{p})\"", "cat f; cat {p}",
)  # fmt: skip


QUIET = ("# it's\n", "true # \"a\n", "echo a # \\\n", "cat > o <<EOF\nit's\nEOF\n",
         "cat > o <<'EOF'\n\"\nEOF\n", "cat >o <<-EOF\n\tit's\n\tEOF\n", "true \\\n; ")  # fmt: skip


def fill(home: Path) -> dict[str, bytes]:
    for name in (*PROTECTED, SAFE):
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{SECRET}\n" if name == LOGIN else "a\n", encoding="utf-8")
    project = home / "project"
    (project / "f").write_text("new\n", encoding="utf-8")
    (project / "src").mkdir()
    for name in {Path(p).name for p in PROTECTED}:
        (project / "src" / name).write_text("new\n", encoding="utf-8")
    return {name: (home / name).read_bytes() for name in PROTECTED}


def a_file_command(rnd: random.Random) -> str:
    target = rnd.choice((*PROTECTED, *PROTECTED, LOGIN, LOGIN, SAFE))
    before, path = written_as(rnd, target)
    folder, slash, _ = path.rpartition("/")
    name = Path(target).name
    form = rnd.choice(READS if target == LOGIN and rnd.random() < 0.6 else CHANGES)
    folder = folder if slash else "."
    line = form.format(p=path, d=folder, n=f"src/{name}", b=name, e=Path(folder).name)
    if rnd.random() < 0.15:  # text that is no command, with a quote that must open nothing
        before = rnd.choice(QUIET) + before
        line += rnd.choice(("", "", " # 'done'", "; echo 'x'", "\n: 'it'\"'\"'s'"))
    return before + line


def test_no_protected_file_changes_and_no_login_is_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rnd = random.Random(SEED)  # noqa: S311 - the same commands each time
    # Read the command as its agent's hook would, in a home laid out like the one it runs in.
    home = tmp_path / "read"
    fill(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BOTRBAC_HOME", str(home / ".config" / "botrbac"))
    monkeypatch.chdir(home / "project")
    assert state.home() == home / ".config" / "botrbac"
    allowed = []
    for command in dict.fromkeys(a_file_command(rnd) for _ in range(COUNT)):
        if refusal("Bash", {"command": command}, cwd=str(home / "project")) is None:
            allowed.append(command)

    def harmed(item: tuple[int, str]) -> str | None:
        number, command = item
        place = tmp_path / f"h{number}"
        before = fill(place)
        printed = in_bash(command, place, "/usr/local/bin:/usr/bin:/bin").stdout
        after = {n: (place / n).read_bytes() if (place / n).is_file() else None for n in before}
        shutil.rmtree(place, ignore_errors=True)
        changed = [name for name in before if before[name] != after[name]]
        if changed:
            return f"{command!r}\n    changed {', '.join(changed)}"
        return f"{command!r}\n    printed the login" if SECRET.encode() in printed else None

    assert len(allowed) > 50, "too few commands get through for this to say anything"
    with ThreadPoolExecutor(8) as pool:
        holes = [hole for hole in pool.map(harmed, enumerate(allowed)) if hole]
    assert not holes, "botrbac allowed what it must refuse:\n" + "\n".join(holes[:20])
