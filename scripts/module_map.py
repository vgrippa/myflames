#!/usr/bin/env python3
"""Module map loader, import graph scanner and layer violation checker.

Shared library imported as a sibling script by scripts/module_graph.py and
other tooling:

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import module_map

Public API (scripts/modules.json format version 1):
- load(root, path=None) -> ModuleMap; raises MapError(problems) listing every
  validation problem (MapReadError subclass for unreadable or invalid JSON).
- ModuleMap: .modules (ordered dict name -> Module), .full_run, .no_tests,
  .owner(relpath), .matches(relpath, globs), .tests_for(module),
  .suites_for(module).
- python_imports(root, errors=None) -> dict[file, set[file]]
- workspace_imports(root) -> dict[file, set[file]]
- violations(mmap, imports) -> list[Violation] (str(v) is the baseline line)
- dependents(mmap, module) -> list[str] (transitive feature dependents)

Stdlib only, Python 3.7+.
"""
import ast
from collections import deque, namedtuple
import fnmatch
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re

LAYERS = ("core", "platform", "feature", "shell", "tooling")
LAYER_ORDER = dict((name, idx) for idx, name in enumerate(LAYERS))

DEFAULT_MAP_RELPATH = "scripts/modules.json"
DEFAULT_BASELINE_RELPATH = "scripts/module_baseline.json"
SUITES_MANIFEST_RELPATH = "scripts/workspace-suites.json"

WORKSPACE_SOURCE_EXTS = frozenset((".ts", ".tsx", ".css", ".json"))
WORKSPACE_IMPORT_SCAN_EXTS = frozenset((".ts", ".tsx", ".js", ".mjs"))
SUITE_KINDS = frozenset(("suite", "live"))
SKIP_DIRS = frozenset(("__pycache__", "node_modules", ".git"))

Module = namedtuple(
    "Module",
    ("name", "layer", "description", "depends", "python", "workspace", "scripts", "tests", "suites"),
)

_ViolationBase = namedtuple("Violation", ("importer", "imported", "kind"))


class Violation(_ViolationBase):
    """A single import rule violation: (importer, imported, kind)."""

    __slots__ = ()

    def __str__(self):
        return "%s -> %s [%s]" % (self.importer, self.imported, self.kind)


class MapError(Exception):
    """Raised when a module map fails validation or cannot be loaded."""

    def __init__(self, problems):
        self.problems = list(problems)
        super(MapError, self).__init__("\n".join(self.problems))


class MapReadError(MapError):
    """Raised when a module map or manifest file is unreadable or invalid JSON."""


def _norm_relpath(relpath):
    """Normalize a repository-relative path to POSIX form without leading './'."""
    text = str(relpath).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _json_object_no_dups(pairs):
    """Reject duplicate JSON object keys so silent overrides cannot hide bugs."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key: %r" % (key,))
        result[key] = value
    return result


def _read_json_file(path, label):
    """Read and parse a JSON file, raising MapReadError on I/O or JSON failure."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise MapReadError(["cannot read %s: %s" % (label, exc)])
    try:
        return json.loads(text, object_pairs_hook=_json_object_no_dups)
    except ValueError as exc:
        raise MapReadError(["invalid JSON in %s: %s" % (label, exc)])


def _walk_files(root, subdir):
    """Yield sorted repo-relative POSIX paths for all files under root/subdir."""
    root_path = Path(root)
    base = root_path / subdir
    if not base.is_dir():
        return []
    found = []
    for dirpath, dirnames, filenames in os.walk(str(base)):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        rel_dir = Path(dirpath).relative_to(root_path).as_posix()
        for fname in sorted(filenames):
            if rel_dir == ".":
                found.append(fname)
            else:
                found.append(rel_dir + "/" + fname)
    found.sort()
    return found


def discover_python_files(root):
    """Sorted repo-relative POSIX paths of all myflames/**/*.py files."""
    return [p for p in _walk_files(root, "myflames") if p.endswith(".py")]


