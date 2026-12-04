from __future__ import annotations

import contextlib
import ctypes
import re
import struct
import sys
import time
import uuid
from typing import Any, Iterator, Optional

from usb_audio_probe.backends.base import (
    ControlTransport,
    ProbeBackend,
    UsbTransportError,
)
from usb_audio_probe.descriptors.parser import parse_config_descriptor
from usb_audio_probe.models import (
    DeviceInfo,
    HidInterfaceInfo,
    IsochProbeReport,
    OsStackReport,
    ParsedDescriptors,
)

# ---------------------------------------------------------------------------
# Cross-platform Win32 ctypes structures & constants (lazy DLL loading only)
# ---------------------------------------------------------------------------

DEFAULT_WASAPI_RATES: tuple[int, ...] = (44100, 48000, 88200, 96000, 176400, 192000)

DIGCF_PRESENT = 0x00000002
DIGCF_ALLCLASSES = 0x00000004
DIGCF_DEVICEINTERFACE = 0x00000010
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_FLAG_OVERLAPPED = 0x40000000

IOCTL_USB_GET_NODE_INFORMATION = 0x00220408
IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION = 0x00220410
IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX = 0x00220448
IOCTL_KS_PROPERTY = 0x002F0003

HIDP_STATUS_SUCCESS = 0x00110000

# WinUSB pipe policy: PIPE_TRANSFER_TIMEOUT = 0x03
WINUSB_PIPE_TRANSFER_TIMEOUT = 0x03

_USB_SPEED_MAP: dict[int, str] = {
    0: "LowSpeed",
    1: "FullSpeed",
    2: "HighSpeed",
    3: "SuperSpeed",
}

_WIN32_ERROR_CODES: dict[int, str] = {
    5: "ACCESS_DENIED",
    31: "STALL",
    87: "INVALID_PARAM",
    121: "TIMEOUT",
    1167: "NO_DEVICE",
    1168: "NOT_FOUND",
}


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "GUID":
        u = uuid.UUID(s)
        d4 = (ctypes.c_ubyte * 8)(*u.bytes[8:])
        return cls(u.time_low, u.time_mid, u.time_hi_version, d4)

    def to_str(self) -> str:
        b = struct.pack(">IHH", self.Data1, self.Data2, self.Data3) + bytes(self.Data4)
        return str(uuid.UUID(bytes=b)).upper()


GUID_DEVINTERFACE_USB_HUB = GUID.from_str("{f18a0e88-c30c-11d0-8815-00a0c906bed8}")
GUID_DEVINTERFACE_USB_DEVICE = GUID.from_str("{A5DCBF10-6530-11D2-901F-00C04FB951ED}")
GUID_DEVINTERFACE_HID = GUID.from_str("{4D1E55B2-F16F-11CF-88CB-001111000030}")
GUID_KSCATEGORY_AUDIO = GUID.from_str("{6994AD04-93EF-11D0-A3CC-00A0C9223196}")
GUID_KSCATEGORY_RENDER = GUID.from_str("{65E8773E-8F56-11D0-A3B9-00A0C9223196}")
GUID_KSCATEGORY_CAPTURE = GUID.from_str("{65E8773D-8F56-11D0-A3B9-00A0C9223196}")


class SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("ClassGuid", GUID),
        ("DevInst", ctypes.c_uint32),
        ("Reserved", ctypes.c_size_t),
    ]


class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("InterfaceClassGuid", GUID),
        ("Flags", ctypes.c_uint32),
        ("Reserved", ctypes.c_size_t),
    ]


class USB_DEVICE_DESCRIPTOR(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


class USB_NODE_INFORMATION(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("NodeType", ctypes.c_uint32),
        ("HubDescriptor", ctypes.c_ubyte * 71),
        ("HubIsBusPowered", ctypes.c_uint8),
    ]


class USB_NODE_CONNECTION_INFORMATION_EX_HDR(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("ConnectionIndex", ctypes.c_uint32),
        ("DeviceDescriptor", USB_DEVICE_DESCRIPTOR),
        ("CurrentConfigurationValue", ctypes.c_uint8),
        ("Speed", ctypes.c_uint8),
        ("DeviceIsHub", ctypes.c_uint8),
        ("DeviceAddress", ctypes.c_uint16),
        ("NumberOfOpenPipes", ctypes.c_uint32),
        ("ConnectionStatus", ctypes.c_uint32),
    ]


class USB_SETUP_PACKET_PACKED(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("bmRequest", ctypes.c_uint8),
        ("bRequest", ctypes.c_uint8),
        ("wValue", ctypes.c_uint16),
        ("wIndex", ctypes.c_uint16),
        ("wLength", ctypes.c_uint16),
    ]


class USB_DESCRIPTOR_REQUEST_HDR(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("ConnectionIndex", ctypes.c_uint32),
        ("SetupPacket", USB_SETUP_PACKET_PACKED),
    ]


# ---------------------------------------------------------------------------
# HID structures (hid.dll)
# ---------------------------------------------------------------------------

class HIDD_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("Size", ctypes.c_uint32),
        ("VendorID", ctypes.c_uint16),
        ("ProductID", ctypes.c_uint16),
        ("VersionNumber", ctypes.c_uint16),
    ]


class HIDP_CAPS(ctypes.Structure):
    _fields_ = [
        ("Usage", ctypes.c_uint16),
        ("UsagePage", ctypes.c_uint16),
        ("InputReportByteLength", ctypes.c_uint16),
        ("OutputReportByteLength", ctypes.c_uint16),
        ("FeatureReportByteLength", ctypes.c_uint16),
        ("Reserved", ctypes.c_uint16 * 17),
        ("NumberLinkCollectionNodes", ctypes.c_uint16),
        ("NumberInputButtonCaps", ctypes.c_uint16),
        ("NumberInputValueCaps", ctypes.c_uint16),
        ("NumberInputDataIndices", ctypes.c_uint16),
        ("NumberOutputButtonCaps", ctypes.c_uint16),
        ("NumberOutputValueCaps", ctypes.c_uint16),
        ("NumberOutputDataIndices", ctypes.c_uint16),
        ("NumberFeatureButtonCaps", ctypes.c_uint16),
        ("NumberFeatureValueCaps", ctypes.c_uint16),
        ("NumberFeatureDataIndices", ctypes.c_uint16),
    ]


# ---------------------------------------------------------------------------
# KS structures & pure cross-platform helper
# ---------------------------------------------------------------------------

