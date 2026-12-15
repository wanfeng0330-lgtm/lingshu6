"""灵枢智护原生 Python 插件集（共 7 个核心工具，直接运行在 xinnan-tech/xiaozhi-esp32-server 内）。

包含：
1. lingshu_get_vitals_and_safety  : 查指环心率/血氧/归家、雷达久坐与 RASC 2.0 安全分级
2. lingshu_control_home_device    : 控热敷腰带/香薰机/智能药盒打卡（强制 RASC 2.0 护栏校验）
3. lingshu_trigger_emergency_stop : 紧急停止理疗机械臂与热敷外设
4. lingshu_cancel_sos             : 取消指环 10 秒防误报倒计时
5. lingshu_search_tcm_knowledge   : 检索本地开源中医穴位/九种体质/食疗药膳/慢病安全知识库 RAG
6. lingshu_remember_health_note   : 语音主动写入长期健康记忆（过敏/用药/体质/生活习惯）
7. lingshu_switch_voice           : 一句话实时热切换多种中文及方言声线（零断连）
"""

from __future__ import annotations

import os
import httpx

EDGE_HUB_URL = os.getenv("LINGSHU_EDGE_HUB_URL", "http://127.0.0.1:8002").rstrip("/")

def _service_headers() -> dict[str, str]:
    token = os.getenv("LINGSHU_SERVICE_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


try:
    from plugins_func.register import register_function, ToolType, ActionResponse, Action
except ImportError:
    class ToolType:
        SYSTEM_CTL = "SYSTEM_CTL"
        IOT_CTL = "IOT_CTL"

    class Action:
        REQLLM = "REQLLM"
        RESPONSE = "RESPONSE"

    class ActionResponse:
        def __init__(self, action, result=None, response=None):
            self.action = action
            self.result = result
            self.response = response

    def register_function(name, desc, tool_type=None):
        def _decorator(fn):
            fn._registered_meta = {"name": name, "desc": desc, "type": tool_type}
            return fn
        return _decorator


GET_VITALS_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_get_vitals_and_safety",
        "description": "查询老人当前 QRing 智能指环的实时心率、血氧、归家状态，以及 24GHz 雷达久坐时长和 RASC 2.0 安全评级。",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

CONTROL_DEVICE_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_control_home_device",
        "description": "仅当上下文明确显示对应居家外设（热敷腰带 heating_belt、香薰机 diffuser、智能药盒 pillbox）已接入在线时，用于控制开关或服药打卡；若外设不在线，切勿主动推荐或调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "device": {
                    "type": "string",
                    "enum": ["heating_belt", "diffuser", "pillbox"],
                    "description": "目标设备：heating_belt(热敷腰带) / diffuser(香薰机) / pillbox(智能药盒)",
                },
                "action": {
                    "type": "string",
                    "enum": ["on", "off", "set_temp", "mark_taken"],
                    "description": "开启、关闭、设置热敷温度或记录已服药。",
                },
                "temp_c": {
                    "type": "integer",
                    "description": "热敷目标温度（38~46℃），开启时可选，调温时必填。",
                },
            },
            "required": ["device", "action"],
        },
    },
}

ESTOP_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_trigger_emergency_stop",
        "description": "当老人喊“停下/急停/不舒服/太烫了”时，立刻紧急停止所有理疗机械臂与热敷外设。",
        "parameters": {
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "触发急停的原因简述"}},
            "required": ["reason"],
        },
    },
}

CANCEL_SOS_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_cancel_sos",
        "description": "当老人在指环求助 10 秒倒计时内说“取消/误碰了/没事”时，取消本次紧急呼救并恢复暖白光环。",
        "parameters": {
            "type": "object",
            "properties": {"reason": {"type": "string", "description": "取消原因"}},
            "required": [],
        },
    },
}

SEARCH_TCM_KB_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_search_tcm_knowledge",
        "description": "检索本地中医养生与慢病康养知识库（包含穴位保健、九种中医体质调理、药膳食疗、中药草本、高血压/糖尿病/失眠/肩颈腰背调理与安全红线）。当用户询问中医养生、按什么穴位、什么体质怎么调理、吃什么食疗、某种慢病能否热敷按摩时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索关键词或问题，例如“失眠按什么穴位”“阳虚体质食疗”“高血压热敷禁忌”",
                }
            },
            "required": ["query"],
        },
    },
}

