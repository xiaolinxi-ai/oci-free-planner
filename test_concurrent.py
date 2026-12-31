"""Concurrent fixed-slot deployment, entirely offline with simulated OCI clients."""
from collections import defaultdict
from threading import Barrier, Lock, current_thread, main_thread
from types import SimpleNamespace as N
from unittest import TestCase
from unittest.mock import Mock, patch

import oci
import provision as p
from attempts import UncertainLaunch
import test_extension
import test_parallel


def accepted(spec):
    return N(data=N(id="mock-instance-" + spec.name), headers={"opc-work-request-id": "work-" + spec.name})


def reject():
    raise oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity")


class FourSlots(TestCase):
    def setUp(self):
        fixture = test_extension.TrialPair("test_second_only_uses_new_key_and_no_additional_security_group")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx = fx = fixture.fx
        self.d, self.t = fx.d, fx.t
        self.history = fx.history
        self.slots = (*p.PLAN, p.SECOND)
        self.clients = {**self.d.launch_clients, **self.t.launch_clients}
        self.assertEqual(set(self.clients), set(self.slots))
        self.assertEqual(len({id(c) for c in self.clients.values()}), 4)
        self.d.work.list_work_requests.return_value = test_parallel.page()
        self.calls = defaultdict(list)
        self.lock = Lock()
        self.respond = lambda spec: reject()
        for spec, client in self.clients.items():
            def send(req, *, opc_retry_token, spec=spec):
                self.assertEqual((req.display_name, req.shape), (spec.name, spec.shape))
                self.assertEqual(req.source_details.boot_volume_size_in_gbs, spec.gb)
                self.assertEqual(req.source_details.boot_volume_vpus_per_gb, 10)
                self.assertEqual(req.metadata["ssh_authorized_keys"], p.key(spec))
                self.assertTrue(self.d.journal.opened and self.d.journal.inflight)
                self.assertIsNot(current_thread(), main_thread())
                with self.lock:
                    self.calls[spec].append((opc_retry_token, req.fault_domain, self.fx.now))
                return self.respond(spec)
            client.launch_instance = Mock(side_effect=send)

    def test_four_simultaneous_calls_every_round_including_distinct_amd_placements(self):
        # Single-threaded or staggered pairs would break this barrier.
        gate = Barrier(4, timeout=4)
        def simultaneous(spec):
            self.assertTrue(all(self.d.journal.slots[s.name].since for s in self.slots))
            gate.wait()
            reject()
        self.respond = simultaneous
        with patch.object(p.random, "choice", side_effect=[6, 5]*10+[6]):
            self.fx.batch(21)
        self.assertEqual(set(self.calls), set(self.slots))
        for calls in self.calls.values():
            self.assertEqual([t for _, _, t in calls], [11*(i//2) + 6*(i%2) for i in range(21)])
        self.assertNotEqual(self.calls[p.PLAN[1]][0][1], self.calls[p.PLAN[2]][0][1])
        self.assertEqual(len({t for calls in self.calls.values() for t, _, _ in calls}), 84)
        self.assertEqual(self.d.journal.slots[p.EXTRA.name].generation, 22)
        self.assertEqual(self.fx.output.getvalue().count("并发提交 4 台"), 21)
        self.assertEqual(self.d.compute.create_compute_capacity_report.call_count, 7)
        self.assertEqual(self.t.compute.create_compute_capacity_report.call_count, 5)

    def test_mixed_success_timeout_two_limits_restart_and_longest_retry_after(self):
        arm, one, two, trial = self.slots
        def mixed(spec):
            if spec == arm:
                return accepted(spec)
            if spec == two:
                raise TimeoutError("not-for-logs")
            raise test_parallel.throttled(420 if spec == one else 720)
        self.respond = mixed
        self.fx.batch(4)
        self.assertEqual((self.d.controls.level, self.d.controls.until), (1, 10720))
        self.assertEqual(sum(k.startswith("poll/v1/limit/") for k in self.history), 1)
        self.assertEqual(sum(k.startswith("vm/v3/") and "/pending/" in k for k in self.history), 2)
        self.assertIsNotNone(self.d.ledger.watches[arm].pending)
        self.assertEqual([len(self.calls[s]) for s in self.slots], [1]*4)
        self.assertNotIn("not-for-logs", self.fx.output.getvalue())
        self.d.controls = None
        self.fx.now = 719
        self.fx.batch()
        self.assertEqual([len(self.calls[s]) for s in self.slots], [1]*4)
        self.respond = lambda spec: reject()
        self.fx.now = 720
        self.fx.batch()
        self.assertEqual(len(self.calls[arm]), 1)
        for spec in (one, two, trial):
            first, second = self.calls[spec]
            self.assertEqual(first[:2], second[:2])
            self.assertEqual(second[2], 720)
        self.assertTrue(16 <= self.d.interval <= 20)
        self.assertEqual(self.d.interval, self.t.interval)

    def test_all_four_accepted_with_stale_lists_never_replay(self):
        self.respond = accepted
        self.fx.batch(2)
        self.d.controls = None
        self.fx.batch(5)
        self.assertEqual([len(self.calls[s]) for s in self.slots], [1]*4)
        self.assertTrue(all(w.pending for w in self.d.ledger.watches.values()))
        self.assertTrue(self.t.ledger.watches[p.SECOND].pending)
        self.assertEqual(len({v[0][0] for v in self.calls.values()}), 4)

    def test_second_amd_success_and_first_amd_timeout_hold_both_on_stale_list(self):
        arm, one, two, trial = self.slots
        def partial(spec):
            if spec == two:
                return accepted(spec)
            if spec == one:
                raise TimeoutError()
            reject()
        self.respond = partial
        self.fx.batch(2)
        self.d.controls = None
        self.fx.batch(2)
        self.assertEqual([len(self.calls[s]) for s in self.slots], [4,1,1,4])
        self.assertIsNotNone(self.d.ledger.watches[two].pending)
        self.assertTrue(self.d.slot(one).since)

    def test_receipt_failure_preserves_other_acceptances_and_fails_closed(self):
        self.respond = accepted
        def record(marker, state):
            self.assertIs(current_thread(), main_thread())
            if "/pending/" in marker and marker.startswith(self.d.ledger.watches[p.PLAN[0]].prefix):
                raise TimeoutError("uncertain write")
            self.history.add(marker)
        self.d.control_receipts.save.side_effect = record
        with self.assertRaises(UncertainLaunch):
            self.fx.batch()
        self.assertTrue(self.d.journal.inflight)
        self.assertTrue(self.d.ledger.watches[p.PLAN[1]].pending)
        self.assertTrue(self.d.ledger.watches[p.PLAN[2]].pending)
        self.assertTrue(self.t.ledger.watches[p.SECOND].pending)
        self.d.controls = None
        with self.assertRaises(UncertainLaunch):
            self.fx.batch()
        self.assertEqual([len(self.calls[s]) for s in self.slots], [1]*4)

    def test_expiry_at_worker_boundary_and_no_after_deadline_replacement(self):
        with patch.object(self.t, "expired", side_effect=lambda: current_thread() is not main_thread()):
            self.fx.batch()
        self.assertNotIn(p.SECOND, self.calls)
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.t.slot(p.SECOND).since)
        self.t.stop_at = 10000
        self.fx.batch(2)
        self.assertTrue(self.t.finished)
        self.assertNotIn(p.SECOND, self.calls)

    def test_pinned_trial_payload_change_blocks_all_before_dispatch(self):
        def timeout(spec):
            if spec == p.SECOND:
                raise TimeoutError()
            reject()
        self.respond = timeout
        with self.assertRaisesRegex(p.Guard, "No pass completed"):
            self.fx.batch()
        self.d.controls = None
        self.t.images[p.ARM] = "unexpected-different-image"
        with self.assertRaises(UncertainLaunch):
            self.fx.batch()
        self.assertEqual([len(self.calls[s]) for s in self.slots], [1]*4)

    def test_throttle_prevents_follow_up_quota_reads(self):
        def mixed(spec):
            if spec == p.SECOND:
                raise test_parallel.throttled(330)
            raise oci.exceptions.ServiceError(400, "LimitExceeded", {}, "hidden")
        self.respond = mixed
        self.fx.batch(2)
        self.d.limits.get_resource_availability.assert_not_called()
        self.assertEqual(self.d.controls.until, 10330)
        self.assertEqual([len(self.calls[s]) for s in self.slots], [1]*4)

    def test_duplicate_client_or_token_prevents_writes(self):
        self.d.launch_clients[p.PLAN[2]] = self.d.launch_clients[p.PLAN[1]]
        with self.assertRaisesRegex(p.Guard, "Overlapping"):
            self.fx.batch()
        self.assertFalse(self.calls)
        self.d.launch_clients[p.PLAN[2]] = self.clients[p.PLAN[2]]
        prepare = self.d.prepare
        with patch.object(self.d, "prepare", side_effect=lambda s, img: (prepare(s, img)[0], "duplicate")):
            with self.assertRaisesRegex(p.Guard, "Overlapping"):
                self.fx.batch()
        self.assertFalse(self.calls)
