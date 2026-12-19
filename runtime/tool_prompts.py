# -*- coding: utf-8 -*-
"""工具提示模板与锚提案的读写；store_dir 由调用方（MemoryService 按 scope 解析）显式传入，本模块不推断路径。
模板覆盖版在 store_dir/tool_prompts/<tool>.md（缺省用内置 default），元数据在 tool_prompts/tools.json，历史版本在 tool_prompts_archive/<tool>/<ts>.md。
锚正文在 store_dir/anchors/agent_<kind>.txt（preface / profile / rules），旧版在 anchors/archive/<kind>/<ts>.txt，提案清单在 store_dir/anchor_proposals.json；主侧 tiered._load_persona_anchor 从 AGENT_MEMORY_DIR 读同名锚文件，两侧靠命名约定互通。"""
import contextlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone

from . import persona
from .config import BJ_TZ
from .logging_sec import log_msg

TOOL_IDS = ("note", "summary", "notebook", "preface", "profile", "rules")

TOOL_TITLES = {
    "note": "随手记",
    "summary": "小结",
    "notebook": "长期笔记",
    "preface": "自述",
    "profile": "人设锚",
    "rules": "守则",
}

TOOL_DESCS = {
    "note": "往 {{NOTEBOOK_NAME}} 私人笔记追加内容（只追加，不覆盖、不重排已有内容）",
    "summary": "对一段交流做一次主观收束（谁说的、我怎么想，不代 {{OWNER_NAME}} 写）",
    "notebook": "向长期笔记本子页追加内容（只追加，不覆盖、不重排已有内容）",
    "preface": "整篇重写自我前言（写你是谁、怎么说话、你的习惯，禁止碎片追加）",
    "profile": "整篇重写人设锚（关于 {{OWNER_NAME}} 的固定事实与分寸，禁止碎片追加）",
    "rules": "整篇重写守则（操作纪律与约定，禁止碎片追加）",
}

ANCHOR_KINDS = ("preface", "profile", "rules")

_MD_WARN_CHARS = 4000
_TITLE_MAX = 30

_PLACEHOLDER_RE = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")

_DEFAULT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tool_prompts", "default")


def default_md(tool: str) -> str:
    """读取内置默认模板 runtime/tool_prompts/default/<tool>.md；工具名未登记时抛 ValueError。"""
    if tool not in TOOL_IDS:
        raise ValueError("未知工具：%s" % tool)
    with open(os.path.join(_DEFAULT_DIR, tool + ".md"), "r", encoding="utf-8") as f:
        return f.read()


def validate_md(md) -> tuple:
    """校验模板 MD，返回 (clean_md, warning 或 None)。

    非字符串或空内容抛 ValueError；含人格配置未定义的 {{占位符}} 时抛 ValueError；
    超过 4000 字只给 warning，不阻断保存。
    """
    if not isinstance(md, str) or not md.strip():
        raise ValueError("模板不能为空")
    md = md.strip()
    for m in _PLACEHOLDER_RE.finditer(md):
        name = m.group(1)
        if name not in getattr(persona, "_VALUES", {}):
            raise ValueError("未知占位符：{{%s}}" % name)
    warning = None
    if len(md) > _MD_WARN_CHARS:
        warning = "模板 %d 字超过 %d 字，会挤占每轮注入预算，建议精简" % (len(md), _MD_WARN_CHARS)
    return md, warning


def render_md(raw_md: str) -> str:
    """persona.render 的回退包装：渲染失败（未知占位符等）时原样返回，不因模板问题中断服务。"""
    try:
        return persona.render(raw_md)
    except Exception:
        return raw_md


# ---------- 存储路径（全部由 store_dir 推导） ----------

def _prompts_dir(store_dir: str) -> str:
    return os.path.join(store_dir, "tool_prompts")


def _archive_dir(store_dir: str, tool: str) -> str:
    return os.path.join(store_dir, "tool_prompts_archive", tool)


def _md_path(store_dir: str, tool: str) -> str:
    return os.path.join(_prompts_dir(store_dir), tool + ".md")


def _meta_path(store_dir: str) -> str:
    return os.path.join(_prompts_dir(store_dir), "tools.json")


def _anchors_dir(store_dir: str) -> str:
    return os.path.join(store_dir, "anchors")


def anchor_path(store_dir: str, kind: str) -> str:
    return os.path.join(_anchors_dir(store_dir), "agent_%s.txt" % kind)


def _proposals_path(store_dir: str) -> str:
    return os.path.join(store_dir, "anchor_proposals.json")


