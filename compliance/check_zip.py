# SPDX-License-Identifier: GPL-3.0-only
"""Check ZIP contents without extracting or executing the application."""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from zipfile import ZipFile


def check(path, payload, baseline=None):
    errors = []
    seen = {}
    folded = set()
    prefix = "TagStudio-MUSE/"
    with ZipFile(path) as archive:
        for item in archive.infolist():
            if item.is_dir():
                continue
            name = item.filename.removeprefix(prefix)
            if (
                not item.filename.startswith(prefix)
                or "\\" in name
                or ":" in name
                or any(part in {"", ".", ".."} for part in name.split("/"))
                or name.casefold() in folded
            ):
                errors.append("unsafe or duplicate entry")
                continue
            folded.add(name.casefold())
            with archive.open(item) as stream:
                seen[name] = hashlib.file_digest(stream, "sha256").hexdigest()
            if name.casefold().split("/")[-1] in {"wechat.png", "alipay.jpg"} or (
                "userdata" in name.casefold().split("/")
            ):
                errors.append("private: " + name)
        manifest = json.loads(archive.read(prefix + "release_manifest.json"))
        files = manifest["files"]
        for name in sorted(set(files) | (set(seen) - {"release_manifest.json"})):
            if (
                name not in seen
                or name not in files
                or seen[name] != files[name]["sha256"]
                or archive.getinfo(prefix + name).file_size != files[name]["size"]
            ):
                errors.append("manifest: " + name)
    required = {
        "LICENSE", "LICENSES/THIRD_PARTY_NOTICES.md", "LICENSES/SOURCE.md",
        "tools/FFmpeg-LICENSE.txt", "TagStudio-MUSE.exe",
    }
    if not payload.is_dir():
        raise ValueError("missing staged legal directory")
    for f in payload.rglob("*"):
        if f.is_file():
            n = f.relative_to(payload).as_posix()
            if n != "LICENSE" and not n.startswith("LICENSES/"):
                continue
            required.add(n)
            with f.open("rb") as stream:
                if n in seen and seen[n] != hashlib.file_digest(stream, "sha256").hexdigest():
                    errors.append("notice changed: " + n)
    errors.extend("missing: " + n for n in sorted(required - seen.keys()))
    if baseline is not None:
        old = json.loads(baseline.read_text("utf-8-sig"))
        for name in sorted(set(old) | set(seen)):
            if seen.get(name) != old.get(name):
                errors.append("review change: " + name)
    return {"version": manifest["version"], "files": len(seen), "issues": errors}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("payload", type=Path)
    parser.add_argument("--baseline", type=Path)
    args = parser.parse_args()
    result = check(args.archive, args.payload, args.baseline)
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    raise SystemExit(1 if result["issues"] else 0)
