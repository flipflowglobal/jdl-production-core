# Advanced Flash-Loan Strategies, Algorithms & Mathematics

*Research date: 2027-01-01. Primary literature + live on-chain measurements from this system. Every implemented claim is tied to executed tests/commands; every external claim is cited. No fabricated results.*

---

## 1. Executive ranking (what is actually most profitable, and why)

| Rank | Strategy / algorithm | Structural edge | Fit to this architecture | Status here |
|---:|---|---|---|---|
| 1 | **Aave liquidations** (`S* = max_{r,x} Ψ_r(y(x)) − x − G`) | Protocol-paid **5–15% liquidation bonus**, event-driven, survives efficient DEX pricing; Aave >$1.1B liquidations in 2025, ~$732M in 3 days in Oct 2025 | Needs audited `liquidationCall` receiver + borrower candidate feed (subgraph/API) | **Evaluator implemented** (`liquidation_eval.py`); execution blocked on audited Solidity + feed |
| 2 | **Convex optimal multi-CFMM routing + dual no-arbitrage certificate** | Strictly optimal split across all pools/venues/fees; dual prices certify when *no* size can pay; recovers maximum available edge from existing liquidity | Direct upgrade to every route; pure Python + real QuoterV2 | **Implemented** (`convex_route.py`, 16/16) |
| 3 | **Private order flow / protected RPC / MEV backrunning** | ~80% of Ethereum flow now private; private flow = 54.59% of block value; MEV Blocker ~21 bps better execution price than Flashbots | Needs reachable protected endpoint; public RPC is competed away | **Blocked externally** (no working relay on this device) |
| 4 | **Curve/StableSwap & LST basis** | Flatter near-peg invariant supports large size at ~1–2 bps; depeg/LST basis larger than stable/native | Needs verified Curve/LST pool sets per chain; stable-stable V3 loops already added | **Partial** (V3 stable-stable implemented) |
| 5 | **Convex sizing + capital/impact gating + Kelly/CVaR** | Converts an edge into optimal loan size × survival | Implemented | **Implemented** (`sizing_math.py`, `paper_decision.py`) |
| 6 | **Interest-rate / collateral-factor / eMode arbitrage** | Rate spread captured over time, not atomic | Different, non-atomic capital path | Not applicable to atomic flash-loan engine |

**Conclusion:** among strategies executable with this architecture, **liquidations are the highest-structural-profit strategy** (bonus paid by the protocol), while **convex optimal routing** is the highest-value *universal* algorithmic improvement to the existing arbitrage engine. Public-RPC two-pool DEX arbitrage alone is efficiently priced: live dual certificates on this device (Ethereum `m0=0.999799`, BNB `m0=0.999798` ≤ `1+φ=1.0005`) rigorously prove **no loan size is profitable** on the currently wired routes at those quotes.

---

## 2. Highest-level mathematics

