"""Offline boundary tests for the native adapter snapshot client."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import hotspot, netprobe


GUID_UPPER = "{5D11F36C-DDDC-4D8F-AF37-3F3C8A1E35F4}"
GUID_LOWER = "5d11f36c-dddc-4d8f-af37-3f3c8a1e35f4"
PNP_PARENT = r"USB\VID_0E8D&PID_7612\000000000"
PNP_WFD = r"{5d624f94-8850-40c3-a3fa-a4fd2080baf3}\vwifimp_wfd\6&30b02e43&1&19"


def _record():
    return {
        "guid": GUID_UPPER,
        "name": "本地连接* 15",
        "description": "Microsoft Wi-Fi Direct Virtual Adapter #4",
        "status": "Up",
        "mac_address": "20-0D-B0-45-23-C3",
        "pnp_device_id": PNP_WFD,
        "parent_device_id": PNP_PARENT,
        "pnp_present": True,
        "pnp_problem": 0,
    }


def _fields(record):
    return {key: record[key] for key in netprobe._FIELDS}


def _snapshot(*records):
    return {"schema": 2, "adapters": list(records)}


def _payload(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


class NativeSnapshotParsingTests(unittest.TestCase):
    def test_valid_snapshot_is_canonicalized_and_drops_extra_fields(self):
        record = _record()
        record["ignored"] = "not part of the inventory contract"
        result = netprobe._parse_snapshot(_payload(_snapshot(record)))
        self.assertEqual(result, {GUID_LOWER: _fields(_record())})
        self.assertEqual(result.health, {GUID_LOWER: {"pnp_present": True, "pnp_problem": 0}})

    def test_health_metadata_accepts_absent_and_nonzero_problem(self):
        record = _record()
        record["pnp_present"] = False
        record["pnp_problem"] = None
        result = netprobe._parse_snapshot(_payload(_snapshot(record)))
        self.assertEqual(result.health[GUID_LOWER], {"pnp_present": False, "pnp_problem": None})
        record["pnp_present"] = True
        record["pnp_problem"] = 22
        result = netprobe._parse_snapshot(_payload(_snapshot(record)))
        self.assertEqual(result.health[GUID_LOWER], {"pnp_present": True, "pnp_problem": 22})

    def test_legacy_schema_one_snapshot_still_accepted_without_health_claim(self):
        record = _fields(_record())
        value = {"schema": 1, "adapters": [_record()]}
        for adapter in value["adapters"]:
            adapter.pop("pnp_present")
            adapter.pop("pnp_problem")
        result = netprobe._parse_snapshot(_payload(value))
        self.assertEqual(result, {GUID_LOWER: record})
        self.assertNotIsInstance(result, netprobe.AdapterInventory)

    def test_schema_two_requires_valid_health_metadata(self):
        for field, bad_values in (
            ("pnp_present", (None, 0, 1, "true", [])),
            ("pnp_problem", (-1, 0x100000000, "0", 2.0, True, [])),
        ):
            for bad in bad_values:
                record = _record()
                record[field] = bad
                with self.subTest(field=field, bad=bad):
                    self.assertIsNone(netprobe._parse_snapshot(_payload(_snapshot(record))))
        for field in ("pnp_present", "pnp_problem"):
            record = _record()
            record.pop(field)
            with self.subTest(missing=field):
                self.assertIsNone(netprobe._parse_snapshot(_payload(_snapshot(record))))

    def test_guid_braces_and_case_are_accepted(self):
        for guid in (GUID_LOWER, GUID_UPPER, "  {" + GUID_LOWER.upper() + "}  "):
            record = _record()
            record["guid"] = guid
            with self.subTest(guid=guid):
                self.assertEqual(netprobe._parse_snapshot(_payload(_snapshot(record))), {GUID_LOWER: _fields(record)})

    def test_schema_version_must_be_supported_integer(self):
        for schema in (0, 3, "1", "2", 1.0, 2.0, True, None):
            value = _snapshot(_record())
            value["schema"] = schema
            with self.subTest(schema=schema):
                self.assertIsNone(netprobe._parse_snapshot(_payload(value)))

    def test_empty_or_oversized_payload_is_not_a_snapshot(self):
        self.assertIsNone(netprobe._parse_snapshot(b""))
        self.assertIsNone(netprobe._parse_snapshot(b" " * (netprobe._MAX_SNAPSHOT_BYTES + 1)))

    def test_non_snapshot_documents_are_rejected(self):
        for value in ([], {}, {"schema": 1}, {"schema": 1, "adapters": {}}, {"schema": 1, "adapters": []}):
            with self.subTest(value=value):
                self.assertIsNone(netprobe._parse_snapshot(payload := _payload(value)))

    def test_non_utf8_and_malformed_json_are_rejected(self):
        for payload in (b"{bad-json", b"\xff\xfe", b"null", b"123", b"\"text\""):
            with self.subTest(payload=payload):
                self.assertIsNone(netprobe._parse_snapshot(payload))

    def test_every_entry_must_have_a_unique_valid_guid(self):
        valid = _record()
        cases = []
        for guid in ("", "not-a-guid", GUID_LOWER + "x", None, 123, "{" + GUID_LOWER.replace("-", "") + "}"):
            bad = _record()
            bad["guid"] = guid
            cases.append([valid, bad])
        cases.append([valid, _record()])  # two spellings of the same GUID
        for records in cases:
            with self.subTest(records=records):
                self.assertIsNone(netprobe._parse_snapshot(_payload(_snapshot(*records))))

    def test_non_object_entries_and_missing_or_non_string_fields_are_rejected(self):
        for bad in ("text", None, [], {k: v for k, v in _record().items() if k != "status"}):
            with self.subTest(bad=bad):
                self.assertIsNone(netprobe._parse_snapshot(_payload(_snapshot(_record(), bad))))
        for field in netprobe._FIELDS:
            for value in (None, 123, [], {}, True):
                record = _record()
                record[field] = value
                with self.subTest(field=field, value=value):
                    self.assertIsNone(netprobe._parse_snapshot(_payload(_snapshot(record))))

    def test_one_malformed_entry_rejects_the_whole_snapshot(self):
        bad = _record()
        bad["name"] = None
        self.assertIsNone(netprobe._parse_snapshot(_payload(_snapshot(_record(), bad))))


class NativeSnapshotLaunchTests(unittest.TestCase):
    def _invoke(self, *, stdout=b"", returncode=0, error=None):
        completed = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=b"")
        patcher = (patch.object(netprobe.subprocess, "run", return_value=completed) if error is None
                   else patch.object(netprobe.subprocess, "run", side_effect=error))
        with patcher as run:
            result = netprobe.query_net_adapters()
        run.assert_called_once()
        args, kwargs = run.call_args
        self.assertEqual(args, ([str(netprobe._probe_path())],))
        self.assertIs(kwargs["check"], False)
        self.assertIs(kwargs["capture_output"], True)
        self.assertEqual(kwargs["timeout"], netprobe._PROBE_TIMEOUT)
        self.assertEqual(kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertNotIn("shell", kwargs)
        return result

    def test_success_returns_validated_mapping(self):
        result = self._invoke(stdout=_payload(_snapshot(_record())))
        self.assertEqual(result, {GUID_LOWER: _fields(_record())})

    def test_nonzero_exit_is_rejected_even_with_valid_json(self):
        self.assertIsNone(self._invoke(stdout=_payload(_snapshot(_record())), returncode=1))

    def test_missing_or_inaccessible_probe_fails_soft(self):
        for error in (FileNotFoundError("probe"), PermissionError("probe")):
            with self.subTest(error=type(error).__name__):
                self.assertIsNone(self._invoke(error=error))

    def test_timeout_fails_soft(self):
        self.assertIsNone(self._invoke(error=subprocess.TimeoutExpired("probe", netprobe._PROBE_TIMEOUT)))

    def test_invalid_output_fails_soft(self):
        self.assertIsNone(self._invoke(stdout=b"{bad"))

    def test_source_and_frozen_probe_locations_are_fixed_to_bundled_helper(self):
        expected = Path(netprobe.__file__).resolve().parent.parent / "native" / "bin" / "canwifi-netprobe.exe"
        self.assertEqual(netprobe._probe_path(), expected)
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", r"C:\bundle\_internal", create=True):
            expected_frozen = Path(sys.executable).resolve().parent / "_internal" / "native" / "canwifi-netprobe.exe"
            self.assertEqual(netprobe._probe_path(), expected_frozen)

    def test_frozen_query_runs_bundled_helper_from_user_writable_directory(self):
        with tempfile.TemporaryDirectory() as install_dir, tempfile.TemporaryDirectory() as extraction_dir:
            installer = Path(install_dir)
            (installer / "writable-check.tmp").write_bytes(b"ok")
            completed = SimpleNamespace(returncode=0, stdout=_payload(_snapshot(_record())), stderr=b"")
            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "executable", str(installer / "canwifi.exe")), \
                 patch.object(sys, "_MEIPASS", extraction_dir, create=True), \
                 patch.object(netprobe.subprocess, "run", return_value=completed) as run:
                result = netprobe.query_net_adapters()
            self.assertIsNotNone(result)
            expected = str(installer.resolve() / "_internal" / "native" / "canwifi-netprobe.exe")
            self.assertEqual(run.call_args.args[0], [expected])
            self.assertNotIn(extraction_dir, run.call_args.args[0][0])
            self.assertTrue((installer / "writable-check.tmp").is_file())


    def test_l13_m0_frozen_probe_must_not_run_from_transient_extraction_dir(self):
        with tempfile.TemporaryDirectory() as install_dir, tempfile.TemporaryDirectory() as extraction_dir:
            executable = Path(install_dir) / "canwifi.exe"
            with patch.object(sys, "frozen", True, create=True), \
                 patch.object(sys, "executable", str(executable), create=True), \
                 patch.object(sys, "_MEIPASS", extraction_dir, create=True):
                resolved = Path(netprobe._probe_path()).resolve()
            self.assertTrue(
                resolved.is_relative_to(Path(install_dir).resolve()),
                f"helper escaped the protected install tree: {resolved}",
            )
            self.assertFalse(resolved.is_relative_to(Path(extraction_dir).resolve()))



class Ipv4ObservationTests(unittest.TestCase):
    def test_prefix_length_requires_a_contiguous_mask(self):
        for mask, expected in ((0xFFFFFFFF, 32), (0xFFFFFF00, 24), (0xFFFFF000, 20), (0xFF000000, 8), (0, 0)):
            with self.subTest(mask=hex(mask)):
                self.assertEqual(netprobe._prefix_length_from_mask(mask), expected)
        for mask in (-1, 0x100000000, 0x00FFFFFF, 0xFFFF00FF, "24", True):
            with self.subTest(invalid=mask), self.assertRaises(ValueError):
                netprobe._prefix_length_from_mask(mask)

    def test_invalid_guid_is_rejected_before_calling_windows_api(self):
        for guid in ("", "not-a-guid", None):
            with self.subTest(guid=guid), self.assertRaises(ValueError):
                netprobe.read_ipv4_addresses(guid)


class HotspotNativeIntegrationTests(unittest.TestCase):
    def test_query_uses_native_mapping_without_starting_powershell(self):
        expected = {GUID_LOWER: _fields(_record())}
        with patch.object(hotspot, "_query_native_net_adapters", return_value=expected), \
             patch.object(hotspot.subprocess, "run", side_effect=AssertionError("PowerShell must not run")):
            self.assertEqual(hotspot._query_net_adapters(), expected)

    def test_query_uses_powershell_when_probe_returns_none(self):
        legacy = [{
            "Name": "WLAN", "Description": "Intel(R) Wi-Fi 6 AX200 160MHz", "Status": "Up",
            "Guid": GUID_UPPER, "MacAddress": "48-68-4A-FF-9C-18", "PnpDeviceId": "pnp", "ParentDeviceId": "",
        }]
        completed = SimpleNamespace(returncode=0, stdout=json.dumps(legacy), stderr="")
        with patch.object(hotspot, "_query_native_net_adapters", return_value=None), \
             patch.object(hotspot.subprocess, "run", return_value=completed) as run:
            result = hotspot._query_net_adapters()
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][0], "powershell.exe")
        self.assertEqual(result, {GUID_LOWER: {
            "name": "WLAN", "description": "Intel(R) Wi-Fi 6 AX200 160MHz", "status": "Up",
            "mac_address": "48-68-4A-FF-9C-18", "pnp_device_id": "pnp", "parent_device_id": "",
        }})


if __name__ == "__main__":
    unittest.main()
