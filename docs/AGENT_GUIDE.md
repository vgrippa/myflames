# Agent Guide for myflames

Read this guide first in a fresh session when contributing through a coding agent. Maintainer skill files under `.claude/skills/` are gitignored and absent in public clones; this guide, [AGENTS.md](../AGENTS.md), [CONTRIBUTING.md](../CONTRIBUTING.md), and [docs/DEVELOPER_REFERENCE.md](DEVELOPER_REFERENCE.md) hold the rules, architecture, and feature contracts you need.

## 1. Start here, in order

### A. Follow AGENTS.md rules

[AGENTS.md](../AGENTS.md) is the canonical rules file (`GEMINI.md` symlinks to it; `CLAUDE.md` imports it). The rules agents break most often:

- **Stdlib-only Python 3.14**: backend code under `myflames/` uses Python 3.14 and the standard library only (`pyproject.toml` requires `>=3.14`, bundled by `apps/desktop`). Never add third-party Python dependencies or legacy older-Python compatibility branches.
- **Documentation is mandatory**: any change to a user-facing feature or parameter updates, in the same PR:
  - the feature's section in [README.md](../README.md),
  - its contract in [docs/DEVELOPER_REFERENCE.md](DEVELOPER_REFERENCE.md),
  - `[Unreleased]` in [CHANGELOG.md](../CHANGELOG.md) (`.github/workflows/docs-sync.yml` fails PRs touching user-facing code without it unless labeled `no-changelog`), and
  - the matching chapter under `docs/handbook/`.
- **Reviewed server writes**: every SQL or remote host mutation classifies via `myflames/dbops.py` (`KINDS = ("read", "write", "risky")`), plans from a fresh read and issues a one-use `review_token` (`myflames/review_tokens.py`, `myflames/reviewed_writes.py`), re-reads and checks target identity right before sending, runs the exact reviewed statements unchanged, and writes an audit record.
- **Clean-room flame graphs**: `myflames/flamegraph.py` and `apps/workspace/src/charts/flamegraph.ts` are Apache-2.0 clean-room rewrites; never copy or consult `flamegraph.pl` or pre-2.4 CDDL history.
- **Preserve the inspiration credit**: keep `"Inspired by Brendan Gregg's FlameGraph and Tanel Poder's SQL Plan FlameGraphs"` in [README.md](../README.md), [NOTICE](../NOTICE), [AGENTS.md](../AGENTS.md), [CONTRIBUTING.md](../CONTRIBUTING.md), HTML report footers, and **About myflames** (`apps/workspace/src/About.tsx`).
- **Short UI text and no em dashes**: keep UI labels, hints, and error text brief. Never use em dashes to split or join phrases in docs, comments, or UI copy; use colons, commas, parentheses, semicolons, or short sentences.

### B. Read only the matching DEVELOPER_REFERENCE section

`docs/DEVELOPER_REFERENCE.md` is about 17,600 lines long; never open it whole. List its headings with `grep -n '^## \|^### ' docs/DEVELOPER_REFERENCE.md`, jump to your feature heading with `grep -n`, and read about 200 lines from there:

```bash
grep -n "^### Chart runtime" docs/DEVELOPER_REFERENCE.md
# Read about 150 lines starting at the reported heading line.
```

## 2. Workspace map and module layers

The shell (`apps/workspace/src/main.tsx`, `apps/workspace/src/Sidebar.tsx`) sets `data-place` on `.workspace` and each sidebar button. `Server.tsx` hosts `server`, `workload`, `tuning`, and `diagram`, switching inner views via `ViewLayout` (`data-view`).

### Workspace places (`data-place`)

