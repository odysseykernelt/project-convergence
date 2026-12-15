# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""提案账（ProposalStore）：提议与执行分离。见 spec/05-ports.md §3

骨架沿用约束五算子的纪律：LLM 只出提案，机械校验把门，执行必须另走一步
（且须经约束通道批准），每一步都落账。账本本身只追加：每行是一次状态
迁移（submitted / decided / executed），当前状态由同一 id 的迁移折叠得出。

闭世界：提案 id 只认本账里出现过的——get/查无此 id 一律响亮报错并计数，
不猜、不静默返回 None（可选查找用 find()）。
"""
import json
import os
import threading

from .ids import new_id, now_iso

SCHEMA_VERSION = 1

# 提案状态机：pending -> approved / rejected；approved -> executed
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXECUTED = "executed"


class ProposalError(ValueError):
    """提案账操作被拒绝（闭世界外、状态机非法迁移）"""


class ProposalStore:
    """单文件 JSONL 追加账；get/pending 由迁移折叠，不存第二份可变状态。"""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    # ---------- 读 ----------

    def _iter_lines(self):
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError("提案账第 %d 行损坏：%s" % (lineno, exc))

    def _fold(self):
        """按迁移顺序折叠出每个提案的当前状态。"""
        state = {}
        for tr in self._iter_lines():
            pid = tr.get("proposal_id")
            if not pid:
                continue
            cur = state.setdefault(pid, {})
            action = tr.get("action")
            if action == "submitted":
                cur.update(tr.get("proposal") or {})
                cur["status"] = STATUS_PENDING
            elif action == "decided":
                cur["status"] = STATUS_APPROVED if tr.get("approved") else STATUS_REJECTED
                cur["decided_at"] = tr.get("ts")
                cur["decided_by"] = tr.get("by")
                cur["decision_reason"] = tr.get("reason") or ""
            elif action == "executed":
                cur["status"] = STATUS_EXECUTED
                cur["executed_at"] = tr.get("ts")
                cur["exec_result"] = tr.get("result") or {}
        return state

    def get(self, proposal_id: str):
        """取提案当前态（闭世界）：查无此 id 响亮报错。可选查找用 find()。"""
        st = self._fold().get(proposal_id)
        if not st:
            raise ProposalError("查无此提案（闭世界）：%s" % proposal_id)
        st.setdefault("id", proposal_id)
        st["schema_version"] = SCHEMA_VERSION
        return st

    def find(self, proposal_id: str):
        """可选查找：存在返回当前态，不存在返回 None（不报错）。"""
        try:
            return self.get(proposal_id)
        except ProposalError:
            return None

    def all(self) -> list:
        state = self._fold()
        out = []
        for pid, st in state.items():
            st = dict(st)
            st.setdefault("id", pid)
            st["schema_version"] = SCHEMA_VERSION
            out.append(st)
        out.sort(key=lambda x: x.get("created_at") or "")
        return out

    def pending(self) -> list:
        return [p for p in self.all() if p.get("status") == STATUS_PENDING]

    # ---------- 写（状态迁移只追加） ----------

    def _append(self, tr: dict) -> None:
        line = json.dumps(tr, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())

    def submit(self, kind: str, payload: dict, *, reason: str = "",
               actor: str = "llm") -> dict:
        """登记一条提案。机械校验由调用方在提交前完成（骨架第二步）；
        本方法只负责落账，不通过校验的提案走 mark_rejected 留痕。"""
        proposal = {
            "schema_version": SCHEMA_VERSION,
            "id": new_id("prop"),
            "kind": kind,
            "payload": dict(payload or {}),
            "reason": reason or "",
            "actor": actor,
            "created_at": now_iso(),
        }
        self._append({"action": "submitted", "proposal_id": proposal["id"],
                      "proposal": proposal, "ts": now_iso()})
        return proposal

    def mark_rejected(self, proposal_id: str, reason: str, *, by: str = "mechanical") -> None:
        """机械校验不过的提案也要留痕（记账），状态直接落 rejected。"""
        self._require(proposal_id)
        self._append({"action": "decided", "proposal_id": proposal_id,
                      "approved": False, "by": by, "reason": reason,
                      "ts": now_iso()})

    def apply_decision(self, proposal_id: str, approved: bool, *, by: str,
                       reason: str = "") -> dict:
        """约束通道裁定回写。只此一条路改提案状态（写只走约束通道）。"""
        st = self._require(proposal_id)
        if st.get("status") != STATUS_PENDING:
            raise ProposalError(
                "提案 %s 状态为 %s，只允许裁定 pending" % (proposal_id, st.get("status")))
        self._append({"action": "decided", "proposal_id": proposal_id,
                      "approved": bool(approved), "by": by, "reason": reason,
                      "ts": now_iso()})
        return self.get(proposal_id)

    def mark_executed(self, proposal_id: str, result: dict) -> dict:
        st = self._require(proposal_id)
        if st.get("status") != STATUS_APPROVED:
            raise ProposalError(
                "提案 %s 状态为 %s，只有 approved 可执行" % (proposal_id, st.get("status")))
        self._append({"action": "executed", "proposal_id": proposal_id,
                      "result": dict(result or {}), "ts": now_iso()})
        return self.get(proposal_id)

    # ---------- 闭世界 ----------

    def _require(self, proposal_id: str) -> dict:
        st = self.get(proposal_id)
        if st is None:
            raise ProposalError("查无此提案（闭世界）：%s" % proposal_id)
        return st
