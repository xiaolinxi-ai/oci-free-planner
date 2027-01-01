"""Quota timers are read-only. Only a normal reconciled pass can issue a launch."""
from types import SimpleNamespace as N
import unittest
from unittest.mock import Mock

import oci
import provision as p
from attempts import Journal, UncertainLaunch
from test_concurrent import accepted, reject
from test_parallel import throttled
import test_concurrent


def deny():
    raise oci.exceptions.ServiceError(400, "QuotaExceeded", {}, "hidden quota payload")


class QuotaChecks(unittest.TestCase):
    def setUp(self):
        f = test_concurrent.FourSlots("test_throttle_prevents_follow_up_quota_reads")
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.f, self.fx, self.d = f, f.fx, f.d
        self.arm, self.one, self.two, self.temporary = self.f.slots
        self.probes = []
        self.ra = Mock()
        for client in self.d.limit_clients:
            client.get_resource_availability = self.ra
        self.ra.side_effect = self.headroom
        self.f.respond = self.first_denial
        self.room = 30

    def first_denial(self, spec):
        if spec == self.arm and len(self.f.calls[spec]) == 1:
            deny()
        reject()

    def headroom(self, service, metric, dest, **kw):
        self.probes.append((self.fx.now, metric))
        left = 0 if "memory" in metric and self.fx.now < self.room else 200
        return N(data=N(available=left))

    def times(self, slot):
        return [row[2] for row in self.f.calls[slot]]

    def test_timer_does_not_sleep_other_targets_or_skip_any_resource(self):
        self.fx.batch(11)
        self.assertEqual(self.times(self.arm), [0, 31.5, 35])
        self.assertEqual(self.f.calls[self.arm][0][:2], self.f.calls[self.arm][1][:2])
        self.assertNotEqual(self.f.calls[self.arm][1][0], self.f.calls[self.arm][2][0])
        for slot in (self.one, self.two, self.temporary):
            self.assertEqual(self.times(slot), [i * 3.5 for i in range(11)])
        self.assertCountEqual(self.probes, [(t, name) for t in [0, 15, 30] for name in
                          ["standard-a1-core-count", "standard-a1-memory-count", "total-storage-gb"]])
        self.assertNotIn("hidden", self.fx.output.getvalue())
        self.assertFalse(any(k.startswith("quota/v1/") for k in self.fx.history))

    def test_restart_preserves_hold_and_rechecks_even_after_deadline(self):
        self.fx.batch(2)
        self.assertTrue(any(k.startswith("quota/v1/") for k in self.fx.history))
        for now in [10, 17, 20, 32]:
            self.d.controls = None
            self.fx.now = now
            self.fx.batch()
        self.assertEqual(self.times(self.arm), [0, 32])
        self.assertEqual([t for t, name in self.probes if "memory" in name], [0, 17, 32])
        self.assertEqual(self.f.calls[self.arm][0][:2], self.f.calls[self.arm][1][:2])

    def test_no_retry_on_unknown_or_denied_quota_then_recovery(self):
        def unavailable(*a, **kw):
            if self.fx.now < 10:
                raise TimeoutError("hidden")
            if self.fx.now < 20:
                raise oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "hidden")
            if self.fx.now < 40:
                return N(data=N(available=None))
            return self.headroom(*a, **kw)
        self.ra.side_effect = unavailable
        self.fx.batch(14)
        self.assertEqual(self.times(self.arm), [0, 45.5])
        self.assertNotIn("hidden", self.fx.output.getvalue())

    def test_429_on_timer_persists_before_any_more_calls(self):
        def limited(*a, **kw):
            if self.fx.now >= 15:
                raise throttled(420)
            return self.headroom(*a, **kw)
        self.ra.side_effect = limited
        self.fx.batch(9)
        self.assertEqual(self.d.controls.until, 10435)
        self.assertEqual(self.times(self.arm), [0])
        self.assertEqual(self.times(self.one), [0, 3.5, 7, 10.5, 14])
        self.assertEqual(self.ra.call_count, 6)
        self.assertTrue(any(k.startswith("quota/v1/") for k in self.fx.history))

    def test_quota_workers_share_no_sessions_and_longest_429_wins(self):
        from threading import Barrier
        barrier = Barrier(3, timeout=3)
        def errors(service, name, *args, **kw):
            barrier.wait()
            if "storage" in name:
                raise TimeoutError("hidden")
            raise throttled(450 if "memory" in name else 395)
        self.assertEqual(len({id(c) for c in self.d.limit_clients}), 3)
        self.ra.side_effect = errors
        self.fx.batch(3)
        self.assertEqual(self.d.controls.until, 10450)
        self.assertEqual(self.times(self.arm), [0])
        self.assertEqual(self.times(self.one), [0])

    def test_pinned_unknown_survives_deny_then_success_locks_slot(self):
        def respond(spec):
            if spec == self.arm:
                n = len(self.f.calls[spec])
                if n == 1:
                    raise TimeoutError("hidden")
                if n == 2:
                    deny()
                return accepted(spec)
            reject()
        self.f.respond = respond
        self.room = 18
        self.fx.batch(12)
        self.assertEqual(self.times(self.arm), [0, 3.5, 21])
        self.assertEqual(len({r[:2] for r in self.f.calls[self.arm]}), 1)
        self.assertTrue(self.d.ledger.watches[self.arm].locked)

    def test_same_micro_shape_shares_probe_but_never_tokens(self):
        def both(spec):
            if spec in (self.one, self.two) and len(self.f.calls[spec]) == 1:
                deny()
            reject()
        self.f.respond = both
        self.fx.batch(6)
        self.assertEqual(self.ra.call_count, 4)
        for spec in (self.one, self.two):
            self.assertEqual(self.times(spec), [0, 17.5])
        self.assertNotEqual(self.f.calls[self.one][1][0], self.f.calls[self.two][1][0])

    def test_corrupt_hold_and_interrupted_timer_write_fail_closed(self):
        history = {"attempt/v2/1", "attempt/v2/1/0_0", "quota/v1/1/abc_0"}
        with self.assertRaises(UncertainLaunch):
            Journal(Mock(), ["a", "b"], history)
        receipt = Mock()
        history.clear()
        def save(key, state):
            if key.startswith("quota/"):
                raise TimeoutError
            history.add(key)
        receipt.save.side_effect = save
        journal = Journal(receipt, ["a", "b"], history)
        journal.begin()
        journal.slots["b"].quota_due = 15
        with self.assertRaises(TimeoutError):
            journal.seal()
        with self.assertRaises(UncertainLaunch):
            Journal(receipt, ["a", "b"], history)
