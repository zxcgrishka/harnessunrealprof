#!/usr/bin/env python3
"""Replay recorded reply failures locally; never contact a model or Unreal."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.session.store import list_tasks, load_task, project_root
from unreal_harness.diagnostics.replay import recorded_cases, replay_case


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--task-id")
    parser.add_argument("--limit", type=int, choices=range(1, 101), default=20)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    tasks = [args.task_id] if args.task_id else [t["task_id"] for t in list_tasks(args.project)[:args.limit] if t["status"] != "unreadable"]
    seen, results = set(), []
    for task_id in tasks:
        for case in recorded_cases(load_task(args.project, task_id)):
            if case["fingerprint"] in seen:
                continue
            seen.add(case["fingerprint"])
            results.append({"fingerprint": case["fingerprint"], "source_task_id": task_id, **replay_case(case)})
    counts = {name: sum(c["outcome"] == name for c in results) for name in ("adapted", "valid_step", "valid_criteria", "rejected")}
    report = {"model_inference": False, "native_commands_executed": 0, "tasks_scanned": len(tasks),
              "cases": len(results), "outcomes": counts, "results": results,
              "notice": "Rejected replies remain blocked and need recovery. This is protocol replay, not a gameplay or LLM success score."}
    output = args.output or project_root(args.project) / "Saved/HarnessReadiness/protocol-replay.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(output)
    print(json.dumps({key: value for key, value in report.items() if key != "results"}, ensure_ascii=False))
    print("Report: " + str(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
