"""Windows handle checks and creation-time private ACLs. Never chmod after writing."""

import ctypes as c
from ctypes import wintypes as w
import msvcrt
import os
from pathlib import Path

kernel = c.WinDLL("kernel32", use_last_error=True)
adv = c.WinDLL("advapi32", use_last_error=True)
READ_CONTROL = 0x20000
OPEN_REPARSE_POINT = 0x00200000
BACKUP_SEMANTICS = 0x02000000
REPARSE_POINT = 0x400


class Attributes(c.Structure):
    _fields_ = [("size", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]


class FileInfo(c.Structure):
    _fields_ = [
        ("attributes", w.DWORD),
        ("times", w.FILETIME * 3),
        ("volume", w.DWORD),
        ("size", w.DWORD * 2),
        ("links", w.DWORD),
        ("index", w.DWORD * 2),
    ]


kernel.CreateFileW.argtypes = [
    w.LPCWSTR,
    w.DWORD,
    w.DWORD,
    c.POINTER(Attributes),
    w.DWORD,
    w.DWORD,
    w.HANDLE,
]
kernel.CreateFileW.restype = w.HANDLE
kernel.CreateDirectoryW.argtypes = [w.LPCWSTR, c.POINTER(Attributes)]
kernel.CreateDirectoryW.restype = w.BOOL
kernel.GetFileInformationByHandle.argtypes = [w.HANDLE, c.POINTER(FileInfo)]
kernel.GetFileInformationByHandle.restype = w.BOOL
kernel.GetFinalPathNameByHandleW.argtypes = [w.HANDLE, w.LPWSTR, w.DWORD, w.DWORD]
kernel.GetFinalPathNameByHandleW.restype = w.DWORD
kernel.GetFileType.argtypes = [w.HANDLE]
kernel.GetFileType.restype = w.DWORD
kernel.WriteFile.argtypes = [w.HANDLE, w.LPCVOID, w.DWORD, w.LPDWORD, w.LPVOID]
kernel.WriteFile.restype = w.BOOL
kernel.FlushFileBuffers.argtypes = [w.HANDLE]
kernel.FlushFileBuffers.restype = w.BOOL
kernel.CloseHandle.argtypes = [w.HANDLE]
kernel.CloseHandle.restype = w.BOOL
kernel.LocalFree.argtypes = [w.HLOCAL]
kernel.LocalFree.restype = w.HLOCAL

adv.GetSecurityInfo.argtypes = [
    w.HANDLE,
    c.c_int,
    w.DWORD,
    c.POINTER(w.LPVOID),
    c.POINTER(w.LPVOID),
    c.POINTER(w.LPVOID),
    c.POINTER(w.LPVOID),
    c.POINTER(w.LPVOID),
]
adv.GetSecurityInfo.restype = w.DWORD
adv.GetSecurityDescriptorControl.argtypes = [w.LPVOID, w.LPWORD, w.LPDWORD]
adv.GetSecurityDescriptorControl.restype = w.BOOL
adv.EqualSid.argtypes = [w.LPVOID, w.LPVOID]
adv.EqualSid.restype = w.BOOL
adv.GetAce.argtypes = [w.LPVOID, w.DWORD, c.POINTER(w.LPVOID)]
adv.GetAce.restype = w.BOOL
adv.IsWellKnownSid.argtypes = [w.LPVOID, c.c_int]
adv.IsWellKnownSid.restype = w.BOOL
adv.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, w.PHANDLE]
adv.OpenProcessToken.restype = w.BOOL
adv.GetTokenInformation.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD, w.LPDWORD]
adv.GetTokenInformation.restype = w.BOOL
adv.ConvertSidToStringSidW.argtypes = [w.LPVOID, c.POINTER(w.LPWSTR)]
adv.ConvertSidToStringSidW.restype = w.BOOL
adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
    w.LPCWSTR,
    w.DWORD,
    c.POINTER(w.LPVOID),
    w.LPDWORD,
]
adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL


def require(result):
    if not result:
        raise c.WinError(c.get_last_error())


