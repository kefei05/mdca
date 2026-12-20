# Motor Design Data Checker (MDCA)

**电机设计数据校验工具**

[简体中文](README.md) · [MIT License](LICENSE)

Check motor design data for consistent units, operating conditions, and calculations, and generate traceable audit reports. MDCA helps engineers review candidate data before detailed simulation or testing. It accepts candidates from optimizers, AI tools, and human engineers, and produces findings with reason codes and machine-readable reports.

## Quick start

Run these commands from the repository root with Python 3.9 or later. MDCA uses the Python standard library at runtime.

```sh
git clone https://github.com/kefei05/mdca.git
cd mdca

# Check one candidate's input fields and units
python -m mdca validate cases/joint_A_body_conduction.json

# Audit the sample directory in the default consistency-only mode
python -m mdca audit cases/

# Review a batch and write a Markdown summary alongside the JSON report
python -m mdca.review cases_ai/ --md out/review_ai.md

# Inspect the available plugins, then explicitly enable thermal calculation
python -m mdca plugins
python -m mdca audit cases/ --plugins thermal,scaling
```

When installed from a wheel built from this repository, use either `mdca audit` or `python -m mdca audit`. Run `python -m mdca.local_server` to open the local UI and read an existing Motor-CAD `.mot` file. The UI shows source values, proposed field mappings, and conflicts for review and confirmation. It does not modify the source file, launch Motor-CAD, or run a solver.

## Audit modes

| Mode | Scope |
| --- | --- |
| **A road · default** | Checks the candidate contract, units, provenance, modeling conventions, and applicable electromagnetic and thermal consistency rules. It does not calculate temperatures. |
| **B road · opt-in** | Adds lumped thermal-network calculations and optional geometry scaling. Its estimates depend on the supplied thermal resistances, calibration, and operating conditions. |

A-road checks cover quantities such as flux linkage, torque constant, back EMF, copper loss, mechanical power, efficiency, and steady-state heat balance. The report records which checks ran and which inputs were missing for unevaluated checks.

## Inputs and outputs

- Use a candidate JSON object, a JSONL file with one candidate per line, or a directory of candidate files. The `review` command also accepts a JSON array or an object with a `cases` array.
- Start from the [candidate schema](mdca_schema.json) and the [sample cases](cases/). Each parameter records a value and a unit. Depending on the parameter, a candidate can also record bounds, verification status, and conventions such as RMS versus peak or reference temperature.
- By default, `audit` writes `out/audit.json` and appends history to `out/ledger.jsonl`. `review` writes `out/review.json`. Use `--md` to request a Markdown report.
- Read `engineering_audit.status` first. `PASS` means the required checks were fully executed and found no blocker. `BLOCK` means a blocking finding was found, even if some required checks are incomplete. `INCOMPLETE` means the required scope is unspecified or some required checks, points, or evidence are still missing. Legacy `AUDIT_*` values remain available for compatibility.

Save separate review rounds with `python -m mdca review cases_edge/ --out-dir out/before --md out/before.md`. After checking the evidence, repeat with `--compare out/before/review.json --out-dir out/after --md out/after.md`. Compare candidate IDs, findings and checks skipped. JSON retains the legacy classification keys. The console and Markdown show what to verify before simulation.

Both commands support `--out-dir`. For example, `python -m mdca audit docs/预审模板.csv --out-dir out/trial` isolates the audit report and ledger. The `review.json` trace array follows row order and records normalized input digests and source checks. The comparison flags changes in inputs and evidence separately from changes in findings. A file hash alone does not establish the accuracy of a measurement.

### Audit history

New audit entries use `case_hash_version=2`. The input digest covers reported values, operating points, topology, evidence content, declared and effective plugins, and original and derived parameters. Changes in those fields can affect the audit. When the last entry uses the old digest, `legacy_match` and `legacy_changed` describe only the fields previously tracked. Unknown versions are marked `incompatible`. Use the current reader for mixed-version history.

### CSV intake

To hand findings back to the designer, run `python -m mdca review docs/预审模板.csv --out-dir out/round1 --md out/round1/review.md --tasks out/round1/tasks.csv`. Use a fresh task file each time. An existing sheet stops publication to protect hand-written replies. Fill in the owner, response, evidence and reviewer columns. Correct the original design inputs before rerunning. The tool never interprets a reply as evidence of compliance. A SCOPE row identifies checks to consider for the intended use.

Run `python -m mdca.review docs/预审模板.csv --out-dir out/demo --md out/demo.md` to try three synthetic winding examples. Both audit and review accept explicit UTF-8 CSV paths. Directory scans cover JSON and JSONL. Use a header with `case_id,Tw_max[C],Pcu[W],Pfe[W],Ta[C]` and one candidate per physical line. Add a verification column per parameter, such as `Pcu.verified`. Blank verification defaults to false. Use `source_path` relative to the CSV and optional `source_sha256` for external evidence.

### Formula assumptions

With `mdca-constraints-1.1`, flux linkage requires series turns per phase (`N_series`), torque constant requires `Kt.palette.current_basis` (peak or rms), and efficiency requires total loss `P_loss` at the same operating point and system boundary. Check `consistency.coverage.skipped` for missing inputs. Open-circuit voltage utilization of 88% or higher prompts review of loaded operation.

Set `R_phase.palette.winding_constraint` to `fixed_wire` or `fixed_total_copper` for linear or quadratic resistance scaling with turns. Both assume equal temperature, material, mean turn length and parallel paths. Without this declaration, both references appear for review. Use `K_f.palette.slot_fill_basis` to specify the area ratio in the [schema](mdca_schema.json). The report lists all compatible definitions.

### Diagnostics and exit codes

The `audit` and `review` commands write run diagnostics to stderr and their console reports to stdout. Use the run ID to tie together input, plugin, and output events. Plugin events identify the candidate and its source location.

Both commands return exit code 2 when no valid candidates can be loaded or a deterministic output path conflict is found. When part of an input batch fails, `review` processes the valid entries and returns 2. `audit` processes the valid entries and derives its exit code from the resulting audit outcomes. The B-road example can return exit code 1 when a sample reports a model failure or coupling failure. Consult the report for individual findings.

## Verification

```sh
python -m mdca selftest
python road_a_backtest.py
python baseline_b_road.py --diff
```

Run the full suite with `powershell -NoProfile -File run_tests.ps1` on Windows or `pwsh -NoProfile -File run_tests.ps1` with PowerShell 7. See the [contribution guide](CONTRIBUTING.md) for the project's verification workflow.

## Scope and limitations

Passing results describe internal consistency for the inputs and checks available. Mutually consistent numbers can still come from an incorrect model. Thermal estimates and empirical thresholds need independent validation for the target motor, material, and operating conditions. Consult the [design notes](DESIGN.md) and [reference index](refs/REFERENCES.md) for details about the assumptions and evidence.

## License

MDCA is distributed under the [MIT License](LICENSE). The copyright notice is retained in the license file.
