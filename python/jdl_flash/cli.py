"""
cli.py — single `jdl` entry point for every command in this system.

Before this, each piece had its own separate invocation style: `flashloan` /
`flashpro` (installed console-scripts), `python3 flash_supervisor.py [target]`,
`python3 -m jdl_flash.swarm_daemon`, `python3 jdl_flash/deploy_receiver.py`, and
five different `python3 jdl_flash/test_*.py` files run one at a time. `jdl
--help` now lists all of it as subcommands of one command; nothing here
duplicates logic — every subcommand is a thin call into the existing function
or module that already did the work.

flash_supervisor.py lives at the repo's python/ root, not inside this package
(deliberately unpackaged — see pyproject.toml's comment on why), so it can't be
`import`ed the normal way from here; `_load_flash_supervisor()` loads it by
file path instead, same module, no copy-paste.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

# All test files this system has, in the same order/grouping as ci.yml — `jdl
# test` and CI should never drift out of sync with each other.
_PACKAGED_TESTS = [
    "test_flash_engine.py",
    "test_fx_engine.py",
    "test_fx_patterns.py",
    "test_swarm_runtime.py",
    "test_bot_swarm.py",
    "test_wallet_lanes.py",
    "test_swarm_wiring.py",
    "test_swarm_daemon.py",
    "test_config_validation.py",
    "test_config.py",
    # EVM chain registry used by the scanner/executor (chain ids, Aave V3 pools,
    # Uniswap venues, token addresses/decimals) and chain-aware scanner wiring.
    "test_chain_configs.py",
    # Multi-chain dry-run rotation, per-chain price feeds/venues/premium and the
    # Alchemy RPC kill switch.
    "test_multichain_paper.py",
    # Optimal loan-size math (concave optimum, marginal condition, capital caps,
    # water-filling split routing) and split-step calldata encoding.
    "test_sizing_math.py",
    "test_convex_route.py",
    "test_liquidation_eval.py",
    "test_split_routing.py",
    # Subgraph borrower-candidate discovery (The Graph, key-gated gateway).
    "test_borrower_discovery.py",
    # Flash-loan / swap / HIGH-LOW visibility in multi-cycle autocycle display.
    "test_autocycle_display.py",
    "test_risk_limits.py",
    "test_gelato_relay.py",
    "test_revenue_reconciliation.py",
    # Pool discovery across Uniswap/SushiSwap/PancakeSwap/Camelot, the cross-pool
    # scanner's routing, pruning and sizing, and the protocol-3 swap steps.
    "test_venues.py",
    "test_env_autowire.py",
    "test_platform_detect.py",
    "test_integrate.py",
    # The canonical RPC endpoint builder: multi-public failover pool, chain-aware
    # Sepolia list, priority ordering, placeholder filtering and dedup.
    "test_rpc_endpoints.py",
    "test_rpc_pool.py",
    "test_sent_trades.py",
    # The .env wiring contract: a real child interpreter proves the engine reads
    # ~/jdl/.env, sentinels reach every knob, a bad key closes the live gate.
    "test_env_wiring.py",
    "test_broadcast_guard.py",
    "test_sepolia.py",
    "test_wallet.py",
    "test_golive.py",
    "test_sepolia_collect.py",
    "test_cli.py",
    # The database-guard suite. Listed so `jdl test` (and therefore CI, which
    # runs exactly this list) actually executes it: it was missing here, which
    # made ~600 lines of tripwire tests dead code that nothing ever ran.
    "test_db_guard.py",
    # The web3 import contract. Listed for the same reason, and because it is
    # the only suite that can fail on a broken/missing web3: test_swarm_wiring.py
    # force-sets WEB3_OK = True, so a pin that makes the engine's
    # `from web3.middleware import geth_poa_middleware` fail left the whole
    # suite green while the engine could not broadcast a single transaction.
    "test_web3_contract.py",
    # The go-live preflight behind `jdl ready`. Registered because a readiness
    # gate nobody exercises is a readiness gate nobody can trust: this suite
    # proves that nothing short of a funded wallet, a deployed receiver, a
    # reachable chain and explicit consent can ever produce READY.
    "test_readiness.py",
    # The pre-broadcast funding guard on NexusExecutor.send — the only code path
    # that can spend real money. Registered because an untested money-spending
    # guard is an assumed one, and because this suite pins the guard against the
    # live gas price and gas estimate rather than a fixed number.
    "test_executor_funding.py",
    # Mainnet connectivity verification (endpoint, chain-id, latency, gas price
    # per runtime, plus a credential-leak teeth probe). Listed so `jdl test` —
    # and therefore CI — actually runs it; it shipped unregistered, which made
    # ~1,200 lines of redaction and probe assertions dead code.
    "test_connectivity.py",
    # The decision math library: constant-product arbitrage geometry, the
    # execution EV / conservative Beta lower-credible-bound gate, Kelly sizing,
    # Thompson allocation with evidence replay, and Cornish-Fisher VaR/CVaR.
    "test_quant_decision.py",
    # Risk-adjusted decision mathematics for dry-run paper trades: exact
    # regularized incomplete beta, posterior edge confidence, exponential
    # utility certainty equivalent, empirical CVaR and the composite decision.
    "test_paper_decision.py",
    # Persistent simulated paper-trading account and ledger for dry-run cycles:
    # starting 100,000 USD balance, approved-trade booking, atomic writes and
    # strict validation of every booked field and decision payload.
    "test_paper_account.py",
    # The persisted learning loop: quote observations -> route/global fill
    # posteriors -> EV gate decisions -> risk_events outcome attribution, and
    # the engine wiring of each write into the scanner, cycle and swarm paths.
    "test_learning_loop.py",
    # The read-only edge-reality analyzer that measures whether any real fill
    # has ever landed before trusting the decision gate's assumptions.
    "test_edge_reality.py",
    # The live-mainnet dry-run paper-trade runner (`jdl dryrun`): execution
    # forced off for the whole run with flags/feed restored, per-cycle true
    # results (OFFLINE/NO_EDGE/DRY) plus explicit simulated paper_trade
    # outcomes, NDJSON output, cadence loop and restoration on every exit path.
    "test_dryrun.py",
    # Dry-run trades executed on live mainnet state through eth_simulateV1:
    # request shape, settled/reverted accounting, endpoint failover and the
    # paper_trade values derived from it. Offline: the RPC is injected.
    "test_mainnet_sim.py",
    # The read-only learning-loop training-data page (`jdl training`):
    # read-only SQLite access (never creates files/tables), honest missing/
    # empty/corrupt states, HTML escaping + CSP/no-JS meta refresh, HTML/JSON
    # routes, 404/405 handling and the --out/--json CLI.
    "test_training_page.py",
    # The dry-run cycle dashboard & training terminal page: per-outcome valuation
    # (if-filled win/loss + live floor/EV-gate decision and value), real
    # dryrun.run_cycles on a live FlashDaemon in an isolated ledger, training
    # ledger deltas, and both the engine [d] and pro [10] entry points.
    "test_dryrun_tui.py",
    # The one-shot engine operations behind `jdl scan/quote/edges/size/…`:
    # every report built from injected live objects, exit codes per outcome,
    # and the guarantee that inspection never writes the learning/risk ledger.
    "test_ops.py",
    # The advanced integrator's menus: prediction models, ridge regression,
    # injected optimizer/triangular/swarm wiring, and EOF-safe main().
    "test_flash_pro.py",
]


def _python_dir() -> Path:
    """The repo's python/ directory (this package's parent)."""
    from jdl_flash._paths import python_dir

    return python_dir()


def _load_flash_supervisor() -> ModuleType:
    from jdl_flash._paths import load_flash_supervisor

    return load_flash_supervisor()


def cmd_run(_args: argparse.Namespace) -> int:
    from jdl_flash.flash_loan_engine import _run

    _run()
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    """`jdl start flashloan` — plain-English alias for `jdl run` (the
    interactive engine's terminal dashboard)."""
    if args.target == "flashloan":
        return cmd_run(args)
    raise ValueError(f"unknown start target: {args.target!r}")  # unreachable — argparse enforces choices


def cmd_pro(_args: argparse.Namespace) -> int:
    from jdl_flash.flash_pro import main as flash_pro_main

    return int(flash_pro_main() or 0)


def cmd_swarm(_args: argparse.Namespace) -> int:
    from jdl_flash.swarm_daemon import main as swarm_daemon_main

    return swarm_daemon_main()


def cmd_dryrun(args: argparse.Namespace) -> int:
    """`jdl dryrun` — multi-chain mainnet paper-trade cycles; never broadcasts."""
    from jdl_flash import dryrun

    return dryrun.run_cli(
        args.cycles, args.interval, args.json_mode, args.train_report,
        getattr(args, "chains", "all"))


def cmd_training(args: argparse.Namespace) -> int:
    """`jdl training` — read-only training-data page / JSON over the learning ledger."""
    from jdl_flash import training_page

    return training_page.run(args)


def cmd_ops(args: argparse.Namespace) -> int:
    """Dispatch a one-shot engine operation to its implementation in ops.py.

    Every one-shot operation shares this handler; `args.ops_handler` names the
    exact function (run_scan, run_lanes, …), which keeps the parser table the
    single place a command is declared instead of one boilerplate wrapper per
    command.
    """
    from jdl_flash import ops

    handler = getattr(ops, args.ops_handler)
    return int(handler(args))


# Steps after the code install in `jdl update`, isolated in one function so the
# update tests can replace it wholesale: the real one rewrites ~/jdl/.env (from
# values already on this machine) and opens the live ledger, which a test must
# never do.
def _verify_chain_configs() -> bool:
    """Prove the installed package exposes the EVM chain-config surface.

    `jdl update` must pick up every new module, not just the files it happens
    to import elsewhere: if the chain registry is missing or out of sync with
    the engine's supported-chain map, the update is considered failed.
    """
    try:
        from jdl_flash.chain_configs import CHAIN_CONFIGS
        from jdl_flash.flash_loan_engine import EVM_CHAIN_CONFIGS, supported_evm_chains
    except Exception as exc:
        print(f"  ✗ chain config import failed: {type(exc).__name__}: {exc}")
        return False

    registry = supported_evm_chains()
    missing = sorted(cid for cid in CHAIN_CONFIGS if cid not in registry or cid not in EVM_CHAIN_CONFIGS)
    if missing:
        print(f"  ✗ chain registry out of sync — missing chain id(s): {missing}")
        return False
    for cid, cfg in CHAIN_CONFIGS.items():
        entry = registry.get(cid) or {}
        if entry.get("aave_v3_pool") != cfg.aave_v3_pool:
            print(f"  ✗ chain {cid} Aave pool mismatch between chain_configs and engine registry")
            return False
    names = ", ".join(sorted(cfg.name for cfg in CHAIN_CONFIGS.values()))
    print(f"  ✓ EVM chain configs ready: {len(CHAIN_CONFIGS)} chains ({names})")
    return True


def _post_update_steps() -> int:
    """Re-wire .env, migrate the learning/risk schema, prove the import path.

    Prints key names and states only, never a value: this file holds the
    private key. Returns 0 unless the installed package does not resolve to
    this checkout or lacks the chain-config surface (a broken install is an
    update failure; a locked database or an unresolved optional key is a
    warning the operator can fix later).
    """
    rc = 0
    try:
        from jdl_flash.env_autowire import autowire

        report = autowire(quiet=True)
        for key in sorted(report["filled"]):
            print(f"  ✓ {key} wired")
        if report["unresolved"]:
            print(f"  ⚠ still need a human: {', '.join(report['unresolved'])}")
    except Exception as exc:
        print(f"  ⚠ .env re-wire skipped: {type(exc).__name__}: {exc}")

    try:
        from jdl_flash import flash_loan_engine as engine
        from jdl_flash.learning_loop import ensure_schema
        from jdl_flash.risk_limits import RiskGovernor

        db = engine.DB_PATH
        db.parent.mkdir(parents=True, exist_ok=True)
        ensure_schema(db)
        RiskGovernor(db_path=db).close()
        print(f"  ✓ learning + risk schema ready: {db}")
    except Exception as exc:
        print(f"  ⚠ schema refresh skipped: {type(exc).__name__}: {exc}")
        print("    (a running engine can hold the database; stop it and re-run `jdl update`)")

    try:
        import jdl_flash

        resolved = Path(jdl_flash.__file__).resolve()
        expected = _python_dir().resolve()
        if str(resolved).startswith(str(expected) + os.sep):
            print(f"  ✓ jdl_flash → {resolved}")
        else:
            print(f"  ✗ jdl_flash resolves outside this checkout: {resolved} (expected under {expected})")
            rc = 1
    except Exception as exc:
        print(f"  ✗ could not import jdl_flash: {type(exc).__name__}: {exc}")
        rc = 1

    if not _verify_chain_configs():
        rc = 1
    return rc


def cmd_supervisor(args: argparse.Namespace) -> int:
    fs = _load_flash_supervisor()
    fs.FlashSupervisor(script=fs.resolve_target(args.target)).run()
    return 0


def cmd_wallet(args: argparse.Namespace) -> int:
    """`jdl wallet new` — create the owner key on this device; `jdl wallet address`
    — show which address ~/jdl/.env's key controls. Neither ever prints a key."""
    from jdl_flash import wallet

    if args.action == "address":
        try:
            address = wallet.configured_address()
        except wallet.WalletError as exc:
            print(f"  ✗ {exc}")
            return 1
        if not address:
            print("  No private key in ~/jdl/.env yet — create one with `jdl wallet new`.")
            return 1
        print(f"  {address}")
        return 0
    try:
        result = wallet.create(replace=args.replace)
    except wallet.WalletError as exc:
        print(f"  ✗ {exc}")
        return 1
    for line in wallet.report(result):
        print(f"  {line}" if line else "")
    return 0


def cmd_golive(argv) -> int:
    """`jdl golive` — every step from a fresh device to live trading, each one
    checked, fixed and re-checked; resumable. See jdl_flash/golive.py."""
    from jdl_flash import golive

    return golive.main(list(argv) if isinstance(argv, (list, tuple)) else [])


def cmd_collect(args: argparse.Namespace) -> int:
    """`jdl collect sepolia` — put the test ETH, USDC and WETH the Sepolia
    rehearsal spends into the wallet (wrap, borrow, bridge, or faucets + wait),
    then optionally run the rehearsal. See jdl_flash/sepolia_collect.py."""
    from jdl_flash import sepolia_collect

    return sepolia_collect.main(list(args.options))


def cmd_testnet_flash(_args: argparse.Namespace) -> int:
    """`jdl testnet-flash` — broadcast one real flash loan on Arbitrum Sepolia
    through your receiver and seeded MockV3Router, and verify it on-chain."""
    from jdl_flash.test_testnet_flashloan import main as flash_main
    return flash_main()


def cmd_deploy(args: argparse.Namespace) -> int:
    withdraw = getattr(args, "withdraw", False)
    if withdraw and args.target != "mock-router":
        print("✗ --withdraw only applies to `jdl deploy mock-router`.")
        return 2
    if args.target == "mock-router":
        from jdl_flash.deploy_mock_router import main as mock_main
        return mock_main(["--withdraw"] if withdraw else [])
    if args.target == "receiver":
        from jdl_flash.deploy_receiver import main as deploy_main
    else:
        from jdl_flash.deploy_gelato import main as deploy_main
    rc = deploy_main()
    return rc if isinstance(rc, int) else 0


# Module-level so tests can monkeypatch it to a fake instead of touching real
# git/pip/network — every cmd_update step goes through this one name.
_run_subprocess = subprocess.run


def cmd_update(args: argparse.Namespace) -> int:
    """git pull + reinstall, so every installed command (flashloan/flashpro/jdl,
    and the jdl_native fast path if buildable) is brought up to date in one call
    instead of four separate manual steps."""
    repo_dir = _python_dir().parent

    if _run_subprocess(["git", "-C", str(repo_dir), "rev-parse", "--is-inside-work-tree"],
                        capture_output=True, text=True).returncode != 0:
        print("  ✗ not a git checkout — clone the repo with git to use `jdl update`.")
        return 1

    status = _run_subprocess(["git", "-C", str(repo_dir), "status", "--porcelain"],
                              capture_output=True, text=True)
    if status.stdout.strip() and not args.force:
        print("  ✗ local changes detected — refusing to `git pull` over them:\n")
        print(status.stdout)
        print("    Commit or stash your changes first, or re-run with --force to pull anyway.")
        return 1

    print("  ▶ git pull --ff-only …")
    if _run_subprocess(["git", "-C", str(repo_dir), "pull", "--ff-only"]).returncode != 0:
        print("  ✗ git pull failed — resolve manually (see above).")
        return 1

    print("  ▶ reinstalling jdl_flash (updates flashloan/flashpro/jdl on PATH) …")
    if _run_subprocess([sys.executable, "-m", "pip", "install", "-e", str(_python_dir())]).returncode != 0:
        print("  ✗ pip install -e failed — see above.")
        return 1

    native_setup = _python_dir() / "jdl_native" / "setup.py"
    if native_setup.is_file():
        print("  ▶ rebuilding jdl_native's Cython extension (best-effort — the ctypes/")
        print("    subprocess/pure-python fallbacks keep working either way, see POLYGLOT.md) …")
        _run_subprocess([sys.executable, "setup.py", "build_ext", "--inplace"], cwd=str(native_setup.parent))

    print("  ▶ re-wiring ~/jdl/.env and refreshing the learning/risk schema …")
    if _post_update_steps() != 0:
        print("  ✗ post-update steps failed (the package update itself succeeded).")
        return 1

    print("  ✓ update complete — run `jdl test` to confirm everything still passes.")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    # The Termux:Boot hook is an OS-level install step (symlinks, permission
    # checks) that setup.sh already does correctly per-platform — call straight
    # through rather than re-implementing any of that here.
    setup_sh = _python_dir().parent / "setup.sh"
    return subprocess.run(["bash", str(setup_sh), "swarm-boot"]).returncode


def cmd_setup(_args: argparse.Namespace) -> int:
    """`jdl install` — the plain-English one-shot setup: detect the platform
    (Termux/UserLAnd/WSL/Ubuntu/macOS/native Windows), run the matching
    dependency installer (setup.sh's Python/Node/Foundry/Rust steps on every
    POSIX platform, scripts/setup.ps1 on native Windows), then auto-wire
    ~/jdl/.env from every .env file reachable on this machine — no directory
    names needed, no manual copy-paste."""
    from jdl_flash.platform_detect import detect_platform, is_posix_installer

    plat = detect_platform()
    print(f"  Platform detected: {plat}")
    repo_root = _python_dir().parent

    if is_posix_installer(plat):
        rc = subprocess.run(["bash", str(repo_root / "setup.sh")]).returncode
    else:
        rc = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(repo_root / "scripts" / "setup.ps1")]
        ).returncode

    if rc != 0:
        print("  ✗ dependency install failed — see output above.")
        return rc

    print("\n  ▶ wiring .env from every .env file reachable on this machine …")
    from jdl_flash.env_autowire import autowire

    report = autowire()
    if report["unresolved"]:
        print(f"\n  {len(report['unresolved'])} value(s) still need a human: {', '.join(report['unresolved'])}")
        print("  (nobody on this machine has ever set them — add them to ~/jdl/.env by hand)")
    else:
        print("\n  ✓ .env fully wired — no manual edits needed.")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    """`jdl show flashloans` — live activity: a status line on a loop plus a
    tail of the supervisor's daemon.log if one exists. Reads state only
    (never starts anything), so it's safe to run from a second shell/screen
    alongside `jdl supervisor` or `jdl run`."""
    fs = _load_flash_supervisor()
    log_file = fs.LOG_FILE
    print(f"  Watching {fs.DATA_DIR}  (Ctrl+C to stop)\n")
    pos = log_file.stat().st_size if log_file.exists() else 0

    def _tick() -> None:
        nonlocal pos
        from jdl_flash import integrate

        execs, revenue = _ledger_summary(fs)
        pid = integrate.live_daemon_pid(fs.PID_FILE)
        state = f"RUNNING (pid {pid})" if pid is not None else "not running"
        print(f"  [{time.strftime('%H:%M:%S')}] daemon={state}  execs={execs}  revenue={revenue}")
        if log_file.exists():
            with log_file.open() as f:
                f.seek(pos)
                new = f.read()
                pos = f.tell()
            for line in new.splitlines():
                print(f"    {line}")

    if args.once:
        _tick()
        return 0

    try:
        while True:
            _tick()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n  stopped.")
    return 0


