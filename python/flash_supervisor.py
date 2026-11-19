#!/usr/bin/env python3
"""flash_supervisor.py — process supervisor for the flash-loan engine.

Monitors ``jdl_flash.flash_loan_engine`` (or the swarm daemon) as a child
process, restarts it after a crash with a bounded restart budget, and reports
revenue against the configured withdrawal threshold.

Configuration is loaded through ``jdl_flash.env_loader`` so the supervised
process receives exactly the same environment as the CLI. The threshold comes
from ``WITHDRAW_THRESHOLD_USD`` (plain USD) or, when that is unset,
``WITHDRAW_THRESHOLD_USD6`` (USDC base units, divided by 1e6).
"""
from __future__ import annotations

import logging
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

try:  # `python stone/flash_supervisor.py` puts python/ on sys.path already.
    from jdl_flash.env_loader import load_runtime_env

    load_runtime_env()
except (ImportError, OSError) as _env_exc:  # pragma: no cover - minimal hosts
    # Without the package the supervisor still runs on exported variables; the
    # reason is surfaced once logging is configured (see __main__).
    _ENV_LOAD_ERROR: Optional[str] = f"{type(_env_exc).__name__}: {_env_exc}"
else:
    _ENV_LOAD_ERROR = None

log = logging.getLogger("Supervisor")
DATA_DIR = Path.home() / ".flash_loan_engine"
DB_PATH = DATA_DIR / "flash.db"
PID_FILE = DATA_DIR / "daemon.pid"
LOG_FILE = DATA_DIR / "daemon.log"

CHECK_S = 30
RESTART_S = 10
MAX_RESTARTS = 20


