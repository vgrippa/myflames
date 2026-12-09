# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals`, `### Known issues` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### New features

- Adds **Map** and **List** views to **Connections**, showing **Topologies**, **Server connections**, **Database connections** and **SSH connections** in four separate areas without opening any session. Switch between a map of how they relate and separate lists, narrow both views with the **Show** picker (one topology at a time on the map) and search field, edit or link any item from the inspector, and include SSH connections as topology members.
- Added **Remote management** (phase 1, read-only) for Linux database hosts running `systemd`. Pair a saved connection with a saved **File transfer** SSH connection and an optional service unit in the connection form's **Remote management** section, save and check the link, and open **Server > Setup > Service** to inspect unit state, start time, main PID, restarts, unit file, same-server proof (process ID, start time and hostname) and passwordless `sudo` readiness (with the exact `sudoers` line to copy when unavailable). Phase 1 only reads when you open the view or click **Refresh** or **Check**; nothing changes on the host.

### Changes

- Renamed **Group connection** to **Topology** everywhere in the workspace and documentation; saved groups, their members and settings are unchanged.
- Enabled **Desync this node…**, **Resync this node…** and **Bootstrap a Primary component…** on Galera Cluster for MySQL (Codership) 8.0 and 8.4, requiring `SYSTEM_VARIABLES_ADMIN` or `SUPER` (**Start maintenance…** and **End maintenance…** remain PXC-only). Earlier versions and 8.5+ stay read-only, and **Recovery advisor** host commands remain disabled for Galera Cluster for MySQL until its packaging and systemd bootstrap helpers are verified in a live recovery lab.

### Security fixes

- Tightened the workspace `Content-Security-Policy` to `default-src 'none'`, `script-src 'self'` (no inline scripts or `eval`), `connect-src 'self'`, `worker-src 'self'`, `frame-src 'self'`, `object-src 'none'`, `base-uri 'none'`, `frame-ancestors 'none'` and `form-action 'none'`. The pre-paint theme script and Query editor regex worker now load as same-origin assets (`/assets/theme-boot.js` and `/assets/find-worker.js`, the latter served with `Content-Security-Policy: default-src 'none'`), sandboxed previews (Learn lessons, fallback charts and baseline comparisons) serve only inside same-origin workspace frames over local sandboxed `/preview/<token>` URLs with an isolated opaque-origin policy, and the desktop shell restricts fullscreen permissions and the update bridge to the workspace main frame while exported standalone HTML reports keep their own offline policy.

### Bug fixes

- Fixed two issues on Percona XtraDB Cluster: peer actions in a topology now plan against the node's own connection on PXC whenever the member list comes from `wsrep_incoming_addresses` (including non-Primary components on 8.0/8.4 and PXC 5.7 where `mysql.wsrep_cluster_members` is absent) by keying members from `performance_schema.pxc_cluster_view`, and reading, checking privileges, planning and running actions on a detached PXC 5.7 (Galera 3) node (`non-Primary` or `wsrep_ready` OFF) now work when the server rejects tableless `SELECT` statements with `ERROR 1047`.

- **File transfer** no longer opens the first saved SSH connection by itself on a first visit or after the remembered connection is deleted (including from **Home**). Instead, it shows the **SSH connections** list with a prompt to choose a connection (naming the deleted connection when known), opens one only on click, Enter, the row menu's **Open** or when returning to a remembered connection that still exists, and re-reads the list and remembered selection each time you open **File transfer**.
- Fixed an issue where **Replication** showed only the coordinator's summary (`Coordinator stopped because there were error(s) in the worker(s)`) when a parallel applier worker failed on a multi-threaded replica. The inspector, the **Recovery** tab and the skip review sheets now show the error the failing worker reported (reason, default database and the failed statement), so you can see what a skip leaves out.
- Fixed an issue where a **Replication** skip could name a different transaction than the error it showed, when several workers failed on a replica that mixes anonymous and GTID transactions. The skip review now takes the failing transaction from the same worker as the error it shows and checks it against the server's `APPLYING_TRANSACTION` and the relay log; when they disagree, nothing is planned and the sheet says why.
- Fixed an issue where **Replication** could show the wrong table and reason for a row-event error when a database or table name contained a semicolon followed by a space (the relay log settles the name when it names the table), ordered binary logs wrongly past number 999,999, and showed error times in two formats. Error text that the server may have cut now says so.
- Server text now keeps carriage returns instead of turning them into line breaks, so names and statements read exactly as the server stores them.
