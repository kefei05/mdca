"""补件前后对比的命令行验收。"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from pathlib import Path

from mdca import review


ROOT = Path(__file__).resolve().parent


class ReviewCompareTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.source = self.path / "input.csv"
        self.header, self.unknown, self.wire, self.copper = (
            ROOT / "docs/预审模板.csv").read_text(encoding="utf-8-sig").splitlines()
        self.before = self.path / "before/review.json"
        self.after = self.path / "after/review.json"
        self.run_review("before", [self.unknown, self.wire, self.copper])

    def run_review(self, name, lines, expected=0, *, scope=None):
        self.source.write_text("\n".join([self.header, *lines]), encoding="utf-8")
        target = self.path / name
        argv = [str(self.source), "--out-dir", str(target), "--md", str(target / "review.md")]
        if name == "after":
            argv.extend(["--compare", str(self.before)])
        if scope is not None:
            argv.extend(["--scope", scope])
        console = io.StringIO()
        with redirect_stderr(io.StringIO()), redirect_stdout(console):
            self.assertEqual(review.main(argv), expected, console.getvalue())
        return console.getvalue()

    def test_corrected_with_evidence_and_removed_data(self):
        corrected = self.wire.replace("DEMO-wire", "DEMO-unknown")
        missing = self.copper.rsplit(",", 1)[0] + ","
        new = self.wire.replace("DEMO-wire", "DEMO-new")
        console = self.run_review("after", [missing, new, corrected])
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(summary["added"], ["DEMO-new"])
        self.assertEqual(summary["absent"], ["DEMO-wire"])
        changes = {row["case_id"]: row for row in summary["changes"]}
        self.assertEqual(changes["DEMO-unknown"]["checks_added"], ["C2b_turn_scaling_R"])
        self.assertEqual(changes["DEMO-unknown"]["findings_removed"], ["REVIEW:C2_turn_scaling_mismatch"])
        self.assertEqual(changes["DEMO-copper"]["checks_lost"], ["C2b_turn_scaling_R"])
        self.assertEqual(changes["DEMO-copper"]["findings_added"], ["REVIEW:C2_turn_scaling_mismatch"])
        for text in (console, self.after.with_suffix(".md").read_text(encoding="utf-8")):
            for fragment in ("补件对比", "AUDIT_REVIEW → AUDIT_PASS", "本轮未审", "DEMO-copper",
                             "DEMO-new", "DEMO-wire", "C2_turn_scaling_linear_bug"):
                self.assertIn(fragment, text)

    def test_same_finding_tracks_copper_to_iron_loss_in_real_csv_comparison(self):
        self.header = ("case_id,Tw_max[C],Pcu[W],Pfe[W],Ta[C],Pcu.source,Pcu.conservatism,Pfe.conservatism,"
                       "Ta.verified,Tw[C],Tw.verified,Rsa[K/W],Rsa.verified,Rws[K/W],Rws.verified")
        before = "A,155,10,1,20,benchA,optimistic,conservative,true,49.942,true,2,true,0.5,true"
        after = before.replace("optimistic,conservative", "conservative,optimistic")
        control = before.replace("A,", "B,").replace("benchA,", "benchB,")
        self.run_review("before", [before, control], scope="thermal")
        console = self.run_review("after", [control, after], scope="thermal")
        reports = [json.loads(path.read_text(encoding="utf-8")) for path in (self.before, self.after)]
        for document, field in zip(reports, ("Pcu", "Pfe")):
            case = next(row for row in document["rows"] if row["case_id"] == "A")
            self.assertEqual(case["block_codes"], ["V2_optimistic"])
            self.assertEqual(case["finding_fields"]["BLOCK:V2_optimistic"], [[field]])
            self.assertNotIn("tasks", case)
        comparison = reports[1]["comparison"]
        self.assertEqual(comparison["unchanged_count"], 1)
        row, = comparison["changes"]
        self.assertEqual(row["case_id"], "A")
        self.assertEqual(row["findings_added"], [])
        self.assertEqual(row["findings_removed"], [])
        self.assertEqual(row["finding_field_changes"], [
            {"severity": "BLOCK", "code": "V2_optimistic", "before": [["Pcu"]], "after": [["Pfe"]]},
        ])
        for text in (console, self.after.with_suffix(".md").read_text(encoding="utf-8")):
            self.assertIn("同一原因涉及字段变化 · BLOCK:V2_optimistic · Pcu → Pfe", text)

        legacy = reports[0]
        first_a = next(row for row in legacy["rows"] if row["case_id"] == "A")
        del first_a["finding_fields"]
        self.before.write_text(json.dumps(legacy), encoding="utf-8")
        console = self.run_review("after", [control, after], scope="thermal")
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(summary["finding_fields_unknown"], ["A"])
        self.assertEqual(summary["changes"], [])
        self.assertIn("同一原因的字段归属无法核对 · A", console)
        self.assertIn("仅比较已知项，另有 1 案字段归属待核，可能与变化案例重叠", console)

    def test_parameter_path_comparison_keeps_business_fields_and_legacy_unknown(self):
        from copy import deepcopy
        from mdca.audit_core import parse_case_doc
        from mdca.grading import load_config
        from mdca.review_compare import compare_reports

        case = {
            "schema": "1.0", "case_id": "Twin",
            "params": {"Pcu": {"value": 10, "unit": "W"}, "Pfe": {"value": 1, "unit": "W", "verified": False},
                       "Ta": {"value": 20, "unit": "C"}, "Tw": {"value": 49.942, "unit": "C", "verified": False}},
            "reported": {"Tw": {"value": 49.942, "unit": "C"}}, "limits": {"Tw_max": 155},
        }

        def report(document):
            row = review.review_one("twin.json", parse_case_doc(document, "twin.json"), load_config(),
                                    "thermal", purpose="thermal")
            return {"rows": [row], "versions": row["versions"]}

        before = report(case)
        case["params"]["Pfe"]["verified"] = True
        after = report(case)
        summary = compare_reports(before, after)
        change, = summary["changes"]
        self.assertEqual(change["findings_added"], [])
        self.assertEqual(change["findings_removed"], [])
        self.assertEqual(change["finding_field_changes"], [
            {"severity": "BLOCK", "code": "V2_unverified", "before": [["Pfe"], ["Tw"]], "after": [["Tw"]]},
        ])
        self.assertEqual(change["finding_parameter_path_changes"], [
            {"severity": "BLOCK", "code": "V2_unverified",
             "before": ["params.Pfe", "params.Tw"], "after": ["params.Tw"]},
        ])
        self.assertIn("params.Pfe、params.Tw → params.Tw", "\n".join(review.comparison_lines(summary)))

        legacy = deepcopy(before)
        del legacy["rows"][0]["finding_parameter_paths"]
        tampered = deepcopy(before)
        tampered["rows"][0]["finding_parameter_paths"]["BLOCK:V2_unverified"] = ["params.Tw", "reported.Tw"]
        incomplete = deepcopy(before)
        incomplete["rows"][0]["finding_parameter_paths"]["BLOCK:V2_unverified"] = ["params.Tw"]
        for old in (legacy, tampered, incomplete):
            summary = compare_reports(old, after)
            change, = summary["changes"]
            self.assertEqual(summary["finding_parameter_paths_unknown"], ["Twin"])
            self.assertNotIn("finding_parameter_path_changes", change)
            self.assertIn("finding_field_changes", change)

    def test_mutated_historical_parameter_evidence_only_marks_paths_unknown(self):
        from copy import deepcopy
        from mdca.audit_core import parse_case_doc
        from mdca.grading import load_config
        from mdca.review_compare import compare_reports

        twin = {
            "schema": "1.0", "case_id": "Twin",
            "params": {"Pcu": {"value": 10, "unit": "W"}, "Pfe": {"value": 1, "unit": "W"},
                       "Ta": {"value": 20, "unit": "C"}, "Tw": {"value": 49.942, "unit": "C", "verified": False}},
            "reported": {"Tw": {"value": 49.942, "unit": "C"}}, "limits": {"Tw_max": 155},
        }
        domain = deepcopy(twin)
        domain.update(case_id="Domain", domain={"Tw": {"interval": [20, 49], "temp_basis": "20C"}})
        domain["params"]["Tw"].update(verified=True, palette={"temp_basis": "20C"})
        rows = [review.review_one(f"twin.jsonl:{index}", parse_case_doc(document, f"twin.jsonl:{index}"),
                                  load_config(), "thermal", purpose="thermal")
                for index, document in enumerate((twin, domain), 1)]
        current = {"rows": rows, "versions": rows[0]["versions"]}
        fresh = compare_reports(current, deepcopy(current))
        self.assertEqual(fresh["changes"], [])
        self.assertNotIn("finding_parameter_paths_unknown", fresh)
        key = "BLOCK:V2_unverified"

        def raw(row):
            return row["engineering_audit"]["original_input"]

        def csv_source(row):
            row["source"] = row["engineering_audit"]["source"] = "twin.CSV:2"

        mutations = (
            (0, "重复路径", lambda row: row["finding_parameter_paths"][key].append("params.Tw")),
            (0, "其他分区", lambda row: row["finding_parameter_paths"].update({key: ["reported.Tw"]})),
            (0, "多字段", lambda row: row["finding_fields"].update({key: [["Tw"], ["Tw", "Pcu"]]})),
            (0, "组内重复", lambda row: row["finding_fields"].update({key: [["Tw", "Tw"]]})),
            (0, "重复组", lambda row: row["finding_fields"].update({key: [["Tw"], ["Tw"]]})),
            (0, "空字段组", lambda row: row["finding_fields"].update({key: None})),
            (0, "已核实", lambda row: raw(row)["params"]["Tw"].update(verified=True)),
            (0, "缺值", lambda row: raw(row)["params"]["Tw"].pop("value")),
            (0, "缺参数", lambda row: raw(row)["params"].pop("Tw")),
            (0, "工程来源冲突", lambda row: row["engineering_audit"].update(source="other.jsonl:1")),
            (0, "原案 ID 冲突", lambda row: raw(row).update(case_id="Other")),
            (0, "CSV", csv_source),
            (0, "缩放", lambda row: row["plugins"].append("scaling")),
            (0, "插件缺失", lambda row: row.update(plugins=None)),
            (0, "证据结构错误", lambda row: row.update(finding_parameter_paths=0)),
            (1, "缺域", lambda row: raw(row).pop("domain")),
            (1, "域字段错位", lambda row: raw(row).update(domain={"Ta": [19, 21]})),
        )
        for index, name, mutate in mutations:
            with self.subTest(name=name):
                previous = deepcopy(current)
                altered = previous["rows"][index]
                mutate(altered)
                summary = compare_reports(previous, current)
                self.assertEqual(summary["finding_parameter_paths_unknown"], [altered["case_id"]])
                self.assertTrue(all("finding_parameter_path_changes" not in change for change in summary["changes"]))

        conflict = deepcopy(twin)
        conflict["reported"]["Tw"]["value"] = 50
        row = review.review_one("twin.jsonl:1", parse_case_doc(conflict, "twin.jsonl:1"),
                                load_config(), "thermal", purpose="thermal")
        self.assertNotIn("finding_parameter_paths", row)
        row["finding_parameter_paths"] = {key: ["params.Tw"]}
        summary = compare_reports({"rows": [row], "versions": current["versions"]}, current)
        self.assertEqual(summary["finding_parameter_paths_unknown"], ["Twin"])
        self.assertTrue(all("finding_parameter_path_changes" not in change for change in summary["changes"]))

    def test_parameter_paths_reject_unit_mismatch_only_in_the_same_reported_field(self):
        from copy import deepcopy
        from mdca.audit_core import parse_case_doc
        from mdca.grading import load_config
        from mdca.review_compare import compare_reports

        twin = {
            "schema": "1.0", "case_id": "Twin",
            "params": {"Pcu": {"value": 10, "unit": "W"}, "Pfe": {"value": 1, "unit": "W"},
                       "Ta": {"value": 20, "unit": "C"}, "Tw": {"value": 49.942, "unit": "C", "verified": False}},
            "limits": {"Tw_max": 155},
        }

        def report(document):
            row = review.review_one("twin.json", parse_case_doc(document, "twin.json"), load_config(),
                                    "thermal", purpose="thermal")
            return {"rows": [row], "versions": row["versions"]}

        for section in ("reported", "_ai_reported"):
            for finding in ("BLOCK:V2_unverified", "REVIEW:D1_out_of_domain", "REVIEW:V2_benchmark_exempt"):
                with self.subTest(section=section, finding=finding):
                    doc = deepcopy(twin)
                    doc[section] = {"Tw": {"value": 49.942, "unit": "℃"}}
                    if finding == "REVIEW:D1_out_of_domain":
                        doc["params"]["Tw"]["verified"] = True
                        doc["domain"] = {"Tw": [20, 49]}
                    if finding == "REVIEW:V2_benchmark_exempt":
                        doc["benchmark"] = "SYN-基准名称"
                    current = report(doc)
                    paths = current["rows"][0]["finding_parameter_paths"]
                    self.assertEqual(paths, {finding: ["params.Tw"]})
                    doc[section]["Tw"]["unit"] = "K/W"
                    old = report(doc)
                    row = old["rows"][0]
                    self.assertIn("V1_unit", row["block_codes"])
                    self.assertEqual(row["finding_unit_sources"]["positions"], [f"{section}.Tw"])
                    self.assertNotIn("finding_parameter_paths", row)
                    row["finding_parameter_paths"] = paths
                    summary = compare_reports(old, current)
                    self.assertEqual(summary["finding_parameter_paths_unknown"], ["Twin"])
                    self.assertTrue(all("finding_parameter_path_changes" not in change for change in summary["changes"]))

        for section, field, unit in (("reported", "Ts", "K/W"), ("_ai_reported", "Ts", "K/W"),
                                     ("params", "Tw", "K/W")):
            with self.subTest(section=section, field=field):
                doc = deepcopy(twin)
                doc["reported"] = {"Tw": {"value": 49.942, "unit": "°C"}}
                doc["params"]["Pfe"]["verified"] = False
                old = report(doc)
                doc.setdefault(section, {}).setdefault(field, {"value": 45})["unit"] = unit
                doc["params"]["Pfe"]["verified"] = True
                current = report(doc)
                row = current["rows"][0]
                self.assertEqual(row["finding_unit_sources"]["positions"], [f"{section}.{field}"])
                summary = compare_reports(old, current)
                self.assertNotIn("finding_parameter_paths_unknown", summary)
                change, = summary["changes"]
                self.assertEqual(change["finding_parameter_path_changes"], [
                    {"severity": "BLOCK", "code": "V2_unverified",
                     "before": ["params.Pfe", "params.Tw"], "after": ["params.Tw"]},
                ])

    def test_named_benchmark_retains_valid_parameter_path_changes(self):
        from copy import deepcopy
        from mdca.audit_core import parse_case_doc
        from mdca.grading import load_config
        from mdca.review_compare import compare_reports

        document = {
            "schema": "1.0", "case_id": "Benchmark", "benchmark": "SYN-基准名称",
            "params": {"Pcu": {"value": 10, "unit": "W"}, "Pfe": {"value": 1, "unit": "W", "verified": False},
                       "Ta": {"value": 20, "unit": "C"}, "Tw": {"value": 49.942, "unit": "C", "verified": False}},
            "reported": {"Tw": {"value": 49.942, "unit": "C"}}, "limits": {"Tw_max": 155},
        }
        source = str(self.path / "named-benchmark.json")

        def report(raw):
            row = review.review_one("named-benchmark.json", parse_case_doc(raw, source), load_config(),
                                    "thermal", purpose="thermal")
            return {"rows": [row], "versions": row["versions"]}

        before = report(document)
        updated = deepcopy(document)
        updated["params"]["Pfe"]["verified"] = True
        after = report(updated)
        summary = compare_reports(before, after)
        self.assertNotIn("finding_parameter_paths_unknown", summary)
        change, = summary["changes"]
        self.assertEqual(change["finding_parameter_path_changes"], [
            {"severity": "REVIEW", "code": "V2_benchmark_exempt",
             "before": ["params.Pfe", "params.Tw"], "after": ["params.Tw"]},
        ])

    def test_raw_json_custom_parameter_keys_do_not_claim_known_fields(self):
        from verification_cases import cases

        source = self.path / "custom.json"
        reference = self.path / "custom-before" / "review.json"
        for name, key in (("custom-before", "Pcu、Pfe"), ("custom-after", "Pcu ")):
            with self.subTest(key=key):
                document = next(item["input"] for item in cases() if item["id"] == "T04")
                document["params"]["Pcu"]["verified"] = document["params"]["Pfe"]["verified"] = True
                document["params"][key] = {"value": 11, "unit": "W", "verified": False, "conservatism": "optimistic"}
                source.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
                target = self.path / name
                argv = [str(source), "--scope", "thermal", "--out-dir", str(target)]
                if name == "custom-after":
                    argv.extend(["--compare", str(reference)])
                console = io.StringIO()
                with redirect_stdout(console), redirect_stderr(io.StringIO()):
                    self.assertEqual(review.main(argv), 0)
                result = json.loads((target / "review.json").read_text(encoding="utf-8"))
                row, = result["rows"]
                self.assertIn("V2_optimistic", row["block_codes"])
                self.assertNotIn("BLOCK:V2_optimistic", row["finding_fields"])
                self.assertNotIn("tasks", row)
                if name == "custom-after":
                    summary = result["comparison"]
                    self.assertEqual(summary["finding_fields_unknown"], ["T04"])
                    self.assertFalse(any("finding_field_changes" in change for change in summary["changes"]))
                    self.assertNotIn("同一原因涉及字段变化", console.getvalue())
                    self.assertIn("同一原因的字段归属无法核对 · T04", console.getvalue())

    def test_task_field_group_projection_ignores_order_and_text_but_preserves_groups(self):
        from mdca.review_compare import _finding_field_delta, finding_field_groups

        def record(*groups):
            return {"finding_fields": finding_field_groups([
                {"severity": "BLOCK", "code": "V2_optimistic", "params": fields,
                 "message": "/private/evidence"}
                for fields in groups
            ])}

        finding = {"BLOCK:V2_optimistic"}
        original = record(["Pfe", "Pcu"], ["Ta"])
        self.assertEqual(original, {"finding_fields": {"BLOCK:V2_optimistic": [["Pcu", "Pfe"], ["Ta"]]}})
        self.assertEqual(_finding_field_delta(original, record(["Ta"], ["Pcu", "Pfe", "Pcu"], ["Pfe", "Pcu"]), finding),
                         ([], False))
        changes, unknown = _finding_field_delta(original, record(["Pcu", "Ta"], ["Pfe"]), finding)
        self.assertFalse(unknown)
        self.assertEqual(changes, [{"severity": "BLOCK", "code": "V2_optimistic",
                                   "before": [["Pcu", "Pfe"], ["Ta"]], "after": [["Pcu", "Ta"], ["Pfe"]]}])
        for unknown_field in ("Pcu、Pfe", "Pcu ", "/private/evidence"):
            self.assertEqual(_finding_field_delta(original, record(["Ta"], ["Pcu", unknown_field]), finding),
                             ([], True))
        tampered = {"finding_fields": {"BLOCK:V2_optimistic": [["Pcu", "/private/other"]]}}
        self.assertEqual(_finding_field_delta(tampered, original, finding), ([], True))

    def test_same_finding_tracks_point_locations_without_matching_points_between_rounds(self):
        from verification_cases import cases

        def run(name, units, *, reversed_points=False, prior=None, description=None, top_unit="W"):
            case = next(item["input"] for item in cases() if item["id"] == "T01")
            points = [{"x": index * 1000, "Pfe": {"value": index, "unit": unit}}
                      for index, unit in enumerate(units, 1)]
            case["operating_points"] = points[::-1] if reversed_points else points
            case["params"]["Pfe"]["unit"] = top_unit
            if description is not None:
                case["description"] = description
            source = self.path / f"{name}.json"
            source.write_text(json.dumps(case), encoding="utf-8")
            target = self.path / name
            argv = [str(source), "--scope", "thermal", "--out-dir", str(target),
                    "--md", str(target / "review.md")]
            if prior is not None:
                argv.extend(["--compare", str(prior)])
            console = io.StringIO()
            with redirect_stdout(console), redirect_stderr(io.StringIO()):
                self.assertEqual(review.main(argv), 0)
            report = target / "review.json"
            return report, json.loads(report.read_text(encoding="utf-8")), console.getvalue()

        def points(*indices):
            return {"positions": [f"operating_points[{n}].Pfe" for n in indices], "count": len(indices)}

        reference, old, _ = run("point-baseline", ("kW", "W"))
        both, _, _ = run("point-both", ("kW", "kW"))
        self.assertEqual(old["rows"][0]["finding_point_evidence"]["BLOCK:V1_unit"], points(0))
        self.assertEqual(old["rows"][0]["finding_fields"]["BLOCK:V1_unit"], [["Pfe"]])
        for name, units, reverse, baseline, left, right in (
            ("point-swap", ("W", "kW"), False, reference, points(0), points(1)),
            ("point-order", ("kW", "W"), True, reference, points(0), points(1)),
            ("point-swap-order", ("W", "kW"), True, reference, points(0), points(0)),
            ("point-one-left", ("W", "kW"), False, both, points(0, 1), points(1)),
        ):
            with self.subTest(name=name):
                path, report, console = run(name, units, reversed_points=reverse, prior=baseline)
                self.assertEqual(report["rows"][0]["finding_point_evidence"]["BLOCK:V1_unit"], right)
                self.assertEqual(report["comparison"]["unchanged_count"], 0)
                row, = report["comparison"]["changes"]
                self.assertEqual(row["finding_point_changes"], [{"severity": "BLOCK", "code": "V1_unit",
                                 "before": left, "after": right, "point_assignment": "unresolved"}])
                self.assertEqual(row["findings_removed"], [])
                self.assertEqual(row["findings_added"], [])
                for text in (console, path.with_suffix(".md").read_text(encoding="utf-8")):
                    self.assertIn("工况归属待核", text)
                    self.assertIn(f"原轮 {left['count']} 处", text)
                    self.assertIn(f"本轮 {right['count']} 处", text)
        for name, description in (("point-unchanged", None), ("point-description", "SYN unrelated description")):
            _, report, console = run(name, ("kW", "W"), prior=reference, description=description)
            self.assertEqual(report["comparison"]["changes"], [])
            self.assertNotIn("工况归属待核", console)

        copied_points = json.loads((self.path / "point-swap" / "review.json").read_text(encoding="utf-8"))
        copied_points = copied_points["rows"][0]["engineering_audit"]["original_input"]["operating_points"]
        for name, units in (("point-source-copied", ("W", "kW")), ("point-location-copied", ("kW", "W"))):
            with self.subTest(name=name):
                stale = json.loads(reference.read_text(encoding="utf-8"))
                row = stale["rows"][0]
                if name == "point-source-copied":
                    row["engineering_audit"]["original_input"]["operating_points"] = copied_points
                else:
                    row["finding_point_evidence"]["BLOCK:V1_unit"] = points(1)
                stale_ref = self.path / f"{name}-stale.json"
                stale_ref.write_text(json.dumps(stale), encoding="utf-8")
                _, report, console = run(name, units, prior=stale_ref)
                comparison = report["comparison"]
                self.assertEqual(comparison["finding_point_evidence_unknown"], ["T01"])
                self.assertFalse(any("finding_point_changes" in item for item in comparison["changes"]))
                self.assertIn("同一原因的工况位置证据不足 · T01", console)

        _, report, _ = run("point-genuine-zero", ("W", "W"), prior=reference, top_unit="kW")
        row, = report["comparison"]["changes"]
        self.assertEqual(row["finding_point_changes"][0]["after"], points())

        for number, patch in enumerate((
            {"BLOCK:V1_unit": {"positions": ["operating_points[0].x"], "count": 1}},
            {"BLOCK:V1_unit": {"positions": ["operating_points[1].Pfe"], "count": 1}},
            {},
            {"BLOCK:V1_unit": {"positions": [], "count": 0}},
        )):
            with self.subTest(patch=patch):
                tampered = self.path / "point-tampered.json"
                snapshot = json.loads(reference.read_text(encoding="utf-8"))
                snapshot["rows"][0]["finding_point_evidence"] = patch
                tampered.write_text(json.dumps(snapshot), encoding="utf-8")
                _, report, console = run(f"point-tampered-{number}", ("W", "kW"), prior=tampered)
                self.assertEqual(report["comparison"]["finding_point_evidence_unknown"], ["T01"])
                self.assertFalse(any("finding_point_changes" in row for row in report["comparison"]["changes"]))
                self.assertNotIn("原轮 0 处", console)

        legacy = self.path / "point-legacy.json"
        del old["rows"][0]["finding_point_evidence_sha256"]
        legacy.write_text(json.dumps(old), encoding="utf-8")
        _, report, console = run("point-legacy-after", ("W", "kW"), prior=legacy)
        self.assertEqual(report["comparison"]["finding_point_evidence_unknown"], ["T01"])
        self.assertEqual(report["comparison"]["changes"], [])
        self.assertIn("同一原因的工况位置证据不足 · T01", console)

    def test_point_evidence_rejects_unverified_sources_and_wrong_field_attribution(self):
        from mdca.review_compare import _finding_point_delta, finding_point_evidence, point_evidence_digest

        def issue(path, record, field="Pfe"):
            return {"severity": "BLOCK", "code": "V1_unit", "params": [field],
                    "detail": {"path": path, "record": record}}
        wrong = {"value": 1, "unit": "kW"}
        old = {"original_input": {"operating_points": [{"Pfe": wrong, "Tw": 40}]}}
        expected = {"BLOCK:V1_unit": {"positions": ["operating_points[0].Pfe"], "count": 1}}
        valid = issue("operating_points[0].Pfe", wrong)
        self.assertEqual(finding_point_evidence([valid, valid], old), expected)
        for invalid in (issue("operating_points[2].Pfe", wrong), issue("operating_points[00].Pfe", wrong),
                        issue("operating_points[0].Pfe/secret", wrong), issue("operating_points[0].Pfe", 999),
                        issue("operating_points[0].Pfe", wrong, field="Tw")):
            self.assertEqual(finding_point_evidence([valid, invalid], old), {"BLOCK:V1_unit": None})
        prior = {"engineering_audit": old, "finding_fields": {"BLOCK:V1_unit": [["Pfe"]]},
                 "finding_point_evidence": {"BLOCK:V1_unit": {"positions": ["operating_points[0].Tw"], "count": 1}}}
        after = {"engineering_audit": {"original_input": {"operating_points": [{"Pfe": wrong, "Tw": 41}]}},
                 "finding_fields": {"BLOCK:V1_unit": [["Pfe"]]}, "finding_point_evidence": expected}
        def bind(row):
            row["case_id"] = "T01"
            row["finding_point_evidence_sha256"] = point_evidence_digest(
                row["case_id"], row["engineering_audit"], row["finding_point_evidence"])

        bind(prior)
        bind(after)
        self.assertEqual(_finding_point_delta(prior, after, {"BLOCK:V1_unit"}, True), ([], True))
        prior["finding_point_evidence"] = expected
        bind(prior)
        self.assertEqual(_finding_point_delta(prior, after, {"BLOCK:V1_unit"}, False), ([], True))

    def test_unit_source_summary_labels_fixed_fields_when_point_remains_invalid(self):
        document = {"schema": "1.0", "case_id": "A",
                    "params": {field: {"value": value, "unit": unit, "verified": True}
                               for field, value, unit in (("Pcu", 10, "W"), ("Pfe", 1, "W"), ("Ta", 20, "C"),
                                                          ("Tw", 53.333, "C"))},
                    "limits": {"Tw_max": 155}, "reported": {"Tw": {"value": 53.333, "unit": "K"}},
                    "operating_points": [{"x": 1000, "Tw": {"value": 51, "unit": "K"}},
                                         {"x": 2000, "Tw": {"value": 56, "unit": "C"}}]}

        def run(name, prior=None):
            source = self.path / f"{name}.json"
            source.write_text(json.dumps(document), encoding="utf-8")
            out = self.path / name
            opts = [str(source), "--scope", "thermal", "--out-dir", str(out), "--md", str(out / "review.md")]
            if prior is not None:
                opts.extend(["--compare", str(prior)])
            console = io.StringIO()
            with redirect_stdout(console), redirect_stderr(io.StringIO()):
                self.assertEqual(review.main(opts), 0)
            return out / "review.json", console.getvalue()

        before, _ = run("unit-point-before")
        document["reported"]["Tw"]["unit"] = "C"
        after, console = run("unit-point-after", before)
        report = json.loads(after.read_text(encoding="utf-8"))
        row, = report["rows"]
        self.assertIn("V1_unit", row["block_codes"])
        change, = report["comparison"]["changes"]
        source_change, = change["finding_unit_source_changes"]
        self.assertEqual((source_change["before"]["count"], source_change["after"]["count"]), (1, 0))
        self.assertNotIn("finding_point_changes", change)
        self.assertEqual(change["findings_removed"], [])
        for text in (console, after.with_suffix(".md").read_text(encoding="utf-8")):
            line, = [line for line in text.splitlines() if "同一单位问题的申报位置与数量" in line]
            self.assertIn("原轮 1 处", line)
            self.assertIn("本轮 0 处", line)
            self.assertIn("仅统计固定字段，工况点另计", line)
            self.assertNotIn("已解决", line)

    def test_review_tracks_unit_source_swaps_and_reductions_by_case(self):
        import csv

        def case(param_unit, reported_unit):
            return {"schema": "1.0", "case_id": "A",
                    "params": {key: {"value": value, "unit": unit, "verified": True}
                               for key, value, unit in (("Pcu", 10, "W"), ("Pfe", 1, "W"), ("Ta", 20, "C"),
                                                        ("Tw", 53.333, param_unit))},
                    "limits": {"Tw_max": 155}, "reported": {"Tw": {"value": 53.333, "unit": reported_unit}}}

        def run(label, document, prior=None):
            source = self.path / (label + ".json")
            source.write_text(json.dumps(document), encoding="utf-8")
            target = self.path / label
            argv = [str(source), "--scope", "thermal", "--out-dir", str(target), "--md", str(target / "review.md"),
                    "--tasks", str(target / "tasks.csv")]
            if prior is not None:
                argv.extend(["--compare", str(prior)])
            console = io.StringIO()
            with redirect_stdout(console), redirect_stderr(io.StringIO()):
                self.assertEqual(review.main(argv), 0)
            report = target / "review.json"
            with (target / "tasks.csv").open(encoding="utf-8-sig", newline="") as stream:
                tasks = list(csv.DictReader(stream))
            return report, json.loads(report.read_text(encoding="utf-8")), console.getvalue(), tasks

        def locations(*paths):
            return {"positions": list(paths), "count": len(paths)}

        reported, reference, _, _ = run("unit-reported", case("C", "K"))
        both, _, _, _ = run("unit-both", case("K", "K"))
        self.assertEqual(reference["rows"][0]["finding_unit_sources"], locations("reported.Tw"))
        for label, prior, left in (("unit-exchange", reported, locations("reported.Tw")),
                                   ("unit-reduction", both, locations("params.Tw", "reported.Tw"))):
            with self.subTest(label=label):
                path, doc, console, tasks = run(label, case("K", "C"), prior)
                self.assertEqual(doc["rows"][0]["finding_unit_sources"], locations("params.Tw"))
                task, = [item for item in tasks if item["code"] == "V1_unit"]
                self.assertEqual(task["fields"], "Tw")
                self.assertIn("params.Tw", task["observation"])
                self.assertEqual(doc["comparison"]["unchanged_count"], 0)
                row, = doc["comparison"]["changes"]
                self.assertEqual(row["finding_unit_source_changes"], [
                    {"severity": "BLOCK", "code": "V1_unit", "before": left, "after": locations("params.Tw")},
                ])
                self.assertEqual(row["findings_added"], [])
                self.assertEqual(row["findings_removed"], [])
                self.assertNotIn("finding_field_changes", row)
                for text in (console, path.with_suffix(".md").read_text(encoding="utf-8")):
                    self.assertIn(f"原轮 {left['count']} 处", text)
                    self.assertIn("本轮 1 处（params.Tw）", text)

        changed = case("K", "C")
        changed["params"]["Pfe"]["unit"] = "kW"
        _, doc, _, _ = run("unit-exchange-plus-field", changed, reported)
        self.assertEqual(doc["comparison"]["unchanged_count"], 0)
        row, = doc["comparison"]["changes"]
        self.assertEqual(row["finding_field_changes"][0]["before"], [["Tw"]])
        self.assertEqual(row["finding_field_changes"][0]["after"], [["Pfe"], ["Tw"]])
        self.assertEqual(row["finding_unit_source_changes"][0]["before"], locations("reported.Tw"))
        self.assertEqual(row["finding_unit_source_changes"][0]["after"], locations("params.Pfe", "params.Tw"))

        changed["params"]["Tw"]["unit"] = "C"
        changed["reported"]["Tw"]["unit"] = "K"
        _, doc, _, _ = run("unit-only-extra-field", changed, reported)
        row, = doc["comparison"]["changes"]
        self.assertIn("finding_field_changes", row)
        self.assertNotIn("finding_unit_source_changes", row)

        before = case("C", "C")
        before["params"]["U_bus"] = {"value": 48, "unit": "V", "verified": True}
        before["meta"] = {"U_bus": {"value": 48, "unit": "A"}}
        path, ref, _, _ = run("unit-meta", before)
        self.assertEqual(ref["rows"][0]["finding_unit_sources"], locations("meta.U_bus"))
        before["params"]["U_bus"]["unit"] = "A"
        before["meta"]["U_bus"]["unit"] = "V"
        _, doc, _, _ = run("unit-param-from-meta", before, path)
        row, = doc["comparison"]["changes"]
        change, = row["finding_unit_source_changes"]
        self.assertEqual((change["before"], change["after"]), (locations("meta.U_bus"), locations("params.U_bus")))

        unchanged = case("C", "K")
        unchanged["description"] = "SYN unrelated description"
        _, doc, _, _ = run("unit-unrelated", unchanged, reported)
        self.assertEqual(doc["comparison"]["changes"], [])
        self.assertNotIn("finding_unit_sources_unknown", doc["comparison"])

        for label, edit in (
            ("unit-path-copied", lambda row: row.update(finding_unit_sources=locations("params.Tw"))),
            ("unit-legacy", lambda row: row.pop("finding_unit_sources_sha256")),
        ):
            tampered = json.loads(reported.read_text(encoding="utf-8"))
            edit(tampered["rows"][0])
            path = self.path / (label + "-prior.json")
            path.write_text(json.dumps(tampered), encoding="utf-8")
            _, doc, console, _ = run(label, case("K", "C"), path)
            self.assertEqual(doc["comparison"]["finding_unit_sources_unknown"], ["A"])
            self.assertFalse(any("finding_unit_source_changes" in row for row in doc["comparison"]["changes"]))
            self.assertIn("单位问题的申报位置证据不足 · A", console)

        base = case("C", "C")
        before = {**base, "reported": {"Tw": 53.333}, "_ai_reported": {"Tw": {"value": 53.333}}}
        after = {**base, "reported": {"Tw": {"value": 53.333}}, "_ai_reported": {"Tw": 53.333}}
        path, ref, _, _ = run("unit-ai-prior", before)
        self.assertEqual(ref["rows"][0]["finding_unit_sources"], locations("_ai_reported.Tw"))
        _, doc, _, _ = run("unit-ai-after", after, path)
        row, = doc["comparison"]["changes"]
        self.assertEqual(row["finding_unit_source_changes"][0]["before"], locations("_ai_reported.Tw"))
        self.assertEqual(row["finding_unit_source_changes"][0]["after"], locations("reported.Tw"))

    def test_unit_sources_require_matching_raw_value_unit_and_whitelisted_path(self):
        from mdca.review_compare import finding_unit_sources, unit_source_path

        value = {"value": 53.333, "unit": "K"}
        raw = {"params": {"Tw": {"value": 53.333}}, "reported": {"Tw": value},
               "meta": {"U_bus": {"value": 48, "unit": "A"}}}
        param = {"code": "V1_unit", "severity": "BLOCK", "params": ["Tw"],
                 "detail": {"path": "params.Tw", "value": 53.333, "unit": "", "expected_unit": "C"}}
        metadata = {"code": "V1_unit", "severity": "BLOCK", "params": ["U_bus"],
                    "detail": {"path": "meta.U_bus", "record": raw["meta"]["U_bus"], "expected_unit": "V"}}
        self.assertEqual(unit_source_path(param, raw), "params.Tw")
        self.assertEqual(unit_source_path(metadata, raw), "meta.U_bus")
        for extras in ({"path": "reported.Tw"}, {"value": 53.334}, {"path": "params.Tw "},
                       {"unit": "C"}, {"expected_unit": "K"}):
            invalid = {**param, "detail": {**param["detail"], **extras}}
            self.assertIsNone(unit_source_path(invalid, raw))
            self.assertIsNone(finding_unit_sources([param, invalid], {"original_input": raw}))
        mismatched_meta = {**metadata, "detail": {**metadata["detail"], "record": {"value": 49, "unit": "A"}}}
        self.assertIsNone(unit_source_path(mismatched_meta, raw))

    def test_cooling_reminder_disappearance_distinguishes_followup_evidence(self):
        from test_replay import thermal_case

        states = {
            "area-missing": "area_missing",
            "cooling-type-removed": "cooling_type_missing",
            "cooling-type-invalid": "cooling_type_invalid",
            "quantities-missing": "quantitative_evidence_missing",
            "checked": "checked",
            "check-skipped": "not_executed",
            "old-evidence": "evidence_unknown",
        }

        def run(label, docs, reference=None):
            source = self.path / f"{label}.jsonl"
            source.write_text("\n".join(json.dumps(doc) if isinstance(doc, dict) else doc for doc in docs),
                              encoding="utf-8")
            target = self.path / label
            argv = [str(source), "--scope", "thermal", "--out-dir", str(target),
                    "--md", str(target / "review.md")]
            if reference is not None:
                argv.extend(["--compare", str(reference)])
            console = io.StringIO()
            with redirect_stdout(console), redirect_stderr(io.StringIO()):
                self.assertEqual(review.main(argv), 2 if "{" in docs else 0)
            return target / "review.json", console.getvalue()

        def initial(name):
            case = thermal_case(name)
            case["meta"] = {"A_case": 0.01, "cooling_type": "natural"}
            return case

        before, _ = run("cooling-before", [initial(name) for name in (*states, "duplicate", "absent")])
        # 参考报告允许历史条目缺少原始输入投影，只能报告证据未知。
        reference = json.loads(before.read_text(encoding="utf-8"))
        legacy = next(row for row in reference["rows"] if row["case_id"] == "old-evidence")
        legacy["engineering_audit"].pop("original_input")
        before.write_text(json.dumps(reference), encoding="utf-8")

        cases = {name: initial(name) for name in (*states, "duplicate")}
        cases["area-missing"]["meta"].pop("A_case")
        cases["cooling-type-removed"]["meta"].pop("cooling_type")
        cases["cooling-type-invalid"]["meta"]["cooling_type"] = "unknown"
        cases["quantities-missing"]["meta"]["A_case"] = 0
        cases["checked"]["meta"]["cooling_type"] = "  FORCED_AIR  "
        cases["check-skipped"]["reported"].pop("Tw")
        cases["old-evidence"]["meta"].pop("A_case")
        cases["duplicate"]["meta"].pop("A_case")
        after, console = run("cooling-after", [*reversed(cases.values()), cases["duplicate"], "{"], before)
        report = json.loads(after.read_text(encoding="utf-8"))
        summary = report["comparison"]
        changes = {row["case_id"]: row for row in summary["changes"]}
        self.assertEqual(summary["ambiguous"], ["duplicate"])
        self.assertEqual(summary["absent"], ["absent"])
        self.assertTrue(summary["partial"])
        self.assertEqual({name: row["cooling_review"] for name, row in changes.items()}, states)
        self.assertEqual(changes["area-missing"]["checks_lost"], [])
        self.assertEqual(changes["area-missing"]["after"], "AUDIT_PASS")
        self.assertIn("I2_implied_resistance", changes["check-skipped"]["checks_lost"])
        self.assertEqual(changes["checked"]["findings_removed"], ["REVIEW:I2_cooling_regime_mismatch"])
        for name in ("cooling-type-removed", "cooling-type-invalid"):
            row = next(item for item in report["rows"] if item["case_id"] == name)
            check = next(item for item in row["engineering_audit"]["checks"] if item["check"] == "I2_implied_resistance")
            self.assertEqual(check["evidence"]["implied_h_eff_W_m2K"], 50.0)
        for text in (console, after.with_suffix(".md").read_text(encoding="utf-8")):
            for phrase in ("缺少机壳面积", "未记录冷却方式", "冷却方式不在参考范围表中", "缺少量级证据",
                           "已按本轮申报的冷却方式核对", "I2 本轮未执行", "量级核对证据未知"):
                self.assertIn(phrase, text)

    def test_unidentified_failures_qualify_same_id_findings(self):
        before = json.loads(self.before.read_text(encoding="utf-8"))
        # 旧版错误记录只有来源、阶段和原因。
        before["failures"] = [{"source": "input.csv:5", "stage": "input", "reason": "CSV 错误"}]
        self.before.write_text(json.dumps(before), encoding="utf-8")
        corrected = self.wire.replace("DEMO-wire", "DEMO-unknown")
        for bad_rows, counts, rerun in (([], {"reference": 1, "current": 0}, "基准轮"),
                                        (["无法解析", "列数错误"], {"reference": 1, "current": 2}, "两轮")):
            with self.subTest(counts=counts):
                console = self.run_review("after", [corrected, *bad_rows],
                                          expected=2 if bad_rows else 0)
                report = json.loads(self.after.read_text(encoding="utf-8"))
                summary = report["comparison"]
                self.assertEqual(summary["unidentified_failures"], counts)
                self.assertEqual(summary["changes"][0]["findings_removed"],
                                 ["REVIEW:C2_turn_scaling_mismatch"])
                for text in (console, self.after.with_suffix(".md").read_text(encoding="utf-8")):
                    for phrase in ("同名配对未充分核实", "不能把本轮未触发视为异常已解决",
                                   f"用原表重跑{rerun}或人工核对"):
                        self.assertIn(phrase, text)

    def test_unidentified_failure_counts_and_id_privacy(self):
        before = json.loads(self.before.read_text(encoding="utf-8"))
        for reference, current, expected in (
            ([], [], {"reference": 0, "current": 0}),
            ([{"case_id": "DEMO-unknown"}], [{"case_id": "known"}], {"reference": 0, "current": 0}),
            ([], [{"case_id": "=sensitive"}], {"reference": 0, "current": 1}),
            ([{"case_id": "private value"}, {"case_id": None}], [], {"reference": 2, "current": 0}),
        ):
            with self.subTest(expected=expected):
                summary = review.compare_reports({**before, "failures": reference},
                                                 {**before, "failures": current})
                self.assertEqual(summary["unidentified_failures"], expected)
                text = "\n".join(review.comparison_lines(summary))
                self.assertEqual("同名配对未充分核实" in text, any(expected.values()))
                if expected == {"reference": 0, "current": 1}:
                    self.assertIn("用原表重跑本轮或人工核对", text)
                for private in ("=sensitive", "private value"):
                    self.assertNotIn(private, json.dumps(summary))
                    self.assertNotIn(private, text)

    def test_same_values_and_reordered_rows(self):
        self.run_review("after", [self.wire, self.unknown, self.copper])
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        original = json.loads(self.before.read_text(encoding="utf-8"))["report_id"]
        self.assertEqual(summary["reference_report_id"], original)
        self.assertIn(original, self.after.with_suffix(".md").read_text(encoding="utf-8"))
        self.assertEqual(summary["changes"], [])
        self.assertEqual(summary["unchanged_count"], 3)

    def test_comparison_summary_distinguishes_results_from_changed_input(self):
        self.header = ("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pfe[W],Pfe.verified,Ta[C],Ta.verified,"
                       "p[1],p.verified,lambda_pm[mWb],lambda_pm.verified,Kt[mN.m/A],Kt.verified,"
                       "kw[1],kw.verified,Phi_pole[mWb],Phi_pole.verified,Kt.current_basis,"
                       "N_series[turns],N_series.verified,N_series.conservatism,N_series.source")
        values = ",155,10,true,1,true,20,true,2,true,10,true,30,true,0.8,true,1.25,true,peak,10,"
        declared = "true,,SYN"
        unverified = "false,conservative,SYN"
        self.run_review("before", ["Y" + values + unverified, "N" + values + declared, "S" + values + declared])
        console = self.run_review("after", ["Y" + values + declared, "N" + values + unverified, "S" + values + declared])
        report = json.loads(self.after.read_text(encoding="utf-8"))
        self.assertEqual([row["engineering_audit"]["status"] for row in report["rows"]], ["INCOMPLETE"] * 3)
        summary = report["comparison"]
        self.assertEqual(summary["unchanged_count"], 3)
        self.assertEqual(summary["changes"], [])
        self.assertEqual(summary["input_changed"], ["N", "Y"])
        for text in (console, self.after.with_suffix(".md").read_text(encoding="utf-8")):
            self.assertIn("已配对案例的已知审计结果 · 未见变化 3 案，记录到变化 0 案", text)
            self.assertIn("审计输入与来源证据另列", text)
            self.assertIn("审计输入变化 · N、Y", text)
            self.assertNotIn("两轮已知记录相同", text)

    def test_input_change_without_a_different_verdict(self):
        console = self.run_review("after", [self.wire.replace(",13.6,", ",13.7,")])
        report = json.loads(self.after.read_text(encoding="utf-8"))
        summary = report["comparison"]
        self.assertEqual(summary["changes"], [])
        self.assertEqual(summary["input_changed"], ["DEMO-wire"])
        self.assertEqual(summary["evidence_changed"], [])
        self.assertIn("审计输入变化 · DEMO-wire", console)
        self.assertEqual(report["trace"][0]["source"], "input.csv:2")
        self.assertNotIn("case_hash", report["rows"][0])

    def test_evidence_changed_without_declared_hash(self):
        evidence = self.path / "measured.txt"
        self.header += ",source_path"
        row = self.wire + ",measured.txt"
        evidence.write_bytes(b"first")
        self.run_review("before", [row])
        evidence.write_bytes(b"second")
        console = self.run_review("after", [row])
        report = json.loads(self.after.read_text(encoding="utf-8"))
        summary = report["comparison"]
        self.assertEqual(summary["changes"], [])
        self.assertEqual(summary["input_changed"], ["DEMO-wire"])
        self.assertEqual(summary["evidence_changed"], ["DEMO-wire"])
        item = report["trace"][0]["sources"][0]
        self.assertEqual(item["name"], "measured.txt")
        self.assertIsNone(item["expected"])
        self.assertEqual(len(item["actual"]), 64)
        for text in (console, self.after.with_suffix(".md").read_text(encoding="utf-8")):
            self.assertIn("未声明哈希", text)
            self.assertIn("证据变化 · DEMO-wire", text)

    def test_evidence_notice_distinguishes_declared_hash_from_file_content(self):
        evidence = self.path / "measured.txt"
        content = b"same content"
        evidence.write_bytes(content)
        self.header += ",source_path,source_sha256"
        row = self.wire + ",measured.txt,"
        self.run_review("before", [row])
        notice = "证据变化表示来源核验记录有变化。文件内容是否变化，请核对两轮实际 SHA-256。"
        self.assertNotIn(notice, self.run_review("after", [row]))
        self.assertNotIn(notice, self.after.with_suffix(".md").read_text(encoding="utf-8"))

        console = self.run_review("after", [row + sha256(content).hexdigest()])
        before, after = (json.loads(path.read_text(encoding="utf-8")) for path in (self.before, self.after))
        old, new = (report["trace"][0]["sources"][0] for report in (before, after))
        self.assertEqual(old["actual"], new["actual"])
        self.assertIsNone(old["expected"])
        self.assertEqual(new["expected"], new["actual"])
        self.assertEqual(after["comparison"]["evidence_changed"], ["DEMO-wire"])
        for text in (console, self.after.with_suffix(".md").read_text(encoding="utf-8")):
            self.assertIn("证据变化 · DEMO-wire", text)
            self.assertIn(notice, text)

    def test_legacy_reference_or_incompatible_digest(self):
        prior = json.loads(self.before.read_text(encoding="utf-8"))
        prior["versions"]["grading"] = "other"
        prior["trace"][1]["case_hash_version"] += 1
        self.before.write_text(json.dumps(prior), encoding="utf-8")
        console = self.run_review("after", [self.wire])
        self.assertIn("配置有变化", console)
        self.assertIn("输入无法核对 · DEMO-wire", console)
        del prior["versions"], prior["trace"]
        self.before.write_text(json.dumps(prior), encoding="utf-8")
        console = self.run_review("after", [self.wire])
        self.assertIn("参照报告缺少版本", console)
        self.assertIn("已配对案例的已知审计结果", console)
        self.assertIn("输入无法核对 · DEMO-wire", console)
        self.assertNotIn("两轮已知记录相同", console)
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(summary["input_unknown"], ["DEMO-wire"])
        self.assertEqual(summary["input_changed"], [])

    def test_invalid_trace_rejected_before_publish(self):
        prior = json.loads(self.before.read_text(encoding="utf-8"))
        for bad in ([], list(reversed(prior["trace"])), [{"case_hash": "bad"}] * 3):
            self.before.write_text(json.dumps(dict(prior, trace=bad)), encoding="utf-8")
            self.run_review("after", [self.wire], expected=2)
            self.assertFalse(self.after.exists())

    def test_duplicate_ids_are_ambiguous(self):
        self.run_review("after", [self.wire, self.wire])
        summary = json.loads(self.after.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(summary["ambiguous"], ["DEMO-wire"])
        self.assertEqual(summary["unchanged_count"], 0)

    def test_invalid_reference_protects_reports(self):
        self.after.parent.mkdir()
        self.after.write_bytes(b"previous")
        for payload in (b"[]", b"bad", b'{"rows":[]}', b'{"schema":"1.0","generated_by":"review.py","rows":[{}]}'):
            with self.subTest(payload=payload):
                self.before.write_bytes(payload)
                self.run_review("after", [self.wire], expected=2)
                self.assertEqual(self.after.read_bytes(), b"previous")

    def test_reference_cannot_be_overwritten(self):
        original = self.before.read_bytes()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            status = review.main([str(self.source), "--out-dir", str(self.before.parent),
                                  f"--compare={self.before}"])
        self.assertEqual(status, 2)
        self.assertEqual(self.before.read_bytes(), original)
