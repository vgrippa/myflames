#!/usr/bin/env bash
# scripts/remote-cluster-lab.sh
#
# Reproducible systemd 3-node cluster labs for Remote management phases 2-3
# (MariaDB 10.11 Galera on Ubuntu 24.04 and MySQL 8.4 InnoDB Cluster on Oracle
# Linux 9, each running systemd as PID 1 with key-only sshd and scoped sudoers
# for ops, not nosudo).
#
# Usage:
#   scripts/remote-cluster-lab.sh up     [galera|ic|all]   build images, start and configure lab(s)
#   scripts/remote-cluster-lab.sh down   [galera|ic|all]   remove lab containers and network(s)
#   scripts/remote-cluster-lab.sh status [galera|ic|all]   print status of lab nodes
#   scripts/remote-cluster-lab.sh check  [galera|ic|all]   exit 0 only when selected lab(s) are ready
#
# Fixed topology (bound to 127.0.0.1 only):
#   Galera (network mf-remote-galera-net, unit mariadb.service):
#     mf-rgal-1   SSH 22291   DB 33291
#     mf-rgal-2   SSH 22292   DB 33292
#     mf-rgal-3   SSH 22293   DB 33293
#   InnoDB Cluster mfric (network mf-remote-ic-net, unit mysqld.service):
#     mf-ric-1    SSH 22294   DB 33294
#     mf-ric-2    SSH 22295   DB 33295
#     mf-ric-3    SSH 22296   DB 33296
#
# Keys and credentials stay in REMOTE_CLUSTER_LAB (default
# local/remote-cluster-lab, gitignored, mode 0600) and are never printed.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd -P)"
LAB="${REMOTE_CLUSTER_LAB:-$REPO/local/remote-cluster-lab}"
CREDS_FILE="${REMOTE_CLUSTER_CREDS_FILE:-$LAB/credentials.env}"
KEY_FILE="$LAB/id_ed25519"
LOGS="$LAB/logs"

REMOTE_DOCKERFILE_DIR="$REPO/scripts/lab/remote"
GALERA_DOCKERFILE_DIR="$REPO/scripts/lab/remote-galera"
IC_DOCKERFILE_DIR="$REPO/scripts/lab/remote-ic"

IMAGE_REMOTE_MARIADB="mf-remote-lab:mariadb1011"
IMAGE_GALERA="mf-remote-galera:mariadb1011"
IMAGE_IC="mf-remote-ic:mysql84"

NET_GALERA="mf-remote-galera-net"
NET_IC="mf-remote-ic-net"

GALERA_NODES="mf-rgal-1 mf-rgal-2 mf-rgal-3"
IC_NODES="mf-ric-1 mf-ric-2 mf-ric-3"

log() { echo "[remote-cluster-lab] $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

is_up() { docker ps --format '{{.Names}}' 2>/dev/null | grep -Fxq "$1"; }
exists() { docker ps -a --format '{{.Names}}' 2>/dev/null | grep -Fxq "$1"; }

node_idx() { echo "${1##*-}"; }
node_ssh_port() {
  case "$1" in
    mf-rgal-1) echo 22291 ;; mf-rgal-2) echo 22292 ;; mf-rgal-3) echo 22293 ;;
    mf-ric-1)  echo 22294 ;; mf-ric-2)  echo 22295 ;; mf-ric-3)  echo 22296 ;;
    *) die "unknown node: $1" ;;
  esac
}
node_db_port() {
  case "$1" in
    mf-rgal-1) echo 33291 ;; mf-rgal-2) echo 33292 ;; mf-rgal-3) echo 33293 ;;
    mf-ric-1)  echo 33294 ;; mf-ric-2)  echo 33295 ;; mf-ric-3)  echo 33296 ;;
    *) die "unknown node: $1" ;;
  esac
}

ensure_lab_dir() {
  mkdir -p "$LAB" "$LOGS"
  chmod 700 "$LAB" "$LOGS"
}

ensure_ssh_key() {
  ensure_lab_dir
  if [ ! -f "$KEY_FILE" ]; then
    ssh-keygen -q -t ed25519 -N '' -C "myflames remote-cluster-lab" -f "$KEY_FILE" || die "ssh-keygen failed"
  fi
  if [ ! -f "$KEY_FILE.pub" ]; then
    ssh-keygen -y -f "$KEY_FILE" > "$KEY_FILE.pub" || die "cannot derive $KEY_FILE.pub"
  fi
  chmod 600 "$KEY_FILE" "$KEY_FILE.pub"
}

load_creds() {
  [ -r "$CREDS_FILE" ] || return 1
  # shellcheck disable=SC1090
  . "$CREDS_FILE"
  case "${MF_REMOTE_USER:-}" in
    ''|*[!A-Za-z0-9_]*) return 1 ;;
  esac
  case "${MF_REMOTE_PASSWORD:-}" in
    ''|*[!A-Za-z0-9_.-]*) return 1 ;;
  esac
  case "${MF_ROOT_PASSWORD:-}" in
    ''|*[!A-Za-z0-9_.-]*) return 1 ;;
  esac
}

