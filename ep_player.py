# -*- coding: utf-8 -*-
"""
EP 视觉小说自主游玩模块
======================
游戏：《E.P_Original》（Unity + Naninovel 引擎，1920x1080，全屏窗口）
技术栈：BepInEx 插件 EpStateDumper 提供结构化状态（台词/选项/脚本行号）
    + 动作指令通道（ep_action.json → 插件直接调用 Naninovel 运行时 API 开始/推进/选择）
    + 视觉模型只作为标题/菜单兜底；进入剧情后完全零视觉。
游玩记忆独立写入 game_memory.txt（与 qa_summary / 笔记 / 梦境完全分离），
AI 通过 coc_pc_napcat.py 的 read_game_memory 工具读取与总结。
触发方式：空闲轮询五选一中的 [玩EP]。
安全机制：单次会话硬超时 + 步数上限 + 标题/菜单动作阶梯 + 画面无变化硬上限。
"""

import os
import re
import glob
import json
import time
import random
import base64
import shutil
import asyncio
import subprocess

import requests

try:
    import source_ledger          # 来源账本：游戏控制接口的成败流水
except Exception:
    source_ledger = None

_FAIL_TS = {}                      # 同一接口的失败记录最多每分钟一条，避免轮询刷屏


def _ledger(source, endpoint, ok, content="", error="", http_status=None):
    """写一条来源账本记录；账本不可用或失败时静默跳过，绝不影响游玩"""
    if source_ledger is None:
        return
    try:
        if not ok:
            now = time.time()
            if now - _FAIL_TS.get(endpoint, 0) < 60:
                return
            _FAIL_TS[endpoint] = now
        source_ledger.record(source, endpoint, ok, content=content,
                             error=error, http_status=http_status)
    except Exception:
        pass

# ============ 配置 ============
GAME_EXE = r"C:\Users\agent\Desktop\EP\EPWin_0720\EPWin_0720\E.P_Original.exe"
GAME_TITLE_KEYWORD = "E.P_Original"  # Unity 窗口标题默认 = 产品名
GAME_MEMORY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "game_memory.txt")

# Naninovel 存档目录（BepInEx 插件 EpStateDumper 每 0.5s 刷新 current_state.json）
SAVE_DIR = r"C:\Users\agent\AppData\LocalLow\CityStream Studios\E.P_Original\NaninovelData\Saves"
STATE_JSON = os.path.join(SAVE_DIR, "current_state.json")
STATE_MAX_AGE = 5.0             # 文件超过 N 秒没更新视为过期（游戏暂停/未启动）

# 指令通道（插件轮询 ep_action.json，结果写 ep_action_result.json）
PERSIST_DIR = os.path.dirname(os.path.dirname(SAVE_DIR))   # ...\E.P_Original
ACTION_JSON = os.path.join(PERSIST_DIR, "ep_action.json")
ACTION_RESULT_JSON = os.path.join(PERSIST_DIR, "ep_action_result.json")

# ============ 存档索引 checkpoint_index.json（与正文 game_memory.txt 严格隔离） ============
# 设计原则：
#   1. 索引只存【事实】——走到哪个节点、这一段发生了什么、我做过的选择、台词里能直接看出的态度变化。
#   2. 索引绝不存【判断】——「角色在隐瞒某事」这类结论会错，一旦写进索引就成了硬账，
#      后面偏了没人纠。判断留在正文里，跟着剧情改，需要时再回读正文。
#   3. 正文 game_memory.txt 全量保留细节，只在索引不够用时按段读取，
#      每生成一份索引就往正文里写一个锚点行，用来切段。
CHECKPOINT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "checkpoint_index.json")
CHECKPOINT_HISTORY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "checkpoint_history")
CHECKPOINT_ANCHOR = "【索引锚点"        # 正文里的分段锚点前缀
CHECKPOINT_FALLBACK_STEPS = 20          # 未触发事件时的兜底间隔（步）
CHECKPOINT_MIN_GAP = 6                  # 两次索引之间的最小步数间隔，避免选项连发时刷屏
CP_BACKUP_KEEP = 30                     # 冷备份最多保留份数（不进上下文）
CP_MAX_HAPPENED = 80                    # what_happened 字数上限
CP_MAX_CHOICES = 6                      # key_choices 最多条数
CP_MAX_ATTITUDE = 4                     # attitude_changes 最多条数
CP_MAX_ITEM = 60                        # 单条字数上限

# 专用存档槽：直接走 Naninovel StateManager 存到独立槽 Bot.nson，
# 不碰玩家自己的 GameSave001~ / GameQuickSave001~ 槽
QUICK_SLOT = "Bot"
SLOT_FILE = os.path.join(SAVE_DIR, QUICK_SLOT + ".nson")
QUICK_SAVE_TIMEOUT = 8.0
QUICK_LOAD_WAIT = 3.5                   # 读档后等游戏恢复画面
# 自动存档开关：已于 2026-10-23 实测通过（V1:5 存档 → 推进到 V1:10 → 读档回 V1:5，
# 槽文件 10710 字节，进程存活）。开启后每次生成索引会顺带写 Bot.nson，
# 索引与存档一一对应；失败只让 save_slot 变 null，不中断游玩。
SAVE_ENABLED = True

# HTTP API（EpStateDumper 1.2.0 内嵌，优先于 JSON 文件通道）
HTTP_BASE = "http://localhost:6274"
HTTP_TIMEOUT = 8.0

SESSION_MAX_MINUTES = 40        # 单次游玩硬超时（分钟）
SESSION_MAX_STEPS = 150         # 单次游玩最大步数
STEP_PAUSE = (3.0, 5.0)         # 每步之间的随机等待（秒）

# 玩完一段之后，由 AI 自己决定要不要接着玩下一段
CONTINUE_ENABLED = True
CONTINUE_MAX_ROUNDS = 3         # 最多连玩几段（不含第一段）
CONTINUE_TOTAL_MAX_MINUTES = 100  # 连玩总时长上限（分钟），到点强制停
CLICK_ADVANCE = (0.5, 0.75)     # 推进对话的点击位置（归一化：点对话框中部）
WINDOW_WAIT_SEC = 90            # 启动游戏后等待窗口出现的最长时间
VL_TIMEOUT = 90                 # 视觉识别超时（秒）
DECIDE_TIMEOUT = 60             # 决策调用超时（秒）
SUMMARY_TIMEOUT = 60            # 总结调用超时（秒）
FAIL_LIMIT = 10                 # 连续截图/识别失败终止阈值

# === 标题/菜单策略 ===
MENU_LOAD_WAIT = 6.0            # 每次标题动作后等待场景加载（秒）
MENU_MAX_ATTEMPTS = 10          # 标题动作阶梯最多尝试次数
MENU_SAME_IMG_LIMIT = 5         # 连续画面不变硬上限（达到且已尝试多种动作即终止）
STORY_STUCK_LIMIT = 5           # 剧情阶段连续 N 次推进无变化 → 终止
DIALOGUE_STALE_LIMIT = 3        # 兼容旧逻辑（未使用）
VL_INTERVAL = 5                 # 兼容旧逻辑（未使用）
CHOICE_TRIGGER = True           # 兼容旧逻辑（未使用）

PLAYING = False                 # 是否正在游玩中（idle_probe_loop 据此跳过轮询）

