#!/usr/bin/env bash
# scripts/cluster-matrix.sh
#
# Bring up three 3-node clusters in Docker for building and testing cluster
# views: MariaDB Galera, Percona XtraDB Cluster and MySQL InnoDB Cluster (with
# MySQL Router), plus a ProxySQL in front of Galera and InnoDB Cluster, seed
# accounts and a small testdb, and create saved myflames connections to every
# node in an ISOLATED home (never the real ~/.myflames). For development only:
# the servers are throwaway and mf_admin has ALL PRIVILEGES.
#
# Usage:
#   scripts/cluster-matrix.sh up [galera|pxc|codership|ic|proxysql|all] [--version V] [--arbitrator] [--segments] [--ssh] [--ssh-exec]
#                                                        start, form, seed, wait healthy (idempotent)
#   scripts/cluster-matrix.sh down [galera|pxc|codership|ic|proxysql|all]  remove containers, data volumes and networks
#   scripts/cluster-matrix.sh status                     one line per node with its cluster state
#   scripts/cluster-matrix.sh check [CLUSTER...]         health gate per cluster (exit 1 when unhealthy)
#   scripts/cluster-matrix.sh profiles [--home DIR] [LAB...]  saved connections with passwords in DIR
#   scripts/cluster-matrix.sh env                        print the matrix as JSON
#   scripts/cluster-matrix.sh fail NAME                  docker stop one node (galera-2, ic-1, proxysql, ...)
#   scripts/cluster-matrix.sh crash NAME                 docker kill -s KILL one galera/pxc node (no clean
#                                                        shutdown: grastate.dat keeps seqno -1)
#   scripts/cluster-matrix.sh recover NAME               start the node again and rejoin it (handles a
#                                                        crashed node: crash recovery, then IST or SST)
#   scripts/cluster-matrix.sh exec-up NAME               start the exec container of a STOPPED galera/pxc node
#                                                        (needs up --ssh-exec; refused while the node runs)
#   scripts/cluster-matrix.sh exec-down NAME             remove that exec container (the data volume stays)
#   scripts/cluster-matrix.sh fixtures STATE [CLUSTER...] [--out DIR]
#                                                        record cluster outputs as JSON fixtures
#
# up options (galera and pxc only; each is recorded in the lab state, so a
# plain up keeps it and down clears it):
#   --version V   galera: 10.11, 11.4, 11.8 (default) or 12.3 (mariadb:12.3,
#                 the newest official mariadb 12 tag on Docker Hub, 12.3.4 as
#                 of 2026-11); pxc: 5.7, 8.0 or 8.4 (default). One version of a
#                 cluster at a time under the existing container, network,
#                 volume and port names; a different version than the recorded
#                 one is refused until down removes the volumes. env, status,
#                 check, profiles and fixtures report the running version.
#   --arbitrator  two data nodes (1 and 2) plus a Galera arbitrator (garbd) in
#                 its own container mf-<cluster>-arb on the cluster network
#   --segments    nodes 1-2 in gmcast.segment 0, node 3 in segment 1
#   --ssh         an sshd sidecar per node (mf-<node>-sshd, host port = node
#                 port + 10, bound to 127.0.0.1) with the node's data volume
#                 mounted read-only at /data, key-only login as user mflab with
#                 the lab key (below), and a saved SSH
#                 connection per node in profiles, so grastate.dat and
#                 gvwstate.dat are readable over SFTP. The key is always the
#                 lab's own ($CLUSTER_LAB/home/ssh/cluster-ssh-key): profiles
#                 --home DIR copies that pair into DIR/ssh (mode 600/644,
#                 replacing any other key there) and never generates another.
#   --ssh-exec    for recovery tests on a stopped node: an exec container per
#                 node (mf-<node>-exec), started only on demand by
#                 `exec-up NAME` and only while mf-<node> is stopped (exec-up
#                 refuses a running node: two servers must never share a
#                 datadir; fail NAME first). It is built locally (mf-<cluster>-
#                 exec:<version>) from the cluster's own server image, so
#                 mysqld/mariadbd and the Galera provider are present, plus
#                 openssh-server. The node's data volume is mounted READ-WRITE
#                 at /var/lib/mysql (the path the server uses), sshd listens on
#                 127.0.0.1 at node port + 20 (galera-1 34121, pxc-1 34221),
#                 key-only login as the image's own server account (mysql in
#                 both the MariaDB and the PXC image) with the lab key. The
#                 login IS the server account, not a mflab alias with a shared
#                 uid and not a sudo rule: mysqld uses --user only when started
#                 as root, and the product's recovery row runs over SSH as this
#                 login, so the recovery command (mariadbd/mysqld
#                 --wsrep-recover --datadir=/var/lib/mysql ...) runs as the
#                 owner of the datadir files with no sudo, tty or PATH problem,
#                 and the login gets no root. The server binaries are
#                 linked into /usr/local/bin for non-interactive logins. up
#                 starts no exec container; recover, up and exec-down remove
#                 it before a node starts again. profiles saves a connection
#                 cluster-<node>-exec (starting folder /var/lib/mysql) only for
#                 a cluster brought up with --ssh-exec.
#
# Clusters (everything binds to 127.0.0.1; containers, networks and data
# volumes are named after the node, e.g. mf-galera-1 and mf-galera-1-data):
#   galera  mariadb:11.8 by default (Galera 4, rsync SST), --version also 10.11,
#           11.4 or 12.3                            mf-galera-1..3  ports 34101-34103
#           network mf-galera-net, wsrep_cluster_name mf_galera, nodes galera-1..3
#   pxc     percona/percona-xtradb-cluster:8.4 by default, --version also 5.7, 8.0
#           (5.7 is linux/amd64 only and runs under emulation on arm64)
#                                                       mf-pxc-1..3     ports 34201-34203
#           network mf-pxc-net, cluster mf_pxc, nodes pxc-1..3; cluster traffic
#           is encrypted with one CA and server certificate shared by all nodes
#           (volume mf-pxc-certs, config volume mf-pxc-conf)
#   ic      mysql:8.4 InnoDB Cluster            mf-ic-1..3      ports 34301-34303
#           network mf-ic-net, cluster mfcluster made with the mysqlsh inside the
#           image in Python mode (configure_instance, create_cluster,
#           add_instance with clone),
#           report_host = container name; MySQL Router mf-ic-router on 34306
#           (read/write) and 34307 (read only). Docker Hub has no
#           mysql/mysql-router:8.4 tag (and Oracle's community-router:8.4 is
#           amd64 only), so when that image is missing for this architecture
#           the router image is built locally (mf-mysql-router:8.4) from
#           mysql:8.4 with mysql-router-community from the mysql-tools
#           repository the image already configures; without either, the
#           router is skipped with a warning.
#   proxysql  proxysql/proxysql:3.0.11 (ProxySQL 3.0.11, arm64 and amd64)  mf-proxysql
#           Admin interface 36032, MySQL interface 36033; attached to
#           mf-galera-net and mf-ic-net, so it starts after galera and ic (up all
#           does that; up proxysql needs both taking writes). Admin users: the
#           default admin, which ProxySQL only lets in from inside the container,
#           and radmin for remote logins. The monitor logs in as mf_monitor,
#           created once on each cluster (Galera: no privilege, since @@wsrep_*
#           and INFORMATION_SCHEMA.GLOBAL_STATUS need none on MariaDB; InnoDB
#           Cluster: REPLICATION CLIENT and SELECT on
#           performance_schema.replication_group_members and
#           replication_group_member_stats). Hostgroups: mysql_galera_hostgroups
#           writer 10, backup writer 11, reader 12, offline 19 (one writer,
#           backup writers also read); mysql_group_replication_hostgroups writer
#           30, backup writer 31, reader 32, offline 39 (the primary writes, the
#           secondaries read; use_ssl=1, since caching_sha2_password needs TLS
#           for a first login). Frontend user mf_admin, default hostgroup 30.
#           Query rules: 10 sends statements tagged /* galera */ to 10, 20 sends
#           SELECT ... FOR UPDATE to 30, 30 sends other SELECTs to 32; the rest
#           goes to 30. up writes the servers, hostgroups and rules once (on a
#           new data volume) and refreshes the passwords every time, so changes
#           made through Admin survive; down proxysql starts over. Each up then
#           sends a few reads through the MySQL interface, so
#           stats_mysql_connection_pool and stats_mysql_query_digest have rows.
#
# Galera and PXC nodes are recreated on their data volume whenever they start,
# so the bootstrap flag is never left on a node that rejoins (a restarted node
# always joins through IST or SST), and every node is given the full
# wsrep_cluster_address. When no node is running, up bootstraps from the node
# grastate.dat marks safe_to_bootstrap, else the highest seqno (after a crash,
# when grastate.dat says -1, the seqno InnoDB recovery reports with
# --wsrep-recover); it refuses when no position is known. InnoDB Cluster nodes
# restart with Docker (needed by clone) and rejoin on start; after a complete
# outage up runs dba.reboot_cluster_from_complete_outage.
#
# Accounts on every node (created once, replicated by the cluster): root, mf_admin
# (ALL WITH GRANT OPTION), mf_read (SELECT, PROCESS, REPLICATION CLIENT, SHOW VIEW
# on *.*; SELECT on *.* covers performance_schema.replication_group_* and the
# mysql_innodb_cluster_metadata schema). Passwords are random, in
# CREDS_FILE (chmod 600), and reach servers through the container environment
# or stdin, never a command line.
#
# ProxySQL's passwords (PROXYSQL_ADMIN_PASSWORD for radmin,
# PROXYSQL_MONITOR_PASSWORD for mf_monitor) are added to the same file by the
# first up proxysql.
#
# Saved connections (profiles): cluster-galera-1..3, cluster-pxc-1..3,
# cluster-ic-1..3 and cluster-ic-router-rw, user mf_admin, type development,
# ssl_mode PREFERRED, password remembered (vault backend), and, while
# mf-proxysql runs, proxysql-admin (127.0.0.1:36032, user radmin, same
# settings). profiles refuses a home that is, contains, or stores into your real
# home or ~/.myflames, then smokes each one with the workspace's Health read
# (/api/live/health -> health.health_report; proxysql-admin: the read the
# workspace's ProxySQL place makes, /api/live/proxysql, since ProxySQL Admin
# answers neither the server views nor the Query editor). An optional lab
# selection (positional LAB..., or MYFLAMES_LIVE_LABS_ONLY, which
# scripts/live-tests.sh exports per lane; comma- or space-separated) restricts
# the saved profiles and the smokes to those labs, and then any selected smoke
# that does not complete with a pass fails the command; with no selection
# every lab is saved and smoked as before.
#
# fixtures STATE writes one JSON file per node (name: CLUSTER-STATE-NODE[-ROLE].json)
# with the raw outputs a cluster view needs: identity (@@version, @@version_comment),
# wsrep status, variables, tables and plugins (Galera, PXC), or the
# replication_group_* tables, group_replication variables and status and the
# mysql_innodb_cluster_metadata views (InnoDB Cluster, plus the mysqlsh status
# and the router routing), with secret-like values redacted. STATE is a word
# such as healthy, degraded or recovered. Default DIR: test/fixtures/cluster.
#
# Settings (environment):
#   CLUSTER_LAB     runtime state, logs, credentials (default local/cluster-matrix, gitignored)
#   CREDS_FILE      default $CLUSTER_LAB/credentials.env
#   MYFLAMES_HOME   isolated HOME for profiles (default $CLUSTER_LAB/home; --home wins)
#   MYFLAMES_SRC    myflames checkout used for profiles and the smoke (default this checkout)
#   MYFLAMES_LIVE_LABS_ONLY   lab selection for profiles (comma- or space-separated)
#
# Requirements: Docker, openssl, python3, ssh-keygen (only --ssh needs
# ssh-keygen). Memory: about 6 GB for all three clusters (ProxySQL adds about
# 100 MB).

set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
LAB="${CLUSTER_LAB:-$REPO/local/cluster-matrix}"
CREDS_FILE="${CREDS_FILE:-$LAB/credentials.env}"
MYFLAMES_HOME="${MYFLAMES_HOME:-$LAB/home}"
MYFLAMES_SRC="${MYFLAMES_SRC:-$REPO}"
STATE="$LAB/state"
LOGS="$LAB/logs"
IC_IMAGE="mysql:8.4"
ROUTER_OFFICIAL="mysql/mysql-router:8.4"
ROUTER_LOCAL="mf-mysql-router:8.4"
PROXYSQL_IMAGE="proxysql/proxysql:3.0.11"
PROXYSQL_ADMIN_USER="radmin"
PROXYSQL_MONITOR_USER="mf_monitor"
CLUSTERS="galera pxc ic"
ALL_GROUPS="galera pxc ic proxysql"
ALL_NODES="galera-1 galera-2 galera-3 pxc-1 pxc-2 pxc-3 ic-1 ic-2 ic-3 ic-router proxysql"
# The Galera and PXC versions up --version accepts. 12.3 is the newest official
# mariadb 12 tag in the image's major.minor convention (mariadb:12.3 is 12.3.4
# on Docker Hub as of 2026-11); mariadb:12.3.4 is also published.
GALERA_VERSIONS="10.11 11.4 11.8 12.3"
GALERA_DEFAULT_VERSION="11.8"
PXC_VERSIONS="5.7 8.0 8.4"
PXC_DEFAULT_VERSION="8.4"
CODERSHIP_VERSIONS="8.0.42"
CODERSHIP_DEFAULT_VERSION="8.0.42"
SSHD_IMAGE="mf-cluster-sshd:2"

log() { echo "[cluster-matrix] $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

# --- names ---------------------------------------------------------------
cluster_of() { case "$1" in galera-[123]) echo galera ;; pxc-[123]) echo pxc ;; codership-[123]) echo codership ;; ic-[123]|ic-router) echo ic ;; proxysql) echo proxysql ;; *) return 1 ;; esac; }
valid_node() { cluster_of "$1" > /dev/null 2>&1 || die "unknown node '$1' (known: $ALL_NODES codership-1 codership-2 codership-3)"; }
valid_cluster() { case "$1" in galera|pxc|codership|ic|proxysql) ;; *) die "unknown cluster '$1' (known: $ALL_GROUPS codership all)" ;; esac; }
cname() { echo "mf-$1"; }
volume() { echo "mf-$1-data"; }
network() { echo "mf-$1-net"; }
nodes() { echo "$1-1 $1-2 $1-3"; }
idx() { echo "${1##*-}"; }
port() {
  case "$1" in
    galera-*) echo $((34100 + $(idx "$1"))) ;;
    pxc-*) echo $((34200 + $(idx "$1"))) ;;
    codership-*) echo $((34400 + $(idx "$1"))) ;;
    ic-router) echo 34306 ;;
    ic-*) echo $((34300 + $(idx "$1"))) ;;
    proxysql) echo 36032 ;;   # Admin; the MySQL interface is 36033
  esac
}
# cluster_version CLUSTER: the Galera/PXC/Codership version up brought the cluster up
# with (recorded by up --version in $STATE), else the default. One version of a
# cluster at a time; down removes the record.
cluster_version() {
  local d
  case "$1" in galera) d="$GALERA_DEFAULT_VERSION" ;; pxc) d="$PXC_DEFAULT_VERSION" ;; codership) d="$CODERSHIP_DEFAULT_VERSION" ;; *) return 1 ;; esac
  if [ -f "$STATE/$1.version" ]; then cat "$STATE/$1.version"; else echo "$d"; fi
}
wsrep_image() {
  case "$1" in
    galera) echo "mariadb:$(cluster_version galera)" ;;
    pxc) echo "percona/percona-xtradb-cluster:$(cluster_version pxc)" ;;
    codership) echo "codership/mysql-galera:$(cluster_version codership)" ;;
  esac
}
image_of() { case "$(cluster_of "$1")" in galera) wsrep_image galera ;; pxc) wsrep_image pxc ;; codership) wsrep_image codership ;; ic) echo "$IC_IMAGE" ;; proxysql) echo "$PROXYSQL_IMAGE" ;; esac; }
group_image() { case "$1" in proxysql) echo "$PROXYSQL_IMAGE" ;; *) image_of "$1-1" ;; esac; }
# Images published for linux/amd64 only run under emulation on arm64 hosts.
cluster_platform_args() {
  if [ "$1" = pxc ] && [ "$(cluster_version pxc)" = 5.7 ]; then echo "--platform linux/amd64"; fi
  if [ "$1" = codership ]; then echo "--platform linux/amd64"; fi
}
node_platform_args() { cluster_platform_args "$(cluster_of "$1")"; }
# data_nodes CLUSTER: the data nodes the cluster runs in the current layout
# (two with --arbitrator, else all three).
data_nodes() { [ -f "$STATE/$1.arbitrator" ] && echo "$1-1 $1-2" || echo "$1-1 $1-2 $1-3"; }
arb_name() { echo "mf-$1-arb"; }
sshd_port() { echo $(($(port "$1") + 10)); }
exec_port() { echo $(($(port "$1") + 20)); }
exec_cname() { echo "$(cname "$1")-exec"; }
# lab_ssh_key: the lab's own SSH key pair (--ssh, --ssh-exec), generated once
# into the lab home. Every sidecar authorizes this key.
lab_ssh_key() { echo "$LAB/home/ssh/cluster-ssh-key"; }
# ssh_key: the key path in the home in use: the lab key itself in the lab home,
# a copy of it (ensure_ssh_key) in a profiles --home DIR.
ssh_key() { echo "$MYFLAMES_HOME/ssh/cluster-ssh-key"; }
# cluster_address CLUSTER: gcomm://<data nodes>[,<arbitrator>] for the current
# layout. The arbitrator is a lightweight member: it counts in
# wsrep_cluster_size and is in the nodes' address so they can reach it.
cluster_address() {
  local c="$1" n a=""
  for n in $(data_nodes "$c"); do a="${a:+$a,}$(cname "$n")"; done
  [ -f "$STATE/$c.arbitrator" ] && a="$a,$(arb_name "$c")"
  echo "gcomm://$a"
}
# gmcast_segment NAME: 0 for nodes 1-2, 1 for node 3 (--segments layout).
gmcast_segment() { case "$(idx "$1")" in 3) echo 1 ;; *) echo 0 ;; esac; }
# opt_line CLUSTER: the recorded up options as key=value pairs (for env).
opt_line() {
  local c="$1" a=0 s=0 k=0 x=0
  [ -f "$STATE/$c.arbitrator" ] && a=1
  [ -f "$STATE/$c.segments" ] && s=1
  [ -f "$STATE/$c.ssh" ] && k=1
  [ -f "$STATE/$c.sshexec" ] && x=1
  echo "arbitrator=$a segments=$s ssh=$k sshexec=$x"
}
client() { [ "$(cluster_of "$1")" = galera ] && echo mariadb || echo mysql; }
is_up() { docker ps --format '{{.Names}}' | grep -Fxq "$(cname "$1")"; }
exists() { docker ps -a --format '{{.Names}}' | grep -Fxq "$(cname "$1")"; }
# IPv4-only networks: Docker here may enable IPv6 on new networks, names then
# resolve to an IPv6 address first, and Galera listens on IPv4 only
# (gmcast "Connection refused" while joining).
ensure_network() {
  docker network inspect "$(network "$1")" > /dev/null 2>&1 || docker network create --ipv6=false "$(network "$1")" > /dev/null
}
has_volume() { docker volume inspect "$(volume "$1")" > /dev/null 2>&1; }
selected_clusters() {
  if [ "$#" -eq 0 ] || [ "$1" = all ]; then echo "$ALL_GROUPS"; return 0; fi
  local c; for c in "$@"; do valid_cluster "$c"; done; echo "$*"
}

