#!/usr/bin/env bash
# scripts/remote-lab.sh
#
# Reproducible Ubuntu 24.04 systemd lab for Remote management phase 1 live
# tests (test/live/live_remote_service.py). Builds local images for MySQL 8.0
# and MariaDB 10.11 with systemd as PID 1, key-only sshd, sudoers for ops (not
# nosudo), and a database user able to read performance_schema. MariaDB keeps
# its default performance_schema=OFF so it exercises the warning proof.
#
# Usage:
#   scripts/remote-lab.sh up       build images, start both hosts, configure keys/sudoers/DB user
#   scripts/remote-lab.sh down     remove only the two lab containers
#   scripts/remote-lab.sh status   print status of both lab hosts
#   scripts/remote-lab.sh check    exit 0 only when both hosts and credentials/keys are ready
#
# Hosts (bound to 127.0.0.1 only):
#   mf-remote-mysql80      hostname rl-my80   SSH 22281   DB 33281   unit mysql.service
#   mf-remote-mariadb1011  hostname rl-ma1011 SSH 22282   DB 33282   unit mariadb.service
#
# Keys and credentials stay in REMOTE_LAB (default local/remote-lab, gitignored,
# mode 0600) and are never printed.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd -P)"
LAB="${REMOTE_LAB:-$REPO/local/remote-lab}"
CREDS_FILE="${REMOTE_CREDS_FILE:-$LAB/credentials.env}"
KEY_FILE="$LAB/id_ed25519"
LOGS="$LAB/logs"
DOCKERFILE_DIR="$REPO/scripts/lab/remote"

IMAGE_MYSQL="mf-remote-lab:mysql80"
IMAGE_MARIADB="mf-remote-lab:mariadb1011"
CONTAINER_MYSQL="mf-remote-mysql80"
CONTAINER_MARIADB="mf-remote-mariadb1011"
HOST_MYSQL="rl-my80"
HOST_MARIADB="rl-ma1011"
SSH_PORT_MYSQL=22281
DB_PORT_MYSQL=33281
SSH_PORT_MARIADB=22282
DB_PORT_MARIADB=33282

