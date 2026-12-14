import re
import time
import json
import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils.util import audio_to_data
from core.handle.abortHandle import handleAbortMessage
from core.handle.helloHandle import checkWakeupWords
from core.handle.intentHandler import handle_user_intent
from core.utils.output_counter import check_device_output_limit
from core.handle.sendAudioHandle import send_stt_message, SentenceType

TAG = __name__


async def handleAudioMessage(conn: "ConnectionHandler", pcm_frame):
    # 当前片段是否有人说话
    have_voice = conn.vad.is_vad(conn, pcm_frame)
    # 如果设备刚刚被唤醒，短暂忽略VAD检测
    if hasattr(conn, "just_woken_up") and conn.just_woken_up:
        have_voice = False
        # 设置一个短暂延迟后恢复VAD检测
        if not hasattr(conn, "vad_resume_task") or conn.vad_resume_task.done():
            conn.vad_resume_task = asyncio.create_task(resume_vad_detection(conn))
        return
    # 借鉴 LiveKit min_interruption_duration：播报期需持续有效人声 >= 360ms 且单帧能量达标才触发服务端打断，
    # 兼容硬件设备端 AEC（client_listen_mode == "realtime"）与服务端 AEC（client_aec == True），避免远场轻响误掐断。
    # 放歌期间禁用纯 VAD 打断，严格等待 ASR 确认“小灵小灵”后再打断。
    barge_in_capable = bool(conn.client_aec or conn.client_listen_mode == "realtime")
    if (
        conn.client_is_speaking
        and conn.client_listen_mode != "manual"
        and barge_in_capable
        and not is_music_playing(conn)
    ):
        frame_voiced = False
        if have_voice:
            from core.utils.ddsd_gate import compute_pcm_rms

            frame_rms = compute_pcm_rms(pcm_frame) if pcm_frame else 0
            # 单帧 RMS >= 130 过滤远场极弱底噪/呼吸声，保证近场正常开口打断灵敏可靠
            frame_voiced = frame_rms >= 130
        if frame_voiced:
            now_ms = time.time() * 1000
            start_ms = float(getattr(conn, "_barge_in_voice_start_ms", 0.0) or 0.0)
            if start_ms <= 0.0:
                conn._barge_in_voice_start_ms = now_ms
            elif (now_ms - start_ms) >= 360:
                conn._barge_in_voice_start_ms = 0.0
                conn.logger.bind(tag=TAG).info(
                    f"[Barge-In] 播报期检测到持续有效人声 (>=360ms, mode={conn.client_listen_mode})，立即打断当前播报"
                )
                await handleAbortMessage(conn)
        else:
            conn._barge_in_voice_start_ms = 0.0
    else:
        conn._barge_in_voice_start_ms = 0.0
    # 设备长时间空闲检测，用于say goodbye
    await no_voice_close_connect(conn, have_voice)
    # 接收音频
    await conn.asr.receive_audio(conn, pcm_frame, have_voice)


async def resume_vad_detection(conn: "ConnectionHandler"):
    # 等待2秒后恢复VAD检测
    await asyncio.sleep(2)
    conn.just_woken_up = False


def _is_asr_noise_garbage(raw: str) -> bool:
    """过滤极短单字符杂音（如 'W.'）及含韩文/日文假名但缺乏中文的乱码误识别（如 '農죠노就'）。"""
    s = re.sub(r"[\s.,，。！？!?~～、;；:：\"'()（）\[\]-]+", "", raw or "")
    if not s:
        return True
    if len(s) <= 1 and s.isascii():
        return True
    if re.search(r"[\uac00-\ud7af\u3040-\u30ff]", s):
        if len(s) < 18:
            return True
        zh_chars = re.findall(r"[\u4e00-\u9fff]", s)
        if len(zh_chars) < 4:
            return True
    return False


