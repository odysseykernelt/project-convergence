# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""人格层（可开关）
====================
凡是“这个 Agent 是谁、用户是谁、用哪套说法”的内容都不写死在代码里，而是放在一个人格目录：

    <数据根目录>/personas/<人格名>/persona.json   身份、称呼、话题词表、已确认的常识

选择人格：环境变量 ``PERSONA``（人格名，缺省 ``default``），或 ``PERSONA_DIR``（直接指定目录）。
代码里的字符串只写占位符（例如 ``"你是{{AGENT_NAME}}"``）。占位符在三个出口统一填上，
所以模块内部传的都是模板原文，出口以外才是成品：

  - 发给模型的请求：llm.llm_post
  - 发给用户的消息：onebot._send_checked
  - 日志：logging_sec.log_msg

需要把词表当 Python 值用的地方（话题目录、识别正则）直接用本模块的 ``PERSONA``。

前端编辑接点
------------
配置的列出、读取、校验、保存、切换都收在本模块，不依赖任何传输层：

    list_personas()                  列出人格
    describe(name)                   读一份配置：生效值 = 文件里写的 + 缺省值补齐
    validate(data)                   校验，返回逐条错误说明（空列表 = 通过）
    save(name, data, activate=None)  保存；保存的正是当前人格时立即生效
    activate(name)                   运行中切换人格，不用重启
    on_change(callback)              登记切换通知：换人格后，持有词表快照的模块在这里重新取值
    handle_request(params)            给 HTTP 等传输层用的入口：请求 dict → (状态码, 响应 dict, reason)