log() { echo "[remote-lab] $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

is_up() { docker ps --format '{{.Names}}' 2>/dev/null | grep -Fxq "$1"; }
exists() { docker ps -a --format '{{.Names}}' 2>/dev/null | grep -Fxq "$1"; }

ensure_lab_dir() {
  mkdir -p "$LAB" "$LOGS"
  chmod 700 "$LAB" "$LOGS"
}

ensure_ssh_key() {
  ensure_lab_dir
  if [ ! -f "$KEY_FILE" ]; then
    ssh-keygen -q -t ed25519 -N '' -C "myflames remote-lab" -f "$KEY_FILE" || die "ssh-keygen failed"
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
}

ensure_creds() {
  ensure_lab_dir
  if [ ! -f "$CREDS_FILE" ]; then
    local pw
    pw="$(openssl rand -hex 16)"
    ( umask 077
      printf 'MF_REMOTE_USER=mf_remote\nMF_REMOTE_PASSWORD=%s\n' "$pw" > "$CREDS_FILE" )
  fi
  chmod 600 "$CREDS_FILE"
  load_creds || die "MF_REMOTE_USER or MF_REMOTE_PASSWORD missing or invalid in $CREDS_FILE"
}

build_image() {
  local tag="$1" db_pkg="$2" log_name="$3"
  log "building $tag (DB=$db_pkg)"
  if ! docker build -q --build-arg "DB=$db_pkg" -t "$tag" "$DOCKERFILE_DIR" > /dev/null 2> "$LOGS/$log_name.log"; then
    if ! DOCKER_BUILDKIT=0 docker build -q --build-arg "DB=$db_pkg" -t "$tag" "$DOCKERFILE_DIR" > /dev/null 2>> "$LOGS/$log_name.log"; then
      log "$tag build failed: $(tail -5 "$LOGS/$log_name.log" 2>/dev/null || true)"
      return 1
    fi
  fi
}

start_container() {
  local cn="$1" hn="$2" img="$3" ssh_port="$4" db_port="$5" cur_img want_img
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
  log "starting $cn ($img, hostname $hn, 127.0.0.1:$ssh_port->22, 127.0.0.1:$db_port->3306)"
  docker run -d --name "$cn" --hostname "$hn" \
    --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
    -p "127.0.0.1:$ssh_port:22" -p "127.0.0.1:$db_port:3306" \
    --label myflames-remote-lab=1 "$img" > /dev/null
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

wait_db() {
  local cn="$1" unit="$2" client="$3" limit="${4:-120}" i
  for i in $(seq 1 "$limit"); do
    if ! is_up "$cn"; then
      log "$cn exited while waiting for $unit"
      return 1
    fi
    if docker exec "$cn" systemctl is-active --quiet "$unit" < /dev/null 2>/dev/null && \
       docker exec "$cn" "$client" -e "SELECT 1" < /dev/null > /dev/null 2>&1; then
      log "$cn $unit and $client ready (${i}s)"
      return 0
    fi
    sleep 1
  done
  log "$cn $unit did not accept connections within ${limit}s"
  docker exec "$cn" systemctl status --no-pager "$unit" < /dev/null >&2 2>&1 || true
  return 1
}

wait_sshd() {
  local cn="$1" ssh_port="$2" limit="${3:-60}" i
  for i in $(seq 1 "$limit"); do
    if ! is_up "$cn"; then
      log "$cn exited while waiting for sshd"
      return 1
    fi
    if docker exec "$cn" systemctl is-active --quiet ssh < /dev/null 2>/dev/null && \
       ssh-keyscan -p "$ssh_port" -T 2 127.0.0.1 < /dev/null > /dev/null 2>&1; then
      log "$cn sshd listening on 127.0.0.1:$ssh_port (${i}s)"
      return 0
    fi
    sleep 1
  done
  log "$cn sshd did not answer on 127.0.0.1:$ssh_port within ${limit}s"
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
  local cn="$1" unit="$2"
  printf 'ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart %s, /usr/bin/systemctl start %s, /usr/bin/systemctl stop %s, /usr/bin/systemctl start --no-block %s\n' \
    "$unit" "$unit" "$unit" "$unit" | docker exec -i "$cn" sh -c '
      set -e
      umask 022
      cat > /etc/sudoers.d/ops
      chown root:root /etc/sudoers.d/ops
      chmod 0440 /etc/sudoers.d/ops
      visudo -cf /etc/sudoers.d/ops > /dev/null
      visudo -c > /dev/null
    '
  docker exec "$cn" su -s /bin/sh -c "sudo -n -l -l -- systemctl restart $unit" ops < /dev/null > /dev/null \
    || die "$cn: ops sudo check failed after visudo"
  docker exec "$cn" su -s /bin/sh -c "sudo -n -l -l -- systemctl start --no-block $unit" ops < /dev/null > /dev/null \
    || die "$cn: ops sudo check failed for start --no-block after visudo"
  if docker exec "$cn" su -s /bin/sh -c "sudo -n -l -l -- systemctl restart $unit" nosudo < /dev/null > /dev/null 2>&1; then
    die "$cn: nosudo unexpectedly has sudo access"
  fi
}

create_db_user() {
  local cn="$1" client="$2"
  # SQL travels over stdin, never argv; output is discarded so no credential text prints.
  docker exec -i "$cn" "$client" > /dev/null 2>&1 <<SQL || die "$cn: failed to create database user $MF_REMOTE_USER"
CREATE USER IF NOT EXISTS '${MF_REMOTE_USER}'@'%' IDENTIFIED BY '${MF_REMOTE_PASSWORD}';
ALTER USER '${MF_REMOTE_USER}'@'%' IDENTIFIED BY '${MF_REMOTE_PASSWORD}';
GRANT SELECT ON performance_schema.* TO '${MF_REMOTE_USER}'@'%';
FLUSH PRIVILEGES;
SQL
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
    if [ "$SECONDS" -ge "$deadline" ]; then
      break
    fi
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
    if MYSQL_PWD="$MF_REMOTE_PASSWORD" "$host_client" --no-defaults \
        -h127.0.0.1 -P"$db_port" --protocol=TCP --connect-timeout=5 \
        -u"$MF_REMOTE_USER" -e "SELECT 1" < /dev/null > /dev/null 2>&1; then
      return 0
    fi
    return 1
  fi
  command -v python3 > /dev/null 2>&1 || return 1
  if python3 - "$db_port" <<'PY' > /dev/null 2>&1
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
  then
    return 0
  fi
  return 1
}

verify_host_db_tcp() {
  local cn="$1" client="$2" db_port="$3" limit="${4:-30}" deadline
  deadline=$((SECONDS + limit))
  while true; do
    if host_db_tcp_probe "$client" "$db_port"; then
      return 0
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      break
    fi
    sleep 1
  done
  die "$cn: host TCP check for $MF_REMOTE_USER on 127.0.0.1:$db_port failed within ${limit}s"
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

configure_host() {
  local cn="$1" unit="$2" client="$3" ssh_port="$4" db_port="$5"
  wait_systemd "$cn" 120
  wait_db "$cn" "$unit" "$client" 120
  wait_sshd "$cn" "$ssh_port" 60
  install_ssh_keys "$cn"
  install_sudoers "$cn" "$unit"
  create_db_user "$cn" "$client"
  verify_tcp_db_user "$cn" "$client" 30
  verify_host_db_tcp "$cn" "$client" "$db_port" 30
  wait_ssh_key_login "$ssh_port" 20
}

cmd_up() {
  command -v docker > /dev/null || die "docker is required"
  command -v ssh-keygen > /dev/null || die "ssh-keygen is required"
  command -v ssh-keyscan > /dev/null || die "ssh-keyscan is required"
  command -v openssl > /dev/null || die "openssl is required"
  if ! command -v mysql > /dev/null 2>&1 && \
     ! command -v mariadb > /dev/null 2>&1 && \
     ! command -v python3 > /dev/null 2>&1; then
    die "mysql, mariadb, or python3 is required for host TCP verification"
  fi

  ensure_ssh_key
  ensure_creds

  build_image "$IMAGE_MYSQL" mysql-server build-mysql80
  build_image "$IMAGE_MARIADB" mariadb-server build-mariadb1011

  start_container "$CONTAINER_MYSQL" "$HOST_MYSQL" "$IMAGE_MYSQL" "$SSH_PORT_MYSQL" "$DB_PORT_MYSQL"
  start_container "$CONTAINER_MARIADB" "$HOST_MARIADB" "$IMAGE_MARIADB" "$SSH_PORT_MARIADB" "$DB_PORT_MARIADB"

  configure_host "$CONTAINER_MYSQL" mysql.service mysql "$SSH_PORT_MYSQL" "$DB_PORT_MYSQL"
  configure_host "$CONTAINER_MARIADB" mariadb.service mariadb "$SSH_PORT_MARIADB" "$DB_PORT_MARIADB"

  cmd_check || die "final readiness check failed"

  log "lab ready in $LAB (mysql80 127.0.0.1:$SSH_PORT_MYSQL/$DB_PORT_MYSQL, mariadb1011 127.0.0.1:$SSH_PORT_MARIADB/$DB_PORT_MARIADB)"
}

cmd_down() {
  command -v docker > /dev/null || die "docker is required"
  local cn
  for cn in "$CONTAINER_MYSQL" "$CONTAINER_MARIADB"; do
    if exists "$cn"; then
      docker rm -fv "$cn" > /dev/null && log "removed $cn"
    fi
  done
}

host_status_row() {
  local name="$1" cn="$2" hn="$3" ssh_port="$4" db_port="$5" unit="$6" client="$7"
  if ! is_up "$cn"; then
    printf '%-12s %-22s %-8s %-10s %-8s %-8s %-16s %-10s %s\n' \
      "$name" "$cn" down "$hn" "$ssh_port" "$db_port" "$unit" - -
    return 0
  fi
  local sys_st ver
  sys_st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
  ver="$(docker exec "$cn" "$client" -NBe "SELECT VERSION()" < /dev/null 2>/dev/null || true)"
  printf '%-12s %-22s %-8s %-10s %-8s %-8s %-16s %-10s %s\n' \
    "$name" "$cn" running "$hn" "$ssh_port" "$db_port" "$unit" "${sys_st:-?}" "${ver:-?}"
}

cmd_status() {
  command -v docker > /dev/null || die "docker is required"
  printf '%-12s %-22s %-8s %-10s %-8s %-8s %-16s %-10s %s\n' \
    NAME CONTAINER STATE HOSTNAME SSH_PORT DB_PORT UNIT SYSTEMD VERSION
  host_status_row mysql80 "$CONTAINER_MYSQL" "$HOST_MYSQL" "$SSH_PORT_MYSQL" "$DB_PORT_MYSQL" mysql.service mysql
  host_status_row mariadb1011 "$CONTAINER_MARIADB" "$HOST_MARIADB" "$SSH_PORT_MARIADB" "$DB_PORT_MARIADB" mariadb.service mariadb
}

check_one() {
  local cn="$1" unit="$2" client="$3" ssh_port="$4" db_port="$5" st
  is_up "$cn" || return 1
  st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
  case "$st" in running|degraded) ;; *) return 1 ;; esac
  docker exec "$cn" systemctl is-active --quiet "$unit" < /dev/null 2>/dev/null || return 1
  docker exec "$cn" systemctl is-active --quiet ssh < /dev/null 2>/dev/null || return 1
  docker exec "$cn" "$client" -e "SELECT 1" < /dev/null > /dev/null 2>&1 || return 1
  container_db_tcp_probe "$cn" "$client" || return 1
  ssh-keyscan -p "$ssh_port" -T 2 127.0.0.1 < /dev/null > /dev/null 2>&1 || return 1
  host_db_tcp_probe "$client" "$db_port" || return 1
}

cmd_check() {
  command -v docker > /dev/null || return 1
  [ -r "$KEY_FILE" ] && [ -r "$KEY_FILE.pub" ] || return 1
  load_creds || return 1
  check_one "$CONTAINER_MYSQL" mysql.service mysql "$SSH_PORT_MYSQL" "$DB_PORT_MYSQL" || return 1
  check_one "$CONTAINER_MARIADB" mariadb.service mariadb "$SSH_PORT_MARIADB" "$DB_PORT_MARIADB" || return 1
}

usage() { awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"; }

main() {
  local cmd="${1:-}"
  case "$cmd" in
    up) shift; [ "$#" -eq 0 ] || die "usage: $0 up"; cmd_up ;;
    down) shift; [ "$#" -eq 0 ] || die "usage: $0 down"; cmd_down ;;
    status) shift; [ "$#" -eq 0 ] || die "usage: $0 status"; cmd_status ;;
    check) shift; [ "$#" -eq 0 ] || die "usage: $0 check"; cmd_check ;;
    -h|--help|help) usage ;;
    *) usage >&2; exit 2 ;;
  esac
}
main "$@"
