#!/usr/bin/env python3
"""从本机正在运行的 WorkBuddy 主进程内存中取出 at-rest 构建密钥串。

只输出 atRestSecretKey 一个字符串（供同机 decrypt_token.js 解密登录态），
不读写、不打印任何 accessToken / refreshToken。
若已通过环境变量 WORKBUDDY_AT_REST_SECRET_KEY 提供，则直接复用。
"""

import ctypes
import ctypes.wintypes as wt
import os
import re
import sys

PATTERN = re.compile(rb'\{"version":1,"atRestSecretKey":"([A-Za-z0-9+/=]{40,60})"')


def scan_windows_process(pid):
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x0400 | 0x0010, False, pid)  # QUERY_INFO | VM_READ
    if not handle:
        raise RuntimeError("OpenProcess(%s) 失败，请以管理员权限运行" % pid)

    class MBI(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", wt.DWORD),
            ("RegionSize", ctypes.c_size_t),
            ("State", wt.DWORD),
            ("Protect", wt.DWORD),
            ("Type", wt.DWORD),
        ]

    addr = 0
    mbi = MBI()
    while addr < 0x7FFFFFFFFFFF:
        if not k32.VirtualQueryEx(handle, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            break
        base = mbi.BaseAddress or 0
        size = mbi.RegionSize
        if mbi.State == 0x1000 and size and size <= 200 * 1024 * 1024:  # MEM_COMMIT
            buf = ctypes.create_string_buffer(size)
            nread = ctypes.c_size_t(0)
            if k32.ReadProcessMemory(handle, ctypes.c_void_p(base), buf, size, ctypes.byref(nread)):
                m = PATTERN.search(buf.raw[:nread.value])
                if m:
                    k32.CloseHandle(handle)
                    return m.group(1).decode("ascii")
        addr = base + size if size > 0 else addr + 4096
    k32.CloseHandle(handle)
    return None


def candidate_pids():
    pids = []
    for key in ("WORKBUDDY_STARTUP_PID",):
        v = os.environ.get(key)
        if v and v.isdigit():
            pids.append(int(v))
    # 通过 tasklist 兜底查找 WorkBuddy-app.exe
    try:
        import subprocess
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq WorkBuddy-app.exe", "/FO", "CSV", "/NH"],
            text=True, errors="ignore",
        )
        for line in out.splitlines():
            parts = [p.strip('"') for p in line.split(",")]
            if len(parts) >= 2 and parts[0].lower() == "workbuddy-app.exe" and parts[1].isdigit():
                pids.append(int(parts[1]))
    except Exception:
        pass
    return list(dict.fromkeys(pids))


def main():
    override = (os.environ.get("WORKBUDDY_AT_REST_SECRET_KEY") or "").strip()
    if override:
        print(override)
        return 0
    if sys.platform != "win32":
        print("ERROR: 自动提取构建密钥目前仅支持 Windows；其他系统请设置 WORKBUDDY_AT_REST_SECRET_KEY",
              file=sys.stderr)
        return 1
    for pid in candidate_pids():
        try:
            key = scan_windows_process(pid)
        except Exception as e:
            print("WARN: 扫描 PID %s 失败：%s" % (pid, e), file=sys.stderr)
            continue
        if key:
            print(key)
            return 0
    print("ERROR: 未在运行中的 WorkBuddy 进程内存里找到 atRestSecretKey；"
          "请确认客户端已登录并保持运行，或手动设置 WORKBUDDY_AT_REST_SECRET_KEY", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
