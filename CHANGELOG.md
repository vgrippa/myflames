# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals`, `### Known issues` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### New features

- Adds **Map** and **List** views to **Connections**, showing **Topologies**, **Server connections**, **Database connections** and **SSH connections** in four separate areas without opening any session. Switch between a map of how they relate and separate lists, narrow both views with the **Show** picker (one topology at a time on the map) and search field, edit or link any item from the inspector, and include SSH connections as topology members.
- Added **Remote management** (phase 1, read-only) for Linux database hosts running `systemd`. Pair a saved connection with a saved **File transfer** SSH connection and an optional service unit in the connection form's **Remote management** section, save and check the link, and open **Server > Setup > Service** to inspect unit state, start time, main PID, restarts, unit file, same-server proof (process ID, start time and hostname) and passwordless `sudo` readiness (with the exact `sudoers` line to copy when unavailable). Phase 1 only reads when you open the view or click **Refresh** or **Check**; nothing changes on the host.

### Changes

- Renamed **Group connection** to **Topology** everywhere in the workspace and documentation; saved groups, their members and settings are unchanged.

### Bug fixes

- **File transfer** no longer opens the first saved SSH connection by itself on a first visit or after the remembered connection is deleted (including from **Home**). Instead, it shows the **SSH connections** list with a prompt to choose a connection (naming the deleted connection when known), opens one only on click, Enter, the row menu's **Open** or when returning to a remembered connection that still exists, and re-reads the list and remembered selection each time you open **File transfer**.
- Fixed an issue where **Replication** showed only the coordinator's summary (`Coordinator stopped because there were error(s) in the worker(s)`) when a parallel applier worker failed on a multi-threaded replica. The inspector, the **Recovery** tab and the skip review sheets now show the error the failing worker reported (reason, default database and the failed statement), so you can see what a skip leaves out.
- Fixed an issue where a **Replication** skip could name a different transaction than the error it showed, when several workers failed on a replica that mixes anonymous and GTID transactions. The skip review now takes the failing transaction from the same worker as the error it shows and checks it against the server's `APPLYING_TRANSACTION` and the relay log; when they disagree, nothing is planned and the sheet says why.
- Fixed an issue where **Replication** could show the wrong table and reason for a row-event error when a database or table name contained a semicolon followed by a space (the relay log settles the name when it names the table), ordered binary logs wrongly past number 999,999, and showed error times in two formats. Error text that the server may have cut now says so.
- Server text now keeps carriage returns instead of turning them into line breaks, so names and statements read exactly as the server stores them.

### Known issues

- **Readyset** actions still check status in a separate login before sending a change, so a target switch between that check and the send is not detected. Readyset has no statement that can carry an identity check (its `SHOW READYSET` commands only print rows, and a proxied server UUID names the upstream database), and the batch client cannot read an answer before it sends the next statement, so the check cannot move into the sending login. Connect to Readyset directly, not through a load balancer or proxy that can change the target.
- ProxySQL Admin runs its UUID check as the statement just before the reviewed statements, in the same login, and not as one guarded statement: Admin takes every `LOAD` and `SAVE` as a fixed command matched by its text and runs one statement per request, so no statement can carry the check, and a guarded `UPDATE` would change the reviewed text and match no rows without an error. Connect to ProxySQL Admin directly (or over SSH), not through a statement-routing proxy.
### Security fixes

- Every MySQL and MariaDB request carrying non-ASCII SQL now rechecks `@@SESSION.character_set_client` inside the same server packet as the statement, closing the 3.7.0 character-set recheck gap for lone Query editor reads, session helpers (ALTER preflight, table viewer and CSV import), one-shot reads and scripts, reviewed SQL writes, and live plan capture. If a server or proxy switches a session to a non-UTF-8 multibyte character set such as `gbk`, `sjis` or `big5`, the server stops the packet before parsing the statement. Query editor tabs connected through a statement-routing proxy (such as ProxySQL or Readyset) now refuse non-ASCII SQL before sending while continuing to allow ASCII reads; Readyset cache commands rely on Readyset's UTF-8 parser and the client's `utf8mb4` connection options.
- Fixed an issue where quitting myflames cleanly while a Galera **Recovery advisor** command ran over SSH left the node refusing new commands until the run's time limit passed. A clean quit now stops the SSH client and marks the run **Outcome unknown** at once; on restart, the node still shows the unknown outcome and blocks new commands until you check the node and confirm, without waiting for the time limit (an abrupt crash or another live process still keeps the time-limit wait).

### Security fixes

- **InnoDB ClusterSet** switchover, failover, removal and routing-option reviews now recheck stored global and per-Router routing options inside the MySQL Shell identity check immediately before the AdminAPI call, and bind canonical SHA-256 content hashes of active Routing Guideline documents (`mysql_innodb_cluster_metadata.routing_guidelines`) instead of only their stored IDs. A changed Routing Guideline body with the same ID, a routing-option change or an unreadable guideline refuses the action with nothing sent.

### Known issues

- In **InnoDB ClusterSet** switchover, failover, removal and routing reviews, a replicated metadata copy can still lag behind the primary cluster, and MySQL Shell opens its own internal metadata session separate from the guarded global session; connect ClusterSet members with direct host and port addresses.
