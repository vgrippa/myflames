# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals`, `### Known issues` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### New features

- Adds **Map** and **List** views to **Connections**, showing **Topologies**, **Server connections**, **Database connections** and **SSH connections** in four separate areas without opening any session. Switch between a map of how they relate and separate lists, narrow both views with the **Show** picker (one topology at a time on the map) and search field, edit or link any item from the inspector, and include SSH connections as topology members.
- **Connections** now surfaces cluster details from saved reads without opening a session: topology cards and the inspector show the cluster kind and name (**Galera**, **Percona XtraDB Cluster**, **InnoDB Cluster**, **Group Replication**, **InnoDB ClusterSet**, or **Replication**, or **Kind not read yet** when unread or members disagree), member cards show their last known role (`primary`, `secondary`, `source`, `replica`, or `node`) with **Last read `<time>`**, Galera node SSH settings appear as server connections (with an inspector explanation and fix link if they differ from **Remote management**), **InnoDB Cluster** SSH members on a recorded router host are labelled **Router host** (otherwise **SSH host**), and saved connections from the same cluster outside one topology show a **Create topology from this cluster** hint on the **Map** and action in the inspector that opens the topology editor pre-filled.
- Added **Remote management** (phase 1, read-only) for Linux database hosts running `systemd`. Pair a saved connection with a saved **File transfer** SSH connection and an optional service unit in the connection form's **Remote management** section, save and check the link, and open **Server > Setup > Service** to inspect unit state, start time, main PID, restarts, unit file, same-server proof (process ID, start time and hostname) and passwordless `sudo` readiness (with the exact `sudoers` line to copy when unavailable). Phase 1 only reads when you open the view or click **Refresh** or **Check**; nothing changes on the host.

### Changes

- Renamed **Group connection** to **Topology** everywhere in the workspace and documentation; saved groups, their members and settings are unchanged.
- Editing a saved SSH connection's host or port now marks the **Remote management** and Galera node links that use it as stale, says why in **Connections**, and turns off **Use sudo -n**: link it again before the next check or action. Editing only its user keeps the links, turns off **Use sudo -n** and asks for a fresh review or recovery report.
- Saving a new topology under the name of an existing topology is refused instead of changing that topology.

### Bug fixes

- **File transfer** no longer opens the first saved SSH connection by itself on a first visit or after the remembered connection is deleted (including from **Home**). Instead, it shows the **SSH connections** list with a prompt to choose a connection (naming the deleted connection when known), opens one only on click, Enter, the row menu's **Open** or when returning to a remembered connection that still exists, and re-reads the list and remembered selection each time you open **File transfer**.
- Fixed an issue where **Replication** showed only the coordinator's summary (`Coordinator stopped because there were error(s) in the worker(s)`) when a parallel applier worker failed on a multi-threaded replica. The inspector, the **Recovery** tab and the skip review sheets now show the error the failing worker reported (reason, default database and the failed statement), so you can see what a skip leaves out.
- Fixed an issue where a **Replication** skip could name a different transaction than the error it showed, when several workers failed on a replica that mixes anonymous and GTID transactions. The skip review now takes the failing transaction from the same worker as the error it shows and checks it against the server's `APPLYING_TRANSACTION` and the relay log; when they disagree, nothing is planned and the sheet says why.
- Fixed an issue where **Replication** could show the wrong table and reason for a row-event error when a database or table name contained a semicolon followed by a space (the relay log settles the name when it names the table), ordered binary logs wrongly past number 999,999, and showed error times in two formats. Error text that the server may have cut now says so.
- Server text now keeps carriage returns instead of turning them into line breaks, so names and statements read exactly as the server stores them.