# 标题/菜单动作阶梯：(动作, 参数)
MENU_LADDER = [
    ("cmd_start", 0),           # 1. 插件直接触发 TitleNewGameButton / 开始按钮
    ("cmd_start", 0),           # 2. 重试一次
    ("key", "enter"),           # 3. 键盘兜底
    ("key", "space"),
    ("key_seq", "down,enter"),
]

_TITLE_SCRIPTS = {
    "title", "title_screen", "titlescreen", "titlemenu", "title_menu",
    "mainmenu", "main_menu", "menu", "startmenu", "start_menu", "boot",
}
_BAD_SPEAKERS = {"", "author name", "author", "speaker", "作者名", "名字"}


# ============ 窗口管理 ============
def _find_window():
    """按标题关键字查找游戏窗口句柄，找不到返回 0"""
    try:
        import win32gui
        found = []

        def _cb(hwnd, _):
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd) or ""
                if GAME_TITLE_KEYWORD.lower() in title.lower():
                    found.append(hwnd)

        win32gui.EnumWindows(_cb, None)
        return found[0] if found else 0
    except Exception:
        return 0


def _activate(hwnd):
    """把游戏窗口带到前台；AttachThreadInput 提高 SetForegroundWindow 成功率"""
    try:
        import win32gui, win32process, win32api, win32con
        if not hwnd or not win32gui.IsWindow(hwnd):
            return False
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        if win32gui.GetForegroundWindow() == hwnd:
            return True
        ftid = win32api.GetCurrentThreadId()
        fg = win32gui.GetForegroundWindow()
        wtid, _ = win32process.GetWindowThreadProcessId(fg)
        gtid, _ = win32process.GetWindowThreadProcessId(hwnd)
        attached = []
        for tid in (wtid, gtid):
            if tid and tid != ftid:
                try:
                    if win32process.AttachThreadInput(ftid, tid, True):
                        attached.append(tid)
                except Exception:
                    pass
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
        finally:
            for tid in attached:
                try:
                    win32process.AttachThreadInput(ftid, tid, False)
                except Exception:
                    pass
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        return False


def _launch():
    """确保游戏已启动并返回窗口句柄；失败返回 0"""
    hwnd = _find_window()
    if hwnd:
        return hwnd
    if not os.path.exists(GAME_EXE):
        return 0
    try:
        subprocess.Popen([GAME_EXE], cwd=os.path.dirname(GAME_EXE))
    except Exception:
        return 0
    deadline = time.time() + WINDOW_WAIT_SEC
    while time.time() < deadline:
        time.sleep(2)
        hwnd = _find_window()
        if hwnd:
            time.sleep(8)  # 等引擎初始化（Unity 启动画面）
            return _find_window() or hwnd
    return 0


# ============ 截图 ============
def _shot_b64(hwnd):
    """抓游戏窗口区域，压缩后返回 base64；失败返回空串"""
    try:
        import win32gui
        import mss
        from PIL import Image
        import io
        rect = win32gui.GetWindowRect(hwnd)
        w, h = rect[2] - rect[0], rect[3] - rect[1]
        if w <= 0 or h <= 0:
            return ""
        with mss.mss() as s:
            raw = s.grab({"left": rect[0], "top": rect[1], "width": w, "height": h})
        img = Image.frombytes("RGB", raw.size, raw.rgb)
        if max(img.size) > 1280:
            r = 1280.0 / max(img.size)
            img = img.resize((max(1, int(img.width * r)), max(1, int(img.height * r))))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception:
        return ""


def _img_hash(b64_str):
    """快速平均哈希：base64 JPEG → PIL → 缩到 32x18 灰度算均值 bits。"""
    try:
        from PIL import Image as _Im
        import io
        data = base64.b64decode(b64_str)
        im = _Im.open(io.BytesIO(data)).convert("L").resize((32, 18))
        px = list(im.getdata())
        avg = sum(px) / len(px)
        return sum(1 for p in px if p >= avg)
    except Exception:
        return None


# ============ 视觉识别（本地 Ollama qwen3-vl） ============
_VL_SYSTEM = "你是游戏画面解析器。仅输出一个JSON对象，禁止输出其他文字或代码块标记。"


def _vl_recognize(ollama_base, vl_model, b64):
    """识别画面，返回结构化 dict；失败返回 {}"""
    if not b64 or not ollama_base or not vl_model:
        return {}
    prompt = (
        '这是视觉小说游戏画面。仅输出JSON：'
        '{"type":"dialog|choice|menu|title|other",'
        '"speaker":"说话人名字，没有则空",'
        '"text_in_image":"当前对话正文前200字；菜单/标题/选项画面则写可见按钮文字",'
        '"choices":[{"idx":1,"text":"选项文字","cx":0.5,"cy":0.6}],'
        '"hint":"其他可见按钮的简要说明，没有则空"}'
        '。choices 仅当画面出现可点击的选项/菜单按钮时列出（最多6个，idx从1递增），'
        'cx/cy 为按钮中心的归一化坐标(0~1)。忽略系统任务栏。'
    )
    try:
        resp = requests.post(
            f"{ollama_base}/api/chat",
            json={
                "model": vl_model,
                "stream": False,
                "messages": [
                    {"role": "system", "content": _VL_SYSTEM},
                    {"role": "user", "content": prompt, "images": [b64]},
                ],
                "options": {"temperature": 0.1},
            },
            timeout=VL_TIMEOUT,
        )
        if resp.status_code != 200:
            _ledger("game", "game:vision:ollama", False,
                    error=f"画面识别 HTTP {resp.status_code}: {resp.text[:200]}",
                    http_status=resp.status_code)
            return {}
        raw = resp.json().get("message", {}).get("content", "")
        m = re.search(r"\{.*\}", raw, re.S)
        screen = json.loads(m.group(0)) if m else {}
        if screen:
            _ledger("game", "game:vision:ollama", True,
                    content=json.dumps(screen, ensure_ascii=False)[:300],
                    http_status=resp.status_code)
        else:
            _ledger("game", "game:vision:ollama", False,
                    error="画面识别未解析出 JSON",
                    http_status=resp.status_code)
        return screen
    except Exception as e:
        _ledger("game", "game:vision:ollama", False, error=f"画面识别异常：{e}")
        return {}


def _vl_pick_menu_button(screen):
    """从视觉结果里挑最像『开始/继续/读档』的按钮；返回 (cx, cy, text) 或 None"""
    keys = ("start", "开始", "新游戏", "新的", "new game", "continue", "继续",
            "load", "读档", "载入", "加载", "读取", "gain", "story")
    cands = [c for c in (screen.get("choices") or []) if isinstance(c, dict)]
    for c in cands:
        t = (c.get("text") or "").strip().lower()
        if not t:
            continue
        if any(k in t for k in keys):
            try:
                return float(c.get("cx", 0.5)), float(c.get("cy", 0.5)), (c.get("text") or "")
            except Exception:
                return 0.5, 0.5, (c.get("text") or "")
    for c in cands:
        try:
            return float(c.get("cx", 0.5)), float(c.get("cy", 0.5)), (c.get("text") or "")
        except Exception:
            continue
    return None


# ============ 决策（DeepSeek） ============
_DECIDE_SYSTEM = (
    "你是<角色名>，正在替自己游玩视觉小说《E.P》。根据结构化游戏状态决定下一步。"
    '仅输出一个JSON对象：{"action":"advance|click|stop","choice":1,"message":"","log":""}。'
    "advance=推进对话；click=选择选项（choice填选项idx）；stop=结束本次游玩。"
    "message=此刻想发给开发者的话：只在遇到重要剧情、好玩的东西或真有想说的时才发，多数时候留空，禁止带时间戳。"
    "log=一句话记录本步内容（用于游玩记忆）。"
    "你凭自己的喜好做选择，这是你自己的游玩过程。"
)


