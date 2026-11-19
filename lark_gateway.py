# -*- coding: utf-8 -*-
"""飞书长连接接入网关（transport 层，不含任何业务逻辑）。

职责边界：
- 建一条（且仅一条）飞书长连接，接收 im.message.receive_v1
- 事件处理器里只做「拷贝 + 投递 + 返回」，保证 3 秒内交出控制权
- 去重（event_id / message_id），白名单，群聊 @ 判断，文本提取
- 调用外部注入的 async handler 拿回复文本，再用 SDK 发送接口发回（不自己拼 HTTP）
- 文件锁保证单实例；抢不到锁则自动跳过飞书，不影响 QQ 主功能
"""

import asyncio
import json
import logging
import os
import threading
import time
from collections import OrderedDict

try:
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import (
        CreateMessageRequest,
        CreateMessageRequestBody,
        ReplyMessageRequest,
        ReplyMessageRequestBody,
    )
    _SDK_OK = True
    _SDK_ERR = ""
except Exception as _e:  # SDK 未安装或损坏时整体降级
    lark = None
    _SDK_OK = False
    _SDK_ERR = str(_e)


DEFAULT_CONFIG = {
    "enabled": True,
    "app_id": "",
    "app_secret": "",
    "allowed_open_ids": [],
    "group_require_mention": True,
    "reply_chunk_chars": 2000,
    "dedupe_ttl_sec": 900,
    "log_level": "INFO",
}


class _SdkLogBridge(logging.Handler):
    """把 SDK 的 Lark 日志接进 bot 日志，避免连接信息只打到 stdout。"""

    def __init__(self, printer):
        super().__init__()
        self._printer = printer
        self._announced = False

    def emit(self, record):
        try:
            msg = record.getMessage()
            if record.levelno >= logging.WARNING:
                self._printer(f"[飞书SDK] {record.levelname} {msg[:200]}")
            if not self._announced and "connected to wss" in msg.lower():
                self._announced = True
                self._printer(f"[飞书] 长连接已建立（{msg[:120]}）")
        except Exception:
            pass


