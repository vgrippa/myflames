# myflames roadmap

> Where myflames is going and why. For *what changed in each release*, see the [release notes](docs/release-notes/index.md). For the queue of teaching lessons, see [.claude/ALGORITHM_ROADMAP.md](.claude/ALGORITHM_ROADMAP.md).

## Vision

**myflames is a desktop workspace that shows what MySQL and MariaDB are doing, starting from the query plan.** Raw `EXPLAIN ANALYZE FORMAT=JSON` is verbose and hard to read. myflames parses and analyzes a plan once, then shows it many ways (Visual Explain, flame graph, bar chart, execution tree) with source-verified findings. One analysis, many projections. Since 2026-11-06 the product is the desktop app: the command line and the `myflames-mcp` agent tools are deprecated (they keep working and get fixes only), and new work goes into the app. The compact digest and JSON sidecar stay in the engine and the reports.

**Scope: a MySQL and MariaDB performance workspace.** Query plans are where myflames started and remain its center, but a slow query is usually explained by its surroundings: what else runs on the server, what it waits on, which locks block it, and whether statistics and indexes match the data. myflames covers that path in one place: find the expensive work (top statements, sessions), explain it (plans, captures, advisor), see what blocks it (locks, deadlocks), and compare the fix. Every new view follows the same rules as the plan tools: read-only by default, source-verified claims, one analysis behind every view, and honest notes where MySQL and MariaDB differ.

It stays a single project: pure-Python stdlib core, with heavy integrations behind optional extras (`myflames[mcp]`, `myflames[tokens]`). The optional local workspace in `apps/workspace/` uses React and TypeScript; its built assets ship in the Python package. The Python engine is the desktop app's backend; the deprecated CLI and `myflames-mcp` still run on it.

## Current workstation capabilities

The shell remembers theme, sidebar width, Server navigation and Health auto-refresh in the workspace store across desktop restarts. The sidebar has pointer and keyboard resizing, and every place shares the window version and update bar.

The workspace ships as the macOS desktop app (3.3.0): an Apple Silicon
`.app` that bundles Python and opens directly from Finder, signed with a
Developer ID, notarized by Apple and attached to the GitHub release as
`myflames-3.3.0-macos-arm64.dmg`. A Windows x64 installer
(`myflames-3.3.0-windows-x64-setup.exe`) ships beside it as an unsigned preview.
Both bundle the official MySQL 8.4 LTS client (`mysql`, `mysqldump`) as the
last place the app looks for one, so a computer with no client installed can
connect; installed clients keep precedence.
The browser launch (`myflames ui`) is deprecated, and so is the Python command
line (2026-11-06): myflames focuses on the desktop app and new features land
there only. The CLI keeps its commands, flags, output and exit codes, prints one
deprecation line on standard error, and gets fixes only, until a future major
release removes it. The `myflames-mcp` agent tools are deprecated the same
way: every tool keeps working and none are added. Windows code signing and the rest of Windows crash
supervision (SSH tunnels now end with the backend however it ends, but dump,
restore and clone tools still outlive a backend that crashed), automatic
updates and Linux remain release work.
The app is Electron around the existing React/TypeScript workspace and Python
engine. The
working UI includes the new compact shell, command palette, full-width Server
details, catalog completion and reviewed table-data edits. Setup and current
limits are described in [Desktop app](docs/DESKTOP.md). SSH tunnels have
shipped. The remaining proposed extensions are server history
beyond parameter snapshots, object editing and incident collection.

Schema versions (shipped after 3.3.0) saves a database's schema locally and
compares any two schemas, saved or read now on any connection, as a source
and a target, with a sync script that changes the target to match the source
and that myflames never runs. You choose the objects the script includes
(objects only in the target are left out until chosen, and a change blocked
by a kept object says what it needs), each change says whether it drops data,
may fail on existing rows or rebuilds the table (each ALTER TABLE carries its
predicted INSTANT, INPLACE or COPY algorithm), and Checks
(`myflames schema lint`) flag risky definitions. Next steps there: `ALTER SEQUENCE` and system versioning in the sync
script, rename hints that offer RENAME COLUMN or RENAME TABLE instead of drop
and add, and saved versions taken on a schedule.

Parameters and Users and roles compare two servers, or parameters against a
snapshot saved on this computer, and export grants as SQL without passwords
(`myflames config compare`, `config snapshot`, `accounts compare`, `accounts
export`); nothing is executed. Processlist, `myflames sessions` and the Query
editor show the progress of running DDL, and the Query editor's ALTER review
predicts whether the server will run the statement INSTANT, INPLACE or COPY.
Query digest ranks statements against the server's total time, with
percentiles, a latency histogram and CPU time on MySQL, and lists the size
and indexes of the tables a statement names. The Query editor asks for a digest's values in a form,
keeps saved queries, totals selected cells and shows one row as a panel.
Health draws live charts and can capture the processlist, InnoDB status and
locks into an investigation when a condition trips. Plans has a Stats view and
All occurrences, and exports can hide literal values. Connections can go
through SSH tunnels, and the connection type shows as a strip and on every
write sheet. Every lesson in Learn steps one idea at a time with simplified
code, Check yourself and Explore. Parameters has a **Versions** tab: the
parameter catalogs of every MySQL GA, LTS and Innovation release from 8.0.11
and every stable MariaDB release from 10.6 that could be started, each read
from a running server in a throwaway lab container and shipped with myflames
(`myflames config versions list|compare|history`), so two releases compare
and one parameter traces through every release without reading a server.
Possible follow-ups: catalog the variables only Percona Server adds, use the
catalogs in the upgrade check (parameters set on a server that the target
release removes), and restore the Versions tab, its mode and its choices
across sessions.

**Shipped: Readyset and multi-tier topology.** The Readyset place (after
ProxySQL), `myflames readyset` CLI and read-only `readyset_status` MCP tool
inspect Readyset SQL adapter (`3307`) and Admin SQL (`6036`) instances:
shallow and deep caches, proxied queries with `EXPLAIN CREATE CACHE` dry-run
prechecks and collision warnings, `EXPLAIN ALL CACHES` / `EXPLAIN CACHES` DDL
export, base-table snapshotting and replication lag, dynamic `ALTER READYSET`
settings and shallow cache allowlists, and cached-versus-upstream latency and
hit-rate telemetry, with reviewed and audited operational changes. Topology
views in Readyset, ProxySQL, Replication and Cluster cross-link saved
connections across ProxySQL + Readyset + MySQL/MariaDB standalone servers,
replicas and clusters (`scripts/readyset-matrix.sh`).

**Shipped in 3.3.2: File transfer.** A place of its own (after Tuning) moves files
between this computer and servers over SSH/SFTP, FileZilla style: saved SSH
connections of their own (agent, key file with an optional passphrase, or
password, kept in the credential store), host-key trust with fingerprints in
myflames' own known_hosts file (a different key for a trusted host is
refused), a right-click menu on each saved connection (Open, Edit…, Duplicate,
Test connection, Copy address, Delete…), two panes with breadcrumbs, filter,
sorting, Finder-style selection, a row menu with Reveal in Finder (Show in
File Explorer on Windows), folder transfers with conflicts, progress, Cancel
and Retry, and drag and drop from the Finder through a one-function desktop
preload.
Validated live against OpenSSH 10 in Docker (`scripts/ssh-lab.sh`: Python and
browser suites). Next: resuming an interrupted transfer from its last byte,
a Forget trusted key action, uploads and downloads on Windows (local file
handling with Windows handles), a bastion container in the lab for a live
ProxyJump check, local Delete (to the Trash), a File transfer badge in the
sidebar for active and failed transfers, reconnecting a failed connection on
the same click, and a Browse… button for the key file.

