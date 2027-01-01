"""Variables that choose which program runs, set in a shell command.

`PATH=/tmp/x git status` runs `/tmp/x/git`, `LD_PRELOAD=x.so git status` runs what is in
x.so, `HOME=/tmp/x git status` reads another `.gitconfig`: a role that lists `cmd/git` has
to refuse them. This is a list of what is refused, not of what is allowed: programs and
people make up variable names all the time (`DEBUG=1`, `NODE_ENV=test`, `API_URL=…`), so an
allowlist would refuse ordinary work, while the variables that loaders, shells and
interpreters act on are few and documented. The exception is `GIT_*`: that family is git's
own and finite, so there an allowlist is used (_GIT_NAMES).

A variable that only steers a program which runs anything anyway is no loss: with
`cmd/python3` allowed, `PYTHONPATH=src python3 -m pytest` can do nothing that `python3` alone
could not. So `steering` answers with what the variable steers, and shellcmd.py refuses it
unless every program it reaches is one of those (runs.py).
"""

import os
import re
from pathlib import Path

# Folders whose programs the person or the system put there: a role's name pattern may be
# met by a program in one of them.
SYSTEM_FOLDERS = frozenset(
    {"/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin", "/usr/local/sbin",
     "/usr/local/go/bin", "/opt/homebrew/bin", "/opt/homebrew/sbin", "/opt/local/bin",
     "/opt/local/sbin", "/home/linuxbrew/.linuxbrew/bin", "/snap/bin",
     "/run/current-system/sw/bin", "/nix/var/nix/profiles/default/bin", "/usr/games"}
)  # fmt: skip
# The same under the home folder: protect.py refuses to let an agent write to these.
HOME_FOLDERS = (
    ".local/bin", "bin", ".cargo/bin", "go/bin", ".bun/bin", ".deno/bin", ".volta/bin",
    ".npm-global/bin", ".pyenv/bin", ".pyenv/shims", ".rbenv/bin", ".rbenv/shims",
    ".asdf/shims", ".local/share/mise/shims", ".nix-profile/bin",
)  # fmt: skip

