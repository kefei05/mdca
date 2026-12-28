"""仅从明确列出的项目文件构建本地试用 ZIP，不扫描工作树或上传文件。"""
import hashlib
import io
from pathlib import Path
import sys
import zipfile


ROOT = Path(__file__).resolve().parent
MODULES = (
    "__init__", "__main__", "anatomy", "audit_core", "audit_result", "case_io", "check_catalog", "checks", "cli",
    "csv_input", "engineering_display", "execution_archive", "grading", "inverter", "palette",
    "plugin_scaling", "plugin_thermal", "plugins",
    "precision", "provenance", "review", "review_compare", "review_tasks", "run_diagnostics",
    "scaling", "schema", "spec_audit", "thermal", "thermal_interval_coverage", "thermal_receipt",
)
FILES = (
    "LICENSE", "grading.json", "mdca_schema.json", "pilot_check.py",
    "docs/预审试用.md", "docs/预审模板.csv", "cases_edge/E5_aligned_temp_basis_out_of_domain.json",
)

INTRO = """# MDCA 设计数据预审 · Local pilot

本地源码试用包，只演示 audit 和 review。解压到新的可写目录，在该目录打开终端。
使用 Python 3.9 或更高版本，无需联网或安装依赖。请在解压前核对发送方提供的 ZIP 摘要。

```powershell
python -B -X utf8 pilot_check.py
python -B -X utf8 -m mdca review docs/预审模板.csv --plugins none --out-dir out/first --md out/first/review.md --tasks out/first/tasks.csv
python -B -X utf8 -m mdca audit cases_edge --plugins none --out-dir out/trace
```

第一条命令核对随包清单。第二条生成三条合成记录的预审报告和补件表，预期依次为待复核、已审项通过、模型内矛盾。
第三条在独立目录记录 E5 的超域复核结果。后续请用新目录和新清单名，以免覆盖已有报告。
参见[补件与重跑](docs/预审试用.md)。保留原模板，用副本录入自己的数据。

该包不含内部交接、历史账本、完整回归集或真实测量数据。模型内通过不能替代仿真、台架实测和工程放行。

Extract to a fresh writable folder and run the commands above with Python 3.9 or newer.
The three sample rows yield REVIEW, PASS and BLOCKED in order. Check skipped tests before interpreting a pass.
Keep the template unchanged. Use a new output folder and task file for each review.
See LICENSE for the MIT terms.
"""


def build_archive():
    entries = {"README.md": INTRO.encode("utf-8")}
    for name in (*FILES, *(f"mdca/{module}.py" for module in MODULES)):
        path = ROOT / name
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"清单文件缺失或路径被重定向 {name}")
        entries[name] = path.read_bytes()
    entries["SHA256SUMS"] = "".join(
        f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(entries.items())
    ).encode("utf-8")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, data in sorted(entries.items()):
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)
    return stream.getvalue()


def main():
    try:
        data = build_archive()
        digest = hashlib.sha256(data).hexdigest()
        directory = ROOT / "out" / "pilot"
        if directory.resolve() != directory:
            raise ValueError("试用包输出目录被重定向")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"mdca-pilot-{digest[:16]}.zip"
        try:
            with target.open("xb") as stream:
                stream.write(data)
        except FileExistsError:
            if target.is_symlink() or target.read_bytes() != data:
                raise ValueError("已有同名文件内容不同，已保留原文件") from None
    except (ValueError, OSError) as exc:
        print(f"未能构建试用包 {exc}")
        return 2
    print(target.relative_to(ROOT))
    print(f"SHA-256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
