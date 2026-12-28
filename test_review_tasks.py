"""补件清单按问题分行、保留覆盖缺口和手工回复。"""
import csv
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from copy import copy, deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mdca import cli
from mdca.audit_core import audit
from mdca.review import _csv_numeric_guidance, _review_json_row, collect_cases, review_guidance


ROOT = Path(__file__).resolve().parent
DEMO = ROOT / "docs/预审模板.csv"
E5 = ROOT / "cases_edge/E5_aligned_temp_basis_out_of_domain.json"


class ReviewTasksTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tasks = self.root / "return" / "补件.csv"
        self.report = self.root / "review.json"
        self.md = self.root / "review.md"

    def invoke(self, *sources, expected=0, compare=None, scope=None):
        stdout = io.StringIO()
        args = ["review", *(str(f) for f in sources), "--out-dir", str(self.root),
                "--md", str(self.md), "--tasks", str(self.tasks)]
        if compare is not None:
            args.extend(("--compare", str(compare)))
        if scope is not None:
            args.extend(("--scope", scope))
        with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(args), expected, stdout.getvalue())
        return stdout.getvalue()

    def records(self):
        self.assertTrue(self.tasks.read_bytes().startswith(b"\xef\xbb\xbf"))
        with self.tasks.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def test_task_fields_and_unreviewed_coverage(self):
        self.invoke(DEMO, E5)
        records = self.records()
        domain = next(r for r in records if r["code"] == "D1_out_of_domain")
        self.assertEqual(domain["kind"], "REVIEW")
        self.assertIn("Pcu", domain["fields"])
        self.assertIn("13.6–13.8 W", domain["observation"])
        self.assertIn("校准记录", domain["action"])
        winding = next(r for r in records if r["kind"] == "BLOCK")
        self.assertEqual(winding["case_id"], "DEMO-copper")
        self.assertEqual(winding["source"], "预审模板.csv:4")
        self.assertIn("线规", winding["action"])
        self.assertEqual(winding["response"], "")
        self.assertEqual(winding["reviewer"], "")
        wire = [r for r in records if r["case_id"] == "DEMO-wire"]
        self.assertEqual([r["kind"] for r in wire], ["SCOPE"])
        self.assertIn("N_series", wire[0]["fields"])
        self.assertIn("C1a", wire[0]["observation"])
        self.assertTrue(all(len(r["case_hash"]) == 64 for r in records))

    def test_palette_guidance_from_mixed_batch_can_be_copied_back_to_csv(self):
        from mdca.audit_core import OPTIONAL, REQUIRED_A
        from mdca.csv_input import read_csv

        table = self.root / "mixed.CSV"
        companion = self.root / "companion.json"
        header = ("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pcu.source,Pfe[W],Pfe.verified,Ta[C],Ta.verified,"
                  "N_ref[turns],N_ref.verified,N_coil[turns],N_coil.verified,R_ref[Ohm],R_ref.verified,"
                  "R_phase[Ohm],R_phase.verified,Kt[mN.m/A],Kt.verified,lambda_pm[mWb],lambda_pm.verified,p[1],p.verified")
        row = ("CSV-A,155,13.6,true,R_phase.palette.winding_constraint,5.33,true,25,true,"
               "8,true,6,true,0.032,true,0.024,true,30,true,10,true,2,true")
        table.write_text(header + "\n" + row + "\n", encoding="utf-8")
        _, document, error = next(read_csv(table, {**REQUIRED_A, **OPTIONAL}))
        self.assertIsNone(error)
        document["case_id"] = "JSON-A"
        companion.write_text(json.dumps(document), encoding="utf-8")
        console = self.invoke(table, companion)
        markdown = self.md.read_text(encoding="utf-8")
        tasks = self.records()
        fields = {item["case_id"]: item["fields"].split("、") for item in tasks if item["kind"] == "SCOPE"}
        copied = [field for field in fields["CSV-A"] if field.startswith(("R_phase.", "Kt."))]
        self.assertEqual(copied, ["Kt.current_basis", "R_phase.winding_constraint"])
        self.assertIn("Kt.palette.current_basis", fields["JSON-A"])
        self.assertIn("R_phase.palette.winding_constraint", fields["JSON-A"])
        observations = {item["case_id"]: item["observation"] for item in tasks
                        if item["code"] == "C2_turn_scaling_mismatch"}
        self.assertIn("请声明 R_phase.winding_constraint 为", observations["CSV-A"])
        self.assertIn("请声明 R_phase.palette.winding_constraint 为", observations["JSON-A"])
        for text in (console, markdown):
            for expected in ("请声明 R_phase.winding_constraint 为", "请声明 R_phase.palette.winding_constraint 为",
                             "未审 C1b_kt_flux · Kt.current_basis", "未审 C1b_kt_flux · Kt.palette.current_basis"):
                self.assertIn(expected, text)
        previous = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(previous["rows"][0]["engineering_audit"]["original_input"]["params"]["Pcu"]["source"],
                         "R_phase.palette.winding_constraint")

        reference = self.root / "before.json"
        self.report.replace(reference)
        self.tasks = self.root / "after-tasks.csv"
        values = {"Kt.current_basis": "peak", "R_phase.winding_constraint": "fixed_wire"}
        table.write_text(header + "," + ",".join(copied) + "\n" + row + "," +
                         ",".join(values[field] for field in copied) + "\n", encoding="utf-8")
        self.invoke(table, companion, compare=reference)
        new = json.loads(self.report.read_text(encoding="utf-8"))
        changed, = new["comparison"]["changes"]
        self.assertEqual(changed["case_id"], "CSV-A")
        self.assertEqual(changed["checks_added"], ["C1b_kt_flux", "C2b_turn_scaling_R"])
        fixed = next(item for item in new["rows"] if item["case_id"] == "CSV-A")
        self.assertEqual(fixed["engineering_audit"]["status"], "INCOMPLETE")

    def test_csv_numeric_guidance_distinguishes_header_states_and_preserves_scope(self):
        from mdca.audit_core import OPTIONAL, REQUIRED_A
        from mdca.csv_input import read_csv

        header = ("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pfe[W],Pfe.verified,Ta[C],Ta.verified,p[1],p.verified,"
                  "lambda_pm[mWb],lambda_pm.verified,Kt[mN.m/A],Kt.verified,kw[1],kw.verified,"
                  "Phi_pole[mWb],Phi_pole.verified")
        data = "155,10,true,1,true,20,true,2,true,10,true,30,true,0.8,true,1.25,true"

        def table(name, columns="", cells=""):
            path = self.root / f"{name}.csv"
            path.write_text(f"{header}{columns}\n{name},{data}{cells}\n", encoding="utf-8")
            return path

        absent = table("Absent")
        blank = table("Blank", ",N_series[turns],Rws[K/W],n_rpm[RPM]", ",,,")
        wrong = table("Wrong", ",N_series[1],Rws[K]", ",,0.5")
        _, original, error = next(read_csv(absent, {**REQUIRED_A, **OPTIONAL}))
        self.assertIsNone(error)
        companion = self.root / "companion.json"
        external = "CSV 数值列 N_series[turns] [链接](https://example.invalid) <script>x</script> `foreign`"
        companion.write_text(json.dumps({**original, "case_id": "JSON", "source_type": external}), encoding="utf-8")
        console = self.invoke(absent, blank, wrong, companion)
        markdown = self.md.read_text(encoding="utf-8")
        scopes = {row["case_id"]: row for row in self.records() if row["kind"] == "SCOPE"}
        self.assertIn("N_series", scopes["Absent"]["fields"].split("、"))
        self.assertIn("Kt.current_basis", scopes["Absent"]["fields"].split("、"))
        self.assertNotIn("N_series[turns]", scopes["Absent"]["fields"])
        self.assertIn("Kt.palette.current_basis", scopes["JSON"]["fields"].split("、"))
        self.assertNotIn("CSV 数值列", scopes["JSON"]["action"])
        def group(case_id, action):
            return next(part for part in scopes[case_id]["action"].split("。") if part.startswith(action))

        self.assertIn("N_series[turns]", group("Absent", "缺列可加"))
        for expected in ("N_series[turns]", "Rws[K/W]", "n_rpm[rpm]"):
            self.assertIn(expected, group("Blank", "已有列补原格"))
        for expected in ("N_series[turns]", "Rws[K/W]"):
            self.assertIn(expected, group("Wrong", "核对已有值和单位"))
        self.assertIn("不能直接改表头或重复加列", scopes["Wrong"]["action"])
        self.assertNotIn("N_series[1]", scopes["Wrong"]["action"])
        self.assertNotIn("Rws[K]", scopes["Wrong"]["action"])
        generated = [line for line in markdown.splitlines() if line.startswith("- CSV 数值列")]
        self.assertTrue(generated)
        marker = "`N_series[turns]`"
        self.assertTrue(all(marker in line for line in generated))
        self.assertTrue(all(r"N_series\[turns\]" not in line for line in generated))
        from mdca.review import _md
        self.assertIn(_md(external), markdown)
        self.assertNotIn(external, markdown)
        for text in (console, markdown.replace("`", "")):
            self.assertIn("I_rms[A]", text)
            self.assertIn("I_peak[A]", text)
            self.assertIn("C2a 按电流口径选择", text)
            self.assertIn("C2b 按匝数口径选择", text)
            self.assertIn("C2c 槽满率分子备选", text)
            self.assertIn("C2c 槽满率分母备选", text)
            self.assertIn("按实际槽满率口径配对", text)
            self.assertIn("C1a 需要每相串联匝数 N_series[turns]，不可用 N_coil[turns] 代填", text)
            self.assertIn("N_coil[turns]", text)
            self.assertNotIn("I_rms | I_peak[A]", text)

        before = self.root / "before.json"
        self.report.replace(before)
        before_rows = json.loads(before.read_text(encoding="utf-8"))["rows"]
        for entry in before_rows:
            self.assertNotIn("csv_numeric_columns", entry)
        copied = next(token for token in generated[0].split("`") if token == "N_series[turns]")
        fixed = table("Absent", "," + copied + ",N_series.verified", ",10,true")
        self.tasks = self.root / "added-tasks.csv"
        self.invoke(fixed, compare=before)
        current = json.loads(self.report.read_text(encoding="utf-8"))
        change, = current["comparison"]["changes"]
        self.assertIn("C1a_flux_linkage", change["checks_added"])
        self.assertEqual(current["rows"][0]["engineering_audit"]["status"], "INCOMPLETE")
        after = self.root / "after.json"
        self.report.replace(after)
        self.tasks = self.root / "lost-tasks.csv"
        self.invoke(table("Absent"), compare=after)
        current = json.loads(self.report.read_text(encoding="utf-8"))
        change, = current["comparison"]["changes"]
        self.assertIn("C1a_flux_linkage", change["checks_lost"])

    def test_csv_numeric_plan_binds_header_actions_to_report_row_and_original_input(self):
        from hashlib import sha256

        source = self.root / "design.csv"
        companion = self.root / "other.json"
        companion.write_text(json.dumps({
            "schema": "1.0", "case_id": "JSON",
            "params": {field: {"value": value, "unit": unit, "verified": True}
                       for field, value, unit in (("Pcu", 10, "W"), ("Pfe", 1, "W"), ("Ta", 20, "C"))},
            "limits": {"Tw_max": 155},
        }), encoding="utf-8")
        header = ("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pcu.source,Pfe[W],Pfe.verified,Ta[C],Ta.verified,"
                  "p[1],p.verified,kw[1],kw.verified,Phi_pole[mWb],Phi_pole.verified,n_rpm[RPM],Rws[K/W]")
        data = "155,10,true,PRIVATE-TEXT,1,true,20,true,2,true,0.8,true,1.25,true,,0.5"

        def expected_digest(report_id, row, trace, plan):
            bound = [report_id, row["case_id"], row["input_sequence"], row["source"],
                     trace["case_hash_version"], trace["case_hash"],
                     row["engineering_audit"]["original_input"]["params"], plan]
            return sha256(json.dumps(bound, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()

        captures = []
        for number, (column, placeholder, action) in enumerate((
            ("", "", "add"), (",N_series[turns]", ",", "fill"), (",N_series[PRIVATE-UNIT]", ",", "check_unit"),
        )):
            source.write_text(f"{header}{column}\nA,{data}{placeholder}\nB,{data}{placeholder}\n", encoding="utf-8")
            self.tasks = self.root / f"plan-{number}.csv"
            self.invoke(source, companion)
            report = json.loads(self.report.read_text(encoding="utf-8"))
            row, other, json_row = report["rows"]
            trace, other_trace, _ = report["trace"]
            plan = row["csv_numeric_plan"]
            self.assertEqual(set(plan), {"version", "direct", "alternatives", "series_for_c1a"})
            self.assertEqual(plan["version"], 1)
            self.assertIs(plan["series_for_c1a"], True)
            self.assertIn(["N_series[turns]", action], plan["direct"])
            self.assertIn(["n_rpm[rpm]", "fill"], plan["direct"])
            self.assertEqual(plan["alternatives"]["C2b"], [["N_series[turns]", action], ["N_coil[turns]", "add"]])
            self.assertEqual(set(plan["alternatives"]), {"C2a", "C2b", "C2c_numerator", "C2c_denominator"})
            self.assertNotIn("PRIVATE", json.dumps(plan))
            self.assertNotIn("csv_numeric_plan", json_row)
            self.assertNotIn("csv_numeric_plan_sha256", json_row)
            self.assertEqual(row["csv_numeric_plan_sha256"], expected_digest(report["report_id"], row, trace, plan))
            self.assertEqual(other["csv_numeric_plan_sha256"],
                             expected_digest(report["report_id"], other, other_trace, other["csv_numeric_plan"]))
            self.assertNotEqual(row["csv_numeric_plan_sha256"], other["csv_numeric_plan_sha256"])
            captures.append((report["report_id"], row, trace, plan))

        self.assertEqual(len({trace["case_hash"] for _, _, trace, _ in captures}), 1)
        self.assertEqual(len({row["csv_numeric_plan_sha256"] for _, row, _, _ in captures}), 3)
        old_id, row, trace, plan = captures[0]
        other_id, _, _, other_plan = captures[1]
        self.assertNotEqual(row["csv_numeric_plan_sha256"], expected_digest(other_id, row, trace, plan))
        self.assertNotEqual(row["csv_numeric_plan_sha256"], expected_digest(old_id, row, trace, other_plan))

    def test_csv_numeric_plan_requires_header_state_and_row_binding(self):
        case = SimpleNamespace(params={"N_series": object()})
        guidance = _csv_numeric_guidance(case, ["N_series"], {"N_series": True}, [])
        self.assertEqual(guidance.plan["direct"], [["N_series[turns]", "check_reason"]])
        self.assertEqual(guidance.plan["alternatives"], {})
        self.assertIsNone(_csv_numeric_guidance(case, ["N_series"], None, []).plan)
        self.assertEqual(_csv_numeric_guidance(case, [], {"N_series": True}, []), "")
        self.assertEqual(_review_json_row({"case_id": "A", "guidance": [guidance]}, "R-example"), {"case_id": "A"})

    def test_csv_numeric_report_compacts_only_when_needed_by_viewer(self):
        source = self.root / "design.csv"
        source.write_text("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pcu.source,Pfe[W],Ta[C]\n"
                          "A,155,10,true,合成来源,1,20\n", encoding="utf-8")
        option = "mdca.review._REVIEW_VIEWER_MAX_BYTES"
        warning = "请拆分批次"
        self.assertNotIn(warning, self.invoke(source))
        original = self.report.read_bytes()
        expected = json.loads(original)
        self.assertIn("csv_numeric_plan", expected["rows"][0])
        self.assertIn("合成来源".encode("utf-8"), original)

        with patch("mdca.review.uuid4", return_value=SimpleNamespace(hex=expected["report_id"][2:])):
            with patch(option, len(original)):
                self.tasks = self.root / "threshold-equal.csv"
                self.assertNotIn(warning, self.invoke(source))
                self.assertEqual(len(self.report.read_bytes()), len(original))
            with patch(option, len(original) - 1):
                self.tasks = self.root / "threshold-over.csv"
                self.assertNotIn(warning, self.invoke(source))
                compact = self.report.read_bytes()
                self.assertLess(len(compact), len(original))
                actual = json.loads(compact)
                self.assertEqual(compact, json.dumps(actual, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                self.assertEqual(actual | {"generated_at": expected["generated_at"]}, expected)
            with patch(option, len(compact) - 1):
                self.tasks = self.root / "threshold-still-large.csv"
                self.assertIn(warning, self.invoke(source))
                self.assertEqual(len(self.report.read_bytes()), len(compact))

        with patch(option, 1):
            self.tasks = self.root / "threshold-no-plan.csv"
            self.assertNotIn(warning, self.invoke(E5))
            self.assertTrue(self.report.read_bytes().splitlines()[1].startswith(b'  "schema"'))

    def test_csv_numeric_guidance_can_be_copied(self):
        original = _csv_numeric_guidance(SimpleNamespace(params={}), ["N_series"], {}, [])
        shallow = copy(original)
        deep = deepcopy(original)
        self.assertEqual(shallow, original)
        self.assertEqual(deep, original)
        self.assertEqual(shallow.plan, original.plan)
        self.assertEqual(deep.plan, original.plan)
        deep.plan["direct"][0][1] = "fill"
        self.assertEqual(original.plan["direct"], [["N_series[turns]", "add"]])

    def test_markdown_csv_numeric_columns_match_complete_names(self):
        source = self.root / "unit.csv"
        fields = ("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pfe[W],Pfe.verified,Ta[C],Ta.verified,"
                  "lambda_pm[mWb],lambda_pm.verified,Kt[mN.m/A],Kt.verified,kw[1],kw.verified,"
                  "Phi_pole[mWb],Phi_pole.verified,Kt.current_basis,alpha_p[turns],alpha_p.verified")
        cells = "C,155,10,true,1,true,20,true,10,true,30,true,0.8,true,1.25,true,peak,0.75,true"
        for missing_p in (False, True):
            with self.subTest(missing_p=missing_p):
                columns = fields if missing_p else fields + ",p[1],p.verified"
                values = cells if missing_p else cells + ",2,true"
                source.write_text(columns + "\n" + values + "\n", encoding="utf-8")
                self.tasks = self.root / f"unit-{missing_p}.csv"
                self.invoke(source)
                scope, = [row for row in self.records() if row["kind"] == "SCOPE"]
                self.assertIn("alpha_p[1]", scope["action"])
                markdown = self.md.read_text(encoding="utf-8")
                line, = [line for line in markdown.splitlines() if line.startswith("- CSV 数值列")]
                code_tokens = line.split("`")[1::2]
                self.assertIn("alpha_p[1]", code_tokens)
                self.assertNotIn("alpha_`p[1]", line)
                self.assertEqual("p[1]" in code_tokens, missing_p)

    def test_csv_header_metadata_does_not_change_case_identity(self):
        from mdca.audit_core import audit, parse_case_doc
        from mdca.case_io import collect_candidates

        paths = []
        for index, (column, cell) in enumerate((("", ""), (",N_series[turns]", ","), (",N_series[1]", ","))):
            path = self.root / f"header-{index}.csv"
            path.write_text(f"case_id,Tw_max[C],Pcu[W],Pfe[W],Ta[C]{column}\nA,155,10,1,20{cell}\n",
                            encoding="utf-8")
            paths.append(str(path))
        candidates, failures = collect_candidates(paths, parse_case_doc)
        self.assertEqual(failures, [])
        self.assertEqual([candidate.csv_numeric_columns.get("N_series") for candidate in candidates],
                         [None, True, False])
        self.assertEqual(len({audit(candidate.case)["provenance"]["case_hash"] for candidate in candidates}), 1)

    def test_conservative_notices_follow_real_info_for_csv_and_json(self):
        source = self.root / "thermal.csv"
        source.write_text(
            "case_id,Tw_max[C],Pcu[W],Pcu.verified,Pcu.conservatism,Pcu.source,Pfe[W],Pfe.verified,"
            "Ta[C],Ta.verified,Tw[C],Tw.verified,Rsa[K/W],Rsa.verified,Rws[K/W],Rws.verified\n"
            "A,155,10,false,conservative,SYN-PRIVATE-CSV,1,true,20,true,49.942,true,2,true,0.5,true\n"
            "Control,155,10,true,conservative,,1,true,20,true,49.942,true,2,true,0.5,true\n"
            "Optimistic,155,10,false,optimistic,,1,true,20,true,49.942,true,2,true,0.5,true\n",
            encoding="utf-8",
        )
        other = self.root / "thermal.json"
        params = {field: {"value": value, "unit": unit, "verified": True}
                  for field, value, unit in (("Pcu", 10, "W"), ("Pfe", 1, "W"), ("Ta", 20, "C"),
                                              ("Tw", 49.942, "C"), ("Rsa", 2, "K/W"), ("Rws", 0.5, "K/W"))}
        for field in ("Pcu", "Pfe"):
            params[field].update(verified=False, conservatism="conservative", source="SYN-PRIVATE-JSON")
        other.write_text(json.dumps({"schema": "1.0", "case_id": "JSON", "params": params,
                                     "limits": {"Tw_max": 155}}), encoding="utf-8")

        stdout = self.invoke(source, other, scope="thermal")
        markdown = self.md.read_text(encoding="utf-8")
        report = json.loads(self.report.read_text(encoding="utf-8"))
        rows = {row["case_id"]: row for row in report["rows"]}
        self.assertEqual(rows["A"]["engineering_audit"]["status"], "PASS")
        self.assertEqual(rows["A"]["engineering_audit"]["coverage"]["required_executed"], 2)
        self.assertEqual(rows["Optimistic"]["engineering_audit"]["status"], "BLOCK")
        expected = {("A", "Pcu"), ("JSON", "Pcu"), ("JSON", "Pfe")}
        candidates, failures = collect_cases([str(source), str(other)])
        self.assertEqual(failures, [])
        conservative_issues = [(case.case_id, field)
                               for _, case in candidates
                               for issue in audit(case, purpose="thermal")["validation"]["issues"]
                               if issue["code"] == "V2_conservative" and issue["severity"] == "INFO"
                               for field in issue["params"]]
        self.assertCountEqual(conservative_issues, expected)
        tasks = [task for task in self.records() if task["code"] == "V2_conservative"]
        self.assertCountEqual([(task["case_id"], task["fields"]) for task in tasks], expected)
        for task in tasks:
            self.assertEqual(len(task), 15)
            self.assertEqual(task["kind"], "INFO")
            self.assertEqual(task["observation"], f"{task['fields']} 未核实，已按保守方向申报")
            self.assertIn("回查申报依据", task["action"])
            if task["case_id"] == "A":
                self.assertNotIn("params.", task["action"])
        for text in (stdout, markdown):
            self.assertEqual(text.count("V2_conservative · "), 3)
            self.assertIn("V2_conservative · Pfe 未核实，已按保守方向申报", text)
            self.assertNotIn("SYN-PRIVATE", text)
        self.assertNotIn("SYN-PRIVATE", self.tasks.read_text(encoding="utf-8-sig"))

    def test_conservative_json_notice_locates_params_instead_of_reported_value(self):
        raw = {"schema": "1.0", "case_id": "Null",
               "params": {"Tw": {"value": 50, "unit": "C", "verified": None, "conservatism": "conservative"},
                          "Tw.extra": {"value": 51, "unit": "C", "verified": False, "conservatism": "conservative"}},
               "reported": {"Tw": {"value": 52, "unit": "C", "verified": True}},
               "limits": {"Tw_max": 155}}
        null_path = self.root / "null.json"
        null_path.write_text(json.dumps(raw), encoding="utf-8")
        raw["case_id"] = "Default"
        del raw["params"]["Tw"]["verified"]
        del raw["params"]["Tw.extra"]
        default_path = self.root / "default.json"
        default_path.write_text(json.dumps(raw), encoding="utf-8")

        candidates, failures = collect_cases([str(null_path), str(default_path)])
        self.assertEqual(failures, [])
        notices = [(case.case_id, field) for _, case in candidates
                   for issue in audit(case)["validation"]["issues"]
                   if issue["code"] == "V2_conservative" and issue["severity"] == "INFO"
                   for field in issue["params"]]
        self.assertCountEqual(notices, [("Null", "Tw"), ("Null", "Tw.extra")])
        stdout = self.invoke(null_path, default_path)
        tasks = {task["fields"]: task for task in self.records() if task["code"] == "V2_conservative"}
        self.assertEqual(set(tasks), {"Tw", "Tw.extra"})
        self.assertEqual(tasks["Tw"]["case_id"], "Null")
        self.assertIn("回查参数申报 params.Tw", tasks["Tw"]["action"])
        self.assertNotIn("reported.Tw", tasks["Tw"]["action"])
        self.assertNotIn("params.", tasks["Tw.extra"]["action"])
        for text in (stdout, self.md.read_text(encoding="utf-8")):
            self.assertIn("回查参数申报 params.Tw", text)
            self.assertNotIn("params.Tw.extra", text)

    def test_v2_display_distinguishes_block_from_check_execution_and_csv_declarations(self):
        header = ("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pfe[W],Pfe.verified,Ta[C],Ta.verified,"
                  "p[1],p.verified,lambda_pm[mWb],lambda_pm.verified,Kt[mN.m/A],Kt.verified,"
                  "kw[1],kw.verified,Phi_pole[mWb],Phi_pole.verified,Kt.current_basis")
        numbers = "155,10,true,1,true,20,true,2,true,10,true,30,true,0.8,true,1.25,true,peak"
        source = self.root / "turns.csv"
        wrong = self.root / "wrong.csv"
        source.write_text(f"{header},N_series[turns],N_series.verified,N_series.source,N_series.conservatism\n"
                          f"A,{numbers},10,,,\nB,{numbers},10,false,SYN-OLD,optimistic\n", encoding="utf-8")
        wrong.write_text(f"{header},N_series[1]\nWrong,{numbers},10\n", encoding="utf-8")
        json_path = self.root / "custom.json"
        json_path.write_text(json.dumps({
            "schema": "1.0", "case_id": "JSON",
            "params": {"Pcu": {"value": 10, "unit": "W", "verified": False},
                       "Pcu、Pfe": {"value": 1, "unit": "W", "verified": False}},
            "limits": {"Tw_max": 155},
        }), encoding="utf-8")

        self.invoke(source, wrong, json_path)
        tasks = self.records()
        content = json.loads(self.report.read_text(encoding="utf-8"))
        markdown = self.md.read_text(encoding="utf-8")
        rows = {row["case_id"]: row for row in content["rows"]}
        cases = (("A", "V2_unverified", "EXECUTED"), ("B", "V2_optimistic", "EXECUTED"),
                 ("Wrong", "V2_unverified", "SKIPPED"))
        declarations = ("N_series.verified", "N_series.source", "N_series.conservatism")
        for case_id, code, execution in cases:
            row = rows[case_id]
            self.assertEqual(row["engineering_audit"]["status"], "BLOCK")
            check = next(check for check in row["engineering_audit"]["checks"]
                         if check["check"] == "C1a_flux_linkage")
            self.assertEqual(check["status"], execution)
            if execution == "EXECUTED":
                self.assertEqual(check["evidence"]["lambda_calc_mWb"], 10)
            task, = (task for task in tasks if task["case_id"] == case_id and task["code"] == code)
            self.assertEqual(len(task), 15)
            self.assertNotIn("拒绝进入计算", task["observation"])
            self.assertIn("具体执行查判据记录", task["action"])
            self.assertIn("没有核实证据就保持未核实", task["action"])
            self.assertIn("已有列填原格", task["action"])
            for column in declarations:
                self.assertIn(column, task["action"])
                self.assertIn(column, markdown)
            self.assertNotIn("SYN-OLD", task["action"])
        self.assertIn("乐观方向", [task for task in tasks if task["case_id"] == "B"
                                   and task["code"] == "V2_optimistic"][0]["observation"])
        self.assertNotIn("拒绝进入计算", markdown)
        self.assertTrue(any(task["case_id"] == "Wrong" and task["code"] == "V1_unit" for task in tasks))
        json_v2 = [task for task in tasks if task["case_id"] == "JSON" and task["code"] == "V2_unverified"]
        self.assertCountEqual([task["fields"] for task in json_v2], ["Pcu", "Pcu、Pfe"])
        for task in json_v2:
            self.assertNotIn(".verified", task["action"])
            self.assertNotIn(".source", task["action"])
            self.assertNotIn(".conservatism", task["action"])

        blank_task = next(task for task in tasks if task["case_id"] == "A" and task["code"] == "V2_unverified")
        names = re.findall(r"\bN_series\.(?:verified|source|conservatism)\b", blank_task["action"])
        self.assertEqual(tuple(names), declarations)
        returned = self.root / "verified-turns.csv"
        returned.write_text(f"{header},N_series[turns],{','.join(names)}\n"
                            f"A,{numbers},10,true,SYN-MEASURED,\n", encoding="utf-8")
        self.tasks = self.root / "verified-tasks.csv"
        self.invoke(returned)
        accepted, = json.loads(self.report.read_text(encoding="utf-8"))["rows"]
        self.assertNotIn("V2_unverified", accepted["block_codes"])

    def test_domain_review_displays_claimed_and_calibrated_bounds_without_rounding(self):
        cases = (
            ("upper", 52, [50, 54.00001], [45, 54], "50–54.00001 C，校准域 45–54 C"),
            ("lower", -44.00000000000001, None, [-44, 54],
             "-44.00000000000001–-44.00000000000001 C，校准域 -44–54 C"),
            ("point", 54.00001, [50, 54], [45, 54], "50–54.00001 C，校准域 45–54 C"),
            ("domain", 54, None, [45, 53.99999], "54–54 C，校准域 45–53.99999 C"),
            ("exponent", 1.0000000000000003e-30, None, [0, 1e-30],
             "1.0000000000000003e-30–1.0000000000000003e-30 C，校准域 0–1e-30 C"),
            ("equal", 54, [50, 54], [45, 54], None),
        )
        paths = []
        for case_id, value, interval, bounds, _ in cases:
            params = {key: {"value": number, "unit": unit, "verified": True}
                      for key, number, unit in (("Pcu", 10, "W"), ("Pfe", 1, "W"), ("Ta", 20, "C"), ("Tw", value, "C"))}
            params["Tw"]["palette"] = {"temp_basis": "20C"}
            if interval:
                params["Tw"]["interval"] = interval
            path = self.root / f"{case_id}.json"
            path.write_text(json.dumps({"schema": "1.0", "case_id": case_id, "params": params,
                                        "limits": {"Tw_max": 155},
                                        "domain": {"Tw": {"interval": bounds, "temp_basis": "20C"}}}),
                            encoding="utf-8")
            paths.append(path)

        stdout = self.invoke(*paths)
        markdown = self.md.read_text(encoding="utf-8")
        observations = {task["case_id"]: task["observation"] for task in self.records()
                        if task["code"] == "D1_out_of_domain"}
        self.assertEqual(set(observations), {case_id for case_id, _, _, _, label in cases if label is not None})
        for case_id, _, _, _, label in cases:
            if label is not None:
                expected = f"Tw 申报 {label}，共同温度基准 20C"
                self.assertEqual(observations[case_id], expected)
                self.assertIn(expected, stdout)
                self.assertIn(expected, markdown)

    def test_twin_parameter_paths_keep_each_finding_and_csv_field(self):
        documents, expected = [], {}
        for section in ("reported", "_ai_reported"):
            for code, severity in (("V2_unverified", "BLOCK"), ("V2_optimistic", "BLOCK"),
                                   ("D1_out_of_domain", "REVIEW"), ("V2_benchmark_exempt", "REVIEW")):
                name = f"{len(documents) + 1}-{code}"
                params = {key: {"value": number, "unit": unit, "verified": True}
                          for key, number, unit in (("Pcu", 10, "W"), ("Pfe", 1, "W"), ("Ta", 20, "C"),
                                                    ("Tw", 49.942, "C"), ("Rsa", 2, "K/W"), ("Rws", 0.5, "K/W"))}
                doc = {"schema": "1.0", "case_id": name, "params": params, "limits": {"Tw_max": 155},
                       section: {"Tw": dict(params["Tw"])}}
                if code == "D1_out_of_domain":
                    doc["domain"] = {"Tw": [20, 49.94199]}
                else:
                    params["Tw"]["verified"] = False
                if code == "V2_optimistic":
                    params["Tw"]["conservatism"] = "optimistic"
                if code == "V2_benchmark_exempt":
                    doc["benchmark"] = True
                expected[name] = (section, code, severity)
                documents.append(doc)

        conflicting = deepcopy(documents[0])
        conflicting.update(case_id="Conflicting", reported={"Tw": {"value": 50, "unit": "C"}})
        reported_only = deepcopy(documents[0])
        reported_only.update(case_id="Reported-only")
        del reported_only["params"]["Tw"]
        multi = deepcopy(documents[0])
        multi.update(case_id="Multiple")
        multi["params"]["Pfe"]["verified"] = False
        scale = json.loads((ROOT / "cases/joint_C_stretched_45mm.json").read_text(encoding="utf-8"))
        scale.update(case_id="Scaling", plugins=["scaling"], domain={"Rws": [1, 1.5]})
        scale["params"]["Rws"]["palette"].pop("temp_basis", None)
        bad_names = deepcopy(documents[0])
        bad_names.update(case_id="Unrecognized")
        bad_names["params"]["Tw.extra"] = bad_names["params"].pop("Tw")
        csv_source = self.root / "columns.csv"
        csv_source.write_text("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pfe[W],Pfe.verified,Ta[C],Ta.verified\n"
                              "Csv,155,10,false,1,true,20,true\n", encoding="utf-8")
        input_file = self.root / "twin.jsonl"
        input_file.write_text("".join(json.dumps(doc) + "\n" for doc in
                                      [*documents, conflicting, reported_only, multi, scale, bad_names]), encoding="utf-8")
        self.invoke(input_file, csv_source, scope="thermal")
        rows = {row["case_id"]: row for row in json.loads(self.report.read_text(encoding="utf-8"))["rows"]}
        tasks = self.records()
        for case_id, (section, code, severity) in expected.items():
            with self.subTest(case_id=case_id):
                row = rows[case_id]
                self.assertEqual(row["finding_fields"][f"{severity}:{code}"], [["Tw"]])
                self.assertEqual(row["finding_parameter_paths"], {f"{severity}:{code}": ["params.Tw"]})
                original = row["engineering_audit"]["original_input"]
                self.assertEqual(original[section]["Tw"]["value"], original["params"]["Tw"]["value"])
                task, = (task for task in tasks if task["case_id"] == case_id and task["code"] == code)
                self.assertEqual((task["fields"], len(task)), ("Tw", 15))
                self.assertIn("回查参数申报 params.Tw。", task["action"])
                self.assertNotIn(f"{section}.Tw", task["action"])
                if code == "D1_out_of_domain":
                    self.assertEqual(task["observation"], "Tw 申报 49.942–49.942 C，校准域 20–49.94199 C")
                else:
                    self.assertTrue(task["observation"].startswith("Tw=49.942 C · "))
        for case_id in ("Conflicting", "Reported-only", "Scaling", "Unrecognized", "Csv"):
            with self.subTest(case_id=case_id):
                self.assertNotIn("finding_parameter_paths", rows[case_id])
                self.assertTrue(all("回查参数申报" not in task["action"]
                                    for task in tasks if task["case_id"] == case_id and task["code"] != "V2_conservative"))
        self.assertIn("V3_palette_mix", rows["Conflicting"]["block_codes"])
        self.assertIn("D1_out_of_domain", rows["Scaling"]["review_codes"])
        self.assertEqual(rows["Multiple"]["finding_parameter_paths"], {"BLOCK:V2_unverified": ["params.Pfe", "params.Tw"]})
        multi_tasks = [task for task in tasks if task["case_id"] == "Multiple" and task["code"] == "V2_unverified"]
        self.assertEqual([task["fields"] for task in multi_tasks], ["Pfe", "Tw"])
        self.assertTrue(all(f"params.{task['fields']}" in task["action"] for task in multi_tasks))
        csv_task, = (task for task in tasks if task["case_id"] == "Csv" and task["code"] == "V2_unverified")
        self.assertEqual(csv_task["fields"], "Pcu")
        self.assertIn("Pcu.verified", csv_task["action"])

    def test_domain_display_retains_integer_evidence_beyond_binary64_precision(self):
        case = SimpleNamespace(params={"Tw": SimpleNamespace(unit="C", palette=SimpleNamespace(temp_basis=None))})
        issue = {"code": "D1_out_of_domain", "severity": "REVIEW", "params": ["Tw"], "message": "",
                 "detail": {"target": [0, 9007199254740993], "domain": [-1, 9007199254740992]}}
        _, tasks = review_guidance(case, [issue], {"audited": [], "audited_count": 0, "total": 0, "skipped": []}, "")
        self.assertEqual(tasks[0]["observation"], "Tw 申报 0–9007199254740993 C，校准域 -1–9007199254740992 C")

    def test_unverified_values_keep_precision_after_compare(self):
        source = self.root / "losses.csv"
        reference = self.root / "before.json"
        data = (
            "case_id,Tw_max[C],Pcu[W],Pcu.source,Pfe[W],Pfe.verified,Ta[C],Ta.verified\n"
            "A,155,13.60001,LOT-A,4,true,25,true\n\n"
            "B,155,{value},LOT-B,4,true,25,true\n"
        )
        for value, baseline in (("13.60002", None), ("13.60003", reference)):
            source.write_text(data.format(value=value), encoding="utf-8")
            self.invoke(source, compare=baseline)
            report = json.loads(self.report.read_text(encoding="utf-8"))
            markdown = self.md.read_text(encoding="utf-8")
            rows = {r["case_id"]: r for r in self.records() if r["code"] == "V2_unverified"}
            self.assertEqual(set(rows), {"A", "B"})
            for case_id, line, displayed in (("A", 2, "13.60001"), ("B", 4, value)):
                self.assertEqual(rows[case_id]["source"], f"losses.csv:{line}")
                self.assertIn(f"Pcu={displayed} W", rows[case_id]["observation"])
                self.assertIn(f"Pcu={displayed} W", markdown)
            if baseline is None:
                self.report.replace(reference)
                self.tasks = self.root / "second.csv"
            else:
                self.assertEqual(report["comparison"]["input_changed"], ["B"])
                self.assertEqual(report["comparison"]["evidence_changed"], [])
                self.assertIn("审计输入变化 · B", markdown)

    def test_unverified_integer_and_decimal_boundaries(self):
        source = self.root / "boundaries.csv"
        values = (
            ("13.00000", "13"),
            ("1.0000000000000002", "1.0000000000000002"),
            ("0.9999999999999999", "0.9999999999999999"),
        )
        source.write_text(
            "case_id,Tw_max[C],Pcu[W],Pfe[W],Pfe.verified,Ta[C],Ta.verified\n"
            + "".join(f"C{i},155,{value},4,true,25,true\n"
                      for i, (value, _) in enumerate(values)),
            encoding="utf-8",
        )
        self.invoke(source)
        rows = {r["case_id"]: r for r in self.records() if r["code"] == "V2_unverified"}
        markdown = self.md.read_text(encoding="utf-8")
        for i, (value, displayed) in enumerate(values):
            with self.subTest(value=value):
                self.assertIn(f"Pcu={displayed} W", rows[f"C{i}"]["observation"])
                self.assertIn(f"Pcu={displayed} W", markdown)

    def test_duplicate_id_on_failed_csv_row_blocks_comparison(self):
        source = self.root / "design.csv"
        reference = self.root / "before.json"
        header = ("case_id,Tw_max[C],Pcu[W],Pcu.verified,Pcu.source,Pfe[W],Pfe.verified,"
                  "Ta[C],Ta.verified,T_out[N.m],T_out.verified,n_rpm[rpm],n_rpm.verified,"
                  "P_out[W],P_out.verified\n")
        original = "B,155,13,true,LOT-B,4,true,25,true,3,true,1000,true,100,true\n"
        other = "B,155,26,true,LOT-C,8,true,25,true,6,true,1000,true,628.319,true\n"
        broken = original.replace(",13,", ",,")
        source.write_text(header + original, encoding="utf-8")
        self.invoke(source)
        self.report.replace(reference)
        self.tasks = self.root / "second.csv"
        source.write_text(header + other + "\n" + broken, encoding="utf-8")
        self.invoke(source, compare=reference, expected=2)
        report = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(report["duplicate_ids"], ["B"])
        self.assertEqual(report["comparison"]["ambiguous"], ["B"])
        for key in ("absent", "added", "changes", "input_changed"):
            self.assertEqual(report["comparison"][key], [])
        self.assertEqual(report["failures"][0]["case_id"], "B")
        failure = next(r for r in self.records() if r["kind"] == "ERROR")
        self.assertEqual((failure["case_id"], failure["source"]), ("B", "design.csv:4"))

    def test_failed_reference_rows_count_duplicates_and_preserve_unknown_ids(self):
        source = self.root / "design.csv"
        header = "case_id,Tw_max[C],Pcu[W],Pfe[W],Ta[C]\n"
        valid = "A,155,13,4,25\n"
        source.write_text(header + valid + "B,155,,4,25\nB,155,,4,25\nC,155,,4,25\n"
                          "=1+1,155,,4,25\nD,155,13,4,25,extra\n", encoding="utf-8")
        self.invoke(source, expected=2)
        report = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(report["duplicate_ids"], ["B"])
        self.assertEqual([row["case_id"] for row in self.records() if row["kind"] == "ERROR"], ["B", "B", "C", "", ""])
        self.assertIn("design.csv:3 · B（ID 重复）", self.md.read_text(encoding="utf-8"))
        reference = self.root / "before.json"
        self.report.replace(reference)
        self.tasks = self.root / "second.csv"
        source.write_text(header + valid + "B,155,13,4,25\nC,155,13,4,25\nD,155,13,4,25\n", encoding="utf-8")
        self.invoke(source, compare=reference)
        comparison = json.loads(self.report.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(comparison["ambiguous"], ["B"])
        self.assertEqual(comparison["failed_ids"], ["C"])
        self.assertEqual(comparison["added"], ["D"])
        self.assertEqual(comparison["absent"], [])
        successful = self.root / "success.json"
        self.report.replace(successful)
        self.tasks = self.root / "third.csv"
        source.write_text(header + valid + "B,155,13,4,25\nC,155,,4,25\nD,155,13,4,25\n", encoding="utf-8")
        self.invoke(source, compare=successful, expected=2)
        comparison = json.loads(self.report.read_text(encoding="utf-8"))["comparison"]
        self.assertEqual(comparison["failed_ids"], ["C"])
        self.assertEqual(comparison["absent"], [])
        self.assertEqual(comparison["unchanged_count"], 3)

    def test_failure_in_batch_and_unsafe_spreadsheet_fields(self):
        broken = self.root / "=batch.jsonl"
        doc = json.loads(E5.read_text(encoding="utf-8"))
        doc["case_id"] = "=10+20"
        broken.write_text(json.dumps(doc) + "\nbad", encoding="utf-8")
        self.invoke(broken, expected=2)
        rows = self.records()
        self.assertTrue(any(r["case_id"] == "'=10+20" for r in rows))
        failed = next(r for r in rows if r["kind"] == "ERROR")
        self.assertEqual(failed["source"], "'=batch.jsonl:2")
        self.assertIn("JSONL", failed["observation"])
        self.assertFalse(any(value.lstrip().startswith(("=", "+", "-", "@"))
                             for row in rows for value in row.values()))

    def test_same_file_names_and_duplicate_ids_are_distinct_on_first_review(self):
        files = []
        lines = DEMO.read_text(encoding="utf-8-sig").splitlines()
        for team in ("team-a", "team-b"):
            path = self.root / team / "inputs" / "design.csv"
            path.parent.mkdir(parents=True)
            path.write_text("\n".join([*lines[:2], "bad"]), encoding="utf-8")
            files.append(path)
        output = self.invoke(*files, expected=2)
        payload = json.loads(self.report.read_text(encoding="utf-8"))
        expected = ["team-a/inputs/design.csv", "team-b/inputs/design.csv"]
        self.assertEqual([r["source"] for r in payload["rows"]], [p + ":2" for p in expected])
        self.assertEqual([r["source"] for r in payload["failures"]], [p + ":3" for p in expected])
        self.assertEqual(payload["duplicate_ids"], ["DEMO-unknown"])
        self.assertEqual([r["source"] for r in self.records() if r["kind"] == "DUPLICATE"],
                         [p + ":2" for p in expected])
        for text in (output, self.md.read_text(encoding="utf-8")):
            self.assertIn("ID 重复", text)
            self.assertIn("team-b/inputs/design.csv:2", text)

    def test_report_id_links_artifacts_and_exposes_interrupted_rerun(self):
        self.invoke(DEMO)
        first = json.loads(self.report.read_text(encoding="utf-8"))["report_id"]
        self.assertRegex(first, r"^R-[0-9a-f]{32}$")
        self.assertIn(first, self.md.read_text(encoding="utf-8"))
        self.assertEqual({r["report_id"] for r in self.records()}, {first})
        self.tasks = self.root / "second.csv"
        replace = Path.replace

        def locked(path, destination):
            if destination == self.md:
                raise PermissionError("locked")
            return replace(path, destination)

        with patch.object(Path, "replace", locked), self.assertRaises(PermissionError):
            self.invoke(DEMO)
        second = json.loads(self.report.read_text(encoding="utf-8"))["report_id"]
        self.assertNotEqual(first, second)
        self.assertNotIn(second, self.md.read_text(encoding="utf-8"))
        self.assertFalse(self.tasks.exists())

    def test_filled_sheet_and_other_reports_survive_rerun(self):
        self.tasks.parent.mkdir()
        self.tasks.write_bytes(b"human response")
        self.report.write_bytes(b"old report")
        self.md.write_bytes(b"old markdown")
        self.invoke(E5, expected=2)
        self.assertEqual(self.tasks.read_bytes(), b"human response")
        self.assertEqual(self.report.read_bytes(), b"old report")
        self.assertEqual(self.md.read_bytes(), b"old markdown")

    def test_bad_sheet_path_and_staging_failure(self):
        self.report.write_bytes(b"old report")
        for target in (self.root / "return.md", self.md, self.root / "review.json" / "tasks.csv"):
            with self.subTest(target=target), patch.object(self, "tasks", target):
                self.invoke(DEMO, expected=2)
                self.assertEqual(self.report.read_bytes(), b"old report")
                self.assertFalse(self.md.exists())
        with patch("mdca.case_io.os.fsync", side_effect=[None, None, OSError("disk full")]):
            with self.assertRaises(OSError):
                self.invoke(DEMO)
        self.assertEqual(self.report.read_bytes(), b"old report")
        self.assertFalse(self.md.exists())
        self.assertFalse(self.tasks.exists())
        self.assertFalse(list(self.root.rglob(".mdca-*.tmp")))
