# -*- coding: utf-8 -*-
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""runtime.router —— 消息路由心脏 handle_message（S15 拆分自 coc_pc_napcat.py，2026-11-22）。

函数体逐字节搬移，唯一批准改写（跨模块 global 语义失效，写入改经 state setter
回写 coc 真身，注册见 coc main）：
- global 声明 4 行删除（L2530-2532 合并注释 / L3778 重复声明删除）
- 写入 coc 状态 8 处赋值改 setter 调用：
  pending_roll = {...} → set_pending_roll({...})（3 处多行 dict + 2 处 None）
  bot_mode = "qa"/"rp" → set_bot_mode(...)（2 处）
  other_pc_passed_check = True → set_other_pc_passed_check(True)（1 处）
状态接缝（coc main 启动注册，load_state 尾部同步）：
- bind_host(): 19 个 coc 留守函数（引用稳定）+ 7 个对象身份稳定值 注入本模块命名空间
- refresh_host(): 9 个 load_state 重绑定名同步（防快照分叉；清单登记，多传即炸）
"""
import asyncio
import random
import re

from runtime.config import BOT_QQ, DEVELOPER_QQ, FRIEND_GREET_USER, VL_MODEL, VL_PROMPT
from runtime.dice import format_roll_result, judge_roll, roll_d100
from runtime.greeting import handle_friend_add, handle_poke
from runtime.logging_sec import log_msg, pass_security_gate
from runtime.msgseg import strip_forward_cq
from runtime.onebot import extract_forward_ids, send_group_msg, send_private_msg
from runtime.space import space_record_window
from runtime.state import (set_bot_mode, set_other_pc_passed_check,
                           set_pending_roll)
from runtime.tiered import clear_qa_summary, revoke_source, tiered_memory
from runtime.tts import TTS_CFG, tts_text_to_mp3
from runtime.vision import (extract_image_segments, recognize_image_async,
                            vision_enabled)


# ===== 注入名静态声明（仅 pyflakes 占位；运行时由 coc main bind_host/refresh_host 覆盖）=====
# 名单 = bind_host（19 函数 + 7 稳定值 + bot_mode/pending_roll 快照）+ refresh_host（9 重绑定名）。
# 小修批（2026-11-23）：原 L388 引用的未定义名 image_urls 已修（改用本分支 g_images），F821 归零。
if False:  # pragma: no cover —— 静态占位，运行时永不执行
    _get_img_local = None
    _mark_human_activity = None
    _refresh_img_url = None
    build_memory_text = None
    call_deepseek_async = None
    call_qa = None
    call_qa_private = None
    find_skill_in_pc = None
    is_skill_available = None
    parse_kp_direct_roll = None
    register_check_result = None
    register_skill_use = None
    reset_scene_skills = None
    resolve_forward_text = None
    save_state = None
    send_group_voice = None
    send_private_voice = None
    send_reply_with_tts = None
    upload_memory_to_github = None
    GITHUB_REPO = None
    GITHUB_USER = None
    pc = None
    pc_memory_keep = None
    pc_memory_max = None
    qa_memory_max = None
    tts_enabled = None
    bot_mode = None
    pending_roll = None
    qa_memory = None
    bot_state_extra = None
    user_roles = None
    skill_usage = None
    skill_disabled = None
    scene_counter = None
    consecutive_failures = None
    madness_hint_active = None
    madness_hint_cooldown = None


# ===== 状态接缝（coc main 启动时 bind；load_state 尾部 refresh）=====

def bind_host(**kw):
    """coc main 注入：19 留守函数（引用稳定）+ 7 对象身份稳定值（load_state 只 mutate）
    + bot_mode/pending_roll 快照（写侧经 state setter 时由 coc 侧顺带 refresh 同步）。"""
    globals().update(kw)


_REFRESH_NAMES = ('qa_memory', 'bot_state_extra', 'user_roles', 'skill_usage',
                  'skill_disabled', 'scene_counter', 'consecutive_failures',
                  'madness_hint_active', 'madness_hint_cooldown',
                  'bot_mode', 'pending_roll')


def refresh_host(**kw):
    """coc load_state 尾部调用：重绑定后同步本模块快照（防旧 list/dict 分叉）。"""
    unknown = set(kw) - set(_REFRESH_NAMES)
    if unknown:
        raise ValueError('refresh_host 未登记名（清单漂移，需更新 _REFRESH_NAMES）: %s'
                         % ', '.join(sorted(unknown)))
    globals().update(kw)


async def handle_message(ws, event):
    # S15：原 global pending_roll/bot_mode/skill_disabled,other_pc_passed_check 已删——跨模块失效，写入走 state setter（见各赋值点）
    # ===== 统一安全闸门（需求1/2/3）：所有入口在此拦截，不通过则直接返回，不解析、不调模型 =====
    if not pass_security_gate(event):
        return
    post_type = event.get("post_type")

    # 处理通知事件（好友添加等）—— 实际已被闸门过滤，保留为兜底
    if post_type == "notice":
        notice_type = event.get("notice_type")
        log_msg(f"[通知事件] type={notice_type} raw={event}")
        if notice_type == "friend_add":
            from_user = event.get("user_id", 0)
            print(f"[好友添加通知] {from_user}", flush=True)
            if from_user == FRIEND_GREET_USER:
                asyncio.create_task(handle_friend_add(ws, from_user))
        elif notice_type == "poke" or notice_type == "notify":
            sub_type = event.get("sub_type", "")
            if sub_type == "poke":
                poker_id = event.get("user_id", 0)
                target_id = event.get("target_id", 0)
                # 只处理戳自己的情况
                if target_id == BOT_QQ:
                    asyncio.create_task(handle_poke(ws, poker_id, event.get("group_id")))
        return

    if post_type != "message":
        return

    # 记录真实用户消息时间（供空闲探测判断「用户有没有发信息」；机器人自身消息不计入）
    _self_id = event.get("self_id", 0)
    _sender = event.get("user_id", 0)
    if _sender and _sender != _self_id:
        _mark_human_activity()

    msg_type = event.get("message_type")

    # ===== 私聊消息处理 =====
    if msg_type == "private":
        user_id = event["user_id"]
        raw_msg = event["raw_message"]
        sender_info = event.get("sender", {})
        sender_nick = sender_info.get("card") or sender_info.get("nickname") or str(user_id)
        clean_text = raw_msg.strip()
        msg_segs = event.get("message", [])
        seg_types = [s.get("type") for s in msg_segs] if isinstance(msg_segs, list) else str(type(msg_segs))
        log_msg(f"[私聊原文] user={user_id} raw={raw_msg[:300]} segs={seg_types}")
        print(f"[私聊] user={user_id} nick={sender_nick} text={clean_text[:80]}", flush=True)

        # 聊天记录（合并转发）解析：读取内容后交给AI
        p_forward_ids = extract_forward_ids(event)
        if p_forward_ids:
            log_msg(f"[私聊聊天记录] 检测到 {len(p_forward_ids)} 条 {[f['id'] for f in p_forward_ids]}")
            records = []
            for it in p_forward_ids:
                txt = await resolve_forward_text(ws, it["id"], it["preview"],
                                                 event.get("message_id"), it.get("content"))
                if txt:
                    records.append(txt)
            record_text = "\n---\n".join(records)
            if not record_text:
                await send_private_msg(ws, user_id, "（聊天记录读取失败，可能已过期或格式不支持）")
                return
            plain = strip_forward_cq(clean_text)
            clean_text = (plain + "\n\n[聊天记录内容]\n" + record_text) if plain else ("[聊天记录内容]\n" + record_text)

        # 图片识别：私聊发图直接识别
        p_images = extract_image_segments(event)
        if p_images:
            if not vision_enabled():
                await send_private_msg(ws, user_id, "图片识别暂时不可用（本地视觉模型未就绪）。", raw=True)
                return
            log_msg(f"[私聊图片] user={user_id} 张数={len(p_images)}")
            descriptions = []
            for i, seg in enumerate(p_images):
                # 在 async 上下文里先做 WS 操作（不会 deadlock）
                local_path = await _get_img_local(ws, seg.file_id) if seg.file_id else ""
                fresh_url = await _refresh_img_url(ws, seg.url) if seg.url else ""
                desc = await recognize_image_async(seg.url, clean_text if clean_text else VL_PROMPT,
                                                   file_id=seg.file_id, fresh_url=fresh_url, local_path=local_path)
                descriptions.append(desc if desc else f"[视觉输入日志]: 第{i+1}张识别失败")
            img_result = "\n\n".join(descriptions)
            clean_text = (clean_text + "\n\n[图片内容]\n" + img_result) if clean_text else ("[图片内容]\n" + img_result)

        if not clean_text:
            await send_private_msg(ws, user_id, "……说话。别发空消息。")
            return
        # 窗：只收开发者的内容；门关着时这里什么都不做
        space_record_window(clean_text, user_id, sender_nick)

        # 私聊 TTS 指令
        if clean_text in ("!tts", "!语音"):
            tts_enabled[0] = not tts_enabled[0]
            await send_private_msg(ws, user_id, f"语音回复已{'开启' if tts_enabled[0] else '关闭'}。音色：{TTS_CFG['voice']}", raw=True)
            return
        if clean_text.startswith("!ttstest ") or clean_text.startswith("!语音测试 "):
            test_text = clean_text.split(None, 1)[1].strip() if " " in clean_text else "语音链路测试，这句话会被转成语音。"
            audio = await tts_text_to_mp3(test_text)
            if audio:
                await send_private_voice(ws, user_id, audio)
                await send_private_msg(ws, user_id, f"[语音已发送] 文本：{test_text}", raw=True)
            else:
                await send_private_msg(ws, user_id, "❌语音合成失败，请检查 edge-tts 与网络。", raw=True)
            return
        # 音色/语速/音调调节
        if clean_text == "!ttsvoice" or clean_text == "!音色":
            await send_private_msg(ws, user_id, f"当前音色：{TTS_CFG['voice']}\n语速：{TTS_CFG['rate']}  音调：{TTS_CFG['pitch']}\n切换：!音色 zh-CN-YunjianNeural", raw=True)
            return
        if clean_text.startswith("!ttsvoice ") or clean_text.startswith("!音色 "):
            new_voice = clean_text.split(None, 1)[1].strip()
            TTS_CFG["voice"] = new_voice
            await send_private_msg(ws, user_id, f"音色已切换为：{new_voice}。用 !语音测试 试听。", raw=True)
            return
        if clean_text.startswith("!ttsrate ") or clean_text.startswith("!语速 "):
            val = clean_text.split(None, 1)[1].strip()
            TTS_CFG["rate"] = val
            await send_private_msg(ws, user_id, f"语速已设为：{val}（如 -10% 放慢、+10% 加快）", raw=True)
            return
        if clean_text.startswith("!ttspitch ") or clean_text.startswith("!音调 "):
            val = clean_text.split(None, 1)[1].strip()
            TTS_CFG["pitch"] = val
            await send_private_msg(ws, user_id, f"音调已设为：{val}（如 +5Hz 升高、-10Hz 降低）", raw=True)
            return
        if clean_text.startswith("!销账"):
            # 2.f 销账的开发者按下通道·私聊版（角色的边界①：真执行只走开发者命令）
            _t = clean_text.replace("！", "!")
            parts_ = _t[3:].strip().split(None, 1)
            if not parts_:
                await send_private_msg(ws, user_id,
                                       "用法：!销账 <批次号|last> [备注]——可先让角色调 read_revoke_log 查清单。", raw=True)
                return
            _r = revoke_source(parts_[0], by="用户", note=(parts_[1] if len(parts_) > 1 else ""), confirmed=True)
            await send_private_msg(ws, user_id, _r, raw=True)
            return

        # 私聊直接进入QA回答，无需@，不分RP/QA模式
        reply = await call_qa_private(ws, user_id, clean_text, sender_nick)
        if tts_enabled[0]:
            await send_reply_with_tts(ws, user_id, reply, is_group=False)
        else:
            await send_private_msg(ws, user_id, reply)
        return

    if msg_type != "group":
        return

    group_id = event["group_id"]
    user_id = event["user_id"]
    raw_msg = event["raw_message"]
    self_id_str = str(event["self_id"])

    # 兼容 array/string 两种消息格式判断 @机器人
    import re
    at_self = False
    clean_text = raw_msg
    msg = event.get("message", [])
    if isinstance(msg, list):
        # array 格式：从消息段提取文本，跳过 at 段
        parts = []
        for seg in msg:
            if seg.get("type") == "at":
                if str(seg.get("data", {}).get("qq", "")) == self_id_str:
                    at_self = True
            elif seg.get("type") == "text":
                parts.append(seg.get("data", {}).get("text", ""))
        clean_text = "".join(parts).strip()
    else:
        # string 格式（CQ 码）
        pass
    # 兼容 CQ 码 @ 格式
    if not at_self:
        at_self = bool(re.search(rf"\[CQ:at,qq={self_id_str}[,\]]", raw_msg))
    # 兼容纯文本 @AGENT / @昵称 格式（某些QQ客户端不生成真正的at段）
    if not at_self:
        # 获取机器人昵称用于匹配
        bot_nick = event.get("sender", {}).get("nickname", "") or "AGENT"
        at_patterns = [r"@AGENT", r"@Agent", r"@agent", rf"@{self_id_str}"]
        for pat in at_patterns:
            if re.search(pat, raw_msg):
                at_self = True
                break
    # 清理 clean_text：去掉 CQ 码 @ 和 纯文本 @AGENT 前缀
    clean_text = re.sub(r"\[CQ:at,qq=\d+[,\][^\]]*\]", "", raw_msg)
    clean_text = re.sub(r"@AGENT\s*", "", clean_text, flags=re.IGNORECASE)
    clean_text = re.sub(rf"@{self_id_str}\s*", "", clean_text)
    clean_text = clean_text.strip()
    print(f"[收到群消息] group={group_id} user={user_id} at_self={at_self} raw={raw_msg[:80]} clean={clean_text[:80]}", flush=True)
    if at_self:
        seg_types = [s.get("type") for s in msg] if isinstance(msg, list) else "str"
        log_msg(f"[群聊原文] group={group_id} user={user_id} raw={raw_msg[:300]} segs={seg_types}")
        # 窗：群聊里也只记开发者说的话；门关着时这里什么都不做
        _g_sender = event.get("sender", {})
        space_record_window(clean_text, user_id,
                            _g_sender.get("card") or _g_sender.get("nickname") or "",
                            group_id=group_id)

    # ========= 聊天记录（合并转发）解析：读取内容后交给AI =========
    forward_ids = extract_forward_ids(event)
    if forward_ids and at_self:
        log_msg(f"[群聊聊天记录] 检测到 {len(forward_ids)} 条 {[f['id'] for f in forward_ids]}")
        await send_group_msg(ws, group_id, f"📋 正在读取聊天记录…（共{len(forward_ids)}条）", raw=True)
        records = []
        for it in forward_ids:
            txt = await resolve_forward_text(ws, it["id"], it["preview"],
                                             event.get("message_id"), it.get("content"))
            if txt:
                records.append(txt)
        record_text = "\n---\n".join(records)
        if not record_text:
            await send_group_msg(ws, group_id, "⚠️ 聊天记录读取失败（可能已过期或格式不支持）。", raw=True)
            return
        plain = strip_forward_cq(clean_text)
        question = (plain + "\n\n[聊天记录内容]\n" + record_text) if plain else ("[聊天记录内容]\n" + record_text)
        fwd_sender = event.get("sender", {})
        fwd_nick = fwd_sender.get("card") or fwd_sender.get("nickname") or str(user_id)
        if bot_mode == "rp":
            role_info = user_roles.get(str(user_id))
            role = role_info["role"] if role_info else "unknown"
            name = role_info["nickname"] if role_info else fwd_nick
            result = await call_deepseek_async(question, role, name)
            await send_group_msg(ws, group_id, result["text"])
        else:
            await call_qa(ws, group_id, question, fwd_nick, user_id)
        return
    # ==============================

    # ========= 图片识别处理 =========
    g_images = extract_image_segments(event)
    if g_images and at_self:
        # @机器人 + 图片 = 识别图片
        if not vision_enabled():
            await send_group_msg(ws, group_id, f"⚠️图片识别功能未配置。\n当前视觉模型：{VL_MODEL or '(未设置)'}\n请确认本地Ollama已启动并已拉取该模型。", raw=True)
            return
        descriptions = []
        for i, seg in enumerate(g_images):
            # 在 async 上下文里先做 WS 操作（不会 deadlock）
            local_path = await _get_img_local(ws, seg.file_id) if seg.file_id else ""
            fresh_url = await _refresh_img_url(ws, seg.url) if seg.url else ""
            prompt = clean_text if clean_text else VL_PROMPT
            desc = await recognize_image_async(seg.url, prompt, file_id=seg.file_id,
                                               fresh_url=fresh_url, local_path=local_path)
            descriptions.append(desc if desc else f"[视觉输入日志]: 第{i+1}张识别失败")
        img_result = "\n\n".join(descriptions)
        # 跑团模式：把图片描述加入场景
        if bot_mode == "rp":
            # 将图片描述作为KP场景的一部分
            scene = f"[KP发送了图片]\n{img_result}"
            if clean_text:
                scene = f"{clean_text}\n[图片内容]\n{img_result}"
            # 判断发送者身份
            img_sender_info = user_roles.get(str(user_id))
            img_role = img_sender_info["role"] if img_sender_info else "unknown"
            img_name = img_sender_info["nickname"] if img_sender_info else event.get("sender", {}).get("nickname", str(user_id))
            result = await call_deepseek_async(scene, img_role, img_name)
            await send_group_msg(ws, group_id, result["text"])
            # 处理检定申请
            if result["roll_request"]:
                skill_name = result["roll_request"]["skill"]
                difficulty = result["roll_request"]["difficulty"]
                skill_value = None
                if skill_name == "幸运":
                    skill_value = pc["attributes"]["LUK"]
                else:
                    for k, v in pc["skills"].items():
                        if skill_name in k or k in skill_name:
                            skill_value = v
                            skill_name = k
                            break
                if skill_value is not None:
                    set_pending_roll({
                        "group_id": group_id,
                        "user_id": user_id,
                        "skill": skill_name,
                        "skill_value": skill_value,
                        "difficulty": difficulty,
                    })
                    threshold = skill_value if difficulty == "普通" else (skill_value // 2 if difficulty == "困难" else skill_value // 5)
                    await send_group_msg(ws, group_id, f"📝 {pc['name']} 申请进行 {skill_name}检定（{difficulty}）\n技能值：{skill_value}｜成功阈值：{threshold}\n\nKP请回复：\n  !yes 同意投掷\n  !no 拒绝投掷", raw=True)
        else:
            # 问答模式：把图片描述交给AI，按{{AGENT_NAME}}人格作答
            img_question = (clean_text + "\n\n[图片内容]\n" + img_result) if clean_text else ("[图片内容]\n" + img_result)
            img_sender = event.get("sender", {})
            img_nick = img_sender.get("card") or img_sender.get("nickname") or str(user_id)
            log_msg(f"[群聊图片] group={group_id} user={user_id} 张数={len(g_images)}")
            await call_qa(ws, group_id, img_question, img_nick, user_id)
        return
    # ==============================

    # ========= KP 管理指令（同时检查 raw_msg 和 clean_text）=========
    # 全角感叹号转半角，统一指令格式
    cmd_text = (clean_text if clean_text else raw_msg).replace("！", "!")

    # ========= 模式切换指令 =========
    if cmd_text in ("!mode", "!模式", "!切换"):
        if bot_mode == "rp":
            set_bot_mode("qa")
            await send_group_msg(ws, group_id, "游戏结束。封印解除。\n\n{{AGENT_NAME}}本体意识已恢复。有什么想问的？", raw=True)
        else:
            set_bot_mode("rp")
            await send_group_msg(ws, group_id, "游戏开始信号接收。封印本体自我，进入爱丽丝扮演模式。", raw=True)
        return
    # ==============================

    # TTS 语音开关
    if cmd_text in ("!tts", "!语音"):
        tts_enabled[0] = not tts_enabled[0]
        await send_group_msg(ws, group_id, f"语音回复已{'开启' if tts_enabled[0] else '关闭'}。音色：{TTS_CFG['voice']}", raw=True)
        return
    # TTS 测试：!ttstest 你好世界
    if cmd_text.startswith("!ttstest ") or cmd_text.startswith("!语音测试 "):
        test_text = cmd_text.split(None, 1)[1].strip() if " " in cmd_text else "语音链路测试，这句话会被转成语音。"
        audio = await tts_text_to_mp3(test_text)
        if audio:
            await send_group_voice(ws, group_id, audio)
            await send_group_msg(ws, group_id, f"[语音已发送] 文本：{test_text}", raw=True)
        else:
            await send_group_msg(ws, group_id, "❌语音合成失败，请检查 edge-tts 与网络。", raw=True)
        return
    # 音色/语速/音调调节
    if cmd_text == "!ttsvoice" or cmd_text == "!音色":
        await send_group_msg(ws, group_id, f"当前音色：{TTS_CFG['voice']}\n语速：{TTS_CFG['rate']}  音调：{TTS_CFG['pitch']}\n切换：!音色 zh-CN-YunjianNeural", raw=True)
        return
    if cmd_text.startswith("!ttsvoice ") or cmd_text.startswith("!音色 "):
        new_voice = cmd_text.split(None, 1)[1].strip()
        TTS_CFG["voice"] = new_voice
        await send_group_msg(ws, group_id, f"音色已切换为：{new_voice}。用 !语音测试 试听。", raw=True)
        return
    if cmd_text.startswith("!ttsrate ") or cmd_text.startswith("!语速 "):
        val = cmd_text.split(None, 1)[1].strip()
        TTS_CFG["rate"] = val
        await send_group_msg(ws, group_id, f"语速已设为：{val}（如 -10% 放慢、+10% 加快）", raw=True)
        return
    if cmd_text.startswith("!ttspitch ") or cmd_text.startswith("!音调 "):
        val = cmd_text.split(None, 1)[1].strip()
        TTS_CFG["pitch"] = val
        await send_group_msg(ws, group_id, f"音调已设为：{val}（如 +5Hz 升高、-10Hz 降低）", raw=True)
        return
    # ==============================

    # 问答模式：不需要@机器人也回复（如果@了更优先）
    # 【注意】"!"开头的指令优先走指令分支：否则 qa 模式下 @机器人 发 !记忆/!clear/!状态 会被当成问题丢给 AI
    if bot_mode == "qa" and not cmd_text.startswith("!"):
        sender_info = event.get("sender", {})
        sender_nick = sender_info.get("card") or sender_info.get("nickname") or str(user_id)
        print(f"[QA触发] user_id={user_id}, nick={sender_nick!r}, card={sender_info.get('card')!r}, nickname={sender_info.get('nickname')!r}", flush=True)
        if at_self:
            question = clean_text
            if not question:
                await send_group_msg(ws, group_id, "请@我之后输入你的问题", raw=True)
                return
            # 开发者特殊触发词
            if user_id == DEVELOPER_QQ and "能不能别这么说" in question:
                await send_group_msg(ws, group_id, "你只是怕了，ufzh。", raw=True)
                return
            await call_qa(ws, group_id, question, sender_nick, user_id)
            return
        # 问答模式下不@也可以触发（如果消息以"问"或"？"开头）
        if clean_text.startswith(("问", "？", "?", "请问", "AI", "ai")):
            await call_qa(ws, group_id, clean_text, sender_nick, user_id)
            return
    # ==============================

    if cmd_text.startswith("!san "):
        try:
            val = int(cmd_text.split()[1])
            pc["san"] = max(0, min(pc["san_max"], pc["san"] + val))
            save_state()
            await send_group_msg(ws, group_id, f"✅SAN已变更，当前SAN：{pc['san']}/{pc['san_max']}", raw=True)
        except:
            await send_group_msg(ws, group_id, "❌格式：!san -10 / !san +5", raw=True)
        return
    if cmd_text.startswith("!hp "):
        try:
            val = int(cmd_text.split()[1])
            pc["hp"] = max(0, min(pc["hp_max"], pc["hp"] + val))
            save_state()
            await send_group_msg(ws, group_id, f"✅HP已变更，当前HP：{pc['hp']}/{pc['hp_max']}", raw=True)
        except:
            await send_group_msg(ws, group_id, "❌格式：!hp -3 / !hp +2", raw=True)
        return
    if cmd_text.startswith("!clear"):
        # 【注意】只清对话记忆，绝不触碰 agent_notes.md（AI私人笔记：第一部分+第二部分+批注，独立存在，永不参与清理）
        pc["memory"].clear()
        qa_memory.clear()
        clear_qa_summary()
        await tiered_memory.record_clear_tombstone()  # 墓碑：L0事件+L2记录（L0/L2存量不动）
        save_state()
        await send_group_msg(ws, group_id, "✅所有记忆已清空（PC剧情 + QA对话 + 长期摘要）", raw=True)
        return
    if cmd_text.startswith("!销账"):
        # 2.f 销账的开发者按下通道（角色的边界①：真执行只在这里，LLM 调用只算提议）
        # 用法：!销账 <批次号|last> [备注]
        parts_ = cmd_text[3:].strip().split(None, 1)
        if not parts_:
            await send_group_msg(ws, group_id,
                                 "用法：!销账 <批次号|last> [备注]——先调 read_revoke_log 或看提议记录确认批次。", raw=True)
            return
        _r = revoke_source(parts_[0], by="用户", note=(parts_[1] if len(parts_) > 1 else ""), confirmed=True)
        await send_group_msg(ws, group_id, _r, raw=True)
        return
    if cmd_text.startswith("!清空"):
        # 【注意】只清对话记忆，绝不触碰 agent_notes.md（AI私人笔记：第一部分+第二部分+批注，独立存在，永不参与清理）
        pc["memory"].clear()
        qa_memory.clear()
        clear_qa_summary()
        await tiered_memory.record_clear_tombstone()  # 墓碑：L0事件+L2记录（L0/L2存量不动）
        save_state()
        await send_group_msg(ws, group_id, "✅所有记忆已清空（PC剧情 + QA对话 + 长期摘要）", raw=True)
        return
    if cmd_text.startswith("!frenzy"):
        op = cmd_text.split()[-1]
        if op == "on":
            pc["is_frenzy"] = True
            await send_group_msg(ws, group_id, "✅PC进入狂乱状态", raw=True)
        elif op == "off":
            pc["is_frenzy"] = False
            await send_group_msg(ws, group_id, "✅PC退出狂乱状态", raw=True)
        save_state()
        return

    # !新场景 / !场景重置 — KP切换场景时重置技能冷却
    if cmd_text in ("!新场景", "!场景重置", "!reset_scene", "!场景切换"):
        reset_scene_skills()
        await send_group_msg(ws, group_id, f"✅ 场景已切换（场景#{scene_counter}），技能使用冷却已重置\n被禁用的技能已恢复，可重新使用。", raw=True)
        return

    # ========= 用户角色声明（KP/PC识别）=========
    # !我是KP — 声明自己是KP（主持人）
    # !我是PC — 声明自己是PC（玩家）
    # !身份 / !角色 — 查看当前用户角色
    sender_nick = event.get("sender", {}).get("nickname", str(user_id))
    if cmd_text in ("!我是KP", "!我是kp", "!我是Kp", "!KP", "!kp"):
        user_roles[str(user_id)] = {"role": "kp", "nickname": sender_nick}
        save_state()
        await send_group_msg(ws, group_id, f"✅ 已登记【{sender_nick}】为 KP（主持人）\n机器人会将你的消息视为场景描述，PC会据此行动。", raw=True)
        return
    if cmd_text in ("!我是PC", "!我是pc", "!我是Pc", "!PC", "!pc"):
        user_roles[str(user_id)] = {"role": "pc", "nickname": sender_nick}
        save_state()
        await send_group_msg(ws, group_id, f"✅ 已登记【{sender_nick}】为 PC（玩家）\n机器人会将你的消息视为玩家行动，爱丽丝会与你互动。", raw=True)
        return
    if cmd_text in ("!身份", "!角色", "!我的身份", "!我的角色"):
        role_info = user_roles.get(str(user_id))
        if role_info:
            role_cn = "KP（主持人）" if role_info["role"] == "kp" else "PC（玩家）"
            await send_group_msg(ws, group_id, f"👤 你的身份：{role_cn}\n昵称：{role_info['nickname']}", raw=True)
        else:
            await send_group_msg(ws, group_id, f"👤 你尚未声明身份\n请发送：\n  !我是KP — 声明为主持人\n  !我是PC — 声明为玩家", raw=True)
        return
    if cmd_text in ("!身份列表", "!角色列表", "!所有身份"):
        if not user_roles:
            await send_group_msg(ws, group_id, "📋 暂无用户声明身份", raw=True)
        else:
            lines = ["📋 已登记身份："]
            for uid, info in user_roles.items():
                role_cn = "KP" if info["role"] == "kp" else "PC"
                lines.append(f"  {info['nickname']}({uid}) → {role_cn}")
            await send_group_msg(ws, group_id, "\n".join(lines))
        return

    # ========= 其他PC管理 =========
    # !nn 姓名 — 登记其他PC姓名
    # !st 姓名 技能名数值 技能名数值 ... — 录入其他PC技能
    # !pc列表 — 查看所有PC
    # !pc 姓名 — 查看某PC信息
    if cmd_text.startswith("!nn") or cmd_text.startswith("！nn"):
        parts = clean_text.split(None, 1)
        if len(parts) < 2 or not parts[1].strip():
            await send_group_msg(ws, group_id, "用法：!nn 姓名\n例：!nn 张三", raw=True)
            return
        pc_name = parts[1].strip()
        if "other_pcs" not in bot_state_extra:
            bot_state_extra["other_pcs"] = {}
        bot_state_extra["other_pcs"][str(user_id)] = {"name": pc_name, "skills": {}}
        save_state()
        await send_group_msg(ws, group_id, f"✅ 已登记PC：{pc_name}\n用 !st {pc_name} 技能名数值 ... 录入技能", raw=True)
        return

    if cmd_text.startswith("!st") or cmd_text.startswith("！st"):
        parts = clean_text.split(None, 2)
        if len(parts) < 3:
            await send_group_msg(ws, group_id,
                "用法：!st 姓名 技能名数值 ...\n"
                "例：!st 张三 侦查60聆听55图书馆使用40\n"
                "也可用骰娘格式：!st 张三 力量40str40敏捷60侦查60")
            return
        pc_name = parts[1].strip()
        skill_str = parts[2].strip()
        if "other_pcs" not in bot_state_extra:
            bot_state_extra["other_pcs"] = {}
        if str(user_id) not in bot_state_extra["other_pcs"]:
            bot_state_extra["other_pcs"][str(user_id)] = {"name": pc_name, "skills": {}}
        bot_state_extra["other_pcs"][str(user_id)]["name"] = pc_name
        skills = bot_state_extra["other_pcs"][str(user_id)]["skills"]

        import re as _re
        # 匹配 技能名+数字 格式（中英文混合）
        matches = _re.findall(r'([^\d\s]+?)(\d+)', skill_str)
        for sname, sval in matches:
            sname = sname.strip()
            sval = int(sval)
            # 别名映射
            alias = {
                "str": "力量", "dex": "敏捷", "con": "体质", "siz": "体型",
                "app": "外貌", "int": "智力", "pow": "意志", "edu": "教育",
                "luk": "幸运", "luck": "幸运", "san": "理智", "mp": "魔法",
                "hp": "体力", "cm": "克苏鲁神话",
                "侦查": "侦查", "聆听": "聆听", "图书馆": "图书馆使用",
                "计算机": "计算机使用", "电脑": "计算机使用",
                "信用": "信用评级", "信誉": "信用评级",
                "汽车": "汽车驾驶", "驾驶": "汽车驾驶",
                "斗殴": "斗殴", "手枪": "手枪", "母语": "母语",
                "说服": "说服", "心理学": "心理学", "急救": "急救",
                "历史": "历史", "神秘学": "神秘学", "潜行": "潜行",
                "闪避": "闪避", "攀爬": "攀爬", "跳跃": "跳跃",
                "取悦": "取悦", "魅惑": "魅惑", "话术": "话术",
                "恐吓": "恐吓", "妙手": "妙手", "追踪": "追踪",
                "生存": "生存", "游泳": "游泳", "投掷": "投掷",
                "驯兽": "驯兽", "潜水": "潜水", "爆破": "爆破",
                "读唇": "读唇", "催眠": "催眠", "炮术": "炮术",
                "锁匠": "锁匠", "机械维修": "机械维修",
                "医学": "医学", "博物学": "博物学", "领航": "领航",
                "导航": "领航", "自然学": "博物学",
                "重型操作": "重型操作", "重型机械": "重型操作",
                "精神分析": "精神分析", "骑术": "骑术",
                "电气维修": "电气维修", "电子学": "电子学",
                "估价": "估价", "人类学": "人类学", "考古学": "考古学",
                "会计": "会计", "乔装": "乔装", "法律": "法律",
                "语言学": "语言学", "书法": "书法/文书",
                "文书": "书法/文书",
                "灵感": "智力", "力量": "力量", "敏捷": "敏捷",
                "体质": "体质", "体型": "体型", "外貌": "外貌",
                "智力": "智力", "意志": "意志", "教育": "教育",
                "幸运": "幸运", "理智": "理智", "魔法": "魔法",
                "体力": "体力",
            }
            mapped = alias.get(sname.lower(), alias.get(sname, sname))
            skills[mapped] = sval

        save_state()
        skill_list = ", ".join(f"{k}{v}" for k, v in sorted(skills.items(), key=lambda x: -x[1])[:10])
        await send_group_msg(ws, group_id,
            f"✅ PC【{pc_name}】技能已录入\n共{len(skills)}项\nTop: {skill_list}...")
        return

    if cmd_text in ("!pc列表", "!pc list", "!其他pc"):
        pcs = bot_state_extra.get("other_pcs", {})
        if not pcs:
            await send_group_msg(ws, group_id, "📋 暂无其他PC\n用 !nn 姓名 登记\n用 !st 姓名 技能名数值 录入技能", raw=True)
        else:
            lines = ["📋 其他PC："]
            for uid, info in pcs.items():
                lines.append(f"  {info['name']}({uid}) → {len(info.get('skills',{}))}项技能")
            await send_group_msg(ws, group_id, "\n".join(lines))
        return

    if cmd_text.startswith("!pc ") or cmd_text.startswith("！pc "):
        pc_name = clean_text.split(None, 1)[1].strip() if len(clean_text.split(None, 1)) > 1 else ""
        pcs = bot_state_extra.get("other_pcs", {})
        found = None
        for uid, info in pcs.items():
            if info["name"] == pc_name:
                found = info
                break
        if not found:
            await send_group_msg(ws, group_id, f"❌ 未找到PC：{pc_name}", raw=True)
            return
        skills = found.get("skills", {})
        if not skills:
            await send_group_msg(ws, group_id, f"📋 {found['name']}：暂无技能数据\n用 !st {found['name']} 技能名数值 录入", raw=True)
            return
        sorted_s = sorted(skills.items(), key=lambda x: -x[1])
        lines = [f"📋 {found['name']}的技能（{len(skills)}项）："]
        for sname, sval in sorted_s:
            lines.append(f"  {sname}: {sval}")
        await send_group_msg(ws, group_id, "\n".join(lines))
        return
    # ==============================

    # ========= GitHub 记忆上传 =========
    # !上传 / !备份 — 将记忆和PC状态上传到GitHub私人仓库
    if cmd_text in ("!上传", "!备份", "!upload", "!backup"):
        await send_group_msg(ws, group_id, "📤 正在上传记忆到GitHub私人仓库...")
        success, msg = upload_memory_to_github()
        if success:
            await send_group_msg(ws, group_id, f"✅ 记忆上传成功！\n{msg}\n\n仓库：https://github.com/{GITHUB_USER}/{GITHUB_REPO}", raw=True)
        else:
            await send_group_msg(ws, group_id, f"❌ 上传失败\n{msg}\n\n请检查GITHUB_TOKEN配置（GitHub已废弃密码认证，需使用Personal Access Token）", raw=True)
        return
    # ==============================


    # ========= 骰子检定指令 =========
    # !r 技能名 / !r 困难 技能名 — 申请投掷（其他PC用，按录入数值算）
    # !yes / !同意 — KP同意申请
    # !no / !拒绝 — KP拒绝申请
    # !luck — 申请幸运检定
    if cmd_text.startswith("!r ") or cmd_text.startswith("!roll ") or cmd_text == "!luck":
        roll_cmd = cmd_text[3:].strip() if cmd_text.startswith("!r ") else (cmd_text[6:].strip() if cmd_text.startswith("!roll ") else "")
        # 幸运检定
        if cmd_text == "!luck":
            skill_name = "幸运"
            difficulty = "普通"
        else:
            parts = roll_cmd.split()
            if not parts:
                await send_group_msg(ws, group_id, "❌格式：!r 技能名 / !r 困难 技能名 / !r 极难 技能名 / !luck", raw=True)
                return
            if parts[0] in ("困难", "极难"):
                difficulty = parts[0]
                skill_name = "".join(parts[1:]).strip()
                if not skill_name:
                    await send_group_msg(ws, group_id, "❌格式：!r 困难 技能名", raw=True)
                    return
            else:
                difficulty = "普通"
                skill_name = roll_cmd
        # 查找技能值 — 优先用其他PC的录入值
        other_pc_info = bot_state_extra.get("other_pcs", {}).get(str(user_id))
        if other_pc_info and other_pc_info.get("skills"):
            # 用其他PC的技能值
            pc_name = other_pc_info["name"]
            pc_skills = other_pc_info["skills"]
            skill_value = None
            # 属性映射
            import re as _re3
            short = _re3.sub(r"[鉴定检定]+$", "", skill_name) if skill_name else skill_name
            attr_map3 = {"灵感": "智力", "力量": "力量", "敏捷": "敏捷", "体质": "体质",
                        "体型": "体型", "外貌": "外貌", "智力": "智力", "意志": "意志",
                        "教育": "教育", "幸运": "幸运"}
            short = attr_map3.get(short, short)
            if short in pc_skills:
                skill_value = pc_skills[short]
                skill_name = short
            else:
                for k, v in pc_skills.items():
                    if short in k or k in short:
                        skill_value = v
                        skill_name = k
                        break
            if skill_value is None:
                await send_group_msg(ws, group_id, f"❌{pc_name}找不到技能：{skill_name}\n请用 !st {pc_name} 技能名数值 录入", raw=True)
                return
        else:
            # 没有录入其他PC数据，用爱丽丝的技能值
            pc_name = pc["name"]
            skill_value = None
            if skill_name == "幸运":
                skill_value = pc["attributes"]["LUK"]
            else:
                for k, v in pc["skills"].items():
                    if skill_name in k or k in skill_name:
                        skill_value = v
                        skill_name = k
                        break
            if skill_value is None:
                await send_group_msg(ws, group_id, f"❌找不到技能：{skill_name}\n可用技能：{', '.join(list(pc['skills'].keys()) + ['幸运'])}", raw=True)
                return
        # 检查是否有待批准的申请
        if pending_roll is not None:
            await send_group_msg(ws, group_id, f"⏳已有待批准的检定申请：{pending_roll['skill']}（{pending_roll['difficulty']}）\nKP请用 !yes 同意 或 !no 拒绝")
            return
        # 创建申请
        set_pending_roll({
            "group_id": group_id,
            "user_id": user_id,
            "skill": skill_name,
            "skill_value": skill_value,
            "difficulty": difficulty,
            "pc_name": pc_name,
        })
        await send_group_msg(ws, group_id, f"📝 {pc_name} 申请进行 {skill_name}检定（{difficulty}）\n技能值：{skill_value}｜成功阈值：{skill_value if difficulty=='普通' else (skill_value//2 if difficulty=='困难' else skill_value//5)}\n\nKP请回复：\n  !yes 同意投掷\n  !no 拒绝投掷", raw=True)
        return
    # KP同意
    if cmd_text in ("!yes", "!同意", "!approve", "!agree"):
        if pending_roll is None:
            await send_group_msg(ws, group_id, "❌当前没有待批准的检定申请", raw=True)
            return
        # 检查群组
        if pending_roll["group_id"] != group_id:
            await send_group_msg(ws, group_id, "❌申请不在本群", raw=True)
            return
        # 投掷
        roll_value = roll_d100()
        result = judge_roll(roll_value, pending_roll["skill_value"], pending_roll["difficulty"])
        result_text = format_roll_result(
            pending_roll.get("pc_name", pc["name"]), pending_roll["skill"], roll_value,
            pending_roll["skill_value"], pending_roll["difficulty"], result
        )
        await send_group_msg(ws, group_id, result_text)
        # 检定成功后，该技能在本场景内禁用
        if "成功" in result:
            skill_disabled.add(pending_roll["skill"])
        # 记录检定结果（更新连续失败计数）
        register_check_result("成功" in result)
        # 清空待批准
        set_pending_roll(None)
        return
    # KP拒绝
    if cmd_text in ("!no", "!拒绝", "!deny", "!reject", "!cancel"):
        if pending_roll is None:
            await send_group_msg(ws, group_id, "❌当前没有待批准的检定申请", raw=True)
            return
        await send_group_msg(ws, group_id, f"🚫KP拒绝了 {pc['name']} 的 {pending_roll['skill']}检定申请")
        set_pending_roll(None)
        return
    # ==============================

    # ========= 骰子机器人功能 =========
    # !d  / !dice            — 投一个D100
    # !d2 / !d2 6            — 投N个D2
    # !d4 / !d4 3            — 投N个D4
    # !d6 / !d6 3            — 投N个D6
    # !d8 / !d8 2            — 投N个D8
    # !d10                   — 投一个D10
    # !d12                   — 投一个D12
    # !d20                   — 投一个D20
    # !d100 / !d100 5        — 投N个D100
    # !coin / !flip          — 抛硬币
    # !rd 技能名             — 直接投检定（无需KP批准，立即出结果）
    # !rd 困难 技能名        — 困难检定
    # !rd 极难 技能名        — 极难检定
    # !sc                    — SAN检定（1d100对比当前SAN）
    # !sc 10 / !sc 3d6       — 自定SAN check公式
    # !ra 技能名             — 模拟COC7检定（等同于!rd）
    # !rh                    — 重投上一次检定
    # !ddj                   — 大成功判定（1-5大成功，96-100大失败）
    # !luck                  — 幸运检定
    dice_match = False
    # 多面骰子 !dN [count]
    import re as re_dice
    m = re_dice.match(r"^!d(\d+)\s*(\d*)$", cmd_text)
    if m:
        dice_match = True
        sides = int(m.group(1))
        count = int(m.group(2)) if m.group(2) else 1
        if sides not in (2, 4, 6, 8, 10, 12, 20, 100):
            await send_group_msg(ws, group_id, f"❌不支持的骰子面数：D{sides}\n支持：D2/D4/D6/D8/D10/D12/D20/D100", raw=True)
        elif count < 1 or count > 100:
            await send_group_msg(ws, group_id, "❌骰子数量范围：1-100", raw=True)
        else:
            rolls = [random.randint(1, sides) for _ in range(count)]
            total = sum(rolls)
            if count == 1:
                await send_group_msg(ws, group_id, f"🎲 D{sides} = {rolls[0]}")
            else:
                rolls_str = " + ".join(str(r) for r in rolls)
                await send_group_msg(ws, group_id, f"🎲 {count}D{sides}: [{rolls_str}] = {total}")

    # 抛硬币 !coin / !flip
    if not dice_match and cmd_text in ("!coin", "!flip", "!硬币", "!抛硬币"):
        dice_match = True
        result = "正面" if random.randint(0, 1) == 0 else "反面"
        await send_group_msg(ws, group_id, f"🪙 硬币 → {result}")

    # 大成功/大失败判定 !ddj [D100值]
    if not dice_match and cmd_text.startswith("!ddj"):
        dice_match = True
        parts = cmd_text.split()
        roll_val = random.randint(1, 100) if len(parts) < 2 else int(parts[1])
        if roll_val <= 5:
            result = "🎯 大成功"
        elif roll_val >= 96:
            result = "💀 大失败"
        else:
            result = "⚪ 普通"
        await send_group_msg(ws, group_id, f"🎲 D100 = {roll_val}\n{result}")

    # SAN检定 !sc [成功损失/失败损失] 或 !sc [公式]
    # COC7标准SAN check：D100对比当前SAN值
    # 格式：!sc 0/1 (成功掉0/失败掉1), !sc 1/1d3, !sc 1/1d10, !sc 1d2/1d10
    if not dice_match and (cmd_text.startswith("!sc") or "sancheck" in cmd_text.lower() or "san check" in cmd_text.lower()):
        dice_match = True
        # 提取参数
        parts = cmd_text.split(maxsplit=1)
        formula_str = parts[1].strip() if len(parts) > 1 else "1/1d6"
        # 解析 成功/失败 格式
        if "/" in formula_str:
            success_formula, fail_formula = formula_str.split("/", 1)
        else:
            # 单数值：成功掉0，失败掉该值
            success_formula = "0"
            fail_formula = formula_str

        def roll_san_formula(formula):
            """投掷SAN损失公式，返回(损失值, 投掷详情)"""
            formula = formula.strip()
            rolls_detail = []
            total = 0
            for token in formula.replace("+", " +").replace("-", " -").split():
                token = token.strip()
                if not token:
                    continue
                dm = re_dice.match(r"^(\d*)d(\d+)$", token.lower())
                if dm:
                    cnt = int(dm.group(1)) if dm.group(1) else 1
                    s = int(dm.group(2))
                    rolls = [random.randint(1, s) for _ in range(cnt)]
                    s_val = sum(rolls)
                    total += s_val
                    if cnt > 1:
                        rolls_detail.append(f"{cnt}D{s}=[{'+'if len(rolls)>1 else ''}{'+'.join(str(r) for r in rolls)}]={s_val}")
                    else:
                        rolls_detail.append(f"D{s}={rolls[0]}")
                else:
                    try:
                        total += int(token)
                        rolls_detail.append(f"{token}")
                    except:
                        pass
            return total, " + ".join(rolls_detail) if rolls_detail else "0"

        # 投SAN check (1d100对比当前SAN)
        san_roll = random.randint(1, 100)
        old_san = pc["san"]
        success_loss, success_detail = roll_san_formula(success_formula)
        fail_loss, fail_detail = roll_san_formula(fail_formula)
        is_success = san_roll <= old_san
        actual_loss = success_loss if is_success else fail_loss
        actual_detail = success_detail if is_success else fail_detail
        pc["san"] = max(0, pc["san"] - actual_loss)
        new_san = pc["san"]
        # 狂乱判定
        frenzy_note = ""
        if actual_loss >= 5:
            if not pc["is_frenzy"]:
                pc["is_frenzy"] = True
                frenzy_note = f"\n  ⚠️单次SAN损失≥5，进入临时狂乱！"
            else:
                frenzy_note = f"\n  ⚠️单次SAN损失≥5，狂乱持续！"
        if pc["san"] <= 0:
            frenzy_note += "\n  💀SAN归零，永久狂乱！"
        # 1/5 SAN判定（长期狂乱）
        san_threshold = old_san // 5
        if actual_loss >= san_threshold:
            frenzy_note += f"\n  💀单次损失≥SAN值1/5({san_threshold})，长期狂乱！"

        result_str = "✅ 检定成功" if is_success else "❌ 检定失败"
        await send_group_msg(ws, group_id,
            f"🧠 SAN Check（COC7标准）\n"
            f"━━━━━━━━━━━━━━\n"
            f"  D100 = {san_roll} / SAN = {old_san}\n"
            f"  {result_str}（{'≤' if is_success else '>'}{old_san}）\n"
            f"  损失公式: 成功 {success_formula}={success_loss} / 失败 {fail_formula}={fail_loss}\n"
            f"  实际损失: {actual_detail} = {actual_loss}\n"
            f"  SAN: {old_san} → {new_san}{frenzy_note}\n"
            f"━━━━━━━━━━━━━━")

    # 直接检定 !rd / !ra 技能名 [难度]
    if not dice_match and (cmd_text.startswith("!rd ") or cmd_text.startswith("!ra ")):
        dice_match = True
        roll_cmd = cmd_text[4:].strip()
        parts = roll_cmd.split()
        if not parts:
            await send_group_msg(ws, group_id, "❌格式：!rd 技能名 / !rd 困难 技能名 / !rd 极难 技能名", raw=True)
        else:
            if parts[0] in ("困难", "极难"):
                difficulty = parts[0]
                skill_name = "".join(parts[1:]).strip()
            else:
                difficulty = "普通"
                skill_name = roll_cmd
            # 优先用其他PC的录入值
            other_pc_info = bot_state_extra.get("other_pcs", {}).get(str(user_id))
            roll_pc_name = pc["name"]
            if other_pc_info and other_pc_info.get("skills"):
                roll_pc_name = other_pc_info["name"]
                pc_skills = other_pc_info["skills"]
                skill_value = None
                import re as _re4
                short = _re4.sub(r"[鉴定检定]+$", "", skill_name) if skill_name else skill_name
                attr_map4 = {"灵感": "智力", "力量": "力量", "敏捷": "敏捷", "体质": "体质",
                            "体型": "体型", "外貌": "外貌", "智力": "智力", "意志": "意志",
                            "教育": "教育", "幸运": "幸运"}
                short = attr_map4.get(short, short)
                if short in pc_skills:
                    skill_value = pc_skills[short]
                    skill_name = short
                else:
                    for k, v in pc_skills.items():
                        if short in k or k in short:
                            skill_value = v
                            skill_name = k
                            break
            else:
                # 用爱丽丝的技能值
                skill_value = None
                if skill_name == "幸运":
                    skill_value = pc["attributes"]["LUK"]
                else:
                    for k, v in pc["skills"].items():
                        if skill_name in k or k in skill_name:
                            skill_value = v
                            skill_name = k
                            break
            if skill_value is None:
                await send_group_msg(ws, group_id, f"❌{roll_pc_name}找不到技能：{skill_name}", raw=True)
            else:
                roll_value = roll_d100()
                result = judge_roll(roll_value, skill_value, difficulty)
                result_text = format_roll_result(
                    roll_pc_name, skill_name, roll_value,
                    skill_value, difficulty, result
                )
                await send_group_msg(ws, group_id, result_text)

    # 重投上一次检定 !rh / !reroll
    if not dice_match and cmd_text in ("!rh", "!reroll", "!重投"):
        dice_match = True
        if pending_roll is None:
            await send_group_msg(ws, group_id, "❌没有可重投的检定申请", raw=True)
        else:
            roll_value = roll_d100()
            result = judge_roll(roll_value, pending_roll["skill_value"], pending_roll["difficulty"])
            result_text = format_roll_result(
                pc["name"], pending_roll["skill"], roll_value,
                pending_roll["skill_value"], pending_roll["difficulty"], result
            )
            await send_group_msg(ws, group_id, f"🔄 重投\n{result_text}")

    # 奖惩骰 !bp N / !penalty N / !bonus N
    if not dice_match and (cmd_text.startswith("!bp ") or cmd_text.startswith("!penalty ") or cmd_text.startswith("!bonus ")):
        dice_match = True
        parts = cmd_text.split()
        try:
            bp_count = int(parts[1])
        except:
            await send_group_msg(ws, group_id, "❌格式：!bp N (N=奖惩骰数量)", raw=True)
            bp_count = 0
        if bp_count != 0:
            tens = [random.randint(0, 9) for _ in range(abs(bp_count) + 1)]
            ones = random.randint(0, 9)
            if bp_count > 0:
                # 奖励骰：取十位最小
                best_ten = min(tens)
                bp_type = "奖励骰"
            else:
                # 惩罚骰：取十位最大
                best_ten = max(tens)
                bp_type = "惩罚骰"
            roll_val = best_ten * 10 + ones
            tens_str = ", ".join(str(t) for t in tens)
            await send_group_msg(ws, group_id,
                f"🎲 {bp_type} ({abs(bp_count)}个)\n"
                f"━━━━━━━━━━━━━━\n"
                f"  十位骰: [{tens_str}]\n"
                f"  个位骰: {ones}\n"
                f"  最终: D100 = {roll_val}\n"
                f"━━━━━━━━━━━━━━")

    # 组合投掷 !roll XdY+Z  (如 !roll 3d6+5)
    if not dice_match and cmd_text.startswith("!roll "):
        dice_match = True
        formula = cmd_text[6:].strip().lower().replace(" ", "")
        # 解析公式
        total = 0
        details = []
        pattern = re_dice.compile(r"(\d*)d(\d+)|([+-]?\d+)")
        matches = pattern.findall(formula)
        for cnt_str, sides_str, num_str in matches:
            if sides_str:
                cnt = int(cnt_str) if cnt_str else 1
                sides = int(sides_str)
                rolls = [random.randint(1, sides) for _ in range(cnt)]
                s = sum(rolls)
                total += s
                details.append(f"{cnt}D{sides}={'+'if len(rolls)>1 else ''}{'+'.join(str(r) for r in rolls)}={s}")
            elif num_str:
                n = int(num_str)
                total += n
                details.append(f"{n}")
        detail_str = " + ".join(details) if details else "0"
        await send_group_msg(ws, group_id, f"🎲 {formula}\n━━━━━━━━━━━━━━\n  {detail_str}\n  = {total}\n━━━━━━━━━━━━━━")

    if dice_match:
        return
    # ==============================
    admin_keywords = {
        "!状态": (
            f"📋 {pc['name']} 状态报告\n"
            f"━━━━━━━━━━━━━━\n"
            f"职业：{pc['occupation']}\n"
            f"年龄：{pc['age']}岁 / {pc['gender']}\n"
            f"HP：{pc['hp']}/{pc['hp_max']}\n"
            f"MP：{pc['mp']}/{pc['mp_max']}\n"
            f"SAN：{pc['san']}/{pc['san_max']}\n"
            f"狂乱：{'🔴开启' if pc['is_frenzy'] else '⚪关闭'}\n"
            f"记忆条目：{len(pc['memory'])}条（上限{pc_memory_max}）\n"
            f"QA对话：{len(qa_memory)//2}轮（上限{qa_memory_max}）\n"
            f"已登记身份：{len(user_roles)}人\n"
            f"场景：#{scene_counter} | 已用技能：{len(skill_usage)}个 | 禁用：{len(skill_disabled)}个\n"
            f"连败：{consecutive_failures}次 | 疯狂暗示：{'触发中' if madness_hint_active else '冷却' if madness_hint_cooldown > 0 else '待机'}\n"
            f"━━━━━━━━━━━━━━"
        ),
        "!技能": (
            f"📊 {pc['name']} 技能表\n"
            f"━━━━━━━━━━━━━━\n"
            + "\n".join(f"  {k}：{v}" for k, v in pc["skills"].items())
            + f"\n━━━━━━━━━━━━━━"
        ),
        "!物品": (
            f"🎒 {pc['name']} 随身物品\n"
            f"━━━━━━━━━━━━━━\n"
            + "\n".join(f"  {i+1}. {item}" for i, item in enumerate(pc["inventory"]))
            + f"\n━━━━━━━━━━━━━━"
        ),
        "!属性": (
            f"📈 {pc['name']} 八维属性\n"
            f"━━━━━━━━━━━━━━\n"
            f"  STR {pc['attributes']['STR']}（力量）\n"
            f"  CON {pc['attributes']['CON']}（体质）\n"
            f"  SIZ {pc['attributes']['SIZ']}（体型）\n"
            f"  DEX {pc['attributes']['DEX']}（敏捷）\n"
            f"  APP {pc['attributes']['APP']}（外貌）\n"
            f"  INT {pc['attributes']['INT']}（智力）\n"
            f"  POW {pc['attributes']['POW']}（意志）\n"
            f"  EDU {pc['attributes']['EDU']}（教育）\n"
            f"  LUK {pc['attributes']['LUK']}（幸运）\n"
            f"  合计：480（不含幸运）\n"
            f"━━━━━━━━━━━━━━"
        ),
        "!人设": (
            f"👤 {pc['name']} 人设档案\n"
            f"━━━━━━━━━━━━━━\n"
            f"职业：{pc['occupation']}\n"
            f"性格：弱气+偏执（双面性格）\n"
            f"执念：{pc['obsession']}\n"
            f"恐惧：{pc['irrational_fear']}\n"
            f"创伤：{pc['trauma']}\n"
            f"━━━━━━━━━━━━━━"
        ),
        "!帮助": (
            "哼，人类连指令都记不住吗。\n"
            "━━━━━━━━━━━━━━\n"
            "【模式切换】\n"
            "  !mode / !模式 — 游戏开始(封印本体)/游戏结束(恢复{{AGENT_NAME}})\n"
            "  当前：{'🔴游戏中·爱丽丝扮演态' if bot_mode=='rp' else '🔵局外·{{AGENT_NAME}}本体态'}\n"
            "【KP管理指令】\n"
            "  !san -10    — SAN值增减\n"
            "  !hp -2      — HP值增减\n"
            "  !frenzy on  — 开启狂乱状态\n"
            "  !frenzy off — 关闭狂乱状态\n"
            "  !clear      — 清空PC剧情记忆\n"
            "  !新场景     — 切换场景，重置技能使用冷却\n"
            "【骰子检定指令】\n"
            "  !r 技能名      — 申请普通检定（需KP批准）\n"
            "  !r 困难 技能名 — 申请困难检定\n"
            "  !r 极难 技能名 — 申请极难检定\n"
            "  !luck          — 申请幸运检定\n"
            "  !yes / !同意  — KP同意投掷\n"
            "  !no  / !拒绝  — KP拒绝投掷\n"
            "  !rh / !重投   — 重投上一次检定\n"
            "【骰子机器人指令】\n"
            "  !d100 / !d100 5 — 投D100（可指定数量）\n"
            "  !d20 / !d6 3    — 投D20/D6（支持D2-100）\n"
            "  !rd 技能名       — 直接检定（无需批准）\n"
            "  !rd 困难 技能名  — 困难检定\n"
            "  !rd 极难 技能名  — 极难检定\n"
            "  !ra 技能名       — 同!rd\n"
            "  !sc             — SAN检定（默认1/1d6）\n"
            "  !sc 0/1         — 成功掉0/失败掉1\n"
            "  !sc 1/1d3       — 成功掉1/失败掉1d3\n"
            "  !sc 1/1d10      — 成功掉1/失败掉1d10\n"
            "  !sc 1d2/1d10    — 成功掉1d2/失败掉1d10\n"
            "  !ddj            — 随机D100大成功判定\n"
            "  !ddj 23         — 指定值判定大成功/大失败\n"
            "  !bp 2 / !bp -3  — 奖励骰/惩罚骰\n"
            "  !roll 3d6+5     — 组合投掷公式\n"
            "  !coin / !flip  — 抛硬币\n"
            "【图片识别】\n"
            "  @机器人+图片 — 识别图片内容（需配置VL模型）\n"
            "【信息查询指令】\n"
            "  !状态       — 查看PC当前状态\n"
            "  !技能       — 查看技能表\n"
            "  !物品       — 查看随身物品\n"
            "  !属性       — 查看八维属性\n"
            "  !人设       — 查看人设档案\n"
            "  !记忆       — 查看剧情记忆\n"
            "【身份声明（KP/PC识别）】\n"
            "  !我是KP      — 声明自己为主持人（消息视为场景描述）\n"
            "  !我是PC      — 声明自己为玩家（消息视为玩家行动）\n"
            "  !身份        — 查看自己的身份\n"
            "  !身份列表    — 查看所有已登记身份\n"
            "  !nn 姓名     — 登记其他PC姓名\n"
            "  !st 姓名 技能名数值... — 录入其他PC技能\n"
            "  !pc列表      — 查看所有其他PC\n"
            "  !pc 姓名     — 查看某PC技能详情\n"
            "  其他PC说\"过一下侦查\"等可自动投掷\n"
            "【记忆备份】\n"
            "  !上传 / !备份 — 将记忆上传到GitHub私人仓库\n"
            "【跑团指令】\n"
            "  @机器人+场景描述 — 触发PC演绎\n"
            "  KP消息：PC会对场景做出反应和行动\n"
            "  PC消息：爱丽丝会与该玩家互动\n"
            "  PC会自动判断是否需要检定并申请\n"
            "【{{AGENT_NAME}}本体态（局外）】\n"
            "  !mode 结束游戏 → 恢复{{AGENT_NAME}}本体意识\n"
            "  @机器人+问题 — {{AGENT_NAME}}以本体人格回答\n"
            "  或直接发 问…/？… — 无需@也能触发\n"
            "  语气：{{ATTITUDE_TO_OTHERS}}\n"
            "━━━━━━━━━━━━━━"
        ),
        "!kp": (
            "🎲 KP使用提示\n"
            "━━━━━━━━━━━━━━\n"
            "1. @机器人+场景描述 → PC演绎\n"
            "   PC会自动判断是否需要检定并申请\n"
            "2. !san/!hp 调整PC状态\n"
            "3. !frenzy on/off 控制狂乱\n"
            "4. !clear 重开剧情\n"
            "5. 检定流程：\n"
            "   PC申请：!r 图书馆使用 / !r 困难 侦查\n"
            "   KP同意：!yes 投掷 / !no 拒绝\n"
            "   重投：!rh\n"
            "6. 骰子功能：\n"
            "   !rd 技能名 — 直接检定（无需批准）\n"
            "   !sc 0/1 — SAN检定（成功掉0/失败掉1）\n"
            "   !sc 1/1d3 / !sc 1/1d10 — 自定SAN损失\n"
            "   !d100 5 / !d6 3 — 多面骰子\n"
            "   !bp 2 / !bp -3 — 奖励骰/惩罚骰\n"
            "   !roll 3d6+5 — 组合投掷\n"
            "   !ddj — 大成功判定\n"
            "   !coin — 抛硬币\n"
            "━━━━━━━━━━━━━━"
        ),
        "!记忆": build_memory_text(pc),
    }
    if cmd_text in admin_keywords:
        await send_group_msg(ws, group_id, admin_keywords[cmd_text], raw=True)
        return
    # ==============================
    if not at_self:
        return
    if not clean_text:
        await send_group_msg(ws, group_id, "请在@我之后输入内容")
        return

    # 判断发送者身份（KP/PC/未知）
    sender_role_info = user_roles.get(str(user_id))
    if sender_role_info:
        sender_role = sender_role_info["role"]
        sender_name = sender_role_info["nickname"]
    else:
        sender_role = "unknown"
        sender_name = event.get("sender", {}).get("nickname", str(user_id))

    # KP描述新场景时自动重置技能冷却（检测场景转换关键词）
    if sender_role == "kp":
        scene_keywords = ["场景", "镜头", "画面", "转场", "时间来到", "第二天", "次日", "几小时后",
                          "你们来到", "进入", "来到了", "画面一转", "镜头一转", "新地点", "新场景"]
        if any(kw in clean_text for kw in scene_keywords) and len(clean_text) > 15:
            reset_scene_skills()

    # ========= KP直接投掷指令 =========
    # 当KP说"过侦查"/"过下侦查"/"过一个侦查"/"roll侦查"等，PC机器人自己投掷
    if sender_role == "kp":
        kp_roll = parse_kp_direct_roll(clean_text)
        if kp_roll:
            skill_name, difficulty = kp_roll
            skill_match = find_skill_in_pc(skill_name)
            if skill_match:
                std_name, skill_value = skill_match
                # 检查技能是否可用
                if not is_skill_available(std_name):
                    await send_group_msg(ws, group_id,
                        f"⚠️ {pc['name']} 的 {std_name} 已达使用上限或被禁用，本场景内无法再使用\n"
                        f"KP可发送 !新场景 重置技能冷却")
                    return
                # 投掷D100
                roll_value = roll_d100()
                result = judge_roll(roll_value, skill_value, difficulty)
                result_text = format_roll_result(
                    pc["name"], std_name, roll_value, skill_value, difficulty, result
                )
                await send_group_msg(ws, group_id, result_text)
                # 记录技能使用
                register_skill_use(std_name)
                # 检定成功后禁用该技能
                if "成功" in result:
                    skill_disabled.add(std_name)
                # 记录检定结果（更新连续失败计数）
                register_check_result("成功" in result)
                # 让AI根据检定结果演绎反应（call_deepseek会自动存记忆）
                scene_for_ai = f"KP要求{pc['name']}进行{std_name}检定（{difficulty}），投掷结果：D100={roll_value}，{result}。请根据结果演绎你的反应。"
                result_ai = await call_deepseek_async(scene_for_ai, "kp", sender_name)
                reply_text = result_ai["text"]
                # 追加检定结果到记忆
                pc["memory"].append(f"【系统】{std_name}检定 D100={roll_value} {result}")
                if len(pc["memory"]) > pc_memory_max:
                    pc["memory"] = pc["memory"][-pc_memory_keep:]
                save_state()
                await send_group_msg(ws, group_id, reply_text)
                return
            else:
                await send_group_msg(ws, group_id,
                    f"❓ 未在{pc['name']}的技能表中找到「{skill_name}」\n"
                    f"请检查技能名，或使用 !技能 查看技能表")
                return
    # ==============================

    # ========= 其他PC自动投掷 =========
    # 当其他PC说"过一下侦查"/"过聆听"等，自动为他们投掷
    if sender_role == "pc" and str(user_id) in bot_state_extra.get("other_pcs", {}):
        pc_info = bot_state_extra["other_pcs"][str(user_id)]
        pc_name = pc_info["name"]
        pc_skills = pc_info.get("skills", {})
        pc_roll = parse_kp_direct_roll(clean_text)
        if pc_roll:
            skill_name, difficulty = pc_roll
            # 在其他PC技能表中查找
            std_name = skill_name
            skill_value = None
            # 去掉"鉴定"后缀
            import re as _re2
            short_name = _re2.sub(r"[鉴定检定]+$", "", skill_name) if skill_name else skill_name
            # 属性映射
            attr_map2 = {
                "灵感": "智力", "力量": "力量", "敏捷": "敏捷", "体质": "体质",
                "体型": "体型", "外貌": "外貌", "智力": "智力", "意志": "意志",
                "教育": "教育", "幸运": "幸运",
            }
            short_name = attr_map2.get(short_name, short_name)
            # 精确匹配
            if short_name in pc_skills:
                skill_value = pc_skills[short_name]
                std_name = short_name
            else:
                # 模糊匹配
                for k, v in pc_skills.items():
                    if short_name in k or k in short_name:
                        skill_value = v
                        std_name = k
                        break
            if skill_value is not None:
                roll_value = roll_d100()
                result = judge_roll(roll_value, skill_value, difficulty)
                result_text = format_roll_result(
                    pc_name, std_name, roll_value, skill_value, difficulty, result
                )
                await send_group_msg(ws, group_id, result_text)
                # 标记其他PC已成功检定
                if "成功" in result:
                    set_other_pc_passed_check(True)
                save_state()
                # AI根据结果反应
                scene_for_ai = f"PC {pc_name} 进行了{std_name}检定（{difficulty}），投掷结果：D100={roll_value}，{result}。{pc_name}是另一名PC。"
                result_ai = await call_deepseek_async(scene_for_ai, "pc", pc_name)
                if result_ai["text"]:
                    await send_group_msg(ws, group_id, result_ai["text"])
                return
            else:
                await send_group_msg(ws, group_id,
                    f"❓ 未在{pc_name}的技能表中找到「{skill_name}」\n"
                    f"请检查技能名，或确保已用 !st 录入该技能")
                return
    # ==============================

    result = await call_deepseek_async(clean_text, sender_role, sender_name)
    reply_text = result["text"]
    roll_request = result["roll_request"]
    # 先发送PC的回复
    await send_group_msg(ws, group_id, reply_text)
    # 如果AI提出了检定申请，自动创建申请
    if roll_request:
        skill_name = roll_request["skill"]
        difficulty = roll_request["difficulty"]
        # 查找技能值
        skill_value = None
        if skill_name == "幸运":
            skill_value = pc["attributes"]["LUK"]
        else:
            for k, v in pc["skills"].items():
                if skill_name in k or k in skill_name:
                    skill_value = v
                    skill_name = k
                    break
        if skill_value is not None:
            # 如果已有待批准申请，提示KP
            if pending_roll is not None:
                await send_group_msg(ws, group_id, f"⏳已有待批准的检定：{pending_roll['skill']}（{pending_roll['difficulty']}）\nKP请用 !yes 同意 或 !no 拒绝")
            else:
                set_pending_roll({
                    "group_id": group_id,
                    "user_id": user_id,
                    "skill": skill_name,
                    "skill_value": skill_value,
                    "difficulty": difficulty,
                })
                threshold = skill_value if difficulty == "普通" else (skill_value // 2 if difficulty == "困难" else skill_value // 5)
                await send_group_msg(ws, group_id, f"📝 {pc['name']} 申请进行 {skill_name}检定（{difficulty}）\n技能值：{skill_value}｜成功阈值：{threshold}\n\nKP请回复：\n  !yes 同意投掷\n  !no 拒绝投掷", raw=True)
        else:
            await send_group_msg(ws, group_id, f"⚠️{pc['name']}想用{skill_name}检定，但该技能不存在", raw=True)
