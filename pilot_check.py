"""仅供解压后的本地试用包使用，检查文件清单和内容是否变化。"""
import hashlib
from pathlib import Path
import sys


def verify(root):
    lines = (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    expected = set()
    errors = []
    for line in lines:
        digest, name = line.split("  ", 1)
        path = root / name
        if name in expected or not name or not path.resolve().is_relative_to(root):
            raise ValueError("清单路径重复或越界")
        expected.add(name)
        if not path.is_file():
            errors.append(f"文件缺失 {name}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            errors.append(f"内容变化 {name}")
    if not {"mdca/__main__.py", "grading.json", "pilot_check.py"} <= expected:
        raise ValueError("试用包清单缺少必要项目")
    for module in (root / "mdca").glob("*.py"):
        name = module.relative_to(root).as_posix()
        if name not in expected:
            errors.append(f"清单外模块 {name}")
    return errors


def main():
    try:
        errors = verify(Path(__file__).resolve().parent)
    except (OSError, ValueError) as exc:
        print(f"无法核对试用包清单，请在解压目录运行。{exc}")
        return 2
    if errors:
        print("\n".join(errors))
        return 2
    print("试用包文件校验通过。校验只检查内容变化，不能证明发行者身份。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