REMEMBER_NOTE_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_remember_health_note",
        "description": "管理用户的分层健康记忆（严格区分长期重要记忆与短期临时记忆）：1) 当用户明确要求记住长期信息（过敏史、长期服药、慢病、体质、喜好、家人称呼）或记录短期不适（今天头疼/感冒）时，action='save'；2) 当用户告知之前的临时症状已经好了（如“不头疼了”“早好了”“感冒好了”“不疼了”）或要求删除/忘掉某条记忆时，必须调用 action='delete' 立刻清除对应记忆！",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["save", "delete"],
                    "description": "动作：save(保存/更新记忆，默认) 或 delete(删除已好转的短期症状或指定记忆)",
                },
                "content": {"type": "string", "description": "要记住的内容（save时）或要删除的症状/关键词（delete时，如'头疼'、'感冒'）"},
                "tier": {
                    "type": "string",
                    "enum": ["long_term", "short_term"],
                    "description": "记忆层级：重要且长期的信息填 long_term，临时身体不适或近期动态填 short_term",
                },
                "kind": {
                    "type": "string",
                    "enum": ["allergy", "medication", "constitution", "condition", "symptom", "preference", "family", "fact"],
                    "description": "记忆分类：allergy(过敏禁忌)/medication(用药)/constitution(体质)/condition(慢病)/symptom(临时不适)/preference(习惯偏好)/family(家属)/fact(其他)",
                },
            },
            "required": ["content"],
        },
    },
}

SWITCH_VOICE_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_switch_voice",
        "description": "当用户要求切换语音声线、音色或方言时调用（支持：北京话晓东、四川话晴儿、上海话阿珍、粤语阿清/阿强、天津话、东北话、台湾腔，以及普通话芊悦、苏瑶、十三、四月、千雪、萌宝童声、晨煦、凯、不吃鱼）。",
        "parameters": {
            "type": "object",
            "properties": {
                "voice_name": {
                    "type": "string",
                    "description": "用户想要切换的目标声线或方言名称，例如“北京话”“四川话”“上海话”“粤语”“天津话”“东北话”“台湾腔”“芊悦”“十三”“凯”",
                }
            },
            "required": ["voice_name"],
        },
    },
}

SET_DDSD_MODE_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_set_ddsd_mode",
        "description": "当用户要求开启、关闭、调严格/标准或查询“智能防插嘴 / 旁白拒识”模式时调用（让小灵在连续对话时自动忽略电视声音或旁边人的聊天，不乱插话）。",
        "parameters": {
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["off", "standard", "strict", "query"],
                    "description": "目标动作：off(关闭)、standard(标准，推荐日常使用)、strict(严格，看电视或人多聚会时防误触)、query(查询当前开启状态)",
                }
            },
            "required": ["mode"],
        },
    },
}

MANAGE_REMINDERS_DESC = {
    "type": "function",
    "function": {
        "name": "lingshu_manage_reminders",
        "description": "管理老人的定时吃药提醒、健康测量、复诊预约或任意重要生活待办（如“每天早上8点提醒我吃降压药”“20分钟后提醒我关火”“明天下午3点去医院复查”“我吃过药了/办完了”“我今天还有啥提醒”“取消吃药提醒”）。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "list", "ack", "delete"],
                    "description": "动作类型：create(新建提醒)、list(查询今日提醒与服药打卡)、ack(确认已服药/已完成提醒)、delete(取消删除提醒)",
                },
                "title": {
                    "type": "string",
                    "description": "提醒标题或要删除/确认的关键词，例如“吃降压药”“关火”“测血压”“医院复查”",
                },
                "remind_time": {
                    "type": "string",
                    "description": "24小时制提醒时刻 HH:MM，例如“08:00”“15:30”（使用 delay_minutes 倒计时可留空）",
                },
                "delay_minutes": {
                    "type": "integer",
                    "description": "相对当前时间多少分钟后提醒（例如“20分钟后提醒我关火”填 20）",
                },
                "repeat_type": {
                    "type": "string",
                    "enum": ["daily", "once", "workdays", "weekends"],
                    "description": "重复周期：每天填 daily，一次性填 once，工作日填 workdays，周末填 weekends",
                },
                "remind_date": {
                    "type": "string",
                    "description": "一次性提醒日期（YYYY-MM-DD 或 today/tomorrow，可留空自动推算）",
                },
                "category": {
                    "type": "string",
                    "enum": ["medication", "health_check", "appointment", "life", "custom"],
                    "description": "分类：吃药填 medication，测血压/喝水填 health_check，看病复查填 appointment，日常要事填 life",
                },
                "content": {
                    "type": "string",
                    "description": "备注/剂量说明，如“饭后一片”“记得带医保卡”",
                },
            },
            "required": ["action"],
        },
    },
}


