"""核对归档回放在不可比时保留诊断、暂停异常结案。"""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mdca.replay import AuditConfig, AuditInput, BuildIdentity, archive_run, compare_runs, replay_run
from mdca.replay_compare import compare_entries

from test_cross_formula import motor


_I1 = "I1_thermal_kcl"
_C2A = "C2a_copper_loss_ohm"
_RESOLUTION_CODES = {"anomaly_resolved", "anomaly_resolution_needs_review"}


def _synthetic_run():
    row = {"sequence": 1, "kind": "audit", "archive_status": "archived", "execution_status": "COMPLETED",
           "input_sha256": "1" * 64, "source_sha256": [], "audit_case_id_sha256": "2" * 64,
           "key_sha256": "3" * 64, "audit_code_digest": "a" * 16,
           "configuration": {"report_version": "1.1", "plugins": [], "purpose": "thermal"}}
    manifest = {"run_id": "before", "build": {"code_sha256": "4" * 64, "commit": "a" * 40}, "entries": [row]}
    check = {"status": "EXECUTED", "executed": True, "anomaly": True,
             "evidence": {"residual_K": 0.12345678901234567}}
    view = {"status": "BLOCK", "kind": "audit", "execution_status": "COMPLETED", "precision": "native_report",
            "_declared_input": {"case_id": "synthetic-replay", "params": {}},
            "_input_basis": [{"check": name, "field": field, "source": "explicit"}
                             for name in (_I1, "I2_implied_resistance") for field in ("Peddy", "Tref", "alpha")],
            "checks": {_I1: {**deepcopy(check), "nodes": {"Tw": {"declared": True, **deepcopy(check)},
                                                        "Tr": {"declared": True, **deepcopy(check), "anomaly": False}}},
                       _C2A: deepcopy(check), "C3b_efficiency_closure": deepcopy(check)}}
    return manifest, view


def _compare(before, after, left, right):
    return compare_entries(before, after, {1: (left, None)}, {1: (right, None)})["entries"][0]


class ReplayResolutionTest(unittest.TestCase):
    def test_archived_same_input_different_versions_keeps_evidence_without_repair(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "motor.json"
            doc = motor()
            doc["params"]["Pcu"]["value"] = 3.15
            source.write_text(json.dumps(doc), encoding="utf-8")
            original = archive_run([AuditInput("motor", source, AuditConfig(purpose="thermal"), retain_input=True)],
                                   root / "runs", build=BuildIdentity("a" * 40))
            # 模拟另一个代码版本的判据回执，只在本次测试进程替换阈值。
            with patch("mdca.inverter.C2A_COPPER_LOSS_RELATIVE_THRESHOLD", 0.06):
                replayed = replay_run(original, root / "runs", build=BuildIdentity("b" * 40))
            entry, = compare_runs(original, replayed)["entries"]
            self.assertEqual(entry["comparison"], "version_changed")
            self.assertEqual(entry["engineering_comparability"], "version_changed")
            self.assertEqual(entry["factors"], ["version_changed"])
            self.assertEqual(entry["before"]["input_sha256"], entry["after"]["input_sha256"])
            self.assertEqual(entry["before"]["engineering_status"], "BLOCK")
            self.assertEqual(entry["after"]["engineering_status"], "PASS")
            changes = {item["path"]: (item["before"], item["after"]) for item in entry["changes"]}
            path = f"/checks/{_C2A}"
            self.assertEqual(changes[path + "/anomaly"], (True, False))
            self.assertEqual(changes[path + "/evidence/comparison/threshold"], (0.03, 0.06))
            self.assertFalse(any(item["code"] in _RESOLUTION_CODES for item in entry["coverage_events"]))

    def test_all_incomparability_reasons_gate_check_and_node_resolution(self):
        variants = (
            ("build_commit", {"commit": "b" * 40}, {}, {}, {}, "version_changed"),
            ("build_code", {"code_sha256": "5" * 64}, {}, {}, {}, "version_changed"),
            ("report_version", {}, {}, {"report_version": "2.0"}, {}, "version_changed"),
            ("audit_code", {}, {"audit_code_digest": "b" * 16}, {}, {}, "version_changed"),
            ("identity", {}, {"audit_case_id_sha256": None}, {}, {}, "pairing_not_verified"),
            ("context", {}, {}, {}, {"_declared_input": None}, "context_unavailable"),
        )
        before, left = _synthetic_run()
        for scenario, build, row, config, view, expected in variants:
            with self.subTest(scenario=scenario):
                after, right = deepcopy(before), deepcopy(left)
                after["run_id"] = "after"
                after["build"].update(build)
                after["entries"][0].update(row)
                after["entries"][0]["configuration"].update(config)
                right.update(view)
                right["status"] = "INCOMPLETE"
                right["checks"][_C2A]["anomaly"] = False
                right["checks"][_I1]["anomaly"] = False
                right["checks"][_I1]["nodes"]["Tw"].update(anomaly=False, evidence={"residual_K": 0.1})
                right["checks"][_I1]["nodes"]["Tr"].update(status="SKIPPED", executed=False, evidence=None)
                right["checks"]["C3b_efficiency_closure"].update(status="SKIPPED", executed=False, evidence=None)
                entry = _compare(before, after, left, right)
                self.assertEqual(entry["engineering_comparability"], expected)
                self.assertEqual([(event["code"], event["path"]) for event in entry["coverage_events"]],
                                 [("coverage_lost", "/checks/C3b_efficiency_closure"),
                                  ("coverage_lost", f"/checks/{_I1}/nodes/Tr")])
                delta, = (item for item in entry["changes"]
                          if item["path"] == f"/checks/{_I1}/nodes/Tw/evidence/residual_K")
                self.assertEqual((delta["before"], delta["after"]), (0.12345678901234567, 0.1))

    def test_same_version_comparable_results_still_mark_check_and_node_resolution(self):
        before, left = _synthetic_run()
        after, right = deepcopy(before), deepcopy(left)
        after["run_id"] = "after"
        right["status"] = "PASS"
        right["checks"][_C2A]["anomaly"] = False
        right["checks"][_I1]["anomaly"] = False
        right["checks"][_I1]["nodes"]["Tw"]["anomaly"] = False
        entry = _compare(before, after, left, right)
        self.assertEqual(entry["comparison"], "engineering_changed")
        self.assertEqual(entry["engineering_comparability"], "comparable")
        self.assertCountEqual([(event["code"], event["path"]) for event in entry["coverage_events"]], [
            ("anomaly_resolved", f"/checks/{_C2A}"),
            ("anomaly_resolved", f"/checks/{_I1}"),
            ("anomaly_resolved", f"/checks/{_I1}/nodes/Tw"),
        ])


if __name__ == "__main__":
    unittest.main()
