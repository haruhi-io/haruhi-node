"""Adaptive burn floor.

Faking requests (paying your own miner for jobs) is profitable while the burn
per work unit is below `block reward / honest work per block`: the faker's
share of the reward grows faster than what it burns. So the floor is set to
exactly that ratio, measured from the chain itself:

    floor(h) = ceil(reward(h) / median work units per block over the
                    BURN_FLOOR_WINDOW_BLOCKS blocks before h)

Faked work raises the median it is measured against, so at best it breaks
even. The median (not the mean) means one giant block can't drag the floor
down: a faker has to inflate more than half the window, paying full price
each time. Until the window is full, its empty slots count as the bootstrap
value, so the floor starts from a set point and moves only as real history
outweighs it.

The cost of this guarantee: together, users burn about one block reward per
block. Prices per token fall as real demand grows.

Blocks without jobs (docs/BLOCKS-WITHOUT-JOBS.md) are left out of the window:
it holds the last BURN_FLOOR_WINDOW_BLOCKS blocks that carried work. Counted
as 0, a quiet day would pull the median to 0 and the floor up to a whole
block reward per unit. The window also counts every block with work it has
seen (`work_height`, which the emission schedule and the bootstrap follow)
and their total work (`total_work`, what fork choice compares).
"""

from __future__ import annotations

from bisect import bisect_left, insort
from collections import deque
from typing import Any, Iterable


def block_work_units(block: dict[str, Any]) -> int:
    """Total work units in a block (0 for genesis or empty)."""
    return sum(int(e.get("work_units", 0)) for e in ((block.get("pouw") or {}).get("work") or []))


class WorkWindow:
    """Work units of the last `size` blocks, with an O(log n) median."""

    def __init__(self, size: int, blocks: Iterable[dict[str, Any]] = ()) -> None:
        self.size = max(1, int(size))
        self._order: deque[int] = deque()
        self._sorted: list[int] = []
        self.work_height = 0  # blocks with work pushed so far, all of them
        self.total_work = 0  # their work units, all of them
        for b in blocks:
            self.push_block(b)

    def push(self, units: int) -> None:
        units = max(0, int(units))
        self._order.append(units)
        insort(self._sorted, units)
        if len(self._order) > self.size:
            old = self._order.popleft()
            del self._sorted[bisect_left(self._sorted, old)]

    def push_block(self, block: dict[str, Any]) -> None:
        """Count a block. One without work (genesis, or a block that only
        carries transactions) changes nothing."""
        units = block_work_units(block) if int(block.get("height", 0)) >= 1 else 0
        if units <= 0:
            return
        self.work_height += 1
        self.total_work += units
        self.push(units)

    def __len__(self) -> int:
        return len(self._order)

    def median(self, bootstrap: int) -> int:
        """Lower median of the window, empty slots counted as `bootstrap`."""
        missing = self.size - len(self._sorted)
        rank = (self.size - 1) // 2
        below = bisect_left(self._sorted, bootstrap)  # filled values under the bootstrap
        if rank < below:
            return self._sorted[rank]
        if rank < below + missing:
            return bootstrap
        return self._sorted[rank - missing]

    def copy(self) -> "WorkWindow":
        w = WorkWindow(self.size)
        w._order = deque(self._order)
        w._sorted = list(self._sorted)
        w.work_height = self.work_height
        w.total_work = self.total_work
        return w


def floor_per_unit(reward_atoms: int, median_units: int) -> int:
    """ceil(reward / median), at least 1 atom."""
    return max(1, -(-int(reward_atoms) // max(1, int(median_units))))
