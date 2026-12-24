"""采集已有 Motor-CAD 结果，核对来源并生成本地映射预览。"""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path, PurePosixPath
import re
from stat import FILE_ATTRIBUTE_REPARSE_POINT

from .motorcad import MotReadError, parse_mot
from .motorcad_mapping import _has_declared_value as _declared, preview_mapping
from .motorcad_native import ORIGIN_FIELDS, describe_result_origin
from .motorcad_sources import Binding, GROUPS, restore_capture


BUNDLE_VERSION = 1
COLLECTOR_VERSION = "p35.1-r2"
MAPPING_VERSION = 2
_SHA = re.compile(r"[0-9a-f]{64}")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_RESULT_REF = re.compile(r"results/[0-9]{4,}-(electromagnetic|thermal|losses)\.(csv|json)")
_SOURCE_TYPES = {"offline", "synthetic", "synthetic_api", "motorcad_api"}
_POINT_KEYS = ("point_id", "speed_rpm", "load_case", "conditions_id", "analysis")
_DESIGN_KEYS = ("design_id", "design_version", "software_version")
_BINDING_KEYS = (*_DESIGN_KEYS, *_POINT_KEYS, "model_sha256")
_RUN_FIELDS = ("solution_type", "solve_status", "freshness", "analysis")
_SOLUTION_DOMAINS = {"SteadyState": "steady_state", "Transient": "transient"}
_SYNTHETIC_SOLUTIONS = {"synthetic-paired", "synthetic_emag_thermal"}

# 目标路径、来源组、角色、原始口径和目标单位。口径标签是 MDCA 声明值。
_RULES = {
    "params.n_rpm": ("electromagnetic", "result", "shaft_speed", "rpm"),
    "params.T_out": ("electromagnetic", "result", "shaft_output_torque", "N.m"),
    "params.I_rms": ("electromagnetic", "result", "phase_rms", "A"),
    "params.I_peak": ("electromagnetic", "result", "phase_peak", "A"),
    "params.U_bus": ("electromagnetic", "boundary", "dc_bus", "V"),
    "params.R_phase": ("electromagnetic", "result", "phase_resistance_at_reference_temperature", "Ohm"),
    "params.lambda_pm": ("electromagnetic", "result", "permanent_magnet_flux_linkage", "mWb"),
    "params.E_line_pk": ("electromagnetic", "result", "line_to_line_back_emf_peak", "V"),
    "params.P_out": ("electromagnetic", "result", "shaft_output_power", "W"),
    "params.eta": ("electromagnetic", "result", "shaft_output_over_input_power", "%"),
    "params.Pcu": ("losses", "result", "three_phase_total_copper_loss_at_reference_temperature", "W"),
    "params.Pfe": ("losses", "result", "total_stator_iron_loss", "W"),
    "params.Peddy": ("losses", "result", "eddy_current_loss", "W"),
    "params.P_loss": ("losses", "result", "total_loss", "W"),
    "params.Ta": ("thermal", "boundary", "thermal_ambient_boundary", "C"),
    "reported.Tw": ("thermal", "result", "winding_mean_temperature", "C"),
    "reported.Ts": ("thermal", "result", "stator_mean_temperature", "C"),
    "reported.Tr": ("thermal", "result", "rotor_mean_temperature", "C"),
    "params.Tref": ("losses", "boundary", "copper_reference_temperature", "C"),
}
_SHORT_TARGETS = {name.split(".")[1]: name for name in _RULES}
_SCALE = {("kW", "W"): 3, ("mW", "W"): -3, ("Wb", "mWb"): 3, ("mV", "V"): -3,
          ("mA", "A"): -3, ("mOhm", "Ohm"): -3, ("1", "%"): 2}
_SAME_UNIT = {"°C": "C", "℃": "C", "Ω": "Ohm", "N·m": "N.m", "mΩ": "mOhm"}
_CONFLICT = {"result_origin_conflict", "model_hash_mismatch", "model_identity_mismatch", "operating_point_conflict",
             "speed_conflict", "reference_temperature_conflict", "solution_analysis_conflict",
             "row_run_conflict"}
