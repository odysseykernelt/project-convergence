# -*- coding: utf-8 -*-
"""验证 python/bridge.py：stdin/stdout JSON、ensure/rename/append/inject。"""
import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
WORKSPACE = os.path.dirname(PLUGIN_ROOT)
REPO = next(
    (d for d in (
        os.environ.get("CONVERGENCE_REPO"),
        WORKSPACE,
        os.path.join(WORKSPACE, "project-convergence"),
    ) if d and os.path.isfile(os.path.join(d, "runtime", "memory_stores.py"))),
    os.path.join(WORKSPACE, "project-convergence"),
)
BRIDGE = os.path.join(PLUGIN_ROOT, "python", "bridge.py")
BASE = os.path.join(WORKSPACE, ".conv-mem-bridge-tests")


def call(root, command, payload):
    try:
        p = subprocess.run(
            [sys.executable, BRIDGE, "--repo", REPO, "--root", root, command],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
        )
    except PermissionError as exc:
        raise unittest.SkipTest("Windows 沙箱拦了 CreatePipe（WinError 5）：" + str(exc))
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    out = json.loads(p.stdout.decode("utf-8").strip().splitlines()[-1])
    return out


class BridgeTest(unittest.TestCase):
    def setUp(self):
        # 每个测试使用独立 root：test_bind 会创建 persona，共享 root 会使
        # test_ensure 的「默认不创建人格库」断言失败（按测试名排序 bind 先执行）。
        import shutil
        self.root = os.path.join(BASE, self._testMethodName)
        shutil.rmtree(self.root, ignore_errors=True)
        os.makedirs(self.root, exist_ok=True)

    def test_ensure_append_inject_rename(self):
        o = call(self.root, "ensure", {"session_id": "s1", "agent_id": "a1", "cwd": "C:/proj/One"})
        self.assertTrue(o["ok"], o)
        sid = o["session"]["id"]
        pid = o["project"]["id"]
        self.assertEqual(o["project"]["name"], "One")

        # 换一个 agent（同 cwd 的深层目录）应共享项目库
        o2 = call(self.root, "ensure", {"session_id": "s2", "agent_id": "a2", "cwd": "C:/proj/One/sub"})
        self.assertEqual(o2["project"]["id"], pid)
        self.assertNotEqual(o2["session"]["id"], sid)

        a = call(self.root, "append", {"session_id": "s1", "event": {
            "type": "message", "role": "user", "text": "今天调了记忆库", "source_seq": 1,
        }})
        self.assertTrue(a["ok"], a)
        inject = call(self.root, "inject", {"session_id": "s1"})
        self.assertTrue(inject["ok"], inject)
        self.assertIn("本会话工作记忆", inject["result"])
        self.assertIn("项目记忆库「One」", inject["result"])

        r = call(self.root, "remember", {
            "session_id": "s1", "content": "项目记忆库支持重命名，多 Agent 按 cwd 共享",
            "keywords": ["rename", "share"], "author": "user",
        })
        self.assertTrue(r["ok"], r)
        rec = call(self.root, "recall", {"session_id": "s1", "query": "rename 共享", "limit": 5})
        self.assertTrue(rec["ok"], rec)
        self.assertTrue(any("重命名" in h["content"] for h in rec["hits"]))

        ren = call(self.root, "rename", {"session_id": "s1", "name": "共享记忆库"})
        self.assertTrue(ren["ok"], ren)
        self.assertEqual(ren["id"], pid)
        self.assertEqual(ren["name"], "共享记忆库")

        status = call(self.root, "status", {"session_id": "s1"})
        self.assertTrue(status["ok"], status)
        projects = [s for s in status["stores"] if s["kind"] == "project"]
        self.assertTrue(any(s["id"] == pid and s["name"] == "共享记忆库" for s in projects))
        # 默认不创建也不注入人格库
        self.assertFalse(any(s["kind"] == "persona" for s in status["stores"]))
        # runtimeVersion 跟随当前 runtime（0.1.x），不写死具体号
        import re as _re
        self.assertRegex(str(status["runtimeVersion"]), r"^0\.\d+\.\d+$")
        self.assertEqual(status["storeSchema"], 1)
        self.assertTrue(status["admissionPolicy"].startswith("admission-"))
        self.assertIn("serviceVersion", status)
        self.assertIn("registrySchema", status)
        self.assertIn("expectedStoreSchema", status)

    def test_bind_and_import_persona(self):
        proj_dir = os.path.join(BASE, "work-proj")
        os.makedirs(proj_dir, exist_ok=True)
        b = call(self.root, "bind", {"cwd": proj_dir, "name": "共享工程"})
        self.assertTrue(b["ok"], b)
        self.assertEqual(b["project"]["kind"], "project")
        self.assertIn(proj_dir, b["project"]["cwd_bindings"])

        src = os.path.join(BASE, "persona-dir")
        os.makedirs(src, exist_ok=True)
        with open(os.path.join(src, "a.md"), "w", encoding="utf-8") as fh:
            fh.write("# 性格\n\n外松内紧。\n")
        with open(os.path.join(src, "b.md"), "w", encoding="utf-8") as fh:
            fh.write("说话先给结论。\n")
        imp = call(self.root, "import_persona", {"path": src})
        self.assertTrue(imp["ok"], imp)
        self.assertEqual(len(imp["files"]), 2)
        self.assertGreater(imp["chars"], 5)

        p = call(self.root, "persona", {})
        self.assertTrue(p["ok"], p)
        self.assertIn("外松内紧", p["content"])

        o = call(self.root, "ensure", {"session_id": "s-persona", "cwd": proj_dir, "agent_id": "a3"})
        inject = call(self.root, "inject", {"session_id": "s-persona"})
        # 默认关闭人格，且不按「第一个」自动选
        self.assertNotIn("人格记忆", inject["result"])
        inject_on = call(self.root, "inject", {"session_id": "s-persona", "include_persona": True})
        self.assertNotIn("人格记忆", inject_on["result"])
        # 显式 persona_id 才注入
        stores = call(self.root, "status", {"create_persona": True})["stores"]
        persona_id = next(s["id"] for s in stores if s["kind"] == "persona")
        inject_p = call(self.root, "inject", {"session_id": "s-persona", "include_persona": True, "persona_id": persona_id})
        self.assertIn("人格记忆", inject_p["result"])
        self.assertIn("外松内紧", inject_p["result"])


    def test_inject_labels(self):
        o = call(self.root, "ensure", {"session_id": "s-labels", "agent_id": "a1", "cwd": "C:/proj/Labels"})
        self.assertTrue(o["ok"], o)
        for seq, role, text in ((1, "user", "在吗"), (2, "assistant", "在")):
            a = call(self.root, "append", {"session_id": "s-labels", "event": {
                "type": "message", "role": role, "text": text, "source_seq": seq,
            }})
            self.assertTrue(a["ok"], a)
        inj = call(self.root, "inject", {"session_id": "s-labels", "user_label": "小黑猫", "assistant_label": "小肥鱼"})
        self.assertTrue(inj["ok"], inj)
        self.assertIn("- 小黑猫: 在吗", inj["result"])
        self.assertIn("- 小肥鱼: 在", inj["result"])
        inj2 = call(self.root, "inject", {"session_id": "s-labels"})
        self.assertIn("- 用户: 在吗", inj2["result"])
        self.assertIn("- 助手: 在", inj2["result"])

    def test_activity_and_inject_tail(self):
        o = call(self.root, "ensure", {"session_id": "s-act", "agent_id": "a1", "cwd": "C:/proj/Act"})
        self.assertTrue(o["ok"], o)
        r0 = call(self.root, "activity", {"session_id": "s-act"})
        self.assertTrue(r0["ok"], r0)
        self.assertFalse(r0["saved"])
        self.assertEqual(r0["activity"]["summary"], "")

        w = call(self.root, "activity", {
            "session_id": "s-act", "summary": "今天定方案，明天继续", "key_quotes": ["原话一"],
            "open_items": ["今天写测试", "旧任务"], "closed": ["旧任务"], "date": "2026-12-23",
        })
        self.assertTrue(w["ok"], w)
        self.assertTrue(w["saved"])
        act = w["activity"]
        self.assertEqual(act["summary"], "2026-12-23定方案，2026-12-24继续")
        self.assertEqual(act["key_quotes"], ["原话一"])
        self.assertEqual(act["open_items"], ["2026-12-23写测试"])

        # 合并：旧摘要保留；原话旧+新去重留 3；closed 移除旧事项
        w2 = call(self.root, "activity", {
            "session_id": "s-act", "key_quotes": ["原话一", "原话二", "原话三", "原话四"],
            "open_items": ["旧任务"], "closed": ["2026-12-23写测试"], "date": "2026-12-23",
        })
        self.assertTrue(w2["ok"], w2)
        self.assertEqual(w2["activity"]["summary"], "2026-12-23定方案，2026-12-24继续")
        self.assertEqual(w2["activity"]["key_quotes"], ["原话一", "原话二", "原话三"])
        self.assertEqual(w2["activity"]["open_items"], ["旧任务"])

        inj = call(self.root, "inject", {"session_id": "s-act"})
        self.assertTrue(inj["ok"], inj)
        self.assertIn("【近期活动线索】（你正在进行的话题/事项，折叠后仍持续可见）", inj["result"])
        self.assertIn("- 进行中：2026-12-23定方案，2026-12-24继续", inj["result"])
        self.assertIn("- 原话：原话一", inj["result"])
        self.assertIn("- 未完成：旧任务", inj["result"])

    def test_search(self):
        o = call(self.root, "ensure", {"session_id": "s-search", "agent_id": "a1", "cwd": "C:/proj/Search"})
        self.assertTrue(o["ok"], o)
        o2 = call(self.root, "ensure", {"session_id": "s-search2", "agent_id": "a2", "cwd": "C:/proj/Search/sub"})
        self.assertTrue(o2["ok"], o2)
        a = call(self.root, "append", {"session_id": "s-search", "event": {
            "type": "message", "role": "user", "text": "我们讨论了 memory_search 的关键词搜索", "source_seq": 1,
        }})
        self.assertTrue(a["ok"], a)
        a2 = call(self.root, "append", {"session_id": "s-search", "event": {
            "type": "message", "role": "user",
            "text": "<system-reminder>折叠提醒里的 memory_search 不应被搜到</system-reminder>", "source_seq": 2,
        }})
        self.assertTrue(a2["ok"], a2)
        r = call(self.root, "remember", {
            "session_id": "s-search", "content": "项目记忆库支持跨库检索 memory_search",
            "keywords": ["memory_search"], "author": "user",
        })
        self.assertTrue(r["ok"], r)
        w = call(self.root, "activity", {"session_id": "s-search", "summary": "进行中的 memory_search 接入", "date": "2026-12-23"})
        self.assertTrue(w["ok"], w)

        res = call(self.root, "search", {"session_id": "s-search", "query": "memory_search"})
        self.assertTrue(res["ok"], res)
        fields = [h["field"] for h in res["hits"]]
        self.assertIn("L1", fields)
        self.assertIn("L2", fields)
        self.assertIn("L1.5/summary", fields)
        self.assertTrue(all("折叠提醒" not in h["snippet"] for h in res["hits"]), "system-reminder 噪声不应命中")
        self.assertTrue(res["total"] >= 3, res)

        # 多个词 AND + 大小写不敏感
        andres = call(self.root, "search", {"session_id": "s-search", "query": "MEMORY_SEARCH 关键词搜索"})
        self.assertTrue(andres["ok"], andres)
        self.assertEqual(andres["total"], 1)
        self.assertEqual(andres["hits"][0]["field"], "L1")
        self.assertIn("关键词搜索", andres["hits"][0]["snippet"])

        # scope：project 只搜项目库；session 只搜当前会话
        proj = call(self.root, "search", {"session_id": "s-search", "query": "memory_search", "scope": "project"})
        self.assertTrue(proj["ok"], proj)
        self.assertTrue(all(h["session_id"] is None for h in proj["hits"]), proj["hits"])
        sess = call(self.root, "search", {"session_id": "s-search", "query": "memory_search", "scope": "session"})
        self.assertTrue(sess["ok"], sess)
        self.assertTrue(all(h["session_id"] == "s-search" for h in sess["hits"]), sess["hits"])
        self.assertTrue(all(not str(h["field"]).startswith("L2") for h in sess["hits"]), sess["hits"])

        # 没命中：hint + 近邻线索
        miss = call(self.root, "search", {"session_id": "s-search", "query": "memory_search never"})
        self.assertTrue(miss["ok"], miss)
        self.assertEqual(miss["total"], 0)
        self.assertIn("hint", miss)
        self.assertIn("nearby", miss)

        # 时间过滤
        fut = call(self.root, "search", {"session_id": "s-search", "query": "memory_search", "start": "2099-01"})
        self.assertTrue(fut["ok"], fut)
        self.assertEqual(fut["total"], 0)

        # 空 query / 非法 scope / 非法日期 报错
        self.assertFalse(call(self.root, "search", {"session_id": "s-search", "query": "  "})["ok"])
        self.assertFalse(call(self.root, "search", {"session_id": "s-search", "query": "x", "scope": "everything"})["ok"])
        self.assertFalse(call(self.root, "search", {"session_id": "s-search", "query": "x", "start": "2026"})["ok"])


if __name__ == "__main__":
    unittest.main()
