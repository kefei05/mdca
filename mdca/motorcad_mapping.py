"""Motor-CAD v1 本地映射预览。只列候选及人工确认，不构造审计案例。"""

from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, InvalidOperation
import json
from math import isfinite
import re
from typing import Iterable, Optional
from unicodedata import normalize

from .motorcad import MotDocument, MotRecord
from .schema import PALETTE_ENUMS


PREVIEW_VERSION = 1
MAPPING_VERSION = 1
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_INVALID_LITERALS = frozenset(("true", "false", "nan", "inf", "+inf", "-inf", "infinity",
                              "+infinity", "-infinity", "1.#ind"))
_PALETTE = ("current_basis", "end_winding", "load_case", "method", "convergence")
_COLLECTION_FIELDS = ("evidence_refs", "disambiguates", "palette")
_INVALID_COLLECTIONS = frozenset(f"invalid_{field}" for field in _COLLECTION_FIELDS)
_UNKNOWN_DECLARATIONS = frozenset((
    "unknown", "n/a", "na", "none", "null", "tbd", "unspecified", "unconfirmed", "notavailable", "notapplicable",
    "未知", "未确认", "待确认", "需实机确认", "待实机确认", "未提供", "不详", "不适用", "-", "--", "—",
))
_IRON_COMPONENTS = ("Stator_Iron_Loss_@Ref_Speed_[Back_Iron]", "Stator_Iron_Loss_@Ref_Speed_[Tooth]")


@dataclass(frozen=True)
class MappingConfirmation:
    """人工确认。证据为调用方可解析的本地引用，基于同一快照的声明行/字段行可用于消歧。"""

    file_sha256: str
    mapping_version: int
    target: str
    line_number: int
    key: str
    source_unit: str
    role: str
    operating_point: str
    basis: str
    physical_definition: str
    evidence_refs: tuple[str, ...]
    disambiguates: tuple[int, ...] = ()
    palette: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class MappingRule:
    target: str
    unit: str
    basis: str
    evidence_needed: str
    sources: tuple[tuple[str, str], ...] = ()
    references: tuple[tuple[str, str], ...] = ()
    schema_required: bool = False


def _sources(section: str, *keys: str) -> tuple[tuple[str, str], ...]:
    return tuple((section, key) for key in keys)


