# Bot RBAC sandbox (prototype): an agent that sees the shared folder only through file rules.
# Build from the repository root:  docker build -f vm/Dockerfile -t botrbac-vm .
# Then:                          botrbac vm run --rules ~/.config/botrbac/vm-rules/rules.txt -- bash
# The digest pins the exact image; Dependabot proposes the next one.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

# fuse3: the FUSE library and fusermount3. git: what agents mostly run. util-linux: setpriv.
RUN apt-get update \
 && apt-get install -y --no-install-recommends fuse3 git util-linux ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && echo user_allow_other >> /etc/fuse.conf

# Optional: the agents themselves. Off by default so the image builds without npm.
# Exact versions, so a build is the same tomorrow; raise them when you want newer agents.
ARG INSTALL_AGENTS=0
RUN if [ "$INSTALL_AGENTS" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends nodejs npm \
      && npm install -g @anthropic-ai/claude-code@2.1.354 @openai/codex@0.179.0 @google/gemini-cli@0.74.1 \
      && rm -rf /var/lib/apt/lists/* /root/.npm; \
    fi

# Every package at the version and hash in uv.lock (vm/requirements.txt), then botrbac itself.
COPY vm/requirements.txt /opt/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /opt/requirements.txt && rm /opt/requirements.txt
COPY . /opt/botrbac
RUN pip install --no-cache-dir --no-deps /opt/botrbac && rm -rf /opt/botrbac

# The agent: an ordinary user. /srv (the raw share, the rules, the audit rows) is root's only.
RUN useradd --create-home --uid 2000 --shell /bin/bash agent \
 && mkdir -p /srv/raw /srv/rules /srv/audit /work \
 && chmod 700 /srv

# Tell the agent where to learn why a file operation was refused: a line in interactive shells,
# and a note in the agents' user-level instruction files.
RUN printf '%s\n' 'echo "botrbac sandbox: a file missing or read-only? \`botrbac vm why\` says which rule."' \
      >> /etc/bash.bashrc \
 && for f in .claude/CLAUDE.md .codex/AGENTS.md .gemini/GEMINI.md; do \
      mkdir -p "/home/agent/$(dirname "$f")" \
      && printf '%s\n' "You run in a botrbac sandbox: /work shows only the files its rules allow." \
         "If a file seems missing or a change is refused, run \`botrbac vm why\` for the rule." \
         "Git hooks and config, agent settings (.claude/, .gemini/, .cursor/, .codex/), .vscode/," \
         "CI files, git hook manager files and .envrc stay read-only." \
         > "/home/agent/$f"; \
    done \
 && chown -R agent:agent /home/agent

# Claude Code's hooks in the sandbox tell the filesystem when a tool call begins and ends
# (`botrbac vm note`, src/botrbac_cli/sandbox/calls.py), so the audit can say which call
# changed or reached what. They never block a call. The settings file is the agent's own: an
# agent that removes the hooks gets effects no call claims.
RUN printf '%s\n' \
      '{"hooks": {' \
      '  "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "botrbac vm note --agent claude-code"}]}],' \
      '  "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "botrbac vm note --agent claude-code"}]}],' \
      '  "PostToolUseFailure": [{"matcher": "*", "hooks": [{"type": "command", "command": "botrbac vm note --agent claude-code"}]}]' \
      '}}' > /home/agent/.claude/settings.json \
 && python -c "import json; json.load(open('/home/agent/.claude/settings.json'))" \
 && chown agent:agent /home/agent/.claude/settings.json

COPY vm/entrypoint.sh /usr/local/bin/botrbac-vm-entrypoint
RUN chmod 755 /usr/local/bin/botrbac-vm-entrypoint
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/botrbac-vm-entrypoint"]
CMD ["bash"]
