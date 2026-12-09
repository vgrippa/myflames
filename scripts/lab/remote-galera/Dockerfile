# Throwaway systemd Galera 3-node lab for Remote management (local only, never published).
# Extends scripts/lab/remote/Dockerfile built with DB=mariadb-server.
ARG BASE_IMAGE=mf-remote-lab:mariadb1011
FROM ${BASE_IMAGE}
ENV DEBIAN_FRONTEND=noninteractive container=docker
RUN apt-get update && apt-get install -y --no-install-recommends galera-4 rsync && \
    apt-get clean && rm -rf /var/lib/apt/lists/* && \
    usermod -aG mysql ops && \
    systemctl disable mariadb && \
    printf '[mysqld]\nbind-address = 0.0.0.0\nperformance_schema = ON\nbinlog_format = ROW\ndefault_storage_engine = InnoDB\ninnodb_autoinc_lock_mode = 2\ninnodb_buffer_pool_size = 128M\nwsrep_on = ON\nwsrep_provider = /usr/lib/galera/libgalera_smm.so\nwsrep_cluster_name = mf_rgal\nwsrep_sst_method = rsync\nwsrep_provider_options = "pc.recovery=TRUE"\n' \
      > /etc/mysql/mariadb.conf.d/zz-galera.cnf
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
