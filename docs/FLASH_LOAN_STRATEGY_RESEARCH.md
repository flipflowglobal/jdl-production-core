# Flash-Loan Strategy Research — Sizing, Profitability, and the JDL Engine

*Research date: 2026-12-31. All JDL market numbers below were measured live from public RPCs in this session; external claims are cited. No result in this document is simulated profit — the on-chain quotes are real and the outcomes are reported as they were returned.*

---

## 1. Executive answer

A flash loan is **uncollateralized capital that exists only inside one atomic transaction**: borrow → use → repay principal + premium, all before the block ends. If the strategy cannot repay, the whole transaction reverts and the lender is made whole; the borrower loses only gas. This removes the **capital** barrier to arbitrage, but it does **not** remove the barriers that actually determine profit:

1. the flash-loan premium (Aave V3: **5 bps, read on-chain** on every configured chain),
2. DEX fees (typically 5–60 bps round trip),
3. **price impact / slippage**, which grows with loan size relative to pool depth,
4. gas + priority fees + MEV/order-flow competition,
5. latency and execution certainty (the receiver's minimum-output check).

**How the loan amount is decided** is therefore an optimization, not "borrow as much as possible." Net profit versus size is an **inverted-U (concave)** curve: too small and fixed gas + the 5 bps premium dominate; too large and slippage dominates. The optimum is the size where the **marginal round-trip output equals the marginal repayment factor**. This engine finds that optimum numerically with a golden-section search over real QuoterV2 quotes, then (for paper training) samples varied profitable sizes around it, bounded by a hard **$10,000 minimum**, a **$500,000 maximum**, and the simulated paper balance.

**Why profitable strategies exist at all:** liquidity is fragmented across venues, fee tiers, chains, wrappers and token pairs; forced flows (large swaps, liquidations, index rebalances) temporarily push prices away from equilibrium; and liquidations pay a protocol bonus that flash-loan capital can fund atomically. Profit is the payment for correcting that dislocation and for bearing the engineering/gas/MEV risk. Most obvious two-pool gaps are **smaller than the all-in cost**, which is exactly what the live measurements in §6 show for the current route set at $10,000.

---

## 2. The cost stack (verified)

For a loan of size `L` USD:

| Cost | Magnitude | Source / verification |
|---|---:|---|
| Aave V3 flash premium | **5 bps = 0.0005 · L** | `FLASHLOAN_PREMIUM_TOTAL()` returned `5` on Ethereum, Arbitrum, Base, Optimism, Polygon, Avalanche, BNB on 2026-12-31 |
| DEX pool fees | 100/500/3000/10000 tiers = 1/5/30/100 bps per leg | `venues.py`; round trip commonly 10–60 bps |
| Price impact | function of `L / pool depth` | constant-product / concentrated liquidity curve |
| Gas | `gas_price_wei × gas_units × native_USD` | live `eth_gasPrice` + V3 slot0 native price |
| MEV / priority / failed-tx gas | variable | a reverted attempt still pays gas |

Aave's premium is **never waived** on `flashLoanSimple` and no debt position is opened (Aave docs). Note that older Aave V2 deployments used 9 bps; secondary sources that quote "0.09%" refer to that era — the V3 Pools configured here all report 5 bps directly.

At `L = $10,000` the premium alone is **$5.00**. With 500+3000 fee-tier legs the DEX fees embedded in the quote are roughly **$35** at zero impact, so the pre-impact cross-pool price gap must already exceed ~**40 bps** before slippage, gas and the $0.50 profit floor leave anything. Deep-market cross-venue gaps are usually a few bps — hence the honest `NO_EDGE` results.

---

## 3. The sizing mathematics

### 3.1 Exact constant-product form (intuition)

For an `x·y = k` pool with reserves `(X, Y)` and input fee fraction `f`, putting `dx` of token X in returns

```
γ = 1 − f
dy = Y · γ·dx / (X + γ·dx)
```

Consider loan `L` of the stable token. Pool A `(S_A stable, E_A native)` prices stable→native; pool B `(E_B native, S_B stable)` prices native→stable.

```
e(L) = E_A · γ_A L / (S_A + γ_A L)                 # native bought on A
R(L) = S_B · γ_B e(L) / (E_B + e(L))               # stable sold back on B
N(L) = R(L) − L − φ L                               # net before gas, φ = 0.0005
P(L) = N(L) − C_gas                                 # gas in USD (near-fixed per tx)
```

Uniswap V3 is concentrated liquidity rather than full-range `xy=k`, so the engine does **not** use this closed form for execution — it asks each venue's QuoterV2 for exact amounts. The formula explains the shape; the quoter supplies the numbers.

### 3.2 Why the optimum is unique (concavity)

`dy(dx)` is increasing and concave:

```
dy/dx  = Y · X · γ / (X + γ·dx)^2  > 0
d²y/dx² < 0
```

A composition of concave increasing functions is concave, so `R(L)` is concave and `P(L)` is concave (linear premium/gas terms do not change curvature). Therefore:

- there is at most one interior maximum `L*`;
- a pair that loses money at the **smallest probed size loses more per unit at larger sizes** — the basis for `best_sized` probing `SIZE_PROBE_USD = 100` first and dropping losing pairs;
- golden-section search is valid and converges on `L*`.

### 3.3 Marginal break-even condition

At infinitesimal size,

```
e/L → γ_A E_A/S_A = γ_A / P_A          (P_A = stable per native on A)
R/L → γ_B S_B/E_B · γ_A E_A/S_A = γ_A γ_B · P_B/P_A
```

so the infinitesimal gross multiplier is `m₀ = γ_A γ_B · P_B/P_A`.

- If `m₀ ≤ 1 + φ`, **no loan size is profitable** — impact only lowers the marginal output. This is the current condition of the wired two-pool routes at the $10k floor.
- If `m₀ > 1 + φ`, a profitable interval exists; the optimal size satisfies

```
R′(L*) = 1 + φ
```

(the marginal stable returned equals principal + premium; gas is effectively fixed per transaction). Buy less than `L*` and marginal profit is positive but unused; buy more and the last units lose money.

### 3.4 The four different "loan amounts" (do not conflate them)

1. **Borrowed principal** — what the flash loan requests (`loan_usd`).
2. **Economic optimum `L*`** — the size maximizing expected net on the quoted curve.
3. **Risk-sized amount** — after the Beta/Kelly/CVaR decision layer, balance notional cap and risk governor (`recommended_risk_usd` can be smaller than the quoted loan).
4. **Training sample** — the varied size `scan_sized_paper` draws *inside the profitable interval* so the learning loop sees a distribution, not one point.

A fifth real-world cap is **Aave reserve liquidity**: you cannot borrow more USDC than the reserve holds. The engine does not yet read reserve liquidity per asset — see §8.

---

## 4. How this engine decides the amount (exact code path)

All references are in `python/jdl_flash/flash_loan_engine.py` unless noted.

**Hard bounds**

- `MIN_LOAN_USD` (env `MIN_LOAN_USD` / `PAPER_MIN_LOAN_USD`), default **10,000** — the business floor.
- `MAX_LOAN_USD` default **500,000**.
- Paper cycle cap: `scan_cap = min(MAX_LOAN_USD, paper_balance_usd)`; the cycle is refused below the floor with `simulated paper balance … below MIN_LOAN_USD`.

**Pair-level sizing — `RealQuoteScanner`**

- `SIZE_PROBE_USD = 100`, `SIZE_TOL_USD = 10`, `SIZE_TOL_FRAC = 0.005`, golden ratio `_GOLDEN = (√5−1)/2`.
- `best_sized(lo, hi)`:
  1. `_candidates(lo)` prices every pool pair at `lo` (two batched QuoterV2 calls);
  2. pairs with `profit ≤ 0` at `lo` are skipped for larger search (concavity);
  3. profitable pairs are maximized with `_golden_size` until the bracket is narrower than `max($10, 0.5%·hi)`;
  4. returns `(best_size, (profit_base, buy, sell, usdc_out, mid))`.
- Aave premium inside every quote: `amount_in * premium_bps // 10000`, where `premium_bps` is chain-configured (5, verified).
- Base units are chain-aware: 6 decimals for USDC on most chains, **18 for BNB USDC**.

**Paper varied sizing — `scan_sized_paper(hi)`**

1. `lo_floor = max(SIZE_PROBE_USD, MIN_LOAN_USD)`;
2. `best_sized(lo_floor, hi)` finds the optimum **at or above $10,000**;
3. if the optimum itself is below `MIN_PROFIT_USD` ($0.50 default), the best quote is still recorded for learning and the scan returns `None` (honest `NO_EDGE`);
4. otherwise `_bisect_profitable_bound` locates the edges of the profitable interval with real re-quotes;
5. eight uniform samples plus one integer sample are drawn in that interval, shuffled, and re-quoted; the first that clears the floor is chosen; if none does, the known-profitable optimum is used;
6. `_opportunity` records the quote/observation and builds the `Opportunity`.

**Risk layer — `paper_decision.py` + `risk_limits.py`**

The quoted loan then passes Beta posterior edge confidence, exponential-utility certainty equivalent, fractional Kelly with a ruin cap, historical-simulation CVaR, the balance notional cap, and (in live mode) the `RiskGovernor`. An approved paper decision books **net** P&L to the per-chain persistent paper account; denied trades book nothing.

**Execution truth — `mainnet_sim.py` (Arbitrum One)**

For Arbitrum the cycle additionally runs the real receiver bytecode + Aave Pool + DEX pools against the newest block with `eth_simulateV1`, without broadcasting. This is stricter than QuoterV2: the receiver enforces a minimum-output floor that includes loan + premium + `MIN_PROFIT_USD`. In the 2026-12-31 runs the quote looked close but the atomic simulation reverted `SlippageExceeded` with a shortfall of roughly **$40–63** — proof that a positive-looking quote is not an executable profit.

---

## 5. Strategy taxonomy, ranked by fit to this architecture

The engine is an EVM Aave-V3 + Uniswap-V3-style atomic receiver. Strategies are ranked by (a) atomicity fit, (b) durability of edge, (c) engineering cost.

### 5.1 Cross-venue / cross-fee-tier same-asset arbitrage — implemented
USDC → native → USDC across Uniswap/Sushi/Pancake/Camelot pools and fee tiers. This is the current scanner. It is the most competitive and most efficiently priced; edges are small and fleeting. **Venue breadth is the main lever** (§8).

### 5.2 Multi-hop / triangular / cyclic — partially present
`fx_engine.py` and the triangular scanner search cycles such as USDC→USDT→WETH→USDC where each leg can be on a different pool. More legs add fees and impact but can reach dislocations that two-pool routes miss, especially among stablecoins and LSTs. The same concavity/sizing logic applies to the full cycle output.

### 5.3 Flash-loan-funded liquidations — highest durable edge, separate receiver flow
When a borrower's health factor drops below 1, a liquidator repays part of the debt and receives collateral at a **liquidation bonus/discount** (commonly 5–15%; Aave allows up to 50% of debt per liquidation). A flash loan supplies the repayment atomically:

```
flashLoan(USDC) → liquidationCall(collateral, debt, user, debtToCover)
                → swap seized collateral → USDC → repay flashLoan + premium → keep bonus
```

This is structurally more profitable than two-pool arbitrage because the edge is a **protocol incentive**, not a tiny price discrepancy, and it persists through crashes. Aave reported **over $1.1B of liquidations in 2025**, with **~$732M liquidated in three days** during the October 2025 crash (Aave 2025 recap; TradingView/News). It requires: health-factor monitoring, a liquidation-capable receiver entry point, collateral→stable routing, gas-auction logic, and careful handling of the liquidation bonus and close-factor. It is **not** the same calldata as the current swap receiver and should be a separate, tested module.

### 5.4 Collateral swap / debt refinancing / rate arbitrage — savings, not directional profit
Flash loans can atomically move a position between collateral types, swap debt assets, or migrate between protocols to capture lower borrow rates or higher collateral factors (eMode). The "profit" is reduced interest/liquidation risk over time rather than an atomic positive output; it is valuable but does not book an immediate arbitrage P&L.

### 5.5 Back-running / oracle-latency / forced-flow extraction — MEV-dependent
Large swaps, oracle updates and liquidations move pools; a bot that sees the pending transaction and submits the correcting trade immediately after can capture the dislocation. This needs mempool/pending-flow access, low latency, and often private order flow or a builder bid. The engine's Gelato relay path was intended for sponsored/private submission, but the configured relay host was unreachable in earlier sessions; this remains infrastructure-blocked. Sandwiching users is explicitly **not** a strategy this document recommends or that the engine implements.

### 5.6 Cross-chain arbitrage — not atomic with one flash loan
A flash loan and its repayment must occur on the **same chain in one transaction**. Cross-chain price gaps require bridges/messaging with finality latency and bridge risk, so they cannot be settled by a single atomic flash loan the way same-chain cycles can. Out of scope for this receiver; a separate inventory/bridge system would be required.

### 5.7 Long-tail, new listings, wrappers and LST basis
Bridged vs canonical assets (`WETH` vs `WETH.e`, `USDC` vs `USDC.e`), liquid staking tokens (`wstETH`, `weETH`, `cbETH`) and newly listed pools show larger dislocations because fewer bots cover them. They also have thinner depth and higher smart-contract risk — sizing must be smaller and the floor tension (§7) is even stronger.

---

## 6. Live 7-chain evidence (measured this session)

**Provenance:** public RPCs in `chain_configs.py` (publicnode/drpc/official), QuoterV2 `quoteExactInputSingle` calldata via `chain_markets.py` / `RealQuoteScanner.best_roundtrip(10_000)`, and the full `jdl_flash.dryrun` CLI with isolated `HOME` and a fresh SQLite DB, 7 cycles × 1 s interval, 2026-12-31. Commands:

```bash
PYTHONPATH=python .venv/bin/python -m jdl_flash.dryrun --cycles 7 --interval 1
# plus the chain_markets best_roundtrip/leg probes recorded in the session log
```

"Best $10k net after premium" is the scanner's best two-pool round trip at a **$10,000 loan**, **after the 5 bps Aave premium but before gas** (the dry-run line additionally subtracts real gas).

| Chain | Pools discovered (route set) | Native price read | Gas (gwei) / 500k units | Best $10k result after premium | Notes |
|---|---:|---:|---:|---:|---|
| Arbitrum One (42161) | 8 (Uniswap 4 tiers + Sushi/Pancake/Camelot) | ETH $1,559.67 | 0.020 / $0.015 | **≈ −$38.8 to −$40.2** | Exact sim **REVERTED** `SlippageExceeded`, short ≈ $45.6 (block 538,182,606) |
| Ethereum (1) | 4 Uniswap | ETH $1,559.36 | 0.160 / $0.125 | **≈ −$17.1 to −$23.1** | Deepest venue set after Arb; still negative at $10k |
| Base (8453) | 4 Uniswap | ETH $1,559.56 | 0.006 / $0.0047 | **≈ −$16.7 to −$29.4** | Low gas; gap just under cost |
| Optimism (10) | 3 Uniswap | ETH $1,559.61 | 0.001 / $0.0008 | **≈ −$194 to −$214** | Registered stable/native pools quote poorly at size |
| Polygon (137) | 2 Uniswap | POL $0.0562 | 275 / $0.0077 | **≈ −$7,419 to −$7,457** | 500-tier same-pool round trip ≈ −$2,577; 3000-tier pool is thin/stale |
| Avalanche (43114) | 2 Uniswap | AVAX $5.51 | 20.1 / $0.055 | **≈ −$6,221 to −$6,281** | 500-tier same-pool ≈ −$85.7; 3000-tier pool effectively stale |
| BNB Chain (56) | 2 Uniswap | BNB $455.12 | 0.05 / $0.011 | **≈ −$8,433 to −$8,437** | UniV3 BNB stable/native depth is thin; PancakeSwap is the dominant venue and is not yet wired |

Dry-run aggregate for the final 7-cycle run: `modes: NO_EDGE×7, errors: 0, broadcasts: 0`, seven per-chain paper accounts each at the untouched $100,000 starting balance, 0 booked trades. This is the **correct honest outcome**: the system refused to fabricate profit.

**Interpretation of the large non-Arbitrum losses:** they are primarily a **venue-coverage and pool-depth artifact**, not proof that no arbitrage exists on those chains. The registered Uniswap-V3 deployment on Polygon/Avalanche/BNB is not where most local stable/native volume lives (QuickSwap, Trader Joe, PancakeSwap respectively). The scanner correctly reads the pools that *are* configured and reports their real (bad) prices. Adding the dominant local V3-style venues (their factory/quoter addresses verified on-chain) is the highest-leverage fix.

---

## 7. The $10,000 floor vs profitability — the core tension

The operator requirement is a minimum **$10,000** loan with varied, profitable sizes. The math in §3 predicts — and the live data confirms — a conflict on shallow routes:

- Net is concave with peak `L*`. On the Arbitrum test curve used in `test_dryrun.py`, `L*` sat near **$5,000**; many real thin pools have `L*` far below $10,000.
- Forcing the search bracket to start at `max($100, $10,000) = $10,000` means the golden-section optimum on a decreasing curve is the **$10,000 boundary itself**, already past the peak and often negative.
- On deep routes (Ethereum/Arbitrum stable-stable or major native pools) `L*` can be much larger than $10k, but the *price gap after ~40 bps of costs* is currently non-positive even at tiny size, so there is no edge at any size on those two-pool native routes right now.

The correct behavior — which the engine implements — is: **never lower the floor and never book a fake profit; record the real below-floor quote so the learning loop knows the route is dead at that size.** A profitable $10k+ loan requires a route whose depth and price gap support it; it cannot be produced by changing the sampling randomness.

---

## 8. Prioritized roadmap to real profitable $10k+ routes

All items preserve the real-data-only rule; each needs on-chain verification and tests before trading.

**P0 — Venue breadth per chain (largest expected edge gain).**
The `chain_markets.chain_venues` seam already accepts a venue list. Add and verify (factory/quoter `factory()` coherence, code, pool discovery, live quote):
- BNB: PancakeSwap V3 (dominant depth; same CREATE2 family as the Arbitrum deployment).
- Avalanche: Trader Joe V2.1 (Liquidity Book) and Pangolin V3.
- Polygon: QuickSwap V3 and SushiSwap V3.
- Base: Aerodrome Slipstream + SushiSwap V3 alongside Uniswap.
- Optimism: Velodrome/Aerodrome + Uniswap; Ethereum: Sushi, Curve, Balancer, Maverick.
More independent venues = more transient cross-venue gaps at $10k depth.

**P0 — Depth-aware route gating and reserve liquidity.**
Read (a) each candidate pool's stable/native reserves and enforce an impact budget (e.g. loan ≤ a configurable % of depth), and (b) the Aave reserve's available liquidity for the borrowed asset via `getReserveData`. Skip routes that cannot support $10k within the impact budget instead of quoting catastrophic slippage. This also supplies a real upper bound for sizing.

**P1 — Better pairs for large size.**
Add stable-stable loops (USDC/USDT/DAI/USDe) where $10k–$500k moves price minimally, plus LST pairs (wstETH/weETH/cbETH) and BTC/ETH. Large loans need deep correlated-asset pools; native/USDC pools on alt-L2s are too shallow.

**P1 — Split routing.**
Today the scanner picks one buy pool and one sell pool. Splitting the loan across 2–3 venues/pools reduces aggregate impact and can turn a negative single-venue route positive. The receiver's SwapStep protocol already supports multiple pool legs; the scanner needs a routing optimizer (the FX/triangular machinery is a starting point).

**P1 — Extend exact simulation beyond Arbitrum.**
`mainnet_sim` is hard-wired to Arbitrum addresses and the packaged receiver. Generalize it with `ChainConfig` (Aave pool, router, balancer vault, price pool) and deploy/estimate the chain-specific receiver via `eth_simulateV1` where the public endpoint supports it (the Arbitrum public endpoint did support it in this session). Until then non-Arb chains are honestly labeled `QUOTE_ESTIMATE`.

**P2 — Flash-loan liquidation module.**
New receiver entry point + health-factor monitor + `liquidationCall` routing. This targets the durable liquidation bonus rather than competed-away two-pool gaps and is the strategy category with the strongest 2025 volume evidence.

**P2 — Learning-driven allocation and MEV.**
Use the existing quote-observation ledger to allocate scan frequency to routes/chains with positive historical net (the learning loop already computes route density). Add a reliable private/protected submission path (the Gelato relay host issue must be resolved or replaced) and model priority-fee bids against expected edge; a reverted attempt costs gas, so the preflight sim must gate submission.

**P3 — Cross-chain only with a different design.**
Do not force cross-chain into the atomic single-chain receiver; it needs bridge inventory, finality handling and a separate risk model.

---

## 9. Key sources

- Aave Docs — V3 Flash Loans / `flashLoanSimple` premium semantics: https://aave.com/docs/aave-v3/guides/flash-loans
- Aave — 2025 Year in Review (liquidation volume): https://aave.com/blog/aave-2025-recap
- S&P Global — *The Engine of DeFi: Inside the Aave Crypto Lending Protocol* (flash loans as liquidator capital): https://www.spglobal.com/en/research-insights/special-reports/defi-aave-lending-protocol-analysis
- MarketMaker — *On-chain arbitrage: atomic cycles, flash loans* and *Liquidations on-chain*: https://marketmaker.cc/blog/onchain-arbitrage-atomic-flash-loans/ , https://marketmaker.cc/en/blog/post/onchain-liquidations-aave-compound
- Optimal two-pool constant-product size derivation: https://github.com/Kadafimuamar/optimal-arb-size ; AMM arbitrage sizing write-up: https://medium.com/@noble_olive_tiger_87/architecting-amm-arbitrage-adapting-math-for-on-chain-execution-7269a668d8b5
- Cost/MEV failure analysis: https://medium.com/innovextra/why-arbitrage-bots-with-flash-loans-dont-work-anymore-hidden-truths-exposed-f100853df61d
- Bank of Canada discussion paper — flash-loan mechanics and liquidation flow: https://bankofcanada.ca/wp-content/uploads/2025/03/sdp2025-6.pdf
- On-chain verification this session: `eth_chainId`, `eth_getCode`, QuoterV2 `factory()`, `factory.getPool`, ERC-20 `decimals()`, Aave `FLASHLOAN_PREMIUM_TOTAL()` via public RPCs listed in `chain_configs.py`; full dry-run logs in the session workspace (`multichain_dryrun.log`, `mc2.log`, `mc3.log`).

*This is research and engineering analysis, not financial advice. Flash-loan arbitrage and liquidation bots can lose gas on reverted transactions and carry smart-contract, oracle, MEV and liquidation risk. The JDL dry-run never broadcasts and never presents simulated results as realized revenue.*

---

## 10. Implementation status (updated 2027-01-01)

The following roadmap items have been implemented and verified in the codebase:

| Research item | Status | Verification |
|---|---|---|
| §3 concave sizing math (optimum, marginal ratio, bounds, water-fill) | **Implemented** — `sizing_math.py` | 16/16 analytic tests |
| Capital bounds (reserve liquidity, balance, impact gate) | **Implemented** — `liquidity.py`, `MAX_LOAN_USD=5M`, `MAX_QUOTE_IMPACT_FRAC=0.05` | live reserve reads on 7 chains; 71.47% / 59.20% thin-pool impact refusals |
| P0 venue breadth (Sushi V3 ×6, Pancake V3 ×3) | **Implemented** — `chain_markets.EXTRA_VENUES` | on-chain `factory()` coherence; BNB $10k −$8,434 → −$415 |
| P1 split routing across pools | **Implemented** — `split_roundtrip`, `Opportunity.swap_steps` | 8/8 tests; calldata encodes protocol-3 multi-leg routes |
| P1 deep pairs (stable-stable / low impact) | **Implemented** — `chain_configs.PairConfig`, `MultiPairScanner` | verified USDT×7 + DAI×6; BNB −$415 → −$7.23, Arbitrum −$48 → −$8.19, Ethereum −$20 → −$6.77 |
| P1 chain-generalized exact simulation | **Implemented** — `MainnetSimulator(chain_id=...)` | `test_mainnet_sim` 42/42; live `MAINNET_EXECUTION` on Arbitrum and Base; `UNAVAILABLE` + `QUOTE_ESTIMATE` fallback on rate-limited public RPCs |

**Still open:** P2 flash-loan-funded Aave liquidations (separate receiver entry point + health-factor monitor), P2 private order flow / reliable relay (the configured Gelato relay host is unreachable), and learning-loop-driven route allocation. Live quotes at $10,000 remain below the ~6–10 bps all-in cost on all configured routes, so 0 paper trades are booked — no profit is fabricated.
