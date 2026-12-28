# Termux Quick-Start Guide

Runs on Android over mobile data. Scanning needs no ETH; trading needs either ETH for gas or the gasless Gelato route.

> Want the long-form, step-by-step version with explanations, verification, and
> per-step troubleshooting? See [`docs/TERMUX_WALKTHROUGH.md`](docs/TERMUX_WALKTHROUGH.md).
> For the execution model + the assured-execution verifier, see
> [`docs/TERMUX_DEEPDIVE.md`](docs/TERMUX_DEEPDIVE.md).

## Fastest path — one command

This repo is **private**, so you can't `curl` the installer from
`raw.githubusercontent.com` (raw returns 404 for unauthenticated requests to private
repos — the pipe comes back empty and nothing happens). Bootstrap with `git clone`
instead, which uses your GitHub credentials:

```bash
pkg install -y git && \
git clone https://github.com/flipflowglobal/jdl-production-core.git ~/projects/jdl-production-core && \
bash ~/projects/jdl-production-core/scripts/termux-install.sh
```

That installs the remaining packages, runs setup, and verifies the install. It runs
[`scripts/termux-install.sh`](scripts/termux-install.sh) (idempotent — safe to re-run;
`git pull`s if already cloned). Override the clone location with `JDL_DIR=~/somewhere`.
Then jump to step 4 below (`jdl integrate`).

> **Cloning a private repo needs GitHub auth on the device:** a Personal Access Token
> (repo scope) pasted at the HTTPS password prompt, `gh auth login`, or an SSH key with
> the `git@github.com:…` URL. Once cloned, everything else is local and needs no token.

## Go live — one script

Once installed, one script takes you the rest of the way — self-test, a new wallet,
RPC check, a real flash loan on Arbitrum Sepolia, your receiver on Arbitrum One, a
dry run, then live:

```bash
cd ~/projects/jdl-production-core && bash scripts/golive.sh
```

