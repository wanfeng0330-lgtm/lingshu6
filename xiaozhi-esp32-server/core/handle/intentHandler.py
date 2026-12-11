import json
import re
import uuid
import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils.dialogue import Message
from core.providers.tts.dto.dto import ContentType
from core.handle.helloHandle import checkWakeupWords
from plugins_func.register import Action, ActionResponse
from core.handle.sendAudioHandle import send_stt_message
from core.handle.reportHandle import enqueue_tool_report
from core.utils.util import remove_punctuation_and_length
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType

TAG = __name__


async def handle_user_intent(conn: "ConnectionHandler", text):
    # 预处理输入文本，处理可能的JSON格式
    try:
        if text.strip().startswith("{") and text.strip().endswith("}"):
            parsed_data = json.loads(text)
            if isinstance(parsed_data, dict) and "content" in parsed_data:
                text = parsed_data["content"]  # 提取content用于意图分析
                conn.current_speaker = parsed_data.get("speaker")  # 保留说话人信息
    except (json.JSONDecodeError, TypeError):
        pass

    # 检查是否有明确的退出命令
    _, filtered_text = remove_punctuation_and_length(text)
    if await check_direct_exit(conn, filtered_text):
        return True

    # 检查是否是唤醒词
    if await checkWakeupWords(conn, filtered_text):
        return True

    # 确定性语音开关：智能防插嘴 / 旁白拒识 (off / standard / strict / query)
    if await check_direct_ddsd_command(conn, text):
        return True

    # 确定性本地点歌直通通道：彻底避免小模型嘴上说“给你放歌”却漏调 play_music 工具！
    if await check_direct_music_command(conn, text):
        return True

    if conn.intent_type == "function_call":
        # 使用支持function calling的聊天方法,不再进行意图分析
        return False

    # 使用LLM进行意图分析
    intent_result = await analyze_intent_with_llm(conn, text)
    if not intent_result:
        return False

    # 会话开始时生成sentence_id
    conn.sentence_id = str(uuid.uuid4().hex)
    # 处理各种意图
    return await process_intent_result(conn, intent_result, text)


_EXIT_SILENT_WORDS = (
    "闭嘴", "关机", "安静", "静音", "别说话", "别说了", "别出声", "退下", "休眠", "不要说话", "闭上嘴", "滚蛋",
)
_EXIT_GOODBYE_WORDS = ("再见", "拜拜", "不聊了", "先这样", "结束对话", "歇着吧", "待命吧", "好了退下")
_EXIT_NEGATIONS = ("为什么", "怎么", "根本没", "没有", "吗", "么", "没关", "不会", "能不能", "别关")


def match_direct_exit_intent(raw_text: str) -> str | None:
    """识别明确的退出/闭嘴/关机指令：返回 'silent' | 'goodbye' | None。"""
    s = re.sub(r"[\s.,，。！？!?~～、;；:：]+", "", raw_text or "")
    if not s or len(s) > 14 or any(neg in s for neg in _EXIT_NEGATIONS):
        return None
    if any(w in s for w in _EXIT_SILENT_WORDS):
        return "silent"
    if any(w in s for w in _EXIT_GOODBYE_WORDS):
        return "goodbye"
    return None


async def check_direct_exit(conn: "ConnectionHandler", text):
    """检查是否有明确的退出/闭嘴/关机命令（确定性直通挂断，杜绝嘴上答应却不退出）"""
    _, cleaned = remove_punctuation_and_length(text)
    cmd_exit = conn.cmd_exit
    for cmd in cmd_exit:
        if cleaned == cmd:
            conn.logger.bind(tag=TAG).info(f"识别到明确的退出命令: {cleaned}")
            await send_stt_message(conn, text)
            await conn.close()
            return True

    exit_mode = match_direct_exit_intent(text)
    if not exit_mode:
        return False

    conn.logger.bind(tag=TAG).info(f"命中确定性退出直通通道 ({exit_mode}): {text}")
    await send_stt_message(conn, text)
    if exit_mode == "silent" or not getattr(conn, "tts", None) or not hasattr(conn.tts, "tts_text_queue"):
        await conn.close()
        return True

    conn.client_abort = False
    conn.sentence_id = str(uuid.uuid4().hex)
    conn.close_after_chat = True
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(sentence_id=conn.sentence_id, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION)
    )
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=conn.sentence_id,
            sentence_type=SentenceType.MIDDLE,
            content_type=ContentType.TEXT,
            content_detail="好嘞，有事随时叫我。",
        )
    )
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(sentence_id=conn.sentence_id, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION)
    )
    return True



