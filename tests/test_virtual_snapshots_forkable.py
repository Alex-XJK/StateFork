"""Smart Decider on a forkable manager used linearly: virtual snapshots,
replay on restore, promotion, and the cost-aware decider."""
from __future__ import annotations

import unittest
from typing import Optional

from test_forkable_env_manager import MemoryForkableManager

from decider import (
    AlwaysFalseDecider,
    CostAwareDecider,
    DecisionContext,
    DirtyMemoryDecider,
    SmartCheckpointDecider,
)


class VirtualMemoryManager(MemoryForkableManager):
    supports_virtual_snapshots = True

    def __init__(self, decider=None, promotable: bool = True) -> None:
        super().__init__(decider=decider)
        self.exec_delay = 0.0
        self.promotable = promotable
        self.executed: list[tuple[str, str]] = []

    def _core_exec(self, command, timeout, branch_id):
        self.executed.append((branch_id, command))
        return 0, branch_id, ""

    def _core_promote_snapshot(self, branch_id: str, snapshot_id: str) -> bool:
        if not self.promotable:
            return False
        self._register_snapshot_resource(snapshot_id, snapshot_id)
        return True


class PromoteAlways(AlwaysFalseDecider):
    def should_promote(self, context: DecisionContext) -> bool:
        return True


class VirtualSnapshotForkableTest(unittest.TestCase):
    def test_restore_of_virtual_snapshot_replays_on_the_new_branch(self) -> None:
        m = VirtualMemoryManager(decider=AlwaysFalseDecider())
        m.exec_command("a")
        m.exec_command("b")
        v = m.snapshot()
        self.assertTrue(m.snapshot_graph[v].is_virtual)
        m.exec_command("c")
        m.executed.clear()

        self.assertTrue(m.restore(v))
        branch = m.current_branch_id
        self.assertNotEqual(branch, "main")
        self.assertEqual(m.executed, [(branch, "a"), (branch, "b")])
        self.assertEqual(m.current_snapshot_id, v)

    def test_promotion_makes_later_restores_skip_replay(self) -> None:
        m = VirtualMemoryManager(decider=PromoteAlways())
        m.exec_command("a")
        v = m.snapshot()
        m.exec_command("b")
        child = m.snapshot()

        self.assertTrue(m.restore(v))
        self.assertFalse(m.snapshot_graph[v].is_virtual)
        self.assertIn(v, m.snapshots)
        self.assertEqual(m.snapshot_graph[child].parent_id, v)

        m.executed.clear()
        self.assertTrue(m.restore(child))
        # Only the child's own command: the chain now stops at promoted v.
        self.assertEqual([c for _, c in m.executed], ["b"])

    def test_unsupported_promotion_keeps_the_snapshot_virtual(self) -> None:
        m = VirtualMemoryManager(decider=PromoteAlways(), promotable=False)
        m.exec_command("a")
        v = m.snapshot()
        self.assertTrue(m.restore(v))
        self.assertTrue(m.snapshot_graph[v].is_virtual)

    def test_fork_still_refuses_a_virtual_snapshot(self) -> None:
        m = VirtualMemoryManager(decider=AlwaysFalseDecider())
        v = m.snapshot()
        self.assertEqual(m.fork(v), [])


class CostAwareDeciderTest(unittest.TestCase):
    def test_threshold_follows_measured_checkpoint_cost(self) -> None:
        d = CostAwareDecider(ratio=1.0, initial_cost=0.5, alpha=0.5)
        self.assertFalse(d.decide(DecisionContext(0.4)))
        self.assertTrue(d.decide(DecisionContext(0.5)))
        d.observe_physical_snapshot(0.2)  # first observation replaces the guess
        self.assertAlmostEqual(d.threshold, 0.2)
        d.observe_physical_snapshot(0.4)
        self.assertAlmostEqual(d.threshold, 0.3)
        self.assertTrue(d.should_promote(DecisionContext(0.31)))
        self.assertFalse(d.should_promote(DecisionContext(0.29)))
        self.assertFalse(CostAwareDecider(promote=False).should_promote(DecisionContext(9)))

    def test_default_cost_is_the_mean_of_measured_snapshots(self) -> None:
        d = CostAwareDecider(initial_cost=9.0)
        for elapsed in (0.2, 0.4, 0.6):
            d.observe_physical_snapshot(elapsed)
        self.assertAlmostEqual(d.threshold, 0.4)

    def test_manager_reports_physical_snapshot_cost(self) -> None:
        d = CostAwareDecider(initial_cost=100.0)
        m = VirtualMemoryManager(decider=d)
        m.snapshot_branch("main")  # forced physical; the memory backend reports 0.01 s
        self.assertAlmostEqual(d.cost, 0.01)

    def test_unpromoted_virtual_restore_keeps_the_replay_time(self) -> None:
        m = VirtualMemoryManager(decider=AlwaysFalseDecider())
        m.exec_command("a")
        v = m.snapshot()
        m.restore(v)
        state = m._get_branch_state()
        self.assertGreaterEqual(state.cumulative_exec_time, 0.0)
        self.assertEqual(state.command_log, [])


