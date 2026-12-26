# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""飞书长连接桥的网关实例与伪 QQ 号映射。
lark_gateway 为 FeishuGateway 实例（transport 在 runtime/lark_gateway.py，兜底取项目根同名文件），配置缺失或端口被占用时置 None 并跳过；_lark_pseudo_uid 把 open_id 映射为稳定的伪 QQ 号（900000000 起）。
lark_handle_command / lark_business_handler 留在 coc_pc_napcat.py（读写运行期可变全局并调用 QA 管线），模块级把 __file__ 指回项目根，使 LARK_CONFIG_PATH 落点不变。"""
import os

from .logging_sec import log_msg
from .paths import PROJECT_ROOT

__file__ = os.path.join(PROJECT_ROOT, "coc_pc_napcat.py")   # 路径锚定：见模块 docstring

LARK_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lark_config.json")

# 导入期副作用：实例化 FeishuGateway 并读取 lark_config.json，失败时置 None，不阻断启动
try:
    try:
        from . import lark_gateway as _lark_mod        # 包内实现（镜像自带）
    except Exception:
        import lark_gateway as _lark_mod               # 兜底：项目根目录放同名文件
    lark_gateway = _lark_mod.FeishuGateway(LARK_CONFIG_PATH, logger=log_msg)
except Exception as _e:
    lark_gateway = None
    log_msg(f"[飞书] 网关加载失败，已跳过: {_e}")


def _lark_pseudo_uid(open_id: str) -> int:
    """把飞书 open_id 映射为稳定的伪 QQ 号，供记忆与部署者判定复用。"""
    import hashlib
    return 900000000 + int(hashlib.md5((open_id or "").encode("utf-8")).hexdigest()[:8], 16) % 99999999


def lark_owner_open_ids() -> set:
    """部署者（主人）的飞书 open_id 集合：取 lark_config.json 的 owner_open_ids。
    留空表示飞书侧没有人被当作部署者，全员按普通用户对待。"""
    try:
        ids = (lark_gateway.cfg.get("owner_open_ids") or []) if lark_gateway is not None else []
    except Exception:
        ids = []
    return {str(i).strip() for i in ids if str(i).strip()}
