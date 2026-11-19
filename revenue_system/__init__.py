"""Revenue tracking and RPC monitoring for flipflowglobal DeFi projects.

This is the standalone, project-agnostic revenue toolkit deployed to devices
(Termux/Ubuntu) by ``scripts/deploy_termux.sh``. It is intentionally decoupled
from ``python/jdl_flash`` so it can be dropped into any project directory that
only has a SQLite ``.db`` and stdlib + ``requests``/``web3`` available.

Public API:
    record_flash_arbitrage, record_withdrawal  -- write trade/withdrawal rows
    ChainHealthChecker, ChainMonitorDaemon      -- RPC health monitoring

``revenue_recording`` is imported eagerly: it is stdlib-only, and callers must be
able to record trades on a host with no ``requests``/``web3`` installed. The RPC
monitor is imported lazily by ``__getattr__`` so importing the package (and the
recording API) never requires those optional dependencies.
"""
from .revenue_recording import record_flash_arbitrage, record_withdrawal

__all__ = [
    "record_flash_arbitrage",
    "record_withdrawal",
    "ChainHealthChecker",
    "ChainMonitorDaemon",
]

_LAZY_EXPORTS = {
    "ChainHealthChecker": ".chain_monitor_fixed",
    "ChainMonitorDaemon": ".chain_monitor_fixed",
}


def __getattr__(name: str):
    """Resolve the optional RPC-monitor classes on first access (PEP 562)."""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value
