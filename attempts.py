"""Durable per-slot launch state. Only definitive capacity rejection or failed provisioning advances a slot."""
from dataclasses import dataclass
from hashlib import sha256
import json
import math
import re
import time

PLACEMENTS = (None, "FAULT-DOMAIN-1", "FAULT-DOMAIN-2", "FAULT-DOMAIN-3")
# One block per ten definitive outcomes, shifted to avoid sampling the same
# positions every fifth round. Neither timers nor ambiguous replies advance it.
PLACEMENT_ORDER = (0, 1, 0, 2, 0, 0, 0, 1, 0, 3)


def placement(generation):
    block, index = divmod(generation, len(PLACEMENT_ORDER))
    shift = block % 5   # Repeat after 50 generations, even across a runner change.
    return PLACEMENTS[PLACEMENT_ORDER[(index + shift) % len(PLACEMENT_ORDER)]]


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
    pinned: int | None = None
    # A monotonic read deadline, never part of a launch fingerprint.
    quota_due: float | None = None

    @property
    def domain(self):
        return PLACEMENTS[self.pinned] if self.pinned is not None else placement(self.generation)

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
            self.pinned = PLACEMENTS.index(self.domain)
            self.since = max(1, int(time.time()))
            self.signature = signature

    def rejected(self):
        self.generation += 1
        self.settled()

    def settled(self):
        self.since, self.signature, self.pinned = 0, "", None

    def encode(self):
        return (f"{self.generation}.{self.since}.{self.signature}.{self.pinned}"
                if self.since else str(self.generation))

    @classmethod
    def decode(cls, text):
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[1-9][0-9]{0,10}\.[0-9a-f]{16}(?:\.[0-3])?)?", text):
            raise UncertainLaunch("Invalid slot record")
        n, *rest = text.split(".")
        if not rest:
            return cls(int(n))
        # Pre-weighting journals implicitly used round robin. Preserve the exact
        # previous payload and token until the ambiguous operation is settled.
        pin = int(rest[2]) if len(rest) == 3 else int(n) % len(PLACEMENTS)
        return cls(int(n), int(rest[0]), rest[1], pin)


def fingerprint(details, retry):
    # Pin every field on an ambiguous replay. Persist only a short digest.
    return sha256((retry + json.dumps(details, sort_keys=True, default=str)).encode()).hexdigest()[:16]


class Journal:
    """Two receipts per live batch, on the same revision as acceptance receipts.

    Serialize writers via workflow concurrency. A runner killed between open and
    seal must never hand an unknown operation to a new token on another runner.
    """
    def __init__(self, receipts, names, history, *, append_slot=None):
        self.receipts = receipts
        self.names = tuple(names)
        if append_slot is not None:
            if not append_slot or append_slot in self.names or len(self.names) != 4:
                raise UncertainLaunch("Invalid slot extension")
            self.names += (append_slot,)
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
        if append_slot is not None:
            # Upgrade the four existing slots in their original order, once.
            # A later four-slot record after expansion must never reset slot 5.
            width = 4
            for seq in sorted(ends):
                size = len(ends[seq].split("_"))
                if size not in (4, 5) or size < width:
                    raise UncertainLaunch("Invalid slot count transition")
                width = size
            if len(encoded) == 4:
                encoded.append("0")
        if len(encoded) != len(self.names):
            raise UncertainLaunch("Slot count changed")
        self.slots = {name: Slot.decode(value) for name, value in zip(self.names, encoded)}
        self.prefix = PREFIX + str(self.seq)
        # A separate receipt preserves v2 tokens, even with five long pinned slots.
        prefix = f"quota/v1/{self.seq-1}/"
        timers = [key[len(prefix):] for key in history if key.startswith(prefix)]
        if timers:
            if (len(timers) != 1 or not ends or
                    len(timers[0].split("_")) != len(self.names) or
                    not re.fullmatch(r"[0-9]{1,14}(?:_[0-9]{1,14})*", timers[0])):
                raise UncertainLaunch("Invalid quota timers")
            now, wall = time.monotonic(), time.time()
            for name, value in zip(self.names, timers[0].split("_"), strict=True):
                if int(value):
                    self.slots[name].quota_due = now + max(0, int(value) / 1000 - wall)

    def begin(self):
        if not self.opened:
            self.receipts.save(self.prefix, "success")
            self.opened = True

    def seal(self):
        if self.opened and not self.inflight:
            values = "_".join(self.slots[k].encode() for k in self.names)
            deadlines = [self.slots[k].quota_due for k in self.names]
            if any(t is not None for t in deadlines):
                now, wall = time.monotonic(), time.time()
                timers = "_".join("0" if t is None else
                                  str(math.ceil(1000 * (wall + max(0, t - now))))
                                  for t in deadlines)
                self.receipts.save(f"quota/v1/{self.seq}/{timers}", "success")
            # Save the close last. A lost timer write must leave the journal open.
            self.receipts.save(self.prefix + "/" + values, "success")
            self.opened = False
