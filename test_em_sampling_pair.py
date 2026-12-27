"""粗细采样对照仅使用合成角度和转矩。"""
from copy import deepcopy
from decimal import Inexact, ROUND_UP, localcontext
from hashlib import sha256
import json
import subprocess
import sys
import unittest

from mdca.em_waveform import WaveformEvidenceError, audit_em_waveform, compare_em_sampling


def _side(label, angles, torque, **declaration):
    # 数值直接写为 JSON 字面量，以便覆盖小于浮点分辨率的变动。
    angle_text = ",".join(map(str, angles))
    torque_text = ",".join(map(str, torque))
    raw = f"[[{angle_text}],[{torque_text}]]".encode("utf-8")
    return {
        "raw": raw, "sha256": sha256(raw).hexdigest(),
        "declaration": {
            "quantity": "TorqueVW", "torque_unit": "N·m", "angle_axis": "mechanical_deg",
            "span_deg": 4, "endpoint_included": True, "rpm": 120, "slots": 12, "poles": 8,
            "run_id": f"RUN-{label}", "evidence_id": f"CURVE-{label}",
            "same_run_confirmed": True, "basis_confirmed": True, **declaration,
        },
    }


def _pair():
    return (
        _side("A", [0, 2, 4], [0, 10, 0]),
        _side("B", [0, 1, 2, 3, 4], [0, -2, 7, 12, 1]),
    )


def _binding(coarse, fine, **overrides):
    return {
        "coarse_sha256": coarse["sha256"], "fine_sha256": fine["sha256"],
        "evidence_ref": "PAIR-LAB-01", "same_design": True, "same_operating_point": True,
        "same_mesh": True, "same_angle_reference": True, **overrides,
    }


