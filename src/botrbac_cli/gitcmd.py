"""git, read closely: under a role that lists `cmd/git`, git must not run other programs.

git runs whatever its command line, its config and its environment name, and new ways
appear with new versions. So this works from allowlists, not from a list of known tricks:

- its commands (_GIT_COMMANDS): the everyday ones and the plumbing that only touches the
  repository. A command that runs a program it is given (_GIT_NEVER) is refused. Any other
  name is a program of its own (`git lfs` runs `git-lfs`) or an alias, so the role must
  list it as `cmd/git-<name>`.
- its own options before the command (_GIT_VALUE_OPTIONS, _GIT_PLAIN_OPTIONS).
- the settings `-c`, `--config-env`, `clone -c` and `git config` may set
  (setting_allowed): those known not to name a program, a config file or a place to work.
- its environment (envvars.py): the `GIT_*` names known to be harmless.

The options of an allowed command are the one denylist, since git has thousands: those that
name a program (_GIT_RUNS), however far they are written out. A test asks the installed git
for every option of every allowed command and fails on one that sounds like a program and
is not listed here or there.

git also takes config and hooks from the repository it is run in. The agent cannot write a
`.git` folder's config or hooks (protect.py), but it can lay out a bare repository as
ordinary files; `planted` finds one.
"""

import os
import re
import stat
from pathlib import Path

from .shelltypes import SPLITTABLE, CommandError, Token, Values, option

# Commands that read or change the repository and run no program they are handed.
_GIT_COMMANDS = frozenset(
    {"add", "am", "annotate", "apply", "archive", "bisect", "blame", "branch", "bundle",
     "cat-file", "check-attr", "check-ignore", "check-mailmap", "check-ref-format", "checkout",
     "checkout-index", "cherry", "cherry-pick", "clean", "clone", "column", "commit",
     "commit-graph", "commit-tree", "config", "count-objects", "describe", "diff",
     "diff-files", "diff-index", "diff-tree", "fetch", "fmt-merge-msg", "for-each-ref",
     "format-patch", "fsck", "gc", "grep", "hash-object", "help", "index-pack", "init",
     "init-db", "interpret-trailers", "log", "ls-files", "ls-remote", "ls-tree", "mailinfo",
     "mailsplit", "merge", "merge-base", "merge-file", "merge-tree", "mktag", "mktree",
     "multi-pack-index", "mv", "name-rev", "notes", "pack-objects", "pack-refs", "patch-id",
     "prune", "prune-packed", "pull", "push", "range-diff", "read-tree", "rebase", "reflog",
     "refs", "remote", "repack", "replace", "request-pull", "rerere", "reset", "restore",
     "rev-list", "rev-parse", "revert", "rm", "shortlog", "show", "show-branch",
     "show-index", "show-ref", "sparse-checkout", "stage", "stash", "status", "stripspace",
     "submodule", "switch", "symbolic-ref", "tag", "unpack-file", "unpack-objects",
     "update-index", "update-ref", "update-server-info", "var", "verify-commit",
     "verify-pack", "verify-tag", "version", "whatchanged", "worktree", "write-tree"}
)  # fmt: skip
# Commands that exist to run a program, a transport or a server, or that open an outside
# tool: refused whatever the role lists, since a pattern such as `cmd/git*` would allow
# them by accident.
_GIT_NEVER = frozenset(
    {"filter-branch", "difftool", "mergetool", "remote-ext", "remote-fd", "shell", "hook",
     "fetch-pack", "send-pack", "upload-pack", "receive-pack", "upload-archive", "daemon",
     "send-email", "imap-send", "instaweb", "web--browse", "gui", "citool", "gitk",
     "credential", "credential-cache", "credential-store", "merge-index", "merge-one-file",
     "for-each-repo", "maintenance", "quiltimport", "http-backend", "http-fetch",
     "http-push", "fast-import"}
)  # fmt: skip
# git's own options before the command: those that take the next word as their value,
# and those that take none. Any other option is refused, since botrbac cannot read it.
_GIT_VALUE_OPTIONS = frozenset(
    {"-C", "-c", "--config-env", "--git-dir", "--work-tree", "--namespace", "--super-prefix",
     "--attr-source"}
)  # fmt: skip
_GIT_PLAIN_OPTIONS = frozenset(
    {"-p", "--paginate", "-P", "--no-pager", "--no-replace-objects", "--no-lazy-fetch",
     "--no-optional-locks", "--no-advice", "--literal-pathspecs", "--glob-pathspecs",
     "--noglob-pathspecs", "--icase-pathspecs", "--version", "-v", "--help", "-h",
     "--html-path", "--man-path", "--info-path", "--exec-path"}
)  # fmt: skip
# Options that point git at another repository or set of programs: what is there (a
# bare repository the agent wrote anywhere, with its own config and hooks) runs.
_GIT_REDIRECTS = frozenset({"--git-dir", "--work-tree", "--bare", "--exec-path", "--super-prefix"})
# Options that name a program for git to run, by command. `--ext-diff` and `--textconv`
# (_GIT_DRIVERS) only switch on programs the config names, and are refused everywhere else.
_GIT_RUNS = {
    "archive": ("--exec",),
    # A `.git` that points at a folder of ordinary files, which can hold any config and hooks.
    "clone": ("-u", "--upload-pack", "--template", "--separate-git-dir"),
    "fetch": ("--upload-pack",),
    "grep": ("-O", "--open-files-in-pager"),
    "init": ("--template", "--separate-git-dir"),
    "init-db": ("--template", "--separate-git-dir"),
    "ls-remote": ("--upload-pack", "--exec"),
    "pull": ("--upload-pack",),
    "push": ("--receive-pack", "--exec"),
    "rebase": ("-x", "--exec"),
}
_GIT_DRIVERS = ("--ext-diff", "--textconv")
# Commands whose options never reach another program: what follows them can be text (a
# message, a search), so words are not read as options there.
_GIT_TEXT = frozenset({"commit", "tag", "notes", "stash", "branch", "grep"})
# Their short options that take a value, which ends a run of short flags (`-ccore.x=y`).
_GIT_SHORT_VALUES = {"rebase": "sXCx", "grep": "efABCmO", "clone": "obucj"}
# `merge -s NAME` runs `git-merge-NAME` for a name git does not know.
_GIT_STRATEGIES = frozenset({"ort", "recursive", "resolve", "octopus", "ours", "subtree"})
_GIT_MERGES = {"merge": "smSFX", "pull": "sXSo", "rebase": "sXCx", "cherry-pick": "mSX",
               "revert": "mSX"}  # fmt: skip
