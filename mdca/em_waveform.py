"""只读核算已导出的转矩序列，输出按声明角域取得的旁证。"""
from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
from fractions import Fraction
from hashlib import sha256
from hmac import compare_digest
import json
from math import atan2, cos, degrees, fsum, hypot, isfinite, lcm, sin, sqrt, tau
import re
from sys import float_info

from .em_compare import _decimal_text
from .em_evidence import valid_public_evidence_id


_MAX_BYTES = 2 * 1024 * 1024
_MAX_POINTS = 65_537
_MAX_OFFSET_STRIDE = 64
_MAX_COUNT = 1_000_000
_MAX_ANGLE_DEG = 10**9
_MIN_SPAN_DEG = Decimal("1e-9")
_MAX_TORQUE_NM = 10**12
_MAX_RPM = 10**9
_MAX_NUMERIC_TOKEN = 48
# 容纳被接纳数值的精确和、差及角网格运算，独立于调用方的十进制设置。
_CONTEXT = Context(prec=320, rounding=ROUND_HALF_EVEN, Emin=-999, Emax=999, capitals=1, clamp=0,
                   flags=[], traps=[InvalidOperation, DivisionByZero, Overflow])
_GRID_RELATIVE_ROUNDOFF = Decimal("1e-9")
_PHASE_RELATIVE_ROUNDOFF = 32 * float_info.epsilon
_DIGEST = re.compile(r"[0-9a-fA-F]{64}")
_QUANTITIES = ("TorqueVW", "CoggingTorqueVW")
_AXES = ("mechanical_deg", "electrical_deg")
_FIELDS = {"quantity", "torque_unit", "angle_axis", "span_deg", "endpoint_included", "rpm", "slots", "poles",
           "evidence_id", "run_id", "same_run_confirmed", "basis_confirmed"}


class WaveformEvidenceError(ValueError):
    """只携带固定的公开短码，不回显申报、文件引用或原始序列。"""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _bind_bytes(raw, expected_sha256):
    if not isinstance(raw, bytes):
        raise WaveformEvidenceError("expected_waveform_bytes")
    if len(raw) > _MAX_BYTES:
        raise WaveformEvidenceError("waveform_size_limit")
    if not isinstance(expected_sha256, str) or not _DIGEST.fullmatch(expected_sha256):
        raise WaveformEvidenceError("invalid_waveform_sha256")
    digest = sha256(raw).hexdigest()
    if not compare_digest(digest, expected_sha256.lower()):
        raise WaveformEvidenceError("waveform_sha256_mismatch")
    return digest


def _declaration_number(value, lower, upper, code):
    if type(value) not in (int, float) or not 0 <= value <= upper:
        raise WaveformEvidenceError(code)
    number = Decimal(str(value))
    if number < lower or number and number.adjusted() < -240:
        raise WaveformEvidenceError(code)
    return number


def _declarations(value):
    if not isinstance(value, dict) or value.keys() != _FIELDS:
        raise WaveformEvidenceError("invalid_waveform_declaration")
    if value["quantity"] not in _QUANTITIES or value["torque_unit"] != "N·m":
        raise WaveformEvidenceError("unsupported_waveform_quantity_or_unit")
    if value["angle_axis"] not in _AXES or type(value["endpoint_included"]) is not bool:
        raise WaveformEvidenceError("invalid_waveform_angle_declaration")
    if value["basis_confirmed"] is not True or value["same_run_confirmed"] is not True:
        raise WaveformEvidenceError("waveform_source_or_basis_unconfirmed")
    for key in ("evidence_id", "run_id"):
        label = value[key]
        if not valid_public_evidence_id(label):
            raise WaveformEvidenceError("invalid_public_waveform_reference")
    for key in ("slots", "poles"):
        count = value[key]
        if type(count) is not int or not 1 <= count <= _MAX_COUNT:
            raise WaveformEvidenceError("invalid_waveform_slot_or_pole_count")
    if value["poles"] % 2:
        raise WaveformEvidenceError("invalid_waveform_slot_or_pole_count")
    span = _declaration_number(value["span_deg"], _MIN_SPAN_DEG, _MAX_ANGLE_DEG, "invalid_waveform_span")
    rpm = _declaration_number(value["rpm"], 0, _MAX_RPM, "invalid_waveform_rpm")
    return span, rpm


