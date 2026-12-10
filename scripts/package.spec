from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules


project_root = Path(SPECPATH).parent
datas = [
    (str(project_root / "contracts"), "contracts"),
    (str(project_root / "connection_catalog"), "connection_catalog"),
    (str(project_root / "templates"), "templates"),
    (
        str(project_root / "src" / "teaching_platform" / "teaching" / "recipes"),
        "teaching_platform/teaching/recipes",
    ),
]

a = Analysis(
    [str(project_root / "scripts" / "package_entrypoint.py")],
    pathex=[str(project_root / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=collect_submodules("mcp.server"),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ai-teaching-platform-mcp",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)
collect = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="ai-teaching-platform-mcp",
)