| `data-place` | Main `apps/workspace/src/` files | Browser suites (`apps/workspace/test/`) | Key `/api/` endpoints | Backing `myflames/` modules |
| --- | --- | --- | --- | --- |
| `home` | `Home.tsx`, `HomeNews.tsx`, `Connections.tsx`, `ConnectionsHub.tsx`, `ConnectionsInspector.tsx` | `home-workspace.mjs`, `connections.mjs`, `connections-hub.mjs`, `profiles.mjs`, `saved-connections.mjs` | `/api/profiles/*`, `/api/connection/test`, `/api/connect`, `/api/connections/import`, `/api/news` | `workspace_store.py`, `connection_groups.py`, `connection_import.py`, `news.py` |
| `server` | `Server.tsx`, `serverViews.ts`, `ServerCompare.tsx` (plus views below) | `server-nav.mjs`, `server-compare.mjs`, plus per-view suites below | `/api/live/*`, `/api/lifecycle/*`, `/api/remote/*`, `/api/accounts/*`, `/api/config/*` | See Server and Workload view table below |
| `workload` | `Server.tsx`, `serverViews.ts` (plus views below) | `discover.mjs`, `sessions.mjs`, `memory.mjs`, `waits.mjs`, `io.mjs`, `host-collect.mjs`, `host-refresh-all.mjs` | `/api/live/top`, `/api/live/running`, `/api/live/sessions`, `/api/live/kill*`, `/api/live/memory`, `/api/live/waits`, `/api/live/io`, `/api/remote/host`, `/api/remote/trace/*` | See Server and Workload view table below |
| `topology` | `TopologyPlace.tsx`, `TopologyMap.tsx`, `ClusterPlace.tsx`, `ClusterRecovery.tsx`, `RollingChangeSheet.tsx` | `topology-place.mjs`, `topology-groups.mjs`, `cluster.mjs`, `clusterset-forms.mjs` | `/api/live/topology`, `/api/live/topology/variable/*`, `/api/live/cluster`, `/api/live/cluster/*`, `/api/remote/action/*` | `topology_group.py`, `topology_change.py`, `cluster.py`, `cluster_recovery.py`, `galera_peers.py`, `galera_window.py`, `remote_cluster_actions.py` |
| `replication` | `ReplicationPlace.tsx`, `Replication.tsx`, `ReplicationTopology.tsx` | `replication.mjs`, `replication-source-version.mjs` | `/api/live/replication`, `/api/live/replication/skip*` | `replication.py` |
| `proxysql` | `ProxySqlPlace.tsx`, `ProxySqlTopology.tsx` | `proxysql.mjs` | `/api/live/proxysql`, `/api/live/proxysql/digests`, `/api/live/proxysql/plan`, `/api/live/proxysql/action` | `proxysql.py`, `proxysql_digests.py`, `reviewed_writes.py` |
| `readyset` | `ReadysetPlace.tsx`, `ReadysetTopology.tsx` | `readyset.mjs` | `/api/live/readyset`, `/api/live/readyset/plan`, `/api/live/readyset/action`, `/api/live/readyset/explain-cache`, `/api/live/readyset/export-caches` | `readyset.py`, `reviewed_writes.py` |
| `tuning` | `Server.tsx`, `Tuning.tsx`, `Report.tsx`, `tuningRules.ts` | `tuning-browser.mjs`, `tuning-rules.mjs`, `report.mjs` | `/api/live/report`, `/api/report/export` | `report.py`, `server_checks.py` |
| `files` | `FilesPlace.tsx`, `FileBrowser.tsx`, `FilePane.tsx`, `SshConnections.tsx` | `files-browser.mjs`, `files-connections.mjs`, `files-notices.mjs` | `/api/files/*`, `/api/ssh/*` | `sftp.py`, `sftp_api.py`, `sftp_jobs.py`, `ssh_connections.py` |
| `query` | `QueryLab.tsx`, `editor/SqlEditor.tsx`, `ResultsPane.tsx`, `SchemaBrowser.tsx`, `TableData.tsx`, `ImportCsv.tsx` | `editor.mjs`, `editor-core.mjs`, `completion-browser.mjs`, `table-data.mjs`, `import-csv.mjs` | `/api/editor/*`, `/api/live/start`, `/api/live/catalog`, `/api/table-data/*`, `/api/import/csv/*`, `/api/analysis/prepare-query` | `editor_session.py`, `schema_browser.py`, `table_data.py`, `csv_import_api.py`, `analysis_query.py`, `live.py` |
| `digest` | `QueryDigest.tsx`, `DigestRange.tsx`, `Baselines.tsx`, `StatementInspector.tsx` | `query-digest-slowlog.mjs`, `query-digest-baselines.mjs`, `digest-actions.mjs` | `/api/live/top`, `/api/live/slow-log`, `/api/slow-log/*`, `/api/baselines/*`, `/api/live/digest-histogram` | `discover.py`, `slow_queries.py`, `slowlog.py`, `slowlog_api.py`, `baselines.py` |
| `diagram` | `Server.tsx`, `SchemaDiagram.tsx`, `schemaDiagramModel.ts` | `schema-diagram.mjs`, `mermaid-export.mjs` | `/api/schema-diagram/*` | `schema_diagram.py`, `schema_diagram_api.py` |
| `schema` | `SchemaVersions.tsx`, `SchemaExport.tsx`, `ObjectChanges.tsx` | `schema-versions.mjs`, `schema-export.mjs` | `/api/schema-versions/*` | `schema_versions.py`, `schema_versions_api.py`, `schema_export.py`, `schema_lint.py`, `schema_sync.py` |
| `plans` | `PlanScreen.tsx`, `PlanChart.tsx`, `PlanStats.tsx`, `ContextPanel.tsx`, `charts/*.ts` | `browser.mjs`, `charts.mjs`, `parity.mjs`, `misestimates.mjs`, `duckdb-plan.mjs` | `/api/analyze`, `/api/compare`, `/api/report`, `/api/render`, `/api/plan/duckdb-profile`, `/api/investigations/save` | `parser.py`, `advisor.py`, `chart_data.py`, `output_html_report.py`, `output_compare.py`, `output_sidecar.py`, `flamegraph.py`, `plan_privacy.py`, `duckdb_profile.py` |
| `investigations` | `Library.tsx`, `ImportPlanDialog.tsx` | `investigation.mjs` | `/api/investigations/*`, `/api/compare` | `workspace_store.py`, `output_compare.py` |
| `learn` | `Teach.tsx` | `learn-guide.mjs`, `learn-fullscreen.mjs` | `/api/teach/catalog`, `/api/teach/lesson`, `/api/preview` | `teach/__init__.py`, `teach_hooks.py` |
| `audit`, `settings` | `Audit.tsx`, `SettingsPage.tsx`, `ClientTools.tsx`, `About.tsx`, `UpdateCheck.tsx` | `audit.mjs`, `settings-page.mjs`, `client-tools.mjs`, `themes.mjs`, `update-check.mjs` | `/api/audit/*`, `/api/settings/*`, `/api/client/*`, `/api/app/update/*` | `dbops.py`, `workspace_store.py`, `client_tools.py`, `app_update.py`, `ui.py` |