class EMSamplingPairTest(unittest.TestCase):
    def assert_error(self, coarse, fine, binding, code):
        with self.assertRaises(WaveformEvidenceError) as caught:
            compare_em_sampling(coarse, fine, binding)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)

    def test_signed_changes_separate_common_and_added_angles(self):
        coarse, fine = _pair()
        binding = _binding(coarse, fine, coarse_sha256=coarse["sha256"].upper())
        result = compare_em_sampling(coarse, fine, binding)
        self.assertEqual(result["step_ratio"], 2)
        self.assertEqual(result["unit"], "N·m")
        self.assertEqual(result["evidence_ref"], "PAIR-LAB-01")
        self.assertEqual(result["coarse"]["sha256"], coarse["sha256"])
        self.assertEqual(result["fine"]["sha256"], fine["sha256"])
        self.assertEqual(result["coarse"]["run_id"], "RUN-A")
        self.assertEqual(result["fine"]["evidence_id"], "CURVE-B")
        self.assertEqual(result["scope"]["condition_basis"], "declared_only")
        self.assertEqual(result["scope"]["angle_alignment"], "exact_exported_decimal")
        expected = {
            "coarse_full_peak_to_peak": "10",
            "fine_common_peak_to_peak": "7",
            "fine_full_peak_to_peak": "14",
            "common_angle_change": "-3",
            "added_angle_increment": "7",
            "total_change": "4",
            "common_angle_max_abs_point_difference": "3",
        }
        self.assertEqual(result["metrics"]["exact"], expected)
        self.assertEqual({key: result["metrics"][key] for key in expected},
                         {key: float(value) for key, value in expected.items()})
        json.dumps(result, allow_nan=False)

    def test_descending_half_open_zero_point_difference_and_ratio_three(self):
        coarse = _side("A", [4, 2], [3, 7], endpoint_included=False)
        fine = _side("B", [4, "3.333333333333333", "2.666666666666667", 2,
                           "1.333333333333333", "0.666666666666667"],
                     [3, 8, 5, 7, 2, 4], endpoint_included=False)
        result = compare_em_sampling(coarse, fine, _binding(coarse, fine))
        self.assertEqual(result["step_ratio"], 3)
        self.assertEqual(result["coarse"]["sampling"]["axis_direction"], "decreasing")
        self.assertEqual(result["coarse"]["sampling"]["half_open_points"], 2)
        self.assertEqual(result["fine"]["sampling"]["half_open_points"], 6)
        exact = result["metrics"]["exact"]
        self.assertEqual(exact["fine_common_peak_to_peak"], "4")
        self.assertEqual(exact["added_angle_increment"], "2")
        self.assertEqual(exact["common_angle_max_abs_point_difference"], "0")

    def test_included_endpoint_contributes_to_common_range_and_point_difference(self):
        coarse = _side("A", [0, 2, 4], [1, 3, 6])
        fine = _side("B", ["0.0", 1, "2.00", 3, "4.000"], [1, 3, 2, 2, 7])
        result = compare_em_sampling(coarse, fine, _binding(coarse, fine))
        self.assertEqual(result["coarse"]["sampling"]["half_open_points"], 2)
        self.assertEqual(result["metrics"]["exact"]["fine_common_peak_to_peak"], "6")
        self.assertEqual(result["metrics"]["exact"]["common_angle_change"], "1")
        self.assertEqual(result["metrics"]["exact"]["common_angle_max_abs_point_difference"], "1")

    def test_decimal_differences_precede_projection_and_ignore_caller_context(self):
        coarse = _side("A", [0, 2, 4], [0, "99999999999.0000000000002", 0])
        fine = _side("B", [0, 1, 2, 3, 4], [0, 1, "99999999999.0000000000001", 2, 0])
        binding = _binding(coarse, fine)
        result = compare_em_sampling(coarse, fine, binding)
        with localcontext() as context:
            context.prec = 3
            context.rounding = ROUND_UP
            context.traps[Inexact] = True
            self.assertEqual(compare_em_sampling(coarse, fine, binding), result)
        metrics = result["metrics"]
        self.assertEqual(metrics["coarse_full_peak_to_peak"], metrics["fine_full_peak_to_peak"])
        self.assertEqual(metrics["total_change"], -1e-13)
        self.assertEqual(metrics["exact"]["total_change"], "-0.0000000000001")
        self.assertEqual(metrics["exact"]["common_angle_max_abs_point_difference"], "0.0000000000001")
        self.assertEqual(metrics["exact"]["added_angle_increment"], "0")

    def test_waveform_entrypoints_ignore_decimal_defaults_set_before_import(self):
        program = """
from decimal import DefaultContext, Inexact, InvalidOperation, Rounded, getcontext
from hashlib import sha256
import json
import sys

active = getcontext()
if sys.argv[1] == "restricted":
    DefaultContext.traps[Inexact] = DefaultContext.traps[Rounded] = True
    DefaultContext.flags[Inexact] = True
    active.traps[Inexact] = active.traps[Rounded] = True
    active.traps[InvalidOperation] = False
    active.flags[Rounded] = True
saved_default, saved_active = repr(DefaultContext), repr(active)

from mdca.em_waveform import (WaveformEvidenceError, audit_em_waveform, compare_em_sampling,
                              describe_em_sampling_offsets)
from test_em_sampling_pair import _binding, _side

def side(label, points):
    angles = [round(15 * i / points, 14) for i in range(points)]
    return _side(label, angles, [i / 100 for i in range(points)], span_deg=15, endpoint_included=False)

coarse, fine = side("A", 9), side("B", 18)
receipts = [
    audit_em_waveform(coarse["raw"], coarse["sha256"], coarse["declaration"]),
    compare_em_sampling(coarse, fine, _binding(coarse, fine)),
    describe_em_sampling_offsets(fine["raw"], fine["sha256"], fine["declaration"], 2),
]
bad = b"[[0,2],[0,1e99999999999999999999999999999999]]"
try:
    audit_em_waveform(bad, sha256(bad).hexdigest(), coarse["declaration"])
except WaveformEvidenceError as exc:
    assert exc.code == "invalid_waveform_number"
else:
    raise AssertionError("invalid waveform number was accepted")
assert (repr(DefaultContext), repr(getcontext())) == (saved_default, saved_active)
print(json.dumps(receipts, allow_nan=False))
"""
        receipts = []
        for settings in ("standard", "restricted"):
            with self.subTest(settings=settings):
                result = subprocess.run([sys.executable, "-B", "-c", program, settings],
                                        capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", errors="replace"))
                receipts.append(result.stdout)
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0], receipts[1])
        audit, pair, offsets = json.loads(receipts[0])
        self.assertEqual(audit["sampling"]["half_open_points"], 9)
        self.assertEqual(pair["step_ratio"], 2)
        self.assertEqual(offsets["half_open"]["point_count"], 18)

    def test_exact_alignment_refuses_offsets_including_wrapped_angles(self):
        coarse, _ = _pair()
        variants = (
            [0, 1, "2.000000000000000000001", 3, 4],
            [0, 1, 2, 3, "4.000000000000000000001"],
            [360, 361, 362, 363, 364],
        )
        for angles in variants:
            with self.subTest(angles=angles):
                fine = _side("B", angles, [0, -2, 7, 12, 1])
                audit_em_waveform(fine["raw"], fine["sha256"], fine["declaration"])
                self.assert_error(coarse, fine, _binding(coarse, fine), "sampling_angles_mismatch")

    def test_rejects_non_nested_grid_or_same_density(self):
        coarse = _side("A", [0, 2, 4], [0, 10, 0])
        for angles in ([0, 2, 4], [0, "1.333333333333333", "2.666666666666667", 4]):
            with self.subTest(angles=angles):
                fine = _side("B", angles, range(len(angles)))
                self.assert_error(coarse, fine, _binding(coarse, fine), "sampling_grid_not_nested")

    def test_comparison_declarations_must_match(self):
        coarse, _ = _pair()
        variants = (
            ([0, 1, 2, 3, 4], {"rpm": 121}),
            ([0, 1, 2, 3, 4], {"slots": 15}),
            ([0, 1, 2, 3, 4], {"poles": 10}),
            ([0, 1, 2, 3, 4], {"angle_axis": "electrical_deg"}),
            ([0, 1, 2, 3, 4], {"quantity": "CoggingTorqueVW"}),
            ([0, 1, 2, 3, 4, 5], {"span_deg": 5}),
            ([0, 1, 2, 3], {"endpoint_included": False}),
            ([4, 3, 2, 1, 0], {}),
        )
        for angles, declaration in variants:
            with self.subTest(angles=angles, declaration=declaration):
                fine = _side("B", angles, range(len(angles)), **declaration)
                self.assert_error(coarse, fine, _binding(coarse, fine), "sampling_declarations_mismatch")

    def test_binding_has_fixed_fields_valid_reference_and_strict_confirmation(self):
        coarse, fine = _pair()
        for ref in ("D:/private/ref.json", "NOT-YET-CONFIRMED", "NO-SOURCE", None):
            with self.subTest(ref=ref):
                self.assert_error(coarse, fine, _binding(coarse, fine, evidence_ref=ref),
                                  "invalid_sampling_binding")
        for key in ("same_design", "same_operating_point", "same_mesh", "same_angle_reference"):
            for value in (False, 1, "true"):
                with self.subTest(key=key, value=value):
                    self.assert_error(coarse, fine, _binding(coarse, fine, **{key: value}),
                                      "sampling_context_unconfirmed")
        malformed = _binding(coarse, fine, private_path="D:/private/ref.json")
        self.assert_error(coarse, fine, malformed, "invalid_sampling_binding")
        self.assert_error(coarse, fine, None, "invalid_sampling_binding")

    def test_digest_and_public_identifiers_cannot_be_reused_or_swapped(self):
        coarse, fine = _pair()
        self.assert_error(coarse, fine, _binding(fine, coarse), "sampling_binding_mismatch")
        self.assert_error(coarse, fine, _binding(coarse, fine, coarse_sha256="NO-DATA"),
                          "invalid_sampling_binding")
        for key in ("run_id", "evidence_id"):
            repeated = deepcopy(fine)
            repeated["declaration"][key] = coarse["declaration"][key]
            self.assert_error(coarse, repeated, _binding(coarse, repeated), "sampling_identity_reused")
            self.assert_error(coarse, fine, _binding(coarse, fine, evidence_ref=fine["declaration"][key]),
                              "sampling_identity_reused")
        repeated = {**coarse, "declaration": fine["declaration"]}
        self.assert_error(coarse, repeated, _binding(coarse, repeated), "sampling_identity_reused")

    def test_side_contract_and_existing_byte_binding(self):
        coarse, fine = _pair()
        self.assert_error({**coarse, "private": "D:/private/ref.json"}, fine, _binding(coarse, fine),
                          "invalid_sampling_side")
        self.assert_error({**coarse, "raw": "/private/ref.json"}, fine, _binding(coarse, fine),
                          "expected_waveform_bytes")
        self.assert_error({**coarse, "raw": coarse["raw"] + b" "}, fine, _binding(coarse, fine),
                          "waveform_sha256_mismatch")
        bad_units = _side("B", [0, 1, 2, 3, 4], [0, 1, 2, 3, 4], torque_unit="mN·m")
        self.assert_error(coarse, bad_units, _binding(coarse, bad_units), "unsupported_waveform_quantity_or_unit")

    def test_caller_inputs_and_existing_entry_are_stable(self):
        coarse, fine = _pair()
        binding = _binding(coarse, fine, evidence_ref="LAB-NO-DATA-01")
        original = deepcopy((coarse, fine, binding))
        initial_audit = audit_em_waveform(coarse["raw"], coarse["sha256"], coarse["declaration"])
        result = compare_em_sampling(coarse, fine, binding)
        result["coarse"]["sampling"]["half_open_points"] = None
        self.assertEqual((coarse, fine, binding), original)
        self.assertEqual(audit_em_waveform(coarse["raw"], coarse["sha256"], coarse["declaration"]), initial_audit)


    def test_receipt_preserves_shared_conditions_and_exact_mechanical_span(self):
        coarse = _side("A", [0, 2, 4], [0, 4, 3], angle_axis="electrical_deg")
        fine = _side("B", [0, 1, 2, 3, 4], [0, 2, 3, 2, 5], angle_axis="electrical_deg")
        binding = _binding(coarse, fine, fine_sha256=fine["sha256"].upper())
        original = json.loads(json.dumps(compare_em_sampling(coarse, fine, binding), allow_nan=False))
        scope = original["scope"]
        self.assertEqual(scope["mechanical_span_deg_exact"], "1")
        self.assertEqual(scope["sha256_scope"], "raw_waveform_bytes")
        self.assertEqual(scope["source_identity_basis"], "declared_only")
        self.assertEqual(original["binding"], _binding(coarse, fine))
        for label, side in (("coarse", coarse), ("fine", fine)):
            self.assertEqual(original[label]["declaration"], side["declaration"])
            self.assertEqual(original[label]["sha256"], sha256(side["raw"]).hexdigest())

        for field, value in (("poles", 16), ("rpm", 240), ("slots", 24)):
            with self.subTest(field=field):
                variant = [
                    {**side, "declaration": {**side["declaration"], field: value}}
                    for side in (coarse, fine)
                ]
                result = json.loads(json.dumps(compare_em_sampling(*variant, binding), allow_nan=False))
                self.assertNotEqual(result, original)
                self.assertEqual(result["scope"][field], value)
                self.assertEqual(result["scope"]["mechanical_span_deg_exact"], "1/2" if field == "poles" else "1")
                self.assertEqual(result["metrics"], original["metrics"])
                self.assertEqual(result["binding"], original["binding"])
                for label, side in zip(("coarse", "fine"), variant):
                    self.assertEqual(result[label]["sha256"], original[label]["sha256"])
                    self.assertEqual(result[label]["declaration"], side["declaration"])
                    single = audit_em_waveform(side["raw"], side["sha256"], side["declaration"])
                    self.assertEqual(result["scope"]["mechanical_span_deg_exact"],
                                     single["sampling"]["mechanical_span_deg_exact"])

    def test_saved_receipt_has_no_mutable_input_references(self):
        coarse, fine = _pair()
        binding = _binding(coarse, fine)
        result = compare_em_sampling(coarse, fine, binding)
        original = deepcopy(result)
        coarse["declaration"]["rpm"] = 480
        fine["declaration"]["evidence_id"] = "CHANGED-EVIDENCE"
        binding["same_mesh"] = False
        binding["evidence_ref"] = "CHANGED-PUBLIC"
        self.assertEqual(result, original)

    def test_declared_run_and_evidence_identifiers_have_separate_namespaces(self):
        coarse, fine = _pair()
        fine["declaration"]["run_id"] = coarse["declaration"]["evidence_id"]
        fine["declaration"]["evidence_id"] = coarse["declaration"]["run_id"]
        result = compare_em_sampling(coarse, fine, _binding(coarse, fine))
        self.assertEqual(result["coarse"]["run_id"], result["fine"]["evidence_id"])
        self.assertEqual(result["coarse"]["evidence_id"], result["fine"]["run_id"])



if __name__ == "__main__":
    unittest.main()
