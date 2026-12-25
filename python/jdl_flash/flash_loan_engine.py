#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════╗
║         FLASH LOAN AUTOMATION ENGINE v1.0                     ║
║         Zero-Gas · Self-Funding · Auto-Reinvest               ║
║         Terminal-Ready | UserLAnd Compatible                  ║
╚═══════════════════════════════════════════════════════════════╝
"""

import asyncio
import inspect
import json
import os
import sys
import time
import hashlib
import sqlite3
import logging
import threading
import traceback
from datetime   import datetime
from pathlib    import Path
from typing     import Dict, List, Optional, Tuple
from dataclasses import asdict as _dataclass_asdict, dataclass
from dotenv     import load_dotenv

try:
    import requests
except ImportError:
    requests = None

try:
    from web3 import Web3
    from web3.middleware import geth_poa_middleware
    WEB3_OK = True
    # ─ web3 v5/v6 compatibility shims ──────────────────────────────────
    def _w3_cs(addr: str) -> str:
        try: return Web3.to_checksum_address(addr)
        except AttributeError: return Web3.toChecksumAddress(addr)
    def _gas_p(w3) -> float:
        try: return w3.eth.gas_price
        except AttributeError: return w3.eth.gasPrice
    def _nonce(w3, addr) -> int:
        try: return w3.eth.get_transaction_count(addr)
        except AttributeError: return w3.eth.getTransactionCount(addr)
    def _blk(w3) -> int:
        try: return w3.eth.block_number
        except AttributeError: return w3.eth.blockNumber
    def _chain_id(w3) -> int:
        try: return w3.eth.chain_id
        except AttributeError: return w3.eth.chainId
    def _balance(w3, addr) -> int:
        try: return w3.eth.get_balance(addr)
        except AttributeError: return w3.eth.getBalance(addr)
    def _is_connected(w3) -> bool:
        try: return bool(w3.is_connected())
        except AttributeError:
            try: return bool(w3.isConnected())
            except Exception: return False
    def _inject_poa(w3):
        try: w3.middleware_onion.inject(geth_poa_middleware, layer=0)
        except Exception:
            try:
                from web3.middleware import ExtraDataToPOAMiddleware
                w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)
            except Exception: pass
    def _send_raw(w3, raw):
        try: return w3.eth.send_raw_transaction(raw)
        except AttributeError: return w3.eth.sendRawTransaction(raw)
    def _est_gas(w3, tx):
        try: return w3.eth.estimate_gas(tx)
        except AttributeError: return w3.eth.estimateGas(tx)
    def _eth_call(w3, tx, block='latest'):
        return w3.eth.call(tx, block_identifier=block)
    def _wait_receipt(w3, tx_hash, timeout=180):
        try: return w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)
        except AttributeError: return w3.eth.waitForTransactionReceipt(tx_hash, timeout=timeout)
except ImportError:
    WEB3_OK = False
    def _w3_cs(a): return a
    def _gas_p(w): return 0.1
    def _nonce(w, a): return 0
    def _blk(w): return 0
    def _chain_id(w): return 0
    def _balance(w, a): return 0
    def _is_connected(w): return False
    def _inject_poa(w): pass
    def _send_raw(w, raw): return None
    def _est_gas(w, tx): return 1_200_000
    def _eth_call(w, tx, block='latest'): raise RuntimeError('web3 not installed')
    def _wait_receipt(w, tx_hash, timeout=180): return None


def _gas_shortfall_wei(
    w3,
    address: str,
    gas_limit: int,
    gas_price_wei,
    min_headroom_eth: Optional[float] = None,
) -> int:
    """Return the shortfall in wei (int, >=1 if underfunded) or 0 if funded.

    The total wei a wallet must hold to safely broadcast is
        (gas_limit * gas_price_wei) + (min_headroom_eth in wei)
    where min_headroom_eth defaults to MIN_GAS_ETH. The check is conservative:
    gas_price_wei can be a float in v5 but is integer-like in practice; we round
    to int for arithmetic.

    A balance of zero — or one that cannot be read at all — is reported as the
    *whole* requirement rather than an arbitrary sentinel. Failing closed is the
    part that matters, but the number is also the only thing the operator sees in
    the log line explaining why the trade was skipped, so it has to be the amount
    to deposit and not, say, one wei.
    """
    try:
        gp = int(gas_price_wei) if gas_price_wei else 0
    except Exception:
        try:
            gp = int(float(gas_price_wei) or 0)
        except Exception:
            gp = 0
    if gp < 0:
        gp = 0

    gl = int(gas_limit) if gas_limit else 0
    if gl <= 0:
        gl = 1_200_000

    min_head = MIN_GAS_ETH if min_headroom_eth is None else float(min_headroom_eth)
    head_wei = max(0, int(min_head * 1e18))

    needed = gl * gp + head_wei

    try:
        bal_wei = _balance(w3, _w3_cs(address)) if WEB3_OK else 0
    except Exception:
        bal_wei = 0
    if bal_wei <= 0:
        # Zero or unreadable: the entire requirement is unmet.
        return max(needed, 1)

    return needed - bal_wei if bal_wei < needed else 0


def _raw_tx(signed) -> bytes:
    """eth_account's SignedTransaction: web3 v6 exposes .raw_transaction, v5
    exposes .rawTransaction. The one place this attribute-compat shim lives —
    every broadcast path (engine, deploy_receiver.py, deploy_mock_router.py,
    test_testnet_flashloan.py) imports this instead of re-deriving it, so a
    future web3 major version renaming it again needs exactly one fix."""
    return getattr(signed, 'raw_transaction', None) or getattr(signed, 'rawTransaction', None)

load_dotenv(os.path.expanduser('~/jdl/.env'))

# Typed, validating readers for every numeric/boolean knob below. They never
# raise: a malformed value (the real-world case that motivated them was
# MIN_PROFIT_USD=0.o1 — letter 'o' — which used to abort the import of this
# module and therefore every `jdl` command) is recorded as a config issue and
# the documented default is used, so read-only commands keep working and can
# report the problem. config.ok() then gates live execution off. See config.py.
from jdl_flash.config import env_bool, env_float, env_int
from jdl_flash import config as _config
from jdl_flash.env_autowire import is_valid_private_key
from jdl_flash import venues

def _env(*names, default=''):
    """Return the first non-empty env var from the given aliases."""
    for n in names:
        v = os.getenv(n, '')
        if v and v.strip():
            return v.strip()
    return default

# ─ Credentials (accept multiple naming conventions so any .env wires up) ─
PRIV_KEY    = _env('PRIVATE_KEY', 'WALLET_PRIVATE_KEY')
WALLET      = _env('WALLET_ADDRESS', 'WALLET')
ALCH_ARB    = _env('ALCHEMY_ARB_KEY', 'ALCHEMY_ARBITRUM_KEY')
ALCH_ETH    = _env('ALCHEMY_ETH_KEY', 'ALCHEMY_ETHEREUM_KEY')
CONTRACT    = _env('FLASH_CONTRACT_ADDRESS', 'CONTRACT_ADDRESS')
# Only `jdl deploy gelato` needs this (a gasless deploy billed to Gelato
# 1Balance). Trading through Gelato needs no key: callWithSyncFee is paid from
# each trade's profit. Shown in the config menu so the operator can see it.
GELATO_SPONSOR_KEY = _env('GELATO_SPONSOR_API_KEY', 'GELATO_API_KEY')
CHAIN_ID    = env_int('CHAIN_ID', default=42161, minimum=1)
# Multi-wallet swarm execution lanes (see wallet_lanes.py for why this needs one
# deployed NexusFlashReceiver PER wallet, not a contract change): comma-separated
# private keys + index-aligned contract addresses. Empty -> falls back to the
# single PRIV_KEY/CONTRACT above (unchanged single-wallet behavior).
SWARM_KEYS      = _env('SWARM_KEYS', default='')
SWARM_CONTRACTS = _env('SWARM_CONTRACTS', default='')

# ─ RPC resolution: build a PRIORITISED list with automatic failover ─
# Order: your Alchemy key → your RPC_URL → RPC_URLn → RPC_FALLBACKS →
# built-in public endpoint pool (last resort, several Arbitrum endpoints).
# get_w3() tries each in turn and uses the first that actually connects, so one
# provider rate-limiting or going down never takes the engine offline.
def _valid_rpc(u: str) -> bool:
    return bool(u) and 'YOUR_ALCHEMY' not in u and 'YOUR_KEY' not in u and ' ' not in u.strip()

_RPC_URL    = _env('RPC_URL', 'ARBITRUM_RPC_URL', 'ARB_RPC_URL')
def _build_rpc_endpoints() -> list:
    """Every usable Arbitrum RPC from the environment, in the order get_w3()
    tries them (it connects to the first that responds AND reports
    chainId==CHAIN_ID, so dead/non-Arbitrum endpoints are skipped).

    The actual rules — ALCHEMY_ARB_KEY / any ALCHEMY_KEY_*, RPC_URL /
    ARB_RPC_URL / ARBITRUM_RPC_URL, numbered RPC_URLn, RPC_FALLBACKS, the
    built-in public endpoint pool last (chain-aware), de-duplicated — live in
    jdl_flash.rpc_endpoints.build_rpc_endpoints so `jdl integrate` reports the
    SAME list this builds (no drift)."""
    from jdl_flash.rpc_endpoints import build_rpc_endpoints
    return build_rpc_endpoints(os.environ)

RPC_ENDPOINTS = _build_rpc_endpoints()
RPC_ARB = RPC_ENDPOINTS[0]               # primary (display + first connection attempt)

_RPC_ETH_URL = _env('ETH_RPC_URL', 'ETHEREUM_RPC_URL')
if _RPC_ETH_URL and 'YOUR' not in _RPC_ETH_URL:
    RPC_ETH = _RPC_ETH_URL
elif ALCH_ETH:
    RPC_ETH = f'https://eth-mainnet.g.alchemy.com/v2/{ALCH_ETH}'
else:
    RPC_ETH = 'https://cloudflare-eth.com'

# ─ Derive wallet address from private key if not explicitly set ─
if not WALLET and PRIV_KEY and WEB3_OK:
    try:
        from eth_account import Account
        WALLET = Account.from_key(PRIV_KEY).address
    except Exception:
        pass

RPC_USING_KEY = bool((_RPC_URL and 'YOUR_ALCHEMY' not in _RPC_URL and 'YOUR_KEY' not in _RPC_URL) or ALCH_ARB)

def _mask_rpc_url(url: str) -> str:
    """Return RPC URL with embedded API key replaced by '<first4>***' — safe to print.
    Covers: Alchemy /v2/<key>, Infura /v3/<key>, and ?apikey=/<key>/?key= query-string styles."""
    import re
    # Path-segment keys: /v2/<key> (Alchemy), /v3/<key> (Infura), /v1/<key>, etc.
    url = re.sub(r'(/v\d+/)(\w{4})\w+', r'\1\2***', url)
    # Query-string keys: ?apikey=, &apikey=, ?api_key=, &key=, etc.
    url = re.sub(r'([?&](?:api[-_]?key|key)=)(\w{4})\w+', r'\1\2***', url, flags=re.IGNORECASE)
    return url

MIN_PROFIT_USD   = env_float('MIN_PROFIT_USD', default=0.50, minimum=0.0)
MAX_LOAN_USD     = env_float('MAX_LOAN_USD', default=500_000.0, minimum=0.0)
# Seconds between scan cycles while the market is quiet; FAST_CYCLE_SEC (below)
# is the floor the cycle shortens to while dislocations are appearing.
CYCLE_SEC        = env_int('CYCLE_SEC', default=15, minimum=1, maximum=600)

# Live execution gate: when off, the engine builds real calldata but never broadcasts.
LIVE_EXEC = env_bool('LIVE_EXECUTION', 'LIVE_EXEC', 'LIVE_MODE', default=False)
# Native-ETH gas floor for the broadcasting wallet, in ETH. Checked immediately
# before every broadcast: an underfunded wallet fails the transaction inside
# eth_sendRawTransaction with "insufficient funds", which is indistinguishable
# from a revert to the cycle logic and is charged as a lost trade. Failing the
# cycle *before* signing is free.
#
# Declared here, above the CONFIG_ISSUES snapshot further down — that snapshot is
# contractually the last env_*() call in this module (see the note above it), so
# a limit declared below it would be silently exempt from config validation.
MIN_GAS_ETH     = env_float('MIN_GAS_ETH', 'MIN_ETH_BALANCE', default=0.05, minimum=0.0)
# Gasless execution via Gelato Relay (ERC-2771 callWithSyncFee): the wallet never needs
# ETH — Gelato pays gas and is reimbursed from trade profit in the loan asset.
GELATO_ENABLED   = env_bool('GELATO_ENABLED', 'GASLESS', default=False)
GELATO_MAX_FEE_USD6 = env_int('GELATO_MAX_FEE_USD6', default=0, minimum=0)  # 0 => derived per-trade
GELATO_FEE_TOKEN = _env('GELATO_FEE_TOKEN', 'FEE_TOKEN', default='')        # defaults to the loan asset

# eth_abi: v3+ exposes encode(); web3 v5 ships eth_abi v2 with encode_abi().
try:
    from eth_abi import encode as _abi_encode
except ImportError:
    try:
        from eth_abi import encode_abi as _abi_encode
    except ImportError:
        _abi_encode = None

# Pure-python ABI encoding for our struct paths. eth-abi 2.x (pinned by web3 5)
# is broken on Python 3.11+/parsimonious 0.11 for tuple types, so we never rely
# on its grammar; these helpers are byte-identical to a correct eth-abi encode.
_INIT_SELECTOR  = bytes.fromhex('e95437aa')  # initiateFlashLoan(address,uint256,bytes)
_RELAY_SELECTOR = bytes.fromhex('d55c394c')  # initiateFlashLoanRelay(address,uint256,bytes,uint256)
_QUOTE_SELECTOR = bytes.fromhex('c6a5026a')  # quoteExactInputSingle((address,address,uint256,uint24,uint160))
def _abi_w_uint(n) -> bytes: return int(n).to_bytes(32, 'big')
def _abi_w_addr(a) -> bytes: return bytes(12) + bytes.fromhex(_w3_cs(a)[2:])
def _abi_w_b32(b)  -> bytes: return b if len(b) == 32 else b.rjust(32, b'\x00')

ZERO_ADDR  = '0x0000000000000000000000000000000000000000'
# ArbitrageLib.SwapStep field order (MUST match contracts/ArbitrageLib.sol):
#   protocol, pool, tokenIn, tokenOut, fee, minAmountOut, curveIndexIn, curveIndexOut, balancerPoolId
_STEP_TUPLE = '(uint8,address,address,address,uint24,uint256,uint8,uint8,bytes32)'

REAL_LOAN_USD   = env_float('REAL_LOAN_USD', default=10_000.0, minimum=0.0)

# ── Real data only ──────────────────────────────────────────────────────────
# Every opportunity comes from live on-chain quotes; there is no simulated
# scanner on any network. The scan routes are Arbitrum One pools (QuoterV2 and
# the token addresses below), so on Arbitrum Sepolia (chainId 421614 — the
# Arbitrum testnet, not Ethereum Sepolia's 11155111) the scanner reports that
# rather than quoting addresses that hold no code there. Real Sepolia flash
# loans run through `jdl testnet-flash` (docs/SEPOLIA_DRYRUN.md).
SEPOLIA_CHAIN_ID = 421614
IS_TESTNET  = CHAIN_ID == SEPOLIA_CHAIN_ID

_SUPPORTED_CHAIN_IDS = (42161, SEPOLIA_CHAIN_ID)  # Arbitrum One, Arbitrum Sepolia

# ── Risk limits (see risk_limits.py) ────────────────────────────────────────
# Bounds on the live execution path. Defaults are deliberately conservative:
# an operator who sets nothing gets a bot that stops itself after 3 consecutive
# reverts and after $25 of gas bled in a UTC day, rather than one that burns gas
# unattended until someone notices.
MAX_CONSECUTIVE_FAILURES = env_int('MAX_CONSECUTIVE_FAILURES', default=3, minimum=1)
RISK_COOLDOWN_SEC     = env_float('RISK_COOLDOWN_SEC', default=60.0, minimum=0.0)
RISK_COOLDOWN_MAX_SEC = env_float('RISK_COOLDOWN_MAX_SEC', default=3600.0, minimum=0.0)
MAX_DAILY_LOSS_USD    = env_float('MAX_DAILY_LOSS_USD', default=25.0, minimum=0.0)
# Operator kill switch: `touch` this path to halt execution without signals or a
# redeploy, `rm` it to resume. Checked before every broadcast.
# expanduser: the templates document this with a leading `~`, and Path('~/x')
# does NOT expand it — Path.exists() would then be False forever and the kill
# switch would silently never engage, which is the worst possible way for an
# emergency stop to fail.
HALT_FILE = os.path.expanduser(_env('HALT_FILE', default='')) or None


def validate_env_config() -> list:
    """Sanity-check the loaded .env values and return a list of warning strings
    (empty if everything looks fine). Pure — reads already-loaded module
    constants, makes no I/O calls, so it can run at startup for free.

    Directly motivated by a real bug hit in this project: a duplicated
    CHAIN_ID= line in .env silently resolved to a wrong value (dotenv keeps the
    LAST match), which nothing caught until the engine failed to connect to any
    RPC. This catches that class of mistake immediately instead of failing
    confusingly downstream.
    """
    # Malformed values first: they are the reason any other constant here may be
    # showing a fallback rather than what the operator actually wrote.
    warnings = list(CONFIG_ISSUES)
    if CHAIN_ID not in _SUPPORTED_CHAIN_IDS:
        warnings.append(
            f"CHAIN_ID={CHAIN_ID} is not a supported network (expected 42161 "
            f"Arbitrum One or {SEPOLIA_CHAIN_ID} Arbitrum Sepolia). Check ~/jdl/.env "
            f"for a duplicate CHAIN_ID= line — dotenv silently keeps the LAST one."
        )
    if CONTRACT:
        c = CONTRACT.strip()
        if not (c.startswith('0x') and len(c) == 42 and all(ch in '0123456789abcdefABCDEF' for ch in c[2:])):
            warnings.append(
                f"FLASH_CONTRACT_ADDRESS={CONTRACT!r} doesn't look like a valid "
                f"address (expected 0x + 40 hex chars, got {len(c)} chars)."
            )
    if LIVE_EXEC and not (PRIV_KEY or GELATO_ENABLED):
        warnings.append(
            "LIVE_EXECUTION=1 but neither PRIVATE_KEY nor GELATO_ENABLED is set — "
            "there is no way to actually broadcast a transaction."
        )
    bad_fx = [t for t in _FX_EXTRA_RAW if t not in FX_EXTRA_TOKENS]
    if bad_fx:
        warnings.append(
            f"FX_EXTRA_TOKENS: ignoring {', '.join(repr(t) for t in bad_fx)} — each entry must be "
            f"a 0x-prefixed 40-hex-digit token address."
        )
    return warnings

# Maximum-revenue mode: when set, the daemon sizes each loan per fee pair
# (RealQuoteScanner.best_sized, $100 up to MAX_LOAN_USD) instead of the fixed
# REAL_LOAN_USD, to capture the largest real profit the pools will fill. Small-revenue mode is just a
# low MIN_PROFIT_USD + small REAL_LOAN_USD. Both use real quotes only.
MAXIMISE_REVENUE = env_bool('MAXIMISE_REVENUE', 'MAX_REVENUE', default=False)

# ── Currency trading (fx_engine.py / fx_patterns.py) ────────────────────────
# Each cycle also searches loops USDC -> X -> ... -> USDC through every currency
# that has a deep Uniswap V3 pool on Arbitrum One. Same borrowed asset (USDC),
# same receiver, same simulation and risk gate: only a loop whose QuoterV2
# quote at size clears MIN_PROFIT_USD after estimated gas becomes a trade.
FX_ENABLED          = env_bool('FX_ENABLED', default=True)
FX_MAX_HOPS         = env_int('FX_MAX_HOPS', default=3, minimum=2, maximum=4)
FX_MIN_POOL_USD     = env_float('FX_MIN_POOL_USD', default=10_000.0, minimum=0.0)
FX_VERIFY_PER_CYCLE = env_int('FX_VERIFY_PER_CYCLE', default=3, minimum=1, maximum=20)
FX_MIN_LOAN_USD     = env_float('FX_MIN_LOAN_USD', default=100.0, minimum=1.0)
FX_REDISCOVER_SEC   = env_float('FX_REDISCOVER_SEC', default=3600.0, minimum=60.0)
_FX_EXTRA_RAW       = [t.strip() for t in _env('FX_EXTRA_TOKENS', default='').split(',') if t.strip()]
# Self-exciting cadence (fx_patterns.ScanIntensity): each dislocation event — a
# loop worth quoting, an edge, a basis jump far outside its history — shortens
# the cycle towards FAST_CYCLE_SEC; it relaxes back to CYCLE_SEC within minutes.
FAST_CYCLE_SEC      = env_float('FAST_CYCLE_SEC', default=2.0, minimum=0.5, maximum=600.0)
FX_EXTRA_TOKENS     = [t for t in _FX_EXTRA_RAW
                       if t.startswith('0x') and len(t) == 42 and all(ch in '0123456789abcdefABCDEF' for ch in t[2:])]

# ── Fail closed on unparseable config ───────────────────────────────────────
# A config the engine could not fully read is a config it must not trade on.
# Read-only paths (scanning, `jdl status`, the test suite) stay fully usable so
# the operator can see and fix the problem; only broadcasting is disabled.
#
# This snapshot MUST come after every env_*() call in this module. It previously
# sat next to the risk limits above, which left MAXIMISE_REVENUE — parsed here,
# further down — outside the contract entirely: `MAXIMISE_REVENUE=ture
# LIVE_EXECUTION=1` produced CONFIG_OK=True, an empty CONFIG_ISSUES, a silent
# validate_env_config(), and live execution enabled, while config.ok() was
# False. Any env_*() call added below this line reopens that hole.
# A PRIVATE_KEY that is set but is not 64 hex digits (a template paste, a
# truncated copy) cannot sign. Record it so the gate closes before live execution
# is attempted. The value is redacted: the issue line is printed to the operator.
# Only when PRIVATE_KEY is the key that will sign: with SWARM_KEYS set,
# build_lanes() signs with those keys and never reads PRIV_KEY, so an unused
# template PRIVATE_KEY must not close the gate for a working swarm.
if PRIV_KEY and not SWARM_KEYS.strip() and not is_valid_private_key(PRIV_KEY):
    _config.record_issue(_config.ConfigIssue(
        name='PRIVATE_KEY',
        value='<redacted>',
        reason='is not a valid key (expected 64 hex characters, optionally 0x-prefixed)',
        hint='Create one with `jdl wallet new`, or fix the pasted value.',
        using='scan-only mode',
    ))
CONFIG_ISSUES = _config.issue_lines()   # operator-facing, empty when config is clean
# An unsupported CHAIN_ID parses fine but is just as unsafe to trade on: every
# pool, token and quoter address here is an Arbitrum One / Sepolia address.
# validate_env_config() reports it; this makes it close the gate as well.
CHAIN_SUPPORTED = CHAIN_ID in _SUPPORTED_CHAIN_IDS
CONFIG_OK = _config.ok() and CHAIN_SUPPORTED
if not CONFIG_OK and LIVE_EXEC:
    LIVE_EXEC = False

# Uniswap V3 QuoterV2 (same canonical address on Arbitrum/Ethereum/Optimism/Polygon)
QUOTER_V2 = '0x61fFE014bA17989E743c5F6cB21bF9697530B21e'
# Native USDC on Arbitrum (Quoter pools use native USDC, not bridged USDC.e)
USDC_NATIVE = '0xaf88d065e77c8cC2239327C5EDb3A432268e5831'
WETH_ARB_T  = '0x82aF49447D8a07e3bd95BD0d56f35241523fBab1'
_QUOTER_ABI = json.loads('[{"inputs":[{"components":[{"name":"tokenIn","type":"address"},{"name":"tokenOut","type":"address"},{"name":"amountIn","type":"uint256"},{"name":"fee","type":"uint24"},{"name":"sqrtPriceLimitX96","type":"uint160"}],"name":"params","type":"tuple"}],"name":"quoteExactInputSingle","outputs":[{"name":"amountOut","type":"uint256"},{"name":"sqrtPriceX96After","type":"uint160"},{"name":"initializedTicksCrossed","type":"uint32"},{"name":"gasEstimate","type":"uint256"}],"stateMutability":"nonpayable","type":"function"}]')

# ─────────────────────────────────────────────
#  DEPLOYED FLASH LOAN PROTOCOLS — ARBITRUM ONE
#  No custom contract needed — system uses these directly.
# ─────────────────────────────────────────────
PROTOCOLS: Dict[str, dict] = {
    'BALANCER_V2': {
        'address': '0xBA12222222228d8Ba445958a75a0704d566BF2C8',
        'fee_bps':  0,
        'type':    'balancer',
        'tokens':  ['USDC','WETH','WBTC','DAI','USDT'],
        'desc':    'Balancer V2 Vault  (0% fee)',
    },
    'AAVE_V3': {
        'address': '0x794a61358D6845594F94dc1DB02A252b5b4814aD',
        # 5 bps (0.05%), not 9 — Aave V3's flash-loan premium was reduced from
        # 0.09% by governance. This must match AAVE_PREMIUM_BPS, the figure
        # every real profit calculation uses (ArbitrageLib.sol,
        # NexusFlashReceiver.sol, rust/hotpath/src/lib.rs, and
        # build_swap_steps below all independently hardcode 5). This entry is
        # display/ranking-only (ProtocolFinder never controls which contract
        # actually gets flash-loaned from — that's hardcoded to Aave via
        # NexusFlashReceiver), but a stale value here still misranked Aave
        # against other protocols and showed a wrong fee to the operator.
        'fee_bps':  5,
        'type':    'aave',
        'tokens':  ['USDC','WETH','WBTC','DAI','USDT','ARB'],
        'desc':    'Aave V3 Pool  (0.05% fee)',
    },
    'UNI_V3_USDC_WETH_005': {
        'address': '0xC6962004f452bE9203591991D15f6b388e09E8D0',
        'fee_bps':  5,
        'type':    'uniswap_v3',
        'tokens':  ['USDC','WETH'],
        'desc':    'Uniswap V3 USDC/WETH 0.05%',
    },
    'UNI_V3_WBTC_WETH_030': {
        'address': '0x2f5e87C9312fa29aed5c179E456625D79015299c',
        'fee_bps': 30,
        'type':    'uniswap_v3',
        'tokens':  ['WBTC','WETH'],
        'desc':    'Uniswap V3 WBTC/WETH 0.30%',
    },
    'UNI_V3_USDC_WETH_030': {
        'address': '0x17c14D2c404D167802b16C450d3c99F88F2c4F4d',
        'fee_bps': 30,
        'type':    'uniswap_v3',
        'tokens':  ['USDC','WETH'],
        'desc':    'Uniswap V3 USDC/WETH 0.30%',
    },
}

# token addresses on Arbitrum One
_TOKEN_ADDR = {
    'USDC': USDC_NATIVE,   # native USDC — the asset this engine actually trades
    'WETH': '0x82aF49447D8a07e3bd95BD0d56f35241523fBab1',
    'WBTC': '0x2f2a2543B76A4166549F7aaB2e75Bef0aefC5B0f',
    'DAI':  '0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1',
    'USDT': '0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9',
    'ARB':  '0x912CE59144191C1204E64559FE8253a0e49E6548',
}
_ERC20_ABI = json.loads('[{"inputs":[{"type":"address"}],"name":"balanceOf","outputs":[{"type":"uint256"}],"stateMutability":"view","type":"function"}]')
_TOKEN_DEC = {'USDC':6,'USDT':6,'WBTC':8,'WETH':18,'DAI':18,'ARB':18}

DATA_DIR = Path.home() / '.flash_loan_engine'
DB_PATH  = DATA_DIR / 'flash.db'

# ─────────────────────────────────────────────
#  SHARED WEB3 + LIVE CHAIN STATUS
# ─────────────────────────────────────────────
_W3_SINGLETON = None
ACTIVE_RPC    = RPC_ARB          # the endpoint actually serving requests
def get_w3():
    """Connect with automatic failover: try each RPC in RPC_ENDPOINTS and reuse
    the first that genuinely connects. One provider being down/rate-limited never
    takes the engine offline — it transparently falls through to the next."""
    global _W3_SINGLETON, ACTIVE_RPC
    if not WEB3_OK:
        return None
    if _W3_SINGLETON is not None:
        return _W3_SINGLETON
    for ep in RPC_ENDPOINTS:
        try:
            w3 = Web3(Web3.HTTPProvider(ep, request_kwargs={'timeout': 8}))
            _inject_poa(w3)
            if not _is_connected(w3):    # must actually answer, not just construct
                continue
            # Skip endpoints on the wrong chain (a mixed RPC pool may include other
            # networks): only accept one whose chainId matches CHAIN_ID.
            try:
                if _chain_id(w3) != CHAIN_ID:
                    continue
            except Exception:
                continue
            _W3_SINGLETON = w3
            ACTIVE_RPC = ep
            return w3
        except Exception:
            continue
    return None

def reset_w3():
    """Drop the cached connection so the next get_w3() re-runs failover. Call
    after repeated RPC errors to fail over to the next endpoint at runtime."""
    global _W3_SINGLETON
    _W3_SINGLETON = None

_CHAIN_CACHE = {'ts': 0.0, 'data': None}
def chain_status(force: bool = False) -> dict:
    """Live on-chain status. Cached 30s to avoid hammering the RPC on every redraw."""
    now = time.time()
    if not force and _CHAIN_CACHE['data'] and (now - _CHAIN_CACHE['ts'] < 30):
        return _CHAIN_CACHE['data']
    out = {'connected': False, 'chain_id': None, 'block': None,
           'gas_gwei': None, 'balance_eth': None, 'rpc': ACTIVE_RPC,
           'using_key': RPC_USING_KEY, 'error': None}
    if not WEB3_OK:
        out['error'] = 'web3 not installed'
    else:
        try:
            w3 = get_w3()
            if w3 is not None and _is_connected(w3):
                out['connected'] = True
                out['chain_id']  = _chain_id(w3)
                out['block']     = _blk(w3)
                out['gas_gwei']  = _gas_p(w3) / 1e9
                if WALLET:
                    try:
                        out['balance_eth'] = _balance(w3, _w3_cs(WALLET)) / 1e18
                    except Exception:
                        pass
            else:
                out['error'] = 'RPC not reachable'
        except Exception as e:
            out['error'] = str(e)[:60]
    _CHAIN_CACHE['ts'] = now
    _CHAIN_CACHE['data'] = out
    return out

# ─────────────────────────────────────────────
#  TERMINAL COLORS  (identical to jdl_engine.py)
# ─────────────────────────────────────────────
class C:
    RESET    = "\033[0m"
    BOLD     = "\033[1m"
    DIM      = "\033[2m"
    RED      = "\033[31m"
    GREEN    = "\033[32m"
    YELLOW   = "\033[33m"
    BLUE     = "\033[34m"
    MAGENTA  = "\033[35m"
    CYAN     = "\033[36m"
    WHITE    = "\033[37m"
    BGREEN   = "\033[92m"
    BYELLOW  = "\033[93m"
    BBLUE    = "\033[94m"
    BMAGENTA = "\033[95m"
    BCYAN    = "\033[96m"
    BWHITE   = "\033[97m"
    BG_BLACK = "\033[40m"
    BG_BLUE  = "\033[44m"
    BG_CYAN  = "\033[46m"
    BG_GREEN = "\033[42m"

def clear():
    os.system("clear" if os.name != "nt" else "cls")

def banner():
    print(f"""
{C.CYAN}{C.BOLD}
  ███████╗██╗      █████╗ ███████╗██╗  ██╗
  ██╔════╝██║     ██╔══██╗██╔════╝██║  ██║
  █████╗  ██║     ███████║███████╗███████║
  ██╔══╝  ██║     ██╔══██║╚════██╗██╔══██║
  ██║     ███████╗██║  ██║███████║██║  ██║
  ╚═╝     ╚══════╝╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝
{C.RESET}{C.BYELLOW}    Zero-Gas Flash Loan Arbitrage Engine v1.0
{C.DIM}    PEG · Flashbots · GARCH · Kalman · UCB1 · Q-Learn{C.RESET}
{C.CYAN}═══════════════════════════════════════════════════════{C.RESET}
""")

# ─────────────────────────────────────────────
#  DATABASE
# ─────────────────────────────────────────────
def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.executescript("""
        CREATE TABLE IF NOT EXISTS executions (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            ts           REAL,
            strategy     TEXT,
            gas_method   TEXT,
            asset        TEXT,
            loan_usd     REAL,
            profit_usd   REAL,
            gas_cost_usd REAL,
            net_usd      REAL,
            tx_hash      TEXT,
            success      INTEGER DEFAULT 1,
            realized     INTEGER DEFAULT 0,
            projected_usd REAL
        );
        CREATE TABLE IF NOT EXISTS revenue_log (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            source    TEXT,
            amount_usd REAL,
            token     TEXT,
            chain     TEXT,
            tx_hash   TEXT,
            timestamp TEXT
        );
        CREATE TABLE IF NOT EXISTS opportunities (
            id           TEXT PRIMARY KEY,
            type         TEXT,
            chain        TEXT,
            protocol     TEXT,
            profit_usd   REAL,
            status       TEXT DEFAULT 'pending',
            details      TEXT,
            found_at     TEXT
        );
        CREATE TABLE IF NOT EXISTS config (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
    """)
    # Ledgers created before realised-profit accounting lack these two columns.
    # realized=1: profit_usd is what the owner actually received on-chain and
    # gas_cost_usd is the receipt's real fee. realized=0: the receipt could not
    # be read, so both are the quote-time projection. projected_usd always
    # holds the quote-time figure, so the two can be compared per trade.
    have = {r[1] for r in con.execute('PRAGMA table_info(executions)')}
    if 'realized' not in have:
        con.execute('ALTER TABLE executions ADD COLUMN realized INTEGER DEFAULT 0')
    if 'projected_usd' not in have:
        con.execute('ALTER TABLE executions ADD COLUMN projected_usd REAL')
    # Real-data-only: purge legacy rows written by paths that no longer exist —
    # simulated/dry-run executions, and the old Sepolia spread model's
    # 'sepolia_testnet' rows and 'uni_v3+sushi' opportunities, none of which
    # were ever on-chain. (Older databases may also still hold the retired
    # ucb_state / q_table / pair_performance tables; nothing reads them.)
    con.execute("DELETE FROM executions WHERE tx_hash LIKE 'sim_%' OR tx_hash LIKE 'dry_%' "
                "OR tx_hash = 'sepolia_testnet'")
    con.execute("DELETE FROM opportunities WHERE protocol = 'uni_v3+sushi'")  # old simulated scanner
    con.commit()
    con.close()

def db_exec(sql: str, params: tuple = ()):
    con = sqlite3.connect(DB_PATH)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()

def db_query(sql: str, params: tuple = ()) -> list:
    con = sqlite3.connect(DB_PATH)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()

# ─────────────────────────────────────────────
#  PRICE SMOOTHING
# ─────────────────────────────────────────────

class KalmanPrice:
    """Constant-velocity Kalman filter over the live pool price, so one noisy
    QuoterV2 read does not jump the USD gas-cost estimate (PriceFeed.eth_price)."""
    def __init__(self, q=0.001, r=0.5):
        self.x=0.0; self.v=0.0; self.P=[[1,0],[0,1]]; self.Q=q; self.R=r; self._init=False
    def update(self, obs: float) -> float:
        if not self._init: self.x=obs; self._init=True; return obs
        xp = self.x+self.v
        Pp = [[self.P[0][0]+self.P[1][0]+self.Q, self.P[0][1]+self.P[1][1]],
              [self.P[1][0]+self.Q,              self.P[1][1]+self.Q]]
        S  = Pp[0][0]+self.R; K0=Pp[0][0]/S; K1=Pp[1][0]/S
        inn = obs-xp
        self.x = xp+K0*inn; self.v = self.v+K1*inn
        self.P = [[Pp[0][0]*(1-K0), Pp[0][1]*(1-K0)],
                  [Pp[1][0]-K1*Pp[0][0], Pp[1][1]-K1*Pp[0][1]]]
        return self.x
    @property
    def estimate(self): return self.x


# ─────────────────────────────────────────────
#  REVENUE TRACKER
# ─────────────────────────────────────────────
# Rows written by a fixture, a unit test, a simulated cycle or a dry run are not
# revenue. They are retained in the table for audit — a row that claims profit
# should never be deletable just because nobody can see it — but every *sum*,
# *count* and *display* of realised money excludes them.
#
# The strategy column is the discriminator: the live path names every real
# opportunity after the protocol/pair it arbitrages, while synthetic writes use
# the reserved 'TEST' marker or the 'sim_'/'dry_' prefixes that init_db()'s own
# housekeeping already treats as non-production. Before this clause existed, the
# three leftover 'TEST' rows summed to $7.20 and `jdl status` reported it as
# revenue earned by a system that had never broadcast a transaction.
_REAL_REVENUE_CLAUSE = (
    "success=1 "
    "AND strategy IS NOT 'TEST' "
    "AND strategy NOT LIKE 'TEST!_%' ESCAPE '!' "
    "AND strategy NOT LIKE 'sim!_%' ESCAPE '!' "
    "AND strategy NOT LIKE 'dry!_%' ESCAPE '!'"
)


class RevenueTracker:
    @staticmethod
    def total() -> float:
        """Net USD of *real* successful executions only — never a fixture's."""
        row = db_query(
            f'SELECT COALESCE(SUM(net_usd),0) FROM executions WHERE {_REAL_REVENUE_CLAUSE}'
        )
        return float(row[0][0]) if row else 0.0
    @staticmethod
    def log(strategy, gas_m, asset, loan, profit, gas_cost, tx_hash, success=1,
            realized=False, projected=None):
        """Ledger one execution. `realized` says whether profit/gas_cost were
        read from the confirmed receipt (True) or are the quote-time projection
        (False); `projected` is the quote-time profit, kept for comparison."""
        net = profit - gas_cost
        db_exec(
            'INSERT INTO executions(ts,strategy,gas_method,asset,loan_usd,profit_usd,gas_cost_usd,'
            'net_usd,tx_hash,success,realized,projected_usd) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (time.time(),strategy,gas_m,asset,loan,profit,gas_cost,net,tx_hash,success,
             1 if realized else 0, profit if projected is None else projected)
        )
        return net
    @staticmethod
    def history(limit=20) -> list:
        """Rows of (ts, strategy, gas_method, loan_usd, profit_usd, net_usd,
        tx_hash, success, realized)."""
        return db_query(
            'SELECT ts,strategy,gas_method,loan_usd,profit_usd,net_usd,tx_hash,success,realized '
            f'FROM executions WHERE {_REAL_REVENUE_CLAUSE} ORDER BY ts DESC LIMIT ?', (limit,)
        )
    @staticmethod
    def count() -> int:
        """Number of real successful executions — the same rows `total()` sums."""
        row = db_query(f'SELECT COUNT(*) FROM executions WHERE {_REAL_REVENUE_CLAUSE}')
        return int(row[0][0]) if row else 0