# --- credentials and SQL ---------------------------------------------------
load_creds() {
  [ -f "$CREDS_FILE" ] || create_creds
  # shellcheck disable=SC1090
  . "$CREDS_FILE"
}
create_creds() {
  mkdir -p "$(dirname "$CREDS_FILE")"
  chmod 700 "$LAB"
  ( umask 077
    printf 'ROOT_PASSWORD=%s\nMF_ADMIN_PASSWORD=%s\nMF_READ_PASSWORD=%s\n' \
      "$(openssl rand -hex 12)" "$(openssl rand -hex 12)" "$(openssl rand -hex 12)" > "$CREDS_FILE" )
  chmod 600 "$CREDS_FILE"
}

# sqlx NAME USER PASSWORD [client args]: SQL on stdin; the password travels in
# the container environment, never on a command line.
sqlx() {
  local n="$1" user="$2" pw="$3"; shift 3
  ( export MYSQL_PWD="$pw"; docker exec -i -e MYSQL_PWD "$(cname "$n")" "$(client "$n")" -u"$user" "$@" )
}
rootsql() { sqlx "$1" root "$ROOT_PASSWORD" "${@:2}"; }
# rq NAME SQL: one query, tab-separated rows. stdin is /dev/null: docker exec -i
# would otherwise consume the input of a surrounding `while read` loop.
rq() { local n="$1"; shift; rootsql "$n" --batch --skip-column-names -e "$*" < /dev/null 2> /dev/null; }
gvar() { rq "$1" "SHOW GLOBAL STATUS LIKE '$2'" | cut -f2; }

wait_ready() {   # wait_ready NAME SECONDS
  local n="$1" limit="${2:-240}" i
  for i in $(seq 1 "$limit"); do
    if is_up "$n" && ( export MYSQL_PWD="$ROOT_PASSWORD"; docker exec -e MYSQL_PWD "$(cname "$n")" "$(client "$n")" \
        -uroot -h127.0.0.1 --protocol=TCP -e "SELECT 1" > /dev/null 2>&1 ); then
      log "$n accepts connections (${i}s)"; return 0
    fi
    # A container with no restart policy that exited will not come back.
    if ! is_up "$n" && [ "$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$(cname "$n")" 2> /dev/null)" = no ]; then
      log "$n exited:"; docker logs --tail 30 "$(cname "$n")" >&2 2>&1 || true; return 1
    fi
    sleep 1
  done
  log "$n did not accept connections within ${limit}s:"; docker logs --tail 30 "$(cname "$n")" >&2 2>&1 || true
  return 1
}

# --- Galera and PXC --------------------------------------------------------
wsrep_line() {   # size status state for one node, "-" when unreadable
  local n="$1" out
  out="$(rq "$n" "SELECT MAX(IF(VARIABLE_NAME='wsrep_cluster_size',VARIABLE_VALUE,NULL)), MAX(IF(VARIABLE_NAME='wsrep_cluster_status',VARIABLE_VALUE,NULL)), MAX(IF(VARIABLE_NAME='wsrep_local_state_comment',VARIABLE_VALUE,NULL)) FROM $( [ "$(cluster_of "$n")" = galera ] && echo information_schema.GLOBAL_STATUS || echo performance_schema.global_status) WHERE VARIABLE_NAME IN ('wsrep_cluster_size','wsrep_cluster_status','wsrep_local_state_comment')" || true)"
  [ -n "$out" ] && echo "$out" | tr '\t' ' ' || echo "- - -"
}
wait_synced() {   # wait_synced NAME SECONDS
  local n="$1" limit="${2:-300}" i line
  for i in $(seq 1 "$limit"); do
    if is_up "$n"; then
      line="$(wsrep_line "$n")"
      case "$line" in *" Primary Synced") log "$n synced ($line, ${i}s)"; return 0 ;; esac
    else
      log "$n stopped while joining:"; docker logs --tail 40 "$(cname "$n")" >&2 2>&1 || true; return 1
    fi
    sleep 1
  done
  log "$n not synced within ${limit}s ($(wsrep_line "$n"))"; docker logs --tail 40 "$(cname "$n")" >&2 2>&1 || true
  return 1
}

# grastate VOLUME-NODE: prints "safe seqno" from the node's grastate.dat ("0 -1" when absent).
grastate() {
  local n="$1" g
  # shellcheck disable=SC2046
  g="$(docker run --rm $(node_platform_args "$n") -v "$(volume "$n"):/d" --entrypoint cat "$(image_of "$n")" /d/grastate.dat 2> /dev/null || true)"
  local safe seq
  safe="$(echo "$g" | awk -F': *' '$1=="safe_to_bootstrap"{print $2}')"
  seq="$(echo "$g" | awk -F': *' '$1=="seqno"{print $2}')"
  echo "${safe:-0} ${seq:--1}"
}

# recovered_seqno NODE: the last committed seqno InnoDB recovery reports for the
# node's data volume (mysqld --wsrep-recover in a throwaway container; the node
# must not be running), or -1 when it cannot be told.
recovered_seqno() {
  local n="$1" out
  if [ "$(cluster_of "$n")" = galera ]; then
    # shellcheck disable=SC2046
    out="$(docker run --rm --user mysql -v "$(volume "$n"):/var/lib/mysql" --entrypoint mariadbd "$(wsrep_image galera)" \
      $(galera_args "$n") --wsrep-recover 2>&1 || true)"
  else
    local c; c="$(cluster_of "$n")"
    # shellcheck disable=SC2046
    out="$(docker run --rm $(cluster_platform_args "$c") --user mysql -v "$(volume "$n"):/var/lib/mysql" --entrypoint sh "$(wsrep_image "$c")" -c \
      'mysqld --wsrep-recover --log-error-verbosity=3 --log-error=/tmp/recover.log --innodb-buffer-pool-size=64M > /dev/null 2>&1; cat /tmp/recover.log' \
      2>&1 || true)"
  fi
  out="$(echo "$out" | sed -n 's/.*Recovered position: *[0-9a-fA-F-]*:\(-\{0,1\}[0-9][0-9]*\).*/\1/p' | tail -1)"
  echo "${out:--1}"
}

# pick_bootstrap CLUSTER: the node to bootstrap a stopped Galera/PXC cluster
# from: the one grastate.dat marks safe_to_bootstrap, else the highest seqno,
# taken from grastate.dat or, after a crash (seqno -1), from InnoDB recovery.
# Refuses when no node with data has a known position.
pick_bootstrap() {
  local c="$1" n best="" bestseq=-1 safe seq any=0
  for n in $(nodes "$c"); do
    has_volume "$n" || continue
    any=1
    read -r safe seq <<< "$(grastate "$n")"
    if [ "$safe" = 1 ]; then echo "$n"; return 0; fi
    if [ "$seq" = -1 ]; then
      seq="$(recovered_seqno "$n")"
      log "$n: grastate seqno -1 (not shut down cleanly); recovered seqno $seq"
    fi
    if [ "$seq" -gt "$bestseq" ]; then best="$n"; bestseq="$seq"; fi
  done
  if [ "$any" = 0 ]; then echo "$c-1"; return 0; fi
  if [ -z "$best" ]; then
    log "$c: no node's last position is known, so the most advanced node cannot be chosen."
    log "$c: start over with '$0 down $c' (the data volumes are removed) or mark one node's grastate.dat safe_to_bootstrap: 1."
    return 1
  fi
  echo "$best"
}

mark_safe_to_bootstrap() {
  local n="$1"
  has_volume "$n" || return 0
  # shellcheck disable=SC2046
  docker run --rm $(node_platform_args "$n") --user mysql -v "$(volume "$n"):/d" --entrypoint sh "$(image_of "$n")" -c \
    '[ ! -f /d/grastate.dat ] || sed -i "s/^safe_to_bootstrap: 0/safe_to_bootstrap: 1/" /d/grastate.dat' > /dev/null
}

