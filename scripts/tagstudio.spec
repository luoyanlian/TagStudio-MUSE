#!/usr/bin/env -S python -m PyInstaller
# vi: ft=python
# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only


import argparse
import json
import os
import platform
from argparse import ArgumentParser
from pathlib import Path
from tomllib import load

from PyInstaller.building.api import COLLECT, EXE, PYZ
from PyInstaller.building.build_main import Analysis
from PyInstaller.building.osx import BUNDLE
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

parser = ArgumentParser()
# HACK: Without this, the script will fail if empty arguments are passed.
parser.add_argument("_", nargs="*", help=argparse.SUPPRESS)
parser.add_argument("--portable", action="store_true")
parser.add_argument("--local-product", nargs=2, metavar=("NAME", "VERSION"))
options = parser.parse_args()

with open("pyproject.toml", "rb") as file:
    pyproject = load(file)["project"]

system = platform.system()

project_root = Path("..", "src/tagstudio")
name = pyproject["name"] if system == "Windows" else "tagstudio"
icon = None
version_info = None
if system == "Windows":
    icon = Path(project_root, "resources/icon.ico")
    if options.local_product:
        from PyInstaller.utils.win32.versioninfo import (
            FixedFileInfo,
            StringFileInfo,
            StringStruct,
            StringTable,
            VarFileInfo,
            VarStruct,
            VSVersionInfo,
        )

        name, product_version = options.local_product
        binary_version = tuple(map(int, product_version.split(".")))
        binary_version += (0,) * (4 - len(binary_version))
        version_info = VSVersionInfo(
            ffi=FixedFileInfo(filevers=binary_version, prodvers=binary_version),
            kids=[
                StringFileInfo(
                    [
                        StringTable(
                            "040904B0",
                            [
                                StringStruct("FileDescription", name),
                                StringStruct("FileVersion", product_version),
                                StringStruct("OriginalFilename", f"{name}.exe"),
                                StringStruct("ProductName", name),
                                StringStruct("ProductVersion", product_version),
                            ],
                        )
                    ]
                ),
                VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
            ],
        )
elif system == "Darwin":
    icon = Path(project_root, "resources/icon.icns")


datafiles = [
    (f"{project_root}/qt/*.json", "tagstudio/qt"),
    (f"{project_root}/qt/*.qrc", "tagstudio/qt"),
    (f"{project_root}/resources", "tagstudio/resources"),
    ("../docs/changelog.md", "tagstudio/resources/changelog"),
]
if approval := os.environ.get("MUSE_APPROVAL"):
    # Candidate data comes exclusively from the preverified committed inventory.
    datafiles = []
    for name in json.loads(Path(approval).read_text("utf8"))["files"]:
        path = Path(name)
        if name == "docs/changelog.md":
            datafiles.append(("../" + name, "tagstudio/resources/changelog"))
        elif name.startswith("src/tagstudio/resources/") or (
            path.parent == Path("src/tagstudio/qt") and path.suffix in {".json", ".qrc"}
        ):
            datafiles.append(("../" + name, path.parent.relative_to("src").as_posix()))

a = Analysis(
    [Path(project_root, "__main__.py")],
    pathex=[],
    binaries=[],
    datas=[*datafiles, *collect_data_files("pypinyin")],
    hiddenimports=collect_submodules("tagstudio.previews.renderers"),
    hookspath=[],
    hooksconfig={},
    excludes=[],
    runtime_hooks=[],
    noarchive=False,
    optimize=0,
)

if system == "Windows":
    # Qt uses the Windows 11 ICU entry points, which are not ABI compatible with
    # similarly named ICU DLLs found in other developer tools on PATH.
    system_icu = {"icu.dll", "icuuc.dll", "icuin.dll", "icudt.dll"}
    a.binaries = [item for item in a.binaries if Path(item[0]).name.lower() not in system_icu]
    unused_app_assets = {
        "icon.icns",
        "icon.ico",
        "icon_nightly.icns",
        "icon_nightly.ico",
        "icon_nightly.png",
        "tagstudio.desktop",
    }
    a.datas = [
        item
        for item in a.datas
        if Path(item[0]).parent.as_posix() != "tagstudio/resources"
        or Path(item[0]).name not in unused_app_assets
    ]
    if options.local_product:
        a.datas = [
            item
            for item in a.datas
            if not (
                Path(item[0]).name.casefold() in {"direct_url.json", "uv_build.json", "uv_cache.json"}
                and Path(item[0]).parent.name.casefold().endswith(".dist-info")
            )
        ]

pyz = PYZ(a.pure)

include = [a.scripts]
if options.portable:
    include += (a.binaries, a.datas)
exe = EXE(
    pyz,
    *include,
    [],
    bootloader_ignore_signals=False,
    console=False,
    hide_console="hide-early",
    disable_windowed_traceback=False,
    debug=False,
    name=name,
    exclude_binaries=not options.portable,
    icon=icon,
    version=version_info,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
)

coll = (
    None
    if options.portable
    else COLLECT(
        exe,
        a.binaries,
        a.datas,
        name=name,
        strip=False,
        upx=True,
        upx_exclude=[],
    )
)

if system == "Darwin":
    app = BUNDLE(
        exe if coll is None else coll,
        name=f"{pyproject['name']}.app",
        icon=icon,
        bundle_identifier="com.cyanvoxel.tagstudio",
        version=pyproject["version"],
        info_plist={
            "NSAppleScriptEnabled": False,
            "NSPrincipalClass": "NSApplication",
        },
    )