# Commands with subcommands, one of which runs a program: only the others are allowed.
_GIT_SUBCOMMANDS = {
    "bisect": frozenset({"start", "good", "bad", "new", "old", "skip", "reset", "log",
                         "replay", "next", "terms", "help"}),
    "submodule": frozenset({"status", "init", "update", "add", "sync", "deinit", "summary",
                            "set-url", "set-branch", "absorbgitdirs"}),
}  # fmt: skip
_GIT_ARCHIVES = frozenset({"tar", "zip", "tgz", "tar.gz"})
# Commands that take a repository's address. `ext::cmd` runs cmd, and any `name::…` runs
# `git-remote-name`.
_GIT_ADDRESSED = frozenset(
    {"archive", "bundle", "clone", "config", "fetch", "ls-remote", "pull", "push", "remote",
     "request-pull", "submodule"}
)  # fmt: skip
_HELPER_ADDRESS = re.compile(r"(?:^|[=.])[A-Za-z0-9][A-Za-z0-9+.-]*::")
# Commands xargs may not hand more words to: the words can be any option.
_GIT_FED_REFUSED = frozenset(
    {*_GIT_RUNS, *_GIT_SUBCOMMANDS, *_GIT_MERGES, "config", "remote", "help"}
)

# ---- settings ------------------------------------------------------------------------

