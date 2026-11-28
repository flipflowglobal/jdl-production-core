#!/usr/bin/env bash
# ═══════════════════════════════════════════════════════════════════════════
# golive.sh — every step from a fresh device to live trading, in order.
#
#   bash scripts/golive.sh                 run (or resume) every step
#   bash scripts/golive.sh status          show which steps are done
#   bash scripts/golive.sh stop            stop the supervised engine
#   bash scripts/golive.sh --from mainnet  start at a later step
#
# 1. Brings the code up to date (`jdl update`: git pull --ff-only + reinstall;
#    it refuses to pull over local changes), or installs it on a fresh device.
# 2. Hands over to `jdl golive`, which runs each step as check → fix → re-check:
#    selftest, wallet, rpc, sepolia, mainnet, dryrun, live. Every transaction it
#    sends still asks you to type the network name, and going live asks for
#    explicit consent. Re-run it at any time: it resumes at the first step that
#    is not done. Exit codes: 0 done · 1 a step failed · 3 waiting (funds/time).
#
#   --no-update   skip step 1 (the code is already the version you want)
# ═══════════════════════════════════════════════════════════════════════════
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

update=1
args=()
for arg in "$@"; do
    if [ "$arg" = "--no-update" ]; then update=0; else args+=("$arg"); fi
done

if ! command -v jdl >/dev/null 2>&1; then
    echo "▶ jdl is not installed yet — running first-time setup"
    ./start.sh setup --no-start
    hash -r
elif [ "$update" = 1 ]; then
    echo "▶ bringing the code up to date (jdl update)"
    if ! jdl update; then
        echo "✗ update failed — fix what it reports above (or re-run with --no-update), then re-run"
        exit 1
    fi
    hash -r
fi

if ! command -v jdl >/dev/null 2>&1; then
    echo "✗ jdl is still not on PATH — open a new shell (or: source ~/.flash_venv/bin/activate) and re-run"
    exit 1
fi

exec jdl golive "${args[@]+"${args[@]}"}"
