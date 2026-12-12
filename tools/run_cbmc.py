"""Run CBMC on a function.

Usage:
    % avocado-run-cbmc --function <FUNCTION_NAME> \
                       --file <PATH_TO_C_FILE> \
                       [-I <PATH_TO_INCLUDE_DIR(S)>]...
"""

import argparse
import dataclasses
import fcntl
import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from functools import cache
from pathlib import Path

from loguru import logger

from tools.construct_call_graph import construct_call_graph
from tools.util import (
    build_stub_index,
    get_in_file_callees_for,
    get_stub_paths_for,
    get_unstubbed_external_callees_for,
    resolve_parent,
    run_command,
)
from tools.util.callgraph import CallGraph
from tools.util.vacuity_check_result import VacuityCheckResult

# Character budget for failure responses. The harness persists full tool output to a file but
# previews only the head inline, so we keep responses bounded (a pathological CBMC run can
# emit hundreds of MB) and lead with the FAILURE lines (see `_format_failure_response`) so
# the verdict survives that head-only preview rather than being buried in the stdout tail.
_MAX_RESPONSE_CHARS = 100_000

# Of the budget left after the header, the leading FAILURE lines, and section labels, this
# fraction is given to the stdout tail; the remainder goes to the stderr tail.
_STDOUT_TAIL_SHARE = 0.7

_DISABLE_MACRO_FLAGS = [
    "-D__NO_CTYPE"  # for ctype.h
]

# 10-minute timeout.
_DEFAULT_RUN_CBMC_TIMEOUT_SEC = 600

# goto-cc is fast; if it hasn't finished in this many seconds, the input is almost
# certainly pathological and should be treated as uncompilable.
_GOTO_CC_TIMEOUT_SEC = 30

# GNU `timeout(1)` convention: distinguishes a timeout from a CBMC verification failure
# both in the CLI exit code and in the JSONL invocation log.
_TIMEOUT_RETURNCODE = 124

# `--unwind` argument to CBMC.
_CBMC_UNWIND = 5

# `--depth` argument to CBMC.
_CBMC_DEPTH = 200

# Cap on how many pipeline subprocesses (`goto-cc`, `goto-instrument`, `cbmc`) may run at once,
# shared by all processes of one user that have the same temporary directory (see `_SLOT_DIR`).
# It is not host-wide: separate containers, or process trees with different `TMPDIR` values, each
# get their own cap. Pipelines are spawned concurrently both within a process (mutants of one
# function run in a thread pool) and across processes (for example, several `avocado-run-cbmc`
# invocations at once), and without a shared bound the product of those fan-outs could
# oversubscribe the machine, turning slow-but-decidable CBMC runs into timeouts. See
# `max_concurrent_subprocesses` for how the cap is chosen and `run_shell_command` for how it is
# enforced.
_MAX_CONCURRENT_SUBPROCESSES_ENV_VAR = "AVOCADO_MAX_CONCURRENT_CBMC"
_DEFAULT_MAX_CONCURRENT_SUBPROCESSES = 32

# Directory of the slot files that enforce the cap. It is shared by every process of this user
# that has the same temporary directory, which is the whole container under Docker.
_SLOT_DIR = Path(tempfile.gettempdir()) / f"avocado-cbmc-slots-{os.getuid()}"

# How often the caller at the head of the queue for a subprocess slot checks whether a slot has
# become free.
_SLOT_POLL_SEC = 0.1

# How often a caller that is waiting for a subprocess slot logs a warning that it is still waiting.
_SLOT_WAIT_WARNING_SEC = 60

# Seconds of CPU time, beyond its timeout, that a pipeline subprocess may use. See
# `run_shell_command`.
_CPU_LIMIT_GRACE_SEC = 10

# The file that lists this process's cgroups, and the directory where the cgroup v2 hierarchy is
# mounted.
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")
_CGROUP_ROOT = Path("/sys/fs/cgroup")


@cache
def max_concurrent_subprocesses() -> int:
    """Return the cap on how many pipeline subprocesses may run at once.

    The cap is the number of CPUs available to this process (its CPU affinity, further limited by
    the CPU quota of its cgroup, as `docker run --cpus` sets), further limited by
    `AVOCADO_MAX_CONCURRENT_CBMC` if that environment variable is set to a non-empty value, and
    otherwise by `_DEFAULT_MAX_CONCURRENT_SUBPROCESSES`. The CPU count is not the only limit
    because each CBMC run can use a lot of memory, so on many-core hosts RAM rather than CPUs is the
    binding constraint; lower `AVOCADO_MAX_CONCURRENT_CBMC` if mutation runs exhaust RAM.

    Returns:
        int: The cap, which is at least 1.

    Raises:
        ValueError: If `AVOCADO_MAX_CONCURRENT_CBMC` is set to something other than a positive
            integer.
    """
    limit = _DEFAULT_MAX_CONCURRENT_SUBPROCESSES
    setting = os.environ.get(_MAX_CONCURRENT_SUBPROCESSES_ENV_VAR, "").strip()
    if setting:
        try:
            limit = int(setting)
        except ValueError:
            limit = 0
        if limit < 1:
            env_var = _MAX_CONCURRENT_SUBPROCESSES_ENV_VAR
            message = f"{env_var} must be a positive integer, not {setting!r}"
            raise ValueError(message)
    cpus = os.process_cpu_count() or 1
    quota = _cgroup_cpu_quota()
    if quota is not None:
        cpus = min(cpus, max(1, math.ceil(quota)))
    return min(cpus, limit)


def _cgroup_cpu_quota() -> float | None:
    """Return the number of CPUs' worth of time that this process's cgroups allow it, or None.

    The result is the smallest quota of this process's cgroup v2 cgroup and its ancestors, as a
    number of CPUs: the quota "150000 100000" in a `cpu.max` file is 1.5 CPUs. The result is None
    if none of those cgroups has a quota, or if the cgroup v2 hierarchy is not mounted at
    `_CGROUP_ROOT`.

    Returns:
        float | None: The smallest quota, as a number of CPUs, or None if there is none.
    """
    try:
        cgroup_lines = _PROC_SELF_CGROUP.read_text().splitlines()
    except OSError:
        return None
    # The cgroup v2 line has the form "0::/PATH", as in "0::/user.slice/session-3.scope".
    paths = [line.removeprefix("0::") for line in cgroup_lines if line.startswith("0::")]
    if not paths:
        return None
    quota: float | None = None
    directory = _CGROUP_ROOT / paths[0].lstrip("/")
    for cgroup in [directory, *directory.parents]:
        try:
            limit, period = (cgroup / "cpu.max").read_text().split()
            if limit != "max":
                cpus = int(limit) / int(period)
                quota = cpus if quota is None else min(quota, cpus)
        except (OSError, ValueError):
            pass
        if cgroup == _CGROUP_ROOT:
            break
    return quota


# What goto-instrument prints when `--replace-call-with-contract` names a function the compiled
# program does not contain. The call graph is read from the source text without preprocessing, so
# it also lists callees that the preprocessor removes (a call inside an `#ifdef` that is off).
_CALLEE_NOT_COMPILED = re.compile(r"Function '([^']+)' was not found in the GOTO program")

# One line of `goto-instrument --list-goto-functions`: `<name> /* <identifier>[, body not
# available] */`. A contract is listed under the function's name with a `contract::` identifier.
_LISTED_FUNCTION = re.compile(r"^(\S+) /\* (\S+?)(, body not available)? \*/$")


class CbmcStep(StrEnum):
    """Logical step in the CBMC verification pipeline.

    `run_cbmc` runs the pipeline as three logical steps; each maps to one or more
    underlying subprocess invocations. When a step fails, the result names the step
    so callers can distinguish e.g. a goto-cc compile rejection from a cbmc
    verification failure.
    """

    GOTO_CC = "goto-cc"
    GOTO_INSTRUMENT = "goto-instrument"
    CBMC = "cbmc"


