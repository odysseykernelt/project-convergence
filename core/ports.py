# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""五接点：内核不发前端，发接点；前端按宿主各自装配。见 spec/05-ports.md

| 接点 | 方向 | 内容 |
|---|---|---|
| 事件流 EventsPort | 读 | L0 账本，游标+过滤+订阅 |
| 状态视图 StatePort | 读 | 分层只读 API（L0/L1/L3 计数与投影） |
| 待决提案 ProposalsPort | 读 | pending 提案清单 |
| 约束写入 ConstraintPort | 写 | pin/否决/批准/滑杆 → 约束层（唯一写通道） |
| 指标快照 MetricsPort | 读 | 计数器 + 完整性 + 分层规模 |

封装规则：①模块内部随便改，接点契约带版本（PORTS_SCHEMA_VERSION，
改字段语义必须升版并写迁移说明）；②写只走约束通道。
所有出参顶层都带 schema_version，前端据此判断契约。
"""
import threading

from .constraints import ConstraintLayer
from .ids import now_iso

PORTS_SCHEMA_VERSION = 1


# ============ 指标：线程安全计数器注册表 ============

class Metrics:
    """内核侧零依赖计数器（宿主可把 _ctr/cache_hit 等喂进来）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._counters = {}

    def incr(self, key: str, n: int = 1) -> None:
        with self._lock:
            self._counters[key] = self._counters.get(key, 0) + n

    def set(self, key: str, value) -> None:
        with self._lock:
            self._counters[key] = value

    def snapshot(self) -> dict:
        with self._lock:
            return dict(sorted(self._counters.items()))


# ============ 接点一：事件流（游标 + 过滤 + 订阅） ============

class EventsPort:
    """游标 = 已读记录条数（L0 只追加，条数单调不减）。
    过滤不影响游标推进：被滤掉的事件同样计入 cursor，不积压。"""

    def __init__(self, eventlog, metrics: Metrics = None):
        self.eventlog = eventlog
        self.metrics = metrics

    def since(self, cursor: int = 0, *, kinds=None, actor=None, tags=None,
              limit: int = 200) -> dict:
        cursor = max(0, int(cursor))
        all_recs = self.eventlog.read_all()
        total = len(all_recs)
        window = all_recs[cursor:cursor + max(1, int(limit))]
        kinds = set(kinds or ())
        tags = set(tags or ())
        out = []
        for rec in window:
            if kinds and rec.get("kind") not in kinds:
                continue
            if actor and rec.get("actor") != actor:
                continue
            if tags and not (tags & set(rec.get("tags") or ())):
                continue
            out.append(rec)
        head = all_recs[-1]["hash"] if all_recs else None
        return {"schema_version": PORTS_SCHEMA_VERSION,
                "events": out, "cursor": cursor + len(window),
                "total": total, "head": head}

    def subscribe(self, callback, poll_seconds: float = 2.0) -> "Subscription":
        sub = Subscription(self, callback, poll_seconds, self.metrics)
        sub.start()
        return sub


class Subscription:
    """轮询式订阅：后台线程按间隔查新事件并回调。内核不发推送，
    前端宿主愿意用长轮询/WebSocket 是它自己的事。"""

    def __init__(self, port: EventsPort, callback, poll_seconds: float,
                 metrics: Metrics = None):
        self.port = port
        self.callback = callback
        self.poll_seconds = max(0.2, float(poll_seconds))
        self.metrics = metrics
        self._stop = threading.Event()
        self._thread = None
        self._cursor = 0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            try:
                page = self.port.since(self._cursor)
                if page["cursor"] != self._cursor:
                    self._cursor = page["cursor"]
                    if page["events"]:
                        self.callback(page["events"], page["cursor"])
            except Exception as exc:  # 回调/读账异常不杀订阅线程
                if self.metrics:
                    self.metrics.incr("ports_subscription_error")
                print("[ports] 订阅回调异常：%s" % exc, flush=True)


# ============ 接点二：状态视图（分层只读） ============

