# Arbitrum Sepolia rehearsal — fund the wallet, run a real flash loan

**Goal:** before anything touches real money, broadcast **real** Arbitrum Sepolia
transactions from your own wallet, on your own phone, through the same code paths
mainnet uses:

- your key, signing on this device;
- your `NexusFlashReceiver`, deployed by you;
- a flash loan from **Aave's real Sepolia Pool**, repaid with its premium, the
  profit swept to your wallet and verified on-chain.

What it does *not* prove is real-market profitability: Sepolia has no liquid
markets, so the swap venue is a `MockV3Router` you deploy and seed yourself. The
mainnet-fork suites cover the market side.

Two commands do everything:

```bash
jdl collect sepolia --test        # fund the wallet, then run the system test
```

or, as part of the full go-live runbook, `jdl golive` (its `sepolia` step runs the same
thing).

---

## Where your settings live

| Path | What | Touched by |
|---|---|---|
| `~/jdl-production-core/` | The code (a git clone) | `git pull`, `jdl update` |
| `~/jdl/.env` | **All** settings and your private key (mode 0600) | you, `jdl wallet`, `jdl golive`, the deploy scripts |
| `~/jdl/golive.json` | Receiver address per chain, dry-run clock — never a key | `jdl golive` |

There is **no `.env` in the repo folder**, and there should never be one: the key file
lives outside the code so an update can't overwrite it and git can't commit it.

`jdl golive` switches `~/jdl/.env` between networks itself: it sets `CHAIN_ID` and that
chain's own receiver at each step. If you switch by hand, keep the copy inside `~/jdl/`:

```bash
cp ~/jdl/.env ~/jdl/.env.mainnet      # before switching to Sepolia
nano ~/jdl/.env                       # CHAIN_ID=421614, remove FLASH_CONTRACT_ADDRESS
cp ~/jdl/.env.mainnet ~/jdl/.env      # to switch back
```

## 0. A wallet of your own

```bash
jdl wallet new          # generates the key ON this device; prints only the address
```

If it says a key already exists, see which address it controls with
`jdl wallet address`. If that is `0x750d…C618` or `0x49Bd…E8aE`, the key was exposed
— anyone who saw it can take what it holds — so replace it:
`jdl wallet new --replace` backs up the old file to `~/jdl/.env.bak-<time>` first.

## 1. Collect test funds — `jdl collect sepolia`

The rehearsal needs, on Arbitrum Sepolia:

| | How much | Where it comes from |
|---|---|---|
| **ETH** (gas) | `COLLECT_GAS_ETH`, default 0.002 — about ten transactions, with a wide margin at today's ~0.02 gwei | A faucet. Arbitrum Sepolia ETH can be sent straight to the wallet; **Ethereum Sepolia ETH is bridged for you** |
| **WETH** | Matched to the USDC at Aave's oracle price | **Wrapped from your ETH** — the test WETH is a WETH9 |
| **USDC** | `COLLECT_USDC`, default 10 | **Circle's faucet** (this test USDC is Circle's own), **or borrowed** from Aave's Sepolia market |

`jdl collect sepolia` reads the balances on chain and does what it can:

1. **ETH short, Ethereum Sepolia funded** → deposits it into Arbitrum's Inbox
   (`depositEth`, `0xaAe2…ae21`). The same address is credited on Arbitrum Sepolia
   about 10–15 minutes later; the command waits for it.
