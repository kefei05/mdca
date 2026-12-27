"""I3/I4 被动热路输入与分支覆盖的合成回归。"""
import math
import unittest

from mdca import audit
from mdca.cli import parse_case_doc
from mdca.inverter import audit_multipoint_consistency, audit_topology_reduction


I3 = "I3_multipoint_consistency"
I4 = "I4_topology_reduction"
POINTS = (dict(Ta=20, Ts=30, Tw=40, Pcu=10, Pfe=2, Ptot=12),
          dict(Ta=20, Ts=40, Tw=60, Pcu=20, Pfe=4, Ptot=24))
TOPOLOGY = dict(Req_w=0.5, Req_sr=2, Rfc=2, Rew_a=0.5)


def _report(plugins=(), **sections):
    """构造与低阶稳态绕组模型闭合的独立正式输入。"""
    parameters = dict(Pcu=(10, "W"), Pfe=(2, "W"), Ta=(20, "C"),
                      Tref=(20, "C"), alpha=(0, "1/K"), Rws=(1, "K/W"), Rsa=(2, "K/W"))
    document = dict(schema="1.0", case_id="p51b", source_type="human",
                    params={name: dict(value=value, unit=unit, verified=True)
                            for name, (value, unit) in parameters.items()},
                    limits=dict(Tw_max=100, temperature_type="mean"), reported={"Tw": 54},
                    calibration=dict(source_type="simulation_hifi", delta_cal_K=0), **sections)
    return audit(parse_case_doc(document, "synthetic-p51b"), plugins=plugins, purpose="thermal")


def _record(report, check):
    return next(row for row in report["engineering_audit"]["checks"] if row["check"] == check)