### Server and Workload views (`data-view`)

| `data-view` | Component (`apps/workspace/src/`) | Primary suite (`apps/workspace/test/`) | `/api/` endpoint(s) | Backing `myflames/` module(s) |
| --- | --- | --- | --- | --- |
| `health` | `Health.tsx` | `health.mjs` | `/api/live/health`, `/api/live/watch*`, `/api/baselines/*` | `health.py`, `watch.py`, `baselines.py` |
| `innodb` | `InnoDB.tsx` | `innodb.mjs` | `/api/live/innodb` | `innodb_status.py` |
| `errorlog` | `ErrorLog.tsx` | `errorlog.mjs` | `/api/live/error-log` | `error_log.py` |
| `locks` | `Locks.tsx` | `locks.mjs` | `/api/live/locks`, `/api/live/kill*` | `locks.py` |
| `indexes` | `Indexes.tsx` | `indexes.mjs` | `/api/live/indexes`, `/api/live/index-suggestion` | `indexes.py`, `index_hint.py` |
| `tables` | `Tables.tsx` | `tables.mjs` | `/api/live/tables`, `/api/live/table-structure`, `/api/import/csv/*` | `schema_health.py`, `schema_browser.py`, `csv_import_api.py` |
| `config` | `Config.tsx` | `config.mjs` | `/api/live/config`, `/api/live/variable*`, `/api/config/*` | `config_review.py`, `variables.py`, `compare_api.py`, `param_versions.py` |
| `instruments` | `Instruments.tsx` | `instruments.mjs` | `/api/live/instruments` | `ps_instruments.py` |
| `maintenance` | `Maintenance.tsx` | `maintenance.mjs` | `/api/lifecycle/*` | `lifecycle.py`, `upgrade_targets.py`, `dump_options.py` |
| `service` | `ServiceView.tsx` | `remote-service.mjs` | `/api/remote/service`, `/api/remote/check`, `/api/remote/action/*` | `remote_service.py`, `remote_actions.py` |
| `accounts` | `Accounts.tsx` | `accounts.mjs` | `/api/accounts/*`, `/api/live/privileges` | `accounts.py`, `accounts_api.py`, `privileges.py` |
| `extensions` | `Extensions.tsx` | `extensions.mjs` | `/api/live/extensions` | `extensions.py` |
| `top` | `SlowQueries.tsx` | `discover.mjs` | `/api/live/top`, `/api/live/explain-connection` | `discover.py` |
| `sessions` | `Sessions.tsx` | `sessions.mjs` | `/api/live/sessions*`, `/api/live/ddl-progress`, `/api/live/kill*` | `sessions.py`, `ddl_progress.py`, `locks.py` |
| `memory` | `Memory.tsx` | `memory.mjs` | `/api/live/memory` | `memory.py` |
| `waits` | `Waits.tsx` | `waits.mjs` | `/api/live/waits` | `waits.py` |
| `io` | `IoStats.tsx` | `io.mjs` | `/api/live/io` | `io_stats.py` |
| `host` | `Collect.tsx`, `CollectSetup.tsx`, `CollectResults.tsx`, `TimeChart.tsx`, `collectState.ts` | `host-collect.mjs`, `collect-state.mjs`, `host-fold.mjs`, `host-refresh-all.mjs` | `/api/remote/host`, `/api/remote/trace/*` | `host_metrics.py`, `host_rules.py`, `remote_trace.py`, `ebpf_catalog.py`, `ebpf_output.py` |