### 2.1 Convex optimal routing for CFMM networks
Angeris, Evans, Boyd & Chitra, *Optimal Routing for Constant Function Market Makers* (EC '22, [arXiv:2204.05238](https://arxiv.org/abs/2204.05238)): with concave increasing trading functions `φ_i` and fee `γ_i`, the routing problem

```
maximize  U(Ψ)   s.t.  Ψ = Σ A_i(Λ_i − Δ_i),  φ_i(R_i + γ_iΔ_i − Λ_i) ≥ φ_i(R_i)
```

is **convex** (equality can be relaxed to inequality without loss of optimality). Dual variables `ν` are **marginal no-arbitrage prices**; the KKT condition for each market is `γ_i λ_i P_i ≤ A_i^T ∇U(Ψ) ≤ λ_i P_i` with `P_i = ∇φ_i(R_i)`.

Specialized to our two-leg network (base → intermediate → base) with concave per-pool output curves `f_i`, the split of a fixed budget `B` solves `max Σ f_i(x_i) s.t. Σ x_i = B`, whose KKT condition is **equal marginal output** across active pools: `f_i′(x_i) = μ`. The **dual no-trade certificate** is

```
m0 = μ_buy(0) · μ_sell(0) ≤ 1 + φ   ⇒   no arbitrage exists at any loan size
```

because concavity makes marginal output strictly decreasing in size.

Watson et al., *On-chain optimal aggregation of Uniswap v3 clones* ([pdf](https://leo-watson.github.io/files/optimalSplitting.pdf)) give a query-optimal **push-and-solve** algorithm for the same split over price-parametrised AMMs, and Angeris et al., *An Efficient Algorithm for Optimal Routing Through CFMMs* ([arXiv:2302.04938](https://arxiv.org/abs/2302.04938)) give dual decomposition (minimize `g(ν) = Ū(ν) + Σ arb_i(A_i^T ν)` by L-BFGS-B) scaling to thousands of bounded-liquidity pools.

**Implemented here:** `convex_route.py` probes each real QuoterV2 pool curve, builds a **conservative concave envelope** (slopes clamped non-increasing and ≤ real quotes, so it can never overstate profit), solves the piecewise-linear KKT allocation exactly with an event-driven equal-marginal algorithm, re-quotes the integer allocation on-chain, and reports `m0` / `certified_no_arb`. It strictly dominates our earlier discrete water-fill (`sizing_math.waterfill`). `optimal_loan_size` then golden-searches the concave net-value curve with real-quote refinement.

### 2.2 Optimal liquidation surplus (Aave governance math)
Aave governance research, *Optimal Liquidation Parameters, Conditional Value at Risk, and Equity Characterizations in Aave v3 and v4* ([forum post, 2026-03-14](https://governance.aave.com/t/optimal-liquidation-parameters-conditional-value-at-risk-and-equity-characterizations-in-aave-v3-and-v4/24294)), formulates the liquidator's one-shot discrete–continuous execution problem:

```
S* = max_{route r, 0 ≤ x ≤ x̄} [ Ψ_{r}(y(x)) − x − G_r ]
y(x) = min(c, κ x)
κ    = (1 − protocolFee) · (1 + bonus) · (P_debt / P_collateral) · 10^(dec_C − dec_D)
x̄    = CF(HF) · debt,    CF = 0.5 (HF > 0.95) else 1.0
```

Aave V3 `LiquidationLogic.sol` confirms `DEFAULT_LIQUIDATION_CLOSE_FACTOR = 5000 bps`, `MAX = 10000 bps`, `CLOSE_FACTOR_HF_THRESHOLD = 0.95e18`, `MIN_BASE_MAX_CLOSE_FACTOR_THRESHOLD = 2000e8`, and the collateral calculation with `liquidationBonus` as a **percentage multiplier in bps** (10500 = 1.05× = 5% bonus) with protocol fee on the bonus portion.

**Implemented here:** `liquidation_eval.py` reads live `getConfiguration` (verified bitmap), `ADDRESSES_PROVIDER → getPriceOracle → getAssetPrice`, `getUserAccountData`, `getUserReserveData`, computes `κ` and `CF(HF)`, and maximizes `S(x)` over `[0, x̄]` using the concave real-quoted collateral→debt swap curve. Borrower addresses must be supplied by the operator (Aave V3 does not enumerate borrowers on-chain). Tests: 9/9. Execution requires a separate audited `liquidationCall` receiver.

### 2.3 Optimal loan size under concavity
From §3 of `docs/FLASH_LOAN_STRATEGY_RESEARCH.md`: `N(L) = R*(L) − (1+φ)L − gas` is concave; `R′(L*) = 1+φ`. The dual certificate `m0 ≤ 1+φ` is the zero-size version of this condition. Our `sizing_math.py` + `convex_route.optimal_loan_size` implement both via real quoted curves.

### 2.4 Risk sizing
`paper_decision.py` already implements exact regularized incomplete beta posterior, exponential-utility certainty equivalent, fractional Kelly with Gottlieb ruin bound, and historical-simulation CVaR; `learning_loop.py` implements Thompson-sampling route allocation (`allocate_scan_budget`).

---

## 3. MEV, ordering, and why public-RPC arb loses

- [arXiv:2505.19708](https://arxiv.org/abs/2505.19708) — ~**80%** of Ethereum transactions now use private RPCs; MEV Blocker delivered **~21 bps better execution price** than Flashbots Protect in a controlled benchmark (2024-12 to 2025-01).
- [arXiv:2410.12352](https://arxiv.org/html/2410.12352v3) — private order flow is ~12% of transactions but **54.59% of block rewards**, driving builder centralization.
- [arXiv:2602.15395](https://arxiv.org/abs/2602.15395) — on BNB Smart Chain, whitelisted PBS builders produced >87% of blocks and captured >90% of MEV, concentrated in **short low-hop stable/token routes** — precisely the routes this engine scans.
- [arXiv:2305.19150](https://arxiv.org/abs/2305.19150) — integrated builder-searchers with private flow systematically win PBS auctions, especially in high-volatility regimes.

**Implication:** an atomic arbitrageur submitting to the public mempool competes after private searchers and builders have already taken the top-of-block edge. Reliable private/protected submission is therefore a prerequisite for *live* profitability, not an optional optimization. On this device, the configured Gelato relay host is unreachable and no private RPC endpoint is configured — hence the system honestly operates in dry-run/paper mode only.

---

## 4. What was implemented from this research (2027-01-01)

1. `convex_route.py` + `test_convex_route.py` (16/16) — convex KKT optimal split, conservative concave envelopes, dual no-arbitrage certificate, real-quote optimal loan size.
2. `RealQuoteScanner.split_roundtrip` upgraded to convex optimal split; `last_route_dual`, `route_m0`, `dual_no_arb` surfaced in cycle JSON and TUI detail (`dual_certificate=... (<=1+premium: no arb at any size)`).
3. `liquidation_eval.py` + `test_liquidation_eval.py` (9/9) — full Aave V3 liquidation surplus optimizer with live on-chain reads, verified selectors and bitmap, no synthetic borrower data. Live smoke test on Arbitrum confirmed real config/oracle/account reads and honest `None` for a solvent account.

**Live evidence (public RPCs, 2027-01-01):** Ethereum `m0=0.999799`, BNB `m0=0.999798`, Base `m0≈0.99825` — all `≤ 1.0005`, rigorous dual proof of no profitable DEX arbitrage size on the currently wired routes. All dry-run cycles: `NO_EDGE`, 0 broadcasts, 0 fabricated trades.

---

## 5. Next actions (ranked, with exact blockers)

1. **Audited liquidation receiver** — add `initiateLiquidation` to `NexusFlashReceiver` (Aave `liquidationCall` → collateral→debt SwapSteps → repay + profit sweep), Hardhat unit + fork tests, security review. **Blocker:** contract change requires audit; do not deploy unaudited.
2. **Borrower candidate feed** — Aave subgraph/API for HF<1 positions (on-chain enumeration does not exist); feed addresses into `evaluate_liquidation` for real candidate discovery. **Blocker:** endpoint not configured.
3. **Protected order flow** — configure a reachable private RPC / bundle endpoint (e.g. MEV Blocker, Flashbots Protect) and measure inclusion/price in dry-run before enabling live. **Blocker:** no reachable relay on this device.
4. **Curve/StableSwap & LST route sets** — verify pool/quoter addresses per chain and extend `chain_venues` with stableswap-style curves; lower near-peg impact for large loans.
5. **Full dual decomposition (L-BFGS-B)** — for very large pool networks, upgrade the per-leg KKT split to Angeris et al. 2302.04938 dual decomposition over the whole token graph (including multi-hop).

*Research only — not financial advice. Flash-loan and liquidation bots risk gas loss on reverted transactions, smart-contract risk, oracle risk and MEV competition.*

### Liquidation receiver implementation (2027-01-02, Forge only)

`NexusFlashReceiver.initiateLiquidation` + `_executeLiquidation` and
`supportsLiquidation()` are implemented and verified **without Hardhat and
without the analyzer binary**: Forge unit tests (`contracts/test/Liquidation.t.sol`, 9/9, offline
against the extended `MockAavePool`), deploy artifact rebuilt with soljson
0.8.20 via `scripts/build-deploy-artifact.js` (10,927 bytes < EIP-170), and
Python ABI builders (`build_liquidation_params`,
`build_initiate_liquidation_calldata`) round-trip-verified with eth_abi.
`scripts/run-all-tests.sh` now runs Forge compile + offline tests on Termux
instead of skipping Solidity. A professional audit is still required before
broadcasting real funds through this entry point.
