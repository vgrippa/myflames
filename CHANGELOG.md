# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals`, `### Known issues` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### Security fixes

- The desktop app runs on Electron 45.5.0 (Chromium 156, Node.js 24.22), up from Electron 44.11.5, for the current browser engine security fixes.

### Packaging notes

- The workspace is built with Vite 6.4.6 (was 5.4.21). This clears two advisories in the Vite development server, which never ships in the app.