### Module layers (`scripts/modules.json`)

Every file in `myflames/`, `apps/workspace/src/`, `test/test_*.py`, and every `suite` in `scripts/workspace-suites.json` must belong to a module in `scripts/modules.json` across five layers:

- `core`: pure helpers (`review_tokens.py`, `server_info.py`, `secret_store.py`, `tls.py`); may import `core` only.
- `platform`: shared backend (`dbops.py`, `connector.py`, `reviewed_writes.py`, `workspace_store.py`) and front-end `kit` (`kit.tsx`, `api.ts`, `style.css`); may import `core` and `platform`.
- `feature`: domain modules (`accounts`, `audit`, `clusters`, `compare`, `config`, `connections`, `editor`, `error-log`, `extensions`, `files`, `health`, `host`, `import-csv`, `indexes`, `innodb`, `instruments`, `io`, `learn`, `lifecycle`, `locks`, `plans`, `proxysql`, `readyset`, `remote`, `replication`, `report`, `schema`, `sessions`, `waits`, `workload`); may import `core`, `platform`, self, and acyclic `depends`.
- `shell`: app entry points (`myflames/ui.py`, `backend.py`, `apps/workspace/src/main.tsx`, `Server.tsx`, `Sidebar.tsx`); may import anything.
- `tooling`: build, test, and release scripts (`ci-tooling`, `release-tooling`); not import-checked.

Check boundaries and inspect ownership after adding files or imports:

```bash
python3 scripts/module_graph.py check
python3 scripts/module_graph.py owner myflames/locks.py
```

## 3. Read little: large files, generated files, and grep recipes

