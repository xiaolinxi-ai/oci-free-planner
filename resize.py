"""Dedicated, serialized, one-way A1 resize. No instance creation or termination."""
from functools import partial
import ipaddress
import math
import os
import re
import secrets
import sys
import time

import oci
from oci._vendor.requests.exceptions import RequestException

from controls import retry_after
from notify import Mailer, Receipts
from provision import ARM, REGION, SECOND, LaunchLedger, key, parallel_reads, require, rows, secret
from recovery import Watch, digest, work_items
from workflow_switch import WorkflowSwitch

INTERVAL = 2
GOAL_CONFIRM_SECONDS = 10
SOURCE = (2, 12)
GOAL = (4, 24)
NAMESPACE = "SGPlan"
TAG = "ResizeTarget"
BATCH_SECONDS = 30 * 60
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELED", "CANCELLED"}


def binding(dest, history):
    launched = LaunchLedger(dest, None, (SECOND,)).markers[SECOND]
    marker = launched.split("/")[-1]
    watch = Watch(launched, history)
    prefix = f"boot/v1/{marker}/"
    pairs = [k[len(prefix):] for k in history if k.startswith(prefix)]
    require("completed/" + marker in history and watch.ready and watch.pending
            and len(pairs) == 1 and re.fullmatch(r"[a-f0-9]{32}/[a-f0-9]{32}", pairs[0]),
            "Original immutable binding unavailable")
    vm, disk = pairs[0].split("/")
    require(vm == watch.pending.instance, "Completion receipt mismatch")
    return vm, disk


class Gate:
    """A batch that vanishes during a possible PUT leaves all successors read-only.

    Only a definite synchronous rejection unlocks another attempt. An accepted or
    ambiguous request stays locked across restarts, even if the old size is visible.
    """
    def __init__(self, store, token, history):
        self.store = store
        self.prefix = "resize/v1/" + token + "/"
        self.work_id = None
        self.done = self.prefix + "verified" in history
        self.opened = self.locked = False
        self.last_request = 0
        self.until = self.level = 0
        starts, ends = set(), {}
        for record in history:
            if not record.startswith(self.prefix):
                continue
            tail = record[len(self.prefix):]
            if tail == "verified":
                continue
            if tail.startswith("ack/"):
                require(self.work_id is None and re.fullmatch("ack/[a-f0-9]{32}", tail),
                        "Conflicting resize acceptances")
                self.work_id = tail[4:]
                continue
            match = re.fullmatch(r"([1-9][0-9]{0,8})(?:/([0-9]{1,12})/([0-5]))?", tail)
            require(match, "Invalid resize receipt")
            seq = int(match[1])
            if match[2] is None:
                starts.add(seq)
            else:
                require(seq not in ends, "Conflicting resize receipts")
                ends[seq] = int(match[2]), int(match[3])
        self.seq = len(starts) + 1
        require(starts == set(range(1, self.seq)) and set(ends) <= starts,
                "Incomplete resize history")
        self.locked = starts != set(ends) or bool(self.work_id)
        if ends:
            self.until, self.level = ends[max(ends)]

    def open(self):
        require(not self.locked and not self.done, "A resize may already be in progress")
        if not self.opened:
            self.store.save(self.prefix + str(self.seq), "success")
            self.opened = True

    def close(self):
        if self.opened and not self.locked:
            self.store.save(f"{self.prefix}{self.seq}/{max(self.until, self.last_request)}/{self.level}", "success")

    def accepted(self, work_id):
        if work_id:
            self.work_id = digest(work_id)
            self.store.save(self.prefix + "ack/" + self.work_id, "success")

    def verify(self):
        if not self.done:
            self.store.save(self.prefix + "verified", "success")
            self.done = True

    def throttle(self, headers):
        self.level = min(5, self.level + 1)
        now = time.time()
        self.until = math.ceil(now) + max(60 * 2 ** (self.level - 1), retry_after(headers, now))
        print("Resize HTTP 429. Backing off independently.", flush=True)


