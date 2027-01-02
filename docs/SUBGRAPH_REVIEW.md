# Subgraph Review — Local Clone & The Graph Explorer (Aave V3 Borrower Discovery)

*Reviewed 2027-01-03. Local tree and live endpoints were executed/inspected in this session; external pages are cited with retrieval notes.*

---

## 1. Local subdirectory found

**Path:** `~/jdl-production-core/protocol-subgraphs/` (4.3 MB, its own git repo)

- Origin: `https://github.com/aave/protocol-subgraphs.git`, HEAD `85dae6b` *"Merge pull request #167 from aave/chore/deps"* (2026-08-10).
- It is the official Aave protocol-subgraphs monorepo (v2/v3/gho), **not** JDL code. It was previously excluded only via the local `.git/info/exclude`; it is now also listed in the committed `.gitignore` so its history can never be committed into this repo by accident. Refresh it in place (`git -C protocol-subgraphs pull`); do not vendor it.
- `~/analyzer` is an empty directory (unrelated); no other `*subgraph*` directory exists under the Termux home at depth ≤ 4.

**Relevant contents reviewed**

| Path | What it establishes |
|---|---|
| `config/arbitrum-v3.json` | Arbitrum One deployment config: `network: arbitrum-one`, AaveOracle `0xb56c2F0B653B2e0b10C9b928C8580Ac5Df02c7C7` (matches the oracle resolved live via `ADDRESSES_PROVIDER()` in `liquidation_eval`), PoolAddressesProviderRegistry `0x770ef9f4fe897e59daCc474EF11238303F9552b6`, start blocks 7,736,400 / 7,740,000 |
| `schemas/v3.schema.graphql` | The deployed schema: `User`, `UserReserve` (`currentTotalDebt`, `currentATokenBalance`, `scaledVariableDebt`, …), `Borrow`, `LiquidationCall`, `Reserve.underlyingAsset/symbol/decimals`. **No health-factor field** — HF must be verified on-chain. |
| `src/utils/id-generation.ts` | `UserReserve.id = user ++ underlying ++ poolId` → stable ID-cursor pagination is sound |
| `src/mapping/tokenization/*`, `src/helpers/initializers.ts` | How balances/debt are maintained (indexer-side; stale by indexer lag + interest accrual) |
| `abis/v3/Pool.json` etc. | V3 Pool ABI used by the mappings |

**Active deployment IDs** (README "Active deployments" in the clone; Arbitrum cross-checked on Graph Explorer, see §2):

| Chain | Subgraph ID |
|---|---|
| Ethereum (1) | `Cd2gEDVeqnjBn1hSeqFMitw8Q1iiyV9FYUZkLNRcL87g` |
| Arbitrum One (42161) | `DLuE98kEb5pQNXAcKFQGQgfSQ57Xdou4jnVbAEqMfy3B` |
| Base (8453) | `GQFbb95cE6d8mV989mL5figjaGaKCQB3xqYrr1bRyXqF` |
| Optimism (10) | `DSfLz8oQBUeU5atALgUFQKMTSYV9mZAVYp4noLSXAfvb` |
| Polygon (137) | `Co2URyXjnxaw8WqxKyVHdirq9Ahhm5vcTs4dMedAq211` |
| Avalanche (43114) | `2h9woxy8RTjHu1HJsCEnmzpPHFArU33avmUh4f71JpVn` |
| BNB Chain (56) | `7Jk85XgkV1MQ7u56hD8rr65rfASbayJXopugWkUoBMnZ` |

## 2. Graph Explorer findings (web, retrieved 2027-01-03)

