# -*- coding: utf-8 -*-
"""dsh-convergence-memory 的 Python 桥。

进程模型：每次调用启动一个进程，处理一个 JSON 请求并返回一个 JSON 响应。
DSH 插件用 spawn 调起本脚本，把会话与项目记忆操作落到仓库的 runtime/memory_stores.py。

用法：
  python bridge.py --repo <project-convergence 目录> [--root <记忆根目录>] <命令>
命令：version / ensure / status / inject / rename / append / remember / recall / read
      bind / import_persona / persona / approve / reject / candidates / derived_list / recover
      l3_get / l3_update / l3_propose / l3_proposals / l3_decide
      tool_prompts / tool_prompts_save / tool_prompts_restore / tool_prompts_history
      record（tool=note|summary|notebook|preface|profile|rules）
      notes / annotate / timeline_skeleton / timeline_month / timeline_search
      anchor_proposals / anchor_proposals_decide
stdin 传 JSON 请求体，stdout 返回 JSON。
remember 的 evidence_text 由本桥在服务端对照 L0 中的真实用户消息核对后回填 evidence_refs。
"""
from __future__ import print_function

import argparse
import json
import os
import sys

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

# stdout 是本桥唯一的 JSON 通道：仓库 runtime 里的 log_msg 等会往 stdout 打日志，
# 会在响应前混入非 JSON 行。桥启动即把 sys.stdout 指到 stderr（日志照常可见），
# JSON 一律经 _emit 写回真正的 stdout。
_REAL_STDOUT = sys.stdout


def _emit(text):
    _REAL_STDOUT.write(text + "\n")
    _REAL_STDOUT.flush()


def _fail(msg):
    _emit(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
    sys.exit(0)


def _read_payload():
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    if not raw or not raw.strip():
        return {}
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        _fail("请求体不是合法 JSON：%s" % exc)
    if not isinstance(obj, dict):
        _fail("请求体必须是 JSON 对象")
    return obj


def _default_root():
    home = os.environ.get("DSH_HOME") or os.path.join(os.path.expanduser("~"), ".dsh")
    return os.path.join(home, "convergence-memory")


# ---------- 写入口兼容性检查（Node 插件与 Python 桥共同执行） ----------

def read_registry_schema(ms, root):
    """返回磁盘 registry.json 中的 schema 值；文件不存在时返回 None。
    文件存在但 JSON 损坏、顶层不是对象或缺少 schema 键时抛错，调用方据此拒绝写入，
    不把损坏的 registry 视为全新安装。ms 未提供该接口时改用本地严格读取。"""
    fn = getattr(ms, "read_registry_schema", None)
    if fn is not None:
        # 接口语义：不存在→None；损坏→MemoryCorruptError；非对象→ValueError。异常上抛。
        value = fn(root)
    else:
        value = _read_registry_schema_fallback(root)
    if value is None and os.path.isfile(os.path.join(root, "registry.json")):
        # 该接口对「缺 schema 键」返回 None，这里升级为明确错误。
        raise ValueError("registry.json 存在但缺少 schema 键（fail closed）：%s" % root)
    return value


def _read_registry_schema_fallback(root):
    """ms.read_registry_schema 缺失时的严格读取：文件不存在返回 None；
    损坏、顶层不是对象或缺少 schema 键时抛 ValueError。"""
    path = os.path.join(root, "registry.json")
    try:
        with open(path, encoding="utf-8") as f:
            reg = json.load(f)
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("registry.json 损坏，拒绝读取 schema（fail closed）：%s（%s）"
                         % (path, str(exc)[:120]))
    if not isinstance(reg, dict):
        raise ValueError("registry.json 结构无效（顶层不是对象，fail closed）：%s" % path)
    if "schema" not in reg:
        raise ValueError("registry.json 缺少 schema 键（fail closed）：%s" % path)
    return reg["schema"]


def compat_snapshot(ms, policy):
    """返回当前进程加载的版本信息：service 版本、runtime 版本、存储 schema、
    期望的 registry schema 与准入策略。"""
    from runtime import memory_service as msvc
    return {
        "serviceVersion": getattr(msvc, "SERVICE_VERSION", ""),
        "runtimeVersion": getattr(ms, "RUNTIME_VERSION", ""),
        "storeSchema": getattr(ms, "SCHEMA_VERSION", None),
        "registrySchema": getattr(ms, "SCHEMA_VERSION", None),
        "admissionPolicy": policy,
    }


def expected_compat(repo):
    """返回插件期望的版本契约，取值来自仓库根 compat.json 的
    schema / runtimeVersion / serviceVersion / admissionPolicy，用于与当前进程
    加载的 runtime 实际值比对。compat.json 缺失、损坏或字段非法时抛 ValueError，
    由调用方拒绝写入，不使用默认值代替。"""
    path = os.path.join(repo, "compat.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception as exc:
        raise ValueError("compat.json 读取失败（fail closed）：%s: %s"
                         % (path, str(exc)[:160]))
    if not isinstance(raw, dict):
        raise ValueError("compat.json 顶层必须是 JSON 对象：%s" % path)
    for key in ("schema", "runtimeVersion", "serviceVersion", "admissionPolicy"):
        v = raw.get(key)
        if key == "schema":
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise ValueError("compat.json 缺少合法字段 schema（数字）：%s" % path)
        elif not isinstance(v, str) or not v.strip():
            raise ValueError("compat.json 缺少合法字段 %s（非空字符串）：%s" % (key, path))
    return {
        "serviceVersion": raw["serviceVersion"],
        "runtimeVersion": raw["runtimeVersion"],
        "storeSchema": raw["schema"],
        "registrySchema": raw["schema"],
        "admissionPolicy": raw["admissionPolicy"],
    }


def require_compatible_write(ms, root, policy, fail, repo):
    """写命令落盘前的兼容检查：serviceVersion / runtimeVersion / storeSchema /
    registrySchema / admissionPolicy 必须与仓库根 compat.json 的期望值精确匹配，
    否则调用 fail 并说明实际值与期望值。
    admissionPolicy 取当前进程加载的 memory_admission.POLICY_VERSION，不采用调用方传入的快照。
    registrySchema 从磁盘 registry.json 严格读取：文件不存在（全新安装）时放行该项；
    文件存在但损坏、缺少 schema 键或读取异常时拒绝写入。
    compat.json 缺失或损坏时同样拒绝写入。"""
    try:
        from runtime import memory_admission as _ma
        policy = getattr(_ma, "POLICY_VERSION", policy)
    except Exception:
        pass
    try:
        expected = expected_compat(repo)
    except ValueError as exc:
        fail("写入被兼容门拦截：%s" % str(exc))
        return
    actual = compat_snapshot(ms, policy)
    try:
        actual["registrySchema"] = read_registry_schema(ms, root)
    except Exception as exc:
        fail("写入被兼容门拦截：registry.json 读取失败（fail closed）：%s: %s"
             % (type(exc).__name__, str(exc)[:160]))
        return
    diffs = []
    for key in ("serviceVersion", "runtimeVersion", "storeSchema",
                "registrySchema", "admissionPolicy"):
        exp = expected.get(key)
        act = actual.get(key)
        if key == "registrySchema":
            if act is None and not os.path.isfile(os.path.join(root, "registry.json")):
                continue  # 全新安装还没有 registry
        if act != exp:
            diffs.append({"field": key, "actual": act, "expected": exp})
    if diffs:
        fail("写入被兼容门拦截（实际与预期不一致，请升级/重载插件后再写）：%s"
             % json.dumps(diffs, ensure_ascii=False))
    return actual



# ---------- L1.5 活动线索 + 跨库关键词搜索（DSH 侧） ----------

_BJ_TZ = None
_REL_TIME_WORDS = ["大前天", "大后天", "前天", "昨天", "昨日", "今天", "今日", "明天", "明日", "后天"]
_REL_TIME_DELTA = {"大前天": -3, "大后天": 3, "前天": -2, "昨天": -1, "昨日": -1,
                   "今天": 0, "今日": 0, "明天": 1, "明日": 1, "后天": 2}


def _bj_tz():
    global _BJ_TZ
    if _BJ_TZ is None:
        import datetime
        _BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))
    return _BJ_TZ