**Shipped in 3.3.2: Workbench-style Explain and calmer actions.** The Query
editor's Explain runs `EXPLAIN` (Table, Tree or JSON) in the tab's session and
shows the server's rows with Export, and Explore opens the visual plan only
when asked; Run analysis results stay in the editor. Maintenance finds tools
on open and has one Start button per task that checks first; Refresh all sits
in the view Refresh menu. Next for Workbench parity: a default schema picker,
editing rows in a query result, continue on error, open and save SQL files,
find and replace, and a result filter.

**Shipped: Import CSV.** The workspace loads a .csv, .tsv or .txt file into
an existing table or a new one created from the file, from the Query
editor's Schemas panel (a table's **Import CSV…**, a database's **Import CSV
into a new table…**) and from Server > Tables. The format is detected from
the file, every row is checked against the column types before anything is
sent (problems listed by line), rows go as batched INSERT statements by
default, and LOAD DATA LOCAL is offered only when the server already has
`local_infile` ON, from a checked copy myflames writes, never the original
file. A failure or Stop either keeps nothing (one rolled-back transaction)
or keeps the rows committed every N rows, and bad rows stop the import or
are skipped and reported. Every import is a reviewed and audited write, the
Audit log never stores row data, and a lost reply reads Outcome unknown and
is never sent again. Validated live on MySQL 8.4 and 9.7 and MariaDB 10.11
and 11.4 by `scripts/lab-csv-import.py` (29 scenarios per server through the
real API). Follow-ups: Truncate and Recreate options for an existing
table, a matching export, the Audit log's own "Import CSV" operation label,
live checks through SSH tunnels and on Windows, and lab runs on Percona
Server, MySQL 8.0 and MariaDB 11.5+ (whose TIMESTAMP reaches 2106).

The workspace includes the Query editor's persistent sessions, System, Light, Dark
and 14 named app-wide themes through Search (the Settings picker follows separately), Parameters (AWS RDS-style parameter group table, inline edits, batch review up to 25 changes, and Session handoff to the editor), Users and roles with
new grant scopes and batch review, and Database diagram with a Diagram | Mermaid view (`mermaid` 11.17.2), live metadata,
SQL/Mermaid imports and exports, editable JSON and SVG, and
pointer-anchored wheel and trackpad zoom with a stored speed setting. Diagram imports do not
execute SQL; save JSON to retain a layout. The live database picker and Rebuild action refresh tables, keys and relationships while retaining positions for tables that remain. Maintenance has native folder selection, tool-specific dump options, official download links and bounded release checks.

Top statement details now use the available width. Supported DML can prepare a SELECT projection for individual review before capture, with the original SQL retained. Optimize table and Instruments selection (up to 2,000 rows, 500-name batched `UPDATE` statements, consumer dependencies) provide optional operations through exact SQL confirmation. A view reads when opened on screen (once per connection, while Tables and Indexes keep their schema-size consent and Error log reads on open). Learn and standalone `myflames teach` lessons share the workspace's light and dark tokens, semantic `--svg-*` drawing palette and embedded lesson toolbar. Ordinary InnoDB free space remains informational; true storage capacity monitoring is still a separate gap.

Action feedback now covers Top statements, Error log, Query editor and Database
diagram, including focus retention, pending session operations, and cancellation
of a stalled diagram import. Browser regression scenarios cover delayed replies,
errors and missing replies; see the action-feedback suite in the UI checklist.
Cluster and ProxySQL keep pending reviewed changes visible under the toolbar
after Close, including while the selected member or server inspector is open.
Bulk Kill also resolves late policy refusals and failed policy reads after its
dialog closes, without reporting an unsent write as an unknown execution.
Query digest preserves product names in its footer and text export.
Retained tables remeasure refreshed rows when details close at the same window
width. ProxySQL reviewed changes invalidate cached and pending digest routing,
with fresh reads deferred until Query digests is visible.

Security boundaries now include launch bootstrap with cookie and origin proof,
isolated database clients, recipient TLS checks for saved clone credentials,
owner checks for ended editor sessions, one-use action reviews, bounded requests
and plans, and protected local storage. Unexpected-error logging redacts only
passwords supplied or used by the request, including owned sessions and jobs
and saved SSH sessions, and never retrieves additional saved credentials.
The CLI shares exact confirmation and
an unsent exit-2 contract. See [the developer contracts](docs/DEVELOPER_REFERENCE.md)
for limits and [the verification checklist](docs/UI_TESTING.md) for release gates.


## Shipped

- Backend review fixes: explicit TCP targeting, audited and faster bulk Kill with Group Replication protection (including truncated process-list command names), accurate slow-query notes and unknown counters, bounded session and lifecycle reads, version-aware error logs and analysis, editor flavor detection, and bounded update downloads with release-page fallback.
- Final review fixes: accepted Kill requests with an unavailable verification read report "Sent; could not verify" in results and audit; connection tests preserve MariaDB identity from the version comment.

- **3.1.0 (first 3.x release; 3.0.0 was never published)**: the macOS desktop
  app as the only way to run the workspace (browser launch deprecated); the
  **Tuning** place, a 0 to 100 scorecard of 19 checks in five weighted
  categories with Full analysis as its second tab; Server > Error log;
  Parameters with batch review; reviewed table data editing, SQL completion,
  Database diagram with a Mermaid view, Users and roles with every grant
  scope, Maintenance (upgrade check, dump, restore, clone) and Replication;
  and a broad correctness pass over plan parsing, MariaDB plans, write
  classification and the update downloader. See the [3.1.0 release notes](docs/release-notes/3.1.0.md).

