"""Offline safety checks for placement, token rotation and request reconciliation."""
import unittest
from types import SimpleNamespace as N
from unittest.mock import Mock, patch

import oci
from attempts import Journal, Slot, UncertainLaunch, PLACEMENTS, REPLAY_SECONDS
import provision as p
import test_provision as base


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.receipts = Mock()
        self.history = set()
        self.receipts.save.side_effect = lambda key, state: self.history.add(key)
        self.names = tuple(s.name for s in (*p.PLAN, p.EXTRA))

    def restore(self):
        return Journal(self.receipts, self.names, self.history)

    def test_hard_crash_blocks_new_token(self):
        j = self.restore()
        j.begin()
        with self.assertRaises(UncertainLaunch):
            self.restore()
        j.inflight = True
        j.seal()
        with self.assertRaises(UncertainLaunch):
            self.restore()

    def test_broken_receipt_prevents_begin(self):
        self.receipts.save.side_effect = RuntimeError
        j = self.restore()
        with self.assertRaises(RuntimeError):
            j.begin()
        self.assertFalse(j.opened)

    def test_four_pending_slots_round_trip(self):
        j = self.restore()
        j.begin()
        for i, slot in enumerate(j.slots.values()):
            slot.generation = 999999 + i
            slot.plan("f"*16)
        j.seal()
        self.assertLess(max(map(len, self.history)), 255)
        restored = self.restore()
        self.assertEqual(restored.slots, j.slots)
        self.assertEqual(restored.seq, 2)

    def test_corrupt_or_missing_record_rejected(self):
        for item in ("attempt/v2/1/a", "attempt/v2/3", "attempt/v2/1/0_0_0_0"):
            self.history = {item}
            with self.assertRaises(UncertainLaunch):
                self.restore()

    def test_expired_ambiguous_token_never_rotates(self):
        slot = Slot()
        with patch.object(p.time, "time", return_value=100):
            slot.plan("f"*16)
        with patch.object(p.time, "time", return_value=100+REPLAY_SECONDS):
            with self.assertRaises(UncertainLaunch):
                slot.plan("f"*16)
        self.assertEqual(slot.generation, 0)


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.base = base.LaunchTests("test_immediate_submission_and_boot_sizes")
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.d = self.base.d
        self.d.limits = Mock()
        self.d.limit_clients = tuple(Mock(get_resource_availability=self.d.limits.get_resource_availability)
                                     for _ in range(3))
        self.d.control_receipts = self.base.receipts
        self.submit = self.d.compute.launch_instance
        self.capacity = self.d.compute.create_compute_capacity_report
        self.d.inventory.side_effect = lambda: [p.PLAN[0]]
        self.empty = oci.exceptions.ServiceError(500, "InternalError",
                     {"opc-request-id":"private-request-id"}, "Out of host capacity")
        self.submit.side_effect = self.empty

    def restart(self):
        self.d.controls = None
        self.d.ledger = p.LaunchLedger(self.d.dest, self.base.receipts)
        self.d.journal = None

    def test_new_token_only_on_definite_capacity_rejection(self):
        self.base.simulate_batch(4)
        self.restart()
        self.base.simulate_batch(1)
        calls = self.submit.call_args_list
        self.assertEqual([c.args[0].fault_domain for c in calls], [None, PLACEMENTS[1], None, PLACEMENTS[2], None])
        self.capacity.assert_not_called()
        self.assertEqual(len({c.kwargs["opc_retry_token"] for c in calls}), 5)
        self.assertNotIn("private-request-id", self.base.output.getvalue())
        for c in calls:
            r=c.args[0]
            self.assertEqual((r.shape_config.ocpus,r.shape_config.memory_in_gbs,
                              r.source_details.boot_volume_size_in_gbs,
                              r.source_details.boot_volume_vpus_per_gb), (4,24,100,10))

    def test_timeout_pins_token_and_placement_across_runners(self):
        self.submit.side_effect = [self.empty,TimeoutError(),self.empty,None]
        self.base.simulate_batch(2)
        self.restart()
        self.base.simulate_batch(2)
        calls=self.submit.call_args_list
        self.assertEqual([c.args[0].fault_domain for c in calls], [None,PLACEMENTS[1],PLACEMENTS[1],None])
        self.assertEqual(calls[1].kwargs, calls[2].kwargs)
        self.assertNotEqual(calls[2].kwargs,calls[3].kwargs)
        self.restart()
        self.base.simulate_batch(1)
        self.assertEqual(self.submit.call_count,4)

    def test_repeated_quota_responses_require_a_fresh_probe_without_batch_lockout(self):
        self.submit.side_effect = oci.exceptions.ServiceError(400,"LimitExceeded",{},"private")
        ra=self.d.limits.get_resource_availability
        ra.return_value=N(data=N(available=200))
        with patch.object(p, "POLL_SECONDS", (3.75, 3.75)):
            self.base.simulate_batch(21)
        # t=0,15,30,45,60,75. One immediate diagnostic and five rechecks
        # in addition to subsequent denials. No three-retry ceiling.
        self.assertEqual(ra.call_count, 3 * (6 + 5))
        self.assertEqual(self.submit.call_count, 6)
        self.assertEqual(len({c.kwargs["opc_retry_token"] for c in self.submit.call_args_list}),1)
        self.assertNotIn("private",self.base.output.getvalue())

    def test_wakes_immediately_if_last_remaining_slot_recovers_between_rounds(self):
        self.submit.side_effect = [oci.exceptions.ServiceError(400, "QuotaExceeded", {}, "private"),
                                   self.empty]
        self.d.limits.get_resource_availability.side_effect = lambda *a, **kw: N(
            data=N(available=200 if self.base.now >= 15 else 0))
        with patch.object(p, "POLL_SECONDS", (3.5, 3.5)):
            self.base.simulate_batch(6)
        self.assertEqual(self.base.now, 15)
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.submit.call_args_list[0].kwargs, self.submit.call_args_list[1].kwargs)

    def test_real_or_unverifiable_quota_stops_slot(self):
        self.submit.side_effect=oci.exceptions.ServiceError(400,"QuotaExceeded",{},"private")
        self.d.limits.get_resource_availability.return_value=N(data=N(available=0))
        self.base.simulate_batch(5)
        self.submit.assert_called_once()

    def test_quota_check_unauthorized_does_not_retry(self):
        self.submit.side_effect=oci.exceptions.ServiceError(400,"QuotaExceeded",{},"private")
        self.d.limits.get_resource_availability.side_effect=oci.exceptions.ServiceError(404,"NotAuthorizedOrNotFound",{},"private")
        self.base.simulate_batch(3)
        self.submit.assert_called_once()

    def test_mismatched_domain_blocks_launch(self):
        prepare = self.d.prepare
        def changed(spec, image):
            details, token = prepare(spec, image)
            details.fault_domain = PLACEMENTS[2]
            return details, token
        self.d.prepare = changed
        with self.assertRaises(p.Guard):
            self.base.simulate_batch(1)
        self.submit.assert_not_called()

    def test_rejected_write_on_accept_keeps_batch_unsealed(self):
        self.submit.side_effect = None
        def save(marker, state):
            if marker == self.d.ledger.markers[p.PLAN[0]]:
                raise RuntimeError("receipt unavailable")
            self.base.saved.add(marker)
        self.base.receipts.save.side_effect = save
        with self.assertRaises(RuntimeError):
            self.base.simulate_batch(1)
        self.restart()
        with self.assertRaises(UncertainLaunch):
            self.base.simulate_batch(1)
        self.submit.assert_called_once()

    def test_bad_request_stops_without_rotating_or_retrying(self):
        self.submit.side_effect = oci.exceptions.ServiceError(400, "InvalidParameter", {}, "private")
        with self.assertRaises(oci.exceptions.ServiceError):
            self.base.simulate_batch(4)
        self.submit.assert_called_once()
        self.assertEqual(self.d.slot(p.PLAN[0]).generation, 0)
        self.capacity.assert_not_called()

    def test_unknown_values_are_not_logged(self):
        error=oci.exceptions.ServiceError(500,"private-code",{"opc-request-id":"private-id"},"private")
        data=p.Deployment.diagnostic(error)
        self.assertNotIn("private",data)
        self.assertIn("HTTP 500",data)