def _sample_number(token):
    if len(token) > _MAX_NUMERIC_TOKEN:
        raise WaveformEvidenceError("waveform_number_limit")
    try:
        number = Decimal(token)
    except InvalidOperation:
        raise WaveformEvidenceError("invalid_waveform_number") from None
    if not number.is_finite():
        raise WaveformEvidenceError("invalid_waveform_number")
    if not number:
        return Decimal(0)
    if not -240 <= number.adjusted() <= 12:
        raise WaveformEvidenceError("waveform_number_limit")
    return number


def _read_samples(raw, endpoint_included):
    # 先约束有效形状所需的最大分隔符数量，再由 JSON 解码器核对结构。
    if raw.count(b",") > 2 * _MAX_POINTS - 1:
        raise WaveformEvidenceError("waveform_point_limit")
    try:
        columns = json.loads(raw.decode("utf-8-sig"), parse_float=_sample_number, parse_int=_sample_number,
                             parse_constant=_sample_number)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise WaveformEvidenceError("invalid_waveform_json") from None
    if not isinstance(columns, list) or len(columns) != 2 or any(not isinstance(c, list) for c in columns):
        raise WaveformEvidenceError("expected_angle_and_torque_columns")
    angles, torque = columns
    count = len(angles)
    if count != len(torque) or count - endpoint_included < 2:
        raise WaveformEvidenceError("invalid_waveform_point_count")
    if count > _MAX_POINTS:
        raise WaveformEvidenceError("waveform_point_limit")
    for values, maximum in ((angles, _MAX_ANGLE_DEG), (torque, _MAX_TORQUE_NM)):
        if any(not isinstance(value, Decimal) for value in values):
            raise WaveformEvidenceError("invalid_waveform_number")
        if any(value.copy_abs() > maximum for value in values):
            raise WaveformEvidenceError("waveform_number_limit")
    return angles, torque


def _sampling_grid(angles, span, endpoint_included):
    intervals = len(angles) - endpoint_included
    direction = 1 if angles[-1] > angles[0] else -1
    step = span / intervals
    tolerance = step * _GRID_RELATIVE_ROUNDOFF
    worst = max((direction * (value - angles[0]) - i * step).copy_abs() for i, value in enumerate(angles))
    if worst > tolerance:
        raise WaveformEvidenceError("waveform_grid_not_uniform_or_span_mismatch")
    return {"input_points": len(angles), "half_open_points": intervals,
            "axis_direction": "increasing" if direction == 1 else "decreasing",
            "first_angle_deg": float(angles[0]), "last_angle_deg": float(angles[-1]),
            "step_deg": float(direction * step), "grid_abs_tolerance_deg": float(tolerance),
            "grid_max_abs_deviation_deg": float(worst)}


def _peak_to_peak(values):
    return max(values) - min(values)


def _metrics(full, half_open, quantity):
    full_range = _peak_to_peak(full)
    mean = sum(half_open) / len(half_open)
    centered = [float(value - mean) for value in half_open]
    percentage = None
    reason = None
    if quantity != "TorqueVW":
        reason = "not_loaded_torque"
    elif mean <= 0:
        reason = "nonpositive_mean"
    else:
        percentage = float(100 * full_range / mean)
        if not isfinite(percentage):
            percentage, reason = None, "percentage_projection_unavailable"
    return {
        "full_peak_to_peak_Nm": float(full_range),
        "half_open_peak_to_peak_Nm": float(_peak_to_peak(half_open)),
        "half_open_mean_Nm": float(mean),
        "half_open_ac_rms_Nm": hypot(*centered) / sqrt(len(centered)),
        "full_peak_to_peak_over_half_open_mean_pct": percentage,
        "percentage_unavailable_reason": reason,
    }, centered