参考运行时把它接在 8081 命令接口上（POST /persona，鉴权与其余命令相同），见 coc_pc_napcat.py。
切换只换配置层，不改写数据目录里已有的内容：数据是哪个 Agent 的，由数据目录自己决定。
"""
import copy
import json
import os
import re
import threading

from .config import DATA_ROOT

DEFAULT_PERSONA = "default"
PERSONAS_ROOT = os.path.join(DATA_ROOT, "personas")   # 人格目录的根：每个子目录放一份 persona.json
PERSONA_FILENAME = "persona.json"

# 缺省值都是中性占位；persona.json 缺哪个字段就用这里的补哪个
# 缺省话题词表与内核冷启动种子（core/lexicon.py 的 SEED_BLOCKS）同名，换人格时在 persona.json 的 topics 里整套替换
_DEFAULT_TOPICS = [
    # (短码, 长名, 机械归类种子词)
    ("人际", "认识的人与称呼", ("名字", "头像", "外貌", "称呼")),
    ("规矩", "约定与边界", ("不许", "不准", "禁止", "约定", "守则", "规矩")),
    ("作息", "身体与作息", ("睡觉", "熬夜", "吃饭", "吃药", "体检", "疼", "累")),
    ("项目", "项目与代码", ("代码", "程序", "脚本", "bug", "编译", "部署", "仓库")),
    ("分歧", "分歧与和解", ("吵架", "生气", "道歉", "和好", "冷战", "误会")),
    ("玩笑", "玩笑与逗趣", ("哈哈", "笑死", "逗", "整活", "玩梗")),
    ("暖心", "暖心的话", ("抱抱", "喜欢", "在意", "想你", "心疼")),
    ("判断", "自己的判断", ("我觉得", "我认为", "我的判断", "结论")),
]

_DEFAULTS = {
    "agent_name": "Agent",
    "agent_brief": "一个运行在数字世界中的存在",
    "owner_name": "Owner",
    "owner_handle": "",   # 可选：部署者在聊天平台的昵称（按昵称认人用）；留空则只按白名单账号认人
    "owner_pronoun": "TA",
    "notebook_name": "笔记",
    "notebook_aliases": ["笔记本", "笔记簿"],
    "known_facts": [],     # 已确认的常识，一条一个字符串；留空则认人段只有一句身份声明
    "people_topic": "人际",   # topics 里记“人”的那一类短码
    # 核心认知文件为空时的缺省：身份一句、口吻一句、守则几条（L3_core.json 有内容后以文件为准）
    "core_tone": "理性",
    "core_rules": ["只把确认过的事当事实", "拿不准就明说拿不准", "不替用户做决定"],
    "topics": [{"code": c, "long": l, "hints": list(h)} for c, l, h in _DEFAULT_TOPICS],
    # 问候/戳一戳的口吻：发给模型的“态度”行，以及模型不可用时的兜底话术
    "attitude_to_owner": "对方是把你部署起来的人；平常心对待，不讨好也不疏远",
    "attitude_to_others": "礼貌、简洁、不迎合",
    "greeting_fallback": "……上线了。有什么要说的？",
    "friend_greeting_fallback": ["……加了我？行，有事说事。", "……还在？"],
    "poke_replies_owner": [
        "戳什么？有话直说。",
        "知道了，你在。",
        "嗯。",
    ],
    "poke_replies_others": [
        "戳什么戳。",
        "有事说事。",
        "……",
    ],
}

_CN_NUM = "零一二三四五六七八九十"

# 字段上限：防前端把超长文本塞进提示词。字符串字段 → 字长上限；字符串数组字段 → (最多几条, 单条字长上限)
_STR_FIELDS = {
    "agent_name": 64, "agent_brief": 500, "owner_name": 64, "owner_handle": 64,
    "owner_pronoun": 16, "notebook_name": 32, "people_topic": 16,
    "core_tone": 500, "attitude_to_owner": 1000, "attitude_to_others": 1000,
    "greeting_fallback": 500,
}
_LIST_FIELDS = {
    "notebook_aliases": (16, 32), "known_facts": (100, 500), "core_rules": (50, 300),
    "friend_greeting_fallback": (20, 500), "poke_replies_owner": (50, 300),
    "poke_replies_others": (50, 300),
}
_REQUIRED = ("agent_name", "notebook_name", "greeting_fallback")
MAX_TOPICS = 32
MAX_TOPIC_CHARS = 16
MAX_HINTS = 64
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,31}")


class PersonaError(ValueError):
    """人格配置的读写被拒绝（名字不合法、请求格式不对、校验不通过）。errors 是逐条错误说明。"""

    def __init__(self, message, errors=None):
        super().__init__(message)
        self.errors = list(errors or [])


class PersonaNotFound(PersonaError):
    """指定的人格不存在（没有对应的 persona.json）。"""


# =====================【生效配置】=====================
def _typed(key: str, value) -> bool:
    """字段类型对不对（只看类型，长度另算）。"""
    if key == "topics":
        return (isinstance(value, list) and bool(value) and all(
            isinstance(t, dict) and isinstance(t.get("code"), str) and isinstance(t.get("long"), str)
            and isinstance(t.get("hints", []), list) and all(isinstance(h, str) for h in t.get("hints", []))
            for t in value))
    if key in _LIST_FIELDS:
        return isinstance(value, list) and all(isinstance(x, str) for x in value)
    return isinstance(value, str)


def _build(stored: dict) -> dict:
    """生效配置 = 文件里写的 + 缺省值补齐。类型不对的字段退回缺省值，坏配置不会让运行时起不来。"""
    p = {k: (stored[k] if _typed(k, stored.get(k)) else copy.deepcopy(d)) for k, d in _DEFAULTS.items()}
    if p["people_topic"] not in [t["code"] for t in p["topics"]]:
        p["people_topic"] = ""   # 词表里没有“人”这一类：有关人的条目按普通条目处理
    return p


def _facts_block(p: dict = None) -> str:
    """认人段的既定事实块；known_facts 为空时返回空串（认人段退化为纯身份声明）。"""
    p = PERSONA if p is None else p
    facts = [x.strip() for x in p["known_facts"] if x.strip()]
    if not facts:
        return ""
    return (
        "【关于%s的既定事实】\n"
        "以下是已经确认过的事实，直接当作你已知的常识，不需要 %s 反复解释或确认。\n"
        % (p["owner_name"], p["owner_pronoun"])
        + "\n".join("%d. %s" % (i, x) for i, x in enumerate(facts, 1)) + "\n\n"
    )


def _topic_choice(n: int) -> str:
    return (_CN_NUM[n] if n < len(_CN_NUM) else str(n)) + "选一"


def _make_values(p: dict) -> dict:
    order = [t["code"] for t in p["topics"]]
    return {
        "AGENT_NAME": p["agent_name"],
        "AGENT_BRIEF": p["agent_brief"],
        "OWNER_NAME": p["owner_name"],
        "OWNER_HANDLE": p["owner_handle"],
        "OWNER_PRONOUN": p["owner_pronoun"],
        "NOTEBOOK_NAME": p["notebook_name"],
        "ATTITUDE_TO_OWNER": p["attitude_to_owner"],
        "ATTITUDE_TO_OTHERS": p["attitude_to_others"],
        "GREETING_FALLBACK": p["greeting_fallback"],
        "TOPIC_SLASH": "/".join(order),
        "TOPIC_SAMPLE": "/".join(order[:3]),
        "TOPIC_CHOICE": _topic_choice(len(order)),
        "TOPIC_COUNT_CN": _CN_NUM[len(order)] if len(order) < len(_CN_NUM) else str(len(order)),
        "KNOWN_FACTS": _facts_block(p),
    }


def _replace(target: dict, new: dict) -> None:
    """原地换内容：先覆盖再删多余的，中途不会出现“键不存在”的瞬间。"""
    target.update(new)
    for k in [k for k in target if k not in new]:
        del target[k]


def _apply(name: str, directory: str) -> dict:
    """把 directory 里的配置换成当前人格。PERSONA / _VALUES 原地更新，持有它们的模块不用重新导入。"""
    p = _build(_read_json(os.path.join(directory, PERSONA_FILENAME)))
    with _LOCK:
        global TOPIC_ORDER, TOPIC_LONG_TO_CODE, TOPIC_HINTS
        _replace(PERSONA, p)
        _replace(_VALUES, _make_values(p))
        TOPIC_ORDER = tuple(t["code"] for t in p["topics"])
        TOPIC_LONG_TO_CODE = {t["long"]: t["code"] for t in p["topics"]}
        TOPIC_HINTS = {t["code"]: tuple(t["hints"]) for t in p["topics"]}
        _ACTIVE["name"], _ACTIVE["dir"] = name, directory
        for callback in list(_LISTENERS):
            callback(p)
    return p


PERSONA = {}               # 生效配置
_VALUES = {}              # 占位符名 → 当前人格下的值
TOPIC_ORDER = ()           # 话题短码的固定顺序
TOPIC_LONG_TO_CODE = {}   # 话题长名 → 短码
TOPIC_HINTS = {}          # 短码 → 机械归类种子词
_ACTIVE = {"name": "", "dir": ""}   # 当前人格：名字 + 配置所在目录
_LISTENERS = []           # 切换通知：换人格后依次调用 callback(PERSONA)
_LOCK = threading.RLock()


def on_change(callback) -> None:
    """登记切换通知。凡是导入时从人格取过值的模块，在这里重新取一遍。"""
    if callback not in _LISTENERS:
        _LISTENERS.append(callback)


# =====================【渲染】=====================
# 双花括号 {{TOKEN}} 是代码里的写法；提示词模板经过 .format() 或 f-string 之后会变成单花括号 {TOKEN}，
# 所以两种都认，且只认 _VALUES 里登记过的名字（其它花括号内容原样保留）。
_TOKEN = re.compile(r"\{\{?([A-Z][A-Z0-9_]*)\}\}?")


def render(text):
    """把字符串里的占位符换成当前人格的值；不认识的占位符原样保留。"""
    if not isinstance(text, str) or "{" not in text:
        return text
    return _TOKEN.sub(lambda m: _VALUES.get(m.group(1), m.group(0)), text)


def render_obj(obj):
    """递归处理要发出去的 dict / list / str，其它类型原样返回。"""
    if isinstance(obj, str):
        return render(obj)
    if isinstance(obj, dict):
        return {k: render_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [render_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(render_obj(v) for v in obj)
    return obj


def notebook_pattern() -> str:
    """识别“笔记簿”各种叫法的正则片段（名字本身 + 别名），用于 guards 的声称识别。"""
    names = [PERSONA["notebook_name"]] + list(PERSONA["notebook_aliases"])
    seen, parts = set(), []
    for n in names:
        if n and n not in seen:
            seen.add(n)
            parts.append(re.escape(n))
    return "|".join(parts) or "笔记"


# =====================【文件读写】=====================
def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: str, data: dict) -> None:
    """先写临时文件再换名，读的一方不会读到写了一半的配置。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def persona_file(name: str) -> str:
    """某个人格的配置文件路径。当前人格可能来自 PERSONA_DIR，以实际读取的目录为准。"""
    directory = _ACTIVE["dir"] if name == _ACTIVE["name"] else os.path.join(PERSONAS_ROOT, name)
    return os.path.join(directory, PERSONA_FILENAME)


