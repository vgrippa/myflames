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
- Fixed an issue where upgrade-check results hid the name of a recommended variable, such as `authentication_policy`, as `[redacted]`.
- Fixed an issue where **Replication** could show the wrong table and reason for a row-event error when a database or table name contained a semicolon followed by a space (the relay log settles the name when it names the table), ordered binary logs wrongly past number 999,999, and showed error times in two formats. Error text that the server may have cut now says so.
- Server text now keeps carriage returns instead of turning them into line breaks, so names and statements read exactly as the server stores them.
- Improves Query editor history, saved queries, restored editor tabs and the **Audit log**: in query statements (`SELECT`, `WITH`, `VALUES`, `TABLE`, `DO` or `RETURN`), they keep the text after a string that ends in a password word followed by an operator, such as `SELECT 'identified by'||x`, or by a comment, such as `SELECT 'my password /* temp */', 'keep'`. Non-query text, server syntax-error echoes in any language, and statements with dynamic-SQL words such as `SET`, `ALTER`, `CONCAT` or `CHAR` still hide the following secret.

### Security fixes

- Fixed an issue where Query editor history, saved queries, restored editor tabs and the **Audit log** kept part of a password in the shapes listed as known issues in 3.7.0: text starting with punctuation, a backtick, the other quote character or a non-English letter right after a hidden password, and a password after one or more backslash-escaped quotes outside any string (`IDENTIFIED BY\'x\'`, `IDENTIFIED BY \\'x\\'`).
- Fixed an issue where those stored copies kept a password built by joining string literals (spaced or glued `||`, implicit adjacent literals, `|| CHAR(39) ||`, `CONCAT` and `CONCAT_WS`, including doubled quotes), typed without quotes or in backticks where a quoted password belongs (`IDENTIFIED BY x`, `IDENTIFIED WITH|VIA plugin BY|AS x`, `SOURCE_PASSWORD = x`, `MASTER_PASSWORD = x`, `SET PASSWORD [FOR account] = x`, `START REPLICA|GROUP_REPLICATION ... PASSWORD = x`, `OPTIONS (..., PASSWORD x)`, and `SET ... secret_variable = x`), or echoed after localized `PASSWORD /* ... */` syntax errors.
- Fixed an issue where a **Readyset** cache export could show the connection's password when stray backticks wrapped a literal or comment, or when stray apostrophes or adjacent quotes shifted a literal (including punctuation or `--` comments) out of its string. myflames now hides such a definition and says why, while keeping ordinary opposite-quoted strings such as `"it's fine"` unchanged.
- Fixed an issue where Maintenance job logs, job errors and the **Audit log** could keep a password from a server syntax-error echo in a language other than English, or from an echo that starts at `REPLACE`; where an RDS or Azure replication call (`CALL mysql.rds_set_external_master(...)`, `CALL mysql.az_replication_change_master(...)`) kept its password when it carried a character-set introducer (`N'...'`, `_utf8mb4'...'`) or sat inside doubled-quote dynamic SQL; and where an upgrade check's query error description was not redacted. Hiding stays fast on long runs of backslashes.

### Known issues

- Query editor history, saved queries and the **Audit log** can still keep a password typed without quotes as a function argument or after `USING` or `REPLACE`, an unquoted password holding a space, comma or parenthesis, a cut `ERROR 1231` echo in a language other than English, or text after a hidden password that starts with `# ` or `-- ` (kept as a comment).
- In stored copies, a string that ends in a password word and a space, followed by an operator (`'identified by '||x`), still loses the text after it, and `identified by` prose before a word, a routine's `SET password = new_value`, or a comparison `secret_variable = column` can lose the word after it.
- In stored copies, a doubled-quote value that starts with white space, a comma, `)` or `;` (`PREPARE s FROM 'CALL admin.rotate_password('' pw'')'`) stays visible, and a quoted password word that starts a statement without a query head (after a `;`) hides the text that follows it.
