"""
Tests for golive.py — the go-live orchestrator's own decisions, offline.

The chain-facing steps (sepolia, mainnet, dryrun, live) are exercised end to end
against forks of Arbitrum Sepolia and Arbitrum One; these tests pin the parts a
mistake would make expensive: exposed keys are recognised, nothing is replaced
without consent, ~/jdl/.env beats a stale exported variable, steps resume in
order with the right exit codes, and the dry-run proof only counts this run.

No exposed key appears here: the detection is exercised with stand-ins.
Run: cd python && python3 jdl_flash/test_golive.py
"""
import contextlib
import hashlib
import io
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import env_autowire, golive, wallet  # noqa: E402


def main():
    passed = failed = 0

    def check(cond, msg, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✓ {msg}")
        else:
            failed += 1
            print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))

    def quiet(fn, *a, **k):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(*a, **k)

    def opts(**kw):
        base = dict(ask=lambda prompt: "", secret=lambda prompt: "", skip_selftest=True,
                    dry_run_hours=72.0, dry_run_hours_given=False, start_at=None, stop_after=None)
        base.update(kw)
        return types.SimpleNamespace(**base)

    tmp = Path(tempfile.mkdtemp(prefix="jdl_golive_test_"))
    saved = (env_autowire.CANONICAL_ENV, golive.BURNED_ADDRESSES, golive.BURNED_SECRET_SHA256,
             os.environ.get("FLASH_DB_PATH"), golive.connect)
    try:
        env_file = tmp / "jdl" / ".env"
        env_autowire.CANONICAL_ENV = env_file
        os.environ["FLASH_DB_PATH"] = str(tmp / "data" / "flash.db")

        # ── the fingerprints themselves ────────────────────────────────────────
        check(len(golive.BURNED_ADDRESSES) == 2 and all(a.startswith("0x") and len(a) == 42
                                                         for a in golive.BURNED_ADDRESSES),
              "both exposed wallet addresses are listed")
        check(len(saved[2]) == 2 and all(len(h) == 64 for h in saved[2]),
              "exposed RPC keys are stored only as SHA-256 fingerprints")

        # ── exposed RPC keys are found raw and inside URLs ─────────────────────
        stand_in = "StandInRpcKey1234567"
        golive.BURNED_SECRET_SHA256 = frozenset({hashlib.sha256(stand_in.encode()).hexdigest()})
        env = {"ALCHEMY_ARB_KEY": stand_in,
               "RPC_URL": f"https://arb-mainnet.g.alchemy.com/v2/{stand_in}",
               "RPC_FALLBACKS": f"https://a.example/rpc,https://arb-mainnet.g.alchemy.com/v2/{stand_in}",
               "RPC_URL2": "https://arbitrum.publicnode.com",
               "GELATO_API_KEY": stand_in}
        check(golive._burned_secret_keys(env) == ["ALCHEMY_ARB_KEY", "RPC_FALLBACKS", "RPC_URL"],
              "found as a raw key, inside an RPC URL and inside a fallback list",
              str(golive._burned_secret_keys(env)))
        check(golive._burned_secret_keys({"RPC_URL": "https://arb-mainnet.g.alchemy.com/v2/fresh123"}) == [],
              "a fresh key is not flagged")

        # ── rpc step: an exposed key is removed and replaced, never echoed ─────
        env_file.parent.mkdir(parents=True)
        env_file.write_text(f"ALCHEMY_ARB_KEY={stand_in}\nCHAIN_ID=42161\n")
        golive.connect = lambda chain_id: types.SimpleNamespace(eth=types.SimpleNamespace(block_number=1))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            golive.step_rpc({}, opts(secret=lambda prompt: "freshKey987"))
        values = env_autowire.parse_env_file(env_file)
        check(values.get("ALCHEMY_ARB_KEY") == "freshKey987", "the exposed key is replaced by the new one")
        check(stand_in not in env_file.read_text(), "no trace of the exposed key is left in ~/jdl/.env")
        check("freshKey987" not in out.getvalue(), "the new key is never printed")
        env_file.write_text(f"ALCHEMY_ARB_KEY={stand_in}\n")
        try:
            quiet(golive.step_rpc, {}, opts(secret=lambda prompt: stand_in))
            refused = False
        except golive.StepFailed:
            refused = True
        check(refused, "re-entering the exposed key is refused")

        # ── wallet step ────────────────────────────────────────────────────────
        env_file.write_text("CHAIN_ID=42161\n")
        quiet(golive.step_wallet, {}, opts())
        created = wallet.configured_address(env_file)
        check(created is not None and created.lower() not in golive.BURNED_ADDRESSES,
              "with no key, a new wallet is created without asking")

        exposed_key = "0x" + format(0xC0FFEE, "064x")
        golive.BURNED_ADDRESSES = frozenset({wallet.address_of(exposed_key).lower()})
        original = f"PRIVATE_KEY={exposed_key}\nCUSTOM=keep\n"
        env_file.write_text(original)
        try:
            quiet(golive.step_wallet, {}, opts(ask=lambda prompt: "no"))
            declined = False
        except golive.StepFailed:
            declined = True
        check(declined and env_file.read_text() == original,
              "an exposed wallet is not replaced without typed consent, and nothing changes")
        quiet(golive.step_wallet, {}, opts(ask=lambda prompt: "replace"))
        new_address = wallet.configured_address(env_file)
        check(new_address and new_address.lower() not in golive.BURNED_ADDRESSES,
              "with consent the exposed wallet is replaced")
        check(any(env_file.parent.glob(".env.bak-*")), "the previous file is backed up first")
        check(env_autowire.parse_env_file(env_file).get("CUSTOM") == "keep", "other settings survive")

        env_file.write_text("PRIVATE_KEY=0x1234\n")
        try:
            quiet(golive.step_wallet, {}, opts(ask=lambda prompt: ""))
            guarded = False
        except golive.StepFailed:
            guarded = True
        check(guarded and env_file.read_text() == "PRIVATE_KEY=0x1234\n",
              "a malformed key is not discarded without consent")

        # ── self-test: the verdict on screen, the full output in a 0600 log ────
        def fake_subprocess(rc, tail):
            def run(cmd, **kw):
                if cmd[0] == "git":  # _code_commit: unknown code -> always re-test
                    return types.SimpleNamespace(returncode=1, stdout="")
                kw["stdout"].write("  ✓ check\n" * 1500 + "  All tests passed!\n" + tail)
                return types.SimpleNamespace(returncode=rc)
            return types.SimpleNamespace(run=run, DEVNULL=-3, STDOUT=-2, SubprocessError=Exception)

        real_subprocess = golive.subprocess
        try:
            golive.subprocess = fake_subprocess(0, "\n====\n  All 26 suites passed\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                golive.step_selftest({}, opts(skip_selftest=False))
            log = env_file.parent / "selftest.log"
            check("✓ All 26 suites passed" in out.getvalue() and out.getvalue().count("\n") <= 3,
                  "a passing self-test shows its verdict, not 1,500 lines", repr(out.getvalue()[-200:]))
            check(log.read_text().count("✓ check") == 1500 and (log.stat().st_mode & 0o777) == 0o600,
                  "the full output is kept in ~/jdl/selftest.log (0600)")
            golive.subprocess = fake_subprocess(1, "\n  FAILED: 1/26 suite(s) — jdl_flash/test_x.py\n")
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    golive.step_selftest({}, opts(skip_selftest=False))
                stopped = False
            except golive.StepFailed as ex:
                stopped = "selftest.log" in str(ex)
            check(stopped and "FAILED: 1/26 suite(s) — jdl_flash/test_x.py" in out.getvalue(),
                  "a failing self-test stops golive and names the failed suite and the log")
        finally:
            golive.subprocess = real_subprocess

        # ── ~/jdl/.env is authoritative for every jdl subprocess ───────────────
        env_file.write_text("CHAIN_ID=421614\nPRIVATE_KEY=0x" + "11" * 32 + "\n")
        os.environ["CHAIN_ID"] = "42161"
        os.environ["PRIVATE_KEY"] = "0x" + "22" * 32
        try:
            child = golive.child_env({"JDL_DEPLOY_RECORD": "/x"})
        finally:
            os.environ.pop("CHAIN_ID", None)
            os.environ.pop("PRIVATE_KEY", None)
        check("CHAIN_ID" not in child and "PRIVATE_KEY" not in child,
              "an exported CHAIN_ID / PRIVATE_KEY can't override what golive wrote")
        check(child.get("JDL_DEPLOY_RECORD") == "/x" and str(golive.python_dir()) in child["PYTHONPATH"],
              "the child gets the deploy-record path and the package on PYTHONPATH")
        check(child.get("JDL_GOLIVE") == "1", "the child knows golive drives the next steps")

        # ── network switching writes CHAIN_ID and that chain's own receiver ────
        mainnet_rx = "0x5FbDB2315678afecb367f032d93F642f64180aa3"
        state = {"receivers": {"42161": mainnet_rx}}
        golive._switch_network(golive.ARBITRUM_SEPOLIA, state)
        values = env_autowire.parse_env_file(env_file)
        check(values.get("CHAIN_ID") == "421614" and "FLASH_CONTRACT_ADDRESS" not in values,
              "switching to Sepolia never leaves the mainnet receiver configured")
        check(values.get("LIVE_EXECUTION") == "0", "and LIVE_EXECUTION is off on Sepolia")
        golive._switch_network(golive.ARBITRUM_ONE, state)
        values = env_autowire.parse_env_file(env_file)
        check(values.get("CHAIN_ID") == "42161" and values.get("FLASH_CONTRACT_ADDRESS") == mainnet_rx,
              "switching back restores the mainnet receiver")

        # ── steps run in order, resume, and map outcomes to exit codes ─────────
        calls = []

        def fake(name, outcome=None):
            def step(state, o):
                calls.append(name)
                if outcome:
                    raise outcome
            return step

        real_steps = dict(golive.STEP_FUNCS)
        try:
            for name in golive.STEPS:
                golive.STEP_FUNCS[name] = fake(name)
            golive.state_path().unlink(missing_ok=True)
            rc = quiet(golive.run, opts())
            check(rc == golive.EXIT_DONE and calls == list(golive.STEPS), "all steps run in order -> exit 0")
            done = golive.load_state().get("done", {})
            check(set(done) == set(golive.STEPS), "each completed step is recorded")

            calls.clear()
            golive.STEP_FUNCS["sepolia"] = fake("sepolia", golive.StepWaiting("funds"))
            rc = quiet(golive.run, opts())
            check(rc == golive.EXIT_WAITING and calls[-1] == "sepolia", "waiting on funds -> exit 3, stops there")
            calls.clear()
            golive.STEP_FUNCS["sepolia"] = fake("sepolia", golive.StepFailed("no"))
            rc = quiet(golive.run, opts())
            check(rc == golive.EXIT_FAILED and "mainnet" not in calls, "a failed step -> exit 1, nothing after it")
            calls.clear()
            golive.STEP_FUNCS["sepolia"] = fake("sepolia", ConnectionError("RPC dropped\nsecond line"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = golive.run(opts())
            check(rc == golive.EXIT_FAILED and "mainnet" not in calls
                  and "unexpected ConnectionError: RPC dropped" in out.getvalue()
                  and "Traceback" not in out.getvalue(),
                  "an unexpected error is reported as a failed step, not a traceback")
            calls.clear()
            golive.STEP_FUNCS["sepolia"] = fake("sepolia")
            rc = quiet(golive.run, opts(start_at="mainnet", stop_after="dryrun"))
            check(rc == golive.EXIT_DONE and calls == ["mainnet", "dryrun"], "--from and --stop-after are honoured")
        finally:
            golive.STEP_FUNCS.update(real_steps)

        # ── the dry-run proof only counts this run's cycles ────────────────────
        log = golive._daemon_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("[10:00:00] #0001 scanning — no edge detected\n" * 5)
        offset = golive._daemon_log_size()
        check(golive.engine_cycles_since(offset) == 0, "cycles from an earlier run are not counted")
        with open(log, "a") as fh:
            fh.write("INFO engine daemon: chain 42161\n[10:00:15] #0001 scanning — no edge detected\n"
                     "[10:00:30] EDGE FOUND profit=$1.200\n")
        check(golive.engine_cycles_since(offset) == 2, "this run's cycles (and edges) are counted")

        # ── status runs on any state; bad arguments are rejected ───────────────
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = golive.status()
        check(rc == 0 and "sepolia" in out.getvalue(), "status reports every step")
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                golive.main(["--dry-run-hours", "-1"])
            rejected = False
        except SystemExit:
            rejected = True
        check(rejected, "a negative dry-run duration is rejected")
    finally:
        env_autowire.CANONICAL_ENV, golive.BURNED_ADDRESSES, golive.BURNED_SECRET_SHA256 = saved[:3]
        golive.connect = saved[4]
        if saved[3] is None:
            os.environ.pop("FLASH_DB_PATH", None)
        else:
            os.environ["FLASH_DB_PATH"] = saved[3]
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
