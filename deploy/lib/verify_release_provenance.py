"""发布来源证明验证候选（纯策略校验，未接入）。

原则：
- 期望摘要必须来自独立、已认证的签名或构建证明（由成熟校验器产出 receipt）；
- 包内 SHA256SUMS 只证明内部一致性，**不能**作信任根；
- 本模块不实现密码学、不调用外部进程，只校验“成熟校验器 receipt + 策略 + 制品摘要”。

任何失败都在打开安装路径之前返回，不产生副作用。
"""

import hashlib

VERIFIERS = ("gh-attestation", "cosign", "slsa-verifier")
TRUST_ROOTS = ("sigstore-public", "github-oidc")
REQUIRED_RECEIPT_KEYS = (
    "verifier",
    "verifier_version",
    "verified",
    "trust_root",
    "identity",
    "issuer",
    "repository",
    "workflow",
    "source_commit",
    "artifact_sha256",
    "signature_scope",
)


class Policy:
    def __init__(
        self,
        expected_identity,
        expected_issuer,
        expected_repository,
        expected_workflow,
        expected_source_commit,
        allowed_verifiers=VERIFIERS,
        allowed_trust_roots=TRUST_ROOTS,
    ):
        self.expected_identity = expected_identity
        self.expected_issuer = expected_issuer
        self.expected_repository = expected_repository
        self.expected_workflow = expected_workflow
        self.expected_source_commit = expected_source_commit
        self.allowed_verifiers = tuple(allowed_verifiers)
        self.allowed_trust_roots = tuple(allowed_trust_roots)


def artifact_digest(artifact_bytes):
    return hashlib.sha256(artifact_bytes).hexdigest()


def _schema_ok(receipt):
    if not isinstance(receipt, dict):
        return False
    if set(receipt.keys()) != set(REQUIRED_RECEIPT_KEYS):
        return False
    if not isinstance(receipt["verified"], bool):
        return False
    for key in REQUIRED_RECEIPT_KEYS:
        if key == "verified":
            continue
        if not isinstance(receipt[key], str) or receipt[key] == "":
            return False
    return True


def verify_release(artifact_bytes, receipt, policy):
    """返回 (ok, reason)。失败即拒绝，调用方不得打开安装路径。"""
    if receipt is None:
        return False, "receipt_missing"
    if not _schema_ok(receipt):
        return False, "receipt_schema"

    if receipt["trust_root"] in ("package", "artifact", "self-signed"):
        return False, "embedded_or_self_signed_trust_root"
    if receipt["verifier"] not in policy.allowed_verifiers:
        return False, "verifier_unknown"
    if receipt["trust_root"] not in policy.allowed_trust_roots:
        return False, "trust_root_untrusted"
    if receipt["verified"] is not True:
        return False, "not_verified"
    if receipt["signature_scope"] != "artifact":
        return False, "signature_scope_invalid"

    if receipt["identity"] != policy.expected_identity:
        return False, "identity_mismatch"
    if receipt["issuer"] != policy.expected_issuer:
        return False, "issuer_mismatch"
    if receipt["repository"] != policy.expected_repository:
        return False, "repository_mismatch"
    if receipt["workflow"] != policy.expected_workflow:
        return False, "workflow_mismatch"
    if receipt["source_commit"] != policy.expected_source_commit:
        return False, "source_commit_mismatch"

    if receipt["artifact_sha256"] != artifact_digest(artifact_bytes):
        return False, "artifact_digest_mismatch"
    return True, "ok"


def manifest_only_note():
    """明确：包内 SHA256SUMS 只能做内部一致性校验，不能授权安装。"""
    return "manifest_internal_consistency_only"