_XIAO_CHARS = r"[小晓肖笑校孝筱潇萧消]"
_LING_CHARS = r"[灵林铃零凌玲琳菱邻临领令龄宁麟霖聆伶羚岭另]"
_MUSIC_WAKE_PATTERN = re.compile(
    rf"{_XIAO_CHARS}{_LING_CHARS}[\s，,。\.、!！?？~～]*{_XIAO_CHARS}{_LING_CHARS}"
)


def is_music_playing(conn: "ConnectionHandler") -> bool:
    """判断当前是否正在播放本地音乐（校验发言状态与轮次ID，避免残留标志锁死）。"""
    if not getattr(conn, "is_playing_music", False):
        return False
    if not getattr(conn, "client_is_speaking", False):
        return False
    music_sid = getattr(conn, "_music_sentence_id", None)
    if music_sid and getattr(conn, "sentence_id", None) != music_sid:
        return False
    return True


def _extract_music_wake_command(raw: str) -> tuple[bool, str]:
    """放歌期间专用唤醒词门禁：仅匹配“小灵小灵”（兼容放歌背景下的前后鼻音同音识别如“小林小林/小铃小铃”），返回 (是否命中, 附带指令)。"""
    text = (raw or "").strip()
    if not text:
        return False, ""
    m = _MUSIC_WAKE_PATTERN.search(text)
    if not m:
        return False, ""
    prefix = re.sub(r"[\s，,。\.、!！?？~～\"'()（）]+", "", text[: m.start()])
    # 允许句首最多带 4 个杂音/歌词串字或语气词（如“哎”“等等”），避免放歌背景音吞掉唤醒词
    if len(prefix) > 4:
        return False, ""
    trailing = re.sub(r"^[\s，,。\.、!！?？~～]+", "", text[m.end() :]).strip()
    trailing_clean = re.sub(r"[\s，,。\.、!！?？~～]+", "", trailing)
    return True, (trailing if trailing_clean else "")


def _merge_turn_chunks(chunks: list[str], tail: str) -> str:
    """将 TEN 半句缓冲区中的前半句与新识别的后半句自然拼接，去除前半句尾部孤立句号。"""
    parts = [re.sub(r"[。\.]+$", "", (c or "").strip()) for c in chunks if (c or "").strip()]
    tail_clean = (tail or "").strip()
    if tail_clean:
        parts.append(tail_clean)
    return "".join(parts)


