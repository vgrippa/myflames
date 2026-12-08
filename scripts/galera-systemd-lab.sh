#!/usr/bin/env bash
# scripts/galera-systemd-lab.sh
#
# Reproducible Ubuntu 24.04 systemd Galera lab (3 MariaDB 10.11 nodes under
# systemd as PID 1) for live verification of Recovery advisor run mode and
# effective-config checks (test/live/live_galera_systemd_recovery.py).
# Reuses scripts/lab/remote/Dockerfile (DB=mariadb-server).
#
# Usage:
#   scripts/galera-systemd-lab.sh up               build image, start 3 nodes, form Galera cluster
#   scripts/galera-systemd-lab.sh down             remove lab containers and network
#   scripts/galera-systemd-lab.sh status           print status of all 3 nodes
#   scripts/galera-systemd-lab.sh check            exit 0 only when all 3 nodes are Synced and ready
#   scripts/galera-systemd-lab.sh stop NODE|all    clean systemctl stop mariadb.service
#   scripts/galera-systemd-lab.sh crash NODE|all   unclean SIGKILL of mariadbd (leaves seqno -1)
#   scripts/galera-systemd-lab.sh bootstrap NODE   run galera_new_cluster on NODE (1..3 or container)
#   scripts/galera-systemd-lab.sh start NODE       run systemctl start mariadb.service on NODE
#
# Nodes (bound to 127.0.0.1 only, Docker bridge network mf-galera-sd-net):
#   mf-galera-sd-1  SSH 22291  DB 33291  unit mariadb.service
#   mf-galera-sd-2  SSH 22292  DB 33292  unit mariadb.service
#   mf-galera-sd-3  SSH 22293  DB 33293  unit mariadb.service
#
# Keys and credentials stay in GALERA_SYSTEMD_LAB (default
# local/galera-systemd-lab, gitignored, mode 0600) and are never printed.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd -P)"
LAB="${GALERA_SYSTEMD_LAB:-$REPO/local/galera-systemd-lab}"
CREDS_FILE="${GALERA_SYSTEMD_CREDS_FILE:-$LAB/credentials.env}"
KEY_FILE="$LAB/id_ed25519"
LOGS="$LAB/logs"
DOCKERFILE_DIR="$REPO/scripts/lab/remote"

IMAGE="mf-remote-lab:mariadb1011"
NETWORK="mf-galera-sd-net"
CLUSTER_NAME="mf_galera_sd"
NODES="mf-galera-sd-1 mf-galera-sd-2 mf-galera-sd-3"
CLUSTER_ADDR="gcomm://mf-galera-sd-1,mf-galera-sd-2,mf-galera-sd-3"

log() { echo "[galera-systemd-lab] $*" >&2; }
die() { log "ERROR: $*"; exit 1; }

is_up() { docker ps --format '{{.Names}}' 2>/dev/null | grep -Fxq "$1"; }
exists() { docker ps -a --format '{{.Names}}' 2>/dev/null | grep -Fxq "$1"; }

node_index() {
  case "$1" in
    1|mf-galera-sd-1|galera-sd-1) echo 1 ;;
    2|mf-galera-sd-2|galera-sd-2) echo 2 ;;
    3|mf-galera-sd-3|galera-sd-3) echo 3 ;;
    *) die "unknown node: $1 (expected 1, 2, 3, or mf-galera-sd-1..3)" ;;
  esac
}

node_name() { echo "mf-galera-sd-$(node_index "$1")"; }
ssh_port_of() { echo $((22290 + $(node_index "$1"))); }
db_port_of() { echo $((33290 + $(node_index "$1"))); }

ensure_lab_dir() {
  mkdir -p "$LAB" "$LOGS"
  chmod 700 "$LAB" "$LOGS"
}

ensure_ssh_key() {
  ensure_lab_dir
  if [ ! -f "$KEY_FILE" ]; then
    ssh-keygen -q -t ed25519 -N '' -C "myflames galera-systemd-lab" -f "$KEY_FILE" || die "ssh-keygen failed"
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
  case "${MF_GALERA_SD_USER:-}" in
    ''|*[!A-Za-z0-9_]*) return 1 ;;
  esac
  case "${MF_GALERA_SD_PASSWORD:-}" in
    ''|*[!A-Za-z0-9_.-]*) return 1 ;;
  esac
}

