# SPDX-License-Identifier: GPL-3.0-only
"""Internal review utility. Read committed blobs only. Never update refs or push."""

import argparse
import datetime
import hashlib
import json
import ntpath
import os
import re
import stat
import subprocess
import unicodedata
from pathlib import Path

BLOCKED = {
    ".git",
    ".github",
    ".gitmodules",
    "reports",
    "task-notes",
    "agents.md",
    "userdata",
    ".tagstudio",
    "libraries",
    "wechat.png",
    "alipay.jpg",
    "mapping.private.json",
    ".env",
    "fixtures",
    "__pycache__",
    ".codex",
    "thumbs",
    "backups",
    "settings.toml",
    "ui.ini",
}
ARCHIVES = (
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"7z\xbc\xaf\x27\x1c",
    b"Rar!",
    b"\x1f\x8b",
    b"\xfd7zXZ",
    b"BZh",
    b"MZ",
    b"SQLite format 3",
    b"version https://git-lfs",
)
SECRET = re.compile(
    rb"(?i)(?:gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}|"
    rb"-----BEGIN [\w ]*PRIVATE KEY|[A-Z]:[\\/](?:Users|GPTWork)[\\/]|"
    rb"/h[o]me/[^/]+/)"
)
EMAIL = re.compile(rb"(?i)[\w.+-]+@[\w-]+\.[a-z]{2,}")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def git(repo, *args, stdin=None):
    env = {
        k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "GH_", "GITHUB_"))
    }
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    return subprocess.run(
        ["git", "-c", f"safe.directory={repo.resolve().as_posix()}", "-C", str(repo), *args],
        input=stdin,
        stdout=subprocess.PIPE,
        check=True,
        env=env,
    ).stdout


def inventory(repo, commit):
    require(re.fullmatch("[a-f0-9]{40}", commit), "full commit required")
    require(git(repo, "cat-file", "-t", commit).strip() == b"commit", "expected commit")
    entries = []
    for line in git(repo, "ls-tree", "-rz", commit).split(b"\0"):
        if not line:
            continue
        meta, name = line.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        entries.append(dict(commit=commit, source=name.decode(), mode=mode, oid=oid, kind=kind))
    blobs = [x for x in entries if x["kind"] == "blob"]
    import io

    stream = io.BytesIO(
        git(repo, "cat-file", "--batch", stdin="".join(x["oid"] + "\n" for x in blobs).encode())
    )
    for row in blobs:
        oid, kind, size = stream.readline().decode().split()
        require(oid == row["oid"] and kind == "blob", "invalid object")
        data = stream.read(int(size))
        require(stream.read(1) == b"\n", "truncated object")
        row.update(sha256=digest(data), data=data)
    return entries


def path_check(name):
    parts = name.split("/")
    for part in parts:
        require(
            part
            and part not in (".", "..")
            and part == part.rstrip(" .")
            and not ntpath.isreserved(part)
            and "\\" not in part
            and ":" not in part
            and part.casefold() not in BLOCKED
            and unicodedata.normalize("NFC", part) == part,
            f"unsafe path {name}",
        )
    require(
        not name.lower().endswith(
            (
                ".sqlite",
                ".db",
                ".log",
                ".zip",
                ".7z",
                ".rar",
                ".tar",
                ".gz",
                ".pem",
                ".key",
                ".pfx",
                ".pyc",
                ".exe",
                ".dll",
                ".pyd",
            )
        ),
        "restricted suffix",
    )