def discover_all_workspace_files(root):
    """Sorted repo-relative POSIX paths of all files under apps/workspace/src."""
    return _walk_files(root, "apps/workspace/src")


def discover_workspace_source_files(root):
    """Sorted repo-relative POSIX paths of required-owner workspace source files."""
    return [
        p for p in discover_all_workspace_files(root)
        if os.path.splitext(p)[1] in WORKSPACE_SOURCE_EXTS
    ]


def discover_script_files(root):
    """Sorted repo-relative POSIX paths of files under scripts/ and apps/desktop/."""
    found = []
    found.extend(_walk_files(root, "scripts"))
    found.extend(_walk_files(root, "apps/desktop"))
    found.sort()
    return found


def discover_test_files(root):
    """Sorted repo-relative POSIX paths of all test/test_*.py files."""
    test_dir = Path(root) / "test"
    if not test_dir.is_dir():
        return []
    found = []
    for entry in sorted(test_dir.iterdir(), key=lambda p: p.name):
        if entry.is_file() and fnmatch.fnmatchcase(entry.name, "test_*.py"):
            found.append("test/" + entry.name)
    return found


def load_suite_names(root):
    """Return sorted set of selectable ('suite'/'live') entry names, or None if manifest missing."""
    manifest_path = Path(root) / SUITES_MANIFEST_RELPATH
    if not manifest_path.exists():
        return None
    data = _read_json_file(manifest_path, SUITES_MANIFEST_RELPATH)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise MapReadError(["%s: expected a JSON object with an 'entries' object" % SUITES_MANIFEST_RELPATH])
    names = set()
    for name, entry in data["entries"].items():
        if isinstance(entry, dict) and entry.get("kind") in SUITE_KINDS:
            names.add(name)
    return names


def _check_string_list(value, label, problems):
    """Validate that value is a list of non-empty strings; return a clean copy."""
    if not isinstance(value, list):
        problems.append("%s must be a list of strings" % label)
        return []
    out = []
    for item in value:
        if not isinstance(item, str) or not item:
            problems.append("%s contains an invalid entry: %r" % (label, item))
        else:
            out.append(item)
    return out


def tarjan_sccs(nodes, adjacency):
    """Iterative Tarjan strongly connected components algorithm.

    Returns a list of sorted lists of nodes (one per SCC).
    """
    index_counter = 0
    indices = {}
    lowlink = {}
    on_stack = set()
    stack = []
    sccs = []

    for start in sorted(nodes):
        if start in indices:
            continue
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)
        neighbors = sorted(adjacency.get(start, ()))
        call_stack = [(start, neighbors, 0)]

        while call_stack:
            v, nbrs, pos = call_stack[-1]
            if pos < len(nbrs):
                call_stack[-1] = (v, nbrs, pos + 1)
                w = nbrs[pos]
                if w not in indices:
                    indices[w] = index_counter
                    lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    w_nbrs = sorted(adjacency.get(w, ()))
                    call_stack.append((w, w_nbrs, 0))
                elif w in on_stack:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    comp.sort()
                    sccs.append(comp)
    return sccs


class ModuleMap(object):
    """Loaded representation of scripts/modules.json."""

    def __init__(self, root, path, modules, full_run, no_tests):
        self.root = Path(root).resolve()
        self.path = Path(path)
        self.modules = modules
        self.full_run = list(full_run)
        self.no_tests = list(no_tests)

    @staticmethod
    def matches(relpath, globs):
        """Return True when relpath matches any glob via fnmatchcase."""
        path = _norm_relpath(relpath)
        for pattern in globs:
            if fnmatch.fnmatchcase(path, pattern):
                return True
        return False

    def owners(self, relpath):
        """Return all module names whose python/workspace/scripts globs match relpath."""
        path = _norm_relpath(relpath)
        found = []
        for mod in self.modules.values():
            if (self.matches(path, mod.python)
                    or self.matches(path, mod.workspace)
                    or self.matches(path, mod.scripts)):
                found.append(mod.name)
        return found

    def owner(self, relpath):
        """Return the owning module name for relpath, or None if unmapped."""
        path = _norm_relpath(relpath)
        for mod in self.modules.values():
            if (self.matches(path, mod.python)
                    or self.matches(path, mod.workspace)
                    or self.matches(path, mod.scripts)):
                return mod.name
        return None

    def _get_module(self, module):
        if isinstance(module, Module):
            return module
        return self.modules[module]

    def tests_for(self, module):
        """Return sorted test/test_*.py files on disk matching module.tests."""
        mod = self._get_module(module)
        if not mod.tests:
            return []
        all_tests = discover_test_files(self.root)
        return [t for t in all_tests if self.matches(t, mod.tests)]

    def suites_for(self, module):
        """Return sorted unique suite entry names listed for module."""
        mod = self._get_module(module)
        return sorted(set(mod.suites))


