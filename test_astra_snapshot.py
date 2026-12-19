"""Astra 第二轮复审遗留问题的回归。"""
import unittest

from mdca import audit, parse_case_doc
from test_audit_p0 import parameter, thermal_case


def run(doc):
    return audit(parse_case_doc(doc, "fixture.json"), plugins=(), purpose="thermal")


def node(result, key):
    row = next(item for item in result["engineering_audit"]["checks"] if item["check"] == "I1_thermal_kcl")
    return row["nodes"][key]


def thermal_with_uncertainty(key, *, reported=True):
    doc = thermal_case(50 if key == "Tw" else 53.333333333333336)
    if key == "Tr":
        doc["params"]["Rrs"] = parameter(1, "K/W")
        doc["reported"]["Tr"] = 52
    if reported:
        doc["reported"][f"{key}_unc"] = 3
    return doc


class AstraSnapshotTest(unittest.TestCase):
    def test_modified_reported_tw_matches_calculation_and_report(self):
        original = thermal_case()
        case = parse_case_doc(original, "fixture.json")
        prior = audit(case, plugins=(), purpose="thermal")
        case.reported["Tw"] = 100
        result = audit(case, plugins=(), purpose="thermal")
        parsed_again = run(thermal_case(100))
        evidence = node(result, "Tw")["evidence"]
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(result["reported"]["Tw"], 100)
        self.assertEqual(result["engineering_audit"]["original_input"]["reported"]["Tw"], 100)
        self.assertEqual(evidence["Tw_reported_C"], 100)
        self.assertAlmostEqual(evidence["Tw_residual_K"], 100 - 53.333333333333336)
        self.assertEqual(result["provenance"]["case_hash"], parsed_again["provenance"]["case_hash"])
        self.assertNotEqual(prior["provenance"]["case_hash"], result["provenance"]["case_hash"])
        self.assertEqual(original["reported"]["Tw"], 53.333333333333336)
        self.assertEqual(case.original_input["reported"]["Tw"], 53.333333333333336)

    def test_added_reported_nodes_are_required(self):
        for key, value, expected in (("Ts", 36, "INCOMPLETE"), ("Ts", 120, "BLOCK"),
                                     ("Tr", 120, "INCOMPLETE")):
            with self.subTest(node=key, value=value):
                case = parse_case_doc(thermal_case(), "fixture.json")
                case.reported[key] = value
                result = audit(case, plugins=(), purpose="thermal")
                self.assertEqual(result["engineering_audit"]["status"], expected)
                if expected == "BLOCK":
                    self.assertIn("I2_negative_implied_R", result["engineering_audit"]["anomalies"])
                self.assertEqual(result["engineering_audit"]["coverage"]["required_nodes_unreviewed"], [key])
                self.assertEqual(node(result, key)["status"], "SKIPPED")
                self.assertEqual(node(result, key)["source_paths"], [f"reported.{key}"])

    def test_deleted_reported_fields_are_not_reintroduced(self):
        for key in ("Tw", "Ts", "Tr"):
            with self.subTest(node=key):
                doc = thermal_case()
                if key != "Tw":
                    doc["reported"][key] = 120
                case = parse_case_doc(doc, "fixture.json")
                del case.reported[key]
                result = audit(case, plugins=(), purpose="thermal")
                self.assertEqual(result["engineering_audit"]["status"], "INCOMPLETE" if key == "Tw" else "PASS")
                self.assertNotIn(key, result["reported"])
                self.assertNotIn(key, result["engineering_audit"]["original_input"]["reported"])
                self.assertEqual(node(result, key)["status"], "NOT_APPLICABLE")
                self.assertIsNone(node(result, key)["evidence"])

    def test_editing_legacy_selected_source_preserves_other_declarations(self):
        doc = thermal_case()
        doc["_ai_reported"] = doc.pop("reported")
        doc["reported"] = {}
        case = parse_case_doc(doc, "fixture.json")
        case.reported["Tw"] = 100
        result = audit(case, plugins=(), purpose="thermal")
        effective = result["engineering_audit"]["original_input"]
        self.assertEqual(effective["reported"], {})
        self.assertEqual(effective["_ai_reported"]["Tw"], 100)
        self.assertEqual(node(result, "Tw")["source_paths"], ["_ai_reported.Tw"])
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")

    def test_uncertainty_alias_conflicts_across_supported_sources(self):
        for key in ("Tw", "Tr"):
            for alias in (f"{key}_unc", f"{key}_uncertainty"):
                for source in ("reported", "_ai_reported"):
                    with self.subTest(node=key, alias=alias, source=source):
                        doc = thermal_with_uncertainty(key, reported=False)
                        doc.setdefault(source, {})[f"{key}_unc"] = 3
                        doc["params"][alias] = parameter(0, "K")
                        result = run(doc)
                        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
                        self.assertEqual(node(result, key)["rejected_fields"],
                                         {f"{key}_unc": ["conflicting_declarations"]})
                        self.assertIsNone(node(result, key)["evidence"])
                        entries = result["engineering_audit"]["declarations"][f"{key}_unc"]
                        self.assertEqual({entry["path"] for entry in entries},
                                         {f"params.{alias}", f"{source}.{key}_unc"})

    def test_equal_uncertainty_aliases_and_param_only_values(self):
        for key in ("Tw", "Tr"):
            for alias in (f"{key}_unc", f"{key}_uncertainty"):
                for reported in (True, False):
                    with self.subTest(node=key, alias=alias, reported=reported):
                        doc = thermal_with_uncertainty(key, reported=reported)
                        doc["params"][alias] = parameter(3, "K")
                        result = run(doc)
                        self.assertEqual(result["engineering_audit"]["status"], "PASS")
                        self.assertEqual(node(result, key)["evidence"][f"{key}_limit_K"], 3.5)
                        entries = result["engineering_audit"]["declarations"][f"{key}_unc"]
                        self.assertEqual(len(entries), 2 if reported else 1)
                        self.assertEqual(entries[0]["path"], f"params.{alias}")

    def test_modified_param_and_nested_reported_uncertainty_reach_gate(self):
        for key in ("Tw", "Tr"):
            with self.subTest(node=key):
                doc = thermal_with_uncertainty(key)
                doc["reported"][f"{key}_unc"] = {"value": 3, "unit": "K"}
                doc["params"][f"{key}_uncertainty"] = parameter(3, "K")
                case = parse_case_doc(doc, "fixture.json")
                case.reported[f"{key}_unc"]["value"] = 2
                case.params[f"{key}_uncertainty"].value = 2
                result = audit(case, plugins=(), purpose="thermal")
                self.assertEqual(node(result, key)["evidence"][f"{key}_limit_K"], 2.5)
                self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(result["engineering_audit"]["anomalies"], ["I1_kcl_violation"])
                self.assertEqual(doc["reported"][f"{key}_unc"]["value"], 3)
                self.assertEqual(case.original_input["params"][f"{key}_uncertainty"]["value"], 3)

    def test_uncertainty_invalid_unit_value_or_unsupported_location_is_explicit(self):
        for key in ("Tw", "Tr"):
            for source, value in (("params", parameter(0, "C")), ("params", parameter(-1, "K")),
                                  ("meta", 0), ("limits", 0), ("$", 0)):
                with self.subTest(node=key, source=source, value=value):
                    doc = thermal_with_uncertainty(key)
                    alias = f"{key}_uncertainty"
                    (doc if source == "$" else doc.setdefault(source, {}))[alias] = value
                    result = run(doc)
                    self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
                    self.assertIsNone(node(result, key)["evidence"])
                    issues = result["validation"]["issues"]
                    problem = next(item for item in issues if item["detail"].get("path") == f"{source}.{alias}")
                    self.assertEqual(problem["detail"]["record"], value)


    def test_deleting_primary_leaves_independent_legacy_declaration(self):
        doc = thermal_case()
        doc["_ai_reported"] = {"Tw": 99}
        case = parse_case_doc(doc, "fixture.json")
        del case.reported["Tw"]
        result = audit(case, plugins=(), purpose="thermal")
        self.assertEqual(result["engineering_audit"]["status"], "BLOCK")
        self.assertEqual(node(result, "Tw")["source_paths"], ["_ai_reported.Tw"])
        self.assertEqual(node(result, "Tw")["evidence"]["Tw_reported_C"], 99)
        self.assertEqual(result["engineering_audit"]["original_input"]["reported"], {})

    def test_two_params_aliases_use_the_same_conflict_gate(self):
        for key in ("Tw", "Tr"):
            with self.subTest(node=key):
                doc = thermal_with_uncertainty(key, reported=False)
                doc["params"][f"{key}_unc"] = parameter(0, "K")
                doc["params"][f"{key}_uncertainty"] = parameter(3, "K")
                case = parse_case_doc(doc, "fixture.json")
                conflict = audit(case, plugins=(), purpose="thermal")
                self.assertEqual(node(conflict, key)["rejected_fields"],
                                 {f"{key}_unc": ["conflicting_declarations"]})
                del case.params[f"{key}_unc"]
                consistent = audit(case, plugins=(), purpose="thermal")
                self.assertEqual(consistent["engineering_audit"]["status"], "PASS")
                self.assertEqual(node(consistent, key)["evidence"][f"{key}_limit_K"], 3.5)
                self.assertNotIn(f"{key}_unc", consistent["engineering_audit"]["original_input"]["params"])