- **Ideas from MySQL Shell and DBeaver**: find the query first (`top` from
  Performance Schema digests, `running` with the plan of a running statement),
  then explain or analyze a top statement in one step (`capture --digest`,
  the workspace's row actions and Explain top N),
  import MySQL Shell diagnostics bundles, a MySQL Shell plugin, upgrade-checker
  style rule controls (`--ignore`, `--list-rules`, docs links), and new
  evidence rules for row misestimates and statistics freshness, redundant
  indexes, and cold buffer pools. Saved connections can remember their
  password in the OS credential store or an encrypted local file
  (`--profile`, `myflames profiles`).
- **Write safety foundation** (`myflames/dbops.py`): every saved connection
  is Production (the default, asks before every write) or Development (asks
  only before risky writes), optionally read-only (refuses every write); one
  statement classifier (read, write, risky) for every write path and the
  SQL editor; a privilege hint helper over SHOW GRANTS for both
  engines; and a local audit trail of every write sent, refused or declined
  (`myflames audit`, `/api/audit/*`). Kill uses all of it. The workspace exposes connection types, read-only policy, and the Audit log in Settings.
- **Sessions and InnoDB status**: `myflames sessions` (`sessions-1.0`) lists
  every connection with its open InnoDB transaction, flags long-running
  statements, sessions idle in a transaction, and lock waits, and summarizes
  connections, states, users, hosts, databases, the oldest transaction and the
  history list length; it replaces `running`, now a deprecated alias.
  `myflames innodb` (`innodb-1.0`) parses SHOW ENGINE INNODB STATUS into
  sections with summaries, rule-of-thumb statuses and links, never raw unless
  asked. Both are workspace views (Processlist in the Workload place,
  replacing Running queries; InnoDB under Server > Overview).
- **Error log**: `myflames error-log` (`error-log-1.0`) and Server > Overview >
  Error log. MySQL reads `performance_schema.error_log` (8.0.22+), including
  rows the server reloaded from its previous run. MariaDB has no SQL access to
  its error log, so the file is read only when the server runs on this computer
  and its identity is verified; otherwise the view explains where to read it.
  Next: error log findings in Full analysis.
- **Locks**: `myflames locks` and the workspace Locks tab, a server-wide
  blocking tree over row and metadata lock waits with root blockers and
  idle-in-transaction blockers, who blocks a waiting DDL statement (exact, or
  likely blockers on MariaDB without the metadata lock instrument) and what
  queues behind it, row locks with plain-language modes, and the parsed latest
  deadlock, on MySQL and MariaDB with each engine's limits stated. It only
  reads, except **Kill** / `--kill ID`: one session, shown and
  confirmed first, re-checked before the KILL, and offered only when the
  account's grants allow it.

- **Query investigation workflow**: linked operator selection, focus/collapse,
  contextual Teach, local investigation bundles, structural comparisons, and a
  query laboratory with repeated live captures, cancellation, schema/index
  inspection, statement statistics, and optimizer traces. Shared `capture` and
  `explore` CLI commands. The UI uses a simplified mark derived from the project logo, stable logo URLs across rebuilds, and a neutral/blue design.

- The 3D view of the B+tree lesson moved to a separate project.
- **Local browser workspace**: `myflames ui` imports saved plans, displays four chart views and operator details, compares plans, and exports HTML/JSON. Session restore autosaves the open workspace (never passwords) and reopens it on the next launch; `--no-restore` starts one launch clean. The Learn section opens the interactive lessons with a view toolbar, family filter, grouped learning-path rows ("Step n of 16"), embedded lesson bar, light/dark tokens and downloads. React/TypeScript assets ship with the standard-library Python server.

- **Four views**: flame graph, bar chart, execution tree, and unified Visual Explain. (The treemap was removed: area made relative cost hard to compare, and the bar chart answers the same question more precisely.) Diagram and Workbench share one renderer with larger Venn join symbols, operation colors, row-volume arrows, and smooth mouse/trackpad navigation. Existing `diagram` commands remain compatible.
- **Source-verified advisor**: rules and `optimizer_switch` explanations checked line-by-line against MySQL/MariaDB source.
- **JSON sidecar + JSON-LD**: every report has a machine-readable sibling; agents never OCR an SVG.
- **Token-cheap digest + savings report**: `myflames digest` (with `--cost`, `--tokenizer {heuristic,claude,gpt}`, `--show-prompts`); an "Agent-ready" panel in every HTML report.
- **Agent/CI subcommands**: `diff` (plan comparison), `check` (CI gate with a `0/1/2` exit contract), `advise` (ranked warnings + suggestions with confidence).
- **MCP server** (deprecated 2026-11-06 with the CLI): `myflames-mcp` (`pip install myflames[mcp]`) exposing `analyze_plan`, `digest_plan`, `compare_plans`, `explain_optimizer_switch`, `explain_query`.
- **Published to PyPI**: `pip install myflames` (and `myflames[mcp]` / `myflames[tokens]` / `myflames[gpt]`) resolves; a GitHub Release auto-publishes via a Trusted Publisher workflow.
- **Honest agent default (the token thesis, kept)**: the MCP `analyze_plan` tool returns the token-cheap decision-grade sidecar by default (`detail="core"`: summary, warnings, suggestions, switches, plan tree), dropping the heavy `collected`/`query`/`teach_hooks` blocks; `detail="full"` restores the complete record. The `detail` gate lives on `build_sidecar` (single source of truth); the CLI `--sidecar` path and the `digest` path stay `full`. Removes the one place the agent surface contradicted the vision, prerequisite to broadcasting it.
- **One ranker, every projection**: the "fix first" decision is computed once, by `findings.build_findings` / `findings.primary_suggestion_index`. The HTML "Fix first" card and the sidecar `primary_action` both dereference it, so the human card and the ranked `advise` list can no longer disagree (medium correctly outranks low everywhere). A genuinely clean plan shows an explicit "No blocking issues found" card instead of a blank.
- **Advisor names the index that removes a filesort**: for a single-base-table `ORDER BY` on plain columns, myflames suggests `CREATE INDEX … (col1, col2 [DESC])` (direction-preserving) so MySQL reads rows already sorted, instead of only "grow the sort buffer." The parser threads the sort columns through (MySQL `sort_fields`, MariaDB `sort_key`); the rule bails to the generic hint on joins/aggregates/expression sort keys. Verified against MySQL/MariaDB source.
- **Uniform `--quiet/-q`**: the flag now behaves identically on `check`, `digest`, `advise`, and `compare` (was `check`-only): suppress stderr diagnostics, leave stdout data and the exit code untouched.
- **Attribution + credit on the compare report**: the before/after report now carries the "Made with myflames" link and the Brendan Gregg / Tanel Poder inspiration credit, matching the main HTML report.
- **`semijoin_firstmatch` teach lesson**: the flagship of the semijoin cluster (the `IN (subquery)` early-out).

## Next

- **Next release**: every Cluster action visible, disabled with the reason, the missing privilege and its GRANT, and MySQL Shell downloaded on demand. Connection groups: a Replication or Cluster read opened directly on a ProxySQL or Readyset MySQL port records the backend's identity for that saved connection (both proxies forward the identity query), so its group suggestions describe the backend; record no identity for proxy endpoints.
- **Workspace follow-ups**: richer optimizer-trace summaries, and a verified update channel for the signed desktop builds. Query capture, saved investigations, structural comparison, and contextual Teach are implemented.
  Broader SQL editing conveniences shipped: the Query editor is CodeMirror 6,
  with several cursors, immediate local and cached suggestions for the server's own keywords per release, background catalog refreshes,
  details on hover, problem warnings, per-tab undo history and a Query editor
  settings group.
  Import-dialog layout coverage includes open/error states and short windows;
  continue expanding interaction coverage as the workspace grows.
  Visual Explain zoom includes a live percentage, press feedback, and visible limits.
  The workspace audit covers every primary screen, all Teach lesson players,
  live Sakila capture, export/import, search states, and responsive breakpoints;
  see `docs/UI_TESTING.md` for remaining platform checks.

Distribution multiplies whatever is inside, and the inside is now honest (decision-grade agent default) and consistent (one ranker). So the remaining work is reach and depth.

1. **Wider distribution**: the "made with myflames" footer now ships on the reports (main + compare); what remains is external reach for the desktop app (awesome-lists and release announcements).
2. **CLI consistency**: shared server-write confirmation and the unsent exit-2 contract are implemented. The CLI is deprecated: keep them intact while it gets fixes only. (owned by `cli-ux`)
3. **Finish the semijoin cluster**: `semijoin_firstmatch` shipped as the flagship; `loosescan`, `materialization`, and a real `duplicate_weedout` (today a stub) remain, each taught as a contrast against the FirstMatch early-out. See [.claude/ALGORITHM_ROADMAP.md](.claude/ALGORITHM_ROADMAP.md). (owned by `teaching`)
4. **QA and release automation**: the parallel test runner, live CI checks that fail instead of skipping (MySQL 8.4 and MariaDB 11.4), the fast pre-handback check, CI jobs for the Windows installer and the unsigned macOS package, a stricter release verification record and the staged macOS release shipped; what remains is the workspace build and its browser suites in CI, machine-captured layout evidence, the release controller, evidence receipts for the release verification record, a nightly live matrix across the GA versions, Windows lab automation for upgrades and Windows 11, and the editor-settings and preferences smokes on Windows.

## Ideas from open source database tools (October 2026)

A review of how well-regarded open source tools present the same tasks, read
from their documentation, screenshots and issue discussions only. No code was
read or copied; projects under the GPL or AGPL (MySQL Workbench, Beekeeper
Studio, DbGate, HeidiSQL, phpMyAdmin, PMM, Percona Toolkit, innotop) were
observed through their documentation alone. myflames implements its own
version of any idea it takes.

Taken in October 2026: Source and Target with side-anchored statuses and a
sync script in Schema versions (DBeaver, Bytebase, Liquibase); a difference
shown over the whole view with both definitions side by side; a checkbox per
difference that rebuilds the sync script, with objects only in the target left
out until chosen and the objects a change needs named (DBeaver's drop option,
Skeema's `allow-unsafe`, Atlas diff policies); Checks for a saved version and
`myflames schema lint` (FLOAT for money, utf8mb3, MyISAM, zero dates, reserved
words, foreign keys without an index or parent key, missing definers) and a
destructive or data-dependent label on each sync change (Skeema lint, Atlas
migrate lint, Bytebase SQL review); whether each ALTER TABLE will run INSTANT,
INPLACE (with or without a rebuild) or COPY and whether writes continue,
predicted from source-checked rules and never by running it, in the Query
editor's ALTER review, `myflames sql` and, as a Rebuilds table label and an
`-- ALGORITHM:` comment, in the sync script (the reason gh-ost and
pt-online-schema-change exist); a DDL progress meter with the stage,
percentage and time left on Processlist, `myflames sessions` and the Query
editor's own ALTER, read-only and only while on screen (gh-ost and
pt-online-schema-change); parameters compared between two connections or
against a saved snapshot, and accounts and grants compared with the grants
exportable as SQL, on Source and Target screens like Schema versions
(pt-config-diff, pt-show-grants); Query digest's named source and share of
the server's total time, a last line for the statements outside the list,
notes shown only when they apply, a New badge from first seen, CPU time where
MySQL has `SUM_CPU_TIME`, and P95, P99, P99.9 with a latency histogram from
`events_statements_histogram_by_digest`, and a Tables section with the
size and indexes of the tables a statement names (PMM Query Analytics, the
pt-query-digest profile, PgHero, Datadog); a form for the values of a digest's
`?` markers, saved queries in folders, sum, average and count of the selected
cells, and one row as a key and value panel with JSON laid out (DBeaver bind
variables and value panel, Sequel Ace favorites, Beekeeper Studio); a Stats
view with time per table and per operator type, the total of one operator
across every place it appears, and literal values hidden when a plan is
exported to share (PEV2, speedscope's Sandwich view); live charts while Health
is on screen and a capture of the processlist, InnoDB status and locks into an
investigation when a condition trips, opt-in and only while the screen is open
(Workbench's Performance Dashboard, phpMyAdmin's status monitor, pt-stalk);
New connection in the connection switcher and a pasted `mysql://` URL split
into fields (DBeaver, Beekeeper Studio); the connection type as a strip along
the window's top edge and a band on every write sheet (DBeaver connection
types); SSH tunnels from `~/.ssh/config` with the user's own keys and agent
(Beekeeper Studio); a name defaulting to `user@host` with duplicates refused
(phpMyAdmin, DBeaver); a database list after a successful Test connection
(Sequel Ace); choices filled from the server instead of typed names (Sequel
Ace, DBeaver); a full screen lesson stage that fits the window (reveal.js,
Algorithm Visualizer); and, for every lesson, guided steps with a simplified
code panel that follows the step, a short quiz at the end and a free Explore
mode with the lesson's inputs (VisuAlgo, Algorithm Visualizer).

Next, roughly in order of value:

1. **Schema versions**: a drift check that compares the database now with its
   newest saved version from the connection picker (Bytebase drift
   detection).
2. **Connections**: a search box and recent connections first in the picker;
   groups and pinned favorites (DBeaver folders, Sequel Ace favorites);
   plain-language TLS mode names with the `ssl-mode` value beside them
   (Beekeeper Studio); a failed socket path explained with the usual
   locations (Sequel Ace); Test connection reporting TLS in use and the
   privilege verdict, not only the version.
3. **Query digest**: choose the main measure and the columns from the table
   header (PMM); group by schema, user or host (PMM); trends only once
   myflames samples digests itself.
4. **Plans**: a differential flame graph colored by the change per operator,
   with the delta also in text (FlameGraph's difffolded, the Firefox Profiler
   compare view); a match count and a breadcrumb for the zoomed frame in
   search (speedscope); selecting an operator from a finding and the findings
   from an operator (pgMustard, PEV2).
5. **Learn**: Space to play or pause and the arrow keys to step,
   with a shortcuts overlay (VisuAlgo, reveal.js); lesson parameters the
   learner can drag on the drawing, beyond Explore's inputs (explorable
   explanations).