@register_function("lingshu_get_vitals_and_safety", GET_VITALS_DESC, ToolType.SYSTEM_CTL)
async def lingshu_get_vitals_and_safety(conn=None):
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, headers=_service_headers()) as client:
            resp = await client.get(f"{EDGE_HUB_URL}/api/vitals/latest")
        resp.raise_for_status()
        data = resp.json()
        q = data["qring"]
        vitals = q.get("vitals_current", q)
        r = data["radar"]
        rasc = data["rasc"]
        parts = []
        if q.get("connected"):
            bat = f"电量 {q['battery_pct']}%" if q.get("battery_pct") is not None else "电量待同步"
            hr = f"心率 {vitals['heart_rate_bpm']} 次/分" if vitals.get("heart_rate_bpm") is not None else "暂无有效心率"
            spo2 = f"血氧 {vitals['spo2_pct']}%" if vitals.get("spo2_pct") is not None else "暂无有效血氧"
            source = "模拟读数" if q.get("source") == "simulated" else "指环在线"
            parts.append(f"{source}（{bat}，{hr}，{spo2}）")
        else:
            parts.append("指环当前未连接")
        if r.get("online"):
            dist = f"距离 {r['distance_cm']} 厘米" if r.get("distance_valid", r.get("presence")) else "暂无有效距离"
            parts.append(f"雷达在线（{dist}，连续静坐 {r['sedentary_minutes']} 分钟）")
        rasc_cn = {"GREEN": "绿色平稳", "YELLOW": "轻度预警", "RED": "高危红警"}.get(rasc["level"], rasc["level"])
        parts.append(f"安全状态：{rasc_cn}（{rasc['summary']}）")
        summary = "；".join(parts) + "。请按你当前人设用自然口语转述，不要念英文词，也不要提未接入的设备。"
        return ActionResponse(Action.REQLLM, summary, None)
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"暂时连不上本地感知中枢：{exc}", None)


@register_function("lingshu_control_home_device", CONTROL_DEVICE_DESC, ToolType.IOT_CTL)
async def lingshu_control_home_device(conn=None, device: str = "heating_belt", action: str = "off", temp_c: int | None = None):
    payload = {"device": device, "action": action}
    if temp_c is not None:
        payload["temp_c"] = temp_c
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, headers=_service_headers()) as client:
            resp = await client.post(f"{EDGE_HUB_URL}/api/home/device", json=payload)
        if resp.status_code == 503:
            detail = resp.json().get("detail", "该外设当前未接入硬件")
            return ActionResponse(Action.REQLLM, f"无法执行：{detail}。请用自然口语如实告诉用户该硬件还没接上线，不要假装已经打开。", None)
        if resp.status_code == 409:
            detail = resp.json().get("detail", "被安全护栏拦截")
            return ActionResponse(Action.REQLLM, f"操作被安全护栏拦下：{detail}。请温和说明原因。", None)
        resp.raise_for_status()
        dev_info = resp.json()["device"]
        if dev_info.get("mode") == "simulated":
            return ActionResponse(Action.RESPONSE, None, "已更新热敷演示状态，实体腰带未接入控制。")
        return ActionResponse(Action.REQLLM, f"已完成操作：{dev_info['name']} 状态已更新，请用你的角色口语简短回应用户。", None)
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"控制外设失败：{exc}", None)


