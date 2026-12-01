#!/usr/bin/env python3
"""Regenerate apps/desktop/requirements-build.txt, fully pinned and hashed.

Reads the PyInstaller pin from the current requirements-build.txt (or
--pyinstaller X.Y.Z), resolves the dependency closure from PyPI's JSON API for
the two release build environments (macOS arm64 and Windows x64, both CPython
3.14), and writes every pin with the sha256 of every file pip may download for
it (every wheel of the release plus its sdist), so the build installs with
pip install --require-hashes. Stdlib only, Python 3.7+.

    python3 scripts/resolve_build_requirements.py
    python3 scripts/resolve_build_requirements.py --pyinstaller 6.22.3
"""
import argparse
import json
import re
import sys
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = ROOT / 'apps' / 'desktop' / 'requirements-build.txt'

# The release build environments (workflows pin Python 3.14 on both; the
# release preflight refuses anything older). A requirement whose marker matches
# either environment belongs to the file.
ENVIRONMENTS = (
    {'python_version': '3.14', 'sys_platform': 'darwin', 'os_name': 'posix', 'platform_machine': 'arm64'},
    {'python_version': '3.14', 'sys_platform': 'win32', 'os_name': 'nt', 'platform_machine': 'AMD64'},
)

REQUIREMENT_RE = re.compile(
    r'^([A-Za-z0-9][A-Za-z0-9_.-]*)\s*(?:\[[^\]]*\])?\s*([^;]*?)\s*(?:;\s*(.*))?$')
CLAUSE_RE = re.compile(r'^(==|!=|<=|>=|<|>|~=)\s*(\S+)$')
CONDITION_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_.]*)\s*(==|!=|<=|>=|<|>)\s*"([^"]*)"$')


def fetch_json(url):
    with urlopen(url) as response:
        return json.loads(response.read().decode('utf-8'))


def version_key(text):
    """Numeric parts only; pre-releases return None and are never selected."""
    if re.search(r'(?i)(a|b|rc|dev|post)\d*$', re.sub(r'^[\d.]+', '', text)):
        return None
    parts = re.findall(r'\d+', text)
    if not parts:
        return None
    return tuple(int(part) for part in parts)


def _padded(left, right):
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)), right + (0,) * (width - len(right))


def compare(left, right):
    left, right = _padded(left, right)
    return (left > right) - (left < right)


def parse_specifier(text):
    clauses = []
    for piece in (text or '').split(','):
        piece = piece.strip()
        if not piece:
            continue
        match = CLAUSE_RE.match(piece)
        if not match:
            raise ValueError('unsupported requirement clause: {!r}'.format(piece))
        key = version_key(match.group(2))
        if key is None:
            raise ValueError('unsupported version in clause: {!r}'.format(piece))
        clauses.append((match.group(1), key))
    return clauses


def satisfies(key, clauses):
    for op, wanted in clauses:
        order = compare(key, wanted)
        ok = {'==': order == 0, '!=': order != 0, '<': order < 0, '<=': order <= 0,
              '>': order > 0, '>=': order >= 0,
              '~=': order >= 0 and key[:len(wanted) - 1] == wanted[:-1]}[op]
        if not ok:
            return False
    return True


def marker_matches(marker, env):
    """The small marker subset PyPI metadata uses here: and/or of VAR op "value"."""
    if not marker:
        return True
    for alternative in re.split(r'\s+or\s+', marker):
        conditions = re.split(r'\s+and\s+', alternative.strip('() '))
        results = []
        for condition in conditions:
            match = CONDITION_RE.match(condition.strip().strip('() '))
            if not match:
                raise ValueError('unsupported marker condition: {!r}'.format(condition))
            variable, op, wanted = match.groups()
            if variable == 'extra':
                results.append(False)  # The build installs no extras.
                continue
            if variable not in env:
                raise ValueError('unsupported marker variable: {!r}'.format(variable))
            actual = env[variable]
            if variable == 'python_version':
                order = compare(version_key(actual), version_key(wanted))
                results.append({'==': order == 0, '!=': order != 0, '<': order < 0,
                                '<=': order <= 0, '>': order > 0, '>=': order >= 0}[op])
            else:
                if op == '==':
                    results.append(actual == wanted)
                elif op == '!=':
                    results.append(actual != wanted)
                else:
                    raise ValueError('unsupported marker operator in {!r}'.format(condition))
        if all(results):
            return True
    return False


def newest_release(name, clauses):
    """The newest non-prerelease version satisfying the merged specifiers and Python 3.14."""
    index = fetch_json('https://pypi.org/pypi/{}/json'.format(name))
    candidates = []
    for version, files in (index.get('releases') or {}).items():
        key = version_key(version)
        if key is None or not files or not satisfies(key, clauses):
            continue
        requires_python = next((entry.get('requires_python') for entry in files
                                if entry.get('requires_python')), None)
        if requires_python and not satisfies(version_key('3.14'), parse_specifier(requires_python)):
            continue
        candidates.append((key, version))
    if not candidates:
        raise ValueError('no PyPI release of {} satisfies {}'.format(name, clauses))
    return max(candidates)[1]