### Never read these files whole

Search for the symbol or line range first, then read 50 to 150 lines around it:

| File | Approx. lines | Where to jump first |
| --- | --- | --- |
| `docs/DEVELOPER_REFERENCE.md` | about 17,600 | Heading index at end of `AGENTS.md`; run `grep -n '^## \|^### ' docs/DEVELOPER_REFERENCE.md` |
| `myflames/dbops.py` | about 9,900 | `classify`, `decide`, `privilege_hint`, `record_attempt` |
| `myflames/cluster.py` | about 7,300 | `read_status`, `with_actions`, cluster planners |
| `myflames/editor_session.py` | about 6,500 | `EditorSessions`, `api_response` |
| `myflames/ui.py` | about 5,600 | Allowlists, `api_response`, `do_GET`, `do_POST` |
| `apps/workspace/src/style.css` | about 5,600 | Design tokens at top, place rules via `[data-place=...]` |
| `myflames/lifecycle.py` | about 4,800 | `LifecycleJobs`, dump/restore/clone planners |
| `myflames/workspace_store.py` | about 4,600 | `WorkspaceStore`, UI preferences, investigations, profiles |
| `myflames/remote_cluster_actions.py` | about 4,400 | Galera/IC remote host actions |
| `myflames/parser.py` | about 4,300 | `parse_explain`, `_normalize_mariadb*`, `analyze_plan` |
| `apps/workspace/src/kit.tsx` | about 4,200 | `grep -n 'export function useAction\|export function ContextMenu\|export function DataTable\|export function ConfirmSheet\|export function ViewLayout' apps/workspace/src/kit.tsx` |
| `apps/workspace/src/main.tsx` | about 4,200 | Search for mode/place routing and the topbar / `<main>` structure |
| `myflames/alter_algorithm.py` | about 4,100 | `ALTER TABLE` INSTANT/INPLACE/COPY predictor |
| `myflames/replication.py` | about 4,000 | Replica status, `SkipLoopRegistry`, skip planners |
| `myflames/remote_actions.py` | about 4,000 | Service start/stop/restart host actions |
| `apps/workspace/src/QueryLab.tsx` | about 3,900 | Query editor state, run options, tab sessions |
| `myflames/host_rules.py` | about 3,900 | Host CPU/memory/PSI/disk/network diagnostics |
| `myflames/readyset.py` | about 3,900 | `read_status`, `explain_cache`, `ALTER READYSET` |
| `myflames/teach/_html.py` | about 3,500 | Shared Teach HTML wrapper and lesson runner |
| `myflames/locks.py` | about 3,300 | `lock_report`, `kill_session` |
| `apps/workspace/src/kit.css` | about 3,100 | `.server-view`, `.data-table`, `.other-connection-empty` |
| `apps/workspace/src/api.ts` | about 3,000 | `api()`, types, endpoint wrappers |
| `myflames/sysvar_docs.py` | about 3,000 | Generated/static sysvar doc links |
| `apps/workspace/src/Server.tsx` | about 2,800 | Search for `ViewLayout` use and kept views |
| `myflames/sysvar_history_mysql.py` | about 2,800 | Generated MySQL sysvar version history |
| `scripts/store_submit.py` | about 2,800 | Microsoft Store submission tooling |
| `myflames/connector.py` | about 2,800 | `MySQLConnection`, client execution, trust checks |
| `docs/LOCAL_UI.md` | about 2,700 | Workspace user behaviors and CLI-era notes |
| `apps/workspace/src/Locks.tsx` | about 2,600 | Locks view and Kill confirmation sheet |
| `myflames/ebpf_catalog.py` | about 2,500 | eBPF `bpftrace` probe definitions |
| `scripts/cluster-matrix.sh` | about 2,400 | Maintainer live-cluster Docker test matrix |
| `myflames/cluster_recovery.py` | about 2,400 | Galera/PXC stopped-node recovery advisor |
| `myflames/health.py` | about 2,300 | Health thresholds, diagnostics, host merge |
| `apps/workspace/src/ReadysetPlace.tsx` | about 2,300 | Readyset view, caches, and actions |
| `scripts/modules.json` | about 2,200 | Module ownership and layer rules |
| `myflames/csv_import_api.py` | about 2,200 | CSV inspect, plan, apply, progress |
| `myflames/topology_group.py` | about 2,200 | Topology reads and drift comparisons |
| `scripts/affected.py` | about 2,100 | Affected test selector |
| `myflames/variables.py` | about 2,100 | Server variable plan and apply |
| `myflames/report.py` | about 2,100 | `analysis_report` single-flight full analysis |

