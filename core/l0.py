# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""L0 事件日志：只追加、稳定 ID、哈希链。见 spec/01-l0-event-log.md"""
import datetime
import hashlib
import json
import os
import threading

from .anchors import normalize_anchor
from .ids import new_id, now_iso, parse_ts
from .salience import compute_salience

GENESIS = "sha256:" + "0" * 64

# spec/01 §2 的三个枚举。kind 白名单可按日志实例扩展（宿主专用日志传入自己的
# allowed_kinds，如约束日志只认 pin/veto/approve/reject/slider）；
# visibility / portability 全局统一，不开放扩展。
KINDS = ("message", "event", "tool_result", "note", "state_change")
VISIBILITY = ("private", "team", "global")
PORTABILITY = ("core", "summary", "full")


def canonical_bytes(record: dict) -> bytes:
    """规范化序列化：算法必须与实现无关，否则跨进程校验必然失败。"""
    body = {k: v for k, v in record.items() if k != "hash"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8")


def hash_record(record: dict) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(record)).hexdigest()


class EventLog:
    """单个实例的 L0 事件流。一个文件、一条链、一个写锁。

    并发纪律：本锁只覆盖进程内。跨进程写入同一文件必须由宿主串行化
    （文件锁或单写者队列，spec/01 §5）——内核不隐式加文件锁。
    """

    def __init__(self, path: str, instance: str, allowed_kinds=None,
                 salience_weights: dict = None):
        self.path = path
        self.instance = instance
        self.allowed_kinds = tuple(allowed_kinds) if allowed_kinds is not None else KINDS
        self.salience_weights = dict(salience_weights) if salience_weights else None
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    # ---------- 写 ----------

    def append(self, kind: str, content: str, *, actor: str = "user",
               salience=None, tags=None, visibility: str = "private",
               portability: str = "full", refs=None, meta=None,
               ts: str = None) -> dict:
        if kind not in self.allowed_kinds:
            raise ValueError("未知事件 kind %r，只允许：%s"
                             % (kind, " / ".join(self.allowed_kinds)))
        if visibility not in VISIBILITY:
            raise ValueError("未知 visibility %r，只允许：%s" % (visibility, " / ".join(VISIBILITY)))
        if portability not in PORTABILITY:
            raise ValueError("未知 portability %r，只允许：%s" % (portability, " / ".join(PORTABILITY)))
        with self._lock:
            record = {
                "schema_version": 1,
                "id": new_id("l0"),
                "ts": ts or now_iso(),
                "instance": self.instance,
                "actor": actor,
                "kind": kind,
                "content": content,
                "salience": compute_salience(kind, tags, salience,
                                             weights=self.salience_weights),
                "visibility": visibility,
                "portability": portability,
                "tags": list(tags or ()),
                "refs": [normalize_anchor(r) for r in (refs or ())],
                "meta": dict(meta or {}),
                "prev_hash": self._last_hash(),
            }
            record["hash"] = hash_record(record)
            self._append_line(record)
            return record

    def _append_line(self, record: dict) -> None:
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(self.path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

    def _last_hash(self) -> str:
        last = None
        for rec in self._iter_raw():
            last = rec
        return last["hash"] if last else GENESIS

    # ---------- 读 ----------

    def _iter_raw(self):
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
                    raise ValueError("L0 第 %d 行损坏：%s" % (lineno, exc))

    def read_all(self) -> list:
        return list(self._iter_raw())

    def get(self, record_id: str):
        for rec in self._iter_raw():
            if rec.get("id") == record_id:
                return rec
        return None

    def filter(self, **criteria) -> list:
        """按字段精确过滤；tags 支持"包含任一"；支持 ts_from / ts_to 时间范围
        （ISO 8601，含边界，按解析后的时刻比较）。"""
        ts_from = criteria.pop("ts_from", None)
        ts_to = criteria.pop("ts_to", None)
        lo = parse_ts(ts_from) if ts_from else None
        hi = parse_ts(ts_to) if ts_to else None
        out = []
        for rec in self._iter_raw():
            if lo is not None or hi is not None:
                try:
                    t = parse_ts(rec.get("ts") or "")
                except (ValueError, TypeError):
                    continue
                if lo is not None and t < lo:
                    continue
                if hi is not None and t > hi:
                    continue
            ok = True
            for key, want in criteria.items():
                if key == "tags":
                    if not set(want) & set(rec.get("tags") or ()):
                        ok = False
                        break
                elif rec.get(key) != want:
                    ok = False
                    break
            if ok:
                out.append(rec)
        return out

    # ---------- 校验 ----------

    def verify(self, instance: str = None):
        """返回首个断链记录的 id（按写入顺序最早的坏点）；完整时返回 None。

        按 spec/01 §4「从最新记录往回」扫描：倒序逐条重算自身 hash，并核对
        后一条的 prev_hash 是否指向前一条的 hash。instance 给定时只核该实例的
        记录（不同实例各自成链）。"""
        inst = instance or self.instance
        recs = [r for r in self._iter_raw() if r.get("instance") == inst]
        broken = set()
        prev_id = None        # 后一条（更新的）记录的 id
        prev_of_next = None   # 后一条（更新的）记录的 prev_hash
        for rec in reversed(recs):
            if hash_record(rec) != rec.get("hash"):
                broken.add(rec.get("id"))
            if prev_of_next is not None and rec.get("hash") != prev_of_next:
                # 后一条声称接在本条之后却接不上：坏点记在后一条（与正向校验同语义）
                broken.add(prev_id)
            prev_id = rec.get("id")
            prev_of_next = rec.get("prev_hash")
        if recs and recs[0].get("prev_hash") != GENESIS:
            broken.add(recs[0].get("id"))
        # 报写入顺序最早的坏点（与正向校验语义一致）
        for rec in recs:
            if rec.get("id") in broken:
                return rec.get("id")
        return None
