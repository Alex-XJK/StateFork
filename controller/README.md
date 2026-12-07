# 🌟 StateFork Controller 

## 🔧 Developer Guide

### Design Overview
1. Template Method Pattern
  - Base manager classes (e.g., `EnvironmentManager` and its subclasses)
  - The base class defines the overall workflow, while subclasses implement only the core logic steps. This ensures consistent process flow and reduces code duplication.
2. Factory Method Pattern
  - `create_env_manager` function in `__init__.py`
  - Centralizes the creation of different environment manager instances. Developers can register new manager types and instantiate them through a single interface, improving extensibility.
3. Strategy Pattern
  - **`Decider`** components choose physical vs virtual snapshots at each branch point
  - **`Calculator`** components (e.g., for benchmarking) attach to managers for storage/size measurement
  - Both are interchangeable strategies: managers keep the same workflow while policies or calculators vary.
4. Iterator Pattern
  - Benchmarking components (e.g., `BenchmarkStats`)
  - Used when iterating over a collection of attached `Calculators` to perform operations. This pattern provides a uniform way to access and process multiple strategies or components.

These patterns help keep the codebase modular, extensible, and easy to maintain for future development.


## 🧱 User Guide

### ⚙️ Env Manager
All controllers implement `EnvironmentManager`, which provides the common snapshot/restore capability. Backends with
real concurrent materialization additionally implement `ForkableEnvironmentManager`.

The usage of these controllers is well-documented in the `EnvironmentManager` base class, utilizing IDE-supported docstrings.
They are:
- `.snapshot()`: Create a snapshot of the current environment and return a unique identifier for the snapshot.
- `.restore(snapshot_id: str)`: Restore the environment to a specific snapshot and returns True if successful.
- `.cleanup()`: Clean up all containers and snapshots created by the controller instance.
- `.exec_command(command)`: Execute a command in the managed environment. Commands are logged for virtual snapshot replay, and their elapsed time accumulates for decider policies.
- `.copy_in(host_src, path)` / `.copy_out(path, host_dst)`: Copy a file or directory between the host and the environment (Waypoint `cp`). Relative host paths resolve against the caller's working directory. A copy is **not** a replayable command, so backends that support it should be driven with physical snapshots.
- `.diff_snapshots(from_id, to_id, directory=None)` / `.blame(snapshot_id, path)`: Read-only queries on physical snapshots (Waypoint `diff` / `blame`). `diff_snapshots` returns a `SnapshotDiff` with the changed paths (`PathChange`), processes (`ProcessChange`) and shell state (`shell`); `blame` returns a `PathBlame` listing the snapshots that changed `path` on the way to `snapshot_id` (`PathRevision`, with unified-diff lines). Both return `None` for an unknown or virtual snapshot, or when the backend does not support them. They lock no branch and need no live environment. `scripts/diff_blame_demo.py` checks both end to end on any backend (`--method`); on a backend that does not implement them it checks the `None` results and skips the rest.

`create_env_from_snapshot()` was removed from the common contract. Creating a new process or container is a backend
implementation detail of `restore()`; creating an additional independently live environment is the separate `fork()`
capability.

### 🔀 Physical vs Virtual Snapshots

`EnvironmentManager.snapshot()` consults the attached **`Decider`** before calling backend-specific logic:

| Type | On `snapshot()` | On `restore()` |
|------|-----------------|----------------|
| **Physical** | Calls `_core_snapshot()`; stores a real backend checkpoint | Calls `_core_restore()` once |
| **Virtual** | Assigns a lightweight id; stores `replay_commands` copied from the command log since the parent | Restores the nearest **physical** ancestor, then replays commands from each virtual node on the path (parent → child) |

The snapshot tree (`snapshot_graph`) tracks parent/child links and whether each node is virtual. Virtual nodes appear in `print_snapshot_tree()` like any other branch point; only restore behavior differs.

**Decider types** (`decider/`): `AlwaysTrueDecider` (default, always physical), `AlwaysFalseDecider` (always virtual), `RandomDecider`, and `ThresholdDecider` (physical when cumulative exec time since the last physical snapshot exceeds a threshold). `CostAwareDecider` sets that threshold from the measured cost of this manager's physical snapshots, and promotes a virtual snapshot to a physical one after a restore replays it for at least that long. Sequential managers accept these strategies. A `ForkableEnvironmentManager` accepts them only when it sets `supports_virtual_snapshots` (Waypoint does), and only for linear use: one live branch advancing at a time and moved with `restore()`. `fork()` still needs a physical snapshot; concurrent virtual-snapshot policy is deferred.

