# Throwaway systemd lab for Remote management (local only, never published).
FROM ubuntu:24.04
ARG DB=mysql-server
ENV DEBIAN_FRONTEND=noninteractive container=docker
RUN case "$DB" in \
      mysql-server) conf_dir=/etc/mysql/mysql.conf.d ;; \
      mariadb-server) conf_dir=/etc/mysql/mariadb.conf.d ;; \
      *) echo "unsupported DB package: $DB" >&2; exit 1 ;; \
    esac && \
    apt-get update && apt-get install -y --no-install-recommends systemd systemd-sysv dbus openssh-server sudo ca-certificates "$DB" && \
    apt-get clean && rm -rf /var/lib/apt/lists/* && \
    systemctl enable ssh && \
    (systemctl enable mysql 2>/dev/null || systemctl enable mariadb) && \
    useradd -m -s /bin/bash ops && useradd -m -s /bin/bash nosudo && \
    mkdir -p /home/ops/.ssh /home/nosudo/.ssh && chmod 700 /home/ops/.ssh /home/nosudo/.ssh && \
    chown ops:ops /home/ops/.ssh && chown nosudo:nosudo /home/nosudo/.ssh && \
    sed -i 's/^#\?PasswordAuthentication.*/PasswordAuthentication no/' /etc/ssh/sshd_config && \
    (grep -q '^PasswordAuthentication no$' /etc/ssh/sshd_config || echo 'PasswordAuthentication no' >> /etc/ssh/sshd_config) && \
    printf '[mysqld]\nbind-address = 0.0.0.0\n' > "$conf_dir/zz-lab.cnf"
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
