import asyncio
import json
import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.handle.abortHandle import handleAbortMessage
from core.handle.helloHandle import checkWakeupWords
from core.handle.reportHandle import enqueue_tool_report
from core.handle.sendAudioHandle import send_stt_message
from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO
from core.utils.ddsd_gate import get_ddsd_mode
from core.utils.dialogue import Message
from core.utils.util import remove_punctuation_and_length
from plugins_func.register import Action, ActionResponse

TAG = __name__


def _fire_utterance_report(conn: "ConnectionHandler", fallback_text: str) -> None:
    """确认本句是对小灵的有效语音后，再将待存原声 WAV 与文本异步上报至 :8002。"""
    pending_wav = getattr(conn, "_pending_utterance_wav", None)
    conn._pending_utterance_wav = None
    report_text = (getattr(conn, "_pending_report_text", None) or fallback_text or "").strip()
    speaker_name = getattr(conn, "_pending_report_speaker", "") or ""
    conn._pending_report_text = None
    conn._pending_report_speaker = ""
    if not report_text:
        return
    try:
        from core.lingshu_proactive import report_utterance_async

        conn._last_asr_reported_text = report_text
        asyncio.create_task(
            report_utterance_async(
                conn.device_id,
                conn.session_id,
                report_text,
                speaker_name,
                pending_wav,
            )
        )
    except Exception:
        pass


def _discard_pending_utterance(conn: "ConnectionHandler") -> None:
    conn._pending_utterance_wav = None
    conn._pending_report_text = None
    conn._pending_report_speaker = ""


async def _flush_unfinished_turn_after(conn: "ConnectionHandler", delay: float = 2.6) -> None:
    """TEN 风格半句兜底定时器：若用户在 delay 秒内未继续开口，则强制按完整发言提交，绝不静默丢弃。"""
    try:
        await asyncio.sleep(delay)
        if getattr(conn, "stop_event", None) is not None and conn.stop_event.is_set():
            return
        if getattr(conn, "client_have_voice", False):
            # 用户此刻正在继续说话，把合并权留给下一次 startToChat
            return
        chunks = list(getattr(conn, "_unfinished_turn_chunks", None) or [])
        conn._unfinished_turn_chunks = []
        conn._unfinished_turn_task = None
        if not chunks:
            return
        merged = "".join(c.strip() for c in chunks if (c or "").strip())
        if not merged:
            return
        saved_spk = getattr(conn, "_unfinished_turn_speaker", "") or ""
        conn._unfinished_turn_speaker = ""
        saved_wav = getattr(conn, "_unfinished_turn_wav", None)
        conn._unfinished_turn_wav = None
        if saved_wav and not getattr(conn, "_pending_utterance_wav", None):
            conn._pending_utterance_wav = saved_wav

        payload = (
            json.dumps({"speaker": saved_spk, "content": merged}, ensure_ascii=False)
            if saved_spk
            else merged
        )
        conn.logger.bind(tag=TAG).info(
            f"[Turn-FLUSH] 等待 {delay:.1f}s 无续说，自动兜底提交回复 | text={merged!r}"
        )
        from core.handle.receiveAudioHandle import startToChat

        await startToChat(conn, payload, _from_flush=True)
    except asyncio.CancelledError:
        return
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"[Turn-FLUSH] 兜底提交异常: {e}")


async def handle_user_intent(conn: "ConnectionHandler", text: str) -> bool:
    """统一无关键词语义意图路由：先查精确退出字面表 & 唤醒词，其余全交由 intent_llm 语义决策。"""
    raw_speaker = None
    try:
        if text.strip().startswith("{") and text.strip().endswith("}"):
            parsed_data = json.loads(text)
            if isinstance(parsed_data, dict) and "content" in parsed_data:
                text = parsed_data["content"]
                raw_speaker = parsed_data.get("speaker")
                conn.current_speaker = raw_speaker
    except (json.JSONDecodeError, TypeError):
        pass

    _, filtered_text = remove_punctuation_and_length(text)
    if await check_direct_exit(conn, filtered_text):
        _fire_utterance_report(conn, text)
        return True

    if await checkWakeupWords(conn, filtered_text):
        _discard_pending_utterance(conn)
        return True

    if conn.intent_type == "function_call":
        _fire_utterance_report(conn, text)
        return False

    intent_result = await analyze_intent_with_llm(conn, text)
    if not intent_result:
        _fire_utterance_report(conn, text)
        return False

    return await process_intent_result(conn, intent_result, text)