ensure_creds() {
  ensure_lab_dir
  if [ ! -f "$CREDS_FILE" ]; then
    local pw
    pw="$(openssl rand -hex 16)"
    ( umask 077
      printf 'MF_GALERA_SD_USER=mf_admin\nMF_GALERA_SD_PASSWORD=%s\n' "$pw" > "$CREDS_FILE" )
  fi
  chmod 600 "$CREDS_FILE"
  load_creds || die "MF_GALERA_SD_USER or MF_GALERA_SD_PASSWORD missing or invalid in $CREDS_FILE"
}

ensure_network() {
  if ! docker network inspect "$NETWORK" > /dev/null 2>&1; then
    log "creating IPv4-only network $NETWORK"
    docker network create --ipv6=false --label myflames-galera-systemd-lab=1 "$NETWORK" > /dev/null
  fi
}

build_image() {
  if docker image inspect "$IMAGE" > /dev/null 2>&1; then
    log "reusing existing image $IMAGE"
    return 0
  fi
  log "building $IMAGE (DB=mariadb-server)"
  if ! docker build -q --build-arg "DB=mariadb-server" -t "$IMAGE" "$DOCKERFILE_DIR" > /dev/null 2> "$LOGS/build-mariadb1011.log"; then
    if ! DOCKER_BUILDKIT=0 docker build -q --build-arg "DB=mariadb-server" -t "$IMAGE" "$DOCKERFILE_DIR" > /dev/null 2>> "$LOGS/build-mariadb1011.log"; then
      log "$IMAGE build failed: $(tail -5 "$LOGS/build-mariadb1011.log" 2>/dev/null || true)"
      return 1
    fi
  fi
}

start_container() {
  local cn="$1" ssh_port db_port cur_img want_img
  ssh_port="$(ssh_port_of "$cn")"
  db_port="$(db_port_of "$cn")"
  if exists "$cn"; then
    cur_img="$(docker inspect -f '{{.Image}}' "$cn" 2>/dev/null || true)"
    want_img="$(docker image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null || true)"
    if [ -n "$want_img" ] && [ "$cur_img" != "$want_img" ]; then
      log "removing $cn (image changed)"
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
  log "starting $cn ($IMAGE, 127.0.0.1:$ssh_port->22, 127.0.0.1:$db_port->3306)"
  docker run -d --name "$cn" --hostname "$cn" --network "$NETWORK" \
    --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
    -p "127.0.0.1:$ssh_port:22" -p "127.0.0.1:$db_port:3306" \
    --label myflames-galera-systemd-lab=1 "$IMAGE" > /dev/null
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
  return 1
}

wait_sshd() {
  local cn="$1" ssh_port limit="${3:-60}" i
  ssh_port="$(ssh_port_of "$cn")"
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
  local cn="$1"
  cat <<'EOF' | docker exec -i "$cn" sh -c '
    set -e
    umask 022
    cat > /etc/sudoers.d/ops
    chown root:root /etc/sudoers.d/ops
    chmod 0440 /etc/sudoers.d/ops
    visudo -cf /etc/sudoers.d/ops > /dev/null
    visudo -c > /dev/null
  '
ops ALL=(root) NOPASSWD: /usr/bin/systemctl restart mariadb.service, /usr/bin/systemctl start mariadb.service, /usr/bin/systemctl stop mariadb.service, /usr/bin/systemctl restart -- mariadb.service, /usr/bin/systemctl start -- mariadb.service, /usr/bin/systemctl stop -- mariadb.service, /usr/bin/systemctl start --no-block -- mariadb.service, /usr/bin/galera_new_cluster, /usr/sbin/mariadbd --wsrep-recover --user=mysql --datadir=/var/lib/mysql --wsrep-data-home-dir=/var/lib/mysql --disable-log-error
EOF
}

