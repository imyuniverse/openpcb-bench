"""Task contract surface: per-task task.json, candidate .kicad_pro sync, and judge-identical self-test."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from openpcb import self_test, task_contract, task_eval
from openpcb.kicad_runner import _STRICT_KICAD_DRC_ERROR_RULES


PICO_RGB_RULES = {
    "min_clearance": 0.1524,
    "min_connection": 0.0,
    "min_copper_edge_clearance": 0.381,
    "min_hole_clearance": 0.127,
    "min_hole_to_hole": 0.127,
    "min_microvia_diameter": 0.508,
    "min_microvia_drill": 0.254,
    "min_resolved_spokes": 2,
    "min_silk_clearance": 0.0,
    "min_text_height": 0.8,
    "min_text_thickness": 0.08,
    "min_through_hole_diameter": 0.254,
    "min_track_width": 0.1524,
    "min_via_annular_width": 0.127,
    "min_via_diameter": 0.508,
    "solder_mask_clearance": 0.0,
    "solder_mask_min_width": 0.0,
    "solder_mask_to_copper_clearance": 0.0,
}
PRESSURE_CONTROL_RULES = {
    "min_clearance": 0.2,
    "min_connection": 0.0,
    "min_copper_edge_clearance": 0.5,
    "min_groove_width": 0.0,
    "min_hole_clearance": 0.25,
    "min_hole_to_hole": 0.25,
    "min_microvia_diameter": 1.4,
    "min_microvia_drill": 0.6,
    "min_resolved_spokes": 2,
    "min_silk_clearance": 0.0,
    "min_text_height": 0.8,
    "min_text_thickness": 0.08,
    "min_through_hole_diameter": 0.5,
    "min_track_width": 0.4,
    "min_via_annular_width": 0.1,
    "min_via_diameter": 1.4,
    "solder_mask_to_copper_clearance": 0.005,
}


def _row(rules: dict, name: str) -> dict:
    return next(r for r in rules["rule_resolution"] if r["rule"] == name)


def _pro(rules: dict) -> dict:
    return {
        "board": {
            "design_settings": {
                "rules": dict(rules),
                "rule_severities": {"clearance": "warning", "drill_out_of_range": "ignore"},
            }
        }
    }


class TaskContractTests(unittest.TestCase):
    def test_strict_drc_rules_count_and_limits(self) -> None:
        self.assertEqual(len(_STRICT_KICAD_DRC_ERROR_RULES), 43)
        rules = task_contract.resolve_rules(PICO_RGB_RULES, "economy")
        self.assertEqual(rules["strict_drc"]["count"], 43)
        self.assertEqual(rules["strict_drc"]["rules"], list(_STRICT_KICAD_DRC_ERROR_RULES))
        self.assertTrue(all(v == "error" for v in rules["strict_drc"]["severities"].values()))
        self.assertEqual(
            rules["fab_tier"]["limits"],
            {
                "min_track_mm": 0.127,
                "min_drill_mm": 0.3,
                "min_annular_ring_mm": 0.125,
                "min_drill_to_copper_mm": 0.2,
                "min_mask_sliver_mm": 0.075,
            },
        )
        fine = task_contract.resolve_rules({}, "fine")
        self.assertEqual(fine["fab_tier"]["limits"]["min_drill_mm"], 0.25)
        self.assertEqual(fine["fab_tier"]["limits"]["min_annular_ring_mm"], 0.1)

    def test_pico_rgb_stricter_rule_governing_side(self) -> None:
        rules = task_contract.resolve_rules(PICO_RGB_RULES, "economy")
        drill = _row(rules, "min_drill_mm")
        self.assertEqual((drill["project_value"], drill["fab_tier_minimum"]), (0.254, 0.3))
        self.assertEqual((drill["effective_minimum"], drill["governing"]), (0.3, "fab_tier"))
        self.assertIn("fab_tier (economy)", drill["stricter_by"])
        track = _row(rules, "min_track_mm")
        self.assertEqual((track["effective_minimum"], track["governing"]), (0.1524, "project"))
        self.assertEqual(track["stricter_by"], "project (.kicad_pro)")
        self.assertEqual(rules["combined_through_via_min_mm"], 0.554)
        # Derived via diameter: max(project 0.508, drill 0.3 + 2 * annular 0.125 = 0.55) -> fab tier.
        via = _row(rules, "min_via_diameter_mm")
        self.assertEqual((via["effective_minimum"], via["governing"]), (0.55, "fab_tier"))
        stricter = {r["rule"]: r for r in rules["stricter_project_rules"]}
        self.assertEqual(stricter["min_track_mm"]["stricter_by"], "project (.kicad_pro)")
        self.assertEqual(stricter["min_annular_ring_mm"]["effective_minimum"], 0.127)
        self.assertEqual(stricter["min_clearance"]["effective_minimum"], 0.1524)
        self.assertNotIn("min_drill_mm", stricter)  # fab tier is stricter at 0.30 mm
        self.assertEqual(len(stricter), len(rules["stricter_project_rules"]), "no duplicate stricter rules")

    def test_pressure_control_project_rules_win(self) -> None:
        rules = task_contract.resolve_rules(PRESSURE_CONTROL_RULES, "economy")
        drill = _row(rules, "min_drill_mm")
        self.assertEqual((drill["effective_minimum"], drill["governing"]), (0.5, "project"))
        self.assertEqual(drill["stricter_by"], "project (.kicad_pro)")
        track = _row(rules, "min_track_mm")
        self.assertEqual((track["effective_minimum"], track["governing"]), (0.4, "project"))
        clearance = _row(rules, "min_drill_to_copper_mm")
        self.assertEqual((clearance["effective_minimum"], clearance["governing"]), (0.25, "project"))
        via = _row(rules, "min_via_diameter_mm")
        self.assertEqual((via["effective_minimum"], via["governing"]), (1.4, "project"))
        annular = _row(rules, "min_annular_ring_mm")
        self.assertEqual((annular["project_value"], annular["effective_minimum"], annular["governing"]), (0.1, 0.125, "fab_tier"))
        stricter = {r["rule"]: r for r in rules["stricter_project_rules"]}
        self.assertEqual(stricter["min_drill_mm"]["stricter_by"], "project (.kicad_pro)")
        self.assertEqual(stricter["min_microvia_drill"]["effective_minimum"], 0.6)
        self.assertEqual(len(stricter), len(rules["stricter_project_rules"]), "no duplicate stricter rules")

    def test_candidate_kicad_pro_sync_promotes_strict_without_relaxing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pro = Path(tmp) / "board.kicad_pro"
            pro.write_text(json.dumps(_pro(PICO_RGB_RULES)), encoding="utf-8")
            before = task_contract.read_project_rules(pro)
            task_contract.sync_candidate_kicad_pro(pro, "economy")
            synced = json.loads(pro.read_text(encoding="utf-8"))
            sev = synced["board"]["design_settings"]["rule_severities"]
            self.assertTrue(all(sev.get(r) == "error" for r in _STRICT_KICAD_DRC_ERROR_RULES))
            after = synced["board"]["design_settings"]["rules"]
            for key, value in before.items():
                self.assertEqual(after[key], value, f"explicit project rule {key} must be preserved")
            # Fine tier adds absent defaults, never relaxes explicit stricter values.
            pro2 = Path(tmp) / "fine.kicad_pro"
            pro2.write_text(json.dumps(_pro({"min_through_hole_diameter": 0.4, "min_track_width": 0.35})), encoding="utf-8")
            task_contract.sync_candidate_kicad_pro(pro2, "fine")
            fine_rules = json.loads(pro2.read_text(encoding="utf-8"))["board"]["design_settings"]["rules"]
            self.assertEqual(fine_rules["min_through_hole_diameter"], 0.4)
            self.assertEqual(fine_rules["min_track_width"], 0.35)
            self.assertEqual(fine_rules["min_via_annular_width"], 0.1)
            self.assertEqual(fine_rules["min_via_diameter"], 0.45)  # fine drill 0.25 + 2 * annular 0.1
            self.assertEqual(fine_rules["min_hole_clearance"], 0.175)

    def test_build_contract_prompt_and_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            board = base / "sample.kicad_pcb"
            board.write_text("(kicad_pcb (version 20240108))\n", encoding="utf-8")
            pro = board.with_suffix(".kicad_pro")
            pro.write_text(json.dumps(_pro(PRESSURE_CONTROL_RULES)), encoding="utf-8")
            root_sch = board.with_suffix(".kicad_sch")
            root_sch.write_text("(kicad_sch)\n", encoding="utf-8")
            sub_sch = base / "Sub Sheet.kicad_sch"
            sub_sch.write_text("(kicad_sch)\n", encoding="utf-8")
            dru = board.with_suffix(".kicad_dru")
            dru.write_text("(version 1)\n", encoding="utf-8")
            original = task_contract.read_project_rules(pro)
            task_contract.sync_candidate_kicad_pro(pro, "economy")
            task = task_contract.build_task_contract(
                task_id="pressure-control", board_path=board, fab_tier="economy",
                reference_pad_count=123, reference_sha256="a" * 64,
                input_sha256="b" * 64, project_rules=original,
            )
            self.assertEqual(task["schema"], "nutpcb.routing-task/1")
            self.assertEqual(task["strict_drc_rule_count"], 43)
            self.assertEqual(len(task["strict_drc_rules"]), 43)
            self.assertEqual(task["fab_tier_limits"]["min_drill_mm"], 0.3)
            self.assertEqual(task["strict_drc_rules"], list(_STRICT_KICAD_DRC_ERROR_RULES))
            self.assertEqual(task["project_rules"]["min_through_hole_diameter"], 0.5)
            stricter = {r["rule"]: r for r in task["stricter_project_rules"]}
            self.assertEqual(stricter["min_drill_mm"]["stricter_by"], "project (.kicad_pro)")
            paths = [i["path"] for i in task["inputs"]]
            self.assertEqual(paths, ["sample.kicad_pcb", "sample.kicad_pro", "Sub Sheet.kicad_sch", "sample.kicad_sch", "sample.kicad_dru"])
            self.assertTrue(next(i for i in task["inputs"] if i["path"] == "sample.kicad_dru")["required"] is True)
            self.assertEqual(task["output"]["path"], "/output/design.kicad_pcb")
            prompt = task["instruction"]
            self.assertEqual(prompt, task["prompt"])
            for needle in (
                "43 strict KiCad DRC rules", "min_track_mm` = 0.127 mm", "min_drill_mm` = 0.3 mm",
                "min_annular_ring_mm` = 0.125 mm", "min_drill_to_copper_mm` = 0.2 mm",
                "min_mask_sliver_mm` = 0.075 mm", "min_through_hole_diameter", "0.5 mm",
                "stricter side: project (.kicad_pro)", "/output/design.kicad_pcb",
                "python3 -m openpcb.self_test --task /task/task.json --board /output/design.kicad_pcb",
                "schematic_parity", "trace length", "via count", "Craft score",
                "Any routing method or planner is allowed", "Sub Sheet.kicad_sch",
            ):
                self.assertIn(needle, prompt, f"prompt missing {needle!r}")
            self.assertEqual(task["self_test"]["command"],
                             "python3 -m openpcb.self_test --task /task/task.json --board /output/design.kicad_pcb")
            self.assertTrue(task["self_test"]["matches_judge"])
            self.assertEqual(task["self_test"]["task_version"], "routing-v1")

    def test_task_eval_forwards_exact_judge_arguments(self) -> None:
        task = {"id": "pico-rgb", "fab_tier": "economy", "reference_sha256": "c" * 64, "reference_pad_count": 42}
        manifest = {"schema": "reference-manifest/4"}
        with mock.patch.object(task_eval, "evaluate_board", return_value={"hard_gates_status": "PASS"}) as ev:
            out = task_eval.evaluate_task_board(Path("/tmp/design.kicad_pcb"), task, manifest, in_sandbox=True)
        self.assertEqual(out, {"hard_gates_status": "PASS"})
        args, kwargs = ev.call_args
        self.assertEqual(args[0], Path("/tmp/design.kicad_pcb"))
        self.assertEqual(kwargs, {
            "task_id": "pico-rgb", "task_version": "routing-v1", "reference_manifest": manifest,
            "expected_manifest_sha256": "c" * 64, "fab_tier": "economy",
            "schematic_parity": True, "in_sandbox": True, "reference_pad_count": 42,
        })

    def test_self_test_detects_drill_failure_early(self) -> None:
        verdict = {
            "hard_gates_status": "FAIL", "integrity": "PASS", "kicad_raw_drc_passed": True,
            "drc_passed": False, "drc_summary": {"error_count": 0, "unconnected_count": 0},
            "findings": [
                {"layer": "L2_FAB", "status": "FAIL", "rule_id": "L2_FAB_MIN_DRILL",
                 "measured": 0.254, "limit": 0.3, "unit": "mm", "message": "drill below fab minimum"},
                {"layer": "L2_RAW_DRC", "status": "FAIL", "rule_id": "L2_DRC_DRILL_OUT_OF_RANGE",
                 "measured": "drill_out_of_range", "limit": 0, "unit": "errors", "message": "Hole size out of range"},
            ],
        }
        summary = self_test._summary(verdict, {"id": "pico-rgb"})
        self.assertFalse(summary["passed"])
        self.assertEqual(summary["failing_rules"], ["L2_DRC_DRILL_OUT_OF_RANGE", "L2_FAB_MIN_DRILL"])
        self.assertEqual([d["rule_id"] for d in summary["drill_failures"]],
                         ["L2_FAB_MIN_DRILL", "L2_DRC_DRILL_OUT_OF_RANGE"])
        self.assertEqual(summary["drill_failures"][0]["measured"], 0.254)
        self.assertEqual(summary["drill_failures"][0]["limit"], 0.3)

    def test_self_test_uses_same_judge_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            task_dir = base / "task"
            task_dir.mkdir()
            board = task_dir / "sample.kicad_pcb"
            board.write_text("unrouted\n", encoding="utf-8")
            for suffix in (".kicad_pro", ".kicad_sch", ".kicad_dru"):
                board.with_suffix(suffix).write_text("x\n", encoding="utf-8")
            candidate = base / "design.kicad_pcb"
            candidate.write_text("routed\n", encoding="utf-8")
            task = {
                "schema": "nutpcb.routing-task/1", "id": "pico-rgb", "board": board.name,
                "fab_tier": "economy", "reference_pad_count": 1,
                "reference_sha256": "d" * 64, "input_sha256": self_test._sha256(board),
                "strict_drc_rules": list(_STRICT_KICAD_DRC_ERROR_RULES),
                "project_rules": PICO_RGB_RULES,
                "inputs": task_contract.input_file_entries(board),
            }
            (task_dir / "task.json").write_text(json.dumps(task), encoding="utf-8")
            verdict = {"hard_gates_status": "PASS", "integrity": "PASS", "drc_summary": {"error_count": 0}, "findings": []}
            manifest = {"schema": "reference-manifest/4", "footprint_geometry": {"U1": {"pads": [{}]}}}
            staged_bytes: list[bytes] = []
            def fake_eval(staged, passed_task, passed_manifest, *, in_sandbox):
                staged_bytes.append(Path(staged).read_bytes())
                self.assertFalse(in_sandbox)
                return verdict
            with mock.patch.object(self_test, "extract_reference_manifest_v04", return_value=manifest), \
                 mock.patch.object(self_test, "manifest_canonical_sha256", return_value="d" * 64), \
                 mock.patch.object(self_test, "evaluate_task_board", side_effect=fake_eval) as ev:
                summary = self_test.run_self_test(task_dir / "task.json", candidate, in_sandbox=False)
            self.assertTrue(summary["passed"])
            self.assertEqual(summary["schema"], "nutpcb.self-test/1")
            call = ev.call_args
            self.assertEqual(staged_bytes, [b"routed\n"])
            _, passed_task, passed_manifest = call.args
            self.assertEqual(passed_task["id"], "pico-rgb")
            self.assertEqual(passed_manifest, manifest)
            # Input hash tampering fails closed.
            bad = dict(task, input_sha256="0" * 64)
            (task_dir / "task.json").write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                self_test.run_self_test(task_dir / "task.json", candidate, in_sandbox=False)
            # Unsupported schema fails closed.
            (task_dir / "task.json").write_text(json.dumps(dict(task, schema="other/1")), encoding="utf-8")
            with self.assertRaises(ValueError):
                self_test.run_self_test(task_dir / "task.json", candidate, in_sandbox=False)


if __name__ == "__main__":
    unittest.main()
