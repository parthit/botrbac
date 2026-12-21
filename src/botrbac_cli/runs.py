"""Programs that run anything by design: allowing one allows everything.

A role that lists `cmd/python3` or `cmd/npm` limits which names a command may use, not what
the computer ends up running. That is often what the person wants, but they should know, so
`botrbac doctor`, `botrbac roles` and the role page say it. No imports: the website uses it.
"""

import re

_SCRIPTS = "runs any code it is given"
_BUILDS = "runs the commands in the project's files, which an agent can edit"
_SHELL = "runs any command"
_REASONS: dict[str, str] = {
    **dict.fromkeys(
        ("sh", "bash", "zsh", "dash", "ksh", "fish", "ash", "pwsh", "powershell", "cmd", "eval",
         "source", ".", "ssh", "sftp", "parallel", "watch", "entr", "script", "expect", "tmux",
         "screen", "at", "batch", "crontab", "systemctl", "launchctl", "osascript", "open",
         "xdg-open", "nc", "ncat", "socat", "su", "docker", "podman", "nerdctl", "vagrant",
         "ansible", "ansible-playbook", "gdb", "lldb", "strace", "ltrace", "direnv", "nix",
         "nix-shell", "codex", "claude", "gemini", "cursor-agent"),
        _SHELL,
    ),
    **dict.fromkeys(
        ("node", "deno", "bun", "bunx", "ts-node", "tsx", "python", "pypy", "ipython", "jupyter",
         "ruby", "irb", "perl", "php", "lua", "luajit", "Rscript", "R", "julia", "java",
         "jshell", "groovy", "scala", "tclsh", "wish", "awk", "gawk", "mawk", "nawk", "vim",
         "vi", "view", "ex", "ed", "nvim", "emacs", "sqlite3", "psql", "mysql", "gcc", "cc",
         "clang", "rustc", "sbcl", "guile", "racket", "ghci", "runghc", "erl", "elixir", "iex"),
        _SCRIPTS,
    ),
    **dict.fromkeys(
        ("npm", "npx", "yarn", "pnpm", "pnpx", "corepack", "turbo", "nx", "gulp", "grunt", "jest",
         "vitest", "webpack", "vite", "pip", "pipx", "uv", "uvx", "poetry", "pdm", "hatch", "tox",
         "nox", "pytest", "pre-commit", "conda", "mamba", "bundle", "rake", "gem", "rspec",
         "composer", "make", "gmake", "cmake", "ninja", "meson", "just", "task", "bazel",
         "bazelisk", "buck", "go", "cargo", "mvn", "mvnw", "gradle", "gradlew", "ant", "sbt",
         "dotnet", "msbuild", "xcodebuild", "swift", "mix", "rebar3", "cabal", "stack", "brew",
         "terraform", "tofu", "helm", "kubectl", "pulumi", "serverless", "vercel", "act",
         "docker-compose", "latexmk", "pdflatex"),
        _BUILDS,
    ),
}  # fmt: skip
# `python3`, `python3.12`, `pip3`, `ruby3.2`, `perl5.36`, `lua5.4`, `clang-17`.
_VERSIONED = re.compile(r"(python|pypy|pip|ruby|perl|php|lua|gcc|clang|node)-?[0-9][0-9.]*")


def runs_anything(program: str) -> str:
    """Why allowing this program allows anything, or ""."""
    match = _VERSIONED.fullmatch(program)
    return _REASONS.get(match[1] if match else program, "")


def names() -> list[str]:
    """Every program above, for the role page's own check as names are typed."""
    return sorted(_REASONS)


def open_ended(patterns: list[str]) -> list[str]:
    """What in a role's `cmd/` patterns lets the shell run anything: the programs named
    outright, and a pattern (`cmd/*`, `cmd/py*`) that covers one."""
    out = []
    for pattern in patterns:
        server, _, name = pattern.partition("/")
        if server != "cmd":
            continue
        if name.endswith("*"):
            if any(known.startswith(name[:-1]) for known in _REASONS):
                out.append(name)
        elif runs_anything(name):
            out.append(name)
    return list(dict.fromkeys(out))
