from __future__ import annotations

import sys
from typing import Any

# ITaskbarList3 progress flags
TBPF_NOPROGRESS = 0x0
TBPF_INDETERMINATE = 0x1
TBPF_NORMAL = 0x2
TBPF_ERROR = 0x4
TBPF_PAUSED = 0x8


class WindowsTaskbarProgress:
    """Zero-dependency ctypes wrapper for Windows 7/10/11 taskbar icon progress."""

    def __init__(self) -> None:
        self._ptr: Any = None
        self._set_value_fn: Any = None
        self._set_state_fn: Any = None
        self._available = False

        if sys.platform == "win32":
            self._init_com()

    def _init_com(self) -> None:
        try:
            import ctypes
            from ctypes import POINTER, Structure, byref, c_ulonglong, c_void_p, HRESULT
            from ctypes.wintypes import DWORD, HWND, WORD

            class GUID(Structure):
                _fields_ = [
                    ("Data1", DWORD),
                    ("Data2", WORD),
                    ("Data3", WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            clsid_taskbar = GUID(
                0x56FDF344,
                0xFD6D,
                0x11D0,
                (ctypes.c_ubyte * 8)(0x95, 0x8A, 0x00, 0x60, 0x97, 0xC9, 0xA0, 0x90),
            )
            iid_taskbar3 = GUID(
                0xEA1AFB91,
                0x9E28,
                0x4B86,
                (ctypes.c_ubyte * 8)(0x90, 0xE9, 0x9E, 0x9F, 0x8A, 0x5E, 0xEF, 0xAF),
            )

            ole32 = ctypes.windll.ole32
            ole32.CoInitialize(None)

            ptr = c_void_p()
            CLSCTX_INPROC_SERVER = 0x1
            hr = ole32.CoCreateInstance(
                byref(clsid_taskbar),
                None,
                CLSCTX_INPROC_SERVER,
                byref(iid_taskbar3),
                byref(ptr),
            )
            if hr != 0 or not ptr.value:
                return

            # Read COM vtable:
            # 0..2: IUnknown, 3: HrInit, 4..7: ITaskbarList, 8: ITaskbarList2,
            # 9: SetProgressValue, 10: SetProgressState
            vtable = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
            hr_init_proto = ctypes.WINFUNCTYPE(HRESULT, c_void_p)
            set_val_proto = ctypes.WINFUNCTYPE(HRESULT, c_void_p, HWND, c_ulonglong, c_ulonglong)
            set_state_proto = ctypes.WINFUNCTYPE(HRESULT, c_void_p, HWND, ctypes.c_int)

            hr_init = hr_init_proto(vtable[3])
            if hr_init(ptr) != 0:
                return

            self._ptr = ptr
            self._set_value_fn = set_val_proto(vtable[9])
            self._set_state_fn = set_state_proto(vtable[10])
            self._available = True
        except Exception:
            self._available = False

    def set_progress(self, hwnd: int, fraction: float) -> None:
        if not self._available or not hwnd:
            return
        try:
            clamped = max(0.0, min(1.0, fraction))
            self._set_state_fn(self._ptr, hwnd, TBPF_NORMAL)
            self._set_value_fn(self._ptr, hwnd, int(round(clamped * 1000)), 1000)
        except Exception:
            pass

    def set_state(self, hwnd: int, state: int) -> None:
        if not self._available or not hwnd:
            return
        try:
            self._set_state_fn(self._ptr, hwnd, state)
        except Exception:
            pass

    def clear(self, hwnd: int) -> None:
        self.set_state(hwnd, TBPF_NOPROGRESS)
