import asyncio
import difflib
import os
import random
import re
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING

from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO
from core.utils.lx_music_bridge import OnlineTrack, prewarm_lx_worker, resolve_online_track
from plugins_func.register import Action, ActionResponse, ToolType, register_function

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__

MUSIC_CACHE: dict = {}
_LAST_PLAYED_FILE: str | None = None
_PREWARMED_PATH: str | None = None
DEFAULT_MUSIC_EXT = (".mp3", ".wav", ".flac", ".m4a", ".ogg", ".p3")

play_music_function_desc = {
    "type": "function",
    "function": {
        "name": "play_music",
        "description": "当用户想听歌、点歌、放首音乐、切歌、换一首、重放、或按歌手/风格点歌（如周杰伦、林俊杰、青花瓷、甜蜜蜜）时，必须立刻调用此工具播放（支持在线音源直连播放全网歌曲，本地音乐库自动保底），严禁只口头答应不调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "song_name": {
                    "type": "string",
                    "description": "想听的歌曲名称或歌手名称（如'青花瓷'、'周杰伦 稻香'、'林俊杰'、'邓丽君 甜蜜蜜'，支持任意全网歌曲，不限于本地列表）；如果用户没指定具体歌名/歌手（例如'放首歌''来点音乐''随便放一首''接着放''继续放''再来一首''换一首'），填 'random'。",
                }
            },
            "required": ["song_name"],
        },
    },
}


def _clean_music_query(raw: str) -> str:
    q = (raw or "").strip()
    q = re.sub(r"^(?:给我|帮我|请)?(?:放|播|播放|点|来|听)?(?:一首|首|个|一下|一曲)?\s*", "", q)
    q = re.sub(r"(?:的歌|的歌曲|歌曲|音乐|曲子|歌)$", "", q)
    q = re.sub(r"[\s《》「」\"'.,，。！？!?_+-]", "", q).lower()
    return q


def _find_best_match(potential_song: str, music_files: list[str]) -> str | None:
    """优先精准歌名/歌手多词匹配（如'周杰伦的稻香'->稻香，'林俊杰'->随机轮播），其次模糊匹配。"""
    raw = (potential_song or "").strip()
    raw = re.sub(r"^(?:本地(?:的)?|给我|帮我|请)?(?:放|播|播放|点|来|听)?(?:一首|首|个|一下|一曲)?\s*", "", raw)
    raw = re.sub(r"(?:的歌|的歌曲|歌曲|音乐|曲子|歌)$", "", raw)
    # 若包含“歌手的歌名”（如“周杰伦的稻香”），优先同时命中两段，其次命中后半段歌名
    if "的" in raw:
        parts = [re.sub(r"[\s《》「」\"'.,，。！？!?_+-]", "", p).lower() for p in raw.split("的") if p.strip()]
        if len(parts) >= 2:
            both_hits = []
            title_hits = []
            for mf in music_files:
                stem = re.sub(r"[\s《》「」\"'.,，。！？!?_+-]", "", os.path.splitext(os.path.basename(mf))[0]).lower()
                if all(p in stem for p in parts):
                    both_hits.append(mf)
                elif parts[-1] and parts[-1] in stem:
                    title_hits.append(mf)
            if both_hits:
                pool = [m for m in both_hits if m != _LAST_PLAYED_FILE] or both_hits
                return random.choice(pool)
            if title_hits:
                pool = [m for m in title_hits if m != _LAST_PLAYED_FILE] or title_hits
                return random.choice(pool)

    q = _clean_music_query(raw)
    if not q:
        return None

    # 1. 收集所有子串匹配项（例如“林俊杰”命中 4 首歌，随机挑一首且避开上一首）
    exact_hits = []
    for mf in music_files:
        stem = os.path.splitext(os.path.basename(mf))[0]
        clean_stem = re.sub(r"[\s《》「」\"'.,，。！？!?_+-]", "", stem).lower()
        if q in clean_stem or clean_stem in q:
            exact_hits.append(mf)
    if exact_hits:
        pool = [m for m in exact_hits if m != _LAST_PLAYED_FILE] or exact_hits
        return random.choice(pool)

    # 2. 模糊匹配（容忍 ASR 同音错字，如“廉颇老矣”->“廉波老矣，尚能饭否”）
    best_match = None
    highest_ratio = 0.0
    for mf in music_files:
        stem = os.path.splitext(os.path.basename(mf))[0]
        clean_stem = re.sub(r"[\s《》「」\"'.,，。！？!?_+-]", "", stem).lower()
        ratio = difflib.SequenceMatcher(None, q, clean_stem).ratio()
        if ratio > highest_ratio and ratio >= 0.45:
            highest_ratio = ratio
            best_match = mf
    return best_match


