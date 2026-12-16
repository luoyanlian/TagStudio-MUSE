# SPDX-FileCopyrightText: (c) TagStudio Contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Build the Windows x64 directory release and its ZIP."""

import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from build_checks import SUPPORT, check_candidate, check_inputs, check_support, sha, verify_archive
from PyInstaller.archive.readers import CArchiveReader
from release_source import git, ordinary, require

from tagstudio.core.constants import FORK_VERSION, PRODUCT_NAME
from tagstudio.core.portable_update import write_release_manifest

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--ffmpeg-dir", type=Path, required=True)
    parser.add_argument("--release-name", default=f"v{FORK_VERSION}")
    parser.add_argument("--mode", choices=("local-test", "candidate"), default="local-test")
    parser.add_argument("--approval", type=Path)
    parser.add_argument("--profile", choices=("local", "source", "official"), required=True)
    parser.add_argument("--support-dir", type=Path)
    args = parser.parse_args()

    if sys.platform != "win32" or struct.calcsize("P") != 8:
        parser.error("The build requires native Windows x64 Python.")
    media = args.ffmpeg_dir.resolve()
    strict = args.mode == "candidate"
    require(
        bool(args.support_dir) == (args.profile == "official")
        and (strict or args.profile != "official"),
        "official images require approval",
    )
    require(bool(args.approval) == strict, "candidate requires an independent approval file")
    require(args.release_name == f"v{FORK_VERSION}", "version mismatch")
    plan = None
    if strict:
        plan = json.loads(args.approval.read_text("utf8"))
        check_candidate(ROOT, plan)
        require(plan["profile"] == args.profile and args.profile != "local", "wrong profile")
        require(
            not set(plan["files"].values()).intersection(plan["denied_sha256"]), "private source"
        )
        require(plan["version"] == FORK_VERSION, "unexpected candidate version")
    inputs = check_inputs(ROOT, media, strict)
    require(
        Path(sys.modules["tagstudio.core.constants"].__file__)
        .resolve()
        .is_relative_to(ROOT / "src"),
        "foreign module",
    )
    commit = git(ROOT, "rev-parse", "HEAD").decode().strip() if (ROOT / ".git").exists() else None
    if commit:
        require(not git(ROOT, "status", "--porcelain", "--untracked-files=all"), "dirty build tree")
    work = args.work_dir.resolve()
    ordinary(args.work_dir)
    ordinary(args.output_dir)
    require(not work.exists() or not any(work.iterdir()), "work directory must be new")
    work.mkdir(parents=True, exist_ok=True)
    sources = {
        "ffmpeg.exe": media / "bin" / "ffmpeg.exe",
        "ffprobe.exe": media / "bin" / "ffprobe.exe",
        "FFmpeg-LICENSE.txt": media / "LICENSE",
    }
    for path in sources.values():
        if not path.is_file():
            parser.error(f"Missing media tool or license: {path}")

    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        parser.error("The output directory must be empty.")
    # Do not collect similarly named DLLs from external developer tools.
    environment = {
        k: v
        for k, v in os.environ.items()
        if k.upper()
        in {
            "SYSTEMROOT",
            "SYSTEMDRIVE",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE",
            "PROCESSOR_IDENTIFIER",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
        }
    }
    environment.update(
        PYTHONPATH=str(ROOT / "src"),
        PYTHONNOUSERSITE="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        PYINSTALLER_CONFIG_DIR=str(work / "cache"),
        TEMP=str(work),
        TMP=str(work),
    )
    if strict:
        environment["MUSE_APPROVAL"] = str(args.approval.resolve())
    windows = Path(os.environ["SYSTEMROOT"])
    environment["PATH"] = os.pathsep.join(
        map(str, (Path(sys.executable).parent, windows / "System32", windows))
    )
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--distpath",
            str(output),
            "--workpath",
            str(args.work_dir.resolve()),
            "scripts/tagstudio.spec",
            "--",
            "--local-product",
            PRODUCT_NAME,
            FORK_VERSION,
        ],
        check=True,
        cwd=ROOT,
        env=environment,
    )
    program = output / PRODUCT_NAME
    if not (program / f"{PRODUCT_NAME}.exe").is_file() or not (program / "_internal").is_dir():
        raise RuntimeError("Expected the PyInstaller multi-file directory.")
    tools = program / "tools"
    tools.mkdir()
    for name, source in sources.items():
        shutil.copyfile(source, tools / name)
    (program / "portable.flag").write_text(
        f"{PRODUCT_NAME} {args.release_name}\n", encoding="utf-8"
    )
    shutil.copyfile(ROOT / "docs" / "portable-win11-zh.md", program / "使用说明.md")
    shutil.copyfile(ROOT / "docs" / "portable-update-zh.md", program / "更新说明.md")
    shutil.copyfile(ROOT / "docs" / "portable-update-en.md", program / "Update.md")
    shutil.copyfile(ROOT / "LICENSE", program / "LICENSE")
    source = ROOT / "docs" / "portable-ffmpeg-sources.md"
    shutil.copyfile(source, program / "FFmpeg-source.md")
    shutil.copytree(ROOT / "LICENSES", program / "LICENSES")
    for n in ("THIRD_PARTY_NOTICES.md", "SOURCE.md"):
        shutil.copyfile(ROOT / n, program / "LICENSES" / n)
    support = Path("src/tagstudio/resources/support")
    if args.support_dir:
        ordinary(args.support_dir)
        require(
            not args.support_dir.resolve().is_relative_to(ROOT)
            and {p.name for p in args.support_dir.iterdir()} == {Path(n).name for n in SUPPORT},
            "external pair required",
        )
        for n in SUPPORT:
            original = args.support_dir / Path(n).name
            ordinary(original)
            require(sha(original) == plan["binary_support"][n], "image hash")
            (program / n).parent.mkdir(parents=True, exist_ok=True)
            with (program / n).open("xb") as f:
                f.write(original.read_bytes())
    check_support(
        {n: sha(program / n) for n in SUPPORT if (program / n).is_file()}, args.profile, plan
    )
    for image in ("wechat.png", "alipay.jpg"):
        original = ROOT / support / image
        bundled = program / "_internal" / "tagstudio" / "resources" / "support" / image
        if not strict and original.is_file():
            require(
                bundled.is_file() and sha(original) == sha(bundled), "support resource mismatch"
            )
        elif args.profile != "official":
            require(not bundled.exists(), "unexpected support image")
    pinyin = distribution("pypinyin")
    license_path = next(path for path in pinyin.files or () if path.name == "LICENSE.txt")
    (program / "LICENSES" / "pypinyin-MIT.txt").write_bytes(license_path.read_binary())
    manifest = write_release_manifest(program, version=FORK_VERSION)
    app = CArchiveReader(str(program / f"{PRODUCT_NAME}.exe"))
    modules = sorted(app.open_embedded_archive("PYZ.pyz").toc)
    if strict:
        require(modules == plan["pyz"], "unexpected embedded modules")
        check_candidate(ROOT, plan)

    archive = output / f"{PRODUCT_NAME}-{args.release_name}-windows-x86_64-portable.zip"
    with ZipFile(archive, "x", compression=ZIP_DEFLATED, compresslevel=6) as package:
        package.write(program, program.name)
        for entry in sorted(program.rglob("*")):
            package.write(entry, entry.relative_to(output))
    actual = verify_archive(archive, program, manifest, plan)
    checksum = sha(archive)
    archive.with_suffix(".zip.sha256").write_text(f"{checksum}  {archive.name}\n", encoding="ascii")
    record = dict(
        profile=args.profile,
        mode=args.mode,
        series=manifest.release_series,
        version=FORK_VERSION,
        commit=commit,
        build_id=manifest.build_id,
        zip_sha256=checksum,
        inputs=inputs,
        files=actual,
        approval=sha(args.approval) if strict else None,
        pyz=modules,
        carchive=sorted(app.toc),
    )
    (work / "build-record.json").write_text(json.dumps(record, indent=2), encoding="utf8")
    checker = ROOT / "compliance/check_zip.py"
    if checker.exists():
        check = subprocess.run(
            [sys.executable, "-I", "-B", str(checker), str(archive), str(program)],
            capture_output=True,
            check=False,
        )
        (work / "notice-check.json").write_bytes(check.stdout)
        issues = json.loads(check.stdout)["issues"]
        allowed = {
            "private: _internal/tagstudio/resources/support/" + n
            for n in ("alipay.jpg", "wechat.png")
        }
        require(
            check.returncode == 0
            or (not strict and check.returncode == 1 and set(issues) == allowed),
            "unexpected compliance findings",
        )
    else:
        require(not strict, "missing structural checker")


if __name__ == "__main__":
    main()
