#!/bin/sh
# Bot RBAC Terminal: install botrbac, connect this computer to {{ server }}, and add the
# Bot RBAC gateway to one agent. Read it first: {{ server }}/terminal/install.sh
#
#   curl -fsSL {{ server }}/terminal/install.sh | sh -s -- --agent claude-code
#
# Agents: claude-code (default), cursor, codex, gemini. Never uses sudo. Safe to run
# again: it moves botrbac to the version this site names (PINNED below) and skips steps
# that are already done.
#
# It installs botrbac with uv or pipx. If neither is there, it first installs uv with
# Astral's installer (curl -LsSf https://astral.sh/uv/install.sh | sh) and says so first.
#
# It also adds the agent's pre-tool hook, so the agent's own tools (its shell, file edits)
# follow this computer's role too. --no-hook leaves that out; `botrbac hooks remove <agent>
# --user` undoes it later.
set -eu

SERVER='{{ server }}'
# What gets installed. PINNED is the exact version (a git commit or tag) this site asks
# for, normally the one it runs itself. Empty: the site named none, and the newest code on
# the repository's default branch is installed.
# PYPI is empty unless this site turned it on (TERMINAL_INSTALL_FROM_PYPI) and PINNED is a
# release tag of the upstream repository: then it is that release on PyPI (botrbac==X.Y.Z),
# tried first, with SOURCE (the same tag, from git) installed if PyPI does not have it.
SOURCE='{{ source }}'
PINNED='{{ ref }}'
PYPI='{{ pypi }}'
# Before 0.2.0 the package was named scoped-drive-mcp (the command was always botrbac).
OLD_NAME='scoped-drive-mcp'

