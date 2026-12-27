"""仅对实际参与热计算的申报字段应用依赖门控。"""
from copy import deepcopy
import json
import unittest

from mdca import audit, parse_case_doc
from mdca.inverter import audit_multipoint_consistency, audit_thermal_kcl_and_inversion
from mdca.query_bundle import build_query_bundle


I1 = "I1_thermal_kcl"
I3 = "I3_multipoint_consistency"
POINTS = (
    {"Ta": 20, "Ts": 32, "Tw": 42, "Pcu": 10, "Ptot": 12, "Tw_calc": 42, "Tw_exp": 42},
    {"Ta": 26, "Ts": 38, "Tw": 42, "Pcu": 4, "Ptot": None, "Pfe": 8, "Tw_calc": 42, "Tw_exp": 42},
)


def _param(value, unit):
    return {"value": value, "unit": unit, "verified": True}


def _case():
    values = {"Pcu": (10, "W"), "Pfe": (2, "W"), "Ta": (20, "C"), "alpha": (0, "1/K"),
              "Rws": (1, "K/W"), "Rsa": (1, "K/W")}
    return {
        "schema": "1.0", "case_id": "SYN-THERMAL-DEPENDENCIES", "source_type": "human",
        "params": {key: _param(*pair) for key, pair in values.items()},
        "reported": {"Tw": 42}, "limits": {"Tw_max": 100},
        "calibration": {"source_type": "simulation_hifi", "delta_cal_K": 0},
    }


def _archive(raw, plugins):
    report = audit(parse_case_doc(raw, "synthetic-dependencies"), plugins=plugins, purpose="thermal")
    entry, = build_query_bundle(json.loads(json.dumps(report, allow_nan=False)))["cases"]
    return entry


def _rejected(field, index, reason="invalid_unit"):
    return {"path": f"operating_points[{index}].{field}", "index": index, "field": field,
            "value": {"value": 2, "unit": "K/W"}, "code": "V1_unit", "reason": reason}


