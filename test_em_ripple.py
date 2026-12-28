"""合成原生电磁表和转矩波形的旁证绑定。"""
from copy import deepcopy
from decimal import Context, Inexact, Rounded, localcontext
import json
import unittest
from unittest.mock import patch

from mdca import em_ripple
from mdca.em_ripple import trace_em_ripple
from mdca.em_waveform import audit_em_waveform
from test_em_sampling_pair import _side
from test_em_section_boundary import _csv, _moved, _request


def _loaded(**declaration):
    return _side("LOAD", [0, 3.75, 7.5, 11.25, 15], [0.9, 1.1, 0.95, 1.05, 1.2],
                 span_deg=15, rpm=60, **declaration)


def _cogging():
    return _side("COGGING", [0, 3.75, 7.5, 11.25], [0, 0.02, -0.01, -0.01],
                 quantity="CoggingTorqueVW", span_deg=15, rpm=60, endpoint_included=False)


def _binding(csv, waveform, **changes):
    return {"csv_sha256": csv["sha256"], "waveform_sha256": waveform["sha256"],
            "run_id": waveform["declaration"]["run_id"], "evidence_ref": "SYN-PAIR-01",
            "same_run_confirmed": True, "same_operating_point": True, "basis_confirmed": True,
            "operating_mode": "loaded_torque", **changes}


