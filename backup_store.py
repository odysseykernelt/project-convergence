# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""
{{AGENT_NAME}} 本地备份模块
====================
职责：
  1. 把【笔记 / 重要事件 / 摘要状态 / 来源账本】复制到运行目录之外的备份文件夹；
  2. 按「原文件名_YYYYMMDD_HHMMSS」打包成 AES-256 加密的 7z；
  3. 尝试复制到外接可移动存储介质，没有介质时弹窗提醒；
  4. 只保留最近 10 个版本的备份包；
  5. 提供 agent_notes.txt「仅允许追加」的 ACL 开关（指向 2026-11-14 合并前的旧文件；现用笔记
     agent_notes.md 是插行写入——批注插行、新笔记插到第一部分末尾——不适用该 ACL）。

2026-11-30 清单补全：此前清单停在 11-20，一直在备份合并前的旧文件，漏了笔记正主
（agent_notes.md 与索引）、L0 镜像、改动条例、销账清单和锚演化账。新增 BACKUP_DIRS：
整个目录打成一个 zip 进包，恢复时解回原位（restore_store.restore_files）。

备份根目录固定为 C:\\Users\\agent\\AgentBackup，与代码目录完全分离。
本文件只依赖标准库 + 本机 7-Zip，可被 Windows 任务计划直接调用。
"""

import os
import re
import sys
import json
import time
import glob
import shutil
import base64
import ctypes
import socket  # noqa: F401  （rollback 模块会复用本模块常量）
import hashlib
import secrets
import datetime
import subprocess

# ============ 路径与配置 ============
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BACKUP_ROOT = r"C:\Users\agent\AgentBackup"
PACK_DIR = os.path.join(BACKUP_ROOT, "packs")
LOG_DIR = os.path.join(BACKUP_ROOT, "logs")
STAGING_DIR = os.path.join(BACKUP_ROOT, "staging")
PRE_ROLLBACK_DIR = os.path.join(BACKUP_ROOT, "pre_rollback")
KEY_FILE = os.path.join(BACKUP_ROOT, ".key")   # 加密口令文件（请另抄一份到手机/密码管理器）
SEVENZIP = r"C:\Program Files\7-Zip\7z.exe"
PENDING_FILE = os.path.join(BACKUP_ROOT, "pending_external.txt")

PACK_PREFIX = "AgentBackup_"
KEEP_PACKS = 10          # 本机与外接介质都只保留最近 10 个备份包
EXTERNAL_MARKER = ".agent_backup_target"   # 外接介质标记文件（首次写入时自动创建）

# 备份清单：原文件名 → 说明
BACKUP_FILES = [
    ("agent_notes.txt", "笔记（{{AGENT_NAME}} 私人笔记）"),
    ("COSA IMPORTANTE.txt", "重要事件记录"),
    ("bot_state.json", "摘要与状态（含 qa_summary）"),
    ("source_ledger.jsonl", "来源账本"),
    ("search_history.jsonl", "搜索账本（搜索历史与结果缓存）"),
    ("checkpoint_index.json", "游戏存档索引"),
    ("agent_memory\\qa_summary.txt", "对话摘要（旧 blob，冻结留档）"),
    ("agent_memory\\qa_rolling.txt", "滚动槽位概要（最近 14 天日行 + 全量目录）"),
    ("agent_memory\\sessions.jsonl", "原始对话留档（只追加，verbatim 层）"),
    ("agent_memory\\L2_long_term.json", "L2 长期记忆（1743+ 条，2026-11-20 补入清单——此前不在备份范围）"),
    ("agent_memory\\L3_core.json", "L3 人格核心（132 facts，2026-11-20 补入）"),
    ("agent_memory\\activity_trace.json", "活动线索（2026-11-20 补入）"),
    ("agent_memory\\L0_ledger.jsonl", "L0 流水账（2026-11-20 补入）"),
    ("agent_memory\\integrity.json", "P20 哈希链状态（2026-11-20 补入）"),
    ("agent_memory\\agent_preface.txt", "人格锚：自我前言"),
    ("agent_memory\\agent_profile.txt", "人设锚：外貌与固定设定"),
    ("agent_memory\\agent_rules.txt", "守则：操作纪律与约定"),
    ("agent_memory\\game_ledger.jsonl", "游戏账本"),
    ("agent_memory\\game_checkpoint_catalog.json", "游戏存档目录"),
    ("dream1.txt", "梦境记录"),
    # ---- 2026-11-30 补入：此前清单停在 11-20 ----
    ("agent_notes.md", "笔记正主（2026-11-14 两本合一后的第一人称原产层；此前只备了合并前的旧文件）"),
    ("agent_notes.index.json", "笔记索引（条目带稳定 ID nb_，批注的 ID 寻址靠它）"),
    ("agent_memory\\L0_events.jsonl", "L0 镜像（带 ID + 哈希链，M3a）"),
    ("agent_memory\\changelog.md", "改动条例（机器侧账本）"),
    ("agent_memory\\revoke_log.jsonl", "销账清单（来源撤销留痕）"),
]

# 目录清单：整个目录打成一个 zip 进包（恢复时解回原位）
BACKUP_DIRS = [
    ("agent_memory\\anchor_evolution", "锚演化账（逐字事实账 + 快照，P25）"),
    ("agent_memory\\profile_archive", "人设锚旧版留档"),
    ("agent_memory\\rules_archive", "守则旧版留档"),
    ("agent_memory\\preface_archive", "前言旧版留档"),
]

# 清单里"还没诞生"的文件：不存在不算缺失、不告警，出现后自动纳入
BACKUP_NOT_YET = {"agent_memory\\revoke_log.jsonl"}   # 从未执行过销账，首次销账后才会生成


# ============ 基础工具 ============
def _bj_now() -> datetime.datetime:
    """北京时间（UTC+8）"""
    return datetime.datetime.now(datetime.timezone.utc).astimezone(
        datetime.timezone(datetime.timedelta(hours=8))).replace(tzinfo=None)


def ensure_dirs():
    for d in (BACKUP_ROOT, PACK_DIR, LOG_DIR, STAGING_DIR, PRE_ROLLBACK_DIR):
        os.makedirs(d, exist_ok=True)


def log(msg: str, level: str = "INFO"):
    """写入备份日志（同时打印）"""
    try:
        ensure_dirs()
        line = f"[{_bj_now().strftime('%Y-%m-%d %H:%M:%S')}] [{level}] {msg}"
        path = os.path.join(LOG_DIR, "backup_" + _bj_now().strftime("%Y%m%d") + ".log")
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(msg, flush=True)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def _run(cmd: list, timeout: int = 120, cwd: str = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, cwd=cwd)


# ============ 加密口令 ============
def get_password(create: bool = True) -> str:
    """优先用环境变量 AGENT_BACKUP_PASSWORD，其次读取本机密钥文件；缺失时自动生成"""
    pw = os.environ.get("AGENT_BACKUP_PASSWORD", "").strip()
    if pw:
        return pw
    try:
        if os.path.exists(KEY_FILE):
            with open(KEY_FILE, "r", encoding="utf-8") as f:
                pw = f.read().strip()
            if pw:
                return pw
    except Exception:
        pass
    if not create:
        return ""
    pw = secrets.token_urlsafe(32)
    try:
        with open(KEY_FILE, "w", encoding="utf-8") as f:
            f.write(pw + "\n")
        # 密钥文件仅当前用户可读写（失败不影响备份）
        user = os.environ.get("USERNAME", "")
        if user:
            _run(["icacls", KEY_FILE, "/inheritance:r",
                  "/grant:r", f"{user}:F"], timeout=30)
        log(f"已生成备份密钥文件：{KEY_FILE}（请另行抄一份到手机/密码管理器）")
    except Exception as e:
        raise RuntimeError(f"无法创建加密密钥：{e}")
    return pw


# ============ agent_notes.txt 仅追加 ACL ============
NOTES_FILE = os.path.join(BASE_DIR, "agent_notes.txt")


def _acl_user() -> str:
    return os.environ.get("USERNAME") or os.environ.get("USER") or ""


def apply_append_only(path: str = NOTES_FILE) -> tuple:
    """给笔记加「拒绝写入数据(WD)」ACL：普通覆盖/追加都会被拒，只有以 FILE_APPEND_DATA 打开才能追加"""
    user = _acl_user()
    if not user or not os.path.exists(path):
        return False, "用户或文件不存在"
    # 幂等：先清掉旧的 deny ACE，避免重复叠加
    _run(["icacls", path, "/remove:d", user], timeout=30)
    r = _run(["icacls", path, "/deny", f"{user}:(WD)"], timeout=30)
    ok = r.returncode == 0
    log(f"[仅追加ACL] 应用 {'成功' if ok else '失败'}：{(r.stdout or r.stderr).strip()}", "INFO" if ok else "ERROR")
    return ok, (r.stdout or r.stderr).strip()


def remove_append_only(path: str = NOTES_FILE) -> tuple:
    """移除「仅允许追加」ACL（回滚覆盖前、手动压缩前需要）"""
    user = _acl_user()
    if not user or not os.path.exists(path):
        return False, "用户或文件不存在"
    r = _run(["icacls", path, "/remove:d", user], timeout=30)
    ok = r.returncode == 0
    log(f"[仅追加ACL] 移除 {'成功' if ok else '失败'}：{(r.stdout or r.stderr).strip()}", "INFO" if ok else "ERROR")
    return ok, (r.stdout or r.stderr).strip()


# ============ 打包 ============
def pack_name(timestamp: str) -> str:
    return f"{PACK_PREFIX}{timestamp}.7z"


def pack_path(timestamp: str) -> str:
    return os.path.join(PACK_DIR, pack_name(timestamp))


def _validate_copied(name: str, path: str) -> bool:
    """校验复制出来的文件是否完整可解析（防止抄到写了一半的状态文件）"""
    try:
        if name.endswith(".json"):
            with open(path, "r", encoding="utf-8") as f:
                json.load(f)
        elif name.endswith(".jsonl"):
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        json.loads(line)
        else:
            with open(path, "r", encoding="utf-8") as f:
                f.read(1)
        return True
    except Exception:
        return False


def _stage_files(timestamp: str) -> tuple:
    """把清单文件复制到 staging，文件名 = 原文件名 + 时间戳；生成 manifest.json"""
    stage = os.path.join(STAGING_DIR, timestamp)
    os.makedirs(stage, exist_ok=True)
    entries, missing, skipped, not_yet = [], [], [], []
    for name, desc in BACKUP_FILES:
        src = os.path.join(BASE_DIR, name)
        if not os.path.exists(src):
            (not_yet if name in BACKUP_NOT_YET else missing).append(name)
            continue
        stem, ext = os.path.splitext(name)
        dst_name = f"{os.path.basename(stem)}_{timestamp}{ext}"
        dst = os.path.join(stage, dst_name)
        copied = False
        for attempt in range(5):
            try:
                shutil.copy2(src, dst)
            except Exception as e:
                log(f"[备份] 复制 {name} 失败：{e}", "ERROR")
                break
            if _validate_copied(name, dst):
                copied = True
                break
            time.sleep(0.3)
        if not copied:
            skipped.append(name)
            log(f"[备份] {name} 未通过完整性校验，本次跳过", "WARN")
            try:
                os.remove(dst)
            except Exception:
                pass
            continue
        entries.append({
            "original": name,
            "backup": dst_name,
            "desc": desc,
            "size": os.path.getsize(dst),
            "sha256": sha256_file(dst),
            "mtime": datetime.datetime.fromtimestamp(os.path.getmtime(src)).strftime("%Y-%m-%d %H:%M:%S"),
        })
    # 目录项：整个目录打成一个 zip（恢复时解回原位）
    for name, desc in BACKUP_DIRS:
        src = os.path.join(BASE_DIR, name)
        if not os.path.isdir(src):
            missing.append(name)
            continue
        base = os.path.basename(os.path.normpath(name))
        dst_name = f"{base}_{timestamp}.zip"
        dst = os.path.join(stage, dst_name)
        try:
            shutil.make_archive(dst[:-4], "zip", src)
        except Exception as e:
            log(f"[备份] 打包目录 {name} 失败：{e}", "ERROR")
            skipped.append(name)
            continue
        entries.append({
            "original": name,
            "backup": dst_name,
            "desc": desc,
            "is_dir": True,
            "size": os.path.getsize(dst),
            "sha256": sha256_file(dst),
            "mtime": datetime.datetime.fromtimestamp(os.path.getmtime(src)).strftime("%Y-%m-%d %H:%M:%S"),
        })
    manifest = {
        "created_at": _bj_now().strftime("%Y-%m-%d %H:%M:%S"),
        "timestamp": timestamp,
        "source_dir": BASE_DIR,
        "files": entries,
        "missing": missing,
        "not_yet": not_yet,
        "skipped_invalid": skipped,
    }
    with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return stage, manifest


def _make_pack(stage: str, timestamp: str, pw: str) -> str:
    """AES-256 加密压缩（同时加密文件名列表 -mhe=on）"""
    pack = pack_path(timestamp)
    r = _run([SEVENZIP, "a", "-t7z", "-mhe=on", "-mx=9", "-y", f"-p{pw}", pack, "."],
             timeout=300, cwd=stage)
    if r.returncode != 0 or not os.path.exists(pack):
        raise RuntimeError(f"7z 打包失败：{(r.stdout or r.stderr).strip()[-500:]}")
    # 打包后立即做一次加密包完整性测试
    t = _run([SEVENZIP, "t", f"-p{pw}", pack], timeout=180)
    if t.returncode != 0:
        raise RuntimeError(f"备份包完整性测试失败：{(t.stdout or t.stderr).strip()[-500:]}")
    digest = sha256_file(pack)
    with open(pack + ".sha256", "w", encoding="utf-8") as f:
        f.write(f"{digest}  {os.path.basename(pack)}\n")
    return pack


def prune_packs(directory: str = PACK_DIR, keep: int = KEEP_PACKS) -> list:
    """只保留最近 N 个备份包（按文件名时间戳排序），返回删除列表"""
    packs = sorted(glob.glob(os.path.join(directory, PACK_PREFIX + "*.7z")))
    removed = []
    for old in packs[:-keep] if len(packs) > keep else []:
        try:
            os.remove(old)
            removed.append(os.path.basename(old))
            side = old + ".sha256"
            if os.path.exists(side):
                os.remove(side)
        except Exception as e:
            log(f"[备份] 清理旧包失败 {old}：{e}", "WARN")
    return removed


def list_packs(directory: str = PACK_DIR) -> list:
    out = []
    for p in sorted(glob.glob(os.path.join(directory, PACK_PREFIX + "*.7z")), reverse=True):
        m = re.search(r"_(\d{8}_\d{6})\.7z$", p)
        out.append({
            "timestamp": m.group(1) if m else "",
            "path": p,
            "size": os.path.getsize(p),
            "mtime": datetime.datetime.fromtimestamp(os.path.getmtime(p)).strftime("%Y-%m-%d %H:%M:%S"),
        })
    return out


# ============ 外接介质 ============
def find_removable_roots() -> list:
    """返回可用于备份的外接盘根路径：
    - 可移动磁盘（U 盘，DriveType=2）一律纳入；
    - 其它固定磁盘（如 USB 移动硬盘，DriveType=3）只在根目录已有标记文件时纳入，
      避免误写系统盘或普通数据盘。"""
    try:
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        removable, marked = [], []
        for i in range(26):
            if not (mask & (1 << i)):
                continue
            root = f"{chr(65 + i)}:\\"
            dtype = k32.GetDriveTypeW(ctypes.c_wchar_p(root))
            if dtype == 2:
                removable.append(root)
            elif dtype == 3 and os.path.exists(os.path.join(root, EXTERNAL_MARKER)):
                marked.append(root)
        return removable + marked
    except Exception:
        return []


def copy_to_external(only_pack: str = None) -> tuple:
    """复制备份包到外接可移动介质；返回 (目标目录 or None, 说明)"""
    roots = find_removable_roots()
    if not roots:
        return None, "未检测到外接可移动存储介质"
    # 优先选择带标记的介质；没有标记时用第一个，并自动创建标记
    target_root = None
    for r in roots:
        if os.path.exists(os.path.join(r, EXTERNAL_MARKER)):
            target_root = r
            break
    if target_root is None:
        target_root = roots[0]
    target = os.path.join(target_root, "AgentBackup")
    try:
        os.makedirs(target, exist_ok=True)
        marker = os.path.join(target_root, EXTERNAL_MARKER)
        if not os.path.exists(marker):
            with open(marker, "w", encoding="utf-8") as f:
                f.write("{{AGENT_NAME}} 备份目标介质\n")
    except Exception as e:
        return None, f"外接介质不可写：{e}"

    packs = [only_pack] if only_pack else glob.glob(os.path.join(PACK_DIR, PACK_PREFIX + "*.7z"))
    copied = 0
    for p in packs:
        dst = os.path.join(target, os.path.basename(p))
        try:
            if not os.path.exists(dst) or os.path.getsize(dst) != os.path.getsize(p):
                shutil.copy2(p, dst)
                copied += 1
            side = p + ".sha256"
            if os.path.exists(side):
                dside = os.path.join(target, os.path.basename(side))
                if not os.path.exists(dside):
                    shutil.copy2(side, dside)
        except Exception as e:
            log(f"[备份] 复制到外接介质失败 {p}：{e}", "ERROR")
    removed = prune_packs(target, KEEP_PACKS)
    return target, f"已复制 {copied} 个备份包到 {target}" + (f"；清理旧包 {len(removed)} 个" if removed else "")


def show_toast(title: str, text: str):
    """非阻塞 Windows 通知（气泡提示），不占用任务计划"""
    try:
        safe_title = title.replace("'", "''")
        safe_text = text.replace("'", "''")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "Add-Type -AssemblyName System.Drawing;"
            "$n=New-Object System.Windows.Forms.NotifyIcon;"
            "$n.Icon=[System.Drawing.SystemIcons]::Warning;"
            "$n.Visible=$true;"
            f"$n.ShowBalloonTip(10000,'{safe_title}','{safe_text}',[System.Windows.Forms.ToolTipIcon]::Warning);"
            "Start-Sleep -Seconds 11;$n.Dispose()"
        )
        enc = base64.b64encode(ps.encode("utf-16-le")).decode("ascii")
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                         creationflags=0x08000000, close_fds=True)
    except Exception as e:
        log(f"[备份] 弹窗提醒失败：{e}", "WARN")


def _write_pending(pack: str, reason: str):
    try:
        ensure_dirs()
        with open(PENDING_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{_bj_now().strftime('%Y-%m-%d %H:%M:%S')}] {os.path.basename(pack)} | {reason}\n")
    except Exception:
        pass


# ============ 主流程 ============
def run_backup(do_external: bool = True) -> tuple:
    ensure_dirs()
    timestamp = _bj_now().strftime("%Y%m%d_%H%M%S")
    log(f"===== 开始备份 {timestamp} =====")
    stage = None
    try:
        pw = get_password()
        stage, manifest = _stage_files(timestamp)
        pack = _make_pack(stage, timestamp, pw)
        size_mb = os.path.getsize(pack) / 1024 / 1024
        log(f"[备份] 已生成 {os.path.basename(pack)}（{size_mb:.2f} MB，含 {len(manifest['files'])} 个文件）")
        if manifest["missing"]:
            log(f"[备份] 缺失文件：{', '.join(manifest['missing'])}", "WARN")
        if manifest["skipped_invalid"]:
            log(f"[备份] 完整性校验未通过：{', '.join(manifest['skipped_invalid'])}", "WARN")
        removed = prune_packs()
        if removed:
            log(f"[备份] 本机清理旧包：{', '.join(removed)}")

        lines = [f"备份完成：{os.path.basename(pack)}",
                 f"包含：{', '.join(x['original'] for x in manifest['files'])}"]
        ext_msg = "未执行外接复制"
        if do_external:
            target, msg = copy_to_external(pack)
            ext_msg = msg
            if target:
                log(f"[备份] {msg}")
                try:
                    with open(PENDING_FILE, "w", encoding="utf-8") as f:
                        f.write("")
                except Exception:
                    pass
            else:
                log(f"[备份] {msg}", "WARN")
                _write_pending(pack, msg)
                show_toast("{{AGENT_NAME}} 备份提醒", "备份已完成，但没有检测到外接存储介质。请插入 U 盘后下次自动补拷。")
        lines.append(f"外接介质：{ext_msg}")
        log("===== 备份结束 =====")
        return True, "\n".join(lines)
    except Exception as e:
        log(f"[备份] 失败：{e}", "ERROR")
        return False, f"备份失败：{e}"
    finally:
        if stage:
            shutil.rmtree(stage, ignore_errors=True)


def main():
    args = sys.argv[1:]
    if "--list" in args:
        packs = list_packs()
        if not packs:
            print("（暂无备份包）")
        for p in packs:
            print(f"{p['timestamp']}  {p['size'] / 1024:.1f} KB  {p['mtime']}  {p['path']}")
        return 0
    if "--harden-notes" in args:
        ok, msg = apply_append_only()
        print(msg)
        return 0 if ok else 1
    if "--unharden-notes" in args:
        ok, msg = remove_append_only()
        print(msg)
        return 0 if ok else 1
    ok, msg = run_backup(do_external="--no-external" not in args)
    print(msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