async def check_direct_exit(conn: "ConnectionHandler", text: str) -> bool:
    """检查配置里的精确退出词（其余语义告别/闭嘴由 intent_llm 统一调度 handle_exit_intent）。"""
    _, cleaned = remove_punctuation_and_length(text)
    for cmd in getattr(conn, "cmd_exit", []) or []:
        if cleaned == cmd:
            conn.logger.bind(tag=TAG).info(f"识别到配置退出命令: {cleaned}")
            await send_stt_message(conn, text)
            await conn.close()
            return True
    return False


async def analyze_intent_with_llm(conn: "ConnectionHandler", text: str):
    """使用纯语义意图模型分析指向性语音 (DDSD) + 工具意图。"""
    if not hasattr(conn, "intent") or not conn.intent or not getattr(conn.intent, "llm", None):
        conn.logger.bind(tag=TAG).debug("意图识别服务或LLM尚未就绪，跳过本次意图前置路由")
        return None
    try:
        return await conn.intent.detect_intent(conn, conn.dialogue.dialogue, text)
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"意图识别失败: {str(e)}")
        return None


async def process_intent_result(
    conn: "ConnectionHandler", intent_result: str, original_text: str
) -> bool:
    """处理语义意图结果：支持 DDSD 旁白静默拒识/连续退待命，以及全工具调度。"""
    try:
        intent_data = json.loads(intent_result)
    except json.JSONDecodeError as e:
        conn.logger.bind(tag=TAG).error(f"处理意图结果时出错: {e}")
        _fire_utterance_report(conn, original_text)
        return False

    if "function_call" not in intent_data:
        _fire_utterance_report(conn, original_text)
        return False

    fc = intent_data["function_call"]
    function_name = fc.get("name", "")
    function_args = fc.get("arguments", {}) or {}
    if isinstance(function_args, str):
        try:
            function_args = json.loads(function_args) if function_args.strip() else {}
        except Exception:
            function_args = {}

    ddsd_mode = get_ddsd_mode(conn)
    rms_val = int(getattr(conn, "_last_utterance_rms", 0) or 0)
    spk = getattr(conn, "current_speaker", None) or "未知说话人"

    # 1. DDSD 静默拦截：旁白/电视/无关人声 -> 不出声、不写历史、推 SSE 到智控台
    if function_name == "ignore_side_talk":
        reason = str(function_args.get("reason") or "旁白/非指向性语音")
        streak = int(getattr(conn, "_ddsd_ignore_streak", 0)) + 1
        conn._ddsd_ignore_streak = streak
        sleep_limit = 2 if ddsd_mode == "strict" else 5
        decision = "IGNORE"
        if streak >= sleep_limit:
            conn._ddsd_ignore_streak = 0
            decision = "SLEEP"
            reason = f"{reason}+连续{streak}次旁白自动回待命"

        conn.logger.bind(tag=TAG).info(
            f"[DDSD-{decision}] layer=intent_llm mode={ddsd_mode} rms={rms_val} spk={spk} "
            f"reason={reason} | text={original_text!r}"
        )
        try:
            from core.lingshu_proactive import report_ddsd_event_async

            asyncio.create_task(
                report_ddsd_event_async(
                    text=original_text,
                    decision=decision,
                    reason=reason,
                    layer="intent_llm",
                    mode=ddsd_mode,
                    speaker_name=spk,
                    rms=rms_val,
                )
            )
        except Exception:
            pass
        _discard_pending_utterance(conn)
        if decision == "SLEEP":
            conn.close_after_chat = True
            await conn.close()
        return True

    # 2. DDSD 接打电话/离场 -> 静默退回待命态
    if function_name == "sleep_standby":
        reason = str(function_args.get("reason") or "接打电话或离开")
        conn._ddsd_ignore_streak = 0
        conn.logger.bind(tag=TAG).info(
            f"[DDSD-SLEEP] layer=intent_llm mode={ddsd_mode} rms={rms_val} spk={spk} "
            f"reason={reason} | text={original_text!r}"
        )
        try:
            from core.lingshu_proactive import report_ddsd_event_async

            asyncio.create_task(
                report_ddsd_event_async(
                    text=original_text,
                    decision="SLEEP",
                    reason=reason,
                    layer="intent_llm",
                    mode=ddsd_mode,
                    speaker_name=spk,
                    rms=rms_val,
                )
            )
        except Exception:
            pass
        _discard_pending_utterance(conn)
        conn.close_after_chat = True
        await conn.close()
        return True

    # 2.5 TEN 风格半句暂存（wait_continue）：语义明显未说完且尚未拼接时，缓存等待 2.6s 拼接下句；超时自动兜底回复
    if function_name == "wait_continue" and not getattr(conn, "_force_finalize_turn", False):
        reason = str(function_args.get("reason") or "话未说完，等待续说")
        conn._ddsd_ignore_streak = 0
        chunks = list(getattr(conn, "_unfinished_turn_chunks", None) or [])
        chunks.append(original_text)
        conn._unfinished_turn_chunks = chunks
        conn._unfinished_turn_speaker = getattr(conn, "_pending_report_speaker", "") or ""
        conn._unfinished_turn_wav = getattr(conn, "_pending_utterance_wav", None)
        conn._pending_utterance_wav = None
        old_task = getattr(conn, "_unfinished_turn_task", None)
        if old_task is not None and not old_task.done():
            old_task.cancel()
        conn._unfinished_turn_task = asyncio.create_task(
            _flush_unfinished_turn_after(conn, delay=2.6)
        )
        conn.logger.bind(tag=TAG).info(
            f"[Turn-WAIT] 检测到未说完半句，暂存等待 2.6s 拼接 | reason={reason} | text={original_text!r}"
        )
        return True

    # 确认为指向小灵的语音 -> 清零连续旁白计数并落盘录音
    conn._ddsd_ignore_streak = 0
    _fire_utterance_report(conn, original_text)

    if function_name == "continue_chat":
        return False

    # 即将执行工具/上下文回复前，若小灵仍在播报旧话，此时再干净打断（LiveKit 验证后打断）
    if conn.client_is_speaking and conn.client_listen_mode != "manual":
        await handleAbortMessage(conn)

    # 确认要执行工具/上下文回复后再分配新轮次 ID，避免旁白/半句静默放行时误覆盖正在播放的 sentence_id
    conn.sentence_id = str(uuid.uuid4().hex)

    if function_name == "result_for_context":
        await send_stt_message(conn, original_text)
        conn.client_abort = False
        my_sentence_id = conn.sentence_id

        def process_context_result():
            if conn.client_abort or conn.sentence_id != my_sentence_id:
                return
            conn.dialogue.put(Message(role="user", content=original_text))
            from core.utils.current_time import get_current_time_info
            from core.utils.cache.manager import cache_manager, CacheType

            current_time, today_date, today_weekday, lunar_date = get_current_time_info()
            local_address = ""
            cached_weather = ""
            client_ip = getattr(conn, "client_ip", "") or ""
            if client_ip:
                local_address = cache_manager.get(CacheType.LOCATION, client_ip) or ""
            if not local_address:
                local_address = (
                    conn.config.get("plugins", {}).get("get_weather", {}).get("default_location")
                    or "北京"
                )
            cached_weather = cache_manager.get(CacheType.WEATHER, local_address) or ""

            weather_line = f"\n当地天气摘要：{cached_weather}" if cached_weather else ""
            context_prompt = (
                f"当前时间：{current_time}\n"
                f"今天日期：{today_date} ({today_weekday})\n"
                f"今天农历：{lunar_date}\n"
                f"当前所在城市：{local_address}{weather_line}\n"
                f"请用你自然口语的风格直接简短回答用户问题：{original_text}"
            )
            try:
                response = asyncio.run_coroutine_threadsafe(
                    conn.intent.replyResult(context_prompt, original_text, conn=conn),
                    conn.loop,
                ).result()
            except Exception as e:
                conn.logger.bind(tag=TAG).error(f"LLM生成回复失败: {e}")
                response = None
            if response and not conn.client_abort and conn.sentence_id == my_sentence_id:
                speak_txt(conn, response, sentence_id=my_sentence_id)

        conn.executor.submit(process_context_result)
        return True

    # 3. 要求闭嘴/安静 (handle_exit_intent 且 say_goodbye 为空) -> 静默挂断回待命
    if function_name == "handle_exit_intent" and not str(function_args.get("say_goodbye", "")).strip():
        conn.logger.bind(tag=TAG).info(f"语义识别静默退出指令: {original_text!r}")
        await send_stt_message(conn, original_text)
        from core.utils.textUtils import send_emotion as _send_exit_emotion
        await _send_exit_emotion(conn, "sleepy", force=True)
        conn.close_after_chat = True
        await conn.close()
        return True

    # 4. 统一工具执行通道
    args_json = json.dumps(function_args, ensure_ascii=False)
    function_call_data = {
        "name": function_name,
        "id": str(uuid.uuid4().hex),
        "arguments": args_json,
    }
    await send_stt_message(conn, original_text)
    conn.client_abort = False
    my_sentence_id = conn.sentence_id
    enqueue_tool_report(conn, function_name, function_args)

    # 工具执行前立刻切对应场景表情（搜资料/查天气/查新闻->好奇搜索，吃药提醒->关心吃药，点歌->思考搜歌）
    from core.utils.textUtils import send_emotion as _send_tool_emotion
    _pre_tool_emo = {
        "web_search": "searching",
        "get_weather": "searching",
        "get_news_from_chinanews": "searching",
        "lingshu_search_tcm_knowledge": "thinking",
        "lingshu_get_vitals_and_safety": "searching",
        "lingshu_manage_reminders": "medicine",
        "play_music": "thinking",
        "lingshu_remember_health_note": "loving",
        "lingshu_switch_voice": "winking",
        "lingshu_set_ddsd_mode": "cool",
    }.get(function_name)
    if _pre_tool_emo:
        await _send_tool_emotion(conn, _pre_tool_emo, force=True)

    def process_function_call():
        if conn.client_abort or conn.sentence_id != my_sentence_id:
            return
        conn.dialogue.put(Message(role="user", content=original_text))
        tool_call_timeout = int(conn.config.get("tool_call_timeout", 30))
        try:
            result = asyncio.run_coroutine_threadsafe(
                conn.func_handler.handle_llm_function_call(conn, function_call_data),
                conn.loop,
            ).result(timeout=tool_call_timeout)
        except Exception as e:
            conn.logger.bind(tag=TAG).error(f"工具调用失败: {e}")
            result = ActionResponse(
                action=Action.ERROR,
                result="工具调用超时，请一会再试下哈",
                response="工具调用超时，请一会再试下哈",
            )

        if not result or conn.client_abort or conn.sentence_id != my_sentence_id:
            return

        enqueue_tool_report(
            conn,
            function_name,
            function_args,
            str(result.result) if result.result else None,
            report_tool_call=False,
        )
        if result.action == Action.RESPONSE:
            if result.response:
                speak_txt(conn, result.response, sentence_id=my_sentence_id)
        elif result.action == Action.REQLLM:
            text = result.result
            conn.dialogue.put(Message(role="tool", content=text))
            try:
                llm_result = asyncio.run_coroutine_threadsafe(
                    conn.intent.replyResult(text, original_text, conn=conn),
                    conn.loop,
                ).result()
            except Exception as e:
                conn.logger.bind(tag=TAG).error(f"LLM生成回复失败: {e}")
                llm_result = text
            if not conn.client_abort and conn.sentence_id == my_sentence_id:
                speak_txt(conn, llm_result or text, sentence_id=my_sentence_id)
        elif result.action in (Action.NOTFOUND, Action.ERROR):
            txt = result.response if result.response else result.result
            if txt:
                speak_txt(conn, txt, sentence_id=my_sentence_id)
        elif function_name == "play_music":
            if result.response:
                conn.dialogue.put(Message(role="assistant", content=result.response))
                _report_assistant_reply(conn, result.response)
        else:
            txt = result.response if result.response is not None else result.result
            if txt:
                speak_txt(conn, txt, sentence_id=my_sentence_id)

    conn.executor.submit(process_function_call)
    return True