# Settings known not to name a program, a config file or another place to work, as
# (section, last part of the key), lower case as git compares them. "*" is every key of
# the section. A section or key that is missing here is refused, never trusted.
_GIT_SETTINGS: dict[str, frozenset[str]] = {
    **dict.fromkeys(
        ("user", "author", "committer", "color", "column", "advice", "push", "fetch",
         "log", "status", "tag", "stash", "blame", "notes", "gc", "pack", "repack", "feature",
         "index", "checkout", "am", "apply", "rerere", "transfer", "i18n", "versionsort",
         "worktree", "mailmap", "showbranch", "grep", "clean", "reset", "switch", "add", "clone",
         "format"),
        frozenset({"*"}),
    ),
    "branch": frozenset({"autosetupmerge", "autosetuprebase", "sort", "merge", "remote",
                         "pushremote", "rebase", "description"}),
    "commit": frozenset({"gpgsign", "cleanup", "status", "verbose", "template"}),
    "core": frozenset({
        "abbrev", "autocrlf", "bigfilethreshold", "checkstat", "commentchar", "commentstring",
        "commitgraph", "compression", "eol", "excludesfile", "filemode", "fscache", "fsync",
        "fsyncmethod", "ignorecase", "logallrefupdates", "longpaths", "loosecompression",
        "multipackindex", "precomposeunicode", "preloadindex", "quotepath", "safecrlf",
        "sparsecheckout", "sparsecheckoutcone", "splitindex", "symlinks", "trustctime",
        "untrackedcache", "warnambiguousrefs", "whitespace",
    }),
    "diff": frozenset({
        "algorithm", "autorefreshindex", "colormoved", "colormovedws", "context", "dstprefix",
        "ignoresubmodules", "indentheuristic", "interhunkcontext", "mnemonicprefix", "noprefix",
        "orderfile", "relative", "renamelimit", "renames", "srcprefix", "statgraphwidth",
        "statnamewidth", "submodule", "suppressblankempty", "wordregex", "wserrorhighlight",
        "xfuncname", "binary", "dirstat",
    }),
    "http": frozenset({
        "extraheader", "followredirects", "lowspeedlimit", "lowspeedtime", "maxrequests",
        "postbuffer", "proxy", "sslcainfo", "sslverify", "sslversion", "useragent", "version",
    }),
    "init": frozenset({"defaultbranch", "defaultobjectformat", "defaultrefformat"}),
    "interactive": frozenset({"singlekey"}),
    "lfs": frozenset({"concurrenttransfers", "fetchexclude", "fetchinclude", "locksverify",
                      "skipdownloaderrors"}),
    "merge": frozenset({
        "autostash", "branchdesc", "conflictstyle", "defaulttoupstream", "directoryrenames",
        "ff", "log", "renamelimit", "renames", "renormalize", "stat", "suppressdest",
        "verbosity", "verifysignatures",
    }),
    "protocol": frozenset({"version"}),
    "pull": frozenset({"ff", "rebase"}),
    # Not `instructionformat`: a `%n` in it starts a line of the todo list, such as `exec x`.
    "rebase": frozenset({"abbreviatecommands", "autosquash", "autostash", "backend", "forkpoint",
                         "missingcommitscheck", "rebasemerges", "stat", "updaterefs"}),
    "remote": frozenset({"fetch", "mirror", "partialclonefilter", "promisor", "prune",
                         "prunetags", "push", "pushdefault", "pushurl", "skipdefaultupdate",
                         "skipfetchall", "tagopt", "url"}),
    "submodule": frozenset({"active", "branch", "fetchjobs", "fetchrecursesubmodules",
                            "ignore", "path", "propagatebranches", "recurse", "shallow",
                            "url"}),
    "url": frozenset({"insteadof", "pushinsteadof"}),
}  # fmt: skip
# Keys outside that list whose value can also switch the program off, or name one that
# only prints. Each value here comes with the program it runs, if any.
_EDITORS = {"": "", ":": "", "true": "true"}
_PAGERS = {"": "", "cat": "cat", "false": ""}
_HARMLESS_VALUES = {
    "core.editor": _EDITORS,
    "sequence.editor": _EDITORS,
    "core.pager": _PAGERS,
    "core.fsmonitor": {"false": ""},
    "core.hookspath": {"/dev/null": ""},
    "credential.helper": {"": ""},
    "diff.external": {"": ""},
    "gpg.format": {"ssh": "", "openpgp": "", "x509": ""},
    "help.autocorrect": {"0": "", "never": "", "false": ""},
}