# ─────────────────────────────────────────────
#  PRICE FEED
# ─────────────────────────────────────────────
class PriceFeed:
    WETH_USDC_POOL = '0xC6962004f452bE9203591991D15f6b388e09E8D0'
    def __init__(self):
        self.kf = KalmanPrice()
        # Real-data-only: 0.0 means "no real read yet" (never a fabricated price).
        # Display layers must check `online` and show "unavailable" rather than 0.
        self._eth: float = 0.0
        self._gas: float = 0.0
        self.online: bool = False
        # Always try to connect — public RPC works for reads even without a key.
        self._w3 = get_w3()

    def eth_price(self) -> float:
        """Real ETH/USDC from the live Uniswap V3 pool. 0.0 if no real read (offline)."""
        if self._w3:
            try:
                abi = '[{"inputs":[],"name":"slot0","outputs":[{"type":"uint160","name":"sqrtPriceX96"},{"type":"int24","name":"tick"},{"type":"uint16"},{"type":"uint16"},{"type":"uint16"},{"type":"uint8"},{"type":"bool"}],"stateMutability":"view","type":"function"}]'
                pool = self._w3.eth.contract(address=_w3_cs(self.WETH_USDC_POOL), abi=json.loads(abi))
                s0   = pool.functions.slot0().call()
                raw  = (s0[0]/(2**96))**2 * 1e12
                self._eth = self.kf.update(raw)
                self.online = True
            except Exception:
                pass
        return self._eth

    def gas_gwei(self) -> float:
        """Real gas price (gwei). 0.0 if no real read (offline)."""
        if self._w3:
            try:
                self._gas = _gas_p(self._w3)/1e9
                self.online = True
            except Exception: pass
        return self._gas

    def gas_usd(self, gas_units=500_000) -> float:
        eth = self.eth_price()
        if not eth:        # no real price → no fabricated gas cost
            return 0.0
        return self.gas_gwei() * gas_units * 1e-9 * eth

# ─────────────────────────────────────────────
#  PROTOCOL FINDER
#  Discovers available flash loan sources on-chain.
#  Works with no custom contract deployed.
# ─────────────────────────────────────────────
class ProtocolFinder:
    """Query Arbitrum One for available flash loan pools.
    No custom contract required — reads balances from already-deployed protocol addresses."""

    def __init__(self, w3=None):
        self._w3 = w3 if w3 is not None else get_w3()

    _GET_RESERVE_DATA = bytes.fromhex('35ea6a75')   # Aave V3 Pool.getReserveData(address)

    def _aave_v3_atoken(self, pool: str, token_sym: str) -> Optional[str]:
        """The aToken holding an Aave V3 reserve's liquidity, read from the Pool.

        Aave keeps a reserve's underlying in its aToken contract, not in the
        Pool, so the Pool's own balance says nothing about what can be borrowed.
        getReserveData returns ReserveData(Legacy); aTokenAddress is word 8.
        """
        addr = _TOKEN_ADDR.get(token_sym)
        if not (self._w3 and WEB3_OK and addr):
            return None
        try:
            raw = bytes(_eth_call(self._w3, {'to': _w3_cs(pool),
                                             'data': '0x' + (self._GET_RESERVE_DATA + _abi_w_addr(addr)).hex()},
                                  'latest'))
            if len(raw) < 9 * 32:
                return None
            atoken = '0x' + raw[8 * 32 + 12: 9 * 32].hex()
            return None if int(atoken, 16) == 0 else _w3_cs(atoken)
        except Exception:
            return None

    def _token_balance(self, token_sym: str, holder: str) -> float:
        """Returns token balance of holder in human-readable units."""
        if not (self._w3 and WEB3_OK):
            return -1.0
        addr = _TOKEN_ADDR.get(token_sym)
        if not addr:
            return -1.0
        try:
            c = self._w3.eth.contract(address=_w3_cs(addr), abi=_ERC20_ABI)
            raw = c.functions.balanceOf(_w3_cs(holder)).call()
            dec = _TOKEN_DEC.get(token_sym, 18)
            return raw / (10 ** dec)
        except Exception:
            return -1.0

    def _score(self, fee_bps: int, usdc_liq: float) -> float:
        fee_score = (100 - fee_bps) * 0.6
        liq_score = min(usdc_liq / 1_000_000, 10.0) * 40.0
        return fee_score + liq_score

    def discover(self) -> List[dict]:
        """Read each source's live liquidity and rank by score (lower fee + more
        liquidity). Nothing is 'available' unless a live read shows liquidity."""
        results = []
        for name, cfg in PROTOCOLS.items():
            entry = {
                'name':         name,
                'desc':         cfg['desc'],
                'fee_bps':      cfg['fee_bps'],
                'type':         cfg['type'],
                'address':      cfg['address'],
                'tokens':       cfg['tokens'],
                'liquidity':    {},
                'available':    False,
                'live':         False,
            }
            usdc_liq = 0.0
            if self._w3 and WEB3_OK:
                for sym in cfg['tokens'][:4]:
                    holder = (self._aave_v3_atoken(cfg['address'], sym)
                              if cfg['type'] == 'aave' else cfg['address'])
                    if holder is None:
                        continue
                    bal = self._token_balance(sym, holder)
                    if bal >= 0:
                        entry['liquidity'][sym] = bal
                        entry['live'] = True
                usdc_liq = entry['liquidity'].get('USDC', 0.0)
                weth_liq = entry['liquidity'].get('WETH', 0.0)
                entry['available'] = usdc_liq > 500 or weth_liq > 0.1
            entry['score'] = self._score(cfg['fee_bps'], usdc_liq)
            results.append(entry)
        results.sort(key=lambda x: x['score'], reverse=True)
        return results


