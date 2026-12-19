# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
手动回滚工具：只在显式调用时运行，不自动触发。

流程：
  1. 定位并校验指定时间戳的加密备份包；
  2. 挂起运行中的主程序进程，不写入任何内容；
  3. 解压备份包，按 manifest 校验文件大小与 SHA-256；
  4. 把当前文件快照到 pre_rollback，使本次回滚可再撤销；
  5. 覆盖运行目录下的对应文件并逐个校验；
  6. 结束旧进程，重新拉起主程序，等待 HTTP 接口就绪。

用法：
  python restore_store.py --list
  python restore_store.py --restore 20261025_040000 --confirm [--delay 3]
"""

import os
import re
import sys
import json
import time
import shutil
import socket
import ctypes
import argparse
import datetime
import subprocess

import backup_store as bk

PROCESS_SUSPEND_RESUME = 0x0800
BOT_PYTHON = r"C:\Users\agent\AppData\Local\Programs\Python\Python314\python.exe"
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
_k32.OpenProcess.restype = ctypes.c_void_p
_k32.CloseHandle.argtypes = [ctypes.c_void_p]
_k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
_k32.WaitForSingleObject.restype = ctypes.c_uint32
_ntdll.NtSuspendProcess.argtypes = [ctypes.c_void_p]
_ntdll.NtResumeProcess.argtypes = [ctypes.c_void_p]

RESULT_FILE = os.path.join(bk.BACKUP_ROOT, "last_rollback.json")


def _log(msg, level="INFO"):
    bk.log("[回滚] " + msg, level)


def _write_result(data: dict):
    try:
        with open(RESULT_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------- 进程控制 ----------
def find_bot_processes() -> list:
    """返回正在运行的主程序进程列表（命令行含 coc_pc_napcat.py 的 python 进程）。"""
    ps = ("$p = Get-CimInstance Win32_Process | "
          "Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*coc_pc_napcat.py*' } | "
          "Select-Object ProcessId, ExecutablePath, CommandLine; "
          "if ($p) { $p | ConvertTo-Json -Compress -Depth 3 }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30)
        txt = (r.stdout or "").strip()
        if not txt:
            return []
        data = json.loads(txt)
        if isinstance(data, dict):
            data = [data]
        out = []
        for it in data:
            try:
                pid = int(it.get("ProcessId") or 0)
                exe = it.get("ExecutablePath") or ""
                cmd = it.get("CommandLine") or ""
            except Exception:
                continue
            if not pid or "restore_store.py" in cmd:
                continue
            out.append({"pid": pid, "exe": exe, "cmd": cmd})
        return out
    except Exception as e:
        _log(f"进程枚举失败：{e}", "WARN")
        return []


def _open(pid: int):
    h = _k32.OpenProcess(PROCESS_SUSPEND_RESUME, False, pid)
    return h or None


def suspend_process(pid: int):
    h = _open(pid)
    if not h:
        _log(f"无法取得进程 {pid} 的挂起权限", "WARN")
        return None
    _ntdll.NtSuspendProcess(h)
    return h


def resume_process(h):
    if not h:
        return
    try:
        _ntdll.NtResumeProcess(h)
    except Exception:
        pass


def _close(h):
    try:
        _k32.CloseHandle(h)
    except Exception:
        pass


def kill_pids(pids: list):
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=30)
            _log(f"已结束旧进程 PID={pid}")
        except Exception as e:
            _log(f"结束进程 {pid} 失败：{e}", "WARN")


def pid_alive(pid: int) -> bool:
    """判断进程是否仍在运行。优先用 tasklist 查询，避免沙箱或权限限制导致 OpenProcess 失败。"""
    try:
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15)
        if f'"{pid}"' in (r.stdout or ""):
            return True
    except Exception:
        pass
    h = _k32.OpenProcess(0x1000, False, pid)   # SYNCHRONIZE
    if not h:
        return False
    try:
        # WAIT_TIMEOUT(0x102) = 仍存活；WAIT_OBJECT_0(0) = 已结束
        return _k32.WaitForSingleObject(h, 0) == 0x00000102
    finally:
        _close(h)


def start_bot(exe: str) -> int:
    """启动主程序并返回 PID。
    优先用 WMI Win32_Process::Create 启动，使新进程脱离当前进程树与作业对象，
    避免回滚进程退出时一并结束；该方式失败或进程未存活时改用 Popen。"""
    script = os.path.join(bk.BASE_DIR, "coc_pc_napcat.py")
    cmdline = f'"{exe}" "{script}"'
    ps = ("$x = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
          "-Arguments @{CommandLine='" + cmdline.replace("'", "''") +
          "'; CurrentDirectory='" + bk.BASE_DIR.replace("'", "''") + "'}; "
          "if ($x) { Write-Output ('PID=' + $x.ProcessId) }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=30)
        m = re.search(r"PID=(\d+)", r.stdout or "")
        if m:
            pid = int(m.group(1))
            time.sleep(2)
            if pid_alive(pid):
                return pid
            _log(f"WMI 启动的进程 {pid} 未能存活，改用 Popen 兜底", "WARN")
    except Exception as e:
        _log(f"WMI 启动失败：{e}", "WARN")
    flags = 0x00000008 | 0x00000200 | 0x01000000  # DETACHED | NEW_GROUP | BREAKAWAY_FROM_JOB
    try:
        p = subprocess.Popen([exe, script], cwd=bk.BASE_DIR,
                             creationflags=flags, close_fds=True)
    except OSError:
        p = subprocess.Popen([exe, script], cwd=bk.BASE_DIR,
                             creationflags=0x00000008 | 0x00000200, close_fds=True)
    return p.pid


def wait_http(timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            s = socket.create_connection(("127.0.0.1", 8081), timeout=1)
            s.close()
            return True
        except Exception:
            time.sleep(1)
    return False


# ---------- 解压与覆盖 ----------
def extract(pack: str, pw: str, dest: str) -> bool:
    r = subprocess.run([bk.SEVENZIP, "x", f"-p{pw}", "-y", f"-o{dest}", pack],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=300)
    if r.returncode != 0:
        _log(f"解压失败：{(r.stdout or r.stderr).strip()[-400:]}", "ERROR")
        return False
    return True


def load_manifest(tmp: str) -> dict:
    path = os.path.join(tmp, "manifest.json")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def snapshot_current(tag: str) -> str:
    """覆盖前把当前文件与目录另存到 pre_rollback/<tag> 并写入 manifest，
    使本次回滚可再撤销。返回快照目录。"""
    dest = os.path.join(bk.PRE_ROLLBACK_DIR, tag)
    os.makedirs(dest, exist_ok=True)
    meta = {"created_at": bk._bj_now().strftime("%Y-%m-%d %H:%M:%S"), "files": []}
    for name, _desc in bk.BACKUP_FILES:
        src = os.path.join(bk.BASE_DIR, name)
        if not os.path.exists(src):
            continue
        dst = os.path.join(dest, name)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        meta["files"].append({"name": name, "size": os.path.getsize(dst),
                              "sha256": bk.sha256_file(dst)})
    # 目录项：整个目录另存，回滚本身也能撤销
    for name, _desc in getattr(bk, "BACKUP_DIRS", ()):
        src = os.path.join(bk.BASE_DIR, name)
        if not os.path.isdir(src):
            continue
        dst = os.path.join(dest, name)
        shutil.copytree(src, dst)
        meta["files"].append({"name": name, "is_dir": True})
    with open(os.path.join(dest, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return dest


def verify_extracted(tmp: str, manifest: dict) -> bool:
    for ent in manifest.get("files", []):
        p = os.path.join(tmp, ent["backup"])
        if not os.path.exists(p):
            _log(f"备份包内缺少 {ent['backup']}", "ERROR")
            return False
        if os.path.getsize(p) != ent.get("size") or bk.sha256_file(p) != ent.get("sha256"):
            _log(f"{ent['backup']} SHA-256/大小与 manifest 不一致", "ERROR")
            return False
    return True


def restore_files(tmp: str, manifest: dict) -> tuple:
    """按 manifest 覆盖运行目录中的文件与目录，覆盖后逐个校验 SHA-256。
    涉及 agent_notes.txt 时先临时移除「拒绝写入数据(WD)」ACL，结束时重新应用。
    返回 (是否全部成功, 已处理项的名称列表)。"""
    ok_all = True
    # 笔记有「仅追加」ACL，覆盖前必须临时移除
    if any(e["original"] == "agent_notes.txt" for e in manifest.get("files", [])):
        bk.remove_append_only()
    for ent in manifest.get("files", []):
        src = os.path.join(tmp, ent["backup"])
        dst = os.path.join(bk.BASE_DIR, ent["original"])
        try:
            if ent.get("is_dir"):
                # 目录项：zip 解回原位。当前目录已在 snapshot_current 里另存过，先清掉再解，避免新旧文件混在一起
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                shutil.unpack_archive(src, dst)
                _log(f"已解回目录：{ent['original']}（{ent.get('size')} 字节）")
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            if bk.sha256_file(dst) != ent.get("sha256"):
                _log(f"覆盖后校验失败：{ent['original']}", "ERROR")
                ok_all = False
            else:
                _log(f"已覆盖并校验：{ent['original']}（{ent.get('size')} 字节）")
        except Exception as e:
            _log(f"覆盖 {ent['original']} 失败：{e}", "ERROR")
            ok_all = False
    # 恢复「仅追加」保护
    bk.apply_append_only()
    return ok_all, [e["original"] for e in manifest.get("files", [])]


def do_restore(timestamp: str, delay: float = 3.0) -> int:
    if not re.match(r"^\d{8}_\d{6}$", timestamp or ""):
        _log("时间戳格式应为 YYYYMMDD_HHMMSS", "ERROR")
        return 2
    pack = bk.pack_path(timestamp)
    if not os.path.exists(pack):
        _log(f"找不到备份包：{pack}", "ERROR")
        return 2

    if delay > 0:
        _log(f"在 {delay:.0f} 秒后开始回滚（留出接口响应时间）")
        time.sleep(delay)

    pw = bk.get_password(create=False)
    if not pw:
        _log("缺少解密密钥（AGENT_BACKUP_PASSWORD 或密钥文件）", "ERROR")
        return 2

    tmp = os.path.join(bk.STAGING_DIR, "restore_" + timestamp + "_" + bk._bj_now().strftime("%H%M%S"))
    os.makedirs(tmp, exist_ok=True)
    handles = []
    old_procs = find_bot_processes()
    old_exe = old_procs[0]["exe"] if old_procs and old_procs[0].get("exe") else ""
    _log(f"检测到主程序进程：{[p['pid'] for p in old_procs] or '无'}")

    kill_done = False
    try:
        # 1) 解压 + 校验
        if not extract(pack, pw, tmp):
            return 2
        manifest = load_manifest(tmp)
        if not verify_extracted(tmp, manifest):
            return 2
        _log(f"备份包校验通过，目标时间 {manifest.get('created_at')}，含 {len(manifest.get('files', []))} 个文件")

        # 2) 暂停模型进程
        for p in old_procs:
            h = suspend_process(p["pid"])
            if h:
                handles.append(h)
                _log(f"已暂停进程 PID={p['pid']}")
        time.sleep(1)

        # 3) 覆盖前快照
        snap = snapshot_current("pre_" + timestamp + "_" + bk._bj_now().strftime("%Y%m%d_%H%M%S"))
        _log(f"当前文件已快照到 {snap}")

        # 4) 覆盖 + 校验
        ok_files, names = restore_files(tmp, manifest)

        # 5) 结束旧进程并重启
        kill_pids([p["pid"] for p in old_procs])
        kill_done = True
        for h in handles:
            _close(h)
        handles = []
        time.sleep(2)

        exe = old_exe
        if not exe or not os.path.exists(exe):
            exe = BOT_PYTHON if os.path.exists(BOT_PYTHON) else (shutil.which("python") or sys.executable)
        _log(f"使用解释器启动主程序：{exe}")
        new_pid = start_bot(exe)
        ready = wait_http(30)
        time.sleep(2)
        alive = pid_alive(new_pid)
        _log(f"新进程 PID={new_pid}，存活={alive}，HTTP 8081 就绪={ready}")

        result = {
            "ok": bool(ok_files and ready and alive),
            "timestamp": timestamp,
            "restored": names,
            "new_pid": new_pid,
            "http_ready": ready,
            "finished_at": bk._bj_now().strftime("%Y-%m-%d %H:%M:%S"),
            "pre_rollback_snapshot": snap,
        }
        _write_result(result)
        if result["ok"]:
            _log("回滚完成，主程序已重新启动")
            return 0
        _log("回滚完成但校验/启动未完全通过，请查看日志与 last_rollback.json", "ERROR")
        return 2
    except Exception as e:
        _log(f"回滚异常：{e}", "ERROR")
        # 尚未结束进程：恢复挂起的进程，避免主程序保持冻结
        if not kill_done:
            for h in handles:
                resume_process(h)
                _close(h)
            _log("已恢复挂起的进程")
        return 2
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--restore", metavar="TIMESTAMP")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--delay", type=float, default=3.0)
    args = ap.parse_args()

    if args.list:
        packs = bk.list_packs()
        if not packs:
            print("（暂无备份包）")
        for p in packs:
            print(f"{p['timestamp']}  {p['size'] / 1024:.1f} KB  {p['mtime']}")
        return 0
    if not args.restore:
        ap.print_help()
        return 1
    if not args.confirm:
        print("拒绝执行：手动回滚必须显式加 --confirm")
        return 1
    return do_restore(args.restore, args.delay)


if __name__ == "__main__":
    sys.exit(main())
