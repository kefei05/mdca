"""为 audit 和 review 读取候选并保留记录位置。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import run_diagnostics as diag
from .schema import read_jsonl


@dataclass(frozen=True)
class Candidate:
    case: Any
    path: Path
    label: str
    line: int | None = None
    index: int | None = None

    def diagnostic_fields(self):
        fields = {"case_id": self.case.case_id[:80], "source_file": diag.source_label(self.path)}
        if self.line is not None:
            fields["line"] = self.line
        if self.index is not None:
            fields["index"] = self.index
        return fields


def collect_candidates(targets, parse, *, arrays=False):
    """读取共享格式；arrays 仅供原本支持 JSON 批次的 review 使用。"""
    files = []
    found = []
    failures = []

    def failure(event, label, reason, exc=None):
        diag.input_problem(event, label, exc)
        failures.append({"source": str(label), "reason": reason})

    with diag.stage("input_scan", targets=len(targets)):
        for target in targets:
            path = Path(target)
            try:
                if path.is_dir():
                    matches = sorted(path.glob("*.json")) + sorted(path.glob("*.jsonl"))
                    diag.scanned(matches, path, is_directory=True)
                    files.extend(sorted(matches) if arrays else matches)
                elif path.exists():
                    diag.scanned([path], path)
                    files.append(path)
                else:
                    failure("input_path_missing", target, "路径不存在")
            except OSError as exc:
                failure("input_file_failed", target, f"{type(exc).__name__}: {exc}", exc)

    def append(doc, path, *, line=None, index=None):
        label = path.name
        if line is not None:
            label += f":{line}"
        elif index is not None:
            label += f"#{index}"
        try:
            source = str(path) if line is None and index is None else label
            case = parse(doc, source, source_path=path.absolute())
        except Exception as exc:
            event = "input_file_failed" if line is None and index is None else "input_record_failed"
            failure(event, label, f"{type(exc).__name__}: {exc}", exc)
        else:
            found.append(Candidate(case, path, label, line, index))
            diag.count("loaded")

    for path in files:
        try:
            with diag.stage("input_read", source=diag.source_label(path)):
                if path.suffix == ".jsonl":
                    for line, doc, error in read_jsonl(path):
                        if error:
                            failure("input_record_failed", f"{path.name}:{line}", f"JSONL 解析失败 {error}")
                        else:
                            append(doc, path, line=line)
                else:
                    raw = json.loads(path.read_text(encoding="utf-8-sig"))
                    if arrays and isinstance(raw, dict) and isinstance(raw.get("cases"), list):
                        raw = raw["cases"]
                    if arrays and isinstance(raw, list):
                        for index, doc in enumerate(raw):
                            append(doc, path, index=index)
                    else:
                        append(raw, path)
        except (OSError, ValueError) as exc:
            failure("input_file_failed", path.name, f"{type(exc).__name__}: {exc}", exc)
    return found, failures
