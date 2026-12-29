"""Selective host reads and compact series, using the existing host fake and fixtures."""
import copy
import itertools
import unittest

from myflames import host_metrics as hm, host_rules
from test_host_metrics import Clock, FakeRemote, PATHS, PID
from test_host_rules import make_mysql_sql

# Captured from the unmodified collector against plain_vm/s1.txt. This fixes
# the complete read order, including the two namespace validation reads.
FULL_READS = ['/proc/stat',
 '/proc/loadavg',
 '/proc/uptime',
 '/proc/meminfo',
 '/proc/vmstat',
 '/proc/pressure/cpu',
 '/proc/pressure/memory',
 '/proc/pressure/io',
 '/proc/1234/stat',
 '/proc/1234/status',
 '/proc/1234/oom_score_adj',
 '/proc/1234/limits',
 '/proc/1234/io',
 '/proc/sys/kernel/hostname',
 '/proc/sys/kernel/osrelease',
 '/etc/os-release',
 '/sys/kernel/mm/transparent_hugepage/enabled',
 '/sys/kernel/mm/transparent_hugepage/defrag',
 '/proc/sys/vm/swappiness',
 '/proc/sys/vm/dirty_ratio',
 '/proc/sys/vm/dirty_background_ratio',
 '/proc/sys/vm/dirty_bytes',
 '/proc/sys/vm/dirty_background_bytes',
 '/proc/sys/vm/overcommit_memory',
 '/proc/sys/vm/overcommit_ratio',
 '/proc/sys/net/core/somaxconn',
 '/proc/sys/net/ipv4/tcp_keepalive_time',
 '/proc/1234/net/snmp',
 '/proc/1234/net/netstat',
 '/proc/1234/net/tcp',
 '/proc/1234/net/tcp6',
 '/proc/net/tcp',
 '/proc/net/tcp6',
 '/proc/1234/mountinfo',
 '/proc/self/mountinfo',
 '/proc/1234/cgroup',
 '/sys/fs/cgroup/system.slice/mysql.service/cpu.stat',
 '/sys/fs/cgroup/system.slice/mysql.service/cpu.max',
 '/sys/fs/cgroup/system.slice/mysql.service/memory.max',
 '/sys/fs/cgroup/system.slice/mysql.service/memory.high',
 '/sys/fs/cgroup/system.slice/cpu.stat',
 '/sys/fs/cgroup/system.slice/cpu.max',
 '/sys/fs/cgroup/system.slice/memory.max',
 '/sys/fs/cgroup/system.slice/memory.high',
 '/sys/fs/cgroup/system.slice/mysql.service/memory.current',
 '/sys/fs/cgroup/system.slice/mysql.service/memory.events',
 '/proc/diskstats',
 '/sys/block/sda/queue/scheduler',
 '/sys/block/sda/queue/rotational',
 '/sys/block/sda/queue/read_ahead_kb',
 '/sys/block/sda/queue/write_cache',
 '/proc/1234/task/1234/stat',
 '/proc/1234/task/1250/stat',
 '/proc/1234/task/1301/stat',
 '/proc/1234/task/1302/stat',
 '/proc/1234/task/1234/status',
 '/proc/1234/task/1250/status',
 '/proc/1234/task/1301/status',
 '/proc/1234/task/1302/status']

ALWAYS = {'/proc/uptime', '/proc/1234/stat', '/proc/1234/limits',
          '/proc/sys/kernel/hostname', '/proc/sys/kernel/osrelease', '/etc/os-release'}
CGROUP_BASES = ('/sys/fs/cgroup/system.slice/mysql.service', '/sys/fs/cgroup/system.slice')
CGROUP_SETUP = {'/proc/self/mountinfo', '/proc/1234/cgroup'}
VM_SETTINGS = {
    '/proc/sys/vm/' + name for name in ('swappiness', 'dirty_ratio', 'dirty_background_ratio',
                                       'dirty_bytes', 'dirty_background_bytes', 'overcommit_memory',
                                       'overcommit_ratio')}
