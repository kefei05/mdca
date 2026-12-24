"""本地生成 MDCA 自动验收 JSON 与离线 HTML。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from mdca.verification import build_report
from mdca.verification_diff import VerificationError, error_record


def main(argv=None):
    parser = argparse.ArgumentParser(description="运行 MDCA 的独立预期验收与历史对比")
    parser.add_argument("--out-dir", type=Path, required=True, help="新建输出目录")
    parser.add_argument("--baseline", type=Path, help="早期通过完整验收的 report.json")
    parser.add_argument("--case", help="重现一个用例，使用报告中的标识")
    args = parser.parse_args(argv)

    try:
        if args.out_dir.exists():
            raise VerificationError("输出目录已存在，请指定新目录")
        from verification_cases import cases
        from verification_view import render_html

        report = build_report(cases(), baseline=args.baseline, selection=args.case)
        payload = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        html = render_html(report)
        if not isinstance(html, str) or not html.strip():
            raise VerificationError("离线 HTML 渲染未返回页面")
        args.out_dir.mkdir(parents=True, exist_ok=False)
        for name, content in (("report.json", payload), ("index.html", html)):
            with (args.out_dir / name).open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(content)
    except Exception as error:
        record = error_record("run", error)
        print(f"验收运行失败（{record['type']}） {record['message']}", file=sys.stderr)
        return 2

    summary = report["summary"]
    print(f"验收 {summary['total']} 案，通过 {summary['passed']}，"
          f"不符 {summary['failed']}，错误 {summary['errors']}")
    if report["baseline"] is not None:
        comparison = report["baseline"]
        if comparison["error"] is not None:
            print(f"基线无法比较 {comparison['error']['message']}", file=sys.stderr)
        else:
            print(f"基线同输入对比 {comparison['compared']} 案，差异 {len(comparison['differences'])} 项")
    print("报告已写入指定目录的 report.json 和 index.html")
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
