"""One private OCI notification per verified instance, with a public, opaque receipt."""
from datetime import datetime
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import time
from urllib.parse import urlsplit

import oci


def ensure(ok):
    if not ok:
        raise ValueError("Notification configuration or response mismatch")


class Receipts:
    """Commit statuses on a fixed revision survive runner and code changes."""
    def __init__(self):
        repo = os.environ["GITHUB_REPOSITORY"]
        rev = os.environ["NOTICE_REVISION"]
        ensure(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo))
        ensure(re.fullmatch(r"[a-f0-9]{40}", rev))
        self.repo, self.rev = repo, rev

    def api(self, path, body=None):
        args = ["gh", "api", f"repos/{self.repo}/{path}"]
        if body is not None:
            args += ["--input", "-"]
        result = subprocess.run(
            args, input=json.dumps(body) if body is not None else "",
            text=True, capture_output=True, check=True, timeout=20,
            env={"GH_TOKEN": os.environ["GH_TOKEN"], "PATH": os.environ["PATH"],
                 "HOME": os.environ["HOME"], "GH_PROMPT_DISABLED": "1"})
        return json.loads(result.stdout)

    def delivered(self):
        result = set()
        self.accepted_at = {}
        for page in range(1, 201):
            items = self.api(f"commits/{self.rev}/statuses?per_page=100&page={page}")
            ensure(isinstance(items, list))
            for item in items:
                if item["state"] == "success" and item["creator"]["login"] == "github-actions[bot]":
                    result.add(item["context"])
                    if item["context"].startswith("launched/") and item.get("created_at"):
                        self.accepted_at[item["context"]] = datetime.fromisoformat(item["created_at"]).timestamp()
            if len(items) < 100:
                return result
        raise ValueError("Receipt history too long")

    def save(self, context, state):
        body = dict(state=state, context=context,
                    description="Notification accepted" if state == "success" else "Sending notification")
        if context.startswith("launched/"):
            body["description"] = "Instance launch recorded"
        elif context.startswith(("resize/v1/", "poll/", "quota/v1/", "attempt/v2/", "vm/v3/", "boot/v1/")):
            body["description"] = "Polling control checkpoint"
        for delay in (0, 2, 5):
            if delay:
                time.sleep(delay)
            try:
                status = self.api(f"statuses/{self.rev}", body)
                ensure(status["state"] == state and status["context"] == context
                       and status["creator"]["login"] == "github-actions[bot]")
                return
            except (ValueError, KeyError, subprocess.SubprocessError):
                if delay == 5:
                    raise


class Mailer:
    def __init__(self, auth, **kwargs):
        self.topic = os.environ["OCI_NOTICE_TOPIC"]
        self.subscription = os.environ["OCI_NOTICE_SUBSCRIPTION"]
        self.dest = os.environ["OCI_COMPARTMENT"]
        endpoint = os.environ["OCI_NOTICE_ENDPOINT"].rstrip("/")
        parts = urlsplit(endpoint)
        ensure(parts.scheme == "https" and parts.hostname and parts.port in (None, 443)
               and not (parts.path or parts.username or parts.password or parts.query or parts.fragment)
               and re.fullmatch(r"cell[0-9]+\.notification\.ap-singapore-2\.oci\.oraclecloud\.com", parts.hostname))
        self.ons = oci.ons.NotificationDataPlaneClient(auth, service_endpoint=endpoint, **kwargs)
        self.receipts = Receipts()

    def active(self):
        page = self.ons.list_subscriptions(compartment_id=self.dest, topic_id=self.topic)
        subs = [s for s in page.data if s.lifecycle_state != "DELETED"]
        ensure(not page.next_page and len(subs) == 1)
        sub = subs[0]
        ensure(sub.id == self.subscription and sub.topic_id == self.topic
               and sub.compartment_id == self.dest and sub.protocol == "EMAIL")
        ensure(sub.lifecycle_state in ("PENDING", "ACTIVE"))
        return sub.lifecycle_state == "ACTIVE"

    def send(self, ready, *, upgrade_warning=False, resized=False):
        ensure(not (upgrade_warning and resized))
        if not ready:
            return True
        done = self.receipts.delivered()
        for instance_id, (name, address) in ready.items():
            # Nothing about the instance or recipient goes into the commit status.
            marker = hashlib.sha256(f"{self.subscription}/{instance_id}".encode()).hexdigest()[:32]
            prefix = "notify-disk/" if upgrade_warning else "notify-resize/" if resized else "notify/"
            context = prefix + marker
            if context in done:
                continue
            ip = ipaddress.IPv4Address(address)
            ensure(ip.is_global and re.fullmatch(r"[a-zA-Z0-9-]+", name))
            if not self.active():
                print("Email confirmation pending. Will retry.")
                return False
            # Check durable receipt access before publishing. Retry unsettled deliveries.
            self.receipts.save(context, "pending")
            message = oci.ons.models.MessageDetails(
                title=f"OCI instance ready - {name}",
                body=f"你的甲骨文云实例已启动。\n\n实例名称：{name}\n公网 IPv4：{ip}\n区域：新加坡西区\n状态：RUNNING\n")
            if upgrade_warning:
                message = oci.ons.models.MessageDetails(
                    title=f"OCI boot performance pending - {name}",
                    body=f"实例名称：{name}\n公网 IPv4：{ip}\n区域：新加坡西区\n"
                         "启动盘升至 120 VPU/GB 时未能确认结果。实例已保留，脚本会自动复查原盘。"
                         "同一实例的升档异常仅提醒一次。")
            if resized:
                message = oci.ons.models.MessageDetails(
                    title=f"OCI resize complete - {name} - 4 OCPUs / 24 GB",
                    body=f"实例 {name} 原地升配成功。\n公网 IPv4 为 {ip}\n区域为新加坡西区。\n"
                         "已核实原实例正在运行，配置为 4 OCPU、24 GB 内存，原启动盘已连接。\n"
                         "本实例的升配请求已停止，其他实例的创建任务独立运行。")
            reply = self.ons.publish_message(self.topic, message, message_type="RAW_TEXT")
            ensure(reply.data.message_id)
            self.receipts.save(context, "success")
            print("One instance notification accepted by OCI.")
        return True
