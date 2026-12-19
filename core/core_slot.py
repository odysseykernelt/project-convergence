# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""CoreSlot（L3）：容量受限、整篇读写，仅支持整体重写。见 spec/03-core-slot.md

M0 只实现 rewrite-only；原地更新与 commit 留待 M2。
"""
import hashlib
import json
import os
import shutil

from .ids import now_iso, parse_ts


class CoreSlotError(Exception):
    """写入被拒绝：超出容量、内容无变化、碎片追加或版本冲突。"""


def _normalize_capacity(capacity) -> dict:
    """把容量参数统一为 {"chars": int, "items": int} 字典。

    int 视为按字符计；dict 取 chars / items，至少给一项；None 或空 dict 抛 ValueError。
    """
    if isinstance(capacity, dict):
        out = {}
        if capacity.get("chars") is not None:
            out["chars"] = int(capacity["chars"])
        if capacity.get("items") is not None:
            out["items"] = int(capacity["items"])
        if not out:
            raise ValueError("capacity 至少要给 chars 或 items：%r" % (capacity,))
        return out
    if capacity is None:
        raise ValueError("capacity 不得为空（chars 或 items 至少一项）")
    return {"chars": int(capacity)}


class CoreSlot:
    def __init__(self, root: str, name: str, capacity=None,
                 policy: str = "rewrite-only", keep_versions: int = 20,
                 capacity_chars=None):
        """capacity 为 int（按字符）或 {"chars": int, "items": int}；条目数按非空行计，
        条目上限只对按行组织的槽位有意义。capacity_chars= 为旧用法关键字，等价于
        capacity=<int>，保留兼容。
        """
        self.root = root
        self.name = name
        if capacity is None and capacity_chars is not None:
            capacity = capacity_chars
        self.capacity = _normalize_capacity(capacity)
        self.policy = policy
        self.keep_versions = keep_versions
        self.dir = os.path.join(root, name.replace(".", os.sep))
        self.current_path = os.path.join(self.dir, "current.txt")
        self.meta_path = os.path.join(self.dir, "meta.json")
        self.archive_dir = os.path.join(self.dir, "archive")
        # 版本元信息流水（每版一行，append-only）：history() 只读它和 meta.json，
        # 不碰 current.txt——spec/03 §6「不需要读正文即可列出」
        self.history_path = os.path.join(self.dir, "meta_history.jsonl")
        os.makedirs(self.archive_dir, exist_ok=True)

    # ---------- 容量 ----------

    @property
    def capacity_chars(self):
        """返回字符上限；未设 chars 的槽位返回 None（只有条目上限）。"""
        return self.capacity.get("chars")

    def _check_capacity(self, content: str) -> None:
        chars = self.capacity.get("chars")
        if chars is not None and len(content) > chars:
            raise CoreSlotError(
                "超出容量：当前 %d 字，上限 %d 字，请先删减" % (len(content), chars))
        items = self.capacity.get("items")
        if items is not None:
            n = sum(1 for ln in content.split("\n") if ln.strip())
            if n > items:
                raise CoreSlotError(
                    "超出条目上限：当前 %d 条，上限 %d 条，请先删减" % (n, items))

    # ---------- 读 ----------

    def read(self) -> dict:
        content = ""
        if os.path.exists(self.current_path):
            with open(self.current_path, "r", encoding="utf-8") as f:
                content = f.read()
        meta = self._load_meta()
        out = {
            "content": content,
            "version": meta.get("version", 0),
            "updated_at": meta.get("updated_at"),
            "sha256": meta.get("sha256"),
            "capacity": dict(self.capacity),
            "policy": self.policy,
        }
        if self.capacity_chars is not None:
            out["capacity_chars"] = self.capacity_chars
        return out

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
        """整篇重写并返回写入结果；参数与 spec/03 §2 的 opts 对应（actor / reason / base_version）。

        base_version 与当前版本不一致时抛 CoreSlotError；内容无变化、超出容量、在旧内容后
        追加碎片也都会拒绝写入。
        """
        if self.policy != "rewrite-only":
            raise CoreSlotError("M0 仅实现 rewrite-only，当前策略：%s" % self.policy)

        content = content or ""
        current = self.read()
        self._check_capacity(content)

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
            old_meta = self._load_meta()
            self._append_history({
                "version": current["version"],
                "created_at": current["updated_at"],
                "actor": old_meta.get("actor"),
                "reason": old_meta.get("reason"),
                "archived": archived,
                "sha256": current["sha256"],
                "length": len(old),
            })

        # 2) 原子写新正文
        self._atomic_write(self.current_path, content)

        # 3) 最后更新 meta（保证不会出现 meta 领先于正文）
        new_version = current["version"] + 1
        meta = {
            "version": new_version,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "actor": actor,
            "reason": reason,
            "capacity": dict(self.capacity),
            "policy": self.policy,
            "archived": archived,
            "length": len(content),
        }
        self._atomic_write(self.meta_path,
                           json.dumps(meta, ensure_ascii=False, indent=2))
        self._prune_archive()
        return {"version": new_version, "archived": archived, "length": len(content)}

    def _archive(self, version: int, updated_at: str) -> str:
        try:
            stamp = parse_ts(updated_at or now_iso()).strftime("%Y%m%d_%H%M%S")
        except ValueError:
            stamp = now_iso().replace(":", "").replace("-", "").replace("T", "_")[:15]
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

    def _append_history(self, row: dict) -> None:
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(self.history_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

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
        """返回最近若干版的元信息，当前版在前、归档版在后。

        只读 meta.json 与 meta_history.jsonl，不打开 current.txt，因此正文被删或损坏时
        历史仍可完整列出。
        """
        meta = self._load_meta()
        out = []
        if meta.get("version"):
            out.append({
                "version": meta.get("version"),
                "archived": None,
                "created_at": meta.get("created_at") or meta.get("updated_at"),
                "actor": meta.get("actor"),
                "reason": meta.get("reason"),
                "sha256": meta.get("sha256"),
                "length": meta.get("length"),
            })
        rows = []
        if os.path.exists(self.history_path):
            with open(self.history_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue   # 单行损坏时跳过该行，不影响其余历史
        rows.sort(key=lambda r: r.get("version") or 0, reverse=True)
        out.extend(rows)
        return out[:max(0, limit)]