def get_music_files(music_dir, music_ext):
    music_dir = Path(music_dir)
    music_files = []
    music_file_names = []
    if not music_dir.exists():
        return music_files, music_file_names
    ext_set = {e.lower() for e in music_ext}
    for file in sorted(music_dir.rglob("*")):
        if file.is_file() and file.suffix.lower() in ext_set:
            rel = str(file.relative_to(music_dir))
            music_files.append(rel)
            music_file_names.append(os.path.splitext(os.path.basename(rel))[0])
    return music_files, music_file_names


def initialize_music_handler(conn: "ConnectionHandler"):
    global MUSIC_CACHE, _PREWARMED_PATH
    plugins_config = conn.config.get("plugins", {}) or {}
    cfg = plugins_config.get("play_music", {}) if isinstance(plugins_config, dict) else {}
    target_dir = os.path.abspath(cfg.get("music_dir", "./music"))
    target_ext = tuple(cfg.get("music_ext", DEFAULT_MUSIC_EXT))
    refresh_time = int(cfg.get("refresh_time", 5))
    lx_source_path = str(cfg.get("lx_source_path") or os.environ.get("LINGSHU_LX_SOURCE_PATH") or "").strip()
    node_path = str(cfg.get("node_path") or "").strip()
    online_first = bool(cfg.get("online_first", True))
    preferred_sources = list(cfg.get("preferred_sources") or ["kw", "kg", "wy"])
    preferred_qualities = list(cfg.get("preferred_qualities") or ["128k", "320k"])

    if (
        not MUSIC_CACHE
        or MUSIC_CACHE.get("music_dir") != target_dir
        or (time.time() - MUSIC_CACHE.get("scan_time", 0)) > refresh_time
    ):
        MUSIC_CACHE["music_dir"] = target_dir
        MUSIC_CACHE["music_ext"] = target_ext
        MUSIC_CACHE["refresh_time"] = refresh_time
        MUSIC_CACHE["music_files"], MUSIC_CACHE["music_file_names"] = get_music_files(
            target_dir, target_ext
        )
        MUSIC_CACHE["scan_time"] = time.time()

    MUSIC_CACHE["lx_source_path"] = lx_source_path
    MUSIC_CACHE["node_path"] = node_path
    MUSIC_CACHE["online_first"] = online_first
    MUSIC_CACHE["preferred_sources"] = preferred_sources
    MUSIC_CACHE["preferred_qualities"] = preferred_qualities
    MUSIC_CACHE["online_enabled"] = bool(lx_source_path and os.path.isfile(lx_source_path))

    # 后台静默预热 Node + LX 音源宿主，避免首次点歌出现冷启动延迟
    if MUSIC_CACHE["online_enabled"] and _PREWARMED_PATH != lx_source_path:
        _PREWARMED_PATH = lx_source_path
        prewarm_lx_worker(lx_source_path, node_path=node_path)

    return MUSIC_CACHE


def _get_random_play_prompt(song_name: str, is_online: bool = False) -> str:
    clean_name = os.path.splitext(os.path.basename(song_name))[0] if not is_online else song_name
    prompts = [
        f"得嘞，这就给您放首《{clean_name}》！",
        f"行嘞，咱听听这首《{clean_name}》！",
        f"来咯，给您安排上《{clean_name}》！",
        f"好嘞，这就给您放《{clean_name}》，放松会儿！",
    ]
    return random.choice(prompts)