ensure_creds() {
  ensure_lab_dir
  if [ ! -f "$CREDS_FILE" ]; then
    local pw rpw
    pw="$(openssl rand -hex 16)"
    rpw="$(openssl rand -hex 16)"
    ( umask 077
      printf 'MF_REMOTE_USER=mf_remote\nMF_REMOTE_PASSWORD=%s\nMF_ROOT_PASSWORD=%s\n' \
        "$pw" "$rpw" > "$CREDS_FILE" )
  fi
  chmod 600 "$CREDS_FILE"
  load_creds || die "credentials missing or invalid in $CREDS_FILE"
}

docker_build_img() {
  local tag="$1" dir="$2" log_name="$3"; shift 3
  log "building $tag"
  if ! docker build -q "$@" -t "$tag" "$dir" > /dev/null 2> "$LOGS/$log_name.log"; then
    if ! DOCKER_BUILDKIT=0 docker build -q "$@" -t "$tag" "$dir" > /dev/null 2>> "$LOGS/$log_name.log"; then
      log "$tag build failed: $(tail -10 "$LOGS/$log_name.log" 2>/dev/null || true)"
      return 1
    fi
  fi
}

ensure_galera_image() {
  if ! docker image inspect "$IMAGE_REMOTE_MARIADB" > /dev/null 2>&1; then
    docker_build_img "$IMAGE_REMOTE_MARIADB" "$REMOTE_DOCKERFILE_DIR" build-remote-mariadb1011 --build-arg DB=mariadb-server
  fi
  docker_build_img "$IMAGE_GALERA" "$GALERA_DOCKERFILE_DIR" build-remote-galera --build-arg "BASE_IMAGE=$IMAGE_REMOTE_MARIADB"
}

ensure_ic_image() {
  docker_build_img "$IMAGE_IC" "$IC_DOCKERFILE_DIR" build-remote-ic
}

ensure_network() {
  local net="$1"
  docker network inspect "$net" > /dev/null 2>&1 || docker network create --ipv6=false "$net" > /dev/null
}

start_container() {
  local cn="$1" img="$2" net="$3" label="$4" ssh_port db_port cur_img want_img
  ssh_port="$(node_ssh_port "$cn")"
  db_port="$(node_db_port "$cn")"
  if exists "$cn"; then
    cur_img="$(docker inspect -f '{{.Image}}' "$cn" 2>/dev/null || true)"
    want_img="$(docker image inspect -f '{{.Id}}' "$img" 2>/dev/null || true)"
    if [ -n "$want_img" ] && [ "$cur_img" != "$want_img" ]; then
      log "removing $cn (image changed; creating new container from $img)"
      docker rm -fv "$cn" > /dev/null
    elif is_up "$cn"; then
      log "$cn already running"
      return 0
    else
      log "starting existing $cn"
      docker start "$cn" > /dev/null
      return 0
    fi
  fi
  log "starting $cn ($img, net $net, 127.0.0.1:$ssh_port->22, 127.0.0.1:$db_port->3306)"
  docker run -d --name "$cn" --hostname "$cn" --network "$net" \
    --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
    -p "127.0.0.1:$ssh_port:22" -p "127.0.0.1:$db_port:3306" \
    --label "myflames-remote-cluster-lab=$label" "$img" > /dev/null
}

wait_systemd() {
  local cn="$1" limit="${2:-120}" i st
  for i in $(seq 1 "$limit"); do
    if ! is_up "$cn"; then
      log "$cn exited during boot:"
      docker logs --tail 30 "$cn" >&2 2>&1 || true
      return 1
    fi
    st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
    case "$st" in
      running|degraded)
        log "$cn systemd ready ($st, ${i}s)"
        return 0
        ;;
    esac
    sleep 1
  done
  log "$cn systemd did not reach running/degraded within ${limit}s (last: ${st:-unknown})"
  docker exec "$cn" systemctl --failed --no-pager < /dev/null >&2 2>&1 || true
  return 1
}

wait_sshd() {
  local cn="$1" ssh_svc="$2" ssh_port="$3" limit="${4:-60}" i
  for i in $(seq 1 "$limit"); do
    if ! is_up "$cn"; then
      log "$cn exited while waiting for $ssh_svc"
      return 1
    fi
    if docker exec "$cn" systemctl is-active --quiet "$ssh_svc" < /dev/null 2>/dev/null && \
       ssh-keyscan -t ed25519 -p "$ssh_port" -T 2 127.0.0.1 < /dev/null > /dev/null 2>&1; then
      log "$cn $ssh_svc listening on 127.0.0.1:$ssh_port (${i}s)"
      return 0
    fi
    sleep 1
  done
  log "$cn $ssh_svc did not answer on 127.0.0.1:$ssh_port within ${limit}s"
  docker exec "$cn" systemctl status --no-pager "$ssh_svc" < /dev/null >&2 2>&1 || true
  return 1
}

