"""Find runtime assets in a wheel or in a source checkout."""
from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent


def resource_path(source_path: str) -> Path:
    source = Path(source_path)
    packaged = _PACKAGE / "_data" / source.name
    if (_PACKAGE / "_data").is_dir():
        return packaged
    return _PACKAGE.parent / source
