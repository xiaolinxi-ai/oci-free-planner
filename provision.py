"""Bounded retries for a fixed OCI deployment. No local state or SSH client required."""
import os
import random
import sys
import hashlib
import ipaddress
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from dataclasses import dataclass
from threading import Barrier
from datetime import datetime, timedelta, timezone
from pathlib import Path

import oci
from oci._vendor.requests import exceptions as http_errors
from oci.core import models as m
from notify import Receipts
import boot
import recovery
from controls import Controls, retry_after
from attempts import Journal, Slot, UncertainLaunch, fingerprint, PLACEMENTS
from metrics import BatchStats
from workflow_switch import SwitchAccessError, SwitchReadError, WorkflowSwitch

REGION = "ap-singapore-2"
LOCAL_TIME = timezone(timedelta(hours=8))
ARM = "VM.Standard.A1.Flex"
MICRO = "VM.Standard.E2.1.Micro"
LABEL = {ARM: f"ARM ({ARM})", MICRO: f"AMD ({MICRO})"}
POLL_SECONDS = (5, 6)
RECOVERY_SECONDS = (16, 20)
REPORT_EVERY = 5
OBSERVE_EVERY = 10
BATCH_SIZE = 360
RETRY_DELAYS = (2, 5)
READ_STAGES = {"网络校验", "实例和磁盘清单", "镜像查询", "库存查询", "订阅查询"}
BATCH_SECONDS = 61 * 60  # Leave time to finish the last pass before the 65-minute job limit.
ARM_OCPUS = 4
ARM_MEMORY_GB = 24
OBSERVE_ONLY = ((1, 6), (2, 12), (3, 18))
NO_HOST = "OUT_OF_HOST_CAPACITY"
CAPACITY_STATES = ("AVAILABLE", NO_HOST, "HARDWARE_NOT_SUPPORTED")


class RunLog:
    """Only publish allowlisted labels, typed counts, timings and fixed status text."""
    def __init__(self):
        self.lines = []

    def add(self, line):
        self.lines.append(line)

    def flush(self, summary_enabled=True):
        # Defer all log I/O until launches are submitted, including on exceptions.
        for line in self.lines:
            print(line, flush=True)
        summary = os.getenv("GITHUB_STEP_SUMMARY")
        if summary_enabled and summary and self.lines:
            try:
                with Path(summary).open("a", encoding="utf-8") as out:
                    out.write("### 新加坡西区库存与创建结果\n\n")
                    out.writelines(f"- {line}\n" for line in self.lines)
            except OSError:
                print("Step summary unavailable. See the job log.")


@dataclass(frozen=True)
class Spec:
    name: str
    shape: str
    gb: int
    key_env: str

PLAN = (Spec("sg-arm-01", ARM, 100, "SSH_ARM"),
        Spec("sg-amd-01", MICRO, 50, "SSH_AMD1"),
        Spec("sg-amd-02", MICRO, 50, "SSH_AMD2"))
BY_NAME = {s.name: s for s in PLAN}
EXTRA = Spec("sg-arm-trial-01", ARM, 50, "SSH_TRIAL")
SECOND = Spec("sg-arm-trial-02", ARM, 50, "SSH_TRIAL_2")

class Guard(Exception):
    """Non-sensitive description only."""

def require(ok, why):
    if not ok:
        raise Guard(why)


def no_host(exc):
    # Only treat a definite capacity rejection as safe to continue on another shape.
    return (exc.status in (400, 409, 500) and
            exc.code not in ("LimitExceeded", "QuotaExceeded", "TooManyRequests") and
            re.search(r"\bout of (?:host capacity|capacity for shape)\b",
                      exc.message or "", re.IGNORECASE) is not None)


def transient_reason(exc):
    """Return only fixed labels. OCI exception strings can contain signed request URLs."""
    if isinstance(exc, oci.exceptions.ServiceError):
        if exc.status in (408, 500, 502, 503, 504):
            return f"HTTP {exc.status}"
        return None
    wrapped = isinstance(exc, oci.exceptions.RequestException)
    if wrapped and exc.args:
        # OCI 2.195.1 passes the underlying requests exception as its first argument.
        if isinstance(exc.args[0], BaseException):
            exc = exc.args[0]
    if isinstance(exc, (http_errors.SSLError, http_errors.InvalidURL, http_errors.InvalidHeader,
                        http_errors.InvalidSchema, http_errors.MissingSchema, http_errors.TooManyRedirects)):
        return None
    if isinstance(exc, http_errors.ConnectTimeout):
        return "ConnectTimeout"
    if isinstance(exc, http_errors.ReadTimeout):
        return "ReadTimeout"
    if isinstance(exc, (http_errors.Timeout, TimeoutError)):
        return "Timeout"
    if isinstance(exc, (http_errors.ConnectionError, ConnectionError)):
        return "ConnectionError"
    if isinstance(exc, http_errors.ChunkedEncodingError):
        return "ChunkedEncodingError"
    if wrapped or isinstance(exc, http_errors.RequestException):
        return "RequestException"
    return None


def rows(method, *, keep_terminal=False, **args):
    """Read every page or raise. Never interpret an API exception as an empty account."""
    data = []
    while True:
        page = method(**args)
        data.extend(page.data)
        if not page.next_page:
            return data if keep_terminal else [x for x in data if x.lifecycle_state not in ("TERMINATED", "DELETED")]
        args["page"] = page.next_page


def inventory_group(*queries):
    """Overlap independent reads only. Never share an SDK client between workers."""
    return parallel_reads(*(partial(rows, method, **args) for method, args in queries))


def parallel_reads(*reads):
    # All futures finish before the caller can touch any launch or receipt state.
    with ThreadPoolExecutor(max_workers=min(7, len(reads))) as pool:
        pending = [pool.submit(read) for read in reads]
    # All reads have settled. A concurrent failure must not hide a 429.
    limited = [err for task in pending if isinstance(err := task.exception(), oci.exceptions.ServiceError)
               and err.status == 429]
    if limited:
        now = time.time()
        raise max(limited, key=lambda err: retry_after(err.headers, now))
    return [task.result() for task in pending]


def secret(k):
    v = os.environ.get(k, "").strip()
    require(v, "Missing Actions secret: " + k)
    return v

def key(spec):
    parts = secret(spec.key_env).split()
    require(len(parts) == 2 and parts[0] == "ssh-ed25519" and len(parts[1]) == 68,
            "Invalid SSH public key")
    return " ".join(parts) + " " + spec.name


