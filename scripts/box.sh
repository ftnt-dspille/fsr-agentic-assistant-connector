#!/usr/bin/env bash
# ONE place that decides which box a deploy / dev-push / loop / ship / sweep talks to.
#
#   BOX=<alias>   an alias in the pyfsr registry (~/.pyfsr/instances.toml, or
#                 $PYFSR_INSTANCES) that is agent-targetable by its registry role.
#
# TARGETABILITY IS THE REGISTRY ROLE. There is no alias list in this repo: adding a
# lab box is a local edit to the registry, never a repo change. A registry alias is
# agent-targetable iff its role is
#   role = "experimental"  targetable for every need (deploy, dev-push, ship, sweep, read)
#   role = "stable"        reachable for read-only targets (env, `make stable`), but a
#                          push (the `push` need token) is refused: see ROLES below
#   role unset or unknown  refused; the message names the alias and the registry file
#   not in the registry    refused (the registry has no answer)
# `scripts/box.sh --list` prints the experimental aliases from the registry.
#
# FSR_BOX_ALLOW is an optional OVERRIDE and test seam, not a list. Unset or empty (the
# normal case) targetability is role-driven. Set to a space-separated list it becomes an
# explicit allowlist: its members are targetable whatever their role (tests and
# emergencies). The stable-box push refusal below still applies to its members.
#
# The registry answers everything: the env file the recipes source (`pyfsr instances
# env <alias> --env-file-path`) and the ssh target (`pyfsr instances env <alias>`:
# PYFSR_APPLIANCE_*). A box with no [instances.<alias>.appliance] subtable has no ssh
# profile, so anything that needs ssh refuses it. There is NO default box.
#
# SSH: resolve_box writes an ssh config for the box (Host fsrbox-<alias>) and puts
# a tiny ssh/scp shim on PATH that reads it (rsync uses the shim too), so no
# ~/.ssh/config alias is needed. BOX_SSH is the destination to hand to ssh.
#
# Deprecated (one release): ENV FSR_ENV SHIP_ENV SWEEP_ENV MATRIX_ENV LIVE_ENV
# (an env file) and SSH_HOST. A human gets a warning and the file is mapped to the
# alias that registers it; anything else is refused. Under Claude Code
# (CLAUDECODE set) every deprecated knob is refused: pass BOX=<alias>.
#
# Usage:
#   source scripts/box.sh; resolve_box env,ssh   # sets BOX BOX_ENV BOX_SSH (+ PATH shim)
#   scripts/box.sh --need env,ssh [--print]      # CLI: banner / KEY=VALUE lines
#   scripts/box.sh --make [--need env,ssh?]      # make-parse-time: one line
#       "<box> <env file> <ssh dest> <shim dir>" when resolvable, nothing (rc 0) when not
#   scripts/box.sh --list                        # the experimental-role aliases in the registry
#   scripts/box.sh --main-checkout <dir>         # main checkout of a (worktree) repo
#   scripts/box.sh --python                      # alias of `scripts/dev_env.sh python` (the one resolver)
#   scripts/box.sh --role <alias>                # the alias's registry role: stable|experimental|unset
#
# ROLES. A registry entry may carry `role = "stable"|"experimental"`. A `stable`
# box is the customer-demo box, and it takes code ONLY through the Import Wizard:
# `make stable BOX=<alias>` (scripts/stable_install.py), which uploads the
# connector, framework and widget packages as one solution pack. Every ssh path
# (dev-push, ship-dev, dev-ship, deploy, release install) needs the
# `push` token, and resolve_box refuses it on a stable box before anything is sent.
# There is no override: the old ALLOW_STABLE_PUSH and FSR_RELEASE_INSTALL bypasses
# are gone. Read-only targets (no `push` token) still reach a stable box. A missing
# or unknown role is refused for every need, with a hint to set one.
# Test hooks: PYFSR_INSTANCES=<toml> swaps the registry, FSR_BOX_ALLOW the override,
# PYFSR_PY the interpreter, FSR_BOX_CACHE the ssh-config/shim dir.