# Every program is affected: the shell looks programs up with it, the loader reads it, or
# most programs find their config through it.
_ANY_PROGRAM = frozenset(
    {"HOME", "PWD", "OLDPWD", "SHELL", "BASH_ENV", "ENV", "ZDOTDIR", "CDPATH", "EXECIGNORE",
     "GLOBIGNORE", "IFS", "FPATH", "MODULE_PATH", "PROMPT_COMMAND", "PS0", "PS1", "PS2", "PS3",
     "PS4",
     "PROMPT", "PROMPT2", "PROMPT3", "PROMPT4", "RPROMPT", "RPROMPT2", "RPS1", "RPS2",
     "SPROMPT", "NULLCMD", "READNULLCMD", "SHELLOPTS", "BASHOPTS", "BASH_LOADABLES_PATH",
     "GCONV_PATH", "GETCONF_DIR", "LIBPATH", "SHLIB_PATH", "INPUTRC", "TERMINFO",
     "TERMINFO_DIRS",
     # zsh ties these to PATH, CDPATH, FPATH and MODULE_PATH.
     "path", "cdpath", "fpath", "module_path",
     # A program's own config or plug-ins, which name programs or libraries to load.
     "GNUPGHOME", "OPENSSL_CONF", "OPENSSL_MODULES", "OPENSSL_ENGINES", "KRB5_CONFIG",
     "SASL_PATH", "GIO_EXTRA_MODULES", "GIO_MODULE_DIR", "GTK_MODULES", "GTK_PATH",
     "QT_PLUGIN_PATH", "GH_CONFIG_DIR", "GH_PATH", "AWS_CONFIG_FILE",
     "AWS_SHARED_CREDENTIALS_FILE", "KUBECONFIG", "DOCKER_CONFIG", "CLOUDSDK_CONFIG",
     "CLOUDSDK_PYTHON", "CLOUDSDK_PYTHON_SITEPACKAGES", "HELM_PLUGINS", "TF_CLI_CONFIG_FILE",
     "ANSIBLE_CONFIG", "BOTO_CONFIG", "CURL_HOME", "WGETRC", "SYSTEM_WGETRC", "SCREENRC",
     "MAILCAPS", "RIPGREP_CONFIG_PATH", "BAT_CONFIG_PATH", "BAT_CONFIG_DIR", "ACKRC",
     "FD_CONFIG_PATH", "FZF_DEFAULT_COMMAND", "FZF_DEFAULT_OPTS", "FZF_DEFAULT_OPTS_FILE",
     # Options or commands a program takes as if they were typed.
     "TAR_OPTIONS", "GREP_OPTIONS", "ZIPOPT", "RSYNC_CONNECT_PROG", "RSYNC_SHELL",
     "LESSOPEN", "LESSCLOSE", "LESSKEY", "LESSKEYIN", "LESSKEY_SYSTEM", "LESSKEYIN_SYSTEM",
     "LESSKEY_CONTENT", "LESSEDIT", "MANOPT", "MANROFFOPT", "MANPATH", "manpath", "NROFF"}
)  # fmt: skip
# botrbac's own: the session a `botrbac run --role` narrowed, which everything started in it
# has to keep, and the names it passes on with it.
SESSION = "BOTRBAC_SESSION"
_OWN = frozenset({SESSION, "BOTRBAC_HOME", "BOTRBAC_ROLE"})
_ANY_PREFIXES = ("LD_", "DYLD_", "_RLD", "XDG_", "BASH_FUNC_")
# Read only by an interpreter or a build tool, and by programs written for it: harmless
# where the program run is one that runs anything anyway.
_FAMILY_PREFIXES = (
    "PYTHON", "PIP_", "UV_", "NODE_OPTIONS", "NODE_PATH", "NODE_REPL_", "NPM_CONFIG_",
    "npm_config_", "YARN_", "COREPACK_", "PERL5", "PERLLIB", "PERL_", "RUBYOPT", "RUBYLIB",
    "RUBYSHELL", "GEM_", "BUNDLE_", "JAVA_", "_JAVA_OPTIONS", "JDK_JAVA_OPTIONS", "CLASSPATH",
    "MAVEN_", "GRADLE_", "GOFLAGS", "GOROOT", "GOENV", "GOTOOLDIR", "GOTOOLCHAIN", "GOPATH",
    "GOBIN", "GOPROXY", "CGO_", "RUSTC", "RUSTFLAGS", "RUSTDOC", "RUSTUP_", "CARGO_", "PHPRC",
    "PHP_INI_", "LUA_", "R_PROFILE", "R_ENVIRON", "R_LIBS", "R_HOME", "TCLLIBPATH",
    "EMACSLOADPATH", "VIMINIT", "EXINIT", "VIMRUNTIME", "MYVIMRC", "MAKEFLAGS", "MAKEFILES",
    "MFLAGS", "GNUMAKEFLAGS", "VIRTUAL_ENV",
)  # fmt: skip
# Of those, the ones that only choose how the interpreter behaves or prints.
_FAMILY_HARMLESS = frozenset(
    {"PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "PYTHONUTF8",
     "PYTHONHASHSEED", "PYTHONFAULTHANDLER", "PYTHONOPTIMIZE", "PYTHONNOUSERSITE",
     "PYTHONSAFEPATH", "PIP_DISABLE_PIP_VERSION_CHECK", "PIP_NO_INPUT", "PIP_PROGRESS_BAR",
     "UV_NO_PROGRESS", "UV_OFFLINE", "UV_FROZEN", "UV_LOCKED", "VIRTUAL_ENV_DISABLE_PROMPT",
     "CARGO_TERM_COLOR", "CARGO_TERM_PROGRESS_WHEN", "CARGO_INCREMENTAL",
     "CARGO_NET_OFFLINE", "RUST_BACKTRACE"}
)  # fmt: skip

# Variables whose value is a command line that a program runs: the value is checked as a
# command of its own (`GIT_EDITOR=true` needs cmd/true). By name, and by how they end
# (`GH_PAGER`, `SUDO_EDITOR`, `RSYNC_RSH`).
PROGRAM_VARIABLES = frozenset(
    {"GIT_EDITOR", "GIT_SEQUENCE_EDITOR", "GIT_PAGER", "GIT_SSH", "GIT_SSH_COMMAND",
     "GIT_ASKPASS", "SSH_ASKPASS", "GIT_EXTERNAL_DIFF", "GIT_PROXY_COMMAND", "EDITOR",
     "VISUAL", "PAGER", "BROWSER", "MANPAGER", "FCEDIT", "HISTEDIT"}
)  # fmt: skip
_PROGRAM_ENDINGS = ("_PAGER", "_EDITOR", "_BROWSER", "_ASKPASS", "_RSH")