class LaunchLedger:
    """Keep each slot locked from acceptance until verified asynchronous failure."""
    def __init__(self, dest, receipts, plan=PLAN):
        self.receipts = receipts
        self.markers = {
            s: "launched/" + hashlib.sha256(f"{dest}/{s.name}".encode()).hexdigest()[:32]
            for s in plan
        }
        self.known = None

    def restore(self, history):
        self.watches = {s: recovery.Watch(marker, history) for s, marker in self.markers.items()}
        self.known = {s for s, watch in self.watches.items() if watch.locked}

    def eligible(self, deployment, missing):
        if self.known is None:
            self.restore(self.receipts.delivered())
        for spec, watch in self.watches.items():
            if spec not in missing:
                if watch.pending:
                    watch.running(self.receipts)
                else:
                    self.accept(spec)
                watch.clean_at = None
        eligible = []
        for spec in missing:
            watch = self.watches[spec]
            if deployment.journal:
                slot = deployment.slot(spec)
                if watch.legacy:
                    watch.bind_legacy(deployment, spec, slot, self.markers[spec])
                if watch.advance(deployment, spec, slot, deployment.tombstones):
                    self.known.discard(spec)
                    continue
            if watch.locked:
                print(f"{spec.name} · 已受理或已启动，缺少失败证明，禁止重复创建。")
            else:
                eligible.append(spec)
        # A missing AMD receipt still consumes a possible AMD slot. Don't use
        # its sibling to bypass a stale inventory; ARM remains independent.
        blocked = {spec.shape for spec in missing if spec not in eligible}
        return [spec for spec in eligible if spec.shape not in blocked]

    def accept(self, spec, response=None, generation=0, placement=None):
        if spec not in self.known:
            watch = self.watches[spec]
            pending = recovery.from_response(generation, response, placement)
            if pending:
                watch.start(self.receipts, pending)
            elif watch.failed:
                watch.running(self.receipts)
            else:
                self.receipts.save(self.markers[spec], "success")
                watch.locked = True
            self.known.add(spec)


@dataclass(frozen=True)
class Snapshot:
    compartment: str
    checked_at: float
    remaining: list | None


def snapshot(plan, *, layout=True):
    remaining = plan.inventory() if layout else plan.inventory(layout=False)
    return Snapshot(plan.dest, time.monotonic(), remaining)


def paired_preflight(owner, trial):
    # The network and compartment hierarchy are common to the two plans.
    # All other inventory is local to one reader and is never cached across passes.
    owner.stage = "实例和磁盘清单"
    require((owner.root, owner.ad, owner.subnet, owner.sl, owner.children) ==
            (trial.root, trial.ad, trial.subnet, trial.sl, trial.children)
            and trial.scopes == {trial.dest} and trial.dest not in owner.scopes,
            "Plan isolation or network drift")
    _, primary, extra = parallel_reads(owner.validate_network,
                                       partial(snapshot, owner),
                                       partial(snapshot, trial, layout=False))
    return primary, extra


@dataclass(frozen=True)
class InventoryReaders:
    # The three independent lists can paginate concurrently. No two workers
    # use the same client, including when the root and destination differ.
    compute: oci.core.ComputeClient
    boot: oci.core.BlockstorageClient
    volumes: oci.core.BlockstorageClient

    def queries(self, compartment, ad):
        return [(self.compute.list_instances, dict(compartment_id=compartment, keep_terminal=True)),
                (self.volumes.list_volumes, dict(compartment_id=compartment)),
                (self.boot.list_boot_volumes, dict(compartment_id=compartment, availability_domain=ad))]