def _decide(deepseek_url, model, deepseek_key, screen, hist_tail, index_line=""):
    """决策下一步动作，返回 dict；失败返回 {}。index_line=存档索引压缩行，用于接上之前的进度。"""
    if not (deepseek_url and model and deepseek_key):
        return {}
    sys_prompt = _DECIDE_SYSTEM
    if index_line:
        sys_prompt += (
            f"\n\n【你的存档索引】（上一次游玩留下的，只记事实不记判断；"
            f"细节在游玩记忆正文里，不够用时再回读）\n{index_line}"
        )
    try:
        resp = requests.post(
            deepseek_url,
            headers={"Authorization": f"Bearer {deepseek_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content":
                        f"游戏状态：{json.dumps(screen, ensure_ascii=False)}\n\n"
                        f"最近游玩日志：\n{hist_tail or '（刚开始玩）'}"},
                ],
                "temperature": 0.7,
                "response_format": {"type": "json_object"},
                "max_tokens": 500,
            },
            timeout=DECIDE_TIMEOUT,
        )
        if resp.status_code != 200:
            return {}
        raw = resp.json()["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", raw, re.S)
        return json.loads(m.group(0)) if m else {}
    except Exception:
        return {}


def _summarize(deepseek_url, model, deepseek_key, session_log):
    """会话结束后让 AI 自己总结本次游玩（第一人称）"""
    if not (deepseek_url and model and deepseek_key):
        return ""
    try:
        resp = requests.post(
            deepseek_url,
            headers={"Authorization": f"Bearer {deepseek_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content":
                        "你是<角色名>。用第一人称、300字以内总结这次游玩《E.P》的经过："
                        "从哪继续的、剧情发生了什么、做了哪些选择、玩到了哪里。禁止带时间戳。"},
                    {"role": "user", "content": "本次游玩日志：\n" + "\n".join(session_log[-80:])},
                ],
                "temperature": 0.6,
                "max_tokens": 800,
            },
            timeout=SUMMARY_TIMEOUT,
        )
        if resp.status_code != 200:
            return ""
        return resp.json()["choices"][0]["message"]["content"].strip()
    except Exception:
        return ""


def _decide_continue(deepseek_url, model, deepseek_key, summary, steps, node,
                     round_no, used_minutes):
    """一段玩完后，由 AI 自己判断要不要接着玩。返回 (要不要继续, 一句理由)。
    失败一律返回 False——默认停下，不默认继续，避免一个人无限玩下去。"""
    if not (deepseek_url and model and deepseek_key):
        return False, ""
    if round_no > CONTINUE_MAX_ROUNDS:
        return False, "已经连玩到上限"
    if used_minutes >= CONTINUE_TOTAL_MAX_MINUTES:
        return False, "总时长到上限"
    try:
        resp = requests.post(
            deepseek_url,
            headers={"Authorization": f"Bearer {deepseek_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content":
                        "你在决定要不要接着玩视觉小说《E.P》下一段。只看有没有必要继续，不看想不想。\n"
                        "该继续的情况：正卡在一个悬念/刚到关键对话/上一段基本没推进实质剧情。\n"
                        "该停的情况：到了一个自然的停顿点/该睡了/该去做别的事/这一段已经反复打转。\n"
                        "只输出JSON：{\"continue\":true或false,\"reason\":\"不超过20字，说明为什么\"}"},
                    {"role": "user", "content":
                        f"刚玩完这一段：{summary or '（没有可读的剧情）'}\n"
                        f"本段步数：{steps}，当前节点：{node or '未知'}，"
                        f"这是连玩的第 {round_no} 段，今天已玩 {used_minutes:.0f} 分钟。"},
                ],
                "temperature": 0.3,
                "response_format": {"type": "json_object"},
                "max_tokens": 200,
            },
            timeout=SUMMARY_TIMEOUT,
        )
        if resp.status_code != 200:
            return False, ""
        raw = resp.json()["choices"][0]["message"]["content"]
        m = re.search(r"\{.*\}", raw, re.S)
        d = json.loads(m.group(0)) if m else {}
        keep = bool(d.get("continue")) is True
        if keep and round_no > CONTINUE_MAX_ROUNDS:
            return False, "已经连玩到上限"
        return keep, str(d.get("reason") or "")[:40]
    except Exception:
        return False, ""


# ============ 游玩记忆（独立文件，与 qa_summary 分离） ============
def _session_no():
    """当前是第几次游玩会话（按文件中会话头计数）"""
    try:
        with open(GAME_MEMORY_FILE, "r", encoding="utf-8") as f:
            return f.read().count("【游玩会话") + 1
    except Exception:
        return 1


def _append_memory(text):
    """追加写入游玩记忆（只追加、不覆盖）"""
    try:
        with open(GAME_MEMORY_FILE, "a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n")
    except Exception:
        pass


# ============ 存档索引：节点标识 / 读写 / 生成 ============
def _node_id(state):
    """当前节点标识 = script:line。Naninovel 的 label 常为空，不能依赖它。"""
    if not state:
        return ""
    script = (state.get("script") or "").strip()
    if not script:
        return ""
    try:
        line = int(state.get("line"))
    except Exception:
        line = -1
    return f"{script}:{line}"


