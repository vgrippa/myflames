The `mf-*-grastate.dat` and `mf-*-gvwstate.dat` files are the unchanged saved
state and saved view captures used by the original recovery tests.

The `pxc-*-recovery-synthetic.txt` files are synthetic successful recovery
transcripts. They exercise the ordinary cleanup messages emitted after
`Recovered position`, including InnoDB shutdown. Versions, positions, process
IDs and generic `MY-000000` message IDs are test values, not live observations.
No server or recovery command was run to produce these transcripts.

The message formats and order were checked in the supplied PXC 8.4 source:

- `sql/mysqld.cc`: recovery calls `unireg_abort(0)` at 10706–10708; cleanup and
  exit at 2929–2932; final shutdown at 2965; Binlog end at 3118.
- `sql/sql_plugin.cc`: plugin shutdown messages at 1233 and lifecycle markers
  at 2163 and 2210.
- `storage/innobase/fts/fts0opt.cc`: FTS exit at 3005.
- `storage/innobase/srv/srv0start.cc`: InnoDB shutdown at 3151 and 3289.
- `share/messages_to_error_log.txt`: the corresponding message text.

The 8.0 transcript omits the newer Closing Connections, Plugins Shutdown,
Components Shutdown and Server-end lifecycle markers. An invocation capture
must independently establish its identity, completeness and actual exit code;
a log's shutdown message does not prove a successful exit.

The `real/` folder contains the unchanged recovery transcripts and stopped
node files recorded on 2026-11-27. Its [README](real/README.md) identifies the
server versions, recovered positions and capture limits. Tests use those
transcripts directly, including their benign startup warnings; derived
membership and conflicting-position cases are constructed in the test module.
