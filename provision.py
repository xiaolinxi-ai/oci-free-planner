"""One conservative pass over a small, fixed OCI deployment. No local state or SSH client required."""
import os
import sys
import hashlib
import ipaddress
import time
from dataclasses import dataclass
from pathlib import Path

import oci
from oci.core import models as m

REGION = "ap-singapore-2"
ARM = "VM.Standard.A1.Flex"
MICRO = "VM.Standard.E2.1.Micro"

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

class Guard(Exception):
    """Non-sensitive description only."""

def require(ok, why):
    if not ok:
        raise Guard(why)

def rows(method, **args):
    """Read every page or raise. Never interpret an API exception as an empty account."""
    data = []
    while True:
        page = method(**args)
        data.extend(page.data)
        if not page.next_page:
            return [x for x in data if x.lifecycle_state not in ("TERMINATED", "DELETED")]
        args["page"] = page.next_page

def secret(k):
    v = os.environ.get(k, "").strip()
    require(v, "Missing Actions secret: " + k)
    return v

def key(spec):
    parts = secret(spec.key_env).split()
    require(len(parts) == 2 and parts[0] == "ssh-ed25519" and len(parts[1]) == 68,
            "Invalid SSH public key")
    return " ".join(parts) + " " + spec.name

class Deployment:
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
        self.compute = oci.core.ComputeClient(auth, **kw)
        self.block = oci.core.BlockstorageClient(auth, **kw)
        self.net = oci.core.VirtualNetworkClient(auth, **kw)
        self.iam = oci.identity.IdentityClient(auth, **kw)

    def validate_network(self):
        subnet = self.net.get_subnet(self.subnet).data
        require(subnet.lifecycle_state == "AVAILABLE"
                and subnet.compartment_id == self.root and subnet.security_list_ids == [self.sl]
                and subnet.prohibit_public_ip_on_vnic is False, "Subnet drift")
        rules = self.net.get_security_list(self.sl).data.ingress_security_rules
        require(len(rules) == 1 and rules[0].protocol == "6"
                and ipaddress.IPv4Network(rules[0].source).prefixlen == 32, "SSH rule drift")
        ports = rules[0].tcp_options.destination_port_range
        require(ports.min == ports.max == 22, "Unexpected exposed ports")

    def inventory(self):
        # No changes outside this deployment. Refuse to guess what else is consuming Free Tier.
        self.ready = {}
        children = rows(self.iam.list_compartments, compartment_id=self.root,
                        compartment_id_in_subtree=True, access_level="ANY")
        require({c.id for c in children} == {self.dest} - {self.root}, "Compartment layout changed")
        vms, disks = {}, {}
        for comp in sorted({self.root, self.dest}):
            for vm in rows(self.compute.list_instances, compartment_id=comp):
                n = vm.display_name
                require(n in BY_NAME and n not in vms and comp == self.dest, "Unexpected compute usage")
                spec = BY_NAME[n]
                require(vm.shape == spec.shape and vm.availability_domain == self.ad, "Shape or AD drift")
                if spec.shape == ARM:
                    require(vm.shape_config.ocpus == 2 and vm.shape_config.memory_in_gbs == 12, "A1 size drift")
                require(vm.lifecycle_state in ("RUNNING", "PROVISIONING", "STARTING"), "Check stopped or failed instance")
                metadata = vm.metadata or {}
                if vm.lifecycle_state == "RUNNING" and not metadata.get("ssh_authorized_keys"):
                    metadata = self.compute.get_instance(vm.id).data.metadata or {}
                if vm.lifecycle_state == "RUNNING":
                    require(metadata.get("ssh_authorized_keys", "").split()[:2] == key(spec).split()[:2], "SSH key drift")
                vms[n] = vm
            require(not rows(self.block.list_volumes, compartment_id=comp), "Extra block storage")
            for d in rows(self.block.list_boot_volumes, availability_domain=self.ad, compartment_id=comp):
                require(comp == self.dest and d.lifecycle_state in ("AVAILABLE", "PROVISIONING", "RESTORING"),
                        "Unrelated boot storage")
                disks[d.id] = int(d.size_in_gbs)
        remaining = [s for s in PLAN if s.name not in vms]
        require(sum(disks.values()) + sum(s.gb for s in remaining) <= 200, "200 GB limit exceeded")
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
                require(len(boots) == len(links) == 1 and disks.get(boots[0]) == BY_NAME[name].gb, "Attachment or disk drift")
                nic = self.net.get_vnic(links[0]).data
                require(nic.subnet_id == self.subnet and nic.is_primary, "Wrong network")
                if not nic.public_ip:
                    continue
                addresses.add(nic.public_ip)
                ready[vm.id] = (name, nic.public_ip)
            require(len(addresses) == len(ready), "Expected distinct public IPs")
        self.ready = ready
        if len(ready) < len(vms) or len(vms) != len(disks):
            print("Waiting for provisioning to settle.")
            return None
        print(f"Verified {len(vms)}/3 running with expected disk and public IPv4.")
        return remaining

    def capacity(self, remaining):
        wanted = {s.shape for s in remaining}
        query = [m.CreateCapacityReportShapeAvailabilityDetails(
            instance_shape=sh, instance_shape_config=(
                m.CapacityReportInstanceShapeConfig(ocpus=2, memory_in_gbs=12) if sh == ARM else None))
            for sh in sorted(wanted)]
        data = self.compute.create_compute_capacity_report(m.CreateComputeCapacityReportDetails(
            compartment_id=self.dest, availability_domain=self.ad, shape_availabilities=query)).data
        result = {}
        for row in data.shape_availabilities:
            require(row.instance_shape in wanted and row.availability_status in ("AVAILABLE", "OUT_OF_HOST_CAPACITY"),
                    "Unsupported capacity response")
            result[row.instance_shape] = (2 if row.available_count is None else row.available_count) if row.availability_status == "AVAILABLE" else 0
        require(set(result) == wanted, "Incomplete capacity report")
        return result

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

    def launch(self, spec, image):
        cfg = m.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12) if spec.shape == ARM else None
        details = m.LaunchInstanceDetails(
            availability_domain=self.ad, compartment_id=self.dest, display_name=spec.name,
            shape=spec.shape, shape_config=cfg, metadata={"ssh_authorized_keys":key(spec)},
            source_details=m.InstanceSourceViaImageDetails(source_type="image", image_id=image,
                            boot_volume_size_in_gbs=spec.gb, boot_volume_vpus_per_gb=10),
            create_vnic_details=m.CreateVnicDetails(subnet_id=self.subnet, assign_public_ip=True))
        # Reuse a per-slot retry token across runs for ambiguous responses.
        retry = hashlib.sha256((self.dest + spec.name + image + key(spec)).encode()).hexdigest()
        self.compute.launch_instance(details, opc_retry_token=retry)

    def run(self, create):
        self.validate_network()
        remaining = self.inventory()
        if remaining is None:
            return False
        if not remaining:
            return True
        available = self.capacity(remaining)
        print("Capacity available for", sum(n > 0 for n in available.values()), "requested shape types.")
        if not create:
            for shape in sorted(available):
                self.image(next(s for s in remaining if s.shape == shape))
            print("Read-only validation complete.")
            return False
        launched = False
        for spec in remaining:
            if available[spec.shape] <= 0:
                continue
            if launched:
                time.sleep(60)
            img = self.image(spec)
            latest = self.inventory()
            if latest is None or spec not in latest:
                break
            try:
                self.launch(spec, img)
                print("Provisioning request accepted.")
                available[spec.shape] -= 1
                launched = True
            except oci.exceptions.ServiceError as ex:
                if "out of host capacity" not in (ex.message or "").lower():
                    raise
                print("Capacity changed. Waiting for next scheduled run.")
                available[spec.shape] = 0
        if launched:
            time.sleep(10)
            return self.inventory() == []
        return False

def reconcile(deployment, mode):
    from notify import Mailer
    try:
        complete = deployment.run(mode == "apply")
    finally:
        if mode == "apply" and deployment.ready:
            auth, options = deployment.mail_options
            sent = Mailer(auth, **options).send(deployment.ready)
        else:
            sent = False
    if mode == "check":
        auth, options = deployment.mail_options
        mailer = Mailer(auth, **options)
        active = mailer.active()
        mailer.receipts.delivered()
        print("Email subscription:", "active" if active else "pending confirmation")
    return complete and sent and len(deployment.ready) == len(PLAN)


if __name__ == "__main__":
    try:
        mode = os.environ.get("MODE", "check")
        completed = reconcile(Deployment(), mode)
        if completed and mode == "apply":
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
                out.write("complete=true\n")
    except Guard as ex:
        print("Safety check:", ex)
        sys.exit(1)
    except oci.exceptions.ServiceError as ex:
        if ex.status == 429:
            print("OCI rate limit. No more requests in this run.")
            sys.exit(0)
        print("OCI error", ex.status, ex.code, getattr(ex, "operation_name", ""))
        sys.exit(1)
    except Exception as ex:
        print("Unexpected failure:", type(ex).__name__)
        sys.exit(1)
