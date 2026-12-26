"""Check pairing, denominators and aggregates of the archived diagnostic run."""
import json
from pathlib import Path

base = Path(__file__).resolve().parent / "evidence"


def read(name):
    return json.loads((base / (name + ".json")).read_text())


def check():
    d2 = read("world128")
    assert [r["id"] for r in d2] == [f"board_{i:05}" for i in range(128)]
    assert all(r["clean_pass"] is True and r["drv_errors_only"] == 0 for r in d2)
    history = json.loads((base.parents[2] / "results/v0.4/freerouting_rerun.json").read_text())
    ref = {r["id"]: r for r in history["tasks"]}
    world = {r["id"]: r for r in read("world9")}
    local = {r["id"]: r for r in read("replay")["rows"]}
    assert len(ref) == len(read("world9")) == len(read("replay")["rows"]) == 9
    assert ref.keys() == world.keys() == local.keys()
    for key, row in local.items():
        assert row["local_sha"] == world[key]["sha256"]
        assert row["published_sha"] == ref[key]["routed_sha256"]
        assert row["binary"] == ref[key]["binary_sha256"]
        for mode in ("strict", "native"):
            v = row["variants"][mode]
            assert v["opens"] == v["parity"] == world[key]["drv_unconnected"] == 0
            assert v["errors"] == ref[key]["drc_errors"] == sum(v["breakdown"].values())
        assert world[key]["drv_errors_only"] == sum(e["count"] for e in world[key]["errors_by_type"])
    assert sum(r["drv_errors_only"] for r in world.values()) == 874
    assert sum(r["drc_errors"] for r in ref.values()) == 302
    assert read("cap") == {str(i): min(i, 199) for i in (0, 198, 199, 200, 201, 400, 771)}
    variants = {r["case"]: r for r in read("cross")}
    assert len(variants) == 8 and all(r["opens"] == 0 for r in variants.values())
    for key, a, b in (("pressure-control", 237, 301), ("power-mon", 0, 1), ("temperature-display", 0, 0)):
        pair = [variants[f"{key}-{v}-original"] for v in ("2.1", "2.6")]
        assert pair[0]["dsn_sha256"] == pair[1]["dsn_sha256"]
        assert [r["errors"] for r in pair] == [a, b]
    assert [variants[f"pressure-control-{v}-aligned"]["errors"] for v in ("2.1", "2.6")] == [2, 2]


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Run without -O")
    check()
    print("Paired evidence OK")