def _threshold_usd() -> float:
    """Withdrawal threshold in USD from the environment.

    Prefers ``WITHDRAW_THRESHOLD_USD``; falls back to ``WITHDRAW_THRESHOLD_USD6``
    (USDC base units) and finally to $1,000. Invalid values are reported and do
    not silently become a different number.
    """
    raw = os.getenv("WITHDRAW_THRESHOLD_USD", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError as exc:
            log.warning("Ignoring unparseable WITHDRAW_THRESHOLD_USD=%r: %s", raw, exc)
    raw6 = os.getenv("WITHDRAW_THRESHOLD_USD6", "").strip()
    if raw6:
        try:
            return float(raw6) / 1e6
        except ValueError as exc:
            log.warning("Ignoring unparseable WITHDRAW_THRESHOLD_USD6=%r: %s", raw6, exc)
    return 1000.0


THRESHOLD = _threshold_usd()


class C:
    R = "\033[0m"
    B = "\033[1m"
    RED = "\033[31m"
    GRN = "\033[32m"
    YLW = "\033[33m"
    CYN = "\033[36m"
    BGRN = "\033[92m"
    BYLW = "\033[93m"
    BCYN = "\033[96m"


def total_profit() -> Optional[float]:
    """Sum of successful net revenue, or None when the database is unreadable."""
    try:
        with sqlite3.connect(DB_PATH) as con:
            row = con.execute(
                "SELECT COALESCE(SUM(net_usd), 0) FROM executions WHERE success=1"
            ).fetchone()
        return float(row[0])
    except sqlite3.Error as exc:
        log.warning("Could not read revenue from %s: %s", DB_PATH, exc)
        return None


def exec_count() -> Optional[int]:
    """Number of successful executions, or None when the database is unreadable."""
    try:
        with sqlite3.connect(DB_PATH) as con:
            row = con.execute(
                "SELECT COUNT(*) FROM executions WHERE success=1"
            ).fetchone()
        return int(row[0])
    except sqlite3.Error as exc:
        log.warning("Could not read execution count from %s: %s", DB_PATH, exc)
        return None


class DaemonProc:
    """A supervised ``python -m <module>`` child process."""

    def __init__(self, script: str) -> None:
        self.script = script
        self.proc: Optional[subprocess.Popen] = None
        self._history: List[float] = []
        self._starts = 0

    def start(self) -> None:
        """Start the child, appending its output to ``daemon.log``."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a") as log_file:
            self.proc = subprocess.Popen(
                [sys.executable, "-m", self.script],
                stdout=log_file,
                stderr=log_file,
                cwd=str(Path(__file__).resolve().parent),
                preexec_fn=os.setsid if hasattr(os, "setsid") else None,
            )
        self._starts += 1
        PID_FILE.write_text(str(self.proc.pid))
        log.info("Daemon started: module=%s pid=%d", self.script, self.proc.pid)

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        """Terminate the child's process group, escalating to SIGKILL on timeout."""
        if self.proc is not None and self.alive():
            pid = self.proc.pid
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except ProcessLookupError:
                log.info("Daemon pid=%d already exited before SIGTERM", pid)
            except PermissionError as exc:
                log.error("Cannot signal daemon pid=%d: %s", pid, exc)
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                log.warning("Daemon pid=%d ignored SIGTERM; sending SIGKILL", pid)
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                    self.proc.wait(timeout=5)
                except ProcessLookupError:
                    log.debug("Daemon pid=%d exited before SIGKILL", pid)
                except (PermissionError, subprocess.TimeoutExpired) as exc:
                    log.error("Failed to kill daemon pid=%d: %s", pid, exc)
        try:
            if PID_FILE.exists():
                PID_FILE.unlink()
        except OSError as exc:
            log.warning("Could not remove %s: %s", PID_FILE, exc)

    def restart(self) -> None:
        """Record the restart, bounce the child, and log the outcome."""
        now = time.time()
        self._history = [t for t in self._history if now - t < 3600]
        self._history.append(now)
        log.info("Restarting daemon (restart %d in the last hour)", len(self._history))
        self.stop()
        time.sleep(RESTART_S)
        self.start()

    def restart_count(self) -> int:
        now = time.time()
        return sum(1 for t in self._history if now - t < 3600)


TARGETS: Dict[str, str] = {
    "engine": "jdl_flash.flash_loan_engine",
    "swarm": "jdl_flash.swarm_daemon",
}


def resolve_target(spec: Optional[str] = None) -> str:
    """Resolve a supervision target to a ``python -m``-able module path.

    Accepts a ``TARGETS`` key ('engine', 'swarm'), a raw module path (anything
    containing a dot, passed through as-is), or None (falls back to the
    SUPERVISOR_TARGET env var, defaulting to 'engine' — unchanged behavior).
    """
    resolved = spec if spec is not None else os.getenv("SUPERVISOR_TARGET", "engine")
    if resolved in TARGETS:
        return TARGETS[resolved]
    if "." in resolved:
        return resolved
    log.warning("Unknown supervisor target %r; falling back to 'engine'", resolved)
    return TARGETS["engine"]


class FlashSupervisor:
    def __init__(self, script: Optional[str] = None) -> None:
        if script is None:
            script = resolve_target()
        self.d = DaemonProc(script)
        self._notified = False

    def _status(self) -> None:
        profit = total_profit()
        executions = exec_count()
        if profit is None:
            revenue_text = f"{C.RED}n/a{C.R}"
            progress = f"{C.DIM}(database unreadable){C.R}"
        else:
            pct = min(profit / THRESHOLD * 100, 100) if THRESHOLD > 0 else 100.0
            filled = int(pct / 5)
            bar = f"[{'#' * filled}{'.' * (20 - filled)}]"
            revenue_text = f"{C.BGRN}${profit:,.2f}{C.R}/{C.CYN}${THRESHOLD:,.0f}{C.R}"
            progress = f"{bar} ({pct:.0f}%)"
        exec_text = f"{C.BYLW}{executions}{C.R}" if executions is not None else "n/a"
        state = f"{C.BGRN}RUNNING{C.R}" if self.d.alive() else f"{C.RED}DEAD{C.R}"
        print(
            f"  [{time.strftime('%H:%M:%S')}] daemon={state}  "
            f"execs={exec_text}  revenue={revenue_text} {progress}  "
            f"restarts={self.d.restart_count()}/{MAX_RESTARTS}"
        )
        if profit is not None and profit >= THRESHOLD and not self._notified:
            self._notified = True
            print(f"\n  {C.BYLW}{C.B}*** WITHDRAWAL THRESHOLD REACHED ***{C.R}")
            print(
                f"  Call withdrawToken() on contract: "
                f"{C.BCYN}{os.getenv('FLASH_CONTRACT_ADDRESS', '(not set)')}{C.R}\n"
            )

    def run(self) -> None:
        print(f"{C.BCYN}{C.B}\n  Flash Loan Engine — Supervisor\n{C.R}")
        self.d.start()

        def _sig(_signum: int, _frame: object) -> None:
            self.d.stop()
            sys.exit(0)

        signal.signal(signal.SIGINT, _sig)
        signal.signal(signal.SIGTERM, _sig)
        while True:
            time.sleep(CHECK_S)
            self._status()
            if not self.d.alive():
                if self.d.restart_count() >= MAX_RESTARTS:
                    print(f"{C.RED}Max restarts reached. Stopping.{C.R}")
                    log.error("Max restarts (%d) reached; supervisor exiting", MAX_RESTARTS)
                    break
                print(f"{C.YLW}Daemon died — restarting…{C.R}")
                self.d.restart()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if _ENV_LOAD_ERROR:
        log.warning("Runtime .env not loaded: %s", _ENV_LOAD_ERROR)
    # Optional CLI override: `python3 flash_supervisor.py swarm` supervises the
    # always-on parallel scanner instead of the legacy single-process engine
    # (SUPERVISOR_TARGET env var works the same way; the CLI arg wins if both are set).
    target_arg = sys.argv[1] if len(sys.argv) > 1 else None
    FlashSupervisor(script=resolve_target(target_arg)).run()