install_ssh_keys() {
  local cn="$1" u
  for u in ops nosudo; do
    docker exec -i "$cn" sh -c '
      set -e
      u="$1"
      mkdir -p "/home/$u/.ssh"
      cat > "/home/$u/.ssh/authorized_keys"
      chown -R "$u:$u" "/home/$u/.ssh"
      chmod 700 "/home/$u/.ssh"
      chmod 600 "/home/$u/.ssh/authorized_keys"
    ' sh "$u" < "$KEY_FILE.pub"
  done
}

install_sudoers() {
  local cn="$1" unit="$2" extra="${3:-}" line
  line="ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart $unit, /usr/bin/systemctl start $unit, /usr/bin/systemctl stop $unit, /usr/bin/systemctl start --no-block $unit"
  if [ -n "$extra" ]; then
    line="$line, $extra"
  fi
  printf '%s\n' "$line" | docker exec -i "$cn" sh -c '
    set -e
    umask 022
    cat > /etc/sudoers.d/ops
    chown root:root /etc/sudoers.d/ops
    chmod 0440 /etc/sudoers.d/ops
    visudo -cf /etc/sudoers.d/ops > /dev/null
    visudo -c > /dev/null
  '
  local verb
  for verb in restart start stop "start --no-block"; do
    docker exec "$cn" su -s /bin/sh -c "sudo -n -l -l -- systemctl $verb $unit" ops < /dev/null > /dev/null \
      || die "$cn: ops sudo check failed for systemctl $verb $unit"
  done
  if [ -n "$extra" ]; then
    docker exec "$cn" su -s /bin/sh -c "sudo -n -l -l -- $extra" ops < /dev/null > /dev/null \
      || die "$cn: ops sudo check failed for $extra"
  fi
  if docker exec "$cn" su -s /bin/sh -c "sudo -n -l -l -- systemctl restart $unit" nosudo < /dev/null > /dev/null 2>&1; then
    die "$cn: nosudo unexpectedly has sudo access"
  fi
}

wait_ssh_key_login() {
  local ssh_port="$1" limit="${2:-20}" i u
  for u in ops nosudo; do
    for i in $(seq 1 "$limit"); do
      if ssh -o BatchMode=yes -o IdentitiesOnly=yes -o StrictHostKeyChecking=no \
          -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5 \
          -i "$KEY_FILE" -p "$ssh_port" "$u@127.0.0.1" true < /dev/null > /dev/null 2>&1; then
        break
      fi
      [ "$i" -lt "$limit" ] || die "SSH key login failed for $u@127.0.0.1:$ssh_port within ${limit}s"
      sleep 1
    done
  done
}

container_db_tcp_probe() {
  local cn="$1" client="$2"
  MYSQL_PWD="$MF_REMOTE_PASSWORD" docker exec -e MYSQL_PWD "$cn" "$client" \
    -h127.0.0.1 -P3306 --protocol=TCP --connect-timeout=5 \
    -u"$MF_REMOTE_USER" -e "SELECT 1" < /dev/null > /dev/null 2>&1
}

verify_tcp_db_user() {
  local cn="$1" client="$2" limit="${3:-30}" deadline
  deadline=$((SECONDS + limit))
  while true; do
    if container_db_tcp_probe "$cn" "$client"; then
      return 0
    fi
    [ "$SECONDS" -lt "$deadline" ] || break
    sleep 1
  done
  die "$cn: $MF_REMOTE_USER TCP login on 127.0.0.1:3306 failed within ${limit}s"
}

host_db_tcp_probe() {
  local client="$1" db_port="$2" host_client=""
  if command -v "$client" > /dev/null 2>&1; then
    host_client="$client"
  elif command -v mysql > /dev/null 2>&1; then
    host_client="mysql"
  elif command -v mariadb > /dev/null 2>&1; then
    host_client="mariadb"
  fi
  if [ -n "$host_client" ]; then
    MYSQL_PWD="$MF_REMOTE_PASSWORD" "$host_client" --no-defaults \
      -h127.0.0.1 -P"$db_port" --protocol=TCP --connect-timeout=5 \
      -u"$MF_REMOTE_USER" -e "SELECT 1" < /dev/null > /dev/null 2>&1
    return $?
  fi
  command -v python3 > /dev/null 2>&1 || return 1
  python3 - "$db_port" <<'PY' > /dev/null 2>&1
import socket
import sys
import time

port = int(sys.argv[1])
deadline = time.monotonic() + 5.0


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("handshake read timed out")
        sock.settimeout(rem)
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("connection closed before handshake")
        buf.extend(chunk)
    return bytes(buf)


with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
    hdr = recv_exact(sock, 4)
    plen = int.from_bytes(hdr[:3], "little")
    if hdr[3] != 0 or plen < 1 or plen > 65536:
        sys.exit(1)
    pkt = recv_exact(sock, plen)
    if pkt[0] != 10:
        sys.exit(1)
PY
}

