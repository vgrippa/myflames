#!/usr/bin/env python3
"""Certify full Python test coverage from the parallel runner's result JSON."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def _unique_object(pairs):
    """JSON objects must not conceal duplicate module receipts or fields."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate receipt entry: %s" % key)
        result[key] = value
    return result


def check_receipts(receipt, test_dir):
    """Require every test/test_*.py module exactly once, with successful results.

    TEST_DIR overrides the inventory directory, not the runner's test/ labels.
    Unknown modules are rejected, matching the workspace receipts checker.
    """
    expected = set("test/" + path.relative_to(test_dir).as_posix()
                   for path in test_dir.glob("test_*.py") if path.is_file())
    if not expected:
        raise ValueError("Test directory contains no test modules: %s" % test_dir)
    if not isinstance(receipt, dict) or receipt.get("version") != 1:
        raise ValueError("Receipt requires version 1 and a modules object")
    modules = receipt.get("modules")
    if not isinstance(modules, dict):
        raise ValueError("Receipt requires version 1 and a modules object")
    missing = sorted(expected - set(modules))
    if missing:
        raise ValueError("Missing modules: %s" % ", ".join(missing))
    unknown = sorted(set(modules) - expected)
    if unknown:
        raise ValueError("Unexpected modules: %s" % ", ".join(unknown))
    if type(receipt.get("exit")) is not int or receipt["exit"] != 0:
        raise ValueError("Receipt: exit must be 0")
    if receipt.get("run_errors") != []:
        raise ValueError("Receipt: run_errors must be an empty array")
    for name, entry in sorted(modules.items()):
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            raise ValueError("%s must have passed" % name)
        for key in ("tests", "failures", "errors", "skipped"):
            value = entry.get(key)
            if type(value) is not int or value < 0:
                raise ValueError("%s: %s must be a nonnegative integer" % (name, key))
        if entry["failures"] or entry["errors"] or entry["skipped"] > entry["tests"]:
            raise ValueError("%s: counts do not match a successful result" % name)
    return len(expected)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (1, 2):
        print("Usage: python3 scripts/check_python_receipts.py RESULT_JSON [TEST_DIR]", file=sys.stderr)
        return 2
    test_dir = Path(args[1]) if len(args) == 2 else ROOT / "test"
    try:
        with open(args[0], encoding="utf-8") as handle:
            receipt = json.load(handle, object_pairs_hook=_unique_object)
        count = check_receipts(receipt, test_dir)
        print("Python receipts: successful run covers all %d modules exactly once." % count)
        return 0
    except (OSError, ValueError) as exc:
        print("Python receipt check failed: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