def verified_handle(path, access, share, attributes, creation, flags=0):
    handle = w.HANDLE(
        kernel.CreateFileW(
            str(path), access, share, attributes, creation, OPEN_REPARSE_POINT | flags, None
        )
    )
    if handle.value == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        info = FileInfo()
        require(kernel.GetFileInformationByHandle(handle, c.byref(info)))
        buf = c.create_unicode_buffer(32768)
        n = kernel.GetFinalPathNameByHandleW(handle, buf, len(buf), 0)
        require(n)
        if (
            n >= len(buf)
            or Path(buf.value.removeprefix("\\\\?\\")) != path
            or info.attributes & REPARSE_POINT
            or (
                not flags
                and (info.attributes & 16 or info.links != 1 or kernel.GetFileType(handle) != 1)
            )
        ):
            raise PermissionError("Untrusted file handle")
        return handle
    except OSError:
        kernel.CloseHandle(handle)
        raise


def open_verified(path):
    handle = verified_handle(path, 0x80000000, 7, None, 3)
    return os.fdopen(msvcrt.open_osfhandle(handle.value, os.O_RDONLY | os.O_BINARY), "rb")


def verify_acl(handle, user):
    owner, acl, descriptor = w.LPVOID(), w.LPVOID(), w.LPVOID()
    error = adv.GetSecurityInfo(
        handle, 1, 5, c.byref(owner), None, c.byref(acl), None, c.byref(descriptor)
    )
    if error:
        raise c.WinError(error)
    try:
        control, revision = w.WORD(), w.DWORD()
        require(adv.GetSecurityDescriptorControl(descriptor, c.byref(control), c.byref(revision)))
        if not (acl and adv.EqualSid(owner, user) and control.value & 0x1000):
            raise PermissionError("Expected user ownership and a protected DACL")
        count = w.WORD.from_address(acl.value + 4).value
        granted = False
        for index in range(count):
            ace = w.LPVOID()
            require(adv.GetAce(acl, index, c.byref(ace)))
            # ACCESS_ALLOWED_ACE: header (4 bytes), access mask (4), SID.
            sid = w.LPVOID(ace.value + 8)
            if w.WORD.from_address(ace.value).value != 0:
                raise PermissionError("Unexpected ACE type or flags")
            if adv.EqualSid(sid, user):
                granted = True
            elif not adv.IsWellKnownSid(sid, 22):  # WinLocalSystemSid
                raise PermissionError("Unexpected principal in private DACL")
        if not granted:
            raise PermissionError("Missing user ACE")
    finally:
        kernel.LocalFree(descriptor)


def create_private(path, data):
    token, sid_string = w.HANDLE(), w.LPWSTR()
    require(adv.OpenProcessToken(w.HANDLE(-1), 8, c.byref(token)))
    try:
        buf, used = c.create_string_buffer(1024), w.DWORD()
        require(adv.GetTokenInformation(token, 1, buf, len(buf), c.byref(used)))
        user = w.LPVOID.from_buffer(buf)
        require(adv.ConvertSidToStringSidW(user, c.byref(sid_string)))
    finally:
        kernel.CloseHandle(token)
    sid = sid_string.value
    kernel.LocalFree(sid_string)
    descriptor = w.LPVOID()
    require(
        adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"O:{sid}D:P(A;;GA;;;{sid})", 1, c.byref(descriptor), None
        )
    )
    attrs = Attributes(c.sizeof(Attributes), descriptor, False)
    try:
        if (
            not kernel.CreateDirectoryW(str(path.parent), c.byref(attrs))
            and c.get_last_error() != 183
        ):
            raise c.WinError(c.get_last_error())
        directory = verified_handle(path.parent, READ_CONTROL | 128, 3, None, 3, BACKUP_SEMANTICS)
        try:
            verify_acl(directory, user)
            handle = verified_handle(path, 0x40000000 | READ_CONTROL | 128, 0, c.byref(attrs), 1)
            try:
                try:
                    verify_acl(handle, user)
                    written = w.DWORD()
                    require(kernel.WriteFile(handle, data, len(data), c.byref(written), None))
                    if written.value != len(data):
                        raise OSError("Incomplete session file")
                    require(kernel.FlushFileBuffers(handle))
                finally:
                    kernel.CloseHandle(handle)
            except OSError:
                path.unlink()
                raise
        finally:
            kernel.CloseHandle(directory)
    finally:
        kernel.LocalFree(descriptor)