pxc_certs() {   # one CA and one server certificate for every PXC node
  local img; img="$(wsrep_image pxc)"
  # shellcheck disable=SC2046
  if docker volume inspect mf-pxc-certs > /dev/null 2>&1 && \
     docker run --rm $(cluster_platform_args pxc) -v mf-pxc-certs:/cert --entrypoint test "$img" -s /cert/server-cert.pem; then return 0; fi
  log "pxc: creating the shared CA and server certificate"
  docker volume create mf-pxc-certs > /dev/null
  docker volume create mf-pxc-conf > /dev/null
  # shellcheck disable=SC2046
  docker run --rm $(cluster_platform_args pxc) --user root -v mf-pxc-certs:/cert -v mf-pxc-conf:/conf --entrypoint bash "$img" -c '
    set -e; cd /cert
    openssl genrsa -out ca-key.pem 2048 2> /dev/null
    openssl req -new -x509 -nodes -days 3650 -key ca-key.pem -out ca.pem -subj "/CN=mf-pxc-ca"
    for who in server client; do
      openssl req -newkey rsa:2048 -nodes -keyout $who-key.pem -out $who-req.pem -subj "/CN=mf-pxc-$who" 2> /dev/null
      openssl x509 -req -in $who-req.pem -days 3650 -CA ca.pem -CAkey ca-key.pem -set_serial $([ $who = server ] && echo 01 || echo 02) -out $who-cert.pem 2> /dev/null
    done
    rm -f ./*-req.pem
    chown -R mysql:mysql /cert; chmod 644 /cert/*.pem; chmod 600 /cert/*-key.pem
    cat > /conf/custom.cnf <<EOF
[mysqld]
ssl-ca=/cert/ca.pem
ssl-cert=/cert/server-cert.pem
ssl-key=/cert/server-key.pem
pxc-encrypt-cluster-traffic=ON
[client]
ssl-ca=/cert/ca.pem
EOF
    chmod 644 /conf/custom.cnf'
}

# galera_args NAME: the server options of a Galera node (no spaces in any): the
# list run_wsrep_node starts the node with, recovered_seqno uses for InnoDB
# recovery of its volume and exec_wsrep_cnf writes into the exec container's
# option file, so the three cannot drift. The provider path and rsync SST hold
# for every supported version: the debian galera-4 package installs
# /usr/lib/galera/libgalera_smm.so in 10.11 through 12.3 (the commented
# wsrep_provider line in debian/additions/mariadb.conf.d/60-galera.cnf, and
# 10.11/11.8's mariadb-server and 12.3's mariadb-server-galera in
# debian/control both Depend on galera-4 and rsync), and rsync is still the
# default SST method (WSREP_SST_DEFAULT = WSREP_SST_RSYNC in sql/wsrep_sst.h at
# tags mariadb-10.11.9, mariadb-11.8.9 and mariadb-12.3.3). The 12.3 image
# installs mariadb-server-galera (mariadb-docker 12.3/Dockerfile line 113);
# the 10.11 image installs mariadb-server, which still carries wsrep there
# (10.11's debian/control).
galera_args() {
  local seg_opt=""
  # --segments: gmcast.segment is a provider option (0 is the default).
  [ -f "$STATE/galera.segments" ] && seg_opt="--wsrep-provider-options=gmcast.segment=$(gmcast_segment "$1")"
  # shellcheck disable=SC2086   # $seg_opt is one token, empty when unset
  echo --wsrep-on=ON --wsrep-provider=/usr/lib/galera/libgalera_smm.so \
    --wsrep-cluster-address="$(cluster_address galera)" \
    --wsrep-cluster-name=mf_galera --wsrep-node-name="$1" --wsrep-sst-method=rsync \
    --binlog-format=ROW --default-storage-engine=InnoDB --innodb-autoinc-lock-mode=2 \
    --innodb-buffer-pool-size=128M --performance-schema=ON \
    --log-bin=mysql-bin --log-slave-updates=ON --server-id=4100 $seg_opt
}

# pxc_args NAME: the server options of a PXC node (no spaces in any): the list
# run_wsrep_node starts the node with and exec_wsrep_cnf writes into the exec
# container's option file, so the two cannot drift. The provider path, the
# cluster name and the SST method are not here: the node gets them from the
# image's own config (/etc/mysql/node.cnf) and the entrypoint's CLUSTER_NAME.
pxc_args() {
  local n="$1" seg_opt=""
  [ -f "$STATE/pxc.segments" ] && seg_opt="--wsrep-provider-options=gmcast.segment=$(gmcast_segment "$n")"
  # shellcheck disable=SC2086   # $seg_opt is one token, empty when unset
  echo --wsrep-node-name="$n" --wsrep-cluster-address="$(cluster_address pxc)" \
    --innodb-buffer-pool-size=128M --server-id=$((4200 + $(idx "$n"))) $seg_opt
}

# codership_args NAME: server options for Galera Cluster for MySQL 8.0.42
# (codership/mysql-galera:8.0.42, linux/amd64, Galera 4 at /usr/lib64/galera-4/libgalera_smm.so,
# rsync SST so joiners replicate node 1's datadir including server_uuid).
codership_args() {
  local n="$1" seg_opt=""
  [ -f "$STATE/codership.segments" ] && seg_opt="--wsrep-provider-options=gmcast.segment=$(gmcast_segment "$n")"
  # shellcheck disable=SC2086
  echo --wsrep-on=ON --wsrep-provider=/usr/lib64/galera-4/libgalera_smm.so \
    --wsrep-cluster-name=mf_codership --wsrep-node-name="$n" --wsrep-sst-method=rsync \
    --binlog-format=ROW --default-storage-engine=InnoDB --innodb-autoinc-lock-mode=2 \
    --innodb-buffer-pool-size=128M --performance-schema=ON \
    --log-bin=mysql-bin --log-slave-updates=ON --server-id=$((4400 + $(idx "$n"))) $seg_opt
}

# run_wsrep_node NAME bootstrap|join: (re)create the container on its data volume.
run_wsrep_node() {
  local n="$1" mode="$2" c cn others="" o
  c="$(cluster_of "$n")"; cn="$(cname "$n")"
  for o in $(data_nodes "$c"); do [ "$o" = "$n" ] || others="${others:+$others,}$(cname "$o")"; done
  ensure_network "$c"
  exec_stop "$n"   # --ssh-exec: never two servers on one datadir
  docker rm -f "$cn" > /dev/null 2>&1 || true
  docker volume create "$(volume "$n")" > /dev/null
  log "$n: starting ($mode, $(image_of "$n"))"
  if [ "$c" = galera ]; then
    local boot=--wsrep-on=ON
    [ "$mode" = bootstrap ] && boot=--wsrep-new-cluster
    # shellcheck disable=SC2046
    ( export MARIADB_ROOT_PASSWORD="$ROOT_PASSWORD"
      docker run -d --name "$cn" --hostname "$cn" --network "$(network galera)" -p "127.0.0.1:$(port "$n"):3306" \
        -v "$(volume "$n"):/var/lib/mysql" -e MARIADB_ROOT_PASSWORD --label myflames-cluster=galera "$(wsrep_image galera)" \
        $(galera_args "$n") "$boot" > /dev/null )
  elif [ "$c" = codership ]; then
    # codership/mysql-galera /entrypoint.sh appends --wsrep-new-cluster when
    # WSREP_JOIN is empty and --wsrep-cluster-address=gcomm://$WSREP_JOIN when
    # WSREP_JOIN is set (skipping local init on join so SST copies node 1).
    local join="" addr_opt=""
    if [ "$mode" = join ]; then join="$others"
    else addr_opt="--wsrep-cluster-address=$(cluster_address codership)"; fi
    # shellcheck disable=SC2046,SC2086
    ( export MYSQL_ROOT_PASSWORD="$ROOT_PASSWORD" MYSQL_INITDB_TZINFO=0 WSREP_JOIN="$join"
      docker run -d $(cluster_platform_args codership) --name "$cn" --hostname "$cn" --network "$(network codership)" \
        -p "127.0.0.1:$(port "$n"):3306" -v "$(volume "$n"):/var/lib/mysql" \
        -e MYSQL_ROOT_PASSWORD -e MYSQL_INITDB_TZINFO -e WSREP_JOIN \
        --label myflames-cluster=codership "$(wsrep_image codership)" \
        $(codership_args "$n") $addr_opt > /dev/null )
  else
    # CLUSTER_JOIN (the image's switch) is empty only for the bootstrap node,
    # which makes the entrypoint initialize an empty datadir. Every node gets
    # the full wsrep_cluster_address on the command line, like a real
    # deployment (the image's own bootstrap address is the empty gcomm://), and
    # the bootstrap node --wsrep-new-cluster, as Galera does. The same options
    # work on 8.0 and 8.4: both images read /etc/my.cnf -> /etc/mysql/node.cnf
    # + /etc/percona-xtradb-cluster.conf.d (their Dockerfiles build /etc/my.cnf
    # the same way), set wsrep_provider=/usr/lib64/galera4/libgalera_smm.so and
    # wsrep_sst_method=xtrabackup-v2 in node.cnf (dockerdir/etc/mysql/node.cnf),
    # and only differ in defaults the lab does not set (8.0:
    # default_authentication_plugin=mysql_native_password; 8.4:
    # mysql-native-password=ON, require_secure_transport=OFF). Cluster traffic
    # is encrypted in both: pxc_encrypt_cluster_traffic is READ_ONLY,
    # DEFAULT(true) in the 8.0 and 8.4 sources (sql/sys_vars.cc), and the
    # server auto-detects or takes SSL artifacts from the options, aborting a
    # joiner that finds none (sql/ssl_init_callback.cc auto_detect_ssl,
    # wsrep_ssl_artifacts_check) - hence the shared /cert volume and
    # custom.cnf, for 8.0 as for 8.4.
    local join="" boot=""
    if [ "$mode" = join ]; then join="$others"; else boot=--wsrep-new-cluster; fi
    # shellcheck disable=SC2046   # $boot is one token, empty on join
    ( export MYSQL_ROOT_PASSWORD="$ROOT_PASSWORD" CLUSTER_JOIN="$join"
      docker run -d $(cluster_platform_args pxc) --name "$cn" --hostname "$cn" --network "$(network pxc)" -p "127.0.0.1:$(port "$n"):3306" \
        -v "$(volume "$n"):/var/lib/mysql" -v mf-pxc-certs:/cert:ro -v mf-pxc-conf:/etc/percona-xtradb-cluster.conf.d:ro \
        -e MYSQL_ROOT_PASSWORD -e CLUSTER_JOIN -e CLUSTER_NAME=mf_pxc -e PERCONA_TELEMETRY_DISABLE=1 \
        --label myflames-cluster=pxc "$(wsrep_image pxc)" \
        $(pxc_args "$n") $boot > /dev/null )
  fi
}

# arb_image CLUSTER: the image with a garbd binary for CLUSTER. The official
# images ship no garbd (garbd is its own package: galera-arbitrator-4 for
# MariaDB, percona-xtradb-cluster-garbd for PXC - the PXC Dockerfiles rpm -iv
# only server/shared/client, and mariadb installs mariadb-server[-galera]),
# so when the cluster image has no garbd a local one is built from it with
# that package (the image's own repositories carry the matching version: the
# MariaDB apt repo, percona-release's pxc repo enabled in the image).
arb_image() {
  local c="$1" img tag plat
  img="$(wsrep_image "$c")"; tag="mf-$c-garb:$(cluster_version "$c")"; plat="$(cluster_platform_args "$c")"
  # shellcheck disable=SC2086
  if docker run --rm $plat --entrypoint sh "$img" -c 'command -v garbd' > /dev/null 2>&1; then
    echo "$img"; return 0
  fi
  if ! docker image inspect "$tag" > /dev/null 2>&1; then
    local pkg="percona-xtradb-cluster-garbd"
    [ "$c" = galera ] && pkg="galera-arbitrator-4"
    [ "$c" = pxc ] && [ "$(cluster_version pxc)" = 5.7 ] && pkg="Percona-XtraDB-Cluster-garb-57"
    log "$c: $img has no garbd; building $tag (needs the $pkg package)"
    if [ "$c" = galera ]; then
      # shellcheck disable=SC2086
      printf 'FROM %s\nUSER root\nRUN apt-get update && apt-get install -y --no-install-recommends %s && rm -rf /var/lib/apt/lists/*\nUSER mysql\n' "$img" "$pkg" \
        | docker build -q $plat -t "$tag" - > /dev/null 2> "$LOGS/$c-garb-build.log" \
        || { log "$c: garbd image build failed: $(tail -3 "$LOGS/$c-garb-build.log")"; return 1; }
    else
      # shellcheck disable=SC2086
      printf 'FROM %s\nUSER root\nRUN microdnf install -y %s && microdnf clean all\nUSER 1001\n' "$img" "$pkg" \
        | docker build -q $plat -t "$tag" - > /dev/null 2> "$LOGS/$c-garb-build.log" \
        || { log "$c: garbd image build failed: $(tail -3 "$LOGS/$c-garb-build.log")"; return 1; }
    fi
  fi
  echo "$tag"
}

# arb_up CLUSTER: the garbd container, connected to the two running data nodes.
# garbd options from the Galera source (garb/garb_config.cpp at release_26.4.x):
# -a/--address the group address, -g/--group the group name, -n/--name its node
# name, -o/--options the GCS/GCOMM option list (used to pass the shared
# certificates so the arbitrator joins PXC's encrypted cluster traffic).
arb_up() {
  local c="$1" cn img vol=""
  cn="$(arb_name "$c")"
  if exists "${cn#mf-}"; then
    is_up "${cn#mf-}" || docker start "$cn" > /dev/null
    return 0
  fi
  img="$(arb_image "$c")" || die "$c: no image with garbd"
  ensure_network "$c"
  log "$c: starting the arbitrator $cn"
  local opts=""
  if [ "$c" = pxc ]; then
    vol="-v mf-pxc-certs:/cert:ro"
    opts="socket.ssl_ca=/cert/ca.pem;socket.ssl_cert=/cert/server-cert.pem;socket.ssl_key=/cert/server-key.pem"
  fi
  local a=""
  local n
  for n in $(data_nodes "$c"); do a="${a:+$a,}$(cname "$n")"; done
  if [ -n "$opts" ]; then set -- -o "$opts"; else set --; fi
  # shellcheck disable=SC2046,SC2086
  docker run -d $(cluster_platform_args "$c") --name "$cn" --hostname "$cn" --network "$(network "$c")" $vol -w /tmp \
    --label myflames-cluster="$c" --entrypoint garbd "$img" \
    -a "gcomm://$a" -g "$(case "$c" in galera) echo mf_galera ;; codership) echo mf_codership ;; *) echo mf_pxc ;; esac)" -n "$cn" "$@" > /dev/null
}

# wait_arb CLUSTER [SECONDS]: until a data node sees the arbitrator in the
# cluster (wsrep_cluster_size = data nodes + 1, status Primary). garbd counts
# as a member once it joins; the health gate checks that size, so the up has
# to wait for the join before the gate runs.
wait_arb() {
  local c="$1" limit="${2:-90}" i line want n
  want=$(( $(data_nodes "$c" | wc -w | tr -d ' ') + 1 ))
  for i in $(seq 1 "$limit"); do
    for n in $(data_nodes "$c"); do
      is_up "$n" || continue
      line="$(wsrep_line "$n")"
      case "$line" in
        "$want Primary "*) log "$c: arbitrator $(arb_name "$c") joined ($n sees size $want, ${i}s)"; return 0 ;;
      esac
    done
    sleep 1
  done
  log "$c: arbitrator $(arb_name "$c") did not join within ${limit}s (no data node reports size $want and Primary)"
  return 1
}

# --- SSH sidecars (--ssh) ---------------------------------------------------
# sshd_image: a small sshd for the sidecars. Neither the MariaDB nor the PXC
# images ship an sshd, so it is built locally from alpine:3 (Docker library),
# with the mflab user logins run as. adduser -D leaves the shadow password as
# "!" (locked), and OpenSSH refuses even key logins for a locked account, so
# the build unlocks the account without a usable password ("*": no password
# login is possible). The image tag carries a version: bumping it makes a
# cached image from before the account fix get rebuilt.
sshd_image() {
  if ! docker image inspect "$SSHD_IMAGE" > /dev/null 2>&1; then
    log "building $SSHD_IMAGE (alpine:3 + openssh, user mflab)"
    printf 'FROM alpine:3\nRUN apk add --no-cache openssh && adduser -D -s /bin/sh mflab && sed -i "s/^mflab:!:/mflab:*:/" /etc/shadow\n' \
      | docker build -q -t "$SSHD_IMAGE" - > /dev/null 2> "$LOGS/sshd-build.log" \
      || { log "sshd image build failed: $(tail -3 "$LOGS/sshd-build.log")"; return 1; }
  fi
  echo "$SSHD_IMAGE"
}

# ensure_ssh_key: one key pair for the lab (the lab home, never the real
# ~/.ssh), authorized on every sidecar. When the home in use is another one
# (profiles --home DIR), the lab pair is copied into DIR/ssh (600/644) so its
# saved SSH connections sign in to the sidecars; a second key is never made.
ensure_ssh_key() {
  command -v ssh-keygen > /dev/null || die "ssh-keygen is required for --ssh and --ssh-exec"
  local lab dst
  lab="$(lab_ssh_key)"; dst="$(ssh_key)"
  if [ ! -f "$lab" ]; then
    if [ -f "$dst" ] && ! [ "$dst" -ef "$lab" ]; then
      # A lab brought up with MYFLAMES_HOME set elsewhere: that key is the lab's.
      mkdir -p "$(dirname "$lab")"; chmod 700 "$(dirname "$lab")"
      cp "$dst" "$lab"; chmod 600 "$lab"
    else
      check_myflames_home
      mkdir -p "$(dirname "$lab")"; chmod 700 "$(dirname "$lab")"
      ssh-keygen -q -t ed25519 -N '' -C "myflames cluster-matrix" -f "$lab" || die "ssh-keygen failed"
      chmod 600 "$lab"
    fi
  fi
  [ -f "$lab.pub" ] || { ssh-keygen -y -f "$lab" > "$lab.pub" || die "cannot derive $lab.pub"; }
  chmod 644 "$lab.pub"
  if ! [ "$dst" -ef "$lab" ]; then
    check_myflames_home
    dst="$(ssh_key)"
    mkdir -p "$(dirname "$dst")"; chmod 700 "$(dirname "$dst")"
    if ! cmp -s "$lab" "$dst"; then cp "$lab" "$dst"; fi
    cp "$lab.pub" "$dst.pub"
    chmod 600 "$dst"; chmod 644 "$dst.pub"
  fi
}

# ssh_up NAME: the sshd sidecar of node NAME, with the node's data volume
# read-only at /data and only the lab key authorized (no password login).
# Bound to 127.0.0.1 on the node's port + 10. mflab is added to the group
# that owns /data so the provider files (grastate.dat, gvwstate.dat are
# group-readable only) are readable over SFTP; the gid differs per server
# image (MariaDB 999, PXC another), so it is read from the mount itself.
ssh_up() {
  local n="$1" cn img
  cn="$(cname "$n")-sshd"
  if docker ps -a --format '{{.Names}}' | grep -Fxq "$cn"; then
    docker ps --format '{{.Names}}' | grep -Fxq "$cn" || docker start "$cn" > /dev/null
    return 0
  fi
  img="$(sshd_image)" || die "no sshd image"
  ensure_ssh_key
  log "$n: starting sshd sidecar $cn (127.0.0.1:$(sshd_port "$n"), /data read-only)"
  docker run -d --name "$cn" --hostname "$cn" --network "$(network "$(cluster_of "$n")")" \
    -p "127.0.0.1:$(sshd_port "$n"):22" -v "$(volume "$n"):/data:ro" \
    -v "$(lab_ssh_key).pub:/key.pub:ro" --label myflames-cluster="$(cluster_of "$n")" "$img" sh -c '
      ssh-keygen -A > /dev/null
      mkdir -p /home/mflab/.ssh
      cp /key.pub /home/mflab/.ssh/authorized_keys
      chown -R mflab:mflab /home/mflab/.ssh
      chmod 700 /home/mflab/.ssh
      chmod 600 /home/mflab/.ssh/authorized_keys
      gid=$(stat -c %g /data)
      grp=$(grep "^[^:]*:[^:]*:$gid:" /etc/group | cut -d: -f1 | head -n 1)
      [ -n "$grp" ] || { grp=mfdata; addgroup -g "$gid" "$grp"; }
      addgroup mflab "$grp"
      exec /usr/sbin/sshd -D -e -o PasswordAuthentication=no -o PubkeyAuthentication=yes \
        -o PermitRootLogin=no -o AllowUsers=mflab
    ' > /dev/null
}

# --- exec containers (--ssh-exec) --------------------------------------------
# exec_image CLUSTER: the cluster's own server image plus openssh-server, with
# key login for the image's own SERVER ACCOUNT (mysql in both the MariaDB and
# the PXC image; the build asserts it exists). The account gets a login shell
# and a real home (/home/mysql, created when the image has none) so sshd
# accepts the login and has a place for authorized_keys, and it is unlocked
# without a usable password ("*": no password login is possible, like the
# sidecar account). The server binaries are linked into /usr/local/bin (a
# non-interactive ssh command has a short PATH without /usr/sbin). galera:
# Ubuntu (apt-get); pxc: UBI (microdnf), like arb_image.
exec_image() {
  local c="$1" img tag pkg plat
  img="$(wsrep_image "$c")"; tag="mf-$c-exec:$(cluster_version "$c")-2"; plat="$(cluster_platform_args "$c")"
  if docker image inspect "$tag" > /dev/null 2>&1; then echo "$tag"; return 0; fi
  log "$c: building $tag ($img + openssh-server, key login as the server account mysql)"
  if [ "$c" = galera ]; then
    pkg='apt-get update && apt-get install -y --no-install-recommends openssh-server && rm -rf /var/lib/apt/lists/*'
  elif [ "$c" = codership ]; then
    pkg='dnf install -y openssh-server && dnf clean all'
  else
    pkg='microdnf install -y openssh-server && microdnf clean all'
  fi
  # shellcheck disable=SC2086
  printf 'FROM %s\nUSER root\nRUN %s \\\n && id mysql \\\n && usermod -s /bin/bash mysql \\\n && mkdir -p /home/mysql \\\n && usermod -d /home/mysql mysql \\\n && chown mysql:mysql /home/mysql \\\n && sed -i "s/^mysql:[^:]*:/mysql:*:/" /etc/shadow \\\n && for b in mysqld mariadbd mysqld_safe mariadbd-safe; do p="$(command -v "$b" 2>/dev/null || true)"; [ -z "$p" ] || ln -sf "$p" "/usr/local/bin/$b"; done\n' \
    "$img" "$pkg" \
    | docker build -q $plat -t "$tag" - > /dev/null 2> "$LOGS/$c-exec-build.log" \
    || { log "$c: exec image build failed: $(tail -3 "$LOGS/$c-exec-build.log")"; return 1; }
  echo "$tag"
}

# exec_ssh PORT COMMAND: key-only login as mysql with the lab key (the known
# hosts file stays in the isolated home).
exec_ssh() {
  ssh -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new \
      -o UserKnownHostsFile="$(ssh_key).known_hosts" -o ConnectTimeout=5 \
      -i "$(ssh_key)" -p "$1" mysql@127.0.0.1 "$2" < /dev/null 2> /dev/null
}

# exec_smoke NODE: sshd answers, the datadir is writable by the mysql login
# and the server binary is on its PATH.
exec_smoke() {
  exec_ssh "$(exec_port "$1")" 'test -d /var/lib/mysql && test -w /var/lib/mysql && { command -v mariadbd || command -v mysqld; } > /dev/null'
}

# exec_stop NAME: remove the exec container of node NAME, silent when none.
exec_stop() {
  local cn; cn="$(exec_cname "$1")"
  docker ps -a --format '{{.Names}}' 2> /dev/null | grep -Fxq "$cn" || return 0
  docker rm -fv "$cn" > /dev/null 2>&1 && log "$1: removed $cn" || true
}

# args_to_cnf OPTION...: server command-line options as [mysqld] option-file
# lines: the leading dashes stripped, the names kept as the server accepts them
# in files (dashes and underscores are interchangeable there). --wsrep-new-cluster
# is dropped: it is a bootstrap-only switch, never a file option.
args_to_cnf() {
  local o
  for o in "$@"; do
    case "$o" in --wsrep-new-cluster) continue ;; esac
    echo "${o#--}"
  done
}

# exec_wsrep_cnf NODE: the option file the exec container needs. The lab passes
# a node's server options on the command line, so the container's option files
# carry none of them and `mariadbd/mysqld --wsrep-recover` (the product's
# recovery command, default option files) aborts ("rsync SST method requires
# wsrep_cluster_address"; with only the wsrep options it aborts again:
# "Only binlog_format= 'ROW' is currently supported"). This file is built from
# the same option list run_wsrep_node starts the node with (galera_args /
# pxc_args, minus --wsrep-new-cluster), so the recovery command runs with the
# node's whole configuration and the two cannot drift. exec-up writes this file
# into the option file directory the image's my.cnf includes (MariaDB:
# /etc/mysql/mariadb.conf.d; PXC: /etc/percona-xtradb-cluster.conf.d, included
# by /etc/my.cnf next to /etc/mysql/node.cnf in both 8.0 and 8.4). PXC also
# gets the settings the node container reads from the mounted mf-pxc-conf
# volume (custom.cnf: the shared cluster-traffic certificates) and the
# entrypoint's CLUSTER_NAME: the exec container mounts only mf-pxc-certs at
# /cert, and with pxc-encrypt-cluster-traffic=ON (the default) the server
# aborts a wsrep start that finds no SSL artifacts.
exec_wsrep_cnf() {
  local n="$1"
  echo "[mysqld]"
  if [ "$(cluster_of "$n")" = galera ]; then
    # shellcheck disable=SC2046   # galera_args prints one option per word
    args_to_cnf $(galera_args "$n")
  else
    # shellcheck disable=SC2046   # pxc_args prints one option per word
    args_to_cnf $(pxc_args "$n")
    # Not on the run line: from the image's node.cnf, the CLUSTER_NAME
    # environment and the mounted custom.cnf the node container has instead.
    local prov=/usr/lib64/galera4/libgalera_smm.so
    [ "$(cluster_version pxc)" = 5.7 ] && prov=/usr/lib64/galera3/libgalera_smm.so
    cat <<EOF
wsrep_provider=$prov
wsrep_cluster_name=mf_pxc
wsrep_sst_method=xtrabackup-v2
pxc-encrypt-cluster-traffic=ON
ssl-ca=/cert/ca.pem
ssl-cert=/cert/server-cert.pem
ssl-key=/cert/server-key.pem
EOF
  fi
}

# write_exec_wsrep_cnf NODE: write exec_wsrep_cnf into the exec container's
# option file directory, readable by the mysql login.
write_exec_wsrep_cnf() {
  local n="$1" dir
  case "$(cluster_of "$n")" in
    galera) dir=/etc/mysql/mariadb.conf.d ;;
    pxc) dir=/etc/percona-xtradb-cluster.conf.d ;;
  esac
  exec_wsrep_cnf "$n" | docker exec -i "$(exec_cname "$n")" sh -c \
    "mkdir -p '$dir' && cat > '$dir/99-mf-wsrep.cnf' && chmod 644 '$dir/99-mf-wsrep.cnf'" \
    || die "$n: could not write $dir/99-mf-wsrep.cnf in $(exec_cname "$n")"
}

cmd_exec_up() {
  local n="$1" c cn img i
  command -v docker > /dev/null || die "docker is required"
  valid_node "$n"; c="$(cluster_of "$n")"
  case "$c" in galera|pxc) ;; *) die "exec-up applies to galera and pxc nodes" ;; esac
  [ -f "$STATE/$c.sshexec" ] || die "$c was not brought up with --ssh-exec (run: $0 up $c --ssh-exec)"
  case " $(data_nodes "$c") " in *" $n "*) ;; *) die "$n is not a data node in this layout (--arbitrator)" ;; esac
  mkdir -p "$STATE" "$LOGS"
  is_up "$n" && die "$n is running: stop it first ($0 fail $n); the exec container mounts its data volume read-write and two servers must never share a datadir"
  has_volume "$n" || die "$n has no data volume ($(volume "$n")): bring the cluster up first"
  cn="$(exec_cname "$n")"
  if docker ps --format '{{.Names}}' | grep -Fxq "$cn"; then
    log "$n: $cn already running (127.0.0.1:$(exec_port "$n"))"; return 0
  fi
  docker rm -fv "$cn" > /dev/null 2>&1 || true
  img="$(exec_image "$c")" || die "$c: no exec image"
  ensure_ssh_key
  # A new container has new host keys: forget the old ones for this port.
  [ ! -f "$(ssh_key).known_hosts" ] || ssh-keygen -R "[127.0.0.1]:$(exec_port "$n")" -f "$(ssh_key).known_hosts" > /dev/null 2>&1 || true
  log "$n: starting $cn (127.0.0.1:$(exec_port "$n"), $(volume "$n") read-write at /var/lib/mysql)"
  # PXC: the shared cluster-traffic certificates too, for the wsrep option file
  # write_exec_wsrep_cnf installs (the recovery command starts the provider).
  local certvol=""
  [ "$c" = pxc ] && certvol="-v mf-pxc-certs:/cert:ro"
  # shellcheck disable=SC2046,SC2086   # $certvol is one mount, empty for galera
  docker run -d $(cluster_platform_args "$c") --name "$cn" --hostname "$cn" -p "127.0.0.1:$(exec_port "$n"):22" \
    -v "$(volume "$n"):/var/lib/mysql" -v "$(lab_ssh_key).pub:/key.pub:ro" $certvol \
    --label myflames-cluster="$c" --user root --entrypoint sh "$img" -c '
      ssh-keygen -A > /dev/null
      mkdir -p /run/sshd /var/empty/sshd /home/mysql/.ssh
      cp /key.pub /home/mysql/.ssh/authorized_keys
      chown -R mysql: /home/mysql/.ssh
      chmod 700 /home/mysql/.ssh
      chmod 600 /home/mysql/.ssh/authorized_keys
      exec /usr/sbin/sshd -D -e -o PasswordAuthentication=no -o PubkeyAuthentication=yes \
        -o PermitRootLogin=no -o AllowUsers=mysql -o UsePAM=no
    ' > /dev/null || die "$n: $cn did not start"
  write_exec_wsrep_cnf "$n"
  for i in $(seq 1 30); do
    exec_smoke "$n" && { log "$n: $cn ready: ssh -i $(ssh_key) -p $(exec_port "$n") mysql@127.0.0.1 (datadir /var/lib/mysql); stop it with: $0 exec-down $n"; return 0; }
    sleep 1
  done
  log "$cn logs: $(docker logs --tail 5 "$cn" 2>&1 | tr '\n' ' ')"
  die "$n: $cn did not accept a key login within 30s"
}

cmd_exec_down() {
  local n="$1"
  valid_node "$n"
  case "$(cluster_of "$n")" in galera|pxc) ;; *) die "exec-down applies to galera and pxc nodes" ;; esac
  docker ps -a --format '{{.Names}}' | grep -Fxq "$(exec_cname "$n")" || { log "$n: no exec container"; return 0; }
  exec_stop "$n"
}

wsrep_up() {
  local c="$1" n running="" boot
  [ "$c" = pxc ] && pxc_certs
  for n in $(data_nodes "$c"); do is_up "$n" && running="$running $n"; done
  # --ssh-exec: exec containers share the data volumes; none stays beside a start.
  for n in $(nodes "$c"); do exec_stop "$n"; done
  if [ -z "$running" ]; then
    boot="$(pick_bootstrap "$c")" || die "$c: cannot choose a node to bootstrap from"
    log "$c: no node running; bootstrapping from $boot"
    mark_safe_to_bootstrap "$boot"
    run_wsrep_node "$boot" bootstrap
    wait_ready "$boot" 300 && wait_synced "$boot" 120 || die "$boot did not bootstrap"
  fi
  create_accounts "$(primary_of "$c")"
  seed "$(primary_of "$c")"
  for n in $(data_nodes "$c"); do
    is_up "$n" && continue
    run_wsrep_node "$n" join
    wait_ready "$n" 400 && wait_synced "$n" 400 || die "$n did not join"
  done
  if [ -f "$STATE/$c.arbitrator" ]; then
    arb_up "$c" || die "$c: arbitrator did not start"
    wait_arb "$c" 90 || die "$c: arbitrator $(arb_name "$c") did not join the cluster"
  fi
  if [ -f "$STATE/$c.ssh" ]; then
    for n in $(data_nodes "$c"); do ssh_up "$n" || die "$n: sshd sidecar did not start"; done
  fi
}

# --- InnoDB Cluster --------------------------------------------------------
# The AdminAPI runs as Python (mysqlsh --py): snake_case method names
# (dba.get_cluster, dba.reboot_cluster_from_complete_outage, add_instance,
# rejoin_instance), camelCase option dict keys, True/False. Environment
# variables come from __import__("os").environ: MySQL Shell's os object is not
# a Python global. Read interactively from stdin, so every compound statement
# (for, if, def, try) needs a blank line after it (the snippets below follow
# that) and every line starts at column 0.
PY_PRELUDE='import json


def getenv(name):
    return __import__("os").environ.get(name)


def U(h):
    return {"scheme": "mysql", "user": "root", "host": h, "port": 3306, "password": getenv("MF_PW")}

'
# ish NODE: run the Python on stdin in the mysqlsh of NODE's container.
# The root password and the optional MF_PRIMARY / MF_TARGET host names reach
# the script through the container environment, never argv.
# --no-defaults: the image's option files make mysqlsh connect to
# root@localhost on start.
ish() {
  local n="$1"
  { printf '%s\n' "$PY_PRELUDE"; cat; } | ( export MF_PW="$ROOT_PASSWORD"
    docker exec -i -e MF_PW -e MF_PRIMARY -e MF_TARGET -e LC_ALL=C "$(cname "$n")" mysqlsh --no-defaults --py --no-wizard --quiet-start=2 \
      2> >(grep -v 'Cannot set LC_ALL' >&2) )
}

run_ic_node() {
  local n="$1" cn i
  cn="$(cname "$n")"; i="$(idx "$n")"
  if exists "$n"; then docker start "$cn" > /dev/null; return 0; fi
  ensure_network ic
  docker volume create "$(volume "$n")" > /dev/null
  log "$n: starting"
  ( export MYSQL_ROOT_PASSWORD="$ROOT_PASSWORD"
    docker run -d --name "$cn" --hostname "$cn" --network "$(network ic)" -p "127.0.0.1:$(port "$n"):3306" \
      -v "$(volume "$n"):/var/lib/mysql" -e MYSQL_ROOT_PASSWORD --restart unless-stopped \
      --label myflames-cluster=ic "$IC_IMAGE" \
      --server-id=$((4300 + i)) --report-host="$cn" --gtid-mode=ON --enforce-gtid-consistency=ON \
      --innodb-buffer-pool-size=128M > /dev/null )
}

ic_member_line() {   # STATE ROLE of NODE in the group as NODE sees it
  local n="$1" out
  out="$(rq "$n" "SELECT MEMBER_STATE, MEMBER_ROLE FROM performance_schema.replication_group_members WHERE MEMBER_HOST='$(cname "$n")'" || true)"
  [ -n "$out" ] && echo "$out" | tr '\t' ' ' || echo "- -"
}
ic_primary() {   # container name of the primary, from any running member
  local n p
  for n in $(nodes ic); do
    is_up "$n" || continue
    p="$(rq "$n" "SELECT MEMBER_HOST FROM performance_schema.replication_group_members WHERE MEMBER_ROLE='PRIMARY' AND MEMBER_STATE='ONLINE'" || true)"
    [ -n "$p" ] && { echo "${p#mf-}"; return 0; }
  done
  return 1
}
ic_has_cluster() {   # some running member reaches the cluster with quorum
  local n
  for n in $(nodes ic); do
    is_up "$n" || continue
    [ "$(ic_member_line "$n")" != "- -" ] && ic_primary > /dev/null && return 0
  done
  return 1
}

ic_up() {
  local n p
  for n in $(nodes ic); do run_ic_node "$n"; done
  for n in $(nodes ic); do wait_ready "$n" 300 || die "$n did not start"; done
  if ! ic_has_cluster; then
    if [ "$(rq ic-1 "SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name='mysql_innodb_cluster_metadata'" || echo 0)" = 1 ]; then
      log "ic: no member online; rebooting the cluster from a complete outage"
      ish ic-1 <<'PY' || die "ic: reboot_cluster_from_complete_outage failed"
shell.connect(U("mf-ic-1"))
dba.reboot_cluster_from_complete_outage("mfcluster")
PY
    else
      log "ic: configuring instances and creating mfcluster"
      ish ic-1 <<'PY' || die "ic: create_cluster failed"
for h in ["mf-ic-1", "mf-ic-2", "mf-ic-3"]:
    dba.configure_instance(U(h), {"restart": False})

shell.connect(U("mf-ic-1"))
dba.create_cluster("mfcluster")
PY
    fi
  fi
  p="$(ic_primary)" || die "ic: no primary after create/reboot"
  create_accounts "$p"
  seed "$p"
  log "ic: adding or rejoining members (clone recovery)"
  ( export MF_PRIMARY="mf-$p"
    ish "$p" <<'PY' ) || log "WARN ic: add_instance/rejoin_instance reported an error (checked below)"
shell.connect(U(getenv("MF_PRIMARY")))
c = dba.get_cluster()
topo = c.status()["defaultReplicaSet"]["topology"]
for h in ["mf-ic-1", "mf-ic-2", "mf-ic-3"]:
    m = topo.get(h + ":3306")
    if m is None:
        print("adding " + h)
        c.add_instance(U(h), {"recoveryMethod": "clone"})
    elif m.get("status") != "ONLINE":
        print("rejoining " + h + " (" + m["status"] + ")")
        c.rejoin_instance(U(h))

PY
  wait_ic_online 300 || die "ic: members not ONLINE"
  router_up || log "WARN ic: router skipped (see above)"
}

wait_ic_online() {
  local limit="${1:-300}" i n online
  for i in $(seq 1 "$limit"); do
    n="$(ic_primary 2> /dev/null || true)"
    if [ -n "$n" ]; then
      online="$(rq "$n" "SELECT COUNT(*) FROM performance_schema.replication_group_members WHERE MEMBER_STATE='ONLINE'" || echo 0)"
      [ "$online" = 3 ] && { log "ic: 3 members ONLINE, primary $n (${i}s)"; return 0; }
    fi
    sleep 1
  done
  return 1
}

router_image() {   # prints the router image to use, or fails
  local arch img_arch
  arch="$(docker info --format '{{.Architecture}}' 2> /dev/null)"
  case "$arch" in aarch64|arm64) arch=arm64 ;; x86_64|amd64) arch=amd64 ;; esac
  if docker image inspect "$ROUTER_OFFICIAL" > /dev/null 2>&1 || docker pull -q "$ROUTER_OFFICIAL" > /dev/null 2>&1; then
    img_arch="$(docker image inspect "$ROUTER_OFFICIAL" --format '{{.Architecture}}')"
    [ "$img_arch" = "$arch" ] && { echo "$ROUTER_OFFICIAL"; return 0; }
  fi
  if ! docker image inspect "$ROUTER_LOCAL" > /dev/null 2>&1; then
    log "ic: $ROUTER_OFFICIAL has no $arch image; building $ROUTER_LOCAL from $IC_IMAGE"
    printf 'FROM %s\nRUN microdnf -y install mysql-router-community && microdnf clean all\n' "$IC_IMAGE" \
      | docker build -q -t "$ROUTER_LOCAL" - > /dev/null 2> "$LOGS/router-build.log" || { log "router build failed: $(tail -3 "$LOGS/router-build.log")"; return 1; }
  fi
  echo "$ROUTER_LOCAL"
}

router_up() {
  local img p
  if exists ic-router; then
    is_up ic-router || docker start "$(cname ic-router)" > /dev/null
    # A container whose bootstrap failed waits for a configuration forever:
    # bootstrap it again instead of reporting it as running.
    if docker exec "$(cname ic-router)" test -f /router/run/mysqlrouter.conf; then wait_router 60; return $?; fi
    log "ic-router: not bootstrapped; bootstrapping again"
  else
    img="$(router_image)" || return 1
    docker volume create "$(volume ic-router)" > /dev/null
    # The container waits for the bootstrap below; the password reaches
    # mysqlrouter on stdin only.
    docker run -d --name "$(cname ic-router)" --hostname "$(cname ic-router)" --network "$(network ic)" \
      -p 127.0.0.1:34306:6446 -p 127.0.0.1:34307:6447 -v "$(volume ic-router):/router" --restart unless-stopped \
      --label myflames-cluster=ic --entrypoint sh "$img" -c \
      'until [ -f /router/run/mysqlrouter.conf ]; do sleep 1; done; exec mysqlrouter -c /router/run/mysqlrouter.conf' > /dev/null
  fi
  p="$(ic_primary)" || return 1
  log "ic-router: bootstrapping against mf-$p"
  printf '%s\n' "$ROOT_PASSWORD" | docker exec -i "$(cname ic-router)" mysqlrouter --bootstrap "root@mf-$p:3306" \
    --directory /router/run --conf-bind-address=0.0.0.0 --user=mysql --force > "$LOGS/router-bootstrap.log" 2>&1 \
    || { log "router bootstrap failed: $(tail -5 "$LOGS/router-bootstrap.log")"; return 1; }
  wait_router 60
}

router_route() {   # router_route RW|RO: the member hostname a new session reaches
  local p=6446; [ "$1" = RO ] && p=6447
  ( export MYSQL_PWD="$ROOT_PASSWORD"
    docker exec -e MYSQL_PWD "$(cname ic-1)" mysql -uroot -h"$(cname ic-router)" -P"$p" --protocol=TCP \
      --batch --skip-column-names -e "SELECT @@hostname" 2> /dev/null ) || \
  ( export MYSQL_PWD="$ROOT_PASSWORD"
    docker exec -e MYSQL_PWD "$(cname ic-2)" mysql -uroot -h"$(cname ic-router)" -P"$p" --protocol=TCP \
      --batch --skip-column-names -e "SELECT @@hostname" 2> /dev/null )
}
wait_router() {
  local limit="${1:-60}" i rw ro
  for i in $(seq 1 "$limit"); do
    rw="$(router_route RW || true)"; ro="$(router_route RO || true)"
    if [ -n "$rw" ] && [ -n "$ro" ]; then log "ic-router: RW -> $rw, RO -> $ro (${i}s)"; return 0; fi
    sleep 1
  done
  log "ic-router: ports did not answer within ${limit}s"; return 1
}

# --- accounts and data -----------------------------------------------------
primary_of() {   # where to send writes for a cluster
  case "$1" in
    galera|pxc|codership) local n; for n in $(nodes "$1"); do is_up "$n" && { echo "$n"; return 0; }; done; echo "$1-1" ;;
    ic) ic_primary ;;
  esac
}

create_accounts() {
  local n="$1"
  rootsql "$n" > /dev/null <<SQL
CREATE USER IF NOT EXISTS 'mf_admin'@'%' IDENTIFIED BY '$MF_ADMIN_PASSWORD';
GRANT ALL PRIVILEGES ON *.* TO 'mf_admin'@'%' WITH GRANT OPTION;
CREATE USER IF NOT EXISTS 'mf_read'@'%' IDENTIFIED BY '$MF_READ_PASSWORD';
GRANT SELECT, PROCESS, REPLICATION CLIENT, SHOW VIEW ON *.* TO 'mf_read'@'%';
SQL
}

seed() {
  local n="$1"
  if [ "$(rq "$n" "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='testdb' AND table_name='orders'")" = 1 ]; then
    log "$n: testdb already seeded"; return 0
  fi
  log "$n: seeding testdb"
  # Every table has a primary key (Group Replication and pxc_strict_mode need one).
  rootsql "$n" > /dev/null <<'SQL'
CREATE DATABASE IF NOT EXISTS testdb;
CREATE TABLE testdb.customers (
  id INT PRIMARY KEY, name VARCHAR(40) NOT NULL, country CHAR(2) NOT NULL, created_at DATETIME NOT NULL,
  KEY idx_country (country)) ENGINE=InnoDB;
CREATE TABLE testdb.products (
  id INT PRIMARY KEY, name VARCHAR(40) NOT NULL, price DECIMAL(10,2) NOT NULL) ENGINE=InnoDB;
CREATE TABLE testdb.orders (
  id INT PRIMARY KEY, customer_id INT NOT NULL, product_id INT NOT NULL, quantity INT NOT NULL,
  status VARCHAR(12) NOT NULL, created_at DATETIME NOT NULL,
  KEY idx_customer (customer_id), KEY idx_status_created (status, created_at)) ENGINE=InnoDB;
INSERT INTO testdb.customers
SELECT n, CONCAT('Customer ', n), ELT(1 + MOD(n, 5), 'US', 'BR', 'DE', 'JP', 'IN'),
       DATE_ADD('2025-01-01', INTERVAL MOD(n * 7, 365) DAY)
FROM (
  SELECT a.d + b.d * 10 + c.d * 100 + 1 AS n
  FROM (SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4
        UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7 UNION ALL SELECT 8 UNION ALL SELECT 9) a
  CROSS JOIN (SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4
              UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7 UNION ALL SELECT 8 UNION ALL SELECT 9) b
  CROSS JOIN (SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2) c
) nums WHERE n <= 200;
INSERT INTO testdb.products
SELECT n, CONCAT('Product ', n), ROUND(5 + MOD(n * 37, 500) + 0.99, 2)
FROM (
  SELECT a.d + b.d * 10 + 1 AS n
  FROM (SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4
        UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7 UNION ALL SELECT 8 UNION ALL SELECT 9) a
  CROSS JOIN (SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4) b
) nums WHERE n <= 50;
INSERT INTO testdb.orders
SELECT n, 1 + MOD(n * 13, 200), 1 + MOD(n * 7, 50), 1 + MOD(n, 5),
       ELT(1 + MOD(n, 4), 'new', 'paid', 'shipped', 'returned'),
       DATE_ADD('2025-01-01', INTERVAL MOD(n * 11, 365) DAY)
FROM (
  SELECT a.d + b.d * 10 + c.d * 100 + 1 AS n
  FROM (SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4
        UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7 UNION ALL SELECT 8 UNION ALL SELECT 9) a
  CROSS JOIN (SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4
              UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7 UNION ALL SELECT 8 UNION ALL SELECT 9) b
  CROSS JOIN (SELECT 0 d UNION ALL SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4
              UNION ALL SELECT 5 UNION ALL SELECT 6 UNION ALL SELECT 7) c
) nums WHERE n <= 800;
SQL
}

# --- ProxySQL --------------------------------------------------------------
ensure_proxysql_creds() {   # adds the ProxySQL passwords to the credentials file once
  local k added=0
  for k in PROXYSQL_ADMIN_PASSWORD PROXYSQL_MONITOR_PASSWORD; do
    grep -q "^$k=" "$CREDS_FILE" && continue
    ( umask 077; printf '%s=%s\n' "$k" "$(openssl rand -hex 12)" >> "$CREDS_FILE" )
    added=1
  done
  chmod 600 "$CREDS_FILE"
  # shellcheck disable=SC1090
  [ "$added" = 0 ] || . "$CREDS_FILE"
}

# pxsql USER PASSWORD HOST PORT [client args]: SQL on stdin to ProxySQL, with the
# MariaDB client its image ships; the password travels in the container
# environment, never on a command line.
pxsql() {
  local user="$1" pw="$2" host="$3" p="$4"; shift 4
  ( export MYSQL_PWD="$pw"; docker exec -i -e MYSQL_PWD "$(cname proxysql)" mysql --skip-ssl-verify-server-cert \
      -u"$user" -h"$host" -P"$p" --protocol=TCP "$@" )
}
# Admin as ProxySQL's default admin user, which it only lets in over loopback.
pxadmin() { pxsql admin admin 127.0.0.1 6032 "$@"; }
# pxq SQL: one Admin query as the remote admin user, through the container's
# network address (a remote login, as from the host); tab-separated rows.
pxq() {
  pxsql "$PROXYSQL_ADMIN_USER" "${PROXYSQL_ADMIN_PASSWORD:-}" "$(cname proxysql)" 6032 --batch --skip-column-names \
    -e "$*" < /dev/null 2> /dev/null
}
# pxfront: SQL on stdin through the MySQL interface as mf_admin. --comments keeps
# the /* galera */ tag query rule 10 routes on (the client strips comments by default).
pxfront() { pxsql mf_admin "$MF_ADMIN_PASSWORD" 127.0.0.1 6033 --comments --batch --skip-column-names "$@"; }

# px_greeting PORT: the server version in the MySQL protocol greeting that
# 127.0.0.1:PORT sends the host (the published port works), or fails.
px_greeting() {
  python3 - "$1" <<'PY'
import socket, sys
try:
    s = socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=5)
    s.settimeout(5)
    data = b""
    while len(data) < 4 or len(data) < 4 + int.from_bytes(data[:3], "little"):
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    s.close()
except OSError:
    sys.exit(1)
if len(data) < 6 or data[4] != 10:   # protocol version 10
    sys.exit(1)
print(data[5:].split(b"\0", 1)[0].decode("ascii", "replace"))
PY
}

