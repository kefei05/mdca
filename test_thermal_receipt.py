"""归档复算凭据必须完整且与热模型、判定及展示证据相符。"""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from mdca.audit_core import audit, parse_case_doc
from mdca.grading import grade, thermal_receipt_conflict
from test_thermal_box_domain import _document, _scaling


_INVALID = "invalid_thermal_equilibrium"


def _param(value, unit):
    return {"value": value, "unit": unit, "verified": True}


def _audit(document, plugins=("thermal",)):
    report = audit(parse_case_doc(document, "synthetic"), plugins, purpose="thermal")
    return json.loads(json.dumps(report, allow_nan=False))


def _box_document():
    doc = _document()
    doc["params"]["Ta"]["interval"] = [20, 22]
    return doc


def _rotor_document(*, limit=65, rrs=3):
    doc = _document()
    doc["params"].update(Peddy=_param(3, "W"), Rrs=_param(rrs, "K/W"))
    doc["reported"].update(Tw=45, Tr=35 + 3 * rrs)
    doc["limits"]["Tr_max"] = limit
    return doc


class ThermalReceiptTests(unittest.TestCase):
    def assert_unusable(self, report):
        before = deepcopy(report)
        graded = grade(report)
        self.assertEqual(graded["features"]["margin_source"], _INVALID)
        self.assertIsNone(graded["features"]["margin_K"])
        self.assertIsNone(graded["features"]["margin_unrounded_K"])
        self.assertIsNone(graded["features"]["distance_to_limit_K"])
        self.assertNotEqual(graded["tier"], "external")
        self.assertEqual(thermal_receipt_conflict(report), _INVALID)
        self.assertEqual(report, before)
        return graded

    def test_box_receipt_must_match_iteration_and_effective_model(self):
        original = _audit(_box_document())
        self.assertEqual(grade(original)["features"]["margin_unrounded_K"], 56)
        for name, damage in {
            "missing": lambda r: r["box_coupling"].pop("equilibrium_check"),
            "null": lambda r: r["box_coupling"].update(equilibrium_check=None),
            "version": lambda r: r["box_coupling"]["equilibrium_check"].update(version=False),
            "iteration": lambda r: r["box_coupling"]["equilibrium_check"].update(iteration={}),
            "model": lambda r: r["box_coupling"]["equilibrium_check"]["inputs"][1].update(ta="23"),
            "raw": lambda r: r["box_coupling"]["equilibrium_check"]["iteration"].update(Tw_hi_raw=43.0),
            "damaged_display": lambda r: r["temperature"].update(winding_corrected_interval_C=[44, 42]),
            "scope_display": lambda r: r["engineering_audit"]["thermal_interval_coverage"]["winding"].update(
                compared_interval_C=[42.0, 75.0]),
        }.items():
            with self.subTest(name=name):
                report = deepcopy(original)
                damage(report)
                self.assert_unusable(report)

    def test_rotor_limit_source_and_exact_comparison_must_agree(self):
        original = _audit(_rotor_document())
        self.assertEqual(grade(original)["features"]["margin_unrounded_K"], 55)
        self.assertIsNone(thermal_receipt_conflict(original))
        for name, damage in {
            "missing_record": lambda r: r["verdict_point"].pop("rotor_equilibrium"),
            "bad_version": lambda r: r["verdict_point"]["rotor_equilibrium"].update(version=True),
            "exact_rotor": lambda r: r["verdict_point"]["rotor_equilibrium"].update(uncorrected_exact_C="66"),
            "limit": lambda r: r["verdict_point"]["rotor_equilibrium"].update(limit_exact_C="43"),
            "margin": lambda r: r["verdict_point"]["rotor_equilibrium"].update(margin_exact_K="20"),
            "model_limit": lambda r: r["model"].update(Tr_max_C=43),
            "source": lambda r: r["model"].update(Tr_max_source="params.Tr_max"),
            "source_null": lambda r: r["model"].update(Tr_max_source=None),
            "display": lambda r: r["temperature"].update(rotor_point_C=66),
            "verdict_display": lambda r: r["verdict_point"].update(Tr=66),
            "verdict_status": lambda r: r["verdict_point"].update(status="MODEL_FAIL"),
            "verdict_reason": lambda r: r["verdict_point"].update(reasons=["rotor_over_magnet_limit"]),
        }.items():
            with self.subTest(name=name):
                report = deepcopy(original)
                damage(report)
                self.assert_unusable(report)

    def test_parameter_and_default_source_and_pre_source_archive(self):
        for source in ("default", "params.Tr_max", "limits.Tr_max"):
            with self.subTest(source=source):
                doc = _rotor_document()
                if source != "limits.Tr_max":
                    doc["limits"]["Tr_max"] = None
                if source == "params.Tr_max":
                    doc["params"]["Tr_max"] = _param(65, "C")
                fresh = _audit(doc)
                self.assertEqual(fresh["model"]["Tr_max_source"], source)
                self.assertIsNone(thermal_receipt_conflict(fresh))
                old = deepcopy(fresh)
                old["model"].pop("Tr_max_source")
                self.assertEqual(grade(old), grade(fresh))
                self.assertIsNone(thermal_receipt_conflict(old))
                if source == "params.Tr_max":
                    fresh["params"]["Tr_max"]["value"] = 43
                    self.assert_unusable(fresh)

    def test_rotor_uses_exact_threshold_and_keeps_existing_block(self):
        crossing = _audit(_rotor_document(limit=44.00055, rrs=3.00018))
        self.assertEqual(crossing["verdict_point"]["status"], "POINT_PASS")
        self.assertGreater(crossing["temperature"]["rotor_point_C"], crossing["model"]["Tr_max_C"])
        self.assertIsNone(thermal_receipt_conflict(crossing))
        failed = _audit(_rotor_document(limit=44.00002, rrs=3.00001))
        self.assertEqual(failed["verdict_point"]["status"], "MODEL_FAIL")
        self.assertLess(failed["temperature"]["rotor_point_C"], failed["model"]["Tr_max_C"])
        self.assertEqual(grade(failed)["tier"], "eliminate")
        self.assertIsNone(thermal_receipt_conflict(failed))
        for target in ("verdict_point", "audit"):
            with self.subTest(target=target):
                saved = deepcopy(failed)
                saved[target]["reasons"].remove("rotor_over_magnet_limit")
                self.assertEqual(self.assert_unusable(saved)["tier"], "eliminate")
                self.assertEqual(saved["engineering_audit"]["status"], "BLOCK")
        saved = deepcopy(failed)
        saved["audit"]["overall_status"] = "POINT_PASS"
        self.assert_unusable(saved)

    def test_linear_out_of_validity_does_not_invent_rotor_judgment(self):
        doc = _rotor_document(limit=40)
        doc["params"]["Rws"]["value"] = 10
        doc["reported"]["Tw"] = 135
        doc["limits"]["Tw_max"] = 80
        report = _audit(doc)
        self.assertIn("linear_model_out_of_validity", report["verdict_point"]["reasons"])
        self.assertNotIn("rotor_equilibrium", report["verdict_point"])
        self.assertIsNone(thermal_receipt_conflict(report))
        self.assertEqual(grade(report)["tier"], "eliminate")

    def test_scaling_and_point_controls_do_not_repeat_audit_or_solving(self):
        doc = _box_document()
        doc["scaling"] = _scaling(0.05)
        scaled = _audit(doc, ("thermal", "scaling"))
        single = _audit(_document())
        with patch("mdca.audit_core.audit", side_effect=AssertionError("不得重新审计")), \
                patch("mdca.thermal.solve_box", side_effect=AssertionError("不得重新求解")), \
                patch("mdca.thermal.solve_point", side_effect=AssertionError("不得重新求解")):
            self.assertEqual(grade(single)["features"]["margin_source"], "point_equilibrium")
            self.assertEqual(grade(scaled)["features"]["margin_source"], "box_equilibrium")
            self.assertIsNone(thermal_receipt_conflict(scaled))
        scaled["box_coupling"]["equilibrium_check"]["inputs"][0]["rws"] = "1"
        self.assert_unusable(scaled)

    def test_old_point_and_limit_are_read_with_consistent_validation(self):
        original = {"audit": {"overall_status": "POINT_PASS"}, "limits": {"Tw_max": 100},
                    "calibration": {"present": True}, "temperature": {"winding_corrected_C": 42}}
        for point, limit, margin in ((42, 100, 58), (0, 100, 100), ("35.56", "1e2", 64.44), ("0", 100, 100)):
            with self.subTest(point=point, limit=limit):
                report = deepcopy(original)
                report["temperature"]["winding_corrected_C"] = point
                report["limits"]["Tw_max"] = limit
                self.assertAlmostEqual(grade(report)["features"]["margin_K"], margin)
                self.assertIsNone(thermal_receipt_conflict(report))
        for value in (True, False, "junk", "Infinity", [], {}):
            report = deepcopy(original)
            report["temperature"]["winding_corrected_C"] = value
            with self.subTest(point=value):
                self.assert_unusable(report)
        for value in (True, False, 0, -1, "junk", None, [], {}):
            report = deepcopy(original)
            report["limits"]["Tw_max"] = value
            with self.subTest(limit=value):
                self.assert_unusable(report)
        for temp in ([], {"winding_corrected_C": 42, "winding_precision": {"point": []}}):
            with self.subTest(temp=temp):
                self.assert_unusable({**original, "temperature": temp})
        self.assert_unusable({**original, "limits": True})
        self.assert_unusable({**original, "limits": {"Tw_max": 1e308},
                              "temperature": {"winding_corrected_C": -1e308}})
        no_temperature = {key: value for key, value in original.items() if key != "temperature"}
        self.assertIsNone(thermal_receipt_conflict(no_temperature))
        self.assertEqual(grade(no_temperature)["features"]["margin_source"], "not_recorded")
        self.assertIsNone(grade(no_temperature)["features"]["margin_K"])

    def test_legacy_interval_validity_checks_do_not_fall_back_to_a_point(self):
        old = {
            "audit": {"overall_status": "BOX_PASS", "reasons": []},
            "validation": {"blocked": False, "issues": []}, "limits": {"Tw_max": 100},
            "calibration": {"present": True},
            "temperature": {"winding_corrected_C": 42, "winding_corrected_interval_C": [42, 44]},
        }
        self.assertEqual(grade(old)["features"]["margin_K"], 56)
        self.assertEqual(grade(old)["features"]["margin_source"], "legacy_rounded_interval")
        self.assertIsNone(thermal_receipt_conflict(old))
        bad_nominal = deepcopy(old)
        bad_nominal["temperature"]["winding_corrected_C"] = True
        self.assert_unusable(bad_nominal)
        with_precision = deepcopy(old)
        legacy_precision = {"source": "box_corner_solvers", "corrected_C": [42.0, 44.0]}
        with_precision["temperature"]["winding_precision"] = {"interval": legacy_precision}
        self.assertEqual(grade(with_precision)["features"]["margin_source"], "box_corner_solvers")
        self.assertEqual(grade(with_precision)["features"]["margin_unrounded_K"], 56)
        legacy_precision["corrected_C"] = [44, 42]
        self.assert_unusable(with_precision)
        for malformed in ([96, 44], [44], [False, True], [], {"lo": 42, "hi": 44}, ["42", "44"]):
            with self.subTest(interval=malformed):
                report = deepcopy(old)
                report["temperature"]["winding_corrected_interval_C"] = malformed
                self.assert_unusable(report)
        for bound in (float("inf"), float("nan")):
            report = deepcopy(old)
            report["temperature"]["winding_corrected_interval_C"] = [42, bound]
            self.assertEqual(grade(report)["features"]["margin_source"], _INVALID)


    def test_exact_winding_verdict_must_match_raw_display_status_and_reasons(self):
        for doc, branch, expected in (
            (_document(), "point", 58), (_box_document(), "box", 56), (_rotor_document(), "point", 55),
        ):
            original = _audit(doc)
            verdict = "verdict_" + branch
            self.assertEqual(grade(original)["features"]["margin_K"], expected)
            display = [97, 120] if branch == "box" else 120
            for changed in (
                {"status": "MODEL_FAIL"}, {"status": True}, {"Tw_corrected": display},
                {"Tw_corrected": [False, False] if branch == "box" else True},
                {"reasons": ["temperature_exceeds_limit"]}, {"reasons": "none"},
            ):
                with self.subTest(branch=branch, changed=changed, margin=expected):
                    report = deepcopy(original)
                    report[verdict].update(changed)
                    self.assert_unusable(report)

    def test_exact_thermal_review_and_failure_cannot_become_legacy_passes(self):
        for make, cap, branch, expected in (
            (_document, 40, "point", "MODEL_FAIL"), (_box_document, 41, "box", "MODEL_FAIL"),
            (_document, 25, "point", "MODEL_REVIEW"), (_box_document, 25, "box", "MODEL_REVIEW"),
            (_box_document, 43, "box", "MODEL_REVIEW"),
        ):
            doc = make()
            doc["limits"]["Tw_max"] = cap
            original = _audit(doc)
            verdict = "verdict_" + branch
            self.assertEqual(original[verdict]["status"], expected)
            self.assertIsNone(thermal_receipt_conflict(original))
            with self.subTest(cap=cap, branch=branch):
                bad = deepcopy(original)
                bad[verdict].update(status="BOX_PASS" if branch == "box" else "POINT_PASS", reasons=[])
                self.assert_unusable(bad)
                bad = deepcopy(original)
                bad["audit"].update(overall_status="POINT_PASS", reasons=[])
                self.assert_unusable(bad)
                bad = deepcopy(original)
                bad["audit"]["reasons"] = True
                self.assert_unusable(bad)

    def test_real_pressure_override_and_nonconverged_box_are_preserved(self):
        from test_box_failure_priority import _document as pressure_document

        for limit, status in ((95, "MODEL_REVIEW"), (130, "COUPLING_FAILED")):
            report = _audit(pressure_document(limit))
            self.assertEqual(report["audit"]["overall_status"], status)
            self.assertIsNone(thermal_receipt_conflict(report))
            report["audit"].update(overall_status="POINT_PASS", reasons=[])
            self.assert_unusable(report)

    def test_pre_equilibrium_precision_must_agree_with_legacy_display_and_verdict(self):
        for branch, raw, shown, field, status, margin in (
            ("point", 42.0004, 42, "winding_corrected_C", "POINT_PASS", 57.9996),
            ("interval", [42.0004, 44.0004], [42, 44], "winding_corrected_interval_C", "BOX_PASS", 55.9996),
        ):
            verdict = "verdict_point" if branch == "point" else "verdict_box"
            source = "point_solver" if branch == "point" else "box_corner_solvers"
            precision = {"source": source, "corrected_C": raw}
            original = {"audit": {"overall_status": status}, "limits": {"Tw_max": 100},
                        "calibration": {"present": True},
                        "temperature": {field: shown, "winding_precision": {branch: precision}},
                        verdict: {"status": status, "Tw_corrected": shown, "winding_precision": precision}}
            self.assertIsNone(thermal_receipt_conflict(original))
            self.assertAlmostEqual(grade(original)["features"]["margin_unrounded_K"], margin)
            bad_value = 120 if branch == "point" else [42, 110]
            for target, key, value in (
                ("temperature", field, bad_value), (verdict, "Tw_corrected", bad_value),
                (verdict, "status", "MODEL_FAIL"), (verdict, "reasons", ["temperature_exceeds_limit"]),
            ):
                with self.subTest(branch=branch, target=target, key=key):
                    bad = deepcopy(original)
                    bad[target][key] = value
                    self.assert_unusable(bad)

            only_verdict = deepcopy(original)
            only_verdict["temperature"].pop("winding_precision")
            self.assertIsNone(thermal_receipt_conflict(only_verdict))
            only_verdict[verdict]["winding_precision"]["corrected_C"] = bad_value
            self.assert_unusable(only_verdict)

    def test_original_thermal_numbers_cannot_be_replaced_with_booleans(self):
        rotor = _rotor_document(rrs=1)
        parameter_limit = deepcopy(rotor)
        parameter_limit["params"]["Ta"]["value"] = -30
        parameter_limit["reported"].update(Tw=-5, Tr=-12)
        parameter_limit["limits"]["Tr_max"] = None
        parameter_limit["params"]["Tr_max"] = _param(1, "C")
        for doc, param, key, value in (
            (rotor, "Rrs", "value", True),
            (parameter_limit, "Tr_max", "value", True),
            (_document(), "alpha", "value", False),
            (_document(), "Rws", "value", "1"),
            (_box_document(), "Rws", "interval", [True, 1]),
        ):
            if key == "interval":
                doc["params"][param][key] = [1, 1]
            original = _audit(doc)
            self.assertIsNone(thermal_receipt_conflict(original))
            with self.subTest(param=param, key=key, value=value):
                edited = original["engineering_audit"]["original_input"]["params"][param]
                edited[key] = value
                self.assert_unusable(original)


    def test_exact_winding_comparison_may_differ_from_three_decimal_display(self):
        for ambient, limit, expected in ((20.00054, 42.00055, "POINT_PASS"), (20.00003, 42.00002, "MODEL_FAIL")):
            with self.subTest(ambient=ambient, limit=limit):
                doc = _document()
                doc["params"]["Ta"]["value"] = ambient
                doc["limits"]["Tw_max"] = limit
                report = _audit(doc)
                verdict = report["verdict_point"]
                self.assertEqual(verdict["status"], expected)
                self.assertEqual(verdict["Tw_corrected"] <= limit, expected == "MODEL_FAIL")
                self.assertIsNone(thermal_receipt_conflict(report))

    def test_exact_box_accepts_compatible_legacy_nominal_with_no_exact_eligibility(self):
        for doc, expected in (
            (_box_document(), "POINT_PASS"), (_rotor_document(), "POINT_PASS"),
            (_rotor_document(limit=43), "MODEL_FAIL"),
        ):
            doc["params"]["alpha"].update(value=-0.002, interval=[0, 0.004])
            original = _audit(doc)
            self.assertEqual(original["engineering_audit"]["thermal_equilibrium"]["branches"], ["interval"])
            self.assertEqual(original["audit"]["overall_status"], expected)
            self.assertEqual(grade(original)["features"]["margin_source"], "box_equilibrium")
            self.assertIsNone(thermal_receipt_conflict(original))
            with self.subTest(expected=expected, model=original["model"]["nodes"]):
                for changed in ({"Tw_corrected": 120}, {"status": "MODEL_FAIL" if expected == "POINT_PASS" else "POINT_PASS"}):
                    report = deepcopy(original)
                    report["verdict_point"].update(changed)
                    self.assert_unusable(report)


if __name__ == "__main__":
    unittest.main()
