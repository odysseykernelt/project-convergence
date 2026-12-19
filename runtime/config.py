# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.config —— 环境加载 / 代理引导 / 全局常量配置。

本模块必须在任何联网 import 之前导入：.env 与代理环境变量的注入顺序依赖这里。
"""
import os
import datetime

from .paths import PROJECT_ROOT

__all__ = [
    # 时区 / 日志
    "BJ_TZ", "LOG_FILE", "LOG_MAX_BYTES", "DATA_ROOT",
    # 安全防护层
    "WHITELIST_QQS", "DEVELOPER_QQ", "ALLOWED_POST_TYPES", "ALLOWED_MESSAGE_TYPES",
    "BLOCKED_LOG_DIR", "BLOCKED_LOG_PATH",
    # 配置区
    "WS_HOST", "WS_PORT", "DEEPSEEK_KEY", "DEEPSEEK_KEYS", "DEEPSEEK_URL", "MODEL", "MODEL_THINK",
    "GEMINI_KEYS", "GEMINI_URL", "GEMINI_MODEL",
    "BACKUP_APIS", "LOCAL_LLM_ENABLED", "LOCAL_LLM_URL", "LOCAL_LLM_MODEL",
    "LOCAL_LLM_TIMEOUT", "LOCAL_LLM_MAX_TOKENS", "LOCAL_LLM_MAX_CHARS",
    "LOCAL_LLM_READONLY_TOOLS", "NET_PROBE_URL", "NET_PROBE_TIMEOUT",
    "NET_ONLINE_TTL", "TRIGGER_PREFIX",
    "TAVILY_API_KEY", "TAVILY_SEARCH_URL", "SEARCH_MAX_ROUND", "BOT_QQ",
    # 视觉模型 / NapCat 路径（runtime/vision.py 使用）
    "VL_PROVIDER", "OLLAMA_BASE", "VL_MODEL", "VL_TIMEOUT", "VL_NUM_CTX", "VL_RETRY",
    "VL_MAX_LONG_EDGE", "VL_JPEG_QUALITY", "VL_MAX_B64_BYTES", "VL_DOWNLOAD_RETRY",
    "VL_MAX_DOWNLOAD_BYTES", "VL_TOTAL_BUDGET", "VL_PROMPT", "VL_SCHEMA_SYSTEM",
    "IMG_HEADERS", "VL_API_KEY", "VL_API_URL", "NAPCAT_DIR",
    "TTS_TEMP_DIR", "SEARCH_HISTORY_FILE",
    # 私人空间 / 时间胶囊（runtime/space.py 使用）
    "SPACE_DIR", "SPACE_WINDOW_FILE", "SPACE_PAPER_FILE", "SPACE_DOOR_FILE",
    "CAPSULE_CARD_FILE", "SPACE_ARTS_DIR", "SPACE_ARTS_INDEX", "SPACE_TMP_DIR",
    "SPACE_LINE_MAX_CHARS", "SPACE_PROMPT_TAIL", "SPACE_FILE_MAX_BYTES",
    "SPACE_ART_SIZE", "SPACE_ART_MAX_COUNT", "SPACE_ART_MAX_BYTES",
    "SPACE_RENDER_TIMEOUT", "SPACE_SKETCH_MAX_CHARS", "SPACE_DOOR_MIN_DWELL",
    "SPACE_AUTO_CLOSE_IDLE", "SPACE_AUTO_CLOSE_NIGHT", "SPACE_RENDER_SCRIPT",
    "SPACE_P5_JS", "SPACE_P5_URLS",
    # 房间心跳主动说话配额（runtime/probe.py 使用）
    "SPACE_MSG_DAILY_MAX", "SPACE_MSG_MIN_GAP", "SPACE_MSG_QUIET_START",
    "SPACE_MSG_QUIET_END", "SPACE_HEARTBEAT_STATE",
    # 文字游戏（runtime/text_game.py 使用）
    "GAME_PROFILE_ENABLED", "GAME_PROFILE_ACTIVE_DAYS",
    "GAME_LEDGER_FILE", "GAME_CHECKPOINT_CATALOG",
    "GAME_SCRIPT_FILE", "GAME_SCRIPT_MAX_CHARS", "GAME_SESSION_MAX_TURNS",
    # 待机做梦（runtime/probe.py 使用）
    "DREAM_ENABLED", "DREAM_FILE", "DREAM_NIGHT_START", "DREAM_NIGHT_END",
    "DREAM_IDLE_MIN_GAP", "DREAM_MIN_INTERVAL", "DREAM_MAX_INTERVAL", "DREAM_TICK",
    # 记忆数据目录（coc 与 diary/integrity 共用）
    "AGENT_MEMORY_DIR",
    # 来源撤销记录（tiered 的 revoke_source/read_revoke_log 与 ops 的 _revoke_state_fragment 共用）
    "REVOKE_LOG_FILE",
    # QA 记忆摘要参数（tiered.py 使用，coc 经 import * 导入）
    "QA_SUMMARY_TRIGGER", "QA_LEGACY_ROLLING_ENABLED", "QA_SUMMARY_KEEP",
    # 记忆准入 strict 模式的默认值（默认关）；约束配置 constraints.jsonl 里的同名 slider 优先
    "MEMORY_CANDIDATE_MODE",
]


# ---------- 本地配置：项目目录下的 .env（不入库），系统环境变量优先，不覆盖已有值 ----------
def _load_dotenv() -> None:
    path = os.path.join(PROJECT_ROOT, ".env")
    try:
        if not os.path.exists(path):
            return
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                if k:
                    os.environ.setdefault(k, v)
    except Exception:
        pass

_load_dotenv()

# 数据根目录：记忆、状态、日志、缓存全部落在这里。默认 = 代码目录；
# 部署时可用环境变量或 .env 的 AGENT_DATA_DIR 指到别处——代码目录保持只读，备份/迁移只动这一个目录。
DATA_ROOT = (os.environ.get("AGENT_DATA_DIR") or "").strip() or PROJECT_ROOT
os.makedirs(DATA_ROOT, exist_ok=True)

# 记忆准入 strict 模式：本模块属性只是 import 时的默认值快照，不随约束配置变化；
# 运行时统一经 runtime/tuning.py 的 get() 读取，约束配置（constraints.jsonl）里同名
# 滑杆值优先于本默认值，禁止直接拿它当开关读。空/0/false/off = 关，
# 1/true/on = 开；写入非法值时按关处理，避免环境变量拼写错误锁死记忆写入。
_TL_FLAG = (os.environ.get("MEMORY_CANDIDATE_MODE") or "").strip().lower()
MEMORY_CANDIDATE_MODE = 1 if _TL_FLAG in ("1", "true", "yes", "on") else 0

# 代理：只在 .env 里显式写下 AGENT_PROXY 时才启用（必须在任何联网 import 之前完成）。
# 不在代码里硬编码 7890，避免与启动脚本清空代理环境变量的操作冲突。
_AGENT_PROXY = os.environ.get("AGENT_PROXY", "").strip()
if _AGENT_PROXY:
    os.environ.setdefault("HTTPS_PROXY", _AGENT_PROXY)
    os.environ.setdefault("HTTP_PROXY", _AGENT_PROXY)
    os.environ.setdefault("https_proxy", _AGENT_PROXY)
    os.environ.setdefault("http_proxy", _AGENT_PROXY)
    # 回环地址豁免代理：否则本地 Ollama（视觉识别/离线回退）请求也会被送进代理
    os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
    os.environ.setdefault("no_proxy", "127.0.0.1,localhost")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# 北京时间（UTC+8）时区
BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))

# ---------- 日志文件 ----------
LOG_FILE = os.path.join(DATA_ROOT, "bot.log")   # 运行日志落在数据根目录
LOG_MAX_BYTES = 5 * 1024 * 1024          # 单文件上限，超过后轮转为 bot.log.1

# ---------- 安全防护层 ----------
# 最外层白名单：仅预设账号可触发任何消息处理流程
# 非核心对话事件（点赞/好友申请/验证等）一律丢弃
# 拦截记录写入独立异常日志，路径固定为绝对路径，与核心记忆库隔离
def _load_whitelist() -> set:
    """白名单从环境变量读取（.env 的 AGENT_WHITELIST_QQ，支持逗号/分号/空格分隔）。
    为空集表示没有合法账号，此时丢弃全部消息（fail-closed，不放行任何来源）。"""
    raw = os.environ.get("AGENT_WHITELIST_QQ", "")
    return {int(x) for x in raw.replace(";", ",").replace(" ", ",").split(",") if x.strip().isdigit()}

WHITELIST_QQS = _load_whitelist()  # 唯一合法账号（部署者）；其他账号消息一律终止处理
# 部署者账号：单部署者场景下取白名单首个；未配置时为 0（不匹配任何真实账号）
DEVELOPER_QQ = next(iter(WHITELIST_QQS), 0)
# 允许进入处理管线的 post_type / message_type
ALLOWED_POST_TYPES = {"message"}
ALLOWED_MESSAGE_TYPES = {"private", "group", "temp"}
# 异常日志：绝对路径，位于项目目录之外，防止清理脚本误删
BLOCKED_LOG_DIR = os.path.join(os.path.expanduser("~"), "AGENT_Security")
BLOCKED_LOG_PATH = os.path.join(BLOCKED_LOG_DIR, "blocked.log")
os.makedirs(BLOCKED_LOG_DIR, exist_ok=True)  # 导入期副作用：创建安全拦截日志目录，幂等

# ---------- 配置区 ----------
# 云端部署时设置环境变量 WS_HOST=0.0.0.0 以接受外部连接
WS_HOST = os.environ.get("WS_HOST", "127.0.0.1")
WS_PORT = int(os.environ.get("WS_PORT", "8080"))  # 和 NapCat 反向 ws 端口对应


def _parse_keys(raw: str) -> list:
    """把逗号/分号分隔的多个 key 解析成列表；调用方在额度用尽时按顺序换下一个。"""
    return [k.strip() for k in (raw or "").replace(";", ",").split(",") if k.strip()]

DEEPSEEK_KEY = os.environ.get("DEEPSEEK_KEY", "")
DEEPSEEK_KEYS = _parse_keys(DEEPSEEK_KEY)      # 多 key 用英文逗号分隔；额度用光自动顺承下一个
DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"
# 思考模式：主对话链路（RP/QA/收尾轮）用 deepseek-reasoner，
# 思考内容在 reasoning_content 与 content 分离，tools 兼容（tool_calls 结构与 chat 一致）。
# 后台管线（tidy/verify/摘要/做梦/问候/游戏）仍用 MODEL——它们要么要严格 JSON，要么要散漫/短输出。
MODEL_THINK = "deepseek-reasoner"

# ---------- Gemini（Google 官方 OpenAI 兼容端点，主链优先级在 DeepSeek 之前） ----------
# 文档：https://ai.google.dev/gemini-api/docs/openai ；key 在 https://aistudio.google.com/apikey 申请。
# 多个 key 用英文逗号分隔（GEMINI_API_KEYS=k1,k2,...），额度用光自动顺承下一个，全链耗尽才落 DeepSeek。
# 注意：该域名国内直连不通，需在 .env 配 AGENT_PROXY 后才可用；未填 key 时主链自动跳过 Gemini。
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")   # 官方文档当前示例模型
GEMINI_KEYS = _parse_keys(os.environ.get("GEMINI_API_KEYS", ""))

# ---------- 云端备用接口（OpenAI 兼容；按列表顺序依次尝试，全部失败才走本地） ----------
# 每项需要 url/key/model；temperature 为 None 表示沿用请求里的值
# extra：附加到请求体的字段；min_max_tokens：调用方给的 max_tokens 低于此值时抬到该值
BACKUP_APIS = [
    {
        "name": "GLM",
        "url": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        "key": os.environ.get("GLM_API_KEY", ""),
        "model": "glm-5.3",
        "temperature": None,
        "extra": {"reasoning_effort": "low"},              # 该模型始终思考，low 才不拖慢短回复
        "min_max_tokens": 300,
        "timeout": 60,
    },
    {
        "name": "Kimi",
        "url": "https://api.moonshot.cn/v1/chat/completions",
        "key": os.environ.get("KIMI_API_KEY", ""),
        "model": "kimi-k3",                                # 该账号仅开放 kimi-k3 / kimi-k3.1-pro
        "temperature": 1.0,                                # 月之暗面 K3 系列只接受 temperature=1
        "min_max_tokens": 700,                             # 思考占 400+ token，太小的上限会返回空
        "timeout": 60,
    },
]

# ---------- 离线回退：云端接口不可用时自动改用本地 Ollama（Qwen） ----------
LOCAL_LLM_ENABLED = True                                   # 总开关
LOCAL_LLM_URL = "http://127.0.0.1:11434/v1/chat/completions"  # Ollama 的 OpenAI 兼容端点
LOCAL_LLM_MODEL = "qwen3-vl:4b"                            # 本地模型名（ollama list 里显示的名字）
LOCAL_LLM_TIMEOUT = 240                                    # 本地推理超时（4B 模型比云端慢）
LOCAL_LLM_MAX_TOKENS = 1024                                # 本地单次输出上限，防止输出失控
LOCAL_LLM_MAX_CHARS = 6000                                 # 送进本地模型的上下文字符上限（超出裁掉较早的消息）
# 走本地模型时只开放这些「只读」工具：不改文件、不画画、不开门、不搜索
LOCAL_LLM_READONLY_TOOLS = (
    "read_dream", "read_game_memory", "read_game_checkpoint", "list_game_checkpoints",
    "source_ledger_stats", "read_importante", "read_note_entries", "read_importante_entries",
    "read_notes", "read_notes_full", "read_importante_full", "list_arts", "view_art",
    "recall_memory", "recall_sessions", "read_changelog", "ops",
)
NET_PROBE_URL = "https://api.deepseek.com"                 # 连通性探测地址
NET_PROBE_TIMEOUT = 5                                      # 探测超时（秒）
NET_ONLINE_TTL = 300                                       # 「云端可用」状态的缓存时长（秒）
TRIGGER_PREFIX = ""     # 不需要前缀：直接群里 @机器人 就触发；如需指令前缀填 "!pc "

# ---------- Tavily 网页搜索（联网搜索功能） ----------
# 官网 https://tavily.com/ ，免费额度 1000 次/月
# 只从环境变量/.env 读取 TAVILY_API_KEY
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "")
TAVILY_SEARCH_URL = "https://api.tavily.com/search"
SEARCH_MAX_ROUND = 2        # 单轮对话最多搜索次数，防止扣费

BOT_QQ = int(os.environ.get("AGENT_BOT_QQ") or 0)   # 机器人自身 QQ 号（.env 的 AGENT_BOT_QQ；识别历史消息里机器人自己发的；0=未配置）
FRIEND_GREET_USER = int(os.environ.get("AGENT_FRIEND_GREET_QQ") or 0)   # 加好友后发送问候的对象（.env 的 AGENT_FRIEND_GREET_QQ；0=停用该功能）

# ---------- 视觉模型配置（图片识别） ----------
# 默认使用本地 Ollama 视觉模型（离线、免费）。DeepSeek-chat 不支持图片，故图片走这里。
VL_PROVIDER = "ollama"                    # "ollama"=本地Ollama；"openai"=云端OpenAI兼容接口
OLLAMA_BASE = "http://127.0.0.1:11434"    # 本地Ollama服务地址
VL_MODEL = "qwen3-vl:4b"                 # 视觉模型名（本地Ollama模型）
VL_TIMEOUT = 120                          # 单张图片识别超时（秒）
VL_NUM_CTX = 8192                         # 上下文长度：默认 4096 会被思考链占满导致 content 为空
VL_RETRY = 2                              # 识别失败（空返回/异常）时的重试次数
# 阶段一：图像预处理参数（EXIF纠偏 / 去alpha / 缩放 / 压JPEG / 体积硬限）
VL_MAX_LONG_EDGE = 1024                   # 长边缩放上限（按显存可调 768）
VL_JPEG_QUALITY = 85                      # JPEG 初始质量
VL_MAX_B64_BYTES = 2 * 1024 * 1024       # base64 后体积上限 2MB，防止请求体超限
VL_DOWNLOAD_RETRY = 2                     # 图片下载重试次数
VL_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 原图体积上限20MB，超限直接放弃，防止内存被撑爆
VL_TOTAL_BUDGET = 180                     # 单张图从下载到识别的总耗时预算（秒），超预算即放弃
# 阶段二：VLM 收敛提示词（作为 user 消息，默认值）
VL_PROMPT = "只提取图像主体内容，忽略聊天界面边框、顶部状态栏、时间、电量、输入框、按钮等 UI 元素，按系统要求输出规定格式。"
# 阶段二：强约束系统提示词（只输出结构化 JSON）
VL_SCHEMA_SYSTEM = (
    "你是图像信息提取工具。必须严格遵守：\n"
    "1) 只提取图像主体内容，忽略聊天界面边框、顶部状态栏、时间、电量、输入框、按钮等 UI 元素；\n"
    "2) 全程使用简体中文；\n"
    "3) 只输出一个 JSON 对象，不要任何解释、开场白、Markdown 代码块或多余文字；\n"
    "4) JSON 字段固定为：{\"type\":\"screenshot|photo|meme|other\",\"subject\":\"主体的客观描述\",\"action\":\"画面中的动作或状态\",\"text_in_image\":\"图内可见文字，无则填空字符串\"}；\n"
    "5) 不要评论、推测、感想或提问。"
)
# 下载QQ图片CDN时模拟浏览器，避免被拒
IMG_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"),
    "Referer": "https://im.qq.com/",
}
# 云端备用（VL_PROVIDER="openai" 时生效）
VL_API_KEY = os.environ.get("VL_API_KEY", "")   # 视觉模型API Key（如智谱、OpenAI等）
VL_API_URL = os.environ.get("VL_API_URL", "")   # 视觉模型API地址（OpenAI兼容格式）

# NapCat 目录（按 paths.py 约定锚定 PROJECT_ROOT，值不变）
NAPCAT_DIR = os.path.join(PROJECT_ROOT, "NapCat")

# TTS 缓存目录（数据文件一律锚 DATA_ROOT）
TTS_TEMP_DIR = os.path.join(DATA_ROOT, "tts_cache")
# 搜索记录文件（webfetch.py 使用）
SEARCH_HISTORY_FILE = os.path.join(DATA_ROOT, "search_history.jsonl")
AGENT_MEMORY_DIR = os.path.join(DATA_ROOT, "agent_memory")  # 记忆数据目录
# 来源撤销记录（revoke_source/read_revoke_log 与 ops 的 _revoke_state_fragment 共用；放在公共 config 中避免两处定义不一致；值不变）
REVOKE_LOG_FILE = os.path.join(AGENT_MEMORY_DIR, "revoke_log.jsonl")

# QA 记忆摘要参数（tiered.py 的 maybe_summarize/summarize 直接引用这三个常量，
# 放在公共 config 供 tiered 显式 import、coc 经 import * 导入；值不变）
QA_SUMMARY_TRIGGER = 120  # 记忆条数超过该值，就把较旧的部分压缩成摘要
QA_LEGACY_ROLLING_ENABLED = False  # rolling 日行改由 tidy 顺带产出，独立摘要器默认停用（保留为回退开关）
QA_SUMMARY_KEEP = 60      # 压缩后保留的最近条数（30轮）

# ---------- 私人空间（窗 / 纸 / 门 / 画；runtime/space.py 使用） ----------
# 窗=外部新事的追加记录（只记部署者）；纸=当下的想法（追加）；门=开关状态；画=p5.js 静态画作
SPACE_DIR = os.path.join(DATA_ROOT, "agent_space")
SPACE_WINDOW_FILE = os.path.join(SPACE_DIR, "window.jsonl")
SPACE_PAPER_FILE = os.path.join(SPACE_DIR, "paper.jsonl")
SPACE_DOOR_FILE = os.path.join(SPACE_DIR, "door.json")
CAPSULE_CARD_FILE = os.path.join(SPACE_DIR, "capsule_card.json")   # 时间胶囊的日期卡（只含状态，不含内容/路径/钥匙）
SPACE_ARTS_DIR = os.path.join(SPACE_DIR, "arts")
SPACE_ARTS_INDEX = os.path.join(SPACE_ARTS_DIR, "index.json")
SPACE_TMP_DIR = os.path.join(SPACE_DIR, "tmp")
SPACE_LINE_MAX_CHARS = 200                # 窗/纸单条上限
SPACE_PROMPT_TAIL = 8                     # 注入提示词时只取最近 N 条
SPACE_FILE_MAX_BYTES = 1024 * 1024        # 单个 jsonl 超过 1MB 轮转一次
SPACE_ART_SIZE = 512                      # 画布默认边长
SPACE_ART_MAX_COUNT = 200                 # 画作最多保留张数，超出删最旧的
SPACE_ART_MAX_BYTES = 2 * 1024 * 1024     # 单张 png 体积上限
SPACE_RENDER_TIMEOUT = 15                 # 单次渲染墙钟上限（秒）
SPACE_SKETCH_MAX_CHARS = 4000             # 草图代码长度上限
SPACE_DOOR_MIN_DWELL = 30                 # 门两次切换的最小间隔（秒），防抖动
SPACE_AUTO_CLOSE_IDLE = 3 * 3600          # 部署者静默 3 小时自动关门
SPACE_AUTO_CLOSE_NIGHT = (1, 6)           # 凌晨 1:00-6:00 自动关门
SPACE_RENDER_SCRIPT = os.path.join(PROJECT_ROOT, "space_render.py")
SPACE_P5_JS = os.path.join(PROJECT_ROOT, "vendor", "p5.min.js")
# p5.js 下载源：本机网络对 jsdelivr 可能不通，按顺序尝试国内可达的镜像
SPACE_P5_URLS = (
    "https://cdn.bootcdn.net/ajax/libs/p5.js/1.9.4/p5.min.js",
    "https://registry.npmmirror.com/p5/1.9.4/files/lib/p5.min.js",
    "https://unpkg.com/p5@1.9.4/lib/p5.min.js",
    "https://cdn.jsdelivr.net/npm/p5@1.9.4/lib/p5.min.js",
)

# ---------- 房间心跳主动说话配额（runtime/probe.py 使用） ----------
# 主动说话配额：每天最多 2 次、两次至少隔 2 小时、23:30-08:30 不说话
SPACE_MSG_DAILY_MAX = 2
SPACE_MSG_MIN_GAP = 7200
SPACE_MSG_QUIET_START = (23, 30)
SPACE_MSG_QUIET_END = (8, 30)
SPACE_HEARTBEAT_STATE = os.path.join(SPACE_DIR, "heartbeat.json")

# ---------- 文字游戏（runtime/text_game.py 使用） ----------
GAME_PROFILE_ENABLED = True        # 总开关：False = 不注入档案卡、停止归档同步
GAME_PROFILE_ACTIVE_DAYS = 3       # 游玩后 N 天内档案卡才注入（第 N 天一过自动摘下）
GAME_LEDGER_FILE = os.path.join(AGENT_MEMORY_DIR, "game_ledger.jsonl")
GAME_CHECKPOINT_CATALOG = os.path.join(AGENT_MEMORY_DIR, "game_checkpoint_catalog.json")
# 剧本文件：部署者填入自己的文字游戏文本；相对路径按项目根目录解析
GAME_SCRIPT_FILE = (os.environ.get("GAME_SCRIPT_FILE") or "").strip() \
    or os.path.join(DATA_ROOT, "game_script.txt")
if not os.path.isabs(GAME_SCRIPT_FILE):
    GAME_SCRIPT_FILE = os.path.join(PROJECT_ROOT, GAME_SCRIPT_FILE)
GAME_SCRIPT_MAX_CHARS = 20000      # 单场游玩注入的剧本上限
GAME_SESSION_MAX_TURNS = 8         # 单场游玩的幕数上限（等于模型调用次数上限）

# ---------- 待机做梦（runtime/probe.py 使用） ----------
DREAM_ENABLED = True                       # 总开关
DREAM_FILE = os.path.join(DATA_ROOT, "dream1.txt")
DREAM_NIGHT_START = 23                     # 深夜时段起始小时（含），北京时间
DREAM_NIGHT_END = 7                        # 深夜时段结束小时（不含），北京时间
DREAM_IDLE_MIN_GAP = 1800                  # 用户离开 ≥30 分钟才进入待机做梦
DREAM_MIN_INTERVAL = 1200                  # 两段梦之间随机间隔下限（秒）
DREAM_MAX_INTERVAL = 2400                  # 间隔上限（秒）
DREAM_TICK = 60                            # 判定轮询间隔（秒）
