from __future__ import annotations

import gc
import json
import os
import stat
import subprocess
import tempfile
import types
import unittest
from typing import List, Optional
from unittest import mock

import controller
from controller import waypoint_env_manager as wem
from controller.base_env_manager import EnvironmentManager, PathBlame, SnapshotDiff, SnapshotNode
from controller.waypoint_env_manager import WaypointAttachManager, WaypointBuildManager

DIFF = {
    "from": "c1",
    "to": "c2",
    "filesystem": {"target_dir": "/app", "records": [
        {"path": "/app/a.py", "change_type": "modified", "file_type": "regular"},
        {"path": "/app/new", "change_type": "added", "file_type": "symlink"},
        {"path": "/app/out", "change_type": "added", "file_type": "directory"},
        {"path": "/app/run.sh", "change_type": "metadata", "file_type": "regular"},
        {"path": "/app/cfg", "change_type": "modified", "file_type": "modified",
         "from_file_type": "regular", "to_file_type": "symlink"},
    ]},
    "processes": [
        {"pid": 12, "change_type": "modified", "process": {"pid": 12, "ppid": 1, "comm": "srv"},
         "changes": [{"field": "comm", "from": "a", "to": "srv"}]},
        {"pid": 13, "change_type": "deleted"},
    ],
    "shell": {"records": [
        {"kind": "cwd", "from": "/app", "to": "/tmp"},
        {"kind": "tty", "name": "echo", "from": False, "to": True},
    ]},
}
BLAME = {
    "target_path": "/app/a.py",
    "target_checkpoint_id": "c2",
    "blamed_checkpoints": [
        {"checkpoint_id": "c1", "change_type": "added", "line_by_line_diff": ["+x"]},
        {"checkpoint_id": "c2", "change_type": "modified", "line_by_line_diff": ["--- c1", "+++ c2", "-x", "+y"]},
    ],
}


class FakeWaypoint:
    """Stands in for `_run_waypoint`: answers each command and records the calls."""

    def __init__(self, forks: Optional[List[dict]] = None) -> None:
        self.calls: List[tuple[list, dict]] = []
        self.listing = {
            "checkpoints": [{"id": "c1", "parent_id": ""}, {"id": "c2", "parent_id": "c1"}],
            "forks": forks or [],
        }
        self.fail = set()

    def commands(self) -> List[str]:
        return [args[0] for args, _ in self.calls]

    def __call__(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        command = args[0]
        rc, out = 0, ""
        if command in self.fail:
            rc, out = 1, f"Error: {command} failed"
        elif command == "list":
            out = json.dumps(self.listing)
        elif command == "fork":
            out = f"{args[-1] if '--id' in args else 'f1'} pid=7 socket=/s duration=5ms\n"
        elif command == "diff":
            out = json.dumps(DIFF)
        elif command == "blame":
            out = json.dumps(BLAME)
        if kwargs.get("check") and rc != 0:
            raise subprocess.CalledProcessError(rc, ["waypoint", *args], output=out, stderr="")
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="")