verify_host_db_tcp() {
  local cn="$1" client="$2" db_port="$3" limit="${4:-30}" deadline
  deadline=$((SECONDS + limit))
  while true; do
    if host_db_tcp_probe "$client" "$db_port"; then
      return 0
    fi
    [ "$SECONDS" -lt "$deadline" ] || break
    sleep 1
  done
  die "$cn: host TCP check for $MF_REMOTE_USER on 127.0.0.1:$db_port failed within ${limit}s"
}

# --- MariaDB 10.11 Galera 3-node systemd lab -------------------------------

galera_q() {
  local cn="$1"; shift
  docker exec "$cn" mariadb --batch --skip-column-names -e "$*" < /dev/null 2>/dev/null
}

galera_wsrep_state() {
  local cn="$1"
  galera_q "$cn" "SELECT CONCAT_WS(' ',
    (SELECT VARIABLE_VALUE FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME='WSREP_CLUSTER_SIZE'),
    (SELECT VARIABLE_VALUE FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME='WSREP_CLUSTER_STATUS'),
    (SELECT VARIABLE_VALUE FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME='WSREP_LOCAL_STATE_COMMENT'))" || true
}

wait_galera_synced() {
  local cn="$1" want_size="$2" limit="${3:-180}" i st
  for i in $(seq 1 "$limit"); do
    if ! is_up "$cn"; then
      log "$cn exited while waiting for Galera sync"
      return 1
    fi
    st="$(galera_wsrep_state "$cn")"
    case "$st" in
      "$want_size Primary Synced")
        log "$cn Galera ready ($st, ${i}s)"
        return 0
        ;;
    esac
    sleep 1
  done
  log "$cn did not reach '$want_size Primary Synced' within ${limit}s (last: ${st:-none})"
  docker exec "$cn" systemctl status --no-pager mariadb.service < /dev/null >&2 2>&1 || true
  return 1
}

configure_galera_node_cnf() {
  local cn="$1"
  printf '[mysqld]\nwsrep_cluster_address = gcomm://mf-rgal-1,mf-rgal-2,mf-rgal-3\nwsrep_node_name = %s\nwsrep_node_address = %s\n' \
    "$cn" "$cn" | docker exec -i "$cn" sh -c '
      set -e
      cat > /etc/mysql/mariadb.conf.d/zz-galera-node.cnf
      chmod 0644 /etc/mysql/mariadb.conf.d/zz-galera-node.cnf
      systemctl enable mariadb > /dev/null 2>&1 || true
    '
}

create_galera_db_user() {
  local cn="$1"
  docker exec -i "$cn" mariadb > /dev/null 2>&1 <<SQL || die "$cn: failed to create database user $MF_REMOTE_USER"
CREATE USER IF NOT EXISTS '${MF_REMOTE_USER}'@'%' IDENTIFIED BY '${MF_REMOTE_PASSWORD}';
ALTER USER '${MF_REMOTE_USER}'@'%' IDENTIFIED BY '${MF_REMOTE_PASSWORD}';
GRANT SELECT ON performance_schema.* TO '${MF_REMOTE_USER}'@'%';
GRANT PROCESS, REPLICATION CLIENT ON *.* TO '${MF_REMOTE_USER}'@'%';
FLUSH PRIVILEGES;
SQL
}

