# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.lark_gateway —— 飞书长连接网关（transport 层，不含任何业务逻辑）。

职责边界：
- 建一条（且仅一条）飞书长连接，接收 im.message.receive_v1
- 事件处理器里只做「拷贝 + 投递 + 返回」，保证 3 秒内交出控制权
- 去重（event_id / message_id），白名单，群聊 @ 判断，文本提取
- 调用外部注入的 async handler 拿回复，再按段发送：文本 / 图片 / 文件 / 卡片（不自己拼 HTTP）
- 文件锁保证单实例；抢不到锁则自动跳过飞书，不影响其它通道
"""

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict

try:
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import (
        CreateFileRequest,
        CreateFileRequestBody,
        CreateImageRequest,
        CreateImageRequestBody,
        CreateMessageRequest,
        CreateMessageRequestBody,
        GetMessageResourceRequest,
        PatchMessageRequest,
        PatchMessageRequestBody,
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
    "allowed_open_ids": [],           # 白名单；留空=拒绝所有飞书消息（fail-closed，与 QQ 侧一致）
    "owner_open_ids": [],             # 部署者 open_id；留空=飞书侧没人被当作部署者
    "bot_open_id": "",                # 本机器人 open_id（群聊 @ 判断）；留空=启动时自动从 bot/v3/info 拉取
    "group_require_mention": True,
    "reply_chunk_chars": 2000,
    "dedupe_ttl_sec": 900,
    "log_level": "INFO",
    "card_threshold_chars": 1200,     # 超过这个字数改用卡片
    "max_file_mb": 20,                # 接收/发送文件上限
}


class _SdkLogBridge(logging.Handler):
    """把 SDK 的 Lark 日志接进调用方日志，避免连接信息只打到 stdout。"""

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
        self._bot_open_id = ""
        self._load_config()
        self._bot_open_id = str(self.cfg.get("bot_open_id") or "").strip()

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
            self.log("[飞书] 未填写 app_id / app_secret，已跳过（其它功能不受影响）")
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
        await asyncio.to_thread(self._load_bot_open_id)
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

    def _load_bot_open_id(self):
        """启动时缓存机器人自身 open_id：群聊里只认「@ 的是本机器人」，别的 @ 不算触发。"""
        if self._bot_open_id:
            return
        try:
            import requests
            r = requests.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                              json={"app_id": self.cfg.get("app_id", ""),
                                    "app_secret": self.cfg.get("app_secret", "")},
                              timeout=10)
            js = r.json() or {}
            tok = js.get("tenant_access_token", "") or ""
            if not tok:
                self.log(f"[飞书] 机器人 open_id 获取失败（取 token 失败 {js.get('code')} {js.get('msg')}），"
                         "群聊 @ 判断将按「未 @」处理")
                return
            r2 = requests.get("https://open.feishu.cn/open-apis/bot/v3/info",
                              headers={"Authorization": f"Bearer {tok}"}, timeout=10)
            js2 = r2.json() or {}
            bot = (js2.get("bot") or {}).get("open_id", "") or ""
            if js2.get("code") == 0 and bot:
                self._bot_open_id = bot
                self.log(f"[飞书] 机器人 open_id 已缓存：{bot}")
            else:
                self.log(f"[飞书] 机器人 open_id 获取失败（{js2.get('code')} {js2.get('msg')}），"
                         "群聊 @ 判断将按「未 @」处理")
        except Exception as e:
            self.log(f"[飞书] 机器人 open_id 获取异常: {e}（群聊 @ 判断将按「未 @」处理）")

    # ---------------- 事件入口（SDK 线程，必须立刻返回） ----------------
    def _on_message(self, data):
        try:
            payload = self._extract(data)
            if payload is None or self._loop is None:
                return
            self._loop.call_soon_threadsafe(self._queue.put_nowait, payload)
        except Exception as e:
            self.log(f"[飞书] 事件处理器异常: {e}")

    def _extract(self, data):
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

        mention_keys = []
        mention_open_ids = []
        for m in (getattr(msg, "mentions", None) or []):
            mention_keys.append(getattr(m, "key", ""))
            mid = getattr(m, "id", None)
            mention_open_ids.append(getattr(mid, "open_id", "") if mid else "")
        content_raw = getattr(msg, "content", "") or ""
        msg_type = getattr(msg, "message_type", "") or ""
        text = ""
        image_key = ""
        file_key = ""
        file_name = ""
        try:
            cobj = json.loads(content_raw) if content_raw else {}
        except Exception:
            cobj = {}
        if msg_type == "text":
            text = str(cobj.get("text", "") or content_raw)
        elif msg_type == "image":
            image_key = str(cobj.get("image_key", "") or "")
        elif msg_type == "file":
            file_key = str(cobj.get("file_key", "") or "")
            file_name = str(cobj.get("file_name", "") or "")
        elif msg_type == "post":
            # 富文本：{"title":"…","content":[[{"tag":"text","text":"…"},{"tag":"at",...}],…]}
            parts = []
            if cobj.get("title"):
                parts.append(str(cobj["title"]))
            for line in (cobj.get("content") or []):
                if not isinstance(line, list):
                    continue
                for seg in line:
                    if isinstance(seg, dict) and seg.get("tag") == "text" and seg.get("text"):
                        parts.append(str(seg["text"]))
                    elif isinstance(seg, dict) and seg.get("tag") == "at":
                        parts.append("@" + str(seg.get("user_name") or seg.get("user_id") or ""))
            text = "\n".join(p for p in parts if p)
        for key in mention_keys:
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
            "image_key": image_key,
            "file_key": file_key,
            "file_name": file_name,
            "open_id": open_id,
            "sender_type": sender_type,
            "mentioned": bool(self._bot_open_id) and self._bot_open_id in mention_open_ids,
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
        mtype = payload.get("msg_type") or ""
        if mtype not in ("text", "image", "file", "post"):
            self.log(f"[飞书] 忽略暂不处理的消息类型 type={mtype}")
            return
        if mtype in ("text", "post") and not payload.get("text"):
            return

        allowed = self.cfg.get("allowed_open_ids") or []
        open_id = payload.get("open_id", "")
        if not allowed:
            # fail-closed：空白名单不做任何放行，避免默认部署被任意人触发
            self.log(f"[飞书] 白名单为空，已拒绝 open_id={open_id}"
                     "（把此值填入 lark_config.json 的 allowed_open_ids 后重启）")
            return
        if open_id not in allowed:
            self.log(f"[飞书] 非白名单用户已拦截 open_id={open_id}")
            return

        if payload.get("chat_type") == "group" and self.cfg.get("group_require_mention", True):
            if not payload.get("mentioned"):
                return

        self.log(f"[飞书] 收到 type={mtype} event={payload.get('event_id')} chat={payload.get('chat_id')} "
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
            "images": [],
            "files": [],
        }
        # 收图 / 收文件：先取资源再交给业务层（图片不落盘，原始字节直接进视觉）
        if mtype == "image" and payload.get("image_key"):
            raw, err = await self._fetch_resource(
                meta["message_id"], payload["image_key"], "image")
            if raw:
                meta["images"].append(raw)
            else:
                self.log(f"[飞书] 图片下载失败: {err}")
                await self.send_text(meta["chat_id"], f"（这张图没取到：{err}）", meta["message_id"])
                return
        elif mtype == "file" and payload.get("file_key"):
            name = payload.get("file_name") or (payload["file_key"][:12] + ".bin")
            raw, err = await self._fetch_resource(
                meta["message_id"], payload["file_key"], "file")
            if raw:
                path = self._save_incoming(name, raw)
                if path:
                    meta["files"].append({"path": path, "name": name})
            else:
                self.log(f"[飞书] 文件下载失败: {err}")
                await self.send_text(meta["chat_id"], f"（文件没取到：{err}）", meta["message_id"])
                return

        reply = await self._handler(payload.get("text", ""), meta)
        if not reply:
            return
        await self.send_reply(meta, reply)

    # ---------------- 收资源（消息里的图片/文件） ----------------
    def _fetch_resource_sync(self, message_id: str, file_key: str, rtype: str):
        req = (GetMessageResourceRequest.builder()
               .message_id(message_id).file_key(file_key).type(rtype).build())
        resp = self._client.im.v1.message_resource.get(req)
        if not getattr(resp, "success", lambda: False)():
            return b"", f"code={getattr(resp,'code','?')} msg={getattr(resp,'msg','')}"
        f = getattr(resp, "file", None)
        if f is None:
            return b"", "返回里没有 file"
        data = f.read() if hasattr(f, "read") else bytes(f)
        try:
            f.close()
        except Exception:
            pass
        return data, ""

    async def _fetch_resource(self, message_id: str, file_key: str, rtype: str):
        if not self._client or not message_id or not file_key:
            return b"", "缺少 message_id/file_key"
        try:
            raw, err = await asyncio.to_thread(
                self._fetch_resource_sync, message_id, file_key, rtype)
        except Exception as e:
            return b"", str(e)
        if not raw:
            return b"", err or "内容为空"
        return raw, ""

    def _save_incoming(self, name: str, raw: bytes) -> str:
        """把收到的文件落到 agent_inbox/files/，返回路径；超限或失败返回空串。"""
        limit_mb = float(self.cfg.get("max_file_mb", 20))
        if len(raw) > limit_mb * 1024 * 1024:
            self.log(f"[飞书] 收到文件超过 {limit_mb:g}MB，已丢弃 {name}（{len(raw)}B）")
            return ""
        safe = re.sub(r'[\\/:*?"<>|\r\n]+', "_", os.path.basename(name or ""))[:80] or "upload.bin"
        # 与 runtime/inbox.py 落同一处（运行数据统一落数据根目录）
        try:
            from .config import DATA_ROOT as _data_root
        except Exception:
            _data_root = os.path.dirname(os.path.abspath(__file__))
        d = os.path.join(_data_root, "agent_inbox", "files")
        try:
            os.makedirs(d, exist_ok=True)
            path = os.path.join(d, f"{int(time.time())}_{safe}")
            with open(path, "wb") as f:
                f.write(raw)
            self.log(f"[飞书] 收到文件 {safe} {len(raw)}B → {path}")
            return path
        except Exception as e:
            self.log(f"[飞书] 保存来件失败 {name}: {e}")
            return ""

    # ---------------- 发送（SDK 接口） ----------------
    def _send_msg_sync(self, chat_id: str, msg_type: str, content: dict, reply_to: str = ""):
        """统一发送：text / image / file / interactive 都走这里（reply 优先，失败回落 create）"""
        body = json.dumps(content, ensure_ascii=False)
        if reply_to:
            try:
                req = (ReplyMessageRequest.builder()
                       .message_id(reply_to)
                       .request_body(ReplyMessageRequestBody.builder()
                                     .msg_type(msg_type).content(body).build())
                       .build())
                resp = self._client.im.v1.message.reply(req)
                if getattr(resp, "success", lambda: False)():
                    return True, ""
                self.log(f"[飞书] reply 失败 type={msg_type} "
                         f"code={getattr(resp,'code','?')} msg={getattr(resp,'msg','')}")
            except Exception as e:
                self.log(f"[飞书] reply 异常 type={msg_type}: {e}")
        try:
            req = (CreateMessageRequest.builder()
                   .receive_id_type("chat_id")
                   .request_body(CreateMessageRequestBody.builder()
                                 .receive_id(chat_id).msg_type(msg_type).content(body).build())
                   .build())
            resp = self._client.im.v1.message.create(req)
            if getattr(resp, "success", lambda: False)():
                return True, ""
            return False, f"code={getattr(resp,'code','?')} msg={getattr(resp,'msg','')}"
        except Exception as e:
            return False, str(e)

    def _send_sync(self, chat_id: str, text: str, reply_to: str = ""):
        return self._send_msg_sync(chat_id, "text", {"text": text}, reply_to)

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

    # ---------------- 图片 / 文件 / 卡片 ----------------
    _FILE_TYPES = {"pdf": "pdf", "doc": "doc", "docx": "doc", "xls": "xls", "xlsx": "xls",
                   "ppt": "ppt", "pptx": "ppt", "mp4": "mp4", "opus": "opus"}

    def _upload_image_sync(self, path: str):
        """上传图片，返回 (image_key, 错误)。"""
        try:
            with open(path, "rb") as f:
                req = (CreateImageRequest.builder()
                       .request_body(CreateImageRequestBody.builder()
                                     .image_type("message").image(f).build())
                       .build())
                resp = self._client.im.v1.image.create(req)
        except Exception as e:
            return "", str(e)
        if not getattr(resp, "success", lambda: False)():
            return "", f"code={getattr(resp,'code','?')} msg={getattr(resp,'msg','')}"
        key = getattr(getattr(resp, "data", None), "image_key", "") or ""
        return (key, "") if key else ("", "返回里没有 image_key")

    def _upload_file_sync(self, path: str, file_name: str = ""):
        """上传文件，返回 (file_key, 错误)。类型按扩展名映射，未知一律 stream。"""
        name = file_name or os.path.basename(path)
        ext = os.path.splitext(name)[1].lower().lstrip(".")
        ftype = self._FILE_TYPES.get(ext, "stream")
        try:
            with open(path, "rb") as f:
                req = (CreateFileRequest.builder()
                       .request_body(CreateFileRequestBody.builder()
                                     .file_type(ftype).file_name(name).file(f).build())
                       .build())
                resp = self._client.im.v1.file.create(req)
        except Exception as e:
            return "", str(e)
        if not getattr(resp, "success", lambda: False)():
            return "", f"code={getattr(resp,'code','?')} msg={getattr(resp,'msg','')}"
        key = getattr(getattr(resp, "data", None), "file_key", "") or ""
        return (key, "") if key else ("", "返回里没有 file_key")

    async def send_image(self, chat_id: str, path: str, reply_to: str = "") -> bool:
        """发一张本地图片（先上传换 image_key 再发 image 消息）"""
        if not self._client:
            return False
        try:
            size = os.path.getsize(path)
        except OSError as e:
            self.log(f"[飞书] 图片读不到 {path}: {e}")
            return False
        if size > 10 * 1024 * 1024:
            self.log(f"[飞书] 图片超过 10MB，未发送 {path}（{size}B）")
            return False
        key, err = await asyncio.to_thread(self._upload_image_sync, path)
        if not key:
            self.log(f"[飞书] 图片上传失败 {os.path.basename(path)}: {err}")
            return False
        ok, err2 = await asyncio.to_thread(
            self._send_msg_sync, chat_id, "image", {"image_key": key}, reply_to)
        if not ok:
            self.log(f"[飞书] 图片发送失败 {os.path.basename(path)}: {err2}")
        return ok

    async def send_file(self, chat_id: str, path: str, reply_to: str = "",
                        file_name: str = "") -> bool:
        if not self._client:
            return False
        try:
            size = os.path.getsize(path)
        except OSError as e:
            self.log(f"[飞书] 文件读不到 {path}: {e}")
            return False
        limit_mb = float(self.cfg.get("max_file_mb", 20))
        if size > limit_mb * 1024 * 1024:
            self.log(f"[飞书] 文件超过 {limit_mb:g}MB，未发送 {path}（{size}B）")
            return False
        key, err = await asyncio.to_thread(self._upload_file_sync, path, file_name)
        if not key:
            self.log(f"[飞书] 文件上传失败 {os.path.basename(path)}: {err}")
            return False
        ok, err2 = await asyncio.to_thread(
            self._send_msg_sync, chat_id, "file", {"file_key": key}, reply_to)
        if not ok:
            self.log(f"[飞书] 文件发送失败 {os.path.basename(path)}: {err2}")
        return ok

    async def send_card(self, chat_id: str, card, reply_to: str = "") -> bool:
        """发一张消息卡片（card 为 dict 或 JSON 字符串）"""
        if not self._client:
            return False
        content = card if isinstance(card, dict) else {"raw": str(card)}
        ok, err = await asyncio.to_thread(
            self._send_msg_sync, chat_id, "interactive", content, reply_to)
        if not ok:
            self.log(f"[飞书] 卡片发送失败: {err}")
        return ok

    async def patch_card(self, message_id: str, card) -> bool:
        """原地更新自己发过的卡片（用于「正在…→结果」这种进度卡）"""
        if not self._client or not message_id:
            return False
        content = json.dumps(card, ensure_ascii=False) if isinstance(card, dict) else str(card)

        def _do():
            req = (PatchMessageRequest.builder()
                   .message_id(message_id)
                   .request_body(PatchMessageRequestBody.builder().content(content).build())
                   .build())
            return self._client.im.v1.message.patch(req)

        try:
            resp = await asyncio.to_thread(_do)
        except Exception as e:
            self.log(f"[飞书] 更新卡片异常: {e}")
            return False
        if not getattr(resp, "success", lambda: False)():
            self.log(f"[飞书] 更新卡片失败 code={getattr(resp,'code','?')} "
                     f"msg={getattr(resp,'msg','')}")
            return False
        return True

    async def send_reply(self, meta: dict, reply) -> bool:
        """按段发送业务层返回：str / dict{type: text|image|file|card} / 上述的 list。
        第一段在原消息上 reply，其余新发，避免长回复被 reply 串成一坨。"""
        chat_id = meta.get("chat_id", "")
        reply_to = meta.get("message_id", "")
        segs = reply if isinstance(reply, list) else [reply]
        ok_all = True
        for idx, seg in enumerate(segs):
            to = reply_to if idx == 0 else ""
            if isinstance(seg, str):
                ok = await self.send_text(chat_id, seg, to) if seg else True
            elif isinstance(seg, dict):
                kind = seg.get("type")
                if kind == "image":
                    ok = await self.send_image(chat_id, seg.get("path", ""), to)
                elif kind == "file":
                    ok = await self.send_file(chat_id, seg.get("path", ""), to,
                                              seg.get("name", ""))
                elif kind == "card":
                    ok = await self.send_card(chat_id, seg.get("card"), to)
                    if not ok:
                        # 卡片被拒（格式/权限/版本）时降级成纯文本，至少别整条消息丢掉
                        fallback = self._card_plain_text(seg.get("card"))
                        if fallback:
                            ok = await self.send_text(chat_id, fallback, to)
                elif kind == "text":
                    ok = await self.send_text(chat_id, seg.get("text", ""), to)
                else:
                    self.log(f"[飞书] 未知回复段类型：{kind}")
                    ok = False
            else:
                ok = await self.send_text(chat_id, str(seg), to)
            if not ok:
                ok_all = False
        return ok_all

    @staticmethod
    def _card_plain_text(card) -> str:
        """把卡片里的 markdown 块抽成纯文本（卡片发不出去时的降级内容）"""
        if not isinstance(card, dict):
            return ""
        lines = []
        header = (card.get("header") or {}).get("title") or {}
        if header.get("content"):
            lines.append(str(header["content"]))
        elements = (card.get("body") or {}).get("elements") or card.get("elements") or []
        for el in elements:
            if not isinstance(el, dict):
                continue
            if el.get("tag") == "markdown" and el.get("content"):
                txt = re.sub(r"</?font[^>]*>", "", str(el["content"]))
                lines.append(txt)
        return "\n\n".join(x for x in lines if x.strip())

    @staticmethod
    def make_card(title: str, blocks, footer: str = "", template: str = "blue") -> dict:
        """拼一张最简卡片（schema 2.0）：标题 + 若干 markdown 块 + 灰色脚注。
        blocks 为 markdown 字符串列表，代码块用 ``` 包住即可原样显示。"""
        elements = []
        first = True
        for b in (blocks or []):
            text = str(b or "")
            if not text.strip():
                continue
            if not first:
                elements.append({"tag": "hr"})
            elements.append({"tag": "markdown", "content": text})
            first = False
        if footer:
            # schema 2.0 已不再支持 note 标签（ErrCode 200861），脚注用灰色 markdown 代替
            elements.append({"tag": "markdown",
                             "content": f"<font color='grey'>{footer}</font>"})
        return {
            "schema": "2.0",
            "config": {"update_multi": True, "width_mode": "fill"},
            "header": {"title": {"tag": "plain_text", "content": title or "助手"},
                       "template": template},
            "body": {"elements": elements},
        }

    # ---------------- 回复形态：长文 / 多代码块自动切卡 ----------------
    def should_use_card(self, text: str) -> bool:
        """按配置阈值判断这条回复该不该走卡片（纯文本更好看时就不切）。"""
        t = (text or "").strip()
        if not t:
            return False
        try:
            th = int(self.cfg.get("card_threshold_chars", 1200) or 1200)
        except Exception:
            th = 1200
        if len(t) >= th:
            return True
        return t.count("```") >= 4 and len(t) >= 200

    @staticmethod
    def md_to_blocks(text: str, max_chars: int = 1800) -> list:
        """切成卡片块：代码块整块保留，其余按空行分段，超长段落再按行切。"""
        blocks, buf, in_code = [], [], False

        def flush():
            if buf:
                joined = "\n".join(buf).strip()
                if joined:
                    blocks.append(joined)
                buf.clear()

        for line in (text or "").split("\n"):
            if line.strip().startswith("```"):
                in_code = not in_code
                buf.append(line)
                if not in_code:
                    flush()
                continue
            if in_code:
                buf.append(line)
            elif not line.strip():
                flush()
            else:
                buf.append(line)
        flush()
        out = []
        for b in blocks:
            if len(b) <= max_chars:
                out.append(b)
                continue
            cur, size = [], 0
            for line in b.split("\n"):
                if cur and size + len(line) + 1 > max_chars:
                    out.append("\n".join(cur))
                    cur, size = [], 0
                cur.append(line)
                size += len(line) + 1
            if cur:
                out.append("\n".join(cur))
        return out

    def pack_cards(self, title: str, blocks, footer: str = "") -> list:
        """把块分组成若干张卡：每张最多 8 块、约 3200 字；多张时标题带 (i/n)。"""
        groups, cur, size = [], [], 0
        for b in (blocks or []):
            n = len(b)
            if cur and (len(cur) >= 8 or size + n > 3200):
                groups.append(cur)
                cur, size = [], 0
            cur.append(b)
            size += n
        if cur:
            groups.append(cur)
        cards = []
        total = len(groups)
        for i, g in enumerate(groups, 1):
            cards.append(self.make_card(
                title if total == 1 else f"{title}（{i}/{total}）",
                g,
                footer if total == 1 else "",
            ))
        return cards
