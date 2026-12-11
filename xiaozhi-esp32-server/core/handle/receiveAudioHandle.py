import re
import time
import json
import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils.util import audio_to_data
from core.handle.abortHandle import handleAbortMessage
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
    # 服务端AEC功能需要实时触发打断
    if conn.client_aec and have_voice:
        if conn.client_is_speaking and conn.client_listen_mode != "manual":
            await handleAbortMessage(conn)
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


async def startToChat(conn: "ConnectionHandler", text):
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

    pending_wav = getattr(conn, "_pending_utterance_wav", None)
    conn._pending_utterance_wav = None
    rms_val = int(getattr(conn, "_last_utterance_rms", 0) or 0)

    if _is_asr_noise_garbage(plain_check):
        conn.logger.bind(tag=TAG).info(f"过滤 ASR 背景杂音/乱码，跳过本轮回复: {plain_check!r}")
        return

    # 3 层多模态指向性语音检测 (DDSD · 旁白/电视/无关人声静默拒识)
    from core.utils.ddsd_gate import evaluate_device_directed, get_ddsd_mode

    ddsd_res = await evaluate_device_directed(conn, plain_check, speaker_name, rms_val)
    if ddsd_res.decision in ("IGNORE", "SLEEP"):
        ddsd_mode = get_ddsd_mode(conn)
        conn.logger.bind(tag=TAG).info(
            f"[DDSD-{ddsd_res.decision}] layer={ddsd_res.layer} ({ddsd_res.latency_ms}ms) "
            f"rms={rms_val} spk={speaker_name or '未知说话人'} reason={ddsd_res.reason} | text={plain_check!r}"
        )
        try:
            from core.lingshu_proactive import report_ddsd_event_async

            asyncio.create_task(
                report_ddsd_event_async(
                    text=plain_check,
                    decision=ddsd_res.decision,
                    reason=ddsd_res.reason,
                    layer=ddsd_res.layer,
                    mode=ddsd_mode,
                    speaker_name=speaker_name or "",
                    rms=rms_val,
                    latency_ms=ddsd_res.latency_ms,
                )
            )
        except Exception:
            pass
        if ddsd_res.decision == "SLEEP":
            conn.close_after_chat = True
            await conn.close()
        return

    # 确认是对小灵说话后再异步落盘原声 & 上报对话/记忆抽取（避免旁白污染记录）
    if plain_check:
        try:
            from core.lingshu_proactive import report_utterance_async

            conn._last_asr_reported_text = plain_check
            asyncio.create_task(
                report_utterance_async(
                    conn.device_id,
                    conn.session_id,
                    plain_check,
                    speaker_name or "",
                    pending_wav,
                )
            )
        except Exception:
            pass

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

    # manual 模式下不打断正在播放的内容
    if conn.client_is_speaking and conn.client_listen_mode != "manual":
        await handleAbortMessage(conn)

    # 首先进行意图分析，使用实际文本内容
    intent_handled = await handle_user_intent(conn, actual_text)

    if intent_handled:
        # 如果意图已被处理，不再进行聊天
        return

    # 意图未被处理，继续常规聊天流程，使用实际文本内容
    await send_stt_message(conn, actual_text)

    # 准备开始新会话
    conn.client_abort = False

    conn.executor.submit(conn.chat, actual_text)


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
