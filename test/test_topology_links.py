"""Multi-tier topology discovery tests (:mod:`myflames.topology_links`).

Exercises ProxySQL + Readyset + MySQL/MariaDB (standalone, async primary/replica,
MariaDB Galera, Percona XtraDB Cluster, MySQL InnoDB Cluster) across all four
topology views, plus loopback/SSH safety, connection caps, and redaction.
"""
import json
import os
import re
import tempfile
import threading
import unittest
from unittest import mock
from xml.sax.saxutils import escape as xml_escape

from myflames import topology_links
from myflames.connector import ConnectorError
from _reviewed_replay import evidence_options


def xml_rows(rows):
    body = []
    for row in rows:
        fields = []
        for k, v in row.items():
            if v is None:
                fields.append('<field name="%s" xsi:nil="true" />' % xml_escape(str(k)))
            else:
                fields.append('<field name="%s">%s</field>' % (xml_escape(str(k)), xml_escape(str(v))))
        body.append("<row>%s</row>" % "".join(fields))
    return (
        '<?xml version="1.0"?>'
        '<resultset xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">%s</resultset>'
        % "".join(body)
    )


def batch_rows(rows):
    return "".join("\t".join("NULL" if c is None else str(c) for c in r) + "\n" for r in rows)


def answer_evidence(sql, extra_flags, timeout, answer, values):
    """Replay the requested evidence rows, including connection status.

    Parse the prefix actually sent, so both the old UUID-only query and the
    combined status query exercise their own evidence rather than invented
    rows. The legacy shared recording helper only understands the old query.
    """
    from _reviewed_replay import read_statements
    from myflames import dbops
    from myflames.connector import PartialReadError
    marker = re.search(r"SELECT '(myflames_evidence_[0-9a-f]{32})';\n", sql)
    if not sql.startswith('DELIMITER ') or marker is None:
        return None
    units = read_statements(sql)
    prefix = ''
    for statement in units[:2]:
        names = re.findall(r"'([^']+)'", statement)
        rows = [[name, values[name]] for name in names if name in values]
        prefix += (xml_rows([{'Variable_name': name, 'Value': value} for name, value in rows])
                   if '--xml' in (extra_flags or []) else batch_rows(rows))
    prefix += (xml_rows([{'marker': marker.group(1)}]) if '--xml' in (extra_flags or [])
               else marker.group(1) + '\n')
    flags = [flag for flag in (extra_flags or []) if flag != '--skip-reconnect']
    try:
        output = answer('; '.join(units[3:]), flags, timeout)
    except ConnectorError as exc:
        code = dbops.error_code(str(exc))
        if code is None or 2000 <= code <= 2999:
            raise
        message = re.sub(r'(ERROR\s+\d+(?:\s+\([^)]*\))?)(?: at line \d+)?:',
                         r'\1 at line 2:', str(exc))
        raise PartialReadError(message, prefix) from None
    return prefix + output


class FakeProbeConn(object):
    def __init__(self, kind, **cfg):
        self.kind = kind
        self.cfg = cfg
        self.password = cfg.get("password", "secret-probe-pw")
        self.database = cfg.get("database")
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _variables(self):
        variables = {
            "version": self.cfg.get("version", "8.4.11"),
            "version_comment": self.cfg.get("version_comment", "MySQL Community Server - GPL"),
            "hostname": self.cfg.get("hostname", "mysql-primary"),
            "port": str(self.cfg.get("port", 3306)),
            "report_host": self.cfg.get("report_host", self.cfg.get("hostname", "mysql-primary")),
            "report_port": str(self.cfg.get("port", 3306)),
            "server_id": str(self.cfg.get("server_id", 1)),
            "server_uuid": self.cfg.get("uuid", "11111111-1111-1111-1111-111111111111"),
            "read_only": self.cfg.get("read_only_value", "ON" if self.cfg.get("read_only") else "OFF"),
            "super_read_only": "ON" if self.cfg.get("read_only") else "OFF",
            "wsrep_on": "ON" if self.cfg.get("wsrep") else "OFF",
            "wsrep_cluster_name": self.cfg.get("cluster_name", ""),
            "group_replication_group_name": self.cfg.get("gr_group", ""),
            "gtid_mode": "ON",
        }
        if "percona xtradb cluster" in variables["version_comment"].lower():
            # PXC 8.4 exposes wsrep_on only in the session scope.
            variables.pop("wsrep_on")
            variables["wsrep_provider"] = "/usr/lib64/galera4/libgalera_smm.so" if self.cfg.get("wsrep") else "none"
        else:
            variables["wsrep_provider"] = self.cfg.get("wsrep_provider", "none")
        if 'mariadb' in (variables['version'] + variables['version_comment']).lower():
            variables.pop('server_uuid')
        return variables

    @evidence_options
    def run(self, sql, extra_flags=None, timeout=None):
        # A review evidence packet gets the marker row and this server's
        # identity projection in the same output, like a real server.
        from myflames.dbops import _EVIDENCE_VARIABLES
        values = {key: value for key, value in self._variables().items()
                  if key in _EVIDENCE_VARIABLES and value != ""}
        if self.cfg.get('wsrep'):
            values['wsrep_gcomm_uuid'] = self.cfg.get('gcomm_uuid', '11111111-2222-3333-4444-555555555555')
            values['wsrep_connected'] = self.cfg.get('wsrep_connected', 'ON')
            values['wsrep_cluster_size'] = str(self.cfg.get('wsrep_cluster_size',
                                                           max(1, len(self.cfg.get('wsrep_members', [])))))
        elif 'mariadb' in values['version'].lower():
            values.update(wsrep_connected='OFF', wsrep_cluster_size='0')
        packet = answer_evidence(sql, extra_flags, timeout, self._answer, values)
        if packet is not None:
            return packet
        return self._answer(sql, extra_flags, timeout)

    def _answer(self, sql, extra_flags=None, timeout=None):
        self.calls.append((sql, self.database, timeout))
        raw_sql = sql.strip()
        s = sql.replace(topology_links.TOPOLOGY_TAG, "").strip()
        upper = s.upper()
        if s == 'SELECT @@version_comment' and self.cfg.get('comment_failures', 0):
            self.cfg['comment_failures'] -= 1
            raise ConnectorError('ERROR 2013 (HY000): Lost connection during query')
        if self.kind == "readyset":
            if s == "SELECT @@version_comment":
                return xml_rows([{"@@version_comment": "Readyset"}])
            if upper == "SHOW READYSET VERSION":
                return xml_rows([
                    {"name": "release version", "value": self.cfg.get("version", "stable-250605")},
                    {"name": "commit_id", "value": "6d2adde9b0"},
                ])
            if "SELECT 1 FROM REPLICATION_STATUS LIMIT 0" in upper:
                if (self.database or "").lower() == "readyset":
                    return xml_rows([])
                if self.cfg.get("probe_error"):
                    raise ConnectorError(self.cfg["probe_error"])
                if self.cfg.get("admin"):
                    return xml_rows([])
                raise ConnectorError("ERROR 1146 (42S02): Table 'replication_status' doesn't exist")
            if upper == "SHOW DATABASES":
                if self.cfg.get("admin") or (self.database or "").lower() == "readyset":
                    return xml_rows([{"Database": db} for db in ("information_schema", "public", "readyset")])
                return xml_rows([{"Database": "shop"}])
            if upper == "SHOW READYSET STATUS":
                if self.cfg.get("no_status"):
                    raise ConnectorError("ERROR 2013 (HY000): Lost connection to Readyset server during query")
                rows = [
                    {"name": "Status", "value": self.cfg.get("status", "Online")},
                    # Readyset only ever reports Running, Stopped or Disabled here.
                    {"name": "Replication Status", "value": self.cfg.get("repl_status", "Running")},
                    {"name": "Database Connection", "value": self.cfg.get("db_connection", "Connected")},
                    {"name": "CDC Server", "value": self.cfg.get("cdc_server", "mysql-primary:3306")},
                ]
                if self.cfg.get("last_replicator_error"):
                    rows.append({"name": "Last replicator error", "value": self.cfg["last_replicator_error"]})
                return xml_rows(rows)
            if "UPSTREAM_SERVERS" in upper:
                return xml_rows(self.cfg.get("upstreams", []))
            if upper == "SHOW CACHES":
                return xml_rows([{"query_id": "q_1"} for _ in range(self.cfg.get("caches", 2))])
            if s.startswith('SHOW GLOBAL VARIABLES') and self.cfg.get('proxied_database'):
                return batch_rows(list(self._variables().items()))
            return xml_rows([])

        if self.kind == "proxysql":
            # Real ProxySQL 3.0.11 Admin only intercepts bare `SELECT @@version`;
            # a leading comment falls through to SQLite and raises syntax error.
            if raw_sql.startswith("/*"):
                raise ConnectorError("ProxySQL Admin Error: near \"%s\": syntax error" % s.split()[0])
            if s == "SELECT @@version_comment":
                raise ConnectorError("near \"@@version_comment\": syntax error")
            if "admin-version" in s:
                return xml_rows([{"variable_value": self.cfg.get("version", "3.0.11")}])
            if s == "SELECT @@version":
                if extra_flags and "--xml" in extra_flags:
                    return xml_rows([{"@@version": self.cfg.get("version", "3.0.11")}])
                return batch_rows([[self.cfg.get("version", "3.0.11")]])
            if "RUNTIME_MYSQL_SERVERS" in upper and self.cfg.get("no_runtime"):
                raise ConnectorError("ERROR 1146 (42S02): Table 'runtime_mysql_servers' doesn't exist")
            if "MYSQL_SERVERS" in upper:
                return xml_rows(self.cfg.get("servers", []))
            if "MYSQL_QUERY_RULES" in upper:
                return xml_rows(self.cfg.get("rules", []))
            return xml_rows([])

        # MySQL / MariaDB database
        if s == "SELECT @@version_comment":
            return xml_rows([{"@@version_comment": self.cfg.get("version_comment", "MySQL Community Server - GPL")}])
        if "admin-version" in s:
            raise ConnectorError("ERROR 1146 (42S02): Table 'global_variables' doesn't exist")
        if s.startswith("SHOW GLOBAL VARIABLES"):
            vmap = self._variables()
            vmap.update(performance_schema=self.cfg.get('performance_schema', 'ON'),
                        performance_schema_session_connect_attrs_size=self.cfg.get('attrs_size', '512'))
            return batch_rows([[k, v] for k, v in vmap.items() if v != ""])
        if "INNODB_CLUSTER_METADATA" in upper:
            return batch_rows([["mysql_innodb_cluster_metadata"]]) if self.cfg.get("innodb_cluster") else ""
        if "REPLICATION_GROUP_MEMBERS" in upper:
            return batch_rows(self.cfg.get("gr_members", []))
        if "WSREP_CLUSTER_MEMBERS" in upper:
            return batch_rows(self.cfg.get("wsrep_members", []))
        if s == topology_links._WSREP_STATUS_SQL:
            node_uuid = self.cfg.get('gcomm_uuid', '11111111-2222-3333-4444-555555555555' if self.cfg.get('wsrep') else None)
            return batch_rows([["wsrep_gcomm_uuid", node_uuid]]) if node_uuid else ""
        if upper == 'SHOW REPLICA STATUS' and self.cfg.get('legacy_channels'):
            raise ConnectorError('ERROR 1064 (42000): SHOW REPLICA STATUS is unavailable')
        if upper in ('SHOW REPLICA STATUS', 'SHOW SLAVE STATUS', 'SHOW ALL SLAVES STATUS'):
            return xml_rows(self.cfg.get("channels", []))
        if "SHOW REPLICAS" in upper or "SHOW SLAVE HOSTS" in upper:
            return xml_rows(self.cfg.get("replicas", []))
        if "SESSION_CONNECT_ATTRS" in upper or "SESSION_ACCOUNT_CONNECT_ATTRS" in upper:
            rows = self.cfg.get("connect_attrs", [])
            if 'COALESCE(SUM' in s:
                rows = [[max(1, row[0]), row[0]] if len(row) == 1 else row for row in rows]
            return batch_rows(rows)
        if "_READYSET_HEARTBEAT" in upper:
            return batch_rows([[1]]) if self.cfg.get("heartbeat") else ""
        return ""


