"""삭제 전에 Windows 작업 경로의 열린 파일과 디렉터리 점유를 확인한다."""

import ctypes
from ctypes import wintypes
import os
import stat


GENERIC_READ = 0x80000000
DELETE = 0x00010000
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


def tree_is_idle(root):
    if os.name != "nt" or not root.is_absolute() or not root.drive.endswith(":"):
        return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    pending = [root]
    while pending:
        path = pending.pop()
        info = path.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            return False
        # 공유 모드 0으로 열어 작업공간 밖에서 실행된 프로세스의 기존 파일 핸들도 확인한다.
        # OPEN_EXISTING으로 열고 바로 닫으며 파일과 디렉터리는 변경하지 않는다.
        handle = create("\\\\?\\" + str(path), GENERIC_READ | DELETE, 0, None, OPEN_EXISTING,
                        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, None)
        if handle in (None, wintypes.HANDLE(-1).value) or not close(handle):
            return False
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())
    return True
