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
import math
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
from dataclasses import asdict as _dataclass_asdict, dataclass, replace as _dataclass_replace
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
        from jdl_flash.sent_trades import wait_for_receipt
        return wait_for_receipt(w3, tx_hash, timeout)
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
from jdl_flash import sent_trades
from jdl_flash import venues
from jdl_flash.chain_configs import get_chain_config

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
# get_w3() pools all of them and moves a request on when one fails, so one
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
MAX_LOAN_USD     = env_float('MAX_LOAN_USD', default=5_000_000.0, minimum=0.0)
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
_LIQ_MODE       = 1  # NexusFlashReceiver.LIQUIDATION_MODE (first params word)
_QUOTE_SELECTOR = bytes.fromhex('c6a5026a')  # quoteExactInputSingle((address,address,uint256,uint24,uint160))
def _abi_w_uint(n) -> bytes: return int(n).to_bytes(32, 'big')
def _abi_w_addr(a) -> bytes: return bytes(12) + bytes.fromhex(_w3_cs(a)[2:])
def _abi_w_b32(b)  -> bytes: return b if len(b) == 32 else b.rjust(32, b'\x00')

ZERO_ADDR  = '0x0000000000000000000000000000000000000000'
# ArbitrageLib.SwapStep field order (MUST match contracts/ArbitrageLib.sol):
#   protocol, pool, tokenIn, tokenOut, fee, minAmountOut, curveIndexIn, curveIndexOut, balancerPoolId
_STEP_TUPLE = '(uint8,address,address,address,uint24,uint256,uint8,uint8,bytes32)'

REAL_LOAN_USD   = env_float('REAL_LOAN_USD', default=10_000.0, minimum=0.0)

# Simulated USD bankroll for dry-run paper trades. The persistent paper account
# (paper_account.py) starts here, every dry-run trade's notional is capped by
# its current balance, and approved simulated net P&L is booked back to it.
# Paper-only capital: never a wallet balance, never broadcast, never realized.
PAPER_STARTING_BALANCE_USD = env_float(
    'PAPER_BALANCE_USD', 'PAPER_STARTING_BALANCE_USD',
    default=100_000.0, minimum=0.0)
MIN_LOAN_USD = env_float('MIN_LOAN_USD', 'PAPER_MIN_LOAN_USD',
    default=10_000.0, minimum=0.0)

# ── Real data only ──────────────────────────────────────────────────────────
# Every opportunity comes from live on-chain quotes; there is no simulated
# scanner on any network. The scan routes are Arbitrum One pools (QuoterV2 and
# the token addresses below), so on Arbitrum Sepolia (chainId 421614 — the
# Arbitrum testnet, not Ethereum Sepolia's 11155111) the scanner reports that
# rather than quoting addresses that hold no code there. Real Sepolia flash
# loans run through `jdl testnet-flash` (docs/SEPOLIA_DRYRUN.md).
SEPOLIA_CHAIN_ID = 421614
# Dry-run paper trades are ALWAYS priced against live Arbitrum One mainnet
# pools (QuoterV2), independent of the configured CHAIN_ID and with no
# deployed receiver required: the result is what the trade would have returned
# if executed on mainnet. It is explicitly simulated and never broadcast.
PAPER_MAINNET_CHAIN_ID = 42161

# EVM chains compatible with this architecture (Aave V3 flash loan + EVM receiver + V3-style DEX quoting).
# "Scan-ready" here means chain metadata is real/canonical; actual scanning also requires RPC, venue/pool
# discovery, token map, and (for live execution) a deployed receiver. Profit is never guaranteed.
EVM_CHAIN_CONFIGS = {
    1:      {"name": "Ethereum",      "aave_v3_pool": "0x87870Bca3F3fD6335C3F4ce8392D69350B4fA4E2", "tier": "high_liquidity"},
    42161:  {"name": "Arbitrum One",  "aave_v3_pool": "0x794a61358D6845594F94dc1DB02A252b5b4814aD", "tier": "high_liquidity"},
    8453:   {"name": "Base",          "aave_v3_pool": "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5", "tier": "high_liquidity"},
    10:     {"name": "Optimism",      "aave_v3_pool": "0x794a61358D6845594F94dc1DB02A252b5b4814aD", "tier": "high_liquidity"},
    137:    {"name": "Polygon",       "aave_v3_pool": "0x794a61358D6845594F94dc1DB02A252b5b4814aD", "tier": "high_liquidity"},
    43114:  {"name": "Avalanche",     "aave_v3_pool": "0x794a61358D6845594F94dc1DB02A252b5b4814aD", "tier": "high_liquidity"},
    56:     {"name": "BNB Chain",     "aave_v3_pool": "0x6807dc923806fE8Fd134338EABCA509979a7e0cB", "tier": "high_liquidity"},
}

def supported_evm_chains() -> dict:
    """Return configured EVM chain metadata (canonical Aave V3 pool addresses)."""
    return {cid: dict(cfg) for cid, cfg in EVM_CHAIN_CONFIGS.items()}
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
_W3_LOCK      = threading.Lock() # one pool, however many swarm threads ask first
ACTIVE_RPC    = RPC_ARB          # the endpoint actually serving requests
_PAPER_W3_SINGLETON = None       # Arbitrum One mainnet connection for paper pricing
def _connect_pool(endpoints, chain_id: int, on_active=None):
    """A Web3 over every endpoint that answers on `chain_id`, or None (rpc_pool)."""
    from jdl_flash.rpc_pool import connect_pool
    pool = connect_pool(endpoints, chain_id, on_active=on_active)
    if pool is None:
        return None
    w3 = Web3(pool)
    _inject_poa(w3)
    # web3's 'validation' layer asks for eth_chainId before every eth_call, which
    # doubles each quote's latency. The pool has already checked the chain, and
    # signed transactions carry their own chainId.
    try:
        w3.middleware_onion.remove('validation')
    except Exception:
        pass
    return w3


def _set_active_rpc(url: str) -> None:
    global ACTIVE_RPC
    w3 = _W3_SINGLETON
    if w3 is not None and url in w3.provider.urls:      # not a pool since replaced
        ACTIVE_RPC = url


def get_w3():
    """The engine's connection: all RPC_ENDPOINTS that answer on CHAIN_ID, pooled.
    A provider being down, slow or rate-limited moves the request to the next one
    instead of taking the engine offline. None when no endpoint answers."""
    global _W3_SINGLETON
    if not WEB3_OK:
        return None
    with _W3_LOCK:
        if _W3_SINGLETON is None:
            w3 = _connect_pool(RPC_ENDPOINTS, CHAIN_ID, _set_active_rpc)
            if w3 is not None:
                _W3_SINGLETON = w3
                _set_active_rpc(w3.provider.active_url)
        return _W3_SINGLETON

def reset_w3():
    """Drop the cached connection so the next get_w3() re-runs failover. Call
    after repeated RPC errors to fail over to the next endpoint at runtime."""
    global _W3_SINGLETON
    _W3_SINGLETON = None


def paper_mainnet_rpc_endpoints(env=None) -> list:
    """RPC endpoints for dry-run paper pricing on Arbitrum One mainnet (42161).

    Always resolves the shared endpoint rules with CHAIN_ID overridden to 42161,
    even when the process is configured for Arbitrum Sepolia: paper trades must
    see real mainnet pools. Sepolia endpoints (the public Sepolia pool or an
    explicit RPC_URL_SEPOLIA) are dropped as an extra guard; get_paper_w3() also
    requires the connected chainId to report 42161.
    """
    from jdl_flash.rpc_endpoints import build_rpc_endpoints, PUBLIC_ARB_SEPOLIA_RPCS
    source = dict(os.environ if env is None else env)
    sepolia = set(PUBLIC_ARB_SEPOLIA_RPCS)
    configured_sep = source.get('RPC_URL_SEPOLIA', '')
    if isinstance(configured_sep, str) and configured_sep.strip():
        sepolia.add(configured_sep.strip())
    source['CHAIN_ID'] = str(PAPER_MAINNET_CHAIN_ID)
    return [ep for ep in build_rpc_endpoints(source) if ep not in sepolia]


def get_paper_w3():
    """Connect to an Arbitrum One (42161) RPC for dry-run paper pricing.

    Uses the same failover/verification discipline as get_w3() but ignores the
    configured CHAIN_ID and accepts only an endpoint that reports chainId
    42161. Returns None when no mainnet endpoint answers (caller reports OFFLINE
    rather than fabricating prices).
    """
    global _PAPER_W3_SINGLETON
    if not WEB3_OK:
        return None
    with _W3_LOCK:
        if _PAPER_W3_SINGLETON is None:
            _PAPER_W3_SINGLETON = _connect_pool(
                paper_mainnet_rpc_endpoints(), PAPER_MAINNET_CHAIN_ID)
        return _PAPER_W3_SINGLETON


