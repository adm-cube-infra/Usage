"""Metric IDs, interval arithmetic and the persistable base aggregates."""
from dataclasses import dataclass
from enum import IntEnum, IntFlag
from math import lcm

SECOND = 1_000_000
GIB = 1 << 30


class Metric(IntEnum):
    CPU = 1
    RAM_WITH_FILE_CACHE = 2
    GPU_BUSY = 3
    VRAM = 4
    GPU_SM = 5
    GPU_INFERRED = 6
    GPU_OCCUPIED = 7
    GPU_KNOWN = 8
    GPU_PRESENT_KNOWN = 9
    HOST_CPU = 10
    HOST_RAM = 11
    RAM_WITH_RECLAIMABLE_SLAB = 12
    CRON_RAM = 13
    RAM = 14
    GPU_SM_COMBINED = 15


class Flag(IntFlag):
    ESTIMATED = 1
    UNSUPPORTED = 2
    UNATTRIBUTED = 4
    FAILED = 8
    RESET = 16
    GAP = 32
    CLOCK = 64
    PARTIAL = 128
    INFERRED = 256
    IDENTITY = 512
    RAM_LEGACY = 1024
    IDLE_ESTIMATE = 2048


@dataclass(slots=True)
class Aggregate:
    integral: int | None = None
    valid_us: int = 0
    low: int | None = None
    high: int | None = None
    observations: int = 0
    flags: int = 0

    def add(self, value, duration_us, flags=0, integral=None):
        self.observations += 1
        self.flags |= flags
        if value is None or duration_us <= 0:
            return
        self.valid_us += duration_us
        total = value * duration_us if integral is None else integral
        self.integral = (self.integral or 0) + total
        self.low = value if self.low is None else min(self.low, value)
        self.high = value if self.high is None else max(self.high, value)

    def fields(self):
        return (self.integral, self.valid_us, self.low, self.high,
                self.observations, int(self.flags))


def slices(start, stop, period):
    while start < stop:
        bucket = start // period * period
        end = min(stop, bucket + period)
        yield bucket, start, end
        start = end


def distribute(total, start, stop, left, right):
    """Split an integer counter delta with exact conservation across cuts."""
    length = stop - start
    return total * (right - start) // length - total * (left - start) // length


def union_duration(intervals, start, stop, measure=None):
    total = 0
    frontier = start
    for left, right in sorted(intervals):
        left, right = max(start, left), min(stop, right)
        left = max(left, frontier)
        if right > left:
            total += right - left if measure is None else measure(left, right)
            frontier = right
    return total


@dataclass(frozen=True, slots=True)
class WindowSchedule:
    """A new bucket width takes effect on a common old/new UTC boundary."""
    before: int
    after: int
    switch: int = 0

    @classmethod
    def setup(cls, requested, now, saved=None):
        if not saved:
            return cls(requested, requested)
        previous = cls(*saved)
        if requested == previous.after:
            return previous
        current = previous.width(now)
        common = lcm(current, requested)
        boundary = ((now + common - 1) // common) * common
        return cls(current, requested, boundary)

    def width(self, timestamp):
        return self.before if timestamp < self.switch else self.after

    def bucket(self, timestamp):
        width = self.width(timestamp)
        return timestamp // width * width, width

    def portions(self, start, stop):
        if start < self.switch:
            for bucket, left, right in slices(start, min(stop, self.switch), self.before):
                yield bucket, self.before, left, right
        for bucket, left, right in slices(max(start, self.switch), stop, self.after):
            yield bucket, self.after, left, right

    def fields(self):
        return (self.before, self.after, self.switch)