async def startToChat(conn: "ConnectionHandler", text, _from_flush: bool = False):
    # 收到新语音（或半句定时器触发）时，先取消遗留的 TEN 半句等待定时器
    pending_task = getattr(conn, "_unfinished_turn_task", None)
    if pending_task is not None and not pending_task.done() and not _from_flush:
        pending_task.cancel()
        conn._unfinished_turn_task = None

    # 检查输入是否是JSON格式（包含说话人信息）
    speaker_name = None
    actual_text = text
    plain_check = text
    prev_speaker = getattr(conn, "current_speaker", None)

    try:
        # 尝试解析JSON格式的输入
        if text.strip().startswith("{") and text.strip().endswith("}"):
            data = json.loads(text)
            if "speaker" in data and "content" in data:
                speaker_name = data["speaker"]
                actual_content = data["content"]
                plain_check = actual_content
                conn.logger.bind(tag=TAG).info(f"解析到说话人信息: {speaker_name} (上一轮: {prev_speaker})")

                # 只要是「未知说话人」、或「切换了说话人」(如 A->B->A)、或「询问身份」(我是谁/认识我吗)，
                # 必须完整保留 {"speaker": ...} JSON，绝不能漏报身份！
                # 仅当同一位已识别说话人连续闲聊非身份话题时，降为纯文本避免反复叫名字。
                identity_ask = any(
                    k in actual_content for k in ("我是谁", "认识我", "叫什么", "记得我", "猜猜我", "知道我")
                )
                if (
                    speaker_name == "未知说话人"
                    or speaker_name != prev_speaker
                    or identity_ask
                    or speaker_name not in conn.introduced_speakers
                ):
                    conn.introduced_speakers.add(speaker_name)
                    actual_text = text
                else:
                    actual_text = actual_content
            elif "content" in data:
                # FunASR 等返回 {"content","language","emotion"}：只把识别正文交给 LLM，
                # 否则整段 JSON 会进入对话历史
                actual_text = data["content"]
                plain_check = actual_text
    except (json.JSONDecodeError, KeyError):
        # 如果解析失败，继续使用原始文本
        pass

    if _is_asr_noise_garbage(plain_check):
        conn._pending_utterance_wav = None
        conn.logger.bind(tag=TAG).info(f"过滤 ASR 背景杂音/乱码，跳过本轮回复: {plain_check!r}")
        return

    # 放歌期严格门禁：仅“小灵小灵”可打断音乐，普通人声/聊天/歌词串音全部静默忽略（不调LLM、不改sentence_id）
    music_wake_override = False
    if is_music_playing(conn):
        matched_wake, trailing_cmd = _extract_music_wake_command(plain_check)
        if not matched_wake:
            conn._pending_utterance_wav = None
            conn.logger.bind(tag=TAG).info(
                f"[Music-Guard] 放歌中未检测到「小灵小灵」，保持播放不打断: {plain_check!r}"
            )
            return
        conn.logger.bind(tag=TAG).info(
            f"[Music-Guard] 放歌中检测到「小灵小灵」，立即打断音乐 | trailing={trailing_cmd!r} | raw={plain_check!r}"
        )
        await handleAbortMessage(conn)
        if not trailing_cmd:
            conn._pending_utterance_wav = None
            if await checkWakeupWords(conn, "小灵小灵"):
                return
            plain_check = "小灵小灵"
            actual_text = "小灵小灵"
        music_wake_override = True

    # TEN 风格半句拼接：若上一句被判 wait_continue 暂存在缓冲区，把前半句和本句合并后强制终结回答
    buffered_chunks = list(getattr(conn, "_unfinished_turn_chunks", None) or [])
    merged_from_buffer = False
    if buffered_chunks and not _from_flush:
        conn._unfinished_turn_chunks = []
        merged_clean = _merge_turn_chunks(buffered_chunks, plain_check)
        conn.logger.bind(tag=TAG).info(
            f"[Turn-MERGE] 拼接未完半句: {buffered_chunks!r} + {plain_check!r} => {merged_clean!r}"
        )
        plain_check = merged_clean
        if actual_text.strip().startswith("{") and actual_text.strip().endswith("}"):
            try:
                j = json.loads(actual_text)
                j["content"] = merged_clean
                actual_text = json.dumps(j, ensure_ascii=False)
            except Exception:
                actual_text = merged_clean
        else:
            actual_text = merged_clean
        merged_from_buffer = True

    conn._force_finalize_turn = bool(_from_flush or merged_from_buffer or music_wake_override)

    try:
        # 暂存本句干净文本与声纹，交由 intentHandler (intent_llm 统一语义路由+DDSD) 放行后再异步上报 :8002
        conn._pending_report_text = plain_check
        conn._pending_report_speaker = speaker_name or ""

        # 保存说话人信息到连接对象
        if speaker_name:
            conn.current_speaker = speaker_name
        else:
            conn.current_speaker = None

        if conn.need_bind:
            await check_bind_device(conn)
            return

        # 如果当日的输出字数大于限定的字数
        if conn.max_output_size > 0:
            if check_device_output_limit(
                conn.headers.get("device-id"), conn.max_output_size
            ):
                await max_out_size(conn)
                return

        # 先做语义意图与旁白/半句判断（借鉴 LiveKit False-Interruption Guard：
        # 旁白“嗯/电视声”或未说完半句不会提前打断小灵正在播报的话；确认为有效对话后再打断）
        intent_handled = await handle_user_intent(conn, actual_text)

        if intent_handled:
            # 如果意图已被处理（含工具执行、旁白静默忽略或半句暂存），不再进行常规聊天
            return

        # 已确认是对小灵的有效对话：此时再打断仍在播放的旧 TTS
        if conn.client_is_speaking and conn.client_listen_mode != "manual":
            await handleAbortMessage(conn)

        # 意图未被处理，继续常规聊天流程，使用实际文本内容
        await send_stt_message(conn, actual_text)

        # 准备开始新会话
        conn.client_abort = False

        conn.executor.submit(conn.chat, actual_text)
    finally:
        conn._force_finalize_turn = False


