"""版本化的持久恢复记录：系统驱动修改前先落盘，恢复并验证后再删除。

记录只保存恢复驱动设置所需的最小事实（目标、原值、目标值、状态），
不保存热点名称、密码或遥测。文件采用同目录临时文件 + fsync + os.replace
原子替换；每次写入前都解析校验现有文件，损坏或未知版本一律拒绝覆盖。
"""

from __future__ import annotations

import datetime
import json
import os
import uuid
from dataclasses import dataclass
from typing import Optional

RECOVERY_SCHEMA_VERSION = 1
RECORD_VERSION = 1
RECORD_STATUS_PENDING = "pending"
KIND_CHANNEL_MODE = "channel_mode"
KIND_NETWORK_ADDRESS = "network_address"
_KINDS = frozenset({KIND_CHANNEL_MODE, KIND_NETWORK_ADDRESS})
_RECORD_KEYS = frozenset({
    "id", "session_id", "operation_id", "record_version", "status", "kind",
    "adapter_guid", "registry_subkey", "original_exists", "original_value",
    "original_value_type", "intended_exists", "intended_value",
    "intended_value_type", "created_at",
})


class RecoveryRecordError(RuntimeError):
    """恢复记录不可读、损坏、版本不认识或无法原子写入。"""


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_registry_value(value: object) -> bool:
    # 仅接受可无损往返 JSON 的注册表值；其他类型在修改前就拒绝，不能丢失原值。
    return value is None or isinstance(value, str) or _is_int(value)


def _validate_text(name: str, value: object, max_length: int = 128) -> None:
    if not isinstance(value, str) or not value or len(value) > max_length:
        raise RecoveryRecordError(f"恢复记录字段 {name} 非法")


def _validate_value_pair(name: str, exists: object, value: object, value_type: object) -> None:
    if not isinstance(exists, bool):
        raise RecoveryRecordError(f"恢复记录字段 {name}_exists 非法")
    if not _valid_registry_value(value):
        raise RecoveryRecordError(f"恢复记录字段 {name}_value 类型无法安全持久化")
    if exists:
        if not _is_int(value_type) or value_type <= 0:
            raise RecoveryRecordError(f"恢复记录字段 {name}_value_type 非法")
        if value is None:
            raise RecoveryRecordError(f"恢复记录字段 {name}_value 缺失")
    elif value is not None or value_type is not None:
        raise RecoveryRecordError(f"恢复记录字段 {name} 不存在的原值必须为空")


@dataclass(frozen=True)
class RecoveryRecord:
    """一条未完成的驱动修改。status=pending 表示原值尚未被确认恢复或已被接受。"""

    id: str
    session_id: str
    operation_id: str
    record_version: int
    status: str
    kind: str
    adapter_guid: str
    registry_subkey: str
    original_exists: bool
    original_value: object
    original_value_type: Optional[int]
    intended_exists: bool
    intended_value: object
    intended_value_type: Optional[int]
    created_at: str

    def __post_init__(self):
        for name in ("id", "session_id", "operation_id"):
            _validate_text(name, getattr(self, name), 64)
        _validate_text("created_at", self.created_at, 64)
        if not _is_int(self.record_version) or self.record_version != RECORD_VERSION:
            raise RecoveryRecordError("恢复记录版本不认识")
        if self.status != RECORD_STATUS_PENDING:
            raise RecoveryRecordError("恢复记录状态不认识")
        if self.kind not in _KINDS:
            raise RecoveryRecordError("恢复记录类型不认识")
        _validate_text("adapter_guid", self.adapter_guid, 64)
        try:
            if str(uuid.UUID(self.adapter_guid)).lower() != self.adapter_guid:
                raise ValueError
        except (ValueError, TypeError, AttributeError) as exc:
            raise RecoveryRecordError("恢复记录目标网卡标识非法") from exc
        if not isinstance(self.registry_subkey, str) or not self.registry_subkey.isdigit():
            raise RecoveryRecordError("恢复记录注册表子键非法")
        _validate_value_pair("original", self.original_exists, self.original_value, self.original_value_type)
        _validate_value_pair("intended", self.intended_exists, self.intended_value, self.intended_value_type)
        if self.intended_exists is not True:
            raise RecoveryRecordError("恢复记录的修改目标必须存在")

    def to_dict(self) -> dict:
        return {name: getattr(self, name) for name in sorted(_RECORD_KEYS)}

    @classmethod
    def from_dict(cls, raw: object) -> "RecoveryRecord":
        if not isinstance(raw, dict) or set(raw) != _RECORD_KEYS:
            raise RecoveryRecordError("恢复记录字段集合与版本契约不一致")
        return cls(**raw)