# What git itself writes into a new repository's config, besides those.
_GIT_OWN_SETTINGS = frozenset(
    {"core.bare", "core.repositoryformatversion", "core.sharedrepository",
     "extensions.objectformat", "extensions.refstorage", "extensions.partialclone"}
)  # fmt: skip


def setting_allowed(key: str) -> bool:
    """Whether a config key is one of _GIT_SETTINGS (`branch.main.remote` is branch,
    remote)."""
    parts = key.strip().lower().split(".")
    if len(parts) < 2 or _HELPER_ADDRESS.search(key):
        return False
    if parts[0] == "protocol":
        return parts == ["protocol", "version"]  # not `protocol.ext.allow`
    if parts[0] == "tar" or re.search(r"[\s$`]", parts[0] + parts[-1]):
        return False
    allowed = _GIT_SETTINGS.get(parts[0], frozenset())
    return "*" in allowed or parts[-1] in allowed


def _setting(where: str, key: str, value: str | None) -> list[str]:
    """Refuses a setting that is not known to be harmless. Returns the programs its
    value runs (`core.pager=cat`)."""
    if value is not None and _HELPER_ADDRESS.search("=" + value):
        raise _helper_refusal()
    if setting_allowed(key):
        return []
    name = key.strip().lower()
    values = _PAGERS if name.startswith("pager.") else _HARMLESS_VALUES.get(name, {})
    if value is not None and value in values:
        return [values[value]] if values[value] else []
    raise CommandError(
        f"botrbac does not let git set {key[:80] or 'that'} ({where}): only settings it knows "
        "to be harmless pass, since many settings name a program for git to run. Leave it "
        "out, or ask the person to set it"
    )


def _helper_refusal() -> CommandError:
    return CommandError(
        "botrbac does not run git with an address such as ext::… or name::…: git runs a "
        "program for it. Use an https://, ssh://, file:// or user@host: address, or a path"
    )


# Config sections, and section.key pairs (the last part of the key), that name a program
# for git to run, a file of config to read, or another place to work. protect.py refuses to
# let an agent write one with `git config`, under every role; so this is the narrower list,
# of what is known to be harmful. A role that lists programs uses _GIT_SETTINGS instead.
_GIT_SECTIONS = frozenset(
    {"alias", "include", "includeif", "filter", "credential", "difftool", "mergetool",
     "sendemail", "browser", "man", "guitool", "trailer", "protocol", "gpg", "pager",
     "instaweb", "uploadpack", "safe", "hook", "tar"}
)  # fmt: skip
_GIT_KEYS = frozenset(
    {("core", "fsmonitor"), ("core", "sshcommand"), ("core", "pager"), ("core", "editor"),
     ("core", "hookspath"), ("core", "askpass"), ("core", "gitproxy"), ("core", "worktree"),
     ("core", "alternaterefscommand"), ("diff", "external"), ("diff", "command"),
     ("diff", "textconv"), ("diff", "tool"), ("diff", "guitool"), ("merge", "driver"),
     ("merge", "tool"), ("merge", "guitool"), ("sequence", "editor"),
     ("rebase", "instructionformat"),
     ("interactive", "difffilter"), ("remote", "uploadpack"), ("remote", "receivepack"),
     ("remote", "vcs"), ("init", "templatedir"), ("web", "browser"), ("help", "browser"),
     ("submodule", "update"), ("imap", "tunnel"), ("lfs", "path"), ("lfs", "clean"),
     ("lfs", "smudge")}
)  # fmt: skip


def git_key_runs_program(key: str) -> bool:
    """Whether a git config key names a program, a config file or a place to work
    (_GIT_SECTIONS, _GIT_KEYS). `core.fsmonitor`, `alias.x`, `diff.tool.textconv`."""
    parts = key.strip().lower().split(".")
    return parts[0] in _GIT_SECTIONS or (parts[0], parts[-1]) in _GIT_KEYS


def git_command(words: list[str]) -> int | None:
    """The index of git's command (`status` in `git -C x -c a=b status`) among the words
    after `git`, or None when there is none."""
    i = 0
    while i < len(words):
        word = words[i]
        if not word.startswith("-") or word == "-":
            return i
        i += 2 if word in _GIT_VALUE_OPTIONS else 1
    return None


