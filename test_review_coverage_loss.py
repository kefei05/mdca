"""预审比较只按两轮实际覆盖判定已记录原因的变化。"""
from copy import deepcopy
import unittest

from mdca.audit_core import parse_case_doc
from mdca.grading import load_config
from mdca.review import review_one
from mdca.review_compare import compare_reports, comparison_lines


_C3B = "C3b_efficiency_closure"
_C3_DENOM = "C3_efficiency_denom_bug"
_C3_MISMATCH = "C3_efficiency_mismatch"
_I1 = "I1_thermal_kcl"
_I1_RESIDUAL = "I1_kcl_violation"
_I2 = "I2_implied_resistance"
_I2_COOLING = "I2_cooling_regime_mismatch"
_I3 = "I3_multipoint_consistency"
_I3_RESIDUAL = "I3_systematic_underestimation"
_I4 = "I4_topology_reduction"
_I4_RSA = "I4_topology_reduction_mismatch"
_V1 = "BLOCK:V1_unit"


def _param(value, unit):
    return {"value": value, "unit": unit, "verified": True}


def _case():
    params = {name: _param(value, unit) for name, value, unit in (
        ("Pcu", 3, "W"), ("Pfe", 2, "W"), ("Ta", 7, "C"), ("Rws", 1, "K/W"),
        ("Rsa", 2, "K/W"), ("Tref", 20, "C"), ("alpha", 0, "1/K"),
    )}
    return {"schema": "1.0", "case_id": "SYN-COVERAGE", "params": params,
            "reported": {"Tw": 20}, "limits": {"Tw_max": 100, "temperature_type": "mean"}}


def _row(doc):
    return review_one("synthetic.json", parse_case_doc(doc, "synthetic.json"), load_config(), (), purpose="thermal")


def _check(row, name):
    return next(item for item in row["engineering_audit"]["checks"] if item["check"] == name)


def _packet(row):
    return {"rows": [row], "versions": row["versions"], "trace": [row["trace"]]}


def _compare(before, after):
    return compare_reports(_packet(before), _packet(after))


def _efficiency(eta=90, unit="W"):
    doc = _case()
    doc["params"].update(P_out=_param(300, "W"), eta=_param(eta, "%"))
    if unit is not None:
        doc["params"]["P_loss"] = _param(30, unit)
    return _row(doc)