def new_recovery_record(
    *,
    kind: str,
    adapter_guid: str,
    registry_subkey: str,
    original_exists: bool,
    original_value: object,
    original_value_type: Optional[int],
    intended_value: object,
    intended_value_type: int,
) -> RecoveryRecord:
    """生成新的未完成记录；会话/操作标识使用随机 UUID，绝不由界面或名称推导。"""
    return RecoveryRecord(
        id=uuid.uuid4().hex,
        session_id=uuid.uuid4().hex,
        operation_id=uuid.uuid4().hex,
        record_version=RECORD_VERSION,
        status=RECORD_STATUS_PENDING,
        kind=kind,
        adapter_guid=str(adapter_guid).lower(),
        registry_subkey=str(registry_subkey),
        original_exists=original_exists,
        original_value=original_value,
        original_value_type=original_value_type,
        intended_exists=True,
        intended_value=intended_value,
        intended_value_type=intended_value_type,
        created_at=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    )


def _parse_payload(text: str) -> tuple[RecoveryRecord, ...]:
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise RecoveryRecordError("恢复记录文件不是合法 JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "records"}:
        raise RecoveryRecordError("恢复记录文件顶层结构非法")
    version = payload["schema_version"]
    if not _is_int(version) or version != RECOVERY_SCHEMA_VERSION:
        raise RecoveryRecordError("恢复记录文件版本不认识")
    raw_records = payload["records"]
    if not isinstance(raw_records, list):
        raise RecoveryRecordError("恢复记录列表结构非法")
    records = tuple(RecoveryRecord.from_dict(item) for item in raw_records)
    ids = [record.id for record in records]
    if len(set(ids)) != len(ids):
        raise RecoveryRecordError("恢复记录存在重复标识")
    return records


def _serialize(records: tuple[RecoveryRecord, ...]) -> str:
    payload = {
        "schema_version": RECOVERY_SCHEMA_VERSION,
        "records": [record.to_dict() for record in records],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class RecoveryRecordStore:
    """单文件版本化恢复记录。所有写入先校验现有内容，再原子替换并回读。"""

    def __init__(self, path: str):
        if not isinstance(path, str) or not path:
            raise RecoveryRecordError("恢复记录路径为空")
        self.path = path

    def _read_file(self, path: str) -> tuple[RecoveryRecord, ...]:
        try:
            with open(path, "r", encoding="utf-8") as stream:
                text = stream.read()
        except FileNotFoundError:
            return ()
        except OSError as exc:
            raise RecoveryRecordError("无法读取驱动恢复记录，不能确认是否有未完成的系统修改") from exc
        return _parse_payload(text)

    def load(self) -> tuple[RecoveryRecord, ...]:
        return self._read_file(self.path)

    def _save(self, records: tuple[RecoveryRecord, ...]) -> None:
        text = _serialize(records)
        directory = os.path.dirname(os.path.abspath(self.path))
        temporary = self.path + f".tmp-{os.getpid()}-{uuid.uuid4().hex}"
        try:
            os.makedirs(directory, exist_ok=True)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
                    stream.write(text)
                    stream.flush()
                    os.fsync(stream.fileno())
            except Exception:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
                raise
            with open(temporary, "r", encoding="utf-8") as check:
                if _parse_payload(check.read()) != records:
                    raise RecoveryRecordError("恢复记录临时文件回读校验失败")
            os.replace(temporary, self.path)
            if self._read_file(self.path) != records:
                raise RecoveryRecordError("恢复记录原子替换后回读校验失败")
        except RecoveryRecordError:
            raise
        except (OSError, TypeError, ValueError) as exc:
            raise RecoveryRecordError("无法原子写入驱动恢复记录，未进行驱动修改") from exc
        finally:
            try:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            except OSError:
                pass

    def upsert(self, record: RecoveryRecord) -> None:
        if not isinstance(record, RecoveryRecord):
            raise RecoveryRecordError("只能保存恢复记录对象")
        existing = self.load()
        records = tuple(item for item in existing if item.id != record.id) + (record,)
        self._save(records)

    def remove(self, record_id: str) -> bool:
        existing = self.load()
        records = tuple(item for item in existing if item.id != record_id)
        if len(records) == len(existing):
            return False
        self._save(records)
        return True

    def remove_matching(self, *, kind: str, adapter_guid: str, registry_subkey: str) -> int:
        existing = self.load()
        target_guid = str(adapter_guid).lower()
        records = tuple(item for item in existing if not (
            item.kind == kind and item.adapter_guid == target_guid and item.registry_subkey == str(registry_subkey)
        ))
        removed = len(existing) - len(records)
        if removed:
            self._save(records)
        return removed