class TestProbeChannels(unittest.TestCase):
    """Probe identity fields preserve the engine's UUID/server-ID distinction."""

    def test_galera_probe_validates_cluster_uuid_and_keeps_its_family(self):
        cluster_uuid = 'aaaaaaaa-1111-2222-3333-444444444444'
        for value in (cluster_uuid.upper(), 'invalid', '00000000-0000-0000-0000-000000000000'):
            with self.subTest(value=value):
                class StatusConnection(FakeProbeConn):
                    def _answer(self, sql, extra_flags=None, timeout=None):
                        result = super(StatusConnection, self)._answer(sql, extra_flags, timeout)
                        if sql.replace(topology_links.TOPOLOGY_TAG, '').strip() == topology_links._WSREP_STATUS_SQL:
                            result += batch_rows([['wsrep_cluster_state_uuid', value],
                                                  ['wsrep_local_state_comment', 'Synced']])
                        return result
                conn = StatusConnection('database', wsrep=True, gr_group='bbbbbbbb-1111-2222-3333-444444444444')
                result = topology_links._probe_connection(conn, {'id': 'peer'})
                self.assertEqual(result['cluster_kind'], 'galera')
                self.assertEqual(result['cluster_identity'], cluster_uuid if value == cluster_uuid.upper() else None)
                self.assertEqual(result['last_state'], 'Synced')
                self.assertEqual(result['last_role'], 'node')

    def test_connected_fixture_status_allows_cluster_size_change_with_node_uuid(self):
        # A proved node UUID binds the node; its component size may change
        # between packets of one scope during a join or leave (dbops ignores
        # wsrep_connected and wsrep_cluster_size across packets only then).
        from myflames import dbops
        conn = FakeProbeConn('database', wsrep=True,
                             wsrep_members=[['node-a', 'a', 'a:3306'], ['node-b', 'b', 'b:3306']])
        evidence = dbops.TargetEvidenceConnection(conn)
        evidence.run('SELECT @@version_comment', extra_flags=['--xml'])
        self.assertEqual({key: evidence.variables.get(key) for key in
                          ('wsrep_connected', 'wsrep_cluster_size')},
                         {'wsrep_connected': 'ON', 'wsrep_cluster_size': '2'})
        conn.cfg['wsrep_cluster_size'] = '3'
        evidence.run('SELECT @@version_comment', extra_flags=['--xml'])
        self.assertEqual(evidence.variables.get('wsrep_cluster_size'), '3')

    def test_pxc_session_only_wsrep_on_preserves_cluster_identity_and_members(self):
        node_a = 'aaaaaaaa-1111-2222-3333-444444444444'
        node_b = 'bbbbbbbb-1111-2222-3333-444444444444'
        conn = FakeProbeConn('database', version='8.4.11-11.1',
            version_comment='Percona XtraDB Cluster (GPL)', wsrep=True,
            cluster_name='pxc', gcomm_uuid=node_a,
            wsrep_members=[[node_a, 'pxc1', 'pxc1:3306'], [node_b, 'pxc2', 'pxc2:3306']])
        self.assertNotIn('wsrep_on', conn._variables())
        report = topology_links._probe_connection(conn, {'id': 'pxc', 'host': 'pxc1', 'port': 3306})
        self.assertEqual(report['cluster_kind'], 'pxc')
        self.assertEqual(report['cluster_name'], 'pxc')
        self.assertEqual(report['wsrep_node_uuid'], node_a)
        self.assertEqual([member['uuid'] for member in report['cluster_members']], [node_a, node_b])
        self.assertIn("'wsrep_provider'", next(sql for sql, _, _ in conn.calls
                                             if 'SHOW GLOBAL VARIABLES' in sql))

    def test_mariadb_wsrep_off_with_provider_does_not_probe_galera_members(self):
        conn = FakeProbeConn('database', version='11.4.13-MariaDB', version_comment='MariaDB Server',
                             wsrep=False, wsrep_provider='/usr/lib/galera/libgalera_smm.so')
        report = topology_links._probe_connection(conn, {'id': 'maria', 'host': 'maria', 'port': 3306})
        self.assertEqual(report['cluster_kind'], 'none')
        self.assertFalse(any('mysql.wsrep_cluster_members' in sql for sql, _, _ in conn.calls))

    def probe_channel(self, row, **config):
        conn = FakeProbeConn('database', channels=[row], **config)
        result = topology_links._probe_connection(conn, {'id': 'replica', 'host': 'replica.example', 'port': 3306})
        self.assertEqual(len(result['channels']), 1)
        return result['channels'][0]

    def test_modern_mysql_source_uuid_and_server_id_are_separate(self):
        uuid = 'aaaaaaaa-0000-4000-8000-000000000001'
        row = self.probe_channel({'Source_Host': 'source.example', 'Source_Port': '3306',
                                  'Source_UUID': uuid, 'Source_Server_Id': '17'})
        self.assertEqual(row['source_uuid'], uuid)
        self.assertEqual(row['source_server_id'], 17)

    def test_legacy_mysql_reads_master_uuid_after_show_replica_status_fallback(self):
        uuid = 'bbbbbbbb-0000-4000-8000-000000000002'
        row = self.probe_channel({'Master_Host': 'source.example', 'Master_Port': '3306',
                                  'Master_UUID': uuid, 'Master_Server_Id': '42'},
                                 version='8.0.21', legacy_channels=True)
        self.assertEqual(row['source_uuid'], uuid)
        self.assertEqual(row['source_server_id'], 42)

    def test_mariadb_master_server_id_never_becomes_a_uuid(self):
        row = self.probe_channel({'Master_Host': 'maria-source.example', 'Master_Port': '3306',
                                  'Master_Server_Id': '231'},
                                 version='11.4.9-MariaDB', version_comment='MariaDB Server')
        self.assertIsNone(row['source_uuid'])
        self.assertEqual(row['source_server_id'], 231)

    def test_show_replicas_current_and_legacy_server_id_column_spellings(self):
        for column, version in (('Server_Id', '8.4.11'), ('Server_id', '8.0.21')):
            with self.subTest(column=column, version=version):
                conn = FakeProbeConn('database', version=version,
                    replicas=[{column: '42', 'Host': 'replica.example', 'Port': '3306'}])
                report = topology_links._probe_connection(conn, {'id': 'source', 'host': 'source.example', 'port': 3306})
                self.assertEqual(len(report['replicas']), 1)
                self.assertEqual(report['replicas'][0]['server_id'], 42)

    def test_show_replicas_port_zero_or_null_stays_none_never_3306(self):
        for raw_port, expected in (('0', None), (0, None), (None, None), ('', None), ('3307', 3307)):
            with self.subTest(raw_port=raw_port):
                conn = FakeProbeConn('database', version='5.7.44',
                    replicas=[{'Server_id': '42', 'Host': '', 'Port': raw_port}])
                report = topology_links._probe_connection(conn, {'id': 'source', 'host': 'source.example', 'port': 3306})
                self.assertEqual(len(report['replicas']), 1)
                self.assertEqual(report['replicas'][0]['port'], expected)
                self.assertIsNone(report['replicas'][0]['host'])
                self.assertEqual(report['replicas'][0]['server_id'], 42)

    def test_mariadb_read_only_enum_protects_every_non_off_mode(self):
        for value, expected in (('NO_LOCK', True), ('NO_LOCK_NO_ADMIN', True), ('ON', True),
                                ('1', True), ('TRUE', True), ('OFF', False), ('0', False), ('FALSE', False)):
            with self.subTest(value=value):
                conn = FakeProbeConn('database', version='12.0.1-MariaDB',
                    version_comment='MariaDB Server', read_only_value=value)
                report = topology_links._probe_connection(conn, {'id': 'source', 'host': 'source.example', 'port': 3306})
                self.assertIs(report['read_only'], expected)

    def test_malformed_or_absent_uuid_is_null_without_losing_server_id(self):
        for column in ('Source_UUID', 'Master_UUID'):
            for invalid in ('42', 'not-a-uuid', 'aaaaaaaa-0000-4000-8000-000000000001 extra', '', None):
                with self.subTest(column=column, invalid=invalid):
                    row = self.probe_channel({'Master_Host': 'source.example', 'Master_Server_Id': '42',
                                              column: invalid})
                    self.assertIsNone(row['source_uuid'])
                    self.assertEqual(row['source_server_id'], 42)


