#!/usr/bin/env python3
"""
repo-inventory.py - regenerate docs/REPOSITORY_CODEBASE_ANALYSIS.md from git.

The document is nothing but an inventory of the repository, so it is generated
from the one source of truth that cannot drift: `git ls-files`. Running this
after adding, renaming or deleting files keeps the tree, the file list and the
counts exact instead of hand-edited and stale.

Usage:
    python3 scripts/repo-inventory.py                 # rewrite the doc in place
    python3 scripts/repo-inventory.py --check         # exit 1 if the doc is stale
    python3 scripts/repo-inventory.py --out /tmp/x.md # write somewhere else

Deterministic: the same tracked file set always renders byte-identical output.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

DEFAULT_OUT = Path("docs/REPOSITORY_CODEBASE_ANALYSIS.md")

Node = Dict[str, object]


def tracked_files(repo: Path) -> List[str]:
    """Every path git tracks, sorted. Reads the index, so staged additions are
    included exactly as the next commit will contain them."""
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"],
        check=True, capture_output=True,
    )
    return sorted(path for path in result.stdout.decode().split("\0") if path)


def _tree(paths: List[str]) -> Node:
    root: Node = {}
    for path in paths:
        node = root
        parts = path.split("/")
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):  # a file and a directory cannot share a name
                raise ValueError(f"path conflict at {path!r}")
            node = child
        node[parts[-1]] = None
    return root


def render_tree(paths: List[str]) -> str:
    """The inventory as a `tree`-style listing, directories before files."""
    root = _tree(paths)

    def entries(node: Node):
        # Directories first, then files; alphabetical inside each group.
        return sorted(node.items(), key=lambda item: (item[1] is None, item[0].lower(), item[0]))

    lines = ["."]

    def walk(node: Node, prefix: str) -> None:
        items = entries(node)
        for index, (name, child) in enumerate(items):
            last = index == len(items) - 1
            lines.append(f"{prefix}{'└── ' if last else '├── '}{name}")
            if isinstance(child, dict):
                walk(child, prefix + ("    " if last else "│   "))

    walk(root, "")
    return "\n".join(lines)


def render_document(paths: List[str]) -> str:
    """The complete markdown document for `paths`."""
    dirs = {"/".join(path.split("/")[:i]) for path in paths for i in range(1, path.count("/") + 1)}
    parts = [
        "# jdl-production-core Repository Codebase Analysis",
        "",
        "Generated repository inventory: every file tracked by git (`git ls-files`).",
        "",
        "Regenerate with `python3 scripts/repo-inventory.py`; `--check` fails when this",
        "document no longer matches the index.",
        "",
        "## File Tree",
        "",
        "```",
        render_tree(paths),
        "```",
        "",
        f"{len(dirs)} directories, {len(paths)} files",
        "",
        "## File List",
        "",
        "```",
        *paths,
        "```",
        "",
    ]
    return "\n".join(parts)


def write_atomic(path: Path, text: str) -> None:
    """Replace `path` with `text`, so a reader never sees a half-written doc."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError as cleanup_error:
            # Never hide it: the original exception (raised below) explains the
            # write failure, this explains why the temp file may still exist.
            print(f"  ⚠ could not remove {tmp_name}: {cleanup_error}", file=sys.stderr)
        raise


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="repo-inventory.py",
        description="Regenerate the repository inventory doc from git's tracked files.",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT,
                        help=f"document to write (default: {DEFAULT_OUT})")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 if the document is out of date")
    args = parser.parse_args(argv)

    repo = Path(__file__).resolve().parent.parent
    paths = tracked_files(repo)
    document = render_document(paths)

    if args.check:
        current = args.out.read_text(encoding="utf-8") if args.out.is_file() else ""
        if current != document:
            print(f"  ✗ {args.out} is out of date — run: python3 scripts/repo-inventory.py",
                  file=sys.stderr)
            return 1
        print(f"  ✓ {args.out} matches git's tracked files")
        return 0

    write_atomic(args.out, document)
    print(f"  ✓ wrote {args.out} ({len(paths)} tracked files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
