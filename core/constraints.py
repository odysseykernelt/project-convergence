# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""约束层（ConstraintLayer）：唯一的写通道。见 spec/05-ports.md §4

产品哲学：autopilot 默认开着，杆一直在人手里。聊天里的用户确认与
驾驶舱里的用户点按钮是同一审批接点的两个前端，收敛到这里。
本层不直接改任何记忆数据——只把约束/裁定写成事件，进哈希链账本
（复用 L0 的 EventLog，instance 固定为 constraints，算法零改动）。
约束账是机器内部账本：kind 用本层白名单（构造 EventLog 时传入
allowed_kinds 扩展 L0 缺省枚举），visibility/portability 取合法枚举值
private/core（机器内部记录，不对团队/全局开放，也不出实例）。

策略值（滑杆）的消费者按 key 自取快照；本层只保证：每次调参有账、
有操作者、有时刻，事后可回放「谁在哪一刻把杆拨到哪」。
"""
import threading

from .l0 import EventLog

CONSTRAINT_INSTANCE = "constraints"

# 事件 kind 白名单（构造 EventLog 时注册为该账本的 allowed_kinds）
KIND_PIN = "pin"            # 钉住：目标不再参与衰减/合并/沉底
KIND_VETO = "veto"          # 否决：目标此后不得再被同类操作触碰
KIND_APPROVE = "approve"    # 批准提案
KIND_REJECT = "reject"      # 驳回提案
KIND_SLIDER = "slider"      # 滑杆：策略调参（预算/阈值/上限）

_KINDS = (KIND_PIN, KIND_VETO, KIND_APPROVE, KIND_REJECT, KIND_SLIDER)


class ConstraintError(ValueError):
    """约束写入被拒绝（kind 不在白名单、滑杆值非法、闭世界外提案）"""


class ConstraintLayer:
    """EventLog 背书的约束账。所有写操作都进同一条哈希链。"""

    def __init__(self, path: str, proposals=None):
        # proposals 可选接：给了才开放 approve/reject（决定回写提案账）；
        # 没给时裁定类调用响亮报错，不静默吞掉。
        self.eventlog = EventLog(path, CONSTRAINT_INSTANCE, allowed_kinds=_KINDS)
        self.proposals = proposals
        self._lock = threading.Lock()

    # ---------- 写 ----------

    def _record(self, kind: str, content: str, meta: dict, actor: str) -> dict:
        if kind not in _KINDS:
            raise ConstraintError("未知约束操作 %r，只允许：%s" % (kind, " / ".join(_KINDS)))
        with self._lock:
            rec = self.eventlog.append(kind, content, actor=actor, meta=meta,
                                       visibility="private", portability="core")
        return rec

    def pin(self, target: str, *, actor: str, reason: str = "") -> dict:
        return self._record(KIND_PIN, "钉住 %s" % target,
                            {"target": target, "reason": reason}, actor)

    def veto(self, target: str, *, actor: str, reason: str = "") -> dict:
        return self._record(KIND_VETO, "否决 %s" % target,
                            {"target": target, "reason": reason}, actor)

    def slider(self, key: str, value, *, actor: str, reason: str = "",
               old_value=None) -> dict:
        if not isinstance(key, str) or not key.strip():
            raise ConstraintError("滑杆 key 不得为空")
        try:
            float(value)
        except (TypeError, ValueError):
            raise ConstraintError("滑杆值必须是数值：%r" % (value,))
        return self._record(
            KIND_SLIDER, "调参 %s: %r -> %r" % (key, old_value, value),
            {"key": key, "value": value, "old_value": old_value, "reason": reason},
            actor)

    def decide(self, proposal_id: str, approved: bool, *, actor: str,
               reason: str = "") -> dict:
        """裁定提案：先落约束账（哈希链），再回写提案账（状态机）。
        顺序固定——账先行，提案账失败时约束账里仍留有裁定记录可对账。"""
        if self.proposals is None:
            raise ConstraintError("未接提案账，裁定类操作不可用")
        kind = KIND_APPROVE if approved else KIND_REJECT
        rec = self._record(kind, ("批准" if approved else "驳回") + "提案 " + proposal_id,
                           {"proposal_id": proposal_id, "reason": reason}, actor)
        self.proposals.apply_decision(proposal_id, approved, by=actor, reason=reason)
        return rec

    # ---------- 读 ----------

    def entries(self, kind: str = None) -> list:
        if kind is None:
            return self.eventlog.read_all()
        return self.eventlog.filter(kind=kind)

    def policy_snapshot(self) -> dict:
        """滑杆现值：同 key 取最后一次。消费者启动时照此快照取参。"""
        out = {}
        for rec in self.eventlog.filter(kind=KIND_SLIDER):
            key = (rec.get("meta") or {}).get("key")
            if key:
                out[key] = {"value": rec["meta"].get("value"),
                            "ts": rec.get("ts"), "actor": rec.get("actor")}
        return out

    def verify(self):
        return self.eventlog.verify()
