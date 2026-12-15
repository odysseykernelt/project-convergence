# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.conv_core —— convergence 内核落地件（M3 迁移 §4.5）。

来源：C:\\project-convergence\\core\\（自家原型，37 用例全绿；spec/03-core-slot.md、
spec/01-l0-event-log.md）。本模块按 AGENT 底线做了两处显式适配，其余逐字保留：

  适配①（M3a）：new_id 随机段从 token_hex(3)=6 位提升到 token_hex(5)=10 位——
      方案底线「ID ≥10 位 hex」（4 位实测 1000 块撞 6 个）；规范原文的 6 位是
      雏形期占位，AGENT 侧按底线收紧。
  适配②（M3a）：新增 EventLog 适配层（canonical_bytes/record_hash/tail_guard_jsonl/
      verify_chain）——AGENT 采用 legacy 双文件镜像方案（L0_ledger.jsonl 真相源不动 +
      L0_events.jsonl 带链影子），链根锚定 legacy 尾行 sha256，与内核「单文件全链」
      的差异是迁移期刻意保守化，验收通过后才谈切换。

M3c 曾用 CoreSlot：L3 双写镜像容器（legacy L3_core.json 一直是真相源）。
2026-11-29 按 P17 到期裁定撤回双写接线，本模块按裁定保留存档：CoreSlot 类不再被
任何运行路径调用（仅 tools/smoke_m3c.py 对类本身做单元冒烟）；M3a/M3b 仍在用
EventLog 适配层与 ids。
"""
import datetime
import hashlib
import json
import os
import secrets
import shutil


# ===================== EventLog（spec/01，M3a） =====================
# legacy L0_ledger.jsonl（{role,content,ts} 裸行）仍是唯一真相源；带 ID+哈希链的
# 新记录镜像进 L0_events.jsonl（schema/01 全字段）。链锚：首条带链记录的 prev_hash
# = legacy 文件最后一完整行的 sha256（链根 visibly 长在旧库尾巴上，可对账）。

GENESIS = "0" * 64


def canonical_bytes(record: dict) -> bytes:
    """spec/01 §4：canonical bytes = 键排序 + 紧凑分隔符 + UTF-8。
    所有实现必须逐字节一致，哈希才可比对。"""
    return json.dumps(record, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def record_hash(record: dict) -> str:
    """对不含 hash 字段的记录做 sha256——调用方先把 prev_hash 放进记录、hash 字段留空再调。"""
    return hashlib.sha256(canonical_bytes(record)).hexdigest()


def tail_guard_jsonl(path: str) -> dict:
    """JSONL 尾行防护（pitfalls #33）：检查尾行完整性，返回诊断 dict。
    三态：
      尾行完整（\n 结尾且最后完整行是合法 JSON）→ 原样放行；
      尾行只是缺结尾换行但本身是完整 JSON → 补一个换行放行（不截断，防误杀）；
      尾部是残缺半行 → 坏尾段备份 .corrupt-<ts> + 截到最后一行边界 + 复核 + 告警不拒启动。
    返回 {"ok", "last_line", "last_obj", "last_raw_sha", "repaired",
          "truncated_bytes", "error"}。
    last_raw_sha = 最后一完整行的字节 sha256（M3a 用它做新链的 legacy 锚）。"""
    res = {"ok": True, "last_line": None, "last_obj": None, "last_raw_sha": "",
           "repaired": False, "truncated_bytes": 0, "error": ""}
    if not os.path.exists(path):
        return res
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        res["ok"] = False
        res["error"] = str(e)
        return res
    if not data:
        return res
    if not data.endswith(b"\n"):
        cut = data.rfind(b"\n")
        tail_text = data[cut + 1:].decode("utf-8", "replace")
        try:
            json.loads(tail_text)   # 完整 JSON 只是缺结尾换行 → 补换行，不截断
            with open(path, "ab") as f:
                f.write(b"\n")
            data += b"\n"
            res["repaired"] = True
        except Exception:
            stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            bak = f"{path}.corrupt-{stamp}"
            try:
                with open(bak, "wb") as f:
                    f.write(data[cut + 1:])
                with open(path, "r+b") as f:
                    f.truncate(cut + 1)
            except OSError as e:
                res["ok"] = False
                res["error"] = f"坏尾段备份/截断失败: {e}"
                return res
            # 截断后复核边界：重读确认
            with open(path, "rb") as f:
                check = f.read()
            if len(check) != cut + 1:
                res["ok"] = False
                res["error"] = "截断复核失败，长度不符"
                return res
            res["repaired"] = True
            res["truncated_bytes"] = len(data) - (cut + 1)
            data = check
    lines = data.rstrip(b"\n").split(b"\n")
    last_raw = lines[-1] if lines else b""
    res["last_line"] = last_raw.decode("utf-8", "replace")
    res["last_raw_sha"] = hashlib.sha256(last_raw).hexdigest()
    try:
        res["last_obj"] = json.loads(res["last_line"])
    except Exception:
        res["ok"] = False
        res["error"] = "最后完整行 JSON 解析失败"
    return res


def verify_chain(path: str):
    """全链校验（spec/01 §5）：返回第一个坏记录 {"broken_id","line_no","why"}，完好返回 None。
    无 hash 字段的行（legacy 段）跳过；hash 与内容不符或 prev_hash 断链即报。
    全文件 O(n) 扫描——校验工具用，不在每轮热路径上。"""
    if not os.path.exists(path):
        return None
    prev = None
    with open(path, "r", encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                return {"broken_id": None, "line_no": ln, "why": "json_parse"}
            if not isinstance(rec, dict) or "hash" not in rec:
                continue
            body = {k: v for k, v in rec.items() if k != "hash"}
            if record_hash(body) != rec["hash"]:
                return {"broken_id": rec.get("id"), "line_no": ln, "why": "hash_mismatch"}
            if prev is not None and rec.get("prev_hash") != prev:
                return {"broken_id": rec.get("id"), "line_no": ln, "why": "prev_hash_break"}
            prev = rec["hash"]
    return None


# ===================== 启动链自检（M3a 适配，2026-11-30 批） =====================
# verify_chain 只报第一个断点——登记断点（方案 B：L0_events.jsonl 第 581 行）之后
# 若再出新断点会被遮蔽。启动自检需要「全量扫描 + 登记豁免」：scan_chain_breaks
# 收集全部断点，startup_chain_report 分类。两函数只依赖标准库，内核保持可独立。

# 登记为永久已知边界的断点（键=文件名，值={行号: 断点类型}）。
# L0_events 第 581 行：M3a 断点修复（2026-11-29）开发者裁定方案 B——原行含随机 id
# 逐字节不可复原，末尾补录新链；此行 prev_hash 指向已不在文件里的行，断点永久保留。
KNOWN_CHAIN_BREAKS = {
    "L0_events.jsonl": {581: "prev_hash_break"},
}


def scan_chain_breaks(path: str) -> list:
    """全链扫描，返回所有断点 [{"broken_id","line_no","why"}]（verify_chain 只报第一个）。
    与 verify_chain 的差异：①收集全部断点而非首报即返；②断点后以声明 hash 续扫，
    内容被改/断链不产生连锁误报。legacy 段（无 hash 字段）跳过。只读，校验用。"""
    if not os.path.exists(path):
        return []
    breaks = []
    prev = None
    with open(path, "r", encoding="utf-8") as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                breaks.append({"broken_id": None, "line_no": ln, "why": "json_parse"})
                continue
            if not isinstance(rec, dict) or "hash" not in rec:
                continue
            body = {k: v for k, v in rec.items() if k != "hash"}
            if record_hash(body) != rec["hash"]:
                breaks.append({"broken_id": rec.get("id"), "line_no": ln, "why": "hash_mismatch"})
            elif prev is not None and rec.get("prev_hash") != prev:
                breaks.append({"broken_id": rec.get("id"), "line_no": ln, "why": "prev_hash_break"})
            prev = rec["hash"]   # 以声明 hash 续扫：旧记录被改时后续记录的 prev_hash 仍对声明值成链
    return breaks


def startup_chain_report(path: str, known: dict = None) -> dict:
    """启动自检报告：全量扫描 + 登记断点豁免 + 新断点分类。
    known: {行号: why}（调用方按文件名从 KNOWN_CHAIN_BREAKS 取）。
    返回 {"ok": 新断点为零, "known": 已豁免断点, "new": 新断点, "lines": 总行数}。
    只读零落盘，不拒启动——断点的危害是「静默」，不是存在。"""
    known = known or {}
    breaks = scan_chain_breaks(path)
    known_hits, new = [], []
    for b in breaks:
        (known_hits if known.get(b["line_no"]) == b["why"] else new).append(b)
    lines = 0
    if os.path.exists(path):
        with open(path, "rb") as f:
            lines = sum(1 for _ in f)
    return {"ok": not new, "known": known_hits, "new": new, "lines": lines}


# ===================== 稳定 ID（spec/01 §3，适配①见文件头） =====================

def new_id(prefix: str, now: datetime.datetime = None) -> str:
    """生成形如 l0_20261110_231500_<10位hex> 的稳定 ID。

    时间只用于人眼可读与粗排序；身份靠随机段保证唯一（10 位 hex）。
    ID 一经分配永不改变：移动文件、重建索引、重新排序都不影响 ID。
    """
    now = now or datetime.datetime.now()
    return "%s_%s_%s" % (prefix, now.strftime("%Y%m%d_%H%M%S"), secrets.token_hex(5))


def now_iso() -> str:
    """本地时间 + 时区偏移，如 2026-11-10T23:15:00+08:00"""
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# ===================== CoreSlot（spec/03，M0 rewrite-only） =====================

class CoreSlotError(Exception):
    """写入被拒绝（容量、无变化、碎片追加、版本冲突）"""


class CoreSlot:
    """容量受限、整篇读写、rewrite-only 的核心槽位。

    三条性质（spec/03 §1）：
      1. 全量读：read() 永远返回完整内容，不支持局部读/分页读；
      2. 容量受限：超限写入被拒（不静默截断）；
      3. 可追溯：每次成功写入都归档旧版本（保留最近 keep_versions 份）。
    """

    def __init__(self, root: str, name: str, capacity_chars: int,
                 policy: str = "rewrite-only", keep_versions: int = 20):
        self.root = root
        self.name = name
        self.capacity_chars = int(capacity_chars)
        self.policy = policy
        self.keep_versions = keep_versions
        self.dir = os.path.join(root, name.replace(".", os.sep))
        self.current_path = os.path.join(self.dir, "current.txt")
        self.meta_path = os.path.join(self.dir, "meta.json")
        self.archive_dir = os.path.join(self.dir, "archive")
        os.makedirs(self.archive_dir, exist_ok=True)

    # ---------- 读 ----------

    def read(self) -> dict:
        content = ""
        if os.path.exists(self.current_path):
            with open(self.current_path, "r", encoding="utf-8") as f:
                content = f.read()
        meta = self._load_meta()
        return {
            "content": content,
            "version": meta.get("version", 0),
            "updated_at": meta.get("updated_at"),
            "sha256": meta.get("sha256"),
            "capacity": self.capacity_chars,
            "policy": self.policy,
        }

    def _load_meta(self) -> dict:
        if not os.path.exists(self.meta_path):
            return {}
        with open(self.meta_path, "r", encoding="utf-8") as f:
            try:
                return json.load(f)
            except json.JSONDecodeError:
                return {}

    # ---------- 写 ----------

    def write(self, content: str, actor: str, reason: str = "",
              base_version: int = None) -> dict:
        if self.policy != "rewrite-only":
            raise CoreSlotError("M0 仅实现 rewrite-only，当前策略：%s" % self.policy)

        content = content or ""
        current = self.read()

        if len(content) > self.capacity_chars:
            raise CoreSlotError(
                "超出容量：当前 %d 字，上限 %d 字，请先删减"
                % (len(content), self.capacity_chars))

        old = current["content"]
        if content == old:
            raise CoreSlotError("内容无变化，拒绝写入")

        # 碎片追加检测：旧内容是新内容的前缀且更长
        if old and content.startswith(old) and len(content) > len(old):
            raise CoreSlotError(
                "rewrite-only 槽位禁止碎片追加，请整篇重写（不是把新内容接在旧内容后面）")

        if base_version is not None and base_version != current["version"]:
            raise CoreSlotError(
                "版本冲突：期望基于 v%d，当前 v%d"
                % (base_version, current["version"]))

        # 1) 先归档旧版
        archived = None
        if old:
            archived = self._archive(current["version"], current["updated_at"])

        # 2) 原子写新正文
        self._atomic_write(self.current_path, content)

        # 3) 最后更新 meta（保证不会出现 meta 领先于正文）
        new_version = current["version"] + 1
        meta = {
            "version": new_version,
            "updated_at": now_iso(),
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "actor": actor,
            "reason": reason,
            "capacity": self.capacity_chars,
            "policy": self.policy,
            "archived": archived,
            "length": len(content),
        }
        self._atomic_write(self.meta_path,
                           json.dumps(meta, ensure_ascii=False, indent=2))
        self._prune_archive()
        return {"version": new_version, "archived": archived, "length": len(content)}

    def _archive(self, version: int, updated_at: str) -> str:
        stamp = (updated_at or now_iso()).replace(":", "").replace("-", "")[:15]
        name = "%04d_%s.txt" % (version, stamp)
        dest = os.path.join(self.archive_dir, name)
        if os.path.exists(self.current_path):
            shutil.copy2(self.current_path, dest)
        return os.path.join("archive", name)

    def _prune_archive(self) -> None:
        files = sorted(f for f in os.listdir(self.archive_dir) if f.endswith(".txt"))
        for f in files[:-self.keep_versions] if len(files) > self.keep_versions else []:
            try:
                os.remove(os.path.join(self.archive_dir, f))
            except OSError:
                pass

    def _atomic_write(self, path: str, text: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    # ---------- 历史 ----------

    def history(self, limit: int = 10) -> list:
        """列出最近若干版的元信息（不读正文）。"""
        cur = self.read()
        out = []
        files = sorted((f for f in os.listdir(self.archive_dir) if f.endswith(".txt")),
                       reverse=True)
        for f in files[:max(0, limit - 1)]:
            ver = int(f.split("_", 1)[0]) if f.split("_", 1)[0].isdigit() else 0
            out.append({"version": ver, "archived": os.path.join("archive", f)})
        if cur["version"]:
            out.insert(0, {"version": cur["version"], "updated_at": cur["updated_at"],
                           "sha256": cur["sha256"], "length": len(cur["content"])})
        return out[:limit]
