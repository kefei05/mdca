#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
MDCA 溯源层：哈希、版本、append-only 账本
==========================================

对应方案 7.2「防编造要求（须落实到代码机制）」：

    · 原始数据文件保存哈希，导入后不得静默覆盖        → sha256_file / check_sources
    · 外部仿真结果只能来自可追踪的导入文件            → sources 段的哈希校验
    · 修改系数或约束必须生成新版本，不改写历史审计记录  → Ledger（JSONL 只追加）
    · 报告可追溯到原始输入、代码版本、约束版本         → case_hash + code_fingerprint + constraint_version

设计原则：**账本只追加，永不改写**。想改一个数，就产生新的 case_hash，
旧记录留着——这样"这个数什么时候变的、从什么变成什么"永远查得到。
"""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


CONSTRAINT_VERSION = "mdca-constraints-1.1"
"""约束定义的版本。改任何一条规则（MIX_BLOCKING、单位表、阈值）都要升版本号。"""

LEDGER_NAME = "ledger.jsonl"
CASE_HASH_VERSION = 2


def _canonical_numbers(value):
    """让同值整数和浮点数在不同封装下有相同的摘要。"""
    if isinstance(value, dict):
        return {key: _canonical_numbers(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_numbers(item) for item in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def input_fingerprints(original, effective, active, sources):
    """兼容旧账本的派生参数摘要，并记录实际参与审计的申报与证据。"""
    legacy = {
        "case_id": effective.case_id,
        "params": {key: param.as_dict() for key, param in effective.params.items()},
        "limits": effective.limits,
        "calibration": effective.calibration,
        "domain": effective.domain,
        "scaling": effective.scaling,
        "plugins": sorted(active),
    }
    legacy_bytes = json.dumps(legacy, sort_keys=True, ensure_ascii=False).encode("utf-8")
    current = {
        **legacy,
        "case_hash_version": CASE_HASH_VERSION,
        "reported": original.reported,
        "meta": original.meta,
        "operating_points": original.operating_points,
        "topology_spec": original.topology_spec,
        "benchmark": original.benchmark,
        "source_type": original.source_type,
        "declared_plugins": sorted(original.plugins or []),
        "contract_errors": sorted(original.contract_errors),
        "sources": [{"path": check.path, "expected": check.expected, "actual": check.actual,
                     "ok": check.ok} for check in sources],
    }
    declared = getattr(original, "original_input", None) or {}
    if "reported" in declared and "_ai_reported" in declared:
        current["dual_reported_declarations"] = {key: declared[key] for key in ("reported", "_ai_reported")}
    empty_models = {key: declared[key] for key in ("operating_points", "topology_spec")
                    if key in declared and not declared[key]}
    if empty_models:
        current["empty_declared_models"] = empty_models
    if original is not effective:
        current["declared_params"] = {key: param.as_dict() for key, param in original.params.items()}
    payload = json.dumps(_canonical_numbers(current), sort_keys=True, ensure_ascii=False)
    return {"case_hash_version": CASE_HASH_VERSION, "case_hash": sha256_bytes(payload.encode("utf-8")),
            "legacy_case_hash": sha256_bytes(legacy_bytes)}


def compare_input(previous, current):
    """旧摘要只能确认旧版覆盖范围内的变化。"""
    if previous is None:
        return "first"
    version = previous.get("case_hash_version", 1)
    digest = previous.get("case_hash")
    if not digest:
        return "incompatible"
    if version == 1:
        return "legacy_match" if digest == current["legacy_case_hash"] else "legacy_changed"
    if version != current["case_hash_version"]:
        return "incompatible"
    return "match" if digest == current["case_hash"] else "changed"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def code_fingerprint(root: Optional[Path] = None) -> Dict[str, str]:
    """给当前代码拍指纹：任何一个 .py 改动都会改变它。"""
    here = root or Path(__file__).resolve().parent
    out: Dict[str, str] = {}
    for p in sorted(here.glob("*.py")):
        out[p.name] = sha256_file(p)[:12]
    return out


def fingerprint_digest(fp: Dict[str, str]) -> str:
    """把 {文件名: 短哈希} 压成一个总指纹。"""
    payload = "|".join(f"{k}:{v}" for k, v in sorted(fp.items()))
    return sha256_bytes(payload.encode("utf-8"))[:16]


# --------------------------------------------------------------------------
# 外部来源哈希校验
# --------------------------------------------------------------------------


@dataclass
class SourceCheck:
    path: str
    expected: Optional[str]
    actual: Optional[str]
    ok: bool
    reason: str = ""


def check_sources(sources: List[Dict[str, Any]], base: Path) -> List[SourceCheck]:
    """sources: [{"path": "...", "sha256": "..."}]。

    文件缺失或哈希不符 ⇒ ok=False。这是防止"外部结果被静默替换"的唯一机制。
    """
    results: List[SourceCheck] = []
    if not isinstance(sources, list):
        return [SourceCheck("", None, None, False, "来源应为数组")]
    for s in sources:
        if not isinstance(s, dict) or not isinstance(s.get("path"), str) or not s["path"].strip():
            results.append(SourceCheck("", None, None, False, "来源缺少有效文件路径"))
            continue
        raw_path = s["path"]
        expected = s.get("sha256")
        p = Path(raw_path)
        if not p.is_absolute():
            p = base / p
        try:
            if not p.is_file():
                reason = "来源不是普通文件" if p.exists() else "文件不存在"
                results.append(SourceCheck(raw_path, expected, None, False, reason))
                continue
            actual = sha256_file(p)
        except (OSError, ValueError) as exc:
            results.append(SourceCheck(raw_path, expected, None, False, f"无法读取来源（{type(exc).__name__}）"))
            continue
        if expected is None:
            results.append(SourceCheck(raw_path, None, actual, True, "未声明哈希，仅记录实际值"))
        elif expected == actual:
            results.append(SourceCheck(raw_path, expected, actual, True, "哈希一致"))
        else:
            results.append(SourceCheck(raw_path, expected, actual, False, "哈希不一致：文件被替换或修改"))
    return results


# --------------------------------------------------------------------------
# append-only 账本
# --------------------------------------------------------------------------


@dataclass
class LedgerEntry:
    ts: str
    case_id: str
    case_hash: str
    status: str
    code_digest: str
    constraint_version: str
    delta_cal_K: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        d = {
            "ts": self.ts, "case_id": self.case_id, "case_hash": self.case_hash,
            "status": self.status, "code_digest": self.code_digest,
            "constraint_version": self.constraint_version,
            "delta_cal_K": self.delta_cal_K,
        }
        d.update(self.extra)
        return d


class Ledger:
    """JSONL 账本：只追加，不改写。

    读旧记录 → 比对 case_hash → 变了就报 case_modified，但**旧记录保留**。
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._latest = {}
        self._offset = 0
        self._identity = None

    @contextmanager
    def transaction(self):
        """比较和追加共用排他锁，关闭文件时操作系统释放锁。"""
        with self.path.open("a+b") as stream:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            yield stream

    @staticmethod
    def _records(stream):
        for line in stream:
            if not line.strip():
                continue
            try:
                record = json.loads(line.decode("utf-8-sig"))
            except (ValueError, RecursionError):
                record = None
            if isinstance(record, dict) and isinstance(record.get("case_id"), str):
                yield record
            else:
                yield {"_corrupt": line[:120].decode("utf-8", errors="replace").strip()}

    def read(self) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.path.open("rb") as stream:
            return list(self._records(stream))

    def history(self, case_id: str) -> List[Dict[str, Any]]:
        return [e for e in self.read() if e.get("case_id") == case_id]

    def last(self, case_id: str, *, stream=None) -> Optional[Dict[str, Any]]:
        """批次内沿用索引，持锁后只解析上次读取以来追加的记录。"""
        if stream is None:
            history = self.history(case_id)
            return history[-1] if history else None
        info = os.fstat(stream.fileno())
        identity = (info.st_dev, info.st_ino)
        if identity != self._identity or info.st_size < self._offset:
            self._latest.clear()
            self._identity = identity
            self._offset = 0
        stream.seek(self._offset)
        for record in self._records(stream):
            if "case_id" in record:
                self._latest[record["case_id"]] = record
        self._offset = stream.tell()
        return self._latest.get(case_id)

    def append(self, entry: LedgerEntry, *, stream=None) -> None:
        if stream is None:
            with self.transaction() as locked:
                self.append(entry, stream=locked)
            return
        data = (json.dumps(entry.as_dict(), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                data = b"\n" + data
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())

    def detect_change(self, case_id: str, case_hash: str) -> Optional[Dict[str, Any]]:
        """返回最后一次不同哈希的记录（供报告里说明"输入被改过"）。"""
        prev = self.last(case_id)
        if prev and prev.get("case_hash") != case_hash:
            return prev
        return None


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# 自测
# --------------------------------------------------------------------------


def selftest() -> bool:
    import tempfile
    ok = True
    print("=== 溯源层自测 ===")

    def check(label: str, cond: bool, extra: str = "") -> None:
        nonlocal ok
        print(f"  {label:<46}{'PASS' if cond else 'FAIL'} {extra}")
        ok = ok and cond

    # ① 哈希稳定
    a = sha256_bytes(b"abc")
    b = sha256_bytes(b"abc")
    check("① 同内容哈希相同", a == b, a[:12])

    # ② 内容变则哈希变
    check("② 内容变则哈希变", sha256_bytes(b"abc") != sha256_bytes(b"abd"))

    # ③ 代码指纹
    fp = code_fingerprint()
    check("③ 代码指纹非空", len(fp) > 0, f"{len(fp)} 个文件 → {fingerprint_digest(fp)}")

    # ④ 来源哈希校验：正确 / 错误 / 缺失
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        f = d / "x.txt"
        f.write_text("hello", encoding="utf-8")
        good = sha256_file(f)
        r1 = check_sources([{"path": "x.txt", "sha256": good}], d)
        r2 = check_sources([{"path": "x.txt", "sha256": "0" * 64}], d)
        r3 = check_sources([{"path": "nope.txt", "sha256": good}], d)
        check("④a 哈希一致 → ok", r1[0].ok)
        check("④b 哈希不符 → 拒绝", not r2[0].ok, r2[0].reason)
        check("④c 文件缺失 → 拒绝", not r3[0].ok, r3[0].reason)

        # ⑤ 账本追加与变更检测
        led = Ledger(d / LEDGER_NAME)
        e1 = LedgerEntry(now_iso(), "case-1", "aaa", "POINT_PASS",
                         "digest1", CONSTRAINT_VERSION, 33.0)
        led.append(e1)
        check("⑤a 追加后可读回", len(led.history("case-1")) == 1)
        check("⑤b 哈希未变 → 不报变更",
              led.detect_change("case-1", "aaa") is None)
        changed = led.detect_change("case-1", "bbb")
        check("⑤c 哈希变了 → 报变更", changed is not None and changed["case_hash"] == "aaa")

        # ⑥ 追加不覆盖旧记录
        e2 = LedgerEntry(now_iso(), "case-1", "bbb", "MODEL_FAIL",
                         "digest1", CONSTRAINT_VERSION, 33.0)
        led.append(e2)
        hist = led.history("case-1")
        check("⑥ 追加不覆盖（两条都在）",
              len(hist) == 2 and hist[0]["case_hash"] == "aaa" and hist[1]["case_hash"] == "bbb",
              f"{[h['case_hash'] for h in hist]}")

    print(f"自测结果：{'全部通过' if ok else '有失败项'}")
    return ok


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    raise SystemExit(0 if selftest() else 1)
