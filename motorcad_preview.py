"""为离线 GUI 生成本地预览。只调用现有解析和映射接口。"""
import argparse
import json
from pathlib import Path

from mdca.motorcad import MotReadError, parse_mot
from mdca.motorcad_mapping import MappingConfirmation, preview_mapping


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model", type=Path, help="只读 .mot 文件")
    parser.add_argument("output", type=Path, help="新的预览 JSON，不覆盖已有文件")
    parser.add_argument("--draft", type=Path, action="append", default=[],
                        help="本地确认草稿，可多次指定，按顺序合并提交")
    args = parser.parse_args()
    if args.output.suffix.lower() != ".json":
        parser.error("输出须为 .json 文件")
    try:
        document = parse_mot(args.model)
        claims = []
        for path in args.draft:
            rows = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(rows, list) or not rows:
                parser.error("草稿须为非空确认数组")
            for row in rows:
                claim = MappingConfirmation(**row)
                if document.file_sha256 != claim.file_sha256:
                    parser.error("草稿与模型快照不匹配，请重新核对原件")
                claims.append(claim)
        payload = preview_mapping(document, claims).to_json().encode("utf-8")
        with args.output.open("xb") as stream:
            stream.write(payload)
    except FileExistsError:
        parser.error("输出已存在，请指定新文件名")
    except MotReadError as exc:
        parser.error("模型读取失败：" + exc.code)
    except (ValueError, TypeError, OSError, RecursionError, AttributeError):
        parser.error("请核对输入文件、草稿格式和输出目录")
    print("预览已生成。请在离线界面 Motor-CAD 页打开，仅限本地复核。")


if __name__ == "__main__":
    main()
