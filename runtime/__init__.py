# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime —— {{AGENT_NAME}}. 机器人主体包（自 coc_pc_napcat.py 渐进拆分而来）。

拆分原则：
- 每批只做纯机械搬移，不改写逻辑；
- coc_pc_napcat.py 保留为薄门面入口，一键启动脚本无需改动；
- 模块边界对齐 ARKERNEL 分层（domain/application/adapters/shell）。
"""