Several test modules (`test/test_lifecycle.py` at 7,377 lines, `test/test_dbops.py` at 7,075, `apps/workspace/test/cluster.mjs` at 5,708) and `docs/release-verification/*.json` (up to 8,010 lines) also exceed 2,000 lines.

Refresh the tracked-file list with `git ls-files -z | grep -zv '/fixtures/' | xargs -0 wc -l | sort -rn | awk '$1 > 2000 && $2 != "total"'`.

### Built, generated, and fixture paths to skip

- **Built UI output**: `myflames/ui_assets/` (gitignored Vite output generated by `npm run build:ui`).
- **Prebuilt JS bundles**: `myflames/assets/myflames-charts.js`, `myflames/assets/anim-runtime.js`.
- **Generated TypeScript**: `apps/workspace/src/icons.generated.ts`, `apps/workspace/src/fileGlyphs.generated.ts`.
- **Fixtures and vendored code**: `test/fixtures/`, `apps/workspace/test/fixtures/`, `apps/workspace/node_modules/`.

### One-call grep recipes

```bash
# View component from its data-view attribute (ViewLayout id="...")
grep -rn 'id="locks"' apps/workspace/src/

# Place routing and data-place / data-view CSS rules
grep -rn 'data-place=\|data-view=' apps/workspace/src/

# Endpoint handler and route allowlists (also check myflames/ui_routes.py)
grep -n '"/api/live/locks"' myflames/ui.py

# DataTable by its persisted id
grep -rn '<DataTable.*id=' apps/workspace/src/

# Selectors by data-testid or data-action
grep -rn 'data-testid="topology-lead"\|data-action="kill-sessions"' apps/workspace/src/
```

## 4. Test only what your change touches

1. **Fast gate before handing back**: `scripts/check_fast.sh` inspects changed files against `origin/master` in a git checkout (or takes explicit file paths), running affected Python tests, `tsc --noEmit` when workspace files changed, `sh -n` on `.sh` files, and YAML checks on workflows:

```bash
scripts/check_fast.sh docs/AGENT_GUIDE.md AGENTS.md CONTRIBUTING.md .github/pull_request_template.md
```

2. **Preview and run affected tests directly**: `python3 scripts/affected.py` prints `python:` modules, `suite:` browser suites, `live-suite:` entries, and a `Total:` summary line. Pass `--estimate` for seconds, `--files-from FILE` outside git, and `--python-out` / `--suites-out` to feed `--only-from` to `./run-tests.sh` or `scripts/run_workspace_suites.mjs`:

```bash
python3 scripts/affected.py --estimate --files-from <(printf '%s\n' myflames/locks.py)
d=$(mktemp -d) && python3 scripts/affected.py --files-from <(printf '%s\n' myflames/locks.py) --python-out "$d/py.txt" --suites-out "$d/ws.txt"
node scripts/run_workspace_suites.mjs --list --only kit-primitives.mjs,datatable.mjs
```

Pass those generated lists to the runners when needed:

```bash
./run-tests.sh --only-from "$d/py.txt"
node scripts/run_workspace_suites.mjs --only-from "$d/ws.txt"
```

3. **Targeted Python unit tests**: `test/` is not a Python package, so `python3 -m unittest test.x` fails. Always run `unittest discover` with a throwaway `HOME` and `MYFLAMES_SECRET_BACKEND=vault` so tests never touch `~/.myflames` or your OS keychain:

