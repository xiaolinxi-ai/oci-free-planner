"""Offline regression tests for the path between a capacity report and a launch."""
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import oci

import provision as p


def report_row(shape, count):
    return p.m.CapacityReportShapeAvailability(
        instance_shape=shape, available_count=count,
        availability_status="OUT_OF_HOST_CAPACITY" if count == 0 else "AVAILABLE")


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.summary = Path(self.tmp.name) / "summary"
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(self.summary)))
        self.enterContext(patch.object(p, "key", side_effect=lambda spec: "private-placeholder-" + spec.name))
        self.events = []
        self.enterContext(patch.object(p.time, "sleep", side_effect=lambda n: self.events.append(n)))
        self.d = p.Deployment.__new__(p.Deployment)
        self.d.images = {}
        self.d.report_not_before = 0.0
        self.d.dest, self.d.ad, self.d.subnet = "test", "example", "subnet-placeholder"
        self.receipts = Mock()
        self.saved = set()
        self.receipts.delivered.side_effect = self.saved.copy
        self.receipts.save.side_effect = lambda marker, state: self.saved.add(marker)
        self.d.ledger = p.LaunchLedger(self.d.dest, self.receipts)
        self.d.validate_network = Mock()
        self.d.inventory = Mock(side_effect=self.inventory)
        self.d.image = Mock(side_effect=self.image)
        self.d.compute = Mock()
        self.d.compute.create_compute_capacity_report.side_effect = self.capacity
        self.d.compute.launch_instance.side_effect = self.submit
        self.rows = [report_row(p.ARM, 1), report_row(p.MICRO, 2)]

    def inventory(self):
        self.events.append("inventory")
        return list(p.PLAN)

    def image(self, spec):
        self.events.append("image")
        return "image-placeholder-" + spec.shape

    def capacity(self, query):
        self.events.append("report")
        data = p.m.ComputeCapacityReport(shape_availabilities=self.rows)
        return SimpleNamespace(data=data)

    def submit(self, details, opc_retry_token):
        self.events.append(details.shape)

    def test_immediate_submission_and_boot_sizes(self):
        self.d.run(True)
        self.assertEqual(self.events, [
            "inventory", "image", "image", "inventory", "report",
            p.ARM, p.MICRO, p.MICRO, 10, "inventory"])
        calls = self.d.compute.launch_instance.call_args_list
        self.assertEqual(len({c.kwargs["opc_retry_token"] for c in calls}), 3)
        configs = self.d.compute.create_compute_capacity_report.call_args.args[0].shape_availabilities
        query = next(row.instance_shape_config for row in configs if row.instance_shape == p.ARM)
        self.assertEqual((query.ocpus, query.memory_in_gbs), (4, 24))
        shape = calls[0].args[0].shape_config
        self.assertEqual((shape.ocpus, shape.memory_in_gbs), (4, 24))
        self.assertTrue(all(c.args[0].shape_config is None for c in calls[1:]))
        self.assertEqual([s.gb for s in p.PLAN], [100, 50, 50])
        for call, spec in zip(calls, p.PLAN, strict=True):
            details = call.args[0]
            self.assertEqual(details.source_details.image_id, "image-placeholder-" + spec.shape)
            self.assertEqual(details.source_details.boot_volume_size_in_gbs, spec.gb)
            self.assertEqual(details.metadata["ssh_authorized_keys"], p.key(spec))
        text = self.summary.read_text()
        self.assertIn("ARM (" + p.ARM + ")", text)
        self.assertIn("AMD (" + p.MICRO + ")", text)
        self.assertEqual(text.count("收到报告至调用 SDK"), 3)
        self.assertNotIn("placeholder", text + self.output.getvalue())

    def test_timeout_and_image_refresh_keep_one_token(self):
        self.d.compute.launch_instance.side_effect = TimeoutError()
        for image in ("first", "newer"):
            self.d.images[p.ARM] = image
            self.d.ledger = p.LaunchLedger(self.d.dest, self.receipts)
            with self.assertRaises(TimeoutError):
                self.d.run(True)
        calls = self.d.compute.launch_instance.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].kwargs["opc_retry_token"], calls[1].kwargs["opc_retry_token"])
        self.assertFalse(self.saved)

    def test_no_relaunch_if_accepted_vm_temporarily_invisible(self):
        self.d.run(True)
        self.assertEqual(len(self.saved), 3)
        self.assertTrue(all(s.startswith("launched/") and "test" not in s for s in self.saved))
        self.assertFalse(self.d.run(True))
        self.d.ledger = p.LaunchLedger(self.d.dest, self.receipts)
        self.assertFalse(self.d.run(True))
        self.assertEqual(self.d.compute.launch_instance.call_count, 3)
        self.assertEqual(self.d.compute.create_compute_capacity_report.call_count, 1)

    def test_partial_success_survives_later_error(self):
        self.d.compute.launch_instance.side_effect = [None, TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.d.run(True)
        self.assertEqual(self.saved, {self.d.ledger.markers[p.PLAN[0]]})
        self.d.ledger = p.LaunchLedger(self.d.dest, self.receipts)
        self.assertFalse(self.d.run(True))
        self.assertEqual(self.d.compute.launch_instance.call_count, 2)

    def test_receipt_error_prevents_launch(self):
        self.receipts.delivered.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.d.run(True)
        self.d.compute.launch_instance.assert_not_called()

    def test_no_resubmit_after_observing_existing_slot(self):
        self.rows = [report_row(p.MICRO, 0)]
        self.d.inventory.side_effect = [list(p.PLAN[1:]), list(p.PLAN[1:]), list(p.PLAN)]
        self.assertFalse(self.d.run(True))
        self.assertEqual(len(self.saved), 1)
        self.d.ledger = p.LaunchLedger(self.d.dest, self.receipts)
        self.assertFalse(self.d.run(True))
        self.d.compute.launch_instance.assert_not_called()

    def test_capacity_lost_on_one_shape(self):
        self.d.compute.launch_instance.side_effect = [
            oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity sensitive-data"),
            None, None]
        self.d.run(True)
        self.assertEqual(self.d.compute.launch_instance.call_count, 3)
        text = self.summary.read_text()
        self.assertIn(p.PLAN[0].name + " · 创建时主机容量不足", text)
        self.assertNotIn("sensitive-data", text)

    def test_amd_loss_does_not_retry_same_shape(self):
        self.rows[0] = report_row(p.ARM, 0)
        self.d.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of host capacity")
        self.d.run(True)
        self.assertEqual(self.d.compute.launch_instance.call_count, 1)
        self.assertIn("AMD (" + p.MICRO + ") · 有余量", self.summary.read_text())

    def test_unreported_count_is_not_treated_as_two(self):
        self.rows = [report_row(p.ARM, 0), report_row(p.MICRO, None)]
        self.d.run(True)
        self.assertEqual(self.d.compute.launch_instance.call_count, 1)
        self.assertIn("报告数量 未提供", self.summary.read_text())

    def test_stale_plan(self):
        self.d.inventory.side_effect = [list(p.PLAN), list(p.PLAN[1:])]
        self.assertFalse(self.d.run(True))
        self.d.compute.create_compute_capacity_report.assert_not_called()
        self.d.compute.launch_instance.assert_not_called()

    def test_incomplete_report(self):
        self.rows.pop()
        with self.assertRaises(p.Guard):
            self.d.run(True)
        self.d.compute.launch_instance.assert_not_called()

    def test_read_only(self):
        self.d.run(False)
        self.d.compute.launch_instance.assert_not_called()
        self.assertIn("只读检查", self.summary.read_text())

    def test_throttle_stops_all_launches(self):
        self.d.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            429, "TooManyRequests", {}, "rate limited")
        with self.assertRaises(oci.exceptions.ServiceError):
            self.d.run(True)
        self.assertEqual(self.d.compute.launch_instance.call_count, 1)
        self.assertIn("OCI 限流", self.summary.read_text())

    def test_batch_real_capacity_path(self):
        self.rows = [report_row(p.ARM, 0), report_row(p.MICRO, 0)]
        clock = [0.0]
        reports = []
        def advance(seconds):
            clock[0] += seconds
        def report(query):
            reports.append(clock[0])
            advance(1)
            return self.capacity(query)
        self.d.compute.create_compute_capacity_report.side_effect = report
        self.d.image.side_effect = lambda spec: (advance(2), self.image(spec))[1]
        with patch.object(p.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(p.time, "sleep", side_effect=advance), \
             patch.object(p, "workflow_active", return_value=True):
            self.assertFalse(p.run_batch(self.d, "apply"))
        self.assertEqual(reports, [4 + i * 60 for i in range(60)])
        self.assertEqual(self.d.image.call_count, 2)
        self.assertEqual(self.d.validate_network.call_count, 60)
        self.assertEqual(self.d.inventory.call_count, 61)
        self.d.compute.launch_instance.assert_not_called()


class MinuteBatchTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.starts = []
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(p.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(p.time, "sleep", side_effect=self.advance))
        self.active = self.enterContext(patch.object(p, "workflow_active", return_value=True))
        self.check = self.enterContext(patch.object(p, "reconcile", return_value=False))

    def advance(self, seconds):
        self.now += seconds

    def test_complete_exits_without_waiting(self):
        self.check.side_effect = [False, False, True]
        self.assertTrue(p.run_batch(None, "apply"))
        self.assertEqual(self.now, 120)
        self.assertEqual(self.check.call_count, 3)

    def test_no_catch_up_bursts(self):
        def check(*_):
            self.starts.append(self.now)
            self.advance(84 if len(self.starts) == 2 else 3)
            return len(self.starts) == 4
        self.check.side_effect = check
        self.assertTrue(p.run_batch(None, "apply"))
        self.assertEqual(self.starts, [0, 60, 144, 204])

    def test_manual_check_is_single_pass(self):
        p.run_batch(None, "check")
        self.check.assert_called_once_with(None, "check")
        self.active.assert_not_called()

    def test_live_one_pass(self):
        self.assertFalse(p.run_batch(None, "apply", 1))
        self.check.assert_called_once_with(None, "apply")
        self.active.assert_called_once()

    def test_disabling_stops_batch(self):
        self.active.side_effect = [True, False]
        self.assertFalse(p.run_batch(None, "apply"))
        self.check.assert_called_once()

    def test_rate_limit_aborts_batch(self):
        self.check.side_effect = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "limited")
        with self.assertRaises(oci.exceptions.ServiceError):
            p.run_batch(None, "apply")
        self.check.assert_called_once()
        self.assertEqual(self.now, 0)


if __name__ == "__main__":
    unittest.main()