def reset_paper_w3():
    """Drop the cached paper-mainnet connection so the next get_paper_w3() re-runs failover."""
    global _PAPER_W3_SINGLETON
    _PAPER_W3_SINGLETON = None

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
        (False); `projected` is the quote-time profit, kept for comparison.
        Returns the net, or None if this trade had already been booked."""
        net = profit - gas_cost
        booked = sent_trades.book(
            DB_PATH, tx_hash,
            'INSERT INTO executions(ts,strategy,gas_method,asset,loan_usd,profit_usd,gas_cost_usd,'
            'net_usd,tx_hash,success,realized,projected_usd) '
            'VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (time.time(),strategy,gas_m,asset,loan,profit,gas_cost,net,tx_hash,success,
             1 if realized else 0, profit if projected is None else projected)
        )
        return net if booked else None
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
_UNSET = object()


class PriceFeed:
    WETH_USDC_POOL = '0xC6962004f452bE9203591991D15f6b388e09E8D0'
    def __init__(self, w3=_UNSET, chain_id: Optional[int] = None):
        self.kf = KalmanPrice()
        # Real-data-only: 0.0 means "no real read yet" (never a fabricated price).
        # Display layers must check `online` and show "unavailable" rather than 0.
        self._eth: float = 0.0
        self._gas: float = 0.0
        self._eth_at = self._gas_at = float('-inf')      # time.monotonic() of each read
        self.online: bool = False
        # Default construction connects to the configured chain. An explicit
        # w3 (including None) lets the paper market pin an Arbitrum One
        # connection (or an explicitly offline feed) without calling get_w3().
        self._w3 = get_w3() if w3 is _UNSET else w3
        self.chain_id: int = int(CHAIN_ID if chain_id is None else chain_id)

    def eth_price(self) -> float:
        """Real ETH/USDC from the live Uniswap V3 pool. 0.0 if no real read (offline)."""
        if self._w3:
            try:
                abi = '[{"inputs":[],"name":"slot0","outputs":[{"type":"uint160","name":"sqrtPriceX96"},{"type":"int24","name":"tick"},{"type":"uint16"},{"type":"uint16"},{"type":"uint16"},{"type":"uint8"},{"type":"bool"}],"stateMutability":"view","type":"function"}]'
                pool = self._w3.eth.contract(address=_w3_cs(self.WETH_USDC_POOL), abi=json.loads(abi))
                s0   = pool.functions.slot0().call()
                raw  = (s0[0]/(2**96))**2 * 1e12
                self._eth = self.kf.update(raw)
                self._eth_at = time.monotonic()
                self.online = True
            except Exception:
                pass
        return self._eth

    def gas_gwei(self) -> float:
        """Real gas price (gwei). 0.0 if no real read (offline)."""
        if self._w3:
            try:
                self._gas = _gas_p(self._w3)/1e9
                self._gas_at = time.monotonic()
                self.online = True
            except Exception: pass
        return self._gas

    REUSE_SEC = 2.0        # gas_usd() reuses prices read this recently (one cycle)

    def gas_usd(self, gas_units=500_000) -> float:
        oldest = time.monotonic() - self.REUSE_SEC
        eth = self._eth if self._eth_at >= oldest else self.eth_price()
        if not eth:        # no real price → no fabricated gas cost
            return 0.0
        gas = self._gas if self._gas_at >= oldest else self.gas_gwei()
        return gas * gas_units * 1e-9 * eth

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
    # Explicit SwapStep tuples for split-routed multi-pool fills (water-filling).
    # When set, build_swap_steps uses these verbatim instead of the two-leg or
    # path-derived steps; the last step still carries the repayment floor.
    swap_steps:      Tuple[tuple, ...] = ()

    @property
    def route_label(self) -> str:
        return self.route or f'{self.buy_fee}->{self.sell_fee}'

# ─────────────────────────────────────────────
#  REAL UNISWAP V3 QUOTER  (live on-chain prices)
# ─────────────────────────────────────────────
class UniV3Quoter:
    """Uniswap V3 QuoterV2.quoteExactInputSingle via a raw eth_call with hand-rolled
    calldata — avoids eth-abi tuple encoding (broken under web3 5 on Python 3.11+)."""
    def __init__(self, w3=_UNSET):
        # An explicit w3 (including None) is used as-is so an explicitly
        # offline paper feed never silently connects through get_w3().
        self._w3 = get_w3() if w3 is _UNSET else w3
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

    def __init__(self, feed: 'PriceFeed', pools=None, contract: Optional[str] = None,
                 chain_id: Optional[int] = None, base_token: Optional[str] = None,
                 inter_token: Optional[str] = None, base_decimals: Optional[int] = None,
                 venues=None, premium_bps: int = 5, pair_tag: str = ''):
        self.feed   = feed
        self.quoter = UniV3Quoter(feed._w3)
        self._pools = list(pools) if pools is not None else None
        # Chain-specific V3 venues (None = the Arbitrum default VENUES list).
        self._venues = list(venues) if venues is not None else None
        # Aave V3 flash premium actually charged by this chain's Pool (verified
        # on-chain; 5 bps on every currently configured chain).
        self._premium_bps = int(premium_bps) if isinstance(premium_bps, (int, float)) and premium_bps >= 0 else 5
        # Optional pair label (e.g. 'USDC/USDT') keeps learning/gap history
        # distinct when several intermediate assets share venue/fee labels.
        self.pair_tag = str(pair_tag or '')
        self._contract = CONTRACT if contract is None else contract
        if chain_id is None:
            chain_id = getattr(feed, 'chain_id', None)
        if not isinstance(chain_id, int) or isinstance(chain_id, bool) or chain_id <= 0:
            chain_id = CHAIN_ID
        self.chain_id: int = int(chain_id)
        # Chain-configurable tokens/decimals (Arbitrum USDC/WETH defaults for
        # unknown chains preserve the original behaviour).
        cc = get_chain_config(self.chain_id)
        self.base_token = base_token or (cc.usd_stable if cc else None) or USDC_NATIVE
        self.inter_token = inter_token or (cc.wrapped_native if cc else None) or WETH_ARB_T
        bd = cc.usd_stable_decimals if (base_decimals is None and cc) else base_decimals
        self.base_decimals = int(bd) if isinstance(bd, (int, float)) and bd > 0 else 6
        self._base_unit = 10 ** self.base_decimals
        self._direct: Optional[bool] = None
        # The last real round-trip quote this scanner priced (even when below
        # MIN_PROFIT_USD, when no Opportunity is returned). Cleared at the start
        # of every scan so a dry-run cycle never reports a stale quote.
        self.last_quote: Optional[dict] = None
        self.last_route_dual: Optional[dict] = None
        # Forced by a dry-run cycle: observations are then recorded as
        # dry_run=1/live_exec=0 even if the process LIVE_EXEC flag was true.
        self.force_dry_run: bool = False

    def ready(self) -> bool:
        return self.chain_id in EVM_CHAIN_CONFIGS and self.quoter.ready()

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
                lambda tx: w3.eth.call(tx), self.base_token, self.inter_token,
                liquidity_token=self.base_token, min_liquidity_raw=int(self.MIN_POOL_USDC * self._base_unit),
                venues=self._venues if self._venues is not None else venues.VENUES)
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

    _ARB_BLOCK = ('0x' + '0' * 38 + '64', bytes.fromhex('a3b1b31d'))   # ArbSys.arbBlockNumber()

    def quote_pools(self, asks, block=None):
        """Quotes for [(pool, token_in, token_out, amount_in)] in one round trip:
        ([amount or None, ...], block they were priced at). Passing that block
        back prices the next leg on the same chain state. A quote missing from
        the batch is asked for on its own, at the newest block."""
        outs, w3 = [None] * len(asks), self.quoter._w3
        try:
            from jdl_flash.fx_engine import multicall
            # ArbSys.arbBlockNumber() (0x...64) only exists on Arbitrum; on other
            # chains the batch is quoted against latest without a pinned block.
            arb_block = self.chain_id == PAPER_MAINNET_CHAIN_ID
            calls = [self._ARB_BLOCK] if arb_block else []
            for pool, token_in, token_out, amount in asks:
                tx = pool.quote_tx(token_in, token_out, int(amount))
                calls.append((tx['to'], bytes.fromhex(tx['data'][2:])))
            replies = multicall(
                lambda to, data: bytes(w3.eth.call(
                    {'to': _w3_cs(to), 'data': '0x' + data.hex()},
                    block_identifier='latest' if block is None else block)), calls)
            if arb_block:
                (ok, head), *quote_replies = replies
                if block is None and ok and len(head) >= 32:
                    block = int.from_bytes(head[:32], 'big')
            else:
                quote_replies = replies
            outs = [venues.parse_quote(raw) if good else None for good, raw in quote_replies]
        except Exception as ex:
            logging.info(f'batched quotes unavailable, asking one by one: {type(ex).__name__}')
        return [out if out else self.quote_pool(*ask) for out, ask in zip(outs, asks)], block

    # ── round trips ──────────────────────────────────────────────────────────
    def roundtrip(self, loan_usdc: float, buy, sell):
        """One live USDC->WETH (on `buy`) ->USDC (on `sell`) quote: (profit_base,
        usdc_out, weth_out) in base units after Aave's 0.05% premium, or None if
        either pool gave no quote."""
        amount_in = int(loan_usdc * self._base_unit)            # base stable in native units
        aave_fee  = amount_in * self._premium_bps // 10000       # Aave V3 flash premium (chain bps)
        weth_out = self.quote_pool(buy, self.base_token, self.inter_token, amount_in)
        if not weth_out:
            return None
        usdc_out = self.quote_pool(sell, self.inter_token, self.base_token, weth_out)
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
        amount_in = int(loan_usdc * self._base_unit)
        aave_fee  = amount_in * self._premium_bps // 10000
        pools = self.pools()
        quotes, block = self.quote_pools(
            [(p, self.base_token, self.inter_token, amount_in) for p in pools])
        buys = [(w, p) for w, p in zip(quotes, pools) if w]
        buys.sort(key=lambda x: x[0], reverse=True)
        picks = []
        for s in pools:
            pick = next(((w, b) for w, b in buys if b != s), None)
            if pick is not None:
                picks.append((s, *pick))
        if not picks:
            return [], buys
        quotes, _ = self.quote_pools(
            [(s, self.inter_token, self.base_token, w) for s, w, _b in picks], block)
        cands = [(u - amount_in - aave_fee, b, s, u, w)
                 for u, (s, w, b) in zip(quotes, picks) if u]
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

    def _profit_clears_floor(self, loan_usdc: float, buy, sell) -> Optional[tuple]:
        """Real round-trip quote at `loan_usdc`, or None when it fails/doesn't clear MIN_PROFIT_USD."""
        leg = self.roundtrip(loan_usdc, buy, sell)
        if leg is None:
            return None
        profit_base, usdc_out, weth_mid = leg
        if (profit_base / self._base_unit) < MIN_PROFIT_USD:
            return None
        return (profit_base, buy, sell, usdc_out, weth_mid)

    def _bisect_profitable_bound(self, buy, sell, good: float, bad: float) -> float:
        """Bisection: return a loan size between good (profitable) and bad (not known profitable)
        that is closest to the profitable edge. Uses real quoter calls."""
        lo, hi = (good, bad) if good <= bad else (bad, good)
        good_is_lo = good <= bad
        for _ in range(8):
            mid = (lo + hi) / 2.0
            if mid <= self.SIZE_PROBE_USD or hi - lo < max(self.SIZE_TOL_USD, 1.0):
                break
            ok = self._profit_clears_floor(mid, buy, sell) is not None
            if good_is_lo:
                if ok:
                    lo = mid
                else:
                    hi = mid
            else:
                if ok:
                    hi = mid
                else:
                    lo = mid
        return lo if good_is_lo else hi

    def _roundtrip_impact(self, loan_usdc: float, buy, sell, gross_base: int) -> Optional[float]:
        """Real-quoted price impact vs the infinitesimal marginal round-trip rate.

        Returns ``max(0, 1 - gross / (m0 * loan))`` where ``m0`` is measured
        from a small real quote at ``MIN(lo_floor, $100)``, or None if either
        quote fails. Never uses synthetic depth.
        """
        probe_size = min(max(self.SIZE_PROBE_USD, 100.0), max(1.0, loan_usdc))
        probe = self.roundtrip(probe_size, buy, sell)
        if probe is None or probe[1] <= 0:
            return None
        m0 = (probe[1] / self._base_unit) / probe_size
        gross = gross_base / self._base_unit
        expected = m0 * loan_usdc
        return max(0.0, 1.0 - gross / expected) if expected > 0 else 1.0

    def split_roundtrip(self, loan_usdc: float, *, top_n: int = 3, chunks: int = 3):
        """Convex optimal split of ``loan_usdc`` across real V3 pools.

        Uses :mod:`jdl_flash.convex_route`: conservative concave envelopes of
        real QuoterV2 curves + exact event-driven KKT equal-marginal allocation
        on both legs, then re-quotes the integer allocation on-chain so every
        reported amount and profit is a real quote. Also computes the dual
        no-arbitrage certificate ``m0 = mu_buy * mu_sell``.

        Returns ``(profit_base, swap_steps, out_base)`` or None when quotes fail.
        """
        from jdl_flash import convex_route as _cr
        if not self.quoter.ready() or loan_usdc <= 0:
            return None
        pools = self.pools()
        if len(pools) < 2:
            return None
        amount_in = int(loan_usdc * self._base_unit)
        premium = amount_in * self._premium_bps // 10000
        k = max(2, min(top_n, len(pools)))
        points = max(4, min(10, int(chunks) + 2))

        def _probe_curves(pool_list, token_in, token_out, budget: float):
            curves = []
            for p in pool_list[:8]:
                c = _cr.probe_curve(
                    lambda x, p=p: (float(self.quote_pool(p, token_in, token_out, int(x)) or 0.0)
                                    if x > 0 else 0.0),
                    budget, points=points)
                if c is not None and c[1][-1] > 0:
                    curves.append((p, c[0], c[1], c[1][-1] / max(c[0][-1], 1e-9)))
            curves.sort(key=lambda item: item[3], reverse=True)
            return curves[:k]

        buy_curves = _probe_curves(pools, self.base_token, self.inter_token, float(amount_in))
        if len(buy_curves) < 2:
            return None
        buy_alloc, _, mu_buy = _cr.optimal_split(
            [(p.address, xs, ys) for p, xs, ys, _m in buy_curves], float(amount_in))
        if not buy_alloc:
            return None
        buy_ints = [max(0, int(buy_alloc.get(p.address, 0.0))) for p, _xs, _ys, _m in buy_curves]
        rem = amount_in - sum(buy_ints)
        if rem:
            buy_ints[buy_ints.index(max(buy_ints))] += rem
        buy_legs = []
        for p, amt in zip((c[0] for c in buy_curves), buy_ints):
            if amt <= 0:
                continue
            q = self.quote_pool(p, self.base_token, self.inter_token, amt)
            if q is None or q <= 0:
                return None
            buy_legs.append((p, amt, q))
        total_inter = sum(q for _, _, q in buy_legs)

        sell_curves = _probe_curves(pools, self.inter_token, self.base_token, float(total_inter))
        if len(sell_curves) < 2:
            return None
        sell_alloc, _, mu_sell = _cr.optimal_split(
            [(p.address, xs, ys) for p, xs, ys, _m in sell_curves], float(total_inter))
        if not sell_alloc:
            return None
        sell_ints = [max(0, int(sell_alloc.get(p.address, 0.0))) for p, _xs, _ys, _m in sell_curves]
        rem = total_inter - sum(sell_ints)
        if rem:
            sell_ints[sell_ints.index(max(sell_ints))] += rem
        sell_legs = []
        for p, amt in zip((c[0] for c in sell_curves), sell_ints):
            if amt <= 0:
                continue
            q = self.quote_pool(p, self.inter_token, self.base_token, amt)
            if q is None or q <= 0:
                return None
            sell_legs.append((p, amt, q))
        out_base = sum(q for _, _, q in sell_legs)
        if out_base <= 0:
            return None
        m0, dead = _cr.no_arbitrage_certificate(mu_buy, mu_sell, self._premium_bps)
        self.last_route_dual = {
            'mu_buy': mu_buy, 'mu_sell': mu_sell, 'm0': m0,
            'certified_no_arb': dead, 'buy_legs': len(buy_legs), 'sell_legs': len(sell_legs),
        }
        z = b'\x00' * 32
        floor_out = amount_in + premium + int(max(MIN_PROFIT_USD, 0.0) * self._base_unit)
        steps = [(3, _w3_cs(b.address), _w3_cs(self.base_token), _w3_cs(self.inter_token),
                  b.fee, 0, 0, 0, z) for b, _a, _q in buy_legs]
        last = len(sell_legs) - 1
        steps += [(3, _w3_cs(s.address), _w3_cs(self.inter_token), _w3_cs(self.base_token),
                   s.fee, floor_out if i == last else 0, 0, 0, z)
                  for i, (s, _a, _q) in enumerate(sell_legs)]
        return out_base - amount_in - premium, tuple(steps), out_base

    def _split_opportunity(self, loan_usdc: float, profit_base: int,
                           steps: tuple, out_base: int) -> Optional[Opportunity]:
        """Record the real quote and return a split-routed Opportunity."""
        profit_usd = profit_base / self._base_unit
        gas_usd = 0.0
        feed_gas = getattr(self.feed, 'gas_usd', None)
        if callable(feed_gas):
            try:
                gas_usd = max(0.0, float(feed_gas() or 0.0))
            except Exception as ex:
                logging.warning(f'split quote observation: gas_usd read failed: {ex}')
        forced_dry = bool(getattr(self, 'force_dry_run', False))
        is_dry = (not LIVE_EXEC) or forced_dry
        is_live = bool(LIVE_EXEC) and not forced_dry
        amount_in = int(loan_usdc * self._base_unit)
        premium = amount_in * self._premium_bps // 10000
        route = f'split({len(steps)} pools)'
        clears = profit_usd >= MIN_PROFIT_USD
        try:
            from jdl_flash import chain_configs as _cc
            _ccfg = _cc.get_chain_config(self.chain_id)
        except Exception:
            _ccfg = None
        self.last_quote = {
            'route': route, 'loan_usd': loan_usdc, 'profit_usd': profit_usd,
            'gas_usd': gas_usd, 'net_usd': profit_usd - gas_usd,
            'aave_premium_usd': premium / self._base_unit,
            'usdc_out_usd': out_base / self._base_unit,
            'clears_min_profit': clears, 'dry_run': is_dry, 'live_exec': is_live,
            'chain_id': self.chain_id, 'buy_pool': steps[0][1], 'sell_pool': steps[-1][1],
            'source': 'POOL_SPLIT_QUOTERS',
            'asset': self.base_token, 'token_inter': self.inter_token,
            'inter_out_raw': None,
            'buy_fee': steps[0][4], 'sell_fee': steps[-1][4],
            'aave_pool': _ccfg.aave_v3_pool if _ccfg else None,
            'flash_premium_bps': self._premium_bps,
            'pair_tag': getattr(self, 'pair_tag', ''),
            'split_steps': len(steps),
        }
        try:
            from jdl_flash import learning_loop as _ll
            _ll.record_quote_observation(
                route=route, loan_usd=loan_usdc, profit_usd=profit_usd,
                gas_usd=gas_usd, clears_min_profit=clears,
                dry_run=is_dry, live_exec=is_live,
                chain_id=self.chain_id, buy_pool=steps[0][1], sell_pool=steps[-1][1],
                source='POOL_SPLIT_QUOTERS', db_path=DB_PATH)
        except Exception as ex:
            logging.warning(f'split quote observation not recorded: {ex}')
        if not clears:
            return None
        return Opportunity(
            type='CROSS_POOL_ARB', asset=self.base_token, token_inter=self.inter_token,
            loan_usd=loan_usdc, profit_usd=profit_usd,
            buy_fee=0, sell_fee=0, dex_type=3, source='POOL_SPLIT_QUOTERS',
            spread=profit_usd / max(loan_usdc, 1e-9),
            buy_pool=steps[0][1], sell_pool=steps[-1][1], route=route,
            amount_base=amount_in, premium_base=premium,
            min_profit_base=int(max(MIN_PROFIT_USD, 0.0) * self._base_unit),
            swap_steps=steps)

    def scan_sized_paper(self, hi_usdc: float = None, *, rng=None) -> Optional[Opportunity]:
        """Like scan_sized(), but picks a loan amount that is profitable and varies each simulation.

        The optimum (max-profit size) is found first so the result is always a real profitable
        opportunity when one exists. Then a loan size is sampled uniformly from the profitable
        range around that optimum (bounds discovered by real-quote bisection), so paper-trade
        values change on every simulation while the chosen loan amount still returns a profit.
        Loans are never below MIN_LOAN_USD (default $10,000). Falls back to the optimum when
        the profitable range cannot be widened.
        """
        import random as _random
        from jdl_flash import sizing_math as _sm
        self.last_quote = None
        self.last_cap_reason = None
        lo_floor = max(self.SIZE_PROBE_USD, float(MIN_LOAN_USD))
        # Real capital bounds: max notional, paper balance, depth impact budget
        # and available Aave reserve liquidity (never the business floor itself).
        requested_hi = MAX_LOAN_USD if hi_usdc is None else float(hi_usdc)
        hi = _sm.loan_cap(
            max_loan_usd=MAX_LOAN_USD,
            paper_balance_usd=requested_hi,
            depth_cap_usd=getattr(self, 'depth_cap_usd', None),
            reserve_cap_usd=getattr(self, 'reserve_cap_usd', None),
        )
        if hi < lo_floor:
            # Record the real quote at the business floor for observability,
            # then refuse honestly: no real depth/reserve supports the floor.
            floor_found = self.best_sized(lo_floor, lo_floor)
            if floor_found:
                self._opportunity(floor_found[0], floor_found[1])
            self.last_cap_reason = (
                f'real capital cap ${hi:,.2f} below MIN_LOAN_USD ${lo_floor:,.2f} '
                f'(depth=${getattr(self, "depth_cap_usd", None)}, '
                f'aave_reserve=${getattr(self, "reserve_cap_usd", None)})')
            return None
        found = self.best_sized(lo_floor, hi)
        if not found:
            return None
        loan_usdc, best = found
        max_impact = float(getattr(self, 'max_quote_impact_frac', 0.0) or 0.0)
        enforce_impact = bool(getattr(self, '_enforce_quote_impact', False)) and max_impact > 0
        if enforce_impact:
            impact = self._roundtrip_impact(loan_usdc, best[1], best[2], best[3])
            if impact is not None:
                # Record the real quote (with its impact) for observability.
                self._opportunity(loan_usdc, best)
                if isinstance(self.last_quote, dict):
                    self.last_quote['quote_impact_frac'] = round(impact, 6)
                if impact > max_impact:
                    self.last_cap_reason = (
                        f'round-trip price impact {impact * 100:.2f}% exceeds '
                        f'MAX_QUOTE_IMPACT_FRAC {max_impact * 100:.2f}% at ${loan_usdc:,.2f}')
                    return None
        # Confirm the optimum is actually profitable at the MIN_PROFIT_USD floor.
        if (best[0] / self._base_unit) < MIN_PROFIT_USD:
            # Record the best-sized quote for observability, then reject (not profitable).
            self._opportunity(loan_usdc, best)
            # Still compute the convex dual no-arbitrage certificate so below-floor
            # cycles report WHY no size can pay (m0 <= 1 + Aave premium).
            if getattr(self, 'split_routing', False):
                try:
                    self.split_roundtrip(loan_usdc)
                except Exception as ex:
                    logging.info('dual certificate skipped: %s', ex)
            return None
        buy, sell = best[1], best[2]
        rng = rng or _random
        # Find profitable bounds around the optimum using real quotes.
        lo = lo_floor
        if self._profit_clears_floor(lo, buy, sell) is None:
            lo = self._bisect_profitable_bound(buy, sell, loan_usdc, lo)
        hi_bound = hi
        if hi_bound > loan_usdc and self._profit_clears_floor(hi_bound, buy, sell) is None:
            hi_bound = self._bisect_profitable_bound(buy, sell, loan_usdc, hi_bound)
        lo = max(lo_floor, min(lo, loan_usdc))
        hi_bound = min(hi, max(hi_bound, loan_usdc))
        if hi_bound < lo:
            lo, hi_bound = hi_bound, lo
        # Sample varied profitable candidates. Avoid repeating the exact optimum when possible.
        candidates = []
        for _ in range(5):
            pick = lo + rng.random() * (hi_bound - lo) if hi_bound > lo else loan_usdc
            pick = round(max(lo, min(hi_bound, pick)), 2)
            if pick >= lo_floor:
                candidates.append(pick)
        if hi_bound >= lo + 1:
            candidates.append(float(rng.randint(int(math.ceil(lo)), int(math.floor(hi_bound)))))
        rng.shuffle(candidates)
        # Pick the highest-profit real quote among the sampled sizes (still
        # varying across simulations) rather than the first above the floor:
        # the concave curve in §3 says near-optimal sizes pay more, and every
        # candidate is re-quoted so no size is accepted on an estimate.
        best_pick = None
        for pick in candidates:
            if abs(pick - loan_usdc) < 0.01 and len(candidates) > 1:
                continue
            leg = self.roundtrip(pick, buy, sell)
            if leg is None:
                continue
            profit_base, usdc_out, weth_mid = leg
            if (profit_base / self._base_unit) >= MIN_PROFIT_USD:
                if best_pick is None or profit_base > best_pick[0]:
                    best_pick = (profit_base, float(pick),
                                 (profit_base, buy, sell, usdc_out, weth_mid))
        if best_pick is None:
            # Fallback: known-profitable optimum (profit confirmed above).
            chosen_loan, chosen_best = loan_usdc, best
        else:
            chosen_loan, chosen_best = best_pick[1], best_pick[2]
        chosen_buy, chosen_sell = chosen_best[1], chosen_best[2]
        if enforce_impact and (chosen_buy != best[1] or chosen_sell != best[2]):
            impact = self._roundtrip_impact(chosen_loan, chosen_buy, chosen_sell, chosen_best[3])
            if impact is not None and impact > max_impact:
                self._opportunity(chosen_loan, chosen_best)
                self.last_cap_reason = (
                    f'round-trip price impact {impact * 100:.2f}% exceeds '
                    f'MAX_QUOTE_IMPACT_FRAC {max_impact * 100:.2f}% at ${chosen_loan:,.2f}')
                return None
        opp = self._opportunity(chosen_loan, chosen_best)
        if opp is not None and isinstance(self.last_quote, dict):
            # Real-quote marginal optimum check: m(L) = R'(L)/(1+phi); 1 is optimal.
            def _gross_usd(size, b=chosen_buy, s=chosen_sell):
                leg = self.roundtrip(size, b, s)
                return None if leg is None else leg[1] / self._base_unit
            mr = _sm.marginal_ratio(_gross_usd, chosen_loan, self._premium_bps,
                                    delta_usd=max(5.0, 0.001 * chosen_loan))
            if mr is not None:
                self.last_quote['marginal_ratio'] = round(mr, 6)
        if getattr(self, 'split_routing', False):
            # Water-filling across multiple pools can beat the best single pair
            # by reducing aggregate price impact. Only replace the two-leg route
            # when the real quoted split profit is strictly better and clears
            # the profit floor; otherwise keep the cheaper two-leg quote.
            try:
                # Compare at the SAME capital as the chosen single-pair route;
                # evaluating split at the full paper balance would not be a
                # like-for-like improvement and would overstate price impact.
                split = self.split_roundtrip(chosen_loan)
            except Exception as ex:
                logging.info('split routing skipped: %s', ex)
                split = None
            if split is not None:
                split_profit, steps, out_base = split
                if (split_profit > chosen_best[0]
                        and (split_profit / self._base_unit) >= MIN_PROFIT_USD):
                    if enforce_impact:
                        imp = self._roundtrip_impact(chosen_loan, steps[0][1], steps[-1][1], out_base)
                        if imp is not None and imp > max_impact:
                            self.last_cap_reason = (
                                f'split round-trip impact {imp * 100:.2f}% exceeds '
                                f'MAX_QUOTE_IMPACT_FRAC {max_impact * 100:.2f}%')
                            return None
                    return self._split_opportunity(chosen_loan, split_profit, steps, out_base)
        return opp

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
        profit_usd = profit_base / self._base_unit
        route = (f'{self.pair_tag}: ' if getattr(self, 'pair_tag', '') else '') + f'{buy.label} -> {sell.label}'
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
        amount_in = int(loan_usdc * self._base_unit)
        aave_premium_usd = (amount_in * self._premium_bps // 10000) / self._base_unit
        usdc_out_usd = usdc_out / self._base_unit
        try:
            from jdl_flash import chain_configs as _cc
            _ccfg = _cc.get_chain_config(self.chain_id)
        except Exception:
            _ccfg = None
        self.last_quote = {
            'route': route, 'loan_usd': loan_usdc, 'profit_usd': profit_usd,
            'gas_usd': gas_usd, 'net_usd': profit_usd - gas_usd,
            'aave_premium_usd': aave_premium_usd, 'usdc_out_usd': usdc_out_usd,
            'clears_min_profit': clears, 'dry_run': is_dry, 'live_exec': is_live,
            'chain_id': self.chain_id, 'buy_pool': buy.address, 'sell_pool': sell.address,
            'source': 'POOL_QUOTERS',
            # Real flash-loan + two-leg swap observability (no guesses).
            'asset': self.base_token, 'token_inter': self.inter_token,
            'inter_out_raw': weth_mid,
            'buy_fee': getattr(buy, 'fee', None),
            'sell_fee': getattr(sell, 'fee', None),
            'aave_pool': _ccfg.aave_v3_pool if _ccfg else None,
            'flash_premium_bps': self._premium_bps,
            'pair_tag': getattr(self, 'pair_tag', ''),
        }
        try:
            from jdl_flash import learning_loop as _ll
            _ll.record_quote_observation(
                route=route, loan_usd=loan_usdc, profit_usd=profit_usd,
                gas_usd=gas_usd, clears_min_profit=clears,
                dry_run=is_dry, live_exec=is_live,
                chain_id=self.chain_id, buy_pool=buy.address, sell_pool=sell.address,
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
            type='CROSS_POOL_ARB', asset=self.base_token, token_inter=self.inter_token,
            loan_usd=loan_usdc, profit_usd=profit_usd,
            buy_fee=buy.fee, sell_fee=sell.fee, dex_type=3 if direct else 0,
            spread=spread, source='POOL_QUOTERS',
            buy_pool=buy.address if direct else None,
            sell_pool=sell.address if direct else None,
            route=route)


def paper_market_ready(scanner) -> bool:
    """True when `scanner` is a contract-free RealQuoteScanner ready on Arbitrum One.

    The dry-run paper market needs no deployed receiver: observe-only scanning
    (contract='') prices every pool on live mainnet (chainId 42161).
    """
    if not isinstance(scanner, RealQuoteScanner):
        return False
    if getattr(scanner, 'chain_id', None) != PAPER_MAINNET_CHAIN_ID:
        return False
    if getattr(scanner, '_contract', None) not in ('', None):
        return False
    try:
        return bool(scanner.ready())
    except Exception:
        return False


def build_paper_market(existing_feed=None):
    """A live Arbitrum One PriceFeed for dry-run paper pricing, or None.

    Reuses `existing_feed` when it is already a connected chain-42161 PriceFeed;
    otherwise connects through get_paper_w3() (which ignores the configured
    CHAIN_ID and verifies chainId 42161). Returns None when no mainnet endpoint
    answers so callers report OFFLINE instead of fabricating prices.
    """
    if (isinstance(existing_feed, PriceFeed)
            and existing_feed.chain_id == PAPER_MAINNET_CHAIN_ID
            and existing_feed._w3 is not None):
        return existing_feed
    w3 = get_paper_w3()
    if w3 is None:
        return None
    return PriceFeed(w3=w3, chain_id=PAPER_MAINNET_CHAIN_ID)


def offline_paper_market():
    """An explicitly offline paper market on chain 42161 (no RPC connection).

    Used when the mainnet paper connection cannot be established, so dry-run
    cycles report OFFLINE on the paper chain rather than falling back to the
    configured (possibly Sepolia) chain.
    """
    feed = PriceFeed(w3=None, chain_id=PAPER_MAINNET_CHAIN_ID)
    scanner = RealQuoteScanner(feed, contract='', chain_id=PAPER_MAINNET_CHAIN_ID)
    return feed, scanner


def prepare_paper_market(daemon):
    """Attach a contract-free Arbitrum One paper market to a real daemon.

    Only real ``FlashDaemon`` instances using a real ``RealQuoteScanner`` are
    touched; custom/test daemons are left unchanged. If the daemon's scanner is
    already a ready contract-free mainnet scanner it is reused as-is. Otherwise
    the feed/scanner are swapped for a live mainnet paper pair (or an explicitly
    offline paper pair when no mainnet RPC answers), so a dry-run configured for
    any chain still paper-trades live Arbitrum One mainnet without needing a
    deployed contract or receiver address.

    Returns a restore callable; callers must invoke it in ``finally`` to put
    back the exact original feed, scanner and announcement state (even if a
    cycle replaced them during an offline rebuild).
    """
    if not isinstance(daemon, FlashDaemon):
        return lambda: None
    if not isinstance(getattr(daemon, 'rqs', None), RealQuoteScanner):
        return lambda: None
    orig_feed = daemon.feed
    orig_rqs = daemon.rqs
    orig_announced = bool(getattr(daemon, '_announced', False))
    if paper_market_ready(orig_rqs):
        return lambda: None

    feed = build_paper_market(existing_feed=orig_feed)
    if feed is not None:
        scanner = RealQuoteScanner(feed, contract='', chain_id=PAPER_MAINNET_CHAIN_ID)
    else:
        feed, scanner = offline_paper_market()
    daemon.feed = feed
    daemon.rqs = scanner
    daemon._announced = False

    def restore() -> None:
        daemon.feed = orig_feed
        daemon.rqs = orig_rqs
        daemon._announced = orig_announced

    return restore


def select_paper_chain(daemon, chain_id: int) -> bool:
    """Rotate a real daemon's dry-run paper market to ``chain_id``.

    The original feed/scanner/announcement/chain are captured once so
    :func:`restore_paper_chains` can put the daemon back exactly. Custom/test
    daemons without a real :class:`RealQuoteScanner` are left untouched and
    ``False`` is returned (the caller still records the intended chain id).
    """
    if not isinstance(chain_id, int) or isinstance(chain_id, bool) or chain_id <= 0:
        return False
    if not isinstance(daemon, FlashDaemon):
        return False
    if not isinstance(getattr(daemon, "rqs", None), RealQuoteScanner):
        return False
    if getattr(daemon, "_chain_orig", None) is None:
        # Only rotate a real PriceFeed-backed production daemon. Tests and
        # embedders inject deterministic offline feed doubles (not PriceFeed
        # subclasses) with a scanner already pointed at their market; swapping
        # those for a live chain market would destroy the injected scenario.
        if not isinstance(getattr(daemon, "feed", None), PriceFeed):
            try:
                daemon.paper_chain_id = PAPER_MAINNET_CHAIN_ID
            except Exception:
                pass
            return False
        daemon._chain_orig = (
            daemon.feed, daemon.rqs, bool(getattr(daemon, "_announced", False)),
            int(getattr(daemon, "paper_chain_id", PAPER_MAINNET_CHAIN_ID)),
        )
    from jdl_flash import chain_markets

    feed, scanner = chain_markets.get_market(chain_id)
    daemon.feed = feed
    daemon.rqs = scanner
    daemon.paper_chain_id = chain_id
    daemon._announced = False
    return True


def restore_paper_chains(daemon) -> None:
    """Undo every :func:`select_paper_chain` rotation on ``daemon``."""
    orig = getattr(daemon, "_chain_orig", None)
    if orig is None:
        return
    feed, rqs, announced, chain_id = orig
    daemon.feed = feed
    daemon.rqs = rqs
    daemon._announced = announced
    daemon.paper_chain_id = chain_id
    daemon._chain_orig = None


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
    explicit = tuple(getattr(opp, 'swap_steps', ()) or ())
    if explicit:
        if len(explicit) > _MAX_STEPS or any(len(s) != 9 for s in explicit):
            raise ValueError('explicit split steps exceed the receiver limit or are malformed')
        return [tuple(s) for s in explicit]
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

    # Use the opportunity's real base units when set (18-decimal BNB USDC,
    # 6-decimal USDC elsewhere); legacy 1e6 fallback when constructing by hand.
    amount     = _loan_base(opp)
    premium    = int(getattr(opp, 'premium_base', 0) or 0) or amount * 5 // 10000
    min_profit = (int(getattr(opp, 'min_profit_base', 0) or 0)
                  if getattr(opp, 'min_profit_base', 0)
                  else int(max(MIN_PROFIT_USD, 0.0) * 1e6))
    floor_out  = amount + premium + min_profit      # final leg must clear loan+premium+profit
    return [
        leg(opp.buy_pool,  opp.buy_fee,  opp.asset,       opp.token_inter, 0),
        leg(opp.sell_pool, opp.sell_fee, opp.token_inter, opp.asset,       floor_out),
    ]

def _enc_step(st) -> bytes:
    p, pool, ti, to, fee, mo, ci, co, bp = st
    return (_abi_w_uint(p) + _abi_w_addr(pool) + _abi_w_addr(ti) + _abi_w_addr(to) +
            _abi_w_uint(fee) + _abi_w_uint(mo) + _abi_w_uint(ci) + _abi_w_uint(co) + _abi_w_b32(bp))


def _encode_steps_tail(steps: list) -> bytes:
    """Raw SwapStep[] tail: length word + concatenated step tuples (no offset)."""
    return _abi_w_uint(len(steps)) + b''.join(_enc_step(s) for s in steps)


def _encode_steps_param(steps: list) -> bytes:
    """The `bytes params` argument both entry points take — abi.encode(SwapStep[])
    as a length-prefixed, 32-byte padded dynamic `bytes` value. Hand-rolled (pure
    python) so it works under web3 5's eth-abi 2.x on Python 3.11+."""
    enc_steps = _abi_w_uint(0x20) + _encode_steps_tail(steps)
    return _abi_w_uint(len(enc_steps)) + enc_steps + b'\x00' * ((-len(enc_steps)) % 32)


def _liquidation_mode_init_selector() -> bytes:
    return _selector(
        'initiateLiquidation(address,address,address,uint256,uint256,'
        '(uint8,address,address,address,uint24,uint256,uint8,uint8,bytes32)[])')


def build_liquidation_params(collateral_asset: str, debt_asset: str, user: str,
                             debt_to_cover: int, min_profit: int, steps: list) -> bytes:
    """Flash-loan params for liquidation mode: abi.encode(uint256 mode, LiquidationRequest).

    Layout: [mode=1][offset-to-request=64][collateral][debt][user][debtToCover]
    [minProfit][steps-offset=192][steps length][step tuples...]. Hand-rolled
    ABI encoding, matching NexusFlashReceiver._executeLiquidation's decode.
    """
    req_head = (_abi_w_addr(collateral_asset) + _abi_w_addr(debt_asset)
                + _abi_w_addr(user) + _abi_w_uint(int(debt_to_cover))
                + _abi_w_uint(int(min_profit)) + _abi_w_uint(6 * 32))
    return _abi_w_uint(_LIQ_MODE) + _abi_w_uint(64) + req_head + _encode_steps_tail(list(steps))


def build_initiate_liquidation_calldata(collateral_asset: str, debt_asset: str, user: str,
                                        debt_to_cover: int, min_profit: int,
                                        steps: list) -> Optional[str]:
    """ABI-encode NexusFlashReceiver.initiateLiquidation(...) (owner entry point)."""
    if not WEB3_OK:
        return None
    try:
        steps = list(steps)
        if not (1 <= len(steps) <= _MAX_STEPS):
            return None
        args = (_abi_w_addr(collateral_asset) + _abi_w_addr(debt_asset)
                + _abi_w_addr(user) + _abi_w_uint(int(debt_to_cover))
                + _abi_w_uint(int(min_profit)) + _abi_w_uint(6 * 32)
                + _encode_steps_tail(steps))
        return '0x' + (_liquidation_mode_init_selector() + args).hex()
    except Exception as e:
        logging.warning(f'liquidation calldata: {e}')
        return None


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
        lanes), else the module-configured single wallet/contract. The nonce is
        read from the chain unless the caller passes a real one.

        Returns the transaction hash if the trade was sent or MAY have been (the
        node did not answer); only its receipt settles which. None means it was
        certainly not sent. The trade is stored before it is sent (sent_trades)."""
        priv_key = priv_key or PRIV_KEY
        contract = contract or CONTRACT
        if not (priv_key and contract and WEB3_OK and requests is not None):
            return None
        try:
            from eth_account import Account
            w3   = get_w3()
            acc  = Account.from_key(priv_key)
            waiting = sent_trades.open_trade(DB_PATH, CHAIN_ID, acc.address)
            if waiting:
                logging.info(f'NexusExecutor: {acc.address} still has trade {waiting} unresolved — not sending')
                return None
            data = build_initiate_calldata(opp)
            if not data:
                return None
            tx_nonce = nonce if nonce is not None else sent_trades.next_nonce(
                DB_PATH, CHAIN_ID, acc.address, _nonce(w3, acc.address))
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
            tx_hash = sent_trades.tx_hash_of(raw)
            if not sent_trades.reserve(DB_PATH, tx_hash, CHAIN_ID, acc.address, tx_nonce, contract, opp):
                logging.info(f'NexusExecutor: {acc.address} already has a trade in flight — not sending')
                return None
        except Exception as e:
            logging.warning(f'NexusExecutor: {e}')
            return None
        # From here on the trade may exist on-chain, so an error is never "not sent".
        _, state, error = sent_trades.broadcast(w3, raw, _send_raw)
        if state == sent_trades.REFUSED:
            logging.warning(f'NexusExecutor: the node refused the trade, nothing sent — {error}')
            sent_trades.forget(DB_PATH, tx_hash)
            return None
        if state == sent_trades.DOUBTFUL:
            logging.warning(f'NexusExecutor: the node refused {tx_hash} ({error}) — '
                            f'nothing sent, unless it already had it; its receipt will be looked for')
            sent_trades.drop(DB_PATH, tx_hash)
            return None
        if state == sent_trades.UNKNOWN:
            logging.warning(f'NexusExecutor: no clear answer for {tx_hash} ({error}) — '
                            f'treating it as sent until its receipt says otherwise')
        return tx_hash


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
# All on-chain-verified stable tokens across configured EVM chains (including
# 18-decimal BNB USDC), so cross-chain realized_outcome decodes amounts right.
try:
    from jdl_flash import chain_configs as _chain_configs
    for _cfg in _chain_configs.CHAIN_CONFIGS.values():
        _USD_STABLES[_cfg.usd_stable.lower()] = _cfg.usd_stable_decimals
        for _pair in _cfg.extra_pairs:
            _USD_STABLES[_pair.address.lower()] = _pair.decimals
except Exception as _ex:
    logging.warning('could not load chain_configs token decimals: %s', _ex)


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


def _eth_usd_at_receipt(w3, rcpt) -> float:
    """ETH/USD from the WETH/USDC pool at the receipt's own block, or at the
    newest one if the node no longer has that state. 0.0 if neither can be read.

    Values a trade's gas at once when the feed has no price, so booking neither
    waits for a later cycle nor charges $0."""
    for block in (_rget(rcpt, 'blockNumber'), 'latest'):
        if block is None:
            continue
        try:
            raw = bytes(_eth_call(w3, {'to': _w3_cs(PriceFeed.WETH_USDC_POOL),
                                       'data': '0x3850c7bd'}, block))      # slot0()
            sqrt_price = int.from_bytes(raw[:32], 'big')
            if sqrt_price >> 160:
                raise ValueError('not a sqrtPriceX96 (uint160)')
            price = (sqrt_price / 2 ** 96) ** 2 * 1e12
        except Exception as ex:
            logging.info(f'ETH price at block {block}: {type(ex).__name__}')
            continue
        if math.isfinite(price) and price > 0:
            return price
    return 0.0


def _receipt_gas_usd(rcpt, eth_usd: float) -> float:
    """What a mined transaction's gas cost at `eth_usd`; 0.0 if unknown."""
    used, price = _rget(rcpt, 'gasUsed'), _rget(rcpt, 'effectiveGasPrice')
    if used is None or price is None or not eth_usd or eth_usd <= 0:
        return 0.0
    return int(used) * int(price) / 1e18 * float(eth_usd)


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
        rcpt = _fetch_receipt(tx_hash)
        if rcpt is not None and route != 'GELATO' and not eth_usd:
            eth_usd = _eth_usd_at_receipt(_W3_SINGLETON, rcpt)
        out = realized_outcome(rcpt, opp.asset, contract, owner, route, eth_usd)
        if out is not None:
            profit, gas = out
            if gas is None and est_gas_usd <= 0:
                logging.warning(f'trade {tx_hash}: no ETH price for its gas — booked as unrealized')
                return profit, est_gas_usd, False
            return profit, (est_gas_usd if gas is None else gas), True
    return opp.profit_usd, est_gas_usd, False

