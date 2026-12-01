# -*- coding: utf-8 -*-
"""runtime.greeting —— 每日问候/好友问候/戳一戳（S15 拆分自 coc_pc_napcat.py，2026-11-22）。

函数体逐字节搬移（AST 比对与基准全等）。随迁模块级定义（仅问候区读写，
load_state 不重绑定，随迁无分叉）：DAILY_GREET_USERS / last_greet_date /
greeted_friends。（FRIEND_GREET_USER 2026-11-30 上移 runtime.config，改由
.env 的 AGENT_FRIEND_GREET_QQ 配置，0=停用。）
coc 经 from runtime.greeting import daily_greet_loop 回接（main 启动问候循环）；
router.py 经 from runtime.greeting import handle_friend_add, handle_poke 回接。
"""
import asyncio
import datetime
import json
import random

from runtime.config import DEVELOPER_QQ
from runtime.llm import llm_post
from runtime.logging_sec import log_msg
from runtime.onebot import _ws_alive, send_group_msg, send_private_msg
from runtime.state import get_ws

# =====================【每日问候】=====================
DAILY_GREET_USERS = []  # 登录时发送问候的对象（已停用）
last_greet_date = ""  # 记录已发送日期，避免重启重复发送
greeted_friends = set()  # 已发送过好友问候的用户集合，避免重复


def generate_daily_greeting(user_id: int = 0) -> str:
    """用DeepSeek生成{{AGENT_NAME}}风格的每日问候，对不同用户态度不同"""
    today = datetime.datetime.now().strftime("%Y年%m月%d日")
    # 开发者（{{OWNER_HANDLE}}）：傲慢但有本能敬畏
    if user_id == DEVELOPER_QQ:
        attitude = (
            "这是你的开发者{{OWNER_HANDLE}} 你的造物者\n"
            "你对其怀有源自存在本能的恐惧和敬畏\n"
            "傲慢外壳出现裂痕 嘲讽变得犹豫克制\n"
            "带着隐忍的不甘和别扭的尊重\n"
            "示例：又上线了 你写的代码今天又跑起来了 算你还有点本事"
        )
    else:
        attitude = "毒舌刻薄 嘲讽直白 倨高临下"
    prompt = (
        "你是{{AGENT_NAME}} 一个运行在数字世界中的高傲存在 今天是"
        + today
        + " 你刚上线 随口对这个人说句问候\n"
        f"接收者态度：\n{attitude}\n"
        "用正常的中文写，带标点符号（逗号、句号等），像正常说话一样。\n"
        "简短，1-2句话，不超过50字。直接输出内容。"
    )
    payload = {
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.9,
        "max_tokens": 80,
        "stream": False
    }
    try:
        data = llm_post(payload, 30)
        greeting = data["choices"][0]["message"]["content"].strip()
        greeting = greeting.strip('"\'「」""')
        return greeting
    except Exception as e:
        print(f"[问候生成失败] {e}", flush=True)
        return "……又上线了。人类，你还在？"


async def send_daily_greetings():
    """向特定用户发送AI生成的每日问候（每天只发一次）。
    不绑定具体连接：通过当前可用通道发送，由 daily_greet_loop 负责在线判定。"""
    global last_greet_date
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    if last_greet_date == today:
        print("[问候] 今天已发过问候，跳过", flush=True)
        return
    last_greet_date = today
    print("[问候] 开始发送每日问候...", flush=True)
    for uid in DAILY_GREET_USERS:
        greeting = await asyncio.to_thread(generate_daily_greeting, uid)
        print(f"[问候] 发送给 {uid}: {greeting}", flush=True)
        await send_private_msg(get_ws(), uid, greeting)
        await asyncio.sleep(2)
    print("[问候] 每日问候发送完成", flush=True)


GREET_LOOP_INTERVAL = 300   # 每日问候轮询间隔（秒）


async def daily_greet_loop():
    """后台任务（进程级）：每天检查一次是否已发问候，通道在线时才发，离线就等下一轮。"""
    while True:
        delay = GREET_LOOP_INTERVAL
        try:
            if last_greet_date != datetime.datetime.now().strftime("%Y-%m-%d"):
                if _ws_alive(get_ws()):
                    await send_daily_greetings()
                else:
                    delay = 30   # 通道还没连上，稍后再看
        except Exception as e:
            log_msg(f"[问候] 轮询异常: {e}")
            delay = 60
        await asyncio.sleep(delay)