class Deployment:
    # Only a prior verified trial can be excluded from the new slot's 50 GB budget.
    protected = None
    plan = PLAN
    by_name = BY_NAME
    cpu, ram, disk_limit = ARM_OCPUS, ARM_MEMORY_GB, 200
    trial = None
    stop_at = None
    controls = None
    journal = None
    interval = POLL_SECONDS[0]
    tombstones = None
    monitor_sizes = False
    round_number = 0
    single_size_index = None
    direct_shapes = None
    stats = None

    def group(self, shape):
        return f"A1 {self.cpu}/{self.ram}" if shape == ARM else "AMD Micro"

    def __init__(self):
        self.root = secret("OCI_TENANCY")
        self.dest = secret("OCI_COMPARTMENT")
        self.ad = secret("OCI_AD")
        self.subnet = secret("OCI_SUBNET")
        self.sl = secret("OCI_SECURITY_LIST")
        require(self.ad.endswith(":AP-SINGAPORE-2-AD-1"), "Unexpected availability domain")
        require(len({key(spec).split()[1] for spec in PLAN}) == 3, "Repeated public keys")
        auth = dict(tenancy=self.root, user=secret("OCI_USER"), region=REGION,
                    fingerprint=secret("OCI_FINGERPRINT"), key_content=secret("OCI_SIGNING_KEY"))
        kw = dict(retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(6, 22))
        self.mail_options = auth, kw
        self.ready = {}
        self.images = {}
        self.report_not_before = 0.0
        self.ledger = LaunchLedger(self.dest, Receipts())
        self.control_receipts = self.ledger.receipts
        self.monitor_sizes = True
        self.scopes = {self.root, self.dest}
        self.init_readers(auth, kw)
        self.guard_net = oci.core.VirtualNetworkClient(auth, **kw)
        self.guard_rules = oci.core.VirtualNetworkClient(auth, **kw)
        self.work = oci.work_requests.WorkRequestClient(auth, **kw)
        self.limits = oci.limits.LimitsClient(auth, **kw)
        self.children = {self.dest} - {self.root}
        self.trial = TrialDeployment(self)
        self.children.add(self.trial.dest)

    def init_readers(self, auth, kw):
        # Each compartment has dedicated SDK sessions for its concurrent reads.
        self.compute = oci.core.ComputeClient(auth, **kw)
        # Capacity and inventory have finished before any call to launch_instance.
        # One reusable SDK session per slot, including both Micro requests.
        self.launch_clients = {spec: (self.compute if i == 0 else oci.core.ComputeClient(auth, **kw))
                               for i, spec in enumerate(self.plan)}
        self.block = oci.core.BlockstorageClient(auth, **kw)
        self.net = oci.core.VirtualNetworkClient(auth, **kw)
        self.iam = oci.identity.IdentityClient(auth, **kw)
        self.readers = {self.dest: InventoryReaders(
            self.compute, self.block, oci.core.BlockstorageClient(auth, **kw))}
        if self.root in self.scopes and self.root != self.dest:
            self.readers[self.root] = InventoryReaders(
                oci.core.ComputeClient(auth, **kw), oci.core.BlockstorageClient(auth, **kw),
                oci.core.BlockstorageClient(auth, **kw))

    def validate_network(self):
        subnet_result, rule_result = parallel_reads(
            partial(self.guard_net.get_subnet, self.subnet),
            partial(self.guard_rules.get_security_list, self.sl))
        subnet = subnet_result.data
        require(subnet.lifecycle_state == "AVAILABLE"
                and subnet.compartment_id == self.root and subnet.security_list_ids == [self.sl]
                and subnet.prohibit_public_ip_on_vnic is False, "Subnet drift")
        rules = rule_result.data.ingress_security_rules
        require(len(rules) == 1 and rules[0].protocol == "6"
                and ipaddress.IPv4Network(rules[0].source).prefixlen == 32, "SSH rule drift")
        ports = rules[0].tcp_options.destination_port_range
        require(ports.min == ports.max == 22, "Unexpected exposed ports")

    def inventory(self, *, layout=True):
        # No changes outside this deployment. Refuse to guess what else is consuming Free Tier.
        self.ready = {}
        self.boot_disks = {}
        vms, disks, volumes = {}, {}, {}
        self.tombstones = {}
        self.terminal_vms = []
        settling = False
        require(set(self.readers) == self.scopes, "Inventory scope mismatch")
        scopes = sorted(self.scopes)
        queries = [q for comp in scopes for q in self.readers[comp].queries(comp, self.ad)]
        if layout:
            queries.append((self.iam.list_compartments, dict(
                compartment_id=self.root, compartment_id_in_subtree=True, access_level="ANY")))
        results = inventory_group(*queries)
        if layout:
            require({c.id for c in results.pop()} == self.children, "Compartment layout changed")
        for index, comp in enumerate(scopes):
            instances, extra_volumes, boots = results[index*3:index*3+3]
            require(not extra_volumes, "Extra block storage")
            for vm in instances:
                if vm.lifecycle_state in ("TERMINATED", "DELETED"):
                    if comp == self.dest and vm.lifecycle_state == "TERMINATED":
                        self.tombstones[recovery.digest(vm.id)] = vm.id
                        self.terminal_vms.append(vm)
                    continue
                if vm.lifecycle_state == "TERMINATING" and comp == self.dest:
                    settling = True
                    continue
                n = vm.display_name
                if self.protected and recovery.digest(vm.id) == self.protected[0]:
                    require(n == EXTRA.name and comp == vm.compartment_id == self.dest
                            and vm.availability_domain == self.ad and vm.shape == ARM
                            and (vm.shape_config.ocpus, vm.shape_config.memory_in_gbs) == (2, 12),
                            "Completed trial identity drift")
                    continue
                require(n in self.by_name and n not in vms and comp == self.dest, "Unexpected compute usage")
                spec = self.by_name[n]
                if self.ledger.known is not None:
                    watch = self.ledger.watches[spec]
                    require(not watch.pending or watch.pending.instance == recovery.digest(vm.id),
                            "Instance identity changed")
                require(vm.compartment_id == self.dest and vm.shape == spec.shape
                        and vm.availability_domain == self.ad, "Shape or location drift")
                if spec.shape == ARM:
                    require(vm.shape_config.ocpus == self.cpu and vm.shape_config.memory_in_gbs == self.ram, "A1 size drift")
                require(vm.lifecycle_state in ("RUNNING", "PROVISIONING", "STARTING"), "Check stopped or failed instance")
                metadata = vm.metadata or {}
                if vm.lifecycle_state == "RUNNING" and not metadata.get("ssh_authorized_keys"):
                    metadata = self.compute.get_instance(vm.id).data.metadata or {}
                if vm.lifecycle_state == "RUNNING":
                    require(metadata.get("ssh_authorized_keys", "").split()[:2] == key(spec).split()[:2], "SSH key drift")
                vms[n] = vm
            for d in boots:
                if comp == self.dest and d.lifecycle_state == "TERMINATING":
                    settling = True
                    continue
                require(comp == self.dest and d.lifecycle_state in ("AVAILABLE", "PROVISIONING", "RESTORING"),
                        "Unrelated boot storage")
                if self.protected and recovery.digest(d.id) == self.protected[1]:
                    require(d.compartment_id == self.dest and d.availability_domain == self.ad
                            and d.size_in_gbs == EXTRA.gb, "Completed trial disk drift")
                    continue
                disks[d.id] = int(d.size_in_gbs)
                volumes[d.id] = d
        if settling:
            print("Waiting for OCI cleanup.")
            return None
        remaining = [s for s in self.plan if s.name not in vms]
        require(sum(disks.values()) + sum(s.gb for s in remaining) <= self.disk_limit, "Storage limit exceeded")
        require(len(disks) <= len(vms), "Orphaned boot volume")
        ready = {}
        if any(vm.lifecycle_state == "RUNNING" for vm in vms.values()):
            attached = rows(self.compute.list_boot_volume_attachments, compartment_id=self.dest, availability_domain=self.ad)
            nics = rows(self.compute.list_vnic_attachments, compartment_id=self.dest)
            addresses = set()
            for name, vm in vms.items():
                if vm.lifecycle_state != "RUNNING":
                    continue
                boots = [x.boot_volume_id for x in attached if x.instance_id == vm.id and x.lifecycle_state == "ATTACHED"]
                links = [x.vnic_id for x in nics if x.instance_id == vm.id and x.lifecycle_state == "ATTACHED"]
                if not boots or not links or boots[0] not in disks:
                    continue
                require(len(boots) == len(links) == 1 and disks.get(boots[0]) == self.by_name[name].gb, "Attachment or disk drift")
                require(boots[0] not in {d.id for d in self.boot_disks.values()}, "Shared boot disk")
                disk = volumes[boots[0]]
                require(disk.compartment_id == self.dest and disk.availability_domain == self.ad,
                        "Unexpected boot volume location")
                nic = self.net.get_vnic(links[0]).data
                require(nic.subnet_id == self.subnet and nic.is_primary, "Wrong network")
                if not nic.public_ip:
                    continue
                addresses.add(nic.public_ip)
                ready[vm.id] = (name, nic.public_ip)
                self.boot_disks[vm.id] = disk
                self.check_performance(name, disk)
            require(len(addresses) == len(ready), "Expected distinct public IPs")
        self.ready = ready
        if len(ready) < len(vms) or len(vms) != len(disks):
            print("Waiting for provisioning to settle.")
            return None
        print(f"Verified {len(vms)}/{len(self.plan)} running with expected disk and public IPv4.")
        return remaining

    def check_performance(self, name, disk):
        # Inventory is read only, including in check mode.
        if getattr(disk, "vpus_per_gb", None) is None and not hasattr(self, "upgrades"):
            # In apply mode Upgrades does the fallback GET with its own retry budget.
            disk = self.block.get_boot_volume(disk.id).data
        configured, effective = boot.performance(disk)
        def show(v):
            return str(v) if type(v) is int else "未提供"
        status = f"{name} · 启动盘 VPU/GB · 配置 {show(configured)} · 当前 {show(effective)}"
        if configured == boot.INITIAL:
            print(status + " · 等待原盘升档")
        elif (configured, effective) != (boot.TARGET, boot.TARGET):
            print(f"::warning::{status} · 原盘性能待核实。")
        else:
            print(status)

    def observe_sizes(self, log):
        # This read is deliberately separate and AFTER the live path. Its results
        # never enter the map of launchable slots, even if OCI reorders the rows.
        sizes = OBSERVE_ONLY
        if self.single_size_index is not None:
            sizes = (OBSERVE_ONLY[self.single_size_index],)
            self.single_size_index = (self.single_size_index + 1) % len(OBSERVE_ONLY)
        query = [m.CreateCapacityReportShapeAvailabilityDetails(
            instance_shape=ARM, instance_shape_config=m.CapacityReportInstanceShapeConfig(
                ocpus=cpu, memory_in_gbs=ram)) for cpu, ram in sizes]
        request = m.CreateComputeCapacityReportDetails(
            compartment_id=self.dest, availability_domain=self.ad, shape_availabilities=query)
        try:
            rows = self.compute.create_compute_capacity_report(request).data.shape_availabilities
            found = {}
            for row in rows or []:
                cfg = row.instance_shape_config
                size = (cfg.ocpus, cfg.memory_in_gbs) if cfg else (sizes[0] if len(sizes) == 1 else None)
                require(row.instance_shape == ARM and size in sizes and size not in found
                        and row.availability_status in CAPACITY_STATES, "Invalid observation")
                found[size] = row.availability_status
            require(set(found) == set(sizes), "Incomplete observation")
        except (oci.exceptions.ServiceError, http_errors.RequestException, Guard,
                TimeoutError, ConnectionError) as exc:
            if isinstance(exc, Guard) or getattr(exc, "status", None) == 400:
                if len(sizes) > 1:
                    self.single_size_index = 0
                    log.add("小规格只读报告无法区分，后续按轮次分别查询。")
                    return
            elif not transient_reason(exc):
                raise
            log.add("小规格只读查询本轮不可用，保留正式检查结果。")
            return
        log.add("仅监测 ARM · " + " · ".join(
            f"{cpu} 核 {ram} GB {found[cpu, ram]}" for cpu, ram in sizes))

    def capacity(self, remaining, log):
        # Never fall back to stale permissions after an incomplete/failed read.
        self.direct_shapes = None
        wanted = {s.shape for s in remaining}
        targets = {sh: self.slot(next(x for x in remaining if x.shape == sh)).domain for sh in wanted}
        query = [m.CreateCapacityReportShapeAvailabilityDetails(
            instance_shape=sh, fault_domain=targets[sh], instance_shape_config=(
                m.CapacityReportInstanceShapeConfig(ocpus=self.cpu, memory_in_gbs=self.ram) if sh == ARM else None))
            for sh in sorted(wanted)]
        request = m.CreateComputeCapacityReportDetails(
            compartment_id=self.dest, availability_domain=self.ad, shape_availabilities=query)
        # A warm pass can finish preflight sooner than the previous one. Never
        # squeeze two reports together to catch up after a slow response.
        wait_until(self.report_not_before)
        started = time.monotonic()
        data = self.compute.create_compute_capacity_report(request).data
        received_ns = time.monotonic_ns()
        # A failed read can be retried. Space successful polls from the latest attempt.
        self.report_not_before = started + self.interval
        stamp = datetime.now(LOCAL_TIME).isoformat(timespec="milliseconds")
        log.add(f"收到 OCI 库存报告 {stamp}")
        log.add(f"正式库存查询耗时 {(time.monotonic() - started) * 1000:.1f} ms")
        result = {}
        self.shortages = set()
        for row in data.shape_availabilities:
            shape, status, count = row.instance_shape, row.availability_status, row.available_count
            require(shape in wanted and shape not in result, "Unexpected capacity shape")
            require(status in CAPACITY_STATES, "Unsupported capacity response")
            if shape == ARM and row.instance_shape_config is not None:
                config = row.instance_shape_config
                require(config.ocpus in (None, self.cpu) and config.memory_in_gbs in (None, self.ram),
                        "Unexpected A1 report size")
            require(getattr(row, "fault_domain", None) in (None, targets[shape]), "Unexpected report placement")
            if status == NO_HOST:
                self.shortages.add(shape)
            require(count is None or (type(count) is int and count >= 0), "Invalid capacity count")
            # Count the sampled placement once when OCI omits the count.
            result[shape] = (1 if count is None else count) if status == "AVAILABLE" else 0
            availability = "有余量" if result[shape] else "不可用"
            reported = "未提供" if count is None else count
            size = f" · {self.cpu} 核 {self.ram} GB" if shape == ARM else ""
            log.add(f"{LABEL[shape]} · {availability} · {status} · OCI 报告数量 {reported}{size} · {targets[shape] or 'AUTO'}")
        require(set(result) == wanted, "Incomplete capacity report")
        self.direct_shapes = {sh: bool(count) or sh in self.shortages for sh, count in result.items()}
        if self.stats:
            for shape, count in result.items():
                self.stats.report(self.group(shape), targets[shape], count)
        return result, received_ns

    def image(self, spec):
        prefix = "Canonical-Ubuntu-24.04-Minimal-" + ("aarch64-" if spec.shape == ARM else "")
        # OCI-provided platform images have no owning compartment.
        images = rows(self.compute.list_images, compartment_id=self.dest,
                      operating_system="Canonical Ubuntu", shape=spec.shape)
        good = [i for i in images if i.lifecycle_state == "AVAILABLE" and i.compartment_id is None
                and i.display_name.startswith(prefix) and i.display_name[len(prefix):][:4].isdigit()
                and i.size_in_mbs and 0 < i.size_in_mbs <= 50 * 1024]
        require(good, "Official compatible Ubuntu Minimal image not found")
        return max(good, key=lambda i:i.time_created).id

    def slot(self, spec):
        if self.journal is not None:
            return self.journal.slots[spec.name]
        if not hasattr(self, "_slots"):
            self._slots = {}
        return self._slots.setdefault(spec.name, Slot())

    def prepare(self, spec, image):
        cfg = m.LaunchInstanceShapeConfigDetails(ocpus=self.cpu, memory_in_gbs=self.ram) if spec.shape == ARM else None
        details = m.LaunchInstanceDetails(
            availability_domain=self.ad, compartment_id=self.dest, display_name=spec.name,
            fault_domain=self.slot(spec).domain,
            shape=spec.shape, shape_config=cfg, metadata={"ssh_authorized_keys":key(spec)},
            source_details=m.InstanceSourceViaImageDetails(source_type="image", image_id=image,
                            boot_volume_size_in_gbs=spec.gb, boot_volume_vpus_per_gb=boot.INITIAL),
            create_vnic_details=m.CreateVnicDetails(subnet_id=self.subnet, assign_public_ip=True))
        # An image refresh must not give an ambiguous launch a second identity.
        size = f"{self.cpu}/{self.ram}" if cfg else "micro"
        retry = hashlib.sha256(f"{self.dest}/{spec.name}/{spec.shape}/{size}".encode()).hexdigest()
        return details, self.slot(spec).token(retry)

    @staticmethod
    def diagnostic(exc):
        # Never print user/API strings or raw response objects on the public runner.
        code = getattr(exc, "code", None)
        allowed = {"InternalError", "LimitExceeded", "QuotaExceeded", "TooManyRequests",
                   "NotAuthorizedOrNotFound", "NotAuthenticated", "InvalidParameter",
                   "InvalidRequest", "InvalidParameterValue", "IncorrectState", "Conflict",
                   "ServiceUnavailable", "OutOfHostCapacity", "NotAuthorized", "OutOfCapacity"}
        status = getattr(exc, "status", None)
        rid = next((str(v) for k,v in (getattr(exc, "headers", {}) or {}).items()
                    if str(k).lower() == "opc-request-id"), "")
        tag = hashlib.sha256(rid.encode()).hexdigest()[:12] if rid else "n/a"
        return (f"HTTP {status if type(status) is int else 'n/a'} · "
                f"{code if code in allowed else transient_reason(exc) or 'Other'} · 请求摘要 {tag}")

    def verify_quota(self, spec, log):
        """Compare the requested size with live AD limits and verified inventory."""
        if spec.shape == ARM:
            required = [("compute", "standard-a1-core-count", self.cpu),
                        ("compute", "standard-a1-memory-count", self.ram)]
        else:
            required = [("compute", "standard-e2-micro-core-count", 1)]
        required.append(("block-storage", "total-storage-gb", spec.gb))
        ok = True
        for service, name, need in required:
            try:
                info = self.limits.get_resource_availability(
                    service, name, self.dest, availability_domain=self.ad).data
            except oci.exceptions.ServiceError as exc:
                if exc.status == 429:
                    raise
                log.add(f"配额复核失败 · {name} · {self.diagnostic(exc)}")
                return False
            left = info.available
            if type(left) not in (int, float):
                return False
            log.add(f"配额复核 · {name} · 剩余 {left} · 需要 {need}")
            ok = ok and left >= need
        return ok

    def expired(self):
        return self.stop_at is not None and time.time() >= self.stop_at

    def run(self, create, checked=None, batch=None):
        if checked is None:
            self.stage = "网络校验"
            self.validate_network()
            self.stage = "实例和磁盘清单"
            checked = snapshot(self)
        else:
            require(checked.compartment == self.dest, "Wrong inventory compartment")
            if time.monotonic() - checked.checked_at >= self.interval:
                # A slow primary launch, receipt or email may outlive the trial read.
                self.stage = "实例和磁盘清单"
                checked = snapshot(self)
        complete = self.poll(create, checked, batch)
        if create:
            self.lock_ready()
        return complete

    def lock_ready(self):
        if self.ready:
            # This also covers partial inventory and the immediate post-launch read.
            # Lock all verified VMs before attempting any notification or disk update.
            self.stage = "启动确认"
            for instance_id, (name, _) in self.ready.items():
                spec = self.by_name[name]
                watch = self.ledger.watches[spec]
                require(not watch.pending or watch.pending.instance == recovery.digest(instance_id),
                        "Running instance mismatch")
                watch.running(self.ledger.receipts)
                self.ledger.known.add(spec)

    def poll(self, create, checked, batch):
        remaining = checked.remaining
        if remaining is None:
            if self.ledger.known is not None:
                for watch in self.ledger.watches.values():
                    watch.clean_at = None
            return False
        self.stage = "创建记录核对"
        if not create and getattr(self, "work", None) is not None:
            recovery.diagnose(self)
        if self.stop_at is not None and remaining and self.expired():
            print("临时机到期，已停止尝试。")
            return True
        if create:
            remaining = self.ledger.eligible(self, remaining)
        if not remaining:
            return not checked.remaining

        resolved = False
        prepared = {}
        self.stage = "镜像查询"
        for spec in remaining:
            if spec.shape not in self.images:
                self.images[spec.shape] = self.image(spec)
                resolved = True
                print(f"镜像已就绪 · {LABEL[spec.shape]} · Ubuntu 24.04 Minimal", flush=True)
            prepared[spec] = self.prepare(spec, self.images[spec.shape])

        self.stage = "实例和磁盘清单"
        if resolved:
            refreshed = snapshot(self)
            if refreshed.remaining != checked.remaining:
                print("Inventory changed during preparation. Deferring launches.")
                if batch is not None:
                    batch.changed = True
                return False
            checked = refreshed
        if batch is not None:
            batch.add(self, checked, prepared)
            return False

        # Standalone calls have no shared coordinator. Only consume positive
        # counts from a fresh report, without speculative submissions.
        require(not create or self.controls is None, "Missing live launch coordinator")
        log = RunLog()
        self.stage = "库存查询"
        launched = False
        try:
            available, received_ns = self.capacity(remaining, log)
            if not create:
                log.add("只读检查 · 未提交创建请求")
                if getattr(self, "limits", None) is not None:
                    self.stage = "配额复核"
                    for shape in sorted(available):
                        spec = next(s for s in remaining if s.shape == shape)
                        if not self.verify_quota(spec, log):
                            log.add("::warning::剩余配额不足或无法核实，请检查权限和已用资源。")
            else:
                self.stage = "实例创建"
                targets = {}
                for spec in remaining:
                    fd = self.slot(spec).domain
                    if targets.setdefault(spec.shape, fd) != fd or available[spec.shape] <= 0:
                        continue
                    attempt = Attempt(self, spec, prepared[spec], self.compute, received_ns)
                    if dispatch(self, [attempt], log):
                        launched = True
                        available[spec.shape] -= 1
                    else:
                        available[spec.shape] = 0
        finally:
            log.flush(summary_enabled=self.stats is None)
        if launched:
            self.stage = "启动后核验"
            time.sleep(10)
            return self.inventory() == []
        if self.monitor_sizes and ARM in available:
            self.sample_due = not create or (self.round_number > 0 and self.round_number % OBSERVE_EVERY == 0)
        return False