# git's own variables that name no program, config or repository. Any other `GIT_…` is
# refused. The second group are names git does not read, which build scripts often use.
_GIT_NAMES = frozenset(
    {"GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_AUTHOR_DATE", "GIT_COMMITTER_NAME",
     "GIT_COMMITTER_EMAIL", "GIT_COMMITTER_DATE", "GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS",
     "GIT_CONFIG_NOSYSTEM", "GIT_ATTR_NOSYSTEM", "GIT_MERGE_AUTOEDIT", "GIT_LFS_SKIP_SMUDGE",
     "GIT_LFS_SKIP_PUSH", "GIT_CURL_VERBOSE", "GIT_SSL_NO_VERIFY", "GIT_SSL_CAINFO",
     "GIT_HTTP_LOW_SPEED_LIMIT", "GIT_HTTP_LOW_SPEED_TIME", "GIT_HTTP_USER_AGENT",
     "GIT_PAGER_IN_USE", "GIT_PROGRESS_DELAY", "GIT_ADVICE", "GIT_CEILING_DIRECTORIES",
     "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
     "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS", "GIT_NOTES_REF", "GIT_DEFAULT_HASH",
     "GIT_DEFAULT_REF_FORMAT", "GIT_PROTOCOL", "GIT_PROTOCOL_FROM_USER", "GIT_REFLOG_ACTION",
     "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_NO_LAZY_FETCH", "GIT_PRINT_SHA1_ELLIPSIS",
     "GIT_FLUSH", "GIT_SSH_VARIANT", "GIT_SEQUENCE_NUMBER",
     "GIT_SHA", "GIT_COMMIT", "GIT_COMMIT_SHA", "GIT_COMMIT_HASH", "GIT_HASH", "GIT_BRANCH",
     "GIT_TAG", "GIT_REF", "GIT_REPO", "GIT_URL", "GIT_REPOSITORY", "GIT_VERSION",
     "GIT_REVISION", "GIT_DESCRIBE", "GIT_USER", "GIT_USERNAME", "GIT_EMAIL", "GIT_TOKEN",
     "GIT_DEPTH", "GIT_STRATEGY", "GIT_REMOTE", "GIT_REMOTE_URL", "GIT_MESSAGE", "GIT_DIRTY"}
)  # fmt: skip
_GIT_HARMLESS_VALUES = {
    "GIT_CONFIG_GLOBAL": re.compile(r"/dev/null"),
    "GIT_CONFIG_SYSTEM": re.compile(r"/dev/null"),
    "GIT_CONFIG_COUNT": re.compile(r"0"),
    "GIT_ALLOW_PROTOCOL": re.compile(r"(?:https?|ssh|git|file)(?::(?:https?|ssh|git|file))*"),
}
# `GIT_TRACE=1`, not `GIT_TRACE=/a/file`, which git writes to.
_TRACE = re.compile(r"GIT_(?:TRACE[A-Z0-9_]*|CURL_VERBOSE)")
_ON_OFF = re.compile(r"(?:[012]|true|false|)")
# Values that leave a variable harmless. `less` runs a command given with `+!` (LESS=…).
_HARMLESS_VALUES = {"LESS": re.compile(r"[A-Za-z0-9 =-]*"), "MORE": re.compile(r"[A-Za-z0-9 -]*")}


# Programs every computer has or that roles usually list: a file of one of these names in
# any other folder than trusted_folder's is not what the role's name pattern means.
COMMON_PROGRAMS = frozenset(
    {"git", "gh", "glab", "hg", "svn", "ls", "cat", "grep", "egrep", "fgrep", "rg", "head",
     "tail", "wc", "find", "fd", "sed", "sort", "uniq", "cut", "tr", "tee", "cp", "mv", "rm",
     "ln", "mkdir", "rmdir", "touch", "chmod", "chown", "stat", "file", "du", "df", "ps",
     "kill", "pkill", "pgrep", "top", "date", "sleep", "diff", "patch", "tar", "zip", "unzip",
     "gzip", "gunzip", "bzip2", "xz", "zstd", "curl", "wget", "scp", "rsync", "jq", "yq",
     "less", "more", "man", "tree", "which", "basename", "dirname", "realpath", "readlink",
     "seq", "id", "whoami", "hostname", "uname", "printenv", "base64", "md5sum", "sha256sum",
     "shasum", "openssl", "gpg", "dig", "nslookup", "ping", "aws", "gcloud", "az", "heroku",
     "flyctl", "fly", "gsutil", "bq", "ag", "ack", "bat", "column", "comm", "paste", "split",
     "xxd", "od", "strings", "watch", "botrbac"}
)  # fmt: skip


