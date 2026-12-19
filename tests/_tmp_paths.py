# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""测试公共夹具：把 runtime 的数据根重定向到进程级临时目录。

runtime/config.py 在 import 期读取环境变量 AGENT_DATA_DIR 并落定 DATA_ROOT
（默认 = 仓库根）。测试若不先重定向，import runtime 就会在仓库根生成
agent_memory/、agent_notes.md、agent_notes.index.json 等生成物。

用法：在本模块的 `from runtime import ...` 之前调用：

    HERE = os.path.dirname(os.path.abspath(__file__))
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import _tmp_paths  # noqa: E402
    _tmp_paths.install_data_root()  # noqa: E402
"""
import atexit
import os
import shutil
import tempfile

_TMP_BASE = None


def install_data_root():
    """进程内幂等：AGENT_DATA_DIR → tempfile 独立目录，进程退出时清理。

    - 必须在任何 `from runtime import ...` 之前调用（config 在 import 期读环境变量）；
    - 先于 .env 加载显式写入 os.environ，_load_dotenv 用 setdefault，不会覆盖本值；
    - unittest discover 下多个测试模块重复调用只生效一次（全进程共享同一临时根）。
    """
    global _TMP_BASE
    if _TMP_BASE is None:
        _TMP_BASE = tempfile.mkdtemp(prefix="conv-glm1-dataroot-")
        os.environ["AGENT_DATA_DIR"] = _TMP_BASE
        atexit.register(shutil.rmtree, _TMP_BASE, True, None)
    return _TMP_BASE
