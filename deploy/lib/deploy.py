"""astrbot-deploy v59 首批候选：入口参数、只读探测与安全拒绝。

契约来源：
- 部署脚本整改设计 v46 §六/§七（继承 v45）
- v41 设计 §2.1（祖先逐级 root:root、非符号链接、无组/其他写、安装根 0755，
  以目录描述符锚定；未冻结的普通祖先不核精确 mode）
- v45 设计 §六/§十（退出码、stdout 单行 JSON）
- v46 测试矩阵 T0a-01..04/10、T0B-06/07/08/09/12/14/15
边界：只读；不实现状态变更；VERSION/SHA 摘要规则（U-01/U-02）未冻结，
因此本批 selfcheck 没有成功出口，只按前置失败口径返回。
"""

import json
import os
import platform
import stat
import sys

EXIT_USAGE = 2
EXIT_PREFLIGHT_FAILED = 10

OUTCOME_USAGE = "usage"
OUTCOME_PREFLIGHT_FAILED = "preflight_failed"

REASON_USAGE = "usage"
REASON_DIRECT_CALL = "direct_call_requires_flags"
REASON_PLATFORM = "platform_unsupported"
REASON_CGROUP = "cgroup_unavailable"
REASON_INSTALL_MISSING = "install_tree_missing"
REASON_UNTRUSTED = "ancestor_untrusted"
REASON_MODE = "mode_invalid"
REASON_PREFLIGHT_INCOMPLETE = "preflight_failed"
REASON_ROOT = "preflight_failed"

MIN_KERNEL = (5, 4)
PYTHON_MIN = (3, 9)
PYTHON_MAX = (3, 12)
INSTALL_ROOT = "/opt/astrbot-deploy"

UNIMPLEMENTED_VERBS = frozenset({
    "run",
    "status",
    "recover",
    "abort",
    "installer",
    "install",
    "upgrade",
    "rollback",
})

# 冻结条款要求的祖先链：/ → opt → astrbot-deploy → lib|bin → 末级文件。
CHAIN_DIRS = (
    "/",
    "opt",
    "opt/astrbot-deploy",
    "opt/astrbot-deploy/lib",
    "opt/astrbot-deploy/bin",
)
# 仅明确冻结的节点核精确 mode；普通祖先只核安全权限（root:root、非链接、无组/写）。
FROZEN_DIR_MODES = {"opt/astrbot-deploy": 0o755}
CHAIN_FILES = (
    ("opt/astrbot-deploy/bin/astrbot-deploy", 0o755),
    ("opt/astrbot-deploy/lib/deploy.py", 0o644),
    ("opt/astrbot-deploy/lib/SHA256SUMS", 0o644),
    ("opt/astrbot-deploy/lib/VERSION", 0o644),
)
FILE_MODES = dict(CHAIN_FILES)

O_DIR = getattr(os, "O_DIRECTORY", 0)
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
O_PATH = getattr(os, "O_PATH", None)


class Entry:
    """祖先链/末级文件的可注入快照。

    anchored=True 仅当该级由目录/元数据描述符打开，并与其 fstatat 结果
    dev/ino 一致；普通末级 lstat 不得标成 anchored。
    """

    def __init__(self, rel, kind, mode, uid, gid, is_symlink, anchored):
        self.rel = rel
        self.kind = kind
        self.mode = mode
        self.uid = uid
        self.gid = gid
        self.is_symlink = is_symlink
        self.anchored = anchored


def _entry_from_stat(rel, st, anchored, kind=None):
    if kind is None:
        if stat.S_ISLNK(st.st_mode):
            kind = "symlink"
        elif stat.S_ISDIR(st.st_mode):
            kind = "dir"
        elif stat.S_ISREG(st.st_mode):
            kind = "file"
        else:
            kind = "other"
    return Entry(
        rel,
        kind,
        stat.S_IMODE(st.st_mode),
        st.st_uid,
        st.st_gid,
        kind == "symlink",
        anchored,
    )


def _close(fd):
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
        pass


def _is_missing(exc):
    return isinstance(exc, FileNotFoundError) or getattr(exc, "errno", None) == 2


