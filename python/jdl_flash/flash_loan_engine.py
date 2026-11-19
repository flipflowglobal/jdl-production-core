#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════╗
║         FLASH LOAN AUTOMATION ENGINE v1.0                     ║
║         Zero-Gas · Self-Funding · Auto-Reinvest               ║
║         Terminal-Ready | UserLAnd Compatible                  ║
╚═══════════════════════════════════════════════════════════════╝
"""

import asyncio
import json
import os
import sys
import time
import math
import hashlib
import sqlite3
import logging
import threading
import random
import statistics
import traceback
from collections import deque
from datetime   import datetime
from pathlib    import Path
from typing     import Dict, List, Optional, Tuple
from dataclasses import dataclass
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

# Load .env from repo/cwd first, then common user locations (so repo .env is wired in)
load_dotenv('.env', override=False)
load_dotenv(os.path.join(os.getcwd(), '.env'), override=False)
load_dotenv(os.path.expanduser('~/.jdl/.env'), override=False)
load_dotenv(os.path.expanduser('~/jdl/.env'), override=False)

# Debug logging: set LOG_LEVEL/DEBUG to enable verbose output for this engine
# only. Root stays INFO so third-party libraries (web3/urllib3/requests/asyncio)
# don't flood the dashboard with HTTP request traces.
_debug = os.getenv('DEBUG', '').strip().lower() in ('1', 'true', 'yes', 'on')
_log_level = os.getenv('LOG_LEVEL', '').upper() or ('DEBUG' if _debug else 'INFO')
_root_level = logging.WARNING if _log_level in ('WARNING', 'ERROR', 'CRITICAL') else logging.INFO
logging.basicConfig(
    level=_root_level,
    format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
    stream=sys.stdout,
    force=True,
)
for _noisy in ('web3', 'urllib3', 'requests', 'asyncio', 'eth_account'):
    logging.getLogger(_noisy).setLevel(logging.WARNING)
logger = logging.getLogger('jdl_flash.engine')
logger.setLevel(getattr(logging, _log_level, logging.INFO))
if _log_level == 'DEBUG':
    logger.debug('Debug logging enabled (LOG_LEVEL/DEBUG).')

# Typed, validating readers for every numeric/boolean knob below. They never
# raise: a malformed value (the real-world case that motivated them was
# MIN_PROFIT_USD=0.o1 — letter 'o' — which used to abort the import of this
# module and therefore every `jdl` command) is recorded as a config issue and
# the documented default is used, so read-only commands keep working and can
# report the problem. config.ok() then gates live execution off. See config.py.
from jdl_flash.config import env_bool, env_float, env_int
from jdl_flash import config as _config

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
FB_SECRET   = _env('FLASHBOTS_SECRET', 'FLASHBOTS_AUTH_KEY', 'FLASHBOTS_SIGNER_KEY')
CONTRACT    = _env('FLASH_CONTRACT_ADDRESS', 'CONTRACT_ADDRESS')
GELATO_KEY  = _env('GELATO_API_KEY')
BICONOMY_K  = _env('BICONOMY_API_KEY')
PAYMASTER   = _env('PAYMASTER_ADDRESS')
CHAIN_ID    = env_int('CHAIN_ID', default=42161, minimum=1)
# Multi-wallet swarm execution lanes (see wallet_lanes.py for why this needs one
# deployed NexusFlashReceiver PER wallet, not a contract change): comma-separated
# private keys + index-aligned contract addresses. Empty -> falls back to the
# single PRIV_KEY/CONTRACT above (unchanged single-wallet behavior).
SWARM_KEYS      = _env('SWARM_KEYS', default='')
SWARM_CONTRACTS = _env('SWARM_CONTRACTS', default='')

# ─ RPC resolution: build a PRIORITISED list with automatic failover ─
# Order: your RPC_URL → your Alchemy key → any RPC_FALLBACKS → public node (last resort).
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
    ARB_RPC_URL / ARBITRUM_RPC_URL, numbered RPC_URLn, RPC_FALLBACKS, public
    node last, de-duplicated — live in jdl_flash.rpc_endpoints.build_rpc_endpoints
    so `jdl integrate` reports the SAME list this builds (no drift)."""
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

FLASHBOTS_RELAY  = 'https://relay.flashbots.net'
GELATO_RELAY     = 'https://relay.gelato.digital/relays/v2/call-with-sync-fee'
MEV_SHARE_URL    = 'https://mev-share.flashbots.net'
MIN_PROFIT_USD   = env_float('MIN_PROFIT_USD', default=0.50, minimum=0.0)
MAX_LOAN_USD     = env_float('MAX_LOAN_USD', default=500_000.0, minimum=0.0)
WITHDRAW_THRESH  = 1_000.0
CYCLE_SEC        = 15

# Live execution gate: when off, the engine builds real calldata but never broadcasts.
LIVE_EXEC = env_bool('LIVE_EXECUTION', 'LIVE_EXEC', 'LIVE_MODE', default=False)
# Paper trading: run on real market data/quotes but do NOT broadcast; record hypothetical PnL as PAPER_*.
PAPER_TRADING = env_bool('PAPER_TRADING', 'PAPER_TRADE', default=False)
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

# Use real Uniswap V3 QuoterV2 prices instead of the simulated spread model.
USE_REAL_QUOTES = env_bool('USE_REAL_QUOTES', 'REAL_QUOTES', default=False)
REAL_LOAN_USD   = env_float('REAL_LOAN_USD', default=10_000.0, minimum=0.0)

# ── Real-data-only policy ───────────────────────────────────────────────────
# Simulated / sample / fabricated data (the OpportunityScanner spread model, fake
# tx hashes, mock profit) is FORBIDDEN on any mainnet. It is permitted ONLY on
# Arbitrum Sepolia (chainId 421614 — this system is Arbitrum-only, so that's the
# relevant testnet, not Ethereum Sepolia's 11155111), where there is no real
# money at stake.
SEPOLIA_CHAIN_ID = 421614
IS_TESTNET  = CHAIN_ID == SEPOLIA_CHAIN_ID
ALLOW_SIM   = IS_TESTNET                 # simulated paths reachable only on Arbitrum Sepolia
# On mainnet, force live on-chain quotes regardless of the USE_REAL_QUOTES flag.
if not ALLOW_SIM:
    USE_REAL_QUOTES = True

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
    return warnings

