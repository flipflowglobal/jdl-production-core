#!/usr/bin/env python3
"""
test_env_loader.py — tests for the shared .env loading order.

Run: cd python && python3 jdl_flash/test_env_loader.py
No network, no real ~/jdl/.env required.
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from jdl_flash.env_loader import (  # noqa: E402
    canonical_env_file,
    load_env_files,
    load_runtime_env,
    repo_root,
    runtime_env_files,
)

_passed = 0
_failed = 0


def check(cond: bool, msg: str, detail: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  ✓ {msg}")
    else:
        _failed += 1
        print(f"  ✗ {msg}" + (f" — {detail}" if detail else ""))


def main() -> int:
    print("\n── env_loader ──")
    saved = {k: os.environ.get(k) for k in ("JDL_ENV_FILE", "JDL_CANONICAL_ENV")}

    try:
        os.environ.pop("JDL_ENV_FILE", None)
        os.environ.pop("JDL_CANONICAL_ENV", None)
        files = runtime_env_files()
        check(files[0] == Path.home() / "jdl" / ".env",
              "default order starts with the canonical ~/jdl/.env", str(files[0]))
        check(files[1] == repo_root() / ".env",
              "default order ends with <repo>/.env", str(files[1]))
        check(repo_root().is_dir() and (repo_root() / "python").is_dir(),
              "repo_root() resolves the repository, not the cwd", str(repo_root()))

        os.environ["JDL_CANONICAL_ENV"] = "/tmp/example-canonical.env"
        check(str(canonical_env_file()) == "/tmp/example-canonical.env",
              "JDL_CANONICAL_ENV overrides the canonical path")
        os.environ.pop("JDL_CANONICAL_ENV", None)

        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first.env"
            second = Path(tmp) / "second.env"
            first.write_text("JDL_TEST_ENV_A=first\nJDL_TEST_ENV_B=first\n")
            second.write_text("JDL_TEST_ENV_A=second\nJDL_TEST_ENV_C=second\n")

            for key in ("JDL_TEST_ENV_A", "JDL_TEST_ENV_B", "JDL_TEST_ENV_C"):
                os.environ.pop(key, None)
            os.environ["JDL_TEST_ENV_A"] = "exported"
            loaded = load_env_files([first, second])
            check(loaded == [first.resolve(), second.resolve()],
                  "load_env_files reports both loaded files", str(loaded))
            check(os.environ.get("JDL_TEST_ENV_A") == "exported",
                  "a variable exported by the parent always wins")
            check(os.environ.get("JDL_TEST_ENV_B") == "first",
                  "the first file wins over a later file")
            check(os.environ.get("JDL_TEST_ENV_C") == "second",
                  "a key present only in the later file is still loaded")

            missing = Path(tmp) / "missing.env"
            os.environ["JDL_ENV_FILE"] = str(missing)
            try:
                load_runtime_env()
            except FileNotFoundError as exc:
                check("JDL_ENV_FILE" in str(exc) and "does not exist" in str(exc),
                      "an explicit missing JDL_ENV_FILE fails loudly", str(exc))
            else:
                check(False, "an explicit missing JDL_ENV_FILE fails loudly")
            os.environ.pop("JDL_ENV_FILE", None)

            explicit = Path(tmp) / "explicit.env"
            explicit.write_text("JDL_TEST_EXPLICIT=yes\n")
            os.environ["JDL_ENV_FILE"] = str(explicit)
            loaded = load_runtime_env()
            check(loaded == [explicit.resolve()],
                  "JDL_ENV_FILE replaces the default pair entirely", str(loaded))
            check(os.environ.get("JDL_TEST_EXPLICIT") == "yes",
                  "JDL_ENV_FILE values reach os.environ")
            os.environ.pop("JDL_ENV_FILE", None)

            for key in ("JDL_TEST_ENV_A", "JDL_TEST_ENV_B", "JDL_TEST_ENV_C", "JDL_TEST_EXPLICIT"):
                os.environ.pop(key, None)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    total = _passed + _failed
    print(f"\nResults: {_passed}/{total} passed")
    return 0 if _failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