class WaypointTestCase(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(wem, "_assert_supports_forking", lambda: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def attach(self, fake: FakeWaypoint, **kwargs) -> WaypointAttachManager:
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            manager = WaypointAttachManager("sess", **kwargs)
        # Tests end without cleanup(); keep __del__ from issuing one later.
        self.addCleanup(setattr, manager, "is_cleaned_up", True)
        return manager


class AttachWithoutSnapshotTests(WaypointTestCase):
    def test_kept_session_attach_takes_no_snapshot(self):
        fake = FakeWaypoint(forks=[])
        manager = self.attach(fake, snapshot_on_attach=False)

        self.assertEqual(fake.commands(), ["list", "list"])
        self.assertEqual(sorted(manager.list_snapshots()), ["c1", "c2"])

    def test_current_branch_verbs_fail_cleanly_without_live_main(self):
        fake = FakeWaypoint(forks=[])
        manager = self.attach(fake, snapshot_on_attach=False)

        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            self.assertIsNone(manager.snapshot())
            rc, _, err = manager.exec_command("true")
        self.assertEqual(rc, -1)
        self.assertIn("no longer active", err)
        self.assertNotIn("snapshot", fake.commands())
        self.assertNotIn("exec", fake.commands())

    def test_kept_session_can_be_forked_and_queried(self):
        fake = FakeWaypoint(forks=[])
        manager = self.attach(fake, snapshot_on_attach=False)

        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            [branch] = manager.fork("c2")
            diff = manager.diff_snapshots("c1", "c2")
            ok = manager.discard_branch(branch.id)
        self.assertEqual(branch.base_snapshot_id, "c2")
        self.assertIsNotNone(diff)
        self.assertTrue(ok)

    def test_restore_makes_a_fresh_branch_current(self):
        fake = FakeWaypoint(forks=[])
        manager = self.attach(fake, snapshot_on_attach=False)
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            self.assertTrue(manager.restore("c2"))
            rc, _, _ = manager.exec_command("true")
        self.assertEqual(manager.current_branch_id, "f1")
        self.assertEqual(rc, 0)

    def test_live_main_stays_usable(self):
        fake = FakeWaypoint(forks=[{"id": "main", "base_checkpoint_id": "c2", "status": "running"}])
        manager = self.attach(fake, snapshot_on_attach=False)

        self.assertEqual(manager.current_snapshot_id, "c2")
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            rc, _, _ = manager.exec_command("true")
        self.assertEqual(rc, 0)

    def test_default_attach_still_snapshots(self):
        fake = FakeWaypoint(forks=[{"id": "main", "base_checkpoint_id": "c2", "status": "running"}])
        manager = self.attach(fake)

        self.assertIn("snapshot", fake.commands())
        self.assertEqual(len(manager.list_snapshots()), 3)


class OwnershipTests(WaypointTestCase):
    def collect(self, fake: FakeWaypoint, **kwargs) -> None:
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            manager = WaypointAttachManager("sess", snapshot_on_attach=False, **kwargs)
            del manager
            gc.collect()

    def test_garbage_collection_leaves_an_attached_session(self):
        fake = FakeWaypoint()
        self.collect(fake)
        self.assertNotIn("cleanup", fake.commands())

    def test_garbage_collection_cleans_up_an_owned_session(self):
        fake = FakeWaypoint()
        self.collect(fake, owns_session=True)
        self.assertIn("cleanup", fake.commands())

    def test_explicit_cleanup_still_tears_down_an_attached_session(self):
        fake = FakeWaypoint()
        manager = self.attach(fake, snapshot_on_attach=False)
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            self.assertTrue(manager.cleanup())
        self.assertEqual(fake.calls[-1][0], ["cleanup", "sess"])

    def test_build_manager_owns_its_session(self):
        fake = FakeWaypoint(forks=[{"id": "main", "base_checkpoint_id": "", "status": "running"}])

        def run(args, **kwargs):
            if args[0] == "build":
                fake.calls.append((list(args), kwargs))
                return types.SimpleNamespace(returncode=0, stdout="sess,/tmp/wp/sess/work,img\n", stderr="")
            return fake(args, **kwargs)

        with mock.patch.object(wem, "_run_waypoint", side_effect=run):
            manager = WaypointBuildManager(dockerfile_dir=".", sessions_dir="/data/s")
        self.addCleanup(setattr, manager, "is_cleaned_up", True)
        self.assertTrue(manager._cleanup_on_del)
        build_kwargs = fake.calls[0][1]
        self.assertEqual(build_kwargs["env_overrides"], {"WAYPOINT_SESSIONS_DIR": "/data/s"})


class PerManagerSettingsTests(WaypointTestCase):
    def test_every_command_carries_the_prefix_and_sessions_dir(self):
        fake = FakeWaypoint()
        manager = self.attach(fake, snapshot_on_attach=False, cmd_prefix="sudo -n -E", sessions_dir="/data/s")
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            manager.diff_snapshots("c1", "c2")
            manager.cleanup()
        for _, kwargs in fake.calls:
            self.assertEqual(kwargs["cmd_prefix"], "sudo -n -E")
            self.assertEqual(kwargs["env_overrides"]["WAYPOINT_SESSIONS_DIR"], "/data/s")

    def test_preserve_session_applies_to_cleanup_only(self):
        for preserve, expected in ((True, "true"), (False, "false"), (None, None)):
            fake = FakeWaypoint()
            manager = self.attach(fake, snapshot_on_attach=False, preserve_session=preserve)
            with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
                manager.cleanup()
            for args, kwargs in fake.calls:
                value = (kwargs.get("env_overrides") or {}).get("WAYPOINT_PRESERVE_SESSION_ON_CLEANUP")
                self.assertEqual(value, expected if args[0] == "cleanup" else None, args)
            self.assertNotIn("WAYPOINT_PRESERVE_SESSION_ON_CLEANUP", os.environ)

    def test_preserve_session_can_be_decided_at_stop_time(self):
        fake = FakeWaypoint()
        manager = self.attach(fake, snapshot_on_attach=False)
        manager.preserve_session = True
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            manager.cleanup()
        env = fake.calls[-1][1]["env_overrides"]
        self.assertEqual(env, {"WAYPOINT_PRESERVE_SESSION_ON_CLEANUP": "true"})

    def test_sudo_prefix_without_preserve_env_warns(self):
        with self.assertLogs("EnvManager.Waypoint", level="WARNING"):
            self.attach(FakeWaypoint(), snapshot_on_attach=False, cmd_prefix="sudo -n", sessions_dir="/data/s")
        for prefix in ("sudo -n -E", "sudo -nE", "sudo --preserve-env -n"):
            with self.assertNoLogs("EnvManager.Waypoint", level="WARNING"):
                self.attach(FakeWaypoint(), snapshot_on_attach=False, cmd_prefix=prefix, sessions_dir="/data/s")

    def test_run_waypoint_applies_prefix_and_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = os.path.join(tmp, "waypoint")
            with open(binary, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(binary, os.stat(binary).st_mode | stat.S_IXUSR)
            seen = {}

            def run(argv, **kwargs):
                seen["argv"], seen["env"] = argv, kwargs.get("env")
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

            with mock.patch.object(wem, "WAYPOINT_BIN", binary), mock.patch.object(wem.subprocess, "run", side_effect=run):
                wem._run_waypoint(["list", "s"], cmd_prefix="sudo -n -E",
                                  env_overrides={"WAYPOINT_SESSIONS_DIR": "/data/s"})
                self.assertEqual(seen["argv"], ["sudo", "-n", "-E", binary, "list", "s"])
                self.assertEqual(seen["env"]["WAYPOINT_SESSIONS_DIR"], "/data/s")
                self.assertEqual(seen["env"].get("PATH"), os.environ.get("PATH"))

                with mock.patch.dict(os.environ, {"WAYPOINT_CMD_PREFIX": "sudo -n -E"}):
                    wem._run_waypoint(["list", "s"])
                self.assertEqual(seen["argv"][:3], ["sudo", "-n", "-E"])
                self.assertIsNone(seen["env"])


class SnapshotQueryTests(WaypointTestCase):
    def manager(self, fake: FakeWaypoint) -> WaypointAttachManager:
        return self.attach(fake, snapshot_on_attach=False)

    def test_diff_maps_waypoint_json(self):
        fake = FakeWaypoint()
        manager = self.manager(fake)
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            diff = manager.diff_snapshots("c1", "c2", "/app")

        self.assertEqual(fake.calls[-1][0], ["diff", "sess", "c1", "c2", "--dir", "/app"])
        self.assertIsInstance(diff, SnapshotDiff)
        self.assertEqual((diff.from_snapshot_id, diff.to_snapshot_id, diff.directory), ("c1", "c2", "/app"))
        self.assertEqual([(p.path, p.change_type, p.file_type) for p in diff.paths],
                         [("/app/a.py", "modified", "regular"), ("/app/new", "added", "symlink"),
                          ("/app/out", "added", "directory"), ("/app/run.sh", "metadata", "regular"),
                          ("/app/cfg", "modified", "modified")])
        self.assertEqual([(p.from_file_type, p.to_file_type) for p in diff.paths],
                         [("", ""), ("", ""), ("", ""), ("", ""), ("regular", "symlink")])
        self.assertEqual([(p.pid, p.change_type) for p in diff.processes], [(12, "modified"), (13, "deleted")])
        self.assertEqual(diff.processes[0].process["comm"], "srv")
        self.assertEqual(diff.processes[0].changes, [{"field": "comm", "from": "a", "to": "srv"}])
        self.assertEqual(diff.shell, DIFF["shell"]["records"])
        self.assertEqual(diff.processes[1].changes, [])
        self.assertEqual([e.operation for e in manager.stats.log], ["diff"])

    def test_diff_without_directory_passes_no_flag(self):
        fake = FakeWaypoint()
        manager = self.manager(fake)
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            manager.diff_snapshots("c1", "c2")
        self.assertEqual(fake.calls[-1][0], ["diff", "sess", "c1", "c2"])

    def test_blame_maps_waypoint_json(self):
        fake = FakeWaypoint()
        manager = self.manager(fake)
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            blame = manager.blame("c2", "/app/a.py")

        self.assertEqual(fake.calls[-1][0], ["blame", "sess", "c2", "/app/a.py"])
        self.assertIsInstance(blame, PathBlame)
        self.assertEqual((blame.path, blame.snapshot_id), ("/app/a.py", "c2"))
        self.assertEqual([(r.snapshot_id, r.change_type) for r in blame.revisions],
                         [("c1", "added"), ("c2", "modified")])
        self.assertEqual(blame.revisions[-1].diff[-1], "+y")

    def test_empty_records_are_empty_lists(self):
        payload = {"from": "c1", "to": "c2", "filesystem": {"target_dir": "/", "records": None}, "processes": None}
        diff = WaypointAttachManager._parse_diff(payload, "c1", "c2")
        self.assertEqual((diff.paths, diff.processes, diff.shell), ([], [], []))
        blame = WaypointAttachManager._parse_blame({"blamed_checkpoints": None}, "c2", "/x")
        self.assertEqual((blame.path, blame.snapshot_id, blame.revisions), ("/x", "c2", []))

    def test_waypoint_error_returns_none(self):
        fake = FakeWaypoint()
        fake.fail = {"diff", "blame"}
        manager = self.manager(fake)
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            with self.assertLogs("EnvManager.Waypoint", level="ERROR") as logs:
                self.assertIsNone(manager.diff_snapshots("c1", "c2"))
                self.assertIsNone(manager.blame("c2", "/app/a.py"))
        self.assertIn("Error: diff failed", logs.output[0])
        self.assertEqual(manager.stats.log, [])

    def test_unknown_and_virtual_snapshots_are_rejected_before_waypoint(self):
        fake = FakeWaypoint()
        manager = self.manager(fake)
        manager._record_snapshot_node(SnapshotNode(snapshot_id="vabc", parent_id="c2", is_virtual=True))
        before = len(fake.calls)
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            self.assertIsNone(manager.diff_snapshots("c1", "nope"))
            self.assertIsNone(manager.diff_snapshots("c1", "vabc"))
            self.assertIsNone(manager.blame("nope", "/x"))
        self.assertEqual(len(fake.calls), before)


class BackendWithoutQueriesTests(unittest.TestCase):
    class Manager(EnvironmentManager):
        def __init__(self) -> None:
            super().__init__(backend_name="Plain")
            self._register_snapshot_resource("s1", "r1")
            self._register_snapshot_resource("s2", "r2")
            self.is_cleaned_up = True

        def _core_snapshot(self, branch_id):
            return None, 0.0

        def _core_restore(self, snapshot_id, branch_id):
            return False, 0.0

        def _core_cleanup(self):
            return True

    def test_default_hooks_return_none(self):
        manager = self.Manager()
        with self.assertLogs("EnvManager.Base", level="WARNING"):
            self.assertIsNone(manager.diff_snapshots("s1", "s2"))
            self.assertIsNone(manager.blame("s1", "/x"))


class FactoryTests(WaypointTestCase):
    def test_waypoint_attach_passes_the_new_options(self):
        fake = FakeWaypoint()
        with mock.patch.object(wem, "_run_waypoint", side_effect=fake):
            manager = controller.create_env_manager(
                "waypoint_attach", session_id="sess", snapshot_on_attach=False,
                cmd_prefix="sudo -n -E", sessions_dir="/data/s", preserve_session=False,
            )
        self.addCleanup(setattr, manager, "is_cleaned_up", True)
        self.assertNotIn("snapshot", fake.commands())
        self.assertEqual(fake.calls[0][1]["cmd_prefix"], "sudo -n -E")
        self.assertIs(manager.preserve_session, False)
        self.assertFalse(manager._cleanup_on_del)


if __name__ == "__main__":
    unittest.main()
