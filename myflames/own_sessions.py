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


def endpoint(target):
    """The endpoint key of connection options (a dict) or a connection object."""
    from .client_tools import endpoint_key
    if isinstance(target, dict):
        return endpoint_key(target)
    try:
        return endpoint_key(vars(target))
    except TypeError:
        return None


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