def _coefficient(centered, bin_index, scale):
    count = len(centered)
    # 相位以首样点为零，按序列顺序投影到未开窗的单边余弦谱。
    real = fsum(value * cos(tau * ((i * bin_index) % count) / count) for i, value in enumerate(centered))
    imaginary = -fsum(value * sin(tau * ((i * bin_index) % count) / count) for i, value in enumerate(centered))
    peak = 2 * hypot(real, imaginary) / count
    if peak == 0:
        return peak, None, "zero_amplitude"
    if peak <= scale * _PHASE_RELATIVE_ROUNDOFF:
        return peak, None, "phase_at_numerical_resolution"
    return peak, (degrees(atan2(imaginary, real)) + 180) % 360 - 180, None


def _orders(centered, base_order, mechanical_span, rpm):
    scale = max(map(abs, centered))
    rows = []
    for multiple in (1, 2, 3):
        order = base_order * multiple
        requested_bin = order * mechanical_span / 360
        index = requested_bin.numerator if requested_bin.denominator == 1 else None
        reason = None
        peak = phase = phase_reason = None
        if index is None:
            reason = "non_integral_dft_bin"
        elif index * 2 >= len(centered):
            reason = "at_or_above_nyquist"
        else:
            peak, phase, phase_reason = _coefficient(centered, index, scale)
        rows.append({"multiple": multiple, "mechanical_order": order,
                     "frequency_Hz": float(order * rpm / 60),
                     "requested_bin_exact": str(requested_bin), "dft_bin": index,
                     "one_sided_peak_Nm": peak, "start_cosine_phase_deg": phase,
                     "unavailable_reason": reason, "phase_unavailable_reason": phase_reason})
    return rows


def _load_waveform(raw, expected_sha256, declaration):
    digest = _bind_bytes(raw, expected_sha256)
    with localcontext(_CONTEXT):
        span, rpm = _declarations(declaration)
        endpoint = declaration["endpoint_included"]
        angles, full = _read_samples(raw, endpoint)
        sampling = _sampling_grid(angles, span, endpoint)
    return digest, span, rpm, angles, full, sampling


def _mechanical_span(span, declaration):
    angle_scale = declaration["poles"] // 2 if declaration["angle_axis"] == "electrical_deg" else 1
    return Fraction(span) / angle_scale


def audit_em_waveform(raw: bytes, expected_sha256: str, declaration: dict) -> dict:
    """绑定 UTF-8 两列原始 JSON 与显式声明，返回角域摘要与指定阶次。

    角跨度按声明角轴给出，转速是非负的机械速度。首尾差为末端减起点。
    角网格容差只用于表示精度；DFT 的整 bin 条件按声明跨度精确判断。
    """
    digest, span, rpm, _, full, sampling = _load_waveform(raw, expected_sha256, declaration)
    endpoint = declaration["endpoint_included"]
    half_open = full[:-1] if endpoint else full
    mechanical_span = _mechanical_span(span, declaration)
    base_order = lcm(declaration["slots"], declaration["poles"])
    with localcontext(_CONTEXT):
        sampling["mechanical_span_deg_exact"] = str(mechanical_span)
        metrics, centered = _metrics(full, half_open, declaration["quantity"])
        end_difference = float(full[-1] - full[0]) if endpoint else None
    return {
        "version": 1, "sha256": digest, "declaration": dict(declaration),
        "sampling": sampling, "endpoint_last_minus_first_Nm": end_difference, "metrics": metrics,
        "orders": _orders(centered, base_order, mechanical_span, Fraction(rpm)),
        "scope": {"spectrum": "selected_bins_rectangular_window", "phase_reference": "first_sample",
                  "frequency_reference": "declared_mechanical_rpm",
                  "periodicity_independently_confirmed": False, "spectral_leakage_possible": True,
                  "shared_angle_zero_confirmed": False, "software_MsVw_substituted": False},
    }

def _sampling_side(side):
    if not isinstance(side, dict) or side.keys() != {"raw", "sha256", "declaration"}:
        raise WaveformEvidenceError("invalid_sampling_side")
    return _load_waveform(side["raw"], side["sha256"], side["declaration"])


