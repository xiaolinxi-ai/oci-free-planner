"""Isolate the temporary slot from the original inventory and receipts."""
import io
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace as N
from unittest.mock import Mock, patch

import provision as p

def page(items):
    return N(data=items, next_page=None)

class TemporarySlot(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        env={s.key_env:'ssh-ed25519 '+chr(65+i)*68 for i,s in enumerate((*p.PLAN,p.EXTRA))}
        env.update(GITHUB_STEP_SUMMARY='', OCI_TRIAL_COMPARTMENT='extra', OCI_TRIAL_UNTIL='10000')
        self.enterContext(patch.dict(os.environ,env))
        self.now=self.enterContext(patch.object(p.time,'time',return_value=9000))
        self.enterContext(patch.object(p.time,'sleep'))
        self.owner=N(root='root',ad='ad',subnet='sn',sl='sl',scopes={'root','main'},children={'main','extra'},
                     compute=Mock(),net=Mock(),block=Mock(),iam=Mock(),images={p.ARM:'img'},
                     control_receipts=Mock(),mail_options=({},{}),run=Mock(return_value=False),ready={})
        self.owner.dest="main"
        self.owner.guard_net, self.owner.guard_rules = Mock(), Mock()
        self.owner.validate_network=Mock()
        self.owner.inventory=Mock(return_value=list(p.PLAN))
        with patch.object(p.Deployment,"init_readers"):
            self.t=t=p.TrialDeployment(self.owner)
        t.compute,t.block,t.net,t.iam=Mock(),Mock(),Mock(),Mock()
        self.owner.trial=t
        self.owner.upgrades=t.upgrades=Mock(alerts=set())
        self.owner.upgrades.check.return_value=True
        self.owner.by_name={"vm":p.PLAN[0],"vm2":p.PLAN[1]}
        self.owner.boot_disks={}
        t.boot_disks={}
        t.validate_network=Mock()
        t.ledger.restore(set())
        t.iam.list_compartments.return_value=page([N(id=c,lifecycle_state='ACTIVE') for c in t.children])
        t.compute.list_instances.return_value=page([])
        t.readers = {t.dest: p.InventoryReaders(t.compute, t.block, Mock())}
        t.readers[t.dest].volumes.list_volumes.return_value=page([])
        t.block.list_boot_volumes.return_value=page([])
        self.capacity=t.compute.create_compute_capacity_report
        self.submit=t.compute.launch_instance
        t.launch_clients = {t.target: t.compute}
        t.controls = p.Controls(Mock(), set(), True)
        t.journal = p.Journal(Mock(), [t.target.name], set())
        self.capacity.side_effect = AssertionError("Unexpected capacity request")

    def launch(self):
        batch = p.LaunchBatch(self.t)
        done = self.t.run(True, batch=batch)
        batch.execute()
        return done

    def test_exact_slot_and_ledger(self):
        t=self.t
        self.assertFalse(self.launch())
        self.submit.assert_called_once()
        req=self.submit.call_args.args[0]
        self.assertEqual((req.compartment_id,req.shape,req.shape_config.ocpus,req.shape_config.memory_in_gbs),('extra',p.ARM,2,12))
        self.assertEqual((req.source_details.boot_volume_size_in_gbs,req.source_details.boot_volume_vpus_per_gb),(50,10))
        self.assertTrue(req.create_vnic_details.assign_public_ip)
        self.capacity.assert_not_called()
        token=self.submit.call_args.kwargs['opc_retry_token']
        self.assertEqual(token,t.prepare(p.EXTRA,'newimg')[1])
        self.assertEqual((p.Deployment.cpu,p.Deployment.ram,sum(s.gb for s in p.PLAN)),(4,24,200))
        t.ledger.receipts.save.assert_called_once_with(t.ledger.markers[p.EXTRA],'success')
        self.assertFalse(self.launch())
        self.submit.assert_called_once()
        self.assertFalse(set(t.ledger.markers.values()) & set(p.LaunchLedger('main',Mock()).markers.values()))

    def test_no_creation_on_check(self):
        self.assertFalse(self.t.run(False))
        self.submit.assert_not_called()

    def test_exact_deadline(self):
        self.now.return_value=10000
        self.assertTrue(self.launch())
        self.capacity.assert_not_called()
        self.submit.assert_not_called()

    def test_late_preparation(self):
        prepare = self.t.prepare
        def late(*args):
            self.now.return_value = 10001
            return prepare(*args)
        self.t.prepare = late
        self.assertFalse(self.launch())
        self.submit.assert_not_called()

    def test_no_extra_shortage_probe(self):
        self.submit.side_effect = p.oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity")
        self.assertFalse(self.launch())
        self.submit.assert_called_once()
        self.capacity.assert_not_called()

    def test_wrong_size_rejected(self):
        prepare = self.t.prepare
        def wrong(*args):
            req, token = prepare(*args)
            req.shape_config.ocpus = 4
            return req, token
        self.t.prepare = wrong
        with self.assertRaises(p.Guard):
            self.launch()
        self.submit.assert_not_called()

    def test_unexpected_disk(self):
        self.t.block.list_boot_volumes.return_value=page([N(id='x',size_in_gbs=1,lifecycle_state='AVAILABLE')])
        with self.assertRaises(p.Guard):self.launch()
        self.submit.assert_not_called()

    def test_failed_group_read_blocks_all_following_checks(self):
        self.t.readers["extra"].volumes.list_volumes.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.launch()
        self.t.block.list_boot_volumes.assert_called_once()
        self.capacity.assert_not_called()
        self.submit.assert_not_called()

    def test_inventory_checks_every_compartment_and_page_before_launch(self):
        t = self.t
        t.scopes = {"extra", "root"}
        root = t.readers["root"] = p.InventoryReaders(Mock(), Mock(), Mock())
        root.compute.list_instances.return_value = page([])
        root.boot.list_boot_volumes.return_value = page([])
        root.volumes.list_volumes.side_effect = [
            N(data=[], next_page="next"), page([N(lifecycle_state="AVAILABLE")])]
        with self.assertRaisesRegex(p.Guard, "Extra block storage"):
            self.launch()
        t.compute.list_instances.assert_called_once_with(compartment_id="extra")
        root.compute.list_instances.assert_called_once_with(compartment_id="root")
        t.iam.list_compartments.assert_called_once()
        self.assertEqual(root.volumes.list_volumes.call_args.kwargs["page"], "next")
        self.capacity.assert_not_called()
        self.submit.assert_not_called()

    def test_only_cache_successful_mail_receipts_until_inventory_changes(self):
        self.owner.ready = {"first": ("vm", "ip")}
        self.owner.boot_disks["first"] = Mock()
        self.t.finished = True
        with patch("notify.Mailer") as mail:
            mail.return_value.send.side_effect = [False, True, True]
            for _ in range(3):
                p.reconcile(self.owner, "apply")
            self.assertEqual(mail.return_value.send.call_count, 2)
            self.owner.boot_disks["second"] = Mock()
            self.owner.ready["second"] = ("vm2", "ip2")
            p.reconcile(self.owner, "apply")
            self.assertEqual(mail.return_value.send.call_count, 3)

    def test_only_primary_continues_after_notification(self):
        self.t.run=Mock(return_value=True)
        self.t.inventory=Mock(return_value=[])
        self.t.boot_disks["trial"]=Mock()
        self.t.ready={'trial':(p.EXTRA.name,'example')}
        with patch('notify.Mailer') as cls:
            cls.return_value.send.return_value=True
            for _ in range(2):self.assertFalse(p.reconcile(self.owner,'apply'))
            self.assertTrue(self.t.finished)
            self.t.run.assert_called_once()
            self.assertEqual(self.owner.run.call_count,2)
            cls.return_value.send.assert_called_once_with(self.t.ready)
            self.t.ledger.receipts.save.assert_called_once_with(self.t.done_key,'success')

    def test_primary_complete_waits_for_extra_or_deadline(self):
        self.owner.by_name=p.BY_NAME
        self.owner.ready={i:(s.name,'ip') for i,s in enumerate(p.PLAN)}
        self.owner.boot_disks={i:Mock() for i in self.owner.ready}
        self.owner.run.return_value=True
        with patch('notify.Mailer') as cls:
            cls.return_value.send.return_value=True
            self.t.run=Mock(return_value=False)
            self.assertFalse(p.reconcile(self.owner,'apply'))
            self.t.finished=True
            self.assertTrue(p.reconcile(self.owner,'apply'))

    def test_compartment_must_be_dedicated(self):
        with patch.dict(os.environ,OCI_TRIAL_COMPARTMENT='main'):
            with self.assertRaises(p.Guard):p.TrialDeployment(self.owner)
