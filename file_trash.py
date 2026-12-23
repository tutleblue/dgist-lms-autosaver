"""파일을 휴지통으로 보낸다 (지우지 않는다). 설정 › 강의자료 정리하기가 쓴다.

왜 따로 있나 (2026-12-23)
    정리하기는 파일을 바로 지웠다(unlink). 엉뚱한 과목의 파일까지 지워도 되살릴 길이 없었다.
    휴지통으로 못 보내는 파일은 지우지 않고 그대로 둔다 — 부른 쪽은 돌려받은 목록만 '치웠다' 고 본다.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# 한 번에 넘기는 개수. 파일마다 부르면 느리고, 다 한꺼번에 넘기면 하나가 막혔을 때 어디까지 갔는지 늦게 안다
_BATCH = 100


def send_to_trash(paths: list[Path]) -> list[Path]:
    """paths 를 휴지통으로 보내고, 정말 옮겨진 것만 돌려준다."""
    files = [Path(p) for p in paths if Path(p).is_file()]
    if os.name == "nt":
        for i in range(0, len(files), _BATCH):
            batch = files[i : i + _BATCH]
            declined = _windows(batch)
            if len(batch) > 1 and not declined:
                # 쓰는 중인 파일 하나가 묶음을 멈췄을 수 있다. 남은 것만 하나씩 다시 (사용자가 거절한 것은 또 묻지 않는다)
                for p in batch:
                    if p.exists():
                        _windows([p])
    else:
        one = _mac if sys.platform == "darwin" else _linux
        for p in files:
            try:
                one(p)
            except Exception as exc:  # 하나가 막혀도 나머지는 옮긴다
                print(f"휴지통으로 못 옮김: {type(exc).__name__}: {exc}")
    return [p for p in files if not p.exists()]


def _windows(paths: list[Path]) -> bool:
    """옮긴다. Windows 가 띄운 확인 창에서 사용자가 거절했으면 True."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    # 네트워크 드라이브에는 휴지통이 없어 영구 삭제가 된다. 앱은 '휴지통으로 옮겼다' 고 알리므로 손대지 않는다
    paths = [p for p in paths if not _network(p)]
    if not paths:
        return False

    # FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO(휴지통) | FOF_NOERRORUI | FOF_WANTNUKEWARNING
    # 마지막 것: 휴지통에 안 들어가는 파일(너무 큼)은 Windows 가 그냥 지우려 하므로 먼저 묻게 한다
    flags = 0x0004 | 0x0010 | 0x0040 | 0x0400 | 0x4000
    # 경로는 \0 으로 나누고 \0 두 개로 끝낸다. c_wchar_p 는 첫 \0 에서 잘리지 않게 버퍼로 넘긴다
    buffer = ctypes.create_unicode_buffer("\0".join(os.path.abspath(p) for p in paths) + "\0")
    op = SHFILEOPSTRUCTW(wFunc=3, pFrom=ctypes.cast(buffer, wintypes.LPCWSTR), fFlags=flags)
    ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return bool(op.fAnyOperationsAborted)


def _network(path: Path) -> bool:
    import ctypes

    drive = os.path.splitdrive(os.path.abspath(path))[0]
    return drive.startswith("\\\\") or ctypes.windll.kernel32.GetDriveTypeW(drive + "\\") == 4  # DRIVE_REMOTE


def _mac(path: Path) -> None:
    # Finder 에 시키면(osascript) 자동화 허락 창이 뜬다. 이 API 는 묻지 않고 '되돌려 놓기' 도 된다
    from Foundation import NSURL, NSFileManager

    ok, _where, error = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
        NSURL.fileURLWithPath_(str(path)), None, None
    )
    if not ok:
        raise OSError(str(error))


def _linux(path: Path) -> None:
    """FreeDesktop 휴지통 규격. 홈과 다른 디스크의 파일은 그 디스크의 .Trash-<사용자> 로 (복사하다 끊기면 반쪽이 남는다)."""
    from datetime import datetime
    from urllib.parse import quote

    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "Trash"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    where = path.absolute()
    if os.stat(path).st_dev != os.stat(base).st_dev:
        top = where.parent
        while not os.path.ismount(top):
            top = top.parent
        base = top / f".Trash-{os.getuid()}"
        where = where.relative_to(top)  # 규격: 디스크 휴지통에는 맨 위부터의 상대 경로를 적는다
    (base / "files").mkdir(parents=True, exist_ok=True, mode=0o700)
    (base / "info").mkdir(parents=True, exist_ok=True, mode=0o700)
    n = 1
    while True:
        name = path.name if n == 1 else f"{path.stem}.{n}{path.suffix}"
        info = base / "info" / f"{name}.trashinfo"
        try:
            # 'x' 로 자리를 먼저 잡는다 (규격이 정한 이름 겹침 막기)
            with open(info, "x", encoding="utf-8") as f:
                f.write(f"[Trash Info]\nPath={quote(str(where))}\n"
                        f"DeletionDate={datetime.now().strftime('%Y-%m-%dT%H:%M:%S')}\n")
        except FileExistsError:
            n += 1
            continue
        if (base / "files" / name).exists():
            info.unlink()
            n += 1
            continue
        break
    try:
        os.rename(path, base / "files" / name)
    except OSError:
        info.unlink(missing_ok=True)
        raise
