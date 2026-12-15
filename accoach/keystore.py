"""Keep API keys encrypted at rest.

On Windows, keys are encrypted with DPAPI (the same mechanism Windows uses for
saved browser passwords): only your Windows account on this PC can decrypt
them, so copying data/llm_profiles.json elsewhere doesn't expose the key.
Elsewhere (the simulator and tests), they're stored obfuscated only, and the
file says so.
"""

import base64
import ctypes
import os
import sys

IS_WIN = os.name == "nt"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data, protect):
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None, None, None, None, 0x01, ctypes.byref(blob_out))   # 0x01: no UI
    if not ok:
        raise OSError("Windows couldn't " + ("encrypt" if protect else "decrypt") + " the key")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def protect(secret):
    """Returns a string safe to write to disk, or "" for no secret."""
    if not secret:
        return ""
    raw = secret.encode("utf-8")
    if IS_WIN:
        return "dpapi:" + base64.b64encode(_dpapi(raw, True)).decode("ascii")
    return "plain:" + base64.b64encode(raw).decode("ascii")


def unprotect(stored):
    if not stored:
        return ""
    kind, _, data = stored.partition(":")
    raw = base64.b64decode(data)
    if kind == "dpapi":
        if not IS_WIN:
            raise OSError("this key was encrypted on Windows and can only be read there")
        return _dpapi(raw, False).decode("utf-8")
    if kind == "plain":
        return raw.decode("utf-8")
    raise ValueError(f"unknown key format {kind!r}")


def scheme():
    return "Windows DPAPI (only your Windows account can read it)" if IS_WIN else \
        f"not encrypted on {sys.platform} (obfuscated only)"
