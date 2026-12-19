# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""会话工作记忆库 + 可重命名共享项目库的测试。

运行：python -m unittest tests.test_memory_stores -v   （工作目录为项目根）
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from runtime import memory_stores as ms  # noqa: E402


class TestMemoryStores(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 测试数据放在仓库外的临时目录，由 TemporaryDirectory 保证清理，
        # 避免在仓库树外残留测试目录。
        cls._tmp = tempfile.TemporaryDirectory(prefix="conv-mem-tests-")
        cls.base = cls._tmp.name

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self.root = os.path.join(self.base, self._testMethodName)
        shutil.rmtree(self.root, ignore_errors=True)
        self.store = ms.MemoryStore(self.root)
        self.proj_cwd = os.path.join(self.root, "work", "alpha")
        os.makedirs(self.proj_cwd, exist_ok=True)

    def _ensure(self, sid="session-1", cwd=None, agent_id="agent-1"):
        return self.store.ensure_session(sid, agent_id=agent_id, cwd=cwd or self.proj_cwd)

    def test_session_project_binding_is_shared_by_cwd(self):
        a = self._ensure("session-a")
        b = self._ensure("session-b")
        sub = os.path.join(self.proj_cwd, "sub")
        os.makedirs(sub, exist_ok=True)
        c = self._ensure("session-c", cwd=sub)
        self.assertEqual(a["project"]["id"], b["project"]["id"])
        self.assertEqual(a["project"]["id"], c["project"]["id"])
        self.assertEqual(a["project"]["name"], "alpha")
        self.assertNotEqual(a["session"]["id"], b["session"]["id"])

        other_cwd = os.path.join(self.root, "work", "beta")
        os.makedirs(other_cwd, exist_ok=True)
        d = self._ensure("session-d", cwd=other_cwd)
        self.assertNotEqual(a["project"]["id"], d["project"]["id"])
        self.assertEqual(d["project"]["name"], "beta")

    def test_rename_keeps_id_and_directory_and_new_sessions_find_it(self):
        a = self._ensure("session-a")
        old = a["project"]
        renamed = self.store.rename_store("共享 alpha（多 Agent）", store_id=old["id"])
        self.assertEqual(renamed["id"], old["id"])
        self.assertEqual(renamed["name"], "共享 alpha（多 Agent）")
        self.assertIn("alpha", renamed["previous_names"])
        self.assertTrue(os.path.isdir(self.store._store_dir(renamed)))

        b = self._ensure("session-b")
        self.assertEqual(b["project"]["id"], old["id"])
        self.assertEqual(b["project"]["name"], "共享 alpha（多 Agent）")
        # 按现名重命名同样有效
        again = self.store.rename_store("Alpha Shared", store="共享 alpha（多 Agent）")
        self.assertEqual(again["id"], old["id"])
        self.assertEqual(again["name"], "Alpha Shared")
        self.assertEqual(self.store.get_store(old["id"])["name"], "Alpha Shared")

    def test_rename_rejects_duplicate_and_invalid_names(self):
        a = self._ensure("session-a")
        other_cwd = os.path.join(self.root, "work", "beta")
        os.makedirs(other_cwd, exist_ok=True)
        d = self._ensure("session-d", cwd=other_cwd)

        with self.assertRaises(ValueError):
            self.store.rename_store(d["project"]["name"], store_id=a["project"]["id"])
        with self.assertRaises(ValueError):
            self.store.rename_store("   ", store_id=a["project"]["id"])
        with self.assertRaises(ValueError):
            self.store.rename_store("bad/name", store_id=a["project"]["id"])
        with self.assertRaises(KeyError):
            self.store.rename_store("新名字", store_id="proj-nope")

    def test_session_events_are_hash_chained_deduped_and_rolled(self):
        self._ensure("session-a")
        for i in range(ms.L1_MAX_MESSAGES + 3):
            role = "user" if i % 2 == 0 else "assistant"
            self.store.record_message("session-a", role, "msg-%d" % i, source_seq=i)
        # 重复的 seq 被忽略
        dup = self.store.record_message("session-a", "user", "msg-0", source_seq=0)
        self.assertTrue(dup.get("duplicate"))
        anchor = self.store.record_code_view("session-a", os.path.join(self.proj_cwd, "a.py"), offset=10, limit=20, sha256="ab" * 32, source_seq=999)

        state = self.store.session_state("session-a")
        self.assertEqual(len(state["messages"]), ms.L1_MAX_MESSAGES)
        self.assertEqual(state["messages"][0]["text"], "msg-3")
        self.assertEqual(state["messages"][-1]["text"], "msg-%d" % (ms.L1_MAX_MESSAGES + 2))
        self.assertEqual(len(state["anchors"]), 1)
        self.assertEqual(state["anchors"][0]["path"], os.path.join(self.proj_cwd, "a.py"))
        self.assertEqual(state["anchors"][0]["sha256"], "ab" * 32)
        self.assertEqual(anchor["seq"], ms.L1_MAX_MESSAGES + 4)

        l0_path = os.path.join(self.store._store_dir(state["session"]), "L0_events.jsonl")
        with open(l0_path, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(rows), ms.L1_MAX_MESSAGES + 4)
        prev = ""
        for row in rows:
            self.assertEqual(row["prev_hash"], prev)
            self.assertEqual(row["hash"], ms._chain_hash(row))
            prev = row["hash"]

    def test_project_memory_remember_recall_and_injection(self):
        a = self._ensure("session-a")
        pid = a["project"]["id"]
        e1 = self.store.remember_project(pid, "项目用 DSH 会话工作记忆库", keywords="记忆,DSH", topic="架构", session_id="session-a")
        e2 = self.store.remember_project(pid, "今天确认了重命名不改 storeId", keywords="重命名,storeId", topic="设计")
        self.assertTrue(e1["id"].startswith("dsh-"))
        self.assertEqual(e2["date"], ms._today())
        # Agent 写入默认是候选，批准前不进召回
        self.assertEqual(e1["status"], "candidate")
        self.assertEqual(self.store.recall_project(pid, "DSH 记忆", limit=5)["entries"], [])
        self.assertEqual(len(self.store.list_project_candidates(pid)), 2)
        ok1 = self.store.approve_project_entry(pid, e1["id"])
        self.store.approve_project_entry(pid, e2["id"])
        self.assertEqual(ok1["status"], "active")

        found = self.store.recall_project(pid, "DSH 记忆", limit=5)
        self.assertEqual(found["entries"][0]["id"], e1["id"])
        self.assertGreaterEqual(found["total"], 2)

        self.store.record_message("session-a", "user", "帮我看看会话记忆", source_seq=1)
        self.store.record_code_view("session-a", os.path.join(self.proj_cwd, "x.py"), offset=1, limit=30, source_seq=2)
        text = self.store.build_injection(session_id="session-a")
        self.assertIn("本会话工作记忆", text)
        self.assertIn("用户: 帮我看看会话记忆", text)
        self.assertIn("项目记忆库「alpha」", text)
        self.assertIn("项目用 DSH 会话工作记忆库", text)
        self.assertIn("重命名不改 storeId", text)
        self.assertIn("x.py:1-30", text)

        # 重命名立即反映到注入文本，id 不变
        self.store.rename_store("共享记忆库", store_id=pid)
        text2 = self.store.build_injection(session_id="session-a")
        self.assertIn("项目记忆库「共享记忆库」", text2)

    def test_append_to_missing_session_is_an_error(self):
        with self.assertRaises(KeyError):
            self.store.record_message("missing", "user", "hi")

    def test_bind_project_creates_or_finds_shared_store(self):
        rec = self.store.bind_project(self.proj_cwd, name="共享项目")
        self.assertEqual(rec["kind"], "project")
        self.assertEqual(rec["name"], "共享项目")
        self.assertIn(self.proj_cwd, rec["cwd_bindings"])
        sub = os.path.join(self.proj_cwd, "pkg")
        os.makedirs(sub, exist_ok=True)
        again = self.store.bind_project(sub)
        self.assertEqual(again["id"], rec["id"])
        with self.assertRaises(ValueError):
            self.store.bind_project(os.path.join(self.root, "not-a-dir"))

    def test_persona_folder_import_merges_markdown_and_injects(self):
        empty = self.store.ensure_session("s-empty", cwd=self.proj_cwd)
        self.assertTrue(any(s["kind"] == "persona" for s in self.store.list_stores()))
        persona = next(s for s in self.store.list_stores() if s["kind"] == "persona")
        self.assertEqual(persona["name"], ms.PERSONA_NAME)

        folder = os.path.join(self.root, "persona-src")
        os.makedirs(os.path.join(folder, "sub"), exist_ok=True)
        with open(os.path.join(folder, "01-我.md"), "w", encoding="utf-8") as fh:
            fh.write("# 我是谁\n\n我是测试助手，桌宠兼技术搭子。\n")
        with open(os.path.join(folder, "sub", "02-规矩.md"), "w", encoding="utf-8") as fh:
            fh.write("说话先给结论。\n")
        with open(os.path.join(folder, "忽略.txt"), "w", encoding="utf-8") as fh:
            fh.write("不该被导入\n")

        out = self.store.import_persona_dir(folder)
        self.assertEqual(len(out["files"]), 2)
        self.assertEqual(out["files"][0], "01-我.md")
        self.assertIn("sub/02-规矩.md", out["files"])
        self.assertGreater(out["chars"], 10)
        self.assertEqual(out["store"]["id"], persona["id"])

        read = self.store.read_persona()
        self.assertIn("我是测试助手，桌宠兼技术搭子", read["content"])
        self.assertIn("说话先给结论", read["content"])
        self.assertNotIn("不该被导入", read["content"])

        # 人格库必须显式给 persona_id 才注入，未指定时不自动挑第一个人格库
        text = self.store.build_injection(session_id="s-empty")
        self.assertNotIn("人格记忆", text)
        text = self.store.build_injection(session_id="s-empty", persona_id=persona["id"])
        self.assertIn("人格记忆", text)
        self.assertIn("我是测试助手，桌宠兼技术搭子", text)

        renamed = self.store.rename_store("测试人格", store_id=persona["id"])
        self.assertEqual(renamed["kind"], "persona")
        self.assertEqual(renamed["name"], "测试人格")
        self.assertIn("人格记忆（测试人格）",
                      self.store.build_injection(session_id="s-empty", persona_id=persona["id"]))

        with self.assertRaises(ValueError):
            self.store.import_persona_dir(os.path.join(self.root, "no-such-folder"))
        empty_folder = os.path.join(self.root, "empty-persona")
        os.makedirs(empty_folder, exist_ok=True)
        with self.assertRaises(ValueError):
            self.store.import_persona_dir(empty_folder)


    def test_corrupt_registry_fails_closed_and_recovers_from_backup(self):
        self._ensure("session-a")
        # 再写一次注册表，使第一份正常状态留存为 .bak
        self.store.rename_store("改名后的库", store_id=self.store.ensure_session("session-a", cwd=self.proj_cwd)["project"]["id"])
        with open(self.store.registry_path, "r", encoding="utf-8") as fh:
            good = fh.read()
        with open(self.store.registry_path, "w", encoding="utf-8") as fh:
            fh.write("{ this is not json")
        with self.assertRaises(ms.MemoryCorruptError):
            self.store.ensure_session("session-b", cwd=self.proj_cwd)
        with self.assertRaises(ms.MemoryCorruptError):
            self.store.list_stores()
        # 保留原始损坏字节，不静默当作空库处理
        with open(self.store.registry_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "{ this is not json")
        out = self.store.recover()
        self.assertTrue(out["ok"], out)
        with open(self.store.registry_path, "r", encoding="utf-8") as fh:
            restored = json.load(fh)
        self.assertTrue(restored.get("stores"))
        self.store.ensure_session("session-b", cwd=self.proj_cwd)

    def test_corrupt_l2_fails_closed_and_recovers_from_backup(self):
        a = self._ensure("session-a")
        pid = a["project"]["id"]
        self.store.remember_project(pid, "第一条有效记忆", keywords="有效", author="user")
        self.store.remember_project(pid, "第二条有效记忆", keywords="有效2", author="user")
        l2 = os.path.join(self.store._store_dir(a["project"]), "L2_long_term.json")
        with open(l2, "r", encoding="utf-8") as fh:
            good = fh.read()
        with open(l2, "w", encoding="utf-8") as fh:
            fh.write("[broken")
        with self.assertRaises(ms.MemoryCorruptError):
            self.store.remember_project(pid, "第三条不该覆盖", author="user")
        with open(l2, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "[broken")
        out = self.store.recover(pid)
        self.assertTrue(out["ok"], out)
        # .bak 是最后一次成功写入前的状态（仅含第一条）
        entries = self.store.recall_project(pid, "有效", limit=10)["entries"]
        self.assertTrue(any("第一条有效记忆" in e["content"] for e in entries))
        self.assertFalse(any("第三条不该覆盖" in e["content"] for e in entries))

    def test_remember_redacts_secrets_and_user_supplied_tokens(self):
        a = self._ensure("session-a")
        pid = a["project"]["id"]
        e = self.store.remember_project(pid, "调接口用 api_key=sk-abc1234567890abcdef 别泄露", author="user")
        self.assertNotIn("sk-abc1234567890abcdef", e["content"])
        self.assertIn("[已脱敏]", e["content"])
        self.assertEqual(e["redacted"], 1)
        self.store.record_message("session-a", "user", "Authorization: Bearer abcdefghijklmnopqrstu", source_seq=7)
        state = self.store.session_state("session-a")
        self.assertNotIn("abcdefghijklmnopqrstu", state["messages"][-1]["text"])
        self.assertIn("[已脱敏]", state["messages"][-1]["text"])

    def test_agent_candidate_flow_request_id_and_reject(self):
        a = self._ensure("session-a")
        pid = a["project"]["id"]
        e1 = self.store.remember_project(pid, "Agent 提出的记忆", author="agent", request_id="req-1")
        self.assertEqual(e1["status"], "candidate")
        dup = self.store.remember_project(pid, "Agent 提出的记忆", author="agent", request_id="req-1")
        self.assertTrue(dup.get("duplicate"))
        # 内容相同但 request_id 不同的条目仍按指纹去重
        dup2 = self.store.remember_project(pid, "Agent 提出的记忆", author="agent", request_id="req-2")
        self.assertTrue(dup2.get("duplicate"))
        self.assertEqual(len(self.store.list_project_candidates(pid)), 1)
        self.assertEqual(self.store.recall_project(pid, "Agent 提出的记忆")["entries"], [])
        self.store.approve_project_entry(pid, e1["id"])
        hits = self.store.recall_project(pid, "Agent 提出的记忆")["entries"]
        self.assertEqual([h["id"] for h in hits], [e1["id"]])
        e2 = self.store.remember_project(pid, "另一条该被驳回的记忆", author="agent")
        self.store.reject_project_entry(pid, e2["id"])
        self.assertEqual(self.store.list_project_candidates(pid), [])
        self.assertEqual(self.store.recall_project(pid, "另一条该被驳回的记忆")["entries"], [])

    def _dead_pid(self):
        """构造一个确定已退出的 pid（Windows/Linux 通用）。沙箱禁止起子进程时退回 999999。"""
        try:
            import subprocess
        except ImportError:
            subprocess = None
        if subprocess is not None:
            try:
                p = subprocess.Popen([sys.executable, "-c", "pass"])
                p.wait(timeout=30)
                if not ms._pid_alive(p.pid):
                    return p.pid
            except Exception:
                pass
        if ms._pid_alive(999999):
            self.skipTest("无法构造确定已退出的 pid")
        return 999999

    def _forge_lock(self, owner):
        """在测试根下伪造一把 .memory-store.lock（owner 为 owner.json 内容）。"""
        lock_dir = os.path.join(self.root, ".memory-store.lock")
        os.makedirs(lock_dir, exist_ok=True)
        with open(os.path.join(lock_dir, "owner.json"), "w", encoding="utf-8") as fh:
            json.dump(owner, fh)
        return lock_dir

    def test_injection_skips_system_reminder_user_entries(self):
        """任务3 出口兜底：<system-reminder> 提醒被记成 user 消息后，注入选最近 12 条
        之前要先跳过它们，真人/助手消息不被挤出窗口；长度预算不变。"""
        self._ensure("session-r")
        # 10 条完整提醒加 1 条被截断的提醒（无闭合标签）排在真人消息之后：
        # 不过滤时 messages[-12:] 全为提醒，真人消息无法进入窗口
        for i in range(10):
            self.store.record_message("session-r", "user",
                                      "<system-reminder>长期记忆提醒：请查看记忆库 %d</system-reminder>" % i,
                                      source_seq=i)
        self.store.record_message("session-r", "user",
                                  "<system-reminder>长期记忆提醒：这一条被 DSH 截断了，没有闭合标签",
                                  source_seq=100)
        self.store.record_message("session-r", "user", "真人消息甲", source_seq=101)
        self.store.record_message("session-r", "assistant", "助手回复乙", source_seq=102)
        self.store.record_message("session-r", "user", "真人消息丙", source_seq=103)
        text = self.store.build_injection(session_id="session-r")
        self.assertNotIn("长期记忆提醒", text)
        self.assertNotIn("<system-reminder", text)
        self.assertIn("真人消息甲", text)
        self.assertIn("真人消息丙", text)
        self.assertIn("助手回复乙", text)
        # 全是提醒、没有真人消息时，返回「还没有记录」而不是注入提醒内容
        self._ensure("session-r2")
        self.store.record_message("session-r2", "user",
                                  "<system-reminder>长期记忆提醒：只有提醒的会话</system-reminder>",
                                  source_seq=1)
        self.assertIn("还没有记录到本会话的对话",
                      self.store.build_injection(session_id="session-r2"))
        # 原长度预算不变
        self.assertEqual(ms.INJECT_SESSION_CHARS, 3200)
        self.assertEqual(ms.INJECT_LINE_CHARS, 280)

    def test_lock_blocks_live_owner_and_reaps_dead_owner(self):
        host = ms._host_id()
        self.assertTrue(host)  # socket.gethostname() 在 Windows/Linux 都应非空
        lock_a = ms._StoreLock(self.root, timeout=0.2)
        lock_a.__enter__()
        # 写入侧主机标识统一取 _host_id()（COMPUTERNAME 在 Linux 上为空）
        with open(os.path.join(lock_a.path, "owner.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh).get("host"), host)
        try:
            with self.assertRaises(TimeoutError):
                with ms._StoreLock(self.root, timeout=0.2):
                    pass
        finally:
            lock_a.__exit__(None, None, None)
        # 同主机且持有者 pid 已退出时可回收（Windows 与 Linux 走同一段逻辑，
        # 覆盖主机标识为空导致死锁永不回收的分支）
        dead = self._dead_pid()
        lock_dir = self._forge_lock({"token": "dead", "pid": dead, "host": host, "acquired": 1})
        with ms._StoreLock(self.root, timeout=2.0):
            pass  # 能进入说明死锁已被回收
        self.assertFalse(os.path.exists(lock_dir))

    def test_lock_unknown_host_uses_lease_age(self):
        # host 为空或未知（其他版本的写入方或跨机器残留）时无法核对 pid，只按租约 age 判断
        owner = {"token": "unknown", "pid": os.getpid(), "host": "", "acquired": 1}
        lock_dir = self._forge_lock(owner)
        lock = ms._StoreLock(self.root, timeout=0.1)
        # 租约还新：未知持有者不回收（即使 pid 还活着也只按 age 决定）
        self.assertFalse(lock._try_reap())
        self.assertTrue(os.path.exists(lock_dir))
        # 租约过期：按 age 回收
        old = time.time() - (lock.stale_after + 10)
        os.utime(lock_dir, (old, old))
        self.assertTrue(lock._try_reap())
        self.assertFalse(os.path.exists(lock_dir))

    def test_lock_corrupt_owner_grace_then_reap(self):
        # owner.json 损坏（创建者写入过程中断的形态）：
        # 宽限期内不直接 rmtree，该锁可能仍被其他进程持有
        lock_dir = os.path.join(self.root, ".memory-store.lock")
        os.makedirs(lock_dir, exist_ok=True)
        with open(os.path.join(lock_dir, "owner.json"), "w", encoding="utf-8") as fh:
            fh.write("{ not json")
        lock = ms._StoreLock(self.root, timeout=0.1)
        self.assertFalse(lock._try_reap())
        self.assertTrue(os.path.exists(lock_dir))
        old = time.time() - (max(lock.stale_after, 10.0) + 10)
        os.utime(lock_dir, (old, old))
        self.assertTrue(lock._try_reap())
        self.assertFalse(os.path.exists(lock_dir))

    def test_exit_does_not_delete_foreign_token_lock(self):
        lock = ms._StoreLock(self.root, timeout=0.5)
        lock.__enter__()
        # 锁被第三方重写（token 变化）时，__exit__ 不得删除该锁
        foreign = {"token": "someone-else", "pid": os.getpid(),
                   "host": ms._host_id(), "acquired": time.time()}
        with open(os.path.join(lock.path, "owner.json"), "w", encoding="utf-8") as fh:
            json.dump(foreign, fh)
        lock.__exit__(None, None, None)
        self.assertTrue(os.path.exists(lock.path))
        with open(os.path.join(lock.path, "owner.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), foreign)

    def test_exit_keeps_unreadable_owner_and_reap_recovers(self):
        lock = ms._StoreLock(self.root, timeout=0.5)
        lock.__enter__()
        with open(os.path.join(lock.path, "owner.json"), "w", encoding="utf-8") as fh:
            fh.write("{ broken")
        lock.__exit__(None, None, None)
        # owner.json 读不到时不删除，保留该锁；由 _try_reap 的过期逻辑回收
        self.assertTrue(os.path.exists(lock.path))
        old = time.time() - (max(lock.stale_after, 10.0) + 10)
        os.utime(lock.path, (old, old))
        with ms._StoreLock(self.root, timeout=2.0):
            pass
        self.assertFalse(os.path.exists(os.path.join(self.root, ".memory-store.lock")))

    def test_reap_never_steals_lock_rebuilt_by_new_owner(self):
        # 判定时读到的是过期锁信息，回收前锁已被新进程重建（owner token 变化）：
        # 二次核对不一致时不删除，避免误删其他进程的活跃锁
        fresh = {"token": "new-owner", "pid": os.getpid(), "host": ms._host_id(), "acquired": time.time()}
        lock_dir = self._forge_lock(fresh)
        lock = ms._StoreLock(self.root, timeout=0.2)
        stale_info = {"token": "old-dead", "pid": self._dead_pid(), "host": ms._host_id(), "acquired": 1}
        reads = [stale_info, fresh]  # 第一次读取返回过期信息（触发回收判定），第二次返回新 token
        real_read = lock._read_owner
        lock._read_owner = lambda: reads.pop(0) if reads else real_read()
        self.assertFalse(lock._try_reap())
        self.assertTrue(os.path.exists(lock_dir))
        with open(os.path.join(lock_dir, "owner.json"), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), fresh)  # 新持有者的锁保持不变

    def test_multiprocess_concurrent_remember_and_rename(self):
        """A-06: 3 个进程同时 ensure/remember/rename，不丢条目、不写坏 registry。"""
        import subprocess
        import sys
        worker = (
            "import sys, os\n"
            "sys.path.insert(0, os.path.join(os.getcwd(), 'runtime'))\n"
            "import memory_stores as ms\n"
            "tag = sys.argv[1]\n"
            "store = ms.MemoryStore(sys.argv[2])\n"
            "pid = store.ensure_project(os.path.join(sys.argv[2], 'proj'))['id']\n"
            "if tag == '0': store.rename_store('并发改名', store_id=pid)\n"
            "for i in range(5):\n"
            "    store.remember_project(pid, '并发条目 %s-%d' % (tag, i), author='user', request_id='%s-%d' % (tag, i))\n"
        )
        try:
            procs = [subprocess.Popen([sys.executable, "-c", worker, str(i), self.root],
                                      cwd=os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(3)]
        except (PermissionError, OSError) as e:
            self.skipTest("当前沙箱禁止起子进程，多进程锁测试需在允许 spawn 的环境跑：" + str(e))
        for p in procs:
            out, err = p.communicate(timeout=60)
            self.assertEqual(p.returncode, 0, err.decode("utf-8", "replace"))
        with open(self.store.registry_path, "r", encoding="utf-8") as fh:
            reg = json.load(fh)
        self.assertTrue(reg["stores"])
        pid = self.store.ensure_project(os.path.join(self.root, "proj"))["id"]
        entries = self.store.recall_project(pid, "", limit=20)["entries"]
        contents = {e["content"] for e in entries}
        self.assertEqual(len(entries), 15)
        for i in range(3):
            for j in range(5):
                self.assertIn("并发条目 %d-%d" % (i, j), contents)

    def test_lock_never_reaps_live_owner_even_if_old(self):
        lock_a = ms._StoreLock(self.root, timeout=1.0)
        lock_a.__enter__()
        try:
            import time as _t
            old = _t.time() - 9999
            os.utime(lock_a.path, (old, old))
            with self.assertRaises(TimeoutError):
                with ms._StoreLock(self.root, timeout=0.2):
                    pass
        finally:
            lock_a.__exit__(None, None, None)


if __name__ == "__main__":
    unittest.main()
