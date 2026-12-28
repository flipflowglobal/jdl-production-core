"""
wallet.py — create the owner/executor key on this device, and nowhere else.

`jdl wallet new` draws a secp256k1 private key from the operating system's
CSPRNG, writes it into ~/jdl/.env (mode 0600, atomically) and prints only the
address. The key is never printed, logged, passed on a command line or sent
anywhere — so it cannot end up in a terminal scrollback, a chat or a ticket,
which is how keys for this project have been exposed before.

Replacing an existing key is refused unless asked for explicitly (`--replace`),
and even then the current ~/jdl/.env is first copied to a timestamped 0600
backup, because the old key may still control funds or a receiver contract.

Everything the engine reads alongside the key is kept consistent with it:
WALLET_ADDRESS (used for balance and funding checks) is set to the new address,
and a WALLET_PRIVATE_KEY / WALLET alias holding an older value is updated too,
so no stale alias can shadow or contradict the new key.
"""
from __future__ import annotations

import os
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

from jdl_flash import env_autowire

#: Order of the secp256k1 group. A private key is any integer in [1, n-1].
SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141

#: Names the engine reads the key and the address from, in its own order
#: (flash_loan_engine: _env('PRIVATE_KEY', 'WALLET_PRIVATE_KEY') and
#: _env('WALLET_ADDRESS', 'WALLET')).
KEY_NAMES = ("PRIVATE_KEY", "WALLET_PRIVATE_KEY")
ADDRESS_NAMES = ("WALLET_ADDRESS", "WALLET")


class WalletError(RuntimeError):
    """A wallet operation was refused; the message says why and what to do."""


@dataclass(frozen=True)
class NewWallet:
    address: str
    env_path: Path
    backup_path: Optional[Path]      # set when an existing key was replaced
    previous_address: Optional[str]  # the replaced key's address, if derivable
    receiver_needs_owner: bool       # FLASH_CONTRACT_ADDRESS set before the swap


def generate_private_key(randbytes: Callable[[int], bytes] = secrets.token_bytes) -> str:
    """A uniformly random valid secp256k1 private key, as 0x + 64 hex.

    Rejection sampling: a 32-byte draw outside [1, n-1] (probability ~2^-128)
    is discarded rather than reduced, which would bias the result.
    """
    while True:
        k = int.from_bytes(randbytes(32), "big")
        if 0 < k < SECP256K1_N:
            return "0x" + format(k, "064x")


def address_of(private_key: str) -> str:
    """The checksummed address that ``private_key`` controls."""
    from eth_account import Account

    return Account.from_key(private_key).address


def _real(value: Optional[str]) -> bool:
    return bool(value) and not env_autowire.is_placeholder(value)


def configured_key(values: Dict[str, str]) -> Optional[str]:
    """The key the engine would use from a parsed .env, or None if unset."""
    for name in KEY_NAMES:
        if _real(values.get(name)):
            return values[name].strip()
    return None


def _backup(env_path: Path, now: float) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    backup = env_path.with_name(f"{env_path.name}.bak-{stamp}")
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    try:
        env_autowire._write_all(fd, env_path.read_bytes())
        os.fsync(fd)
    finally:
        os.close(fd)
    return backup


def create(env_path: Optional[Path] = None, replace: bool = False,
           now: Optional[float] = None,
           keygen: Callable[[], str] = generate_private_key) -> NewWallet:
    """Generate a key and write it to ``env_path`` (default ~/jdl/.env, the file
    the engine reads). Never returns the key.

    Raises WalletError, leaving ``env_path`` untouched, when a real key is
    already configured and ``replace`` is False.
    """
    env_path = Path(env_path or env_autowire.CANONICAL_ENV)
    values = env_autowire.parse_env_file(env_path) if env_path.is_file() else {}
    existing = configured_key(values)
    if existing and not replace:
        raise WalletError(
            f"{env_path} already has a private key. It may control funds or your "
            "receiver contract, so it is not overwritten. Run `jdl wallet new --replace` "
            "to back the file up and replace the key."
        )

    previous_address = None
    backup = None
    if existing:
        try:
            previous_address = address_of(existing)
        except Exception:  # an unusable old key still gets backed up, just unnamed
            previous_address = None
        backup = _backup(env_path, time.time() if now is None else now)

    key = keygen()
    address = address_of(key)
    updates = {"PRIVATE_KEY": key, "WALLET_ADDRESS": address}
    if _real(values.get("WALLET_PRIVATE_KEY")):
        updates["WALLET_PRIVATE_KEY"] = key
    if _real(values.get("WALLET")):
        updates["WALLET"] = address
    written = env_autowire.set_values(updates, target=env_path)
    if "PRIVATE_KEY" not in written:  # pragma: no cover - set_values contract
        raise WalletError(f"could not write PRIVATE_KEY to {env_path}")

    after = env_autowire.parse_env_file(env_path)
    if configured_key(after) != key:  # read back what the engine will read
        raise WalletError(f"{env_path} did not read back the new key; nothing is funded yet, "
                          "so run `jdl wallet new --replace` again")
    return NewWallet(
        address=address,
        env_path=env_path,
        backup_path=backup,
        previous_address=previous_address,
        receiver_needs_owner=bool(existing) and _real(values.get("FLASH_CONTRACT_ADDRESS")),
    )


def configured_address(env_path: Optional[Path] = None) -> Optional[str]:
    """Address of the key in ``env_path`` (default ~/jdl/.env), or None when no
    usable key is set.

    Raises WalletError when a non-placeholder PRIVATE_KEY is present but is not a
    valid key. The message names the file and the problem, never the key material.
    """
    env_path = Path(env_path or env_autowire.CANONICAL_ENV)
    values = env_autowire.parse_env_file(env_path) if env_path.is_file() else {}
    key = configured_key(values)
    if key is None:
        return None
    if not env_autowire.is_valid_private_key(key):
        raise WalletError(
            f"PRIVATE_KEY in {env_path} is not a valid key (expected 64 hex characters, optionally 0x-prefixed). "
            "Replace it with `jdl wallet new --replace`, which backs up the file first."
        )
    try:
        return address_of(key)
    except ValueError as exc:  # eth_account rejects keys outside the secp256k1 range
        raise WalletError(
            f"PRIVATE_KEY in {env_path} is not a usable secp256k1 key ({exc.__class__.__name__}). "
            "Replace it with `jdl wallet new --replace`, which backs up the file first."
        ) from None


def report(result: NewWallet) -> List[str]:
    """Operator-facing lines for a created wallet. Contains no key material."""
    lines = [
        "✓ New wallet created on this device.",
        f"  Address : {result.address}",
        f"  Key     : saved to {result.env_path} as PRIVATE_KEY (mode 0600) — never displayed",
    ]
    if result.backup_path:
        who = f" (controlled {result.previous_address})" if result.previous_address else ""
        lines.append(f"  Backup  : previous file at {result.backup_path}{who}")
    lines += [
        "",
        "  Whoever has this .env controls the wallet: keep an offline copy you control,",
        "  and never paste the key into a chat, an email or a ticket.",
    ]
    if result.receiver_needs_owner:
        lines += [
            "",
            "  ⚠ FLASH_CONTRACT_ADDRESS still points at a receiver deployed for the previous key.",
            "    initiateFlashLoan is owner-only: deploy a new one (`jdl deploy receiver`), or",
            "    have the previous wallet call transferOwnership(new address) on it.",
        ]
    lines += [
        "",
        "  Next: fund this address with ETH on the chain in CHAIN_ID (Sepolia: `jdl collect sepolia`),",
        "  then `jdl deploy receiver` and `jdl ready`.",
    ]
    return lines
