# Freerouting error counts on two cohorts

One independent rerun per case. These are diagnostics, outside the frozen leaderboard.
[PCBRouteAgent Tables 1–4](https://chip-ai-agent.github.io/assets/research/pcbrouteagent/PCBRouteAgent.pdf?v=e050a9e#page=11)
report **means** of 0.00 on synthetic D2 and 1.08, 11.94, 32.00 on the three real splits.
The first three tables reuse PCBWorld baselines. NutPCB sums KiCad JSON error
entries across nine different boards and records opens separately. PCBWorld's
[DRV includes missing connections](https://github.com/chip-ai-agent/PCBRouteAgent/blob/bbc3741307fbd872267b0e636336b78829aadd97/route_agent/cli/pipeline.py#L484-L489).
All nine had zero opens. No ranking between cohorts follows.

| Cohort | Engine | Boards | Errors summed | Mean |
|---|---|---:|---:|---:|
| Regenerated D2 test | PCBWorld | 128 | 0 | 0.00 |
| NutPCB S1 rerun | KiCad CLI 9.0.9 | 9 | 302 | 33.56 |
| Same nine files and projects | PCBWorld | 9 | 874 | 97.11 |

D2 reproduced the reported clean pass and DRV (128/128, zero). Mean length
412.36 mm and 2.44 vias differ from 409.8 mm and 2.48 in Table 1.
We matched test IDs and the upstream generation recipe, without historical board hashes.
S1 reuses a script 12 rebuild with the same router binary as the archive. All
nine raw file hashes differ from the historical run. Per-board error counts
match it under both native project and strict DRC. See [paired inputs](evidence/replay.json)
and [official scores](evidence/world9.json).

Seven S1 boards give zero on both engines. Power-mon gives one on both
(0.1975 mm clearance vs 0.20 mm). Pressure-control gives 301 vs 873.
Both report 51 hole and 51 via diameter entries. Width contributes 199 vs 771.
Holding the project fixed, [injecting 0, 198, 199, 200, 201, 400, 771 narrow tracks](evidence/cap.json)
yielded 0, 198, 199, 199, 199, 199, 199 width errors on this CLI even with
all-track-errors. This tests a reporting limit for this rule and setup only.
Counts are report entries, potentially truncated, and multiple rules can flag one via.

## Same DSN, different routers

| S1 diagnostic input | 2.1.0 CLI errors | 2.6.0 CLI errors |
|---|---:|---:|
| temperature-display | 0 | 0 |
| power-mon | 0 | 1 |
| pressure-control as exported | 237 | 301 |
| pressure-control with corrected DSN | 2 | 2 |

All eight have zero opens. The pressure-control default class supplies
0.20/0.60/0.30 mm width/via/hole to DSN. Project minima are 0.40/1.40/0.50.
Only the experimental DSN changed. The project, scorer and frozen records stayed
fixed. Residuals were two dangling ends (2.1) and two 0.30 mm widths (2.6).
Neither cleared DRC. The two versions also differ in runtime and defaults.
The experiment does not isolate the implementation change behind PowerMon.
A single run does not establish variance. Never drop project files to reduce counts.

## Reproduce

Run python research/drv/verify.py for the archived evidence. For live runs use fresh
output directories and the repository dependencies. Set A to an absolute checkout of
[PCBRouteAgent bbc3741](https://github.com/chip-ai-agent/PCBRouteAgent/tree/bbc3741307fbd872267b0e636336b78829aadd97)
with PCBWorld b3d62f5 and Engine 7a31e0c. Build the upstream engine and use its
Python environment for generation and world.py. This run used Linux arm64 for
PCBWorld, KiCad 9.0.9 linux/amd64 for pcbnew and CLI, and arm64 macOS Java 21
for the SHA-checked 2.1.0 jar. Set JAR to the absolute path. No model key is used.

    W="$A/third_party/PCBWorld"
    R="$PWD/research/drv"
    export PYTHONPATH="$A:$W:$W/build_rl/pcbnew/python/rl:$PYTHONPATH"
    SKIP_TRAIN=1 SKIP_VAL=1 TEST_N=128 TEST_SEED=9999 TEST_DIR="$PWD/d2/test" bash "$W/tools/datagen/synthetic_generator/generate_2layer_v2.sh"
    DRVZERO_DATA_DIR="$PWD/d2" SYNTH2L_PCB_ROOT="$PWD/d2" SYNTH2L_DSN_ROOT="$PWD/d2/dsn" python3 "$W/engine/pcbnew_prep/make_dsn_orp_synth.py" --splits test --report "$PWD/d2/prep.json"
    python "$R/route.py" d2 out128 "$JAR" --d2 --jobs 4
    python "$R/world.py" out128 --d2 > world128.json
    python scripts/12_v04_freerouting_rerun.py --run-dir rerun
    python "$R/world.py" rerun > world9.json
    python "$R/route.py" rerun cross "$JAR"
    docker run --rm --network none --platform linux/amd64 -v "$PWD/rerun:/boards:ro" -v "$R:/scripts:ro" kicad/kicad@sha256:e638b79b0321f29395a5b783e94bb9f3c73303e8da15da27b8f5cb4b67a37729 python3 /scripts/cap.py

Use the KiCad Python interpreter for DSN export. D2 uses the upstream SES
converter and ten passes. The three S1 probes use KiCad SES import, fifteen
passes, one thread and a 45 s process timeout. Treat any missing output as an
incomplete run. Do not overwrite historical data with these observations.
