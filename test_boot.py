"""Exercise end-to-end lifecycle, durable identity and private alert delivery offline."""
import io
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from types import SimpleNamespace as N
from unittest.mock import Mock, patch

import oci

import notify
import provision as p


def page(*items):
    return N(data=list(items), next_page=None)


class InPlace(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, GITHUB_STEP_SUMMARY=""))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.clock = self.enterContext(patch.object(p.time, "monotonic", return_value=1000))
        self.enterContext(patch.object(p.time, "sleep"))
        self.enterContext(patch.object(p, "key", side_effect=lambda spec: "ssh-key " + spec.name))
        self.mail = self.enterContext(patch("notify.Mailer")).return_value
        self.mail.send.return_value = True
        self.history = set()
        self.receipts = Mock()
        self.receipts.delivered.side_effect = self.history.copy
        self.receipts.save.side_effect = lambda k, state: self.history.add(k)
        self.d = d = p.Deployment.__new__(p.Deployment)
        d.dest, d.ad, d.root, d.subnet = "main", "ad", "root", "net"
        d.sl, d.ready = "sec", {}
        d.children, d.scopes = {"main", "trial"}, {"main"}
        d.mail_options = ({}, {})
        d.images = {p.ARM: "image", p.MICRO: "image2"}
        d.compute, d.block, d.iam, d.net = Mock(), Mock(), Mock(), Mock()
        d.launch_clients = {spec: Mock(launch_instance=d.compute.launch_instance) for spec in p.PLAN}
        d.validate_network = Mock()
        d.report_not_before = 0.0
        d.control_receipts = self.receipts
        d.iam.list_compartments.return_value = page(*(N(id=c, lifecycle_state="ACTIVE") for c in d.children))
        d.readers = {d.dest: p.InventoryReaders(d.compute, d.block, Mock())}
        d.readers[d.dest].volumes.list_volumes.return_value = page()
        d.compute.create_compute_capacity_report.return_value = N(data=N(shape_availabilities=[
            p.m.CapacityReportShapeAvailability(instance_shape=p.ARM, available_count=1, availability_status="AVAILABLE"),
            p.m.CapacityReportShapeAvailability(instance_shape=p.MICRO, available_count=2, availability_status="AVAILABLE")]))
        self.vms, self.disks, self.links, self.nics = [], {}, [], {}
        d.compute.list_instances.side_effect = lambda **kw: page(*self.vms)
        d.block.list_boot_volumes.side_effect = lambda **kw: page(*self.disks.values())
        d.compute.list_boot_volume_attachments.side_effect = lambda **kw: page(*(
            x for x in self.links if kw.get("instance_id", x.instance_id) == x.instance_id))
        d.compute.list_vnic_attachments.side_effect = lambda **kw: page(*self.nics.values())
        d.net.get_vnic.side_effect = lambda key: N(data=self.nics[key])
        self.read = d.block.get_boot_volume
        self.read.side_effect = lambda key: N(data=self.disks[key], headers={"ETag":"v1"})
        self.put = d.block.update_boot_volume
        self.launch = d.compute.launch_instance
        self.launch.side_effect = self.create
        self.restart()

    def restart(self):
        d = self.d
        if d.journal is not None:
            d.journal.seal()
        d.ledger = p.LaunchLedger(d.dest, self.receipts, d.plan)
        d.controls = None
        d.notified = None
        with patch.object(p, "workflow_active", return_value=True):
            self.assertTrue(p.read_switch(d, "apply", 5000))

    def create(self, req, **kwargs):
        i = len(self.vms)
        vm_id, disk_id = "private-vm-" + str(i), "private-disk-" + str(i)
        self.assertEqual(req.source_details.boot_volume_vpus_per_gb, 10)
        self.vms.append(N(id=vm_id, display_name=req.display_name, compartment_id=req.compartment_id,
                          availability_domain=req.availability_domain, shape=req.shape,
                          shape_config=req.shape_config, lifecycle_state="RUNNING", metadata=req.metadata))
        self.disks[disk_id] = p.m.BootVolume(id=disk_id, compartment_id=req.compartment_id,
            availability_domain=req.availability_domain, size_in_gbs=req.source_details.boot_volume_size_in_gbs,
            lifecycle_state="AVAILABLE", vpus_per_gb=10)
        self.links.append(N(instance_id=vm_id, boot_volume_id=disk_id, lifecycle_state="ATTACHED"))
        self.nics[i] = N(instance_id=vm_id, vnic_id=i, lifecycle_state="ATTACHED", subnet_id="net",
                         is_primary=True, public_ip=f"8.8.8.{i+1}")
        return N(data=self.vms[-1], headers={"opc-work-request-id":"private-work-" + str(i)})

    def apply(self):
        return p.reconcile(self.d, "apply")

    def test_three_new_vms_update_only_vpu_and_finish_after_readback(self):
        def check_lock(*args, **kw):
            self.assertEqual(sum(k.endswith("/ready") for k in self.history), 3)
            self.assertTrue(self.mail.send.called)
        self.put.side_effect = check_lock
        self.assertFalse(self.apply())
        self.assertEqual(self.put.call_count, 3)
        self.assertEqual([c.args[0] for c in self.put.call_args_list], list(self.disks))
        for call in self.put.call_args_list:
            self.assertEqual(call.kwargs, {"if_match":"v1"})
            serializer = oci.base_client.BaseClient.__new__(oci.base_client.BaseClient)
            serializer.complex_type_mappings = oci.core.models.core_type_mapping
            self.assertEqual(serializer.sanitize_for_serialization(call.args[1]), {"vpusPerGB":120})
        self.assertFalse(self.apply())  # stale list, no new writes
        self.assertEqual(self.put.call_count, 3)
        for disk in self.disks.values():
            disk.vpus_per_gb = 120
        self.assertTrue(self.apply())
        self.mail.send.assert_called_once()
        self.restart()
        self.assertTrue(self.apply())
        self.assertEqual(self.launch.call_count, 3)
        self.assertEqual(self.put.call_count, 3)
        self.assertNotIn("private-", self.out.getvalue() + str(self.history))
        self.assertNotIn("8.8.8.", self.out.getvalue() + str(self.history))

    def test_timeout_recheck_original_after_runner_restart(self):
        self.put.side_effect = [TimeoutError("private-error"), None, None]
        self.assertFalse(self.apply())
        self.assertTrue(self.mail.send.call_args.kwargs["upgrade_warning"])
        self.assertEqual(list(self.mail.send.call_args.args[0]), [self.vms[0].id])
        for disk in self.disks.values():
            disk.vpus_per_gb = 120
        self.restart()
        self.assertTrue(self.apply())
        self.assertEqual(self.put.call_count, 3)
        self.assertEqual(self.launch.call_count, 3)

    def test_failed_upgrade_delayed_retry_no_relaunch(self):
        self.put.side_effect = [oci.exceptions.ServiceError(404, "NotAuthorizedOrNotFound", {}, "private-error"),
                                None, None, None]
        self.assertFalse(self.apply())
        for disk in list(self.disks.values())[1:]:
            disk.vpus_per_gb = 120
        self.clock.return_value += 299
        self.assertFalse(self.apply())
        self.assertEqual(self.put.call_count, 3)
        self.clock.return_value += 1
        self.assertFalse(self.apply())
        self.assertEqual(self.put.call_count, 4)
        self.assertEqual(self.put.call_args.args[0], self.put.call_args_list[0].args[0])
        self.assertEqual(self.launch.call_count, 3)
        self.assertNotIn("private-error", self.out.getvalue())

    def test_stale_empty_inventory_after_failed_upgrade_never_releases_lock(self):
        self.put.side_effect = TimeoutError()
        self.assertFalse(self.apply())
        self.vms.clear()
        self.disks.clear()
        self.restart()
        for _ in range(3):
            self.clock.return_value += 600
            self.assertFalse(self.apply())
        self.assertEqual(self.launch.call_count, 3)
        self.d.compute.terminate_instance.assert_not_called()
        self.d.block.delete_boot_volume.assert_not_called()

    def test_substituted_volume_same_size_is_blocked_across_batches(self):
        self.assertFalse(self.apply())
        original = self.links[0].boot_volume_id
        disk = self.disks.pop(original)
        disk.id = self.links[0].boot_volume_id = "private-copy"
        self.disks[disk.id] = disk
        for other in self.disks.values():
            if other is not disk:
                other.vpus_per_gb = 120
        self.restart()
        self.assertFalse(self.apply())
        self.assertEqual(self.put.call_count, 3)
        self.assertEqual(self.launch.call_count, 3)

    def test_changed_instance_id_fails_closed(self):
        self.assertFalse(self.apply())
        self.vms[0].id = "different"
        self.restart()
        with self.assertRaises(p.Guard):
            self.apply()
        self.assertEqual(self.put.call_count, 3)
        self.assertEqual(self.launch.call_count, 3)

    def test_missing_etag_or_wrong_size_blocks_update(self):
        self.read.side_effect = lambda k: N(data=self.disks[k], headers={})
        self.assertFalse(self.apply())
        self.clock.return_value += 310
        def changed(k):
            disk = p.m.BootVolume(**oci.util.to_dict(self.disks[k]))
            disk.size_in_gbs += 5
            return N(data=disk, headers={"etag":"v2"})
        self.read.side_effect = changed
        self.assertFalse(self.apply())
        self.put.assert_not_called()

    def test_wrong_attachment_at_write_and_nondefault_vpu(self):
        self.d.compute.list_boot_volume_attachments.side_effect = lambda **kw: (
            page(*self.links) if "instance_id" not in kw else page())
        self.assertFalse(self.apply())
        self.clock.return_value += 360
        for disk in self.disks.values():
            disk.vpus_per_gb = 20
        self.assertFalse(self.apply())
        self.put.assert_not_called()

    def test_nonrunning_or_no_public_ip_waits(self):
        def create(*args, **kwargs):
            result = self.create(*args, **kwargs)
            self.vms[0].lifecycle_state = "PROVISIONING"
            if len(self.vms) > 1:
                self.nics[1].public_ip = None
            return result
        self.launch.side_effect = create
        self.assertFalse(self.apply())
        self.put.assert_called_once()
        self.assertEqual(self.put.call_args.args[0], self.links[2].boot_volume_id)
        self.vms[0].lifecycle_state = "RUNNING"
        self.nics[1].public_ip = "8.8.8.2"
        self.assertFalse(self.apply())
        self.assertEqual(self.put.call_count, 3)
        self.assertEqual(self.launch.call_count, 3)

    def test_429_propagates_and_is_durable(self):
        self.put.side_effect = oci.exceptions.ServiceError(429, "TooManyRequests", {}, "private")
        with patch.object(p, "workflow_active", return_value=True):
            self.assertFalse(p.run_batch(self.d, "apply", 1))
        self.assertTrue(any(k.startswith("poll/v1/limit/") for k in self.history))
        self.put.assert_called_once()
        self.restart()
        self.assertGreater(self.d.controls.cooling(), 0)

    def test_read_only_does_not_change_disks_or_notify(self):
        self.assertFalse(self.apply())
        self.put.reset_mock()
        self.mail.reset_mock()
        self.assertFalse(p.reconcile(self.d, "check"))
        self.put.assert_not_called()
        self.mail.send.assert_not_called()

    def test_trial_cannot_finish_until_verified_even_at_cutoff(self):
        d = self.d
        d.guard_net, d.guard_rules = Mock(), Mock()
        with patch.dict(os.environ, OCI_TRIAL_COMPARTMENT="trial", OCI_TRIAL_UNTIL="9999999999"), \
             patch.object(p.Deployment, "init_readers"):
            t = d.trial = p.TrialDeployment(d)
        t.compute, t.block, t.net, t.iam = d.compute, d.block, d.net, d.iam
        t.readers = {t.dest: d.readers[d.dest]}
        t.launch_clients = {t.target: t.compute}
        d.inventory = Mock(return_value=list(d.plan))
        t.validate_network = Mock()
        d.run = Mock(return_value=False)
        t.compute.create_compute_capacity_report.return_value.data.shape_availabilities.pop()
        self.restart()
        self.assertFalse(self.apply())
        self.assertEqual((self.vms[0].shape_config.ocpus, self.vms[0].shape_config.memory_in_gbs), (2, 12))
        self.assertEqual(next(iter(self.disks.values())).size_in_gbs, 50)
        self.assertNotIn(t.done_key, self.history)
        t.stop_at = 0
        self.assertFalse(self.apply())
        self.assertFalse(t.finished)
        next(iter(self.disks.values())).vpus_per_gb = 120
        self.assertFalse(self.apply())
        self.assertTrue(t.finished)
        self.assertIn(t.done_key, self.history)
        self.put.assert_called_once()
        self.launch.assert_called_once()
        self.restart()
        self.assertTrue(t.finished)

    def test_ambiguous_launch_then_matched_running_instance_upgraded_once(self):
        def launch(req, **kwargs):
            vm = self.create(req, **kwargs).data
            vm.image_id = req.source_details.image_id
            vm.time_created = datetime.now(timezone.utc)
            if len(self.vms) == 3:
                self.d.compute.get_instance.return_value = N(data=vm)
                raise TimeoutError()
            return N(data=vm, headers={})
        self.launch.side_effect = launch
        with self.assertRaises(TimeoutError):
            self.apply()
        self.restart()
        self.assertFalse(self.apply())
        self.assertEqual(self.put.call_count, 3)
        self.assertEqual(self.launch.call_count, 3)
        for disk in self.disks.values():
            disk.vpus_per_gb = 120
        self.restart()
        self.assertTrue(self.apply())
        self.assertEqual(self.launch.call_count, 3)

    def test_external_instance_without_launch_receipt_cannot_be_upgraded(self):
        for spec in self.d.plan:
            self.create(self.d.prepare(spec, "manual-image")[0])
        self.assertFalse(self.apply())
        self.put.assert_not_called()
        self.launch.assert_not_called()

    def test_list_missing_performance_uses_live_disk(self):
        self.assertFalse(self.apply())
        for disk in self.disks.values():
            disk.vpus_per_gb = None
        def fresh(k):
            copy = p.m.BootVolume(**oci.util.to_dict(self.disks[k]))
            copy.vpus_per_gb = 120
            return N(data=copy, headers={"etag":"v2"})
        self.read.side_effect = fresh
        self.clock.return_value += 310
        self.assertTrue(self.apply())
        self.assertEqual(self.put.call_count, 3)


class NoticeTests(unittest.TestCase):
    def test_independent_private_receipts_and_restart(self):
        history = set()
        ready = {"instance-secret": ("sg-arm-01", "8.8.8.8")}
        mailer = notify.Mailer.__new__(notify.Mailer)
        mailer.topic, mailer.subscription = "topic", "subscription"
        mailer.active = Mock(return_value=True)
        mailer.ons = Mock()
        mailer.receipts = Mock()
        mailer.receipts.delivered.side_effect = history.copy
        mailer.receipts.save.side_effect = lambda k, s: history.add(k) if s == "success" else None
        with redirect_stdout(io.StringIO()) as out:
            for _ in range(2):
                self.assertTrue(mailer.send(ready))
                self.assertTrue(mailer.send(ready, upgrade_warning=True))
        self.assertEqual(mailer.ons.publish_message.call_count, 2)
        self.assertEqual(len(history), 2)
        body = mailer.ons.publish_message.call_args.args[1].body
        for expected in ("120 VPU/GB", "8.8.8.8", "sg-arm-01"):
            self.assertIn(expected, body)
        for secret in ("8.8.8.8", "instance-secret", "subscription"):
            self.assertNotIn(secret, out.getvalue() + str(history))