say() { printf '%s\n' "$*"; }
step() { printf '\n==> %s\n' "$*"; }
run() { printf '    $ %s\n' "$*"; "$@" </dev/null; }
fail() { printf 'botrbac install failed: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# install_one uv|pipx <old install present: yes|no> <what to install>
install_one() {
  if [ "$1" = pipx ]; then
    run pipx install --force "$3"
  elif [ "$2" = yes ]; then
    # --force: the botrbac command there now belongs to the old package.
    run uv tool install --upgrade --force "$3"
  else
    run uv tool install --upgrade "$3"
  fi
}

# install_with uv|pipx: install botrbac, from PyPI when this version is a release there,
# and from the repository otherwise or when PyPI does not have it.
#
# An install from before 0.2.0 is listed under the old package name and owns the botrbac
# command. The new package is put in over it first and only then is the old one taken out,
# so a failed install leaves the botrbac already there untouched.
install_with() {
  tool=$1
  old=no
  if [ "$tool" = uv ]; then
    uv tool list </dev/null 2>/dev/null | grep -q "^$OLD_NAME " && old=yes
  else
    pipx list --short </dev/null 2>/dev/null | grep -q "^$OLD_NAME " && old=yes
  fi
  if [ "$old" = yes ]; then
    say "Found an install under the old package name ($OLD_NAME); moving it to botrbac."
  fi
  installed=$SOURCE
  if [ -z "$PYPI" ]; then
    install_one "$tool" "$old" "$SOURCE" || fail "$tool could not install botrbac"
  elif install_one "$tool" "$old" "$PYPI"; then
    installed=$PYPI
  else
    say "PyPI does not have $PYPI (or could not be reached), so this installs the same"
    say "version from $SOURCE instead."
    install_one "$tool" "$old" "$SOURCE" || fail "$tool could not install botrbac"
  fi
  if [ "$old" = yes ] && [ "$tool" = uv ]; then
    remove_old_uv_tool "$installed"
  elif [ "$old" = yes ]; then
    run pipx uninstall "$OLD_NAME" || fail "could not remove the old $OLD_NAME install"
  fi
}

# uv deletes the botrbac command together with the old package, although by now the command
# is the new package's. An agent's hook whose command is missing lets every call through in
# most agents, so the command must not stay gone: a copy is kept beside it and put back as
# soon as uv has finished (and if this script is stopped in between). That needs no network.
# The install that follows only lets uv record the command as its own again; the command
# works whether or not that succeeds.
KEEP=''
LAUNCHER=''
restore_launcher() {
  [ -n "$KEEP" ] || return 0
  if [ -e "$LAUNCHER" ] || [ -L "$LAUNCHER" ]; then
    rm -f "$KEEP"
  else
    mv -f "$KEEP" "$LAUNCHER"
  fi
  KEEP=''
}

remove_old_uv_tool() {
  bin_dir=$(uv tool dir --bin </dev/null 2>/dev/null) || bin_dir=''
  LAUNCHER="$bin_dir/botrbac"
  if [ -z "$bin_dir" ] || [ ! -e "$LAUNCHER" ]; then
    LAUNCHER=$(command -v botrbac) || fail "botrbac was installed but is not on PATH"
  fi
  trap restore_launcher EXIT
  trap 'exit 130' INT TERM HUP
  KEEP="$LAUNCHER.keep.$$"
  # -P: uv's command is a link into the new package, and is kept as that link.
  if ! cp -P "$LAUNCHER" "$KEEP"; then
    KEEP=''
    say "Could not keep a copy of $LAUNCHER, so the old $OLD_NAME package was left in place."
    say "botrbac works. Do not uninstall $OLD_NAME by hand; run this again instead."
    return 0
  fi
  removed=yes
  run uv tool uninstall "$OLD_NAME" || removed=no
  restore_launcher
  [ -x "$LAUNCHER" ] || fail "the botrbac command is missing after removing $OLD_NAME; run this again"
  if [ "$removed" = no ]; then
    say "Could not remove the old $OLD_NAME package; it is still listed. botrbac works."
  elif ! run uv tool install --upgrade "$1"; then
    say "uv could not check the new install again (no network?). The botrbac command is in"
    say "place and works; run this again later."
  fi
}

main() {
  agent=claude-code
  hook=yes
  while [ $# -gt 0 ]; do
    case "$1" in
      --agent) [ $# -ge 2 ] || fail "--agent needs a value"; agent=$2; shift 2 ;;
      --agent=*) agent=${1#--agent=}; shift ;;
      --no-hook) hook=no; shift ;;
      -h|--help)
        say "usage: sh install.sh [--agent claude-code|cursor|codex|gemini] [--no-hook]"
        return 0 ;;
      *) fail "unknown option: $1" ;;
    esac
  done
  case "$agent" in
    claude-code) agent_name="Claude Code" ;;
    cursor) agent_name="Cursor" ;;
    codex) agent_name="Codex" ;;
    gemini) agent_name="Gemini CLI" ;;
    *) fail "unknown agent '$agent' (use claude-code, cursor, codex or gemini)" ;;
  esac
  PATH="$HOME/.local/bin:$PATH"
  export PATH

  step "Install botrbac"
  if [ -n "$PYPI" ]; then
    say "Installs the botrbac command from PyPI ($PYPI), or the same version from"
    say "$SOURCE if PyPI does not have it,"
  else
    say "Installs the botrbac command from $SOURCE"
  fi
  say "into your user account (~/.local/bin), using uv or pipx."
  if [ -n "$PINNED" ]; then
    say "Version: $PINNED, the one $SERVER asks for. Running this again later moves"
    say "botrbac to whatever version the site asks for then."
  else
    say "Note: $SERVER does not name a version, so this installs the newest code on that"
    say "repository's default branch, whatever it is right now."
  fi
  if have uv; then
    install_with uv
  elif have pipx; then
    install_with pipx
  else
    have curl || fail "neither uv nor pipx is installed, and curl is needed to install uv"
    say "Neither uv nor pipx is installed, so this installs uv first:"
    say "    what:  uv, the Python package manager by Astral (https://docs.astral.sh/uv/)"
    say "    from:  https://astral.sh/uv/install.sh (Astral's own installer, run with sh)"
    say "    where: ~/.local/bin, for your user only (it never uses sudo)"
    say "    (With uv or pipx already installed, this script uses that and installs nothing else.)"
    printf '    $ %s\n' "curl -LsSf https://astral.sh/uv/install.sh | sh"
    # Fetched whole first: piped straight into sh, a failed download would run as an empty
    # script and look like success.
    uv_installer=$(curl -LsSf https://astral.sh/uv/install.sh </dev/null) ||
      fail "could not download uv's installer from https://astral.sh/uv/install.sh"
    printf '%s\n' "$uv_installer" | sh || fail "could not install uv"
    PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
    export PATH
    have uv || fail "uv was installed but is not on PATH; open a new shell and run this again"
    install_with uv
  fi
  have botrbac || fail "botrbac was installed but is not on PATH (try: uv tool update-shell)"
  botrbac=$(command -v botrbac)

  step "Connect this computer to $SERVER"
  # `botrbac status` succeeds whenever this computer is logged in anywhere, so check that
  # the server it names is this one.
  logged_in=no
  if status_out=$("$botrbac" status </dev/null 2>/dev/null); then
    current=$(printf '%s\n' "$status_out" | sed -n 's/^Server:[[:space:]]*//p' | head -n 1)
    current=${current%/}
    if [ "$current" = "${SERVER%/}" ]; then
      logged_in=yes
    elif [ -n "$current" ]; then
      say "This computer is logged in to $current, not $SERVER; logging in to $SERVER instead."
    fi
  fi
  if [ "$logged_in" = yes ]; then
    say "Already logged in. (To connect again: $botrbac login --server $SERVER)"
  else
    say "Open the link below in your browser and approve the code. This waits for you."
    run "$botrbac" login --server "$SERVER" || fail "login did not complete"
  fi

  step "Add Bot RBAC to $agent_name"
  if [ "$agent" = claude-code ]; then
    # Name botrbac's folder, so the gateway never follows a BOTRBAC_HOME set later.
    home_dir="${BOTRBAC_HOME:-$HOME/.config/botrbac}"
    if ! have claude; then
      say "Claude Code (claude) is not installed here, so this was skipped. Once it is, run:"
      say "    claude mcp add --scope user botrbac -- $botrbac --home $home_dir gateway"
    elif claude mcp get botrbac </dev/null >/dev/null 2>&1; then
      say "Claude Code already has a server called botrbac; left as it is."
    else
      run claude mcp add --scope user botrbac -- "$botrbac" --home "$home_dir" gateway \
        || fail "claude mcp add did not work"
    fi
  else
    run "$botrbac" add-gateway --agent "$agent" || fail "could not add the gateway"
  fi

  if [ "$hook" = yes ]; then
    step "Let the role cover $agent_name's own tools (shell, file edits)"
    run "$botrbac" hooks install "$agent" --user --allow-unguarded \
      || fail "could not add the $agent_name hook"
    say "Undo any time: $botrbac hooks remove $agent --user"
    if [ "$agent" = codex ]; then
      say "Codex runs a new hook only once you trust it: open Codex and run /hooks."
    fi
  fi

  step "Check"
  run "$botrbac" doctor || say "(doctor lists what to look at above; the setup itself is done)"

  say ""
  say "Done. Restart $agent_name to load Bot RBAC."
  if [ "$hook" = yes ]; then
    say "This computer's role now decides what $agent_name may do, including running commands"
    say "and editing files. A new computer starts as Look only: $agent_name can read but not"
    say "change anything until you give it a wider role at $SERVER/terminal"
  else
    say "Your computers and their roles: $SERVER/terminal"
  fi
}

# Everything runs from here, so a download cut short runs nothing.
main "$@"
