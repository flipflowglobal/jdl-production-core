# Flash-Loan Engine — Operator Guide

Flash-loan arbitrage on **Arbitrum One**, run from a phone (Termux) or any Linux box.
This guide covers the whole path: wallet → Sepolia rehearsal → mainnet deploy →
dry run → live trading → monitoring. Every command here exists (`jdl --help`), and
every setting is one the code reads (`.env.template` lists them all).

## Contents

1. [What it does — and what it doesn't](#what-it-does)
2. [Install](#install)
3. [Create the wallet](#wallet)
4. [Configure `~/jdl/.env`](#configure)
5. [Rehearse on Arbitrum Sepolia](#sepolia)
6. [Deploy on Arbitrum One](#deploy)
7. [Run: dry run first, then live](#run)
8. [Revenue: where the money goes](#revenue)
9. [Execution routes: DIRECT or GELATO](#routes)
10. [Risk controls](#risk)
11. [Swarm mode](#swarm)
12. [Monitoring and logs](#monitoring)
13. [Troubleshooting](#troubleshooting)
14. [Security checklist](#security)
15. [File reference](#files)

---

<a id="what-it-does"></a>
## 1. What it does — and what it doesn't

Each cycle the engine:

1. Quotes **USDC → WETH → USDC** across every USDC/WETH pool holding at least $1,000
   on Arbitrum's Uniswap-V3-style exchanges — Uniswap V3, SushiSwap V3,
   PancakeSwap V3 and Camelot — buying on one pool and selling on another, live,
   through each exchange's own quoter (`eth_call`, no gas). Pools are found
   on-chain from each exchange's factory (`python/jdl_flash/venues.py`). The scan
   costs two quotes per pool: a sell pool's best partner is simply the buy pool
   that returns the most WETH.
2. Searches **currency loops** USDC → X → … → USDC through every currency with a deep
   Uniswap V3 pool (below), and quotes the best few.
3. Nets out Aave V3's flash-loan premium (0.05%; the currency loops read it live),
   keeps the route that nets the most after gas, and stops unless its profit is at
   least `MIN_PROFIT_USD`.
4. Passes the risk gate (kill switch, circuit breaker, daily loss cap, loan ceiling).
5. Simulates the transaction with `eth_call`; a route that would revert is dropped,
   with no gas spent.
6. Broadcasts `NexusFlashReceiver.initiateFlashLoan` (or the Gelato relay variant),
   waits for the receipt, and records the trade **only if it confirmed**
   (`status == 1`).

Trading on SushiSwap, PancakeSwap and Camelot pools needs a receiver with direct
pool swaps (swap step protocol 3, `supportsPoolSwaps()`); receivers deployed
before it can only reach Uniswap V3 pools through the router. The engine checks
the configured receiver and, for an older one, scans Uniswap pools only and says
so — redeploy (`jdl deploy receiver`) to trade every pool. Currency-loop legs are
always Uniswap V3 pools: swapped directly where the receiver can, through the
router otherwise, so they work on either.

On-chain, the receiver borrows USDC from Aave (`flashLoanSimple`), runs every swap of
the route, and reverts the **whole transaction** if the result does not cover loan +
premium — so a bad route can cost gas, never principal. If it succeeds, Aave is
repaid and the entire profit is swept to the owner wallet in the same transaction.

### Currency loops

The currency set is Aave V3's live reserve list on Arbitrum One. Every Uniswap V3 pool
between those currencies is found through the factory. Each currency is priced in USD
along its deepest route, and a pool takes part only if it holds `FX_MIN_POOL_USD`
(default $10,000) in total.

Thin pools matter because they quote stale prices. Through one, a one-unit quote
prices wstETH at $0.23, against about $1,700 through WETH. A loop through such a pool
looks hugely profitable and can never fill. The minimum is on the pool's *total*
value, not its thinner side: a pool that a large trade pushed to one side is nearly
empty on one side, and it is exactly where an arbitrage lives.

In December 2026 that left 14 currencies and about 50 pools: USDC, USDC.e, USDT0,
DAI, GHO, WETH, WBTC, tBTC, ARB, LINK, AAVE, wstETH, rETH and weETH. The euro
stablecoin EURS is an Aave reserve, but it has no deep pool on Arbitrum, so a EUR/USD
loop cannot fill at size.

Each cycle (`fx_engine.py`, `fx_patterns.py`):

1. Reads every pool's `slot0` and liquidity, plus Aave's lendable USDC, in one
   Multicall3 call.
2. Computes every simple loop from USDC of 2 to `FX_MAX_HOPS` swaps, each pool used once.
3. Discards any loop whose spot rates, after pool fees, don't beat Aave's premium. This
   costs no quote. A Uniswap V3 trade only ever moves the price against itself, so the
   spot product is an upper bound on what the loop can return at any size. In an
   efficient market this discards everything; the log shows how far the closest loop
   is, in bps.
4. Sizes each survivor exactly. Within a tick range a Uniswap V3 pool trades like a
   constant-product pool with virtual reserves L/√P and L·√P, so the whole loop is one
   curve, out(x) = a·x / (1 + c·x). Its best loan size is closed-form:
   x* = (√(a / (1+p)) − 1) / c, with p Aave's premium. The in-range math equals
   QuoterV2: on mainnet, 63 of 64 pool directions agreed to under 1 bp.
5. Ranks survivors with signals built for currency markets:
   - **Basis:** the spread between pools quoting the same pair, and its z-score
     against its own history.
   - **Peg:** stablecoin peg deviation.
   - **Half-life:** how fast a dislocation reverts, fitted as an AR(1) /
     Ornstein-Uhlenbeck process. An edge that reverts before a transaction can
     land is discounted by 2^(−latency / half-life).
   - **Regime:** whether the pair just shifted regime.
   - **Learned error:** each loop's estimate error, learned from real quotes, plus a
     UCB bonus so loops that were never quoted still get tried.
6. Quotes the top `FX_VERIFY_PER_CYCLE` leg by leg with QuoterV2, at size. Only
   loops whose estimated profit after gas could reach the floor are quoted. A loop
   that beats the premium by a few bps at spot but can only fill cents is reported,
   not quoted.

A loop becomes a trade only if that real quote, minus Aave's premium and the gas for
that many swaps, clears `MIN_PROFIT_USD`. Pattern signals only decide which
candidates get quoted first; they never create, size or approve a trade. The trade
then goes through the same simulation, risk gate and receipt check as every other.
The last swap carries the floor loan + premium + `MIN_PROFIT_USD`, and the receiver
reverts below it. Menu `[f]` shows the live graph, the closest loops and the pair
signals.

**Cadence.** Dislocations cluster: one large trade knocks a pool out of line, more
often follow, and the gap lasts a few blocks at most. The cycle therefore adapts.
Each event raises a self-exciting (Hawkes) intensity that halves every 60 s. An
event is an edge, a loop worth quoting, or a pair's basis jumping more than 3σ
above its own history. While the intensity is high the cycle shortens from
`CYCLE_SEC` towards `FAST_CYCLE_SEC`, so extra RPC calls are spent only while the
market is moving. The log says when it speeds up and when it relaxes.

What it does **not** do: there is no simulated data on any network, no profit that
was not confirmed on-chain, and no balance accumulating in the contract. In an
efficient market most cycles find no edge; the engine says so (menu `[5]` shows
every pair's live result, losses included).

<a id="install"></a>
## 2. Install

The repository is private, so clone it with git (a PAT at the password prompt,
`gh auth login`, or an SSH key):

```bash
# Termux
pkg install -y git && git clone https://github.com/flipflowglobal/jdl-production-core.git \
  ~/jdl-production-core && cd ~/jdl-production-core && ./start.sh

# UserLAnd / Ubuntu / WSL
sudo apt update && sudo apt install -y git && git clone https://github.com/flipflowglobal/jdl-production-core.git \
  ~/jdl-production-core && cd ~/jdl-production-core && ./start.sh
```

`./start.sh` detects the platform, installs dependencies, creates `~/jdl/.env` from
`.env.template` (mode 0600) and installs the `jdl` command. Later: `jdl update`
(pull, reinstall, re-wire `.env`, refresh the learning/risk schema).

### Or: every step with one script

```bash
cd ~/jdl-production-core && bash scripts/golive.sh
```

It brings the code up to date (`jdl update`), then runs sections 3–7 in order —
self-test, wallet, RPC, Sepolia rehearsal, mainnet receiver, dry run, live — each one
as **check → fix → check again**, through the same `jdl` commands described below:

| Step | Done when |
|------|-----------|
| `selftest` | `jdl test` passes on this device (output in `~/jdl/selftest.log`; cached per commit) |
| `wallet` | `~/jdl/.env` holds a usable key that is not one of the exposed ones (it creates one, or replaces an exposed one after you type `replace`) |
| `rpc` | no exposed RPC key is in use (asks for a new one, without echo) and both Arbitrum One and Arbitrum Sepolia answer |
| `sepolia` | test router, your receiver and a real flash loan on Arbitrum Sepolia, verified on-chain; test tokens returned |
| `mainnet` | your receiver on Arbitrum One, read back on-chain; `jdl ready` passes except *Live execution* |
| `dryrun` | the supervised engine has run with `LIVE_EXECUTION=0` for `--dry-run-hours` (default 72) and logged real cycles |
| `live` | you typed `arbitrum-one live` → `LIVE_EXECUTION=1` → `jdl ready` says READY → supervised engine restarted |

Every transaction still shows its plan and waits for you to type the network name.
When a step needs something only you can do — faucet funds, ETH on Arbitrum One,
the dry-run hours — it says exactly what and exits with code **3**; run the script
again when it's there and it resumes at that step. Code **1** means a step failed
(the reason is printed); **0** means every step is complete. Re-running when
everything is done changes nothing.

```bash
bash scripts/golive.sh status         # which steps are done, receivers, supervisor PID
bash scripts/golive.sh stop           # stop the supervised engine
bash scripts/golive.sh --from mainnet # start at a later step
bash scripts/golive.sh --no-update    # skip `jdl update`
```

`~/jdl/golive.json` keeps only what can't be read back from the chain: the receiver
address per chain, the dry-run clock, the supervisor PID and the last self-tested
commit — never a key.

<a id="wallet"></a>
## 3. Create the wallet

```bash
jdl wallet new
```

Generates the owner key **on this device**, writes it to `~/jdl/.env` as
`PRIVATE_KEY` and prints only the address. The key is never shown. If a key is
already there it refuses; `jdl wallet new --replace` first backs the file up to
`~/jdl/.env.bak-<UTC time>` (0600) and tells you the old address so you can move
anything it held. `jdl wallet address` shows the current address any time.

Never paste a private key into a chat, an email or a ticket. A key that has been
seen anywhere else is compromised: create a new one and move the funds.

<a id="configure"></a>
## 4. Configure `~/jdl/.env`

`.env.template` documents every key with its default. The ones that matter:

| Key | Default | Meaning |
|-----|---------|---------|
| `PRIVATE_KEY` | — | Owner/executor key — set by `jdl wallet new` |
| `CHAIN_ID` | `42161` | `42161` Arbitrum One (trading) · `421614` Arbitrum Sepolia (rehearsal). Anything else blocks execution |
| `RPC_URL` / `ALCHEMY_ARB_KEY` | built-in public failover pool | Arbitrum RPC; extra endpoints (`RPC_URL2…`, `RPC_FALLBACKS`, `ALCHEMY_KEY_*`) are tried first, then the chain's verified public pool (5 mainnet / 4 Sepolia endpoints). `RPC_URL_SEPOLIA` is used on `CHAIN_ID=421614` |
| `FLASH_CONTRACT_ADDRESS` | unset | Your `NexusFlashReceiver` (from `jdl deploy receiver`) |
| `LIVE_EXECUTION` | `0` | `0` dry run (real quotes and calldata, nothing sent) · `1` broadcast |
| `MIN_PROFIT_USD` | `0.50` | Minimum projected profit after the Aave premium |
| `REAL_LOAN_USD` | `10000` | Loan size per trade |
| `PAPER_BALANCE_USD` | `100000` | Starting simulated USD balance of the persistent dry-run paper account on chain 42161 (paper capital only — never a wallet balance, never realized; `PAPER_STARTING_BALANCE_USD` accepted as alias). Dry-run scan notional is capped by this balance and approved paper trades book simulated net P&L to it |
| `MAXIMISE_REVENUE` | `0` | `1` = size each loan to its most profitable amount, $100 up to `MAX_LOAN_USD` |
| `MAX_LOAN_USD` | `500000` | Hard per-loan ceiling (also enforced by the risk gate) |
| `MIN_GAS_ETH` | `0.05` | DIRECT route: wallet ETH floor checked before signing |
| `GELATO_ENABLED` | `0` | `1` = gasless route (Gelato pays gas from profit) |
| `MAX_DAILY_LOSS_USD` | `25` | Halt for the UTC day once realised P&L is this far down |
| `FX_ENABLED` | `1` | Search currency loops each cycle (section 1) |
| `FX_MAX_HOPS` | `3` | Longest currency loop, in swaps (2–4) |
| `FX_MIN_POOL_USD` | `10000` | A pool takes part only if it holds this many USD in total |
| `FX_VERIFY_PER_CYCLE` | `3` | Loops quoted with QuoterV2 per cycle (only ones that beat the premium at spot) |
| `FX_MIN_LOAN_USD` | `100` | Smallest size a loop is quoted at; the largest is `REAL_LOAN_USD` (or `MAX_LOAN_USD` with `MAXIMISE_REVENUE=1`) |
| `FX_EXTRA_TOKENS` | — | Extra currencies beyond Aave's reserves (comma-separated addresses) |
| `CYCLE_SEC` | `15` | Seconds between scan cycles while the market is quiet |
| `FAST_CYCLE_SEC` | `2` | Shortest cycle while dislocations are appearing (see section 1) |

`jdl integrate` shows which values are still missing; `jdl status` lists any
malformed value (a malformed value disables live execution until fixed).

<a id="sepolia"></a>
## 5. Rehearse on Arbitrum Sepolia

Run a real flash loan on the testnet before risking anything — full walkthrough in
[`docs/SEPOLIA_DRYRUN.md`](docs/SEPOLIA_DRYRUN.md). One command funds the wallet and
runs it:

```bash
jdl collect sepolia --test
```

`jdl collect sepolia` puts the test ETH, USDC and WETH in the wallet. It wraps WETH
from your ETH, and bridges Ethereum Sepolia ETH through Arbitrum's Inbox. It can
borrow the USDC from Aave's Sepolia market, or point you at Circle's faucet. For the
rest it lists the faucets and waits until the funds arrive. `--test` then runs the
steps below, the same as `jdl golive --from sepolia --stop-after sepolia`:

```bash
jdl deploy mock-router     # Sepolia has no router with the receiver's exactInputSingle ABI; seeds a test one
jdl deploy receiver        # a NexusFlashReceiver wired to Aave's Sepolia Pool + that router
#   → set FLASH_CONTRACT_ADDRESS in ~/jdl/.env to the printed address
jdl testnet-flash          # borrows from Aave Sepolia, trades, repays, verifies the profit on-chain
jdl deploy mock-router --withdraw   # afterwards: return the seeded test tokens
```

Every broadcast shows the full plan and asks you to type the network name
(`arbitrum-sepolia`) to confirm. The engine daemon itself does not scan on Sepolia —
its routes are Arbitrum One pools — and says so rather than pretending.

<a id="deploy"></a>
## 6. Deploy on Arbitrum One

1. `CHAIN_ID=42161`, a working RPC, and ETH on Arbitrum One in the wallet for the
   deploy gas — about 0.00004 ETH at 0.02 gwei (≈1.7M gas); send ~0.0001 for headroom.
2. Deploy:
   ```bash
   jdl deploy receiver        # wallet pays the deploy gas
   ```
   `jdl deploy gelato` (gasless, via Gelato 1Balance) is currently unavailable — see
   [the Gelato note](#gelato-status). It stops before asking for confirmation and
   says so; nothing is sent or billed.
   The script checks every constructor address has code, shows the plan, asks you to
   type `arbitrum-one`, and after mining reads back `owner()`, `AAVE_POOL()` and
   `UNISWAP_V3_ROUTER()` to prove the contract is wired as intended.
3. Set `FLASH_CONTRACT_ADDRESS` in `~/jdl/.env` to the printed address.
4. `jdl ready` — fix what it reports until the only check left failing is
   **Live execution enabled**: that one passes only with `LIVE_EXECUTION=1`, which
   comes after the dry run (section 7). It checks config, RPC, chain id, the signing
   key, that `FLASH_CONTRACT_ADDRESS` has code, funding for the active route, the
   profit floor, and that the daemon has live routes on this chain. (Ownership is
   proven at deploy time, by the read-back in step 2.)

`FlashZeroGas.sol` and `ProfitPaymaster.sol` in `contracts/` are not used by the
engine — deploy only `NexusFlashReceiver`.

<a id="run"></a>
## 7. Run: dry run first, then live

```bash
jdl start flashloan          # interactive dashboard (same as: jdl run, flashloan)
```

| Key | Action |
|-----|--------|
| `[1]` | Start the automation loop (quote → risk gate → simulate → execute) |
| `[2]` | Scan now — best live round trip |
| `[3]` | Execution route — DIRECT/GELATO, whether it can sign now, trades per route |
| `[4]` | Revenue log — confirmed trades |
| `[5]` | Live edge table — each pool's best round trip, quoted now, losses included |
| `[6]` | System status |
| `[7]` | Configuration — which keys are set |
| `[8]` | Run the engine test suite |
| `[9]` | Flash-loan sources on Arbitrum with live liquidity (the receiver uses Aave V3) |
| `[d]` | **Dry-Run Cycle Dashboard & Training** — the in-dashboard mainnet paper trade: stream every cycle result, retain all results in the session ledger, simulated mainnet paper win/loss value, live floor + EV-gate decision, learning-ledger delta and training snapshot |
| `[c]` | Test the on-chain connection |
| `[x]` | Build the exact `initiateFlashLoan` calldata for the live best route (not sent) |
| `[q]` `[o]` `[t]` | Real quote scan · optimal loan sizing · triangular 3-hop scan |
| `[f]` | Currency loops — live currency graph, closest loops, pair basis/peg, verified edges |
| `[v]` | Analytics over a live price series |
| `[s]` | Swarm scan (parallel workers) |
| `[r]` | Stuck-funds check on the receiver |

Start with `LIVE_EXECUTION=0`: the loop builds real calldata for every real edge
and reports `DRY-RUN` instead of sending. Leave it for a few days and read `[5]`
and the log: if the edges you see would not have covered gas, live mode would not
have earned either.

### Mainnet paper-trade dry-run cycles (`jdl dryrun`)

The dry-run scan is built into the engine dashboard: press `[d]` from
`jdl start flashloan` / `jdl run` (menu label **Dry-Run Cycle Dashboard &
Training**), or `[10]` in `jdl pro`, to open the **Dry-Run Cycle Dashboard**.
`jdl dryrun` below is the headless/scriptable entry to the same cycle path.

To see what the engine actually sees right now without waiting on a daemon — and
**without ever broadcasting**, even if `LIVE_EXECUTION=1` — run:

```bash
jdl dryrun                        # one mainnet paper-trade cycle; flags restored afterwards
jdl dryrun --cycles 0             # continuous until Ctrl+C, daemon cadence
jdl dryrun --cycles 0 --interval 5 --json   # NDJSON: one JSON object per cycle
jdl dryrun --cycles 0 --train-report        # continuous + the learning snapshot at the end
```

Every cycle paper-trades **live Arbitrum One mainnet** values: the run swaps in
a contract-free mainnet scanner (`prepare_paper_market`, no deployed contract or
receiver address required — observed pools only) and executes the real path (RPC
failover, QuoterV2 quotes, FX loop search, EV/learning gate, ABI calldata when
web3 is available). The simulated outcome the trade **would have had if executed
on mainnet** is priced from those live quotes after the Aave 0.05% premium and
live gas — it is clearly labelled simulated/paper and is never broadcast and
never realized revenue. Each cycle prints its result: `OFFLINE` (no live
Arbitrum One mainnet RPC answered — no fabricated data), `NO_EDGE` (real best
quote shown even below `MIN_PROFIT_USD`), `DRY` (edge cleared the floor: gate
verdict and calldata status, nothing sent) or `ERROR`. In `--json` each cycle
also carries an explicit `paper_trade` object (`status`: `WOULD_EXECUTE`,
`WOULD_REVERT`, `GATE_DENIED`, `GATE_UNAVAILABLE`, `BELOW_FLOOR`,
`NO_OPPORTUNITY`, `RISK_DENIED`, `INSUFFICIENT_BALANCE`; plus
`chain_id: 42161`, `aave_premium_usd`, `usdc_out_usd`, `net_usd`, and
`simulated`/`paper`/`broadcast: false`/`realized: false`/`requires_contract:
false`), or `null` when no live quote was produced. Execution is forced off for
the whole run and the engine/scanner flags (and the original feed/scanner) are
restored in `finally`. Each real quote and gate decision is persisted with
`dry_run=1` / `live_exec=0`, feeding the learning loop without being counted as
live revenue. Exit codes: `0` done or interrupted, `2` invalid arguments.

Dry-run trades are sized against a persistent **simulated paper account**
(`paper_account.py`): one simulated USD balance per chain on Arbitrum One
(42161), initialized at `PAPER_BALANCE_USD` (default **100,000 USD**, stored in
`paper_accounts` / `paper_trades` in the engine SQLite ledger; `simulated`,
`paper`, `realized: false`, `broadcast: false`). Each cycle looks for the most
profitable loan up to the current balance and `MAX_LOAN_USD`. With
`MAXIMISE_REVENUE=0` the live engine borrows `REAL_LOAN_USD`, so the same route is
also simulated at that amount and `mainnet_pnl_usd` is its result
(`live_loan_usd`). A price gap is booked once (`ALREADY_BOOKED` afterwards) until
a scan finds no edge, and a trade whose gas has no live price is not booked
(`GAS_UNAVAILABLE`). A zero balance skips the scan with `NO_EDGE` and the reason `simulated paper
balance $0.00 — cannot fund a trade`. Before a base `WOULD_EXECUTE` trade is
booked, `paper_decision.py` applies risk-adjusted decision mathematics to the
real quote and EV-gate verdict: the EV gate, exact regularized-incomplete-beta
posterior `P(edge > break-even fill probability)`, exponential-utility certainty
equivalent, fractional Kelly with a Gottlieb ruin bound, empirical
historical-simulation CVaR over observed route quote nets (fallback: worst-case
gas loss) and the balance notional cap. The verdict appears as `decision`
(`approved`, `code`, `reason`, `p_fill_lower`, `p_edge_positive`,
`expected_value_usd`, `certainty_equivalent_usd`, `kelly_fraction`,
`recommended_risk_usd`, `tail_cvar_usd`, `tail_basis`) and the account snapshot
as `paper_account`. Approved trades keep `WOULD_EXECUTE` and book their
simulated net (`profit - gas`, or the settled mainnet-simulation net when exact)
so the balance persists across cycles and runs; denied trades become
`RISK_DENIED`, `GATE_DENIED` or `INSUFFICIENT_BALANCE` with
`would_execute: false`, `mainnet_pnl_usd: 0` and no booking. The simulated
balance is paper capital, never a wallet balance and never realized revenue.

At the end, the footer aggregates the per-cycle paper values into a **simulated
projection** (sum profit after the Aave premium, sum gas, sum net, best quote,
gate allow/deny, EV and paper-trade counts/statuses). It is a simulated result
from live Arbitrum One mainnet quotes, never a broadcast and never realized
revenue. `--train-report` then prints the read-only learning snapshot, so you
can see what the loop learned from the run:

```bash
jdl dryrun --cycles 0 --train-report
```

A Sepolia-configured install (`CHAIN_ID=421614`) still paper-trades live
Arbitrum One mainnet values — the dry-run market is independent of the
configured chain, and `OFFLINE` (not `TESTNET`) is reported when no mainnet RPC
answers. Use `jdl testnet-flash` to rehearse the transaction path on Sepolia with
test funds. Non-dry engine runs on Sepolia still report `TESTNET` and scan
nothing.

### Interactive dry-run cycle dashboard (engine `[d]` / `jdl pro` `[10]`)

For an interactive session, open the shared **Dry-Run Cycle Dashboard** from the
engine menu `[d]` or from `jdl pro` menu `[10]`. The dashboard drives the same
mainnet paper-trade `dryrun.run_cycles` path with the execution lock forced on
for every cycle:

| Key | Action |
|-----|--------|
| `[1]` | Run 1 mainnet paper-trade cycle (records `dry_run=1` quotes/decisions) |
| `[2]` | Run N mainnet paper-trade cycles (prompts for N >= 1) |
| `[3]` | Automated mainnet paper-trade loop until Ctrl+C |
| `[4]` | Set interval seconds (blank = the daemon's market-aware cadence) |
| `[5]` | All results for this session — wins & losses ledger (no row cap) |
| `[6]` | Read-only learning-ledger training snapshot |
| `[0]` | Back |

- **All results are visible.** Every cycle prints its outcome row to the
  dashboard as it completes — including every cycle from the automated `[3]`
  loop — and the session ledger (`[5]`) lists every result from the session, not
  just the latest ones. The dashboard session line and `THIS RUN`/`SESSION TOTAL`
  summaries aggregate every cycle.
- **The system learns from the results.** Each real quote and gate decision is
  persisted to the learning ledger with `dry_run=1` / `live_exec=0`. After each
  run the dashboard reads the snapshot before and after and prints the real
  delta (quotes, clears, gate decisions, quoted net, ledger totals); `[6]` and
  `jdl training` expose the accumulated training data read-only.

Each outcome row shows the simulated paper value the trade would have had **if
executed on mainnet** (`net = QuoterV2 round-trip on Arbitrum One mainnet − Aave
premium − live gas estimate`; `WIN` if positive, `LOSS` if negative, `FLAT` at
zero), its explicit `PAPER` status (`WOULD_EXECUTE`, `GATE_DENIED`,
`GATE_UNAVAILABLE`, `BELOW_FLOOR`, `NO_OPPORTUNITY`, `RISK_DENIED`,
`INSUFFICIENT_BALANCE`), the EV-gate verdict and `expected_value_usd`, the
risk-adjusted paper decision code, and the live engine decision: `EXECUTE` with
value = the quote net only when an edge cleared `MIN_PROFIT_USD`, the gate
allowed it and the paper risk decision approved it; otherwise `SKIP` at `$0`
(with avoided loss / skipped positive quote totals; a paper risk denial shows
`paper decision denied: CODE`), or `NO DATA` when no live mainnet quote existed
(`OFFLINE`/`ERROR`). Every cycle is sized against and, when approved, booked to
the persistent simulated paper account (starts at `PAPER_BALANCE_USD`, 100,000
USD default on chain 42161) with exact Beta posterior edge confidence,
exponential-utility certainty equivalent, fractional Kelly + ruin cap and
historical-simulation CVaR; the dashboard shows the simulated balance, trades,
wins/losses and P&L (`PAPER ACCOUNT` line, never a wallet balance). The
dashboard separates `PAPER IF EXECUTED ON MAINNET`, `PAPER TRADE (simulated,
Arbitrum One mainnet)` and `PAPER DECISION (floor + EV gate)` and states on every
summary that the values are a simulated paper projection, never broadcast and
never realized revenue (no contract required).

### Unattended

Then set `LIVE_EXECUTION=1`, run `jdl ready` — now it must say **READY** — and run
it unattended:

```bash
jdl supervisor               # auto-restarts the engine on crash (max 20/hour)
jdl supervisor swarm         # or: supervise the parallel scanner instead
```

The supervisor runs the engine headless (`python -m jdl_flash.engine_daemon`: the
automation loop of `[1]`, no menu) and logs to `~/.flash_loan_engine/daemon.log`.
On Termux, `termux-wake-lock` keeps Android from suspending it (`golive.sh` takes it
for you).

As a systemd service (Linux):

```ini
[Unit]
Description=JDL flash-loan engine
After=network-online.target

[Service]
Type=simple
User=YOUR_USER
ExecStart=/bin/bash -lc 'source ~/.flash_venv/bin/activate && jdl supervisor'
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

<a id="revenue"></a>
## 8. Revenue: where the money goes

`NexusFlashReceiver` keeps nothing. `initiateFlashLoan` borrows, trades, repays Aave
and then sweeps the contract's whole balance of the loan asset to the owner — in
one transaction. Profit is in your wallet the moment the trade confirms; there is
no withdrawal step and no threshold.

- `jdl status` / menu `[4]`: confirmed trades and net profit from the engine's
  ledger (`~/.flash_loan_engine/flash.db`, table `executions`). The figure is the
  projected profit at quote time minus estimated gas; the wallet balance is the
  final truth.
- Menu `[r]`: reads the receiver's live token balances. Anything above dust means a
  sequence failed part-way; recover it with `rescueTokens()` / `rescueETH()`
  (owner-only).

<a id="routes"></a>
## 9. Execution routes: DIRECT or GELATO

The route is set by configuration and recorded on every trade (`gas_method`):

| Route | When | Gas | Needs |
|-------|------|-----|-------|
| `DIRECT` | `GELATO_ENABLED=0` | Paid by the wallet in ETH | ETH ≥ `MIN_GAS_ETH` plus the tx's max fee, or the broadcast is skipped |
| `GELATO` | `GELATO_ENABLED=1` | Paid by Gelato, reimbursed from that trade's profit | Nothing in the wallet; the fee is capped by an owner-signed `maxFee` (`GELATO_MAX_FEE_USD6`, default half the projected profit, min $0.20) so it can never exceed the profit |

<a id="gelato-status"></a>
**Gelato status (December 2026): use `DIRECT`.** The GELATO route and `jdl deploy
gelato` call Gelato's legacy relay API (`api.gelato.digital`), which has been
retired: the domain no longer resolves anywhere, and the older
`relay.gelato.network` host's certificate expired in April 2025. Gelato now offers
an ERC-4337 paymaster/bundler instead, a different interface this system does not
implement. `jdl ready` blocks `GELATO_ENABLED=1` with this reason (`gelato_relay`
check), rather than reporting READY for a setup that cannot send a trade.

<a id="risk"></a>
## 10. Risk controls

Checked before every broadcast, persisted in SQLite so a restart can't reset them:
circuit breaker (`MAX_CONSECUTIVE_FAILURES`, exponential cooldown), daily loss cap
(`MAX_DAILY_LOSS_USD`, gas from failures included), per-loan ceiling
(`MAX_LOAN_USD`), profit floor (`MIN_PROFIT_USD`), and a kill switch:

```bash
touch ~/.flash_loan_engine/HALT     # halt now, no restart needed
rm ~/.flash_loan_engine/HALT        # resume
```

Details and defaults: [`README.md` → Risk controls](README.md#risk-controls).

<a id="swarm"></a>
## 11. Swarm mode

`[s]` (interactive) or `jdl swarm` / `jdl supervisor swarm` (unattended) run N scan
workers over disjoint slices of the route universe (token pairs × fee tiers), so N
workers cover N× the market per tick with no overlap. Their RPC round-trips run in
threads and genuinely overlap. `SWARM_WORKERS=auto` (CPU cores), `max` (4×cores,
≤32) or a number.

Parallel **execution** needs several wallets: on-chain, one wallet's transactions
are serialized by nonce. Set `SWARM_KEYS` and `SWARM_CONTRACTS` (index-aligned; each
wallet must own its own receiver). Unset, the swarm uses the single wallet. It is
scan-only unless `LIVE_EXECUTION=1`, and it passes through the same risk gate.

On Android, `jdl install-swarm-boot` installs a Termux:Boot hook that restarts the
supervised swarm after a reboot, holding a wake-lock.

<a id="monitoring"></a>
## 12. Monitoring and logs

| What | Where |
|------|-------|
| Snapshot: daemon, trades, revenue, risk posture | `jdl status` |
| Live activity + log tail | `jdl show flashloans` |
| Wiring check (`.env`, RPC, contract, daemon) | `jdl integrate [--watch]` |
| Go-live checklist | `jdl ready` |
| Ledger | `~/.flash_loan_engine/flash.db` (`executions`, `risk_events`, `quote_observations`, `learning_decisions`) |
| Training-data page (read-only) | `jdl training` → `http://127.0.0.1:8788/` and `/data.json` |
| One-shot read-only engine ops | `jdl scan`, `quote`, `edges`, `size`, `triangular`, `fx`, `analytics`, `calldata`, `protocols`, `revenue` (`jdl --help`) |
| Stuck funds in the receiver | `jdl reconcile [--contract 0x…] [--warn-usd N]` |
| Execution lanes / contract ownership | `jdl lanes [--verify]` — never prints a key; exit 2 means unverified |
| Risk gate / breaker reset | `jdl risk` / `jdl risk reset` (the halt file and daily ledger stay) |
| `.env` key states / wiring it | `jdl env status` (no values) / `jdl env wire` |
| Effective configuration (secrets redacted) | `jdl config` |
| Edge reality from logs + ledger | `jdl edge-reality` |
| Supervised daemon log / PID | `~/.flash_loan_engine/daemon.log` / `daemon.pid` |

`jdl training` serves a script-free HTML page (auto-refreshes every 5 s via meta
refresh) and a strict-JSON `/data.json` of the learning loop's data: quote
observations, gate decisions, risk outcomes and per-route scan allocation. It is
strictly read-only — SQLite is opened `mode=ro` with `PRAGMA query_only=ON`, a
missing database is reported as `missing` and never created, and no tables are
created or migrated. States are honest: `ok`, `empty`, `missing`, `corrupt`,
`unreadable`. Options: `--host` (default `127.0.0.1`; the page has no
authentication, so bind `0.0.0.0` only on a trusted network), `--port` (default
8788, `0` = ephemeral), `--refresh` (seconds, `0` disables), `--limit` (recent
rows per table, default 100), `--db PATH` (default engine `DB_PATH`), and the
mutually exclusive `--out FILE` (render one page atomically and exit) or
`--json` (print the model and exit).

```bash
sqlite3 ~/.flash_loan_engine/flash.db \
  "SELECT datetime(ts,'unixepoch'), gas_method, net_usd, tx_hash FROM executions ORDER BY ts DESC LIMIT 20;"
```

A ledger that can't be read shows as `unavailable (reason)` — never as $0.00.

<a id="troubleshooting"></a>
## 13. Troubleshooting

| Symptom | Cause and fix |
|---------|---------------|
| `jdl: command not found` | Run `./start.sh` (or `pip install -e python/` in the venv), then open a new shell |
| `● OFFLINE` / "no live RPC" | Set `RPC_URL` or `ALCHEMY_ARB_KEY`; test with `[c]` or `jdl connectivity` |
| "Arbitrum Sepolia: the scan routes are Arbitrum One pools…" | Expected for a non-dry engine run with `CHAIN_ID=421614` — use `jdl testnet-flash` there. `jdl dryrun` / the `[d]` dashboard paper-trade live Arbitrum One mainnet instead (and report `OFFLINE`, never `TESTNET`, if no mainnet RPC answers) |
| Every cycle "no edge detected" | Normal in an efficient market; `[5]` shows how far each pair is from profitable |
| `DRY-RUN` and nothing sent | `LIVE_EXECUTION=0`, or a config problem disabled it — `jdl status` lists why |
| `RISK BLOCK` | The reason is printed; `jdl status` shows the breaker, the daily P&L and the kill switch |
| "not broadcast — pre-flight simulation says this route would revert" | The edge vanished between quote and send; nothing was spent |
| DIRECT route skips with "short … ETH" | Fund the wallet above `MIN_GAS_ETH` (the GELATO route is [unavailable](#gelato-status)) |
| Receiver calls revert `OwnableUnauthorizedAccount` | `FLASH_CONTRACT_ADDRESS` is owned by another wallet — deploy your own receiver |

<a id="security"></a>
## 14. Security checklist

- [ ] Create the key with `jdl wallet new` on the device that will use it; never paste it anywhere.
- [ ] Use a dedicated wallet; keep only what the active route needs in it.
- [ ] `~/jdl/.env` stays 0600 and outside the repo; keep an offline copy you control.
- [ ] Rotate any RPC/Gelato API key that has ever been shared.
- [ ] Rehearse on Sepolia, then run a mainnet dry run before `LIVE_EXECUTION=1`.
- [ ] Keep `MAX_DAILY_LOSS_USD` small at first; know where the kill switch is.

<a id="files"></a>
## 15. File reference

```
jdl-production-core/
├── start.sh, setup.sh              # install / launch
├── scripts/golive.sh               # every go-live step in order (`jdl golive`)
├── .env.template                   # every setting the code reads
├── contracts/contracts/
│   ├── NexusFlashReceiver.sol      # the deployed executor (Aave V3 flash loan + swaps)
│   ├── ArbitrageLib.sol            # SwapStep encoding + helpers
│   └── testnet/                    # MockV3Router / MockAavePool for the Sepolia rehearsal
├── python/
│   ├── flash_supervisor.py         # auto-restart supervisor (`jdl supervisor`)
│   └── jdl_flash/
│       ├── flash_loan_engine.py    # engine, dashboard, executors
│       ├── cli.py                  # the `jdl` command
│       ├── ops.py                  # one-shot `jdl` engine operations (read-only reports + exit codes)
│       ├── dryrun.py               # `jdl dryrun`: mainnet paper trades, execution forced off
│       ├── dryrun_tui.py           # engine [d] / pro [10] Dry-Run Cycle Dashboard
│       ├── training_page.py        # `jdl training`: read-only training-data page/JSON
│       ├── learning_loop.py        # quote/decision/outcome persistence + routing
│       ├── golive.py               # `jdl golive`: the go-live steps, resumable
│       ├── engine_daemon.py        # the headless loop `jdl supervisor` runs
│       ├── fx_engine.py            # currency loops: live graph, bound, sizing, QuoterV2 verification
│       ├── fx_patterns.py          # currency pattern signals that rank which loops are quoted
│       ├── risk_limits.py          # pre-trade risk gate
│       ├── wallet.py               # `jdl wallet`
│       ├── deploy_receiver.py, deploy_gelato.py, deploy_mock_router.py
│       ├── test_testnet_flashloan.py   # `jdl testnet-flash`
│       └── readiness.py            # `jdl ready`
└── docs/SEPOLIA_DRYRUN.md          # testnet walkthrough
```
