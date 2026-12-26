"""Regression checks for independent DRC metrics and submission artifact intake."""
import copy
import json
import tempfile
import unittest
from importlib import import_module
from pathlib import Path

from openpcb.judge import drc_continuous_metrics

runner = import_module("scripts.15_run_benchmark")


class StandardizedRunTests(unittest.TestCase):
    def test_error_count_and_fixed_denominator(self):
        drc = {"ok": True, "error_count": 45, "warning_count": 100, "unconnected_count": 6}
        self.assertEqual(drc_continuous_metrics(drc, 30), {
            "error_count": 45, "reference_pad_count": 30, "errors_per_pad": 1.5,
        })
        self.assertIsNone(drc_continuous_metrics(drc, None)["errors_per_pad"])
        self.assertEqual(drc_continuous_metrics({"ok": True, "error_count": 0}, 32)["errors_per_pad"], 0)

    def test_absent_drc_is_not_zero(self):
        for drc in ({}, {"ok": False, "error_count": 0}, {"ok": True, "error_count": False}):
            with self.subTest(drc=drc):
                self.assertIsNone(drc_continuous_metrics(drc, 32)["error_count"])
                self.assertIsNone(drc_continuous_metrics(drc, 32)["errors_per_pad"])

    def test_solver_artifact_intake_disallows_symlinks_and_empty_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            board = root / "board"
            board.write_bytes(b"(kicad_pcb)")
            self.assertEqual(runner.read_board(board), board.read_bytes())
            link = root / "link"
            link.symlink_to(board)
            with self.assertRaises(OSError):
                runner.read_board(link)
            board.write_bytes(b"")
            with self.assertRaises(ValueError):
                runner.read_board(board)

    def test_matrix_unknown_and_zero_remain_distinct(self):
        run = {"run_id": "probe", "solver": {"name": "test"}, "environment": {"kicad_version": "9.0.9"},
               "tasks": [{"task_id": "timeout", "verdict": None},
                         {"task_id": "solved", "verdict": {
                             "continuous_metrics": {"drc": drc_continuous_metrics({"ok": True, "error_count": 0}, 32)},
                             "drc_summary": {"unconnected_count": 2},
                         }}]}
        result = json.loads(json.dumps(runner.matrix(run)))
        self.assertIsNone(result["rows"][0]["error_count"])
        self.assertEqual(result["rows"][1]["error_count"], 0)
        self.assertEqual(result["rows"][1]["unconnected_count"], 2)

    def test_recompute_mismatch_refuses_matrix(self):
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            runner.matrix({"tasks": [{"recompute_match": False}]})

    def test_schema_semantics_check_task_environment_and_drc_ratio(self):
        catalog = {"demo": {"stripped_sha256": "abc", "pads": 32}}
        report = {
            "task_count": 1,
            "environment": {
                "judge_version": runner.JUDGE_V04_VERSION,
                "kicad_version": runner.KICAD_VERSION_PIN,
                "kicad_base_image": runner.KICAD_IMAGE,
                "freerouting_reference_version": runner.FREEROUTING_VERSION,
            },
            "tasks": [{
                "task_id": "demo", "input_sha256": "abc", "judge_status": "COMPLETED",
                "verdict": {
                    "task_id": "demo", "judge_version": runner.JUDGE_V04_VERSION,
                    "kicad_version": runner.KICAD_VERSION_PIN,
                    "integrity": "PASS", "hard_gates_status": "FAIL",
                    "drc_passed": False, "kicad_raw_drc_passed": False,
                    "drc_summary": {"ok": True, "kicad_version": runner.KICAD_VERSION_PIN,
                                    "error_count": 1, "unconnected_count": 0},
                    "continuous_metrics": {"drc": drc_continuous_metrics({"ok": True, "error_count": 1}, 32)},
                },
            }],
        }
        runner.validate_run_evidence(report, catalog)
        for field, invalid in (("task_id", "other"), ("judge_version", "old"), ("kicad_version", "other")):
            broken = copy.deepcopy(report)
            broken["tasks"][0]["verdict"][field] = invalid
            with self.assertRaisesRegex(ValueError, "Judge identity"):
                runner.validate_run_evidence(broken, catalog)
        report["tasks"][0]["verdict"]["continuous_metrics"]["drc"]["errors_per_pad"] = 0.0
        with self.assertRaisesRegex(ValueError, "Inconsistent DRC"):
            runner.validate_run_evidence(report, catalog)


class ProjectFileTests(unittest.TestCase):
    def test_sheet_and_rule_integrity(self):
        from openpcb.task_contract import input_file_entries
        from openpcb.task_files import stage_project
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)
            dest = src / "scored"
            dest.mkdir()
            board = src / "board.kicad_pcb"
            for name in (board.name, "board.kicad_sch", "child.kicad_sch", "board.kicad_dru"):
                (src / name).write_text(name)
            task = dict(board=board.name, inputs=input_file_entries(board))
            stage_project(task, src, dest)
            self.assertEqual((dest / "child.kicad_sch").read_text(), "child.kicad_sch")
            (src / "child.kicad_sch").write_text("changed")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                stage_project(task, src, dest)
            (src / "child.kicad_sch").unlink()
            with self.assertRaisesRegex(ValueError, "missing project input"):
                stage_project(task, src, dest)

    def test_error_does_not_claim_parity(self):
        import contextlib
        import io
        from openpcb import self_test
        with contextlib.redirect_stdout(io.StringIO()) as report:
            self.assertEqual(self_test.main(["--task", "absent/task.json"]), 2)
        self.assertIs(json.loads(report.getvalue())["matches_judge"], False)