@dataclass(frozen=True)
class PipelineVariant:
    """Which of the pipeline's variants a run used.

    `run_cbmc` first runs the plain pipeline and, when that fails in one of two recognisable
    ways, runs it again differently. A result says which variant produced it, so that a later
    run that must be comparable with it (the vacuity check) can be made the same way.

    Attributes:
        replace_self_call (bool): True iff a self-recursive function's own contract was
            substituted for its recursive calls (the recursion-inlining retry).
        prevent_macro_expansion (bool): True iff macros CBMC cannot model were disabled and the
            bundled C-library models were added (the missing-body retry).
    """

    replace_self_call: bool = False
    prevent_macro_expansion: bool = False


# How `RunCbmcResult` prints a proof that passed vacuously.
VACUOUS_VERDICT = "VACUOUS"


@dataclass(frozen=True)
class RunCbmcResult:
    """The outcome of running CBMC on a function.

    Attributes:
        function (str): The function under verification.
        failed_step (CbmcStep | None): The pipeline step that failed, or None on success.
        timed_out (bool): True iff any step hit the per-attempt timeout.
        returncode (int): 0 on success, `_TIMEOUT_RETURNCODE` on timeout, otherwise the
            exit code of the failing subprocess (cbmc's verification exit code when
            `failed_step` is CBMC).
        response (str): Printable summary — a success line or a truncated failure block.
        run_seconds (float): Total wall-clock seconds that the pipeline's subprocesses ran,
            excluding time spent waiting for a subprocess slot.
        wait_seconds (float): Total wall-clock seconds spent waiting for subprocess slots.
        vacuity_check_result (VacuityCheckResult | None): The result of the vacuity check on a run
            that passed, or None when no check was made (the run did not pass, or the caller did not
            ask for one, as for mutants).
        variant (PipelineVariant | None): The variant of the pipeline that produced this result,
            when it came from `run_cbmc`.
        no_contract (bool): True iff the pipeline passed but the function has no contract in the
            compiled program. CBMC then checks an empty contract, which nothing can violate, so
            such a pass proves nothing about the function and does not count as verified.
        contract_probe_failed (bool): True iff the pipeline passed but whether the function has a
            contract could not be determined, because `has_contract` could not compile or list the
            program. Unknown is not proof of a contract, so such a pass does not count as verified.
    """

    function: str
    failed_step: CbmcStep | None
    timed_out: bool
    returncode: int
    response: str
    run_seconds: float = 0.0
    wait_seconds: float = 0.0
    vacuity_check_result: VacuityCheckResult | None = None
    variant: PipelineVariant | None = None
    no_contract: bool = False
    contract_probe_failed: bool = False

    @property
    def cbmc_ran_successfully(self) -> bool:
        """True iff the full pipeline ran without any step failing or timing out.

        Note: This is *not* equivalent to a successful verification result. See
        `is_function_verified`.

        """
        return self.failed_step is None and not self.timed_out

    @property
    def is_function_verified(self) -> bool:
        """True iff the function for this verification run is successfully verified.

        A function is successfully verified if all components of the CBMC pipeline ran successfully,
        the return code is 0, the function is known to have a contract, and the vacuity check
        (when one was made) did not find the proof vacuous.
        """
        return (
            self.cbmc_ran_successfully
            and self.returncode == 0
            and not self.no_contract
            and not self.contract_probe_failed
            and not self.is_vacuous
        )

    @property
    def is_vacuous(self) -> bool:
        """True iff the pipeline passed but the vacuity check found that it proves nothing."""
        return self.vacuity_check_result is not None and self.vacuity_check_result.is_vacuous

    def __str__(self) -> str:
        """Return the string representation of this result, used for logging.

        Returns:
            str: The string representation of this result, used for logging.
        """
        if self.timed_out:
            return "TIMED_OUT"
        if self.failed_step:
            return f"{self.failed_step.value.upper()}_FAILED"
        if self.no_contract:
            return "NO_CONTRACT"
        if self.contract_probe_failed:
            return "CONTRACT_PROBE_FAILED"
        if self.is_vacuous:
            return VACUOUS_VERDICT
        if self.is_function_verified:
            return "PASS"
        return "FAIL"


@dataclass(frozen=True)
class _SubprocessResult:
    """Outcome of running one subprocess step.

    Attributes:
        step (CbmcStep): The logical step in the CBMC verification pipeline this subprocess belongs
            to.
        command (str): The shell command that was run.
        returncode (int): The subprocess exit code, or `_TIMEOUT_RETURNCODE` on timeout.
        stdout (str): Captured stdout (empty on timeout).
        stderr (str): Captured stderr (empty on timeout).
        timed_out (bool): True iff the subprocess hit the per-step timeout.
        timeout_sec (int): The per-step timeout that applied, for the timeout diagnostic.
    """

    step: CbmcStep
    command: str
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    timeout_sec: int = _DEFAULT_RUN_CBMC_TIMEOUT_SEC

    @property
    def succeeded(self) -> bool:
        """True iff the subprocess exited zero and did not time out."""
        return self.returncode == 0 and not self.timed_out


@dataclass(frozen=True)
class ShellCommandRun:
    """Outcome of `run_shell_command`.

    Attributes:
        completed (subprocess.CompletedProcess[str] | None): The finished subprocess, with its
            captured stdout and stderr, or None if it hit the timeout.
        run_seconds (float): Wall-clock seconds the subprocess ran.
        wait_seconds (float): Wall-clock seconds spent waiting for a subprocess slot before the
            subprocess was launched.
    """

    completed: subprocess.CompletedProcess[str] | None
    run_seconds: float
    wait_seconds: float


def run_shell_command(command: str, timeout: float, cwd: str | None = None) -> ShellCommandRun:
    """Run a shell command with `run_command`, once a subprocess slot is free.

    Every pipeline subprocess (`goto-cc`, `goto-instrument`, `cbmc`) should be run through this
    function. Then the number of them running at once, across all threads and all processes that
    share `_SLOT_DIR`, never exceeds `max_concurrent_subprocesses()` (or, if those processes
    disagree about the cap, the largest of their caps). A caller that releases a slot and asks for
    another has no advantage over callers that are already waiting, so a process that runs many
    commands back to back does not starve other processes. While a caller waits, it logs a warning
    every `_SLOT_WAIT_WARNING_SEC`
    seconds. The timeout starts once the subprocess is launched; waiting for a slot does not count
    against it. On timeout, the command and every process it started are killed.

    The command inherits the slot's locked file descriptor, so the slot stays held while the
    command or any descendant that keeps the descriptor is running, even if this process is killed
    first. So no `cbmc` keeps running without holding a subprocess slot. Such a command no longer
    has this process to enforce its timeout, so each process that the command starts is also
    limited to `timeout` plus `_CPU_LIMIT_GRACE_SEC` seconds of CPU time; that limit ends a
    CPU-bound process such as `cbmc`, and with it its hold on the slot. A process that the timeout
    applies to uses no more CPU time than wall-clock time (pipeline subprocesses are
    single-threaded), so the timeout ends it before the CPU limit does.

    Args:
        command (str): The shell command to run.
        timeout (float): Seconds after which the command and every process it started are killed.
        cwd (str | None): Working directory for the subprocess. When None, the subprocess
            inherits the current working directory.

    Returns:
        ShellCommandRun: The finished subprocess (or None on timeout), and how long it waited
            and ran.
    """
    cpu_limit = math.ceil(timeout) + _CPU_LIMIT_GRACE_SEC
    requested = time.monotonic()
    with _subprocess_slot() as slot_fd:
        launched = time.monotonic()
        completed = run_command(
            f"ulimit -t {cpu_limit}; {command}", timeout, cwd=cwd, pass_fds=(slot_fd,)
        )
        finished = time.monotonic()
    return ShellCommandRun(
        completed=completed,
        run_seconds=round(finished - launched, 3),
        wait_seconds=round(launched - requested, 3),
    )


