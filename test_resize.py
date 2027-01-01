import io
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace as N
from unittest.mock import Mock, patch

import oci
import resize as r
from provision import Guard


def page(*items):
    return N(data=list(items), next_page=None)


def busy(status=500, msg="Out of host capacity.", headers=None):
    return oci.exceptions.ServiceError(status, "InternalError", headers or {}, msg)


class ResizeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.t = 1000.
        self.enterContext(patch.object(r.time, "time", side_effect=lambda: self.t))
        self.enterContext(patch.object(r.time, "monotonic", side_effect=lambda: self.t))
        self.enterContext(patch.object(r.time, "sleep", side_effect=self.advance))
        self.enterContext(patch.dict(os.environ, SSH_TRIAL_2="ssh-ed25519 " + "a"*68))
        self.history = set()
        self.store = Mock()
        self.store.save.side_effect = lambda k, state: self.history.add(k)
        x = self.x = r.Resize.__new__(r.Resize)
        x.dest, x.ad, x.subnet = "test", "ad", "subnet"
        x.vm, x.disk = r.digest("vm"), r.digest("disk")
        x.until, x.not_before, x.first_goal = 10000, 0, None
        x.target, x.failures, x.rejected = None, 0, None
        x.original_disk, x.attachments = None, Mock()
        x.gate = r.Gate(self.store, x.vm, self.history)
        x.co, x.wr, x.bs, x.net = Mock(), Mock(), Mock(), Mock()
        x.mailer, x.switch = Mock(), Mock()
        x.switch.active.return_value = True
        x.switch.floor = 0
        x.mailer.active.return_value = True
        x.mailer.send.return_value = True
        self.vm = N(id="vm", display_name=r.SECOND.name, availability_domain=x.ad,
                    lifecycle_state="RUNNING", compartment_id=x.dest, shape=r.ARM,
                    shape_config=N(ocpus=2, memory_in_gbs=12),
                    defined_tags={r.NAMESPACE: {r.TAG:x.vm}},
                    metadata={"ssh_authorized_keys":r.key(r.SECOND)})
        x.co.list_instances.return_value = page(self.vm)
        x.co.get_instance.return_value = N(data=self.vm, headers={"etag":"current"})
        self.att = N(instance_id="vm", lifecycle_state="ATTACHED", boot_volume_id="disk")
        x.attachments.list_boot_volume_attachments.return_value = page(self.att)
        x.bs.get_boot_volume.return_value = N(data=N(id="disk", size_in_gbs=50,
            vpus_per_gb=120, compartment_id=x.dest, availability_domain=x.ad,
            lifecycle_state="AVAILABLE"))
        x.co.list_vnic_attachments.return_value = page(N(vnic_id="primary", instance_id="vm",
            lifecycle_state="ATTACHED"))
        x.net.get_vnic.return_value = N(data=N(subnet_id=x.subnet, is_primary=True,
                                              public_ip="8.8.8.8"))
        x.wr.list_work_requests.return_value = page()
        x.co.update_instance.return_value = N(headers={"opc-work-request-id":"job"})

    def advance(self, n):
        self.t += n

    def restart(self):
        self.x.gate = r.Gate(self.store, self.x.vm, self.history)
        self.x.first_goal = self.x.rejected = None

    def test_binding_needs_the_completed_second_slot_and_original_disk(self):
        marker = r.LaunchLedger("test", None, (r.SECOND,)).markers[r.SECOND].split("/")[1]
        vm, disk = self.x.vm, self.x.disk
        history = {f"completed/{marker}", f"vm/v3/{marker}/ready",
                   f"vm/v3/{marker}/pending/1/{vm}/-", f"boot/v1/{marker}/{vm}/{disk}"}
        self.assertEqual(r.binding("test", history), (vm,disk))
        for h in history:
            with self.assertRaises(Guard):
                r.binding("test", history - {h})
        with self.assertRaises(Guard):
            r.binding("test", history | {f"boot/v1/{marker}/{vm}/" + "a"*32})

    def test_check_has_no_side_effects(self):
        self.assertFalse(self.x.run(False))
        self.x.co.update_instance.assert_not_called()
        self.assertFalse(self.history)
        self.x.mailer.send.assert_not_called()

    def test_never_touch_first_vm_or_replacement(self):
        for attr, value in [("id","replacement"), ("display_name","sg-arm-trial-01"),
                            ("compartment_id","other"), ("shape","other"),
                            ("metadata",{}), ("defined_tags",{}),
                            ("shape_config",N(ocpus=2,memory_in_gbs=16))]:
            with self.subTest(attr=attr), patch.object(self.vm, attr, value):
                with self.assertRaises(Guard):
                    self.x.step(True)
        self.att.boot_volume_id = "another"
        with self.assertRaises(Guard):
            self.x.step(True)
        self.x.co.update_instance.assert_not_called()

    def test_busy_and_stopped_skip_even_when_running_shape_is_old(self):
        self.vm.lifecycle_state = "STOPPED"
        self.assertFalse(self.x.step(True))
        self.vm.lifecycle_state = "RUNNING"
        self.x.wr.list_work_requests.return_value = page(N(status="IN_PROGRESS"))
        self.assertFalse(self.x.step(True))
        self.x.co.update_instance.assert_not_called()

    def test_only_shape_config_with_etag_and_no_sdk_retry(self):
        self.x.step(True)
        args, kw = self.x.co.update_instance.call_args
        self.assertEqual(args[0],"vm")
        model = oci.util.to_dict(args[1])
        self.assertEqual([k for k,v in model.items() if v is not None],["shape_config"])
        self.assertEqual({k:v for k,v in model["shape_config"].items() if v is not None},
                         {"ocpus":4, "memory_in_gbs":24})
        self.assertEqual(kw["if_match"],"current")
        self.assertIsInstance(kw["retry_strategy"],oci.retry.NoneRetryStrategy)
        self.assertTrue(kw["opc_retry_token"])
        self.assertTrue(self.x.gate.locked)
        self.x.co.terminate_instance.assert_not_called()
        self.x.co.instance_action.assert_not_called()

    def test_exact_three_second_interval_and_no_catchup(self):
        starts = []
        def reject(*args, **kw):
            starts.append(self.t)
            self.advance(17 if len(starts)==2 else 1)
            raise busy()
        self.x.co.update_instance.side_effect = reject
        with patch.object(r, "BATCH_SECONDS", 22):
            self.assertFalse(self.x.run(True))
        self.assertEqual(starts,[1000,1003,1020])
        self.restart()
        self.assertFalse(self.x.gate.locked)
        self.assertEqual(self.x.gate.until,1023)

    def test_same_version_denial_reuses_no_machine_or_disk_data(self):
        self.x.co.update_instance.side_effect = busy()
        self.x.step(True)
        self.advance(3)
        self.x.step(True)
        self.assertEqual(self.x.wr.list_work_requests.call_count, 1)
        self.assertEqual(self.x.co.get_instance.call_count, 2)
        self.assertEqual(self.x.bs.get_boot_volume.call_count, 2)
        self.assertEqual(self.x.co.update_instance.call_count, 2)
        self.x.co.get_instance.return_value.headers["etag"] = "changed"
        self.x.wr.list_work_requests.return_value = page(N(status="ACCEPTED"))
        self.advance(3)
        self.x.step(True)
        self.assertEqual(self.x.wr.list_work_requests.call_count, 2)
        self.assertEqual(self.x.co.update_instance.call_count, 2)

    def test_long_wait_or_transition_invalidates_shortcut(self):
        self.x.co.update_instance.side_effect=busy()
        self.x.step(True)
        self.advance(6)
        self.x.step(True)
        self.assertEqual(self.x.wr.list_work_requests.call_count,2)
        self.vm.lifecycle_state="MOVING"
        self.x.step(True)
        self.vm.lifecycle_state="RUNNING"
        self.advance(3)
        self.x.step(True)
        self.assertEqual(self.x.wr.list_work_requests.call_count,3)

    def test_boot_replacement_after_denial_always_stops(self):
        self.x.co.update_instance.side_effect=busy()
        self.x.step(True)
        self.advance(3)
        self.att.boot_volume_id="replacement"
        with self.assertRaises(Guard):
            self.x.step(True)
        self.x.co.update_instance.assert_called_once()

    def test_three_second_cadence_after_backoff_without_catchup(self):
        starts = []
        def respond(*args, **kw):
            starts.append(self.t)
            if len(starts) in (1, 2, 5):
                raise busy(429, "Slow down")
            raise busy()
        self.x.co.update_instance.side_effect = respond
        with patch.object(r, "BATCH_SECONDS", 198):
            self.assertFalse(self.x.run(True))
        self.assertEqual(starts, [1000, 1060, 1180, 1183, 1186])
        self.restart()
        self.assertEqual((self.x.gate.level, self.x.gate.until), (1, 1246))

    def test_normal_attempts_are_three_seconds_apart_with_response_time(self):
        starts = []
        def respond(*args, **kw):
            starts.append(self.t)
            self.advance(1.25)
            raise busy()
        self.x.co.update_instance.side_effect = respond
        with patch.object(r, "BATCH_SECONDS", 60):
            self.assertFalse(self.x.run(True))
        self.assertEqual(starts, list(range(1000,1060,3)))
        self.assertEqual(self.x.co.get_instance.call_count, 20)
        self.assertEqual(self.x.bs.get_boot_volume.call_count, 20)

    def test_slow_read_and_version_check_never_compress_three_second_writes(self):
        starts = []
        costs = iter([1.5, 0.1, 2.5, 0.1, 0.1, 0.1, 0.1, 0.1])
        def read(*a, **kw):
            self.advance(next(costs))
            return self.x.co.get_instance.return_value
        def reject(*a, **kw):
            starts.append(self.t)
            self.advance(1.1)
            raise busy()
        self.x.co.get_instance.side_effect = read
        self.x.co.update_instance.side_effect = reject
        with patch.object(r, "BATCH_SECONDS", 17):
            self.x.run(True)
        self.assertGreaterEqual(len(starts), 4)
        self.assertTrue(all(y - x >= 3 for x,y in zip(starts, starts[1:])))

    def test_after_denial_three_reads_must_all_finish_before_a_write(self):
        self.x.co.update_instance.side_effect = busy()
        self.x.step(True)
        self.advance(3)
        gate = Barrier(3, timeout=3)
        def concurrent(method):
            def read(*a, **kw):
                gate.wait()
                self.x.co.update_instance.assert_called_once()
                return method.return_value
            return read
        for method in (self.x.co.get_instance, self.x.attachments.list_boot_volume_attachments,
                       self.x.bs.get_boot_volume):
            method.side_effect = concurrent(method)
        self.x.step(True)
        self.assertEqual(self.x.co.update_instance.call_count, 2)

    def test_parallel_read_throttle_beats_timeout_and_honors_longest_retry_after(self):
        self.x.co.update_instance.side_effect = busy()
        self.x.step(True)
        self.advance(3)
        self.x.co.get_instance.side_effect = TimeoutError()
        self.x.bs.get_boot_volume.side_effect = busy(429, "Busy", {"Retry-After": "171"})
        self.x.attachments.list_boot_volume_attachments.side_effect = busy(
            429, "Busy", {"Retry-After": "121"})
        with patch.object(r, "BATCH_SECONDS", 10):
            self.x.run(True)
        self.assertEqual(self.x.gate.until,1174)
        self.x.co.update_instance.assert_called_once()

    def test_parallel_disk_drift_blocks_write_on_unchanged_vm(self):
        self.x.co.update_instance.side_effect = busy()
        self.x.step(True)
        self.advance(3)
        self.x.bs.get_boot_volume.return_value.data.vpus_per_gb = 10
        with self.assertRaises(Guard):
            self.x.step(True)
        self.x.co.update_instance.assert_called_once()

    def test_429_respects_retry_after_across_runner_boundaries(self):
        self.x.co.update_instance.side_effect = busy(429,"Slow down",{"Retry-After":"92"})
        with patch.object(r,"BATCH_SECONDS",30):
            self.x.run(True)
        self.restart()
        self.assertEqual((self.x.gate.level, self.x.gate.until),(1,1092))
        with patch.object(r,"BATCH_SECONDS",65):
            self.x.run(True)
        self.assertEqual(self.x.co.update_instance.call_count,2)
        self.restart()
        self.assertEqual((self.x.gate.level,self.x.gate.until),(2,1212))

    def test_timeout_or_unknown_500_never_unlocks_even_on_next_runner(self):
        for exc in [TimeoutError(),busy(500,"Internal processing error")]:
            self.history.clear()
            self.restart()
            self.x.co.update_instance.reset_mock()
            self.x.co.update_instance.side_effect=exc
            with patch.object(r,"BATCH_SECONDS",65):
                self.x.run(True)
                self.restart()
                self.x.run(True)
            self.x.co.update_instance.assert_called_once()

    def test_runner_killed_after_open_requires_read_only_monitoring(self):
        self.x.gate.open()
        self.restart()
        self.x.step(True)
        self.x.co.update_instance.assert_not_called()

    def test_success_waits_for_work_id_and_two_checks_and_mail_failure_only_retries_mail(self):
        self.x.step(True)
        self.restart()
        self.x.step(True)
        self.vm.shape_config = N(ocpus=4,memory_in_gbs=24)
        self.x.step(True)
        self.x.mailer.send.assert_not_called()
        self.x.wr.list_work_requests.return_value = page(N(id="job",status="SUCCEEDED",
                                                           compartment_id="test"))
        self.assertFalse(self.x.step(True))
        self.advance(5)
        self.assertFalse(self.x.step(True))
        self.x.mailer.send.assert_not_called()
        self.advance(5)
        self.x.mailer.send.side_effect = [False,True]
        self.assertFalse(self.x.step(True))
        self.restart()
        self.assertTrue(self.x.step(True))
        self.x.co.update_instance.assert_called_once()
        self.x.mailer.send.assert_called_with({"vm":("sg-arm-trial-02","8.8.8.8")},resized=True)
        self.vm.shape_config = N(ocpus=2,memory_in_gbs=12)
        self.x.step(True)
        self.x.co.update_instance.assert_called_once()

    def test_notification_receipt_distinct_from_launch_and_disk(self):
        mail = r.Mailer.__new__(r.Mailer)
        mail.ons, mail.topic, mail.subscription = Mock(),"topic","sub"
        mail.active = Mock(return_value=True)
        mail.receipts = self.store
        self.store.delivered.return_value = self.history
        targets={"vm":(r.SECOND.name,"8.8.8.8")}
        for flags in [{},{"upgrade_warning":True},{"resized":True},{"resized":True}]:
            self.assertTrue(mail.send(targets,**flags))
        self.assertEqual(mail.ons.publish_message.call_count,3)
        notice=mail.ons.publish_message.call_args.args[1]
        for value in [r.SECOND.name,"8.8.8.8","4 OCPU","24 GB"]:
            self.assertIn(value,notice.body)
        self.assertNotIn("8.8.8.8",str(self.history))

    def test_disabled_or_expired_never_submits(self):
        self.x.switch.active.return_value=False
        self.x.step(True)
        self.x.switch.active.return_value=True
        self.x.until=1000
        self.assertTrue(self.x.step(True))
        self.x.co.update_instance.assert_not_called()
        self.x.mailer.send.assert_not_called()

    def test_stop_only_targets_resize(self):
        workflow = Path(".github/workflows/resize.yml").read_text()
        self.assertNotIn("provision.yml",workflow)
        self.assertIn("workflows/resize.yml",workflow)
        self.assertIn("cancel-in-progress: false",workflow)
        switch=r.WorkflowSwitch("org/repo","local","resize.yml")
        self.addCleanup(switch.session.close)
        self.assertTrue(switch.url.endswith("/resize.yml"))
        self.assertEqual(switch.path,".github/workflows/resize.yml")
