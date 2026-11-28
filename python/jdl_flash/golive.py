"""
golive.py — every step from a fresh device to live trading, in order, resumable.

`jdl golive` (or `bash scripts/golive.sh`) walks the runbook. Every step does
the same three things: CHECK the real state (on-chain, or in ~/jdl/.env), FIX
what it can — through the same `jdl` commands an operator would run, so every
signature still needs the typed network-name confirmation — and CHECK AGAIN
before it counts as done. It stops at the first step that cannot be completed
and says exactly what is needed; re-running resumes there. Nothing is assumed
from a previous run that can be re-read from the chain.

Steps
  selftest  `jdl test` passes on this device (cached per code commit)
  wallet    a usable key that is not one of the exposed ones (`jdl wallet new`)
  rpc       no exposed RPC key in use; both Arbitrum One and Arbitrum Sepolia reachable
  sepolia   a real flash loan on Arbitrum Sepolia: test router, receiver,
            `jdl testnet-flash`, then the test tokens are returned
  mainnet   your receiver on Arbitrum One; `jdl ready` passes apart from
            LIVE_EXECUTION
  dryrun    the supervised engine runs with LIVE_EXECUTION=0 for at least
            --dry-run-hours (default 72) and has completed real cycles
  live      typed consent → LIVE_EXECUTION=1 → full `jdl ready` → supervised engine

~/jdl/golive.json holds only what cannot be re-derived: the receiver address
per chain, the dry-run clock, the supervisor's PID and the last self-test
commit. It never holds a key.

Exit codes: 0 done · 1 a step failed or was declined · 3 waiting on something
outside this device (funds, time) — re-run when it is there.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, Optional

from jdl_flash import env_autowire, paths, sepolia, wallet

EXIT_DONE, EXIT_FAILED, EXIT_WAITING = 0, 1, 3

ARBITRUM_ONE, ARBITRUM_SEPOLIA = 42161, 421614
SEPOLIA_PUBLIC_RPC = "https://sepolia-rollup.arbitrum.io/rpc"
SEPOLIA_ETH_FAUCETS = ("https://www.alchemy.com/faucets/arbitrum-sepolia",
                       "https://faucet.quicknode.com/arbitrum/sepolia")

# Arbitrum One constructor wiring the mainnet receiver must have (deploy_receiver.py).
MAINNET_AAVE_POOL = "0x794a61358D6845594F94dc1DB02A252b5b4814aD"
MAINNET_UNI_ROUTER = "0xE592427A0AEce92De3Edee1F18E0157C05861564"

#: Wallets whose private keys were exposed. Funds sent to them can be taken by
#: anyone who saw the key, so they are never accepted as the owner wallet.
BURNED_ADDRESSES = frozenset(a.lower() for a in (
    "0x750d4CB51aa2f0642bca974f6AC05f551b5bC618",
    "0x49Bd5CacB8402DA3Bf30EC9F21500846B6a8E8aE",
))
#: SHA-256 of RPC provider keys that were exposed — recognised without the
#: keys themselves ever being stored here.
BURNED_SECRET_SHA256 = frozenset((
    "1c7ac882293ea53e64b4549517aa7dc290585cd96295b4fdcbd70433d6b9f9f3",
    "4726160da0b66bc1472b05888e23159df8f3c9848173e7568738fea9119bb278",
))

STEPS = ("selftest", "wallet", "rpc", "sepolia", "mainnet", "dryrun", "live")
LIVE_CONSENT = "arbitrum-one live"
_CYCLE_RE = re.compile(r"#\d{4} |EDGE FOUND")
_SUITE_VERDICT_RE = re.compile(r"^\s*(All \d+ suites passed|FAILED: \d+/\d+ suite.*)$", re.MULTILINE)


class StepWaiting(Exception):
    """The step can't finish until something outside this device happens."""


class StepFailed(Exception):
    """The step failed or the operator declined; the message says what to do."""


