#!/usr/bin/env python3
"""Merge per-process impact records into one map.

    python3 scripts/impact_map.py build <dir> -o <out.json> [--commit SHA]

Each record file is named <label with / replaced by __>~<pid>.txt and holds one
myflames/ path per line (written by scripts/impact/sitecustomize.py). Labels
that start with test/ are Python test modules; labels that end with .mjs are
browser suites.
"""
import argparse
import json
import os
import sys
import time


def label_of(filename):
    stem = filename[:-4] if filename.endswith(".txt") else filename
    return stem.rsplit("~", 1)[0].replace("__", "/")


def build(directory, commit=None):
    python, suites = {}, {}
    for filename in sorted(os.listdir(directory)):
        if not filename.endswith(".txt") or "~" not in filename:
            continue
        label = label_of(filename)
        if label.startswith("test/"):
            target = python
        elif label.endswith(".mjs"):
            target = suites
        else:
            print("impact_map: skipping unrecognized label %r (%s)" % (label, filename), file=sys.stderr)
            continue
        try:
            with open(os.path.join(directory, filename), encoding="utf-8") as handle:
                paths = [line.strip() for line in handle if line.strip()]
        except (OSError, UnicodeDecodeError) as exc:
            print("impact_map: ignoring unreadable %s: %s" % (filename, exc), file=sys.stderr)
            continue
        if not paths:
            print("impact_map: ignoring empty %s" % filename, file=sys.stderr)
            continue
        target.setdefault(label, set()).update(paths)
    return {
        "version": 1,
        "commit": commit,
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "python": {key: sorted(value) for key, value in sorted(python.items())},
        "suites": {key: sorted(value) for key, value in sorted(suites.items())},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command")
    sub = commands.add_parser("build", help="merge record files into a map")
    sub.add_argument("directory")
    sub.add_argument("-o", "--output", required=True)
    sub.add_argument("--commit")
    args = parser.parse_args(argv)
    if args.command != "build":
        parser.print_usage(sys.stderr)
        return 2
    if not os.path.isdir(args.directory):
        print("impact_map: not a directory: %s" % args.directory, file=sys.stderr)
        return 2
    data = build(args.directory, args.commit)
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
    print("impact_map: %d python modules, %d suites -> %s" % (
        len(data["python"]), len(data["suites"]), args.output))
    return 0


if __name__ == "__main__":
    sys.exit(main())
