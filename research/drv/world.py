"""Run in PCBRouteAgent's pinned environment. No model calls."""
import argparse
import hashlib
import json
from pathlib import Path

from route_agent.eval_official import official_score


def score(directory, d2):
    if d2:
        expected = [f"board_{i:05}" for i in range(128)]
        rows = [(key, directory / (key + ".kicad_pcb"), None) for key in expected]
    else:
        ledger = json.loads((directory / "freerouting_rerun.json").read_text())
        rows = [(r["id"], directory / r["artifact"], r["routed_sha256"]) for r in ledger["tasks"]]
        if len(rows) != 9 or len({r[0] for r in rows}) != 9:
            raise ValueError("expected nine distinct boards")
    for key, board, expected_hash in rows:
        project = board.with_suffix(".kicad_pro")
        digest = hashlib.sha256(board.read_bytes()).hexdigest()
        if (expected_hash and digest != expected_hash) or not project.is_file():
            raise ValueError(f"Invalid evidence for {key}")
        result = official_score(str(board), str(project), reward_config="drc_dense_errors_only_eval")
        fields = ("clean_pass", "drv_errors_only", "drv_unconnected", "errors_by_type",
                  "via_count", "wirelength_mm", "routability")
        yield {"id": key, "sha256": digest, **{k: result[k] for k in fields}}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("directory", type=Path)
    p.add_argument("--d2", action="store_true")
    args = p.parse_args()
    print(json.dumps(list(score(args.directory, args.d2)), indent=2, allow_nan=False))