def release_files(name, version):
    """Every file pip may download for the pin: each wheel and the sdist, with sha256."""
    data = fetch_json('https://pypi.org/pypi/{}/{}/json'.format(name, version))
    files = []
    for entry in data.get('urls') or []:
        if entry.get('packagetype') not in ('bdist_wheel', 'sdist'):
            continue
        digest = (entry.get('digests') or {}).get('sha256')
        if not digest:
            raise ValueError('{} {} has no sha256 on PyPI'.format(name, entry.get('filename')))
        files.append((entry['filename'], digest))
    if not files:
        raise ValueError('{} {} has no wheels or sdist on PyPI'.format(name, version))
    return sorted(files)


def resolve(pyinstaller_version):
    """The dependency closure: name -> (version, context markers, specifier clauses)."""
    wanted = {}

    def require(name, specifier, context):
        entry = wanted.setdefault(name.lower(), {'name': name, 'specifier': [], 'contexts': set()})
        entry['specifier'].extend(parse_specifier(specifier))
        entry['contexts'].add(context)  # '' means an environment needs it unconditionally.

    def requirements_of(name, version):
        data = fetch_json('https://pypi.org/pypi/{}/{}/json'.format(name, version))
        return data['info'].get('requires_dist') or []

    require('PyInstaller', '==' + pyinstaller_version, '')
    resolved = {}
    expanded = {}  # package key -> contexts snapshot at the last dependency expansion
    queue = ['pyinstaller']
    while queue:
        key = queue.pop(0)
        entry = wanted[key]
        version = newest_release(entry['name'], entry['specifier'])
        if resolved.get(key) not in (None, version):
            raise ValueError('{} resolves to both {} and {}'.format(entry['name'], resolved[key], version))
        resolved[key] = version
        snapshot = frozenset(entry['contexts'])
        if expanded.get(key) == snapshot:
            continue
        expanded[key] = snapshot
        for line in requirements_of(entry['name'], version):
            match = REQUIREMENT_RE.match(line)
            if not match:
                raise ValueError('cannot parse requirement {!r} of {}'.format(line, entry['name']))
            dep_name, specifier, marker = match.groups()
            if 'extra' in (marker or ''):
                continue
            if not any(marker_matches(marker, env) for env in ENVIRONMENTS):
                continue
            before = wanted.get(dep_name.lower())
            size = (len(before['contexts']), len(before['specifier'])) if before else (-1, -1)
            for context in entry['contexts']:
                child_context = '({}) and ({})'.format(context, marker) if context and marker else (marker or context)
                require(dep_name, specifier, child_context)
            now = wanted[dep_name.lower()]
            if (len(now['contexts']), len(now['specifier'])) != size:
                queue.append(dep_name.lower())
    return {key: (version, wanted[key]['contexts']) for key, version in resolved.items()}


def render(closure):
    lines = [
        '# Build tooling only; the myflames Python core remains stdlib-only.',
        '# The full dependency closure of the PyInstaller pin below, resolved from',
        '# PyPI for the release build platforms (macOS arm64 and Windows x64, both',
        '# CPython 3.14) with the sha256 of every wheel and sdist pip may download.',
        '# Install with: pip install --require-hashes -r requirements-build.txt',
        '# Regenerate after bumping the PyInstaller pin:',
        '#   python3 scripts/resolve_build_requirements.py',
    ]
    order = sorted(closure, key=lambda key: (key != 'pyinstaller', key))
    for key in order:
        version, contexts = closure[key]
        name = 'PyInstaller' if key == 'pyinstaller' else key
        marker = ''
        if contexts and '' not in contexts:
            marker = ' ; ' + (' or '.join('(%s)' % context for context in sorted(contexts)))
        files = release_files(name, version)
        lines.append('{}=={}{} \\'.format(name, version, marker))
        lines.extend('    --hash=sha256:{}{}'.format(digest, ' \\' if i + 1 < len(files) else '')
                     for i, (_, digest) in enumerate(files))
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--pyinstaller', help='PyInstaller version to pin (default: the current pin)')
    parser.add_argument('--output', type=Path, default=REQUIREMENTS)
    args = parser.parse_args(argv)
    pin = args.pyinstaller
    if pin is None:
        match = re.search(r'(?m)^PyInstaller==([0-9.]+)', args.output.read_text(encoding='utf-8'))
        if not match:
            raise ValueError('no PyInstaller pin in {}; pass --pyinstaller'.format(args.output))
        pin = match.group(1)
    closure = resolve(pin)
    text = render(closure)
    args.output.write_text(text, encoding='utf-8')
    sys.stdout.write('{}: {} packages pinned and hashed for PyInstaller {}\n'.format(
        args.output, len(closure), pin))
    for key in sorted(closure):
        sys.stdout.write('  {}=={}\n'.format(key, closure[key][0]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
