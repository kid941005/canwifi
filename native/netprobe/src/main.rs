//! Read-only adapter inventory for canwifi.
//! Emits a schema-versioned JSON snapshot. It never modifies adapter state.

use serde::Serialize;
use std::collections::HashMap;
use std::ffi::c_void;
use std::io;
use std::mem::size_of;
use std::ptr;
use windows_sys::Win32::Devices::DeviceAndDriverInstallation::{
    CM_Get_DevNode_PropertyW, CM_Get_DevNode_Status, CM_Locate_DevNodeW, CM_LOCATE_DEVNODE_NORMAL, CM_LOCATE_DEVNODE_PHANTOM,
};
use windows_sys::Win32::Devices::Properties::{DEVPKEY_Device_Parent, DEVPROPTYPE};
use windows_sys::Win32::Foundation::{
    ERROR_MORE_DATA, ERROR_SUCCESS, WIN32_ERROR,
};
use windows_sys::Win32::NetworkManagement::IpHelper::{
    FreeMibTable, GetIfTable2, MIB_IF_ROW2, MIB_IF_TABLE2,
};
use windows_sys::Win32::NetworkManagement::Ndis::{
    IfOperStatusDormant, IfOperStatusDown, IfOperStatusLowerLayerDown, IfOperStatusNotPresent,
    IfOperStatusTesting, IfOperStatusUnknown, IfOperStatusUp, NET_IF_ADMIN_STATUS_DOWN,
};
use windows_sys::Win32::System::Registry::{
    RegCloseKey, RegEnumKeyExW, RegOpenKeyExW, RegQueryValueExW, HKEY, HKEY_LOCAL_MACHINE,
    KEY_READ, KEY_WOW64_64KEY, REG_EXPAND_SZ, REG_SZ, REG_VALUE_TYPE,
};

const NETWORK_CLASS: &str = r"SYSTEM\CurrentControlSet\Control\Network\{4d36e972-e325-11ce-bfc1-08002be10318}";
const ADAPTER_CLASS: &str = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e972-e325-11ce-bfc1-08002be10318}";
const SCHEMA_VERSION: u32 = 2;

#[derive(Serialize)]
struct Adapter {
    guid: String,
    name: String,
    description: String,
    status: &'static str,
    mac_address: String,
    pnp_device_id: String,
    parent_device_id: String,
    pnp_present: bool,
    pnp_problem: Option<u32>,
}

#[derive(Serialize)]
struct Inventory {
    schema: u32,
    adapters: Vec<Adapter>,
}

struct OwnedKey(HKEY);

impl Drop for OwnedKey {
    fn drop(&mut self) {
        // All keys are opened by us and must be closed on both success and error.
        unsafe { RegCloseKey(self.0) };
    }
}

fn wide(value: &str) -> Vec<u16> {
    value.encode_utf16().chain(std::iter::once(0)).collect()
}

fn open_key(parent: HKEY, path: &str) -> Result<OwnedKey, String> {
    let path = wide(path);
    let mut key: HKEY = ptr::null_mut();
    let rc = unsafe {
        RegOpenKeyExW(
            parent,
            path.as_ptr(),
            0,
            KEY_READ | KEY_WOW64_64KEY,
            &mut key,
        )
    };
    if rc == ERROR_SUCCESS && !key.is_null() {
        Ok(OwnedKey(key))
    } else {
        Err(format!("RegOpenKeyExW failed with {rc}"))
    }
}

fn subkeys(key: HKEY) -> Result<Vec<String>, String> {
    let mut names = Vec::new();
    let mut index = 0u32;
    loop {
        let mut buffer = [0u16; 512];
        let mut length = buffer.len() as u32;
        let rc = unsafe {
            RegEnumKeyExW(
                key,
                index,
                buffer.as_mut_ptr(),
                &mut length,
                ptr::null(),
                ptr::null_mut(),
                ptr::null_mut(),
                ptr::null_mut(),
            )
        };
        match rc {
            ERROR_SUCCESS => {
                names.push(String::from_utf16_lossy(&buffer[..length as usize]));
                index += 1;
            }
            ERROR_MORE_DATA => {
                // A registry name longer than this buffer is not a network class key.
                index += 1;
            }
            259 => break, // ERROR_NO_MORE_ITEMS
            other => return Err(format!("RegEnumKeyExW failed with {other}")),
        }
    }
    Ok(names)
}