_BX_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Optional explicit allowlist (override / test seam). Empty = targetability by registry role.
FSR_BOX_ALLOW="${FSR_BOX_ALLOW:-}"

_bx_die() { echo "box: $*" >&2; return 2; }

# The main checkout behind a repo dir (a worktree resolves to its main checkout).
bx_main_checkout() {
    local d="${1:-.}" c
    c="$(git -C "$d" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || { (cd "$d" 2>/dev/null && pwd); return 0; }
    case "$c" in */.git) dirname "$c" ;; *) echo "$c" ;; esac
}

# The dev python is decided in ONE place: scripts/dev_env.sh (declared env, stamped,
# loud when missing or stale). This file only asks it.
_bx_py() {
    local p="${PYFSR_PY:-}"
    [ -n "$p" ] || p="$(bash "$_BX_DIR/dev_env.sh" python)" || return 2
    [ -x "$p" ] || { _bx_die "no python at $p (set PYFSR_PY=)"; return 2; }
    echo "$p"
}

# pyfsr CLI (the `pyfsr` console script is pyfsr.cli.__main__)
# Runs with every FSR_* variable cleared: pyfsr reads an exported FSR_BASE_URL as an
# env-only "default" instance and would then not see the registry aliases (a recipe
# that already sourced one box's env file must still resolve BOX=<alias>).
bx_pyfsr() {
    local p; p="$(_bx_py)" || return 2
    ( unset $(compgen -e | grep '^FSR_'); "$p" -m pyfsr.cli "$@" )
}

_bx_reg() { echo "${PYFSR_INSTANCES:-$HOME/.pyfsr/instances.toml}"; }

# The registry state of an alias: stable | experimental | unset (in the registry, no valid
# role) | missing (not in the registry at all).
bx_registry_state() {
    local p r
    p="$(_bx_py)" || { echo unset; return 0; }
    r="$("$p" -I - "$(_bx_reg)" "$1" 2>/dev/null <<'PYEOF'
import sys, tomllib
try:
    with open(sys.argv[1], "rb") as f:
        inst = tomllib.load(f).get("instances", {})
except Exception:
    inst = {}
if sys.argv[2] not in inst:
    print("missing")
else:
    cfg = inst[sys.argv[2]]
    v = str(cfg.get("role", "") if isinstance(cfg, dict) else "").strip().lower()
    print(v if v in ("stable", "experimental") else "unset")
PYEOF
)"
    echo "${r:-unset}"
}

# The registry role of an alias: stable | experimental | unset (missing or unknown).
bx_role() {
    local s; s="$(bx_registry_state "$1")"
    [ "$s" = missing ] && s=unset
    echo "$s"
}

# bx_list_aliases <role>...: the registry aliases carrying one of the roles, in file order.
bx_list_aliases() {
    local p; p="$(_bx_py)" || return 2
    "$p" -I - "$(_bx_reg)" "$@" 2>/dev/null <<'PYEOF'
import sys, tomllib
want = set(sys.argv[2:])
try:
    with open(sys.argv[1], "rb") as f:
        inst = tomllib.load(f).get("instances", {})
except Exception:
    inst = {}
for alias, cfg in inst.items():
    role = str(cfg.get("role", "") if isinstance(cfg, dict) else "").strip().lower()
    if role in want:
        print(alias)
PYEOF
}

# bx_targetable: the agent-targetable aliases, space-separated (the override list when set).
bx_targetable() {
    if [ -n "$FSR_BOX_ALLOW" ]; then echo "$FSR_BOX_ALLOW"; return 0; fi
    bx_list_aliases experimental | tr '\n' ' ' | sed 's/ *$//'
    echo
}

# What a "pass BOX=<alias>" error lists as the choices.
_bx_targets() {
    local t; t="$(bx_targetable | sed 's/ *$//')"
    [ -n "$t" ] && { echo "$t"; return 0; }
    echo "none yet: set role = \"experimental\" under [instances.<alias>] in $(_bx_reg)"
}