def _check_name(name) -> str:
    name = str(name or "").strip()
    if not _NAME_RE.fullmatch(name):
        raise PersonaError("人格名只能用字母、数字、_ . -，并且以字母或数字开头（1-32 个字符）")
    return name


# =====================【前端编辑接口】=====================
def default_config() -> dict:
    """缺省配置的副本（初始化占位文件用）。"""
    return copy.deepcopy(_DEFAULTS)


def active_name() -> str:
    return _ACTIVE["name"]


def list_personas() -> list:
    """现有人格：[{name, active, exists}]，按名字排序；当前人格一定在列表里。"""
    try:
        names = {n for n in os.listdir(PERSONAS_ROOT) if os.path.isdir(os.path.join(PERSONAS_ROOT, n))}
    except OSError:
        names = set()
    names.add(_ACTIVE["name"])
    return [{"name": n, "active": n == _ACTIVE["name"], "exists": os.path.isfile(persona_file(n))}
            for n in sorted(names)]


def describe(name=None) -> dict:
    """读一份配置：{name, active, exists, data}。data 是生效值（没写进文件的字段已用缺省值补齐）。"""
    name = _ACTIVE["name"] if name is None else _check_name(name)
    path = persona_file(name)
    return {"name": name, "active": name == _ACTIVE["name"], "exists": os.path.isfile(path),
            "data": _build(_read_json(path))}


