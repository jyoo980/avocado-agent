#!/usr/bin/env -S uv run --quiet python3

"""Compare two arms of a paired agent experiment.

Given a baseline label and a treatment label plus the run ids they share, reports for each arm:

- the mean and spread of the per-run mean kill score and pooled kill score, over the benchmarks
  named on the command line;
- how many functions each run verified, and how many were left unverified or unspecified;
- agent time (seconds inside `claude -p`) and cost. A session killed by the harness's
  `--claude-timeout` reports neither duration nor cost, so it is charged `--timeout-seconds`
  (default 1800, the harness default) and counted in `timed_out`; the arm's cost is then a lower
  bound.

A run's benchmarks are read from `<data-dir>/<label>-<run-id>-<benchmark>.jsonl` (scores) and
`<data-dir>/runs/<label>/<run-id>/<benchmark>/` (agent logs), the layout `run_agent_experiment.sh`
produces. Only the named benchmarks' scores and agent logs are read. The comparison stops if any
run lacks a score file or agent logs for a named benchmark, so a run that never ran or failed
cannot contribute zeros to an arm's means.

Because the arms are run in paired batches (one run of each arm at a time, on the same machine),
the per-batch difference is the meaningful quantity; the report prints it alongside the arm means.

Usage:
    % eval/experiments/compare_arms.py --baseline base --treatment final --runs 4 5 6 \
          --benchmarks quicksort csv_parser [--data-dir avocado-experimental-data]
"""

from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path


def main() -> None:
    """Print the paired comparison of two experiment arms."""
    parser = argparse.ArgumentParser(description="Compare two arms of a paired agent experiment.")
    parser.add_argument("--baseline", required=True, help="Label of the baseline arm.")
    parser.add_argument("--treatment", required=True, help="Label of the treatment arm.")
    parser.add_argument("--runs", nargs="+", required=True, help="Run ids shared by both arms.")
    parser.add_argument("--benchmarks", nargs="+", required=True, help="Benchmark names to pool.")
    parser.add_argument(
        "--data-dir", default="avocado-experimental-data", help="Directory holding the results."
    )
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=1800,
        help="Seconds charged for a session the harness killed on timeout (default: 1800).",
    )
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    rows: dict[str, list[dict[str, float]]] = {}
    for label in (args.baseline, args.treatment):
        rows[label] = [
            _run_metrics(data_dir, label, run_id, args.benchmarks, args.timeout_seconds)
            for run_id in args.runs
        ]

    keys = (
        "mean_kill_score",
        "pooled_kill_score",
        "killed",
        "decided",
        "tested",
        "unscored",
        "unspecified",
        "verified",
        "functions",
        "timed_out_sessions",
        "agent_seconds",
        "cost_usd",
    )
    print(f"{'metric':18s} {args.baseline:>26s} {args.treatment:>26s} {'delta':>10s}")
    for key in keys:
        baseline_values = [row[key] for row in rows[args.baseline]]
        treatment_values = [row[key] for row in rows[args.treatment]]
        baseline_mean = statistics.fmean(baseline_values)
        treatment_mean = statistics.fmean(treatment_values)
        print(
            f"{key:18s} "
            f"{_cell(baseline_values, baseline_mean):>26s} "
            f"{_cell(treatment_values, treatment_mean):>26s} "
            f"{treatment_mean - baseline_mean:+10.3f}"
        )
    print("\nper-batch deltas (treatment - baseline, paired by run id):")
    for index, run_id in enumerate(args.runs):
        baseline_row = rows[args.baseline][index]
        treatment_row = rows[args.treatment][index]
        delta = {key: treatment_row[key] - baseline_row[key] for key in treatment_row}
        print(
            f"  run {run_id}: mean_kill_score {delta['mean_kill_score']:+.4f}"
            f"  pooled {delta['pooled_kill_score']:+.4f}"
            f"  verified {delta['verified']:+.0f}"
            f"  agent_s {delta['agent_seconds']:+.0f}"
            f"  usd {delta['cost_usd']:+.2f}"
        )


def _cell(values: list[float], mean: float) -> str:
    """Return a "mean [min..max]" cell for a metric's values across runs.

    Args:
        values (list[float]): One value per run.
        mean (float): The mean of those values.

    Returns:
        str: The formatted cell.
    """
    return f"{mean:8.3f} [{min(values):.3f}..{max(values):.3f}]"