# Refuse any ssh push at a stable box. Called by resolve_box on `push`. The stable
# install is `make stable`, which reaches the box over REST only and never asks for
# the `push` token, so there is no carve-out here.
_bx_check_push_role() {
    local box="$1" role="$2"
    [ "$role" = stable ] || return 0
    _bx_die "BOX=$box is a STABLE box: it takes code only through 'make stable BOX=$box' (the Import Wizard). This target pushes over ssh, which a stable box never takes. Use an experimental box (scripts/box.sh --role <alias>)."
    return 2
}

# Targetability (see the header): the override list when FSR_BOX_ALLOW is set, else the
# registry role (experimental, or stable for read-only targets; a stable push is refused
# by _bx_check_push_role). unset / missing refuse.
_bx_allowed() {
    if [ -n "$FSR_BOX_ALLOW" ]; then case " $FSR_BOX_ALLOW " in *" $1 "*) return 0 ;; esac; return 1; fi
    case "$(bx_role "$1")" in experimental|stable) return 0 ;; esac
    return 1
}

# Deprecated env-file knob -> alias whose registry env file has that basename.
_bx_alias_for_env_file() {
    local want a f cands; want="$(basename "$1")"
    if [ -n "$FSR_BOX_ALLOW" ]; then cands="$FSR_BOX_ALLOW"; else cands="$(bx_list_aliases experimental stable)"; fi
    for a in $cands; do
        f="$(bx_pyfsr instances env "$a" --field PYFSR_ENV_FILE 2>/dev/null)" || continue
        [ -n "$f" ] && [ "$(basename "$f")" = "$want" ] && { echo "$a"; return 0; }
    done
    return 1
}

