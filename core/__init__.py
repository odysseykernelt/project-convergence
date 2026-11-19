# -*- coding: utf-8 -*-
"""project-convergence 内核（M0）。

只依赖标准库，不依赖宿主、模型、网络。
规范见 ../spec/
"""
from .anchors import AnchorError, normalize_anchor
from .ids import new_id, parse_ts
from .salience import compute_salience, should_reflow
from .l0 import EventLog
from .l1 import SummaryStore, normalize_text, compaction_trigger
from .core_slot import CoreSlot

__all__ = [
    "new_id",
    "parse_ts",
    "normalize_anchor",
    "AnchorError",
    "compute_salience",
    "should_reflow",
    "EventLog",
    "SummaryStore",
    "normalize_text",
    "compaction_trigger",
    "CoreSlot",
]