- **Official Aave deployment** — "Protocol V3 Arbitrum", subgraph `DLuE98…qMfy3B`, deployment `Qmdn5h…8Lu6pB`, version `v0.0.5`, 14.1K signal, *"Updated 2 yr ago"*, query URL `/subgraphs/id/DLuE98kEb5pQNXAcKFQGQgfSQ57Xdou4jnVbAEqMfy3B`. The index-status widget did not resolve in static fetches, so **freshness must be checked via `_meta.block.number` vs chain head once a key is available** before trusting candidate balances.
  https://thegraph.com/explorer/subgraphs/DLuE98kEb5pQNXAcKFQGQgfSQ57Xdou4jnVbAEqMfy3B?chain=arbitrum-one
  ([also](https://thegraph.com/explorer?chain=arbitrum-one) as requested)
- **Messari alternative** — "Aave V3 Arbitrum" (Messari schema, 29 entity types, different schema: `Account`/`Position`-style), subgraph `4xyasjQeREe7PxnF6wVdobZvCw5mhoHZq3T7guRpuNPf`, deployment `QmUGh2…rfvk`, indexing endpoint reported **100%** in the explorer snippet, ~1.4M queries/30d. Usable as a cross-check, but its schema differs from the local clone; this codebase targets the **official Aave schema** above.
- **Endpoint format** (The Graph docs, querying-from-an-application): `https://gateway.thegraph.com/api/<API_KEY>/subgraphs/id/<SUBGRAPH_ID>` (Arbitrum gateway alias: `gateway-arbitrum.network.thegraph.com`). Keys are created in Subgraph Studio (https://thegraph.com/studio/apikeys); free allowance was 100,000 queries/month at review time. Bearer-token form (`Authorization: Bearer <KEY>` on `/api/subgraphs/id/<ID>`) is also documented.
- **Hosted Service is dead**: `api.thegraph.com/subgraphs/name/aave/protocol-v3-arbitrum-one` → DNS resolution failure (executed live); The Graph's Sunrise FAQ confirms hosted endpoints were withdrawn in June 2024.

## 3. Aave's own GraphQL API (also probed live)

`https://api.v3.aave.com/graphql` is live with **no API key** (verified: `chains` + `markets` queries return 200 with real data; introspection lists `healthFactorPreview`, `userBorrows`, `liquidate`, …). However, every user query is **per-address** — there is no all-users / HF-filtered discovery query. It is therefore useful for *enrichment* (per-candidate previews, orders) but cannot replace subgraph candidate enumeration.

## 4. Live endpoint tests executed here

```text
gateway-arbitrum.network.thegraph.com/api/demo/subgraphs/id/DLuE98…  → 403 (WAF, no Origin)
same URL with Origin/User-Agent headers                        → 200 {"errors":[{"message":"auth error: malformed API key"}]}
borrower_discovery.discover_borrower_candidates(42161) [no key] → UNAVAILABLE (no query attempted)
borrower_discovery.discover_borrower_candidates(42161, dummy key) → ERROR "auth error: API key not found"
api.thegraph.com/subgraphs/name/aave/protocol-v3-arbitrum-one   → DNS failure (hosted service retired)
api.v3.aave.com/graphql { chains { name chainId } }             → 200, real chain list incl. 42161/8453/56/43114/137/10/1
```

No `THEGRAPH_API_KEY`/`GRAPH_API_KEY` is configured in `~/jdl/.env` today. Creating a Studio key requires a wallet login in a browser — it cannot be minted programmatically here. **To enable live discovery:** create a free key at https://thegraph.com/studio/apikeys and set `THEGRAPH_API_KEY=<key>` in `~/jdl/.env` (placeholder added to `.env.template`).

## 5. Implementation wired from this review

`python/jdl_flash/borrower_discovery.py` (`test_borrower_discovery.py`, 14/14 offline):

- Pages `userReserves(where:{id_gt:$last, currentTotalDebt_gt:"0"})` by stable ID cursor (max 1000/page per GraphQL limits), groups by user, then fetches full reserve lists per candidate (collateral often sits on zero-debt rows the first pass never returns).
- Endpoint resolution: explicit override → `THEGRAPH_API_KEY`/`GRAPH_API_KEY` gateway URL → honest `UNAVAILABLE`. Transport failures and GraphQL errors surface as `ERROR` with the verbatim reason; **no candidates are ever fabricated**.
- Candidates are *leads only*: the required chain is
  `discover_borrower_candidates → liquidation_eval.get_user_account_data (HF<1) → evaluate_liquidation (surplus>0) → NexusFlashReceiver.initiateLiquidation`.

## 6. Caveats

- Subgraph balances lag the chain head by the indexer's sync delay and debt accrues interest between polls — always re-verify balances/HF on-chain immediately before acting.
- The official deployment's last *version publication* is old (~2 years per Explorer); confirm `_meta.block.number` is near head after adding a key, and consider the Messari deployment as a freshness cross-check.
- Query cost: discovery is a full pagination over every indebted UserReserve; stay within the free Studio allowance by discovering on an interval, not per cycle.