```bash
HOME=$(mktemp -d) USERPROFILE=$HOME MYFLAMES_SECRET_BACKEND=vault python3 -m unittest discover -s test -p "test_labels.py" -v
```

4. **Browser suites (`apps/workspace`)**: run `cd apps/workspace && npm ci` once on a fresh clone if `apps/workspace/node_modules` is missing, build the frontend with `npm run build:ui`, and run only the matching suite (`node test/<suite>.mjs`). Each suite starts and stops its own throwaway Python workspace server on a temporary `HOME` and prints one final pass line. Across the 163 suites in `scripts/workspace_suite_durations.json`, median duration is 4.0 s (unit suites 0.1 to 2 s, 90th percentile 31.2 s; heavy suites like `health.mjs` take ~82 s and `action-feedback.mjs` ~400 s). Pass `MYFLAMES_BROWSER_ARGS="--no-sandbox"` only if Chromium requires it in a restricted sandbox container.

```bash
cd apps/workspace && npm run build:ui
cd apps/workspace && node test/kit-primitives.mjs
cd apps/workspace && node test/datatable.mjs
```

5. **Full suites and live databases**: run `./run-tests.sh` (`JOBS=1` for serial debugging) or `cd apps/workspace && npm run test:suites` only when asked or when `scripts/check_fast.sh` says a change reaches the full suite. `scripts/ga-matrix.sh`, `scripts/cluster-matrix.sh`, and `scripts/live-tests.sh` require Docker or live database labs and are for maintainers unless the issue explicitly asks for them.

## 5. Patterns and traps that cost time

### Reuse shared UI components (`apps/workspace/src/kit.tsx`)

- **`ViewLayout`**: renders the toolbar, title/view switcher, `(i)` `InfoPopover`, `ViewStatus`, split `Refresh` (`refreshAll` / `refreshMenu`), `Inspector`, and cross-connection report hiding:
  - Passing `otherConnection` marks `.server-view.is-other-connection.is-other-hidden`, hides the previous connection's report behind `.other-connection-empty` (`[data-action=other-connection-load]`, `[data-action=other-connection-show]`), and dims revealed stale data (`kit.css`).
  - Add `data-current-connection` to any control bar or live warning belonging to the connection in use so it remains visible and un-dimmed.
- **`DataTable` and `ContextMenu`**: always use `DataTable` (with `id`, `rowKey`, `rowContextMenu`, and `rowContextMenuHeader`) rather than custom tables or menus; it provides virtual windowing, sorting, persisted column widths, and `Shift+F10` / `ContextMenu` keyboard support.
- **`ConfirmSheet` and `DialogCloseButton`**: `ConfirmSheet` portals to `document.body`, focuses `Cancel` (or the first enabled control), supports `(i)` `info`, handles Escape via `DialogCloseButton`, and allows `onLeave` after 10 s (`ACTION_SLOW_AFTER_MS`).
- **`ActionButton`, `useAction`, and `ActionStatus`**: `ActionButton` uses `aria-busy` and `aria-disabled` (staying focusable while pending) and reserves label width via `data-reserve`. `useAction` plus `ActionStatus` enforce single-flight locking and separate `4xx` refusals (`failed`) from lost replies (`unknown`, never retried via `writeFailure`).

### Reviewed writes, charts, layout, and Puppeteer traps

- **Server writes only via reviewed-action flow**: never execute mutating SQL or remote host commands directly from a view or unreviewed route:
  1. **Classify and gate** with `myflames/dbops.py` (`classify`, `decide`, `privilege_hint`). Read-only connections refuse before connecting; Production confirms every write; Development confirms risky writes.
  2. **Plan from a fresh read** (`plan` / `prepare` endpoints) and issue a one-use `review_token` (`myflames/review_tokens.py`) bound to the reviewed plan and `expect` identity snapshot.
  3. **Display exact plan** inside `ConfirmSheet` (with `ConnectionTypeBand` and `typed_guard` when destructive). Dismissing records `/api/audit/declined` and revokes the token via `/api/review/revoke`.
  4. **Re-read and verify at execution** (`myflames/reviewed_writes.py`): re-check write policy, re-read target identity, refuse with `"nothing was sent"` if `expect` or statements changed, consume the token, and send the exact reviewed statements unchanged.
