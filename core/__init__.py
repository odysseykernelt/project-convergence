# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""project-convergence 内核（M0）。

只依赖标准库，不依赖宿主、模型、网络。
规范见 ../spec/
"""
from .anchors import AnchorError, normalize_anchor
from .ids import new_id, parse_ts
from .salience import (compute_salience, reflow_if_required,
                       reflow_to_persona, should_reflow)
from .l0 import EventLog
from .l1 import SummaryStore, normalize_text, compaction_trigger
from .core_slot import CoreSlot
from .proposals import ProposalStore, ProposalError
from .constraints import ConstraintLayer, ConstraintError
from .ports import (Ports, Metrics, EventsPort, StatePort, ProposalsPort,
                    ConstraintPort, MetricsPort, PORTS_SCHEMA_VERSION)
from .lexicon import (LexiconTable, LexiconAutonomy, LexiconError,
                      MAX_BLOCKS, SEED_BLOCKS)

__all__ = [
    "new_id",
    "parse_ts",
    "normalize_anchor",
    "AnchorError",
    "compute_salience",
    "reflow_if_required",
    "reflow_to_persona",
    "should_reflow",
    "EventLog",
    "SummaryStore",
    "normalize_text",
    "compaction_trigger",
    "CoreSlot",
    "ProposalStore",
    "ProposalError",
    "ConstraintLayer",
    "ConstraintError",
    "Ports",
    "Metrics",
    "EventsPort",
    "StatePort",
    "ProposalsPort",
    "ConstraintPort",
    "MetricsPort",
    "PORTS_SCHEMA_VERSION",
    "LexiconTable",
    "LexiconAutonomy",
    "LexiconError",
    "MAX_BLOCKS",
    "SEED_BLOCKS",
]