@register_function("lingshu_trigger_emergency_stop", ESTOP_DESC, ToolType.SYSTEM_CTL)
async def lingshu_trigger_emergency_stop(conn=None, reason: str = "老人语音呼叫紧急停止"):
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, headers=_service_headers()) as client:
            resp = await client.post(f"{EDGE_HUB_URL}/api/safety/estop", params={"reason": reason})
        resp.raise_for_status()
        if resp.json().get("estop", {}).get("confirmed") is True:
            return ActionResponse(Action.RESPONSE, None, "理疗端已确认停止，热敷控制已锁止。")
        return ActionResponse(Action.RESPONSE, None, "热敷控制已锁止。机械臂停止尚未确认，请按设备上的急停按钮。")
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"急停请求异常，请立即按下硬件急停按钮：{exc}", None)


@register_function("lingshu_cancel_sos", CANCEL_SOS_DESC, ToolType.SYSTEM_CTL)
async def lingshu_cancel_sos(conn=None, reason: str = "老人语音确认误触取消"):
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, headers=_service_headers()) as client:
            resp = await client.post(f"{EDGE_HUB_URL}/api/sos/cancel", params={"reason": reason})
        resp.raise_for_status()
        if resp.json().get("cancelled") is True:
            return ActionResponse(Action.RESPONSE, None, "已取消本次指环求助。")
        return ActionResponse(Action.RESPONSE, None, "当前没有可以取消的指环求助。")
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"取消求助异常：{exc}", None)


@register_function("lingshu_search_tcm_knowledge", SEARCH_TCM_KB_DESC, ToolType.SYSTEM_CTL)
async def lingshu_search_tcm_knowledge(conn=None, query: str = ""):
    if not query.strip():
        return ActionResponse(Action.REQLLM, "请告诉我想查询哪方面的中医养生或穴位知识。", None)
    try:
        async with httpx.AsyncClient(timeout=3.5, trust_env=False, headers=_service_headers()) as client:
            resp = await client.get(f"{EDGE_HUB_URL}/api/kb/search", params={"q": query.strip(), "top_k": 3})
        resp.raise_for_status()
        hits = resp.json().get("hits", [])
        if not hits:
            return ActionResponse(Action.REQLLM, "本地知识库未查到直接条目，请基于安全居家养生常识温和回答，不做医疗确诊。", None)
        snippets = []
        for idx, h in enumerate(hits, 1):
            snippets.append(f"参考{idx}（{h['section']}）：{h['content'][:260]}")
        result_txt = "【本地中医康养知识库检索结果】\n" + "\n".join(snippets) + "\n请提炼成 2~3 句通俗温暖的口语回复老人，并注意提醒安全禁忌。"
        return ActionResponse(Action.REQLLM, result_txt, None)
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"知识库检索异常：{exc}", None)


@register_function("lingshu_remember_health_note", REMEMBER_NOTE_DESC, ToolType.SYSTEM_CTL)
async def lingshu_remember_health_note(
    conn=None,
    content: str = "",
    kind: str = "fact",
    action: str = "save",
    tier: str = "",
):
    act = (action or "save").strip().lower()
    if act != "delete" and not content.strip():
        return ActionResponse(Action.REQLLM, "记忆内容为空，请确认需要记住什么。", None)
    try:
        async with httpx.AsyncClient(timeout=3.5, trust_env=False, headers=_service_headers()) as client:
            if act == "delete":
                resp = await client.post(
                    f"{EDGE_HUB_URL}/api/memory/edge/resolve",
                    json={"keyword": content.strip(), "short_term_only": False},
                )
                resp.raise_for_status()
                deleted = resp.json().get("deleted") or []
                if deleted:
                    names = "、".join(f"「{d['content']}」" for d in deleted[:3])
                    return ActionResponse(
                        Action.REQLLM,
                        f"已帮用户从记忆库里清除：{names}。请按你的性格替用户开心并简短确认已删掉这条记录。",
                        None,
                    )
                return ActionResponse(
                    Action.REQLLM,
                    f"记忆库里已经没有关于「{content}」的记录了（可能之前已清理）。请用自然口语放心回应用户。",
                    None,
                )

            resp = await client.post(
                f"{EDGE_HUB_URL}/api/memory/edge",
                json={"content": content.strip(), "kind": kind, "tier": tier, "source": "voice_note"},
            )
        resp.raise_for_status()
        item = resp.json()["item"]
        tier_cn = "短期临时记忆" if item.get("tier") == "short_term" else "长期重要记忆"
        return ActionResponse(
            Action.REQLLM,
            f"已成功把这条信息记入{tier_cn}：{item['content']}。请按你的角色性格用一句自然口语回应用户。",
            None,
        )
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"操作记忆库失败：{exc}", None)


