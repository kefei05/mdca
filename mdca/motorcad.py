"""离线读取 Motor-CAD .mot 文本，保留原始字段和证据位置。"""

import json
import re
from codecs import BOM_UTF8
from dataclasses import asdict, dataclass
from hashlib import sha256
from io import StringIO
from pathlib import Path
from typing import Literal, Optional, Union


_SECTION = re.compile(r"[ \t]*\[([^\[\]]+)\][ \t]*")
_INDEX_KEY = re.compile(r"\[[0-9]+\][ \t]*")


class MotReadError(Exception):
    """文件级失败。字节偏移从 0 开始，文件未读到时没有 SHA-256。"""

    def __init__(self, code: str, message: str, *,
                 file_sha256: Optional[str] = None,
                 byte_offset: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.file_sha256 = file_sha256
        self.byte_offset = byte_offset


@dataclass(frozen=True)
class MotSection:
    """一次分区声明，即使名称重复或分区中没有任何字段也保留。"""

    file_sha256: str
    section: str
    line_number: int
    status: Literal["ok", "anomalous"]


@dataclass(frozen=True)
class MotRecord:
    """一条键值记录。分区声明与记录均以原文件中的物理行号定位。"""

    file_sha256: str
    section: Optional[str]
    section_line_number: Optional[int]
    key: str
    raw_value: str
    line_number: int
    status: Literal["ok", "anomalous"]


@dataclass(frozen=True)
class MotDiagnostic:
    """一条结构诊断。文档级诊断没有位置，重复项关联首次出现的行。"""

    file_sha256: str
    code: str
    status: Literal["anomalous", "unrecognized"]
    line_number: Optional[int] = None
    raw_line: Optional[str] = None
    related_line_number: Optional[int] = None


@dataclass(frozen=True)
class MotStats:
    """分区和字段数按出现次数统计。非正常数按诊断条数统计。"""

    line_count: int
    blank_line_count: int
    section_count: int
    populated_section_count: int
    record_count: int
    diagnostic_count: int


@dataclass(frozen=True)
class MotDocument:
    """同一字节快照的只读结果。所有集合均按源文件行序排列。"""

    file_sha256: str
    size_bytes: int
    has_utf8_bom: bool
    sections: tuple[MotSection, ...]
    records: tuple[MotRecord, ...]
    diagnostics: tuple[MotDiagnostic, ...]
    stats: MotStats

    def query_sections(self, section: str) -> tuple[MotSection, ...]:
        """按原始分区名查找全部声明，包括空分区和重复声明。"""
        return tuple(header for header in self.sections if header.section == section)

    def query_records(self, *, section: Optional[str] = None,
                      key: Optional[str] = None) -> tuple[MotRecord, ...]:
        """按原始分区或字段名精确查询。None 表示该条件不限。"""
        return tuple(record for record in self.records
                     if (section is None or record.section == section)
                     and (key is None or record.key == key))

    def to_json(self, *, indent: Optional[int] = None) -> str:
        """返回与源文件同权限的完整 JSON，保留原值和诊断原文。

        只在有权处理源文件的范围内使用。公开展示、对外共享、制作公开测试资产前，
        须另行脱敏并复核。导出结构本身没有输入路径或文件名元数据。
        """
        return json.dumps({"format_version": 1, **asdict(self)}, ensure_ascii=False,
                          indent=indent, separators=(",", ":") if indent is None else None)


def parse_mot(path: Union[str, Path]) -> MotDocument:
    """仅读一次文件。非法编码或 I/O 失败抛出 MotReadError，行结构问题随结果返回。"""
    read_error = None
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        read_error = MotReadError("file_not_found", "找不到 .mot 文件。")
    except OSError as exc:
        read_error = MotReadError("read_failed", f"无法读取 .mot 文件（errno={exc.errno}）。")
    # 在 except 外抛出，避免底层异常对象经 __context__ 暴露输入路径或字节。
    if read_error is not None:
        raise read_error from None

    file_sha256 = sha256(data).hexdigest()
    has_bom = data.startswith(BOM_UTF8)
    decode_error = None
    try:
        # 先独立处理 BOM，解码错误的偏移可直接换算成原文件字节偏移。
        text = data[len(BOM_UTF8):].decode("utf-8") if has_bom else data.decode("utf-8")
    except UnicodeDecodeError as exc:
        offset = exc.start + (len(BOM_UTF8) if has_bom else 0)
        decode_error = MotReadError("unsupported_encoding", f"字节偏移 {offset} 处不是有效的 UTF-8。",
                                    file_sha256=file_sha256, byte_offset=offset)
    if decode_error is not None:
        raise decode_error from None

    nul_offset = data.find(b"\x00")
    if nul_offset != -1:
        raise MotReadError("unsupported_encoding", f"字节偏移 {nul_offset} 处含 NUL，仅支持 UTF-8 文本。",
                           file_sha256=file_sha256, byte_offset=nul_offset)

    sections: list[MotSection] = []
    records: list[MotRecord] = []
    diagnostics: list[MotDiagnostic] = []
    first_section: dict[str, int] = {}
    first_key: dict[tuple[str, str], int] = {}
    populated_sections: set[int] = set()
    current_section: Optional[MotSection] = None
    line_number = blank_count = 0

    # newline="" 只识别 CRLF、LF、CR。Unicode 分隔符仍作为值的一部分保留。
    for line_number, source_line in enumerate(StringIO(text, newline=""), 1):
        line = source_line.rstrip("\r\n")
        if not line.strip(" \t"):
            blank_count += 1
            continue

        header = _SECTION.fullmatch(line)
        if header and header[1].strip(" \t"):
            section_name = header[1]
            first_line = first_section.setdefault(section_name, line_number)
            duplicate = first_line != line_number
            current_section = MotSection(file_sha256, section_name, line_number,
                                         "anomalous" if duplicate else "ok")
            sections.append(current_section)
            if duplicate:
                diagnostics.append(MotDiagnostic(file_sha256, "duplicate_section", "anomalous",
                                                 line_number, line, first_line))
            continue

        key, equals, value = line.partition("=")
        leading_key = key.lstrip(" \t")
        # 方括号开头只接受完整的分区声明或带等号的纯数字索引键。
        if leading_key.startswith("[") and not (equals and _INDEX_KEY.fullmatch(leading_key)):
            current_section = None
            diagnostics.append(MotDiagnostic(file_sha256, "malformed_section", "anomalous",
                                             line_number, line))
            continue
        if not equals:
            diagnostics.append(MotDiagnostic(file_sha256, "unrecognized_line", "unrecognized",
                                             line_number, line))
            continue
        if not key.strip(" \t"):
            diagnostics.append(MotDiagnostic(file_sha256, "empty_key", "anomalous", line_number, line))
            continue

        if current_section is None:
            diagnostics.append(MotDiagnostic(file_sha256, "record_without_section", "anomalous",
                                             line_number, line))
            records.append(MotRecord(file_sha256, None, None, key, value, line_number, "anomalous"))
            continue

        populated_sections.add(current_section.line_number)
        first_line = first_key.setdefault((current_section.section, key), line_number)
        duplicate = first_line != line_number
        records.append(MotRecord(file_sha256, current_section.section, current_section.line_number,
                                 key, value, line_number, "anomalous" if duplicate else "ok"))
        if duplicate:
            diagnostics.append(MotDiagnostic(file_sha256, "duplicate_key", "anomalous",
                                             line_number, line, first_line))

    if line_number == blank_count:
        diagnostics.append(MotDiagnostic(file_sha256, "empty_document", "anomalous"))
    stats = MotStats(line_number, blank_count, len(sections), len(populated_sections),
                     len(records), len(diagnostics))
    return MotDocument(file_sha256, len(data), has_bom, tuple(sections), tuple(records),
                       tuple(diagnostics), stats)
