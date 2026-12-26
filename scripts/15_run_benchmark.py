#!/usr/bin/env python3
"""Run each public routing task in a fresh solver container and score its board in a separate one."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from openpcb.task_files import read_board, stage_project
from openpcb.judge import drc_continuous_metrics, extract_reference_manifest_v04, manifest_canonical_sha256
from openpcb.task_contract import (
    build_task_contract, read_project_rules, sync_candidate_kicad_pro,
)
from openpcb.versions import FREEROUTING_VERSION, JUDGE_V04_VERSION, KICAD_IMAGE, KICAD_VERSION_PIN

spec = importlib.util.spec_from_file_location("routing_tasks", ROOT / "scripts/09_routing_tasks.py")
routing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(routing)

IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
TIME_SCOPE = "solver_container_wall_including_startup_excluding_setup_and_scoring"


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")


def image_id(reference):
    return subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{.Id}}", reference], text=True,
    ).strip()


def mount(source, target, *, writable=False):
    return ["--mount", f"type=bind,source={source},target={target}" + ("" if writable else ",readonly")]


def container(image, args, mounts, timeout, *, solver=False):
    name = "nutpcb-" + uuid.uuid4().hex
    command = [
        "docker", "run", "--rm", "--name", name, "--pull=never", "--platform", "linux/amd64",
        "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=256", "--memory=4g", "--cpus=2", "--log-driver=none",
        "--tmpfs=/tmp:rw,nosuid,nodev,size=512m,mode=1777", "--env", "HOME=/tmp",
    ] + mounts
    if solver:
        linux_uid = os.getuid() or 1000
        linux_gid = os.getgid() or 1000
        command += ["--user", f"{linux_uid}:{linux_gid}", "--workdir", "/tmp", "--entrypoint", args[0]]
        args = args[1:]
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command + [image, *args], stdout=subprocess.DEVNULL if solver else subprocess.PIPE,
            stderr=subprocess.DEVNULL if solver else subprocess.PIPE, timeout=timeout, check=False,
        )
        if not solver and proc.returncode and proc.stderr:
            print(proc.stderr[-2000:].decode(errors="replace"), file=sys.stderr)
        return proc.returncode, proc.stdout, time.monotonic() - started
    except subprocess.TimeoutExpired:
        return None, None, time.monotonic() - started
    finally:
        # A timed-out client may leave a live container. Remove it before reading any output.
        subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30, check=False)


def stage_task(entry, cache, directory):
    original = routing.materialize(entry, cache, directory / "upstream")
    legacy = routing.extract_reference_manifest(original)
    if routing.digest(routing.manifest_bytes(legacy)) != entry["manifest_sha256"]:
        raise ValueError("upstream manifest mismatch")
    board = routing.strip(original, directory / "puzzle")
    if routing.digest(board.read_bytes()) != entry["stripped_sha256"]:
        raise ValueError("stripped board hash mismatch")
    original_rules = read_project_rules(board.with_suffix(".kicad_pro"))
    sync_candidate_kicad_pro(board.with_suffix(".kicad_pro"), entry["fab_tier"])
    manifest = extract_reference_manifest_v04(board)
    pads = sum(len(fp["pads"]) for fp in manifest["footprint_geometry"].values())
    if pads <= 0 or pads != entry["pads"]:
        raise ValueError("frozen task pad count mismatch")
    task = build_task_contract(
        task_id=entry["id"], board_path=board, fab_tier=entry["fab_tier"],
        reference_pad_count=pads, reference_sha256=manifest_canonical_sha256(manifest),
        input_sha256=entry["stripped_sha256"], project_rules=original_rules,
    )
    write_json(board.parent / "task.json", task)
    return board, task, manifest


def stable_verdict(verdict):
    copy = json.loads(json.dumps(verdict))
    if copy.get("drc_summary"):
        copy["drc_summary"].pop("elapsed_s", None)
    return copy


def validate_run_evidence(result, catalog):
    """Validate relationships that JSON Schema cannot express."""
    rows = result["tasks"]
    ids = {r["task_id"] for r in rows}
    if len(rows) != result["task_count"] or len(ids) != len(rows) or not ids <= catalog.keys():
        raise ValueError("Run task count or identity mismatch")
    env = result["environment"]
    if (env["judge_version"] != JUDGE_V04_VERSION or env["kicad_version"] != KICAD_VERSION_PIN
            or env["kicad_base_image"] != KICAD_IMAGE
            or env["freerouting_reference_version"] != FREEROUTING_VERSION):
        raise ValueError("Run environment differs from pinned benchmark")
    for row in rows:
        task = catalog[row["task_id"]]
        if row["input_sha256"] != task["stripped_sha256"]:
            raise ValueError(f"Input hash mismatch for {row['task_id']}")
        v = row["verdict"]
        if row["judge_status"] != "COMPLETED":
            continue
        d = v["drc_summary"]
        m = v["continuous_metrics"]["drc"]
        if (v["task_id"] != row["task_id"] or v["judge_version"] != env["judge_version"]
                or v["kicad_version"] != env["kicad_version"] or d["kicad_version"] != env["kicad_version"]):
            raise ValueError(f"Judge identity mismatch for {row['task_id']}")
        if (m["reference_pad_count"] != task["pads"]
                or m != drc_continuous_metrics(d, task["pads"])):
            raise ValueError(f"Inconsistent DRC evidence for {row['task_id']}")
        expected_pass = v["hard_gates_status"] == "PASS"
        if (v["drc_passed"] is not expected_pass
                or (v["integrity"] == "BLOCKED") != (v["hard_gates_status"] == "BLOCKED")
                or (v["hard_gates_status"] == "BLOCKED" and v["kicad_raw_drc_passed"] is not None)):
            raise ValueError(f"Inconsistent gate status for {row['task_id']}")


def score(image, trusted, timeout):
    rc, raw, elapsed = container(image, [], mount(trusted, "/judge-input"), timeout)
    if rc != 0:
        return None, elapsed
    return json.loads(raw), elapsed


def run_task(entry, cache, solver_image, judge_image, command, timeout, verify_twice, scratch):
    with tempfile.TemporaryDirectory(prefix="nutpcb-task-", dir=scratch) as tmp:
        directory = Path(tmp).resolve()
        board, task, manifest = stage_task(entry, cache, directory)
        output = directory / "solver-output"
        output.mkdir()
        rc, _, elapsed = container(
            solver_image, command, mount(board.parent, "/task") + mount(output, "/output", writable=True),
            timeout, solver=True,
        )
        if rc == 125:
            raise RuntimeError("Docker could not start the solver")
        row = {
            "task_id": task["id"], "input_sha256": task["input_sha256"], "solver_wall_s": elapsed,
            "solver_status": "TIMEOUT" if rc is None else "FAILED" if rc else "MISSING_BOARD",
            "candidate_sha256": None, "judge_status": "NOT_RUN", "judge_wall_s": None,
            "verdict": None, "recompute_match": None,
        }
        if rc != 0:
            return row
        try:
            candidate = read_board(output / "design.kicad_pcb")
        except (OSError, ValueError):
            return row

        trusted = directory / "judge-input"
        trusted.mkdir()
        project = trusted / "project"
        project.mkdir()
        stage_project(task, board.parent, project)
        (trusted / "candidate.kicad_pcb").write_bytes(candidate)
        write_json(trusted / "task.json", task)
        write_json(trusted / "reference.json", manifest)
        verdict, judge_elapsed = score(judge_image, trusted, 300)
        row.update(solver_status="PRODUCED", candidate_sha256=hashlib.sha256(candidate).hexdigest(),
                   judge_status="COMPLETED" if verdict else "EVALUATOR_ERROR",
                   judge_wall_s=judge_elapsed, verdict=verdict)
        if verify_twice and verdict is not None:
            repeated, _ = score(judge_image, trusted, 300)
            row["recompute_match"] = repeated is not None and stable_verdict(verdict) == stable_verdict(repeated)
        return row


def matrix(result):
    if any(task.get("recompute_match") is False for task in result["tasks"]):
        raise ValueError("Cannot export a matrix after inconsistent judge recomputation")
    rows = []
    for task in result["tasks"]:
        verdict = task["verdict"] or {}
        drc = (verdict.get("continuous_metrics") or {}).get("drc") or {}
        rows.append({
            "task_id": task["task_id"],
            "error_count": drc.get("error_count"),
            "reference_pad_count": drc.get("reference_pad_count"),
            "errors_per_pad": drc.get("errors_per_pad"),
            "unconnected_count": (verdict.get("drc_summary") or {}).get("unconnected_count"),
        })
    return {
        "schema": "nutpcb.drc-matrix/1",
        "run_id": result["run_id"],
        "solver": result["solver"]["name"],
        "kicad_version": result["environment"]["kicad_version"],
        "rows": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--judge-image", required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--matrix-output", type=Path)
    parser.add_argument("--scratch", type=Path, default=Path.home() / ".cache/nutpcb/scratch")
    parser.add_argument("--verify-twice", action="store_true")
    parser.add_argument("tasks", nargs="+")
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    catalog = json.loads((ROOT / "docs/data/routing-tasks.json").read_text())
    entries = {e["id"]: e for e in catalog["tasks"]}
    if len(set(args.tasks)) != len(args.tasks) or any(t not in entries for t in args.tasks):
        parser.error("task IDs must be distinct IDs in the public routing catalog")
    solver_id = image_id(config["image"])
    grader_id = image_id(args.judge_image)
    if not all(IMAGE_ID.fullmatch(x) for x in (solver_id, grader_id)) or solver_id == grader_id:
        parser.error("solver and judge require distinct local image IDs")
    from jsonschema import Draft202012Validator

    schema = json.loads((ROOT / "schemas/benchmark-run.schema.json").read_text())
    result = {
        "schema": "nutpcb.benchmark-run/1", "runner": "nutpcb-per-task-docker/1",
        "run_id": uuid.uuid4().hex, "task_count": len(args.tasks),
        "solver": {
            "name": config["name"], "model": config["model"], "harness": config["harness"],
            "tools": config["tools"],
            "image_id": solver_id, "command": config["command"],
        },
        "environment": {
            "judge_version": JUDGE_V04_VERSION, "judge_image_id": grader_id,
            "kicad_version": KICAD_VERSION_PIN, "kicad_base_image": KICAD_IMAGE,
            "freerouting_reference_version": FREEROUTING_VERSION, "platform": "linux/amd64",
        },
        "timing": {"scope": TIME_SCOPE, "timeout_s": config["timeout_s"]},
        "tasks": [],
    }
    validator = Draft202012Validator(schema)
    for key in ("solver", "environment", "timing"):
        validator.evolve(schema={"$defs": schema["$defs"], "$ref": f"#/$defs/{key}"}).validate(result[key])
    if args.output.exists() or (args.matrix_output and
            (args.matrix_output.exists() or args.matrix_output.resolve() == args.output.resolve())):
        parser.error("result and matrix output paths must be distinct new files")
    args.scratch.mkdir(parents=True, exist_ok=True)
    rows = result["tasks"]
    for task in args.tasks:
        print(f"Running {task}", flush=True)
        row = run_task(entries[task], args.cache.resolve(), solver_id, grader_id,
                       config["command"], config["timeout_s"], args.verify_twice, args.scratch)
        rows.append(row)
        print(f"{task}: {row['solver_status']} / {row['judge_status']}", flush=True)
    validator.validate(result)
    validate_run_evidence(result, entries)
    failed = any(row["judge_status"] != "COMPLETED" or
                 (args.verify_twice and row["recompute_match"] is not True) for row in rows)
    with args.output.open("x") as stream:
        json.dump(result, stream, allow_nan=False, ensure_ascii=False, indent=2)
        stream.write("\n")
    if args.matrix_output and not failed:
        with args.matrix_output.open("x") as stream:
            json.dump(matrix(result), stream, allow_nan=False, ensure_ascii=False, indent=2)
            stream.write("\n")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
