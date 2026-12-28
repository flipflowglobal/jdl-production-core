"""
Tests for rpc_endpoints.py — the single canonical source of the RPC failover
list used by the engine, `jdl integrate`, and `jdl connectivity`.

Pure: no network, no .env file. Run: cd python && python3 jdl_flash/test_rpc_endpoints.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import rpc_endpoints as rp


def main():
    passed = failed = 0

    def check(cond, msg, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✓ {msg}")
        else:
            failed += 1
            print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))

    # ── public pools: multiple, unique, HTTPS, no placeholders ───────────────
    for label, pool in (("mainnet", rp.PUBLIC_ARB_RPCS), ("sepolia", rp.PUBLIC_ARB_SEPOLIA_RPCS)):
        check(len(pool) >= 2, f"{label} public pool has multiple endpoints", str(pool))
        check(len(set(pool)) == len(pool), f"{label} public pool has no duplicate URLs")
        check(all(u.startswith("https://") for u in pool), f"{label} public pool is HTTPS only")
        check(all(rp.is_valid_rpc(u) for u in pool), f"{label} public pool URLs pass is_valid_rpc")
    check(rp.PUBLIC_ARB_RPC == rp.PUBLIC_ARB_RPCS[0],
          "PUBLIC_ARB_RPC remains the first mainnet public endpoint alias")
    check(not set(rp.PUBLIC_ARB_RPCS) & set(rp.PUBLIC_ARB_SEPOLIA_RPCS),
          "mainnet and Sepolia public pools are disjoint")

    # ── no user sources -> full built-in public pool, in canonical order ─────
    eps = rp.build_rpc_endpoints({})
    check(eps == list(rp.PUBLIC_ARB_RPCS),
          "empty env -> full mainnet public pool in canonical order", str(eps))
    eps_bad_chain = rp.build_rpc_endpoints({"CHAIN_ID": "not-a-number"})
    check(eps_bad_chain == list(rp.PUBLIC_ARB_RPCS),
          "malformed CHAIN_ID falls back to mainnet public pool")

    # ── CHAIN_ID=421614 is chain-aware: Sepolia pool + RPC_URL_SEPOLIA ───────
    eps_sep = rp.build_rpc_endpoints({"CHAIN_ID": "421614"})
    check(eps_sep == list(rp.PUBLIC_ARB_SEPOLIA_RPCS),
          "CHAIN_ID=421614 empty env -> Sepolia public pool", str(eps_sep))
    check(rp.env_chain_id({"CHAIN_ID": "421614"}) == 421614, "env_chain_id parses 421614")
    check(rp.public_rpc_endpoints(421614) == rp.PUBLIC_ARB_SEPOLIA_RPCS,
          "public_rpc_endpoints(421614) selects Sepolia pool")

    env_sep = {
        "CHAIN_ID": "421614",
        "RPC_URL_SEPOLIA": "https://my-sep.rpc/one",
        "ALCHEMY_ARB_KEY": "key-mainnet-only",
        "ALCHEMY_KEY_2": "key-mainnet-only-two",
        "RPC_URL2": "https://my-sep.rpc/two",
    }
    eps_sep = rp.build_rpc_endpoints(env_sep)
    check(eps_sep == ["https://my-sep.rpc/one", "https://my-sep.rpc/two",
                      *rp.PUBLIC_ARB_SEPOLIA_RPCS],
          "Sepolia build includes RPC_URL_SEPOLIA, skips mainnet-only Alchemy, appends Sepolia pool",
          str(eps_sep))
    check(not any("arb-mainnet.g.alchemy.com" in u for u in eps_sep),
          "Sepolia build never emits mainnet-only Alchemy URLs")

    # ── RPC_URL_SEPOLIA must not leak into the mainnet numbered list ─────────
    env_main_sep = {
        "RPC_URL_SEPOLIA": "https://my-sep.rpc/one",
        "RPC_URL": "https://my-main.rpc/one",
    }
    eps_main_sep = rp.build_rpc_endpoints(env_main_sep)
    check(eps_main_sep == ["https://my-main.rpc/one", *rp.PUBLIC_ARB_RPCS],
          "RPC_URL_SEPOLIA is never swept into a mainnet build", str(eps_main_sep))

    # ── deterministic priority order ─────────────────────────────────────────
    def alch_url(key):
        return rp.ALCHEMY_ARB_URL.format(key)

    env_order = {
        "ALCHEMY_ARB_KEY": "primary",
        "ALCHEMY_KEY_10": "ten",
        "ALCHEMY_KEY_2": "two",
        "ALCHEMY_KEY_BACKUP": "backup",
        "RPC_URL": "https://primary.rpc/one",
        "ARB_RPC_URL": "https://ignored-alias.rpc/x",
        "RPC_URL10": "https://numbered.rpc/ten",
        "RPC_URL2": "https://numbered.rpc/two",
        "RPC_URL_BACKUP": "https://numbered.rpc/backup",
        "RPC_URL_SEPOLIA": "https://ignored-sep.rpc/x",
        "RPC_FALLBACKS": "https://fb.rpc/a,https://fb.rpc/b",
    }
    expected_user = [
        alch_url("primary"),
        alch_url("two"),
        alch_url("ten"),
        alch_url("backup"),
        "https://primary.rpc/one",
        "https://numbered.rpc/two",
        "https://numbered.rpc/ten",
        "https://numbered.rpc/backup",
        "https://fb.rpc/a",
        "https://fb.rpc/b",
    ]
    eps_order = rp.build_rpc_endpoints(env_order)
    check(eps_order == expected_user + list(rp.PUBLIC_ARB_RPCS),
          "priority order: Alchemy (numeric suffix sort) -> URL alias -> numbered -> fallbacks -> public pool",
          str(eps_order))
    check("https://ignored-alias.rpc/x" not in eps_order,
          "RPC_URL alias group only keeps the first non-empty alias")
    check("https://ignored-sep.rpc/x" not in eps_order,
          "RPC_URL_SEPOLIA is excluded from the mainnet numbered list")

    # ── placeholders and whitespace-only values are filtered ─────────────────
    env_placeholder = {
        "ALCHEMY_ARB_KEY": "YOUR_ALCHEMY_KEY_HERE",
        "ALCHEMY_KEY_2": "your_alchemy_key_here",
        "RPC_URL": "https://arb-mainnet.g.alchemy.com/v2/YOUR_ALCHEMY_KEY_HERE",
        "ARB_RPC_URL": "https://real.alias.rpc/x",  # shadowed by placeholder RPC_URL
        "RPC_URL2": "   ",
        "RPC_URL3": "https://valid.rpc/three",
        "RPC_FALLBACKS": " , https://fb.rpc/ok , https://your_key.invalid/x ",
    }
    eps_ph = rp.build_rpc_endpoints(env_placeholder)
    check(eps_ph == ["https://valid.rpc/three", "https://fb.rpc/ok",
                     *rp.PUBLIC_ARB_RPCS],
          "placeholder keys/URLs, shadowed alias and whitespace slots are dropped",
          str(eps_ph))
    check(not rp.is_valid_rpc("   "), "is_valid_rpc rejects whitespace-only strings")
    check(not rp.is_valid_rpc("https://x.rpc/a b"), "is_valid_rpc rejects embedded whitespace")
    check(not rp.is_valid_rpc("https://x.rpc/YOUR_KEY"), "is_valid_rpc rejects YOUR_KEY placeholder")
    check(rp.is_valid_rpc(" https://x.rpc/ok "), "is_valid_rpc accepts trimmable URL")

    # ── dedup + public pool always last ──────────────────────────────────────
    env_dup = {
        "RPC_URL": "https://dup.rpc/x",
        "RPC_URL2": "https://dup.rpc/x",
        "RPC_URL3": "https://second.rpc/y",
        "RPC_URL4": rp.PUBLIC_ARB_RPCS[2],
        "RPC_FALLBACKS": "https://second.rpc/y,https://fb.rpc/z," + rp.PUBLIC_ARB_RPCS[0],
    }
    eps_dup = rp.build_rpc_endpoints(env_dup)
    check(eps_dup == ["https://dup.rpc/x", "https://second.rpc/y", "https://fb.rpc/z",
                      *rp.PUBLIC_ARB_RPCS],
          "duplicates removed, user-listed public URLs dropped from user slots, full public pool last",
          str(eps_dup))
    check(len(eps_dup) == len(set(eps_dup)), "built endpoint list has no duplicates")

    # ── configured_rpc_endpoints: raw user sources before pool/dedup ────────
    configured = rp.configured_rpc_endpoints(env_dup)
    check(configured == ["https://dup.rpc/x", "https://dup.rpc/x", "https://second.rpc/y",
                         rp.PUBLIC_ARB_RPCS[2], "https://second.rpc/y",
                         "https://fb.rpc/z", rp.PUBLIC_ARB_RPCS[0]],
          "configured_rpc_endpoints exposes the raw configured list (pre-dedup/pool)",
          str(configured))
    check(rp.configured_rpc_endpoints({"CHAIN_ID": "421614", "ALCHEMY_ARB_KEY": "k",
                                       "RPC_URL_SEPOLIA": "https://sep.rpc/x"})
          == ["https://sep.rpc/x"],
          "configured_rpc_endpoints is chain-aware (skips Alchemy on Sepolia, keeps RPC_URL_SEPOLIA)")
    check(rp.configured_rpc_endpoints({"RPC_URL": "https://arb-mainnet.g.alchemy.com/v2/YOUR_KEY"}) == [],
          "configured_rpc_endpoints drops placeholders")

    # ── public_rpc_endpoints_for_env dispatches on CHAIN_ID ──────────────────
    check(rp.public_rpc_endpoints_for_env({"CHAIN_ID": "421614"}) == rp.PUBLIC_ARB_SEPOLIA_RPCS,
          "public_rpc_endpoints_for_env selects Sepolia pool for 421614")
    check(rp.public_rpc_endpoints_for_env({}) == rp.PUBLIC_ARB_RPCS,
          "public_rpc_endpoints_for_env defaults to mainnet pool")

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
