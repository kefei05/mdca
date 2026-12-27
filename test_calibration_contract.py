"""校准来源在 JSON、编辑后的 Case 和直接构造入口的契约回归。"""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mdca import audit
from mdca.audit_core import Case
from mdca.cli import load_case, parse_case_doc
from mdca.schema import validate_document


def _document(*, interval=False):
    """构造点值和小区间都在限内的三节点合成热路。"""
    p = {
        name: {"value": value, "unit": unit, "verified": True}
        for name, (value, unit) in dict(
            Pcu=(3, "W"), Pfe=(2, "W"), Peddy=(1, "W"), Ta=(20, "C"), Tref=(20, "C"),
            alpha=(0.004, "1/K"), Rws=(1, "K/W"), Rsa=(2, "K/W"), Rrs=(3, "K/W"),
        ).items()
    }
    if interval:
        p["Rws"]["interval"] = [0.99, 1.01]
    return dict(schema="1.0", case_id="calibration-contract", source_type="human", params=p,
                limits=dict(Tw_max=46, temperature_type="mean"),
                reported={"Tw": 20 + 15 / (1 - 0.004 * 3 * 3)})


def _parsed(raw):
    return parse_case_doc(raw, "synthetic-calibration.json")


def _manual(calibration):
    base = _parsed(_document())
    return Case(case_id=base.case_id, description="", params=base.params, limits=base.limits, domain={},
                calibration=calibration, reported=base.reported)


def _run(case, plugins=("thermal",)):
    return audit(case, plugins=plugins, purpose="thermal")


def _contract(result):
    return next(issue for issue in result["validation"]["issues"] if issue["code"] == "P0_contract")