class TrialDeployment(Deployment):
    """Only the selected, unfinished trial slot is managed by this runner."""
    cpu, ram, disk_limit = 2, 12, 50

    def __init__(self, owner):
        self.root, self.ad, self.subnet, self.sl = owner.root, owner.ad, owner.subnet, owner.sl
        self.dest = secret("OCI_TRIAL_COMPARTMENT")
        require(self.dest not in owner.scopes, "Extra compartment must be separate")
        self.scopes = {self.dest}
        self.limits = getattr(owner, "limits", None)
        self.work = getattr(owner, "work", None)
        self.children = owner.children
        self.stop_at = int(secret("OCI_TRIAL_UNTIL"))
        require(self.stop_at > 0, "Invalid extra launch cutoff")
        selected = os.environ.get("OCI_TRIAL_TARGET", EXTRA.name)
        require(selected in (EXTRA.name, SECOND.name), "Unknown temporary target")
        self.target = SECOND if selected == SECOND.name else EXTRA
        self.plan = (self.target,)
        self.by_name = {self.target.name: self.target}
        specs = (*PLAN, EXTRA, SECOND) if self.target == SECOND else (*PLAN, EXTRA)
        require(len({key(s).split()[1] for s in specs}) == len(specs), "Repeated SSH key")
        self.init_readers(*owner.mail_options)
        self.guard_net = owner.guard_net
        self.guard_rules = owner.guard_rules
        self.ready = {}
        self.images = owner.images
        self.report_not_before = 0.0
        self.ledger = LaunchLedger(self.dest, owner.control_receipts, self.plan)
        self.done_key = "completed/" + self.ledger.markers[self.target].split("/")[-1]
        self.finished = False
        # The live runner supplies shared throttling and a separate placement cursor.
        self.controls = None
        self.monitor_sizes = False

    def protect_first(self, history):
        # Require the original success AND its unique boot binding. Never infer
        # ownership from a display name or rotate the completed slot's token.
        marker = LaunchLedger(self.dest, None, (EXTRA,)).markers[EXTRA]
        first = recovery.Watch(marker, history)
        tag = marker.split("/")[-1]
        require("completed/" + tag in history and first.ready and first.pending is not None,
                "First trial not verified")
        prefix = "boot/v1/" + tag + "/"
        records = [item[len(prefix):] for item in history if item.startswith(prefix)]
        require(len(records) == 1 and re.fullmatch(r"[0-9a-f]{32}/[0-9a-f]{32}", records[0]),
                "Missing or conflicting first trial disk binding")
        instance, disk = records[0].split("/")
        require(instance == first.pending.instance, "Completed trial binding mismatch")
        self.protected = instance, disk

    def inventory(self, *, layout=True):
        require(self.target != SECOND or self.protected is not None, "First trial not reconciled")
        return super().inventory(layout=layout)


