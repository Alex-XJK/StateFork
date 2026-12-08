from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
import uuid
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Dict, Optional, List
from .base_env_manager import (
    DEFAULT_BRANCH_ID,
    PathBlame,
    PathChange,
    PathRevision,
    ProcessChange,
    SnapshotDiff,
    SnapshotNode,
)
from .forkable_env_manager import EnvironmentBranch, ForkableEnvironmentManager
from .benchmark import Calculator
from decider import Decider

logger = logging.getLogger("EnvManager.Waypoint")

STATEFORK_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _resolve_bin(name: str, env_var: str) -> str:
    """Locate a Waypoint helper binary.

    Resolution order: an explicit ``env_var`` override, then the repo-local
    ``STATEFORK_ROOT/<name>`` (typically a symlink into the Waypoint build this
    checkout was developed against), then a binary of the same name on
    ``PATH``. The checkout comes before PATH on purpose: a checkout and the
    binary beside it are versioned together, while whatever sits on PATH is
    not, and a stale system-wide ``waypoint`` used to win silently over the
    one the checkout pointed at. The path is returned even if it does not
    exist; executability is validated lazily in ``_run_waypoint`` so that
    importing this module never requires Waypoint to be installed (other
    backends must stay usable without it).
    """
    override = os.environ.get(env_var)
    if override:
        return override
    local = os.path.join(STATEFORK_ROOT, name)
    if os.path.isfile(local) and os.access(local, os.X_OK):
        return local
    return shutil.which(name) or local


WAYPOINT_BIN = _resolve_bin("waypoint", "WAYPOINT_BIN")


def _run_waypoint(
    args: list[str],
    *,
    cmd_prefix: Optional[str] = None,
    env_overrides: Optional[Dict[str, str]] = None,
    **kwargs,
):
    if not (os.path.isfile(WAYPOINT_BIN) and os.access(WAYPOINT_BIN, os.X_OK)):
        raise FileNotFoundError(
            f"Waypoint binary not found or not executable: {WAYPOINT_BIN}. "
            "Install Waypoint (https://github.com/Alex-XJK/waypoint) and either "
            "put it on PATH, set the WAYPOINT_BIN environment variable, or "
            f"symlink it into {STATEFORK_ROOT}."
        )
    # Waypoint needs root (buildah overlay mount, CRIU, overlay/chroot). Callers
    # (e.g. Harbor) request privilege escalation with a prefix such as
    # "sudo -n -E": ``cmd_prefix``, else WAYPOINT_CMD_PREFIX. Empty/unset => run
    # the binary directly (unchanged behavior).
    raw_prefix = cmd_prefix if cmd_prefix is not None else os.environ.get("WAYPOINT_CMD_PREFIX", "")
    if env_overrides:
        kwargs["env"] = {**(kwargs.get("env") or os.environ), **env_overrides}
    return subprocess.run(
        [*shlex.split(raw_prefix), WAYPOINT_BIN, *args],
        cwd=STATEFORK_ROOT,
        **kwargs,
    )


def _sessions_dir_env(sessions_dir: Optional[str]) -> Optional[Dict[str, str]]:
    return {"WAYPOINT_SESSIONS_DIR": sessions_dir} if sessions_dir is not None else None


def _warn_if_prefix_drops_env(cmd_prefix: Optional[str]) -> None:
    """Per-manager settings travel in the environment, which plain sudo drops."""
    argv = shlex.split(cmd_prefix if cmd_prefix is not None else os.environ.get("WAYPOINT_CMD_PREFIX", ""))
    if not argv or os.path.basename(argv[0]) != "sudo":
        return
    keeps = any(
        a == "-E" or a.startswith("--preserve-env") or (a.startswith("-") and not a.startswith("--") and "E" in a)
        for a in argv[1:]
    )
    if not keeps:
        logger.warning(
            "Waypoint prefix %r does not keep the environment (sudo -E): "
            "sessions_dir and preserve_session will not reach waypoint.",
            " ".join(argv),
        )


# The `main` fork is the first fork of every session, created by `init --shell`
# or `build`. It is the default environment a manager operates on.
MAIN_FORK_ID = DEFAULT_BRANCH_ID

_forking_supported: Optional[bool] = None