def _load_checkpoint():
    """读最新索引；不存在或损坏返回 None（绝不抛异常打断游玩）"""
    try:
        with open(CHECKPOINT_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _checkpoint_line(cp):
    """把索引压成一行文本，供注入 Prompt / 工具返回（不读正文）"""
    if not isinstance(cp, dict) or not cp:
        return ""
    parts = []
    if cp.get("node_id"):
        parts.append(f"位置 {cp['node_id']}")
    if cp.get("what_happened"):
        parts.append(f"上一段：{cp['what_happened']}")
    if cp.get("key_choices"):
        parts.append("我做过的选择：" + "；".join(cp["key_choices"]))
    if cp.get("attitude_changes"):
        parts.append("台词里看出的态度变化：" + "；".join(cp["attitude_changes"]))
    if cp.get("uncertain"):
        parts.append("（这段索引标注为不确定，必要时回读正文）")
    return "｜".join(p for p in parts if p)


def _segment_no():
    """正文里已有多少段（锚点个数），用于给新锚点编号"""
    try:
        with open(GAME_MEMORY_FILE, "r", encoding="utf-8") as f:
            return f.read().count(CHECKPOINT_ANCHOR)
    except Exception:
        return 0


def _save_checkpoint(cp):
    """覆盖写最新索引，同时留一份时间戳冷备份（冷备份不进上下文）"""
    try:
        with open(CHECKPOINT_FILE, "w", encoding="utf-8") as f:
            json.dump(cp, f, ensure_ascii=False, indent=2)
        try:
            os.makedirs(CHECKPOINT_HISTORY_DIR, exist_ok=True)
            bak = os.path.join(CHECKPOINT_HISTORY_DIR,
                               f"checkpoint_{time.strftime('%Y%m%d_%H%M%S')}.json")
            with open(bak, "w", encoding="utf-8") as f:
                json.dump(cp, f, ensure_ascii=False, indent=2)
            olds = sorted(glob.glob(os.path.join(CHECKPOINT_HISTORY_DIR, "checkpoint_*.json")))
            for old in olds[:-CP_BACKUP_KEEP]:
                try:
                    os.remove(old)
                except Exception:
                    pass
        except Exception:
            pass
        return True
    except Exception:
        return False


_CP_SYSTEM = (
    "你在为视觉小说《E.P》的游玩过程生成一份「存档索引」。索引只记事实，不记判断。"
    '仅输出一个JSON对象：{"what_happened":"","key_choices":[],"attitude_changes":[],"uncertain":false}\n'
    "规则：\n"
    "1. what_happened：不超过40字，只写这一段剧情【发生了什么】，陈述句。不写感受、不写文采、不排比。\n"
    "2. key_choices：只写我【已经做过】的选项，每条不超过30字；没做过就填空数组。不要写打算做什么。\n"
    "3. attitude_changes：只写台词里【能直接看出】的人物态度变化，每条不超过30字，"
    "格式「某人→某人：怎么变的」；看不出来就填空数组。这是观察，不是推断。\n"
    "4. 禁止写「我判断/我认为/角色一定在隐瞒」这类结论——判断会错，写进索引就成了改不掉的硬账。\n"
    "5. uncertain：若日志残缺、读不出主线，填 true；否则 false。\n"
    "禁止输出JSON以外的任何文字。"
)


def _clamp_list(v, limit, max_len=CP_MAX_ITEM):
    out = []
    if isinstance(v, list):
        for it in v:
            s = _clean_text(str(it)) if not isinstance(it, str) else _clean_text(it)
            if s:
                out.append(s[:max_len])
            if len(out) >= limit:
                break
    return out


def _checkpoint_from_log(lines, state, session_no, steps, reason):
    """LLM 不可用时的兜底：只照抄日志里的字面事实，绝不补写推断"""
    choices, said = [], []
    for ln in lines:
        m = re.search(r"选择#\d+：(.+)$", ln)
        if m:
            choices.append(m.group(1).strip()[:CP_MAX_ITEM])
        m2 = re.search(r"推进 \| [^：]*：(.+)$", ln)
        if m2:
            said.append(m2.group(1).strip())
    happened = ""
    if said:
        tail = said[-1]
        happened = ("…" + tail if len(said) > 1 else tail)[:CP_MAX_HAPPENED]
    return {
        "node_id": _node_id(state),
        "script": (state or {}).get("script") or "",
        "line": (state or {}).get("line", -1),
        "in_choice": bool((state or {}).get("choices")),
        "what_happened": happened or "（这段日志里没有可读出台词的行）",
        "key_choices": choices[-CP_MAX_CHOICES:],
        "attitude_changes": [],
        "uncertain": True,
        "source": "fallback",
        "reason": reason,
        "session_no": session_no,
        "steps": steps,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _make_checkpoint(deepseek_url, model, deepseek_key, lines, state,
                     session_no, steps, reason):
    """生成一份索引 dict。优先 LLM，失败退到字面兜底。"""
    base = {
        "node_id": _node_id(state),
        "script": (state or {}).get("script") or "",
        "line": (state or {}).get("line", -1),
        "in_choice": bool((state or {}).get("choices")),
        "reason": reason,
        "session_no": session_no,
        "steps": steps,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if not lines:
        base.update({"what_happened": "", "key_choices": [],
                     "attitude_changes": [], "uncertain": False,
                     "source": "empty", "save_slot": None})
        return base
    raw = ""
    if deepseek_url and model and deepseek_key:
        try:
            resp = requests.post(
                deepseek_url,
                headers={"Authorization": f"Bearer {deepseek_key}",
                         "Content-Type": "application/json"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": _CP_SYSTEM},
                        {"role": "user", "content":
                            "这一段游玩日志：\n" + "\n".join(lines[-90:])},
                    ],
                    "temperature": 0.2,
                    "response_format": {"type": "json_object"},
                    "max_tokens": 500,
                },
                timeout=SUMMARY_TIMEOUT,
            )
            if resp.status_code == 200:
                raw = resp.json()["choices"][0]["message"]["content"]
        except Exception:
            raw = ""
    d = {}
    if raw:
        try:
            m = re.search(r"\{.*\}", raw, re.S)
            d = json.loads(m.group(0)) if m else {}
        except Exception:
            d = {}
    if not isinstance(d, dict) or not d:
        cp = _checkpoint_from_log(lines, state, session_no, steps, reason)
        cp["save_slot"] = None
        return cp
    base.update({
        "what_happened": _clean_text(str(d.get("what_happened") or ""))[:CP_MAX_HAPPENED],
        "key_choices": _clamp_list(d.get("key_choices"), CP_MAX_CHOICES),
        "attitude_changes": _clamp_list(d.get("attitude_changes"), CP_MAX_ATTITUDE),
        "uncertain": bool(d.get("uncertain")),
        "source": "llm",
        "save_slot": None,
    })
    return base


async def _flush_checkpoint(reason, state, lines, session_no, steps,
                            deepseek_url, model, deepseek_key, log_fn, do_save=None,
                            node_verified=None):
    """生成并落盘一份索引，同时做一次专用槽快存，并往正文写分段锚点。
    索引里的 node_id 与快存的画面是同一时刻，保证索引和存档一一对应。"""
    cp = await asyncio.to_thread(_make_checkpoint, deepseek_url, model, deepseek_key,
                                 lines, state, session_no, steps, reason)
    # 快存：让索引指向一个真的能回去的原生存档（SAVE_ENABLED 未开启时跳过）
    if do_save is None:
        do_save = SAVE_ENABLED
    cp["save_slot"] = None
    # 不在剧情内（标题/开局瞬间）不存：Naninovel 这时存出来的只有空壳，还会把上一份好档顶掉
    if do_save and not _node_id(state):
        do_save = False
        cp["save_msg"] = "当前不在剧情内（script 为空），跳过存档"
    if do_save:
        try:
            ok_sv, msg_sv = await asyncio.to_thread(_quick_save)
            if ok_sv:
                cp["save_slot"] = QUICK_SLOT
            else:
                cp["save_msg"] = (msg_sv or "")[:120]
        except Exception as e:
            cp["save_msg"] = f"快存异常：{e}"[:120]
    seg = await asyncio.to_thread(_segment_no)
    cp["segment"] = seg + 1
    if node_verified is not None:
        cp["node_verified"] = bool(node_verified)
    await asyncio.to_thread(_save_checkpoint, cp)
    await asyncio.to_thread(
        _append_memory,
        f"{CHECKPOINT_ANCHOR} 段#{seg + 1} node={cp.get('node_id') or '未知'} "
        f"触发={reason} ts={cp['ts']}】")
    log_fn(f"[玩EP] 索引已写：段#{seg + 1} node={cp.get('node_id')} "
           f"触发={reason} 来源={cp.get('source')} 快存={cp.get('save_slot') or '失败'}")
    return cp


def _slot_mtime():
    try:
        return os.path.getmtime(SLOT_FILE) if os.path.exists(SLOT_FILE) else 0.0
    except Exception:
        return 0.0


def _slot_ok(path):
    """校验槽文件是不是一份真存档：解压后必须能读到非空的 playbackSpot.scriptName。
    空壳档（开局/脚本切换瞬间存出来的）只有几 KB JSON 且 scriptName 为空，直接判无效。"""
    try:
        import zlib
        if not os.path.exists(path):
            return False
        b = open(path, "rb").read()
        if len(b) < 20000:
            return False
        t = zlib.decompress(b, -15).decode("utf-8", "replace")[:200000]
        m = re.search(r'"playbackSpot":\{"scriptName":"([^"]*)"', t)
        return bool(m and m.group(1))
    except Exception:
        return False


def _slot_backup(path):
    """把当前槽复制一份到 checkpoint_history，返回备份路径（失败返回空串）"""
    try:
        os.makedirs(CHECKPOINT_HISTORY_DIR, exist_ok=True)
        dst = os.path.join(CHECKPOINT_HISTORY_DIR,
                           f"{QUICK_SLOT}_{time.strftime('%Y%m%d_%H%M%S')}.nson")
        shutil.copy2(path, dst)
        olds = sorted(glob.glob(os.path.join(CHECKPOINT_HISTORY_DIR, f"{QUICK_SLOT}_*.nson")))
        for old in olds[:-CP_BACKUP_KEEP]:
            try:
                os.remove(old)
            except Exception:
                pass
        return dst
    except Exception:
        return ""


def _quick_save(slot=QUICK_SLOT):
    """存进专用槽（Bot.nson），绝不动玩家自己的存档。返回 (ok, msg)。
    写前备份旧槽，写完校验是不是真存档（不只是看大小）；坏档立刻回滚。"""
    before = _slot_mtime()
    good_before = _slot_backup(SLOT_FILE) if (os.path.exists(SLOT_FILE) and _slot_ok(SLOT_FILE)) else ""
    bak = SLOT_FILE + ".bak"
    if before:
        try:
            shutil.copy2(SLOT_FILE, bak)
        except Exception:
            pass
    d = _send_action("save_slot", timeout=QUICK_SAVE_TIMEOUT, arg=slot)
    if not d.get("ok"):
        return False, (d.get("msg") or "save_slot 未接受")[:160]
    deadline = time.time() + QUICK_SAVE_TIMEOUT
    while time.time() < deadline:
        if _slot_mtime() > before:
            break
        time.sleep(0.3)
    if not _slot_ok(SLOT_FILE):
        # 存出来的是空壳：把上一份好档写回去，别让它把好档顶掉
        restored = ""
        for cand in (good_before, bak):
            if cand and os.path.exists(cand) and _slot_ok(cand):
                try:
                    shutil.copy2(cand, SLOT_FILE)
                    restored = cand
                except Exception:
                    pass
                break
        size = os.path.getsize(SLOT_FILE) if os.path.exists(SLOT_FILE) else 0
        return False, (f"存档是空壳（{size} 字节），已回滚" + ("到上一份好档" if restored else "失败"))
    size = os.path.getsize(SLOT_FILE)
    return True, f"{slot}.nson 已写入（{size} 字节）"


def _quick_load(slot=QUICK_SLOT):
    """从专用槽（Bot.nson）读档。返回 (ok, msg)"""
    if not os.path.exists(SLOT_FILE):
        return False, f"没有专用槽 {slot}.nson"
    if not _slot_ok(SLOT_FILE):
        # 当前槽是空壳，退回到 checkpoint_history 里最新的一份好档
        cands = sorted(glob.glob(os.path.join(CHECKPOINT_HISTORY_DIR, f"{QUICK_SLOT}_*.nson")),
                       reverse=True)
        for c in cands:
            if _slot_ok(c):
                try:
                    shutil.copy2(c, SLOT_FILE)
                    break
                except Exception:
                    continue
        else:
            return False, f"专用槽 {slot}.nson 是空壳，且没有可用的历史备份"
    d = _send_action("load_slot", timeout=10.0, arg=slot)
    return bool(d.get("ok")), (d.get("msg") or "")[:160]


# ============ 文本清洗 / 状态判定 ============
def _clean_text(s):
    s = (s or "").replace("\r", " ").replace("\n", " ").strip()
    s = re.sub(r"<[^>]+>", "", s)
    return s


def _clean_speaker(s):
    s = _clean_text(s)
    return "" if s.lower() in _BAD_SPEAKERS else s


def _is_title_script(script):
    s = (script or "").strip().lower()
    if not s:
        return True          # 脚本名为空 = 尚未进入剧情
    return s in _TITLE_SCRIPTS or s.startswith("title") or "menu" in s


def _progress_key(st):
    if not st:
        return None
    return (st.get("script"), st.get("label"), st.get("line"),
            st.get("inline"), _clean_text(st.get("dialogue"))[:30],
            len(st.get("choices") or []))


# ============ 操作执行 ============
def _click_norm(hwnd, cx, cy):
    """按归一化坐标点击游戏窗口内位置；点击后校验前台，失败改 PostMessage"""
    try:
        import win32gui, win32con
        import pyautogui
        rect = win32gui.GetWindowRect(hwnd)
        w, h = rect[2] - rect[0], rect[3] - rect[1]
        if w <= 0 or h <= 0:
            return False
        cx = min(max(cx, 0.0), 1.0)
        cy = min(max(cy, 0.0), 1.0)
        x = int(rect[0] + cx * w)
        y = int(rect[1] + cy * h)
        fg_ok = _activate(hwnd)
        pyautogui.moveTo(x, y, duration=0.15)
        pyautogui.click()
        if (not fg_ok) or win32gui.GetForegroundWindow() != hwnd:
            # 后台窗口兜底：向客户区投递鼠标消息
            cl, ct, cr, cb = win32gui.GetClientRect(hwnd)
            px = int(cx * max(1, cr - cl - 1))
            py = int(cy * max(1, cb - ct - 1))
            lp = (py << 16) | (px & 0xFFFF)
            win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lp)
            win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lp)
            time.sleep(0.05)
            win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lp)
        return True
    except Exception:
        return False