def _sanitize_relative_time(text, date_day):
    """相对时间词 -> 绝对日期 YYYY-MM-DD（只用于 summary / open_items，不用于原话）。
    date_day 为空时原样返回；词表只含日精度词，与 runtime/tiered.py 一致。"""
    if not text or not date_day:
        return text
    import datetime
    import re
    try:
        base = datetime.datetime.strptime(str(date_day)[:10], "%Y-%m-%d").replace(tzinfo=_bj_tz())
    except Exception:
        return text
    pattern = "|".join(re.escape(w) for w in _REL_TIME_WORDS)

    def repl(m):
        d = base + datetime.timedelta(days=_REL_TIME_DELTA[m.group(0)])
        return d.strftime("%Y-%m-%d")

    return re.sub(pattern, repl, text)


def _clean_message_text(text):
    """去掉注入的 system-reminder 块；只剩注入噪声的消息不算正文。"""
    import re
    s = re.sub(r"<system-reminder>.*?</system-reminder>", " ", str(text or ""), flags=re.S)
    s = re.sub(r"<system-reminder>.*$", " ", s, flags=re.S)
    return " ".join(s.split())


def _ts_date(ts):
    """秒级时间戳 -> (YYYY-MM-DD, 'YYYY-MM-DD HH:MM:SS')（北京时间）；解析不了返回空串。"""
    import datetime
    if ts is None or ts == "":
        return "", ""
    try:
        num = float(ts)
        if num > 1e12:
            num /= 1000.0
        dt = datetime.datetime.fromtimestamp(num, _bj_tz())
        return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "", ""


def _activity_target_unlocked(ms, store, reg, payload):
    """定位 L1.5 文件：有项目库落 proj-*/agent_memory/，没有项目库的会话落 sess-*/working/。
    返回 (record, path, scope_label)。拿不到目标时抛 ValueError。"""
    stores = reg.get("stores") or {}
    sid = str(payload.get("session_id") or "").strip()
    store_ref = str(payload.get("storeId", payload.get("store_id", payload.get("store", ""))) or "").strip()
    project_id = str(payload.get("project_store_id") or "").strip()
    session_rec = None
    if sid:
        session_rec = store._find_session_unlocked(reg, sid)
        if session_rec is not None and not project_id:
            project_id = str(session_rec.get("project_store_id") or "")
    if store_ref:
        rec = stores.get(store_ref)
        if rec is None:
            rec = store._find_unlocked(reg, store_ref)
        if rec is not None:
            if rec.get("kind") == "project":
                project_id = project_id or rec.get("id")
            elif rec.get("kind") == "session":
                session_rec = session_rec or rec
                project_id = project_id or str(rec.get("project_store_id") or "")
    project_rec = stores.get(project_id) if project_id else None
    if project_rec is not None and project_rec.get("kind") == "project":
        return project_rec, store._store_dir(project_rec) / "L1.5_activity_trace.json", "project"
    if session_rec is not None:
        return session_rec, store._store_dir(session_rec) / "L1.5_activity_trace.json", "session"
    raise ValueError("需要 session_id 或 storeId 来定位活动线索（会话或项目记忆库）")


def _read_activity(ms, path):
    data = ms._read_json_strict(path, {})
    if not isinstance(data, dict):
        raise ms.MemoryCorruptError("L1.5_activity_trace.json 结构无效，已拒绝并保留原件：%s" % path)
    quotes = data.get("key_quotes") if isinstance(data.get("key_quotes"), list) else []
    items = data.get("open_items") if isinstance(data.get("open_items"), list) else []
    return {
        "summary": str(data.get("summary") or ""),
        "key_quotes": [str(q) for q in quotes if str(q).strip()],
        "open_items": [str(t) for t in items if str(t).strip()],
        "updated": data.get("updated") or 0,
    }


