import random
from typing import Optional
from abc import ABC, abstractmethod
from dataclasses import dataclass

@dataclass
class DecisionContext:
    cumulative_exec_time: float


class Decider(ABC):
    """
    Strategy interface that decides whether to take
    a physical snapshot or create a virtual one.
    """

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