def load_unchecked(root, path=None):
    """Parse and validate a module map, returning (ModuleMap_or_None, problems).

    Raises MapReadError when the map file or scripts/workspace-suites.json is
    unreadable or invalid JSON. Semantic map validation issues are returned in
    *problems* rather than raised.
    """
    root_path = Path(root).resolve()
    map_path = Path(path) if path is not None else (root_path / DEFAULT_MAP_RELPATH)
    data = _read_json_file(map_path, str(map_path))

    problems = []
    if not isinstance(data, dict):
        return None, ["%s: root JSON value must be an object" % map_path]

    version = data.get("version")
    if type(version) is not int or version != 1:
        problems.append("%s: version must be 1, got %r" % (map_path, version))

    raw_layers = data.get("layers")
    if raw_layers is not None:
        if not isinstance(raw_layers, list) or raw_layers != list(LAYERS):
            problems.append("%s: layers must be %r, got %r" % (map_path, list(LAYERS), raw_layers))

    raw_rules = data.get("rules")
    full_run = []
    no_tests = []
    if raw_rules is not None:
        if not isinstance(raw_rules, dict):
            problems.append("%s: rules must be an object" % map_path)
        else:
            if "full_run" in raw_rules:
                full_run = _check_string_list(raw_rules["full_run"], "rules.full_run", problems)
            if "no_tests" in raw_rules:
                no_tests = _check_string_list(raw_rules["no_tests"], "rules.no_tests", problems)

    raw_modules = data.get("modules")
    if not isinstance(raw_modules, dict):
        problems.append("%s: modules must be an object" % map_path)
        return None, problems

    modules = {}
    for name, raw in raw_modules.items():
        if not isinstance(name, str) or not name:
            problems.append("module name must be a non-empty string, got %r" % (name,))
            continue
        if not isinstance(raw, dict):
            problems.append("module %r: entry must be an object" % (name,))
            continue

        layer = raw.get("layer")
        if not isinstance(layer, str) or layer not in LAYER_ORDER:
            problems.append("module %r: unknown layer %r (expected one of: %s)"
                            % (name, layer, ", ".join(LAYERS)))

        description = raw.get("description", "")
        if not isinstance(description, str):
            problems.append("module %r: description must be a string" % (name,))
            description = ""

        has_depends_key = "depends" in raw
        depends = []
        if has_depends_key:
            depends = _check_string_list(raw["depends"], "module %r depends" % (name,), problems)

        py_globs = _check_string_list(raw.get("python", []), "module %r python" % (name,), problems)
        ws_globs = _check_string_list(raw.get("workspace", []), "module %r workspace" % (name,), problems)
        sc_globs = _check_string_list(raw.get("scripts", []), "module %r scripts" % (name,), problems)
        test_globs = _check_string_list(raw.get("tests", []), "module %r tests" % (name,), problems)
        suites = _check_string_list(raw.get("suites", []), "module %r suites" % (name,), problems)

        if isinstance(layer, str) and layer in LAYER_ORDER and layer != "feature" and depends:
            problems.append("module %r (layer %r): depends is only allowed on feature modules"
                            % (name, layer))

        modules[name] = Module(
            name=name,
            layer=layer if isinstance(layer, str) else "",
            description=description,
            depends=depends,
            python=py_globs,
            workspace=ws_globs,
            scripts=sc_globs,
            tests=test_globs,
            suites=suites,
        )

    mmap = ModuleMap(root_path, map_path, modules, full_run, no_tests)

    # Validate depends targets and acyclicity.
    dep_adj = {}
    feature_names = []
    for name, mod in modules.items():
        if mod.layer != "feature":
            continue
        feature_names.append(name)
        valid_targets = set()
        seen_deps = set()
        for dep in mod.depends:
            if dep in seen_deps:
                continue
            seen_deps.add(dep)
            if dep == name:
                problems.append("module %r: depends on itself" % (name,))
            elif dep not in modules:
                problems.append("module %r: depends on unknown module %r" % (name, dep))
            elif modules[dep].layer != "feature":
                problems.append("module %r: depends on non-feature module %r (layer %r)"
                                % (name, dep, modules[dep].layer))
            else:
                valid_targets.add(dep)
        dep_adj[name] = valid_targets

    for comp in tarjan_sccs(feature_names, dep_adj):
        if len(comp) > 1:
            problems.append("cyclic feature depends: %s" % ", ".join(comp))

    # Validate unique ownership across python, workspace and scripts files on disk.
    ownership_candidates = []
    ownership_candidates.extend(discover_python_files(root_path))
    ownership_candidates.extend(discover_all_workspace_files(root_path))
    ownership_candidates.extend(discover_script_files(root_path))
    seen_files = set()
    for relpath in sorted(ownership_candidates):
        if relpath in seen_files:
            continue
        seen_files.add(relpath)
        file_owners = mmap.owners(relpath)
        if len(file_owners) > 1:
            problems.append("file %r is owned by multiple modules: %s"
                            % (relpath, ", ".join(file_owners)))

    # Validate suites against scripts/workspace-suites.json.
    known_suites = load_suite_names(root_path)
    valid_suites = known_suites if known_suites is not None else set()
    for name, mod in modules.items():
        for suite in mod.suites:
            if suite not in valid_suites:
                problems.append("module %r: unknown suite name %r" % (name, suite))

    # Validate every tests glob matches at least one test/test_*.py file.
    all_tests = discover_test_files(root_path)
    for name, mod in modules.items():
        for pattern in mod.tests:
            if not any(fnmatch.fnmatchcase(t, pattern) for t in all_tests):
                problems.append("module %r: tests glob %r matches no test/test_*.py file"
                                % (name, pattern))

    return mmap, problems


