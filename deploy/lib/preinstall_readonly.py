"""安装前只读集成预检（纯内存，未接入安装器）。

只从**已验签的同一份包字节**中读取四个固定成员，再串：
1. 外部验签 receipt + 同一受控制品字节 + 包外批准策略；
2. 包内 VERSION/SHA256SUMS 与三文件内容；
3. VERSION.source_commit == receipt.source_commit == policy.expected_source_commit。

不解包写宿主、不执行制品、不安装、不回滚。
"""

import gzip
import hashlib
import io
import tarfile
import zlib

from verify_manifest import parse_version, verify as verify_manifest
from verify_release_provenance import verify_release

PACKAGE_MEMBERS = (
    "bin/astrbot-deploy",
    "lib/deploy.py",
    "lib/SHA256SUMS",
    "lib/VERSION",
)
MEMBER_LIMITS = {
    "bin/astrbot-deploy": 64 * 1024,
    "lib/deploy.py": 1024 * 1024,
    "lib/SHA256SUMS": 16 * 1024,
    "lib/VERSION": 4096,
}
MAX_TOTAL = 1024 * 1024
MAX_COMPRESSED = 4 * 1024 * 1024
MAX_DECOMPRESSED = 2 * 1024 * 1024


def _decompress_bounded(artifact_bytes):
    if len(artifact_bytes) > MAX_COMPRESSED:
        return None, "package_compressed_too_large"
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(artifact_bytes)) as handle:
            data = handle.read(MAX_DECOMPRESSED + 1)
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error):
        return None, "package_invalid"
    if len(data) > MAX_DECOMPRESSED:
        return None, "package_decompressed_too_large"
    return data, None


def extract_package_members(artifact_bytes):
    """仅内存、有界读取四成员；返回 (contents, reason)。"""
    raw, reason = _decompress_bounded(artifact_bytes)
    if reason is not None:
        return None, reason
    try:
        archive = tarfile.open(fileobj=io.BytesIO(raw), mode="r:")
    except (tarfile.TarError, OSError):
        return None, "package_invalid"
    try:
        members = archive.getmembers()
        if len(members) != len(PACKAGE_MEMBERS):
            return None, "member_set"
        seen = {}
        for member in members:
            name = member.name
            if (
                name.startswith("/")
                or name.startswith("./")
                or "\\" in name
                or ".." in name.split("/")
                or name not in PACKAGE_MEMBERS
            ):
                return None, "member_path"
            if name in seen:
                return None, "member_duplicate"
            if not member.isreg():
                return None, "member_type"
            if member.size < 0 or member.size > MEMBER_LIMITS[name]:
                return None, "member_size"
            seen[name] = member
        if set(seen) != set(PACKAGE_MEMBERS):
            return None, "member_set"

        contents = {}
        total = 0
        for name in PACKAGE_MEMBERS:
            member = seen[name]
            handle = archive.extractfile(member)
            if handle is None:
                return None, "member_type"
            try:
                data = handle.read(member.size)
            except (OSError, EOFError):
                return None, "package_invalid"
            if len(data) != member.size:
                return None, "member_size"
            total += len(data)
            if total > MAX_TOTAL:
                return None, "member_size"
            contents[name] = data
        return contents, None
    except (tarfile.TarError, OSError, EOFError, KeyError):
        return None, "package_invalid"
    finally:
        archive.close()


def preinstall_check(
    artifact_bytes,
    artifact_name,
    receipt,
    policy,
):
    """返回 (ok, reason, detail)；只使用包内四成员。"""
    if receipt is None:
        return False, "receipt_missing", None

    ok, reason = verify_release(artifact_bytes, receipt, policy)
    if not ok:
        return False, reason, None

    contents, reason = extract_package_members(artifact_bytes)
    if reason is not None:
        return False, reason, None

    version_bytes = contents["lib/VERSION"]
    sums_bytes = contents["lib/SHA256SUMS"]
    files = {
        "bin/astrbot-deploy": contents["bin/astrbot-deploy"],
        "lib/deploy.py": contents["lib/deploy.py"],
        "lib/VERSION": version_bytes,
    }
    ok, reason = verify_manifest(version_bytes, sums_bytes, files)
    if not ok:
        return False, reason, None

    version, reason = parse_version(version_bytes)
    if reason is not None:
        return False, reason, None
    if version["source_commit"] != receipt["source_commit"]:
        return False, "version_commit_mismatch", None
    if version["source_commit"] != policy.expected_source_commit:
        return False, "policy_commit_mismatch", None

    return (
        True,
        "ok",
        {
            "artifact_sha256": hashlib.sha256(artifact_bytes).hexdigest(),
            "artifact_name": artifact_name,
            "semver": version["semver"],
            "source_commit": version["source_commit"],
            "verifier": receipt["verifier"],
            "verifier_version": receipt["verifier_version"],
            "sums_sha256": hashlib.sha256(sums_bytes).hexdigest(),
        },
    )
