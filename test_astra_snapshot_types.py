"""类型变化必须进入与直接解析相同的输入门控。"""
import unittest

from mdca import audit, parse_case_doc
from test_audit_p0 import parameter, thermal_case


def inspect(case):
    result = audit(case, plugins=(), purpose="thermal")
    eng = result["engineering_audit"]
    return (eng["status"], result["validation"], result["consistency"],
            eng["original_input"])


class AstraSnapshotTypeTest(unittest.TestCase):
    def assert_same_audit(self, case, doc, status):
        actual = inspect(case)
        expected = inspect(parse_case_doc(doc, "fixture.json"))
        self.assertEqual(actual[0], status)
        self.assertEqual(actual, expected)
        return actual[-1]

    def test_reported_number_to_bool(self):
        for value, invalid in ((1, True), (0, False)):
            with self.subTest(value=value):
                doc = thermal_case(54.333333333333336)
                doc["reported"]["Tw_unc"] = value
                case = parse_case_doc(doc, "fixture.json")
                case.reported["Tw_unc"] = invalid
                doc["reported"]["Tw_unc"] = invalid
                self.assertIs(self.assert_same_audit(case, doc, "BLOCK")["reported"]["Tw_unc"], invalid)

    def test_nested_reported_and_meta_type_changes(self):
        for section, key, unit in (("reported", "Tw_unc", "K"), ("meta", "p", "1")):
            with self.subTest(section=section):
                doc = thermal_case()
                doc.setdefault(section, {})[key] = {"value": 1, "unit": unit}
                case = parse_case_doc(doc, "fixture.json")
                getattr(case, section)[key]["value"] = True
                doc[section][key]["value"] = True
                self.assertIs(self.assert_same_audit(case, doc, "BLOCK")[section][key]["value"], True)

    def test_limits_type_changes_in_both_directions(self):
        for original, edited, status in ((1, True, "BLOCK"), (True, 1, "PASS")):
            with self.subTest(edited=edited):
                doc = thermal_case()
                doc["limits"]["Tw_max"] = original
                case = parse_case_doc(doc, "fixture.json")
                case.limits["Tw_max"] = edited
                doc["limits"]["Tw_max"] = edited
                value = self.assert_same_audit(case, doc, status)["limits"]["Tw_max"]
                self.assertIs(type(value), type(edited))

    def test_param_type_changes_in_both_directions(self):
        for original, edited, status in ((1, True, "BLOCK"), (True, 1, "PASS"), ("1", 1, "PASS")):
            with self.subTest(original=original, edited=edited):
                doc = thermal_case()
                doc["params"]["Tw_unc"] = parameter(original, "K")
                case = parse_case_doc(doc, "fixture.json")
                case.params["Tw_unc"].value = edited
                doc["params"]["Tw_unc"]["value"] = edited
                value = self.assert_same_audit(case, doc, status)["params"]["Tw_unc"]["value"]
                self.assertIs(type(value), type(edited))

    def test_nested_interval_invalid_type_is_rejected_before_calculation(self):
        doc = thermal_case()
        doc["params"]["Pfe"]["interval"] = [1, 2]
        case = parse_case_doc(doc, "fixture.json")
        case.params["Pfe"].interval = (True, 2)
        doc["params"]["Pfe"]["interval"] = [True, 2]
        self.assertIs(self.assert_same_audit(case, doc, "BLOCK")["params"]["Pfe"]["interval"][0], True)

    def test_invalid_reported_bool_repaired_to_same_numeric_value(self):
        doc = thermal_case(54.333333333333336)
        doc["reported"]["Tw_unc"] = True
        case = parse_case_doc(doc, "fixture.json")
        case.reported["Tw_unc"] = 1
        doc["reported"]["Tw_unc"] = 1
        self.assertIs(type(self.assert_same_audit(case, doc, "PASS")["reported"]["Tw_unc"]), int)

    def test_untouched_evidence_retains_precision_and_source(self):
        doc = thermal_case()
        doc["params"]["p"] = parameter(9007199254740993, "1")
        doc["params"]["p"]["extra_evidence"] = {"record": "p-42"}
        case = parse_case_doc(doc, "fixture.json")
        status, _, _, original = inspect(case)
        self.assertEqual(status, "PASS")
        self.assertEqual(original, doc)
        self.assertIs(type(original["params"]["p"]["value"]), int)
        case.params["p"].source = "updated reference"
        doc["params"]["p"]["source"] = "updated reference"
        self.assertEqual(inspect(case)[-1], doc)
