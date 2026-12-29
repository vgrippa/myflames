# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### New features

- Adds Start/Stop host collections to **Workload > OS and eBPF**. Tick any mix of **OS statistics** (**CPU**, **Memory and swap**, **Pressure**, **Disks**, **Network**, **mysqld threads**) and **eBPF recordings** on one timeline, set **Stop by itself after** and **Sample every**, press **Start**, watch live OS trend charts and recording progress, and press **Stop** at any time to keep the OS samples and early-stop recording results collected so far.

### Improvements

- Combines **Workload > Host** and **Workload > Recordings** into one **Workload > OS and eBPF** view with one checklist, one **Start** / **Stop** control, and live charts and results on the same page. Saved recordings from earlier releases continue to open there.
- Command search (**⌘K** / **Ctrl+K**) now finds **Workload > OS and eBPF** by terms such as `ebpf`, `bpftrace`, `os stats`, `cpu`, `flame graph`, and `collect`.
- Improves host metric reading speed over SSH and reads only the OS statistic sections you ticked so live trend charts start sooner.

### Bug fixes

- **Latency recordings**: the charts of **Run queue latency**, **Block I/O latency** and **fsync by file kind** now show the calls that took 0 or 1 µs, which were counted in the totals but had no bar, and no longer show empty rows such as "3 to 4 µs" between two neighboring ranges. Recordings saved by earlier releases are shown correctly too.
- **Memory chart**: the axis now uses round binary steps, and wide axis labels are no longer cut off.
- **Service actions on MariaDB Galera nodes with a slow recovery**: Restart, Stop and Rolling restart no longer refuse a healthy node with "The service start time differs by more than 10 seconds from SQL time minus Uptime". MariaDB 10.6.28, 10.11.19, 11.4.13, 11.8.9, 12.3.3, 13.0.2 and 13.1.1, and later releases of each series, run Galera recovery before the server starts, inside the same service process, and a recovery longer than 10 seconds made the **Same server** check fail until the next restart. The check now accepts a server that started while its service was starting, when the process ID and the full hostname also match. The same check also blocked **Host** and **Recordings** on those nodes.