class StatePort:
    """分层只读 API。本类没有任何写方法——视图永不自存状态。"""

    def __init__(self, eventlog, summaries=None, slots=None):
        self.eventlog = eventlog
        self.summaries = summaries            # SummaryStore 或 None
        self.slots = dict(slots or {})        # name -> CoreSlot

    def view(self) -> dict:
        l0 = {"total": 0, "kinds": {}}
        for rec in self.eventlog.read_all():
            l0["total"] += 1
            l0["kinds"][rec.get("kind")] = l0["kinds"].get(rec.get("kind"), 0) + 1
        view = {"schema_version": PORTS_SCHEMA_VERSION, "l0": l0}
        if self.summaries is not None:
            view["l1"] = {"total": len(self.summaries.all()),
                          "history_total": len(self.summaries.history(limit=10 ** 9))}
        view["l3"] = {name: {"version": slot.read()["version"],
                             "length": len(slot.read()["content"]),
                             "capacity": slot.capacity_chars}
                      for name, slot in self.slots.items()}
        return view

    def l0_get(self, record_id: str):
        return self.eventlog.get(record_id)

    def l1_window(self, max_chars: int = 3600, days: int = 14):
        """注入投影：展示「此刻会被注入哪些摘要」，不改变任何存储。
        出参 {"schema_version", "items", "max_chars", "days"}。"""
        items = []
        if self.summaries is not None:
            items = self.summaries.select_for_injection(max_chars=max_chars, days=days)
        return {"schema_version": PORTS_SCHEMA_VERSION, "items": items,
                "max_chars": max_chars, "days": days}

    def core(self, name: str):
        """核心槽只读投影；槽不存在返回 None，存在时顶层带 schema_version。"""
        slot = self.slots.get(name)
        if slot is None:
            return None
        out = slot.read()
        out["schema_version"] = PORTS_SCHEMA_VERSION
        return out


# ============ 接点三：待决提案（读） ============

class ProposalsPort:
    def __init__(self, store):
        self.store = store

    def pending(self) -> dict:
        return {"schema_version": PORTS_SCHEMA_VERSION,
                "pending": self.store.pending()}

    def all(self) -> dict:
        return {"schema_version": PORTS_SCHEMA_VERSION,
                "proposals": self.store.all()}

    def get(self, proposal_id: str):
        return self.store.get(proposal_id)


# ============ 接点四：约束写入（唯一写通道） ============

class ConstraintPort:
    def __init__(self, layer: ConstraintLayer):
        self.layer = layer

    @property
    def schema_version(self) -> int:
        return PORTS_SCHEMA_VERSION

    def pin(self, target: str, actor: str, reason: str = "") -> dict:
        return self.layer.pin(target, actor=actor, reason=reason)

    def veto(self, target: str, actor: str, reason: str = "") -> dict:
        return self.layer.veto(target, actor=actor, reason=reason)

    def slider(self, key: str, value, actor: str, reason: str = "",
               old_value=None) -> dict:
        return self.layer.slider(key, value, actor=actor, reason=reason,
                                 old_value=old_value)

    def decide(self, proposal_id: str, approved: bool, actor: str,
               reason: str = "") -> dict:
        return self.layer.decide(proposal_id, approved, actor=actor, reason=reason)

    def policy_snapshot(self) -> dict:
        return {"schema_version": PORTS_SCHEMA_VERSION,
                "policies": self.layer.policy_snapshot()}


# ============ 接点五：指标快照 ============

class MetricsPort:
    def __init__(self, metrics: Metrics = None, logs=None, state: StatePort = None):
        self.metrics = metrics or Metrics()
        self.logs = dict(logs or {})   # name -> EventLog（完整性核对用）
        self.state = state

    def incr(self, key: str, n: int = 1) -> None:
        self.metrics.incr(key, n)

    def set(self, key: str, value) -> None:
        self.metrics.set(key, value)

    def snapshot(self, *, check_integrity: bool = True) -> dict:
        out = {"schema_version": PORTS_SCHEMA_VERSION, "ts": now_iso(),
               "counters": self.metrics.snapshot()}
        if check_integrity and self.logs:
            integ = {}
            for name, log in self.logs.items():
                broken = log.verify()
                integ[name] = {"ok": broken is None, "broken_at": broken}
            out["integrity"] = integ
        if self.state is not None:
            view = self.state.view()
            view.pop("schema_version", None)
            out["layers"] = view
        return out


# ============ 门面：五接点一次装配 ============

class Ports:
    """宿主侧单一 import 面。内核内部模块怎么改，契约只看这里的出参版本。"""

    def __init__(self, eventlog, *, summaries=None, slots=None, proposals=None,
                 constraints: ConstraintLayer = None, metrics: Metrics = None,
                 extra_logs=None):
        self.metrics = metrics or Metrics()
        self.events = EventsPort(eventlog, self.metrics)
        self.state = StatePort(eventlog, summaries=summaries, slots=slots)
        self.proposals_port = ProposalsPort(proposals) if proposals else None
        self.constraints = ConstraintPort(constraints) if constraints else None
        logs = dict(extra_logs or {})
        logs.setdefault("l0", eventlog)
        if constraints is not None:
            logs.setdefault("constraints", constraints.eventlog)
        self.metrics_port = MetricsPort(self.metrics, logs=logs, state=self.state)

    def schema_versions(self) -> dict:
        return {"schema_version": PORTS_SCHEMA_VERSION,
                "ports": {"events": PORTS_SCHEMA_VERSION,
                          "state": PORTS_SCHEMA_VERSION,
                          "proposals": PORTS_SCHEMA_VERSION if self.proposals_port else None,
                          "constraints": PORTS_SCHEMA_VERSION if self.constraints else None,
                          "metrics": PORTS_SCHEMA_VERSION}}
