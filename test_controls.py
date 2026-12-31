"""Offline checks for controlled probes, status reads, cooldown and disk readback."""
import io
import subprocess
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

import oci
import provision as p
import test_provision as base
from controls import Controls, retry_after


def empty_response():
    return oci.exceptions.ServiceError(500, "InternalError", {}, "Out of capacity for shape VM.Standard.A1.Flex")


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.now = 10000
        self.enterContext(patch.object(p.time, "time", side_effect=lambda: self.now))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.history = set()
        self.receipts = Mock()
        self.receipts.save.side_effect = lambda marker, state: self.history.add(marker)
        self.live = self.restore()

    def restore(self):
        return Controls(self.receipts, self.history.copy(), True)

    def test_legacy_poll_receipts_do_not_block_launches(self):
        self.history.update({"poll/v1/pause","poll/v1/start/1","poll/v1/done/1/2"})
        c=self.restore()
        self.assertTrue(c.live)
        self.assertEqual(c.cooling(), 0)
        c.throttle({})
        self.assertEqual(c.cooling(), 300)

    def test_unrecognized_record_fails_closed(self):
        self.history.add("poll/v1/bad")
        with self.assertRaises(ValueError): self.restore()

    def test_persistent_cooldown_honors_retry_after_and_recovers(self):
        self.live.throttle({"Retry-After":"550"})
        self.assertEqual(self.restore().cooling(), 550)
        self.assertEqual(self.restore().level, 1)
        self.now += 550
        self.restore().throttle({})
        self.assertEqual(self.restore().cooling(), 600)
        self.now += 600
        slow = self.restore()
        for _ in range(9):
            slow.recovered()
        self.assertEqual(self.restore().level, 2)
        slow.recovered()
        self.assertEqual(self.restore().level, 0)
        self.restore().throttle({})
        self.assertEqual(self.restore().cooling(), 300)

    def test_repeated_throttles_during_recovery_escalate_and_cap(self):
        for delay in (300, 600, 1200, 2400, 4800, 4800):
            self.live.throttle({})
            self.assertEqual(self.restore().cooling(), delay)
            self.assertEqual(self.live.clean_passes, 0)
            self.now += delay
            for _ in range(9):
                self.live.recovered()
            self.assertGreater(self.live.level, 0)
        self.live.throttle({"Retry-After": "7200"})
        self.assertEqual(self.restore().cooling(), 7200)

    def test_date_or_missing_retry_after(self):
        self.assertEqual(retry_after({"retry-after":"Thu, 01 Jan 1970 00:15:00 GMT"}, 30),870)
        self.assertEqual(retry_after({"ReTrY-AfTeR":"ignored"}, 30),0)

    def test_readonly_never_writes(self):
        readonly = Controls(self.receipts, set(), False)
        self.receipts.save.reset_mock()
        self.assertFalse(readonly.live)
        with self.assertRaises(RuntimeError): readonly.record("invalid")
        self.receipts.save.assert_not_called()