- **Chart parity and directionality**:
  - **Every chart says which way is better**: every chart, sparkline, histogram, metric tile, and comparison readout states directionality in its subtitle, hint, legend, or `compare` label (for example `"Lower is better"`, `"Higher is better"`, `"Narrower is better"`, or `"Neither direction is better by itself"`).
  - **Keep Python and TS chart code in step**: `myflames/chart_data.py` builds the data model and `apps/workspace/src/charts/` renders it. When changing `apps/workspace/src/charts/`, run `npm run build` in `apps/workspace` (which also rebuilds `myflames/assets/myflames-charts.js`), then verify `(cd apps/workspace && node test/parity.mjs)` and `test/test_chart_data.py`.
- **Responsive layout, themes, and OS support**: check every UI change at `1440x900` and `720x520` (minimum desktop window) in both `light` and `dark` (`data-theme`) with zero horizontal page overflow. Never remove or unwrap `.workspace` or `.topbar-stack` in `main.tsx`. Remember myflames ships on macOS, Windows x64, and Linux x86_64: avoid Unix-only commands or path assumptions, preserve Windows device-name/path validation, and use `apps/workspace/src/platform.ts` for shortcuts.
- **Puppeteer focus**: Puppeteer here has no `locator().focus()`. Use `await page.focus(selector)` or `await page.$eval(selector, (el) => el.focus())`.
- **Keep new screenshots in `$TMPDIR`**: some legacy suites (`home-workspace.mjs`, `desktop-shell.mjs`) default to writing screenshots under `local/` or `test/shots-*`. In new tests or manual screenshot checks, always write to `$TMPDIR` (`os.tmpdir()`). Never write into `local/` or add `apps/workspace/test/shots-*` folders.

## 6. Pull request checklist

- **One issue per PR**: link the GitHub issue in the PR body, and include the SpareQuota task code if the task came from SpareQuota (see [.github/pull_request_template.md](../.github/pull_request_template.md)).
- **Post-edit evidence lines**: run checks after your last edit and paste each command with its last output line (`scripts/check_fast.sh`, `python3 scripts/module_graph.py check`, `cd apps/workspace && npm run build:ui`, and the targeted unit/browser suites).
- **UI screenshots**: for UI or chart changes, capture `light` and `dark` screenshots at `1440x900` and `720x520` using Puppeteer against a fresh `npm run build:ui` build and a throwaway `WorkspaceServer` (`apps/workspace/test/theme-browser-harness.mjs` shows the minimal setup), toggling `document.documentElement.dataset.theme` and saving PNGs to `$TMPDIR`:

```js
for (const theme of ["light", "dark"]) {
  await page.evaluate((t) => { document.documentElement.dataset.theme = t; }, theme);
  for (const [width, height] of [[1440, 900], [720, 520]]) {
    await page.setViewport({ width, height });
    await page.screenshot({ path: path.join(os.tmpdir(), `check-${width}-${theme}.png`) });
  }
}
```

- **Docs in the same PR**: update in the same change:
  - [README.md](../README.md) (the affected feature section),
  - [docs/DEVELOPER_REFERENCE.md](DEVELOPER_REFERENCE.md) (the feature contract),
  - [CHANGELOG.md](../CHANGELOG.md) under `[Unreleased]` (enforced by `.github/workflows/docs-sync.yml` unless labeled `no-changelog`),
  - the matching chapter in `docs/handbook/`, and
  - [ROADMAP.md](../ROADMAP.md) when layout or scope changes.
- **Clean commit and PR text**: no `Co-Authored-By` trailers, no AI attribution footers, and no emojis in commit messages, changelog entries, or PR descriptions.
