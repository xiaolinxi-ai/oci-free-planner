"""Read-only OCI work request checks. Keep identifiers and raw messages off public logs."""
import hashlib
import re
import oci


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


def reason_category(code, message):
    info = str(code) + " " + str(message)
    for pattern, reason in (
        ("out of (host )?capacity|outofhostcapacity|capacity (unavailable|exhausted)", "capacity"),
        ("quota|limitexceeded|service limit", "quota"),
        ("authoriz|permission|notallowed", "authorization"),
        ("vpu|ultra high performance|multipath", "storage-performance"),
        ("boot volume|block volume|volume attachment", "storage"),
        ("vnic|subnet|public ip|network", "network"),
        ("timed? ?out|time.?out", "timeout"),
        ("internal|unexpected|unknown error", "internal"),
    ):
        if re.search(pattern, info, re.I):
            return reason
    return "other"


def diagnose(client, dest):
    """Check work request visibility during a manual, read-only deployment check."""
    try:
        recent = list(inspect_launches(client, dest))
        print(f"Work request lookup OK · count {len(recent)}")
        for wr in recent[:8]:
            op = wr.operation_type
            safe_op = op if re.fullmatch(r"[a-zA-Z _-]{1,48}", op or "") else "other"
            print(f"Work request · {safe_op} · {wr.status} · references {len(wr.resources or [])}")
            if wr.status == "FAILED":
                for err in work_items(client.list_work_request_errors, wr.id):
                    print("Failure category", reason_category(err.code, err.message))
    except oci.exceptions.ServiceError as exc:
        if exc.status not in (403, 404):
            raise
        print(f"::warning::Work request read unavailable (HTTP {exc.status})")