def _run_metrics(
    data_dir: Path, label: str, run_id: str, benchmarks: list[str], timeout_seconds: int
) -> dict[str, float]:
    """Return one run's pooled quality metrics and agent cost.

    Quality is pooled over every function the harness processed in the benchmarks named, so an arm
    cannot look better by specifying fewer functions: `unscored` counts functions that were
    annotated but not mutation tested (they did not verify), `unspecified` counts functions the
    harness processed but that carry no contract (the scorer writes no record for them), and both
    score 0. Scores of functions the harness did not process (helpers the agent added) are
    ignored. `functions`/`verified` come from the last completed run summary in each of the
    harness's run logs. A function that has no mutants, or none of whose mutants was decided (each
    timed out or failed to compile or instrument), is skipped: its kill score does not measure the
    spec.

    Args:
        data_dir (Path): Directory holding `<label>-<run-id>-<benchmark>.jsonl` and `runs/`.
        label (str): The arm's label.
        run_id (str): The run id.
        benchmarks (list[str]): Benchmark names to pool.
        timeout_seconds (int): Seconds charged for a session the harness killed on timeout, which
            reports no duration of its own.

    Returns:
        dict[str, float]: The run's metrics.
    """
    scores: list[float] = []
    killed = decided = tested = unscored = unspecified = 0
    functions = verified = timed_out_sessions = 0
    agent_ms = 0.0
    cost = 0.0
    run_dir = data_dir / "runs" / label / run_id
    for benchmark in benchmarks:
        path = data_dir / f"{label}-{run_id}-{benchmark}.jsonl"
        if not path.is_file():
            # A missing run would otherwise contribute zeros that look measured.
            raise SystemExit(f"compare_arms.py: missing score file for {label} run {run_id}: {path}")
        # Each (source file, function) the scorer wrote a record for, with its (kill score,
        # killed, decided, kind). The kind is "tested", "unscored", or None for a function that
        # has no mutants or no decided mutant, which is skipped.
        recorded: dict[tuple[str, str], tuple[float, int, int, str | None]] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("kind") != "mutation_summary":
                continue
            key = (
                _benchmark_relative(record["file"], label, run_id, benchmark),
                record["function"],
            )
            if record.get("was_mutation_tested"):
                record_killed = int(record["killed"])
                record_decided = record_killed + int(record["survived"])
                if record.get("kill_score") is None or not record_decided:
                    recorded[key] = (0.0, 0, 0, None)
                else:
                    recorded[key] = (
                        float(record["kill_score"]),
                        record_killed,
                        record_decided,
                        "tested",
                    )
            elif "did not verify" in record.get("metadata", ""):
                # A function with a spec that does not verify scores nothing; count it so an arm
                # that leaves specs unverifiable does not look better than one that does not.
                recorded[key] = (0.0, 0, 0, "unscored")
            else:
                recorded[key] = (0.0, 0, 0, None)

        # Read only this benchmark's logs, so the agent metrics cover the same functions as the
        # scores.
        benchmark_dir = run_dir / benchmark
        logs = sorted(benchmark_dir.rglob("*-avocado-verify.jsonl"))
        if not logs:
            raise SystemExit(
                f"compare_arms.py: no agent logs for {label} run {run_id} in {benchmark_dir}"
            )
        # Each (source file, function) the harness processed. A log sits next to its source file.
        logged: set[tuple[str, str]] = set()
        for log in logs:
            source = log.with_name(log.name.removesuffix("-avocado-verify.jsonl") + ".c")
            source_key = source.relative_to(benchmark_dir).as_posix()
            summary: dict | None = None
            for line in log.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                record = json.loads(line)
                if "type" in record:
                    if record.get("type") == "run_summary" and record.get("status") == "completed":
                        summary = record
                    continue
                logged.add((source_key, record["function"]))
                # Time and cost accrue over every attempt, including those of a resumed run.
                timed_out_sessions += sum(1 for s in record["claude"] if s.get("timed_out"))
                agent_ms += sum(
                    timeout_seconds * 1000 if s.get("timed_out") else (s.get("duration_ms") or 0)
                    for s in record["claude"]
                )
                cost += float(record.get("total_cost_to_verify_usd") or 0)
            # The final verdicts come from the harness's last completed run summary, which
            # accounts for a later caller's merge re-verifying a callee (`reverified`).
            if summary is None:
                raise SystemExit(f"compare_arms.py: no completed run summary in {log}")
            functions += int(summary["total"])
            verified += int(summary["verified"])

        # Pool the scores of exactly the functions the harness processed. The scorer also scores
        # helpers the agent added (`avocado_spec_*`), which are not experiment targets, and it
        # writes no record for a function that carries no contract; such a function scores 0.
        for key in sorted(logged):
            if key not in recorded:
                scores.append(0.0)
                unspecified += 1
                continue
            score, record_killed, record_decided, kind = recorded[key]
            if kind is None:
                continue
            scores.append(score)
            killed += record_killed
            decided += record_decided
            if kind == "tested":
                tested += 1
            else:
                unscored += 1

    return {
        "mean_kill_score": statistics.fmean(scores) if scores else 0.0,
        "pooled_kill_score": killed / decided if decided else 0.0,
        "killed": float(killed),
        "decided": float(decided),
        "tested": float(tested),
        "unscored": float(unscored),
        "unspecified": float(unspecified),
        "verified": float(verified),
        "functions": float(functions),
        "timed_out_sessions": float(timed_out_sessions),
        "agent_seconds": agent_ms / 1000,
        "cost_usd": cost,
    }


def _benchmark_relative(file: str, label: str, run_id: str, benchmark: str) -> str:
    """Return a score record's source path relative to the run's copy of the benchmark.

    The scorer records the path it was given, which may be absolute or relative depending on how
    the data directory was named, so the path is matched on its `runs/<label>/<run-id>/<benchmark>/`
    component rather than on a prefix.

    Args:
        file (str): The `file` field of a score record.
        label (str): The arm's label.
        run_id (str): The run id.
        benchmark (str): The benchmark name.

    Returns:
        str: The path of the source file relative to the benchmark directory.
    """
    marker = f"runs/{label}/{run_id}/{benchmark}/"
    path = Path(file).as_posix()
    index = path.rfind(marker)
    if index < 0 or (index > 0 and path[index - 1] != "/"):
        raise SystemExit(f"compare_arms.py: score record for {file} is not under {marker}")
    return path[index + len(marker) :]


if __name__ == "__main__":
    main()
