"""用合成序列核对同一份导出内的错位抽样。"""
from copy import deepcopy
from decimal import Inexact, ROUND_UP, localcontext
from fractions import Fraction
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from mdca.em_waveform import WaveformEvidenceError, describe_em_sampling_offsets


def _raw(angles, torque):
    return ("[[" + ",".join(map(str, angles)) + "],[" + ",".join(map(str, torque)) + "]]").encode("utf-8")


def _declaration(**overrides):
    return {
        "quantity": "TorqueVW", "torque_unit": "N·m", "angle_axis": "mechanical_deg",
        "span_deg": 4, "endpoint_included": False, "rpm": 120, "slots": 12, "poles": 8,
        "run_id": "RUN-SYN-01", "evidence_id": "TRACE-SYN-01",
        "same_run_confirmed": True, "basis_confirmed": True, **overrides,
    }


def _trace(angles, torque, stride=2, **overrides):
    raw = _raw(angles, torque)
    return describe_em_sampling_offsets(raw, sha256(raw).hexdigest(), _declaration(**overrides), stride)


class EMSamplingOffsetsTests(unittest.TestCase):
    def assert_error(self, raw, digest, declaration, stride, code):
        with self.assertRaises(WaveformEvidenceError) as caught:
            describe_em_sampling_offsets(raw, digest, declaration, stride)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)

    def test_equal_stride_can_reverse_between_offsets_without_ranking_output(self):
        a = _trace(range(4), [0, -3, 2, 3])
        b = _trace(range(4), [0, -2, 5, 2])
        self.assertEqual([r["half_open"]["peak_to_peak_exact_Nm"] for r in (a, b)], ["6", "7"])
        self.assertEqual([r["peak_to_peak_exact_Nm"] for r in a["offsets"]], ["2", "6"])
        self.assertEqual([r["peak_to_peak_exact_Nm"] for r in b["offsets"]], ["5", "4"])
        self.assertEqual([r["undercount_vs_half_open_exact_Nm"] for r in a["offsets"]], ["4", "0"])
        self.assertEqual([r["undercount_vs_half_open_exact_Nm"] for r in b["offsets"]], ["2", "3"])
        self.assertEqual(a["spread"], {"min_peak_to_peak_exact_Nm": "2", "max_peak_to_peak_exact_Nm": "6",
                                       "span_exact_Nm": "4", "min_offsets": [0], "max_offsets": [1]})
        self.assertEqual(a["scope"]["sampling_basis"], "same_exported_half_open_samples")
        self.assertFalse(a["scope"]["continuous_peak_estimated"])
        self.assertFalse(a["scope"]["convergence_assessed"])
        self.assertFalse(a["scope"]["software_MsVw_substituted"])
        self.assertEqual(a["full"], {key: a["half_open"][key] for key in ("first", "last", "point_count")})
        json.dumps(a, allow_nan=False)

    def test_reverse_direction_uses_original_indices_and_excludes_the_right_endpoint(self):
        result = _trace([4, 3, 2, 1, 0], [1, 3, 1, 3, 99], endpoint_included=True)
        self.assertEqual(result["sampling"]["axis_direction"], "decreasing")
        self.assertEqual(result["full"]["first"], {"sample_index": 0, "angle_deg_exact": "4", "torque_Nm_exact": "1"})
        self.assertEqual(result["full"]["last"], {"sample_index": 4, "angle_deg_exact": "0", "torque_Nm_exact": "99"})
        self.assertEqual(result["full"]["point_count"], 5)
        self.assertEqual(result["half_open"]["last"]["sample_index"], 3)
        self.assertEqual(result["half_open"]["point_count"], 4)
        self.assertEqual(result["half_open"]["peak_to_peak_exact_Nm"], "2")
        self.assertEqual(result["half_open"]["maximum"],
                         {"sample_index": 1, "angle_deg_exact": "3", "torque_Nm_exact": "3", "tie_count": 2})
        for offset, phase in enumerate(result["offsets"]):
            self.assertEqual(phase["offset"], offset)
            self.assertEqual(phase["first"]["sample_index"], offset)
            self.assertEqual(phase["last"]["sample_index"], offset + 2)
            self.assertEqual(phase["minimum"], {**phase["first"], "tie_count": 2})
            self.assertEqual(phase["maximum"], phase["minimum"])
            self.assertEqual(phase["peak_to_peak_exact_Nm"], "0")
        self.assertEqual(result["spread"]["min_offsets"], [0, 1])
        self.assertEqual(result["spread"]["max_offsets"], [0, 1])

    def test_stride_three_and_declared_electrical_angle_domain_are_explicit(self):
        result = _trace([-6, -4, -2, 0, 2, 4], [5, 0, -4, 0, 1, 4],
                        stride=3, span_deg=12, angle_axis="electrical_deg", quantity="CoggingTorqueVW")
        self.assertEqual(result["declaration"]["angle_axis"], "electrical_deg")
        self.assertEqual(result["declaration"]["quantity"], "CoggingTorqueVW")
        self.assertEqual(result["sampling"]["mechanical_span_deg_exact"], "3")
        self.assertEqual(result["sampling"]["step_deg"], 2)
        self.assertEqual(result["unit"], "N·m")
        self.assertEqual([phase["first"]["angle_deg_exact"] for phase in result["offsets"]], ["-6", "-4", "-2"])
        self.assertEqual([phase["last"]["sample_index"] for phase in result["offsets"]], [3, 4, 5])
        self.assertEqual([phase["peak_to_peak_exact_Nm"] for phase in result["offsets"]], ["5", "1", "8"])

    def test_exact_angles_and_range_preserve_values_below_float_resolution(self):
        angles = ["999999999.9999999990", "999999999.99999999925",
                  "999999999.9999999995", "999999999.99999999975"]
        with localcontext() as context:
            context.prec = 3
            context.rounding = ROUND_UP
            context.traps[Inexact] = True
            result = _trace(angles, [0, "-1e-240", "1e12", "1e12"], span_deg=1e-9)
        self.assertEqual(result["sampling"]["first_angle_deg"], result["sampling"]["last_angle_deg"])
        self.assertEqual(result["full"]["first"]["angle_deg_exact"], "999999999.999999999")
        self.assertEqual(result["offsets"][1]["last"]["angle_deg_exact"], angles[-1])
        self.assertEqual(result["half_open"]["maximum"]["sample_index"], 2)
        self.assertEqual(result["half_open"]["maximum"]["tie_count"], 2)
        unit = Fraction(1, 10**240)
        self.assertEqual(Fraction(result["half_open"]["peak_to_peak_exact_Nm"]), 10**12 + unit)
        self.assertEqual(Fraction(result["offsets"][0]["undercount_vs_half_open_exact_Nm"]), unit)
        self.assertEqual(Fraction(result["spread"]["span_exact_Nm"]), unit)

    def test_stride_is_bounded_and_must_divide_half_open_points(self):
        raw = _raw(range(4), [0, 1, 2, 3])
        digest = sha256(raw).hexdigest()
        for stride in (True, 2.0, "2", 0, 1, -2, 65):
            with self.subTest(stride=stride):
                self.assert_error(raw, digest, _declaration(), stride, "invalid_sampling_offset_stride")
        for stride in (3, 4, 8):
            with self.subTest(stride=stride):
                self.assert_error(raw, digest, _declaration(), stride, "sampling_offset_stride_incompatible")
        full = _trace(range(129), range(129), stride=64, endpoint_included=True, span_deg=128)
        self.assertEqual(len(full["offsets"]), 64)
        self.assertTrue(all(phase["point_count"] == 2 for phase in full["offsets"]))
        self.assertEqual(full["offsets"][-1]["last"]["sample_index"], 127)

    def test_raw_binding_grid_and_declaration_errors_do_not_echo_inputs(self):
        raw = _raw([0, 1, 2, 3], [0, 1, 2, 3])
        digest = sha256(raw).hexdigest()
        irregular = _raw([0, 1, 2, 3.5], [0, 1, 2, 3])
        invalid = b'[[0,1,2,3],[0,1,"C:/PRIVATE",3]]'
        for data, checksum, declaration, code in (
            (raw, "0"*64, _declaration(), "waveform_sha256_mismatch"),
            (raw, "C:/PRIVATE", _declaration(), "invalid_waveform_sha256"),
            (raw, digest, _declaration(run_id="C:/PRIVATE"), "invalid_public_waveform_reference"),
            (raw, digest, _declaration(basis_confirmed=False), "waveform_source_or_basis_unconfirmed"),
            (irregular, sha256(irregular).hexdigest(), _declaration(), "waveform_grid_not_uniform_or_span_mismatch"),
            (invalid, sha256(invalid).hexdigest(), _declaration(), "invalid_waveform_number"),
        ):
            with self.subTest(code=code):
                self.assert_error(data, checksum, declaration, 2, code)

    def test_receipt_preserves_declaration_and_has_no_spectrum_or_mutable_alias(self):
        raw = _raw(range(4), [1, 1, 1, 1])
        digest = sha256(raw).hexdigest()
        declaration = _declaration()
        original = deepcopy(declaration)
        with patch("mdca.em_waveform._orders", side_effect=AssertionError("旁证不应计算频谱")):
            result = describe_em_sampling_offsets(raw, digest.upper(), declaration, 2)
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(result["declaration"], original)
        self.assertNotIn("orders", result)
        self.assertEqual(result["spread"]["span_exact_Nm"], "0")
        declaration["rpm"] = 1
        self.assertEqual(result["declaration"], original)


if __name__ == "__main__":
    unittest.main()