class CalibrationContractTest(unittest.TestCase):
    def assert_rejected(self, result, path, raw_value):
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_BLOCKED")
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        self.assertFalse(result["calibration"]["present"])
        self.assertIsNone(result["temperature"])
        records = _contract(result)["detail"]["calibration_rejections"]
        record = next(record for record in records if record["path"] == path)
        self.assertEqual(record["record"], raw_value)
        self.assertIs(type(record["record"]), type(raw_value))
        self.assertIn(path, record["reason"])

    def test_original_enum_members_allow_the_same_point_and_box(self):
        for declared in ("external_model_mismatch", "measured", "simulation_hifi"):
            for has_interval, rotor in ((False, True), (True, True), (True, False)):
                with self.subTest(declared=declared, has_interval=has_interval, rotor=rotor):
                    raw = _document(interval=has_interval)
                    if not rotor:
                        raw["params"]["Peddy"]["value"] = 0
                        raw["reported"]["Tw"] = 20 + 13 / (1 - 0.004 * 3 * 3)
                    raw["calibration"] = {"source_type": declared, "delta_cal_K": 0}
                    result = _run(_parsed(raw))
                    self.assertEqual(result["audit"]["overall_status"], "POINT_PASS")
                    engineering = result["engineering_audit"]
                    if has_interval:
                        self.assertEqual(result["verdict_box"]["status"], "BOX_PASS")
                        scope = engineering["thermal_interval_coverage"]
                        axis = scope["axes"]["Rws"]
                        self.assertEqual(axis["covered_temperatures"], ["Tw"])
                        self.assertEqual(axis["uncovered_temperatures"], ["Tr"] if rotor else [])
                        self.assertEqual(scope["rotor"]["status"], "POINT_ONLY" if rotor else "NOT_APPLICABLE")
                    else:
                        self.assertNotIn("verdict_box", result)
                    self.assertEqual(engineering["status"], "INCOMPLETE" if has_interval and rotor else "PASS")
                    self.assertTrue(result["calibration"]["present"])
                    self.assertEqual(result["calibration"]["source_type"], declared)
                    self.assertEqual(engineering["original_input"]["calibration"], raw["calibration"])

    def test_missing_or_null_source_downgrades_and_delta_remains_optional(self):
        raw = _document(interval=True)
        records = (raw, dict(raw, calibration=None), dict(raw, calibration={}),
                   dict(raw, calibration={"source_type": None, "delta_cal_K": 0}))
        for doc in records:
            with self.subTest(doc=doc.get("calibration")):
                result = _run(_parsed(doc))
                self.assertEqual(result["audit"]["overall_status"], "MODEL_REVIEW")
                self.assertIn("calibration_missing", result["audit"]["reasons"])
                self.assertFalse(result["calibration"]["present"])
                self.assertEqual(result["engineering_audit"]["original_input"], doc)
        for cal in ({"source_type": "measured"}, {"source_type": "measured", "delta_cal_K": None}):
            result = _run(_parsed(dict(raw, calibration=cal)))
            self.assertEqual(result["audit"]["overall_status"], "POINT_PASS")
            self.assertEqual(result["verdict_box"]["status"], "BOX_PASS")
            self.assertTrue(result["calibration"]["present"])
            self.assertEqual(result["calibration"]["delta_cal_K"], 0)

    def test_json_bad_enum_or_non_object_preserves_original_and_rejects_both_routes(self):
        sources = ("unknown", " ", "", " measured", True, False, 0, ["measured"], {"name": "measured"})
        records = [({"source_type": source}, "calibration.source_type", source) for source in sources]
        records.extend((bad, "calibration", bad) for bad in (True, False, 0, [], ["measured"], "", "measured"))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "input.json"
            for record, field, value in records:
                with self.subTest(record=record):
                    path.write_text(json.dumps(dict(_document(interval=True), calibration=record)), encoding="utf-8")
                    case = load_case(path)
                    for plugins in ((), ("thermal",)):
                        result = _run(case, plugins)
                        self.assert_rejected(result, field, value)
                        original = result["engineering_audit"]["original_input"]["calibration"]
                        self.assertEqual(original, record)
                        self.assertIs(type(original), type(record))

    def test_existing_calibration_option_types_before_interval_solver(self):
        raw = _document(interval=True)
        valid = dict(source_type="measured", gamma=1, fitted_on_same_points=False,
                     model_similarity_assumed=True, note="")
        result = _run(_parsed(dict(raw, calibration=valid)))
        self.assertTrue(result["calibration"]["present"])
        self.assertEqual(result["verdict_box"]["status"], "BOX_PASS")
        invalid = (
            ("gamma", "bad"), ("gamma", 0.99), ("gamma", True), ("gamma", None),
            ("fitted_on_same_points", "no"), ("fitted_on_same_points", None),
            ("model_similarity_assumed", 1), ("model_similarity_assumed", []),
            ("note", []), ("note", None),
        )
        case = _parsed(dict(raw, calibration=valid))
        for field, value in invalid:
            with self.subTest(field=field, value=value):
                case.calibration = dict(valid, **{field: value})
                result = _run(case)
                self.assert_rejected(result, f"calibration.{field}", value)
                self.assertNotIn("verdict_box", result)
                self.assertEqual(result["engineering_audit"]["original_input"]["calibration"], case.calibration)

    def test_direct_case_validates_nonnegative_numeric_delta_and_allows_repair(self):
        case = _manual({"source_type": "simulation_hifi", "delta_cal_K": 0})
        self.assertEqual(_run(case)["audit"]["overall_status"], "POINT_PASS")
        for invalid in (-1, True, False, "0.25", [], 10**400):
            with self.subTest(delta=invalid):
                case.calibration["delta_cal_K"] = invalid
                self.assert_rejected(_run(case), "calibration.delta_cal_K", invalid)
                case.calibration["delta_cal_K"] = 0
                self.assertEqual(_run(case)["audit"]["overall_status"], "POINT_PASS")
        case.calibration = ["measured"]
        self.assert_rejected(_run(case), "calibration", ["measured"])
        case.calibration = None
        result = _run(case)
        self.assertEqual(result["audit"]["overall_status"], "MODEL_REVIEW")
        self.assertIsNone(result["engineering_audit"]["original_input"]["calibration"])

    def test_edit_refreshes_original_and_never_reuses_previous_calibration(self):
        case = _parsed(dict(_document(), calibration=False))
        self.assert_rejected(_run(case), "calibration", False)
        case.calibration = {}
        result = _run(case)
        self.assertEqual(result["audit"]["overall_status"], "MODEL_REVIEW")
        self.assertEqual(result["engineering_audit"]["original_input"]["calibration"], {})
        case.calibration = {"source_type": "measured", "delta_cal_K": 2}
        result = _run(case)
        self.assertEqual(result["audit"]["overall_status"], "POINT_PASS")
        self.assertEqual(result["calibration"]["delta_cal_K"], 2)
        case.calibration["source_type"] = "unknown"
        self.assert_rejected(_run(case), "calibration.source_type", "unknown")
        del case.calibration["delta_cal_K"]
        case.calibration["source_type"] = "measured"
        current = _run(case)
        self.assertEqual(current["audit"]["overall_status"], "POINT_PASS")
        self.assertEqual(current["calibration"]["delta_cal_K"], 0)
        self.assertEqual(current["engineering_audit"]["original_input"]["calibration"], {"source_type": "measured"})
        case.calibration = None
        current = _run(case)
        self.assertEqual(current["audit"]["overall_status"], "MODEL_REVIEW")
        self.assertIsNone(current["engineering_audit"]["original_input"]["calibration"])
        self.assertIs(case.original_input["calibration"], False)

    def test_edit_keeps_unrelated_contract_errors(self):
        raw = dict(_document(), source_type="unrecognized", calibration={"source_type": "unknown"})
        case = _parsed(raw)
        before = deepcopy(case.contract_errors)
        case.contract_errors.append("调用方保留的校验记录")
        case.calibration = {"source_type": "simulation_hifi"}
        result = _run(case)
        self.assertEqual(result["audit"]["overall_status"], "AUDIT_BLOCKED")
        retained = _contract(result)["detail"]["errors"]
        self.assertIn("调用方保留的校验记录", retained)
        self.assertTrue(any(error.startswith("source_type") for error in retained))
        self.assertFalse(any(error.startswith("calibration") for error in retained))
        self.assertEqual(case.contract_errors[:-1], before)
        self.assertEqual(case.original_input, raw)

    def test_nonfinite_numbers_keep_existing_json_boundary(self):
        bad = {"source_type": "measured", "delta_cal_K": float("nan")}
        doc = dict(_document(), calibration=bad)
        self.assertTrue(any(error.startswith("calibration.delta_cal_K") for error in validate_document(doc)))
        with self.assertRaisesRegex(ValueError, "calibration.delta_cal_K"):
            _parsed(doc)
        case = _parsed(_document())
        case.calibration = bad
        with self.assertRaisesRegex(ValueError, "calibration.delta_cal_K"):
            _run(case)
        with self.assertRaises(OverflowError):
            _run(_manual(bad))
