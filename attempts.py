"""Durable per-slot launch state. Only definitive capacity rejection or failed provisioning advances a slot."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import time

PLACEMENTS = (None, "FAULT-DOMAIN-1", "FAULT-DOMAIN-2", "FAULT-DOMAIN-3")
# OCI retry tokens last up to 24h. Leave a margin for time skew and request duration.
REPLAY_SECONDS = 23 * 3600
PREFIX = "attempt/v2/"


class UncertainLaunch(RuntimeError):
    """Launch history cannot be reconciled automatically."""


@dataclass
class Slot:
    generation: int = 0
    since: int = 0
    signature: str = ""

    @property
    def domain(self):
        return PLACEMENTS[self.generation % len(PLACEMENTS)]

    def token(self, original):
        # The initial auto-placement attempt preserves the previous release's token.
        if not self.generation:
            return original
        return sha256(f"{original}/v2/{self.generation}".encode()).hexdigest()

    def plan(self, signature):
        if self.since and (self.signature != signature or
                           not 0 <= time.time() - self.since < REPLAY_SECONDS):
            raise UncertainLaunch("Unsettled request changed or too old. Review OCI inventory.")
        if not self.since:
            self.since = max(1, int(time.time()))
            self.signature = signature

    def rejected(self):
        self.generation += 1
        self.settled()

    def settled(self):
        self.since, self.signature = 0, ""

    def encode(self):
        return (f"{self.generation}.{self.since}.{self.signature}"
                if self.since else str(self.generation))

    @classmethod
    def decode(cls, text):
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[1-9][0-9]{0,10}\.[0-9a-f]{16})?", text):
            raise UncertainLaunch("Invalid slot record")
        n, *rest = text.split(".")
        return cls(int(n), int(rest[0]), rest[1]) if rest else cls(int(n))


def fingerprint(details, retry):
    # Pin every field on an ambiguous replay. Persist only a short digest.
    return sha256((retry + json.dumps(details, sort_keys=True, default=str)).encode()).hexdigest()[:16]


class Journal:
    """Two receipts per live batch, on the same revision as acceptance receipts.

    Serialize writers via workflow concurrency. A runner killed between open and
    seal must never hand an unknown operation to a new token on another runner.
    """
    def __init__(self, receipts, names, history):
        self.receipts = receipts
        self.names = tuple(names)
        self.opened = False
        self.inflight = False
        starts, ends = set(), {}
        for entry in history:
            if not entry.startswith(PREFIX):
                continue
            fields = entry[len(PREFIX):].split("/")
            if len(fields) not in (1, 2) or not fields[0].isdigit():
                raise UncertainLaunch("Invalid journal record")
            seq = int(fields[0])
            if len(fields) == 1:
                starts.add(seq)
            else:
                if seq in ends:
                    raise UncertainLaunch("Conflicting journal records")
                ends[seq] = fields[1]
        if starts != set(ends) or (starts and (min(starts) != 1 or max(starts) != len(starts))):
            raise UncertainLaunch("Incomplete batch journal. Check OCI before continuing.")
        self.seq = len(starts) + 1
        encoded = ends[self.seq-1].split("_") if ends else ["0"] * len(self.names)
        if len(encoded) != len(self.names):
            raise UncertainLaunch("Slot count changed")
        self.slots = {name: Slot.decode(value) for name, value in zip(self.names, encoded)}
        self.prefix = PREFIX + str(self.seq)

    def begin(self):
        if not self.opened:
            self.receipts.save(self.prefix, "success")
            self.opened = True

    def seal(self):
        if self.opened and not self.inflight:
            values = "_".join(self.slots[k].encode() for k in self.names)
            self.receipts.save(self.prefix + "/" + values, "success")
            self.opened = False
