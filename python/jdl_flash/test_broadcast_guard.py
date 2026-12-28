"""
Tests for broadcast_guard.py — the config gate and typed network confirmation
every standalone signing script runs before broadcasting.

Pure: no chain, no network, no .env file. Run: cd python && python3 jdl_flash/test_broadcast_guard.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import broadcast_guard as bg
from jdl_flash import config as cfg


def main():
    passed = failed = 0

    def check(cond, msg):
        nonlocal passed, failed
        if cond:
            passed += 1; print(f"  ✓ {msg}")
        else:
            failed += 1; print(f"  ✗ {msg}")

    def run_confirm(chain_id, answer, plan=("deploy X",)):
        out, prompts = [], []

        def ask(prompt):
            prompts.append(prompt)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        ok = bg.confirm(chain_id, plan, ask=ask, say=out.append)
        return ok, out, prompts

    # ── network names ────────────────────────────────────────────────────────
    check(bg.network_slug(42161) == "arbitrum-one", "42161 is arbitrum-one")
    check(bg.network_slug(421614) == "arbitrum-sepolia", "421614 is arbitrum-sepolia")
    check(bg.network_slug(11155111) is None, "Ethereum Sepolia (11155111) is not a supported network")

    # ── config gate ──────────────────────────────────────────────────────────
    cfg.reset()
    os.environ.pop("JDLTEST_CHAIN_ID", None)
    out = []
    check(bg.config_blockers() == [], "a clean registry has no blockers")
    check(bg.require_clean_config(say=out.append) is True and out == [], "a clean config passes silently")

    # The motivating failure: a CHAIN_ID typo falls back to the mainnet default.
    os.environ["JDLTEST_CHAIN_ID"] = "42l614"
    chain = cfg.env_int("JDLTEST_CHAIN_ID", default=42161, minimum=1)
    check(chain == 42161, "a CHAIN_ID typo silently resolves to mainnet (the hazard being guarded)")
    out = []
    check(bg.require_clean_config(say=out.append) is False, "that typo blocks signing")
    check(any("JDLTEST_CHAIN_ID" in line and "42l614" in line for line in out),
          "the refusal names the bad variable and its value")
    check(len(bg.config_blockers()) == 1, "config_blockers() returns the issue line")
    os.environ.pop("JDLTEST_CHAIN_ID", None)
    cfg.reset()

    # ── typed confirmation ───────────────────────────────────────────────────
    ok, out, prompts = run_confirm(421614, "arbitrum-sepolia")
    check(ok is True, "typing the exact network name confirms")
    check(len(prompts) == 1 and '"arbitrum-sepolia"' in prompts[0], "the prompt names the exact text to type")
    check(any("deploy X" in line for line in out), "the plan is shown before asking")

    ok, _, _ = run_confirm(421614, "  arbitrum-sepolia \n")
    check(ok is True, "surrounding whitespace is tolerated")

    ok, out, _ = run_confirm(421614, "y")
    check(ok is False, "a reflexive 'y' does not broadcast")
    check(any("Aborted" in line for line in out), "an abort says nothing was sent")

    ok, _, _ = run_confirm(421614, "arbitrum-one")
    check(ok is False, "typing the WRONG network's name aborts (operator expected a different chain)")

    ok, _, _ = run_confirm(421614, "ARBITRUM-SEPOLIA")
    check(ok is False, "the match is exact, not case-insensitive")

    ok, _, _ = run_confirm(421614, EOFError())
    check(ok is False, "a closed stdin aborts instead of crashing")

    ok, out, prompts = run_confirm(1, "arbitrum-one")
    check(ok is False and prompts == [], "an unsupported chain is refused without prompting")

    # One caller (the bridge deposit) names a chain outside NETWORKS for itself;
    # that never makes the chain acceptable to anyone else.
    prompts = []
    ok = bg.confirm(11155111, ("deposit",), ask=lambda p: prompts.append(p) or "ethereum-sepolia",
                    say=lambda line: None, networks={11155111: "ethereum-sepolia"})
    check(ok is True and '"ethereum-sepolia"' in prompts[0], "a caller-named chain confirms with its own name")
    ok, _, prompts = run_confirm(11155111, "ethereum-sepolia")
    check(ok is False and prompts == [] and bg.network_slug(11155111) is None,
          "without that caller's name, Ethereum Sepolia is still refused")
    check(bg.tx_link(11155111, "0xabc") == "https://sepolia.etherscan.io/tx/0xabc",
          "Ethereum Sepolia transactions link to its explorer")

    ok, out, _ = run_confirm(42161, "arbitrum-one")
    check(ok is True, "mainnet confirms only with 'arbitrum-one'")
    check(any("MAINNET" in line for line in out), "a mainnet broadcast carries an explicit real-funds warning")
    _, out, _ = run_confirm(421614, "arbitrum-sepolia")
    check(not any("MAINNET" in line for line in out), "a testnet broadcast does not")

    # ── RPC description ──────────────────────────────────────────────────────
    public = "https://arb1.arbitrum.io/rpc"
    mask = lambda u: u.replace("SECRETKEY123", "SECR***")
    mine = "https://arb-sepolia.g.alchemy.com/v2/SECRETKEY123"
    line = bg.describe_rpc(public, [mine, public], public, mask)
    check("public fallback" in line, "flags the public node answering while a configured endpoint was skipped")
    line = bg.describe_rpc(mine, [mine, public], public, mask)
    check("public fallback" not in line and "SECR***" in line and "SECRETKEY123" not in line,
          "a configured endpoint is shown masked, without the fallback warning")
    line = bg.describe_rpc(public, [public], public, mask)
    check("public fallback" not in line, "no warning when the public node is the only endpoint configured")

    from jdl_flash.rpc_endpoints import PUBLIC_ARB_RPCS
    publics = list(PUBLIC_ARB_RPCS)
    line = bg.describe_rpc(publics[1], [mine, *publics], publics, mask)
    check("public fallback" in line,
          "flags a secondary public endpoint answering while configured endpoints exist")
    line = bg.describe_rpc(mine, [mine, *publics], publics, mask)
    check("public fallback" not in line and "SECR***" in line and "SECRETKEY123" not in line,
          "configured endpoint is masked and not flagged when the full public pool is passed")
    line = bg.describe_rpc(publics[2], publics, publics, mask)
    check("public fallback" not in line,
          "no warning when only the built-in public pool is configured")

    cfg.reset()
    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