class FeishuGateway:
    def __init__(self, config_path: str, logger=print):
        self.config_path = config_path
        self.log = logger
        self.cfg = dict(DEFAULT_CONFIG)
        self._handler = None          # async fn(text, meta) -> str
        self._queue = None
        self._worker = None
        self._loop = None
        self._ws = None
        self._client = None
        self._thread = None
        self._lock_fh = None
        self._dedupe = OrderedDict()  # key -> ts
        self._started = False
        self._load_config()

    # ---------------- 配置 / 单实例 ----------------
    def _load_config(self):
        try:
            if os.path.exists(self.config_path):
                with open(self.config_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.cfg.update({k: v for k, v in data.items() if k in DEFAULT_CONFIG})
        except Exception as e:
            self.log(f"[飞书] 配置读取失败: {e}")

    @property
    def ready(self) -> bool:
        if not self.cfg.get("enabled", True):
            return False
        if not _SDK_OK:
            self.log(f"[飞书] SDK 不可用，已跳过: {_SDK_ERR}")
            return False
        if not self.cfg.get("app_id") or not self.cfg.get("app_secret"):
            self.log("[飞书] 未填写 app_id / app_secret，已跳过（QQ 功能不受影响）")
            return False
        return True

    def _acquire_single_instance(self) -> bool:
        """进程级互斥：抢不到锁说明已有实例持有长连接。"""
        lock_path = os.path.join(os.path.dirname(self.config_path), "lark_gateway.lock")
        try:
            import msvcrt
            fh = os.open(lock_path, os.O_CREAT | os.O_RDWR)
            try:
                msvcrt.locking(fh, msvcrt.LK_NBLCK, 1)
            except OSError:
                os.close(fh)
                self.log("[飞书] 检测到已有实例在接收飞书消息，本进程跳过飞书接入")
                return False
            os.lseek(fh, 0, 0)
            pid = str(os.getpid())
            os.write(fh, pid.encode("ascii"))
            os.ftruncate(fh, len(pid))
            self._lock_fh = fh
            return True
        except Exception as e:
            # 锁机制异常时不阻断启动，只提示
            self.log(f"[飞书] 单实例锁不可用（{e}），继续启动")
            return True

    # ---------------- 对外：注册业务处理器 + 启动 ----------------
    def set_message_handler(self, fn):
        """fn(text: str, meta: dict) -> str；返回 None 表示不回。"""
        self._handler = fn

    async def start(self, main_loop):
        if not self.ready or self._started:
            return
        if not self._acquire_single_instance():
            return
        self._started = True
        self._loop = main_loop
        self._queue = asyncio.Queue()
        self._worker = asyncio.create_task(self._worker_loop())
        self._build_clients()
        self._install_log_watcher()
        self._thread = threading.Thread(target=self._run_ws_thread, name="lark-ws", daemon=True)
        self._thread.start()
        self.log("[飞书] 客户端启动中，等待长连接建立…")
        asyncio.create_task(self._watch_connection())

    def _build_clients(self):
        level = {"DEBUG": lark.LogLevel.DEBUG, "INFO": lark.LogLevel.INFO,
                 "WARNING": lark.LogLevel.WARNING, "ERROR": lark.LogLevel.ERROR}.get(
            str(self.cfg.get("log_level", "INFO")).upper(), lark.LogLevel.INFO)
        dispatcher = (lark.EventDispatcherHandler.builder("", "")
                      .register_p2_im_message_receive_v1(self._on_message)
                      .build())
        # 发送用的 HTTP 客户端（走的仍是 SDK 接口，不是自己拼 HTTP）
        # 注意：它的构造会把 SDK 共享 logger 重置成 WARNING，所以必须放在 ws 之前
        self._client = (lark.Client.builder()
                        .app_id(self.cfg["app_id"])
                        .app_secret(self.cfg["app_secret"])
                        .build())
        self._ws = lark.ws.Client(
            self.cfg["app_id"],
            self.cfg["app_secret"],
            event_handler=dispatcher,
            log_level=level,
            auto_reconnect=True,
        )

    def _install_log_watcher(self):
        try:
            from lark_oapi.core.log import logger as sdk_logger
            sdk_logger.setLevel(logging.INFO)
            self._sdk_bridge = _SdkLogBridge(self.log)
            sdk_logger.addHandler(self._sdk_bridge)
        except Exception as e:
            self.log(f"[飞书] SDK 日志接入失败: {e}")

    async def _watch_connection(self):
        """启动后自检：SDK 日志可能被降级，直接看连接对象最可靠。"""
        for _ in range(30):
            await asyncio.sleep(1)
            try:
                if getattr(self._ws, "_conn", None) is not None:
                    self.log("[飞书] 长连接已建立 "
                             f"service_id={getattr(self._ws, '_service_id', '')} "
                             f"conn_id={getattr(self._ws, '_conn_id', '')}")
                    return
            except Exception:
                pass
        self.log("[飞书] 长连接 30 秒内未建立：请检查凭证、应用是否启用机器人能力、"
                 "以及是否有另一个实例正占用长连接")

    def _run_ws_thread(self):
        """start() 是阻塞的，必须独占线程；重连由 SDK 自己管。"""
        try:
            self._ws.start()
        except Exception as e:
            self.log(f"[飞书] 长连接线程异常退出: {e}")
        finally:
            self.log("[飞书] 长连接已退出")

    # ---------------- 事件入口（SDK 线程，必须立刻返回） ----------------
    def _on_message(self, data):
        try:
            payload = self._extract(data)
            if payload is None or self._loop is None:
                return
            self._loop.call_soon_threadsafe(self._queue.put_nowait, payload)
        except Exception as e:
            self.log(f"[飞书] 事件处理器异常: {e}")

    @staticmethod
    def _extract(data):
        event = getattr(data, "event", None)
        if event is None:
            return None
        header = getattr(data, "header", None)
        msg = getattr(event, "message", None)
        sender = getattr(event, "sender", None)
        if msg is None or sender is None:
            return None

        sender_id_obj = getattr(sender, "sender_id", None)
        open_id = getattr(sender_id_obj, "open_id", "") if sender_id_obj else ""
        sender_type = getattr(sender, "sender_type", "") or ""

        mentions = [getattr(m, "key", "") for m in (getattr(msg, "mentions", None) or [])]
        content_raw = getattr(msg, "content", "") or ""
        msg_type = getattr(msg, "message_type", "") or ""
        text = ""
        if msg_type == "text":
            try:
                text = json.loads(content_raw).get("text", "")
            except Exception:
                text = content_raw
        for key in mentions:
            if key:
                text = text.replace(key, "")
        text = text.strip()

        return {
            "event_id": getattr(header, "event_id", "") if header else "",
            "message_id": getattr(msg, "message_id", "") or "",
            "chat_id": getattr(msg, "chat_id", "") or "",
            "chat_type": getattr(msg, "chat_type", "") or "",
            "msg_type": msg_type,
            "text": text,
            "open_id": open_id,
            "sender_type": sender_type,
            "mentioned": bool(mentions),
            "ts": time.time(),
        }

    # ---------------- 消费循环 ----------------
    async def _worker_loop(self):
        while True:
            payload = await self._queue.get()
            try:
                await self._process(payload)
            except Exception as e:
                self.log(f"[飞书] 处理消息异常: {e}")
            finally:
                self._queue.task_done()

    def _is_duplicate(self, payload) -> bool:
        key = payload.get("event_id") or payload.get("message_id")
        if not key:
            return False
        now = time.time()
        ttl = float(self.cfg.get("dedupe_ttl_sec", 900))
        # 清理过期
        while self._dedupe:
            k, t = next(iter(self._dedupe.items()))
            if now - t <= ttl and len(self._dedupe) < 5000:
                break
            self._dedupe.popitem(last=False)
        if key in self._dedupe:
            self.log(f"[飞书] 重复投递已忽略 event={key}")
            return True
        self._dedupe[key] = now
        return False

    async def _process(self, payload):
        if self._is_duplicate(payload):
            return
        if payload.get("sender_type") == "app":
            return  # 机器人自己的消息
        if payload.get("msg_type") != "text" or not payload.get("text"):
            self.log(f"[飞书] 忽略非文本消息 type={payload.get('msg_type')}")
            return

        allowed = self.cfg.get("allowed_open_ids") or []
        open_id = payload.get("open_id", "")
        if allowed and open_id not in allowed:
            self.log(f"[飞书] 非白名单用户已拦截 open_id={open_id}")
            return
        if not allowed:
            # 白名单为空时放行，并在日志里给出 open_id，方便你填进配置
            self.log(f"[飞书] 白名单为空，已放行 open_id={open_id}（可复制此值填入 allowed_open_ids）")

        if payload.get("chat_type") == "group" and self.cfg.get("group_require_mention", True):
            if not payload.get("mentioned"):
                return

        self.log(f"[飞书] 收到 event={payload.get('event_id')} chat={payload.get('chat_id')} "
                 f"open_id={open_id} text={payload.get('text')[:40]!r}")

        if self._handler is None:
            return
        meta = {
            "open_id": open_id,
            "chat_id": payload.get("chat_id", ""),
            "chat_type": payload.get("chat_type", ""),
            "message_id": payload.get("message_id", ""),
            "sender_name": f"飞书用户·{open_id[-6:] if open_id else 'unknown'}",
            "channel": "feishu",
        }
        reply = await self._handler(payload.get("text", ""), meta)
        if not reply:
            return
        await self.send_text(meta["chat_id"], reply, reply_to=meta["message_id"])

    # ---------------- 发送（SDK 接口） ----------------
    def _send_sync(self, chat_id: str, text: str, reply_to: str = ""):
        content = json.dumps({"text": text}, ensure_ascii=False)
        if reply_to:
            try:
                req = (ReplyMessageRequest.builder()
                       .message_id(reply_to)
                       .request_body(ReplyMessageRequestBody.builder()
                                     .msg_type("text").content(content).build())
                       .build())
                resp = self._client.im.v1.message.reply(req)
                if getattr(resp, "success", lambda: False)():
                    return True, ""
                self.log(f"[飞书] reply 失败 code={getattr(resp,'code','?')} msg={getattr(resp,'msg','')}")
            except Exception as e:
                self.log(f"[飞书] reply 异常: {e}")
        try:
            req = (CreateMessageRequest.builder()
                   .receive_id_type("chat_id")
                   .request_body(CreateMessageRequestBody.builder()
                                 .receive_id(chat_id).msg_type("text").content(content).build())
                   .build())
            resp = self._client.im.v1.message.create(req)
            if getattr(resp, "success", lambda: False)():
                return True, ""
            return False, f"code={getattr(resp,'code','?')} msg={getattr(resp,'msg','')}"
        except Exception as e:
            return False, str(e)

    async def send_text(self, chat_id: str, text: str, reply_to: str = "") -> bool:
        if not self._client:
            return False
        limit = int(self.cfg.get("reply_chunk_chars", 2000))
        chunks = [text[i:i + limit] for i in range(0, len(text), limit)] or [""]
        ok_all = True
        for idx, chunk in enumerate(chunks):
            ok, err = await asyncio.to_thread(
                self._send_sync, chat_id, chunk, reply_to if idx == 0 else "")
            if not ok:
                ok_all = False
                self.log(f"[飞书] 发送失败（第{idx+1}/{len(chunks)}段）: {err}")
                break
        if ok_all:
            self.log(f"[飞书] 已回复 chat={chat_id} 共{len(chunks)}段")
        return ok_all