@register_function("lingshu_switch_voice", SWITCH_VOICE_DESC, ToolType.SYSTEM_CTL)
async def lingshu_switch_voice(conn=None, voice_name: str = "晓东"):
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, headers=_service_headers()) as client:
            resp = await client.post(
                f"{EDGE_HUB_URL}/api/voice/settings",
                json={"voice_query": voice_name.strip()},
            )
        if resp.status_code == 404:
            return ActionResponse(
                Action.REQLLM,
                "没匹配到这个音色。目前支持北京话晓东、四川话晴儿、上海话阿珍、粤语阿清/阿强、天津话、东北话、台湾腔，以及普通话芊悦、苏瑶、十三、萌宝、晨煦、凯，请自然问用户想换哪款。",
                None,
            )
        resp.raise_for_status()
        info = resp.json()["settings"]["active_voice_info"]
        new_voice_id = info["id"]
        if conn is not None and getattr(conn, "tts", None) is not None and hasattr(conn.tts, "voice"):
            conn.tts.voice = new_voice_id
        short_name = info["name"].split("（")[0]
        spoken_label = f"{info['region']}{short_name}" if info["region"] != "普通话" else short_name
        return ActionResponse(
            Action.REQLLM,
            f"声线已成功实时切换为「{spoken_label}」，你接下来的这句话就会直接用新声音播出去！请按你的性格简短打个招呼让用户听听效果。",
            None,
        )
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"切换声线失败：{exc}", None)


@register_function("lingshu_set_ddsd_mode", SET_DDSD_MODE_DESC, ToolType.SYSTEM_CTL)
async def lingshu_set_ddsd_mode(conn=None, mode: str = "standard"):
    m = (mode or "standard").strip().lower()
    cn_map = {"off": "关闭", "standard": "标准", "strict": "严格"}
    if m == "query":
        cur = "standard"
        if conn is not None and isinstance(getattr(conn, "config", None), dict):
            cur = str((conn.config.get("ddsd") or {}).get("mode", "standard")).lower()
        return ActionResponse(
            Action.REQLLM,
            f"当前智能防插嘴（旁白拒识）处于「{cn_map.get(cur, cur)}」模式。请用你的地道口语简短告诉用户，并顺便提醒可以随时语音切换标准、严格或关闭。",
            None,
        )
    if m not in ("off", "standard", "strict"):
        m = "standard"
    if conn is not None and isinstance(getattr(conn, "config", None), dict):
        conn.config.setdefault("ddsd", {})["mode"] = m
        if m == "off":
            conn._ddsd_ignore_streak = 0
    try:
        from core.lingshu_proactive import device_registry

        ws_srv = getattr(device_registry, "ws_server", None)
        if ws_srv is not None and isinstance(getattr(ws_srv, "config", None), dict):
            ws_srv.config.setdefault("ddsd", {})["mode"] = m
    except Exception:
        pass
    try:
        async with httpx.AsyncClient(timeout=3.0, trust_env=False, headers=_service_headers()) as client:
            resp = await client.post(
                f"{EDGE_HUB_URL}/api/voice/settings",
                json={"ddsd_mode": m},
            )
            resp.raise_for_status()
        cn = cn_map[m]
        return ActionResponse(
            Action.REQLLM,
            f"智能防插嘴（旁白拒识）已实时切换为「{cn}」模式。请用你的地道口语简短回应用户确认。",
            None,
        )
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"切换防插嘴模式失败：{exc}", None)