SECTION_READS = {
    'cpu': {'/proc/stat', '/proc/loadavg'} | CGROUP_SETUP | {
        base + '/' + name for base in CGROUP_BASES for name in ('cpu.stat', 'cpu.max')},
    'memory': {'/proc/meminfo', '/proc/vmstat', '/proc/1234/status', '/proc/1234/oom_score_adj',
               '/sys/kernel/mm/transparent_hugepage/enabled', '/sys/kernel/mm/transparent_hugepage/defrag',
               CGROUP_BASES[0] + '/memory.current', CGROUP_BASES[0] + '/memory.events'} | CGROUP_SETUP | {
        base + '/' + name for base in CGROUP_BASES for name in ('memory.max', 'memory.high')} | VM_SETTINGS,
    'pressure': {'/proc/pressure/' + name for name in ('cpu', 'memory', 'io')} | VM_SETTINGS,
    'disks': {'/proc/1234/io', '/proc/1234/mountinfo', '/proc/self/mountinfo', '/proc/diskstats'} | {
        '/sys/block/sda/queue/' + name for name in ('scheduler', 'rotational', 'read_ahead_kb', 'write_cache')},
    'network': {'/proc/1234/net/' + name for name in ('snmp', 'netstat', 'tcp', 'tcp6')} | {
        '/proc/net/tcp', '/proc/net/tcp6', '/proc/sys/net/core/somaxconn', '/proc/sys/net/ipv4/tcp_keepalive_time'},
    'threads': {'/proc/1234/task/%d/%s' % (tid, name)
                for tid in (1234, 1250, 1301, 1302) for name in ('stat', 'status')},
}
POINT_KEYS = {
    'cpu': {'cpu_busy_pct', 'cpu_iowait_pct', 'cpu_steal_pct', 'load1'},
    'memory': {'mem_available_bytes', 'swap_pages_per_s', 'mysqld_rss_bytes'},
    'pressure': {'psi_cpu_pct', 'psi_memory_pct', 'psi_io_pct'},
    'disks': {'disks'},
    'network': {'retrans_per_s', 'listen_overflows_per_s', 'listen_drops_per_s'},
    'threads': {'threads'},
}
DISK_KEYS = {'util_pct', 'read_await_ms', 'write_await_ms', 'read_kib_per_s', 'write_kib_per_s'}


def sample_pair(sections=None, remote=None, start=1766080000.0, interval=10.0):
    remote = remote or FakeRemote('plain_vm')
    clock = Clock(start)
    first = hm.take_sample(remote, PID, PATHS, clock=clock, sections=sections)
    remote.advance()
    clock.sleep(interval)
    second = hm.take_sample(remote, PID, PATHS, clock=clock, sections=sections)
    return first, second, remote