def _sampling_binding(binding, coarse_digest, fine_digest):
    confirmations = ("same_design", "same_operating_point", "same_mesh", "same_angle_reference")
    digests = ("coarse_sha256", "fine_sha256")
    if (not isinstance(binding, dict) or binding.keys() != {*confirmations, *digests, "evidence_ref"}
            or not valid_public_evidence_id(binding["evidence_ref"])
            or any(not isinstance(binding[key], str) or not _DIGEST.fullmatch(binding[key]) for key in digests)):
        raise WaveformEvidenceError("invalid_sampling_binding")
    if not (compare_digest(binding["coarse_sha256"].lower(), coarse_digest)
            and compare_digest(binding["fine_sha256"].lower(), fine_digest)):
        raise WaveformEvidenceError("sampling_binding_mismatch")
    if any(binding[key] is not True for key in confirmations):
        raise WaveformEvidenceError("sampling_context_unconfirmed")
    return {**binding, "coarse_sha256": coarse_digest, "fine_sha256": fine_digest}


def _sampling_metrics(coarse, fine, common):
    with localcontext(_CONTEXT):
        coarse_range = _peak_to_peak(coarse)
        common_range = _peak_to_peak(common)
        fine_range = _peak_to_peak(fine)
        values = {
            "coarse_full_peak_to_peak": coarse_range,
            "fine_common_peak_to_peak": common_range,
            "fine_full_peak_to_peak": fine_range,
            "common_angle_change": common_range - coarse_range,
            "added_angle_increment": fine_range - common_range,
            "total_change": fine_range - coarse_range,
            "common_angle_max_abs_point_difference": max((after - before).copy_abs()
                                                        for before, after in zip(coarse, common)),
        }
    return {**{key: float(value) for key, value in values.items()},
            "exact": {key: _decimal_text(value) for key, value in values.items()}}


def compare_em_sampling(coarse: dict, fine: dict, binding: dict) -> dict:
    """按已绑定的原始角度对照粗细采样，并分别记录同角变化与新角增量。

    每侧沿用单条波形声明，新增绑定需明确确认设计、工况、网格及角度参照。
    SHA-256 绑定两侧原始波形字节；来源编号及工况等均为申报。
    两侧都包含端点时，共同角和全段统计都包含端点。差额先按十进制算，
    输出浮点值与 exact 文本。适用范围是这两个导出序列的同一声明角域。
    """
    coarse_sha, coarse_span, coarse_rpm, coarse_angles, coarse_torque, coarse_sampling = _sampling_side(coarse)
    fine_sha, fine_span, fine_rpm, fine_angles, fine_torque, fine_sampling = _sampling_side(fine)
    bound = _sampling_binding(binding, coarse_sha, fine_sha)
    evidence_ref = bound["evidence_ref"]

    before, after = coarse["declaration"], fine["declaration"]
    identifiers = ("run_id", "evidence_id")
    if (coarse_sha == fine_sha or any(before[key] == after[key] for key in identifiers)
            or any(evidence_ref == source[key] for source in (before, after) for key in identifiers)):
        raise WaveformEvidenceError("sampling_identity_reused")

    basis_fields = ("quantity", "torque_unit", "angle_axis", "endpoint_included", "slots", "poles")
    if ((coarse_span, coarse_rpm) != (fine_span, fine_rpm)
            or coarse_sampling["axis_direction"] != fine_sampling["axis_direction"]
            or any(before[key] != after[key] for key in basis_fields)):
        raise WaveformEvidenceError("sampling_declarations_mismatch")

    step_ratio, remainder = divmod(fine_sampling["half_open_points"], coarse_sampling["half_open_points"])
    if remainder or step_ratio <= 1:
        raise WaveformEvidenceError("sampling_grid_not_nested")
    # 单条波形的网格容差与跨导出共同角的逐点相等是两项独立条件。
    if coarse_angles != fine_angles[::step_ratio]:
        raise WaveformEvidenceError("sampling_angles_mismatch")

    return {
        "version": 1,
        "coarse": {"sha256": coarse_sha, "sampling": coarse_sampling, "declaration": dict(before),
                   **{key: before[key] for key in identifiers}},
        "fine": {"sha256": fine_sha, "sampling": fine_sampling, "declaration": dict(after),
                 **{key: after[key] for key in identifiers}},
        "evidence_ref": evidence_ref, "binding": bound, "step_ratio": step_ratio, "unit": before["torque_unit"],
        "metrics": _sampling_metrics(coarse_torque, fine_torque, fine_torque[::step_ratio]),
        "scope": {"condition_basis": "declared_only", "angle_alignment": "exact_exported_decimal",
                  "sha256_scope": "raw_waveform_bytes", "source_identity_basis": "declared_only",
                  "angle_axis": before["angle_axis"], "span_deg": _decimal_text(coarse_span),
                  "mechanical_span_deg_exact": str(_mechanical_span(coarse_span, before)),
                  "rpm": before["rpm"], "slots": before["slots"], "poles": before["poles"],
                  "endpoint_included": before["endpoint_included"], "quantity": before["quantity"],
                  "interpolated": False, "convergence_assessed": False, "acceptance_assessed": False},
    }


