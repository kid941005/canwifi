"""core.recovery 的离线契约测试：版本化、严格校验、原子替换与失败保留。"""

import dataclasses
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from core import recovery
from core.recovery import RecoveryRecordError, RecoveryRecordStore


USB_ID = "5d11f36c-dddc-4d8f-af37-3f3c8a1e35f4"


def make_record(**overrides):
    values = {
        "kind": recovery.KIND_CHANNEL_MODE,
        "adapter_guid": USB_ID,
        "registry_subkey": "0015",
        "original_exists": True,
        "original_value": 1,
        "original_value_type": 1,
        "intended_value": 2,
        "intended_value_type": 1,
    }
    values.update(overrides)
    return recovery.new_recovery_record(**values)


class RecoveryRecordTests(unittest.TestCase):
    def test_new_record_is_pending_versioned_and_only_has_recovery_fields(self):
        first = make_record()
        second = make_record()
        self.assertEqual(first.status, "pending")
        self.assertEqual(first.record_version, recovery.RECORD_VERSION)
        self.assertEqual(first.adapter_guid, USB_ID)
        self.assertNotEqual(first.id, second.id)
        self.assertNotEqual(first.session_id, second.session_id)
        self.assertNotEqual(first.operation_id, second.operation_id)
        self.assertEqual(set(first.to_dict()), {
            "id", "session_id", "operation_id", "record_version", "status", "kind",
            "adapter_guid", "registry_subkey", "original_exists", "original_value",
            "original_value_type", "intended_exists", "intended_value",
            "intended_value_type", "created_at",
        })
        # 恢复记录与遥测/界面配置分离：不允许携带热点名称、密码等字段。
        self.assertNotIn("ssid", first.to_dict())
        self.assertNotIn("passphrase", first.to_dict())

    def test_invalid_versions_types_and_targets_are_rejected(self):
        base = make_record()
        invalid = {
            "record_version": 2,
            "status": "done",
            "kind": "ssid",
            "adapter_guid": "not-a-guid",
            "registry_subkey": "../0015",
            "original_exists": False,  # 原值不存在却仍带值和类型
            "original_value": None,  # 原值存在但缺值
            "original_value_type": 0,
            "original_value_type": True,
            "original_value": {"nested": 1},
            "intended_value": 3.14,
            "intended_value_type": 0,
            "intended_exists": False,
        }
        for field, value in invalid.items():
            with self.subTest(field=field):
                with self.assertRaises(RecoveryRecordError):
                    dataclasses.replace(base, **{field: value})
        with self.assertRaises(RecoveryRecordError):
            make_record(intended_value=None)
        with self.assertRaises(RecoveryRecordError):
            make_record(intended_value=True)
        with self.assertRaises(RecoveryRecordError):
            make_record(intended_value=b"raw")

    def test_absent_original_value_may_only_be_empty(self):
        record = make_record(original_exists=False, original_value=None, original_value_type=None)
        self.assertFalse(record.original_exists)
        self.assertIsNone(record.original_value)
        self.assertIsNone(record.original_value_type)
        for field, value in (("original_value", 0), ("original_value_type", 1)):
            with self.subTest(field=field):
                with self.assertRaises(RecoveryRecordError):
                    dataclasses.replace(record, **{field: value})

    def test_from_dict_requires_exact_key_set(self):
        raw = make_record().to_dict()
        for mutate in (lambda item: item.pop("kind"), lambda item: item.update(extra=1)):
            candidate = dict(raw)
            mutate(candidate)
            with self.assertRaises(RecoveryRecordError):
                recovery.RecoveryRecord.from_dict(candidate)


class RecoveryRecordStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "recovery", "records.json")
        self.store = RecoveryRecordStore(self.path)

    def _read_bytes(self):
        with open(self.path, "rb") as stream:
            return stream.read()

    def _write_raw(self, text):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)

    def test_missing_file_is_empty_and_roundtrip_is_versioned_without_temp_leftovers(self):
        self.assertEqual(self.store.load(), ())
        record = make_record()
        self.store.upsert(record)
        self.assertEqual(self.store.load(), (record,))
        with open(self.path, encoding="utf-8") as stream:
            payload = json.load(stream)
        self.assertEqual(payload, {"schema_version": 1, "records": [record.to_dict()]})
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["records.json"])
        self.assertTrue(self.store.remove(record.id))
        self.assertFalse(self.store.remove(record.id))
        self.assertEqual(self.store.load(), ())

    def test_remove_matching_is_case_insensitive_on_guid_and_scoped_to_target(self):
        channel = make_record()
        mac = make_record(kind=recovery.KIND_NETWORK_ADDRESS, intended_value="021A2B3C4D5E")
        self.store.upsert(channel)
        self.store.upsert(mac)
        self.assertEqual(self.store.remove_matching(
            kind=recovery.KIND_NETWORK_ADDRESS, adapter_guid=USB_ID.upper(), registry_subkey="0015"
        ), 1)
        self.assertEqual(self.store.load(), (channel,))
        self.assertEqual(self.store.remove_matching(
            kind=recovery.KIND_CHANNEL_MODE, adapter_guid="9cf46101-75ba-4520-913d-0b935f2b9408", registry_subkey="0015"
        ), 0)
        self.assertEqual(self.store.load(), (channel,))

    def test_corrupted_or_unknown_files_are_rejected_and_never_overwritten(self):
        valid = make_record().to_dict()
        variants = {
            "not-json": "{broken",
            "unknown-schema": json.dumps({"schema_version": 2, "records": []}),
            "extra-top-level": json.dumps({"schema_version": 1, "records": [], "extra": 1}),
            "duplicate-id": json.dumps({"schema_version": 1, "records": [valid, valid]}),
            "bad-record": json.dumps({"schema_version": 1, "records": [dict(valid, status="done")]}),
            "records-not-list": json.dumps({"schema_version": 1, "records": {}}),
        }
        for name, raw in variants.items():
            with self.subTest(name=name):
                self._write_raw(raw)
                before = self._read_bytes()
                with self.assertRaises(RecoveryRecordError):
                    self.store.load()
                with self.assertRaises(RecoveryRecordError):
                    self.store.upsert(make_record())
                self.assertEqual(self._read_bytes(), before)
                self.assertEqual(os.listdir(os.path.dirname(self.path)), ["records.json"])

    def test_fsync_happens_before_atomic_replace(self):
        events = []
        real_fsync, real_replace = os.fsync, os.replace
        def fsync(fd):
            events.append("fsync")
            return real_fsync(fd)
        def replace(source, target):
            events.append("replace")
            return real_replace(source, target)
        with patch.object(recovery.os, "fsync", side_effect=fsync), patch.object(recovery.os, "replace", side_effect=replace):
            self.store.upsert(make_record())
        self.assertEqual(events, ["fsync", "replace"])

    def test_replace_failure_keeps_previous_file_and_removes_temporary_file(self):
        first = make_record()
        second = make_record(kind=recovery.KIND_NETWORK_ADDRESS, intended_value="021A2B3C4D5E")
        self.store.upsert(first)
        with patch.object(recovery.os, "replace", side_effect=OSError("disk busy")):
            with self.assertRaisesRegex(RecoveryRecordError, "未进行驱动修改"):
                self.store.upsert(second)
        self.assertEqual(self.store.load(), (first,))
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["records.json"])

    def test_post_replace_readback_mismatch_is_reported_and_temporary_file_is_removed(self):
        first = make_record()
        second = make_record(kind=recovery.KIND_NETWORK_ADDRESS, intended_value="021A2B3C4D5E")
        self.store.upsert(first)
        with patch.object(self.store, "_read_file", return_value=(first,)):
            with self.assertRaisesRegex(RecoveryRecordError, "回读校验失败"):
                self.store.upsert(second)
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ["records.json"])
        self.assertEqual(self.store.load(), (first, second))


if __name__ == "__main__":
    unittest.main()
