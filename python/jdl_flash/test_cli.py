"""
Tests for cli.py — the `jdl` dispatcher. Covers argument parsing/routing only
(each subcommand's own function is tested elsewhere, e.g. resolve_target() in
test_flash_supervisor.py, swarm_daemon.run_forever() in test_swarm_daemon.py);
here we just confirm `jdl <subcommand> ...` reaches the right handler with the
right args, without touching the network or spawning real subprocesses.

Run: cd python && python3 jdl_flash/test_cli.py
"""
import contextlib
import io
import os
import subprocess
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import jdl_flash.cli as cli


class FakeCompletedProcess:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class FakeRunner:
    """Stands in for cli._run_subprocess. `outcomes` maps a keyword found in the
    command (e.g. "rev-parse", "status", "pull", "pip") to a FakeCompletedProcess;
    unmatched commands default to success. Records every call for assertions."""

    def __init__(self, outcomes=None):
        self.outcomes = outcomes or {}
        self.calls = []

    def __call__(self, cmd, **kwargs):
        self.calls.append(cmd)
        for keyword, result in self.outcomes.items():
            if any(keyword in str(part) for part in cmd):
                return result
        return FakeCompletedProcess(returncode=0)


def main():
    passed = failed = 0

    def check(cond, msg):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✓ {msg}")
        else:
            failed += 1
            print(f"  ✗ {msg}")

    parser = cli.build_parser()

    # ── routing: every subcommand resolves to its documented handler ──
    routing = {
        "run": cli.cmd_run,
        "pro": cli.cmd_pro,
        "swarm": cli.cmd_swarm,
        "status": cli.cmd_status,
        "test": cli.cmd_test,
        "install-swarm-boot": cli.cmd_install,
        "install": cli.cmd_setup,
        "update": cli.cmd_update,
        "integrate": cli.cmd_integrate,
        "testnet-flash": cli.cmd_testnet_flash,
        "golive": cli.cmd_golive,
        "dryrun": cli.cmd_dryrun,
        "training": cli.cmd_training,
    }
    for name, expected_func in routing.items():
        args = parser.parse_args([name])
        check(args.func is expected_func, f"'{name}' routes to {expected_func.__name__}")

    # ── one-shot engine operations share cmd_ops; ops_handler names the impl ──
    ops_routes = {
        "scan": "run_scan", "quote": "run_quote", "edges": "run_edges",
        "size": "run_size", "triangular": "run_triangular", "fx": "run_fx",
        "analytics": "run_analytics", "calldata": "run_calldata",
        "protocols": "run_protocols", "revenue": "run_revenue",
        "config": "run_config", "risk": "run_risk", "lanes": "run_lanes",
        "reconcile": "run_reconcile", "env": "run_env", "daemon": "run_daemon",
        "edge-reality": "run_edge_reality",
    }
    for name, handler in ops_routes.items():
        args = parser.parse_args([name])
        check(args.func is cli.cmd_ops and args.ops_handler == handler,
              f"'{name}' routes to ops.{handler}")

    args = parser.parse_args(["scan", "--loan", "2500", "--json"])
    check(args.loan == 2500.0 and args.json is True, "'scan --loan 2500 --json' threads both options")
    args = parser.parse_args(["risk"])
    check(args.action == "status" and args.json is False, "'risk' defaults to status, text")
    args = parser.parse_args(["env"])
    check(args.action == "status", "'env' defaults to the read-only status action")
    args = parser.parse_args(["lanes"])
    check(args.verify is False, "'lanes' does not read the chain unless --verify is passed")
    args = parser.parse_args(["reconcile"])
    check(args.contract is None and args.warn_usd == 1.0, "'reconcile' defaults: configured contract, $1 dust threshold")

    args = parser.parse_args(["supervisor", "swarm"])
    check(args.func is cli.cmd_supervisor and args.target == "swarm",
          "'supervisor swarm' routes to cmd_supervisor with target='swarm'")
    args = parser.parse_args(["supervisor"])
    check(args.target is None, "'supervisor' with no target leaves target=None (resolve_target's own default applies)")

    # ── plain-English multi-word phrasing ──
    args = parser.parse_args(["start", "flashloan"])
    check(args.func is cli.cmd_start and args.target == "flashloan", "'start flashloan' routes to cmd_start")
    args = parser.parse_args(["start"])
    check(args.target == "flashloan", "'start' with no target defaults to 'flashloan'")

    args = parser.parse_args(["test", "system"])
    check(args.func is cli.cmd_test and args.scope == "system", "'test system' routes to cmd_test with scope='system'")
    args = parser.parse_args(["test"])
    check(args.scope is None, "'test' with no scope leaves scope=None (plain suite run)")

    args = parser.parse_args(["show", "flashloans"])
    check(args.func is cli.cmd_show and args.target == "flashloans", "'show flashloans' routes to cmd_show")
    args = parser.parse_args(["show"])
    check(args.target == "flashloans", "'show' with no target defaults to 'flashloans'")
    check(args.interval == 5.0 and args.once is False, "'show' defaults: interval=5.0, once=False")

    args = parser.parse_args(["dryrun"])
    check(args.func is cli.cmd_dryrun and args.cycles == 1
          and args.interval is None and args.json_mode is False
          and args.train_report is False,
          "'dryrun' defaults: cycles=1, interval=None (daemon cadence), json off, no train report")
    args = parser.parse_args(["dryrun", "--cycles", "0", "--interval", "2.5", "--json", "--train-report"])
    check(args.cycles == 0 and args.interval == 2.5 and args.json_mode is True
          and args.train_report is True,
          "'dryrun --cycles 0 --interval 2.5 --json --train-report' threads all options")

    args = parser.parse_args(["training"])
    check(args.func is cli.cmd_training and args.host == "127.0.0.1"
          and args.port == 8788 and args.refresh == 5.0 and args.limit == 100
          and args.db is None and args.out is None and args.json_out is False,
          "'training' defaults: 127.0.0.1:8788, refresh 5, limit 100, no out/json")
    args = parser.parse_args([
        "training", "--host", "0.0.0.0", "--port", "0", "--refresh", "2",
        "--limit", "10", "--db", "/tmp/x.db", "--out", "page.html",
    ])
    check(args.host == "0.0.0.0" and args.port == 0 and args.refresh == 2.0
          and args.limit == 10 and args.db == "/tmp/x.db"
          and args.out == "page.html" and args.json_out is False,
          "'training' threads host/port/refresh/limit/db/out")
    args = parser.parse_args(["training", "--json"])
    check(args.json_out is True and args.out is None,
          "'training --json' sets json_out")
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["training", "--out", "page.html", "--json"])
        check(False, "'training --out --json' is rejected by argparse")
    except SystemExit as exc:
        check(exc.code == 2, "'training --out --json' exits 2")

    args = parser.parse_args(["integrate", "--watch", "--interval", "3"])
    check(args.watch is True and args.interval == 3.0, "'integrate --watch --interval 3' threads both through")
    args = parser.parse_args(["integrate"])
    check(args.watch is False, "'integrate' defaults --watch to False")

    # ── cmd_start actually dispatches to cmd_run ──
    real_cmd_run = cli.cmd_run
    try:
        calls = []
        cli.cmd_run = lambda a: calls.append(a) or 0
        rc = cli.cmd_start(SimpleNamespace(target="flashloan"))
        check(rc == 0 and len(calls) == 1, "cmd_start('flashloan') calls cmd_run exactly once")
    finally:
        cli.cmd_run = real_cmd_run

    args = parser.parse_args(["deploy", "receiver"])
    check(args.func is cli.cmd_deploy and args.target == "receiver", "'deploy receiver' routes correctly")
    args = parser.parse_args(["deploy", "gelato"])
    check(args.target == "gelato", "'deploy gelato' routes correctly")
    args = parser.parse_args(["deploy", "mock-router"])
    check(args.target == "mock-router" and args.withdraw is False, "'deploy mock-router' routes correctly")
    args = parser.parse_args(["deploy", "mock-router", "--withdraw"])
    check(args.target == "mock-router" and args.withdraw is True, "'deploy mock-router --withdraw' sets withdraw")

    import jdl_flash.test_testnet_flashloan as ttf
    real_flash_main = ttf.main
    try:
        ttf.main = lambda: 2
        check(cli.cmd_testnet_flash(SimpleNamespace()) == 2,
              "cmd_testnet_flash runs the Sepolia flash-loan test and returns its exit code")
    finally:
        ttf.main = real_flash_main

    # ── dryrun / training handlers forward their arguments ──
    from jdl_flash import dryrun as dryrun_mod
    real_run_cli = dryrun_mod.run_cli
    dryrun_calls = []
    try:
        dryrun_mod.run_cli = lambda cycles, interval, json_mode, train_report=False, chains="all": (
            dryrun_calls.append((cycles, interval, json_mode, train_report, chains)) or 7
        )
        rc = cli.cmd_dryrun(SimpleNamespace(cycles=3, interval=1.5, json_mode=True,
                                           train_report=True, chains="42161"))
        check(rc == 7 and dryrun_calls == [(3, 1.5, True, True, "42161")],
              "cmd_dryrun forwards cycles/interval/json/train_report/chains to dryrun.run_cli: "
              + str((rc, dryrun_calls)))
    finally:
        dryrun_mod.run_cli = real_run_cli

    from jdl_flash import training_page as training_mod
    real_training_run = training_mod.run
    training_calls = []
    try:
        training_mod.run = lambda a: training_calls.append(a) or 5
        ns = SimpleNamespace(
            host="127.0.0.1", port=0, refresh=5.0, limit=10,
            db=None, out=None, json_out=True,
        )
        rc = cli.cmd_training(ns)
        check(rc == 5 and training_calls == [ns],
              "cmd_training forwards the parsed namespace to training_page.run: "
              + str((rc, training_calls)))
    finally:
        training_mod.run = real_training_run

    args = parser.parse_args(["collect", "sepolia", "--borrow", "--wait", "5"])
    check(args.func is cli.cmd_collect and args.target == "sepolia" and args.options == ["--borrow", "--wait", "5"],
          "'collect sepolia --borrow --wait 5' routes to cmd_collect with its options intact")
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            parser.parse_args(["collect", "mainnet"])
        check(False, "'collect' only knows sepolia")
    except SystemExit:
        check(True, "'collect' only knows sepolia")
    import jdl_flash.sepolia_collect as sc
    real_collect_main, seen = sc.main, []
    try:
        sc.main = lambda argv=None: seen.append(argv) or 3
        rc = cli.cmd_collect(SimpleNamespace(options=["--test"]))
        check(seen == [["--test"]] and rc == 3,
              "cmd_collect forwards its options to sepolia_collect.main and returns its exit code")
    finally:
        sc.main = real_collect_main

    import jdl_flash.deploy_mock_router as dmr
    real_mock_main, seen = dmr.main, []
    try:
        dmr.main = lambda argv=None: seen.append(argv) or 7
        rc = cli.cmd_deploy(SimpleNamespace(target="mock-router", withdraw=True))
        check(seen == [["--withdraw"]] and rc == 7,
              "cmd_deploy forwards --withdraw to deploy_mock_router.main and returns its exit code")
        seen.clear()
        cli.cmd_deploy(SimpleNamespace(target="mock-router", withdraw=False))
        check(seen == [[]], "without --withdraw it passes an empty argv (never jdl's own sys.argv)")
    finally:
        dmr.main = real_mock_main
    check(cli.cmd_deploy(SimpleNamespace(target="receiver", withdraw=True)) == 2,
          "--withdraw on any other target is refused")

    try:
        parser.parse_args(["deploy", "not-a-real-target"])
        check(False, "'deploy' rejects an unknown target")
    except SystemExit:
        check(True, "'deploy' rejects an unknown target")

    try:
        parser.parse_args([])
        check(False, "no subcommand at all is rejected (required=True)")
    except SystemExit:
        check(True, "no subcommand at all is rejected (required=True)")

    args = parser.parse_args(["test", "--filter", "swarm"])
    check(args.filter == "swarm", "'test --filter' is threaded through")
    args = parser.parse_args(["test"])
    check(args.filter is None, "'test' with no --filter defaults to None (run everything)")

    args = parser.parse_args(["update"])
    check(args.force is False, "'update' defaults --force to False")
    args = parser.parse_args(["update", "--force"])
    check(args.force is True, "'update --force' sets force=True")

    # ── cmd_update behavior, fully offline (fake git/pip subprocess calls and
    #    a fake post-update step: the real one rewrites ~/jdl/.env and opens
    #    the live ledger, which a test must never do) ──
    real_runner = cli._run_subprocess
    real_post = cli._post_update_steps
    try:
        cli._post_update_steps = lambda: 0
        cli._run_subprocess = FakeRunner({"rev-parse": FakeCompletedProcess(returncode=1)})
        rc = cli.cmd_update(SimpleNamespace(force=False))
        check(rc == 1, "not a git checkout -> cmd_update returns 1")

        fake = FakeRunner({"status": FakeCompletedProcess(returncode=0, stdout=" M some_file.py\n")})
        cli._run_subprocess = fake
        rc = cli.cmd_update(SimpleNamespace(force=False))
        check(rc == 1, "dirty working tree without --force -> refuses to update")
        check(not any("pull" in str(c) for call in fake.calls for c in call), "dirty tree -> git pull never attempted")

        fake = FakeRunner({"status": FakeCompletedProcess(returncode=0, stdout=" M some_file.py\n")})
        cli._run_subprocess = fake
        rc = cli.cmd_update(SimpleNamespace(force=True))
        check(rc == 0, "dirty working tree WITH --force -> proceeds")
        check(any("pull" in str(c) for call in fake.calls for c in call), "--force -> git pull is attempted")

        fake = FakeRunner({"pull": FakeCompletedProcess(returncode=1)})
        cli._run_subprocess = fake
        rc = cli.cmd_update(SimpleNamespace(force=False))
        check(rc == 1, "git pull failure -> cmd_update returns 1, stops there")
        check(not any("pip" in str(c) for call in fake.calls for c in call), "pull failed -> pip install never attempted")

        post_calls = []
        cli._post_update_steps = lambda: (post_calls.append(1), 0)[1]
        fake = FakeRunner({"pip": FakeCompletedProcess(returncode=1)})
        cli._run_subprocess = fake
        rc = cli.cmd_update(SimpleNamespace(force=False))
        check(rc == 1, "pip install failure -> cmd_update returns 1")
        check(post_calls == [], "pip failed -> post-update steps never run")

        fake = FakeRunner()
        cli._run_subprocess = fake
        rc = cli.cmd_update(SimpleNamespace(force=False))
        check(rc == 0, "clean tree, everything succeeds -> cmd_update returns 0")
        check(any("git" in str(c) for call in fake.calls for c in call), "git was invoked")
        check(any("pip" in str(c) for call in fake.calls for c in call), "pip was invoked")
        check(post_calls == [1], "successful update runs the post-update steps exactly once")

        cli._post_update_steps = lambda: 1
        rc = cli.cmd_update(SimpleNamespace(force=False))
        check(rc == 1, "a failing post-update step makes cmd_update return 1")
    finally:
        cli._run_subprocess = real_runner
        cli._post_update_steps = real_post

    # ── jdl status / jdl show: an unreadable ledger is never shown as $0.00 ──
    class Unreadable(RuntimeError):
        pass

    def _raise():
        raise Unreadable("/data/flash.db: file is not a database")

    readable = SimpleNamespace(LedgerUnavailable=Unreadable,
                               exec_count=lambda: 12, total_profit=lambda: 1234.5)
    check(cli._ledger_summary(readable) == ("12", "$1,234.50"),
          "_ledger_summary formats a readable ledger")
    broken = SimpleNamespace(LedgerUnavailable=Unreadable, exec_count=_raise, total_profit=_raise)
    execs, revenue = cli._ledger_summary(broken)
    check(revenue.startswith("unavailable") and "file is not a database" in revenue and "$" not in revenue,
          "_ledger_summary reports an unreadable ledger as unavailable with the reason, not $0.00")
    check(execs == revenue, "execution count is reported unavailable alongside revenue")

    # ── _PACKAGED_TESTS stays in sync with what actually exists on disk ──
    python_dir = cli._python_dir()
    for name in cli._PACKAGED_TESTS:
        check((python_dir / "jdl_flash" / name).is_file(), f"listed suite exists on disk: jdl_flash/{name}")
    check((python_dir / "test_flash_supervisor.py").is_file(), "test_flash_supervisor.py exists at python/ root")
    check((python_dir / "jdl_native" / "test_jdl_native.py").is_file(), "jdl_native/test_jdl_native.py exists")

    # ── entry point actually installed and dispatches (real subprocess, --help only) ──
    result = subprocess.run(["jdl", "--help"], capture_output=True, text=True)
    check(result.returncode == 0, "installed `jdl` console-script runs")
    check("install-swarm-boot" in result.stdout, "`jdl --help` lists every subcommand")
    for name in ("install", "start", "show", "integrate", "dryrun", "training",
                 "scan", "quote", "edges", "size", "triangular", "fx", "analytics",
                 "calldata", "protocols", "revenue", "config", "risk", "lanes",
                 "reconcile", "env", "daemon", "edge-reality", "pro"):
        check(name in result.stdout, f"`jdl --help` lists the '{name}' subcommand")
    for sub, needles in (
        ("dryrun", ("--cycles", "--interval", "--json", "--train-report")),
        ("training", ("--host", "--port", "--refresh", "--limit", "--db", "--out", "--json")),
        ("risk", ("status", "reset", "--json")),
        ("lanes", ("--verify", "--json")),
        ("reconcile", ("--contract", "--warn-usd", "--json")),
    ):
        sub_help = subprocess.run(["jdl", sub, "--help"], capture_output=True, text=True)
        check(sub_help.returncode == 0
              and all(n in sub_help.stdout for n in needles),
              f"`jdl {sub} --help` exits 0 and documents {needles}: "
              + (sub_help.stdout[:160] or sub_help.stderr[:160]))

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