class KSIDENTIFIER(ctypes.Structure):
    _fields_ = [
        ("Set", GUID),
        ("Id", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
    ]


class KSPROPERTY_DESCRIPTION(ctypes.Structure):
    _fields_ = [
        ("AccessFlags", ctypes.c_uint32),
        ("DescriptionSize", ctypes.c_uint32),
        ("PropTypeSet", KSIDENTIFIER),
        ("MembersListCount", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
    ]


class KSPROPERTY_MEMBERSHEADER(ctypes.Structure):
    _fields_ = [
        ("MembersFlags", ctypes.c_uint32),
        ("MembersSize", ctypes.c_uint32),
        ("MembersCount", ctypes.c_uint32),
        ("Flags", ctypes.c_uint32),
    ]


class KSPROPERTY_STEPPING_LONG(ctypes.Structure):
    _fields_ = [
        ("SteppingDelta", ctypes.c_uint32),
        ("Minimum", ctypes.c_int32),
        ("Maximum", ctypes.c_int32),
    ]


class KSNODEPROPERTY(ctypes.Structure):
    _fields_ = [
        ("Property", KSIDENTIFIER),
        ("NodeId", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
    ]


class KSNODEPROPERTY_AUDIO_CHANNEL(ctypes.Structure):
    _fields_ = [
        ("NodeProperty", KSNODEPROPERTY),
        ("Channel", ctypes.c_int32),
        ("Reserved", ctypes.c_uint32),
    ]


class KSP_PIN(ctypes.Structure):
    _fields_ = [
        ("Property", KSIDENTIFIER),
        ("PinId", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
    ]


KSPROPSETID_Topology = GUID.from_str("{720D4AC0-7533-11D0-A5D6-28DB04C10000}")
KSPROPSETID_Audio = GUID.from_str("{45FFAAA0-6E1B-11D0-BCF2-444553540000}")
KSPROPSETID_Pin = GUID.from_str("{8C134960-51AD-11CF-878A-94F801C10000}")

KSPROPERTY_TYPE_GET = 0x00000001
KSPROPERTY_TYPE_BASICSUPPORT = 0x00000200
KSPROPERTY_TYPE_TOPOLOGY = 0x10000000

KSPROPERTY_TOPOLOGY_NODES = 1
KSPROPERTY_PIN_CTYPES = 0
KSPROPERTY_PIN_DATARANGES = 1
KSPROPERTY_AUDIO_VOLUMELEVEL = 1
KSPROPERTY_AUDIO_MUTE = 2

KSNODETYPE_VOLUME = "3A5ACC00-C557-11D0-8A2B-00A0C9255AC1"
KSNODETYPE_MUTE = "02B223C0-C557-11D0-8A2B-00A0C9255AC1"


# ---------------------------------------------------------------------------
# WASAPI COM structures & constants
# ---------------------------------------------------------------------------

CLSCTX_ALL = 23
COINIT_MULTITHREADED = 0x0
STGM_READ = 0x0
DEVICE_STATE_ACTIVE = 0x00000001
eRender = 0
eCapture = 1
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_SHAREMODE_EXCLUSIVE = 1
AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
AUDCLNT_STREAMFLAGS_NOPERSIST = 0x00080000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2

CLSID_MMDeviceEnumerator = GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDeviceEnumerator = GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAudioClient = GUID.from_str("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
IID_IAudioRenderClient = GUID.from_str("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")
IID_IAudioCaptureClient = GUID.from_str("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
IID_IAudioClock = GUID.from_str("{CD63314F-3FBA-4A1B-812C-EF96358728E7}")
IID_IAudioEndpointVolume = GUID.from_str("{5CDF2C82-841E-4546-9722-0CF74078229A}")

KSDATAFORMAT_SUBTYPE_PCM = GUID.from_str("{00000001-0000-0010-8000-00AA00389B71}")
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID.from_str("{00000003-0000-0010-8000-00AA00389B71}")


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", ctypes.c_uint32)]


PKEY_Device_FriendlyName = PROPERTYKEY(
    GUID.from_str("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 14
)
PKEY_Device_DeviceDesc = PROPERTYKEY(
    GUID.from_str("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"), 2
)
PKEY_Device_InstanceId = PROPERTYKEY(
    GUID.from_str("{78C34FC8-104A-4ACA-9EA4-524D52996E57}"), 256
)
PKEY_Device_ContainerId = PROPERTYKEY(
    GUID.from_str("{8C7ED206-3F8A-4827-B3AB-AE9E1FAEFC6C}"), 2
)
PKEY_AudioEngine_DeviceFormat = PROPERTYKEY(
    GUID.from_str("{F19F064D-082C-4E27-BC73-6882A1BB8E4C}"), 0
)

VT_LPWSTR = 31
VT_BLOB = 65
VT_CLSID = 72


class _PROPVARIANT_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("pBlobData", ctypes.c_void_p),
    ]


class _PROPVARIANT_UNION(ctypes.Union):
    _fields_ = [
        ("pwszVal", ctypes.c_void_p),
        ("puuid", ctypes.c_void_p),
        ("blob", _PROPVARIANT_BLOB),
        ("uhVal", ctypes.c_uint64),
    ]


class PROPVARIANT(ctypes.Structure):
    _anonymous_ = ("data",)
    _fields_ = [
        ("vt", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16),
        ("wReserved3", ctypes.c_uint16),
        ("data", _PROPVARIANT_UNION),
    ]


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.c_uint16),
        ("nChannels", ctypes.c_uint16),
        ("nSamplesPerSec", ctypes.c_uint32),
        ("nAvgBytesPerSec", ctypes.c_uint32),
        ("nBlockAlign", ctypes.c_uint16),
        ("wBitsPerSample", ctypes.c_uint16),
        ("cbSize", ctypes.c_uint16),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("wValidBitsPerSample", ctypes.c_uint16),
        ("dwChannelMask", ctypes.c_uint32),
        ("SubFormat", GUID),
    ]


class WINUSB_SETUP_PACKET(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("RequestType", ctypes.c_uint8),
        ("Request", ctypes.c_uint8),
        ("Value", ctypes.c_uint16),
        ("Index", ctypes.c_uint16),
        ("Length", ctypes.c_uint16),
    ]


# ---------------------------------------------------------------------------
# Pure cross-platform helpers
# ---------------------------------------------------------------------------

def parse_ks_stepping_long_range(raw: bytes) -> Optional[dict[str, float]]:
    """Parse KSPROPERTY_DESCRIPTION + KSPROPERTY_MEMBERSHEADER + KSPROPERTY_STEPPING_LONG (68B+)."""
    hdr_sz = ctypes.sizeof(KSPROPERTY_DESCRIPTION)
    mem_sz = ctypes.sizeof(KSPROPERTY_MEMBERSHEADER)
    step_sz = ctypes.sizeof(KSPROPERTY_STEPPING_LONG)
    if len(raw) < hdr_sz + mem_sz + step_sz:
        return None
    step = KSPROPERTY_STEPPING_LONG.from_buffer_copy(raw, hdr_sz + mem_sz)
    return {
        "min_db": round(step.Minimum / 65536.0, 3),
        "max_db": round(step.Maximum / 65536.0, 3),
        "step_db": round(step.SteppingDelta / 65536.0, 4),
    }


_IGNORED_CONTAINER_IDS: frozenset[str] = frozenset(
    {
        "00000000-0000-0000-0000-000000000000",
        "00000000-0000-0000-FFFF-FFFFFFFFFFFF",
    }
)


def _normalize_container_id(raw: Optional[str]) -> Optional[str]:
    """Normalize a GUID/ContainerID string and filter out null/internal-chassis sentinel GUIDs."""
    if not raw:
        return None
    cleaned = raw.strip().strip("{}").upper()
    if not cleaned or cleaned in _IGNORED_CONTAINER_IDS:
        return None
    try:
        norm = str(uuid.UUID(cleaned)).upper()
    except ValueError:
        return None
    if norm in _IGNORED_CONTAINER_IDS:
        return None
    return norm


def _select_wasapi_endpoint_match(
    candidates: list[dict[str, Any]],
    vid_pid_substr: str,
    container_ids: Optional[set[str]] = None,
    product_substr: Optional[str] = None,
) -> Optional[int]:
    """Select the best matching WASAPI endpoint index by ContainerId -> InstanceId -> FriendlyName."""
    norm_containers = {
        c for c in (_normalize_container_id(x) for x in (container_ids or ())) if c
    }
    vp_upper = vid_pid_substr.upper()
    prod_lower = product_substr.lower() if product_substr else ""

    inst_match_idx: Optional[int] = None
    name_match_idx: Optional[int] = None

    for idx, cand in enumerate(candidates):
        cand_cid = _normalize_container_id(cand.get("container_id"))
        if cand_cid and cand_cid in norm_containers:
            return idx
        cand_inst = str(cand.get("instance_id") or "")
        if inst_match_idx is None and vp_upper and vp_upper in cand_inst.upper():
            inst_match_idx = idx
        cand_name = str(cand.get("name") or "")
        if name_match_idx is None and prod_lower and prod_lower in cand_name.lower():
            name_match_idx = idx

    if inst_match_idx is not None:
        return inst_match_idx
    return name_match_idx


def merge_hidp_caps(existing: dict[str, Any], caps: dict[str, Any]) -> dict[str, Any]:
    """Merge a Windows HidP_GetCaps dict into parsed_caps without dropping earlier TLCs."""
    merged = dict(existing)
    collections = list(merged.get("collections") or [])
    if not collections and "usage_page" in merged:
        collections.append(
            {
                k: v
                for k, v in merged.items()
                if k not in ("collections", "vendor_usage_pages", "usage_pages", "hid_descriptor")
            }
        )
    collections.append(dict(caps))
    merged["collections"] = collections

    usage_pages: set[int] = set(merged.get("usage_pages") or [])
    vendor_pages: set[int] = set(merged.get("vendor_usage_pages") or [])
    for col in collections:
        up = col.get("usage_page")
        if isinstance(up, int):
            usage_pages.add(up)
            if 0xFF00 <= up <= 0xFFFF:
                vendor_pages.add(up)
    merged["usage_pages"] = sorted(usage_pages)
    merged["vendor_usage_pages"] = sorted(vendor_pages)

    for len_key in (
        "input_report_byte_length",
        "output_report_byte_length",
        "feature_report_byte_length",
    ):
        prev_val = merged.get(len_key, 0)
        new_val = caps.get(len_key, 0)
        merged[len_key] = max(
            int(prev_val) if isinstance(prev_val, int) else 0,
            int(new_val) if isinstance(new_val, int) else 0,
        )

    for key, val in caps.items():
        if key in (
            "collections",
            "vendor_usage_pages",
            "usage_pages",
            "input_report_byte_length",
            "output_report_byte_length",
            "feature_report_byte_length",
        ):
            continue
        if key not in merged:
            merged[key] = val

    return merged


def build_hidp_interface_info(if_num: int, caps: dict[str, Any]) -> HidInterfaceInfo:
    """Build a HidInterfaceInfo populated from Windows hid.dll HidP_GetCaps metadata."""
    return HidInterfaceInfo(
        if_num=if_num,
        source="win32_hidp",
        raw_descriptor_hex=None,
        parsed_caps=merge_hidp_caps({}, caps),
    )


# ---------------------------------------------------------------------------
# WinUSB ControlTransport implementation
# ---------------------------------------------------------------------------

class WinUsbControlTransport:
    """WinUSB-backed read-only EP0 ControlTransport with context-manager lifecycle."""

    def __init__(
        self,
        k32: Any,
        winusb: Any,
        file_handle: int,
        winusb_handle: ctypes.c_void_p,
        path: str = "",
        instance_id: str = "",
    ) -> None:
        self._k32 = k32
        self._winusb = winusb
        self._file_handle: Optional[int] = file_handle
        self._winusb_handle: Optional[ctypes.c_void_p] = winusb_handle
        self.path = path
        self.instance_id = instance_id
        self._closed = False

    def __enter__(self) -> "WinUsbControlTransport":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._winusb_handle is not None and self._winusb_handle.value:
            try:
                self._winusb.WinUsb_Free(self._winusb_handle)
            except Exception:
                pass
            self._winusb_handle = None
        if self._file_handle is not None and self._file_handle != INVALID_HANDLE_VALUE:
            try:
                self._k32.CloseHandle(self._file_handle)
            except Exception:
                pass
            self._file_handle = None

    def control_in(
        self,
        bm_request_type: int,
        b_request: int,
        w_value: int,
        w_index: int,
        length: int,
        timeout_ms: int = 1000,
    ) -> bytes:
        if self._closed or self._winusb_handle is None or not self._winusb_handle.value:
            raise UsbTransportError("CLOSED", "WinUsbControlTransport is closed")
        if (bm_request_type & 0x80) == 0:
            raise UsbTransportError(
                "INVALID_PARAM",
                f"control_in requires Device-to-Host bmRequestType (got 0x{bm_request_type:02X})",
            )

        if hasattr(self._winusb, "WinUsb_SetPipePolicy"):
            timeout_val = ctypes.c_uint32(max(1, int(timeout_ms)))
            try:
                self._winusb.WinUsb_SetPipePolicy(
                    self._winusb_handle,
                    ctypes.c_ubyte(0),
                    ctypes.c_uint32(WINUSB_PIPE_TRANSFER_TIMEOUT),
                    ctypes.c_uint32(ctypes.sizeof(timeout_val)),
                    ctypes.byref(timeout_val),
                )
            except Exception:
                pass

        pkt = WINUSB_SETUP_PACKET(
            bm_request_type & 0xFF,
            b_request & 0xFF,
            w_value & 0xFFFF,
            w_index & 0xFFFF,
            length & 0xFFFF,
        )
        buf = ctypes.create_string_buffer(max(1, length))
        xfer = ctypes.c_uint32(0)
        ok = self._winusb.WinUsb_ControlTransfer(
            self._winusb_handle,
            pkt,
            buf,
            length,
            ctypes.byref(xfer),
            None,
        )
        if not ok:
            err = ctypes.get_last_error()
            code = _WIN32_ERROR_CODES.get(err, f"WIN32_ERR_{err}")
            raise UsbTransportError(
                code,
                f"WinUsb_ControlTransfer(reqType=0x{bm_request_type:02X}, req=0x{b_request:02X}, "
                f"val=0x{w_value:04X}, idx=0x{w_index:04X}) failed: {code} (Win32 error {err})",
            )
        return buf.raw[: xfer.value]


# ---------------------------------------------------------------------------
# Lazy Win32 DLL loaders
# ---------------------------------------------------------------------------

def _require_windows() -> None:
    if sys.platform != "win32":
        raise UsbTransportError(
            "UNAVAILABLE",
            f"WindowsBackend requires Windows (current platform: {sys.platform})",
        )


def _setup_win32_apis() -> tuple[Any, Any]:
    _require_windows()
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)

    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p

    k32.DeviceIoControl.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    k32.DeviceIoControl.restype = ctypes.c_int

    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int

    k32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_wchar_p,
    ]
    k32.CreateEventW.restype = ctypes.c_void_p

    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.WaitForSingleObject.restype = ctypes.c_uint32

    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_wchar_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p

    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(GUID),
        ctypes.c_uint32,
        ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = ctypes.c_int

    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(SP_DEVINFO_DATA),
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = ctypes.c_int

    setupapi.SetupDiGetDeviceInstanceIdW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(SP_DEVINFO_DATA),
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    setupapi.SetupDiGetDeviceInstanceIdW.restype = ctypes.c_int

    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.restype = ctypes.c_int
    return k32, setupapi


def _setup_hid_api() -> Any:
    _require_windows()
    hid = ctypes.WinDLL("hid", use_last_error=True)

    hid.HidD_GetAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDD_ATTRIBUTES)]
    hid.HidD_GetAttributes.restype = ctypes.c_ubyte

    hid.HidD_GetPreparsedData.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    hid.HidD_GetPreparsedData.restype = ctypes.c_ubyte

    hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
    hid.HidD_FreePreparsedData.restype = ctypes.c_ubyte

    hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
    hid.HidP_GetCaps.restype = ctypes.c_long
    return hid