# `git config` forms that only read or take settings out.
# Options that make `git config` read or remove, wherever they stand.
_GIT_CONFIG_READS = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color",
     "--get-colorbool", "-l", "--list", "--unset", "--unset-all", "--remove-section"}
)  # fmt: skip
# The same as subcommands (git 2.46+): only as the first word that is not an option. Later,
# git reads such a word as a value pattern and writes anyway (`git config alias.x '!cmd' get`).
_GIT_CONFIG_READ_COMMANDS = frozenset({"get", "list", "unset", "remove-section"})
_GIT_CONFIG_VALUES = frozenset(
    {"-f", "--file", "--blob", "--type", "--default", "--comment", "--value", "-t"}
)


def _config_written(words: list[str]) -> list[str]:
    """The words of `git config …` that could be the key it writes: [] when it only reads
    or removes, ["--edit"] for an editor over the whole file."""
    plain, options, skip = [], [], False
    for word in words:
        if skip:
            skip = False
        elif word in _GIT_CONFIG_VALUES:
            skip = True
        elif word.startswith("-"):
            options.append(word)
        else:
            plain.append(word)
    if plain[:1] == ["edit"] or any(
        w == "-e" or (len(w) > 2 and "--edit".startswith(w)) for w in options
    ):
        return ["--edit"]
    if any(w in _GIT_CONFIG_READS or w.startswith("--get") for w in options):
        return []
    if plain[:1] and plain[0] in _GIT_CONFIG_READ_COMMANDS:
        return []
    if plain[:1] == ["rename-section"]:
        return plain[2:3]
    if "--rename-section" in options:
        return plain[1:2]
    if plain[:1] != ["set"] and len(plain) < 2 and not {"--add", "--replace-all"} & set(words):
        return []  # `git config core.pager`: a key alone is read, not written
    return [w for w in plain if w != "set"]


def git_config_writes(words: list[str]) -> list[str]:
    """The settings `git config …` would write that name a program (git_key_runs_program),
    given the words after `config`. `-e` (an editor over the whole file) counts as one."""
    written = _config_written(words)
    if written == ["--edit"]:
        return ["git config --edit"]
    return [f"git config {w}" for w in written if git_key_runs_program(w)]


def _git_config(rest: list[Token], values: Values) -> list[str]:
    """`git config` under a role that lists programs: what it writes must be a setting
    known to be harmless."""
    if any(values.could_be_option(t) for t in rest):
        raise CommandError(
            "botrbac does not run git config with a variable or a glob for a word: write it out"
        )
    words = [t.text for t in rest]
    written = _config_written(words)
    if not written:
        return []
    if written == ["--edit"]:
        raise _git_refuse("config --edit (an editor over every setting)")
    # The key is the first word; `rename-section` gives a section (`branch.x`).
    if "rename-section" in words or "--rename-section" in words:
        return _setting("git config", written[0] + ".name", None)
    return _setting("git config", written[0], " ".join(written[1:2]))


# ---- a repository laid out as ordinary files -----------------------------------------


def is_git_folder(folder: Path) -> bool:
    """A repository's own folder under any name (`site.git`, `git init --bare x`), by what
    git itself looks for: HEAD, objects/ and refs/."""
    try:
        return (
            os.path.lexists(folder / "HEAD")
            and (folder / "objects").is_dir()
            and (folder / "refs").is_dir()
        )
    except OSError:
        return False


