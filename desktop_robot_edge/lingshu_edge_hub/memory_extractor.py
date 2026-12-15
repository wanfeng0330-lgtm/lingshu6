"""灵枢智护 · 分层对话记忆自动抽取与康复自动销项引擎（后台异步，零对话延迟，SSE 实时推控制台）。

工作流程：
1. 严格区分：
   - `long_term`（长期记忆）：仅限重要且持久的个人核心信息（过敏禁忌、慢性病史、长期服药方案、
     中医体质、稳定偏好/习惯、本人与家人姓名称呼）；
   - `short_term`（短期记忆）：临时身体不适（头疼/感冒/发烧/拉肚子/没睡好等）与近期短期事项；
2. 康复自动销项（闭环删除）：
   - 当用户回复“不头疼了 / 头不疼了 / 已经好了 / 早没事了 / 感冒好了”（或回应刚才主动随访说“不疼了/好多了”）时，
     通过本地确定性规则 + QwenFlash 语义判断双保险，自动删除对应的短期记忆条目，
     毫秒级 SSE 通知智控台移除该条并热刷新小智上下文！
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx
import yaml

from .access import bearer_headers
from .config import settings
from .event_bus import event_bus
from .memory_bridge import memory_bridge

logger = logging.getLogger("lingshu.edge.mem_extractor")

REPO_ROOT = Path(__file__).resolve().parents[2]
XIAOZHI_CONFIG = Path(
    os.getenv("XIAOZHI_CONFIG_PATH") or (REPO_ROOT / "xiaozhi-esp32-server" / "data" / ".config.yaml")
)

EXTRACT_SYSTEM_PROMPT = """你是居家康养机器人的「分层记忆管理器」（负责区分长期记忆与短期记忆，并在症状好转时自动删除短期记忆）。
请结合【当前活跃的短期记忆列表】与【刚主动随访问过的话题】，分析用户刚说的一句话，严格只输出一行合法 JSON：
{"add": [{"tier": "long_term|short_term", "kind": "...", "content": "...", "tags": "..."}], "resolve_ids": [数字ID]}

一、tier 分级铁律（宁缺毋滥）：
1. `long_term`（长期重要记忆）：只存真正重要、会长期有效的信息：
   - allergy: 药物/食物/精油过敏史或明确禁忌
   - medication: 长期规律服药方案（如每天吃降压药/降糖药；一次性“几点吃感冒药”不入长期记忆！）
   - constitution: 稳定的个人中医体质特征（如偏阳虚、怕冷、湿气重）
   - condition: 明确的慢性病史（如高血压、糖尿病、老寒腿、长期关节炎）
   - preference: 稳定的生活/饮食/声线喜好（如爱喝冰水、喜欢听戏曲）
   - family: 本人姓名、称呼、家人关系
   - fact: 其他长期稳定的个人背景事实
2. `short_term`（短期临时记忆）：存临时症状或近期动态：
   - symptom: 临时身体不适（如今天头疼、感冒了、发烧、嗓子痛、拉肚子、牙疼、昨晚没睡好、有点累）
   - fact: 短期临时事件（如明天要去医院复查）

二、resolve_ids 自动删记忆铁律：
- 检查【当前活跃短期记忆列表】：如果用户明确说某项短期不适已经好了、不疼了、没事了、退烧了、好了很多（例如“不头疼了”“早好了”“不疼了”“感冒好了”“现在没事了”），
  或者刚被问过“还头疼吗”而用户回答“不疼了/好多了/没事了/早就好了”，必须把对应的短期记忆 ID 放进 `resolve_ids`，且绝不要再把否定句存成新记忆！

