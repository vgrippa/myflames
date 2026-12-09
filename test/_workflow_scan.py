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


# Whole-text checks. A line scanner can miss a YAML spelling of a shell step
# (a value on the next line, `run: |2`, `"run":`, `run :`, a flow mapping, an
# explicit `? run` key), so the invariant tests also pin facts about the whole
# file that hold whatever the spelling.

def expression_lines(text):
    """Every line holding a `${{` expression, stripped, in file order."""
    return [line.strip() for line in text.splitlines() if "${{" in line]


def python3_problems(text):
    """Each `python3` occurrence that is not `python3 -I ` (with up to 20 characters of context)."""
    return [text[index:index + 20] for index in (match.start() for match in re.finditer(r"python3", text))
            if not text.startswith("python3 -I ", index)]


def job_section_lines(text):
    """Every non-blank line after `jobs:` indented by fewer than 4 spaces, stripped: the job ids, in
    whatever spelling, and anything that would start a new top-level key."""
    lines = text.splitlines()
    start = lines.index("jobs:")
    return [line.strip() for line in lines[start + 1:]
            if line.strip() and len(line) - len(line.lstrip(" ")) < 4]