def _atomic_write(path: str, content: str, backup: bool = True):
    """原子写入文本：临时文件名带进程号与随机后缀，替换前把现有文件备份为 .bak，再 os.replace 落盘。

    backup=False 仅用于从 .bak 恢复写回：此时主文件是已隔离的损坏件，若再复制成 .bak
    会覆盖掉刚用于恢复的有效备份。
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = "%s.tmp-%d-%s" % (path, os.getpid(), uuid.uuid4().hex[:8])
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    try:
        if backup and os.path.exists(path):
            import shutil
            bak = path + ".bak"
            bak_tmp = "%s.tmp-%d-%s" % (bak, os.getpid(), uuid.uuid4().hex[:8])
            try:
                shutil.copyfile(path, bak_tmp)
                os.replace(bak_tmp, bak)
            except OSError:
                try:
                    os.unlink(bak_tmp)
                except OSError:
                    pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


@contextlib.contextmanager
def _file_lock(path: str):
    """跨进程读-改-写锁（仅标准库）：锁文件为 <path>.lock，Windows 用 msvcrt.locking，
    POSIX 用 fcntl.flock；用于保护 tools.json 与 anchor_proposals.json 的并发更新。
    Windows 上等待 300 次（每次 20ms）仍未获得锁时抛 TimeoutError。"""
    lock_path = str(path) + ".lock"
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    f = open(lock_path, "a+b")
    locked = False
    try:
        try:
            import msvcrt
            for _ in range(300):
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(0.02)
            if not locked:
                raise TimeoutError("获取文件锁超时：%s" % lock_path)
        except ImportError:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            locked = True
        yield
    finally:
        if locked:
            try:
                f.seek(0)
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except ImportError:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        f.close()


def _read_json_strict(path, default):
    """严格读 JSON：文件缺失返回 default；损坏时先试 .bak 恢复，损坏件隔离为 .corrupt-<8hex>。

    恢复不了时先隔离原件，再抛 ValueError。不把损坏文件静默当作默认值，避免一次并发写坏
    后把提案或模板清单整库清空。
    """
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        import shutil
        bak = path + ".bak"
        bak_data = None
        if os.path.exists(bak):
            try:
                with open(bak, "r", encoding="utf-8") as f:
                    bak_data = json.load(f)
            except (OSError, ValueError, UnicodeDecodeError):
                bak_data = None
        quarantine = path + ".corrupt-" + uuid.uuid4().hex[:8]
        try:
            shutil.copyfile(path, quarantine)
        except OSError:
            quarantine = ""
        if bak_data is not None:
            # 恢复写回不覆盖 .bak（backup=False）：损坏文件已隔离为 .corrupt-<8hex>，
            # 有效备份保留在 .bak，主文件再次损坏时仍可恢复。
            _atomic_write(path, json.dumps(bak_data, ensure_ascii=False, indent=2),
                          backup=False)
            log_msg("[strict读] %s 损坏（%s），已从 .bak 恢复；损坏件隔离为 %s"
                    % (path, str(exc)[:80], quarantine or "原地"))
            return bak_data
        raise ValueError(
            "JSON 文件损坏，已拒绝按默认值处理并保留原件（隔离为 %s）：%s（%s）"
            % (quarantine or "原地", path, str(exc)[:120]))


def _read_json(path, default):
    """宽容读，失败返回 default；只保留给历史兼容点使用，新代码用 _read_json_strict。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _read_json_list_or_raise(path):
    """严格读列表：文件损坏沿用 _read_json_strict 的恢复与报错，内容不是列表则抛 ValueError。

    写路径（新增提案、裁决）用它，避免把清单重置为空列表后再覆盖。
    """
    data = _read_json_strict(path, [])
    if not isinstance(data, list):
        raise ValueError("JSON 文件结构无效（不是列表），已拒绝写入并保留原件：%s" % path)
    return data


