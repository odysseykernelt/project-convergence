# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.text_game —— 文字游戏的游玩记忆与自主游玩：正文读取、存档索引、档案卡与归档记录。

剧本由部署者提供（GAME_SCRIPT_FILE，默认数据根目录下的 game_script.txt），
游玩时由模型按剧本与进度逐幕推进，过程写入 game_memory.txt。
模块级把 __file__ 指回项目根目录下的 coc_pc_napcat.py，使两个产物落在项目根目录。
"""
import asyncio
import datetime
import hashlib
import json
import os
import re
import threading

from .config import (
    DATA_ROOT,
    BJ_TZ, GAME_CHECKPOINT_CATALOG, GAME_LEDGER_FILE, GAME_PROFILE_ACTIVE_DAYS,
    GAME_PROFILE_ENABLED, GAME_SCRIPT_FILE, GAME_SCRIPT_MAX_CHARS,
    GAME_SESSION_MAX_TURNS, MODEL,
)
from .llm import llm_post
from .logging_sec import log_msg
from .paths import PROJECT_ROOT

__file__ = os.path.join(PROJECT_ROOT, "coc_pc_napcat.py")   # 路径锚定：见模块 docstring

_GAME_ARCHIVE_LOCK = threading.Lock()
_last_cp_hash = None               # checkpoint_index.json 内容指纹（None=启动后还没算过）


def read_game_memory(recent: int = 0, segment: int = 0, page: int = 0) -> str:
    """读取游玩记忆正文 game_memory.txt（游玩过程记录+每场总结）。
    recent>0 只取最后N行；segment=N 只读倒数第N段（按【索引锚点】切段，1=最新一段）；
    两者都不填时按页返回全文（每页约 150 行，page 从 1 开始，页尾会告知总页数）。"""
    try:
        path = os.path.join(DATA_ROOT, "game_memory.txt")
        if not os.path.exists(path):
            return "（游玩记忆为空：你还没玩过）"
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
    _sync_game_checkpoint_archive()   # 同步最新存档到目录与记录（内容未变化时不写入）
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
            out.append(f"位置：{d['node_id']}（剧本 {d.get('script', '')}，第 {d.get('line', -1)} 幕）")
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


# ---------- 游玩记忆（档案卡 + checkpoint 目录 + JSONL 记录） ----------
# 结构：
#   · 档案卡：最近 GAME_PROFILE_ACTIVE_DAYS 天内玩过时注入一张约 80 token 的卡片
#     （累计场次 + 剧情推进指针）；超出窗口不再注入，不占提示词。
#     累计统计只依赖 checkpoint 的 session_no/segment 字段，不读正文全文。
#   · checkpoint 目录：存档内容变化时归档一份到 game_checkpoint_catalog.json
#     （按 session_no 去重，同场次内容更新时整条替换）。
#   · 记录：game_ledger.jsonl 只追加 {game_id, ts, event_type, payload}，
#     不注入，仅作审计（按 session_no+checkpoint_ts 去重）。
#   · 会话日记：不新增代码，需要时走 write_note。
#   · 回退：GAME_PROFILE_ENABLED = False 时不注入档案卡，归档同步停止。
# （GAME_PROFILE_ENABLED / GAME_PROFILE_ACTIVE_DAYS / GAME_LEDGER_FILE /
#   GAME_CHECKPOINT_CATALOG / GAME_SCRIPT_FILE 定义在 runtime/config.py）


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
    """从存档 dict 推断最近游玩时间：ts 字段优先，取不到时回退到文件 mtime；都没有返回 None。"""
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
    """游戏档案卡：最近 GAME_PROFILE_ACTIVE_DAYS 天内玩过才返回内容（否则空串，表示不注入）。
    注入路径每轮调用，先做一次归档同步（内容未变化时零写入）。"""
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
    lines = ["【文字游戏档案卡】（最近在玩的游戏；细节按需调 read_game_checkpoint / read_game_memory）"]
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
    """只追加一条 {game_id, ts, event_type, payload} 记录；不参与注入，仅作审计。"""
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
        log_msg(f"[游戏记录] 写入失败：{e}")
        return False


def _cp_cat_key(c: dict) -> str:
    """目录条目的去重键：有 session_no 按 'sn:N'，否则按 'ts:...'。"""
    if c.get("session_no") is not None:
        return f"sn:{c['session_no']}"
    return f"ts:{c.get('ts', '')}"


def _ledger_has_checkpoint(session_no, checkpoint_ts: str) -> bool:
    """记录里是否已有该 (session_no, checkpoint_ts) 的 checkpoint 事件（只读，不持锁）。"""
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
    """checkpoint_index.json 内容变化时归档：目录一条（按 session_no 去重、整条替换）+ 记录一条。
    内容未变化时零写入（sha256 指纹短路）。注意：append_game_ledger 自带锁，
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
            append_game_ledger("text_game", "checkpoint_archived", {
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


# ---------- 自主游玩：读取剧本，逐幕推进 ----------
PLAYING = False                    # 是否有一场正在后台运行
_PLAY_LOCK = threading.Lock()

_GAME_SYSTEM_PROMPT = (
    "你在进行一场文字游戏。你同时是玩家和叙述者：依据剧本与已有进度续写下一幕，"
    "再以第一人称做一个具体行动。不要跳出游戏，不要解释规则，不要向任何人提问。"
    "只输出 JSON，不要代码块："
    '{"scene":"本幕叙述，150-250字","action":"你采取的行动，一句话","what_happened":"本幕发生了什么，一句话"}'
)


def game_script_ready():
    """剧本文件是否就绪；未就绪时返回 (False, 给模型的提示)。"""
    if not os.path.exists(GAME_SCRIPT_FILE):
        return False, (f"未配置游戏文件：把剧本文本放到 {GAME_SCRIPT_FILE}，"
                       "或用环境变量 GAME_SCRIPT_FILE 指定路径。")
    return True, ""


def _read_script() -> str:
    """读取剧本全文；超长时截断并注明。读取失败返回空串。"""
    try:
        with open(GAME_SCRIPT_FILE, "r", encoding="utf-8") as f:
            text = f.read().strip()
    except Exception as e:
        log_msg(f"[文字游戏] 读取剧本失败：{e}")
        return ""
    if len(text) > GAME_SCRIPT_MAX_CHARS:
        text = text[:GAME_SCRIPT_MAX_CHARS] + f"\n（剧本过长，只读前 {GAME_SCRIPT_MAX_CHARS} 字）"
    return text


def _read_memory_tail(limit: int = 1500) -> str:
    """读取游玩记忆末尾若干字符，供逐幕推进时保持上下文。"""
    try:
        with open(os.path.join(DATA_ROOT, "game_memory.txt"), "r", encoding="utf-8") as f:
            return f.read()[-limit:]
    except OSError:
        return ""


def _append_memory(text: str) -> None:
    """向 game_memory.txt 追加文本；写入失败只记日志。"""
    try:
        with _GAME_ARCHIVE_LOCK:
            with open(os.path.join(DATA_ROOT, "game_memory.txt"), "a", encoding="utf-8") as f:
                f.write(text)
    except Exception as e:
        log_msg(f"[文字游戏] 写入记忆失败：{e}")


def _write_checkpoint(d: dict) -> None:
    """原子写入 checkpoint_index.json（先写临时文件再替换）。"""
    path = os.path.join(DATA_ROOT, "checkpoint_index.json")
    tmp = path + ".tmp"
    try:
        with _GAME_ARCHIVE_LOCK:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
    except Exception as e:
        log_msg(f"[文字游戏] 写入存档失败：{e}")


def _parse_turn(raw: str) -> dict:
    """解析模型输出：优先 JSON，去掉代码块围栏；解析失败时整段当作叙述。"""
    t = (raw or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t).strip()
    try:
        d = json.loads(t)
        if isinstance(d, dict):
            return {
                "scene": str(d.get("scene") or "").strip(),
                "action": str(d.get("action") or "").strip(),
                "what_happened": str(d.get("what_happened") or "").strip(),
            }
    except Exception:
        pass
    return {"scene": t, "action": "", "what_happened": t[:80]}


def _run_session(resume: bool):
    """在后台线程里跑一场：逐幕调用模型、追加正文、更新存档。返回 (ok, 说明)。"""
    script = _read_script()
    if not script:
        return False, "游戏文件为空或读取失败。"
    prev = _load_game_checkpoint_raw()
    session_no = int(prev.get("session_no") or 0) + 1
    segment = int(prev.get("segment") or 0) + 1
    now = datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S")
    progress = ""
    if resume and prev:
        choices = prev.get("key_choices") or []
        progress = (f"上次玩到：{prev.get('what_happened', '')}；"
                    f"做过的选择：{'；'.join(choices) or '无'}")
    _append_memory(f"\n\n【索引锚点 · 第{session_no}场】{now}\n")
    choices, last, turns = [], "", 0
    for i in range(1, GAME_SESSION_MAX_TURNS + 1):
        messages = [
            {"role": "system", "content": _GAME_SYSTEM_PROMPT},
            {"role": "user", "content": (
                f"【剧本】\n{script}\n\n"
                f"【当前进度】第 {session_no} 场；{progress or '刚开始，从剧本开头进入'}\n\n"
                f"【最近正文】\n{_read_memory_tail() or '（无）'}\n\n"
                f"请续写第 {i} 幕。")},
        ]
        try:
            data = llm_post({"model": MODEL, "messages": messages, "temperature": 0.8}, 100)
            raw = (data.get("choices", [{}])[0].get("message", {}) or {}).get("content", "")
        except Exception as e:
            log_msg(f"[文字游戏] 第{i}幕调用失败：{e}")
            break
        turn = _parse_turn(raw)
        if not turn["scene"]:
            break
        turns = i
        last = turn["what_happened"] or turn["scene"][:80]
        if turn["action"]:
            choices.append(turn["action"])
        _append_memory(f"— 第{i}幕 —\n{turn['scene']}\n（行动：{turn['action'] or '未记录'}）\n")
        _write_checkpoint({
            "node_id": f"scene_{i}",
            "script": os.path.basename(GAME_SCRIPT_FILE),
            "line": i,
            "what_happened": last,
            "key_choices": choices[-10:],
            "attitude_changes": [],
            "ts": datetime.datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            "segment": segment,
            "session_no": session_no,
        })
    if not turns:
        _append_memory("（这场没玩成，没有产生剧情）\n")
        return False, "这场没玩成，没有产生剧情。"
    _append_memory(f"【游玩总结】第{session_no}场共{turns}幕。{last}\n")
    append_game_ledger("text_game", "session_done", {
        "session_no": session_no, "turns": turns, "segment": segment,
        "what_happened": last,
    })
    return True, f"第{session_no}场玩了{turns}幕，已写入 game_memory.txt。"


async def play_session(resume: bool = True):
    """启动一场自主游玩；同一时间只允许一场。返回 (ok, 说明)。

    模型调用是阻塞的，放到线程池执行；调用方用 create_task 启动即可立即返回。
    """
    global PLAYING
    with _PLAY_LOCK:
        if PLAYING:
            return False, "已经在玩了，这次不用再开。"
        PLAYING = True
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _run_session, bool(resume))
    finally:
        with _PLAY_LOCK:
            PLAYING = False
