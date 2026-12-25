# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""统一模型入口。
llm_post 按主链 Gemini → DeepSeek（每个 provider 支持多 key，额度耗尽自动换下一个 key）→ 备用接口（BACKUP_APIS，OpenAI 兼容）→ 本地 Qwen（Ollama）的顺序降级。
_net_probe / _net_mark_offline 负责云端可达性判定（TTL 缓存）；llm_last_local 供调用方判断上一次回答是否来自本地模型。"""
import time
import requests

from .config import (
    BACKUP_APIS, DEEPSEEK_KEYS, DEEPSEEK_URL, GEMINI_KEYS, GEMINI_MODEL,
    GEMINI_URL, LOCAL_LLM_ENABLED,
    LOCAL_LLM_MAX_CHARS, LOCAL_LLM_MAX_TOKENS, LOCAL_LLM_MODEL, LOCAL_LLM_TIMEOUT,
    LOCAL_LLM_URL, NET_ONLINE_TTL, NET_PROBE_TIMEOUT, NET_PROBE_URL,
)
from .logging_sec import log_msg
from .persona import render_obj

_NET_STATE = {"online": None, "checked_at": 0.0, "reason": ""}
_LLM_FALLBACK_LOG_TS = 0.0
_LLM_LAST_LOCAL = False    # 上一次实际回答的是不是本地模型（决定工具只读白名单）

# ---------- 主链与 key 轮换（Gemini 优先于 DeepSeek） ----------
# 每个 provider 支持逗号分隔多 key：额度用尽/无效（429/401/402/403/400-api-key）→ 冷却该 key 并
# 自动顺承下一个；全部 key 冷却或 payload 被拒 → 顺承下一个 provider；主链耗尽才走 BACKUP_APIS → 本地。
KEY_COOLDOWN_QUOTA = 3600    # key 额度用尽/无效后的冷却秒数（免费档按天重置，1 小时重试一次足够）
KEY_COOLDOWN_SERVER = 300    # 服务端 5xx 的冷却秒数
_CLOUD_CHAIN = [
    {"name": "Gemini", "url": GEMINI_URL, "keys": GEMINI_KEYS,
     "model": GEMINI_MODEL},                    # model 固定改写为 GEMINI_MODEL
    {"name": "DeepSeek", "url": DEEPSEEK_URL, "keys": DEEPSEEK_KEYS,
     "model": None},                            # model=None：沿用 payload 里的模型（chat/reasoner）
]
_KEY_START = {}      # provider -> 下次起始 key 下标（记录轮换位置，避免每次从不可用 key 开始尝试）
_KEY_COOLDOWN = {}   # (provider, key 下标) -> 冷却截止时间戳


def _throttled_chain_log(msg: str):
    """链路切换日志的 5 分钟节流；与降级日志共用 _LLM_FALLBACK_LOG_TS，避免刷屏。"""
    global _LLM_FALLBACK_LOG_TS
    now = time.time()
    if now - _LLM_FALLBACK_LOG_TS > 300:
        _LLM_FALLBACK_LOG_TS = now
        log_msg(msg)


def _cloud_provider_post(cfg: dict, payload: dict, timeout: float, errs: list):
    """依次尝试主链某个 provider 的全部 key，返回 (data, saw_http)。

    data 非 None 表示成功（OpenAI 同构 json）；为 None 表示该 provider 失败，原因已追加到 errs。
    saw_http 表示是否收到过任何 HTTP 响应，供上层区分网络中断与服务拒绝：只有纯网络失败
    才标记云端离线。
    """
    name, url, keys, model = cfg["name"], cfg["url"], cfg["keys"], cfg["model"]
    now = time.time()
    n = len(keys)
    body = dict(payload)
    if model:
        body["model"] = model
    saw_http = False
    tried = 0
    start = _KEY_START.get(name, 0)               # 循环前快照：循环内更新 _KEY_START 不得影响本轮遍历
    for i in range(n):
        idx = (start + i) % n
        if _KEY_COOLDOWN.get((name, idx), 0) > now:
            continue                                  # 该 key 冷却中，跳过
        tried += 1
        try:
            r = requests.post(url, headers={"Authorization": f"Bearer {keys[idx]}",
                                            "Content-Type": "application/json"},
                              json=body, timeout=timeout)
        except Exception as e:
            errs.append(f"{name} 网络 {str(e)[:80]}")
            return None, False                        # 网络层失败：同端点其余 key 不必再试
        saw_http = True
        code = r.status_code
        if code == 200:
            data = {}
            try:
                data = r.json()
            except Exception:
                pass
            if data.get("choices"):
                _KEY_START[name] = idx                # 记住可用 key，下次直接从它开始
                _KEY_COOLDOWN.pop((name, idx), None)
                return data, True
            errs.append(f"{name} key#{idx + 1} 返回为空")
            continue
        if code == 429 or code in (401, 402, 403) \
                or (code == 400 and "api key" in r.text[:300].lower()):
            # 额度用尽（Gemini 429 RESOURCE_EXHAUSTED）或 key 无效（Gemini 400 API_KEY_INVALID）→
            # 冷却该 key，自动顺承下一个
            _KEY_COOLDOWN[(name, idx)] = now + KEY_COOLDOWN_QUOTA
            _KEY_START[name] = (idx + 1) % n
            errs.append(f"{name} key#{idx + 1} HTTP {code}（额度用尽或 key 无效，顺承下一个）")
            _throttled_chain_log(f"[key顺承] {name} key#{idx + 1} 不可用（HTTP {code}），换下一把 key")
            continue
        if code >= 500:
            _KEY_COOLDOWN[(name, idx)] = now + KEY_COOLDOWN_SERVER
            errs.append(f"{name} key#{idx + 1} HTTP {code}")
            continue
        # 其余 4xx：payload 级被拒，换 key 无意义 → 直接顺承下一个 provider
        errs.append(f"{name} HTTP {code}: {r.text[:80]}")
        return None, True
    if not tried:
        errs.append(f"{name} 全部 key 冷却中")
    return None, saw_http


def _net_probe(force: bool = False) -> bool:
    """探测云端接口是否可达，结果缓存 NET_ONLINE_TTL 秒。

    收到任何 HTTP 响应即判为连通：401/404 也说明网络与 DNS 正常，问题出在 key 或额度。
    force=True 时跳过缓存重新探测。
    """
    now = time.time()
    if not force and _NET_STATE["online"] is not None \
            and (now - float(_NET_STATE["checked_at"] or 0)) < NET_ONLINE_TTL:
        return bool(_NET_STATE["online"])
    ok, reason = False, ""
    try:
        requests.get(NET_PROBE_URL, timeout=NET_PROBE_TIMEOUT)
        ok = True
    except Exception as e:
        reason = str(e)[:80]
    if _NET_STATE["online"] is not None and _NET_STATE["online"] != ok:
        if ok:
            log_msg("[断网兜底] 云端恢复可达，切回线上模型")
        else:
            log_msg(f"[断网兜底] 云端不可达（{reason}），改用本地 {LOCAL_LLM_MODEL}")
    _NET_STATE.update(online=ok, checked_at=now, reason=reason)
    return ok


def _net_mark_offline(reason: str):
    """请求失败后立即把可用状态置为不可用，TTL 内不再反复探测云端。"""
    _NET_STATE.update(online=False, checked_at=time.time(), reason=str(reason)[:100])


def _local_llm_messages(messages: list) -> list:
    """把云端消息裁剪到本地小模型的长度上限：保留 system，其余从最近往前取。"""
    norm = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, list):
            c = "".join(p.get("text", "") for p in c if isinstance(p, dict)) or "[图片]"
        mm = {k: v for k, v in m.items() if k != "content"}
        mm["content"] = c or ""
        norm.append(mm)
    budget = LOCAL_LLM_MAX_CHARS
    sys_msgs = [m for m in norm if m.get("role") == "system"]
    rest = [m for m in norm if m.get("role") != "system"]
    if sys_msgs:
        sys_text = "\n".join(m["content"] for m in sys_msgs)
        sys_msgs = [{"role": "system", "content": sys_text[-LOCAL_LLM_MAX_CHARS // 2:]}]
        budget -= len(sys_msgs[0]["content"])
    keep = []
    for m in reversed(rest):
        if budget <= 0:
            break
        t = m["content"]
        if len(t) > budget:
            t = t[-budget:]
        mm = dict(m)
        mm["content"] = t
        keep.append(mm)
        budget -= len(t)
    return sys_msgs + list(reversed(keep))


def _local_llm_post(payload: dict) -> dict:
    """调用本地 Ollama（OpenAI 兼容端点），返回与云端同构的 json。

    端点拒绝 tools 参数时去掉工具重试一次；返回 choices 为空则抛 RuntimeError。
    """
    body = {
        "model": LOCAL_LLM_MODEL,
        "messages": _local_llm_messages(payload.get("messages") or []),
        "temperature": float(payload.get("temperature", 0.5)),
        "max_tokens": int(payload.get("max_tokens") or LOCAL_LLM_MAX_TOKENS),
        "stream": False,
    }
    if payload.get("stop"):
        body["stop"] = payload["stop"]
    if payload.get("tools"):
        body["tools"] = payload["tools"]

    def _post(p):
        r = requests.post(LOCAL_LLM_URL, json=p, timeout=LOCAL_LLM_TIMEOUT)
        r.raise_for_status()
        return r.json()

    try:
        data = _post(body)
    except Exception:
        # 本地端点不接受 tools/forced tool_choice 时，退一步不带工具再问一次
        if body.get("tools"):
            body.pop("tools", None)
            data = _post(body)
        else:
            raise
    if not (data.get("choices") or []):
        raise RuntimeError("本地模型返回为空")
    return data


def _backup_ready() -> bool:
    """判断备用接口列表里是否至少有一个 url / key / model 齐全的配置。"""
    return any(c.get("url") and c.get("key") and c.get("model") for c in BACKUP_APIS)


def _backup_one(cfg: dict, payload: dict) -> dict:
    """向单个备用接口发一次请求，返回 OpenAI 同构 json。

    HTTP 429 时等 1 秒重试一次；接口不接受 tools 时去掉工具再试。
    """
    body = dict(payload)
    body["model"] = cfg["model"]
    if cfg.get("temperature") is not None:
        body["temperature"] = cfg["temperature"]
    if cfg.get("extra"):
        body.update(cfg["extra"])
    floor = cfg.get("min_max_tokens")
    if floor and body.get("max_tokens"):
        body["max_tokens"] = max(int(body["max_tokens"]), floor)

    def _post(p):
        for attempt in range(2):
            r = requests.post(cfg["url"],
                              headers={"Authorization": f"Bearer {cfg['key']}",
                                       "Content-Type": "application/json"},
                              json=p, timeout=cfg.get("timeout", 60))
            if r.status_code == 429 and attempt == 0:
                time.sleep(1.0)      # 组织级 RPM 可能很低，等 1 秒再试一次
                continue
            break
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:120]}")
        data = r.json()
        if not (data.get("choices") or []):
            raise RuntimeError("返回为空")
        return data

    try:
        return _post(body)
    except Exception:
        # 部分兼容接口不接受 tools/tool_choice：去掉工具再问一次
        if body.get("tools"):
            body.pop("tools", None)
            body.pop("tool_choice", None)
            return _post(body)
        raise


def _backup_llm_post(payload: dict, cause: str = "") -> dict:
    """按 BACKUP_APIS 顺序逐个尝试，返回第一个成功的结果；全部失败时抛 RuntimeError。"""
    global _LLM_FALLBACK_LOG_TS
    errs = []
    for cfg in BACKUP_APIS:
        if not (cfg.get("url") and cfg.get("key") and cfg.get("model")):
            continue
        try:
            data = _backup_one(cfg, payload)
            now = time.time()
            if now - _LLM_FALLBACK_LOG_TS > 300:
                _LLM_FALLBACK_LOG_TS = now
                log_msg(f"[云端兜底] 本次走备用接口 {cfg.get('name')}/{cfg['model']}（{cause[:50]}）")
            return data
        except Exception as e:
            errs.append(f"{cfg.get('name')} {str(e)[:80]}")
    raise RuntimeError("；".join(errs) or "无可用备用接口")


def _log_usage(data, provider: str):
    """每次成功调用记一行用量日志，含缓存命中数，缺字段记「无」。

    同时记录服务端返回的 model 字段，供对账使用。纯观测，不影响调用结果；
    内部异常一律吞掉，避免打点失败影响主链路。
    """
    try:
        if not isinstance(data, dict):
            return
        model = str(data.get("model") or "?")
        u = data.get("usage")
        if not isinstance(u, dict) or not u:
            log_msg(f"[用量] provider={provider} model={model} usage=无")
            return
        def _int(*keys):
            for k in keys:
                v = u.get(k)
                if isinstance(v, (int, float)):
                    return int(v)
            return None
        p = _int("prompt_tokens")
        c = _int("completion_tokens")
        h = _int("prompt_cache_hit_tokens", "cache_hit_tokens", "cached_tokens")
        m = _int("prompt_cache_miss_tokens", "cache_miss_tokens")
        log_msg(f"[用量] provider={provider} model={model} "
                f"prompt={p if p is not None else '?'} "
                f"cache_hit={h if h is not None else '无'} "
                f"cache_miss={m if m is not None else '无'} "
                f"completion={c if c is not None else '?'}")
        from .common import _ctr
        _ctr("llm_calls")
        if p is not None:
            _ctr("llm_prompt_tokens", p)
        if c is not None:
            _ctr("llm_completion_tokens", c)
        if h is not None:
            _ctr("llm_cache_hit_tokens", h)
        if m is not None:
            _ctr("llm_cache_miss_tokens", m)
    except Exception:
        pass


def llm_post(payload: dict, timeout: float = 80, allow_local: bool = True) -> dict:
    """统一模型入口：主链 Gemini → DeepSeek（多 key 顺承，额度耗尽自动换下一个 key）
    → 备用接口（OpenAI 兼容）→ 本地 Qwen（Ollama），返回 OpenAI 格式的 json。

    全部链路失败时抛 RuntimeError。payload 中的占位符在发出前统一渲染。
    allow_local=False 时不落本地兜底（视觉请求必须传 False：本地 Qwen 是纯文本模型，
    收到带图 payload 会无视图片直接编造画面描述）。
    """
    global _LLM_FALLBACK_LOG_TS, _LLM_LAST_LOCAL
    payload = render_obj(payload)   # 人格占位符统一在发给模型的出口填值
    errs = []
    if _net_probe():
        saw_http = False
        for cfg in _CLOUD_CHAIN:
            if not cfg["keys"]:
                errs.append(f"{cfg['name']} 未配置")
                continue
            data, ok_http = _cloud_provider_post(cfg, payload, timeout, errs)
            if data is not None:
                _NET_STATE.update(online=True, checked_at=time.time())
                _LLM_LAST_LOCAL = False
                _log_usage(data, cfg["name"])
                return data
            saw_http = saw_http or ok_http
        if not saw_http:
            _net_mark_offline("主链全部网络失败")
    else:
        errs.append(f"主链 {_NET_STATE.get('reason') or '网络不可达'}")

    if _backup_ready():
        try:
            data = _backup_llm_post(payload, cause="；".join(errs))
            _LLM_LAST_LOCAL = False
            _log_usage(data, "备用")
            return data
        except Exception as e:
            errs.append(f"备用接口 {str(e)[:100]}")

    if not allow_local:
        raise RuntimeError("云端不可用（此请求不允许走本地兜底）：" + "；".join(errs))
    if not LOCAL_LLM_ENABLED:
        raise RuntimeError("云端不可用：" + "；".join(errs))
    try:
        data = _local_llm_post(payload)
    except Exception as e:
        raise RuntimeError("云端不可用（" + "；".join(errs) + "）；本地模型也不可用（" + str(e) + "）")
    _LLM_LAST_LOCAL = True
    _log_usage(data, "本地")
    now = time.time()
    if now - _LLM_FALLBACK_LOG_TS > 300:
        _LLM_FALLBACK_LOG_TS = now
        log_msg(f"[断网兜底] 本次走本地 {LOCAL_LLM_MODEL}（云端原因：{'；'.join(errs)[:60]}）")
    return data


def llm_last_local() -> bool:
    """上一次实际回答是否来自本地模型。

    模块级布尔量经 from-import 是值拷贝，调用方必须走本函数取实时值。
    """
    return _LLM_LAST_LOCAL
