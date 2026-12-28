"""
engine_daemon.py — the flash-loan engine without the dashboard, for supervision.

`jdl supervisor` (flash_supervisor.py) runs its target with no terminal: under
nohup, Termux:Boot or systemd, stdin is not a TTY. The engine's interactive entry
point (`flashloan`) is a menu blocked on input(), so a supervised engine used to
read EOF, print "Goodbye." and exit within seconds; the supervisor restarted it
until MAX_RESTARTS and then gave up. The automation loop never ran unattended.

This entry point runs the same loop as menu [1] — FlashDaemon.start(): live
quotes, the risk gate, the configured execution route, receipt-confirmed revenue —
against the same database, and nothing in it waits for a keyboard.

Run: python3 -m jdl_flash.engine_daemon   (or: jdl supervisor)
"""
import asyncio
import logging
import sys

from jdl_flash import flash_loan_engine as e


def describe() -> list:
    """What this daemon will do, in the terms the operator configured."""
    if not e.CONTRACT:
        mode = "SCAN ONLY (no FLASH_CONTRACT_ADDRESS)"
    elif e.LIVE_EXEC:
        mode = f"LIVE — broadcasting to {e.CONTRACT}"
    else:
        mode = f"DRY-RUN — calldata built for {e.CONTRACT}, nothing broadcast"
    fx = (f"on — loops ≤{e.FX_MAX_HOPS} hops, pools ≥ ${e.FX_MIN_POOL_USD:,.0f}, "
          f"{e.FX_VERIFY_PER_CYCLE} quoted per cycle" if e.FX_ENABLED else "off (FX_ENABLED=0)")
    return [
        f"chain {e.CHAIN_ID} · route {e.execution_route()} · {mode}",
        f"loan {f'sized up to ${e.MAX_LOAN_USD:,.0f}' if e.MAXIMISE_REVENUE else f'${e.REAL_LOAN_USD:,.0f}'}"
        f" · profit floor ${e.MIN_PROFIT_USD:.2f} · cycle {e.CYCLE_SEC}s (down to {e.FAST_CYCLE_SEC:g}s "
        f"while the market moves) · db {e.DB_PATH}",
        f"currency loops {fx}",
    ]


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    e.init_db()
    for line in describe():
        logging.info(f"engine daemon: {line}")
    for warning in e.validate_env_config():
        logging.warning(f"config: {warning}")
    daemon = e.FlashDaemon()
    try:
        asyncio.run(daemon.start(interval=e.CYCLE_SEC, verbose=True))
    except KeyboardInterrupt:
        daemon.stop()
    logging.info(f"engine daemon stopped: cycles={daemon.cycle} errors={daemon.errors} "
                 f"blocked={daemon.blocked}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