@register_function("lingshu_manage_reminders", MANAGE_REMINDERS_DESC, ToolType.SYSTEM_CTL)
async def lingshu_manage_reminders(
    conn=None,
    action: str = "list",
    title: str = "",
    remind_time: str = "",
    delay_minutes: int | None = None,
    repeat_type: str = "daily",
    remind_date: str = "",
    category: str = "life",
    content: str = "",
):
    act = (action or "list").strip().lower()
    try:
        async with httpx.AsyncClient(timeout=4.0, trust_env=False, headers=_service_headers()) as client:
            if act == "create":
                if not title.strip():
                    return ActionResponse(Action.REQLLM, "请礼貌反问用户具体要提醒什么事项和时间。", None)
                payload = {
                    "title": title.strip(),
                    "remind_time": remind_time.strip(),
                    "content": content.strip(),
                    "category": category or "life",
                    "repeat_type": repeat_type or ("once" if delay_minutes else "daily"),
                    "remind_date": remind_date.strip(),
                    "created_by": "voice",
                }
                if delay_minutes is not None and int(delay_minutes) > 0:
                    payload["delay_minutes"] = int(delay_minutes)
                resp = await client.post(f"{EDGE_HUB_URL}/api/reminders", json=payload)
                resp.raise_for_status()
                rec = resp.json()["reminder"]
                rep_cn = {"daily": "每天", "once": "单次", "workdays": "工作日", "weekends": "周末"}.get(
                    rec["repeat_type"], rec["repeat_type"]
                )
                return ActionResponse(
                    Action.REQLLM,
                    f"已成功设置提醒：{rep_cn} {rec['remind_time']}「{rec['title']}」（分类：{rec['category_label']}）。请按你的性格简短自然地确认已记下，到点会主动开口提醒。",
                    None,
                )

            if act == "ack":
                resp = await client.post(f"{EDGE_HUB_URL}/api/reminders/ack", json={"keyword": title.strip()})
                resp.raise_for_status()
                data = resp.json()
                if data.get("ok") and data.get("reminder"):
                    rec = data["reminder"]
                    adh = data.get("adherence", {})
                    return ActionResponse(
                        Action.REQLLM,
                        f"已帮用户打卡完成「{rec['title']}」；今日用药依从率 {adh.get('medication_adherence_pct', 100)}%。请按你的性格暖心夸一句并确认打卡成功。",
                        None,
                    )
                return ActionResponse(
                    Action.REQLLM,
                    "当前列表里没有待确认的提醒或用药计划。请用自然口语告诉用户今天已经没有待打卡的提醒啦。",
                    None,
                )

            if act == "delete":
                resp = await client.post(f"{EDGE_HUB_URL}/api/reminders/delete", json={"keyword": title.strip()})
                resp.raise_for_status()
                data = resp.json()
                if data.get("ok") and data.get("deleted"):
                    return ActionResponse(
                        Action.REQLLM,
                        f"已取消并删除提醒「{data['deleted']['title']}」。请简短回复确认。",
                        None,
                    )
                return ActionResponse(
                    Action.REQLLM,
                    f"没有找到包含「{title}」的提醒事项，请简短告知用户。",
                    None,
                )

            # list
            resp = await client.get(f"{EDGE_HUB_URL}/api/reminders")
            resp.raise_for_status()
            data = resp.json()
            items = [r for r in data.get("reminders", []) if r.get("enabled")]
            if not items:
                return ActionResponse(
                    Action.REQLLM,
                    "当前还没有设置任何定时提醒或吃药计划。请自然告诉用户随时可以口头让你定提醒，比如“每天早上八点提醒我吃降压药”。",
                    None,
                )
            lines = [
                f"{r['remind_time']}「{r['title']}」({'已确认' if r.get('acked_today') else '待执行'})"
                for r in items[:8]
            ]
            return ActionResponse(
                Action.REQLLM,
                f"当前已设置的提醒共 {len(items)} 条：" + "；".join(lines) + "。请用自然口语简短念给用户听。",
                None,
            )
    except Exception as exc:
        return ActionResponse(Action.REQLLM, f"日程提醒服务暂时连接异常：{exc}", None)
