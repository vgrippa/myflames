"""Record which myflames/ source files a Python process executes.

Put this folder on PYTHONPATH and set MYFLAMES_IMPACT_OUT (a directory) and
MYFLAMES_IMPACT_LABEL (for example test/test_x.py). Each process then appends
one repository-relative path per line to
<dir>/<label with / replaced by __>~<pid>.txt when a function, method, lambda
or generator expression in that file starts (module and class bodies executed
at import time are ignored). Needs Python 3.12+ (sys.monitoring); anywhere
else, or without the variables, it does nothing. It never raises.
"""
import os
import sys

# inspect.CO_NEWLOCALS; hardcoded to avoid importing inspect at startup.
_CO_NEWLOCALS = 0x0002


def _install():
    out = os.environ.get("MYFLAMES_IMPACT_OUT")
    label = os.environ.get("MYFLAMES_IMPACT_LABEL")
    if not out or not label or sys.version_info < (3, 12):
        return
    monitoring = sys.monitoring
    here = os.path.abspath(__file__)
    root = os.path.dirname(os.path.dirname(os.path.dirname(here)))
    roots = {root, os.path.realpath(root)}
    prefixes = tuple(sorted(os.path.join(r, "myflames") + os.sep for r in roots))
    name = label.replace("/", "__").replace("\\", "__")
    state = {"pid": None, "handle": None, "seen": set()}
    disable = monitoring.DISABLE

    def stop():
        monitoring.set_events(tool, 0)

    def record(path):
        pid = os.getpid()
        if state["pid"] != pid:
            os.makedirs(out, exist_ok=True)
            state["handle"] = open(os.path.join(out, "%s~%d.txt" % (name, pid)), "a", buffering=1)
            state["pid"] = pid
            state["seen"] = set()
        for prefix in prefixes:
            if path.startswith(prefix):
                rel = "myflames/" + path[len(prefix):].replace(os.sep, "/")
                if rel not in state["seen"]:
                    state["seen"].add(rel)
                    state["handle"].write(rel + "\n")
                return

    def on_start(code, offset):
        try:
            if code.co_flags & _CO_NEWLOCALS:
                path = code.co_filename
                if "myflames" in path:
                    if not path.startswith(prefixes) and (".." in path or not os.path.isabs(path)):
                        path = os.path.normpath(os.path.abspath(path))
                    if path.startswith(prefixes):
                        record(path)
        except Exception:
            try:
                stop()
            except Exception:
                pass
        return disable

    tool = None
    for candidate in (monitoring.COVERAGE_ID, 2, 3, 4, 5):
        try:
            if monitoring.get_tool(candidate) is None:
                monitoring.use_tool_id(candidate, "myflames-impact")
                tool = candidate
                break
        except Exception:
            continue
    if tool is None:
        return
    monitoring.register_callback(tool, monitoring.events.PY_START, on_start)
    monitoring.set_events(tool, monitoring.events.PY_START)


try:
    _install()
except Exception:
    pass