configure_galera_node() {
  local cn="$1"
  local idx
  idx="$(node_index "$cn")"
  docker exec "$cn" sh -c '
    set -e
    usermod -aG mysql ops
    usermod -aG mysql nosudo
    mkdir -p /etc/systemd/system/mariadb.service.d
    printf "[Service]\nRestart=no\n" > /etc/systemd/system/mariadb.service.d/10-lab-norestart.conf
    systemctl daemon-reload
    systemctl stop mariadb.service || true
  ' < /dev/null
  cat <<EOF | docker exec -i "$cn" sh -c 'cat > /etc/mysql/mariadb.conf.d/90-galera-lab.cnf'
[galera]
wsrep_on = ON
wsrep_provider = /usr/lib/galera/libgalera_smm.so
wsrep_cluster_name = $CLUSTER_NAME
wsrep_cluster_address = $CLUSTER_ADDR
wsrep_node_name = $cn
wsrep_node_address = $cn
wsrep_sst_method = rsync
binlog_format = ROW
default_storage_engine = InnoDB
innodb_autoinc_lock_mode = 2
innodb_buffer_pool_size = 128M
performance_schema = ON
log_bin = mysql-bin
log_slave_updates = ON
server_id = $((4100 + idx))
EOF
}

wait_node_synced() {
  local cn="$1" want_size="$2" limit="${3:-120}" i row
  for i in $(seq 1 "$limit"); do
    if ! is_up "$cn"; then
      log "$cn exited while waiting for Galera sync"
      return 1
    fi
    row="$(docker exec "$cn" mariadb -NBe "SELECT MAX(IF(VARIABLE_NAME='wsrep_cluster_size',VARIABLE_VALUE,NULL)), MAX(IF(VARIABLE_NAME='wsrep_cluster_status',VARIABLE_VALUE,NULL)), MAX(IF(VARIABLE_NAME='wsrep_local_state_comment',VARIABLE_VALUE,NULL)) FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME IN ('wsrep_cluster_size','wsrep_cluster_status','wsrep_local_state_comment')" < /dev/null 2>/dev/null || true)"
    if [ "$row" = "$(printf '%s\tPrimary\tSynced' "$want_size")" ]; then
      log "$cn Synced (cluster_size=$want_size, ${i}s)"
      return 0
    fi
    sleep 1
  done
  log "$cn did not reach Primary/Synced with size=$want_size within ${limit}s (last: ${row:-none})"
  docker exec "$cn" systemctl status --no-pager mariadb.service < /dev/null >&2 2>&1 || true
  docker exec "$cn" journalctl -u mariadb.service -n 30 --no-pager < /dev/null >&2 2>&1 || true
  return 1
}

create_db_user() {
  local cn="$1"
  docker exec -i "$cn" mariadb > /dev/null 2>&1 <<SQL || die "$cn: failed to create database user $MF_GALERA_SD_USER"
CREATE USER IF NOT EXISTS '${MF_GALERA_SD_USER}'@'%' IDENTIFIED BY '${MF_GALERA_SD_PASSWORD}';
ALTER USER '${MF_GALERA_SD_USER}'@'%' IDENTIFIED BY '${MF_GALERA_SD_PASSWORD}';
GRANT ALL PRIVILEGES ON *.* TO '${MF_GALERA_SD_USER}'@'%' WITH GRANT OPTION;
FLUSH PRIVILEGES;
SQL
}

wait_ssh_key_login() {
  local cn="$1" ssh_port limit="${2:-20}" i u
  ssh_port="$(ssh_port_of "$cn")"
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
  local cn="$1"
  MYSQL_PWD="$MF_GALERA_SD_PASSWORD" docker exec -e MYSQL_PWD "$cn" mariadb \
    -h127.0.0.1 -P3306 --protocol=TCP --connect-timeout=5 \
    -u"$MF_GALERA_SD_USER" -e "SELECT 1" < /dev/null > /dev/null 2>&1
}