def _harmful_config(path: Path) -> str:
    """The first setting in a repository's config file that is not known to be harmless,
    or "" (also when there is no file). A file that cannot be read counts as harmful."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ""
    except OSError:
        return "a file botrbac cannot read"
    section = ""
    for line in text.replace("\\\n", " ").splitlines():
        line = line.strip()
        while line.startswith("["):
            head = re.match(r'\[\s*([^\s"\]]+)(?:\s+"((?:[^"\\]|\\.)*)")?\s*\]', line)
            if head is None:
                return "a section botrbac cannot read"
            section = head[1] + (f".{head[2]}" if head[2] is not None else "")
            line = line[head.end() :].strip()
        if not line or line[0] in "#;":
            continue
        key = f"{section}.{line.partition('=')[0].strip()}"
        if not setting_allowed(key) and key.lower() not in _GIT_OWN_SETTINGS:
            return key[:80]
    return ""


def planted(folder: Path) -> str:
    """Why the repository git would find from `folder` could run a program the role does
    not allow, or "". Only a repository whose files lie outside a `.git` folder: those
    are the ones an agent can write (protect.py guards `.git`, and git itself never checks
    out a file called `.git`)."""
    try:
        start = Path(os.path.realpath(folder))
    except (OSError, ValueError):
        return ""
    for place in (start, *start.parents):
        inner = place / ".git"
        if inner.is_file() or is_git_folder(inner):
            return ""  # git takes this one, and never the folder around it
        if not is_git_folder(place):
            continue
        if place.name == ".git":
            return ""
        setting = _harmful_config(place / "config")
        if setting:
            return f"its config sets {setting}"
        try:
            hooks = list(os.scandir(place / "hooks"))
        except OSError:
            hooks = []
        for hook in hooks:
            try:
                runs = bool(hook.stat().st_mode & 0o111) and not stat.S_ISDIR(hook.stat().st_mode)
            except OSError:
                runs = True
            if runs and not hook.name.endswith(".sample"):
                return f"it has the hook {hook.name[:60]}"
        if os.path.lexists(place / "commondir"):
            return "it takes its config from another folder"
        return ""
    return ""


def _remote_folders(folder: Path) -> list[str]:
    """The paths of remotes set up in the repository `folder` is in."""
    for place in (folder, *folder.parents):
        path = place / ".git" / "config"
        if path.is_file():
            try:
                text = path.read_text(encoding="utf-8", errors="replace")[:200_000]
            except OSError:
                return []
            return [
                m[1].strip().strip('"')
                for m in re.finditer(r"(?im)^\s*(?:push)?url\s*=\s*(.+)$", text)
            ]
    return []


def _address(token: Token, values: Values) -> str:
    """A word that may be a repository's address, with its variables written out."""
    text = token.text
    for home in ("$HOME", "${HOME}"):
        text = str(Path.home()) + text[len(home) :] if text.startswith(home + "/") else text
    for here in ("$PWD/", "${PWD}/"):
        text = "./" + text[len(here) :] if text.startswith(here) else text
    if "$" in text and "$" in token.exposed:
        written = values.text(token)
        # `https://$TOKEN@host/x` and `HEAD:$BRANCH` name no folder here.
        if written is None and ":" not in text.split("$", 1)[0]:
            raise CommandError(
                "botrbac cannot tell which repository a variable names, and git runs what a "
                "repository's config and hooks name: write the path out"
            )
        text = written or text
    elif re.search(r"[*?\[{]", token.unquoted) and "@{" not in text and ":" not in text:
        raise CommandError("botrbac does not run git with a pattern for a repository's path")
    return text


def check_places(folder: Path | None, words: list[Token], values: Values) -> None:
    """Refuses git in, or against, a repository laid out as ordinary files that brings
    its own programs (see planted). `folder`: where the command line has got to by `cd`
    and `git -C`, or None when only the shell knows."""
    texts = [t.text for t in words]
    at = git_command(texts)
    if at is None:
        return
    for i in range(at):
        if texts[i] == "-C" and i + 1 < len(texts):
            folder = step(folder, words[i + 1], values)
    if folder is None:
        raise CommandError(
            "botrbac cannot tell which folder git runs in, and git runs what a repository's "
            "config and hooks name: write the folder out, or run cd on its own first"
        )
    places = [("the repository in this folder", folder)]
    if texts[at] in ("push", "fetch", "pull", "clone", "ls-remote", "remote", "submodule"):
        named = [_address(t, values) for t in words[at + 1 :] if not t.text.startswith("-")]
        for text in [*named, *_remote_folders(folder)][:100]:
            local = text.removeprefix("file://")
            path = folder / os.path.expanduser(local)
            if ":" not in local.split("/", 1)[0] and path.is_dir():
                places.append((f"the repository {text[:80]}", path))
    for what, place in places:
        why = planted(place)
        if why:
            raise CommandError(
                f"botrbac does not run git with {what}: it is laid out as ordinary files, "
                f"which an agent can write, and {why}, which can run a program the role does "
                "not allow. Ask the person to run it"
            )