2. **ETH short, nothing to bridge** → lists the faucets, copies your address to the
   clipboard (with Termux:API) and waits for the ETH to arrive:
   - Arbitrum Sepolia: [Alchemy](https://www.alchemy.com/faucets/arbitrum-sepolia),
     [QuickNode](https://faucet.quicknode.com/arbitrum/sepolia),
     [Chainlink](https://faucets.chain.link/arbitrum-sepolia)
   - Ethereum Sepolia (then bridged): [Google Cloud](https://cloud.google.com/application/web3/faucet/ethereum/sepolia),
     [PoW faucet](https://sepolia-faucet.pk910.de)

   Some faucets ask you to sign in, or for a small mainnet balance on the address.
3. **WETH short** → wraps that much of your ETH.
4. **USDC short** → asks which way:
   - press Enter for [Circle's faucet](https://faucet.circle.com) (choose Arbitrum
     Sepolia, paste the address) and the command waits; or
   - type `borrow` to borrow it from Aave's Sepolia market against test WETH
     supplied as collateral worth **twice** the loan (health factor ≈ 1.5). It is a
     testnet debt with nothing of value behind it. This route needs more ETH, for the
     collateral.

Every transaction is listed first and only sent after you type the network's name
(`arbitrum-sepolia`, or `ethereum-sepolia` for the bridge deposit). Re-running is
always safe: every decision is made from the balances on chain, so nothing that already
happened is repeated.

| Option | Effect |
|---|---|
| `--borrow` | Borrow missing USDC without asking |
| `--wait MINUTES` | How long to wait for faucet or bridge funds (default 30) |
| `--no-bridge` | Don't look at Ethereum Sepolia |
| `--test` | Once funded, run the system test (step 2) without asking |

Exit codes: `0` funded · `1` failed or declined · `3` still waiting for funds (re-run
once they arrive).

## 2. Run the system test

```bash
jdl golive --from sepolia --stop-after sepolia     # what `jdl collect sepolia --test` runs
```

1. Deploys and seeds the test router (`jdl deploy mock-router`).
2. Deploys your receiver, wired to Aave's Sepolia Pool and that router
   (`jdl deploy receiver`).
3. Broadcasts one real flash loan (`jdl testnet-flash`).
4. Returns the seeded tokens to your wallet (`jdl deploy mock-router --withdraw`).

It passes only when the receiver emitted `ArbitrageExecuted` **and** your wallet's USDC
rose by at least the reported profit.

The same steps by hand:

```bash
jdl deploy mock-router                       # deploy + seed; writes TESTNET_MOCK_ROUTER to ~/jdl/.env
jdl deploy receiver                          # receiver wired to Aave's Sepolia Pool + your router
#   → put the printed FLASH_CONTRACT_ADDRESS in ~/jdl/.env
jdl testnet-flash                            # one real flash loan, verified on-chain
jdl deploy mock-router --withdraw            # return the seeded test tokens
```

### What gets checked before anything is signed

| Script | Verifies on-chain first |
|---|---|
| `collect sepolia` | the key in `~/jdl/.env` is not an exposed one, and no different key is exported in the shell; every step's gas estimate (a step that would revert is never sent) |
| `deploy mock-router` | wallet balances; Aave oracle price; that the planned pools leave a profitable loan after both pool fees and Aave's **live** premium; an existing `TESTNET_MOCK_ROUTER` is a MockV3Router you own |
| `deploy receiver` | `TESTNET_MOCK_ROUTER` is a valid address with code and both pools seeded; every constructor address has code; reads the deployed immutables back afterwards |
| `testnet-flash` | receiver has code, is yours, borrows from Aave's Sepolia Pool, swaps through `TESTNET_MOCK_ROUTER`; Aave liquidity; the loan size against the router's own on-chain quote; sets a `minAmountOut` floor on both legs |

Every script refuses to sign while any `~/jdl/.env` value fails to parse. A malformed
`CHAIN_ID` would otherwise fall back to mainnet; `jdl integrate` shows what to fix.

`testnet-flash` exit codes: `0` verified, `1` refused/failed/reverted, `2` sent but not
confirmed in time (check the printed hash before re-running).

### Resuming and recovering funds

- If seeding stops part-way (a revert, a slow RPC), just re-run: the router address is
  already saved, existing allowances and seeded pools are skipped, and a missing pool is
  priced off the one that exists.
- `jdl deploy mock-router --withdraw` returns every seeded pool's USDC and WETH to your
  wallet.

### Optional overrides (`~/jdl/.env`)

| Variable | Default | Effect |
|---|---|---|
| `COLLECT_GAS_ETH` | `0.002` | ETH `jdl collect sepolia` keeps for gas |
| `COLLECT_USDC` | `10` | Test USDC it collects for the pools |
| `ETH_SEPOLIA_RPC_URL` | public nodes | Your own Ethereum Sepolia endpoint, for the bridge |
| `MOCK_SPREAD_BPS` | `1000` (10%) | How much richer the sell pool is than the oracle-priced buy pool (100–5000) |
| `MOCK_SEED_USDC_500`, `MOCK_SEED_WETH_500`, `MOCK_SEED_WETH_3000`, `MOCK_SEED_USDC_3000` | unset | Seed exact base-unit amounts instead of planning from your balances — set all four or none |
| `TESTNET_LOAN_USDC` | unset | Fixed loan in USDC base units; unset = the profit-optimal size for the live reserves |
| `TESTNET_SLIPPAGE_BPS` | `50` | `minAmountOut` tolerance below each leg's quote |

## 3. Back to Arbitrum One

Run `jdl golive`. Its `mainnet` step sets `CHAIN_ID=42161` and restores your mainnet
receiver in `~/jdl/.env`. If you switched by hand, restore your copy:
`cp ~/jdl/.env.mainnet ~/jdl/.env`.

## 4. Mainnet paper-trade cycles and the Dry-Run Cycle Dashboard

The dry-run scan is built into the engine dashboard: open the engine menu `[d]`
(or `jdl pro` `[10]`) for the **Dry-Run Cycle Dashboard**. `jdl dryrun` below runs
the same mainnet paper-trade cycle path headlessly/scriptably.

Dry-run cycles paper-trade **live Arbitrum One mainnet** values regardless of
`CHAIN_ID`: the run swaps in a contract-free mainnet scanner (`prepare_paper_market`,
observing every pool with `contract=""`), so a funded wallet, deployed receiver and
receiver address are **not** required to see what the trade would have returned on
mainnet. That simulated paper result — computed from live QuoterV2 quotes after the
Aave 0.05% premium and live gas — is the one explicitly labelled exception: it is
the actual value the action would have had if executed on mainnet, never broadcast
and never realized revenue.

```bash
jdl dryrun                         # one mainnet paper-trade cycle, nothing broadcast
jdl dryrun --cycles 0              # continuous until Ctrl+C (daemon cadence)
jdl dryrun --cycles 0 --interval 5 --json   # NDJSON, one object per cycle
jdl dryrun --cycles 0 --train-report        # continuous + learning snapshot at the end
```

Each cycle uses the real RPC pool (resolved for Arbitrum One mainnet), QuoterV2
quotes, FX loop search, EV gate and ABI calldata path. `LIVE_EXECUTION` is forced
off for the whole run (and restored afterwards along with the original
feed/scanner), so even `LIVE_EXECUTION=1` cannot broadcast during a dry run.
Reported modes are honest: `OFFLINE` (no live Arbitrum One mainnet RPC answered —
no fabricated data; even on a Sepolia-configured install this is `OFFLINE`, never
`TESTNET`), `NO_EDGE` (the real best quote is still shown even below
`MIN_PROFIT_USD`), `DRY` (edge cleared the floor; gate verdict and calldata status
shown, nothing sent) or `ERROR`. Each real quote and gate decision is recorded in
the learning ledger with `dry_run=1` / `live_exec=0`. In `--json`, every quote/edge
cycle carries an explicit `paper_trade` object (`status`: `WOULD_EXECUTE`,
`WOULD_REVERT`, `GATE_DENIED`, `GATE_UNAVAILABLE`, `BELOW_FLOOR`,
`NO_OPPORTUNITY`, `RISK_DENIED` or `INSUFFICIENT_BALANCE`; plus `chain_id: 42161`,
`aave_premium_usd`, `usdc_out_usd`, `net_usd`, `simulated: true`, `paper: true`,
`broadcast: false`, `realized: false`, `requires_contract: false`), or `null` when
no live quote was produced. Cycles also carry the risk verdict `decision`
(`approved`, `code`, `reason`, `p_fill_lower`, `p_edge_positive`,
`expected_value_usd`, `certainty_equivalent_usd`, `kelly_fraction`,
`recommended_risk_usd`, `tail_cvar_usd`, `tail_basis`, with `simulated: true`,
`realized: false`, `broadcast: false`) and the persistent account snapshot
`paper_account`.

### How a dry-run trade is valued

Each priced trade is executed on live mainnet state without being sent
(`python/jdl_flash/mainnet_sim.py`, `eth_simulateV1`): the real receiver bytecode borrows from
the real Aave pool and swaps on the real pools, on top of the newest block. Profit
and gas are read from the result by the function that books live trades.

| `paper_trade` field | Meaning |
|---|---|
| `exact` / `value_basis` | `true` / `MAINNET_EXECUTION` when the trade was executed; `false` / `QUOTE_ESTIMATE` when no endpoint could run it |
| `profit_usd`, `gas_usd`, `net_usd` | Settled values (the quote's are kept as `quote_*_usd`) |
| `mainnet_pnl_usd` | What the live engine would have booked: the net of a trade it would send, `0` for one it would not, `null` if not measured |
| `execution` | Block, gas used, gas price, ETH price, revert reason and, for a loss, `shortfall_usd` |

- **A losing flash loan does not lose its shortfall.** The loan cannot be repaid, so
  the transaction reverts and only gas is spent; the live pre-flight check would not
  send it at all. Its `net_usd` is that gas, and its `mainnet_pnl_usd` is `0`.
- `WOULD_REVERT` means the edge was quoted but had gone by the time it executed.
- **Limit:** values are those of the trade landing directly on `execution.block`. A
  real transaction lands a moment later, and other traders can move the pools first.
- Trades are valued as DIRECT sends (the wallet pays gas), also with `GELATO_ENABLED=1`.

The footer aggregates the per-cycle paper values (sum profit after the Aave
premium, gas, net, best quote, gate verdicts, paper-trade counts/statuses) as an
explicitly **simulated paper projection**: what the trades would have returned if
executed on mainnet — never broadcast and never realized revenue.
`--train-report` then prints the read-only learning snapshot of what the loop
learned. Non-dry engine runs on `CHAIN_ID=421614` still report `TESTNET` (the
mainnet scan pools have no code on Sepolia); use `jdl testnet-flash` for the Sepolia
rehearsal.

### Simulated paper account and risk decision

Dry-run trades are sized against a **persistent simulated paper account**
(`python/jdl_flash/paper_account.py`): one simulated USD balance per chain on
Arbitrum One (42161), initialized at `PAPER_BALANCE_USD` (default **100,000 USD**;
`PAPER_STARTING_BALANCE_USD` is accepted as an alias) and stored in the engine
SQLite ledger (`paper_accounts` / `paper_trades`). It is paper capital — never a
wallet balance, never broadcast, never realized revenue. Each cycle looks
for the most profitable loan up to the current balance and `MAX_LOAN_USD`; with
`MAXIMISE_REVENUE=0`, `mainnet_pnl_usd` is the same route simulated at the
`REAL_LOAN_USD` the live engine would borrow. A zero balance skips scanning with `NO_EDGE` and
the reason `simulated paper balance $0.00 — cannot fund a trade`.

Before a base `WOULD_EXECUTE` paper trade is booked, `paper_decision.py` applies
risk-adjusted decision mathematics to the real quote and EV-gate verdict:

- the EV gate (`learning_loop.evaluate_trade` conservative fill probability),
- exact Beta posterior probability that the edge beats its break-even fill
  probability (regularized incomplete beta, no Monte Carlo approximation),
- exponential-utility certainty equivalent (risk aversion scaled to the
  simulated bankroll),
- fractional Kelly sizing with the Gottlieb exponential-martingale ruin bound,
- empirical historical-simulation CVaR over observed real route quote nets
  (`learning_loop.recent_quote_nets`), falling back to the worst-case
  single-attempt gas loss when fewer than the minimum observations exist,
- the balance notional cap.

An approved trade keeps `WOULD_EXECUTE` and books its simulated net
(`profit - gas`, or the settled mainnet-simulation net when `exact`) to the
persistent account, so the balance carries across cycles and runs and is shown
in each cycle's `paper_account` snapshot. A denied trade becomes `RISK_DENIED`,
`GATE_DENIED` or `INSUFFICIENT_BALANCE` with `would_execute: false`,
`mainnet_pnl_usd: 0` and no booking; the decision's `code` gives the binding
reason (`INVALID_INPUT`, `INSUFFICIENT_BALANCE`, `NEGATIVE_NET`,
`GATE_DENIED`, `GATE_UNAVAILABLE`, `LOW_EDGE_CONFIDENCE`,
`NEGATIVE_EXPECTED_VALUE`, `NEGATIVE_CERTAINTY_EQUIVALENT`, `KELLY_ZERO`,
`RISK_BUDGET_EXCEEDED`, `RUIN_LIMIT`, `NEGATIVE_GROWTH`, `TAIL_RISK`,
`GAS_UNAVAILABLE` if the gas has no live price, `ALREADY_BOOKED` until a price
gap already traded has closed, or
`ACCOUNT_ERROR` if the SQLite booking failed and rolled back).

For an interactive session, open the Dry-Run Cycle Dashboard from the engine
menu `[d]` or from `jdl pro` menu `[10]`. Options `[1]`/`[2]`/`[3]` run one,
N, or the automated mainnet paper-trade loop (execution forced off); `[4]`
sets the interval; `[5]` shows **all** results from this session (the complete
wins/losses ledger, no row cap); `[6]` shows the read-only training snapshot.
Each cycle result is printed to the dashboard as it completes, including every
cycle of the automated loop, and the session summary aggregates all of them. The
page shows the configured chain and the separate `paper market: Arbitrum One
(42161)`; when no receiver is configured it states `contract: not required for
paper trade`.

Each outcome row is derived only from the returned live mainnet quote: its
simulated if-executed-on-mainnet net is classified `WIN`/`LOSS`/`FLAT`, its
`PAPER` status is shown (`WOULD_EXECUTE`, `GATE_DENIED`, `GATE_UNAVAILABLE`,
`BELOW_FLOOR`, `NO_OPPORTUNITY`, `RISK_DENIED`, `INSUFFICIENT_BALANCE`), the
risk-adjusted decision code is shown, and the live decision is `EXECUTE` (value
= quote net) only when an edge cleared the floor, the EV gate allowed it and the
paper risk decision approved it; otherwise `SKIP` at `$0` (tracking avoided
losses and skipped positive quotes; a paper risk denial shows `paper decision
denied: CODE`); `NO DATA` when no live mainnet quote existed (`OFFLINE`/`ERROR`).
The summary separates `PAPER IF EXECUTED ON MAINNET`, `PAPER TRADE (simulated,
Arbitrum One mainnet)`, `PAPER DECISION (floor + EV gate)` and the `PAPER
ACCOUNT` (simulated balance starting at 100,000 USD on chain 42161, booked
trades, wins/losses and simulated P&L — never a wallet balance). Every real
quote and gate decision is persisted to the learning ledger with `dry_run=1` /
`live_exec=0`, so the system learns from the results; after each run the
dashboard shows the learning-ledger delta (quotes, clears, gate decisions,
quoted net, ledger totals). The dashboard never broadcasts and records no
revenue — all values are a simulated paper projection from live mainnet quotes,
never realized fills.

The learning loop's data is visible read-only at any time:

```bash
jdl training                       # http://127.0.0.1:8788/ and /data.json
jdl training --out training.html   # render one page atomically and exit
jdl training --json                # print the JSON model and exit
```

The same read-only rule covers the inspection one-shots: `jdl scan`, `quote`,
`edges`, `size`, `triangular`, `fx`, `analytics`, `calldata`, `protocols`,
`revenue`, `config`, `lanes`, `risk`, `env status`, `reconcile` and
`edge-reality` never write the learning, opportunity or risk ledger. They print
what the live system returned and exit non-zero only when there is nothing real
to report (`NOT_READY`, `NO_QUOTE`, `NO_EDGE`, a mismatch, …). `jdl env wire`
is the one that writes — and it writes only `~/jdl/.env`, never prints a value.

The server opens SQLite `mode=ro` with `PRAGMA query_only=ON`, never creates a
missing database file or tables, and reports `ok` / `empty` / `missing` / `corrupt` /
`unreadable` honestly. The HTML page needs no JavaScript, auto-refreshes every 5 s
by meta tag (`--refresh 0` disables) and is escaped; the default bind is loopback
(`127.0.0.1`) because there is no authentication.

---

## The Gelato relay dry-run — retired

This guide used to walk through a Sepolia dry-run of the gasless Gelato route: a
`jdl deploy gelato` deploy, then one relayed call whose revert reason was read back.
Gelato has since retired the legacy relay API that route calls, so that dry-run can no
longer be performed. See [the Gelato note in README_FLASH.md](../README_FLASH.md#gelato-status).
Use the DIRECT route; `jdl ready` blocks `GELATO_ENABLED=1` and says why.