def _confirm_sent(tx_hash: str) -> str:
    """Wait for a sent trade:
    'mined'     succeeded; RevenueTracker.log books it
    'reverted'  mined and reverted (or unconfirmed with no stored record)
    'open'      no receipt yet: unknown, left for settle_sent_trades
    'settled'   another process has already dealt with it"""
    status = _receipt_status(tx_hash)
    if status == 1:
        return 'mined'
    if status is None and sent_trades.is_unsettled(DB_PATH, tx_hash):
        logging.warning(f'{tx_hash} has no receipt yet — unresolved, not counted as failed')
        return 'open'
    if not sent_trades.finish_reverted(DB_PATH, tx_hash):
        return 'settled'
    logging.warning(f'{tx_hash} did not confirm status==1 — not recording revenue')
    return 'reverted'


def _keep_relayed(tx_hash: str, opp: 'Opportunity', priv_key: str, contract: str) -> None:
    """Store a Gelato execution so settle_sent_trades can book it if we cannot."""
    try:
        sent_trades.keep_relayed(DB_PATH, tx_hash, CHAIN_ID, _wallet_of(priv_key), contract, opp)
    except Exception as ex:
        logging.error(f'Gelato trade {tx_hash} executed but could not be stored: {ex}')


def _risk_outcome(risk, tx_hash: str, method: str, *args, route: str, **kwargs):
    """Record how a sent trade ended, then note that the risk ledger has it."""
    out = _risk_record(risk, method, *args, route=route, **kwargs)
    sent_trades.risk_recorded(DB_PATH, tx_hash)
    return out