**Command tracking:** Between snapshots, `exec_command()` appends each command to `_command_log` and adds wall-clock time to `_cumulative_exec_time`. After a **physical** snapshot, cumulative exec time is reset to zero. After a **virtual** snapshot, cumulative time is retained (it still contributes to replay cost on restore). The command log is cleared after every snapshot so each virtual node stores only the commands since its parent.


### 🧩 Controller Helper
All `EnvironmentManager` subclass instance also provides a series of helper methods to assist with common tasks.

The usage of these controllers is well-documented in the `EnvironmentManager` base class, utilizing IDE-supported docstrings.
They are:
- attribute `.backend`: Get the name of the backend used by the controller instance.
- attribute `.current_snapshot`: Get the current snapshot ID of the controller instance.
- `.list_snapshots()`: List all snapshots created by the controller instance.
- `.print_snapshot_tree()`: Print a thread-safe tree view of all snapshots and live branch positions.

### 🍴 Concurrent Forking (`ForkableEnvironmentManager`)

The fork-based Waypoint backend can keep **multiple live instances of one snapshot** running at once.
A *fork* is a running copy (own filesystem layer, own process tree, own shell).

The inherited Template Methods retain their common meaning: `.snapshot()` and `.exec_command()` act on the
current branch (`.current_branch_id`, initially `main`). Named-branch operations belong to the stronger capability,
so clients can depend on `ForkableEnvironmentManager` rather than detecting a concrete Waypoint class.

- `.snapshot()` seals the current fork (always physical in this first forkable implementation; the backend snapshot is a
  destructive dump + re-restore, so the fork resumes under a fresh PID — the registry auto-refreshes);
  `.snapshot_branch(f)` seals fork `f` — always physical, a child of `f`'s previous base in the tree.
- `.snapshot_branch(f, park=True)` / `.park_branch(f)`: **park** — seal *without resuming* (cheapest persist). The fork
  ceases to exist; its state survives as the snapshot and revives via `fork()`. Parking the current fork
  stashes it back to `main`; `main` itself cannot be parked.
- `.restore(id)`: move the current branch — the one **explicit macro**: `fork` the target, switch the
  pointer, `destroy` the departing fork. Its un-sealed state is **discarded by contract** — seal it first
  (`snapshot()`, or `park` for a lossless retire) to keep it; `main` stays live instead. Materialization
  happens before destruction, so a failed restore leaves the current environment untouched.
- `.exec_command(cmd)` runs in the current fork; `.exec_on_branch(f, cmd)` runs in fork `f`. Both feed
  branch-aware benchmark and command bookkeeping. Commands on **different forks run concurrently**;
  commands on the same fork serialize. A bare `exit` ends the fork's shell: Waypoint then reports the fork as
  `failed`, later commands and snapshots on it fail cleanly, and `discard_branch()` still removes it.
- `.copy_in_branch(f, host_src, path)` / `.copy_out_branch(f, path, host_dst)` transfer files with a named fork.
- `.fork(snapshot_id, n=1, ids=None)` is the **only bare materialization verb**: `n` live forks of a
  physical snapshot, returning backend-neutral `EnvironmentBranch` records. Waypoint enriches these as
  `WaypointFork(id, pid, socket, base_checkpoint, ...)` handles.
- `.discard_branch(branch_id)` kills a fork — state is lost (park for a lossless retire); refuses `main` and
  the current fork. `.list_branches()` / `.live_branches` inspect live forks. The earlier `destroy_fork`,
  `list_forks`, `live_forks`, and `current_fork_id` names remain compatibility aliases for now.
- Waypoint's `.sync_snapshot_tree()` hydrates the snapshot tree from the session's checkpoint DAG on disk. It runs
  automatically when a manager attaches, so **`waypoint_attach` to an existing session inherits its full
  history** (parent links included) instead of starting from a blank tree.
- Forkable managers reject non-`AlwaysTrueDecider` policies at construction unless they set `supports_virtual_snapshots` (Waypoint does, for linear use); `fork()` always needs a physical snapshot.
- A `WaypointAttachManager` shares the session with whoever created it: its `cleanup()` tears that session down for
  everyone, so only the owner of a session should call it. Garbage collection never does: only a manager that owns
  its session (`WaypointBuildManager`, or `owns_session=True`) cleans up when it is collected.
- `WaypointAttachManager(session_id, snapshot_on_attach=False)` attaches without the initial snapshot, for example to
  a session whose forks have all stopped (kept with `preserve_session=True`). `fork()`, the named-branch verbs,
  `diff_snapshots()`, `blame()` and `cleanup()` work; `snapshot()` and `exec_command()` fail until `restore()` makes a
  branch current.
