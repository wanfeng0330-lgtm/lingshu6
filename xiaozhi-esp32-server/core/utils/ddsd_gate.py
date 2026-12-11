"""灵枢智护 · 3 层多模态指向性语音检测与旁白拒识模块 (DDSD: Device-Directed Speech Detection)。

对标小爱同学 / 蔚来 NOMI 全双工连续对话拒识能力，并融合灵枢独有的硬件信号：
- 第 1 层（0ms 本地快速门控）：
  1) 明确呼唤/指令白名单直接放行（TO_BOT）；
  2) 打电话开场白直接休眠回待命（SLEEP）；
  3) 无承接上下文或未知说话人的纯口头禅/语气词直接静默忽略（IGNORE）；
  4) 严格模式下低音量远场 + 未知说话人/雷达无人直接拦截。
- 第 2 层（~180ms QwenFlash 极速语义门控）：
  结合说话人声纹、LD2410C 毫米波雷达距离、音量强弱与最近 3 轮对话上下文，判定 TO_BOT / IGNORE / SLEEP；
  连续多次旁白自动静默退回唤醒待命。
"""

from __future__ import annotations

import array
import math
import os
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

EDGE_HUB_URL = os.getenv("LINGSHU_EDGE_HUB_URL", "http://127.0.0.1:8002").rstrip("/")
VALID_DDSD_MODES = frozenset({"off", "standard", "strict"})

_RADAR_CACHE: dict[str, Any] = {"ts": 0.0, "data": {"online": False}}
_HTTP_CLIENT: httpx.AsyncClient | None = None

_DIRECT_WHITELIST_WORDS = (
    "小灵", "小智", "灵枢", "你好小",
    "放歌", "听歌", "播歌", "换一首", "下一首", "切歌", "接着放", "继续放", "再来一首", "再放一首",
    "心率", "血氧", "指环", "电量",
    "穴位", "体质", "食疗", "中医", "养生",
    "记住我", "声线", "音色",
    "北京话", "四川话", "上海话", "粤语", "广东话", "天津话", "东北话", "台湾腔",
    "取消报警", "急停", "防插嘴", "旁白", "拒识", "天气", "农历", "几点",
)

_PHONE_CALL_RE = re.compile(
    r"^(?:喂+|哈喽)[,，\s]*(?:哪位|谁呀|谁啊|你好哪位|你在哪|到哪了)"
    r"|^(?:你好[，,\s]*(?:哪位|请问哪位))"
    r"|^(?:我一会儿打给你|先挂了|挂了啊|我在忙|正忙着呢)"
)

_FILLER_WORDS = frozenset({
    "嗯", "嗯嗯", "哦", "哦哦", "啊", "额", "呃", "哈", "哈哈", "哈哈哈",
    "嘿", "喂", "哎", "哎呀", "对", "对对", "对对对", "对对对对",
    "行", "行吧", "好吧", "好的吧", "是吧", "没事", "没啥",
    "卧槽", "我去", "天哪", "嘶", "哟", "噢",
})

_QUESTION_CUES = ("?", "？", "吗", "嘛", "要不要", "想不想", "好不好", "行不行", "怎么样", "听谁的", "选哪")


@dataclass
class DDSDResult:
    decision: str  # "TO_BOT" | "IGNORE" | "SLEEP"
    reason: str
    layer: str
    latency_ms: int = 0


def get_ddsd_mode(conn: Any) -> str:
    cfg = getattr(conn, "config", None) or {}
    mode = str((cfg.get("ddsd") or {}).get("mode", "standard")).strip().lower()
    return mode if mode in VALID_DDSD_MODES else "standard"


def compute_pcm_rms(pcm_bytes: bytes) -> int:
    """快速计算 16kHz 16-bit PCM 均方根音量（<0.5ms）。"""
    if not pcm_bytes or len(pcm_bytes) < 4:
        return 0
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable])
    n = len(samples)
    if n == 0:
        return 0
    step = 2 if n > 16000 else 1
    view = samples[::step]
    sq_sum = sum(s * s for s in view)
    return int(math.sqrt(sq_sum / max(1, len(view))))


def _get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(timeout=2.2, trust_env=False)
    return _HTTP_CLIENT


async def _get_cached_radar_hint() -> dict[str, Any]:
    now = time.monotonic()
    if now - float(_RADAR_CACHE["ts"]) < 3.0:
        return _RADAR_CACHE["data"]
    try:
        resp = await _get_http_client().get(f"{EDGE_HUB_URL}/api/vitals/latest", timeout=0.45)
        if resp.status_code == 200:
            radar = resp.json().get("radar") or {"online": False}
            _RADAR_CACHE["ts"] = now
            _RADAR_CACHE["data"] = radar
            return radar
    except Exception:
        pass
    _RADAR_CACHE["ts"] = now
    return _RADAR_CACHE["data"]


