"""独立链路验收。使用同一组可手算的合成电机数据，逐层核对数值、来源与停审范围。"""
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import hashlib
import math
import unittest

from mdca import audit, parse_case_doc
from mdca.em_compare import compare_em_request
from mdca.em_review import EMReviewError
from mdca.query_bundle import build_query_bundle


def motor():
    # 60 r/min、1 N·m 对应每秒做功 2π J。绕组处于电阻参考温度。
    output = 2 * math.pi
    data = {
        "I_rms": (2, "A"), "R_phase": (0.25, "Ohm"), "Pcu": (3, "W"), "Pfe": (2, "W"),
        "Ta": (7, "C"), "Tref": (20, "C"), "alpha": (0.004, "1/K"),
        "Rws": (1, "K/W"), "Rsa": (2, "K/W"), "T_out": (1, "N.m"), "n_rpm": (60, "rpm"),
        "P_out": (output, "W"), "P_loss": (5, "W"), "eta": (100 * output / (output + 5), "%"),
    }
    params = {name: dict(value=v, unit=u, verified=True, palette={}) for name, (v, u) in data.items()}
    for key in ("R_phase", "Pcu"):
        params[key]["palette"]["temp_basis"] = "20C"
    return dict(schema="1.0", case_id="synthetic-chain", source_type="human", params=params,
                reported={"Tw": 20}, limits={"Tw_max": 150, "temperature_type": "mean"})


def comparison(row):
    return (row["evidence"] or {})["comparison"]


class ChainTest(unittest.TestCase):
    def examine(self, doc):
        """在显式热审范围内核对正式记录与只读查询，不把 PASS 扩展到非必审项。"""
        original = deepcopy(doc)
        report = audit(parse_case_doc(doc, "synthetic"), plugins=(), purpose="thermal")
        engineering = report["engineering_audit"]
        self.assertEqual(original, doc)
        self.assertEqual(original, engineering["original_input"])
        item = build_query_bundle(report)["cases"][0]
        self.assertEqual(item["report"]["engineering_audit"], engineering)
        for record in engineering["checks"]:
            self.assertEqual(item["explain"][record["check"]]["check"], record)
        self.assertEqual(item["locate"]["status"], engineering["status"])
        return engineering["status"], {r["check"].split("_")[0]: r for r in engineering["checks"]}

    def stopped(self, row, field):
        self.assertEqual(row["status"], "SKIPPED")
        self.assertFalse(row["executed"])
        self.assertIsNone(row["evidence"])
        self.assertIn(field, set(row["missing_fields"]) | set(row["rejected_fields"]))


class CopperToHeat(ChainTest):
    def test_reference_and_hot_losses(self):
        doc = motor()
        doc["params"]["Ta"]["value"] = 20
        # 3·2²·0.25=3 W。独立消元，升温 = (2·2 + 3·3)/(1−3·3·0.004)。
        rise = Fraction(13, 1) / (1 - 9 * Fraction(4, 1000))
        hot = 3 * (1 + Fraction(4, 1000) * rise)
        doc["reported"]["Tw"] = float(20 + rise)
        status, r = self.examine(doc)
        self.assertEqual(status, "PASS")
        self.assertEqual(comparison(r["C2a"])["reference"], 3)
        self.assertAlmostEqual(comparison(r["I1"])["Tw_model_C"], float(20 + rise), places=10)
        inverse = comparison(r["I2"])
        self.assertAlmostEqual(inverse["Pcu_W"], float(hot), places=10)
        self.assertAlmostEqual(inverse["Ts_from_Rsa"], float(20 + 2 * (hot + 2)), places=10)
        self.assertAlmostEqual(inverse["Rws_given_Rsa"], 1, places=10)

    def test_bad_phase_unit(self):
        doc = motor()
        doc["params"]["R_phase"]["unit"] = "K/W"
        status, r = self.examine(doc)
        self.assertEqual(status, "BLOCK")
        self.stopped(r["C2a"], "R_phase")
        self.assertEqual(comparison(r["I1"])["Tw_model_C"], 20)
        self.assertEqual(comparison(r["I2"])["Pcu_W"], 3)

    def test_bad_copper_unit(self):
        doc = motor()
        doc["params"]["Pcu"]["unit"] = "kW"
        status, r = self.examine(doc)
        self.assertEqual(status, "BLOCK")
        for name in ("C2a", "I1", "I2"):
            self.stopped(r[name], "Pcu")
        self.assertEqual(r["C3b"]["status"], "EXECUTED")

    def test_unreported_winding(self):
        doc = motor()
        doc["reported"].clear()
        status, r = self.examine(doc)
        self.assertEqual(status, "INCOMPLETE")
        self.assertEqual(comparison(r["C2a"])["relative_error"], 0)
        self.stopped(r["I1"], "Tw")
        self.stopped(r["I2"], "Tw")


