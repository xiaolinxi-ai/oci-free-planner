"""Offline migration of one completed temporary VM to a second, independent target."""
from types import SimpleNamespace as N
import os
import unittest
from unittest.mock import Mock, patch

from attempts import Journal, UncertainLaunch, Slot
from recovery import digest, Pending
import provision as p
import test_boot as bootcase
import test_parallel as parallel


class ExtendedJournal(unittest.TestCase):
    def setUp(self):
        self.names = [x.name for x in (*p.PLAN, p.EXTRA)]
        self.history = {"attempt/v2/1", "attempt/v2/1/99_17_0_21", "attempt/v2/2",
                        "attempt/v2/2/101_18.555." + "a"*16 + ".2_0_22"}
        self.receipts = Mock()
        self.receipts.save.side_effect = lambda key, state: self.history.add(key)

    def restored(self):
        return Journal(self.receipts, self.names, self.history, append_slot=p.SECOND.name)

    def test_existing_slots_and_ambiguous_replay_survive(self):
        old = Journal(None, self.names, self.history)
        j = self.restored()
        self.assertEqual(j.seq, old.seq)
        self.assertEqual({k: j.slots[k] for k in self.names}, old.slots)
        self.assertEqual(j.slots[p.SECOND.name], Slot())
        j.begin()
        j.slots[p.SECOND.name].rejected()
        j.slots[p.SECOND.name].plan("b"*16)
        j.seal()
        self.assertEqual(j.slots, self.restored().slots)
        with self.assertRaises(UncertainLaunch):
            Journal(None, self.names, self.history)

    def test_reject_rollback_partial_migration_and_interruption(self):
        with self.assertRaises(UncertainLaunch):
            Journal(None, self.names, self.history, append_slot=p.EXTRA.name)
        self.history.add("attempt/v2/3")
        with self.assertRaises(UncertainLaunch):
            self.restored()
        self.history.update({"attempt/v2/3/1_2_3_4_5","attempt/v2/4","attempt/v2/4/1_2_3_4"})
        with self.assertRaises(UncertainLaunch):
            self.restored()


def prior(history, trial, old_vm, old_disk):
    marker = p.LaunchLedger(trial.dest, None, (p.EXTRA,)).markers[p.EXTRA].split("/")[-1]
    record = Pending(22, digest(old_vm), digest("old-work"), 0)
    history.update({"completed/" + marker, f"vm/v3/{marker}/ready",
                    f"vm/v3/{marker}/pending/" + record.encode(),
                    f"boot/v1/{marker}/{digest(old_vm)}/{digest(old_disk)}",
                    "attempt/v2/1", "attempt/v2/1/50_34_0_22"})


