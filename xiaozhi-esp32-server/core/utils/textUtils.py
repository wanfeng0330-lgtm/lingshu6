from datetime import datetime
import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__

EMOJI_MAP = {
    "😂": "funny",
    "😭": "crying",
    "😠": "angry",
    "😔": "sad",
    "😍": "loving",
    "😲": "surprised",
    "😱": "shocked",
    "🤔": "thinking",
    "😌": "relaxed",
    "😴": "sleepy",
    "😜": "silly",
    "🙄": "confused",
    "😶": "neutral",
    "🙂": "happy",
    "😆": "laughing",
    "😳": "embarrassed",
    "😉": "winking",
    "😎": "cool",
    "🤤": "delicious",
    "😘": "kissy",
    "😏": "confident",
    "🎵": "music",
    "💊": "medicine",
    "🔍": "searching",
    "👋": "greeting",
    "🚨": "sos",
}

EMOTION_TO_EMOJI = {v: k for k, v in EMOJI_MAP.items()}
VALID_EMOTIONS = set(EMOTION_TO_EMOJI.keys())

EMOJI_RANGES = [
    (0x1F600, 0x1F64F),
    (0x1F300, 0x1F5FF),
    (0x1F680, 0x1F6FF),
    (0x1F900, 0x1F9FF),
    (0x1FA70, 0x1FAFF),
    (0x2600, 0x26FF),
    (0x2700, 0x27BF),
]

_EMO_TAG_RE = re.compile(r"\[(?:emo|emotion)\s*:\s*([a-z_]+)\s*\]", re.IGNORECASE)

# 中文语义情绪规则库（权重, 情绪名, 关键词列表）
# 让即使禁用了 emoji 输出的纯口语对话，也能高频精准触发 25+ 种生动表情与场景动画
_SEMANTIC_EMOTION_RULES: list[tuple[int, str, tuple[str, ...]]] = [
    (12, "sos", ("警报", "呼救", "紧急", "急救", "摔倒", "跌倒", "血氧偏低", "心率异常", "危险", "120")),
    (11, "medicine", ("吃药", "服药", "用药", "降压药", "降糖药", "吃过药", "复查", "按时吃", "药片", "提醒您吃")),
    (10, "music", ("这就给您放", "咱听听这首", "安排上《", "放首《", "播首歌", "放一首")),
    (10, "crying", ("呜呜", "想哭", "哭了", "太难过了", "心碎", "泪目", "绷不住了", "太委屈")),
    (10, "kissy", ("么么哒", "亲亲", "比心", "飞吻", "mua")),
    (9, "laughing", ("哈哈", "笑死", "笑抽", "捧腹", "乐死", "太搞笑", "太好笑", "逗乐", "咯咯")),
    (9, "funny", ("搞笑", "段子", "幽默", "滑稽", "笑话", "贫嘴", "逗趣", "乐呵")),
    (9, "angry", ("生气", "气死", "讨厌", "过分", "可恶", "哼", "烦死", "岂有此理", "气人", "太差劲", "欠收拾")),
    (9, "shocked", ("天哪", "天啊", "吓死", "吓一跳", "不敢相信", "震惊", "卧槽", "不得了", "太夸张")),
    (8, "surprised", ("哇塞", "哇", "哎哟", "真的吗", "真的假的", "没想到", "竟然", "居然", "太神奇", "厉害啊", "原来如此", "您猜怎么着")),
    (8, "loving", ("爱你", "想你", "暖心", "贴心", "心疼", "抱抱", "陪着您", "照顾好自己", "辛苦了", "真棒", "温暖", "多喝热水", "多喝温水", "惦记", "关怀")),
    (8, "delicious", ("好吃", "真香", "美味", "火锅", "烧烤", "奶茶", "饺子", "面条", "馋了", "美食", "喝粥", "煲汤", "食疗", "甜品", "晚饭", "早饭", "午饭")),
    (8, "sleepy", ("晚安", "好梦", "睡觉", "困了", "打哈欠", "熬夜", "早点睡", "犯困", "午睡", "夜深了", "歇会儿", "去睡吧", "拜拜")),
    (8, "embarrassed", ("害羞", "脸红", "过奖", "夸得我都", "尴尬", "不好意思啦", "怪不好意思", "羞羞")),
    (8, "confused", ("懵了", "奇怪", "困惑", "疑惑", "搞不懂", "不太明白", "啥意思", "咋回事", "咦", "摸不着头脑", "纳闷")),
    (7, "sad", ("抱歉", "不好意思", "遗憾", "可惜", "难受", "头疼", "头痛", "发烧", "感冒", "不舒服", "生病", "累了", "疲惫", "失落", "保重", "别难过", "消沉")),
    (7, "winking", ("悄悄", "小秘密", "懂你", "咱俩", "猜猜看", "卖个关子", "机灵", "聪明", "嘿嘿", "嘿")),
    (7, "silly", ("调皮", "搞怪", "逗你玩", "略略略", "耍宝", "顽皮", "淘气")),
    (7, "cool", ("牛啊", "牛掰", "绝了", "地道", "太酷", "帅气", "帅呆", "专业", "厉害", "安排", "搞定", "没毛病", "拉风")),
    (7, "confident", ("放心", "包在我身上", "小菜一碟", "当然", "必须的", "稳了", "肯定行", "没问题", "得嘞", "行嘞", "妥妥的")),
    (6, "thinking", ("想想", "思考", "分析", "查一下", "让我看看", "算一下", "原理", "因为", "首先", "其实", "一般来说", "建议", "需要注意", "气温", "天气", "新闻")),
    (6, "relaxed", ("放松", "舒服", "惬意", "慢慢来", "甭着急", "别着急", "喝杯茶", "散步", "深呼吸", "静心", "安神", "晴朗", "微风", "悠着点")),
    (6, "greeting", ("早上好", "早安", "欢迎回家", "回来了", "您好呀", "哈喽", "你好呀", "上午好", "下午好", "晚上好")),
    (5, "happy", ("开心", "高兴", "快乐", "太好了", "好嘞", "好呀", "不错", "棒极了", "祝您", "欢迎", "恭喜", "喜庆")),
]


