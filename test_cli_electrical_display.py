"""核对 locate/explain 的电磁证据文本与归档边界。"""
from copy import deepcopy
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from mdca.audit_result import read_audit_cases
from mdca.cli import _query_text
from mdca.locate import explain, locate

from test_c2a_current_source import _audit, _case


COPPER = "C2a_copper_loss_ohm"
EFFICIENCY = "C3b_efficiency_closure"
COPPER_FINDING = "C2_copper_loss_mismatch"
DENOMINATOR_FINDING = "C3_efficiency_denom_bug"


def _text(report, *, check=None, code=None):
    entry, = read_audit_cases(report)
    result = explain(entry, check) if check else locate(entry, code)
    return "\n".join(_query_text(result, entry))


class ElectricalDisplayTest(unittest.TestCase):
    def test_peak_and_dual_current_in_both_queries(self):
        for rms, selected, method in ((False, "I_peak=1 A", "正弦波假设"),
                                      (True, "I_rms=1 A", "直接使用 RMS")):
            doc = _case(rms=rms)
            if rms:
                doc["params"]["I_rms"]["value"] = 1
            report = _audit(doc)
            for query in ({"check": COPPER}, {"code": COPPER_FINDING}):
                with self.subTest(rms=rms, query=query):
                    text = _text(report, **query)
                    self.assertIn("C2a 已采用 · " + selected, text)
                    self.assertIn(method, text)
                    if rms:
                        self.assertIn("I_peak=1 A 未参与本式", text)
                        self.assertIn("未核实峰值与 RMS 配对", text)
                    else:
                        self.assertNotIn("未参与本式", text)
                    self.assertNotIn("C3b 效率依据", text)

    def test_efficiency_shows_original_operands_and_only_a_candidate(self):
        doc = _case(rms=True)
        doc["params"]["eta"]["value"] = 100 * (1 - 5 / math.tau)
        report = _audit(doc)
        for query in ({"check": EFFICIENCY}, {"code": DENOMINATOR_FINDING}):
            with self.subTest(query=query):
                text = _text(report, **query)
                self.assertIn("C3b 效率依据 · 100 × P_out / (P_out + P_loss)", text)
                self.assertIn("P_out=6.283185307179586 W", text)
                self.assertIn("P_loss=5 W", text)
                self.assertIn(f"申报效率 eta={doc['params']['eta']['value']} %", text)
                self.assertIn("候选线索 · 可能误用 P_out 作分母", text)
                self.assertNotIn("申报 η=", text)
                self.assertNotIn("C2a 已采用", text)

    def test_legacy_conflict_and_skipped_checks_do_not_claim_adoption(self):
        report = _audit(_case())
        old = deepcopy(report)
        old.pop("engineering_audit")
        conflict = deepcopy(report)
        conflict["engineering_audit"]["original_input"]["params"]["I_peak"]["value"] = 22
        no_unit = deepcopy(report)
        no_unit["engineering_audit"]["original_input"]["params"]["I_peak"].pop("unit")
        doc = _case()
        doc["params"]["I_peak"]["unit"] = "W"
        for variant in (old, conflict, no_unit, _audit(doc)):
            text = _text(variant, check=COPPER)
            self.assertNotIn("C2a 已采用", text)
            self.assertIn("C2a 证据不足", text)

    def test_conflicting_efficiency_copies_cannot_confirm_used_inputs(self):
        doc = _case()
        doc["params"]["eta"]["value"] = 100 * (1 - 5 / math.tau)
        report = _audit(doc)
        for defect in ("receipt", "effective", "unit", "P_out", "P_loss", "unreviewed", "not_executed"):
            with self.subTest(defect=defect):
                variant = deepcopy(report)
                if defect == "receipt":
                    variant["consistency"]["electromagnetic"][EFFICIENCY] = {}
                elif defect == "effective":
                    variant["params"]["P_loss"]["value"] = 99
                elif defect == "unit":
                    variant["engineering_audit"]["original_input"]["params"]["eta"].pop("unit")
                elif defect in ("P_out", "P_loss"):
                    variant["params"][defect]["value"] = 700
                    variant["engineering_audit"]["original_input"]["params"][defect]["value"] = 700
                elif defect == "unreviewed":
                    variant["engineering_audit"]["coverage"]["unreviewed"].append(EFFICIENCY)
                else:
                    variant["engineering_audit"]["coverage"]["executed"].remove(EFFICIENCY)
                for query in ({"check": EFFICIENCY}, {"code": DENOMINATOR_FINDING}):
                    text = _text(variant, **query)
                    self.assertIn("C3b 证据不足", text)
                    self.assertNotIn("C3b 效率依据", text)

    def test_original_current_methods_and_untrusted_unused_unit(self):
        doc = _case(rms=True)
        doc["params"]["I_rms"].update(value=1, palette={"method": "measured"})
        doc["params"]["I_peak"].update(palette={"method": "analytic"})
        report = json.loads(json.dumps(_audit(doc)))
        for query in ({"check": COPPER}, {"code": COPPER_FINDING}):
            text = _text(report, **query)
            self.assertIn("申报方法 实测 (measured)", text)
            self.assertIn("申报方法 解析 (analytic)", text)

        doc["params"]["I_peak"]["unit"] = "SYN-UNTRUSTED-UNIT"
        report = json.loads(json.dumps(_audit(doc)))
        text = _text(report, code=COPPER_FINDING)
        self.assertIn("I_peak=1 单位待核 未参与本式", text)
        self.assertNotIn("SYN-UNTRUSTED-UNIT", text)
        for unit in ("mA", "kA"):
            with self.subTest(unit=unit):
                doc["params"]["I_peak"]["unit"] = unit
                report = json.loads(json.dumps(_audit(doc)))
                text = _text(report, code=COPPER_FINDING)
                self.assertIn(f"I_peak=1 {unit}（单位不可直接使用） 未参与本式", text)

    def test_peak_with_rms_declaration_overwritten_inputs_and_invalid_run_list(self):
        doc = _case()
        doc["params"]["eta"]["value"] = 100 * (1 - 5 / math.tau)
        report = json.loads(json.dumps(_audit(doc)))
        for defect, checks in (("rms", [(COPPER, COPPER_FINDING)]),
                               ("overwritten", [(COPPER, COPPER_FINDING), (EFFICIENCY, DENOMINATOR_FINDING)]),
                               ("run_string", [(COPPER, COPPER_FINDING)]),
                               ("run_duplicate", [(COPPER, COPPER_FINDING)])):
            with self.subTest(defect=defect):
                variant = deepcopy(report)
                if defect == "rms":
                    rms = {"value": 9, "unit": "A", "palette": {}}
                    variant["params"]["I_rms"] = rms.copy()
                    variant["engineering_audit"]["original_input"]["params"]["I_rms"] = rms.copy()
                elif defect == "overwritten":
                    variant["params_overwritten"] = [{"param": "P_loss"}, {"param": "I_peak"}]
                elif defect == "run_string":
                    variant["consistency"]["checks_run"] = COPPER
                else:
                    variant["consistency"]["checks_run"].append(COPPER)
                baseline = deepcopy(variant)
                for check, code in checks:
                    for query in ({"check": check}, {"code": code}):
                        text = _text(variant, **query)
                        self.assertIn(f"{check.split('_')[0]} 证据不足", text)
                        self.assertNotIn("C2a 已采用", text)
                        self.assertNotIn("C3b 效率依据", text)
                        self.assertNotIn("候选线索 · 可能误用", text)
                        self.assertIn("工程状态 BLOCK", text)
                self.assertEqual(variant, baseline)

    def test_type_conflicts_and_missing_or_inconsistent_findings(self):
        doc = _case(rms=True)
        doc["params"]["I_rms"].update(value=1, palette={"method": "measured"})
        doc["params"]["eta"]["value"] = 100 * (1 - 5 / math.tau)
        report = json.loads(json.dumps(_audit(doc)))
        for defect, check, code in (
                ("method", COPPER, COPPER_FINDING), ("basis", COPPER, COPPER_FINDING),
                ("ran", COPPER, COPPER_FINDING), ("bool", COPPER, COPPER_FINDING),
                ("unreviewed", COPPER, COPPER_FINDING),
                ("params", COPPER, COPPER_FINDING), ("params", EFFICIENCY, DENOMINATOR_FINDING),
                ("missing_finding", EFFICIENCY, DENOMINATOR_FINDING)):
            with self.subTest(defect=defect, check=check):
                variant = deepcopy(report)
                consistency = variant["consistency"]
                if defect == "method":
                    variant["params"]["I_rms"]["palette"]["method"] = "analytic"
                elif defect == "basis":
                    variant["params"]["I_rms"]["palette"]["current_basis"] = "peak"
                elif defect == "ran":
                    consistency["ran"] = False
                elif defect == "bool":
                    consistency["electromagnetic"][check]["current_input"]["value_A"] = True
                elif defect == "unreviewed":
                    variant["engineering_audit"]["coverage"]["unreviewed"].append(COPPER)
                else:
                    issue = next(row for row in consistency["issues"] if row["code"] == code)
                    if defect == "missing_finding":
                        consistency["issues"].remove(issue)
                    else:
                        issue["params"] = ["Pcu", "I_rms", "I_rms"] if check == COPPER else ["eta", "P_out"]
                queries = [{"check": check}]
                if defect != "missing_finding":
                    queries.append({"code": code})
                for query in queries:
                    text = _text(variant, **query)
                    self.assertIn(f"{check.split('_')[0]} 证据不足", text)
                    self.assertNotIn("C2a 已采用", text)
                    self.assertNotIn("C3b 效率依据", text)
                    self.assertNotIn("候选线索 · 可能误用", text)

    def test_inapplicable_coverage_conflict_affects_only_its_own_check(self):
        doc = _case(rms=True)
        doc["params"]["I_rms"]["value"] = 1
        doc["params"]["I_peak"]["value"] = 1.414
        doc["params"]["eta"]["value"] = 100 * (1 - 5 / math.tau)
        for check, code, other, other_code, other_label in (
                (COPPER, COPPER_FINDING, EFFICIENCY, DENOMINATOR_FINDING, "C3b 效率依据"),
                (EFFICIENCY, DENOMINATOR_FINDING, COPPER, COPPER_FINDING, "C2a 已采用")):
            with self.subTest(check=check):
                report = json.loads(json.dumps(_audit(doc)))
                report["engineering_audit"]["coverage"]["not_applicable"].append(check)
                for query in ({"check": check}, {"code": code}):
                    text = _text(report, **query)
                    self.assertIn(f"{check.split('_')[0]} 证据不足", text)
                    self.assertNotIn("候选线索 · 可能误用", text)
                for query in ({"check": other}, {"code": other_code}):
                    self.assertIn(other_label, _text(report, **query))

    def test_unused_peak_copy_conflict_keeps_the_confirmed_rms(self):
        doc = _case(rms=True)
        doc["params"]["I_rms"]["value"] = 1
        doc["params"]["I_peak"]["value"] = 1.414
        for field, value in (("value", 77), ("unit", "mA")):
            with self.subTest(field=field):
                report = json.loads(json.dumps(_audit(doc)))
                report["params"]["I_peak"][field] = value
                for query in ({"check": COPPER}, {"code": COPPER_FINDING}):
                    text = _text(report, **query)
                    self.assertIn("C2a 已采用 · I_rms=1 A", text)
                    self.assertIn("I_peak 原申报待核", text)
                    self.assertNotIn("I_peak=1.414 A 未参与本式", text)

    def test_receipt_separates_a_large_current_declaration_from_its_projection(self):
        doc = _case(rms=True)
        doc["params"]["I_rms"]["value"] = 2 ** 53 + 1
        report = json.loads(json.dumps(_audit(doc)))
        for query in ({"check": COPPER}, {"code": COPPER_FINDING}):
            text = _text(report, **query)
            self.assertIn("C2a 回执投影 · I_rms=9007199254740992.0 A", text)
            self.assertIn("原申报 I_rms=9007199254740993 A", text)
            self.assertIn("采用值待核", text)
            self.assertNotIn("C2a 已采用", text)
        for forged in (44, True):
            with self.subTest(forged=forged):
                archive = deepcopy(report)
                consistency = archive["consistency"]
                copies = [consistency["electromagnetic"][COPPER]]
                copies.extend(next(row["evidence"] for row in rows if row["check"] == COPPER)
                              for rows in (archive["engineering_audit"]["checks"], consistency["execution"]))
                copies.append(next(issue["detail"] for issue in consistency["issues"] if issue["code"] == COPPER_FINDING))
                for evidence in copies:
                    evidence["current_input"]["effective_value_A"] = forged
                for query in ({"check": COPPER}, {"code": COPPER_FINDING}):
                    text = _text(archive, **query)
                    self.assertIn("C2a 证据不足", text)
                    self.assertNotIn("C2a 已采用", text)

    def test_efficiency_with_loss_projection_does_not_confirm_original_as_used(self):
        doc = _case()
        doc["params"]["P_loss"]["value"] = 2 ** 53 + 1
        report = json.loads(json.dumps(_audit(doc)))
        self.assertEqual(report["params"]["P_loss"]["value"], 9007199254740992.0)
        text = _text(report, check=EFFICIENCY)
        self.assertIn("C3b 证据不足", text)
        self.assertNotIn("C3b 效率依据", text)

    def test_text_queries_preserve_json_and_do_not_import_the_calculation_kernel(self):
        report = _audit(_case())
        entry, = read_audit_cases(report)
        script = (
            "import sys\n"
            "from mdca.cli import cmd_query\n"
            "rc = cmd_query(sys.argv[1], sys.argv[2:])\n"
            "assert 'mdca.inverter' not in sys.modules\n"
            "raise SystemExit(rc)\n"
        )
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "audit.json"
            payload = json.dumps(report, ensure_ascii=False).encode("utf-8")
            archive.write_bytes(payload)
            for mode, options, expected in (("locate", ["--finding", COPPER_FINDING], locate(entry, COPPER_FINDING)),
                                             ("explain", ["--check", COPPER], explain(entry, COPPER))):
                args = [sys.executable, "-B", "-X", "utf8", "-c", script, mode, str(archive), *options]
                actual = subprocess.run(args, cwd=Path(__file__).resolve().parent, capture_output=True,
                                        text=True, encoding="utf-8", check=True, timeout=30)
                self.assertIn("C2a 已采用 · I_peak=1 A", actual.stdout)
                actual = subprocess.run(args + ["--format", "json"], cwd=Path(__file__).resolve().parent,
                                        capture_output=True, text=True, encoding="utf-8", check=True, timeout=30)
                self.assertEqual(json.loads(actual.stdout), json.loads(json.dumps(expected)))
            self.assertEqual(archive.read_bytes(), payload)