@dataclass
class Attempt:
    """One slot and one client. Only send() runs on a worker."""
    plan: Deployment
    spec: Spec
    prepared: tuple
    client: object
    received_ns: int | None
    response: object = None
    error: Exception | None = None
    started: int = 0
    ended: int = 0

    def reserve(self):
        details, token = self.prepared
        slot = self.plan.slot(self.spec)
        self.generation, self.replay = slot.generation, bool(slot.since)
        require(details.display_name == self.spec.name and details.compartment_id == self.plan.dest
                and details.shape == self.spec.shape and details.fault_domain == slot.domain,
                "Launch identity drift")
        slot.plan(fingerprint(oci.util.to_dict(details), token))

    def send(self, gate):
        if gate:
            gate.wait(timeout=10)
        if self.plan.expired():
            return
        details, token = self.prepared
        self.started = time.monotonic_ns()
        try:
            self.response = self.client.launch_instance(details, opc_retry_token=token)
        except Exception as exc:
            self.error = exc
        finally:
            self.ended = time.monotonic_ns()

    def outcome(self):
        if not self.started:
            return "expired"
        if self.error is None:
            return "accepted"
        if isinstance(self.error, oci.exceptions.ServiceError):
            if self.error.status == 429:
                return "limited"
            if no_host(self.error):
                return "shortage"
            if (self.error.status in (400, 403, 409) and
                    self.error.code in ("LimitExceeded", "QuotaExceeded")):
                return "quota"
        return "unknown"

    def record(self, log):
        plan, spec = self.plan, self.spec
        key = self.outcome()
        slot = plan.slot(spec)
        if key == "expired":
            if not self.replay:
                slot.settled()
            log.add(f"{spec.name} · 临时 ARM 创建窗口已关闭，未提交。")
            return
        kind = {"accepted": "请求已受理，等待启动验证", "limited": "OCI 限流",
                "shortage": "创建时主机容量不足 (OUT_OF_HOST_CAPACITY)",
                "quota": "OCI 配额不足", "unknown": "请求未确认"}[key]
        elapsed = (self.ended - self.started) / 1e6
        timing = ("无报告直提" if self.received_ns is None else
                  f"收到报告至调用 SDK {(self.started - self.received_ns) / 1e6:.3f} ms")
        detail = plan.diagnostic(self.error) if self.error is not None else ""
        domain = self.prepared[0].fault_domain
        log.add(f"{LABEL[spec.shape]} · {spec.name} · {kind} · {domain or 'AUTO'} · "
                f"第 {self.generation+1} 组 · {'原令牌复核' if self.replay else '首次提交'} · "
                f"{timing} · SDK 请求耗时 {elapsed:.1f} ms · {detail}")
        if plan.stats:
            plan.stats.submission(plan.group(spec.shape), domain, elapsed, self.replay,
                                  key == "accepted", spec.name, self.generation)
        if key == "accepted":
            plan.ledger.accept(spec, self.response, self.generation, PLACEMENTS.index(domain))
            slot.settled()
        elif key == "shortage":
            plan.quota_errors.pop(spec.name, None)
            slot.rejected()
        elif key == "quota":
            plan.quota_errors[spec.name] = plan.quota_errors.get(spec.name, 0) + 1
            if not self.replay:
                slot.settled()
        # A throttle or ambiguous error keeps the original token and payload pinned.

    def check_quota(self, log):
        name, plan = self.spec.name, self.plan
        room = plan.verify_quota(self.spec, log)
        if not room or plan.quota_errors[name] > 3:
            log.add(f"::warning::{name} 配额不足或待核实，本批暂停该目标。")
            plan.quota_errors[name] = 4
        else:
            log.add(f"{name} · 配额仍有余量，下轮重新核验 · {plan.quota_errors[name]}/3")