check_one() {
  local cn="$1" ssh_port st row
  ssh_port="$(ssh_port_of "$cn")"
  is_up "$cn" || return 1
  st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
  case "$st" in running|degraded) ;; *) return 1 ;; esac
  docker exec "$cn" systemctl is-active --quiet mariadb.service < /dev/null 2>/dev/null || return 1
  docker exec "$cn" systemctl is-active --quiet ssh < /dev/null 2>/dev/null || return 1
  row="$(docker exec "$cn" mariadb -NBe "SELECT MAX(IF(VARIABLE_NAME='wsrep_cluster_size',VARIABLE_VALUE,NULL)), MAX(IF(VARIABLE_NAME='wsrep_cluster_status',VARIABLE_VALUE,NULL)), MAX(IF(VARIABLE_NAME='wsrep_local_state_comment',VARIABLE_VALUE,NULL)) FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME IN ('wsrep_cluster_size','wsrep_cluster_status','wsrep_local_state_comment')" < /dev/null 2>/dev/null || true)"
  [ "$row" = "$(printf '3\tPrimary\tSynced')" ] || return 1
  container_db_tcp_probe "$cn" || return 1
  ssh-keyscan -p "$ssh_port" -T 2 127.0.0.1 < /dev/null > /dev/null 2>&1 || return 1
}

cmd_check() {
  command -v docker > /dev/null || return 1
  [ -r "$KEY_FILE" ] && [ -r "$KEY_FILE.pub" ] || return 1
  load_creds || return 1
  local cn
  for cn in $NODES; do
    check_one "$cn" || return 1
  done
}

cmd_up() {
  command -v docker > /dev/null || die "docker is required"
  command -v ssh-keygen > /dev/null || die "ssh-keygen is required"
  command -v ssh-keyscan > /dev/null || die "ssh-keyscan is required"
  command -v openssl > /dev/null || die "openssl is required"

  ensure_ssh_key
  ensure_creds
  ensure_network
  build_image

  local cn
  for cn in $NODES; do
    start_container "$cn"
  done
  for cn in $NODES; do
    wait_systemd "$cn" 120
    wait_sshd "$cn" 60
    install_ssh_keys "$cn"
    install_sudoers "$cn"
    wait_ssh_key_login "$cn" 20
  done

  if cmd_check > /dev/null 2>&1; then
    log "cluster already healthy"
    return 0
  fi

  for cn in $NODES; do
    configure_galera_node "$cn"
  done

  log "bootstrapping mf-galera-sd-1 via galera_new_cluster"
  docker exec mf-galera-sd-1 galera_new_cluster < /dev/null
  wait_node_synced mf-galera-sd-1 1 120
  create_db_user mf-galera-sd-1

  log "joining mf-galera-sd-2 via systemctl start mariadb.service"
  docker exec mf-galera-sd-2 systemctl start mariadb.service < /dev/null
  wait_node_synced mf-galera-sd-2 2 120

  log "joining mf-galera-sd-3 via systemctl start mariadb.service"
  docker exec mf-galera-sd-3 systemctl start mariadb.service < /dev/null
  wait_node_synced mf-galera-sd-3 3 120

  cmd_check || die "final readiness check failed"
  log "systemd Galera lab ready in $LAB (127.0.0.1:22291-22293 SSH, 33291-33293 DB)"
}

cmd_down() {
  command -v docker > /dev/null || die "docker is required"
  local cn
  for cn in $NODES; do
    if exists "$cn"; then
      docker rm -fv "$cn" > /dev/null && log "removed $cn"
    fi
  done
  if docker network inspect "$NETWORK" > /dev/null 2>&1; then
    docker network rm "$NETWORK" > /dev/null 2>&1 && log "removed network $NETWORK" || true
  fi
}

