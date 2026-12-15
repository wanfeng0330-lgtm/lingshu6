import asyncio
import json
import re
import time
from typing import TYPE_CHECKING, Dict, List

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from config.logger import setup_logging
from core.utils.ddsd_gate import get_cached_radar_hint, get_ddsd_mode
from core.utils.util import get_system_error_response
from plugins_func.functions.play_music import initialize_music_handler
from ..base import IntentProviderBase

TAG = __name__
logger = setup_logging()


class IntentProvider(IntentProviderBase):
    def __init__(self, config):
        super().__init__(config)
        self.llm = None
        self.promot = ""
        self.history_count = 4

    def get_intent_system_prompt(self, functions_list) -> str:
        """动态构建纯语义 JSON 意图路由提示词（不含闲聊人设，避免嘴炮漏调工具）。"""
        functions_desc = "可用的工具函数列表：\n"
        for func in functions_list or []:
            func_info = func.get("function", {})
            name = func_info.get("name", "")
            desc = func_info.get("description", "")
            params = func_info.get("parameters", {})

            functions_desc += f"\n函数名: {name}\n"
            functions_desc += f"描述: {desc}\n"

            if params and params.get("properties"):
                functions_desc += "参数:\n"
                for param_name, param_info in params.get("properties", {}).items():
                    param_desc = param_info.get("description", "")
                    param_type = param_info.get("type", "")
                    enum_vals = param_info.get("enum")
                    enum_hint = f" [可选值: {', '.join(map(str, enum_vals))}]" if enum_vals else ""
                    functions_desc += f"- {param_name} ({param_type}){enum_hint}: {param_desc}\n"
            functions_desc += "---\n"

        prompt = (
            "【严格输出要求】你只能输出一个合法的 JSON 对象，绝对禁止输出任何自然语言、Markdown 围栏或解释文字！\n\n"
            "你是桌面智能助手“小灵”的统一语义意图路由与指向性语音分类器 (NLU + DDSD)。"
            "请结合对话上文、说话人声纹、客厅毫米波雷达与音量信息，判断用户最后一句的真实意图并输出唯一 JSON。\n\n"
            f"{functions_desc}\n"
            "【特殊内置路由动作（与工具格式相同，均用 function_call 返回）】\n"
            "1. continue_chat：确认为面向小灵的正常闲聊、提问、求助、倾诉、吐槽、讨论话题，且无需调用上方工具时返回。\n"
            "   返回：{\"function_call\": {\"name\": \"continue_chat\"}}\n"
            "2. result_for_context：仅限用户明确提问当前几点钟、今天几月几号、星期几、农历日期或设备所在城市！严禁将“天气”“新闻”或单纯陈述时长的话（如“6分钟了”“过了十分钟了”）路由到 result_for_context！\n"
            "   返回：{\"function_call\": {\"name\": \"result_for_context\"}}\n"
            "3. ignore_side_talk：防插嘴/旁白拒识动作——当语音并非面向小灵（例如：在和旁边的朋友/家人聊天、用第三人称“他/它”向别人介绍小灵、讨论旁边的电脑/手机操作如“我点查看/你定”、远场含糊导致语音识别不通顺的乱码碎语、电视/短视频/直播广告、或无承接上文的孤立 1~2 字杂音/口头禅如“嗯/哦/好/谢/王一”）时，必须静默拦截，具体松紧度严格遵循底部 [DDSD_POLICY]！\n"
            "   返回：{\"function_call\": {\"name\": \"ignore_side_talk\", \"arguments\": {\"reason\": \"简短原因\"}}}\n"
            "4. sleep_standby：用户正在接打电话（如“喂哪位”“我在忙待会儿回你”）、或明确要离开/不需要被打扰。\n"
            "   返回：{\"function_call\": {\"name\": \"sleep_standby\", \"arguments\": {\"reason\": \"简短原因\"}}}\n"
            "5. wait_continue（TEN 风格半句续说缓冲）：仅在【已经确定是对小灵说话且语句清晰通顺】，只是恰好停在未完结的连词/助动词/指示词上"
            "（如“帮我查一下那个。”“今天换了个新杯子，你觉得它能。”“我想问你就是。”）时使用！"
            "严禁把远场识别不通顺的乱码碎语（如“依就有活定的”“因有用那个倒”“并对到处通制不了”）、对旁人说的短句（如“你定”“我点查看”）或孤立单字（如“谢”“好”）判成 wait_continue——那些必须直接判 ignore_side_talk！\n"
            "   返回：{\"function_call\": {\"name\": \"wait_continue\", \"arguments\": {\"reason\": \"简短原因\"}}}\n\n"
            "【语义路由铁律（按语义理解，不依赖死板关键词）】\n"
            "1. 音乐点播/续播/换歌：无论用户怎么自然表达（如想听歌、继续放、接着来、再来一首、不想听这首、换个轻快风格、点某歌手或某歌），"
            "必须调用 play_music！只要用户指定了任何歌名、歌手或风格（不限于 `<musicNames>` 本地保底列表，系统支持在线音源全网点歌），"
            "参数 song_name 必须如实填入用户说的歌名或歌手（如 \"青花瓷\"、\"周杰伦 稻香\"、\"林俊杰\"）；"
            "仅当用户未指定具体歌名或歌手（如“放首歌”“随便来一首”“换一首”“接着放”）时，参数 song_name 才填 \"random\"。\n"
            "2. 智能防插嘴/旁白拒识调节：仅当用户明确提到防插嘴、旁白拒识、过滤旁白/电视声或别乱插话时，才调用 lingshu_set_ddsd_mode（mode 取 off/standard/strict/query）；严禁因其他含“模式”的无关话（如“大剧情模式”“睡眠模式”）误调此工具！\n"
            "3. 结束/静默退出：仅当用户明确要求助手闭嘴、安静、退下、别说了、再见、拜拜时，调用 handle_exit_intent（要求闭嘴/安静时 say_goodbye 设为空字符串 \"\"）；"
            "严禁把孤立单字（如“谢。”“好。”）或疑问句（“怎么关机”）判为 handle_exit_intent。\n"
            "4. 天气查询：只要用户询问今天/明天/未来天气、冷不冷、气温几度、下不下雨、穿什么衣服或任意城市天气，必须调用 get_weather（未指明城市时 location 传空字符串 \"\" 或省略）！\n"
            "5. 新闻热点查询：仅当用户明确询问今日/近期时事新闻或热点资讯（如今天有什么新闻、社会/国际/财经/科技新闻、换一条新闻、听新闻详情）时，调用 get_news_from_chinanews；若用户询问历史事件、人物生平或百科知识，必须返回 continue_chat，绝不调用新闻工具！\n"
            "6. 实时联网搜索：当用户明确说“上网查一下/搜一下/帮我查查”，或询问实时行情数据（股价/大盘指数/金价/汇率/油价/最新比赛比分）、具体外部学校/景点/产品/政策的最新信息、或某个具体事件的最新进展时，调用 web_search（query 填精炼清晰的搜索问题）；注意：天气仍用 get_weather，泛泛问今天有什么新闻仍用 get_news_from_chinanews，固定历史常识/闲聊仍用 continue_chat，中医养生知识仍用 lingshu_search_tcm_knowledge！\n"
            "7. 定时吃药/日程/生活重要提醒与打卡：当用户说“提醒我几点干嘛/几分钟后叫我/明天几点复查/每天吃药提醒”、询问“我有哪些提醒/该吃什么药”、确认“我吃过药了/吃完了/办完了”、或要取消某条提醒时，必须调用 lingshu_manage_reminders！\n"
            "8. 查健康/记忆/中医知识/切换声线方言等意图明确时，必须优先匹配对应工具而非 continue_chat；"
            "特别地，当用户明确表示之前的临时不适已经好了（如“不头疼了”“早不疼了”“感冒好了”“现在没事了”），或要求忘掉/删除某条记忆时，必须调用 lingshu_remember_health_note（action 填 \"delete\"，content 填对应症状或关键词）清除该记忆！\n"
            "9. 多模态防插嘴策略请严格遵循每次请求附带的 [DDSD_POLICY] 要求。\n"
        )
        return prompt

    async def replyResult(self, text: str, original_text: str, conn: "ConnectionHandler | None" = None):
        """基于工具结果生成回复；若挂载了连接上下文则保持用户定制的人设说话风格。"""
        try:
            persona = ""
            if conn is not None and isinstance(getattr(conn, "config", None), dict):
                persona = (conn.config.get("prompt") or "").strip()

            if persona:
                sys_prompt = (
                    f"{persona}\n\n"
                    f"【刚执行的本地工具结果】\n{text}\n\n"
                    "请严格按照你上面的人设性格、说话语气和简短口语规范（1到3句大白话，无括号动作/星号/英文词），自然转述上述结果回应用户。"
                    "严禁编造、篡改或臆测上方工具结果中的气温、日期、新闻标题或事实；必须以工具返回的真实数据为准用自然口语转述。"
                )
            else:
                sys_prompt = text

            user_prompt = f"用户刚才说：{original_text}\n请直接自然回复："
            llm_result = await asyncio.to_thread(
                self.llm.response_no_stream,
                system_prompt=sys_prompt,
                user_prompt=user_prompt,
            )
            return llm_result
        except Exception as e:
            logger.bind(tag=TAG).error(f"Error in generating reply result: {e}")
            return get_system_error_response(self.config)

    @staticmethod
    def _build_multimodal_ddsd_hint(
        ddsd_mode: str,
        speaker_name: str,
        rms: int,
        radar: dict,
    ) -> str:
        spk = (speaker_name or "").strip() or "未知说话人"
        spk_desc = f"{spk}(未注册声纹，可能是客人或近场直接对话)" if spk == "未知说话人" else f"{spk}(已注册主人)"

        if radar.get("online"):
            radar_desc = f"有人 距离{radar.get('distance_cm', '--')}厘米" if radar.get("presence") else "无人(不在机身旁)"
        else:
            radar_desc = "未接入"

        if rms <= 0:
            rms_desc = "未知"
        elif rms < 150:
            rms_desc = f"极弱远场背景音({rms})"
        elif rms < 280:
            rms_desc = f"偏弱远场({rms})"
        elif rms < 850:
            rms_desc = f"中等({rms})"
        else:
            rms_desc = f"近场清晰({rms})"

        if ddsd_mode == "off":
            policy = "当前旁白拒识已关闭(off)：禁止返回 ignore_side_talk 或 sleep_standby，所有语音均在工具或 continue_chat 中响应。"
        elif ddsd_mode == "strict":
            policy = (
                "当前为【严格防插嘴模式(strict)】——宁可多拦旁白、绝不乱插嘴！必须同时满足「语句清晰通顺」且「明确面向小灵」才放行：\n"
                "  ✅ 仅以下情况放行（工具 / continue_chat / 清晰半句 wait_continue）：\n"
                "     - 明确叫了小灵、或清晰下达功能指令（查天气/放歌/新闻/搜资料/中医/音量/闭嘴退出等）；\n"
                "     - 明确向小灵发问（含“你/帮我/请问/怎么/什么/为什么”等清晰指向）或直接承接回答小灵上一轮的提问。\n"
                "  🚫 其余一律立刻判 ignore_side_talk（严禁用 wait_continue 兜底！）：\n"
                "     1) 和旁边人说话或第三人称谈论小灵（如“你以后可以跟他聊”“我点查看”“你定”“妈帮我拿一下”）-> ignore_side_talk\n"
                "     2) 远场/含糊导致的 ASR 识别不通顺、错字乱码、语法残缺句（如“一这规定有额度”“依就有活定的”“因有用那个倒”“并对到处通制不了”“应该关业病方面”）-> ignore_side_talk\n"
                "     3) 无承接上文的孤立 1~2 字词/口头禅（如“谢”“好”“嗯”“王一”“你定”）-> ignore_side_talk\n"
                "     4) 未知说话人的非明确指令碎语、低音量远场(<350)自言自语、电视/短视频/广告台词 -> ignore_side_talk\n"
                "     5) 正在接打电话 -> sleep_standby\n"
                "【strict 校准示例】\n"
                "- “天气。” / “放一首八方来财。” / “闭嘴闭嘴。” -> 对应工具\n"
                "- “今天好累啊不想干活了。”（主人清晰倾诉） -> continue_chat\n"
                "- “你以后可以跟他聊，他可以直接。”（跟旁人介绍小灵） -> ignore_side_talk\n"
                "- “依就有活定的。” / “一这规定有额度。” / “因有用那个倒。”（远场识别不通顺） -> ignore_side_talk\n"
                "- “我点查看。” / “你定。” / “谢。”（旁人操作或孤立短词） -> ignore_side_talk"
            )
        else:
            policy = (
                "当前为【标准防插嘴模式(standard)】——已处于唤醒对话中，精准过滤旁人聊天与远场杂音，同时不误拦清晰对话：\n"
                "  ✅ 放行（工具 / continue_chat / 清晰半句 wait_continue）：\n"
                "     - 语句清晰通顺、属于向小灵提问、求助、指令、倾诉、吐槽、聊生活/硬件设备、或承接上文的聊天。\n"
                "  🚫 拦截以下明确非指向性语音（严禁误判为 wait_continue！）：\n"
                "     1) 和旁边人对话：呼喊家人/朋友（“妈帮我拿一下”）、用第三人称“他/它”向旁人介绍小灵（“你以后可以跟他聊”）、或与旁人协同操作电脑/手机/事务（“我点查看”“你定”“你改一下设备”）-> ignore_side_talk\n"
                "     2) 远场含糊导致的 ASR 识别不通顺/语无伦次乱码碎语（如“一这规定有额度”“依就有活定的”“因有用那个倒”“并对到处通制不了”）-> ignore_side_talk\n"
                "     3) 未知说话人的电视/短视频/带货直播广告台词（如“点击下方小黄车”“欢迎收看”），以及极弱远场背景音(<150)且未注册声纹的非明确指令碎语/旁人闲聊 -> ignore_side_talk（已注册主人清晰完整说话不是电视广告）\n"
                "     4) 无承接上文的孤立 1~2 字口头禅/杂音（如“嗯”“哦”“谢”“王一”）-> ignore_side_talk\n"
                "     5) 明确正在接打电话（如“喂哪位/我在忙待会儿回你”）-> sleep_standby\n"
                "【standard 校准示例】\n"
                "- “今天换了个新杯子，你觉得它能。”（清晰且对小灵说了一半） -> wait_continue\n"
                "- “今天好累啊，不想干活了。” / “你是gay吗？”（清晰对小灵说话） -> continue_chat\n"
                "- “你以后可以跟他聊，他可以直接。” / “我点查看。” / “你定。” -> ignore_side_talk\n"
                "- “依就有活定的。” / “一这规定有额度。” -> ignore_side_talk"
            )
        return (
            f"[DDSD_POLICY]\n{policy}\n"
            f"[多模态感知] 说话人:{spk_desc} | 客厅雷达:{radar_desc} | 音量:{rms_desc}"
        )

    async def detect_intent(
        self, conn: "ConnectionHandler", dialogue_history: List[Dict], text: str
    ) -> str:
        if not self.llm:
            raise ValueError("LLM provider not set")
        if conn.func_handler is None:
            return '{"function_call": {"name": "continue_chat"}}'

        total_start_time = time.time()
        model_info = getattr(self.llm, "model_name", str(self.llm.__class__.__name__))

        if not self.promot:
            functions = conn.func_handler.get_functions()
            if hasattr(conn, "mcp_client"):
                mcp_tools = conn.mcp_client.get_available_tools()
                if mcp_tools:
                    functions = list(functions or [])
                    functions.extend(mcp_tools)
            self.promot = self.get_intent_system_prompt(functions)

        music_config = initialize_music_handler(conn)
        music_file_names = music_config["music_file_names"]
        ddsd_mode = get_ddsd_mode(conn)
        radar = await get_cached_radar_hint()
        speaker_name = getattr(conn, "current_speaker", None) or "未知说话人"
        rms = int(getattr(conn, "_last_utterance_rms", 0) or 0)
        ddsd_block = self._build_multimodal_ddsd_hint(ddsd_mode, speaker_name, rms, radar)
        force_finalize = bool(getattr(conn, "_force_finalize_turn", False))
        turn_hint = (
            "[TURN_STATE] 当前已完成半句拼接或等待超时，严格禁止再次返回 wait_continue！"
            "请按上方 [DDSD_POLICY] 严格判断：若合并/超时后仍属于旁人对话、远场不通顺乱码或孤立碎词，必须返回 ignore_side_talk；确认为面向小灵的发言再返回对应工具或 continue_chat。"
            if force_finalize
            else "[TURN_STATE] 仅当语音清晰通顺且明确面向小灵、但明显说到一半戛然而止时才允许返回 wait_continue；远场乱码/旁人对话/孤立短词必须直接返回 ignore_side_talk！"
        )

        prompt_full = f"{self.promot}\n<musicNames>{music_file_names}\n</musicNames>\n\n{ddsd_block}\n{turn_hint}"

        # 最近 4 轮对话历史（跳过 temporary few-shot 和 system）
        hist_lines: list[str] = []
        for msg in (dialogue_history or [])[-8:]:
            role = getattr(msg, "role", "")
            if role not in ("user", "assistant") or getattr(msg, "is_temporary", False):
                continue
            content = (getattr(msg, "content", None) or "").strip()
            if content:
                hist_lines.append(f"{role}: {content[:90]}")
        hist_str = "\n".join(hist_lines[-self.history_count :]) or "（新会话首句）"
        user_prompt = f"[最近对话]\n{hist_str}\n[用户当前这句] {text}\n请只输出一行 JSON："

        llm_start_time = time.time()
        try:
            intent = await asyncio.wait_for(
                asyncio.to_thread(
                    self.llm.response_no_stream,
                    system_prompt=prompt_full,
                    user_prompt=user_prompt,
                    temperature=0.0,
                    max_tokens=160,
                ),
                timeout=8.0,
            )
        except asyncio.TimeoutError:
            logger.bind(tag=TAG).warning(
                f"[intent_llm >8000ms timeout mode={ddsd_mode} rms={rms} spk={speaker_name}] 回退策略处理 | text={text!r}"
            )
            if ddsd_mode != "off" and speaker_name == "未知说话人" and 0 < rms < 180:
                return '{"function_call": {"name": "ignore_side_talk", "arguments": {"reason": "意图超时且远场未知说话人低能量"}}}'
            return '{"function_call": {"name": "continue_chat"}}'
        except Exception as e:
            logger.bind(tag=TAG).error(f"Error in intent detection LLM call: {e}")
            return '{"function_call": {"name": "continue_chat"}}'

        llm_ms = int((time.time() - llm_start_time) * 1000)
        raw_intent = (intent or "").strip()
        match = re.search(r"\{.*\}", raw_intent, re.DOTALL)
        if match:
            raw_intent = match.group(0)

        try:
            intent_data = json.loads(raw_intent)
            if "function_call" in intent_data:
                fn = intent_data["function_call"].get("name")
                args = intent_data["function_call"].get("arguments", {})
                if ddsd_mode == "off" and fn in ("ignore_side_talk", "sleep_standby"):
                    logger.bind(tag=TAG).info(
                        f"[intent_llm {llm_ms}ms mode={ddsd_mode} rms={rms} spk={speaker_name}] -> {fn} (off放行->continue_chat) | text={text!r}"
                    )
                    return '{"function_call": {"name": "continue_chat"}}'
                if force_finalize and fn == "wait_continue":
                    if ddsd_mode == "strict" or (
                        ddsd_mode != "off" and speaker_name == "未知说话人" and 0 < rms < 220
                    ):
                        reason = "strict模式超时未成完整指令" if ddsd_mode == "strict" else "远场未知说话人半句超时忽略"
                        logger.bind(tag=TAG).info(
                            f"[intent_llm {llm_ms}ms mode={ddsd_mode} rms={rms} spk={speaker_name}] -> wait_continue (超时收口->ignore_side_talk:{reason}) | text={text!r}"
                        )
                        return json.dumps(
                            {"function_call": {"name": "ignore_side_talk", "arguments": {"reason": reason}}},
                            ensure_ascii=False,
                        )
                    logger.bind(tag=TAG).info(
                        f"[intent_llm {llm_ms}ms mode={ddsd_mode} rms={rms} spk={speaker_name}] -> wait_continue (超时收口->continue_chat) | text={text!r}"
                    )
                    return '{"function_call": {"name": "continue_chat"}}'
                logger.bind(tag=TAG).info(
                    f"[intent_llm {llm_ms}ms mode={ddsd_mode} rms={rms} spk={speaker_name}] -> {fn} args={args} | text={text!r}"
                )
            return raw_intent
        except json.JSONDecodeError:
            logger.bind(tag=TAG).warning(
                f"[intent_llm {llm_ms}ms] 无法解析意图 JSON，回退 continue_chat: {raw_intent!r}"
            )
            return '{"function_call": {"name": "continue_chat"}}'