def _assert_supports_forking() -> None:
    """Fail fast unless the resolved Waypoint speaks the fork-based CLI.

    StateFork's Waypoint backend targets the concurrent-forking model
    (``fork`` / ``checkpoint`` / ``snapshot`` / ``exec <fork> -- ...``).
    The result is cached so repeated manager construction costs at most one probe.
    """
    global _forking_supported
    if _forking_supported:
        return
    if not (os.path.isfile(WAYPOINT_BIN) and os.access(WAYPOINT_BIN, os.X_OK)):
        raise FileNotFoundError(
            f"Waypoint binary not found or not executable: {WAYPOINT_BIN}. "
            "Install Waypoint (https://github.com/Alex-XJK/waypoint) and either "
            "put it on PATH, set the WAYPOINT_BIN environment variable, or "
            f"symlink it into {STATEFORK_ROOT}."
        )
    # The usage banner needs no privileges, so probe the binary directly
    # (bypass the sudo prefix). No args => prints usage to stdout, exits 1.
    proc = subprocess.run(
        [WAYPOINT_BIN],
        cwd=STATEFORK_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    usage = proc.stdout or ""
    if "Materialize live fork" not in usage and "fork <session>" not in usage:
        raise RuntimeError(
            f"The Waypoint binary at {WAYPOINT_BIN} does not support concurrent "
            "forking (no `fork` command). StateFork's Waypoint backend now "
            "requires the fork-based Waypoint. Update the binary or point "
            "WAYPOINT_BIN at a fork-capable build."
        )
    _forking_supported = True


def _tree_rss_mb(pid: int) -> Optional[float]:
    """VmRSS summed over ``pid`` and all its descendants, in MB (None if gone)."""
    total_kb, found, stack = 0, False, [pid]
    while stack:
        p = stack.pop()
        try:
            with open(f"/proc/{p}/status") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        total_kb += int(line.split()[1])
                        found = True
                        break
            with open(f"/proc/{p}/task/{p}/children") as f:
                stack.extend(int(c) for c in f.read().split())
        except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError):
            continue
    return total_kb / 1024.0 if found else None


# PAGEMAP_SCAN (Linux 6.7), as in Waypoint's pkg/waypoint/pagemap.go:
# _IOWR('f', 16, struct pm_scan_arg) and its PAGE_IS_* categories.
_PAGEMAP_SCAN = 0xC0606610
_PAGE_IS_FILE, _PAGE_IS_PRESENT, _PAGE_IS_SWAPPED = 1 << 2, 1 << 3, 1 << 4
_PAGE_IS_PFNZERO, _PAGE_IS_SOFT_DIRTY = 1 << 5, 1 << 7
_SCAN_REGIONS = 256  # Linux 6.8 reports some regions twice when asked for more than 512


def _tree_pids(pid: int) -> List[int]:
    """``pid`` and its descendants, from the children files of their threads."""
    pids, seen = [pid], {pid}
    i = 0
    while i < len(pids):
        try:
            tasks = os.listdir(f"/proc/{pids[i]}/task")
        except OSError:
            tasks = []
        for t in tasks:
            try:
                with open(f"/proc/{pids[i]}/task/{t}/children") as f:
                    kids = [int(c) for c in f.read().split()]
            except (OSError, ValueError):
                continue
            for c in kids:
                if c not in seen:
                    seen.add(c)
                    pids.append(c)
        i += 1
    return pids


def _scan_dirty_pages(pid: int) -> Optional[tuple[int, int]]:
    """(anonymous resident pages, soft-dirty ones of them) of one process."""
    import ctypes

    class _Arg(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in (
            "size", "flags", "start", "end", "walk_end", "vec", "vec_len", "max_pages",
            "category_inverted", "category_mask", "category_anyof_mask", "return_mask")]

    class _Region(ctypes.Structure):
        _fields_ = [("start", ctypes.c_uint64), ("end", ctypes.c_uint64),
                    ("categories", ctypes.c_uint64)]

    lo = hi = None
    try:
        with open(f"/proc/{pid}/maps") as f:
            for line in f:
                if line.rstrip().endswith("[vsyscall]"):
                    continue
                a, b = (int(x, 16) for x in line.split(None, 1)[0].split("-"))
                lo = a if lo is None else lo
                hi = b if hi is None else max(hi, b)
        if lo is None:
            return 0, 0
        fd = os.open(f"/proc/{pid}/pagemap", os.O_RDONLY)
    except (OSError, ValueError):
        return None
    libc = ctypes.CDLL(None, use_errno=True)
    vec = (_Region * _SCAN_REGIONS)()
    arg = _Arg(size=ctypes.sizeof(_Arg), start=lo, end=hi, vec=ctypes.addressof(vec),
               vec_len=_SCAN_REGIONS,
               category_inverted=_PAGE_IS_FILE | _PAGE_IS_PFNZERO,
               category_mask=_PAGE_IS_FILE | _PAGE_IS_PFNZERO,
               category_anyof_mask=_PAGE_IS_PRESENT | _PAGE_IS_SWAPPED,
               return_mask=_PAGE_IS_SOFT_DIRTY)
    page = os.sysconf("SC_PAGE_SIZE")
    resident = dirty = 0
    counted = lo
    try:
        while arg.start < hi:
            n = libc.ioctl(fd, ctypes.c_ulong(_PAGEMAP_SCAN), ctypes.byref(arg))
            if n < 0:
                return None
            for r in vec[:n]:
                start = max(r.start, counted)
                if r.end <= start:
                    continue
                pages = (r.end - start) // page
                resident += pages
                if r.categories & _PAGE_IS_SOFT_DIRTY:
                    dirty += pages
                counted = r.end
            if arg.walk_end <= arg.start:
                break
            arg.start = arg.walk_end
    finally:
        os.close(fd)
    return resident, dirty


