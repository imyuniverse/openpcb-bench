"""Diagnostic: vary the number of 0.20 mm tracks against an unchanged 0.40 mm floor."""
import collections
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

import pcbnew

source, = Path("/boards").glob("run_pressure-control_*/scored/*.kicad_pcb")
observations = {}
with tempfile.TemporaryDirectory() as tmp:
    board = Path(tmp) / source.name
    project = source.with_suffix(".kicad_pro")
    shutil.copyfile(project, board.with_suffix(".kicad_pro"))
    loaded = pcbnew.LoadBoard(str(source))
    tracks = [t for t in loaded.GetTracks() if type(t) is pcbnew.PCB_TRACK]
    for count in (0, 198, 199, 200, 201, 400, len(tracks)):
        for i, track in enumerate(tracks):
            track.SetWidth(pcbnew.FromMM(0.2 if i < count else 0.4))
        if not pcbnew.SaveBoard(str(board), loaded):
            raise RuntimeError("cannot write diagnostic board")
        report = board.with_suffix(f".{count}.json")
        subprocess.run(["kicad-cli", "pcb", "drc", "--format", "json", "--all-track-errors",
                        "--severity-all", "--output", str(report), str(board)], check=True,
                       stdout=subprocess.DEVNULL)
        data = json.loads(report.read_text())
        errors = collections.Counter(v["type"] for v in data["violations"] if v["severity"] == "error")
        observations[count] = errors["track_width"]
print(json.dumps(observations))