wait_proxysql() {   # wait_proxysql SECONDS: Admin answers inside the container
  local limit="${1:-60}" i
  for i in $(seq 1 "$limit"); do
    if is_up proxysql && [ "$(pxadmin --batch --skip-column-names -e "SELECT 1" < /dev/null 2> /dev/null)" = 1 ]; then
      log "proxysql: Admin answers (${i}s)"; return 0
    fi
    sleep 1
  done
  log "proxysql: Admin did not answer within ${limit}s:"; docker logs --tail 30 "$(cname proxysql)" >&2 2>&1 || true
  return 1
}

px_attach() {   # connect mf-proxysql to the Galera and InnoDB Cluster networks it is missing
  local c attached
  attached=" $(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$(cname proxysql)") "
  for c in galera ic; do
    case "$attached" in *" $(network "$c") "*) ;; *) docker network connect "$(network "$c")" "$(cname proxysql)"; log "proxysql: attached to $(network "$c")" ;; esac
  done
}

run_proxysql() {
  local cn; cn="$(cname proxysql)"
  if exists proxysql; then
    is_up proxysql || docker start "$cn" > /dev/null
  else
    docker volume create "$(volume proxysql)" > /dev/null
    log "proxysql: starting $PROXYSQL_IMAGE"
    # --no-version-check: the lab stays offline (ProxySQL asks its website for
    # the latest version on start otherwise).
    docker run -d --name "$cn" --hostname "$cn" --network "$(network galera)" \
      -p 127.0.0.1:36032:6032 -p 127.0.0.1:36033:6033 -v "$(volume proxysql):/var/lib/proxysql" \
      --restart unless-stopped --label myflames-cluster=proxysql "$PROXYSQL_IMAGE" \
      proxysql -f --idle-threads --no-version-check -D /var/lib/proxysql > /dev/null
  fi
  px_attach
}