def get_string_no_punctuation_or_emoji(s):
    """去除字符串首尾的空格、标点符号和表情符号"""
    s = _EMO_TAG_RE.sub("", s or "")
    chars = list(s)
    start = 0
    while start < len(chars) and is_punctuation_or_emoji(chars[start]):
        start += 1
    end = len(chars) - 1
    while end >= start and is_punctuation_or_emoji(chars[end]):
        end -= 1
    return "".join(chars[start : end + 1])


def is_punctuation_or_emoji(char):
    """检查字符是否为空格、指定标点或表情符号"""
    punctuation_set = {
        "，", ",", "。", ".", "！", "!", "“", "”", '"',
        "：", ":", "-", "－", "、", "[", "]", "【", "】",
    }
    if char.isspace() or char in punctuation_set:
        return True
    return is_emoji(char)


def infer_emotion_from_text(text: str, user_query: str = "") -> tuple[str, str]:
    """根据回复正文（+ 可选用户问句与时间段）零延迟推断生动情绪与图标。

    Returns:
        (emotion_name, emoji_char)
    """
    raw = (text or "").strip()
    if raw:
        # 1. 优先识别显式 emoji
        for char in raw:
            if char in EMOJI_MAP:
                emo = EMOJI_MAP[char]
                return emo, char
        # 2. 识别隐式 [emo:xxx] 标签
        m = _EMO_TAG_RE.search(raw)
        if m:
            tag = m.group(1).strip().lower()
            if tag in VALID_EMOTIONS:
                return tag, EMOTION_TO_EMOJI.get(tag, "🙂")

    # 3. 中文语义加权匹配（正文权重 x1.0，用户问句补充权重 x0.45）
    scores: dict[str, float] = {}
    q_raw = (user_query or "").strip()
    for weight, emo, keywords in _SEMANTIC_EMOTION_RULES:
        for kw in keywords:
            if raw and kw in raw:
                scores[emo] = scores.get(emo, 0.0) + weight
            if q_raw and kw in q_raw:
                scores[emo] = scores.get(emo, 0.0) + weight * 0.45

    if scores:
        best_emo = max(scores.items(), key=lambda kv: kv[1])[0]
        return best_emo, EMOTION_TO_EMOJI.get(best_emo, "🙂")

    # 4. 语气与时段自然兜底（不再千篇一律发 happy）
    hour = datetime.now().hour
    if "？" in raw or "?" in raw or raw.endswith(("吗", "呢", "嘛")):
        return "winking", EMOTION_TO_EMOJI["winking"]
    if "！" in raw or "!" in raw:
        return "happy", EMOTION_TO_EMOJI["happy"]
    if hour >= 22 or hour < 6:
        return "relaxed", EMOTION_TO_EMOJI["relaxed"]
    if len(raw) >= 28:
        return "confident", EMOTION_TO_EMOJI["confident"]
    return "happy", EMOTION_TO_EMOJI["happy"]