Not taken, because they write to the server or need an agent on it, against
myflames' read-first, local design: pt-table-checksum (checksum rows through
replication), pt-heartbeat (a heartbeat table), Orchestrator's drag to move
replicas, and PMM's agents and long-term metric storage. Processlist already
refreshes automatically, and Schema compare already swaps its sides.

## Ideas from DBeaver and MySQL Workbench (November 2026)

A comparison with DBeaver Community 26.2.4 (Apache-2.0) and MySQL Workbench
8.0.47 and 26.10 (GPL-2.0), read from their documentation, release notes,
issues and official screenshots only. No competitor code was read; myflames
builds its own version of any idea it takes, starting from the user's job
rather than copying the design.

The landscape moved in 2026. [Oracle's September 10, 2026 announcement of MySQL Workbench 26](https://blogs.oracle.com/mysql/introducing-mysql-workbench-26)
says Workbench 8.0 is no longer maintained. In the reviewed Workbench 26.10
announcement and release notes, Workbench 26 is an Electron rewrite on MySQL
Shell that lists support for MySQL 8.4 and later and does not list MariaDB
connections or EER modeling. In the reviewed DBeaver Community 26.2.4
documentation, the [Lock Manager](https://dbeaver.com/docs/dbeaver/Lock-Manager/)
page does not list MySQL or MariaDB and the [Query Execution Plan](https://dbeaver.com/docs/dbeaver/Query-Execution-Plan/)
page describes estimated `EXPLAIN` plans rather than `EXPLAIN ANALYZE` operator
timings. myflames covers MySQL 5.7 to 26.x, MariaDB 10.11+ and Percona Server in
one tool.

Taken in 3.3.3:

- Processlist shows who a session waits on and how many sessions it blocks, in
  the Lock / Trx column, with root blockers first under the Locked filter, and
  the Root blocker pill first in its cell. A session's inspector loads recent
  statements; the Kill sheet keeps the mode choice directly below the statement
  to send and explains its effect on the transaction and blocked sessions.
- The Query editor reports what the server did after a run: rows examined,
  returned and changed, scans, joins without an index and temporary tables on
  disk per statement from the server's own statement history, and an open
  transaction shows its age, changed rows
  and the sessions waiting on its InnoDB locks.
- Results can be filtered in place, with column value chips, and a result can
  be pinned and compared against a later one, all without running the query
  again.
- Find and replace in the Query editor (`⌘F`, `⌥⌘F` / `Ctrl+H`) with Match case,
  Whole word and Regular expression, up to 1,000 highlighted marks and 100,000
  counted nonempty matches while replacements remain literal text. Regex search
  runs in a worker with a 250 ms budget; Replace all uses one editor replacement.
  Toolbar Find buttons and Editing actions expose commands with their shortcuts,
  including Toggle Tab moving focus. The menu closes when focus leaves or a
  palette command opens an editor field.
- Open and save `.sql` and `.txt` files in the Query editor (`⌘O`, `⌘S`,
  `⇧⌘S`) through native file dialogs with an unsaved-changes prompt before
  closing. Save refuses symbolic-link targets and changed folders; an appended
  `.sql` never overwrites an existing file, and an expired binding opens Save as
  in the same Save operation. Cancelled or failed closes keep unsaved edits.
  **On error: Stop / Continue** counts actual outcomes for full-tab runs and is
  bound into write review, with transaction rollback explained beside it.
  **Database** keeps None through restore and applies it to the next session;
  another connection's session refuses a change.
- Back and Forward across places, Server and Workload views, query tabs and
  plans (`⌘[` / `⌘]`, `Alt+Left` / `Alt+Right`, and a **Back to …** chip after
  following a cross-link, without switching the connection in use), **Recent**
  destinations and debounced schema object search in `⌘K` on the connection in
  use (`/api/live/object-search`), and **Routines**, **Triggers** and **Events**
  folders under each schema in the Query editor's Schemas panel. Client XML
  reads preserve exact object names containing XML-forbidden control characters.
- One shared statement inspector across Workload > Top statements and Query
  digest (Statement, Latency, Rows, Flags, Suggested index, Actions). Suggested
  indexes read only on **Read suggestion** (planning may evaluate expressions),
  reuse a fresh result on reopening and offer **Read again**. After the exact
  suggested index succeeds, **Measure the statement again** in that Query editor
  tab asks before one Run analysis, with before-and-after measurements and
  **Compare plans** when an earlier matching capture remains in memory. Query
  digest's Slow log table source reads Tables metadata when the statement opens.
- A Memory view (Workload > Resources) shows the server's tracked allocations
  by category, session and account in binary units, with the exact bytes beside each
  value in the inspector, growth over a sampling window and row-specific status pills.
  General rules live once in the notes; the view opens on By session when no
  categories were collected but sessions were. Sum of highs and Share (%) have
  their full labels in tooltips; missing highs remain explicitly uncollected.
- Health and Query digest keep baselines: save the reading on screen on this
  computer, then compare a later reading against it, tied to the server's
  identity.
- Parameters and Users and roles show the latest change recorded in the local
  Audit log in the object's inspector, with readable operation names, the local
  storage hint, boxed statements with Copy and the exact record one click away.
- Plans mark the eligible operators where the optimizer's row estimate was 10x
  or more off the measured rows (at least 1,000 estimated or actual rows across
  loops, skipping overestimates under early-stop ancestors and on MariaDB), in
  the charts that render them, with the table's statistics evidence and the
  `ANALYZE TABLE` statement to copy when the operator's table maps unambiguously
  to a captured base table. MariaDB compares only eligible index lookups and
  only underestimates.
- Home's Connections show the last known facts of each server (product,
  version, replication or cluster role, read-only and Performance Schema
  state), refreshed on demand, and can import connections from MySQL Workbench
  or DBeaver without passwords. The table calls its default-database column
  Database (the form keeps Default database), prioritizes product and version
  over the stale-time hint, and sizes default columns for 1440 px. The import
  sheet has a wider preview and no empty error alert.
- Health refreshes itself while it is visible; Auto-refresh defaults to While
  visible instead of waiting to be turned on, waiting one full sampling
  interval after each completed read before starting the next one.

Next, from the same comparison: Unix socket, TLS client certificate and init
command connections; object editors for routines, triggers, events and views,
and a table designer, every change through the ALTER review; design by diff
against a saved schema version; table copy through MySQL Shell utilities with
verification; XLSX and whole-table export; data compare; and a Linux build with
auto-update.

Not taken: other engines and migration from other vendors (myflames is the
MySQL family), notebooks, plugins and scripting, mock data, the
Enterprise-only tools (Enterprise Backup, Audit Inspector, Firewall), an Intel
Mac build, and a bundled LLM (the standing non-goal). Not adopted as
presentation: icon-only toolbars, deep object trees, multi-step wizards,
whole-window connection tints, and gauges without verdicts.

## Performance workspace: proposed next views

Shipped: readable durations across Replication lag tables, signals, summary, tile and topology, and the Query editor ALTER review transaction age. Processlist inspector and Locks summary facts retain exact seconds on hover; duration tables keep numeric sorting. Settings and progress counters retain their units.

Candidates for the workspace's **Server** place, in suggested order. Each is read-only, works on MySQL 8.4+/9.x and MariaDB 10.11+ (with engine notes), lives in the desktop app only (the CLI is deprecated, so new views get no CLI equivalent), and links back to plans where it can.

**Shipped: Percona Server for MySQL.** Percona Server 8.0 and 8.4 and Percona XtraDB Cluster are named by their product everywhere while MySQL rules apply, and the views read what Percona adds when the server reports it: user statistics in Indexes and Tables, the thread pool in Health, slow log sampling, and Percona variables marked in Parameters. Checked live on the GA matrix's Percona Server 8.0.46-37 and 8.4.11-11 (with a replica) and on PXC 8.4.11-11.1. Next: Percona's own lifecycle dates for version support, its audit log (`audit_log` plugin on 8.0, `audit_log_filter` on 8.4) in Security basics once installed in the matrix, and Group Replication peers' product.

**Shipped: VillageSQL.** VillageSQL 0.0.8+ is named with its MySQL 8.4, Percona Server 8.4 or MySQL 9.7 base, using MySQL rules and retaining Percona diagnostics on the Percona codebase. Parameters marks VillageSQL variables and links to its documentation; Users and roles includes EXTENSION_ADMIN. Plans recognize released 0.0.8 custom-index distance scans and main (0.0.9-dev) KNN scans in both JSON formats, with requested K separate from measured rows, 128-character query-point previews and no assumed search complexity. Server > Setup > Extensions reads installed versions, registrations, protocols, variables, dependencies and pending updates; exports require the active connection's report. Indexes keeps custom indexes under No data because Performance Schema does not count their reads. Automatic reads exclude the internal villagesql schema only on VillageSQL, keeping a user database with that name visible on other products. Dumps use mysqldump; Shell dumps are refused because Shell cannot dump custom types. Upgrade targets are withheld in favor of VillageSQL's own 0.0.x releases. The GA matrix includes all three codebases with native AIO disabled. Next: custom types in Table structure, Database diagram, Export as SQL and Query editor completion; Install, Uninstall and Update extension actions; extension awareness in replication, compare, clone, restore and upgrade. INSTALL EXTENSION is not replicated, CLONE checks extensions, and VillageSQL 0.0.8 refuses protocol-4 extensions, so existing operation checks do not establish extension compatibility.

**Shipped: Server health.** The **Health** tab (first on Server) and `myflames health` report deltas and rates over a sampling window from two `SHOW GLOBAL STATUS` samples, with rule-of-thumb statuses, `health-1.0` JSON, and `--fail-on` for CI and cron. No Performance Schema is required. Diagnostics come first: whether the buffer pool is full or warming (and the bytes read from disk per second), whether the redo log fits the write rate, the table, definition, thread, and binary log caches, open files, full scans, temporary tables, and sorts, each with its rule, verdict, why, and settings. Its claims passed a `mysql-correctness-reviewer` review and were checked live on MySQL 8.4, 9.7, and 26.7 and MariaDB 11.4 and 13.0.

**Shipped: Wait events, Index health, I/O hot spots, and Parameters (`config`).** The **Waits** and **I/O** views in the Workload place and **Indexes** and **Parameters** on Server, along with `myflames waits`, `indexes`, `io`, and `config` (`waits-1.0`, `indexes-1.0`, `io-1.0`, `config-1.0` with `parameters-1.0` in `/api/live/config`), read raw Performance Schema and information_schema tables, never the sys views, and never truncate or change instruments. Waits ranks wait events over a window without adding classes up and lists the classes that are off with the statements to turn them on. Indexes lists unused indexes (PRIMARY and UNIQUE excluded on both engines, foreign-key indexes kept; partitioned or unknown candidate tables under No data with DROP and visibility SQL withheld), redundant indexes with the advisor's rules, and tables read mostly by full scans, with a MariaDB `userstat` fallback. I/O shows tables, files, and file kinds over a window and since start, linked to Index health and Top statements. CLI `config` checks a short list of settings with engine defaults, sources, statuses, and caveats, and `--fail-on` for CI; the workspace **Parameters** view adds a full parameter group table (`myflames/parameters.py`, 817-variable `myflames/mysql_sysvars.py` catalog) with inline edits and batch review. The cost of each read is documented: per-table and per-index reads run only on request, scoped to a schema, and `INNODB_BUFFER_PAGE` is never read. Their claims passed a `mysql-correctness-reviewer` review and were checked live on MySQL 8.4, 9.7, and 26.7 and MariaDB 11.4 and 13.0, with Performance Schema on and off.

**Shipped: Table health (missing primary keys and fragmentation).** The **Tables** tab (after Indexes on Server) and `myflames tables` (`schema-1.0`) list tables without a primary key, telling apart a unique key on NOT NULL columns that InnoDB uses as the clustered index from the hidden 6-byte row ID, and counting MySQL's generated invisible primary key as a key. They show `DATA_FREE` as Fragmentation (Reclaimable bytes and a percentage), with the system and general tablespaces listed apart, and offer rebuild statements for DBAs choosing tables to `OPTIMIZE`; the amount alone still raises no health warning. Capacity and filesystem headroom remain unmeasured. Key changes remain statements to review; the optional Optimize action opens exact SQL for confirmation before execution. `--fresh` reads MySQL statistics past the `information_schema_stats_expiry` cache for myflames' own connection only. A shared database picker (all user databases by default) replaces the single schema field in Indexes, which reads every user database by default only up to 2,000 tables. Claims were checked against the server source by the `mysql-correctness-reviewer` and live on MySQL 8.4 and 26.7 and MariaDB 11.4 and 13.0, including fresh versus cached statistics.

Possible follow-ups: per-partition free space from `information_schema.PARTITIONS`, MyISAM and Aria free space (`DATA_FREE` there is deleted-row space in the data file), and a link from a plan's table to its Tables row.

**Shipped: Performance Schema instruments guide.** The **Instruments** tab (under Server > Setup) and `myflames instruments` (`instruments-1.0`, including `instruments[]`) show which instruments and consumers are on, which myflames views they light up, what each costs (rule of thumb), and the runtime SQL and my.cnf lines to change them, with presets (Minimal for myflames, Lock troubleshooting, Wait analysis, Back to defaults) and interactive tabs (Features, Instruments, Consumers, Actors and objects). Collection only reads the setup tables (and reads on open in the workspace). The workspace can select up to 2,000 instruments or consumers and apply batched runtime `UPDATE` statements after exact review and confirmation; the CLI continues to generate statements without executing them. The other Server tabs link their "instrument is off" notes to its rows. Presets and restores were run live on MySQL 8.4, 9.7, and 26.7 and MariaDB 11.4 and 13.0, and its claims passed a `mysql-correctness-reviewer` review.

**Shipped: Server place redesign.** The flat Server tabs became grouped sub-navigation across Server (Overview, Contention, Schema, Setup, Security) and Workload (Queries, Resources), alongside the standalone Replication and Tuning places, with status dots and counts from data already loaded, and every view now has the same anatomy: a toolbar with Refresh, one summary line with an "N notes" button, a sortable table or one-line rows, and a resizable inspector for the selected row (a bottom sheet on phones). Explanations moved behind ⓘ popovers and into the inspector, readiness card grids became one-sentence prerequisite gates, and Instruments starts with Easy setup and a one-line checklist. Processlist (Sessions) replaced Running queries in Workload and InnoDB joined Server > Overview. The patterns follow Apple's Activity Monitor, System Settings, and the Finder inspector, and the Workbench and DBeaver behaviors verified in their source. At 1440 by 900 the views show 0 to 2 explanatory paragraphs instead of 2 to 13, and no cards instead of up to 40.

Possible follow-ups: per-table buffer pool usage as an explicit opt-in (MySQL `INNODB_CACHED_INDEXES` is cheap; `INNODB_BUFFER_PAGE` scans the whole pool), and links from a plan's table to its I/O and index rows.

**Shipped (backend): Full analysis report and workload attribution.** `myflames report` and `POST /api/live/report` (`report-1.0`) run every Server view once on one connection (at most three at a time, windowed views first) and compose ranked findings with their numbers, rule, why, caveat and a suggestion that is never applied, one "look at first" pick, and sections from memory to Performance Schema coverage, exported as text, JSON, Markdown, static HTML or a token-cheap digest, with `--fail-on` for CI. New read-only checks cover replication status on a replica, accounts without a password, anonymous accounts, `root` from any host, the MariaDB query cache and binary log expiry. `myflames top --order full_join|scan|no_index` and `--table SCHEMA.TABLE` link Health's joins without an index and Indexes' full scans to the statement digests behind them, every table match labeled "text match, not proof". MySQLTuner served as a checklist only. Recorded live on MySQL 8.4 (a replica), MySQL 8.0 (as root and as a limited account) and MariaDB 11.4 (Performance Schema on and off). The workspace Tuning place (Scorecard and Full analysis tabs), Refresh all, and statement links are implemented. Galera configuration checks now name settings in Cluster and the Full analysis. Remaining families listed as not checked: the MyISAM key cache and Aria page cache, and a total memory budget shown as an upper bound.

**Shipped (CLI and API): Upgrade check, dump, restore and clone.** `myflames upgrade-check`, `dump`, `restore` and `clone` and `POST /api/lifecycle/*` run MySQL Shell, `mysqldump`, `mariadb-dump` and the `mysql` client from the machine running myflames (passwords in a removed 0600 option file, CLONE's on stdin), with a plan and exact commands shown before a confirmation (typed target for restore and clone), the connection's write policy, progress, cancel of the process group and the server session, verification (manifest checksums, exact row counts, `clone_status` tied to this clone, the GTID set) and an audit record per attempt. Without MySQL Shell the upgrade check is a labeled partial subset whose reserved-word list matches `information_schema.KEYWORDS` read live on MySQL 8.0, 8.4 and 9.7. Validated live on MySQL 8.0.46, 8.4.11 and 9.7.2 (dump and restore both ways, a DATA DIRECTORY clone, in-place clones through the restart, cancel mid-copy) and MariaDB 11.4 (guidance paths). The workspace screen shipped too: Server > Setup > Maintenance (Tools, Upgrade check, Dump, Restore, Clone) with read-only preflights, confirmation sheets with the exact commands, job progress and Cancel, and `POST /api/lifecycle/jobs` so a reload or a lost Start reply finds a job instead of starting it twice. Next: wiring MariaDB `mariadb-backup` (backend exists; it needs the server host's files), and a live MariaDB dump and restore run with MariaDB client tools installed.

**Shipped (CLI and API): Replication.** `myflames replication` and `POST /api/live/replication` (`replication-1.0`) list every channel (MySQL) or connection (MariaDB) with thread states, errors, positions or GTIDs and lag with its caveats (NULL and 0 semantics, SQL_Delay, worker commit timestamps, heartbeat and last queued transaction), read by column name; Group Replication's own channels are left out and named in `group_replication_channels`, so a group member with no asynchronous channel is not a replica (the workspace says **Not a replica** and points to Cluster, never Unknown). `myflames replication skip` and `POST /api/live/replication/skip` skip the one failed transaction (an empty GTID transaction on MySQL when it has a GTID, the skip counter for anonymous transactions, AGAT channels and MariaDB) after a confirmation, with a re-read right before sending, a check of the relay log that the counter passes the failed transaction, and a read after that shows whether it was passed. `myflames replication skip-loop` and `/api/live/replication/skip-loop/start|status|stop` skip chosen error codes until stopped, bounded by a cap and an optional duration, and stop on any other condition; loops are keyed by connection identity and never resume. Every attempt is audited. Validated live on MySQL 8.4 (GTID on, file and position, two channels), MySQL 8.0 and MariaDB 11.4 (named and default connections, parallel replication over two domains). The workspace place shipped too: Replication (a standalone sidebar place) with the channel table and inspector, the skip and skip-loop confirmation sheets, and the loop's line with Stop above every Server view; loops are matched by the connection's endpoint, so a change of type or read-only keeps their Stop. Each source's engine and version comes from the relay log, else a saved connection to the source opened at most once per run until it is edited (one read at a time, at most 1,024 attempts per run, and for a loopback source only when the replica is on this computer). Next: replay fixtures from MySQL 9.x and MariaDB 10.11 replicas.

**Shipped: Cluster.** A place of its own after Replication, `myflames cluster`, `POST /api/live/cluster` and the MCP tool `cluster_status` (`cluster-1.0`) show the MariaDB Galera Cluster, Percona XtraDB Cluster, MySQL InnoDB Cluster or Group Replication cluster the connection belongs to: members with state and role as the connected server sees them (a single Galera connection exposes only its own state; Group connections now read saved peers on their own connections), quorum and tolerated failures, flow control and queues, and, from InnoDB Cluster metadata, members missing from the group, read replicas and routers, with `--fail-on` for CI. The Full analysis's Galera check reuses `cluster.py`'s rules. Claims were checked against mariadb-server, mysql-server and mysql-shell source and live on MariaDB 11.8 Galera, Percona XtraDB Cluster 8.4 and a MySQL 8.4 InnoDB Cluster (healthy, a donor, a node down, an isolated node, a member stopped, a member unreachable). Reviewed changes shipped in the place too, under db-operations: Make primary, Stop and Start Group Replication on the connected member, plain Group Replication mode switches, and MariaDB Galera desync, resync and pc.bootstrap (checked against the same sources; desync and resync and Stop and Start Group Replication run live on the lab clusters). InnoDB Cluster mode switches and incremental-only member rejoin through MySQL Shell shipped in 3.4.2, along with the InnoDB ClusterSet view (clusters, primary, invalidated clusters and the clusterset_replication channel) and reviewed ClusterSet changes through MySQL Shell (setPrimaryCluster, forcePrimaryCluster and rejoinCluster, and setPrimaryInstance in a replica cluster). Contributed by Acácio Lima Rocha ([@acaciolr](https://github.com/acaciolr)) in [#31](https://github.com/vgrippa/myflames/pull/31). ClusterSet reads now verify routes through saved Group connection members (using consistent repeatable-read metadata snapshots, including when connected to an InnoDB Cluster read replica through its replicated metadata copy), follow secondaries to their primary within the read budget, preserve partial evidence and replicated-copy warnings (cleared only on the primary cluster's ONLINE primary with quorum), judge **Writes fenced** by MySQL Shell's rule (`super_read_only` on and `mysql_disable_super_read_only_if_primary` disabled, marking the ClusterSet **Unavailable**), detect misconfigured primary and replica `clusterset_replication` channels, and project stored Router routing choices with MySQL Shell's Router names. Shipped: the zoomable ClusterSet map leading with the ClusterSet (zooming into a cluster via its saved group route with `Using <server> from group <group>.` in the top bar or a metadata-only view, returning to Topology via **Zoom out** / `⌘↑` / `Ctrl+↑`), pre-review setup sheets (dissolve vs keep running with force only for dissolving an unreachable cluster, replica creation with target/name/Clone or Incremental, routing options by cluster name, unreachable-replica invalidation on switchover/failover, and force on dissolve when a cluster is unreachable), the ClusterSet action catalog (fencing unknown blocks mutations except dissolve and confirmed failover; failover requires connection-level `2002`/`2003`/`2005` unreachability for every primary member; TLS `VERIFY_IDENTITY`/`REQUIRED` and SSH tunnels stay disabled for MySQL Shell; **Check with MySQL Shell** is read-only and permitted on Read-only connections), reviewed Shell execution showing the **Identity check** script (route UUID, ClusterSet status facts, metadata address, `view_id`, and in-script target UUID probe for replica creation) and binding routing configuration, Clone 60-minute no-output / 24-hour overall limits with app-quit supervision, live MySQL Shell progress output, 1 MiB capped retained Shell output with truncation notices across all Shell actions, **Check with MySQL Shell** status summary, and collapsible **SQL verification** per-server facts through saved group routes (with post-start Shell errors reported as unknown or partial). Member rejoin can establish the required OK status from complete SQL evidence on the local ClusterSet primary, while replicas still require the complete global status. Live proof is recorded separately in the ClusterSet lab logs. Next: ClusterSet replication lag, and read replica states read from each instance when viewed from a group member.

**Shipped: Galera integration.** Group connections read saved Galera and PXC nodes for per-node state, queues, flow control, versions and cross-node findings. Cluster open and Refresh also measure a health window on the connected node, with current flow control, conflicts, rates and an incremental-transfer estimate from the write-set cache. Configuration findings name their setting in Cluster and the Full analysis. PXC now has reviewed Desync, Resync, Bootstrap, Start maintenance and End maintenance. Bootstrap compares saved peers during review and before sending; Resync explains Joined while the queue catches up. The Group-only Recovery advisor combines SQL, provider files and recovered positions, ranks the complete inventory, and offers Show commands by default or Run over SSH after typed review. Node access links SSH per node; Settings > Clusters > Host commands chooses the mode. PXC 5.7 (Galera 3) actions are checked on the server side only.

**Later (Galera):**

- Galera Cluster for MySQL actions once checked against Codership 8.x sources. The read-only view remains available and actions stay listed disabled.
- A health window for every node in a Group connection.
- A Galera events timeline.
- Run-mode proof on systemd hosts, including normal starts and packaged bootstrap transitions.

Cluster action safety: SQL and MySQL Shell check the reviewed identity inside the sending session, with the Galera node UUID included. Group Rejoin uses the active ONLINE member with quorum; remote Galera desync/resync eligibility is checked on the target during Review. Suggested schema GRANTs use account, grants and partial_revokes from one verified login.

ProxySQL correctness fixes: unread routing variables leave affected digests Not judged, hexadecimal digest filters accept either letter case, and digest selection and rule links preserve names containing separators. Reviewed Cluster and ProxySQL actions discard completed sheets after a connection switch while retaining the Audit log record.

**Shipped: ProxySQL.** A place of its own after Cluster and `POST /api/live/proxysql` (`proxysql-1.0`) read ProxySQL's Admin interface (2.x and 3.x): backends as ProxySQL runs them with their connection pool and configuration row, hostgroups and the Galera, Group Replication, replication and Aurora monitors that manage them, query rules with hits and the top digests, plus the differences between memory, runtime and disk. Reviewed changes set a server's status, weight or hostgroup, or a rule's active flag, edit memory and load it to runtime in one unit; saving to disk is its own reviewed step. Checked against the ProxySQL source and live on ProxySQL 3.0.11 in front of the MariaDB Galera and MySQL InnoDB Cluster lab. Query digests (`POST /api/live/proxysql/digests`, `proxysql-digests-1.0`) orders the digests (slowest, most time, most frequent, highest rate, most rows sent), lists the top 10 to 100 and filters them, bounded in Admin, and the rules are cross checked with the digests: where the active rules send each digest, evaluated here, next to the hostgroup it ran on, with mismatches flagged, and the digests each rule applies to. Reviewed changes show their progress and result in the review sheet (`/api/live/action/progress`). Next: `mysql_users` (read-only first), `stats_mysql_processlist`, digest resets, a ProxySQL Cluster view (`proxysql_servers`, checksums), live checks on 2.x (the digest columns differ before 2.0.7), a CLI command and an MCP tool.

**Shipped (backend, CLI and API): Privilege awareness and Users and roles.** `myflames privileges` and `POST /api/live/privileges` (`privileges-1.0`) answer, for every myflames action key, whether the connected account may run it: allowed, denied (only from a missing global or dynamic privilege) or not verified (object privileges, MariaDB SUPER after 10.11, role graphs), with the missing privileges named, so the UI can grey an action with its reason and leave unverifiable ones enabled. `myflames accounts` and `POST /api/accounts/list|read|plan|apply` list users and roles without password hashes and create, drop, rename, lock, unlock, expire, set passwords, grant and revoke at every level and manage roles and default roles, with the exact statements, a confirmation, a re-read that refuses when the account changed, statements on stdin, a before and after diff, the typed-name guards (protected accounts, self-lockout), and an audit record per statement. Verified live on MySQL 8.0, 8.4, 9.7 and MariaDB 10.11, 11.4 (including the MariaDB binary log on the three-step create and with simple_password_check). The Users and roles view, scope-aware grant matrix, batch review, and shared privilege gates are implemented. The matrix includes all source-defined scopes, anonymous proxy accounts, MariaDB packages/package bodies, and MySQL 9.2+ MLE libraries, with per-privilege dynamic grant options and role admin/default controls. Follow-ups include copying an account, resource-limit and password-policy editors, and folding `replication.py`'s and `variables.py`'s own privilege texts into `privileges.requirements`.

## Deferred / non-goals

- **No LLM bundled into the package.** myflames is the deterministic, source-grounded tool an agent *calls*; it does not become the agent. (Exact token counting uses Anthropic's `count_tokens`, or tiktoken for GPT, only as optional extras.)
- **No splitting into multiple packages/repos.** Optional extras are the dependency boundary.

## September 2026 review

The September 2026 project review adds current-MySQL corpus checks
and fixes connection escaping, advisor evidence, renderer output, comparison
matching, and teaching controls. Follow-up work remains for broader SQL metadata recognition and
complexity models for ordered/multidimensional aggregates.

### Workspace refinement, October 2026

Successful Kill feedback in Locks, Processlist and Kill sessions uses **Done.** followed by the server's message. Single Kill checks for prepared XA transactions that survive a disconnected session, compares transaction ids when available, allows Kill connection during statement rollback, and reports rollback progress as approximate changes left to undo. Every fresh report reconciles the note and keeps the current filters; hidden waiters and failed XA survival checks remain uncertain, and Waiting DDL blockers share the transaction-aware Kill default.

Implemented shared action feedback for Processlist Kill, Parameters change/reset and batch apply, and Replication preflight, skip, loop start and Stop. Slow write sheets can close while their progress and outcomes remain in the view; reads expose Stop, Try again and their completion time. Delayed-reply browser scenarios are in the action-feedback harness, including preflight button stability, Cancel focus on review opening and return to the initiating control on dismissal.

Shipped: Query digest and Database diagram are places of their own in the SQL workspace group (Query editor, Query digest, Database diagram, Plans); the Query editor has no digest tab and Server's Schema group lists Indexes and Tables. Top statements and Error log read when opened on screen, like every other view. Processlist rows have a context menu with Copy query, Kill query… and Kill connection…, which open the reviewed single Kill sheet and show its progress and answer. Replication reads Not a replica for a server with no asynchronous channel, and its sidebar item is greyed like Cluster's.

Implemented Home version information and workflow shortcuts, grouped SQL navigation, a white app mark with saturated flames, the Database diagram Diagram | Mermaid view (`mermaid` 11.17.2) and Mermaid export/import fixes, all-section Refresh all, the Parameters view (`parameters-1.0` and the 817-variable `mysql_sysvars.py` catalog) replacing Configuration, interactive Instruments selection, and the Learn workspace restyle with light and dark tokens and `--svg-*` drawing colors. **Check for updates** in Home's version footer and About myflames asks GitHub only when clicked and shows Up to date, the newer version with **Download…** (which saves the release file to Downloads and never installs it), or why it could not check. The outcome and its time are kept in the workspace store (`app-update-status-1.0`), and a result older than 24 hours reads as the last result; until a check, the version reads Not checked yet. Automatic update checks and a verified in-place update channel (the badge beside the logo, **Update** staging the checked release file, and **Restart to update** or the next quit installing it) shipped after this note; a Linux build with auto-update remains future work.

Implemented complete scoped Tables and Indexes inventories, pagination and CSV/HTML/PDF exports. A reusable-space filter is available for known file-per-table allocations. Per-index fragmentation measurement remains unavailable from these metadata sources.

Parameters uses **Review and apply** for batch edits (up to 25 changes), **Stage value for review** in the inspector to stage one value for that review, and **Change this parameter…** in the inspector for single-parameter modes. Permission details appear inside the review dialog; the buttons do not show an Unverified badge. Existing confirmation and privilege checks still apply.

**Shipped: Parameters documentation links and a calmer Dump form.** The Parameters inspector is one compact section with a Documentation link per variable (MySQL Reference Manual by server version, MariaDB documentation, Percona manuals for Percona-only variables), generated from saved official pages into `sysvar_docs.py`, and a single Recommendation only when a check flags it. Maintenance > Dump reads the tables of the one chosen database into a searchable list and groups the tool's options as a two-column form. MySQL 8.0 and 8.4 variables are described by the help text they are declared with in the server source (MySQL 9.0+ and MariaDB describe their own). Next: the variables declared outside the generator's source folders (the `admin_ssl_*` family), and refreshing the saved pages when a new MySQL manual ships.

**Shipped (unreleased): dump progress you can see.** A running dump, restore or clone shows the step it is on, the elapsed time and a progress bar: MySQL Shell's own percent, or for `mysqldump` and `mariadb-dump`, which print nothing, the bytes written to `dump.sql` beside the server's table-size estimate (read fresh on MySQL 8.0+). The summary also sits next to the disabled Start button, Start brings the job card into view, and a completed dump opens its folder in Finder (a click opens it in File Explorer). Next: a byte or statement count for an SQL restore, which streams `dump.sql` into the `mysql` client.

Home shows MySQL and MariaDB news under Recent work: up to six headlines from Planet MySQL (the MySQL team's posts) and the MariaDB Foundation, read by the backend while Home is open and cached for six hours, with a Settings switch that stops every read. More official sources can join `news.SOURCES` once their feeds answer a neutral client; the Oracle MySQL blog feed and mariadb.com's feed refused one in October 2026.


Workspace correctness follow-up (implemented): committed-password privilege
reads, consistent on-open reads, retained account drafts, escaped table/index
statements, measured context menus, cancelled resize cleanup, and analysis
progress across view remounts. Browser verification at 1440x900 and 720x520 in
light and dark remains part of the release gate.
Late account Apply results and generated passwords now stay with their original
connection until dismissed, across connection and view switches. Reconnect
completion refreshes status without committing a password still being typed.

Completed workspace feedback: Plans sample opening, HTML/JSON export and investigation Save, Maintenance reads and jobs, and Cluster/ProxySQL confirmed sends share progress and outcome feedback. A slow sent request can close its sheet while remaining single flight. Browser cases live in `test/action-feedback-batch-c.mjs`; the socket-free reviewed-action unit cases also cover late replies after Close and connection changes.

**Shipped in 3.3.1: MySQL 5.7, slow logs, SQL export and structure-only dumps.** MySQL 5.7 (tested on 5.7.44) is the support floor and is read with what it lacks said in plain sentences (Server views, privileges, Users and roles from 5.7.6, Run analysis refused before 8.0.18, Import CSV, the parameter version catalog from 5.7.9). Query digest has a Source choice (Statement digests, Slow log table, Slow log file) and a Time range, and `myflames slow-log` gives the same report in the terminal. Schema versions can **Export as SQL** (`myflames schema export VERSION --sql`), Server > Tables has **Table structure**, and dumps can be structure only (`myflames dump --no-data`). One shared list of saved connections refreshes everywhere, and the Database diagram has an explicit **Load <database>**.

### November workspace refinement

The app adopts the simple flame brand. Flame graph intensity now follows own measured time while frame width retains inclusive time. Workspace reset lives in Settings, digest filters have a dedicated row, and topology views share depth and motion controls. Motion represents reported state rather than traffic; reduced-motion preferences take priority.

**Shipped (November 8): vendor-sourced upgrade targets, index suggestions and Fragmentation.** Upgrade check reads its target versions from the MySQL release notes (MySQL Community) or Percona's package repositories (Percona Server) along the manual's upgrade paths, and says how the server was installed (RPM, DEB, Ubuntu's package, generic archive) from the layout it reports. Top statements suggest an index for statements flagged No index used or Full scan, from the estimated plan and the table's existing indexes, and say when no index can help. Tables shows Fragmentation (Reclaimable bytes first) with rebuild statements to copy or review. Next: MariaDB and Percona XtraDB Cluster target lists (the MariaDB REST API and the `pxc-*` repositories), an index from `build_id` to official packages if exact package identification proves worth a lab catalog, and index suggestions for UPDATE and DELETE through `EXPLAIN` of the statement itself.
