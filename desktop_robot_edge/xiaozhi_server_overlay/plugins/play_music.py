import os
import re
import time
import random
import difflib
import traceback
from pathlib import Path
from typing import TYPE_CHECKING

from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType, ContentType
from plugins_func.register import register_function, ToolType, ActionResponse, Action

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__

MUSIC_CACHE = {}
_LAST_PLAYED_FILE: str | None = None
DEFAULT_MUSIC_EXT = (".mp3", ".wav", ".flac", ".m4a", ".ogg", ".p3")

play_music_function_desc = {
    "type": "function",
    "function": {
        "name": "play_music",
        "description": "当用户想听歌、点歌、放首音乐、切歌、换一首、重放、或按歌手点歌（如林俊杰、周杰伦）时，必须立刻调用此工具播放本地音乐库，严禁只口头答应不调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "song_name": {
                    "type": "string",
                    "description": "想听的歌曲名称或歌手名称（如'稻香'、'林俊杰'、'周杰伦'）；如果用户没指定具体歌名/歌手（例如'放首歌''来点音乐''随便放一首''接着放''继续放''再来一首''换一首'），填 'random'。",
                }
            },
            "required": ["song_name"],
        },
    },
}


def _clean_music_query(raw: str) -> str:
    q = (raw or "").strip()
    q = re.sub(r"^(?:一首|首|个|点|一下|一曲)\s*", "", q)
    q = re.sub(r"(?:的歌|的歌曲|歌曲|音乐|曲子|歌)$", "", q)
    q = re.sub(r"[\s《》「」\"'.,，。！？!?_+-]", "", q).lower()
    return q


def _find_best_match(potential_song: str, music_files: list[str]) -> str | None:
    """优先精准歌名/歌手多词匹配（如'周杰伦的稻香'->稻香，'林俊杰'->随机轮播），其次模糊匹配。"""
    raw = (potential_song or "").strip()
    raw = re.sub(r"^(?:一首|首|个|点|一下|一曲)\s*", "", raw)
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

    q = _clean_music_query(potential_song)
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
    global MUSIC_CACHE
    plugins_config = conn.config.get("plugins", {}) or {}
    cfg = plugins_config.get("play_music", {}) if isinstance(plugins_config, dict) else {}
    target_dir = os.path.abspath(cfg.get("music_dir", "./music"))
    target_ext = tuple(cfg.get("music_ext", DEFAULT_MUSIC_EXT))
    refresh_time = int(cfg.get("refresh_time", 5))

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
    return MUSIC_CACHE


def _get_random_play_prompt(song_name: str) -> str:
    clean_name = os.path.splitext(os.path.basename(song_name))[0]
    prompts = [
        f"得嘞，这就给您放首《{clean_name}》！",
        f"行嘞，咱听听这首《{clean_name}》！",
        f"来咯，给您安排上《{clean_name}》！",
        f"好嘞，这就给您放《{clean_name}》，放松会儿！",
    ]
    return random.choice(prompts)


async def play_local_music(
    conn: "ConnectionHandler", specific_file: str, wrap_sentence: bool = False
) -> bool:
    global MUSIC_CACHE, _LAST_PLAYED_FILE
    try:
        music_path = os.path.join(MUSIC_CACHE["music_dir"], specific_file)
        if not os.path.exists(music_path):
            conn.logger.bind(tag=TAG).error(f"选定的音乐文件不存在: {music_path}")
            return False

        _LAST_PLAYED_FILE = specific_file
        text = _get_random_play_prompt(specific_file)
        conn.tts.store_tts_text(conn.sentence_id, text)
        # 标记当前处于音乐播放态：播放期间仅允许“小灵小灵”唤醒词打断，避免旁人聊天/人声误停音乐
        conn.is_playing_music = True
        conn._music_sentence_id = conn.sentence_id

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
                content_detail=text,
            )
        )
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=conn.sentence_id,
                sentence_type=SentenceType.MIDDLE,
                content_type=ContentType.FILE,
                content_file=music_path,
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
    except Exception as e:
        conn.is_playing_music = False
        conn._music_sentence_id = None
        conn.logger.bind(tag=TAG).error(f"播放音乐失败: {str(e)}\n{traceback.format_exc()}")
        return False


@register_function("play_music", play_music_function_desc, ToolType.SYSTEM_CTL)
async def play_music(
    conn: "ConnectionHandler", song_name: str = "random", _direct_wrap: bool = False
):
    try:
        cache = initialize_music_handler(conn)
        music_files = cache.get("music_files", [])
        music_names = cache.get("music_file_names", [])

        if not music_files:
            return ActionResponse(
                action=Action.REQLLM,
                result="本地音乐库文件夹里现在还没有歌曲。请按你的性格告诉用户，把 MP3 或 FLAC 歌曲放进本地音乐目录或在智控台上传，就能随时点歌。",
                response=None,
            )

        q = (song_name or "random").strip()
        is_random = q.lower() in (
            "", "random", "随便", "随机", "来一首", "放首歌", "播放音乐", "换一首", "下一首", "切歌",
            "接着放", "继续放", "再来一首", "再放一首", "继续", "接着",
        )

        if is_random:
            pool = [m for m in music_files if m != _LAST_PLAYED_FILE] or music_files
            selected = random.choice(pool)
            ok = await play_local_music(conn, selected, wrap_sentence=_direct_wrap)
            if ok:
                clean_title = os.path.splitext(os.path.basename(selected))[0]
                return ActionResponse(
                    action=Action.RECORD,
                    result=f"已开始播放本地歌曲《{clean_title}》",
                    response=f"得嘞，这就给您放首《{clean_title}》！",
                )
            return ActionResponse(action=Action.REQLLM, result="播放本地歌曲时出现异常，请安抚用户稍后再试。", response=None)

        best_match = _find_best_match(q, music_files)
        if best_match:
            ok = await play_local_music(conn, best_match, wrap_sentence=_direct_wrap)
            if ok:
                clean_title = os.path.splitext(os.path.basename(best_match))[0]
                return ActionResponse(
                    action=Action.RECORD,
                    result=f"已开始播放本地歌曲《{clean_title}》",
                    response=f"得嘞，这就给您放首《{clean_title}》！",
                )
            return ActionResponse(action=Action.REQLLM, result="播放本地歌曲时出现异常。", response=None)

        # 点了曲库里还没有的歌：不乱放别的，自然报出现有曲目让用户选！
        preview_list = "、".join(f"《{n}》" for n in music_names[:6])
        return ActionResponse(
            action=Action.REQLLM,
            result=f"本地音乐库里暂时还没找到《{q}》。目前曲库里现成的有：{preview_list}（共 {len(music_names)} 首）。请按你的角色口吻如实说明还没这首，问问要不要先听现成的，或者在洛雪音乐下载到本地曲库里。",
            response=None,
        )
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"处理音乐意图错误: {e}")
        return ActionResponse(
            action=Action.REQLLM, result=f"播放音乐时出错了: {e}", response=None
        )
