#!/usr/bin/env python3
"""
flash_supervisor.py — Process Supervisor
Monitors the flash-loan engine (or the swarm daemon), auto-restarts it on
crash, and reports the confirmed-trade revenue ledger the engine writes.

There is no withdrawal step to wait for: NexusFlashReceiver sweeps each trade's
profit to the owner wallet in the same transaction, so the figure reported here
is money that has already arrived, not a balance accumulating in a contract.
"""
import os, sys, time, signal, sqlite3, logging, subprocess, importlib, contextlib
from pathlib import Path

log = logging.getLogger('Supervisor')

# This module lives unpackaged at python/ root, next to the jdl_flash package
# (see pyproject.toml), so the package may not be on sys.path when we are
# loaded by path from cli.py / integrate.py.
_PYTHON_DIR = Path(__file__).resolve().parent
_RESOLVER_MODULE = 'jdl_flash.paths'

@contextlib.contextmanager
def _package_importable():
    """Put this file's directory on sys.path for the duration of one import.

    flash_supervisor.py lives unpackaged at python/ root, so `import jdl_flash`
    only resolves when that directory is importable. It is normally already on
    sys.path (an installed package, or cwd when run as `python3
    flash_supervisor.py`), and in that case this is a no-op.

    It is deliberately *scoped* and reverted on exit. An earlier revision
    inserted the path permanently and never removed it, which left the whole
    daemon with a module-shadowing surface for the rest of its life: anything
    that later prepends to sys.path, or drops a same-named module next to this
    file, silently changes what the running supervisor imports. Scoping keeps
    the window to the single import that needs it.
    """
    entry = str(_PYTHON_DIR)
    if entry in sys.path:
        yield
        return
    sys.path.insert(0, entry)
    try:
        yield
    finally:
        try:
            sys.path.remove(entry)
        except ValueError:  # pragma: no cover - another frame removed it first
            pass

def _resolve_paths():
    """Resolve (DATA_DIR, DB_PATH) from the one shared resolver.

    The supervisor sums the same `executions` table the engine writes and reports
    that sum as revenue (`jdl status`, `jdl show`), so it must never decide for
    itself which database it is looking at. Both paths come from `jdl_flash.paths`,
    which honours the FLASH_DB_PATH / JDL_FLASH_DB_PATH / FLASH_LOAN_DB_PATH env
    aliases and otherwise returns the production location — identical to the
    `Path.home()/'.flash_loan_engine'` this module used to hard-code. Setting no
    env var therefore changes nothing in production, and setting one redirects
    the supervisor and the engine together.

    That resolver is *production* code. An earlier revision imported
    `jdl_flash.test_db_guard` to borrow it, which meant this production module
    imported a test module — shipping the test module and its `sqlite3.connect`
    tripwire into the production wheel via pyproject's `packages = ["jdl_flash"]`,
    and forcing a global monkeypatch to be armed on import and disarmed again on
    every daemon start. That arm/disarm dance is precisely the fragility that
    let total_profit() report $0.00 forever: had the disarm ever been skipped or
    the ordering ever shifted, the tripwire would have refused the real ledger
    and total_profit()'s then-bare `except: return 0.0` would have hidden it
    while the daemon carried on trading. Importing a module that has no side
    effects removes the failure mode instead of defending against it, and
    total_profit() now raises LedgerUnavailable rather than inventing a zero.

    The fallback is the pre-existing production default. It is only reachable if
    the shared resolver cannot be imported at all — a broken install, where the
    supervisor could not launch `jdl_flash.flash_loan_engine` either — and it
    warns rather than failing, so this wiring can never stop the daemon starting.
    """
    fallback_dir = Path.home()/'.flash_loan_engine'
    fallback_db  = fallback_dir/'flash.db'
    try:
        with _package_importable():
            resolver = importlib.import_module(_RESOLVER_MODULE)
    except Exception as e:  # noqa: BLE001 - never block daemon startup
        log.warning(f'Shared DB-path resolver unavailable ({e}); '
                    f'falling back to {fallback_db}')
        return fallback_dir, fallback_db
    return resolver.resolve_engine_data_dir(), resolver.resolve_db_path()

DATA_DIR, DB_PATH = _resolve_paths()
PID_FILE = DATA_DIR/'daemon.pid'
LOG_FILE = DATA_DIR/'daemon.log'

CHECK_S      = 30
RESTART_S    = 10
MAX_RESTARTS = 20

class C:
    R="\033[0m"; B="\033[1m"; RED="\033[31m"; GRN="\033[32m"
    YLW="\033[33m"; CYN="\033[36m"; BGRN="\033[92m"; BYLW="\033[93m"; BCYN="\033[96m"

# Same real-revenue clause the engine's RevenueTracker applies (flash_loan_engine.py
# `_REAL_REVENUE_CLAUSE`). A fixture/test/sim/dry row is retained in the table for
# audit but must never count as money earned: summing 'TEST' rows here is what made
# `jdl status` print $7.20 of revenue for a system that had never broadcast a tx.
REAL_REVENUE_WHERE = (
    "success=1 "
    "AND strategy IS NOT 'TEST' "
    "AND strategy NOT LIKE 'TEST!_%' ESCAPE '!' "
    "AND strategy NOT LIKE 'sim!_%' ESCAPE '!' "
    "AND strategy NOT LIKE 'dry!_%' ESCAPE '!'"
)

class LedgerUnavailable(RuntimeError):
    """The revenue ledger exists but could not be read.

    Callers must show this, never a number. An unreadable ledger reported as
    $0.00 is indistinguishable from a bot that has earned nothing — that silent
    zero is what once let the supervisor report $0.00 forever while the daemon
    kept trading.
    """

