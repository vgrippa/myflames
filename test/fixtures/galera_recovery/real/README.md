These files are unchanged lab captures supplied for the recovery regression
tests on 2026-11-27. The recording notes report complete stdout and stderr
and exit status 0 for each direct recovery invocation. Exit status is external
capture metadata; neither a recovered-position line nor a shutdown line
proves it.

| Capture | Recorded context | Recovered position |
| --- | --- | --- |
| `mariadb-11.8-wsrep-recover.txt` | MariaDB 11.8.9, direct `mariadbd --wsrep-recover` after SIGKILL of a member of a three-node cluster | `5f09dce9-e401-11f1-8370-8b870225b6fc:153` |
| `pxc-8.4-wsrep-recover.txt` | PXC 8.4.11-12.1, direct `mysqld --wsrep-recover` after container shutdown timed out and killed the node during its maintenance transition delay | `a9ba9617-ea73-11f1-9750-620d7aed1bfb:35` |

The matching `*-grastate.dat` files have sequence number -1 and
`safe_to_bootstrap: 0`. The matching `*-gvwstate.dat` files retain three
members and Primary view sequence 5. The MariaDB view's representative UUID
matches the earlier sequence-3 capture in `../mf-galera-1-gvwstate.dat`.

Both recovery logs contain the normal warning about skipping buffer-pool
dump/restore during wsrep recovery. MariaDB also logs an optional io_uring
failure followed by an AIO fallback; PXC logs optional NUMA policy failures.
These warnings must not hide a successfully recovered position. PXC's Before
and After binlog recovery checkpoints both equal its final position in this
capture.

The real runs used the images' default log destinations. They establish the
message formats, not execution of the generated recovery command. The advisor
now specifies `--disable-log-error` to select stderr explicitly, following the
server option parsers and MariaDB's packaged recovery helper. No server was
started to produce or validate that command in this patch.

The recording notes also report that `galera_recovery` produced no position
and exited 0 inside the MariaDB container without systemd. Empty output remains
unknown even with successful capture metadata; there is no transcript file for
that empty observation.

Rolling membership tests combine the original sequence-3 and sequence-5
MariaDB files with explicitly constructed sequence-7 views. The new incarnation
`74e9655a-e904-11f1-8dc0-4382b40438e6` was reported after the original
`74e9655a-e904-11f1-8dbf-4382b40438e6` restarted. The sequence-7 test view and
the representative-crash scenario are derived test data, not additional raw
captures in this folder. Synthetic PXC cleanup transcripts remain in the
parent folder and are documented separately there.
