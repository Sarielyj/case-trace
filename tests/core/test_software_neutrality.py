from __future__ import annotations

import ast
from pathlib import Path


def test_shared_framework_does_not_import_software_specific_sdks(project_root: Path):
    source_root = project_root / "src" / "teaching_platform"
    forbidden = ("UnityEditor", "maya", "FreeCAD", "bpy", "krita", "DaVinciResolve")
    imported = []
    for path in source_root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)

    assert not [name for name in imported if any(token in name for token in forbidden)]
