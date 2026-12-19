# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""锚（anchor）：从摘要回到原文的地址。见 spec/01-l0-event-log.md §4.5
四种形态按稳定性递减：quote 逐字原话、numeric 数值或指纹、path 路径加行号（环境变化后会失效）、ref L0 ID（默认形态）。
旧的纯 ID 字符串写法保留兼容，视为 ref。"""


class AnchorError(ValueError):
    """锚的形态不合法，或必填字段缺失。"""


ANCHOR_KINDS = ("quote", "numeric", "path", "ref")


def normalize_anchor(entry):
    """校验并规范化一个锚，返回字符串或 {kind, value, target} 字典。

    字符串按旧写法原样返回（视为 ref）。kind 不在 ANCHOR_KINDS 内、ref 缺 target、
    其他形态缺 value，或传入空串与非 dict/str 类型时抛 AnchorError。
    """
    if isinstance(entry, str):
        entry = entry.strip()
        if not entry:
            raise AnchorError("锚不得为空字符串")
        return entry

    if not isinstance(entry, dict):
        raise AnchorError("锚必须是字符串或对象：%r" % (entry,))

    kind = entry.get("kind")
    if kind not in ANCHOR_KINDS:
        raise AnchorError("未知锚类型 %r，只允许：%s"
                          % (kind, " / ".join(ANCHOR_KINDS)))

    target = entry.get("target")
    value = entry.get("value")

    if kind == "ref":
        if not target:
            raise AnchorError("ref 锚必须带 target（L0 ID）")
    else:
        if value is None or str(value) == "":
            raise AnchorError("%s 锚必须带 value" % kind)

    out = {"kind": kind}
    if value is not None:
        out["value"] = str(value)
    if target is not None:
        out["target"] = str(target)
    return out


def anchor_text(entry) -> str:
    """返回锚的可读内容（value 优先，其次 target），供渲染与检索使用。"""
    if isinstance(entry, str):
        return entry
    return str(entry.get("value") or entry.get("target") or "")
