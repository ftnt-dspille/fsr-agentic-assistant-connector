#!/usr/bin/env bash
# Install the repo's git hooks (tracker #65). Idempotent; safe to re-run.
#
# Copies scripts/hooks/* into this clone's hooks folder -- the COMMON git dir,
# so every worktree shares one installed copy. A copy, not a link: a link into
# a worktree breaks for every checkout once that worktree is removed. Re-run
# after the tracked hooks change; a differing existing hook is kept as
# <name>.previous.
#
# core.hooksPath is never written. A repo-level hooksPath replaces the
# machine's global hook dir entirely, which silently bypasses its guard hooks
# -- the bug this file used to ship (it set core.hooksPath=scripts/hooks). The
# global path is only ever READ, to refuse writing into it; and the stale
# local value the previous installer left is cleared, so existing clones
# actually flip to the copied hooks.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

chmod +x scripts/hooks/*

# Never write into the machine's global hooks dir (core.hooksPath): refuse instead.
g_raw="$(git config --global --get core.hooksPath || true)"
case "$g_raw" in "~"*) g="$HOME${g_raw#\~}";; *) g="$g_raw";; esac
d="$(git rev-parse --path-format=absolute --git-common-dir)/hooks"
if [[ -n "$g" ]] && { [[ "$d" == "$g" ]] || { [[ -d "$g" && -d "$d" ]] && [[ "$(cd "$g" && pwd -P)" == "$(cd "$d" && pwd -P)" ]]; }; }; then
    echo ">> hooks: refusing: $d is the global core.hooksPath ($g); this target never writes there" >&2
    exit 1
fi

# A hooksPath left by the previous installer keeps the copies dead AND the
# global guard bypassed: clear ours, warn about anyone else's.
existing="$(git config --local --get core.hooksPath || true)"
if [[ -n "$existing" ]]; then
    if [[ "$existing" == "scripts/hooks" || "$(cd "$existing" 2>/dev/null && pwd -P)" == "$(cd "$ROOT/scripts/hooks" && pwd -P)" ]]; then
        git config --local --unset core.hooksPath
        echo ">> hooks: cleared the old installer's core.hooksPath=$existing (hooks now live in the git dir)"
    else
        echo ">> WARNING: local core.hooksPath is '$existing' -- the installed hooks will not run while it is set." >&2
    fi
fi

mkdir -p "$d"
installed=()
for src in scripts/hooks/*; do
    name="$(basename "$src")"
    if [[ -e "$d/$name" ]] && ! cmp -s "$src" "$d/$name"; then
        mv -f "$d/$name" "$d/$name.previous"
        echo ">> hooks: existing $name kept as $name.previous"
    fi
    if [[ ! -e "$d/$name" ]]; then
        cp "$src" "$d/$name"
        installed+=("$name")
    fi
    chmod +x "$d/$name"
done

if (( ${#installed[@]} == 0 )); then
    echo ">> hooks: up to date in $d"
else
    echo ">> hooks installed in $d:"
    printf '   - %s\n' "${installed[@]}"
fi
echo ">> bypass any of them with: git push --no-verify"