def cmd_integrate(args: argparse.Namespace) -> int:
    """`jdl integrate` — verifies the wiring between every system function
    (.env, wallet/RPC reachability, deployed contract, supervised daemon) and
    prints one line per link so a broken connection is obvious at a glance.
    --watch re-checks on a loop, so it can be left running in a second
    shell/screen."""
    from jdl_flash.integrate import run_checks

    def _once() -> bool:
        results = run_checks()
        for label, ok, detail in results:
            mark = "✓" if ok else "✗"
            print(f"  {mark} {label}: {detail}")
        return all(ok for _label, ok, _detail in results)

    if not args.watch:
        return 0 if _once() else 1

    try:
        while True:
            print(f"\n{'=' * 60}\n  {time.strftime('%H:%M:%S')}\n{'=' * 60}")
            _once()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n  stopped.")
    return 0


def _print_risk_status() -> None:
    """Risk posture: why the bot is or isn't currently allowed to execute.

    This is the first question an operator asks when a running daemon stops
    trading, and without it the risk gate would be an invisible black box —
    a bot silently refusing every opportunity looks identical to a bot finding
    none. Best-effort: a status command must never fail because of it.
    """
    try:
        from jdl_flash import flash_loan_engine as engine

        for line in engine.validate_env_config():
            print(f"  ⚠ config:          {line}")

        risk = engine.build_risk_governor().status()
        state = "EXECUTING" if risk["executing"] else f"BLOCKED ({risk['block_code']})"
        print(f"  Risk gate:         {state}")
        if not risk["executing"]:
            print(f"    reason:          {risk['block_reason']}")
        cooldown = risk["cooldown_remaining_s"]
        cooldown_note = f"  (cooldown {cooldown:.0f}s remaining)" if cooldown else ""
        print(f"    failure streak:  {risk['consecutive_failures']}"
              f"/{risk['max_consecutive_failures']}{cooldown_note}")
        print(f"    today ({risk['day']}): {risk['today_successes']} ok · "
              f"{risk['today_failures']} failed · {risk['today_skipped']} skipped · "
              f"{risk['today_blocked']} blocked · ${risk['today_gas_usd']:,.2f} gas")
        print(f"    daily P&L:       ${risk['daily_net_usd']:,.2f} "
              f"(loss cap ${risk['max_daily_loss_usd']:,.2f})")
        print(f"    kill switch:     {'ENGAGED — ' if risk['halted'] else 'clear — '}{risk['halt_file']}")
    except Exception as exc:  # pragma: no cover - diagnostics only
        print(f"  Risk gate:         unavailable ({exc})")