def _enqueue_music_playback(
    conn: "ConnectionHandler",
    intro_text: str,
    audio_target: str,
    wrap_sentence: bool = False,
    expected_sentence_id: str | None = None,
) -> bool:
    """将口播引导语与音频目标（本地文件路径或 HTTP/HTTPS 在线直链）推入 TTS 队列并开启 Music-Guard。"""
    if getattr(conn, "client_abort", False):
        return False
    if expected_sentence_id and expected_sentence_id != getattr(conn, "sentence_id", None):
        return False

    conn.tts.store_tts_text(conn.sentence_id, intro_text)
    # 标记当前处于音乐播放态：播放期间仅允许“小灵小灵”唤醒词打断，避免旁人聊天/人声误停音乐
    conn.is_playing_music = True
    conn._music_sentence_id = conn.sentence_id
    # 立刻切换屏幕为专属音乐律动表情（耳机 + 音符 + 实时频谱）
    if getattr(conn, "loop", None) and getattr(conn, "websocket", None):
        try:
            from core.utils.textUtils import send_emotion
            asyncio.run_coroutine_threadsafe(send_emotion(conn, "music", force=True), conn.loop)
        except Exception:
            pass

    need_wrap = wrap_sentence or (conn.intent_type == "intent_llm")
    if need_wrap:
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=conn.sentence_id,
                sentence_type=SentenceType.FIRST,
                content_type=ContentType.ACTION,
            )
        )
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=conn.sentence_id,
            sentence_type=SentenceType.MIDDLE,
            content_type=ContentType.TEXT,
            content_detail=intro_text,
        )
    )
    conn.tts.tts_text_queue.put(
        TTSMessageDTO(
            sentence_id=conn.sentence_id,
            sentence_type=SentenceType.MIDDLE,
            content_type=ContentType.FILE,
            content_file=audio_target,
        )
    )
    if need_wrap:
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=conn.sentence_id,
                sentence_type=SentenceType.LAST,
                content_type=ContentType.ACTION,
            )
        )
    return True


async def play_local_music(
    conn: "ConnectionHandler",
    specific_file: str,
    wrap_sentence: bool = False,
    expected_sentence_id: str | None = None,
) -> tuple[bool, str]:
    global MUSIC_CACHE, _LAST_PLAYED_FILE
    try:
        music_path = os.path.join(MUSIC_CACHE["music_dir"], specific_file)
        if not os.path.exists(music_path):
            conn.logger.bind(tag=TAG).error(f"选定的本地音乐文件不存在: {music_path}")
            return False, ""

        _LAST_PLAYED_FILE = specific_file
        intro_text = _get_random_play_prompt(specific_file, is_online=False)
        ok = _enqueue_music_playback(
            conn,
            intro_text=intro_text,
            audio_target=music_path,
            wrap_sentence=wrap_sentence,
            expected_sentence_id=expected_sentence_id,
        )
        return ok, intro_text
    except Exception as e:
        conn.is_playing_music = False
        conn._music_sentence_id = None
        conn.logger.bind(tag=TAG).error(f"播放本地音乐失败: {str(e)}\n{traceback.format_exc()}")
        return False, ""


async def play_online_music(
    conn: "ConnectionHandler",
    track: OnlineTrack,
    wrap_sentence: bool = False,
    expected_sentence_id: str | None = None,
) -> tuple[bool, str]:
    try:
        intro_text = _get_random_play_prompt(track.title, is_online=True)
        ok = _enqueue_music_playback(
            conn,
            intro_text=intro_text,
            audio_target=track.url,
            wrap_sentence=wrap_sentence,
            expected_sentence_id=expected_sentence_id,
        )
        return ok, intro_text
    except Exception as e:
        conn.is_playing_music = False
        conn._music_sentence_id = None
        conn.logger.bind(tag=TAG).error(f"播放在线音乐失败: {str(e)}\n{traceback.format_exc()}")
        return False, ""


async def _try_play_local(
    conn: "ConnectionHandler",
    q: str,
    is_random: bool,
    music_files: list[str],
    wrap_sentence: bool,
    my_sid: str,
    fallback_tag: str = "",
) -> ActionResponse | None:
    if not music_files:
        return None
    if is_random:
        pool = [m for m in music_files if m != _LAST_PLAYED_FILE] or music_files
        selected = random.choice(pool)
    else:
        selected = _find_best_match(q, music_files)
    if not selected:
        return None

    ok, intro = await play_local_music(
        conn, selected, wrap_sentence=wrap_sentence, expected_sentence_id=my_sid
    )
    if ok:
        clean_title = os.path.splitext(os.path.basename(selected))[0]
        suffix = f"（{fallback_tag}）" if fallback_tag else ""
        return ActionResponse(
            action=Action.RECORD,
            result=f"已开始播放本地保底歌曲《{clean_title}》{suffix}",
            response=intro,
        )
    return None


