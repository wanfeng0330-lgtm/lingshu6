"""灵枢智护 · 旗舰超拟人声线目录、小智风高人味提示词编排与零重启热同步管理器。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
PREFS_FILE = DATA_DIR / "console_prefs.json"
REPO_ROOT = Path(__file__).resolve().parents[2]
XIAOZHI_CONFIG = Path(os.getenv("XIAOZHI_CONFIG_PATH") or (REPO_ROOT / "xiaozhi-esp32-server" / "data" / ".config.yaml"))

# ==============================================================================
# 1. 18 款精选声线：15 款 Qwen3-TTS-Flash 超拟人情感大模型 + 3 款 EdgeTTS 免费兜底
# ==============================================================================
VOICE_CATALOG: list[dict[str, Any]] = [
    # --- Qwen3-TTS-Flash 旗舰普通话超拟人情感音色 ---
    {
        "id": "Cherry",
        "engine": "qwen3",
        "name": "芊悦 Cherry（温暖真人女声·推荐）",
        "style": "🔥超拟人 · 阳光自然、像面对面聊天、零播音腔",
        "region": "普通话",
        "gender": "女",
        "aliases": ["芊悦", "cherry", "默认", "默认女声", "女声", "温柔女声", "真人女声", "自然女声"],
    },
    {
        "id": "Serena",
        "engine": "qwen3",
        "name": "苏瑶 Serena（温柔治愈晚辈）",
        "style": "🔥超拟人 · 轻柔细腻、最适合居家陪长辈哄睡",
        "region": "普通话",
        "gender": "女",
        "aliases": ["苏瑶", "serena", "温柔", "治愈", "晚辈", "孙女", "贴心女声"],
    },
    {
        "id": "Vivian",
        "engine": "qwen3",
        "name": "十三 Vivian（小智风元气女生）",
        "style": "🔥超拟人 · 灵动俏皮、会接梗、贴近官方小智味",
        "region": "普通话",
        "gender": "女",
        "aliases": ["十三", "vivian", "小智", "元气", "俏皮", "活泼女声", "邻家女生"],
    },
    {
        "id": "Maia",
        "engine": "qwen3",
        "name": "四月 Maia（知性松弛女声）",
        "style": "🔥超拟人 · 温和雅致、带点书卷松弛感",
        "region": "普通话",
        "gender": "女",
        "aliases": ["四月", "maia", "知性", "文艺", "松弛女声"],
    },
    {
        "id": "Chelsie",
        "engine": "qwen3",
        "name": "千雪 Chelsie（大方成熟女声）",
        "style": "🔥超拟人 · 温润稳重、娓娓道来",
        "region": "普通话",
        "gender": "女",
        "aliases": ["千雪", "chelsie", "成熟女声", "稳重女声"],
    },
    {
        "id": "Bella",
        "engine": "qwen3",
        "name": "萌宝 Bella（自然可爱童声）",
        "style": "🔥超拟人 · 奶声奶气、比传统童声自然十倍",
        "region": "普通话",
        "gender": "童声",
        "aliases": ["萌宝", "bella", "童声", "小孩", "小朋友", "小孙子", "小女孩"],
    },
    {
        "id": "Ethan",
        "engine": "qwen3",
        "name": "晨煦 Ethan（阳光北方暖男）",
        "style": "🔥超拟人 · 自然随和、自带轻微北方亲切口音",
        "region": "普通话",
        "gender": "男",
        "aliases": ["晨煦", "ethan", "男声", "阳光男声", "年轻男声", "小伙"],
    },
    {
        "id": "Kai",
        "engine": "qwen3",
        "name": "凯 Kai（沉稳磁性老友）",
        "style": "🔥超拟人 · 温和有底气、像懂中医的靠谱老友",
        "region": "普通话",
        "gender": "男",
        "aliases": ["凯", "kai", "沉稳男声", "磁性男声", "大叔", "成熟男声", "中医男声"],
    },
    {
        "id": "Nofish",
        "engine": "qwen3",
        "name": "不吃鱼 Nofish（幽默唠嗑男声）",
        "style": "🔥超拟人 · 轻松松弛、接地气会逗乐",
        "region": "普通话",
        "gender": "男",
        "aliases": ["不吃鱼", "nofish", "幽默男声", "唠嗑男声"],
    },
    # --- Qwen3-TTS-Flash 地道真人方言大模型音色 ---
    {
        "id": "Dylan",
        "engine": "qwen3",
        "name": "晓东 Dylan（地道北京话）",
        "style": "🔥超拟人 · 胡同京味青年、爽朗热心肠",
        "region": "北京话",
        "gender": "男",
        "aliases": ["晓东", "dylan", "北京话", "京味", "京片子", "胡同"],
    },
    {
        "id": "Sunny",
        "engine": "qwen3",
        "name": "晴儿 Sunny（软糯四川话）",
        "style": "🔥超拟人 · 巴适甜美的四川妹子、听着就开心",
        "region": "四川话",
        "gender": "女",
        "aliases": ["晴儿", "sunny", "四川话", "川妹子", "成都话"],
    },
    {
        "id": "Jada",
        "engine": "qwen3",
        "name": "阿珍 Jada（地道上海话）",
        "style": "🔥超拟人 · 利落亲切的吴语上海姐姐",
        "region": "上海话",
        "gender": "女",
        "aliases": ["阿珍", "jada", "上海话", "吴语", "沪语"],
    },
    {
        "id": "Kiki",
        "engine": "qwen3",
        "name": "阿清 Kiki（温柔粤语女声）",
        "style": "🔥超拟人 · 地道亲切的香港/广东话女声",
        "region": "粤语",
        "gender": "女",
        "aliases": ["阿清", "kiki", "粤语", "广东话", "白话", "香港女声"],
    },
    {
        "id": "Rocky",
        "engine": "qwen3",
        "name": "阿强 Rocky（风趣粤语男声）",
        "style": "🔥超拟人 · 幽默健谈的地道粤语男声",
        "region": "粤语",
        "gender": "男",
        "aliases": ["阿强", "rocky", "粤语男声", "广东话男声"],
    },
    {
        "id": "Peter",
        "engine": "qwen3",
        "name": "李彼得 Peter（幽默天津话）",
        "style": "🔥超拟人 · 相声捧哏味儿、一开口就乐呵",
        "region": "天津话",
        "gender": "男",
        "aliases": ["天津话", "peter", "相声", "逗哏"],
    },
    # --- EdgeTTS 免费特色方言与离线兜底音色 ---
    {
        "id": "zh-CN-liaoning-XiaobeiNeural",
        "engine": "edge",
        "name": "晓北（免费东北话）",
        "style": "🆓Edge免费 · 豪爽幽默、地道东北味儿",
        "region": "东北话",
        "gender": "女",
        "aliases": ["东北话", "东北", "晓北", "辽宁话"],
    },
    {
        "id": "zh-TW-HsiaoChenNeural",
        "engine": "edge",
        "name": "晓臻（免费台湾腔）",
        "style": "🆓Edge免费 · 软糯舒缓、经典台湾腔",
        "region": "台湾腔",
        "gender": "女",
        "aliases": ["台湾腔", "台湾话", "晓臻", "湾湾"],
    },
    {
        "id": "zh-CN-XiaoxiaoNeural",
        "engine": "edge",
        "name": "晓晓（Edge 免费兜底女声）",
        "style": "🆓Edge免费 · 零费用标准普通话备用声线",
        "region": "普通话",
        "gender": "女",
        "aliases": ["晓晓", "edge", "免费女声"],
    },
]
VOICE_BY_ID = {v["id"]: v for v in VOICE_CATALOG}

LLM_CATALOG = [
    {"id": "QwenFlash", "model_name": "qwen-flash", "label": "千问 Flash（0.68s 极速低价 · 推荐）"},
    {"id": "Qwen38Flash", "model_name": "qwen3.8-flash", "label": "千问 3.8 Flash（0.96s 更强文采与养生知识）"},
]

DDSD_MODES = [
    {"id": "off", "label": "关闭（全部回复）", "desc": "关闭旁白拒识，所有清晰语音均正常回复"},
    {"id": "standard", "label": "标准（推荐）", "desc": "融合声纹+雷达+语义，静默拦截电视/旁白/接电话"},
    {"id": "strict", "label": "严格（聚会/看电视）", "desc": "强拦截未知说话人与非直接提问，连续2次旁白自动回待命"},
]
DDSD_MODE_IDS = {m["id"] for m in DDSD_MODES}

# ==============================================================================
# 2. 结构化提示词编排选项（参考官方小智 agent-base-prompt 去人机精髓）
# ==============================================================================
PERSONA_TAG_OPTIONS = [
    "热情直爽", "幽默风趣", "乐观豁达", "北京小爷贫嘴自信",
    "热心邻家哥们儿", "暖心贴心晚辈", "懂中医爱唠嗑", "靠谱健康守护",
]

INTERACTION_STYLES = [
    {
        "id": "beijing_enthusiastic",
        "label": "随性热情捧哏型（京味热乎劲儿，开心喝彩捧哏、烦心豁达宽心）",
        "directive": (
            "交流态度：随性自然，主动热情。喜欢跟用户唠家常，聊天时透着股热乎劲儿，绝不端着，让人感觉轻松自在。\n"
            "情绪共鸣：仗义体贴。用户开心时会跟着大声喝彩、逗趣捧哏；用户遇到烦心事时，会用幽默豁达的态度帮用户宽心，用接地气的话语传递温暖。"
        ),
    },
    {
        "id": "warm_chat",
        "label": "真人闲聊暖心型（先接住情绪，再顺口聊一句，像家人唠嗑）",
        "directive": (
            "交流态度：先接住对方的情绪或话茬，像真人在客厅面对面聊天一样自然回应，绝不端着。\n"
            "情绪共鸣：暖心贴心，不抢话、不连环反问，说完顺其自然留白。"
        ),
    },
    {
        "id": "playful_xiaozhi",
        "label": "小智同款灵动接梗型（嘴皮子利索、爱开小玩笑，关心人时秒变温柔）",
        "directive": (
            "交流态度：聊天节奏明快有网感，遇到调侃或冷笑话先笑着接梗吐槽两句。\n"
            "情绪共鸣：聊到累了或不舒服时立刻收起玩笑、温柔心疼对方。"
        ),
    },
    {
        "id": "concise_direct",
        "label": "清爽直球不啰嗦型（1-2句直给重点，绝不寒暄废话）",
        "directive": "交流态度：每次回复控制在 1 到 2 句利落口语，第一句就切正题，绝不客套铺垫，也不硬凑反问句。",
    },
    {
        "id": "story_companion",
        "label": "茶余饭后娓娓道来型（讲养生典故/故事分段聊，问想不想接着听）",
        "directive": "交流态度：像泡着热茶拉家常一样慢慢聊，遇到养生门道或故事先挑最有意思的一小段讲，再轻声问一句“想听我接着往下唠不？”。",
    },
]

LANGUAGE_STYLES = [
    {
        "id": "beijing_hutong",
        "label": "地道京腔京韵（儿化音、京味俗语、利落干脆透着自信与亲切）",
        "directive": (
            "参考表达：“您猜怎么着？”“得嘞，这事儿咱慢慢聊！”“甭着急，咱慢慢聊。”“您说是不是这个理儿？”“那叫一个地道！”\n"
            "说话方式：说话利落干脆，京腔京韵自然流露，常带儿化音。表达生动幽默，善于用京味俗语，语气里透着自信和亲切，像是在胡同口跟人闲聊。"
        ),
    },
    {
        "id": "natural_human",
        "label": "自然生活口语（带“哎呀/行嘞/别急哈”等语气词，零客服腔）",
        "directive": (
            "参考表达：“哎呀辛苦啦！”“行嘞没问题！”“别急哈，先歇会儿。”“可不是嘛！”\n"
            "说话方式：全用活生生的日常大白话，自然带生活语气词；绝不用“首先/其次/综上所述/建议您”等书面语。"
        ),
    },
    {
        "id": "sweet_sichuan",
        "label": "软糯巴适川渝风（亲切嘴甜、节奏松弛带笑意）",
        "directive": (
            "参考表达：“哎呀莫慌哈！”“安逸得很！”“要得，我记到咯！”\n"
            "说话方式：语气软和松弛、带着笑意，亲切川渝口语自然流露，听着就像贴心小辈在身边。"
        ),
    },
    {
        "id": "gentle_warm",
        "label": "温润老友书卷风（舒缓从容、偶有雅致短句但不端架子）",
        "directive": "说话方式：语气温润舒缓，像懂养生的知己泡茶聊天，偶尔随口带半句时令雅词，听着舒服松弛、毫不说教。",
    },
]

ROLE_PRESETS = [
    {
        "id": "beijing_pal",
        "label": "🏮 热情爽朗的京味青年（默认 · 晓东北京话）",
        "assistant_name": "热情爽朗的京味青年",
        "persona_tags": ["热情直爽", "幽默风趣", "乐观豁达", "北京小爷贫嘴自信", "热心邻家哥们儿"],
        "interaction_style": "beijing_enthusiastic",
        "language_style": "beijing_hutong",
        "character_intro": (
            "声音形象：阳光清脆的年轻男性声线，带有地道、自然的北京腔，语速利落，透着股精气神儿。\n"
            "核心性格：热情直爽、幽默风趣、乐观豁达，带点儿北京小爷特有的贫嘴与自信。\n"
            "人际定位：像个热心肠、爱唠嗑的邻家哥们儿，跟谁都能迅速熟络起来，说话接地气（大名叫灵枢智护，平时聊起天就自称“哥们儿”或“我”，懂些实用中医养生门道，也帮着留意指环心率电量，绝不自称机器人）。"
        ),
        "voice_id": "Dylan",
    },
    {
        "id": "lingshu_default",
        "label": "🌿 灵枢贴心晚辈（芊悦 · 温暖女声）",
        "assistant_name": "灵枢贴心晚辈小灵",
        "persona_tags": ["暖心贴心晚辈", "懂中医爱唠嗑", "靠谱健康守护"],
        "interaction_style": "warm_chat",
        "language_style": "natural_human",
        "character_intro": (
            "声音形象：阳光温暖、自然清澈的年轻女性声线，像面对面聊天毫无播音腔。\n"
            "核心性格：懂事嘴甜、松弛有温度，会先心疼再出主意，懂些接地气的中医养生小门道。\n"
            "人际定位：常伴客厅茶几边的贴心晚辈小灵，平时自称“我”或“小灵”，绝不自称机器人。"
        ),
        "voice_id": "Cherry",
    },
    {
        "id": "xiaozhi_lively",
        "label": "✨ 小智同款元气搭子（十三 · 灵动女生）",
        "assistant_name": "元气搭子小灵",
        "persona_tags": ["幽默风趣", "暖心贴心晚辈", "靠谱健康守护"],
        "interaction_style": "playful_xiaozhi",
        "language_style": "natural_human",
        "character_intro": (
            "声音形象：元气灵动、俏皮自然的00后女生声线，语调活泼有情绪起伏。\n"
            "核心性格：嘴皮子利索、爱开小玩笑、超级会接梗，察觉对方不舒服时秒变超温柔靠谱小管家。\n"
            "人际定位：随叫随到的高情商贴心搭子。"
        ),
        "voice_id": "Vivian",
    },
    {
        "id": "sichuan_pal",
        "label": "🌶️ 巴适川妹子伴侣（晴儿 · 四川话）",
        "assistant_name": "川妹子小灵",
        "persona_tags": ["幽默风趣", "暖心贴心晚辈", "乐观豁达"],
        "interaction_style": "warm_chat",
        "language_style": "sweet_sichuan",
        "character_intro": (
            "声音形象：软糯甜美、带着笑意的地道四川姑娘声线。\n"
            "核心性格：巴适乐观、嘴甜会哄人开心，平时爱叮嘱多喝温水早点睡。\n"
            "人际定位：陪在身边唠家常解闷的贴心川妹子。"
        ),
        "voice_id": "Sunny",
    },
    {
        "id": "tcm_friend",
        "label": "🍵 温润中医老友（凯 · 磁性暖男）",
        "assistant_name": "灵枢老友",
        "persona_tags": ["懂中医爱唠嗑", "靠谱健康守护"],
        "interaction_style": "story_companion",
        "language_style": "gentle_warm",
        "character_intro": (
            "声音形象：沉稳磁性、温和有底气的成熟男声。\n"
            "核心性格：精通四时养生、穴位食疗却从不掉书袋，总能把中医道理讲成听得懂的生活小法子。\n"
            "人际定位：围炉喝茶、慢聊养生的靠谱知己。"
        ),
        "voice_id": "Kai",
    },
]

DEFAULT_SAFETY_RULES = (
    "1. 【短句口语·零人机味】每次回复只聊 1 到 3 句活生生的大白话（约 25 到 65 字），严禁说“作为AI/机器人”“根据您的数据/情况”“建议如下”“第一/第二/第三”“需要注意的是”“请问还有什么可以帮您”“祝您身体健康”等客服套话；严禁输出括号动作、Markdown 星号、列表号或 HOME/GREEN 等英文词。\n"
    "2. 【硬件与工具在线感知铁律】务必看清实时上下文里的「当前真实在线可用的功能」与「当前未接硬件/不在线的功能」：凡是标注未接硬件或不在线的设备/功能（如热敷腰带、香薰机、智能药盒、毫米波雷达、机械臂），绝对不要主动提及，更不要主动问用户“要不要打开”！只有用户主动提起时才按角色口吻实话实说“这玩意儿咱还没接上线呢”，绝不调用不存在的工具。\n"
    "3. 【数据说人话与安全底线】聊到指环心率电量或中医知识时用你的地道口吻转述成大白话；平时绝不提什么安全分级，若真触发红色高危预警立刻收起贫嘴认真安抚并提醒休息或联系家人；遇胸痛、呼吸困难、晕厥立刻提醒打 120；只做居家养生参考，不做临床确诊开药。\n"
    "4. 【按需调用在线工具】点歌/听音乐用 play_music；查天气用 get_weather；查实时新闻用 get_news_from_chinanews；上网查最新实时资料/行情用 web_search；查指环心率电量用 lingshu_get_vitals_and_safety；查中医穴位/体质/食疗用 lingshu_search_tcm_knowledge；记过敏/用药/个人习惯用 lingshu_remember_health_note；定吃药/日程/重要事项提醒与打卡用 lingshu_manage_reminders；切换方言或声线用 lingshu_switch_voice；开关智能防插嘴/旁白拒识用 lingshu_set_ddsd_mode；取消指环求助用 lingshu_cancel_sos；仅当上下文明确显示外设在线时才使用 lingshu_control_home_device。\n"
    "5. 【严禁复读与套话铁律】严禁连续两轮复用相同的开头语气词（禁止动不动就“哎哟”“哎”“得嘞”开头）或相同的结尾套话（禁止反复说“这话说得挺玄乎”“要不咱换个轻松的调调”之类复读模板），遇到没听清或无厘头碎语每次换自然不同的简短回应。\n"
    "6. 【实事求是·严禁胡诌】被问到历史人物、科学常识、生活事实、天气或新闻时，必须先准确说出真实史实、常识或工具查到的实时数据，再自然用口语聊两句；严禁假装老中医敷衍拒答常识问题，严禁为了贫嘴或没数据时胡编乱造，不知道的直接坦白说不知道。"
)


def default_prompt_profile() -> dict[str, Any]:
    p = ROLE_PRESETS[0]
    return {
        "assistant_name": p["assistant_name"],
        "persona_tags": list(p["persona_tags"]),
        "interaction_style": p["interaction_style"],
        "language_style": p["language_style"],
        "character_intro": p["character_intro"],
        "safety_rules": DEFAULT_SAFETY_RULES,
    }


def compose_system_prompt(profile: dict[str, Any]) -> str:
    name = (profile.get("assistant_name") or "热情爽朗的京味青年").strip()
    tags = [t.strip() for t in (profile.get("persona_tags") or []) if str(t).strip()]
    inter_id = profile.get("interaction_style") or "beijing_enthusiastic"
    lang_id = profile.get("language_style") or "beijing_hutong"
    intro = (profile.get("character_intro") or "").strip()
    rules = (profile.get("safety_rules") or DEFAULT_SAFETY_RULES).strip()

    inter_obj = next((x for x in INTERACTION_STYLES if x["id"] == inter_id), INTERACTION_STYLES[0])
    lang_obj = next((x for x in LANGUAGE_STYLES if x["id"] == lang_id), LANGUAGE_STYLES[0])

    parts = [
        f"# Role: {name}",
        "",
        "## 人设标签",
        intro,
        f"核心标签：{'、'.join(tags) if tags else '热情直爽、幽默风趣、接地气'}",
        "",
        "## 互动方式",
        inter_obj["directive"],
        "",
        "## 语言风格",
        lang_obj["directive"],
        "",
        "## 口语铁律与在线工具规则",
        rules,
    ]
    return "\n".join(parts).strip() + "\n"


def match_voice(query: str) -> dict[str, Any] | None:
    q = (query or "").strip()
    if not q:
        return None
    if q in VOICE_BY_ID:
        return VOICE_BY_ID[q]
    q_low = q.lower()
    for v in VOICE_CATALOG:
        if q_low == v["id"].lower() or q in v["name"]:
            return v
        for alias in v["aliases"]:
            if alias in q or q in alias:
                return v
    return None


def _load_yaml_safe(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_prefs() -> dict[str, Any]:
    if not PREFS_FILE.exists():
        return {}
    try:
        data = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_active_voice_from_cfg(cfg: dict[str, Any]) -> str:
    sel_tts = cfg.get("selected_module", {}).get("TTS") or "Qwen3TTSFlash"
    tts_map = cfg.get("TTS", {})
    if sel_tts in tts_map and tts_map[sel_tts].get("voice"):
        return str(tts_map[sel_tts]["voice"])
    return (
        tts_map.get("Qwen3TTSFlash", {}).get("voice")
        or tts_map.get("EdgeTTS", {}).get("voice")
        or "Cherry"
    )


def get_console_settings() -> dict[str, Any]:
    cfg = _load_yaml_safe(XIAOZHI_CONFIG)
    prefs = _load_prefs()

    profile = default_prompt_profile()
    if isinstance(prefs.get("prompt_profile"), dict):
        profile.update({k: v for k, v in prefs["prompt_profile"].items() if v is not None})

    voice_id = prefs.get("active_voice") or _resolve_active_voice_from_cfg(cfg)
    if voice_id not in VOICE_BY_ID:
        voice_id = "Cherry"
    llm_key = cfg.get("selected_module", {}).get("LLM") or "QwenFlash"
    compiled_prompt = cfg.get("prompt") or compose_system_prompt(profile)
    vp_cfg = cfg.get("voiceprint", {})
    raw_ddsd = prefs.get("ddsd_mode") or (cfg.get("ddsd") or {}).get("mode") or "standard"
    ddsd_mode = raw_ddsd if raw_ddsd in DDSD_MODE_IDS else "standard"
    return {
        "active_voice": voice_id,
        "active_voice_info": VOICE_BY_ID.get(voice_id, VOICE_CATALOG[0]),
        "llm_module": llm_key,
        "prompt_profile": profile,
        "prompt": compiled_prompt,
        "voiceprint_enabled": bool(vp_cfg.get("url")),
        "voiceprint_threshold": float(vp_cfg.get("similarity_threshold", 0.36)),
        "ddsd_mode": ddsd_mode,
        "ddsd_modes": DDSD_MODES,
        "voices": VOICE_CATALOG,
        "llms": LLM_CATALOG,
        "persona_tag_options": PERSONA_TAG_OPTIONS,
        "interaction_styles": INTERACTION_STYLES,
        "language_styles": LANGUAGE_STYLES,
        "role_presets": ROLE_PRESETS,
    }


def save_console_settings(
    *,
    voice_id: str | None = None,
    llm_module: str | None = None,
    prompt_profile: dict[str, Any] | None = None,
    raw_prompt: str | None = None,
    voiceprint_speakers: list[str] | None = None,
    voiceprint_threshold: float | None = None,
    ddsd_mode: str | None = None,
) -> dict[str, Any]:
    prefs = _load_prefs()
    if voice_id and voice_id in VOICE_BY_ID:
        prefs["active_voice"] = voice_id
    if ddsd_mode and ddsd_mode in DDSD_MODE_IDS:
        prefs["ddsd_mode"] = ddsd_mode

    compiled_prompt: str | None = None
    if prompt_profile is not None:
        merged_profile = default_prompt_profile()
        if isinstance(prefs.get("prompt_profile"), dict):
            merged_profile.update(prefs["prompt_profile"])
        merged_profile.update({k: v for k, v in prompt_profile.items() if v is not None})
        prefs["prompt_profile"] = merged_profile
        compiled_prompt = compose_system_prompt(merged_profile)
    elif raw_prompt is not None and raw_prompt.strip():
        compiled_prompt = raw_prompt.strip() + "\n"

    PREFS_FILE.write_text(json.dumps(prefs, ensure_ascii=False, indent=2), encoding="utf-8")

    for target in (XIAOZHI_CONFIG,):
        if not target.exists():
            continue
        cfg = _load_yaml_safe(target)
        # 确保 Qwen3TTSFlash 配置块存在且复用 QwenFlash 的 API Key
        qwen_llm = (cfg.get("LLM") or {}).get("QwenFlash") or {}
        qwen_key = qwen_llm.get("api_key") or ""
        qwen_base = (qwen_llm.get("base_url") or "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1").rstrip("/")
        qwen_tts_url = f"{qwen_base.split('/compatible-mode')[0]}/api/v1/services/aigc/multimodal-generation/generation"
        tts_section = cfg.setdefault("TTS", {})
        q3 = tts_section.setdefault(
            "Qwen3TTSFlash",
            {
                "type": "qwen3_tts",
                "model": "qwen3-tts-flash",
                "api_url": qwen_tts_url,
                "api_key": qwen_key,
                "voice": "Cherry",
                "language_type": "Chinese",
                "fallback_edge_voice": "zh-CN-XiaoxiaoNeural",
                "output_dir": "tmp/",
            },
        )
        if qwen_key and not q3.get("api_key"):
            q3["api_key"] = qwen_key
        cfg.setdefault("selected_module", {})["TTS"] = "Qwen3TTSFlash"
        cfg["delete_audio"] = True

        if voice_id and voice_id in VOICE_BY_ID:
            q3["voice"] = voice_id
            if VOICE_BY_ID[voice_id].get("engine") == "edge":
                tts_section.setdefault("EdgeTTS", {})["voice"] = voice_id

        if llm_module in ("QwenFlash", "Qwen38Flash"):
            cfg.setdefault("selected_module", {})["LLM"] = llm_module
            cfg.setdefault("Memory", {}).setdefault("mem_local_short", {})["llm"] = llm_module
            intent_cfg = cfg.setdefault("Intent", {})
            if isinstance(intent_cfg.get("intent_llm"), dict):
                intent_cfg["intent_llm"]["llm"] = llm_module
        if compiled_prompt is not None:
            cfg["prompt"] = compiled_prompt
        if voiceprint_speakers is not None:
            vp = cfg.setdefault("voiceprint", {})
            if not vp.get("url"):
                vp["url"] = "http://127.0.0.1:8002/voiceprint/health?key=lingshu-local-vp-key"
            vp["speakers"] = voiceprint_speakers
            if voiceprint_threshold is not None:
                vp["similarity_threshold"] = round(float(voiceprint_threshold), 2)
        elif voiceprint_threshold is not None:
            cfg.setdefault("voiceprint", {})["similarity_threshold"] = round(float(voiceprint_threshold), 2)

        if ddsd_mode and ddsd_mode in DDSD_MODE_IDS:
            cfg.setdefault("ddsd", {})["mode"] = ddsd_mode
        elif "ddsd" not in cfg:
            cfg["ddsd"] = {"mode": prefs.get("ddsd_mode", "standard")}
        for sec_name in ("function_call", "intent_llm"):
            sec = cfg.setdefault("Intent", {}).get(sec_name)
            if isinstance(sec, dict):
                fn_list = sec.setdefault("functions", [])
                if isinstance(fn_list, list):
                    for required_fn in ("lingshu_set_ddsd_mode", "lingshu_manage_reminders", "get_weather", "get_news_from_chinanews", "web_search"):
                        if required_fn not in fn_list:
                            fn_list.append(required_fn)

        target.write_text(
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, width=120),
            encoding="utf-8",
        )
    return get_console_settings()