class WeightedPlacementTests(unittest.TestCase):
    def test_each_ten_attempt_block_and_each_report_phase(self):
        from collections import Counter
        expected = Counter(dict(zip(PLACEMENTS, [6, 2, 1, 1])))
        for offset in range(50):
            # A pre-existing journal might start anywhere in the cycle.
            sampled = [Slot(i).domain for i in range(offset, offset+50, 5)]
            self.assertEqual(Counter(sampled), expected)
            block = [Slot(i).domain for i in range(10*offset, 10*offset+10)]
            self.assertEqual(Counter(block), expected)

    def test_legacy_ambiguous_fd2_pinned_until_rejected(self):
        signature = "f" * 16
        legacy = Slot.decode("2.100." + signature)
        self.assertNotEqual(legacy.domain, Slot(2).domain)
        with patch.object(p.time, "time", return_value=110):
            with self.assertRaises(UncertainLaunch):
                legacy.plan("a"*16)
            legacy.plan(signature)
            restored = Slot.decode(legacy.encode())
            self.assertEqual(restored.domain, PLACEMENTS[2])
            self.assertEqual(restored.token("old"), Slot(2).token("old"))
            restored.rejected()
            self.assertEqual(restored, Slot(3))
            self.assertNotEqual(restored.token("old"), legacy.token("old"))

    def test_bad_placement_record_is_not_silently_rotated(self):
        for suffix in (".4", ".-1", ".AUTO", ".0.2"):
            with self.assertRaises(UncertainLaunch):
                Slot.decode("2.100." + "f"*16 + suffix)
