"""Small, non-secret control records on the deployment's existing receipt revision."""
import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

TRIAL_SECONDS = 3600
PROBE_SPACING = 900
MAX_PROBES = 4
PREFIX = "poll/v1/"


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
        self.start = None
        self.probes = {}
        self.finished = {}
        self.paused = False
        self.level = self.until = 0
        for marker in history:
            if not marker.startswith(PREFIX):
                continue
            record = marker[len(PREFIX):].split("/")
            match record:
                case ["start", ts]:
                    self.start = min(self.start or int(ts), int(ts))
                case ["reserve", n, shape] if shape in ("arm", "amd"):
                    self.probes[int(n)] = shape
                case ["done", n, ts]:
                    self.finished[int(n)] = max(int(ts), self.finished.get(int(n), 0))
                case ["pause"]:
                    self.paused = True
                case ["limit", until, level]:
                    if int(until) > self.until:
                        self.until, self.level = int(until), int(level)
                case ["recovered", _]:
                    pass
                case _:
                    raise ValueError("Invalid polling history")
        if PREFIX + f"recovered/{self.until}" in history:
            self.level = self.until = 0
        # A crash or uncertain outcome after a reservation ends this one-off trial.
        if self.probes.keys() != self.finished.keys() or set(self.probes) != set(range(1, len(self.probes)+1)):
            self.paused = True

    def record(self, value):
        if not self.live:
            raise RuntimeError("Read-only control record")
        self.receipts.save(PREFIX + value, "success")

    def begin(self):
        if self.live and self.start is None and not self.paused:
            ts = int(time.time())
            self.record(f"start/{ts}")
            self.start = ts
            print("缺货验证开始 · 仅首小时 · 最多 4 次 · 至少间隔 15 分钟")

    def eligible(self):
        now = time.time()
        return (self.live and not self.paused and self.start is not None
                and self.start <= now < self.start + TRIAL_SECONDS
                and len(self.probes) < MAX_PROBES and self.probes.keys() == self.finished.keys()
                and now >= self.until and (not self.finished or
                     now >= max(self.finished.values()) + PROBE_SPACING))

    def reserve(self, candidates):
        if not candidates or not self.eligible():
            return None
        n = len(self.probes) + 1
        preferred = "amd" if self.probes.get(n-1) == "arm" else "arm"
        shape = preferred if preferred in candidates else next(iter(candidates))
        self.record(f"reserve/{n}/{shape}")
        self.probes[n] = shape
        if time.time() >= self.start + TRIAL_SECONDS:
            self.paused = True
            return None
        return candidates[shape]

    def finish(self):
        n = len(self.probes)
        # Count spacing from a confirmed outcome, not from the initial query.
        timestamp = math.ceil(time.time())
        self.record(f"done/{n}/{timestamp}")
        self.finished[n] = timestamp

    def pause(self):
        if self.live and not self.paused and len(self.probes) < MAX_PROBES:
            self.paused = True
            self.record("pause")
            print("::warning::缺货验证已暂停，后续仅按正式库存报告创建。")

    def cooling(self):
        return max(0, math.ceil(self.until - time.time()))

    def throttle(self, headers):
        now = time.time()
        level = min(self.level + 1, 5)
        delay = max(300 * 2 ** (level-1), retry_after(headers, now))
        until = math.ceil(now) + delay
        self.record(f"limit/{until}/{level}")
        self.level, self.until = level, until
        self.pause()
        print(f"::warning::OCI 429 · 全部请求退避 {delay} 秒 · 第 {level} 级", flush=True)

    def recovered(self):
        if self.live and self.level and not self.cooling():
            self.record(f"recovered/{self.until}")
            self.level = self.until = 0
            print("OCI 完整检查恢复正常，已重置退避。")
