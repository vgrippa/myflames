"""Bounded, expiring, one-use proof of the exact action reviewed in this UI."""
import hashlib
import json
import secrets
import threading
import time
from collections import OrderedDict


class ExpiryWindow:
    """Expire on either clock, including a backwards wall-clock step."""

    def __init__(self, ttl, clock=None, wall_clock=None):
        self.clock = clock or time.monotonic
        self.wall_clock = wall_clock or time.time
        # monotonic uses mach_absolute_time (macOS) / CLOCK_MONOTONIC (Linux), which pause in sleep; time.time counts sleep but can step.
        self.wall_started = self.wall_clock()
        self.wall_highest = self.wall_started
        self.deadline = self.clock() + ttl
        self.wall_deadline = self.wall_started + ttl
        self.expired = False

    def valid(self):
        # Once observed, expiry cannot be undone by a later clock correction.
        if self.expired:
            return False
        wall_now = self.wall_clock()
        self.expired = not (self.clock() < self.deadline and
                            self.wall_highest - 5 <= wall_now < self.wall_deadline)
        self.wall_highest = max(self.wall_highest, wall_now)
        return not self.expired


class ReviewTokens:
    def __init__(self, ttl=300, capacity=256, clock=None, wall_clock=None):
        self.ttl = ttl
        self.capacity = capacity
        self.clock = clock or time.monotonic
        self.wall_clock = wall_clock or time.time
        self.lock = threading.Lock()
        self.entries = OrderedDict()

    @staticmethod
    def fingerprint(action, connection_identity, details):
        value = json.dumps([action, connection_identity, details], sort_keys=True,
                           separators=(',', ':'), ensure_ascii=True, allow_nan=False)
        return hashlib.sha256(value.encode('ascii')).hexdigest()

    def _prune(self):
        for token, (_, _, window) in list(self.entries.items()):
            if not window.valid():
                del self.entries[token]

    def issue(self, action, connection_identity, details):
        digest = self.fingerprint(action, connection_identity, details)
        token = secrets.token_urlsafe(32)
        with self.lock:
            self._prune()
            while len(self.entries) >= self.capacity:
                self.entries.popitem(last=False)
            # Resolve the registry's current clocks when an existing review is checked.
            window = ExpiryWindow(self.ttl, lambda: self.clock(), lambda: self.wall_clock())
            self.entries[token] = (digest, window.deadline, window)
        return token

    def revoke(self, token):
        """Forget a review, returning whether it still had live authority."""
        if isinstance(token, str) and len(token) <= 128:
            with self.lock:
                entry = self.entries.pop(token, None)
                return entry is not None and entry[2].valid()
        return False

    def check(self, token, action, connection_identity, details, consume=False):
        digest = self.fingerprint(action, connection_identity, details)
        with self.lock:
            self._prune()
            entry = self.entries.get(token) if isinstance(token, str) and len(token) <= 128 else None
            if entry is None or not entry[2].valid() or not secrets.compare_digest(entry[0], digest):
                raise ValueError('This review expired, changed or was already used. Review the action again; nothing was sent.')
            if consume:
                del self.entries[token]

    def consumer(self, token, action, connection_identity, details):
        # Freeze the fingerprint now; mutable request dictionaries cannot
        # change what the callback checks at the eventual send boundary.
        frozen = json.loads(json.dumps(details, allow_nan=False))
        self.check(token, action, connection_identity, frozen)
        return lambda: self.check(token, action, connection_identity, frozen, consume=True)
