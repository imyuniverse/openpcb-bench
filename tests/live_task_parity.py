"""Compare /task self-test and independent worker on rebuilt script 12 candidates."""
import argparse
import hashlib
from importlib import import_module
import json
from pathlib import Path
import subprocess
import tempfile

from openpcb.task_files import read_board, stage_project

runner = import_module("scripts.15_run_benchmark")


def compare(entry, args, candidate):
    with tempfile.TemporaryDirectory(dir=args.scratch) as tmp:
        work = Path(tmp)
        board, task, manifest = runner.stage_task(entry, args.cache, work)
        trusted = work / "trusted"
        (trusted / "project").mkdir(parents=True)
        stage_project(task, board.parent, trusted / "project")
        runner.write_json(trusted / "reference.json", manifest)
        runner.write_json(trusted / "task.json", task)
        data = read_board(args.run / candidate["artifact"])
        if hashlib.sha256(data).hexdigest() != candidate["routed_sha256"]:
            raise ValueError("candidate hash mismatch")
        (trusted / "candidate.kicad_pcb").write_bytes(data)
        output = work / "out"
        output.mkdir()
        (output / "design.kicad_pcb").write_bytes(data)
        base = ["docker", "run", "--rm", "--network=none", "--platform", "linux/amd64",
                "--read-only", "--tmpfs", "/tmp:rw", "-e", "HOME=/tmp"]
        official = json.loads(subprocess.check_output(base + [
            "-v", f"{trusted}:/judge-input:ro", args.image], timeout=300))
        process = subprocess.run(base + [
            "-v", f"{board.parent}:/task:ro", "-v", f"{output}:/output:ro",
            "--entrypoint", "python3", args.image, "-m", "openpcb.self_test",
            "--task", "/task/task.json", "--board", "/output/design.kicad_pcb"],
            timeout=300, stdout=subprocess.PIPE)
        summary = json.loads(process.stdout)
        if process.returncode not in (0, 1):
            raise RuntimeError(summary)
        fields = ["hard_gates_status", "layers", "kicad_raw_drc_passed", "drc_passed", "judge_version", "kicad_version"]
        expected = {k: official[k] for k in fields}
        expected.update(drc_error_count=official["drc_summary"]["error_count"],
                        unconnected_count=official["drc_summary"]["unconnected_count"],
                        schematic_parity_error_count=official["drc_summary"]["schematic_parity_error_count"],
                        failing_rules=sorted({f["rule_id"] for f in official["findings"]
                                              if f["status"] in ("FAIL", "BLOCKED")}))
        if any(summary[k] != v for k, v in expected.items()) or (process.returncode == 0) != official["drc_passed"]:
            raise ValueError((entry["id"], expected, summary))
        print(entry["id"], expected["hard_gates_status"], expected["drc_error_count"], "matched", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("run", type=Path)
    p.add_argument("cache", type=Path)
    p.add_argument("image")
    p.add_argument("--scratch", type=Path, default=Path.cwd())
    args = p.parse_args()
    args.scratch = args.scratch.resolve()
    rows = json.loads((args.run / "freerouting_rerun.json").read_text())["tasks"]
    candidates = {r["id"]: r for r in rows}
    for entry in json.loads(runner.routing.CATALOG.read_text())["tasks"]:
        compare(entry, args, candidates[entry["id"]])