MAPPING_RULES = (
    MappingRule("params.n_rpm", "rpm", "shaft_speed", "核实轴、转速来源与运行点。",
                _sources("Miscellaneous", "ShaftSpeed", "Shaft_Speed"), _sources("Through_Vent", "Shaft_Speed")),
    MappingRule("params.I_rms", "A", "phase_rms", "核实相电流有效值、负载及额定点与运行点的对应关系。",
                _sources("Magnetics", "RMSCurrent") + _sources("BPM_Rating_Test", "Iph_[1pu]")),
    MappingRule("params.I_peak", "A", "phase_peak", "核实相电流峰值与负载。", _sources("Magnetics", "PeakCurrent")),
    MappingRule("params.U_bus", "V", "dc_bus", "提供直流母线定义与电压来源。", _sources("Magnetics", "DCBusVoltage")),
    MappingRule("params.N_coil", "turns", "turns_per_coil", "核实每线圈定义、并联路径和接法。",
                _sources("Magnetics", "MagTurnsConductor"), _sources("Magnetics", "ParallelPaths", "WindingConnection")),
    MappingRule("params.R_phase", "Ohm", "phase_resistance_at_reference_temperature", "核实相与线、绕组参考温度及额定点。",
                _sources("BPM_Rating_Test", "Rph_at_Tw")),
    MappingRule("params.T_out", "N.m", "shaft_output_torque", "核实额定工况及轴端与电磁转矩的区别。",
                _sources("BPM_Rating_Test", "Shaft_Torque_[1pu]")),
    MappingRule("params.Pcu", "W", "three_phase_total_copper_loss", "核实参考转速、温度、端部、交直流范围及三相总量。",
                _sources("Losses_At_RPM_Ref", "Stator_Copper_Loss_@Ref_Speed", "Armature_Copper_Loss_@Ref_Speed"),
                schema_required=True),
    MappingRule("params.Pfe", "W", "total_stator_iron_loss", "提供定子铁耗总量，并核实齿轭和涡流范围。",
                _sources("Losses_At_RPM_Ref", "Stator_Iron_Loss_@Ref_Speed", *_IRON_COMPONENTS), schema_required=True),
    MappingRule("params.Ta", "C", "thermal_ambient_boundary", "提供热网络环境边界及其定义。",
                _sources("Miscellaneous", "T_Ambient", "Ambient_Temperature"), schema_required=True),
    MappingRule("reported.Tw", "C", "steady_winding_temperature", "核实稳态绕组结果和平均或热点定义。",
                _sources("Magnetics", "StatorConductor_Temperature")),
    MappingRule("reported.Ts", "C", "steady_stator_temperature", "核实稳态定子结果、节点和平均或热点定义。",
                _sources("Magnetics", "StatorLam_Temperature")),
    MappingRule("reported.Tr", "C", "steady_rotor_temperature", "核实稳态结果、磁钢与转子节点及平均或热点定义。",
                _sources("Magnetics", "Magnet_Temperature")),
    MappingRule("limits.Tw_max", "C", "positive_winding_limit", "补充设计依据中的正数绕组限温。", schema_required=True),
    MappingRule("params.Tref", "C", "copper_reference_temperature", "补充铜耗基准温度及其依据。"),
    MappingRule("params.Peddy", "W", "eddy_current_loss", "补充分项损耗、口径和结果表。"),
    MappingRule("params.Rws", "K/W", "winding_stator_resistance", "补充绕组至定子热阻及模型或独立测量依据。"),
    MappingRule("params.Rsa", "K/W", "stator_ambient_resistance", "补充定子至环境热阻及模型或独立测量依据。"),
    MappingRule("params.alpha", "1/K", "copper_temperature_coefficient", "补充材料电阻温度系数及适用条件。"),
)
_RULE_BY_TARGET = {rule.target: rule for rule in MAPPING_RULES}
_SOURCE_UNITS = frozenset(rule.unit for rule in MAPPING_RULES) | {
    "mA", "mV", "kV", "kW", "mW", "K", "F", "°C", "℃", "Ω", "mΩ", "mOhm", "N·m", "mN.m", "rad/s", "Hz",
}

_REASONS = {
    "missing_source": "未找到规则内的来源。",
    "unknown_unit": "源单位需实机确认。",
    "unknown_role": "源角色需实机确认。",
    "unknown_basis": "物理定义与口径需实机确认。",
    "unknown_operating_point": "工况需实机确认。",
    "missing_evidence": "需要可回查的独立确认依据。",
    "unit_mismatch": "首版只接受同单位，异单位需复核。",
    "unusable_role": "当前来源角色不能用于该目标。",
    "not_converged": "声明结果未收敛，需补充有效结果。",
    "invalid_palette": "有非法或不支持的 palette 声明，请按确认引用回查并修正。",
    "invalid_evidence_refs": "证据引用须为字符串列表或元组，请按确认问题指针回查。",
    "invalid_disambiguates": "消歧行号须为正整数列表或元组，请按确认问题指针回查。",
    "component_only": "该行是待核对的铁耗分项，需另取总量依据。",
    "ambiguous_source": "需要结合第几次分区声明及候选行消歧。",
    "isolated_source": "该行无可靠分区归属，需核实原件。",
    "case_collision": "有仅大小写不同的来源，仍按精确键匹配。",
    "invalid_value": "原值不能表示有效的有限数值。",
    "restricted_value": "原文仅在源文件授权范围内通过行号查看。",
    "source_conflict": "同目标的声明或可比数值冲突。",
    "operating_point_conflict": "当前预览中有明确不相容的工况。",
    "load_case_conflict": "同一运行点有互相矛盾的负载声明。",
    "stale_confirmation": "确认记录的快照哈希或映射版本已失效。",
    "invalid_confirmation": "确认记录无法绑定当前目标的准确来源或有效消歧行。",
}


