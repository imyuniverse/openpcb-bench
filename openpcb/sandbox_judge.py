"""Trusted worker. The only solver-controlled input is the candidate PCB bytes."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from .judge import manifest_canonical_sha256
from .task_files import stage_project
from .task_eval import evaluate_task_board
from .versions import JUDGE_V04_VERSION, KICAD_VERSION_PIN


def main() -> None:
    version = subprocess.check_output(["kicad-cli", "version"], text=True).strip()
    if version != KICAD_VERSION_PIN:
        raise RuntimeError(f"unexpected KiCad version: {version}")
    source = Path("/judge-input")
    task = json.loads((source / "task.json").read_text())
    manifest = json.loads((source / "reference.json").read_text())
    if manifest_canonical_sha256(manifest) != task["reference_sha256"]:
        raise RuntimeError("trusted reference hash mismatch")

    directory = Path("/tmp/score")
    directory.mkdir()
    board = directory / task["board"]
    shutil.copyfile(source / "candidate.kicad_pcb", board)
    stage_project(task, source / "project", directory)

    verdict = evaluate_task_board(board, task, manifest, in_sandbox=True)
    observed = (verdict.get("drc_summary") or {}).get("kicad_version")
    if observed != version or verdict.get("kicad_version") != version:
        raise RuntimeError(f"unexpected DRC engine version: {observed}")
    if verdict.get("judge_version") != JUDGE_V04_VERSION:
        raise RuntimeError("unexpected judge version")
    print(json.dumps(verdict, allow_nan=False, sort_keys=True))


if __name__ == "__main__":
    main()