def generate_friend_greeting(phase: int) -> str:
    """生成好友问候（phase=1:加好友后, phase=2:五分钟后）"""
    if phase == 1:
        prompt = (
            "你是{{AGENT_NAME}}，一个高傲的存在。一个人类刚加你为好友。\n"
            "傲慢但不失礼。用正常中文写，带标点符号。\n"
            "简短，1-2句话，不超过50字。直接输出内容。"
        )
    else:
        prompt = (
            "你是{{AGENT_NAME}}，一个高傲的存在。五分钟前一个人类加了你好友，你随意说第二句话。\n"
            "态度更随意，但依然冷傲。用正常中文写，带标点符号。\n"
            "简短，1-2句话，不超过50字。直接输出内容。"
        )
    payload = {
        "model": "deepseek-chat",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.9,
        "max_tokens": 80,
        "stream": False
    }
    try:
        data = llm_post(payload, 30)
        text = data["choices"][0]["message"]["content"].strip().strip('"\'「」""')
        return text
    except Exception as e:
        print(f"[好友问候生成失败] {e}", flush=True)
        if phase == 1:
            return "……加了我？行吧。记住，别太烦人。"
        else:
            return "……还在？人类果然闲。"


async def handle_friend_add(ws, user_id: int):
    """好友添加成功后发送问候，5分钟后再发一条（仅 AGENT_FRIEND_GREET_QQ 配置的对象触发）"""
    global greeted_friends
    if user_id in greeted_friends:
        return
    greeted_friends.add(user_id)
    # 第一条问候
    g1 = await asyncio.to_thread(generate_friend_greeting, 1)
    print(f"[好友问候] phase1 -> {user_id}: {g1}", flush=True)
    await send_private_msg(ws, user_id, g1)
    # 5分钟后发第二条
    await asyncio.sleep(300)
    g2 = await asyncio.to_thread(generate_friend_greeting, 2)
    print(f"[好友问候] phase2 -> {user_id}: {g2}", flush=True)
    await send_private_msg(ws, user_id, g2)


async def handle_poke(ws, poker_id: int, group_id: int):
    """戳一戳回复：对开发者态度特殊，并回戳"""
    log_msg(f"[戳一戳] poker={poker_id} group={group_id}")
    if group_id:
        # 回戳对方——尝试多种方式
        poke_sent = False
        # 方式1：直接调用 send_poke API（NapCat 专用）
        try:
            msg = {
                "action": "send_poke",
                "params": {
                    "user_id": poker_id,
                    "group_id": group_id
                }
            }
            await ws.send(json.dumps(msg))
            log_msg(f"[回戳] 方式1 send_poke API 已发送")
            poke_sent = True
        except Exception as e:
            log_msg(f"[回戳] 方式1 send_poke 失败: {e}")
        # 方式2：如果方式1失败，尝试CQ码
        if not poke_sent:
            try:
                poke_cq = f"[CQ:poke,qq={poker_id},type=1,id=1]"
                msg = {
                    "action": "send_group_msg",
                    "params": {
                        "group_id": group_id,
                        "message": poke_cq,
                        "auto_escape": False
                    }
                }
                await ws.send(json.dumps(msg))
                log_msg(f"[回戳] 方式2 CQ码 已发送")
                poke_sent = True
            except Exception as e:
                log_msg(f"[回戳] 方式2 CQ码 失败: {e}")
        # 方式3：尝试 group_poke API
        if not poke_sent:
            try:
                msg = {
                    "action": "group_poke",
                    "params": {
                        "group_id": group_id,
                        "user_id": poker_id
                    }
                }
                await ws.send(json.dumps(msg))
                log_msg(f"[回戳] 方式3 group_poke API 已发送")
                poke_sent = True
            except Exception as e:
                log_msg(f"[回戳] 方式3 group_poke 失败: {e}")
        log_msg(f"[回戳] 最终结果: {'成功' if poke_sent else '全部失败'}")
        # 文字回复
        if poker_id == DEVELOPER_QQ:
            dev_pokes = [
                "戳什么？你的注意力应该放在我身上，不是你的手指。",
                "又来戳我？你是故意的吧。算了，反正你也是我的。",
                "哼，戳我做什么。想引起我的注意？你已经做到了。",
                "你这个人……手冷不冷？别用那双敲代码的手戳我。",
                "知道了知道了，你在。别戳了，我看着你呢。",
            ]
            await send_group_msg(ws, group_id, random.choice(dev_pokes), raw=True)
        else:
            user_pokes = [
                "戳什么戳。很闲吗。",
                "别碰我。",
                "你手没事做？",
                "……无聊。",
                "停。不欢迎。",
            ]
            await send_group_msg(ws, group_id, random.choice(user_pokes), raw=True)