class TestMultiTierTopology(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = dict(os.environ, HOME=self.temp.name, USERPROFILE=self.temp.name, MYFLAMES_SECRET_BACKEND="vault")
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        topology_links._reset_cache_for_tests()

    def test_full_proxysql_readyset_mysql_primary_replica_topology(self):
        profiles = [
            {"id": "p-px", "name": "ProxySQL Admin", "host": "127.0.0.1", "port": 16032, "remember_password": True, "group": "lab"},
            {"id": "p-rs", "name": "Readyset Cache", "host": "127.0.0.1", "port": 13307, "remember_password": True, "group": "lab"},
            {"id": "p-pri", "name": "MySQL Primary", "host": "127.0.0.1", "port": 13306, "remember_password": True, "group": "lab"},
            {"id": "p-rep", "name": "MySQL Replica", "host": "127.0.0.1", "port": 13308, "remember_password": True, "group": "lab"},
        ]
        conns = {
            "p-px": FakeProbeConn(
                "proxysql",
                servers=[
                    {"hostgroup_id": "10", "hostname": "mysql-primary", "port": "3306", "status": "ONLINE", "weight": "100", "comment": "writer"},
                    {"hostgroup_id": "20", "hostname": "mysql-replica", "port": "3306", "status": "ONLINE", "weight": "100", "comment": "reader"},
                    {"hostgroup_id": "30", "hostname": "readyset", "port": "3307", "status": "ONLINE", "weight": "100", "comment": "readyset cache"},
                ],
                rules=[
                    {"rule_id": "100", "active": "1", "destination_hostgroup": "30", "mirror_hostgroup": None,
                     "comment": 'readyset-meta: {"query_id":"q_1111","mode":"cached"}'},
                    {"rule_id": "101", "active": "1", "destination_hostgroup": "20", "mirror_hostgroup": "30",
                     "comment": 'readyset-meta: {"mode":"mirror"}'},
                ],
            ),
            "p-rs": FakeProbeConn(
                "readyset",
                upstreams=[
                    {"host": "mysql-primary", "port": "3306", "database": "shop", "user": "rs", "weight": "100",
                     "purpose": "cdc", "active_cdc": "true", "health": "up", "connections": "2"},
                    {"host": "mysql-replica", "port": "3306", "database": "shop", "user": "rs", "weight": "100",
                     "purpose": "query", "active_cdc": "false", "health": "up", "connections": "4"},
                ],
                caches=5,
            ),
            "p-pri": FakeProbeConn(
                "database", hostname="mysql-primary", uuid="aaaaaaaa-0000-4000-8000-000000000001", server_id=1, read_only=False,
                replicas=[{"Host": "mysql-replica", "Port": "3306", "Replica_UUID": "bbbbbbbb-0000-4000-8000-000000000002", "Server_id": "2"}],
            ),
            "p-rep": FakeProbeConn(
                "database", hostname="mysql-replica", uuid="bbbbbbbb-0000-4000-8000-000000000002", server_id=2, read_only=True,
                channels=[{
                    "Channel_Name": "", "Source_Host": "mysql-primary", "Source_Port": "3306",
                    "Source_UUID": "aaaaaaaa-0000-4000-8000-000000000001", "Replica_IO_Running": "Yes", "Replica_SQL_Running": "Yes",
                    "Seconds_Behind_Source": "0",
                }],
            ),
        }
        opener = lambda p: conns[p["id"]]

        # 1. From Readyset's perspective: sees ProxySQL upstream AND MySQL Primary + Replica downstream!
        rs_topo = topology_links.build_readyset_topology(
            {"Status": "Online", "Replication Status": "Running", "CDC Server": "mysql-primary:3306"},
            [
                {"host": "mysql-primary", "port": 3306, "purpose": "cdc", "active_cdc": True, "health": "up", "connections": 2},
                {"host": "mysql-replica", "port": 3306, "purpose": "query", "active_cdc": False, "health": "up", "connections": 4},
            ],
            [],
            "adapter",
            "stable-250605",
            profiles=profiles,
            open_profile=opener,
            observer_host="127.0.0.1",
            current_profile_id="p-rs",
            current_endpoint=("127.0.0.1", 13307),
        )
        self.assertEqual(len(rs_topo["proxysql_nodes"]), 1)
        self.assertEqual(rs_topo["proxysql_nodes"][0]["profile_id"], "p-px")
        self.assertEqual(rs_topo["proxysql_nodes"][0]["querypilot_rule_count"], 2)
        self.assertEqual(rs_topo["proxysql_nodes"][0]["hostgroup_id"], 30)
        self.assertEqual(rs_topo["proxysql_nodes"][0]["routing_mode"], "cached_and_mirrored")
        db_ids = {n["profile_id"] for n in rs_topo["upstreams"] if n.get("profile_id")}
        self.assertEqual(db_ids, {"p-pri", "p-rep"})

        # 2. From ProxySQL's perspective: classifies HG 30 as Readyset cached_and_mirrored and links to p-rs!
        topology_links._reset_cache_for_tests()
        px_report = {
            "servers": [
                {"key": "10|mysql-primary|3306", "hostgroup_id": 10, "hostname": "mysql-primary", "port": 3306,
                 "runtime_status": "ONLINE", "weight": 100, "comment": "writer", "hostgroup_roles": ["writer"], "pool": {}},
                {"key": "20|mysql-replica|3306", "hostgroup_id": 20, "hostname": "mysql-replica", "port": 3306,
                 "runtime_status": "ONLINE", "weight": 100, "comment": "reader", "hostgroup_roles": ["reader"], "pool": {}},
                {"key": "30|readyset|3307", "hostgroup_id": 30, "hostname": "readyset", "port": 3307,
                 "runtime_status": "ONLINE", "weight": 100, "comment": "readyset cache", "hostgroup_roles": [], "pool": {}},
            ],
            "query_rules": [
                {"rule_id": 100, "active": True, "destination_hostgroup": 30, "mirror_hostgroup": None,
                 "comment": 'readyset-meta: {"query_id":"q_1111","mode":"cached"}'},
                {"rule_id": 101, "active": True, "destination_hostgroup": 20, "mirror_hostgroup": 30,
                 "comment": 'readyset-meta: {"mode":"mirror"}'},
            ],
        }
        px_topo = topology_links.classify_proxysql_topology(
            px_report, profiles=profiles, open_profile=opener, observer_host="127.0.0.1", current_profile_id="p-px"
        )
        self.assertTrue(px_topo["has_readyset"])
        self.assertEqual(px_topo["querypilot_rule_count"], 2)
        self.assertEqual(len(px_topo["readyset_nodes"]), 1)
        self.assertEqual(px_topo["readyset_nodes"][0]["routing_mode"], "cached_and_mirrored")
        self.assertEqual(px_topo["readyset_nodes"][0]["profile_id"], "p-rs")
        self.assertEqual(px_topo["readyset_nodes"][0]["cache_count"], 5)
        self.assertEqual(px_topo["readyset_nodes"][0]["hostgroup_roles"], [])

        # The source is deliberately outside the replica's consent group.
        profiles[2]["group"] = "sources"

        # 3. From MySQL Replica's perspective: discovers both ProxySQL and Readyset WITHOUT opening p-pri!
        topology_links._reset_cache_for_tests()
        opened_from_db = []

        def tracking_opener(p):
            opened_from_db.append(p["id"])
            return conns[p["id"]]

        tiers = topology_links.discover_database_tiers(
            conns["p-rep"],
            {"profile_host": "127.0.0.1", "profile_port": 13308, "hostname": "mysql-replica", "port": 3306, "server_uuid": "bbbbbbbb-0000-4000-8000-000000000002"},
            peer_endpoints=[{"host": "mysql-primary", "port": 3306, "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001"}],
            profiles=profiles,
            open_profile=tracking_opener,
            observer_host="127.0.0.1",
            current_profile_id="p-rep",
        )
        self.assertNotIn("p-pri", opened_from_db, "known MySQL source is not probed as a proxy/cache tier")
        self.assertEqual([r["profile_id"] for r in tiers["readyset"]], ["p-rs"])
        self.assertEqual([x["profile_id"] for x in tiers["proxysql"]], ["p-px"])

    def test_galera_and_innodb_cluster_downstream_of_readyset(self):
        profiles = [
            {"id": "p-galera", "name": "Galera Node 1", "host": "127.0.0.1", "port": 13316, "remember_password": True, "group": "lab"},
        ]
        galera_conn = FakeProbeConn(
            "database",
            version="11.4.13-MariaDB",
            version_comment="mariadb.org binary distribution",
            hostname="galera-1",
            wsrep=True,
            cluster_name="shop_galera",
            wsrep_members=[
                ["u-1", "g1", "galera-1:3306"],
                ["u-2", "g2", "galera-2:3306"],
                ["u-3", "g3", "galera-3:3306"],
            ],
        )
        topo = topology_links.build_readyset_topology(
            {"Status": "Online", "Replication Status": "Running", "CDC Server": "galera-1:3306"},
            [{"host": "galera-1", "port": 3306, "purpose": "cdc, query", "active_cdc": True, "health": "up", "connections": 2}],
            [],
            "adapter",
            "stable-250605",
            profiles=profiles + [{"id": "current", "group": "lab"}],
            current_profile_id="current",
            open_profile=lambda p: galera_conn,
            observer_host="127.0.0.1",
        )
        self.assertEqual(topo["cluster"]["kind"], "galera")
        self.assertEqual(topo["cluster"]["name"], "shop_galera")
        self.assertGreaterEqual(len(topo["upstreams"]) + len(topo["database_peers"]), 3)

    def test_loopback_ssh_isolation_and_secret_redaction_on_probe_failure(self):
        # A saved profile over an SSH tunnel to 127.0.0.1:3306 must never match local 127.0.0.1:3306.
        ssh_profile = {
            "id": "p-ssh", "name": "Remote Tunnel", "host": "127.0.0.1", "port": 3306,
            "ssh_host": "bastion.example.com", "remember_password": True, "group": "lab",
        }
        db_conn = FakeProbeConn("database", hostname="remote-db", port=3306)
        probed, _ = topology_links.probe_saved_profiles([ssh_profile], lambda p: db_conn,
            skip_profile_id="current", current={"id": "current", "group": "lab"})
        match, ev = topology_links.match_database_endpoint("127.0.0.1", 3306, probed, observer_host="127.0.0.1")
        self.assertIsNone(match)
        self.assertIsNone(ev)

        # Password and URL credentials in failing probe error are redacted.
        topology_links._reset_cache_for_tests()

        class FailingConn(object):
            password = "super-secret-probe-pw"
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            @evidence_options
            def run(self, sql, extra_flags=None, timeout=None):
                raise ConnectorError("Failed using super-secret-probe-pw on mysql://u:url-pw@db:3306/s")

        bad_profile = {"id": "p-bad", "name": "Broken RS", "host": "127.0.0.1", "port": 3307, "remember_password": True, "group": "lab"}
        _, notes = topology_links.probe_saved_profiles([bad_profile], lambda p: FailingConn(),
            skip_profile_id="current", current={"id": "current", "group": "lab"})
        joined = "\n".join(notes)
        self.assertNotIn("super-secret-probe-pw", joined)
        self.assertNotIn("url-pw", joined)
        self.assertIn("could not be read: the connection could not be read.", joined)
        self.assertNotIn("mysql://", joined)

    def test_classify_proxysql_topology_with_real_proxysql_nested_shape(self):
        # proxysql.read_status nests comment/weight under settings/config,
        # lowercase pool keys, and mirror_hostgroup under rule["fields"].
        px_report = {
            "servers": [
                {
                    "key": "rt|10|mysql-primary|3306",
                    "hostgroup_id": 10,
                    "hostname": "mysql-primary",
                    "port": 3306,
                    "runtime_status": "ONLINE",
                    "hostgroup_roles": ["Replication writer"],
                    "settings": {"weight": 1000, "comment": "primary"},
                    "config": {"weight": 1000, "comment": "primary"},
                    "pool": {"queries": 420, "conn_used": 2, "conn_free": 6, "latency_us": 350},
                },
                {
                    "key": "rt|30|readyset|3307",
                    "hostgroup_id": 30,
                    "hostname": "readyset",
                    "port": 3307,
                    "runtime_status": "ONLINE",
                    # A runtime ONLINE row in a monitor's offline hostgroup:
                    # the role must reach the Readyset node so the topology
                    # does not treat it as serving traffic (CX-M18).
                    "hostgroup_roles": ["offline"],
                    "settings": {"weight": 1000, "comment": "readyset cache"},
                    "config": {"weight": 1000, "comment": "readyset cache"},
                    "pool": {"queries": 910, "conn_used": 1, "conn_free": 7, "latency_us": 120},
                },
            ],
            "query_rules": [
                {
                    "rule_id": 10,
                    "active": True,
                    "destination_hostgroup": 30,
                    "comment": 'readyset-meta: {"query_id":"q_abc","mode":"cached"}',
                    "fields": {"mirror_hostgroup": None},
                },
                {
                    "rule_id": 11,
                    "active": True,
                    "destination_hostgroup": 10,
                    "comment": "mirror traffic",
                    "fields": {"mirror_hostgroup": 30},
                },
            ],
        }
        topo = topology_links.classify_proxysql_topology(px_report, profiles=[], open_profile=None)
        self.assertTrue(topo["has_readyset"])
        self.assertEqual(topo["querypilot_rule_count"], 1)
        self.assertEqual(len(topo["readyset_nodes"]), 1)
        rs = topo["readyset_nodes"][0]
        self.assertEqual(rs["routing_mode"], "cached_and_mirrored")
        self.assertEqual(rs["hostgroup_roles"], ["offline"])
        self.assertEqual(rs["queries"], 910)
        self.assertEqual(rs["conn_used"], 1)
        self.assertEqual(rs["latency_us"], 120)
        self.assertEqual(topo["database_nodes"][0]["queries"], 420)
        self.assertEqual(topo["database_nodes"][0]["weight"], 1000)

    def test_adapter_plus_admin_profiles_unsaved_replica_and_binlog_follower_filter(self):
        # Version parser handles both 2-column (name, value) and 1-column shapes.
        self.assertEqual(
            topology_links.parse_readyset_version([
                {"name": "release version", "value": "stable-261022"},
                {"name": "commit_id", "value": "6d2adde9b0"},
            ]),
            "stable-261022",
        )
        self.assertEqual(
            topology_links.parse_readyset_version([{"version": "stable-250605"}]),
            "stable-250605",
        )

        profiles = [
            {"id": "p-px", "name": "rs-proxysql", "host": "127.0.0.1", "port": 34532, "remember_password": True, "group": "lab"},
            {"id": "p-rs", "name": "rs-adapter", "host": "127.0.0.1", "port": 34507, "database": "shop", "remember_password": True, "group": "lab"},
            {"id": "p-rs-admin", "name": "rs-admin", "host": "127.0.0.1", "port": 34536, "remember_password": True, "group": "lab"},
            {"id": "p-pri", "name": "rs-primary", "host": "127.0.0.1", "port": 34505, "remember_password": True, "group": "lab"},
            {"id": "p-rep-db", "name": "rs-replica", "host": "127.0.0.1", "port": 34506, "remember_password": True, "group": "lab"},
        ]
        rs_upstreams = [
            {"host": "mf-rs-primary", "port": "3306", "database": "shop", "user": "rs", "weight": "100",
             "purpose": "cdc, query", "active_cdc": "true", "health": "healthy", "connections": "2"},
        ]
        conns = {
            "p-px": FakeProbeConn(
                "proxysql",
                servers=[
                    {"hostgroup_id": "10", "hostname": "mf-rs-primary", "port": "3306", "status": "ONLINE", "weight": "100", "comment": "writer"},
                    {"hostgroup_id": "12", "hostname": "mf-rs-replica-unsaved", "port": "3306", "status": "ONLINE", "weight": "100", "comment": "reader"},
                    {"hostgroup_id": "20", "hostname": "mf-rs-readyset", "port": "3307", "status": "ONLINE", "weight": "100", "comment": "Readyset cache"},
                ],
                rules=[
                    {"rule_id": "100", "active": "1", "destination_hostgroup": "20", "mirror_hostgroup": None,
                     "comment": 'readyset-meta: {"query_id":"q_1111","mode":"cached"}'},
                ],
            ),
            "p-rs": FakeProbeConn("readyset", version="stable-261022", upstreams=rs_upstreams, caches=3, admin=False),
            "p-rs-admin": FakeProbeConn("readyset", version="stable-261022", upstreams=rs_upstreams, caches=3, admin=True),
            "p-pri": FakeProbeConn(
                "database", hostname="mf-rs-primary", uuid="aaaaaaaa-0000-4000-8000-000000000001", server_id=1, read_only=False,
                replicas=[
                    {"Host": "mf-rs-replica-unsaved", "Port": "3306", "Replica_UUID": "bbbbbbbb-0000-4000-8000-000000000002", "Server_id": "2"},
                    {"Host": "mf-rs-readyset", "Port": "3307", "Replica_UUID": "cccccccc-0000-4000-8000-000000000003", "Server_id": "999"},
                ],
            ),
            "p-rep-db": FakeProbeConn(
                "database", hostname="mf-rs-unrelated-replica", uuid="dddd-4444", server_id=4, read_only=True,
            ),
        }
        opener = lambda p: conns[p["id"]]

        # 1. ProxySQL resolves Readyset to SQL adapter profile p-rs and keeps unsaved MySQL replica in database_nodes.
        px_report = {
            "servers": [
                {"key": "10|mf-rs-primary|3306", "hostgroup_id": 10, "hostname": "mf-rs-primary", "port": 3306,
                 "runtime_status": "ONLINE", "weight": 100, "comment": "writer", "hostgroup_roles": ["writer"], "pool": {}},
                {"key": "12|mf-rs-replica-unsaved|3306", "hostgroup_id": 12, "hostname": "mf-rs-replica-unsaved", "port": 3306,
                 "runtime_status": "ONLINE", "weight": 100, "comment": "reader", "hostgroup_roles": ["reader"], "pool": {}},
                {"key": "20|mf-rs-readyset|3307", "hostgroup_id": 20, "hostname": "mf-rs-readyset", "port": 3307,
                 "runtime_status": "ONLINE", "weight": 100, "comment": "Readyset cache", "hostgroup_roles": [], "pool": {}},
            ],
            "query_rules": [
                {"rule_id": 100, "active": True, "destination_hostgroup": 20, "mirror_hostgroup": None,
                 "comment": 'readyset-meta: {"query_id":"q_1111","mode":"cached"}'},
            ],
        }
        px_topo = topology_links.classify_proxysql_topology(
            px_report, profiles=profiles, open_profile=opener, observer_host="127.0.0.1", current_profile_id="p-px"
        )
        self.assertEqual([n["profile_id"] for n in px_topo["readyset_nodes"]], ["p-rs"])
        self.assertEqual(px_topo["readyset_nodes"][0]["version"], "stable-261022")
        self.assertEqual({n["host"] for n in px_topo["database_nodes"]}, {"mf-rs-primary", "mf-rs-replica-unsaved"})

        profiles[-1]["group"] = "another-topology"
        # 2. Replication / Cluster tier discovery collapses p-rs + p-rs-admin for the same deployment into p-rs
        # and does not probe rs-replica.
        topology_links._reset_cache_for_tests()
        probed_ids = []
        def tracking_opener(p):
            probed_ids.append(p["id"])
            return conns[p["id"]]
        tiers = topology_links.discover_database_tiers(
            conns["p-pri"],
            {"profile_host": "127.0.0.1", "profile_port": 34505, "hostname": "mf-rs-primary", "port": 3306, "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001"},
            profiles=profiles,
            open_profile=tracking_opener,
            observer_host="127.0.0.1",
            current_profile_id="p-pri",
        )
        self.assertNotIn("p-rep-db", probed_ids)
        self.assertEqual([r["profile_id"] for r in tiers["readyset"]], ["p-rs"])
        self.assertEqual([x["profile_id"] for x in tiers["proxysql"]], ["p-px"])

        # Replica whose Readyset connects only to its primary (peer_endpoints uses "host") still discovers p-rs!
        profiles[-1]["group"] = "lab"
        rep_tiers = topology_links.discover_database_tiers(
            conns["p-rep-db"],
            {"profile_host": "127.0.0.1", "profile_port": 34506, "hostname": "mf-rs-replica-unsaved", "port": 3306, "server_uuid": "bbbbbbbb-0000-4000-8000-000000000002"},
            peer_endpoints=[{"host": "mf-rs-primary", "port": 3306, "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001"}],
            profiles=profiles,
            open_profile=opener,
            observer_host="127.0.0.1",
            current_profile_id="p-rep-db",
        )
        self.assertEqual([r["profile_id"] for r in rep_tiers["readyset"]], ["p-rs"])
        self.assertEqual([x["profile_id"] for x in rep_tiers["proxysql"]], ["p-px"])

        # 3. Readyset topology sees ProxySQL upstream and filters its own 3307 binlog follower out of database_peers.
        topology_links._reset_cache_for_tests()
        rs_topo = topology_links.build_readyset_topology(
            {"Status": "Online", "Replication Status": "Running", "CDC Server": "mf-rs-primary:3306"},
            [{"host": "mf-rs-primary", "port": 3306, "purpose": "cdc, query", "active_cdc": True, "health": "up", "connections": 2}],
            [],
            "adapter",
            "stable-261022",
            profiles=profiles,
            open_profile=opener,
            observer_host="127.0.0.1",
            current_profile_id="p-rs",
            current_endpoint=("127.0.0.1", 34507),
        )
        self.assertEqual([p["profile_id"] for p in rs_topo["proxysql_nodes"]], ["p-px"])
        self.assertEqual([p["host"] for p in rs_topo["database_peers"]], ["mf-rs-replica-unsaved"])

        # 4. An unrelated ProxySQL with a "readyset" comment on another stack's backend must not attach here.
        topology_links._reset_cache_for_tests()
        unrelated_px = {"id": "p-px-other", "name": "Other ProxySQL", "host": "10.99.0.10", "port": 6032, "remember_password": True, "group": "lab"}
        other_conns = dict(conns)
        other_conns["p-px-other"] = FakeProbeConn(
            "proxysql",
            servers=[
                {"hostgroup_id": "10", "hostname": "other-db", "port": "3306", "status": "ONLINE", "weight": "100", "comment": "writer"},
                {"hostgroup_id": "30", "hostname": "other-readyset", "port": "3307", "status": "ONLINE", "weight": "100", "comment": "readyset cache"},
            ],
            rules=[],
        )
        scoped_tiers = topology_links.discover_database_tiers(
            other_conns["p-pri"],
            {"profile_host": "127.0.0.1", "profile_port": 34505, "hostname": "mf-rs-primary", "port": 3306, "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001"},
            profiles=profiles + [unrelated_px],
            open_profile=lambda p: other_conns[p["id"]],
            observer_host="127.0.0.1",
            current_profile_id="p-pri",
        )
        self.assertEqual([x["profile_id"] for x in scoped_tiers["proxysql"]], ["p-px"])
    def test_readyset_probe_role_uses_evidence_and_preserves_other_outputs(self):
        # Both listeners route SHOW DATABASES to DataFusion with readyset
        # selected (backend.rs:1494-1548), so only a no-database probe can
        # distinguish them. Port 6036 itself is never evidence.
        cases = [
            (3307, "readyset", False, None, "adapter"),
            (6036, "readyset", False, None, "adapter"),
            (13307, "readyset", True, None, "admin"),
        ]
        for database in (None, "readyset"):
            for port in (3307, 6036):
                cases.extend([
                    (port, database, False, "query timed out", None),
                    (port, database, False, "ERROR 2013 (HY000): Lost connection", None),
                    (port, database, False, "ERROR 1046 (3D000): No database selected", "adapter"),
                    (port, database, False, "ERROR 1146 (42S02): Table does not exist", "adapter"),
                ])
        for port, database, admin, error, role in cases:
            with self.subTest(port=port, database=database, admin=admin, error=error):
                profile = {"id": "p-rs", "name": "Readyset", "host": "127.0.0.1",
                           "port": port, "database": database}
                upstreams = [{"host": "mysql-primary", "port": "3306", "purpose": "cdc"}]
                conn = FakeProbeConn("readyset", database=database, admin=admin, probe_error=error,
                                     upstreams=upstreams, caches=3)
                result = topology_links._probe_connection(conn, profile)
                self.assertEqual(result["port_role"], role)
                self.assertEqual(conn.database, database)
                probes = [(sql, db, timeout) for sql, db, timeout in conn.calls
                          if sql == "SELECT 1 FROM replication_status LIMIT 0"]
                self.assertEqual(probes, [("SELECT 1 FROM replication_status LIMIT 0", None,
                                           topology_links.QUERY_TIMEOUT_S)])
                self.assertFalse(any(sql == "SHOW DATABASES" for sql, _, _ in conn.calls))
                self.assertEqual(result["kind"], "readyset")
                self.assertEqual(result["version"], "stable-250605")
                self.assertEqual(result["status_text"], "Online")
                self.assertEqual(result["replication_status"], "Running")
                self.assertEqual(result["cache_count"], 3)
                self.assertEqual(result["upstreams"], upstreams)

    def test_unknown_readyset_role_never_suppresses_admin_tier(self):
        profiles = [
            {"id": "current", "group": "lab"},
            {"id": "rs-admin", "name": "Readyset admin", "host": "127.0.0.1", "port": 6036,
             "remember_password": True, "group": "lab"},
            {"id": "rs-other", "name": "Readyset other", "host": "127.0.0.1", "port": 3307,
             "remember_password": True, "group": "lab"},
        ]
        for error, expected in (("query timed out", ["rs-admin", "rs-other"]), (None, ["rs-other"])):
            with self.subTest(error=error):
                topology_links._reset_cache_for_tests()
                conns = {
                    "rs-admin": FakeProbeConn("readyset", admin=True),
                    "rs-other": FakeProbeConn("readyset", probe_error=error),
                }
                tiers = topology_links.discover_database_tiers(
                    FakeProbeConn("database"),
                    {"profile_host": "127.0.0.1", "profile_port": 13306,
                     "hostname": "mysql-primary", "port": 3306},
                    profiles=profiles, open_profile=lambda p: conns[p["id"]],
                    observer_host="127.0.0.1", current_profile_id="current")
                self.assertEqual([node["profile_id"] for node in tiers["readyset"]], expected)

    def test_proxysql_duplicate_readyset_matches_require_proven_adapter(self):
        # Exercise both endpoint and upstream-match tie breakers: an unknown
        # role is neither a proven adapter nor a reason to discard the admin.
        for direct in (True, False):
            for error, expected in (("query timed out", None), (None, "rs-other")):
                with self.subTest(direct=direct, error=error):
                    topology_links._reset_cache_for_tests()
                    profiles = [
                        {"id": "current", "group": "lab"},
                        {"id": "db", "name": "MySQL", "host": "mysql-primary", "port": 3306,
                         "remember_password": True, "group": "lab"},
                    ] + [{"id": pid, "name": "Readyset " + pid, "host": "readyset-saved", "port": 3307,
                          "remember_password": True, "group": "lab"} for pid in ("rs-admin", "rs-other")]
                    conns = {"db": FakeProbeConn("database"),
                             "rs-admin": FakeProbeConn("readyset", admin=True),
                             "rs-other": FakeProbeConn("readyset", probe_error=error)}
                    report = {"servers": [
                        {"hostgroup_id": 10, "hostname": "mysql-primary", "port": 3306,
                         "runtime_status": "ONLINE"},
                        {"hostgroup_id": 20, "hostname": "readyset-saved" if direct else "readyset-routed",
                         "port": 3307, "runtime_status": "ONLINE", "comment": "readyset cache"},
                    ]}
                    topology = topology_links.classify_proxysql_topology(
                        report, profiles=profiles, open_profile=lambda p: conns[p["id"]],
                        current_profile_id="current")
                    self.assertEqual(len(topology["readyset_nodes"]), 1)
                    node = topology["readyset_nodes"][0]
                    self.assertEqual(node["profile_id"], expected)
                    self.assertEqual(node["verified"], expected is not None)

    def test_probe_connection_unreported_status_is_none_never_online(self):
        # A probe whose SHOW READYSET STATUS fails reports no Status: an
        # unreported state is None, never a default "Online" (S3).
        profile = {"id": "p-rs", "name": "Readyset", "host": "127.0.0.1", "port": 13307}
        data = topology_links._probe_connection(FakeProbeConn("readyset", no_status=True), profile)
        self.assertIsNone(data["status_text"])
        self.assertIsNone(data["replication_status"])

        # Through probe_saved_profiles into tier discovery, the tier status stays None.
        probed, _ = topology_links.probe_saved_profiles(
            [dict(profile, remember_password=True, group="lab")],
            lambda p: FakeProbeConn("readyset", no_status=True),
            skip_profile_id="current", current={"id": "current", "group": "lab"})
        self.assertEqual(len(probed), 1)
        self.assertIsNone(probed[0]["status_text"])
        topology_links._reset_cache_for_tests()
        tiers = topology_links.discover_database_tiers(
            FakeProbeConn("database", hostname="mysql-primary", uuid="aaaaaaaa-0000-4000-8000-000000000001"),
            {"profile_host": "127.0.0.1", "profile_port": 13306, "hostname": "mysql-primary",
             "port": 3306, "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001"},
            profiles=[dict(profile, remember_password=True, group="lab"),
                      {"id": "current", "group": "lab"}],
            open_profile=lambda p: FakeProbeConn(
                "readyset", no_status=True,
                upstreams=[{"host": "mysql-primary", "port": "3306", "database": "shop", "user": "rs",
                            "weight": "100", "purpose": "cdc", "active_cdc": "true", "health": "up",
                            "connections": "2"}]),
            observer_host="127.0.0.1",
            current_profile_id="current",
        )
        self.assertEqual(len(tiers["readyset"]), 1)
        self.assertIsNone(tiers["readyset"][0]["status"])

        # A reported status still comes through verbatim.
        ok = topology_links._probe_connection(
            FakeProbeConn("readyset", status="Snapshot In Progress"), profile)
        self.assertEqual(ok["status_text"], "Snapshot In Progress")

    def test_cdc_fallback_health_stays_unread_without_host_evidence(self):
        # With no upstream_servers rows, the CDC Server fallback host gets no
        # health: Database Connection is an aggregate any proxy upstream can
        # satisfy, not evidence about the CDC host itself.
        topo = topology_links.build_readyset_topology(
            {"Status": "Online", "Replication Status": "Running",
             "Database Connection": "Connected", "CDC Server": "mysql-primary:3306"},
            [],
            [],
            "adapter",
            "stable-250605",
            profiles=[{"id": "current", "group": "lab"}],
            open_profile=None,
            current_profile_id="current",
        )
        self.assertEqual(len(topo["upstreams"]), 1)
        fallback = topo["upstreams"][0]
        self.assertEqual(fallback["host"], "mysql-primary")
        self.assertIsNone(fallback["health"])
        self.assertTrue(fallback["active_cdc"])
        self.assertTrue(fallback["is_cdc"])

        topo_down = topology_links.build_readyset_topology(
            {"Status": "Online", "Database Connection": "Unreachable", "CDC Server": "mysql-primary:3306"},
            [], [], "adapter", "stable-250605",
            profiles=[{"id": "current", "group": "lab"}],
            open_profile=None, current_profile_id="current")
        self.assertIsNone(topo_down["upstreams"][0]["health"])

    def test_active_cdc_null_is_preserved_through_both_topologies(self):
        # Readyset returns a null active_cdc when its controller cannot answer;
        # null must reach both topology representations, never become false.
        topo = topology_links.build_readyset_topology(
            {"Status": "Online", "Replication Status": "Running", "CDC Server": "mysql-primary:3306"},
            [{"host": "mysql-primary", "port": 3306, "purpose": "cdc, query",
              "active_cdc": None, "health": "up", "connections": 2}],
            [], "adapter", "stable-250605",
            profiles=[{"id": "current", "group": "lab"}],
            open_profile=None, current_profile_id="current")
        self.assertIsNone(topo["upstreams"][0]["active_cdc"])
        self.assertTrue(topo["upstreams"][0]["is_cdc"])

        profiles = [{"id": "p-rs", "name": "Readyset", "host": "127.0.0.1", "port": 3307,
                     "remember_password": True, "group": "lab"},
                    {"id": "current", "group": "lab"}]
        rs_conn = FakeProbeConn(
            "readyset",
            upstreams=[{"host": "mysql-primary", "port": "3306", "database": "shop", "user": "rs",
                        "weight": "100", "purpose": "cdc, query", "active_cdc": None,
                        "health": "up", "connections": "2"}],
        )
        px_report = {
            "servers": [
                {"key": "30|127.0.0.1|3307", "hostgroup_id": 30, "hostname": "127.0.0.1", "port": 3307,
                 "runtime_status": "ONLINE", "weight": 100, "comment": "readyset cache",
                 "hostgroup_roles": [], "pool": {}},
            ],
            "query_rules": [],
        }
        px_topo = topology_links.classify_proxysql_topology(
            px_report, profiles=profiles, open_profile=lambda p: rs_conn,
            observer_host="127.0.0.1", current_profile_id="current")
        self.assertEqual(len(px_topo["readyset_nodes"]), 1)
        self.assertIsNone(px_topo["readyset_nodes"][0]["upstreams"][0]["active_cdc"])

    def test_proxysql_config_only_status_is_not_runtime_health(self):
        # A row read only from main.mysql_servers keeps its runtime status null.
        px_report = {
            "servers": [
                {"key": "cfg|10|mysql-primary|3306", "hostgroup_id": 10, "hostname": "mysql-primary",
                 "port": 3306, "runtime_status": None, "status_detail": "configuration only",
                 "config": {"hostgroup_id": 10, "hostname": "mysql-primary", "port": 3306,
                            "status": "ONLINE", "weight": 100},
                 "settings": {}, "pool": None, "hostgroup_roles": ["writer"]},
            ],
            "query_rules": [],
        }
        topo = topology_links.classify_proxysql_topology(px_report, profiles=[], open_profile=None)
        node = topo["database_nodes"][0]
        self.assertIsNone(node["status"])
        self.assertEqual(node["status_source"], "config")
        self.assertEqual(node["configured_status"], "ONLINE")

        # A runtime row keeps its status and is marked runtime.
        rt_report = {
            "servers": [
                {"key": "rt|10|mysql-primary|3306", "hostgroup_id": 10, "hostname": "mysql-primary",
                 "port": 3306, "runtime_status": "SHUNNED", "config": {"status": "ONLINE"},
                 "settings": {}, "pool": {}, "hostgroup_roles": []},
            ],
            "query_rules": [],
        }
        rt_node = topology_links.classify_proxysql_topology(rt_report, profiles=[], open_profile=None)["database_nodes"][0]
        self.assertEqual(rt_node["status"], "SHUNNED")
        self.assertEqual(rt_node["status_source"], "runtime")

    def test_proxysql_probe_config_fallback_marks_backend_status_unread(self):
        # When the topology probe can only read mysql_servers (configuration),
        # the Readyset topology's ProxySQL backend status stays null.
        profiles = [
            {"id": "p-px", "name": "ProxySQL Admin", "host": "127.0.0.1", "port": 16032,
             "remember_password": True, "group": "lab"},
            {"id": "p-pri", "name": "MySQL Primary", "host": "127.0.0.1", "port": 13306,
             "remember_password": True, "group": "lab"},
            {"id": "current", "group": "lab"},
        ]
        conns = {
            "p-px": FakeProbeConn(
                "proxysql", no_runtime=True,
                servers=[
                    {"hostgroup_id": "30", "hostname": "127.0.0.1", "port": "3307", "status": "ONLINE",
                     "weight": "100", "comment": "readyset cache"},
                    {"hostgroup_id": "10", "hostname": "mysql-primary", "port": "3306", "status": "ONLINE",
                     "weight": "100", "comment": "writer"},
                ],
                rules=[{"rule_id": "100", "active": "1", "destination_hostgroup": "30",
                        "mirror_hostgroup": None, "comment": 'readyset-meta: {"mode":"cached"}'}],
            ),
            "p-pri": FakeProbeConn("database", hostname="mysql-primary", uuid="aaaaaaaa-0000-4000-8000-000000000001"),
        }
        topo = topology_links.build_readyset_topology(
            {"Status": "Online", "Replication Status": "Running", "CDC Server": "mysql-primary:3306"},
            [{"host": "mysql-primary", "port": 3306, "purpose": "cdc, query",
              "active_cdc": True, "health": "up", "connections": 2}],
            [], "adapter", "stable-250605",
            profiles=profiles,
            open_profile=lambda p: conns[p["id"]],
            observer_host="127.0.0.1",
            current_profile_id="current",
            current_endpoint=("127.0.0.1", 3307),
        )
        self.assertEqual(len(topo["proxysql_nodes"]), 1)
        self.assertIsNone(topo["proxysql_nodes"][0]["backend_status"])
        self.assertEqual(topo["proxysql_nodes"][0]["status_source"], "config")

        # The runtime table gives a real runtime status.
        topology_links._reset_cache_for_tests()
        conns["p-px"] = FakeProbeConn(
            "proxysql",
            servers=[
                {"hostgroup_id": "30", "hostname": "127.0.0.1", "port": "3307", "status": "ONLINE",
                 "weight": "100", "comment": "readyset cache"},
                {"hostgroup_id": "10", "hostname": "mysql-primary", "port": "3306", "status": "ONLINE",
                 "weight": "100", "comment": "writer"},
            ],
            rules=[{"rule_id": "100", "active": "1", "destination_hostgroup": "30",
                    "mirror_hostgroup": None, "comment": 'readyset-meta: {"mode":"cached"}'}],
        )
        topo_rt = topology_links.build_readyset_topology(
            {"Status": "Online", "Replication Status": "Running", "CDC Server": "mysql-primary:3306"},
            [{"host": "mysql-primary", "port": 3306, "purpose": "cdc, query",
              "active_cdc": True, "health": "up", "connections": 2}],
            [], "adapter", "stable-250605",
            profiles=profiles,
            open_profile=lambda p: conns[p["id"]],
            observer_host="127.0.0.1",
            current_profile_id="current",
            current_endpoint=("127.0.0.1", 3307),
        )
        self.assertEqual(topo_rt["proxysql_nodes"][0]["backend_status"], "ONLINE")
        self.assertEqual(topo_rt["proxysql_nodes"][0]["status_source"], "runtime")

    def test_readyset_tier_carries_problem_signals(self):
        # topology_tiers.readyset[] copies Database Connection and a boolean
        # replication_error so the tiers can draw problems Status never shows.
        profile = {"id": "p-rs", "name": "Readyset", "host": "127.0.0.1", "port": 13307}
        data = topology_links._probe_connection(
            FakeProbeConn("readyset", db_connection="Unreachable",
                          last_replicator_error="binlog connection lost"), profile)
        self.assertEqual(data["database_connection"], "Unreachable")
        self.assertTrue(data["replication_error"])

        probed, _ = topology_links.probe_saved_profiles(
            [dict(profile, remember_password=True, group="lab")],
            lambda p: FakeProbeConn("readyset", db_connection="Unreachable",
                                    last_replicator_error="binlog connection lost"),
            skip_profile_id="current", current={"id": "current", "group": "lab"})
        self.assertTrue(probed[0]["replication_error"])

        topology_links._reset_cache_for_tests()
        tiers = topology_links.discover_database_tiers(
            FakeProbeConn("database", hostname="mysql-primary", uuid="aaaaaaaa-0000-4000-8000-000000000001"),
            {"profile_host": "127.0.0.1", "profile_port": 13306, "hostname": "mysql-primary",
             "port": 3306, "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001"},
            profiles=[dict(profile, remember_password=True, group="lab"),
                      {"id": "current", "group": "lab"}],
            open_profile=lambda p: FakeProbeConn(
                "readyset", db_connection="Unreachable", last_replicator_error="binlog connection lost",
                upstreams=[{"host": "mysql-primary", "port": "3306", "database": "shop", "user": "rs",
                            "weight": "100", "purpose": "cdc", "active_cdc": "true", "health": "up",
                            "connections": "2"}]),
            observer_host="127.0.0.1",
            current_profile_id="current",
        )
        self.assertEqual(len(tiers["readyset"]), 1)
        tier = tiers["readyset"][0]
        self.assertEqual(tier["database_connection"], "Unreachable")
        self.assertTrue(tier["replication_error"])

        # A healthy Readyset reports Connected and no replication error.
        topology_links._reset_cache_for_tests()
        ok_tiers = topology_links.discover_database_tiers(
            FakeProbeConn("database", hostname="mysql-primary", uuid="aaaaaaaa-0000-4000-8000-000000000001"),
            {"profile_host": "127.0.0.1", "profile_port": 13306, "hostname": "mysql-primary",
             "port": 3306, "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001"},
            profiles=[dict(profile, remember_password=True, group="lab"),
                      {"id": "current", "group": "lab"}],
            open_profile=lambda p: FakeProbeConn(
                "readyset",
                upstreams=[{"host": "mysql-primary", "port": "3306", "database": "shop", "user": "rs",
                            "weight": "100", "purpose": "cdc", "active_cdc": "true", "health": "up",
                            "connections": "2"}]),
            observer_host="127.0.0.1",
            current_profile_id="current",
        )
        self.assertEqual(ok_tiers["readyset"][0]["database_connection"], "Connected")
        self.assertFalse(ok_tiers["readyset"][0]["replication_error"])

    def test_channel_source_contrary_uuid_blocks_address_attachment(self):
        uuid_primary = "aaaaaaaa-0000-4000-8000-000000000001"
        uuid_replica = "bbbbbbbb-0000-4000-8000-000000000002"
        uuid_other = "cccccccc-0000-4000-8000-000000000003"
        profiles = [
            {"id": "p-pri", "name": "MySQL Primary", "host": "127.0.0.1", "port": 13306,
             "remember_password": True, "group": "lab"},
            {"id": "p-rep", "name": "MySQL Replica", "host": "127.0.0.1", "port": 13308,
             "remember_password": True, "group": "lab"},
            {"id": "current", "group": "lab"},
        ]

        def run_case(source_uuid):
            topology_links._reset_cache_for_tests()
            channel = {
                "Channel_Name": "", "Source_Host": "mysql-primary", "Source_Port": "3306",
                "Replica_IO_Running": "Yes", "Replica_SQL_Running": "Yes", "Seconds_Behind_Source": "0",
            }
            if source_uuid is not None:
                channel["Source_UUID"] = source_uuid
            conns = {
                "p-pri": FakeProbeConn("database", hostname="mysql-primary", uuid=uuid_primary, server_id=1),
                "p-rep": FakeProbeConn("database", hostname="mysql-replica", uuid=uuid_replica, server_id=2,
                                       read_only=True, channels=[channel]),
            }
            return topology_links.build_readyset_topology(
                {"Status": "Online", "Replication Status": "Running", "CDC Server": "mysql-primary:3306"},
                [{"host": "mysql-primary", "port": 3306, "purpose": "cdc, query",
                  "active_cdc": True, "health": "up", "connections": 2}],
                [], "adapter", "stable-261022",
                profiles=profiles, open_profile=lambda p: conns[p["id"]],
                observer_host="127.0.0.1", current_profile_id="current",
                current_endpoint=("127.0.0.1", 3307),
            )

        # Contrary source UUID at the same address must never attach the replica.
        contrary = run_case(uuid_other)
        self.assertEqual(contrary["database_peers"], [])

        # Matching source UUID attaches the replica with identity evidence.
        matched = run_case(uuid_primary)
        self.assertEqual(len(matched["database_peers"]), 1)
        self.assertEqual(matched["database_peers"][0]["profile_id"], "p-rep")
        self.assertEqual(matched["database_peers"][0]["evidence"], "server_uuid")

        # Absent source UUID still falls back to address matching.
        no_uuid = run_case(None)
        self.assertEqual(len(no_uuid["database_peers"]), 1)
        self.assertEqual(no_uuid["database_peers"][0]["profile_id"], "p-rep")
        self.assertEqual(no_uuid["database_peers"][0]["evidence"], "channel_source")

    def test_malformed_uuids_are_neither_identity_nor_contradiction(self):
        valid = "aaaaaaaa-0000-4000-8000-000000000001"
        for invalid in ("not-a-uuid", "aaaa-1111", "42", "planted-password\u202e",
                        valid + " extra", valid[:-1], "00000000-0000-0000-0000-000000000000"):
            for reported, candidate in ((invalid, valid), (valid, invalid), (invalid, invalid)):
                with self.subTest(reported=reported, candidate=candidate):
                    db = {"kind": "database", "profile_host": "db.example", "profile_port": 3306,
                          "hostname": "db.internal", "port": 3306, "server_uuid": candidate}
                    self.assertIsNone(topology_links._uuid_key(invalid))
                    # Equal malformed values cannot verify an unrelated endpoint.
                    self.assertEqual(topology_links.match_database_endpoint(
                        "elsewhere.example", 3306, [db], uuid=reported), (None, None))
                    # Nor can malformed values veto independent address evidence.
                    self.assertEqual(topology_links.match_database_endpoint(
                        "db.example", 3306, [db], uuid=reported), (db, "endpoint"))
                    self.assertEqual(topology_links.match_database_endpoint(
                        "db.internal", 3306, [db], uuid=reported), (db, "hostname_port"))
                    self.assertTrue(topology_links._database_matches_target(
                        db, "db.internal", 3306, target_uuid=reported))
        self.assertEqual(topology_links._uuid_key(valid.upper()), valid)

    def test_match_database_endpoint_and_peers_reject_contrary_uuid(self):
        uuid_a = "aaaaaaaa-0000-4000-8000-000000000001"
        uuid_b = "bbbbbbbb-0000-4000-8000-000000000002"
        uuid_c = "cccccccc-0000-4000-8000-000000000003"
        gcomm_a = "11111111-0000-4000-8000-000000000001"
        gcomm_b = "22222222-0000-4000-8000-000000000002"
        gcomm_c = "33333333-0000-4000-8000-000000000003"
        probed = [{
            "kind": "database", "profile_id": "p-db", "profile_name": "DB",
            "profile_host": "10.0.0.10", "profile_port": 3306, "ssh_host": None,
            "hostname": "db-internal", "port": 3306, "report_host": "db-internal", "report_port": 3306,
            "server_uuid": uuid_a,
        }]
        # Both direct endpoint and hostname_port fallbacks reject a contrary UUID.
        self.assertEqual(topology_links.match_database_endpoint("10.0.0.10", 3306, probed, uuid=uuid_b), (None, None))
        self.assertEqual(topology_links.match_database_endpoint("db-internal", 3306, probed, uuid=uuid_b), (None, None))
        self.assertEqual(topology_links.match_database_endpoint("10.0.0.10", 3306, probed, uuid=uuid_a)[1], "server_uuid")
        self.assertEqual(topology_links.match_database_endpoint("10.0.0.10", 3306, probed, uuid=None)[1], "endpoint")
        self.assertEqual(topology_links.match_database_endpoint("db-internal", 3306, probed, uuid=None)[1], "hostname_port")

        # SHOW REPLICAS and GR cluster_members reject a saved server at the same address when UUIDs differ.
        profiles = [
            {"id": "p-pri", "name": "Primary", "host": "10.0.0.11", "port": 3306, "remember_password": True, "group": "lab"},
            {"id": "p-peer", "name": "Other Server", "host": "10.0.0.12", "port": 3306, "remember_password": True, "group": "lab"},
            {"id": "current", "group": "lab"},
        ]
        for rep_uuid, member_uuid, expected_ids in (
            (uuid_c, uuid_c, (None, None)),
            (uuid_b, uuid_b, ("p-peer", "p-peer")),
        ):
            with self.subTest(rep_uuid=rep_uuid):
                topology_links._reset_cache_for_tests()
                conns = {
                    "p-pri": FakeProbeConn(
                        "database", hostname="10.0.0.11", uuid=uuid_a, gr_group="dddddddd-0000-4000-8000-000000000004",
                        gr_members=[
                            [uuid_a, "10.0.0.11", "3306", "ONLINE", "PRIMARY"],
                            [member_uuid, "10.0.0.12", "3306", "ONLINE", "SECONDARY"],
                        ],
                        replicas=[{"Host": "10.0.0.12", "Port": "3306", "Replica_UUID": rep_uuid, "Server_id": "2"}],
                    ),
                    "p-peer": FakeProbeConn("database", hostname="10.0.0.12", uuid=uuid_b),
                }
                topo = topology_links.build_readyset_topology(
                    {"Status": "Online", "Replication Status": "Running", "CDC Server": "10.0.0.11:3306"},
                    [{"host": "10.0.0.11", "port": 3306, "purpose": "cdc", "active_cdc": True, "health": "up"}],
                    [], "adapter", "stable-261022",
                    profiles=profiles, open_profile=lambda p: conns[p["id"]],
                    observer_host="127.0.0.1", current_profile_id="current",
                )
                cluster_peers = [p for p in topo["database_peers"] if p["relation"] == "cluster_member"]
                self.assertEqual(len(cluster_peers), 1)
                self.assertEqual(cluster_peers[0]["profile_id"], expected_ids[0])
                if expected_ids[0]:
                    self.assertEqual(cluster_peers[0]["evidence"], "server_uuid")

                # Separately exercise SHOW REPLICAS without a cluster member hiding the same host.
                topology_links._reset_cache_for_tests()
                conns["p-pri"] = FakeProbeConn(
                    "database", hostname="10.0.0.11", uuid=uuid_a,
                    replicas=[{"Host": "10.0.0.12", "Port": "3306", "Replica_UUID": rep_uuid, "Server_id": "2"}],
                )
                rep_topo = topology_links.build_readyset_topology(
                    {"Status": "Online", "Replication Status": "Running", "CDC Server": "10.0.0.11:3306"},
                    [{"host": "10.0.0.11", "port": 3306, "purpose": "cdc", "active_cdc": True, "health": "up"}],
                    [], "adapter", "stable-261022",
                    profiles=profiles, open_profile=lambda p: conns[p["id"]],
                    observer_host="127.0.0.1", current_profile_id="current",
                )
                self.assertEqual(len(rep_topo["database_peers"]), 1)
                self.assertEqual(rep_topo["database_peers"][0]["profile_id"], expected_ids[1])

        # PXC wsrep cluster_members compare wsrep_node_uuid (not MySQL server_uuid).
        for peer_gcomm, expected_id in ((gcomm_c, None), (gcomm_b, "p-peer")):
            with self.subTest(pxc_gcomm=peer_gcomm):
                topology_links._reset_cache_for_tests()
                conns = {
                    "p-pri": FakeProbeConn(
                        "database", hostname="10.0.0.11", uuid=uuid_a, wsrep=True,
                        version_comment="Percona XtraDB Cluster (GPL)", cluster_name="pxc",
                        gcomm_uuid=gcomm_a,
                        wsrep_members=[
                            [gcomm_a, "pxc1", "10.0.0.11:3306"],
                            [peer_gcomm, "pxc2", "10.0.0.12:3306"],
                        ],
                    ),
                    "p-peer": FakeProbeConn(
                        "database", hostname="10.0.0.12", uuid=uuid_b, wsrep=True,
                        version_comment="Percona XtraDB Cluster (GPL)", cluster_name="pxc",
                        gcomm_uuid=gcomm_b,
                    ),
                }
                pxc_topo = topology_links.build_readyset_topology(
                    {"Status": "Online", "Replication Status": "Running", "CDC Server": "10.0.0.11:3306"},
                    [{"host": "10.0.0.11", "port": 3306, "purpose": "cdc", "active_cdc": True, "health": "up"}],
                    [], "adapter", "stable-261022",
                    profiles=profiles, open_profile=lambda p: conns[p["id"]],
                    observer_host="127.0.0.1", current_profile_id="current",
                )
                self.assertEqual(len(pxc_topo["database_peers"]), 1)
                self.assertEqual(pxc_topo["database_peers"][0]["profile_id"], expected_id)

    def test_port_matching_normalizes_text_and_numeric_ports(self):
        for db_port in ("3306", 3306):
            with self.subTest(db_port=db_port):
                db_info = {
                    "kind": "database",
                    "profile_host": "127.0.0.1",
                    "profile_port": "13306" if isinstance(db_port, str) else 13306,
                    "hostname": "mf-rs-primary",
                    "port": db_port,
                    "report_port": None,
                    "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001",
                }
                self.assertTrue(topology_links._database_matches_target(
                    db_info, "mf-rs-primary", 3306, observer_host="127.0.0.1"))
                self.assertTrue(topology_links._database_matches_target(
                    db_info, "mf-rs-primary", "3306", observer_host="127.0.0.1"))
                self.assertFalse(topology_links._database_matches_target(
                    db_info, "mf-rs-primary", 3307, observer_host="127.0.0.1"))
                self.assertEqual(
                    topology_links.match_database_endpoint("mf-rs-primary", 3306, [db_info]),
                    (db_info, "hostname_port"),
                )

        # Report port and loopback branches also normalize text ports.
        report_only = {
            "kind": "database",
            "profile_host": "127.0.0.1",
            "profile_port": 13306,
            "hostname": "mf-rs-primary",
            "port": 33060,
            "report_port": "3306",
        }
        self.assertTrue(topology_links._database_matches_target(report_only, "mf-rs-primary", 3306))
        self.assertEqual(
            topology_links.match_database_endpoint("mf-rs-primary", 3306, [report_only]),
            (report_only, "hostname_port"),
        )
        with mock.patch("myflames.topology_links.socket.gethostname", return_value="dbhost.internal"):
            self.assertTrue(topology_links._database_matches_target(
                {"hostname": "dbhost", "port": "3306", "profile_host": "10.0.0.5", "profile_port": "13306"},
                "127.0.0.1", 3306, observer_host="127.0.0.1",
            ))
            self.assertTrue(topology_links._database_matches_target(
                {"hostname": "dbhost", "port": 3307, "profile_host": "10.0.0.5", "profile_port": "3306"},
                "127.0.0.1", 3306, observer_host="127.0.0.1",
            ))

    def test_discover_database_tiers_matches_local_identity_with_text_port(self):
        profiles = [
            {"id": "p-pri", "name": "MySQL Primary", "host": "127.0.0.1", "port": 13306,
             "remember_password": True, "group": "lab"},
            {"id": "p-rs", "name": "Readyset", "host": "127.0.0.1", "port": 13307,
             "remember_password": True, "group": "lab"},
        ]
        rs_conn = FakeProbeConn(
            "readyset",
            upstreams=[{
                "host": "mf-rs-primary", "port": "3306", "database": "shop", "user": "rs",
                "weight": "100", "purpose": "cdc, query", "active_cdc": "true",
                "health": "up", "connections": "2",
            }],
        )
        tiers = topology_links.discover_database_tiers(
            FakeProbeConn("database", hostname="mf-rs-primary", port="3306",
                          uuid="aaaaaaaa-0000-4000-8000-000000000001"),
            {
                "profile_host": "127.0.0.1",
                "profile_port": 13306,
                "hostname": "mf-rs-primary",
                "port": "3306",
                "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001",
            },
            profiles=profiles,
            open_profile=lambda p: rs_conn,
            observer_host="127.0.0.1",
            current_profile_id="p-pri",
        )
        self.assertEqual(len(tiers["readyset"]), 1)
        self.assertEqual(tiers["readyset"][0]["profile_id"], "p-rs")

    def test_loopback_classification_canonical_ipv6_and_shared_helper(self):
        from myflames import replication
        self.assertIs(topology_links.is_loopback, replication._is_loopback)
        for host in (
            "127.0.0.1", "127.0.0.2", "127.255.255.254",
            "::1", "[::1]", "0:0:0:0:0:0:0:1", "[0:0:0:0:0:0:0:1]",
            "::ffff:127.0.0.1", "[::FFFF:127.0.0.1]", "::ffff:7f00:1", "[::FFFF:7F00:0001]",
            "0:0:0:0:0:ffff:127.0.0.1", "::ffff:127.0.0.2",
            "localhost", "LOCALHOST.", "db.localhost", "0.0.0.0", "::", "::ffff:0.0.0.0",
        ):
            with self.subTest(loopback=host):
                self.assertTrue(topology_links.is_loopback(host))
        for host in (
            "::ffff:10.0.0.5", "[::ffff:10.0.0.5]", "10.0.0.5", "128.0.0.1",
            "127.foo", "localhost.example.com", "ssh:bastion", "", None,
        ):
            with self.subTest(non_loopback=host):
                self.assertFalse(topology_links.is_loopback(host))

    def test_loopback_cross_ssh_host_does_not_match(self):
        # A loopback target seen on SSH host A must never match a saved DB on
        # SSH host B or a direct local DB, regardless of IPv4-mapped spelling.
        for saved_host in ("::ffff:127.0.0.1", "127.0.0.1", "::ffff:7f00:1", "[::1]"):
            db_b = {
                "kind": "database", "profile_id": "db-b", "profile_name": "DB B",
                "profile_host": saved_host, "profile_port": 3306, "ssh_host": "ssh-b.example",
                "hostname": saved_host, "port": 3306, "server_uuid": "bbbbbbbb-0000-4000-8000-000000000002",
            }
            db_local = {
                "kind": "database", "profile_id": "db-local", "profile_name": "DB Local",
                "profile_host": saved_host, "profile_port": 3306, "ssh_host": None,
                "hostname": saved_host, "port": 3306, "server_uuid": "cccccccc-0000-4000-8000-000000000003",
            }
            for target_host in ("::ffff:127.0.0.1", "::ffff:7f00:1", "[::1]", "127.0.0.1", "localhost"):
                with self.subTest(saved_host=saved_host, target_host=target_host):
                    self.assertEqual(
                        topology_links.match_database_endpoint(
                            target_host, 3306, [db_b], observer_host="ssh:ssh-a.example",
                        ),
                        (None, None),
                    )
                    self.assertEqual(
                        topology_links.match_database_endpoint(
                            target_host, 3306, [db_local], observer_host="ssh:ssh-a.example",
                        ),
                        (None, None),
                    )
                    self.assertFalse(
                        topology_links._database_matches_target(
                            db_b, target_host, 3306, observer_host="ssh:ssh-a.example",
                        )
                    )
                    self.assertFalse(
                        topology_links._database_matches_target(
                            db_local, target_host, 3306, observer_host="ssh:ssh-a.example",
                        )
                    )

    def test_loopback_ssh_never_matches_and_direct_local_matches_canonical_forms(self):
        db_a = {
            "kind": "database", "profile_id": "db-a", "profile_name": "DB A",
            "profile_host": "127.0.0.1", "profile_port": 3306, "ssh_host": "ssh-a.example",
            "hostname": "db-a", "port": 3306,
        }
        db_b = {
            "kind": "database", "profile_id": "db-b", "profile_name": "DB B",
            "profile_host": "127.0.0.1", "profile_port": 3306, "ssh_host": "ssh-b.example",
            "hostname": "db-b", "port": 3306,
        }
        db_local = {
            "kind": "database", "profile_id": "db-local", "profile_name": "DB Local",
            "profile_host": "127.0.0.1", "profile_port": 3306, "ssh_host": None,
            "hostname": "db-local", "port": 3306,
        }
        for target_host in ("::ffff:127.0.0.1", "::ffff:7f00:1", "[::1]", "127.0.0.1", "LocalHost."):
            with self.subTest(scope="same-ssh", target_host=target_host):
                self.assertEqual(
                    topology_links.match_database_endpoint(
                        target_host, 3306, [db_a, db_b, db_local], observer_host="ssh:SSH-A.EXAMPLE.",
                    ),
                    (None, None),
                )
                self.assertFalse(
                    topology_links._database_matches_target(
                        db_a, target_host, 3306, observer_host="ssh:ssh-a.example",
                    )
                )
                self.assertEqual(
                    topology_links.match_database_endpoint(
                        target_host, 3306, [db_local], observer_host="ssh:bastion.localhost",
                    ),
                    (None, None),
                )
            with self.subTest(scope="direct", target_host=target_host):
                self.assertEqual(
                    topology_links.match_database_endpoint(
                        target_host, 3306, [db_a, db_b, db_local], observer_host="[::1]",
                    ),
                    (db_local, "endpoint"),
                )
        # Non-default 127.0.0.0/8 addresses require exact loopback match on direct
        # local connections and never match through SSH.
        self.assertEqual(
            topology_links.match_database_endpoint("127.0.0.2", 3306, [db_a], observer_host="ssh:ssh-a.example"),
            (None, None),
        )
        db_a2 = dict(db_a, profile_host="127.0.0.2")
        self.assertEqual(
            topology_links.match_database_endpoint("::ffff:127.0.0.2", 3306, [db_a2], observer_host="ssh:ssh-a.example"),
            (None, None),
        )
        self.assertEqual(
            topology_links.match_database_endpoint("127.0.0.2", 3306, [db_local], observer_host="127.0.0.1"),
            (None, None),
        )
        db_local2 = dict(db_local, profile_host="127.0.0.2")
        self.assertEqual(
            topology_links.match_database_endpoint("::ffff:127.0.0.2", 3306, [db_local2], observer_host="127.0.0.1"),
            (db_local2, "endpoint"),
        )

    def test_bastion_proxysql_loopback_backend_does_not_match_bastion_local_database(self):
        # ProxySQL at 10.0.0.5:6033 via bastion A reports 127.0.0.1:3306 (10.0.0.5's
        # own machine); a DB saved as 127.0.0.1:3306 via bastion A is bastion A itself.
        proxy_profile = {
            "id": "p-proxy", "name": "Proxy via Bastion", "host": "10.0.0.5", "port": 6033,
            "ssh_host": "bastion-a.example", "remember_password": True, "group": "lab",
        }
        bastion_db_profile = {
            "id": "p-bastion-db", "name": "Bastion Local DB", "host": "127.0.0.1", "port": 3306,
            "ssh_host": "bastion-a.example", "remember_password": True, "group": "lab",
        }
        bastion_db = {
            "kind": "database", "profile_id": "p-bastion-db", "profile_name": "Bastion Local DB",
            "profile_host": "127.0.0.1", "profile_port": 3306, "ssh_host": "bastion-a.example",
            "hostname": "bastion-a", "port": 3306, "server_uuid": "aaaaaaaa-0000-4000-8000-000000000001",
        }
        observer = topology_links._observer_host(proxy_profile)
        self.assertEqual(observer, "ssh:bastion-a.example")
        self.assertEqual(
            topology_links.match_database_endpoint("127.0.0.1", 3306, [bastion_db], observer_host=observer),
            (None, None),
        )
        self.assertFalse(
            topology_links._database_matches_target(bastion_db, "127.0.0.1", 3306, observer_host=observer)
        )
        px_report = {
            "servers": [{
                "key": "rt|10|127.0.0.1|3306", "hostgroup_id": 10,
                "hostname": "127.0.0.1", "port": 3306, "runtime_status": "ONLINE",
            }],
            "query_rules": [],
        }
        db_conn = FakeProbeConn("database", hostname="bastion-a", port=3306,
                                uuid="aaaaaaaa-0000-4000-8000-000000000001")
        topo = topology_links.classify_proxysql_topology(
            px_report,
            profiles=[proxy_profile, bastion_db_profile],
            open_profile=lambda p: db_conn,
            observer_host=observer,
            current_profile_id="p-proxy",
        )
        self.assertEqual(len(topo["database_nodes"]), 1)
        node = topo["database_nodes"][0]
        self.assertFalse(node["verified"])
        self.assertIsNone(node["profile_id"])
        self.assertIsNone(node["evidence"])

    def test_filter_tier_candidates_canonical_hosts_and_loopback_rule(self):
        current = {"id": "p-cur", "host": "localhost", "port": 3306, "group": "lab"}
        direct_mapped = {"id": "p-direct", "host": "::ffff:127.0.0.1", "port": 3306, "group": "lab"}
        ssh_loopback = {"id": "p-ssh-lo", "host": "127.0.0.1", "port": 3306, "ssh_host": "bastion-a.example", "group": "lab"}
        mapped_peer = {"id": "p-peer", "host": "::ffff:10.0.0.5", "port": 3306, "group": "lab"}
        upstream = {"id": "p-proxy", "host": "10.0.0.9", "port": 6032, "group": "lab"}
        candidates = topology_links._filter_tier_candidates(
            [current, direct_mapped, ssh_loopback, mapped_peer, upstream],
            {"profile_host": "localhost", "profile_port": 3306},
            peer_endpoints=[{"host": "10.0.0.5", "port": 3306}],
            skip_profile_id="p-cur",
            current=current,
        )
        self.assertEqual([c["id"] for c in candidates], ["p-ssh-lo", "p-proxy"])

    def test_non_loopback_ipv4_mapped_matches_ipv4(self):
        db = {
            "kind": "database", "profile_id": "db-v4", "profile_name": "DB IPv4",
            "profile_host": "10.0.0.5", "profile_port": 3306, "ssh_host": None,
            "hostname": "db-v4", "port": 3306,
        }
        for target_host in ("::ffff:10.0.0.5", "[::FFFF:10.0.0.5]", "::ffff:0a00:0005"):
            with self.subTest(target_host=target_host):
                self.assertEqual(
                    topology_links.match_database_endpoint(target_host, 3306, [db], observer_host="proxy.example"),
                    (db, "endpoint"),
                )
                self.assertTrue(
                    topology_links._database_matches_target(db, target_host, 3306, observer_host="proxy.example")
                )
        db_mapped = dict(db, profile_host="::ffff:10.0.0.5")
        self.assertEqual(
            topology_links.match_database_endpoint("10.0.0.5", 3306, [db_mapped], observer_host="proxy.example"),
            (db_mapped, "endpoint"),
        )

    def test_filter_tier_candidates_keeps_ssh_loopback_when_direct_db_is_mapped_loopback(self):
        # Regression 1(a): canonicalizing ::ffff:7f00:1 to 127.0.0.1 must not
        # drop a different ProxySQL saved at 127.0.0.1:3306 through SSH.
        current = {"id": "p-cur", "host": "::ffff:7f00:1", "port": 3306, "group": "lab"}
        ssh_proxy = {
            "id": "p-ssh-px", "name": "SSH ProxySQL", "host": "127.0.0.1", "port": 3306,
            "ssh_host": "bastion.example", "remember_password": True, "group": "lab",
        }
        direct_alias = {
            "id": "p-direct-lo", "name": "Direct Local", "host": "127.0.0.1", "port": 3306,
            "remember_password": True, "group": "lab",
        }
        candidates = topology_links._filter_tier_candidates(
            [current, ssh_proxy, direct_alias],
            {"profile_host": "::ffff:7f00:1", "profile_port": 3306},
            skip_profile_id="p-cur",
            current=current,
        )
        self.assertEqual([c["id"] for c in candidates], ["p-ssh-px"])

        # End-to-end: discover_database_tiers actually probes the SSH ProxySQL.
        probed_ids = []
        px_conn = FakeProbeConn(
            "proxysql",
            servers=[{
                "hostgroup_id": "10", "hostname": "db-primary", "port": "3306",
                "status": "ONLINE", "weight": "100", "comment": "writer",
            }],
        )

        def opener(profile):
            probed_ids.append(profile["id"])
            return px_conn

        tiers = topology_links.discover_database_tiers(
            FakeProbeConn("database", hostname="db-primary", port=3306),
            {"profile_host": "::ffff:7f00:1", "profile_port": 3306, "hostname": "db-primary", "port": 3306},
            profiles=[current, ssh_proxy, direct_alias],
            open_profile=opener,
            observer_host="::ffff:7f00:1",
            current_profile_id="p-cur",
        )
        self.assertEqual(probed_ids, ["p-ssh-px"])
        self.assertEqual([node["profile_id"] for node in tiers["proxysql"]], ["p-ssh-px"])

        # An SSH local identity never drops a direct local saved connection on loopback.
        ssh_current = {"id": "p-ssh-cur", "host": "127.0.0.1", "port": 3306,
                       "ssh_host": "bastion.example", "group": "lab"}
        direct_proxy = {"id": "p-local-px", "host": "127.0.0.1", "port": 3306, "group": "lab"}
        ssh_candidates = topology_links._filter_tier_candidates(
            [ssh_current, direct_proxy],
            {"profile_host": "127.0.0.1", "profile_port": 3306, "ssh_host": "bastion.example"},
            peer_endpoints=[{"host": "127.0.0.1", "port": 3306}],
            skip_profile_id="p-ssh-cur",
            current=ssh_current,
        )
        self.assertEqual([c["id"] for c in ssh_candidates], ["p-local-px"])

    def test_ssh_localhost_observer_is_never_loopback(self):
        from myflames import replication
        for host in ("ssh:bastion.localhost", "SSH:vm.localhost.", "ssh:localhost", "ssh:127.0.0.1", "ssh:127.1"):
            with self.subTest(host=host):
                self.assertFalse(topology_links.is_loopback(host))
                self.assertFalse(replication._is_loopback(host))
        obs = replication.reached_host({"host": "127.0.0.1", "ssh_host": "bastion.localhost"})
        self.assertEqual(obs, "ssh:bastion.localhost")
        found, problem = replication.match_source_profiles(
            {"host": "127.0.0.1", "port": 3306},
            [{"name": "local", "host": "127.0.0.1", "port": 3306}],
            replica_host=obs,
        )
        self.assertEqual(found, [])
        self.assertIn("not on this computer", problem)

    def test_shorthand_and_padded_ipv4_loopback_canonicalization(self):
        from myflames import connection_groups, replication
        for host, expected in (
            ("127.1", "127.0.0.1"),
            ("127.0.1", "127.0.0.1"),
            ("127.000.000.001", "127.0.0.1"),
            ("0177.0.0.1", "127.0.0.1"),
            ("2130706433", "127.0.0.1"),
            ("127.2", "127.0.0.2"),
        ):
            with self.subTest(loopback=host):
                self.assertEqual(topology_links._host_key(host), expected)
                self.assertTrue(topology_links.is_loopback(host))
        for host, expected in (
            ("10.1", "10.0.0.1"),
            ("10.000.000.005", "10.0.0.5"),
            ("127.foo", "127.foo"),
            ("db1.example.com", "db1.example.com"),
            ("999.1.1.1", "999.1.1.1"),
            ("127..1", "127..1"),
        ):
            with self.subTest(non_loopback=host):
                self.assertEqual(topology_links._host_key(host), expected)
                self.assertFalse(topology_links.is_loopback(host))

        # A remote member reporting 127.1:3306 or 127.000.000.001:3306 must
        # never match a local saved connection.
        for reported in ("127.1", "127.000.000.001"):
            with self.subTest(reported=reported):
                local_db = {
                    "kind": "database", "profile_id": "p-local", "profile_name": "Local",
                    "profile_host": reported, "profile_port": 3306, "ssh_host": None,
                    "hostname": "local-box", "port": 3306,
                }
                self.assertEqual(
                    topology_links.match_database_endpoint(reported, 3306, [local_db], observer_host="remote.example"),
                    (None, None),
                )
                self.assertFalse(
                    topology_links._database_matches_target(local_db, reported, 3306, observer_host="remote.example")
                )
                prof = {"id": "p-local", "name": "Local", "host": reported, "port": 3306, "group": ""}
                described = connection_groups.describe(
                    {"members": [{"host": reported, "port": 3306}]}, [prof], observer_host="remote.example",
                )
                self.assertEqual(described["suggestions"], [])
                found, problem = replication.match_source_profiles(
                    {"host": reported, "port": 3306}, [prof], replica_host="remote.example",
                )
                self.assertEqual(found, [])
                self.assertIn("not on this computer", problem)

    def test_remote_direct_loopback_peer_does_not_filter_local_proxy_and_local_reporter_still_filters(self):
        # A remote direct replica (not SSH, not on this computer) reporting a
        # loopback source must not drop a local direct saved proxy at that port.
        remote_replica = {
            "id": "p-rem", "name": "Remote Replica", "host": "10.0.0.20", "port": 3306, "group": "lab",
        }
        local_proxy = {
            "id": "p-local-px", "name": "Local Proxy", "host": "127.0.0.1", "port": 6033,
            "remember_password": True, "group": "lab",
        }
        remote_primary = {
            "id": "p-rem-pri", "name": "Remote Primary", "host": "10.0.0.10", "port": 3306,
            "remember_password": True, "group": "lab",
        }
        candidates = topology_links._filter_tier_candidates(
            [remote_replica, local_proxy, remote_primary],
            {"profile_host": "10.0.0.20", "profile_port": 3306, "ssh_host": None},
            peer_endpoints=[
                {"host": "127.0.0.1", "port": 6033},
                {"host": "10.0.0.10", "port": 3306},
            ],
            skip_profile_id="p-rem",
            current=remote_replica,
        )
        self.assertEqual([c["id"] for c in candidates], ["p-local-px"])

        # A peer carrying a remote reporter's observer_host also stays out of
        # local loopback scope even when local_identity itself is local.
        local_cur = {"id": "p-loc-cur", "name": "Local Cur", "host": "127.0.0.1", "port": 3306, "group": "lab"}
        scoped_candidates = topology_links._filter_tier_candidates(
            [local_cur, local_proxy],
            {"profile_host": "127.0.0.1", "profile_port": 3306},
            peer_endpoints=[{"host": "127.0.0.1", "port": 6033, "observer_host": "10.0.0.20"}],
            skip_profile_id="p-loc-cur",
            current=local_cur,
        )
        self.assertEqual([c["id"] for c in scoped_candidates], ["p-local-px"])

        # End-to-end: discover_database_tiers probes the local proxy at 127.0.0.1:6033
        # when the remote direct replica reports a loopback source at 127.0.0.1:6033.
        probed_ids = []
        px_conn = FakeProbeConn(
            "proxysql",
            servers=[{
                "hostgroup_id": "10", "hostname": "10.0.0.20", "port": "3306",
                "status": "ONLINE", "weight": "100", "comment": "remote replica",
            }],
        )

        def opener(profile):
            probed_ids.append(profile["id"])
            return px_conn

        tiers = topology_links.discover_database_tiers(
            FakeProbeConn("database", hostname="rem-rep", port=3306),
            {"profile_host": "10.0.0.20", "profile_port": 3306, "hostname": "rem-rep", "port": 3306},
            peer_endpoints=[{"host": "127.0.0.1", "port": 6033}],
            profiles=[remote_replica, local_proxy],
            open_profile=opener,
            observer_host="10.0.0.20",
            current_profile_id="p-rem",
        )
        self.assertEqual(probed_ids, ["p-local-px"])
        self.assertEqual([node["profile_id"] for node in tiers["proxysql"]], ["p-local-px"])

        # And a remote-reported loopback peer never matches a local proxy's
        # loopback backend target even if the peer dict carried profile_host/port.
        topology_links._reset_cache_for_tests()
        unrelated_px = FakeProbeConn(
            "proxysql",
            servers=[{
                "hostgroup_id": "10", "hostname": "127.0.0.1", "port": "6033",
                "status": "ONLINE", "weight": "100", "comment": "local backend",
            }],
        )
        unrelated_tiers = topology_links.discover_database_tiers(
            FakeProbeConn("database", hostname="rem-rep", port=3306),
            {"profile_host": "10.0.0.20", "profile_port": 3306, "hostname": "rem-rep", "port": 3306},
            peer_endpoints=[{"host": "127.0.0.1", "port": 6033, "profile_host": "127.0.0.1", "profile_port": 6033}],
            profiles=[remote_replica, local_proxy],
            open_profile=lambda p: unrelated_px,
            observer_host="10.0.0.20",
            current_profile_id="p-rem",
        )
        self.assertEqual(unrelated_tiers["proxysql"], [])

        # Conversely, when the reporting server IS direct and loopback on this
        # computer, its reported loopback peer counts as a known local DB and
        # filters a direct local saved connection at that port, while keeping SSH.
        local_replica = {
            "id": "p-loc-rep", "name": "Local Replica", "host": "127.0.0.1", "port": 3306, "group": "lab",
        }
        local_primary = {
            "id": "p-loc-pri", "name": "Local Primary", "host": "localhost", "port": 6033,
            "remember_password": True, "group": "lab",
        }
        ssh_proxy = {
            "id": "p-ssh-px", "name": "SSH Proxy", "host": "127.0.0.1", "port": 6033,
            "ssh_host": "bastion.example", "remember_password": True, "group": "lab",
        }
        other_local_proxy = {
            "id": "p-loc-px", "name": "Local Proxy", "host": "127.0.0.1", "port": 6032,
            "remember_password": True, "group": "lab",
        }
        local_candidates = topology_links._filter_tier_candidates(
            [local_replica, local_primary, ssh_proxy, other_local_proxy],
            {"profile_host": "127.0.0.1", "profile_port": 3306},
            peer_endpoints=[{"host": "127.0.0.1", "port": 6033}],
            skip_profile_id="p-loc-rep",
            current=local_replica,
        )
        self.assertEqual([c["id"] for c in local_candidates], ["p-ssh-px", "p-loc-px"])

    def test_hex_and_octal_ipv4_canonicalization(self):
        from myflames import replication
        for host, expected in (
            ("0x7f.0.0.1", "127.0.0.1"),
            ("0x7f000001", "127.0.0.1"),
            ("0X7F000001", "127.0.0.1"),
            ("0x7f.1", "127.0.0.1"),
            ("0x7f.0.1", "127.0.0.1"),
            ("0x7f.0x0.0x0.0x1", "127.0.0.1"),
            ("0177.0.0.1", "127.0.0.1"),
            ("0177.0.0.01", "127.0.0.1"),
            ("0177.1", "127.0.0.1"),
            ("0177.0.1", "127.0.0.1"),
            ("017700000001", "127.0.0.1"),
            ("0177.0x0.0.0x1", "127.0.0.1"),
            ("0x0", "0.0.0.0"),
            ("00", "0.0.0.0"),
        ):
            with self.subTest(loopback=host):
                self.assertEqual(topology_links._host_key(host), expected)
                self.assertTrue(topology_links.is_loopback(host))
                self.assertTrue(replication._is_loopback(host))

        for host, expected in (
            ("0x0a.0.0.5", "10.0.0.5"),
            ("0x0a000005", "10.0.0.5"),
            ("012.0.0.5", "10.0.0.5"),
            ("012.5", "10.0.0.5"),
            ("010.0.0.1", "8.0.0.1"),
            ("0x7f", "0.0.0.127"),
            ("0xdb.example.com", "0xdb.example.com"),
            ("0x7f.example.com", "0x7f.example.com"),
            ("0x7f.foo", "0x7f.foo"),
            ("0x", "0x"),
            ("08.0.0.1", "08.0.0.1"),
            ("127.008.0.1", "127.008.0.1"),
            ("0x100.0.0.1", "0x100.0.0.1"),
            ("0x100000000", "0x100000000"),
            ("0x7f.0.0.1.2", "0x7f.0.0.1.2"),
            ("ssh:0x7f000001", "ssh:0x7f000001"),
        ):
            with self.subTest(non_loopback=host):
                self.assertEqual(topology_links._host_key(host), expected)
                self.assertFalse(topology_links.is_loopback(host))

        # Hex and octal forms compare equal to dotted IPv4 on direct local reads,
        # and remote observers reporting hex/octal loopback never match local saved DBs.
        local_db = {
            "kind": "database", "profile_id": "p-local", "profile_name": "Local",
            "profile_host": "127.0.0.1", "profile_port": 3306, "ssh_host": None,
            "hostname": "local-box", "port": 3306,
        }
        for target in ("0x7f000001", "0x7f.0.0.1", "0177.0.0.01", "017700000001"):
            with self.subTest(local_target=target):
                self.assertEqual(
                    topology_links.match_database_endpoint(target, 3306, [local_db], observer_host="127.0.0.1"),
                    (local_db, "endpoint"),
                )
                saved_same_spelling = dict(local_db, profile_host=target)
                self.assertEqual(
                    topology_links.match_database_endpoint(target, 3306, [saved_same_spelling], observer_host="remote.example"),
                    (None, None),
                )
                found, problem = replication.match_source_profiles(
                    {"host": target, "port": 3306},
                    [{"id": "p-local", "name": "Local", "host": target, "port": 3306}],
                    replica_host="remote.example",
                )
                self.assertEqual(found, [])
                self.assertIn("not on this computer", problem)

        remote_db = {
            "kind": "database", "profile_id": "p-rem", "profile_name": "Remote",
            "profile_host": "10.0.0.5", "profile_port": 3306, "ssh_host": None,
            "hostname": "rem-box", "port": 3306,
        }
        for target in ("0x0a.0.0.5", "0x0a000005", "012.0.0.5"):
            with self.subTest(remote_target=target):
                self.assertEqual(
                    topology_links.match_database_endpoint(target, 3306, [remote_db], observer_host="proxy.example"),
                    (remote_db, "endpoint"),
                )


class TestProbeRefresh(unittest.TestCase):
    UUID_A = 'aaaaaaaa-1111-2222-3333-444444444444'
    UUID_B = 'bbbbbbbb-1111-2222-3333-444444444444'
    UUID_C = 'cccccccc-1111-2222-3333-444444444444'

    def setUp(self):
        topology_links._reset_cache_for_tests()
        self.current = {'id': 'current', 'group': 'lab'}
        self.profile = dict(id='peer', name='PXC peer', host='peer.example', port=3306,
                            group='lab', remember_password=True)

    def probe(self, conn):
        return topology_links.probe_saved_profiles([self.profile], lambda p: conn,
                                                   skip_profile_id='current', current=self.current)

    def pxc(self, **kwargs):
        return FakeProbeConn('database', wsrep=True, version_comment='Percona XtraDB Cluster (GPL)', **kwargs)

    def test_readyset_retries_failed_comment_before_database_identity(self):
        conn = FakeProbeConn('readyset', comment_failures=1, proxied_database=True)
        data, notes = self.probe(conn)
        self.assertEqual(notes, [])
        self.assertEqual([entry['kind'] for entry in data], ['readyset'])
        self.assertEqual(sum(sql == 'SELECT @@version_comment' for sql, _, _ in conn.calls), 2)
        self.assertFalse(any('SHOW GLOBAL VARIABLES' in sql for sql, _, _ in conn.calls))

    def test_twice_failed_comment_publishes_no_backend_identity(self):
        conn = FakeProbeConn('readyset', comment_failures=2, proxied_database=True)
        data, notes = self.probe(conn)
        self.assertEqual(data, [])
        self.assertTrue(any('PXC peer' in note for note in notes), notes)
        self.assertFalse(any('SHOW GLOBAL VARIABLES' in sql for sql, _, _ in conn.calls))

    def test_readyset_listener_copy_never_owns_original_cleanup_resources(self):
        leases = {name: object() for name in ('_held_lease', '_legacy_lease', '_defaults_file_path')}
        inspected = []

        class OwnedConnection(FakeProbeConn):
            def _answer(self, sql, extra_flags=None, timeout=None):
                if 'SELECT 1 FROM replication_status LIMIT 0' in sql:
                    inspected.append({name: getattr(self, name) for name in leases})
                return super(OwnedConnection, self)._answer(sql, extra_flags, timeout)

        conn = OwnedConnection('readyset', database='readyset')
        for name, lease in leases.items():
            setattr(conn, name, lease)
        data, notes = self.probe(conn)
        self.assertEqual(notes, [])
        self.assertEqual(data[0]['port_role'], 'adapter')
        self.assertEqual(inspected, [dict.fromkeys(leases)])
        self.assertEqual(conn.database, 'readyset')
        for name, lease in leases.items():
            self.assertIs(getattr(conn, name), lease)

    def test_slow_first_peer_is_remembered_and_healthy_peer_is_read_next_time(self):
        clock, opened = [0.0], []

        class SlowPeer(FakeProbeConn):
            def _answer(self, sql, extra_flags=None, timeout=None):
                clock[0] += timeout
                raise ConnectorError('Query timed out after %s s' % timeout)

        slow = SlowPeer('database')
        healthy = self.pxc(hostname='healthy.example', gcomm_uuid=self.UUID_B)
        healthy_profile = dict(self.profile, id='healthy', host='healthy.example')

        def opener(profile):
            opened.append(profile['id'])
            return slow if profile['id'] == 'peer' else healthy

        with mock.patch.object(topology_links.time, 'monotonic', side_effect=lambda: clock[0]):
            for refresh in range(2):
                data, notes = topology_links.probe_saved_profiles(
                    [self.profile, healthy_profile], opener,
                    skip_profile_id='current', current=self.current)
                self.assertTrue(any('PXC peer' in note for note in notes), notes)
                if refresh == 0:
                    self.assertEqual(data, [])
                else:
                    self.assertEqual([entry['profile_id'] for entry in data], ['healthy'])
        self.assertEqual(opened, ['peer', 'healthy'])

    def test_healthy_peer_cut_by_shared_budget_is_retryable_next_refresh(self):
        clock, opened = [0.0], []

        class TimedPeer(FakeProbeConn):
            def _answer(self, sql, extra_flags=None, timeout=None):
                delay = 0.4
                if self.cfg.get('slow_identity'):
                    delay = 1.2 if sql == 'SELECT @@version_comment' or 'admin-version' in sql else 0.0
                clock[0] += min(delay, timeout)
                if delay >= timeout:
                    raise ConnectorError('Query timed out after %s s' % timeout)
                return super(TimedPeer, self)._answer(sql, extra_flags, timeout)

        slow = TimedPeer('database', slow_identity=True)
        healthy = TimedPeer('database', wsrep=True, gcomm_uuid=self.UUID_B, hostname='healthy.example')
        healthy_profile = dict(self.profile, id='healthy', host='healthy.example')

        def opener(profile):
            opened.append(profile['id'])
            return slow if profile['id'] == 'peer' else healthy

        with mock.patch.object(topology_links.time, 'monotonic', side_effect=lambda: clock[0]):
            data, notes = topology_links.probe_saved_profiles([self.profile, healthy_profile], opener,
                skip_profile_id='current', current=self.current)
            self.assertEqual([entry['profile_id'] for entry in data], ['peer'])
            self.assertTrue(any('budget' in note for note in notes), notes)
            data, notes = topology_links.probe_saved_profiles([self.profile, healthy_profile], opener,
                skip_profile_id='current', current=self.current)
        self.assertEqual(notes, [])
        self.assertEqual([entry['profile_id'] for entry in data], ['peer', 'healthy'])
        self.assertEqual(opened, ['peer', 'healthy', 'healthy'])

    def test_budget_exhausted_before_statements_does_not_consume_attempt(self):
        clock, opened = [0.0], []
        conn = self.pxc(gcomm_uuid=self.UUID_B)

        def opener(profile):
            opened.append(profile['id'])
            if len(opened) == 1:
                clock[0] += topology_links.PROFILE_BUDGET_S
            return conn

        with mock.patch.object(topology_links.time, 'monotonic', side_effect=lambda: clock[0]):
            data, notes = topology_links.probe_saved_profiles([self.profile], opener,
                skip_profile_id='current', current=self.current)
            self.assertEqual(data, [])
            self.assertEqual(conn.calls, [])
            data, notes = topology_links.probe_saved_profiles([self.profile], opener,
                skip_profile_id='current', current=self.current)
        self.assertEqual(notes, [])
        self.assertEqual([entry['wsrep_node_uuid'] for entry in data], [self.UUID_B])
        self.assertEqual(opened, ['peer', 'peer'])

    def test_wsrep_status_timeout_uses_remaining_budget(self):
        clock = [0.0]

        class SlowIdentity(FakeProbeConn):
            def _answer(self, sql, extra_flags=None, timeout=None):
                if sql == 'SELECT @@version_comment' or 'admin-version' in sql:
                    clock[0] += 0.8
                elif 'SHOW GLOBAL VARIABLES' in sql:
                    clock[0] += 1.9
                return super(SlowIdentity, self)._answer(sql, extra_flags, timeout)

        conn = SlowIdentity('database', wsrep=True, gcomm_uuid=self.UUID_B)
        with mock.patch.object(topology_links.time, 'monotonic', side_effect=lambda: clock[0]):
            data, notes = self.probe(conn)
        self.assertEqual(notes, [])
        self.assertEqual(len(data), 1)
        status_timeouts = [timeout for sql, _, timeout in conn.calls if topology_links._WSREP_STATUS_SQL in sql]
        self.assertEqual(len(status_timeouts), 1)
        self.assertGreater(status_timeouts[0], 0)
        self.assertLessEqual(status_timeouts[0], 1.5 + 1e-8)
        self.assertTrue(all(0 < timeout <= topology_links.QUERY_TIMEOUT_S for _, _, timeout in conn.calls))

    def test_fresh_membership_reprobes_restarted_pxc_peer_once(self):
        for peer_first in (True, False):
            with self.subTest(peer_first=peer_first):
                topology_links._reset_cache_for_tests()
                peer = self.pxc(hostname='peer.example', gcomm_uuid=self.UUID_B)
                data, notes = self.probe(peer)
                self.assertEqual(notes, [])
                self.assertEqual(data[0]['wsrep_node_uuid'], self.UUID_B)
                # The saved endpoint is unchanged, but its process has a new
                # provider UUID. Only the fresh primary's membership knows it.
                peer.cfg['gcomm_uuid'] = self.UUID_C
                source = self.pxc(hostname='source.example', gcomm_uuid=self.UUID_A,
                                  wsrep_members=[[self.UUID_A, 'source', 'source.example:3306'],
                                                 [self.UUID_C, 'peer', 'peer.example:3306']])
                source_profile = dict(self.profile, id='source', name='Source', host='source.example')
                profiles = [self.profile, source_profile] if peer_first else [source_profile, self.profile]
                opened = []

                def opener(profile):
                    opened.append(profile['id'])
                    return source if profile['id'] == 'source' else peer

                def topology():
                    return topology_links.build_readyset_topology(
                        {}, [{'host': 'source.example', 'port': 3306, 'purpose': 'cdc'}], [],
                        'adapter', 'test', profiles=profiles + [self.current], open_profile=opener,
                        observer_host='readyset.example', current_profile_id='current')

                report = topology()
                matched = next(p for p in report['database_peers'] if p['host'] == 'peer.example')
                self.assertEqual(matched['profile_id'], 'peer', report)
                self.assertTrue(matched['verified'])
                self.assertEqual(opened, ['source', 'peer'])
                topology()
                self.assertEqual(opened, ['source', 'peer'], 'cached membership must not cause repeated opens')

    def test_membership_reprobes_share_six_connection_limit(self):
        profiles, conns, peers = [], {}, []
        for index in range(7):
            pid = 'peer-%d' % index
            profile = dict(self.profile, id=pid, name=pid, host=pid + '.example')
            profiles.append(profile)
            conns[pid] = self.pxc(hostname=profile['host'], gcomm_uuid=self.UUID_B)
            data, notes = topology_links.probe_saved_profiles([profile], lambda p: conns[p['id']],
                skip_profile_id='current', current=self.current)
            self.assertEqual(notes, [])
            self.assertEqual(len(data), 1)
            conns[pid].cfg['gcomm_uuid'] = self.UUID_C
            peers.append({'host': profile['host'], 'port': 3306, 'wsrep_node_uuid': self.UUID_C})
        opened = []

        def opener(profile):
            opened.append(profile['id'])
            return conns[profile['id']]

        data, notes = topology_links.probe_saved_profiles(profiles, opener,
            skip_profile_id='current', current=self.current, peer_endpoints=peers, observer_host='source.example')
        self.assertEqual(len(opened), 6)
        self.assertEqual(len(data), 6)
        self.assertTrue(all(row['wsrep_node_uuid'] == self.UUID_C for row in data))
        self.assertTrue(any('peer-6' in note for note in notes), notes)

    def test_six_identical_contradictions_open_peer_at_most_twice(self):
        peer = self.pxc(hostname='peer.example', gcomm_uuid=self.UUID_B)
        opened = []

        def opener(profile):
            opened.append(profile['id'])
            return peer

        # One initial login, one refresh to resolve a newly disputed UUID.
        topology_links.probe_saved_profiles([self.profile], opener,
            skip_profile_id='current', current=self.current)
        for refresh in range(6):
            data, notes = topology_links.probe_saved_profiles([self.profile], opener,
                skip_profile_id='current', current=self.current,
                peer_endpoints=[{'host': 'peer.example', 'port': 3306, 'wsrep_node_uuid': self.UUID_C}],
                observer_host='source.example')
            self.assertEqual(notes, [])
            self.assertEqual(topology_links.match_database_endpoint('peer.example', 3306, data,
                uuid=self.UUID_C, uuid_field='wsrep_node_uuid'), (None, None))
        self.assertEqual(opened, ['peer', 'peer'])
        self.assertEqual(len(topology_links._probe_attempts), 1)

    def test_forty_fresh_or_alternating_contradictions_allow_only_two_reprobes(self):
        for alternating in (False, True):
            with self.subTest(alternating=alternating):
                topology_links._reset_cache_for_tests()
                peer = self.pxc(hostname='peer.example', gcomm_uuid=self.UUID_B)
                opened = []

                def opener(profile):
                    opened.append(profile['id'])
                    return peer

                topology_links.probe_saved_profiles([self.profile], opener,
                    skip_profile_id='current', current=self.current)
                for refresh in range(40):
                    contrary = ('%08x-1111-2222-3333-444444444444' %
                                (refresh % 2 + 1 if alternating else refresh + 1))
                    data, notes = topology_links.probe_saved_profiles([self.profile], opener,
                        skip_profile_id='current', current=self.current,
                        peer_endpoints=[{'host': 'peer.example', 'port': 3306, 'wsrep_node_uuid': contrary}],
                        observer_host='source.example')
                    self.assertEqual(topology_links.match_database_endpoint('peer.example', 3306, data,
                        uuid=contrary, uuid_field='wsrep_node_uuid'), (None, None))
                self.assertLessEqual(len(opened), 3)
                self.assertEqual(len(topology_links._probe_attempts), 1)

    def test_reprobe_cap_survives_discard_but_new_fingerprint_can_be_read(self):
        clock, opened = [0.0], []
        peer = self.pxc(hostname='peer.example', gcomm_uuid=self.UUID_B)

        def opener(profile):
            opened.append(profile['host'])
            if len(opened) == 2:
                clock[0] += topology_links.PROFILE_BUDGET_S
            return peer

        def probe(profile, contrary=None):
            peers = [{'host': profile['host'], 'port': 3306, 'wsrep_node_uuid': contrary}] if contrary else []
            return topology_links.probe_saved_profiles([profile], opener,
                skip_profile_id='current', current=self.current,
                peer_endpoints=peers, observer_host='source.example')

        with mock.patch.object(topology_links.time, 'monotonic', side_effect=lambda: clock[0]):
            self.assertEqual(probe(self.profile)[1], [])
            data, notes = probe(self.profile, self.UUID_C)
            self.assertEqual(data, [])
            self.assertTrue(any('budget' in note for note in notes), notes)
            self.assertEqual(len(topology_links._probe_cache), 0)
            self.assertEqual(probe(self.profile)[1], [])
            data, notes = probe(self.profile, self.UUID_A)
            self.assertEqual(data, [])
            self.assertTrue(notes)
            self.assertEqual(opened, ['peer.example'] * 3)
            data, notes = probe(dict(self.profile, host='replacement.example'))
        self.assertEqual(notes, [])
        self.assertEqual(len(data), 1)
        self.assertEqual(opened, ['peer.example'] * 3 + ['replacement.example'])

    def test_concurrent_failed_reprobe_reports_failure_to_cached_reader_too(self):
        peer = self.pxc(hostname='peer.example', gcomm_uuid=self.UUID_B)
        self.probe(peer)
        held, replaced = threading.Event(), threading.Event()
        results, outcomes, errors = {}, {'holder': [], 'refresh': []}, []

        class Scope(object):
            def __init__(self, name):
                self.name = name

            def record(self, profile, outcome, message, identity):
                outcomes[self.name].append((profile['id'], outcome))

        def cached_opener(profile):
            self.fail('The cached reader must share the replacement outcome, without another login.')

        def failing_opener(profile):
            raise ConnectorError('ERROR 1045 (28000): Access denied')

        cached_opener.group_scope = Scope('holder')
        failing_opener.group_scope = Scope('refresh')
        original_membership = topology_links._peer_membership

        def membership(peers, observer):
            if threading.current_thread() is holder:
                held.set()
                if not replaced.wait(2):
                    raise AssertionError('The concurrent refresh did not finish.')
            return original_membership(peers, observer)

        def read_cached():
            try:
                results['holder'] = topology_links.probe_saved_profiles([self.profile], cached_opener,
                    skip_profile_id='current', current=self.current)
            except BaseException as exc:
                errors.append(exc)

        holder = threading.Thread(target=read_cached)
        with mock.patch.object(topology_links, '_peer_membership', side_effect=membership):
            holder.start()
            try:
                self.assertTrue(held.wait(2), 'The first reader did not retain the cache entry.')
                results['refresh'] = topology_links.probe_saved_profiles([self.profile], failing_opener,
                    skip_profile_id='current', current=self.current,
                    peer_endpoints=[{'host': 'peer.example', 'port': 3306, 'wsrep_node_uuid': self.UUID_C}],
                    observer_host='source.example')
            finally:
                replaced.set()
                holder.join(3)
        self.assertFalse(holder.is_alive())
        self.assertEqual(errors, [])
        for name in ('holder', 'refresh'):
            self.assertEqual(results[name][0], [])
            self.assertTrue(results[name][1], name)
            self.assertEqual(outcomes[name], [('peer', 'failed')])

    def test_concurrent_capped_reprobe_reports_not_reached_to_cached_reader_too(self):
        peer = self.pxc(hostname='peer.example', gcomm_uuid=self.UUID_B)
        self.probe(peer)
        # Consume both allowed re-probes, leaving a successful cached entry.
        for contrary in (self.UUID_C, self.UUID_A):
            data, notes = topology_links.probe_saved_profiles([self.profile], lambda p: peer,
                skip_profile_id='current', current=self.current,
                peer_endpoints=[{'host': 'peer.example', 'port': 3306, 'wsrep_node_uuid': contrary}],
                observer_host='source.example')
            self.assertEqual(notes, [])
            self.assertEqual(data[0]['wsrep_node_uuid'], self.UUID_B)
        self.assertEqual(list(topology_links._probe_reprobes.values()), [2])
        held, replaced = threading.Event(), threading.Event()
        results, outcomes, errors = {}, {'holder': [], 'refresh': []}, []

        class Scope(object):
            def __init__(self, name):
                self.name = name

            def record(self, profile, outcome, message, identity):
                outcomes[self.name].append((profile['id'], outcome))

        def cached_opener(profile):
            self.fail('The re-probe cap must prevent another login.')

        def refresh_opener(profile):
            self.fail('The re-probe cap must prevent another login.')

        cached_opener.group_scope = Scope('holder')
        refresh_opener.group_scope = Scope('refresh')
        original_membership = topology_links._peer_membership

        def membership(peers, observer):
            if threading.current_thread() is holder:
                held.set()
                if not replaced.wait(2):
                    raise AssertionError('The concurrent refresh did not finish.')
            return original_membership(peers, observer)

        def read_cached():
            try:
                results['holder'] = topology_links.probe_saved_profiles([self.profile], cached_opener,
                    skip_profile_id='current', current=self.current)
            except BaseException as exc:
                errors.append(exc)

        holder = threading.Thread(target=read_cached)
        with mock.patch.object(topology_links, '_peer_membership', side_effect=membership):
            holder.start()
            try:
                self.assertTrue(held.wait(2), 'The first reader did not retain the cache entry.')
                results['refresh'] = topology_links.probe_saved_profiles([self.profile], refresh_opener,
                    skip_profile_id='current', current=self.current,
                    peer_endpoints=[{'host': 'peer.example', 'port': 3306, 'wsrep_node_uuid': self.UUID_C}],
                    observer_host='source.example')
            finally:
                replaced.set()
                holder.join(3)
        self.assertFalse(holder.is_alive())
        self.assertEqual(errors, [])
        for name in ('holder', 'refresh'):
            self.assertEqual(results[name][0], [])
            self.assertEqual(outcomes[name], [('peer', 'not_reached')])
            self.assertTrue(results[name][1], name)

    def test_mysql_source_uuid_is_not_a_contrary_galera_node_uuid(self):
        peer = self.pxc(hostname='peer.example', uuid=self.UUID_A, gcomm_uuid=self.UUID_B)
        self.probe(peer)
        opener = mock.Mock(return_value=peer, spec=[])
        data, notes = topology_links.probe_saved_profiles([self.profile], opener,
            skip_profile_id='current', current=self.current,
            peer_endpoints=[{'host': 'peer.example', 'port': 3306, 'server_uuid': self.UUID_A}],
            observer_host='source.example')
        self.assertEqual(notes, [])
        self.assertEqual(data[0]['wsrep_node_uuid'], self.UUID_B)
        opener.assert_not_called()

    def test_fresh_cluster_view_retires_excluded_direct_peer_cache(self):
        peer = self.pxc(hostname='peer.example', uuid=self.UUID_A, gcomm_uuid=self.UUID_B)
        self.probe(peer)
        self.assertEqual(len(topology_links._probe_cache), 1)
        opener = mock.Mock(return_value=peer, spec=[])
        topology_links.discover_database_tiers(
            self.pxc(hostname='source.example', gcomm_uuid=self.UUID_C),
            {'profile_host': 'source.example', 'profile_port': 3306},
            peer_endpoints=[{'host': 'peer.example', 'port': 3306, 'server_uuid': self.UUID_C}],
            profiles=[self.current, self.profile], open_profile=opener,
            observer_host='source.example', current_profile_id='current')
        opener.assert_not_called()
        self.assertTrue(all(entry['data'] is None for entry in topology_links._probe_cache.values()))
        self.assertEqual(len(topology_links._probe_attempts), 1)
        peer.cfg['gcomm_uuid'] = self.UUID_C
        data, notes = self.probe(peer)
        self.assertEqual(notes, [])
        self.assertEqual(data[0]['wsrep_node_uuid'], self.UUID_C)

    def test_membership_reprobes_share_original_five_second_deadline(self):
        clock = [0.0]

        class SlowPeer(FakeProbeConn):
            def _answer(self, sql, extra_flags=None, timeout=None):
                # Keep the original slow-query schedule; the new routing
                # attribute check is instantaneous in this synthetic clock.
                if self.cfg.get('slow') and 'FROM performance_schema.session_account_connect_attrs' not in sql:
                    clock[0] += min(0.4, timeout)
                return super(SlowPeer, self)._answer(sql, extra_flags, timeout)

        profiles, conns, peers = [], {}, []
        for index in range(3):
            pid = 'peer-%d' % index
            profile = dict(self.profile, id=pid, name=pid, host=pid + '.example')
            profiles.append(profile)
            conns[pid] = SlowPeer('database', hostname=profile['host'], wsrep=True,
                                 version_comment='Percona XtraDB Cluster', gcomm_uuid=self.UUID_B)
            topology_links.probe_saved_profiles([profile], lambda p: conns[p['id']],
                skip_profile_id='current', current=self.current)
            conns[pid].cfg.update(slow=True, gcomm_uuid=self.UUID_C)
            peers.append({'host': profile['host'], 'port': 3306, 'wsrep_node_uuid': self.UUID_C})
        opened = []

        def opener(profile):
            opened.append(profile['id'])
            return conns[profile['id']]

        with mock.patch.object(topology_links.time, 'monotonic', side_effect=lambda: clock[0]):
            data, notes = topology_links.probe_saved_profiles(profiles, opener,
                skip_profile_id='current', current=self.current, peer_endpoints=peers,
                observer_host='source.example')
        self.assertEqual(opened, ['peer-0', 'peer-1'])
        self.assertEqual([row['profile_id'] for row in data], ['peer-0'])
        self.assertLessEqual(clock[0], topology_links.PROFILE_BUDGET_S)
        self.assertTrue(any('budget' in note for note in notes), notes)

    def test_ambiguous_and_remote_loopback_membership_cannot_refresh_cached_peer(self):
        for host, hints in (
                ('peer.example', [{'uuid': self.UUID_A}, {'uuid': self.UUID_C}]),
                ('127.0.0.1', [{'uuid': self.UUID_C}])):
            with self.subTest(host=host):
                topology_links._reset_cache_for_tests()
                profile = dict(self.profile, host=host)
                conn = self.pxc(hostname=host, gcomm_uuid=self.UUID_B)
                topology_links.probe_saved_profiles([profile], lambda p: conn,
                    skip_profile_id='current', current=self.current)
                opener = mock.Mock(return_value=conn, spec=[])
                data, notes = topology_links.probe_saved_profiles([profile], opener,
                    skip_profile_id='current', current=self.current,
                    peer_endpoints=[dict(hint, host=host, port=3306) for hint in hints],
                    observer_host='source.example')
                self.assertEqual(notes, [])
                self.assertEqual(data[0]['wsrep_node_uuid'], self.UUID_B)
                opener.assert_not_called()

    def test_older_pending_membership_cannot_invalidate_a_newer_cached_peer(self):
        source_profile = dict(self.profile, id='source', host='source.example')
        source = self.pxc(hostname='source.example', gcomm_uuid=self.UUID_A,
                          wsrep_members=[[self.UUID_B, 'peer', 'peer.example:3306']])
        peer = self.pxc(hostname='peer.example', gcomm_uuid=self.UUID_C)
        opened = []

        def opener(profile):
            opened.append(profile['id'])
            return source if profile['id'] == 'source' else peer

        # Reserve the source observation first, then finish a newer direct
        # probe of the restarted peer while the source is still pending.
        entry, owner, pending = topology_links._claim_probe(source_profile, opener, [0], lambda: 5.0)
        self.assertTrue(owner)
        self.assertFalse(pending)
        self.probe(peer)

        def finish_pending(timeout):
            topology_links._fill_probe(entry, entry['key'], entry['connect'], source_profile, lambda: 5.0)
            return entry['done'].is_set()

        with mock.patch.object(entry['done'], 'wait', side_effect=finish_pending):
            data, notes = topology_links.probe_saved_profiles([source_profile, self.profile], opener,
                skip_profile_id='current', current=self.current)
        self.assertEqual(notes, [])
        self.assertEqual(opened, ['source'])
        self.assertEqual(next(row['wsrep_node_uuid'] for row in data if row['profile_id'] == 'peer'), self.UUID_C)




class TestG6RoutingEvidence(unittest.TestCase):
    def test_g6_disabled_or_empty_connect_attributes_are_unknown(self):
        # _probe_connection misclassifies routed sessions as direct with PFS OFF/size 0.
        for config in ({'performance_schema': 'OFF'}, {'attrs_size': '0'}, {'connect_attrs': [[0, 0]]}):
            with self.subTest(config=config):
                conn = FakeProbeConn('database', **dict({'connect_attrs': [[0, 0]]}, **config))
                probe = topology_links._probe_connection(conn, {'id': 'p', 'host': 'db', 'port': 3306}, identity_only=True)
                self.assertIsNone(probe['routed'])
                if 'connect_attrs' not in config:
                    self.assertFalse(any('FROM performance_schema.session_account_connect_attrs' in sql for sql, _, _ in conn.calls))

    def test_g6_nonempty_attributes_without_router_marker_are_direct(self):
        conn = FakeProbeConn('database', connect_attrs=[[3, 0]])
        probe = topology_links._probe_connection(conn, {'id': 'p', 'host': 'db', 'port': 3306}, identity_only=True)
        self.assertIs(probe['routed'], False)

    def test_g6_bound_readyset_comment_refuses_mysql_attribute_read(self):
        # _probe_connection runs session_account_connect_attrs on Readyset after initial detection.
        class Changed(FakeProbeConn):
            def _answer(self, sql, extra_flags=None, timeout=None):
                if sql.strip() == 'SELECT @@version_comment':
                    return xml_rows([{'@@version_comment': 'MySQL Community Server'}])
                return super()._answer(sql, extra_flags, timeout)
        conn = Changed('database', version_comment='Readyset', connect_attrs=[[3, 0]])
        with self.assertRaises(ConnectorError):
            topology_links._probe_connection(conn, {'id': 'p', 'host': 'db', 'port': 3306}, identity_only=True)
        self.assertFalse(any('FROM performance_schema.session_account_connect_attrs' in sql for sql, _, _ in conn.calls))


if __name__ == "__main__":
    unittest.main()
