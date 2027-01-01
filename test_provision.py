"""Offline regression tests for direct launches with guarded inventory and request receipts."""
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


class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(p, "POLL_SECONDS", (12, 12)))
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
        self.d.ready, self.d.boot_disks = {}, {}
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
        self.d.launch_clients = {spec: Mock(launch_instance=self.d.compute.launch_instance) for spec in p.PLAN}
        self.d.compute.create_compute_capacity_report.side_effect = AssertionError("Unexpected capacity request")
        self.d.compute.launch_instance.side_effect = self.submit

    def inventory(self):
        self.events.append("inventory")
        return list(p.PLAN)

    def image(self, spec):
        self.events.append("image")
        return "image-placeholder-" + spec.shape

    def live(self):
        if self.d.journal is None:
            self.d.controls = p.Controls(self.receipts, self.saved, True)
            self.d.journal = p.Journal(Mock(), [s.name for s in p.PLAN], set())
        return p.reconcile(self.d, "apply")

    def submit(self, details, opc_retry_token):
        self.events.append(details.shape)

    def test_immediate_submission_and_boot_sizes(self):
        self.live()
        self.assertEqual(self.events[:4], ["inventory", "image", "image", "inventory"])
        self.assertCountEqual(self.events[4:7], [p.ARM, p.MICRO, p.MICRO])
        self.assertEqual(self.events[7:], [10, "inventory"])
        order = [s.name for s in p.PLAN]
        calls = sorted(self.d.compute.launch_instance.call_args_list,
                       key=lambda c: order.index(c.args[0].display_name))
        self.assertEqual(len({c.kwargs["opc_retry_token"] for c in calls}), 3)
        self.d.compute.create_compute_capacity_report.assert_not_called()
        shape = calls[0].args[0].shape_config
        self.assertEqual((shape.ocpus, shape.memory_in_gbs), (4, 24))
        self.assertTrue(all(c.args[0].shape_config is None for c in calls[1:]))
        self.assertEqual([s.gb for s in p.PLAN], [100, 50, 50])
        for call, spec in zip(calls, p.PLAN, strict=True):
            details = call.args[0]
            self.assertEqual(details.source_details.image_id, "image-placeholder-" + spec.shape)
            self.assertEqual(details.source_details.boot_volume_size_in_gbs, spec.gb)
            self.assertEqual(details.source_details.boot_volume_vpus_per_gb, 10)
            self.assertEqual(details.metadata["ssh_authorized_keys"], p.key(spec))
        text = self.summary.read_text()
        self.assertIn("ARM (" + p.ARM + ")", text)
        self.assertIn("AMD (" + p.MICRO + ")", text)
        self.assertEqual(text.count("直接提交"), 3)
        self.assertNotIn("placeholder", text + self.output.getvalue())

    def test_timeout_blocks_replay_when_image_changes(self):
        self.d.compute.launch_instance.side_effect = TimeoutError()
        self.d.inventory.side_effect = lambda: [p.PLAN[0]]
        self.d.images[p.ARM] = "first"
        with self.assertRaises(TimeoutError):
            self.live()
        self.d.images[p.ARM] = "newer"
        with self.assertRaises(p.UncertainLaunch):
            self.live()
        self.d.compute.launch_instance.assert_called_once()
        self.assertEqual(self.saved, {self.d.ledger.markers[s] for s in p.PLAN[1:]})

    def test_no_relaunch_if_accepted_vm_temporarily_invisible(self):
        self.live()
        self.assertEqual(len(self.saved), 3)
        self.assertTrue(all(s.startswith("launched/") and "test" not in s for s in self.saved))
        self.assertFalse(self.live())
        self.d.ledger = p.LaunchLedger(self.d.dest, self.receipts)
        self.assertFalse(self.live())
        self.assertEqual(self.d.compute.launch_instance.call_count, 3)
        self.d.compute.create_compute_capacity_report.assert_not_called()

    def test_partial_success_survives_later_error(self):
        def partial(details, **kw):
            if details.shape == p.MICRO:
                raise TimeoutError()
        self.d.compute.launch_instance.side_effect = partial
        with self.assertRaises(TimeoutError):
            self.live()
        self.assertEqual(self.saved, {self.d.ledger.markers[p.PLAN[0]]})
        self.d.ledger = p.LaunchLedger(self.d.dest, self.receipts)
        self.d.compute.launch_instance.side_effect = self.submit
        self.assertFalse(self.live())
        calls = self.d.compute.launch_instance.call_args_list
        self.assertEqual(len(calls), 5)
        self.assertCountEqual([c.args[0].display_name for c in calls[3:]], ["sg-amd-01","sg-amd-02"])
        for spec in p.PLAN[1:]:
            tokens = [c.kwargs["opc_retry_token"] for c in calls if c.args[0].display_name == spec.name]
            self.assertEqual(tokens[0], tokens[1])

    def test_receipt_error_prevents_launch(self):
        self.receipts.delivered.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.live()
        self.d.compute.launch_instance.assert_not_called()

    def test_no_resubmit_after_observing_existing_slot(self):
        self.d.inventory.side_effect = [list(p.PLAN[1:]), list(p.PLAN[1:]), list(p.PLAN)]
        self.d.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of host capacity")
        self.assertFalse(self.live())
        self.assertEqual(len(self.saved), 1)
        self.d.ledger = p.LaunchLedger(self.d.dest, self.receipts)
        self.assertFalse(self.live())
        calls = self.d.compute.launch_instance.call_args_list
        self.assertEqual([c.args[0].shape for c in calls], [p.MICRO]*4)

    def test_capacity_lost_on_one_shape(self):
        def mixed(details, **kw):
            if details.shape == p.ARM:
                raise oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity sensitive-data")
        self.d.compute.launch_instance.side_effect = mixed
        self.live()
        self.assertEqual(self.d.compute.launch_instance.call_count, 3)
        text = self.summary.read_text()
        self.assertIn(p.PLAN[0].name + " · 创建时主机容量不足", text)
        self.assertNotIn("sensitive-data", text)

    def test_each_missing_amd_only_once_even_when_both_rejected(self):
        self.d.inventory.side_effect = lambda: list(p.PLAN[1:])
        self.d.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of host capacity")
        self.live()
        calls = self.d.compute.launch_instance.call_args_list
        self.assertCountEqual([c.args[0].display_name for c in calls], ["sg-amd-01", "sg-amd-02"])
        self.assertEqual(self.summary.read_text().count("创建时主机容量不足"), 2)

    def test_unarmed_path_never_submits(self):
        with self.assertRaisesRegex(p.Guard, "Missing live launch coordinator"):
            self.d.run(True)
        self.d.compute.launch_instance.assert_not_called()

    def test_stale_plan(self):
        self.d.inventory.side_effect = [list(p.PLAN), list(p.PLAN[1:])]
        self.assertFalse(self.live())
        self.d.compute.create_compute_capacity_report.assert_not_called()
        self.d.compute.launch_instance.assert_not_called()

    def test_drift_in_one_disk_blocks_all_direct_submissions(self):
        prepare = self.d.prepare
        def oversized(spec, image):
            req, token = prepare(spec, image)
            if spec == p.PLAN[-1]:
                req.source_details.boot_volume_size_in_gbs = 200
            return req, token
        self.d.prepare = oversized
        with self.assertRaisesRegex(p.Guard, "configuration drift"):
            self.live()
        self.d.compute.launch_instance.assert_not_called()

    def test_read_only(self):
        self.d.run(False)
        self.d.compute.launch_instance.assert_not_called()
        self.assertIn("只读检查", self.summary.read_text())

    def test_throttle_stops_followup_submissions(self):
        self.d.inventory.side_effect = lambda: [p.PLAN[0]]
        self.d.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            429, "TooManyRequests", {}, "rate limited")
        with self.assertRaises(oci.exceptions.ServiceError):
            self.live()
        self.d.compute.launch_instance.assert_called_once()
        self.assertIn("OCI 限流", self.summary.read_text())

    def test_direct_batch_refreshes_inventory_after_first_image_lookup(self):
        self.d.compute.launch_instance.side_effect = oci.exceptions.ServiceError(
            500, "InternalError", {}, "Out of host capacity")
        self.assertFalse(self.simulate_batch(60))
        self.d.compute.create_compute_capacity_report.assert_not_called()
        self.assertEqual(self.d.compute.launch_instance.call_count, 180)
        self.assertEqual(self.d.image.call_count, 2)
        self.assertEqual(self.d.validate_network.call_count, 60)
        self.assertEqual(self.d.inventory.call_count, 61)
        self.assertEqual(self.now, 59 * 12)

    def simulate_batch(self, passes, active=None):
        self.d.control_receipts = self.receipts
        self.now = 0.0
        def sleep(seconds):
            self.now += seconds
            self.events.append(seconds)
        with patch.object(p.time, "monotonic", side_effect=lambda: self.now), \
             patch.object(p.time, "sleep", side_effect=sleep), \
             patch.object(p, "workflow_active", return_value=True, side_effect=active):
            return p.run_batch(self.d, "apply", passes)

    def test_real_sdk_request_exception_retries_then_recovers(self):
        api = self.d.inventory
        api.side_effect = [oci.exceptions.RequestException(p.http_errors.ReadTimeout("private-endpoint")),
                           oci.exceptions.ConnectTimeout("private-endpoint"), None,
                           None]
        self.assertFalse(self.simulate_batch(2))
        self.assertEqual(api.call_count, 4)
        self.assertEqual(self.d.inventory.call_count, 4)
        self.assertEqual(self.d.validate_network.call_count, 4)
        self.d.image.assert_not_called()
        self.assertEqual(self.now, 12)
        output = self.output.getvalue()
        self.assertIn("实例和磁盘清单 · ReadTimeout", output)
        self.assertIn("ConnectTimeout", output)
        self.assertIn("2 秒后重试 1/2", output)
        self.assertIn("5 秒后重试 2/2", output)
        self.assertIn("重试成功", output)
        self.assertNotIn("private-endpoint", output)
        self.d.compute.launch_instance.assert_not_called()

    def test_exhausted_read_retries_skip_only_one_pass(self):
        api = self.d.inventory
        api.side_effect = [oci.exceptions.RequestException("private-url") for _ in range(3)] + [None]
        self.assertFalse(self.simulate_batch(2))
        self.assertEqual(api.call_count, 4)
        self.assertEqual(self.now, 12)
        self.assertIn("::warning::实例和磁盘清单", self.output.getvalue())
        self.assertNotIn("private-url", self.output.getvalue())
        self.d.compute.launch_instance.assert_not_called()

    def test_wrapped_non_requests_protocol_failure(self):
        self.assertEqual(p.transient_reason(oci.exceptions.RequestException(
            ValueError("sensitive response header"))), "RequestException")

    def test_read_only_retry_cannot_launch(self):
        api = self.d.inventory
        api.side_effect = [oci.exceptions.RequestException("private"), list(p.PLAN), list(p.PLAN)]
        self.d.mail_options = ({}, {})
        with patch("notify.Mailer") as mail, patch.object(p, "workflow_active") as active:
            self.assertFalse(p.run_batch(self.d, "check"))
        self.assertEqual(api.call_count, 3)
        mail.return_value.send.assert_not_called()
        self.d.compute.launch_instance.assert_not_called()
        active.assert_not_called()

    def test_slow_reads_use_next_scheduled_pass(self):
        calls = []
        def read():
            calls.append(self.now)
            if len(calls) <= 1:
                self.now += 31
                raise oci.exceptions.RequestException(p.http_errors.ReadTimeout())
            return None
        self.d.inventory.side_effect = read
        self.simulate_batch(2)
        self.assertEqual(calls, [0, 31])
        self.d.compute.launch_instance.assert_not_called()

    def test_ambiguous_launch_waits_for_inventory_next_round(self):
        self.d.compute.launch_instance.side_effect = oci.exceptions.RequestException("private")
        self.d.inventory.side_effect = [[p.PLAN[0]], [p.PLAN[0]], None]
        self.assertFalse(self.simulate_batch(2))
        self.assertEqual(self.now, 12)
        self.d.compute.launch_instance.assert_called_once()
        self.assertIn("实例创建 · RequestException", self.output.getvalue())
        self.assertNotIn("秒后重试", self.output.getvalue())

    def test_ambiguous_launch_reuses_same_token_after_recheck(self):
        self.d.inventory.side_effect = lambda: [p.PLAN[0]]
        self.d.compute.launch_instance.side_effect = [oci.exceptions.RequestException("private"), None]
        self.simulate_batch(2)
        calls = self.d.compute.launch_instance.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.now, 22)
        self.assertEqual(calls[0].kwargs["opc_retry_token"], calls[1].kwargs["opc_retry_token"])
        self.assertEqual(self.d.validate_network.call_count, 2)
        self.d.compute.create_compute_capacity_report.assert_not_called()

    def test_inventory_unavailable_never_treated_as_empty(self):
        self.d.inventory.side_effect = oci.exceptions.RequestException("private")
        with self.assertRaises(p.Guard):
            self.simulate_batch(2)
        self.assertEqual(self.d.inventory.call_count, 6)
        self.assertEqual(self.now, 19)
        self.d.compute.create_compute_capacity_report.assert_not_called()
        self.d.compute.launch_instance.assert_not_called()

    def test_retry_rechecks_workflow_enabled(self):
        self.d.validate_network.side_effect = oci.exceptions.RequestException("private")
        self.assertFalse(self.simulate_batch(1, [True, False]))
        self.assertEqual(self.now, 2)
        self.d.validate_network.assert_called_once()
        self.d.compute.launch_instance.assert_not_called()

    def test_recheck_new_inventory_after_refresh_failure(self):
        self.d.inventory.side_effect = [list(p.PLAN), oci.exceptions.ServiceError(
            503, "Unavailable", {}, "private"), [p.PLAN[1]], None]
        self.simulate_batch(1)
        self.d.compute.launch_instance.assert_called_once()
        self.assertEqual(self.d.compute.launch_instance.call_args.args[0].shape, p.MICRO)
        self.assertIn("HTTP 503", self.output.getvalue())
        self.assertNotIn("private", self.output.getvalue())

    def test_network_429_blocks_all_writes_despite_good_inventory(self):
        self.d.validate_network.side_effect = oci.exceptions.ServiceError(
            429, "TooManyRequests", {"Retry-After": "420"}, "private")
        self.assertFalse(self.simulate_batch(3))
        self.assertEqual(self.d.controls.level, 1)
        self.assertGreaterEqual(self.d.controls.cooling(), 420)
        self.d.validate_network.assert_called_once()
        self.d.inventory.assert_called_once()
        self.d.compute.launch_instance.assert_not_called()

    def test_permanent_failures_are_not_retried(self):
        for exc in (p.Guard("drift"), oci.exceptions.RequestException(p.http_errors.SSLError("certificate")),
                    oci.exceptions.RequestException(p.http_errors.InvalidURL("bad URL")),
                    *(oci.exceptions.ServiceError(status, "Failure", {}, "private")
                      for status in (400, 401, 403, 404, 409, 501))):
            with self.subTest(kind=type(exc).__name__, code=getattr(exc, "status", None)):
                self.d.validate_network.reset_mock()
                self.d.validate_network.side_effect = exc
                with self.assertRaises(type(exc)):
                    self.simulate_batch(2)
                self.d.validate_network.assert_called_once()
                self.d.compute.launch_instance.assert_not_called()


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.starts = []
        self.enterContext(patch.object(p.random, "uniform", side_effect=lambda low, high: low))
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
        self.assertEqual(self.now, 7)
        self.assertEqual(self.check.call_count, 3)

    def test_no_catch_up_bursts(self):
        def check(*_):
            self.starts.append(self.now)
            self.advance(84 if len(self.starts) == 2 else 1)
            return len(self.starts) == 4
        self.check.side_effect = check
        self.assertTrue(p.run_batch(None, "apply"))
        self.assertEqual(self.starts, [0, 3.5, 87.5, 91])

    def test_manual_check_is_single_pass(self):
        p.run_batch(None, "check")
        self.check.assert_called_once_with(None, "check")
        self.active.assert_not_called()

    def test_live_one_pass(self):
        self.assertFalse(p.run_batch(None, "apply", 1))
        self.check.assert_called_once_with(None, "apply")
        self.active.assert_called_once()

    def test_notification_timeout_never_immediately_replayed(self):
        self.check.side_effect = [oci.exceptions.RequestException("private"), True]
        self.assertTrue(p.run_batch(SimpleNamespace(stage="邮件通知"), "apply", 2))
        self.assertEqual(self.now, 3.5)

    def test_do_not_start_new_round_near_job_timeout(self):
        def slow(*_):
            self.advance(90)
            return False
        self.check.side_effect = slow
        self.assertFalse(p.run_batch(None, "apply"))
        self.assertLess(self.check.call_count, p.BATCH_SIZE)
        self.assertLess(self.now, 64 * 60)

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