class TestHostSections(unittest.TestCase):
    def test_single_section_reads_only_its_sources_and_keeps_identity(self):
        for section in hm.SECTIONS:
            with self.subTest(section=section):
                remote = FakeRemote('plain_vm')
                allowed = ALWAYS | SECTION_READS[section]
                # Any accidental read of another section becomes a permission failure.
                for snapshot in remote.snapshots:
                    snapshot['errors'].update({path: 'permission' for path in FULL_READS if path not in allowed})
                first, second, remote = sample_pair([section], remote)
                self.assertEqual(set(remote.reads), allowed)
                self.assertEqual(remote.listings, ['/proc/1234/task'] * 2 if section == 'threads' else [])
                self.assertEqual(remote.statvfs_calls, ['/'] * 2 if section == 'disks' else [])
                self.assertEqual(remote.lstats, [])
                for sample in (first, second):
                    self.assertEqual(sample['sections'], [section])
                    self.assertEqual(sample['pid'], PID)
                    self.assertEqual(sample['proc']['starttime'], 5678901)
                    self.assertEqual(sample['limits']['open_files']['soft'], 10000)
                    self.assertEqual(sample['unreadable'], [])
                    self.assertEqual(sample['notes'], [])
                report = hm.compare(first, second, thread_note='Thread names came from SQL.')
                self.assertEqual(report['sections'], [section])
                self.assertEqual(report['unreadable'], [])
                self.assertEqual(report['mysqld']['pid'], PID)
                self.assertEqual(report['mysqld']['start_ticks'], 5678901)
                self.assertEqual(len(report['notes']), int(section in ('memory', 'network', 'threads')))
                if section != 'memory':
                    self.assertIsNone(report['memory']['major_faults_per_s'])
                    self.assertIsNone(report['mysqld']['rss_anon_bytes'])
                if section != 'cpu':
                    self.assertIsNone(report['cpu']['idle_pct'])
                    self.assertIsNone(report['cgroup']['cpu']['max'])
                    self.assertEqual(report['cgroup']['cpu']['max_state'], 'unknown')
                if section != 'network':
                    self.assertIsNone(report['network']['listen']['port'])
                point = hm.series_point(report, first['t'])
                self.assertEqual(set(point), {'at', 's'} | POINT_KEYS[section])
                self.assertEqual(point['at'], report['read_at'])
                self.assertEqual(point['s'], 10.0)
                family = host_rules.host_family(report, make_mysql_sql())
                expected = {key for key, needs in host_rules.CHECK_SECTIONS.items() if needs <= {section}}
                self.assertEqual({d['key'] for d in family['diagnostics']}, expected)
                self.assertEqual(family['status'], host_rules._worst_status(family['diagnostics']))
                self.assertTrue(all(d['status'] != 'unknown' for d in family['diagnostics']))
                self.assertTrue(all(m['status'] != 'unknown' for m in family['metrics']))

    def test_all_sections_preserve_original_reads_in_order(self):
        baseline = None
        for selection in (None, hm.SECTIONS, tuple(reversed(hm.SECTIONS))):
            remote = FakeRemote('plain_vm')
            sample = hm.take_sample(remote, PID, PATHS, clock=Clock(), sections=selection)
            self.assertEqual(remote.reads, FULL_READS)
            self.assertEqual(remote.listings, ['/proc/1234/task'])
            self.assertEqual(remote.statvfs_calls, ['/'])
            if baseline is None:
                baseline = sample
            else:
                self.assertEqual(sample, baseline)

    def test_all_combinations_compare_and_project_exact_keys(self):
        for size in range(1, len(hm.SECTIONS) + 1):
            for sections in itertools.combinations(hm.SECTIONS, size):
                with self.subTest(sections=sections):
                    first, second, _ = sample_pair(sections)
                    report = hm.compare(first, second)
                    expected = {'at', 's'}.union(*(POINT_KEYS[name] for name in sections))
                    self.assertEqual(set(hm.series_point(report, first['t'])), expected)

    def test_invalid_selections_refused_before_any_remote_read(self):
        for bad in ([], (), '', 'cpu', ['bogus'], ['cpu', 'cpu'], ['cpu', 1], [[]], True, 4, {}):
            with self.subTest(selection=bad):
                remote = FakeRemote('plain_vm')
                with self.assertRaises(ValueError):
                    hm.take_sample(remote, PID, PATHS, clock=Clock(), sections=bad)
                self.assertEqual(remote.reads, [])
                self.assertEqual(remote.listings, [])

    def test_compare_refuses_different_sections_but_accepts_reordered_and_legacy_samples(self):
        first, second, _ = sample_pair(['cpu', 'memory'])
        second['sections'] = ['memory', 'cpu']
        self.assertEqual(hm.compare(first, second)['sections'], ['cpu', 'memory'])
        second['sections'] = ['cpu']
        with self.assertRaises(ValueError):
            hm.compare(first, second)
        first, second, _ = sample_pair()
        first.pop('sections')
        second.pop('sections')
        self.assertEqual(hm.compare(first, second)['sections'], list(hm.SECTIONS))

    def test_missing_process_identity_is_safe_for_every_selection(self):
        for section in hm.SECTIONS:
            remote = FakeRemote('plain_vm')
            for snapshot in remote.snapshots:
                snapshot['errors']['/proc/1234/stat'] = 'permission'
            first, second, _ = sample_pair([section], remote)
            report = hm.compare(first, second)
            self.assertEqual(report['mysqld']['pid'], PID)
            self.assertIsNone(report['mysqld']['start_ticks'])
            hm.series_point(report, first['t'])

    def test_unselected_network_disk_and_cgroup_notes_are_not_emitted(self):
        remote = FakeRemote('plain_vm')
        remote.current['files']['/proc/1234/cgroup'] = '2:cpu:/legacy\n'
        sample = hm.take_sample(remote, PID, paths={}, clock=Clock(), sections=['pressure'])
        self.assertEqual(sample['notes'], [])
        self.assertEqual(sample['unreadable'], [])

    def test_all_diagnostic_dependencies_match_full_report_both_ways(self):
        first, second, _ = sample_pair()
        report = hm.compare(first, second)
        full = host_rules.host_family(report, make_mysql_sql())
        self.assertEqual(len(host_rules.CHECK_SECTIONS), 24)
        self.assertEqual(set(host_rules.CHECK_SECTIONS), {d['key'] for d in full['diagnostics']})
        self.assertTrue(all(isinstance(v, frozenset) and v <= set(hm.SECTIONS)
                            for v in host_rules.CHECK_SECTIONS.values()))
        legacy = copy.deepcopy(report)
        del legacy['sections']
        self.assertEqual(full, host_rules.host_family(legacy, make_mysql_sql()))
        self.assertEqual(host_rules.CHECK_SECTIONS['open_files_limit_vs_os'], frozenset())
        self.assertEqual(host_rules.CHECK_SECTIONS['memory_pressure'], frozenset(('pressure',)))
        for key in ('memory_available', 'swap_activity', 'mysqld_rss'):
            self.assertEqual(host_rules.CHECK_SECTIONS[key], frozenset(('memory',)))
        self.assertEqual(host_rules.CHECK_SECTIONS['threads_running_vs_cpus'], frozenset(('cpu',)))
        for key in ('tmp_disk_tables_vs_tmpdir', 'flush_method_vs_filesystem', 'fsyncs_vs_device_latency'):
            self.assertEqual(host_rules.CHECK_SECTIONS[key], frozenset(('disks',)))


