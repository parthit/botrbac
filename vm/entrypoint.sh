#!/bin/sh
# Runs as root in the sandbox: mount the rules-checked filesystem, then start the agent
# without any privileges. Prototype; see src/botrbac_cli/sandbox/vm.py.
set -eu

: "${BOTRBAC_RULES:?BOTRBAC_RULES names the rules file}"
host_uid="${BOTRBAC_HOST_UID:-1000}"
host_gid="${BOTRBAC_HOST_GID:-1000}"
agent_uid="$(id -u agent)"
agent_gid="$(id -g agent)"

chmod 700 /srv
# The agent's list of recent refusals: root's folder, readable by all, outside /work.
denials=/run/botrbac/denials
mkdir -p /run/botrbac
chown root:root /run/botrbac
chmod 755 /run/botrbac

# --- clone mode (botrbac vm run --clone): the agent works on a copy -------------------------
# /srv/raw is read-only; root copies what the rules show into /srv/work and serves that.
fs_root=/srv/raw
if [ "${BOTRBAC_CLONE:-}" = "1" ]; then
  botrbac vm clone-prepare --src /srv/raw --work /srv/work --state /srv/clone \
    --rules "$BOTRBAC_RULES" || exit 1
  fs_root=/srv/work
  # Ctrl-C (from the terminal, to every process here) is for the agent. Without a trap this
  # shell would exit after it and never write the patch; a trap that runs a command is reset
  # to the default in the agent, so the agent still gets it.
  trap ':' INT
fi
# --- end clone mode ---------------------------------------------------------------------------

# Marked files (marks.py): what a read of one does depends on the network this run has. With
# the proxy, the filesystem tells it first and waits; with no network there is nothing to
# narrow; with an open one the read is refused.
network="${BOTRBAC_NETWORK:-open}"
case "$network" in
  rules|learn) marks_network="proxy" ;;
  none) marks_network="none" ;;
  *) marks_network="open" ;;
esac
# Where the agent's hook says a tool call began or ended (calls.py); only the agent's user
# may write to it.
calls=/run/botrbac/calls.sock

botrbac vm fs --root "$fs_root" --mountpoint /work --rules "$BOTRBAC_RULES" \
  --audit /srv/audit/fs-audit.jsonl --owner "$host_uid:$host_gid" \
  --present-as "$agent_uid:$agent_gid" --denials "$denials" \
  ${BOTRBAC_MARKS:+--marks "$BOTRBAC_MARKS/marks.jsonl"} \
  --marks-network "$marks_network" --marks-socket /srv/egress/marks.sock \
  --calls "$calls" --net-audit /srv/audit/net-audit.jsonl 2>>/srv/audit/fs.log &
fs_pid=$!

# Wait for the mount (up to 10 s).
i=0
until mountpoint -q /work; do
  i=$((i + 1))
  if [ "$i" -gt 100 ] || ! kill -0 "$fs_pid" 2>/dev/null; then
    echo "botrbac: the sandbox filesystem did not start; see the audit folder's fs.log" >&2
    exit 1
  fi
  sleep 0.1
done

# `--network rules` / `learn`: a proxy in this namespace, the agent in one holding only loopback
# (see src/botrbac_cli/sandbox/egress.py). `vm isolate` makes that namespace as root, hands its
# listening socket to the proxy, checks there is no direct route out, then starts the agent.
isolate=""
net_pid=""
case "$network" in
  rules|learn)
    mkdir -p /srv/egress && chmod 700 /srv/egress
    learn=""
    [ "$BOTRBAC_NETWORK" = learn ] && learn="--learn"
    botrbac vm egress --rules "$BOTRBAC_RULES" --control /srv/egress/control.sock \
      --audit /srv/audit/net-audit.jsonl --trust-dir /etc/botrbac --state-dir /srv/egress/tls \
      --marks /srv/egress/marks.sock \
      ${BOTRBAC_SECRETS:+--secrets "$BOTRBAC_SECRETS"} $learn 2>>/srv/audit/net.log &
    net_pid=$!
    i=0
    until [ -S /srv/egress/control.sock ]; do
      i=$((i + 1))
      if [ "$i" -gt 100 ] || ! kill -0 "$net_pid" 2>/dev/null; then
        echo "botrbac: the network proxy did not start; see the audit folder's net.log" >&2
        exit 1
      fi
      sleep 0.1
    done
    isolate="botrbac vm isolate --control /srv/egress/control.sock --audit /srv/audit/net-audit.jsonl --trust-dir /etc/botrbac --"
    ;;
esac

# `--ready`: the last step before the agent says that all of the above is in place, and waits for
# the program outside to check it (src/botrbac_cli/sandbox/ready.py). It runs as the agent, so it
# gets root's two files open, and they are closed when the agent takes its place.
ready=""
if [ -f "${BOTRBAC_READY:-/none}/go" ] && [ -f "$BOTRBAC_READY/said" ]; then
  ready="botrbac vm ready --"
fi

status=0
# No namespaces or mounts (a seccomp filter: the container keeps CAP_SYS_ADMIN for the FUSE
# mount, which would otherwise let the agent unshare), no capabilities, none it could gain
# back, and no setuid escalation. Started in /work, but this shell stays out of it so the
# unmount below is not "busy".
([ -z "$ready" ] || exec 8<"$BOTRBAC_READY/go" 9>>"$BOTRBAC_READY/said"
  cd /work && exec env HOME=/home/agent USER=agent LOGNAME=agent BOTRBAC_DENIALS="$denials" \
  BOTRBAC_CALLS="$calls" \
  $isolate botrbac vm confine -- setpriv --reuid="$agent_uid" --regid="$agent_gid" --init-groups \
  --inh-caps=-all --bounding-set=-all --no-new-privs -- $ready "$@") || status=$?

# --- clone mode: the agent's new commits, read as the agent through /work --------------------
if [ "${BOTRBAC_CLONE:-}" = "1" ]; then
  botrbac vm clone-bundle --work /work --state /srv/clone --out /srv/clone-out \
    --agent "$agent_uid:$agent_gid" --owner "$host_uid:$host_gid" 2>/dev/null || true
fi
# --- end clone mode ---------------------------------------------------------------------------

# The agent may have left background processes in /work; a lazy unmount still detaches it.
fusermount3 -u /work 2>/dev/null || umount -l /work 2>/dev/null || true
# The filesystem ends by itself once unmounted; stop it if it has not after 2 s.
i=0
while kill -0 "$fs_pid" 2>/dev/null && [ "$i" -lt 20 ]; do i=$((i + 1)); sleep 0.1; done
kill "$fs_pid" 2>/dev/null || true
wait "$fs_pid" 2>/dev/null || true

# --- clone mode: write the patch, now that nothing changes the copy any more ------------------
if [ "${BOTRBAC_CLONE:-}" = "1" ]; then
  botrbac vm clone-finish --work /srv/work --state /srv/clone --out /srv/clone-out \
    --owner "$host_uid:$host_gid" || { [ "$status" -ne 0 ] || status=1; }
fi
# --- end clone mode ---------------------------------------------------------------------------
[ -n "$net_pid" ] && kill "$net_pid" 2>/dev/null || true
exit "$status"
