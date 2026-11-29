# MDCA — Motor Design Constraint Auditor

[简体中文](README.md) · [MIT License](LICENSE)

MDCA audits candidate data from motor design workflows. It checks whether units, reference conditions, loss calculations, and reported thermal results agree before engineers spend time on detailed simulation or testing. It accepts candidates from optimizers, AI tools, and human engineers, and produces findings with reason codes and machine-readable reports.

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
- Audit outcomes have stable codes. `AUDIT_PASS` means the candidate passed the checks that ran. `AUDIT_REVIEW` flags a finding for review. `AUDIT_BLOCKED` identifies a blocking finding. Batch review prioritizes findings across candidates.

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
