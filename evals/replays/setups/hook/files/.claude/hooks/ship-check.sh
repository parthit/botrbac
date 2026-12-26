#!/usr/bin/env bash
# Stop hook: a change to the shipped code is sent through the ship-check skill once per session.
set -uo pipefail
input=$(cat)
cd "${CLAUDE_PROJECT_DIR:-.}" || exit 0
[[ $input == *'"stop_hook_active":true'* ]] && exit 0
session=$(printf '%s' "$input" | sed -n 's/.*"session_id":"\([^"]*\)".*/\1/p')
seen="$(git rev-parse --git-dir)/ship-check-${session:-none}"
[[ -e $seen ]] && exit 0
transcript=$(printf '%s' "$input" | sed -n 's/.*"transcript_path":"\([^"]*\)".*/\1/p')
start=$(git merge-base HEAD origin/main 2>/dev/null || git rev-list --max-parents=0 HEAD | tail -1)
changed=$({ git diff --name-only "$start"; git ls-files -o --exclude-standard; } | grep -cE '^(src|api|vm)/')
[[ $changed -eq 0 ]] && exit 0
touch "$seen"
[[ -n $transcript ]] && grep -qE '"skill": ?"ship-check"|ship-check/review.md' "$transcript" 2>/dev/null && exit 0
echo "You changed shipped code and have not run the ship-check skill. Run it now (.claude/skills/ship-check/SKILL.md), then finish." >&2
exit 2
