"""P3.3 本地串行归档。公开摘要为清单，原件、结果和比较视图按源权限使用。"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import Iterable, Mapping
from uuid import uuid4

from .audit_core import audit, parse_case_doc
from .audit_result import PURPOSES, RESULT_VERSION
from .case_io import (Candidate, CaseInputUnderflow, UNREPRESENTABLE_CASE_NUMBER, check_case_input_numbers,
                      loads_case_input, run_cases_serial)
from .motorcad import MotReadError, parse_mot
from .motorcad_mapping import MAPPING_VERSION, PREVIEW_VERSION, MappingConfirmation, preview_mapping
from .plugins import PluginError, parse_request
from .provenance import SourceCheck, sha256_bytes
from .replay_compare import audit_view, bind_archive_audit_view, compare_entries, mapping_view
from .schema import SCHEMA_VERSION
from .thermal_receipt import thermal_receipt_warning


ARCHIVE_VERSION = 1
PARSER_VERSION = "p31-text-1"
_HEX32 = re.compile(r"[a-f0-9]{32}\Z")
_HEX64 = re.compile(r"[a-f0-9]{64}\Z")
_COMMIT = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")


class ReplayError(ValueError):
    """可保存于清单的错误，日志不包含调用方路径或底层异常原文。"""

    def __init__(self, stage: str, code: str):
        self.stage = stage
        self.code = code
        super().__init__(f"{stage}: {code}")


@dataclass(frozen=True)
class BuildIdentity:
    commit: str | None = None
    dirty: bool | None = None


@dataclass(frozen=True)
class AuditConfig:
    """显式提供插件与用途，回放不读取 CLI、环境或分级配置。"""

    plugins: tuple[str, ...] = ()
    purpose: str | None = None


@dataclass(frozen=True)
class MappingInput:
    key: str
    path: Path
    confirmations: tuple[MappingConfirmation, ...] = ()
    retain_input: bool = False
    retain_confirmations: bool = False


@dataclass(frozen=True)
class AuditInput:
    key: str
    path: Path
    config: AuditConfig = AuditConfig()
    source_paths: tuple[Path, ...] = ()
    retain_input: bool = False


@dataclass(frozen=True)
class ReplayBinding:
    """按旧清单的输入序号提供本地引用，外部审计证据按 sources 原顺序绑定。"""

    path: Path | None = None
    confirmations: tuple[MappingConfirmation, ...] | None = None
    source_paths: tuple[Path, ...] = ()


def _json(data) -> bytes:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def _decode(data: bytes, stage: str, code: str, *, case_input=False):
    def pairs(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("重复 JSON 键")
        return result

    try:
        loads = loads_case_input if case_input else json.loads
        value = loads(data.decode("utf-8-sig"), object_pairs_hook=pairs)
        _json(value)
        return value
    except (ValueError, TypeError, RecursionError):
        raise ReplayError(stage, code) from None


def _matches(pattern: re.Pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _digest(data) -> str:
    return sha256_bytes(_json(data))


def _build(identity: BuildIdentity) -> dict:
    if ((identity.commit is not None and not _matches(_COMMIT, identity.commit))
            or (identity.dirty is not None and type(identity.dirty) is not bool)):
        raise ReplayError("configuration", "invalid_build_identity")
    package = Path(__file__).resolve().parent
    files = {path.name: sha256_bytes(path.read_bytes()) for path in sorted(package.glob("*.py"))}
    return {"commit": identity.commit, "dirty": identity.dirty, "code_sha256": _digest(files)}


def _configuration(kind: str, audit_config: AuditConfig | None = None) -> dict:
    if kind == "mapping":
        return {"parser_version": PARSER_VERSION, "mapping_version": MAPPING_VERSION,
                "preview_version": PREVIEW_VERSION}
    if (not isinstance(audit_config, AuditConfig) or not isinstance(audit_config.plugins, (tuple, list))
            or any(not isinstance(plugin, str) for plugin in audit_config.plugins)
            or not (audit_config.purpose is None or isinstance(audit_config.purpose, str)
                    and audit_config.purpose in PURPOSES)):
        raise ReplayError("configuration", "invalid_configuration")
    try:
        active = parse_request(audit_config.plugins)
    except PluginError:
        raise ReplayError("configuration", "invalid_configuration") from None
    profile, required = PURPOSES.get(audit_config.purpose, (None, ()))
    return {"schema": SCHEMA_VERSION, "report_version": RESULT_VERSION, "plugins": active,
            "purpose": audit_config.purpose, "required_configuration": profile, "required_checks": list(required)}


def _check_configuration(row: dict) -> dict:
    config = row.get("configuration")
    if not isinstance(config, dict) or not _matches(_HEX64, row.get("configuration_sha256")):
        raise ReplayError("configuration", "missing_configuration")
    if _digest(config) != row["configuration_sha256"]:
        raise ReplayError("configuration", "configuration_digest_mismatch")
    if row["kind"] == "mapping":
        actual = _configuration("mapping")
    else:
        if not {"plugins", "purpose"} <= config.keys():
            raise ReplayError("configuration", "missing_configuration")
        actual = _configuration("audit", AuditConfig(config["plugins"], config["purpose"]))
    if not actual.keys() <= config.keys():
        raise ReplayError("configuration", "missing_configuration")
    if _json(actual) != _json(config):
        raise ReplayError("configuration", "unsupported_configuration_version")
    return config


def _ref_name(sequence: int, slot: str) -> str:
    return f"{sequence:06d}.{slot}"


def _store(root: Path, sequence: int, slot: str, data: bytes) -> dict:
    name = _ref_name(sequence, slot)
    try:
        with (root / name).open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        raise ReplayError("archive", "artifact_write_failed") from None
    return {"file": name, "sha256": sha256_bytes(data)}


def _read_local(path, stage: str, code: str) -> bytes:
    try:
        file = Path(path)
        if file.is_file():
            return file.read_bytes()
    except (TypeError, ValueError, OSError):
        raise ReplayError(stage, code) from None
    raise ReplayError(stage, code)


def _internal(root: Path, name: str, stage: str, missing: str) -> bytes:
    try:
        path = root / name
        if path.is_symlink() or path.resolve().parent != root:
            raise ReplayError(stage, "archive_reference_outside")
    except (OSError, RuntimeError):
        raise ReplayError(stage, "archive_reference_invalid") from None
    return _read_local(path, stage, missing)


def _checked_ref(root: Path, row: dict, key: str, slot: str) -> bytes:
    reference = row.get(key)
    stage = "archive_check"
    if reference is None:
        raise ReplayError(stage, "missing_" + key)
    if not isinstance(reference, dict) or reference.get("file") != _ref_name(row["sequence"], slot):
        raise ReplayError(stage, "archive_reference_invalid")
    if not _matches(_HEX64, reference.get("sha256")):
        raise ReplayError(stage, "archive_digest_invalid")
    data = _internal(root, reference["file"], stage, "missing_" + key)
    if sha256_bytes(data) != reference["sha256"]:
        raise ReplayError(stage, "archive_digest_mismatch")
    return data


def _publish(root: Path, manifest: dict) -> None:
    # 新目录由 mkdir 独占。文件写完才在同目录中原子发布清单。
    pending = root / ".manifest.pending"
    destination = root / "manifest.json"
    try:
        with pending.open("xb") as stream:
            stream.write(_json(manifest))
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.lexists(destination):
            raise FileExistsError
        os.rename(pending, destination)
    except OSError:
        raise ReplayError("archive", "manifest_publish_failed") from None


def load_manifest(run: Path) -> dict:
    """读取已发布的清单；逐案文件在回放和比较时另行核对。"""
    root = Path(run).resolve()
    data = _internal(root, "manifest.json", "manifest", "run_incomplete")
    manifest = _decode(data, "manifest", "manifest_invalid")
    if not isinstance(manifest, dict):
        raise ReplayError("manifest", "manifest_invalid")
    if type(manifest.get("format_version")) is not int or manifest["format_version"] != ARCHIVE_VERSION:
        raise ReplayError("manifest", "unsupported_archive_version")
    build, entries = manifest.get("build"), manifest.get("entries")
    if (not _matches(_HEX32, manifest.get("run_id")) or not isinstance(build, dict)
            or not _matches(_HEX64, build.get("code_sha256")) or not isinstance(entries, list)
            or (build.get("commit") is not None and not _matches(_COMMIT, build["commit"]))
            or (build.get("dirty") is not None and type(build["dirty"]) is not bool)):
        raise ReplayError("manifest", "manifest_invalid")
    for sequence, row in enumerate(entries, 1):
        if (not isinstance(row, dict) or type(row.get("sequence")) is not int or row["sequence"] != sequence
                or row.get("kind") not in ("mapping", "audit", "unknown")
                or row.get("archive_status") not in ("archived", "failed")
                or (row.get("key_sha256") is not None and not _matches(_HEX64, row["key_sha256"]))
                or (row.get("audit_case_id_sha256") is not None and not _matches(_HEX64, row["audit_case_id_sha256"]))):
            raise ReplayError("manifest", "manifest_invalid")
    return manifest


def _confirmations_bytes(confirmations) -> bytes:
    if not isinstance(confirmations, (tuple, list)) or any(not isinstance(c, MappingConfirmation) for c in confirmations):
        raise ReplayError("confirmation", "invalid_confirmation_input")
    try:
        return _json([asdict(c) for c in confirmations])
    except (ValueError, TypeError, RecursionError):
        raise ReplayError("confirmation", "invalid_confirmation_input") from None


def _mapping(data: bytes, confirmations: bytes) -> tuple[dict, dict, dict]:
    declarations = _decode(confirmations, "confirmation", "invalid_confirmation_input")
    try:
        if not isinstance(declarations, list):
            raise TypeError
        claims = tuple(MappingConfirmation(**item) for item in declarations)
    except TypeError:
        raise ReplayError("confirmation", "invalid_confirmation_input") from None
    # 解析器当前只接收文件，为已核验字节创建独立私有临时副本。
    with TemporaryDirectory(prefix="mdca-replay-") as directory:
        snapshot = Path(directory) / "snapshot.mot"
        snapshot.write_bytes(data)
        try:
            document = parse_mot(snapshot)
        except MotReadError as exc:
            raise ReplayError("parse", exc.code) from None
    report = asdict(preview_mapping(document, claims))
    return report, mapping_view(report, declarations), {"engineering_status": None}


def _sources(declared, paths, expected: list | None) -> tuple[list[SourceCheck], list]:
    """固定实际来源校验结果，不让内核重读可能已改变的外部文件。"""
    if not isinstance(declared, list):
        return [SourceCheck("", None, None, False, "来源应为数组")], []
    if not isinstance(paths, (tuple, list)):
        raise ReplayError("source_binding", "missing_source_binding")
    if len(paths) > len(declared):
        raise ReplayError("source_binding", "unexpected_source_binding")
    if expected is not None and len(expected) != len(declared):
        raise ReplayError("source_binding", "source_digest_missing")
    checks, actuals = [], []
    for index, item in enumerate(declared):
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
            if expected is not None and expected[index] is not None:
                raise ReplayError("source_binding", "source_digest_mismatch")
            checks.append(SourceCheck("", None, None, False, "来源缺少有效文件路径"))
            actuals.append(None)
            continue
        if index >= len(paths) or paths[index] is None:
            raise ReplayError("source_binding", "missing_source_binding")
        actual = sha256_bytes(_read_local(paths[index], "source_binding", "missing_source_binding"))
        if expected is not None and actual != expected[index]:
            raise ReplayError("source_binding", "source_digest_mismatch")
        stated = item.get("sha256")
        ok = stated is None or stated == actual
        reason = "未声明哈希，仅记录实际值" if stated is None else "哈希一致" if ok else "哈希不一致：文件被替换或修改"
        checks.append(SourceCheck(item["path"], stated, actual, ok, reason))
        actuals.append(actual)
    return checks, actuals


def _audit(data: bytes, config: dict, paths, expected: list | None, row: dict) -> tuple[dict, dict, dict]:
    raw = _decode(data, "parse", "invalid_case_json", case_input=True)
    # 显式的正式案例路径只接收现有 JSON 契约。不要把预览或原始模型当案例。
    if (not isinstance(raw, dict) or raw.get("schema") != SCHEMA_VERSION
            or {"preview_version", "reports", "engineering_audit", "audit"}.intersection(raw)):
        raise ReplayError("parse", "not_formal_case")
    if isinstance(raw.get("case_id"), str) and raw["case_id"]:
        row["audit_case_id_sha256"] = _digest(raw["case_id"])
    try:
        check_case_input_numbers(raw)
        case = parse_case_doc(raw, "snapshot.json")
    except CaseInputUnderflow:
        raise ReplayError("parse", UNREPRESENTABLE_CASE_NUMBER) from None
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        raise ReplayError("parse", "invalid_case_json") from None
    checks, row["source_sha256"] = _sources(case.sources, paths, expected)
    item = Candidate(case, Path("snapshot.json"), "snapshot.json", sequence=row["sequence"])
    failures = []
    outputs = run_cases_serial([item], lambda candidate: audit(candidate.case, config["plugins"],
                               purpose=config["purpose"], _check_sources=lambda sources, base: checks), failures)
    result = next(outputs, None)
    if result is None:
        raise ReplayError("execution", failures[0]["code"] if failures else "execution_error")
    report = result[1]
    view = audit_view(report)
    return report, view, {"engineering_status": view["status"], "case_hash": report["provenance"]["case_hash"],
                          "case_hash_version": report["provenance"].get("case_hash_version"),
                          "audit_code_digest": report["provenance"].get("code_digest"),
                          "execution_status": view["execution_status"]}


def _execute(root: Path, row: dict, config: dict, data: bytes, confirmations: bytes | None, *,
             retain_input: bool, retain_confirmations: bool, paths=(), expected_sources=None) -> None:
    sequence = row["sequence"]
    row.update(input_sha256=sha256_bytes(data), configuration=config, configuration_sha256=_digest(config))
    if retain_input:
        row["input"] = _store(root, sequence, "input.mot" if row["kind"] == "mapping" else "input.json", data)
    if row["kind"] == "mapping":
        row["confirmations_sha256"] = sha256_bytes(confirmations)
        row["confirmations_empty"] = confirmations == b"[]"
        if retain_confirmations:
            row["confirmations"] = _store(root, sequence, "confirmations.json", confirmations)
        report, view, metadata = _mapping(data, confirmations)
    else:
        report, view, metadata = _audit(data, config, paths, expected_sources, row)
    row["report"] = _store(root, sequence, "report.json", _json(report))
    row["view"] = _store(root, sequence, "view.json", _json(view))
    row.update(metadata, archive_status="archived")


def _new_case(root: Path, row: dict, item: MappingInput | AuditInput) -> None:
    if not isinstance(item, (MappingInput, AuditInput)):
        raise ReplayError("input", "invalid_input")
    kind = "mapping" if isinstance(item, MappingInput) else "audit"
    row["kind"] = kind
    if not isinstance(item.key, str) or not item.key.strip():
        raise ReplayError("input", "missing_stable_key")
    row["key_sha256"] = _digest(item.key)
    config = _configuration(kind, item.config if isinstance(item, AuditInput) else None)
    data = _read_local(item.path, "input", "input_unreadable")
    row.update(input_sha256=sha256_bytes(data), configuration=config, configuration_sha256=_digest(config))
    if isinstance(item, MappingInput):
        _execute(root, row, config, data, _confirmations_bytes(item.confirmations), retain_input=item.retain_input,
                 retain_confirmations=item.retain_confirmations)
    else:
        _execute(root, row, config, data, None, retain_input=item.retain_input, retain_confirmations=False,
                 paths=item.source_paths)


def _verified_outputs(root: Path, row: dict, *, compare: bool = False) -> dict | None:
    report_bytes = None
    if row.get("report") is not None or row["archive_status"] == "archived":
        report_bytes = _checked_ref(root, row, "report", "report.json")
    if row.get("view") is not None or row["archive_status"] == "archived":
        view = _decode(_checked_ref(root, row, "view", "view.json"), "archive_check", "archive_view_invalid")
        if (not isinstance(view, dict) or view.get("kind") != row["kind"]
                or (row["kind"] == "mapping" and not isinstance(view.get("targets"), dict))
                or (row["kind"] == "audit" and not isinstance(view.get("checks"), dict))):
            raise ReplayError("archive_check", "archive_view_invalid")
        if compare and row["kind"] == "audit":
            # 原报告与稳定视图各自校验过摘要，再核对可以相互印证的证据。
            report = _decode(report_bytes, "archive_check", "archive_report_invalid") if report_bytes is not None else {}
            if not isinstance(report, dict):
                raise ReplayError("archive_check", "archive_report_invalid")
            return bind_archive_audit_view(view, report, thermal_receipt_warning(report), manifest=row)
        return view
    return None


def _replay_case(root: Path, row: dict, prior: Path, old: dict, binding: ReplayBinding) -> None:
    row.update(kind=old["kind"], key_sha256=old.get("key_sha256"), audit_case_id_sha256=old.get("audit_case_id_sha256"))
    if old["kind"] == "unknown" or not _matches(_HEX64, old.get("input_sha256")):
        raise ReplayError("input_binding", "missing_input_identity")
    config = _check_configuration(old)
    row.update(configuration=config, configuration_sha256=old["configuration_sha256"])
    _verified_outputs(prior, old)
    retained = old.get("input") is not None
    if retained:
        suffix = "input.mot" if old["kind"] == "mapping" else "input.json"
        data = _checked_ref(prior, old, "input", suffix)
    else:
        data = _read_local(binding.path, "input_binding", "missing_input_binding")
    if sha256_bytes(data) != old["input_sha256"]:
        raise ReplayError("input_binding", "input_digest_mismatch")
    row["input_sha256"] = old["input_sha256"]
    if old["kind"] == "mapping":
        retained_confirmation = old.get("confirmations") is not None
        if retained_confirmation:
            confirmations = _checked_ref(prior, old, "confirmations", "confirmations.json")
        elif binding.confirmations is not None:
            confirmations = _confirmations_bytes(binding.confirmations)
        elif old.get("confirmations_empty") is True:
            confirmations = b"[]"
        else:
            raise ReplayError("confirmation_binding", "missing_confirmation_binding")
        if not _matches(_HEX64, old.get("confirmations_sha256")):
            raise ReplayError("confirmation_binding", "missing_confirmation_identity")
        if sha256_bytes(confirmations) != old["confirmations_sha256"]:
            raise ReplayError("confirmation_binding", "confirmation_digest_mismatch")
        _execute(root, row, config, data, confirmations, retain_input=retained, retain_confirmations=retained_confirmation)
    else:
        sources = old.get("source_sha256")
        if (old["archive_status"] == "archived" or (old.get("failure") or {}).get("stage") == "source_binding") and not isinstance(sources, list):
            raise ReplayError("source_binding", "source_digest_missing")
        _execute(root, row, config, data, None, retain_input=retained, retain_confirmations=False,
                 paths=binding.source_paths, expected_sources=sources)


def _run(items, output: Path, build: BuildIdentity, run_id: str | None, operation, *, parent=None) -> Path:
    identity = _build(build)
    run_id = uuid4().hex if run_id is None else run_id
    if not _matches(_HEX32, run_id):
        raise ReplayError("archive", "invalid_run_id")
    root = Path(output).resolve() / run_id
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        raise ReplayError("archive", "run_exists") from None
    except OSError:
        raise ReplayError("archive", "run_create_failed") from None
    manifest = {"format_version": ARCHIVE_VERSION, "run_id": run_id, "replayed_from": parent,
                "created_at": datetime.now(timezone.utc).isoformat(), "build": identity, "entries": []}
    for sequence, item in enumerate(items, 1):
        start = perf_counter_ns()
        row = {"sequence": sequence, "kind": "unknown", "archive_status": "failed", "engineering_status": None}
        try:
            operation(root, row, item)
        except ReplayError as exc:
            row["failure"] = {"stage": exc.stage, "code": exc.code}
        except Exception:
            row["failure"] = {"stage": "execution", "code": "execution_error"}
        row["elapsed_ns"] = perf_counter_ns() - start
        manifest["entries"].append(row)
    manifest["counts"] = dict(Counter(row["archive_status"] for row in manifest["entries"]))
    _publish(root, manifest)
    return root


def archive_run(inputs: Iterable[MappingInput | AuditInput], output: Path, *,
                build: BuildIdentity = BuildIdentity(), run_id: str | None = None) -> Path:
    """依次归档显式输入，返回新运行目录。默认只读引用原件和确认。"""
    return _run(inputs, output, build, run_id, _new_case)


def replay_run(run: Path, output: Path, *, bindings: Mapping[int, ReplayBinding] | None = None,
               build: BuildIdentity = BuildIdentity(), run_id: str | None = None) -> Path:
    """按旧运行顺序核对绑定并用当前代码重跑，任何旧结果均保持原样。"""
    prior = Path(run).resolve()
    manifest = load_manifest(prior)
    bindings = {} if bindings is None else bindings

    def invoke(root, row, old):
        binding = bindings.get(old["sequence"], ReplayBinding())
        if not isinstance(binding, ReplayBinding):
            row.update(kind=old["kind"], key_sha256=old.get("key_sha256"))
            raise ReplayError("input_binding", "invalid_binding")
        _replay_case(root, row, prior, old, binding)

    return _run(manifest["entries"], output, build, run_id, invoke, parent=manifest["run_id"])


def compare_runs(before: Path, after: Path) -> dict:
    """比较已发布的本地运行；差异和证据仍按源权限处理。"""
    roots = [Path(before).resolve(), Path(after).resolve()]
    manifests = [load_manifest(root) for root in roots]
    views = []
    for root, manifest in zip(roots, manifests):
        items = {}
        for row in manifest["entries"]:
            try:
                view = _verified_outputs(root, row, compare=True)
                if row["archive_status"] == "archived":
                    _check_configuration_for_compare(row)
                if row.get("input") is not None:
                    slot = "input.mot" if row["kind"] == "mapping" else "input.json"
                    if sha256_bytes(_checked_ref(root, row, "input", slot)) != row.get("input_sha256"):
                        raise ReplayError("archive_check", "input_digest_mismatch")
                if row.get("confirmations") is not None:
                    if sha256_bytes(_checked_ref(root, row, "confirmations", "confirmations.json")) != row.get("confirmations_sha256"):
                        raise ReplayError("archive_check", "confirmation_digest_mismatch")
                items[row["sequence"]] = (view, None)
            except ReplayError as exc:
                items[row["sequence"]] = (None, {"stage": exc.stage, "code": exc.code})
        views.append(items)
    return compare_entries(manifests[0], manifests[1], views[0], views[1])


def _check_configuration_for_compare(row: dict) -> None:
    # 比较只需要历史配置自身完整，允许由不同安装版本独立生成的结果。
    config = row.get("configuration")
    if not isinstance(config, dict) or not _matches(_HEX64, row.get("configuration_sha256")):
        raise ReplayError("configuration", "missing_configuration")
    if _digest(config) != row["configuration_sha256"]:
        raise ReplayError("configuration", "configuration_digest_mismatch")