def _tree_dirty_mb(pid: int) -> Optional[float]:
    """Soft-dirty anonymous memory of ``pid``'s process tree, in MB: what the
    tree wrote since its last restore or dump (None if unreadable)."""
    total, found = 0, False
    for p in _tree_pids(pid):
        r = _scan_dirty_pages(p)
        if r is None:
            if p == pid:
                return None
            continue
        total += r[1]
        found = True
    return total * os.sysconf("SC_PAGE_SIZE") / (1024.0 * 1024.0) if found else None


def _cpe_detail(e: subprocess.CalledProcessError) -> str:
    """Waypoint prints its error cause to stdout/stderr; surface it in logs."""
    detail = ((e.stderr or "") + (e.stdout or "")).strip()
    return f"{e}" + (f" :: {detail}" if detail else "")


@dataclass(init=False)
class WaypointFork(EnvironmentBranch):
    """A live fork of a checkpoint: a running shell with its own private state.

    ``restore_duration`` is Waypoint's own measurement of the materialization
    time, as reported on the ``waypoint fork`` output line (e.g. ``"312ms"``).
    """
    pid: int = 0
    socket: str = ""
    restore_duration: Optional[str] = None

    def __init__(
        self,
        id: str,
        pid: int = 0,
        socket: str = "",
        base_checkpoint: str = "",
        restore_duration: Optional[str] = None,
        status: str = "running",
        *,
        base_snapshot_id: Optional[str] = None,
    ) -> None:
        super().__init__(
            id=id,
            base_snapshot_id=(
                base_snapshot_id
                if base_snapshot_id is not None
                else base_checkpoint
            ),
            status=status,
        )
        self.pid = pid
        self.socket = socket
        self.restore_duration = restore_duration

    @property
    def base_checkpoint(self) -> str:
        """Compatibility alias for original public record field."""
        return self.base_snapshot_id

    @base_checkpoint.setter
    def base_checkpoint(self, snapshot_id: str) -> None:
        self.base_snapshot_id = snapshot_id


class WaypointCalculator(Calculator):
    """
    WaypointCalculator is a specialized FileSizeCalculator for Waypoint that
    collects the sizes of filesystem ("upper") and memory ("criu") images under
    every checkpoint in a session's ``checkpoints/`` directory.

    We have to override but not extend the FileSizeCalculator because we need to
    target the per-checkpoint subdirectory structure of the fork-based Waypoint.

    With Waypoint's ``tmpfs_images`` option, ``checkpoints/<id>/criu`` is a
    symlink (to a tmpfs directory while the image is being flushed, then to
    ``criu.disk``); the size is measured through that link, not of the link.
    """
    def __init__(self, root_dir: str, sub_dir: str, name: str = "WaypointFsCalculator"):
        super().__init__(name=name)
        self.root_dir = os.path.abspath(root_dir)
        self.sub_dir = sub_dir  # either "upper" or "criu"
        self.logger.debug(f"Attached WaypointCalculator #{self.instance_id} to {self.root_dir}/*/{self.sub_dir}")

    def __get_all_items(self) -> List[str]:
        if not os.path.exists(self.root_dir):
            return []
        items = []
        for name in os.listdir(self.root_dir):
            if name in ["metadata", "work", "temp"]:
                continue
            sub_path = os.path.join(self.root_dir, name, self.sub_dir)
            if os.path.exists(sub_path):
                items.append(sub_path)
        return items

    def __get_size(self, path: str) -> int:
        # ``--dereference-args`` follows only the path given on the command line
        # (the tmpfs_images ``criu`` symlink); symlinks *inside* a layer are
        # still counted as links, exactly as a real directory is measured today.
        try:
            output = subprocess.check_output(
                ["du", "-sb", "--dereference-args", path], text=True
            )
            return int(output.split()[0])
        except Exception as e:
            self.logger.error(f"Error getting size for {path}: {e}")
            return 0

    def _collect(self) -> List[tuple[str, int]]:
        items = self.__get_all_items()
        if not items:
            return []

        data = []
        for item in items:
            size = self.__get_size(item)
            if size >= 0:
                parts = os.path.normpath(item).split(os.sep)
                name = os.path.join(parts[-2], parts[-1])
                data.append((name, size))
        return data