def _assistant_recently_asked_question(conn: Any) -> bool:
    dialogue_obj = getattr(conn, "dialogue", None)
    msgs = getattr(dialogue_obj, "dialogue", None) or []
    for msg in reversed(msgs):
        if getattr(msg, "role", None) == "assistant":
            txt = (getattr(msg, "content", None) or "").strip()
            return any(cue in txt for cue in _QUESTION_CUES)
    return False


def _recent_dialogue_lines(conn: Any, limit: int = 3) -> list[str]:
    dialogue_obj = getattr(conn, "dialogue", None)
    msgs = getattr(dialogue_obj, "dialogue", None) or []
    picked: list[str] = []
    for msg in reversed(msgs):
        role = getattr(msg, "role", "")
        content = (getattr(msg, "content", None) or "").strip()
        if role in ("user", "assistant") and content:
            who = "用户" if role == "user" else "小灵"
            picked.append(f"{who}: {content[:80]}")
            if len(picked) >= limit:
                break
    picked.reverse()
    return picked


def _strip_punct(raw: str) -> str:
    return re.sub(r"[\s.,，。！？!?~～、;；:：\"'()（）\[\]-]+", "", raw or "")


def _is_explicit_whitelist(text: str) -> bool:
    from core.handle.intentHandler import (
        _extract_direct_music_query,
        match_direct_ddsd_command,
        match_direct_exit_intent,
    )

    if any(w in text for w in _DIRECT_WHITELIST_WORDS):
        return True
    if match_direct_exit_intent(text) is not None:
        return True
    if match_direct_ddsd_command(text) is not None:
        return True
    mq = _extract_direct_music_query(text)
    if mq is not None and not mq.startswith("__CHECK_LIB__:"):
        return True
    return False


def _layer1_local_gate(
    conn: Any,
    text: str,
    speaker_name: str | None,
    rms: int,
    mode: str,
    radar: dict[str, Any],
) -> DDSDResult | None:
    clean = _strip_punct(text)
    if not clean:
        return DDSDResult("IGNORE", "空语音", "L1_empty")

    if _is_explicit_whitelist(text):
        return DDSDResult("TO_BOT", "命中唤醒称呼或明确指令", "L1_whitelist")

    if _PHONE_CALL_RE.search(text.strip()):
        return DDSDResult("SLEEP", "识别到接打电话用语", "L1_phone_call")

    if clean in _FILLER_WORDS:
        is_unknown = (speaker_name or "未知说话人") == "未知说话人"
        if is_unknown or not _assistant_recently_asked_question(conn):
            return DDSDResult("IGNORE", f"无承接语境的口头禅/应答({clean})", "L1_filler")

    if mode == "strict" and 0 < rms < 260:
        is_unknown = (speaker_name or "未知说话人") == "未知说话人"
        radar_absent = bool(radar.get("online")) and not bool(radar.get("presence"))
        if is_unknown or radar_absent:
            return DDSDResult("IGNORE", f"严格模式低音量远场({rms})", "L1_strict_farfield")

    return None


def _resolve_fast_llm_cfg(conn: Any) -> dict[str, Any]:
    cfg = getattr(conn, "config", None) or {}
    llm_map = cfg.get("LLM") or {}
    if isinstance(llm_map, dict):
        if "QwenFlash" in llm_map and isinstance(llm_map["QwenFlash"], dict):
            return llm_map["QwenFlash"]
        sel = (cfg.get("selected_module") or {}).get("LLM")
        if sel and sel in llm_map and isinstance(llm_map[sel], dict):
            return llm_map[sel]
        for val in llm_map.values():
            if isinstance(val, dict) and val.get("api_key"):
                return val
    return {}