class TestHostSeriesPoint(unittest.TestCase):
    def test_values_and_fractional_elapsed_time(self):
        first, second, _ = sample_pair(start=1766080000.27, interval=10.36)
        report = hm.compare(first, second)
        point = hm.series_point(report, first['t'])
        self.assertEqual(point['s'], 10.4)
        self.assertEqual(point['cpu_busy_pct'], round(100 - report['cpu']['idle_pct'], 1))
        self.assertEqual(point['load1'], report['cpu']['loadavg'][0])
        self.assertEqual(point['mysqld_rss_bytes'],
                         report['mysqld']['rss_anon_bytes'] + report['mysqld']['rss_file_bytes'])
        self.assertEqual(point['swap_pages_per_s'], round(report['memory']['swap_in_per_s'] +
                                                       report['memory']['swap_out_per_s'], 1))
        for resource in ('cpu', 'memory', 'io'):
            self.assertEqual(point['psi_' + resource + '_pct'], report['pressure'][resource]['some_pct'])
        self.assertEqual(set(point['disks']['sda2']), DISK_KEYS)

    def test_network_rates_use_the_netstat_read_interval(self):
        first, second, _ = sample_pair(['network'])
        first['times']['/proc/1234/net/netstat'] = first['t'] + 3
        second['times']['/proc/1234/net/netstat'] = second['t'] + 5
        second['net']['listen_overflows'] = first['net']['listen_overflows'] + 24
        second['net']['listen_drops'] = first['net']['listen_drops'] + 36
        point = hm.series_point(hm.compare(first, second), first['t'])
        self.assertEqual(point['listen_overflows_per_s'], 2.0)
        self.assertEqual(point['listen_drops_per_s'], 3.0)

    def test_counter_resets_produce_nulls(self):
        first, second, _ = sample_pair()
        second['stat']['cpu'][0] = 0
        second['vmstat']['pswpin'] = 0
        second['psi']['cpu']['some']['total'] = 0
        for key in ('retrans_segs', 'listen_overflows', 'listen_drops'):
            second['net'][key] = 0
        second['disks'][0]['stats'] = [0] * len(second['disks'][0]['stats'])
        for thread in second['threads'].values():
            thread['ticks'] = 0
        point = hm.series_point(hm.compare(first, second), first['t'])
        for key in ('cpu_busy_pct', 'cpu_iowait_pct', 'cpu_steal_pct', 'swap_pages_per_s', 'psi_cpu_pct',
                    'retrans_per_s', 'listen_overflows_per_s', 'listen_drops_per_s'):
            self.assertIsNone(point[key], key)
        self.assertTrue(all(value is None for value in point['threads'].values()))
        self.assertTrue(all(value is None for value in point['disks']['sda2'].values()))

    def test_missing_values_stay_null_without_zero_substitution(self):
        first, second, _ = sample_pair()
        second['status']['rss_file_bytes'] = None
        second['meminfo']['MemAvailable'] = None
        second['vmstat']['pswpout'] = None
        second['loadavg'] = None
        second['psi']['io'] = None
        second['net']['retrans_segs'] = None
        point = hm.series_point(hm.compare(first, second), first['t'])
        for key in ('mysqld_rss_bytes', 'mem_available_bytes', 'swap_pages_per_s', 'load1', 'psi_io_pct',
                    'retrans_per_s'):
            self.assertIsNone(point[key], key)

    def test_restart_discards_process_rates_but_keeps_current_rss(self):
        first, second, _ = sample_pair()
        second['proc']['starttime'] += 1
        report = hm.compare(first, second)
        point = hm.series_point(report, first['t'])
        self.assertEqual(point['threads'], {})
        self.assertIsNone(report['mysqld']['io'])
        self.assertIsNone(report['memory']['major_faults_per_s'])
        self.assertIsNotNone(point['mysqld_rss_bytes'])
        self.assertIsNotNone(point['cpu_busy_pct'])

    def test_many_thread_kinds_keep_total_and_a_literal_other(self):
        for count in (12, 13, 45):
            with self.subTest(kinds=count):
                first, second, _ = sample_pair(['threads'])
                first['threads'], second['threads'] = {}, {}
                for i in range(count):
                    before = {'name': 'other' if i == 0 else 'kind%02d' % i, 'starttime': 1,
                              'ticks': 100, 'majflt': 0, 'vol': 0, 'invol': 0}
                    first['threads'][str(2000 + i)] = before
                    second['threads'][str(2000 + i)] = dict(before, ticks=110 + i * 10)
                report = hm.compare(first, second)
                point = hm.series_point(report, first['t'])
                self.assertLessEqual(len(point['threads']), 12)
                self.assertIn('other', point['threads'])
                self.assertEqual(sum(point['threads'].values()), sum(range(1, count + 1)))

    def test_unknown_thread_overflow_remains_unknown(self):
        first, second, _ = sample_pair(['threads'])
        report = hm.compare(first, second)
        report['threads_by_name'] = [{'name': 'kind%02d' % i, 'cpu_pct': None if i == 13 else 1.0,
                                     'threads': 1, 'measured': 0 if i == 13 else 1} for i in range(14)]
        point = hm.series_point(report, first['t'])
        self.assertEqual(len(point['threads']), 12)
        self.assertIsNone(point['threads']['other'])

    def test_two_disks_keep_partition_and_whole_device_separate(self):
        first, second, _ = sample_pair(['disks'])
        for sample in (first, second):
            disk = copy.deepcopy(sample['disks'][0])
            disk.update(device='dm-0', partition=None, name='dm-0', mount='/data',
                        identity={'major_minor': '253:0', 'name': 'dm-0'})
            disk['stats'] = [value * 2 for value in disk['stats']]
            sample['disks'].append(disk)
        point = hm.series_point(hm.compare(first, second), first['t'])
        self.assertEqual(set(point['disks']), {'sda2', 'dm-0'})
        for disk in point['disks'].values():
            self.assertEqual(set(disk), DISK_KEYS)
        self.assertEqual(point['disks']['dm-0']['read_kib_per_s'], 2 * point['disks']['sda2']['read_kib_per_s'])


if __name__ == '__main__':
    unittest.main()
