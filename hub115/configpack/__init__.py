# -*- coding: utf-8 -*-
"""
hub115 配置迁移包（hub115.configpack）：
  - 支持主流业务配置、115 主/副账号、Google Drive、本地/SMB/SFTP 挂载、备份规则、目录策略、
    快捷入口与反代播放账号池的安全跨机导出与导入；
  - 零第三方依赖：复用 hub115/vault 的 ChaCha20-Poly1305 AEAD 与标准库 scrypt；
  - 两步式安全导入：上传解密预览 -> 路径替换 / 模块勾选 / 策略预演 -> 自动快照 -> 单事务原子写入与崩溃恢复。
"""

from __future__ import annotations

from .applier import (
    ApplyFailedError,
    RecoveryPendingError,
    StateChangedError,
    apply_plan,
    recover_pending,
    resume_paused_automation,
)
from .codec import (
    MAGIC,
    MAX_PACKAGE_BYTES,
    MAX_PLAIN_BYTES,
    MIN_PASSPHRASE_LEN,
    PackageCorruptError,
    PackageError,
    PackageTooLargeError,
    PassphraseError,
    UnsupportedFormatError,
    decode_package,
    decode_with_key,
    encode_package,
    encode_with_key,
    inspect_header,
)
from .exporter import ExportDecryptError, build_payload, get_inventory
from .planner import ImportOptions, ImportPlan, build_plan, compute_state_fingerprint
from .remap import IdMaps, PathRule, map_path, remap_endpoint, remap_provider
from .schema import ALL_MODULES, MODULE_META, MODULE_ORDER, validate_payload
from .snapshots import (
    MAX_SNAPSHOTS,
    create_snapshot,
    delete_snapshot,
    list_snapshots,
    load_snapshot_payload,
    snapshots_dir,
)

__all__ = [
    "MAGIC",
    "MAX_PACKAGE_BYTES",
    "MAX_PLAIN_BYTES",
    "MIN_PASSPHRASE_LEN",
    "PackageError",
    "PassphraseError",
    "PackageCorruptError",
    "PackageTooLargeError",
    "UnsupportedFormatError",
    "encode_package",
    "decode_package",
    "encode_with_key",
    "decode_with_key",
    "inspect_header",
    "ALL_MODULES",
    "MODULE_ORDER",
    "MODULE_META",
    "validate_payload",
    "IdMaps",
    "PathRule",
    "map_path",
    "remap_endpoint",
    "remap_provider",
    "ExportDecryptError",
    "build_payload",
    "get_inventory",
    "ImportOptions",
    "ImportPlan",
    "compute_state_fingerprint",
    "build_plan",
    "StateChangedError",
    "ApplyFailedError",
    "RecoveryPendingError",
    "recover_pending",
    "apply_plan",
    "resume_paused_automation",
    "MAX_SNAPSHOTS",
    "snapshots_dir",
    "create_snapshot",
    "list_snapshots",
    "load_snapshot_payload",
    "delete_snapshot",
]
