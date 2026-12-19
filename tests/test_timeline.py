# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""时间树 / 逐月目录 / 关键词搜索（上下文版）测试。

运行：python -m unittest tests.test_timeline -v   （工作目录为项目根）
"""
import datetime
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import _tmp_paths  # noqa: E402

_tmp_paths.install_data_root()  # noqa: E402  须在导入 runtime 前执行：重定向数据根

from runtime.config import BJ_TZ  # noqa: E402
from runtime import ledger_anchor as la  # noqa: E402

TODAY = "2026-12-16"


def _wd(ds):
    return la.WEEKDAY_CN[datetime.date.fromisoformat(ds).weekday()]


class TestTimeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 独占的 tempfile 目录，不写入父目录的 .conv-glm1-tests/
        cls.base = tempfile.mkdtemp(prefix="conv-timeline-")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.base, ignore_errors=True)

    def setUp(self):
        self.dir = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir, exist_ok=True)
        self.l0 = os.path.join(self.dir, "L0_events.jsonl")
        self.rolling = os.path.join(self.dir, "qa_rolling.txt")

    def _write_l0(self, rows):
        with open(self.l0, "w", encoding="utf-8", newline="\n") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    def _write_rolling(self, lines):
        with open(self.rolling, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")

    # ---------- 骨架 ----------

    def test_skeleton_today_detailed_and_month_lines(self):
        self._write_rolling([
            "· 2026-12-16 上午·写｜他说周五要交稿",
            "· 2026-12-16 上午｜自动汇总线",
            "· 2026-12-15 下午｜昨天的行",
        ])
        self._write_l0([
            {"ts": "2026-12-16T10:00:00+08:00", "text": "早上他在赶工"},
            {"ts": "2026-12-15T09:00:00+08:00", "text": "更早的流水"},
        ])
        out = la.timeline_skeleton(self.l0, self.rolling, today=TODAY)
        # 首行：覆盖范围 + 今天 + 两个入口
        first = out.splitlines()[0]
        self.assertIn("今天是 2026-12-16", first)
        self.assertIn("read_timeline", first)
        self.assertIn("search_timeline", first)
        # 今天的手写日行整行展示（含 ·写 行）
        self.assertIn("· 今天｜他说周五要交稿", out)
        self.assertIn("· 今天｜自动汇总线", out)
        self.assertIn("今天 L0：1 条", out)
        # 本月今天之前的每天一行
        self.assertIn("· 12-15（%s）日行 1 条" % _wd("2026-12-15"), out)

    def test_skeleton_earlier_month_lines_with_diary(self):
        self._write_rolling([
            "· 2026-11-04 上午｜月初的行",
            "· 2026-11-05 下午·写｜月中手写",
            "· 2026-11 月记｜那个月很忙",
        ])
        self._write_l0([
            {"ts": "2026-11-04T09:00:00+08:00", "text": "l0 一条"},
        ])
        out = la.timeline_skeleton(self.l0, self.rolling, today=TODAY)
        # L0 的 11-04 一条并入月份聚合（2 手写行 + 1 L0 = 3 行）
        self.assertIn("· 2026-11｜有话 2 天 · 3 行 · 11-04~11-05｜月记：那个月很忙", out)
        self.assertNotIn("月记未写", out)

    def test_skeleton_month_without_diary_marks_unwritten(self):
        self._write_rolling(["· 2026-11-04 上午｜月初的行"])
        out = la.timeline_skeleton("", self.rolling, today=TODAY)
        self.assertIn("· 2026-11｜有话 1 天 · 1 行 · 11-04~11-04｜月记未写", out)
        # 无 L0 文件（空路径）也照常出骨架
        self.assertIn("今天是 2026-12-16", out)

    def test_skeleton_empty_when_no_data(self):
        self.assertEqual(la.timeline_skeleton("", self.rolling, today=TODAY), "")
        self.assertEqual(la.timeline_skeleton(self.l0, self.rolling, today=TODAY), "")

    def test_skeleton_ignores_future_days(self):
        self._write_rolling(["· 2026-12-20 上午｜未来的行"])
        out = la.timeline_skeleton("", self.rolling, today=TODAY)
        self.assertNotIn("12-20", out)

    # ---------- L0 ts 解析与缓存 ----------

    def test_l0_accepts_iso_and_epoch_ts(self):
        self._write_l0([
            {"ts": "2026-12-15T10:00:00Z", "text": "UTC ISO"},       # Z 后缀换算为北京时间 18:00，同一日
            {"ts": "2026-12-16 08:00", "text": "无时区 ISO 按北京时间"},
            {"ts": 1797408000.0, "text": "epoch"},                    # 2026-12-16 08:00 北京
            {"ts": "不是时间", "text": "坏行跳过"},
        ])
        tl = la.build_timeline(self.l0)
        days = sorted(tl["days"])
        self.assertEqual(days, ["2026-12-15", "2026-12-16"])
        self.assertEqual(tl["days"]["2026-12-15"]["msgs"], 1)
        self.assertEqual(tl["days"]["2026-12-16"]["msgs"], 2)

    def test_timeline_cache_key_includes_path(self):
        a = os.path.join(self.dir, "a.jsonl")
        b = os.path.join(self.dir, "b.jsonl")
        with open(a, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": "2026-12-15T10:00:00+08:00", "text": "a"}) + "\n")
        with open(b, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": "2026-12-15T10:00:00+08:00", "text": "a"}) + "\n")
            f.write(json.dumps({"ts": "2026-12-16T10:00:00+08:00", "text": "b"}) + "\n")
        tl_a = la.build_timeline(a)
        self.assertNotIn("2026-12-16", tl_a["days"])
        tl_b = la.build_timeline(b)
        self.assertIn("2026-12-16", tl_b["days"])   # 同一日期、不同路径不共用缓存
        tl_a2 = la.build_timeline(a)
        self.assertNotIn("2026-12-16", tl_a2["days"])

    # ---------- 月目录 ----------

    def test_month_detail_lists_rolling_day_lines(self):
        self._write_rolling([
            "· 2026-12-15 上午｜第一天的行",
            "· 2026-12-15 上午·写｜第一天的手写",
            "· 2026-12-16 上午｜今天的行",
        ])
        self._write_l0([
            {"ts": "2026-12-15T09:00:00+08:00", "text": "早"},
            {"ts": "2026-12-16T10:00:00+08:00", "text": "今早"},
        ])
        out = la.timeline_month_detail(self.l0, self.rolling, "2026-12")
        self.assertIn("【时间树·2026-12】", out)
        self.assertIn("日行：上午｜第一天的行", out)      # 普通日行（沿用摘句格式）
        self.assertIn("日行：上午｜今天的行", out)

    # ---------- 搜索 ----------

    def test_search_hits_rolling_and_l0(self):
        self._write_rolling([
            "· 2026-12-16 上午·写｜他说周五要交稿",
            "· 2026-12-10 下午｜看了部老电影",
        ])
        self._write_l0([
            {"ts": "2026-12-16T10:00:00+08:00", "text": "我在排查内存泄漏"},
            {"ts": "2026-12-14T21:00:00+08:00", "text": "TODO 清单列好了"},
        ])
        hits = la.search_timeline_hits(self.l0, self.rolling, "交稿")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["source"], "日行")
        self.assertEqual(hits[0]["time_or_slot"], "上午·写")
        self.assertIn("他说周五要交稿", hits[0]["text"])

        hits = la.search_timeline_hits(self.l0, self.rolling, "内存")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["source"], "消息")
        self.assertEqual(hits[0]["time_or_slot"], "10:00")

        # 多词需全部命中
        self.assertEqual(len(la.search_timeline_hits(self.l0, self.rolling, "周五 交稿")), 1)
        self.assertEqual(la.search_timeline_hits(self.l0, self.rolling, "周五 内存"), [])
        # 大小写不敏感
        self.assertEqual(len(la.search_timeline_hits(self.l0, self.rolling, "todo")), 1)

        # 日期闭区间过滤
        hits = la.search_timeline_hits(self.l0, self.rolling, "泄漏", start="2026-12-15", end="2026-12-16")
        self.assertEqual(len(hits), 1)
        hits = la.search_timeline_hits(self.l0, self.rolling, "泄漏", start="2026-12-01", end="2026-12-14")
        self.assertEqual(hits, [])

        # 结果按日期从新到旧排序（「了」命中 12-14 的 TODO 行与 12-10 的电影行）
        hits = la.search_timeline_hits(self.l0, self.rolling, "了")
        dates = [h["date"] for h in hits]
        self.assertEqual(dates, sorted(dates, reverse=True))

        # limit
        hits = la.search_timeline_hits(self.l0, self.rolling, "了", limit=1)
        self.assertEqual(len(hits), 1)

    def test_search_format_and_empty_reply(self):
        self._write_rolling(["· 2026-12-16 上午·写｜他说周五要交稿"])
        self._write_l0([{"ts": "2026-12-16T10:00:00+08:00", "text": "我在排查内存泄漏"}])
        out = la.search_timeline(self.l0, self.rolling, "交稿")
        self.assertIn("【时间树搜索「交稿」】命中 1 条", out)
        self.assertIn("· 2026-12-16 上午·写 [日行] 他说周五要交稿", out)
        out = la.search_timeline(self.l0, self.rolling, "内存")
        self.assertIn("· 2026-12-16 10:00 [消息] 我在排查内存泄漏", out)
        out = la.search_timeline(self.l0, self.rolling, "不存在的词")
        self.assertEqual(out, "没有找到匹配「不存在的词」的记录（不要凭印象编）。")

    def test_search_truncates_long_text(self):
        self._write_rolling(["· 2026-12-16 上午｜" + "长" * 200])
        out = la.search_timeline(self.l0, self.rolling, "长长")
        line = [l for l in out.splitlines() if "[日行]" in l][0]
        self.assertIn("…", line)
        self.assertLessEqual(len(line.split("] ", 1)[1]), 121)

    def test_empty_query_returns_no_hits(self):
        self.assertEqual(la.search_timeline_hits(self.l0, self.rolling, "  "), [])


if __name__ == "__main__":
    unittest.main()
