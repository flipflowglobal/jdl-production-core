#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════════════
# start.sh — the ONE front door. Run the whole system from the main directory.
#
#   ./start.sh            installed? launch the engine. first run? set up, then launch
#   ./start.sh setup      (re)install deps, wire .env, verify
#   ./start.sh update     git pull + reinstall + .env re-wire + schema refresh
#   ./start.sh rebuild    refresh package + native extension + learning/risk schema
#                         and re-wire .env (fast; run after pulling code changes)
#   ./start.sh start      launch the interactive engine
#   ./start.sh pro        launch the advanced 8-module integrator
#   ./start.sh daemon     run the engine loop headless (no menu)
#   ./start.sh test       run the test suite
#   ./start.sh verify     prove the install can actually execute
#   ./start.sh status     one-shot: daemon liveness, executions, revenue
#   ./start.sh dryrun     real-data cycles with execution forced off (never broadcasts)
#   ./start.sh training   read-only page of the learning loop's training data
#   ./start.sh scan|quote|edges|size|triangular|fx|analytics|calldata|protocols|revenue
#                         one-shot read-only engine operations (`jdl --help`)
#   ./start.sh reconcile  check the receiver for stuck funds
#   ./start.sh lanes      execution lanes (--verify reads owner() on-chain)
#   ./start.sh risk       risk gate status (or: ./start.sh risk reset)
#   ./start.sh env        .env key states, no values (or: ./start.sh env wire)
#   ./start.sh edge-reality  read-only edge-reality report
#   ./start.sh config     effective configuration, every secret redacted
#   ./start.sh help       this message
#
# Architecture: this is a thin dispatcher. It detects the platform and delegates
# to the scripts that already do the work — no logic is duplicated here:
#   • Termux (Bionic)          → scripts/termux-install.sh   (Python-only stack)
#   • UserLAnd / Ubuntu / WSL  → scripts/userland-setup.sh   (full stack + .env prompts)
#   • rebuild                  → setup.sh rebuild             (no system deps to reinstall)
#   • test/verify/start/…      → scripts/run-all-tests.sh, scripts/termux-verify.sh, `jdl`
#
# Extra args after the verb are passed straight through, e.g.
#   ./start.sh setup --no-start        ./start.sh test --quick
# ═══════════════════════════════════════════════════════════════════════════
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${VENV_DIR:-$HOME/.flash_venv}"
VENV_JDL="$VENV_DIR/bin/jdl"

CYAN='\033[0;36m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'
BOLD='\033[1m'; DIM='\033[2m'; RESET='\033[0m'
warn() { echo -e "${YELLOW}⚠ $1${RESET}"; }
fail() { echo -e "${RED}✗ $1${RESET}"; exit 1; }

# Detect Termux by its RUNTIME env, not the /data/data/com.termux directory —
# a co-installed UserLAnd (proot Ubuntu) can see that host dir and would be
# misdetected as Termux, then die on `pkg: command not found`.
is_termux() {
    [ -n "${TERMUX_VERSION:-}" ] && return 0
    case "${PREFIX:-}" in *com.termux*) return 0 ;; esac
    case "$(command -v pkg 2>/dev/null)" in */com.termux/*) return 0 ;; esac
    return 1
}

usage() { awk 'NR==1{next} /^#/{sub(/^# ?/,""); print; next} {exit}' "$0"; }

# Verbs that need the engine installed resolve `jdl` into $JDL (prefer the venv,
# then PATH). Runs in the current shell — not a subshell — so a failure exits
# the whole script cleanly instead of being captured by command substitution.
JDL=""
resolve_jdl() {
    if [ -x "$VENV_JDL" ]; then JDL="$VENV_JDL"
    elif command -v jdl >/dev/null 2>&1; then JDL="$(command -v jdl)"
    else fail "not set up yet — run: ./start.sh setup"; fi
}

ARG1="${1:-}"
VERB="${ARG1:-setup}"
if [ "$#" -gt 0 ]; then shift; fi

case "$VERB" in
    setup)
        # Bare `./start.sh`: an existing install launches; a missing one is
        # installed first. An explicit `./start.sh setup` always installs only.
        if [ -z "$ARG1" ] && [ -x "$VENV_JDL" ]; then
            echo -e "${GREEN}✓ already installed → launching the engine${RESET}"
            echo -e "${DIM}  refresh code: ./start.sh rebuild   ·   reinstall: ./start.sh setup${RESET}"
            resolve_jdl; exec "$JDL" start flashloan
        fi
        if is_termux; then
            echo -e "${CYAN}${BOLD}Termux detected → scripts/termux-install.sh${RESET}"
            # Point the installer at THIS clone so it git-pulls/sets up in place
            # instead of cloning a second copy into ~/projects/… (its default).
            export JDL_DIR="$REPO_DIR"
            bash "$REPO_DIR/scripts/termux-install.sh" "$@"
            # Bare first run means "set up and go"; an explicit `setup` stops
            # after installing so the operator can inspect the result.
            if [ -z "$ARG1" ]; then
                resolve_jdl; exec "$JDL" start flashloan
            fi
        else
            # userland-setup.sh already derives its repo from its own location,
            # and execs the engine itself unless --no-start was passed.
            echo -e "${CYAN}${BOLD}glibc (UserLAnd/Ubuntu/WSL) → scripts/userland-setup.sh${RESET}"
            exec bash "$REPO_DIR/scripts/userland-setup.sh" "$@"
        fi
        ;;
    rebuild|refresh)
        # Fast refresh of an existing checkout: editable package reinstall,
        # native extension rebuild, .env re-wire, learning/risk schema migration
        # and an import-path check. No system/Node/Foundry installs.
        exec bash "$REPO_DIR/setup.sh" rebuild "$@"
        ;;
    start|run)
        resolve_jdl; exec "$JDL" start flashloan
        ;;
    test)
        exec bash "$REPO_DIR/scripts/run-all-tests.sh" "$@"
        ;;
    verify|doctor)
        exec bash "$REPO_DIR/scripts/termux-verify.sh" "$@"
        ;;
    status)
        resolve_jdl; exec "$JDL" status
        ;;
    dryrun)
        resolve_jdl; exec "$JDL" dryrun "$@"
        ;;
    training)
        resolve_jdl; exec "$JDL" training "$@"
        ;;
    update)
        resolve_jdl; exec "$JDL" update "$@"
        ;;
    integrate)
        resolve_jdl; exec "$JDL" integrate "$@"
        ;;
    pro|daemon|scan|quote|edges|size|triangular|fx|analytics|calldata|protocols|revenue|config|reconcile|lanes|risk|env|edge-reality)
        # One-shot engine operations and the advanced integrator: the `jdl`
        # subcommand of the same name owns the options and the exit code.
        resolve_jdl; exec "$JDL" "$VERB" "$@"
        ;;
    help|-h|--help)
        usage
        ;;
    *)
        warn "unknown command: $VERB"
        echo
        usage
        exit 2
        ;;
esac