def settle_sent_trades(risk, wallets: List[str], est_gas_usd: float, eth_usd: float,
                       dropped: bool = True) -> None:
    """Resolve trades whose outcome was unknown when they were sent, and book the
    ones that were mined. Trades left open keep their wallet from sending.
    dropped=False skips those that no longer do, for a caller about to trade."""
    for row in sent_trades.missing_risk(DB_PATH, CHAIN_ID, wallets):
        if not sent_trades.lease_risk(DB_PATH, row['tx_hash']):
            continue
        with risk.session() as con:      # written, but the process died before noting it?
            written = con.execute("SELECT 1 FROM risk_events WHERE instr(detail, ?) AND "
                                  "outcome IN ('success', 'failure')", (row['tx_hash'],)).fetchone()
        if written:
            sent_trades.risk_recorded(DB_PATH, row['tx_hash'])
            continue
        if row['status'] == sent_trades.MINED:
            _risk_outcome(risk, row['tx_hash'], 'record_success', row['profit_usd'] or 0.0,
                          row['gas_cost_usd'] or 0.0, row['tx_hash'], route=row['route'],
                          sent_at=row['ts'])
        else:
            _risk_outcome(risk, row['tx_hash'], 'record_failure', est_gas_usd,
                          f"{row['tx_hash']} reverted", route=row['route'])
    rows = sent_trades.unsettled(DB_PATH, CHAIN_ID, wallets, dropped)
    w3 = get_w3() if rows else None
    if w3 is None:
        return
    for row in rows:
        tx_hash = row['tx_hash']
        try:
            rcpt = sent_trades.find_receipt(w3, tx_hash)
        except Exception as ex:
            logging.info(f'trade {tx_hash} could not be looked up: {type(ex).__name__}')
            if (row['status'] == sent_trades.OPEN and time.time() - row['ts'] > sent_trades.DROP_BLIND_SEC
                    and sent_trades.drop(DB_PATH, tx_hash)):
                logging.warning(f'trade {tx_hash} still cannot be looked up — the wallet may trade again, '
                                f'and it will be booked if it turns out to be mined')
            continue
        if rcpt is None:
            if (row['status'] == sent_trades.OPEN and time.time() - row['ts'] > sent_trades.DROP_AFTER_SEC
                    and sent_trades.drop(DB_PATH, tx_hash)):
                logging.warning(f'trade {tx_hash} was not mined — the wallet may trade again')
                _risk_record(risk, 'record_skip', f'{tx_hash} was sent but not mined', route=row['route'])
            elif (row['status'] == sent_trades.DROPPED
                  and time.time() - row['dropped_at'] > sent_trades.RECHECK_SEC):
                sent_trades.give_up(DB_PATH, tx_hash)
            continue
        relayed = row['gas_method'] == 'GELATO'
        price = eth_usd if eth_usd or relayed else _eth_usd_at_receipt(w3, rcpt)
        if _rget(rcpt, 'status') != 1:
            if sent_trades.finish_reverted(DB_PATH, tx_hash):
                logging.warning(f'trade {tx_hash} was mined and reverted')
                lost = est_gas_usd if est_gas_usd > 0 else _receipt_gas_usd(rcpt, price)
                _risk_outcome(risk, tx_hash, 'record_failure', lost,
                              f'{tx_hash} reverted (settled late)', route=row['route'])
            continue
        swarm = row['strategy'] == 'SWARM'
        # The swarm's projection is already net of gas; the ledger subtracts gas itself.
        projected = row['projected_usd'] + (est_gas_usd if swarm else 0.0)
        out = realized_outcome(rcpt, row['asset'], row['contract'], row['wallet'],
                               row['gas_method'], price)
        profit, gas = out if out is not None else (projected, None)
        realized = out is not None and (gas is not None or est_gas_usd > 0)
        if gas is None:
            gas = est_gas_usd if est_gas_usd > 0 else _receipt_gas_usd(rcpt, price)
            if gas <= 0:
                logging.warning(f'trade {tx_hash}: no ETH price for its gas — booked as unrealized')
        net = RevenueTracker.log(row['strategy'], 'SWARM' if swarm else row['gas_method'], row['asset'],
                                 row['loan_usd'], profit, gas, tx_hash, 1,
                                 realized=realized, projected=projected)
        if net is not None:
            logging.info(f'trade {tx_hash} was mined after all and is now booked: ${net:.4f} net')
            _risk_outcome(risk, tx_hash, 'record_success', profit, gas, tx_hash, route=row['route'],
                          sent_at=row['ts'])


