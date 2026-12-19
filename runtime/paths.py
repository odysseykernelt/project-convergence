# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""路径锚点：所有落盘路径以项目根目录为基准。

代码放入 runtime/ 后，用 __file__ 推导的路径会指向子目录，因此各模块统一
改用这里的 PROJECT_ROOT。
"""
import os

# runtime/ 的上一级 = 项目根目录
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
