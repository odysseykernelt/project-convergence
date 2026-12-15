# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""L1 摘要层：条目校验、合并、注入取舍、压缩触发。见 spec/02-l1-summary.md"""
import datetime
import json
import os
import re

from .anchors import normalize_anchor
from .ids import date_of, new_id, now_iso
from .salience import L1_FILL_FLOOR, l1_keep_always

TEXT_LIMIT = 150
OPEN_ITEM_LIMIT = 120
MAX_PER_DAY = 3
DEFAULT_WINDOW_DAYS = 14

# 触发优先级
P0_TOKEN = "P0"
P1_EVENT = "P1"
P2_COUNT = "P2"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_text(text: str, limit: int = TEXT_LIMIT):
    """压缩到上限；返回 (正文, 是否被截断)。约束写在代码里，不写在提示词里。"""
    text = (text or "").strip()
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def compaction_trigger(token_estimate: int, pending_count: int, event_ended: bool,
                       token_threshold: int = 60000, count_threshold: int = 120):
    """按 P0 > P1 > P2 返回命中的触发标识；都不命中返回 None。"""
    if token_estimate > token_threshold:
        return P0_TOKEN
    if event_ended:
        return P1_EVENT
    if pending_count > count_threshold:
        return P2_COUNT
    return None


class SummaryStore:
    """L1 条目集合。以 (date, slot) 为唯一键，同日同段最多一条。"""

    def __init__(self, path: str, eventlog, history_path: str = None):
        self.path = path
        self.eventlog = eventlog
        base, _ = os.path.splitext(path)
        # 被替换掉的旧摘要不删除，留档可回看（防止反复压缩越压越薄）
        self.history_path = history_path or (base + "_history.jsonl")
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    # ---------- 读写 ----------

    def all(self) -> list:
        if not os.path.exists(self.path):
            return []
        out = []
        with open(self.path, "r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise ValueError("L1 第 %d 行损坏：%s" % (lineno, exc))
        return out

    def get(self, entry_id: str):
        for it in self.all():
            if it.get("id") == entry_id:
                return it
        return None

    def _save(self, items: list) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            for it in items:
                f.write(json.dumps(it, ensure_ascii=False, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    # ---------- 写入 ----------

    def upsert(self, date: str, slot: str, text: str, derived_from: list,
               supersedes: str = None, quotes=None, open_items=None) -> dict:
        """写入或替换一条摘要。

        - derived_from 必须非空且指向真实 L0
        - quotes 必须是来源里的**逐字原话**，防止幻觉被摘要盖章
        - open_items 每条必须带 ref；它们不参与摘要 150 字截断
        """
        if not DATE_RE.match(date or ""):
            raise ValueError("date 必须是 YYYY-MM-DD：%r" % (date,))
        if not derived_from:
            raise ValueError("derived_from 不得为空：没有来源的摘要等于幻觉")
        for rid in derived_from:
            if self.eventlog.get(rid) is None:
                raise ValueError("derived_from 指向不存在的 L0：%s" % rid)

        quotes = self._check_quotes(quotes, derived_from)
        open_items = self._check_open_items(open_items)

        body, truncated = normalize_text(text)
        salience = max(self.eventlog.get(r)["salience"] for r in derived_from)

        items = self.all()
        old = None
        for it in items:
            if it["date"] == date and (it.get("slot") or "") == (slot or ""):
                old = it
                break

        # 每天条目数上限：新键超过 MAX_PER_DAY 时挤掉当天 salience 最低、最旧的一条
        if old is None:
            same_day = [it for it in items if it["date"] == date]
            if len(same_day) >= MAX_PER_DAY:
                victim = min(same_day, key=lambda x: (x["salience"], x["created_at"]))
                self._append_history(victim)
                items.remove(victim)

        entry = {
            "schema_version": 1,
            "id": new_id("l1"),
            "instance": self.eventlog.instance,
            "date": date,
            "slot": slot or "",
            "text": body,
            "salience": salience,
            "derived_from": list(derived_from),
            "quotes": quotes,
            "open_items": open_items,
            "created_at": now_iso(),
            "truncated": truncated,
        }
        if old is not None:
            entry["supersedes"] = old["id"]
            self._append_history(old)
            items.remove(old)

        items.append(entry)
        items.sort(key=lambda x: (x["date"], x.get("slot") or ""))
        self._save(items)
        return entry

    # ---------- 写入前校验（锚） ----------

    def _check_quotes(self, quotes, derived_from: list) -> list:
        """引号锚必须能在来源原文里逐字找到；转述一律拒绝。"""
        out = []
        for raw in quotes or ():
            anchor = normalize_anchor(raw)
            if isinstance(anchor, str):
                anchor = {"kind": "quote", "value": anchor}
            if anchor["kind"] != "quote":
                raise ValueError("quotes 里只接受 quote 锚：%r" % (raw,))

            value = anchor["value"]
            target = anchor.get("target")
            sources = [target] if target else list(derived_from)
            hit = False
            for rid in sources:
                rec = self.eventlog.get(rid)
                if rec is None:
                    raise ValueError("引号锚指向不存在的 L0：%s" % rid)
                if value in (rec.get("content") or ""):
                    hit = True
                    break
            if not hit:
                raise ValueError("原话在来源里找不到，不是逐字引用：%s" % value)
            out.append(anchor)
        return out

    def _check_open_items(self, open_items) -> list:
        """未完成事项必须逐条带 ref——它们最容易被压缩蒸发。"""
        out = []
        for raw in open_items or ():
            if not isinstance(raw, dict) or not raw.get("text"):
                raise ValueError("未完成事项必须是含 text 的对象：%r" % (raw,))
            refs = raw.get("refs") or raw.get("ref") or []
            if isinstance(refs, str):
                refs = [refs]
            refs = [str(r.get("target") if isinstance(r, dict) else r) for r in refs]
            if not refs:
                raise ValueError("未完成事项缺少 ref：%s" % raw["text"])
            for rid in refs:
                if self.eventlog.get(rid) is None:
                    raise ValueError("未完成事项引用了不存在的 L0：%s" % rid)
            text, _ = normalize_text(raw["text"], OPEN_ITEM_LIMIT)
            out.append({"text": text, "refs": refs})
        return out

    # ---------- 历史（被替换的摘要不删除） ----------

    def _append_history(self, item: dict) -> None:
        line = json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(self.history_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

    def history(self, limit: int = 20) -> list:
        """被替换或挤掉的历史摘要，最新在前。"""
        if not os.path.exists(self.history_path):
            return []
        out = []
        with open(self.history_path, "r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise ValueError("L1 历史第 %d 行损坏：%s" % (lineno, exc))
        return list(reversed(out))[:limit]

    # ---------- 注入 ----------

    @staticmethod
    def render_cost(item: dict) -> int:
        """单条注入成本 = 日期 + 时段 + 正文 + 原话 + 未完成事项（预算算真正进上下文的字）"""
        cost = len(item["date"]) + len(item.get("slot") or "") + 2 + len(item["text"])
        cost += sum(len(q.get("value", "")) + 4 for q in item.get("quotes") or ())
        cost += sum(len(o.get("text", "")) + 6 for o in item.get("open_items") or ())
        return cost

    def select_for_injection(self, max_chars: int = 3600,
                             days: int = DEFAULT_WINDOW_DAYS,
                             today: datetime.date = None) -> list:
        """取最近 N 天的条目，按预算**整条**取舍（禁止行内截断）。"""
        today = today or datetime.date.today()
        picked = []
        for it in reversed(self.all()):
            try:
                d = datetime.date.fromisoformat(it["date"])
            except ValueError:
                continue
            if (today - d).days > days - 1:
                continue
            picked.append(it)

        kept, used = [], 0
        for it in picked:  # 新→旧
            cost = self.render_cost(it)
            if used + cost > max_chars:
                break
            kept.append(it)
            used += cost
        return sorted(kept, key=lambda x: (x["date"], x.get("slot") or ""))

    # ---------- 检索 ----------

    def recall(self, query: str, limit: int = 20) -> list:
        query = (query or "").strip()
        if not query:
            return []
        hits = [it for it in self.all() if query in it["text"]]
        hits.sort(key=lambda x: x["date"], reverse=True)
        return hits[:limit]

    def expand(self, entry_id: str) -> list:
        """一步回到原文：按 derived_from 顺序返回 L0 记录。

        摘要只是索引——查不到细节时走这里，而不是「让模型再回忆一次」。
        """
        entry = self.get(entry_id)
        if entry is None:
            raise ValueError("不存在的 L1：%s" % entry_id)
        out = []
        for rid in entry["derived_from"]:
            rec = self.eventlog.get(rid)
            if rec is not None:
                out.append(rec)
        return out

    # ---------- 按 salience 取舍（供压缩使用） ----------

    def select_for_compaction(self, max_chars: int) -> list:
        """先保留认知型，再按时间填充。见 spec/04 §4。"""
        items = sorted(self.all(), key=lambda x: x["date"], reverse=True)
        kept, used = [], 0
        for it in items:
            if l1_keep_always(it["salience"]):
                kept.append(it)
                used += len(it["text"])
        for it in items:
            if it in kept or it["salience"] < L1_FILL_FLOOR:
                continue
            if used + len(it["text"]) > max_chars:
                break
            kept.append(it)
            used += len(it["text"])
        return sorted(kept, key=lambda x: (x["date"], x.get("slot") or ""))

    # ---------- 辅助 ----------

    @staticmethod
    def date_from_record(record: dict) -> str:
        return date_of(record["ts"])
