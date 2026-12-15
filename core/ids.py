# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""稳定 ID 与时间解析。见 spec/01-l0-event-log.md §3"""
import datetime
import secrets


def new_id(prefix: str, now: datetime.datetime = None) -> str:
    """生成形如 l0_20261110_231500_7f3a2c 的稳定 ID。

    时间只用于人眼可读与粗排序；身份靠随机段保证唯一。
    """
    now = now or datetime.datetime.now()
    return "%s_%s_%s" % (prefix, now.strftime("%Y%m%d_%H%M%S"), secrets.token_hex(3))


def now_iso() -> str:
    """本地时间 + 时区偏移，如 2026-11-10T23:15:00+08:00"""
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def parse_ts(value: str) -> datetime.datetime:
    """解析 ISO 8601；失败时抛 ValueError（调用方决定如何降级）"""
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.datetime.fromisoformat(value)


def date_of(value: str) -> str:
    """从 ISO 时间戳取 YYYY-MM-DD"""
    return parse_ts(value).strftime("%Y-%m-%d")