_MUSIC_BLOCK_WORDS = ("吗", "么", "啥", "什么", "怎么", "为什么", "几首", "有哪些", "有没有", "是谁", "好听", "别放", "不要放", "停")


def _match_music_clause(raw_clause: str) -> str | None:
    s = (raw_clause or "").strip()
    if not s or len(s) > 26:
        return None
    # 去掉开头的口语发语词与标点
    s = re.sub(r"^(?:呃+|嗯+|哎呀|哎|喂|那个|然后|对了|小灵小灵|小灵|小智|你好)[，,、\s]*", "", s)
    s = re.sub(r"[，,。！？!?~～\s]+$", "", s).strip()
    if not s or any(w in s for w in _MUSIC_BLOCK_WORDS):
        return None

    # 切歌 / 换歌 / 随机放歌 / 续播（支持“接着放”“继续放”“再来一首”“下一首”“放一首歌随便”等）
    if s in ("下一首", "下首", "换一首", "换首歌", "再来一首", "再放一首", "切歌", "切一首", "接着放", "继续放"):
        return "random"
    if re.fullmatch(
        r"(?:你|请|帮我|给我|麻烦|再|重新)?(?:再|给我|帮我)?(?:随便|随机)?(?:接着|继续|再)?(?:放|播放|来|唱|听|换|切)(?:一?首|个|点)?(?:歌|歌曲|音乐|曲子|下一首|下首|一首)?(?:随便|随机|给我听|听听|听一下|听一听|吧|呗|呀|啊|哦|哈)*",
        s,
    ) and any(k in s for k in ("接着", "继续", "再来", "再放", "再播", "再听", "再唱", "歌", "音乐", "曲", "一首", "下首")):
        return "random"
    if re.search(
        r"(?:随便|随机)?(?:接着|继续|再)?(?:放|播放|来|唱|换|切)(?:一首|首歌|首音乐|首歌随便|一首歌随便|一首歌)$",
        s,
    ):
        return "random"

    # 指定歌手或歌名：如“放一首林俊杰的歌”、“播放周杰伦的稻香”、“接着放周杰伦”、“下一首放稻香”
    m = re.match(
        r"^(?:你|请|我想|我要|帮我|给我|麻烦|再|重新){0,3}(?:随便|随机)?(?:接着|继续|再|下一首|下首)?(?:放|播放|来|唱|听|点歌|点一首|点首)(?:一?首|个)?(.+?)(?:给我听|听听|听一下|吧|呗|呀|啊|好不好|行不行)?$",
        s,
    )
    if not m:
        return None
    target = m.group(1).strip()
    target = re.sub(r"^(?:一?首|个|点|一下)", "", target).strip()
    target = re.sub(r"(?:的歌|的歌曲|歌曲|音乐|曲子|歌)$", "", target).strip()
    if not target or target in ("随便", "随机", "一首", "下一首", "下首"):
        return "random"
    # 防止类似“听你说说话”、“放桌子上”被误匹配：只有明确含歌/音乐/续放字样，或者目标命中曲库文件才放行
    has_music_word = any(k in s for k in ("歌", "音乐", "曲", "播放", "切歌", "换一首", "下一首", "下首", "接着放", "继续放", "再放"))
    return target if has_music_word else f"__CHECK_LIB__:{target}"


_DDSD_KEYWORDS = ("防插嘴", "旁白拒识", "旁白过滤", "拒识模式", "智能防插嘴", "智能拒识", "别乱插嘴", "不乱插嘴")
_DDSD_NON_CMD_WORDS = ("什么是", "什么意思", "原理", "怎么实现", "怎么做的", "为什么")


