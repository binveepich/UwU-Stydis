"""The saved token, encrypted for the current Windows user (DPAPI). Another user or computer cannot read it.

An encrypted value looks like "dpapi:<base64>". Plain text, as written by hand into settings.json, is still accepted.
"""
import base64
import ctypes
import os

PREFIX = "dpapi:"
_UI_FORBIDDEN = 1


class SecretError(Exception):
    """The value cannot be encrypted or decrypted here."""


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _crypt(function, data):
    if os.name != "nt":
        raise SecretError("encrypted tokens need Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    call = getattr(crypt32, function)
    call.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_uint32, ctypes.POINTER(_Blob)]
    call.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(data, len(data))
    source, result = _Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p)), _Blob()
    if not call(ctypes.byref(source), None, None, None, None, _UI_FORBIDDEN, ctypes.byref(result)):
        raise SecretError("Windows error %d" % ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(result.data)


def is_protected(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def protect(text):
    return PREFIX + base64.b64encode(_crypt("CryptProtectData", text.encode("utf-8"))).decode("ascii")


def unprotect(value):
    """The plain text of a value made by protect(). Any other value comes back unchanged."""
    if not is_protected(value):
        return value
    try:
        return _crypt("CryptUnprotectData", base64.b64decode(value[len(PREFIX):], validate=True)).decode("utf-8")
    except ValueError as exc:
        raise SecretError("damaged value") from exc