@dataclass(frozen=True)
class SourcePointer:
    file_sha256: str
    section: Optional[str]
    section_line_number: Optional[int]
    key: str
    line_number: int


@dataclass(frozen=True)
class ConfirmationEvidence:
    confirmation_index: int
    source_unit: Optional[str]
    role: str
    operating_point: Optional[str]
    basis: Optional[str]
    physical_definition_ref: Optional[str]
    evidence_refs: tuple[str, ...]
    disambiguates: tuple[int, ...]
    palette: tuple[tuple[str, str], ...]
    invalid_palette_refs: tuple[str, ...] = ()
    confirmation_indices: tuple[int, ...] = ()
    physical_definition_refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class MappingCandidate:
    source: SourcePointer
    raw_value: Optional[str]
    value_restricted: bool
    role: str
    source_unit: Optional[str]
    operating_point: Optional[str]
    basis: Optional[str]
    evidence_refs: tuple[str, ...]
    confirmations: tuple[ConfirmationEvidence, ...]
    reason_codes: tuple[str, ...]


@dataclass(frozen=True)
class SelectedValue:
    source: SourcePointer
    raw_value: str
    value: float
    unit: str
    conversion: str
    evidence: ConfirmationEvidence


@dataclass(frozen=True)
class MappingTarget:
    target: str
    unit: str
    required_basis: str
    schema_required: bool
    status: str
    candidates: tuple[MappingCandidate, ...]
    references: tuple[MappingCandidate, ...]
    selected: Optional[SelectedValue]
    reason_codes: tuple[str, ...]
    missing_evidence: tuple[str, ...]


@dataclass(frozen=True)
class DiagnosticReference:
    code: str
    status: str
    line_number: Optional[int]
    related_line_number: Optional[int]


@dataclass(frozen=True)
class ConfirmationIssue:
    confirmation_index: int
    target: Optional[str]
    code: str
    field: Optional[str] = None
    item_index: Optional[int] = None


@dataclass(frozen=True)
class EvidenceRequest:
    target: str
    status: str
    schema_required: bool
    reason_codes: tuple[str, ...]
    missing_evidence: tuple[str, ...]


@dataclass(frozen=True)
class MappingPreview:
    preview_version: int
    mapping_version: int
    file_sha256: str
    targets: tuple[MappingTarget, ...]
    diagnostics: tuple[DiagnosticReference, ...]
    confirmation_issues: tuple[ConfirmationIssue, ...]
    evidence_requests: tuple[EvidenceRequest, ...]

    def to_json(self, *, indent: Optional[int] = None) -> str:
        """导出受限的本地预览。来源指针可用于有权限的原文反查。"""
        return json.dumps(asdict(self), ensure_ascii=False, indent=indent, allow_nan=False)


def _reference(record: MotRecord) -> SourcePointer:
    return SourcePointer(record.file_sha256, record.section, record.section_line_number, record.key, record.line_number)


def _raw_and_number(raw_value: str) -> tuple[Optional[str], Optional[Decimal]]:
    """只投影工程数值及已知无效字面量，其他原文仅能按来源指针反查。"""
    stripped = raw_value.strip(" \t")
    if not stripped or stripped.lower() in _INVALID_LITERALS:
        return raw_value, None
    if not _NUMBER.fullmatch(stripped):
        return None, None
    try:
        number = Decimal(stripped)
        approximate = float(number)
    except (InvalidOperation, OverflowError, ValueError):
        return raw_value, None
    if not isfinite(approximate) or (approximate == 0 and not number.is_zero()):
        return raw_value, None
    return raw_value, number


def _has_declared_value(value: str) -> bool:
    if not isinstance(value, str):
        return False
    normalized = "".join(normalize("NFKC", value).casefold().split()).rstrip(".。")
    return bool(normalized) and normalized not in _UNKNOWN_DECLARATIONS