def dispatch(owner, attempts, log):
    """Pin all requests first. Join every worker before serializing any result."""
    jobs = [a for a in attempts if not a.plan.expired()]
    if not jobs:
        return []
    require(len(jobs) <= 4 and len({a.spec.name for a in jobs}) == len(jobs)
            and len({a.prepared[1] for a in jobs}) == len(jobs)
            and len({id(a.client) for a in jobs}) == len(jobs), "Overlapping launch slots")
    journal = owner.journal
    if owner.controls:
        require(owner.controls.live and not owner.controls.cooling()
                and journal and journal.opened and not journal.inflight, "Unarmed launch")
        owner.controls.submitted = True
    for job in jobs:
        require(job.plan.journal is journal and job.plan.controls is owner.controls,
                "Mismatched launch controls")
        if not hasattr(job.plan, "quota_errors"):
            job.plan.quota_errors = {}
        job.reserve()
    if journal:
        # A crash or lost acceptance receipt must leave this batch unsealed.
        journal.inflight = True
    if len(jobs) == 1:
        jobs[0].send(None)
    else:
        gate = Barrier(len(jobs))
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            pending = [pool.submit(job.send, gate) for job in jobs]
        for future in pending:
            future.result()
        starts = [j.started for j in jobs if j.started]
        if starts:
            log.add(f"并发提交 {len(starts)} 台 · 开始时间差 {(max(starts)-min(starts))/1e6:.2f} ms")
    limited = [j.error for j in jobs if j.outcome() == "limited"]
    accepted, failed_write = [], False
    for job in jobs:
        try:
            job.record(log)
        except Exception:
            # Still attempt to persist every other success, never a blind retry.
            failed_write = True
        if job.outcome() == "accepted" and job.plan not in accepted:
            accepted.append(job.plan)
    now = time.time()
    throttle = max(limited, key=lambda e: retry_after(e.headers, now), default=None)
    if failed_write:
        if throttle is not None and owner.controls:
            owner.controls.throttle(throttle.headers)
        raise UncertainLaunch("Launch receipt unconfirmed. Review inventory before resuming.")
    if journal:
        journal.inflight = False
    if throttle is not None:
        raise throttle
    errors = [j.error for j in jobs if j.outcome() == "unknown"]
    if errors:
        raise next((err for err in errors if not transient_reason(err)), errors[0])
    for job in jobs:
        if job.outcome() == "quota":
            owner.stage = "配额复核"
            job.check_quota(log)
    return accepted