def _report_assistant_reply(conn: "ConnectionHandler", text: str) -> None:
    if not text or not getattr(conn, "loop", None):
        return
    try:
        from core.lingshu_proactive import report_chat_event_async

        asyncio.run_coroutine_threadsafe(
            report_chat_event_async("assistant", text, "灵枢智护", getattr(conn, "device_id", "") or ""),
            conn.loop,
        )
    except Exception:
        pass


def speak_txt(conn: "ConnectionHandler", text: str, sentence_id: str | None = None):
    target_sid = sentence_id or conn.sentence_id
    if conn.client_abort or (target_sid and target_sid != conn.sentence_id):
        return
    # 工具回复通过 speak_txt 播报时也同步语义情绪表情（播放音乐时保留 music 律动表情）
    if not getattr(conn, "is_playing_music", False) and getattr(conn, "loop", None):
        try:
            from core.utils.textUtils import get_emotion
            asyncio.run_coroutine_threadsafe(get_emotion(conn, text), conn.loop)
        except Exception:
            pass
    conn.tts.store_tts_text(target_sid, text)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=target_sid,
            sentence_type=SentenceType.FIRST,
            content_type=ContentType.ACTION,
        )
    )
    conn.tts.tts_one_sentence(conn, ContentType.TEXT, content_detail=text, sentence_id=target_sid)
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=target_sid,
            sentence_type=SentenceType.LAST,
            content_type=ContentType.ACTION,
        )
    )
    conn.dialogue.put(Message(role="assistant", content=text))
    _report_assistant_reply(conn, text)
