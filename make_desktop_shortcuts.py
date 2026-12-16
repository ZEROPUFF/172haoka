"""Create desktop shortcuts for the haoka stack.

Run with any Python 3 on Windows:

    python make_desktop_shortcuts.py

Creates (or refreshes) on the current user's Desktop:
    172号卡 - 启动.lnk   -> start.bat  (backend on 8123 + open browser)
    172号卡 - 停止.lnk   -> stop.bat   (stop only this project's processes)

It does NOT modify start.bat / start.ps1 / stop.bat, does NOT start any
process, and does NOT touch xhs_bot.py. Re-run it after moving the project.

Windows shortcuts are binary .lnk files. This script builds them through the
documented IShellLinkW / IPersistFile COM interfaces via ctypes, so no extra
dependency (pywin32, WScript.Shell) is needed.
"""

import ctypes
import os
import struct
import sys
from ctypes import (
    POINTER,
    byref,
    c_int,
    c_ubyte,
    c_uint,
    c_ulong,
    c_ushort,
    c_void_p,
    c_wchar_p,
    create_unicode_buffer,
    windll,
)

# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------
ROOT = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(ROOT, "assets")
ICON = os.path.join(ASSETS, "haoka.ico")
START_BAT = os.path.join(ROOT, "start.bat")
STOP_BAT = os.path.join(ROOT, "stop.bat")


def desktop_dir():
    home = os.environ.get("USERPROFILE", "")
    candidates = [
        os.path.join(home, "Desktop"),
        os.path.join(home, "OneDrive", "Desktop"),
        os.path.join(home, "OneDrive - 个人", "Desktop"),
    ]
    for d in candidates:
        if os.path.isdir(d):
            return d
    raise RuntimeError("Cannot find a Desktop folder. Checked: " + ", ".join(candidates))


