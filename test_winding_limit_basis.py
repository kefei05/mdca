"""绕组温度异类时保留复算，并停止使用限值裕量。"""

from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mdca import audit, cli, grading, parse_case_doc, review
from mdca.audit_result import report_winding_limit_unavailable
from mdca.design_compare import compare_designs
from mdca.engineering_display import engineering_state, winding_limit_note


_REASON = "winding_temperature_type_mismatch"
_MARGIN_FIELDS = ("margin_K", "margin_unrounded_K", "distance_to_limit_K", "distance_to_limit_unrounded_K")


def _case(*, source="params", winding="hotspot", limit_type="mean", case_id="synthetic-winding"):
    params = {key: {"value": value, "unit": unit, "verified": True} for key, (value, unit) in dict(
        Pcu=(3, "W"), Pfe=(2, "W"), Ta=(7, "C"), Tref=(20, "C"), alpha=(0.004, "1/K"),
        Rws=(1, "K/W"), Rsa=(2, "K/W"),
    ).items()}
    record = {"value": 20, "unit": "C", "verified": True}
    if winding is not None:
        record["palette"] = {"temp_basis": winding}
    limits = {"Tw_max": 150}
    if limit_type is not None:
        limits["temperature_type"] = limit_type
    raw = dict(schema="1.0", case_id=case_id, source_type="human", params=params, limits=limits,
               calibration={"source_type": "simulation_hifi", "delta_cal_K": 0})
    raw.setdefault(source, {})["Tw"] = record
    return raw


def _audit(raw, plugins=("thermal",)):
    return audit(parse_case_doc(raw, "synthetic-winding.json"), plugins=plugins, purpose="thermal")


def _compared_case(raw, report):
    result = report.get("engineering_audit", {})
    run = {"summary": {"cases": [{"entry": 1, "execution_status": "COMPLETED", "failure": None,
                                 "engineering_status": result.get("status", "UNKNOWN")}],
                       "ref": "synthetic", "design_id": "syn", "version": "v1", "point_id": "op"},
           "manifest": {"entries": [{}], "build": "synthetic"},
           "inputs": {1: raw}, "reports": {1: report}}
    case, = compare_designs([(run, 1)], None, None)["cases"]
    return case


def _without_equilibrium(report):
    legacy = deepcopy(report)
    engineering = legacy.get("engineering_audit", {})
    engineering.pop("thermal_equilibrium", None)
    winding = engineering.get("thermal_interval_coverage", {}).get("winding", {})
    for key in ("comparison_basis", "corrected_point_exact_C", "corrected_interval_exact_C"):
        winding.pop(key, None)
    for record in legacy["temperature"]["winding_precision"].values():
        record.pop("equilibrium", None)
    for verdict in ("verdict_point", "verdict_box"):
        if verdict in legacy:
            legacy[verdict]["winding_precision"].pop("equilibrium", None)
    legacy["verdict_point"].pop("rotor_equilibrium", None)
    if "box_coupling" in legacy:
        legacy["box_coupling"].pop("equilibrium_check", None)
    return legacy


