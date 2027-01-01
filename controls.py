"""Small, non-secret control records on the deployment's existing receipt revision."""
import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

PREFIX = "poll/v1/"
# Completed rounds at each interval, then observe normal traffic before
# clearing the escalation level. Persisted limits survive runner handoffs.
RECOVERY_STAGES = ((3, (16, 20)), (3, (8, 10)), (4, (5, 6)))
RECOVERY_PASSES = sum(count for count, _ in RECOVERY_STAGES) + 20


def retry_after(headers, now):
    """Accept a delay in seconds or an HTTP date. Never print service headers."""
    value = next((str(v).strip() for k, v in (headers or {}).items()
                  if k.lower() == "retry-after"), "")
    if not value:
        return 0
    if value.isascii() and value.isdigit():
        return int(value)
    try:
        stamp = parsedate_to_datetime(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return max(0, math.ceil(stamp.timestamp() - now))
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


class Controls:
    """Single writer under workflow concurrency. A failed read never arms a launch."""
    def __init__(self, receipts, history, live):
        self.receipts = receipts
        self.live = live
        self.level = self.until = 0
        self.clean_passes = 0
        for marker in history:
            if not marker.startswith(PREFIX):
                continue
            match marker[len(PREFIX):].split("/"):
                case ["limit", until, level]:
                    if int(until) > self.until:
                        self.level, self.until = int(level), int(until)
                case ["start", _] | ["reserve", _, _] | ["done", _, _] | ["pause"] | ["recovered", _]:
                    # v1's four-probe trial is retired. Retain throttle history.
                    pass
                case _:
                    raise ValueError("Invalid polling history")
        if PREFIX + f"recovered/{self.until}" in history:
            self.level = self.until = 0

    def record(self, value):
        if not self.live:
            raise RuntimeError("Read-only control record")
        self.receipts.save(PREFIX + value, "success")

    def cooling(self):
        return max(0, math.ceil(self.until - time.time()))

    def throttle(self, headers):
        now = time.time()
        level = min(self.level + 1, 5)
        delay = max(300 * 2 ** (level-1), retry_after(headers, now))
        until = math.ceil(now) + delay
        self.record(f"limit/{until}/{level}")
        self.level, self.until = level, until
        self.clean_passes = 0
        print(f"::warning::OCI 429 · 全部请求退避 {delay} 秒 · 第 {level} 级", flush=True)

    def recovery_window(self):
        if self.level:
            remaining = self.clean_passes
            for count, window in RECOVERY_STAGES:
                if remaining < count:
                    return window
                remaining -= count
        return None

    def recovered(self):
        # A fresh runner inherits the limit marker and starts this probation
        # again. Only clear the durable marker after sustained recovery.
        if self.live and self.level and not self.cooling():
            self.clean_passes += 1
            if self.clean_passes < RECOVERY_PASSES:
                print(f"OCI 恢复观察 · 已完成 {self.clean_passes}/{RECOVERY_PASSES} 轮")
                return
            self.record(f"recovered/{self.until}")
            self.level = self.until = self.clean_passes = 0
            print("OCI 恢复观察结束，已清除退避等级。")
