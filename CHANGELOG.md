# Changelog

The release notes for every published version are in [docs/release-notes](docs/release-notes/index.md).

This file lists the changes merged since the last release. Add an entry under [Unreleased] in the same pull request as the change, under the heading of the section it belongs to: `### New features`, `### Improvements`, `### Bug fixes`, `### Security fixes`, `### Deprecations and removals`, `### Known issues` or `### Packaging notes`. Write it for people who use myflames, the way the release notes are written (docs/DEVELOPER_REFERENCE.md, "Release notes"). When a version ships, its entries move into `docs/release-notes/X.Y.Z.md` and this section starts empty again.

## [Unreleased]

### Bug fixes

- Improves Query editor history, saved queries, restored editor tabs and the **Audit log**: they keep the text after a string that ends in a password word followed by an operator, such as `'identified by'||x`, or by a comment, such as `SELECT 'my password /* temp */', 'keep'`. A comment case near statement words such as `SET` or `ALTER` still loses that text, because it reads like SQL the app must keep hidden.

### Security fixes

- Fixed an issue where Query editor history, saved queries, restored editor tabs and the **Audit log** kept part of a password in the shapes listed as known issues in 3.7.0: text that starts with punctuation or a non-English letter right after a hidden password, and a password after a backslash-escaped quote outside any string (`IDENTIFIED BY\'x\'`).
- Fixed an issue where those stored copies kept a password built by joining string literals (`'... IDENTIFIED BY '||'x'`), or typed without quotes where a quoted password belongs (`IDENTIFIED BY x`, `SOURCE_PASSWORD = x`, `SET PASSWORD = x`, `SET GLOBAL s3_secret_key = x`). The server rejects most unquoted forms, but history kept what was typed.
- Fixed an issue where a **Readyset** cache export could show the connection's password when two stray backticks or two stray apostrophes moved a password out of its string. myflames now hides such a definition and says why.

### Known issues

- Query editor history, saved queries and the **Audit log** can still keep a password typed without quotes as a function argument or after `USING` or `REPLACE`, a password joined with `CONCAT` inside doubled quotes (`CONCAT('... IDENTIFIED BY ''', 'x', '''')`), a string joined to an expression before the password (`'MASTER_PASSWORD='||@p, 'x'`), a second string glued to a hidden password with the other quote character or after a comment, or a cut `ERROR 1231` echo in another language.
- In stored copies, a string that ends in a password word and a space, followed by an operator (`'identified by '||x`), still loses the text after it, and `identified by` in a comment or a routine's `SET password = new_value` can lose the word after it.
- A server error echoed in a language other than English can still show a password that starts with an operator and is glued to `BY` or `PASSWORD(`, and text after a hidden password that starts with `# ` or `-- ` is kept as a comment, even when it was part of the password.
