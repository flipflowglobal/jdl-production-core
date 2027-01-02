"""
test_borrower_discovery.py — Aave V3 subgraph borrower-candidate discovery.

Offline: an injected fake GraphQL transport returns deterministic pages shaped
like protocol-subgraphs' v3.schema.graphql User/UserReserve entities (test-only
fixture values, never presented as chain data). Verifies:
  - all 7 configured chains have official subgraph deployment IDs;
  - without an API key/endpoint the result is honestly UNAVAILABLE and the
    transport is never called (no fabricated candidates);
  - ID-cursor pagination groups debt rows by user across pages;
  - collateral second-pass enriches candidates from full reserve lists;
  - GraphQL/transport failures surface as ERROR, never partial fake data.

Run: cd python && python3 jdl_flash/test_borrower_discovery.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import borrower_discovery as bd

passed = failed = 0


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {msg}")
    else:
        failed += 1
        print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))


U1 = "0x" + "11" * 20
U2 = "0x" + "22" * 20
DEBT = "0x" + "aa" * 20
COLL = "0x" + "bb" * 20


def _row(uid, user, asset, sym, debt, bal):
    return {"id": uid, "currentTotalDebt": str(debt), "currentATokenBalance": str(bal),
            "user": {"id": user},
            "reserve": {"underlyingAsset": asset, "symbol": sym, "decimals": 6}}


class FakeTransport:
    def __init__(self, pages, users=None, fail=False):
        self.pages = pages
        self.users = users or []
        self.fail = fail
        self.calls = []

    def __call__(self, url, payload, headers):
        self.calls.append(payload)
        if self.fail:
            raise RuntimeError("HTTP 403: forbidden")
        q = payload["query"]
        if "userReserves" in q and "users" not in q:
            last = (payload.get("variables") or {}).get("last", "")
            page = self.pages.get(last)
            if page is None:
                return {"data": {"_meta": {"block": {"number": 999}},
                                 "userReserves": []}}
            return {"data": {"_meta": {"block": {"number": 999}},
                             "userReserves": page}}
        return {"data": {"users": self.users}}


def main() -> int:
    print("╔══════════════════════════════════════════════════════════╗")
    print("║  Borrower Discovery (Subgraph) Tests                      ║")
    print("╚══════════════════════════════════════════════════════════╝")
    for cid in (42161, 1, 8453, 10, 137, 43114, 56):
        check(cid in bd.AAVE_V3_SUBGRAPH_IDS and len(bd.AAVE_V3_SUBGRAPH_IDS[cid]) >= 10,
              f"chain {cid} has an official Aave V3 subgraph deployment id")

    # No key, no endpoint -> UNAVAILABLE, transport untouched.
    saved = (os.environ.pop("THEGRAPH_API_KEY", None), os.environ.pop("GRAPH_API_KEY", None))
    try:
        fake = FakeTransport({})
        res = bd.discover_borrower_candidates(42161, transport=fake)
        check(res.status == bd.STATUS_UNAVAILABLE and res.candidates == []
              and fake.calls == [] and "THEGRAPH_API_KEY" in (res.error or ""),
              "missing API key -> honest UNAVAILABLE, no query attempted", str(res.as_dict()))
    finally:
        if saved[0] is not None:
            os.environ["THEGRAPH_API_KEY"] = saved[0]
        if saved[1] is not None:
            os.environ["GRAPH_API_KEY"] = saved[1]

    # Two-page pagination + grouping.
    page1 = [_row("a1", U1, DEBT, "USDC", 500_000000, 0),
             _row("a2", U2, DEBT, "USDC", 9_000000, 0)]
    page2 = [_row("a3", U1, COLL, "WETH", 0, 2_000000000000000000)]
    fake = FakeTransport({"": page1, "a2": page2}, users=[
        {"id": U1, "reserves": [
            {"currentTotalDebt": "500000000", "currentATokenBalance": "0",
             "usageAsCollateralEnabledOnUser": True,
             "reserve": {"underlyingAsset": COLL, "symbol": "WETH", "decimals": 18}}]},
        {"id": U2, "reserves": []},
    ])
    res = bd.discover_borrower_candidates(42161, api_key="testkey123",
                                          transport=fake, page_size=2)
    check(res.status == bd.STATUS_OK and res.subgraph_block == 999 and res.pages == 2,
          "paginated discovery reports subgraph block and page count", str(res.as_dict()))
    addrs = sorted(c.address for c in res.candidates)
    check(addrs == sorted([U1, U2]),
          "debt rows from both pages group into borrower candidates", str(addrs))
    c1 = next(c for c in res.candidates if c.address == U1)
    check(len(c1.debt_reserves) == 1 and c1.debt_reserves[0]["current_total_debt"] == 500_000000
          and len(c1.collateral_reserves) == 1
          and c1.collateral_reserves[0]["asset"] == COLL,
          "second pass enriches collateral reserves for the candidate", str(c1.as_dict()))

    # Transport failure -> ERROR with reason, no candidates.
    res2 = bd.discover_borrower_candidates(42161, api_key="k", transport=FakeTransport({}, fail=True))
    check(res2.status == bd.STATUS_ERROR and res2.candidates == [] and res2.error,
          "transport failure -> honest ERROR, no fabricated candidates", str(res2.error))
    # GraphQL errors payload -> ERROR.
    def gql_err(url, payload, headers):
        return {"errors": [{"message": "auth error: malformed API key"}]}
    res3 = bd.discover_borrower_candidates(42161, api_key="bad", transport=gql_err)
    check(res3.status == bd.STATUS_ERROR and "malformed API key" in (res3.error or ""),
          "GraphQL auth error surfaces verbatim", str(res3.error))

    url = bd.graph_endpoint(42161, api_key="KEY")
    check(url == "https://gateway.thegraph.com/api/KEY/subgraphs/id/"
                 "DLuE98kEb5pQNXAcKFQGQgfSQ57Xdou4jnVbAEqMfy3B",
          "gateway endpoint built from the verified Arbitrum deployment id", str(url))
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
