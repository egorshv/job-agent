"""Coalesce identical local evaluations, never admission checks or run publication."""

from concurrent.futures import Future
from copy import deepcopy
from threading import RLock
from weakref import ref


class Replay:
    """One result attached weakly to a verified worker snapshot in this process.

    Matching is deterministic for the same normalized hypothesis, plan and
    immutable manifest. A new read after eviction, expiry or revocation cannot
    reuse the old object. We never cache a delivery page or share a mutable report.
    """

    def __init__(self):
        self._lock = RLock()
        self._entry = None

    def _drop(self, reference):
        with self._lock:
            if self._entry and self._entry[0] is reference:
                self._entry = None

    def run(self, search, query, snapshot, plans):
        key = (query, plans)
        with self._lock:
            current = self._entry
            if current and current[0]() is snapshot and current[1] == key:
                future = current[2]
                compute = False
            else:
                future = Future()
                reference = ref(snapshot, self._drop)
                self._entry = (reference, key, future)
                compute = True
        if compute:
            try:
                result = search.evaluate(query, snapshot)
                report = search.report(snapshot, result, plans, ())
                future.set_result((result, report))
            except BaseException as exc:
                self._drop(reference)
                future.set_exception(exc)
                raise
        result, report = future.result()
        return result, deepcopy(report)
