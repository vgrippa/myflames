#!/usr/bin/env python3
"""Certify full Python test coverage from the parallel runner's result JSON."""
import json
import os
import re
import subprocess
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
MAX_RECEIPT_BYTES = 16 * 1024 * 1024


def _safe(value):
    """Keep diagnostics on one printable ASCII line, including hostile keys."""
    return "".join(ch if 32 <= ord(ch) <= 126 else ascii(ch)[1:-1]
                   for ch in str(value))


def _unique_object(pairs):
    """JSON objects must not conceal duplicate module receipts or fields."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate receipt entry: %s" % _safe(key))
        result[key] = value
    return result


def _discoverable(test_dir):
    """test_*.py files unittest discovery finds under *test_dir*: the top
    level, and subdirectories only through packages (an __init__.py at
    every level), as TestLoader.discover recurses."""
    found = [path for path in test_dir.glob("test_*.py") if path.is_file()]
    for child in sorted(test_dir.iterdir()):
        if child.is_dir() and (child / "__init__.py").is_file():
            found.extend(_discoverable(child))
    return found


def _git_inventory(commit):
    """Discover against the committed tree, regardless of working-tree deletions."""
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
        raise ValueError("Commit must be a full 40-hex SHA")
    try:
        result = subprocess.run(
            ["git", "ls-tree", "-r", "-z", "--name-only", commit, "--", "test"],
            cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Cannot inventory committed tests: %s" % _safe(exc))
    if result.returncode != 0:
        raise ValueError("Cannot inventory committed tests: git ls-tree failed")
    paths = set(os.fsdecode(name) for name in result.stdout.split(b"\0") if name)
    expected = set()
    for name in paths:
        parts = name.split("/")
        if (parts[0] == "test" and parts[-1].startswith("test_")
                and parts[-1].endswith(".py")
                and all("/".join(parts[:level] + ["__init__.py"]) in paths
                        for level in range(2, len(parts)))):
            expected.add(name)
    return expected


def check_receipts(receipt, test_dir=None, commit=None):
    """Require every discoverable module exactly once, with successful results.

    With commit, inventory comes from ROOT's Git tree and TEST_DIR is refused.
    Otherwise TEST_DIR overrides the filesystem inventory, not test/ labels.
    """
    if commit is not None:
        if test_dir is not None:
            raise ValueError("TEST_DIR cannot be combined with a commit")
        expected = _git_inventory(commit)
    else:
        test_dir = ROOT / "test" if test_dir is None else Path(test_dir)
        expected = set("test/" + path.relative_to(test_dir).as_posix()
                       for path in _discoverable(test_dir))
    if not expected:
        raise ValueError("Test directory contains no test modules: %s" % test_dir)
    if not isinstance(receipt, dict) or type(receipt.get("version")) is not int or receipt["version"] != 1:
        raise ValueError("Receipt requires version 1 and a modules object")
    if commit is not None and receipt.get("commit") != commit:
        raise ValueError("Receipt commit does not match required commit")
    modules = receipt.get("modules")
    if not isinstance(modules, dict):
        raise ValueError("Receipt requires version 1 and a modules object")
    missing = sorted(expected - set(modules))
    if missing:
        raise ValueError("Missing modules: %s" % ", ".join(_safe(name) for name in missing))
    unknown = sorted(set(modules) - expected)
    if unknown:
        raise ValueError("Unexpected modules: %s" % ", ".join(_safe(name) for name in unknown))
    if type(receipt.get("exit")) is not int or receipt["exit"] != 0:
        raise ValueError("Receipt: exit must be 0")
    if receipt.get("run_errors") != []:
        raise ValueError("Receipt: run_errors must be an empty array")
    for name, entry in sorted(modules.items()):
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            raise ValueError("%s must have passed" % _safe(name))
        for key in ("tests", "failures", "errors", "skipped"):
            value = entry.get(key)
            if type(value) is not int or value < 0:
                raise ValueError("%s: %s must be a nonnegative integer" % (_safe(name), _safe(key)))
        # A module skipped in setUpClass or setUpModule reports more skips
        # than tests (tests 0, skipped 1), so skips are not bounded by tests.
        if entry["failures"] or entry["errors"]:
            raise ValueError("%s: counts do not match a successful result" % _safe(name))
    return len(expected)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (1, 2):
        print("Usage: python3 scripts/check_python_receipts.py RESULT_JSON [TEST_DIR]", file=sys.stderr)
        return 2
    commit = os.environ.get("GITHUB_SHA") or None
    if os.environ.get("GITHUB_ACTIONS") == "true" and (
            commit is None or not re.fullmatch(r"[0-9a-fA-F]{40}", commit)):
        print("Python receipt check failed: GITHUB_SHA must be a full 40-hex SHA in Actions", file=sys.stderr)
        return 1
    if commit is not None and len(args) == 2:
        print("TEST_DIR cannot be combined with GITHUB_SHA", file=sys.stderr)
        return 2
    test_dir = Path(args[1]) if len(args) == 2 else None
    try:
        with open(args[0], "rb") as handle:
            content = handle.read(MAX_RECEIPT_BYTES + 1)
        if len(content) > MAX_RECEIPT_BYTES:
            raise ValueError("Receipt exceeds 16 MiB size limit")
        receipt = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object)
        count = check_receipts(receipt, test_dir, commit=commit)
        print("Python receipts: successful run covers all %d modules exactly once." % count)
        return 0
    except RecursionError:
        print("Python receipt check failed: receipt JSON is nested too deeply", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print("Python receipt check failed: %s" % _safe(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