# create_monitor CLUSTER: the account ProxySQL's monitor logs in with, created
# once on the node that takes writes and replicated by the cluster. Galera
# (MariaDB): the health check reads @@read_only, @@wsrep_* and
# INFORMATION_SCHEMA.GLOBAL_STATUS, which need no privilege. InnoDB Cluster:
# the check reads performance_schema.replication_group_members and
# replication_group_member_stats (SELECT on each); REPLICATION CLIENT for
# replica status.
create_monitor() {
  local c="$1" n
  n="$(primary_of "$c")"
  case "$c" in
    galera) rootsql "$n" > /dev/null <<SQL
CREATE USER IF NOT EXISTS '$PROXYSQL_MONITOR_USER'@'%' IDENTIFIED BY '$PROXYSQL_MONITOR_PASSWORD';
SQL
      ;;
    ic) rootsql "$n" > /dev/null <<SQL
CREATE USER IF NOT EXISTS '$PROXYSQL_MONITOR_USER'@'%' IDENTIFIED BY '$PROXYSQL_MONITOR_PASSWORD';
GRANT REPLICATION CLIENT ON *.* TO '$PROXYSQL_MONITOR_USER'@'%';
GRANT SELECT ON performance_schema.replication_group_members TO '$PROXYSQL_MONITOR_USER'@'%';
GRANT SELECT ON performance_schema.replication_group_member_stats TO '$PROXYSQL_MONITOR_USER'@'%';
SQL
      ;;
  esac
  log "proxysql: monitor account $PROXYSQL_MONITOR_USER on $c (through $n)"
}

# px_configure: the credentials every time (the admin, monitor and mf_admin
# passwords from CREDS_FILE); the servers, hostgroups and query rules only when
# the lab's hostgroups are missing (a new data volume), so later changes made
# through Admin are kept. Galera nodes are recreated whenever they start, so
# their addresses can change: the DNS cache refreshes every 10 s, not 60 s.
px_configure() {
  pxadmin > /dev/null <<SQL
UPDATE global_variables SET variable_value = 'admin:admin;$PROXYSQL_ADMIN_USER:$PROXYSQL_ADMIN_PASSWORD' WHERE variable_name = 'admin-admin_credentials';
LOAD ADMIN VARIABLES TO RUNTIME;
SAVE ADMIN VARIABLES TO DISK;
UPDATE global_variables SET variable_value = '$PROXYSQL_MONITOR_USER' WHERE variable_name = 'mysql-monitor_username';
UPDATE global_variables SET variable_value = '$PROXYSQL_MONITOR_PASSWORD' WHERE variable_name = 'mysql-monitor_password';
UPDATE global_variables SET variable_value = '10000' WHERE variable_name = 'mysql-monitor_local_dns_cache_refresh_interval';
LOAD MYSQL VARIABLES TO RUNTIME;
SAVE MYSQL VARIABLES TO DISK;
REPLACE INTO mysql_users (username, password, default_hostgroup, transaction_persistent, active, comment)
  VALUES ('mf_admin', '$MF_ADMIN_PASSWORD', 30, 1, 1, 'cluster-matrix: same account and password on both clusters');
LOAD MYSQL USERS TO RUNTIME;
SAVE MYSQL USERS TO DISK;
SQL
  local have
  have="$(pxadmin --batch --skip-column-names -e "SELECT (SELECT COUNT(*) FROM mysql_galera_hostgroups WHERE writer_hostgroup = 10) + (SELECT COUNT(*) FROM mysql_group_replication_hostgroups WHERE writer_hostgroup = 30)" < /dev/null)"
  if [ "$have" = 2 ]; then log "proxysql: servers, hostgroups and query rules kept"; return 0; fi
  log "proxysql: writing servers, hostgroups and query rules"
  # Every node starts in its writer hostgroup; the Galera and Group Replication
  # checks then move each to the writer, backup writer, reader or offline
  # hostgroup in runtime. The highest weight makes mf-galera-1 the Galera writer.
  pxadmin > /dev/null <<'SQL'
DELETE FROM mysql_servers WHERE hostgroup_id IN (10, 11, 12, 19, 30, 31, 32, 39);
INSERT INTO mysql_servers (hostgroup_id, hostname, port, weight, use_ssl, comment) VALUES
  (10, 'mf-galera-1', 3306, 1000, 0, 'galera-1'),
  (10, 'mf-galera-2', 3306, 100, 0, 'galera-2'),
  (10, 'mf-galera-3', 3306, 100, 0, 'galera-3'),
  (30, 'mf-ic-1', 3306, 100, 1, 'ic-1'),
  (30, 'mf-ic-2', 3306, 100, 1, 'ic-2'),
  (30, 'mf-ic-3', 3306, 100, 1, 'ic-3');
DELETE FROM mysql_galera_hostgroups WHERE writer_hostgroup = 10;
INSERT INTO mysql_galera_hostgroups (writer_hostgroup, backup_writer_hostgroup, reader_hostgroup, offline_hostgroup,
  active, max_writers, writer_is_also_reader, max_transactions_behind, comment)
  VALUES (10, 11, 12, 19, 1, 1, 2, 100, 'mf_galera: one writer; the backup writers also read');
DELETE FROM mysql_group_replication_hostgroups WHERE writer_hostgroup = 30;
INSERT INTO mysql_group_replication_hostgroups (writer_hostgroup, backup_writer_hostgroup, reader_hostgroup,
  offline_hostgroup, active, max_writers, writer_is_also_reader, max_transactions_behind, comment)
  VALUES (30, 31, 32, 39, 1, 1, 0, 100, 'mfcluster: the primary writes; the secondaries read');
DELETE FROM mysql_query_rules WHERE rule_id IN (10, 20, 30);
INSERT INTO mysql_query_rules (rule_id, active, match_pattern, destination_hostgroup, apply, comment)
  VALUES (10, 1, '^/\* galera \*/', 10, 1, 'statements tagged /* galera */ go to the Galera writer');
INSERT INTO mysql_query_rules (rule_id, active, match_digest, destination_hostgroup, apply, comment)
  VALUES (20, 1, '^SELECT .* FOR UPDATE', 30, 1, 'locking reads go to the InnoDB Cluster primary'),
         (30, 1, '^SELECT', 32, 1, 'other reads go to the InnoDB Cluster secondaries');
LOAD MYSQL SERVERS TO RUNTIME;
SAVE MYSQL SERVERS TO DISK;
LOAD MYSQL QUERY RULES TO RUNTIME;
SAVE MYSQL QUERY RULES TO DISK;
SQL
}

# px_traffic: a few reads through the MySQL interface, one per query rule and
# the default route, so stats_mysql_connection_pool, stats_mysql_query_rules and
# stats_mysql_query_digest have rows. Nothing is written: the locking reads are
# rolled back.
px_traffic() {
  local i sql=""
  for i in $(seq 1 20); do
    sql="${sql}SELECT COUNT(*) FROM testdb.orders WHERE status = 'paid' AND customer_id = $i;
SELECT name, country FROM testdb.customers WHERE id = $i;
"
  done
  for i in $(seq 1 5); do
    sql="${sql}START TRANSACTION;
SELECT id, status FROM testdb.orders WHERE id = $i FOR UPDATE;
ROLLBACK;
/* galera */ SELECT COUNT(*) FROM testdb.orders WHERE product_id = $i;
SHOW GLOBAL STATUS LIKE 'Uptime';
"
  done
  printf '%s' "$sql" | pxfront > /dev/null
  log "proxysql: sent $((20 * 2 + 5 * 5)) statements through the MySQL interface"
}

# px_wait_hostgroups SECONDS: until the checks put one ONLINE writer and at
# least one ONLINE reader in runtime for each cluster.
px_wait_hostgroups() {
  local limit="${1:-60}" i
  for i in $(seq 1 "$limit"); do
    px_hostgroups_ok && { log "proxysql: writers and readers ONLINE (${i}s)"; return 0; }
    sleep 1
  done
  log "proxysql: hostgroups not ready within ${limit}s:"
  pxq "SELECT hostgroup_id, hostname, port, status FROM runtime_mysql_servers ORDER BY hostgroup_id, hostname" >&2 || true
  return 1
}
px_online() {   # px_online HOSTGROUP: ONLINE runtime servers in it, one host name per line
  pxq "SELECT hostname FROM runtime_mysql_servers WHERE hostgroup_id = $1 AND status = 'ONLINE' ORDER BY hostname" || true
}
px_count() { [ -n "$1" ] && echo "$1" | wc -l | tr -d ' ' || echo 0; }
px_hostgroups_ok() {
  [ "$(px_count "$(px_online 10)")" = 1 ] && [ "$(px_count "$(px_online 30)")" = 1 ] &&
    [ "$(px_count "$(px_online 12)")" -ge 1 ] && [ "$(px_count "$(px_online 32)")" -ge 1 ]
}

proxysql_up() {
  local c n
  for c in galera ic; do
    n="$(primary_of "$c" 2> /dev/null || true)"
    if [ -z "$n" ] || ! is_up "$n" || [ "$(rq "$n" "SELECT 1")" != 1 ]; then
      die "proxysql: $c has no running node that takes writes (bring it up first: $0 up galera ic)"
    fi
  done
  ensure_proxysql_creds
  create_monitor galera
  create_monitor ic
  run_proxysql
  wait_proxysql 60 || die "proxysql: Admin did not start"
  px_configure
  px_wait_hostgroups 60 || die "proxysql: hostgroups not ready"
  px_traffic
}

# px_refresh: after Galera or InnoDB Cluster nodes came up again as new
# containers under a running mf-proxysql (up, recover), ProxySQL kept them
# offline until its own up step (B6): it may have lost a recreated network
# and holds the old servers in runtime. Re-attach, reload the servers and wait
# for the hostgroups; a running ProxySQL is otherwise left alone.
px_refresh() {
  is_up proxysql || return 0
  px_attach
  pxq "LOAD MYSQL SERVERS TO RUNTIME" > /dev/null || true
  px_wait_hostgroups 60 || log "proxysql: the rebuilt nodes are still offline; run: $0 up proxysql"
}

proxysql_down() {
  docker rm -fv "$(cname proxysql)" > /dev/null 2>&1 && log "removed $(cname proxysql)" || true
  docker volume rm "$(volume proxysql)" > /dev/null 2>&1 || true
  rm -f "$STATE/proxysql".*
}

# px_version: ProxySQL's version (admin-version; stats_mysql_global has none).
px_version() { pxq "SELECT variable_value FROM global_variables WHERE variable_name = 'admin-version'"; }
px_summary() {   # one line: ONLINE/total per runtime hostgroup
  local s
  s="$(pxq "SELECT 'HG' || hostgroup_id || ' ' || SUM(status = 'ONLINE') || '/' || COUNT(*) FROM runtime_mysql_servers GROUP BY hostgroup_id ORDER BY hostgroup_id" | tr '\n' ' ')"
  [ -n "$s" ] && echo "${s}ONLINE; MySQL 36033" || echo "Admin does not answer as $PROXYSQL_ADMIN_USER"
}

