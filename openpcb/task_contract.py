"""Per-task routing contract shared by task materialization and the Docker runner.

A task.json describes the self-contained contract a solver receives in /task:
strict KiCad DRC rules, fab-tier capability minima, original project rules with
explicit stricter-rule resolution, required input files, deliverables and the
self-test command that invokes the same judge path used for scoring.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

from .bom_snapshot import resolve_fab_tier
from .kicad_runner import _STRICT_KICAD_DRC_ERROR_RULES, _write_tier_kicad_pro

TASK_CONTRACT_SCHEMA = "nutpcb.routing-task/1"
TASK_VERSION = "routing-v1"
FAB_LIMIT_KEYS = (
    "min_track_mm",
    "min_drill_mm",
    "min_annular_ring_mm",
    "min_drill_to_copper_mm",
    "min_mask_sliver_mm",
)
# (fab limit, original project rule key) pairs where both express the same physical minimum.
FAB_PROJECT_RULE_PAIRS = (
    ("min_track_mm", "min_track_width"),
    ("min_drill_mm", "min_through_hole_diameter"),
    ("min_annular_ring_mm", "min_via_annular_width"),
    ("min_drill_to_copper_mm", "min_hole_clearance"),
    ("min_mask_sliver_mm", "solder_mask_min_width"),
)
# Original-project rules with no single tier-limit counterpart; the judge preserves them verbatim.
PROJECT_ONLY_RULES = (
    "min_clearance",
    "min_connection",
    "min_copper_edge_clearance",
    "min_hole_to_hole",
    "min_microvia_diameter",
    "min_microvia_drill",
    "min_resolved_spokes",
    "min_silk_clearance",
    "min_text_height",
    "min_text_thickness",
    "min_groove_width",
    "solder_mask_clearance",
    "solder_mask_to_copper_clearance",
)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    return float(value)


def _clean(value: float | None) -> float | None:
    return None if value is None else round(float(value), 6)


def read_project_rules(pro_path: Path | None) -> dict[str, Any]:
    """Read board.design_settings.rules from a .kicad_pro file (empty when absent)."""
    if pro_path is None or not pro_path.is_file():
        return {}
    data = json.loads(pro_path.read_text(encoding="utf-8"))
    rules = data.get("board", {}).get("design_settings", {}).get("rules", {})
    return dict(rules) if isinstance(rules, dict) else {}


def sync_candidate_kicad_pro(pro_path: Path, fab_tier: str) -> None:
    """Apply the judge's strict-DRC promotion and tier defaults to the candidate-side project.

    Explicit original-project rules are never relaxed; this matches the staging transform in
    openpcb.kicad_runner.run_kicad_drc exactly so local self-tests see the scoring severities.
    """
    tier_rules = resolve_fab_tier(fab_tier)
    base = pro_path if pro_path.is_file() else None
    _write_tier_kicad_pro(
        pro_path,
        tier_rules,
        base_pro=base,
        strict_drc=True,
    )


def resolve_rules(project_rules: dict[str, Any], fab_tier: str) -> dict[str, Any]:
    """Build the explicit rule-resolution block for one task."""
    tier_cfg = resolve_fab_tier(fab_tier)
    limits = {key: float(tier_cfg[key]) for key in FAB_LIMIT_KEYS}
    resolution: list[dict[str, Any]] = []

    def classify(rule: str, project_key: str | None, fab_min: float | None) -> dict[str, Any]:
        p = _num(project_rules.get(project_key)) if project_key else None
        row: dict[str, Any] = {
            "rule": rule,
            "project_rule": project_key,
            "project_value": _clean(p),
            "fab_tier_minimum": _clean(fab_min),
            "effective_minimum": _clean(fab_min),
            "governing": "fab_tier",
            "stricter_by": f"fab_tier ({fab_tier})",
            "unit": "mm",
        }
        if fab_min is None:
            if p is None:
                row["governing"] = "unset"
                row["stricter_by"] = "unset"
                row["effective_minimum"] = None
            else:
                row["effective_minimum"] = _clean(p)
                row["governing"] = "project"
                row["stricter_by"] = "project (.kicad_pro)"
            return row
        if p is None:
            return row
        if p > fab_min + 1e-9:
            row["effective_minimum"] = _clean(p)
            row["governing"] = "project"
            row["stricter_by"] = "project (.kicad_pro)"
        elif abs(p - fab_min) <= 1e-9:
            row["effective_minimum"] = _clean(p)
            row["governing"] = "equal"
            row["stricter_by"] = "equal (project and fab tier)"
        return row

    for fab_key, pro_key in FAB_PROJECT_RULE_PAIRS:
        resolution.append(classify(fab_key, pro_key, limits[fab_key]))

    # A via outer diameter is bounded independently by drill + 2 * annular ring.
    derived_via = round(limits["min_drill_mm"] + 2.0 * limits["min_annular_ring_mm"], 4)
    resolution.append({
        **classify("min_via_diameter_mm", "min_via_diameter", derived_via),
        "derived_from": "min_drill_mm + 2 * min_annular_ring_mm",
    })

    effective = {r["rule"]: r["effective_minimum"] for r in resolution}
    # This combines project and tier constraints, unlike the tier-only derived floor.
    via_floor = max(effective["min_via_diameter_mm"],
                    effective["min_drill_mm"] + 2 * effective["min_annular_ring_mm"])
    project_only: list[dict[str, Any]] = []
    for key in PROJECT_ONLY_RULES:
        val = _num(project_rules.get(key))
        if val is None or val <= 0:
            continue
        project_only.append({
            "rule": key,
            "project_rule": key,
            "project_value": _clean(val),
            "fab_tier_minimum": None,
            "effective_value": _clean(val),
            "governing": "project",
            "stricter_by": "project (.kicad_pro)",
            "unit": "count" if key == "min_resolved_spokes" else "mm",
            "note": "preserved verbatim by the judge; never relaxed by the fab tier",
        })

    stricter_project: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in resolution:
        if row["governing"] != "project":
            continue
        stricter_project.append({
            "rule": row["rule"],
            "project_rule": row["project_rule"],
            "project_value": row["project_value"],
            "fab_tier_minimum": row["fab_tier_minimum"],
            "effective_minimum": row["effective_minimum"],
            "governing": "project",
            "stricter_by": "project (.kicad_pro)",
            "unit": "mm",
            **({"derived_from": row["derived_from"]} if "derived_from" in row else {}),
        })
        seen.add(row["rule"])
    for row in project_only:
        if row["rule"] in seen:
            continue
        stricter_project.append({
            "rule": row["rule"],
            "project_rule": row["project_rule"],
            "project_value": row["project_value"],
            "fab_tier_minimum": None,
            "effective_minimum": row["effective_value"],
            "governing": "project",
            "stricter_by": "project (.kicad_pro)",
            "unit": row["unit"],
            "scope": "project_only",
        })
        seen.add(row["rule"])
    return {
        "strict_drc": {
            "source": "openpcb/kicad_runner.py:_STRICT_KICAD_DRC_ERROR_RULES",
            "promoted_severity": "error",
            "count": len(_STRICT_KICAD_DRC_ERROR_RULES),
            "rules": list(_STRICT_KICAD_DRC_ERROR_RULES),
            "severities": {rule: "error" for rule in _STRICT_KICAD_DRC_ERROR_RULES},
        },
        "fab_tier": {
            "tier": tier_cfg["tier"],
            "label": tier_cfg.get("label"),
            "source": f"data/frozen_bom_snapshot_v0.json#fab_tiers.{tier_cfg['tier']}",
            "limits": limits,
        },
        "project_rules": project_rules,
        "rule_resolution": resolution,
        "combined_through_via_min_mm": _clean(via_floor),
        "stricter_project_rules": stricter_project,
        "project_only_rules": project_only,
    }


def input_file_entries(board_path: Path) -> list[dict[str, Any]]:
    """List every task fixture file present beside the unrouted board (deterministic order)."""
    entries: list[dict[str, Any]] = []

    def add(path: Path, role: str, required: bool) -> None:
        if not path.is_file():
            return
        entries.append({
            "path": path.name,
            "role": role,
            "required": required,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        })

    add(
        board_path,
        "unrouted KiCad 9.0.9 PCB; route all nets without moving footprints or changing the outline",
        True,
    )
    parent = board_path.parent
    for path in sorted(parent.glob("*.kicad_pro")):
        if path.name == board_path.with_suffix(".kicad_pro").name:
            add(
                path,
                "KiCad project with strict DRC severities and fab-tier defaults synchronized; original stricter project rules preserved",
                True,
            )
        else:
            add(path, "additional KiCad project file preserved verbatim by the judge", True)
    for path in sorted(parent.glob("*.kicad_sch")):
        is_root = path.name == board_path.with_suffix(".kicad_sch").name
        add(
            path,
            "root schematic; required by the judge schematic-parity check" if is_root
            else "hierarchical schematic sheet referenced by the root schematic; preserved verbatim",
            True,
        )
    for path in sorted(parent.glob("*.kicad_dru")):
        add(path, "custom KiCad design rules preserved verbatim by the judge", True)
    return entries


def build_prompt(
    task_id: str,
    board_name: str,
    fab_tier: str,
    rules: dict[str, Any],
    inputs: list[dict[str, Any]],
    reference_pad_count: int,
    reference_sha256: str,
) -> str:
    limits = rules["fab_tier"]["limits"]
    strict_rules = rules["strict_drc"]["rules"]
    lines: list[str] = []
    lines.append(f"# NutPCB routing task: {task_id}")
    lines.append("")
    lines.append("## Objective")
    lines.append(
        "Starting from the unrouted board, route every net on the existing copper layers while preserving "
        "the board outline, component placement, netlist, schematic and project rules. "
        "Primary target: pass Integrity, L1, schematic parity and L2 fabrication limits with zero unconnected items and zero strict KiCad 9.0.9 DRC errors. "
        "Secondary, non-gating quality metrics: total trace length, via count and the track-angle Craft score. "
        "Any routing method or planner is allowed; this task does not prescribe an algorithm or tool."
    )
    lines.append("")
    lines.append("## Input files (read-only task directory)")
    for item in inputs:
        req = "required" if item["required"] else "optional"
        lines.append(
            f"- `{item['path']}` ({item['role']}; {req}; sha256 `{item['sha256']}`)"
        )
    lines.append(
        f"- `task.json` (this contract; reference pad count = {reference_pad_count}, "
        f"manifest sha256 = `{reference_sha256}`)"
    )
    lines.append("")
    lines.append("## Design rules")
    lines.append(
        f"Fab tier: `{fab_tier}`. Scoring promotes all {len(strict_rules)} strict KiCad DRC rules to "
        "severity `error` and applies the manufacturing minima below. The candidate `.kicad_pro` "
        "has already been synchronized with those strict severities (plus any fine-tier defaults); "
        "original stricter project rules are preserved."
    )
    lines.append("")
    lines.append(f"### Strict DRC rules ({len(strict_rules)} rules, all severity=error)")
    lines.append(", ".join(f"`{r}`" for r in strict_rules))
    lines.append("")
    lines.append("### Manufacturing capability minima")
    lines.append(f"- `min_track_mm` = {limits['min_track_mm']} mm")
    lines.append(f"- `min_drill_mm` = {limits['min_drill_mm']} mm")
    lines.append(f"- `min_annular_ring_mm` = {limits['min_annular_ring_mm']} mm")
    lines.append(f"- `min_drill_to_copper_mm` = {limits['min_drill_to_copper_mm']} mm")
    lines.append(f"- `min_mask_sliver_mm` = {limits['min_mask_sliver_mm']} mm")
    lines.append("")
    lines.append("### Rule resolution: project rules vs fab-tier minima (stricter value wins)")
    for row in rules["rule_resolution"]:
        if row["fab_tier_minimum"] is None and row["project_value"] is None:
            continue
        p = "unset" if row["project_value"] is None else f"{row['project_value']} mm"
        f = "n/a" if row["fab_tier_minimum"] is None else f"{row['fab_tier_minimum']} mm"
        eff = "unset" if row["effective_minimum"] is None else f"{row['effective_minimum']} mm"
        lines.append(
            f"- `{row['rule']}` (project `{row['project_rule']}`={p}; fab tier={f}): "
            f"effective minimum {eff}; stricter side: {row['stricter_by']}."
        )
    lines.append(
        f"- Combined through-via diameter floor at minimum drill: {rules['combined_through_via_min_mm']} mm. "
        "For larger drills also require diameter >= actual drill + twice the effective annular ring."
    )
    if rules["project_only_rules"]:
        lines.append("")
        lines.append(
            "Original project-only rules preserved verbatim by the judge (never relaxed); "
            "stricter side: project (.kicad_pro):"
        )
        for row in rules["project_only_rules"]:
            lines.append(f"- `{row['rule']}` = {row['project_value']} {row['unit']} (project `.kicad_pro`)")
    lines.append("")
    lines.append("## Output format")
    lines.append(
        "- Write the routed KiCad 9.0.9 board to `/output/design.kicad_pcb` as a single bounded regular file "
        "(<= 32 MiB). Only this file crosses into scoring; solver-edited project rules or score JSON have no role in scoring."
    )
    lines.append(
        "- Keep all copper on the board's existing layer count, preserve every footprint/pad/net/outline/keepout "
        "and keep the schematic parity clean. Do not rely on editing `/task` (it is read-only)."
    )
    lines.append("")
    lines.append("## Self-test (same evaluator path as scoring)")
    lines.append("```sh")
    lines.append(
        "python3 -m openpcb.self_test --task /task/task.json --board /output/design.kicad_pcb"
    )
    lines.append("```")
    lines.append(
        "Run this in the benchmark Python environment with KiCad 9.0.9 available. It calls "
        "`openpcb.judge.evaluate_board` with the same arguments as the scoring worker "
        f"(`task_id=\"{task_id}\"`, `task_version=\"{TASK_VERSION}\"`, `fab_tier=\"{fab_tier}\"`, "
        "`reference_manifest` derived from the unrouted input board, "
        f"`expected_manifest_sha256=\"{reference_sha256}\"`, "
        f"`reference_pad_count={reference_pad_count}`, `schematic_parity=True`, with strict DRC applied internally) "
        "and exits 0 only when the hard gates pass. It reports `hard_gates_status`, "
        "`failing_rules` and any drill/process failure before submission. "
        "At the KiCad level the same `.kicad_pro` settings are used by "
        "`kicad-cli pcb drc --format json --severity-all --all-track-errors --schematic-parity --units mm`."
    )
    lines.append("")
    lines.append("## Metrics")
    lines.append(
        "- Hard gates: L1 integrity (closed outline, preserved netlist/geometry, connectivity, no shorts) "
        "and L2 (zero KiCad severity-error DRC violations, zero unconnected items, schematic parity clean, "
        "fab capability envelope satisfied)."
    )
    lines.append(
        "- Total trace length = sum of straight-segment Euclidean lengths plus arc lengths over all non-empty-net tracks."
    )
    lines.append("- Via count = count of PCB_VIA items on the board.")
    lines.append(
        "- Craft score = max(0, 100 - 2 * ordinary-net bends < 135 deg - 10 * high-speed/differential bends < 135 deg)."
    )
    lines.append("")
    lines.append(
        "Hard-gate result is connectivity + zero DRC first; trace length, vias and Craft are secondary visibility "
        "metrics only and never replace the DRC/connectivity gates."
    )
    return "\n".join(lines)


def build_task_contract(
    *,
    task_id: str,
    board_path: Path,
    fab_tier: str,
    reference_pad_count: int,
    reference_sha256: str,
    input_sha256: str | None = None,
    project_rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the complete per-task contract from an already-synchronized task directory."""
    pro_path = board_path.with_suffix(".kicad_pro")
    inputs = input_file_entries(board_path)
    actual = read_project_rules(pro_path)
    rules = resolve_rules(actual, fab_tier)
    classes = json.loads(pro_path.read_text()).get("net_settings", {}).get("classes", []) if pro_path.exists() else []
    presets = [{key: c.get(key) for key in ("name", "track_width", "via_diameter", "via_drill", "clearance")}
               for c in classes]
    if input_sha256 is None:
        input_sha256 = hashlib.sha256(board_path.read_bytes()).hexdigest()
    prompt = build_prompt(
        task_id, board_path.name, fab_tier, rules, inputs, reference_pad_count, reference_sha256
    )
    if presets:
        prompt += ("\n\n## Net classes (mm)\n"
                   "Track and via sizes are routing presets. They may be below the required minima. "
                   "Check exported DSN widths and via sizes before routing. Enforce clearance rules separately.\n"
                   + json.dumps(presets, ensure_ascii=False))
    return {
        "schema": TASK_CONTRACT_SCHEMA,
        "net_class_presets": presets,
        "original_project_rules": project_rules if project_rules is not None else actual,
        "id": task_id,
        "board": board_path.name,
        "fab_tier": fab_tier,
        "reference_pad_count": reference_pad_count,
        "reference_sha256": reference_sha256,
        "input_sha256": input_sha256,
        "strict_drc_rule_count": rules["strict_drc"]["count"],
        "strict_drc_rules": rules["strict_drc"]["rules"],
        "fab_tier_limits": rules["fab_tier"]["limits"],
        "project_rules": rules["project_rules"],
        "rule_resolution": rules["rule_resolution"],
        "stricter_project_rules": rules["stricter_project_rules"],
        "project_only_rules": rules["project_only_rules"],
        "rules": rules,
        "candidate_project": {
            "sync": "strict_drc_severities_and_fab_tier_defaults; original stricter project rules preserved",
            "rule_severity_count": rules["strict_drc"]["count"],
            "strict_drc_rules_promoted_to_error": True,
        },
        "inputs": inputs,
        "output": {
            "path": "/output/design.kicad_pcb",
            "format": "KiCad 9.0.9 .kicad_pcb",
            "regular_file": True,
            "max_bytes": 32 * 1024 * 1024,
        },
        "objectives": {
            "primary": [
                "L1 connectivity complete (zero unconnected items) and integrity preserved",
                "L2 strict KiCad 9.0.9 DRC zero errors and fab-tier capability envelope satisfied",
            ],
            "secondary_non_gating": [
                "total_trace_length_mm",
                "via_count",
                "craft_track_angle_score_100",
            ],
            "method": "unrestricted; no planner or router is prescribed",
        },
        "self_test": {
            "command": "python3 -m openpcb.self_test --task /task/task.json --board /output/design.kicad_pcb",
            "matches_judge": True,
            "judge_function": "openpcb.judge.evaluate_board",
            "task_version": TASK_VERSION,
            "strict_drc": True,
            "schematic_parity": True,
            "fab_tier": fab_tier,
            "expected_manifest_sha256": reference_sha256,
            "reference_pad_count": reference_pad_count,
            "exit_code": "0 only when hard gates pass; non-zero otherwise",
        },
        "instruction": prompt,
        "prompt": prompt,
    }