def _print_learning_status() -> None:
    """Learning loop: quote density, fill posterior and gate decisions per route.

    Read-only and best-effort — a status command must never fail because of a
    diagnostic. Reads the same shared ledger the engine writes.
    """
    try:
        from jdl_flash import learning_loop as ll

        text = ll.render_snapshot(ll.learning_snapshot())
    except Exception as exc:  # pragma: no cover - diagnostics only
        print(f"  Learning loop:     unavailable ({exc})")
        return
    for line in text.splitlines():
        print(f"  {line}")


def _ledger_summary(fs) -> tuple[str, str]:
    """(executions, revenue) as display strings from the supervisor's ledger reads.

    An unreadable ledger is shown as unavailable with the reason — never as 0,
    which would be indistinguishable from a bot that has earned nothing.
    """
    try:
        return str(fs.exec_count()), f"${fs.total_profit():,.2f}"
    except fs.LedgerUnavailable as exc:
        unavailable = f"unavailable ({exc})"
        return unavailable, unavailable


def cmd_status(_args: argparse.Namespace) -> int:
    fs = _load_flash_supervisor()
    from jdl_flash import integrate

    execs, revenue = _ledger_summary(fs)
    pid = integrate.live_daemon_pid(fs.PID_FILE)
    print(f"  Supervised daemon: {'RUNNING (pid ' + str(pid) + ')' if pid is not None else 'not running'}")
    print(f"  Executions:        {execs}")
    print(f"  Revenue:           {revenue}  (confirmed trades; profit is swept to the owner wallet each trade)")
    print(f"  Data dir:          {fs.DATA_DIR}")
    _print_risk_status()
    _print_learning_status()
    return 0


