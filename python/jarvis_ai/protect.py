"""Platform protection for local secrets.

Windows: DPAPI (CryptProtectData), tied to the signed-in Windows account.
Other systems: no DPAPI; callers use another protection (see vault.py).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os


class ProtectError(RuntimeError):
    """The operating system could not protect or unprotect data."""


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data: bytes, encrypt: bool) -> bytes:
    if os.name != "nt":
        raise ProtectError("Windows DPAPI is only available on Windows.")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    in_blob = _DATA_BLOB(len(data), buf)
    out_blob = _DATA_BLOB()
    fn = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    if not fn(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise ProtectError("Windows could not protect the secret data.")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)
