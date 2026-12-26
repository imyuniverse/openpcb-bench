"""Candidate-side task self-test using the exact same evaluator path as scoring.

Usage:
    python3 -m openpcb.self_test --task /task/task.json --board /output/design.kicad_pcb
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from .judge import extract_reference_manifest_v04, manifest_canonical_sha256
from .task_contract import TASK_CONTRACT_SCHEMA, TASK_VERSION, resolve_rules
from .task_files import read_board, stage_project
from .task_eval import evaluate_task_board


def _have_pcbnew() -> bool:
    try:
        return importlib.util.find_spec("pcbnew") is not None
    except (ImportError, ValueError):
        return False


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _summary(verdict: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    findings = list(verdict.get("findings") or [])
    failures = [f for f in findings if f.get("status") in ("FAIL", "BLOCKED")]
    failing_rules = sorted({str(f.get("rule_id")) for f in failures if f.get("rule_id")})
    drill_rules = {
        "L2_FAB_MIN_DRILL",
        "L2_DRC_DRILL_OUT_OF_RANGE",
        "L2_DRC_MICROVIA_DRILL_OUT_OF_RANGE",
    }
    drill_failures: list[dict[str, Any]] = []
    seen_drill: set[tuple[Any, ...]] = set()
    for f in failures:
        rule = str(f.get("rule_id", ""))
        if rule not in drill_rules and "drill" not in rule.lower():
            continue
        key = (f.get("layer"), rule, f.get("measured"), f.get("limit"), f.get("message"))
        if key in seen_drill:
            continue
        seen_drill.add(key)
        drill_failures.append({
            "layer": f.get("layer"),
            "rule_id": f.get("rule_id"),
            "measured": f.get("measured"),
            "limit": f.get("limit"),
            "unit": f.get("unit"),
            "message": f.get("message"),
        })
    hard_pass = verdict.get("hard_gates_status") == "PASS"
    drc = verdict.get("drc_summary") or {}
    return {
        "schema": "nutpcb.self-test/1",
        "matches_judge": True,
        "task_id": task["id"],
        "task_version": TASK_VERSION,
        "judge_version": verdict.get("judge_version"),
        "kicad_version": verdict.get("kicad_version"),
        "hard_gates_status": verdict.get("hard_gates_status"),
        "integrity": verdict.get("integrity"),
        "layers": verdict.get("layers"),
        "passed": bool(hard_pass),
        "kicad_raw_drc_passed": verdict.get("kicad_raw_drc_passed"),
        "drc_passed": verdict.get("drc_passed"),
        "drc_error_count": drc.get("error_count"),
        "drc_warning_count": drc.get("warning_count"),
        "unconnected_count": drc.get("unconnected_count"),
        "schematic_parity_error_count": drc.get("schematic_parity_error_count"),
        "failing_rules": failing_rules,
        "drill_failures": drill_failures,
        "fab_tier": verdict.get("fab_tier"),
        "continuous_metrics": verdict.get("continuous_metrics"),
        "craft": verdict.get("track_angle_craft"),
        "failures": failures,
    }


def run_self_test(
    task_path: Path,
    board_path: Path | None = None,
    project_dir: Path | None = None,
    *,
    in_sandbox: bool | None = None,
) -> dict[str, Any]:
    task_path = Path(task_path).resolve()
    task_dir = task_path.parent
    task = json.loads(task_path.read_text(encoding="utf-8"))
    if task.get("schema") != TASK_CONTRACT_SCHEMA:
        raise ValueError(f"unsupported task contract schema: {task.get('schema')!r}")
    for key in ("id", "board", "fab_tier", "reference_pad_count", "reference_sha256", "input_sha256"):
        if key not in task:
            raise ValueError(f"task contract missing required field: {key}")
    if board_path is None:
        board_path = Path("/output/design.kicad_pcb")
    board_path = Path(board_path).absolute()
    project_dir = Path(project_dir).resolve() if project_dir is not None else task_dir

    input_board = task_dir / task["board"]
    if not input_board.is_file():
        raise ValueError(f"task input board is missing: {input_board}")
    if task.get("input_sha256") and _sha256(input_board) != task["input_sha256"]:
        raise ValueError("task input board SHA-256 does not match task.json input_sha256")
    candidate = read_board(board_path)
    use_sandbox = _have_pcbnew() if in_sandbox is None else bool(in_sandbox)
    manifest = extract_reference_manifest_v04(input_board, in_sandbox=use_sandbox)
    actual_sha = manifest_canonical_sha256(manifest)
    if actual_sha != task["reference_sha256"]:
        raise ValueError(
            f"reference manifest hash mismatch: expected {task['reference_sha256']}, got {actual_sha}"
        )
    pads = sum(len(fp["pads"]) for fp in manifest["footprint_geometry"].values())
    if pads != task["reference_pad_count"]:
        raise ValueError(f"reference pad count mismatch: expected {task['reference_pad_count']}, got {pads}")

    staging_parent = None if use_sandbox else project_dir
    try:
        tmp_ctx = tempfile.TemporaryDirectory(
            prefix=".nutpcb-self-test-", dir=staging_parent
        )
    except OSError:
        tmp_ctx = tempfile.TemporaryDirectory(prefix=".nutpcb-self-test-")
    with tmp_ctx as tmp:
        stage = Path(tmp)
        staged_board = stage / task["board"]
        staged_board.write_bytes(candidate)
        stage_project(task, project_dir, stage)
        verdict = evaluate_task_board(staged_board, task, manifest, in_sandbox=use_sandbox)
    summary = _summary(verdict, task)
    summary["canonical_rules"] = {
        "strict_drc_rule_count": len(task.get("strict_drc_rules") or []),
        "fab_tier_limits": resolve_rules(task.get("project_rules") or {}, task["fab_tier"])["fab_tier"]["limits"],
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True, help="path to /task/task.json")
    parser.add_argument("--board", type=Path, default=None, help="candidate .kicad_pcb (default /output/design.kicad_pcb)")
    parser.add_argument("--project-dir", type=Path, default=None, help="directory containing task project siblings (default: task.json directory)")
    parser.add_argument("--output", type=Path, default=None, help="optional JSON report output path")
    parser.add_argument("--in-sandbox", action="store_true", help="run KiCad directly instead of launching the pinned Docker image (auto-detected when pcbnew is importable)")
    args = parser.parse_args(argv)
    try:
        summary = run_self_test(
            args.task,
            args.board,
            args.project_dir,
            in_sandbox=True if args.in_sandbox else None,
        )
    except Exception as exc:  # fail closed with a machine-readable error
        error = {"schema": "nutpcb.self-test/1", "passed": False, "matches_judge": False, "error": str(exc)}
        print(json.dumps(error, ensure_ascii=False, indent=2))
        return 2
    text = json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