It stops and tells you exactly what it needs when it is waiting on you — the wallet
address to fund from the faucets, ETH on Arbitrum One, the remaining dry-run hours —
and resumes where it stopped when you run it again. Every transaction still asks you
to type the network name, and going live asks you to type `arbitrum-one live`.
`bash scripts/golive.sh status` shows progress; `bash scripts/golive.sh stop` stops
the engine. Full table of steps: [`README_FLASH.md`](README_FLASH.md#install).

Prefer to do it by hand? The step-by-step blocks follow.

## Install in order — copy-paste each block

### 1. Install Termux packages
```bash
pkg update -y
pkg install -y python git openssl libffi
```

### 2. Clone the main branch (Hardened)
```bash
mkdir -p ~/projects
git clone https://github.com/flipflowglobal/jdl-production-core.git \
    ~/projects/jdl-production-core \
    --branch main --single-branch --depth 1
cd ~/projects/jdl-production-core
```

### 3. Run setup (auto-detects Termux — same as `jdl install`)
```bash
bash setup.sh
```
This installs `web3==5.31.4` — pure Python, **no Rust/Cargo**, safe on mobile data
(the optional `node/`/`rust/hotpath/` server-side stack is skipped entirely on
Termux — see `POLYGLOT.md`). It also **auto-wires `~/jdl/.env`**: it scans every
`.env*` file already on your device and copies in any real value it finds for a
key that's still a placeholder — no manual copy-paste, nothing to remember.

### 4. Fill in whatever's still missing
```bash
jdl integrate
```
This prints exactly which values (if any) nobody on the device has ever set —
almost always just:
```
PRIVATE_KEY=0x...          # your wallet private key
ALCHEMY_ARB_KEY=...        # free key from alchemy.com → Arbitrum One
```
Add those to `~/jdl/.env` (`nano ~/jdl/.env`). `FLASH_CONTRACT_ADDRESS` is
**optional** — the engine runs in scan mode without it.

### 5. Launch
```bash
source ~/.flash_venv/bin/activate
jdl start flashloan        # same as: jdl run
```

### 6. Keep running (optional)
```bash
termux-wake-lock                  # prevent CPU sleep
nohup jdl supervisor &            # auto-restart on crash
jdl show flashloans               # watch live activity from a 2nd shell
```

## Pull updates
```bash
cd ~/projects/jdl-production-core
jdl update                        # pull + reinstall + re-wire .env + refresh the learning/risk schema
# or, from the repo: bash setup.sh update
# Run security audit after update
bash scripts/security-audit.sh
```

## Menu options
| Key | Action |
|-----|--------|
| `[1]` | Start the automation loop (quote → risk gate → simulate → execute) |
| `[2]` | Scan now — best live round trip |
| `[3]` | Execution route — DIRECT/GELATO, can it sign now, trades per route |
| `[4]` | Revenue log — confirmed trades |
| `[5]` | Live edge table — each pool's best round trip, quoted now, losses included |
| `[6]` | System status |
| `[7]` | Configuration |
| `[8]` | Run tests (or from a shell: `jdl test`) |
| `[9]` | Flash-loan sources with live liquidity (the receiver uses Aave V3) |
| `[d]` | **Dry-Run Cycle Dashboard & Training** — in-dashboard mainnet paper trades from live Arbitrum One quotes; every cycle result shown and retained, learning from persisted results |
| `[0]` | Exit |

The full menu (`[c]`, `[d]`, `[x]`, `[q]`, `[o]`, `[t]`, `[v]`, `[s]`, `[r]`) is described in
[`README_FLASH.md`](README_FLASH.md#run).

Dry-run scans live in the dashboard. Press **`[d]`** to run mainnet paper-trade
cycles with execution forced off: each cycle prices live Arbitrum One mainnet
values through a contract-free scanner (no deployed contract or receiver address
needed) and shows the simulated outcome the trade would have had if executed on
mainnet (after the Aave premium and live gas) — `[1]`/`[2]`/`[3]` run one, N, or
automated continuous cycles, every result is streamed to the dashboard as it
completes, and `[5]` shows all results from the session (no row cap). Trades are
sized against a persistent simulated paper account starting at 100,000 USD
(`PAPER_BALANCE_USD`) and judged with risk-adjusted decision math (exact Beta
posterior edge confidence, exponential-utility certainty equivalent, fractional
Kelly with ruin cap, historical-simulation CVaR, balance notional cap); approved
trades book their simulated net P&L to that account, which persists across
cycles and runs, while denied trades show `SKIP` with the decision code. Each
quote and gate decision is persisted with `dry_run=1` / `live_exec=0` so the
system learns from the results; `[6]` shows the read-only training snapshot.
Nothing is broadcast and the simulated result is never realized revenue (the
paper balance is not a wallet balance); `OFFLINE` means no live Arbitrum One
mainnet RPC answered (never `TESTNET`, no fabricated data).

## What you need to trade

Scanning needs no funds: it only reads quotes (`eth_call`). Trading needs:

- **A receiver you own.** `jdl deploy receiver` deploys `NexusFlashReceiver`; set
  `FLASH_CONTRACT_ADDRESS` to the address it prints. It borrows from **Aave V3**
  (`flashLoanSimple`, 0.05% premium) — the loan is repaid in the same transaction,
  so no capital is needed for the loan itself.
- **Gas, one of two ways.** `DIRECT` (default): the wallet pays in ETH and must hold
  at least `MIN_GAS_ETH`. `GELATO_ENABLED=1`: Gelato pays and is reimbursed from each
  trade's profit, so the wallet needs no ETH.

Rehearse the whole path on Arbitrum Sepolia first: [`docs/SEPOLIA_DRYRUN.md`](docs/SEPOLIA_DRYRUN.md).

## Troubleshooting

| Error | Fix |
|-------|-----|
| `error: maturin failed` | You have old `web3>=6`. Run: `pip install web3==5.31.4` |
| `No module named 'web3'` | Run: `source ~/.flash_venv/bin/activate` |
| `venv creation failed` | Run: `pkg reinstall python` |
| `Connection refused` (RPC) | Add `ALCHEMY_ARB_KEY` to `~/jdl/.env`, then check with `jdl integrate` |
| Screen goes to sleep | Run: `termux-wake-lock` before launching |
| Not sure what's broken | Run `jdl test system` — it auto-heals `.env` and retries any failed test |

## The plain-English CLI

Every command above is a `jdl` subcommand (`jdl --help` lists them all):

| Command | What it does |
|---------|--------------|
| `jdl golive` | Every go-live step in order, resumable (`scripts/golive.sh` also runs `jdl update` first) |
| `jdl install` | Re-run setup: install deps, auto-wire `.env` (same as `bash setup.sh`) |
| `jdl start flashloan` | Launch the interactive engine |
| `jdl test system` | Run the full test suite; auto-heals `.env` and retries on failure |
| `jdl supervisor` | Auto-restart supervisor with live status (run from a 2nd shell) |
| `jdl show flashloans` | Stream live activity/logs |
| `jdl integrate` | Check every connection (`.env`, RPC, contract, daemon) is wired |
| `jdl update` | Pull + reinstall + re-wire `.env` + refresh the learning/risk schema in one command |
| `jdl config` | The effective configuration, every secret redacted |
| `jdl env status` / `jdl env wire` | Which `.env` keys are set/placeholder/missing (never values) / fill them from other `.env` files |
| `jdl scan`, `quote`, `edges`, `size` | One-shot live quotes: best round trip, per-pool both-way quotes, all pairs ranked, best loan size |
| `jdl triangular`, `fx`, `analytics`, `calldata` | 3-hop routes, currency loops, pattern/Hurst/regime analytics, receiver calldata |
| `jdl protocols`, `revenue` | Ranked lending sources with live liquidity; confirmed revenue + rows |
| `jdl risk` / `jdl risk reset` | Risk gate status / clear the breaker (not the halt file or daily ledger) |
| `jdl lanes [--verify]` | Execution lanes and on-chain contract ownership — never prints a key |
| `jdl reconcile` | Check the receiver for stuck funds |
| `jdl daemon` | Run the engine loop headless (no menu) |
| `jdl edge-reality` | Read-only edge-reality report from daemon logs + ledger |
| `jdl pro` | Advanced 8-module integrator (same as `flashpro`) |