class ReviewCoverageLossTests(unittest.TestCase):
    def assert_unknown_in_both_directions(self, hit, unchecked, code, *, known_gain=()):
        snapshots = deepcopy([hit, unchecked])
        for before, after, reverse in ((hit, unchecked, False), (unchecked, hit, True)):
            with self.subTest(code=code, reverse=reverse):
                comparison = _compare(before, after)
                change, = comparison["changes"]
                note, = comparison["finding_projection"]
                self.assertIn(code, note["findings_unknown"])
                self.assertEqual(change["findings_added"], [] if reverse else list(known_gain))
                self.assertEqual(change["findings_removed"], list(known_gain) if reverse else [])
                self.assertNotIn("fingerprints", change["fields"])
                text = "\n".join(comparison_lines(comparison))
                self.assertIn("部分原因证据不足，变化未知", text)
                self.assertNotIn(f"本轮未触发 · REVIEW:{code}", text)
                self.assertNotIn(f"新增原因 · REVIEW:{code}", text)
        self.assertEqual([hit, unchecked], snapshots)

    def test_c3b_missing_or_rejected_loss_keeps_coverage_and_independent_v1(self):
        for eta, code in ((90, _C3_DENOM), (80, _C3_MISMATCH)):
            hit = _efficiency(eta)
            self.assertEqual(_check(hit, _C3B)["status"], "EXECUTED")
            for unit in (None, "kW"):
                with self.subTest(eta=eta, unit=unit):
                    stopped = _efficiency(eta, unit)
                    self.assertEqual(_check(stopped, _C3B)["status"], "SKIPPED")
                    self.assert_unknown_in_both_directions(hit, stopped, code,
                                                           known_gain=(_V1,) if unit else ())
                    forward, = _compare(hit, stopped)["changes"]
                    reverse, = _compare(stopped, hit)["changes"]
                    self.assertEqual(forward["checks_lost"], [_C3B])
                    self.assertEqual(reverse["checks_added"], [_C3B])
                    if eta == 90:
                        self.assertIn(_C3_DENOM, _compare(hit, stopped)["finding_projection"][0]["fingerprints_unknown"])

    def test_c3b_closure_and_known_replacement_are_changes_and_legacy_stays_compatible(self):
        hit = _efficiency()
        closed = _efficiency(1000 / 11)
        mismatch = _efficiency(80)
        for row in (closed, mismatch):
            self.assertEqual(_check(row, _C3B)["status"], "EXECUTED")
        for row, added in ((closed, []), (mismatch, ["BLOCK:" + _C3_MISMATCH])):
            change, = _compare(hit, row)["changes"]
            self.assertEqual(change["findings_removed"], ["REVIEW:" + _C3_DENOM])
            self.assertEqual(change["findings_added"], added)
        legacy = _efficiency(unit=None)
        legacy.pop("engineering_audit")
        summary = _compare(hit, legacy)
        self.assertEqual(summary["changes"][0]["findings_removed"], ["REVIEW:" + _C3_DENOM])
        self.assertEqual(summary["engineering_unknown"], [hit["case_id"]])
        both = deepcopy(hit)
        next(check for check in both["engineering_audit"]["checks"] if check["check"] == _C3B).update(
            status="SKIPPED", executed=False)
        both["checks_run"].remove(_C3B)
        summary = _compare(hit, both)
        warning, = summary["execution_archive_conflicts"]
        self.assertIn({"code": "execution_receipt_conflict",
                       "path": "/engineering_audit/coverage/executed", "check": _C3B}, warning["after"])
        self.assertEqual(summary["changes"], [])

        coverage = both["engineering_audit"]["coverage"]
        coverage["executed"].remove(_C3B)
        coverage["unreviewed"].append(_C3B)
        summary = _compare(hit, both)
        self.assertNotIn("execution_archive_conflicts", summary)
        self.assertFalse(summary.get("finding_projection"))
        self.assertEqual(summary["changes"][0]["findings_removed"], [])

        unowned = deepcopy(hit)
        future = "C3_future_coverage_finding"
        unowned["block_codes"].append(future)
        change, = _compare(unowned, _efficiency(unit=None))["changes"]
        self.assertEqual(change["findings_removed"], ["BLOCK:" + future])

    def test_i3_not_applicable_or_residual_branch_lost_in_partial_record(self):
        doc = _case()
        doc["operating_points"] = [
            {"Tw": 40, "Ts": 30, "Ta": 20, "Pcu": 10, "Tw_calc": 40, "Tw_exp": 45},
            {"Tw": 60, "Ts": 40, "Ta": 20, "Pcu": 20, "Tw_calc": 48, "Tw_exp": 50},
        ]
        hit = _row(doc)
        absent = _row(_case())
        self.assertEqual(_check(absent, _I3)["status"], "NOT_APPLICABLE")
        self.assert_unknown_in_both_directions(hit, absent, _I3_RESIDUAL)
        gated = deepcopy(doc)
        del gated["operating_points"][0]["Tw_exp"]
        partial = _row(gated)
        self.assertEqual(_check(partial, _I3)["status"], "PARTIAL")
        self.assertIn("nodes", _check(partial, _I3)["evidence"]["checks_run"])
        self.assert_unknown_in_both_directions(hit, partial, _I3_RESIDUAL)

        withdrawn = deepcopy(doc)
        for point in withdrawn["operating_points"]:
            del point["Tw_exp"], point["Tw_calc"]
        nodes_only = _row(withdrawn)
        self.assertEqual(_check(nodes_only, _I3)["status"], "EXECUTED")
        self.assertEqual(_check(nodes_only, _I3)["evidence"]["checks_run"], ["nodes"])
        self.assert_unknown_in_both_directions(hit, nodes_only, _I3_RESIDUAL)

        repaired = deepcopy(doc)
        repaired["operating_points"][0]["Tw_exp"] = 40
        repaired["operating_points"][1]["Tw_exp"] = 48
        repaired["operating_points"][0]["Pfe"] = _param(2, "kW")
        other_partial = _row(repaired)
        self.assertEqual(_check(other_partial, _I3)["status"], "PARTIAL")
        self.assertEqual(_check(other_partial, _I3)["evidence"]["checks_run"], ["residuals"])
        change, = _compare(hit, other_partial)["changes"]
        self.assertEqual(change["findings_removed"], ["REVIEW:" + _I3_RESIDUAL])
        self.assertEqual(change["findings_added"], [_V1])
        conflicting = deepcopy(other_partial)
        _check(conflicting, _I3)["skipped_branches"]["residuals"] = {"reason": "missing_fields"}
        self.assert_unknown_in_both_directions(hit, conflicting, _I3_RESIDUAL, known_gain=(_V1,))

    def test_i1_partial_only_certifies_nodes_that_were_compared(self):
        doc = _case()
        doc["params"].update(Peddy=_param(2, "W"), Rrs=_param(2, "K/W"))
        doc["reported"] = {"Tw": 24, "Tr": 28}
        hit = _row(doc)
        gated = deepcopy(doc)
        gated["reported"]["Tr"] = _param(25, "K")
        partial = _row(gated)
        self.assertEqual(_check(partial, _I1)["status"], "PARTIAL")
        self.assertEqual(_check(partial, _I1)["nodes"]["Tw"]["status"], "EXECUTED")
        self.assertEqual(_check(partial, _I1)["nodes"]["Tr"]["status"], "SKIPPED")
        self.assert_unknown_in_both_directions(hit, partial, _I1_RESIDUAL, known_gain=(_V1,))
        withdrawn = deepcopy(doc)
        del withdrawn["reported"]["Tr"]
        winding_still_runs = _row(withdrawn)
        self.assertEqual(_check(winding_still_runs, _I1)["status"], "EXECUTED")
        self.assertEqual(_check(winding_still_runs, _I1)["nodes"]["Tr"]["status"], "NOT_APPLICABLE")
        self.assert_unknown_in_both_directions(hit, winding_still_runs, _I1_RESIDUAL)

        winding_only = deepcopy(doc)
        winding_only["reported"] = {"Tw": 28}
        winding_hit = _row(winding_only)
        change, = _compare(winding_hit, partial)["changes"]
        self.assertEqual(change["findings_removed"], ["BLOCK:" + _I1_RESIDUAL])
        self.assertEqual(change["findings_added"], [_V1])

    def test_i4_partial_keeps_a_valid_independent_parallel_comparison(self):
        doc = _case()
        doc["topology_spec"] = {"Req_w": .5, "Req_sr": 2, "Rfc": 2, "claimed_Rsa": .5}
        hit = _row(doc)
        gated = deepcopy(doc)
        gated["topology_spec"]["claimed_Rsa"] = _param(1, "W")
        partial = _row(gated)
        self.assertEqual(_check(partial, _I4)["status"], "PARTIAL")
        self.assert_unknown_in_both_directions(hit, partial, _I4_RSA, known_gain=(_V1,))

        withdrawn = deepcopy(doc)
        del withdrawn["topology_spec"]["claimed_Rsa"]
        parallel_only = _row(withdrawn)
        check = _check(parallel_only, _I4)
        self.assertEqual(check["status"], "EXECUTED")
        self.assertIn("Rsa_parallel_KpW", check["evidence"]["comparison"])
        self.assertNotIn("Rsa_KpW", check["evidence"]["comparison"])
        self.assert_unknown_in_both_directions(hit, parallel_only, _I4_RSA)

        repaired = deepcopy(doc)
        repaired["topology_spec"].update(claimed_Rsa=1, Rew_a=-1)
        other_partial = _row(repaired)
        self.assertEqual(_check(other_partial, _I4)["status"], "PARTIAL")
        change, = _compare(hit, other_partial)["changes"]
        self.assertEqual(change["findings_removed"], ["BLOCK:" + _I4_RSA])
        self.assertEqual(change["findings_added"], ["BLOCK:V6_positive"])

    def test_i2_cooling_keeps_its_special_not_executed_note(self):
        doc = _case()
        doc["meta"] = {"A_case": .01, "cooling_type": "natural"}
        hit = _row(doc)
        doc["reported"].pop("Tw")
        stopped = _row(doc)
        comparison = _compare(hit, stopped)
        change, = comparison["changes"]
        self.assertIn(_I2, change["checks_lost"])
        self.assertEqual(change["cooling_review"], "not_executed")
        self.assertEqual(change["findings_removed"], [])
        self.assertEqual(comparison["finding_projection"][0]["findings_unknown"], [_I2_COOLING])
        self.assertIn("I2 本轮未执行", "\n".join(comparison_lines(comparison)))

    def test_i2_cooling_type_withdrawn_while_implied_resistance_still_runs(self):
        doc = _case()
        doc["meta"] = {"A_case": .01, "cooling_type": "natural"}
        hit = _row(doc)
        del doc["meta"]["cooling_type"]
        unchecked = _row(doc)
        self.assertEqual(_check(unchecked, _I2)["status"], "EXECUTED")
        self.assertEqual(_compare(hit, unchecked)["changes"][0]["cooling_review"], "cooling_type_missing")
        self.assert_unknown_in_both_directions(hit, unchecked, _I2_COOLING)

    def test_i3_temperature_limit_withdrawn_while_residuals_still_run(self):
        doc = _case()
        doc["operating_points"] = [
            {"Tw": 40, "Ts": 30, "Ta": 20, "Pcu": 10, "Tw_calc": 99, "Tw_exp": 101},
            {"Tw": 60, "Ts": 40, "Ta": 20, "Pcu": 20, "Tw_calc": 48, "Tw_exp": 48},
        ]
        code = "I3_missed_violation_detected"
        hit = _row(doc)
        del doc["limits"]["Tw_max"]
        for status in ("EXECUTED", "PARTIAL"):
            unchecked = _row(doc)
            check = _check(unchecked, _I3)
            self.assertEqual(check["status"], status)
            self.assertIn("residuals", check["evidence"]["checks_run"])
            self.assertIsNone(check["evidence"]["model_vs_reference"]["tw_limit_C"])
            independent = ("BLOCK:P0_contract",) if status == "EXECUTED" else ("BLOCK:P0_contract", _V1)
            self.assert_unknown_in_both_directions(hit, unchecked, code, known_gain=independent)
            doc["operating_points"][0]["Pfe"] = _param(2, "kW")

    def test_i4_alpha_claim_withdrawn_while_endwinding_still_runs(self):
        doc = _case()
        doc["topology_spec"] = {"Req_w": .5, "Req_sr": 2, "Rfc": 2, "claimed_Rsa": 1,
                                "Rew_a": 1, "Ks": .4, "Np": 2, "alpha_ew": .02}
        hit = _row(doc)
        del doc["topology_spec"]["alpha_ew"]
        unchecked = _row(doc)
        check = _check(unchecked, _I4)
        self.assertEqual(check["status"], "EXECUTED")
        self.assertNotIn("alpha_ew", check["evidence"]["comparison"])
        self.assert_unknown_in_both_directions(hit, unchecked, "I4_endwinding_alpha_mismatch")