def _candidate(record: MotRecord, claims: tuple[ConfirmationEvidence, ...],
               raw: Optional[str], reasons: tuple[str, ...]) -> MappingCandidate:
    # 多项声明独立保留。候选摘要仅在各条声明的属性一致时显示该属性。
    def common(attribute: str, default=None):
        values = {getattr(claim, attribute) for claim in claims}
        return next(iter(values)) if len(values) == 1 else default

    return MappingCandidate(_reference(record), raw, raw is None, common("role", "unknown"),
                            common("source_unit"), common("operating_point"), common("basis"),
                            tuple(dict.fromkeys(ref for claim in claims for ref in claim.evidence_refs)),
                            claims, reasons)


def _palette_evidence(
    palette: tuple[tuple[str, str], ...], index: int,
) -> tuple[tuple[tuple[str, str], ...], tuple[str, ...]]:
    prefix = f"confirmation/{index}/palette"
    valid = set()
    invalid = []
    for position, (key, value) in enumerate(palette, 1):
        if key in _PALETTE and value in PALETTE_ENUMS[key]:
            valid.add((key, value))
        else:
            invalid.append(f"{prefix}/{position}")
    return tuple(sorted(valid)), tuple(invalid)


def _collection_problems(claim: MappingConfirmation) -> Iterable[tuple[str, Optional[int]]]:
    for field in _COLLECTION_FIELDS:
        collection = getattr(claim, field)
        if not isinstance(collection, (list, tuple)):
            yield field, None
            continue
        for position, item in enumerate(collection, 1):
            if field == "evidence_refs":
                valid = isinstance(item, str)
            elif field == "disambiguates":
                valid = type(item) is int and item > 0
            else:
                valid = isinstance(item, (tuple, list)) and len(item) == 2 and all(isinstance(part, str) for part in item)
            if not valid:
                yield field, position


def _confirmation_evidence(claim: MappingConfirmation, rule: MappingRule, index: int,
                           points: dict[str, str]) -> ConfirmationEvidence:
    point = points.get(claim.operating_point) if _has_declared_value(claim.operating_point) else None
    role = claim.role if claim.role in ("input", "saved_result", "cache") else "unknown"
    palette, invalid_palette_refs = _palette_evidence(claim.palette, index)
    unit = claim.source_unit
    definition_ref = f"confirmation/{index}/physical_definition" if _has_declared_value(claim.physical_definition) else None
    return ConfirmationEvidence(
        index, unit if isinstance(unit, str) and unit in _SOURCE_UNITS else None, role, point,
        rule.basis if claim.basis == rule.basis else None,
        definition_ref,
        tuple(f"confirmation/{index}/evidence_refs/{position}"
              for position, reference in enumerate(claim.evidence_refs, 1) if _has_declared_value(reference)),
        tuple(sorted(set(claim.disambiguates))),
        palette, invalid_palette_refs, (index,), (definition_ref,) if definition_ref else (),
    )


def _claim_reasons(rule: MappingRule, evidence: ConfirmationEvidence) -> list[str]:
    reasons = []
    if evidence.source_unit is None:
        reasons.append("unknown_unit")
    elif evidence.source_unit != rule.unit:
        reasons.append("unit_mismatch")
    if evidence.role == "unknown":
        reasons.append("unknown_role")
    elif evidence.role == "cache" or (rule.target.startswith("reported.") and evidence.role != "saved_result"):
        reasons.append("unusable_role")
    if not evidence.basis or not evidence.physical_definition_ref:
        reasons.append("unknown_basis")
    if not evidence.operating_point:
        reasons.append("unknown_operating_point")
    if not evidence.evidence_refs:
        reasons.append("missing_evidence")
    if evidence.invalid_palette_refs:
        reasons.append("invalid_palette")
    current_basis = {"params.I_rms": "rms", "params.I_peak": "peak"}.get(rule.target)
    if current_basis and any(key == "current_basis" and value != current_basis for key, value in evidence.palette):
        reasons.append("source_conflict")
    if len({key for key, _ in evidence.palette}) < len(evidence.palette):
        reasons.append("source_conflict")
    if ("convergence", "not_converged") in evidence.palette and evidence.role == "saved_result":
        reasons.append("not_converged")
    return reasons


