"""VERSION / SHA256SUMS 只读内容验证候选（纯函数，未接入 wrapper）。

本模块只做内存字节校验，不读文件、不写文件、不启动安装/部署路径。
规范子集来自 U-01 提案候选（未冻结），用于离线验证与审查。
"""

import hashlib
import json
import re

EXPECTED_PATHS = (
    "bin/astrbot-deploy",
    "lib/VERSION",
    "lib/deploy.py",
)
VERSION_KEYS = ["v", "semver", "source_commit"]
SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
LINE_RE = re.compile(r"^([0-9a-f]{64})  (\S+)$")
BOM = b"\xef\xbb\xbf"


def _decode(data):
    if data.startswith(BOM):
        return None, "encoding_bom"
    if b"\r" in data:
        return None, "encoding_crlf"
    if not data.endswith(b"\n"):
        return None, "encoding_no_final_lf"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "encoding_utf8"
    return text, None


class _Pairs(list):
    """object_pairs_hook 标记，保留键序并可检出重复键。"""


def parse_version(data):
    """返回 (dict, None) 或 (None, reason)。"""
    text, reason = _decode(data)
    if reason is not None:
        return None, reason
    body = text[:-1]
    if "\n" in body:
        return None, "version_multiline"
    try:
        pairs = json.loads(body, object_pairs_hook=_Pairs)
    except (ValueError, TypeError):
        return None, "version_json"
    if not isinstance(pairs, _Pairs):
        return None, "version_json"
    names = [name for name, _ in pairs]
    if len(names) != len(set(names)):
        return None, "version_keys"
    if names != VERSION_KEYS:
        return None, "version_keys"
    values = dict(pairs)
    if type(values["v"]) is not int or values["v"] != 1:
        return None, "version_schema"
    semver = values["semver"]
    commit = values["source_commit"]
    if not isinstance(semver, str) or SEMVER_RE.fullmatch(semver) is None:
        return None, "version_semver"
    if not isinstance(commit, str) or COMMIT_RE.fullmatch(commit) is None:
        return None, "version_commit"
    return {"v": 1, "semver": semver, "source_commit": commit}, None


def parse_sums(data):
    """返回 ([(digest, path)], None) 或 (None, reason)。"""
    text, reason = _decode(data)
    if reason is not None:
        return None, reason
    body = text[:-1]
    if body == "":
        return None, "sums_empty"
    lines = body.split("\n")
    if len(lines) != 3:
        return None, "sums_count"
    entries = []
    for line in lines:
        match = LINE_RE.match(line)
        if match is None:
            return None, "sums_line_format"
        entries.append((match.group(1), match.group(2)))
    paths = [path for _, path in entries]
    if len(set(paths)) != len(paths):
        return None, "sums_duplicate"
    if set(paths) != set(EXPECTED_PATHS):
        return None, "sums_path_set"
    expected_order = sorted(EXPECTED_PATHS, key=lambda item: item.encode("utf-8"))
    if paths != expected_order:
        return None, "sums_order"
    return entries, None


def verify(version_bytes, sums_bytes, files):
    """files: {相对路径: 字节}，必须含三个路径；返回 (ok, reason)。"""
    version, reason = parse_version(version_bytes)
    if reason is not None:
        return False, reason
    entries, reason = parse_sums(sums_bytes)
    if reason is not None:
        return False, reason
    digest_by_path = {path: digest for digest, path in entries}

    if hashlib.sha256(version_bytes).hexdigest() != digest_by_path["lib/VERSION"]:
        return False, "version_digest"

    for path in EXPECTED_PATHS:
        if path not in files:
            return False, "file_missing"
        if hashlib.sha256(files[path]).hexdigest() != digest_by_path[path]:
            return False, "file_digest"

    return True, "ok"