class TrialPair(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, OCI_TRIAL_TARGET=p.SECOND.name,
                                      SSH_TRIAL_2="ssh-ed25519 " + "E"*68))
        self.fx = fx = parallel.PairedPolling("test_parallel_preflight_then_concurrent_launch")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.t = t = fx.t
        self.history = fx.history
        self.vm = N(id="previous", display_name=p.EXTRA.name, compartment_id=t.dest,
                    lifecycle_state="RUNNING", shape=p.ARM, availability_domain=t.ad,
                    shape_config=N(ocpus=2, memory_in_gbs=12))
        self.disk = N(id="previous-boot", compartment_id=t.dest, lifecycle_state="AVAILABLE",
                      size_in_gbs=50, availability_domain=t.ad)
        prior(self.history, t, self.vm.id, self.disk.id)
        t.compute.list_instances.return_value = parallel.page(self.vm)
        t.block.list_boot_volumes.return_value = parallel.page(self.disk)
        self.launch = t.compute.launch_instance

    def test_completed_trials_leave_three_parallel_targets_on_shorter_interval(self):
        self.history.add(self.t.done_key)
        with patch.object(p.random, "choice", side_effect=[3, 4, 3, 4, 3]):
            self.fx.batch(5)
        self.assertTrue(self.t.finished)
        self.launch.assert_not_called()
        self.t.compute.create_compute_capacity_report.assert_not_called()
        self.t.block.update_boot_volume.assert_not_called()
        self.t.compute.update_instance.assert_not_called()
        for spec in p.PLAN:
            self.assertEqual([t for _, name, t in self.fx.trace if name == spec.name],
                             [0, 3, 7, 10, 14])

    def test_second_only_uses_new_key_and_no_additional_security_group(self):
        self.fx.batch(11)
        self.assertEqual(self.launch.call_count, 11)
        for call in self.launch.call_args_list:
            req = call.args[0]
            self.assertEqual(req.display_name, p.SECOND.name)
            self.assertEqual(req.metadata["ssh_authorized_keys"], p.key(p.SECOND))
            self.assertEqual(req.shape, p.ARM)
            self.assertEqual((req.shape_config.ocpus, req.shape_config.memory_in_gbs), (2,12))
            self.assertEqual((req.source_details.boot_volume_size_in_gbs,
                              req.source_details.boot_volume_vpus_per_gb), (50,10))
            self.assertIsNone(req.create_vnic_details.nsg_ids)
            self.assertTrue(req.create_vnic_details.assign_public_ip)
        self.assertEqual(self.t.slot(p.EXTRA).generation, 22)
        self.assertEqual(self.t.slot(p.SECOND).generation, 11)
        self.assertEqual(self.t.compute.create_compute_capacity_report.call_count, 3)
        self.t.block.update_boot_volume.assert_not_called()
        self.t.net.update_vnic.assert_not_called()
        self.assertEqual(self.fx.d.compute.launch_instance.call_count, 33)
        self.assertNotIn("previous-boot", self.fx.output.getvalue())

    def test_first_slot_never_replaced_after_removal(self):
        self.t.compute.list_instances.return_value = parallel.page()
        self.t.block.list_boot_volumes.return_value = parallel.page()
        self.fx.batch(3)
        self.assertEqual([x.args[0].display_name for x in self.launch.call_args_list],[p.SECOND.name]*3)

    def test_different_instance_and_orphan_disk_cannot_use_previous_allowance(self):
        self.vm.id = "different"
        with self.assertRaises(p.Guard):
            self.fx.batch()
        self.vm.id = "previous"
        self.disk.id = "foreign"
        with self.assertRaises(p.Guard):
            self.fx.batch()
        self.launch.assert_not_called()
        self.fx.d.compute.launch_instance.assert_not_called()

    def test_missing_previous_completion_or_binding_blocks_both_plans(self):
        for prefix in ("completed/", "boot/v1/", "vm/v3/"):
            with self.assertRaises(p.Guard):
                self.t.protect_first({k for k in self.history if not k.startswith(prefix)})
        self.history.add(next(k for k in self.history if k.startswith("boot/"))[:-1]+"xx")
        with self.assertRaises(p.Guard):
            self.fx.batch()
        self.launch.assert_not_called()

    def test_reused_trial_key_is_rejected(self):
        with patch.dict(os.environ, SSH_TRIAL_2=os.environ["SSH_TRIAL"]):
            with self.assertRaises(p.Guard):
                p.TrialDeployment(self.fx.d)

    def test_expiry_blocks_second_slot_only(self):
        self.t.stop_at = 10000
        self.fx.batch(3)
        self.launch.assert_not_called()
        self.assertEqual(self.fx.d.compute.launch_instance.call_count, 9)
        self.assertTrue(self.t.finished)

    def test_accepted_second_still_locked_across_runner_change(self):
        self.launch.side_effect = None
        self.launch.return_value = N(data=N(id="accepted-second"), headers={"opc-work-request-id":"work-two"})
        self.t.work.list_work_requests.return_value = parallel.page()
        self.fx.batch(4)
        self.fx.d.controls = None
        self.fx.batch(5)
        self.launch.assert_called_once()
        self.assertFalse(self.t.finished)
        self.assertNotIn(self.t.done_key, self.history)


class VerifiedSecond(unittest.TestCase):
    def test_second_only_gets_upgraded_and_notified_once(self):
        fx = bootcase.InPlace("test_trial_cannot_finish_until_verified_even_at_cutoff")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        d = fx.d
        d.guard_net, d.guard_rules = Mock(), Mock()
        with patch.dict(os.environ, OCI_TRIAL_COMPARTMENT="trial", OCI_TRIAL_UNTIL="9999999999",
                        OCI_TRIAL_TARGET=p.SECOND.name), patch.object(p.Deployment, "init_readers"):
            t = d.trial = p.TrialDeployment(d)
        t.compute, t.block, t.net, t.iam = d.compute, d.block, d.net, d.iam
        t.readers = {t.dest: d.readers[d.dest]}
        t.launch_clients = {t.target: t.compute}
        d.inventory = Mock(return_value=list(d.plan))
        d.run = Mock(return_value=False)
        t.compute.create_compute_capacity_report.return_value.data.shape_availabilities.pop()
        request, _ = t.prepare(p.EXTRA, "previous-image")
        fx.create(request)
        vm = fx.vms[0]
        old = next(iter(fx.disks.values()))
        old.vpus_per_gb = 120
        prior(fx.history, t, vm.id, old.id)
        fx.restart()
        self.assertFalse(t.finished)
        self.assertFalse(fx.apply())
        self.assertNotIn(t.done_key, fx.history)
        self.assertEqual(len(fx.vms), 2)
        new = list(fx.disks.values())[-1]
        self.assertNotEqual(new.id, old.id)
        self.assertEqual(fx.put.call_args.args[0], new.id)
        self.assertEqual(fx.mail.send.call_args.args[0], {fx.vms[1].id: (p.SECOND.name,"8.8.8.2")})
        new.vpus_per_gb = 120
        self.assertFalse(fx.apply())
        self.assertTrue(t.finished)
        fx.restart()
        self.assertTrue(t.finished)
        fx.launch.assert_called_once()
        fx.mail.send.assert_called_once()
        fx.put.assert_called_once()
