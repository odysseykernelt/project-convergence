# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.lark_bridge —— 飞书长连接桥的网关实例与伪 QQ 映射（S6c 批，自 coc_pc_napcat.py 机械搬移）。

- lark_gateway：FeishuGateway 实例（transport 在项目根 lark_gateway.py；配置缺失/
  被占用时置 None 自动跳过，不影响主功能）。coc 的 ws_server 经回接 import 取用，
  并把 lark_business_handler 设为消息回调。
- _lark_pseudo_uid：飞书 open_id → 稳定伪 QQ 号（900000000 起段），供现有
  记忆/开发者判定复用。

留守 coc_pc_napcat.py 的相关函数（及原因）：
- lark_handle_command：读 coc 活全局 bot_mode/qa_summary（运行期重赋值的标量，
  from-import 会拿到陈旧绑定），写 pc/qa_memory 并调 clear_qa_summary /
  save_state / tiered_memory（与 coc 核心状态同一命名空间）；
- lark_business_handler：调 call_qa_private（QA 管线，拆分规则明定留守）。

路径锚定：LARK_CONFIG_PATH 沿用原 coc 的 __file__ 相对路径（lark_config.json 始终
在项目根目录），故在模块级把 __file__ 覆盖指回项目根下的 coc_pc_napcat.py——
落点与拆分前逐字节一致（值不变）。

coc_pc_napcat.py 经 `from runtime.lark_bridge import lark_gateway, _lark_pseudo_uid`
回接。纯机械搬移，逻辑零改动（拆分批红线）。
"""
import os

from .logging_sec import log_msg
from .paths import PROJECT_ROOT

__file__ = os.path.join(PROJECT_ROOT, "coc_pc_napcat.py")   # 路径锚定：见模块 docstring

LARK_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lark_config.json")

# 导入期副作用（#5 登记）：实例化 FeishuGateway 并读 lark_config.json（S6c 设计），失败降级 None 不阻断启动
try:
    import lark_gateway as _lark_mod
    lark_gateway = _lark_mod.FeishuGateway(LARK_CONFIG_PATH, logger=log_msg)
except Exception as _e:
    lark_gateway = None
    log_msg(f"[飞书] 网关加载失败，已跳过: {_e}")


def _lark_pseudo_uid(open_id: str) -> int:
    """把飞书 open_id 映射为稳定的伪 QQ 号，供现有记忆/开发者判定复用。"""
    import hashlib
    return 900000000 + int(hashlib.md5((open_id or "").encode("utf-8")).hexdigest()[:8], 16) % 99999999
