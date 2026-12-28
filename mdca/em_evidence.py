"""三个电磁旁证入口共用的公开证据编号校验。"""
from .audit_draft import _PUBLIC_EVIDENCE_ID, _evidence


# 编号格式只允许 ASCII 连字符；与 _evidence 一样，折叠分隔符后核对整串。
_PLACEHOLDER_TOKENS = frozenset(label.replace("-", "") for label in (
    "NO-DATA", "NO-EVIDENCE", "NOT-CONFIRMED", "NOT-PROVIDED",
    "TO-BE-CONFIRMED", "TO-BE-DETERMINED", "TO-BE-PROVIDED",
    "NO-SOURCE", "NO-RECORD", "NOT-YET-CONFIRMED", "NOT-VERIFIED", "TO-BE-VERIFIED",
))


def valid_public_evidence_id(value):
    """按有限词表阻止完整占位编号，保留其他合规公开编号。"""
    return (isinstance(value, str) and _PUBLIC_EVIDENCE_ID.fullmatch(value) is not None
            and value.replace("-", "") not in _PLACEHOLDER_TOKENS and _evidence(value))