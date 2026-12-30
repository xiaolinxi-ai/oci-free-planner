"""Run both compartments, with independent fake SDK sessions and a shared journal."""
from contextlib import redirect_stdout
import io
import os
import threading
from types import SimpleNamespace as N
import unittest
from unittest.mock import Mock, patch

import oci
import provision as p
import boot


def page(*rows):
    return N(data=list(rows), next_page=None)


def throttled(seconds):
    return oci.exceptions.ServiceError(429, "TooManyRequests", {"Retry-After": str(seconds)}, "private")


class PairedPolling(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        env = dict(OCI_TENANCY="root", OCI_COMPARTMENT="main", OCI_TRIAL_COMPARTMENT="extra",
                   OCI_TRIAL_UNTIL="9999999999", OCI_SUBNET="subnet", OCI_SECURITY_LIST="rule",
                   OCI_USER="user", OCI_FINGERPRINT="fingerprint", OCI_SIGNING_KEY="secret",
                   OCI_AD="ad:AP-SINGAPORE-2-AD-1")
        for index, spec in enumerate((*p.PLAN, p.EXTRA)):
            env[spec.key_env] = "ssh-ed25519 " + chr(65 + index) * 68
        self.enterContext(patch.dict(os.environ, env))
        for client in ("core.ComputeClient", "core.VirtualNetworkClient", "core.BlockstorageClient",
                       "identity.IdentityClient", "limits.LimitsClient", "work_requests.WorkRequestClient"):
            self.enterContext(patch("oci." + client, side_effect=lambda *args, **kw: Mock()))
        self.history = set()
        receipts = self.enterContext(patch.object(p, "Receipts")).return_value
        receipts.delivered.side_effect = self.history.copy
        receipts.save.side_effect = lambda key, state: self.history.add(key)
        self.now = 0.0
        self.enterContext(patch.object(p, "workflow_active", return_value=True))
        self.enterContext(patch.object(p.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(p.time, "time", side_effect=lambda: 10000 + self.now))
        self.enterContext(patch.object(p.time, "sleep", side_effect=self.advance))
        self.enterContext(patch.object(p.random, "randint", return_value=9))
        self.d = d = p.Deployment()
        self.t = d.trial
        self.trace = []
        d.guard_net.get_subnet.return_value = N(data=N(lifecycle_state="AVAILABLE", compartment_id="root",
            security_list_ids=["rule"], prohibit_public_ip_on_vnic=False))
        rule = N(protocol="6", source="192.0.2.1/32", tcp_options=N(destination_port_range=N(min=22, max=22)))
        d.guard_net.get_security_list.return_value = N(data=N(ingress_security_rules=[rule]))
        d.images.update({p.ARM:"arm-image", p.MICRO:"micro-image"})
        for x in [d, self.t]:
            x.iam.list_compartments.return_value = page(*(N(id=c, lifecycle_state="ACTIVE") for c in d.children))
            x.compute.list_instances.return_value = page()
            x.block.list_volumes.return_value = page()
            x.block.list_boot_volumes.return_value = page()
            x.compute.create_compute_capacity_report.side_effect = self.report
            x.compute.launch_instance.side_effect = self.reject

    def advance(self, seconds):
        self.now += seconds

    def report(self, request):
        is_sample = len(request.shape_availabilities) == 3
        self.trace.append((self.d.round_number, "sample" if is_sample else request.compartment_id, self.now))
        return N(data=N(shape_availabilities=[N(instance_shape=item.instance_shape, available_count=0,
            availability_status=p.NO_HOST, instance_shape_config=item.instance_shape_config,
            fault_domain=item.fault_domain) for item in request.shape_availabilities]))

    def reject(self, req, **kwargs):
        self.assertIs(threading.current_thread(), threading.main_thread())
        self.trace.append((self.d.round_number, req.display_name, self.now))
        raise oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity")

    def batch(self, count=1):
        return p.run_batch(self.d, "apply", count)

    def test_three_parallel_reads_then_serial_launch_and_one_shared_check(self):
        d, t = self.d, self.t
        for attr in ("compute", "block", "net", "iam"):
            self.assertIsNot(getattr(d, attr), getattr(t, attr))
        self.assertIsNot(d.net, d.guard_net)
        gate = threading.Barrier(3, timeout=4)
        def together(call):
            def read(*args, **kw):
                gate.wait()
                return call(*args, **kw)
            return read
        with patch.object(d, "inventory", together(d.inventory)), \
             patch.object(t, "inventory", together(t.inventory)), \
             patch.object(d, "validate_network", together(d.validate_network)):
            self.assertFalse(self.batch())
        self.assertEqual([e for _, e, _ in self.trace], ["main", "sg-arm-01", "extra", "sg-arm-trial-01"])
        d.guard_net.get_subnet.assert_called_once_with("subnet")
        d.guard_net.get_security_list.assert_called_once_with("rule")
        d.iam.list_compartments.assert_called_once()
        t.iam.list_compartments.assert_not_called()
        self.assertEqual(d.compute.list_instances.call_count, 2)
        t.compute.list_instances.assert_called_once_with(compartment_id="extra")

    def test_8_to_10_start_intervals_and_every_tenth_sample_after_both_plans(self):
        p.random.randint.side_effect = [8,9,10] * 7
        self.assertFalse(self.batch(21))
        self.assertEqual(self.d.guard_net.get_subnet.call_count, 21)
        samples = [i for i, (_, kind, _) in enumerate(self.trace) if kind == "sample"]
        self.assertEqual([self.trace[i][0] for i in samples], [10,20])
        self.assertEqual([self.trace[i-1][1] for i in samples], ["sg-arm-trial-01"]*2)
        for label in ["main","extra"]:
            starts = [stamp for _, kind, stamp in self.trace if kind == label]
            self.assertEqual([b-a for a,b in zip(starts,starts[1:])], ([8,9,10]*7)[:20])
        self.assertEqual(self.t.compute.launch_instance.call_count, 21)
        self.assertEqual(self.d.compute.launch_instance.call_count, 21)

    def test_read_failure_then_fresh_inventory_blocks_stale_launch(self):
        self.t.compute.list_instances.side_effect = [TimeoutError(), page(N(lifecycle_state="PROVISIONING",
            display_name=p.EXTRA.name, compartment_id="extra", shape=p.ARM, availability_domain=self.d.ad,
            shape_config=N(ocpus=2, memory_in_gbs=12), metadata={}, id="new"))]
        self.assertFalse(self.batch())
        self.assertEqual(self.d.guard_net.get_subnet.call_count, 2)
        self.assertEqual(self.d.compute.list_instances.call_count, 4)
        self.t.compute.launch_instance.assert_not_called()
        self.d.compute.launch_instance.assert_called_once()

    def test_fatal_inventory_error_never_submits_either_plan(self):
        self.t.block.list_boot_volumes.return_value = page(N(id="orphan", size_in_gbs=50, lifecycle_state="AVAILABLE"))
        with self.assertRaises(p.Guard):
            self.batch()
        self.assertFalse(self.trace)
        self.assertFalse(self.history)

    def test_network_drift_or_wrong_scope_blocks_both(self):
        self.d.guard_net.get_subnet.return_value.data.security_list_ids = ["changed"]
        with self.assertRaises(p.Guard):
            self.batch()
        self.assertFalse(self.trace)
        self.t.subnet = "different"
        with self.assertRaises(p.Guard):
            self.batch()
        self.assertFalse(self.trace)

    def test_slowest_parallel_429_overrides_timeout_and_stops_both(self):
        self.d.guard_net.get_subnet.side_effect = throttled(330)
        self.d.compute.list_instances.side_effect = TimeoutError("private")
        self.t.block.list_volumes.side_effect = throttled(540)
        self.assertFalse(self.batch(4))
        self.assertFalse(self.trace)
        self.assertEqual(self.d.controls.until, 10540)
        self.assertNotIn("private", self.output.getvalue())

    def test_shared_backoff_and_ten_recovery_passes_at_new_timing(self):
        self.t.compute.list_instances.side_effect = throttled(60)
        self.batch()
        self.t.compute.list_instances.side_effect = None
        self.d.controls = None
        self.now = 300
        self.batch(11)
        for kind in ["main","extra"]:
            self.assertEqual([t for _, k, t in self.trace if k == kind], [300+i*18 for i in range(11)])
        self.assertEqual((self.d.interval, self.t.interval, self.d.controls.level), (9,9,0))

    def test_stale_trial_read_after_slow_primary_is_discarded(self):
        def slow(*args, **kw):
            self.advance(12)
            return self.reject(*args, **kw)
        self.d.compute.launch_instance.side_effect = slow
        self.t.block.list_volumes.side_effect = [page(), page(N(lifecycle_state="AVAILABLE"))]
        with self.assertRaisesRegex(p.Guard, "Extra block storage"):
            self.batch()
        self.assertEqual(self.t.compute.list_instances.call_count, 2)
        self.t.compute.launch_instance.assert_not_called()

    def test_no_resubmission_across_restart_with_all_four_accepted_and_stale_lists(self):
        def accepted(req, **kw):
            return N(data=N(id="private-" + req.display_name), headers={"opc-work-request-id":"work-" + req.display_name})
        for plan in (self.d, self.t):
            plan.compute.launch_instance.side_effect = accepted
            plan.compute.create_compute_capacity_report.side_effect = lambda req: N(data=N(
                shape_availabilities=[N(instance_shape=item.instance_shape, available_count=2,
                availability_status="AVAILABLE", instance_shape_config=item.instance_shape_config)
                for item in req.shape_availabilities]))
        self.assertFalse(self.batch())
        self.d.controls = None
        self.assertFalse(self.batch(2))
        calls = self.d.compute.launch_instance.call_args_list + self.t.compute.launch_instance.call_args_list
        self.assertEqual([c.args[0].display_name for c in calls], [s.name for s in (*p.PLAN,p.EXTRA)])
        self.assertEqual(len({c.kwargs["opc_retry_token"] for c in calls}), 4)
        self.assertEqual([c.args[0].source_details.boot_volume_size_in_gbs for c in calls], [100,50,50,50])
        self.assertEqual([c.args[0].source_details.boot_volume_vpus_per_gb for c in calls], [10]*4)
        self.assertEqual(boot.TARGET,120)
        self.assertEqual([(c.args[0].shape_config.ocpus, c.args[0].shape_config.memory_in_gbs)
                          for c in calls if c.args[0].shape == p.ARM], [(4,24),(2,12)])
        self.assertNotIn("private-", str(self.history))
