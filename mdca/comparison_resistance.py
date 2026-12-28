"""比较两份原 I2 反推证据，保持单轮结论与热阻计算原样。"""
from .check_catalog import finding_check
from .precision import FLOAT_PROJECTION_UNAVAILABLE, finite_float_projection
from .thermal_interval_coverage import _canonical_fraction


I2_RWS_FINDING = "I2_negative_implied_Rws"
I2_RWS_BASIS_CHANGED = "i2_rws_basis_changed"
I2_RWS_BEFORE_UNAVAILABLE = "i2_rws_before_unavailable"
I2_RWS_AFTER_UNAVAILABLE = "i2_rws_after_unavailable"
I2_RWS_REVIEW_REASONS = {I2_RWS_BASIS_CHANGED, I2_RWS_BEFORE_UNAVAILABLE, I2_RWS_AFTER_UNAVAILABLE}

_GIVEN_RSA = "Rws_given_Rsa"
_FROM_TS = "Rws"


def _rws_outcome(check):
    evidence = check.get("evidence")
    comparison = evidence.get("comparison") if isinstance(evidence, dict) else None
    if not isinstance(comparison, dict) or comparison.get("operator") != "<=":
        return None
    threshold = comparison.get("threshold")
    exact, nonpositive = comparison.get("exact"), comparison.get("nonpositive")
    if type(threshold) not in (int, float) or threshold != 0:
        return None
    if not isinstance(exact, dict) or not isinstance(nonpositive, dict):
        return None
    branches = [key for key in (_GIVEN_RSA, _FROM_TS)
                if key in exact or key in nonpositive or key in comparison]
    if len(branches) != 1:
        return None
    quantity = branches[0]
    value = _canonical_fraction(exact.get(quantity))
    marker = nonpositive.get(quantity)
    if value is None or marker is not (value <= 0):
        return None
    # 核对原生数值投影，舍入后的界面展示值与本次判定无关。
    if quantity in comparison:
        projected = comparison[quantity]
        expected = finite_float_projection(value)
        if expected is None:
            unavailable = comparison.get("projection_unavailable")
            if (projected is not None or not isinstance(unavailable, dict)
                    or unavailable.get(quantity) != FLOAT_PROJECTION_UNAVAILABLE):
                return None
        elif type(projected) not in (int, float) or projected != expected:
            return None
    return quantity, marker


def i2_finding_codes(codes):
    """只读取正式目录归属 I2 的列表项，非列表值视为不可用。"""
    if not isinstance(codes, list):
        return None
    return tuple(code for code in codes
                 if isinstance(code, str) and finding_check(code) == "I2_implied_resistance")


def i2_rws_missing_check_finding(check, anomalies):
    """只从明确的工程异常清单补认 I2 行缺省或空列表中的原码。"""
    return (check.get("anomaly") is True and check.get("finding_codes", []) == []
            and isinstance(anomalies, list) and I2_RWS_FINDING in anomalies)


def i2_rws_resolution_reason(before, after):
    """原码已离开时，只允许同一反推量由非正转正作为消除依据。"""
    if _rws_outcome(before) != (_GIVEN_RSA, True):
        return I2_RWS_BEFORE_UNAVAILABLE
    outcome = _rws_outcome(after)
    if outcome is not None and outcome[0] == _FROM_TS:
        return I2_RWS_BASIS_CHANGED
    if outcome != (_GIVEN_RSA, False):
        return I2_RWS_AFTER_UNAVAILABLE
    return None