galera_up() {
  ensure_galera_image
  ensure_network "$NET_GALERA"
  local cn
  for cn in $GALERA_NODES; do
    start_container "$cn" "$IMAGE_GALERA" "$NET_GALERA" galera
  done
  for cn in $GALERA_NODES; do
    wait_systemd "$cn" 120
    wait_sshd "$cn" ssh "$(node_ssh_port "$cn")" 60
    install_ssh_keys "$cn"
    install_sudoers "$cn" mariadb.service /usr/bin/galera_new_cluster
    configure_galera_node_cnf "$cn"
  done

  if ! check_galera > /dev/null 2>&1; then
    local any_primary=""
    for cn in $GALERA_NODES; do
      case "$(galera_wsrep_state "$cn")" in
        *" Primary Synced") any_primary="$cn"; break ;;
      esac
    done
    if [ -z "$any_primary" ]; then
      log "galera: bootstrapping mf-rgal-1 via galera_new_cluster"
      docker exec mf-rgal-1 /usr/bin/galera_new_cluster < /dev/null > /dev/null 2>&1 \
        || { docker exec mf-rgal-1 journalctl -u mariadb.service -n 40 --no-pager < /dev/null >&2 2>&1 || true
             die "mf-rgal-1: galera_new_cluster failed"; }
      wait_galera_synced mf-rgal-1 1 120 || die "mf-rgal-1 did not bootstrap"
      any_primary="mf-rgal-1"
    fi
    create_galera_db_user "$any_primary"
    verify_tcp_db_user "$any_primary" mariadb 30

    local expected=1
    for cn in $GALERA_NODES; do
      if docker exec "$cn" systemctl is-active --quiet mariadb.service < /dev/null 2>/dev/null; then
        case "$(galera_wsrep_state "$cn")" in
          *" Primary Synced") continue ;;
        esac
      fi
      expected=$((expected + 1))
      log "galera: joining $cn via systemctl start mariadb.service"
      docker exec "$cn" systemctl start mariadb.service < /dev/null > /dev/null 2>&1 \
        || { docker exec "$cn" journalctl -u mariadb.service -n 40 --no-pager < /dev/null >&2 2>&1 || true
             die "$cn: systemctl start mariadb.service failed"; }
      wait_galera_synced "$cn" "$expected" 180 || die "$cn did not join Galera"
    done
    for cn in $GALERA_NODES; do
      wait_galera_synced "$cn" 3 120 || die "$cn did not reach size 3 Primary Synced"
    done
  fi

  for cn in $GALERA_NODES; do
    verify_tcp_db_user "$cn" mariadb 30
    verify_host_db_tcp "$cn" mariadb "$(node_db_port "$cn")" 30
    wait_ssh_key_login "$(node_ssh_port "$cn")" 20
  done
  check_galera || die "galera final readiness check failed"
  log "galera ready (mf-rgal-1..3 SSH 22291-22293 DB 33291-33293)"
}

galera_down() {
  local cn
  for cn in $GALERA_NODES; do
    if exists "$cn"; then
      docker rm -fv "$cn" > /dev/null && log "removed $cn"
    fi
  done
  if docker network inspect "$NET_GALERA" > /dev/null 2>&1; then
    docker network rm "$NET_GALERA" > /dev/null 2>&1 && log "removed network $NET_GALERA" || true
  fi
}

check_galera() {
  local cn st
  for cn in $GALERA_NODES; do
    is_up "$cn" || return 1
    st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
    case "$st" in running|degraded) ;; *) return 1 ;; esac
    docker exec "$cn" systemctl is-active --quiet mariadb.service < /dev/null 2>/dev/null || return 1
    docker exec "$cn" systemctl is-active --quiet ssh < /dev/null 2>/dev/null || return 1
    [ "$(galera_wsrep_state "$cn")" = "3 Primary Synced" ] || return 1
    container_db_tcp_probe "$cn" mariadb || return 1
    ssh-keyscan -t ed25519 -p "$(node_ssh_port "$cn")" -T 2 127.0.0.1 < /dev/null > /dev/null 2>&1 || return 1
    host_db_tcp_probe mariadb "$(node_db_port "$cn")" || return 1
  done
}

# --- MySQL 8.4 InnoDB Cluster 3-node systemd lab ---------------------------

IC_PY_PRELUDE='import json


def getenv(name):
    return __import__("os").environ.get(name)


def U(h):
    return {"scheme": "mysql", "user": "root", "host": h, "port": 3306, "password": getenv("MF_PW")}

'

ic_ish() {
  local cn="$1"
  { printf '%s\n' "$IC_PY_PRELUDE"; cat; } | ( export MF_PW="$MF_ROOT_PASSWORD"
    docker exec -i -e MF_PW -e MF_PRIMARY -e LC_ALL=C "$cn" \
      mysqlsh --no-defaults --py --no-wizard --quiet-start=2 )
}

ic_root_q() {
  local cn="$1"; shift
  MYSQL_PWD="$MF_ROOT_PASSWORD" docker exec -e MYSQL_PWD "$cn" mysql \
    -uroot --batch --skip-column-names -e "$*" < /dev/null 2>/dev/null
}

configure_ic_node_cnf() {
  local cn="$1" i
  i="$(node_idx "$cn")"
  printf '[mysqld]\nserver_id = %d\nreport_host = %s\n' "$((4400 + i))" "$cn" \
    | docker exec -i "$cn" sh -c '
      set -e
      cat > /etc/mysql/conf.d/zz-ic-node.cnf
      chmod 0644 /etc/mysql/conf.d/zz-ic-node.cnf
      systemctl enable mysqld > /dev/null 2>&1 || true
    '
}