def _topic_errors(topics: list) -> list:
    errs, seen = [], {"code": {}, "long": {}}
    if len(topics) > MAX_TOPICS:
        errs.append("topics 最多 %d 个" % MAX_TOPICS)
    for i, t in enumerate(topics):
        for k in ("code", "long"):
            if not t[k].strip() or len(t[k]) > MAX_TOPIC_CHARS:
                errs.append("topics[%d].%s 不能为空，且不超过 %d 个字" % (i, k, MAX_TOPIC_CHARS))
            elif t[k] in seen[k]:
                errs.append("topics 里的%s重复：%s" % (k, t[k]))
            seen[k][t[k]] = i
        hints = t.get("hints", [])
        if len(hints) > MAX_HINTS or any(len(h) > 32 for h in hints):
            errs.append("topics[%d].hints 最多 %d 个词，每个不超过 32 个字" % (i, MAX_HINTS))
    return errs


def _unknown_fields(data: dict) -> list:
    return ["未知字段：%s" % k for k in data if k not in _DEFAULTS]


def _content_errors(data: dict) -> list:
    """类型、长度、一致性。data 可以是只写了几个字段的部分配置，缺的按缺省值算。"""
    if not isinstance(data, dict):
        return ["配置必须是 JSON 对象"]
    errs = []
    for k in _DEFAULTS:
        if k in data and not _typed(k, data[k]):
            kind = _EXPECTED.get(k) or ("字符串数组" if k in _LIST_FIELDS else "字符串")
            errs.append("%s 的类型不对，应为%s" % (k, kind))
    p = _build(data)
    for k, limit in _STR_FIELDS.items():
        if len(p[k]) > limit:
            errs.append("%s 超长（最多 %d 个字）" % (k, limit))
    for k, (most, limit) in _LIST_FIELDS.items():
        if len(p[k]) > most:
            errs.append("%s 最多 %d 条" % (k, most))
        elif any(len(x) > limit for x in p[k]):
            errs.append("%s 单条最多 %d 个字" % (k, limit))
    for k in _REQUIRED:
        if not p[k].strip():
            errs.append("%s 不能为空" % k)
    errs += _topic_errors(p["topics"])
    if not p["people_topic"]:
        errs.append("people_topic 必须是 topics 里的一个短码（记“人”的那一类）")
    return errs


