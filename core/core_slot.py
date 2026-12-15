# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""CoreSlot（L3）：容量受限、整篇读写、rewrite-only。见 spec/03-core-slot.md

M0 只实现 rewrite-only；update-in-place 与 commit 留待 M2。
"""
import hashlib
import json
import os
import shutil

from .ids import now_iso


class CoreSlotError(Exception):
    """写入被拒绝（容量、无变化、碎片追加、版本冲突）"""


class CoreSlot:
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
