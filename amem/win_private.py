"""Private files on native Windows. Never infer privacy from POSIX mode bits."""
from __future__ import annotations

import msvcrt
import os
from pathlib import Path
import stat

try:
    import pywintypes
    import win32api
    import win32con as con
    import win32file
    import win32security as security
except ImportError as exc:
    raise OSError("Install Windows dependencies: python -m pip install -r requirements-windows.txt") from exc


def _user():
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), con.TOKEN_QUERY)
    try:
        return security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()


def _attributes():
    user = _user()
    acl = security.ACL()
    acl.AddAccessAllowedAceEx(security.ACL_REVISION,
                              con.OBJECT_INHERIT_ACE | con.CONTAINER_INHERIT_ACE,
                              win32file.FILE_ALL_ACCESS, user)
    sd = security.SECURITY_DESCRIPTOR()
    sd.SetSecurityDescriptorOwner(user, False)
    sd.SetSecurityDescriptorDacl(True, acl, False)
    sd.SetSecurityDescriptorControl(0x1000, 0x1000)  # SE_DACL_PROTECTED
    attrs = pywintypes.SECURITY_ATTRIBUTES()
    attrs.bInheritHandle = False
    attrs.SECURITY_DESCRIPTOR = sd
    return attrs


def _redirected(path: Path) -> bool:
    # TEMP on Windows can use an 8.3 username. Expand aliases without
    # following junctions before comparing with the resolved target.
    absolute = path.absolute()
    resolved = absolute.resolve(strict=True)
    if resolved == absolute:
        return False
    try:
        return resolved != Path(win32api.GetLongPathName(str(absolute)))
    except pywintypes.error as exc:
        raise OSError("Cannot verify Windows path") from exc


def check(path: Path, *, directory: bool = False) -> None:
    path = Path(path).absolute()
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or _redirected(path) or (not directory and info.st_nlink != 1)):
        raise PermissionError("Unsafe private file or directory")
    try:
        sd = security.GetFileSecurity(str(path), security.OWNER_SECURITY_INFORMATION |
                                      security.DACL_SECURITY_INFORMATION)
        user = _user()
        acl = sd.GetSecurityDescriptorDacl()
        if sd.GetSecurityDescriptorOwner() != user or acl is None or not acl.GetAceCount():
            raise PermissionError("Private path requires an owner-only ACL")
        for i in range(acl.GetAceCount()):
            ace = acl.GetAce(i)
            if ace[0][0] != security.ACCESS_ALLOWED_ACE_TYPE or ace[-1] != user:
                raise PermissionError("Private path grants access to another principal")
    except pywintypes.error as exc:
        raise OSError("Cannot verify Windows permissions") from exc


def ensure_dir(path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if _redirected(path.parent):
        raise PermissionError("Refusing redirected private directory")
    try:
        win32file.CreateDirectory(str(path), _attributes())
    except pywintypes.error as exc:
        if exc.winerror != 183:  # ERROR_ALREADY_EXISTS
            raise OSError("Cannot create private directory") from exc
    check(path, directory=True)


def create_private(path: Path) -> int:
    """Create a new file with the token user as owner even for elevated users."""
    return open_file(path, create=True)


def open_file(path: Path, *, append: bool = False, create: bool = False) -> int:
    """Return a binary descriptor, rejecting junctions, links and special files."""
    path = Path(path).absolute()
    if _redirected(path.parent) or ":" in path.name:
        raise PermissionError("Unsafe file path")
    try:
        # FILE_APPEND_DATA | FILE_READ_ATTRIBUTES prevents overwriting prior rows.
        access = 0x0084 if append else con.GENERIC_WRITE if create else con.GENERIC_READ
        disposition = con.CREATE_NEW if create else con.OPEN_ALWAYS if append else con.OPEN_EXISTING
        handle = win32file.CreateFile(
            str(path), access,
            con.FILE_SHARE_READ | con.FILE_SHARE_WRITE, _attributes() if append or create else None,
            disposition,
            win32file.FILE_FLAG_OPEN_REPARSE_POINT, None)
        try:
            info = win32file.GetFileInformationByHandle(handle)
            if (info[0] & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_DIRECTORY)
                    or (append and info[7] != 1)):
                raise PermissionError("Unsafe file handle")
            flags = os.O_BINARY | (os.O_WRONLY if append or create else os.O_RDONLY)
            fd = msvcrt.open_osfhandle(int(handle), flags)
        except BaseException:
            handle.Close()
            raise
        handle.Detach()  # the CRT descriptor now owns the Windows handle
        return fd
    except pywintypes.error as exc:
        if exc.winerror in (80, 183):
            raise FileExistsError(str(path)) from exc
        if exc.winerror in (2, 3):
            raise FileNotFoundError(str(path)) from exc
        raise OSError("Cannot open Windows file") from exc
