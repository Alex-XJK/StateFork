import random
from typing import Optional
from abc import ABC, abstractmethod
from dataclasses import dataclass

@dataclass
class DecisionContext:
    cumulative_exec_time: float
    # Resident memory (MB) of the branch's process tree; filled only for a
    # decider with ``uses_resident_memory`` on a backend that can measure it.
    resident_memory_mb: Optional[float] = None
    # Memory (MB) written since the branch's last restore or dump (soft-dirty
    # anonymous pages of its process tree); filled only for a decider with
    # ``uses_dirty_memory`` on a backend that can measure it.
    dirty_memory_mb: Optional[float] = None


class Decider(ABC):
    """
    Strategy interface that decides whether to take
    a physical snapshot or create a virtual one.
    """

    # Ask the manager to measure the branch's resident memory before deciding.
    uses_resident_memory: bool = False
    # Ask the manager to measure the branch's dirty memory before deciding.
    uses_dirty_memory: bool = False

    @abstractmethod
    def decide(self, context: DecisionContext) -> bool:
        """
        Return True  -> take physical snapshot
        Return False -> create virtual snapshot
        """
        pass

    def observe_physical_snapshot(self, elapsed: float) -> None:
        """Called with the wall time of every physical snapshot (default: ignored)."""

    def should_promote(self, context: DecisionContext) -> bool:
        """After a restore replayed a virtual snapshot, make it physical?

        ``context.cumulative_exec_time`` is the time the replay took. Promoting
        costs one physical snapshot now and saves that replay on every later
        restore of the same snapshot (default: never promote).
        """
        return False


class RandomDecider(Decider):
    """
    Simple implementation: randomly returns True or False.
    """

    def decide(self, context: DecisionContext) -> bool:
        return random.choice([True, False])

class AlwaysTrueDecider(Decider):
    """
    Simple implementation: always create physical snapshot
    """

    def decide(self, context: DecisionContext) -> bool:
        return True

class AlwaysFalseDecider(Decider):
    """
    Simple implementation: always create virtual snapshot
    """

    def decide(self, context: DecisionContext) -> bool:
        return False

class ThresholdDecider(Decider):
    DEFAULT_THRESHOLD = 5.0  # seconds

    def __init__(self, threshold: float | None = None):
        self.threshold = threshold if threshold is not None else self.DEFAULT_THRESHOLD

    def decide(self, context: DecisionContext) -> bool:
        return context.cumulative_exec_time >= self.threshold


class CostAwareDecider(Decider):
    """Physical when re-running the commands would cost more than a checkpoint.

    The checkpoint cost is measured: the mean wall time of the physical
    snapshots on this manager so far (``initial_cost`` until the first one is
    observed), or an exponential moving average with weight ``alpha`` when
    ``alpha`` is given. A snapshot is physical once the command time since
    the last physical snapshot reaches ``ratio`` times that cost. With
    ``promote`` a virtual snapshot whose replay took at least the same amount
    is turned into a physical one right after a restore replays it, so later
    restores of it do not replay again.
    """

    def __init__(self, ratio: float = 1.0, initial_cost: float = 0.5,
                 alpha: Optional[float] = None, promote: bool = True):
        self.ratio = ratio
        self.cost = initial_cost
        self.alpha = alpha
        self.promote = promote
        self._observed = 0

    @property
    def threshold(self) -> float:
        return self.ratio * self.cost

    def decide(self, context: DecisionContext) -> bool:
        return context.cumulative_exec_time >= self.threshold

    def observe_physical_snapshot(self, elapsed: float) -> None:
        self._observed += 1
        if self._observed == 1:
            self.cost = elapsed  # the first measurement replaces the guess
        elif self.alpha is None:
            self.cost += (elapsed - self.cost) / self._observed  # running mean
        else:
            self.cost = (1 - self.alpha) * self.cost + self.alpha * elapsed

    def should_promote(self, context: DecisionContext) -> bool:
        return self.promote and context.cumulative_exec_time >= self.threshold


class SmartCheckpointDecider(Decider):
    """Physical when re-running the commands would cost more than a checkpoint,
    with the checkpoint cost predicted from memory (the ATC '26 policy).

    The cost of a physical checkpoint is predicted from the resident memory
    ``m`` (MB) of the branch's process tree by a linear model calibrated on the
    backend, ``alpha * m + beta`` seconds. The snapshot is physical when that
    prediction is no larger than the command time since the last physical
    snapshot (the replay a virtual snapshot would need), and virtual otherwise.
    Without a memory reading it takes a physical snapshot.
    """

    uses_resident_memory = True

    def __init__(self, alpha: float, beta: float):
        self.alpha = alpha
        self.beta = beta

    def predicted_cost(self, resident_memory_mb: float) -> float:
        return self.alpha * resident_memory_mb + self.beta

    def decide(self, context: DecisionContext) -> bool:
        if context.resident_memory_mb is None:
            return True
        return self.predicted_cost(context.resident_memory_mb) <= context.cumulative_exec_time


class DirtyMemoryDecider(SmartCheckpointDecider):
    """SmartCheckpointDecider with the cost predicted from dirty memory.

    Same rule, but ``m`` is the memory the branch's process tree wrote since
    its last restore or dump (soft-dirty anonymous pages), which is what an
    incremental dump writes, instead of all its resident memory.
    """

    uses_resident_memory = False
    uses_dirty_memory = True

    def decide(self, context: DecisionContext) -> bool:
        if context.dirty_memory_mb is None:
            return True
        return self.predicted_cost(context.dirty_memory_mb) <= context.cumulative_exec_time