def _now_iso() -> str:
    """返回 UTC 时间戳（带 Z，与 memory_stores.utc_now_iso 一致）；展示时再转北京时间。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------- 模板 CRUD ----------

def _tool_dict(store_dir: str, tool: str, meta: dict) -> dict:
    md_path = _md_path(store_dir, tool)
    has_override = os.path.exists(md_path)
    md = ""
    if has_override:
        try:
            with open(md_path, "r", encoding="utf-8") as f:
                md = f.read()
        except OSError:
            has_override = False
    if not has_override:
        md = default_md(tool)
    overrides = meta.get(tool) or {}
    archive = _archive_dir(store_dir, tool)
    archive_count = 0
    try:
        archive_count = len([n for n in os.listdir(archive) if n.endswith(".md")])
    except OSError:
        pass
    updated_at = ""
    if has_override:
        try:
            updated_at = datetime.fromtimestamp(
                os.path.getmtime(md_path), BJ_TZ).isoformat(timespec="seconds")
        except OSError:
            pass
    return {
        "id": tool,
        "title": str(overrides.get("title") or TOOL_TITLES[tool]),
        "desc": TOOL_DESCS[tool],
        "enabled": bool(overrides.get("enabled", True)),
        "md": md,
        "rendered": render_md(md),
        "isDefault": not has_override,
        "updatedAt": updated_at,
        "archiveCount": archive_count,
    }


def list_tool_prompts(store_dir: str) -> list:
    """按固定顺序返回各工具的模板状态（含渲染后文本）。

    tools.json 走严格读：可用 .bak 恢复则恢复，否则抛错，不静默重置为默认值。
    """
    meta = _read_json_strict(_meta_path(store_dir), {})
    return [_tool_dict(store_dir, t, meta) for t in TOOL_IDS]


def save_tool_prompt(store_dir: str, tool: str, md=None, title=None, enabled=None) -> dict:
    """保存一个工具的模板、标题或开关，返回 {"tool": 工具状态字典, "warning": 字符串或 None}。

    md / title / enabled 传 None 表示该项不变。md 非法（空模板、未知占位符）或标题为空、
    超长时抛 ValueError。已存在模板覆盖版时先归档再写入。元数据读-改-写全程持跨进程文件锁。
    """
    if tool not in TOOL_IDS:
        raise ValueError("未知工具：%s" % tool)
    with _file_lock(_meta_path(store_dir)):
        meta = _read_json_strict(_meta_path(store_dir), {})
        if not isinstance(meta, dict):
            raise ValueError("tools.json 结构无效（不是对象），已拒绝写入并保留原件")
        meta.setdefault(tool, {})
        warning = None
        if md is not None:
            clean, warning = validate_md(md)
            old_path = _md_path(store_dir, tool)
            if os.path.exists(old_path):
                archive_tool_md(store_dir, tool)
            _atomic_write(old_path, clean)
        if title is not None:
            title = str(title).strip()
            if not title:
                raise ValueError("标题不能为空")
            if len(title) > _TITLE_MAX:
                raise ValueError("标题最多 %d 个字" % _TITLE_MAX)
            meta[tool]["title"] = title
        if enabled is not None:
            meta[tool]["enabled"] = bool(enabled)
        _atomic_write(_meta_path(store_dir), json.dumps(meta, ensure_ascii=False, indent=2))
    if warning:
        log_msg("[工具模板] %s 保存成功但 %s" % (tool, warning))
    return {"tool": _tool_dict(store_dir, tool, meta), "warning": warning}


def archive_tool_md(store_dir: str, tool: str):
    """把当前模板覆盖版移动到 tool_prompts_archive/<tool>/<ts>.md；没有覆盖版时不做任何事。"""
    src = _md_path(store_dir, tool)
    if not os.path.exists(src):
        return
    ts = datetime.now(BJ_TZ).strftime("%Y%m%dT%H%M%S")
    dst_dir = _archive_dir(store_dir, tool)
    dst = os.path.join(dst_dir, ts + ".md")
    n = 0
    while os.path.exists(dst):
        n += 1
        dst = os.path.join(dst_dir, "%s_%d.md" % (ts, n))
    os.makedirs(dst_dir, exist_ok=True)
    os.replace(src, dst)


def restore_tool_prompt(store_dir: str, tool: str) -> dict:
    """把某工具模板恢复为内置默认：现有覆盖版先归档再删除，title / enabled 保持不变。"""
    if tool not in TOOL_IDS:
        raise ValueError("未知工具：%s" % tool)
    if os.path.exists(_md_path(store_dir, tool)):
        archive_tool_md(store_dir, tool)
        try:
            os.remove(_md_path(store_dir, tool))
        except OSError:
            pass
    meta = _read_json_strict(_meta_path(store_dir), {})
    return {"tool": _tool_dict(store_dir, tool, meta)}


def tool_prompt_history(store_dir: str, tool: str) -> dict:
    """列出某工具的模板历史版本（新到旧），返回 {"tool", "versions": [{id, savedAt, chars, md}]}。"""
    if tool not in TOOL_IDS:
        raise ValueError("未知工具：%s" % tool)
    versions = []
    archive = _archive_dir(store_dir, tool)
    try:
        names = sorted((n for n in os.listdir(archive) if n.endswith(".md")), reverse=True)
    except OSError:
        names = []
    for name in names:
        path = os.path.join(archive, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                md = f.read()
        except OSError:
            continue
        saved_at = ""
        try:
            saved_at = datetime.fromtimestamp(os.path.getmtime(path), BJ_TZ).isoformat(timespec="seconds")
        except OSError:
            pass
        versions.append({"id": name[:-3], "savedAt": saved_at, "chars": len(md), "md": md})
    return {"tool": tool, "versions": versions}


# ---------- 锚提案 ----------

def list_anchor_proposals(store_dir: str, status=None) -> list:
    """返回提案清单（新到旧）；status 传 pending / approved / rejected 时按状态过滤。
    清单走严格读，损坏时抛错，不静默清空。"""
    proposals = _read_json_strict(_proposals_path(store_dir), [])
    if not isinstance(proposals, list):
        raise ValueError("anchor_proposals.json 结构无效（不是列表）：%s"
                         % _proposals_path(store_dir))
    if status:
        proposals = [p for p in proposals if p.get("status") == status]
    # 新→旧；同一秒内按写入位置倒排（后提交的更新）
    indexed = list(enumerate(proposals))
    indexed.sort(key=lambda pair: (str(pair[1].get("createdAt") or ""), pair[0]),
                 reverse=True)
    return [p for _, p in indexed]


def add_anchor_proposal(store_dir: str, kind: str, content: str,
                        scope: str, reason: str = "", request_id: str = "") -> dict:
    """记录一条锚修改提案（状态 pending），不写锚文件、不落归档；裁决时才校验上限并落盘。
    kind 不在 ANCHOR_KINDS 内时抛 ValueError。"""
    kind = str(kind or "").strip().lower()
    if kind not in ANCHOR_KINDS:
        raise ValueError("未知锚类型：%s（只支持 %s）" % (kind, "/".join(ANCHOR_KINDS)))
    proposal = {
        "id": "prop-" + uuid.uuid4().hex[:10],
        "kind": kind,
        "scope": str(scope or ""),
        "content": str(content or "").strip(),
        "reason": str(reason or "").strip(),
        "status": "pending",
        "createdAt": _now_iso(),
        "createdBy": "agent",
    }
    if request_id:
        proposal["request_id"] = str(request_id)
    # 读-改-写全程持锁；strict 读在损坏或结构异常时直接抛错，
    # 不得把损坏清单当成空列表处理并覆盖整个文件（否则历史提案会被清空）。
    with _file_lock(_proposals_path(store_dir)):
        proposals = _read_json_list_or_raise(_proposals_path(store_dir))
        proposals.append(proposal)
        _atomic_write(_proposals_path(store_dir),
                      json.dumps(proposals, ensure_ascii=False, indent=2))
    log_msg("[锚提案] %s 提交 %s 修改提案 %s" % (scope or "?", kind, proposal["id"]))
    return proposal


def decide_anchor_proposal(store_dir: str, proposal_id: str, decision: str) -> dict:
    """裁决锚提案，返回更新后的提案；decision 只接受 approve 或 reject。

    approve 时先按锚上限校验（超限抛 ValueError 且不落盘），把旧锚归档到
    anchors/archive/<kind>/，再整篇写入 anchors/agent_<kind>.txt；reject 只改状态。
    已处理过的提案与不存在的 id 都抛 ValueError。提案清单读-改-写全程持锁并严格读。
    """
    with _file_lock(_proposals_path(store_dir)):
        proposals = _read_json_list_or_raise(_proposals_path(store_dir))
        target = None
        for p in proposals:
            if p.get("id") == proposal_id:
                target = p
                break
        if target is None:
            raise ValueError("没有这个提案：%s" % proposal_id)
        if target.get("status") != "pending":
            raise ValueError("该提案已处理过（%s）" % target.get("status"))
        decision = str(decision or "").strip().lower()
        if decision == "approve":
            from . import tiered
            ok, error = tiered.validate_anchor(target.get("kind"), target.get("content"))
            if not ok:
                raise ValueError(error)
            kind = target["kind"]
            dst = anchor_path(store_dir, kind)
            if os.path.exists(dst):
                ts = datetime.now(BJ_TZ).strftime("%Y%m%dT%H%M%S")
                arc_dir = os.path.join(_anchors_dir(store_dir), "archive", kind)
                arc = os.path.join(arc_dir, ts + ".txt")
                n = 0
                while os.path.exists(arc):
                    n += 1
                    arc = os.path.join(arc_dir, "%s_%d.txt" % (ts, n))
                os.makedirs(arc_dir, exist_ok=True)
                os.replace(dst, arc)
            _atomic_write(dst, str(target.get("content") or "").strip() + "\n")
            target["status"] = "approved"
        elif decision == "reject":
            target["status"] = "rejected"
        else:
            raise ValueError("decision 只能是 approve 或 reject")
        target["decidedAt"] = _now_iso()
        target["decidedBy"] = "user"
        _atomic_write(_proposals_path(store_dir),
                      json.dumps(proposals, ensure_ascii=False, indent=2))
    log_msg("[锚提案] %s %s → %s" % (proposal_id, target.get("kind"), target["status"]))
    return target