# 5 个扩展场景动作在老固件上的兼容兜底映射（老固件会切到兜底动图，新程序化活物固件会立刻切到专属场景动画）
_EXTENDED_SCENE_FALLBACK = {
    "music": "cool",
    "medicine": "loving",
    "searching": "thinking",
    "greeting": "happy",
    "sos": "shocked",
}


async def send_emotion(
    conn: "ConnectionHandler",
    emotion: str,
    emoji: str | None = None,
    force: bool = False,
) -> None:
    """直接向设备下发情绪/场景动画指令，带防抖去重与新旧固件双兼容。"""
    if conn is None or getattr(conn, "websocket", None) is None:
        return
    emo = (emotion or "neutral").strip().lower()
    if emo not in VALID_EMOTIONS:
        emo = "happy"
    cur_sid = getattr(conn, "sentence_id", None)
    if (
        not force
        and getattr(conn, "_last_sent_emotion", None) == emo
        and getattr(conn, "_last_sent_emotion_sid", None) == cur_sid
    ):
        return
    conn._last_sent_emotion = emo
    conn._last_sent_emotion_sid = cur_sid
    emj = emoji or EMOTION_TO_EMOJI.get(emo, "🙂")
    try:
        fb = _EXTENDED_SCENE_FALLBACK.get(emo)
        if fb:
            await conn.websocket.send(
                json.dumps(
                    {
                        "type": "llm",
                        "text": EMOTION_TO_EMOJI.get(fb, "🙂"),
                        "emotion": fb,
                        "session_id": conn.session_id,
                    },
                    ensure_ascii=False,
                )
            )
        await conn.websocket.send(
            json.dumps(
                {
                    "type": "llm",
                    "text": emj,
                    "emotion": emo,
                    "session_id": conn.session_id,
                },
                ensure_ascii=False,
            )
        )
    except Exception as e:
        conn.logger.bind(tag=TAG).warning(f"发送情绪表情失败({emo})，错误:{e}")


async def get_emotion(conn: "ConnectionHandler", text: str, user_query: str = "") -> str:
    """从文本内容智能推断情绪并推送给 ESP32-S3 屏幕。"""
    emotion, emoji = infer_emotion_from_text(text, user_query=user_query)
    await send_emotion(conn, emotion, emoji=emoji)
    return emotion


def is_emoji(char):
    """检查字符是否为emoji表情"""
    code_point = ord(char)
    return any(start <= code_point <= end for start, end in EMOJI_RANGES)


def check_emoji(text):
    """去除文本中的所有 emoji 表情与隐式 [emo:xxx] 标签，绝不流入 TTS 或字幕"""
    cleaned = _EMO_TAG_RE.sub("", text or "")
    return "".join(char for char in cleaned if not is_emoji(char) and char != "\n")