# --------------------------------------------------------------------------
# 32x32 32bpp icon: orange rounded card with three white lines
# --------------------------------------------------------------------------
def build_icon(path):
    size = 32
    orange = bytes((0x2B, 0x6A, 0xFF, 0xFF))  # BGRA #FF6A2B
    white = bytes((0xFF, 0xFF, 0xFF, 0xFF))
    clear = bytes(4)

    def rounded(x, y, r=7):
        cx = min(max(x, r), size - 1 - r)
        cy = min(max(y, r), size - 1 - r)
        return (x - cx) ** 2 + (y - cy) ** 2 <= r * r

    pixels = {}
    for y in range(size):
        for x in range(size):
            if not rounded(x, y):
                pixels[(x, y)] = clear
                continue
            # three white "text" rows, progressively shorter
            bars = [(10, 12, 8, 24), (15, 17, 8, 21), (20, 22, 8, 18)]
            hit = any(y0 <= y <= y1 and x0 <= x <= x1 for y0, y1, x0, x1 in bars)
            pixels[(x, y)] = white if hit else orange

    xor = bytearray()
    for y in reversed(range(size)):  # BMP rows are bottom-up
        for x in range(size):
            xor += pixels[(x, y)]
    and_mask = bytes(size // 8 * size)  # 4 bytes/row * 32 rows, all 0 = opaque

    header = struct.pack(
        "<IiiHHIIiiII",
        40,             # biSize
        size,           # biWidth
        size * 2,       # biHeight (XOR + AND)
        1,              # biPlanes
        32,             # biBitCount
        0,              # biCompression = BI_RGB
        len(xor) + len(and_mask),
        0, 0, 0, 0,
    )
    image = header + bytes(xor) + and_mask
    icondir = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack(
        "<BBBBHHII",
        size, size, 0, 0, 1, 32, len(image), 6 + 16,
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(icondir + entry + image)
    return path


# --------------------------------------------------------------------------
# minimal COM plumbing for IShellLinkW + IPersistFile
# --------------------------------------------------------------------------
class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", c_ulong),
        ("Data2", c_ushort),
        ("Data3", c_ushort),
        ("Data4", c_ubyte * 8),
    ]


def guid(d1, d2, d3, tail):
    return GUID(d1, d2, d3, (c_ubyte * 8)(*tail))


TAIL = [0xC0, 0, 0, 0, 0, 0, 0, 0x46]
CLSID_SHELL_LINK = guid(0x00021401, 0, 0, TAIL)
IID_ISHELL_LINK_W = guid(0x000214F9, 0, 0, TAIL)
IID_IPERSIST_FILE = guid(0x0000010B, 0, 0, TAIL)
CLSCTX_INPROC_SERVER = 1
STGM_READ = 0


def vcall(obj, index, argtypes, *args):
    """Call a method from a COM object's vtable. Returns HRESULT / LONG."""
    table = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(c_int, c_void_p, *argtypes)
    func = proto(table[index])
    return func(obj, *args)


def new_shell_link():
    obj = c_void_p()
    hr = windll.ole32.CoCreateInstance(
        byref(CLSID_SHELL_LINK), None, CLSCTX_INPROC_SERVER,
        byref(IID_ISHELL_LINK_W), byref(obj),
    )
    if hr != 0 or not obj.value:
        raise RuntimeError("CoCreateInstance(IShellLinkW) failed: 0x%08X" % (hr & 0xFFFFFFFF))
    return obj


def as_persist_file(obj):
    pf = c_void_p()
    hr = vcall(obj, 0, [POINTER(GUID), POINTER(c_void_p)],
               byref(IID_IPERSIST_FILE), byref(pf))
    if hr != 0 or not pf.value:
        raise RuntimeError("QueryInterface(IPersistFile) failed: 0x%08X" % (hr & 0xFFFFFFFF))
    return pf


def release(obj):
    if obj.value:
        vcall(obj, 2, [])


def create_shortcut(lnk, target, workdir, description, icon, arguments=""):
    windll.ole32.CoInitialize(None)
    link = new_shell_link()
    pf = None
    try:
        checks = [
            (20, [c_wchar_p], target),                    # SetPath
            (9, [c_wchar_p], workdir),                    # SetWorkingDirectory
            (11, [c_wchar_p], arguments),                 # SetArguments
            (7, [c_wchar_p], description),                # SetDescription
            (17, [c_wchar_p, c_int], icon, 0),            # SetIconLocation
            (15, [c_int], 1),                            # SetShowCmd = SW_SHOWNORMAL
        ]
        for index, types, *values in checks:
            hr = vcall(link, index, types, *values)
            if hr != 0:
                raise RuntimeError("IShellLinkW method %d failed: 0x%08X" % (index, hr & 0xFFFFFFFF))
        pf = as_persist_file(link)
        hr = vcall(pf, 6, [c_wchar_p, c_int], lnk, 1)    # IPersistFile::Save
        if hr != 0:
            raise RuntimeError("IPersistFile::Save failed: 0x%08X" % (hr & 0xFFFFFFFF))
    finally:
        if pf:
            release(pf)
        release(link)
        windll.ole32.CoUninitialize()


def read_shortcut_target(lnk):
    """Read the target back so we know Windows can actually parse the .lnk."""
    windll.ole32.CoInitialize(None)
    link = new_shell_link()
    pf = None
    try:
        pf = as_persist_file(link)
        hr = vcall(pf, 5, [c_wchar_p, c_uint], lnk, STGM_READ)  # IPersistFile::Load
        if hr != 0:
            raise RuntimeError("IPersistFile::Load failed: 0x%08X" % (hr & 0xFFFFFFFF))
        buf = create_unicode_buffer(1024)
        hr = vcall(link, 3, [c_wchar_p, c_int, c_void_p, c_uint],
                   buf, 1024, None, 0)                            # IShellLinkW::GetPath
        if hr != 0:
            raise RuntimeError("IShellLinkW::GetPath failed: 0x%08X" % (hr & 0xFFFFFFFF))
        return buf.value
    finally:
        if pf:
            release(pf)
        release(link)
        windll.ole32.CoUninitialize()


# --------------------------------------------------------------------------
def main():
    for required in (START_BAT, STOP_BAT):
        if not os.path.isfile(required):
            print("MISSING: " + required)
            return 1

    build_icon(ICON)
    desk = desktop_dir()
    items = [
        ("172号卡 - 启动.lnk", START_BAT,
         "启动后端(8123)并打开管理页面；不会启动小红书机器人"),
        ("172号卡 - 停止.lnk", STOP_BAT,
         "只停止本项目占用 8123 / 5173 的进程"),
    ]
    ok = True
    for name, target, desc in items:
        lnk = os.path.join(desk, name)
        create_shortcut(lnk, target, ROOT, desc, ICON)
        got = read_shortcut_target(lnk)
        good = os.path.normcase(got) == os.path.normcase(target)
        ok = ok and good
        print(("  OK  " if good else " FAIL ") + lnk)
        print("         target -> " + got)
    print("icon   : " + ICON)
    print("desktop: " + desk)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
