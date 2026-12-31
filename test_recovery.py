"""Exercise the same provisioning checks used by the live batch, with offline OCI replies."""
from datetime import datetime, timezone
from types import SimpleNamespace as N
import unittest
from unittest.mock import Mock

import oci
import provision as p
import recovery as r
import test_provision as base
from attempts import Slot, UncertainLaunch


def page(*items, more=None):
    return N(data=list(items), next_page=more)


def request(key="work-secret", status="FAILED", operation="LaunchInstance", dest="test", finished=1):
    return N(id=key, operation_type=operation, compartment_id=dest, status=status, time_finished=finished)


def reply(vm="vm-secret", work="work-secret"):
    return N(data=N(id=vm), headers={"Opc-Work-Request-Id": work})


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.q = self.client.list_work_requests
        self.pending = r.from_response(9, reply())

    def test_missing_wrong_or_unfinished_work_must_hold(self):
        for resp in (page(), page(request(key="different")), page(request(dest="elsewhere")),
                     page(request(operation="TerminateInstance")), page(request(finished=None)),
                     page(request(status="SUCCEEDED")), page(request(status="IN_PROGRESS")),
                     page(request(status="CANCELED"))):
            self.q.return_value = resp
            self.assertNotEqual(r.confirm(self.client, "test", self.pending, "vm-secret"), "FAILED")

    def test_exact_id_even_when_filtered(self):
        self.q.return_value = page(request())
        self.assertEqual(r.confirm(self.client, "test", self.pending, "unrelated"), "UNKNOWN")
        self.q.assert_not_called()
        self.assertEqual(r.confirm(self.client, "test", self.pending, "vm-secret"), "FAILED")
        self.q.assert_called_once_with(compartment_id="test", resource_id="vm-secret")

    def test_pagination_and_legacy_requires_unique_resource(self):
        old = r.Pending(4, self.pending.instance, "-")
        self.assertEqual(r.confirm(self.client, "test", old, None), "UNKNOWN")
        self.q.side_effect = [page(request(operation="TerminateInstance"), more="next"),
                              page(request()), page(request(), request(key="different"))]
        self.assertEqual(r.confirm(self.client, "test", old, "vm-secret"), "FAILED")
        self.assertEqual(self.q.call_args.kwargs["page"], "next")
        self.assertEqual(r.confirm(self.client, "test", old, "vm-secret"), "UNKNOWN")

    def test_denied_or_429_cannot_prove_failure(self):
        for status in (403, 404, 429):
            self.q.side_effect = oci.exceptions.ServiceError(status, "error", {}, "private")
            if status == 429:
                with self.assertRaises(oci.exceptions.ServiceError):
                    r.confirm(self.client, "test", self.pending, None)
            else:
                self.assertEqual(r.confirm(self.client, "test", self.pending, None), "NO_ACCESS")

    def test_invalid_receipts_and_unclosed_recovery_fail_closed(self):
        pending = "vm/v3/tag/pending/" + self.pending.encode()
        failed = pending.replace("/pending/", "/failed/")
        for invalid in ({failed}, {pending + "??"}, {pending, pending.replace("/9/", "/8/")}):
            with self.assertRaises(UncertainLaunch):
                r.Watch("launched/tag", invalid)
        w = r.Watch("launched/tag", {failed, pending})
        with self.assertRaises(UncertainLaunch):
            w.advance(Mock(), Mock(), Slot(9), {})