# resolve_box <need>   need = comma list of: env, ssh, ssh? (ssh only when the box has a profile)
# There are no box leases and no BOX=pool pick: a box is named (BOX=<alias>), and several agents share it
# through the root repo's integration branch (make dev-ship). The `lease` need token is still accepted and ignored.
resolve_box() {
    local need="${1:-env,ssh}" box="${BOX:-}" knob val dep="" depval="" a
    for knob in ENV FSR_ENV SHIP_ENV SWEEP_ENV MATRIX_ENV LIVE_ENV SSH_HOST; do
        val="${!knob:-}"; [ -n "$val" ] || continue
        if [ -n "${CLAUDECODE:-}" ]; then
            _bx_die "$knob= is retired; pass BOX=<alias> (agent-targetable: $(_bx_targets)). There is no default box."; return 2; fi
        if [ "$knob" = SSH_HOST ]; then
            [ -n "$box$dep" ] || { _bx_die "SSH_HOST= is retired and cannot pick a box on its own; pass BOX=<alias> (agent-targetable: $(_bx_targets))."; return 2; }
            echo "box: WARNING SSH_HOST=$val is retired and ignored; the ssh target comes from the registry for the box." >&2
            continue
        fi
        if [ -n "$dep" ] && [ "$(basename "$val")" != "$(basename "$depval")" ]; then
            _bx_die "$dep=$depval and $knob=$val name different boxes; pass BOX=<alias> alone."; return 2; fi
        dep="$knob"; depval="$val"
    done
    if [ -n "$dep" ]; then
        a="$(_bx_alias_for_env_file "$depval")" || { _bx_die "$dep=$depval is retired and names no registered box; pass BOX=<alias> (agent-targetable: $(_bx_targets))."; return 2; }
        if [ -n "$box" ] && [ "$box" != "$a" ]; then
            _bx_die "BOX=$box but $dep=$depval is box '$a'; pass BOX=<alias> alone."; return 2; fi
        echo "box: WARNING $dep= is retired (removed next release); mapped $depval -> BOX=$a. Pass BOX=$a." >&2
        box="$a"
    fi
    [ -n "$box" ] || { _bx_die "no target box. Pass BOX=<alias> (agent-targetable: $(_bx_targets)). There is no default box."; return 2; }
    _bx_resolve_alias "$box" "$need"
}
# _bx_resolve_alias <alias> <need>: the checks and setup after the box is named. Sets BOX, BOX_ENV, BOX_SSH, BOX_ROLE.
_bx_resolve_alias() {
    local box="$1" need="$2"
    if ! _bx_allowed "$box"; then
        if [ -n "$FSR_BOX_ALLOW" ]; then
            _bx_die "BOX=$box is not on the FSR_BOX_ALLOW override ($FSR_BOX_ALLOW). Unset FSR_BOX_ALLOW to target boxes by registry role."; return 2
        fi
        case "$(bx_registry_state "$box")" in
            missing) _bx_die "BOX=$box: the pyfsr registry has no answer (no [instances.$box] in $(_bx_reg))."; return 2 ;;
            unset) _bx_die "BOX=$box is in the pyfsr registry but has no role, so agents cannot target it. Set role = \"experimental\" under [instances.$box] in $(_bx_reg) to allow agent deploys."; return 2 ;;
        esac
        _bx_die "BOX=$box is not agent-targetable."; return 2
    fi

    local kv
    kv="$(bx_pyfsr instances env "$box" --format env 2>&1)" || { _bx_die "BOX=$box: the pyfsr registry has no answer: $(echo "$kv" | tail -1)"; return 2; }
    local P_ENVF="" P_HOST="" P_USER="" P_PORT="" P_KEY="" P_SRC="" P_INSEC=""
    while IFS= read -r line; do
        case "$line" in
            PYFSR_APPLIANCE_HOST=*) P_HOST="${line#*=}" ;;
            PYFSR_APPLIANCE_USER=*) P_USER="${line#*=}" ;;
            PYFSR_APPLIANCE_PORT=*) P_PORT="${line#*=}" ;;
            PYFSR_APPLIANCE_KEY_PATH=*) P_KEY="${line#*=}" ;;
            PYFSR_APPLIANCE_SOURCE=*) P_SRC="${line#*=}" ;;
            PYFSR_APPLIANCE_INSECURE_SKIP_HOST_KEY_CHECK=*) P_INSEC=1 ;;
            PYFSR_ENV_FILE=*) P_ENVF="${line#*=}" ;;
        esac
    done <<<"$kv"
    # values are shell-quoted by pyfsr; strip one layer of single quotes
    P_HOST="${P_HOST#\'}"; P_HOST="${P_HOST%\'}"; P_KEY="${P_KEY#\'}"; P_KEY="${P_KEY%\'}"
    P_USER="${P_USER#\'}"; P_USER="${P_USER%\'}"; P_ENVF="${P_ENVF#\'}"; P_ENVF="${P_ENVF%\'}"

    local envf="" dest="" bin=""
    case ",$need," in *,env,*)
        # the backing env file when the alias has one, else a 0600 temp file pyfsr writes
        envf="$P_ENVF"; [ -n "$envf" ] || envf="$(bx_pyfsr instances env "$box" --env-file-path 2>/dev/null)"
        [ -f "$envf" ] \
            || { _bx_die "BOX=$box: no env file from the registry (pyfsr instances env $box --env-file-path)"; return 2; } ;;
    esac
    # "ssh?" = set up ssh when the box has a profile, without requiring one
    case ",$need," in *,ssh\?,*) [ "$P_SRC" = appliance ] && need="$need,ssh" ;; esac
    case ",$need," in *,ssh,*)
        [ "$P_SRC" = appliance ] || { _bx_die "BOX=$box has no ssh profile (no [instances.$box.appliance] in the pyfsr registry); it cannot be used for a connector or framework push."; return 2; }
        local cache="${FSR_BOX_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/fsr-box}"
        bin="$cache/bin"; dest="fsrbox-$box"
        mkdir -p "$bin" "$cache/ssh" || { _bx_die "cannot create $cache"; return 2; }
        local cfg="$cache/ssh/$box.conf"
        {
            echo "# generated by scripts/box.sh from the pyfsr registry; do not edit"
            echo "Host $dest"
            echo "    HostName $P_HOST"
            echo "    User $P_USER"
            echo "    Port $P_PORT"
            [ -n "$P_KEY" ] && { echo "    IdentityFile $P_KEY"; echo "    IdentitiesOnly yes"; }
            if [ -n "$P_INSEC" ]; then echo "    StrictHostKeyChecking no"; echo "    UserKnownHostsFile /dev/null"
            else echo "    StrictHostKeyChecking accept-new"; fi
            echo "    ConnectTimeout 15"
            echo "    LogLevel ERROR"
            echo "Match all"
            echo "    Include ~/.ssh/config"
        } > "$cfg.tmp" && mv "$cfg.tmp" "$cfg"
        local t real
        for t in ssh scp; do
            real="$(PATH="$(echo "$PATH" | tr ':' '\n' | grep -vxF "$bin" | paste -sd: -)" command -v "$t")"
            cat > "$bin/$t.tmp" <<EOF