class WindingLimitBasisTest(unittest.TestCase):
    def assert_unavailable(self, report, source="params", winding="hotspot", limit_type="mean"):
        result = report["engineering_audit"]
        expected = {
            "status": "UNAVAILABLE",
            "reason": _REASON,
            "limit": {"path": "limits.temperature_type", "temperature_type": limit_type},
            "winding": [{"path": f"{source}.Tw.palette.temp_basis", "temperature_type": winding}],
        }
        self.assertEqual(result["thermal_limit_comparison"], expected)
        self.assertIn(_REASON, result["status_reasons"])
        self.assertIn(_REASON, result["evidence"]["unresolved"])
        features = grading.grade(report)["features"]
        self.assertEqual(features["margin_source"], _REASON)
        for key in _MARGIN_FIELDS:
            self.assertIsNone(features[key])
        for precision in report["temperature"]["winding_precision"].values():
            self.assertIsNone(precision["margin_K"])
        for key in ("verdict_point", "verdict_box"):
            if key in report:
                self.assertIsNone(report[key]["winding_precision"]["margin_K"])
        self.assertNotEqual(grading.grade(report)["tier"], "external")

    def test_both_mismatch_directions_for_each_effective_source(self):
        for source in ("params", "reported", "_ai_reported"):
            for winding, limit_type in (("hotspot", "mean"), ("mean", "hotspot")):
                with self.subTest(source=source, winding=winding):
                    raw = _case(source=source, winding=winding, limit_type=limit_type)
                    report = _audit(raw)
                    result = report["engineering_audit"]
                    self.assertEqual(result["status"], "INCOMPLETE")
                    self.assertEqual(result["original_input"], raw)
                    self.assertFalse(report["validation"]["blocked"])
                    self.assertEqual(report["audit"]["overall_status"], "POINT_PASS")
                    self.assertEqual(report["verdict_point"]["status"], "POINT_PASS")
                    self.assertEqual(report["temperature"]["winding_point_C"], 20)
                    self.assertEqual(report["temperature"]["winding_corrected_C"], 20)
                    self.assertEqual(result["coverage"]["required_executed"], 2)
                    self.assert_unavailable(report, source, winding, limit_type)

    def test_effective_source_precedence_and_multi_source_contract(self):
        raw = _case(source="params")
        raw["_ai_reported"] = {"Tw": deepcopy(raw["params"]["Tw"])}
        raw["reported"] = {"Tw": {"value": 20, "unit": "C"}}
        self.assertNotIn("thermal_limit_comparison", _audit(raw)["engineering_audit"])
        raw["reported"]["Tw"]["palette"] = {"temp_basis": "hotspot"}
        self.assert_unavailable(_audit(raw), "reported")
        raw["reported"]["Tw"] = None
        self.assert_unavailable(_audit(raw), "_ai_reported")
        raw["_ai_reported"]["Tw"] = None
        self.assert_unavailable(_audit(raw), "params")
        raw["_ai_reported"]["Tw"] = deepcopy(raw["params"]["Tw"])
        raw["_ai_reported"]["Tw"]["palette"] = {"temp_basis": "mean"}
        conflict = _audit(raw)
        self.assertEqual(conflict["engineering_audit"]["status"], "BLOCK")
        self.assertIn("V3_palette_mix", conflict["engineering_audit"]["status_reasons"])
        self.assertNotIn("thermal_limit_comparison", conflict["engineering_audit"])
        self.assertIsNone(conflict["temperature"])

    def test_same_type_untyped_other_basis_and_disabled_are_unchanged(self):
        for winding, limit_type in (("mean", "mean"), ("hotspot", "hotspot"), (None, "mean"),
                                    ("hotspot", None), ("20C", "hotspot")):
            with self.subTest(winding=winding, limit_type=limit_type):
                report = _audit(_case(winding=winding, limit_type=limit_type))
                self.assertEqual(report["engineering_audit"]["status"], "PASS")
                self.assertNotIn("thermal_limit_comparison", report["engineering_audit"])
                self.assertEqual(grading.grade(report)["features"]["margin_unrounded_K"], 130)
        raw = _case(winding=None)
        raw["reported"] = {"Ts": {"value": 17, "unit": "C", "palette": {"temp_basis": "hotspot"}}}
        self.assertNotIn("thermal_limit_comparison", _audit(raw)["engineering_audit"])
        disabled = _audit(_case(), plugins=())
        self.assertEqual(disabled["engineering_audit"]["status"], "PASS")
        self.assertEqual(disabled["audit"]["overall_status"], "AUDIT_PASS")
        self.assertNotIn("thermal_limit_comparison", disabled["engineering_audit"])

    def test_invalid_temperature_or_limit_is_rejected_without_mismatch_evidence(self):
        def bad_tw_unit(doc):
            doc["params"]["Tw"]["unit"] = "K"

        def bad_tw_value(doc):
            doc["params"]["Tw"]["value"] = "invalid"

        def bad_limit_type(doc):
            doc["limits"]["temperature_type"] = "invalid"

        def bad_limit_value(doc):
            doc["limits"]["Tw_max"] = -1

        for edit in (bad_tw_unit, bad_tw_value, bad_limit_type, bad_limit_value):
            with self.subTest(edit=edit.__name__):
                raw = _case()
                edit(raw)
                report = _audit(raw)
                self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
                self.assertIsNone(report["temperature"])
                self.assertNotIn("thermal_limit_comparison", report["engineering_audit"])
                self.assertNotIn(_REASON, report["engineering_audit"]["status_reasons"])

    def test_rejected_limit_keeps_original_block_in_grading_and_pre_review(self):
        for raw_limit in ({"value": 150, "unit": "C"}, None, ""):
            with self.subTest(limit=raw_limit):
                raw = _case()
                raw["limits"]["Tw_max"] = raw_limit
                report = _audit(raw)
                result = report["engineering_audit"]
                self.assertEqual(result["status"], "BLOCK")
                self.assertEqual(result["status_reasons"], ["P0_contract"])
                self.assertIsNone(report["temperature"])
                self.assertEqual(report["limits"]["Tw_max"], raw_limit)
                self.assertNotIn("thermal_limit_comparison", result)
                graded = grading.grade(report)
                self.assertEqual(graded["tier"], "eliminate")
                for key in _MARGIN_FIELDS:
                    self.assertIsNone(graded["features"][key])
                row = review.review_one("synthetic", parse_case_doc(raw, "synthetic"), grading.load_config(),
                                        plugins=("thermal",), purpose="thermal")
                self.assertEqual(row["engineering_audit"]["status"], "BLOCK")
                self.assertEqual(row["engineering_audit"]["original_input"]["limits"]["Tw_max"], raw_limit)
                self.assertEqual(row["block_codes"], ["P0_contract"])
                self.assertIn("暂缓送审", " ".join(review.review_lines(row)))

    def test_independent_block_and_existing_model_failure_keep_priority(self):
        raw = _case()
        raw["params"]["Tw"]["value"] = 22
        independent = _audit(raw)
        self.assertEqual(independent["audit"]["overall_status"], "POINT_PASS")
        self.assertEqual(independent["engineering_audit"]["status"], "BLOCK")
        self.assertIn("I1_kcl_violation", independent["engineering_audit"]["status_reasons"])
        self.assert_unavailable(independent)

        raw = _case()
        raw["limits"]["Tw_max"] = 18
        old_model_failure = _audit(raw)
        self.assertEqual(old_model_failure["audit"]["overall_status"], "MODEL_FAIL")
        self.assertEqual(old_model_failure["engineering_audit"]["status"], "BLOCK")
        self.assertIn("MODEL_FAIL", old_model_failure["engineering_audit"]["status_reasons"])
        self.assert_unavailable(old_model_failure)
        reason = grading.grade(old_model_failure)["reason"]
        self.assertIn("裕量不可用", reason)
        self.assertNotIn("明确超限", reason)
        self.assertIn("temperature_exceeds_limit", old_model_failure["audit"]["reasons"])

        raw["limits"]["Tw_max"] = 13
        model_review = _audit(raw)
        self.assertEqual(model_review["audit"]["overall_status"], "MODEL_REVIEW")
        self.assertEqual(model_review["engineering_audit"]["status"], "INCOMPLETE")
        self.assert_unavailable(model_review)
        self.assertNotIn("model_invalid", grading.grade(model_review)["features"]["flags"])
        self.assertNotIn("淘汰", grading.grade(model_review)["reason"])

    def test_rotor_point_failure_is_still_independent(self):
        raw = _case()
        raw["params"]["Peddy"] = {"value": 1, "unit": "W", "verified": True}
        raw["params"]["Rrs"] = {"value": 3, "unit": "K/W", "verified": True}
        raw["params"]["Tw"]["value"] = 20 + 2 / 0.964
        raw["limits"]["Tr_max"] = 22
        report = _audit(raw)
        self.assertEqual(report["engineering_audit"]["status"], "BLOCK")
        self.assertIn("rotor_over_magnet_limit", report["verdict_point"]["reasons"])
        self.assert_unavailable(report)
        self.assertIn("转子点值超过磁钢上限", grading.grade(report)["reason"])
        text = StringIO()
        with redirect_stdout(text):
            cli.print_report(report)
        self.assertIn("转子点值超过磁钢上限", text.getvalue())
        self.assertNotIn("压力测试：", text.getvalue())

    def test_interval_gap_and_json_reload_preserve_temperatures_but_cannot_restore_margin(self):
        raw = _case()
        raw["params"]["Rws"]["interval"] = [1, 1.01]
        raw["params"]["Peddy"] = {"value": 0, "interval": [0, 1], "unit": "W", "verified": True}
        report = _audit(raw)
        result = report["engineering_audit"]
        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(set(result["status_reasons"]), {_REASON, "thermal_interval_uncovered"})
        self.assertEqual(result["thermal_interval_coverage"]["uncovered_axes"], ["Peddy"])
        self.assertIsNotNone(report["temperature"]["winding_corrected_interval_C"])
        self.assertEqual(report["verdict_box"]["status"], "BOX_PASS")
        self.assert_unavailable(report)

        archive = json.loads(json.dumps(report))
        self.assert_unavailable(archive)
        partial_archive = deepcopy(archive)
        del partial_archive["engineering_audit"]["thermal_limit_comparison"]
        self.assertIsNone(grading.grade(partial_archive)["features"]["margin_unrounded_K"])
        corrupted = deepcopy(result)
        corrupted.update(status="PASS", status_reasons=["required_checks_executed_without_anomaly"],
                         evidence={"complete": True, "unresolved": []})
        self.assertEqual(engineering_state(corrupted, report["audit"]["overall_status"], case_id=report["case_id"])[0],
                         "UNKNOWN")

    def test_corrupt_or_incomplete_reload_cannot_restore_margin_or_display_paths(self):
        raw = _case()
        report = _audit(raw)

        def delete(result):
            del result["thermal_limit_comparison"]

        def wrong_path(result):
            result["thermal_limit_comparison"]["winding"][0]["path"] = "_ai_reported.Tw.palette.temp_basis"

        damaged = {
            "missing": delete,
            "null": lambda result: result.update(thermal_limit_comparison=None),
            "available": lambda result: result["thermal_limit_comparison"].update(status="AVAILABLE"),
            "wrong_path": wrong_path,
        }
        for label, damage in damaged.items():
            with self.subTest(case=label):
                copy = json.loads(json.dumps(report))
                result = copy["engineering_audit"]
                damage(result)
                before = json.dumps(copy, sort_keys=True)
                graded = grading.grade(copy)
                self.assertNotEqual(graded["tier"], "external")
                for key in _MARGIN_FIELDS:
                    self.assertIsNone(graded["features"][key])
                case = _compared_case(raw, copy)
                self.assertNotIn("thermal_limit_comparison", case)
                self.assertIsNone(case["metrics"]["margin_K"]["value"])
                self.assertEqual(case["metrics"]["model_C"]["value"], 20)
                self.assertIn("证据不完整", winding_limit_note(result))
                self.assertEqual(json.dumps(copy, sort_keys=True), before)

        for omit in ("status_reasons", "evidence"):
            with self.subTest(omit=omit):
                incomplete = deepcopy(report)
                result = incomplete["engineering_audit"]
                delete(result)
                del result[omit]
                self.assertIsNone(grading.grade(incomplete)["features"]["margin_K"])
                self.assertNotEqual(grading.grade(incomplete)["tier"], "external")

        legacy = deepcopy(report)
        legacy_result = legacy["engineering_audit"]
        delete(legacy_result)
        legacy_result.update(status="PASS", status_reasons=["required_checks_executed_without_anomaly"],
                             evidence={"complete": True, "unresolved": []})
        self.assertIsNone(winding_limit_note(legacy_result))
        still_new = grading.grade(legacy)
        self.assertNotEqual(still_new["tier"], "external")
        for key in _MARGIN_FIELDS:
            self.assertIsNone(still_new["features"][key])

        # 即使没有不动点记录，完整的异类申报也必须阻止旧裕量恢复。
        graded = grading.grade(_without_equilibrium(legacy))
        self.assertIsNone(graded["features"]["margin_unrounded_K"])
        self.assertNotEqual(graded["tier"], "external")

    def test_compatible_unmarked_or_disabled_legacy_does_not_infer_a_conflict(self):
        for label, report in (
            ("same_basis", _audit(_case(winding="mean"))),
            ("unmarked", _audit(_case(winding=None))),
            ("disabled", _audit(_case())),
        ):
            with self.subTest(label=label):
                legacy = _without_equilibrium(report)
                del legacy["engineering_audit"]
                if label == "disabled":
                    # 模拟旧档中记录为未启用的插件，已存温度和结论仍按旧档读取。
                    legacy["plugins"]["active"] = []
                graded = grading.grade(legacy)
                self.assertEqual(graded["features"]["margin_unrounded_K"], 130)
                self.assertEqual(graded["tier"], "external")

    def test_complete_report_basis_survives_engineering_loss_and_changed_comparison_input(self):
        raw = _case(source="reported")
        legacy = _without_equilibrium(_audit(raw))
        for retain_original in (False, True):
            with self.subTest(retain_original=retain_original):
                damaged = deepcopy(legacy)
                if retain_original:
                    for key in ("thermal_limit_comparison", "status_reasons", "evidence"):
                        damaged["engineering_audit"].pop(key)
                    # 顶层报文被改为同类，工程原申报仍独立保留完整证据。
                    damaged["reported"]["Tw"]["palette"]["temp_basis"] = "mean"
                else:
                    del damaged["engineering_audit"]
                comparison_input = deepcopy(raw)
                comparison_input["reported"]["Tw"]["palette"]["temp_basis"] = "mean"
                original = deepcopy(damaged)
                graded = grading.grade(damaged)
                self.assertNotEqual(graded["tier"], "external")
                self.assertEqual(graded["features"]["margin_source"], _REASON)
                self.assertIsNone(graded["features"]["margin_K"])
                compared = _compared_case(comparison_input, damaged)
                self.assertIsNone(compared["metrics"]["margin_K"]["value"])
                self.assertEqual(compared["metrics"]["margin_K"]["reason"], _REASON)
                self.assertNotIn("thermal_limit_comparison", compared)
                self.assertEqual(damaged, original)

    def test_complete_sources_are_not_combined_and_priority_does_not_borrow_a_tag(self):
        archived = _without_equilibrium(_audit(_case(source="reported")))
        for key in ("thermal_limit_comparison", "status_reasons", "evidence"):
            archived["engineering_audit"].pop(key)
        # 报告顶层缺少限值类型，工程原申报缺少可用读数。不能拼成完整口径。
        del archived["limits"]["temperature_type"]
        archived["engineering_audit"]["original_input"]["reported"]["Tw"]["unit"] = "K"
        self.assertEqual(grading.grade(archived)["features"]["margin_unrounded_K"], 130)

        for source in ("reported", "_ai_reported"):
            with self.subTest(source=source):
                raw = _case(source="params")
                if source == "_ai_reported":
                    raw["reported"] = {"Tw": None}
                raw[source] = {"Tw": {"value": 20, "unit": "C"}}
                legacy = _without_equilibrium(_audit(raw))
                del legacy["engineering_audit"]
                graded = grading.grade(legacy)
                self.assertEqual(graded["features"]["margin_unrounded_K"], 130)
                self.assertEqual(graded["tier"], "external")

    def test_hidden_ai_winding_basis_survives_report_and_comparison_readback(self):
        for duplicate in (False, True):
            with self.subTest(duplicate=duplicate):
                raw = _case(source="_ai_reported")
                raw["reported"] = {"Tw_unc": 0}
                if duplicate:
                    raw["params"]["Tw"] = {"value": 20, "unit": "C", "verified": True}
                archived = _without_equilibrium(_audit(raw))
                self.assertEqual(archived["reported"], {"Tw_unc": 0})
                self.assertNotIn("_ai_reported", archived)
                legacy = deepcopy(archived)
                del legacy["engineering_audit"]
                graded = grading.grade(legacy)
                self.assertNotEqual(graded["tier"], "external")
                self.assertEqual(graded["features"]["margin_source"], _REASON)
                for key in _MARGIN_FIELDS:
                    self.assertIsNone(graded["features"][key])

                for key in ("thermal_limit_comparison", "status_reasons", "evidence", "original_input"):
                    del archived["engineering_audit"][key]
                reread = json.loads(json.dumps(archived))
                saved = deepcopy(reread)
                document = deepcopy(raw)
                document["_ai_reported"]["Tw"]["palette"]["temp_basis"] = "mean"
                compared = _compared_case(document, reread)
                self.assertIsNone(compared["metrics"]["margin_K"]["value"])
                self.assertEqual(compared["metrics"]["margin_K"]["reason"], _REASON)
                self.assertNotIn("thermal_limit_comparison", compared)
                self.assertEqual(reread, saved)

    def test_hidden_declaration_requires_matching_node_and_keeps_winning_unmarked_input(self):
        raw = _case(source="_ai_reported")
        raw["reported"] = {"Tw_unc": 0}
        reference = _without_equilibrium(_audit(raw))
        del reference["engineering_audit"]
        for change in ("duplicated", "unit", "implicit_unit", "value", "node_path", "node_value",
                       "node_skipped", "limit", "unmarked_top", "plugin_disabled"):
            with self.subTest(change=change):
                report = deepcopy(reference)
                declarations = report["consistency"]["declarations"]["Tw"]
                row = declarations[0]
                check, = (row for row in report["consistency"]["execution"] if row["check"] == "I1_thermal_kcl")
                node = check["nodes"]["Tw"]
                if change == "duplicated":
                    declarations.append(deepcopy(row))
                elif change == "unit":
                    row["record"]["unit"] = "K"
                elif change == "implicit_unit":
                    row["implicit_unit"] = "K"
                elif change == "value":
                    row["record"]["value"] = 21
                elif change == "node_path":
                    node["source_paths"] = ["reported.Tw"]
                elif change == "node_value":
                    node["evidence"]["Tw_reported_C"] = 21
                elif change == "node_skipped":
                    node["status"] = "SKIPPED"
                elif change == "limit":
                    report["consistency"]["declarations"]["Tw_max"][0]["record"] = 149
                elif change == "unmarked_top":
                    report["reported"]["Tw"] = {"value": 20, "unit": "C"}
                else:
                    report["plugins"]["active"] = []
                self.assertFalse(report_winding_limit_unavailable(report))

        raw["_ai_reported"]["Tw"].pop("palette")
        raw["params"]["Tw"] = {"value": 20, "unit": "C", "verified": True,
                               "palette": {"temp_basis": "hotspot"}}
        unmarked = _without_equilibrium(_audit(raw))
        del unmarked["engineering_audit"]
        graded = grading.grade(unmarked)
        self.assertEqual(graded["features"]["margin_unrounded_K"], 130)
        self.assertEqual(graded["tier"], "external")

    def test_comparison_hides_paths_when_report_and_original_input_disagree(self):
        def change_value(record):
            record["value"] = 120

        def delete_value(record):
            del record["value"]

        def null_value(record):
            record["value"] = None

        def change_unit(record):
            record["unit"] = "kW"

        for source in ("params", "reported", "_ai_reported"):
            for winding, limit_type in (("hotspot", "mean"), ("mean", "hotspot")):
                raw = _case(source=source, winding=winding, limit_type=limit_type)
                report = _audit(raw)
                result = report["engineering_audit"]
                self.assertEqual(_compared_case(raw, report)["thermal_limit_comparison"],
                                 result["thermal_limit_comparison"])
                mutations = (change_value, delete_value, null_value, change_unit, None)
                for mutate in mutations:
                    with self.subTest(source=source, winding=winding,
                                      change=mutate.__name__ if mutate else "plugins_off"):
                        archived = deepcopy(report)
                        if mutate is None:
                            archived["plugins"]["active"].clear()
                        else:
                            mutate(archived["engineering_audit"]["original_input"][source]["Tw"])
                        before = deepcopy((raw, archived))
                        comparison = _compared_case(raw, archived)
                        self.assertIsNone(comparison["metrics"]["margin_K"]["value"])
                        self.assertNotIn("thermal_limit_comparison", comparison)
                        self.assertEqual((raw, archived), before)

    def test_reported_source_keeps_existing_numeric_string_semantics(self):
        for source in ("reported", "_ai_reported"):
            for value in ("２０", "2_0", "1e-500"):
                with self.subTest(source=source, value=value):
                    raw = _case(source=source)
                    raw[source]["Tw"]["value"] = value
                    report = _audit(raw)
                    original = report["engineering_audit"]["thermal_limit_comparison"]
                    comparison = _compared_case(raw, json.loads(json.dumps(report)))
                    self.assertEqual(comparison["thermal_limit_comparison"], original)
                    self.assertIsNone(comparison["metrics"]["margin_K"]["value"])

    def test_cli_reload_preview_and_comparison_disclose_unavailable_margin(self):
        raw = _case()
        report = _audit(raw)
        text = StringIO()
        with redirect_stdout(text):
            cli.print_report(report)
        self.assertIn("裕量不可用", text.getvalue())
        self.assertIn("校正点值 20.0℃", text.getvalue())
        self.assertIn("旧版压力测试记录", text.getvalue())
        self.assertNotIn("超限", text.getvalue())
        with TemporaryDirectory() as folder:
            archive = Path(folder) / "audit.json"
            archive.write_text(json.dumps(report), encoding="utf-8")
            before = archive.read_bytes()
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(grading.print_grades(archive), 0)
            self.assertEqual(archive.read_bytes(), before)
        for needle in ("工程状态 INCOMPLETE", "暂缓送审", "裕量不可用"):
            self.assertIn(needle, output.getvalue())
        for needle in ("分级裕量 ", "130", "可评估送审"):
            self.assertNotIn(needle, output.getvalue())

        preview = review.review_one("synthetic", parse_case_doc(raw, "synthetic"), grading.load_config(),
                                    plugins=("thermal",), purpose="thermal")
        lines = "\n".join(review.review_lines(preview))
        self.assertIn("暂缓送审", lines)
        self.assertIn("裕量不可用", lines)
        self.assertNotIn("可评估送审", lines)

        # 使用重载后的审计摘要及原输入，验证方案比较保持复算与路径并停用限值裕量。
        stored_report = json.loads(before)
        result = stored_report["engineering_audit"]
        case = _compared_case(raw, stored_report)
        self.assertEqual(case["thermal_limit_comparison"], result["thermal_limit_comparison"])
        self.assertEqual(case["metrics"]["model_C"]["value"], 20)
        self.assertIsNone(case["metrics"]["margin_K"]["value"])
        self.assertEqual(case["metrics"]["margin_K"]["reason"], _REASON)


if __name__ == "__main__":
    unittest.main()