def match_direct_ddsd_command(raw_text: str) -> str | None:
    """识别语音控制“智能防插嘴 / 旁白拒识”开关指令：返回 'standard'|'strict'|'off'|'query'|None。"""
    s = re.sub(r"[\s.,，。！？!?~～、;；:：]+", "", raw_text or "")
    if not s or len(s) > 24:
        return None
    if not any(k in s for k in _DDSD_KEYWORDS):
        return None
    if any(w in s for w in _DDSD_NON_CMD_WORDS):
        return None
    if any(q in s for q in ("开了吗", "开着吗", "打开了吗", "开启了吗", "关了吗", "关闭了吗", "什么模式", "什么状态", "状态", "是不是开着")):
        return "query"
    if "严格" in s:
        return "strict"
    if any(w in s for w in ("关闭", "关掉", "关了", "关一下", "关上", "取消", "停用", "不用", "关防插嘴", "关旁白")) or s.startswith("关"):
        return "off"
    if any(w in s for w in ("打开", "开启", "启用", "开一下", "标准", "恢复", "正常", "调成标准", "调回标准")) or s.startswith("开"):
        return "standard"
    if "别乱插嘴" in s or "不乱插嘴" in s:
        return "standard"
    return None


async def apply_ddsd_mode_change(conn: "ConnectionHandler | None", target_mode: str) -> dict:
    """原地热更新 ws_server + 当前连接 + Edge Hub 的防插嘴模式（off/standard/strict）。"""
    import os
    import httpx

    if target_mode not in ("off", "standard", "strict"):
        target_mode = "standard"

    if conn is not None and isinstance(getattr(conn, "config", None), dict):
        conn.config.setdefault("ddsd", {})["mode"] = target_mode
        if target_mode == "off":
            conn._ddsd_ignore_streak = 0
    try:
        from core.lingshu_proactive import device_registry

        ws_srv = getattr(device_registry, "ws_server", None)
        if ws_srv is not None and isinstance(getattr(ws_srv, "config", None), dict):
            ws_srv.config.setdefault("ddsd", {})["mode"] = target_mode
    except Exception:
        pass

    edge_url = os.getenv("LINGSHU_EDGE_HUB_URL", "http://127.0.0.1:8002").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
            resp = await client.post(
                f"{edge_url}/api/console/settings",
                json={"ddsd_mode": target_mode, "skip_push": True},
            )
            resp.raise_for_status()
            return {"ok": True, "mode": target_mode}
    except Exception as exc:
        return {"ok": False, "mode": target_mode, "error": str(exc)}


async def check_direct_ddsd_command(conn: "ConnectionHandler", text: str) -> bool:
    """语音直接开关或查询智能防插嘴/旁白拒识模式。"""
    action = match_direct_ddsd_command(text)
    if not action:
        return False

    from core.utils.ddsd_gate import get_ddsd_mode

    mode_cn = {"off": "关闭", "standard": "标准", "strict": "严格防电视"}
    if action == "query":
        cur = get_ddsd_mode(conn)
        reply = (
            f"当前智能防插嘴是{mode_cn.get(cur, cur)}模式。"
            + ("打开后电视声和旁边人聊天我都会忍住不乱插话，想改随时跟我说就行。" if cur == "off" else "旁边闲聊或电视广告我都会自动过滤，您要切换标准、严格或者关掉直接喊我一声就行。")
        )
    else:
        await apply_ddsd_mode_change(conn, action)
        if action == "off":
            reply = "得嘞，已把智能防插嘴关掉，之后客厅里有动静我都会正常搭腔。"
        elif action == "strict":
            reply = "好嘞，已切到严格防插嘴模式！待会儿电视响或旁人聊天我都会牢牢忍住，只接您的话茬儿。"
        else:
            reply = "得嘞，智能防插嘴已打开为标准模式，您跟别人唠嗑或电视出声时我绝不乱插嘴。"

    conn.logger.bind(tag=TAG).info(f"命中语音防插嘴控制直通通道: '{text}' -> {action}")
    await send_stt_message(conn, text)
    conn.client_abort = False
    conn.sentence_id = str(uuid.uuid4().hex)
    conn.dialogue.put(Message(role="user", content=text))
    conn.dialogue.put(Message(role="assistant", content=reply))
    if getattr(conn, "tts", None) and hasattr(conn.tts, "tts_text_queue"):
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(sentence_id=conn.sentence_id, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION)
        )
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=conn.sentence_id,
                sentence_type=SentenceType.MIDDLE,
                content_type=ContentType.TEXT,
                content_detail=reply,
            )
        )
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(sentence_id=conn.sentence_id, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION)
        )
    return True


