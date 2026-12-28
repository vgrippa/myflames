# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### Bug fixes

- **Service actions on MariaDB Galera nodes with a slow recovery**: Restart, Stop and Rolling restart no longer refuse a healthy node with "The service start time differs by more than 10 seconds from SQL time minus Uptime". MariaDB 10.6.28, 10.11.19, 11.4.13, 11.8.9, 12.3.3, 13.0.2 and 13.1.1, and later releases of each series, run Galera recovery before the server starts, inside the same service process, and a recovery longer than 10 seconds made the **Same server** check fail until the next restart. The check now accepts a server that started while its service was starting, when the process ID and the full hostname also match.