def _command_activity(ms, store, payload):
    """memory_activity 的桥实现：读 / 合并写 L1.5_activity_trace.json。
    合并规则照 runtime/tiered.py：summary 非空覆盖；key_quotes 旧+新去重留最近 3；
    open_items 旧+新去掉 closed 去重留 8；updated=now；过 secret 脱敏；
    summary/open_items 过相对时间替换（quotes 保持逐字）。"""
    import time
    from runtime.common import secret_find
    day = str(payload.get("date") or "").strip() or _ts_date(time.time())[0]

    def _no_secret(x):
        _sn, _sm = secret_find(x)
        return "" if _sm else x

    with ms._StoreLock(store.root):
        reg = store._load_registry_unlocked()
        record, path, scope_label = _activity_target_unlocked(ms, store, reg, payload)
        old = _read_activity(ms, path) if path.exists() else {"summary": "", "key_quotes": [], "open_items": [], "updated": 0}
        has_update = any(k in payload for k in ("summary", "key_quotes", "open_items", "closed"))
        if not has_update:
            return {"ok": True, "scope": scope_label, "store_id": record.get("id"),
                    "store": record.get("name", ""), "activity": old, "saved": False}
        quotes_in = payload.get("key_quotes")
        items_in = payload.get("open_items")
        closed_in = payload.get("closed")
        if quotes_in is not None and not isinstance(quotes_in, list):
            raise ValueError("key_quotes 必须是字符串数组")
        if items_in is not None and not isinstance(items_in, list):
            raise ValueError("open_items 必须是字符串数组")
        if closed_in is not None and not isinstance(closed_in, list):
            raise ValueError("closed 必须是字符串数组")
        new_summary = _no_secret(_sanitize_relative_time(str(payload.get("summary") or "").strip(), day))
        new_quotes = [y for q in (quotes_in or []) if str(q).strip()
                      for y in [_no_secret(str(q).strip())] if y]
        new_open = [y for t in (items_in or []) if str(t).strip()
                    for y in [_no_secret(_sanitize_relative_time(str(t).strip(), day))] if y]
        closed = {_sanitize_relative_time(str(x).strip(), day) for x in (closed_in or []) if str(x).strip()}
        merged_quotes, merged_open = [], []
        for q in new_quotes + old.get("key_quotes", []):
            q = str(q).strip()
            if q and q not in merged_quotes:
                merged_quotes.append(q)
        for t in new_open + old.get("open_items", []):
            t = str(t).strip()
            if t and t not in closed and t not in merged_open:
                merged_open.append(t)
        summary = new_summary or old.get("summary", "")
        if not (summary or merged_quotes or merged_open) and not payload.get("clear"):
            return {"ok": True, "scope": scope_label, "store_id": record.get("id"),
                    "store": record.get("name", ""), "activity": old, "saved": False}
        data = {
            "summary": summary,
            "key_quotes": merged_quotes[:3],
            "open_items": merged_open[:8],
            "updated": time.time(),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        ms._atomic_write_json(path, data)
        return {"ok": True, "scope": scope_label, "store_id": record.get("id"),
                "store": record.get("name", ""), "activity": data, "saved": True}


def _activity_injection(ms, store, payload):
    """inject 尾部拼【近期活动线索】段；无内容返回空串，异常不打断注入。"""
    from runtime.common import sanitize_inject
    try:
        with ms._StoreLock(store.root):
            reg = store._load_registry_unlocked()
            stores = reg.get("stores") or {}
            sid = str(payload.get("session_id") or "").strip()
            project_id = str(payload.get("project_store_id") or "").strip()
            session_rec = store._find_session_unlocked(reg, sid) if sid else None
            if session_rec is not None and not project_id:
                project_id = str(session_rec.get("project_store_id") or "")
            project_rec = stores.get(project_id) if project_id else None
            path = None
            if project_rec is not None and project_rec.get("kind") == "project":
                cand = store._store_dir(project_rec) / "L1.5_activity_trace.json"
                if cand.exists():
                    path = cand
            if path is None and session_rec is not None:
                cand = store._store_dir(session_rec) / "L1.5_activity_trace.json"
                if cand.exists():
                    path = cand
            if path is None:
                return ""
            act = _read_activity(ms, path)
        summary = str(act.get("summary") or "").strip()
        quotes = act.get("key_quotes") or []
        items = act.get("open_items") or []
        if not (summary or quotes or items):
            return ""
        lines = []
        if summary:
            lines.append("- 进行中：" + sanitize_inject(summary))
        for q in quotes[:3]:
            lines.append("- 原话：" + sanitize_inject(str(q)))
        for t in items[:5]:
            lines.append("- 未完成：" + sanitize_inject(str(t)))
        return "【近期活动线索】（你正在进行的话题/事项，折叠后仍持续可见）\n" + "\n".join(lines)
    except Exception as exc:
        print("[inject] L1.5 活动线索注入跳过：%s: %s" % (type(exc).__name__, exc), file=sys.stderr, flush=True)
        return ""


def _command_search(ms, store, payload):
    """跨库关键词搜索（只读，不改 store，不触发复活/计数）。
    query 按空白拆词、大小写不敏感子串 AND；无命中给 bigram 近邻提示。"""
    import re
    query = str(payload.get("query") or "").strip()
    if not query:
        raise ValueError("query 必填：要搜的关键词")
    terms = [t.lower() for t in query.split() if t]
    scope = str(payload.get("scope") or "all").strip()
    if scope not in ("all", "project", "session"):
        raise ValueError("scope 只能是 all / project / session")
    try:
        limit = int(payload.get("limit") or 10)
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(30, limit))

    def _norm_range(v, is_end):
        v = str(v or "").strip()
        if not v:
            return ""
        if re.match(r"^\d{4}-\d{2}$", v):
            return v + ("-31" if is_end else "-01")
        if re.match(r"^\d{4}-\d{2}-\d{2}$", v):
            return v
        raise ValueError("start/end 只接受 YYYY-MM 或 YYYY-MM-DD")

    start = _norm_range(payload.get("start"), False)
    end = _norm_range(payload.get("end"), True)

    def _in_range(d):
        if not d:
            return True
        if start and d < start:
            return False
        if end and d > end:
            return False
        return True

    def _snippet(text):
        low = text.lower()
        idx = -1
        for t in terms:
            i = low.find(t)
            if i >= 0 and (idx < 0 or i < idx):
                idx = i
        if idx < 0:
            return text[:120]
        lo = max(0, idx - 60)
        hi = min(len(text), idx + 160)
        return ("…" if lo > 0 else "") + text[lo:hi] + ("…" if hi < len(text) else "")

    hits = []
    all_texts = []

    def _scan(text, *, store_id, store_name, session_id, date, time_s, role, field, sort_time):
        text = str(text or "")
        if not text.strip():
            return
        all_texts.append(text)
        low = text.lower()
        if not all(t in low for t in terms):
            return
        if not _in_range(date):
            return
        hits.append({
            "store_id": store_id, "store": store_name, "session_id": session_id,
            "date": date, "time": time_s, "role": role, "field": field,
            "snippet": _snippet(text), "matched": terms, "_sort": sort_time,
        })

    def _scan_l15(pdir, rec, scope_label):
        p = pdir / "L1.5_activity_trace.json"
        if not p.exists():
            return
        act = _read_activity(ms, p)
        date, time_s = _ts_date(act.get("updated"))
        if not date:
            time_s = str(rec.get("updated_at") or "")
            date = time_s[:10]
        base = {"store_id": rec.get("id"), "store_name": rec.get("name", rec.get("id", "")),
                "session_id": (rec.get("session_id") or rec.get("id")) if scope_label == "session" else None,
                "date": date, "time_s": time_s}
        is_proj = rec.get("kind") == "project"
        if act.get("summary"):
            _scan(act["summary"], **base, role="项目记忆" if is_proj else "会话",
                  field="L1.5/summary", sort_time=time_s)
        for q in act.get("key_quotes", []):
            _scan(q, **base, role="项目记忆" if is_proj else "会话",
                  field="L1.5/original", sort_time=time_s)
        for t in act.get("open_items", []):
            _scan(t, **base, role="项目记忆" if is_proj else "会话",
                  field="L1.5/open", sort_time=time_s)

    with ms._StoreLock(store.root):
        reg = store._load_registry_unlocked()
        stores_map = reg.get("stores") or {}
        sid = str(payload.get("session_id") or "").strip()
        store_ref = str(payload.get("storeId", payload.get("store_id", payload.get("store", ""))) or "").strip()
        cur_session = store._find_session_unlocked(reg, sid) if sid else None
        project_id = str(payload.get("project_store_id") or "").strip()
        if cur_session is not None and not project_id:
            project_id = str(cur_session.get("project_store_id") or "")
        if store_ref:
            rec = stores_map.get(store_ref) or store._find_unlocked(reg, store_ref)
            if rec is not None:
                if rec.get("kind") == "project":
                    project_id = project_id or rec.get("id")
                elif rec.get("kind") == "session":
                    cur_session = rec
                    project_id = project_id or str(rec.get("project_store_id") or "")
        project_rec = stores_map.get(project_id) if project_id else None
        if project_rec is not None and project_rec.get("kind") != "project":
            project_rec = None

        session_records = []
        if scope == "session":
            if cur_session is not None:
                session_records = [cur_session]
        elif scope == "all":
            sessions = [r for r in stores_map.values() if r.get("kind") == "session"]
            if project_rec is not None:
                session_records = [r for r in sessions if r.get("project_store_id") == project_rec.get("id")]
                if cur_session is not None and cur_session not in session_records:
                    session_records.append(cur_session)
            else:
                session_records = sessions

        # 项目库：L2 / L3 / L1.5
        if project_rec is not None and scope in ("all", "project"):
            pdir = store._store_dir(project_rec)
            proj_base = {"store_id": project_rec.get("id"),
                         "store_name": project_rec.get("name", project_rec.get("id", "")),
                         "session_id": None}
            try:
                l2 = ms._read_json_strict(pdir / "L2_long_term.json", [])
            except Exception:
                l2 = []
            if isinstance(l2, list):
                for e in l2:
                    if not isinstance(e, dict):
                        continue
                    content = str(e.get("content") or "")
                    kws = e.get("keywords")
                    kw_text = " ".join(str(k) for k in kws) if isinstance(kws, list) else str(kws or "")
                    date = str(e.get("date") or e.get("created_at") or e.get("updated_at") or "")[:10]
                    time_s = str(e.get("date") or e.get("created_at") or e.get("updated_at") or "")
                    _scan(content + ("\n关键词：" + kw_text if kw_text else ""), **proj_base,
                          date=date, time_s=time_s, role="项目记忆", field="L2", sort_time=time_s)
            try:
                l3 = ms._read_json_strict(pdir / "L3_core.json", {})
            except Exception:
                l3 = {}
            if isinstance(l3, dict):
                parts = []
                if l3.get("identity"):
                    parts.append("身份：" + str(l3["identity"]))
                if l3.get("tone"):
                    parts.append("语气：" + str(l3["tone"]))
                for key, label in (("facts", "事实"), ("rules", "规则")):
                    vals = l3.get(key) or []
                    if isinstance(vals, list):
                        for v in vals:
                            parts.append(label + "：" + str(v))
                if parts:
                    time_s = str(project_rec.get("updated_at") or "")
                    _scan("\n".join(parts), **proj_base, date=time_s[:10],
                          time_s=time_s, role="项目记忆", field="L3", sort_time=time_s)
            _scan_l15(pdir, project_rec, "project")

        # 会话库：L1_working messages + 会话 L1.5
        for srec in session_records:
            if scope == "project":
                break
            sdir = store._store_dir(srec)
            sname = srec.get("name", srec.get("id", ""))
            s_sid = srec.get("session_id") or srec.get("id", "")
            try:
                l1 = ms._read_json_strict(sdir / "L1_working.json", {})
            except Exception:
                l1 = {}
            msgs = l1.get("messages") if isinstance(l1, dict) and isinstance(l1.get("messages"), list) else []
            for m in msgs:
                if not isinstance(m, dict):
                    continue
                text = _clean_message_text(m.get("text") if m.get("text") is not None else m.get("content"))
                if not text:
                    continue
                date, time_s = _ts_date(m.get("ts"))
                if not date:
                    time_s = str(m.get("ts") or "")
                    date = time_s[:10]
                _scan(text, store_id=srec.get("id"), store_name=sname, session_id=s_sid,
                      date=date, time_s=time_s, role=str(m.get("role") or "?"),
                      field="L1", sort_time=time_s)
            _scan_l15(sdir, srec, "session")

    def _sort_key(h):
        return h.get("_sort") or h.get("time") or h.get("date") or ""

    hits.sort(key=_sort_key, reverse=True)
    total = len(hits)
    top = [{k: v for k, v in h.items() if k != "_sort"} for h in hits[:limit]]
    out = {"ok": True, "query": query, "scope": scope, "total": total, "hits": top,
           "start": start, "end": end}
    if not total:
        grams = {query[i:i + 2] for i in range(len(query) - 1)} if len(query) >= 2 else set()
        near = []
        seen_near = set()
        for text in all_texts:
            if text in seen_near:
                continue
            seen_near.add(text)
            ov = sum(1 for g in grams if g in text)
            if ov:
                near.append((ov, text))
        near.sort(key=lambda x: -x[0])
        out["hint"] = "query 没有命中。" + (
            "内容上最接近的几条（只是联想线索，不是答案，别当原文引用）：" if near else "也没有相近的内容，换个更具体的短词再试。")
        out["nearby"] = [t[:120] for _ov, t in near[:3]]
    return out


