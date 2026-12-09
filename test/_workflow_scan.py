"""Read GitHub workflow files without a YAML parser (stdlib only), for the
workflow invariant tests: the shell of every `run:` key and the job names.

A `run:` key is found both as a step key (`run: ...`) and as the first key of
a step (`- run: ...`); a scanner that misses the second form lets a step with
`${{ inputs.* }}` in its shell pass the checks.
"""
import re

RUN_KEY = re.compile(r"(?:-\s+)?run:")


def run_blocks(text):
    """The shell text of every `run:` key: the inline value or the block under `run: |` / `run: >`."""
    blocks, current, indent = [], None, 0
    for line in text.splitlines():
        stripped = line.lstrip()
        depth = len(line) - len(stripped)
        if current is not None:
            if stripped and depth <= indent:
                blocks.append("\n".join(current))
                current = None
            else:
                current.append(line)
                continue
        match = RUN_KEY.match(stripped)
        if match:
            value = stripped[match.end():].strip()
            if value in ("|", ">", "|-", ">-", "|+", ">+"):
                current, indent = [], depth
            else:
                blocks.append(value)
    if current is not None:
        blocks.append("\n".join(current))
    return blocks


def run_key_count(text):
    """How many `run:` keys the workflow has, in either form."""
    return sum(1 for line in text.splitlines() if RUN_KEY.match(line.lstrip()))


def job_names(text):
    """The job ids under the top-level `jobs:` key, in file order."""
    lines = text.splitlines()
    start = lines.index("jobs:")
    names = []
    for line in lines[start + 1:]:
        if line.strip() and not line.startswith(" ") and not line.startswith("#"):
            break
        match = re.match(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$", line)
        if match:
            names.append(match.group(1))
    return names