class PassiveMultipointTest(unittest.TestCase):
    def test_negative_inputs_keep_exact_paths_and_other_branches(self):
        clean_axes = dict(R=2, x=-1, Tw_calc=-20, Tw_exp=-20)
        for field in ("Pcu", "Ptot", "Pfe", "Peddy", "R"):
            first = dict(POINTS[0], **clean_axes)
            second = dict(POINTS[1], R=2, x=0, Tw_calc=-19, Tw_exp=-19)
            first[field] = -10
            is_component = field in ("Pfe", "Peddy")
            variants = {"original": first}
            if is_component:
                variants["missing"] = {key: value for key, value in first.items() if key != "Ptot"}
                variants["null"] = dict(first, Ptot=None)
            for total, point in variants.items():
                with self.subTest(field=field, total=total):
                    points = [point, second]
                    branch = "resistance_series" if field == "R" else "nodes"
                    unused = is_component and total == "original"
                    if unused:
                        allowed = ["nodes", "residuals", "resistance_series"]
                    else:
                        allowed = ["nodes", "residuals"] if field == "R" else ["residuals", "resistance_series"]
                    direct, findings = audit_multipoint_consistency(points)
                    self.assertEqual(direct["checks_run"], allowed)
                    self.assertEqual([item.code for item in findings], ["V6_positive"])
                    report = _report(operating_points=points)
                    row = _record(report, I3)
                    expected_status = "EXECUTED" if unused else "PARTIAL"
                    self.assertEqual((row["status"], report["engineering_audit"]["status"]),
                                     (expected_status, "BLOCK"))
                    self.assertEqual(row["evidence"]["checks_run"], allowed)
                    self.assertEqual(_record(report, "I1_thermal_kcl")["status"], "EXECUTED")
                    path = f"operating_points[0].{field}"
                    if unused:
                        finding, = findings
                        self.assertEqual((finding.severity, finding.detail["path"], finding.detail["value"]),
                                         ("BLOCK", path, -10))
                        self.assertIn("V6_positive", report["engineering_audit"]["anomalies"])
                        issue, = [item for item in report["validation"]["issues"] if item["code"] == "V6_positive"]
                        self.assertEqual((issue["severity"], issue["detail"]["path"], issue["detail"]["record"]),
                                         ("BLOCK", path, -10))
                        self.assertEqual(report["engineering_audit"]["original_input"]["operating_points"][0], first)
                        for evidence in (direct, row["evidence"]):
                            self.assertNotIn("nodes", evidence.get("skipped_branches", {}))
                            saved = evidence["points"][0]
                            self.assertEqual(saved["index"], 0)
                            self.assertEqual(saved["loss_basis"]["Rsa"], {
                                "source": "Ptot", "denominator_exact_W": "12",
                                "inputs": [{"path": "operating_points[0].Ptot", "value_W": 12, "source": "declared"}],
                            })
                    else:
                        for evidence in (direct, row):
                            stop = evidence["skipped_branches"][branch]
                            self.assertEqual((stop["reason"], stop["point_indices"]), ("invalid_value", [0]))
                            self.assertEqual((stop["inputs"][0]["path"], stop["inputs"][0]["value"]), (path, -10))

    def test_retains_bad_point_in_series_and_carries_nested_unit_rejection(self):
        wrong = dict(value=10, unit="kW")
        points = [dict(POINTS[0], R=1, x=-1),
                  dict(POINTS[0], Pcu=wrong, R=1, x=0),
                  dict(POINTS[1], R=1, x=1)]
        reviewed = _record(_report(operating_points=points), I3)
        self.assertEqual(reviewed["status"], "PARTIAL")
        self.assertIsNone(reviewed["evidence"].get("points"))
        self.assertEqual(reviewed["evidence"]["resistance_series"]["x"], [-1, 0, 1])
        skipped = reviewed["skipped_branches"]["nodes"]
        self.assertEqual(skipped["point_indices"], [1])
        self.assertEqual(skipped["inputs"][0]["path"], "operating_points[1].Pcu")
        self.assertEqual(skipped["inputs"][0]["value"], wrong)
        self.assertEqual(skipped["inputs"][0]["reason"], "invalid_unit")

    def test_residual_uses_its_power_axis_despite_rejected_node_temperature(self):
        invalid = dict(value=20, unit="K")
        points = [dict(POINTS[0], Ta=invalid, Tw_calc=-20, Tw_exp=-20, P_kW=-1),
                  dict(POINTS[1], Tw_calc=-19, Tw_exp=-19, P_kW=0, x=9)]
        row = _record(_report(operating_points=points), I3)
        self.assertEqual(row["evidence"]["checks_run"], ["residuals"])
        self.assertEqual(set(row["skipped_branches"]), {"nodes"})
        self.assertEqual(row["skipped_branches"]["nodes"]["inputs"][0]["value"], invalid)
        self.assertEqual([item["x"] for item in row["evidence"]["model_vs_reference"]["rows"]], [-1, 0])

    def test_zero_explicit_total_never_falls_back_and_positive_smaller_total_runs(self):
        for zero in ("Pcu", "Ptot"):
            with self.subTest(zero=zero):
                points = [dict(POINTS[0]), dict(POINTS[1])]
                points[0][zero] = 0
                row = _record(_report(operating_points=points), I3)
                self.assertEqual((row["status"], row["reason"]), ("SKIPPED", "zero_loss_denominator"))
                self.assertEqual(row["skipped_branches"]["nodes"]["inputs"][0]["value"], 0)
        zero_record = dict(value=0, unit="W")
        points = [dict(POINTS[0], Ptot=zero_record), POINTS[1]]
        skipped = _record(_report(operating_points=points), I3)["skipped_branches"]["nodes"]
        self.assertEqual(skipped["inputs"][0]["value"], zero_record)
        points = [dict(point, Ptot=5 + 5 * index, Pfe=0, Peddy=0)
                  for index, point in enumerate(POINTS)]
        row = _record(_report(operating_points=points), I3)
        self.assertEqual(row["status"], "EXECUTED")
        self.assertEqual([item["Rsa_KpW"] for item in row["evidence"]["points"]], [2, 2])

    def test_empty_physical_interval_and_touching_or_crossing_zero(self):
        for center, upper, expected in ((27, None, -0.3), (28, 0, -0.2), (29, 1 / 9.8, -0.1)):
            with self.subTest(center=center):
                points = [dict(POINTS[0], Tw=center), POINTS[1]]
                direct, findings = audit_multipoint_consistency(points)
                row = _record(_report(operating_points=points), I3)
                self.assertFalse(findings)
                if upper is None:
                    self.assertNotIn("points", direct)
                    self.assertEqual(row["reason"], "empty_physical_interval")
                    self.assertEqual(row["skipped_branches"]["nodes"]["point_indices"], [0])
                else:
                    self.assertEqual(row["status"], "EXECUTED")
                    record = direct["points"][0]
                    self.assertIsNone(record["Rws_KpW"])
                    self.assertEqual(record["Tw_minus_Ts_K"], center - 30)
                    self.assertAlmostEqual(record["Rws_unconstrained_KpW"], expected)
                    self.assertTrue(record["Rws_nonnegative_domain_clipped"])
                    self.assertEqual(record["Rws_interval_KpW"], [0, round(upper, 5)])
                    self.assertIsNone(direct["Rws_summary"]["relative_span"])
                    self.assertIsNone(direct["Rws_summary"]["spearman_vs_Ta"])

    def test_intersection_decision_precedes_rounding(self):
        for delta, intersects in ((-0.000001, True), (0, True), (0.000001, False)):
            with self.subTest(delta=delta):
                points = [dict(Tw=77, Ts=67, Ta=20, Pcu=10, Pfe=40, Ptot=50),
                          dict(Tw=144 + delta, Ts=124 + delta, Ta=20, Pcu=20, Pfe=80, Ptot=100)]
                direct, findings = audit_multipoint_consistency(points)
                row = _record(_report(operating_points=points), I3)
                for evidence in (direct, row["evidence"]):
                    summary = evidence["Rsa_summary"]
                    self.assertEqual(summary["intersection_bounds"], [1, 1])
                    self.assertEqual(summary["set_intersection_non_empty"], intersects)
                self.assertEqual(any(item.code == "I3_rsa_non_constant" for item in findings), not intersects)