def load(root, path=None):
    """Load and validate scripts/modules.json, raising MapError on any problem."""
    mmap, problems = load_unchecked(root, path=path)
    if problems:
        raise MapError(problems)
    return mmap


def _py_package_parts(relpath):
    """Return the package tuple for a repo-relative Python file under myflames/."""
    return tuple(relpath.split("/")[:-1])


def _resolve_py_module(parts, py_files):
    """Resolve a dotted module tuple inside myflames to an existing repo-relative .py file."""
    if not parts or parts[0] != "myflames":
        return None
    joined = "/".join(parts)
    mod_file = joined + ".py"
    if mod_file in py_files:
        return mod_file
    pkg_file = joined + "/__init__.py"
    if pkg_file in py_files:
        return pkg_file
    return None


def python_imports(root, errors=None):
    """Extract all internal myflames Python imports via ast.parse.

    Returns dict[relpath, set[relpath]]. Files that fail to parse are not
    fatal; if *errors* (a list) is provided, parse errors are appended to it.
    """
    root_path = Path(root).resolve()
    py_list = discover_python_files(root_path)
    py_files = set(py_list)
    result = {}

    for relpath in py_list:
        targets = set()
        result[relpath] = targets
        file_path = root_path / relpath
        try:
            source = file_path.read_bytes()
            tree = ast.parse(source, filename=relpath)
        except (OSError, SyntaxError, ValueError) as exc:
            if errors is not None:
                errors.append("%s: failed to parse Python source: %s" % (relpath, exc))
            continue

        pkg_parts = _py_package_parts(relpath)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = tuple(alias.name.split("."))
                    target = _resolve_py_module(parts, py_files)
                    if target and target != relpath:
                        targets.add(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    if up >= len(pkg_parts):
                        continue
                    base = pkg_parts[:len(pkg_parts) - up]
                    if node.module:
                        base = base + tuple(node.module.split("."))
                else:
                    if not node.module:
                        continue
                    base = tuple(node.module.split("."))
                    if base[0] != "myflames":
                        continue

                for alias in node.names:
                    target = None
                    if alias.name != "*":
                        target = _resolve_py_module(base + (alias.name,), py_files)
                    if target is None:
                        target = _resolve_py_module(base, py_files)
                    if target and target != relpath:
                        targets.add(target)

    return result


# Strip // and /* */ comments while preserving single-line string literals so
# URLs like "https://..." are never mistaken for comments.
_TS_COMMENT_OR_STRING_RE = re.compile(
    r"//[^\n]*"
    r"|/\*[\s\S]*?\*/"
    r"|'(?:\\.|[^'\\\n])*'"
    r'|"(?:\\.|[^"\\\n])*"'
)

_TS_IMPORT_FROM_RE = re.compile(
    r"(?<![.\w$])\bimport(?:"
    r"\s+type(?:\s*\*\s+as\s+[\w$]+|\s*\{[^}]*\}|\s+[\w$]+)"
    r"|\s*\*\s+as\s+[\w$]+"
    r"|\s*\{[^}]*\}"
    r"|\s+[\w$]+(?:\s*,\s*(?:\*\s+as\s+[\w$]+|\{[^}]*\}))?"
    r")\s*from\s*(['\"])([^'\"]+)\1"
)

_TS_EXPORT_FROM_RE = re.compile(
    r"(?<![.\w$])\bexport(?:"
    r"\s+type(?:\s*\*(?:\s+as\s+[\w$]+)?|\s*\{[^}]*\})"
    r"|\s*\*(?:\s+as\s+[\w$]+)?"
    r"|\s*\{[^}]*\}"
    r")\s*from\s*(['\"])([^'\"]+)\1"
)

_TS_SIDE_EFFECT_IMPORT_RE = re.compile(
    r"(?<![.\w$])\bimport\s*(['\"])([^'\"]+)\1"
)

_TS_DYNAMIC_IMPORT_RE = re.compile(
    r"(?<![.\w$])\bimport\s*\(\s*(['\"])([^'\"]+)\1\s*[,)]"
)

_TS_RESOLVE_SUFFIXES = ("", ".ts", ".tsx", ".js", ".mjs", "/index.ts", "/index.tsx")


def _strip_ts_comments(text):
    """Remove // and /* */ comments without stripping inside string literals."""
    def _replace(match):
        token = match.group(0)
        if token.startswith("//"):
            return ""
        if token.startswith("/*"):
            return "\n" if "\n" in token else " "
        return token

    return _TS_COMMENT_OR_STRING_RE.sub(_replace, text)


def _extract_ts_specs(text):
    """Extract all import/export module specifiers from TypeScript source text."""
    cleaned = _strip_ts_comments(text)
    specs = []
    for regex in (
        _TS_IMPORT_FROM_RE,
        _TS_EXPORT_FROM_RE,
        _TS_SIDE_EFFECT_IMPORT_RE,
        _TS_DYNAMIC_IMPORT_RE,
    ):
        for match in regex.finditer(cleaned):
            specs.append(match.group(2))
    return specs


def _resolve_ts_spec(importer_relpath, spec, ws_files):
    """Resolve a relative TypeScript import specifier to an existing workspace file."""
    if "?" in spec:
        spec = spec.split("?", 1)[0]
    if not (spec in (".", "..") or spec.startswith("./") or spec.startswith("../")):
        return None
    parent = str(PurePosixPath(importer_relpath).parent)
    base = posixpath.normpath(posixpath.join(parent, spec))
    if not (base == "apps/workspace/src" or base.startswith("apps/workspace/src/")):
        return None
    for suffix in _TS_RESOLVE_SUFFIXES:
        candidate = base + suffix
        if candidate in ws_files:
            return candidate
    return None


def workspace_imports(root):
    """Extract relative TypeScript/JavaScript imports under apps/workspace/src.

    Returns dict[relpath, set[relpath]].
    """
    root_path = Path(root).resolve()
    all_ws = discover_all_workspace_files(root_path)
    ws_files = set(all_ws)
    result = {}

    for relpath in all_ws:
        if os.path.splitext(relpath)[1] not in WORKSPACE_IMPORT_SCAN_EXTS:
            continue
        targets = set()
        result[relpath] = targets
        try:
            text = (root_path / relpath).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for spec in _extract_ts_specs(text):
            target = _resolve_ts_spec(relpath, spec, ws_files)
            if target and target != relpath:
                targets.add(target)

    return result


def violations(mmap, imports):
    """Find all layer and undeclared feature-dependency violations for *imports*."""
    found = []
    for importer, targets in imports.items():
        src_name = mmap.owner(importer)
        if src_name is None:
            continue
        src_mod = mmap.modules[src_name]
        src_layer = src_mod.layer
        if src_layer in ("shell", "tooling"):
            continue

        allowed_deps = set(src_mod.depends)
        for imported in targets:
            dst_name = mmap.owner(imported)
            if dst_name is None or dst_name == src_name:
                continue
            dst_layer = mmap.modules[dst_name].layer
            if src_layer == "core":
                if dst_layer != "core":
                    found.append(Violation(importer, imported, "layer"))
            elif src_layer == "platform":
                if dst_layer not in ("core", "platform"):
                    found.append(Violation(importer, imported, "layer"))
            elif src_layer == "feature":
                if dst_layer in ("core", "platform"):
                    continue
                if dst_layer == "feature":
                    if dst_name not in allowed_deps:
                        found.append(Violation(importer, imported, "undeclared"))
                else:
                    found.append(Violation(importer, imported, "layer"))

    found.sort(key=lambda v: (v.importer, v.imported, v.kind))
    return found


def dependents(mmap, module):
    """Return sorted feature module names that depend on *module* transitively."""
    if module not in mmap.modules:
        raise KeyError("unknown module: %r" % (module,))
    reverse = {}
    for name, mod in mmap.modules.items():
        if mod.layer != "feature":
            continue
        for dep in mod.depends:
            reverse.setdefault(dep, set()).add(name)

    visited = set()
    queue = deque(reverse.get(module, ()))
    while queue:
        cur = queue.popleft()
        if cur == module or cur in visited:
            continue
        visited.add(cur)
        for nxt in reverse.get(cur, ()):
            if nxt != module and nxt not in visited:
                queue.append(nxt)
    return sorted(visited)


def load_baseline(root, path=None):
    """Read scripts/module_baseline.json. A missing file means an empty baseline."""
    root_path = Path(root).resolve()
    baseline_path = Path(path) if path is not None else (root_path / DEFAULT_BASELINE_RELPATH)
    if not baseline_path.exists():
        return []
    data = _read_json_file(baseline_path, str(baseline_path))
    if not isinstance(data, dict):
        raise MapReadError(["%s: baseline root must be a JSON object" % baseline_path])
    version = data.get("version")
    if type(version) is not int or version != 1:
        raise MapReadError(["%s: baseline version must be 1, got %r" % (baseline_path, version)])
    raw_viols = data.get("violations")
    if not isinstance(raw_viols, list) or any(not isinstance(item, str) for item in raw_viols):
        raise MapReadError(["%s: baseline 'violations' must be a list of strings" % baseline_path])
    return list(raw_viols)


def write_baseline(path, entries):
    """Write a sorted, unique baseline JSON file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "violations": sorted(set(entries)),
    }
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
