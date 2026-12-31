"""
rpc_endpoints.py — the ONE definition of the Arbitrum RPC endpoint list.

Extracted so the engine (flash_loan_engine.build_rpc_endpoints) and `jdl
integrate` (integrate.check_rpc_endpoints) compute the exact same list from the
same rules and can never drift. Pure and dependency-free (no web3), so the
lightweight integrate path can import it without pulling in the whole engine.

The rules are the engine's long-standing behavior, extended with a pool of
built-in public endpoints so a single rate-limited public node never takes
the engine offline:

  • `_env_first` picks the first NON-EMPTY alias (before any validity check), so
    a placeholder RPC_URL shadows a later real ARB_RPC_URL (they're a group, and
    the first one set wins — even if it turns out invalid).
  • Explicit/numbered RPC URLs must pass `is_valid_rpc` (rejects the YOUR_ALCHEMY
    /YOUR_KEY placeholders and URLs containing spaces).
  • On Arbitrum One, ALCHEMY_ARB_KEY / ALCHEMY_ARBITRUM_KEY (first non-empty)
    plus EVERY non-empty ALCHEMY_KEY_* are turned into arb-mainnet URLs, then
    run through the SAME `is_valid_rpc` filter as explicit URLs — so a
    placeholder key like YOUR_ALCHEMY_KEY_HERE (which would only 401) is dropped
    and never counted as a real source.
  • CHAIN_ID=421614 (Arbitrum Sepolia) skips the mainnet-only Alchemy URLs and
    `RPC_URL_SEPOLIA` becomes an explicit source; `RPC_URL_SEPOLIA` is never
    swept into the mainnet list as a numbered RPC_URLn.
  • A pool of public endpoints for the configured chain is always appended last
    (multiple Arbitrum One endpoints on mainnet, multiple Sepolia endpoints on
    the testnet), and the whole list is de-duplicated preserving order. Any
    user-listed public endpoint is dropped from its earlier slot so the public
    pool always runs as the last-resort group, in its canonical order.
"""
from __future__ import annotations

from typing import List, Mapping, Tuple

ALCHEMY_ARB_URL = "https://arb-mainnet.g.alchemy.com/v2/{}"
MAINNET_CHAIN_ID = 42161
SEPOLIA_CHAIN_ID = 421614

#: Public Arbitrum One endpoints, verified live (eth_chainId -> 0xa4b1) at
#: config time. Tried in this order after every user-configured endpoint.
#: Fastest first, as measured on 2026-12-27; 1rpc.io was removed because it
#: returned errors and blocks up to 9 behind.
#: Keep in sync with node/src/rpc.js.
PUBLIC_ARB_RPCS: Tuple[str, ...] = (
    "https://arbitrum-one-rpc.publicnode.com",
    "https://arbitrum.drpc.org",
    "https://arb1.arbitrum.io/rpc",
    "https://arbitrum-one.public.blastapi.io",
)

#: Public Arbitrum Sepolia endpoints (chainId 421614), verified live.
PUBLIC_ARB_SEPOLIA_RPCS: Tuple[str, ...] = (
    "https://arbitrum-sepolia-rpc.publicnode.com",
    "https://arbitrum-sepolia.drpc.org",
    "https://sepolia-rollup.arbitrum.io/rpc",
    "https://arbitrum-sepolia.gateway.tenderly.co",
)

#: Backwards-compatible alias for the first mainnet public endpoint (display /
#: "is this a public endpoint?" checks that assume the primary node).
PUBLIC_ARB_RPC = PUBLIC_ARB_RPCS[0]

# Sort key for RPC_URL* names with non-numeric suffixes (e.g. RPC_URL_BACKUP);
# must be larger than any realistic numeric suffix so they sort after numbered ones.
_NON_NUMERIC_SUFFIX_SORT_KEY = 10 ** 9

# RPC_URL* names that belong to another chain and must never be treated as
# numbered/extra Arbitrum One slots.
_RESERVED_RPC_NAMES = frozenset({"RPC_URL_SEPOLIA"})


def _env_first(env: Mapping[str, str], *names: str, default: str = "") -> str:
    """First non-empty (after strip) value among the alias names — the engine's
    `_env()`. Note: this does NOT skip placeholders; the first alias that is set
    wins, and validity is judged afterwards by the caller."""
    for name in names:
        val = env.get(name, "")
        if val and val.strip():
            return val.strip()
    return default


def is_valid_rpc(url: str) -> bool:
    """A usable explicit RPC URL: non-empty, no YOUR_ALCHEMY/YOUR_KEY placeholder,
    no spaces. Marker checks are case-INSENSITIVE (like env_autowire.is_placeholder),
    so a lower-case template value `.../your_alchemy_key_here` is rejected too."""
    if not isinstance(url, str):
        return False
    stripped = url.strip()
    low = stripped.lower()
    return (bool(stripped) and "your_alchemy" not in low and "your_key" not in low
            and not any(ch.isspace() for ch in stripped))


def env_chain_id(env: Mapping[str, str]) -> int:
    """CHAIN_ID from an env mapping, defaulting to Arbitrum One when unset or
    malformed (the engine records a config issue for malformed values itself)."""
    raw = (env.get("CHAIN_ID", "") or "").strip()
    if not raw:
        return MAINNET_CHAIN_ID
    try:
        return int(raw)
    except (TypeError, ValueError):
        return MAINNET_CHAIN_ID


