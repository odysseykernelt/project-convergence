# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""L0 事件日志：只追加、稳定 ID、哈希链。见 spec/01-l0-event-log.md"""
import hashlib
import json
import os
import threading

from .anchors import normalize_anchor
from .ids import new_id, now_iso
from .salience import compute_salience

GENESIS = "sha256:" + "0" * 64


def canonical_bytes(record: dict) -> bytes:
    """规范化序列化：算法必须与实现无关，否则跨进程校验必然失败。"""
    body = {k: v for k, v in record.items() if k != "hash"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8")


def hash_record(record: dict) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(record)).hexdigest()


class EventLog:
    """单个实例的 L0 事件流。一个文件、一条链、一个写锁。"""

    def __init__(self, path: str, instance: str):
        self.path = path
        self.instance = instance
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    # ---------- 写 ----------

    def append(self, kind: str, content: str, *, actor: str = "user",
               salience=None, tags=None, visibility: str = "private",
               portability: str = "full", refs=None, meta=None,
               ts: str = None) -> dict:
        with self._lock:
            record = {
                "schema_version": 1,
                "id": new_id("l0"),
                "ts": ts or now_iso(),
                "instance": self.instance,
                "actor": actor,
                "kind": kind,
                "content": content,
                "salience": compute_salience(kind, tags, salience),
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
        """按字段精确过滤；tags 支持"包含任一"。"""
        out = []
        for rec in self._iter_raw():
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

    def verify(self):
        """返回首个断链记录的 id；完整时返回 None。"""
        prev = GENESIS
        for rec in self._iter_raw():
            if rec.get("prev_hash") != prev:
                return rec.get("id")
            if hash_record(rec) != rec.get("hash"):
                return rec.get("id")
            prev = rec["hash"]
        return None
