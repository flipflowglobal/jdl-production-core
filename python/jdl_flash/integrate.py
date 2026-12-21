"""
integrate.py — the checks behind `jdl integrate`: does every link between
system functions actually work end to end (env wired, wallet/RPC reachable,
contract deployed, supervised daemon alive)? The pure per-check logic lives
here, decoupled from argparse/looping, so each one is independently
unit-testable; cli.py's cmd_integrate is a thin --watch loop around
run_checks().
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from jdl_flash._paths import load_flash_supervisor
from jdl_flash.env_autowire import (
    CANONICAL_ENV,
    is_placeholder,
    is_valid_private_key,
    parse_env_file,
)

_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_ZERO_ADDR = "0x" + "0" * 40


def check_env_file(env_path: Path = CANONICAL_ENV) -> Tuple[bool, str]:
    if not env_path.is_file():
        return False, f"{env_path} does not exist — run `jdl install`"
    return True, str(env_path)


def _has_configured_rpc_source(values: dict) -> bool:
    """True when the env configures at least one valid RPC source for its chain
    (including an explicit public URL, which the builder later canonicalizes
    into the trailing public pool). Uses the engine's shared builder rules so
    placeholder values and shadowed aliases are not mistaken for a source."""
    from jdl_flash.rpc_endpoints import configured_rpc_endpoints

    return bool(configured_rpc_endpoints(values))


def check_required_keys(env_path: Path = CANONICAL_ENV) -> Tuple[bool, str]:
    values = parse_env_file(env_path)
    unresolved: List[str] = []
    if not is_valid_private_key(values.get("PRIVATE_KEY", "")):
        unresolved.append("PRIVATE_KEY (must be 64 hex characters, optionally 0x-prefixed; `jdl wallet new` creates one)")
    if not _has_configured_rpc_source(values):
        # Any real source counts: RPC_URL, ALCHEMY_ARB_KEY, RPC_URLn, ALCHEMY_KEY_*,
        # or RPC_URL_SEPOLIA on CHAIN_ID=421614.
        unresolved.append("an RPC source (RPC_URL / ALCHEMY_ARB_KEY / RPC_URLn / ALCHEMY_KEY_*)")
    if unresolved:
        return False, f"still unset: {', '.join(unresolved)} — run `jdl install` to auto-wire, or set by hand"
    return True, "PRIVATE_KEY and an RPC source are set"


def check_contract_address(env_path: Path = CANONICAL_ENV) -> Tuple[bool, str]:
    values = parse_env_file(env_path)
    addr = values.get("FLASH_CONTRACT_ADDRESS", "")
    if is_placeholder(addr) or addr == _ZERO_ADDR:
        return False, "not deployed yet (scan-only mode still works) — see `jdl deploy`"
    if not _ADDR_RE.match(addr):
        return False, f"malformed address: {addr!r}"
    return True, addr


_DEFAULT_CHAIN_ID = 42161  # Arbitrum One; overridden by CHAIN_ID (e.g. 421614 Sepolia)


def _expected_chain_id(values: dict) -> int:
    """The chain the engine expects — CHAIN_ID from the same .env, so a Sepolia
    (421614) config isn't reported as 'wrong chain'. Falls back to Arbitrum One."""
    raw = (values.get("CHAIN_ID", "") or "").strip()
    return int(raw) if raw else _DEFAULT_CHAIN_ID


def _probe_chain_id(url: str, timeout: float) -> int:
    """POST eth_chainId to `url` and return the decoded chain id, or raise. Module
    level so tests can monkeypatch it instead of hitting the network."""
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}).encode()
    # urllib's default User-Agent ("Python-urllib/x.y") is rejected with HTTP 403 by
    # Cloudflare-fronted RPCs (incl. arb1.arbitrum.io), which made this probe report
    # every endpoint unreachable while the engine — web3's HTTPProvider, which sends
    # its own UA — connected fine. Send an explicit, generic client UA instead.
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "jdl-integrate/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — endpoints are user-configured, trusted
        return int(json.loads(resp.read())["result"], 16)


