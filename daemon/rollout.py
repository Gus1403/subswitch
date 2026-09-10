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
            evidence, verified = task.get("evidence"), task.get("verifiedAt")
            if (not isinstance(evidence, list) or not evidence
                    or not all(isinstance(item, str) and item.strip() for item in evidence)
                    or isinstance(verified, bool) or not isinstance(verified, (int, float))
                    or not math.isfinite(verified) or verified <= 0 or verified > now):
                raise ValueError("completed rollout task needs evidence")
            continue
        deadline = task.get("notBefore")
        if status != "pending" or isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
            raise ValueError("invalid rollout deadline")
        if now >= deadline:
            pending.append({"key": "rollout:" + task["id"], "kind": "rollout-verification", "task": task["id"], "owner": "engineering"})
    return pending
