"""只用合成序列核对波形声明、角网格和单边 DFT。"""
from decimal import Decimal, localcontext
from hashlib import sha256
import json
from math import cos, radians, sqrt, tau
import unittest

from mdca.em_waveform import WaveformEvidenceError, audit_em_waveform


def _declaration(**replacements):
    fields = {"quantity": "TorqueVW", "torque_unit": "N·m", "angle_axis": "electrical_deg",
              "span_deg": 360, "endpoint_included": True, "rpm": 120, "slots": 12, "poles": 8,
              "evidence_id": "CURVE-001", "run_id": "SOURCE-001",
              "same_run_confirmed": True, "basis_confirmed": True}
    return fields | replacements


def _raw(angles, torque):
    return json.dumps([angles, torque], separators=(",", ":")).encode("utf-8")


def _wave(points, span, *, first=0, direction=1, endpoint=True, dc=0, harmonics=()):
    size = points + endpoint
    angles = [first + direction * i * span / points for i in range(size)]
    torque = [dc + sum(peak * cos(direction * tau * k * i / points + radians(phase))
                       for k, peak, phase in harmonics) for i in range(size)]
    return angles, torque


def _audit(raw, declaration):
    return audit_em_waveform(raw, sha256(raw).hexdigest(), declaration)


class EMWaveformTest(unittest.TestCase):
    def assert_error(self, raw, declaration, code):
        with self.assertRaises(WaveformEvidenceError) as caught:
            _audit(raw, declaration)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)

    def test_loaded_360_electrical_degrees_use_bin_six_and_half_open_statistics(self):
        angles, torque = _wave(120, 360, first=37, dc=10, harmonics=((6, 2, 36),))
        torque[-1] = 15
        raw = _raw(angles, torque)
        declaration = _declaration()
        result = audit_em_waveform(raw, sha256(raw).hexdigest().upper(), declaration)
        self.assertEqual(result["sha256"], sha256(raw).hexdigest())
        self.assertEqual(result["declaration"], declaration)
        self.assertIsNot(result["declaration"], declaration)
        sample = result["sampling"]
        self.assertEqual(sample["input_points"], 121)
        self.assertEqual(sample["half_open_points"], 120)
        self.assertEqual(sample["mechanical_span_deg_exact"], "90")
        self.assertEqual(sample["step_deg"], 3)
        self.assertEqual(sample["first_angle_deg"], 37)
        self.assertEqual(result["endpoint_last_minus_first_Nm"], torque[-1] - torque[0])
        metrics = result["metrics"]
        self.assertEqual(metrics["full_peak_to_peak_Nm"], 7)
        self.assertEqual(metrics["half_open_peak_to_peak_Nm"], 4)
        self.assertAlmostEqual(metrics["half_open_mean_Nm"], 10)
        self.assertAlmostEqual(metrics["half_open_ac_rms_Nm"], sqrt(2))
        self.assertAlmostEqual(metrics["full_peak_to_peak_over_half_open_mean_pct"], 70)
        rows = result["orders"]
        self.assertEqual([row["dft_bin"] for row in rows], [6, 12, 18])
        self.assertEqual([row["mechanical_order"] for row in rows], [24, 48, 72])
        self.assertEqual([row["frequency_Hz"] for row in rows], [48, 96, 144])
        self.assertAlmostEqual(rows[0]["one_sided_peak_Nm"], 2)
        self.assertAlmostEqual(rows[0]["start_cosine_phase_deg"], 36)
        self.assertIsNone(rows[1]["start_cosine_phase_deg"])
        self.assertFalse(result["scope"]["periodicity_independently_confirmed"])
        self.assertFalse(result["scope"]["shared_angle_zero_confirmed"])
        self.assertFalse(result["scope"]["software_MsVw_substituted"])
        self.assertTrue(result["scope"]["spectral_leakage_possible"])
        serialized = json.dumps(result, ensure_ascii=False, allow_nan=False)
        self.assertNotIn(json.dumps(angles), serialized)
        self.assertNotIn(json.dumps(torque), serialized)

    def test_cogging_30_mechanical_degrees_use_bin_two_and_no_loaded_percentage(self):
        tones = ((2, 0.2, -60), (4, 0.1, 19), (6, 0.05, -75))
        angles, torque = _wave(240, 30, first=-4, dc=0.5, harmonics=tones)
        result = _audit(_raw(angles, torque), _declaration(
            quantity="CoggingTorqueVW", angle_axis="mechanical_deg", span_deg=30))
        self.assertEqual(result["sampling"]["half_open_points"], 240)
        self.assertAlmostEqual(result["endpoint_last_minus_first_Nm"], 0.0, places=14)
        metrics = result["metrics"]
        self.assertAlmostEqual(metrics["half_open_mean_Nm"], 0.5)
        self.assertAlmostEqual(metrics["half_open_ac_rms_Nm"], sqrt((.2**2 + .1**2 + .05**2) / 2))
        self.assertIsNone(metrics["full_peak_to_peak_over_half_open_mean_pct"])
        self.assertEqual(metrics["percentage_unavailable_reason"], "not_loaded_torque")
        self.assertEqual([row["dft_bin"] for row in result["orders"]], [2, 4, 6])
        for row, (k, peak, phase) in zip(result["orders"], tones):
            self.assertEqual(row["dft_bin"], k)
            self.assertAlmostEqual(row["one_sided_peak_Nm"], peak, places=12)
            self.assertAlmostEqual(row["start_cosine_phase_deg"], phase, places=10)
        self.assertEqual(result["orders"][0]["frequency_Hz"], 48)

    def test_endpoint_absence_and_sequence_direction_are_explicit(self):
        for direction in (1, -1):
            angles, torque = _wave(120, 360, first=11, direction=direction, endpoint=False, dc=10,
                                   harmonics=((6, 2, 40),))
            raw = _raw(angles, torque)
            with self.subTest(direction=direction):
                result = _audit(raw, _declaration(endpoint_included=False))
                self.assertEqual(result["sampling"]["step_deg"], 3 * direction)
                self.assertEqual(result["sampling"]["axis_direction"], "increasing" if direction == 1 else "decreasing")
                self.assertIsNone(result["endpoint_last_minus_first_Nm"])
                self.assertAlmostEqual(result["orders"][0]["start_cosine_phase_deg"], direction * 40)
                self.assert_error(raw, _declaration(endpoint_included=True), "waveform_grid_not_uniform_or_span_mismatch")

    def test_fractional_bin_and_nyquist_are_not_repaired(self):
        for span in (350, 359.9999999999):
            angles, torque = _wave(120, span, dc=10)
            result = _audit(_raw(angles, torque), _declaration(span_deg=span))
            for row in result["orders"]:
                self.assertIn("/", row["requested_bin_exact"])
                self.assertEqual(row["unavailable_reason"], "non_integral_dft_bin")
                self.assertIsNone(row["one_sided_peak_Nm"])
        for count in (12, 13):
            angles, torque = _wave(count, 360, dc=5, harmonics=((6, 1, 20),))
            result = _audit(_raw(angles, torque), _declaration())
            row = result["orders"][0]
            self.assertEqual(row["dft_bin"], 6)
            if count == 12:
                self.assertEqual(row["unavailable_reason"], "at_or_above_nyquist")
                self.assertIsNone(row["one_sided_peak_Nm"])
            else:
                self.assertIsNone(row["unavailable_reason"])
                self.assertAlmostEqual(row["one_sided_peak_Nm"], 1)
            self.assertEqual(result["orders"][1]["unavailable_reason"], "at_or_above_nyquist")

    def test_zero_amplitude_and_nonpositive_loaded_mean_have_no_phase_or_percentage(self):
        for offset in (0, -3, 5):
            angles, torque = _wave(120, 360, dc=offset)
            result = _audit(_raw(angles, torque), _declaration(rpm=0))
            metrics = result["metrics"]
            self.assertEqual(metrics["half_open_ac_rms_Nm"], 0)
            self.assertEqual(metrics["full_peak_to_peak_over_half_open_mean_pct"], 0 if offset > 0 else None)
            for row in result["orders"]:
                self.assertEqual(row["frequency_Hz"], 0)
                self.assertEqual(row["one_sided_peak_Nm"], 0)
                self.assertIsNone(row["start_cosine_phase_deg"])
                self.assertEqual(row["phase_unavailable_reason"], "zero_amplitude")

    def test_decimal_centering_retains_small_ripple_on_large_dc_and_is_context_independent(self):
        values = ("1000000000.00000000000001", "1000000000", "999999999.99999999999999", "1000000000")
        angles = ",".join(str(i * 15) for i in range(25))
        raw = f"[[{angles}],[{','.join(values[i % 4] for i in range(25))}]]".encode("utf-8")
        report = _audit(raw, _declaration())
        self.assertEqual(report["metrics"]["half_open_peak_to_peak_Nm"], 2e-14)
        self.assertAlmostEqual(report["metrics"]["half_open_ac_rms_Nm"] / 1e-14, sqrt(0.5))
        self.assertAlmostEqual(report["orders"][0]["one_sided_peak_Nm"] / 1e-14, 1)
        self.assertEqual(report["orders"][0]["start_cosine_phase_deg"], 0)
        with localcontext() as context:
            context.prec = 3
            self.assertEqual(report, _audit(raw, _declaration()))

    def test_raw_bytes_and_confirmed_public_declaration_are_required(self):
        raw = _raw(*_wave(120, 360))
        expected = sha256(raw).hexdigest()
        with self.assertRaisesRegex(WaveformEvidenceError, "^expected_waveform_bytes$"):
            audit_em_waveform(raw.decode("utf-8"), expected, _declaration())
        with self.assertRaisesRegex(WaveformEvidenceError, "^waveform_sha256_mismatch$"):
            audit_em_waveform(raw + b" ", expected, _declaration())
        with self.assertRaisesRegex(WaveformEvidenceError, "^invalid_waveform_sha256$"):
            audit_em_waveform(raw, "path-or-fingerprint", _declaration())
        self.assertEqual(_audit(b"\xef\xbb\xbf" + raw, _declaration())["sha256"],
                         sha256(b"\xef\xbb\xbf" + raw).hexdigest())
        for fields, code in (
            ({"run_id": "D:/synthetic/private"}, "invalid_public_waveform_reference"),
            ({"evidence_id": "raw rows"}, "invalid_public_waveform_reference"),
            ({"same_run_confirmed": 1}, "waveform_source_or_basis_unconfirmed"),
            ({"basis_confirmed": False}, "waveform_source_or_basis_unconfirmed"),
            ({"endpoint_included": 1}, "invalid_waveform_angle_declaration"),
            ({"angle_axis": "unknown"}, "invalid_waveform_angle_declaration"),
            ({"torque_unit": "Nm"}, "unsupported_waveform_quantity_or_unit"),
            ({"quantity": "MsVw"}, "unsupported_waveform_quantity_or_unit"),
            ({"slots": True}, "invalid_waveform_slot_or_pole_count"),
            ({"poles": 7}, "invalid_waveform_slot_or_pole_count"),
            ({"poles": 2_000_000}, "invalid_waveform_slot_or_pole_count"),
            ({"rpm": float("nan")}, "invalid_waveform_rpm"),
            ({"span_deg": 0}, "invalid_waveform_span"),
            ({"temperature": 80}, "invalid_waveform_declaration"),
        ):
            with self.subTest(fields=fields):
                self.assert_error(raw, _declaration(**fields), code)
        missing = _declaration()
        del missing["endpoint_included"]
        self.assert_error(raw, missing, "invalid_waveform_declaration")

    def test_public_waveform_references_reject_complete_placeholders(self):
        raw = _raw([0, 180, 360], [5, 5, 5])
        for field in ("evidence_id", "run_id"):
            for placeholder in (
                "NO-DATA", "NOT-CONFIRMED", "TO-BE-CONFIRMED",
                "NO-SOURCE", "NO-RECORD", "NOT-YET-CONFIRMED", "NOT-VERIFIED", "TO-BE-VERIFIED",
                "NOS-OURCE", "NORE-CORD", "NOT-YETCONFIRMED", "NOTVERI-FIED", "TOBE-VERIFIED",
            ):
                with self.subTest(field=field, placeholder=placeholder):
                    self.assert_error(raw, _declaration(**{field: placeholder}), "invalid_public_waveform_reference")
        for evidence_id, run_id in (("LAB-NO-DATA-01", "LAB-NOT-CONFIRMED-01"),
                                    ("LAB-NOT-YET-CONFIRMED-01", "LAB-NO-SOURCE-01")):
            with self.subTest(evidence_id=evidence_id, run_id=run_id):
                declaration = _declaration(evidence_id=evidence_id, run_id=run_id)
                self.assertEqual(_audit(raw, declaration)["declaration"], declaration)

    def test_malformed_oversized_and_irregular_raw_curves_are_rejected(self):
        for raw, code in (
            (b"not-json", "invalid_waveform_json"),
            (b"[[0,1,2],[1,2]]", "invalid_waveform_point_count"),
            (b"[[0,1],[0,1]]", "invalid_waveform_point_count"),
            (b"[[0,1,2],[1,true,3]]", "invalid_waveform_number"),
            (b"[[0,1,2],[1,NaN,3]]", "invalid_waveform_number"),
            (b"[[0,1,2],[1,1e309,3]]", "waveform_number_limit"),
            (b"[[0,1,2],[1,1e-309,3]]", "waveform_number_limit"),
            (b"[[0,1,2],[1,1e00000000000000000000000000000000000000000000000000000003,3]]",
             "waveform_number_limit"),
            (b"[[0,0.5,2],[1,2,3]]", "waveform_grid_not_uniform_or_span_mismatch"),
            (b"[[0,1,1],[1,2,3]]", "waveform_grid_not_uniform_or_span_mismatch"),
            (b"[[0,1,2],[1,2,3],[]]", "expected_angle_and_torque_columns"),
            (b"x" * (2 * 1024 * 1024 + 1), "waveform_size_limit"),
            (b"[[ " + b"0," * 131_074 + b"0],[]]", "waveform_point_limit"),
        ):
            with self.subTest(code=code):
                self.assert_error(raw, _declaration(span_deg=2), code)


if __name__ == "__main__":
    unittest.main()
