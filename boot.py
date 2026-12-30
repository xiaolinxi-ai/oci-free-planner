"""Promote a verified boot volume in place. No launch, detach or delete operations."""
import subprocess
import time

import oci
from oci._vendor.requests import exceptions as http_errors

from attempts import fingerprint, REPLAY_SECONDS
from recovery import digest

INITIAL = 10
TARGET = 120
RETRY_SECONDS = 300


def performance(volume):
    configured = getattr(volume, "vpus_per_gb", None)
    tuned = getattr(volume, "auto_tuned_vpus_per_gb", None)
    return configured, configured if tuned is None else tuned


def confirmed(volume):
    return volume.lifecycle_state == "AVAILABLE" and performance(volume) == (TARGET, TARGET)


class Upgrades:
    """Bind the first verified boot disk to the accepted VM across runner restarts."""
    def __init__(self, receipts, history):
        self.receipts = receipts
        self.bindings = {key for key in history if key.startswith("boot/v1/")}
        self.retry_at = {}
        self.alerts = set()

    def bind(self, deployment, spec, instance_id, disk_id):
        watch = deployment.ledger.watches[spec]
        if (not watch.ready or not instance_id or not disk_id
                or (watch.pending and watch.pending.instance != digest(instance_id))):
            return False
        prefix = "boot/v1/" + deployment.ledger.markers[spec].split("/")[-1] + "/"
        key = prefix + digest(instance_id) + "/" + digest(disk_id)
        existing = {k for k in self.bindings if k.startswith(prefix)}
        if existing:
            return existing == {key}
        if not watch.pending:
            # A lost LaunchInstance reply can leave a fully verified RUNNING VM
            # without its acceptance ID. Require the original pinned request.
            slot = deployment.slot(spec)
            if not slot.since:
                return False
            vm = deployment.compute.get_instance(instance_id).data
            if (vm.id != instance_id or vm.lifecycle_state != "RUNNING"
                    or vm.compartment_id != deployment.dest or not vm.time_created or not vm.image_id
                    or not -30 <= vm.time_created.timestamp() - slot.since < REPLAY_SECONDS):
                return False
            details, retry = deployment.prepare(spec, vm.image_id)
            if fingerprint(oci.util.to_dict(details), retry) != slot.signature:
                return False
        self.receipts.save(key, "success")
        self.bindings.add(key)
        return True

    def check(self, deployment, spec, instance_id, disk):
        name = spec.name
        now = time.monotonic()
        if now < self.retry_at.get(instance_id, 0) and not confirmed(disk):
            return False
        try:
            if not self.bind(deployment, spec, instance_id, disk.id):
                return self.defer(name, instance_id, "原实例或启动盘记录不匹配")
            if confirmed(disk):
                self.retry_at.pop(instance_id, None)
                return True
            if disk.lifecycle_state != "AVAILABLE":
                return False
            # Never use an old listing for a write. Guard against replacement, drift
            # and concurrent changes, including a previous PUT with a lost response.
            response = deployment.block.get_boot_volume(disk.id)
            live = response.data
            if not (live.id == disk.id and live.compartment_id == deployment.dest
                    and live.availability_domain == deployment.ad and live.size_in_gbs == spec.gb
                    and live.lifecycle_state == "AVAILABLE"):
                return self.defer(name, instance_id, "启动盘状态或归属未确认")
            if confirmed(live):
                self.retry_at.pop(instance_id, None)
                return True
            if instance_id in self.retry_at:
                self.alerts.add(instance_id)
            etag = next((v for k, v in response.headers.items() if k.lower() == "etag"), None)
            if (not etag or live.vpus_per_gb != INITIAL or live.is_auto_tune_enabled
                    or live.autotune_policies or disk.vpus_per_gb not in (None, INITIAL)):
                return self.defer(name, instance_id, "性能设置或卷版本待确认")
            page = deployment.compute.list_boot_volume_attachments(
                availability_domain=deployment.ad, compartment_id=deployment.dest, instance_id=instance_id)
            if (page.next_page or len(page.data) != 1
                    or page.data[0].instance_id != instance_id or page.data[0].boot_volume_id != disk.id
                    or page.data[0].lifecycle_state != "ATTACHED"):
                return self.defer(name, instance_id, "原盘挂载关系待确认")
            if deployment.controls:
                deployment.controls.submitted = True
            deployment.block.update_boot_volume(
                disk.id, oci.core.models.UpdateBootVolumeDetails(vpus_per_gb=TARGET), if_match=etag)
            self.retry_at[instance_id] = now + RETRY_SECONDS
            print(f"{name} · 已提交原盘升档至 {TARGET} VPU/GB，等待后续清单核实。")
            return False
        except (oci.exceptions.ServiceError, http_errors.RequestException, TimeoutError, ConnectionError,
                subprocess.SubprocessError, ValueError, KeyError) as exc:
            if getattr(exc, "status", None) == 429:
                raise
            return self.defer(name, instance_id, deployment.diagnostic(exc))

    def defer(self, name, instance_id, reason):
        self.retry_at[instance_id] = time.monotonic() + RETRY_SECONDS
        self.alerts.add(instance_id)
        print(f"::warning::{name} · 启动盘升档待核实 · {reason} · 保留实例，稍后复查原盘。")
        return False
