# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### New features

- Adds a right-click menu to every topology, database, server and SSH connection in Home > **Connections**, in List, Grid and Stack (also with Shift+F10 or the menu key): the item's key facts, then its actions, with **Show details** last. A single click only selects; a double click still uses the connection.
- Adds **Settings > Workspace > Hide secret parameter values** (on by default) to control whether **Parameters** and **Compare servers** show the values of secret variables such as `wsrep_sst_auth` and `report_password` on screen. Exports and snapshots always hide them. While hidden, **Compare servers** still tells you whether a secret is the same on both servers.
- Adds each member's last seen state (such as **Synced**) and when it was seen to **Topology > Cluster actions**. A Galera or Percona XtraDB Cluster node that you stopped keeps its row, its SSH link and **Start / Rejoin…**, with **Restart…** and **Stop…** shown but unavailable while it cannot be reached.
- Adds right-click menus (also with Shift+F10 or the menu key) to **Locks**, plan chart operators (**Visual Explain**, **Flame graph**, **Execution tree**, **Bar chart**), **Users and roles**, **Replication**, **Investigations**, **Query editor** history, sidebar **Open plans**, **Schema versions**, **Readyset**, **ProxySQL**, **Topology** (**Map**, **Members**, drift tables) and **Cluster** cards and tables. Right-clicking selected text keeps the browser's **Copy** menu.

### Improvements

- Every sheet and dialog has a close button at its top right, on macOS, Windows and Linux, and says why when closing is blocked (such as while a request is pending). The bottom **Cancel** stays only in reviews that change a server or delete something, and in confirmations that would discard unsaved work.
- The **Connection in use** picker now groups choices under **Topologies**, **Database connections** and **Not saved**, marks the active entry with **In use**, and adds **Search connections** when more than eight items exist.
- Home > **Connections** **List** view shows one category at a time (**Topologies**, **Servers**, **Databases** or **SSH**) and remembers your choice, hiding empty categories other than **Databases** and linking to another category when search finds matches.
- **Parameters** shortens inspector recommendations with a **Why** disclosure and simplifies the parameter change review sheet, moving policy and permission notes into an **About this change** popover and disabling confirmation as **No change** when the value already matches.
- Shortened empty states, hints and labels across **Health**, **Host**, **InnoDB**, **Error log**, **Locks**, **Maintenance**, **Users and roles**, **Tuning**, **Schema versions** and **Topology** legends, keeping longer explanations in tooltips and inspectors.
- **Read members** on **Topology > Cluster actions** reads the members in place, replacing the **Read the Map** link that sent you to another screen.
- The Galera **Recovery advisor** is compact: one card per node with its state, position and main action, the other actions under **More**, and each missing check listed once.
- After you switch connections, a view no longer shows the previous server's report: it says it was not read on the connection in use yet, offers the view's own read, and shows the old report only if you ask.
- **Workload > Recordings** shows whether a recording is running on the host in one line, and opens SSH only when you click **Check this host** or **Open SSH session**.
- **Refresh all** shows a short count in the top bar that is never cut off; the views being read and the failed views are in its tooltip and list.
- The **In use** bar in Home > **Connections** scrolls with the list instead of floating over it.

### Bug fixes

- Fixed an issue where **Import CSV** could stop an import that had already started when several other imports were being checked at the same time, or check the write policy twice when you clicked **Import** twice.
- Fixed an issue where **Topology > Cluster** still listed a stopped Galera or PXC node as read after an earlier successful discovery. The topology bar now shows **not reached** when the current cluster membership proves the node is outside the component.
- Fixed an issue where the header of **Server > Health** for a group connection drew **Auto-refresh** over the member's name and cut off **Refresh**. The member picker now has its own row, and its label no longer repeats the address.
- Fixed an issue where the **Connection in use** picker showed the topology or another member instead of the server the current place reads, repeated its address when already in the name, or offered the session password field for another member.
- Fixed an issue where **Compare servers** and **Parameters** hid `wsrep_start_position` and other replication positions (UUID and sequence number, GTID sets) as if they were passwords.
- Fixed an issue where **Start / Rejoin…**, **Restart…**, **Stop…** and **Rolling restart…** could go ahead when a member's saved cluster state could not be read. They now refuse and ask you to run **Read members** or re-save **Node access** first.
- Fixed an issue where **Workload > Recordings** said "Read host to open its SSH session." for a connection whose SSH connection was already linked.
- Fixed an issue where the **ClusterSet** sheets for removing a cluster, creating a replica cluster, changing routing, switching the primary cluster and failing over named the MySQL Shell call in JavaScript spelling instead of the Python spelling the reviewed statements use.

### Security fixes

- Cluster action reviews refuse MySQL Router targets, check again in the session that sends the change, and direct you to an existing saved connection when it already identifies the server.
- A change you confirm (a parameter change, **Kill**, **Kill sessions**, a CSV import or a reviewed server action) is sent only to the connection you reviewed it on: if you switch members while myflames checks the connection's write policy, nothing is sent and you review the change again. An **Import CSV** review that you cancel, leave or check again can no longer be applied.
- Remote management sign-ins that you start (**Read host**, **Check this host**, **Record**) are tied to the SSH connection and host keys that were checked: if the link, the SSH connection or its trusted host keys change in between, nothing signs in. Saved node state is kept only from reads of that connection itself, and revealed secret parameter values come only from live reads.