class MemoryReportingManager(VirtualMemoryManager):
    def __init__(self, decider=None, memory_mb=None) -> None:
        super().__init__(decider=decider)
        self.memory_mb = memory_mb
        self.memory_reads = 0

    def _resident_memory_mb(self, branch_id: str):
        self.memory_reads += 1
        return self.memory_mb


class SmartCheckpointDeciderTest(unittest.TestCase):
    def test_rule_compares_predicted_cost_with_replay_time(self) -> None:
        d = SmartCheckpointDecider(alpha=0.001, beta=0.1)  # 100 MB -> 0.2 s
        self.assertFalse(d.decide(DecisionContext(0.19, resident_memory_mb=100)))
        self.assertTrue(d.decide(DecisionContext(0.2, resident_memory_mb=100)))
        self.assertTrue(d.decide(DecisionContext(0.0, resident_memory_mb=None)))

    def test_manager_passes_memory_only_when_the_decider_asks(self) -> None:
        m = MemoryReportingManager(decider=SmartCheckpointDecider(0.001, 0.1), memory_mb=100)
        v = m.snapshot()  # no commands yet: replay 0 s < 0.2 s
        self.assertTrue(m.snapshot_graph[v].is_virtual)
        self.assertEqual(m.memory_reads, 1)

        other = MemoryReportingManager(decider=AlwaysFalseDecider(), memory_mb=100)
        other.snapshot()
        self.assertEqual(other.memory_reads, 0)

    def test_no_memory_reading_means_physical(self) -> None:
        m = MemoryReportingManager(decider=SmartCheckpointDecider(0.001, 0.1), memory_mb=None)
        s = m.snapshot()
        self.assertFalse(m.snapshot_graph[s].is_virtual)


class DirtyReportingManager(MemoryReportingManager):
    def __init__(self, decider=None, dirty_mb=None) -> None:
        super().__init__(decider=decider, memory_mb=10_000)
        self.dirty_mb = dirty_mb
        self.dirty_reads = 0

    def _dirty_memory_mb(self, branch_id: str):
        self.dirty_reads += 1
        return self.dirty_mb


class DirtyMemoryDeciderTest(unittest.TestCase):
    def test_rule_uses_dirty_memory(self) -> None:
        d = DirtyMemoryDecider(alpha=0.001, beta=0.1)  # 100 MB dirty -> 0.2 s
        self.assertFalse(d.decide(DecisionContext(0.19, resident_memory_mb=0, dirty_memory_mb=100)))
        self.assertTrue(d.decide(DecisionContext(0.2, resident_memory_mb=10_000, dirty_memory_mb=100)))
        self.assertTrue(d.decide(DecisionContext(0.0, dirty_memory_mb=None)))

    def test_manager_reads_dirty_not_resident_memory(self) -> None:
        m = DirtyReportingManager(decider=DirtyMemoryDecider(0.001, 0.1), dirty_mb=100)
        v = m.snapshot()
        self.assertTrue(m.snapshot_graph[v].is_virtual)
        self.assertEqual((m.dirty_reads, m.memory_reads), (1, 0))

        other = DirtyReportingManager(decider=SmartCheckpointDecider(0.001, 0.1), dirty_mb=100)
        other.snapshot()
        self.assertEqual(other.dirty_reads, 0)


if __name__ == "__main__":
    unittest.main()
