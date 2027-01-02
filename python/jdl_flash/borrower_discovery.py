"""
borrower_discovery.py — underwater-borrower candidate discovery via The Graph.

Why this exists
---------------
Aave V3 does not enumerate borrowers on-chain, and the official Aave V3
GraphQL API (https://api.v3.aave.com/graphql, verified live 2027-01-03, no
key required) only answers *per-user* queries (``userBorrows``,
``healthFactorPreview``, ``userMarketState``) — there is no all-users
discovery query. Candidate addresses must therefore come from an indexer.

The indexer used here is the official Aave V3 subgraph whose source lives in
the local clone at ``protocol-subgraphs/`` (github.com/aave/protocol-subgraphs,
HEAD 85dae6b, 2026-08-10 — reviewed 2027-01-03, intentionally **not** vendored
into this repo; it is excluded via ``.git/info/exclude`` locally and listed in
``.gitignore``). Its ``schemas/v3.schema.graphql`` defines ``User`` /
``UserReserve.currentTotalDebt`` / ``currentATokenBalance``, which is exactly
the candidate query below. Deployed subgraph IDs per chain are the
``Active deployments`` links in that repo's README (cross-checked against
Graph Explorer for Arbitrum: deployment ``Qmdn5h…``, updated ~2 years ago at
review time — always verify ``_meta.block.number`` against chain head).

Access requirements (verified live 2027-01-03)
----------------------------------------------
* The old Hosted Service is dead (``api.thegraph.com`` no longer resolves).
* The Graph Network gateway requires an API key:
  ``https://gateway.thegraph.com/api/<API_KEY>/subgraphs/id/<SUBGRAPH_ID>``
  (create a free key in Subgraph Studio; 100k free queries/month at review
  time). Without ``THEGRAPH_API_KEY`` (or ``GRAPH_API_KEY``) or an explicit
  endpoint override, discovery returns ``UNAVAILABLE`` — never fabricated
  candidates.
* The subgraph is a *candidate source only*: balances can be stale by some
  blocks and interest accrues continuously. Every candidate must be verified
  on-chain (`liquidation_eval.get_user_account_data` health factor +
  `evaluate_liquidation` surplus) before any liquidation is attempted.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

__all__ = [
    "AAVE_V3_SUBGRAPH_IDS",
    "BorrowerCandidate",
    "DiscoveryResult",
    "discover_borrower_candidates",
    "graph_endpoint",
    "STATUS_OK",
    "STATUS_UNAVAILABLE",
    "STATUS_ERROR",
]

STATUS_OK = "OK"
STATUS_UNAVAILABLE = "UNAVAILABLE"
STATUS_ERROR = "ERROR"

#: Official Aave V3 subgraph IDs (protocol-subgraphs README "Active
#: deployments", reviewed 2027-01-03). Arbitrum cross-checked on Graph
#: Explorer (Protocol V3 Arbitrum, DLuE98kEb5pQNXAcKFQGQgfSQ57Xdou4jnVbAEqMfy3B).
AAVE_V3_SUBGRAPH_IDS: Dict[int, str] = {
    1: "Cd2gEDVeqnjBn1hSeqFMitw8Q1iiyV9FYUZkLNRcL87g",
    42161: "DLuE98kEb5pQNXAcKFQGQgfSQ57Xdou4jnVbAEqMfy3B",
    8453: "GQFbb95cE6d8mV989mL5figjaGaKCQB3xqYrr1bRyXqF",
    10: "DSfLz8oQBUeU5atALgUFQKMTSYV9mZAVYp4noLSXAfvb",
    137: "Co2URyXjnxaw8WqxKyVHdirq9Ahhm5vcTs4dMedAq211",
    43114: "2h9woxy8RTjHu1HJsCEnmzpPHFArU33avmUh4f71JpVn",
    56: "7Jk85XgkV1MQ7u56hD8rr65rfASbayJXopugWkUoBMnZ",
}

# UserReserve id = user ++ underlying ++ poolId (src/utils/id-generation.ts in
# protocol-subgraphs), so id-ascending pagination is stable and complete.
_DEBT_QUERY = """
query BorrowerCandidates($first: Int!, $last: ID!) {
  _meta { block { number } }
  userReserves(first: $first, orderBy: id, orderDirection: asc,
               where: { id_gt: $last, currentTotalDebt_gt: "0" }) {
    id
    currentTotalDebt
    currentATokenBalance
    user { id }
    reserve { underlyingAsset symbol decimals }
  }
}
"""

_USER_RESERVES_QUERY = """
query UserReserves($ids: [ID!]!) {
  users(where: { id_in: $ids }) {
    id
    reserves {
      currentTotalDebt
      currentATokenBalance
      usageAsCollateralEnabledOnUser
      reserve { underlyingAsset symbol decimals }
    }
  }
}
"""

Transport = Callable[[str, Dict[str, Any], Dict[str, str]], Dict[str, Any]]


def _http_transport(url: str, payload: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": "jdl-borrower-discovery/1.0", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"HTTP {exc.code}: {body}") from None


def graph_endpoint(chain_id: int, api_key: Optional[str] = None,
                   endpoint: Optional[str] = None) -> Optional[str]:
    """Endpoint URL for a chain, or None when no credential/override exists."""
    if endpoint:
        return endpoint
    key = api_key or (os.environ.get("THEGRAPH_API_KEY")
                      or os.environ.get("GRAPH_API_KEY") or "").strip()
    sub_id = AAVE_V3_SUBGRAPH_IDS.get(chain_id)
    if not key or not sub_id:
        return None
    return f"https://gateway.thegraph.com/api/{key}/subgraphs/id/{sub_id}"


@dataclass(frozen=True)
class BorrowerCandidate:
    address: str
    debt_reserves: List[Dict[str, Any]] = field(default_factory=list)
    collateral_reserves: List[Dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "address": self.address,
            "debt_reserves": self.debt_reserves,
            "collateral_reserves": self.collateral_reserves,
        }


@dataclass(frozen=True)
class DiscoveryResult:
    chain_id: int
    status: str
    candidates: List[BorrowerCandidate] = field(default_factory=list)
    subgraph_block: Optional[int] = None
    pages: int = 0
    error: Optional[str] = None
    endpoint_host: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "chain_id": self.chain_id,
            "status": self.status,
            "candidates": [c.as_dict() for c in self.candidates],
            "subgraph_block": self.subgraph_block,
            "pages": self.pages,
            "error": self.error,
            "endpoint_host": self.endpoint_host,
        }


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _norm_reserve(row: Dict[str, Any]) -> Dict[str, Any]:
    reserve = row.get("reserve") or {}
    return {
        "asset": str(reserve.get("underlyingAsset") or "").lower(),
        "symbol": reserve.get("symbol"),
        "decimals": _int_or_none(reserve.get("decimals")),
        "current_total_debt": _int_or_none(row.get("currentTotalDebt")),
        "current_atoken_balance": _int_or_none(row.get("currentATokenBalance")),
        "usage_as_collateral": row.get("usageAsCollateralEnabledOnUser"),
    }


def discover_borrower_candidates(
    chain_id: int,
    *,
    api_key: Optional[str] = None,
    endpoint: Optional[str] = None,
    transport: Optional[Transport] = None,
    page_size: int = 1000,
    max_pages: int = 20,
    fetch_collateral: bool = True,
) -> DiscoveryResult:
    """Enumerate borrower candidates with debt from the Aave V3 subgraph.

    Pages ``UserReserve`` rows with ``currentTotalDebt > 0`` by stable ID
    cursor, groups them by user, and (optionally) fetches each candidate's
    full reserve list to identify collateral. This is *discovery only* —
    verify health factor and surplus on-chain before acting.
    """
    url = endpoint or graph_endpoint(chain_id, api_key=api_key)
    host = None
    if url:
        try:
            from urllib.parse import urlsplit
            host = urlsplit(url).netloc or None
        except Exception:
            host = None
    if url is None:
        return DiscoveryResult(
            chain_id=chain_id, status=STATUS_UNAVAILABLE, error=(
                "no The Graph API key configured — set THEGRAPH_API_KEY "
                "(create a free key at https://thegraph.com/studio/apikeys) "
                "or pass an explicit subgraph endpoint"))
    send: Transport = transport or _http_transport
    key = (api_key or os.environ.get("THEGRAPH_API_KEY")
           or os.environ.get("GRAPH_API_KEY") or "").strip()
    headers: Dict[str, str] = {}
    if key and key not in url:
        headers["Authorization"] = f"Bearer {key}"

    by_user: Dict[str, Dict[str, Any]] = {}
    last_id = ""
    block_number: Optional[int] = None
    pages = 0
    try:
        while pages < max_pages:
            resp = send(url, {"query": _DEBT_QUERY,
                              "variables": {"first": int(page_size), "last": last_id}},
                        headers)
            if not isinstance(resp, dict) or resp.get("errors"):
                err = (resp or {}).get("errors") if isinstance(resp, dict) else None
                return DiscoveryResult(chain_id=chain_id, status=STATUS_ERROR,
                                       pages=pages, endpoint_host=host,
                                       error=f"subgraph query failed: {str(err)[:300]}")
            data = resp.get("data") or {}
            if pages == 0:
                meta_block = ((data.get("_meta") or {}).get("block") or {}).get("number")
                block_number = _int_or_none(meta_block)
            rows = data.get("userReserves") or []
            pages += 1
            for row in rows:
                user = str((row.get("user") or {}).get("id") or "").lower()
                if not user:
                    continue
                entry = by_user.setdefault(user, {"address": user, "debt": [], "collateral": []})
                norm = _norm_reserve(row)
                if (norm["current_total_debt"] or 0) > 0:
                    entry["debt"].append(norm)
                if (norm["current_atoken_balance"] or 0) > 0:
                    entry["collateral"].append(norm)
            if not rows or len(rows) < page_size:
                break
            new_last = str(rows[-1].get("id") or "")
            if not new_last or new_last == last_id:
                break
            last_id = new_last

        candidates = [BorrowerCandidate(address=u, debt_reserves=v["debt"],
                                         collateral_reserves=v["collateral"])
                      for u, v in by_user.items() if v["debt"]]
        if fetch_collateral and candidates:
            # Second pass: full reserve lists (collateral may sit on rows whose
            # debt is zero, which the debt-filtered first pass never returns).
            ids = [c.address for c in candidates]
            collateral_by_user: Dict[str, List[Dict[str, Any]]] = {}
            for i in range(0, len(ids), 50):
                chunk = ids[i:i + 50]
                resp = send(url, {"query": _USER_RESERVES_QUERY,
                                  "variables": {"ids": chunk}}, headers)
                if not isinstance(resp, dict) or resp.get("errors"):
                    err = (resp or {}).get("errors") if isinstance(resp, dict) else None
                    return DiscoveryResult(chain_id=chain_id, status=STATUS_ERROR,
                                           pages=pages, endpoint_host=host,
                                           subgraph_block=block_number,
                                           error=f"userReserves query failed: {str(err)[:300]}")
                for u in (resp.get("data") or {}).get("users") or []:
                    addr = str(u.get("id") or "").lower()
                    colls = []
                    for row in u.get("reserves") or []:
                        norm = _norm_reserve(row)
                        if (norm["current_atoken_balance"] or 0) > 0:
                            colls.append(norm)
                    if addr:
                        collateral_by_user[addr] = colls
            candidates = [
                BorrowerCandidate(address=c.address, debt_reserves=c.debt_reserves,
                                  collateral_reserves=collateral_by_user.get(c.address) or c.collateral_reserves)
                for c in candidates
            ]
        return DiscoveryResult(chain_id=chain_id, status=STATUS_OK,
                               candidates=candidates, subgraph_block=block_number,
                               pages=pages, endpoint_host=host)
    except Exception as exc:
        logger.info("borrower discovery failed on chain %s: %s", chain_id, exc)
        return DiscoveryResult(chain_id=chain_id, status=STATUS_ERROR, pages=pages,
                               endpoint_host=host, subgraph_block=block_number,
                               error=f"{type(exc).__name__}: {str(exc)[:300]}")
