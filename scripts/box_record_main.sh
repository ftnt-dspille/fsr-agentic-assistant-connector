#!/usr/bin/env bash
# Sourced by dev_push.sh and ship_dev.sh: load the additive deploy guard (scripts/box_record.sh of the widgets
# root repo) AS IT IS ON THAT REPO'S REMOTE MAIN, whatever the deployer's tree contains. A branch cut before the
# guard landed (or before a guard fix) must not deploy unguarded or with an old guard. Same mechanism as the root
# repo's run_from_main.sh (fetch the main, `git show` the script), done here with plain git so it works even when
# the root checkout is on an old branch that has no run_from_main.sh or box_record.sh at all.
#
#   br_main_load   sources the main copy into the shell (br_init, br_lock_take, br_prepare, ...). Returns 1,
#                  with a loud message, only when no copy can be had.
# BOX_RECORD_SH=<file> uses that file instead (test hook / working on the guard itself).
# The root checkout is $FSR_ALL_WIDGETS, else the default shared one.

br_main_load() {
    local root remote sha tmp
    if [[ -n "${BOX_RECORD_SH:-}" ]]; then
        [[ -f "$BOX_RECORD_SH" ]] || { echo "!! additive deploy guard NOT run: BOX_RECORD_SH=$BOX_RECORD_SH not found. This deploy may replace another agent's work on the box." >&2; return 1; }
        # shellcheck source=/dev/null
        source "$BOX_RECORD_SH"; return 0
    fi
    root="${FSR_ALL_WIDGETS:-$HOME/WebstormProjects/fsr_all_widgets}"
    if ! git -C "$root" rev-parse --git-dir >/dev/null 2>&1; then
        echo "!! additive deploy guard NOT run: $root is not the widgets root repo (set FSR_ALL_WIDGETS). This deploy may replace another agent's work on the box." >&2; return 1
    fi
    remote="$(git -C "$root" for-each-ref --format='%(upstream:remotename)' refs/heads/main 2>/dev/null)"; remote="${remote:-origin}"
    GIT_TERMINAL_PROMPT=0 git -C "$root" fetch -q "$remote" main 2>/dev/null \
        || echo ">> additive guard: could not fetch $remote main; using the last fetched copy" >&2
    sha="$(git -C "$root" rev-parse -q --verify "refs/remotes/$remote/main^{commit}" 2>/dev/null)" || sha=""
    tmp="$(mktemp "${TMPDIR:-/tmp}/box_record_main.XXXXXX")"
    if [[ -z "$sha" ]] || ! git -C "$root" show "$sha:scripts/box_record.sh" > "$tmp" 2>/dev/null || [[ ! -s "$tmp" ]]; then
        rm -f "$tmp"
        echo "!! additive deploy guard NOT run: scripts/box_record.sh is not on $remote/main of $root. This deploy may replace another agent's work on the box." >&2; return 1
    fi
    echo ">> additive guard: scripts/box_record.sh from $remote/main ${sha:0:9}"
    # shellcheck source=/dev/null
    source "$tmp"; local rc=$?
    rm -f "$tmp"; return "$rc"
}
