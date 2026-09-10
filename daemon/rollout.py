"""Finite rollout work consumed by the existing heartbeat and engineering owner."""
import json
import math
from pathlib import Path

TASKS = frozenset({"priority-soak", "reliability-soak"})


def due(root: Path, now: float) -> list:
    path = root / "rollout-plan.json"
    if not path.exists():
        return []
    plan = json.loads(path.read_text())
    if not isinstance(plan, dict) or plan.get("schema") != 1 or not isinstance(plan.get("tasks"), list):
        raise ValueError("invalid rollout plan")
    seen = set()
    pending = []
    for task in plan["tasks"]:
        if not isinstance(task, dict) or task.get("id") not in TASKS or task["id"] in seen:
            raise ValueError("invalid rollout task")
        seen.add(task["id"])
        status = task.get("status")
        if status == "completed":
            if not task.get("evidence") or not isinstance(task.get("verifiedAt"), (int, float)):
                raise ValueError("completed rollout task needs evidence")
            continue
        deadline = task.get("notBefore")
        if status != "pending" or isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
            raise ValueError("invalid rollout deadline")
        if now >= deadline:
            pending.append({"key": "rollout:" + task["id"], "kind": "rollout-verification", "task": task["id"], "owner": "engineering"})
    return pending