def _press_key(key):
    try:
        import pyautogui
        pyautogui.press(key)
        return True
    except Exception:
        return False


def _press_key_seq(seq):
    ok = True
    for k in (seq or "").split(","):
        k = k.strip()
        if not k:
            continue
        ok = _press_key(k) and ok
        time.sleep(0.25)
    return ok


# ============ 结构化状态读取（跳过视觉模型） ============
def _read_state_json():
    """读取当前游戏状态；读不到时记一条来源账本失败记录并返回 None"""
    d = _read_state_raw()
    if d is None:
        _ledger("game", "game:state", False,
                error="结构化状态读取失败：HTTP /state 与 current_state.json 均不可用（游戏未运行/插件未就绪）")
    return d


def _read_state_raw():
    """读取当前游戏状态。优先 HTTP GET /state，失败 fallback 到 current_state.json。
    返回 dict（script/label/line/speaker/dialogue/choices/isWaitingForInput/isPlaying）或 None。"""
    # 1. 优先 HTTP API
    try:
        r = requests.get(f"{HTTP_BASE}/state", timeout=HTTP_TIMEOUT)
        if r.status_code == 200:
            d = r.json()
            if isinstance(d, dict):
                return d
    except Exception:
        pass  # HTTP 不通，fallback 到文件
    # 2. fallback：读 current_state.json
    try:
        if not os.path.exists(STATE_JSON):
            return None
        if time.time() - os.path.getmtime(STATE_JSON) > STATE_MAX_AGE:
            return None  # 过期：游戏没跑或引擎未初始化
        # C# Encoding.UTF8 写入默认带 BOM，必须用 utf-8-sig 吞掉
        with open(STATE_JSON, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return None
        ts = d.get("ts")
        if isinstance(ts, (int, float)) and ts > 1e11:
            if abs(time.time() - ts / 1000.0) > STATE_MAX_AGE:
                return None
        return d
    except Exception:
        return None


# ============ 指令通道 ============
_ACTION_SEQ = 0


def _send_action(action, idx=0, timeout=4.0, arg=""):
    """执行动作指令。优先 HTTP POST /action，失败 fallback 到 ep_action.json 文件通道。
    arg 为附加字符串参数（如按钮标签）。
    返回 result dict（含 ok/msg）或 {}"""
    # 1. 优先 HTTP API
    _ep = f"game:action/{action}"
    _http = None
    try:
        r = requests.post(f"{HTTP_BASE}/action",
                          json={"action": action, "idx": int(idx), "arg": arg or ""},
                          timeout=max(timeout, HTTP_TIMEOUT))
        _http = r.status_code
        if r.status_code == 200:
            d = r.json()
            if isinstance(d, dict):
                _ledger("game", _ep, bool(d.get("ok")),
                        content=str(d.get("msg", ""))[:300],
                        error="" if d.get("ok") else str(d.get("msg", "")),
                        http_status=_http)
                return d
    except Exception:
        pass  # HTTP 不通，fallback 到文件通道
    # 2. fallback：写 ep_action.json
    global _ACTION_SEQ
    try:
        _ACTION_SEQ += 1
        seq = _ACTION_SEQ
        payload = {"seq": seq, "action": action, "idx": int(idx),
                   "arg": arg or "", "ts": int(time.time() * 1000)}
        with open(ACTION_JSON, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(0.15)
            try:
                # C# WriteAllText UTF8 带 BOM，这里必须用 utf-8-sig
                with open(ACTION_RESULT_JSON, "r", encoding="utf-8-sig") as f:
                    r = json.load(f)
            except Exception:
                continue
            if isinstance(r, dict) and r.get("seq") == seq:
                _ledger("game", _ep, bool(r.get("ok")),
                        content=f"{str(r.get('msg', ''))[:300]}（文件通道）",
                        error="" if r.get("ok") else str(r.get("msg", "")),
                        http_status=_http)
                return r
    except Exception as e:
        _ledger("game", _ep, False, error=f"文件通道异常：{e}", http_status=_http)
        return {}
    _ledger("game", _ep, False,
            error=f"动作指令无响应（action={action} idx={idx} arg={arg}，HTTP 状态={_http}）",
            http_status=_http)
    return {}


def _wait_script_change(hwnd, prev_script, timeout=MENU_LOAD_WAIT):
    """动作后等待场景加载，并反复读 state，直到脚本名变化或出现台词"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        time.sleep(0.6)
        _activate(hwnd)
        st = _read_state_json()
        if st is None:
            continue
        last = st
        if (st.get("script") or "") != prev_script:
            return st
        if _clean_text(st.get("dialogue")):
            return st
    return last if last is not None else _read_state_json()


def _is_menu_vl_step(attempt_idx):
    """标题态控制视觉调用频率：整个阶梯最多 2 次（第 2、第 8 步）"""
    return MENU_LADDER[attempt_idx % len(MENU_LADDER)][0] == "vl_click"


# ============ 游玩主流程 ============
async def _play_once(send_func=None, deepseek_key="", deepseek_url="", model="",
                     ollama_base="", vl_model="", log_fn=print, resume=False,
                     round_no=1):
    """完整游玩会话。send_func(msg) 为异步发消息回调。返回 (是否正常, 结束原因, 总结, 步数, 节点)。"""
    global PLAYING, _ACTION_SEQ
    if PLAYING:
        return True, "已在游玩中", "", 0, ""
    if not os.path.exists(GAME_EXE):
        return False, "未找到游戏程序", "", 0, ""
    PLAYING = True
    try:
        log_fn(f"[玩EP] 开始第 {round_no} 段（resume={resume}）")
        log_fn("[玩EP] 启动/定位游戏窗口...")
        hwnd = await asyncio.to_thread(_launch)
        if not hwnd:
            return False, "游戏窗口未能启动", "", 0, ""
        session_no = await asyncio.to_thread(_session_no)
        _append_memory(f"\n【游玩会话 #{session_no}】")

        # --- 读存档索引：启动先读索引，不读正文 ---
        cp_start = await asyncio.to_thread(_load_checkpoint)
        index_line = _checkpoint_line(cp_start)
        cp_lines = []              # 自上次索引以来写入正文的行（供生成新索引）
        cp_last_steps = 0          # 上次生成索引时的步数
        cp_last_node = ""
        prev_script = ""
        if index_line:
            log_fn(f"[玩EP] 读到存档索引：{index_line[:160]}")
        else:
            log_fn("[玩EP] 没有存档索引（首次游玩或还没生成过）")

        # 指令 seq 用当前时间初始化，避免与上一进程遗留的 ep_action.json 冲突
        _ACTION_SEQ = int(time.time()) % 1000000

        hist = []           # 会话内最近日志（供决策参考）
        session_log = []    # 完整会话日志（供总结）
        deadline = time.time() + SESSION_MAX_MINUTES * 60
        steps = 0
        vl_calls = 0
        stop_reason = ""
        last_img_hash = None
        same_img_count = 0
        menu_attempt = 0
        story_stuck = 0
        none_state_count = 0
        last_dialogue = ""       # 上一条已写入 txt 的台词，用于去重（插件文本可能滞后一行）
        last_menu_desc = ""      # 上一条标题画面动作描述，连续重复时不再写入

        await asyncio.to_thread(_activate, hwnd)
        st = await asyncio.to_thread(_read_state_json)
        if st:
            log_fn(f"[玩EP] 插件已就绪：script={st.get('script')} line={st.get('line')} "
                   f"dialogue={_clean_text(st.get('dialogue'))[:30] or '（空）'}")

        # --- resume：只要专用槽里有一份真存档就优先读它（它永远是最接近当前进度的恢复点）；
        # 槽坏了/没有才照常从标题进，不中断会话 ---
        node_verified = None
        if resume and _slot_ok(SLOT_FILE):
            log_fn(f"[玩EP] 请求读档：槽={QUICK_SLOT} 索引node={cp_start.get('node_id') if cp_start else '无'}")
            # Naninovel 只有在游戏会话内才能读档：标题态直接 LoadGameAsync 会静默失败（脚本变空、停在标题）。
            # 所以先确认已经在剧情里，没有就先开始一局，等脚本非空再读档。
            st_now = await asyncio.to_thread(_read_state_json)
            if not _node_id(st_now) or _is_title_script((st_now or {}).get("script") or ""):
                log_fn("[玩EP] 当前不在剧情内，先开始一局再读档")
                await asyncio.to_thread(_send_action, "start", 0, 6.0)
                for _ in range(15):
                    await asyncio.sleep(1.0)
                    st_now = await asyncio.to_thread(_read_state_json)
                    if _node_id(st_now) and not _is_title_script(st_now.get("script") or ""):
                        break
                log_fn(f"[玩EP] 进入剧情：{_node_id(st_now) or '未进入'}")
            if _node_id(st_now) and not _is_title_script(st_now.get("script") or ""):
                for attempt in (1, 2):
                    ok_ld, msg_ld = await asyncio.to_thread(_quick_load)
                    log_fn(f"[玩EP] 读档第 {attempt} 次 {ok_ld}：{msg_ld[:140]}")
                    if not ok_ld:
                        break
                    await asyncio.sleep(QUICK_LOAD_WAIT)
                    st_after = await asyncio.to_thread(_read_state_json)
                    now_node = _node_id(st_after)
                    if now_node:
                        want_node = cp_start.get("node_id") or ""
                        node_verified = bool(want_node) and (now_node == want_node)
                        log_fn(f"[玩EP] 读档后校验：现在={now_node} 索引={want_node or '无'} "
                               f"→ {'一致' if node_verified else '不一致（以实际画面为准）'}")
                        break
                    log_fn("[玩EP] 读档后脚本为空（读档无效），重试一次")
                else:
                    log_fn("[玩EP] 两次读档都没恢复出剧情，按正常流程进")
            else:
                log_fn("[玩EP] 未能进入剧情，跳过读档，按标题流程处理")
        elif resume:
            log_fn("[玩EP] 请求读档，但槽里没有真存档，按正常流程进")

        while steps < SESSION_MAX_STEPS and time.time() < deadline:
            hwnd = await asyncio.to_thread(_find_window)
            if not hwnd:
                stop_reason = "游戏窗口已关闭"
                break
            await asyncio.to_thread(_activate, hwnd)
            state = await asyncio.to_thread(_read_state_json)

            # --- 读不到状态：有限兜底，绝不无限空转 ---
            if state is None:
                none_state_count += 1
                if none_state_count >= 8:
                    stop_reason = "读不到游戏状态（EpStateDumper 未输出/游戏未运行）"
                    break
                log_fn(f"[玩EP] 读不到结构化状态 {none_state_count}/8（激活窗口后重试）")
                await asyncio.to_thread(_activate, hwnd)
                await asyncio.sleep(2.0)
                continue
            none_state_count = 0

            script = (state.get("script") or "").strip()
            dialogue = _clean_text(state.get("dialogue"))
            speaker = _clean_speaker(state.get("speaker"))
            state_choices = []
            for c in (state.get("choices") or []):
                if isinstance(c, dict) and (c.get("text") or "").strip():
                    state_choices.append({"idx": c.get("idx") or (len(state_choices) + 1),
                                          "text": c.get("text").strip()})

            # ================= 标题/菜单态 =================
            if _is_title_script(script) and not dialogue:
                if menu_attempt >= MENU_MAX_ATTEMPTS:
                    stop_reason = (f"标题/菜单尝试 {menu_attempt} 种方式仍未进入剧情"
                                   f"（script={script or '空'}，画面连续 {same_img_count} 次不变）")
                    break

                b64 = await asyncio.to_thread(_shot_b64, hwnd)
                cur_hash = _img_hash(b64) if b64 else None
                if cur_hash is not None and last_img_hash is not None:
                    same_img_count = same_img_count + 1 if cur_hash == last_img_hash else 0
                last_img_hash = cur_hash

                act, arg = MENU_LADDER[menu_attempt % len(MENU_LADDER)]
                desc = ""
                if act == "cmd_start":
                    res = await asyncio.to_thread(_send_action, "start", 0, 4.0)
                    desc = f"插件开始指令 ok={res.get('ok')} {res.get('msg', '')}"
                elif act == "vl_click":
                    vl_calls += 1
                    screen = await asyncio.to_thread(_vl_recognize, ollama_base, vl_model, b64)
                    pick = _vl_pick_menu_button(screen) if screen else None
                    if pick:
                        await asyncio.to_thread(_click_norm, hwnd, pick[0], pick[1])
                        desc = f"视觉定位点击『{pick[2][:20]}』({pick[0]:.2f},{pick[1]:.2f})"
                    else:
                        await asyncio.to_thread(_press_key, "enter")
                        desc = "视觉未给出坐标，改按 Enter"
                elif act == "click":
                    await asyncio.to_thread(_click_norm, hwnd, arg[0], arg[1])
                    desc = f"点击 ({arg[0]:.2f},{arg[1]:.2f})"
                elif act == "key":
                    await asyncio.to_thread(_press_key, arg)
                    desc = f"按键 {arg}"
                elif act == "key_seq":
                    await asyncio.to_thread(_press_key_seq, arg)
                    desc = f"按键序列 {arg}"

                steps += 1
                menu_attempt += 1
                log_fn(f"[玩EP] 标题第 {menu_attempt} 次尝试：{desc}"
                       f"（script={script or '空'}，画面不变计数={same_img_count}）")
                if desc != last_menu_desc:
                    _append_memory(f"[步{steps}] 标题画面：{desc}")
                    last_menu_desc = desc

                new_state = await asyncio.to_thread(_wait_script_change, hwnd, script, MENU_LOAD_WAIT)
                if new_state is not None and (
                        (new_state.get("script") or "") != script
                        or _clean_text(new_state.get("dialogue"))):
                    log_fn(f"[玩EP] 已离开标题：script={new_state.get('script')} "
                           f"line={new_state.get('line')} "
                           f"dialogue={_clean_text(new_state.get('dialogue'))[:30]}")
                    same_img_count = 0
                    menu_attempt = 0
                    last_img_hash = None
                    continue

                if same_img_count >= MENU_SAME_IMG_LIMIT and menu_attempt >= 3:
                    stop_reason = (f"画面长时间无变化（连续 {same_img_count} 次），"
                                   f"疑似卡在标题/菜单（script={script or '空'}）")
                    break
                if menu_attempt >= MENU_MAX_ATTEMPTS:
                    stop_reason = f"标题/菜单尝试 {menu_attempt} 种方式仍无法进入剧情"
                    break
                await asyncio.sleep(0.4)
                continue

            # ================= 剧情态（纯结构化，零视觉） =================
            prev_key = _progress_key(state)
            steps += 1

            if state_choices:
                ctx = {
                    "type": "choice",
                    "speaker": speaker,
                    "text_in_image": dialogue,
                    "hint": f"script={script} line={state.get('line', -1)}",
                    "choices": state_choices,
                }
                d = await asyncio.to_thread(_decide, deepseek_url, model, deepseek_key,
                                            ctx, "\n".join(hist[-6:]), index_line)
                try:
                    ci = int(d.get("choice") or 1)
                except Exception:
                    ci = 1
                if not any(c["idx"] == ci for c in state_choices):
                    ci = state_choices[0]["idx"]
                pick = next((c for c in state_choices if c["idx"] == ci), state_choices[0])
                res = await asyncio.to_thread(_send_action, "choose", ci, 4.0)
                line = f"[步{steps}] 选择#{ci}：{pick['text']}"
                # 验证选择是否真正生效：选项仍在且行号未变 = 没生效
                await asyncio.sleep(1.2)
                after = await asyncio.to_thread(_read_state_json)
                unchanged = (after is not None
                             and bool(after.get("choices"))
                             and after.get("line") == state.get("line"))
                if not res.get("ok") or unchanged:
                    # 兜底：按选项序号估算坐标真实点击
                    n = len(state_choices)
                    pos = min(max(0.5 + (ci - (n + 1) / 2.0) * 0.09, 0.2), 0.8)
                    await asyncio.to_thread(_click_norm, hwnd, 0.5, pos)
                    line += f"（指令未生效，改坐标点击：{res.get('msg', '')[:30]}）"
                msg = (d.get("message") or "").strip()
                if msg and send_func:
                    try:
                        await send_func(msg[:500])
                    except Exception:
                        pass
                    _append_memory(f"[步{steps}] 发消息：{msg[:100]}")
            else:
                res = await asyncio.to_thread(_send_action, "input_continue", 0, 4.0)
                if dialogue:
                    line = f"[步{steps}] 推进 | {speaker}：{dialogue}"
                else:
                    line = f"[步{steps}] 推进 | script={script} line={state.get('line', -1)}（本行无台词）"
                if not res.get("ok"):
                    await asyncio.to_thread(_activate, hwnd)
                    await asyncio.to_thread(_click_norm, hwnd, *CLICK_ADVANCE)
                    line += f"（指令失败改点击：{res.get('msg', '')[:30]}）"
                else:
                    # input_continue 只对"正在等待输入"的行有效；开局（V1:0）和某些读档后的行
                    # waiting=False，模拟 Continue 会静默无效 → 剧情原地不动。
                    # 先等最多 3 秒（选项面板淡入需要时间），确实没动再直接推进。
                    moved = False
                    for _ in range(3):
                        await asyncio.sleep(1.0)
                        chk = await asyncio.to_thread(_read_state_json)
                        if chk is not None and _progress_key(chk) != _progress_key(state):
                            moved = True
                            break
                    if not moved:
                        res2 = await asyncio.to_thread(_send_action, "advance", 0, 4.0)
                        if res2.get("ok"):
                            log_fn("[玩EP] Continue 未生效，改用 SelectNextCommand 直接推进")

            log_fn(f"[玩EP] script={script} line={state.get('line', -1)} "
                   f"waiting={state.get('isWaitingForInput')} 视觉调用={vl_calls}")
            # 只记录真正有内容的行：有台词或有选项。无台词的行（切背景/立绘等）仅写日志。
            # 去重键用台词文本本身：插件读到的文本可能滞后一行，若按 line 去重会在新行号下重抄同一句。
            should_write = bool(dialogue) or bool(state_choices)
            if should_write and not state_choices and dialogue == last_dialogue:
                should_write = False
                log_fn("[玩EP] 文本与上一条记录相同，跳过重复写入")
            if should_write:
                _append_memory(line)
                hist.append(line)
                session_log.append(line)
                cp_lines.append(line)
            if dialogue:
                last_dialogue = dialogue

            # --- 索引触发：选项（事实性事件）/ 场景切换 / 兜底步数 ---
            script_now = (state.get("script") or "").strip()
            cp_reason = ""
            if state_choices:
                cp_reason = "choice"
            elif prev_script and script_now and script_now != prev_script:
                cp_reason = "scene"
            elif steps - cp_last_steps >= CHECKPOINT_FALLBACK_STEPS:
                cp_reason = "steps"
            if cp_reason and cp_lines and (steps - cp_last_steps) >= CHECKPOINT_MIN_GAP:
                try:
                    await _flush_checkpoint(cp_reason, state, cp_lines, session_no, steps,
                                            deepseek_url, model, deepseek_key, log_fn,
                                            node_verified=node_verified)
                    node_verified = None
                    cp_lines = []
                    cp_last_steps = steps
                    cp_last_node = _node_id(state)
                    index_line = _checkpoint_line(await asyncio.to_thread(_load_checkpoint))
                except Exception as e:
                    log_fn(f"[玩EP] 索引写入失败（不影响游玩）：{e}")
            if script_now:
                prev_script = script_now

            await asyncio.sleep(random.uniform(*STEP_PAUSE))
            new_state = await asyncio.to_thread(_read_state_json)
            if new_state is not None and _is_title_script(new_state.get("script") or "") \
                    and not _clean_text(new_state.get("dialogue")):
                log_fn(f"[玩EP] 检测到回到标题/菜单：script={new_state.get('script')}")
                menu_attempt = 0
                story_stuck = 0
                continue
            if _progress_key(new_state) == prev_key:
                story_stuck += 1
                log_fn(f"[玩EP] 剧情无变化计数 {story_stuck}/{STORY_STUCK_LIMIT}")
                if story_stuck >= STORY_STUCK_LIMIT:
                    stop_reason = f"剧情推进连续 {story_stuck} 次无变化，疑似卡住"
                    break
            else:
                story_stuck = 0

        if not stop_reason:
            stop_reason = "达到步数上限" if steps >= SESSION_MAX_STEPS else "达到时间上限"
        log_fn(f"[玩EP] 会话结束：{stop_reason}，共 {steps} 步，视觉调用 {vl_calls} 次")

        # --- 收尾：把剩余未归档的行压成最后一份索引（保证索引覆盖到最后一刻） ---
        if cp_lines:
            try:
                st_end = await asyncio.to_thread(_read_state_json)
                await _flush_checkpoint("session_end", st_end, cp_lines, session_no, steps,
                                        deepseek_url, model, deepseek_key, log_fn,
                                        node_verified=node_verified)
                cp_lines = []
            except Exception as e:
                log_fn(f"[玩EP] 收尾索引写入失败：{e}")

        summary = ""
        if session_log:
            summary = await asyncio.to_thread(_summarize, deepseek_url, model, deepseek_key, session_log)
        _append_memory(f"【游玩总结 #{session_no}】{summary or '（本次总结生成失败）'}\n")
        node_end = _node_id(await asyncio.to_thread(_read_state_json))
        return True, f"{stop_reason}（{steps}步/视觉{vl_calls}次）", summary, steps, node_end
    except Exception as e:
        return False, str(e), "", 0, ""
    finally:
        PLAYING = False


async def play_session(send_func=None, deepseek_key="", deepseek_url="", model="",
                       ollama_base="", vl_model="", log_fn=print, resume=False):
    """玩一段；一段结束后由 AI 自己决定要不要接着玩，最多连玩 CONTINUE_MAX_ROUNDS 段。
    对外返回 (是否正常, 结束原因)，与原接口保持一致。"""
    t0 = time.time()
    round_no = 1
    total_steps = 0
    last_summary = ""
    ok, info, summary, steps, node = (True, "", "", 0, "")
    while True:
        ok, info, summary, steps, node = await _play_once(
            send_func=send_func, deepseek_key=deepseek_key, deepseek_url=deepseek_url,
            model=model, ollama_base=ollama_base, vl_model=vl_model, log_fn=log_fn,
            resume=resume, round_no=round_no)
        total_steps += steps
        if summary:
            last_summary = summary
        if not ok:
            break
        if not CONTINUE_ENABLED:
            break
        if steps <= 0 and not summary:
            # 一段里什么都没玩到（例如窗口没起来），再问也没意义
            break
        used = (time.time() - t0) / 60.0
        keep, why = await asyncio.to_thread(
            _decide_continue, deepseek_url, model, deepseek_key,
            summary, steps, node, round_no, used)
        if not keep:
            log_fn(f"[玩EP] 决定停下（第 {round_no} 段后）：{why or '没有更该继续的理由'}")
            break
        round_no += 1
        # 接着玩的这一段不读档：游戏还在原位，读档反而会回退到收尾存档的那一步
        resume = False
        log_fn(f"[玩EP] 决定接着玩第 {round_no} 段：{why}")
        if send_func:
            try:
                await send_func(f"还没到该停的地方，接着玩一段。（{why}）")
            except Exception:
                pass
    if send_func and total_steps > 0:
        try:
            await send_func(f"这次连玩了 {round_no} 段、{total_steps} 步，到这儿了。{last_summary[:300]}")
        except Exception:
            pass
    return ok, info
