"""Per-batch counts by requested placement. No cloud calls or state writes."""
from collections import defaultdict
from dataclasses import dataclass
from functools import wraps
import os
from pathlib import Path

from attempts import PLACEMENTS


def ratio(n, total):
    return f"{n}/{total} ({n/total:.1%})" if total else "—"


@dataclass
class Counts:
    reports: int = 0
    positive: int = 0
    calls: int = 0
    accepted: int = 0
    replay: int = 0
    elapsed: float = 0
    inherited: int = 0
    ready: int = 0
    failed: int = 0
    terminated: int = 0


def best_effort(fn):
    """An instrumentation error must never interrupt a receipt or mask a 429."""
    @wraps(fn)
    def guarded(self, *args, **kwargs):
        if self.disabled:
            return
        try:
            return fn(self, *args, **kwargs)
        except Exception:
            self.disabled = True
            print("::warning::本批汇总不可用，请查看逐次请求日志。", flush=True)
    return guarded


class BatchStats:
    def __init__(self):
        self.disabled = False
        self.groups = defaultdict(Counts)
        self.cohort = {}
        self.seen = set()

    @best_effort
    def report(self, label, domain, available):
        row = self.groups[label, domain or "AUTO"]
        row.reports += 1
        row.positive += int(available > 0)

    @best_effort
    def submission(self, label, domain, elapsed, replay, accepted, name, generation):
        row = self.groups[label, domain or "AUTO"]
        row.calls += 1
        row.elapsed += elapsed
        row.replay += int(replay)
        if accepted:
            row.accepted += 1
            self.cohort[name, generation] = row

    @best_effort
    def observe(self, plan):
        # Only count new acceptances and unresolved carry-ins. Historical
        # failures and already-verified VMs never inflate this batch's totals.
        for spec, watch in plan.ledger.watches.items():
            pending = watch.pending
            if pending and not watch.ready:
                key = spec.name, pending.generation
                if key not in self.cohort:
                    fd = pending.placement
                    label = "LEGACY" if fd is None else (PLACEMENTS[fd] or "AUTO")
                    row = self.groups[plan.group(spec.shape), label]
                    row.inherited += 1
                    self.cohort[key] = row
            for record in watch.failed | ({pending} if pending else set()):
                key = spec.name, record.generation
                row = self.cohort.get(key)
                if row is None:
                    continue
                for event, observed in (
                    ("ready", watch.ready and record == pending),
                    ("failed", record in watch.failed),
                    ("terminated", record.instance in (plan.tombstones or {})),
                ):
                    if observed and (key, event) not in self.seen:
                        self.seen.add((key, event))
                        setattr(row, event, getattr(row, event) + 1)

    @best_effort
    def publish(self, final=False):
        if not self.groups:
            return
        lines = ["### 本批按请求故障域统计", "",
                 "| 规格 | 请求位置 | 有余量/正式报告 | 受理/提交 | 原令牌复核 | 上批待核验 | 启动/受理池 | 创建失败/受理池 | 终止/受理池 | 平均提交耗时 ms |",
                 "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for (label, domain), row in sorted(self.groups.items()):
            cohort = row.accepted + row.inherited
            mean = f"{row.elapsed / row.calls:.1f}" if row.calls else "—"
            lines.append(f"| {label} | {domain} | {ratio(row.positive, row.reports)} | "
                         f"{ratio(row.accepted, row.calls)} | {row.replay} | {row.inherited} | "
                         f"{ratio(row.ready, cohort)} | {ratio(row.failed, cohort)} | "
                         f"{ratio(row.terminated, cohort)} | {mean} |")
        lines += ["", "AUTO 表示由 OCI 选域。直提及只读对照不计入正式报告。受理池含本批受理与上批待核验。"
                  "启动需通过完整验证，创建失败须由工作请求证实，终止按匹配的 TERMINATED 记录统计，后两项可重叠。", ""]
        text = "\n".join(lines)
        print(text, flush=True)
        path = os.getenv("GITHUB_STEP_SUMMARY")
        if final and path:
            try:
                with Path(path).open("a", encoding="utf-8") as out:
                    out.write(text)
            except OSError:
                print("Step summary unavailable. See the job log.")
