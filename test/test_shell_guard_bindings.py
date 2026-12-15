"""Bindings of the MySQL Shell session guard after module cut A4.

The guard, the ClusterSet version check and their helpers live in
myflames/shell_guard.py; cluster and cluster_shell import the names back.
A patch on cluster.X or cluster_shell.X replaces only that module's binding,
while target_session_guard, reviewed_writes.plan_verdict and
reviewed_writes.session_guard read shell_guard's. Such a patch would leave
the guard untouched and the test passing for the wrong reason, so these
tests keep the bindings identical and fail on a patch that reaches only the
old module.
"""
import ast
import unittest
from pathlib import Path

from myflames import cluster, cluster_shell, shell_guard

OLD_MODULES = ('myflames.cluster', 'myflames.cluster_shell')
NEW_MODULE = 'myflames.shell_guard'
TEST_DIR = Path(__file__).resolve().parent


def shell_guard_names():
    """The top-level names shell_guard defines."""
    tree = ast.parse(Path(shell_guard.__file__).read_text(encoding='utf-8'))
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return names


def _string(node):
    value = getattr(node, 'value', getattr(node, 's', None))
    return value if isinstance(value, str) else None


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return '.'.join(reversed(parts))


def _aliases(tree):
    """Local names bound to myflames modules by the file's imports."""
    out = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == 'myflames':
            for alias in node.names:
                out[alias.asname or alias.name] = 'myflames.' + alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith('myflames.') and alias.asname:
                    out[alias.asname] = alias.name
    return out


def _module(node, aliases):
    """The myflames module an expression names, or None."""
    text = _string(node) or _dotted(node)
    if not text:
        return None
    head, _, rest = text.partition('.')
    if head in aliases:
        return aliases[head] + ('.' + rest if rest else '')
    return text if text.startswith('myflames.') else None


def patched_targets(source):
    """(module, name) pairs that mock.patch, patch.object, patch.multiple,
    setattr or an attribute assignment in *source* replace on a myflames
    module."""
    tree = ast.parse(source)
    aliases = _aliases(tree)
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute):
                    module = _module(target.value, aliases)
                    if module:
                        found.add((module, target.attr))
            continue
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = _dotted(node.func) or ''
        if func == 'patch' or func.endswith('.patch'):
            target = _string(node.args[0])
            if target and '.' in target:
                found.add(tuple(target.rsplit('.', 1)))
        elif func.endswith('patch.object') or func == 'setattr':
            module, name = _module(node.args[0], aliases), (_string(node.args[1]) if len(node.args) > 1 else None)
            if module and name:
                found.add((module, name))
        elif func.endswith('patch.multiple'):
            module = _module(node.args[0], aliases)
            if module:
                found.update((module, kw.arg) for kw in node.keywords if kw.arg)
    return found


class ShellGuardBindingsTest(unittest.TestCase):

    def test_every_name_cluster_and_cluster_shell_share_with_shell_guard_is_its_object(self):
        names = shell_guard_names()
        shared = 0
        for module in (cluster, cluster_shell):
            for name in sorted(names):
                if hasattr(module, name):
                    shared += 1
                    with self.subTest(module=module.__name__, name=name):
                        self.assertIs(getattr(module, name), getattr(shell_guard, name))
        # cluster takes back its 8 moved names plus the router guideline
        # attributes and the digest pattern; cluster_shell keeps 7.
        self.assertGreaterEqual(shared, 17)

    def test_a_patch_on_shell_guard_reaches_the_verdict_and_the_guard(self):
        from unittest import mock
        from myflames import reviewed_writes
        statement = shell_guard._shell_check_clusterset(shell_guard.SHELL_MIN_VERSION)
        plan = {"action": "check_clusterset", "statements": [statement]}
        self.assertEqual(reviewed_writes.plan_verdict("cluster", plan)["kind"], "read")
        with mock.patch.object(shell_guard, "SHELL_MIN_VERSION", (8, 0, 0)):
            with self.assertRaises(ValueError):
                reviewed_writes.plan_verdict("cluster", plan)
        spy = mock.Mock(wraps=shell_guard.target_session_guard)
        with mock.patch.object(shell_guard, "target_session_guard", spy):
            try:
                reviewed_writes.session_guard({"via": "mysqlsh", "expect": {
                    "server_identity": {"server_uuid": "3e11fa47-71ca-11e1-9e33-c80aa9429562"}}})
            except (TypeError, ValueError, KeyError):
                pass
        self.assertEqual(spy.call_count, 1)

    def test_no_test_patches_a_shell_guard_name_only_on_its_old_module(self):
        names = shell_guard_names()
        problems = []
        for path in sorted(TEST_DIR.glob('*.py')):
            pairs = patched_targets(path.read_text(encoding='utf-8'))
            for module, name in sorted(pairs):
                if module in OLD_MODULES and name in names and (NEW_MODULE, name) not in pairs:
                    problems.append('%s replaces %s.%s but not %s.%s, which the guard reads'
                                    % (path.name, module, name, NEW_MODULE, name))
        self.assertEqual(problems, [])

    def test_the_scan_sees_every_way_a_test_replaces_a_name(self):
        source = '\n'.join((
            'from unittest import mock',
            'from myflames import cluster as C, cluster_shell',
            'import myflames.shell_guard as SG',
            "mock.patch('myflames.cluster._split_address')",
            'mock.patch.object(C, "SHELL_MIN_VERSION", (8, 0, 0))',
            "mock.patch.object(cluster_shell, 'py_literal', wraps=cluster_shell.py_literal)",
            "mock.patch.multiple('myflames.cluster_shell', target_session_guard=None)",
            "setattr(C, '_py', None)",
            'C._ADDRESS = None',
            'self.store = None',
            "mock.patch.object(SG, 'py_literal')",
        ))
        self.assertEqual(patched_targets(source), {
            ('myflames.cluster', '_split_address'), ('myflames.cluster', 'SHELL_MIN_VERSION'),
            ('myflames.cluster_shell', 'py_literal'), ('myflames.cluster_shell', 'target_session_guard'),
            ('myflames.cluster', '_py'), ('myflames.cluster', '_ADDRESS'),
            ('myflames.shell_guard', 'py_literal'),
        })

    def test_a_patch_on_the_old_module_alone_is_reported_and_one_on_both_is_not(self):
        names = shell_guard_names()

        def report(source):
            pairs = patched_targets(source)
            return sorted('%s.%s' % pair for pair in pairs
                          if pair[0] in OLD_MODULES and pair[1] in names and (NEW_MODULE, pair[1]) not in pairs)

        alone = "from unittest import mock\nmock.patch('myflames.cluster.SHELL_MIN_VERSION', (8, 0, 0))\n"
        both = alone + "mock.patch('myflames.shell_guard.SHELL_MIN_VERSION', (8, 0, 0))\n"
        self.assertEqual(report(alone), ['myflames.cluster.SHELL_MIN_VERSION'])
        self.assertEqual(report(both), [])


if __name__ == '__main__':
    unittest.main()
