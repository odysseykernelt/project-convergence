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


if __name__ == "__main__":
    unittest.main()
