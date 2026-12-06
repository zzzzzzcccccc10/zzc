#!/usr/bin/env python3
"""从本仓库固定字节构建四文件非生产测试包（可复现候选）。

顺序：VERSION（独立）→ SHA256SUMS（三条）→ tar.gz。
不签名、不生成发布物；build-receipt 只是构建摘要，不是签名。
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import platform
import subprocess
import sys
import tarfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.abspath(os.path.join(HERE, "..", "lib"))
if LIB not in sys.path:
    sys.path.insert(0, LIB)

from preinstall_readonly import (  # noqa: E402
    PACKAGE_MEMBERS,
    extract_package_members,
)
from verify_manifest import parse_version, verify as verify_manifest  # noqa: E402

MEMBERS = (
    ("bin/astrbot-deploy", "deploy/bin/astrbot-deploy", 0o755),
    ("lib/deploy.py", "deploy/lib/deploy.py", 0o644),
    ("lib/SHA256SUMS", None, 0o644),
    ("lib/VERSION", None, 0o644),
)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def version_bytes(semver, source_commit):
    payload = {"v": 1, "semver": semver, "source_commit": source_commit}
    return (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")


def sums_bytes(wrapper, version, deploy):
    lines = [
        sha256(wrapper) + "  bin/astrbot-deploy\n",
        sha256(version) + "  lib/VERSION\n",
        sha256(deploy) + "  lib/deploy.py\n",
    ]
    return "".join(lines).encode("utf-8")


def tar_gz(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            archive.addfile(info, io.BytesIO(data))
    gz = io.BytesIO()
    with gzip.GzipFile(fileobj=gz, mode="wb", compresslevel=9, mtime=0) as handle:
        handle.write(buf.getvalue())
    return gz.getvalue()


def git_blob(repo_root, commit, path):
    """只从指定提交读取 blob；环境不继承 GIT_CONFIG_*。"""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")}
    proc = subprocess.run(
        ["git", "-C", repo_root, "cat-file", "blob", "%s:%s" % (commit, path)],
        capture_output=True,
        env=env,
    )
    if proc.returncode != 0:
        raise SystemExit("git blob unavailable: %s" % path)
    return proc.stdout


def build(repo_root, semver, source_commit):
    if not isinstance(source_commit, str) or len(source_commit) != 40 or any(
        ch not in "0123456789abcdef" for ch in source_commit.lower()
    ):
        raise SystemExit("source_commit must be 40-hex")
    wrapper = git_blob(repo_root, source_commit, "deploy/bin/astrbot-deploy")
    deploy = git_blob(repo_root, source_commit, "deploy/lib/deploy.py")
    version = version_bytes(semver, source_commit)
    sums = sums_bytes(wrapper, version, deploy)
    files = {
        "bin/astrbot-deploy": wrapper,
        "lib/deploy.py": deploy,
        "lib/SHA256SUMS": sums,
        "lib/VERSION": version,
    }
    artifact = tar_gz(
        [
            ("bin/astrbot-deploy", wrapper, 0o755),
            ("lib/deploy.py", deploy, 0o644),
            ("lib/SHA256SUMS", sums, 0o644),
            ("lib/VERSION", version, 0o644),
        ]
    )

    extracted, reason = extract_package_members(artifact)
    if reason is not None:
        raise SystemExit("package invalid: %s" % reason)
    check_files = {
        "bin/astrbot-deploy": extracted["bin/astrbot-deploy"],
        "lib/deploy.py": extracted["lib/deploy.py"],
        "lib/VERSION": extracted["lib/VERSION"],
    }
    ok, reason = verify_manifest(
        extracted["lib/VERSION"], extracted["lib/SHA256SUMS"], check_files
    )
    if not ok:
        raise SystemExit("manifest invalid: %s" % reason)
    parsed, reason = parse_version(extracted["lib/VERSION"])
    if reason is not None or parsed["source_commit"] != source_commit:
        raise SystemExit("version bind failed: %s" % reason)

    receipt = {
        "kind": "non_production_test_candidate",
        "semver": semver,
        "source_commit": source_commit,
        "package_sha256": sha256(artifact),
        "version_sha256": sha256(version),
        "sums_sha256": sha256(sums),
        "members": {name: sha256(files[name]) for name in PACKAGE_MEMBERS},
        "toolchain": {
            "python": platform.python_version(),
            "zlib": zlib.ZLIB_VERSION,
            "gzip_mtime": 0,
            "tar_format": "ustar",
        },
    }
    return artifact, receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description="build non-production test package")
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--semver", required=True)
    parser.add_argument("--source-commit", required=True)
    args = parser.parse_args(argv)
    artifact, receipt = build(args.repo_root, args.semver, args.source_commit)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)) or ".", exist_ok=True)
    with open(args.out, "wb") as handle:
        handle.write(artifact)
    receipt_path = args.out + ".receipt.json"
    with open(receipt_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
