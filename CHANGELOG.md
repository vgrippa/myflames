# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals`, `### Known issues` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### Improvements

- Database diagram: imports and diagrams can now be up to 4 MiB (was 2 MiB), so large schemas with long or punctuation-heavy names import as Mermaid.
- Query editor: large scripts start running sooner. The checks myflames runs before sending a script read each statement once instead of several times, so a 15,000-row INSERT is ready in about a quarter of the time.
- Readyset: exporting cache definitions that contain backslashes is faster on large exports; the password redaction reads such definitions once instead of twice when the backslashes cannot change where a quoted value ends.

### Bug fixes

- Query editor history, saved queries and restored editor tabs no longer lose text after a string that ends in a password word (for example `LIKE '%password'` or `'reset the password'`); the rest of the statement and the statements after it are kept, while real passwords stay hidden.
- Clone through a group connection: when the app's saved connections could not be read for one progress check, the clone was reported as stopped for lost group consent. That check is now retried at the next poll.
- A database client that answers its version check slowly on a busy computer is no longer reported as missing: the check waits longer once before giving up, and when it does time out the message says so.
- Configuration: a variable change the server refuses with an error numbered 3000 or above (for example 3630 or 3615) now shows as refused or denied with the server's message, instead of failing with an unexpected error; the audit log records the same. Users and roles: such an error inside a group of statements is named in the message instead of being described as a lost connection.
- Messages that still told you to run a `myflames` command now name the place and control to use in the desktop app.
- Settings: the help text under a select (Clusters > Host commands, Workspace > Diagram wheel zoom speed) no longer sits flush against the select; it keeps the same small gap a field and its hint have everywhere else.

### Security fixes

