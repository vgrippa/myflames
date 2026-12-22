## Summary

- Issue: #<number>
- SpareQuota task code (if applicable): `<code or N/A>`
- What changed and why (one issue per PR; plain prose with no emojis, no AI attribution trailers, and no em dashes):

## Verification evidence

Run every command below after your final edit and paste each command with its last output line:

- [ ] `python3 scripts/module_graph.py check` -> `<last line>`
- [ ] `scripts/check_fast.sh` -> `<last line>`
- [ ] Targeted Python tests (`HOME=$(mktemp -d) USERPROFILE=$HOME MYFLAMES_SECRET_BACKEND=vault python3 -m unittest discover -s test -p "test_<name>.py" -v`) -> `<last line>`
- [ ] Workspace UI build (`cd apps/workspace && npm run build:ui`) -> `<last line>`
- [ ] Targeted browser suites (`cd apps/workspace && node test/<suite>.mjs`) -> `<last line>`

## UI changes (if applicable)

- [ ] Verified in light and dark themes (`data-theme="light"` and `"dark"`) at `1440x900` and `720x520` with no horizontal page overflow.
- [ ] Attached screenshots (captured into `$TMPDIR`, never committed under `local/` or `apps/workspace/test/shots-*`).
- [ ] Every chart, histogram, or metric comparison states which way is better.
- [ ] Preserved `.workspace` and `.topbar-stack` layout wrappers and reused `kit.tsx` primitives (`ViewLayout`, `DataTable`, `ConfirmSheet`, `ActionButton`).

## Documentation and constraints

- [ ] Updated `README.md` (feature section), `docs/DEVELOPER_REFERENCE.md` (feature contract), `CHANGELOG.md` under `[Unreleased]` (unless labeled `no-changelog`), and the matching `docs/handbook/` chapter.
- [ ] Verified stdlib-only Python 3.14, clean-room flame graphs, reviewed-write flow (`myflames/dbops.py`, `myflames/review_tokens.py`), and preserved the Brendan Gregg / Tanel Poder inspiration credit.
- [ ] Commit messages, changelog entries, and PR text contain no `Co-Authored-By` / AI attribution trailers or emojis.