def _setup_winusb_api() -> Any:
    _require_windows()
    try:
        winusb = ctypes.WinDLL("winusb", use_last_error=True)
    except OSError as exc:
        raise UsbTransportError("UNAVAILABLE", f"winusb.dll load failed: {exc}") from exc

    winusb.WinUsb_Initialize.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    winusb.WinUsb_Initialize.restype = ctypes.c_int

    winusb.WinUsb_Free.argtypes = [ctypes.c_void_p]
    winusb.WinUsb_Free.restype = ctypes.c_int

    winusb.WinUsb_ControlTransfer.argtypes = [
        ctypes.c_void_p,
        WINUSB_SETUP_PACKET,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.c_void_p,
    ]
    winusb.WinUsb_ControlTransfer.restype = ctypes.c_int

    winusb.WinUsb_SetPipePolicy.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ubyte,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    winusb.WinUsb_SetPipePolicy.restype = ctypes.c_int
    return winusb


def _is_windows_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        shell32 = ctypes.WinDLL("shell32")
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


# ---------------------------------------------------------------------------
# SetupAPI / Registry / USB Hub IOCTL helpers
# ---------------------------------------------------------------------------

def enum_device_interfaces(guid: GUID) -> list[tuple[str, str]]:
    """Return list of (device_path, instance_id) for present interfaces matching guid."""
    _, setupapi = _setup_win32_apis()
    hdev = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if hdev == INVALID_HANDLE_VALUE or not hdev:
        return []
    results: list[tuple[str, str]] = []
    try:
        idx = 0
        while True:
            if_data = SP_DEVICE_INTERFACE_DATA()
            if_data.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
            if not setupapi.SetupDiEnumDeviceInterfaces(
                hdev, None, ctypes.byref(guid), idx, ctypes.byref(if_data)
            ):
                break
            idx += 1
            req_size = ctypes.c_uint32(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(if_data), None, 0, ctypes.byref(req_size), None
            )
            if req_size.value == 0:
                continue
            buf = ctypes.create_string_buffer(req_size.value)
            cb_detail = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            ctypes.memmove(buf, ctypes.byref(ctypes.c_uint32(cb_detail)), 4)
            dev_info = SP_DEVINFO_DATA()
            dev_info.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(
                hdev,
                ctypes.byref(if_data),
                buf,
                req_size.value,
                None,
                ctypes.byref(dev_info),
            ):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            id_buf = ctypes.create_unicode_buffer(512)
            inst_id = ""
            if setupapi.SetupDiGetDeviceInstanceIdW(
                hdev, ctypes.byref(dev_info), id_buf, 512, None
            ):
                inst_id = id_buf.value
            results.append((path, inst_id))
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return results


def _lookup_registry_usb_info(
    vid: int, pid: int
) -> tuple[list[str], dict[str, str], set[str]]:
    """Scan HKLM\\SYSTEM\\CurrentControlSet\\Enum\\USB for interface GUIDs, bound Services, and ContainerIDs."""
    try:
        import winreg
    except ImportError:
        return [], {}, set()

    guids: list[str] = []
    seen_guids: set[str] = set()
    bound_drivers: dict[str, str] = {}
    container_ids: set[str] = set()

    usb_root = r"SYSTEM\CurrentControlSet\Enum\USB"
    prefix = f"VID_{vid:04X}&PID_{pid:04X}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, usb_root) as h_usb:
            i = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(h_usb, i)
                except OSError:
                    break
                i += 1
                if prefix not in sub_name.upper():
                    continue
                try:
                    with winreg.OpenKey(h_usb, sub_name) as h_dev:
                        j = 0
                        while True:
                            try:
                                inst_name = winreg.EnumKey(h_dev, j)
                            except OSError:
                                break
                            j += 1
                            try:
                                with winreg.OpenKey(h_dev, inst_name) as h_inst:
                                    try:
                                        svc, _ = winreg.QueryValueEx(h_inst, "Service")
                                        if svc:
                                            bound_drivers[sub_name] = str(svc)
                                    except OSError:
                                        pass
                                    try:
                                        cid_raw, _ = winreg.QueryValueEx(h_inst, "ContainerID")
                                        cid_norm = _normalize_container_id(str(cid_raw))
                                        if cid_norm:
                                            container_ids.add(cid_norm)
                                    except OSError:
                                        pass
                            except OSError:
                                pass
                            try:
                                with winreg.OpenKey(
                                    h_dev, f"{inst_name}\\Device Parameters"
                                ) as h_dp:
                                    for val_name in (
                                        "DeviceInterfaceGUIDs",
                                        "DeviceInterfaceGUID",
                                    ):
                                        try:
                                            val, _ = winreg.QueryValueEx(h_dp, val_name)
                                            items = val if isinstance(val, list) else [val]
                                            for g_str in items:
                                                g_norm = str(g_str).strip()
                                                if g_norm and g_norm.upper() not in seen_guids:
                                                    seen_guids.add(g_norm.upper())
                                                    guids.append(g_norm)
                                        except OSError:
                                            pass
                            except OSError:
                                pass
                except OSError:
                    pass
    except OSError:
        pass
    return guids, bound_drivers, container_ids


def _hub_get_descriptor(
    k32: Any,
    h_hub: int,
    port: int,
    desc_type: int,
    desc_idx: int,
    lang: int,
    max_len: int,
) -> Optional[bytes]:
    hdr_size = ctypes.sizeof(USB_DESCRIPTOR_REQUEST_HDR)
    buf = ctypes.create_string_buffer(hdr_size + max_len)
    req = USB_DESCRIPTOR_REQUEST_HDR.from_buffer(buf)
    req.ConnectionIndex = port
    req.SetupPacket.bmRequest = 0x80
    req.SetupPacket.bRequest = 0x06
    req.SetupPacket.wValue = (desc_type << 8) | (desc_idx & 0xFF)
    req.SetupPacket.wIndex = lang
    req.SetupPacket.wLength = max_len
    ret = ctypes.c_uint32(0)
    ok = k32.DeviceIoControl(
        h_hub,
        IOCTL_USB_GET_DESCRIPTOR_FROM_NODE_CONNECTION,
        buf,
        hdr_size + max_len,
        buf,
        hdr_size + max_len,
        ctypes.byref(ret),
        None,
    )
    if not ok or ret.value <= hdr_size:
        return None
    return buf.raw[hdr_size : ret.value]