def _error_entry(rel, exc):
    """仅真正缺失用 missing；符号链接/权限/类型错误保持拒绝分类。"""
    kind = "missing" if _is_missing(exc) else "error"
    return Entry(rel, kind, 0, -1, -1, False, False)


def _safe_stat(parent_fd, name):
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return None


def _same_identity(name_st, fd_st):
    return name_st is not None and (
        (name_st.st_dev, name_st.st_ino) == (fd_st.st_dev, fd_st.st_ino)
    )


def _dir_ok(rel, entry):
    if entry.kind != "dir" or entry.is_symlink:
        return False
    if not entry.anchored:
        return False
    if entry.uid != 0 or entry.gid != 0:
        return False
    if entry.mode & 0o022:
        return False
    frozen = FROZEN_DIR_MODES.get(rel)
    if frozen is not None and entry.mode != frozen:
        return False
    return True


def _file_ok(entry, want_mode):
    if entry.kind != "file" or entry.is_symlink:
        return False
    if not entry.anchored:
        return False
    if entry.uid != 0 or entry.gid != 0:
        return False
    if entry.mode & 0o022:
        return False
    return entry.mode == want_mode


def collect_chain(root=INSTALL_ROOT):
    """Linux：从 / 逐级用元数据句柄（O_PATH）打开并核对；每级可信后才下探。

    - 目录：O_PATH|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC 打开，fstat 后与
      fstatat(name, AT_SYMLINK_NOFOLLOW) 的 dev/ino 比对；不可信立即停止。
    - 末级：O_PATH|O_NOFOLLOW|O_CLOEXEC 打开核对类型/身份/权限，不使用
      可能阻塞的 O_RDONLY 读取。O_PATH 不可用则拒绝，不静默退回。
    - 所有失败出口明确关闭已开 fd。
    """
    if sys.platform != "linux":
        return []

    entries = []
    parts = [part for part in root.strip("/").split("/") if part]
    if O_PATH is None:
        return [_error_entry("/", OSError(95, "O_PATH unavailable"))]

    fd = None
    try:
        try:
            fd = os.open("/", O_PATH | O_DIR | O_NOFOLLOW | O_CLOEXEC)
        except OSError as exc:
            return [_error_entry("/", exc)]
        try:
            root_st = os.fstat(fd)
        except OSError as exc:
            return [_error_entry("/", exc)]
        root_entry = _entry_from_stat("/", root_st, True)
        entries.append(root_entry)
        if not _dir_ok("/", root_entry):
            return entries

        for index, part in enumerate(parts, start=1):
            rel = "/".join(parts[:index])
            child = None
            try:
                try:
                    child = os.open(
                        part,
                        O_PATH | O_DIR | O_NOFOLLOW | O_CLOEXEC,
                        dir_fd=fd,
                    )
                except OSError as exc:
                    entries.append(_error_entry(rel, exc))
                    return entries
                try:
                    st = os.fstat(child)
                except OSError as exc:
                    entries.append(_error_entry(rel, exc))
                    return entries
                name_st = _safe_stat(fd, part)
                anchored = _same_identity(name_st, st) and not stat.S_ISLNK(st.st_mode)
                entry = _entry_from_stat(rel, st, anchored)
                entries.append(entry)
                if not _dir_ok(rel, entry):
                    return entries
            finally:
                _close(fd)
                fd = child

        for leaf_dir, leaf_names in (
            ("lib", ("deploy.py", "SHA256SUMS", "VERSION")),
            ("bin", ("astrbot-deploy",)),
        ):
            rel_dir = "opt/astrbot-deploy/%s" % leaf_dir
            child = None
            try:
                try:
                    child = os.open(
                        leaf_dir,
                        O_PATH | O_DIR | O_NOFOLLOW | O_CLOEXEC,
                        dir_fd=fd,
                    )
                except OSError as exc:
                    entries.append(_error_entry(rel_dir, exc))
                    return entries
                try:
                    st = os.fstat(child)
                except OSError as exc:
                    entries.append(_error_entry(rel_dir, exc))
                    return entries
                name_st = _safe_stat(fd, leaf_dir)
                dir_anchored = _same_identity(name_st, st) and not stat.S_ISLNK(
                    st.st_mode
                )
                dir_entry = _entry_from_stat(rel_dir, st, dir_anchored)
                entries.append(dir_entry)
                if not _dir_ok(rel_dir, dir_entry):
                    return entries

                for leaf_name in leaf_names:
                    rel = "%s/%s" % (rel_dir, leaf_name)
                    leaf_fd = None
                    try:
                        try:
                            leaf_fd = os.open(
                                leaf_name,
                                O_PATH | O_NOFOLLOW | O_CLOEXEC,
                                dir_fd=child,
                            )
                        except OSError as exc:
                            entries.append(_error_entry(rel, exc))
                            return entries
                        try:
                            leaf_st = os.fstat(leaf_fd)
                        except OSError as exc:
                            entries.append(_error_entry(rel, exc))
                            return entries
                        leaf_name_st = _safe_stat(child, leaf_name)
                        leaf_anchored = dir_anchored and _same_identity(
                            leaf_name_st, leaf_st
                        )
                        leaf_entry = _entry_from_stat(rel, leaf_st, leaf_anchored)
                        entries.append(leaf_entry)
                        if not _file_ok(leaf_entry, FILE_MODES[rel]):
                            return entries
                    finally:
                        _close(leaf_fd)
            finally:
                _close(child)
    finally:
        _close(fd)
    return entries