- Per-manager settings, each overriding a process-wide variable when not `None`: `cmd_prefix`
  (`WAYPOINT_CMD_PREFIX`), `sessions_dir` (`WAYPOINT_SESSIONS_DIR`) and `preserve_session`
  (`WAYPOINT_PRESERVE_SESSION_ON_CLEANUP`, also a public attribute to set before `cleanup()`). The last two travel in
  the environment, so a sudo prefix must keep it (`sudo -n -E`). Several managers in one process can then use
  different settings without touching `os.environ`.
- `scripts/search_workflow_demo.py` runs the whole sequence end to end (build → prepare → fork N → score → seal the
  winner → next generation → backtrack → export → cleanup) and asserts each of these contracts; it doubles as the
  integration test for the Waypoint backend and requires root plus Waypoint v0.7.0+.

### 🧊 smolvm backend (`smolvm_build` / `smolvm_attach`)

[smolvm](https://github.com/smol-machines/smolvm) runs each environment as a hardware-isolated microVM
(KVM on Linux, Hypervisor.framework on macOS) and needs no root. A machine started `--branchable` backs its
guest RAM with a memfd, so a *running* machine can be **branched**: the child is a copy-on-write clone of
RAM, disks, processes, shell state and listening services, and both sides keep running. The backend is a
`ForkableEnvironmentManager` with the same verbs as Waypoint; the mapping onto the engine is:

| Mode | `snapshot()` | `fork()` / `restore()` | What is captured |
|------|--------------|------------------------|------------------|
| `live` (default) | freeze the branch's workload in place (SIGSTOP every PID but init and the exec session), branch a fresh child for the branch to continue on, thaw the child. The frozen machine **is** the immutable snapshot; nothing is written to disk. | `smolvm machine branch --from <frozen snapshot>` then thaw the child | files, RAM, process tree, PIDs, sockets, PTYs |
| `checkpoint` | `smolvm machine checkpoint` into a chunk-deduplicated store (a portable `.checkpoint`) | `smolvm machine create --from <checkpoint>` + `start --branchable` | the same, serialized; comparable to CRIU / Firecracker snapshots |

Notes:

- In `live` mode a branch's engine-side machine name changes at every seal (the old machine becomes the
  snapshot). Address branches by id; `SmolvmBranch.machine` is for diagnostics.
- `park_branch()` in `live` mode freezes the branch's own machine and keeps it as the snapshot (no copy).
- `smolvm_build` takes a registry image (`base_image`), not a Dockerfile; the default workload idles so the
  machine stays up. Pass `net=True` if the guest itself needs the network.
- `smolvm_attach` adopts an existing running machine as `main`; `cleanup()` deletes only machines this
  manager created and thaws the attached machine.
- Storage calculators report each snapshot's data directory (`SNAPSHOT_DISK`) and, in `live` mode, the
  proportional set size of each frozen snapshot's VMM process (`SNAPSHOT_MEMORY`), which splits shared
  copy-on-write pages fairly between a snapshot and its children.
- `scripts/smolvm_smoke.py` runs the fork workflow end to end without root;
  `scripts/benchmark_smolvm_grid.py` times snapshot / fork / restore on a memory x disk grid for this and the
  other backends.

### 🧪 Benchmark
You can enter the benchmark interface through the `.stats` attribute of any `EnvironmentManager` subclass instance.

#### Programmatic Usage
Use the `get_all_statistics()` method to retrieve all statistics, which returns a `BenchmarkResult` object containing 
the time and size statistics for various operations. Every entry also records the branch it ran on; forkable managers
add `fork`, `park`, and `copy` operations next to `snapshot`, `restore`, and `exec`. A sample output is shown below:
```python
BenchmarkResult(
    time={
        'snapshot': Statistics(
            count=6, total=0.738, mean=0.123, median=0.123, min=0.123, max=0.123, unit='seconds'
        ),
        'restore': Statistics(
            count=2, total=0.246, mean=0.123, median=0.123, min=0.123, max=0.123, unit='seconds'
        )
    },
    size={
        'FileSizeCalculator #1': Statistics(
            count=7, total=2048, mean=1024, median=1024, min=512, max=1536, unit='bytes'
        ),
        'ImageCalculator #1': Statistics(
            count=3, total=2048, mean=1024, median=1024, min=512, max=1536, unit='bytes'
        )
    }
)
```

#### Formatted String Usage
We also provide many helper functions to format the statistics into human-readable strings. 

For example, the methods of `print_stats()`, `print_history()`, and `print_size_details()` can be used to retrieve 
formatted strings that summarize different aspects of the statistics at different levels of granularity. 