class ShaftToEfficiency(ChainTest):
    def test_energy_closure(self):
        status, r = self.examine(motor())
        self.assertEqual(status, "PASS")
        self.assertAlmostEqual(comparison(r["C3a"])["reference"], math.tau, places=12)
        self.assertAlmostEqual(comparison(r["C3b"])["reference"], 100 / (1 + 5 / math.tau), places=10)
        self.assertEqual(comparison(r["I2"])["total_loss_W"], 5)

    def test_missing_loss(self):
        doc = motor()
        del doc["params"]["P_loss"]
        status, r = self.examine(doc)
        self.assertEqual(status, "PASS")
        self.assertEqual(r["C3a"]["status"], "EXECUTED")
        self.stopped(r["C3b"], "P_loss")

    def test_output_as_denominator(self):
        doc = motor()
        doc["params"]["eta"]["value"] = 100 * (1 - 5 / math.tau)
        status, r = self.examine(doc)
        self.assertEqual(status, "BLOCK")
        self.assertIn("C3_efficiency_denom_bug", r["C3b"]["finding_codes"])
        self.assertAlmostEqual(comparison(r["C3b"])["alternate_difference"], 0, places=10)
        self.assertFalse(r["C3a"]["finding_codes"])

    def test_bad_power_unit(self):
        doc = motor()
        doc["params"]["P_out"]["unit"] = "A"
        status, r = self.examine(doc)
        self.assertEqual(status, "BLOCK")
        for name in ("C3a", "C3b"):
            self.stopped(r[name], "P_out")
        self.assertEqual(comparison(r["C2a"])["reference"], 3)
        self.assertEqual(comparison(r["I1"])["Tw_residual_K"], 0)


def export_text(torque="1.0000", ripple="2.0", temperature="20"):
    # 合成结果摘要，无波形和用户数据。保留轴转矩的十进制字符串。
    power = math.tau * float(torque)
    rows = ["驱动", "直流母线电压;48;Volts;", "相电流有效值;2;Amps;", "转速[RPM];60;rpm;", "电磁",
            "转矩脉动(MsVw);0.02;Nm;", f"转矩脉动(MsVw) [%];{ripple};%;", "齿槽转矩脉动(Vw);0.008;Nm;",
            f"输出功率;{power};Watts;", "总损耗(额定);5;Watts;", f"系统效率;{100 * power / (power + 5)};%;",
            f"轴转矩;{torque};Nm;", "矢量图", "等效电路", "损耗", "电枢直流铜耗 （带载）;3;Watts;",
            "绕组", "相电阻;0.25;Ohms;", f"电枢导体温度;{temperature};°C;"]
    text = "\n".join(rows) + "\n"
    return dict(text=text, sha256=hashlib.sha256(text.encode()).hexdigest(), same_solution=True,
                basis_confirmed=True, result_origin="existing_solution")


class ExportToComparison(ChainTest):
    def pair(self, torque="1.0000", temperature="20", approved=None):
        request = dict(mode="same_torque", before=export_text(), after=export_text(torque, "1.9", temperature),
                       context_confirmed=True)
        if approved is not None:
            request["tolerance"] = dict(field="T_out", kind="absolute", value="0.0001",
                                        approved=approved, evidence_ref="SYN-BOUNDARY")
        original = deepcopy(request)
        answer = compare_em_request(request)
        self.assertEqual(original, request)
        for side in ("before", "after"):
            self.assertEqual(answer[side]["sha256"], request[side]["sha256"])
        metrics = {item["field"]: item for item in answer["metrics"]}
        self.assertEqual(len(metrics), len(answer["metrics"]))
        self.assertTrue({"P_out", "torque_ripple_pct"}.issubset(metrics))
        return answer["comparability"], metrics, answer

    def test_match_core_to_export(self):
        _, r = self.examine(motor())
        comp, metrics, result = self.pair()
        self.assertEqual(comp["qualification"], "EXACT")
        output = {x["id"]: x for x in result["before"]["checks"]}
        for key in ("C2a", "C3a", "C3b"):
            self.assertEqual(output[key]["status"], "EXECUTED")
            self.assertAlmostEqual(output[key]["comparison"]["reference"], comparison(r[key])["reference"], places=10)
        self.assertEqual(metrics["torque_ripple_pct"]["delta_unit"], "percentage_point")
        self.assertEqual(metrics["torque_ripple_pct"]["delta"], -0.1)

    def test_strict_torque(self):
        comp, metrics, _ = self.pair("0.9999")
        self.assertEqual(comp["qualification"], "NOT_COMPARABLE")
        self.assertTrue(all(m["delta"] is None for m in metrics.values()))
        with self.assertRaises(EMReviewError):
            self.pair("0.9999", approved=False)

    def test_approved_boundary(self):
        comp, metrics, _ = self.pair("0.9999", approved=True)
        self.assertEqual(comp["qualification"], "EQUIVALENT")
        for field in ("absolute_difference", "allowed_difference"):
            self.assertEqual(Decimal(comp[field]), Decimal("0.0001"))
        self.assertAlmostEqual(metrics["P_out"]["delta"], -math.tau / 10000, places=12)

    def test_beyond_or_changed_temperature(self):
        for torque, temperature in (("0.99989999", "20"), ("0.9999", "20.01")):
            comp, metrics, _ = self.pair(torque, temperature, approved=True)
            self.assertEqual(comp["qualification"], "NOT_COMPARABLE")
            self.assertTrue(all(m["delta"] is None for m in metrics.values()))