class Facts:
    """只读环境事实；测试可注入。"""

    def __init__(
        self,
        platform_name,
        kernel_release,
        python_version,
        word_bits,
        implementation,
        cgroup_v2,
        euid,
        test_sentinel,
        prod_root_present,
        chain_entries,
    ):
        self.platform_name = platform_name
        self.kernel_release = kernel_release
        self.python_version = python_version
        self.word_bits = word_bits
        self.implementation = implementation
        self.cgroup_v2 = cgroup_v2
        self.euid = euid
        self.test_sentinel = test_sentinel
        self.prod_root_present = prod_root_present
        self.chain_entries = chain_entries

    @classmethod
    def collect(cls):
        return cls(
            platform_name=sys.platform,
            kernel_release=platform.release(),
            python_version=tuple(sys.version_info[:3]),
            word_bits=64 if sys.maxsize > 2**32 else 32,
            implementation=getattr(sys.implementation, "name", "unknown"),
            cgroup_v2=(
                os.path.exists("/sys/fs/cgroup/cgroup.controllers")
                and os.path.exists("/sys/fs/cgroup/cgroup.procs")
            ),
            euid=os.geteuid() if hasattr(os, "geteuid") else None,
            test_sentinel=os.path.exists("/run/deploy-test-vm"),
            prod_root_present=os.path.exists("/opt/astrbot"),
            chain_entries=collect_chain(),
        )


def invocation_ok(flags):
    """T0B-08/09：必须以 python -I -S -B 直调。"""
    return (
        flags.isolated == 1
        and flags.no_site == 1
        and flags.dont_write_bytecode == 1
    )


def parse_kernel(release):
    parts = []
    for item in release.split("."):
        digits = ""
        for char in item:
            if char.isdigit():
                digits += char
            else:
                break
        if digits == "":
            break
        parts.append(int(digits))
        if len(parts) == 2:
            break
    while len(parts) < 2:
        parts.append(0)
    return tuple(parts)


def platform_failure(facts):
    """返回首个平台类失败原因；全部通过返回 None。"""
    if facts.platform_name != "linux":
        return REASON_PLATFORM
    if parse_kernel(facts.kernel_release) < MIN_KERNEL:
        return REASON_PLATFORM
    if facts.implementation != "cpython":
        return REASON_PLATFORM
    major_minor = tuple(facts.python_version[:2])
    if major_minor < PYTHON_MIN or major_minor > PYTHON_MAX:
        return REASON_PLATFORM
    if facts.word_bits != 64:
        return REASON_PLATFORM
    return None