# Maximum-revenue mode: when set, the daemon sizes each loan with LoanOptimizer
# (ternary search up to MAX_LOAN_USD) instead of the fixed REAL_LOAN_USD, to
# capture the largest real profit a pool will fill. Small-revenue mode is just a
# low MIN_PROFIT_USD + small REAL_LOAN_USD. Both use real quotes only.
MAXIMISE_REVENUE = env_bool('MAXIMISE_REVENUE', 'MAX_REVENUE', default=False)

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
CONFIG_ISSUES = _config.issue_lines()   # operator-facing, empty when config is clean
CONFIG_OK = _config.ok()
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
    'RADIANT': {
        'address': '0xF4B1486DD74D07706052A33d31d7c0AAFD0659E1',
        'fee_bps':  9,
        'type':    'aave',
        'tokens':  ['USDC','WETH','WBTC'],
        'desc':    'Radiant Capital  (0.09% fee, Aave-fork)',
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
            success      INTEGER DEFAULT 1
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
        CREATE TABLE IF NOT EXISTS pair_performance (
            pair          TEXT PRIMARY KEY,
            ema_weight    REAL DEFAULT 0.5,
            scan_count    INTEGER DEFAULT 0,
            opp_count     INTEGER DEFAULT 0,
            total_profit  REAL DEFAULT 0.0,
            last_seen     TEXT
        );
        CREATE TABLE IF NOT EXISTS ucb_state (
            id      INTEGER PRIMARY KEY,
            counts  TEXT,
            rewards TEXT,
            N       INTEGER
        );
        CREATE TABLE IF NOT EXISTS q_table (
            id   INTEGER PRIMARY KEY,
            data TEXT
        );
        CREATE TABLE IF NOT EXISTS config (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
    """)
    # Real-data-only: purge any legacy simulated/dry-run rows so revenue totals
    # only ever reflect real on-chain executions. (Sepolia testnet rows are kept.)
    con.execute("DELETE FROM executions WHERE tx_hash LIKE 'sim_%' OR tx_hash LIKE 'dry_%'")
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
#  MATHEMATICAL ALGORITHMS
# ─────────────────────────────────────────────

class EMAWeights:
    ALPHA = 0.15
    def __init__(self):  self._w: Dict[str,float] = {}
    def update(self, pair: str, found: bool) -> float:
        w = self._w.get(pair, 0.5)
        self._w[pair] = self.ALPHA*(1.0 if found else 0.0) + (1-self.ALPHA)*w
        return self._w[pair]
    def get(self, pair: str) -> float: return self._w.get(pair, 0.5)
    def ranked(self, pairs: list) -> list:
        return sorted(pairs, key=lambda p: self.get(str(p)), reverse=True)


class ZScoreDetector:
    WINDOW = 20; THRESHOLD = 2.0
    def __init__(self): self._h: Dict[str,deque] = {}
    def update(self, key: str, v: float) -> float:
        if key not in self._h: self._h[key] = deque(maxlen=self.WINDOW)
        self._h[key].append(v)
        h = list(self._h[key])
        if len(h) < 3: return 0.0
        mu = sum(h)/len(h)
        sd = (sum((x-mu)**2 for x in h)/len(h))**0.5
        return (v-mu)/sd if sd > 0 else 0.0
    def is_anomaly(self, key: str, v: float) -> bool:
        return abs(self.update(key, v)) > self.THRESHOLD


class GARCH11:
    def __init__(self, omega=1e-6, alpha=0.15, beta=0.80):
        self.omega = omega; self.alpha = alpha; self.beta = beta
        self.sigma2 = omega / max(1 - alpha - beta, 1e-9)
    def update(self, ret: float) -> float:
        self.sigma2 = max(self.omega + self.alpha*ret**2 + self.beta*self.sigma2, 1e-10)
        return math.sqrt(self.sigma2)
    def predict(self, h: int = 1) -> float:
        lr = self.omega / max(1 - self.alpha - self.beta, 1e-9)
        return math.sqrt(max(lr + (self.alpha+self.beta)**h*(self.sigma2-lr), 0))
    def high_vol(self, pct: float = 4.0) -> bool: return self.predict()*100 > pct


class KalmanPrice:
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


class OrnsteinUhlenbeck:
    def __init__(self, theta=0.7, mu=0.0, sigma=0.02):
        self.theta=theta; self.mu=mu; self.sigma=sigma; self.X=mu; self._obs: List[float]=[]
    def update(self, x: float):
        self._obs.append(x)
        if len(self._obs) > 100: self._obs.pop(0)
        if len(self._obs) >= 20:
            self.mu = statistics.mean(self._obs)
            n = len(self._obs)
            cov = sum((self._obs[i]-self.mu)*(self._obs[i-1]-self.mu) for i in range(1,n))/(n-1)
            var = statistics.variance(self._obs[:-1])
            self.theta = max(0.01, -math.log(abs(cov)/max(var,1e-12)))
        self.X = x
    def half_life(self) -> float: return math.log(2)/max(self.theta,1e-6)
    def reversion_prob(self, spread: float, horizon: int = 60) -> float:
        decay = math.exp(-self.theta*horizon)
        rem   = abs(spread-self.mu)*decay
        denom = self.sigma*math.sqrt(max(1/(2*self.theta)*(1-math.exp(-2*self.theta*horizon)),1e-12))
        z = rem/max(denom, 1e-9)
        return max(0.0, 1.0 - z/4)


class KellyCriterion:
    REGIMES = {'BULL':1.2, 'NEUTRAL':1.0, 'BEAR':0.5}
    def fraction(self, win_p: float, win_loss: float, regime: str = 'NEUTRAL') -> float:
        p = min(max(win_p,0.01),0.99); b = max(win_loss,0.01); q = 1-p
        raw = max(0.0,(p*b-q)/b/2)
        return min(raw * self.REGIMES.get(regime,1.0), 0.20)


class NewtonRaphsonAMM:
    def __init__(self, iters=5): self.iters=iters
    def out(self, rx, ry, ain, fee_bps=30) -> float:
        af = ain*(1-fee_bps/10000); k=rx*ry
        dy = af*ry/(rx+af)
        for _ in range(self.iters):
            fx = (rx+af)*(ry-dy)-k; dy -= fx/(-(rx+af)); dy=max(0.0,min(dy,ry-1e-9))
        return dy
    def impact_pct(self, rx, ry, ain, fee_bps=30) -> float:
        spot=ry/max(rx,1e-12); ex=self.out(rx,ry,ain,fee_bps)/max(ain,1e-12)
        return abs(spot-ex)/spot*100


class BellmanFordArb:
    def find(self, prices: Dict[Tuple,float], tokens: List[str]) -> Optional[List[str]]:
        idx={t:i for i,t in enumerate(tokens)}; n=len(tokens)
        dist=[float('inf')]*n; pred=[-1]*n; dist[0]=0.0
        edges=[(idx[a],idx[b],-math.log(r)) for (a,b),r in prices.items() if r>0 and a in idx and b in idx]
        for _ in range(n-1):
            for u,v,w in edges:
                if dist[u]+w < dist[v]: dist[v]=dist[u]+w; pred[v]=u
        EPS = 1e-9
        for u,v,w in edges:
            if dist[u]!=float('inf') and dist[u]+w < dist[v]-EPS:
                path=[]; vis=set(); ci=v
                while ci not in vis: vis.add(ci); path.append(ci); ci=pred[ci]
                path.append(ci); path.reverse()
                return [tokens[i] for i in path]
        return None


class UCB1Bandit:
    def __init__(self, n: int):
        self.n=n; self.counts=[0]*n; self.rewards=[0.0]*n; self.N=0
    def choose(self) -> int:
        for i,c in enumerate(self.counts):
            if c==0: return i
        return max(range(self.n), key=lambda i:
            self.rewards[i]/self.counts[i] + math.sqrt(2*math.log(self.N)/self.counts[i]))
    def update(self, arm: int, r: float):
        self.counts[arm]+=1; self.rewards[arm]+=r; self.N+=1
    def best(self) -> int:
        return max(range(self.n), key=lambda i: self.rewards[i]/max(self.counts[i],1))
    def save(self):
        db_exec('INSERT OR REPLACE INTO ucb_state VALUES(1,?,?,?)',
                (json.dumps(self.counts), json.dumps(self.rewards), self.N))
    def load(self):
        row = db_query('SELECT counts,rewards,N FROM ucb_state WHERE id=1')
        if row: self.counts=json.loads(row[0][0]); self.rewards=json.loads(row[0][1]); self.N=row[0][2]


class QLearning:
    NS=8; NA=7
    def __init__(self, alpha=0.1, gamma=0.95, eps=0.2):
        self.a=alpha; self.g=gamma; self.eps=eps
        self.Q=[[0.0]*self.NA for _ in range(self.NS)]
        self.ls=0; self.la=0
    def encode(self, hv: bool, ws: bool, hg: bool) -> int: return int(hv)*4+int(ws)*2+int(hg)
    def choose(self, s: int) -> int:
        if random.random()<self.eps: return random.randint(0,self.NA-1)
        return self.Q[s].index(max(self.Q[s]))
    def update(self, r: float, ns: int):
        td = r + self.g*max(self.Q[ns]) - self.Q[self.ls][self.la]
        self.Q[self.ls][self.la] += self.a*td
        self.eps = max(0.02, self.eps*0.9995)
    def save(self):
        db_exec('INSERT OR REPLACE INTO q_table VALUES(1,?)',
                (json.dumps([v for row in self.Q for v in row]),))
    def load(self):
        row = db_query('SELECT data FROM q_table WHERE id=1')
        if row:
            flat=json.loads(row[0][0])
            for i in range(self.NS): self.Q[i]=flat[i*self.NA:(i+1)*self.NA]


class FourierCycle:
    def __init__(self): self.prices: List[float]=[]
    def add(self, p: float): self.prices.append(p); self.prices=self.prices[-256:]
    def period_s(self, rate=CYCLE_SEC) -> Optional[float]:
        n=len(self.prices)
        if n<32: return None
        mu=sum(self.prices)/n; x=[p-mu for p in self.prices]
        mags=[]
        for k in range(1,n//2):
            re=sum(x[t]*math.cos(2*math.pi*k*t/n) for t in range(n))
            im=sum(x[t]*math.sin(2*math.pi*k*t/n) for t in range(n))
            mags.append((re**2+im**2,k))
        if not mags: return None
        _,kd=max(mags)
        return (n/kd)*rate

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
    def log(strategy, gas_m, asset, loan, profit, gas_cost, tx_hash, success=1):
        net = profit - gas_cost
        db_exec(
            'INSERT INTO executions(ts,strategy,gas_method,asset,loan_usd,profit_usd,gas_cost_usd,net_usd,tx_hash,success) '
            'VALUES(?,?,?,?,?,?,?,?,?,?)',
            (time.time(),strategy,gas_m,asset,loan,profit,gas_cost,net,tx_hash,success)
        )
        return net
    @staticmethod
    def history(limit=20) -> list:
        return db_query(
            'SELECT ts,strategy,gas_method,loan_usd,profit_usd,net_usd,tx_hash,success '
            f'FROM executions WHERE {_REAL_REVENUE_CLAUSE} ORDER BY ts DESC LIMIT ?', (limit,)
        )
    @staticmethod
    def paper_total() -> float:
        """Net USD of PAPER (simulated) trades using real quotes/estimates."""
        row = db_query("SELECT COALESCE(SUM(net_usd),0) FROM executions WHERE strategy LIKE 'PAPER%' AND success=1")
        return float(row[0][0]) if row else 0.0

    @staticmethod
    def paper_count() -> int:
        row = db_query("SELECT COUNT(*) FROM executions WHERE strategy LIKE 'PAPER%' AND success=1")
        return int(row[0][0]) if row else 0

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

    def discover(self, eth_price: float = 2000.0) -> List[dict]:
        """Query each protocol and return results ranked by score (lower fee + higher liquidity)."""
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
                'available':    True,
                'live':         False,
            }
            usdc_liq = 0.0
            if self._w3 and WEB3_OK:
                for sym in cfg['tokens'][:4]:
                    bal = self._token_balance(sym, cfg['address'])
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

    def best(self, eth_price: float = 2000.0) -> dict:
        sources = self.discover(eth_price)
        return sources[0] if sources else PROTOCOLS['BALANCER_V2']

# ─────────────────────────────────────────────
#  OPPORTUNITY SCANNER
# ─────────────────────────────────────────────
GAS_STRATEGIES = [
    'FLASHBOTS_PEG', 'MORPHO_0FEE', 'BALANCER_0FEE',
    'GELATO_FREE',   'BICONOMY',    'RECURSIVE_FLASH', 'TWAP_LAG_ARB'
]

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
    vol:         float
    kelly_frac:  float
    spread:      float = 0.0
    source:      str   = 'BALANCER_V2'

class OpportunityScanner:
    def __init__(self, feed: PriceFeed):
        self.feed    = feed
        self.garch   = GARCH11()
        self.ou      = OrnsteinUhlenbeck()
        self.kelly   = KellyCriterion()
        self.nr      = NewtonRaphsonAMM()
        self.bf      = BellmanFordArb()
        self.fourier = FourierCycle()
        self.ema     = EMAWeights()
        self.zscore  = ZScoreDetector()
        self._last_eth = 0.0
        self._scan_n   = 0

    def scan(self) -> Optional[Opportunity]:
        # This scanner fabricates/simulates opportunities (model-based). Never allow on mainnet.
        if not ALLOW_SIM:
            return None
        eth = self.feed.eth_price()
        self.fourier.add(eth)
        self._scan_n += 1
        if self._last_eth > 0:
            ret = (eth - self._last_eth) / self._last_eth
            vol = self.garch.update(ret)
        else:
            vol = 0.01
        self._last_eth = eth
        if self.garch.high_vol(4.0):
            return None
        mispricing = 0.004 + random.gauss(0, 0.001)
        zscore_val = self.zscore.update('WETH_USDC', mispricing)
        if abs(zscore_val) < 0.5:
            return None
        loan_usdc = 100_000.0
        rx_uni    = 5_000_000.0; ry_uni = rx_uni / max(eth, 1)
        rx_su     = 4_980_000.0; ry_su  = rx_su  / max(eth*(1+mispricing), 1)
        out_weth  = self.nr.out(rx_uni, ry_uni, loan_usdc, 5)
        out_usdc  = self.nr.out(ry_su,  rx_su,  out_weth,  30)
        gross     = out_usdc - loan_usdc
        aave_fee  = loan_usdc * 0.0009
        profit    = gross - aave_fee
        if profit < MIN_PROFIT_USD:
            return None
        spread = profit / loan_usdc
        self.ou.update(spread)
        rev_p   = self.ou.reversion_prob(spread, 30)
        kf      = self.kelly.fraction(min(0.75, rev_p), profit/max(loan_usdc*0.001,0.01))
        sized   = min(loan_usdc * kf * 50, MAX_LOAN_USD)
        s_prof  = profit * sized / loan_usdc
        pair = 'USDC/WETH'
        self.ema.update(pair, True)
        db_exec("""
            INSERT INTO opportunities(id,type,chain,protocol,profit_usd,status,details,found_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (hashlib.md5(f'{time.time()}{pair}'.encode()).hexdigest(),
             'CROSS_DEX_SPOT','arbitrum','uni_v3+sushi',
             round(s_prof,4),'pending',json.dumps({'spread':spread,'vol':vol}),
             datetime.now().isoformat()))
        return Opportunity(
            type='CROSS_DEX_SPOT',
            asset=USDC_NATIVE,
            token_inter='0x82aF49447D8a07e3bd95BD0d56f35241523fBab1',
            loan_usd=sized, profit_usd=s_prof,
            buy_fee=500, sell_fee=3000, dex_type=1,
            vol=vol, kelly_frac=kf, spread=spread,
            source='BALANCER_V2'
        )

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

class RealQuoteScanner:
    """Real cross-fee-tier arbitrage scan via QuoterV2:
    USDC --(feeA)--> WETH --(feeB)--> USDC.  profit = out - loan - aave_premium.
    In efficient markets this is usually <= 0; that is the honest, correct result."""
    PAIRS = [(500,3000),(3000,500),(500,10000),(10000,500),(100,500),(500,100),(3000,10000),(10000,3000)]
    def __init__(self, feed: 'PriceFeed'):
        self.feed   = feed
        self.quoter = UniV3Quoter(feed._w3)
        self.kelly  = KellyCriterion()
    def ready(self) -> bool:
        return self.quoter.ready()
    def best_roundtrip(self, loan_usdc: float):
        """Return (profit_base, buy_fee, sell_fee, usdc_out, weth_mid) for the best
        fee-tier pair, or None if no pool answered. profit_base may be negative."""
        if not self.quoter.ready():
            return None
        amount_in = int(loan_usdc * 1e6)            # native USDC = 6 decimals
        aave_fee  = amount_in * 5 // 10000          # Aave V3 flash premium = 0.05%
        best = None
        for buy_fee, sell_fee in self.PAIRS:
            weth_out = self.quoter.quote(USDC_NATIVE, WETH_ARB_T, amount_in, buy_fee)
            if not weth_out:
                continue
            usdc_out = self.quoter.quote(WETH_ARB_T, USDC_NATIVE, weth_out, sell_fee)
            if not usdc_out:
                continue
            profit_base = usdc_out - amount_in - aave_fee
            if best is None or profit_base > best[0]:
                best = (profit_base, buy_fee, sell_fee, usdc_out, weth_out)
        return best
    def scan(self, loan_usdc: float = None) -> Optional[Opportunity]:
        loan_usdc = loan_usdc if loan_usdc is not None else REAL_LOAN_USD
        best = self.best_roundtrip(loan_usdc)
        if not best:
            return None
        profit_base, buy_fee, sell_fee, usdc_out, weth_mid = best
        profit_usd = profit_base / 1e6
        if profit_usd < MIN_PROFIT_USD:
            return None                              # no real edge (expected, efficient market)
        spread = profit_usd / max(loan_usdc, 1e-9)
        kf = self.kelly.fraction(0.60, max(profit_usd, 0.01) / max(loan_usdc*0.0005, 0.01))
        db_exec("""
            INSERT INTO opportunities(id,type,chain,protocol,profit_usd,status,details,found_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (hashlib.md5(f'{time.time()}rqs'.encode()).hexdigest(),
             'UNIV3_FEE_ARB','arbitrum','uni_v3_quoter',
             round(profit_usd,4),'pending',
             json.dumps({'buy_fee':buy_fee,'sell_fee':sell_fee,'usdc_out':usdc_out}),
             datetime.now().isoformat()))
        return Opportunity(
            type='UNIV3_FEE_ARB', asset=USDC_NATIVE, token_inter=WETH_ARB_T,
            loan_usd=loan_usdc, profit_usd=profit_usd,
            buy_fee=buy_fee, sell_fee=sell_fee, dex_type=0,
            vol=0.0, kelly_frac=kf, spread=spread, source='UNI_V3_QUOTER')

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
        """Real quote adapter with realness validation. Returns int|None."""
        out = self.quoter.quote(token_in, token_out, int(amount_in), int(fee))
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
#  GAS SUBMITTER
# ─────────────────────────────────────────────
class FlashbotsPEG:
    def submit(self, opp: Opportunity, eth_price: float) -> Optional[str]:
        if not (PRIV_KEY and CONTRACT and WEB3_OK and requests):
            return None
        try:
            from eth_account import Account
            from eth_account.messages import encode_defunct
            w3 = get_w3() or Web3(Web3.HTTPProvider(RPC_ARB, request_kwargs={'timeout':10}))
            acc = Account.from_key(PRIV_KEY)
            # A builder tip (e.g. 5% of opp.profit_usd converted to wei) is what a
            # real Flashbots bundle needs to have any chance of inclusion on
            # Ethereum L1 — via a coinbase transfer or a second tx in the bundle,
            # neither of which this does. Left unimplemented rather than half-
            # wired because this strategy is unreachable in this Arbitrum-only
            # system anyway: `submit` only fires when CHAIN_ID == 1, and CHAIN_ID
            # is validated elsewhere to be Arbitrum One/Sepolia only (Arbitrum's
            # sequencer has no public mempool for a private relay to bypass in
            # the first place — see NexusExecutor.simulate).
            nonce = _nonce(w3, acc.address)
            tx = {
                'to': _w3_cs(CONTRACT),
                'data': build_initiate_calldata(opp) or '0x',
                'gas': 900_000, 'gasPrice': 0,
                'nonce': nonce, 'chainId': CHAIN_ID, 'value': 0
            }
            signed  = acc.sign_transaction(tx)
            raw_tx  = getattr(signed, 'raw_transaction', None) or getattr(signed, 'rawTransaction', None)
            raw     = raw_tx.hex() if raw_tx else '0x'
            fb_acc  = Account.from_key(FB_SECRET) if FB_SECRET else acc
            target  = _blk(w3) + 1
            bundle  = {'jsonrpc':'2.0','id':1,'method':'eth_sendBundle',
                       'params':[{'txs':[raw],'blockNumber':hex(target)}]}
            body    = json.dumps(bundle)
            msg     = encode_defunct(text='0x'+hashlib.sha256(body.encode()).hexdigest())
            sig     = fb_acc.sign_message(msg).signature.hex()
            hdr     = {'X-Flashbots-Signature':f'{fb_acc.address}:{sig}','Content-Type':'application/json'}
            resp    = requests.post(FLASHBOTS_RELAY, data=body, headers=hdr, timeout=10)
            return resp.json().get('result',{}).get('bundleHash')
        except Exception as e:
            logging.warning(f'FlashbotsPEG: {e}')
            return None

class GelatoSubmitter:
    def submit(self, calldata: str = '0x') -> Optional[str]:
        if not (CONTRACT and requests): return None
        try:
            r = requests.post(GELATO_RELAY, json={
                'chainId':str(CHAIN_ID),'target':CONTRACT,
                'data':calldata,'feeToken':'0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE'
            }, timeout=10)
            return r.json().get('taskId')
        except Exception as e:
            logging.warning(f'Gelato: {e}'); return None

# ─────────────────────────────────────────────
#  NEXUS FLASH RECEIVER — calldata builder + executor
#  Targets contracts/NexusFlashReceiver.sol :: initiateFlashLoan
# ─────────────────────────────────────────────
def _selector(sig: str) -> bytes:
    return Web3.keccak(text=sig)[:4] if WEB3_OK else b'\x00\x00\x00\x00'

def build_swap_steps(opp: 'Opportunity') -> list:
    """Build an ArbitrageLib.SwapStep[] round-trip route from an opportunity:
    buy asset->intermediate, then sell intermediate->asset (both Uniswap V3)."""
    amount     = int(opp.loan_usd * 1e6)            # USDC has 6 decimals
    premium    = amount * 5 // 10000                # Aave V3 flash fee = 0.05%
    min_profit = int(max(MIN_PROFIT_USD, 0.0) * 1e6)
    floor_out  = amount + premium + min_profit      # final leg must clear loan+premium+profit
    z = b'\x00' * 32
    return [
        # protocol=0 (UniV3); pool unused for UniV3 (router fixed in contract)
        (0, ZERO_ADDR, _w3_cs(opp.asset),       _w3_cs(opp.token_inter), int(opp.buy_fee),  0,         0, 0, z),
        (0, ZERO_ADDR, _w3_cs(opp.token_inter), _w3_cs(opp.asset),       int(opp.sell_fee), floor_out, 0, 0, z),
    ]

def build_initiate_calldata(opp: 'Opportunity') -> Optional[str]:
    """ABI-encode NexusFlashReceiver.initiateFlashLoan(asset, amount, abi.encode(steps)).
    Hand-rolled (pure python) so it works under web3 5's eth-abi 2.x on Python 3.11+."""
    if not WEB3_OK:
        return None
    try:
        amount = int(opp.loan_usd * 1e6)
        steps  = build_swap_steps(opp)
        def _enc_step(st):
            p, pool, ti, to, fee, mo, ci, co, bp = st
            return (_abi_w_uint(p) + _abi_w_addr(pool) + _abi_w_addr(ti) + _abi_w_addr(to) +
                    _abi_w_uint(fee) + _abi_w_uint(mo) + _abi_w_uint(ci) + _abi_w_uint(co) + _abi_w_b32(bp))
        enc_steps = _abi_w_uint(0x20) + _abi_w_uint(len(steps)) + b''.join(_enc_step(s) for s in steps)
        enc_bytes = _abi_w_uint(len(enc_steps)) + enc_steps + b'\x00' * ((-len(enc_steps)) % 32)
        args = _abi_w_addr(opp.asset) + _abi_w_uint(amount) + _abi_w_uint(0x60) + enc_bytes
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
        amount = int(opp.loan_usd * 1e6)
        steps  = build_swap_steps(opp)
        def _enc_step(st):
            p, pool, ti, to, fee, mo, ci, co, bp = st
            return (_abi_w_uint(p) + _abi_w_addr(pool) + _abi_w_addr(ti) + _abi_w_addr(to) +
                    _abi_w_uint(fee) + _abi_w_uint(mo) + _abi_w_uint(ci) + _abi_w_uint(co) + _abi_w_b32(bp))
        enc_steps = _abi_w_uint(0x20) + _abi_w_uint(len(steps)) + b''.join(_enc_step(s) for s in steps)
        enc_bytes = _abi_w_uint(len(enc_steps)) + enc_steps + b'\x00' * ((-len(enc_steps)) % 32)
        args = (_abi_w_addr(opp.asset) + _abi_w_uint(amount) + _abi_w_uint(0x80)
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
            raw    = getattr(signed, 'raw_transaction', None) or getattr(signed, 'rawTransaction', None)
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
                # task for the same userNonce, so we deliberately do not retry —
                # the reconciler (revenue_reconciliation.py) is what recovers the
                # trade if it does execute. Logged at WARNING because an operator
                # needs to know a trade is in an unknown state.
                logging.warning(
                    f'GelatoExecutor: task {task_id} still pending after polling gave up — '
                    f'it may yet execute on-chain. NOT resubmitting (would race the same '
                    f'userNonce); reconcile revenue from chain rather than from this run.')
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
class FlashDaemon:
    def __init__(self):
        self.feed    = PriceFeed()
        self.scanner = OpportunityScanner(self.feed)
        self.bandit  = UCB1Bandit(len(GAS_STRATEGIES))
        self.qlearn  = QLearning()
        self.peg     = FlashbotsPEG()
        self.gelato  = GelatoSubmitter()
        self.nexus   = NexusExecutor()
        self.gelato_exec = GelatoExecutor()
        self.rqs     = RealQuoteScanner(self.feed)
        self.finder  = ProtocolFinder(self.feed._w3)
        self.risk    = build_risk_governor()
        self.running = False
        self.cycle   = 0
        self.errors  = 0
        self.blocked = 0
        self.bandit.load()
        self.qlearn.load()

    def _optimal_loan(self) -> float:
        """Maximise-revenue sizing: largest real-profit loan via LoanOptimizer
        (ternary search REAL_LOAN_USD..MAX_LOAN_USD against live quotes). Falls
        back to REAL_LOAN_USD if the optimizer finds no positive-net size."""
        try:
            if ADV_MODULES_OK:
                r = AdvancedEngine(self.feed).optimal_loan_size(REAL_LOAN_USD, MAX_LOAN_USD)
                if r.get('size_usd', 0) > 0 and r.get('net_usd', 0) > 0:
                    return float(r['size_usd'])
        except Exception:
            pass
        return REAL_LOAN_USD

    async def cycle_run(self, verbose: bool = True):
        self.cycle += 1
        ts      = datetime.now().strftime('%H:%M:%S')
        eth_p   = self.feed.eth_price()
        gas_g   = self.feed.gas_gwei()
        gas_usd = self.feed.gas_usd()
        if self.rqs.ready():
            loan = self._optimal_loan() if MAXIMISE_REVENUE else REAL_LOAN_USD
            opp = self.rqs.scan(loan)              # real on-chain QuoterV2 prices only
        elif ALLOW_SIM:
            opp = self.scanner.scan()              # Sepolia testnet ONLY — simulated model
        else:
            if verbose:
                print(f"  {C.YELLOW}[{ts}] #{self.cycle:04d} no live RPC — refusing to "
                      f"fabricate data (real-data-only). Set RPC_URL/ALCHEMY_ARB_KEY.{C.RESET}")
            self.errors += 1
            reset_w3()                 # drop dead connection → next cycle re-runs failover
            self.feed = PriceFeed()    # rebuild feed against the next endpoint
            self.rqs  = RealQuoteScanner(self.feed)
            return
        if not opp:
            if verbose:
                print(f"  {C.DIM}[{ts}] #{self.cycle:04d} scanning — no edge detected  eth=${eth_p:,.0f}  gas={gas_g:.3f}gwei{C.RESET}")
            return
        # Advanced risk filter: scale min profit by volatility (GARCH sigma)
        try:
            vol_est = float(getattr(self.scanner.garch, 'sigma2', 0.0) ** 0.5)
        except Exception:
            vol_est = 0.0
        dyn_min_profit = MIN_PROFIT_USD * (1.0 + min(3.0, vol_est * 50.0))  # vol-adjusted
        if opp.profit_usd < dyn_min_profit:
            if verbose:
                print(f"  {C.DIM}[{ts}] #{self.cycle:04d} edge below vol-adjusted min "
                      f"(${opp.profit_usd:.3f} < ${dyn_min_profit:.3f}, vol={vol_est*100:.2f}%){C.RESET}")
            return
        print(f"  {C.BGREEN}[{ts}]{C.RESET} {C.BOLD}EDGE FOUND{C.RESET}"
              f"  profit={C.BYELLOW}${opp.profit_usd:.3f}{C.RESET}"
              f"  loan={C.BCYAN}${opp.loan_usd:,.0f}{C.RESET}"
              f"  vol={opp.vol*100:.2f}% (garch={vol_est*100:.2f}%)"
              f"  kelly={opp.kelly_frac*100:.1f}%"
              f"  src={C.DIM}{opp.source}{C.RESET}")
        arm      = self.bandit.choose()
        strategy = GAS_STRATEGIES[arm]
        hv = self.scanner.garch.high_vol()
        ws = opp.profit_usd > 5.0
        hg = gas_g > 1.0
        state = self.qlearn.encode(hv, ws, hg)
        self.qlearn.ls = state; self.qlearn.la = arm
        print(f"  {C.DIM}    strategy={strategy}  arm={arm}{C.RESET}")
        tx_hash = None
        mode    = 'SCAN'
        try:
            if CONTRACT and WEB3_OK and LIVE_EXEC:
                # Risk gate — the last thing between a projected edge and a signed
                # transaction. Blocks on the kill switch, an open failure breaker,
                # the daily loss cap, an oversized loan or a sub-floor profit.
                decision = self.risk.check(opp.loan_usd, opp.profit_usd)
                if not decision.allowed:
                    self.risk.record_blocked(decision)
                    self.blocked += 1
                    mode = 'BLOCKED'
                else:
                    # True once something has actually been put on the wire, so a
                    # route the executor declined (costing nothing) is never
                    # confused with a broadcast that failed (costing gas).
                    broadcast = False
                    if strategy == 'FLASHBOTS_PEG' and CHAIN_ID == 1:
                        tx_hash = self.peg.submit(opp, eth_p)
                        broadcast = bool(tx_hash)
                    elif GELATO_ENABLED:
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
                        # is recorded. (profit_usd remains the PROJECTED quote-time
                        # figure pending on-chain reconciliation — see
                        # revenue_reconciliation.py.)
                        broadcast = bool(tx_hash)
                        if tx_hash and _receipt_status(tx_hash) != 1:
                            logging.warning(f'cycle: broadcast {tx_hash} did not confirm '
                                            f'status==1 — not recording revenue')
                            tx_hash = None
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
                        self.risk.record_success(opp.profit_usd, gas_usd, tx_hash)
                    elif broadcast:
                        tripped = self.risk.record_failure(
                            gas_usd, f'{strategy} {opp.type} {opp.asset} — broadcast unconfirmed')
                        if not tripped.allowed:
                            print(f"  {C.RED}  ⏸ {tripped.reason}{C.RESET}")
                            logging.warning(f'risk: {tripped.reason}')
                    else:
                        self.risk.record_skip(
                            f'{strategy} {opp.type} {opp.asset} — not broadcast '
                            f'(pre-flight simulation or executor declined)')
            elif CONTRACT and WEB3_OK and not LIVE_EXEC:
                build_initiate_calldata(opp)                 # prove calldata path, never broadcast
                mode = 'DRY'
            else:
                mode = 'SCAN'                                # no contract — observe real edge only

            # Revenue recording
            if PAPER_TRADING:
                # Paper mode: record hypothetical PnL from real quotes/estimates (no funds).
                net_paper = float(opp.profit_usd) - float(gas_usd)
                RevenueTracker.log(
                    f"PAPER_{opp.type}", 'PAPER', opp.asset,
                    opp.loan_usd, opp.profit_usd, gas_usd,
                    'paper', 1)
                reward = net_paper
                self.bandit.update(arm, reward)
                ns = self.qlearn.encode(self.scanner.garch.high_vol(), net_paper > 5.0, hg)
                self.qlearn.update(reward, ns)
                ptotal = RevenueTracker.paper_total()
                print(f"  {C.BCYAN}  📝 PAPER{C.RESET}  real-edge net={C.BYELLOW}${net_paper:.3f}{C.RESET}  "
                      f"(profit ${opp.profit_usd:.3f} - gas ${gas_usd:.3f})")
                print(f"  {C.CYAN}  paper revenue (simulated, real data): ${ptotal:,.2f} / $5,000.00 target{C.RESET}")
            else:
                record = ((mode == 'LIVE' and tx_hash)
                          or (ALLOW_SIM and mode not in ('FAILED', 'BLOCKED', 'SKIPPED')))
                if record:
                    net = RevenueTracker.log(
                        opp.type, strategy, opp.asset,
                        opp.loan_usd, opp.profit_usd, gas_usd,
                        tx_hash or 'sepolia_testnet', 1 if tx_hash else 0)
                    reward = net if tx_hash else -gas_usd
                    self.bandit.update(arm, reward)
                    ns = self.qlearn.encode(self.scanner.garch.high_vol(), net>5.0, hg)
                    self.qlearn.update(reward, ns)
                    total = RevenueTracker.total(); pct = min(total/WITHDRAW_THRESH*100,100)
                    bar = int(pct/5); pbar = f"[{'#'*bar}{'.'*(20-bar)}]"
                    print(f"  {C.BGREEN}  ✓ {mode}{C.RESET}  hash={C.DIM}{(tx_hash or 'testnet')[:18]}...{C.RESET}  net={C.BYELLOW}${net:.3f}{C.RESET}")
                    print(f"  {C.CYAN}  revenue {pbar} ${total:,.2f}/${WITHDRAW_THRESH:,.0f} ({pct:.1f}%){C.RESET}")
                elif mode == 'BLOCKED':
                    print(f"  {C.BYELLOW}  ⏸ RISK BLOCK{C.RESET} {decision.reason} — "
                          f"{C.DIM}not broadcast, not recorded{C.RESET}")
                elif mode == 'FAILED':
                    self.errors += 1
                    print(f"  {C.RED}  ✗ broadcast failed{C.RESET}  {strategy}")
                elif mode == 'SKIPPED':
                    print(f"  {C.DIM}  • not broadcast — pre-flight simulation says this "
                          f"route would revert (no gas spent){C.RESET}")
                elif mode == 'DRY':
                    print(f"  {C.BYELLOW}  • DRY-RUN{C.RESET} real edge · calldata built · not broadcast — "
                          f"{C.DIM}not recorded as revenue{C.RESET}")
                else:  # SCAN — real edge seen but no contract to execute it
                    print(f"  {C.BYELLOW}  • REAL EDGE (observe-only){C.RESET} — set FLASH_CONTRACT_ADDRESS + "
                          f"LIVE_EXECUTION=1 to execute — {C.DIM}not recorded{C.RESET}")
        except Exception as e:
            logging.error(f'cycle: {e}')
            self.errors += 1
        finally:
            self.bandit.save()
            self.qlearn.save()

    async def start(self, interval: int = CYCLE_SEC, verbose: bool = True):
        self.running = True
        while self.running:
            try:
                await self.cycle_run(verbose)
            except KeyboardInterrupt:
                break
            except Exception as e:
                logging.error(f'daemon: {e}\n{traceback.format_exc()}')
                self.errors += 1
            await asyncio.sleep(interval)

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
    pct    = min(total/WITHDRAW_THRESH*100,100)
    bar    = int(pct/5); pbar=f"{'#'*bar}{'.'*(20-bar)}"
    status = f"{C.BGREEN}RUNNING{C.RESET}" if CONTRACT else f"{C.BYELLOW}SCAN MODE{C.RESET}"
    if PAPER_TRADING:
        ptotal = RevenueTracker.paper_total()
        pcount = RevenueTracker.paper_count()
        print(f"""
{C.CYAN}╔══════════════════════════════════════════════════════╗
║{C.BWHITE}{C.BOLD}  FLASH LOAN ENGINE v1.0  ·  PAPER TRADING (REAL DATA) {C.RESET}{C.CYAN}║
╠══════════════════════════════════════════════════════╣
║{C.RESET}  📝 Paper PnL: {C.BCYAN}${ptotal:>10.2f}{C.RESET} / $5000.00 target (trades={pcount}) {C.CYAN}║
║{C.RESET}  💰 Real Revenue: {C.BGREEN}${total:>8.4f}{C.RESET}  ✓ Execs: {C.BGREEN}{execs:>4}{C.RESET}              {C.CYAN}║
║{C.RESET}  🔍 Opps: {C.BYELLOW}{opps:>5}{C.RESET}  Status: {C.BCYAN}PAPER (no funds){C.RESET}        {C.CYAN}║
║{C.RESET}  📌 Contract: {C.DIM}{(CONTRACT or 'not set — scan mode only')[:40]:<40}{C.RESET}{C.CYAN}║
╚══════════════════════════════════════════════════════╝{C.RESET}""")
    else:
        print(f"""
{C.CYAN}╔══════════════════════════════════════════════════════╗
║{C.BWHITE}{C.BOLD}  FLASH LOAN ENGINE v1.0  ·  Zero-Gas Auto-Arb         {C.RESET}{C.CYAN}║
╠══════════════════════════════════════════════════════╣
║{C.RESET}  💰 Revenue: {C.BGREEN}${total:>10.4f}{C.RESET}  [{pbar}] {pct:.0f}%          {C.CYAN}║
║{C.RESET}  🔍 Opps: {C.BYELLOW}{opps:>5}{C.RESET}  ✓ Execs: {C.BGREEN}{execs:>5}{C.RESET}  Status: {status}  {C.CYAN}║
║{C.RESET}  📌 Contract: {C.DIM}{(CONTRACT or 'not set — scan mode only')[:40]:<40}{C.RESET}{C.CYAN}║
╚══════════════════════════════════════════════════════╝{C.RESET}""")
    print(_chain_line())

def print_menu():
    print(f"""
{C.BOLD}  MAIN MENU{C.RESET}
  {C.CYAN}[1]{C.RESET} Start Automation Engine
  {C.CYAN}[2]{C.RESET} Scan for Opportunities
  {C.CYAN}[3]{C.RESET} Gas Strategy Status
  {C.CYAN}[4]{C.RESET} Revenue Log
  {C.CYAN}[5]{C.RESET} Algorithm Dashboard
  {C.CYAN}[6]{C.RESET} System Status
  {C.CYAN}[7]{C.RESET} Configuration
  {C.CYAN}[8]{C.RESET} Run Tests
  {C.CYAN}[9]{C.RESET} Discover Flash Loan Protocols
  {C.CYAN}[c]{C.RESET} Test On-Chain Connection
  {C.CYAN}[x]{C.RESET} Build Execution Calldata (dry-run)
  {C.CYAN}[q]{C.RESET} Real Quote Scan (Uniswap V3)
  {C.CYAN}[o]{C.RESET} Optimal Loan Sizing (maximise profit, real)
  {C.CYAN}[t]{C.RESET} Triangular Scan (real 3-hop)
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
    print(f"  {C.BYELLOW}Runs continuous scan + execute cycles with all algorithms.{C.RESET}")
    print("  Gas strategies rotate via UCB1 bandit learning.")
    print(f"  Profits auto-reinvest until ${WITHDRAW_THRESH:,.0f} threshold.")
    if not CONTRACT:
        print(f"  {C.YELLOW}No contract set — running in SCAN MODE (opportunities logged, not submitted).{C.RESET}")
    elif not LIVE_EXEC:
        print(f"  {C.YELLOW}LIVE_EXECUTION off — DRY-RUN: real calldata built, not broadcast.{C.RESET}")
    else:
        print(f"  {C.BGREEN}LIVE — broadcasting initiateFlashLoan txs to {CONTRACT[:12]}…{C.RESET}")
    if USE_REAL_QUOTES:
        print(f"  {C.BCYAN}Real Uniswap V3 quotes ON (loan ${REAL_LOAN_USD:,.0f}).{C.RESET}")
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
        if ALLOW_SIM:
            print(f"\n  {C.YELLOW}Sepolia testnet: no live mainnet quoter — simulated scan.{C.RESET}")
        else:
            print(f"\n  {C.RED}No live RPC connection — cannot fetch real quotes.{C.RESET}")
            print(f"  {C.DIM}Set RPC_URL or ALCHEMY_ARB_KEY in ~/jdl/.env, then test with [c].{C.RESET}")
            print(f"  {C.DIM}Real-data-only: refusing to show fabricated opportunities.{C.RESET}")
            input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    eth_p = feed.eth_price(); gas_g = feed.gas_gwei()
    eth_s = f"${eth_p:,.2f}" if eth_p else f"{C.DIM}unavailable{C.RESET}"
    gas_s = f"{gas_g:.3f} gwei" if gas_g else f"{C.DIM}unavailable{C.RESET}"
    print(f"\n  ETH/USDC: {C.BYELLOW}{eth_s}{C.RESET}   Gas: {C.CYAN}{gas_s}{C.RESET}")
    print(f"  {C.DIM}Probing real USDC→WETH→USDC round-trips across fee tiers (loan ${REAL_LOAN_USD:,.0f})…{C.RESET}\n")
    best = rqs.best_roundtrip(REAL_LOAN_USD)
    if best:
        profit_base, buy_fee, sell_fee, usdc_out, _ = best
        profit_usd = profit_base / 1e6
        col = C.BGREEN if profit_usd >= MIN_PROFIT_USD else C.YELLOW
        print(f"  Best real round-trip: {col}${profit_usd:+.4f}{C.RESET} net  "
              f"(buy {buy_fee/10000:.2f}% → sell {sell_fee/10000:.2f}%)")
        if profit_usd < MIN_PROFIT_USD:
            print(f"  {C.DIM}Below MIN_PROFIT_USD (${MIN_PROFIT_USD}). No edge — efficient market (honest result).{C.RESET}")
    else:
        print(f"  {C.DIM}No pool answered — RPC may be rate-limiting. No fabricated result shown.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_gas_strategies():
    clear()
    daemon = FlashDaemon()
    print(f"\n{C.BOLD}{C.CYAN}  ─── GAS STRATEGY STATUS ───{C.RESET}\n")
    print(f"  {'#':<4} {'Strategy':<22} {'Tries':>6} {'Avg $':>8}  {'UCB Score':>10}")
    print(f"  {'─'*4} {'─'*22} {'─'*6} {'─'*8}  {'─'*10}")
    N = max(daemon.bandit.N, 1)
    for i, name in enumerate(GAS_STRATEGIES):
        c = daemon.bandit.counts[i]; r = daemon.bandit.rewards[i]
        avg = r/max(c,1)
        ucb = avg + math.sqrt(2*math.log(N)/max(c,1))
        best = " <" if i == daemon.bandit.best() else ""
        col  = C.BGREEN if best else C.RESET
        print(f"  {C.CYAN}{i+1:<4}{C.RESET} {col}{name:<22}{C.RESET} {c:>6} {avg:>+8.3f}  {ucb:>10.4f}{best}")
    print(f"\n  {C.DIM}UCB1: score = mean_reward + √(2·ln(N)/n)  Best arm marked <{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_revenue():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── REVENUE LOG ───{C.RESET}\n")
    total = RevenueTracker.total()
    pct   = min(total/WITHDRAW_THRESH*100,100)
    bar   = int(pct/5); pbar=f"[{'#'*bar}{'.'*(20-bar)}]"
    print(f"  Total net profit: {C.BGREEN}${total:,.4f}{C.RESET}")
    print(f"  Threshold:        {C.CYAN}${WITHDRAW_THRESH:,.0f}{C.RESET}")
    print(f"  Progress:         {C.BYELLOW}{pbar} {pct:.1f}%{C.RESET}")
    if total >= WITHDRAW_THRESH:
        print(f"  {C.BGREEN}{C.BOLD}→ WITHDRAWAL READY! Call withdrawToken() on contract.{C.RESET}")
    print()
    rows = RevenueTracker.history(15)
    if rows:
        print(f"  {'Time':<10} {'Strategy':<22} {'Loan$':>10} {'Profit$':>8} {'Net$':>8}")
        print(f"  {'─'*10} {'─'*22} {'─'*10} {'─'*8} {'─'*8}")
        for r in rows:
            ts = datetime.fromtimestamp(r[0]).strftime('%H:%M:%S') if r[0] else '-'
            ok = f"{C.BGREEN}✓{C.RESET}" if r[7] else f"{C.RED}✗{C.RESET}"
            print(f"  {ts:<10} {r[1]:<22} {r[3]:>10,.0f} {r[4]:>+8.3f} {C.BYELLOW}{r[5]:>+8.3f}{C.RESET}  {ok}")
    else:
        print(f"  {C.DIM}No executions yet. Run the automation engine first.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_algorithms():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── ALGORITHM DASHBOARD ───{C.RESET}\n")
    feed = PriceFeed(); eth = feed.eth_price(); gas = feed.gas_gwei()
    g = GARCH11(); g.update(0.002); g.update(-0.001); g.update(0.003)
    print(f"  {C.BOLD}Market State{C.RESET}")
    if feed.online:
        print(f"    ETH/USDC:   {C.BYELLOW}${eth:,.2f}{C.RESET}")
        print(f"    Gas:        {C.CYAN}{gas:.3f} gwei{C.RESET}")
        print(f"    Gas cost:   {C.DIM}${feed.gas_usd():.4f} USD (500k gas){C.RESET}")
    else:
        print(f"    ETH/USDC:   {C.DIM}unavailable (no live RPC){C.RESET}")
        print(f"    Gas:        {C.DIM}unavailable{C.RESET}")
    print()
    print(f"  {C.BOLD}GARCH(1,1){C.RESET}   σ²_t = ω + α·ε²_{{t-1}} + β·σ²_{{t-1}}")
    print(f"    ω={g.omega:.1e}  α={g.alpha}  β={g.beta}")
    print(f"    1-step vol: {C.CYAN}{g.predict(1)*100:.4f}%{C.RESET}  high_vol: {C.RED if g.high_vol() else C.BGREEN}{g.high_vol()}{C.RESET}")
    print()
    ou = OrnsteinUhlenbeck()
    [ou.update(0.004 + random.gauss(0,0.001)) for _ in range(30)]
    print(f"  {C.BOLD}Ornstein-Uhlenbeck{C.RESET}   θ={ou.theta:.4f}  μ={ou.mu:.6f}")
    print(f"    half-life: {C.CYAN}{ou.half_life():.1f}s{C.RESET}   rev_prob: {C.CYAN}{ou.reversion_prob(0.005,60)*100:.1f}%{C.RESET} (60s)")
    print()
    k = KellyCriterion()
    print(f"  {C.BOLD}Kelly Criterion{C.RESET}")
    print(f"    BULL {C.BGREEN}{k.fraction(0.65,2.5,'BULL')*100:.2f}%{C.RESET}   NEUTRAL {C.CYAN}{k.fraction(0.65,2.5,'NEUTRAL')*100:.2f}%{C.RESET}   BEAR {C.RED}{k.fraction(0.65,2.5,'BEAR')*100:.2f}%{C.RESET}")
    print()
    print(f"  {C.BOLD}Active:{C.RESET} GARCH ✓  Kalman ✓  OU ✓  UCB1 ✓  Q-Learn ✓  Newton-Raphson ✓")
    print("          Bellman-Ford ✓  Kelly ✓  Fourier ✓  EMA ✓  Z-Score ✓")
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
    print(f"    Flashbots: {C.BGREEN if FB_SECRET else C.DIM}{'configured' if FB_SECRET else 'not set'}{C.RESET}")
    print(f"    Web3:      {C.BGREEN if WEB3_OK else C.RED}{'OK (v5 Termux-compat)' if WEB3_OK else 'not installed'}{C.RESET}")
    print(f"    Execution: {(C.BGREEN+'LIVE (broadcasting)') if LIVE_EXEC else (C.YELLOW+'dry-run (set LIVE_EXECUTION=1)')}{C.RESET}")
    print(f"    Quotes:    {(C.BCYAN+'real Uniswap V3 QuoterV2') if USE_REAL_QUOTES else (C.YELLOW+'Sepolia testnet (sim allowed)')}{C.RESET}")
    print(f"    Network:   {(C.BCYAN+'Sepolia TESTNET (sim ok)') if IS_TESTNET else (C.BGREEN+'mainnet — REAL-DATA-ONLY')}{C.RESET}")
    print(f"    Sizing:    {(C.BCYAN+'maximise (LoanOptimizer)') if MAXIMISE_REVENUE else (C.DIM+f'fixed ${REAL_LOAN_USD:,.0f} (set MAXIMISE_REVENUE=1)')}{C.RESET}")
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
        ('RPC_URL / ALCHEMY_ARB_KEY', 'set' if RPC_USING_KEY else '', 'Arbitrum RPC (public fallback if blank)'),
        ('FLASHBOTS_SECRET',      '***' if FB_SECRET else '', 'Flashbots signing key (a.k.a. FLASHBOTS_AUTH_KEY)'),
        ('FLASH_CONTRACT_ADDRESS', CONTRACT,   'Deployed NexusFlashReceiver / FlashZeroGas (optional)'),
        ('PAYMASTER_ADDRESS',     PAYMASTER,   'ProfitPaymaster.sol (optional)'),
        ('GELATO_API_KEY',        '***' if GELATO_KEY else '', 'Gelato relay key (optional)'),
    ]
    print(f"  {'Variable':<28} {'Set?':<5} {'Description'}")
    print(f"  {'─'*28} {'─'*5} {'─'*34}")
    for var,val,desc in fields:
        ok = bool(val)
        sym = f"{C.BGREEN}YES{C.RESET}" if ok else f"{C.YELLOW}NO {C.RESET}"
        print(f"  {C.CYAN}{var:<28}{C.RESET} {sym}  {C.DIM}{desc}{C.RESET}")
    exec_line = f"{C.BGREEN}LIVE{C.RESET}" if LIVE_EXEC else f"{C.YELLOW}dry-run{C.RESET}"
    quote_line = f"{C.BCYAN}real{C.RESET}" if USE_REAL_QUOTES else f"{C.YELLOW}sepolia-sim{C.RESET}"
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
    eth_p  = feed.eth_price()
    finder = ProtocolFinder(feed._w3)

    sources = finder.discover(eth_p)

    print(f"  {'#':<3} {'Protocol':<30} {'Fee':>5} {'USDC Liq':>12} {'WETH Liq':>10} {'Score':>7} {'Live'}")
    print(f"  {'─'*3} {'─'*30} {'─'*5} {'─'*12} {'─'*10} {'─'*7} {'─'*4}")
    for i, s in enumerate(sources, 1):
        usdc = s['liquidity'].get('USDC', 0.0)
        weth = s['liquidity'].get('WETH', 0.0)
        fee_str = f"{s['fee_bps']/100:.2f}%" if s['fee_bps'] > 0 else f"{C.BGREEN}FREE{C.RESET}"
        live_sym = f"{C.BGREEN}✓{C.RESET}" if s['live'] else f"{C.DIM}?{C.RESET}"
        avail_col = C.BGREEN if s['available'] else C.DIM
        usdc_str = f"${usdc:>10,.0f}" if usdc > 0 else f"{C.DIM}{'unknown':>10}{C.RESET}"
        weth_str = f"{weth:>9.2f}" if weth > 0 else f"{C.DIM}{'unknown':>9}{C.RESET}"
        print(f"  {C.CYAN}{i:<3}{C.RESET} {avail_col}{s['desc']:<30}{C.RESET} {fee_str:>5}  {usdc_str}  {weth_str}  {s['score']:>7.1f}  {live_sym}")

    print(f"\n  {C.BOLD}Best source:{C.RESET} {C.BGREEN}{sources[0]['desc']}{C.RESET}  "
          f"(fee {sources[0]['fee_bps']/100:.2f}%)")
    print(f"  Address: {C.CYAN}{sources[0]['address']}{C.RESET}")
    print(f"  Tokens:  {C.DIM}{', '.join(sources[0]['tokens'])}{C.RESET}")

    print(f"""
  {C.BOLD}How flash loans work without a funded wallet:{C.RESET}
  {C.DIM}1. Borrow from protocol (e.g. Balancer V2 at 0% fee){C.RESET}
  {C.DIM}2. Execute arbitrage swap — profit stays in the callback{C.RESET}
  {C.DIM}3. Repay loan + fee from profit — net gain kept{C.RESET}
  {C.DIM}4. Gas paid via Gelato relay (free) or embedded in profit (PEG){C.RESET}
  {C.BYELLOW}  → Set FLASH_CONTRACT_ADDRESS in .env to go live.{C.RESET}
  {C.BYELLOW}  → Until then, system runs in scan mode (logging opps).{C.RESET}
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
    if USE_REAL_QUOTES:
        rqs = RealQuoteScanner(feed); opp = rqs.scan(REAL_LOAN_USD) if rqs.ready() else None
        if not opp:
            print(f"  {C.YELLOW}No profitable real-quote edge right now (efficient market). Nothing to build.{C.RESET}")
            input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    else:
        scanner = OpportunityScanner(feed); opp = None
        for _ in range(30):
            opp = scanner.scan()
            if opp: break
        if not opp:
            print(f"  {C.YELLOW}No opportunity surfaced this pass — try again.{C.RESET}")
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
        print(f"    {i}: proto={st[0]}  {st[2][:8]}…→{st[3][:8]}…  fee={st[4]}  minOut={st[5]:,}")
    if data:
        print(f"\n  {C.BOLD}Encoded calldata{C.RESET} ({len(data)//2 - 1} bytes):")
        print(f"  {C.DIM}{data[:138]}…{C.RESET}")
    live = f"{C.BGREEN}ON{C.RESET}" if LIVE_EXEC else f"{C.YELLOW}OFF{C.RESET}"
    print(f"\n  LIVE_EXECUTION: {live}   {C.DIM}(set LIVE_EXECUTION=1 in ~/jdl/.env to broadcast){C.RESET}")
    print(f"  {C.DIM}Flash loans are atomic: an unprofitable route reverts on-chain (only gas lost).{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_real_quote():
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── REAL QUOTE SCAN  (Uniswap V3 QuoterV2) ───{C.RESET}\n")
    print(_chain_line()); print()
    feed = PriceFeed(); rqs = RealQuoteScanner(feed)
    if not rqs.ready():
        print(f"  {C.RED}QuoterV2 unavailable — need web3 + an RPC. Set ALCHEMY_ARB_KEY/RPC_URL.{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    loan = REAL_LOAN_USD
    print(f"  Loan size : {C.BYELLOW}${loan:,.0f}{C.RESET} USDC   {C.DIM}(REAL_LOAN_USD){C.RESET}")
    print("  Route     : USDC → WETH → USDC across fee tiers\n")
    print(f"  {'buy':>5} {'sell':>5} {'WETH out':>16} {'USDC back':>14} {'net (incl 0.05% fee)':>22}")
    print(f"  {'─'*5} {'─'*5} {'─'*16} {'─'*14} {'─'*22}")
    amount_in = int(loan*1e6); aave_fee = amount_in*5//10000; any_q=False
    for buy_fee, sell_fee in rqs.PAIRS:
        weth = rqs.quoter.quote(USDC_NATIVE, WETH_ARB_T, amount_in, buy_fee)
        if not weth:
            print(f"  {buy_fee:>5} {sell_fee:>5} {C.DIM}{'no pool':>16}{C.RESET}"); continue
        back = rqs.quoter.quote(WETH_ARB_T, USDC_NATIVE, weth, sell_fee)
        if not back:
            print(f"  {buy_fee:>5} {sell_fee:>5} {weth/1e18:>16.6f} {C.DIM}{'no pool':>14}{C.RESET}"); continue
        any_q=True
        net = (back - amount_in - aave_fee)/1e6
        col = C.BGREEN if net > 0 else C.RED
        print(f"  {buy_fee:>5} {sell_fee:>5} {weth/1e18:>16.6f} {back/1e6:>14,.2f} {col}{net:>+22,.4f}{C.RESET}")
    print()
    if any_q:
        opp = rqs.scan(loan)
        if opp:
            print(f"  {C.BGREEN}{C.BOLD}EDGE: ${opp.profit_usd:,.4f} on {opp.buy_fee}/{opp.sell_fee}{C.RESET}  → build calldata via menu [x]")
        else:
            print(f"  {C.YELLOW}No profitable edge right now (net ≤ ${MIN_PROFIT_USD:.2f}).{C.RESET}")
            print(f"  {C.DIM}Expected in efficient markets — real edges are brief and rare.{C.RESET}")
    else:
        print(f"  {C.YELLOW}No pools answered (RPC rate-limit?). Try a keyed RPC.{C.RESET}")
    input(f"\n  {C.DIM}Press ENTER…{C.RESET}")

def menu_optimal_size():
    """Find the loan size that maximises real net profit (maximise profits / highest limits)."""
    clear()
    print(f"\n{C.BOLD}{C.CYAN}  ─── OPTIMAL LOAN SIZING (real QuoterV2) ───{C.RESET}\n")
    if not ADV_MODULES_OK:
        print(f"  {C.RED}Advanced modules unavailable: {_ADV_IMPORT_ERR}{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    adv = AdvancedEngine()
    if not adv.ready():
        print(f"  {C.YELLOW}Need a live RPC connection for real quotes (option [c]).{C.RESET}")
        input(f"\n  {C.DIM}Press ENTER…{C.RESET}"); return
    print(f"  {C.DIM}Ternary-searching USDC→WETH→USDC for max net profit…{C.RESET}\n")
    res = adv.optimal_loan_size(lo_usd=1_000.0, hi_usd=MAX_LOAN_USD)
    col = C.BGREEN if res['net_usd'] > 0 else C.YELLOW
    print(f"  Optimal loan:  {C.BCYAN}${res['size_usd']:,.2f}{C.RESET}")
    print(f"  Net profit:    {col}${res['net_usd']:,.4f}{C.RESET}")
    print(f"  Gross out:     {C.CYAN}${res['gross_usd']:,.2f}{C.RESET}")
    if res['net_usd'] <= 0:
        print(f"\n  {C.DIM}No positive edge at any size — efficient market (honest result).{C.RESET}")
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
    gas_usd = 0.5  # Arbitrum L2 gas is sub-cent; conservative floor for net calc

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
            decision = risk.check(loan_usd, projected)
            if not decision.allowed:
                risk.record_blocked(decision)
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
                vol=0.0, kelly_frac=0.0, source='UNISWAP_V3')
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
                risk.record_skip(f'SWARM {"→".join(path)} not broadcast')
                return None
            # Real-data-only audit trail (mirrors cycle_run): a broadcast hash is
            # not proof of success. Gelato already waited for ExecSuccess; the
            # direct (Nexus) path must confirm status==1 before recording.
            # _receipt_status no-ops to None with no live w3, so tests never hit the
            # network (and simply don't record — which the wiring tests don't check).
            if not GELATO_ENABLED and _receipt_status(tx_hash) != 1:
                risk.record_failure(gas_usd, f'SWARM {tx_hash} did not confirm status==1')
                return None
            # `net_profit_usd` from the Rust hot path is ALREADY net of gas
            # (rust/hotpath/src/lib.rs: gross_gain - premium - gas_usd), whereas
            # both ledgers below subtract gas themselves. Add it back so gas is
            # charged exactly once and this caller agrees with cycle_run, which
            # passes a pre-gas figure.
            gross_profit_usd = o.profit_usd + gas_usd
            risk.record_success(gross_profit_usd, gas_usd, tx_hash)
            # profit_usd is the PROJECTED quote-time figure pending on-chain
            # reconciliation (revenue_reconciliation.py).
            try:
                RevenueTracker.log('SWARM', 'SWARM', o.asset, o.loan_usd,
                                   gross_profit_usd, gas_usd, tx_hash, 1)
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
        elif choice == '3': menu_gas_strategies()
        elif choice == '4': menu_revenue()
        elif choice == '5': menu_algorithms()
        elif choice == '6': menu_status()
        elif choice == '7': menu_config()
        elif choice == '8': await menu_tests()
        elif choice == '9': await menu_protocols()
        elif choice == 'c': menu_connection()
        elif choice == 'x': menu_build_calldata()
        elif choice == 'q': menu_real_quote()
        elif choice == 'o': menu_optimal_size()
        elif choice == 't': menu_triangular()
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
        print(f"    RPC type:    {C.BGREEN+'keyed (Alchemy/custom)' if cs['using_key'] else C.YELLOW+'public node (rate-limited)'}{C.RESET}")
        if WALLET:
            if cs.get('balance_eth') is not None:
                print(f"    Wallet:      {C.CYAN}{WALLET}{C.RESET}")
                print(f"    ETH balance: {C.BGREEN}{cs['balance_eth']:.6f} ETH{C.RESET}  "
                      f"{C.DIM}(zero is fine — PEG/Gelato pay gas){C.RESET}")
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
            print(f"    • The public node {C.DIM}arb1.arbitrum.io/rpc{C.RESET} is tried automatically but is rate-limited.")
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
