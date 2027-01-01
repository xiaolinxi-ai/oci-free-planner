"""Read-only OCI work request checks. Keep identifiers and raw messages off public logs."""
from dataclasses import dataclass
import hashlib
import re
import time

import oci
from diagnostics import report_failure
from attempts import UncertainLaunch


def digest(value):
    if not isinstance(value, str) or not value:
        return "-"
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def work_items(fn, *args, **kwargs):
    while True:
        page = fn(*args, **kwargs)
        yield from page.data
        if not page.next_page:
            return
        kwargs["page"] = page.next_page


def inspect_launches(client, dest, resource_id=None):
    # OCI may eventually redact a terminated instance's name. Match the ID.
    params = {"compartment_id": dest}
    if resource_id:
        params["resource_id"] = resource_id
    yield from work_items(client.list_work_requests, **params)


def diagnose(deployment):
    """Read-only check. Test the same scoped lookups used for recovery."""
    # Prefer the exact durable work digest to scanning every page for a legacy VM.
    known = {}
    for spec, watch in getattr(deployment.ledger, "watches", {}).items():
        for record in watch.failed | ({watch.pending} if watch.pending else set()):
            known[record.instance] = (spec.name, record)
    for vm in getattr(deployment, "terminal_vms", []):
        if vm.shape not in {s.shape for s in deployment.plan}:
            continue
        key = digest(vm.id)
        name, record = known.get(key, ("Terminated", Pending(0, key, "-")))
        outcome = confirm(deployment.work, deployment.dest, record, vm.id, name=name)
        print(f"Terminated instance · creation work request {outcome}")


@dataclass(frozen=True)
class Pending:
    generation: int
    instance: str
    work: str
    placement: int | None = None

    def encode(self):
        value = f"{self.generation}/{self.instance}/{self.work}"
        return value if self.placement is None else f"{value}/{self.placement}"

    @classmethod
    def parse(cls, text):
        if not re.fullmatch(r"[0-9]{1,10}/[0-9a-f]{32}/(?:[0-9a-f]{32}|-)(?:/[0-3])?", text):
            raise UncertainLaunch("Bad provisioning receipt")
        generation, instance, work, *placement = text.split("/")
        return cls(int(generation), instance, work, int(placement[0]) if placement else None)


def from_response(generation, response, placement=None):
    # A partial or unidentifiable HTTP success still locks the slot.
    vm = digest(getattr(getattr(response, "data", None), "id", None))
    if vm == "-":
        return None
    return Pending(generation, vm, digest(work_id(response)), placement)


def work_id(response):
    headers = getattr(response, "headers", None) or {}
    return next((v for k, v in headers.items() if str(k).lower() == "opc-work-request-id"), None)


def confirm(client, dest, pending, raw_vm, *, name=None):
    """ListWorkRequests returns summaries. Bind them by resource filter or exact work ID."""
    if raw_vm and digest(raw_vm) != pending.instance:
        return "UNKNOWN"
    if not raw_vm and pending.work == "-":
        return "UNKNOWN"
    try:
        matches = []
        for wr in inspect_launches(client, dest, raw_vm):
            if wr.compartment_id != dest or wr.operation_type != "LaunchInstance" or not wr.id:
                continue
            if pending.work != "-" and digest(wr.id) != pending.work:
                continue
            matches.append(wr)
            if pending.work != "-":
                break  # Exact work request OCIDs are unique.
    except oci.exceptions.ServiceError as exc:
        if exc.status not in (403, 404):
            raise
        return "NO_ACCESS"
    if len(matches) != 1:
        return "UNKNOWN"
    wr = matches[0]
    if wr.status == "FAILED" and not wr.time_finished:
        return "UNKNOWN"
    if wr.status == "FAILED" and name is not None:
        report_failure(client, wr, name, raw_vm, pending.generation)
    return wr.status


class Watch:
    """Append-only provisioning receipts. Success is permanent, failed launches can retire."""
    def __init__(self, marker, history):
        self.prefix = "vm/v3/" + marker.split("/")[-1] + "/"
        self.ready = self.prefix + "ready" in history
        self.pending = None
        self.last_check = None
        self.clean_at = None
        self.failed = set()
        attempts = set()
        for item in history:
            if not item.startswith(self.prefix):
                continue
            suffix = item[len(self.prefix):]
            if suffix == "ready":
                continue
            kind, _, record = suffix.partition("/")
            if kind not in ("pending", "failed"):
                raise UncertainLaunch("Unknown provisioning receipt")
            (attempts if kind == "pending" else self.failed).add(Pending.parse(record))
        unresolved = attempts - self.failed
        if (self.failed - attempts or len(unresolved) > 1 or
                len({a.generation for a in attempts}) != len(attempts)):
            raise UncertainLaunch("Conflicting provisioning history")
        if unresolved:
            self.pending = unresolved.pop()
        self.legacy = marker in history and not attempts and not self.ready
        self.locked = self.legacy or self.ready or self.pending is not None

    def start(self, receipts, pending):
        if self.pending or self.ready or pending in self.failed:
            raise UncertainLaunch("Overlapping launch receipt")
        receipts.save(self.prefix + "pending/" + pending.encode(), "success")
        self.pending = pending
        self.legacy, self.locked = False, True
        self.last_check = self.clean_at = None

    def running(self, receipts):
        if not self.ready:
            receipts.save(self.prefix + "ready", "success")
            self.ready = self.locked = True

    def bind_legacy(self, deployment, spec, slot, marker):
        """Only migrate an old A1 acceptance matching a unique terminal VM and timestamp."""
        times = getattr(deployment.ledger.receipts, "accepted_at", {})
        if not isinstance(times, dict) or marker not in times or spec.shape != "VM.Standard.A1.Flex":
            return
        candidates = [vm for vm in deployment.terminal_vms if vm.shape == spec.shape
                      and vm.compartment_id == deployment.dest and vm.availability_domain == deployment.ad
                      and vm.shape_config.ocpus == deployment.cpu
                      and vm.shape_config.memory_in_gbs == deployment.ram
                      and abs(vm.time_created.timestamp() - times[marker]) <= 2]
        if len(candidates) == 1 and digest(candidates[0].id) != "-":
            deployment.journal.begin()
            self.start(deployment.ledger.receipts,
                       Pending(slot.generation, digest(candidates[0].id), "-"))

    def advance(self, deployment, spec, slot, tombstones):
        # Require two distinct, clean inventory reads. A failed request alone
        # cannot release a live or terminating VM, nor a VM with orphan storage.
        if any(item.generation >= slot.generation for item in self.failed):
            raise UncertainLaunch("Launch generation not advanced")
        p = self.pending
        if not p or self.ready:
            self.clean_at = None
            return False
        if slot.generation != p.generation:
            raise UncertainLaunch("Unsettled launch generation changed")
        now = time.monotonic()
        if self.clean_at is None:
            self.clean_at = now
            return False
        if now - self.clean_at < 10 or (self.last_check is not None and now - self.last_check < 60):
            return False
        self.last_check = now
        outcome = confirm(deployment.work, deployment.dest, p, (tombstones or {}).get(p.instance),
                          name=spec.name)
        print(f"{spec.name} · OCI 创建工作请求 {outcome}", flush=True)
        if outcome != "FAILED":
            return False
        deployment.journal.begin()
        deployment.ledger.receipts.save(self.prefix + "failed/" + p.encode(), "success")
        slot.rejected()
        self.failed.add(p)
        self.pending = None
        self.locked = False
        print(f"{spec.name} · 已确认创建失败，下一轮重新检查后重试。", flush=True)
        return True