class Resize:
    def __init__(self):
        self.dest, self.ad = secret("OCI_TRIAL_COMPARTMENT"), secret("OCI_AD")
        self.subnet = secret("OCI_SUBNET")
        self.until = int(secret("OCI_TRIAL_UNTIL"))
        auth = dict(tenancy=secret("OCI_TENANCY"), user=secret("OCI_USER"), region=REGION,
                    fingerprint=secret("OCI_FINGERPRINT"), key_content=secret("OCI_SIGNING_KEY"))
        require(self.ad.endswith(":AP-SINGAPORE-2-AD-1") and
                self.dest not in (auth["tenancy"], secret("OCI_COMPARTMENT")), "Wrong location")
        opts = dict(retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(6, 22))
        self.co = oci.core.ComputeClient(auth, **opts)
        self.attachments = oci.core.ComputeClient(auth, **opts)
        self.net = oci.core.VirtualNetworkClient(auth, **opts)
        self.bs = oci.core.BlockstorageClient(auth, **opts)
        self.wr = oci.work_requests.WorkRequestClient(auth, **opts)
        self.mailer = Mailer(auth, **opts)
        self.switch = WorkflowSwitch(secret("GITHUB_REPOSITORY"), secret("GH_TOKEN"), "resize.yml")
        self.vm, self.disk = binding(self.dest, self.mailer.receipts.delivered())
        store = Receipts()
        revision = secret("RESIZE_REVISION")
        require(re.fullmatch("[a-f0-9]{40}", revision) and revision != store.rev,
                "Missing resize journal")
        store.rev = revision
        self.gate = Gate(store, self.vm, store.delivered())
        self.target = self.original_disk = None
        self.not_before = 0.0
        self.rejected = None
        self.failures = 0
        self.first_goal = None

    def inspect(self):
        # Consume this proof exactly once. A read error or transition invalidates it.
        previous, self.rejected = self.rejected, None
        if not self.target:
            matches = [v.id for v in rows(self.co.list_instances, compartment_id=self.dest)
                       if v.display_name == SECOND.name]
            require(len(matches) == 1 and digest(matches[0]) == self.vm, "Unrecognized target")
            self.target = matches[0]
        # Parallelize only reads. Each worker uses its own SDK session. Pin just the
        # original disk ID; re-read the live attachment and disk on every attempt.
        read_vm = partial(self.co.get_instance, self.target)
        read_links = partial(rows, self.attachments.list_boot_volume_attachments,
                             compartment_id=self.dest, availability_domain=self.ad,
                             instance_id=self.target)
        if previous and self.original_disk:
            read, links, boot = parallel_reads(
                read_vm, read_links, partial(self.bs.get_boot_volume, self.original_disk))
        else:
            read, links, boot = read_vm(), None, None
        vm = read.data
        require(digest(vm.id) == self.vm and vm.display_name == SECOND.name
                and vm.compartment_id == self.dest and vm.availability_domain == self.ad
                and vm.shape == ARM and read.headers.get("etag")
                and (vm.defined_tags or {}).get(NAMESPACE, {}).get(TAG) == self.vm
                and (vm.metadata or {}).get("ssh_authorized_keys", "").split()[:2] ==
                key(SECOND).split()[:2], "Instance identity or authorization changed")
        if vm.lifecycle_state != "RUNNING":
            return None
        size = vm.shape_config.ocpus, vm.shape_config.memory_in_gbs
        require(size in (SOURCE, GOAL), "Unexpected shape configuration")
        if links is None:
            links = read_links()
        attached = [b for b in links if b.lifecycle_state == "ATTACHED"]
        require(len(attached) == 1 and attached[0].instance_id == vm.id and
                digest(attached[0].boot_volume_id) == self.disk, "Original boot disk not attached")
        if boot is None:
            boot = self.bs.get_boot_volume(attached[0].boot_volume_id)
        disk = boot.data
        require(disk.id == attached[0].boot_volume_id and digest(disk.id) == self.disk
                and disk.compartment_id == self.dest
                and disk.availability_domain == self.ad and disk.size_in_gbs == SECOND.gb
                and disk.vpus_per_gb == 120 and disk.lifecycle_state == "AVAILABLE",
                "Unexpected boot disk configuration")
        self.original_disk = disk.id
        # A synchronous capacity denial didn't start a work request. The same
        # original RUNNING resource must still have the same ETag. Use If-Match
        # at the write boundary. Always reconcile jobs after an uncertain result,
        # version change, cooldown, runner restart, or observing the goal.
        if (previous and previous[0] == read.headers["etag"] and size == SOURCE
                and not self.gate.locked and not self.gate.done and not self.gate.work_id
                and 0 <= time.monotonic() - previous[1] < 2 * INTERVAL):
            return size, read.headers["etag"]
        confirmed = self.gate.work_id is None or self.gate.done
        for job in work_items(self.wr.list_work_requests, compartment_id=self.dest, resource_id=vm.id):
            if job.status not in TERMINAL:
                return None
            if self.gate.work_id and digest(job.id) == self.gate.work_id:
                confirmed = job.status == "SUCCEEDED" and job.compartment_id == self.dest
        if not confirmed:
            return None
        return size, read.headers["etag"]

    def ip(self):
        links = [v for v in rows(self.co.list_vnic_attachments, compartment_id=self.dest,
                 instance_id=self.target) if v.lifecycle_state == "ATTACHED"]
        require(len(links) == 1 and links[0].instance_id == self.target, "Unexpected NIC")
        nic = self.net.get_vnic(links[0].vnic_id).data
        require(nic.is_primary and nic.subnet_id == self.subnet
                and ipaddress.IPv4Address(nic.public_ip).is_global, "Unexpected network")
        return nic.public_ip

    def submit(self, etag):
        self.gate.open()
        details = oci.core.models.UpdateInstanceDetails(
            shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(ocpus=4, memory_in_gbs=24))
        if self.not_before > time.monotonic():
            time.sleep(max(0, self.not_before - time.monotonic()))
        if not self.switch.active() or time.time() >= self.until:
            return
        self.gate.locked = True
        start = time.monotonic()
        if self.not_before:
            print(f"Resize request interval {start - self.not_before + INTERVAL:.2f}s.", flush=True)
        self.not_before = start + INTERVAL
        self.gate.last_request = math.ceil(time.time() + INTERVAL)
        try:
            reply = self.co.update_instance(self.target, details, if_match=etag,
                opc_retry_token=secrets.token_hex(24), retry_strategy=oci.retry.NoneRetryStrategy())
        except oci.exceptions.ServiceError as exc:
            if exc.status == 429:
                self.gate.locked = False
                raise
            if (exc.code in ("OutOfHostCapacity", "OutOfCapacity") or
                    (exc.status == 500 and str(exc.message).strip().lower().rstrip(".")
                     == "out of host capacity")):
                self.gate.locked = False
                self.gate.level = 0
                self.rejected = (etag, time.monotonic())
                print(f"Resize OUT_OF_HOST_CAPACITY after {time.monotonic()-start:.2f}s.",
                      flush=True)
                return
            if exc.status in (400, 401, 403, 404, 412):
                self.gate.locked = False
            raise
        self.gate.accepted(reply.headers.get("opc-work-request-id"))
        print("Resize accepted. Only checking state from now on.", flush=True)

    def step(self, live):
        state = self.inspect()
        if state is None:
            self.first_goal = None
            require(live, "Not ready")
            print("Waiting for an operation or instance transition.", flush=True)
            return False
        size, etag = state
        if not live:
            self.ip()
            require(self.mailer.active(), "Email subscription inactive")
            print(f"Read-only OK. Current {size[0]:g}/{size[1]:g}, original boot disk, "
                  f"tag and active subscription checked. Write lock: {self.gate.locked}.")
            return False
        if size == GOAL:
            if not self.gate.done:
                if self.first_goal is None:
                    self.first_goal = time.monotonic()
                    print("4/24 detected. Waiting for stable RUNNING confirmation.", flush=True)
                    return False
                if time.monotonic() - self.first_goal < GOAL_CONFIRM_SECONDS:
                    return False
                self.gate.verify()
            return self.mailer.send({self.target: (SECOND.name, self.ip())}, resized=True)
        if self.gate.done or self.gate.locked or self.first_goal is not None:
            print("::warning::Resize receipt unsettled or instance changed. Monitoring only.",
                  flush=True)
            return False
        if time.time() >= self.until:
            print("Resize window has ended.")
            return True
        self.submit(etag)
        return False

    def run(self, live):
        if not live:
            return self.step(False)
        deadline = time.monotonic() + BATCH_SECONDS
        try:
            require(self.mailer.active(), "Email subscription inactive")
            while time.monotonic() < deadline:
                wait = self.gate.until - time.time()
                if wait > 0:
                    time.sleep(min(wait, 30, max(0, deadline - time.monotonic())))
                    continue
                start = time.monotonic()
                try:
                    if not self.switch.active():
                        return False
                    if self.step(True):
                        return True
                    self.failures = 0
                except oci.exceptions.ServiceError as exc:
                    print(f"OCI HTTP {exc.status} during resize check.", flush=True)
                    if exc.status == 429:
                        if not self.gate.locked and not self.gate.done:
                            self.gate.open()
                        self.gate.throttle(exc.headers)
                    elif exc.status in (400, 401, 403, 404):
                        raise
                    else:
                        self.failures += 1
                except (RequestException, oci.exceptions.RequestException, TimeoutError, ConnectionError):
                    self.failures += 1
                    print("::warning::Transport uncertainty. Rechecking before any writes.")
                if self.failures:
                    self.gate.until = max(self.gate.until, math.ceil(time.time() +
                                          min(300, 15 * 2**min(self.failures, 4))))
                pause = max(30 if self.gate.locked else INTERVAL,
                            self.switch.floor)
                time.sleep(min(max(0, start + pause - time.monotonic()),
                               max(0, deadline - time.monotonic())))
            return False
        finally:
            self.gate.close()


def main():
    mode = secret("RESIZE_MODE")
    require(mode in ("check", "apply"), "Unknown mode")
    print(f"Independent A1 resize to 4/24. Minimum interval {INTERVAL}s.", flush=True)
    done = Resize().run(mode == "apply")
    with open(secret("GITHUB_OUTPUT"), "a") as f:
        print("complete=" + str(done).lower(), file=f)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"::error::Resize stopped safely ({type(exc).__name__}, HTTP "
              f"{getattr(exc, 'status', None)}). Check access, binding and receipts.")
        sys.exit(1)