def _ledger_scalar(sql: str):
    """One value from the engine's `executions` table, or None if there is none yet.

    None means there is legitimately nothing to read: no database file (the
    engine has never run on this device; the file is NOT created here) or no
    `executions` table (the risk governor can create the shared database before
    the engine's first start). Every other failure — corruption, a lock held
    past the timeout, permissions — raises LedgerUnavailable.
    """
    db = Path(DB_PATH)
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(db, timeout=10.0)
        try:
            return con.execute(sql).fetchone()[0]
        finally:
            con.close()
    except sqlite3.OperationalError as e:
        if str(e) == 'no such table: executions':
            return None
        raise LedgerUnavailable(f'{db}: {e}') from e
    except sqlite3.Error as e:
        raise LedgerUnavailable(f'{db}: {e}') from e

def total_profit() -> float:
    """Net USD of real confirmed trades. Raises LedgerUnavailable if unreadable."""
    value = _ledger_scalar(f'SELECT COALESCE(SUM(net_usd),0) FROM executions WHERE {REAL_REVENUE_WHERE}')
    return float(value) if value is not None else 0.0

def exec_count() -> int:
    """Number of real confirmed trades. Raises LedgerUnavailable if unreadable."""
    value = _ledger_scalar(f'SELECT COUNT(*) FROM executions WHERE {REAL_REVENUE_WHERE}')
    return int(value) if value is not None else 0

class DaemonProc:
    def __init__(self, script):
        self.script=script; self.proc=None; self._hist=[]; self._starts=0
    def start(self):
        DATA_DIR.mkdir(parents=True,exist_ok=True)
        fd=open(LOG_FILE,'a')
        self.proc=subprocess.Popen([sys.executable,'-m',self.script],stdout=fd,stderr=fd,
            cwd=str(Path(__file__).resolve().parent),
            preexec_fn=os.setsid if hasattr(os,'setsid') else None)
        self._starts+=1
        PID_FILE.write_text(str(self.proc.pid))
        log.info(f'Daemon PID={self.proc.pid}')
    def alive(self): return self.proc is not None and self.proc.poll() is None
    def stop(self):
        if self.proc and self.alive():
            try: os.killpg(os.getpgid(self.proc.pid),signal.SIGTERM); self.proc.wait(timeout=8)
            except: pass
        if PID_FILE.exists(): PID_FILE.unlink()
    def restart(self):
        now=time.time(); self._hist=[t for t in self._hist if now-t<3600]; self._hist.append(now)
        self.stop(); time.sleep(RESTART_S); self.start()
    def restart_count(self): now=time.time(); return sum(1 for t in self._hist if now-t<3600)

TARGETS = {
    # The headless loop, not the `flashloan` dashboard: a supervised process has
    # no terminal, and the dashboard exits on EOF the moment it asks for input.
    'engine': 'jdl_flash.engine_daemon',
    'swarm':  'jdl_flash.swarm_daemon',
}

def resolve_target(spec=None):
    """Resolve a supervision target to a `python -m`-able module path.

    Accepts a TARGETS key ('engine', 'swarm'), a raw module path (anything
    containing a dot, passed through as-is), or None (falls back to the
    SUPERVISOR_TARGET env var, defaulting to 'engine' — unchanged behavior).
    """
    spec = spec if spec is not None else os.getenv('SUPERVISOR_TARGET', 'engine')
    if spec in TARGETS:
        return TARGETS[spec]
    if '.' in spec:
        return spec
    return TARGETS['engine']

class FlashSupervisor:
    def __init__(self, script=None):
        if script is None: script=resolve_target()  # run via python -m
        self.d=DaemonProc(script)

    def _status(self):
        st=f'{C.BGRN}RUNNING{C.R}' if self.d.alive() else f'{C.RED}DEAD{C.R}'
        try:
            execs=f'{C.BYLW}{exec_count()}{C.R}'
            revenue=f'{C.BGRN}${total_profit():,.2f}{C.R}'
        except LedgerUnavailable as e:
            log.error(f'revenue ledger unreadable: {e}')
            execs=revenue=f'{C.RED}unavailable{C.R}'
        print(f'  [{time.strftime("%H:%M:%S")}] daemon={st}  '
              f'execs={execs}  revenue={revenue}  '
              f'restarts={self.d.restart_count()}/{MAX_RESTARTS}')

    def run(self):
        print(f'{C.BCYN}{C.B}\n  Flash Loan Engine — Supervisor\n{C.R}')
        print(f'  Revenue = confirmed trades in {DB_PATH}; each trade\'s profit is swept '
              f'to the owner wallet in the same transaction.\n')
        self.d.start()
        def _sig(s,_): self.d.stop(); sys.exit(0)
        signal.signal(signal.SIGINT,_sig); signal.signal(signal.SIGTERM,_sig)
        while True:
            time.sleep(CHECK_S)
            self._status()
            if not self.d.alive():
                if self.d.restart_count()>=MAX_RESTARTS:
                    print(f'{C.RED}Max restarts reached. Stopping.{C.R}'); break
                print(f'{C.YLW}Daemon died — restarting…{C.R}')
                self.d.restart()

if __name__=='__main__':
    logging.basicConfig(level=logging.INFO,format='%(levelname)s %(message)s')
    # Optional CLI override: `python3 flash_supervisor.py swarm` supervises the
    # always-on parallel scanner instead of the legacy single-process engine
    # (SUPERVISOR_TARGET env var works the same way; the CLI arg wins if both are set).
    target = sys.argv[1] if len(sys.argv) > 1 else None
    FlashSupervisor(script=resolve_target(target)).run()