class BatchRecovery(unittest.TestCase):
    def setUp(self):
        self.base = base.LaunchTests("test_immediate_submission_and_boot_sizes")
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.d = self.base.d
        self.d.control_receipts = self.base.receipts
        self.d.work = Mock()
        self.q = self.d.work.list_work_requests
        self.q.return_value = page(request())
        self.d.inventory.side_effect = lambda: [p.PLAN[0]]
        self.base.rows = [base.report_row(p.ARM, 1)]
        self.submit = self.d.compute.launch_instance
        self.submit.side_effect = [reply(), reply("vm-two", "work-two")]
        self.d.tombstones = {r.digest("vm-secret"): "vm-secret"}

    def restart(self):
        self.d.controls = self.d.journal = None
        self.d.ledger = p.LaunchLedger(self.d.dest, self.base.receipts)
        self.d.report_not_before = 0

    def test_real_path_two_clean_passes_then_new_token_and_no_replay(self):
        self.base.simulate_batch(3)
        self.submit.assert_called_once()
        self.q.assert_called_once()
        self.assertEqual(self.d.slot(p.PLAN[0]).generation, 1)
        self.assertTrue(any("/failed/" in s for s in self.base.saved))
        self.restart()
        self.base.simulate_batch(4)
        self.assertEqual(self.submit.call_count, 2)
        one, two = self.submit.call_args_list
        self.assertNotEqual(one.kwargs, two.kwargs)
        self.assertEqual(two.args[0].fault_domain, "FAULT-DOMAIN-1")
        self.assertEqual(two.args[0].shape_config.ocpus, 4)
        self.assertEqual(two.args[0].source_details.boot_volume_vpus_per_gb, 10)
        self.assertNotIn("secret", str(self.base.saved) + self.base.output.getvalue())
        self.restart()
        self.base.simulate_batch(2)
        self.assertEqual(self.submit.call_count, 2)

    def test_saved_pending_then_restart_and_404_stays_locked(self):
        self.base.simulate_batch(1)
        self.restart()
        self.q.side_effect = oci.exceptions.ServiceError(404, "notfound", {}, "private")
        self.base.simulate_batch(6)
        self.submit.assert_called_once()
        self.assertEqual(self.d.slot(p.PLAN[0]).generation, 0)

    def test_verified_instance_then_disappearance_never_replaced(self):
        self.base.simulate_batch(1)
        self.d.inventory.side_effect = lambda: []
        self.base.simulate_batch(1)
        self.assertTrue(any(s.endswith("/ready") for s in self.base.saved))
        self.restart()
        self.d.inventory.side_effect = lambda: [p.PLAN[0]]
        self.base.simulate_batch(6)
        self.submit.assert_called_once()
        self.q.assert_not_called()

    def test_stale_inventory_after_successful_work_never_replaced(self):
        self.q.return_value = page(request(status="SUCCEEDED"))
        self.base.simulate_batch(8)
        self.submit.assert_called_once()
        self.assertFalse(any("/failed/" in s for s in self.base.saved))

    def test_legacy_exact_terminal_recovered_and_amd_continues(self):
        marker = self.d.ledger.markers[p.PLAN[0]]
        self.base.saved.add(marker)
        self.base.receipts.accepted_at = {marker: 900}
        self.d.terminal_vms = [N(shape=p.ARM, instance=None, id="vm-secret",
                                compartment_id="test", availability_domain="example",
                                shape_config=N(ocpus=4, memory_in_gbs=24),
                                time_created=datetime.fromtimestamp(899, tz=timezone.utc))]
        self.d.inventory.side_effect = lambda: list(p.PLAN)
        self.d.compute.create_compute_capacity_report.side_effect = lambda details: N(data=N(
            shape_availabilities=[base.report_row(row.instance_shape, 0) for row in details.shape_availabilities]))
        self.submit.side_effect = oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity")
        self.base.simulate_batch(3)
        calls = self.submit.call_args_list
        self.assertEqual([x.args[0].shape for x in calls[:4]], [p.MICRO]*4)
        self.assertCountEqual([x.args[0].shape for x in calls[4:]], [p.MICRO,p.MICRO,p.ARM])
        self.assertEqual(next(x.args[0].fault_domain for x in calls if x.args[0].shape==p.ARM),
                         "FAULT-DOMAIN-1")
        self.assertIn(marker,self.base.saved)
        self.restart()
        self.base.simulate_batch(1)
        self.assertEqual(self.submit.call_count, 10)

    def test_intervening_cleanup_or_missing_evidence_does_not_release(self):
        self.base.simulate_batch(1)
        self.d.inventory.side_effect = [[p.PLAN[0]], None, [p.PLAN[0]]]
        self.base.simulate_batch(3)
        self.q.assert_not_called()
        self.submit.assert_called_once()

    def test_throttle_during_failure_check_applies_to_entire_batch(self):
        self.q.side_effect = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "private")
        self.base.simulate_batch(8)
        self.submit.assert_called_once()
        self.q.assert_called_once()
        self.assertTrue(any(x.startswith("poll/v1/limit/") for x in self.base.saved))
        self.assertFalse(any("/failed/" in x for x in self.base.saved))

    def test_old_unknown_receipt_remains_blocked(self):
        self.base.saved.add(self.d.ledger.markers[p.PLAN[0]])
        self.base.simulate_batch(5)
        self.submit.assert_not_called()
        self.q.assert_not_called()

    def test_accepted_failure_and_termination_are_distinct_and_counted_once(self):
        self.base.simulate_batch(3)
        row = self.d.stats.groups["A1 4/24", "AUTO"]
        self.assertEqual((row.accepted, row.ready, row.failed, row.terminated), (1,0,1,1))
        self.assertIn("本批按请求故障域统计", self.base.summary.read_text())
        self.restart()
        self.base.simulate_batch(3)
        new = self.d.stats.groups["A1 4/24", "FAULT-DOMAIN-1"]
        self.assertEqual((new.calls, new.accepted, new.inherited, new.terminated, new.failed), (1,1,0,0,0))
        self.assertNotIn(("A1 4/24", "AUTO"), self.d.stats.groups)

    def test_missing_vm_is_not_termination_evidence(self):
        self.d.tombstones = {}
        self.base.simulate_batch(3)
        row = self.d.stats.groups["A1 4/24", "AUTO"]
        self.assertEqual((row.accepted, row.ready, row.failed, row.terminated), (1,0,1,0))

    def test_carry_in_ready_counted_once_across_batches(self):
        self.d.tombstones = {}
        self.base.simulate_batch(1)
        self.restart()
        self.d.inventory.side_effect = lambda: []
        self.base.simulate_batch(3)
        row = self.d.stats.groups["A1 4/24", "AUTO"]
        self.assertEqual((row.accepted, row.inherited, row.ready, row.terminated), (0,1,1,0))
        self.restart()
        self.base.simulate_batch(2)
        self.assertFalse(self.d.stats.groups)
        self.submit.assert_called_once()

    def test_statistics_failure_cannot_prevent_acceptance_receipt(self):
        from unittest.mock import patch
        import metrics
        with patch.object(metrics, "Counts", side_effect=ValueError("private")):
            self.base.simulate_batch(1)
        self.assertTrue(self.d.stats.disabled)
        self.assertIn("汇总不可用", self.base.output.getvalue())
        self.assertNotIn("private", self.base.output.getvalue())
        self.restart()
        self.q.return_value = page()
        self.base.simulate_batch(6)
        self.submit.assert_called_once()