@register_function("play_music", play_music_function_desc, ToolType.SYSTEM_CTL)
async def play_music(
    conn: "ConnectionHandler", song_name: str = "random", _direct_wrap: bool = False
):
    try:
        my_sid = getattr(conn, "sentence_id", None)
        cache = initialize_music_handler(conn)
        music_files = cache.get("music_files", [])
        music_names = cache.get("music_file_names", [])
        online_enabled = bool(cache.get("online_enabled", False))
        online_first = bool(cache.get("online_first", True))

        q = (song_name or "random").strip()
        prefer_local_explicit = "本地" in q
        q_clean_local = re.sub(r"本地(?:的|音乐库(?:里)?(?:的)?)?", "", q).strip() or "random"

        is_random = (
            q_clean_local.lower()
            in (
                "", "random", "随便", "随机", "来一首", "放首歌", "播放音乐", "换一首", "下一首", "切歌",
                "接着放", "继续放", "再来一首", "再放一首", "继续", "接着",
            )
            or bool(
                re.fullmatch(
                    r"(?:随便|随机|任意|再|继续|接着|换|切|放|播|来|听){1,3}(?:一首|首歌|首|音乐|歌曲|曲子|歌)?",
                    q_clean_local,
                )
            )
        )

        # 1. 若用户明确点“本地xxx”，先尝试本地曲库
        if prefer_local_explicit:
            local_resp = await _try_play_local(
                conn, q_clean_local, is_random, music_files, _direct_wrap, my_sid
            )
            if local_resp is not None:
                return local_resp

        # 2. 优先在线 LX 音源零落盘直连流式播放
        online_tried = False
        if online_enabled and online_first and not prefer_local_explicit:
            online_tried = True
            track = await asyncio.to_thread(
                resolve_online_track,
                q_clean_local,
                cache["lx_source_path"],
                is_random=is_random,
                node_path=cache.get("node_path", ""),
                preferred_sources=cache.get("preferred_sources"),
                preferred_qualities=cache.get("preferred_qualities"),
            )
            if getattr(conn, "client_abort", False) or my_sid != getattr(conn, "sentence_id", None):
                return ActionResponse(action=Action.NONE, result="已打断，取消播放", response=None)
            if track is not None:
                ok, intro = await play_online_music(
                    conn, track, wrap_sentence=_direct_wrap, expected_sentence_id=my_sid
                )
                if ok:
                    return ActionResponse(
                        action=Action.RECORD,
                        result=(
                            f"已在线直连播放《{track.display_name}》"
                            f"（音源:{track.source}/{track.quality}，零落盘流式）"
                        ),
                        response=intro,
                    )
            conn.logger.bind(tag=TAG).info(
                f"[play_music] 在线音源未命中或暂不可用(query={q!r})，自动切换本地音乐库保底"
            )

        # 3. 本地音乐库自动保底（无网、音源失败、未配置在线源、或明确点本地时兜底）
        if not prefer_local_explicit:
            local_resp = await _try_play_local(
                conn,
                q_clean_local,
                is_random,
                music_files,
                _direct_wrap,
                my_sid,
                fallback_tag="在线音源暂不可用，已切换本地保底" if online_tried else "",
            )
            if local_resp is not None:
                return local_resp

        # 4. 在线和本地都没找到时的自然反馈
        if not music_files and not online_enabled:
            return ActionResponse(
                action=Action.REQLLM,
                result="本地音乐库里现在还没有歌曲，在线音源也未配置。请按你的性格告诉用户，可在智控台上传歌曲或配置在线音源。",
                response=None,
            )

        preview_list = "、".join(f"《{n}》" for n in music_names[:6])
        if online_tried and music_names:
            return ActionResponse(
                action=Action.REQLLM,
                result=(
                    f"刚才联网找《{q}》没连上音源或没找到可播链接，本地保底曲库里也没存这首。"
                    f"目前本地保底现成的有：{preview_list}（共 {len(music_names)} 首）。"
                    "请按你的角色口吻自然说明一下，问问要不要换一首试试，或者先听本地现成的。"
                ),
                response=None,
            )
        if online_tried:
            return ActionResponse(
                action=Action.REQLLM,
                result=f"刚才在线音源没找到《{q}》的可播直链，请按你的性格自然安抚用户，建议换个歌名或歌手再点一首。",
                response=None,
            )
        return ActionResponse(
            action=Action.REQLLM,
            result=f"本地音乐库里暂时还没找到《{q}》。目前曲库里现成的有：{preview_list}（共 {len(music_names)} 首）。请按你的角色口吻如实说明还没这首，问问要不要先听现成的。",
            response=None,
        )
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"处理音乐意图错误: {e}\n{traceback.format_exc()}")
        return ActionResponse(
            action=Action.REQLLM, result=f"播放音乐时出错了: {e}", response=None
        )