def ordinary(path):
    for p in [path.absolute(), *path.absolute().parents]:
        if p.exists() or p.is_symlink():
            require(
                not p.is_symlink()
                and not p.is_junction()
                and not getattr(p.lstat(), "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                "link or reparse point",
            )


def select(entries, approval):
    require(approval["type"] == "approved-source-v1" and approval["files"], "approval required")
    banned = set(approval["denied_sha256"])
    require(
        len(banned) >= 2 and all(re.fullmatch("[0-9a-f]{64}", h) for h in banned),
        "private hash list",
    )
    index = {e["source"]: e for e in entries}
    selected = {}
    used = set()
    for item in approval["files"]:
        source = item["source"]
        dest = item["target"]
        path_check(source)
        path_check(dest)
        e = index[source]
        notice = item.get("role") == "verbatim-notice"
        if notice:
            require(
                source == dest
                and (
                    source == "LICENSE"
                    or source.startswith("LICENSES/")
                    or source == "THIRD_PARTY_NOTICES.md"
                )
                and item["modify"] is False
                and item.get("original_sha256") == e["sha256"],
                "verbatim notice",
            )
        require(
            e["mode"] in ("100644", "100755")
            and all(e[k] == item[k] for k in ("commit", "source", "oid", "mode", "sha256")),
            "unapproved object or mode",
        )
        require(
            item["decision"] == "approved"
            and item["scope"] == "public-source"
            and (notice or item["modify"] is True)
            and item["redistribute"] is True
            and item["basis"].strip()
            and item["notices"]
            and datetime.date.fromisoformat(item["date"]) <= datetime.date.today(),
            "incomplete approval",
        )
        data = e["data"]
        if EMAIL.search(data.replace(b"\0", b"")):
            require(
                approval.get("upstream_contacts", {}).get(source) == e["sha256"]
                and item.get("contact_basis", "").strip(),
                "contact not reviewed",
            )
        require(
            digest(data) == e["sha256"]
            and e["sha256"] not in banned
            and not data.startswith(ARCHIVES)
            and b"PK\x03\x04" not in data
            and data[257:262] != b"ustar"
            and not SECRET.search(data.replace(b"\0", b"")),
            "restricted content",
        )
        require(dest.casefold() not in used, "case collision")
        used.add(dest.casefold())
        selected[dest] = data
    for item in approval["files"]:
        require(all(n in selected for n in item["notices"]), "missing accompanying notice")
    for name in selected:
        require(
            not any(p.as_posix().casefold() in used for p in Path(name).parents), "path collision"
        )
    return selected


def export(entries, approval, out, *, complete=True):
    files = select(entries, approval)
    if complete:
        required = {
            "LICENSE",
            "SOURCE.md",
            "THIRD_PARTY_NOTICES.md",
            "pyproject.toml",
            "README.md",
            "REUSE.toml",
            "docs/changelog.md",
            "scripts/windows-inputs.json",
            "scripts/windows-wheels.txt",
            "scripts/tagstudio.spec",
            "scripts/build_portable_windows.py",
            "scripts/build_checks.py",
            "scripts/release_source.py",
            "src/tagstudio/__main__.py",
            "compliance/check_zip.py",
            "docs/windows-build.md",
            "docs/portable-win11-zh.md",
            "docs/portable-update-zh.md",
            "docs/portable-update-en.md",
            "docs/portable-ffmpeg-sources.md",
            "LICENSES/GPL-3.0-or-later.txt",
        }
        require(
            required <= files.keys()
            and any(n.startswith("src/tagstudio/resources/") for n in files)
            and approval.get("complete_files") == {k: digest(v) for k, v in files.items()}
            and (
                (
                    approval.get("scope") == "source-only"
                    and approval.get("source_tree_verified") is True
                    and approval.get("binary_distribution") is False
                    and approval.get("source_archives_verified") is not True
                    and approval.get("source_review_sha256")
                    == digest(json.dumps(approval["complete_files"], sort_keys=True).encode())
                )
                or (
                    approval.get("scope") != "source-only"
                    and approval.get("source_archives_verified") is True
                )
            )
            and any(
                x["source"] == "LICENSE" and x.get("role") == "verbatim-notice"
                for x in approval["files"]
            ),
            "incomplete source distribution",
        )
    ordinary(out)
    out.mkdir(exist_ok=False)
    for name, data in files.items():
        p = out / name
        p.parent.mkdir(parents=True, exist_ok=True)
        ordinary(p)
        with p.open("xb") as f:
            f.write(data)
    result = {n: digest((out / n).read_bytes()) for n in files}
    require(result == {n: digest(data) for n, data in files.items()}, "export changed")
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("repo", type=Path)
    p.add_argument("commit")
    p.add_argument("receipt", type=Path)
    p.add_argument("--approval", type=Path)
    p.add_argument("--out", type=Path)
    a = p.parse_args()
    require(bool(a.out) == bool(a.approval), "approval and out required together")
    require(not a.receipt.exists(), "receipt exists")
    entries = inventory(a.repo, a.commit)
    if a.approval:
        raw = a.approval.read_bytes()
        result = dict(
            type="source-only-export" if json.loads(raw).get("scope") == "source-only" else "export",
            commit=a.commit,
            approval_sha256=digest(raw),
            files=export(entries, json.loads(raw), a.out),
        )
    else:
        for e in entries:
            e.pop("data", None)
            e["decision"] = "pending"
        result = dict(type="review", files=entries)
    with a.receipt.open("x", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
