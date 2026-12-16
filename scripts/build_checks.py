# SPDX-License-Identifier: GPL-3.0-only
"""Build input checks and final archive readback. No network or publication actions."""

import hashlib
import importlib.metadata as md
import json
import os
import platform
import re
import sys
from pathlib import Path
from zipfile import ZipFile

from packaging.utils import canonicalize_name
from release_source import git, inventory, ordinary, require

NOTICES = (
    "LICENSE",
    "LICENSES/THIRD_PARTY_NOTICES.md",
    "LICENSES/SOURCE.md",
    "LICENSES/GPL-3.0-or-later.txt",
    "tools/FFmpeg-LICENSE.txt",
)


def sha(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def check_inputs(root, media, strict):
    lock = json.loads((root / "scripts/windows-inputs.json").read_text("utf8"))
    require(platform.python_version() == lock["python"], "Python version")
    for name, path in {
        "python314.dll": Path(sys.base_prefix) / "python314.dll",
        "ffmpeg.exe": media / "bin/ffmpeg.exe",
        "ffprobe.exe": media / "bin/ffprobe.exe",
        "ffmpeg-license": media / "LICENSE",
        "wheels": root / "scripts/windows-wheels.txt",
    }.items():
        require(sha(path) == lock[name], f"changed build input {name}")
    wheel_text = (root / "scripts/windows-wheels.txt").read_text("utf8")
    pins = dict(re.findall(r"^# (.+)==(.+)$", wheel_text, re.M))
    require(pins and len(pins) == wheel_text.count("--hash=sha256:"), "missing wheel hashes")
    for n, v in pins.items():
        require(md.version(n) == v, f"version drift {n}")
    if strict:
        actual = {canonicalize_name(d.name) for d in md.distributions()}
        require(actual == set(pins), "unexpected Python packages")
        require(sys.prefix != sys.base_prefix, "isolated environment required")
        for n in pins:
            dist = md.distribution(n)
            for f in dist.files or ():
                if f.hash and f.hash.mode == "sha256":
                    import base64

                    h = (
                        base64.urlsafe_b64encode(bytes.fromhex(sha(f.locate())))
                        .decode()
                        .rstrip("=")
                    )
                    require(h == f.hash.value, f"wheel content mismatch {n}/{f}")
    return lock


def check_candidate(root, plan):
    require(plan.get("type") == "reviewed-build-v1" and plan["approved"] is True, "approval needed")
    require(
        not any(
            k.startswith(("GH_", "GITHUB_", "GIT_")) and k not in {"GIT_OPTIONAL_LOCKS"}
            for k in os.environ
        ),
        "Git environment",
    )
    ordinary(root)
    require((root / ".git").is_dir(), "independent repository required")
    ordinary(root / ".git")
    require(
        git(root, "rev-parse", "--git-common-dir").strip() == b".git"
        and not (root / ".git/objects/info/alternates").exists(),
        "shared objects",
    )
    require(not git(root, "remote").strip(), "build from an offline standalone checkout")
    require(git(root, "rev-parse", "HEAD").decode().strip() == plan["commit"], "wrong candidate")
    require(
        git(root, "rev-list", "--all").decode().splitlines() == plan["history"],
        "unexpected history",
    )
    require(
        git(root, "for-each-ref", "--format=%(refname)").splitlines() == [b"refs/heads/main"],
        "unexpected refs",
    )
    expected = plan["files"]
    entries = inventory(root, plan["commit"])
    require(entries and all(e["mode"] in ("100644", "100755") for e in entries), "link/submodule")
    require({e["source"]: e["sha256"] for e in entries} == expected, "unapproved tree")
    seen = {}
    for path in root.rglob("*"):
        name = path.relative_to(root)
        if name.parts[0] == ".git":
            continue
        ordinary(path)
        if path.is_file():
            require(
                name.parts[0] not in {".github", "reports", "task-notes", "UserData"}
                and path.name.casefold()
                not in {"wechat.png", "alipay.jpg", "agents.md", "mapping.private.json"},
                "forbidden input",
            )
            seen[name.as_posix()] = sha(path)
    require(seen == expected, "extra or modified build inputs")
    require(
        plan["notices_approved"] is True and plan["source_verified"] is True, "unverified materials"
    )
    require(plan["version"] and plan["native"] and plan["pyz"], "missing inventory")
    for file in ("SOURCE.md", "THIRD_PARTY_NOTICES.md"):
        content = (root / file).read_text("utf8")
        require(
            len(content) > 100
            and not any(
                word in content for word in ("待发行核验稿", "尚未发布", "未放行", "DRAFT")
            ),
            "draft notices",
        )


SUPPORT = {"_internal/tagstudio/resources/support/" + n for n in ("wechat.png", "alipay.jpg")}


def check_support(files, profile, plan=None):
    found = {
        k: v
        for k, v in files.items()
        if k.startswith("_internal/tagstudio/resources/support/") and k in SUPPORT
    }
    if profile == "source":
        require(not found, "unexpected support files")
    else:
        require(
            profile in ("local", "official")
            and found.keys() == SUPPORT
            and len(set(found.values())) == 2,
            "support pair",
        )
    if plan is not None:
        banned = set(plan["denied_sha256"])
        require(
            len(banned) >= 2 and all(re.fullmatch("[a-f0-9]{64}", h) for h in banned),
            "payment hashes",
        )
        if profile == "official":
            require(
                plan.get("binary_rights_approved") is True
                and plan.get("binary_basis", "").strip()
                and found == plan.get("binary_support")
                and set(found.values()) <= banned,
                "binary approval",
            )
        else:
            require(profile == "source", "candidate profile")
        require(
            all(v not in banned or found.get(k) == v for k, v in files.items()), "private content"
        )


def verify_archive(archive, program, manifest, plan=None):
    prefix = program.name + "/"
    expected = set(manifest.files) | {"release_manifest.json"}
    require(
        not any(
            Path(n).name.casefold() in {"direct_url.json", "uv_build.json", "uv_cache.json"}
            for n in expected
        ),
        "installer metadata in release",
    )
    require(set(NOTICES) <= expected, "missing notices")
    require((program / "LICENSES/GPL-3.0-or-later.txt").stat().st_size > 30000, "short license")
    actual = {}
    with ZipFile(archive) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            name = info.filename.removeprefix(prefix)
            require(
                info.filename.startswith(prefix) and name in expected and name not in actual,
                "extra ZIP entry",
            )
            with z.open(info) as f:
                h = hashlib.file_digest(f, "sha256").hexdigest()
            require(sha(program / name) == h, "ZIP vs folder mismatch")
            if name != "release_manifest.json":
                e = manifest.files[name]
                require(h == e.sha256 and info.file_size == e.size, "manifest mismatch")
            actual[name] = h
    require(set(actual) == expected, "missing ZIP entries")
    if plan is not None:
        native = {
            k: v
            for k, v in actual.items()
            if k.lower().endswith((".dll", ".pyd", ".exe")) and k != program.name + ".exe"
        }
        require(native == plan["native"], "unexpected native payload")
        check_support(actual, plan["profile"], plan)
        require(
            {k: v for k, v in actual.items() if k.startswith("_internal/tagstudio/")}
            == plan["resources"],
            "resource drift",
        )
    return actual