def _wallet_of(priv_key: str) -> str:
    """The key's address, or '' if the key is unusable (send() then declines)."""
    try:
        from eth_account import Account
        return Account.from_key(priv_key).address
    except Exception:
        return ''


def _risk_record(risk, method: str, *args, route: Optional[str] = None, **kwargs):
    """Call a RiskGovernor record_* method, passing keywords only if accepted.

    Route attribution is structured metadata on ``risk_events`` that the
    learning loop's posterior reads. Offline test stand-ins for the governor
    accept bare positional arguments only, and an older governor may predate
    the keyword; probing the signature keeps attribution from turning a working
    ledger write into a TypeError. A TypeError raised *inside* a real method is
    never swallowed, because support is decided by the signature, not an except.
    """
    fn = getattr(risk, method)
    if route is not None:
        kwargs["route"] = route
    if kwargs:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs = {k: v for k, v in kwargs.items() if k in params}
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
    loan_base = _loan_base(opp)
    premium_base = (int(opp.premium_base) if getattr(opp, 'premium_base', 0)
                    else loan_base * 5 // 10000)
    aave_premium_usd = premium_base / 1e6
    usdc_out_usd = (loan_base + premium_base) / 1e6 + float(opp.profit_usd)
    return {
        'type': opp.type, 'asset': opp.asset, 'token_inter': opp.token_inter,
        'loan_usd': float(opp.loan_usd), 'profit_usd': float(opp.profit_usd),
        'gas_usd': float(gas_usd), 'net_usd': float(opp.profit_usd) - float(gas_usd),
        'aave_premium_usd': float(aave_premium_usd),
        'usdc_out_usd': float(usdc_out_usd),
        'buy_fee': int(opp.buy_fee), 'sell_fee': int(opp.sell_fee),
        'dex_type': int(opp.dex_type), 'source': opp.source,
        'route': opp.route_label, 'spread': float(opp.spread),
        'buy_pool': opp.buy_pool, 'sell_pool': opp.sell_pool,
        'path': list(opp.path), 'fees': list(opp.fees), 'pools': list(opp.pools),
    }


def _finite_number(value) -> Optional[float]:
    """A finite float, or None for bool/missing/non-numeric/NaN/Inf."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _paper_trade_result(result: Dict[str, object]) -> Optional[Dict[str, object]]:
    """Explicitly-simulated mainnet outcome for a dry-run cycle result.

    Derived only from the real Arbitrum One QuoterV2 values the cycle returned
    (``edge`` when an opportunity was found, else the best ``quote``), the Aave
    premium and the live gas estimate: what the trade would have returned if it
    had been executed on mainnet, without any deployed contract or receiver.
    ``result['execution']`` (mainnet_sim) supersedes the quote arithmetic when
    the trade was executed on live mainnet state: ``exact`` is then True and
    profit/gas/net are what that transaction settled at. ``mainnet_pnl_usd`` is
    what the live engine would have booked: that net for a trade it would send,
    0 for one it would not, None if it could not be measured. When live would
    borrow another amount (``result['live_execution']``, see _live_sized) it is
    the net of the same route at that amount, ``live_loan_usd``.
    Returns None when the result carries neither a quote nor an edge (nothing
    real to value, e.g. OFFLINE). Every returned dict is explicitly marked
    simulated/paper, not broadcast and not realized.
    """
    if not isinstance(result, dict):
        return None
    edge = result.get('edge') if isinstance(result.get('edge'), dict) else None
    quote = result.get('quote') if isinstance(result.get('quote'), dict) else None
    src = edge if edge is not None else quote
    if not isinstance(src, dict):
        return None
    gate = result.get('gate') if isinstance(result.get('gate'), dict) else None
    mode = str(result.get('mode') or '')

    if mode == 'ERROR':
        status = 'ERROR'
    elif edge is not None:
        if gate is None:
            status = 'GATE_UNAVAILABLE'
        elif gate.get('allowed') is True:
            status = 'WOULD_EXECUTE'
        elif gate.get('allowed') is False:
            status = 'GATE_DENIED'
        else:
            status = 'GATE_UNAVAILABLE'
    elif quote is not None:
        if quote.get('clears_min_profit') is True:
            status = 'NO_OPPORTUNITY'
        else:
            status = 'BELOW_FLOOR'
    else:
        status = 'NOT_EXECUTED'

    route = src.get('route')
    if not route and quote is not None:
        route = quote.get('route')
    loan = _finite_number(src.get('loan_usd'))
    profit = _finite_number(src.get('profit_usd'))
    gas = _finite_number(src.get('gas_usd'))
    net = _finite_number(src.get('net_usd'))
    premium = _finite_number(src.get('aave_premium_usd'))
    usdc_out = _finite_number(src.get('usdc_out_usd'))
    if premium is None and loan is not None:
        premium = (int(loan * 1e6) * 5 // 10000) / 1e6
    if profit is None and usdc_out is not None and loan is not None and premium is not None:
        profit = usdc_out - loan - premium
    if usdc_out is None and loan is not None and premium is not None and profit is not None:
        usdc_out = loan + premium + profit
    if net is None and profit is not None and gas is not None:
        net = profit - gas

    # The quote figures above are an estimate. When the trade was executed on
    # live mainnet state (mainnet_sim), its settled values replace them.
    quote_values = {'quote_profit_usd': profit, 'quote_gas_usd': gas, 'quote_net_usd': net}
    execution = result.get('execution') if isinstance(result.get('execution'), dict) else None
    exact = execution is not None and execution.get('status') in ('SETTLED', 'REVERTED')
    if exact:
        profit, gas, net = (execution['profit_usd'], execution['gas_usd'], execution['net_usd'])
        if execution.get('premium_base') is not None:
            premium = execution['premium_base'] / 1e6
        loan = execution['loan_base'] / 1e6
        if execution['status'] == 'SETTLED':
            usdc_out = (execution['loan_base'] + execution['premium_base']
                        + execution['profit_base']) / 1e6
        elif execution.get('shortfall_usd') is not None:
            usdc_out = loan + premium - execution['shortfall_usd']
        if status == 'WOULD_EXECUTE' and not execution['live_tx_succeeds']:
            status = 'WOULD_REVERT'       # live pre-flight drops it: nothing sent, $0
    if status != 'WOULD_EXECUTE':
        mainnet_pnl = 0.0                 # the live engine would not have sent it
    else:
        mainnet_pnl = net if exact else None
    live = result.get('live_execution') if isinstance(result.get('live_execution'), dict) else None
    live_loan = _finite_number(live.get('loan_usd')) if live is not None else None
    if live is not None and status == 'WOULD_EXECUTE':
        if live.get('status') not in ('SETTLED', 'REVERTED'):
            mainnet_pnl = None
        else:
            p_fill = _finite_number(gate.get('p_fill'))
            sends = live['live_tx_succeeds'] and live_loan <= MAX_LOAN_USD and (p_fill is None or
                    p_fill * live['net_usd'] - (1.0 - p_fill) * live['gas_usd'] > 0.0)
            mainnet_pnl = live['net_usd'] if sends else 0.0

    buy_pool = src.get('buy_pool') if isinstance(src.get('buy_pool'), str) else None
    sell_pool = src.get('sell_pool') if isinstance(src.get('sell_pool'), str) else None
    asset = src.get('asset') if isinstance(src.get('asset'), str) else None
    token_inter = src.get('token_inter') if isinstance(src.get('token_inter'), str) else None
    source = src.get('source') if isinstance(src.get('source'), str) else None
    return {
        'status': status,
        'would_execute': status == 'WOULD_EXECUTE',
        'exact': exact,
        'value_basis': 'MAINNET_EXECUTION' if exact else 'QUOTE_ESTIMATE',
        'mainnet_pnl_usd': mainnet_pnl,
        'live_loan_usd': live_loan,
        'execution': execution,
        **quote_values,
        'chain_id': int(result.get('chain_id') or PAPER_MAINNET_CHAIN_ID),
        'route': str(route or ''),
        'loan_usd': loan,
        'aave_premium_usd': premium,
        'profit_usd': profit,
        'gas_usd': gas,
        'net_usd': net,
        'usdc_out_usd': usdc_out,
        'buy_pool': buy_pool,
        'sell_pool': sell_pool,
        'asset': asset,
        'token_inter': token_inter,
        'source': source,
        'simulated': True,
        'paper': True,
        'broadcast': False,
        'realized': False,
        'requires_contract': False,
    }


def _paper_gap(edge: Dict[str, object]) -> set:
    """What a trade uses up: the pools it swaps on, or its route if they are unknown."""
    pools = [edge.get('buy_pool'), edge.get('sell_pool'), *(edge.get('pools') or ())]
    return {str(p).lower() for p in pools if p} or {str(edge.get('route') or '')}


def _apply_paper_decision(result: Dict[str, object], paper: Dict[str, object],
                          taken: Optional[set] = None,
                          chain_id: int = PAPER_MAINNET_CHAIN_ID) -> Optional[Dict[str, object]]:
    """Run the risk-adjusted paper decision and book an approved trade.

    Reads the simulated balance from ``result['paper_account']`` and the real
    learning-loop gate verdict from ``result['gate']``, pulls the route's real
    historical quote nets for historical-simulation CVaR, and evaluates
    ``paper_decision.decide_paper_trade``. Attaches the decision dict to
    ``result['decision']``.

    Only a base ``WOULD_EXECUTE`` paper trade is acted on:

    * approved -> booked to the persistent simulated paper account
      (``paper_account.apply_trade``) and ``result['paper_account']`` replaced
      with the updated snapshot; the paper trade stays ``WOULD_EXECUTE``;
    * denied -> status becomes ``INSUFFICIENT_BALANCE``, ``GATE_DENIED`` or
      ``RISK_DENIED``, ``would_execute`` False and ``mainnet_pnl_usd`` 0 (the
      live engine would not have sent it); the account is unchanged.

    Two trades the risk mathematics approves are still denied: one whose gas has
    no live price (``GAS_UNAVAILABLE`` — its net would be overstated), and one on
    a price gap already in ``taken`` (``ALREADY_BOOKED``). A real trade closes the
    gap it takes; the simulation leaves the pools as they are, so the same gap is
    quoted again every cycle. ``taken`` gains the pools of each booked trade and
    the daemon empties it once a scan finds no edge.

    Returns the decision dict (or None when no decision applies). Never
    raises: a decision/account fault denies rather than books a trade.
    """
    if not isinstance(result, dict) or not isinstance(paper, dict):
        return None
    if str(result.get('mode') or '') == 'ERROR':
        return None
    account = result.get('paper_account') if isinstance(result.get('paper_account'), dict) else None
    balance = _finite_number(account.get('balance_usd')) if account is not None else None
    edge = result.get('edge') if isinstance(result.get('edge'), dict) else None
    status = paper.get('status')
    if status != 'WOULD_EXECUTE' and edge is None:
        return None
    if balance is None:
        if status == 'WOULD_EXECUTE':
            paper['status'] = 'RISK_DENIED'
            paper['would_execute'] = False
            paper['mainnet_pnl_usd'] = 0.0
        return None

    gate = result.get('gate') if isinstance(result.get('gate'), dict) else None
    route = str(paper.get('route') or '')
    history: List[float] = []
    if route:
        try:
            from jdl_flash import learning_loop as _ll
            history = _ll.recent_quote_nets(
                route=route, chain_id=chain_id, limit=200,
                db_path=DB_PATH)
        except Exception as ex:
            logging.warning(f'paper decision history: {ex}')
    try:
        from jdl_flash import paper_decision as _pd
        decision = _pd.decide_paper_trade(
            route=route,
            loan_usd=paper.get('loan_usd'),
            profit_usd=paper.get('profit_usd'),
            gas_usd=paper.get('gas_usd'),
            balance_usd=balance,
            gate=gate,
            net_if_filled_usd=paper.get('net_usd'),
            historical_nets=history,
        )
    except Exception as ex:
        logging.error(f'paper decision: {ex}')
        decision = None

    decision_dict = decision.as_dict() if decision is not None else None
    result['decision'] = decision_dict
    if status != 'WOULD_EXECUTE':
        return decision_dict

    gap = _paper_gap(edge) if edge is not None else {route}
    refusal = None
    if decision is not None and decision.approved:
        if not (_finite_number(paper.get('gas_usd')) or 0.0) > 0.0:
            refusal = ('GAS_UNAVAILABLE', 'no live gas cost, so the net is overstated')
        elif taken and gap & taken:
            refusal = ('ALREADY_BOOKED', 'this price gap was already taken by an earlier paper trade')
    if refusal is not None:
        decision_dict.update(approved=False, code=refusal[0], reason=refusal[1],
                             failed_checks=[refusal[0].lower()])
    elif decision is not None and decision.approved:
        try:
            from jdl_flash import paper_account as _pa
            updated, _trade = _pa.apply_trade(
                route=route,
                chain_id=PAPER_MAINNET_CHAIN_ID,
                loan_usd=paper.get('loan_usd'),
                profit_usd=paper.get('profit_usd'),
                gas_usd=paper.get('gas_usd'),
                net_usd=paper.get('net_usd'),
                basis=str(paper.get('value_basis') or 'QUOTE_ESTIMATE'),
                decision_code=decision.code,
                decision_reason=decision.reason,
                decision=decision_dict,
                starting_balance_usd=PAPER_STARTING_BALANCE_USD,
                db_path=DB_PATH,
            )
        except Exception as ex:
            logging.error(f'paper account apply: {ex}')
            if isinstance(decision_dict, dict):
                decision_dict['approved'] = False
                decision_dict['code'] = 'ACCOUNT_ERROR'
                decision_dict['reason'] = (
                    f'paper account update failed: {type(ex).__name__}: {ex}')
            paper['status'] = 'RISK_DENIED'
            paper['would_execute'] = False
            paper['mainnet_pnl_usd'] = 0.0
            return decision_dict
        result['paper_account'] = updated.as_dict()
        if taken is not None:
            taken |= gap
        return decision_dict

    code = decision.code if decision is not None else 'GATE_UNAVAILABLE'
    if code == 'INSUFFICIENT_BALANCE':
        paper['status'] = 'INSUFFICIENT_BALANCE'
    elif code == 'GATE_DENIED':
        paper['status'] = 'GATE_DENIED'
    else:
        paper['status'] = 'RISK_DENIED'
    paper['would_execute'] = False
    paper['mainnet_pnl_usd'] = 0.0
    return decision_dict


def _opportunity_from_quote(quote: Dict[str, object]) -> Optional['Opportunity']:
    """The two-pool trade behind a scanner quote that did not clear the floor."""
    if not (isinstance(quote, dict) and quote.get('buy_pool') and quote.get('sell_pool')):
        return None
    return Opportunity(
        type='CROSS_POOL_ARB', asset=USDC_NATIVE, token_inter=WETH_ARB_T,
        loan_usd=float(quote['loan_usd']), profit_usd=float(quote['profit_usd']),
        buy_fee=0, sell_fee=0, dex_type=3, source='POOL_QUOTERS',      # fee unused on a direct pool swap
        buy_pool=str(quote['buy_pool']), sell_pool=str(quote['sell_pool']),
        route=str(quote.get('route') or ''))


def _paper_trade_line(paper: Dict[str, object],
                      decision: Optional[Dict[str, object]] = None,
                      account: Optional[Dict[str, object]] = None) -> str:
    """One human line for a dry-run trade, saying how its value was obtained.

    When supplied, appends the paper risk decision code and the current
    simulated paper-account balance so each cycle line shows the verdict and
    the capital base it was sized against.
    """
    def usd(key, digits=4):
        value = _finite_number(paper.get(key))
        return 'n/a' if value is None else f"{'-' if value < 0 else '+'}${abs(value):,.{digits}f}"
    def raw(v, digits=6):
        n = _finite_number(v)
        return 'n/a' if n is None else f"{n:,.{digits}f}"
    paper_cid = int(paper.get('chain_id') or PAPER_MAINNET_CHAIN_ID)
    paper_name = (EVM_CHAIN_CONFIGS.get(paper_cid, {}) or {}).get('name') or f'chain {paper_cid}'
    head = (f"PAPER TRADE — {paper_name} mainnet ({paper_cid}), simulated: status={paper['status']}  "
            f"route={paper.get('route') or '-'}  loan=${paper.get('loan_usd') or 0:,.2f}  "
            f"premium={usd('aave_premium_usd', 6)}  usdc_out={raw(paper.get('usdc_out_usd'), 6)}  ")
    ex = paper.get('execution') if isinstance(paper.get('execution'), dict) else {}
    if not paper.get('exact'):
        why = ex.get('reason') or 'no live mainnet connection'
        text = head + (f"QUOTE ESTIMATE profit={usd('profit_usd')} gas={usd('gas_usd')} "
                       f"net={usd('net_usd')} — mainnet execution unavailable: {why}")
    else:
        where = f"at block {ex['block']}  gas_used={ex['gas_used']:,}  gas={usd('gas_usd', 6)}"
        if ex['status'] == 'SETTLED':
            body = (f"EXECUTED {where}  Aave_premium={usd('aave_premium_usd', 6)}  "
                    f"profit={usd('profit_usd', 6)}  net={usd('net_usd', 6)}")
            if not ex['live_tx_succeeds']:
                body += f"  (live tx reverts on the MIN_PROFIT_USD floor: {ex['reason']})"
        else:
            short = _finite_number(ex.get('shortfall_usd'))
            body = (f"REVERTS {where}  cannot repay the loan"
                    + (f", short ${short:,.6f}" if short is not None else '')
                    + f"  ({ex['reason']})")
        text = head + body + f"  live P&L={usd('mainnet_pnl_usd', 6)}"
        live_loan = _finite_number(paper.get('live_loan_usd'))
        if live_loan is not None:
            text += f" (at the live loan of ${live_loan:,.2f})"
    extras: List[str] = []
    if isinstance(decision, dict):
        code = decision.get('code')
        if code:
            extras.append(f"paper decision={code}")
    if isinstance(account, dict):
        balance = _finite_number(account.get('balance_usd'))
        if balance is not None:
            extras.append(f"simulated balance=${balance:,.2f}")
    if extras:
        text += "  [" + "  ".join(extras) + "]"
    return text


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
        self.mainnet_sim = None    # MainnetSimulator, built by the first dry-run trade
        self.paper_taken: set = set()   # pools whose price gap a paper trade already used
        # Chain the current dry-run paper market prices (Arbitrum One default;
        # the multi-chain rotator swaps this per cycle).
        self.paper_chain_id: int = PAPER_MAINNET_CHAIN_ID
        self._chain_orig = None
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

    def _market_chain_id(self) -> int:
        """Chain actually being priced: scanner's chain, else feed's, else CHAIN_ID.

        Dry-run swaps in a chain-42161 paper scanner, so results and learning
        rows report the mainnet paper market even when the process itself is
        configured for Sepolia.
        """
        for obj in (self.rqs, self.feed):
            cid = getattr(obj, 'chain_id', None)
            if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
                return cid
        return int(CHAIN_ID)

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

    def _fx_opportunity(self, max_notional_usd: Optional[float] = None) -> Optional['Opportunity']:
        """This cycle's best verified currency loop as an Opportunity, or None.

        Sized up to REAL_LOAN_USD (MAX_LOAN_USD with MAXIMISE_REVENUE) and no larger
        than Aave can lend; dry-run passes ``max_notional_usd`` (the simulated paper
        balance) to cap the notional at available paper capital. Accepted only if
        the QuoterV2 profit at that size, after the gas a loop of that many hops
        costs, is at least MIN_PROFIT_USD."""
        from jdl_flash.fx_engine import gas_units_for
        if max_notional_usd is not None:
            # Dry-run paper mode: profit-seek up to the simulated balance (hard
            # ceiling MAX_LOAN_USD still applies). The paper balance is the
            # capital base; fixed REAL_LOAN_USD would hide profitable sizes.
            limit = _finite_number(max_notional_usd)
            cap_usd = min(MAX_LOAN_USD, max(0.0, limit if limit is not None else 0.0))
        else:
            cap_usd = MAX_LOAN_USD if MAXIMISE_REVENUE else REAL_LOAN_USD
        if cap_usd * 1e6 < 1.0:
            return None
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
                chain_id=self._market_chain_id(),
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
        # A dry run without a receiver executes through the packaged one, which can.
        direct = (contract_supports_pool_swaps(getattr(self.feed, '_w3', None), CONTRACT) is True
                  if CONTRACT else bool(getattr(self.rqs, 'force_dry_run', False)))
        return Opportunity(
            type='FX_CYCLE', asset=e.path[0], token_inter=e.path[1],
            loan_usd=e.amount_in / 1e6, profit_usd=e.net_usd,
            buy_fee=e.fees[0], sell_fee=e.fees[-1], dex_type=0, source='FX_QUOTER',
            spread=e.net / e.amount_in, route=e.label, path=e.path, fees=e.fees,
            pools=tuple(leg.pool for leg in e.cycle) if direct else (),
            amount_base=e.amount_in, premium_base=e.premium,
            min_profit_base=int(round(MIN_PROFIT_USD * 1e6)))

    def _execute_on_mainnet_state(self, opp: Optional['Opportunity']) -> Optional[Dict[str, object]]:
        """Run `opp` through the receiver on live mainnet state, unsent (mainnet_sim).

        None when there is no trade or no live mainnet connection. Never raises:
        a simulator fault is reported as UNAVAILABLE and the cycle carries on."""
        if opp is None:
            return None
        # Exact receiver-bytecode state simulation on the active paper chain
        # (eth_simulateV1, unsent). Chain-specific Aave pool, V3 price pool,
        # native-USD scaling and base units come from chain_configs.
        sim_chain = int(getattr(self, 'paper_chain_id', PAPER_MAINNET_CHAIN_ID)
                       or PAPER_MAINNET_CHAIN_ID)
        try:
            from jdl_flash import mainnet_sim
            if (self.mainnet_sim is None
                    or int(getattr(self.mainnet_sim, 'chain_id', PAPER_MAINNET_CHAIN_ID)) != sim_chain):
                if not (isinstance(self.feed, PriceFeed) and self.feed._w3 is not None):
                    return None
                self.mainnet_sim = mainnet_sim.MainnetSimulator(chain_id=sim_chain)
            # The operator's own receiver, when it is on this chain and can take
            # direct pool swaps; otherwise the packaged one is deployed in the sim.
            mine = (CONTRACT if CONTRACT and CHAIN_ID == sim_chain
                    and contract_supports_pool_swaps(getattr(self.feed, '_w3', None), CONTRACT) else '')
            return self.mainnet_sim.simulate(opp, owner=WALLET, receiver=mine)
        except Exception as ex:
            logging.warning(f'mainnet simulation: {ex}')
            return {'status': 'UNAVAILABLE', 'reason': f'{type(ex).__name__}: {ex}'}

    @staticmethod
    def _live_sized(opp: 'Opportunity') -> Optional['Opportunity']:
        """`opp` at the amount the live engine would borrow, or None if that is
        the amount it already has.

        Dry-run searches for the best size within the paper balance. Live only
        does so with MAXIMISE_REVENUE; otherwise a two-pool trade borrows exactly
        REAL_LOAN_USD and a currency loop at most that."""
        base, live = _loan_base(opp), int(REAL_LOAN_USD * 1e6)
        if MAXIMISE_REVENUE or live <= 0 or live == base or (opp.path and base < live):
            return None
        return _dataclass_replace(
            opp, loan_usd=live / 1e6, amount_base=live if opp.amount_base else 0,
            premium_base=-(-opp.premium_base * live // base) if opp.premium_base else 0)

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
            market_chain = self._market_chain_id()
            paper_cid = int(getattr(self, 'paper_chain_id', PAPER_MAINNET_CHAIN_ID)
                            or PAPER_MAINNET_CHAIN_ID)
            result_chain = paper_cid if dry_run else market_chain
            result: Dict[str, object] = {
                'cycle': self.cycle, 'ts': time.time(), 'time': ts,
                'chain_id': result_chain, 'dry_run': bool(dry_run),
                'mode': 'ERROR', 'reason': '', 'market': None, 'quote': None,
                'edge': None, 'gate': None, 'calldata': None, 'tx_hash': None,
                'execution': None, 'live_execution': None, 'paper_trade': None,
                'decision': None, 'paper_account': None,
            }

            def finish(mode: str, reason: str = '') -> Dict[str, object]:
                result['mode'] = mode
                result['reason'] = reason
                if dry_run:
                    paper = _paper_trade_result(result)
                    result['paper_trade'] = paper
                    decision = None
                    if isinstance(paper, dict):
                        decision = _apply_paper_decision(result, paper, self.paper_taken, chain_id=paper_cid)
                    if verbose and isinstance(paper, dict) and mode in ('NO_EDGE', 'DRY'):
                        account = (result.get('paper_account')
                                   if isinstance(result.get('paper_account'), dict) else None)
                        print(f"  {C.DIM}[{ts}]       "
                              f"{_paper_trade_line(paper, decision, account)}  "
                              f"— not broadcast, not realized{C.RESET}")
                self.last_cycle = result
                return result

            try:
                paper_balance: Optional[float] = None
                if dry_run:
                    try:
                        from jdl_flash import paper_account as _pa
                        acct = _pa.get_account(
                            chain_id=paper_cid,
                            starting_balance_usd=PAPER_STARTING_BALANCE_USD,
                            db_path=DB_PATH)
                    except Exception as ex:
                        logging.error(f'paper account: {ex}')
                        self.errors += 1
                        return finish('ERROR', f'paper account unavailable: '
                                               f'{type(ex).__name__}: {ex}')
                    result['paper_account'] = acct.as_dict()
                    paper_balance = acct.balance_usd
                eth_p   = self.feed.eth_price()
                gas_g   = self.feed.gas_gwei()
                gas_usd = self.feed.gas_usd()
                result['market'] = {'eth_usd': eth_p, 'gas_gwei': gas_g, 'gas_usd': gas_usd}
                if CONTRACT and WEB3_OK and LIVE_EXEC and not dry_run and PRIV_KEY:
                    settle_sent_trades(self.risk, [_wallet_of(PRIV_KEY)], gas_usd, eth_p)
                if self.rqs.ready():
                    if dry_run:
                        balance = (float(paper_balance)
                                   if paper_balance is not None else 0.0)
                        if balance <= 0.0:
                            if verbose:
                                print(f"  {C.YELLOW}[{ts}] #{self.cycle:04d} simulated paper "
                                      f"balance $0.00 — cannot fund a trade{C.RESET}")
                            return finish('NO_EDGE',
                                          'simulated paper balance $0.00 — cannot fund a trade')
                        if balance < MIN_LOAN_USD:
                            if verbose:
                                print(f"  {C.YELLOW}[{ts}] #{self.cycle:04d} simulated paper "
                                      f"balance ${balance:,.2f} is below MIN_LOAN_USD ${MIN_LOAN_USD:,.2f} — cannot fund a trade{C.RESET}")
                            return finish('NO_EDGE',
                                          f'simulated paper balance ${balance:,.2f} below MIN_LOAN_USD ${MIN_LOAN_USD:,.2f} — cannot fund a trade')
                    describe = getattr(self.rqs, 'describe', None)
                    if describe and not self._announced:
                        self._announced = True
                        line = describe()
                        logging.info(f'scanning {line}')
                        if verbose:
                            print(f"  {C.CYAN}Scanning {line}{C.RESET}")
                    # Real on-chain quotes only. MAXIMISE_REVENUE sizes every fee
                    # pair from SIZE_PROBE_USD up to MAX_LOAN_USD; otherwise a fixed
                    # REAL_LOAN_USD. Dry-run always uses profit-seeking sizing capped
                    # by the simulated paper balance so the paper account is the
                    # capital base and the scanner picks a profitable real loan size
                    # it can fill (not a fixed notional that may miss an edge). The
                    # paper size is varied per simulation so trade values change each
                    # cycle while the chosen loan amount remains profitable.
                    if dry_run:
                        balance = float(paper_balance) if paper_balance is not None else 0.0
                        scan_cap = min(MAX_LOAN_USD, balance)
                        paper_scan = getattr(self.rqs, 'scan_sized_paper', None)
                        if callable(paper_scan):
                            opp = paper_scan(scan_cap)
                        else:
                            opp = self.rqs.scan_sized(scan_cap)
                    else:
                        opp = (self.rqs.scan_sized(MAX_LOAN_USD) if MAXIMISE_REVENUE
                               else self.rqs.scan(REAL_LOAN_USD))
                    last_quote = getattr(self.rqs, 'last_quote', None)
                    result['quote'] = dict(last_quote) if isinstance(last_quote, dict) else last_quote
                    fx_ok = True
                    if self.fx is not None:
                        try:
                            fx_opp = (self._fx_opportunity(max_notional_usd=paper_balance)
                                      if dry_run else self._fx_opportunity())
                        except Exception as ex:            # the currency scan never breaks the cycle
                            logging.warning(f'fx: {ex}')
                            fx_opp, fx_ok = None, False
                        if fx_opp is not None and (opp is None or self._after_gas(fx_opp) > self._after_gas(opp)):
                            opp = fx_opp
                        r = self.fx.report
                        fx_ok = fx_ok and not r.note
                        if verbose and (self.cycle == 1 or self.cycle % 20 == 0 or r.verified or r.note):
                            print(f"  {C.DIM}[{ts}]       {self.fx.summary()}{C.RESET}")
                    # Nothing clears any more: the gaps paper trades took have closed.
                    # A scan that failed or got no quote says nothing about them.
                    if (dry_run and opp is None and fx_ok and isinstance(result['quote'], dict)
                            and not result['quote'].get('clears_min_profit')):
                        self.paper_taken.clear()
                    if self.cadence is not None:
                        was_hot = self.cadence.hot()
                        if self._dislocation_event(opp, self.fx.report if self.fx is not None else None):
                            self.cadence.record_event()
                        if verbose and self.cadence.hot() != was_hot:
                            print(f"  {C.DIM}[{ts}]       cadence: "
                                  + (f"market moving — scanning every {self.cadence.interval():.1f}s"
                                     if self.cadence.hot() else f"quiet again — every {self.cadence.base_sec:g}s")
                                  + C.RESET)
                elif self._market_chain_id() == SEPOLIA_CHAIN_ID and not dry_run:
                    # Not a connection fault, so no reconnect: there is nothing on Sepolia
                    # for these routes to quote. Said every cycle rather than once, so a
                    # daemon left running on the wrong chain can't look like it's working.
                    # Dry-run never takes this branch: paper trades always use live
                    # Arbitrum One mainnet (42161) via prepare_paper_market/rebuild.
                    if verbose:
                        print(f"  {C.YELLOW}[{ts}] #{self.cycle:04d} {RealQuoteScanner.NOT_ON_TESTNET}{C.RESET}")
                    return finish('TESTNET', RealQuoteScanner.NOT_ON_TESTNET)
                else:
                    if verbose:
                        if dry_run:
                            print(f"  {C.YELLOW}[{ts}] #{self.cycle:04d} no live Arbitrum One mainnet "
                                  f"RPC for paper pricing — refusing to fabricate data "
                                  f"(real-data-only). Set RPC_URL/ALCHEMY_ARB_KEY.{C.RESET}")
                        else:
                            print(f"  {C.YELLOW}[{ts}] #{self.cycle:04d} no live RPC — refusing to "
                                  f"fabricate data (real-data-only). Set RPC_URL/ALCHEMY_ARB_KEY.{C.RESET}")
                    self.errors += 1
                    if dry_run:
                        # Retry the mainnet paper market (not the configured testnet);
                        # fall back to an explicitly offline 42161 pair so the next
                        # cycle still reports OFFLINE instead of TESTNET.
                        reset_paper_w3()
                        if paper_cid == PAPER_MAINNET_CHAIN_ID:
                            new_feed = build_paper_market()
                            if new_feed is not None:
                                self.feed = new_feed
                                self.rqs = RealQuoteScanner(
                                    new_feed, contract='', chain_id=PAPER_MAINNET_CHAIN_ID)
                            else:
                                self.feed, self.rqs = offline_paper_market()
                        else:
                            from jdl_flash import chain_markets
                            chain_markets.reset_market(paper_cid)
                            self.feed, self.rqs = chain_markets.build_chain_market(paper_cid)
                        self.paper_chain_id = paper_cid
                        self._announced = False
                    else:
                        reset_w3()                 # drop dead connection → next cycle re-runs failover
                        self.feed = PriceFeed()    # rebuild feed against the next endpoint
                        self.rqs  = RealQuoteScanner(self.feed)
                    self._announced = False
                    offline_reason = (
                        'no live Arbitrum One mainnet RPC for paper pricing — '
                        'refusing to fabricate data (real-data-only)'
                        if dry_run else
                        'no live RPC — refusing to fabricate data (real-data-only)')
                    return finish('OFFLINE', offline_reason)
                if not opp:
                    quote = result['quote']
                    if verbose:
                        print(f"  {C.DIM}[{ts}] #{self.cycle:04d} scanning — no edge detected  eth=${eth_p:,.0f}  gas={gas_g:.3f}gwei{C.RESET}")
                        if dry_run and not isinstance(quote, dict):
                            print(f"  {C.DIM}[{ts}]       PAPER TRADE (Arbitrum One mainnet, simulated): "
                                  f"no live round-trip quote returned — not broadcast, not recorded{C.RESET}")
                    if dry_run:
                        result['execution'] = self._execute_on_mainnet_state(_opportunity_from_quote(quote))
                    if isinstance(quote, dict):
                        if quote.get('clears_min_profit'):
                            reason = 'quote cleared MIN_PROFIT_USD but produced no Opportunity'
                        else:
                            reason = (f"best quote net ${quote['net_usd']:+.4f} below "
                                      f"MIN_PROFIT_USD=${MIN_PROFIT_USD:g}")
                    else:
                        reason = 'no pool answered with a round-trip quote'
                    cap_reason = getattr(self.rqs, 'last_cap_reason', None)
                    if cap_reason:
                        reason = f'{reason}; {cap_reason}' if reason else cap_reason
                    return finish('NO_EDGE', reason)
                print(f"  {C.BGREEN}[{ts}]{C.RESET} {C.BOLD}EDGE FOUND{C.RESET}"
                      f"  profit={C.BYELLOW}${opp.profit_usd:.3f}{C.RESET}"
                      f"  loan={C.BCYAN}${opp.loan_usd:,.0f}{C.RESET}"
                      f"  route={opp.route_label}"
                      f"  src={C.DIM}{opp.source}{C.RESET}")
                if dry_run:
                    # Run the trade now: its simulated receipt has the exact gas even
                    # when the feed has no price, so nothing is valued at $0 gas.
                    result['execution'] = execution = self._execute_on_mainnet_state(opp)
                    exact = execution is not None and execution.get('status') in ('SETTLED', 'REVERTED')
                    live_opp = self._live_sized(opp) if exact else None
                    if live_opp is not None:
                        result['live_execution'] = {
                            'loan_usd': live_opp.loan_usd,
                            **(self._execute_on_mainnet_state(live_opp) or {'status': 'UNAVAILABLE'})}
                    if gas_usd <= 0:
                        gas_usd = execution['gas_usd'] if exact else self.feed.gas_usd()
                        result['market']['gas_usd'] = gas_usd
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
                    mode=learn_mode, chain_id=self._market_chain_id())
                result['gate'] = _gate_result(gate)
            except Exception as ex:
                logging.error(f'learning gate: {ex}')
                gate = None
            try:
                unresolved = None
                if CONTRACT and WEB3_OK and LIVE_EXEC and not dry_run and route != 'GELATO' and PRIV_KEY:
                    unresolved = sent_trades.open_trade(DB_PATH, CHAIN_ID, _wallet_of(PRIV_KEY))
                if unresolved:
                    mode = 'PENDING'
                    result['tx_hash'] = unresolved
                elif CONTRACT and WEB3_OK and LIVE_EXEC and not dry_run:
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
                        # A trade that confirms late must not close a breaker that
                        # newer failures have opened (see record_success).
                        sent_at = time.time()
                        if route == 'GELATO':
                            # Gasless: Gelato pays gas from profit and only returns a tx
                            # once it has waited for ExecSuccess, so the hash is already
                            # an on-chain-confirmed execution.
                            tx_hash = self.gelato_exec.send(opp)
                            # Gelato only returns a hash after ExecSuccess, so a hash
                            # here means executed and a None means Gelato never got
                            # it on-chain (and charged no fee).
                            broadcast = bool(tx_hash)
                            if tx_hash:
                                _keep_relayed(tx_hash, opp, PRIV_KEY, CONTRACT)
                        else:
                            tx_hash = self.nexus.send(opp)       # real on-chain broadcast (owner pays gas)
                            # Real-data-only fix: a broadcast hash is NOT proof of success —
                            # the tx can still revert. Await the receipt and only keep
                            # tx_hash (→ record revenue) if it mined with status==1. A
                            # revert nulls it, so mode becomes FAILED. No receipt in time
                            # means unknown, not failed: the trade stays open and
                            # settle_sent_trades books it once the chain has answered.
                            broadcast, sent_hash = bool(tx_hash), tx_hash
                            if tx_hash:
                                outcome = _confirm_sent(tx_hash)
                                if outcome in ('open', 'settled'):
                                    unresolved = tx_hash
                                if outcome != 'mined':
                                    tx_hash = None
                        result['tx_hash'] = tx_hash or unresolved
                        mode = ('PENDING' if unresolved else 'LIVE' if tx_hash
                                else 'FAILED' if broadcast else 'SKIPPED')
                        # Ledger the outcome. The distinction that matters is whether
                        # anything actually reached the chain:
                        #
                        #   broadcast + confirmed  -> success, closes the breaker
                        #   broadcast, reverted -> failure; gas was spent, so it
                        #       counts against the daily cap and advances the breaker
                        #   broadcast, no receipt yet -> nothing until it is settled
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
                            net = RevenueTracker.log(
                                opp.type, route, opp.asset,
                                opp.loan_usd, real_profit, real_gas, tx_hash, 1,
                                realized=realized, projected=opp.profit_usd)
                            if net is None:              # another process booked it first
                                unresolved, tx_hash, mode = tx_hash, None, 'PENDING'
                            else:
                                _risk_outcome(self.risk, tx_hash, 'record_success', real_profit,
                                              real_gas, tx_hash, route=opp.route_label,
                                              sent_at=sent_at)
                        elif broadcast and not unresolved:
                            tripped = _risk_outcome(
                                self.risk, sent_hash, 'record_failure',
                                gas_usd, f'{route} {opp.type} {opp.asset} — {sent_hash} reverted',
                                route=opp.route_label)
                            if not tripped.allowed:
                                print(f"  {C.RED}  ⏸ {tripped.reason}{C.RESET}")
                                logging.warning(f'risk: {tripped.reason}')
                        elif not broadcast:
                            _risk_record(
                                self.risk, 'record_skip',
                                f'{route} {opp.type} {opp.asset} — not broadcast '
                                f'(pre-flight simulation or executor declined)',
                                route=opp.route_label)
                elif dry_run:
                    # Never broadcast: build calldata to prove the execution path
                    # when web3 is available (even without a deployed contract).
                    # The packaged calldata/receiver ABI is Arbitrum-addressed; on
                    # other chains report the missing chain deployment honestly
                    # instead of emitting calldata that targets the wrong chain.
                    if paper_cid != PAPER_MAINNET_CHAIN_ID:
                        cal = _calldata_result(None)
                        cal['error'] = (f'receiver/calldata not deployed for chain {paper_cid}; '
                                        f'real quote + Aave loan simulation only (QUOTE_ESTIMATE)')
                    else:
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
                elif mode == 'PENDING':
                    print(f"  {C.BYELLOW}  … WAITING{C.RESET} trade {unresolved[:18]}… is not booked by this cycle — "
                          f"{C.DIM}no new trade until it is resolved{C.RESET}")
                    return finish(mode, f'trade {unresolved} is unresolved or booked elsewhere; nothing new sent')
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
  {C.CYAN}[d]{C.RESET} Dry-Run Cycle Dashboard & Training (live Arbitrum One paper trades, win/loss, EV gate)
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
        profit_usd = profit_base / rqs._base_unit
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

    execute_fn = settle_fn = None
    if execute and lanes and WEB3_OK and (PRIV_KEY or GELATO_ENABLED or SWARM_KEYS):
        executor = GelatoExecutor() if GELATO_ENABLED else NexusExecutor()
        # One lock per lane: send() runs on a background thread (BotSwarm._call uses
        # asyncio.to_thread), so if n_workers > n_wallets, several workers can map to
        # the SAME wallet. It is held from reading the wallet's nonce on-chain until
        # the trade's outcome is known, because Arbitrum does not count a trade in
        # flight: a second one signed meanwhile would reuse its nonce.
        lane_locks = [threading.Lock() for _ in lanes]
        # The swarm daemon is the unattended path — no operator watching, kept
        # alive by flash_supervisor. It gets the same risk gate cycle_run() uses,
        # sharing one governor (and one persisted breaker/loss ledger) across
        # every lane, so N lanes failing in parallel trip the breaker once rather
        # than each burning its own quota of gas.
        risk = build_risk_governor()

        init_db()          # the daemon may be the first thing ever run here

        def settle_fn(dropped: bool = True):  # noqa: F811
            """Every lane's open trades, so one wallet's late loss counts for all."""
            settle_sent_trades(risk, [lane.address for lane in lanes], gas_usd, eth_usd, dropped)

        def execute_fn(opp, _seq, lane_idx):  # noqa: F811
            """One trade per wallet at a time. `_seq` is BotSwarm's own counter, not
            a wallet nonce; a worker finding the wallet busy drops its edge, which
            would be stale by the time the wallet is free."""
            lane = lanes[lane_idx % len(lanes)]
            lock = lane_locks[lane_idx % len(lanes)]
            if not lock.acquire(blocking=False):
                return sr.BUSY
            try:
                try:
                    settle_fn(dropped=False)
                    held = not GELATO_ENABLED and sent_trades.open_trade(DB_PATH, CHAIN_ID, lane.address)
                except Exception as ex:
                    logging.warning(f'swarm: earlier trades could not be settled, not trading: {ex}')
                    held = True
                if held:
                    return sr.BUSY
                return _execute_on(lane, opp)
            finally:
                lock.release()

        def _execute_on(lane, opp):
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
            mid = path[1]
            # jdl_native.scan emits realized net as 'net_profit_usd'; use that exact
            # key so recorded profit isn't silently 0.
            o = Opportunity(
                type='SWARM', asset=ADV_TOKENS[path[0]][0], token_inter=ADV_TOKENS[mid][0],
                loan_usd=loan_usd, profit_usd=float(opp.get('net_profit_usd', 0.0)),
                buy_fee=int(fees[0]), sell_fee=int(fees[1]), dex_type=0,
                source='UNISWAP_V3', route=route_label)
            sent_at = time.time()       # see cycle_run: a late success is not news
            tx_hash = executor.send(o, priv_key=lane.priv_key, contract=lane.contract)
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
            if GELATO_ENABLED:
                _keep_relayed(tx_hash, o, lane.priv_key, lane.contract)
            else:
                outcome = _confirm_sent(tx_hash)
                if outcome in ('open', 'settled'):
                    return None          # settled before this wallet's next trade
                if outcome != 'mined':
                    _risk_outcome(
                        risk, tx_hash, 'record_failure',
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
            # Not caught: if this fails the trade stays open and settle_fn books it.
            if RevenueTracker.log('SWARM', 'SWARM', o.asset, o.loan_usd,
                                  real_profit, real_gas, tx_hash, 1,
                                  realized=realized, projected=gross_profit_usd) is None:
                return None
            _risk_outcome(risk, tx_hash, 'record_success', real_profit, real_gas, tx_hash,
                          route=route_label, sent_at=sent_at)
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
        n_wallets=n_wallets, settle_fn=settle_fn)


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
    """Dry-run dashboard: live Arbitrum One mainnet paper trades, forced off.

    Delegates to ``dryrun_tui.run_page_async`` as a coroutine because the
    engine's ``main()`` already runs inside an event loop. The page keeps the
    full dry-run execution lock and the contract-free mainnet paper market for
    every cycle and restores both in ``finally``; nothing is ever broadcast or
    realized and no deployed contract/receiver is required.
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
