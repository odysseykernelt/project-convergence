# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""约束层（ConstraintLayer）：唯一的写通道。见 spec/05-ports.md §4
自动流程默认运行，策略值始终可人工调整；聊天中的确认与面板上的操作都收敛到本层，本层不改动记忆数据，只把约束与裁定写成事件写入哈希链账本（复用 L0 的 EventLog，instance 固定为 constraints）。
约束账属机器内部账本：kind 使用本层白名单（构造 EventLog 时经 allowed_kinds 扩展），visibility / portability 固定为 private / core，不对团队或全局开放，也不导出实例。"""
import threading

from .l0 import EventLog

CONSTRAINT_INSTANCE = "constraints"

# 事件 kind 白名单（构造 EventLog 时注册为该日志的 allowed_kinds）
KIND_PIN = "pin"            # 固定：目标不再参与衰减/合并/归档
KIND_VETO = "veto"          # 否决：目标此后不得再被同类操作触碰
KIND_APPROVE = "approve"    # 批准提案
KIND_REJECT = "reject"      # 驳回提案
KIND_SLIDER = "slider"      # 策略调参：预算/阈值/上限

_KINDS = (KIND_PIN, KIND_VETO, KIND_APPROVE, KIND_REJECT, KIND_SLIDER)


class ConstraintError(ValueError):
    """约束写入被拒绝：kind 不在白名单、滑杆值非法、提案不在闭世界内，或未接入提案存储。"""


class ConstraintLayer:
    """由 EventLog 承载的约束账，所有写操作都进入同一条哈希链。

    proposals 可选：提供后才开放 approve / reject（需回写提案状态）；未提供时裁定类
    调用直接抛 ConstraintError。
    """

    def __init__(self, path: str, proposals=None):
        # proposals 可选：提供后才开放 approve/reject（需回写提案记录）；
        # 未提供时裁定类调用直接报错，不静默忽略。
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
        """裁定提案：先写约束账（哈希链），再回写提案账（状态机），返回约束账记录。

        顺序固定：提案账写入失败时，约束账中仍留有裁定记录可供对账。
        """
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
        """返回滑杆现值 {key: {value, ts, actor}}，同一 key 取最后一次记录。"""
        out = {}
        for rec in self.eventlog.filter(kind=KIND_SLIDER):
            key = (rec.get("meta") or {}).get("key")
            if key:
                out[key] = {"value": rec["meta"].get("value"),
                            "ts": rec.get("ts"), "actor": rec.get("actor")}
        return out

    def verify(self):
        return self.eventlog.verify()
