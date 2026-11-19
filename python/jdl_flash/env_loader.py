"""
env_loader.py — one deterministic .env loading order for every Python runtime.

Why this exists
---------------
The engine, the trading core and the standalone tools each used to call
``load_dotenv`` on a different set of paths (``~/jdl/.env``, ``~/.jdl/.env``,
``.env`` relative to the current working directory). Two consequences:

* Starting the same binary from a different directory silently changed which
  configuration it used.
* ``~/jdl-production-core/.env`` — the file the Node server, Hardhat and the
  operator edit — was never read by the Python engine at all.

This module defines the canonical order once:

1. ``JDL_ENV_FILE``, if set. It is authoritative: when it points at a missing
   file that is a configuration error and loading raises ``FileNotFoundError``
   instead of silently falling back to a different environment.
2. ``~/jdl/.env`` — the engine's canonical runtime config.
3. ``<repo>/.env`` — the repository-local config, where ``<repo>`` is derived
   from this file's location, never from the process working directory.

Files are loaded with ``override=False``: the first definition of a key wins,
and variables already exported by the parent process always win over every
file. Loading is idempotent, so importing several entrypoints in one process is
safe. Interpolation is disabled — secrets are taken literally, so a ``$`` in a
password cannot be expanded into another variable or dropped.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Iterable, List

from dotenv import load_dotenv

__all__ = [
    "canonical_env_file",
    "repo_root",
    "runtime_env_files",
    "load_env_files",
    "load_runtime_env",
]

_log = logging.getLogger(__name__)

_ENV_FILE_VAR = "JDL_ENV_FILE"


def repo_root() -> Path:
    """Absolute path of the repository root (``<repo>/python/jdl_flash/`` here)."""
    return Path(__file__).resolve().parents[2]


def canonical_env_file() -> Path:
    """The engine's canonical config, ``~/jdl/.env``.

    ``JDL_CANONICAL_ENV`` exists for tests and for non-standard deployments; it
    is a path override, not a second search order.
    """
    override = os.environ.get("JDL_CANONICAL_ENV", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / "jdl" / ".env"


def runtime_env_files() -> List[Path]:
    """The candidate files, in load order, including ones that do not exist.

    An explicit ``JDL_ENV_FILE`` replaces the default pair entirely, so a
    deployment can pin one file and be certain no stray checkout config leaks
    into the process.
    """
    explicit = os.environ.get(_ENV_FILE_VAR, "").strip()
    if explicit:
        return [Path(explicit).expanduser()]
    return [canonical_env_file(), repo_root() / ".env"]


def load_env_files(paths: Iterable[Path]) -> List[Path]:
    """Load existing files with first-definition-wins semantics.

    Args:
        paths: Files to load, in priority order. Non-existent paths are skipped
            and reported at debug level.

    Returns:
        The absolute paths that were actually loaded.

    Raises:
        FileNotFoundError: if a path was supplied but cannot be read.
        OSError: if an existing file is not a regular readable file.
    """
    loaded: List[Path] = []
    for candidate in paths:
        path = candidate.expanduser()
        if not path.exists():
            _log.debug("env file not present, skipping: %s", path)
            continue
        if not path.is_file():
            raise OSError(f"env path exists but is not a regular file: {path}")
        try:
            load_dotenv(path, override=False, interpolate=False)
        except OSError as exc:
            raise OSError(f"could not read env file {path}: {exc}") from exc
        loaded.append(path.resolve())
    return loaded


def load_runtime_env() -> List[Path]:
    """Apply the canonical loading order to the current process.

    Returns:
        The absolute paths that were loaded. An empty list means no `.env` file
        exists; the process then runs on its exported environment and documented
        defaults.

    Raises:
        FileNotFoundError: when ``JDL_ENV_FILE`` is set to a missing file.
        OSError: when a configured file exists but is unreadable.
    """
    candidates = runtime_env_files()
    explicit = os.environ.get(_ENV_FILE_VAR, "").strip()
    if explicit and not candidates[0].exists():
        raise FileNotFoundError(
            f"{_ENV_FILE_VAR}={explicit!r} does not exist — refusing to load "
            "an unintended fallback configuration"
        )
    loaded = load_env_files(candidates)
    if loaded:
        _log.debug("loaded env files: %s", ", ".join(str(p) for p in loaded))
    else:
        _log.warning(
            "no runtime .env found (looked for %s); using exported variables and defaults",
            ", ".join(str(p) for p in candidates),
        )
    return loaded