fn string_value(key: HKEY, name: &str) -> Option<String> {
    let name = wide(name);
    let mut kind: REG_VALUE_TYPE = 0;
    let mut bytes = 0u32;
    let rc = unsafe {
        RegQueryValueExW(
            key,
            name.as_ptr(),
            ptr::null(),
            &mut kind,
            ptr::null_mut(),
            &mut bytes,
        )
    };
    if rc != ERROR_SUCCESS
        || (kind != REG_SZ && kind != REG_EXPAND_SZ)
        || bytes == 0
        || bytes > 1024 * 1024
    {
        return None;
    }
    // Keep one extra UTF-16 code unit so a missing terminator cannot overrun.
    let mut buffer = vec![0u16; (bytes as usize).div_ceil(2) + 1];
    let mut capacity = (buffer.len() * size_of::<u16>()) as u32;
    let rc = unsafe {
        RegQueryValueExW(
            key,
            name.as_ptr(),
            ptr::null(),
            &mut kind,
            buffer.as_mut_ptr().cast::<u8>(),
            &mut capacity,
        )
    };
    if rc != ERROR_SUCCESS {
        return None;
    }
    let units = (capacity as usize / 2).min(buffer.len());
    let text = &buffer[..units];
    let end = text.iter().position(|&c| c == 0).unwrap_or(text.len());
    Some(String::from_utf16_lossy(&text[..end]))
}

fn guid_string(guid: &windows_sys::core::GUID) -> String {
    let d = guid.data4;
    format!(
        "{:08x}-{:04x}-{:04x}-{:02x}{:02x}-{:02x}{:02x}{:02x}{:02x}{:02x}{:02x}",
        guid.data1, guid.data2, guid.data3, d[0], d[1], d[2], d[3], d[4], d[5], d[6], d[7]
    )
}

fn canonical_guid(key: &str) -> Option<String> {
    let trimmed = key.strip_prefix('{')?.strip_suffix('}')?;
    if trimmed.len() != 36 { return None; }
    Some(trimmed.to_ascii_lowercase())
}

#[allow(non_upper_case_globals)] // windows-sys preserves the NDIS enum spelling.
fn status_string(row: &MIB_IF_ROW2) -> &'static str {
    if row.AdminStatus == NET_IF_ADMIN_STATUS_DOWN {
        return "Disabled";
    }
    match row.OperStatus {
        IfOperStatusUp => "Up",
        IfOperStatusDown => "Disconnected",
        IfOperStatusTesting => "Testing",
        IfOperStatusUnknown => "Unknown",
        IfOperStatusDormant => "Dormant",
        IfOperStatusNotPresent => "Not Present",
        IfOperStatusLowerLayerDown => "Lower Layer Down",
        _ => "Unknown",
    }
}

fn mac_string(row: &MIB_IF_ROW2) -> String {
    let length = (row.PhysicalAddressLength as usize).min(row.PhysicalAddress.len());
    row.PhysicalAddress[..length]
        .iter()
        .map(|b| format!("{b:02X}"))
        .collect::<Vec<_>>()
        .join("-")
}

fn fixed_string(text: &[u16]) -> String {
    let end = text.iter().position(|&c| c == 0).unwrap_or(text.len());
    String::from_utf16_lossy(&text[..end])
}

fn interface_rows() -> Result<HashMap<String, (String, &'static str, String)>, String> {
    let mut table: *mut MIB_IF_TABLE2 = ptr::null_mut();
    let rc: WIN32_ERROR = unsafe { GetIfTable2(&mut table) };
    if rc != ERROR_SUCCESS || table.is_null() {
        return Err(format!("GetIfTable2 failed with {rc}"));
    }
    // GetIfTable2 allocates a variable-length table; NumEntries includes adapters
    // that the fixed-size first element placeholder cannot represent.
    let rows = unsafe {
        std::slice::from_raw_parts(
            ptr::addr_of!((*table).Table).cast::<MIB_IF_ROW2>(),
            (*table).NumEntries as usize,
        )
    };
    let mut result = HashMap::with_capacity(rows.len());
    for row in rows {
        result.insert(
            guid_string(&row.InterfaceGuid),
            (mac_string(row), status_string(row), fixed_string(&row.Description)),
        );
    }
    unsafe { FreeMibTable(table.cast::<c_void>()) };
    Ok(result)
}

fn parent_device(pnp_id: &str) -> String {
    if !pnp_id.to_ascii_lowercase().contains(r"\vwifimp_wfd\") {
        return String::new();
    }
    let pnp = wide(pnp_id);
    let mut instance = 0u32;
    let mut rc = unsafe { CM_Locate_DevNodeW(&mut instance, pnp.as_ptr(), CM_LOCATE_DEVNODE_NORMAL) };
    if rc != 0 {
        rc = unsafe { CM_Locate_DevNodeW(&mut instance, pnp.as_ptr(), CM_LOCATE_DEVNODE_PHANTOM) };
    }
    if rc != 0 { return String::new(); }
    let mut kind: DEVPROPTYPE = 0;
    let mut bytes = 0u32;
    let rc = unsafe {
        CM_Get_DevNode_PropertyW(
            instance,
            &DEVPKEY_Device_Parent,
            &mut kind,
            ptr::null_mut(),
            &mut bytes,
            0,
        )
    };
    // CR_BUFFER_SMALL (26) is expected for the size query with a null buffer.
    if (rc != 0 && rc != 26) || kind != 18 || bytes == 0 || bytes > 65536 { return String::new(); }
    let mut buffer = vec![0u16; (bytes as usize).div_ceil(2) + 1];
    bytes = (buffer.len() * size_of::<u16>()) as u32;
    let rc = unsafe {
        CM_Get_DevNode_PropertyW(
            instance,
            &DEVPKEY_Device_Parent,
            &mut kind,
            buffer.as_mut_ptr().cast::<u8>(),
            &mut bytes,
            0,
        )
    };
    if rc != 0 { return String::new(); }
    let units = (bytes as usize / 2).min(buffer.len());
    let text = &buffer[..units];
    let end = text.iter().position(|&c| c == 0).unwrap_or(text.len());
    String::from_utf16_lossy(&text[..end])
}