def _offset_sample(angles, torque, index):
    return {"sample_index": index, "angle_deg_exact": _decimal_text(angles[index]),
            "torque_Nm_exact": _decimal_text(torque[index])}


def _offset_endpoints(angles, torque, indices):
    return {"point_count": len(indices), "first": _offset_sample(angles, torque, indices[0]),
            "last": _offset_sample(angles, torque, indices[-1])}


def _offset_extent(angles, torque, indices):
    values = torque[indices.start:indices.stop:indices.step]
    low, high = min(values), max(values)
    extent = _offset_endpoints(angles, torque, indices)
    for label, value in (("minimum", low), ("maximum", high)):
        index = indices[values.index(value)]
        extent[label] = {**_offset_sample(angles, torque, index), "tie_count": values.count(value)}
    peak = high - low
    extent["peak_to_peak_exact_Nm"] = _decimal_text(peak)
    return extent, peak


def describe_em_sampling_offsets(raw: bytes, expected_sha256: str, declaration: dict, stride: int) -> dict:
    """按原始样本下标查看同一导出的错位抽样，保留精确的离散峰峰值。

    步长为 2 到 64 的整数，须整除半开样本数，每组至少两个样本。
    偏移为 offset 的成员是 offset + i × stride。末端若为显式端点，只记到全表首尾。
    """
    if type(stride) is not int or not 2 <= stride <= _MAX_OFFSET_STRIDE:
        raise WaveformEvidenceError("invalid_sampling_offset_stride")
    digest, span, _, angles, torque, sampling = _load_waveform(raw, expected_sha256, declaration)
    count = sampling["half_open_points"]
    if count % stride or count // stride < 2:
        raise WaveformEvidenceError("sampling_offset_stride_incompatible")

    offsets, peaks = [], []
    with localcontext(_CONTEXT):
        half_open, half_peak = _offset_extent(angles, torque, range(count))
        for offset in range(stride):
            extent, peak = _offset_extent(angles, torque, range(offset, count, stride))
            offsets.append({"offset": offset, **extent,
                            "undercount_vs_half_open_exact_Nm": _decimal_text(half_peak - peak)})
            peaks.append(peak)
        least, greatest = min(peaks), max(peaks)
        spread = {"min_peak_to_peak_exact_Nm": _decimal_text(least),
                  "max_peak_to_peak_exact_Nm": _decimal_text(greatest),
                  "span_exact_Nm": _decimal_text(greatest - least),
                  "min_offsets": [offset for offset, peak in enumerate(peaks) if peak == least],
                  "max_offsets": [offset for offset, peak in enumerate(peaks) if peak == greatest]}
    sampling["mechanical_span_deg_exact"] = str(_mechanical_span(span, declaration))
    return {
        "version": 1, "sha256": digest, "declaration": dict(declaration), "unit": declaration["torque_unit"],
        "stride": stride, "sampling": sampling, "full": _offset_endpoints(angles, torque, range(len(angles))),
        "half_open": half_open, "offsets": offsets, "spread": spread,
        "scope": {"sampling_basis": "same_exported_half_open_samples", "condition_basis": "declared_only",
                  "sha256_scope": "raw_waveform_bytes", "interpolated": False, "wrapped": False,
                  "periodicity_independently_confirmed": False, "continuous_peak_estimated": False,
                  "convergence_assessed": False, "software_MsVw_substituted": False},
    }
