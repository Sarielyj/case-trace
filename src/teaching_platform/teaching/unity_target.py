from __future__ import annotations

from pathlib import Path


def validate_project_root(actual: str, expected: str) -> None:
    actual_path = Path(actual).resolve()
    expected_path = Path(expected).resolve()
    if str(actual_path).casefold() != str(expected_path).casefold():
        raise ValueError(
            "Unity 实例工程根目录不匹配："
            f"actual={actual_path} expected={expected_path}"
        )