wait_ic_mysqld() {
  local cn="$1" limit="${2:-120}" i
  for i in $(seq 1 "$limit"); do
    if ! is_up "$cn"; then
      log "$cn exited while waiting for mysqld.service"
      return 1
    fi
    if docker exec "$cn" systemctl is-active --quiet mysqld.service < /dev/null 2>/dev/null; then
      if docker exec "$cn" mysql -uroot -e "SELECT 1" < /dev/null > /dev/null 2>&1 || \
         MYSQL_PWD="$MF_ROOT_PASSWORD" docker exec -e MYSQL_PWD "$cn" mysql -uroot -e "SELECT 1" < /dev/null > /dev/null 2>&1; then
        log "$cn mysqld.service ready (${i}s)"
        return 0
      fi
    fi
    sleep 1
  done
  log "$cn mysqld.service did not accept connections within ${limit}s"
  docker exec "$cn" systemctl status --no-pager mysqld.service < /dev/null >&2 2>&1 || true
  return 1
}

init_ic_root_user() {
  local cn="$1"
  # Set root@localhost and root@% with sql_log_bin=0 so members 2 and 3 carry
  # no errant GTIDs before dba.configure_instance and add_instance.
  if docker exec "$cn" mysql -uroot -e "SELECT 1" < /dev/null > /dev/null 2>&1; then
    docker exec -i "$cn" mysql -uroot > /dev/null 2>&1 <<SQL || die "$cn: failed to initialize root accounts"
SET SESSION sql_log_bin = 0;
ALTER USER 'root'@'localhost' IDENTIFIED BY '${MF_ROOT_PASSWORD}';
CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '${MF_ROOT_PASSWORD}';
ALTER USER 'root'@'%' IDENTIFIED BY '${MF_ROOT_PASSWORD}';
GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION;
FLUSH PRIVILEGES;
SQL
  else
    MYSQL_PWD="$MF_ROOT_PASSWORD" docker exec -i -e MYSQL_PWD "$cn" mysql -uroot > /dev/null 2>&1 <<SQL || die "$cn: failed to refresh root@% account"
SET SESSION sql_log_bin = 0;
CREATE USER IF NOT EXISTS 'root'@'%' IDENTIFIED BY '${MF_ROOT_PASSWORD}';
ALTER USER 'root'@'%' IDENTIFIED BY '${MF_ROOT_PASSWORD}';
GRANT ALL PRIVILEGES ON *.* TO 'root'@'%' WITH GRANT OPTION;
FLUSH PRIVILEGES;
SQL
  fi
}

create_ic_remote_user() {
  local cn="$1"
  MYSQL_PWD="$MF_ROOT_PASSWORD" docker exec -i -e MYSQL_PWD "$cn" mysql -uroot > /dev/null 2>&1 <<SQL || die "$cn: failed to create $MF_REMOTE_USER"
CREATE USER IF NOT EXISTS '${MF_REMOTE_USER}'@'%' IDENTIFIED BY '${MF_REMOTE_PASSWORD}';
ALTER USER '${MF_REMOTE_USER}'@'%' IDENTIFIED BY '${MF_REMOTE_PASSWORD}';
GRANT SELECT ON performance_schema.* TO '${MF_REMOTE_USER}'@'%';
GRANT PROCESS, REPLICATION CLIENT ON *.* TO '${MF_REMOTE_USER}'@'%';
FLUSH PRIVILEGES;
SQL
}

ic_primary() {
  local cn p
  for cn in $IC_NODES; do
    is_up "$cn" || continue
    p="$(ic_root_q "$cn" "SELECT MEMBER_HOST FROM performance_schema.replication_group_members WHERE MEMBER_ROLE='PRIMARY' AND MEMBER_STATE='ONLINE'" || true)"
    [ -n "$p" ] && { echo "$p"; return 0; }
  done
  return 1
}

wait_ic_online() {
  local limit="${1:-180}" i p online
  for i in $(seq 1 "$limit"); do
    p="$(ic_primary 2>/dev/null || true)"
    if [ -n "$p" ]; then
      online="$(ic_root_q "$p" "SELECT COUNT(*) FROM performance_schema.replication_group_members WHERE MEMBER_STATE='ONLINE'" || echo 0)"
      if [ "$online" = 3 ]; then
        log "ic: 3 members ONLINE, primary $p (${i}s)"
        return 0
      fi
    fi
    sleep 1
  done
  log "ic: members did not reach 3 ONLINE within ${limit}s"
  return 1
}