def step(folder: Path | None, target: Token | None, values: Values) -> Path | None:
    """Where `cd TARGET` (or `git -C TARGET`) goes from `folder`; None when only the shell
    knows."""
    if target is None:
        return Path.home()
    text = target.text
    for home in ("$HOME", "${HOME}"):
        if text == home or text.startswith(home + "/"):
            text = str(Path.home()) + text[len(home) :]
    if "$" in text:
        written = values.text(target)
        if written is None:
            return None
        text = written
    elif re.search(r"[*?\[\]{}]", target.unquoted):
        return None
    if text == "-":
        return None
    if target.unquoted[:1] == "~":
        text = os.path.expanduser(text)
    if os.path.isabs(text):
        return Path(text)
    return None if folder is None else folder / text


# ---- one git command -----------------------------------------------------------------


def _git_refuse(what: str) -> CommandError:
    return CommandError(
        f"botrbac does not run git with {what}: it makes git run a program the role does not allow"
    )


def _global_options(words: list[Token], fed: str) -> list[str]:
    """git's own options before the command. Returns the programs its settings run."""
    texts = [t.text for t in words]
    found: list[str] = []
    i = 0
    while i < len(words):
        token, word = words[i], texts[i]
        name, eq, value = word.partition("=")
        if SPLITTABLE.search(token.unquoted):
            raise _git_refuse("an option the shell can split or expand")
        if fed and fed in word:
            raise _git_refuse("an option filled in by xargs")
        i += 1
        if word in _GIT_VALUE_OPTIONS:
            given = words[i] if i < len(words) else None
            value = given.text if given else ""
            if given is not None and SPLITTABLE.search(given.unquoted):
                raise _git_refuse(f"{word} and a value the shell can split or expand")
            if fed and fed in value:
                raise _git_refuse("an option filled in by xargs")
            i += 1
        if name in _GIT_REDIRECTS and (eq or name not in _GIT_PLAIN_OPTIONS):
            raise CommandError(
                f"botrbac does not run git with {name} under a role that lists programs: "
                "another repository or work tree brings its own config and hooks, which can "
                "run a program the role does not allow. Use cd or git -C instead"
            )
        if name == "-c":
            key, has_value, setting = value.partition("=")
            found += _setting("-c", key, setting if has_value else None)
        elif name == "--config-env":
            key, _, _variable = value.partition("=")
            if value.count("=") != 1:
                raise _git_refuse("--config-env in a form botrbac does not read")
            found += _setting("--config-env", key, None)
        elif name not in _GIT_VALUE_OPTIONS and word not in _GIT_PLAIN_OPTIONS:
            raise CommandError(f"botrbac cannot read the git option {name!r}")
    return found


def _strategy(sub: str, rest: list[Token], values: Values) -> list[str]:
    """`merge -s NAME`: a strategy git does not know is a program, `git-merge-NAME`."""
    for k, token in enumerate(rest):
        found, inline = option(token.text, ("-s", "--strategy"), _GIT_MERGES[sub])
        if sub in ("cherry-pick", "revert") and found == "-s":
            continue  # --signoff there
        if not found or token.text.startswith("--strategy-"):
            continue
        given = inline or (rest[k + 1].text if k + 1 < len(rest) else "")
        if given in _GIT_STRATEGIES or not given:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]+", given) or values.could_be_option(token):
            raise _git_refuse(f"{sub} -s and a strategy botrbac cannot read")
        return [f"git-merge-{given}"]
    return []


def _clone_settings(rest: list[Token]) -> list[str]:
    found: list[str] = []
    for k, token in enumerate(rest):
        name, pair = option(token.text, ("-c", "--config"), _GIT_SHORT_VALUES["clone"])
        if not name:
            continue
        if not pair:
            pair = rest[k + 1].text if k + 1 < len(rest) else ""
            if k + 1 < len(rest) and SPLITTABLE.search(rest[k + 1].unquoted):
                raise _git_refuse("clone -c and a value the shell can split or expand")
        key, has_value, value = pair.partition("=")
        found += _setting(f"clone {name}", key, value if has_value else None)
    return found