def _iter_connected_usb_ports() -> Iterator[tuple[Any, str, str, int, int, USB_NODE_CONNECTION_INFORMATION_EX_HDR]]:
    """Yield (k32, hub_path, hub_inst, h_hub, port, conn) for connected USB hub ports."""
    k32, _ = _setup_win32_apis()
    hubs = enum_device_interfaces(GUID_DEVINTERFACE_USB_HUB)
    for hub_path, hub_inst in hubs:
        h_hub = k32.CreateFileW(
            hub_path,
            GENERIC_WRITE | GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if not h_hub or h_hub == INVALID_HANDLE_VALUE:
            h_hub = k32.CreateFileW(
                hub_path,
                0,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
        if not h_hub or h_hub == INVALID_HANDLE_VALUE:
            continue
        try:
            node_info = USB_NODE_INFORMATION()
            ret = ctypes.c_uint32(0)
            if not k32.DeviceIoControl(
                h_hub,
                IOCTL_USB_GET_NODE_INFORMATION,
                ctypes.byref(node_info),
                ctypes.sizeof(node_info),
                ctypes.byref(node_info),
                ctypes.sizeof(node_info),
                ctypes.byref(ret),
                None,
            ):
                continue
            num_ports = node_info.HubDescriptor[2]
            for port in range(1, num_ports + 1):
                conn_buf = ctypes.create_string_buffer(2048)
                conn = USB_NODE_CONNECTION_INFORMATION_EX_HDR.from_buffer(conn_buf)
                conn.ConnectionIndex = port
                if not k32.DeviceIoControl(
                    h_hub,
                    IOCTL_USB_GET_NODE_CONNECTION_INFORMATION_EX,
                    conn_buf,
                    len(conn_buf),
                    conn_buf,
                    len(conn_buf),
                    ctypes.byref(ret),
                    None,
                ):
                    continue
                if conn.ConnectionStatus != 1:
                    continue
                yield k32, hub_path, hub_inst, h_hub, port, conn
        finally:
            k32.CloseHandle(h_hub)


def _read_usb_config_raw(k32: Any, h_hub: int, port: int) -> bytes:
    cfg_hdr = _hub_get_descriptor(k32, h_hub, port, 0x02, 0, 0, 9)
    if not cfg_hdr or len(cfg_hdr) < 4:
        err = ctypes.get_last_error()
        raise UsbTransportError(
            f"WIN32_ERR_{err}",
            f"Failed to read USB configuration descriptor header from hub port {port} (Win32 error {err})",
        )
    total_len = struct.unpack_from("<H", cfg_hdr, 2)[0]
    cfg_raw = _hub_get_descriptor(k32, h_hub, port, 0x02, 0, 0, total_len)
    if not cfg_raw or len(cfg_raw) != total_len:
        err = ctypes.get_last_error()
        raise UsbTransportError(
            f"WIN32_ERR_{err}",
            f"Expected {total_len}-byte config descriptor, got {len(cfg_raw or b'')} (Win32 error {err})",
        )
    return cfg_raw


def _read_usb_strings(k32: Any, h_hub: int, port: int, indices: Any) -> dict[int, str]:
    strings: dict[int, str] = {}
    wanted = sorted({idx for idx in indices if idx > 0})
    if not wanted:
        return strings
    lang_id = 0x0409
    lang_raw = _hub_get_descriptor(k32, h_hub, port, 0x03, 0, 0, 64)
    if lang_raw and len(lang_raw) >= 4:
        lang_id = struct.unpack_from("<H", lang_raw, 2)[0]
    for idx in wanted:
        s_raw = _hub_get_descriptor(k32, h_hub, port, 0x03, idx, lang_id, 255)
        if s_raw and len(s_raw) >= 2 and s_raw[1] == 0x03:
            s_len = min(s_raw[0], len(s_raw))
            if s_len > 2:
                strings[idx] = s_raw[2:s_len].decode("utf-16-le", errors="replace").strip("\x00")
    return strings


def _raw_config_has_audio_interface(cfg_raw: bytes) -> bool:
    offset = cfg_raw[0] if cfg_raw else 0
    while offset < len(cfg_raw):
        d_len = cfg_raw[offset]
        if d_len < 2 or offset + d_len > len(cfg_raw):
            break
        if cfg_raw[offset + 1] == 0x04 and d_len >= 9 and cfg_raw[offset + 5] == 0x01:
            return True
        offset += d_len
    return False


# ---------------------------------------------------------------------------
# hid.dll HID capability enrichment
# ---------------------------------------------------------------------------

_MI_REGEX = re.compile(r"MI_([0-9A-Fa-f]{2})")


def _parse_mi_from_instance_id(inst_id: str) -> Optional[int]:
    m = _MI_REGEX.search(inst_id)
    if not m:
        return None
    return int(m.group(1), 16)


def _enrich_hid_interfaces_win32(
    vid: int, pid: int, parsed: ParsedDescriptors
) -> None:
    """Enrich parsed.hid_interfaces with hid.dll HidP_GetCaps capability metadata."""
    try:
        k32, _ = _setup_win32_apis()
        hid = _setup_hid_api()
    except (OSError, UsbTransportError) as exc:
        for hid_if in parsed.hid_interfaces:
            hid_if.error = f"hid.dll unavailable: {exc}"
        return

    target_substr = f"VID_{vid:04X}&PID_{pid:04X}"
    hid_paths = enum_device_interfaces(GUID_DEVINTERFACE_HID)
    existing_by_if: dict[int, HidInterfaceInfo] = {
        h.if_num: h for h in parsed.hid_interfaces
    }

    for path, inst_id in hid_paths:
        if target_substr not in inst_id.upper():
            continue
        if_num = _parse_mi_from_instance_id(inst_id)
        if if_num is None:
            if_num = parsed.hid_interfaces[0].if_num if parsed.hid_interfaces else 0

        h_hid = k32.CreateFileW(
            path,
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if not h_hid or h_hid == INVALID_HANDLE_VALUE:
            err = ctypes.get_last_error()
            target = existing_by_if.get(if_num)
            if target is not None:
                target.error = f"CreateFileW(HID) failed: Win32 error {err}"
            continue

        try:
            attrs = HIDD_ATTRIBUTES()
            attrs.Size = ctypes.sizeof(HIDD_ATTRIBUTES)
            if hid.HidD_GetAttributes(h_hid, ctypes.byref(attrs)):
                if attrs.VendorID != vid or attrs.ProductID != pid:
                    continue

            ppd = ctypes.c_void_p()
            if not hid.HidD_GetPreparsedData(h_hid, ctypes.byref(ppd)):
                err = ctypes.get_last_error()
                target = existing_by_if.get(if_num)
                if target is not None:
                    target.error = f"HidD_GetPreparsedData failed: Win32 error {err}"
                continue

            try:
                caps = HIDP_CAPS()
                status = hid.HidP_GetCaps(ppd, ctypes.byref(caps))
                if status != HIDP_STATUS_SUCCESS:
                    target = existing_by_if.get(if_num)
                    if target is not None:
                        target.error = f"HidP_GetCaps failed: NTSTATUS 0x{status & 0xFFFFFFFF:08X}"
                    continue

                caps_dict: dict[str, Any] = {
                    "usage_page": int(caps.UsagePage),
                    "usage": int(caps.Usage),
                    "input_report_byte_length": int(caps.InputReportByteLength),
                    "output_report_byte_length": int(caps.OutputReportByteLength),
                    "feature_report_byte_length": int(caps.FeatureReportByteLength),
                    "number_link_collection_nodes": int(caps.NumberLinkCollectionNodes),
                    "number_input_button_caps": int(caps.NumberInputButtonCaps),
                    "number_input_value_caps": int(caps.NumberInputValueCaps),
                    "number_output_button_caps": int(caps.NumberOutputButtonCaps),
                    "number_output_value_caps": int(caps.NumberOutputValueCaps),
                    "number_feature_button_caps": int(caps.NumberFeatureButtonCaps),
                    "number_feature_value_caps": int(caps.NumberFeatureValueCaps),
                    "instance_id": inst_id,
                }

                target = existing_by_if.get(if_num)
                if target is not None:
                    target.source = "win32_hidp"
                    target.raw_descriptor_hex = None
                    target.parsed_caps = merge_hidp_caps(target.parsed_caps, caps_dict)
                else:
                    new_info = build_hidp_interface_info(if_num, caps_dict)
                    parsed.hid_interfaces.append(new_info)
                    existing_by_if[if_num] = new_info
            finally:
                hid.HidD_FreePreparsedData(ppd)
        finally:
            k32.CloseHandle(h_hid)


# ---------------------------------------------------------------------------
# KS Filter / Property Probing
# ---------------------------------------------------------------------------

def _ks_ioctl(k32: Any, h: int, prop_buf: ctypes.Structure, out_size: int = 4096) -> Optional[bytes]:
    out_buf = ctypes.create_string_buffer(out_size)
    ret = ctypes.c_uint32(0)
    ok = k32.DeviceIoControl(
        h,
        IOCTL_KS_PROPERTY,
        ctypes.byref(prop_buf),
        ctypes.sizeof(prop_buf),
        out_buf,
        out_size,
        ctypes.byref(ret),
        None,
    )
    if not ok:
        return None
    return out_buf.raw[: ret.value]


def probe_ks_properties(vid: int, pid: int) -> list[dict[str, Any]]:
    """Inspect KS topology nodes, volume/mute ranges, and pin data ranges for VID:PID."""
    k32, _ = _setup_win32_apis()
    vid_pid_substr = f"VID_{vid:04X}&PID_{pid:04X}"
    seen_paths: set[str] = set()
    filters: list[dict[str, Any]] = []

    for cat_guid in (GUID_KSCATEGORY_AUDIO, GUID_KSCATEGORY_RENDER, GUID_KSCATEGORY_CAPTURE):
        for path, inst_id in enum_device_interfaces(cat_guid):
            if vid_pid_substr not in inst_id.upper() or path.lower() in seen_paths:
                continue
            seen_paths.add(path.lower())
            h = k32.CreateFileW(
                path,
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if not h or h == INVALID_HANDLE_VALUE:
                h = k32.CreateFileW(
                    path,
                    GENERIC_READ,
                    FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None,
                    OPEN_EXISTING,
                    0,
                    None,
                )
            if not h or h == INVALID_HANDLE_VALUE:
                err = ctypes.get_last_error()
                filters.append(
                    {
                        "path": path,
                        "instance_id": inst_id,
                        "nodes": [],
                        "pins": [],
                        "error": f"CreateFileW(KS) failed: Win32 error {err}",
                    }
                )
                continue
            try:
                f_info: dict[str, Any] = {
                    "path": path,
                    "instance_id": inst_id,
                    "nodes": [],
                    "pins": [],
                }
                p_nodes = KSIDENTIFIER(
                    KSPROPSETID_Topology, KSPROPERTY_TOPOLOGY_NODES, KSPROPERTY_TYPE_GET
                )
                raw_nodes = _ks_ioctl(k32, h, p_nodes, 4096)
                if raw_nodes and len(raw_nodes) >= 8:
                    _, count = struct.unpack_from("<II", raw_nodes, 0)
                    for n_idx in range(count):
                        off = 8 + n_idx * 16
                        if off + 16 > len(raw_nodes):
                            break
                        g = GUID.from_buffer_copy(raw_nodes[off : off + 16]).to_str()
                        node_entry: dict[str, Any] = {"node_id": n_idx, "type_guid": g}
                        if g == KSNODETYPE_VOLUME:
                            node_entry["kind"] = "VOLUME"
                            np = KSNODEPROPERTY_AUDIO_CHANNEL()
                            np.NodeProperty.Property = KSIDENTIFIER(
                                KSPROPSETID_Audio,
                                KSPROPERTY_AUDIO_VOLUMELEVEL,
                                KSPROPERTY_TYPE_BASICSUPPORT | KSPROPERTY_TYPE_TOPOLOGY,
                            )
                            np.NodeProperty.NodeId = n_idx
                            np.Channel = 0
                            raw_bs = _ks_ioctl(k32, h, np, 1024)
                            if raw_bs:
                                parsed_rng = parse_ks_stepping_long_range(raw_bs)
                                if parsed_rng:
                                    node_entry.update(parsed_rng)
                            np_cur = KSNODEPROPERTY_AUDIO_CHANNEL()
                            np_cur.NodeProperty.Property = KSIDENTIFIER(
                                KSPROPSETID_Audio,
                                KSPROPERTY_AUDIO_VOLUMELEVEL,
                                KSPROPERTY_TYPE_GET | KSPROPERTY_TYPE_TOPOLOGY,
                            )
                            np_cur.NodeProperty.NodeId = n_idx
                            np_cur.Channel = 0
                            raw_cur = _ks_ioctl(k32, h, np_cur, 64)
                            if raw_cur and len(raw_cur) >= 4:
                                node_entry["cur_db"] = round(
                                    struct.unpack_from("<i", raw_cur, 0)[0] / 65536.0, 3
                                )
                        elif g == KSNODETYPE_MUTE:
                            node_entry["kind"] = "MUTE"
                            np_m = KSNODEPROPERTY_AUDIO_CHANNEL()
                            np_m.NodeProperty.Property = KSIDENTIFIER(
                                KSPROPSETID_Audio,
                                KSPROPERTY_AUDIO_MUTE,
                                KSPROPERTY_TYPE_GET | KSPROPERTY_TYPE_TOPOLOGY,
                            )
                            np_m.NodeProperty.NodeId = n_idx
                            np_m.Channel = 0
                            raw_m = _ks_ioctl(k32, h, np_m, 64)
                            if raw_m and len(raw_m) >= 4:
                                node_entry["cur_mute"] = bool(
                                    struct.unpack_from("<i", raw_m, 0)[0]
                                )
                        f_info["nodes"].append(node_entry)

                p_ctypes = KSIDENTIFIER(
                    KSPROPSETID_Pin, KSPROPERTY_PIN_CTYPES, KSPROPERTY_TYPE_GET
                )
                raw_ct = _ks_ioctl(k32, h, p_ctypes, 16)
                if raw_ct and len(raw_ct) >= 4:
                    pin_count = struct.unpack_from("<I", raw_ct, 0)[0]
                    for pin_id in range(pin_count):
                        kp = KSP_PIN(
                            KSIDENTIFIER(
                                KSPROPSETID_Pin,
                                KSPROPERTY_PIN_DATARANGES,
                                KSPROPERTY_TYPE_GET,
                            ),
                            pin_id,
                            0,
                        )
                        raw_dr = _ks_ioctl(k32, h, kp, 8192)
                        ranges: list[dict[str, Any]] = []
                        if raw_dr and len(raw_dr) >= 8:
                            _, r_cnt = struct.unpack_from("<II", raw_dr, 0)
                            off = 8
                            for _ in range(r_cnt):
                                if off + 64 > len(raw_dr):
                                    break
                                fmt_size = struct.unpack_from("<I", raw_dr, off)[0]
                                if fmt_size < 64 or off + fmt_size > len(raw_dr):
                                    break
                                if fmt_size >= 88:  # KSDATARANGE_AUDIO
                                    max_ch, min_bits, max_bits, min_sr, max_sr = (
                                        struct.unpack_from("<IIIII", raw_dr, off + 64)
                                    )
                                    ranges.append(
                                        {
                                            "max_ch": max_ch,
                                            "min_bits": min_bits,
                                            "max_bits": max_bits,
                                            "min_sr": min_sr,
                                            "max_sr": max_sr,
                                        }
                                    )
                                off += (fmt_size + 7) & ~7
                        f_info["pins"].append({"pin_id": pin_id, "audio_ranges": ranges})
                filters.append(f_info)
            finally:
                k32.CloseHandle(h)
    return filters


# ---------------------------------------------------------------------------
# WASAPI COM Probing (Generalized for any VID/PID)
# ---------------------------------------------------------------------------

def _default_channel_mask(channels: int) -> int:
    if channels == 1:
        return 0x4  # SPEAKER_FRONT_CENTER
    if channels == 2:
        return 0x3  # SPEAKER_FRONT_LEFT | SPEAKER_FRONT_RIGHT
    return (1 << min(channels, 18)) - 1


def _make_waveformat(
    sr: int,
    container_bits: int,
    valid_bits: int,
    channels: int = 2,
    is_float: bool = False,
) -> WAVEFORMATEXTENSIBLE:
    ch = max(1, channels)
    block_align = ch * (container_bits // 8)
    wf = WAVEFORMATEXTENSIBLE()
    wf.Format.wFormatTag = 0xFFFE
    wf.Format.nChannels = ch
    wf.Format.nSamplesPerSec = sr
    wf.Format.nBlockAlign = block_align
    wf.Format.nAvgBytesPerSec = sr * block_align
    wf.Format.wBitsPerSample = container_bits
    wf.Format.cbSize = 22
    wf.wValidBitsPerSample = valid_bits
    wf.dwChannelMask = _default_channel_mask(ch)
    wf.SubFormat = KSDATAFORMAT_SUBTYPE_IEEE_FLOAT if is_float else KSDATAFORMAT_SUBTYPE_PCM
    return wf


def _com_vtable_fn(obj_ptr: ctypes.c_void_p, slot: int, restype: Any, *argtypes: Any) -> Any:
    vtbl = ctypes.cast(obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn_addr = vtbl[slot]
    fn_factory = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
    proto = fn_factory(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(obj_ptr: Optional[ctypes.c_void_p]) -> None:
    if obj_ptr and obj_ptr.value:
        rel = _com_vtable_fn(obj_ptr, 2, ctypes.c_ulong)
        rel(obj_ptr)


def _find_wasapi_endpoint(
    ole32: Any,
    enum_ptr: ctypes.c_void_p,
    data_flow: int,
    vid_pid_substr: str,
    product_substr: Optional[str] = None,
    container_ids: Optional[set[str]] = None,
) -> Optional[tuple[ctypes.c_void_p, str, dict[str, Any]]]:
    enum_endpoints = _com_vtable_fn(
        enum_ptr,
        3,
        ctypes.c_long,
        ctypes.c_int,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    coll_ptr = ctypes.c_void_p()
    hr = enum_endpoints(enum_ptr, data_flow, DEVICE_STATE_ACTIVE, ctypes.byref(coll_ptr))
    if hr != 0:
        raise OSError(f"EnumAudioEndpoints(flow={data_flow}) failed: 0x{hr & 0xFFFFFFFF:08X}")
    candidates: list[dict[str, Any]] = []
    dev_ptrs: list[ctypes.c_void_p] = []
    try:
        get_count = _com_vtable_fn(
            coll_ptr, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_uint)
        )
        item_fn = _com_vtable_fn(
            coll_ptr, 4, ctypes.c_long, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)
        )
        cnt = ctypes.c_uint(0)
        get_count(coll_ptr, ctypes.byref(cnt))
        for i in range(cnt.value):
            dev_ptr = ctypes.c_void_p()
            if item_fn(coll_ptr, i, ctypes.byref(dev_ptr)) != 0:
                continue
            open_ps = _com_vtable_fn(
                dev_ptr,
                4,
                ctypes.c_long,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_void_p),
            )
            ps_ptr = ctypes.c_void_p()
            name = ""
            inst_id = ""
            container_id: Optional[str] = None
            dev_fmt: dict[str, Any] = {}
            if open_ps(dev_ptr, STGM_READ, ctypes.byref(ps_ptr)) == 0:
                try:
                    get_val = _com_vtable_fn(
                        ps_ptr,
                        5,
                        ctypes.c_long,
                        ctypes.POINTER(PROPERTYKEY),
                        ctypes.POINTER(PROPVARIANT),
                    )
                    pv = PROPVARIANT()
                    if get_val(ps_ptr, ctypes.byref(PKEY_Device_FriendlyName), ctypes.byref(pv)) == 0:
                        if pv.vt == VT_LPWSTR and pv.pwszVal:
                            name = ctypes.wstring_at(pv.pwszVal)
                        ole32.PropVariantClear(ctypes.byref(pv))
                    pv_id = PROPVARIANT()
                    if get_val(ps_ptr, ctypes.byref(PKEY_Device_InstanceId), ctypes.byref(pv_id)) == 0:
                        if pv_id.vt == VT_LPWSTR and pv_id.pwszVal:
                            inst_id = ctypes.wstring_at(pv_id.pwszVal)
                        ole32.PropVariantClear(ctypes.byref(pv_id))
                    pv_cid = PROPVARIANT()
                    if get_val(ps_ptr, ctypes.byref(PKEY_Device_ContainerId), ctypes.byref(pv_cid)) == 0:
                        if pv_cid.vt == VT_LPWSTR and pv_cid.pwszVal:
                            container_id = ctypes.wstring_at(pv_cid.pwszVal)
                        elif pv_cid.vt == VT_CLSID and pv_cid.puuid:
                            container_id = GUID.from_address(pv_cid.puuid).to_str()
                        ole32.PropVariantClear(ctypes.byref(pv_cid))
                    pv_fmt = PROPVARIANT()
                    if get_val(ps_ptr, ctypes.byref(PKEY_AudioEngine_DeviceFormat), ctypes.byref(pv_fmt)) == 0:
                        if (
                            pv_fmt.vt == VT_BLOB
                            and pv_fmt.blob.pBlobData
                            and pv_fmt.blob.cbSize >= ctypes.sizeof(WAVEFORMATEX)
                        ):
                            wf = WAVEFORMATEX.from_address(pv_fmt.blob.pBlobData)
                            dev_fmt = {
                                "rate": wf.nSamplesPerSec,
                                "channels": wf.nChannels,
                                "bits": wf.wBitsPerSample,
                                "tag": f"0x{wf.wFormatTag:04X}",
                            }
                        ole32.PropVariantClear(ctypes.byref(pv_fmt))
                finally:
                    _com_release(ps_ptr)

            dev_ptrs.append(dev_ptr)
            candidates.append(
                {
                    "name": name,
                    "instance_id": inst_id,
                    "container_id": container_id,
                    "dev_fmt": dev_fmt,
                }
            )

        selected_idx = _select_wasapi_endpoint_match(
            candidates,
            vid_pid_substr=vid_pid_substr,
            container_ids=container_ids,
            product_substr=product_substr,
        )
        selected: Optional[tuple[ctypes.c_void_p, str, dict[str, Any]]] = None
        for idx, dev_ptr in enumerate(dev_ptrs):
            if idx == selected_idx:
                cand = candidates[idx]
                selected = (dev_ptr, cand["name"], cand["dev_fmt"])
            else:
                _com_release(dev_ptr)
        return selected
    except Exception:
        for dev_ptr in dev_ptrs:
            _com_release(dev_ptr)
        raise
    finally:
        _com_release(coll_ptr)


def _activate_audio_client(dev_ptr: ctypes.c_void_p) -> ctypes.c_void_p:
    activate = _com_vtable_fn(
        dev_ptr,
        3,
        ctypes.c_long,
        ctypes.POINTER(GUID),
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    ac_ptr = ctypes.c_void_p()
    hr = activate(
        dev_ptr, ctypes.byref(IID_IAudioClient), CLSCTX_ALL, None, ctypes.byref(ac_ptr)
    )
    if hr != 0:
        raise OSError(f"IMMDevice::Activate(IAudioClient) failed: 0x{hr & 0xFFFFFFFF:08X}")
    return ac_ptr


def _is_format_supported(
    ole32: Any,
    ac_ptr: ctypes.c_void_p,
    share_mode: int,
    wf: WAVEFORMATEXTENSIBLE,
) -> tuple[bool, str]:
    is_sup = _com_vtable_fn(
        ac_ptr,
        7,
        ctypes.c_long,
        ctypes.c_int,
        ctypes.POINTER(WAVEFORMATEXTENSIBLE),
        ctypes.POINTER(ctypes.c_void_p),
    )
    closest = ctypes.c_void_p()
    hr = is_sup(
        ac_ptr,
        share_mode,
        ctypes.byref(wf),
        ctypes.byref(closest) if share_mode == AUDCLNT_SHAREMODE_SHARED else None,
    )
    if closest.value:
        ole32.CoTaskMemFree(closest)
    if hr == 0:
        return True, "S_OK"
    if hr == 1:
        return False, "S_FALSE(ClosestMatch)"
    return False, f"0x{hr & 0xFFFFFFFF:08X}"


def _query_endpoint_volume(dev_ptr: ctypes.c_void_p) -> dict[str, Any]:
    activate = _com_vtable_fn(
        dev_ptr,
        3,
        ctypes.c_long,
        ctypes.POINTER(GUID),
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    epv_ptr = ctypes.c_void_p()
    hr = activate(
        dev_ptr,
        ctypes.byref(IID_IAudioEndpointVolume),
        CLSCTX_ALL,
        None,
        ctypes.byref(epv_ptr),
    )
    if hr != 0:
        return {"ok": False, "hr": f"0x{hr & 0xFFFFFFFF:08X}"}
    try:
        mute = ctypes.c_int(0)
        cur = ctypes.c_float(0.0)
        mn = ctypes.c_float(0.0)
        mx = ctypes.c_float(0.0)
        step = ctypes.c_float(0.0)
        _com_vtable_fn(epv_ptr, 15, ctypes.c_long, ctypes.POINTER(ctypes.c_int))(
            epv_ptr, ctypes.byref(mute)
        )
        _com_vtable_fn(epv_ptr, 8, ctypes.c_long, ctypes.POINTER(ctypes.c_float))(
            epv_ptr, ctypes.byref(cur)
        )
        _com_vtable_fn(
            epv_ptr,
            20,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
            ctypes.POINTER(ctypes.c_float),
        )(epv_ptr, ctypes.byref(mn), ctypes.byref(mx), ctypes.byref(step))
        return {
            "ok": True,
            "mute": bool(mute.value),
            "cur_db": round(cur.value, 2),
            "min_db": round(mn.value, 2),
            "max_db": round(mx.value, 2),
            "step_db": round(step.value, 3),
        }
    finally:
        _com_release(epv_ptr)


def _measure_simultaneous_drift(
    ole32: Any,
    pb_dev: ctypes.c_void_p,
    cap_dev: ctypes.c_void_p,
    duration_s: float,
    pb_channels: int = 2,
    cap_channels: int = 2,
    target_sr: int = 48000,
) -> dict[str, Any]:
    """Run silent full-duplex event-driven WASAPI stream and measure GetPosition QPC rate on both clocks."""
    k32, _ = _setup_win32_apis()
    pb_ac = _activate_audio_client(pb_dev)
    cap_ac = _activate_audio_client(cap_dev)
    pb_render = ctypes.c_void_p()
    cap_client = ctypes.c_void_p()
    pb_clk = ctypes.c_void_p()
    cap_clk = ctypes.c_void_p()
    pb_ev = k32.CreateEventW(None, False, False, None)
    cap_ev = k32.CreateEventW(None, False, False, None)
    try:
        wf_pb = _make_waveformat(target_sr, 24, 24, channels=pb_channels)
        if not _is_format_supported(ole32, pb_ac, AUDCLNT_SHAREMODE_EXCLUSIVE, wf_pb)[0]:
            wf_pb = _make_waveformat(target_sr, 16, 16, channels=pb_channels)
        wf_cap = _make_waveformat(target_sr, 24, 24, channels=cap_channels)
        if not _is_format_supported(ole32, cap_ac, AUDCLNT_SHAREMODE_EXCLUSIVE, wf_cap)[0]:
            wf_cap = _make_waveformat(target_sr, 16, 16, channels=cap_channels)

        init_pb = _com_vtable_fn(
            pb_ac,
            3,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_uint32,
            ctypes.c_int64,
            ctypes.c_int64,
            ctypes.POINTER(WAVEFORMATEXTENSIBLE),
            ctypes.c_void_p,
        )
        init_cap = _com_vtable_fn(
            cap_ac,
            3,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_uint32,
            ctypes.c_int64,
            ctypes.c_int64,
            ctypes.POINTER(WAVEFORMATEXTENSIBLE),
            ctypes.c_void_p,
        )
        flags_ex = AUDCLNT_STREAMFLAGS_NOPERSIST | AUDCLNT_STREAMFLAGS_EVENTCALLBACK
        hr_pb = init_pb(
            pb_ac, AUDCLNT_SHAREMODE_EXCLUSIVE, flags_ex, 100000, 100000, ctypes.byref(wf_pb), None
        )
        hr_cap = init_cap(
            cap_ac, AUDCLNT_SHAREMODE_EXCLUSIVE, flags_ex, 100000, 100000, ctypes.byref(wf_cap), None
        )
        if hr_pb != 0 or hr_cap != 0:
            return {
                "ok": False,
                "error": (
                    f"Exclusive EventCallback Init failed "
                    f"pb=0x{hr_pb & 0xFFFFFFFF:08X} cap=0x{hr_cap & 0xFFFFFFFF:08X}"
                ),
            }

        _com_vtable_fn(pb_ac, 13, ctypes.c_long, ctypes.c_void_p)(pb_ac, pb_ev)
        _com_vtable_fn(cap_ac, 13, ctypes.c_long, ctypes.c_void_p)(cap_ac, cap_ev)

        get_buf_sz = lambda ac: _com_vtable_fn(
            ac, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_uint)
        )
        get_svc = lambda ac, iid, out: _com_vtable_fn(
            ac, 14, ctypes.c_long, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
        )(ac, ctypes.byref(iid), ctypes.byref(out))

        pb_buf_frames = ctypes.c_uint(0)
        get_buf_sz(pb_ac)(pb_ac, ctypes.byref(pb_buf_frames))
        for svc_name, ac, iid, out_ptr in (
            ("IAudioRenderClient", pb_ac, IID_IAudioRenderClient, pb_render),
            ("IAudioCaptureClient", cap_ac, IID_IAudioCaptureClient, cap_client),
            ("IAudioClock(render)", pb_ac, IID_IAudioClock, pb_clk),
            ("IAudioClock(capture)", cap_ac, IID_IAudioClock, cap_clk),
        ):
            hr_svc = get_svc(ac, iid, out_ptr)
            if hr_svc != 0 or not out_ptr.value:
                return {
                    "ok": False,
                    "error": f"IAudioClient::GetService({svc_name}) failed: 0x{hr_svc & 0xFFFFFFFF:08X}",
                }

        pb_get_buf = _com_vtable_fn(
            pb_render, 3, ctypes.c_long, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)
        )
        pb_rel_buf = _com_vtable_fn(
            pb_render, 4, ctypes.c_long, ctypes.c_uint, ctypes.c_uint32
        )
        cap_next_pkt = _com_vtable_fn(
            cap_client, 5, ctypes.c_long, ctypes.POINTER(ctypes.c_uint)
        )
        cap_get_buf = _com_vtable_fn(
            cap_client,
            3,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
        )
        cap_rel_buf = _com_vtable_fn(cap_client, 4, ctypes.c_long, ctypes.c_uint)

        clk_freq_fn = lambda c, pf: _com_vtable_fn(
            c, 3, ctypes.c_long, ctypes.POINTER(ctypes.c_uint64)
        )(c, pf)
        clk_pos_fn = lambda c, pp, pq: _com_vtable_fn(
            c, 4, ctypes.c_long, ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64)
        )(c, pp, pq)

        pb_freq = ctypes.c_uint64(0)
        cap_freq = ctypes.c_uint64(0)
        clk_freq_fn(pb_clk, ctypes.byref(pb_freq))
        clk_freq_fn(cap_clk, ctypes.byref(cap_freq))

        data_ptr = ctypes.c_void_p()
        if pb_get_buf(pb_render, pb_buf_frames.value, ctypes.byref(data_ptr)) == 0:
            pb_rel_buf(pb_render, pb_buf_frames.value, AUDCLNT_BUFFERFLAGS_SILENT)

        _com_vtable_fn(pb_ac, 10, ctypes.c_long)(pb_ac)
        _com_vtable_fn(cap_ac, 10, ctypes.c_long)(cap_ac)

        t_start = time.perf_counter()
        samples: list[tuple[int, int, int, int]] = []
        warmup_done = False
        cap_pkts = 0
        cap_frames = 0
        cap_nonzero = 0
        while True:
            k32.WaitForSingleObject(pb_ev, 50)
            elapsed = time.perf_counter() - t_start
            if pb_get_buf(pb_render, pb_buf_frames.value, ctypes.byref(data_ptr)) == 0:
                pb_rel_buf(pb_render, pb_buf_frames.value, AUDCLNT_BUFFERFLAGS_SILENT)
            while True:
                pkt = ctypes.c_uint(0)
                if cap_next_pkt(cap_client, ctypes.byref(pkt)) != 0 or pkt.value == 0:
                    break
                c_ptr = ctypes.c_void_p()
                c_frames = ctypes.c_uint(0)
                c_flags = ctypes.c_uint32(0)
                if (
                    cap_get_buf(
                        cap_client,
                        ctypes.byref(c_ptr),
                        ctypes.byref(c_frames),
                        ctypes.byref(c_flags),
                        None,
                        None,
                    )
                    == 0
                ):
                    cap_pkts += 1
                    cap_frames += c_frames.value
                    raw = (
                        ctypes.c_ubyte * (c_frames.value * wf_cap.Format.nBlockAlign)
                    ).from_address(c_ptr.value)
                    if any(raw):
                        cap_nonzero += 1
                    cap_rel_buf(cap_client, c_frames.value)
                else:
                    break

            if not warmup_done and elapsed >= 1.0:
                warmup_done = True
                p_pos, p_qpc = ctypes.c_uint64(0), ctypes.c_uint64(0)
                c_pos, c_qpc = ctypes.c_uint64(0), ctypes.c_uint64(0)
                clk_pos_fn(pb_clk, ctypes.byref(p_pos), ctypes.byref(p_qpc))
                clk_pos_fn(cap_clk, ctypes.byref(c_pos), ctypes.byref(c_qpc))
                samples.append((p_pos.value, p_qpc.value, c_pos.value, c_qpc.value))
            elif warmup_done and elapsed >= 1.0 + duration_s:
                p_pos, p_qpc = ctypes.c_uint64(0), ctypes.c_uint64(0)
                c_pos, c_qpc = ctypes.c_uint64(0), ctypes.c_uint64(0)
                clk_pos_fn(pb_clk, ctypes.byref(p_pos), ctypes.byref(p_qpc))
                clk_pos_fn(cap_clk, ctypes.byref(c_pos), ctypes.byref(c_qpc))
                samples.append((p_pos.value, p_qpc.value, c_pos.value, c_qpc.value))
                break

        _com_vtable_fn(pb_ac, 11, ctypes.c_long)(pb_ac)
        _com_vtable_fn(cap_ac, 11, ctypes.c_long)(cap_ac)

        if len(samples) < 2 or pb_freq.value == 0:
            return {"ok": False, "error": "Insufficient GetPosition samples collected"}

        p0, pq0, c0, cq0 = samples[0]
        p1, pq1, c1, cq1 = samples[-1]
        pb_dt_s = (pq1 - pq0) / 1e7
        if pb_dt_s <= 0.0:
            return {"ok": False, "error": "Non-positive QPC elapsed time"}

        pb_actual_hz = ((p1 - p0) / pb_freq.value) * target_sr / pb_dt_s
        pb_ppm = (pb_actual_hz - target_sr) / target_sr * 1e6

        cap_dt_s = (cq1 - cq0) / 1e7 if cq1 > cq0 else 0.0
        cap_stalled = (c1 == c0) or (cap_dt_s <= 0.0) or (cap_pkts == 0) or (cap_freq.value == 0)
        res: dict[str, Any] = {
            "ok": True,
            "mode": "Exclusive(EventCallback)",
            "nominal_hz": target_sr,
            "measured_seconds": round(pb_dt_s, 3),
            "pb_freq": pb_freq.value,
            "pb_actual_hz": round(pb_actual_hz, 4),
            "pb_ppm_vs_qpc": round(pb_ppm, 2),
            "cap_freq": cap_freq.value,
            "cap_pkts": cap_pkts,
            "cap_frames": cap_frames,
            "cap_nonzero_pkts": cap_nonzero,
            "cap_stalled": cap_stalled,
        }
        if not cap_stalled:
            cap_actual_hz = ((c1 - c0) / cap_freq.value) * target_sr / cap_dt_s
            cap_ppm = (cap_actual_hz - target_sr) / target_sr * 1e6
            rel_ppm = (cap_actual_hz - pb_actual_hz) / target_sr * 1e6
            res.update(
                {
                    "cap_actual_hz": round(cap_actual_hz, 4),
                    "cap_ppm_vs_qpc": round(cap_ppm, 2),
                    "rel_drift_ppm": round(rel_ppm, 2),
                    "drift_samples_per_min": round((cap_actual_hz - pb_actual_hz) * 60.0, 2),
                }
            )
        else:
            res["cap_note"] = (
                "Capture endpoint stalled at 0 packets in WASAPI Exclusive EventCallback mode."
            )
        return res
    finally:
        if pb_ev:
            k32.CloseHandle(pb_ev)
        if cap_ev:
            k32.CloseHandle(cap_ev)
        _com_release(pb_clk)
        _com_release(cap_clk)
        _com_release(pb_render)
        _com_release(cap_client)
        _com_release(pb_ac)
        _com_release(cap_ac)


def _probe_wasapi_endpoints(
    device: DeviceInfo,
    parsed: ParsedDescriptors,
    drift_seconds: float = 15.0,
    rates: Optional[list[int]] = None,
    container_ids: Optional[set[str]] = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Probe active WASAPI render/capture endpoints for device."""
    _require_windows()
    ole32 = ctypes.WinDLL("ole32")
    hr_init = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    must_uninit = hr_init in (0, 1)
    enum_ptr = ctypes.c_void_p()
    endpoints: list[dict[str, Any]] = []
    errors: list[str] = []

    vid_pid_substr = f"VID_{device.vid:04X}&PID_{device.pid:04X}"
    pb_ch = max(
        (iface.channels for iface in parsed.audio_interfaces if iface.direction == "out" and iface.channels > 0),
        default=2,
    )
    cap_ch = max(
        (iface.channels for iface in parsed.audio_interfaces if iface.direction == "in" and iface.channels > 0),
        default=2,
    )
    if rates:
        test_rates = list(rates)
    else:
        desc_rates = sorted(
            {r for iface in parsed.audio_interfaces for r in iface.sample_rates if r > 0}
        )
        test_rates = desc_rates if desc_rates else list(DEFAULT_WASAPI_RATES)

    fmt_specs = [
        ("PCM16", 16, 16, False),
        ("PCM24_packed", 24, 24, False),
        ("PCM24_in_32", 32, 24, False),
        ("PCM32", 32, 32, False),
    ]

    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enum_ptr),
        )
        if hr != 0:
            errors.append(f"CoCreateInstance(MMDeviceEnumerator) failed: 0x{hr & 0xFFFFFFFF:08X}")
            return endpoints, errors

        pb_match = _find_wasapi_endpoint(
            ole32,
            enum_ptr,
            eRender,
            vid_pid_substr,
            device.product,
            container_ids=container_ids,
        )
        cap_match = _find_wasapi_endpoint(
            ole32,
            enum_ptr,
            eCapture,
            vid_pid_substr,
            device.product,
            container_ids=container_ids,
        )

        try:
            for direction, match, channels in (
                ("render", pb_match, pb_ch),
                ("capture", cap_match, cap_ch),
            ):
                if match is None:
                    continue
                dev_ptr, ep_name, dev_fmt = match
                ep_entry: dict[str, Any] = {
                    "direction": direction,
                    "name": ep_name,
                    "mix_format": dev_fmt,
                    "volume": _query_endpoint_volume(dev_ptr),
                    "format_matrix": {},
                }
                ac_ptr: Optional[ctypes.c_void_p] = None
                try:
                    ac_ptr = _activate_audio_client(dev_ptr)
                    for sr in test_rates:
                        row: dict[str, Any] = {}
                        for label, cbits, vbits, is_flt in fmt_specs:
                            wf = _make_waveformat(sr, cbits, vbits, channels=channels, is_float=is_flt)
                            ok_ex, code_ex = _is_format_supported(
                                ole32, ac_ptr, AUDCLNT_SHAREMODE_EXCLUSIVE, wf
                            )
                            ok_sh, code_sh = _is_format_supported(
                                ole32, ac_ptr, AUDCLNT_SHAREMODE_SHARED, wf
                            )
                            row[label] = {
                                "excl": ok_ex,
                                "excl_hr": code_ex,
                                "shared": ok_sh,
                                "shared_hr": code_sh,
                            }
                        ep_entry["format_matrix"][str(sr)] = row

                    if direction == "render":
                        switch_rates = [r for r in (44100, 48000, 96000, 192000) if r in test_rates]
                        if not switch_rates:
                            switch_rates = test_rates[:4]
                        if len(switch_rates) >= 2:
                            switch_rates.append(switch_rates[0])
                        switch_latencies: list[dict[str, Any]] = []
                        for sr in switch_rates:
                            test_ac = _activate_audio_client(dev_ptr)
                            try:
                                wf = _make_waveformat(sr, 24, 24, channels=channels)
                                if not _is_format_supported(ole32, test_ac, AUDCLNT_SHAREMODE_EXCLUSIVE, wf)[0]:
                                    wf = _make_waveformat(sr, 16, 16, channels=channels)
                                init_fn = _com_vtable_fn(
                                    test_ac,
                                    3,
                                    ctypes.c_long,
                                    ctypes.c_int,
                                    ctypes.c_uint32,
                                    ctypes.c_int64,
                                    ctypes.c_int64,
                                    ctypes.POINTER(WAVEFORMATEXTENSIBLE),
                                    ctypes.c_void_p,
                                )
                                get_period = _com_vtable_fn(
                                    test_ac,
                                    9,
                                    ctypes.c_long,
                                    ctypes.POINTER(ctypes.c_int64),
                                    ctypes.POINTER(ctypes.c_int64),
                                )
                                def_p, min_p = ctypes.c_int64(0), ctypes.c_int64(0)
                                get_period(test_ac, ctypes.byref(def_p), ctypes.byref(min_p))
                                dur = max(def_p.value, 100000)
                                t0 = time.perf_counter()
                                hr_i = init_fn(
                                    test_ac,
                                    AUDCLNT_SHAREMODE_EXCLUSIVE,
                                    AUDCLNT_STREAMFLAGS_NOPERSIST,
                                    dur,
                                    dur,
                                    ctypes.byref(wf),
                                    None,
                                )
                                if hr_i == 0:
                                    start_fn = _com_vtable_fn(test_ac, 10, ctypes.c_long)
                                    stop_fn = _com_vtable_fn(test_ac, 11, ctypes.c_long)
                                    hr_s = start_fn(test_ac)
                                    t1 = time.perf_counter()
                                    stop_fn(test_ac)
                                    switch_latencies.append(
                                        {
                                            "rate": sr,
                                            "ok": hr_s == 0,
                                            "ms": round((t1 - t0) * 1000.0, 2),
                                        }
                                    )
                                else:
                                    switch_latencies.append(
                                        {
                                            "rate": sr,
                                            "ok": False,
                                            "hr": f"0x{hr_i & 0xFFFFFFFF:08X}",
                                        }
                                    )
                            finally:
                                _com_release(test_ac)
                        ep_entry["rate_switch_latencies"] = switch_latencies
                except OSError as exc:
                    errors.append(f"WASAPI {direction} probe failed: {exc}")
                finally:
                    _com_release(ac_ptr)
                endpoints.append(ep_entry)

            if pb_match is not None and cap_match is not None and drift_seconds > 0:
                try:
                    drift_rate = 48000 if 48000 in test_rates else test_rates[0]
                    drift_res = _measure_simultaneous_drift(
                        ole32,
                        pb_match[0],
                        cap_match[0],
                        drift_seconds,
                        pb_channels=pb_ch,
                        cap_channels=cap_ch,
                        target_sr=drift_rate,
                    )
                    endpoints[0]["simultaneous_drift"] = drift_res
                except OSError as exc:
                    errors.append(f"WASAPI simultaneous drift probe failed: {exc}")
        finally:
            if pb_match is not None:
                _com_release(pb_match[0])
            if cap_match is not None:
                _com_release(cap_match[0])
    finally:
        _com_release(enum_ptr)
        if must_uninit:
            ole32.CoUninitialize()

    return endpoints, errors


# ---------------------------------------------------------------------------
# WinUSB candidate path discovery
# ---------------------------------------------------------------------------

def find_winusb_candidate_paths(
    vid: int,
    pid: int,
    winusb_guid: Optional[str] = None,
) -> list[tuple[str, str]]:
    """Find candidate WinUSB device interface paths for VID/PID."""
    guid_strs: list[str] = []
    if winusb_guid:
        guid_strs.append(winusb_guid)
    reg_guids, _, _ = _lookup_registry_usb_info(vid, pid)
    guid_strs.extend(reg_guids)
    guid_strs.append("{A5DCBF10-6530-11D2-901F-00C04FB951ED}")  # GUID_DEVINTERFACE_USB_DEVICE

    target_substr = f"VID_{vid:04X}&PID_{pid:04X}"
    seen_paths: set[str] = set()
    matches: list[tuple[str, str]] = []
    for g_str in guid_strs:
        try:
            g = GUID.from_str(g_str)
        except ValueError:
            continue
        for p, inst in enum_device_interfaces(g):
            if target_substr in inst.upper() and p.lower() not in seen_paths:
                seen_paths.add(p.lower())
                matches.append((p, inst))
    matches.sort(key=lambda item: (0 if "MI_00" in item[1].upper() else 1, item[1]))
    return matches


# ---------------------------------------------------------------------------
# WindowsBackend implementing ProbeBackend
# ---------------------------------------------------------------------------

class WindowsBackend:
    """Windows ProbeBackend using SetupAPI/Hub IOCTLs, hid.dll, KS, WASAPI, and optional WinUSB."""

    def list_devices(self) -> list[DeviceInfo]:
        devices: list[DeviceInfo] = []
        with contextlib.closing(_iter_connected_usb_ports()) as ports:
            for k32, _hub_path, hub_inst, h_hub, port, conn in ports:
                if conn.DeviceIsHub:
                    continue
                try:
                    cfg_raw = _read_usb_config_raw(k32, h_hub, port)
                except UsbTransportError:
                    continue
                if not _raw_config_has_audio_interface(cfg_raw):
                    continue

                dd = conn.DeviceDescriptor
                strings = _read_usb_strings(
                    k32, h_hub, port, (dd.iManufacturer, dd.iProduct, dd.iSerialNumber)
                )
                speed = _USB_SPEED_MAP.get(conn.Speed, f"Unknown({conn.Speed})")
                devices.append(
                    DeviceInfo(
                        vid=int(dd.idVendor),
                        pid=int(dd.idProduct),
                        bcd_device=int(dd.bcdDevice),
                        bcd_usb=int(dd.bcdUSB),
                        speed=speed,
                        device_class=int(dd.bDeviceClass),
                        device_subclass=int(dd.bDeviceSubClass),
                        device_protocol=int(dd.bDeviceProtocol),
                        max_packet_size0=int(dd.bMaxPacketSize0),
                        manufacturer=strings.get(dd.iManufacturer),
                        product=strings.get(dd.iProduct),
                        serial=strings.get(dd.iSerialNumber),
                        address=int(conn.DeviceAddress),
                        port_path=f"{hub_inst}#port{port}",
                        instance_id=hub_inst,
                    )
                )
        return devices

    def read_descriptors(
        self,
        vid: int,
        pid: int,
        bus: Optional[int] = None,
        addr: Optional[int] = None,
    ) -> tuple[DeviceInfo, ParsedDescriptors]:
        with contextlib.closing(_iter_connected_usb_ports()) as ports:
            for k32, _hub_path, hub_inst, h_hub, port, conn in ports:
                dd = conn.DeviceDescriptor
                if dd.idVendor != vid or dd.idProduct != pid:
                    continue
                if addr is not None and conn.DeviceAddress != addr:
                    continue

                dev_raw = _hub_get_descriptor(k32, h_hub, port, 0x01, 0, 0, 18) or bytes(dd)
                cfg_raw = _read_usb_config_raw(k32, h_hub, port)
                strings = _read_usb_strings(k32, h_hub, port, range(1, 32))
                speed = _USB_SPEED_MAP.get(conn.Speed, f"Unknown({conn.Speed})")

                parsed = parse_config_descriptor(cfg_raw)
                parsed.raw_device_hex = dev_raw.hex()
                parsed.strings = strings

                if dd.bcdUSB >= 0x0201:
                    bos_hdr = _hub_get_descriptor(k32, h_hub, port, 0x0F, 0, 0, 5)
                    if bos_hdr and len(bos_hdr) >= 4:
                        bos_len = struct.unpack_from("<H", bos_hdr, 2)[0]
                        bos_raw = _hub_get_descriptor(k32, h_hub, port, 0x0F, 0, 0, bos_len)
                        if bos_raw:
                            parsed.raw_bos_hex = bos_raw.hex()

                if dd.bcdUSB >= 0x0200:
                    qual_raw = _hub_get_descriptor(k32, h_hub, port, 0x06, 0, 0, 10)
                    if qual_raw and len(qual_raw) >= 10:
                        parsed.raw_qualifier_hex = qual_raw.hex()

                _enrich_hid_interfaces_win32(vid, pid, parsed)

                info = DeviceInfo(
                    vid=int(dd.idVendor),
                    pid=int(dd.idProduct),
                    bcd_device=int(dd.bcdDevice),
                    bcd_usb=int(dd.bcdUSB),
                    speed=speed,
                    device_class=int(dd.bDeviceClass),
                    device_subclass=int(dd.bDeviceSubClass),
                    device_protocol=int(dd.bDeviceProtocol),
                    max_packet_size0=int(dd.bMaxPacketSize0),
                    manufacturer=strings.get(dd.iManufacturer),
                    product=strings.get(dd.iProduct),
                    serial=strings.get(dd.iSerialNumber),
                    address=int(conn.DeviceAddress),
                    port_path=f"{hub_inst}#port{port}",
                    instance_id=hub_inst,
                )
                return info, parsed

        raise UsbTransportError(
            "NO_DEVICE",
            f"USB device VID_{vid:04X}&PID_{pid:04X} not found on any connected USB hub port",
        )

    def probe_os_stack(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
        drift_seconds: float = 15.0,
        rates: Optional[list[int]] = None,
    ) -> OsStackReport:
        report = OsStackReport(
            os_name="windows",
            elevated=_is_windows_admin(),
        )
        _, bound_drivers, container_ids = _lookup_registry_usb_info(device.vid, device.pid)
        report.bound_drivers.update(bound_drivers)

        try:
            report.ks_filters = probe_ks_properties(device.vid, device.pid)
        except Exception as exc:
            report.errors.append(f"KS property probe failed: {exc}")

        try:
            wasapi_eps, wasapi_errs = _probe_wasapi_endpoints(
                device,
                parsed,
                drift_seconds=drift_seconds,
                rates=rates,
                container_ids=container_ids,
            )
            report.wasapi_endpoints = wasapi_eps
            report.errors.extend(wasapi_errs)
        except Exception as exc:
            report.errors.append(f"WASAPI probe failed: {exc}")

        return report

    def open_control_transport(
        self,
        device: DeviceInfo,
        parsed: Optional[ParsedDescriptors] = None,
        winusb_guid: Optional[str] = None,
    ) -> ControlTransport:
        k32, _ = _setup_win32_apis()
        winusb = _setup_winusb_api()

        matches = find_winusb_candidate_paths(
            device.vid, device.pid, winusb_guid=winusb_guid
        )
        if not matches:
            raise UsbTransportError(
                "UNAVAILABLE",
                f"No WinUSB device interface found for VID_{device.vid:04X}&PID_{device.pid:04X} "
                "(expected when inbox usbaudio2.sys/usbaudio.sys owns the device).",
            )

        last_err = 0
        for path, inst in matches:
            h = k32.CreateFileW(
                path,
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                FILE_FLAG_OVERLAPPED,
                None,
            )
            if not h or h == INVALID_HANDLE_VALUE:
                last_err = ctypes.get_last_error()
                continue
            wusb_h = ctypes.c_void_p()
            if winusb.WinUsb_Initialize(h, ctypes.byref(wusb_h)):
                return WinUsbControlTransport(
                    k32=k32,
                    winusb=winusb,
                    file_handle=h,
                    winusb_handle=wusb_h,
                    path=path,
                    instance_id=inst,
                )
            last_err = ctypes.get_last_error()
            k32.CloseHandle(h)

        raise UsbTransportError(
            "UNAVAILABLE",
            f"WinUsb_Initialize failed across {len(matches)} candidate path(s) for "
            f"VID_{device.vid:04X}&PID_{device.pid:04X} (last Win32 error {last_err}; "
            "device is likely owned by inbox usbaudio2.sys/usbaudio.sys).",
        )

    def probe_isoch_streaming(
        self,
        device: DeviceInfo,
        parsed: ParsedDescriptors,
        rates: Optional[list[int]] = None,
        duration_s: float = 1.0,
    ) -> IsochProbeReport:
        return IsochProbeReport(
            executed=False,
            skip_reason=(
                "Raw isochronous probing requires elevated Linux libusb-1.0; "
                "Windows uses WASAPI/KS OS stack probing."
            ),
        )


assert isinstance(WindowsBackend(), ProbeBackend)
