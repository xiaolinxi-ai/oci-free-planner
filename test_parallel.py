"""Run both compartments, with independent fake SDK sessions and a shared journal."""
from contextlib import redirect_stdout
import io
import os
import threading
from types import SimpleNamespace as N
import unittest
from unittest.mock import DEFAULT, Mock, patch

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
        env = dict(GITHUB_STEP_SUMMARY="", OCI_TENANCY="root", OCI_COMPARTMENT="main", OCI_TRIAL_COMPARTMENT="extra",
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
        self.enterContext(patch.object(p.random, "uniform", side_effect=lambda low, high: low))
        self.enterContext(patch.object(p, "workflow_active", return_value=True))
        self.enterContext(patch.object(p.time, "monotonic", side_effect=lambda: self.now))
        self.enterContext(patch.object(p.time, "time", side_effect=lambda: 10000 + self.now))
        self.enterContext(patch.object(p.time, "sleep", side_effect=self.advance))
        self.d = d = p.Deployment()
        self.t = d.trial
        self.trace = []
        d.guard_net.get_subnet.return_value = N(data=N(lifecycle_state="AVAILABLE", compartment_id="root",
            security_list_ids=["rule"], prohibit_public_ip_on_vnic=False))
        rule = N(protocol="6", source="192.0.2.1/32", tcp_options=N(destination_port_range=N(min=22, max=22)))
        d.guard_rules.get_security_list.return_value = N(data=N(ingress_security_rules=[rule]))
        d.images.update({p.ARM:"arm-image", p.MICRO:"micro-image"})
        for x in [d, self.t]:
            x.iam.list_compartments.return_value = page(*(N(id=c, lifecycle_state="ACTIVE") for c in d.children))
            for reader in x.readers.values():
                reader.compute.list_instances.return_value = page()
                reader.volumes.list_volumes.return_value = page()
                reader.boot.list_boot_volumes.return_value = page()
            x.compute.create_compute_capacity_report.side_effect = AssertionError("Unexpected capacity request")
            x.compute.launch_instance.side_effect = self.reject
            for client in x.launch_clients.values():
                client.launch_instance = x.compute.launch_instance

    def advance(self, seconds):
        self.now += seconds

    def reject(self, req, **kwargs):
        self.trace.append((self.d.round_number, req.display_name, self.now))
        raise oci.exceptions.ServiceError(500, "InternalError", {}, "Out of host capacity")

    def batch(self, count=1):
        return p.run_batch(self.d, "apply", count)

    def test_parallel_preflight_then_concurrent_launch(self):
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
        self.assertCountEqual([e for _, e, _ in self.trace], [s.name for s in (*p.PLAN,p.EXTRA)])
        d.guard_net.get_subnet.assert_called_once_with("subnet")
        d.guard_rules.get_security_list.assert_called_once_with("rule")
        d.iam.list_compartments.assert_called_once()
        t.iam.list_compartments.assert_not_called()
        d.compute.list_instances.assert_called_once_with(compartment_id="main")
        d.readers["root"].compute.list_instances.assert_called_once_with(compartment_id="root")
        t.compute.list_instances.assert_called_once_with(compartment_id="extra")

    def test_all_twelve_preflight_queries_overlap_with_separate_clients(self):
        d, t = self.d, self.t
        clients = [d.guard_net, d.guard_rules, d.iam]
        methods = [d.guard_net.get_subnet, d.guard_rules.get_security_list, d.iam.list_compartments]
        for scope in (*d.readers.values(), *t.readers.values()):
            clients.extend([scope.compute, scope.boot, scope.volumes])
            methods.extend([scope.compute.list_instances, scope.boot.list_boot_volumes,
                            scope.volumes.list_volumes])
        self.assertEqual(len(set(clients)), 12)
        barrier = threading.Barrier(12, timeout=5)
        def overlap(*args, **kwargs):
            barrier.wait()
            return DEFAULT
        for method in methods:
            method.side_effect = overlap
        self.assertFalse(self.batch())
        for method in methods:
            method.assert_called_once()
        self.assertEqual(self.d.compute.launch_instance.call_count, 3)
        self.assertEqual(self.t.compute.launch_instance.call_count, 1)

    def test_root_boot_page_429_stops_both_and_overrides_other_failures(self):
        root = self.d.readers["root"]
        root.boot.list_boot_volumes.side_effect = [N(data=[], next_page="2"), throttled(630)]
        self.d.guard_rules.get_security_list.side_effect = throttled(400)
        self.t.compute.list_instances.side_effect = TimeoutError()
        self.batch(4)
        self.assertEqual(root.boot.list_boot_volumes.call_count, 2)
        self.assertEqual(root.boot.list_boot_volumes.call_args.kwargs["page"], "2")
        self.assertEqual(self.d.controls.until, 10630)
        self.assertFalse(self.trace)

    def test_primary_launch_429_stops_all_subsequent_groups(self):
        self.d.compute.launch_instance.side_effect = throttled(480)
        self.batch(4)
        self.assertEqual(self.d.controls.until, 10480)
        self.assertEqual(self.d.compute.launch_instance.call_count, 3)
        self.t.compute.launch_instance.assert_called_once()
        self.assertEqual(sum(g.limited for g in self.d.stats.groups.values()), 3)
        self.assertEqual(sum(g.shortage for g in self.d.stats.groups.values()), 1)

    def test_github_budget_floor_applies_to_both_plans(self):
        self.d.switch = N(floor=7, unchanged=False)
        self.batch(3)
        for spec in (*p.PLAN,p.EXTRA):
            self.assertEqual([t for _, name, t in self.trace if name == spec.name], [0, 7, 14])

    def test_jittered_interval_respects_github_floor_until_revalidated(self):
        self.d.switch = N(floor=5, unchanged=False)
        def active(plan):
            if self.now >= 5:
                plan.switch.floor = 0
                plan.switch.unchanged = True
            return True
        with patch.object(p, "workflow_active", side_effect=active):
            self.batch(3)
        for spec in (*p.PLAN, p.EXTRA):
            self.assertEqual([t for _, name, t in self.trace if name == spec.name], [0, 5, 8.5])

    def test_shared_jitter_without_any_formal_or_diagnostic_reports(self):
        self.assertEqual(p.POLL_SECONDS, (3.5, 4.0))
        intervals = [3.5, 4, 3.75, 3.625] * 5
        with patch.object(p.random, "uniform", side_effect=intervals + [3.5]) as jitter:
            self.assertFalse(self.batch(21))
            self.assertEqual(jitter.call_count, 21)
            jitter.assert_called_with(3.5, 4.0)
        self.assertEqual(self.d.guard_net.get_subnet.call_count, 21)
        self.assertEqual(len(self.trace), 84)
        self.d.compute.create_compute_capacity_report.assert_not_called()
        self.t.compute.create_compute_capacity_report.assert_not_called()
        self.assertEqual(self.output.getvalue().count("创建请求组间隔 "), 20)
        for spec in (*p.PLAN,p.EXTRA):
            starts = [stamp for _, kind, stamp in self.trace if kind == spec.name]
            self.assertEqual([b-a for a,b in zip(starts,starts[1:])], intervals)
        self.assertEqual(self.t.compute.launch_instance.call_count, 21)
        self.assertEqual(self.d.compute.launch_instance.call_count, 63)

    def test_read_failure_then_fresh_inventory_blocks_stale_launch(self):
        self.t.compute.list_instances.side_effect = [TimeoutError(), page(N(lifecycle_state="PROVISIONING",
            display_name=p.EXTRA.name, compartment_id="extra", shape=p.ARM, availability_domain=self.d.ad,
            shape_config=N(ocpus=2, memory_in_gbs=12), metadata={}, id="new"))]
        with patch.object(p.random, "uniform", return_value=3.75) as jitter:
            self.assertFalse(self.batch(1))
            jitter.assert_called_once_with(3.5, 4.0)
        self.assertEqual(self.now, 2)
        self.assertEqual(self.d.guard_net.get_subnet.call_count, 2)
        self.assertEqual(self.d.compute.list_instances.call_count, 2)
        self.assertEqual(self.d.readers["root"].compute.list_instances.call_count, 2)
        self.t.compute.launch_instance.assert_not_called()
        self.assertEqual(self.d.compute.launch_instance.call_count, 3)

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
        self.t.readers["extra"].volumes.list_volumes.side_effect = throttled(540)
        self.assertFalse(self.batch(4))
        self.assertFalse(self.trace)
        self.assertEqual(self.d.controls.until, 10540)
        self.assertNotIn("private", self.output.getvalue())

    def test_shared_backoff_then_staged_recovery_and_normal_observation(self):
        self.t.compute.list_instances.side_effect = throttled(60)
        self.batch()
        self.t.compute.list_instances.side_effect = None
        self.d.controls = None
        self.now = 300
        with patch.object(p.random, "randint", side_effect=lambda lo, hi: hi) as jitter:
            self.batch(31)
            self.assertEqual([c.args for c in jitter.call_args_list],
                             [(16, 20)]*3 + [(8, 10)]*3 + [(5, 6)]*4)
        for spec in (*p.PLAN, p.EXTRA):
            starts = [t for _, k, t in self.trace if k == spec.name]
            self.assertEqual(starts[0], 300)
            self.assertEqual([b-a for a, b in zip(starts, starts[1:])],
                             [20]*3 + [10]*3 + [6]*4 + [3.5]*20)
        self.assertEqual((self.d.interval, self.t.interval, self.d.controls.level), (3.5, 3.5, 0))

    def test_second_429_during_recovery_extends_shared_cooldown(self):
        self.d.guard_net.get_subnet.side_effect = throttled(0)
        self.batch()
        self.now = 300
        self.d.guard_net.get_subnet.side_effect = None
        with patch.object(p.random, "randint", return_value=16):
            self.batch(2)
        self.now += 16
        self.t.compute.list_instances.side_effect = throttled(45)
        self.batch()
        self.assertEqual((self.d.controls.level, self.d.controls.until), (2, 10932))
        self.t.compute.list_instances.side_effect = None
        self.d.controls = None
        self.now = 931
        self.batch()
        for deployment in [self.d, self.t]:
            self.assertEqual(deployment.compute.launch_instance.call_count, 2*len(deployment.plan))

    @patch.object(p, "POLL_SECONDS", (2, 2))
    def test_two_second_pass_defers_read_retry_to_next_round(self):
        self.t.compute.list_instances.side_effect = [TimeoutError(), TimeoutError(), page()]
        self.batch(3)
        self.assertEqual(self.t.compute.list_instances.call_count, 3)
        self.assertEqual(self.d.guard_net.get_subnet.call_count, 3)
        for spec in (*p.PLAN, p.EXTRA):
            self.assertEqual([(n, t) for n, name, t in self.trace if name == spec.name], [(3, 4)])

    @patch.object(p, "POLL_SECONDS", (3, 3))
    def test_read_retries_share_one_deadline_per_pass(self):
        self.t.compute.list_instances.side_effect = [TimeoutError(), TimeoutError(), page()]
        self.batch(2)
        self.assertEqual(self.now, 3)
        self.assertEqual(self.t.compute.list_instances.call_count, 3)
        self.assertEqual([t for _, label, t in self.trace if label == p.EXTRA.name], [3])
        self.assertEqual([t for _, label, t in self.trace if label == p.PLAN[0].name], [3])

    def test_stale_trial_read_after_slow_primary_is_discarded(self):
        # The journal write can outlive both snapshots, even with no reports.
        save = self.d.control_receipts.save.side_effect
        def slow(*args, **kw):
            self.advance(6)
            return save(*args, **kw)
        self.d.control_receipts.save.side_effect = slow
        self.t.readers["extra"].volumes.list_volumes.side_effect = [page(), page(N(lifecycle_state="AVAILABLE"))]
        with self.assertRaisesRegex(p.Guard, "Extra block storage"):
            self.batch()
        self.assertEqual(self.t.compute.list_instances.call_count, 2)
        self.t.compute.launch_instance.assert_not_called()

    def test_no_resubmission_across_restart_with_all_four_accepted_and_stale_lists(self):
        def accepted(req, **kw):
            return N(data=N(id="private-" + req.display_name), headers={"opc-work-request-id":"work-" + req.display_name})
        for plan in (self.d, self.t):
            plan.compute.launch_instance.side_effect = accepted
        self.assertFalse(self.batch())
        self.d.controls = None
        self.assertFalse(self.batch(2))
        calls = self.d.compute.launch_instance.call_args_list + self.t.compute.launch_instance.call_args_list
        order = [s.name for s in (*p.PLAN,p.EXTRA)]
        calls.sort(key=lambda c: order.index(c.args[0].display_name))
        self.assertEqual([c.args[0].display_name for c in calls], order)
        self.assertEqual(len({c.kwargs["opc_retry_token"] for c in calls}), 4)
        self.assertEqual([c.args[0].source_details.boot_volume_size_in_gbs for c in calls], [100,50,50,50])
        self.assertEqual([c.args[0].source_details.boot_volume_vpus_per_gb for c in calls], [10]*4)
        self.assertEqual(boot.TARGET,120)
        self.assertEqual([(c.args[0].shape_config.ocpus, c.args[0].shape_config.memory_in_gbs)
                          for c in calls if c.args[0].shape == p.ARM], [(4,24),(2,12)])
        self.assertNotIn("private-", str(self.history))

    def test_weighted_direct_calls_preserve_placements(self):
        from collections import Counter
        from attempts import PLACEMENTS
        self.history.update({"attempt/v2/1", "attempt/v2/1/7_3_0_35"})
        self.assertFalse(self.batch(100))
        attempts = self.t.compute.launch_instance.call_args_list
        domains = [c.args[0].fault_domain for c in attempts]
        self.assertEqual(Counter(domains), Counter(dict(zip(PLACEMENTS, (60,20,10,10)))))
        self.assertEqual(len({c.kwargs['opc_retry_token'] for c in attempts}), 100)
        self.assertFalse(self.d.stats.disabled)
        rows = [v for (label, _), v in self.d.stats.groups.items() if label == "A1 2/12"]
        self.assertEqual([sum(getattr(r,k) for r in rows) for k in
                          ("calls","shortage","limited","accepted","ready")], [100,100,0,0,0])
        self.assertEqual(self.output.getvalue().count("直接提交"),400)
        self.t.compute.create_compute_capacity_report.assert_not_called()
        self.d.compute.create_compute_capacity_report.assert_not_called()
        self.assertNotIn("private", self.output.getvalue())

    def test_direct_round_accepted_then_stale_inventory_blocks_repeat(self):
        def accept_second(req, **kwargs):
            if self.t.round_number == 1:
                return self.reject(req, **kwargs)
            return N(data=N(id="private-vm"), headers={"opc-work-request-id":"private-work"})
        self.t.compute.launch_instance.side_effect = accept_second
        self.t.work.list_work_requests.return_value = page()
        self.batch(8)
        self.assertEqual(self.t.compute.launch_instance.call_count, 2)
        self.t.compute.create_compute_capacity_report.assert_not_called()
        self.assertEqual(self.d.stats.groups["A1 2/12","FAULT-DOMAIN-1"].accepted, 1)
        self.d.controls = None
        self.batch(8)
        self.assertEqual(self.t.compute.launch_instance.call_count, 2)
        self.assertEqual(self.d.stats.groups["A1 2/12","FAULT-DOMAIN-1"].inherited, 1)
        self.assertNotIn("private", self.output.getvalue())

    def test_direct_trial_request_throttled_pins_original_payload(self):
        def second(req, **kwargs):
            if self.t.round_number == 2:
                raise throttled(360)
            self.reject(req, **kwargs)
        self.t.compute.launch_instance.side_effect = second
        with patch.object(p, "POLL_SECONDS", (5, 5)):
            self.batch(6)
        self.assertEqual(self.d.controls.level, 1)
        self.assertEqual(self.t.compute.launch_instance.call_count, 2)
        self.assertEqual(self.d.compute.launch_instance.call_count, 6)
        self.assertEqual(self.d.controls.until, 10365)
        self.now = 364
        self.d.controls = None
        self.batch()
        self.assertEqual(self.t.compute.launch_instance.call_count, 2)
        self.assertEqual(self.d.compute.launch_instance.call_count, 6)
        self.now = 365
        self.batch()
        calls = self.t.compute.launch_instance.call_args_list
        self.assertEqual(calls[1], calls[2])
        self.assertEqual(self.d.stats.groups["A1 2/12","FAULT-DOMAIN-1"].replay, 1)

    def test_direct_round_still_checks_expiry_and_network(self):
        self.t.stop_at = 10003.5  # Exactly when the second round would launch.
        self.batch(4)
        self.assertEqual(self.d.guard_net.get_subnet.call_count, 4)
        self.assertEqual(self.t.compute.launch_instance.call_count, 1)
        self.assertEqual(self.d.compute.launch_instance.call_count, 12)

    def test_transient_preflight_failure_skips_exactly_one_round_for_every_slot(self):
        self.d.guard_net.get_subnet.side_effect = [DEFAULT]*5 + [TimeoutError(), TimeoutError(), DEFAULT, DEFAULT]
        self.batch(8)
        for spec in (*p.PLAN, p.EXTRA):
            self.assertEqual([n for n, label, _ in self.trace if label == spec.name], [1,2,3,4,5,7,8])

    def test_primary_only_network_overlaps_inventory_and_waits_for_all_nine(self):
        self.history.add(self.t.done_key)
        d = self.d
        barrier = threading.Barrier(9, timeout=5)
        methods = [d.guard_net.get_subnet, d.guard_rules.get_security_list, d.iam.list_compartments]
        for reader in d.readers.values():
            methods += [reader.compute.list_instances, reader.boot.list_boot_volumes,
                        reader.volumes.list_volumes]
        def overlap(*a, **kw):
            barrier.wait()
            d.compute.launch_instance.assert_not_called()
            return DEFAULT
        for method in methods:
            method.side_effect = overlap
        self.batch()
        for method in methods:
            method.assert_called_once()
        self.assertCountEqual([name for _, name, _ in self.trace], [s.name for s in p.PLAN])
        self.t.compute.list_instances.assert_not_called()

    def test_primary_only_concurrent_throttle_preserves_longest_wait(self):
        self.history.add(self.t.done_key)
        self.d.guard_net.get_subnet.side_effect = throttled(440)
        self.d.guard_rules.get_security_list.side_effect = TimeoutError()
        self.d.compute.list_instances.side_effect = throttled(630)
        self.batch(3)
        self.assertEqual(self.d.controls.until, 10630)
        self.d.compute.list_instances.assert_called_once()
        self.assertFalse(self.trace)