def _conflicts(entries: list[tuple[MappingConfirmation, ConfirmationEvidence, Optional[Decimal]]]) -> set[str]:
    reasons: set[str] = set()
    if len({ev.operating_point for _, ev, _ in entries if ev.operating_point}) > 1:
        reasons.add("operating_point_conflict")
    declarations: dict[tuple[int, str], set[str]] = defaultdict(set)
    comparable: dict[tuple[str, str, str], set[Decimal]] = defaultdict(set)
    for claim, evidence, number in entries:
        for attr in ("source_unit", "role", "operating_point", "basis", "physical_definition"):
            value = getattr(claim, attr)
            if _has_declared_value(value) and (attr != "role" or evidence.role != "unknown"):
                declarations[claim.line_number, attr].add(value)
        for key, value in evidence.palette:
            declarations[claim.line_number, key].add(value)
        if (evidence.source_unit and evidence.operating_point and evidence.basis and evidence.evidence_refs
                and evidence.physical_definition_ref and evidence.role in ("saved_result", "input") and number is not None):
            comparable[evidence.source_unit, evidence.operating_point, claim.physical_definition].add(number)
    if any(len(values) > 1 for values in declarations.values()) or any(len(v) > 1 for v in comparable.values()):
        reasons.add("source_conflict")
    return reasons


def _finish(rule: MappingRule, candidates: tuple[MappingCandidate, ...], references: tuple[MappingCandidate, ...],
            status: str, selected: Optional[SelectedValue], codes: Iterable[str]) -> MappingTarget:
    reason_codes = tuple(dict.fromkeys(codes))
    missing = () if status == "confirmed" else (rule.evidence_needed, *(_REASONS[code] for code in reason_codes))
    return MappingTarget(rule.target, rule.unit, rule.basis, rule.schema_required, status, candidates,
                         references, selected, reason_codes, missing)


def _merge_evidence(proofs: list[ConfirmationEvidence]) -> Optional[ConfirmationEvidence]:
    """合并同一行独立通过门控的确认，单数指针仅作为兼容回查入口。"""
    if not proofs:
        return None
    identity = {(p.source_unit, p.role, p.operating_point, p.basis) for p in proofs}
    palette = tuple(sorted({item for proof in proofs for item in proof.palette}))
    if len(identity) != 1 or len({key for key, _ in palette}) != len(palette):
        return None
    ordered = sorted(proofs, key=lambda proof: proof.confirmation_index)
    return replace(ordered[0], palette=palette,
                   evidence_refs=tuple(ref for proof in ordered for ref in proof.evidence_refs),
                   disambiguates=tuple(sorted({line for proof in ordered for line in proof.disambiguates})),
                   confirmation_indices=tuple(proof.confirmation_index for proof in ordered),
                   physical_definition_refs=tuple(ref for proof in ordered for ref in proof.physical_definition_refs))


