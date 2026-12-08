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
- Fixed an issue where a Microsoft Store copy of myflames checked GitHub for updates in the background; Store copies no longer check GitHub automatically and show **Check for updates automatically** disabled in **Settings > Updates and news** with the Microsoft Store reason, while manual **Check for updates** clicks keep working.

### Packaging notes

- myflames is now available as a Windows x64 preview in the [Microsoft Store](https://apps.microsoft.com/detail/9NS0NZGL63LF) (Store ID `9NS0NZGL63LF`, Windows 10 version 1809 or later). Microsoft signs the Store copy, so SmartScreen does not prompt, and delivers its updates through the Store while keeping its data in `myflames-desktop-store` separate from the unsigned GitHub installer (which stays available for PCs without the Store).
- Releases now submit the verified Microsoft Store package from the release commit through a reviewed Store submission workflow, keeping credentials out of logs and outputs and checking Store package certification readiness in the Windows build.
