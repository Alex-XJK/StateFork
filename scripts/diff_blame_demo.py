#!/usr/bin/env python3
"""End-to-end test of the snapshot queries, ``diff_snapshots()`` and ``blame()``, on any backend.

The script drives one environment through a short history and queries it:

    build one environment
      -> write three files in a workspace, snapshot s1
      -> modify one, add one, delete one, start a background process, snapshot s2
      -> change the modified file again and snapshot s3, on a fork of s2 when the
         backend can fork, otherwise on the current branch
      -> diff s1..s2 (scoped and unscoped), s2..s1 and s2..s3, blame the file at s2 and s3
      -> check that the queries changed nothing and that unknown snapshots give None
      -> clean up

A backend that does not implement the queries must return None from both
(``controller/README.md``). The script checks that and skips the checks on query
results, so it runs on every backend. Process checks run only for the backends in
``PROCESS_DIFF_BACKENDS``. The exit code is the number of failed checks, so the
script doubles as the integration test for the queries.

Requirements: those of the chosen backend. For Waypoint, root, Waypoint with
``diff`` and ``blame``, and either buildah with a Dockerfile context (default:
this repository's Dockerfile) or a root filesystem with ``/bin/bash``
(``--rootfs``). The workspace is not under /tmp, because the Docker and Podman
backends mount the host's /tmp by default.

Examples::

    sudo -E .venv/bin/python scripts/diff_blame_demo.py
    sudo -E .venv/bin/python scripts/diff_blame_demo.py --dockerfile-dir ctx --json result.json
    sudo -E .venv/bin/python scripts/diff_blame_demo.py --rootfs /srv/rootfs
    sudo -E .venv/bin/python scripts/diff_blame_demo.py --method docker_build --dockerfile-dir ctx --manager-arg extra_args='[]'
    .venv/bin/python scripts/diff_blame_demo.py --method smolvm_build --manager-arg base_image=alpine
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path
from typing import Optional, get_args

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from controller import EnvironmentManager, EnvType, ForkableEnvironmentManager, create_env_manager  # noqa: E402

# Backends whose diffs report processes, by ``backend_name``.
PROCESS_DIFF_BACKENDS = {"Waypoint"}

MISSING = "no-such-snapshot"
V1, V2, V3 = "one\ntwo\n", "one\nTWO\n", "one\nTWO\nthree\n"


class Report:
    """Collects PASS/FAIL/SKIP checks."""

    def __init__(self) -> None:
        self.checks: list[tuple[str, str, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        ok = bool(ok)
        self.checks.append((name, "PASS" if ok else "FAIL", detail))
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail and not ok else ""), flush=True)
        return ok

    def skip(self, name: str, reason: str) -> None:
        self.checks.append((name, "SKIP", reason))
        print(f"  [SKIP] {name}  -- {reason}", flush=True)

    def count(self, result: str) -> int:
        return sum(1 for _, r, _ in self.checks if r == result)


def section(title: str) -> None:
    print(f"\n== {title}", flush=True)


def printf(text: str) -> str:
    """A shell printf that writes ``text`` exactly."""
    return "printf '" + text.replace("\n", "\\n") + "'"


def implements(manager: EnvironmentManager, hook: str) -> bool:
    return getattr(type(manager), hook) is not getattr(EnvironmentManager, hook)


def read(manager: EnvironmentManager, path: str) -> Optional[str]:
    rc, out, _ = manager.exec_command(f"cat {path}")
    return out if rc == 0 else None


def build_manager(args: argparse.Namespace) -> EnvironmentManager:
    kwargs = dict(args.manager_args)
    if args.rootfs:
        kwargs.update(dockerfile_dir=args.rootfs, build=False)
    elif args.dockerfile_dir:
        kwargs["dockerfile_dir"] = args.dockerfile_dir
    elif args.method == "waypoint_build":
        kwargs["dockerfile_dir"] = str(REPO_ROOT)
    return create_env_manager(args.method, **kwargs)


def make_history(manager: EnvironmentManager, report: Report, ws: str) -> dict:
    section("History: s1, s2, and s3 on a fork or the current branch")
    rc, _, err = manager.exec_command(
        f"mkdir -p {ws} && cd {ws} && {printf(V1)} > a.txt && echo keep > keep.txt && echo same > same.txt")
    report.check("workspace written", rc == 0, err)
    s1 = manager.snapshot()
    report.check("snapshot s1", s1 is not None)

    rc, _, err = manager.exec_command(
        f"cd {ws} && {printf(V2)} > a.txt && echo new > b.txt && rm keep.txt "
        "&& (nohup sleep 1000 >/dev/null 2>&1 &)")
    report.check("a.txt modified, b.txt added, keep.txt deleted, sleep started", rc == 0, err)
    s2 = manager.snapshot()
    report.check("snapshot s2", s2 is not None)

    change = f"{printf(V3)} > {ws}/a.txt"
    if isinstance(manager, ForkableEnvironmentManager):
        mode = "fork"
        branch = manager.fork(s2, n=1)[0]
        rc, _, err = manager.exec_on_branch(branch.id, change)
        report.check(f"a.txt changed again on fork {branch.id}", rc == 0, err)
        s3 = manager.snapshot_branch(branch.id)
        report.check("current branch keeps s2's a.txt", read(manager, f"{ws}/a.txt") == V2)
    else:
        mode = "sequential"
        rc, _, err = manager.exec_command(change)
        report.check("a.txt changed again on the current branch", rc == 0, err)
        s3 = manager.snapshot()
    report.check("snapshot s3", s3 is not None)
    print(f"  s1={s1} s2={s2} s3={s3} ({mode})")
    return {"s1": s1, "s2": s2, "s3": s3, "mode": mode}


def timed(timings: dict, label: str, fn, *args):
    start = time.perf_counter()
    result = fn(*args)
    timings[label] = round(time.perf_counter() - start, 4)
    return result


def changes(diff) -> dict:
    return {p.path: p.change_type for p in diff.paths} if diff else {}


def check_diffs(manager: EnvironmentManager, report: Report, ws: str, h: dict, timings: dict) -> None:
    s1, s2, s3 = h["s1"], h["s2"], h["s3"]
    a, b, keep = f"{ws}/a.txt", f"{ws}/b.txt", f"{ws}/keep.txt"

    section("diff_snapshots")
    d12 = timed(timings, "diff s1..s2", manager.diff_snapshots, s1, s2, ws)
    found = changes(d12)
    print(f"  s1..s2 under {ws}: {found}")
    report.check("s1..s2 returns a diff", d12 is not None)
    report.check("s1..s2 keeps the snapshot ids", d12 is not None and (d12.from_snapshot_id, d12.to_snapshot_id) == (s1, s2),
                 f"{d12.from_snapshot_id}..{d12.to_snapshot_id}" if d12 else "")
    report.check("s1..s2 lists a.txt modified, b.txt added, keep.txt deleted",
                 {a: "modified", b: "added", keep: "deleted"}.items() <= found.items(), str(found))
    report.check("s1..s2 lists nothing outside the directory", all(p.startswith(ws + "/") for p in found), str(found))
    report.check("s1..s2 leaves out the unchanged same.txt", f"{ws}/same.txt" not in found, str(found))

    d21 = timed(timings, "diff s2..s1", manager.diff_snapshots, s2, s1, ws)
    found = changes(d21)
    report.check("s2..s1 reverses it: b.txt deleted, keep.txt added",
                 {a: "modified", b: "deleted", keep: "added"}.items() <= found.items(), str(found))

    d12_all = timed(timings, "diff s1..s2 unscoped", manager.diff_snapshots, s1, s2)
    found = changes(d12_all)
    report.check("s1..s2 with no directory includes the workspace changes",
                 {a: "modified", b: "added", keep: "deleted"}.items() <= found.items(), f"{len(found)} paths")

    d23 = timed(timings, f"diff s2..s3 ({h['mode']})", manager.diff_snapshots, s2, s3, ws)
    found = changes(d23)
    print(f"  s2..s3 under {ws}: {found}")
    report.check(f"s2..s3 ({h['mode']}) lists only a.txt modified", found == {a: "modified"}, str(found))

    if manager.backend_name not in PROCESS_DIFF_BACKENDS:
        report.skip("process changes", f"{manager.backend_name} diffs report no processes")
        return
    started = [p for p in (d12.processes if d12 else []) if p.process.get("comm") == "sleep"]
    print(f"  s1..s2 processes: {[(p.pid, p.change_type, p.process.get('comm')) for p in (d12.processes if d12 else [])]}")
    report.check("s1..s2 lists the sleep process as added", any(p.change_type == "added" for p in started),
                 str([(p.pid, p.change_type) for p in started]))
    carried = [p for p in (d23.processes if d23 else []) if p.process.get("comm") == "sleep"]
    report.check("s2..s3 neither adds nor deletes the sleep process",
                 not any(p.change_type in ("added", "deleted") for p in carried),
                 str([(p.pid, p.change_type) for p in carried]))


def check_blame(manager: EnvironmentManager, report: Report, ws: str, h: dict, timings: dict) -> None:
    s1, s2, s3 = h["s1"], h["s2"], h["s3"]
    section("blame")
    blame = timed(timings, "blame at s3", manager.blame, s3, f"{ws}/a.txt")
    revisions = {r.snapshot_id: r for r in blame.revisions} if blame else {}
    print(f"  {ws}/a.txt at s3: {[(r.snapshot_id, r.change_type) for r in blame.revisions] if blame else None}")
    report.check("blame at s3 returns a history", blame is not None)
    report.check("blame names a.txt and s3", blame is not None and (blame.path, blame.snapshot_id) == (f"{ws}/a.txt", s3),
                 f"{blame.path} {blame.snapshot_id}" if blame else "")
    report.check("s1 added a.txt, s2 and s3 modified it",
                 {k: r.change_type for k, r in revisions.items()} == {s1: "added", s2: "modified", s3: "modified"},
                 str({k: r.change_type for k, r in revisions.items()}))
    s2_lines = revisions[s2].diff if s2 in revisions else []
    report.check("s2's revision replaces 'two' with 'TWO'", "-two" in s2_lines and "+TWO" in s2_lines, str(s2_lines))
    s3_lines = revisions[s3].diff if s3 in revisions else []
    report.check("s3's revision adds 'three'", "+three" in s3_lines, str(s3_lines))

    earlier = timed(timings, "blame at s2", manager.blame, s2, f"{ws}/a.txt")
    ids = [r.snapshot_id for r in earlier.revisions] if earlier else None
    report.check("blame at s2 stops at s2", ids is not None and set(ids) == {s1, s2}, str(ids))


def check_unchanged(manager: EnvironmentManager, report: Report, ws: str, before: dict) -> None:
    section("The queries changed nothing")
    report.check("same snapshots", sorted(manager.list_snapshots()) == before["snapshots"])
    report.check("same current snapshot", manager.current_snapshot == before["current"],
                 f"{manager.current_snapshot} != {before['current']}")
    report.check("current branch's a.txt unchanged", read(manager, f"{ws}/a.txt") == before["a"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--method", default="waypoint_build", choices=get_args(EnvType),
                        help="create_env_manager() method (default: waypoint_build)")
    parser.add_argument("--dockerfile-dir",
                        help="build context for methods that take dockerfile_dir (waypoint_build default: this repository)")
    parser.add_argument("--rootfs", help="waypoint_build: start from this root filesystem instead of building")
    parser.add_argument("--manager-arg", dest="manager_args", action="append", default=[], metavar="KEY=VALUE",
                        type=lambda s: (s.split("=", 1)[0], _json_or_str(s.split("=", 1)[1])) if "=" in s else _bad(s),
                        help="extra create_env_manager() argument; VALUE is parsed as JSON when it is valid JSON")
    parser.add_argument("--workspace", default="/statefork-query", help="directory inside the environment")
    parser.add_argument("--json", help="write a machine-readable summary to this file")
    parser.add_argument("--keep", action="store_true", help="skip cleanup")
    parser.add_argument("--verbose", action="store_true", help="show controller INFO logging")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")

    report, timings, ws = Report(), {}, args.workspace.rstrip("/")
    section(f"Build one environment with {args.method}")
    try:
        manager = build_manager(args)
    except Exception as exc:
        report.check("environment built", False, f"{type(exc).__name__}: {exc}")
        return 1
    report.check("environment built", True)
    supported = implements(manager, "_core_diff_snapshots"), implements(manager, "_core_blame")
    print(f"  backend {manager.backend_name}; forkable: {isinstance(manager, ForkableEnvironmentManager)}; "
          f"implements diff: {supported[0]}, blame: {supported[1]}")
    summary: dict = {"method": args.method, "backend": manager.backend_name, "implements_diff": supported[0],
                     "implements_blame": supported[1]}
    try:
        h = make_history(manager, report, ws)
        summary.update(h)
        if None in (h["s1"], h["s2"], h["s3"]):
            print("  stopping: a snapshot failed")
        else:
            before = {"snapshots": sorted(manager.list_snapshots()), "current": manager.current_snapshot,
                      "a": read(manager, f"{ws}/a.txt")}
            if supported[0]:
                check_diffs(manager, report, ws, h, timings)
            else:
                section("diff_snapshots")
                report.check("an unsupported diff returns None", manager.diff_snapshots(h["s1"], h["s2"], ws) is None)
                report.skip("diff results", f"{manager.backend_name} does not implement _core_diff_snapshots")
            if supported[1]:
                check_blame(manager, report, ws, h, timings)
            else:
                section("blame")
                report.check("an unsupported blame returns None", manager.blame(h["s3"], f"{ws}/a.txt") is None)
                report.skip("blame results", f"{manager.backend_name} does not implement _core_blame")

            section("Unknown snapshots (the controller logs an error for each)")
            report.check("diff with an unknown snapshot returns None", manager.diff_snapshots(h["s1"], MISSING) is None)
            report.check("blame at an unknown snapshot returns None", manager.blame(MISSING, f"{ws}/a.txt") is None)
            check_unchanged(manager, report, ws, before)
    finally:
        if args.keep:
            print(f"\n== keeping the environment ({getattr(manager, 'session_id', manager.backend_name)})")
        else:
            section("Cleanup")
            report.check("cleanup succeeded", manager.cleanup() is not False)
        if timings:
            print("\n  query timings: " + ", ".join(f"{k} {v:.3f}s" for k, v in timings.items()))
        summary["timings"] = timings
        summary["checks"] = [{"check": n, "result": r, "detail": d} for n, r, d in report.checks]
        passed, failed, skipped = report.count("PASS"), report.count("FAIL"), report.count("SKIP")
        summary.update(passed=passed, failed=failed, skipped=skipped)
        if args.json:
            Path(args.json).write_text(json.dumps(summary, indent=2) + "\n")
        print(f"\n===== {passed} passed, {failed} failed, {skipped} skipped =====")
        for name, result, detail in report.checks:
            if result == "FAIL":
                print(f"  FAIL {name}: {detail[:300]}")
    return min(failed, 125)


def _json_or_str(value: str):
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _bad(value: str):
    raise argparse.ArgumentTypeError(f"expected KEY=VALUE, got {value!r}")


if __name__ == "__main__":
    sys.exit(main())
