"""只在 Windows 加载。先限制临时文件的 DACL，再写入凭据并独占发布。"""
from pathlib import Path
from uuid import uuid4

import ntsecuritycon as rights
import win32api
import win32con
import win32file
import win32security as security


_INFO = security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION


def _user():
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        return security.GetTokenInformation(token, security.TokenUser)[0]
    finally:
        token.Close()


def _check(descriptor, user) -> None:
    control, _ = descriptor.GetSecurityDescriptorControl()
    acl = descriptor.GetSecurityDescriptorDacl()
    if (descriptor.GetSecurityDescriptorOwner() == user and control & security.SE_DACL_PROTECTED
            and acl is not None and acl.GetAceCount() == 1):
        (kind, flags), mask, sid = acl.GetAce(0)
        if kind == security.ACCESS_ALLOWED_ACE_TYPE and not flags and sid == user and mask & rights.FILE_READ_DATA:
            return
    raise ValueError("Windows 本机凭据必须关闭继承且仅允许当前用户访问，未修改已有文件")


def validate_key(path: Path) -> None:
    _check(security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT, _INFO), _user())


def create_private(path: Path, data: bytes) -> None:
    user = _user()
    acl = security.ACL()
    acl.AddAccessAllowedAce(security.ACL_REVISION, rights.FILE_ALL_ACCESS, user)
    descriptor = security.SECURITY_DESCRIPTOR()
    descriptor.SetSecurityDescriptorOwner(user, False)
    descriptor.SetSecurityDescriptorDacl(True, acl, False)
    descriptor.SetSecurityDescriptorControl(security.SE_DACL_PROTECTED, security.SE_DACL_PROTECTED)
    attrs = security.SECURITY_ATTRIBUTES()
    attrs.SECURITY_DESCRIPTOR = descriptor
    attrs.bInheritHandle = False
    staged = path.with_name(f".credential-{uuid4().hex}")
    handle = win32file.CreateFile(str(staged), win32con.GENERIC_WRITE | rights.READ_CONTROL, 0, attrs,
                                  win32file.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None)
    try:
        try:
            _check(security.GetSecurityInfo(handle, security.SE_FILE_OBJECT, _INFO), user)
            _, size = win32file.WriteFile(handle, data)
            if size != len(data):
                raise OSError("本机凭据未完整落盘")
            win32file.FlushFileBuffers(handle)
        finally:
            handle.Close()
        staged.rename(path)
    finally:
        staged.unlink(missing_ok=True)
