# -*- coding: utf-8 -*-
"""botcore.config —— 环境加载 / 代理引导 / 全局常量配置。

自 coc_pc_napcat.py 机械搬移（B1 批），内容保持逐字节一致，仅两处例外：
1) _load_dotenv 中的 __file__ 相对路径改为 paths.PROJECT_ROOT（包化必须）；
2) 顶部集中 import。

注意：本模块必须在任何联网 import 之前被导入（.env 与代理环境变量的
注入顺序依赖这里），coc_pc_napcat.py 已保证这一点。
"""
import os
import datetime

from .paths import PROJECT_ROOT

__all__ = [
    # 时区 / 日志
    "BJ_TZ", "LOG_FILE", "LOG_MAX_BYTES",
    # 安全防护层
    "WHITELIST_QQS", "DEVELOPER_QQ", "ALLOWED_POST_TYPES", "ALLOWED_MESSAGE_TYPES",
    "BLOCKED_LOG_DIR", "BLOCKED_LOG_PATH",
    # 配置区
    "WS_HOST", "WS_PORT", "DEEPSEEK_KEY", "DEEPSEEK_URL", "MODEL", "MODEL_THINK",
    "BACKUP_APIS", "LOCAL_LLM_ENABLED", "LOCAL_LLM_URL", "LOCAL_LLM_MODEL",
    "LOCAL_LLM_TIMEOUT", "LOCAL_LLM_MAX_TOKENS", "LOCAL_LLM_MAX_CHARS",
    "LOCAL_LLM_READONLY_TOOLS", "NET_PROBE_URL", "NET_PROBE_TIMEOUT",
    "NET_ONLINE_TTL", "TRIGGER_PREFIX",
    "TAVILY_API_KEY", "TAVILY_SEARCH_URL", "SEARCH_MAX_ROUND", "BOT_QQ",
]


# ===== 本地配置：项目目录下的 .env（不入库）；系统环境变量优先，不覆盖已有值 =====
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

# 代理：只在 .env 里显式写下 BOT_PROXY 时才启用（必须在任何联网 import 之前完成）。
# 不在代码里硬编码 7890，避免和启动脚本「清空代理环境变量」的操作互相打架。
_BOT_PROXY = os.environ.get("BOT_PROXY", "").strip()
if _BOT_PROXY:
    os.environ.setdefault("HTTPS_PROXY", _BOT_PROXY)
    os.environ.setdefault("HTTP_PROXY", _BOT_PROXY)
    os.environ.setdefault("https_proxy", _BOT_PROXY)
    os.environ.setdefault("http_proxy", _BOT_PROXY)
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# 北京时间（UTC+8）时区
BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))

# =====================【日志文件】=====================
LOG_FILE = "bot.log"
LOG_MAX_BYTES = 5 * 1024 * 1024          # 单文件上限，超过后轮转为 bot.log.1

# =====================【安全防护层】=====================
# 需求1：最外层白名单——仅预设账号可触发任何消息处理流程
# 需求2：非核心对话事件（点赞/好友申请/验证等）一律丢弃
# 需求3：拦截记录写入独立异常日志，路径写死为绝对路径，与核心记忆库隔离
def _load_whitelist() -> set:
    """白名单从环境变量读取（.env 的 BOT_WHITELIST_QQ，支持逗号/分号/空格分隔）。
    为空集表示没有任何合法账号 → 安全闸门丢弃全部消息（fail-closed，绝不误放行）。"""
    raw = os.environ.get("BOT_WHITELIST_QQ", "")
    return {int(x) for x in raw.replace(";", ",").replace(" ", ",").split(",") if x.strip().isdigit()}

WHITELIST_QQS = _load_whitelist()  # 唯一合法账号（开发者）；其他账号消息一律终止处理
# 开发者账号：单开发者场景下取白名单首个；未配置时为 0（不匹配任何真实账号）
DEVELOPER_QQ = next(iter(WHITELIST_QQS), 0)
# 允许进入处理管线的 post_type / message_type
ALLOWED_POST_TYPES = {"message"}
ALLOWED_MESSAGE_TYPES = {"private", "group", "temp"}
# 异常日志：绝对路径，位于项目目录之外，防止清理脚本误删
BLOCKED_LOG_DIR = r"C:\Users\agent\BOT_Security"
BLOCKED_LOG_PATH = os.path.join(BLOCKED_LOG_DIR, "blocked.log")
os.makedirs(BLOCKED_LOG_DIR, exist_ok=True)

# =====================【配置区全部改成你自己的】=====================
# 云端部署时设置环境变量 WS_HOST=0.0.0.0 以接受外部连接
WS_HOST = os.environ.get("WS_HOST", "127.0.0.1")
WS_PORT = int(os.environ.get("WS_PORT", "8080"))  # 和 NapCat 反向 ws 端口对应
DEEPSEEK_KEY = os.environ.get("DEEPSEEK_KEY", "")
DEEPSEEK_URL = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"
# 思考模式（2026-11-19 实测 gov-20261119.1）：主对话链路（RP/QA/收尾轮）用 deepseek-reasoner，
# 思考在 reasoning_content 与 content 分离，tools 兼容（tool_calls 结构与 chat 一致）。
# 后台管线（tidy/verify/摘要/做梦/问候/游戏）仍用 MODEL——它们要么要严格 JSON，要么要散漫/短输出。
MODEL_THINK = "deepseek-reasoner"

# === 云端备用接口（OpenAI 兼容；按列表顺序依次尝试，全部失败才走本地） ===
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

# === 断网兜底：云端接口不可用时自动改用本地 Ollama（Qwen） ===
LOCAL_LLM_ENABLED = True                                   # 总开关
LOCAL_LLM_URL = "http://127.0.0.1:11434/v1/chat/completions"  # Ollama 的 OpenAI 兼容端点
LOCAL_LLM_MODEL = "qwen3-vl:4b"                            # 本地模型名（ollama list 里显示的名字）
LOCAL_LLM_TIMEOUT = 240                                    # 本地推理超时（4B 模型比云端慢）
LOCAL_LLM_MAX_TOKENS = 1024                                # 本地单次输出上限，防止跑飞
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

# === Tavily 网页搜索（联网搜索功能） ===
# 官网 https://tavily.com/ ，免费额度 1000 次/月
# 只从环境变量/.env 读取 TAVILY_API_KEY
TAVILY_API_KEY = os.environ.get("TAVILY_API_KEY", "")
TAVILY_SEARCH_URL = "https://api.tavily.com/search"
SEARCH_MAX_ROUND = 2        # 单轮对话最多搜索次数，防止扣费

BOT_QQ = 10001         # 机器人自身 QQ 号（用于识别历史消息里哪些是机器人自己发的）