def main():
    global _REAL_STDOUT
    _REAL_STDOUT = sys.stdout
    sys.stdout = sys.stderr   # runtime 日志走 stderr，stdout 只出 JSON
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--root", default="")
    ap.add_argument("--data", default="")
    ap.add_argument("command", choices=[
        "version", "ensure", "status", "inject", "rename", "append", "remember", "recall", "read",
        "bind", "import_persona", "persona", "approve", "reject", "candidates", "derived_list", "recover",
        "l3_get", "l3_update", "l3_propose", "l3_proposals", "l3_decide",
        "tool_prompts", "tool_prompts_save", "tool_prompts_restore", "tool_prompts_history",
        "record", "notes", "annotate",
        "timeline_skeleton", "timeline_month", "timeline_search",
        "anchor_proposals", "anchor_proposals_decide",
        "search", "activity",
    ])
    args = ap.parse_args()

    repo = os.path.abspath(args.repo)
    if not os.path.isfile(os.path.join(repo, "runtime", "memory_stores.py")):
        _fail("repo 目录里找不到 runtime/memory_stores.py：%s" % repo)
    if repo not in sys.path:
        sys.path.insert(0, repo)
    # 和 tuner 桥共享同一个 AGENT_DATA_DIR（设置页里统一配置），这样两边读的是同一份
    # constraints.jsonl 与同一组默认值。
    if args.data:
        os.environ["AGENT_DATA_DIR"] = os.path.abspath(args.data)

    try:
        from runtime import memory_stores as ms
    except Exception as exc:  # 导入失败要显式报错，不静默
        _fail("导入仓库模块失败：%s: %s" % (type(exc).__name__, exc))

    root = os.path.abspath(args.root) if args.root else _default_root()
    payload = _read_payload()
    store = ms.MemoryStore(root)

    def _strict_mode():
        """返回候选记忆是否处于 strict 模式：优先读约束层中的 slider 值，
        读取失败时回退到环境变量 MEMORY_CANDIDATE_MODE。"""
        try:
            from runtime import tuning
            return bool(int(tuning.get("MEMORY_CANDIDATE_MODE")))
        except Exception:
            raw = (os.environ.get("MEMORY_CANDIDATE_MODE") or "").strip().lower()
            return raw in ("1", "true", "yes", "on")

    def _data_root():
        try:
            from runtime import config as rt_config
            return rt_config.DATA_ROOT
        except Exception:
            return os.environ.get("AGENT_DATA_DIR") or repo

    def _compat_info():
        """返回插件启动与写入检查所需的版本信息：service / runtime / 存储 schema /
        实际与期望的 registry schema / 准入策略。registrySchema 从磁盘 registry.json
        严格读取：仅文件不存在时为 None，损坏或缺少 schema 键时抛错，由外层转为失败响应。"""
        try:
            from runtime import memory_admission as ma
            policy = getattr(ma, "POLICY_VERSION", "")
        except Exception:
            policy = ""
        return {
            "serviceVersion": _policy_service_version(),
            "runtimeVersion": getattr(ms, "RUNTIME_VERSION", ""),
            "storeSchema": getattr(ms, "SCHEMA_VERSION", None),
            "registrySchema": read_registry_schema(ms, root),
            "expectedStoreSchema": getattr(ms, "SCHEMA_VERSION", None),
            "admissionPolicy": policy,
        }

    def _policy_service_version():
        try:
            from runtime import memory_service as msvc
            return getattr(msvc, "SERVICE_VERSION", "")
        except Exception:
            return ""

    def _policy_version():
        try:
            from runtime import memory_admission as ma
            return getattr(ma, "POLICY_VERSION", "")
        except Exception:
            return ""

    def _gate():
        """执行写入口的兼容检查：五个版本字段与仓库根 compat.json 的期望值精确匹配才放行，
        否则返回 ok:false。"""
        require_compatible_write(ms, root, _policy_version(), _fail, repo)

    def _record_service():
        """记录、模板与锚提案类命令共用：先解析 scope 对应的库（参数校验错误在此抛出），
        再以解析出的库目录构造 MemoryService，不使用全局路径。"""
        from runtime import memory_service as msvc
        scope = payload.get("scope")
        store_id = str(payload.get("storeId", payload.get("store_id", payload.get("store", ""))) or "")
        persona_id = str(payload.get("persona_id") or "")
        record, store_dir = msvc.resolve_scope(root, scope, store_id=store_id, persona_id=persona_id)
        ctx = msvc.MemoryContext(root, _data_root(), scope, record["id"], persona_id=persona_id)
        return msvc.MemoryService(ctx), record

    try:
        if args.command == "version":
            _emit(json.dumps({"ok": True, "repoDir": repo, "root": root, **_compat_info()}, ensure_ascii=False))
            return

        if args.command == "ensure":
            # 全新安装（registry 里还没有任何库）直接放行建库；已有库时过兼容性检查。
            if store.list_stores():
                _gate()
            result = store.ensure_session(
                payload.get("session_id", ""),
                agent_id=payload.get("agent_id"),
                cwd=payload.get("cwd"),
                title=payload.get("title"),
                create_persona=bool(payload.get("create_persona", False)),
            )
            _emit(json.dumps({"ok": True, "root": root, "repoDir": repo, **result}, ensure_ascii=False))
            return

        if args.command == "status":
            # 人格库默认不因 DSH 启动自动创建；只有显式打开人格开关时才确保存在。
            if payload.get("create_persona"):
                store.ensure_persona(payload.get("persona_name"))
            _emit(json.dumps({
                "ok": True,
                "root": root,
                "repoDir": repo,
                "dataRoot": _data_root(),
                "strictMode": _strict_mode(),
                "stores": store.list_stores(kind=payload.get("kind")),
                **_compat_info(),
            }, ensure_ascii=False))
            return

        if args.command == "bind":
            _gate()
            project = store.bind_project(payload.get("cwd", ""), name=payload.get("name"))
            _emit(json.dumps({"ok": True, "project": project, "store": project}, ensure_ascii=False))
            return

        if args.command == "import_persona":
            _gate()
            result = store.import_persona_dir(payload.get("path", ""), store=payload.get("store_id"))
            _emit(json.dumps({"ok": True, **result}, ensure_ascii=False))
            return

        if args.command == "persona":
            result = store.read_persona(store=payload.get("store_id"))
            _emit(json.dumps({"ok": True, **result}, ensure_ascii=False))
            return

        if args.command == "inject":
            text = store.build_injection(
                session_id=payload.get("session_id"),
                project_store_id=payload.get("project_store_id"),
                query=payload.get("query", ""),
                include_persona=bool(payload.get("include_persona", False)),
                persona_id=(str(payload.get("persona_id") or "").strip() or None),
                user_label=payload.get("user_label"),
                assistant_label=payload.get("assistant_label"),
            )
            # scope 库手记注入（include_notes=true）：置顶条目全量 + 关键词命中若干条，
            # 追加在原有 L3/L2/L1 内容之后；解析不到 scope 库或没有内容时不追加、不报错
            # ——手记是增量信息，不能让它影响整轮注入。
            if payload.get("include_notes"):
                try:
                    from runtime import memory_service as msvc
                    from runtime import notes as notes_mod
                    scope = str(payload.get("scope") or "").strip()
                    persona_id_n = str(payload.get("persona_id") or "").strip()
                    store_id_n = str(payload.get("project_store_id")
                                     or payload.get("storeId")
                                     or payload.get("store_id") or "").strip()
                    if scope == "persona":
                        _rec, sdir = msvc.resolve_scope(root, "persona", persona_id=persona_id_n)
                    else:
                        _rec, sdir = msvc.resolve_scope(root, "project", store_id=store_id_n)
                    extra = notes_mod.scope_notes_injection(sdir, query=payload.get("query", ""))
                    if extra:
                        text = (text + "\n\n" + extra) if text else extra
                except Exception as exc:
                    print("[inject] scope 手记注入跳过：%s: %s"
                          % (type(exc).__name__, exc), file=sys.stderr, flush=True)
            act_text = _activity_injection(ms, store, payload)
            if act_text:
                text = (text + "\n\n" + act_text) if text else act_text
            _emit(json.dumps({"ok": True, "text": text, "result": text}, ensure_ascii=False))
            return

        if args.command == "search":
            out = _command_search(ms, store, payload)
            _emit(json.dumps(out, ensure_ascii=False))
            return

        if args.command == "activity":
            if any(k in payload for k in ("summary", "key_quotes", "open_items", "closed")):
                _gate()
            out = _command_activity(ms, store, payload)
            _emit(json.dumps(out, ensure_ascii=False))
            return

        if args.command == "rename":
            _gate()
            session_id = payload.get("session_id")
            old_name = ""
            store_id = payload.get("storeId", payload.get("store_id"))
            target = store_id or payload.get("store")
            if session_id and not target:
                state = store.session_state(session_id)
                project_id = (state.get("session") or {}).get("project_store_id")
                if not project_id:
                    _fail("这个会话还没绑定项目记忆库")
                store_id = project_id
                target = project_id
            if target:
                try:
                    old_name = store.get_store(target).get("name", "")
                except Exception:
                    old_name = ""
            record = store.rename_store(
                payload.get("newName", payload.get("new_name", payload.get("name", ""))),
                store=payload.get("store"),
                store_id=store_id,
            )
            _emit(json.dumps({
                "ok": True, "renamed": True, "store": record,
                "id": record.get("id"), "name": record.get("name"),
                "previous_name": old_name or (record.get("previous_names") or [""])[-1],
            }, ensure_ascii=False))
            return

        if args.command == "append":
            _gate()
            event = payload.get("event")
            result = store.append_session_event(payload.get("session_id", ""), event)
            _emit(json.dumps({"ok": True, **result}, ensure_ascii=False))
            return

        if args.command == "remember":
            _gate()
            target = payload.get("storeId", payload.get("store_id", payload.get("store", "")))
            if not target and payload.get("session_id"):
                target = (store.session_state(payload.get("session_id")).get("session") or {}).get("project_store_id") or ""
            # 证据由服务端核对：只有确实出现在本会话用户消息里的原文才回填 ev_refs；
            # 模型自报的 evidence_refs 一律不采信。
            ev_text = str(payload.get("evidence_text") or "")
            ev_refs = []
            if ev_text.strip() and payload.get("session_id"):
                hit = store.find_user_quote_event(payload.get("session_id"), ev_text)
                if hit and hit.get("id"):
                    ev_refs = [hit["id"]]
            entry = store.remember_project(
                target,
                payload.get("content", ""),
                keywords=payload.get("keywords"),
                topic=payload.get("topic", ""),
                author=payload.get("author", ""),
                session_id=payload.get("session_id"),
                request_id=payload.get("request_id"),
                evidence_refs=ev_refs,
                evidence_text=ev_text,
                explicit_user_request=bool(payload.get("explicit_user_request")),
                candidate_mode=_strict_mode(),
            )
            _emit(json.dumps({"ok": True, "entry": entry, "id": entry.get("id"),
                              "status": entry.get("status")}, ensure_ascii=False))
            return

        def _target_store():
            t = payload.get("storeId", payload.get("store_id", payload.get("store", "")))
            if not t and payload.get("session_id"):
                t = (store.session_state(payload.get("session_id")).get("session") or {}).get("project_store_id") or ""
            return t

        def _approve_reject_lowtrust(target, entry_id, decision, by):
            """approve/reject 的补充路径：存储层同名方法只处理 candidate，
            派生条目（status=derived 或 needs_review=true）在此读取 L2 后原子改写。
            approve 置为 active 并记录 user_approved（只有人工操作可标 trusted）；
            reject 置为 rejected。"""
            entry_id = str(entry_id or "").strip()
            if not entry_id:
                raise ValueError("缺少条目 id")
            with ms._StoreLock(store.root):
                reg = store._load_registry_unlocked()
                record, store_dir = store._project_dir(reg, target)
                l2_path = store_dir / "L2_long_term.json"
                l2 = ms._read_json_strict(l2_path, [])
                if not isinstance(l2, list):
                    raise ms.MemoryCorruptError(
                        "L2_long_term.json 结构无效，已拒绝写入并保留原件：%s" % l2_path)
                entry = None
                for e in l2:
                    if isinstance(e, dict) and e.get("id") == entry_id:
                        entry = e
                        break
                if entry is None:
                    raise KeyError("没有这条项目记忆：%s" % entry_id)
                now = ms._now_iso()
                status = entry.get("status")
                low_trust = (status in ("candidate", "derived")
                             or bool(entry.get("needs_review")))
                if decision == "approve":
                    if status == "active" and ms.admission.is_trusted_entry(entry):
                        return dict(entry, duplicate=True)
                    if status == "rejected":
                        raise ValueError("已驳回的条目不能批准：%s" % entry_id)
                    if not low_trust:
                        raise ValueError("只有候选/待审记忆可以批准：%s" % entry_id)
                    entry["status"] = "active"
                    entry["admission_decision"] = "user_approved"
                    entry["admission_reason"] = "user_approved"
                    entry["trust"] = "high"
                    entry["derived"] = False
                    entry["needs_review"] = False
                    entry["approved_by"] = str(by or "user")
                    entry["approved_at"] = now
                else:
                    if status == "rejected":
                        return dict(entry, duplicate=True)
                    if not low_trust:
                        raise ValueError("只能驳回候选/待审记忆：%s" % entry_id)
                    entry["status"] = "rejected"
                    entry["admission_decision"] = "rejected"
                    entry["admission_reason"] = "user_rejected"
                    entry["needs_review"] = False
                    entry["rejected_by"] = str(by or "user")
                    entry["rejected_at"] = now
                entry["updated_at"] = now
                ms._atomic_write_json(l2_path, l2)
                record["updated_at"] = now
                store._save_registry_unlocked(reg)
                return dict(entry)

        def _decide_entry(decision):
            """approve/reject 共用入口：先走存储层的候选条目路径，
            候选范围之外（派生 / 待审）的条目由 _approve_reject_lowtrust 处理。"""
            _gate()
            target = _target_store()
            entry_id = payload.get("id", "")
            by = payload.get("by", "user")
            try:
                if decision == "approve":
                    return store.approve_project_entry(target, entry_id, by=by)
                return store.reject_project_entry(target, entry_id, by=by)
            except (ValueError, KeyError) as exc:
                msg = str(exc)
                if "只有候选记忆可以批准" in msg or "只能驳回候选记忆" in msg:
                    return _approve_reject_lowtrust(target, entry_id, decision, by)
                raise

        if args.command == "approve":
            entry = _decide_entry("approve")
            _emit(json.dumps({"ok": True, "entry": entry, "id": entry.get("id")}, ensure_ascii=False))
            return

        if args.command == "reject":
            entry = _decide_entry("reject")
            _emit(json.dumps({"ok": True, "entry": entry, "id": entry.get("id")}, ensure_ascii=False))
            return

        if args.command == "candidates":
            entries = store.list_project_candidates(_target_store())
            _emit(json.dumps({"ok": True, "entries": entries, "hits": entries}, ensure_ascii=False))
            return

        if args.command == "derived_list":
            """低信任/待审列表：status in (candidate, derived) 或 needs_review=true。"""
            target = _target_store()
            with ms._StoreLock(store.root):
                reg = store._load_registry_unlocked()
                record, store_dir = store._project_dir(reg, target)
                l2 = ms._read_json_strict(store_dir / "L2_long_term.json", [])
            if not isinstance(l2, list):
                raise ms.MemoryCorruptError(
                    "L2_long_term.json 结构无效：%s" % (store_dir / "L2_long_term.json"))
            from runtime import memory_admission as _ma
            entries = [e for e in l2
                       if isinstance(e, dict) and _ma.is_low_trust_entry(e)]
            _emit(json.dumps({"ok": True, "entries": entries, "hits": entries}, ensure_ascii=False))
            return

        if args.command == "recover":
            result = store.recover(payload.get("store"))
            _emit(json.dumps(result, ensure_ascii=False))
            return

        if args.command == "l3_get":
            result = store.get_l3(_target_store())
            result.update({"ok": True, "dataRoot": _data_root(), "strictMode": _strict_mode()})
            _emit(json.dumps(result, ensure_ascii=False))
            return

        if args.command == "l3_update":
            _gate()
            patch = {k: payload[k] for k in ("identity", "tone", "rules", "facts") if k in payload}
            result = store.update_l3(_target_store(), patch, by=payload.get("by", "user"),
                                     reason=payload.get("reason", ""))
            result.update({"ok": True})
            _emit(json.dumps(result, ensure_ascii=False))
            return

        if args.command == "l3_propose":
            _gate()
            fields = payload.get("fields")
            if not isinstance(fields, dict):
                fields = {k: payload[k] for k in ("identity", "tone", "rules", "facts") if k in payload}
            proposal = store.propose_l3(_target_store(), fields, reason=payload.get("reason", ""),
                                        author=payload.get("author", "agent"),
                                        request_id=payload.get("request_id", ""))
            _emit(json.dumps({"ok": True, "proposal": proposal, "id": proposal.get("id"),
                              "status": proposal.get("status")}, ensure_ascii=False))
            return

        if args.command == "l3_proposals":
            proposals = store.list_l3_proposals(_target_store(), status=payload.get("status"))
            _emit(json.dumps({"ok": True, "proposals": proposals}, ensure_ascii=False))
            return

        if args.command == "l3_decide":
            _gate()
            proposal = store.decide_l3_proposal(_target_store(), payload.get("id", ""),
                                                payload.get("decision", ""), by=payload.get("by", "user"))
            _emit(json.dumps({"ok": True, "proposal": proposal, "L3": store.get_l3(_target_store())["L3"]},
                             ensure_ascii=False))
            return

        if args.command in ("tool_prompts", "tool_prompts_save",
                            "tool_prompts_restore", "tool_prompts_history"):
            if args.command in ("tool_prompts_save", "tool_prompts_restore"):
                _gate()
            svc, record = _record_service()
            if args.command == "tool_prompts":
                result = svc.tool_prompts()
            elif args.command == "tool_prompts_save":
                result = svc.save_tool_prompt(
                    payload.get("tool", ""),
                    md=payload.get("md") if "md" in payload else None,
                    title=payload.get("title") if "title" in payload else None,
                    enabled=payload.get("enabled") if "enabled" in payload else None,
                )
            elif args.command == "tool_prompts_restore":
                result = svc.restore_tool_prompt(payload.get("tool", ""))
            else:
                result = svc.tool_prompt_history(payload.get("tool", ""))
            _emit(json.dumps({"ok": True, **result}, ensure_ascii=False))
            return

        if args.command == "record":
            _gate()
            svc, record = _record_service()
            tool = str(payload.get("tool") or "").strip()
            if tool == "note":
                result = svc.record_note(payload.get("text", payload.get("content", "")),
                                         date=payload.get("date"), slot=payload.get("slot"))
                entry = result.pop("entry")
                out = {"ok": True, "tool": "note", "entry": entry}
            elif tool == "summary":
                result = svc.record_summary(payload.get("content", payload.get("text", "")),
                                            keywords=payload.get("keywords"),
                                            topic=payload.get("topic", ""),
                                            session_id=payload.get("session_id", ""),
                                            request_id=payload.get("request_id", ""))
                entry = result.pop("entry")
                out = {"ok": True, "tool": "summary", "entry": entry,
                       "id": entry.get("id"), "status": entry.get("status")}
            elif tool == "notebook":
                result = svc.record_notebook(payload.get("content", payload.get("text", "")),
                                             summary=payload.get("summary", ""),
                                             keywords=payload.get("keywords"),
                                             entry_type=payload.get("type", ""),
                                             source=payload.get("source", "self"),
                                             citation=payload.get("citation", ""),
                                             pinned=bool(payload.get("pinned", False)))
                entry = result.pop("entry")
                out = {"ok": True, "tool": "notebook", "entry": entry}
            elif tool in ("preface", "profile", "rules"):
                result = svc.record_anchor_proposal(
                    tool, payload.get("content", ""),
                    reason=payload.get("reason", ""),
                    request_id=payload.get("request_id", ""))
                proposal = result.pop("proposal")
                out = {"ok": True, "tool": tool, "proposal": proposal,
                       "id": proposal.get("id"), "status": proposal.get("status")}
            else:
                _fail("未知工具：%s（record.tool 只支持 note/summary/notebook/preface/profile/rules）" % tool)
            out.update(result)
            _emit(json.dumps(out, ensure_ascii=False))
            return

        if args.command == "anchor_proposals":
            svc, record = _record_service()
            result = svc.anchor_proposals(status=payload.get("status"))
            _emit(json.dumps({"ok": True, **result}, ensure_ascii=False))
            return

        if args.command == "anchor_proposals_decide":
            _gate()
            svc, record = _record_service()
            result = svc.decide_anchor_proposal(payload.get("id", ""), payload.get("decision", ""))
            _emit(json.dumps({"ok": True, **result}, ensure_ascii=False))
            return

        if args.command in ("notes", "annotate"):
            if args.command == "annotate":
                _gate()
            svc, record = _record_service()
            if args.command == "notes":
                result = svc.read_notes(query=payload.get("query", ""),
                                        part=payload.get("part", "all"),
                                        limit=payload.get("limit", 20))
                out = {"ok": True, "entries": result.get("entries", []),
                       "pinned": result.get("pinned", []), "text": result.get("text", "")}
            else:
                result = svc.annotate_note(
                    text=payload.get("text", payload.get("note", "")),
                    ref=payload.get("ref", payload.get("entry_id", "")),
                    line_no=payload.get("line_no"))
                out = {"ok": True, "message": result.get("message", "")}
            out["scope"] = record
            out["store"] = record.get("id")
            _emit(json.dumps(out, ensure_ascii=False))
            return

        if args.command in ("timeline_skeleton", "timeline_month", "timeline_search"):
            svc, record = _record_service()
            if args.command == "timeline_skeleton":
                result = svc.timeline_skeleton(today=payload.get("today"))
            elif args.command == "timeline_month":
                result = svc.timeline_month(month=payload.get("month", ""))
            else:
                result = svc.search_timeline(
                    payload.get("query", ""),
                    start=payload.get("start"),
                    end=payload.get("end"),
                    limit=payload.get("limit", 20))
            _emit(json.dumps({"ok": True, "text": result.get("text", ""),
                              "scope": record, "store": record.get("id")}, ensure_ascii=False))
            return

        if args.command == "recall":
            target = payload.get("storeId", payload.get("store_id", payload.get("store", "")))
            if not target and payload.get("session_id"):
                target = (store.session_state(payload.get("session_id")).get("session") or {}).get("project_store_id") or ""
            result = store.recall_project(
                target,
                query=payload.get("query", ""),
                limit=payload.get("limit", 5),
            )
            entries = result.get("entries", [])
            _emit(json.dumps({"ok": True, "hits": entries, **result}, ensure_ascii=False))
            return

        if args.command == "read":
            target = payload.get("storeId", payload.get("store_id", payload.get("store", "")))
            if not target and payload.get("session_id"):
                target = (store.session_state(payload.get("session_id")).get("session") or {}).get("project_store_id") or ""
            result = store.read_project(target)
            _emit(json.dumps({"ok": True, **result}, ensure_ascii=False))
            return

        _fail("未知命令：%s" % args.command)
    except (KeyError, ValueError, TimeoutError) as exc:
        _fail(str(exc))
    except Exception as exc:
        _fail("%s: %s" % (type(exc).__name__, exc))


if __name__ == "__main__":
    main()
