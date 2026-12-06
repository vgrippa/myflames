# Connections and files

Task guides for saved connections, topologies and moving files over SSH. A saved connection is logged in to only when it is the connection in use or is in the same topology as the connection in use; the topology is your consent.

- [Group saved connections for topology reads](howto-connections.md#group-saved-connections-for-topology-reads)
- [Open a topology and work on any server](howto-connections.md#open-a-topology-and-work-on-any-server)
- [Edit a topology](howto-connections.md#edit-a-topology)
- [Move files between your computer and a server](howto-connections.md#move-files-between-your-computer-and-a-server)
- [Import saved connections from MySQL Workbench or DBeaver](howto-connections.md#import-saved-connections-from-mysql-workbench-or-dbeaver)

## Group saved connections for topology reads

Use this when Replication, Cluster, ProxySQL or Readyset should draw the whole environment, not only the server you connected to: myflames may read other saved connections, but only ones in the same topology as the connection in use.

1. Open **Replication**, **Cluster**, **ProxySQL** or **Readyset**. The topology bar sits above **Topology** and says how cross-server reads are scoped.
2. When the bar says "No topology: myflames reads only this connection.", click **Create a topology…**. When it says saved connections are part of this topology, click **Review…** to see them, pre-ticked, with the evidence for each.
3. In the **Create a topology** sheet, name the **Topology**: the connection in use joins it (marked "This connection"). To add other saved connections, open **Review…** from the bar instead and tick the ones that belong to this environment.
4. Click **Add N to <topology>**.

![Open Cluster on a connection with no topology, click Create a topology… in the topology bar, name the topology shop-pipeline, and click Add 1 to shop-pipeline so the topology bar displays the new topology.](../screenshots/howto-connection-group.gif)

What you see: the place re-reads and draws the full topology, and the topology bar lists which topology members were read, which were not reached and which failed. When the connection you opened belongs to another topology, the bar instead offers **Add to <topology>** and **Not now**.

Good to know:

- The topology is the consent. myflames logs in with saved passwords only to saved connections in the same topology as the connection in use, never to the connection in use itself, and to nothing when the connection in use is unsaved or has no topology. Removing a connection from the topology stops those reads.
- Suggestions are found without logging in to other servers, from identities remembered when you opened a connection and from addresses the open server reports.
- You can also set or change a connection's topology directly: open **Home**, select the connection, edit its **Topology** field and click **Save connection**.

Related: [Topologies and consent](safety.md#topologies-and-consent).

## Open a topology and work on any server

Use this when your saved connections belong to one cluster or replication group and you want to open the topology once, then pick which server each view or query tab works on.

1. Open the **Connection in use** picker in the top bar.
2. Under **Topologies**, click the topology you want to open (each row shows its server count and write-safety tags). You can also open a topology directly from **Home** by clicking **Open** beside it under **Topologies** (which switches straight to the **Topology** place), or start a new topology there with **New topology…** (see [Create a topology from Home](howto-topology.md#create-a-topology-from-home)).
3. Open a single-server place such as **Server**, **Workload**, **Tuning**, **Database diagram** or **Query editor**.
4. In the **Server:** picker in the view header or the **Query editor** tab bar, keep the default server (it starts on the primary or replication source, or the first member when none is marked primary or source) or choose another member of the topology.
5. In **Query editor**, click **+** (**New query tab**) to open a tab bound to the member chosen in **Server:**; each tab shows ` · <connection>` after its name and keeps running on that server even if you later change **Server:** for new tabs.

![Open the Connection in use picker, choose a topology under Topologies to open it as one connection, open a single-server place or Query editor, and use the Server: picker and New query tab to work on individual members of the topology.](../screenshots/howto-group-open.gif)

What you see: the top bar and window status bar show `Topology <topology> · <N> servers` under the strictest write safety of the topology's members, and every single-server view header shows **Server:** alongside the member it reads (`<connection> · <host>:<port> · <ROLE>` when the role is known). **Server** views and **Query editor** keep their own **Server:** choice while the topology stays open.

Good to know:

- The strictest write safety wins across the topology: if any member in the topology is **Production**, the whole topology is **Production** and asks for confirmation before every change, even when you work on a **Development** member. The topology is **Development** only when every member is **Development**. A member with **Read-only** turned on still refuses every change on that server, and the topology row shows **Read-only** when every member is read-only.
- Only saved connections that belong to the topology appear in **Server:**. Other servers seen in the cluster or replication environment are never listed or logged in to until you save them and add them to the topology.
- An open topology lives in memory for the current window. If you switch to a single connection or reopen the app (which restores the active member as a plain connection), a **Query editor** tab that was bound to a topology member shows `This tab ran on <member>, which is not open now.` and refuses **Run**, **Run all**, **Explain** and **Run analysis** until you open the topology again or click **Use this connection** to run the tab on the connection in use.

Related: [Edit a topology](howto-connections.md#edit-a-topology), [Topologies](server.md#topologies) and [Topologies and consent](safety.md#topologies-and-consent).

## Edit a topology

Use this to rename a topology, add or remove saved connections, or delete the topology without deleting its saved connections.

1. Open the topology editor from any of three places: click **Edit topology…** beside the topology under **Topologies** in the **Connection in use** picker, click **Edit topology…** in the window status bar while a topology is open, or open **Home** and click **Edit topology…** beside the topology under **Topologies** above the **Connections** table.
2. In **Edit topology `<topology>`**, edit **Topology name** if you want to rename the topology.
3. Check or uncheck saved connections in the list to add or remove members (a connection that belongs to another topology notes `Moves it from topology <other>`), then click **Save topology**. To add topology suggestions with the matching servers pre-ticked and their evidence shown, open **Replication**, **Cluster**, **ProxySQL** or **Readyset**, click **Review…** in the topology bar above **Topology**, and click **Add `<N>` to `<topology>`**.
4. To remove the topology itself, click **Delete topology…** at the bottom of **Edit topology `<topology>`**, then click **Delete topology** in **Delete topology `<topology>`?**.

![Open Edit topology… from Topologies in the Connection in use picker, the window status bar or Home, update Topology name or check and uncheck saved connections in the list, and choose Save topology or Delete topology….](../screenshots/howto-group-edit.gif)

What you see: saving updates the topology at once across the picker, **Home** and any open topology. Deleting the topology removes only the topology; its saved connections and their saved passwords stay on this computer, and if the topology was open, its active member stays in use as a plain connection.

Good to know:

- A topology must contain between 1 and 16 saved connections: unchecking every connection (`A topology needs at least one saved connection.`), checking more than 16 (`A topology can contain at most 16 saved connections. Uncheck <N> to save.`), or leaving **Topology name** empty keeps **Save topology** disabled, and a name already used by another topology is refused.
- When you remove a member that **Server**, **Workload**, **Tuning** or **Database diagram** was viewing, those open views move to the topology's primary or source and show `<member> is not in this topology any more; its views moved to <primary>.` in the header. If you remove the active member of the open topology, the topology moves to the remaining primary or first member.
- In **Query editor**, a tab bound to a removed member does not switch servers on its own: it shows `<member> is not in this topology any more. Pick a server for this tab to run it.` and refuses **Run**, **Run all**, **Explain** and **Run analysis** until you choose a remaining member in **Pick a server…** (if the tab already had an open session, **Stop** and **Roll back** still work so you can release an open transaction).

Related: [Open a topology and work on any server](howto-connections.md#open-a-topology-and-work-on-any-server), [Group saved connections for topology reads](howto-connections.md#group-saved-connections-for-topology-reads) and [Topologies and consent](safety.md#topologies-and-consent).

## Move files between your computer and a server

Use this to copy logs, dumps or configuration files between this computer and a server over SSH, without giving myflames any new credentials.

1. Open **File transfer** in the sidebar.
2. Click **New SSH connection** (or **New** above the **SSH connections** list when you already have some).
3. Fill **Host**, **Port** and **User**, or pick a **Start from** entry: a saved database connection copies its host (and its SSH port and user when it uses an SSH tunnel), and a ~/.ssh/config alias fills **Host** with the alias, whose settings apply when connecting. Choose the sign-in under **Authentication**.
4. Click **Test connection**. On the first connection to a server, compare the fingerprint in the **Trust <host>?** sheet and click **Trust and connect**.
5. Click **Save**, then select the connection in the list.
6. Select files in **This computer** or in the server pane and click **Upload** or **Download**, or drag rows from one pane to the other.
7. Watch progress in the **Transfers** panel below the panes.

![Open File transfer, click New SSH connection, copy Host from a saved database connection with Start from, type the User and keep the SSH agent sign-in, click Test connection, compare the fingerprint under Trust dev.example? and click Trust and connect, click Save, select mysql-error.log in the server pane and click Download, then watch the transfer finish in the Transfers panel.](../screenshots/howto-file-transfer.gif)

What you see: the two panes show this computer and the server side by side; each transfer lists its progress, rate and time left when known, with **Cancel** while it runs and **Retry** after a failure.

Good to know:

- File transfer uses your own SSH config, keys and agent; it does not use the database connection in use.
- On Windows, uploads and downloads are not available yet.

Related: [File transfer and SSH](files.md).

## Import saved connections from MySQL Workbench or DBeaver

Use this to bring connections you already keep in another client into myflames, instead of typing them again.

1. Open **Home** in the sidebar.
2. In the Connections header, open the menu (the ⋯ button) and choose **Import from MySQL Workbench or DBeaver…**.
3. In **From**, choose **MySQL Workbench** or **DBeaver**.
4. Review the preview: each connection's name, endpoint, default database and SSH settings, with a note where something needs attention.
5. Tick the connections to import and click **Import N connections**.

![Open Home, open the Connections menu, choose Import from MySQL Workbench or DBeaver…, review the preview showing Reports MariaDB, click Import 2 connections, and click Done to list the imported connections.](../screenshots/howto-import-connections.gif)

What you see: the imported connections appear in the Connections table, ready to open; passwords are asked when you first connect.

Good to know:

- The import reads only Workbench's connections.xml or DBeaver's data-sources.json from their standard locations. Password stores and SSH keys are never read, so review TLS and SSH settings before connecting.
- Imported connections start with no topology: nothing logs in to them until you open one yourself or group it deliberately.