三、严格过滤：
- 普通寒暄、查天气、点歌、一次性提醒指令（如“提醒我10点吃药”由提醒引擎管理，不要存进记忆）、纯知识提问，必须返回 {"add": [], "resolve_ids": []}。
- 绝不臆造、不下临床诊断，每条 content 不超过 28 字。"""

# 快速判定用户是否明确在表达“已经好转/不疼了”的本地规则（不依赖短句过滤被误跳）
_RECOVERY_RE = re.compile(
    r"(不头疼了|不头痛了|头不疼了|头不痛了|不发烧了|退烧了|不烧了|感冒好了|不咳嗽了|不咳了|"
    r"嗓子不疼了|嗓子不痛了|喉咙不疼了|肚子不疼了|胃不疼了|不拉肚子了|牙不疼了|不晕了|"
    r"睡好了|睡得挺好|已经好了|早就好了|早好了|早不疼了|现在不疼了|不疼了|不痛了|好多了|好转了|恢复了|没事了|完全好了|没啥事了)"
)

# 明显无记忆价值的纯指令/短寒暄（注意：包含康复词的绝不跳过！）
SKIP_PATTERNS = re.compile(
    r"^(你好|您好|早安|晚安|再见|拜拜|谢谢|取消|好的|嗯+|哦+|嗨|hi\s*,?\s*esp|帮我查一下心率|查心率|换.*话|换.*声|停下|急停|放首歌|换一首)[。！!？?\s]*$",
    re.IGNORECASE,
)


def _get_qwen_credentials() -> tuple[str, str, str]:
    if not XIAOZHI_CONFIG.exists():
        return "", "", ""
    try:
        cfg = yaml.safe_load(XIAOZHI_CONFIG.read_text(encoding="utf-8")) or {}
        llms = cfg.get("LLM", {})
        llm_cfg = llms.get("QwenFlash") or next(iter(llms.values()), {})
        base_url = (llm_cfg.get("base_url") or llm_cfg.get("url") or "").rstrip("/")
        api_key = llm_cfg.get("api_key") or ""
        model = llm_cfg.get("model_name") or "qwen-flash"
        return base_url, api_key, model
    except Exception:
        return "", "", ""


async def _hot_reload_xiaozhi_context(xiaozhi_http_base: str) -> None:
    try:
        async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
            await client.post(
                f"{xiaozhi_http_base.rstrip('/')}/api/lingshu/hot_reload",
                json={"refresh_context_only": True},
                headers=bearer_headers(settings.service_token),
            )
    except Exception:
        pass


def _deterministic_resolve_short_term(user_text: str) -> list[dict[str, Any]]:
    """确定性快速规则：用户说“不头疼了/感冒好了/早好了/不疼了”立即删除对应短期不适记忆。"""
    text = (user_text or "").strip()
    if not text or not _RECOVERY_RE.search(text):
        return []
    # 先尝试按具体症状关键词精准匹配短期记忆，若用户只说“不疼了/早就好了/没事了”，则匹配刚随访过的短期症状
    generic_only = bool(
        re.fullmatch(
            r"(?:嗯|哦|哈哈|哎|现在|已经|早就|早|基本|差不多|都)?(?:不疼了|不痛了|已经好了|早就好了|早好了|好多了|好转了|恢复了|没事了|完全好了|没啥事了)[啦啊呀呢哦哈。！!~\s]*",
            text,
        )
    )
    if generic_only:
        deleted = memory_bridge.resolve_memories(
            short_term_only=True,
            fallback_recent_asked=True,
        )
        # 如果 45 分钟内没有显式随访记录，但活跃短期症状仅 1 条且用户明确说“不疼了/早好了”，也直接消掉
        if not deleted and any(w in text for w in ("不疼了", "不痛了", "早好了", "已经好了", "早就好了", "完全好了")):
            active_syms = [m for m in memory_bridge.list_edge_memories(tier="short_term") if m.get("is_symptom")]
            if len(active_syms) == 1:
                deleted = memory_bridge.resolve_memories(mem_ids=[int(active_syms[0]["id"])])
        return deleted

    return memory_bridge.resolve_memories(
        keyword=text,
        short_term_only=True,
        fallback_recent_asked=True,
    )


async def extract_and_store_memories(
    user_text: str,
    speaker_name: str = "",
    xiaozhi_http_base: str = "http://127.0.0.1:8003",
) -> list[dict[str, Any]]:
    text = (user_text or "").strip()
    if len(text) < 2:
        return []

    changed_any = False

    # 1. 先走确定性短期症状康复销项（即便云端关闭或网络波动也能 0 延迟清除“不头疼了”）
    local_resolved = _deterministic_resolve_short_term(text)
    for rec in local_resolved:
        changed_any = True
        event_bus.publish(
            "memory_deleted",
            {"id": rec["id"], "content": rec["content"], "reason": "symptom_resolved"},
        )
        logger.info("检测到症状好转，已自动清除短期记忆 #%s: %s", rec["id"], rec["content"])

    if local_resolved:
        await _hot_reload_xiaozhi_context(xiaozhi_http_base)
        # 若整句话只是确认康复（短句），无需再走 LLM 抽取避免误存
        if len(text) <= 18:
            return []

    if not settings.cloud_memory_enabled:
        return []
    if len(text) < 4 or SKIP_PATTERNS.match(text):
        return []

    base_url, api_key, model = _get_qwen_credentials()
    if not base_url or not api_key:
        return []

    active_short = memory_bridge.list_edge_memories(tier="short_term")
    short_desc = (
        "\n".join(f"- ID={m['id']} [{m['age_label']}] {m['content']}" for m in active_short[:8])
        or "（当前无活跃短期记忆）"
    )
    recent_asked = memory_bridge.get_recent_asked_symptom(within_minutes=45.0)
    asked_desc = f"ID={recent_asked['id']} 「{recent_asked['content']}」" if recent_asked else "无"
    speaker_hint = f"（当前说话人：{speaker_name}）" if speaker_name and speaker_name != "未知说话人" else ""

    try:
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": EXTRACT_SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": (
                                f"【当前活跃短期记忆列表】\n{short_desc}\n"
                                f"【刚主动随访问过的短期症状】{asked_desc}\n"
                                f"用户原话{speaker_hint}：{text}"
                            ),
                        },
                    ],
                    "temperature": 0.1,
                    "max_tokens": 240,
                    "enable_thinking": False,
                },
            )
        if resp.status_code != 200:
            logger.warning("自动记忆抽取 HTTP %s: %s", resp.status_code, resp.text[:160])
            return []
        raw = resp.json()["choices"][0]["message"].get("content", "").strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return []
        parsed = json.loads(m.group(0))

        # 2. 执行 LLM 判定的短期记忆自动销项
        resolve_ids = [int(x) for x in (parsed.get("resolve_ids") or []) if str(x).isdigit()]
        if resolve_ids:
            valid_short_ids = {int(s["id"]) for s in active_short}
            safe_ids = [rid for rid in resolve_ids if rid in valid_short_ids]
            if safe_ids:
                deleted = memory_bridge.resolve_memories(mem_ids=safe_ids)
                for rec in deleted:
                    changed_any = True
                    event_bus.publish(
                        "memory_deleted",
                        {"id": rec["id"], "content": rec["content"], "reason": "symptom_resolved"},
                    )
                    logger.info("AI 语义判定症状已好转，自动清除短期记忆 #%s: %s", rec["id"], rec["content"])

        # 3. 执行新增/强化记忆（兼容 items / add 两种键）
        items = parsed.get("add") if isinstance(parsed.get("add"), list) else (parsed.get("items") or [])
        saved: list[dict[str, Any]] = []
        for it in (items if isinstance(items, list) else [])[:3]:
            if not isinstance(it, dict):
                continue
            content = str(it.get("content") or "").strip()
            kind = str(it.get("kind") or "fact").strip()
            tier = str(it.get("tier") or "").strip()
            tags = str(it.get("tags") or "").strip()
            if len(content) < 3:
                continue
            # 拒绝把“不头疼了/已经好了”等康复否定句错误写回记忆
            if _RECOVERY_RE.search(content):
                continue
            if speaker_name and speaker_name not in ("未知说话人", "用户", "") and speaker_name not in content:
                if kind in ("allergy", "medication", "constitution", "condition", "symptom", "preference"):
                    tags = f"{speaker_name},{tags}".strip(",")
            rec = memory_bridge.upsert_edge_memory(
                content=content,
                kind=kind,
                tags=tags,
                source="auto_dialogue",
                tier=tier,
            )
            saved.append(rec)
            changed_any = True
            event_bus.publish("memory_added", rec)
            logger.info("对话自动抽取%s [%s] (%s): %s", rec["tier_label"], rec["kind_label"], rec["action"], rec["content"])

        if changed_any:
            await _hot_reload_xiaozhi_context(xiaozhi_http_base)
        return saved
    except Exception as exc:
        logger.warning("对话自动记忆抽取异常（忽略不影响对话）: %r", exc)
        return []