def _extract_direct_music_query(raw_text: str) -> str | None:
    """支持整句或句尾分句（如“被打尾了是吗？放一首歌随便。”）明确点歌直通触发，避免误拦截日常聊天。"""
    full = (raw_text or "").strip()
    if not full:
        return None
    res = _match_music_clause(full)
    if res:
        return res
    clauses = [c.strip() for c in re.split(r"[，,。！？!?；;]+", full) if c.strip()]
    if len(clauses) >= 2:
        for tail in (clauses[-1], clauses[-2] + clauses[-1]):
            res = _match_music_clause(tail)
            if res:
                return res
    return None


async def check_direct_music_command(conn: "ConnectionHandler", text: str) -> bool:
    """当用户明确要求放歌/按歌手点歌且曲库存在对应曲目时，直接触发 play_music 保证 100% 出声。"""
    query = _extract_direct_music_query(text)
    if not query:
        return False

    try:
        from plugins_func.functions.play_music import (
            initialize_music_handler,
            _find_best_match,
            play_music,
        )

        cache = initialize_music_handler(conn)
        music_files = cache.get("music_files", [])
        if not music_files:
            return False

        if query.startswith("__CHECK_LIB__:"):
            candidate = query.split(":", 1)[1]
            if not _find_best_match(candidate, music_files):
                return False
            query = candidate
        elif query != "random" and not _find_best_match(query, music_files):
            # 曲库里确实没有这首/这位歌手，交给大模型按曲库列表礼貌答复
            return False

        conn.logger.bind(tag=TAG).info(f"命中本地点歌直通通道: '{text}' -> song_name='{query}'")
        await send_stt_message(conn, text)
        conn.client_abort = False
        conn.sentence_id = str(uuid.uuid4().hex)
        conn.dialogue.put(Message(role="user", content=text))
        res = await play_music(conn, song_name=query, _direct_wrap=True)
        if res and res.response:
            conn.dialogue.put(Message(role="assistant", content=res.response))
        return True
    except Exception as exc:
        conn.logger.bind(tag=TAG).warning(f"本地点歌直通通道异常，回退大模型处理: {exc}")
        return False


async def analyze_intent_with_llm(conn: "ConnectionHandler", text):
    """使用LLM分析用户意图"""
    if not hasattr(conn, "intent") or not conn.intent:
        conn.logger.bind(tag=TAG).warning("意图识别服务未初始化")
        return None

    # 对话历史记录
    dialogue = conn.dialogue
    try:
        intent_result = await conn.intent.detect_intent(conn, dialogue.dialogue, text)
        return intent_result
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"意图识别失败: {str(e)}")

    return None


