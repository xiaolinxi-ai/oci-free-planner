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
        self.d.dest, self.d.ad, self.d.subnet = "test", "example", "subnet-placeholder"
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


if __name__ == "__main__":
    unittest.main()
