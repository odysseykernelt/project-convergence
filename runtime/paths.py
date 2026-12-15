# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""路径锚点：所有落盘路径统一以项目根目录（C:\\AGENT）为基准。

原先散落在主文件各处的 os.path.dirname(os.path.abspath(__file__)) 在代码
迁入本包后会指向 runtime/ 子目录，导致路径整体漂移；因此各功能簇搬移时
一律改用这里的 PROJECT_ROOT。
"""
import os

# runtime/ 的上一级 = 项目根目录
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