async def process_intent_result(
    conn: "ConnectionHandler", intent_result, original_text
):
    """处理意图识别结果"""
    try:
        # 尝试将结果解析为JSON
        intent_data = json.loads(intent_result)

        # 检查是否有function_call
        if "function_call" in intent_data:
            # 直接从意图识别获取了function_call
            conn.logger.bind(tag=TAG).debug(
                f"检测到function_call格式的意图结果: {intent_data['function_call']['name']}"
            )
            function_name = intent_data["function_call"]["name"]
            if function_name == "continue_chat":
                return False


            if function_name == "result_for_context":
                await send_stt_message(conn, original_text)
                conn.client_abort = False

                def process_context_result():
                    conn.dialogue.put(Message(role="user", content=original_text))

                    from core.utils.current_time import get_current_time_info

                    current_time, today_date, today_weekday, lunar_date = (
                        get_current_time_info()
                    )

                    # 构建带上下文的基础提示
                    context_prompt = f"""当前时间：{current_time}
                                        今天日期：{today_date} ({today_weekday})
                                        今天农历：{lunar_date}

                                        请根据以上信息回答用户的问题：{original_text}"""

                    # 使用异步调用避免阻塞事件循环，影响其他设备的音频播放
                    try:
                        response = asyncio.run_coroutine_threadsafe(
                            conn.intent.replyResult(context_prompt, original_text),
                            conn.loop,
                        ).result()
                    except Exception as e:
                        conn.logger.bind(tag=TAG).error(f"LLM生成回复失败: {e}")
                        response = None
                    if response:
                        speak_txt(conn, response)

                conn.executor.submit(process_context_result)
                return True

            function_args = {}
            if "arguments" in intent_data["function_call"]:
                function_args = intent_data["function_call"]["arguments"]
                if function_args is None:
                    function_args = {}
            # 确保参数是字符串格式的JSON
            if isinstance(function_args, dict):
                function_args = json.dumps(function_args)

            function_call_data = {
                "name": function_name,
                "id": str(uuid.uuid4().hex),
                "arguments": function_args,
            }

            await send_stt_message(conn, original_text)
            conn.client_abort = False

            # 准备工具调用参数
            tool_input = {}
            if function_args:
                if isinstance(function_args, str):
                    tool_input = json.loads(function_args) if function_args else {}
                elif isinstance(function_args, dict):
                    tool_input = function_args

            # 上报工具调用
            enqueue_tool_report(conn, function_name, tool_input)

            # 使用executor执行函数调用和结果处理
            def process_function_call():
                conn.dialogue.put(Message(role="user", content=original_text))
                
                # 工具调用超时时间
                tool_call_timeout = int(conn.config.get("tool_call_timeout", 30))
                # 使用统一工具处理器处理所有工具调用
                try:
                    result = asyncio.run_coroutine_threadsafe(
                        conn.func_handler.handle_llm_function_call(
                            conn, function_call_data
                        ),
                        conn.loop,
                    ).result(timeout=tool_call_timeout)
                except Exception as e:
                    conn.logger.bind(tag=TAG).error(f"工具调用失败: {e}")
                    result = ActionResponse(
                        action=Action.ERROR, result="工具调用超时，请一会再试下哈", response="工具调用超时，请一会再试下哈"
                    )

                # 上报工具调用结果
                if result:
                    enqueue_tool_report(conn, function_name, tool_input, str(result.result) if result.result else None, report_tool_call=False)

                    if result.action == Action.RESPONSE:  # 直接回复前端
                        text = result.response
                        if text is not None:
                            speak_txt(conn, text)
                    elif result.action == Action.REQLLM:  # 调用函数后再请求llm生成回复
                        text = result.result
                        conn.dialogue.put(Message(role="tool", content=text))
                        # 使用异步调用避免阻塞事件循环，影响其他设备的音频播放
                        try:
                            llm_result = asyncio.run_coroutine_threadsafe(
                                conn.intent.replyResult(text, original_text),
                                conn.loop,
                            ).result()
                        except Exception as e:
                            conn.logger.bind(tag=TAG).error(f"LLM生成回复失败: {e}")
                            llm_result = text
                        if llm_result is None:
                            llm_result = text
                        speak_txt(conn, llm_result)
                    elif (
                        result.action == Action.NOTFOUND
                        or result.action == Action.ERROR
                    ):
                        text = result.response if result.response else result.result
                        if text is not None:
                            speak_txt(conn, text)
                    elif function_name != "play_music":
                        # For backward compatibility with original code
                        # 获取当前最新的文本索引
                        text = result.response
                        if text is None:
                            text = result.result
                        if text is not None:
                            speak_txt(conn, text)

            # 将函数执行放在线程池中
            conn.executor.submit(process_function_call)
            return True
        return False

    except json.JSONDecodeError as e:
        conn.logger.bind(tag=TAG).error(f"处理意图结果时出错: {e}")
        return False



def speak_txt(conn: "ConnectionHandler", text):
    # 记录文本到 sentence_id 映射
    conn.tts.store_tts_text(conn.sentence_id, text)

    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=conn.sentence_id,
            sentence_type=SentenceType.FIRST,
            content_type=ContentType.ACTION,
        )
    )
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=text)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=conn.sentence_id,
            sentence_type=SentenceType.LAST,
            content_type=ContentType.ACTION,
        )
    )
    conn.dialogue.put(Message(role="assistant", content=text))