def _resolve_test_suites(filter_str: str | None) -> tuple[Path, list[Path]]:
    python_dir = _python_dir()
    suites = [python_dir / "jdl_flash" / name for name in _PACKAGED_TESTS]
    suites.append(python_dir / "test_flash_supervisor.py")
    suites.append(python_dir / "jdl_native" / "test_jdl_native.py")
    if filter_str:
        suites = [s for s in suites if filter_str in s.name]
    return python_dir, suites


def _run_test_suites(python_dir: Path, suites: list[Path]) -> list[Path]:
    """Runs each suite, prints its header, returns the ones that failed.

    Every suite runs in its own interpreter, so import-time state cannot leak
    between suites. The child env is given an explicit PYTHONPATH and the
    JDL_TEST_DB_GUARD marker so that python/sitecustomize.py — which is what
    that PYTHONPATH makes importable at startup — arms the live-database
    tripwire before the suite's first line of code executes. A suite written
    next year that forgets to import the guard itself therefore still cannot
    open ~/.flash_loan_engine/flash.db.
    """
    failed = []
    child_env = _test_child_env(python_dir)
    for suite in suites:
        print(f"\n{'=' * 60}\n  {suite.relative_to(python_dir)}\n{'=' * 60}")
        rc = subprocess.run(
            [sys.executable, str(suite)], cwd=python_dir, env=child_env
        ).returncode
        if rc != 0:
            failed.append(suite)
    return failed