# ─────────────────────────────────────────────────────────────────────────────
#  Environment, state, subprocesses
# ─────────────────────────────────────────────────────────────────────────────

def env_path() -> Path:
    return Path(env_autowire.CANONICAL_ENV)


def state_path() -> Path:
    return env_path().parent / "golive.json"


def python_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def load_state() -> dict:
    try:
        return json.loads(state_path().read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state: dict) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    env_autowire._atomic_write(path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def read_env() -> Dict[str, str]:
    path = env_path()
    return env_autowire.parse_env_file(path) if path.is_file() else {}


def set_env(**values: str) -> None:
    written = env_autowire.set_values({k: str(v) for k, v in values.items()}, target=env_path())
    missing = sorted(set(values) - set(written))
    if missing:  # pragma: no cover - set_values only skips blanks/placeholders
        raise StepFailed(f"could not write {', '.join(missing)} to {env_path()}")


def child_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The environment for `jdl` subprocesses: ~/jdl/.env is authoritative.

    The engine loads ~/jdl/.env without overriding variables already exported
    in the shell, so an exported CHAIN_ID or PRIVATE_KEY would silently win
    over the value this script just wrote. Every key defined in ~/jdl/.env is
    therefore removed from the child's environment.
    """
    defined = set(read_env())
    env = {k: v for k, v in os.environ.items() if k not in defined}
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(python_dir()), env.get("PYTHONPATH", "")) if p)
    env["JDL_GOLIVE"] = "1"  # the deploy scripts leave their "next steps" to golive
    env.update(extra or {})
    return env


def run_jdl(*args: str, extra_env: Optional[Dict[str, str]] = None, capture: bool = False):
    """Run a `jdl` subcommand with the terminal attached (it may ask for consent)."""
    cmd = [sys.executable, "-m", "jdl_flash.cli", *args]
    return subprocess.run(cmd, env=child_env(extra_env), cwd=str(python_dir()),
                          stdout=subprocess.PIPE if capture else None, text=True)


def say(line: str = "") -> None:
    print(f"  {line}" if line else "", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
#  Chain access (read-only) for the checks
# ─────────────────────────────────────────────────────────────────────────────

def connect(chain_id: int):
    """A web3 connection to `chain_id` from the endpoints in ~/jdl/.env, the
    same pool and failover order the engine uses; None if none answers."""
    from web3 import Web3
    from jdl_flash.rpc_endpoints import build_rpc_endpoints

    for url in build_rpc_endpoints(read_env()):
        try:
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 15}))
            if int(w3.eth.chain_id) == chain_id:
                return w3
        except Exception:
            continue
    return None


def require_chain(chain_id: int):
    w3 = connect(chain_id)
    if w3 is None:
        name = "Arbitrum One" if chain_id == ARBITRUM_ONE else "Arbitrum Sepolia"
        raise StepFailed(f"no RPC endpoint in {env_path()} answers as {name} ({chain_id}); "
                         "run the rpc step again (`jdl golive`) or fix RPC_URL")
    return w3


def owner_address() -> str:
    address = wallet.configured_address(env_path())
    if not address:
        raise StepFailed("no private key in ~/jdl/.env — the wallet step must run first")
    return address


def receiver_ok(w3, address: Optional[str], owner: str, aave_pool: str, router: Optional[str]) -> bool:
    """The receiver at `address` exists and is wired exactly as required."""
    if not address or not sepolia.checksum_or_none(address) or not sepolia.has_code(w3, address):
        return False
    try:
        wiring = sepolia.receiver_wiring(w3, address)
    except Exception:
        return False
    return (sepolia.same_address(wiring.owner, owner)
            and sepolia.same_address(wiring.aave_pool, aave_pool)
            and (router is None or sepolia.same_address(wiring.uniswap_router, router)))


def deploy_receiver(chain_id: int) -> str:
    """`jdl deploy receiver`, then return the address from its verified record."""
    with tempfile.TemporaryDirectory(prefix="jdl_golive_") as tmp:
        record = Path(tmp) / "deploy.json"
        rc = run_jdl("deploy", "receiver", extra_env={"JDL_DEPLOY_RECORD": str(record)}).returncode
        if rc != 0 or not record.is_file():
            raise StepFailed("`jdl deploy receiver` did not complete (see above); nothing was recorded")
        data = json.loads(record.read_text())
    if int(data.get("chain_id", 0)) != chain_id:
        raise StepFailed(f"receiver was deployed on chain {data.get('chain_id')}, expected {chain_id}")
    return data["address"]


# ─────────────────────────────────────────────────────────────────────────────
#  Steps
# ─────────────────────────────────────────────────────────────────────────────

def _code_commit() -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", str(python_dir().parent), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=30)
        dirty = subprocess.run(["git", "-C", str(python_dir().parent), "status", "--porcelain",
                                "--untracked-files=no"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or dirty.stdout.strip():
        return None  # unknown or locally modified code: always re-test
    return out.stdout.strip()


def step_selftest(state: dict, opts) -> None:
    commit = _code_commit()
    if opts.skip_selftest:
        say("skipped (--skip-selftest)")
        return
    if commit and state.get("selftest_commit") == commit:
        say(f"already passed for {commit[:10]}")
        return
    # ~1,500 lines of per-check output would bury every prompt after it on a phone
    # screen: it goes to a log, and only the verdict is shown here.
    log = env_path().parent / "selftest.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    say(f"running the full test suite on this device (`jdl test`, ~1 min) — full output: {log}")
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        rc = subprocess.run([sys.executable, "-m", "jdl_flash.cli", "test"], env=child_env(),
                            cwd=str(python_dir()), stdin=subprocess.DEVNULL, stdout=fh,
                            stderr=subprocess.STDOUT).returncode
    verdicts = [m.group(1) for m in _SUITE_VERDICT_RE.finditer(log.read_text(errors="replace"))]
    verdict = verdicts[-1] if verdicts else f"`jdl test` exited {rc} without a verdict"
    if rc != 0:
        say(f"✗ {verdict}")
        raise StepFailed(f"`jdl test` failed on this device — read {log}, fix the failures, then re-run")
    state["selftest_commit"] = commit
    say(f"✓ {verdict}")


def step_wallet(state: dict, opts) -> None:
    present = wallet.configured_key(read_env()) is not None
    try:
        address = wallet.configured_address(env_path())
    except Exception as ex:  # a malformed key: unusable, but never discarded unasked
        address, unusable = None, ex
    else:
        unusable = None
    if address and address.lower() not in BURNED_ADDRESSES:
        say(f"✓ {address}")
        return
    if present:
        if address:
            say(f"⚠ {address} is one of the wallets whose private key was exposed.")
            say("  Anyone who saw that key can take what it holds.")
        else:
            say(f"⚠ the PRIVATE_KEY in ~/jdl/.env is not a usable key ({unusable}).")
        say("  A new key will be created and the current ~/jdl/.env backed up first;")
        say("  move anything the old wallet holds yourself.")
        if opts.ask("  Type 'replace' to create the new wallet: ").strip() != "replace":
            raise StepFailed("kept the current key — golive will not continue with it")
    result = wallet.create(env_path=env_path(), replace=present)
    for line in wallet.report(result):
        say(line)
    check = wallet.configured_address(env_path())
    if check != result.address or check.lower() in BURNED_ADDRESSES:
        raise StepFailed("the new key did not read back from ~/jdl/.env")


def _burned_secret_keys(env: Dict[str, str]) -> list:
    """Names of settings that contain an exposed RPC key (raw or inside a URL)."""
    hits = []
    for name, value in env.items():
        if not (name.startswith(("ALCHEMY_", "RPC_URL", "ARB_RPC_URL", "ARBITRUM_RPC_URL", "RPC_FALLBACKS"))):
            continue
        for token in re.split(r"[/?&=,\s]+", value):
            if token and hashlib.sha256(token.encode()).hexdigest() in BURNED_SECRET_SHA256:
                hits.append(name)
                break
    return sorted(hits)


def step_rpc(state: dict, opts) -> None:
    burned = _burned_secret_keys(read_env())
    if burned:
        say(f"⚠ {', '.join(burned)} contain an RPC key that was exposed — it must be rotated.")
        say("  Create a new key at your provider (alchemy.com → Apps), then paste it here.")
        say("  It is read without echo and written only to ~/jdl/.env. Leave it empty to drop")
        say("  the old key and use the other endpoints (the public node is always the fallback).")
        new_key = opts.secret("  New Alchemy key: ").strip()
        env_autowire.remove_keys(burned, target=env_path())
        if new_key:
            if hashlib.sha256(new_key.encode()).hexdigest() in BURNED_SECRET_SHA256:
                raise StepFailed("that is the exposed key again — create a new one at the provider")
            set_env(ALCHEMY_ARB_KEY=new_key)
        if _burned_secret_keys(read_env()):
            raise StepFailed("an exposed RPC key is still in ~/jdl/.env")
        say("✓ exposed RPC key removed")
    env = read_env()
    if env.get("GELATO_SPONSOR_API_KEY") or env.get("GELATO_API_KEY"):
        say("• A Gelato key is set — if it was ever pasted anywhere, rotate it at app.gelato.network.")

    if connect(ARBITRUM_SEPOLIA) is None:
        say(f"no Arbitrum Sepolia endpoint configured — adding {SEPOLIA_PUBLIC_RPC}")
        set_env(RPC_URL_SEPOLIA=SEPOLIA_PUBLIC_RPC)
    for chain_id, name in ((ARBITRUM_ONE, "Arbitrum One"), (ARBITRUM_SEPOLIA, "Arbitrum Sepolia")):
        w3 = require_chain(chain_id)
        say(f"✓ {name}: block {w3.eth.block_number:,}")


def _switch_network(chain_id: int, state: dict) -> None:
    """Point ~/jdl/.env at `chain_id`: its CHAIN_ID and its own receiver."""
    receiver = state.get("receivers", {}).get(str(chain_id))
    set_env(CHAIN_ID=chain_id)
    if chain_id == ARBITRUM_SEPOLIA:
        set_env(LIVE_EXECUTION=0)  # the daemon has no routes on Sepolia anyway
    if receiver:
        set_env(FLASH_CONTRACT_ADDRESS=receiver)
    else:
        env_autowire.remove_keys(["FLASH_CONTRACT_ADDRESS", "CONTRACT_ADDRESS"], target=env_path())


def _router_seeded(w3, router: Optional[str]) -> bool:
    if not router or not sepolia.checksum_or_none(router) or not sepolia.has_code(w3, router):
        return False
    try:
        buy = sepolia.router_reserves(w3, router, sepolia.USDC, sepolia.WETH, sepolia.BUY_FEE)
        sell = sepolia.router_reserves(w3, router, sepolia.WETH, sepolia.USDC, sepolia.SELL_FEE)
    except Exception:
        return False
    return min(buy) > 0 and min(sell) > 0


def step_sepolia(state: dict, opts) -> None:
    sep = state.setdefault("sepolia", {})
    owner = owner_address()
    w3 = require_chain(ARBITRUM_SEPOLIA)
    receiver = state.get("receivers", {}).get(str(ARBITRUM_SEPOLIA))
    if sep.get("flash_ok") and receiver_ok(w3, receiver, owner, sepolia.AAVE_V3_POOL, None):
        say(f"✓ already done: flash loan verified through {receiver}")
        return

    _switch_network(ARBITRUM_SEPOLIA, state)
    router = read_env().get("TESTNET_MOCK_ROUTER")
    seeded = _router_seeded(w3, router)

    eth = w3.eth.get_balance(owner)
    usdc = sepolia.erc20_balance(w3, sepolia.USDC, owner)
    weth = sepolia.erc20_balance(w3, sepolia.WETH, owner)
    say(f"wallet {owner}: {eth / 1e18:.6f} ETH · {sepolia.fmt_amount(sepolia.USDC, usdc)} · "
        f"{sepolia.fmt_amount(sepolia.WETH, weth)} (Arbitrum Sepolia)")
    missing = []
    if eth == 0:
        missing.append("Sepolia ETH for gas — " + " or ".join(SEPOLIA_ETH_FAUCETS))
    if not seeded and (usdc == 0 or weth == 0):
        missing.append(f"Aave test USDC and WETH — {sepolia.FAUCET_URL}")
    if missing:
        say(f"Fund {owner} on Arbitrum Sepolia with:")
        for item in missing:
            say(f"  • {item}")
        raise StepWaiting("waiting for Arbitrum Sepolia test funds — re-run `jdl golive` once they arrive")

    if seeded:
        say(f"✓ test router {router} is seeded")
    else:
        say("deploying and seeding the test router (`jdl deploy mock-router`) …")
        if run_jdl("deploy", "mock-router").returncode != 0:
            raise StepFailed("`jdl deploy mock-router` did not complete (see above); re-run to resume")
        router = read_env().get("TESTNET_MOCK_ROUTER")
        if not _router_seeded(w3, router):
            raise StepFailed(f"test router {router} is not seeded on chain after the deploy")
        say(f"✓ test router {router} deployed and seeded")

    if receiver_ok(w3, receiver, owner, sepolia.AAVE_V3_POOL, router):
        say(f"✓ receiver {receiver} is yours and wired to Aave Sepolia + {router}")
    else:
        say("deploying your Sepolia receiver (`jdl deploy receiver`) …")
        receiver = deploy_receiver(ARBITRUM_SEPOLIA)
        if not receiver_ok(w3, receiver, owner, sepolia.AAVE_V3_POOL, router):
            raise StepFailed(f"receiver {receiver} is not wired as required on chain")
        state.setdefault("receivers", {})[str(ARBITRUM_SEPOLIA)] = receiver
        save_state(state)
    set_env(FLASH_CONTRACT_ADDRESS=receiver)

    say("broadcasting a real flash loan through it (`jdl testnet-flash`) …")
    rc = run_jdl("testnet-flash").returncode
    if rc == 2:
        raise StepWaiting("the flash loan was broadcast but not confirmed yet — check the hash "
                          "above on sepolia.arbiscan.io, then re-run")
    if rc != 0:
        raise StepFailed("`jdl testnet-flash` did not verify a flash loan (see above)")
    sep["flash_ok"] = True
    save_state(state)
    say("✓ real Sepolia flash loan executed and verified")

    say("returning the seeded test tokens (`jdl deploy mock-router --withdraw`) …")
    if run_jdl("deploy", "mock-router", "--withdraw").returncode == 0:
        sep["withdrawn"] = True
    else:
        say("• tokens left in the test router — recover them any time with `jdl deploy mock-router --withdraw`")


def step_mainnet(state: dict, opts) -> None:
    owner = owner_address()
    w3 = require_chain(ARBITRUM_ONE)
    _switch_network(ARBITRUM_ONE, state)
    if not state.get("live_since"):
        set_env(LIVE_EXECUTION=0)
    receiver = state.get("receivers", {}).get(str(ARBITRUM_ONE))
    if receiver_ok(w3, receiver, owner, MAINNET_AAVE_POOL, MAINNET_UNI_ROUTER):
        say(f"✓ receiver {receiver} is yours and wired to Aave V3 + Uniswap V3 on Arbitrum One")
    else:
        eth = w3.eth.get_balance(owner)
        if eth == 0:
            say(f"Fund {owner} with ETH on Arbitrum One: the deploy costs well under 0.001 ETH,")
            say("and the DIRECT route needs MIN_GAS_ETH (default 0.05) to trade — or set GELATO_ENABLED=1.")
            raise StepWaiting("waiting for ETH on Arbitrum One — re-run `jdl golive` once it arrives")
        say("deploying your receiver on Arbitrum One (`jdl deploy receiver`) …")
        receiver = deploy_receiver(ARBITRUM_ONE)
        if not receiver_ok(w3, receiver, owner, MAINNET_AAVE_POOL, MAINNET_UNI_ROUTER):
            raise StepFailed(f"receiver {receiver} is not wired as required on chain")
        state.setdefault("receivers", {})[str(ARBITRUM_ONE)] = receiver
        save_state(state)
        say(f"✓ receiver {receiver} deployed and verified")
    set_env(FLASH_CONTRACT_ADDRESS=receiver)

    report = readiness()
    blockers = [b for b in report.get("blockers", []) if b != "live_exec"]
    if blockers:
        for check in report.get("checks", []):
            if check["name"] in blockers:
                say(f"✗ {check['title']}: {check['detail']}")
                if check.get("remedy"):
                    say(f"    → {check['remedy']}")
        if set(blockers) <= {"funding"}:
            raise StepWaiting("waiting for gas funding on Arbitrum One — re-run once it arrives")
        raise StepFailed(f"`jdl ready` blocks on: {', '.join(blockers)}")
    say("✓ `jdl ready`: everything passes except LIVE_EXECUTION (still off, as it should be)")


def readiness() -> dict:
    out = run_jdl("ready", "--json", capture=True)
    try:
        return json.loads(out.stdout)
    except ValueError:
        raise StepFailed(f"`jdl ready --json` gave no report (exit {out.returncode})")


def _pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    try:  # guard against PID reuse: it must still be our supervisor
        return b"supervisor" in Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except OSError:
        return True


def start_supervisor(state: dict) -> int:
    pid = state.get("supervisor_pid")
    if _pid_alive(pid):
        return int(pid)
    data_dir = paths.resolve_engine_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    if shutil.which("termux-wake-lock"):  # keep Android from suspending it
        subprocess.run(["termux-wake-lock"], check=False)
    log = open(data_dir / "supervisor.log", "a")
    proc = subprocess.Popen([sys.executable, "-m", "jdl_flash.cli", "supervisor"],
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                            env=child_env(), cwd=str(python_dir()), start_new_session=True)
    state["supervisor_pid"] = proc.pid
    save_state(state)
    return proc.pid


def stop_supervisor(state: dict, timeout: float = 20.0) -> bool:
    pid = state.get("supervisor_pid")
    if not _pid_alive(pid):
        state.pop("supervisor_pid", None)
        return False
    os.kill(int(pid), signal.SIGTERM)  # its handler stops the engine first
    deadline = time.time() + timeout
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.5)
    if _pid_alive(pid):
        os.kill(int(pid), signal.SIGKILL)
    engine_pid = paths.resolve_engine_data_dir() / "daemon.pid"
    if engine_pid.is_file():
        try:
            os.killpg(os.getpgid(int(engine_pid.read_text().strip())), signal.SIGTERM)
        except (OSError, ValueError):
            pass
    state.pop("supervisor_pid", None)
    save_state(state)
    return True


def _daemon_log() -> Path:
    return paths.resolve_engine_data_dir() / "daemon.log"


def _daemon_log_size() -> int:
    log = _daemon_log()
    return log.stat().st_size if log.is_file() else 0


def engine_cycles_since(offset: int) -> int:
    """Cycles the supervised engine has logged after byte `offset` of daemon.log —
    only this dry run's, never an earlier run's lines."""
    log = _daemon_log()
    if not log.is_file():
        return 0
    with open(log, "rb") as fh:
        fh.seek(offset if offset <= log.stat().st_size else 0)
        text = fh.read().decode(errors="replace")
    return sum(1 for line in text.splitlines() if _CYCLE_RE.search(line))


def dry_run_edges(started: float) -> tuple:
    """(edges above the profit floor, best projected profit) seen since `started`."""
    db = paths.resolve_db_path()
    if not db.is_file():
        return 0, None
    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT COUNT(*), MAX(profit_usd) FROM opportunities WHERE found_at >= ?",
                          (time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(started)),)).fetchone()
    except sqlite3.Error:
        return 0, None
    finally:
        con.close()
    return int(row[0] or 0), row[1]


def step_dryrun(state: dict, opts) -> None:
    if state.get("live_since"):
        say("✓ already live — dry run completed earlier")
        return
    set_env(LIVE_EXECUTION=0)
    dry = state.setdefault("dryrun", {})
    if "started" not in dry:
        dry["started"] = time.time()
        dry["hours"] = opts.dry_run_hours
        dry["log_offset"] = _daemon_log_size()
    if opts.dry_run_hours_given:
        dry["hours"] = opts.dry_run_hours
    save_state(state)
    pid = start_supervisor(state)
    say(f"supervised engine running in DRY-RUN (pid {pid}); log: "
        f"{paths.resolve_engine_data_dir() / 'daemon.log'}")

    deadline = time.time() + 180
    while engine_cycles_since(dry["log_offset"]) == 0 and time.time() < deadline:
        time.sleep(2)
    cycles = engine_cycles_since(dry["log_offset"])
    if cycles == 0:
        raise StepFailed("the supervised engine logged no cycle within 3 minutes — "
                         "read ~/.flash_loan_engine/daemon.log")
    elapsed_h = (time.time() - dry["started"]) / 3600
    edges, best = dry_run_edges(dry["started"])
    best_s = f", best ${best:,.2f}" if best is not None else ""
    say(f"dry run: {elapsed_h:,.1f} h of {dry['hours']:g} h · {cycles} cycle{'s' * (cycles != 1)} · "
        f"{edges} edge{'s' * (edges != 1)} above MIN_PROFIT_USD{best_s}")
    if elapsed_h < dry["hours"]:
        remaining = dry["hours"] - elapsed_h
        raise StepWaiting(f"dry run continues for another {remaining:,.1f} h — leave it running and "
                          "re-run `jdl golive` after that")
    say("✓ dry-run period complete")


def step_live(state: dict, opts) -> None:
    if state.get("live_since") and read_env().get("LIVE_EXECUTION") == "1" \
            and _pid_alive(state.get("supervisor_pid")):
        say(f"✓ live since {time.strftime('%Y-%m-%d %H:%M', time.localtime(state['live_since']))}")
        return
    env = read_env()
    say("Going live means the engine signs and broadcasts real transactions on Arbitrum One:")
    say(f"  receiver {env.get('FLASH_CONTRACT_ADDRESS')} · route "
        f"{'GELATO' if env.get('GELATO_ENABLED') == '1' else 'DIRECT'} · MIN_PROFIT_USD "
        f"{env.get('MIN_PROFIT_USD', '0.50')} · MAX_DAILY_LOSS_USD {env.get('MAX_DAILY_LOSS_USD', '25')}")
    say("  Kill switch any time: touch ~/.flash_loan_engine/HALT")
    if opts.ask(f"  Type '{LIVE_CONSENT}' to enable live trading: ").strip() != LIVE_CONSENT:
        raise StepFailed("live trading not enabled (consent not given) — nothing changed")
    set_env(LIVE_EXECUTION=1)
    report = readiness()
    if not report.get("ready"):
        set_env(LIVE_EXECUTION=0)
        raise StepFailed(f"`jdl ready` is not READY ({', '.join(report.get('blockers', []))}) — "
                         "LIVE_EXECUTION set back to 0")
    stop_supervisor(state)  # restart so the engine reads LIVE_EXECUTION=1
    pid = start_supervisor(state)
    state["live_since"] = time.time()
    save_state(state)
    say(f"✓ LIVE — supervised engine pid {pid}; watch it with `jdl show flashloans`")


STEP_FUNCS: Dict[str, Callable] = {
    "selftest": step_selftest, "wallet": step_wallet, "rpc": step_rpc, "sepolia": step_sepolia,
    "mainnet": step_mainnet, "dryrun": step_dryrun, "live": step_live,
}


# ─────────────────────────────────────────────────────────────────────────────
#  Entry points
# ─────────────────────────────────────────────────────────────────────────────

def run(opts) -> int:
    state = load_state()
    steps = STEPS[STEPS.index(opts.start_at):] if opts.start_at else STEPS
    for name in steps:
        print(f"\n── {name} {'─' * (60 - len(name))}", flush=True)
        try:
            STEP_FUNCS[name](state, opts)
        except StepWaiting as waiting:
            save_state(state)
            say(f"⏸ {waiting}")
            return EXIT_WAITING
        except StepFailed as failed:
            save_state(state)
            say(f"✗ {failed}")
            return EXIT_FAILED
        except Exception as ex:  # an RPC drop, a full disk: report it, never a bare traceback
            save_state(state)
            say(f"✗ {name}: unexpected {type(ex).__name__}: {str(ex).splitlines()[0] if str(ex) else ''}")
            say("  nothing after this step ran; re-run `jdl golive` to retry from here")
            return EXIT_FAILED
        state.setdefault("done", {})[name] = time.time()
        save_state(state)
        if opts.stop_after == name:
            say(f"stopping after '{name}' as asked")
            return EXIT_DONE
    say("\n✓ every step is complete")
    return EXIT_DONE


def status() -> int:
    state = load_state()
    env = read_env()
    say(f"env: {env_path()}   state: {state_path()}")
    say(f"chain {env.get('CHAIN_ID', '42161')} · LIVE_EXECUTION={env.get('LIVE_EXECUTION', '0')} · "
        f"receiver {env.get('FLASH_CONTRACT_ADDRESS', '-')}")
    for name in STEPS:
        done = state.get("done", {}).get(name)
        mark = time.strftime("%Y-%m-%d %H:%M", time.localtime(done)) if done else "not done"
        say(f"{name:<9} {mark}")
    for chain, address in sorted(state.get("receivers", {}).items()):
        say(f"receiver on {chain}: {address}")
    pid = state.get("supervisor_pid")
    say(f"supervisor: {'running, pid ' + str(pid) if _pid_alive(pid) else 'not running'}")
    return EXIT_DONE


def stop() -> int:
    state = load_state()
    stopped = stop_supervisor(state)
    save_state(state)
    say("supervised engine stopped" if stopped else "supervisor was not running")
    return EXIT_DONE


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="jdl golive", description="Every step from a fresh device to "
                                     "live trading, checked, fixed and re-checked; resumable.")
    parser.add_argument("action", nargs="?", default="run", choices=["run", "status", "stop"])
    parser.add_argument("--from", dest="start_at", choices=STEPS, help="start at this step")
    parser.add_argument("--stop-after", choices=STEPS, help="stop once this step is done")
    parser.add_argument("--skip-selftest", action="store_true", help="don't run `jdl test` first")
    parser.add_argument("--dry-run-hours", type=float, default=None,
                        help="minimum dry-run duration before going live (default 72)")
    opts = parser.parse_args(argv)
    opts.dry_run_hours_given = opts.dry_run_hours is not None
    if opts.dry_run_hours is None:
        opts.dry_run_hours = 72.0
    if opts.dry_run_hours < 0:
        parser.error("--dry-run-hours must be >= 0")
    opts.ask = input
    opts.secret = getpass.getpass
    if opts.action == "status":
        return status()
    if opts.action == "stop":
        return stop()
    return run(opts)


if __name__ == "__main__":
    sys.exit(main())