_REQUEST = {
    "export_recalculation_isolated": "独立归档导出重算，核对运行标识和重算证据引用。",
    "result_origin_conflict": "核对既有解声明与导出重算证据的冲突。",
    "result_origin_unknown": "补充结果的可核实来源证据。",
    "result_origin_invalid": "核对结果来源声明的枚举值。",
    "recalculation_unconfirmed": "补充导出是否重算的独立证据引用。",
    "existing_solution_unverified": "补充该结果来自既有解的独立证据。",
    "missing_source": "提供同一模型及工况的独立结果或边界声明。",
    "model_hash_mismatch": "核对原模型及源结果清单的 SHA-256，按原工况重新绑定。",
    "model_unavailable": "提供可读取的原始 .mot 配置快照。",
    "model_identity_mismatch": "核对设计和软件版本。",
    "model_identity_unknown": "补充设计及软件版本。",
    "operating_point_conflict": "拆分不同转速、负载或边界条件的结果。",
    "operating_point_unknown": "补充工况标识、转速、负载和独立工况条件引用。",
    "solve_status_unconfirmed": "核对求解类型及已有收敛状态。",
    "solution_type_unconfirmed": "补充受支持的明确求解类型，以软件文档核对原始枚举。",
    "solution_analysis_conflict": "核对求解类型与稳态或瞬态分析口径。",
    "row_run_conflict": "核对逐行求解、状态、时效和分析声明与结果来源声明。",
    "field_missing": "补充可回查的原始字段名称。",
    "freshness_unconfirmed": "核对结果是否对应当前模型和求解，排除历史缓存。",
    "transient_unsupported": "补充时间序列及时间采样口径，当前保留原始证据。",
    "group_mismatch": "核对结果分组及其来源。",
    "role_mismatch": "补充当前计算结果或已明确标识的工况边界。",
    "basis_mismatch": "核对所需物理定义，包括相/线、RMS/Peak、节点及总分项口径。",
    "basis_evidence_missing": "补充可追溯的物理口径、单位及来源依据。",
    "unit_mismatch": "核实原单位及量纲，补充支持的显式单位。",
    "empty_value": "询问源表为何留空并补充实际读数。",
    "invalid_value": "回查原值及原始数值表示。",
    "speed_conflict": "核对轴转速与工况声明，按不同运行点归档。",
    "reference_temperature_unconfirmed": "提供独立温度基准和同基准铜耗/电阻依据。",
    "reference_temperature_conflict": "核对铜耗或相电阻的基准与独立声明的 Tref。",
    "ambiguous_source": "由人工核对候选是否互为别名或分项，选择有独立依据的记录。",
    "live_verification_required": "需实机确认变量、节点、单位、工况及结果有效性。",
    "manual_confirmation_required": "请核对所列证据并人工确认映射。",
    "source_error": "按采集报告定位源文件或读取失败，再补采或补充证据。",
}