async def _layer2_semantic_classify(
    conn: Any,
    text: str,
    speaker_name: str | None,
    rms: int,
    mode: str,
    radar: dict[str, Any],
) -> DDSDResult:
    llm_cfg = _resolve_fast_llm_cfg(conn)
    api_key = str(llm_cfg.get("api_key") or "").strip()
    base_url = str(llm_cfg.get("base_url") or "").strip().rstrip("/")
    model_name = str(llm_cfg.get("model_name") or "qwen-flash").strip()
    if not api_key or not base_url:
        return DDSDResult("TO_BOT", "未配置分类LLM直接放行", "L2_no_llm")

    spk = (speaker_name or "").strip() or "未知说话人"
    spk_desc = f"{spk}(未注册/可能是电视或旁人)" if spk == "未知说话人" else f"{spk}(已注册主人)"

    if radar.get("online"):
        radar_desc = f"有人 距离{radar.get('distance_cm', '--')}厘米" if radar.get("presence") else "无人"
    else:
        radar_desc = "未接入"

    if rms <= 0:
        rms_desc = "未知"
    elif rms < 300:
        rms_desc = f"偏弱({rms})"
    elif rms < 900:
        rms_desc = f"中等({rms})"
    else:
        rms_desc = f"近场清晰({rms})"

    hist = _recent_dialogue_lines(conn, limit=3)
    hist_txt = "\n".join(hist) if hist else "（暂无上文）"
    strict_rule = (
        "当前为严格模式：当说话人是未知说话人、音量偏弱、或无法确定是在对桌面助手说话时，优先判为 IGNORE。"
        if mode == "strict"
        else "当前为标准模式：合理承接助手上文或向助手提问/聊天判 TO_BOT；明确是旁白/电视/乱码碎语判 IGNORE。"
    )

    sys_prompt = (
        "你是桌面语音助手“小灵”的指向性语音分类器(DDSD)。只能输出一个词：TO_BOT、IGNORE 或 SLEEP，禁止输出任何解释。\n"
        "- TO_BOT：用户在跟小灵聊天、提问、求助、倾诉、点歌、或顺着小灵上一句继续接话。\n"
        "- IGNORE：对旁边家人/朋友说话（如递东西、喊吃饭、看这个）、自言自语、电视/短视频/广告台词、或被背景噪声误识别成不通顺的碎语乱句（如“这下桥是有黑幅”“我的柴油级公用杯啊”）。\n"
        "- SLEEP：正在接打电话、告别离开或要求别打扰。\n"
        + strict_rule
    )
    user_prompt = (
        f"[环境] 说话人:{spk_desc} | 客厅雷达:{radar_desc} | 音量:{rms_desc}\n"
        f"[最近对话]\n{hist_txt}\n"
        f"[当前识别句] 「{text}」\n"
        "请只输出 TO_BOT、IGNORE 或 SLEEP："
    )

    payload: dict[str, Any] = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.0,
        "max_tokens": 12,
    }
    if "qianwenaiapi.com" in base_url or "dashscope" in base_url:
        payload["enable_thinking"] = False

    try:
        resp = await _get_http_client().post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
        )
        if resp.status_code != 200:
            return DDSDResult("TO_BOT", f"分类HTTP{resp.status_code}放行", "L2_http_fallback")
        data = resp.json()
        raw_out = (
            ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        ).strip().upper()
        if "SLEEP" in raw_out:
            return DDSDResult("SLEEP", "语义判为电话/离开", "L2_llm")
        if "IGNORE" in raw_out:
            return DDSDResult("IGNORE", "语义判为旁白/电视/碎语", "L2_llm")
        return DDSDResult("TO_BOT", "语义判为跟小灵对话", "L2_llm")
    except Exception:
        return DDSDResult("TO_BOT", "分类超时放行", "L2_timeout_open")


async def evaluate_device_directed(
    conn: Any,
    text: str,
    speaker_name: str | None = None,
    rms: int = 0,
    radar_override: dict[str, Any] | None = None,
) -> DDSDResult:
    """执行 3 层多模态 DDSD 门控，返回 TO_BOT / IGNORE / SLEEP。"""
    mode = get_ddsd_mode(conn)
    if mode == "off":
        conn._ddsd_ignore_streak = 0
        return DDSDResult("TO_BOT", "防插嘴已关闭", "L0_off", 0)

    t0 = time.monotonic()
    radar = radar_override if radar_override is not None else await _get_cached_radar_hint()

    l1 = _layer1_local_gate(conn, text, speaker_name, rms, mode, radar)
    res = l1 if l1 is not None else await _layer2_semantic_classify(conn, text, speaker_name, rms, mode, radar)
    res.latency_ms = int((time.monotonic() - t0) * 1000)

    if res.decision == "TO_BOT":
        conn._ddsd_ignore_streak = 0
        return res

    if res.decision == "IGNORE":
        streak = int(getattr(conn, "_ddsd_ignore_streak", 0)) + 1
        conn._ddsd_ignore_streak = streak
        sleep_limit = 2 if mode == "strict" else 3
        if streak >= sleep_limit:
            conn._ddsd_ignore_streak = 0
            return DDSDResult(
                "SLEEP",
                f"{res.reason}+连续{streak}次旁白自动回待命",
                res.layer,
                res.latency_ms,
            )
    else:
        conn._ddsd_ignore_streak = 0

    return res