async def no_voice_close_connect(conn: "ConnectionHandler", have_voice):
    if have_voice:
        conn.last_activity_time = time.time() * 1000
        return
    # 只有在已经初始化过时间戳的情况下才进行超时检查
    if conn.last_activity_time > 0.0:
        no_voice_time = time.time() * 1000 - conn.last_activity_time
        close_connection_no_voice_time = int(
            conn.config.get("close_connection_no_voice_time", 120)
        )
        if (
            not conn.close_after_chat
            and no_voice_time > 1000 * close_connection_no_voice_time
        ):
            conn.close_after_chat = True
            conn.client_abort = False
            end_prompt = conn.config.get("end_prompt", {})
            if end_prompt and end_prompt.get("enable", True) is False:
                conn.logger.bind(tag=TAG).info("结束对话，无需发送结束提示语")
                await conn.close()
                return
            prompt = end_prompt.get("prompt")
            if not prompt:
                prompt = "请你以```时间过得真快```未来头，用富有感情、依依不舍的话来结束这场对话吧。！"
            await startToChat(conn, prompt)


async def max_out_size(conn: "ConnectionHandler"):
    # 播放超出最大输出字数的提示
    conn.client_abort = False
    text = "不好意思，我现在有点事情要忙，明天这个时候我们再聊，约好了哦！明天不见不散，拜拜！"
    await send_stt_message(conn, text)
    file_path = "config/assets/max_output_size.wav"
    opus_packets = await audio_to_data(file_path)
    conn.tts.tts_audio_queue.put((SentenceType.LAST, opus_packets, text))
    conn.close_after_chat = True


async def check_bind_device(conn: "ConnectionHandler"):
    if conn.bind_code:
        # 确保bind_code是6位数字
        if len(conn.bind_code) != 6:
            conn.logger.bind(tag=TAG).error(f"无效的绑定码格式: {conn.bind_code}")
            text = "绑定码格式错误，请检查配置。"
            await send_stt_message(conn, text)
            return

        text = f"请登录控制面板，输入{conn.bind_code}，绑定设备。"
        await send_stt_message(conn, text)

        # 播放提示音
        music_path = "config/assets/bind_code.wav"
        opus_packets = await audio_to_data(music_path)
        conn.tts.tts_audio_queue.put((SentenceType.FIRST, opus_packets, text))

        # 逐个播放数字
        for i in range(6):  # 确保只播放6位数字
            try:
                digit = conn.bind_code[i]
                num_path = f"config/assets/bind_code/{digit}.wav"
                num_packets = await audio_to_data(num_path)
                conn.tts.tts_audio_queue.put((SentenceType.MIDDLE, num_packets, None))
            except Exception as e:
                conn.logger.bind(tag=TAG).error(f"播放数字音频失败: {e}")
                continue
        conn.tts.tts_audio_queue.put((SentenceType.LAST, [], None))
    else:
        # 播放未绑定提示
        conn.client_abort = False
        text = f"没有找到该设备的版本信息，请正确配置 OTA地址，然后重新编译固件。"
        await send_stt_message(conn, text)
        music_path = "config/assets/bind_not_found.wav"
        opus_packets = await audio_to_data(music_path)
        conn.tts.tts_audio_queue.put((SentenceType.LAST, opus_packets, text))