class CollectionError(ValueError):
    """面向调用方的采集或完整性错误，使用稳定原因码。"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _json(value) -> bytes:
    return (json.dumps(value, ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _number(raw):
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not _NUMBER.fullmatch(text) or len(text) > 256:
        return None
    # 有限的 MDCA 数值范围，兼容十进制原值并拒绝下溢为零。
    try:
        value = Decimal(text)
        approximation = float(value)
    except (ArithmeticError, ValueError):
        return None
    if not isfinite(approximation) or (approximation == 0 and not value.is_zero()):
        return None
    return value


def _binding_reasons(expected: Binding, actual: Binding, model_hash: str | None) -> list:
    reasons = []
    if model_hash is None:
        reasons.append("model_unavailable")
    elif expected.model_sha256 != model_hash or actual.model_sha256 != model_hash:
        reasons.append("model_hash_mismatch")
    if not all(_declared(getattr(item, key)) for item in (expected, actual) for key in _DESIGN_KEYS):
        reasons.append("model_identity_unknown")
    elif any(getattr(expected, key) != getattr(actual, key) for key in _DESIGN_KEYS):
        reasons.append("model_identity_mismatch")
    speeds = [_number(item.speed_rpm) for item in (expected, actual)]
    keys = tuple(key for key in _POINT_KEYS if key != "speed_rpm")
    if None in speeds or not all(_declared(getattr(item, key)) for item in (expected, actual) for key in keys):
        reasons.append("operating_point_unknown")
    elif speeds[0] != speeds[1] or any(getattr(expected, key) != getattr(actual, key) for key in keys):
        reasons.append("operating_point_conflict")
    return reasons


def _source_reasons(binding: Binding) -> list:
    reasons = []
    solution = binding.solution_type
    if not (solution in _SOLUTION_DOMAINS or solution in ("EMagnetic", "Lab")
            or (solution in _SYNTHETIC_SOLUTIONS and binding.software_version.startswith("synthetic"))):
        reasons.append("solution_type_unconfirmed")
    if solution in _SOLUTION_DOMAINS and _SOLUTION_DOMAINS[solution] != binding.analysis:
        reasons.append("solution_analysis_conflict")
    if binding.solve_status != "converged":
        reasons.append("solve_status_unconfirmed")
    if binding.freshness != "current":
        reasons.append("freshness_unconfirmed")
    if binding.analysis != "steady_state":
        reasons.append("transient_unsupported")
    return reasons


def _row_run_reasons(row, binding):
    declarations = {key: row[key] for key in _RUN_FIELDS if key in row and row[key] != ""}
    if not declarations:
        return []
    reasons = _source_reasons(replace(binding, **declarations))
    if any(value != getattr(binding, key) for key, value in declarations.items()):
        reasons.append("row_run_conflict")
    return reasons


def _converted(number: Decimal, unit: str, expected: str):
    unit = _SAME_UNIT.get(unit, unit)
    if unit == expected:
        return number
    shift = _SCALE.get((unit, expected))
    if shift is None:
        return None
    sign, digits, exponent = number.as_tuple()
    result = Decimal((sign, digits, exponent + shift))
    return _number(str(result))


def _origin_declarations(row):
    return {key: row[key] for key in ORIGIN_FIELDS if key in row}


def _candidate(row, source, binding, source_type, source_reasons):
    target = _SHORT_TARGETS.get(row["target"], row["target"])
    rule = _RULES.get(target)
    raw = row["value"]
    reasons = list(dict.fromkeys((*source_reasons, *_row_run_reasons(row, binding))))
    evidence = row["evidence"]
    if evidence.get("issue"):
        reasons.append("source_error")
    result = {
        "field": row["field"], "value_original": raw, "source_unit": row["unit"],
        "source": source, "source_type": source_type, "evidence": evidence,
        "operating_point": {key: getattr(binding, key) for key in _POINT_KEYS},
        "basis": row["basis"], "basis_ref": row.get("basis_ref", ""), "role": row["role"],
        "target": target, "normalized_unit": None, "normalized_value": None,
        "reasons": reasons,
    }
    for key in ("node_number", "node_name", "reference_temperature_C"):
        if key in row:
            result[key] = row[key]
    declared_binding = {key: row[key] for key in (*_BINDING_KEYS, *_RUN_FIELDS) if key in row}
    if declared_binding:
        result["declared_binding"] = declared_binding
    origin = _origin_declarations(row)
    if origin:
        result["result_origin"] = describe_result_origin(origin)
        reasons.extend(result["result_origin"]["reasons"])
        conflict = _row_binding_conflict((row,), binding)
        if conflict and conflict not in reasons:
            reasons.append(conflict)
        if _observed_speed_conflict((row,), binding) and "speed_conflict" not in reasons:
            reasons.append("speed_conflict")
    if rule is None:
        reasons.append("supplementary_evidence")
        if not raw.strip():
            reasons.append("empty_value")
        result["status"] = _status(reasons)
        return result

    group, role, basis, unit = rule
    result["normalized_unit"] = unit
    if source["group"] != group:
        reasons.append("group_mismatch")
    if row["role"] != role:
        reasons.append("role_mismatch")
    if row["basis"] != basis:
        reasons.append("basis_mismatch")
    if not _declared(row["field"]):
        reasons.append("field_missing")
    if not _declared(result["basis_ref"]):
        reasons.append("basis_evidence_missing")
    if source_type == "motorcad_api":
        reasons.append("live_verification_required")
    if target in ("params.Pcu", "params.R_phase") and _number(row.get("reference_temperature_C")) is None:
        reasons.append("reference_temperature_unconfirmed")
    number = _number(raw)
    normalized = _converted(number, row["unit"], unit) if number is not None else None
    if number is None:
        reasons.append("empty_value" if not raw.strip() else "invalid_value")
    elif normalized is None:
        reasons.append("unit_mismatch")
    elif target == "params.n_rpm" and normalized != _number(binding.speed_rpm):
        reasons.append("speed_conflict")
    if not reasons:
        result["normalized_value"] = str(normalized)
        reasons.append("manual_confirmation_required")
    result["status"] = _status(reasons)
    return result


def _status(reasons: list) -> str:
    if _CONFLICT.intersection(reasons):
        return "conflict"
    return "missing" if "empty_value" in reasons else "pending"


def _block(row, reason):
    row["normalized_value"] = None
    row["reasons"] = [code for code in row["reasons"] if code != "manual_confirmation_required"] + [reason]
    row["status"] = _status(row["reasons"])


def _targets(results):
    by_target = {key: [] for key in _RULES}
    for index, row in enumerate(results):
        if row["target"] in by_target:
            by_target[row["target"]].append(index)

    # 单个受支持来源才保留待核数值。相等、相异均不能判定记录身份。
    for indices in by_target.values():
        plausible = [results[i] for i in indices if results[i]["normalized_value"] is not None]
        if len(plausible) > 1:
            for row in plausible:
                _block(row, "ambiguous_source")
    tref = [results[i]["normalized_value"] for i in by_target["params.Tref"]
            if results[i]["normalized_value"] is not None]
    for key in ("params.Pcu", "params.R_phase"):
        for index in by_target[key]:
            row = results[index]
            if row["normalized_value"] is None:
                continue
            if not tref:
                _block(row, "reference_temperature_unconfirmed")
            elif _number(tref[0]) != _number(row["reference_temperature_C"]):
                _block(row, "reference_temperature_conflict")

    targets = {}
    for key, (group, role, basis, unit) in _RULES.items():
        indices = by_target[key]
        statuses = {results[i]["status"] for i in indices}
        status = next((s for s in ("conflict", "pending") if s in statuses), "missing")
        reasons = list(dict.fromkeys(reason for i in indices for reason in results[i]["reasons"]))
        targets[key] = {"status": status, "unit": unit, "basis": basis, "group": group, "role": role,
                        "candidates": indices, "reasons": reasons or ["missing_source"]}
    return targets


def _store(root: Path, name: str, payload: bytes) -> dict:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(payload)
    return {"ref": name, "sha256": _digest(payload)}


def _read_model(path):
    if path is None:
        return None, "model_unavailable"
    try:
        return parse_mot(path), None
    except MotReadError as exc:
        return None, exc.code


def _validate_inputs(adapter, binding, model_ref):
    if not isinstance(binding, Binding) or not all(isinstance(value, str) for value in asdict(binding).values()):
        raise CollectionError("invalid_binding")
    if not isinstance(model_ref, str) or not _LABEL.fullmatch(model_ref):
        raise CollectionError("invalid_model_ref")
    if adapter.source_type not in _SOURCE_TYPES:
        raise CollectionError("invalid_source_type")


def _observed_speed_conflict(rows, binding):
    speed = _number(binding.speed_rpm)
    for row in rows:
        if (row["target"] not in ("n_rpm", "params.n_rpm") or row["basis"] != "shaft_speed"
                or row["role"] != "result" or row["unit"] != "rpm" or row["evidence"].get("issue")):
            continue
        observed = _number(row["value"])
        if speed is not None and observed is not None and observed != speed:
            return True
    return False


def _row_binding_conflict(rows, binding):
    for row in rows:
        for key in _BINDING_KEYS:
            if key == "analysis" or key not in row or not row[key].strip():
                continue
            expected = getattr(binding, key)
            if key == "speed_rpm":
                observed = _number(row[key])
                if observed is not None and observed == _number(expected):
                    continue
                return "operating_point_conflict"
            if row[key] != expected:
                if key == "model_sha256":
                    return "model_hash_mismatch"
                return "model_identity_mismatch" if key in _DESIGN_KEYS else "operating_point_conflict"
    return None


def _fingerprints(model_hash, binding, sources, normalized_sha256):
    result_files = [{key: item[key] for key in ("group", "sha256")} for item in sources]
    return {"model_sha256": model_hash, "binding_sha256": _digest(_json(binding)),
            "results_sha256": _digest(_json(result_files)), "normalized_sha256": normalized_sha256}


def _project_capture(capture, source, binding, model_hash, source_type):
    binding_reasons = _binding_reasons(binding, capture.binding, model_hash)
    ordinary_rows = tuple(row for row in capture.rows if not _origin_declarations(row))
    row_conflict = _row_binding_conflict(ordinary_rows, capture.binding)
    if row_conflict and row_conflict not in binding_reasons:
        binding_reasons.append(row_conflict)
    if _observed_speed_conflict(ordinary_rows, capture.binding):
        binding_reasons.append("speed_conflict")
    issues = [*capture.issues, *binding_reasons]
    reasons = list(dict.fromkeys((*binding_reasons, *_source_reasons(binding),
                                  *_source_reasons(capture.binding))))
    rows = [_candidate(row, source, capture.binding, source_type, reasons)
            for row in capture.rows]
    has_data = any(row["value_original"].strip() and row["role"] in ("result", "boundary")
                   and "result_origin" not in row and not row["evidence"].get("issue") for row in rows)
    source_available = has_data and not binding_reasons
    return ({**source, "binding": asdict(capture.binding), "issues": issues,
             "unconfirmed": reasons, "encoding": capture.encoding,
             "expected_sha256": capture.expected_sha256 or None, "row_count": len(rows),
             "available": source_available}, rows)


def _summarize_results(results):
    targets = _targets(results)
    requests = [{"target": key, "status": item["status"], "reasons": item["reasons"],
                 "action": [_REQUEST[code] for code in item["reasons"]]}
                for key, item in targets.items()]
    return targets, requests


def _availability(sources):
    available = {source["group"] for source in sources if source["available"]}
    groups = {group: ("AVAILABLE" if group in available else "UNAVAILABLE") for group in GROUPS}
    missing = [group for group in GROUPS if group not in available]
    status = "FAILED" if not available else (
        "PARTIAL" if missing or any(source["issues"] for source in sources) else "COMPLETE")
    return groups, missing, status


def collect_bundle(adapter, binding: Binding, model_path, output, *,
                   model_ref="source.mot", include_model=False) -> dict:
    """生成单个工况的结果包。目录必须不存在，最终清单以原子替换发布。"""
    _validate_inputs(adapter, binding, model_ref)
    root = Path(output)
    try:
        root.mkdir()
    except FileExistsError:
        raise CollectionError("output_exists") from None
    document, model_issue = _read_model(model_path)
    model_hash = document.file_sha256 if document else None
    model_matches = model_hash is not None and model_hash == binding.model_sha256
    artifacts = []
    model = {"ref": model_ref, "sha256": model_hash, "expected_sha256": binding.model_sha256,
             "storage": "external" if model_hash else "unavailable"}
    if include_model and model_matches:
        payload = Path(model_path).read_bytes()
        if _digest(payload) != model_hash:
            raise CollectionError("model_changed_during_read")
        artifact = _store(root, "model/source.mot", payload)
        artifacts.append(artifact)
        model.update(storage="included", ref=artifact["ref"])

    sources, results = [], []
    if model_matches:
        captures = adapter.capture()
    else:
        # 一开始无法绑定请求的模型时，避免向注入连接发起读取。
        captures = ()
    for index, capture in enumerate(captures, 1):
        if capture.group not in GROUPS or capture.extension not in ("csv", "json"):
            raise CollectionError("invalid_source_capture")
        ref = f"results/{index:04d}-{capture.group}.{capture.extension}"
        artifact = _store(root, ref, capture.raw)
        artifacts.append(artifact)
        source = {**artifact, "group": capture.group}
        source, rows = _project_capture(capture, source, binding, model_hash, adapter.source_type)
        sources.append(source)
        results.extend(rows)

    targets, requests = _summarize_results(results)
    normalized = {"mapping_version": MAPPING_VERSION, "binding": asdict(binding),
                  "configuration_preview": json.loads(preview_mapping(document).to_json()) if model_matches else None,
                  "results": results, "targets": targets, "evidence_requests": requests}
    groups, missing_groups, status = _availability(sources)
    model_issues = [model_issue] if model_issue else ([] if model_matches else ["model_hash_mismatch"])
    report = {"status": status, "model_issues": model_issues, "groups": groups,
              "source_type": adapter.source_type, "binding": asdict(binding), "model": model,
              "capabilities": adapter.capabilities, "sources": sources, "missing_groups": missing_groups,
              "evidence_requests": requests}
    normalized_artifact = _store(root, "normalized.json", _json(normalized))
    artifacts.extend((normalized_artifact, _store(root, "collection_report.json", _json(report))))
    manifest = {
        "bundle_version": BUNDLE_VERSION, "collector_version": COLLECTOR_VERSION,
        "mapping_version": MAPPING_VERSION, "collected_at": datetime.now(timezone.utc).isoformat(),
        "binding": asdict(binding), "software": {"name": "Motor-CAD", "version": binding.software_version},
        "source_type": adapter.source_type, "status": status, "model": model,
        "sources": sources, "artifacts": artifacts,
        "unconfirmed": {"model": model_issues, "missing_groups": missing_groups,
                        "binding": [*_binding_reasons(binding, binding, model_hash), *_source_reasons(binding)],
                        "fields": {key: item["reasons"] for key, item in targets.items()}},
        "fingerprints": _fingerprints(model_hash, asdict(binding), sources, normalized_artifact["sha256"]),
    }
    temporary = _store(root, ".manifest.tmp", _json(manifest))
    os.replace(root / temporary["ref"], root / "manifest.json")
    return manifest


def _read_inside(root: Path, name: str) -> bytes:
    path = root
    try:
        for part in PurePosixPath(name).parts:
            path = path / part
            info = path.lstat()
            if path.is_symlink() or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
                raise CollectionError("unsafe_artifact_ref")
        if not path.is_file():
            raise CollectionError("artifact_missing")
        return path.read_bytes()
    except OSError:
        raise CollectionError("artifact_missing") from None


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("重复 JSON 字段")
    return result


def _invalid_constant(_):
    raise ValueError("无效 JSON 常量")


def _load_object(payload, code):
    try:
        data = json.loads(payload, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    except (UnicodeError, ValueError, RecursionError):
        raise CollectionError(code) from None
    if not isinstance(data, dict):
        raise CollectionError(code)
    return data


def _check_consistency(manifest, report, normalized, payloads, document, model_hash):
    source_type = manifest["source_type"]
    binding = Binding(**manifest["binding"])
    sources = manifest["sources"]
    model = manifest["model"]
    mapping_version = manifest["mapping_version"]
    if (source_type not in _SOURCE_TYPES or not all(type(value) is str for value in asdict(binding).values())
            or manifest["software"] != {"name": "Motor-CAD", "version": binding.software_version}):
        raise CollectionError("invalid_manifest")
    if mapping_version == MAPPING_VERSION and manifest["collector_version"] == COLLECTOR_VERSION:
        for key in ("source_type", "binding", "model"):
            if _json(report.get(key)) != _json(manifest[key]):
                raise CollectionError("collection_report_mismatch")
    elif mapping_version == 1 and manifest["collector_version"] == "p35.1":
        # 首轮报告缺少来源类型；用能力形状区分适配器，API 子类由记录回验。
        capabilities = report["capabilities"]
        legacy_kind = ("offline" if "formats" in capabilities else
                       "synthetic" if "format" in capabilities else "api")
        if legacy_kind != ("api" if source_type.endswith("_api") else source_type):
            raise CollectionError("collection_report_mismatch")
    else:
        raise CollectionError("unsupported_mapping_version")
    if _json(report.get("sources")) != _json(sources):
        raise CollectionError("collection_report_mismatch")
    model_matches = model_hash is not None and model_hash == binding.model_sha256
    if sources and not model_matches:
        raise CollectionError("invalid_source_binding")
    rows = []
    for index, source in enumerate(sources, 1):
        group = source["group"]
        extension = source["ref"].rsplit(".", 1)[-1]
        if source["ref"] != f"results/{index:04d}-{group}.{extension}":
            raise CollectionError("invalid_source_binding")
        original_binding = Binding(**source["binding"])
        if not all(type(value) is str for value in asdict(original_binding).values()):
            raise CollectionError("invalid_source_binding")
        ref = {key: source[key] for key in ("group", "ref", "sha256")}
        capture = restore_capture(source_type, group, original_binding, payloads[source["ref"]], extension,
                                  source["encoding"], source["expected_sha256"], source["issues"])
        rebuilt_source, candidates = _project_capture(capture, ref, binding, model_hash, source_type)
        if _json(rebuilt_source) != _json(source):
            raise CollectionError("invalid_source_binding")
        rows.extend(candidates)
    targets, requests = _summarize_results(rows)
    groups, missing, status = _availability(sources)
    model_issues = report.get("model_issues")
    if model_matches:
        valid_model_issues = model_issues == []
    elif model_hash is not None:
        valid_model_issues = model_issues == ["model_hash_mismatch"]
    else:
        valid_model_issues = model_issues in (["model_unavailable"], ["file_not_found"],
                                             ["read_failed"], ["unsupported_encoding"])
    if (not valid_model_issues or manifest.get("status") != status or report.get("status") != status
            or report.get("groups") != groups or report.get("missing_groups") != missing
            or report.get("evidence_requests") != requests
            or manifest.get("unconfirmed") != {
                "model": model_issues, "missing_groups": missing,
                "binding": [*_binding_reasons(binding, binding, model_hash), *_source_reasons(binding)],
                "fields": {key: item["reasons"] for key, item in targets.items()},
            }):
        raise CollectionError("collection_report_mismatch")
    expected = {"mapping_version": mapping_version, "binding": asdict(binding),
                "configuration_preview": json.loads(preview_mapping(document).to_json()) if model_matches else None,
                "results": rows, "targets": targets, "evidence_requests": requests}
    if _json(normalized) != _json(expected):
        raise CollectionError("invalid_normalized")


def _verify(root, model_path):
    root = Path(root).resolve()
    try:
        manifest_payload = _read_inside(root, "manifest.json")
    except CollectionError as exc:
        if exc.code == "artifact_missing":
            raise CollectionError("manifest_missing") from None
        raise
    manifest = _load_object(manifest_payload, "invalid_manifest")
    if type(manifest.get("bundle_version")) is not int or manifest["bundle_version"] != BUNDLE_VERSION:
        raise CollectionError("unsupported_bundle_version")
    model, sources, artifacts, binding = (manifest.get(key) for key in ("model", "sources", "artifacts", "binding"))
    if not isinstance(model, dict) or not isinstance(binding, dict) or not all(
            isinstance(items, list) and all(isinstance(item, dict) for item in items)
            for items in (sources, artifacts)):
        raise CollectionError("invalid_manifest")

    fixed = {"normalized.json", "collection_report.json", "model/source.mot"}
    by_ref = {}
    payloads = {}
    for artifact in artifacts:
        ref, digest = artifact.get("ref"), artifact.get("sha256")
        if not isinstance(ref, str) or (ref not in fixed and not _RESULT_REF.fullmatch(ref)):
            raise CollectionError("unsafe_artifact_ref")
        if ref in by_ref or not isinstance(digest, str) or not _SHA.fullmatch(digest):
            raise CollectionError("invalid_manifest")
        payload = _read_inside(root, ref)
        if _digest(payload) != digest:
            raise CollectionError("artifact_hash_mismatch")
        by_ref[ref] = digest
        if ref != "model/source.mot":
            payloads[ref] = payload
    expected = {"normalized.json", "collection_report.json"}
    for source in sources:
        ref = source.get("ref")
        match = _RESULT_REF.fullmatch(ref) if isinstance(ref, str) else None
        if (not match or ref in expected or match[1] != source.get("group")
                or ref not in by_ref or by_ref[ref] != source.get("sha256")):
            raise CollectionError("invalid_manifest")
        expected.add(ref)

    model_hash = model.get("sha256")
    if model.get("expected_sha256") != binding.get("model_sha256"):
        raise CollectionError("invalid_manifest")
    document = None
    if model.get("storage") == "included":
        expected.add("model/source.mot")
        if (model.get("ref") != "model/source.mot" or by_ref.get("model/source.mot") != model_hash
                or model_hash is None or model_hash != binding.get("model_sha256")):
            raise CollectionError("model_hash_mismatch")
        document, _ = _read_model(root / "model/source.mot")
        if not document or document.file_sha256 != model_hash:
            raise CollectionError("model_hash_mismatch")
    elif model.get("storage") in ("external", "unavailable"):
        if not isinstance(model.get("ref"), str) or not _LABEL.fullmatch(model["ref"]):
            raise CollectionError("invalid_model_ref")
        if model_hash is not None:
            if not isinstance(model_hash, str) or not _SHA.fullmatch(model_hash):
                raise CollectionError("invalid_manifest")
            if model_path is None:
                raise CollectionError("model_binding_required")
            document, _ = _read_model(model_path)
            if not document or document.file_sha256 != model_hash:
                raise CollectionError("model_hash_mismatch")
        if (model.get("storage") == "external") != (model_hash is not None):
            raise CollectionError("invalid_manifest")
    else:
        raise CollectionError("invalid_manifest")
    if expected != by_ref.keys():
        raise CollectionError("invalid_manifest")
    fingerprints = _fingerprints(model_hash, binding, sources, by_ref["normalized.json"])
    if manifest.get("fingerprints") != fingerprints:
        raise CollectionError("invalid_manifest")
    normalized = _load_object(payloads["normalized.json"], "invalid_normalized")
    report = _load_object(payloads["collection_report.json"], "invalid_collection_report")
    try:
        _check_consistency(manifest, report, normalized, payloads, document, model_hash)
    except CollectionError:
        raise
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError):
        raise CollectionError("invalid_bundle_metadata") from None
    return manifest, normalized


def verify_bundle(root, *, model_path=None) -> dict:
    """核对发布清单、所有内部文件及受控模型引用的完整性。"""
    return _verify(root, model_path)[0]


def preview_bundle(root, *, model_path=None) -> dict:
    """读取已验哈希的映射预览及补件项，供人工核实。"""
    return _verify(root, model_path)[1]