class LivePathTests(unittest.TestCase):
    def setUp(self):
        self.base = base.LaunchTests("test_immediate_submission_and_boot_sizes")
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.d = self.base.d
        self.base.now = 0
        self.d.control_receipts = self.base.receipts
        self.base.rows = [base.report_row(p.ARM, 0), base.report_row(p.MICRO, 0)]
        self.submit = self.d.compute.launch_instance
        self.report = self.d.compute.create_compute_capacity_report
        self.enterContext(patch.object(p.time, "time", side_effect=lambda: 10000 + self.base.now))

    def test_all_missing_one_attempt_per_slot_per_pass(self):
        self.submit.side_effect = empty_response()
        self.base.simulate_batch(60)
        calls = self.submit.call_args_list
        self.assertEqual(len(calls), 180)
        for start in range(0,180,3):
            self.assertCountEqual([c.args[0].display_name for c in calls[start:start+3]],p.BY_NAME.keys())
        self.assertEqual(len({c.kwargs["opc_retry_token"] for c in calls}),180)
        for c in calls:
            req = c.args[0]
            self.assertEqual(req.source_details.boot_volume_vpus_per_gb,10)
            if req.shape == p.ARM:
                self.assertEqual((req.shape_config.ocpus,req.shape_config.memory_in_gbs), (4,24))
                self.assertEqual(req.source_details.boot_volume_size_in_gbs,100)
            else:
                self.assertEqual(req.source_details.boot_volume_size_in_gbs,50)
        self.assertEqual(self.report.call_count,12)

    def test_readonly_samples_without_starting_trial(self):
        self.d.monitor_sizes = True
        self.d.mail_options = ({},{})
        self.report.side_effect = [self.base.unavailable(), self.observations()]
        with patch("notify.Mailer"):
            p.run_batch(self.d,"check")
        self.assertFalse(self.base.saved)
        self.submit.assert_not_called()

    def test_unsupported_never_probed(self):
        for row in self.base.rows:
            row.availability_status = "HARDWARE_NOT_SUPPORTED"
        self.base.simulate_batch(1)
        self.submit.assert_not_called()

    def test_both_amd_accepted_not_repeated_on_stale_inventory(self):
        self.base.rows[0].availability_status = "HARDWARE_NOT_SUPPORTED"
        def report(query):
            requested = {item.instance_shape for item in query.shape_availabilities}
            return SimpleNamespace(data=p.m.ComputeCapacityReport(shape_availabilities=[
                row for row in self.base.rows if row.instance_shape in requested]))
        self.report.side_effect = report
        self.base.simulate_batch(3)
        self.assertCountEqual([c.args[0].display_name for c in self.submit.call_args_list],
                              ["sg-amd-01", "sg-amd-02"])
        self.assertTrue(any(key.startswith("launched/") for key in self.base.saved))

    def test_only_second_micro_missing(self):
        self.d.inventory.side_effect = lambda:[p.PLAN[2]]
        self.base.rows = [base.report_row(p.MICRO,0)]
        self.submit.side_effect = empty_response()
        self.base.simulate_batch(1)
        self.assertEqual(self.submit.call_args.args[0].display_name,"sg-amd-02")

    def test_no_implicit_probe_after_rejected_normal_attempt(self):
        self.base.rows[0] = base.report_row(p.ARM,1)
        self.submit.side_effect = empty_response()
        self.base.simulate_batch(1)
        self.assertCountEqual([c.args[0].shape for c in self.submit.call_args_list], [p.ARM,p.MICRO,p.MICRO])

    def test_alt_message_does_not_block_other_shape(self):
        self.base.rows = [base.report_row(p.ARM,1),base.report_row(p.MICRO,1)]
        def mixed(req, **kw):
            if req.shape == p.ARM:
                raise empty_response()
        self.submit.side_effect = mixed
        self.base.simulate_batch(1)
        self.assertCountEqual([c.args[0].shape for c in self.submit.call_args_list],[p.ARM,p.MICRO,p.MICRO])
        self.assertTrue(all(self.d.ledger.watches[s].locked for s in p.PLAN[1:]))

    def test_permanent_failures_not_classified_as_capacity(self):
        for code,status in [("LimitExceeded",400),("QuotaExceeded",409),("NotAuthorized",403),
                            ("TooManyRequests",429)]:
            self.assertFalse(p.no_host(oci.exceptions.ServiceError(status,code,{},"Out of host capacity")))

    def test_unknown_launch_retains_same_token_after_restart(self):
        self.submit.side_effect = oci.exceptions.RequestException("private")
        with self.assertRaises(p.Guard): self.base.simulate_batch(1)
        self.d.controls = None
        with self.assertRaises(p.Guard): self.base.simulate_batch(1)
        self.assertEqual(self.submit.call_count, 6)
        first, second = self.submit.call_args_list[:3], self.submit.call_args_list[3:]
        def tokens(calls):
            return {c.args[0].display_name:c.kwargs["opc_retry_token"] for c in calls}
        self.assertEqual(tokens(first), tokens(second))
        self.assertEqual(len(set(tokens(first).values())),3)

    def test_read_switch_timeout_skips_round_only(self):
        err = subprocess.TimeoutExpired("gh",15)
        self.submit.side_effect = empty_response()
        self.base.simulate_batch(3,[True,err,err,err,True])
        self.assertEqual(self.report.call_count,1)
        self.assertEqual(self.submit.call_count,6)
        self.assertEqual(self.base.now,24)
        self.assertIn("跳过本轮",self.base.output.getvalue())

    def test_disabled_during_retry(self):
        self.base.simulate_batch(1,[subprocess.TimeoutExpired("gh",15),False])
        self.report.assert_not_called()
        self.submit.assert_not_called()

    def test_status_read_retry(self):
        self.base.receipts.delivered.side_effect = [subprocess.TimeoutExpired("gh",15),set()]
        self.submit.side_effect = empty_response()
        self.base.simulate_batch(1)
        self.assertEqual(self.submit.call_count,3)
        self.assertEqual(self.base.receipts.delivered.call_count,2)

    def test_429_delays_following_passes_across_restart(self):
        self.d.inventory.side_effect = lambda: [p.PLAN[0]]
        self.base.rows = [base.report_row(p.ARM,0)]
        self.submit.side_effect = oci.exceptions.ServiceError(429,"TooManyRequests",{"Retry-After":"570"},"private")
        self.base.simulate_batch(2)
        self.submit.assert_called_once()
        self.d.controls = None
        starts = []
        def reject(*args, **kwargs):
            starts.append((self.base.now, self.d.interval))
            raise empty_response()
        self.submit.side_effect = reject
        with patch.object(p.random, "randint", return_value=18), patch.object(p, "POLL_SECONDS", (5,)):
            self.base.simulate_batch(44)
        self.assertEqual(starts, [(576 + i * 18, 18) for i in range(10)] + [(756, 5), (761, 5)])
        self.assertEqual(self.report.call_count, 4)  # Initial report, then passes 33, 36 and 41.
        self.assertEqual(self.d.controls.level, 0)
        self.assertEqual(self.submit.call_args_list[0].kwargs, self.submit.call_args_list[1].kwargs)

    def test_network_read_429_stops_both_plans_and_restores_slow_cadence(self):
        self.d.root,self.d.sl,self.d.scopes,self.d.children="root","sl",{"root","test"},{"test","trial"}
        self.d.trial = Mock(finished=False, ready={}, done_key="trial", root=self.d.root, sl=self.d.sl,
                            ad=self.d.ad, subnet=self.d.subnet, children=self.d.children,
                            dest="trial",scopes={"trial"})
        self.d.trial.ledger.watches = {}
        self.d.trial.run.return_value = False
        self.d.validate_network.side_effect = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "")
        self.enterContext(patch.object(p.random, "randint", return_value=18))
        self.base.simulate_batch(3)
        self.d.validate_network.assert_called_once()
        self.d.trial.run.assert_not_called()
        self.submit.assert_not_called()
        self.d.validate_network.side_effect = None
        self.submit.side_effect = empty_response()
        self.d.controls = None
        self.base.simulate_batch(18)
        self.d.trial.run.assert_called_once()
        self.assertEqual((self.d.interval, self.d.trial.interval), (18, 18))
        self.assertEqual(self.d.controls.level, 1)

    def test_slowest_retry_after_wins_over_other_inventory_errors(self):
        failures = [TimeoutError(), oci.exceptions.ServiceError(429, "TooManyRequests", {"Retry-After": "360"}, ""),
                    oci.exceptions.ServiceError(429, "TooManyRequests", {"Retry-After": "720"}, "")]
        with self.assertRaises(oci.exceptions.ServiceError) as ctx:
            p.inventory_group(*[(Mock(side_effect=err), {}) for err in failures])
        self.assertIs(ctx.exception, failures[-1])

    def observations(self):
        data = []
        for n in (3,1,2):
            row = base.report_row(p.ARM,1)
            row.instance_shape_config = p.m.CapacityReportInstanceShapeConfig(ocpus=n,memory_in_gbs=n*6)
            data.append(row)
        return SimpleNamespace(data=p.m.ComputeCapacityReport(shape_availabilities=data))

    def test_small_sizes_cannot_trigger_any_launch(self):
        self.d.monitor_sizes = True
        self.d.mail_options=({},{})
        self.report.side_effect = [self.base.unavailable(), self.observations()]
        with patch("notify.Mailer"):
            p.run_batch(self.d,"check")
        self.submit.assert_not_called()
        self.assertIn("1 核 6 GB AVAILABLE · 2 核 12 GB AVAILABLE · 3 核 18 GB AVAILABLE", self.base.output.getvalue())

    def test_unlabelled_samples_rotate_without_guessing(self):
        self.d.monitor_sizes = True
        log = p.RunLog()
        self.base.rows = [base.report_row(p.ARM,1)]
        for _ in range(4):
            self.d.observe_sizes(log)
        requests = [c.args[0].shape_availabilities for c in self.report.call_args_list]
        self.assertEqual([len(q) for q in requests],[3,1,1,1])
        self.assertEqual([q[0].instance_shape_config.ocpus for q in requests[1:]],[1,2,3])
        self.submit.assert_not_called()

    def test_disk_readback_and_tuning_warning(self):
        self.d.block=Mock()
        self.d.block.get_boot_volume.return_value.data = p.m.BootVolume(id="private",vpus_per_gb=120)
        self.d.check_performance("sg-arm-01",p.m.BootVolume(id="private"))
        self.assertIn("配置 120 · 当前 120",self.base.output.getvalue())
        self.assertNotIn("::warning::",self.base.output.getvalue())
        self.d.check_performance("sg-amd-01",p.m.BootVolume(vpus_per_gb=120,auto_tuned_vpus_per_gb=10))
        self.assertIn("::warning::sg-amd-01",self.base.output.getvalue())
        self.assertNotIn("private",self.base.output.getvalue())
        self.d.block.update_boot_volume.assert_not_called()
        self.submit.assert_not_called()