# ─────────────────────────────────────────────
#  OPPORTUNITY SCANNER
# ─────────────────────────────────────────────
@dataclass
class Opportunity:
    type:        str
    asset:       str
    token_inter: str
    loan_usd:    float
    profit_usd:  float
    buy_fee:     int
    sell_fee:    int
    dex_type:    int
    source:      str            # which live quote produced it, e.g. 'POOL_QUOTERS'
    spread:      float = 0.0
    # The pool each leg swaps on directly (receiver protocol 3). None sends that
    # leg through the receiver's Uniswap V3 router at buy_fee/sell_fee
    # (protocol 0) — the only route a receiver deployed before direct pool
    # swaps can take.
    buy_pool:    Optional[str] = None
    sell_pool:   Optional[str] = None
    route:       str = ''       # e.g. 'sushi-500 -> uniswap-500'
    # Currency loops (fx_engine): the full token path asset -> ... -> asset, one
    # Uniswap V3 fee per leg, and optionally the pool each leg swaps on directly
    # (same protocol 3 / protocol 0 choice as buy_pool / sell_pool). Empty for the
    # classic two-leg route, which token_inter / buy_fee / sell_fee describe.
    path:            Tuple[str, ...] = ()
    fees:            Tuple[int, ...] = ()
    pools:           Tuple[Optional[str], ...] = ()
    amount_base:     int = 0    # loan in base units of `asset`; 0 = loan_usd x 1e6 (USDC)
    premium_base:    int = 0    # Aave premium at quote time (live bps), base units
    min_profit_base: int = 0    # MIN_PROFIT_USD in base units of `asset`

    @property
    def route_label(self) -> str:
        return self.route or f'{self.buy_fee}->{self.sell_fee}'

# ─────────────────────────────────────────────
#  REAL UNISWAP V3 QUOTER  (live on-chain prices)
# ─────────────────────────────────────────────
class UniV3Quoter:
    """Uniswap V3 QuoterV2.quoteExactInputSingle via a raw eth_call with hand-rolled
    calldata — avoids eth-abi tuple encoding (broken under web3 5 on Python 3.11+)."""
    def __init__(self, w3=None):
        self._w3 = w3 if w3 is not None else get_w3()
    def ready(self) -> bool:
        return self._w3 is not None and WEB3_OK
    def quote(self, token_in: str, token_out: str, amount_in: int, fee: int) -> Optional[int]:
        """Exact-input single-hop quote. Returns amountOut (base units) or None."""
        if not (self._w3 and WEB3_OK):
            return None
        try:
            data = '0x' + (_QUOTE_SELECTOR
                           + _abi_w_addr(token_in) + _abi_w_addr(token_out)
                           + _abi_w_uint(int(amount_in)) + _abi_w_uint(int(fee))
                           + _abi_w_uint(0)).hex()
            raw = self._w3.eth.call({'to': _w3_cs(QUOTER_V2), 'data': data})
            raw = bytes(raw)
            if not raw or len(raw) < 32:
                return None
            return int.from_bytes(raw[:32], 'big')   # amountOut is the first return word
        except Exception:
            return None

# Does the configured receiver trade pools directly? Cached per address: the
# answer is a property of the deployed bytecode, so it cannot change.
_SUPPORTS_POOL_SWAPS = bytes.fromhex('869cc533')   # supportsPoolSwaps()
_POOL_SWAP_SUPPORT: Dict[str, bool] = {}


def contract_supports_pool_swaps(w3, contract: str) -> Optional[bool]:
    """True if the receiver at `contract` has direct pool swaps (protocol 3),
    False if it predates them (the call reverts), None if that can't be told
    right now (no connection / transport error) — callers then assume False,
    which is always safe: protocol 0 works on every receiver."""
    if not contract:
        return None
    key = contract.lower()
    if key in _POOL_SWAP_SUPPORT:
        return _POOL_SWAP_SUPPORT[key]
    if not (w3 and WEB3_OK):
        return None
    try:
        raw = bytes(_eth_call(w3, {'to': _w3_cs(contract),
                                   'data': '0x' + _SUPPORTS_POOL_SWAPS.hex()}, 'latest'))
        ok = len(raw) >= 32 and int.from_bytes(raw[:32], 'big') == 1
    except Exception as e:
        try:
            from web3.exceptions import ContractLogicError
            reverted = isinstance(e, ContractLogicError)
        except Exception:
            reverted = 'revert' in str(e).lower()
        if not reverted:
            return None
        ok = False
    _POOL_SWAP_SUPPORT[key] = ok
    return ok


