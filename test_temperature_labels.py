"""正式审计的摄氏温度标签、域比较与电阻预条件回归。"""
from copy import deepcopy
from itertools import product
import unittest

from mdca.audit_core import audit, parse_case_doc
from mdca.inverter import audit_electromagnetic_chain, same_temperature_basis
from mdca.provenance import input_fingerprints


def _parameter(value, unit, **palette):
    return {"value": value, "unit": unit, "verified": True, "palette": palette}


def _case():
    return {"schema": "1.0", "case_id": "Celsius-labels", "params": {
        "Pcu": _parameter(3, "W"),
        "Pfe": _parameter(1, "W"),
        "Ta": _parameter(20, "C"),
        "I_rms": _parameter(2, "A"),
        "R_phase": _parameter(.25, "Ohm"),
    }}


def _audit(document):
    return audit(parse_case_doc(document, "synthetic-celsius.json"), plugins=())


def _issues(result, code):
    return [issue for issue in result["validation"]["issues"] if issue["code"] == code]


class TemperatureLabelsTest(unittest.TestCase):
    def test_v3_accepts_only_celsius_suffix_aliases_and_keeps_input_fingerprints(self):
        document = _case()
        case_hashes = set()
        for label in ("20C", "20°C", "20℃"):
            with self.subTest(label=label):
                params = document["params"]
                params["Pcu"]["palette"]["temp_basis"] = "20C"
                params["R_phase"]["palette"]["temp_basis"] = label
                original = deepcopy(document)
                case = parse_case_doc(document, "synthetic-celsius.json")
                result = audit(case, plugins=())
                self.assertEqual(_issues(result, "V3_palette_mix"), [])
                self.assertIn("C2a_copper_loss_ohm", result["consistency"]["checks_run"])
                self.assertEqual(result["engineering_audit"]["original_input"], original)
                self.assertEqual(result["params"]["R_phase"]["palette"]["temp_basis"], label)
                self.assertEqual(document, original)
                fingerprints = input_fingerprints(case, case, [], [])
                for key, expected in fingerprints.items():
                    self.assertEqual(result["provenance"][key], expected)
                case_hashes.add(result["provenance"]["case_hash"])
        self.assertEqual(len(case_hashes), 3)

    def test_only_plain_identical_number_tokens_are_new_aliases(self):
        for number, a, b in product(("20", "-20.50", "+0.25"), ("C", "°C", "℃"), ("C", "°C", "℃")):
            self.assertTrue(same_temperature_basis(number + a, number + b))
        for a, b in (("20C", "100℃"), ("20C", "20.0000000000000001℃"), ("20C", "20.0℃"),
                     ("2e1C", "2e1℃"), ("２０C", "２０℃"), ("20 C", "20 ℃"),
                     ("20C", "20c"), ("20C", "20K"), ("20°C", "20°C "), ("mean", "hotspot")):
            with self.subTest(a=a, b=b):
                document = _case()
                document["params"]["Pcu"]["palette"]["temp_basis"] = a
                document["params"]["R_phase"]["palette"]["temp_basis"] = b
                issue, = _issues(_audit(document), "V3_palette_mix")
                self.assertEqual(issue["detail"], {"field": "temp_basis"})

    def test_rms_peak_conflict_remains_when_celsius_suffixes_match(self):
        document = _case()
        document["params"]["Pcu"]["palette"]["temp_basis"] = "20C"
        document["params"]["R_phase"]["palette"]["temp_basis"] = "20℃"
        document["params"]["I_rms"]["palette"]["current_basis"] = "rms"
        document["params"]["I_peak"] = _parameter(2.8284271247461903, "A", current_basis="peak")
        issue, = _issues(_audit(document), "V3_palette_mix")
        self.assertEqual(issue["detail"], {"field": "current_basis"})

    def test_duplicate_declarations_preserve_all_original_records(self):
        document = _case()
        document["params"]["Tw"] = _parameter(40, "C", temp_basis="20°C")
        document["reported"] = {"Tw": _parameter(40, "C", temp_basis="20℃")}
        document["_ai_reported"] = {"Tw": _parameter(40, "C", temp_basis="20C")}
        original = deepcopy(document)
        matching = _audit(document)
        self.assertEqual(_issues(matching, "V3_palette_mix"), [])
        declarations = matching["engineering_audit"]["declarations"]["Tw"]
        self.assertEqual({item["path"]: item["record"] for item in declarations},
                         {f"{section}.Tw": original[section]["Tw"]
                          for section in ("params", "reported", "_ai_reported")})
        for field, value, expected in (("temp_basis", "20.1℃", ["temp_basis"]),
                                       ("current_basis", "peak", ["current_basis"]),
                                       ("value", 41, ["value"])):
            with self.subTest(field=field):
                altered = deepcopy(document)
                if field == "value":
                    altered["reported"]["Tw"]["value"] = value
                else:
                    altered["params"]["Tw"]["palette"][field] = "20°C" if field == "temp_basis" else "rms"
                    altered["reported"]["Tw"]["palette"][field] = value
                issue, = _issues(_audit(altered), "V3_palette_mix")
                self.assertEqual(issue["detail"]["conflicts"], expected)

    def test_domain_union_runs_for_same_celsius_number_but_not_other_basis(self):
        document = _case()
        document["params"]["Pcu"]["palette"]["temp_basis"] = "20C"
        for label in ("20C", "20°C", "20℃", "20.1℃", "20K", None):
            with self.subTest(label=label):
                domain = {"interval": [4, 6]}
                if label is not None:
                    domain["temp_basis"] = label
                document["domain"] = {"Pcu": domain}
                result = _audit(document)
                if label in ("20C", "20°C", "20℃"):
                    self.assertEqual(_issues(result, "P2_temp_basis"), [])
                    issue, = _issues(result, "D1_out_of_domain")
                    self.assertEqual(issue["detail"], {"target": [3, 3], "domain": [4, 6]})
                else:
                    issue, = _issues(result, "P2_temp_basis")
                    self.assertEqual(issue["detail"], {"params_temp_basis": "20C", "domain_temp_basis": label})
                    self.assertEqual(_issues(result, "D1_out_of_domain"), [])

    def test_c2b_direct_and_formal_entry_use_same_celsius_label_rule(self):
        fields = {"R_phase": _parameter(.024, "Ohm", temp_basis="-20.50°C", winding_constraint="fixed_wire"),
                  "R_ref": _parameter(.018, "Ohm", temp_basis="-20.50C"),
                  "N_series": _parameter(8, "turns"), "N_ref": _parameter(6, "turns")}
        criterion = "C2b_turn_scaling_R"
        same_spelling = deepcopy(fields)
        same_spelling["R_ref"]["palette"]["temp_basis"] = "-20.50°C"
        expected, _ = audit_electromagnetic_chain(same_spelling)
        for label in ("-20.50C", "-20.50℃", "-20.51℃", "-20.5℃", "-20.50K"):
            with self.subTest(label=label):
                fields["R_ref"]["palette"]["temp_basis"] = label
                direct, findings = audit_electromagnetic_chain(fields)
                document = _case()
                document["params"].pop("I_rms")
                document["params"].update(fields)
                formal = _audit(document)
                if label in ("-20.50C", "-20.50℃"):
                    self.assertEqual(findings, [])
                    self.assertEqual(direct["details"][criterion], expected["details"][criterion])
                    self.assertIn(criterion, direct["checks_run"])
                    self.assertIn(criterion, formal["consistency"]["checks_run"])
                else:
                    self.assertNotIn(criterion, direct["checks_run"])
                    self.assertNotIn(criterion, formal["consistency"]["checks_run"])
                    self.assertEqual([item.code for item in findings], ["C2_turn_scaling_mismatch"])