# --- health ----------------------------------------------------------------
check_cluster() {   # prints one line per node; returns 1 when the cluster is not healthy
  local c="$1" n ok=0 line
  case "$c" in
    galera|pxc|codership)
      # Expected size 3: three data nodes, or two data nodes plus the
      # arbitrator (garbd is a member and counts in wsrep_cluster_size).
      for n in $(data_nodes "$c"); do
        if ! is_up "$n"; then echo "$c $n: down"; ok=1; continue; fi
        line="$(wsrep_line "$n")"
        echo "$c $n ($(cluster_version "$c")): wsrep_cluster_size/status/state = $line"
        [ "$line" = "3 Primary Synced" ] || ok=1
      done
      if [ -f "$STATE/$c.arbitrator" ]; then
        if is_up "$c-arb"; then echo "$c $c-arb: garbd running"
        else echo "$c $c-arb: down"; ok=1; fi
      fi ;;
    ic)
      local online=0 primaries=0 st p
      for n in $(nodes ic); do
        if ! is_up "$n"; then echo "ic $n: down"; ok=1; continue; fi
        line="$(ic_member_line "$n")"; echo "ic $n: $line"
        case "$line" in "ONLINE PRIMARY") online=$((online + 1)); primaries=$((primaries + 1)) ;; "ONLINE SECONDARY") online=$((online + 1)) ;; esac
      done
      [ "$online" = 3 ] && [ "$primaries" = 1 ] || ok=1
      p="$(ic_primary 2> /dev/null || true)"
      if [ -n "$p" ]; then
        st="$( ( export MF_PRIMARY="mf-$p"; ish "$p" <<'PY' 2> /dev/null ) | grep -o '"status": *"[A-Z_]*"' | head -1 || true
shell.connect(U(getenv("MF_PRIMARY")))
s = dba.get_cluster().status()
rs = s.get("defaultReplicaSet", {})
print(json.dumps({"status": rs.get("status"), "statusText": rs.get("statusText")}, default=lambda v: dict(v.items()) if hasattr(v, "items") else list(v)))
PY
)"
        echo "ic mysqlsh dba.get_cluster().status(): ${st:-unavailable}"
        case "$st" in *'"OK"'*) ;; *) ok=1 ;; esac
      fi
      if is_up ic-router; then
        local rw ro
        rw="$(router_route RW || true)"; ro="$(router_route RO || true)"
        echo "ic ic-router: RW 34306 -> ${rw:-none}, RO 34307 -> ${ro:-none}"
        [ -n "$rw" ] && [ -n "$ro" ] || ok=1
      else
        echo "ic ic-router: down"; ok=1
      fi ;;
    proxysql)
      if ! is_up proxysql; then echo "proxysql: down"; return 1; fi
      local p v rows got want
      for p in 36032 36033; do
        v="$(px_greeting "$p" || true)"
        if [ -n "$v" ]; then echo "proxysql 127.0.0.1:$p: MySQL protocol greeting, server version $v"
        else echo "proxysql 127.0.0.1:$p: no MySQL protocol greeting"; ok=1; fi
      done
      rows="$(pxq "SELECT hostgroup_id, hostname, port, status FROM runtime_mysql_servers ORDER BY hostgroup_id, hostname" || true)"
      if [ -z "$rows" ]; then echo "proxysql Admin as $PROXYSQL_ADMIN_USER: no answer or no runtime servers"; return 1; fi
      echo "$rows" | while read -r hg host p st; do echo "proxysql runtime_mysql_servers HG$hg $host:$p $st"; done
      px_hostgroups_ok || { echo "proxysql: want one ONLINE writer in HG10 and HG30 and an ONLINE reader in HG12 and HG32"; ok=1; }
      # Routing through the MySQL interface: rule 30 (a SELECT reaches an
      # InnoDB Cluster secondary), rule 10 (/* galera */ reaches the Galera
      # writer) and the default hostgroup 30 (a SHOW reaches the primary).
      for want in "32 SELECT @@hostname" "10 /* galera */ SELECT @@hostname" "30 SHOW GLOBAL VARIABLES LIKE 'hostname'"; do
        got="$(printf '%s;\n' "${want#* }" | pxfront 2> /dev/null | awk '{print $NF}' | tail -1 || true)"
        if [ -n "$got" ] && px_online "${want%% *}" | grep -Fxq "$got"; then
          echo "proxysql route \"${want#* }\" -> $got (HG${want%% *})"
        else
          echo "proxysql route \"${want#* }\" -> ${got:-no answer}, want an ONLINE server of HG${want%% *}"; ok=1
        fi
      done ;;
  esac
  return "$ok"
}

# --- commands --------------------------------------------------------------
cluster_up_one() {
  local c="$1"
  case "$c" in galera|pxc|codership) wsrep_up "$c" ;; ic) ic_up ;; proxysql) proxysql_up ;; esac
  check_cluster "$c"
}

UP_FAILED=0
up_groups() {   # up_groups GROUP...: bring the groups up in parallel, counting failures in UP_FAILED
  local c pids="" p rc
  for c in "$@"; do
    rm -f "$STATE/$c.ready" "$STATE/$c.fail"
    # Not inside && or ||: there bash ignores set -e in every function called.
    ( cluster_up_one "$c"; touch "$STATE/$c.ready" ) > "$LOGS/$c.log" 2>&1 &
    pids="$pids $!:$c"
    log "$c: starting in the background (log: $LOGS/$c.log)"
  done
  for p in $pids; do
    rc=0; wait "${p%%:*}" || rc=$?
    if [ "$rc" -ne 0 ]; then
      UP_FAILED=$((UP_FAILED + 1)); echo "see $LOGS/${p##*:}.log" > "$STATE/${p##*:}.fail"
      log "FAILED ${p##*:}: $(tail -5 "$LOGS/${p##*:}.log")"
    else log "${p##*:}: healthy"; fi
  done
}

cmd_up() {
  command -v docker > /dev/null || die "docker is required"
  mkdir -p "$STATE" "$LOGS"; load_creds
  local version="" arbitrator=0 segments=0 ssh=0 sshexec=0 args=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --version) [ "$#" -ge 2 ] || die "--version needs a version"; version="$2"; shift 2 ;;
      --arbitrator) arbitrator=1; shift ;;
      --segments) segments=1; shift ;;
      --ssh) ssh=1; shift ;;
      --ssh-exec) sshexec=1; shift ;;
      *) args="$args $1"; shift ;;
    esac
  done
  local cs c image clusters="" proxy=""
  # shellcheck disable=SC2086
  cs="$(selected_clusters $args)"
  # The up options apply to the Galera and PXC clusters in the selection and
  # are recorded in the lab state, so a plain up keeps them (down clears).
  local wsrep_sel=""
  for c in $cs; do case "$c" in galera|pxc|codership) wsrep_sel="$wsrep_sel $c" ;; esac; done
  if [ -n "$version" ] || [ "$arbitrator" = 1 ] || [ "$segments" = 1 ] || [ "$ssh" = 1 ] || [ "$sshexec" = 1 ]; then
    [ -n "$wsrep_sel" ] || die "--version/--arbitrator/--segments/--ssh/--ssh-exec apply to galera, pxc or codership"
  fi
  case " $wsrep_sel " in
    *" codership "*)
      [ "$arbitrator" = 1 ] && die "--arbitrator is not built for codership yet: use galera or pxc"
      [ "$sshexec" = 1 ] && die "--ssh-exec is not built for codership yet: use galera or pxc" ;;
  esac
  if [ -n "$version" ]; then
    # shellcheck disable=SC2086   # word splitting intended: one cluster per line list
    set -- $wsrep_sel
    [ "$#" -eq 1 ] || die "--version needs exactly one of galera, pxc or codership"
    local vc="$1"
    case "$vc" in
      galera) case " $GALERA_VERSIONS " in *" $version "*) ;; *) die "unknown galera version '$version' (known: $GALERA_VERSIONS)" ;; esac ;;
      pxc) case " $PXC_VERSIONS " in *" $version "*) ;; *) die "unknown pxc version '$version' (known: $PXC_VERSIONS)" ;; esac ;;
      codership) case " $CODERSHIP_VERSIONS " in *" $version "*) ;; *) die "unknown codership version '$version' (known: $CODERSHIP_VERSIONS)" ;; esac ;;
    esac
    local recorded; recorded="$(cluster_version "$vc")"
    if [ -f "$STATE/$vc.version" ] && [ "$recorded" != "$version" ]; then
      die "$vc is version $recorded; one version at a time under the existing names. Start over with: $0 down $vc"
    fi
    # The recorded state alone is not enough: a data volume that survived down
    # (or a lost state file) would make version $version open a datadir from
    # another version, an unsupported downgrade. Refuse on the actual volumes.
    if [ ! -f "$STATE/$vc.version" ]; then
      local old_vols; old_vols="$(docker volume ls --format '{{.Name}}' | grep -E "^mf-$vc-[0-9]+-data$" || true)"
      [ -z "$old_vols" ] || die "$vc has data volumes but no recorded version (a previous down could not remove them): $(echo $old_vols). Start over with: $0 down $vc"
    fi
    echo "$version" > "$STATE/$vc.version"
  fi
  for c in $wsrep_sel; do
    [ "$arbitrator" = 1 ] && touch "$STATE/$c.arbitrator"
    [ "$segments" = 1 ] && touch "$STATE/$c.segments"
    [ "$ssh" = 1 ] && touch "$STATE/$c.ssh"
    [ "$sshexec" = 1 ] && touch "$STATE/$c.sshexec"
  done
  for c in $cs; do
    image="$(group_image "$c")"
    # shellcheck disable=SC2046
    docker image inspect "$image" > /dev/null 2>&1 || { log "pulling $image"; docker pull -q $(cluster_platform_args "$c") "$image" > /dev/null; }
    if [ "$c" = proxysql ]; then proxy=proxysql; else clusters="$clusters $c"; fi
  done
  # shellcheck disable=SC2086
  if [ -n "$clusters" ]; then up_groups $clusters; fi
  # ProxySQL fronts Galera and InnoDB Cluster, so it starts after them; when
  # it is already running and not selected, it picks up the rebuilt nodes.
  if [ -n "$proxy" ]; then up_groups proxysql
  else case " $clusters " in *" galera "*|*" ic "*) px_refresh ;; esac; fi
  cmd_status
  [ "$UP_FAILED" -eq 0 ] || { log "$UP_FAILED cluster(s) failed; the rest are usable."; return 1; }
}

cmd_down() {
  local cs c n; cs="$(selected_clusters "$@")"
  # ProxySQL first: it is attached to the Galera and InnoDB Cluster networks.
  case " $cs " in *" proxysql "*) proxysql_down ;; esac
  local failed=0 v
  for c in $cs; do
    [ "$c" = proxysql ] && continue
    # Galera and PXC: every container that mounts a cluster data volume goes
    # first (the sshd sidecars, the exec containers running or stopped, the
    # arbitrator), else the volume removal below fails "volume is in use" and
    # a following up reuses the datadir (silent when they never existed).
    if [ "$c" = galera ] || [ "$c" = pxc ] || [ "$c" = codership ]; then
      for n in $(nodes "$c"); do
        docker rm -f "$(cname "$n")-sshd" > /dev/null 2>&1 && log "removed $(cname "$n")-sshd" || true
        docker rm -f "$(exec_cname "$n")" > /dev/null 2>&1 && log "removed $(exec_cname "$n")" || true
      done
      docker rm -f "$(arb_name "$c")" > /dev/null 2>&1 && log "removed $(arb_name "$c")" || true
    fi
    for n in $(nodes "$c") $( [ "$c" = ic ] && echo ic-router ); do
      docker rm -fv "$(cname "$n")" > /dev/null 2>&1 && log "removed $(cname "$n")" || true
    done
    for n in $(nodes "$c") $( [ "$c" = ic ] && echo ic-router ); do
      docker volume rm "$(volume "$n")" > /dev/null 2>&1 || true
    done
    [ "$c" = pxc ] && docker volume rm mf-pxc-certs mf-pxc-conf > /dev/null 2>&1 || true
    # A data volume that survives means a container still mounts it; say which
    # one and fail, or a following up would silently reuse the datadir.
    for v in $(docker volume ls --format '{{.Name}}' | grep -E "^mf-$c-.+-data$" || true); do
      log "ERROR: volume $v still exists; container(s) still using it:"
      docker ps -a --filter "volume=$v" --format '  {{.Names}} ({{.Image}}, {{.Status}})' >&2
      failed=1
    done
    # A ProxySQL that stays leaves the network (up proxysql attaches it again).
    if exists proxysql; then docker network disconnect -f "$(network "$c")" "$(cname proxysql)" > /dev/null 2>&1 || true; fi
    docker network rm "$(network "$c")" > /dev/null 2>&1 || true
    rm -f "$STATE/$c".*
  done
  [ "$failed" -eq 0 ] || die "down $cs: data volume(s) left behind; remove the container(s) above and run '$0 down $cs' again"
}

cmd_status() {
  load_creds
  local n c v detail
  printf '%-10s %-14s %-8s %-6s %-26s %s\n' NAME CONTAINER STATE PORT VERSION DETAIL
  local list="$ALL_NODES"
  if exists codership-1 || exists codership-2 || exists codership-3; then
    list="$list codership-1 codership-2 codership-3"
  fi
  for n in $list; do
    c="$(cluster_of "$n")"
    if ! is_up "$n"; then printf '%-10s %-14s %-8s %-6s %-26s %s\n' "$n" "$(cname "$n")" down "$(port "$n")" - -; continue; fi
    case "$n" in
      ic-router) v="mysqlrouter"; detail="RW -> $(router_route RW || echo none), RO -> $(router_route RO || echo none)" ;;
      proxysql) v="$(px_version || true)"
        v="ProxySQL ${v%%-*}"; detail="$(px_summary)" ;;
      ic-*) v="$(rq "$n" "SELECT VERSION()" || true)"; detail="$(ic_member_line "$n")" ;;
      *) v="$(rq "$n" "SELECT VERSION()" || true)"; detail="size/status/state $(wsrep_line "$n")" ;;
    esac
    printf '%-10s %-14s %-8s %-6s %-26s %s\n' "$n" "$(cname "$n")" running "$(port "$n")" "${v:-?}" "$detail"
  done
  local c st
  for c in galera pxc; do
    if [ -f "$STATE/$c.arbitrator" ]; then
      st=down; is_up "$c-arb" && st=running
      printf '%-10s %-14s %-8s %-6s %-26s %s\n' "$c-arb" "$(arb_name "$c")" "$st" - garbd "$c arbitrator (two data nodes)"
    fi
    if [ -f "$STATE/$c.ssh" ]; then
      for n in $(data_nodes "$c"); do
        st=down; docker ps --format '{{.Names}}' 2> /dev/null | grep -Fxq "$(cname "$n")-sshd" && st=running
        printf '%-10s %-14s %-8s %-6s %-26s %s\n' "$n-sshd" "$(cname "$n")-sshd" "$st" "$(sshd_port "$n")" sshd "/data read-only (profile cluster-$n-ssh)"
      done
    fi
    if [ -f "$STATE/$c.sshexec" ]; then
      for n in $(data_nodes "$c"); do
        st=off; docker ps --format '{{.Names}}' 2> /dev/null | grep -Fxq "$(exec_cname "$n")" && st=running
        printf '%-10s %-14s %-8s %-6s %-26s %s\n' "$n-exec" "$(exec_cname "$n")" "$st" "$(exec_port "$n")" sshd "/var/lib/mysql read-write, on demand: exec-up $n (profile cluster-$n-exec)"
      done
    fi
  done
}

cmd_check() {
  load_creds
  local cs c rc=0; cs="$(selected_clusters "$@")"
  for c in $cs; do check_cluster "$c" || { rc=1; log "$c: NOT healthy"; }; done
  return "$rc"
}

cmd_fail() {
  valid_node "$1"; is_up "$1" || die "$1 is not running"
  docker stop -t 30 "$(cname "$1")" > /dev/null
  log "$1 stopped (docker stop); recover with: $0 recover $1"
}

# crash NAME: an unclean stop (SIGKILL). grastate.dat keeps seqno -1, so a later
# bootstrap choice has to use InnoDB recovery (pick_bootstrap already does).
# Galera/PXC nodes only: ic nodes run with --restart unless-stopped, so Docker
# would start a killed ic node again at once.
cmd_crash() {
  valid_node "$1"; is_up "$1" || die "$1 is not running"
  case "$(cluster_of "$1")" in galera|pxc|codership) ;; *) die "crash applies to galera, pxc and codership nodes" ;; esac
  docker kill -s KILL "$(cname "$1")" > /dev/null
  log "$1 killed (docker kill -s KILL; no clean shutdown, grastate.dat keeps seqno -1); recover with: $0 recover $1"
}

cmd_recover() {
  local n="$1" c o peer=""
  valid_node "$n"; load_creds; mkdir -p "$STATE" "$LOGS"
  is_up "$n" && { log "$n already running"; return 0; }
  c="$(cluster_of "$n")"
  case "$c" in
    proxysql)
      docker start "$(cname proxysql)" > /dev/null
      wait_proxysql 60 || die "proxysql did not start"
      px_attach
      # A restart empties the stats tables.
      px_wait_hostgroups 60 || die "proxysql: hostgroups not ready"
      px_traffic ;;
    galera|pxc|codership)
      for o in $(nodes "$c"); do [ "$o" != "$n" ] && is_up "$o" && peer="$o"; done
      if [ -z "$peer" ]; then log "$c: no node is running; bringing the cluster up instead"; wsrep_up "$c"; return; fi
      [ "$c" = pxc ] && pxc_certs
      run_wsrep_node "$n" join
      wait_ready "$n" 400 && wait_synced "$n" 400 || die "$n did not rejoin"
      [ "$c" = galera ] && px_refresh ;;
    ic)
      if [ "$n" = ic-router ]; then router_up; return; fi
      docker start "$(cname "$n")" > /dev/null
      wait_ready "$n" 300 || die "$n did not start"
      if ! wait_ic_online 90; then
        log "$n did not rejoin by itself; running rejoin_instance"
        local p; p="$(ic_primary)" || die "ic: no primary"
        ( export MF_TARGET="$(cname "$n")" MF_PRIMARY="mf-$p"
          ish "$p" <<'PY' ) || true
shell.connect(U(getenv("MF_PRIMARY")))
dba.get_cluster().rejoin_instance(U(getenv("MF_TARGET")))
PY
        wait_ic_online 300 || die "$n did not rejoin"
      fi
      px_refresh ;;
  esac
  log "$n recovered"
}

