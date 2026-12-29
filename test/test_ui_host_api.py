"""Host/recording POST allowlists and Health's no-new-SSH boundary."""
import contextlib
import copy
import errno
import io
import json
import os
import unittest
from email.message import Message
from unittest import mock

from myflames import galera_host, health, remote_actions, remote_service, remote_trace, secret_store, sftp_api, ssh_connections, ui
from test_remote_trace import TraceHarness, real_host_metrics


class HostApiTests(TraceHarness):
    def post(self, path, payload, overrides=None):
        body = json.dumps(payload).encode()
        headers = {'Host': '127.0.0.1:12345', 'Origin': self.workspace.origin,
                   'Cookie': 'session=' + self.workspace.session_secret,
                   'X-Myflames-Token': self.workspace.token, 'Content-Type': 'application/json',
                   'Content-Length': str(len(body))}
        headers.update(overrides or {})
        handler = object.__new__(ui.WorkspaceHandler)
        handler.server = self.workspace
        handler.connection = mock.Mock()
        handler.path, handler.command = path, 'POST'
        handler.request_version = 'HTTP/1.1'
        handler.requestline = 'POST ' + path + ' HTTP/1.1'
        handler.headers = Message()
        for key, value in headers.items():
            if value is not None:
                handler.headers[key] = value
        handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
        handler.do_POST()
        head, body = handler.wfile.getvalue().split(b'\r\n\r\n', 1)
        status = int(head.split(b' ', 2)[1])
        self.assertNotIn(b'ssh-secret-value-99', body)
        self.assertNotIn(b'db-secret-value-42', body)
        return status, json.loads(body)

    def test_all_routes_require_exact_keys_before_dispatch_and_auth(self):
        for path, fields in remote_trace.FIELDS.items():
            payload = {k: None for k in fields}
            if 'open' in fields:
                payload['open'] = False
            with self.subTest(path=path), mock.patch.object(remote_trace, 'response') as dispatch:
                for bad in (dict(payload, extra=True), {}):
                    status, response = self.post(path, bad)
                    self.assertEqual(status, 400, response)
                for headers in ({'Origin': 'https://attacker.test'}, {'Cookie': None},
                                {'X-Myflames-Token': None}, {'Content-Type': 'text/plain'}):
                    status, _ = self.post(path, payload, headers)
                    self.assertIn(status, (403, 415))
                dispatch.assert_not_called()
                dispatch.return_value = {'ok': True}
                self.assertEqual(self.post(path, payload)[0], 200)
                dispatch.assert_called_once()
        self.assertIn('/api/remote/trace/run', ui._WRITE_PATHS)
        self.assertIn('/api/remote/trace/stop', ui._SQL_OUTCOME_PATHS)
        self.assertNotIn('/api/remote/trace/cancel', remote_trace.PATHS)
        for path in remote_trace.PATHS:
            self.assertNotIn(path, ui._CONNECTION_PATHS)

    def test_messages_name_only_controls_that_exist(self):
        # "Read host" and "Record" were buttons of the views OS and eBPF replaced.
        for module in (remote_trace, ui):
            with open(module.__file__, encoding='utf-8') as stream:
                source = stream.read()
            self.assertIn('Start a collection in Workload > OS and eBPF', source)
            for gone in ('Read host', 'Workload > Host', 'Workload > Recordings'):
                self.assertNotIn(gone, source)

    def test_readiness_optional_open_through_http_without_session(self):
        self.metrics.cached_session.return_value = None
        with mock.patch.object(remote_service, '_secret') as secret, \
                mock.patch.object(galera_host, 'run') as run:
            for extra in ({}, {'open': False}):
                with self.subTest(extra=extra):
                    status, result = self.post('/api/remote/trace/readiness', dict(connection=self._conn_dict(), **extra))
                    self.assertEqual(status, 200, result)
                    self.assertEqual(result['state'], 'no_session')
            secret.assert_not_called()
            run.assert_not_called()
        self.session_opener.assert_not_called()
        status, result = self.post('/api/remote/trace/readiness', {'connection': self._conn_dict(), 'open': True})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['state'], 'ready', result)
        self.session_opener.assert_called_once_with(self.store, self.ssh['id'])
        self.assertFalse(self.trace_commands)

    def test_ssh_edit_at_lease_acquisition_preserves_http_refusal_contract(self):
        lease = sftp_api._lease

        def changed(store, key, open_new, **options):
            self.assertIsNotNone(options.get('expected_record'))
            record = store.get(ssh_connections.KIND, key)
            record.pop('id')
            record.pop('updated_at')
            record['name'] += ' edited'
            store._write(ssh_connections.KIND, record, key)
            return lease(store, key, open_new, **options)

        cases = (('/api/remote/trace/readiness', {'open': True}, 200, 'state'),
                 ('/api/remote/host', {'open': True, 'interval': 5}, 400, 'code'),
                 ('/api/remote/trace/plan', {'os': [], 'recordings': [{'catalog_id': 'cpu_profile', 'options': {}}],
                                             'limit_s': 10, 'interval_s': 2}, 400, 'code'))
        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(sftp_api, '_lease', side_effect=changed), \
                mock.patch.object(ssh_connections, 'open_session') as opener:
            for path, options, expected_status, field in cases:
                with self.subTest(path=path):
                    status, result = self.post(path, dict(connection=self._conn_dict(), **options))
                    self.assertEqual(status, expected_status, result)
                    self.assertEqual(result[field], 'ssh_changed', result)
            opener.assert_not_called()

    def test_ssh_delete_at_lease_acquisition_preserves_http_refusal_contract(self):
        lease = sftp_api._lease

        def deleted(store, key, open_new, **options):
            self.assertIsNotNone(options.get('expected_record'))
            ssh_connections.delete(store, key)
            return lease(store, key, open_new, **options)

        cases = (('/api/remote/trace/readiness', {'open': True}, 200, 'state'),
                 ('/api/remote/host', {'open': True, 'interval': 5}, 400, 'code'),
                 ('/api/remote/trace/plan', {'os': [], 'recordings': [{'catalog_id': 'cpu_profile', 'options': {}}],
                                             'limit_s': 10, 'interval_s': 2}, 400, 'code'))
        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(sftp_api, '_lease', side_effect=deleted), \
                mock.patch.object(ssh_connections, 'open_session') as opener:
            for idx, (path, options, expected_status, field) in enumerate(cases):
                with self.subTest(path=path):
                    if idx > 0:
                        self.ssh = ssh_connections.save(self.store, {'connection': {
                            'name': 'DB1 SSH %d' % idx, 'host': 'db1.example', 'user': 'ops', 'auth': 'password'},
                            'secret': 'ssh-secret-value-99'})['connection']
                        self.link = self.store.remote_access_save('p1', {
                            'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service'},
                            self.store.remote_access_get('p1')['revision'])
                    status, result = self.post(path, dict(connection=self._conn_dict(), **options))
                    self.assertEqual(status, expected_status, result)
                    self.assertEqual(result[field], 'ssh_changed', result)
            opener.assert_not_called()

    def test_unreadable_known_hosts_degrades_passive_health_and_report_and_returns_400_for_files(self):
        self._record_proof()
        real_open = secret_store._open_private_file

        def fail_on_read(target, flags, create=False, protect=True):
            if target == str(self.kh_path) and flags == os.O_RDONLY and not create:
                raise OSError(errno.ELOOP, 'too many levels of symbolic links')
            return real_open(target, flags, create=create, protect=protect)

        @contextlib.contextmanager
        def real_session(store, key):
            with sftp_api._lease(store, key, True) as session:
                yield session

        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(sftp_api, '_session', real_session), \
                mock.patch.object(secret_store, '_open_private_file', side_effect=fail_on_read), \
                mock.patch.object(health, 'health_report', return_value={'schema_version': 'health-1.0'}):
            status, health_result = self.post('/api/live/health', {'connection': self._conn_dict(), 'interval': 5})
            self.assertEqual(status, 200, health_result)
            self.assertEqual(health_result['host']['state'], 'no_session')
            report_result = ui._report_host(mock.Mock(), self._conn_dict(), self.workspace)
            self.assertEqual(report_result['state'], 'no_session')
            err_status, err_result = self.post('/api/files/remote/list', {'ssh': self.ssh['id'], 'path': ''})
            self.assertEqual(err_status, 400, err_result)
            self.assertIn('trusted host keys could not be read', err_result['error'])
        # If the OSError race lands at _lease after _target/_host_keys succeeded,
        # passive readiness degrades to no_session and explicit openers return 400.
        lease = sftp_api._lease

        @contextlib.contextmanager
        def fail_lease_read(store, key, open_new, **options):
            with mock.patch.object(secret_store, '_open_private_file', side_effect=fail_on_read):
                with lease(store, key, open_new, **options) as session:
                    yield session

        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(sftp_api, '_lease', side_effect=fail_lease_read):
            status, passive_ready = self.post('/api/remote/trace/readiness',
                                              {'connection': self._conn_dict(), 'open': False})
            self.assertEqual(status, 200, passive_ready)
            self.assertEqual(passive_ready['state'], 'no_session')
            for path, payload in (('/api/remote/trace/readiness', {'connection': self._conn_dict(), 'open': True}),
                                  ('/api/remote/host', {'connection': self._conn_dict(), 'interval': 5, 'open': True}),
                                  ('/api/remote/trace/plan', {'connection': self._conn_dict(), 'os': [],
                                                              'recordings': [{'catalog_id': 'cpu_profile', 'options': {}}],
                                                              'limit_s': 10, 'interval_s': 2})):
                with self.subTest(path=path):
                    err_status, err_result = self.post(path, payload)
                    self.assertEqual(err_status, 400, err_result)
                    self.assertIn('trusted host keys could not be read', err_result['error'])

    def test_readiness_http_rejects_invalid_fields_before_dispatch(self):
        payloads = [{}, {'open': True}, {'connection': self._conn_dict(), 'extra': True}]
        payloads.extend({'connection': self._conn_dict(), 'open': value}
                        for value in (None, 0, 1, 1.0, '', 'true', 'false', [], {}))
        with mock.patch.object(remote_trace, 'response') as dispatch, \
                mock.patch.object(remote_service, '_secret') as secret:
            for payload in payloads:
                with self.subTest(payload=payload):
                    status, result = self.post('/api/remote/trace/readiness', payload)
                    self.assertEqual(status, 400, result)
                    self.assertEqual(result['code'], 'invalid_request', result)
            dispatch.assert_not_called()
            secret.assert_not_called()
        self.metrics.session_for.assert_not_called()
        self.session_opener.assert_not_called()
        self.assertFalse(self.sql_opens)

    def test_plan_run_get_save_delete_and_replay_through_http(self):
        payload = {'connection': self._conn_dict(), 'os': [],
                   'recordings': [{'catalog_id': 'cpu_profile', 'options': {}}],
                   'limit_s': 10, 'interval_s': 2}
        status, plan = self.post('/api/remote/trace/plan', payload)
        self.assertEqual(status, 200, plan)
        status, started = self.post('/api/remote/trace/run', {'token': plan['token']})
        self.assertEqual(status, 200, started)
        self.assertEqual(self.finish(started)['state'], 'done')
        status, result = self.post('/api/remote/trace/get', {'collection_id': started['collection_id'], 'after': 0})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['state'], 'done')
        self.assertTrue(result['items'][0]['has_result'])
        status, parsed = self.post('/api/remote/trace/result',
                                   {'collection_id': started['collection_id'], 'catalog_id': 'cpu_profile'})
        self.assertEqual(status, 200, parsed)
        self.assertIsNotNone(parsed['result'])
        self.assertIn('context', result)
        self.assertEqual(self.post('/api/remote/trace/run', {'token': plan['token']})[0], 400)
        for action in ('save', 'delete'):
            status, result = self.post('/api/remote/trace/' + action, {'collection_id': started['collection_id']})
            self.assertEqual(status, 200, result)

    def test_health_without_session_returns_reason_and_never_opens_ssh(self):
        self.metrics.cached_session.return_value = None
        with mock.patch.object(health, 'health_report', return_value={'schema_version': 'health-1.0'}) as report:
            status, result = self.post('/api/live/health', {'connection': self._conn_dict(), 'interval': 5})
        self.assertEqual(status, 200, result)
        self.assertEqual(result['host']['state'], 'no_session')
        self.assertIn('Start a collection in Workload > OS and eBPF', result['host']['reason'])
        self.assertEqual(result['host']['link'], 'remote-management')
        self.session_opener.assert_not_called()
        self.assertFalse(self.ro_cmds)
        self.assertFalse(self.trace_commands)
        report.assert_called_once()

    def _establish_session_proof(self):
        ready = remote_trace.readiness({'connection': self._conn_dict(), 'open': True}, self.workspace)
        self.assertEqual(ready['state'], 'ready')
        self.ro_cmds.clear()
        self.session_opener.reset_mock()

    def test_health_with_session_samples_own_window_and_passes_sql_rates(self):
        self._record_proof()
        self._establish_session_proof()
        self.metrics.session_for.reset_mock()
        conn = mock.Mock()
        def rows(sql):
            if 'THREAD_OS_ID' in sql:
                return [['104']]
            if 'SHOW GLOBAL VARIABLES WHERE' in sql:
                return [['datadir', '/var/lib/mysql']]
            raise AssertionError(sql)
        conn.query_rows.side_effect = rows
        samples = [{'t': 100.0, 'status': {'Questions': '10', 'Uptime': '10'}},
                   {'t': 105.0, 'status': {'Questions': '30', 'Uptime': '15'}}]
        with mock.patch.object(health, 'read_variables', return_value={'max_connections': '100'}), \
                mock.patch.object(health, '_rows', return_value=[['back_log', '151']]), \
                mock.patch.object(health, 'take_sample', side_effect=samples), \
                mock.patch.object(health, 'compute_health', return_value={'notes': []}), \
                mock.patch.object(ui.time, 'monotonic', return_value=100.0), \
                mock.patch.object(ui.read_cancel, 'wait') as wait:
            result = ui._health_host_response(conn, {'connection': self._conn_dict(), 'interval': 5}, self.workspace)
        self.assertEqual(result['host'], {'family': 'host', 'status': 'ok'})
        self.assertEqual(self.metrics.take_sample.call_count, 2)
        wait.assert_called_once_with(5.0)
        args = self.rules.host_family.call_args[0]
        self.assertEqual(args[1]['status_rates']['Questions'], 4)
        self.assertEqual(args[1]['variables']['max_connections'], '100')
        self.session_opener.assert_not_called()
        self.assertFalse(self.ro_cmds)
        self.assertEqual(len(self.metrics.session_for.call_args_list), 3)
        for call in self.metrics.session_for.call_args_list:
            self.assertEqual(call[0][:2], (self.store, 'p1'))
            self.assertFalse(call[1]['open_new'])
            self.assertEqual(call[1]['expected_ssh'], self.ssh)
            self.assertEqual(call[1]['host_key_alias'], 'db1.example')
            self.assertTrue(callable(call[1]['before_login']))

    def _report_conn(self):
        conn = mock.Mock()

        def rows(sql):
            if 'THREAD_OS_ID' in sql:
                return [['104']]
            if 'SHOW GLOBAL VARIABLES WHERE' in sql:
                return [['datadir', '/var/lib/mysql']]
            raise AssertionError(sql)
        conn.query_rows.side_effect = rows
        return conn

    def test_second_host_sample_rechecks_identity_before_reading(self):
        self._establish_session_proof()
        conn = self._report_conn()
        connection = self._conn_dict()
        attached = ui._host_attach(conn, connection, self.workspace)
        for changed in ('link', 'pid', 'start_time'):
            with self.subTest(changed=changed):
                self.metrics.take_sample.reset_mock(side_effect=True)
                self.metrics.take_sample.return_value = {'t': 15}
                with mock.patch.object(remote_trace, '_current',
                                       side_effect=ValueError('Link changed') if changed == 'link' else None), \
                        mock.patch.object(remote_trace, '_refresh_pid',
                                          return_value=999 if changed == 'pid' else attached[1]), \
                        mock.patch.object(remote_trace, '_start_time',
                                          return_value=999 if changed == 'start_time' else attached[3]):
                    with self.assertRaises(ValueError):
                        ui._host_second_sample(conn, self.workspace, attached, connection['profile_id'])
                self.metrics.take_sample.assert_not_called()

    def test_second_host_sample_keeps_the_post_read_identity_check(self):
        self._establish_session_proof()
        conn = self._report_conn()
        connection = self._conn_dict()
        attached = ui._host_attach(conn, connection, self.workspace)
        for changed in ('link', 'pid', 'start_time'):
            with self.subTest(changed=changed):
                self.metrics.take_sample.reset_mock(side_effect=True)
                sampled = False

                def take_sample(*_args, **_kwargs):
                    nonlocal sampled
                    sampled = True
                    return {'t': 15}

                def current(*_args, **_kwargs):
                    if changed == 'link' and sampled:
                        raise ValueError('Link changed')

                self.metrics.take_sample.side_effect = take_sample
                with mock.patch.object(remote_trace, '_current', side_effect=current), \
                        mock.patch.object(remote_trace, '_refresh_pid',
                                          side_effect=[attached[1], 999] if changed == 'pid' else None,
                                          return_value=attached[1]), \
                        mock.patch.object(remote_trace, '_start_time',
                                          side_effect=[attached[3], 999] if changed == 'start_time' else None,
                                          return_value=attached[3]):
                    with self.assertRaises(ValueError):
                        ui._host_second_sample(conn, self.workspace, attached, connection['profile_id'])
                self.metrics.take_sample.assert_called_once()

    def _status_secret_family(self, secret):
        # Fixed status codes survive; the same spelling in host text does not.
        from test_report_host import DIAGNOSTIC
        family = {'family': 'host', 'status': secret,
                  'diagnostics': [dict(DIAGNOSTIC, status=secret,
                                       verdict='Host path /mnt/secret-%s/end' % secret)], 'metrics': []}
        self.rules.host_family.return_value = family
        self.metrics.take_sample.reset_mock(side_effect=True)
        self.metrics.take_sample.side_effect = [{'t': 100}, {'t': 105}]
        conn = self._report_conn()
        conn.password = secret
        return conn

    def test_health_status_word_password_keeps_codes_and_redacts_host_text(self):
        self._establish_session_proof()
        for secret in ('ok', 'watch', 'problem'):
            with self.subTest(secret=secret):
                conn = self._status_secret_family(secret)
                samples = [{'t': 100.0, 'status': {}}, {'t': 105.0, 'status': {}}]
                with mock.patch.object(health, 'read_variables', return_value={}), \
                        mock.patch.object(health, '_rows', return_value=[]), \
                        mock.patch.object(health, 'take_sample', side_effect=samples), \
                        mock.patch.object(health, 'compute_health', return_value={'notes': []}), \
                        mock.patch.object(ui.time, 'monotonic', return_value=105.0):
                    result = ui._health_host_response(conn, {'connection': self._conn_dict(), 'interval': 5},
                                                     self.workspace)
                self.assertEqual(result['host']['status'], secret)
                self.assertEqual(result['host']['diagnostics'][0]['status'], secret)
                self.assertNotIn('/mnt/secret-%s/end' % secret, json.dumps(result))

    def test_report_status_word_password_survives_every_export(self):
        from myflames import report
        from test_report_host import _report
        self._establish_session_proof()
        for secret in ('ok', 'watch', 'problem'):
            with self.subTest(secret=secret):
                conn = self._status_secret_family(secret)
                samples = [{'t': 100.0, 'status': {}}, {'t': 105.0, 'status': {}}]
                with mock.patch.object(health, 'read_variables', return_value={}), \
                        mock.patch.object(health, '_rows', return_value=[]), \
                        mock.patch.object(health, 'take_sample', side_effect=samples):
                    finish = ui._report_host(conn, self._conn_dict(), self.workspace)
                    host = finish({})
                result = _report(host)
                for fmt in ('text', 'markdown', 'html', 'digest', 'json'):
                    with self.subTest(fmt=fmt):
                        output = report.export(result, fmt)
                        self.assertTrue(output)
                        self.assertNotIn('/mnt/secret-%s/end' % secret, output)
                self.assertEqual(host['family']['status'], secret)
                finding = next(f for f in result['findings'] if f['id'] == 'host.memory_pressure')
                self.assertEqual(finding['status'], secret)

    def test_report_host_without_a_link_adds_no_host_section(self):
        with mock.patch.object(self.store, 'remote_access_effective', return_value=None):
            self.assertIsNone(ui._report_host(mock.Mock(), self._conn_dict(), self.workspace))
        self.assertIsNone(ui._report_host(mock.Mock(), {'host': 'db'}, self.workspace))
        self.session_opener.assert_not_called()

    def test_report_host_without_an_open_session_never_signs_in(self):
        self.metrics.cached_session.return_value = None
        result = ui._report_host(mock.Mock(), self._conn_dict(), self.workspace)
        self.assertEqual(result['state'], 'no_session')
        self.session_opener.assert_not_called()
        self.metrics.take_sample.assert_not_called()

    def test_report_host_rejects_link_swap_to_another_open_ssh_session(self):
        ssh_b, sessions = self._seed_passive_host_sessions()
        self._seed_passive_host_proof()
        sampled, started = [], []
        conn = self._report_conn()

        def start_time(remote, _pid):
            started.append(remote.label)
            return '333'

        def sql_sample(_conn):
            link = self.store.remote_access_get('p1')
            self.store.remote_access_save('p1', {'ssh_connection_id': ssh_b['id'],
                                                  'unit': 'mysql.service'}, link['revision'])
            return {'t': 10, 'status': {}}

        def take_sample(remote, _pid, paths=None):
            sampled.append(remote.label)
            return {'t': 10}

        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                mock.patch.object(remote_trace, '_start_time', side_effect=start_time), \
                mock.patch.object(remote_trace, '_paths', return_value={}), \
                mock.patch.object(remote_trace, '_sql_variables', return_value={}), \
                mock.patch.object(health, 'take_sample', side_effect=sql_sample), \
                mock.patch.object(self.metrics, 'take_sample', side_effect=take_sample), \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('opened')) as opener:
            result = ui._report_host(conn, self._conn_dict(), self.workspace)

        self.assertEqual(result['state'], 'no_session')
        self.assertIn('Remote management link changed', result['reason'])
        self.assertEqual(started, ['HOST-A'])
        self.assertEqual(sampled, [])
        self.assertTrue(sessions[self.ssh['id']].alive())
        self.assertTrue(sessions[ssh_b['id']].alive())
        opener.assert_not_called()

    def test_report_host_without_link_swap_reads_the_bound_open_ssh_session(self):
        ssh_b, sessions = self._seed_passive_host_sessions()
        self._seed_passive_host_proof()
        sampled, started = [], []
        conn = self._report_conn()

        def start_time(remote, _pid):
            started.append(remote.label)
            return '333'

        def take_sample(remote, _pid, paths=None):
            sampled.append(remote.label)
            return {'t': 10}

        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                mock.patch.object(remote_trace, '_start_time', side_effect=start_time), \
                mock.patch.object(remote_trace, '_paths', return_value={}), \
                mock.patch.object(remote_trace, '_sql_variables', return_value={}), \
                mock.patch.object(health, 'take_sample', side_effect=[{'t': 10, 'status': {}},
                                                                       {'t': 11, 'status': {}}]), \
                mock.patch.object(self.metrics, 'take_sample', side_effect=take_sample), \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('opened')) as opener:
            finish = ui._report_host(conn, self._conn_dict(), self.workspace)
            result = finish({})

        self.assertEqual(result, {'family': {'family': 'host', 'status': 'ok'}})
        self.assertEqual(started, ['HOST-A', 'HOST-A', 'HOST-A'])
        self.assertEqual(sampled, ['HOST-A', 'HOST-A'])
        self.assertTrue(sessions[self.ssh['id']].alive())
        self.assertTrue(sessions[ssh_b['id']].alive())
        opener.assert_not_called()

    def _reset_passive_target(self, ssh_b):
        from test_remote_trace import _PassiveHostSession
        import threading
        self.profile = self.store.save('profile', {
            'name': 'db1-prod', 'host': 'db1.example', 'port': 3306, 'user': 'ops',
            'type': 'production', 'read_only': False,
        }, 'p1', password='db-secret-value-42', remember=True)
        current_link = self.store.remote_access_get('p1')
        rev = current_link['revision'] if current_link else None
        self.link = self.store.remote_access_save('p1', {
            'ssh_connection_id': self.ssh['id'], 'unit': 'mysql.service',
        }, rev)
        with sftp_api._CACHE_LOCK:
            sftp_api._SESSIONS.clear()
            for record, label in ((self.ssh, 'HOST-A'), (ssh_b, 'HOST-B')):
                checked = ssh_connections.get(self.store, record['id'])
                alias = remote_service._host_key_alias(checked)
                key = sftp_api.SessionCacheKey(sftp_api._cache_key(checked), True, alias)
                sftp_api._SESSIONS[key] = {
                    'session': _PassiveHostSession(label), 'idle': 1e18, 'timer': None, 'lock': threading.Lock(),
                }
        self._seed_passive_host_proof()

    def test_host_attach_refuses_drift_during_refresh_pid_start_time_and_paths(self):
        ssh_b, _sessions = self._seed_passive_host_sessions()
        self._seed_passive_host_proof()
        conn = self._report_conn()

        def relink():
            link = self.store.remote_access_get('p1')
            self.store.remote_access_save('p1', {'ssh_connection_id': ssh_b['id'],
                                                  'unit': 'mysql.service'}, link['revision'])

        def withdraw_consent():
            self.store.save('profile', dict(self.profile, read_only=True), 'p1')

        cases = (
            ('relink_in_refresh_pid', 'link_changed', lambda _c, _p: (relink(), 104)[1], None, None, [], 0),
            ('relink_none_pid_in_refresh_pid', 'link_changed', lambda _c, _p: (relink(), None)[1], None, None, [], 0),
            ('consent_in_refresh_pid', 'policy_changed', lambda _c, _p: (withdraw_consent(), 104)[1], None, None, [], 0),
            ('relink_in_start_time', 'link_changed', lambda _c, _p: 104,
             lambda r, _p: (relink(), '333')[1], None, ['HOST-A'], 0),
            ('relink_in_paths', 'link_changed', lambda _c, _p: 104, None,
             lambda _c: (relink(), {'datadir': '/var/lib/mysql'})[1], ['HOST-A'], 1),
        )
        for name, expected_code, pid_fn, st_fn, paths_fn, exp_started, exp_paths in cases:
            with self.subTest(case=name):
                self._reset_passive_target(ssh_b)
                started, paths_calls = [], []

                def start_time(remote, pid):
                    started.append(remote.label)
                    return st_fn(remote, pid) if st_fn else '333'

                def read_paths(c):
                    paths_calls.append(True)
                    return paths_fn(c) if paths_fn else {'datadir': '/var/lib/mysql'}

                with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                        mock.patch.object(remote_trace, '_refresh_pid', side_effect=pid_fn), \
                        mock.patch.object(remote_trace, '_start_time', side_effect=start_time), \
                        mock.patch.object(remote_trace, '_paths', side_effect=read_paths), \
                        mock.patch.object(ssh_connections, 'open_session',
                                          side_effect=AssertionError('opened')) as opener:
                    with self.assertRaises(remote_actions.RemoteActionRefusal) as raised:
                        ui._host_attach(conn, self._conn_dict(), self.workspace)
                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual(started, exp_started)
                self.assertEqual(len(paths_calls), exp_paths)
                opener.assert_not_called()

        self._reset_passive_target(ssh_b)
        started = []
        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                mock.patch.object(remote_trace, '_start_time',
                                  side_effect=lambda remote, _pid: (started.append(remote.label), '333')[1]), \
                mock.patch.object(remote_trace, '_paths', return_value={'datadir': '/var/lib/mysql'}), \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('opened')) as opener:
            attached = ui._host_attach(conn, self._conn_dict(), self.workspace)
        self.assertIsNotNone(attached)
        self.assertEqual(attached[1:], (104, {'datadir': '/var/lib/mysql'}, '333'))
        self.assertEqual(started, ['HOST-A'])
        opener.assert_not_called()

    def test_host_second_sample_refuses_drift_during_refresh_pid_without_reading_proc(self):
        ssh_b, _sessions = self._seed_passive_host_sessions()
        self._seed_passive_host_proof()
        conn = self._report_conn()

        def relink():
            link = self.store.remote_access_get('p1')
            self.store.remote_access_save('p1', {'ssh_connection_id': ssh_b['id'],
                                                  'unit': 'mysql.service'}, link['revision'])

        def withdraw_consent():
            self.store.save('profile', dict(self.profile, read_only=True), 'p1')

        def attach():
            self._reset_passive_target(ssh_b)
            with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                    mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                    mock.patch.object(remote_trace, '_start_time', return_value='333'), \
                    mock.patch.object(remote_trace, '_paths', return_value={'datadir': '/var/lib/mysql'}):
                return ui._host_attach(conn, self._conn_dict(), self.workspace)

        cases = (
            ('pre_sample_relink', 'link_changed', 'pre', relink, False, [], []),
            ('pre_sample_consent', 'policy_changed', 'pre', withdraw_consent, False, [], []),
            ('post_sample_relink', 'link_changed', 'post', relink, False, ['HOST-A'], ['HOST-A']),
            ('post_sample_consent', 'policy_changed', 'post', withdraw_consent, False, ['HOST-A'], ['HOST-A']),
            ('post_sample_start_time_relink', 'link_changed', 'post_start_time', relink,
             False, ['HOST-A', 'HOST-A'], ['HOST-A']),
        )
        for name, expected_code, stage, mutator, _ok, exp_started, exp_sampled in cases:
            with self.subTest(case=name):
                attached = attach()
                started, sampled = [], []
                pid_calls = [0]
                st_calls = [0]

                def refresh_pid(_conn, _proof):
                    pid_calls[0] += 1
                    if (stage == 'pre' and pid_calls[0] == 1) or (stage == 'post' and pid_calls[0] == 2):
                        mutator()
                    return 104

                def start_time(remote, _pid):
                    st_calls[0] += 1
                    started.append(remote.label)
                    if stage == 'post_start_time' and st_calls[0] == 2:
                        mutator()
                    return '333'

                def take_sample(remote, _pid, paths=None):
                    sampled.append(remote.label)
                    return {'t': 10}

                with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                        mock.patch.object(remote_trace, '_refresh_pid', side_effect=refresh_pid), \
                        mock.patch.object(remote_trace, '_start_time', side_effect=start_time), \
                        mock.patch.object(self.metrics, 'take_sample', side_effect=take_sample), \
                        mock.patch.object(ssh_connections, 'open_session',
                                          side_effect=AssertionError('opened')) as opener:
                    with self.assertRaises(remote_actions.RemoteActionRefusal) as raised:
                        ui._host_second_sample(conn, self.workspace, attached, 'p1')
                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual(started, exp_started)
                self.assertEqual(sampled, exp_sampled)
                opener.assert_not_called()

        attached = attach()
        started, sampled = [], []
        with mock.patch.object(self.metrics, 'session_for', real_host_metrics.session_for), \
                mock.patch.object(remote_trace, '_refresh_pid', return_value=104), \
                mock.patch.object(remote_trace, '_start_time',
                                  side_effect=lambda remote, _pid: (started.append(remote.label), '333')[1]), \
                mock.patch.object(self.metrics, 'take_sample',
                                  side_effect=lambda remote, _pid, paths=None: (sampled.append(remote.label), {'t': 10})[1]), \
                mock.patch.object(ssh_connections, 'open_session', side_effect=AssertionError('opened')) as opener:
            sample = ui._host_second_sample(conn, self.workspace, attached, 'p1')
        self.assertEqual(sample, {'t': 10})
        self.assertEqual(started, ['HOST-A', 'HOST-A'])
        self.assertEqual(sampled, ['HOST-A'])
        opener.assert_not_called()

    def test_report_host_spans_the_report_and_passes_sql_rates(self):
        self._record_proof()
        self._establish_session_proof()
        conn = self._report_conn()
        samples = [{'t': 100.0, 'status': {'Questions': '10'}}, {'t': 110.0, 'status': {'Questions': '60'}}]
        with mock.patch.object(health, 'read_variables', return_value={'max_connections': '100'}), \
                mock.patch.object(health, '_rows', return_value=[['back_log', '151']]), \
                mock.patch.object(health, 'take_sample', side_effect=samples):
            finish = ui._report_host(conn, self._conn_dict(), self.workspace)
            self.assertTrue(callable(finish))
            # The first host sample is taken before the report's views run.
            self.assertEqual(self.metrics.take_sample.call_count, 1)
            result = finish({})
        self.assertEqual(result, {'family': {'family': 'host', 'status': 'ok'}})
        self.assertEqual(self.metrics.take_sample.call_count, 2)
        sql = self.rules.host_family.call_args[0][1]
        self.assertEqual(sql['status_rates']['Questions'], 5)
        self.assertEqual(sql['variables']['max_connections'], '100')
        self.session_opener.assert_not_called()

    def test_report_host_session_closing_mid_report_is_unknown_not_an_error(self):
        self._record_proof()
        self._establish_session_proof()
        conn = self._report_conn()
        samples = [{'t': 100.0, 'status': {}}, {'t': 110.0, 'status': {}}]
        with mock.patch.object(health, 'read_variables', return_value={}), \
                mock.patch.object(health, '_rows', return_value=[['back_log', '151']]), \
                mock.patch.object(health, 'take_sample', side_effect=samples):
            finish = ui._report_host(conn, self._conn_dict(), self.workspace)
            self.metrics.cached_session.return_value = None
            result = finish({})
        self.assertEqual(result['state'], 'no_session')
        self.assertIn('SSH session closed', result['reason'])
        self.session_opener.assert_not_called()

    def test_health_missing_saved_proof_retains_sql_health(self):
        with mock.patch.object(health, 'health_report', return_value={'schema_version': 'health-1.0'}):
            result = ui._health_host_response(mock.Mock(), {'connection': self._conn_dict(), 'interval': 5}, self.workspace)
        self.assertEqual(result['host']['state'], 'no_session')
        self.assertIn('Start a collection in Workload > OS and eBPF', result['host']['reason'])
        self.session_opener.assert_not_called()
        self.assertFalse(self.ro_cmds)

    def read_host(self, open_session=True, sql=None):
        """POST /api/remote/host with the SQL readers and the wait patched."""
        sql = sql or [{'t': 100.0, 'status': {'Questions': '10'}}, {'t': 105.0, 'status': {'Questions': '30'}}]
        with mock.patch.object(remote_trace.read_cancel, 'wait') as wait, \
                mock.patch.object(remote_trace, '_paths', return_value={'datadir': '/var/lib/mysql'}), \
                mock.patch.object(remote_trace.time, 'time', return_value=11.0), \
                mock.patch.object(health, 'read_variables', return_value={'max_connections': '100'}), \
                mock.patch.object(health, 'take_sample', side_effect=sql), \
                mock.patch.object(health, '_rows', return_value=[['back_log', '151']]):
            status, result = self.post('/api/remote/host', {'connection': self._conn_dict(), 'interval': 5,
                                                            'open': open_session})
        return status, result, wait

    def test_explicit_host_read_opens_session_and_returns_family_and_readiness(self):
        # No session open yet: Start is the click that opens it.
        self.metrics.cached_session.return_value = None
        status, result, wait = self.read_host()
        self.assertEqual(status, 200, result)
        self.session_opener.assert_called_once_with(self.store, self.ssh['id'])
        self.assertEqual(set(result), {'host', 'family', 'readiness'})
        # Two samples, each under its own lease; the wait holds none.
        self.assertEqual([c[0][1] for c in self.metrics.take_sample.call_args_list], [104, 104])
        self.assertEqual([c[1].get('open_new', False) for c in self.metrics.session_for.call_args_list[-2:]],
                         [True, False])
        wait.assert_called_once()
        self.assertEqual(result['host']['ebpf'], result['readiness']['ebpf'])
        # The Host view gets Health's SQL cross-checks over the same window.
        sql = self.rules.host_family.call_args[0][1]
        self.assertEqual(sql['status_rates']['Questions'], 4)
        self.assertEqual(sql['variables']['max_connections'], '100')
        # Topped up beyond Health's own few variables (host_rules.SQL_VARIABLES).
        self.assertEqual(sql['variables']['back_log'], '151')

    def test_refresh_all_read_never_signs_in(self):
        self.metrics.cached_session.return_value = None
        status, result, _wait = self.read_host(open_session=False)
        self.assertEqual(status, 400, result)
        self.assertEqual(result.get('code'), 'no_session', result)
        self.session_opener.assert_not_called()
        self.metrics.take_sample.assert_not_called()

    def test_open_must_be_a_boolean(self):
        for value in ('true', 1, None):
            with self.subTest(value=value):
                status, result, _wait = self.read_host(open_session=value)
                self.assertEqual(status, 400, result)
        self.session_opener.assert_not_called()

    def test_host_read_needs_no_bpftrace_or_sudo(self):
        self.ebpf = {'bpftrace': None, 'btf': False, 'sudo': {'status': 'denied'}, 'root_login': False}
        status, result, _wait = self.read_host()
        self.assertEqual(status, 200, result)
        self.assertEqual(result['readiness']['state'], 'unavailable')
        self.assertEqual(self.metrics.take_sample.call_count, 2)

    def test_host_read_reuses_an_open_session(self):
        for open_session in (True, False):
            with self.subTest(open=open_session):
                self.metrics.take_sample.side_effect = [{'t': 10}, {'t': 15}]
                status, result, _wait = self.read_host(open_session=open_session)
                self.assertEqual(status, 200, result)
        self.session_opener.assert_not_called()


class HostFamilyRestoreMetricsTests(unittest.TestCase):
    """A saved password equal to a status word leaves metric codes intact."""

    def test_metric_status_and_group_survive_redaction(self):
        from myflames import remote_trace
        family = {"family": "host", "status": "ok",
                  "diagnostics": [{"key": "cpu_steal", "status": "ok", "verdict": "ok here"}],
                  "metrics": [{"key": "cpu_busy", "group": "host", "status": "ok", "label": "CPU ok"},
                              {"key": "swap", "group": "host", "status": "info", "label": "Swap"}]}
        shown = remote_trace._redact_value(family, ["ok", "host", "info"])
        remote_trace._restore_host_family_facts(shown, family)
        self.assertEqual([m["status"] for m in shown["metrics"]], ["ok", "info"])
        self.assertEqual([m["group"] for m in shown["metrics"]], ["host", "host"])
        self.assertNotIn("ok", shown["metrics"][0]["label"].split())
        self.assertNotIn("ok", shown["diagnostics"][0]["verdict"].split())
