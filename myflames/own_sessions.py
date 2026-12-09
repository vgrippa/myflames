"""Sessions myflames opened, recognized by the connection id the server gave them.

A session is myflames' own only when this process read its id with
``CONNECTION_ID()`` on that same connection: a Query editor tab (read when
the tab logs in and again after a reconnect) or a Run analysis capture (read
before its plan statement). The server answers with the session's
``pseudo_thread_id``, which it sets to the connection's own thread id
(MySQL sql/item_func.cc:1538-1541 and sql/sql_class.cc:1154, 1237; MariaDB
sql/item_func.cc:836-843 and sql/sql_class.cc:826, 1382); myflames never sets
pseudo_thread_id, so the id is the one the process list's Id shows (MySQL
sql/sql_show.cc:3469, 3732, ``thd->thread_id()``) and
performance_schema.threads PROCESSLIST_ID carries (MySQL
storage/perfschema/pfs.cc:3160-3165, table_threads.cc:239; MariaDB
storage/perfschema/table_threads.cc:100).

Statement text never decides it: any client can put a ``/*myflames:...*/``
comment in its own SQL, so a comment neither hides a session nor turns Kill
off for it.

Owners register themselves with :func:`track` (held weakly) and answer
``own_connection()`` with ``(endpoint key, connection id)`` while their
connection is open, else None. :func:`ids` collects the ids of one endpoint
(host, port, socket and SSH hop, as :func:`client_tools.endpoint_key`).
"""
import threading
import weakref

_LOCK = threading.Lock()
_OWNERS = weakref.WeakSet()


_ENDPOINT_FIELDS = ('host', 'port', 'socket', 'ssh_host', 'ssh_user', 'ssh_port')


def endpoint(target):
    """The endpoint key of connection options (a dict) or a connection object.

    Fields are read by name (getattr), so a wrapper such as
    dbops.TargetEvidenceConnection answers for the connection it wraps; vars()
    of a wrapper would see none of them and default to localhost:3306. An
    unknown endpoint (no host and no socket) is None and matches nothing.
    """
    from .client_tools import endpoint_key
    if target is None:
        return None
    if isinstance(target, dict):
        options = {field: target.get(field) for field in _ENDPOINT_FIELDS}
    else:
        options = {}
        for field in _ENDPOINT_FIELDS:
            try:
                options[field] = getattr(target, field, None)
            except Exception:
                options[field] = None
    if not (options.get('host') or options.get('socket')):
        return None
    return endpoint_key(options)


def track(owner):
    """Remember *owner* (weakly) until it is garbage collected."""
    with _LOCK:
        _OWNERS.add(owner)


def ids(target):
    """Connection ids myflames holds open on *target*'s endpoint, as a frozenset."""
    key = endpoint(target)
    if key is None:
        return frozenset()
    with _LOCK:
        owners = list(_OWNERS)
    found = set()
    for owner in owners:
        try:
            value = owner.own_connection()
        except (AttributeError, TypeError, ValueError):
            continue
        if not value or value[0] != key:
            continue
        cid = value[1]
        if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
            found.add(cid)
    return frozenset(found)