# --- fixtures --------------------------------------------------------------
cmd_fixtures() {
  local state="" out="$REPO/test/fixtures/cluster" cs=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --out) [ "$#" -ge 2 ] || die "--out needs a directory"; out="$2"; shift 2 ;;
      -*) die "unknown option $1" ;;
      *) if [ -z "$state" ]; then state="$1"; else cs="$cs $1"; fi; shift ;;
    esac
  done
  case "$state" in ''|*[!a-z0-9-]*) die "usage: fixtures STATE [CLUSTER...] [--out DIR] (STATE: lowercase word, e.g. healthy)" ;; esac
  load_creds; mkdir -p "$out"
  local c n
  # shellcheck disable=SC2086
  if [ -z "$cs" ]; then cs="$CLUSTERS"; else cs="$(selected_clusters $cs)"; fi
  for c in $cs; do
    case "$c" in proxysql) log "fixtures: proxysql is not recorded here (skipped)"; continue ;; esac
    for n in $(nodes "$c"); do
      if ! is_up "$n"; then log "fixtures: $n is down (not captured)"; continue; fi
      capture_node "$n" "$state" "$out"
    done
    if [ "$c" = ic ]; then capture_ic_extras "$state" "$out"; fi
  done
  write_fixture_index "$out"
}

capture_node() {
  local n="$1" state="$2" out="$3"
  ( export MYSQL_PWD="$ROOT_PASSWORD" ROOT_PASSWORD MF_ADMIN_PASSWORD MF_READ_PASSWORD
    python3 - "$(cname "$n")" "$(client "$n")" "$(cluster_of "$n")" "$n" "$state" "$out" "$(image_of "$n")" <<'PY'
import datetime, json, os, re, subprocess, sys
import xml.etree.ElementTree as ET

container, client, cluster, node, state, out_dir, image = sys.argv[1:8]
NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
SECRET_NAME = re.compile(r"(auth|password|passwd|secret|token)", re.I)
SECRETS = [os.environ[k] for k in ("ROOT_PASSWORD", "MF_ADMIN_PASSWORD", "MF_READ_PASSWORD") if os.environ.get(k)]


def run(sql):
    p = subprocess.run(["docker", "exec", "-e", "MYSQL_PWD", container, client, "-uroot", "--xml", "-e", sql],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        err = [l for l in p.stderr.decode("utf-8", "replace").splitlines() if l.startswith("ERROR")]
        return None, (err[-1] if err else "exit %d" % p.returncode)
    text = p.stdout.decode("utf-8", "replace").strip()
    if not text:
        return {"columns": [], "rows": []}, None
    root = ET.fromstring(text)
    columns, rows = [], []
    for row in root.findall("row"):
        fields = row.findall("field")
        if not columns:
            columns = [f.get("name") for f in fields]
        rows.append([None if f.get(NIL) == "true" else (f.text or "") for f in fields])
    return {"columns": columns, "rows": rows}, None


def scrub(result):
    """Redact secret-like variables and columns and any value containing a lab password."""
    cols = [c.lower() for c in result.get("columns", [])]
    secret_cols = set(i for i, c in enumerate(cols) if SECRET_NAME.search(c))
    for row in result.get("rows", []):
        name = row[0] if cols[:1] == ["variable_name"] else None
        for i, v in enumerate(row):
            if v is None:
                continue
            if i in secret_cols and v != "":
                row[i] = "<redacted>"
                continue
            if name is not None and i == 1 and SECRET_NAME.search(name) and v not in ("", "********"):
                row[i] = "<redacted>"
            for s in SECRETS:
                if s in v:
                    row[i] = row[i].replace(s, "<redacted>")
    return result


def table_columns(schema, table):
    r, _ = run("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA='%s' AND TABLE_NAME='%s' "
               "ORDER BY ORDINAL_POSITION" % (schema, table))
    return [row[0] for row in (r or {}).get("rows", [])]


queries = []
if cluster in ("galera", "pxc"):
    queries += [
        ("identity", "SELECT @@version AS version, @@version_comment AS version_comment, @@hostname AS hostname, "
                     "@@port AS port, @@server_id AS server_id, @@read_only AS read_only, @@wsrep_on AS wsrep_on, "
                     "@@wsrep_node_name AS wsrep_node_name"),
        ("wsrep_status", "SHOW GLOBAL STATUS LIKE 'wsrep%'"),
        ("wsrep_variables", "SHOW GLOBAL VARIABLES LIKE 'wsrep%'"),
        ("wsrep_tables", "SELECT TABLE_SCHEMA, TABLE_NAME, ENGINE, TABLE_TYPE FROM information_schema.TABLES "
                         "WHERE TABLE_SCHEMA IN ('mysql', 'performance_schema', 'information_schema') "
                         "AND (TABLE_NAME LIKE '%wsrep%' OR TABLE_NAME LIKE 'pxc%') ORDER BY 1, 2"),
    ]
    if cluster == "galera":
        queries.append(("wsrep_plugins", "SELECT PLUGIN_NAME, PLUGIN_STATUS, PLUGIN_TYPE, PLUGIN_LIBRARY "
                                         "FROM information_schema.ALL_PLUGINS WHERE PLUGIN_NAME LIKE '%WSREP%' ORDER BY 1"))
    else:
        queries.append(("wsrep_plugins", "SELECT PLUGIN_NAME, PLUGIN_STATUS, PLUGIN_TYPE, PLUGIN_LIBRARY "
                                         "FROM information_schema.PLUGINS WHERE PLUGIN_NAME LIKE '%wsrep%' ORDER BY 1"))
        queries.append(("pxc_variables", "SHOW GLOBAL VARIABLES LIKE 'pxc%'"))
else:
    queries += [
        ("identity", "SELECT @@version AS version, @@version_comment AS version_comment, @@hostname AS hostname, "
                     "@@port AS port, @@server_id AS server_id, @@report_host AS report_host, @@read_only AS read_only, "
                     "@@super_read_only AS super_read_only, @@server_uuid AS server_uuid"),
        ("replication_group_members", "SELECT * FROM performance_schema.replication_group_members"),
        ("replication_group_member_stats", "SELECT * FROM performance_schema.replication_group_member_stats"),
        ("group_replication_variables", "SHOW GLOBAL VARIABLES LIKE 'group_replication%'"),
        # 8.4 names its Group Replication status counters Gr_*.
        ("group_replication_status", "SHOW GLOBAL STATUS WHERE Variable_name LIKE 'group\\_replication%' "
                                     "OR Variable_name LIKE 'Gr\\_%'"),
        ("replication_group_communication_information",
         "SELECT * FROM performance_schema.replication_group_communication_information"),
        ("replication_connection_status", "SELECT * FROM performance_schema.replication_connection_status"),
        ("replication_applier_status", "SELECT * FROM performance_schema.replication_applier_status"),
        ("gtid", "SELECT @@gtid_mode AS gtid_mode, @@gtid_executed AS gtid_executed, @@gtid_purged AS gtid_purged"),
        ("plugins", "SELECT PLUGIN_NAME, PLUGIN_STATUS, PLUGIN_TYPE, PLUGIN_LIBRARY FROM information_schema.PLUGINS "
                    "WHERE PLUGIN_NAME IN ('group_replication', 'clone') ORDER BY 1"),
        ("metadata_schema_version", "SELECT * FROM mysql_innodb_cluster_metadata.schema_version"),
        ("metadata_v2_clusters", "SELECT * FROM mysql_innodb_cluster_metadata.v2_clusters"),
        ("metadata_v2_instances", "SELECT * FROM mysql_innodb_cluster_metadata.v2_instances"),
        ("metadata_v2_routers", "SELECT * FROM mysql_innodb_cluster_metadata.v2_routers"),
        ("metadata_v2_this_instance", "SELECT * FROM mysql_innodb_cluster_metadata.v2_this_instance"),
    ]

doc = {
    "fixture": "cluster-matrix", "schema": "cluster-fixture-1", "cluster": cluster, "node": node,
    "container": container, "image": image, "state": state,
    "captured_at": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
    "queries": {},
}
for key, sql in queries:
    result, err = run(sql)
    entry = {"sql": sql}
    if err:
        entry["error"] = err
    else:
        if not result["columns"] and sql.startswith("SELECT * FROM "):
            schema, table = sql[len("SELECT * FROM "):].split(".")
            result["columns"] = table_columns(schema, table)
        if not result["columns"] and sql.startswith("SHOW GLOBAL"):
            result["columns"] = ["Variable_name", "Value"]
        entry.update(scrub(result))
    doc["queries"][key] = entry

# Every wsrep or pxc table the server has, whole.
tables = doc["queries"].get("wsrep_tables", {}).get("rows", [])
for schema, table, _engine, _type in tables:
    sql = "SELECT * FROM `%s`.`%s`" % (schema, table)
    result, err = run(sql)
    entry = {"sql": sql}
    if err:
        entry["error"] = err
    else:
        if not result["columns"]:
            result["columns"] = table_columns(schema, table)
        entry.update(scrub(result))
    doc["queries"]["table:%s.%s" % (schema, table)] = entry

role = ""
if cluster == "ic":
    members = doc["queries"]["replication_group_members"]
    if "rows" in members and members["columns"]:
        h, r, s = (members["columns"].index(c) for c in ("MEMBER_HOST", "MEMBER_ROLE", "MEMBER_STATE"))
        for row in members["rows"]:
            if row[h] == container:
                role = (row[r] or "").lower() if row[s] == "ONLINE" else (row[s] or "").lower()
    doc["member_role"] = role or None
name = "%s-%s-%s%s.json" % (cluster, state, node, "-" + role if role else "")
path = os.path.join(out_dir, name)
with open(path, "w") as f:
    json.dump(doc, f, indent=1, sort_keys=False)
    f.write("\n")
print(path)
PY
  ) | while read -r p; do log "fixture $p"; done
}

capture_ic_extras() {   # mysqlsh cluster status and router routing for one state
  local state="$1" out="$2" p status rw="" ro=""
  p="$(ic_primary 2> /dev/null || true)"
  [ -n "$p" ] || { log "fixtures: no InnoDB Cluster primary; status not captured"; return 0; }
  status="$( ( export MF_PRIMARY="mf-$p"; ish "$p" <<'PY' 2> /dev/null ) | grep '^{' | tail -1 || true
shell.connect(U(getenv("MF_PRIMARY")))
print(json.dumps(dba.get_cluster().status({"extended": 1}), default=lambda v: dict(v.items()) if hasattr(v, "items") else list(v)))
PY
)"
  if is_up ic-router; then rw="$(router_route RW || true)"; ro="$(router_route RO || true)"; fi
  ( STATUS="$status" RW="$rw" RO="$ro" ROUTER_UP="$(is_up ic-router && echo 1 || echo 0)" python3 - "$state" "$out" "mf-$p" <<'PY'
import datetime, json, os, sys
state, out, primary = sys.argv[1:4]
now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
try:
    status = json.loads(os.environ["STATUS"])
except ValueError:
    status = None
docs = {
    "ic-%s-shell-status.json" % state: {
        "fixture": "cluster-matrix", "schema": "cluster-fixture-1", "cluster": "ic", "state": state,
        "captured_at": now, "source": "mysqlsh --py dba.get_cluster().status({\"extended\": 1}) on %s" % primary,
        "status": status},
    "ic-%s-router.json" % state: {
        "fixture": "cluster-matrix", "schema": "cluster-fixture-1", "cluster": "ic", "state": state,
        "captured_at": now, "router_running": os.environ["ROUTER_UP"] == "1",
        "source": "SELECT @@hostname through mf-ic-router:6446 (RW, host 34306) and :6447 (RO, host 34307)",
        "routes": {"rw": {"host_port": 34306, "reached": os.environ["RW"] or None},
                   "ro": {"host_port": 34307, "reached": os.environ["RO"] or None}}},
}
for name, doc in docs.items():
    with open(os.path.join(out, name), "w") as f:
        json.dump(doc, f, indent=1)
        f.write("\n")
    print(os.path.join(out, name))
PY
  ) | while read -r f; do log "fixture $f"; done
}

write_fixture_index() {
  python3 - "$1" <<'PY'
import json, os, sys
out = sys.argv[1]
files = []
for name in sorted(os.listdir(out)):
    if not name.endswith(".json") or name == "index.json":
        continue
    with open(os.path.join(out, name)) as f:
        d = json.load(f)
    if not isinstance(d, dict) or d.get("fixture") != "cluster-matrix":
        continue   # another recorder's file (e.g. cluster-<server>.json replays)
    files.append({"file": name, "cluster": d.get("cluster"), "state": d.get("state"), "node": d.get("node"),
                  "member_role": d.get("member_role"), "captured_at": d.get("captured_at")})
with open(os.path.join(out, "index.json"), "w") as f:
    json.dump({"fixture": "cluster-matrix", "generator": "scripts/cluster-matrix.sh fixtures", "files": files}, f, indent=1)
    f.write("\n")
PY
}

# --- profiles --------------------------------------------------------------
profile_rows() {   # profile node port
  local n
  for n in $(data_nodes galera) $(data_nodes pxc) ic-1 ic-2 ic-3; do echo "cluster-$n $n $(port "$n")"; done
  if [ -f "$STATE/codership.version" ] || exists codership-1 || [ "${PROFILES_ONLY:-}" != "${PROFILES_ONLY#*codership}" ]; then
    for n in $(data_nodes codership); do echo "cluster-$n $n $(port "$n")"; done
  fi
  echo "cluster-ic-router-rw ic-router 34306"
}

# PROFILES_ONLY: the lab selection for profiles (empty: every lab), set by
# cmd_profiles from its positional arguments or MYFLAMES_LIVE_LABS_ONLY.
PROFILES_ONLY=""
selected_lab() {   # selected_lab CLUSTER: no selection, or CLUSTER is in it
  [ -z "$PROFILES_ONLY" ] && return 0
  case " $PROFILES_ONLY " in *" $1 "*) return 0 ;; esac
  return 1
}
selected_profile_rows() {   # the profile_rows of the selected labs
  local p n port
  while read -r p n port; do
    if selected_lab "$(cluster_of "$n")"; then echo "$p $n $port"; fi
  done < <(profile_rows)
}

# Health smoke through the workspace endpoint (/api/live/health ->
# health.health_report, myflames/ui.py): the read the removed
# `myflames health` command ran. Writes the report JSON to "$2".
health_smoke() {
  ( cd "$MYFLAMES_SRC" && HOME="$MYFLAMES_HOME" MYFLAMES_SECRET_BACKEND=vault PYTHONPATH="$MYFLAMES_SRC" \
    python3 - "$1" "$2" <<'PY'
import json, sys
from myflames import ui
from myflames.workspace_store import WorkspaceStore
name, out = sys.argv[1:3]


class Workspace(object):
    store = WorkspaceStore()


profile = [p for p in Workspace.store.list('profile') if p['name'] == name][0]
connection = dict((k, profile.get(k)) for k in ('host', 'port', 'user', 'ssl_mode', 'ssl_ca', 'type', 'read_only'))
connection['profile_id'] = profile['id']
report = ui.api_response('/api/live/health', {'connection': connection, 'interval': 1}, Workspace())
with open(out, 'w') as f:
    json.dump(report, f, indent=1)
PY
  )
}

# physical_path PATH: PATH with symlinks, "." and ".." resolved by the kernel
# (cd -P, pwd -P), also when it does not exist yet: the physical path of its
# nearest existing directory plus the missing names. Fails for a missing "."
# or ".." name or a symlink that does not lead to a directory.
physical_path() {
  local path="$1" rest="" name
  case "$path" in /*) ;; *) path="$PWD/$path" ;; esac
  while [ ! -d "$path" ]; do
    [ -L "$path" ] && return 1
    name="${path##*/}"
    case "$name" in .|..) return 1 ;; esac
    [ -n "$name" ] && rest="/$name$rest"
    path="${path%/*}"
    [ -n "$path" ] || path=/
  done
  path="$(cd -P "$path" && pwd -P)" || return 1
  echo "${path%/}$rest"
}

# under DIR PATH: PATH is DIR or inside it (both physical).
under() { case "${2%/}/" in "${1%/}/"*) return 0 ;; esac; return 1; }

# Same guard as scripts/ga-matrix.sh: refuse a MYFLAMES_HOME that is the real
# home (or contains it), or whose store or itself is the real ~/.myflames or
# inside it, by physical path, before anything is created.
check_myflames_home() {
  local target home store lab
  target="$(physical_path "$MYFLAMES_HOME")" || die "MYFLAMES_HOME must be a directory path: $MYFLAMES_HOME"
  home="$(cd -P "$HOME" && pwd -P)" || die "cannot resolve HOME"
  under "$target" "$home" && die "MYFLAMES_HOME must not be your real home"
  store="$(physical_path "$HOME/.myflames")" || die "cannot resolve $HOME/.myflames"
  under "$store" "$target" && die "MYFLAMES_HOME must not be inside your real ~/.myflames"
  lab="$(physical_path "$target/.myflames")" || die "MYFLAMES_HOME/.myflames must be a directory path"
  under "$store" "$lab" && die "MYFLAMES_HOME/.myflames must not be your real ~/.myflames"
  MYFLAMES_HOME="$target"
}

parse_home() {   # --home DIR overrides MYFLAMES_HOME
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --home) [ "$#" -ge 2 ] || die "--home needs a directory"; MYFLAMES_HOME="$2"; shift 2 ;;
      *) die "unknown argument $1" ;;
    esac
  done
}

# save_profile NAME PORT USER: a development connection to 127.0.0.1:PORT with
# the password in $PW remembered.
save_profile() {
  ( cd "$MYFLAMES_SRC" && HOME="$MYFLAMES_HOME" MYFLAMES_SECRET_BACKEND=vault PYTHONPATH="$MYFLAMES_SRC" \
    python3 - "$1" "$2" "$3" <<'PY'
import os, sys
from myflames.workspace_store import WorkspaceStore
name, port, user = sys.argv[1:4]
store = WorkspaceStore()
existing = [p for p in store.list('profile') if p['name'] == name]
# ssl_mode is saved explicitly: a saved password is only released to the
# exact TLS settings it was saved with, and the workspace sends PREFERRED.
store.save('profile', {'name': name, 'host': '127.0.0.1', 'port': int(port), 'user': user,
                       'ssl_mode': 'PREFERRED', 'ssl_ca': '', 'type': 'development', 'read_only': False},
           key=existing[0]['id'] if existing else None, password=os.environ['PW'], remember=True)
PY
  )
}

