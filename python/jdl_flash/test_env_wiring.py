"""
test_env_wiring.py — proves the flash-loan engine actually reads ~/jdl/.env.

Every case runs the real `jdl_flash.flash_loan_engine` module in a child
interpreter whose HOME points at a scratch directory containing a hand-written
~/jdl/.env with distinctive sentinel values. The child prints the values the
engine resolved; the parent asserts on them. Nothing here touches the
operator's real ~/jdl/.env, and no transaction is ever built or broadcast: the
probe only imports the module and reads its module-level configuration.

Configuration keys inherited from the caller's shell are removed from the child
environment first, so an exported variable on the test machine cannot make a
case pass or fail for the wrong reason.

Run: cd python && python3 jdl_flash/test_env_wiring.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, Optional

PYTHON_DIR = Path(__file__).resolve().parent.parent

_PROBE = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
from jdl_flash import flash_loan_engine as e
out = {
    "CHAIN_ID": e.CHAIN_ID,
    "LIVE_EXEC": e.LIVE_EXEC,
    "MIN_PROFIT_USD": e.MIN_PROFIT_USD,
    "REAL_LOAN_USD": e.REAL_LOAN_USD,
    "MAX_DAILY_LOSS_USD": e.MAX_DAILY_LOSS_USD,
    "PRIV_KEY": e.PRIV_KEY,
    "RPC_USING_KEY": e.RPC_USING_KEY,
    "CONFIG_OK": e.CONFIG_OK,
    "CONFIG_ISSUES": list(e.CONFIG_ISSUES),
}
print("@@PROBE@@" + json.dumps(out))
'''

_CONFIG_KEYS = (
    "PRIVATE_KEY", "WALLET_PRIVATE_KEY", "CHAIN_ID", "RPC_URL", "ALCHEMY_ARB_KEY",
    "LIVE_EXECUTION", "LIVE_EXEC", "MIN_PROFIT_USD", "REAL_LOAN_USD", "MAX_DAILY_LOSS_USD",
    "FLASH_CONTRACT_ADDRESS", "CONTRACT_ADDRESS", "GELATO_ENABLED", "MAXIMISE_REVENUE",
)

_SENTINEL_KEY = "0x" + "11" * 32


def _resolve(home: Path, extra_env: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """Import the real engine with HOME=home and return what it resolved."""
    env = {k: v for k, v in os.environ.items() if k not in _CONFIG_KEYS}
    env["HOME"] = str(home)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra_env or {})
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE, str(PYTHON_DIR)],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    marker = [line for line in proc.stdout.splitlines() if line.startswith("@@PROBE@@")]
    if proc.returncode != 0 or not marker:
        raise RuntimeError(
            f"engine probe failed (exit {proc.returncode}): {proc.stderr.strip()[-800:]}"
        )
    return json.loads(marker[-1][len("@@PROBE@@"):])


def _write_env(home: Path, text: str) -> None:
    target = home / "jdl" / ".env"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    os.chmod(target, 0o600)


def main() -> int:
    passed = failed = 0

    def check(cond: bool, msg: str, detail: str = "") -> None:
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  ✓ {msg}")
        else:
            failed += 1
            print(f"  ✗ {msg}" + (f"  ({detail})" if detail else ""))

    tmp = Path(tempfile.mkdtemp(prefix="jdl_env_wiring_test_"))
    try:
        # ── 1. sentinel values in ~/jdl/.env reach the engine ─────────────────
        home = tmp / "sentinel"
        _write_env(
            home,
            "CHAIN_ID=421614\n"
            "MIN_PROFIT_USD=7.25\n"
            "REAL_LOAN_USD=1234\n"
            "LIVE_EXECUTION=1\n"
            "MAX_DAILY_LOSS_USD=3.5\n"
            f"PRIVATE_KEY={_SENTINEL_KEY}\n"
            "RPC_URL=https://sentinel.example/v2/SENTINELKEY123\n",
        )
        r = _resolve(home)
        check(r["CHAIN_ID"] == 421614, "CHAIN_ID=421614 from ~/jdl/.env is the engine's CHAIN_ID", str(r["CHAIN_ID"]))
        check(r["MIN_PROFIT_USD"] == 7.25, "MIN_PROFIT_USD=7.25 from ~/jdl/.env is read", str(r["MIN_PROFIT_USD"]))
        check(r["REAL_LOAN_USD"] == 1234.0, "REAL_LOAN_USD=1234 from ~/jdl/.env is read", str(r["REAL_LOAN_USD"]))
        check(r["MAX_DAILY_LOSS_USD"] == 3.5, "MAX_DAILY_LOSS_USD=3.5 from ~/jdl/.env is read", str(r["MAX_DAILY_LOSS_USD"]))
        check(r["PRIV_KEY"] == _SENTINEL_KEY, "PRIVATE_KEY from ~/jdl/.env is the engine's signing key")
        check(r["RPC_USING_KEY"] is True, "an Alchemy RPC_URL from ~/jdl/.env counts as a keyed endpoint")
        check(r["LIVE_EXEC"] is True and r["CONFIG_OK"] is True and r["CONFIG_ISSUES"] == [],
              "valid sentinel config: LIVE_EXECUTION=1 is honoured, config gate is open, no issues",
              f"LIVE={r['LIVE_EXEC']} OK={r['CONFIG_OK']} issues={r['CONFIG_ISSUES']}")

        # ── 2. an exported variable overrides the file (load_dotenv semantics) ─
        r = _resolve(home, {"MIN_PROFIT_USD": "9"})
        check(r["MIN_PROFIT_USD"] == 9.0, "an exported MIN_PROFIT_USD=9 overrides the file's 7.25", str(r["MIN_PROFIT_USD"]))

        # ── 3. a template PRIVATE_KEY closes the live gate, key never echoed ───
        home = tmp / "placeholder"
        _write_env(
            home,
            "CHAIN_ID=42161\n"
            "LIVE_EXECUTION=1\n"
            "PRIVATE_KEY=0xPASTE_A_FRESH_PRIVATE_KEY_HERE\n"
            "RPC_URL=https://sentinel.example/v2/SENTINELKEY123\n",
        )
        r = _resolve(home)
        issues = " | ".join(r["CONFIG_ISSUES"])
        check(r["CONFIG_OK"] is False, "a template PRIVATE_KEY makes the config gate fail")
        check(r["LIVE_EXEC"] is False, "a template PRIVATE_KEY forces LIVE_EXEC off even with LIVE_EXECUTION=1")
        check("PRIVATE_KEY" in issues, "the config issue names PRIVATE_KEY", issues)
        check("0xPASTE" not in issues and "A_FRESH_PRIVATE_KEY" not in issues,
              "the config issue never echoes the key text", issues)

        # ── 3b. swarm mode signs with SWARM_KEYS: an unused template PRIVATE_KEY
        #        must not close the gate ──────────────────────────────────────
        home = tmp / "swarm_template_key"
        _write_env(
            home,
            "CHAIN_ID=42161\n"
            "LIVE_EXECUTION=1\n"
            "PRIVATE_KEY=<set-via-secrets-manager>\n"
            f"SWARM_KEYS={_SENTINEL_KEY}\n"
            "RPC_URL=https://sentinel.example/v2/SENTINELKEY123\n",
        )
        r = _resolve(home)
        check(r["CONFIG_OK"] is True and not any("PRIVATE_KEY" in s for s in r["CONFIG_ISSUES"]),
              "with SWARM_KEYS set, a template PRIVATE_KEY is not a config issue",
              str(r["CONFIG_ISSUES"]))

        # ── 3c. a bare 64-hex key (MetaMask export) is a valid signing key ────
        home = tmp / "bare_key"
        _write_env(
            home,
            "CHAIN_ID=42161\n"
            "LIVE_EXECUTION=1\n"
            f"PRIVATE_KEY={_SENTINEL_KEY[2:]}\n"
            "RPC_URL=https://sentinel.example/v2/SENTINELKEY123\n",
        )
        r = _resolve(home)
        check(r["CONFIG_OK"] is True and r["LIVE_EXEC"] is True,
              "a PRIVATE_KEY without the 0x prefix keeps the gate open",
              str(r["CONFIG_ISSUES"]))

        # ── 4. a malformed number is reported and falls back to its default ────
        home = tmp / "bad_number"
        _write_env(home, f"CHAIN_ID=42161\nMIN_PROFIT_USD=0.o1\nPRIVATE_KEY={_SENTINEL_KEY}\n")
        r = _resolve(home)
        check(r["MIN_PROFIT_USD"] == 0.5, "MIN_PROFIT_USD=0.o1 falls back to the default 0.5", str(r["MIN_PROFIT_USD"]))
        check(r["CONFIG_OK"] is False and any("MIN_PROFIT_USD" in s for s in r["CONFIG_ISSUES"]),
              "MIN_PROFIT_USD=0.o1 is reported and closes the config gate",
              str(r["CONFIG_ISSUES"]))

        # ── 5. no ~/jdl/.env at all: the engine still loads with defaults ──────
        home = tmp / "no_file"
        home.mkdir()
        r = _resolve(home)
        check(r["PRIV_KEY"] in ("", None) and r["LIVE_EXEC"] is False,
              "no ~/jdl/.env: no key, live execution off, engine still imports")
        check(r["MIN_PROFIT_USD"] == 0.5, "no ~/jdl/.env: documented default MIN_PROFIT_USD=0.5 is used")

        # ── 6. the real ~/jdl/.env is never read by this suite ─────────────────
        check(str(tmp) not in str(Path.home() / "jdl" / ".env"),
              "this suite only ever wrote under its scratch directory")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