cmd_status() {
  command -v docker > /dev/null || die "docker is required"
  printf '%-16s %-8s %-6s %-6s %-10s %-10s %-20s %s\n' \
    CONTAINER STATE SSH DB SYSTEMD UNIT WSREP VERSION
  local cn ssh_port db_port sys_st unit_st wsrep ver
  for cn in $NODES; do
    ssh_port="$(ssh_port_of "$cn")"
    db_port="$(db_port_of "$cn")"
    if ! is_up "$cn"; then
      printf '%-16s %-8s %-6s %-6s %-10s %-10s %-20s %s\n' \
        "$cn" down "$ssh_port" "$db_port" - - - -
      continue
    fi
    sys_st="$(docker exec "$cn" systemctl is-system-running < /dev/null 2>/dev/null || true)"
    unit_st="$(docker exec "$cn" systemctl is-active mariadb.service < /dev/null 2>/dev/null || true)"
    wsrep="$(docker exec "$cn" mariadb -NBe "SELECT CONCAT(MAX(IF(VARIABLE_NAME='wsrep_cluster_size',VARIABLE_VALUE,NULL)),'/',MAX(IF(VARIABLE_NAME='wsrep_cluster_status',VARIABLE_VALUE,NULL)),'/',MAX(IF(VARIABLE_NAME='wsrep_local_state_comment',VARIABLE_VALUE,NULL))) FROM information_schema.GLOBAL_STATUS WHERE VARIABLE_NAME IN ('wsrep_cluster_size','wsrep_cluster_status','wsrep_local_state_comment')" < /dev/null 2>/dev/null || true)"
    ver="$(docker exec "$cn" mariadb -NBe "SELECT VERSION()" < /dev/null 2>/dev/null || true)"
    printf '%-16s %-8s %-6s %-6s %-10s %-10s %-20s %s\n' \
      "$cn" running "$ssh_port" "$db_port" "${sys_st:-?}" "${unit_st:-?}" "${wsrep:--}" "${ver:--}"
  done
}

target_nodes() {
  if [ "$1" = "all" ]; then
    echo "$NODES"
  else
    node_name "$1"
  fi
}

cmd_stop() {
  local cn
  for cn in $(target_nodes "$1"); do
    log "stopping mariadb.service cleanly on $cn"
    docker exec "$cn" systemctl stop mariadb.service < /dev/null
  done
}

cmd_crash() {
  local cn i st
  for cn in $(target_nodes "$1"); do
    log "crashing mariadbd (SIGKILL) on $cn"
    docker exec "$cn" systemctl kill -s KILL mariadb.service < /dev/null 2>/dev/null || true
    for i in $(seq 1 30); do
      st="$(docker exec "$cn" systemctl is-active mariadb.service < /dev/null 2>/dev/null || true)"
      case "$st" in
        inactive|failed) break ;;
      esac
      sleep 1
    done
  done
}

cmd_bootstrap() {
  local cn
  cn="$(node_name "$1")"
  log "bootstrapping $cn via galera_new_cluster"
  docker exec "$cn" galera_new_cluster < /dev/null
}

cmd_start() {
  local cn
  cn="$(node_name "$1")"
  log "starting mariadb.service on $cn"
  docker exec "$cn" systemctl start mariadb.service < /dev/null
}

usage() { awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"; }

main() {
  local cmd="${1:-}"
  case "$cmd" in
    up) shift; [ "$#" -eq 0 ] || die "usage: $0 up"; cmd_up ;;
    down) shift; [ "$#" -eq 0 ] || die "usage: $0 down"; cmd_down ;;
    status) shift; [ "$#" -eq 0 ] || die "usage: $0 status"; cmd_status ;;
    check) shift; [ "$#" -eq 0 ] || die "usage: $0 check"; cmd_check ;;
    stop) shift; [ "$#" -eq 1 ] || die "usage: $0 stop NODE|all"; cmd_stop "$1" ;;
    crash) shift; [ "$#" -eq 1 ] || die "usage: $0 crash NODE|all"; cmd_crash "$1" ;;
    bootstrap) shift; [ "$#" -eq 1 ] || die "usage: $0 bootstrap NODE"; cmd_bootstrap "$1" ;;
    start) shift; [ "$#" -eq 1 ] || die "usage: $0 start NODE"; cmd_start "$1" ;;
    -h|--help|help) usage ;;
    *) usage >&2; exit 2 ;;
  esac
}
main "$@"