ic_up() {
  ensure_ic_image
  ensure_network "$NET_IC"
  local cn
  for cn in $IC_NODES; do
    start_container "$cn" "$IMAGE_IC" "$NET_IC" ic
  done
  for cn in $IC_NODES; do
    wait_systemd "$cn" 120
    wait_sshd "$cn" sshd "$(node_ssh_port "$cn")" 60
    install_ssh_keys "$cn"
    install_sudoers "$cn" mysqld.service
    configure_ic_node_cnf "$cn"
    if ! docker exec "$cn" systemctl is-active --quiet mysqld.service < /dev/null 2>/dev/null; then
      docker exec "$cn" systemctl start mysqld.service < /dev/null > /dev/null 2>&1 \
        || { docker exec "$cn" journalctl -u mysqld.service -n 40 --no-pager < /dev/null >&2 2>&1 || true
             die "$cn: systemctl start mysqld.service failed"; }
    fi
    wait_ic_mysqld "$cn" 120 || die "$cn mysqld.service not ready"
    init_ic_root_user "$cn"
  done

  if ! check_ic > /dev/null 2>&1; then
    local p
    if ! ic_primary > /dev/null 2>&1; then
      if [ "$(ic_root_q mf-ric-1 "SELECT COUNT(*) FROM information_schema.schemata WHERE schema_name='mysql_innodb_cluster_metadata'" || echo 0)" = 1 ]; then
        log "ic: rebooting cluster mfric from complete outage"
        ic_ish mf-ric-1 <<'PY' > "$LOGS/ic-shell.log" 2>&1 || { log "ic reboot failed: $(tail -15 "$LOGS/ic-shell.log")"; die "ic reboot failed"; }
shell.connect(U("mf-ric-1"))
dba.reboot_cluster_from_complete_outage("mfric")
PY
      else
        log "ic: configuring instances and creating cluster mfric"
        ic_ish mf-ric-1 <<'PY' > "$LOGS/ic-shell.log" 2>&1 || { log "ic create failed: $(tail -15 "$LOGS/ic-shell.log")"; die "ic create_cluster failed"; }
for h in ["mf-ric-1", "mf-ric-2", "mf-ric-3"]:
    dba.configure_instance(U(h), {"restart": False})

shell.connect(U("mf-ric-1"))
dba.create_cluster("mfric")
PY
      fi
    fi

    p="$(ic_primary)" || die "ic: no primary after create/reboot"
    create_ic_remote_user "$p"

    log "ic: adding or rejoining members to mfric (primary $p)"
    ( export MF_PRIMARY="$p"
      ic_ish "$p" <<'PY' ) >> "$LOGS/ic-shell.log" 2>&1 || { log "ic add_instance failed: $(tail -20 "$LOGS/ic-shell.log")"; die "ic add_instance failed"; }
shell.connect(U(getenv("MF_PRIMARY")))
c = dba.get_cluster()
topo = c.status()["defaultReplicaSet"]["topology"]
for h in ["mf-ric-1", "mf-ric-2", "mf-ric-3"]:
    m = topo.get(h + ":3306")
    if m is None:
        print("adding " + h)
        c.add_instance(U(h), {"recoveryMethod": "incremental"})
    elif m.get("status") != "ONLINE":
        print("rejoining " + h + " (" + m["status"] + ")")
        c.rejoin_instance(U(h))

PY
    wait_ic_online 180 || die "ic: members not ONLINE"
    for cn in $IC_NODES; do
      ic_root_q "$cn" "SET PERSIST group_replication_start_on_boot = ON" > /dev/null 2>&1 || true
    done
  fi

  for cn in $IC_NODES; do
    verify_tcp_db_user "$cn" mysql 30
    verify_host_db_tcp "$cn" mysql "$(node_db_port "$cn")" 30
    wait_ssh_key_login "$(node_ssh_port "$cn")" 20
  done
  check_ic || die "ic final readiness check failed"
  log "ic ready (mf-ric-1..3 SSH 22294-22296 DB 33294-33296)"
}

ic_down() {
  local cn
  for cn in $IC_NODES; do
    if exists "$cn"; then
      docker rm -fv "$cn" > /dev/null && log "removed $cn"
    fi
  done
  if docker network inspect "$NET_IC" > /dev/null 2>&1; then
    docker network rm "$NET_IC" > /dev/null 2>&1 && log "removed network $NET_IC" || true
  fi
}

check_ic() {
  local cn st online boot
  for cn in $IC_NODES; do
    is_up "$cn" || return 1
    st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
    case "$st" in running|degraded) ;; *) return 1 ;; esac
    docker exec "$cn" systemctl is-active --quiet mysqld.service < /dev/null 2>/dev/null || return 1
    docker exec "$cn" systemctl is-active --quiet sshd < /dev/null 2>/dev/null || return 1
    online="$(ic_root_q "$cn" "SELECT COUNT(*) FROM performance_schema.replication_group_members WHERE MEMBER_STATE='ONLINE'" || echo 0)"
    [ "$online" = 3 ] || return 1
    boot="$(ic_root_q "$cn" "SELECT @@global.group_replication_start_on_boot" || echo 0)"
    [ "$boot" = 1 ] || return 1
    container_db_tcp_probe "$cn" mysql || return 1
    ssh-keyscan -t ed25519 -p "$(node_ssh_port "$cn")" -T 2 127.0.0.1 < /dev/null > /dev/null 2>&1 || return 1
    host_db_tcp_probe mysql "$(node_db_port "$cn")" || return 1
  done
}