@contextmanager
def _subprocess_slot() -> Generator[int]:
    """Hold one of the `max_concurrent_subprocesses()` subprocess slots for the `with` body.

    Each slot is an exclusive `flock` on a file in `_SLOT_DIR`. An `flock` belongs to an open file
    description, so it excludes other threads of this process as well as other processes, and the
    kernel releases it once every file descriptor for that open file description is closed, so a
    killed process never leaks a slot. The lock's file descriptor is inherited only by a
    subprocess it is passed to explicitly (as `run_shell_command` does); that subprocess and its
    descendants then keep the slot held until they close the descriptor or exit.

    Blocks until a slot is free. A caller first takes a blocking `flock` on the queue file in
    `_SLOT_DIR`, which makes it the head of the queue, and holds that lock until it has a slot.
    Only the head polls the slot files (every `_SLOT_POLL_SEC` seconds); every other waiter, in
    any process, sleeps in the kernel until it becomes the head. A caller that has just released
    a slot must also take the queue lock to get its next one, so the freed slot goes to the head,
    which was already waiting. The kernel hands the queue lock to its waiters in no fixed order,
    but no waiter has an advantage over another. While a caller waits, it logs a warning every
    `_SLOT_WAIT_WARNING_SEC` seconds.

    Yields:
        int: The slot's locked file descriptor, while the slot is held.

    Raises:
        PermissionError: If `_SLOT_DIR` is not a directory that this user owns and that no other
            user can write, since another user could then hold the slots or plant symbolic links.
    """
    _SLOT_DIR.mkdir(mode=0o700, exist_ok=True)
    slot_dir_status = os.lstat(_SLOT_DIR)
    if (
        not stat.S_ISDIR(slot_dir_status.st_mode)
        or slot_dir_status.st_uid != os.getuid()
        or slot_dir_status.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        # On a shared host another user can create this predictable path first. Refusing it is
        # safe; setting TMPDIR to a directory of this user's own gives the slots a new home.
        message = (
            f"{_SLOT_DIR} must be a directory that this user owns and no other user can write;"
            " if this user owns it, fix its permissions or remove it; otherwise set TMPDIR"
            " to a directory that only this user can write"
        )
        raise PermissionError(message)
    cap = max_concurrent_subprocesses()
    queue_fd = os.open(_SLOT_DIR / "queue", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with _warnings_while_waiting(cap):
            fcntl.flock(queue_fd, fcntl.LOCK_EX)
            slot_fd = _take_free_slot(cap)
    finally:
        os.close(queue_fd)
    try:
        yield slot_fd
    finally:
        os.close(slot_fd)


def _take_free_slot(cap: int) -> int:
    """Lock a free one of the given number of slot files, waiting until one is free.

    Polls the slot files every `_SLOT_POLL_SEC` seconds until one of them can be locked.

    Args:
        cap (int): The number of slot files.

    Returns:
        int: A file descriptor that holds an exclusive `flock` on a slot file. The caller must
            close it to release the slot.
    """
    slot_fds: list[int] = []
    taken: int | None = None
    try:
        # `extend` keeps the descriptors opened before an `os.open` that fails, so they are closed.
        slot_fds.extend(
            os.open(_SLOT_DIR / f"slot-{i}", os.O_RDWR | os.O_CREAT, 0o600) for i in range(cap)
        )
        while True:
            for slot_fd in slot_fds:
                with suppress(BlockingIOError):
                    fcntl.flock(slot_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    taken = slot_fd
                    return slot_fd
            time.sleep(_SLOT_POLL_SEC)
    finally:
        for slot_fd in slot_fds:
            if slot_fd != taken:
                os.close(slot_fd)


@contextmanager
def _warnings_while_waiting(cap: int) -> Generator[None]:
    """Log a warning every `_SLOT_WAIT_WARNING_SEC` seconds while the `with` body runs.

    Args:
        cap (int): The number of subprocess slots; used for diagnostics.

    Yields:
        None: While the warnings are being logged.
    """
    start = time.monotonic()
    done = threading.Event()

    def warn() -> None:
        while not done.wait(_SLOT_WAIT_WARNING_SEC):
            logger.warning(
                f"waited {time.monotonic() - start:.0f} seconds so far for one of the {cap} CBMC"
                f" subprocess slots in {_SLOT_DIR}; other CBMC runs hold them all. To list the"
                f" processes that have the slot files open, run: fuser -v {_SLOT_DIR}/slot-*"
            )

    threading.Thread(target=warn, name="slot-wait-warnings", daemon=True).start()
    try:
        yield
    finally:
        done.set()


def main() -> None:
    """Run CBMC on a function."""
    parser = argparse.ArgumentParser(
        description=(
            "Run CBMC on a function with loop unwinding = _CBMC_UNWIND, depth = _CBMC_DEPTH. "
            "Exits with status 0 on verification success. "
            "On success, additionally runs mutation testing, which re-runs the full CBMC "
            "pipeline once per mutant (sequentially, up to a 10-minute timeout each); this can "
            "take several minutes, during which the tool is mostly silent. This is expected, "
            "not a hang -- do not interrupt the process. Consider running it in the background "
            "and polling for completion."
        )
    )
    parser.add_argument("--function", required=True, help="Name of the function to verify.")
    parser.add_argument("--file", required=True, help="Path to the C file defining the function.")
    parser.add_argument(
        "-I",
        "--include-dir",
        action="append",
        default=[],
        dest="include_dirs",
        metavar="DIR",
        help="Directory to add to the include search path. May be repeated.",
    )
    args = parser.parse_args()

    # Tee mutation-testing compile failures into a file. Leaves loguru's default stderr sink
    # untouched; the filter keys on the warning emitted by `_verify_mutant` in
    # tools/util/mutation.py.
    logger.add(
        "mutation_compile_failures.log",
        level="WARNING",
        filter=lambda record: "failed to compile" in record["message"],
    )

    result = run_cbmc(
        function_to_verify=args.function,
        file_containing_function_to_verify=args.file,
        include_dirs=args.include_dirs,
    )
    print(result.response)
    sys.exit(result.returncode)


def run_cbmc(
    function_to_verify: str,
    file_containing_function_to_verify: str,
    include_dirs: list[str] | None = None,
    call_graph: CallGraph | None = None,
    timeout_sec: int = _DEFAULT_RUN_CBMC_TIMEOUT_SEC,
    variant: PipelineVariant | None = None,
) -> RunCbmcResult:
    """Run CBMC on the given function with loop unwinding = `_UNWIND`, depth = `_DEPTH`.

    The pipeline is split into three logical steps — `goto-cc`, `goto-instrument`, and
    `cbmc` — each run as its own subprocess so that failures can be attributed to a
    specific step. Up to three pipeline attempts are made: an initial run, a retry
    when an apparent recursive-inlining error is detected, and a retry when a missing
    callee body is detected. The timeout is per CBMC subprocess attempt, not a total
    budget; a timeout in any single step terminates the whole call.

    The pipeline's subprocesses run in a fresh private temporary directory, which receives the
    intermediate `<function>.goto` / `checking-<function>-contracts.goto` files and is removed
    afterward. Therefore, concurrent calls (even for the same function, as in mutation testing)
    never clobber one another's intermediates, and no files are left in the caller's working
    directory. Relative paths in the arguments are interpreted relative to the caller's working
    directory, as usual.

    Args:
        function_to_verify (str): Name of the function to verify.
        file_containing_function_to_verify (str): Path to the C file defining the function. A
            symlink is not followed, so a quoted `#include` is looked up in the directory that
            contains the symlink.
        include_dirs (list[str] | None): Directories to add to the C preprocessor's include
            search path. Forwarded to `goto-cc` as `-I` flags.
        call_graph (CallGraph | None): When provided, this pre-built call graph is used instead
            of parsing `file_containing_function_to_verify`. Callers that verify many variants of
            one source (e.g. mutation testing, where every mutant shares the original's call
            graph) can build it once and pass it in, which both avoids redundant parsing and keeps
            the non-thread-safe tree-sitter parser out of concurrent code paths. When None, the
            call graph is constructed from the source file as usual.
        timeout_sec (int): Per-subprocess timeout in seconds. Defaults to
            `_DEFAULT_RUN_CBMC_TIMEOUT_SEC`; callers that only need a quick verdict (e.g. mutation
            feedback for the agent) can pass a smaller budget. A timed-out run is reported as such
            and is never mistaken for a verification result.
        variant (PipelineVariant | None): When given, the pipeline is run exactly once, in this
            variant, and nothing is retried. The vacuity check passes the variant of the run it
            is checking: its own run fails by design, and a failure must not be allowed to
            trigger a retry that would judge a different pipeline from the one that passed.

    Returns:
        RunCbmcResult: The outcome of the run, naming the failed step (if any) and carrying
            a printable response and the relevant exit code.
    """
    with tempfile.TemporaryDirectory(prefix="avocado-cbmc-") as scratch_dir:
        return _run_cbmc_in_directory(
            function_to_verify,
            file_containing_function_to_verify,
            include_dirs,
            call_graph,
            scratch_dir,
            timeout_sec,
            variant,
        )


def _run_cbmc_in_directory(
    function_to_verify: str,
    file_containing_function_to_verify: str,
    include_dirs: list[str] | None,
    call_graph: CallGraph | None,
    cwd: str,
    timeout_sec: int,
    variant: PipelineVariant | None,
) -> RunCbmcResult:
    """Run CBMC on the given function as `run_cbmc` does, but run every subprocess in `cwd`.

    Args:
        function_to_verify (str): Name of the function to verify.
        file_containing_function_to_verify (str): Path to the C file defining the function.
        include_dirs (list[str] | None): Directories forwarded to `goto-cc` as `-I` flags.
        call_graph (CallGraph | None): A pre-built call graph, or None to construct one.
        cwd (str): Working directory for every subprocess in the pipeline.
        timeout_sec (int): Per-subprocess timeout in seconds.
        variant (PipelineVariant | None): When given, the only variant of the pipeline to run.

    Returns:
        RunCbmcResult: The outcome of the run.
    """
    # The pipeline's commands are executed relative to `cwd`, so relative paths given by the
    # caller (which are relative to the process's working directory) must be resolved first. The
    # invocation log still records the path as the caller gave it. A symlinked source file is not
    # followed, so the preprocessor finds quoted `#include`s next to the symlink, as a compiler
    # given the symlink would, and as mutation testing, which writes mutants next to the symlink,
    # assumes.
    resolved_file = str(resolve_parent(file_containing_function_to_verify))
    include_dirs = [str(Path(d).resolve()) for d in include_dirs or []]

    if call_graph is None:
        path_to_raw_call_graph = construct_call_graph(file_containing_function_to_verify)
        call_graph = CallGraph(json.loads(Path(path_to_raw_call_graph).read_text(encoding="utf-8")))
    callees = get_in_file_callees_for(function_to_verify, call_graph)
    # Building the stub index is inexpensive for now (there is a single file).
    # Re-visit this if/when we have more stub files to parse.
    stub_index = build_stub_index()
    stub_paths = get_stub_paths_for(function_to_verify, call_graph, stub_index)
    nondet_callees = get_unstubbed_external_callees_for(function_to_verify, call_graph, stub_index)

    subprocess_results: list[dict] = []

    if variant is not None:
        if variant.replace_self_call:
            callees = get_in_file_callees_for(
                function_to_verify,
                call_graph,
                include_self=call_graph.is_self_recursive(function_to_verify),
            )
        result, _, _ = _run_pipeline(
            function_to_verify,
            callees,
            resolved_file,
            stub_paths=stub_paths,
            include_dirs=include_dirs,
            prevent_macro_expansion=variant.prevent_macro_expansion,
            subprocess_results=subprocess_results,
            cwd=cwd,
            timeout_sec=timeout_sec,
        )
        result = replace(result, variant=variant)
        _log_invocation(
            file_containing_function_to_verify, result, subprocess_results, nondet_callees
        )
        return result

    used = PipelineVariant()
    # Initial attempt.
    result, combined_stdout, combined_stderr = _run_pipeline(
        function_to_verify,
        callees,
        resolved_file,
        stub_paths=stub_paths,
        include_dirs=include_dirs,
        prevent_macro_expansion=False,
        subprocess_results=subprocess_results,
        cwd=cwd,
        timeout_sec=timeout_sec,
    )
    # First, check if the run was successful or if it timed out.
    if result.cbmc_ran_successfully or result.timed_out:
        result = _with_timings(replace(result, variant=used), subprocess_results)
        _log_invocation(
            file_containing_function_to_verify,
            result,
            subprocess_results,
            nondet_callees,
        )
        return result

    # Recursion-inlining retry.
    if has_recursion_inlining_error_message(function_to_verify, combined_stdout, combined_stderr):
        callees = get_in_file_callees_for(
            function_to_verify,
            call_graph,
            include_self=call_graph.is_self_recursive(function_to_verify),
        )
        used = replace(used, replace_self_call=True)
        result, combined_stdout, combined_stderr = _run_pipeline(
            function_to_verify,
            callees,
            resolved_file,
            stub_paths=stub_paths,
            include_dirs=include_dirs,
            prevent_macro_expansion=False,
            subprocess_results=subprocess_results,
            cwd=cwd,
            timeout_sec=timeout_sec,
        )

    # Missing-body retry if unsuccessful: re-run with macro expansion suppressed.
    if (
        not result.cbmc_ran_successfully
        and not result.timed_out
        and has_missing_body_for_callee_or_function_message(combined_stdout, combined_stderr)
    ):
        used = replace(used, prevent_macro_expansion=True)
        result, combined_stdout, combined_stderr = _run_pipeline(
            function_to_verify,
            callees,
            resolved_file,
            stub_paths=stub_paths,
            include_dirs=include_dirs,
            prevent_macro_expansion=True,
            subprocess_results=subprocess_results,
            cwd=cwd,
            timeout_sec=timeout_sec,
        )

    result = _with_timings(replace(result, variant=used), subprocess_results)
    _log_invocation(file_containing_function_to_verify, result, subprocess_results, nondet_callees)
    return result


def _with_timings(result: RunCbmcResult, subprocess_results: list[dict]) -> RunCbmcResult:
    """Return a copy of `result` whose timings are the totals over `subprocess_results`.

    Args:
        result (RunCbmcResult): The outcome of a `run_cbmc` call.
        subprocess_results (list[dict]): The records of every subprocess that call ran.

    Returns:
        RunCbmcResult: `result` with `run_seconds` and `wait_seconds` filled in.
    """
    return dataclasses.replace(
        result,
        run_seconds=round(sum(record["seconds"] for record in subprocess_results), 3),
        wait_seconds=round(sum(record["wait_seconds"] for record in subprocess_results), 3),
    )


def _run_pipeline(
    function_to_verify: str,
    callees: list[str],
    file_containing_function: str,
    stub_paths: list[str] | None,
    include_dirs: list[str] | None,
    prevent_macro_expansion: bool,
    subprocess_results: list[dict],
    cwd: str | None = None,
    timeout_sec: int = _DEFAULT_RUN_CBMC_TIMEOUT_SEC,
) -> tuple[RunCbmcResult, str, str]:
    """Run the goto-cc → goto-instrument → cbmc pipeline once.

    Each subprocess is run separately so the first failure (or timeout) can be attributed
    to its logical step. Subprocess results are appended to `subprocess_results` for the JSONL log.

    Args:
        function_to_verify (str): The function under verification.
        callees (list[str]): Callees of the function, used by `--replace-call-with-contract`.
        file_containing_function (str): The C source file containing the function.
        stub_paths (list[str] | None): Extra `.c` stub files compiled in alongside the source.
        include_dirs (list[str] | None): Directories forwarded to `goto-cc` as `-I` flags.
        prevent_macro_expansion (bool): When True, disable macros CBMC can't model and inject
            the bundled C-library models after contract enforcement.
        subprocess_results (list[dict]): Mutated in place by callee (_run_command). One dict per
            subprocess invocation is appended in-order. Used by `_log_invocation` to produce the
            JSONL row.
        cwd (str | None): Working directory for every subprocess, forwarded to `_run_step`. The
            pipeline's intermediate `.goto` files are written relative to this directory.
        timeout_sec (int): Per-subprocess timeout in seconds, forwarded to `_run_command`.

    Returns:
        tuple[RunCbmcResult, str, str]: The result of the pipeline plus the concatenated
            stdout and stderr across every subprocess that ran. The concatenated output is used by
            the retry triggers in `run_cbmc`.
    """
    # Each entry is (step, command, whether to drop the command's missing-body warnings).
    commands: list[tuple[CbmcStep, str, bool]] = [
        (
            CbmcStep.GOTO_CC,
            _get_goto_cc_command(
                function_to_verify,
                file_containing_function,
                stub_paths=stub_paths,
                include_dirs=include_dirs,
                prevent_macro_expansion=prevent_macro_expansion,
            ),
            False,
        ),
        (
            CbmcStep.GOTO_INSTRUMENT,
            _get_goto_instrument_unwind_command(_compiled_goto_file(function_to_verify)),
            False,
        ),
        # When the library is added later, contract enforcement warns about every library
        # function, such as `malloc`. Those warnings would lead the agent to write stubs that hide
        # CBMC's models. `cbmc` itself reports each callee that still lacks a body ("no body for
        # callee").
        (
            CbmcStep.GOTO_INSTRUMENT,
            _get_goto_instrument_contract_command(function_to_verify, callees),
            prevent_macro_expansion,
        ),
    ]
    if prevent_macro_expansion:
        # The library goes in only once the contract is enforced. Enforcing it on a binary that
        # already holds the library makes goto-instrument abort on the `__CPROVER_bool` locals of
        # the `malloc`, `free` and `read` models. `cbmc` would link the same models itself; adding
        # them here lets the second unwind cut the library's own loops at `_CBMC_UNWIND`, like the
        # function's.
        checking_goto = _checking_goto_file(function_to_verify)
        commands.extend(
            [
                (
                    CbmcStep.GOTO_INSTRUMENT,
                    _get_goto_instrument_add_library_command(checking_goto),
                    False,
                ),
                (
                    CbmcStep.GOTO_INSTRUMENT,
                    _get_goto_instrument_unwind_command(checking_goto),
                    False,
                ),
            ]
        )
    commands.append((CbmcStep.CBMC, _get_cbmc_check_command(function_to_verify), False))

    per_step_stdout = []
    per_step_stderr = []

    def record_output(
        subprocess_result: _SubprocessResult, drop_missing_body_warnings: bool
    ) -> None:
        """Append `subprocess_result`'s output, possibly without missing-body warnings."""
        stdout = subprocess_result.stdout
        stderr = subprocess_result.stderr
        if drop_missing_body_warnings:
            stdout = _drop_missing_body_warnings(stdout)
            stderr = _drop_missing_body_warnings(stderr)
        per_step_stdout.append(stdout)
        per_step_stderr.append(stderr)

    contract_command = _get_goto_instrument_contract_command(function_to_verify, callees)
    for step, command, drop_missing_body_warnings in commands:
        subprocess_result = _run_command(
            step, command, subprocess_results, cwd=cwd, timeout_sec=timeout_sec
        )
        record_output(subprocess_result, drop_missing_body_warnings)
        if command == contract_command:
            # A callee that the preprocessor removed is not in the compiled program, so its
            # contract cannot be substituted, and need not be: the function does not call it in
            # this build. Leave such callees out and run the step again.
            compiled_callees = list(callees)
            while not subprocess_result.succeeded and not subprocess_result.timed_out:
                missing = _CALLEE_NOT_COMPILED.search(
                    subprocess_result.stderr + subprocess_result.stdout
                )
                if missing is None or missing.group(1) not in compiled_callees:
                    break
                compiled_callees.remove(missing.group(1))
                subprocess_result = _run_command(
                    step,
                    _get_goto_instrument_contract_command(function_to_verify, compiled_callees),
                    subprocess_results,
                    cwd=cwd,
                    timeout_sec=timeout_sec,
                )
                record_output(subprocess_result, drop_missing_body_warnings)

        if not subprocess_result.succeeded:
            combined_stdout = "".join(per_step_stdout)
            combined_stderr = "".join(per_step_stderr)
            return (
                _result_from_failure(
                    function_to_verify,
                    subprocess_result,
                    combined_stdout,
                    combined_stderr,
                ),
                combined_stdout,
                combined_stderr,
            )

    return (
        RunCbmcResult(
            function=function_to_verify,
            failed_step=None,
            timed_out=False,
            returncode=0,
            response=f"{function_to_verify} verified successfully",
        ),
        "".join(per_step_stdout),
        "".join(per_step_stderr),
    )


def _run_command(
    step: CbmcStep,
    command: str,
    subprocess_results,
    cwd: str | None = None,
    timeout_sec: int = _DEFAULT_RUN_CBMC_TIMEOUT_SEC,
) -> _SubprocessResult:
    """Run one pipeline step as a subprocess with the per-step timeout.

    Args:
        step (CbmcStep): The logical step this subprocess belongs to.
        command (str): The shell command to run.
        subprocess_results: List of subprocess results; is side-effected.
        cwd (str | None): Working directory for the subprocess. When None, the subprocess
            inherits the current working directory. Distinct directories let concurrent
            pipelines for the same function avoid clobbering each other's `.goto` files.
        timeout_sec (int): Seconds the subprocess may run before it is killed and reported as
            timed out.

    Returns:
        _SubprocessResult: The captured outcome, including stdout/stderr or the timeout sentinel.
    """
    run = run_shell_command(command, timeout_sec, cwd=cwd)
    if run.completed is None:
        returncode = _TIMEOUT_RETURNCODE
        stdout = ""
        stderr = ""
        timed_out = True
    else:
        returncode = run.completed.returncode
        stdout = run.completed.stdout
        stderr = run.completed.stderr
        timed_out = False

    subprocess_results.append(
        {
            "step": step.value,
            "command": command,
            "returncode": returncode,
            # Wall-clock timings that let the run log show which steps (and which mutants)
            # dominate harness time, separately from time spent queued for a subprocess slot.
            "seconds": run.run_seconds,
            "wait_seconds": run.wait_seconds,
        }
    )
    return _SubprocessResult(
        step=step,
        command=command,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        timeout_sec=timeout_sec,
    )


def _result_from_failure(
    function: str,
    subprocess_result: _SubprocessResult,
    combined_stdout: str,
    combined_stderr: str,
) -> RunCbmcResult:
    """Build a `RunCbmcResult` for a pipeline that failed at `subprocess_result`.

    Args:
        function (str): The function under verification.
        subprocess_result (_SubprocessResult): The subprocess that failed or timed out.
        combined_stdout (str): Concatenated stdout across every subprocess that ran (including
            the failing one). Used to render the failure response.
        combined_stderr (str): Concatenated stderr across every subprocess that ran.

    Returns:
        RunCbmcResult: A failure result whose `response` is a formatted, truncated block.
    """
    if subprocess_result.timed_out:
        response = (
            f"Verification for '{function}' timed out after "
            f"{subprocess_result.timeout_sec} second(s) during {subprocess_result.step.value}"
        )
        return RunCbmcResult(
            function=function,
            failed_step=subprocess_result.step,
            timed_out=True,
            returncode=_TIMEOUT_RETURNCODE,
            response=response,
        )
    response = _format_failure_response(
        function, subprocess_result.step, combined_stdout, combined_stderr
    )
    return RunCbmcResult(
        function=function,
        failed_step=subprocess_result.step,
        timed_out=False,
        returncode=subprocess_result.returncode,
        response=response,
    )


def has_recursion_inlining_error_message(function: str, stdout: str, stderr: str) -> bool:
    """Return True iff CBMC reports an error with inlining given function, which might be recursive.

    Args:
        function (str): The function that might be recursive.
        stdout (str): The stdout of a CBMC command.
        stderr (str): The stderr of a CBMC command.

    Returns:
        bool: True iff CBMC reports an error with inlining given function, which might be recursive.
    """
    recursion_error_message = f"Recursive call to '{function}' during inlining"
    return recursion_error_message in stdout or recursion_error_message in stderr


def has_missing_body_for_callee_or_function_message(stdout: str, stderr: str) -> bool:
    """Return True iff CBMC output indicates a callee or function body is missing.

    The CBMC error output contains the string "no body for callee" when a callee of a function under
    verification is missing its body.

    It contains the string "no body for function" in cases where a function body may be missing
    (e.g., when a stub file is not passed in).

    In this case, it doesn't hurt to re-run CBMC while suppressing
    macro expansion (e.g., `isspace` in ctype.h expands to `__ctype_loc`, which CBMC lacks a model
    for).

    Args:
        stdout (str): The stdout of a CBMC command.
        stderr (str): The stderr of a CBMC command.

    Returns:
        bool: True iff CBMC output indicates a callee body is missing.
    """
    missing_callee_indicator = "no body for callee"
    missing_function_indicator = "no body for function"
    return (
        missing_callee_indicator in stdout
        or missing_callee_indicator in stderr
        or missing_function_indicator in stdout
        or missing_function_indicator in stderr
    )


def _drop_missing_body_warnings(output: str) -> str:
    """Return `output` without its "no body for function" warning lines.

    Args:
        output (str): The stdout or stderr of a goto-instrument command.

    Returns:
        str: `output` with every line that contains "no body for function" removed.
    """
    return "".join(
        line for line in output.splitlines(keepends=True) if "no body for function" not in line
    )


def _format_failure_response(function: str, failed_step: CbmcStep, stdout: str, stderr: str) -> str:
    """Format a CBMC failure response, leading with the FAILURE lines, possibly truncated.

    After the header, the response always begins with the FAILURE lines extracted from
    stdout, so the verdict survives the harness's head-only inline preview: CBMC prints its
    FAILURE lines and verdict at the *tail* of stdout, which a positional truncation would
    otherwise bury. The full stderr and stdout follow; when the combined output exceeds
    `_MAX_RESPONSE_CHARS`, each stream is replaced by its tail behind a truncation marker.
    For `goto-cc`/`goto-instrument` failures stdout has no FAILURE lines, so the response
    leads with stderr, where those tools print their diagnostics.

    Args:
        function (str): The name of the function that failed verification.
        failed_step (CbmcStep): The pipeline step that failed.
        stdout (str): The concatenated stdout across every subprocess that ran.
        stderr (str): The concatenated stderr across every subprocess that ran.

    Returns:
        str: The formatted CBMC failure response, leading with the FAILURE lines and
            truncated iff it has exceeded the char budget.
    """
    if failed_step is CbmcStep.CBMC:
        header = f"{function} failed to verify with the following errors:\n\n"
    else:
        header = f"{function} failed at {failed_step.value} with the following errors:\n\n"

    failure_section = _failure_lines_section(stdout)

    # Lead with the FAILURE lines, then show both streams in full when everything fits.
    full = f"{header}{failure_section}--- stderr ---\n{stderr}\n--- stdout ---\n{stdout}"
    if len(full) <= _MAX_RESPONSE_CHARS:
        return full

    # Over budget: keep the leading FAILURE lines and replace each stream with its tail.
    # The `_MAX_RESPONSE_CHARS`-wide placeholder pads the marker's digit count so the
    # actual marker (with the real dropped count) cannot push us over budget.
    digit_pad = str(_MAX_RESPONSE_CHARS)
    marker = f"[... {digit_pad} characters truncated ...]\n"
    fixed = (
        f"{header}{failure_section}--- stderr (tail) ---\n{marker}--- stdout (tail) ---\n{marker}"
    )
    remaining = max(_MAX_RESPONSE_CHARS - len(fixed), 0)
    stdout_budget = int(remaining * _STDOUT_TAIL_SHARE)
    stderr_budget = remaining - stdout_budget

    stderr_section = _tail_section("stderr (tail)", stderr, stderr_budget)
    stdout_section = _tail_section("stdout (tail)", stdout, stdout_budget)

    response = f"{header}{failure_section}{stderr_section}{stdout_section}"
    # Hard clamp: the per-section budget accounting can drift by a few chars
    # against the `fixed` estimate, so guarantee we never exceed the cap.
    return response[:_MAX_RESPONSE_CHARS]


def _failure_lines_section(stdout: str) -> str:
    """Render the leading "FAILURE lines" section of a failure response, or "" if none.

    Extracts the FAILURE lines from `stdout` and renders them as a labeled section, capped
    at half the total budget so a pathological run with tens of thousands of FAILURE lines
    can't blow past the limit on its own. Returns the empty string when stdout has no
    FAILURE lines (e.g. a goto-cc compile failure), so callers naturally lead with stderr.

    Args:
        stdout (str): The concatenated stdout across every step that ran.

    Returns:
        str: The labeled FAILURE-lines section ending in a newline, or "" if there are none.
    """
    failure_lines = [line for line in stdout.split("\n") if "FAILURE" in line]
    if not failure_lines:
        return ""
    failure_block = "\n".join(failure_lines)
    failure_cap = _MAX_RESPONSE_CHARS // 2
    if len(failure_block) > failure_cap:
        dropped = len(failure_block) - failure_cap
        failure_block = (
            f"[... {dropped} characters of FAILURE lines truncated ...]\n"
            f"{failure_block[-failure_cap:]}"
        )
    return f"--- FAILURE lines ---\n{failure_block}\n"


def _tail_section(label: str, content: str, budget: int) -> str:
    """Render a labeled section containing the tail of content within budget chars.

    Args:
        label (str): The label of the section.
        content (str): The content to truncate.
        budget (int): The maximum number of characters to include in the section.

    Returns:
        str: The labeled section containing the tail of content within budget chars.
    """
    if len(content) <= budget:
        body = content
    else:
        dropped = len(content) - budget
        body = f"[... {dropped} characters truncated ...]\n{content[-budget:]}"
    return f"--- {label} ---\n{body}\n"


def _log_invocation(
    file_under_verification: str,
    result: RunCbmcResult,
    subprocess_results: list[dict],
    nondet_callees: list[str],
) -> None:
    """Log a CBMC invocation with the given arguments.

    Args:
        file_under_verification (str): The file that contains the function under verification.
        result (RunCbmcResult): The final outcome of the `run_cbmc` call.
        subprocess_results (list[dict]): Per-subprocess records (one entry per subprocess invocation
            across every pipeline attempt), each with keys `step`, `command`, `returncode`,
            `seconds` (how long the subprocess ran), and `wait_seconds` (how long it waited for a
            subprocess slot before being launched).
        nondet_callees (list[str]): The list of callees that CBMC treated as non-deterministic
            during verification.
    """
    source_path = Path(file_under_verification)
    log_path = source_path.with_name(f"{source_path.stem}-cbmc-runs.jsonl")
    record = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "function": result.function,
        "file": file_under_verification,
        "failed_step": result.failed_step.value if result.failed_step is not None else None,
        "returncode": result.returncode,
        "timed_out": result.timed_out,
        "subprocess_results": subprocess_results,
        "nondet_callees": nondet_callees,
    }
    try:
        with log_path.open("a") as f:
            f.write(json.dumps(record) + "\n")
    except OSError:
        # This does fail silently, but it shouldn't stop the tool from making progress.
        pass


def _get_goto_cc_command(
    function: str,
    file_containing_function: str,
    stub_paths: list[str] | None = None,
    include_dirs: list[str] | None = None,
    prevent_macro_expansion: bool = False,
) -> str:
    """Return the goto-cc command that compiles `file_containing_function` to a goto-binary.

    This is the first step of the CBMC pipeline, exposed as a standalone helper so
    callers can run only the compile phase — useful for cheaply detecting inputs that goto-cc
    rejects (e.g., a body-mutated source where mutating `p - q` to `p + q` is illegal C).

    Args:
        function (str): The function used as the goto-binary entry point.
        file_containing_function (str): Path to the C source file.
        stub_paths (list[str] | None): Extra `.c` stub files compiled in alongside the source.
        include_dirs (list[str] | None): Directories forwarded as `-I` flags. An element that
            appears more than once is forwarded once, at its first occurrence.
        prevent_macro_expansion (bool): If True, disable macros that CBMC cannot model.

    Returns:
        str: A single shell command suitable for `subprocess.run(..., shell=True)`.
    """
    quoted_function = shlex.quote(function)
    flags_disabling_macro_expansion = (
        f"{' '.join(_DISABLE_MACRO_FLAGS)}" if prevent_macro_expansion else ""
    )
    extra_stub_args = " ".join(shlex.quote(p) for p in stub_paths) if stub_paths else ""
    include_flags = " ".join(f"-I {shlex.quote(d)}" for d in dict.fromkeys(include_dirs or []))
    return " ".join(
        (
            f"goto-cc {flags_disabling_macro_expansion}",
            f"-o {_compiled_goto_file(function)}",
            include_flags,
            shlex.quote(file_containing_function),
            extra_stub_args,
            f"--function {quoted_function}",
        )
    )


def _compiled_goto_file(function: str) -> str:
    """Return the name of the goto-binary that `goto-cc` writes for `function`.

    Args:
        function (str): The function under verification.

    Returns:
        str: The file name, quoted for the shell.
    """
    return f"{shlex.quote(function)}.goto"


def _checking_goto_file(function: str) -> str:
    """Return the name of the goto-binary that `--enforce-contract` writes for `function`.

    Args:
        function (str): The function under verification.

    Returns:
        str: The file name, quoted for the shell.
    """
    return f"checking-{shlex.quote(function)}-contracts.goto"


def _get_goto_instrument_add_library_command(goto_file: str) -> str:
    """Return the `goto-instrument --add-library` command for `goto_file`.

    The command adds CBMC's bundled C-library models (`isspace`, `strchr`, etc.) to the
    goto-binary in place. `cbmc` links the same models itself when it checks a binary that lacks
    them, so adding them earlier matters only to later goto-instrument steps, such as an unwind
    that should also bound the models' loops.

    Args:
        goto_file (str): The goto-binary to receive the models, quoted for the shell.

    Returns:
        str: A single shell command.
    """
    return f"goto-instrument --add-library {goto_file} {goto_file}"


def _get_goto_instrument_unwind_command(goto_file: str) -> str:
    """Return the `goto-instrument --partial-loops --unwind _CBMC_UNWIND` command for `goto_file`.

    Args:
        goto_file (str): The goto-binary to unwind in place, quoted for the shell.

    Returns:
        str: A single shell command.
    """
    return f"goto-instrument --partial-loops --unwind {_CBMC_UNWIND} {goto_file} {goto_file}"


def _get_goto_instrument_contract_command(function: str, callees: list[str]) -> str:
    """Return the `goto-instrument --enforce-contract` command for `function`.

    Args:
        function (str): The function whose contract should be enforced.
        callees (list[str]): Callees whose contracts should be substituted for the call sites
            via `--replace-call-with-contract`.

    Returns:
        str: A single shell command.
    """
    quoted_function = shlex.quote(function)
    replace_calls = "".join(f" --replace-call-with-contract {shlex.quote(c)}" for c in callees)
    return (
        f"goto-instrument{replace_calls} "
        f"--enforce-contract {quoted_function} "
        f"{_compiled_goto_file(function)} "
        f"{_checking_goto_file(function)}"
    )


def _get_cbmc_check_command(function: str) -> str:
    """Return the final `cbmc` command that checks `function`'s instrumented goto-binary.

    Args:
        function (str): The function under verification.

    Returns:
        str: A single shell command.
    """
    quoted_function = shlex.quote(function)
    return (
        f"cbmc {_checking_goto_file(function)} --function {quoted_function} --depth {_CBMC_DEPTH}"
    )


def list_compiled_functions(
    file_path: str, include_dirs: list[str] | None = None
) -> set[str] | None:
    """Return the names of the functions that are compiled when `file_path` is built.

    The harness finds a file's functions by reading its text, without running the preprocessor,
    so it also finds the ones inside conditional blocks that this build leaves out. Such a
    function does not exist as far as CBMC is concerned: it cannot be verified, and its contract
    cannot be substituted at a call site. This asks the compiler, once, which functions do exist.

    Args:
        file_path (str): Path to the C source file.
        include_dirs (list[str] | None): Directories forwarded to `goto-cc` as `-I` flags.

    Returns:
        set[str] | None: The functions that have a body in the compiled program, or None when
            the file could not be compiled or listed (as when `goto-cc` rejects it, times out, or
            cannot be started), in which case nothing is known.
    """
    listing = _list_goto_functions(file_path, include_dirs)
    return None if listing is None else listing[0]


def _run_cbmc_without_depth_bound(
    function_to_verify: str,
    file_containing_function_to_verify: str,
    *,
    include_dirs: list[str] | None,
    cwd: str,
    timeout_sec: int,
    variant: PipelineVariant,
) -> RunCbmcResult:
    """Run the pipeline once, in `variant`, then check its instrumented binary without `--depth`.

    Only the vacuity check uses this, to learn whether the depth bound is what keeps executions
    out of a function's body; everything else verifies at the fixed depth. The pipeline is
    `run_cbmc`'s, unchanged. When it passes, the binary its last step checked is checked again by
    CBMC with no depth bound.

    Args:
        function_to_verify (str): Name of the function to verify.
        file_containing_function_to_verify (str): Path to the C file defining the function.
        include_dirs (list[str] | None): Directories forwarded to `goto-cc` as `-I` flags.
        cwd (str): Working directory of the pipeline, where its goto-binaries are written.
        timeout_sec (int): Per-subprocess timeout in seconds.
        variant (PipelineVariant): The variant of the pipeline to run, exactly once.

    Returns:
        RunCbmcResult: The outcome of the run without the depth bound, or of the pipeline when it
            did not pass at the fixed depth.
    """
    bounded = _run_cbmc_in_directory(
        function_to_verify,
        file_containing_function_to_verify,
        include_dirs,
        None,
        cwd,
        timeout_sec,
        variant,
    )
    if not bounded.cbmc_ran_successfully:
        return bounded
    unbounded = _run_command(
        CbmcStep.CBMC,
        f"cbmc {_checking_goto_file(function_to_verify)} "
        f"--function {shlex.quote(function_to_verify)}",
        [],
        cwd=cwd,
        timeout_sec=timeout_sec,
    )
    if unbounded.succeeded:
        return bounded
    return replace(
        _result_from_failure(function_to_verify, unbounded, unbounded.stdout, unbounded.stderr),
        variant=variant,
    )


def has_contract(
    function: str, file_path: str, include_dirs: list[str] | None = None
) -> bool | None:
    """Return whether `function`, as compiled from `file_path`, has a contract.

    Asked of the compiled program rather than of the source text, so a function defined once per
    preprocessor branch is judged by the definition that is actually built. goto-cc records a
    `contract::<name>` symbol for a function iff that definition carries at least one contract
    clause (`__CPROVER_requires`, `__CPROVER_ensures`, `__CPROVER_assigns`, ...).

    Args:
        function (str): The function.
        file_path (str): Path to the C source file.
        include_dirs (list[str] | None): Directories forwarded to `goto-cc` as `-I` flags.

    Returns:
        bool | None: True or False, or None when the file could not be compiled or listed (as
            when `goto-cc` rejects it, times out, or cannot be started).
    """
    listing = _list_goto_functions(file_path, include_dirs)
    return None if listing is None else function in listing[1]


def _list_goto_functions(
    file_path: str, include_dirs: list[str] | None
) -> tuple[set[str], set[str]] | None:
    """Compile `file_path` and list its functions and the functions that have contracts.

    Args:
        file_path (str): Path to the C source file.
        include_dirs (list[str] | None): Directories forwarded to `goto-cc` as `-I` flags.

    Returns:
        tuple[set[str], set[str]] | None: The functions with a body, and the functions with a
            contract, in the compiled program; None when it could not be compiled or listed (as
            when `goto-cc` rejects it, times out, or cannot be started).
    """
    # The commands run in a scratch directory, so paths are made absolute first. As in
    # `run_cbmc`, a symlinked source file is not followed.
    include_flags = " ".join(
        f"-I {shlex.quote(str(Path(d).resolve()))}" for d in include_dirs or []
    )
    source = shlex.quote(str(resolve_parent(file_path)))
    try:
        with tempfile.TemporaryDirectory(prefix="avocado-compiled-") as scratch_dir:
            commands = (
                f"goto-cc -o compiled.goto {include_flags} {source}",
                "goto-instrument --list-goto-functions compiled.goto",
            )
            listing = ""
            for command in commands:
                completed = run_shell_command(
                    command, _GOTO_CC_TIMEOUT_SEC, cwd=scratch_dir
                ).completed
                if completed is None or completed.returncode != 0:
                    return None
                listing = completed.stdout
    except OSError:
        # A command that cannot be started, like one that fails, leaves the listing unknown.
        return None
    compiled: set[str] = set()
    contracted: set[str] = set()
    for line in listing.splitlines():
        listed = _LISTED_FUNCTION.match(line.strip())
        if listed is None:
            continue
        name, identifier, no_body = listed.groups()
        if identifier == name and no_body is None:
            compiled.add(name)
        elif identifier == f"contract::{name}":
            contracted.add(name)
    return compiled, contracted


def verify_function(
    function: str, file_path: str, include_dirs: list[str] | None = None
) -> RunCbmcResult:
    """Run the CBMC pipeline on `function`, then check that a passing function has a contract.

    A function without a contract is checked against an empty contract, which nothing can
    violate, so a passing run of one is returned with `RunCbmcResult.no_contract` set (printing as
    `NO_CONTRACT`) and does not count as verified. When the contract check itself fails, a passing
    run is returned with `RunCbmcResult.contract_probe_failed` set (printing as
    `CONTRACT_PROBE_FAILED`), which does not count as verified either.

    Args:
        function (str): Name of the function to verify.
        file_path (str): Path to the C file defining the function.
        include_dirs (list[str] | None): Directories forwarded to `goto-cc` as `-I` flags.

    Returns:
        RunCbmcResult: The outcome of the run.
    """
    result = run_cbmc(
        function_to_verify=function,
        file_containing_function_to_verify=file_path,
        include_dirs=include_dirs,
    )
    if not result.is_function_verified:
        return result
    contract = has_contract(function, file_path, include_dirs)
    if contract is None:
        # The probe compiles the file differently from the pipeline (no stubs, no
        # macro-disabling flags) and has its own timeout, so its failure says nothing either
        # way about the contract. It is reported as such rather than as a missing contract.
        return replace(
            result,
            contract_probe_failed=True,
            response=(
                f"CBMC passed, but whether {function} has a contract could not be determined: "
                "the contract check failed to compile or list the program, or timed out. This "
                "does not count as verified. Re-run the same command."
            ),
        )
    if contract is False:
        return replace(
            result,
            no_contract=True,
            response=(
                f"{function} has no contract, which does not count as verified: with no "
                "__CPROVER_requires, __CPROVER_ensures or __CPROVER_assigns clause on the "
                "definition that is compiled, CBMC checks an empty contract that nothing can "
                "violate. Write the function's contract between its signature and its body."
            ),
        )
    return result


def compile_with_goto_cc(
    function: str,
    file_path: str,
    include_dirs: list[str] | None = None,
    cwd: str | None = None,
) -> int:
    """Run only the goto-cc compile command on a C file and return its exit code.

    A zero exit code means goto-cc accepted the input; non-zero means it rejected it.
    Mutants that do not compile should be excluded from evaluation and calculations;
    this is the client's responsibility.

    Args:
        function (str): The function used as the goto-binary entry point.
        file_path (str): Path to the C file to compile; relative to the caller's working
            directory.
        include_dirs (list[str] | None): Directories forwarded as `-I` flags; relative to the
            caller's working directory.
        cwd (str | None): Working directory for the subprocess; the `<function>.goto` output
            lands there. When None, it lands in the current working directory as before.

    Returns:
        int: the return code of the subprocess used to invoke `goto-cc`,
            (0 == compiled successfully), or `_TIMEOUT_RETURNCODE` on timeout.
    """
    result = run_goto_cc(function, file_path, include_dirs=include_dirs, cwd=cwd)
    return _TIMEOUT_RETURNCODE if result is None else result.returncode


def run_goto_cc(
    function: str,
    file_path: str,
    include_dirs: list[str] | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """Run only the goto-cc compile command on a C file and return the finished process.

    Args:
        function (str): The function used as the goto-binary entry point.
        file_path (str): Path to the C file to compile. A relative path is relative to the
            caller's working directory, even when `cwd` is given. A symlink is not followed, so a
            quoted `#include` is looked up in the directory that contains the symlink.
        include_dirs (list[str] | None): Directories forwarded as `-I` flags. Relative paths are
            relative to the caller's working directory, even when `cwd` is given.
        cwd (str | None): Working directory for the subprocess; the `<function>.goto` output
            lands there. When None, it lands in the current working directory.

    Returns:
        subprocess.CompletedProcess[str] | None: The process, with its exit code and its captured
            standard output and standard error, or None if goto-cc did not finish within
            `_GOTO_CC_TIMEOUT_SEC` seconds.
    """
    if cwd is not None:
        # As in `run_cbmc`, a symlinked source file is not followed, so a quoted `#include` is
        # looked up in the directory that contains the symlink.
        file_path = str(resolve_parent(file_path))
        include_dirs = [str(Path(d).resolve()) for d in include_dirs or []]
    compilation_command = _get_goto_cc_command(function, file_path, include_dirs=include_dirs)
    return run_shell_command(compilation_command, _GOTO_CC_TIMEOUT_SEC, cwd=cwd).completed


if __name__ == "__main__":
    main()