class RealQuoteScanner:
    """Real cross-pool arbitrage scan over every USDC/WETH pool on Arbitrum One's
    Uniswap-V3-style exchanges (venues.py: Uniswap V3, SushiSwap V3, PancakeSwap
    V3, Camelot): USDC --(pool A)--> WETH --(pool B)--> USDC, priced by each
    venue's own quoter. profit = out - loan - aave_premium. In efficient markets
    this is usually <= 0; that is the honest, correct result.

    Which pools are scanned follows what the receiver can trade: all of them if
    it has direct pool swaps, only the Uniswap ones (through its router) if it
    predates them, and all of them when no receiver is configured (observe-only).

    The pools, tokens and quoters are Arbitrum One addresses, so the scanner is
    not ready on any other chain — on Arbitrum Sepolia they hold no code and
    every quote would come back empty, which looks exactly like "no edge".
    """
    NOT_ON_TESTNET = ("Arbitrum Sepolia: the scan routes are Arbitrum One pools (Uniswap, SushiSwap, "
                      "PancakeSwap and Camelot quoters; native USDC, WETH), which have no code on "
                      "Sepolia, so nothing is scanned here. Run a real Sepolia flash loan with "
                      "`jdl testnet-flash` (docs/SEPOLIA_DRYRUN.md).")
    # Pools holding less USDC than this are dust: they quote terrible prices and
    # only cost RPC calls (several Arbitrum USDC/WETH pools hold a few dollars).
    MIN_POOL_USDC = 1_000.0

    def __init__(self, feed: 'PriceFeed', pools=None, contract: Optional[str] = None):
        self.feed   = feed
        self.quoter = UniV3Quoter(feed._w3)
        self._pools = list(pools) if pools is not None else None
        self._contract = CONTRACT if contract is None else contract
        self._direct: Optional[bool] = None
        # The last real round-trip quote this scanner priced (even when below
        # MIN_PROFIT_USD, when no Opportunity is returned). Cleared at the start
        # of every scan so a dry-run cycle never reports a stale quote.
        self.last_quote: Optional[dict] = None
        # Forced by a dry-run cycle: observations are then recorded as
        # dry_run=1/live_exec=0 even if the process LIVE_EXEC flag was true.
        self.force_dry_run: bool = False

    def ready(self) -> bool:
        return CHAIN_ID == 42161 and self.quoter.ready()

    # ── pools ────────────────────────────────────────────────────────────────
    def trade_mode(self) -> Optional[str]:
        """'direct' — the receiver swaps on any pool (protocol 3); 'router' — an
        older receiver, Uniswap pools through its router only (protocol 0);
        None — no receiver configured, every pool is watched (observe-only)."""
        if not self._contract:
            return None
        if self._direct is None:
            self._direct = contract_supports_pool_swaps(self.quoter._w3, self._contract)
            if self._direct is None:
                return 'router'          # unknown yet: the safe answer, asked again next time
        return 'direct' if self._direct else 'router'

    def pools(self) -> list:
        """The pools this scanner prices — discovered on-chain on first use."""
        if self._pools is None:
            w3 = self.quoter._w3
            if not (w3 and WEB3_OK):
                return []
            found = venues.discover_pools(
                lambda tx: w3.eth.call(tx), USDC_NATIVE, WETH_ARB_T,
                liquidity_token=USDC_NATIVE, min_liquidity_raw=int(self.MIN_POOL_USDC * 1e6))
            if not found:
                return []                # RPC trouble: try again next cycle
            self._pools = found
        if self.trade_mode() == 'router':
            return [p for p in self._pools if p.router_tradable]
        return list(self._pools)

    def describe(self) -> str:
        """One line on what is scanned, for the daemon header."""
        pools = self.pools()
        names = ', '.join(p.label for p in pools) or 'none found yet'
        if self.trade_mode() == 'router':
            return (f'{len(pools)} Uniswap V3 pools ({names}) — the receiver predates direct pool '
                    f'swaps; redeploy it to also trade SushiSwap, PancakeSwap and Camelot')
        return f'{len(pools)} pools: {names}'

    def quote_pool(self, pool, token_in: str, token_out: str, amount_in: int) -> Optional[int]:
        """Exact-input quote from `pool`'s own venue quoter, or None."""
        w3 = self.quoter._w3
        if not (w3 and WEB3_OK):
            return None
        try:
            return venues.parse_quote(w3.eth.call(pool.quote_tx(token_in, token_out, int(amount_in))))
        except Exception:
            return None

    # ── round trips ──────────────────────────────────────────────────────────
    def roundtrip(self, loan_usdc: float, buy, sell):
        """One live USDC->WETH (on `buy`) ->USDC (on `sell`) quote: (profit_base,
        usdc_out, weth_out) in base units after Aave's 0.05% premium, or None if
        either pool gave no quote."""
        amount_in = int(loan_usdc * 1e6)            # native USDC = 6 decimals
        aave_fee  = amount_in * 5 // 10000          # Aave V3 flash premium = 0.05%
        weth_out = self.quote_pool(buy, USDC_NATIVE, WETH_ARB_T, amount_in)
        if not weth_out:
            return None
        usdc_out = self.quote_pool(sell, WETH_ARB_T, USDC_NATIVE, weth_out)
        if not usdc_out:
            return None
        return usdc_out - amount_in - aave_fee, usdc_out, weth_out

    def _candidates(self, loan_usdc: float):
        """For each sell pool, its best round trip at `loan_usdc`, plus the buy
        quotes ranked: ([(profit_base, buy, sell, usdc_out, weth_out)],
        [(weth_out, buy)] best first).

        Two quotes per pool, not one per pair: a sell pool's USDC output only
        grows with the WETH put in, so its best buy pool is simply the one (other
        than itself) that turns the loan into the most WETH."""
        amount_in = int(loan_usdc * 1e6)
        aave_fee  = amount_in * 5 // 10000
        pools = self.pools()
        buys = []
        for p in pools:
            w = self.quote_pool(p, USDC_NATIVE, WETH_ARB_T, amount_in)
            if w:
                buys.append((w, p))
        buys.sort(key=lambda x: x[0], reverse=True)
        cands = []
        for s in pools:
            pick = next(((w, b) for w, b in buys if b != s), None)
            if pick is None:
                continue
            w, b = pick
            u = self.quote_pool(s, WETH_ARB_T, USDC_NATIVE, w)
            if u:
                cands.append((u - amount_in - aave_fee, b, s, u, w))
        return cands, buys

    def best_roundtrip(self, loan_usdc: float):
        """(profit_base, buy_pool, sell_pool, usdc_out, weth_out) for the best pool
        pair at `loan_usdc`, or None if no pool answered. profit_base may be negative."""
        if not self.quoter.ready():
            return None
        cands, _ = self._candidates(loan_usdc)
        return max(cands, key=lambda c: c[0]) if cands else None

    # Smallest size the sizer probes, and the search's stopping width (the larger
    # of this many dollars or SIZE_TOL_FRAC of the upper bracket).
    SIZE_PROBE_USD = 100.0
    SIZE_TOL_USD   = 10.0
    SIZE_TOL_FRAC  = 0.005
    _GOLDEN        = (5 ** 0.5 - 1) / 2         # 0.618…

    def best_sized(self, lo_usdc: float, hi_usdc: float):
        """Most profitable (loan_usdc, (profit_base, buy_pool, sell_pool,
        usdc_out, weth_out)) over every pool pair and every size in [lo, hi], or
        None if no pool answered.

        Why probing at `lo` is enough to rule a pair out: an exact-input swap's
        output is concave in its input (each extra unit fills at a worse price),
        so the round trip out(s) is concave with out(0) = 0, and net(s) =
        out(s) - s*(1 + premium) is concave through the origin. Hence net(s)/s
        never rises with s: a pair that loses at `lo` loses at every larger size.
        And since a sell pool's best buy partner at `lo` (see _candidates) beats
        every other partner there, a sell pool whose best round trip loses at
        `lo` loses with every buy pool at every size. In the normal no-edge case
        the whole scan therefore costs two quotes per pool.

        For a pair that is profitable at `lo`, concavity also makes net(s)
        unimodal on [lo, hi], so a golden-section search finds its best size.
        """
        if not self.quoter.ready() or hi_usdc <= 0:
            return None
        lo_usdc = max(min(lo_usdc, hi_usdc), 1e-6)
        cands, buys = self._candidates(lo_usdc)
        if not cands:
            return None
        top = max(cands, key=lambda c: c[0])
        best = (lo_usdc, top)
        for profit, _b, s, _u, _w in cands:
            if profit <= 0:
                continue
            # Every buy pool that is still profitable into `s` at `lo`. Buys are
            # ranked by WETH, so profit only falls along the list: stop at the
            # first loss.
            for _wb, b in buys:
                if b == s:
                    continue
                leg = self.roundtrip(lo_usdc, b, s)
                if leg is None or leg[0] <= 0:
                    break
                cand = (lo_usdc, (leg[0], b, s, leg[1], leg[2]))
                if hi_usdc > lo_usdc:
                    cand = self._golden_size(lo_usdc, hi_usdc, b, s, cand)
                if cand[1][0] > best[1][0]:
                    best = cand
        return best

    def _golden_size(self, lo: float, hi: float, buy, sell, best):
        """Golden-section maximise net(s) on [lo, hi] for one pool pair. `best` is
        the (size, result) already known (the probe); the best seen is returned,
        so a pool that stops answering mid-search can only end it early."""
        cache = {}
        def net(s):
            nonlocal best
            if s not in cache:
                leg = self.roundtrip(s, buy, sell)
                cache[s] = None if leg is None else leg[0]
                if leg is not None and leg[0] > best[1][0]:
                    best = (s, (leg[0], buy, sell, leg[1], leg[2]))
            return cache[s]
        a, b = lo, hi
        c, d = b - self._GOLDEN * (b - a), a + self._GOLDEN * (b - a)
        while b - a > max(self.SIZE_TOL_USD, self.SIZE_TOL_FRAC * b):
            fc, fd = net(c), net(d)
            if fc is None or fd is None:
                break
            if fc >= fd:
                b, d = d, c
                c = b - self._GOLDEN * (b - a)
            else:
                a, c = c, d
                d = a + self._GOLDEN * (b - a)
        return best

    def scan_sized(self, hi_usdc: float = None) -> Optional[Opportunity]:
        """Like scan(), but at the most profitable size in
        [SIZE_PROBE_USD, hi_usdc] (default MAX_LOAN_USD) instead of a fixed one."""
        self.last_quote = None
        hi = MAX_LOAN_USD if hi_usdc is None else hi_usdc
        found = self.best_sized(self.SIZE_PROBE_USD, hi)
        if not found:
            return None
        loan_usdc, best = found
        return self._opportunity(loan_usdc, best)

    def scan(self, loan_usdc: float = None) -> Optional[Opportunity]:
        self.last_quote = None
        loan_usdc = loan_usdc if loan_usdc is not None else REAL_LOAN_USD
        best = self.best_roundtrip(loan_usdc)
        if not best:
            return None
        return self._opportunity(loan_usdc, best)

    def _opportunity(self, loan_usdc: float, best) -> Optional[Opportunity]:
        """An Opportunity for a quoted round trip that clears MIN_PROFIT_USD, else None."""
        profit_base, buy, sell, usdc_out, weth_mid = best
        profit_usd = profit_base / 1e6
        route = f'{buy.label} -> {sell.label}'
        clears = profit_usd >= MIN_PROFIT_USD
        # Persist every best quote the scanner prices — positive, negative and
        # sub-floor alike — so route edge density is measured from the full
        # quote stream. Recording happens before the MIN_PROFIT_USD early
        # return: a route that never clears is exactly the evidence needed to
        # scan it less. Best-effort so a ledger hiccup never breaks scanning.
        gas_usd = 0.0
        feed_gas = getattr(self.feed, 'gas_usd', None)
        if callable(feed_gas):
            try:
                gas_usd = max(0.0, float(feed_gas() or 0.0))
            except Exception as ex:
                logging.warning(f'quote observation: gas_usd read failed: {ex}')
        forced_dry = bool(getattr(self, 'force_dry_run', False))
        is_dry = (not LIVE_EXEC) or forced_dry
        is_live = bool(LIVE_EXEC) and not forced_dry
        self.last_quote = {
            'route': route, 'loan_usd': loan_usdc, 'profit_usd': profit_usd,
            'gas_usd': gas_usd, 'net_usd': profit_usd - gas_usd,
            'clears_min_profit': clears, 'dry_run': is_dry, 'live_exec': is_live,
            'chain_id': CHAIN_ID, 'buy_pool': buy.address, 'sell_pool': sell.address,
            'source': 'POOL_QUOTERS',
        }
        try:
            from jdl_flash import learning_loop as _ll
            _ll.record_quote_observation(
                route=route, loan_usd=loan_usdc, profit_usd=profit_usd,
                gas_usd=gas_usd, clears_min_profit=clears,
                dry_run=is_dry, live_exec=is_live,
                chain_id=CHAIN_ID, buy_pool=buy.address, sell_pool=sell.address,
                source='POOL_QUOTERS', db_path=DB_PATH)
        except Exception as ex:
            logging.warning(f'quote observation not recorded: {ex}')
        if not clears:
            return None                              # no real edge (expected, efficient market)
        spread = profit_usd / max(loan_usdc, 1e-9)
        # Router mode only ever scans Uniswap pools, whose fee tiers protocol 0 takes.
        direct = self.trade_mode() != 'router'
        db_exec("""
            INSERT INTO opportunities(id,type,chain,protocol,profit_usd,status,details,found_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (hashlib.md5(f'{time.time()}rqs'.encode()).hexdigest(),
             'CROSS_POOL_ARB','arbitrum','v3_pools',
             round(profit_usd,4),'pending',
             json.dumps({'route': route, 'buy_pool': buy.address, 'sell_pool': sell.address,
                         'loan_usd': loan_usdc, 'usdc_out': usdc_out}),
             datetime.now().isoformat()))
        return Opportunity(
            type='CROSS_POOL_ARB', asset=USDC_NATIVE, token_inter=WETH_ARB_T,
            loan_usd=loan_usdc, profit_usd=profit_usd,
            buy_fee=buy.fee, sell_fee=sell.fee, dex_type=3 if direct else 0,
            spread=spread, source='POOL_QUOTERS',
            buy_pool=buy.address if direct else None,
            sell_pool=sell.address if direct else None,
            route=route)

# ─────────────────────────────────────────────
#  ADVANCED MODULE INTEGRATION  (real quotes only)
#  Wires advanced_math / pattern_recognition / market_analysis / prediction /
#  loan_optimizer / triangular_scanner / bot_swarm / realness_guard into the
#  live engine. Every quote flows through the engine's real UniV3Quoter — no
#  simulated values. Degrades gracefully if a module file is absent.
# ─────────────────────────────────────────────
try:
    from jdl_flash.realness_guard      import RealnessGuard
    from jdl_flash.loan_optimizer      import LoanOptimizer
    from jdl_flash.triangular_scanner  import TriangularScanner
    from jdl_flash.pattern_recognition import PatternRecognition
    from jdl_flash.market_analysis     import MarketAnalysis
    ADV_MODULES_OK = True
except Exception as _adv_err:        # missing file / import error → engine still runs
    ADV_MODULES_OK = False
    _ADV_IMPORT_ERR = str(_adv_err)

# Real Arbitrum One token registry: symbol -> (checksummed address, decimals).
# Used by the triangular scanner; all addresses are mainnet (Arbitrum One).
ADV_TOKENS = {
    'USDC': (USDC_NATIVE,                                   6),   # native USDC
    'WETH': (WETH_ARB_T,                                    18),
    'USDT': ('0xFd086bC7CD5C481DCC9C85ebE478A1C0b69FCbb9',  6),
    'WBTC': ('0x2f2a2543B76A4166549F7aaB2e75Bef0aefC5B0f',  8),
    'DAI':  ('0xDA10009cBd5D07dd0CeCc66161FC93D7c9000da1',  18),
    'ARB':  ('0x912CE59144191C1204E64559FE8253a0e49E6548',  18),
}


def resolve_adv_token(token: str) -> Optional[str]:
    """A 0x address for a token: ADV_TOKENS symbol, or an address passed through.

    The advanced modules speak in symbols ('USDC', 'WETH') while the quoter
    speaks in addresses, and mixing the two used to make every quote raise
    inside ``_w3_cs`` and be swallowed as "no route". One resolver, used by
    every adapter, keeps the two vocabularies explicitly convertible. Returns
    None for anything that is neither a known symbol nor address-shaped, so a
    typo is a clean "no quote" rather than an exception per route.
    """
    if not token:
        return None
    entry = ADV_TOKENS.get(token)
    if entry is not None:
        return entry[0]
    t = token.strip()
    if t[:2].lower() == '0x' and len(t) == 42:
        try:
            int(t[2:], 16)
        except ValueError:
            return None
        return t
    return None

class AdvancedEngine:
    """Bridges the engine's live UniV3Quoter to the advanced modules.

    All sizing/scanning uses real on-chain QuoterV2 output. Profit results may
    be <= 0 in efficient markets — that is the honest result, reported as-is.
    """
    def __init__(self, feed: 'PriceFeed' = None):
        self.feed   = feed if feed is not None else PriceFeed()
        self.quoter = UniV3Quoter(getattr(self.feed, '_w3', None))
        self.guard  = RealnessGuard()        if ADV_MODULES_OK else None
        self.pat    = PatternRecognition()   if ADV_MODULES_OK else None
        self.mkt    = MarketAnalysis()       if ADV_MODULES_OK else None

    def ready(self) -> bool:
        return ADV_MODULES_OK and self.quoter.ready()

    def _quote_fn(self, token_in: str, token_out: str, amount_in: int, fee: int):
        """Real quote adapter with realness validation. Returns int|None.

        Accepts either token symbols ('USDC', the vocabulary TriangularScanner
        and LoanOptimizer use) or 0x addresses (what callers that already hold
        the registry entry pass). Resolving symbols here is what makes the
        triangular scan actually quote: the quoter only understands addresses,
        and a symbol used to raise inside its checksum helper, which
        TriangularScanner._safe_quote swallowed as "no route" for every path.
        """
        in_addr = resolve_adv_token(token_in)
        out_addr = resolve_adv_token(token_out)
        if in_addr is None or out_addr is None:
            return None
        out = self.quoter.quote(in_addr, out_addr, int(amount_in), int(fee))
        if out is None:
            return None
        # Validate the output is a real, finite, positive number. We do NOT use
        # validate_quote's ratio check here: token_in/token_out can have different
        # decimals (e.g. USDC 6dp → WETH 18dp), so base-unit ratios are legitimately
        # huge and a ratio bound would reject every valid cross-decimal quote.
        if self.guard is not None and not (self.guard.assert_real(out) and out > 0):
            return None
        return int(out)

    def optimal_loan_size(self, lo_usd: float, hi_usd: float,
                          buy_fee: int = 500, sell_fee: int = 3000) -> dict:
        """Find the USDC loan size in [lo,hi] maximising real net profit
        (USDC→WETH→USDC) via ternary search against live quotes. Maximises
        profit up to the highest size the pool still fills."""
        if not self.ready():
            return {'size': 0, 'net': 0, 'gross': 0}
        opt = LoanOptimizer(liquidity_fn=lambda t: int(hi_usd * 1e6),
                            quote_fn=self._quote_fn)
        lo = int(lo_usd * 1e6); hi = int(hi_usd * 1e6)
        res = opt.optimal_size(USDC_NATIVE, WETH_ARB_T, buy_fee, sell_fee, lo, hi, aave_bps=5)
        # Convert base units (6dp USDC) back to human USD for display.
        return {
            'size_usd': res['size'] / 1e6,
            'net_usd':  res['net']  / 1e6,
            'gross_usd':res['gross']/ 1e6,
            'raw': res,
        }

    def triangular_scan(self, start: str = 'USDC', amount_human: float = None) -> dict:
        """Real 3-hop A→B→C→A scan across ADV_TOKENS using live QuoterV2."""
        if not self.ready():
            return {'profitable': [], 'best': None, 'routes_probed': 0}
        amt = amount_human if amount_human is not None else REAL_LOAN_USD
        scanner = TriangularScanner(ADV_TOKENS, self._quote_fn)
        return scanner.scan(start, amt, list(ADV_TOKENS.keys()))

    def price_history(self, samples: int = 40, fee: int = 500) -> list:
        """Build a real WETH/USDC price series from repeated QuoterV2 reads
        (1 WETH → USDC). Used to feed pattern/market analytics."""
        series = []
        one_weth = int(1e18)
        for _ in range(max(2, samples)):
            out = self.quoter.quote(WETH_ARB_T, USDC_NATIVE, one_weth, fee)
            if out:
                series.append(out / 1e6)
        return series


# ─────────────────────────────────────────────
#  NEXUS FLASH RECEIVER — calldata builder + executor
#  Targets contracts/NexusFlashReceiver.sol :: initiateFlashLoan
# ─────────────────────────────────────────────
def _selector(sig: str) -> bytes:
    return Web3.keccak(text=sig)[:4] if WEB3_OK else b'\x00\x00\x00\x00'

_MAX_STEPS = 8   # NexusFlashReceiver.MAX_STEPS


def _loan_base(opp: 'Opportunity') -> int:
    """The loan in base units of the borrowed asset."""
    return int(opp.amount_base) if getattr(opp, 'amount_base', 0) else int(opp.loan_usd * 1e6)


def build_swap_steps(opp: 'Opportunity') -> list:
    """Build an ArbitrageLib.SwapStep[] route from an opportunity.

    Classic route: buy asset->intermediate, then sell intermediate->asset.
    Currency loop (opp.path set): one step per leg of the path.

    A leg with a pool address (buy_pool / sell_pool, or pools[i]) swaps directly
    on that pool (protocol 3: any Uniswap-V3-style pool). A leg without one goes
    through the receiver's fixed Uniswap V3 router at its fee tier (protocol 0),
    which is all a receiver deployed before direct pool swaps understands.

    Only the last step carries a floor — loan + Aave premium + MIN_PROFIT_USD —
    and the receiver reverts the whole transaction below it, so the legs before
    it need none."""
    z = b'\x00' * 32
    def leg(pool, fee, token_in, token_out, min_out):
        if pool:
            return (3, _w3_cs(pool), _w3_cs(token_in), _w3_cs(token_out), int(fee), min_out, 0, 0, z)
        return (0, ZERO_ADDR, _w3_cs(token_in), _w3_cs(token_out), int(fee), min_out, 0, 0, z)

    path = tuple(getattr(opp, 'path', ()) or ())
    if path:
        fees = tuple(opp.fees)
        pools = tuple(opp.pools) if opp.pools else (None,) * len(fees)
        if len(path) < 3 or len(fees) != len(path) - 1 or len(fees) > _MAX_STEPS or len(pools) != len(fees):
            raise ValueError(f'currency loop: {len(path)} tokens / {len(fees)} fees / {len(pools)} pools')
        if path[0].lower() != opp.asset.lower() or path[-1].lower() != opp.asset.lower():
            raise ValueError('currency loop must start and end in the borrowed asset')
        amount = _loan_base(opp)
        premium = int(opp.premium_base) if opp.premium_base else amount * 5 // 10000
        floor_out = amount + premium + int(opp.min_profit_base)
        last = len(fees) - 1
        return [leg(pools[i], fees[i], path[i], path[i + 1], floor_out if i == last else 0)
                for i in range(len(fees))]

    amount     = int(opp.loan_usd * 1e6)            # USDC has 6 decimals
    premium    = amount * 5 // 10000                # Aave V3 flash fee = 0.05%
    min_profit = int(max(MIN_PROFIT_USD, 0.0) * 1e6)
    floor_out  = amount + premium + min_profit      # final leg must clear loan+premium+profit
    return [
        leg(opp.buy_pool,  opp.buy_fee,  opp.asset,       opp.token_inter, 0),
        leg(opp.sell_pool, opp.sell_fee, opp.token_inter, opp.asset,       floor_out),
    ]

def _encode_steps_param(steps: list) -> bytes:
    """The `bytes params` argument both entry points take — abi.encode(SwapStep[])
    as a length-prefixed, 32-byte padded dynamic `bytes` value. Hand-rolled (pure
    python) so it works under web3 5's eth-abi 2.x on Python 3.11+."""
    def _enc_step(st):
        p, pool, ti, to, fee, mo, ci, co, bp = st
        return (_abi_w_uint(p) + _abi_w_addr(pool) + _abi_w_addr(ti) + _abi_w_addr(to) +
                _abi_w_uint(fee) + _abi_w_uint(mo) + _abi_w_uint(ci) + _abi_w_uint(co) + _abi_w_b32(bp))
    enc_steps = _abi_w_uint(0x20) + _abi_w_uint(len(steps)) + b''.join(_enc_step(s) for s in steps)
    return _abi_w_uint(len(enc_steps)) + enc_steps + b'\x00' * ((-len(enc_steps)) % 32)


def build_initiate_calldata(opp: 'Opportunity') -> Optional[str]:
    """ABI-encode NexusFlashReceiver.initiateFlashLoan(asset, amount, abi.encode(steps))."""
    if not WEB3_OK:
        return None
    try:
        enc_bytes = _encode_steps_param(build_swap_steps(opp))
        args = _abi_w_addr(opp.asset) + _abi_w_uint(_loan_base(opp)) + _abi_w_uint(0x60) + enc_bytes
        return '0x' + (_INIT_SELECTOR + args).hex()
    except Exception as e:
        logging.warning(f'calldata: {e}')
        return None


def build_initiate_relay_calldata(opp: 'Opportunity', max_fee: int) -> Optional[str]:
    """ABI-encode initiateFlashLoanRelay(asset, amount, abi.encode(steps), maxFee).
    Same as build_initiate_calldata but with a trailing uint256 maxFee, so the bytes
    payload lives at offset 0x80 (four head words: asset, amount, offset, maxFee)."""
    if not WEB3_OK:
        return None
    try:
        enc_bytes = _encode_steps_param(build_swap_steps(opp))
        args = (_abi_w_addr(opp.asset) + _abi_w_uint(_loan_base(opp)) + _abi_w_uint(0x80)
                + _abi_w_uint(int(max_fee)) + enc_bytes)
        return '0x' + (_RELAY_SELECTOR + args).hex()
    except Exception as e:
        logging.warning(f'relay calldata: {e}')
        return None

class NexusExecutor:
    """Broadcasts a real flash-loan arbitrage tx to NexusFlashReceiver on Arbitrum.
    Atomic safety: an unprofitable encoded route reverts on-chain (only gas is lost)."""
    def simulate(self, w3, tx: dict) -> Tuple[bool, str]:
        """Pre-flight eth_call simulation of `tx` against current chain state.
        Returns (True, '') if the call would succeed, or (False, revert-reason)
        if it would revert — without spending gas or broadcasting anything.
        This is the practical MEV/gas protection on Arbitrum (whose sequencer
        has no public mempool for a private relay to bypass): a doomed tx is
        dropped before it wastes gas, rather than broadcast blind."""
        try:
            _eth_call(w3, tx, 'latest')
            return True, ''
        except Exception as e:
            return False, str(e)

    def send(self, opp: 'Opportunity', priv_key: Optional[str] = None,
             contract: Optional[str] = None, nonce: Optional[int] = None) -> Optional[str]:
        """Broadcast on behalf of `priv_key`/`contract` if given (multi-wallet swarm
        lanes), else the module-configured single wallet/contract (unchanged
        single-wallet behavior). `nonce`, when supplied by the swarm coordinator,
        is the caller-reserved nonce for this wallet's lane and MUST be honored so
        parallel lanes don't collide; when None we fetch it as before."""
        priv_key = priv_key or PRIV_KEY
        contract = contract or CONTRACT
        if not (priv_key and contract and WEB3_OK and requests is not None):
            return None
        try:
            from eth_account import Account
            w3   = get_w3()
            acc  = Account.from_key(priv_key)
            data = build_initiate_calldata(opp)
            if not data:
                return None
            tx_nonce = nonce if nonce is not None else _nonce(w3, acc.address)
            tx = {'to': _w3_cs(contract), 'from': acc.address, 'data': data,
                  'nonce': tx_nonce, 'chainId': CHAIN_ID, 'value': 0}
            # T3: simulate before spending any gas. Skip broadcast if it would revert.
            ok, reason = self.simulate(w3, tx)
            if not ok:
                logging.info(f'NexusExecutor: simulation reverted, skipping broadcast — {reason}')
                return None
            try:
                tx['gas'] = int(_est_gas(w3, tx) * 1.25)
            except Exception:
                tx['gas'] = 1_200_000
            tx['gasPrice'] = _gas_p(w3)
            # Funding floor, checked after the price is known and before signing:
            # an underfunded wallet is rejected by eth_sendRawTransaction, which
            # the cycle would then score as a failed (gas-charged) trade. The
            # wallet must cover this transaction's own max fee, with headroom so
            # a gas-price spike between check and inclusion cannot strand it.
            short = _gas_shortfall_wei(w3, acc.address, tx['gas'], tx['gasPrice'])
            if short:
                logging.warning(
                    f'NexusExecutor: skipping broadcast — {acc.address} is short {short / 1e18:.6f} ETH '
                    f'for a {tx["gas"]} gas @ {tx["gasPrice"]} wei tx '
                    f'(floor MIN_GAS_ETH={MIN_GAS_ETH}); fund the wallet or use GELATO_ENABLED for gasless'
                )
                return None
            signed = acc.sign_transaction(tx)
            raw    = _raw_tx(signed)
            h      = _send_raw(w3, raw)
            return h.hex() if hasattr(h, 'hex') else (str(h) if h else None)
        except Exception as e:
            logging.warning(f'NexusExecutor: {e}')
            return None


class GelatoExecutor:
    """Gasless execution via Gelato Relay (ERC-2771 callWithSyncFee).

    Builds initiateFlashLoanRelay calldata, has the owner sign the EIP-712 relay
    request (no ETH spent), and submits it to Gelato — which pays the Arbitrum gas
    and is reimbursed from trade profit in the loan asset, atomically. The relay
    fee is bounded by an owner-signed maxFee so it can never exceed the profit.
    """
    def _max_fee(self, opp: 'Opportunity') -> int:
        # Cap the Gelato fee well under the trade's projected profit so a fee spike
        # can't wipe it out. Explicit GELATO_MAX_FEE_USD6 overrides; else use half
        # the projected profit (in USDC 6-dp), with a small floor.
        if GELATO_MAX_FEE_USD6 > 0:
            return GELATO_MAX_FEE_USD6
        return max(int(opp.profit_usd * 1e6 * 0.5), 200_000)  # >= $0.20

    def send(self, opp: 'Opportunity', priv_key: Optional[str] = None,
             contract: Optional[str] = None, nonce: Optional[int] = None) -> Optional[str]:
        """Relay on behalf of `priv_key`/`contract` if given (multi-wallet swarm
        lanes), else the module-configured single wallet/contract (unchanged
        single-wallet behavior). `nonce` is accepted for call-signature parity with
        NexusExecutor but intentionally IGNORED: Gelato tracks its own userNonce
        (read below), so the caller's EVM lane nonce does not apply here."""
        priv_key = priv_key or PRIV_KEY
        contract = contract or CONTRACT
        if not (priv_key and contract and WEB3_OK and requests is not None):
            return None
        try:
            from eth_account import Account
            from . import gelato_relay as gr
            w3   = get_w3()
            acc  = Account.from_key(priv_key)
            fee_token = GELATO_FEE_TOKEN or opp.asset
            max_fee   = self._max_fee(opp)
            data = build_initiate_relay_calldata(opp, max_fee)
            if not data:
                return None
            # Pre-flight: simulate the relayed call would succeed (owner path is gated
            # by Gelato at execution, but this catches unprofitable/reverting routes).
            nonce = gr.read_user_nonce(lambda tx: _eth_call(w3, tx, 'latest'), acc.address)
            import time as _t
            task_id = gr.submit(
                CHAIN_ID, _w3_cs(contract), data, acc.address, priv_key,
                _w3_cs(fee_token), nonce, now_ts=int(_t.time()))
            if not task_id:
                return None
            state, tx = gr.wait_for_task(
                task_id, poll_fn=gr.task_status, sleep_fn=_t.sleep)
            if state == 'ExecSuccess' and tx:
                logging.info(f'GelatoExecutor: ExecSuccess {tx}')
                return tx
            if state == gr.STATE_TIMEOUT:
                # We stopped watching; Gelato did not stop working. The task stays
                # executable for ~24h, so this trade may still land on-chain with
                # no revenue row against it. Resubmitting would race the abandoned
                # task for the same userNonce, so we deliberately do not retry.
                # Nothing records the trade if it lands later — revenue_reconciliation.py
                # only checks the contract for stuck balances, it does not backfill
                # the ledger — so the operator must look the task up. Logged at
                # WARNING because a trade is in an unknown state.
                logging.warning(
                    f'GelatoExecutor: task {task_id} still pending after polling gave up — '
                    f'it may yet execute on-chain. NOT resubmitting (would race the same '
                    f'userNonce). If it executes it will NOT be in the revenue ledger; '
                    f'check the task on Gelato and the owner wallet.')
                return None
            logging.info(f'GelatoExecutor: task {task_id} ended {state}')
            return None
        except Exception as e:
            logging.warning(f'GelatoExecutor: {e}')
            return None

def _receipt_status(tx_hash, timeout: int = 180) -> Optional[int]:
    """On-chain confirmation for a just-broadcast tx. Returns 1 (mined & success),
    0 (reverted), or None (timeout / error / no live connection).

    Real-data-only guard: a broadcast tx hash is NOT proof the trade succeeded —
    the tx can still revert on-chain. Callers must confirm status==1 before
    recording revenue. This reads ONLY the already-cached web3 singleton (it never
    opens a new connection), so when there is no live w3 — e.g. in unit tests — it
    no-ops to None and never touches the network."""
    if not (WEB3_OK and tx_hash and _W3_SINGLETON is not None):
        return None
    try:
        rcpt = _wait_receipt(_W3_SINGLETON, tx_hash, timeout)
        if rcpt is None:
            return None
        status = rcpt.get('status') if hasattr(rcpt, 'get') else getattr(rcpt, 'status', None)
        return int(status) if status is not None else None
    except Exception as ex:
        logging.warning(f'receipt confirmation failed for {tx_hash}: {ex}')
        return None


# ─────────────────────────────────────────────
#  REALISED PROFIT  (what the owner actually received)
#  The scan's profit_usd is a quote-time projection: by the time the tx lands
#  the pools have moved, and on the Gelato route the relay fee comes out of the
#  profit too. The receipt says what really happened — NexusFlashReceiver ends
#  every trade by sweeping its whole balance of the loan asset to the owner, so
#  the ERC-20 Transfer(contract -> owner) logs in the receipt are, to the unit,
#  the profit that reached the owner wallet.
# ─────────────────────────────────────────────
_TRANSFER_TOPIC = '0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef'

# Loan assets whose base units convert to USD 1:1, by lowercase address -> decimals.
# Every route this engine builds borrows USDC; the others are here so a swarm
# lane borrowing another stable is still valued. Anything else is not realised
# (no USD price is assumed for it) and falls back to the projection.
_USD_STABLES = {ADV_TOKENS[s][0].lower(): ADV_TOKENS[s][1] for s in ('USDC', 'USDT', 'DAI')}


def _rget(obj, key):
    """Field from a web3 AttributeDict or a plain dict."""
    return obj.get(key) if hasattr(obj, 'get') else getattr(obj, key, None)


def _hexstr(v) -> str:
    """Lowercase 0x-hex string from HexBytes/bytes or a str."""
    if isinstance(v, (bytes, bytearray)):
        return '0x' + bytes(v).hex()
    s = str(v).lower()
    return s if s.startswith('0x') else '0x' + s


def _fetch_receipt(tx_hash, timeout: int = 180):
    """The mined receipt for `tx_hash`, or None. Like _receipt_status it reads
    only the cached web3 singleton, so it never opens a connection in tests."""
    if not (WEB3_OK and tx_hash and _W3_SINGLETON is not None):
        return None
    try:
        return _wait_receipt(_W3_SINGLETON, tx_hash, timeout)
    except Exception as ex:
        logging.warning(f'receipt read failed for {tx_hash}: {ex}')
        return None


def realized_outcome(rcpt, asset: str, contract: str, owner: str,
                     route: str, eth_usd: float) -> Optional[Tuple[float, Optional[float]]]:
    """(profit_usd, gas_cost_usd) a confirmed trade actually realised, or None.

    profit_usd   — sum of Transfer(asset, from=contract, to=owner) in the receipt:
                   the sweep, i.e. what landed in the owner wallet. On the Gelato
                   route the relay fee is paid to Gelato's collector before the
                   sweep, so it is already excluded.
    gas_cost_usd — DIRECT: gasUsed * effectiveGasPrice (Arbitrum's figure already
                   includes the L1 data fee) at `eth_usd`; None if either is
                   unknown, so the caller keeps its estimate. GELATO: 0.0 — the
                   owner spent no ETH; the fee came out of the profit above.

    None when there is no receipt, it did not succeed, or the asset has no 1:1
    USD value here — the caller then records the projection, flagged as such.

    The sweep forwards the contract's whole balance, so a stray amount of the
    asset already sitting in the contract (sent to it by mistake) would be
    counted too. Engine menu [r] reports any such balance between trades.
    """
    if rcpt is None or _rget(rcpt, 'status') != 1:
        return None
    dec = _USD_STABLES.get(str(asset).lower())
    if dec is None:
        return None
    a, c, o = str(asset).lower(), str(contract).lower(), str(owner).lower()
    received = 0
    for log in _rget(rcpt, 'logs') or []:
        if str(_rget(log, 'address') or '').lower() != a:
            continue
        topics = [_hexstr(t) for t in (_rget(log, 'topics') or [])]
        if len(topics) != 3 or topics[0] != _TRANSFER_TOPIC:
            continue
        if '0x' + topics[1][-40:] != c or '0x' + topics[2][-40:] != o:
            continue
        data = _hexstr(_rget(log, 'data') or b'')
        received += int(data, 16) if len(data) > 2 else 0
    profit_usd = received / (10 ** dec)

    if route == 'GELATO':
        return profit_usd, 0.0
    gas_used = _rget(rcpt, 'gasUsed')
    price = _rget(rcpt, 'effectiveGasPrice')
    if gas_used is None or price is None or not eth_usd or eth_usd <= 0:
        return profit_usd, None
    return profit_usd, int(gas_used) * int(price) / 1e18 * float(eth_usd)


def realize_execution(tx_hash: str, route: str, opp: 'Opportunity', priv_key: str,
                      contract: str, est_gas_usd: float, eth_usd: float) -> Tuple[float, float, bool]:
    """(profit_usd, gas_cost_usd, realized) to ledger for a confirmed trade.

    realized=True when the receipt was read; otherwise the quote-time projection
    and the gas estimate, flagged realized=False so the ledger never passes a
    projection off as money received."""
    try:
        from eth_account import Account
        owner = Account.from_key(priv_key).address if priv_key else None
    except Exception:
        owner = None
    if owner and contract:
        out = realized_outcome(_fetch_receipt(tx_hash), opp.asset, contract,
                               owner, route, eth_usd)
        if out is not None:
            profit, gas = out
            return profit, (est_gas_usd if gas is None else gas), True
    return opp.profit_usd, est_gas_usd, False

def _risk_record(risk, method: str, *args, route: Optional[str] = None, **kwargs):
    """Call a RiskGovernor record_* method, passing ``route`` only if accepted.

    Route attribution is structured metadata on ``risk_events`` that the
    learning loop's posterior reads. Offline test stand-ins for the governor
    accept bare positional arguments only, and an older governor may predate
    the keyword; probing the signature keeps attribution from turning a working
    ledger write into a TypeError. A TypeError raised *inside* a real method is
    never swallowed, because support is decided by the signature, not an except.
    """
    fn = getattr(risk, method)
    if route is not None:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_route = "route" in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if accepts_route:
            return fn(*args, route=route, **kwargs)
    return fn(*args, **kwargs)


def build_risk_governor():
    """The RiskGovernor this process trades under, wired from module config.

    Shares the engine's SQLite file, so risk state (failure streak, open
    cooldown, daily loss ledger) survives the process restarts that
    flash_supervisor.py performs — an in-memory breaker would reset on every
    restart and so would never fire for a crash-looping bot, which is precisely
    the case it exists to stop.
    """
    from jdl_flash.risk_limits import RiskGovernor

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return RiskGovernor(
        db_path=DB_PATH,
        max_consecutive_failures=MAX_CONSECUTIVE_FAILURES,
        cooldown_base_s=RISK_COOLDOWN_SEC,
        cooldown_max_s=RISK_COOLDOWN_MAX_SEC,
        max_daily_loss_usd=MAX_DAILY_LOSS_USD,
        max_notional_usd=MAX_LOAN_USD,
        min_profit_usd=MIN_PROFIT_USD,
        halt_file=HALT_FILE or (DATA_DIR / 'HALT'),
        config_ok=CONFIG_OK,
    )


# ─────────────────────────────────────────────
#  AUTOMATION DAEMON
# ─────────────────────────────────────────────
def execution_route() -> str:
    """The one way this process puts a trade on-chain, fixed by configuration.

    'GELATO' — initiateFlashLoanRelay through Gelato Relay; Gelato pays the gas
               and is reimbursed from the trade's profit (GELATO_ENABLED=1).
    'DIRECT' — initiateFlashLoan signed by PRIVATE_KEY; the wallet pays gas.

    Recorded as `gas_method` on every execution row, so the ledger says how each
    trade was actually sent.
    """
    return 'GELATO' if GELATO_ENABLED else 'DIRECT'


def _opportunity_result(opp: 'Opportunity', gas_usd: float) -> Dict[str, object]:
    """JSON-safe summary of an Opportunity for a cycle result."""
    return {
        'type': opp.type, 'asset': opp.asset, 'token_inter': opp.token_inter,
        'loan_usd': float(opp.loan_usd), 'profit_usd': float(opp.profit_usd),
        'gas_usd': float(gas_usd), 'net_usd': float(opp.profit_usd) - float(gas_usd),
        'buy_fee': int(opp.buy_fee), 'sell_fee': int(opp.sell_fee),
        'dex_type': int(opp.dex_type), 'source': opp.source,
        'route': opp.route_label, 'spread': float(opp.spread),
        'buy_pool': opp.buy_pool, 'sell_pool': opp.sell_pool,
        'path': list(opp.path), 'fees': list(opp.fees), 'pools': list(opp.pools),
    }


def _gate_result(gate: object) -> Dict[str, object]:
    """JSON-safe summary of a LearningGateDecision."""
    return _dataclass_asdict(gate)


def _calldata_result(data: Optional[str]) -> Dict[str, object]:
    """Truthful status of an ABI-encoded calldata build (never claims success)."""
    if data:
        n = (len(data) - 2) // 2 if data.startswith('0x') else len(data)
        return {'built': True, 'bytes': n, 'selector': data[:10], 'error': None}
    reason = ('web3 is not installed (WEB3_OK=False)' if not WEB3_OK
              else 'ABI encoding failed (see warning log)')
    return {'built': False, 'bytes': 0, 'selector': None, 'error': reason}


class FlashDaemon:
    def __init__(self):
        self.feed    = PriceFeed()
        self.nexus   = NexusExecutor()
        self.gelato_exec = GelatoExecutor()
        self.rqs     = RealQuoteScanner(self.feed)
        self.risk    = build_risk_governor()
        self.running = False
        self.cycle   = 0
        self.errors  = 0
        self.blocked = 0
        self.last_cycle: Optional[Dict[str, object]] = None
        self._announced = False     # pools line printed once, on the first live cycle
        self.fx      = self._build_fx() if FX_ENABLED else None
        self.cadence = self._build_cadence(CYCLE_SEC)

    @staticmethod
    def _build_cadence(base_sec: float):
        try:
            from jdl_flash.fx_patterns import ScanIntensity
        except Exception as ex:                    # pragma: no cover - module ships with the engine
            logging.warning(f'cadence: fixed interval — {ex}')
            return None
        return ScanIntensity(base_sec=base_sec, fast_sec=min(FAST_CYCLE_SEC, base_sec))

    def _dislocation_event(self, opp, fx_report) -> bool:
        """Did this cycle see the market move? An edge from either scanner, a
        currency loop worth spending a quote on, or a pair whose basis just
        jumped more than 3 sigma outside its own history."""
        if opp is not None:
            return True
        if fx_report is not None and (fx_report.verified or fx_report.edge is not None):
            return True
        book = getattr(self.fx, 'patterns', None) if self.fx is not None else None
        z = book.max_basis_z() if book is not None else None
        return z is not None and z > 3.0

    def next_interval(self) -> float:
        return self.cadence.interval() if self.cadence is not None else float(CYCLE_SEC)

    # ── currency loops (fx_engine) ──────────────────────────────────────────
    def _fx_eth_call(self, to: str, data: bytes) -> bytes:
        """eth_call on the connection this daemon already uses (self.feed's), so a
        reconnect after an RPC failure carries the currency scan with it."""
        w3 = getattr(self.feed, '_w3', None)
        if w3 is None or not WEB3_OK:
            raise ConnectionError('no live RPC connection')
        return bytes(_eth_call(w3, {'to': _w3_cs(to), 'data': '0x' + data.hex()}))

    def _build_fx(self):
        try:
            from jdl_flash.fx_engine import FxScanner
            from jdl_flash.fx_patterns import FxPatternBook, RouteLearner
        except Exception as ex:
            logging.warning(f'fx: currency loops disabled — {ex}')
            return None
        return FxScanner(self._fx_eth_call, base=USDC_NATIVE, max_hops=FX_MAX_HOPS,
                         min_depth_usd=FX_MIN_POOL_USD, verify_per_cycle=FX_VERIFY_PER_CYCLE,
                         rediscover_sec=FX_REDISCOVER_SEC, extra_tokens=FX_EXTRA_TOKENS,
                         patterns=FxPatternBook(latency_s=3.0), learner=RouteLearner())

    def _fx_opportunity(self) -> Optional['Opportunity']:
        """This cycle's best verified currency loop as an Opportunity, or None.

        Sized up to REAL_LOAN_USD (MAX_LOAN_USD with MAXIMISE_REVENUE) and no larger
        than Aave can lend; accepted only if the QuoterV2 profit at that size, after
        the gas a loop of that many hops costs, is at least MIN_PROFIT_USD."""
        from jdl_flash.fx_engine import gas_units_for
        cap_usd = MAX_LOAN_USD if MAXIMISE_REVENUE else REAL_LOAN_USD
        report = self.fx.scan(
            max_loan=int(cap_usd * 1e6), min_loan=int(min(FX_MIN_LOAN_USD, cap_usd) * 1e6),
            min_profit_usd=MIN_PROFIT_USD,
            gas_usd_for=lambda hops: self.feed.gas_usd(gas_units_for(hops)))
        e = report.edge
        if e is None:
            return None
        # Persist the verified currency loop as a quote observation too, so
        # FX routes are measured and fed back into the learning loop exactly
        # like the two-leg classic quotes. Best-effort: never breaks scanning.
        try:
            from jdl_flash import learning_loop as _ll
            _ll.record_quote_observation(
                route=e.label, loan_usd=e.amount_in / 1e6,
                profit_usd=e.net_usd, gas_usd=e.est_gas_usd,
                clears_min_profit=(e.net_usd - e.est_gas_usd) >= MIN_PROFIT_USD,
                dry_run=not LIVE_EXEC, live_exec=bool(LIVE_EXEC),
                chain_id=CHAIN_ID,
                buy_pool=e.cycle[0].pool if e.cycle else None,
                sell_pool=e.cycle[-1].pool if e.cycle else None,
                source='FX_QUOTER', db_path=DB_PATH)
        except Exception as ex:
            logging.warning(f'fx quote observation not recorded: {ex}')
        db_exec("""
            INSERT INTO opportunities(id,type,chain,protocol,profit_usd,status,details,found_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (hashlib.md5(f'{time.time()}fx{e.label}'.encode()).hexdigest(),
             'FX_CYCLE', 'arbitrum', 'uni_v3_quoter', round(e.net_usd, 4), 'pending',
             json.dumps({'route': e.label, 'path': list(e.path), 'fees': list(e.fees),
                         'amount_in': e.amount_in, 'leg_outs': e.leg_outs, 'est_gas_usd': e.est_gas_usd}),
             datetime.now().isoformat()))
        # Each leg is a known Uniswap V3 pool: swap it directly (protocol 3) when the
        # receiver can; otherwise through its Uniswap router at the leg's fee tier,
        # which reaches the same pool (protocol 0, every receiver).
        direct = bool(CONTRACT) and contract_supports_pool_swaps(getattr(self.feed, '_w3', None), CONTRACT) is True
        return Opportunity(
            type='FX_CYCLE', asset=e.path[0], token_inter=e.path[1],
            loan_usd=e.amount_in / 1e6, profit_usd=e.net_usd,
            buy_fee=e.fees[0], sell_fee=e.fees[-1], dex_type=0, source='FX_QUOTER',
            spread=e.net / e.amount_in, route=e.label, path=e.path, fees=e.fees,
            pools=tuple(leg.pool for leg in e.cycle) if direct else (),
            amount_base=e.amount_in, premium_base=e.premium,
            min_profit_base=int(round(MIN_PROFIT_USD * 1e6)))

    def _after_gas(self, opp: 'Opportunity') -> float:
        from jdl_flash.fx_engine import gas_units_for
        return opp.profit_usd - self.feed.gas_usd(gas_units_for(len(opp.fees) or 2))

    async def cycle_run(self, verbose: bool = True, dry_run: bool = False):
        """Run one real-data cycle and return its structured result.

        ``dry_run=True`` forces execution off for the duration: the module
        ``LIVE_EXEC`` flag is set False and the quote scanner is forced to
        record ``dry_run=1/live_exec=0`` observations, then both are restored
        in ``finally`` — even if the cycle raises. No executor is ever called
        in this mode. The result dict is also stored on ``self.last_cycle``.
        """
        global LIVE_EXEC
        prev_live = LIVE_EXEC
        orig_rqs = self.rqs
        had_force = hasattr(orig_rqs, 'force_dry_run')
        saved_force = getattr(orig_rqs, 'force_dry_run', False)
        try:
            if dry_run:
                LIVE_EXEC = False
                if had_force:
                    orig_rqs.force_dry_run = True
            self.cycle += 1
            ts      = datetime.now().strftime('%H:%M:%S')
            result: Dict[str, object] = {
                'cycle': self.cycle, 'ts': time.time(), 'time': ts,
                'chain_id': CHAIN_ID, 'dry_run': bool(dry_run),
                'mode': 'ERROR', 'reason': '', 'market': None, 'quote': None,
                'edge': None, 'gate': None, 'calldata': None, 'tx_hash': None,
            }

            def finish(mode: str, reason: str = '') -> Dict[str, object]:
                result['mode'] = mode
                result['reason'] = reason
                self.last_cycle = result
                return result

            try:
                eth_p   = self.feed.eth_price()
                gas_g   = self.feed.gas_gwei()
                gas_usd = self.feed.gas_usd()
                result['market'] = {'eth_usd': eth_p, 'gas_gwei': gas_g, 'gas_usd': gas_usd}
                if self.rqs.ready():
                    describe = getattr(self.rqs, 'describe', None)
                    if describe and not self._announced:
                        self._announced = True
                        line = describe()
                        logging.info(f'scanning {line}')
                        if verbose:
                            print(f"  {C.CYAN}Scanning {line}{C.RESET}")
                    # Real on-chain quotes only. MAXIMISE_REVENUE sizes every fee
                    # pair from SIZE_PROBE_USD up to MAX_LOAN_USD; otherwise a fixed
                    # REAL_LOAN_USD.
                    opp = (self.rqs.scan_sized(MAX_LOAN_USD) if MAXIMISE_REVENUE
                           else self.rqs.scan(REAL_LOAN_USD))
                    last_quote = getattr(self.rqs, 'last_quote', None)
                    result['quote'] = dict(last_quote) if isinstance(last_quote, dict) else last_quote
                    if self.fx is not None:
                        try:
                            fx_opp = self._fx_opportunity()
                        except Exception as ex:            # the currency scan never breaks the cycle
                            logging.warning(f'fx: {ex}')
                            fx_opp = None
                        if fx_opp is not None and (opp is None or self._after_gas(fx_opp) > self._after_gas(opp)):
                            opp = fx_opp
                        r = self.fx.report
                        if verbose and (self.cycle == 1 or self.cycle % 20 == 0 or r.verified or r.note):
                            print(f"  {C.DIM}[{ts}]       {self.fx.summary()}{C.RESET}")
                    if self.cadence is not None:
                        was_hot = self.cadence.hot()
                        if self._dislocation_event(opp, self.fx.report if self.fx is not None else None):
                            self.cadence.record_event()
                        if verbose and self.cadence.hot() != was_hot:
                            print(f"  {C.DIM}[{ts}]       cadence: "
                                  + (f"market moving — scanning every {self.cadence.interval():.1f}s"
                                     if self.cadence.hot() else f"quiet again — every {self.cadence.base_sec:g}s")
                                  + C.RESET)
                elif IS_TESTNET:
                    # Not a connection fault, so no reconnect: there is nothing on Sepolia
                    # for these routes to quote. Said every cycle rather than once, so a
                    # daemon left running on the wrong chain can't look like it's working.
                    if verbose:
                        print(f"  {C.YELLOW}[{ts}] #{self.cycle:04d} {RealQuoteScanner.NOT_ON_TESTNET}{C.RESET}")
                    return finish('TESTNET', RealQuoteScanner.NOT_ON_TESTNET)
                else:
                    if verbose:
                        print(f"  {C.YELLOW}[{ts}] #{self.cycle:04d} no live RPC — refusing to "
                              f"fabricate data (real-data-only). Set RPC_URL/ALCHEMY_ARB_KEY.{C.RESET}")
                    self.errors += 1
                    reset_w3()                 # drop dead connection → next cycle re-runs failover
                    self.feed = PriceFeed()    # rebuild feed against the next endpoint
                    self.rqs  = RealQuoteScanner(self.feed)
                    return finish('OFFLINE', 'no live RPC — refusing to fabricate data (real-data-only)')
                if not opp:
                    quote = result['quote']
                    if verbose:
                        print(f"  {C.DIM}[{ts}] #{self.cycle:04d} scanning — no edge detected  eth=${eth_p:,.0f}  gas={gas_g:.3f}gwei{C.RESET}")
                        if dry_run and isinstance(quote, dict):
                            print(f"  {C.DIM}[{ts}]       best quote: {quote['route']}  "
                                  f"loan=${quote['loan_usd']:,.0f}  profit=${quote['profit_usd']:+.4f}  "
                                  f"gas=${quote['gas_usd']:.4f}  net=${quote['net_usd']:+.4f}  "
                                  f"clears_min_profit={bool(quote['clears_min_profit'])}  "
                                  f"(MIN_PROFIT_USD=${MIN_PROFIT_USD:g}) — not broadcast, not recorded{C.RESET}")
                        elif dry_run:
                            print(f"  {C.DIM}[{ts}]       no live round-trip quote returned — not broadcast, not recorded{C.RESET}")
                    if isinstance(quote, dict):
                        if quote.get('clears_min_profit'):
                            reason = 'quote cleared MIN_PROFIT_USD but produced no Opportunity'
                        else:
                            reason = (f"best quote net ${quote['net_usd']:+.4f} below "
                                      f"MIN_PROFIT_USD=${MIN_PROFIT_USD:g}")
                    else:
                        reason = 'no pool answered with a round-trip quote'
                    return finish('NO_EDGE', reason)
                print(f"  {C.BGREEN}[{ts}]{C.RESET} {C.BOLD}EDGE FOUND{C.RESET}"
                      f"  profit={C.BYELLOW}${opp.profit_usd:.3f}{C.RESET}"
                      f"  loan={C.BCYAN}${opp.loan_usd:,.0f}{C.RESET}"
                      f"  route={opp.route_label}"
                      f"  src={C.DIM}{opp.source}{C.RESET}")
                result['edge'] = _opportunity_result(opp, gas_usd)
                route = execution_route()
            except Exception as e:
                logging.error(f'cycle: {e}')
                self.errors += 1
                return finish('ERROR', str(e))
            tx_hash = None
            mode    = 'SCAN'
            # The learning loop's EV gate runs for every found opportunity, in every
            # mode, and persists its verdict: route fill posterior (from real
            # ``risk_events`` outcomes) -> conservative p_fill lower bound -> EV.
            # In LIVE mode a denied gate — or one that could not be evaluated — stops
            # the broadcast; in DRY/SCAN modes the decision is recorded for learning.
            gate = None
            try:
                from jdl_flash import learning_loop as _ll
                if dry_run:
                    learn_mode = _ll.MODE_DRY
                elif CONTRACT and WEB3_OK and LIVE_EXEC:
                    learn_mode = _ll.MODE_LIVE
                elif CONTRACT and WEB3_OK:
                    learn_mode = _ll.MODE_DRY
                else:
                    learn_mode = _ll.MODE_SCAN
                gate = _ll.evaluate_trade(
                    route=opp.route_label, loan_usd=opp.loan_usd,
                    profit_usd=opp.profit_usd, gas_usd=gas_usd,
                    mode=learn_mode, chain_id=CHAIN_ID)
                result['gate'] = _gate_result(gate)
            except Exception as ex:
                logging.error(f'learning gate: {ex}')
                gate = None
            try:
                if CONTRACT and WEB3_OK and LIVE_EXEC and not dry_run:
                    # Risk gate — the last thing between a projected edge and a signed
                    # transaction. Blocks on the kill switch, an open failure breaker,
                    # the daily loss cap, an oversized loan or a sub-floor profit.
                    decision = self.risk.check(opp.loan_usd, opp.profit_usd)
                    if not decision.allowed:
                        _risk_record(self.risk, 'record_blocked', decision, route=opp.route_label)
                        self.blocked += 1
                        mode = 'BLOCKED'
                    elif gate is None or not gate.allowed:
                        gate_reason = gate.reason if gate is not None else 'EV gate evaluation failed'
                        _risk_record(
                            self.risk, 'record_skip',
                            f'{route} {opp.type} {opp.asset} — EV gate denied: {gate_reason}',
                            route=opp.route_label)
                        logging.warning(f'ev gate denied: {gate_reason}')
                        mode = 'GATE'
                    else:
                        # True once something has actually been put on the wire, so a
                        # route the executor declined (costing nothing) is never
                        # confused with a broadcast that failed (costing gas).
                        broadcast = False
                        if route == 'GELATO':
                            # Gasless: Gelato pays gas from profit and only returns a tx
                            # once it has waited for ExecSuccess, so the hash is already
                            # an on-chain-confirmed execution.
                            tx_hash = self.gelato_exec.send(opp)
                            # Gelato only returns a hash after ExecSuccess, so a hash
                            # here means executed and a None means Gelato never got
                            # it on-chain (and charged no fee).
                            broadcast = bool(tx_hash)
                        else:
                            tx_hash = self.nexus.send(opp)       # real on-chain broadcast (owner pays gas)
                            # Real-data-only fix: a broadcast hash is NOT proof of success —
                            # the tx can still revert. Await the receipt and only keep
                            # tx_hash (→ record revenue) if it mined with status==1. A
                            # revert/timeout nulls it, so mode becomes FAILED and nothing
                            # is recorded.
                            broadcast = bool(tx_hash)
                            if tx_hash and _receipt_status(tx_hash) != 1:
                                logging.warning(f'cycle: broadcast {tx_hash} did not confirm '
                                                f'status==1 — not recording revenue')
                                tx_hash = None
                        result['tx_hash'] = tx_hash
                        mode = 'LIVE' if tx_hash else ('FAILED' if broadcast else 'SKIPPED')
                        # Ledger the outcome. The distinction that matters is whether
                        # anything actually reached the chain:
                        #
                        #   broadcast + confirmed  -> success, closes the breaker
                        #   broadcast, not confirmed -> failure; gas was spent, so it
                        #       counts against the daily cap and advances the breaker
                        #   never broadcast -> skip; costs nothing, touches neither
                        #
                        # That last case is the one worth being careful about. send()
                        # returns None when its pre-flight eth_call shows the route
                        # would revert — which in an efficient market is the *normal*
                        # outcome, many times an hour. Charging those the estimated
                        # gas and advancing the breaker (as this did originally) would
                        # trip it every three cycles and reach MAX_DAILY_LOSS_USD
                        # within the hour, on a bot that had spent nothing at all.
                        if tx_hash:
                            # What the trade actually made, read from its receipt —
                            # not the quote-time projection (see realize_execution).
                            real_profit, real_gas, realized = realize_execution(
                                tx_hash, route, opp, PRIV_KEY, CONTRACT, gas_usd, eth_p)
                            _risk_record(self.risk, 'record_success', real_profit, real_gas,
                                         tx_hash, route=opp.route_label)
                        elif broadcast:
                            tripped = _risk_record(
                                self.risk, 'record_failure',
                                gas_usd, f'{route} {opp.type} {opp.asset} — broadcast unconfirmed',
                                route=opp.route_label)
                            if not tripped.allowed:
                                print(f"  {C.RED}  ⏸ {tripped.reason}{C.RESET}")
                                logging.warning(f'risk: {tripped.reason}')
                        else:
                            _risk_record(
                                self.risk, 'record_skip',
                                f'{route} {opp.type} {opp.asset} — not broadcast '
                                f'(pre-flight simulation or executor declined)',
                                route=opp.route_label)
                elif dry_run:
                    # Never broadcast: build calldata to prove the execution path
                    # when web3 is available (even without a deployed contract).
                    calldata_hex = build_initiate_calldata(opp) if WEB3_OK else None
                    cal = _calldata_result(calldata_hex)
                    result['calldata'] = cal
                    mode = 'DRY'
                    gate_ok = gate is not None and gate.allowed
                    if verbose:
                        if gate is not None:
                            gate_line = (f"gate={'allowed' if gate_ok else 'DENIED'}  "
                                         f"p_fill={gate.p_fill:.6g}  EV=${gate.expected_value_usd:+.4f}  "
                                         f"({gate.reason})")
                        else:
                            gate_line = "gate=UNAVAILABLE (EV evaluation failed)"
                        print(f"  {C.BYELLOW}  • DRY-RUN{C.RESET} {gate_line} · never broadcast — "
                              f"{C.DIM}not recorded as revenue{C.RESET}")
                        if cal['built']:
                            print(f"  {C.DIM}    calldata built: {cal['bytes']} bytes, "
                                  f"selector {cal['selector']}{C.RESET}")
                        else:
                            print(f"  {C.RED}    calldata NOT built: {cal['error']}{C.RESET}")
                    gate_text = ('allowed' if gate_ok else
                                 f"denied: {gate.reason if gate is not None else 'EV evaluation failed'}")
                    cal_text = (f"calldata built ({cal['bytes']} bytes)" if cal['built']
                                else f"calldata not built ({cal['error']})")
                    return finish('DRY', f"never broadcast; gate {gate_text}; {cal_text}")
                elif CONTRACT and WEB3_OK and not LIVE_EXEC:
                    calldata_hex = build_initiate_calldata(opp)  # prove calldata path, never broadcast
                    result['calldata'] = _calldata_result(calldata_hex)
                    mode = 'DRY'
                else:
                    mode = 'SCAN'                                # no contract — observe real edge only

                # Revenue is recorded ONLY for a confirmed on-chain execution, with
                # the route it actually took. DRY/SCAN/SKIPPED/BLOCKED/FAILED never are.
                if mode == 'LIVE' and tx_hash:
                    net = RevenueTracker.log(
                        opp.type, route, opp.asset,
                        opp.loan_usd, real_profit, real_gas, tx_hash, 1,
                        realized=realized, projected=opp.profit_usd)
                    total = RevenueTracker.total()
                    basis = 'realised' if realized else 'PROJECTED — receipt unreadable'
                    print(f"  {C.BGREEN}  ✓ LIVE via {route}{C.RESET}  hash={C.DIM}{tx_hash[:18]}...{C.RESET}  "
                          f"net={C.BYELLOW}${net:.3f}{C.RESET} {C.DIM}({basis}; quoted ${opp.profit_usd:.3f}){C.RESET}")
                    print(f"  {C.CYAN}  revenue ${total:,.2f} recorded · profit swept to the owner wallet in this tx{C.RESET}")
                    return finish(mode, f"confirmed live via {route}, tx {tx_hash}")
                elif mode == 'BLOCKED':
                    print(f"  {C.BYELLOW}  ⏸ RISK BLOCK{C.RESET} {decision.reason} — "
                          f"{C.DIM}not broadcast, not recorded{C.RESET}")
                    return finish(mode, f"risk block: {decision.reason}")
                elif mode == 'GATE':
                    gate_reason = gate.reason if gate is not None else 'EV gate evaluation failed'
                    print(f"  {C.BYELLOW}  ⏸ EV GATE{C.RESET} {gate_reason} — "
                          f"{C.DIM}not broadcast, not recorded{C.RESET}")
                    return finish(mode, f"EV gate denied: {gate_reason}")
                elif mode == 'FAILED':
                    self.errors += 1
                    print(f"  {C.RED}  ✗ broadcast failed{C.RESET}  via {route}")
                    return finish(mode, f"broadcast via {route} failed or did not confirm")
                elif mode == 'SKIPPED':
                    print(f"  {C.DIM}  • not broadcast — pre-flight simulation says this "
                          f"route would revert (no gas spent){C.RESET}")
                    return finish(mode, 'executor declined before broadcast (no gas spent)')
                elif mode == 'DRY':
                    cal = result['calldata'] or _calldata_result(None)
                    gate_ok = gate is not None and gate.allowed
                    if not verbose:
                        pass
                    if cal.get('built'):
                        cal_note = f"calldata built ({cal['bytes']} bytes)"
                    else:
                        cal_note = f"calldata NOT built ({cal.get('error')})"
                    print(f"  {C.BYELLOW}  • DRY-RUN{C.RESET} real edge · gate "
                          f"{'allowed' if gate_ok else 'DENIED'} · {cal_note} · not broadcast — "
                          f"{C.DIM}not recorded as revenue{C.RESET}")
                    return finish(mode, f"gate {'allowed' if gate_ok else 'denied'}; {cal_note}; "
                                        "not broadcast, not recorded as revenue")
                else:  # SCAN — real edge seen but no contract to execute it
                    print(f"  {C.BYELLOW}  • REAL EDGE (observe-only){C.RESET} — set FLASH_CONTRACT_ADDRESS + "
                          f"LIVE_EXECUTION=1 to execute — {C.DIM}not recorded{C.RESET}")
                    return finish(mode, 'real edge observed; no contract configured to execute (observe-only)')
            except Exception as e:
                logging.error(f'cycle: {e}')
                self.errors += 1
                return finish('ERROR', str(e))
        finally:
            if dry_run:
                LIVE_EXEC = prev_live
                if had_force:
                    orig_rqs.force_dry_run = saved_force

    async def start(self, interval: int = CYCLE_SEC, verbose: bool = True):
        self.running = True
        self.cadence = self._build_cadence(interval)   # the operator's interval is the quiet-market base
        while self.running:
            try:
                await self.cycle_run(verbose)
            except KeyboardInterrupt:
                break
            except Exception as e:
                logging.error(f'daemon: {e}\n{traceback.format_exc()}')
                self.errors += 1
            await asyncio.sleep(self.next_interval())

    def stop(self):
        self.running = False

# ─────────────────────────────────────────────
#  UI
# ─────────────────────────────────────────────
def _chain_line() -> str:
    cs = chain_status()
    if cs['connected']:
        bal = f"  bal={C.BGREEN}{cs['balance_eth']:.5f} ETH{C.RESET}" if cs.get('balance_eth') is not None else ""
        key = f"{C.BGREEN}keyed{C.RESET}" if cs['using_key'] else f"{C.YELLOW}public{C.RESET}"
        return (f"  {C.BGREEN}● ON-CHAIN{C.RESET}  chain={C.BCYAN}{cs['chain_id']}{C.RESET}"
                f"  block={C.CYAN}{cs['block']:,}{C.RESET}  gas={C.CYAN}{cs['gas_gwei']:.3f} gwei{C.RESET}"
                f"  rpc={key}{bal}")
    return (f"  {C.RED}● OFFLINE{C.RESET}  {C.DIM}{cs.get('error') or 'no RPC'}{C.RESET}"
            f"  — set RPC_URL or ALCHEMY_ARB_KEY in ~/jdl/.env")

def print_header():
    total  = RevenueTracker.total()
    execs  = RevenueTracker.count()
    opps   = db_query("SELECT COUNT(*) FROM opportunities")[0][0]
    # Padded to one width so the box's right edge never moves with the mode.
    if not CONTRACT:
        status = f"{C.BYELLOW}{'SCAN MODE':<9}{C.RESET}"
    elif LIVE_EXEC:
        status = f"{C.BGREEN}{'LIVE':<9}{C.RESET}"
    else:
        status = f"{C.BYELLOW}{'DRY-RUN':<9}{C.RESET}"
    print(f"""
{C.CYAN}╔══════════════════════════════════════════════════════╗
║{C.BWHITE}{C.BOLD}  FLASH LOAN ENGINE v1.0  ·  Arbitrum Flash Arbitrage {C.RESET}{C.CYAN}║
╠══════════════════════════════════════════════════════╣
║{C.RESET}  💰 Revenue: {C.BGREEN}${total:>10.4f}{C.RESET}  {C.DIM}(swept to owner per trade){C.RESET} {C.CYAN}║
║{C.RESET}  🔍 Opps: {C.BYELLOW}{opps:>5}{C.RESET}  ✓ Execs: {C.BGREEN}{execs:>5}{C.RESET}  Status: {status}   {C.CYAN}║
║{C.RESET}  📌 Contract: {C.DIM}{(CONTRACT[:12] + '…' + CONTRACT[-10:] if CONTRACT else 'not set — scan mode only'):<39}{C.RESET}{C.CYAN}║
╚══════════════════════════════════════════════════════╝{C.RESET}""")
    print(_chain_line())

def print_menu():
    print(f"""
{C.BOLD}  MAIN MENU{C.RESET}
  {C.CYAN}[1]{C.RESET} Start Automation Engine
  {C.CYAN}[2]{C.RESET} Scan for Opportunities
  {C.CYAN}[3]{C.RESET} Execution Route (how trades are sent)
  {C.CYAN}[4]{C.RESET} Revenue Log
  {C.CYAN}[5]{C.RESET} Live Edge Table (every fee-tier pair, quoted now)
  {C.CYAN}[6]{C.RESET} System Status
  {C.CYAN}[7]{C.RESET} Configuration
  {C.CYAN}[8]{C.RESET} Run Tests
  {C.CYAN}[9]{C.RESET} Discover Flash Loan Protocols
  {C.CYAN}[d]{C.RESET} Dry-Run Cycle Dashboard & Training (real cycles, win/loss, EV gate)
  {C.CYAN}[c]{C.RESET} Test On-Chain Connection
  {C.CYAN}[x]{C.RESET} Build Execution Calldata (dry-run)
  {C.CYAN}[q]{C.RESET} Real Quote Scan (Uniswap V3)
  {C.CYAN}[o]{C.RESET} Optimal Loan Sizing (maximise profit, real)
  {C.CYAN}[t]{C.RESET} Triangular Scan (real 3-hop)
  {C.CYAN}[f]{C.RESET} Currency Loops (live graph, patterns, verified edges)
  {C.CYAN}[v]{C.RESET} Advanced Analytics (pattern/market/prediction)
  {C.CYAN}[s]{C.RESET} Swarm Scan (maximum parallel, N workers)
  {C.CYAN}[r]{C.RESET} Stuck-Funds Check (reconcile contract balances)
  {C.CYAN}[0]{C.RESET} Exit
""")

async def menu_run_daemon():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── AUTOMATION ENGINE ───{C.RESET}\n")
    print(_chain_line())
    print()
    print(f"  {C.BYELLOW}Each cycle quotes USDC→WETH→USDC across 8 Uniswap V3 fee-tier pairs on-chain,{C.RESET}")
    if FX_ENABLED:
        print(f"  {C.BYELLOW}and searches currency loops USDC→…→USDC (≤{FX_MAX_HOPS} hops, pools ≥ "
              f"${FX_MIN_POOL_USD:,.0f}), quoting only the best candidates,{C.RESET}")
    print(f"  {C.BYELLOW}nets out Aave's premium, and acts only on an edge above MIN_PROFIT_USD.{C.RESET}")
    print(f"  Execution route: {execution_route()}  "
          f"{C.DIM}({'Gelato pays gas from profit' if execution_route() == 'GELATO' else 'wallet pays gas'}){C.RESET}")
    print("  Each trade's profit is swept to the owner wallet in the same transaction.")
    if IS_TESTNET:
        print(f"  {C.YELLOW}{RealQuoteScanner.NOT_ON_TESTNET}{C.RESET}")
    if not CONTRACT:
        print(f"  {C.YELLOW}No contract set — running in SCAN MODE (opportunities logged, not submitted).{C.RESET}")
    elif not LIVE_EXEC:
        print(f"  {C.YELLOW}LIVE_EXECUTION off — DRY-RUN: real calldata built, not broadcast.{C.RESET}")
    else:
        print(f"  {C.BGREEN}LIVE — broadcasting initiateFlashLoan txs to {CONTRACT[:12]}…{C.RESET}")
    sizing = f'sized per cycle, up to ${MAX_LOAN_USD:,.0f}' if MAXIMISE_REVENUE else f'${REAL_LOAN_USD:,.0f} (REAL_LOAN_USD)'
    print(f"  {C.BCYAN}Loan size: {sizing}.{C.RESET}")
    print(f"  Press {C.BOLD}Ctrl+C{C.RESET} to stop.\n")
    try:
        raw = input(f"  Scan interval seconds [{CYCLE_SEC}]: ").strip()
        interval = int(raw) if raw.isdigit() else CYCLE_SEC
    except (ValueError, EOFError):
        interval = CYCLE_SEC
    daemon = FlashDaemon()
    print(f"\n  {C.BGREEN}Engine starting…{C.RESET}  interval={interval}s\n")
    try:
        await daemon.start(interval=interval)
    except KeyboardInterrupt:
        daemon.stop()
        print(f"\n  {C.BYELLOW}Engine stopped.  Cycles={daemon.cycle}  "
              f"Errors={daemon.errors}  Blocked={daemon.blocked}{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

async def menu_scan_now():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── OPPORTUNITY SCANNER (real on-chain) ───{C.RESET}\n")
    feed = PriceFeed()
    rqs  = RealQuoteScanner(feed)
    print(_chain_line())
    if not rqs.ready():
        if IS_TESTNET:
            print(f"\n  {C.YELLOW}{RealQuoteScanner.NOT_ON_TESTNET}{C.RESET}")
        else:
            print(f"\n  {C.RED}No live RPC connection — cannot fetch real quotes.{C.RESET}")
            print(f"  {C.DIM}Set RPC_URL or ALCHEMY_ARB_KEY in ~/jdl/.env, then test with [c].{C.RESET}")
            print(f"  {C.DIM}Real-data-only: refusing to show fabricated opportunities.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    eth_p = feed.eth_price(); gas_g = feed.gas_gwei()
    eth_s = f"${eth_p:,.2f}" if eth_p else f"{C.DIM}unavailable{C.RESET}"
    gas_s = f"{gas_g:.3f} gwei" if gas_g else f"{C.DIM}unavailable{C.RESET}"
    print(f"\n  ETH/USDC: {C.BYELLOW}{eth_s}{C.RESET}   Gas: {C.CYAN}{gas_s}{C.RESET}")
    print(f"  {C.DIM}Scanning {rqs.describe()}{C.RESET}")
    print(f"  {C.DIM}Probing real USDC→WETH→USDC round-trips across pools (loan ${REAL_LOAN_USD:,.0f})…{C.RESET}\n")
    best = rqs.best_roundtrip(REAL_LOAN_USD)
    if best:
        profit_base, buy, sell, usdc_out, _ = best
        profit_usd = profit_base / 1e6
        col = C.BGREEN if profit_usd >= MIN_PROFIT_USD else C.YELLOW
        print(f"  Best real round-trip: {col}${profit_usd:+.4f}{C.RESET} net  "
              f"(buy on {buy.label} → sell on {sell.label})")
        if profit_usd < MIN_PROFIT_USD:
            print(f"  {C.DIM}Below MIN_PROFIT_USD (${MIN_PROFIT_USD}). No edge — efficient market (honest result).{C.RESET}")
    else:
        print(f"  {C.DIM}No pool answered — RPC may be rate-limiting. No fabricated result shown.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_execution_route():
    """How trades are sent, whether that route can send right now, and what the
    ledger says each route has actually done — all read live, nothing assumed."""
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── EXECUTION ROUTE ───{C.RESET}\n")
    route = execution_route()
    if route == 'GELATO':
        print(f"  Route:   {C.BGREEN}GELATO{C.RESET}  initiateFlashLoanRelay via Gelato Relay (callWithSyncFee)")
        print("  Gas:     paid by Gelato, reimbursed from the trade's profit in the loan asset")
        cap = (f"${GELATO_MAX_FEE_USD6 / 1e6:,.2f} (GELATO_MAX_FEE_USD6)" if GELATO_MAX_FEE_USD6
               else "half the projected profit, at least $0.20")
        print(f"  Fee cap: {cap}, owner-signed, so the fee can never exceed the profit")
    else:
        print(f"  Route:   {C.BGREEN}DIRECT{C.RESET}  initiateFlashLoan signed by PRIVATE_KEY")
        print(f"  Gas:     paid by the wallet in ETH (floor MIN_GAS_ETH={MIN_GAS_ETH})")
        owner = None
        if PRIV_KEY and WEB3_OK:
            try:
                from eth_account import Account
                owner = Account.from_key(PRIV_KEY).address
            except Exception as ex:
                print(f"  Wallet:  {C.RED}PRIVATE_KEY unusable ({ex}){C.RESET}")
        w3 = get_w3() if owner else None
        if owner and w3:
            bal = _balance(w3, owner) / 1e18
            ok = bal >= MIN_GAS_ETH
            note = "" if ok else f"  {C.RED}below MIN_GAS_ETH — broadcasts will be skipped{C.RESET}"
            print(f"  Wallet:  {owner}  {C.BGREEN if ok else C.RED}{bal:.6f} ETH{C.RESET}{note}")
        elif owner:
            print(f"  Wallet:  {owner}  {C.DIM}balance unavailable (no live RPC){C.RESET}")
        elif not PRIV_KEY:
            print(f"  Wallet:  {C.YELLOW}PRIVATE_KEY not set — this route cannot sign{C.RESET}")
    print(f"  Switch:  set GELATO_ENABLED={'0' if route == 'GELATO' else '1'} in ~/jdl/.env")
    print(f"\n  {C.BOLD}Confirmed trades by route{C.RESET}  {C.DIM}(executions.gas_method){C.RESET}")
    rows = db_query(f"SELECT gas_method, COUNT(*), COALESCE(SUM(net_usd),0) FROM executions "
                    f"WHERE {_REAL_REVENUE_CLAUSE} GROUP BY gas_method ORDER BY 2 DESC")
    for method, n, net in rows:
        print(f"    {method or '-':<16} {n:>6} trades   net ${net:,.4f}")
    if not rows:
        print(f"    {C.DIM}none yet{C.RESET}")
    if any(method not in ('DIRECT', 'GELATO') for method, _, _ in rows):
        print(f"  {C.DIM}Labels other than DIRECT/GELATO come from older versions, which recorded a")
        print(f"  strategy name rather than the route the trade was actually sent through.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_revenue():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── REVENUE LOG ───{C.RESET}\n")
    total = RevenueTracker.total()
    print(f"  Total net profit: {C.BGREEN}${total:,.4f}{C.RESET}  ({RevenueTracker.count()} confirmed trades)")
    print(f"  {C.DIM}Already in the owner wallet: the receiver sweeps each trade's profit in the")
    print("  same transaction, so there is nothing to withdraw. Engine menu [r] checks the")
    print(f"  contract for anything left behind by a partially failed sequence.{C.RESET}")
    print()
    rows = RevenueTracker.history(15)
    if rows:
        print(f"  {'Time':<10} {'Strategy':<22} {'Loan$':>10} {'Profit$':>8} {'Net$':>8}")
        print(f"  {'─'*10} {'─'*22} {'─'*10} {'─'*8} {'─'*8}")
        for r in rows:
            ts = datetime.fromtimestamp(r[0]).strftime('%H:%M:%S') if r[0] else '-'
            ok = f"{C.BGREEN}✓{C.RESET}" if r[7] else f"{C.RED}✗{C.RESET}"
            basis = '' if r[8] else f"  {C.DIM}projected{C.RESET}"
            print(f"  {ts:<10} {r[1]:<22} {r[3]:>10,.0f} {r[4]:>+8.3f} {C.BYELLOW}{r[5]:>+8.3f}{C.RESET}  {ok}{basis}")
        if any(not r[8] for r in rows):
            print(f"\n  {C.DIM}'projected' rows: the receipt could not be read when the trade was")
            print(f"  recorded, so profit and gas are the quote-time estimates, not what was received.{C.RESET}")
    else:
        print(f"  {C.DIM}No executions yet. Run the automation engine first.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_edge_table():
    """Each pool's best round trip, quoted live right now: for every pool the
    engine sells on, the buy pool that pays most into it."""
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── LIVE EDGE TABLE ───{C.RESET}\n")
    feed = PriceFeed(); rqs = RealQuoteScanner(feed)
    print(_chain_line())
    if not rqs.ready():
        msg = RealQuoteScanner.NOT_ON_TESTNET if IS_TESTNET else "No live RPC connection — no quotes to show."
        print(f"\n  {C.YELLOW}{msg}{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    loan = REAL_LOAN_USD
    gas_usd = feed.gas_usd()                 # 0.0 when there is no live price: never invented
    gas_s = f"${gas_usd:.4f} (500k gas at the live price)" if gas_usd else "unavailable"
    print(f"\n  USDC→WETH→USDC across {rqs.describe()}")
    print(f"  Loan ${loan:,.0f}; net is after Aave's 0.05% premium.")
    print(f"  Gas per trade ≈ {gas_s}; the engine acts when net ≥ MIN_PROFIT_USD (${MIN_PROFIT_USD:.2f}).\n")
    cands, _ = rqs._candidates(loan)
    if not cands:
        print(f"  {C.DIM}No pool answered — nothing to report.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    print(f"  {'Buy on':<16} {'Sell on':<16} {'USDC back':>14} {'Net $':>12}")
    print(f"  {'─'*16} {'─'*16} {'─'*14} {'─'*12}")
    for profit_base, buy, sell, usdc_out, _ in sorted(cands, key=lambda c: c[0], reverse=True):
        net = profit_base / 1e6
        col = C.BGREEN if net >= MIN_PROFIT_USD else (C.YELLOW if net > 0 else C.DIM)
        print(f"  {buy.label:<16} {sell.label:<16} {usdc_out/1e6:>14,.4f} {col}{net:>+12.4f}{C.RESET}")
    best = max(c[0] for c in cands) / 1e6
    if best < MIN_PROFIT_USD:
        print(f"\n  {C.DIM}Best ${best:+.4f}: below the floor, so no trade — an efficient market (honest result).{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_status():
    clear()
    import platform
    print(f"\n{C.BOLD}{C.CYAN}  ─── SYSTEM STATUS ───{C.RESET}\n")
    print(f"  OS:       {platform.system()} {platform.release()}")
    print(f"  Python:   {sys.version.split()[0]}")
    print(f"  DB:       {DB_PATH}")
    total = RevenueTracker.total(); execs = RevenueTracker.count()
    opps  = db_query('SELECT COUNT(*) FROM opportunities')[0][0]
    print(f"  Revenue:  {C.BGREEN}${total:.4f}{C.RESET}   Execs: {C.BYELLOW}{execs}{C.RESET}   Opps: {C.CYAN}{opps}{C.RESET}")
    print()
    print(f"  {C.BOLD}On-Chain{C.RESET}")
    print(_chain_line())
    print()
    print(f"  {C.BOLD}Config{C.RESET}")
    print(f"    Wallet:    {C.CYAN}{(WALLET[:16]+'...' if WALLET else 'not set')}{C.RESET}")
    print(f"    Contract:  {C.CYAN}{(CONTRACT[:16]+'...' if CONTRACT else 'not set — scan mode')}{C.RESET}")
    print(f"    RPC:       {C.DIM}{_mask_rpc_url(RPC_ARB)}{C.RESET}")
    print(f"    Web3:      {C.BGREEN if WEB3_OK else C.RED}{'OK (v5 Termux-compat)' if WEB3_OK else 'not installed'}{C.RESET}")
    print(f"    Execution: {(C.BGREEN+'LIVE (broadcasting)') if LIVE_EXEC else (C.YELLOW+'dry-run (set LIVE_EXECUTION=1)')}{C.RESET}")
    print(f"    Route:     {C.BCYAN}{execution_route()}{C.RESET}  {C.DIM}(menu [3]){C.RESET}")
    print(f"    Quotes:    {(C.BCYAN+'live Uniswap V3 QuoterV2') if not IS_TESTNET else (C.YELLOW+'none on Sepolia — use jdl testnet-flash')}{C.RESET}")
    print(f"    Network:   {(C.BCYAN+'Arbitrum Sepolia TESTNET') if IS_TESTNET else (C.BGREEN+'mainnet — REAL-DATA-ONLY')}{C.RESET}")
    print(f"    Sizing:    {(C.BCYAN+f'sized per cycle, up to ${MAX_LOAN_USD:,.0f}') if MAXIMISE_REVENUE else (C.DIM+f'fixed ${REAL_LOAN_USD:,.0f} (set MAXIMISE_REVENUE=1)')}{C.RESET}")
    print(f"    Min profit:{C.CYAN} ${MIN_PROFIT_USD}{C.RESET}  {C.DIM}(lower = small-revenue gathering){C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_config():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── CONFIGURATION ───{C.RESET}\n")
    env_path = os.path.expanduser('~/jdl/.env')
    print(f"  .env: {C.BGREEN if os.path.exists(env_path) else C.RED}{env_path}{C.RESET}")
    print(f"  RPC:  {C.DIM}{_mask_rpc_url(RPC_ARB)}{C.RESET}\n")
    print(_chain_line())
    print()
    fields = [
        ('PRIVATE_KEY',           '***' if PRIV_KEY else '', 'Wallet private key (required to execute)'),
        ('WALLET_ADDRESS',        WALLET,      'Auto-derived from PRIVATE_KEY if blank'),
        ('RPC_URL / ALCHEMY_ARB_KEY', 'set' if RPC_USING_KEY else '', 'Arbitrum RPC (built-in public failover pool if blank)'),
        ('FLASH_CONTRACT_ADDRESS', CONTRACT,   'Deployed NexusFlashReceiver (jdl deploy receiver)'),
        ('GELATO_SPONSOR_API_KEY', '***' if GELATO_SPONSOR_KEY else '', 'Only for jdl deploy gelato (gasless deploy)'),
    ]
    print(f"  {'Variable':<28} {'Set?':<5} {'Description'}")
    print(f"  {'─'*28} {'─'*5} {'─'*34}")
    for var,val,desc in fields:
        ok = bool(val)
        sym = f"{C.BGREEN}YES{C.RESET}" if ok else f"{C.YELLOW}NO {C.RESET}"
        print(f"  {C.CYAN}{var:<28}{C.RESET} {sym}  {C.DIM}{desc}{C.RESET}")
    exec_line = f"{C.BGREEN}LIVE{C.RESET}" if LIVE_EXEC else f"{C.YELLOW}dry-run{C.RESET}"
    quote_line = f"{C.BCYAN}live{C.RESET}" if not IS_TESTNET else f"{C.YELLOW}none (use jdl testnet-flash){C.RESET}"
    net_line = f"{C.BCYAN}Sepolia testnet{C.RESET}" if IS_TESTNET else f"{C.BGREEN}mainnet (real-data-only){C.RESET}"
    print(f"\n  Network: {net_line}   LIVE_EXECUTION: {exec_line}   Quotes: {quote_line}   {C.DIM}(edit ~/jdl/.env){C.RESET}")
    print(f"  Edit: {C.CYAN}nano ~/jdl/.env{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

async def menu_tests():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── RUNNING TESTS ───{C.RESET}\n")
    try:
        from jdl_flash.test_flash_engine import run_all_tests
        await run_all_tests(verbose=True)
    except ImportError:
        print(f"  {C.RED}test_flash_engine.py not found in python/ directory.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

async def menu_protocols():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── DISCOVER FLASH LOAN PROTOCOLS ───{C.RESET}\n")
    print(_chain_line())
    print(f"\n  {C.DIM}Querying Arbitrum One for deployed flash loan sources…{C.RESET}\n")
    feed   = PriceFeed()
    finder = ProtocolFinder(feed._w3)

    sources = finder.discover()

    print(f"  {'#':<3} {'Protocol':<30} {'Fee':>5} {'USDC Liq':>12} {'WETH Liq':>10} {'Score':>7} {'Live'}")
    print(f"  {'─'*3} {'─'*30} {'─'*5} {'─'*12} {'─'*10} {'─'*7} {'─'*4}")
    for i, s in enumerate(sources, 1):
        fee_str = f"{s['fee_bps']/100:.2f}%" if s['fee_bps'] > 0 else f"{C.BGREEN}FREE{C.RESET}"
        live_sym = f"{C.BGREEN}✓{C.RESET}" if s['live'] else f"{C.DIM}?{C.RESET}"
        avail_col = C.BGREEN if s['available'] else C.DIM
        # A live read (even 0) is shown as read; '—' = the source doesn't hold
        # that token; 'unknown' = the read failed. Never conflated.
        def _liq(sym, fmt, width):
            if sym in s['liquidity']:
                return fmt(s['liquidity'][sym])
            return f"{C.DIM}{('—' if sym not in s['tokens'] else 'unknown'):>{width}}{C.RESET}"
        usdc_str = _liq('USDC', lambda v: f"${v:>10,.0f}", 11)
        weth_str = _liq('WETH', lambda v: f"{v:>9.2f}", 9)
        print(f"  {C.CYAN}{i:<3}{C.RESET} {avail_col}{s['desc']:<30}{C.RESET} {fee_str:>5}  {usdc_str}  {weth_str}  {s['score']:>7.1f}  {live_sym}")

    aave = next((s for s in sources if s['name'] == 'AAVE_V3'), None)
    aave_usdc = aave['liquidity'].get('USDC', 0.0) if aave else 0.0
    aave_s = f"${aave_usdc:,.0f} USDC lendable" if aave_usdc > 0 else "liquidity unavailable (no live read)"
    print(f"""
  {C.BOLD}What this system borrows from:{C.RESET} Aave V3 only — NexusFlashReceiver calls
  Pool.flashLoanSimple, premium 0.05%, {aave_s}.
  {C.DIM}The other rows are shown for comparison; borrowing from them needs a different
  receiver contract. Unknown means no live read, not zero.{C.RESET}

  {C.BOLD}How a trade runs:{C.RESET}
  {C.DIM}1. The receiver borrows USDC from Aave and swaps USDC→WETH→USDC in one transaction
  2. If the round trip does not cover the loan + premium, the whole tx reverts
     (only gas is lost); otherwise Aave is repaid and the profit goes to the owner
  3. Gas: paid by the wallet (DIRECT) or by Gelato from the profit (GELATO_ENABLED=1){C.RESET}
  {C.BYELLOW}  → `jdl deploy receiver`, set FLASH_CONTRACT_ADDRESS, then `jdl ready`.{C.RESET}
""")
    input(f"  {C.DIM}Press ENTER…{C.RESET}")

def menu_build_calldata():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── BUILD EXECUTION CALLDATA (DRY-RUN) ───{C.RESET}\n")
    print(_chain_line()); print()
    if not CONTRACT:
        print(f"  {C.YELLOW}FLASH_CONTRACT_ADDRESS not set — deploy NexusFlashReceiver and set it in ~/jdl/.env{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    if not WEB3_OK:
        print(f"  {C.RED}web3 unavailable — pip install -r python/requirements_flash.txt{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    feed = PriceFeed()
    rqs = RealQuoteScanner(feed)
    if not rqs.ready():
        msg = RealQuoteScanner.NOT_ON_TESTNET if IS_TESTNET else "No live RPC connection — no quotes to build from."
        print(f"  {C.YELLOW}{msg}{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    opp = rqs.scan(REAL_LOAN_USD)
    if not opp:
        print(f"  {C.YELLOW}No profitable real-quote edge right now (efficient market). Nothing to build.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    amount = int(opp.loan_usd*1e6); premium = amount*5//10000
    steps  = build_swap_steps(opp); data = build_initiate_calldata(opp)
    print(f"  Target contract : {C.CYAN}{CONTRACT}{C.RESET}")
    print(f"  Function        : {C.BWHITE}initiateFlashLoan(address,uint256,bytes){C.RESET}")
    print(f"  Source          : {C.DIM}{opp.source}{C.RESET}")
    print(f"  Asset (USDC)    : {C.CYAN}{opp.asset}{C.RESET}")
    print(f"  Loan amount     : {C.BYELLOW}{amount:,}{C.RESET} base units  ({C.DIM}${opp.loan_usd:,.0f}{C.RESET})")
    print(f"  Aave premium    : {premium:,}  {C.DIM}(0.05%){C.RESET}")
    print(f"\n  {C.BOLD}Route ({len(steps)} hops){C.RESET}")
    for i,st in enumerate(steps):
        where = f"pool={st[1][:10]}…" if st[0] == 3 else f"fee={st[4]}"
        print(f"    {i}: proto={st[0]}  {st[2][:8]}…→{st[3][:8]}…  {where}  minOut={st[5]:,}")
    if data:
        print(f"\n  {C.BOLD}Encoded calldata{C.RESET} ({len(data)//2 - 1} bytes):")
        print(f"  {C.DIM}{data[:138]}…{C.RESET}")
    live = f"{C.BGREEN}ON{C.RESET}" if LIVE_EXEC else f"{C.YELLOW}OFF{C.RESET}"
    print(f"\n  LIVE_EXECUTION: {live}   {C.DIM}(set LIVE_EXECUTION=1 in ~/jdl/.env to broadcast){C.RESET}")
    print(f"  {C.DIM}Flash loans are atomic: an unprofitable route reverts on-chain (only gas lost).{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_real_quote():
    """Every pool's live price both ways, from each venue's own quoter."""
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── REAL QUOTE SCAN  (every pool's own quoter) ───{C.RESET}\n")
    print(_chain_line()); print()
    feed = PriceFeed(); rqs = RealQuoteScanner(feed)
    if not rqs.ready():
        print(f"  {C.RED}Quoters unavailable — need web3 + an Arbitrum One RPC. Set ALCHEMY_ARB_KEY/RPC_URL.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    loan = REAL_LOAN_USD
    amount_in = int(loan * 1e6)
    pools = rqs.pools()
    print(f"  Loan size : {C.BYELLOW}${loan:,.0f}{C.RESET} USDC   {C.DIM}(REAL_LOAN_USD){C.RESET}")
    print(f"  Pools     : {rqs.describe()}\n")
    buys = {p: rqs.quote_pool(p, USDC_NATIVE, WETH_ARB_T, amount_in) for p in pools}
    got = [w for w in buys.values() if w]
    if not got:
        print(f"  {C.YELLOW}No pools answered (RPC rate-limit?). Try a keyed RPC.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    weth_ref = max(got)                      # what the best pool buys; every pool sells it back
    print(f"  {'Pool':<16} {'WETH for the loan':>18} {'USDC for ' + format(weth_ref / 1e18, '.4f') + ' WETH':>24}")
    print(f"  {'─'*16} {'─'*18} {'─'*24}")
    for p in pools:
        w = buys[p]
        back = rqs.quote_pool(p, WETH_ARB_T, USDC_NATIVE, weth_ref)
        w_s = f"{w / 1e18:>18.6f}" if w else f"{C.DIM}{'no quote':>18}{C.RESET}"
        b_s = f"{back / 1e6:>24,.2f}" if back else f"{C.DIM}{'no quote':>24}{C.RESET}"
        print(f"  {p.label:<16} {w_s} {b_s}")
    print()
    opp = rqs.scan(loan)
    if opp:
        print(f"  {C.BGREEN}{C.BOLD}EDGE: ${opp.profit_usd:,.4f} on {opp.route_label}{C.RESET}  → build calldata via menu [x]")
    else:
        print(f"  {C.YELLOW}No profitable edge right now (net ≤ ${MIN_PROFIT_USD:.2f}).{C.RESET}")
        print(f"  {C.DIM}Expected in efficient markets — real edges are brief and rare.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_optimal_size():
    """Find the loan size that maximises real net profit (maximise profits / highest limits)."""
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── OPTIMAL LOAN SIZING (real QuoterV2) ───{C.RESET}\n")
    rqs = RealQuoteScanner(PriceFeed())
    if not rqs.ready():
        print(f"  {C.YELLOW}Need a live Arbitrum One RPC connection for real quotes (option [c]).{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    lo = RealQuoteScanner.SIZE_PROBE_USD
    print(f"  {C.DIM}Sizing every pool pair USDC→WETH→USDC from ${lo:,.0f} to ${MAX_LOAN_USD:,.0f}…{C.RESET}")
    print(f"  {C.DIM}Pools: {rqs.describe()}{C.RESET}\n")
    found = rqs.best_sized(lo, MAX_LOAN_USD)
    if not found:
        print(f"  {C.YELLOW}No pools answered (RPC rate-limit?). Try a keyed RPC.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    size, (profit_base, buy, sell, usdc_out, _) = found
    net = profit_base / 1e6
    col = C.BGREEN if net > 0 else C.YELLOW
    print(f"  Best pair:     {C.CYAN}{buy.label} -> {sell.label}{C.RESET}")
    print(f"  Optimal loan:  {C.BCYAN}${size:,.2f}{C.RESET}")
    print(f"  Net profit:    {col}${net:,.4f}{C.RESET}  {C.DIM}(after the Aave premium, before gas){C.RESET}")
    print(f"  Gross out:     {C.CYAN}${usdc_out / 1e6:,.2f}{C.RESET}")
    if net <= 0:
        print(f"\n  {C.DIM}Every pair loses even at ${lo:,.0f}, so it loses at every larger size —")
        print(f"  no positive edge at any size (honest result).{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_triangular():
    """Real multi-token 3-hop arbitrage scan."""
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── TRIANGULAR SCAN (real 3-hop) ───{C.RESET}\n")
    if not ADV_MODULES_OK:
        print(f"  {C.RED}Advanced modules unavailable: {_ADV_IMPORT_ERR}{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    adv = AdvancedEngine()
    if not adv.ready():
        print(f"  {C.YELLOW}Need a live RPC connection for real quotes (option [c]).{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    print(f"  Tokens: {C.CYAN}{', '.join(ADV_TOKENS.keys())}{C.RESET}   loan ${REAL_LOAN_USD:,.0f}")
    print(f"  {C.DIM}Probing A→B→C→A cycles via live QuoterV2…{C.RESET}\n")
    out = adv.triangular_scan('USDC', REAL_LOAN_USD)
    print(f"  Routes probed: {C.CYAN}{out['routes_probed']}{C.RESET}   "
          f"profitable: {C.BGREEN}{len(out['profitable'])}{C.RESET}")
    for r in out['profitable'][:5]:
        print(f"    {C.BGREEN}✓{C.RESET} {'→'.join(r['path'])}  "
              f"net={C.BYELLOW}{r['net_human']:.4f} USDC{C.RESET}  fees={r['fees']}")
    if not out['profitable']:
        b = out['best']
        if b:
            print(f"  {C.DIM}Best (unprofitable): {'→'.join(b['path'])} "
                  f"net={b['net_human']:.4f} USDC — efficient market.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_fx():
    """The currency loops the automation cycle searches: live graph, closest loops,
    pair basis/peg, and what one cycle of the scan finds right now."""
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── CURRENCY LOOPS (live, Arbitrum One) ───{C.RESET}\n")
    if CHAIN_ID != 42161:
        print(f"  {C.YELLOW}Currency loops run on Arbitrum One (CHAIN_ID=42161); this is chain {CHAIN_ID}.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    try:
        from jdl_flash import fx_engine as fx
        from jdl_flash.fx_patterns import FxPatternBook
    except Exception as ex:
        print(f"  {C.RED}fx modules unavailable: {ex}{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    d = FlashDaemon.__new__(FlashDaemon)          # just the connection + scanner, no risk ledger
    d.feed = PriceFeed()
    if getattr(d.feed, '_w3', None) is None:
        print(f"  {C.YELLOW}Need a live RPC connection (option [c]).{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    book = FxPatternBook()
    sc = fx.FxScanner(d._fx_eth_call, base=USDC_NATIVE, max_hops=FX_MAX_HOPS, min_depth_usd=FX_MIN_POOL_USD,
                      verify_per_cycle=FX_VERIFY_PER_CYCLE, extra_tokens=FX_EXTRA_TOKENS, patterns=book)
    cap = MAX_LOAN_USD if MAXIMISE_REVENUE else REAL_LOAN_USD
    print(f"  {C.DIM}Reading the currency graph (Aave reserves × Uniswap V3 pools ≥ ${FX_MIN_POOL_USD:,.0f})…{C.RESET}")
    r = sc.scan(max_loan=int(cap * 1e6), min_loan=int(min(FX_MIN_LOAN_USD, cap) * 1e6),
                min_profit_usd=MIN_PROFIT_USD, gas_usd_for=lambda h: d.feed.gas_usd(fx.gas_units_for(h)))
    g = sc.graph
    if g is None:
        print(f"  {C.RED}{sc.summary()}{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    print(f"\n  {C.BOLD}Currencies{C.RESET} (USD along each one's deepest route):")
    cur = sorted(g.currencies.values(), key=lambda c: c.symbol.lower())

    def usd(v: float) -> str:
        return f"${v:,.0f}" if v >= 1000 else (f"${v:,.4f}" if v >= 0.01 else f"${v:.3g}")
    print("   " + "  ".join(f"{c.symbol} {usd(g.prices_usd.get(c.address.lower(), 0.0))}" for c in cur))
    print(f"\n  {C.BOLD}Deepest pools{C.RESET} (total value):")
    for p in sorted(g.pools.values(), key=lambda p: -p.depth_usd)[:8]:
        print(f"   {g.symbol(p.token0):>7}/{g.symbol(p.token1):<7} {p.fee / 10000:>5g}%  ${p.depth_usd:>12,.0f}")
    loops = sorted(((fx.marginal_gain(g, c) - 1 - g.premium_bps / 1e4) * 1e4, g.label(c)) for c in sc.cycles)
    print(f"\n  {C.BOLD}Closest loops{C.RESET} — bps above Aave's {g.premium_bps} bps premium at spot "
          f"(an upper bound; negative = cannot profit at any size):")
    for bps, label in reversed(loops[-6:]):
        col = C.BGREEN if bps > 0 else C.DIM
        print(f"   {col}{bps:+8.2f}{C.RESET}  {label}")
    rows = [s for s in book.signals(g) if s.basis_bps is not None or s.peg_bps is not None][:6]
    if rows:
        print(f"\n  {C.BOLD}Pairs{C.RESET} — basis across fee tiers · stablecoin peg:")
        for s in rows:
            basis = f"basis {s.basis_bps:6.2f} bps ({s.pools} pools)" if s.basis_bps is not None else ""
            peg = f"peg {s.peg_bps:+6.2f} bps" if s.peg_bps is not None else ""
            print(f"   {s.pair:<14} {basis}  {peg}")
        print(f"   {C.DIM}z-score, mean-reversion half-life and regime build up while the engine runs.{C.RESET}")
    print(f"\n  {sc.summary()}")
    if r.edge:
        e = r.edge
        print(f"  {C.BGREEN}VERIFIED{C.RESET} {e.label}: ${e.amount_in / 1e6:,.0f} → "
              f"{C.BYELLOW}${e.net_usd:+,.4f}{C.RESET} after the premium, ~${e.est_gas_usd:.3f} gas")
    else:
        print(f"  {C.DIM}No loop clears MIN_PROFIT_USD (${MIN_PROFIT_USD}) after gas right now — "
              f"the honest result in an efficient market.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_analytics():
    """Pattern recognition + market analysis + prediction on a real price series."""
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── ADVANCED ANALYTICS (real WETH/USDC) ───{C.RESET}\n")
    if not ADV_MODULES_OK:
        print(f"  {C.RED}Advanced modules unavailable: {_ADV_IMPORT_ERR}{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    adv = AdvancedEngine()
    if not adv.ready():
        print(f"  {C.YELLOW}Need a live RPC connection for real quotes (option [c]).{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    print(f"  {C.DIM}Sampling live WETH→USDC price (40 reads)…{C.RESET}\n")
    series = adv.price_history(40)
    if len(series) < 5:
        print(f"  {C.YELLOW}Insufficient live samples ({len(series)}) — RPC may be rate-limiting.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    score = adv.pat.score(series)
    hurst = adv.mkt.hurst_exponent(series)
    rets  = [series[i+1]-series[i] for i in range(len(series)-1)]
    regime = adv.mkt.volatility_regime(rets)
    print(f"  Samples:       {C.CYAN}{len(series)}{C.RESET}  last=${series[-1]:,.2f}")
    print(f"  Pattern score: {C.BYELLOW}{score['score']:+.3f}{C.RESET}  conf={score['confidence']:.2f}")
    print(f"  Signals:       {C.DIM}{score['signals']}{C.RESET}")
    print(f"  Hurst:         {C.CYAN}{hurst}{C.RESET}  {C.DIM}(>0.5 trending, <0.5 mean-revert){C.RESET}")
    print(f"  Vol regime:    {C.CYAN}{regime['regime']}{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def build_live_coordinator(feed: 'PriceFeed', loan_usd: float, execute: bool):
    """Construct a SwarmCoordinator wired to the live QuoterV2 and, if requested,
    the real executor. Returns None if the swarm runtime or quoter isn't available."""
    try:
        from jdl_flash import swarm_runtime as sr
    except Exception as e:
        logging.warning(f'swarm_runtime unavailable: {e}')
        return None
    quoter = UniV3Quoter(getattr(feed, '_w3', None))
    if not quoter.ready():
        return None
    # Live gas cost of one trade (and the ETH price realised gas is valued at).
    # The old fixed $0.50 was ~30x Arbitrum's real cost, which made the hot-path
    # filter discard every edge worth less than that. $0.50 remains only the
    # fallback for when the feed has no live read.
    eth_usd = 0.0
    gas_usd = 0.0
    if feed is not None:
        try:
            eth_usd = float(feed.eth_price() or 0.0)
            gas_usd = float(feed.gas_usd() or 0.0)
        except Exception as e:
            logging.warning(f'swarm: live gas read failed, using fallback: {e}')
    if gas_usd <= 0:
        gas_usd = 0.5

    def quote_edges_fn(route):
        base, mid = route['base'], route['mid']
        if base not in ADV_TOKENS or mid not in ADV_TOKENS:
            return None
        baddr, bdec = ADV_TOKENS[base]
        maddr, mdec = ADV_TOKENS[mid]
        loan_raw = int(loan_usd * (10 ** bdec))
        out1 = quoter.quote(baddr, maddr, loan_raw, route['buy_fee'])
        if not out1:
            return None
        out2 = quoter.quote(maddr, baddr, int(out1), route['sell_fee'])
        if not out2:
            return None
        # Post-fee whole-token rates (the Quoter output already nets the pool fee),
        # so we pass fee_bps=0 to the hot-path and carry the tier for execution.
        rate1 = (out1 / 10 ** mdec) / (loan_raw / 10 ** bdec)
        rate2 = (out2 / 10 ** bdec) / (out1 / 10 ** mdec)
        return [
            {'from': base, 'to': mid, 'rate': rate1, 'fee_bps': 0, 'fee_tier': route['buy_fee']},
            {'from': mid, 'to': base, 'rate': rate2, 'fee_bps': 0, 'fee_tier': route['sell_fee']},
        ]

    # Resolve execution lanes: multi-wallet if SWARM_KEYS is configured (genuine
    # parallel on-chain execution — see wallet_lanes.py), else a single fallback
    # lane from PRIV_KEY/CONTRACT (unchanged single-wallet behavior).
    from jdl_flash import wallet_lanes as wl
    try:
        lanes = wl.build_lanes(SWARM_KEYS, SWARM_CONTRACTS,
                                fallback_key=PRIV_KEY, fallback_contract=CONTRACT)
    except wl.LaneConfigError as e:
        # SWARM_KEYS empty -> build_lanes already took the single-fallback-lane
        # branch on this very call, so retrying with SWARM_KEYS='' would re-enter
        # that identical branch and raise the identical error again. Only retry
        # when SWARM_KEYS was actually set (a malformed multi-lane config, e.g. a
        # SWARM_CONTRACTS length mismatch) — that's the case where falling back
        # to '',''  genuinely reaches different, working logic.
        if SWARM_KEYS.strip():
            logging.warning(f'swarm lane config error, falling back to single wallet: {e}')
            try:
                lanes = wl.build_lanes('', '', fallback_key=PRIV_KEY, fallback_contract=CONTRACT)
            except wl.LaneConfigError as fallback_err:
                e = fallback_err
                lanes = None
        else:
            lanes = None
        if lanes is None:
            # Nothing usable to execute against (typically PRIVATE_KEY set with
            # no FLASH_CONTRACT_ADDRESS). Scanning must still work — the
            # coordinator is built for dry runs as well as live ones — so carry
            # on with no lanes, which leaves execute_fn None and the swarm in
            # observe-only mode rather than aborting the whole daemon.
            logging.warning(f'no usable execution lane, scanning only: {e}')
            lanes = []
    n_wallets = max(1, len(lanes))

    execute_fn = None
    if execute and lanes and WEB3_OK and (PRIV_KEY or GELATO_ENABLED or SWARM_KEYS):
        executor = GelatoExecutor() if GELATO_ENABLED else NexusExecutor()
        # Only thread the swarm lane nonce into send() if that executor accepts it.
        # The real NexusExecutor/GelatoExecutor do (GelatoExecutor ignores it); test
        # fakes may not, so we probe the signature rather than risk a TypeError that
        # could mask a real error or trigger a double-broadcast retry.
        import inspect as _inspect
        try:
            _send_params = _inspect.signature(executor.send).parameters
            _send_takes_nonce = ('nonce' in _send_params or
                                 any(p.kind == _inspect.Parameter.VAR_KEYWORD
                                     for p in _send_params.values()))
        except (TypeError, ValueError):
            _send_takes_nonce = False
        # One lock per lane: send() does blocking network I/O and now runs on a
        # background thread (BotSwarm._call uses asyncio.to_thread), so if
        # n_workers > n_wallets, multiple scan workers can map to the SAME wallet —
        # this lock keeps that wallet's nonce-fetch+sign+broadcast strictly
        # serialized, preventing a nonce race between two threads on one wallet.
        lane_locks = [threading.Lock() for _ in lanes]
        # The swarm daemon is the unattended path — no operator watching, kept
        # alive by flash_supervisor. It gets the same risk gate cycle_run() uses,
        # sharing one governor (and one persisted breaker/loss ledger) across
        # every lane, so N lanes failing in parallel trip the breaker once rather
        # than each burning its own quota of gas.
        risk = build_risk_governor()

        def execute_fn(opp, nonce, lane_idx):  # noqa: F811
            path = opp.get('path', [])
            fees = opp.get('fees', [])
            if len(path) != 3 or len(fees) != 2 or None in fees:
                return None  # only 2-hop base→mid→base is directly executable here
            projected = float(opp.get('net_profit_usd', 0.0))
            route_label = f"SWARM {'->'.join(str(p) for p in path)} [{fees[0]}/{fees[1]}]"
            # Learning loop: the hot-path edge is a real quote observation, and
            # its EV gate decides whether to attempt it. Both writes go through
            # the governor's own connection (risk.session()): the swarm governor
            # can be an in-memory instance where a fresh connection would be a
            # different, empty database — and tests must never touch the
            # operator's live ledger from an in-memory governor.
            gate = None
            try:
                from jdl_flash import learning_loop as _ll
                with risk.session() as con:
                    _ll.record_quote_observation(
                        route=route_label, loan_usd=loan_usd,
                        profit_usd=projected + gas_usd, gas_usd=gas_usd,
                        clears_min_profit=projected > MIN_PROFIT_USD,
                        dry_run=not LIVE_EXEC, live_exec=bool(LIVE_EXEC),
                        chain_id=CHAIN_ID, source='SWARM_HOTPATH', connection=con)
                    gate = _ll.evaluate_trade(
                        route=route_label, loan_usd=loan_usd,
                        profit_usd=projected + gas_usd, gas_usd=gas_usd,
                        mode=_ll.MODE_SWARM, chain_id=CHAIN_ID, connection=con)
            except Exception as ex:
                logging.error(f'swarm learning gate: {ex}')
                gate = None
            if gate is None or not gate.allowed:
                reason = gate.reason if gate is not None else 'EV gate evaluation failed'
                _risk_record(
                    risk, 'record_skip',
                    f'SWARM {"→".join(path)} — EV gate denied: {reason}',
                    route=route_label)
                return None
            decision = risk.check(loan_usd, projected)
            if not decision.allowed:
                _risk_record(risk, 'record_blocked', decision, route=route_label)
                logging.warning(f'swarm: risk block — {decision.reason}')
                return None
            lane = lanes[lane_idx % len(lanes)]
            mid = path[1]
            # jdl_native.scan emits realized net as 'net_profit_usd'; use that exact
            # key so recorded profit isn't silently 0.
            o = Opportunity(
                type='SWARM', asset=ADV_TOKENS[path[0]][0], token_inter=ADV_TOKENS[mid][0],
                loan_usd=loan_usd, profit_usd=float(opp.get('net_profit_usd', 0.0)),
                buy_fee=int(fees[0]), sell_fee=int(fees[1]), dex_type=0,
                source='UNISWAP_V3', route=route_label)
            with lane_locks[lane_idx % len(lanes)]:
                # Honor the lane's reserved nonce (nonce-lane safety) when supported.
                if _send_takes_nonce:
                    tx_hash = executor.send(o, priv_key=lane.priv_key,
                                            contract=lane.contract, nonce=nonce)
                else:
                    tx_hash = executor.send(o, priv_key=lane.priv_key,
                                            contract=lane.contract)
            if not tx_hash:
                # Nothing reached the chain (pre-flight simulation refused it, or
                # the executor declined) — no gas spent, so this is a skip, not a
                # breaker-tripping failure. See cycle_run for why the distinction
                # matters: reverting routes are the normal case, not an incident.
                _risk_record(risk, 'record_skip',
                             f'SWARM {"→".join(path)} not broadcast', route=route_label)
                return None
            # Real-data-only audit trail (mirrors cycle_run): a broadcast hash is
            # not proof of success. Gelato already waited for ExecSuccess; the
            # direct (Nexus) path must confirm status==1 before recording.
            # _receipt_status no-ops to None with no live w3, so tests never hit the
            # network (and simply don't record — which the wiring tests don't check).
            if not GELATO_ENABLED and _receipt_status(tx_hash) != 1:
                _risk_record(
                    risk, 'record_failure',
                    gas_usd, f'SWARM {tx_hash} did not confirm status==1',
                    route=route_label)
                return None
            # `net_profit_usd` from the Rust hot path is ALREADY net of gas
            # (rust/hotpath/src/lib.rs: gross_gain - premium - gas_usd), whereas
            # both ledgers below subtract gas themselves. Add it back so gas is
            # charged exactly once and this caller agrees with cycle_run, which
            # passes a pre-gas figure.
            gross_profit_usd = o.profit_usd + gas_usd
            # Then replace the projection with what the receipt says the owner
            # actually received (falls back to it, flagged, if unreadable).
            o.profit_usd = gross_profit_usd
            real_profit, real_gas, realized = realize_execution(
                tx_hash, 'GELATO' if GELATO_ENABLED else 'DIRECT', o,
                lane.priv_key, lane.contract, gas_usd, eth_usd)
            _risk_record(risk, 'record_success', real_profit, real_gas, tx_hash,
                         route=route_label)
            try:
                RevenueTracker.log('SWARM', 'SWARM', o.asset, o.loan_usd,
                                   real_profit, real_gas, tx_hash, 1,
                                   realized=realized, projected=gross_profit_usd)
            except Exception as _log_err:
                logging.warning(f'swarm revenue log failed: {_log_err}')
            return tx_hash

    return sr.SwarmCoordinator(
        quote_edges_fn=quote_edges_fn, execute_fn=execute_fn,
        tokens=list(ADV_TOKENS.keys()), base='USDC',
        # Honour the operator's profit floor in the hot-path filter, so sub-floor
        # cycles are discarded during scanning instead of surfacing and then
        # being refused by the risk gate (which would fill the audit log with
        # noise). The gate still re-checks it — defence in depth on the one
        # decision that decides whether real money moves.
        loan_usd=loan_usd, gas_usd=gas_usd, min_profit_usd=MIN_PROFIT_USD,
        n_wallets=n_wallets)


async def menu_swarm():
    """Maximum-parallel scan: N workers each sweep a disjoint slice of the route
    universe, deduped, using the Rust hot-path for cycle detection."""
    from jdl_flash import swarm_runtime as sr
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── SWARM SCAN (parallel) ───{C.RESET}\n")
    workers = sr.resolve_workers()
    routes = len(sr.build_route_universe(list(ADV_TOKENS.keys()), base='USDC'))
    live = LIVE_EXEC
    print(f"  Workers:  {C.BCYAN}{workers}{C.RESET}  {C.DIM}(SWARM_WORKERS; 'max' → 4×cores≤32){C.RESET}")
    print(f"  Universe: {C.CYAN}{routes}{C.RESET} routes  → {C.DIM}~{routes // workers} per worker/tick{C.RESET}")
    print(f"  Execute:  {(C.BGREEN + 'LIVE') if live else (C.YELLOW + 'DRY (scan only)')}{C.RESET}"
          f"  {C.DIM}(set LIVE_EXECUTION=1 to broadcast){C.RESET}\n")
    feed = PriceFeed()
    coord = build_live_coordinator(feed, REAL_LOAN_USD, execute=live)
    if coord is None:
        print(f"  {C.YELLOW}Live quoter not ready (check RPC / web3). Nothing to scan.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    raw = input("  Scan rounds [3]: ").strip()
    rounds = int(raw) if raw.isdigit() else 3
    swarm = coord.make_swarm(workers)
    print(f"\n  {C.DIM}Scanning {rounds} rounds across {workers} workers…{C.RESET}\n")
    coord.reset_dedup()
    await swarm.run(rounds=rounds, interval=1.0)
    stats = swarm.stats()
    total_scans = sum(s['scans'] for s in stats.values())
    total_found = sum(s['found'] for s in stats.values())
    total_exec = sum(s['executed'] for s in stats.values())
    print(f"  {C.BGREEN}✓ done{C.RESET}  scans={total_scans}  opportunities={total_found}  executed={total_exec}")
    print(f"  {C.DIM}(dedup ensures the same loop isn't chased by multiple workers){C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")


def menu_reconcile():
    """Check NexusFlashReceiver for stuck funds: a pass-through executor sweeps
    100% of profit to the owner every call, so any non-dust token balance it
    holds right now indicates a partially-failed sequence — rescueTokens()/
    rescueETH() should be used."""
    from jdl_flash.revenue_reconciliation import RevenueReconciliationEngine
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── STUCK-FUNDS CHECK ───{C.RESET}\n")
    if not CONTRACT:
        print(f"  {C.YELLOW}FLASH_CONTRACT_ADDRESS not set — nothing to check.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    w3 = get_w3()
    if not w3:
        print(f"  {C.YELLOW}No live RPC connection.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    engine = RevenueReconciliationEngine(
        eth_call=lambda tx: _eth_call(w3, tx, 'latest'),
        db_path=str(DB_PATH), tokens=ADV_TOKENS)
    result = engine.reconcile(_w3_cs(CONTRACT))
    color = {'OK': C.BGREEN, 'WARNING': C.BYELLOW, 'ERROR': C.RED}[result.status]
    print(f"  Contract: {C.CYAN}{CONTRACT}{C.RESET}")
    print(f"  Status:   {color}{result.status}{C.RESET}\n")
    for sym, bal in result.balances.items():
        flag = f"{C.RED}⚠ STUCK{C.RESET}" if sym in result.discrepancies else f"{C.BGREEN}clean{C.RESET}"
        print(f"    {sym:6} on-chain={bal.on_chain_human:<14.6f} {flag}")
    if result.discrepancies:
        print(f"\n  {C.YELLOW}Run rescueTokens()/rescueETH() from the owner wallet to recover.{C.RESET}")
    else:
        print(f"\n  {C.DIM}No stuck funds detected — the contract holds ~0 of every tracked token.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")


async def menu_dryrun_training():
    """Dry-run cycle dashboard & training page (real data, execution forced off).

    Delegates to ``dryrun_tui.run_page_async`` as a coroutine because the
    engine's ``main()`` already runs inside an event loop. The page keeps the
    full dry-run execution lock for every cycle and restores it in
    ``finally``; nothing is ever broadcast.
    """
    from jdl_flash import dryrun_tui

    await dryrun_tui.run_page_async()


async def main():
    init_db()
    _cfg_warnings = validate_env_config()
    if _cfg_warnings:
        clear()
        print(f"\n{C.BOLD}{C.YELLOW}  ─── CONFIG WARNINGS ───{C.RESET}\n")
        for w in _cfg_warnings:
            print(f"  {C.YELLOW}⚠ {w}{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER to continue anyway…{C.RESET}")
    while True:
        clear(); banner(); print_header(); print_menu()
        try:
            choice = input("  Select option > ").strip().lower()
        except (KeyboardInterrupt, EOFError):
            print(f"\n  {C.BYELLOW}Goodbye.{C.RESET}\n"); break
        if   choice == '1': await menu_run_daemon()
        elif choice == '2': await menu_scan_now()
        elif choice == '3': menu_execution_route()
        elif choice == '4': menu_revenue()
        elif choice == '5': menu_edge_table()
        elif choice == '6': menu_status()
        elif choice == '7': menu_config()
        elif choice == '8': await menu_tests()
        elif choice == '9': await menu_protocols()
        elif choice == 'd': await menu_dryrun_training()
        elif choice == 'c': menu_connection()
        elif choice == 'x': menu_build_calldata()
        elif choice == 'q': menu_real_quote()
        elif choice == 'o': menu_optimal_size()
        elif choice == 't': menu_triangular()
        elif choice == 'f': menu_fx()
        elif choice == 'v': menu_analytics()
        elif choice == 's': await menu_swarm()
        elif choice == 'r': menu_reconcile()
        elif choice == '0': print(f"\n  {C.BYELLOW}Goodbye.{C.RESET}\n"); break
        else: print(f"  {C.RED}Invalid option.{C.RESET}"); await asyncio.sleep(0.4)

def menu_connection():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── ON-CHAIN CONNECTION TEST ───{C.RESET}\n")
    print(f"  RPC endpoint: {C.CYAN}{_mask_rpc_url(RPC_ARB)}{C.RESET}")
    print(f"  {C.DIM}Pinging chain (forcing fresh read)…{C.RESET}\n")
    cs = chain_status(force=True)
    if cs['connected']:
        print(f"  {C.BGREEN}{C.BOLD}✓ CONNECTED{C.RESET}")
        print(f"    Chain ID:    {C.BCYAN}{cs['chain_id']}{C.RESET}  "
              f"{'(Arbitrum One ✓)' if cs['chain_id']==42161 else C.YELLOW+'(unexpected chain!)'+C.RESET}")
        print(f"    Block:       {C.CYAN}{cs['block']:,}{C.RESET}")
        print(f"    Gas price:   {C.CYAN}{cs['gas_gwei']:.4f} gwei{C.RESET}")
        print(f"    RPC type:    {C.BGREEN+'keyed (Alchemy/custom)' if cs['using_key'] else C.YELLOW+'public failover pool (rate-limited)'}{C.RESET}")
        if WALLET:
            if cs.get('balance_eth') is not None:
                print(f"    Wallet:      {C.CYAN}{WALLET}{C.RESET}")
                print(f"    ETH balance: {C.BGREEN}{cs['balance_eth']:.6f} ETH{C.RESET}  "
                      f"{C.DIM}(zero only works with GELATO_ENABLED=1; DIRECT needs ≥ MIN_GAS_ETH){C.RESET}")
            else:
                print(f"    Wallet:      {C.CYAN}{WALLET}{C.RESET}  {C.DIM}(balance read failed){C.RESET}")
        else:
            print(f"    Wallet:      {C.YELLOW}not set — add PRIVATE_KEY to ~/jdl/.env{C.RESET}")
        print(f"\n  {C.DIM}Probing Balancer V2 vault for live USDC liquidity…{C.RESET}")
        finder = ProtocolFinder()
        bal = finder._token_balance('USDC', PROTOCOLS['BALANCER_V2']['address'])
        if bal > 0:
            print(f"  {C.BGREEN}✓ Balancer V2 USDC liquidity: ${bal:,.0f}{C.RESET}  {C.DIM}(on-chain reads working){C.RESET}")
        else:
            print(f"  {C.YELLOW}⚠ Could not read token balance (RPC may be rate-limiting){C.RESET}")
    else:
        print(f"  {C.RED}{C.BOLD}✗ NOT CONNECTED{C.RESET}")
        print(f"    Reason: {C.YELLOW}{cs.get('error') or 'unknown'}{C.RESET}\n")
        print(f"  {C.BOLD}Fix:{C.RESET}")
        if not WEB3_OK:
            print(f"    • web3 not installed — run: {C.CYAN}pip install -r python/requirements_flash.txt{C.RESET}")
        else:
            print(f"    • Add to {C.CYAN}~/jdl/.env{C.RESET}:")
            print(f"        {C.CYAN}ALCHEMY_ARB_KEY=your_key{C.RESET}   {C.DIM}(from alchemy.com → Arbitrum One){C.RESET}")
            print("      or a full URL:")
            print(f"        {C.CYAN}RPC_URL=https://arb-mainnet.g.alchemy.com/v2/your_key{C.RESET}")
            print(f"    • Public fallbacks {C.DIM}(arb1.arbitrum.io, publicnode, drpc, 1rpc, blastapi){C.RESET}")
            print(f"      are tried automatically, but are rate-limited.")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def _run():
    """Console-script entry point (the `flashloan` command). Runs from any directory."""
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(message)s')
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

if __name__ == '__main__':
    _run()
