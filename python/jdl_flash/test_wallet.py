"""
Tests for wallet.py and `jdl wallet` — on-device key creation that never shows
the key. Offline: no chain, no network. The end-to-end cases run the real CLI
in a subprocess with $HOME pointed at a scratch directory, so ~/jdl/.env there
is a throwaway file and the operator's real one is never touched.

Run: cd python && python3 jdl_flash/test_wallet.py
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash import env_autowire, wallet  # noqa: E402

KEY_RE = re.compile(r"0x[0-9a-f]{64}")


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

    def mode(path):
        return stat.S_IMODE(os.stat(path).st_mode)

    # ── key generation ───────────────────────────────────────────────────────
    keys = {wallet.generate_private_key() for _ in range(64)}
    check(len(keys) == 64, "64 draws give 64 distinct keys")
    check(all(KEY_RE.fullmatch(k) for k in keys), "every key is 0x + 64 lowercase hex")
    check(all(0 < int(k, 16) < wallet.SECP256K1_N for k in keys), "every key is a valid secp256k1 scalar")

    draws = iter([bytes(32), wallet.SECP256K1_N.to_bytes(32, "big"), (5).to_bytes(32, "big")])
    check(wallet.generate_private_key(lambda n: next(draws)) == "0x" + format(5, "064x"),
          "out-of-range draws (0 and n) are rejected, not reduced")

    # Known vector: private key 1 controls the generator point's address.
    check(wallet.address_of("0x" + format(1, "064x")) == "0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf",
          "address_of matches the secp256k1 key-1 test vector")

    tmp = Path(tempfile.mkdtemp(prefix="jdl_wallet_test_"))
    try:
        # ── fresh device: no ~/jdl/.env yet ─────────────────────────────────
        env = tmp / "fresh" / "jdl" / ".env"
        result = wallet.create(env_path=env)
        values = env_autowire.parse_env_file(env)
        key = values.get("PRIVATE_KEY", "")
        check(env.is_file() and mode(env) == 0o600, "creates ~/jdl/.env with mode 0600", oct(mode(env)) if env.exists() else "missing")
        check(KEY_RE.fullmatch(key) is not None, "writes a well-formed PRIVATE_KEY")
        check(wallet.address_of(key) == result.address, "the reported address is the key's address")
        check(values.get("WALLET_ADDRESS") == result.address, "WALLET_ADDRESS is set to the same address")
        check(result.backup_path is None, "nothing to back up on a fresh device")
        check("CHAIN_ID" in values, "the new file is seeded from .env.template")
        check(not any(p.name.startswith(".") and ".tmp-" in p.name for p in env.parent.iterdir()),
              "the atomic write leaves no temp file behind")
        report = "\n".join(wallet.report(result))
        check(key not in report and key[2:] not in report, "the report never contains the key")
        check(result.address in report, "the report shows the address")

        # ── a template placeholder is not a key: replaced without --replace ──
        env = tmp / "placeholder" / ".env"
        env.parent.mkdir(parents=True)
        env.write_text("PRIVATE_KEY=<set-via-secrets-manager>\nCHAIN_ID=421614\n")
        result = wallet.create(env_path=env)
        check(result.backup_path is None, "a placeholder key is replaced with no backup")
        check(env_autowire.parse_env_file(env)["CHAIN_ID"] == "421614", "other settings are kept")

        # ── the key-entry template from a previous install is a placeholder too ─
        env = tmp / "paste_template" / ".env"
        env.parent.mkdir(parents=True)
        env.write_text("PRIVATE_KEY=0xPASTE_A_FRESH_PRIVATE_KEY_HERE\nCHAIN_ID=42161\n")
        result = wallet.create(env_path=env)
        check(result.backup_path is None, "a 0xPASTE_… template key is replaced with no backup")
        check(KEY_RE.fullmatch(env_autowire.parse_env_file(env)["PRIVATE_KEY"]) is not None,
              "the 0xPASTE_… template is replaced by a well-formed key")

        # ── configured_address: every state, never a traceback, never the key ──
        def _addr_for(text: str):
            p = tmp / "addr" / f"{abs(hash(text))}.env"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
            return p

        check(wallet.configured_address(_addr_for("PRIVATE_KEY=0xPASTE_A_FRESH_PRIVATE_KEY_HERE\n")) is None,
              "configured_address: template placeholder -> None (no key yet)")
        check(wallet.configured_address(_addr_for("CHAIN_ID=42161\n")) is None,
              "configured_address: no PRIVATE_KEY line -> None")
        good_key = "0x" + format(0xC0FFEE, "064x")
        check(wallet.configured_address(_addr_for(f"PRIVATE_KEY={good_key}\n")) == wallet.address_of(good_key),
              "configured_address: valid key -> its address")
        truncated = "0x" + "ab" * 31 + "a"
        try:
            wallet.configured_address(_addr_for(f"PRIVATE_KEY={truncated}\n"))
            raised, msg = False, ""
        except wallet.WalletError as exc:
            raised, msg = True, str(exc)
        check(raised and "64 hex characters" in msg and truncated not in msg and truncated[2:] not in msg,
              "configured_address: truncated key -> WalletError naming the format, key not echoed")
        out_of_range = "0x" + "f" * 64
        try:
            wallet.configured_address(_addr_for(f"PRIVATE_KEY={out_of_range}\n"))
            raised, msg = False, ""
        except wallet.WalletError as exc:
            raised, msg = True, str(exc)
        check(raised and "secp256k1" in msg and out_of_range not in msg,
              "configured_address: 0xFF… (outside the curve order) -> WalletError, key not echoed")

        # ── an existing real key is never silently overwritten ──────────────
        old_key = "0x" + format(0xC0FFEE, "064x")
        old_address = wallet.address_of(old_key)
        env = tmp / "existing" / ".env"
        env.parent.mkdir(parents=True)
        original = (
            "# operator notes stay exactly as written\n"
            f"PRIVATE_KEY={old_key}\n"
            f"WALLET_PRIVATE_KEY={old_key}\n"
            f"WALLET_ADDRESS={old_address}\n"
            "FLASH_CONTRACT_ADDRESS=0x5FbDB2315678afecb367f032d93F642f64180aa3\n"
            "CUSTOM_SETTING=keep me\n"
        )
        env.write_text(original)
        os.chmod(env, 0o600)
        try:
            wallet.create(env_path=env)
            refused = False
        except wallet.WalletError as exc:
            refused = "--replace" in str(exc)
        check(refused, "an existing key is refused without --replace, naming the flag")
        check(env.read_text() == original, "a refused run leaves the file byte-for-byte unchanged")
        check(not list(env.parent.glob(".env.bak-*")), "a refused run makes no backup")

        result = wallet.create(env_path=env, replace=True, now=1_700_000_000)
        values = env_autowire.parse_env_file(env)
        backup = result.backup_path
        check(backup is not None and backup.name == ".env.bak-20231114T221320Z",
              "--replace backs the file up first, named with the UTC time", str(backup))
        check(backup is not None and backup.read_text() == original, "the backup holds the previous file exactly")
        check(backup is not None and mode(backup) == 0o600, "the backup is mode 0600")
        check(values["PRIVATE_KEY"] != old_key and KEY_RE.fullmatch(values["PRIVATE_KEY"]) is not None,
              "the key is replaced with a new one")
        check(values["WALLET_PRIVATE_KEY"] == values["PRIVATE_KEY"],
              "a WALLET_PRIVATE_KEY alias is updated too, so the old key can't shadow the new")
        check(values["WALLET_ADDRESS"] == result.address, "WALLET_ADDRESS follows the new key")
        check(values["CUSTOM_SETTING"] == "keep me" and "# operator notes stay exactly as written" in env.read_text(),
              "unrelated settings and comments survive the rewrite")
        check(result.previous_address == old_address, "the replaced key's address is reported (to move funds)")
        check(result.receiver_needs_owner, "a receiver deployed for the old key is flagged")
        check("transferOwnership" in "\n".join(wallet.report(result)),
              "the report says how to deal with that receiver")
        check(mode(env) == 0o600, "the rewritten file stays 0600")

        # ── the real CLI, end to end, against a scratch $HOME ────────────────
        home = tmp / "home"
        home.mkdir()
        cli_env = {k: v for k, v in os.environ.items() if k not in ("PRIVATE_KEY", "WALLET_PRIVATE_KEY")}
        cli_env["HOME"] = str(home)
        python_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        def jdl(*args):
            return subprocess.run([sys.executable, "-m", "jdl_flash.cli", "wallet", *args],
                                  capture_output=True, text=True, env=cli_env, cwd=python_dir, timeout=120)

        first = jdl("new")
        env = home / "jdl" / ".env"
        key = env_autowire.parse_env_file(env).get("PRIVATE_KEY", "") if env.exists() else ""
        output = first.stdout + first.stderr
        check(first.returncode == 0 and KEY_RE.fullmatch(key) is not None,
              "`jdl wallet new` writes a key to $HOME/jdl/.env", output.strip()[-200:])
        check(key not in output and key[2:] not in output, "`jdl wallet new` never prints the key")
        address = wallet.address_of(key) if key else ""
        check(address and address in first.stdout, "`jdl wallet new` prints the address")

        second = jdl("new")
        check(second.returncode == 1 and env_autowire.parse_env_file(env).get("PRIVATE_KEY") == key,
              "a second `jdl wallet new` refuses and keeps the key")

        shown = jdl("address")
        check(shown.returncode == 0 and shown.stdout.strip() == address,
              "`jdl wallet address` prints exactly the address")
        check(key not in shown.stdout + shown.stderr, "`jdl wallet address` never prints the key")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nResults: {passed}/{passed + failed} passed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