#!/bin/sh
# generated by scripts/box.sh: a fsrbox-<alias> destination reads its generated config
for a in "\$@"; do case "\$a" in fsrbox-*|*@fsrbox-*|fsrbox-*:*) n="\${a#*@}"; n="\${n%%:*}"; exec "$real" -F "$cache/ssh/\${n#fsrbox-}.conf" "\$@" ;; esac; done
exec "$real" "\$@"
EOF
            chmod +x "$bin/$t.tmp" && mv "$bin/$t.tmp" "$bin/$t"
        done
        case ":$PATH:" in *":$bin:"*) ;; *) PATH="$bin:$PATH" ;; esac
        export PATH ;;
    esac
    local role; role="$(bx_role "$box")"
    case ",$need," in *,push,*) _bx_check_push_role "$box" "$role" || return 2 ;; esac
    BOX="$box"; BOX_ENV="$envf"; BOX_SSH="$dest"; BOX_SSH_BIN="$bin"; BOX_ROLE="$role"
    export BOX BOX_ENV BOX_SSH BOX_SSH_BIN BOX_ROLE
    unset ENV FSR_ENV SHIP_ENV SWEEP_ENV MATRIX_ENV LIVE_ENV SSH_HOST
    echo ">> target box: $BOX [role: $BOX_ROLE]  (env ${envf:-n/a}, ssh ${dest:+$P_USER@$P_HOST:$P_PORT})" >&2
    return 0
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    need="env,ssh"; mode=banner
    while [ $# -gt 0 ]; do
        case "$1" in
            --need) need="$2"; shift 2 ;;
            --print) mode=print; shift ;;
            --make) mode=make; shift ;;
            --list) bx_targetable; exit 0 ;;
            --role) bx_role "${2:?usage: box.sh --role <alias>}"; exit 0 ;;
            --python) _bx_py; exit $? ;;
            --main-checkout) bx_main_checkout "${2:-.}"; exit 0 ;;
            *) echo "usage: box.sh [--need env,ssh] [--print|--make|--list|--main-checkout <dir>]" >&2; exit 2 ;;
        esac
    done
    if [ "$mode" = make ]; then
        if resolve_box "$need" >/dev/null 2>&1; then
            echo "$BOX ${BOX_ENV:--} ${BOX_SSH:--} ${BOX_SSH_BIN:--}"   # one line: make's $(shell) folds newlines
        fi
        exit 0
    fi
    resolve_box "$need" || exit $?
    [ "$mode" = print ] && printf 'BOX=%s\nBOX_ENV=%s\nBOX_SSH=%s\nBOX_SSH_BIN=%s\n' "$BOX" "$BOX_ENV" "$BOX_SSH" "$BOX_SSH_BIN"
    exit 0
fi
