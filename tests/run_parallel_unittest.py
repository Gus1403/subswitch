#!/usr/bin/env python3
"""Run guarded unittest files concurrently with one private fixture root each."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


# These measured files are CPU bound. Sharding individual unittest methods
# preserves every assertion while avoiding a single-file critical path.
METHOD_SHARDS = {
    "tests/test_policy_invariants.py": 14,
    "tests/test_subswitchd_unit.py": 16,
}
RUNNER = Path(__file__).with_name("run_guarded_unittest.py")


@dataclass(frozen=True)
class Task:
    label: str
    arguments: tuple[str, ...]


@dataclass(frozen=True)
class Result:
    task: Task
    seconds: float
    count: int
    returncode: int
    output: str


def run_task(task: Task, suite_root: str) -> Result:
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="worker-", dir=suite_root) as root:
        worker = Path(root)
        for name in ("config", "tmp", "tmux"):
            (worker / name).mkdir()
        environment = dict(os.environ)
        environment.update({
            "SUBSWITCH_CONFIG_HOME": str(worker / "config"),
            "SUBSWITCH_COORD_LOG": str(worker / "coord.log"),
            "SUBSWITCH_TEST_DELIVERY_LOG": str(worker / "delivery.log"),
            "SUBSWITCH_TEST_SUITE": "1",
            "SUBSWITCH_NETWORK_GUARD": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(worker / "tmp"),
            "TMUX_TMPDIR": str(worker / "tmux"),
        })
        completed = subprocess.run(
            ["/usr/bin/python3", str(RUNNER), *task.arguments],
            cwd=Path(__file__).resolve().parents[1],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
    output = completed.stdout
    counts = re.findall(r"^Ran (\d+) tests? in ", output, re.MULTILINE)
    count = int(counts[-1]) if len(counts) == 1 else 0
    return Result(task, time.monotonic() - started, count,
                  completed.returncode, output)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, required=True)
    parser.add_argument("files", nargs="+")
    arguments = parser.parse_args()
    if arguments.jobs < 2:
        parser.error("parallel mode requires at least two jobs")

    tasks = []
    for path in arguments.files:
        shards = METHOD_SHARDS.get(path, 1)
        if shards == 1:
            tasks.append(Task(path, (path,)))
        else:
            tasks.extend(Task(f"{path}#{index + 1}/{shards}",
                              ("--shard", f"{index}/{shards}", path))
                         for index in range(shards))

    suite_root = os.environ["SUBSWITCH_CONFIG_HOME"]
    started = time.monotonic()
    results = []
    with ThreadPoolExecutor(max_workers=arguments.jobs) as workers:
        futures = [workers.submit(run_task, task, suite_root) for task in tasks]
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            passed = result.returncode == 0 and result.count > 0
            print(f"{'PASS' if passed else 'FAIL'}: {result.task.label} "
                  f"{result.seconds:.3f}s {result.count} tests", flush=True)
            if not passed:
                print(f"--- full output: {result.task.label} ---", flush=True)
                print(result.output, end="" if result.output.endswith("\n") else "\n",
                      flush=True)
                print(f"--- end output: {result.task.label} ---", flush=True)

    count = sum(result.count for result in results)
    print(f"Ran {count} tests in {time.monotonic() - started:.3f}s")
    failed = sum(result.returncode != 0 or result.count == 0 for result in results)
    if failed:
        print(f"FAILED ({failed} guarded worker files/shards)", file=sys.stderr)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