def _preview_target(rule: MappingRule, records: tuple[MotRecord, ...], references: tuple[MappingCandidate, ...],
                    claims: dict[int, list[tuple[MappingConfirmation, ConfirmationEvidence]]],
                    headers: dict[str, set[int]], initial_codes: list[str]) -> MappingTarget:
    candidates = []
    choices = []
    comparisons = []
    codes = list(initial_codes)
    represented_sections = {record.section for record in records if record.section is not None}
    repeated_headers = {line for section in represented_sections if len(headers[section]) > 1
                        for line in headers[section]}
    source_lines = {record.line_number for record in records}
    default_reasons = ("unknown_unit", "unknown_role", "unknown_basis", "unknown_operating_point", "missing_evidence")
    for record in records:
        raw, number = _raw_and_number(record.raw_value)
        base = []
        if raw is None:
            base.append("restricted_value")
        if number is None:
            base.append("invalid_value")
        if record.section is None:
            base.append("isolated_source")
        if rule.target == "params.Pfe" and record.key in _IRON_COMPONENTS:
            base.append("component_only")
        entries = claims.get(record.line_number, ())
        reasons = list(base)
        if not entries:
            reasons.extend(default_reasons)
        unresolved = (source_lines | repeated_headers) - {record.line_number, record.section_line_number}
        not_converged = any(("convergence", "not_converged") in proof.palette and proof.role == "saved_result"
                            for _, proof in entries)
        eligible = []
        claim_codes = set()
        for claim, proof in entries:
            checks = _claim_reasons(rule, proof)
            comparable = "component_only" not in base and "unusable_role" not in checks and not not_converged
            comparisons.append((claim, proof, number if comparable else None))
            if not unresolved.issubset(proof.disambiguates):
                checks.append("ambiguous_source")
            if not base and not checks and not not_converged:
                eligible.append(proof)
            claim_codes.update(checks)
        reasons.extend(sorted(claim_codes))
        merged = _merge_evidence(eligible)
        if merged is not None:
            choices.append(SelectedValue(_reference(record), raw, float(number), rule.unit, "identity", merged))
        elif eligible:
            reasons.append("ambiguous_source")
        if not entries and unresolved:
            reasons.append("ambiguous_source")
        codes.extend(reasons)
        candidates.append(_candidate(record, tuple(proof for _, proof in entries), raw, tuple(dict.fromkeys(reasons))))

    conflicts = _conflicts(comparisons)
    if "source_conflict" in codes:
        conflicts.add("source_conflict")
    if conflicts:
        return _finish(rule, tuple(candidates), references, "conflict", None, (*sorted(conflicts), *codes))
    if not records:
        return _finish(rule, (), references, "missing", None, ("missing_source", *codes))
    if len(choices) == 1 and not _INVALID_COLLECTIONS.intersection(codes):
        chosen, = choices
        return _finish(rule, tuple(candidates), references, "confirmed", chosen, initial_codes)
    if len(choices) > 1:
        codes.append("ambiguous_source")
    return _finish(rule, tuple(candidates), references, "pending", None, codes)


def _check_operating_points(targets: list[MappingTarget]) -> list[MappingTarget]:
    """按已绑定确认的显式负载声明识别冲突，保留原有跨工况门控。"""
    load_cases: dict[str, set[str]] = defaultdict(set)
    declared_points: dict[str, set[str]] = defaultdict(set)
    for target in targets:
        for candidate in target.candidates:
            for evidence in candidate.confirmations:
                for key, value in evidence.palette:
                    if key == "load_case" and evidence.operating_point is not None:
                        load_cases[evidence.operating_point].add(value)
                        declared_points[target.target].add(evidence.operating_point)

    conflicting_points = {point for point, cases in load_cases.items() if len(cases) > 1}
    selected_points = {target.selected.evidence.operating_point for target in targets if target.selected}
    checked = []
    for target in targets:
        codes = []
        affected = bool(conflicting_points & declared_points[target.target])
        if target.selected:
            affected |= target.selected.evidence.operating_point in conflicting_points
            if len(selected_points) > 1:
                codes.append("operating_point_conflict")
        if affected:
            codes.append("load_case_conflict")
        checked.append(_finish(_RULE_BY_TARGET[target.target], target.candidates, target.references,
                               "conflict", None, (*codes, *target.reason_codes)) if codes else target)
    return checked


