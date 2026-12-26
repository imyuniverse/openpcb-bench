"""Replay only, outside the leaderboard. Requires pinned binaries and clean new output."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from openpcb.kicad_runner import import_ses, run_kicad_drc
from openpcb.routers import FREEROUTING_BIN, verify_freerouting_binary

JAR_SHA = "2c07d58f75dac03782664081e7a58b41c25400d871a9fcf166a2ea6fe60d5def"


def align_pressure(dsn, project):
    """Specific controlled experiment, not a general DSN rewriter."""
    r = project["board"]["design_settings"]["rules"]
    if [r[k] for k in ("min_track_width", "min_via_diameter", "min_through_hole_diameter")] != [0.4, 1.4, 0.5]:
        raise ValueError("Unexpected pressure-control project")
    via = "Via[0-1]_600:300_um"
    block = f'(padstack "{via}"\n      (shape (circle F.Cu 600))\n      (shape (circle B.Cu 600))'
    if dsn.count(block) != 1 or dsn.count("(width 200)") != 2 or dsn.count(via) != 3:
        raise ValueError("Unexpected pressure-control DSN")
    return (dsn.replace(block, block.replace(".Cu 600", ".Cu 1400"))
            .replace(via, "Via[0-1]_1400:500_um").replace("(width 200)", "(width 400)"))


def route(args, name, source, dsn, passes, legacy, aligned=False):
    directory = args.out / name
    directory.mkdir()
    inp, ses = directory / "in.dsn", directory / "out.ses"
    pro = source.with_suffix(".kicad_pro")
    if aligned:
        inp.write_text(align_pressure(dsn.read_text(), json.loads(pro.read_text())))
    else:
        shutil.copyfile(dsn, inp)
    cmd = (["java", "-Djava.awt.headless=true", f"-Djava.io.tmpdir={directory}",
            "-Xmx4g", "-jar", str(args.jar)] if legacy else [str(FREEROUTING_BIN)])
    cmd += ["-de", str(inp), "-do", str(ses), "-mp", str(passes)]
    if not args.d2:
        cmd += ["-mt", "1"]
    with (directory / "router.log").open("w") as log:
        subprocess.run(cmd, cwd=directory, timeout=1800 if args.d2 else 45,
                       check=True, stdout=log, stderr=subprocess.STDOUT)
    if not ses.stat().st_size:
        raise RuntimeError("Empty SES")
    if args.d2:
        from methods.baselines.rule_based._converters import convert_ses
        target = args.out / source.name
        convert_ses(ses, source, target)
        shutil.copyfile(pro, target.with_suffix(".kicad_pro"))
        return name
    for f in source.parent.iterdir():
        if f.suffix in {".kicad_sch", ".kicad_pro", ".kicad_dru"}:
            shutil.copyfile(f, directory / f.name)
    target = directory / source.name
    if not import_ses(source, ses, target)["ok"]:
        raise RuntimeError("SES import failed")
    drc = run_kicad_drc(target, schematic_parity=True)
    if not drc["ok"] or drc["schematic_parity_count"] != 0:
        raise RuntimeError("DRC or parity check unavailable")
    return {"case": name, "errors": drc["error_count"], "opens": drc["unconnected_count"],
            "dsn_sha256": sha256(inp.read_bytes()).hexdigest(),
            "pcb_sha256": sha256(target.read_bytes()).hexdigest()}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path, help="D2 test + dsn parent or script 12 run directory")
    p.add_argument("out", type=Path)
    p.add_argument("jar", type=Path)
    p.add_argument("--d2", action="store_true")
    p.add_argument("--jobs", type=int, default=2)
    args = p.parse_args()
    args.jar, args.out = args.jar.resolve(), args.out.resolve()
    if sha256(args.jar.read_bytes()).hexdigest() != JAR_SHA:
        raise ValueError("Wrong Freerouting JAR")
    args.out.mkdir(parents=True, exist_ok=False)
    if args.d2:
        def replay(i):
            key = f"board_{i:05}"
            return route(args, key, args.root / "test" / (key + ".kicad_pcb"),
                         args.root / "dsn/test" / (key + "_unrouted.dsn"), 10, True)
        with ThreadPoolExecutor(args.jobs) as pool:
            rows = list(pool.map(replay, range(128)))
    else:
        verify_freerouting_binary()
        rows = []
        for key in ("pressure-control", "power-mon", "temperature-display"):
            source, = args.root.glob(f"run_{key}_*/unrouted/*.kicad_pcb")
            dsn = source.parents[1] / "router" / (source.stem + ".dsn")
            for legacy in (True, False):
                for aligned in ([False, True] if key == "pressure-control" else [False]):
                    name = f"{key}-{'2.1' if legacy else '2.6'}-{'aligned' if aligned else 'original'}"
                    rows.append(route(args, name, source, dsn, 15, legacy, aligned))
    (args.out / "manifest.json").write_text(json.dumps(rows, indent=2) + "\n")


if __name__ == "__main__":
    main()