# save_ssh_profile NAME NODE [exec]: a saved SSH connection (kind
# ssh_connection) to the node's sshd sidecar, key-only as mflab, with the
# read-only data volume as the starting folder (--ssh scenario); with exec, to
# the node's exec container (port + 20, starting folder /var/lib/mysql),
# key-only as the server account mysql.
save_ssh_profile() {
  local port dir user
  if [ "${3:-}" = exec ]; then port="$(exec_port "$2")"; dir=/var/lib/mysql; user=mysql
  else port="$(sshd_port "$2")"; dir=/data; user=mflab; fi
  ( cd "$MYFLAMES_SRC" && HOME="$MYFLAMES_HOME" MYFLAMES_SECRET_BACKEND=vault PYTHONPATH="$MYFLAMES_SRC" \
    python3 - "$1" "$port" "$user" "$(ssh_key)" "$dir" <<'PY'
import sys
from myflames.workspace_store import WorkspaceStore
from myflames import ssh_connections
name, port, user, key_path, remote_dir = sys.argv[1:6]
store = WorkspaceStore()
existing = [p for p in store.list('ssh_connection') if p['name'] == name]
payload = {'name': name, 'host': '127.0.0.1', 'port': int(port), 'user': user,
           'auth': 'key', 'key_path': key_path, 'remote_dir': remote_dir, 'local_dir': ''}
if existing:
    payload['id'] = existing[0]['id']
ssh_connections.save(store, {'connection': payload})
PY
  )
}

# ssh_smoke PORT: key-only login as mflab and a read of the node's grastate.dat
# through the read-only mount; the known_hosts file stays in the isolated home.
ssh_smoke() {
  ssh -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new \
      -o UserKnownHostsFile="$(ssh_key).known_hosts" -o ConnectTimeout=5 \
      -i "$(ssh_key)" -p "$1" mflab@127.0.0.1 'cat /data/grastate.dat > /dev/null' < /dev/null 2> /dev/null
}

# px_smoke PROFILE OUT: the workspace's ProxySQL read (/api/live/proxysql) with
# the saved profile; writes the report to OUT and fails unless it is ProxySQL
# with servers.
px_smoke() {
  ( cd "$MYFLAMES_SRC" && HOME="$MYFLAMES_HOME" MYFLAMES_SECRET_BACKEND=vault PYTHONPATH="$MYFLAMES_SRC" \
    python3 - "$1" "$2" <<'PY'
import json, sys
from myflames import ui
from myflames.workspace_store import WorkspaceStore
name, out = sys.argv[1:3]


class Workspace(object):
    store = WorkspaceStore()


profile = [p for p in Workspace.store.list('profile') if p['name'] == name][0]
connection = dict((k, profile.get(k)) for k in ('host', 'port', 'user', 'ssl_mode', 'ssl_ca', 'type', 'read_only'))
connection['profile_id'] = profile['id']
report = ui.api_response('/api/live/proxysql', {'connection': connection}, Workspace())
with open(out, 'w') as f:
    json.dump(report, f, indent=1)
if not (report.get('is_proxysql') and report.get('servers')):
    sys.exit('not a ProxySQL Admin with servers: %s' % report.get('message'))
PY
  )
}

cmd_profiles() {
  # Optional lab selection: positional LAB..., else MYFLAMES_LIVE_LABS_ONLY
  # (scripts/live-tests.sh exports it per lane), comma- or space-separated.
  # Only the selected labs' profiles are saved and smoked; no selection keeps
  # every lab.
  local labs=""
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --home) [ "$#" -ge 2 ] || die "--home needs a directory"; MYFLAMES_HOME="$2"; shift 2 ;;
      -*) die "unknown argument $1" ;;
      *) labs="$labs $1"; shift ;;
    esac
  done
  if [ -n "$labs" ]; then PROFILES_ONLY="$(echo $labs | tr ',' ' ')"
  else PROFILES_ONLY="$(echo ${MYFLAMES_LIVE_LABS_ONLY:-} | tr ',' ' ')"; fi
  local c; for c in $PROFILES_ONLY; do valid_cluster "$c"; done
  check_myflames_home
  load_creds; mkdir -p "$MYFLAMES_HOME" "$STATE"; chmod 700 "$MYFLAMES_HOME"
  local p n port save_fails=0 proxy=0
  while read -r p n port; do
    if ( export PW="$MF_ADMIN_PASSWORD"; save_profile "$p" "$port" mf_admin ); then
      log "profile $p saved (127.0.0.1:$port, mf_admin, $(image_of "$n"), password remembered)"
    else log "profile $p NOT saved"; save_fails=$((save_fails + 1)); fi
  done < <(selected_profile_rows)
  # ProxySQL Admin, while mf-proxysql runs.
  if selected_lab proxysql && is_up proxysql; then
    if [ -z "${PROXYSQL_ADMIN_PASSWORD:-}" ]; then
      log "profile proxysql-admin NOT saved: no PROXYSQL_ADMIN_PASSWORD in $CREDS_FILE (run: $0 up proxysql)"
      save_fails=$((save_fails + 1))
    elif ( export PW="$PROXYSQL_ADMIN_PASSWORD"; save_profile proxysql-admin 36032 "$PROXYSQL_ADMIN_USER" ); then
      log "profile proxysql-admin saved (127.0.0.1:36032, $PROXYSQL_ADMIN_USER, password remembered)"; proxy=1
    else log "profile proxysql-admin NOT saved"; save_fails=$((save_fails + 1)); fi
  fi
  # SSH connections (--ssh): one per node of each Galera/PXC cluster that was
  # brought up with --ssh, key-only as mflab, starting folder /data.
  local ssh_fails=0 n
  for c in galera pxc; do
    [ -f "$STATE/$c.ssh" ] || continue
    selected_lab "$c" || continue
    ensure_ssh_key
    for n in $(data_nodes "$c"); do
      if save_ssh_profile "cluster-$n-ssh" "$n"; then
        log "profile cluster-$n-ssh saved (127.0.0.1:$(sshd_port "$n"), user mflab, key $(ssh_key))"
      else
        log "profile cluster-$n-ssh NOT saved"; save_fails=$((save_fails + 1))
      fi
      if docker ps --format '{{.Names}}' 2> /dev/null | grep -Fxq "$(cname "$n")-sshd"; then
        if ssh_smoke "$(sshd_port "$n")"; then
          log "smoke cluster-$n-ssh: pass (key-only login, grastate.dat read through the read-only mount)"
        else
          log "smoke cluster-$n-ssh: FAIL"; ssh_fails=$((ssh_fails + 1))
        fi
      else
        log "smoke cluster-$n-ssh: skipped (sidecar down)"
        [ -n "$PROFILES_ONLY" ] && ssh_fails=$((ssh_fails + 1))
      fi
    done
  done
  # SSH connections to the exec containers (--ssh-exec): saved only for a
  # cluster brought up with --ssh-exec. The containers exist on demand (exec-up,
  # node stopped), so a down one is not a failure.
  for c in galera pxc; do
    [ -f "$STATE/$c.sshexec" ] || continue
    selected_lab "$c" || continue
    ensure_ssh_key
    for n in $(data_nodes "$c"); do
      if save_ssh_profile "cluster-$n-exec" "$n" exec; then
        log "profile cluster-$n-exec saved (127.0.0.1:$(exec_port "$n"), user mysql, key $(ssh_key))"
      else
        log "profile cluster-$n-exec NOT saved"; save_fails=$((save_fails + 1))
      fi
      if docker ps --format '{{.Names}}' 2> /dev/null | grep -Fxq "$(exec_cname "$n")"; then
        if exec_smoke "$n"; then
          log "smoke cluster-$n-exec: pass (key-only login, datadir writable, server binary found)"
        else
          log "smoke cluster-$n-exec: FAIL"; ssh_fails=$((ssh_fails + 1))
        fi
      else
        log "smoke cluster-$n-exec: skipped (exec container not running; exec-up $n while the node is stopped)"
      fi
    done
  done
  # Smoke: a read-only command per profile, in parallel.
  mkdir -p "$STATE/smoke"
  rm -f "$STATE"/smoke/*
  selected_profile_rows | {
    while read -r p n port; do
      is_up "$n" || { echo "skipped (node down)" > "$STATE/smoke/$p.result"; continue; }
      ( health_smoke "$p" "$STATE/smoke/$p.json" > "$STATE/smoke/$p.out" 2>&1 \
          && echo pass > "$STATE/smoke/$p.result" || echo "fail ($(tail -1 "$STATE/smoke/$p.out"))" > "$STATE/smoke/$p.result" ) &
    done
    # ProxySQL Admin answers neither the server views nor the Query editor
    # (its SQLite dialect rejects @@ variables): read what the ProxySQL place
    # reads, through the workspace endpoint.
    if [ "$proxy" = 1 ]; then
      p=proxysql-admin
      ( px_smoke "$p" "$STATE/smoke/$p.json" > "$STATE/smoke/$p.out" 2>&1 \
          && echo pass > "$STATE/smoke/$p.result" || echo "fail ($(tail -1 "$STATE/smoke/$p.out"))" > "$STATE/smoke/$p.result" ) &
    fi
    wait
  }
  local fails=0 r
  for r in "$STATE"/smoke/*.result; do
    [ -e "$r" ] || continue
    log "smoke $(basename "$r" .result): $(cat "$r")"
    case "$(cat "$r")" in fail*) fails=$((fails + 1)) ;; esac
  done
  if [ -n "$PROFILES_ONLY" ]; then
    # A selected smoke that did not run to a pass (missing, skipped) fails:
    # the lane that selected these labs relies on every one of them. fail* is
    # already counted above.
    local outcome
    while read -r p n port; do
      outcome="missing (profiles wrote no result)"
      [ -f "$STATE/smoke/$p.result" ] && outcome="$(cat "$STATE/smoke/$p.result")"
      case "$outcome" in
        pass|fail*) ;;
        *) log "smoke $p did not complete: $outcome"; fails=$((fails + 1)) ;;
      esac
    done < <(selected_profile_rows)
    if selected_lab proxysql; then
      outcome="missing (profiles wrote no result)"
      [ -f "$STATE/smoke/proxysql-admin.result" ] && outcome="$(cat "$STATE/smoke/proxysql-admin.result")"
      case "$outcome" in
        pass|fail*) ;;
        *) log "smoke proxysql-admin did not complete: $outcome"; fails=$((fails + 1)) ;;
      esac
    fi
  fi
  [ "$save_fails" -eq 0 ] || log "$save_fails profile(s) not saved"
  [ "$fails" -eq 0 ] && [ "$save_fails" -eq 0 ] && [ "$ssh_fails" -eq 0 ]
}

cmd_env() {
  parse_home "$@"
  check_myflames_home
  load_creds
  local rows="" p n port v
  while read -r p n port; do
    v=""; is_up "$n" && v="$(rq "$n" "SELECT VERSION()" 2> /dev/null || true)"
    [ "$n" = ic-router ] && is_up "$n" && v="mysqlrouter"
    rows="$rows$n	$(cluster_of "$n")	$(cname "$n")	$port	$p	$v
"
  done <<EOF
$(profile_rows)
EOF
  local pxv=""
  is_up proxysql && pxv="$(px_version || true)"
  local c sshd_rows="" exec_rows="" n
  for c in galera pxc; do
    if [ -f "$STATE/$c.ssh" ]; then
      for n in $(data_nodes "$c"); do sshd_rows="$sshd_rows$n:$(sshd_port "$n") "; done
    fi
    if [ -f "$STATE/$c.sshexec" ]; then
      for n in $(data_nodes "$c"); do exec_rows="$exec_rows$n:$(exec_port "$n") "; done
    fi
  done
  ROWS="$rows" HOMEDIR="$MYFLAMES_HOME" CREDS="$CREDS_FILE" STATEDIR="$STATE" PX_VERSION="$pxv" \
  PX_UP="$(is_up proxysql && echo 1 || echo 0)" PX_IMAGE="$PROXYSQL_IMAGE" PX_ADMIN="$PROXYSQL_ADMIN_USER" \
  PX_MONITOR="$PROXYSQL_MONITOR_USER" \
  GALERA_OPTS="$(opt_line galera)" PXC_OPTS="$(opt_line pxc)" CODERSHIP_OPTS="$(opt_line codership)" SSHD_ROWS="$sshd_rows" EXEC_ROWS="$exec_rows" \
  IMAGES="galera=$(wsrep_image galera) pxc=$(wsrep_image pxc) codership=$(wsrep_image codership) ic=$IC_IMAGE" python3 - <<'PY'
import json, os, re
images = dict(kv.split("=", 1) for kv in os.environ["IMAGES"].split())
opts = {}
for cluster, key in (("galera", "GALERA_OPTS"), ("pxc", "PXC_OPTS"), ("codership", "CODERSHIP_OPTS")):
    opts[cluster] = dict(kv.split("=", 1) for kv in os.environ[key].split()) if os.environ.get(key) else {}
sshd = dict(kv.split(":", 1) for kv in os.environ.get("SSHD_ROWS", "").split())
sshexec = dict(kv.split(":", 1) for kv in os.environ.get("EXEC_ROWS", "").split())
names = {"galera": "mf_galera", "pxc": "mf_pxc", "codership": "mf_codership", "ic": "mfcluster"}
out = {"env": {"HOME": os.environ["HOMEDIR"], "MYFLAMES_SECRET_BACKEND": "vault"},
       "credentials_env": os.environ["CREDS"], "clusters": {}}
smoke = os.path.join(os.environ["STATEDIR"], "smoke", "proxysql-admin.result")
out["proxysql"] = {
    "image": os.environ["PX_IMAGE"], "container": "mf-proxysql", "networks": ["mf-galera-net", "mf-ic-net"],
    "host": "127.0.0.1", "ports": {"admin": 36032, "mysql": 36033}, "admin_user": os.environ["PX_ADMIN"],
    "monitor_user": os.environ["PX_MONITOR"], "frontend_user": "mf_admin", "default_hostgroup": 30,
    "profile": "proxysql-admin", "up": os.environ["PX_UP"] == "1", "version": os.environ["PX_VERSION"] or None,
    "hostgroups": {
        "galera": {"table": "mysql_galera_hostgroups", "writer": 10, "backup_writer": 11, "reader": 12, "offline": 19},
        "ic": {"table": "mysql_group_replication_hostgroups", "writer": 30, "backup_writer": 31, "reader": 32,
               "offline": 39}},
    "query_rules": [
        {"rule_id": 10, "match_pattern": r"^/\* galera \*/", "destination_hostgroup": 10},
        {"rule_id": 20, "match_digest": "^SELECT .* FOR UPDATE", "destination_hostgroup": 30},
        {"rule_id": 30, "match_digest": "^SELECT", "destination_hostgroup": 32}],
    "smoke": open(smoke).read().strip() if os.path.exists(smoke) else "not run",
}
for line in os.environ["ROWS"].splitlines():
    node, cluster, container, port, profile, version = (line.split("\t") + [""] * 6)[:6]
    c = out["clusters"].setdefault(cluster, {"image": images[cluster], "cluster_name": names[cluster],
                                             "network": "mf-%s-net" % cluster, "nodes": []})
    if cluster in opts:
        c.setdefault("version", images[cluster].rsplit(":", 1)[-1])
        c["options"] = {k: v == "1" for k, v in opts[cluster].items()}
        # The running servers are the truth: after a version swap the recorded
        # image tag can lag behind (B4). Keep the tag's major.minor shape.
        live = re.match(r"(\d+\.\d+)", version or "")
        if live and not c.get("version_live"):
            c["version"], c["version_live"] = live.group(1), True
    r = os.path.join(os.environ["STATEDIR"], "smoke", profile + ".result")
    entry = {"name": node, "container": container, "host": "127.0.0.1", "port": int(port), "profile": profile,
             "up": bool(version), "version": version or None,
             "smoke": open(r).read().strip() if os.path.exists(r) else "not run"}
    if node == "ic-router":
        entry["ports"] = {"rw": 34306, "ro": 34307}
    if node in sshd:
        entry["sshd"] = {"host": "127.0.0.1", "port": int(sshd[node]), "user": "mflab", "auth": "key",
                         "profile": profile + "-ssh", "data": "/data (read-only)"}
    if node in sshexec:
        entry["ssh_exec"] = {"host": "127.0.0.1", "port": int(sshexec[node]), "user": "mysql", "auth": "key",
                             "profile": profile + "-exec", "container": container + "-exec",
                             "data": "/var/lib/mysql (read-write)", "on_demand": "exec-up while the node is stopped"}
    c["nodes"].append(entry)
print(json.dumps(out, indent=2))
PY
}

# usage: the header up to the Clusters section.
usage() { sed -n '2,/^# Clusters (/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }

main() {
  local cmd="${1:-}"; [ "$#" -gt 0 ] && shift
  case "$cmd" in
    up) cmd_up "$@" ;;
    down) cmd_down "$@" ;;
    status) cmd_status ;;
    check) cmd_check "$@" ;;
    profiles) cmd_profiles "$@" ;;
    env) cmd_env "$@" ;;
    fail) [ "$#" -eq 1 ] || die "usage: fail NAME"; cmd_fail "$1" ;;
    crash) [ "$#" -eq 1 ] || die "usage: crash NAME"; cmd_crash "$1" ;;
    recover) [ "$#" -eq 1 ] || die "usage: recover NAME"; cmd_recover "$1" ;;
    exec-up) [ "$#" -eq 1 ] || die "usage: exec-up NAME"; cmd_exec_up "$1" ;;
    exec-down) [ "$#" -eq 1 ] || die "usage: exec-down NAME"; cmd_exec_down "$1" ;;
    fixtures) cmd_fixtures "$@" ;;
    --help|-h|help|usage) usage ;;
    *) usage; [ -z "$cmd" ] || exit 2 ;;
  esac
}
main "$@"