fn pnp_health(pnp_id: &str) -> (bool, Option<u32>) {
    if pnp_id.is_empty() {
        return (false, None);
    }
    let pnp = wide(pnp_id);
    let mut instance = 0u32;
    let mut rc = unsafe { CM_Locate_DevNodeW(&mut instance, pnp.as_ptr(), CM_LOCATE_DEVNODE_NORMAL) };
    let present = rc == 0;
    if !present {
        rc = unsafe { CM_Locate_DevNodeW(&mut instance, pnp.as_ptr(), CM_LOCATE_DEVNODE_PHANTOM) };
        if rc != 0 {
            return (false, None);
        }
    }
    let mut status = 0u32;
    let mut problem = 0u32;
    let rc = unsafe { CM_Get_DevNode_Status(&mut status, &mut problem, instance, 0) };
    // Without a trustworthy problem code, report the query failure rather than assuming OK.
    (present, Some(if rc == 0 { problem } else { rc }))
}

fn snapshot() -> Result<Inventory, String> {
    let network_root = open_key(HKEY_LOCAL_MACHINE, NETWORK_CLASS)?;
    let class_root = open_key(HKEY_LOCAL_MACHINE, ADAPTER_CLASS)?;

    let mut descriptions: HashMap<String, String> = HashMap::new();
    for class_name in subkeys(class_root.0)? {
        if class_name.is_empty() || !class_name.bytes().all(|b| b.is_ascii_digit()) { continue; }
        let Ok(class_key) = open_key(class_root.0, &class_name) else { continue; };
        let Some(instance) = string_value(class_key.0, "NetCfgInstanceId") else { continue; };
        let Some(guid) = canonical_guid(instance.trim()) else { continue; };
        if let Some(desc) = string_value(class_key.0, "DriverDesc") {
            descriptions.insert(guid, desc.trim().to_string());
        }
    }

    let mut rows = interface_rows()?;
    let mut adapters = Vec::new();
    for connection_name in subkeys(network_root.0)? {
        let Some(guid) = canonical_guid(&connection_name) else { continue; };
        let Ok(connection_key) = open_key(network_root.0, &format!("{connection_name}\\Connection")) else { continue; };
        let name = string_value(connection_key.0, "Name")
            .map(|s| s.trim().to_string())
            .unwrap_or_default();
        let pnp = string_value(connection_key.0, "PnpInstanceID")
            .map(|s| s.trim().to_string())
            .unwrap_or_default();
        let row = rows.remove(&guid);
        let (mac, status, row_description) = row.unwrap_or_default();
        let description = (!row_description.trim().is_empty()).then(|| row_description.trim().to_string())
            .or_else(|| descriptions.get(&guid)
                .map(|s| s.trim().to_string())
                .filter(|s| !s.is_empty()))
            .or_else(|| (!name.is_empty()).then(|| name.clone()))
            .unwrap_or_default();
        let (pnp_present, pnp_problem) = pnp_health(&pnp);
        adapters.push(Adapter {
            guid,
            name,
            description,
            status: if status.is_empty() { "Unknown" } else { status },
            mac_address: mac,
            parent_device_id: parent_device(&pnp),
            pnp_device_id: pnp,
            pnp_present,
            pnp_problem,
        });
    }
    // Deterministic order by friendly name, matching normal network-list presentation.
    adapters.sort_by(|a, b| {
        a.name.to_lowercase().cmp(&b.name.to_lowercase())
            .then_with(|| a.pnp_device_id.cmp(&b.pnp_device_id))
    });
    Ok(Inventory { schema: SCHEMA_VERSION, adapters })
}

fn main() {
    match snapshot() {
        Ok(inventory) => {
            let stdout = io::stdout();
            let mut out = stdout.lock();
            if let Err(err) = serde_json::to_writer(&mut out, &inventory) {
                eprintln!("canwifi-netprobe: cannot write snapshot: {err}");
                std::process::exit(1);
            }
            use std::io::Write;
            let _ = writeln!(out);
        }
        Err(err) => {
            eprintln!("canwifi-netprobe: {err}");
            std::process::exit(1);
        }
    }
}