class LaunchBatch:
    """One shared launch barrier for all eligible slots in both compartments."""
    def __init__(self, owner):
        self.owner = owner
        self.plans = {}
        self.changed = False

    def add(self, plan, checked, prepared):
        require(plan not in self.plans and plan.journal is self.owner.journal and
                plan.controls is self.owner.controls, "Unrelated launch plan")
        self.plans[plan] = (checked, prepared)

    def sample(self, plan):
        _, prepared = self.plans[plan]
        shapes = {s.shape for s in prepared}
        log = RunLog()
        if (not plan.round_number or (plan.round_number - 1) % REPORT_EVERY == 0
                or not shapes.issubset(plan.direct_shapes or {})):
            _, received = plan.capacity(list(prepared), log)
            return log, received
        wait_until(plan.report_not_before)
        plan.report_not_before = time.monotonic() + plan.interval
        return log, None

    def execute(self):
        if self.changed or not self.plans:
            return []
        owner = self.owner
        require(owner.journal is not None, "Missing launch journal")
        owner.journal.begin()
        owner.stage = "库存查询"
        reports = parallel_reads(*(partial(self.sample, plan) for plan in self.plans))
        log = RunLog()
        jobs = []
        for plan, (report, received) in zip(self.plans, reports, strict=True):
            log.lines.extend(report.lines)
            _, prepared = self.plans[plan]
            reported = set()
            for spec, payload in prepared.items():
                shape = spec.shape
                # The capacity query describes only the first slot for a shape.
                # Other slots are independent probes, even across fault domains.
                sampled = received is not None and shape not in reported
                reported.add(shape)
                if not plan.direct_shapes[shape] or getattr(plan, "quota_errors", {}).get(spec.name, 0) > 3:
                    continue
                if not sampled or shape in plan.shortages:
                    reason = "缺货直试" if sampled else "独立直试"
                    log.add(f"{reason} · {spec.name} · {payload[0].fault_domain or 'AUTO'}")
                jobs.append(Attempt(plan, spec, payload, plan.launch_clients[spec],
                                    received if sampled else None))
            if plan.monitor_sizes and any(s.shape == ARM for s in prepared):
                plan.sample_due = plan.round_number > 0 and plan.round_number % OBSERVE_EVERY == 0
        try:
            if not jobs:
                return []
            # Never bunch two groups together after a slow capacity lookup.
            wait_until(getattr(owner, "launch_not_before", 0.0))
            owner.stage = "实例和磁盘清单"
            stale = [p for p, (snap, _) in self.plans.items()
                     if time.monotonic() - snap.checked_at >= p.interval]
            if stale:
                fresh = parallel_reads(*(partial(snapshot, p) for p in stale))
                for plan in stale:
                    plan.lock_ready()
                for plan, current in zip(stale, fresh, strict=True):
                    if current.remaining != self.plans[plan][0].remaining:
                        log.add("Inventory changed before dispatch. Deferring launches.")
                        return []
                    self.plans[plan] = (current, self.plans[plan][1])
                if any(time.monotonic() - snap.checked_at >= p.interval
                       for p, (snap, _) in self.plans.items()):
                    log.add("Inventory too old. Deferring launches.")
                    return []
            owner.stage = "实例创建"
            owner.launch_not_before = time.monotonic() + owner.interval
            return dispatch(owner, jobs, log)
        finally:
            log.flush(summary_enabled=owner.stats is None)


def finish_ready(owner, deployment):
    from notify import Mailer
    if not deployment.ready:
        return False
    require(deployment.boot_disks.keys() == deployment.ready.keys(), "Ready boot volumes missing")
    deployment.stage = "邮件通知"
    auth, options = owner.mail_options
    sent = deployment.ready == getattr(deployment, "notified", None)
    if not sent:
        sent = Mailer(auth, **options).send(deployment.ready)
        if sent:
            deployment.notified = deployment.ready.copy()
    upgrades = getattr(deployment, "upgrades", None)
    require(upgrades is not None, "Boot upgrade tracker unavailable")
    deployment.stage = "启动盘升档"
    verified = True
    for instance_id, (name, _) in deployment.ready.items():
        disk = deployment.boot_disks[instance_id]
        if not upgrades.check(deployment, deployment.by_name[name], instance_id, disk):
            verified = False
    warnings = {i: vm for i, vm in deployment.ready.items() if i in upgrades.alerts}
    if warnings:
        deployment.stage = "升档异常通知"
        if Mailer(auth, **options).send(warnings, upgrade_warning=True):
            upgrades.alerts.difference_update(warnings)
        else:
            sent = False
    return verified and sent


def reconcile(deployment, mode):
    deployment.sample_due = False
    try:
        done = reconcile_plans(deployment, mode)
    finally:
        stats = getattr(deployment, "stats", None)
        if stats:
            stats.observe(deployment)
            if deployment.trial is not None:
                stats.observe(deployment.trial)
            if deployment.round_number % 30 == 0:
                stats.publish()
    # Diagnostic sizes never delay a live report or feed a launch decision.
    if deployment.sample_due:
        deployment.stage = "小规格只读监测"
        extra = RunLog()
        try:
            deployment.observe_sizes(extra)
        finally:
            extra.flush(summary_enabled=stats is None)
    return done


def reconcile_plans(deployment, mode):
    from notify import Mailer
    apply = mode == "apply"
    trial = deployment.trial
    paired = trial is not None and not trial.finished
    batch = LaunchBatch(deployment) if apply and getattr(deployment, "controls", None) else None
    primary_read = None
    if paired:
        started = time.monotonic()
        primary_read, trial_read = paired_preflight(deployment, trial)
        print(f"双区间预检耗时 {(time.monotonic()-started)*1000:.0f} ms", flush=True)
    complete = deployment.run(apply, primary_read, batch=batch)
    if paired:
        print(f"独立临时 ARM · {trial.target.name} · 2 核 12 GB · 50 GB · {boot.INITIAL} → {boot.TARGET} VPU/GB")
        try:
            trial_done = trial.run(apply, trial_read, batch=batch)
        finally:
            deployment.stage = getattr(trial, "stage", "临时机核验")
    if batch:
        accepted = batch.execute()
        if accepted:
            # All acceptance receipts are durable before follow-up reads or mail.
            deployment.stage = "启动后核验"
            time.sleep(10)
            for plan in accepted:
                done = plan.inventory() == []
                plan.lock_ready()
                if plan is deployment:
                    complete = done
                else:
                    trial_done = done

    verified = apply and finish_ready(deployment, deployment)
    if mode == "check":
        deployment.stage = "订阅查询"
        auth, options = deployment.mail_options
        mailer = Mailer(auth, **options)
        active = mailer.active()
        mailer.receipts.delivered()
        print("Email subscription:", "active" if active else "pending confirmation")
    primary_done = complete and verified and len(deployment.ready) == len(PLAN)
    if not paired:
        return primary_done
    try:
        if apply and trial.ready:
            trial_done = finish_ready(deployment, trial) and trial_done
            if trial_done:
                trial.ledger.receipts.save(trial.done_key, "success")
                trial.finished = True
        elif trial_done and trial.expired():
            trial.finished = True
    finally:
        deployment.stage = getattr(trial, "stage", "临时机核验")
    return primary_done and trial_done


def wait_until(deadline):
    remaining = deadline - time.monotonic()
    if remaining > 0:
        time.sleep(remaining)


def workflow_active(deployment):
    if getattr(deployment, "switch", None) is None:
        deployment.switch = WorkflowSwitch(secret("GITHUB_REPOSITORY"), secret("GH_TOKEN"))
    return deployment.switch.active()