def git_programs(words: list[Token], fed: str, marker: str, values: Values) -> list[str]:
    """Checks the words after `git` and returns the programs it runs besides itself:
    `git-lfs` for `git lfs`, `cat` for `-c core.pager=cat`. Raises CommandError for a
    git command told to run a program any other way.

    `fed`: how xargs adds words ("end", or "replace" for -I, whose `marker` it fills in)."""
    texts = [t.text for t in words]
    at = git_command(texts)
    replaced = marker if fed == "replace" else ""
    found = _global_options(words[: len(words) if at is None else at], replaced)
    if at is None:
        if fed:
            raise _git_refuse("its command given by xargs")
        return found
    name, rest = words[at], words[at + 1 :]
    if (
        "$" in name.exposed
        or SPLITTABLE.search(name.unquoted)
        or (replaced and replaced in name.text)
    ):
        raise CommandError("botrbac cannot tell which git command this runs")
    sub = name.text
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", sub):
        # `git x/y` runs the file `git-x/y` under the working folder.
        raise CommandError("botrbac cannot tell which git command this runs")
    if sub in _GIT_NEVER or "--" in sub:
        raise _git_refuse(sub)
    if fed and (sub in _GIT_FED_REFUSED or sub not in _GIT_COMMANDS):
        raise _git_refuse(f"xargs adding words to git {sub}")
    if sub not in _GIT_COMMANDS:
        return [*found, f"git-{sub}"]  # its own program (git-lfs), or an alias
    if sub in _GIT_ADDRESSED and any(_HELPER_ADDRESS.search(t.text) for t in rest):
        raise _helper_refusal()
    if sub in _GIT_SUBCOMMANDS:
        found += _subcommand(sub, rest)
    if sub == "config":
        return found + _git_config(rest, values)
    runs = _GIT_RUNS.get(sub, ())
    steered = bool(runs) or sub in _GIT_SUBCOMMANDS or sub in _GIT_MERGES
    if steered and values.an_option_could_hide(rest):
        raise CommandError(
            f"botrbac does not run git {sub} with a variable, glob or brace that could turn "
            "into an option: git can be told to run a program by one. Write it out, put -- "
            "before it, or start a glob with ./"
        )
    letters = _GIT_SHORT_VALUES.get(sub, "")
    refused = runs if sub in _GIT_TEXT else (*runs, *_GIT_DRIVERS)
    # Every word, also after `--`: that can be the value of the option before it
    # (`git fetch -o -- --upload-pack=x`).
    for token in rest:
        word = token.text
        name_given, inline = option(word, refused, letters)
        # `git grep -O` alone opens the person's own pager: only a command given is refused.
        if name_given and not (name_given in ("-O", "--open-files-in-pager") and not inline):
            raise _git_refuse(f"{sub} {name_given}")
    if sub == "clone":
        found += _clone_settings(rest)
    if sub in _GIT_MERGES:
        found += _strategy(sub, rest, values)
    if sub == "archive":
        _archive(rest)
    if sub == "help" and any(option(t.text, ("-w", "--web", "-i", "--info"), "")[0] for t in rest):
        raise _git_refuse("help in a browser or info viewer")
    return found


def _subcommand(sub: str, rest: list[Token]) -> list[str]:
    first = next((t.text for t in rest if not t.text.startswith("-")), None)
    runs = {"bisect": "run", "submodule": "foreach"}[sub]
    if first is not None and first not in _GIT_SUBCOMMANDS[sub]:
        raise _git_refuse(f"{sub} {first[:40]}")
    if any(t.text == runs for t in rest):
        raise _git_refuse(f"{sub} {runs}")
    return []


def _archive(rest: list[Token]) -> None:
    for k, token in enumerate(rest):
        word = token.text
        if word.startswith("--fo") and "--format".startswith(word.partition("=")[0]):
            value = word.partition("=")[2] or (rest[k + 1].text if k + 1 < len(rest) else "")
            if value not in _GIT_ARCHIVES:
                raise _git_refuse(f"archive --format={value[:40]} (a format its config defines)")