def public_rpc_endpoints(chain_id: int = MAINNET_CHAIN_ID) -> Tuple[str, ...]:
    """Built-in public fallback endpoints for `chain_id` (mainnet by default)."""
    return PUBLIC_ARB_SEPOLIA_RPCS if chain_id == SEPOLIA_CHAIN_ID else PUBLIC_ARB_RPCS


def public_rpc_endpoints_for_env(env: Mapping[str, str]) -> Tuple[str, ...]:
    """Built-in public fallback endpoints for the chain selected by `env`."""
    return public_rpc_endpoints(env_chain_id(env))


def _suffix_sort_key(suffix: str, name: str) -> Tuple[int, str]:
    return (int(suffix) if suffix.isdigit() else _NON_NUMERIC_SUFFIX_SORT_KEY, name)


def configured_rpc_endpoints(env: Mapping[str, str]) -> List[str]:
    """The raw ordered list of RPC URLs the user's env configures (before
    de-duplication and before the built-in public pool is appended)."""
    chain_id = env_chain_id(env)
    is_sepolia = chain_id == SEPOLIA_CHAIN_ID
    eps: List[str] = []

    # 1) Alchemy (mainnet only) — dedicated key group first, then every
    #    ALCHEMY_KEY_*. Build the URL and keep it only if valid, so a placeholder
    #    key (YOUR_ALCHEMY_KEY_HERE) — which would only 401 — is dropped, not
    #    counted as a real source. Alchemy URLs are hardcoded to arb-mainnet, so
    #    they are skipped on the Sepolia config (get_w3 would only reject them
    #    after a wasted round-trip).
    if not is_sepolia:
        alch = _env_first(env, "ALCHEMY_ARB_KEY", "ALCHEMY_ARBITRUM_KEY")
        if alch:
            url = ALCHEMY_ARB_URL.format(alch)
            if is_valid_rpc(url):
                eps.append(url)
        extra_alch = []
        for name, val in env.items():
            if name.startswith("ALCHEMY_KEY_") and val and val.strip():
                url = ALCHEMY_ARB_URL.format(val.strip())
                if is_valid_rpc(url):
                    extra_alch.append((_suffix_sort_key(name[len("ALCHEMY_KEY_"):], name), url))
        for _, url in sorted(extra_alch):
            eps.append(url)

    # 2) Explicit URL group (first non-empty alias, then validated), the
    #    chain-specific Sepolia slot on the testnet, then RPC_URLn.
    rpc = _env_first(env, "RPC_URL", "ARBITRUM_RPC_URL", "ARB_RPC_URL")
    if is_valid_rpc(rpc):
        eps.append(rpc.strip())
    if is_sepolia:
        sep = _env_first(env, "RPC_URL_SEPOLIA")
        if is_valid_rpc(sep):
            eps.append(sep.strip())
    numbered = []
    for name, val in env.items():
        if not name.startswith("RPC_URL") or name == "RPC_URL" or name in _RESERVED_RPC_NAMES:
            continue
        suffix = name[len("RPC_URL"):]
        if not is_valid_rpc(val):
            continue
        numbered.append((_suffix_sort_key(suffix, name), val.strip()))
    for _, url in sorted(numbered):
        eps.append(url)

    # 3) RPC_FALLBACKS comma list.
    for url in (_env_first(env, "RPC_FALLBACKS", default="") or "").split(","):
        if is_valid_rpc(url):
            eps.append(url.strip())
    return eps


def alchemy_disabled(env: Mapping[str, str]) -> bool:
    """True when the operator forbids Alchemy endpoints (RPC_DISABLE_ALCHEMY=1).

    Any truthy value (1/true/yes/on) disables them. This filters BOTH the
    key-derived ``*.alchemy.com`` URLs and an explicit Alchemy URL placed in
    ``RPC_URL``/``RPC_URLn``, so a stale key or URL can never be selected.
    """
    raw = (env.get("RPC_DISABLE_ALCHEMY", "") or env.get("RPC_NO_ALCHEMY", "")).strip().lower()
    return raw in ("1", "true", "yes", "on")


def _is_alchemy_url(url: str) -> bool:
    low = (url or "").lower()
    return "alchemy.com" in low or "alchemyapi.io" in low or "g.alchemy.com" in low


def build_rpc_endpoints(env: Mapping[str, str]) -> List[str]:
    """The de-duplicated RPC URL list for the configured chain, in the order the
    engine tries them. Pass os.environ (engine) or a parsed .env dict (integrate).
    User endpoints come first; the built-in public pool for the chain is always
    appended last."""
    chain_id = env_chain_id(env)
    publics = public_rpc_endpoints(chain_id)
    public_set = set(publics)
    eps = configured_rpc_endpoints(env)
    if alchemy_disabled(env):
        eps = [url for url in eps if not _is_alchemy_url(url)]

    # De-duplicate the user's endpoints, DROPPING any that equal a built-in
    # public endpoint, then append the full public pool in canonical order.
    # (If a user lists a public URL as RPC_URLn / in RPC_FALLBACKS, keeping
    # its first occurrence would let it run ahead of later private fallbacks,
    # and would hide the other public endpoints behind it — so public
    # endpoints always form the trailing group.)
    seen, out = set(), []
    for url in eps:
        if url in public_set or url in seen:
            continue
        seen.add(url)
        out.append(url)
    out.extend(publics)
    return out
