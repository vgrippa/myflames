"""Backend entry point for the myflames desktop workspace.

The desktop app starts this as ``<packaged myflames-backend> ui --port 0
--no-browser`` (in development: ``python3 -m myflames ui --port 0
--no-browser``). The only other accepted arguments are ``--version`` and the
two internal worker modes (the SSH tunnel watchdog and the ProxySQL regex
worker). There is no command line any more: anything else exits 2.
"""
import sys

from . import __version__


def _exit_on_signal(signum, frame):
    # Once: a second signal ends the process at once (each SSH tunnel's
    # watchdog still stops its ssh).
    import signal
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, signal.SIG_DFL)
            except (ValueError, OSError):
                pass
    raise SystemExit(128 + signum)


def _close_on_termination_signals():
    """SIGTERM and SIGHUP end the backend like sys.exit (status 128 + signal),
    so ``finally`` blocks and atexit handlers run: SSH tunnels close
    (ssh_tunnel.TUNNELS) and temporary files go. Only from the main thread
    and only for a signal still at its default action (a handler set by a
    program that embeds myflames is kept)."""
    import signal
    import threading
    if threading.current_thread() is not threading.main_thread():
        return
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            if signal.getsignal(sig) is signal.SIG_DFL:
                signal.signal(sig, _exit_on_signal)
        except (ValueError, OSError):
            pass


def _utf8_standard_streams():
    """Read and write UTF-8 on redirected standard streams.

    Windows gives a redirected stream the ANSI code page (cp1252 and the
    like): writing query text, names or comments it cannot hold crashed the
    process, and a UTF-8 script or password piped in was mis-decoded. Files
    are already UTF-8; a console keeps Python's own Unicode path.
    """
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(sys, name, None)
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "").replace("_", "")
        if encoding == "utf8" or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
        except (OSError, ValueError):
            pass  # Already read from, or not a text stream we can change.


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    _close_on_termination_signals()
    _utf8_standard_streams()
    if args:
        if args[0] == "ui":
            from .ui import cmd_ui
            cmd_ui(args[1:])
            return
        if args[0] == "__myflames_ssh_watchdog":
            # One SSH tunnel's watchdog (myflames/ssh_watchdog.py ARG).
            from .ssh_watchdog import main as watchdog_main
            sys.exit(watchdog_main(args[1:]))
        if args[0] == "__myflames_regex_worker":
            # ProxySQL query rule patterns are tested in a child process so a
            # pattern that backtracks without end never holds up the backend
            # (myflames/proxysql_digests.py WORKER_ARG).
            from .proxysql_digests import regex_worker
            regex_worker()
            sys.exit(0)
        if args[0] == "--version":
            sys.stdout.write("myflames %s\n" % __version__)
            return
    sys.stderr.write("myflames has no command line any more; use the myflames desktop app.\n")
    sys.exit(2)


if __name__ == "__main__":
    main()