class PassiveTopologyTest(unittest.TestCase):
    def test_invalid_optional_fields_keep_main_comparison(self):
        cases = (
            ("Rew_a", -0.5, "endwinding", "Req_total_with_endwinding_parallel_KpW"),
            ("Rew_a", 0, "endwinding", "Req_total_with_endwinding_parallel_KpW"),
            ("Rew_a", -1.5, "endwinding", "Req_total_with_endwinding_parallel_KpW"),
            ("Ks", -math.pi / 2, "geometry", "alpha_ew_eq4"),
            ("Ks", -1, "geometry", "alpha_ew_eq4"),
            ("Np", 0, "geometry", "alpha_ew_eq4"),
            ("claimed_Rsa", -0.001, "claimed_Rsa", "claimed_Rsa_KpW"),
        )
        for field, value, branch, absent in cases:
            with self.subTest(field=field, value=value):
                spec = dict(TOPOLOGY, Ks=1, Np=2 if value != -1 else 4, claimed_Rsa=1.02)
                spec[field] = value
                direct, findings = audit_topology_reduction(spec)
                report = _report(plugins=("thermal",), topology_spec=spec)
                row = _record(report, I4)
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(row["status"], "PARTIAL")
                self.assertIn("V6_positive", [issue.code for issue in findings])
                for evidence in (direct, row["evidence"]):
                    self.assertEqual(evidence["Rsa_parallel_sr_fc_KpW"], 1)
                    self.assertNotIn(absent, evidence)
                    reject = evidence["skipped_branches"][branch]["inputs"][0]
                    self.assertEqual((reject["path"], reject["value"]), (f"topology_spec.{field}", value))
                if field != "claimed_Rsa":
                    self.assertIn("I4_topology_reduction_mismatch", row["finding_codes"])
                else:
                    self.assertNotIn("Rsa_KpW", direct["comparison"])

    def test_extreme_positive_geometry_is_finite_or_explicitly_unavailable(self):
        for poles in (1, 0.5):
            with self.subTest(poles=poles):
                spec = dict(TOPOLOGY, Ks=5e-324, Np=poles)
                direct, findings = audit_topology_reduction(spec)
                row = _record(_report(topology_spec=spec), I4)
                self.assertFalse(findings)
                for evidence in (direct, row["evidence"]):
                    self.assertEqual(evidence["Req_total_with_endwinding_parallel_KpW"], 0.375)
                    if poles == 1:
                        self.assertEqual(evidence["alpha_ew_eq4"], 1)
                    else:
                        self.assertNotIn("alpha_ew_eq4", evidence)
                        self.assertEqual(evidence["skipped_branches"]["geometry"]["reason"],
                                         "numeric_calculation_unavailable")

    def test_preserves_main_branch_block_and_topology_threshold(self):
        _, denied = audit_topology_reduction(dict(TOPOLOGY, Req_w=0))
        self.assertEqual([item.code for item in denied], ["I4_non_positive_branch"])
        for claimed, blocked in ((1.0049999, False), (1.005, False), (1.0050001, True)):
            with self.subTest(claimed=claimed):
                row = _record(_report(topology_spec=dict(TOPOLOGY, claimed_Rsa=claimed)), I4)
                self.assertEqual("I4_topology_reduction_mismatch" in row["finding_codes"], blocked)