def chain_failure(entries):
    """祖先链 + 末级文件的只读信任校验（防御性复核）。"""
    by_rel = {entry.rel: entry for entry in entries}

    for rel in CHAIN_DIRS:
        entry = by_rel.get(rel)
        if entry is None or entry.kind == "missing":
            return REASON_INSTALL_MISSING
        if not _dir_ok(rel, entry):
            if entry.mode & 0o022:
                return REASON_UNTRUSTED
            frozen = FROZEN_DIR_MODES.get(rel)
            if frozen is not None and entry.mode != frozen:
                return REASON_MODE
            return REASON_UNTRUSTED

    for rel, want_mode in CHAIN_FILES:
        entry = by_rel.get(rel)
        if entry is None or entry.kind == "missing":
            return REASON_INSTALL_MISSING
        if not _file_ok(entry, want_mode):
            if entry.kind != "file" or entry.is_symlink or not entry.anchored:
                return REASON_UNTRUSTED
            if entry.uid != 0 or entry.gid != 0 or (entry.mode & 0o022):
                return REASON_UNTRUSTED
            return REASON_MODE
    return None


def preflight_failure(facts):
    reason = platform_failure(facts)
    if reason is not None:
        return reason
    if facts.euid != 0:
        # 冻结条款要求 helper 以 root 运行；未冻结非 root 的专用 reason。
        return REASON_ROOT
    if not facts.cgroup_v2:
        return REASON_CGROUP
    return chain_failure(facts.chain_entries)


def emit(out, exit_code, outcome, reason):
    payload = {
        "v": 1,
        "exit": exit_code,
        "outcome": outcome,
        "attempt_id": None,
        "reason": reason,
    }
    out.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
    out.flush()


def describe(facts, err):
    """自检明细只走 stderr，不进 stdout 协议 JSON。"""
    err.write("platform=%s\n" % facts.platform_name)
    err.write("kernel=%s\n" % facts.kernel_release)
    err.write("implementation=%s\n" % facts.implementation)
    err.write("python=%s.%s.%s\n" % facts.python_version)
    err.write("word_bits=%s\n" % facts.word_bits)
    err.write("cgroup_v2=%s\n" % ("true" if facts.cgroup_v2 else "false"))
    err.write("euid=%s\n" % facts.euid)
    err.write("root_required=%s\n" % ("false" if facts.euid == 0 else "true"))
    err.write("test_sentinel=%s\n" % ("true" if facts.test_sentinel else "false"))
    err.write("prod_root_present=%s\n" % ("true" if facts.prod_root_present else "false"))
    err.write("chain_entries=%s\n" % len(facts.chain_entries))
    err.write("a0_blocked=true\n")
    err.write("version_sha_checks=not_frozen\n")


def main(argv, facts=None, flags=None, out=None, err=None):
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    facts = Facts.collect() if facts is None else facts
    flags = sys.flags if flags is None else flags

    if not invocation_ok(flags):
        emit(out, EXIT_PREFLIGHT_FAILED, OUTCOME_PREFLIGHT_FAILED, REASON_DIRECT_CALL)
        return EXIT_PREFLIGHT_FAILED

    if len(argv) != 1:
        err.write("refused: first batch supports only: selfcheck\n")
        emit(out, EXIT_USAGE, OUTCOME_USAGE, REASON_USAGE)
        return EXIT_USAGE

    verb = argv[0]
    if verb != "selfcheck":
        if verb in UNIMPLEMENTED_VERBS:
            err.write("refused: verb not implemented in first batch: %s\n" % verb)
        else:
            err.write("refused: unknown verb: %s\n" % verb)
        emit(out, EXIT_USAGE, OUTCOME_USAGE, REASON_USAGE)
        return EXIT_USAGE

    describe(facts, err)
    reason = preflight_failure(facts)
    if reason is not None:
        emit(out, EXIT_PREFLIGHT_FAILED, OUTCOME_PREFLIGHT_FAILED, reason)
        return EXIT_PREFLIGHT_FAILED

    # 本批没有成功出口：平台/cgroup/祖先链只是子集，VERSION/SHA 摘要（U-01/U-02）
    # 未冻结，不能宣告完整自检通过。
    err.write("selfcheck_incomplete=version_sha_summary_not_frozen\n")
    emit(
        out,
        EXIT_PREFLIGHT_FAILED,
        OUTCOME_PREFLIGHT_FAILED,
        REASON_PREFLIGHT_INCOMPLETE,
    )
    return EXIT_PREFLIGHT_FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