# --- CLI -------------------------------------------------------------------

selected_labs() {
  if [ "$#" -eq 0 ] || [ "$1" = all ]; then
    echo "galera ic"
    return 0
  fi
  local out="" arg
  for arg in "$@"; do
    case "$arg" in
      galera|ic) out="$out $arg" ;;
      all) echo "galera ic"; return 0 ;;
      *) die "unknown lab '$arg' (expected galera, ic, or all)" ;;
    esac
  done
  echo "${out# }"
}

cmd_up() {
  command -v docker > /dev/null || die "docker is required"
  command -v ssh-keygen > /dev/null || die "ssh-keygen is required"
  command -v ssh-keyscan > /dev/null || die "ssh-keyscan is required"
  command -v openssl > /dev/null || die "openssl is required"
  ensure_ssh_key
  ensure_creds
  local lab
  for lab in $(selected_labs "$@"); do
    case "$lab" in
      galera) galera_up ;;
      ic)     ic_up ;;
    esac
  done
}

cmd_down() {
  command -v docker > /dev/null || die "docker is required"
  local lab
  for lab in $(selected_labs "$@"); do
    case "$lab" in
      galera) galera_down ;;
      ic)     ic_down ;;
    esac
  done
}

status_row_galera() {
  local cn="$1" ssh_port db_port sys_st cstate ver
  ssh_port="$(node_ssh_port "$cn")"
  db_port="$(node_db_port "$cn")"
  if ! is_up "$cn"; then
    printf '%-8s %-10s %-8s %-8s %-8s %-16s %-10s %-18s %s\n' \
      galera "$cn" down "$ssh_port" "$db_port" mariadb.service - - -
    return 0
  fi
  sys_st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
  cstate="$(galera_wsrep_state "$cn" | tr ' ' '/')"
  ver="$(galera_q "$cn" "SELECT VERSION()" || true)"
  printf '%-8s %-10s %-8s %-8s %-8s %-16s %-10s %-18s %s\n' \
    galera "$cn" running "$ssh_port" "$db_port" mariadb.service "${sys_st:-?}" "${cstate:-?}" "${ver:-?}"
}

status_row_ic() {
  local cn="$1" ssh_port db_port sys_st cstate ver
  ssh_port="$(node_ssh_port "$cn")"
  db_port="$(node_db_port "$cn")"
  if ! is_up "$cn"; then
    printf '%-8s %-10s %-8s %-8s %-8s %-16s %-10s %-18s %s\n' \
      ic "$cn" down "$ssh_port" "$db_port" mysqld.service - - -
    return 0
  fi
  sys_st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
  if load_creds 2>/dev/null; then
    cstate="$(ic_root_q "$cn" "SELECT CONCAT(MEMBER_STATE,'/',MEMBER_ROLE) FROM performance_schema.replication_group_members WHERE MEMBER_HOST='$cn'" || true)"
    ver="$(ic_root_q "$cn" "SELECT VERSION()" || true)"
  else
    cstate="-"
    ver="-"
  fi
  printf '%-8s %-10s %-8s %-8s %-8s %-16s %-10s %-18s %s\n' \
    ic "$cn" running "$ssh_port" "$db_port" mysqld.service "${sys_st:-?}" "${cstate:-?}" "${ver:-?}"
}

cmd_status() {
  command -v docker > /dev/null || die "docker is required"
  printf '%-8s %-10s %-8s %-8s %-8s %-16s %-10s %-18s %s\n' \
    LAB CONTAINER STATE SSH_PORT DB_PORT UNIT SYSTEMD CLUSTER_STATE VERSION
  local lab cn
  for lab in $(selected_labs "$@"); do
    case "$lab" in
      galera) for cn in $GALERA_NODES; do status_row_galera "$cn"; done ;;
      ic)     for cn in $IC_NODES; do status_row_ic "$cn"; done ;;
    esac
  done
}

cmd_check() {
  command -v docker > /dev/null || return 1
  [ -r "$KEY_FILE" ] && [ -r "$KEY_FILE.pub" ] || return 1
  load_creds || return 1
  local lab
  for lab in $(selected_labs "$@"); do
    case "$lab" in
      galera) check_galera || return 1 ;;
      ic)     check_ic || return 1 ;;
    esac
  done
}

usage() { awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"; }

main() {
  local cmd="${1:-}"
  case "$cmd" in
    up)     shift; cmd_up "$@" ;;
    down)   shift; cmd_down "$@" ;;
    status) shift; cmd_status "$@" ;;
    check)  shift; cmd_check "$@" ;;
    -h|--help|help) usage ;;
    *) usage >&2; exit 2 ;;
  esac
}
main "$@"
