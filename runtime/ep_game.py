# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.ep_game —— 《E.P》游玩记忆（正文读取 / 存档索引 / M5 泛化：档案卡+目录+账本）。

自 coc_pc_napcat.py 机械搬移（S5a 批，2026-11-21），函数体逐行一致，仅新增：
1) 顶部集中 import；
2) 常量 GAME_* 已迁 runtime/config.py（路径改锚 PROJECT_ROOT，值不变），import * 取用；
3) 路径锚定：函数体沿用原 coc 的 __file__ 相对路径（game_memory.txt /
   checkpoint_index.json 始终在项目根目录），故在模块级把 __file__ 覆盖指回
   项目根下的 coc_pc_napcat.py——落点与拆分前逐字节一致（值不变）。
"""
import datetime
import hashlib
import json
import os
import threading

from .config import (
    DATA_ROOT,
    BJ_TZ, GAME_CHECKPOINT_CATALOG, GAME_LEDGER_FILE, GAME_PROFILE_ACTIVE_DAYS,
    GAME_PROFILE_ENABLED,
)          # BJ_TZ/GAME_PROFILE_ENABLED/GAME_PROFILE_ACTIVE_DAYS/GAME_LEDGER_FILE/GAME_CHECKPOINT_CATALOG
from .logging_sec import log_msg
from .paths import PROJECT_ROOT

__file__ = os.path.join(PROJECT_ROOT, "coc_pc_napcat.py")   # 路径锚定：见模块 docstring

_GAME_ARCHIVE_LOCK = threading.Lock()
_last_cp_hash = None               # checkpoint_index.json 内容指纹（None=启动后还没算过）


def read_game_memory(recent: int = 0, segment: int = 0, page: int = 0) -> str:
    """读取游玩记忆正文 game_memory.txt（EP游玩过程记录+每场总结）。
    recent>0 只取最后N行；segment=N 只读倒数第N段（按【索引锚点】切段，1=最新一段）；
    两者都不填时按页返回全文（每页约 150 行，page 从 1 开始，页尾会告知总页数）。"""
    try:
        path = os.path.join(DATA_ROOT, "game_memory.txt")
        if not os.path.exists(path):
            return "（游玩记忆为空：你还没玩过《E.P》）"
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        if segment and segment > 0:
            idxs = [i for i, ln in enumerate(lines) if ln.startswith("【索引锚点")]
            if idxs:
                segs = []
                for k, i in enumerate(idxs):
                    end = idxs[k + 1] if k + 1 < len(idxs) else len(lines)
                    segs.append(lines[i:end])
                if segment > len(segs):
                    lines = segs[0]
                else:
                    lines = segs[-segment]
                lines = ([f"（正文第 {segment} 段，共 {len(segs)} 段）"] + lines)
            else:
                lines = ["（正文里还没有索引锚点，返回全部）"] + lines
            if recent > 0:
                lines = lines[-recent:]
            return "\n".join(lines).strip() or "（游玩记忆为空）"
        if recent > 0:
            return "\n".join(lines[-recent:]).strip() or "（游玩记忆为空）"
        # 默认：分页返回全文，单页太长会被中间层截掉
        PAGE_LINES = 150
        total_pages = max(1, (len(lines) + PAGE_LINES - 1) // PAGE_LINES)
        if page <= 0:
            page = 1
        if page > total_pages:
            return f"（全文共 {total_pages} 页，没有第 {page} 页）"
        chunk = lines[(page - 1) * PAGE_LINES: page * PAGE_LINES]
        head = f"（正文第 {page}/{total_pages} 页，共 {len(lines)} 行"
        head += "；已是最后一页）" if page >= total_pages else f"；下一页调用 read_game_memory(page={page + 1})）"
        return head + "\n" + "\n".join(chunk)
    except Exception as e:
        return f"读取失败：{e}"


def read_game_checkpoint() -> str:
    """读取存档索引 checkpoint_index.json（只含事实指针，极小，用于先定位再决定是否翻正文）"""
    _sync_game_checkpoint_archive()   # M5：顺手把最新存档归档进目录+账本（内容不变零写入）
    try:
        path = os.path.join(DATA_ROOT, "checkpoint_index.json")
        if not os.path.exists(path):
            return "（还没有存档索引：还没玩过或还没生成过）"
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return "（存档索引格式异常）"
        out = []
        if d.get("node_id"):
            out.append(f"位置：{d['node_id']}（脚本 {d.get('script', '')}，第 {d.get('line', -1)} 行）")
        if d.get("what_happened"):
            out.append(f"上一段发生：{d['what_happened']}")
        if d.get("key_choices"):
            out.append("我做过的选择：" + "；".join(d["key_choices"]))
        if d.get("attitude_changes"):
            out.append("台词里看出的态度变化：" + "；".join(d["attitude_changes"]))
        if d.get("uncertain"):
            out.append("⚠️ 这段索引标注为不确定（日志可能残缺），需要时回读正文核对")
        if d.get("ts"):
            out.append(f"生成于：{d['ts']}")
        if d.get("segment"):
            out.append(f"对应正文第 {d['segment']} 段")
        return "\n".join(out) or "（存档索引为空）"
    except Exception as e:
        return f"读取失败：{e}"


# ========= M5：游戏记忆泛化（档案卡 + checkpoint 目录 + JSONL 账本）=========
# 形态（对应 AGENT_记忆系统方案 §5.3）：
#   · 档案卡：最近 GAME_PROFILE_ACTIVE_DAYS 天内玩过 → 注入一张 ~80 token 的小卡
#     （累计场次 + 剧情推进指针）；超过窗口自动摘下，不占提示词。
#     累计统计只依赖 checkpoint 的 session_no/segment 字段，不读 1.2MB 正文。
#   · checkpoint 目录：存档内容变化时归档一份到 game_checkpoint_catalog.json
#     （按 session_no 去重，同场次内容更新时整条替换），AI 可调 list_game_checkpoints 翻历史。
#   · 账本：game_ledger.jsonl 只追加 {game_id, ts, event_type, payload}，
#     永不注入，纯审计流水（按 session_no+checkpoint_ts 去重）。
#   · 会话日记：不新增代码，AI 需要时自己走 write_note。
#   · 零改动 ep_player：bot 侧只从现有产物（checkpoint_index.json）派生 + 归档。
#   · 回退：GAME_PROFILE_ENABLED = False → 注入恢复旧 read_game_checkpoint 路径，归档停止。
# （GAME_PROFILE_ENABLED / GAME_PROFILE_ACTIVE_DAYS / GAME_LEDGER_FILE /
#   GAME_CHECKPOINT_CATALOG 已迁 runtime/config.py，import * 取用）


def _load_game_checkpoint_raw() -> dict:
    """读 checkpoint_index.json 原始 dict；不存在/格式异常返回 {}。"""
    try:
        path = os.path.join(DATA_ROOT, "checkpoint_index.json")
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _game_last_play_ts(d: dict):
    """从存档 dict 推断最近游玩时间：ts 字段优先，checkpoint 文件 mtime 兜底；取不到返回 None。"""
    ts = str(d.get("ts", "") or "").strip()
    if ts:
        try:
            return datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
        except ValueError:
            pass
    try:
        path = os.path.join(DATA_ROOT, "checkpoint_index.json")
        if os.path.exists(path):
            return datetime.datetime.fromtimestamp(os.path.getmtime(path), BJ_TZ)
    except OSError:
        pass
    return None


def game_profile_card() -> str:
    """游戏档案卡：最近 GAME_PROFILE_ACTIVE_DAYS 天内玩过才返回内容（否则空串=不注入）。
    每轮注入路径都会调用，先顺手做一次归档同步（内容不变零写入）。"""
    if not GAME_PROFILE_ENABLED:
        return ""
    _sync_game_checkpoint_archive()
    d = _load_game_checkpoint_raw()
    if not d:
        return ""
    last = _game_last_play_ts(d)
    if last is None:
        return ""
    if (datetime.datetime.now(BJ_TZ) - last).days >= GAME_PROFILE_ACTIVE_DAYS:
        return ""
    lines = ["【E.P 游玩档案卡】（最近在玩的游戏；细节按需调 read_game_checkpoint / read_game_memory）"]
    if d.get("ts"):
        lines.append(f"· 最近一次游玩：{d['ts']}")
    if d.get("session_no"):
        lines.append(f"· 累计游玩场次：第 {d['session_no']} 场")
    if d.get("segment"):
        lines.append(f"· 剧情推进：正文第 {d['segment']} 段")
    if d.get("what_happened"):
        lines.append(f"· 上次玩到：{d['what_happened']}")
    lines.append("· 想看更早的存档 → 调 list_game_checkpoints")
    return "\n".join(lines)


def append_game_ledger(game_id: str, event_type: str, payload: dict) -> bool:
    """账本只追加一条 {game_id, ts, event_type, payload}；永不注入，纯审计。"""
    try:
        rec = {
            "game_id": str(game_id),
            "ts": datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "event_type": str(event_type),
            "payload": payload if isinstance(payload, dict) else {},
        }
        with _GAME_ARCHIVE_LOCK:
            with open(GAME_LEDGER_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception as e:
        log_msg(f"[游戏账本] 写入失败：{e}")
        return False


def _cp_cat_key(c: dict) -> str:
    """目录条目的去重键：有 session_no 按 'sn:N'，否则按 'ts:...'。"""
    if c.get("session_no") is not None:
        return f"sn:{c['session_no']}"
    return f"ts:{c.get('ts', '')}"


def _ledger_has_checkpoint(session_no, checkpoint_ts: str) -> bool:
    """账本里是否已有该 (session_no, checkpoint_ts) 的 checkpoint 事件（只读，不持锁）。"""
    if not os.path.exists(GAME_LEDGER_FILE):
        return False
    try:
        with open(GAME_LEDGER_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if not isinstance(r, dict) or r.get("event_type") != "checkpoint_archived":
                    continue
                p = r.get("payload")
                if isinstance(p, dict) and p.get("session_no") == session_no \
                        and p.get("checkpoint_ts") == checkpoint_ts:
                    return True
    except OSError:
        pass
    return False


def _sync_game_checkpoint_archive() -> None:
    """checkpoint_index.json 内容变化时归档：目录一条（按 session_no 去重、整条替换）+ 账本一条。
    内容未变化零写入（sha256 指纹短路）。注意：append_game_ledger 自带锁，
    必须在 _GAME_ARCHIVE_LOCK 的 with 块之外调用（threading.Lock 不可重入）。"""
    global _last_cp_hash
    if not GAME_PROFILE_ENABLED:
        return
    try:
        path = os.path.join(DATA_ROOT, "checkpoint_index.json")
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return
        h = hashlib.sha256(raw).hexdigest()
        if h == _last_cp_hash:
            return
        try:
            d = json.loads(raw.decode("utf-8"))
        except Exception:
            d = None
        if not isinstance(d, dict):
            _last_cp_hash = h   # 格式异常也记指纹，避免每轮反复尝试解析
            return
        sn = d.get("session_no")
        cat_key = _cp_cat_key(d)
        need_ledger = False
        with _GAME_ARCHIVE_LOCK:
            cat = []
            if os.path.exists(GAME_CHECKPOINT_CATALOG):
                try:
                    with open(GAME_CHECKPOINT_CATALOG, "r", encoding="utf-8") as f:
                        j = json.load(f)
                    if isinstance(j, list):
                        cat = [c for c in j if isinstance(c, dict)]
                except Exception:
                    cat = []
            entry = dict(d)
            entry["_archived_at"] = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
            cat = [c for c in cat if _cp_cat_key(c) != cat_key] + [entry]
            cat.sort(key=lambda c: str(c.get("ts", "")))
            tmp = GAME_CHECKPOINT_CATALOG + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cat, f, ensure_ascii=False, indent=1)
            os.replace(tmp, GAME_CHECKPOINT_CATALOG)
            if not _ledger_has_checkpoint(sn, str(d.get("ts", "") or "")):
                need_ledger = True
        if need_ledger:
            append_game_ledger("ep", "checkpoint_archived", {
                "session_no": sn,
                "checkpoint_ts": d.get("ts"),
                "segment": d.get("segment"),
                "what_happened": d.get("what_happened"),
            })
        _last_cp_hash = h
    except Exception as e:
        log_msg(f"[游戏存档目录] 同步失败：{e}")


def list_game_checkpoints() -> str:
    """列出归档的全部历史存档目录：每场一行 [第N场] ts｜正文第N段｜上次玩到什么。"""
    try:
        _sync_game_checkpoint_archive()
        if not os.path.exists(GAME_CHECKPOINT_CATALOG):
            return "（还没有归档存档：还没玩过，或目录尚未生成）"
        with open(GAME_CHECKPOINT_CATALOG, "r", encoding="utf-8") as f:
            cat = json.load(f)
        if not isinstance(cat, list):
            return "（存档目录格式异常）"
        cat = sorted([c for c in cat if isinstance(c, dict)], key=lambda c: str(c.get("ts", "")))
        if not cat:
            return "（存档目录为空）"
        lines = []
        for c in cat:
            what = str(c.get("what_happened", "") or "")[:60]
            lines.append(
                f"[第{c.get('session_no', '?')}场] {c.get('ts', '?')}｜"
                f"正文第{c.get('segment', '?')}段｜{what or '（无摘要）'}"
            )
        head = f"（共 {len(cat)} 条存档，只显示最近 40 条）\n" if len(lines) > 40 \
            else f"（共 {len(cat)} 条存档）\n"
        if len(lines) > 40:
            lines = lines[-40:]
        return head + "\n".join(lines) + \
            "\n（要看某场细节 → read_game_memory(segment=N) 读对应正文段）"
    except Exception as e:
        return f"读取失败：{e}"