def _test_child_env(python_dir: Path) -> dict[str, str]:
    """Environment for a suite subprocess: wires the guard's startup hook.

    Returns a copy of the current environment with ``python_dir`` first on
    ``PYTHONPATH`` (so ``python/sitecustomize.py`` is importable at
    interpreter startup, ahead of any stdlib copy) and the
    ``JDL_TEST_DB_GUARD`` marker set. Production processes never get the
    marker, and the sitecustomize hook is a strict no-op without it — its
    presence here only ever arms the tripwire for jdl test's own children.
    """
    env = dict(os.environ)
    existing = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    python_dir_str = str(python_dir)
    if python_dir_str not in existing:
        existing.insert(0, python_dir_str)
    env["PYTHONPATH"] = os.pathsep.join(existing)
    env["JDL_TEST_DB_GUARD"] = "1"
    return env


def cmd_test(args: argparse.Namespace) -> int:
    python_dir, suites = _resolve_test_suites(args.filter)
    failed = _run_test_suites(python_dir, suites)

    # `jdl test system` also probes every connection: if a suite failed, that
    # may just be an unwired .env (missing key, stale value) rather than a
    # real regression — auto-wire from every .env file on the machine and
    # give the failed suites one more chance before reporting red.
    if failed and getattr(args, "scope", None) == "system":
        print(f"\n{'=' * 60}\n  {len(failed)} suite(s) failed — checking for broken/missing .env "
              f"wiring …\n{'=' * 60}")
        from jdl_flash.env_autowire import autowire

        report = autowire()
        if report["filled"]:
            print(f"\n  ▶ re-running the {len(failed)} suite(s) that failed, now that "
                  f"{len(report['filled'])} more value(s) are wired …")
            failed = _run_test_suites(python_dir, failed)
        elif report["unresolved"]:
            print(f"\n  no new values found anywhere on this machine for: {', '.join(report['unresolved'])}")

    print(f"\n{'=' * 60}")
    if failed:
        names = [str(s.relative_to(python_dir)) for s in failed]
        print(f"  FAILED: {len(failed)}/{len(suites)} suite(s) — {', '.join(names)}")
        return 1
    print(f"  All {len(suites)} suites passed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jdl", description="JDL flash-loan arbitrage engine — one CLI for every command."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("run", help="launch the interactive engine (same as `flashloan`)").set_defaults(func=cmd_run)
    sub.add_parser("pro", help="launch the advanced 8-module integrator (same as `flashpro`)").set_defaults(
        func=cmd_pro
    )
    sub.add_parser(
        "swarm", help="run the always-on parallel scanner in the foreground (unattended, no menu)"
    ).set_defaults(func=cmd_swarm)

    p_start = sub.add_parser("start", help="plain-English: 'jdl start flashloan' launches the terminal dashboard")
    p_start.add_argument("target", nargs="?", default="flashloan", choices=["flashloan"])
    p_start.set_defaults(func=cmd_start)

    p_super = sub.add_parser("supervisor", help="run a target under the auto-restart supervisor")
    p_super.add_argument(
        "target", nargs="?", default=None, choices=["engine", "swarm"],
        help="what to supervise (default: engine, or $SUPERVISOR_TARGET)",
    )
    p_super.set_defaults(func=cmd_supervisor)

    p_deploy = sub.add_parser("deploy", help="deploy a contract")
    p_deploy.add_argument("target", choices=["receiver", "gelato", "mock-router"], help="which deploy script to run")
    p_deploy.add_argument("--withdraw", action="store_true",
                          help="mock-router only: return every seeded pool's test tokens to the wallet")
    p_deploy.set_defaults(func=cmd_deploy)

    p_wallet = sub.add_parser("wallet", help="create the owner key on this device, or show its address")
    p_wallet.add_argument("action", choices=["new", "address"],
                          help="new: generate a key into ~/jdl/.env (prints only the address); "
                               "address: show the address of the key already there")
    p_wallet.add_argument("--replace", action="store_true",
                          help="new only: back up ~/jdl/.env and replace an existing key")
    p_wallet.set_defaults(func=cmd_wallet)

    sub.add_parser(
        "golive",
        help="run every go-live step in order: self-test, wallet, RPC, Sepolia rehearsal, mainnet "
             "deploy, dry run, live (`jdl golive --help`)",
    ).set_defaults(func=cmd_golive)

    sub.add_parser(
        "testnet-flash",
        help="Arbitrum Sepolia: broadcast one real flash loan through your receiver and verify it",
    ).set_defaults(func=cmd_testnet_flash)

    p_collect = sub.add_parser(
        "collect",
        help="plain-English: 'jdl collect sepolia' puts test ETH, USDC and WETH in your wallet, "
             "then can run the Sepolia system test (`jdl collect sepolia --help`)",
    )
    p_collect.add_argument("target", choices=["sepolia"])
    p_collect.add_argument("options", nargs=argparse.REMAINDER,
                           help="--borrow, --wait MINUTES, --no-bridge, --test")
    p_collect.set_defaults(func=cmd_collect)

    sub.add_parser("status", help="one-shot snapshot: daemon liveness, execution count, revenue").set_defaults(
        func=cmd_status
    )

    sub.add_parser(
        "install-swarm-boot", help="install the always-on scanner's boot hook (Termux:Boot, or nohup/systemd steps elsewhere)"
    ).set_defaults(func=cmd_install)

    sub.add_parser(
        "install",
        help="plain-English: detect the platform, install every dependency "
             "(python/node/hardhat/foundry/rust), auto-wire .env",
    ).set_defaults(func=cmd_setup)

    p_update = sub.add_parser("update", help="git pull + reinstall — brings every jdl/flashloan/flashpro command up to date")
    p_update.add_argument("--force", action="store_true", help="pull even if the working tree has local changes")
    p_update.set_defaults(func=cmd_update)

    p_test = sub.add_parser("test", help="run the full test suite (same suites CI runs)")
    p_test.add_argument(
        "scope", nargs="?", default=None, choices=["system"],
        help="'system' also auto-wires .env and retries any suite that failed because of it",
    )
    p_test.add_argument("--filter", default=None, help="only run suites whose filename contains this substring")
    p_test.set_defaults(func=cmd_test)

    p_show = sub.add_parser("show", help="plain-English: 'jdl show flashloans' streams live activity")
    p_show.add_argument("target", nargs="?", default="flashloans", choices=["flashloans"])
    p_show.add_argument("--interval", type=float, default=5.0, help="seconds between refreshes (default: 5)")
    p_show.add_argument("--once", action="store_true", help="print a single snapshot and exit")
    p_show.set_defaults(func=cmd_show)

    from jdl_flash import dryrun as _dryrun

    p_dryrun = sub.add_parser(
        "dryrun",
        help="paper-trade live Arbitrum One mainnet values with execution forced off — "
             "simulated outcome, no contract/receiver required, never broadcast "
             "(`jdl dryrun --help`)",
    )
    _dryrun.add_arguments(p_dryrun)
    p_dryrun.set_defaults(func=cmd_dryrun)

    from jdl_flash import training_page as _training_page

    p_training = sub.add_parser(
        "training",
        help="read-only page + /data.json of the learning loop's training data "
             "(`jdl training --help`)",
    )
    _training_page.add_arguments(p_training)
    p_training.set_defaults(func=cmd_training)

    # ── one-shot engine operations ──────────────────────────────────────
    # The non-interactive form of each engine menu action. All share cmd_ops;
    # ops_handler names the implementation in ops.py. Inspection commands are
    # read-only: they never write the learning, opportunity or risk ledger.
    p_scan = sub.add_parser("scan", help="one live best round trip at a loan size (read-only)")
    p_scan.add_argument("--loan", type=float, default=None,
                        help="loan size in USD (default: the engine's REAL_LOAN_USD)")
    p_scan.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_scan.set_defaults(func=cmd_ops, ops_handler="run_scan")

    p_quote = sub.add_parser("quote", help="both directions of every scanned pool (read-only)")
    p_quote.add_argument("--loan", type=float, default=None, help="loan size in USD")
    p_quote.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_quote.set_defaults(func=cmd_ops, ops_handler="run_quote")

    p_edges = sub.add_parser("edges", help="every pool pair's round-trip profit, ranked (read-only)")
    p_edges.add_argument("--loan", type=float, default=None, help="loan size in USD")
    p_edges.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_edges.set_defaults(func=cmd_ops, ops_handler="run_edges")

    p_size = sub.add_parser("size", help="most profitable loan size in a range (read-only)")
    p_size.add_argument("--lo", type=float, default=None, help="lowest loan size in USD (default: 100)")
    p_size.add_argument("--hi", type=float, default=None, help="highest loan size in USD (default: MAX_LOAN_USD)")
    p_size.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_size.set_defaults(func=cmd_ops, ops_handler="run_size")

    p_tri = sub.add_parser("triangular", help="3-hop A→B→C→A route enumeration (read-only)")
    p_tri.add_argument("--start", default="USDC", help="start/borrowed token symbol (default: USDC)")
    p_tri.add_argument("--amount", type=float, default=None, help="loan size in USD")
    p_tri.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_tri.set_defaults(func=cmd_ops, ops_handler="run_triangular")

    p_fx = sub.add_parser("fx", help="currency-loop graph, closest loops and pair signals (read-only)")
    p_fx.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_fx.set_defaults(func=cmd_ops, ops_handler="run_fx")

    p_analytics = sub.add_parser("analytics", help="pattern score, Hurst and volatility regime on a live series")
    p_analytics.add_argument("--samples", type=int, default=40, help="WETH→USDC reads to sample (default: 40)")
    p_analytics.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_analytics.set_defaults(func=cmd_ops, ops_handler="run_analytics")

    p_calldata = sub.add_parser("calldata", help="encode the best route into receiver calldata (read-only)")
    p_calldata.add_argument("--loan", type=float, default=None, help="loan size in USD")
    p_calldata.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_calldata.set_defaults(func=cmd_ops, ops_handler="run_calldata")

    p_protocols = sub.add_parser("protocols", help="ranked lending sources with live liquidity (read-only)")
    p_protocols.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_protocols.set_defaults(func=cmd_ops, ops_handler="run_protocols")

    p_revenue = sub.add_parser("revenue", help="confirmed revenue and recent rows (read-only)")
    p_revenue.add_argument("--limit", type=int, default=15, help="history rows to show (default: 15)")
    p_revenue.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_revenue.set_defaults(func=cmd_ops, ops_handler="run_revenue")

    p_config = sub.add_parser("config", help="effective configuration with every secret redacted")
    p_config.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_config.set_defaults(func=cmd_ops, ops_handler="run_config")

    p_risk = sub.add_parser("risk", help="risk gate status, or reset the breaker")
    p_risk.add_argument("action", nargs="?", default="status", choices=["status", "reset"],
                        help="status (default) or reset (clears the breaker, not the halt file)")
    p_risk.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_risk.set_defaults(func=cmd_ops, ops_handler="run_risk")

    p_lanes = sub.add_parser("lanes", help="configured execution lanes and their contract ownership")
    p_lanes.add_argument("--verify", action="store_true",
                         help="read owner() on-chain for each lane (never prints a key)")
    p_lanes.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_lanes.set_defaults(func=cmd_ops, ops_handler="run_lanes")

    p_reconcile = sub.add_parser("reconcile", help="check the receiver for stuck funds")
    p_reconcile.add_argument("--contract", default=None,
                             help="receiver to check (default: FLASH_CONTRACT_ADDRESS)")
    p_reconcile.add_argument("--warn-usd", type=float, default=1.0,
                             help="token balance above which funds count as stuck (default: 1.0)")
    p_reconcile.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_reconcile.set_defaults(func=cmd_ops, ops_handler="run_reconcile")

    p_env = sub.add_parser("env", help=".env key states, or wire it from every .env on this machine")
    p_env.add_argument("action", nargs="?", default="status", choices=["status", "wire"],
                       help="status (default): which keys are set/placeholder/missing, no values; "
                            "wire: fill them from other .env files")
    p_env.set_defaults(func=cmd_ops, ops_handler="run_env")

    sub.add_parser(
        "daemon", help="run the engine loop headless (no menu; same loop as `jdl supervisor` uses)"
    ).set_defaults(func=cmd_ops, ops_handler="run_daemon")

    p_edge_reality = sub.add_parser(
        "edge-reality",
        help="read-only edge-reality report from daemon logs + ledger "
             "(--json, --db, --log, --env, --gas-usd)",
    )
    p_edge_reality.add_argument("--log", action="append", default=None,
                                help="daemon log path(s); repeatable")
    p_edge_reality.add_argument("--db", default=None, help="ledger database path")
    p_edge_reality.add_argument("--env", default=None, help=".env path used for the cost assumptions")
    p_edge_reality.add_argument("--gas-usd", type=float, default=None, help="override the gas cost estimate")
    p_edge_reality.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_edge_reality.set_defaults(func=cmd_ops, ops_handler="run_edge_reality")

    # Go-live readiness preflight: every blocking precondition for trading.
    from jdl_flash.readiness import main as _readiness_main

    p_ready = sub.add_parser(
        "ready",
        help="verify every precondition for live trading and report exactly what is missing",
    )
    p_ready.add_argument("--json", action="store_true", help="emit JSON instead of text")
    p_ready.set_defaults(func=lambda args: _readiness_main(["--json"] if args.json else []))

    # Connectivity verification subcommand
    from jdl_flash.connectivity import ALL_CHAINS as _ALL_CHAINS
    from jdl_flash.connectivity import Platform as _Platform
    from jdl_flash.connectivity import main as _connectivity_main

    p_conn = sub.add_parser(
        "connectivity",
        help="verify every runtime can reach mainnet and is on the right chain",
    )
    p_conn.add_argument(
        "--chain",
        action="append",
        choices=[c.key for c in _ALL_CHAINS],
        help="restrict to these chains (repeatable)",
    )
    p_conn.add_argument(
        "--platform",
        action="append",
        choices=[p.value for p in _Platform],
        help="restrict to these platforms (repeatable)",
    )
    p_conn.add_argument("--timeout", type=float, default=15.0)
    p_conn.add_argument("--json", action="store_true", help="emit JSON")

    def _cmd_connectivity(args):
        argv = []
        for c in getattr(args, "chain", []) or []:
            argv.extend(["--chain", c])
        for p in getattr(args, "platform", []) or []:
            argv.extend(["--platform", p])
        if getattr(args, "timeout", None) is not None:
            argv.extend(["--timeout", str(args.timeout)])
        if getattr(args, "json", False):
            argv.append("--json")
        return _connectivity_main(argv)
    p_conn.set_defaults(func=_cmd_connectivity)

    p_integrate = sub.add_parser(
        "integrate", help="verify the wiring between every system function (.env, RPC, contract, daemon)"
    )
    p_integrate.add_argument("--watch", action="store_true", help="keep re-checking on a loop (for a second shell/screen)")
    p_integrate.add_argument("--interval", type=float, default=10.0, help="seconds between checks in --watch mode")
    p_integrate.set_defaults(func=cmd_integrate)

    return parser


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["golive"]:
        # golive owns its options (--from, --dry-run-hours, …); hand them over whole.
        return cmd_golive(argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