class ThermalDependencySelectionTests(unittest.TestCase):
    def test_rejected_rotor_resistance_does_not_hide_zero_eddy_residual_in_a_or_b(self):
        for plugins in ((), ("thermal",)):
            for resistance, code in ((_param(3, "W"), "V1_unit"),
                                     (_param(-3, "K/W"), "V6_positive"),
                                     (_param("不可用", "K/W"), "P0_contract")):
                with self.subTest(plugins=plugins, code=code):
                    raw = _case()
                    raw["params"].update(Peddy=_param(0, "W"), Rrs=resistance)
                    raw["reported"]["Tr"] = 33
                    entry = _archive(raw, plugins)
                    locate = entry["locate"]
                    self.assertEqual(locate["status"], "BLOCK")
                    self.assertIn(code, locate["status_reasons"])
                    self.assertEqual(locate["inputs"]["params"]["Rrs"], resistance)
                    findings = {item["code"]: item for item in locate["findings"]}
                    self.assertEqual(findings[code]["severity"], "BLOCK")
                    self.assertIn("I1_kcl_violation", findings)
                    finding = findings["I1_kcl_violation"]
                    self.assertIn("Tr", finding["params"])
                    self.assertIn("Peddy", finding["params"])
                    self.assertNotIn("Rrs", finding["params"])
                    tr = entry["explain"][I1]["check"]["nodes"]["Tr"]
                    self.assertEqual(tr["status"], "EXECUTED")
                    self.assertEqual(tr["source_paths"], ["reported.Tr"])
                    self.assertEqual(tr["rejected_fields"], {})
                    self.assertEqual(tr["evidence"]["Tr_model_C"], 32)
                    self.assertEqual(tr["evidence"]["Tr_residual_K"], 1)
                    self.assertTrue(tr["evidence"]["Tr_exceeded"])
                    check = entry["explain"][I1]["check"]
                    self.assertNotIn("Rrs", check["depends_on"])
                    self.assertNotIn("Rrs", check["rejected_fields"])
                    self.assertEqual(locate["coverage"]["required_nodes_unreviewed"], [])

    def test_i1_requires_valid_explicit_zero_before_dropping_resistance_dependency(self):
        for eddy in (None, _param(0, "kW"), _param(1, "W")):
            with self.subTest(eddy=eddy):
                raw = _case()
                if eddy is not None:
                    raw["params"]["Peddy"] = eddy
                raw["params"]["Rrs"] = _param(3, "W")
                raw["reported"].update(Tw=43 if eddy == _param(1, "W") else 42, Tr=33)
                entry = _archive(raw, ())
                tr = entry["explain"][I1]["check"]["nodes"]["Tr"]
                self.assertEqual(tr["status"], "SKIPPED")
                self.assertEqual(tr["reason"], "dependency_rejected")
                self.assertIn("Rrs", tr["rejected_fields"])
                self.assertEqual(entry["locate"]["status"], "BLOCK")

    def test_direct_i1_never_converts_a_rejected_resistance(self):
        params = {"Pcu": 10, "Pfe": 2, "Ta": 20, "Rws": 1, "Rsa": 1, "alpha": 0,
                  "Rrs": {"value": "不可转换", "unit": "W"}}
        for peddy, tw, rejected_eddy in ((0, 42, False), (1, 43, False), (None, 42, False),
                                        (_param(False, "W"), 42, False), (0, 42, True)):
            with self.subTest(peddy=peddy, rejected_eddy=rejected_eddy):
                rejected = {"Rrs": {"invalid_unit"}}
                if rejected_eddy:
                    rejected["Peddy"] = {"invalid_unit"}
                result, findings = audit_thermal_kcl_and_inversion(
                    dict(params, Peddy=peddy), reported={"Tw": tw, "Tr": 33}, rejected=rejected,
                )
                comparison = result["I1_kcl"]["comparison"]
                if peddy == 0 and not rejected_eddy:
                    self.assertEqual(comparison["Tr_residual_K"], 1)
                    finding, = findings
                    self.assertEqual(finding.code, "I1_kcl_violation")
                    self.assertNotIn("Rrs", finding.params)
                else:
                    self.assertNotIn("Tr_residual_K", comparison)
                    self.assertEqual(findings, [])

    def test_i3_keeps_mixed_point_inversion_and_original_errors_in_a_or_b(self):
        for plugins in ((), ("thermal",)):
            for field, raw_value, code in (
                    ("Pfe", _param(2, "K/W"), "V1_unit"),
                    ("Peddy", _param(-1, "W"), "V6_positive"),
                    ("Peddy", _param("不可用", "W"), "P0_contract")):
                with self.subTest(plugins=plugins, field=field, code=code):
                    raw = _case()
                    points = deepcopy(POINTS)
                    points[0][field] = raw_value
                    raw["operating_points"] = list(points)
                    entry = _archive(raw, plugins)
                    locate = entry["locate"]
                    self.assertEqual(locate["status"], "BLOCK")
                    issue, = (item for item in locate["findings"] if item["detail"].get("path")
                              == f"operating_points[0].{field}")
                    self.assertEqual((issue["code"], issue["severity"], issue["detail"]["record"]),
                                     (code, "BLOCK", raw_value))
                    i3 = entry["explain"][I3]["check"]
                    self.assertEqual(i3["status"], "EXECUTED")
                    self.assertEqual(i3["evidence"]["checks_run"], ["nodes", "residuals"])
                    self.assertNotIn("nodes", i3.get("skipped_branches", {}))
                    first, second = i3["evidence"]["points"]
                    self.assertEqual((first["index"], second["index"]), (0, 1))
                    self.assertEqual(first["loss_basis"]["Rsa"], {
                        "source": "Ptot", "denominator_exact_W": "12",
                        "inputs": [{"path": "operating_points[0].Ptot", "value_W": 12, "source": "declared"}],
                    })
                    self.assertEqual(second["loss_basis"]["Rsa"]["source"], "components")
                    self.assertEqual(second["loss_basis"]["Rsa"]["denominator_exact_W"], "12")
                    self.assertEqual(second["loss_basis"]["Rsa"]["inputs"][1]["path"], "operating_points[1].Pfe")
                    self.assertEqual(entry["explain"][I3]["inputs"]["operating_points"][0][field], raw_value)

    def test_i3_does_not_ignore_part_loss_rejected_at_a_fallback_or_bad_total_point(self):
        for total in ("missing", None, 0, _param(12, "K/W")):
            with self.subTest(total=total):
                raw = _case()
                first, second = deepcopy(POINTS)
                first["Pfe"] = _param(2, "K/W")
                second["Pfe"] = _param(8, "K/W")
                if total == "missing":
                    del second["Ptot"]
                else:
                    second["Ptot"] = total
                raw["operating_points"] = [first, second]
                entry = _archive(raw, ())
                self.assertEqual(entry["locate"]["status"], "BLOCK")
                check = entry["explain"][I3]["check"]
                self.assertEqual(check["status"], "PARTIAL")
                self.assertEqual(check["evidence"]["checks_run"], ["residuals"])
                rejected = check["skipped_branches"]["nodes"]["inputs"]
                self.assertIn("operating_points[1].Pfe", [record["path"] for record in rejected])
                self.assertNotIn("points", check["evidence"])

    def test_direct_i3_can_ignore_local_unused_loss_but_preserves_unlocated_rejection(self):
        first, second = deepcopy(POINTS)
        first["Peddy"] = -1
        out, issues = audit_multipoint_consistency([first, second])
        self.assertEqual(out["checks_run"], ["nodes", "residuals"])
        issue, = issues
        self.assertEqual((issue.code, issue.detail["path"], issue.detail["value"]),
                         ("V6_positive", "operating_points[0].Peddy", -1))
        self.assertEqual(out["points"][0]["loss_basis"]["Rsa"]["denominator_exact_W"], "12")

        record = _rejected("Pfe", 0)
        out, _ = audit_multipoint_consistency(POINTS, rejected={"Pfe": {"invalid_unit"}}, rejected_inputs=[record])
        self.assertEqual(out["checks_run"], ["nodes", "residuals"])
        for kwargs in ({"rejected": {"Pfe"}}, {"rejected": {"Pfe"}, "rejected_inputs": [record]},
                       {"rejected": {"Pfe": {"invalid_unit", "invalid_value"}}, "rejected_inputs": [record]},
                       {"rejected_inputs": [{**record, "index": 9}]},
                       {"rejected_inputs": [{**record, "path": "operating_points[1].Pfe"}]},
                       {"rejected_inputs": [{**record, "index": None}]}):
            with self.subTest(kwargs=kwargs):
                out, _ = audit_multipoint_consistency(POINTS, **kwargs)
                self.assertEqual(out["checks_run"], ["residuals"])
                self.assertNotIn("points", out)

    def test_rejected_total_at_another_point_does_not_add_the_unused_loss_as_a_stop(self):
        for plugins in ((), ("thermal",)):
            for total, code in ((-1, "V6_positive"), (_param(12, "K/W"), "V1_unit")):
                with self.subTest(plugins=plugins, total=total):
                    raw = _case()
                    first, second = deepcopy(POINTS)
                    first["Pfe"] = -1
                    second["Ptot"] = total
                    raw["operating_points"] = [first, second]
                    entry = _archive(raw, plugins)
                    self.assertEqual(entry["locate"]["status"], "BLOCK")
                    issues = [item for item in entry["locate"]["findings"]
                              if item["detail"].get("path", "").startswith("operating_points[")]
                    self.assertCountEqual([(issue["code"], issue["detail"]["path"], issue["detail"]["record"])
                                           for issue in issues],
                                          [("V6_positive", "operating_points[0].Pfe", -1),
                                           (code, "operating_points[1].Ptot", total)])
                    check = entry["explain"][I3]["check"]
                    self.assertEqual(check["evidence"]["checks_run"], ["residuals"])
                    stop = check["skipped_branches"]["nodes"]
                    self.assertEqual(stop["point_indices"], [1])
                    self.assertEqual([(row["index"], row["path"], row["value"]) for row in stop["inputs"]],
                                     [(1, "operating_points[1].Ptot", total)])

        # 旧调用缺少 Ptot 的工况位置时，保守保留全部分项拒收。
        first, second = deepcopy(POINTS)
        first["Pfe"] = -1
        result, issues = audit_multipoint_consistency([first, second], rejected={"Ptot"})
        self.assertEqual(result["checks_run"], ["residuals"])
        self.assertEqual([item.code for item in issues], ["V6_positive"])
        self.assertIn("operating_points[0].Pfe",
                      [item["path"] for item in result["skipped_branches"]["nodes"]["inputs"]])

    def test_bad_point_row_still_stops_nodes(self):
        raw = _case()
        first, _ = deepcopy(POINTS)
        first["Pfe"] = _param(2, "K/W")
        raw["operating_points"] = [first, "不是工况对象"]
        entry = _archive(raw, ())
        self.assertEqual(entry["locate"]["status"], "BLOCK")
        check = entry["explain"][I3]["check"]
        self.assertEqual(check["status"], "SKIPPED")
        self.assertIsNone(check["evidence"])
        stop = check["skipped_branches"]["nodes"]
        self.assertEqual(stop["point_indices"], [1])
        self.assertEqual([(row["index"], row["path"]) for row in stop["inputs"]], [(1, "operating_points[1]")])
        findings = entry["locate"]["findings"]
        self.assertIn(("V1_unit", "operating_points[0].Pfe"),
                      [(finding["code"], finding["detail"].get("path")) for finding in findings])


if __name__ == "__main__":
    unittest.main()