class EMRippleTests(unittest.TestCase):
    def test_loaded_torque_preserves_distinct_metrics_and_original_line(self):
        text = _csv().replace("转速[RPM];60;rpm;", "转速[RPM];+6.000e1;rpm;")
        csv, waveform = _request(text), _loaded()
        binding = _binding(csv, waveform, csv_sha256=csv["sha256"].upper())
        with patch("builtins.open", side_effect=AssertionError("只读内存证据")):
            result = trace_em_ripple(csv, waveform, binding)
        json.dumps(result, allow_nan=False)
        self.assertEqual(result["binding"]["status"], "bound")
        self.assertEqual(result["binding"]["csv_sha256"], csv["sha256"])
        self.assertEqual(result["binding"]["waveform_sha256"], waveform["sha256"])
        self.assertEqual(result["binding"]["confirmations"],
                         {"same_run_confirmed": True, "same_operating_point": True, "basis_confirmed": True})
        self.assertEqual(result["binding"]["rpm"], {"csv_raw_value": "+6.000e1", "waveform_declared_value": 60,
                                                  "unit": "rpm", "status": "equal"})
        self.assertEqual(result["comparison"], {
            "basis": "declared_same_run_separate_metrics", "operating_mode": "loaded_torque", "quantity": "TorqueVW",
            "csv_field_keys": ["torque_ripple", "torque_ripple_pct"],
            "waveform_metric_keys": ["full_peak_to_peak_Nm", "half_open_mean_Nm",
                                     "full_peak_to_peak_over_half_open_mean_pct"], "endpoint_included": True,
        })
        fields = result["csv"]["fields"]
        for key, marker, value, unit in (("torque_ripple", "转矩脉动(MsVw);", "0.25", "Nm"),
                                          ("torque_ripple_pct", "转矩脉动(MsVw) [%];", "25", "%")):
            line = next(i for i, row in enumerate(text.splitlines(), 1) if row.startswith(marker))
            self.assertEqual(fields[key]["records"], [{"line": line, "raw_value": value, "unit": unit}])
        self.assertEqual(fields["cogging_torque_ripple"]["records"][0]["raw_value"], "0.01")
        wave = result["waveform"]["receipt"]
        self.assertEqual(wave, audit_em_waveform(waveform["raw"], waveform["sha256"], waveform["declaration"]))
        self.assertEqual((wave["metrics"]["full_peak_to_peak_Nm"], wave["metrics"]["half_open_mean_Nm"],
                          wave["metrics"]["full_peak_to_peak_over_half_open_mean_pct"]), (0.3, 1.0, 30.0))
        self.assertEqual((wave["orders"][0]["mechanical_order"], wave["orders"][0]["frequency_Hz"]), (24, 24))

    def test_open_circuit_is_separate_and_retains_zero_power_not_run(self):
        text = _csv().replace("轴转矩;1;Nm;", "轴转矩;0;Nm;").replace("相电流有效值;2;Amps;", "相电流有效值;0;Amps;")
        text = text.replace("输出功率;6.283185307179586;Watts;", "输出功率;0;Watts;").replace(
            "电枢直流铜耗 （带载）;3;Watts;", "电枢直流铜耗 （带载）;0;Watts;")
        csv, waveform = _request(text), _cogging()
        result = trace_em_ripple(csv, waveform, _binding(csv, waveform, operating_mode="open_circuit_cogging"))
        self.assertEqual(result["binding"]["status"], "bound")
        scope = result["comparison"]
        self.assertEqual((scope["quantity"], scope["csv_field_keys"], scope["waveform_metric_keys"]),
                         ("CoggingTorqueVW", ["cogging_torque_ripple"], ["full_peak_to_peak_Nm"]))
        self.assertFalse(scope["endpoint_included"])
        metrics = result["waveform"]["receipt"]["metrics"]
        self.assertEqual((metrics["full_peak_to_peak_Nm"], metrics["full_peak_to_peak_over_half_open_mean_pct"],
                          metrics["percentage_unavailable_reason"]), (0.03, None, "not_loaded_torque"))
        c3b = result["csv"]["checks"][2]
        self.assertEqual((c3b["id"], c3b["status"], c3b["reasons"]), ("C3b", "SKIPPED", ["precondition_unmet"]))

    def test_binding_requires_both_digests_run_identity_context_and_quantity(self):
        csv, waveform = _request(_csv()), _loaded()
        original = _binding(csv, waveform)
        for changed, expected in (
            (None, "ripple_binding_missing"),
            ({key: value for key, value in original.items() if key != "basis_confirmed"}, "invalid_ripple_binding"),
            ({**original, "unverified_extra": True}, "invalid_ripple_binding"),
            ({**original, "csv_sha256": waveform["sha256"]}, "csv_sha256_mismatch"),
            ({**original, "waveform_sha256": csv["sha256"]}, "waveform_sha256_mismatch"),
            ({**original, "run_id": "RUN-OTHER"}, "ripple_run_mismatch"),
            ({**original, "run_id": "NO-RECORD"}, "invalid_ripple_evidence_id"),
            ({**original, "evidence_ref": "NO-DATA"}, "invalid_ripple_evidence_id"),
            ({**original, "evidence_ref": "SYN-PRIVATE-PATH/secret"}, "invalid_ripple_evidence_id"),
            ({**original, "same_run_confirmed": 1}, "ripple_context_unconfirmed"),
            ({**original, "same_operating_point": False}, "ripple_context_unconfirmed"),
            ({**original, "basis_confirmed": "true"}, "ripple_context_unconfirmed"),
            ({**original, "operating_mode": []}, "invalid_ripple_operating_mode"),
            ({**original, "operating_mode": "open_circuit_cogging"}, "ripple_quantity_mismatch"),
        ):
            with self.subTest(reason=expected):
                result = trace_em_ripple(csv, waveform, changed)
                self.assertIsNone(result["comparison"])
                self.assertEqual(result["binding"]["status"], "unavailable")
                self.assertIn(expected, result["binding"]["reasons"])
                self.assertEqual(result["csv"]["status"], "parsed")
                self.assertEqual(result["waveform"]["status"], "validated")
                self.assertNotIn("secret", json.dumps(result))

    def test_rejected_declarations_leave_the_affected_digest_unchecked(self):
        csv, waveform = _request(_csv()), _loaded()
        binding = _binding(csv, waveform)
        for request, wave, side, reason in (
            ({**csv, "basis_confirmed": 1}, waveform, "csv", "invalid_em_review_request"),
            (csv, _loaded(endpoint_included=1), "waveform", "invalid_waveform_angle_declaration"),
            (csv, _loaded(endpoint_included=False), "waveform", "waveform_grid_not_uniform_or_span_mismatch"),
            (csv, _loaded(angle_axis="unknown"), "waveform", "invalid_waveform_angle_declaration"),
            (csv, {**waveform, "declaration": {**waveform["declaration"], "span_deg": 10}},
             "waveform", "waveform_grid_not_uniform_or_span_mismatch"),
            (csv, _loaded(slots=False), "waveform", "invalid_waveform_slot_or_pole_count"),
        ):
            with self.subTest(side=side, reason=reason):
                self.assertEqual((request["sha256"], wave["sha256"]),
                                 (binding["csv_sha256"], binding["waveform_sha256"]))
                result = trace_em_ripple(request, wave, binding)
                other = "waveform" if side == "csv" else "csv"
                self.assertIsNone(result["comparison"])
                self.assertEqual(result[side]["reasons"], [reason])
                link = result["binding"]
                self.assertIsNone(link[side + "_sha256"])
                self.assertIn(side + "_sha256_not_checked", link["reasons"])
                self.assertNotIn(side + "_sha256_mismatch", link["reasons"])
                self.assertEqual(link[other + "_sha256"], binding[other + "_sha256"])

    def test_oversize_inputs_are_not_hashed_to_attempt_a_binding(self):
        csv, waveform = _request(_csv()), _loaded()
        binding = _binding(csv, waveform)
        for side, limit, hashing, reason in (
            ("csv", "mdca.em_review.MAX_RESULT_BYTES", "mdca.motorcad_native.sha256", "result_upload_too_large"),
            ("waveform", "mdca.em_waveform._MAX_BYTES", "mdca.em_waveform.sha256", "waveform_size_limit"),
        ):
            with self.subTest(side=side), patch(limit, 1), patch(hashing, side_effect=AssertionError("超限不计算摘要")):
                result = trace_em_ripple(csv, waveform, binding)
                self.assertEqual(result[side]["reasons"], [reason])
                self.assertIn(side + "_sha256_not_checked", result["binding"]["reasons"])
                self.assertIsNone(result["comparison"])

    def test_invalid_binding_digest_is_not_a_compared_value(self):
        csv, waveform = _request(_csv()), _loaded()
        binding = _binding(csv, waveform)
        for key in ("csv_sha256", "waveform_sha256"):
            for value in ("not-a-digest", True, "0" * 63, " " + binding[key]):
                with self.subTest(key=key, value=value):
                    result = trace_em_ripple(csv, waveform, {**binding, key: value})
                    self.assertIsNone(result["comparison"])
                    self.assertIsNone(result["binding"][key])
                    self.assertIn("invalid_binding_" + key, result["binding"]["reasons"])
                    self.assertNotIn(key + "_mismatch", result["binding"]["reasons"])
                    self.assertEqual(result["csv"]["status"], "parsed")
                    self.assertEqual(result["waveform"]["status"], "validated")

    def test_equal_torque_values_cannot_bind_different_waveform_quantities(self):
        text = _csv().replace("转矩脉动(MsVw);0.25;Nm;", "转矩脉动(MsVw);0.03;Nm;").replace(
            "齿槽转矩脉动(Vw);0.01;Nm;", "齿槽转矩脉动(Vw);0.3;Nm;")
        csv = _request(text)
        for mode, field, waveform in (
            ("loaded_torque", "torque_ripple", _cogging()),
            ("open_circuit_cogging", "cogging_torque_ripple", _loaded()),
        ):
            with self.subTest(mode=mode):
                result = trace_em_ripple(csv, waveform, _binding(csv, waveform, operating_mode=mode))
                advertised = float(result["csv"]["fields"][field]["records"][0]["raw_value"])
                peak = result["waveform"]["receipt"]["metrics"]["full_peak_to_peak_Nm"]
                self.assertEqual(advertised, peak)
                self.assertIsNone(result["comparison"])
                self.assertIn("ripple_quantity_mismatch", result["binding"]["reasons"])

    def test_matching_rounded_rpm_is_insufficient_and_missing_rpm_is_distinct(self):
        waveform = _loaded()
        for text, short_code, status in (
            (_csv().replace("转速[RPM];60;rpm;", "转速[RPM];60.0000000000000001;rpm;"),
             "ripple_rpm_mismatch", "different"),
            (_csv("n_rpm"), "ripple_rpm_unavailable", "unavailable"),
        ):
            with self.subTest(status=status):
                csv = _request(text)
                result = trace_em_ripple(csv, waveform, _binding(csv, waveform))
                self.assertIsNone(result["comparison"])
                self.assertIn(short_code, result["binding"]["reasons"])
                self.assertEqual(result["binding"]["rpm"]["status"], status)

    def test_unknown_recalculated_faulty_and_generating_csv_do_not_bind(self):
        waveform = _loaded()
        for csv, reason in (
            (_request(_csv(), result_origin="unknown"), "ripple_csv_unconfirmed"),
            (_request(_csv(), result_origin="export_recalculation"), "ripple_csv_unconfirmed"),
            (_request(_csv(), same_solution=False), "ripple_csv_unconfirmed"),
            (_request(_csv(), basis_confirmed=False), "ripple_csv_unconfirmed"),
            (_request(_csv().replace("输出功率;6.283185307179586;Watts;", "输出功率;-6.283185307179586;Watts;")),
             "ripple_csv_field_rejected"),
            (_request(_csv().replace("电枢直流铜耗 （带载）;3;Watts;", "电枢直流铜耗 （带载）;2.9;Watts;")),
             "ripple_csv_check_has_findings"),
        ):
            with self.subTest(reason=reason):
                result = trace_em_ripple(csv, waveform, _binding(csv, waveform))
                self.assertIsNone(result["comparison"])
                self.assertIn(reason, result["binding"]["reasons"])
                if reason == "ripple_csv_check_has_findings":
                    self.assertEqual(result["csv"]["checks"][0]["findings"],
                                     [{"code": "C2_copper_loss_mismatch", "severity": "BLOCK"}])
                if reason == "ripple_csv_field_rejected":
                    self.assertIn("P_out", result["csv"]["rejected_base_fields"])
                    row = result["csv"]["fields"]["P_out"]
                    self.assertEqual(row["reasons"], ["invalid_value"])
                    line = row["records"][0]["line"]
                    self.assertEqual(csv["text"].splitlines()[line - 1], "输出功率;-6.283185307179586;Watts;")
                    self.assertEqual(row["records"][0], {"line": line, "raw_value": "-6.283185307179586", "unit": "Watts"})

    def test_selected_fields_are_required_and_unrelated_missing_checks_remain_traced(self):
        waveform = _loaded()
        marker = "转矩脉动(MsVw);0.25;Nm;"
        for text, field_reason in (
            (_csv("torque_ripple"), "missing_field"),
            (_csv().replace(marker, "转矩脉动(MsVw);;Nm;"), "invalid_value"),
            (_csv().replace(marker, "转矩脉动(MsVw);0.25;%;"), "invalid_unit"),
            (_csv().replace(marker, "转矩脉动(MsVw);-0.25;Nm;"), "invalid_value"),
            (_csv().replace(marker, marker + "\n" + marker), "duplicate_field"),
        ):
            with self.subTest(reason=field_reason):
                csv = _request(text)
                result = trace_em_ripple(csv, waveform, _binding(csv, waveform))
                self.assertIsNone(result["comparison"])
                self.assertIn("ripple_csv_selected_field_unavailable", result["binding"]["reasons"])
                self.assertIn(field_reason, result["csv"]["fields"]["torque_ripple"]["reasons"])
                self.assertEqual(result["csv"]["fields"]["torque_ripple_pct"]["state"], "VALID")
        text = _csv("R_phase", "cogging_torque_ripple").replace("转矩脉动(MsVw) [%];25;%;", "转矩脉动(MsVw) [%];0;%;")
        csv = _request(text)
        result = trace_em_ripple(csv, waveform, _binding(csv, waveform))
        self.assertEqual(result["binding"]["status"], "bound")
        self.assertEqual(result["csv"]["checks"][0]["status"], "SKIPPED")
        self.assertEqual(result["csv"]["fields"]["torque_ripple_pct"]["records"][0]["raw_value"], "0")

    def test_restart_blocks_even_if_selected_local_fields_precede_it(self):
        waveform = _loaded()
        for text, state in (
            (_moved("torque_ripple", "驱动;;;"), "REJECTED"),
            (_csv() + '"\n 温度 \n";;;\n非选定字段;1;Nm;\n', "VALID"),
        ):
            with self.subTest(state=state):
                csv = _request(text)
                result = trace_em_ripple(csv, waveform, _binding(csv, waveform))
                self.assertIsNone(result["comparison"])
                self.assertIn("ambiguous_result_table_restart", result["binding"]["reasons"])
                self.assertEqual(result["csv"]["fields"]["torque_ripple"]["state"], state)
                self.assertIsNotNone(result["csv"]["table_restart_line"])

    def test_rejected_side_preserves_other_side_and_nonpositive_loaded_mean_has_no_pair(self):
        csv, waveform = _request(_csv()), _loaded()
        binding = _binding(csv, waveform)
        bad_csv = {**csv, "sha256": "0" * 64}
        result = trace_em_ripple(bad_csv, waveform, binding)
        self.assertEqual(result["csv"]["reasons"], ["result_hash_mismatch"])
        self.assertIn("csv_sha256_not_checked", result["binding"]["reasons"])
        self.assertNotIn("csv_sha256_mismatch", result["binding"]["reasons"])
        self.assertEqual(result["binding"]["waveform_sha256"], waveform["sha256"])
        self.assertEqual(result["waveform"]["status"], "validated")
        self.assertIsNone(result["comparison"])
        for bad, reason in (
            ({**waveform, "sha256": "0" * 64}, "waveform_sha256_mismatch"),
            (_loaded(same_run_confirmed=False), "waveform_source_or_basis_unconfirmed"),
            ({"raw": "SYN-PRIVATE"}, "invalid_ripple_waveform"),
        ):
            with self.subTest(reason=reason):
                result = trace_em_ripple(csv, bad, binding)
                self.assertEqual(result["csv"]["status"], "parsed")
                self.assertEqual(result["waveform"]["reasons"], [reason])
                self.assertIsNone(result["comparison"])
                self.assertIn("waveform_sha256_not_checked", result["binding"]["reasons"])
                self.assertNotIn("waveform_sha256_mismatch", result["binding"]["reasons"])
                self.assertEqual(result["binding"]["csv_sha256"], csv["sha256"])
                self.assertNotIn("SYN-PRIVATE", json.dumps(result))
        for changes, reason in (
            ({"endpoint_included": False}, "waveform_grid_not_uniform_or_span_mismatch"),
            ({"endpoint_included": 1}, "invalid_waveform_angle_declaration"),
            ({"poles": 7}, "invalid_waveform_slot_or_pole_count"),
            ({"poles": True}, "invalid_waveform_slot_or_pole_count"),
            ({"rpm": -1}, "invalid_waveform_rpm"),
        ):
            with self.subTest(changes=changes):
                altered = {**waveform, "declaration": {**waveform["declaration"], **changes}}
                result = trace_em_ripple(csv, altered, binding)
                self.assertEqual(result["waveform"]["reasons"], [reason])
                self.assertEqual(result["csv"]["fields"]["torque_ripple"]["state"], "VALID")
                self.assertIsNone(result["comparison"])
        zero = _side("LOAD", [0, 3.75, 7.5, 11.25], [0.01, 0, -0.01, 0],
                     span_deg=15, rpm=60, endpoint_included=False)
        result = trace_em_ripple(csv, zero, _binding(csv, zero))
        self.assertIsNone(result["comparison"])
        self.assertIn("ripple_loaded_percentage_unavailable", result["binding"]["reasons"])
        self.assertEqual(result["waveform"]["receipt"]["metrics"]["percentage_unavailable_reason"], "nonpositive_mean")

    def test_pair_uses_same_request_snapshot_when_originals_change_during_read(self):
        csv, waveform = _request(_csv()), _loaded()
        binding = _binding(csv, waveform)
        expected = trace_em_ripple(csv, waveform, binding)
        read = em_ripple._native_side

        def change_inputs(request, result_type):
            csv.update(_request(_csv("torque_ripple")))
            waveform["declaration"]["rpm"] = 120
            binding["run_id"] = "RUN-OTHER"
            return read(request, result_type)

        with patch.object(em_ripple, "_native_side", side_effect=change_inputs):
            result = trace_em_ripple(csv, waveform, binding)
        self.assertEqual(result, expected)

    def test_bound_result_is_stable_and_does_not_share_input_dictionaries(self):
        csv, waveform = _request(_csv()), _loaded()
        binding = _binding(csv, waveform)
        original = deepcopy((csv, waveform, binding))
        result = trace_em_ripple(csv, waveform, binding)
        saved = deepcopy(result)
        with localcontext(Context(prec=3, Emax=0, traps=[Inexact, Rounded])):
            self.assertEqual(trace_em_ripple(csv, waveform, binding), result)
        self.assertEqual((csv, waveform, binding), original)
        waveform["declaration"]["rpm"] = 120
        binding["run_id"] = "RUN-OTHER"
        csv["same_solution"] = False
        self.assertEqual(result, saved)


if __name__ == "__main__":
    unittest.main()