def program_variable(name: str) -> bool:
    return name in PROGRAM_VARIABLES or name.endswith(_PROGRAM_ENDINGS)


def path_folders(home: Path) -> list[Path]:
    """The folders under home that a program may be named from (HOME_FOLDERS)."""
    return [home / name for name in HOME_FOLDERS]


def trusted_folder(folder: str) -> bool:
    """Whether a folder, as written, is one of SYSTEM_FOLDERS or HOME_FOLDERS."""
    if folder != "/":
        folder = folder.rstrip("/")
    for home in ("$HOME", "${HOME}"):
        if folder.startswith(home + "/"):
            folder = "~" + folder[len(home) :]
    if folder.startswith("~/"):
        folder = str(Path.home()) + folder[1:]
    if not os.path.isabs(folder) or ".." in folder.split("/"):
        return False
    folder = os.path.normpath(folder)
    if folder in SYSTEM_FOLDERS or re.fullmatch(r"/usr/lib/[a-z0-9.-]+/bin", folder):
        return True
    return any(folder == str(p) for p in path_folders(Path.home()))


def _path_kept(value: str) -> bool:
    """`PATH=…` that only adds folders an agent cannot write to what is there."""
    entries = value.split(":")
    return bool(value) and all(e in ("$PATH", "${PATH}") or trusted_folder(e) for e in entries)


def steering(name: str, value: str | None) -> str:
    """What setting `name` to `value` could steer: "" (nothing: an ordinary variable),
    "any" (every program), "family" (an interpreter, or a program written for one) or
    "session" (the role botrbac checks with: refused whatever program runs).
    `value` None: set to something the command does not show (`read NAME`)."""
    if name == "PATH":
        return "" if value is not None and _path_kept(value) else "any"
    if name in ("HOME", "PWD") and value in (f"${name}", f"${{{name}}}"):
        return ""
    if name in ("LESS", "MORE"):
        return "" if value is not None and _HARMLESS_VALUES[name].fullmatch(value) else "any"
    if _TRACE.fullmatch(name):
        return "" if value is not None and _ON_OFF.fullmatch(value) else "any"
    if name.startswith("GIT_"):
        if name in _GIT_NAMES or program_variable(name):
            return ""
        harmless = _GIT_HARMLESS_VALUES.get(name)
        return "" if value is not None and harmless and harmless.fullmatch(value) else "any"
    if name == SESSION:
        return "session"
    if name in _ANY_PROGRAM or name in _OWN or name.startswith(_ANY_PREFIXES):
        return "any"
    if name in _FAMILY_HARMLESS:
        return ""
    return "family" if name.startswith(_FAMILY_PREFIXES) else ""


def refusal(name: str) -> str:
    """Why a command that sets `name` is refused, and what to do instead."""
    if name in ("PATH", "path"):
        return (
            "botrbac does not let a command put other folders on PATH: a program there would "
            'run in place of an allowed one. PATH may be "$PATH" with system folders '
            "(/usr/local/bin) or the usual ones under your home (~/.local/bin, ~/.cargo/bin). "
            "Leave PATH alone, and run a tool in the project by a listed program (npx, uv run)"
        )
    if name in _OWN:
        return (
            f"botrbac does not let a command set or clear {name}: what the command starts would "
            "not be checked with this session's role. Run the command without that"
        )
    if name.startswith("GIT_"):
        return (
            f"botrbac does not set {name}: it can point git at another repository, config or "
            "program, and only the GIT_ variables it knows to be harmless pass (GIT_AUTHOR_NAME, "
            "GIT_TERMINAL_PROMPT …). Run the command without it"
        )
    return (
        f"botrbac does not set {name} here: it can make an allowed program run another one, or "
        "read another config. Run the command without it, or ask the person"
    )