def check_rpc_reachable(env_path: Path = CANONICAL_ENV, timeout: float = 4.0) -> Tuple[bool, str]:
    """Probe the engine's endpoint list and report reachable if ANY responds on
    the CONFIGURED chain — so a dead primary with a healthy fallback reads as
    reachable, like the running engine. Endpoints are probed CONCURRENTLY, so
    total latency stays ~one `timeout` no matter how many failover entries are
    configured (a sequential probe would grow linearly and stall --watch/setup).
    The result still reports the first reachable endpoint in engine order."""
    import concurrent.futures

    from jdl_flash.rpc_endpoints import (
        build_rpc_endpoints,
        public_rpc_endpoints_for_env,
    )

    values = parse_env_file(env_path)
    expected = _expected_chain_id(values)
    endpoints = build_rpc_endpoints(values)
    public_set = set(public_rpc_endpoints_for_env(values))

    results: dict = {}  # 1-based index -> chain id (int) or Exception
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(endpoints), 12)) as pool:
        futures = {pool.submit(_probe_chain_id, url, timeout): i for i, url in enumerate(endpoints, 1)}
        for fut in concurrent.futures.as_completed(futures):
            i = futures[fut]
            try:
                results[i] = fut.result()
            except Exception as exc:  # noqa: BLE001 — a failed probe just means that endpoint is down
                results[i] = exc

    last_err: object = "none tried"
    for i, url in enumerate(endpoints, 1):
        outcome = results.get(i)
        if isinstance(outcome, int):
            if outcome == expected:
                where = "public fallback" if url in public_set else f"endpoint #{i}/{len(endpoints)}"
                return True, f"chain {outcome} via {where}"
            last_err = f"wrong chain {outcome} (expected {expected})"
        else:
            last_err = outcome
    return False, f"no endpoint reachable ({len(endpoints)} tried; last: {last_err})"


def check_rpc_endpoints(env_path: Path = CANONICAL_ENV) -> Tuple[bool, str]:
    """Report how many DISTINCT RPC endpoints the engine will try. Uses the
    engine's own canonicalizer (jdl_flash.rpc_endpoints.build_rpc_endpoints)
    against the parsed .env, so the count matches exactly what the engine builds
    — same alias precedence, same validity rules, same de-duplication (duplicate
    URLs and the always-appended public pool never overstate redundancy).
    Informational (never fails); >1 non-public endpoint means real failover."""
    from jdl_flash.rpc_endpoints import build_rpc_endpoints, public_rpc_endpoints_for_env

    values = parse_env_file(env_path)
    eps = build_rpc_endpoints(values)
    public_count = len(public_rpc_endpoints_for_env(values))
    own = len(eps) - public_count
    if own <= 0:
        return True, (f"{public_count} public endpoints (built-in failover) — "
                      "add ALCHEMY_ARB_KEY / RPC_URL for your own, ideally several")
    return True, (f"{len(eps)} endpoints ({own} of yours + {public_count} public "
                  "fallbacks) — failover ready")


def supervisor_pid_alive(pid: Optional[int]) -> bool:
    """True if ``pid`` is a running process that is still the JDL supervisor.

    ``kill(pid, 0)`` sends no signal; it only asks the kernel whether the PID
    exists (EPERM: it exists but belongs to another user). That alone is not
    enough: after a crash or a reboot the stale PID is often reused by an
    unrelated process, so /proc/<pid>/cmdline must still name the supervisor
    (``jdl_flash.cli supervisor`` or ``flash_supervisor.py``). Where /proc
    cannot be read the kernel answer stands.
    """
    try:
        pid = int(pid)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    try:
        return b"supervisor" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return True


def live_daemon_pid(pid_file: Path) -> Optional[int]:
    """PID recorded in ``pid_file`` if that process is running, else None.

    A PID file is only a record: the supervisor deletes it on a clean stop, but a
    crash or kill -9 leaves it behind. Existence alone therefore reports a dead
    daemon as RUNNING, and so does a PID since reused by another process; see
    ``supervisor_pid_alive``.
    """
    try:
        raw = pid_file.read_text().strip()
    except FileNotFoundError:
        return None
    try:
        pid = int(raw)
    except ValueError:
        return None
    return pid if supervisor_pid_alive(pid) else None


def check_daemon_liveness() -> Tuple[bool, str]:
    fs = load_flash_supervisor()
    pid = live_daemon_pid(fs.PID_FILE)
    if pid is not None:
        return True, f"supervised daemon running (pid {pid})"
    if fs.PID_FILE.exists():
        stale = fs.PID_FILE.read_text().strip()
        return False, f"stale daemon.pid (pid {stale} is not running) — `jdl supervisor` to start one"
    return False, "no supervised daemon running — `jdl supervisor` to start one"


CHECKS: List[Tuple[str, Callable[[], Tuple[bool, str]]]] = [
    ("Canonical .env file", check_env_file),
    ("Required keys wired", check_required_keys),
    ("RPC endpoints configured", check_rpc_endpoints),
    ("Flash contract deployed", check_contract_address),
    ("RPC endpoint reachable", check_rpc_reachable),
    ("Supervised daemon", check_daemon_liveness),
]


def run_checks() -> List[Tuple[str, bool, str]]:
    results = []
    for label, fn in CHECKS:
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001 — one broken check must not crash the whole report
            ok, detail = False, f"check failed: {exc}"
        results.append((label, ok, detail))
    return results
