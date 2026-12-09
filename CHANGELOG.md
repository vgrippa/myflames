# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals`, `### Known issues` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### New features

- Adds **Map** and **List** views to **Connections**, showing **Topologies**, **Server connections**, **Database connections** and **SSH connections** in four separate areas without opening any session. Switch between a map of how they relate and separate lists, narrow both views with the **Show** picker (one topology at a time on the map) and search field, edit or link any item from the inspector, and include SSH connections as topology members.
- Added **Remote management** (phase 1, read-only) for Linux database hosts running `systemd`. Pair a saved connection with a saved **File transfer** SSH connection and an optional service unit in the connection form's **Remote management** section, save and check the link, and open **Server > Setup > Service** to inspect unit state, start time, main PID, restarts, unit file, same-server proof (process ID, start time and hostname) and passwordless `sudo` readiness (with the exact `sudoers` line to copy when unavailable). Phase 1 only reads when you open the view or click **Refresh** or **Check**; nothing changes on the host.

### Improvements

- Added VillageSQL's sensitive-variable inventory (redacted across **Parameters**, snapshots, **Compare**, **Extensions**, rolling changes, **Full analysis**, exports, editor history, the **Audit log**, and statement text in **Sessions**, **Top statements**, **Locks**, **InnoDB** (including its raw output), the slow log and ProxySQL **Query digests**, including on releases such as 0.0.8 that do not mark variables sensitive on the server yet; **Top statements** leaves out the server's digest hash of such a statement, and a recent statement's error message is replaced by its error number when it could echo the value), missing-privilege detection on single-variable reads when an account lacks `SENSITIVE_VARIABLES_OBSERVER` on MySQL 8.0.29+ or VillageSQL, and a `SET PERSIST` review caveat for secrets noting that `SET PERSIST` writes the value to `mysqld-auto.cnf` and the server encrypts it there only when it marks the variable `SENSITIVE` and a keyring component is loaded; otherwise it is stored in plain text (for a `SENSITIVE` variable the server then warns, or refuses when `persist_sensitive_variables_in_plaintext` is `OFF`). Other server-marked sensitive variables outside the inventory are hidden by the server from accounts without `SENSITIVE_VARIABLES_OBSERVER` and shown in plain text to accounts that hold the privilege. Hiding statement text takes at most half a second of processor time per view; when a view holds more long statements than that, the rest show `[redacted] (statement omitted)` and a note says how many, while ordinary short statements are always shown first.
- **Explain**, **Explain top N** and **Run analysis** on a Top statements row whose recorded text held a hidden value now use the normalized text with parameters and say why, instead of sending `[redacted]` as a value; **Open in Query editor** of text that holds `[redacted]` shows the saved-queries notice and is never run as is.

### Changes

- Renamed **Group connection** to **Topology** everywhere in the workspace and documentation; saved groups, their members and settings are unchanged.

### Bug fixes

- **File transfer** no longer opens the first saved SSH connection by itself on a first visit or after the remembered connection is deleted (including from **Home**). Instead, it shows the **SSH connections** list with a prompt to choose a connection (naming the deleted connection when known), opens one only on click, Enter, the row menu's **Open** or when returning to a remembered connection that still exists, and re-reads the list and remembered selection each time you open **File transfer**.
- Fixed an issue where **Replication** showed only the coordinator's summary (`Coordinator stopped because there were error(s) in the worker(s)`) when a parallel applier worker failed on a multi-threaded replica. The inspector, the **Recovery** tab and the skip review sheets now show the error the failing worker reported (reason, default database and the failed statement), so you can see what a skip leaves out.
- Fixed an issue where a **Replication** skip could name a different transaction than the error it showed, when several workers failed on a replica that mixes anonymous and GTID transactions. The skip review now takes the failing transaction from the same worker as the error it shows and checks it against the server's `APPLYING_TRANSACTION` and the relay log; when they disagree, nothing is planned and the sheet says why.
- Fixed an issue where **Replication** could show the wrong table and reason for a row-event error when a database or table name contained a semicolon followed by a space (the relay log settles the name when it names the table), ordered binary logs wrongly past number 999,999, and showed error times in two formats. Error text that the server may have cut now says so.
- Server text now keeps carriage returns instead of turning them into line breaks, so names and statements read exactly as the server stores them.
