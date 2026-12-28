# JDL Flash-Loan Core

A self-contained **flash-loan arbitrage system for Arbitrum One**, built to run on **Termux/Android** with stdlib-only Python + a Termux-compatible web3, plus Solidity contracts testable with **Foundry or Hardhat**.

> History: this repo previously also held a Node.js API server, a Rust hot-path, and a
> Python AI ensemble ("Machine B"). That subsystem was removed to make this a single,
> focused Termux flash-loan product. It remains recoverable from git history if ever needed.

![CI](https://github.com/flipflowglobal/jdl-production-core/actions/workflows/ci.yml/badge.svg?branch=main)
![Security](https://github.com/flipflowglobal/jdl-production-core/actions/workflows/security.yml/badge.svg?branch=main)

## CI/CD

- **CI** (`ci.yml`, on every push/PR) — four jobs gate merges: **python** (flash engine,
  swarm, wallet-lanes, native-binding test suites), **rust** (`cargo test` +
  `cargo clippy -D warnings` for `rust/hotpath`), **node** (`npm test`), and **solidity**
  (Hardhat compile with solc 0.8.20 — gating; plus the Arbitrum mainnet-fork test suite
  as a non-gating step, since it forks from a public RPC that can rate-limit).
- **Security** (`security.yml`, on push/PR + a weekly Monday cron) — advisory dependency
  audits (`pip-audit`, `cargo-audit`, `npm audit`) and Slither static analysis, none of
  which block merges. The exception is **secret-scan** (gitleaks), which gates on
  push/PR by scanning only the commits just introduced — a leaked credential in a repo
  controlling a live, funded contract is always worth blocking on. The weekly cron run
  additionally sweeps full git history as a non-blocking reminder (this repo has one
  known pre-existing leaked credential pending rotation, so a full-history scan can't
  gate without going permanently red).
- **Dependabot** opens weekly dependency-update PRs, one day per ecosystem (pip, cargo,
  npm × node/contracts, GitHub Actions).
- **Release** (`release.yml`, only on `v*` tag push) builds and packages artifacts
  (Rust hot-path binary, Node source bundle, compiled contract ABI/bytecode) and attaches
  them to a GitHub Release. It never deploys contracts and never touches the live bot —
  deployment stays a deliberate, manual step performed by a human outside CI, unchanged.

Only `actions/*`-authored GitHub Actions are used across these workflows (org policy);
any other tooling is installed directly via pip/cargo/npm/curl.

## Architecture

```
┌──────────────────────────────────────────────────┐
│   python/jdl_flash/  —  Termux engine (package)    │
│   flash_loan_engine.py  · terminal UI, scan/exec   │
│   dryrun.py      · `jdl dryrun`: mainnet paper     │
│                    trades, execution forced off    │
│   dryrun_tui.py  · Dry-Run Cycle dashboard ([d]):  │
│                    paper trades, win/loss, training│
│   training_page.py · `jdl training`: read-only     │
│                    view of the training ledger     │
│   ops.py         · one-shot `jdl` engine ops:      │
│                    scan/quote/size/fx/lanes/risk…  │
│   learning_loop.py · quote/gate/outcome ledger     │
│   config.py      · typed, validating env readers   │
│   venues.py      · USDC/WETH pools on 4 exchanges  │
│   fx_engine.py   · currency loops USDC→…→USDC      │
│   fx_patterns.py · basis/peg/half-life, cadence    │
│   risk_limits.py · pre-trade risk governor         │
│   + advanced toolkit (real quotes only):           │
│     advanced_math · pattern_recognition            │
│     market_analysis · prediction · loan_optimizer  │
│     triangular_scanner · bot_swarm · realness_guard│
│   run anywhere:  pip install -e python/ → flashloan │
├──────────────────────────────────────────────────┤
│   contracts/  —  Solidity (Foundry + Hardhat)      │
│   · NexusFlashReceiver.sol — Aave V3 flash loan    │
│   · ArbitrageLib.sol — SwapStep + helpers          │
│   · FlashZeroGas.sol — unwired, never deployed     │
│   · ProfitPaymaster.sol — EIP-4337 paymaster       │
│   26 files · offline 10/10 · mainnet-fork 7/7      │
├──────────────────────────────────────────────────┤
│   python/flash_supervisor.py — auto-restart daemon │
└──────────────────────────────────────────────────┘
```

## Chains

Arbitrum One for live trading. Arbitrum Sepolia for the full testnet rehearsal
(real flash loans against Aave's Sepolia pool) — see
[`docs/SEPOLIA_DRYRUN.md`](docs/SEPOLIA_DRYRUN.md).

## Get started

### Fresh device — clone, then go

This repo is **private**, so clone it with `git` (which uses your GitHub credentials;
a plain `curl` of the raw URL returns 404). One line takes you from nothing to running:

**Termux (Android):**
```bash
pkg install -y git && \
git clone https://github.com/flipflowglobal/jdl-production-core.git ~/jdl-production-core && \
cd ~/jdl-production-core && ./start.sh
```

**UserLAnd / Ubuntu / WSL:**
```bash
sudo apt update && sudo apt install -y git && \
git clone https://github.com/flipflowglobal/jdl-production-core.git ~/jdl-production-core && \
cd ~/jdl-production-core && ./start.sh
```

> `git clone` on a private repo needs GitHub auth on the device — a Personal Access Token
> (repo scope) at the HTTPS password prompt, `gh auth login`, or an SSH key with the
> `git@github.com:…` URL. `./start.sh` then does the rest (installs deps in place, wires
> `.env`, and runs) — it reuses the clone you just made, it won't clone again.

### Already cloned — one command from the main directory

```bash
./start.sh          # detects your platform, sets everything up, and runs
```

`start.sh` is the single front door. It's a thin, platform-aware dispatcher — it
detects Termux vs. glibc (UserLAnd/Ubuntu/WSL) and delegates to the right installer,
with no duplicated logic. Other verbs:

| Command | What it does |
|---------|--------------|
| `./start.sh` / `./start.sh setup` | First-run setup for your platform (deps, `.env`, verify) |
| `./start.sh start` | Launch the interactive engine |
| `./start.sh test` | Run the test suite (full suite on glibc; Python-only on Termux) |
| `./start.sh verify` | Prove the install can actually execute |
| `./start.sh status` | Daemon liveness, executions, revenue |
| `./start.sh dryrun` | Mainnet paper-trade cycles (`jdl dryrun`): live Arbitrum One quotes, execution forced off, nothing broadcast, no receiver needed |
| `./start.sh training` | Read-only training-data page (`jdl training`) |
| `./start.sh update` | `git pull` + reinstall + re-wire `.env` + refresh the learning/risk schema |
| `./start.sh pro` | Advanced 8-module integrator |
| `./start.sh daemon` | Headless engine loop (no menu) |
| `./start.sh scan\|quote\|edges\|size\|triangular\|fx\|analytics\|calldata\|protocols\|revenue` | One-shot read-only engine operations (`jdl --help`) |
| `./start.sh reconcile\|lanes\|risk\|env\|config\|edge-reality` | Inspection: stuck funds, lanes, risk gate, `.env` states, effective config, edge-reality report |

Extra args pass through: `./start.sh setup --no-start`, `./start.sh test --quick`.

### Go live — every step, one script

```bash
bash scripts/golive.sh      # update → self-test → wallet → RPC → Sepolia rehearsal →
                            # mainnet receiver → dry run → live; resumable
```

Each step is checked, fixed through the normal `jdl` commands (every transaction still
asks you to type the network name), and checked again. It stops with exit code 3 and
says exactly what it needs when it is waiting on you (faucet funds, ETH, dry-run time) —
re-run it and it resumes there. Details: [`README_FLASH.md`](README_FLASH.md#install).

## Quick Start (Termux)

```bash
# Python flash engine
pkg install python git
pip install -e python/        # installs the `flashloan` command
flashloan                     # interactive engine — runs from any directory

# Contracts (Foundry — recommended on Termux)
curl -L https://foundry.paradigm.xyz | bash && foundryup
cd contracts && forge install foundry-rs/forge-std
ARB_RPC_URL=https://arb1.arbitrum.io/rpc forge test --match-path test/NexusFlashReceiver.t.sol -vv
```

Full guides: [`README_FLASH.md`](README_FLASH.md) · [`TERMUX.md`](TERMUX.md) · [`docs/TERMUX_WALKTHROUGH.md`](docs/TERMUX_WALKTHROUGH.md) · [`docs/TERMUX_DEEPDIVE.md`](docs/TERMUX_DEEPDIVE.md) · [`docs/USERLAND.md`](docs/USERLAND.md) · [`contracts/README.md`](contracts/README.md)

## CLI Command Reference

### `jdl` — unified CLI (`python/jdl_flash/cli.py`)

Installed by `pip install -e python/`. Run `jdl --help` or `jdl <command> --help` for details.

| Command | What it does |
|---------|--------------|
| `jdl run` | Launch the interactive engine (same as `flashloan`) |
| `jdl start flashloan` | Plain-English alias for `jdl run` |
| `jdl pro` | Launch the advanced 8-module integrator (same as `flashpro`; menu `[10]` opens the Dry-Run Cycle Dashboard) |
| `jdl swarm` | Run the always-on parallel scanner in the foreground (unattended, no menu) |
| `jdl supervisor [engine\|swarm]` | Run a target under the auto-restart supervisor (default: engine) |
| `jdl wallet new` | Create the owner key on this device; prints only the address (`--replace` backs up first) |
| `jdl wallet address` | Show the address of the key in `~/jdl/.env` |
| `jdl deploy receiver` | Deploy `NexusFlashReceiver.sol` (wallet pays gas) |
| `jdl deploy gelato` | Deploy it gaslessly via Gelato 1Balance — currently unavailable: Gelato retired the relay it uses ([note](README_FLASH.md#gelato-status)) |
| `jdl deploy mock-router [--withdraw]` | Arbitrum Sepolia: deploy/seed (or drain) the test swap router |
| `jdl collect sepolia [--borrow] [--test]` | Put test ETH, USDC and WETH in your wallet (wraps, bridges from Ethereum Sepolia, borrows, or points at faucets and waits); `--test` then runs the Sepolia system test |
| `jdl testnet-flash` | Arbitrum Sepolia: one real flash loan through your receiver, verified on-chain |
| `jdl ready` | Go-live checklist — every precondition for live trading, with what's missing |
| `jdl golive [status\|stop] [--from STEP] [--dry-run-hours H]` | Every go-live step in order, check → fix → re-check, resumable (`scripts/golive.sh` = `jdl update` + this) |
| `jdl connectivity` | Prove each runtime reaches the chain and is on the right chain id |
| `jdl status` | One-shot snapshot: daemon liveness, execution count, revenue |
| `jdl dryrun [--cycles N] [--interval SEC] [--json] [--train-report]` | Run mainnet paper-trade cycles with execution forced off for the whole run: prices live Arbitrum One mainnet values through a contract-free scanner (no deployed contract or receiver address required) and reports the simulated outcome the trade would have had if executed on mainnet — live QuoterV2 quotes, Aave 0.05% premium and live gas — never broadcast and never realized revenue. Trades are sized against a persistent simulated paper account (100,000 USD default starting balance, `PAPER_BALANCE_USD`), checked with risk-adjusted decision math (exact Beta posterior edge confidence, exponential-utility certainty equivalent, fractional Kelly with ruin cap, historical-simulation CVaR, balance notional cap) and approved trades book their simulated net P&L to that account. Prints each cycle's result (`OFFLINE` / `NO_EDGE` / `DRY` / `ERROR`) and explicit `paper_trade`, `decision` and `paper_account` objects in `--json`; `OFFLINE` means no live Arbitrum One mainnet RPC answered (never `TESTNET`, data is never fabricated). Persists quotes/decisions as `dry_run=1` / `live_exec=0`. `--train-report` then prints the read-only learning snapshot. `--cycles 0` runs until Ctrl+C, `--interval` overrides the daemon cadence, `--json` emits NDJSON. The dashboard version is the engine menu `[d]` (`Dry-Run Cycle Dashboard & Training`) or `jdl pro` menu `[10]` (`Dry-Run Cycle Dashboard`), which shows every cycle result and keeps all session results for review |
| `jdl training [--host H] [--port P] [--refresh SEC] [--limit N] [--db PATH] [--out FILE] [--json]` | Read-only page (`/`) + `/data.json` over the learning loop's training data (quotes, gate decisions, risk outcomes, route allocation); never creates or migrates the database. `--out` writes one HTML page and exits, `--json` prints the model and exits |
| `jdl scan [--loan USD] [--json]` | One live best round trip at a loan size; read-only (no ledger writes) |
| `jdl quote [--loan USD] [--json]` | Both directions of every scanned pool |
| `jdl edges [--loan USD] [--json]` | Every pool pair's round-trip profit, ranked (losses included) |
| `jdl size [--lo USD] [--hi USD] [--json]` | Most profitable loan size in a range |
| `jdl triangular [--start SYM] [--amount USD] [--json]` | 3-hop A→B→C→A route enumeration |
| `jdl fx [--json]` | Currency-loop graph, closest loops, pair basis/peg signals |
| `jdl analytics [--samples N] [--json]` | Pattern score, Hurst and volatility regime on a live WETH/USDC series |
| `jdl calldata [--loan USD] [--json]` | Encode the best route into `initiateFlashLoan` calldata |
| `jdl protocols [--json]` | Ranked lending sources with live liquidity |
| `jdl revenue [--limit N] [--json]` | Confirmed revenue and recent ledger rows |
| `jdl config [--json]` | Effective configuration with every secret redacted |
| `jdl risk [status\|reset] [--json]` | Risk gate status, or reset the breaker (never the halt file or the daily ledger) |
| `jdl lanes [--verify] [--json]` | Execution lanes and contract ownership; never prints a key. Exit 0 = configured/verified, 1 = error/mismatch, 2 = unverified |
| `jdl reconcile [--contract ADDR] [--warn-usd N] [--json]` | Check the receiver for stuck funds |
| `jdl env [status\|wire]` | `.env` key states (never values), or fill them from other `.env` files on this machine |
| `jdl daemon` | Run the engine loop headless (no menu; what the supervisor runs) |
| `jdl edge-reality [--json] [--db PATH] [--log PATH] [--env PATH] [--gas-usd N]` | Read-only edge-reality report from daemon logs + ledger |
| `jdl show flashloans [--interval N] [--once]` | Stream live activity/logs (`--once` for a single snapshot) |
| `jdl integrate [--watch] [--interval N]` | Verify wiring: `.env`, RPC, contract, daemon (`--watch` loops) |
| `jdl install` | Detect platform, install every dependency (python/node/hardhat/foundry/rust), auto-wire `.env` |
| `jdl install-swarm-boot` | Install the always-on scanner's boot hook (Termux:Boot, or manual steps elsewhere) |
| `jdl update [--force]` | `git pull` + reinstall + re-wire `.env` + refresh the learning/risk schema — brings `jdl`/`flashloan`/`flashpro` and their state up to date |
| `jdl test [system] [--filter STR]` | Run the full test suite (same suites CI runs); `system` also auto-heals `.env` and retries |

### Dry-Run Cycle Dashboard (engine `[d]` · `jdl pro` `[10]`)

Dry-run scanning is built into the dashboard. Both terminal menus expose the same
interactive **Dry-Run Cycle Dashboard** (`python/jdl_flash/dryrun_tui.py`),
which drives the real `dryrun.run_cycles` path with `LIVE_EXECUTION` forced off
and the scanner's dry-run flag forced on for every cycle, so nothing can
broadcast. For the run it swaps in a **contract-free Arbitrum One mainnet**
scanner (`prepare_paper_market`), so live mainnet quotes are paper-traded even
when the install is configured for Sepolia, and no deployed contract or receiver
address is required; the original feed/scanner and flags are restored in
`finally`. If no live mainnet RPC answers, cycles report `OFFLINE` (never
`TESTNET`, and no data is invented). `jdl dryrun` remains the headless/scriptable
entry to the same cycle path.

Use `[1]` for one mainnet paper-trade cycle, `[2]` for N mainnet paper-trade
cycles, `[3]` for the automated mainnet paper-trade loop until Ctrl+C (using the
`[4]` interval, blank = the daemon's market-aware cadence), `[5]` for the session
results ledger and `[6]` for the read-only learning snapshot.

- **Every result is shown in the dashboard.** Each cycle is streamed as its own
  outcome row as it completes, including cycles produced by the automated loop
  (`[3]`). The session ledger (`[5]`) lists **all** results from the session with
  no row cap, and the dashboard session summary aggregates every cycle.
- **The system learns from every result.** Each real quote and gate decision is
  persisted to the learning ledger with `dry_run=1` / `live_exec=0`, so paper
  trades train the same learning loop as live operation. Training deltas are read
  before and after each run (`quotes`, `clears`, gate decisions, quoted net,
  ledger totals), and `[6]` shows the read-only snapshot (`jdl training` serves
  the same data).
- **The simulated mainnet outcome is explicit.** Each outcome row is built from
  the real cycle result and shows its paper value at quoted prices (`WIN` when
  net > 0, `LOSS` when net < 0, `FLAT` at 0), the EV gate verdict and expected
  value, what the live engine would do with it — `EXECUTE` (value = the quote
  net) only when an edge cleared `MIN_PROFIT_USD`, the EV gate allowed it and the
  paper risk decision approved it; otherwise `SKIP` at `$0` (avoided loss /
  skipped positive quote, with `paper decision denied: CODE` on a risk denial) —
  and its `PAPER` status (`WOULD_EXECUTE`, `GATE_DENIED`, `GATE_UNAVAILABLE`,
  `BELOW_FLOOR`, `NO_OPPORTUNITY`, `RISK_DENIED`, `INSUFFICIENT_BALANCE`).
  `NO DATA` appears when no live mainnet quote was returned (`OFFLINE`/`ERROR`).
  The summary splits **PAPER IF EXECUTED ON MAINNET** (the simulated result if
  the trade had been executed on mainnet, after the Aave premium and live gas),
  **PAPER TRADE (simulated, Arbitrum One mainnet)** aggregates, and **PAPER
  DECISION (floor + EV gate)**. In `--json` the same valuation is attached as
  `paper_trade` with `simulated`, `paper`, `broadcast: false`, `realized: false`
  and `requires_contract: false`.
- **Simulated paper bankroll and risk decision.** Dry-run trades use a
  persistent simulated paper account on chain 42161, initialized at
  `PAPER_BALANCE_USD` (default 100,000 USD) and stored in the engine SQLite
  ledger (`paper_accounts` / `paper_trades`). Each cycle looks for the most
  profitable loan up to the balance and `MAX_LOAN_USD`; live P&L is measured at
  `REAL_LOAN_USD` when `MAXIMISE_REVENUE=0`. A price gap is booked once until it
  closes, and a zero balance skips scanning. Each clearing edge is evaluated by
  `paper_decision.py`: EV gate, exact regularized-incomplete-beta posterior
  `P(edge > break-even)`, exponential-utility certainty equivalent, fractional
  Kelly with a Gottlieb ruin bound, empirical historical-simulation CVaR over
  observed route quote nets (fallback: worst-case gas) and the balance notional
  cap. Approved trades keep `WOULD_EXECUTE` and book their simulated net P&L to
  the account (`paper_account` snapshot in the result and `PAPER ACCOUNT` line
  on the dashboard); denied trades become `RISK_DENIED`, `GATE_DENIED` or
  `INSUFFICIENT_BALANCE`, show `SKIP` with `paper decision denied: CODE`, and
  book nothing.
- **Never realized revenue.** Everything on the dashboard is a **simulated paper
  projection from live Arbitrum One mainnet quotes** — never broadcast and never
  written as revenue: no execution row is recorded. The simulated balance is
  paper capital, not a wallet balance.

### Console scripts (from `python/pyproject.toml`)

| Command | What it does |
|---------|--------------|
| `flashloan` | Interactive terminal engine (scan/exec) |
| `flashpro` | Advanced 8-module integrator |
| `jdl` | Unified CLI (table above) |

### `setup.sh` (repo root — Ubuntu/Debian, Termux, UserLAnd)

| Command | What it does |
|---------|--------------|
| `bash setup.sh` | Install only |
| `bash setup.sh update` | Pull + reinstall + re-wire `.env` + refresh the schema (`jdl update`; a full install if nothing is installed yet) |
| `bash setup.sh rebuild` | Fast refresh of an existing install: package, native extension, `.env`, schema, import check |
| `bash setup.sh run` | Install + launch engine (`jdl start flashloan`) |
| `bash setup.sh test` | Install + run the full test suite (`jdl test`) |
| `bash setup.sh termux` | Termux-specific guided install |
| `bash setup.sh swarm-boot` | Install the always-on parallel-scanner boot hook |

### Python tests (run directly, no `jdl` needed)

| Command | What it does |
|---------|--------------|
| `python3 -m jdl_flash.test_flash_engine` | Flash engine suite (128/128) |
| `python3 -m jdl_flash.test_swarm_runtime` | Swarm runtime suite |
| `python3 -m jdl_flash.test_bot_swarm` | Bot swarm suite |
| `python3 -m jdl_flash.test_wallet_lanes` | Wallet-lanes suite |
| `python3 -m jdl_flash.test_swarm_wiring` | Swarm wiring suite |
| `python3 -m jdl_flash.test_swarm_daemon` | Swarm daemon suite |
| `python3 -m jdl_flash.test_config_validation` | Config validation suite |
| `python3 -m jdl_flash.test_revenue_reconciliation` | Revenue reconciliation suite |
| `python3 -m jdl_flash.test_env_autowire` | `.env` auto-wire suite |
| `python3 -m jdl_flash.test_platform_detect` | Platform detection suite |
| `python3 -m jdl_flash.test_integrate` | `jdl integrate` suite |
| `python3 -m jdl_flash.test_cli` | `jdl` CLI suite |
| `python3 python/test_flash_supervisor.py` | Supervisor suite |
| `python3 python/jdl_native/test_jdl_native.py` | Native (Cython/ctypes) hot-path suite |

### Contracts — Foundry (`contracts/`, `foundry.toml`)

| Command | What it does |
|---------|--------------|
| `curl -L https://foundry.paradigm.xyz \| bash && foundryup` | Install Foundry |
| `forge install foundry-rs/forge-std` | Install the forge-std test lib |
| `forge test` | Run all tests |
| `ARB_RPC_URL=... forge test --match-path test/NexusFlashReceiver.t.sol -vv` | Run one file against a live Arbitrum fork, verbose |
| `forge build` | Compile contracts |

### Contracts — Hardhat (`contracts/package.json`)

| Command | What it does |
|---------|--------------|
| `npm run compile` | `hardhat compile` (solc 0.8.20) |
| `node scripts/build-deploy-artifact.js` | Rebuild `python/jdl_flash/artifacts/NexusFlashReceiver.json` (what `jdl deploy receiver` broadcasts) without Hardhat — works on Termux, byte-identical to Hardhat's output |
| `npm test` | `hardhat test` |
| `npm run test:unit` | Offline contract suite — receiver profitable path + testnet mocks (10/10, no RPC) |
| `npm run test:fork` | Run `test/fork-flash.test.js` against a mainnet fork (7/7) — refuses to run without `ARB_RPC_URL` |
| `npm run deploy:lib:arbitrum` | Deploy `ArbitrageLib` to Arbitrum |
| `npm run deploy:lib:ethereum` | Deploy `ArbitrageLib` to Ethereum |
| `npm run deploy:arbitrum` | Deploy the flash receiver to Arbitrum |
| `npm run deploy:ethereum` | Deploy the flash receiver to Ethereum |

### Using as a dependency

The `contracts/` directory is published as the **`jdl-production-core`** npm package.
Install it from GitHub in any downstream Solidity project:

```bash
npm install flipflowglobal/jdl-production-core
# or pin to a tag:
npm install flipflowglobal/jdl-production-core#v1.0.0
```

Then import in Solidity (Hardhat or Foundry):

```solidity
import "jdl-production-core/contracts/NexusFlashReceiver.sol";
import "jdl-production-core/contracts/ArbitrageLib.sol";
import "jdl-production-core/contracts/interfaces/IAaveV3Pool.sol";
```

For **Foundry**, add the remapping to your `foundry.toml`:

```toml
remappings = [
    "jdl-production-core/=node_modules/jdl-production-core/",
    "@openzeppelin/=node_modules/@openzeppelin/",
]
```

### Node server (`node/package.json`, legacy/optional — skipped on Termux)

| Command | What it does |
|---------|--------------|
| `npm start` | Run the Node API/orchestration server (`src/index.js`) |
| `npm test` | Run the Node test suite (`node --test`) |

### Rust hot-path (`rust/hotpath/`, legacy/optional — skipped on Termux)

| Command | What it does |
|---------|--------------|
| `cargo build --release` | Build the `jdl-hotpath` binary + cdylib |
| `cargo test` | Run the Rust unit tests |
| `cargo clippy -- -D warnings` | Lint (same gate CI uses) |
| `cargo run --release` | Run the `jdl-hotpath` CLI binary |

### Utility scripts (`scripts/`)

| Command | What it does |
|---------|--------------|
| `bash scripts/golive.sh` | Every go-live step from a fresh device to live trading, resumable (`status`, `stop`, `--from STEP`, `--no-update`) |
| `bash scripts/userland-setup.sh` | UserLAnd/glibc one command: setup → **interactive `.env` entry** → verify → start (`--no-apt`, `--no-start`, `-y`) |
| `bash scripts/run-all-tests.sh` | Full cross-language test suite (python + rust + node + solidity), mirroring CI (`--quick`, `--strict`) |
| `bash scripts/termux-install.sh` | One-command Termux install: packages → clone → setup → verify (bootstrap via `git clone`, since this repo is private) |
| `bash scripts/termux-verify.sh` | Assured-execution doctor: proves the engine can run (`--fix`, `--run`, `--quick`) |
| `bash scripts/security-audit.sh` | Grep-based scan for hardcoded secrets, disabled CSP, sensitive logs |
| `bash scripts/start-swarm-daemon.sh` | Foreground launcher for the swarm scanner, under supervision |
| `bash scripts/termux-boot-swarm.sh` | Termux:Boot entry point that starts the swarm on device boot |
| `powershell -File scripts/setup.ps1` | Native Windows dependency installer (used by `jdl install`) |

## Risk controls

Flash loans are atomic, so an unprofitable route reverts on-chain and the
principal is never at risk. What that guarantee does *not* cover is gas: every
reverting broadcast still costs it, and a route broken for a systemic reason (a
stale contract address, a drained pool, an RPC serving wrong state) reverts on
every cycle. Unattended — which is the point of `jdl swarm` under
`flash_supervisor` — that is thousands of gas-burning attempts a day with
nothing to notice or stop it.

`risk_limits.py` sits between "edge found" and "transaction signed", on both the
interactive daemon and the swarm path:

| Control | Env var | Default | Behaviour |
|---------|---------|---------|-----------|
| Circuit breaker | `MAX_CONSECUTIVE_FAILURES` | 3 | N consecutive failed broadcasts pause execution; one success closes it |
| Breaker cooldown | `RISK_COOLDOWN_SEC` / `RISK_COOLDOWN_MAX_SEC` | 60s / 3600s | Doubles per further failure, capped |
| Daily loss cap | `MAX_DAILY_LOSS_USD` | 25 | Halts for the rest of the UTC day once realised P&L is that far down |
| Per-trade ceiling | `MAX_LOAN_USD` | 500000 | No single loan exceeds it |
| Profit floor | `MIN_PROFIT_USD` | 0.50 | Enforced in the swarm's hot-path filter *and* re-checked at the gate |
| Kill switch | `HALT_FILE` | `~/.flash_loan_engine/HALT` | `touch` to halt, `rm` to resume — no signal, no restart |

Two properties make these real rather than decorative:

* **State is persisted in SQLite, not memory.** `flash_supervisor.py` restarts the
  engine on crash; an in-memory breaker would reset on every restart, so the one
  case that most needs the cap — a crash-looping bot — would bypass it entirely.
* **Failures are ledgered.** `executions` only ever recorded *successful* trades,
  so gas burned on failures was invisible to every revenue figure. `risk_events`
  records every attempt (success, failure, blocked), giving a true cost basis.

Config parsing fails closed alongside them: a malformed value (`MIN_PROFIT_USD=0.o1`)
no longer aborts the import of `flash_loan_engine` — and with it every `jdl`
command — but it does disable live execution until fixed, while leaving scanning
and reporting fully usable. `jdl status` shows the current posture and any
malformed values; see `config.py`.

## Tests

| Suite | Command | Result |
|-------|---------|--------|
| **Full suite (all languages, mirrors CI)** | `bash scripts/run-all-tests.sh` | python + rust + node + solidity |
| Python engine | `python3 -m jdl_flash.test_flash_engine` | 128/128 |
| Config readers | `python3 jdl_flash/test_config.py` | 62/62 |
| Risk governor | `python3 jdl_flash/test_risk_limits.py` | 224/224 |
| Python (everything — same as CI) | `jdl test` | all suites |
| Contracts (Foundry) | `forge test` | 7/7 fork |
| Contracts (Hardhat, offline) | `npm run test:unit` | 10/10 |
| Contracts (Hardhat, fork) | `ARB_RPC_URL=… npm run test:fork` | 7/7 fork |

On glibc platforms (UserLAnd / Ubuntu / WSL / macOS) `scripts/run-all-tests.sh` runs every
suite in one shot — see [`docs/USERLAND.md`](docs/USERLAND.md). On Termux only the Python
suite applies (Rust/Node/Foundry are skipped by design).

## Revenue

`NexusFlashReceiver` keeps nothing: every successful trade repays Aave and sweeps
the profit to the owner wallet in the same transaction (`_sweep()`; on the Gelato
relay path the relayer's fee, capped by your signed `maxFee`, comes out first), so
revenue lands in your wallet per trade — there is no balance to withdraw later.

| Where | What it shows |
|-------|---------------|
| `executions` (engine SQLite, `~/.flash_loan_engine/`) | Every trade with its tx hash, written by the engine only once it is confirmed on-chain (receipt `status == 1`, or Gelato `ExecSuccess`) |
| `risk_events` (same database) | Every attempt — success, failure, risk-blocked — so gas burned on failures counts |
| `jdl status` · engine menu `[4]` | Recorded net profit and execution history |
| Engine menu `[r]` | Stuck-funds check: any non-dust token balance left in the receiver means a sequence failed part-way — recover it with `rescueTokens()` / `rescueETH()` |
| Engine menu `[c]` · `jdl integrate` | Live RPC, chain-id and contract wiring check |
| Engine menu `[d]` · `jdl pro` `[10]` | Dry-Run Cycle Dashboard: live Arbitrum One mainnet paper-trade cycles (contract-free, no receiver needed) with execution forced off, every cycle result shown and retained in the session ledger, per-outcome simulated paper win/loss value after Aave premium + live gas, live floor + EV-gate decision/value, risk-adjusted paper decision (posterior edge confidence, certainty equivalent, Kelly + ruin cap, historical CVaR) booked to the persistent simulated paper account (100,000 USD default starting balance), and learning-ledger delta from persisted `dry_run=1` results (simulated projection only, never broadcast and never realized revenue) |

## License

Proprietary — Copyright © 2026 Darcel King. All rights reserved.
