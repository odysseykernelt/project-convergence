# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.feishu_work —— 飞书办公能力（云文档 / 云盘 / 表格 / 多维表格 / 日历）。

身份：全部走应用身份（tenant_access_token），不需要 OAuth。
边界（2026-12-24 查证官方文档）：
- 文档/表格/多维表格：应用自建的、或用户分享给应用的，能读写。
- 日历：能查指定用户主日历的**忙闲**（freebusy，传 open_id）；能在应用自己的主日历上
  建日程并把用户加成参与人（对方收到邀请）；读不到用户日程的标题内容。

SDK 各版本方法签名漂移较大，这里统一用 requests 直接打 OpenAPI，
tenant token 自己缓存，出错统一翻成人话。

函数体逐行一致，镜像侧仅三处适配：
1) 状态文件改锚 DATA_ROOT/agent_config（运行数据统一落数据根目录）；
2) 凭据仍读项目根目录的 lark_config.json（与 lark_bridge.py 的 LARK_CONFIG_PATH 同一份）；
3) 默认取名的品牌词改为通用文案。
"""
import datetime
import json
import os
import re
import time

import requests

from .config import BJ_TZ, DATA_ROOT
from .logging_sec import log_msg
from .paths import PROJECT_ROOT

# 与 lark_bridge.py 的 LARK_CONFIG_PATH 指向同一份配置（项目根目录下的 lark_config.json）
LARK_CONFIG = os.path.join(PROJECT_ROOT, "lark_config.json")
STATE_PATH = os.path.join(DATA_ROOT, "agent_config", "feishu_work.json")
BASE = "https://open.feishu.cn"

_TOKEN = {"v": "", "exp": 0.0}
_STATE = {}
_CAL = {"primary": ""}
_PARA_KEY = {2: "text", 3: "heading1", 4: "heading2", 5: "heading3"}


# ---------------- 配置 / token / 状态 ----------------
def _lark_cfg() -> dict:
    try:
        with open(LARK_CONFIG, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _state() -> dict:
    global _STATE
    if _STATE:
        return _STATE
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            _STATE = json.load(f) or {}
    except Exception:
        _STATE = {}
    return _STATE


def _state_save() -> bool:
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_STATE, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_PATH)
        return True
    except Exception as e:
        log_msg(f"[飞书办公] 状态写入失败: {e}")
        return False


def _token() -> str:
    if _TOKEN["v"] and time.time() < _TOKEN["exp"]:
        return _TOKEN["v"]
    cfg = _lark_cfg()
    if not (cfg.get("app_id") and cfg.get("app_secret")):
        return ""
    try:
        r = requests.post(f"{BASE}/open-apis/auth/v3/tenant_access_token/internal",
                          json={"app_id": cfg["app_id"], "app_secret": cfg["app_secret"]},
                          timeout=10)
        js = r.json()
    except Exception as e:
        log_msg(f"[飞书办公] 取 tenant token 失败: {e}")
        return ""
    if js.get("code") != 0:
        log_msg(f"[飞书办公] 取 tenant token 被拒: {js.get('code')} {js.get('msg')}")
        return ""
    _TOKEN["v"] = js.get("tenant_access_token", "")
    _TOKEN["exp"] = time.time() + max(60, int(js.get("expire", 7200)) - 300)
    return _TOKEN["v"]


def _default_open_id() -> str:
    ids = _lark_cfg().get("allowed_open_ids") or []
    return ids[0] if ids else ""


def _friendly(code, msg, path="") -> str:
    """把飞书错误码翻成人话，方便她直接转述给用户。"""
    hint = {
        99991672: "应用没开通这个权限",
        99991663: "应用没开通这个权限",
        99991664: "应用没开通这个权限",
        1061004: "文档或表格没共享给应用（把它加应用为协作者）",
        1061005: "没有这份文档的访问权限（需共享给应用）",
        1254040: "多维表格字段名对不上",
        190007: "应用没开机器人能力",
        191002: "没有这个日历的访问权限",
        194002: "没有邀请参与人的权限",
    }.get(code)
    return f"失败（code={code}）：{hint or str(msg)[:160]}"


def _api(method: str, path: str, body=None, params=None, timeout: float = 20) -> tuple:
    """返回 (ok, data 或 人话错误)。"""
    tok = _token()
    if not tok:
        return False, "飞书应用凭据不可用（检查 lark_config.json 的 app_id/app_secret）"
    try:
        r = requests.request(method, BASE + path,
                             headers={"Authorization": f"Bearer {tok}",
                                      "Content-Type": "application/json; charset=utf-8"},
                             json=body, params=params, timeout=timeout)
        js = r.json()
    except Exception as e:
        return False, f"请求飞书失败：{str(e)[:120]}"
    if js.get("code") != 0:
        return False, _friendly(js.get("code"), js.get("msg"), path)
    return True, js.get("data") or {}


# ---------------- 云文档 ----------------
def _id_from_url(text: str, kinds=("docx", "docs", "wiki", "sheets", "base")) -> str:
    """从链接里抠 token；不是链接就原样返回。"""
    s = (text or "").strip()
    m = re.search(r"/(?:%s)/([A-Za-z0-9]+)" % "|".join(kinds), s)
    return m.group(1) if m else s


def _paragraph_blocks(text: str) -> list:
    blocks = []
    for raw in (text or "").split("\n"):
        line = raw.rstrip()
        if not line.strip():
            continue
        if line.startswith("### "):
            bt, content = 5, line[4:]
        elif line.startswith("## "):
            bt, content = 4, line[3:]
        elif line.startswith("# "):
            bt, content = 3, line[2:]
        else:
            bt, content = 2, line
        blocks.append({"block_type": bt,
                       _PARA_KEY[bt]: {"elements": [{"text_run": {"content": content}}],
                                       "style": {}}})
    return blocks


def _share(token: str, doc_type: str) -> str:
    """把文档共享给默认用户，返回一句状态（失败不影响主流程）。"""
    open_id = _default_open_id()
    if not open_id:
        return "未配置共享对象"
    ok, data = _api("POST", f"/open-apis/drive/v1/permissions/{token}/members",
                    body={"member_type": "openid", "member_id": open_id, "perm": "full_access"},
                    params={"type": doc_type})
    if ok:
        return "已共享给你"
    return f"共享失败（{data}）"


def doc_create(title: str, content: str = "", folder_token: str = "") -> tuple:
    st = _state()
    folder = folder_token or st.get("folder_token", "")
    ok, data = _api("POST", "/open-apis/docx/v1/documents",
                    body={"title": title or "未命名文档", "folder_token": folder})
    if not ok:
        return False, f"建文档失败：{data}"
    doc_id = data.get("document", {}).get("document_id", "") or data.get("document_id", "")
    if not doc_id:
        return False, f"建文档返回异常：{str(data)[:120]}"
    written = ""
    if content:
        ok2, msg2 = doc_append(doc_id, content)
        written = "，正文已写入" if ok2 else f"，正文写入失败（{msg2}）"
    share = _share(doc_id, "docx")
    return True, f"已建文档《{title or '未命名文档'}》：{BASE.replace('open.', '')}/docx/{doc_id}（{share}{written}）"


def doc_append(doc_id: str, content: str) -> tuple:
    doc_id = _id_from_url(doc_id)
    blocks = _paragraph_blocks(content)
    if not blocks:
        return False, "没有可写入的内容"
    for i in range(0, len(blocks), 40):
        chunk = blocks[i:i + 40]
        ok, data = _api("POST", f"/open-apis/docx/v1/documents/{doc_id}/blocks/{doc_id}/children",
                        body={"children": chunk, "index": -1})
        if not ok:
            return False, f"写入失败：{data}"
    return True, f"已写入 {len(blocks)} 段"


def doc_read(doc_id: str) -> tuple:
    doc_id = _id_from_url(doc_id)
    ok, data = _api("GET", f"/open-apis/docx/v1/documents/{doc_id}/raw_content")
    if not ok:
        return False, f"读文档失败：{data}"
    text = (data.get("content") or "").strip()
    if not text:
        return True, "文档是空的（或者只有图片/附件）"
    if len(text) > 6000:
        text = text[:6000] + f"\n…（已截断，全文 {len(text)} 字）"
    return True, text


# ---------------- 云盘 ----------------
def drive_mkdir(name: str, parent: str = "") -> tuple:
    st = _state()
    parent = parent or st.get("folder_token", "")
    ok, data = _api("POST", "/open-apis/drive/v1/files/create_folder",
                    body={"name": name or "未命名文件夹", "folder_token": parent})
    if not ok:
        return False, f"建文件夹失败：{data}"
    tok = data.get("token", "")
    if tok:
        st["folder_token"] = tok
        st["folder_name"] = name or "未命名文件夹"
        _state_save()
    return True, f"已建文件夹《{name or '未命名文件夹'}》，之后文档默认放这里（token={tok[:12]}…）"


def drive_list(folder_token: str = "") -> tuple:
    st = _state()
    tok = folder_token or st.get("folder_token", "")
    ok, data = _api("GET", "/open-apis/drive/v1/files",
                    params={"folder_token": tok, "page_size": 50})
    if not ok:
        return False, f"列目录失败：{data}"
    files = data.get("files") or []
    if not files:
        return True, "（空目录）"
    lines = [f"{f.get('name')}（{f.get('type')}）" for f in files[:50]]
    return True, "目录内容：\n" + "\n".join(lines)


# 云盘上传白名单：只允许把运行产物目录里的文件传出，
# 防止 .env / lark_config.json / bot_state.json / http_token 等敏感文件被一句话外传
_UPLOAD_ALLOW_DIRS = ("agent_inbox/files", "agent_space/arts")
_UPLOAD_DENY_NAMES = {".env", "lark_config.json", "bot_state.json", "http_token"}


def _upload_check(path: str) -> tuple:
    """(是否允许, 拒绝原因)：只认运行产物目录下的真实文件。"""
    if not path:
        return False, "没给要上传的文件路径"
    real = os.path.normcase(os.path.realpath(path))
    if not os.path.isfile(real):
        return False, f"找不到文件：{path}"
    name = os.path.basename(real).lower()
    if name in _UPLOAD_DENY_NAMES or name.startswith(".env"):
        return False, f"不允许上传敏感文件：{name}"
    for rel in _UPLOAD_ALLOW_DIRS:
        root = os.path.normcase(os.path.realpath(os.path.join(DATA_ROOT, rel)))
        try:
            if os.path.commonpath([real, root]) == root:
                return True, ""
        except ValueError:      # 不同盘符，直接跳过
            continue
    return False, ("只允许上传运行产物目录内的文件（" + "、".join(_UPLOAD_ALLOW_DIRS)
                   + f"），已拒绝：{path}")


def drive_upload(path: str, folder_token: str = "") -> tuple:
    ok, why = _upload_check(path)
    if not ok:
        log_msg(f"[飞书办公] 拒绝上传: {why}")
        return False, why
    st = _state()
    folder = folder_token or st.get("folder_token", "")
    tok = _token()
    if not tok:
        return False, "飞书应用凭据不可用"
    size = os.path.getsize(path)
    name = os.path.basename(path)
    try:
        with open(path, "rb") as f:
            r = requests.post(f"{BASE}/open-apis/drive/v1/files/upload_all",
                              headers={"Authorization": f"Bearer {tok}"},
                              data={"file_name": name, "parent_type": "explorer",
                                    "parent_node": folder, "size": str(size)},
                              files={"file": (name, f)}, timeout=60)
        js = r.json()
    except Exception as e:
        return False, f"上传失败：{str(e)[:120]}"
    if js.get("code") != 0:
        return False, _friendly(js.get("code"), js.get("msg"))
    return True, f"已上传 {name} 到云空间（file_token={js.get('data', {}).get('file_token', '')[:12]}…）"


# ---------------- 电子表格 ----------------
def sheet_create(title: str, values=None) -> tuple:
    st = _state()
    ok, data = _api("POST", "/open-apis/sheets/v3/spreadsheets",
                    body={"title": title or "未命名表格",
                          "folder_token": st.get("folder_token", "")})
    if not ok:
        return False, f"建表失败：{data}"
    sp = data.get("spreadsheet", {}) or {}
    token = sp.get("spreadsheet_token", "")
    if not token:
        return False, f"建表返回异常：{str(data)[:120]}"
    share = _share(token, "sheet")
    extra = ""
    if values:
        ok2, msg2 = sheet_write(token, "", values)
        extra = "，数据已写入" if ok2 else f"，写数据失败（{msg2}）"
    return True, f"已建表格《{title}》：{BASE.replace('open.', '')}/sheets/{token}（{share}{extra}）"


def _first_sheet_id(token: str) -> str:
    ok, data = _api("GET", f"/open-apis/sheets/v3/spreadsheets/{token}/sheets/query")
    if not ok:
        return ""
    sheets = data.get("sheets") or []
    return sheets[0].get("sheet_id", "") if sheets else ""


def sheet_write(token: str, sheet_id: str, values, start: str = "A1") -> tuple:
    token = _id_from_url(token, ("sheets",))
    if not sheet_id:
        sheet_id = _first_sheet_id(token)
        if not sheet_id:
            return False, "拿不到工作表 ID"
    if not isinstance(values, list) or not values:
        return False, "values 需要是二维数组"
    end_col = ""
    ncol = max(len(r) for r in values if isinstance(r, list)) if values else 0
    if ncol:
        end_col = chr(ord("A") + min(ncol - 1, 25))
    rows = len(values)
    m = re.match(r"([A-Z]+)(\d+)", start or "A1")
    sc, sr = (m.group(1), int(m.group(2))) if m else ("A", 1)
    rng = f"{sheet_id}!{sc}{sr}:{end_col}{sr + rows - 1}"
    ok, data = _api("PUT", f"/open-apis/sheets/v2/spreadsheets/{token}/values",
                    body={"valueRange": {"range": rng, "values": values}})
    if not ok:
        return False, f"写表失败：{data}"
    return True, f"已写入区域 {rng}"


def sheet_read(token: str, sheet_id: str = "", rng: str = "") -> tuple:
    token = _id_from_url(token, ("sheets",))
    if not sheet_id:
        sheet_id = _first_sheet_id(token)
    if not sheet_id:
        return False, "拿不到工作表 ID"
    rng = rng or f"{sheet_id}!A1:F50"
    ok, data = _api("GET", f"/open-apis/sheets/v2/spreadsheets/{token}/values/{rng}")
    if not ok:
        return False, f"读表失败：{data}"
    vals = (data.get("valueRange") or {}).get("values") or []
    if not vals:
        return True, "（这个区域是空的）"
    lines = [" | ".join("" if c is None else str(c) for c in row) for row in vals[:60]]
    return True, f"区域 {rng}：\n" + "\n".join(lines)


# ---------------- 多维表格（素材库） ----------------
_BITABLE_FIELDS = ["名称", "类型", "链接", "标签", "备注", "时间"]


def bitable_create(name: str) -> tuple:
    st = _state()
    ok, data = _api("POST", "/open-apis/bitable/v1/apps",
                    body={"name": name or "未命名素材库",
                          "folder_token": st.get("folder_token", "")})
    if not ok:
        return False, f"建多维表格失败：{data}"
    app = data.get("app", {}) or {}
    app_token = app.get("app_token", "")
    if not app_token:
        return False, f"建表返回异常：{str(data)[:120]}"
    ok2, tdata = _api("GET", f"/open-apis/bitable/v1/apps/{app_token}/tables",
                      params={"page_size": 1})
    tables = (tdata.get("items") or []) if ok2 else []
    table_id = tables[0].get("table_id", "") if tables else ""
    if table_id:
        ok3, fdata = _api("GET", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields")
        fields = (fdata.get("items") or []) if ok3 else []
        if fields:
            first = fields[0]
            _api("PUT", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields/{first.get('field_id')}",
                 body={"field_name": "名称", "type": 1})
            exist = {f.get("field_name") for f in fields}
        else:
            exist = set()
        for fname in _BITABLE_FIELDS[1:]:
            if fname not in exist:
                _api("POST", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
                     body={"field_name": fname, "type": 1})
    st["bitable_app_token"] = app_token
    st["bitable_table_id"] = table_id
    st["bitable_name"] = name or "未命名素材库"
    _state_save()
    share = _share(app_token, "bitable")
    return True, (f"已建素材库《{name or '未命名素材库'}》："
                  f"{BASE.replace('open.', '')}/base/{app_token}（{share}，"
                  f"字段：{'/'.join(_BITABLE_FIELDS)}）")


def bitable_add(records) -> tuple:
    st = _state()
    app_token, table_id = st.get("bitable_app_token", ""), st.get("bitable_table_id", "")
    if not (app_token and table_id):
        return False, "还没建素材库，先让我建一个（feishu_bitable action=create）"
    if isinstance(records, dict):
        records = [records]
    if not isinstance(records, list) or not records:
        return False, "records 需要是非空数组"
    ok_n = 0
    for rec in records[:20]:
        fields = rec.get("fields", rec) if isinstance(rec, dict) else {}
        fields = {k: v for k, v in fields.items() if k in _BITABLE_FIELDS}
        if not fields:
            continue
        ok, data = _api("POST", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                        body={"fields": fields})
        if ok:
            ok_n += 1
        else:
            return False, f"写第 {ok_n + 1} 条失败：{data}"
    return True, f"已记入素材库 {ok_n} 条"


def bitable_query(query: str = "", limit: int = 20) -> tuple:
    st = _state()
    app_token, table_id = st.get("bitable_app_token", ""), st.get("bitable_table_id", "")
    if not (app_token and table_id):
        return False, "还没建素材库"
    ok, data = _api("POST", f"/open-apis/bitable/v1/apps/{app_token}/tables/{table_id}/records/search",
                    body={"page_size": min(100, max(1, int(limit or 20)))},
                    params={"user_id_type": "open_id"})
    if not ok:
        return False, f"查素材库失败：{data}"
    items = data.get("items") or []
    toks = [t.lower() for t in str(query or "").split() if t]
    rows = []
    for it in items:
        fields = it.get("fields") or {}
        blob = " ".join(str(v) for v in fields.values()).lower()
        if toks and not all(t in blob for t in toks):
            continue
        rows.append("｜".join(f"{k}:{v}" for k, v in fields.items() if v))
    if not rows:
        return True, "素材库里没有匹配的记录"
    return True, f"素材库（{len(rows)} 条）：\n" + "\n".join(rows[:30])


# ---------------- 日历 ----------------
def _to_ts(text: str) -> int:
    s = (text or "").strip().replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.datetime.strptime(s, fmt).replace(tzinfo=BJ_TZ).timestamp())
        except Exception:
            continue
    return 0


def _iso(ts: int) -> str:
    """时间戳 → 飞书要的 ISO8601（带 +08:00），freebusy 不接受 "2026-12-30 14:00" 这种。"""
    return datetime.datetime.fromtimestamp(ts, BJ_TZ).strftime("%Y-%m-%dT%H:%M:%S+08:00")


def _primary_calendar() -> str:
    if _CAL["primary"]:
        return _CAL["primary"]
    ok, data = _api("GET", "/open-apis/calendar/v4/calendars/primary")
    if not ok:
        return ""
    _CAL["primary"] = data.get("calendar_id", "")
    return _CAL["primary"]


def cal_freebusy(time_min: str, time_max: str, user_open_id: str = "") -> tuple:
    start, end = _to_ts(time_min), _to_ts(time_max)
    if not (start and end):
        return False, "时间没看懂，请用 2026-12-31 15:00 这种格式"
    uid = user_open_id or _default_open_id()
    if not uid:
        return False, "不知道查谁的日历（没配 open_id）"
    ok, data = _api("POST", "/open-apis/calendar/v4/freebusy/list",
                    body={"time_min": _iso(start), "time_max": _iso(end), "user_id": uid},
                    params={"user_id_type": "open_id"})
    if not ok:
        return False, f"查忙闲失败：{data}"
    busy = data.get("freebusy_list") or []
    if not busy:
        return True, f"{time_min} ~ {time_max} 没有忙碌安排（可以约）"
    lines = []
    for b in busy:
        lines.append(f"忙：{b.get('start_time', '')} → {b.get('end_time', '')}")
    return True, f"{time_min} ~ {time_max} 的忙碌段：\n" + "\n".join(lines)


def cal_create(summary: str, start: str, end: str, description: str = "") -> tuple:
    cal = _primary_calendar()
    if not cal:
        return False, "拿不到应用的主日历（确认应用开了机器人能力）"
    st, et = _to_ts(start), _to_ts(end)
    if not (st and et) or et <= st:
        return False, "时间没看懂，请用 2026-12-31 15:00 这种格式，且结束晚于开始"
    ok, data = _api("POST", f"/open-apis/calendar/v4/calendars/{cal}/events",
                    body={"summary": summary or "未命名日程",
                          "description": description or "",
                          "start_time": {"timestamp": str(st), "timezone": "Asia/Shanghai"},
                          "end_time": {"timestamp": str(et), "timezone": "Asia/Shanghai"},
                          "need_notification": True})
    if not ok:
        return False, f"建日程失败：{data}"
    event = data.get("event", {}) or {}
    event_id = event.get("event_id", "")
    invited = ""
    uid = _default_open_id()
    if event_id and uid:
        ok2, msg2 = _api("POST",
                         f"/open-apis/calendar/v4/calendars/{cal}/events/{event_id}/attendees",
                         body={"attendees": [{"type": "user", "user_id": uid}],
                               "need_notification": True},
                         params={"user_id_type": "open_id"})
        invited = "，已发邀请给你" if ok2 else f"，邀请失败（{msg2}）"
    return True, f"已建日程《{summary}》{start} → {end}（在应用日历上{invited}）"


# ---------------- 工具分发 ----------------
def _as_json(v):
    """模型偶尔把数组/对象写成 JSON 字符串，这里兜一下。"""
    if isinstance(v, str):
        s = v.strip()
        if s[:1] in ("[", "{"):
            try:
                return json.loads(s)
            except Exception:
                return v
    return v


def handle_tool_call(name: str, args: dict) -> str:
    """chatloop 的同步入口：把工具名+参数转成一句人类可读的结果。"""
    a = dict(args or {})
    a["values"] = _as_json(a.get("values"))
    a["records"] = _as_json(a.get("records"))
    try:
        if name == "feishu_doc":
            act = (a.get("action") or "create").lower()
            if act == "create":
                ok, msg = doc_create(a.get("title", ""), a.get("content", ""),
                                     a.get("folder_token", ""))
            elif act == "append":
                ok, msg = doc_append(a.get("doc_id", ""), a.get("content", ""))
            elif act == "read":
                ok, msg = doc_read(a.get("doc_id", ""))
            else:
                ok, msg = False, f"不认识的动作 {act}"
            return ("好：" if ok else "没成：") + msg
        if name == "feishu_drive":
            act = (a.get("action") or "list").lower()
            if act == "mkdir":
                ok, msg = drive_mkdir(a.get("name", ""), a.get("folder_token", ""))
            elif act == "upload":
                ok, msg = drive_upload(a.get("path", ""), a.get("folder_token", ""))
            else:
                ok, msg = drive_list(a.get("folder_token", ""))
            return ("好：" if ok else "没成：") + msg
        if name == "feishu_sheet":
            act = (a.get("action") or "create").lower()
            if act == "create":
                ok, msg = sheet_create(a.get("title", ""), a.get("values"))
            elif act == "write":
                ok, msg = sheet_write(a.get("spreadsheet_token", ""), a.get("sheet_id", ""),
                                      a.get("values"), a.get("start", "A1"))
            else:
                ok, msg = sheet_read(a.get("spreadsheet_token", ""), a.get("sheet_id", ""),
                                     a.get("range", ""))
            return ("好：" if ok else "没成：") + msg
        if name == "feishu_bitable":
            act = (a.get("action") or "query").lower()
            if act == "create":
                ok, msg = bitable_create(a.get("name", ""))
            elif act == "add":
                ok, msg = bitable_add(a.get("records"))
            else:
                ok, msg = bitable_query(a.get("query", ""), a.get("limit", 20))
            return ("好：" if ok else "没成：") + msg
        if name == "feishu_calendar":
            act = (a.get("action") or "freebusy").lower()
            if act == "create":
                ok, msg = cal_create(a.get("summary", ""), a.get("start", ""),
                                     a.get("end", ""), a.get("description", ""))
            else:
                ok, msg = cal_freebusy(a.get("time_min", ""), a.get("time_max", ""),
                                       a.get("user_open_id", ""))
            return ("好：" if ok else "没成：") + msg
        return f"没成：不认识的飞书工具 {name}"
    except Exception as e:
        log_msg(f"[飞书办公] {name} 异常: {e}")
        return f"没成：{str(e)[:160]}"
