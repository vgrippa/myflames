# Throwaway systemd MySQL 8.4 InnoDB Cluster 3-node lab for Remote management
# (local only, never published).
#
# Uses Oracle Linux 9 (mysql:8.4) rather than Ubuntu 24.04 because Oracle's
# Ubuntu 24.04 APT repository only publishes i386/amd64 (no arm64 MySQL 8.4 or
# mysql-shell packages), while mysql:8.4 ships both mysqld 8.4 and mysqlsh 8.4
# on arm64 and amd64. Mirrors scripts/lab/remote/Dockerfile (systemd PID 1,
# key-only sshd, sudo, ops and nosudo accounts) with upstream mysqld.service.
FROM mysql:8.4
ENV container=docker
RUN microdnf install -y systemd openssh-server sudo passwd procps-ng && \
    microdnf clean all && \
    rm -rf /var/cache/dnf /var/cache/yum
RUN mkdir -p /etc/mysql/conf.d /var/lib/mysql /var/lib/mysql-files /var/run/mysqld /usr/local/libexec && \
    chown -R mysql:mysql /var/lib/mysql /var/lib/mysql-files /var/run/mysqld && \
    useradd -m -s /bin/bash ops && useradd -m -s /bin/bash nosudo && \
    usermod -p '*' ops && usermod -p '*' nosudo && \
    mkdir -p /home/ops/.ssh /home/nosudo/.ssh && \
    chmod 700 /home/ops/.ssh /home/nosudo/.ssh && \
    chown ops:ops /home/ops/.ssh && chown nosudo:nosudo /home/nosudo/.ssh && \
    sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config && \
    (grep -q '^PasswordAuthentication no$' /etc/ssh/sshd_config || echo 'PasswordAuthentication no' >> /etc/ssh/sshd_config) && \
    sed -i 's/^#\?PermitRootLogin.*/PermitRootLogin no/' /etc/ssh/sshd_config && \
    (grep -q '^PermitRootLogin no$' /etc/ssh/sshd_config || echo 'PermitRootLogin no' >> /etc/ssh/sshd_config) && \
    (grep -q '^PerSourcePenalties no$' /etc/ssh/sshd_config || echo 'PerSourcePenalties no' >> /etc/ssh/sshd_config) && \
    printf '%s\n' \
      '#!/bin/sh' \
      'set -e' \
      'pid="${1:-${MAINPID:-}}"' \
      'i=0' \
      'while [ "$i" -lt 120 ]; do' \
      '  if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then' \
      '    exit 1' \
      '  fi' \
      '  if [ -S /var/run/mysqld/mysqld.sock ] && [ -s /var/run/mysqld/mysqld.pid ]; then' \
      '    exit 0' \
      '  fi' \
      '  i=$((i + 1))' \
      '  sleep 0.5' \
      'done' \
      'exit 1' > /usr/local/libexec/mysqld-wait-ready && \
    chmod 755 /usr/local/libexec/mysqld-wait-ready && \
    printf '%s\n' \
      '[Unit]' \
      'Description=MySQL Server' \
      'Documentation=man:mysqld(8)' \
      'Documentation=http://dev.mysql.com/doc/refman/en/using-systemd.html' \
      'After=network-online.target' \
      'Wants=network-online.target' \
      '' \
      '[Install]' \
      'WantedBy=multi-user.target' \
      '' \
      '[Service]' \
      'User=mysql' \
      'Group=mysql' \
      'Type=simple' \
      'TimeoutStartSec=300' \
      'TimeoutStopSec=300' \
      'RuntimeDirectory=mysqld' \
      'RuntimeDirectoryMode=0755' \
      'ExecStartPre=+/bin/sh -c '\''chown -R mysql:mysql /var/lib/mysql /var/lib/mysql-files && (test -d /var/lib/mysql/mysql || /usr/sbin/mysqld --initialize-insecure --user=mysql --datadir=/var/lib/mysql)'\''' \
      'ExecStart=/usr/sbin/mysqld' \
      'ExecStartPost=+/usr/local/libexec/mysqld-wait-ready' \
      'LimitNOFILE=10000' \
      'Restart=on-failure' \
      'RestartPreventExitStatus=1' \
      'Environment=MYSQLD_PARENT_PID=1' \
      'PrivateTmp=false' > /usr/lib/systemd/system/mysqld.service && \
    printf '[mysqld]\nbind-address = 0.0.0.0\ngtid_mode = ON\nenforce_gtid_consistency = ON\nperformance_schema = ON\ninnodb_buffer_pool_size = 128M\n' \
      > /etc/mysql/conf.d/zz-ic.cnf && \
    systemctl disable sshd.socket && \
    systemctl enable sshd && \
    systemctl mask getty@tty1.service && \
    systemctl disable mysqld
ENTRYPOINT []
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