def read_switch(deployment, mode, deadline):
    """False means disabled. None means fail closed for this pass only."""
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            if mode == "apply" and not workflow_active(deployment):
                return False
            receipts = getattr(deployment, "control_receipts", None)
            if receipts and deployment.controls is None:
                history = receipts.delivered()
                trial = getattr(deployment, "trial", None)
                extend = getattr(trial, "target", None) == SECOND
                if extend:
                    trial.protect_first(history)
                deployment.controls = Controls(receipts, history, mode == "apply")
                deployment.ledger.restore(history)
                if mode == "apply":
                    deployment.stats = BatchStats()
                    deployment.direct_shapes = None
                    deployment.stats.observe(deployment)
                    deployment.upgrades = boot.Upgrades(receipts, history)
                    deployment.journal = Journal(receipts, [s.name for s in (*PLAN, EXTRA)], history,
                                                 append_slot=SECOND.name if extend else None)
                if getattr(deployment, "trial", None) is not None:
                    deployment.trial.ledger.restore(history)
                    deployment.trial.controls = deployment.controls
                    deployment.trial.journal = deployment.journal
                    if mode == "apply":
                        deployment.trial.stats = deployment.stats
                        deployment.trial.direct_shapes = None
                        deployment.stats.observe(deployment.trial)
                        deployment.trial.upgrades = deployment.upgrades
                    deployment.trial.finished = deployment.trial.done_key in history
            return True
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError,
                SwitchReadError, http_errors.RequestException) as exc:
            if re.search(r"HTTP (401|403|404|429)\b", str(getattr(exc, "stderr", ""))):
                print("::error::GitHub 权限或工作流配置异常，暂停本批。")
                raise
            if attempt == len(RETRY_DELAYS) or time.monotonic() + RETRY_DELAYS[attempt] >= deadline:
                print("::warning::GitHub 开关或记录未确认，跳过本轮，不提交创建。")
                return None
            print(f"GitHub 状态读取中断 · {RETRY_DELAYS[attempt]} 秒后重试")
            time.sleep(RETRY_DELAYS[attempt])


def run_batch(deployment, mode, passes=BATCH_SIZE):
    try:
        return _batch(deployment, mode, passes)
    finally:
        journal = getattr(deployment, "journal", None)
        if mode == "apply" and journal is not None:
            journal.seal()
            if getattr(deployment, "stats", None):
                deployment.stats.publish(final=True)


def _batch(deployment, mode, passes):
    if mode != "apply":
        passes = 1
    deadline = time.monotonic()
    cutoff = deadline + BATCH_SECONDS
    completed_passes = 0
    for number in range(1, passes + 1):
        if max(deadline, time.monotonic()) >= cutoff:
            print("Batch time budget reached. Leaving remaining checks to the next run.")
            break
        wait_until(deadline)
        round_start = time.monotonic()
        interval = POLL_SECONDS[0]
        stamp = datetime.now(LOCAL_TIME).isoformat(timespec="seconds")
        deadline = round_start + interval
        for attempt in range(len(RETRY_DELAYS) + 1):
            active = read_switch(deployment, mode, min(deadline, cutoff))
            if active is None:
                break
            if not active:
                print("Workflow disabled. Ending this batch.")
                return False
            controls = getattr(deployment, "controls", None)
            if attempt == 0:
                # read_switch restores any cross-run throttle before the first poll.
                slow = bool(controls and controls.level)
                switch = getattr(deployment, "switch", None)
                if slow:
                    interval = random.randint(*RECOVERY_SECONDS)
                else:
                    # Draw once per round. Both compartments and all retries share it.
                    interval = max(random.choice(POLL_SECONDS), switch.floor if switch else 0)
                deadline = round_start + interval
                if switch and (number <= 2 or number % 30 == 0 or switch.floor):
                    result = "304" if switch.unchanged else "200"
                    print(f"GitHub 开关已核验 · HTTP {result}"
                          + (" · 降低 GitHub API 用量" if switch.floor else ""))
                if deployment is not None:
                    deployment.round_number = number
                    deployment.interval = interval
                    if getattr(deployment, "trial", None) is not None:
                        deployment.trial.interval = interval
                        deployment.trial.round_number = number
                print(f"第 {number}/{passes} 轮 · {stamp} · 目标间隔 {interval} 秒"
                      + (" · OCI 降频" if slow else ""), flush=True)
            if controls:
                wait = controls.cooling()
                if wait:
                    print(f"OCI 限流等待剩余 {wait} 秒，本轮不访问 OCI。")
                    completed_passes += 1
                    break
                controls.submitted = False
            start = time.monotonic()
            try:
                complete = reconcile(deployment, mode)
            except (http_errors.RequestException, oci.exceptions.ServiceError,
                    TimeoutError, ConnectionError) as exc:
                status = getattr(exc, "status", None)
                if controls and mode == "apply":
                    if status == 429:
                        controls.throttle(exc.headers)
                        completed_passes += 1
                        break
                reason = transient_reason(exc)
                if not reason:
                    raise
                stage = deployment.stage
                now = time.monotonic()
                info = f"{stage} · {reason} · 本次检查耗时 {now-start:.1f}s"
                # Never blindly repeat a launch or a message with an unknown outcome.
                # Every read retry starts with fresh network and inventory checks.
                if (stage in READ_STAGES and attempt < len(RETRY_DELAYS)
                        and not getattr(controls, "submitted", False)):
                    delay = RETRY_DELAYS[attempt]
                    if now + delay < min(deadline, cutoff):
                        print(f"{info} · {delay} 秒后重试 {attempt+1}/{len(RETRY_DELAYS)}", flush=True)
                        time.sleep(delay)
                        continue
                print(f"::warning::{info} · 本轮未完成，后续重新核验", flush=True)
                break
            if controls:
                controls.recovered()
            if attempt:
                print("重试成功，继续正常检查。", flush=True)
            completed_passes += 1
            if complete:
                return True
            break
    require(completed_passes, "No pass completed. Check the retry warnings.")
    return False


if __name__ == "__main__":
    try:
        mode = os.environ.get("MODE", "check")
        print(f"Primary target: 1 ARM {ARM_OCPUS} OCPUs / {ARM_MEMORY_GB} GB, 2 AMD Micro, "
              f"200 GB total storage, {boot.INITIAL} → {boot.TARGET} VPU/GB per boot volume (potential charges).")
        passes = {"apply-once": 1, "apply-sample": 8}.get(os.getenv("RUN_LENGTH"), BATCH_SIZE)
        completed = run_batch(Deployment(), mode, passes)
        if completed and mode == "apply":
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
                out.write("complete=true\n")
    except (Guard, UncertainLaunch, SwitchAccessError) as ex:
        print("Safety check:", ex)
        sys.exit(1)
    except oci.exceptions.ServiceError as ex:
        if ex.status == 429:
            print("OCI rate limit. Ending this batch without further retries.")
            sys.exit(0)
        print("OCI error", Deployment.diagnostic(ex))
        sys.exit(1)
    except Exception as ex:
        print("Unexpected failure:", type(ex).__name__)
        sys.exit(1)