class WaypointAttachManager(ForkableEnvironmentManager[WaypointFork]):
    """
    Attach to an existing Waypoint session and manage its checkpoints/forks.

    The inherited ``snapshot()`` and ``exec_command()`` Template Methods act on
    the current branch (initially ``main``). Named operations are provided by
    the stronger forkable capability: ``snapshot_branch()``,
    ``exec_on_branch()``, ``park_branch()``, ``fork()``, and
    ``discard_branch()``.

    :meth:`restore` moves the current branch: an **explicit two-primitive
    macro** -- the target snapshot is materialized as a fresh fork that
    becomes current, then the departing fork is destroyed. Its un-sealed
    state is discarded *by contract*: seal it first (``snapshot()``, or
    ``park`` for a lossless retire) if you want to keep it; ``main`` is never
    destroyed and simply stays live. The target is materialized before
    anything is destroyed, so a failed restore leaves the current environment
    untouched. Additional live materialization is exposed only through the
    stronger :class:`ForkableEnvironmentManager` capability.

    ``snapshot_on_attach=False`` attaches without the initial snapshot, e.g.
    to a session whose forks have all stopped: ``fork()``, the named-branch
    verbs, ``diff_snapshots()``, ``blame()`` and ``cleanup()`` work, while
    ``snapshot()`` and ``exec_command()`` fail until ``restore()`` makes a
    branch current. Checkpoints created after the attach become usable after
    :meth:`sync_snapshot_tree`.

    An attach manager does not own the session unless ``owns_session``:
    garbage collection leaves the session, and only an explicit ``cleanup()``
    tears it down.

    Per-manager settings; ``None`` keeps the process-wide variable in brackets:

    * ``cmd_prefix`` (``WAYPOINT_CMD_PREFIX``): argv prefix for every command,
      e.g. ``"sudo -n -E"``.
    * ``sessions_dir`` (``WAYPOINT_SESSIONS_DIR``): where the session lives.
    * ``preserve_session`` (``WAYPOINT_PRESERVE_SESSION_ON_CLEANUP``): whether
      ``cleanup()`` keeps the session's checkpoints on disk. A public
      attribute, so the owner can decide when it stops the session.

    ``sessions_dir`` and ``preserve_session`` are passed in the environment,
    so a sudo prefix must keep it (``-E``).
    """

    # Class-level defaults: a manager made with __new__ (tests) runs commands
    # exactly as before.
    _cmd_prefix: Optional[str] = None
    _sessions_dir: Optional[str] = None
    preserve_session: Optional[bool] = None
    # Smart Decider: virtual snapshots work for linear use (tested with
    # AlwaysFalse/Threshold deciders); fork() still needs a physical snapshot.
    supports_virtual_snapshots = True

    def __init__(self,
                 session_id: str,
                 target_pid: Optional[int] = None,
                 decider: Optional[Decider] = None,
                 *,
                 snapshot_on_attach: bool = True,
                 owns_session: bool = False,
                 cmd_prefix: Optional[str] = None,
                 sessions_dir: Optional[str] = None,
                 preserve_session: Optional[bool] = None,
                 ):
        super().__init__(backend_name="Waypoint", decider=decider)
        self.session_id = session_id
        self._cleanup_on_del = owns_session
        self._cmd_prefix = cmd_prefix
        self._sessions_dir = sessions_dir
        self.preserve_session = preserve_session
        # target_pid is obsolete in the fork model (a fork *is* its process
        # tree); accepted but ignored so older callers keep working.
        if target_pid is not None:
            logger.debug("target_pid is deprecated and ignored in the fork-based Waypoint model.")

        try:
            _assert_supports_forking()
        except Exception:
            # Nothing was created on the Waypoint side; skip __del__ cleanup.
            self.is_cleaned_up = True
            raise
        if sessions_dir is not None or preserve_session is not None:
            _warn_if_prefix_drops_env(cmd_prefix)

        logger.info(f"Attaching to Waypoint session {self.session_id}...")

        # Inherit whatever already exists on disk: the checkpoint DAG and the
        # live fork registry. Attaching to a session created elsewhere thus
        # starts with its full history rather than a blank tree.
        self.sync_snapshot_tree()
        self.list_branches()

        if not snapshot_on_attach:
            with self._state_lock:
                if self.current_branch_id not in self._live_branches:
                    # No live `main`: the current-branch verbs fail cleanly.
                    self._get_branch_state().active = False
            return

        # The initial snapshot parents onto whatever the current fork already
        # sits on (None when the session had no checkpoints yet).
        with self._state_lock:
            record = self._live_branches.get(self.current_branch_id)
        parent_id = (record.base_checkpoint or None) if record else None

        sid, _ = self._core_snapshot(self.current_branch_id)
        if sid is None:
            raise RuntimeError("Failed to create initial snapshot.")

        # Init/extend the Tree Graph
        with self._state_lock:
            snapshot_known = sid in self.snapshot_graph
        if not snapshot_known:
            self._record_snapshot_node(
                SnapshotNode(snapshot_id=sid, parent_id=parent_id)
            )
        self._set_branch_position(self.current_branch_id, sid)

        with self._state_lock:
            current_branch_known = self.current_branch_id in self._live_branches
        if not current_branch_known:
            # Registry unavailable (e.g. `list` failed); keep a minimal record
            # so lineage bookkeeping still works.
            with self._state_lock:
                self._live_branches[self.current_branch_id] = WaypointFork(
                    id=self.current_branch_id,
                    base_snapshot_id=sid,
                )

    def _waypoint(
        self,
        args: List[str],
        *,
        env_overrides: Optional[Dict[str, str]] = None,
        **kwargs,
    ) -> subprocess.CompletedProcess:
        """Run one waypoint command with this manager's prefix and sessions directory."""
        env = dict(_sessions_dir_env(self._sessions_dir) or {})
        env.update(env_overrides or {})
        return _run_waypoint(
            args,
            cmd_prefix=self._cmd_prefix,
            env_overrides=env or None,
            **kwargs,
        )

    def _waypoint_json(self, args: List[str]) -> Optional[Any]:
        """One waypoint command whose stdout is JSON, or None after logging why.

        Waypoint prints its errors to stdout and exits 1, so the exit status is
        checked before stdout is parsed.
        """
        try:
            proc = self._waypoint(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            return json.loads(proc.stdout)
        except subprocess.CalledProcessError as e:
            logger.error(f"Waypoint {args[0]} failed: {_cpe_detail(e)}")
        except json.JSONDecodeError as e:
            logger.error(f"Waypoint {args[0]} returned invalid JSON: {e}")
        return None

    def _snapshot_waypoint(
        self,
        branch_id: str,
        *,
        park: bool,
        snapshot_id: Optional[str] = None,
    ) -> tuple[Optional[str], float]:
        """Issue the one-command Waypoint snapshot primitive."""
        snapshot_id = snapshot_id or str(uuid.uuid4())[:8]
        args = ["snapshot", self.session_id, branch_id, snapshot_id]
        if park:
            args.append("--park")
        start = time.time()
        try:
            self._waypoint(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as e:
            logger.error(
                f"Waypoint snapshot of branch {branch_id} failed: {_cpe_detail(e)}"
            )
            return None, 0.0
        elapsed = time.time() - start
        self._register_snapshot_resource(snapshot_id, snapshot_id)
        return snapshot_id, elapsed

    def _core_snapshot(self, branch_id: str) -> tuple[Optional[str], float]:
        snapshot_id, elapsed = self._snapshot_waypoint(branch_id, park=False)
        if snapshot_id is not None:
            # A destructive Waypoint snapshot resumes the branch under a fresh
            # PID/socket, so refresh the live branch registry.
            self.list_branches()
        return snapshot_id, elapsed

    def _resident_memory_mb(self, branch_id: str) -> Optional[float]:
        """Sum of VmRSS over the fork's process tree, read from the host's /proc."""
        with self._state_lock:
            branch = self._live_branches.get(branch_id)
        pid = branch.pid if branch is not None else 0
        if pid <= 0:
            return None
        return _tree_rss_mb(pid)

    def _dirty_memory_mb(self, branch_id: str) -> Optional[float]:
        """Soft-dirty anonymous memory of the fork's process tree, via PAGEMAP_SCAN."""
        with self._state_lock:
            branch = self._live_branches.get(branch_id)
        pid = branch.pid if branch is not None else 0
        if pid <= 0:
            return None
        return _tree_dirty_mb(pid)

    def _core_promote_snapshot(self, branch_id: str, snapshot_id: str) -> bool:
        # The checkpoint takes the virtual node's id, so the controller id and
        # the Waypoint checkpoint id stay the same.
        sid, _ = self._snapshot_waypoint(branch_id, park=False, snapshot_id=snapshot_id)
        if sid is None:
            return False
        self.list_branches()
        return True

    def _core_park_branch(self, branch_id: str) -> tuple[Optional[str], float]:
        return self._snapshot_waypoint(branch_id, park=True)

    def _core_cleanup(self) -> bool:
        logger.info("Shutting down Waypoint environment...")
        preserve = (
            None if self.preserve_session is None
            else {"WAYPOINT_PRESERVE_SESSION_ON_CLEANUP": "true" if self.preserve_session else "false"}
        )
        try:
            self._waypoint(
                ["cleanup", self.session_id],
                check=True,
                env_overrides=preserve,
            )
            return True
        except subprocess.CalledProcessError as e:
            logger.error(f"Waypoint cleanup failed: {e}")
            logger.info("Attempting force cleanup...")
            try:
                self._waypoint(
                    ["cleanup", self.session_id, "--force"],
                    check=True,
                    env_overrides=preserve,
                )
                return True
            except subprocess.CalledProcessError as e:
                logger.error(f"Waypoint force cleanup failed: {e}")
                return False

    def _core_exec(
        self,
        command: List[str] | str,
        timeout: Optional[float],
        branch_id: str,
    ) -> tuple[int, str, str]:
        return self._exec_raw(branch_id, command, timeout)

    def _core_fork(
        self,
        snapshot_id: str,
        requested_ids: List[Optional[str]],
    ) -> List[tuple[WaypointFork, float]]:
        """
        Materialize Waypoint forks in parallel.

        Validation, controller registration, and benchmarking are handled by
        ``ForkableEnvironmentManager.fork``; concurrent subprocess execution
        and output parsing remain backend primitives.
        """
        def materialize(fork_id: Optional[str]) -> Optional[tuple[WaypointFork, float]]:
            args = ["fork", self.session_id, snapshot_id]
            if fork_id:
                args += ["--id", fork_id]
            start = time.time()
            try:
                proc = self._waypoint(
                    args,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=True,
                )
            except subprocess.CalledProcessError as e:
                logger.error(f"Waypoint fork failed: {_cpe_detail(e)}")
                return None
            elapsed = time.time() - start
            fork = self._parse_fork_line(proc.stdout, snapshot_id)
            if fork is None:
                logger.error(f"Could not parse fork output: {proc.stdout!r}")
                return None
            return fork, elapsed

        results: List[tuple[WaypointFork, float]] = []
        # Different forks take different Waypoint locks, so materialization is
        # safe to run concurrently.
        with ThreadPoolExecutor(max_workers=min(len(requested_ids), 16)) as pool:
            for outcome in pool.map(materialize, requested_ids):
                if outcome is None:
                    continue
                results.append(outcome)
        return results

    def _exec_raw(self, fork_id: str, command: List[str] | str,
                  timeout: Optional[float] = None) -> tuple[int, str, str]:
        """One `waypoint exec` in a fork's persistent shell -> (rc, stdout, stderr)."""
        if not self.session_id:
            return -1, "", "No session_id available"

        cmd_str = command if isinstance(command, str) else shlex.join(command)

        try:
            proc = self._waypoint(
                ["exec", self.session_id, fork_id, "--", cmd_str],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                check=False,
            )
            return proc.returncode, proc.stdout, proc.stderr
        except subprocess.TimeoutExpired as e:
            out = e.stdout or ""
            err = (e.stderr or "") + f"\n[timeout after {timeout}s]"
            logger.error(f"Waypoint exec timeout: {e}")
            return -2, out, err  # -2 = TIMEOUT; -1 = backend failure
        except Exception as e:
            logger.error(f"Waypoint exec failed: {e}")
            return -1, "", str(e)

    def _core_copy(
        self,
        branch_id: str,
        host_path: str,
        env_path: str,
        into: bool,
    ) -> tuple[bool, str]:
        """One `waypoint cp` between the host and a live fork.

        Waypoint performs the copy from inside the fork's namespaces, so the
        in-fork path resolves in the fork's own filesystem view: an absolute
        symlink cannot redirect the transfer at the host. It also takes the
        fork's operation lock, so the copy cannot interleave with a snapshot
        that would move the fork to a new pid.
        """
        if not self.session_id:
            return False, "No session_id available"

        # Absolutize the host side against *our* cwd before handing it over:
        # `_run_waypoint` runs the binary with cwd=STATEFORK_ROOT, so a relative
        # path from the caller would otherwise be resolved inside the StateFork
        # checkout -- silently, since the copy still succeeds and reports 0.
        host_path = os.path.abspath(host_path)

        fork_ref = f"{branch_id}:{env_path}"
        args = (
            ["cp", self.session_id, host_path, fork_ref]
            if into
            else ["cp", self.session_id, fork_ref, host_path]
        )
        try:
            self._waypoint(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            return True, ""
        except subprocess.CalledProcessError as e:
            return False, _cpe_detail(e)
        except Exception as e:
            return False, str(e)

    def _core_discard_branch(self, branch_id: str) -> bool:
        """Destroy one Waypoint fork and its private layers."""
        try:
            self._waypoint(
                ["destroy", self.session_id, branch_id],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
        except subprocess.CalledProcessError as e:
            logger.error(
                f"Waypoint destroy of branch {branch_id} failed: {_cpe_detail(e)}"
            )
            return False
        return True

    def _core_diff_snapshots(
        self,
        from_snapshot_id: str,
        to_snapshot_id: str,
        directory: Optional[str],
    ) -> Optional[SnapshotDiff]:
        """`waypoint diff`: reads two checkpoints, needs no live fork."""
        args = ["diff", self.session_id, from_snapshot_id, to_snapshot_id]
        if directory is not None:
            args += ["--dir", directory]
        payload = self._waypoint_json(args)
        if not isinstance(payload, dict):
            return None
        return self._parse_diff(payload, from_snapshot_id, to_snapshot_id)

    def _core_blame(self, snapshot_id: str, path: str) -> Optional[PathBlame]:
        """`waypoint blame`: reads the checkpoint and its ancestors, needs no live fork."""
        payload = self._waypoint_json(["blame", self.session_id, snapshot_id, path])
        if not isinstance(payload, dict):
            return None
        return self._parse_blame(payload, snapshot_id, path)

    def sync_snapshot_tree(self) -> int:
        """
        Hydrate the snapshot tree from the session's checkpoint DAG on disk.

        `waypoint list --json` reports every checkpoint with its parent, so a
        manager attaching to an existing session inherits that history instead
        of starting from a blank tree (without this, sealing a fork created by
        someone else would produce a node whose parent is unknown -- forkable,
        but invisible in print_snapshot_tree()). Locally known nodes are left
        untouched. Returns the number of nodes added.
        """
        try:
            proc = self._waypoint(
                ["list", self.session_id, "--json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            listing = json.loads(proc.stdout)
        except subprocess.CalledProcessError as e:
            logger.error(f"Waypoint list failed: {_cpe_detail(e)}")
            return 0
        except json.JSONDecodeError as e:
            logger.error(f"Waypoint list returned invalid JSON: {e}")
            return 0

        entries = [c for c in (listing.get("checkpoints") or []) if c.get("id")]

        # Pass 1: create the nodes. Parents are not guaranteed to appear before
        # their children in the listing, so links are deferred to pass 2.
        added = 0
        for entry in entries:
            cid = entry["id"]
            self._register_snapshot_resource(cid, cid)
            with self._state_lock:
                known = cid in self.snapshot_graph
            if not known:
                self._record_snapshot_node(
                    SnapshotNode(
                        snapshot_id=cid,
                        parent_id=entry.get("parent_id") or None,
                    )
                )
                added += 1

        # Pass 2: link children (skipping parents outside this graph, and
        # tolerating a re-sync of nodes that are already linked).
        with self._state_lock:
            for entry in entries:
                node = self.snapshot_graph[entry["id"]]
                if node.parent_id and node.parent_id in self.snapshot_graph:
                    siblings = self.snapshot_graph[node.parent_id].children
                    if node.snapshot_id not in siblings:
                        siblings.append(node.snapshot_id)

        if added:
            logger.info(f"Hydrated {added} checkpoint(s) from session {self.session_id}.")
        return added

    def _core_list_branches(self) -> Optional[List[WaypointFork]]:
        """Read Waypoint's live-fork registry from ``waypoint list --json``."""
        try:
            proc = self._waypoint(
                ["list", self.session_id, "--json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )
            listing = json.loads(proc.stdout)
        except subprocess.CalledProcessError as e:
            logger.error(f"Waypoint list failed: {_cpe_detail(e)}")
            return None
        except json.JSONDecodeError as e:
            logger.error(f"Waypoint list returned invalid JSON: {e}")
            return None

        refreshed: List[WaypointFork] = []
        for entry in listing.get("forks") or []:
            fork_id = entry.get("id")
            if not fork_id:
                continue
            with self._state_lock:
                known = self._live_branches.get(fork_id)
            refreshed.append(
                WaypointFork(
                    id=fork_id,
                    base_snapshot_id=(
                        entry.get("base_checkpoint_id")
                        or (known.base_snapshot_id if known else "")
                    ),
                    status=entry.get("status", "running"),
                    pid=entry.get("pid", 0),
                    socket=entry.get("socket_path", ""),
                    restore_duration=(
                        entry.get("restore_duration")
                        or (known.restore_duration if known else None)
                    ),
                )
            )
        return refreshed

    @staticmethod
    def _parse_diff(payload: Dict[str, Any], from_snapshot_id: str, to_snapshot_id: str) -> SnapshotDiff:
        """Map `waypoint diff` JSON onto :class:`SnapshotDiff`."""
        filesystem = payload.get("filesystem") or {}
        return SnapshotDiff(
            from_snapshot_id=payload.get("from") or from_snapshot_id,
            to_snapshot_id=payload.get("to") or to_snapshot_id,
            directory=filesystem.get("target_dir", ""),
            paths=[
                PathChange(
                    path=record["path"],
                    change_type=record.get("change_type", ""),
                    file_type=record.get("file_type", ""),
                    from_file_type=record.get("from_file_type", ""),
                    to_file_type=record.get("to_file_type", ""),
                )
                for record in filesystem.get("records") or []
                if record.get("path")
            ],
            processes=[
                ProcessChange(
                    pid=int(record.get("pid") or 0),
                    change_type=record.get("change_type", ""),
                    process=dict(record.get("process") or {}),
                    changes=list(record.get("changes") or []),
                )
                for record in payload.get("processes") or []
            ],
            shell=list((payload.get("shell") or {}).get("records") or []),
        )

    @staticmethod
    def _parse_blame(payload: Dict[str, Any], snapshot_id: str, path: str) -> PathBlame:
        """Map `waypoint blame` JSON onto :class:`PathBlame`."""
        return PathBlame(
            path=payload.get("target_path") or path,
            snapshot_id=payload.get("target_checkpoint_id") or snapshot_id,
            revisions=[
                PathRevision(
                    snapshot_id=record.get("checkpoint_id", ""),
                    change_type=record.get("change_type", ""),
                    diff=list(record.get("line_by_line_diff") or []),
                )
                for record in payload.get("blamed_checkpoints") or []
            ],
        )

    @staticmethod
    def _parse_fork_line(output: str, base_checkpoint: str) -> Optional[WaypointFork]:
        """Parse a `waypoint fork` line: `<id> pid=<p> socket=<s> duration=<d> [...]`."""
        lines = [ln for ln in output.strip().splitlines() if ln.strip()]
        if not lines:
            return None
        fields = lines[-1].split()
        kv = {}
        for field in fields[1:]:
            key, sep, value = field.partition("=")
            if sep and key not in kv:  # first occurrence wins over breakdown fields
                kv[key] = value
        try:
            pid = int(kv.get("pid", "0"))
        except ValueError:
            pid = 0
        return WaypointFork(
            id=fields[0],
            base_snapshot_id=base_checkpoint,
            pid=pid,
            socket=kv.get("socket", ""),
            restore_duration=kv.get("duration"),
        )


class WaypointBuildManager(WaypointAttachManager):
    """
    WaypointBuildManager is a specialized Waypoint EnvironmentManager that builds a new session.

    It owns the session, so garbage collection cleans it up. ``cmd_prefix``,
    ``sessions_dir`` and ``preserve_session`` are as on the attach manager and
    apply to the build too.
    """
    def __init__(self,
                 dockerfile_dir: str = ".",
                 build: bool = True,
                 decider: Optional[Decider] = None,
                 *,
                 cmd_prefix: Optional[str] = None,
                 sessions_dir: Optional[str] = None,
                 preserve_session: Optional[bool] = None,
                 ):
        # Validate policy before `build` / `init` creates a session.
        self._validate_decider(decider)
        # Probe before creating anything so an incompatible binary cannot
        # leave a half-built session behind.
        _assert_supports_forking()

        if dockerfile_dir is None:
            target_dir = os.getcwd()
        else:
            target_dir = os.path.abspath(dockerfile_dir)

        logger.info("Creating a new Waypoint session...")
        if not build:
            # --shell starts the live `main` fork; without it the session has
            # no process to checkpoint or exec into.
            init_process = _run_waypoint(
                ["init", target_dir, "--shell", "--quiet"],
                cmd_prefix=cmd_prefix,
                env_overrides=_sessions_dir_env(sessions_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )

            output = init_process.stdout.strip()
            try:
                sid, self._work_dir = output.split(",", 1)
            except ValueError:
                raise RuntimeError(f"Unexpected output format: {output}")
        else:
            init_process = _run_waypoint(
                ["build", target_dir, "--quiet"],
                cmd_prefix=cmd_prefix,
                env_overrides=_sessions_dir_env(sessions_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=True,
            )

            output = init_process.stdout.strip()
            try:
                sid, self._work_dir, _ = output.split(",", 2)
            except ValueError:
                raise RuntimeError(f"Unexpected output format: {output}")

        logger.info(f"New session {sid} with work directory '{self._work_dir}' created.")

        super().__init__(
            session_id=sid,
            decider=decider,
            owns_session=True,
            cmd_prefix=cmd_prefix,
            sessions_dir=sessions_dir,
            preserve_session=preserve_session,
        )

        # Attach the new WaypointCalculator to this session's checkpoint store
        checkpoints_dir = os.path.abspath(os.path.join(self._work_dir, "..", "checkpoints"))
        self._stats.attach_size_calculator(WaypointCalculator(checkpoints_dir, "upper", name="FILESYSTEM"))
        self._stats.attach_size_calculator(WaypointCalculator(checkpoints_dir, "criu", name="MEMORY"))

    @property
    def work_dir(self) -> str:
        """The session's canonical overlay mountpoint.

        **Not a host-side file transfer target.** Every fork — ``main``
        included — re-mounts its own private overlay at this same path inside
        its own mount namespace, with propagation disabled, so on the host this
        directory is empty. Copying into it succeeds (``cp`` returns 0) while no
        sandbox can see the result, and reading from it finds nothing. Use
        :meth:`copy_in` / :meth:`copy_out` (or the ``*_branch`` variants) to move
        files between the host and a fork.

        Kept for diagnostics and for locating the session's checkpoint store.
        """
        return self._work_dir
