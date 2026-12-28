"""旧 B 路预审对比只采用能够核对的存档异常。"""
from copy import deepcopy
import unittest

from mdca import parse_case_doc
from mdca.grading import load_config
from mdca.review import review_one
from mdca.review_compare import compare_reports, comparison_lines


REVIEW = "C3_efficiency_denom_bug"
BLOCK = "C3_efficiency_mismatch"
C3B = "C3b_efficiency_closure"
I1 = "I1_kcl_violation"
I3 = "I3_multipoint_consistency"
I4 = "I4_topology_reduction"
CLOSED = 30000 / 330


def _check(row, name=C3B):
    return next(c for c in row["engineering_audit"]["checks"] if c["check"] == name)


def _param(value, unit, **palette):
    return {"value": value, "unit": unit, "verified": True, "palette": palette}


def _row(eta=90, *, tw=20, plugins=("thermal",), missing_loss=False, extra_params=None):
    entries = [("Pcu", 3, "W"), ("Pfe", 2, "W"), ("Ta", 7, "C"), ("Tref", 20, "C"), ("alpha", 0.004, "1/K"),
               ("Rws", 1, "K/W"), ("Rsa", 2, "K/W"), ("P_out", 300, "W"), ("eta", eta, "%")]
    if not missing_loss:
        entries.append(("P_loss", 30, "W"))
    raw = {"schema": "1.0", "case_id": "synthetic-history", "source_type": "human",
           "params": {key: {"value": value, "unit": unit, "verified": True} for key, value, unit in entries},
           "limits": {"Tw_max": 100}, "reported": {"Tw": tw},
           "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0}}
    raw["params"].update(extra_params or {})
    case = parse_case_doc(raw, "synthetic-history.json")
    return review_one("synthetic-history.json", case, load_config(), plugins, purpose="thermal")


def _archive(row):
    archived = deepcopy(row)
    archived.update(block_codes=[], review_codes=[], fingerprints=[], finding_fields={})
    return archived


def _packet(row):
    return {"rows": [row], "trace": [row["trace"]], "versions": row["versions"]}


class ReviewProjectionHistoryTest(unittest.TestCase):
    def assert_no_new_finding_changes(self, summary):
        for item in summary["changes"]:
            self.assertEqual(item["findings_added"], [])
            self.assertEqual(item["findings_removed"], [])
            self.assertNotIn("fingerprints", item["fields"])

    def test_same_c3_review_recovers_in_both_directions_without_rewriting(self):
        current = _row()
        old = _archive(current)
        snapshot = deepcopy(old)
        for before, after, side in ((old, current, "before"), (current, old, "after"), (old, old, "before")):
            with self.subTest(side=side):
                result = compare_reports(_packet(before), _packet(after))
                self.assertEqual(result["changes"], [])
                self.assertEqual(result["unchanged_count"], 1)
                note, = result["finding_projection"]
                self.assertEqual(note[f"{side}_recovered"], [f"REVIEW:{REVIEW}"])
                self.assertEqual(note["findings_unknown"], [])
                self.assertEqual(note["fingerprints_unknown"], [REVIEW])
                text = "\\n".join(comparison_lines(result))
                self.assertIn("按原工程记录核对原因", text)
                self.assertIn("部分指纹证据不足，变化未知", text)
                self.assertNotIn("新增原因", text)
                self.assertNotIn("本轮未触发", text)
        self.assertEqual(old, snapshot)

    def test_old_review_to_block_and_block_to_executed_closure_are_real_changes(self):
        for before, after, removed, added in (
                (_archive(_row(90)), _row(80), f"REVIEW:{REVIEW}", [f"BLOCK:{BLOCK}"]),
                (_archive(_row(80)), _row(CLOSED), f"BLOCK:{BLOCK}", []),
                (_row(90), _archive(_row(80)), f"REVIEW:{REVIEW}", [f"BLOCK:{BLOCK}"])):
            result = compare_reports(_packet(before), _packet(after))
            change, = result["changes"]
            self.assertEqual(change["findings_removed"], [removed])
            self.assertEqual(change["findings_added"], added)
            self.assertEqual(change["checks_lost"], [])
            self.assertEqual(result["input_changed"], [before["case_id"]])

    def test_loss_of_required_value_preserves_coverage_change_and_marks_finding_unknown(self):
        historical = _archive(_row())
        missing = _row(missing_loss=True)
        for before, after in ((historical, missing), (missing, historical)):
            result = compare_reports(_packet(before), _packet(after))
            self.assert_no_new_finding_changes(result)
            change, = result["changes"]
            key = "checks_lost" if after is missing else "checks_added"
            self.assertIn(C3B, change[key])
            self.assertEqual(result["finding_projection"][0]["findings_unknown"], [REVIEW])

    def test_missing_and_contradictory_evidence_is_unknown_only_for_its_own_code(self):
        new = _row()
        for problem in ("severity", "anomalies", "comparison", "executed", "owner", "duplicate", "checks-type"):
            with self.subTest(problem=problem):
                old = _archive(new)
                engineering = old["engineering_audit"]
                c3b = _check(old)
                if problem == "severity":
                    engineering["review_migration"] = []
                elif problem == "anomalies":
                    engineering.pop("anomalies")
                elif problem == "comparison":
                    c3b["evidence"] = None
                elif problem == "executed":
                    c3b.update(executed=False, status="SKIPPED")
                elif problem == "owner":
                    c3b["finding_codes"] = []
                    _check(old, I3)["finding_codes"] = [REVIEW]
                    _check(old, I4)["finding_codes"] = [REVIEW]
                elif problem == "duplicate":
                    engineering["checks"].append(deepcopy(c3b))
                else:
                    engineering["checks"] = None
                other = deepcopy(new)
                other["block_codes"] = ["V1_unit"]
                other["fingerprints"].append("V1_unit[known]")
                result = compare_reports(_packet(old), _packet(other))
                if problem in ("executed", "duplicate", "checks-type"):
                    conflict, = result["execution_archive_conflicts"]
                    self.assertTrue(conflict["before"])
                    self.assertEqual(conflict["after"], [])
                    self.assertEqual(result["unchanged_count"], 0)
                change, = result["changes"]
                if problem in ("executed", "duplicate", "checks-type"):
                    state = change["engineering"]
                    self.assertEqual(state["comparison"], "unknown")
                    self.assertEqual(state["before"], {"status": old["engineering_audit"]["status"]})
                    self.assertEqual(state["after"], {"status": other["engineering_audit"]["status"]})
                self.assertEqual(change["findings_removed"], [])
                self.assertEqual(change["findings_added"], ["BLOCK:V1_unit"])
                self.assertEqual(change["fields"]["fingerprints"], [[], ["V1_unit[known]"]])
                note, = result["finding_projection"]
                self.assertEqual(note["before_recovered"], [])
                self.assertEqual(note["findings_unknown"], [REVIEW])
                self.assertEqual(note["fingerprints_unknown"], [REVIEW])

    def test_c3_requires_consistent_decision_evidence_for_both_comparison_sides(self):
        good = _archive(_row())
        closed = _row(CLOSED)
        corrupt, wrong, false_numeric, wrong_fingerprint, absence, false_closure = (
            deepcopy(row) for row in (good, good, good, good, closed, closed))
        _check(corrupt)["evidence"] = {"unrelated": 7}
        _check(wrong)["evidence"] = deepcopy(_check(closed)["evidence"])
        _check(false_numeric)["evidence"]["comparison"]["exceeds_threshold"] = 1
        _check(wrong_fingerprint)["evidence"].pop("fingerprint")
        _check(absence)["evidence"] = {"unrelated": 7}
        _check(false_closure)["evidence"] = deepcopy(_check(good)["evidence"])
        for label, left, right, recover in (
            ("unrelated recovery", corrupt, closed, False), ("closure in recovery", wrong, closed, False),
            ("integer instead of marker", false_numeric, closed, False),
            ("incomplete fingerprint evidence", wrong_fingerprint, closed, False),
            ("unrelated absence", good, absence, True), ("positive evidence in absence", good, false_closure, True),
        ):
            for before, after in ((left, right), (right, left)):
                with self.subTest(label=label, reversed=before is right):
                    result = compare_reports(_packet(before), _packet(after))
                    self.assert_no_new_finding_changes(result)
                    note, = result["finding_projection"]
                    self.assertEqual(note["findings_unknown"], [REVIEW])
                    self.assertEqual(bool(note["before_recovered"] or note["after_recovered"]), recover)

    def test_mutually_exclusive_comparison_codes_must_match_the_whole_stored_check(self):
        def kt(value, basis):
            return _row(CLOSED, extra_params={"p": _param(4, "1"), "lambda_pm": _param(10, "mWb"),
                                               "Kt": _param(value, "mN.m/A", current_basis=basis)})

        groups = (
            (C3B, _row(CLOSED), _row(90), _row(80), f"REVIEW:{REVIEW}", f"BLOCK:{BLOCK}"),
            ("C1b_kt_flux", kt(60, "peak"), kt(60, "rms"), kt(120, "rms"),
             "BLOCK:C1_kt_basis_mismatch", "BLOCK:C1_kt_mismatch"),
        )
        for owner, closed, alternate, mismatch, alternate_code, mismatch_code in groups:
            for historical, sibling, reason, sibling_reason in (
                    (alternate, mismatch, alternate_code, mismatch_code),
                    (mismatch, alternate, mismatch_code, alternate_code)):
                archived = _archive(historical)
                expected = reason.partition(":")[2]
                false_evidence = deepcopy(closed)
                _check(false_evidence, owner)["evidence"] = deepcopy(_check(sibling, owner)["evidence"])
                false_flag = deepcopy(sibling)
                _check(false_flag, owner)["anomaly"] = False
                false_codes = deepcopy(closed)
                mistaken = _check(false_codes, owner)
                mistaken["evidence"] = deepcopy(_check(sibling, owner)["evidence"])
                mistaken["anomaly"] = True
                mistaken["finding_codes"] = [expected]
                false_codes["engineering_audit"]["anomalies"] = [expected]
                false_codes["engineering_audit"]["status"] = "BLOCK"
                false_clean = deepcopy(false_evidence)
                _check(false_clean, owner)["finding_codes"] = list(_check(sibling, owner)["finding_codes"])
                for label, contradictory in (("evidence", false_evidence), ("anomaly", false_flag),
                                              ("finding codes", false_codes),
                                              ("evidence and codes with missing engineering anomaly", false_clean)):
                    for before, after in ((archived, contradictory), (contradictory, archived)):
                        with self.subTest(owner=owner, reason=reason, label=label, reversed=before is contradictory):
                            result = compare_reports(_packet(before), _packet(after))
                            for item in result["changes"]:
                                self.assertNotIn(reason, item["findings_added"] + item["findings_removed"])
                            self.assertIn(expected, result["finding_projection"][0]["findings_unknown"])

                for before, after, removed, added in (
                        (archived, sibling, reason, sibling_reason),
                        (sibling, archived, sibling_reason, reason)):
                    with self.subTest(owner=owner, reason=reason, removed=removed):
                        item, = compare_reports(_packet(before), _packet(after))["changes"]
                        self.assertEqual(item["findings_removed"], [removed])
                        self.assertEqual(item["findings_added"], [added])

    def test_recovered_cooling_review_does_not_require_an_engineering_anomaly(self):
        def cooling(area):
            seed = _row(CLOSED, extra_params={"A_case": _param(area, "m2")})
            raw = deepcopy(seed["engineering_audit"]["original_input"])
            raw["meta"] = {"cooling_type": "natural"}
            case = parse_case_doc(raw, "synthetic-history.json")
            return review_one("synthetic-history.json", case, load_config(), ("thermal",), purpose="thermal")

        code = "I2_cooling_regime_mismatch"
        current = cooling(0.01)
        self.assertFalse(_check(current, "I2_implied_resistance")["anomaly"])
        self.assertIn(code, current["review_codes"])
        self.assertNotIn(code, current["engineering_audit"]["anomalies"])
        archived = _archive(current)
        rows = compare_reports(_packet(archived), _packet(current))
        self.assertEqual(rows["changes"], [])
        self.assertEqual(rows["finding_projection"][0]["before_recovered"], [f"REVIEW:{code}"])

        change, = compare_reports(_packet(archived), _packet(cooling(0.05)))["changes"]
        self.assertEqual(change["findings_removed"], [f"REVIEW:{code}"])
        self.assertEqual(change["cooling_review"], "checked")

    def test_single_comparison_codes_reject_inconsistent_saved_outcomes(self):
        def flux(value):
            return _row(CLOSED, extra_params={"N_series": _param(6, "turns"), "kw": _param(1, "1"),
                                               "Phi_pole": _param(2, "mWb"), "lambda_pm": _param(value, "mWb")})

        def copper(current):
            return _row(CLOSED, extra_params={"I_rms": _param(current, "A", current_basis="rms"),
                                               "R_phase": _param(0.25, "Ohm")})

        cases = (
            ("C1a_flux_linkage", "C1_flux_mismatch", flux(12), flux(16)),
            ("C2a_copper_loss_ohm", "C2_copper_loss_mismatch", copper(2), copper(1)),
            ("I1_thermal_kcl", I1, _row(CLOSED), _row(CLOSED, tw=22)),
        )
        for owner, code, closed, mismatch in cases:
            archived = _archive(mismatch)
            clean, = compare_reports(_packet(archived), _packet(closed))["changes"]
            self.assertEqual(clean["findings_removed"], [f"BLOCK:{code}"])

            false_evidence = deepcopy(closed)
            _check(false_evidence, owner)["evidence"] = deepcopy(_check(mismatch, owner)["evidence"])
            false_codes = deepcopy(closed)
            _check(false_codes, owner)["finding_codes"] = [code]
            false_flag = deepcopy(archived)
            _check(false_flag, owner)["anomaly"] = False
            for old, current, label in ((archived, false_evidence, "evidence"), (archived, false_codes, "finding codes"),
                                        (false_flag, closed, "anomaly flag")):
                for left, right in ((old, current), (current, old)):
                    with self.subTest(owner=owner, label=label, reversed=left is current):
                        result = compare_reports(_packet(left), _packet(right))
                        self.assert_no_new_finding_changes(result)
                        self.assertIn(code, result["finding_projection"][0]["findings_unknown"])

    def test_archive_identity_binds_both_recovery_and_absence(self):
        good = _archive(_row())
        closed = _row(CLOSED)
        new = _row()
        recovery_swap = _archive(closed)
        recovery_swap["engineering_audit"] = deepcopy(good["engineering_audit"])
        recovery_case_id = deepcopy(good)
        recovery_case_id["engineering_audit"]["original_input"]["case_id"] = "another-case"
        absence_swap = deepcopy(closed)
        absence_swap["engineering_audit"]["case_hash"] = good["engineering_audit"]["case_hash"]
        absence_case_id = deepcopy(closed)
        absence_case_id["engineering_audit"]["original_input"]["case_id"] = "another-case"
        self.assertNotEqual(recovery_swap["trace"]["case_hash"], recovery_swap["engineering_audit"]["case_hash"])
        for label, left, right, recover in (
            ("trace recovery", recovery_swap, new, False), ("case recovery", recovery_case_id, new, False),
            ("trace absence", good, absence_swap, True), ("case absence", good, absence_case_id, True),
        ):
            for before, after in ((left, right), (right, left)):
                with self.subTest(label=label, reversed=before is right):
                    snapshot = deepcopy((before, after))
                    result = compare_reports(_packet(before), _packet(after))
                    self.assert_no_new_finding_changes(result)
                    note, = result["finding_projection"]
                    self.assertEqual(note["findings_unknown"], [REVIEW])
                    self.assertEqual(bool(note["before_recovered"] or note["after_recovered"]), recover)
                    self.assertEqual((before, after), snapshot)

    def test_i1_anomaly_cannot_be_restored_using_a_non_exceeding_residual(self):
        old = _archive(_row(CLOSED, tw=22))
        closed = _row(CLOSED)
        owner = "I1_thermal_kcl"
        _check(old, owner)["evidence"] = deepcopy(_check(closed, owner)["evidence"])
        for left, right in ((old, closed), (closed, old)):
            result = compare_reports(_packet(left), _packet(right))
            self.assert_no_new_finding_changes(result)
            note, = result["finding_projection"]
            self.assertEqual(note["findings_unknown"], [I1])
            self.assertEqual(note["before_recovered"], [])
            self.assertEqual(note["after_recovered"], [])

    def test_wrong_flat_severity_does_not_become_a_change(self):
        old = _archive(_row())
        old["block_codes"] = [REVIEW]
        result = compare_reports(_packet(old), _packet(_row()))
        self.assert_no_new_finding_changes(result)
        self.assertEqual(result["finding_projection"][0]["findings_unknown"], [REVIEW])

    def test_recovery_uses_physical_owner_and_ignores_info_and_plugin_status(self):
        new = _row(CLOSED, tw=22)
        old = _archive(new)
        old["engineering_audit"]["anomalies"].append("MODEL_FAIL")
        i2 = _check(old, "I2_implied_resistance")
        i2["finding_codes"].append("I2_boglietti_cooling_ref")
        result = compare_reports(_packet(old), _packet(new))
        self.assert_no_new_finding_changes(result)
        note, = result["finding_projection"]
        self.assertEqual(note["before_recovered"], [f"BLOCK:{I1}"])
        self.assertEqual(note["findings_unknown"], [])
        self.assertNotIn("MODEL_FAIL", str(note))
        self.assertNotIn("I2_boglietti_cooling_ref", str(note))

    def test_current_a_road_and_archives_without_engineering_keep_existing_view(self):
        current = _row(plugins=())
        unchanged = compare_reports(_packet(current), _packet(deepcopy(current)))
        self.assertEqual(unchanged["changes"], [])
        self.assertNotIn("finding_projection", unchanged)
        legacy = _archive(current)
        del legacy["engineering_audit"]
        result = compare_reports(_packet(legacy), _packet(current))
        self.assertEqual(result["changes"][0]["findings_added"], [f"REVIEW:{REVIEW}"])
        self.assertNotIn("finding_projection", result)
        modern = _row()
        unchanged = compare_reports(_packet(modern), _packet(deepcopy(modern)))
        self.assertEqual(unchanged["changes"], [])
        self.assertNotIn("finding_projection", unchanged)


if __name__ == "__main__":
    unittest.main()
