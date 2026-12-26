"""把复核事项导出为可回填的 UTF-8 CSV。"""
from __future__ import annotations

import csv
import io


COLUMNS = ("case_id", "source", "status", "kind", "code", "fields", "observation",
           "action", "case_hash", "report_id", "owner", "response", "evidence", "reviewer", "engineering_status")


def _cell(value):
    """避免外来标识、文件名和错误文本被电子表格当成公式。"""
    text = " ".join(str(value).splitlines()).replace("\x00", "").replace("\ufeff", "")
    if text.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + text
    return text


def _items(rows, failures):
    for row in rows:
        common = {"case_id": row["case_id"], "source": row["source"], "status": row["status"],
                  "case_hash": row["trace"]["case_hash"],
                  "engineering_status": (row.get("engineering_audit") or {}).get("status", "UNKNOWN")}
        for task in row["tasks"]:
            yield {**common, **task}
        if row["thermal_notes"] and row["status"] in (
                "MODEL_FAIL", "COUPLING_FAILED", "MODEL_REVIEW", "SOLVER_UNKNOWN"):
            yield {**common, "kind": "MODEL", "code": row["status"],
                   "observation": "；".join(row["thermal_notes"]),
                   "action": "核对损耗、热阻、限值、求解状态和校准依据"}
    for failure in failures:
        yield {"kind": "ERROR", "case_id": failure.get("case_id", ""),
               "source": failure["source"], "observation": failure["reason"],
               "action": "按来源位置检查输入或审计失败原因，修复后重新提交"}


def render_tasks(rows, failures, report_id):
    stream = io.StringIO(newline="")
    stream.write("\ufeff")
    writer = csv.DictWriter(stream, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    for record in _items(rows, failures):
        writer.writerow({"report_id": report_id, **{key: _cell(value) for key, value in record.items()}})
    return stream.getvalue()