def preview_mapping(document: MotDocument, confirmations: Iterable[MappingConfirmation] = ()) -> MappingPreview:
    """以一份 P3.1 快照校验确认声明的结构和完整性，证据真实性由人工复核。

    确认与证据指针使用从 1 开始的输入序号。
    """
    by_name: dict[tuple[Optional[str], str], list[MotRecord]] = defaultdict(list)
    by_casefold: dict[tuple[str, str], list[MotRecord]] = defaultdict(list)
    headers: dict[str, set[int]] = defaultdict(set)
    for header in document.sections:
        headers[header.section].add(header.line_number)
    for record in document.records:
        by_name[record.section, record.key].append(record)
        if record.section is not None:
            by_casefold[record.section.casefold(), record.key.casefold()].append(record)

    sources = {}
    allowed_lines = {}
    for rule in MAPPING_RULES:
        matches = {item.line_number: item for section, key in rule.sources
                   for item in (*by_name[section, key], *by_name[None, key])}
        sources[rule.target] = matches
        allowed_lines[rule.target] = matches.keys() | {line for section, _ in rule.sources for line in headers[section]}

    issues = []
    issue_codes: dict[str, list[str]] = defaultdict(list)
    claims = defaultdict(lambda: defaultdict(list))
    bound = []
    for index, claim in enumerate(confirmations, 1):
        if not isinstance(claim, MappingConfirmation):
            issues.append(ConfirmationIssue(index, None, "invalid_confirmation"))
            continue
        rule = _RULE_BY_TARGET.get(claim.target) if isinstance(claim.target, str) else None
        code = None
        if (claim.file_sha256 != document.file_sha256 or type(claim.mapping_version) is not int
                or claim.mapping_version != MAPPING_VERSION):
            code = "stale_confirmation"
        elif rule is None:
            code = "invalid_confirmation"
        else:
            record = sources[rule.target].get(claim.line_number) if type(claim.line_number) is int else None
            if record is None or record.key != claim.key or record.section is None:
                code = "invalid_confirmation"
            else:
                problems = tuple(_collection_problems(claim))
                for field, position in problems:
                    problem_code = f"invalid_{field}"
                    issues.append(ConfirmationIssue(index, rule.target, problem_code, field, position))
                    issue_codes[rule.target].append(problem_code)
                if problems:
                    continue
                if any(line not in allowed_lines[rule.target] for line in claim.disambiguates):
                    code = "invalid_confirmation"
                else:
                    bound.append((index, claim, rule))
        if code:
            issues.append(ConfirmationIssue(index, rule.target if rule else None, code))
            if rule:
                issue_codes[rule.target].append(code)

    point_names = sorted({claim.operating_point for _, claim, _ in bound if _has_declared_value(claim.operating_point)})
    points = {point: f"op-{index}" for index, point in enumerate(point_names, 1)}
    for index, claim, rule in bound:
        evidence = _confirmation_evidence(claim, rule, index, points)
        claims[rule.target][claim.line_number].append((claim, evidence))

    targets = []
    for rule in MAPPING_RULES:
        reference_rows = {record.line_number: (record, ()) for key in rule.references for record in by_name[key]}
        codes = sorted(set(issue_codes[rule.target]))
        for section, key in rule.sources:
            for record in by_casefold[section.casefold(), key.casefold()]:
                if (record.section, record.key) not in rule.sources:
                    reference_rows[record.line_number] = (record, ("case_collision",))
                    codes.append("case_collision")
        references = tuple(_candidate(record, (), _raw_and_number(record.raw_value)[0], reasons)
                           for _, (record, reasons) in sorted(reference_rows.items()))
        records = tuple(record for _, record in sorted(sources[rule.target].items()))
        targets.append(_preview_target(rule, records, references, claims[rule.target], headers, codes))

    targets = _check_operating_points(targets)
    diagnostics = tuple(DiagnosticReference(item.code, item.status, item.line_number, item.related_line_number)
                        for item in document.diagnostics)
    evidence_requests = tuple(EvidenceRequest(t.target, t.status, t.schema_required, t.reason_codes, t.missing_evidence)
                              for t in targets if t.status != "confirmed")
    return MappingPreview(PREVIEW_VERSION, MAPPING_VERSION, document.file_sha256, tuple(targets), diagnostics,
                          tuple(issues), evidence_requests)