_EXPECTED = {
    "topics": "话题数组（每项含字符串 code、long 和字符串数组 hints）",
    "people_topic": "字符串（topics 里的一个短码）",
}


def validate(data) -> list:
    """严格校验一份配置，返回逐条错误说明；空列表 = 通过。前端提交的内容先过这里再落盘。"""
    if not isinstance(data, dict):
        return ["配置必须是 JSON 对象"]
    return _unknown_fields(data) + _content_errors(data)


def save(name, data, activate=None) -> dict:
    """保存配置，返回保存后的 describe()。

    data 里出现的字段整体替换文件里的同名字段（数组也整套替换，不逐项合并）；值为 null 表示删掉该字段、回到缺省值。
    activate 省略时：保存的正好是当前人格，就立即生效；True / False 可以强制生效或不生效。
    """
    name = _check_name(name)
    if not isinstance(data, dict):
        raise PersonaError("data 必须是 JSON 对象")
    if activate is not None and not isinstance(activate, bool):
        raise PersonaError("activate 必须是 true 或 false")
    path = persona_file(name)
    stored = _read_json(path)
    for k, v in data.items():
        stored.pop(k, None) if v is None else stored.__setitem__(k, v)
    errs = _unknown_fields(data) + _content_errors(stored)
    if errs:
        raise PersonaError("配置校验未通过", errs)
    _write_json(path, stored)
    if activate or (activate is None and name == _ACTIVE["name"]):
        _apply(name, os.path.dirname(path))
    return describe(name)


def activate(name) -> dict:
    """运行中切换到另一个人格，返回切换后的 describe()。只到本次进程结束；要固定下来，在 .env 里设 PERSONA。"""
    name = _check_name(name)
    path = persona_file(name)
    if not os.path.isfile(path):
        raise PersonaNotFound("人格不存在：%s" % name)
    _apply(name, os.path.dirname(path))
    return describe(name)


def _optional_name(params: dict):
    name = params.get("name")
    return None if name is None or name == "" else name


def _required_name(params: dict) -> str:
    name = _optional_name(params)
    if name is None:
        raise PersonaError("缺少 name（人格名）")
    return name


def handle_request(params: dict) -> tuple:
    """前端请求 → (HTTP 状态码, 响应 dict, 访问日志用的 reason)。传输层负责鉴权，再把请求的 JSON 对象原样传进来。

        op=list                            列出人格
        op=get      [name]                  读配置；省略 name = 当前人格。人格还没建档时返回缺省值（exists=false）
        op=save     name data [activate]   保存；改的是当前人格时立即生效
        op=activate name                    运行中切换
    """
    try:
        op = params.get("op")
        if op == "list":
            return 200, {"active": _ACTIVE["name"], "personas": list_personas()}, ""
        if op == "get":
            return 200, describe(_optional_name(params)), ""
        if op == "save":
            return 200, save(_required_name(params), params.get("data"), activate=params.get("activate")), ""
        if op == "activate":
            return 200, activate(_required_name(params)), ""
        return 400, {"error": "未知的 op：%r" % (op,)}, "bad_op"
    except PersonaNotFound as e:
        return 404, {"error": str(e)}, "persona_not_found"
    except PersonaError as e:
        return 400, {"error": str(e), "errors": e.errors}, "bad_persona"


def _initial() -> tuple:
    """启动时选人格：PERSONA_DIR 直接指定目录，否则按 PERSONA 名字在人格根目录下找。"""
    directory = os.environ.get("PERSONA_DIR", "").strip()
    if directory:
        return os.path.basename(os.path.normpath(directory)), directory
    name = os.environ.get("PERSONA", "").strip() or DEFAULT_PERSONA
    return name, os.path.join(PERSONAS_ROOT, name)


_apply(*_initial())