- The desktop app runs on Electron 45.5.0 (Chromium 156, Node.js 24.22), up from Electron 44.11.5, for the current browser engine security fixes.
- Readyset: exporting cache definitions no longer shows the connection's password when a stray unbalanced quote earlier in a definition moved it out of its string; such a definition is hidden in the export.
- Query editor history, saved queries and the Audit log now hide passwords in the shapes listed as known issues in 3.6.0: a value written right after its keyword (`IDENTIFIED BY'x'`), MariaDB `IDENTIFIED VIA ... OR ... USING` chains, a commented-out credential clause that itself contains a comment, a password separated from its keyword by a comment after an unmatched quote, and a credential literal cut off before its closing quote.
- Local server hardening: a request length must be plain digits; a server action whose answer cannot be encoded now reports its outcome as unknown instead of refused; error lines in the backend's output carry no terminal control characters; the saved workspace session never keeps a passphrase or secret field; a malformed connection in a maintenance request is refused cleanly.
- File pickers (Import CSV, the Slow log file source and the Files local browser) refuse myflames' own private folder, so its saved-password vault and workspace database can no longer be read through them. A chosen file that is replaced afterwards by a pipe or a link is refused at once instead of holding a request open.
- The check that decides which SELECT functions are harmless now follows the server version: on MySQL 9.6 and later, `MD5`, `SHA` and `SHA1` are no longer built in, and on MySQL 5.7 the window functions do not exist, so a stored function with one of those names now needs confirmation instead of running as a read. When the version is unknown, only names built into every supported version count. On MariaDB, `PREPARE ... FROM` an expression (which MariaDB evaluates at once, for example `GET_LOCK`) is no longer treated as a read.
- The LDAP bind passwords (`authentication_ldap_simple_bind_root_pwd`, `authentication_ldap_sasl_bind_root_pwd`) are now treated as secrets everywhere. Passwords stored by earlier versions in the audit log and in saved queries are now hidden too: on first start, 3.7.0 rewrites those copies on disk with today's redaction, and saved queries are also redacted when shown.
- History, saved queries, restored editor tabs and the audit log now hide the passwords in Amazon RDS and Azure replication procedure calls (`mysql.rds_set_external_master` and its variants, `mysql.az_replication_change_master`), in `VALIDATE_PASSWORD_STRENGTH()`, in MariaDB CONNECT `OPTION_LIST` passwords and in ProxySQL `mysql_users` inserts.
- Connections: the temporary file that hands a password to the database client is now created in a private folder that is removed even when the app quits in the middle of a client call, and the desktop app gives the backend its own temporary folder, removed when it stops (and at the next start after a forced quit). Before, quitting during a query could leave a file with the typed password in the shared temporary folder. A password so long that a MariaDB client, or a MySQL client before 8.0.28, would split its option line (and print the end of it in an error) is now refused before anything is written.
- Local server: another program on the computer could keep every request worker busy by opening connections and sending nothing, so the workspace answered 503 (including Stop and Cancel) for as long as it wanted. A full server now closes the oldest connection that has not sent an authenticated request, and a request must arrive within 5 seconds. An error answer to a client that already went away no longer prints a traceback, which could hold a typed password, to the backend's error output.
- Local server: a request for a bundled file is served only when its name is a plain file name inside the app's assets folder, so on Windows a name such as `D:secret.json` can no longer read a file from another drive. Every answer, error pages included, now carries headers that stop other web pages from loading the app's files or framing them, requests that a browser marks as coming from another site are refused, and answers no longer name the Python version.
- Locks: the XA COMMIT and XA ROLLBACK commands offered for a prepared XA transaction are no longer shown when the transaction id holds a backslash, because on a session with `NO_BACKSLASH_ESCAPES` the pasted command could read as two statements. Cluster: the new primary's server UUID is checked again where the switchover statement is built.
- Printing a table report now uses a frame where scripts cannot run, and previews of report and comparison pages keep their content security policy when the page has no head section or has a header element, so external images and form submissions stay blocked.
- Desktop: every page the app creates, not only the workspace window, now follows the same navigation, redirect and window-opening rules, and WebRTC and WebTransport, which the app's local request filter cannot see, are turned off.
- Query editor: changing the client character set to one outside UTF-8 (for example `SET NAMES gbk`) could make the server read a later statement differently from what myflames checked, so a statement hidden inside text could run without the Production confirmation or past a Read-only connection. Such a change now needs confirmation like other session changes, a tab whose character set is not UTF-8 refuses text with non-ASCII characters until you run `SET NAMES utf8mb4`, and text sent after such a change in the same run is checked by the server first. A request with a custom delimiter that holds several statements and non-ASCII text is refused (run its statements with the `;` delimiter; a single procedure, function, trigger or event definition is still accepted). `SET NAMES utf8mb4` and the other UTF-8 forms run without confirmation as before.
- The workspace page sends a content security policy that blocks embedded plugins, a changed base address, framing by other pages and form posts to other sites.
- Windows: downloaded updates and the tools myflames downloads (such as MySQL Shell) now live in the machine-local profile (`%LOCALAPPDATA%`) instead of the roaming one, which can be a network share other people can write to. A staged update left in the old folder is deleted at startup without being opened. MySQL Shell is downloaded again the first time you need it; you can delete the old copy in `%APPDATA%\myflames-desktop\tools`.
- An update you download yourself is now marked as coming from the internet, so Windows (SmartScreen) and macOS (Gatekeeper) apply their usual checks when you open it.
- The desktop app refuses to start with Chromium's remote debugging switches (`--remote-debugging-port`, `--remote-debugging-pipe`), which would let any local program control the workspace.
- Windows: quitting the app runs the system `taskkill` by its full path, so a program placed earlier in `PATH` cannot stand in for it.
- Files: a remote file or folder whose name contains the saved SSH password or key passphrase is no longer rewritten to `[redacted]` in listings, so it stays openable and a server cannot use planted names to test secret guesses. Secret redaction still covers error messages.
- Files: one slow or unresponsive SSH server no longer stalls browsing of every other SSH connection, and saving or deleting an SSH connection no longer waits for a stuck listing.
- SSH tunnels now always turn off agent and X11 forwarding, whatever ~/.ssh/config sets, as the file transfer sessions already did.
- CSV and TSV exports protect against spreadsheet formulas by default: a value that starts with `=`, `+`, `-` or `@` gets a leading apostrophe, so a value stored in the database cannot run as a formula when the file is opened in a spreadsheet. This now also covers the Error log export and Copy as TSV; plain numbers such as `-5` are left as they are. In the Query editor you can still turn it off with **Protect spreadsheet formulas (CSV, TSV)**.
- Audit log: the recorded error number comes only from the mysql or MariaDB client's own error line, so a password that looks like an error message cannot become the error number, and a record whose outcome is unknown no longer keeps the server's echo of a statement that holds a password.
- Exported HTML reports: a table name, alias or SQL comment in the plan can no longer run as script when you open **Learn This Operator** from the report. The lesson no longer embeds the query text.
- Exported HTML reports cannot send anything over the network, and the lesson opened by **Learn This Operator** runs isolated from the report page, so even a future bug in a lesson could not read the report or send its contents out.
- Folder downloads and uploads count folders, not only files, toward the transfer limit: a folder-only tree on a hostile or broken SSH server now fails before anything is created instead of scanning and creating folders without bound.
- Cluster recovery can no longer stall on one node's SSH endpoint: each file read has a total deadline and the collection stops waiting for a node that does not answer, reporting it instead of waiting without limit.
- SSH sign-in cleans up the private helper folders an earlier, killed run left behind, so the one-time secret file they hold is not left on disk.

### Deprecations and removals

- The Python command line (`myflames <command>`, `python3 -m myflames`) and the `myflames-mcp` agent tools, deprecated in 3.3.3, are removed. Use the desktop app.
- myflames is no longer published to PyPI. The desktop app is the only way to install it; its backend runs on the Python 3.14 it bundles, and older Python versions are no longer supported or tested.
- The online plan demos and lessons on GitHub Pages are removed. The lessons are in the desktop app's **Learn** place.
- The MySQL Shell plugin (`contrib/mysqlsh-plugin`) is removed. It needed myflames installed from PyPI into MySQL Shell's Python; use the desktop app to explain plans.

### Packaging notes

- The workspace is built with Vite 6.4.6 (was 5.4.21). This clears nine advisories in the Vite and esbuild development servers, which never ship in the app.
- Windows build: the Visual C++ runtime DLLs bundled with the MySQL client are copied only when Windows reports a valid Authenticode signature from Microsoft Corporation; any other DLL stops the build and names the file.
- Releases are built with hash-pinned Python build tools, and the Windows installer attached to a release must be the one CI built and tested for the release commit.
