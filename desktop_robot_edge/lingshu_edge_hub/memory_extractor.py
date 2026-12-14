"""灵枢智护 · 自然对话自动长期记忆抽取引擎（后台异步，零对话延迟，SSE 实时推控制台）。

工作流程：
1. 每当用户对 ESP32-S3 说完一句话（无需刻意喊“帮我记住”！），后台异步调用千问 qwen-flash 直连抽取；
2. 严守医疗边界：仅抽取用户明确自述的个人事实（姓名/称呼、过敏禁忌、用药规律、慢病症状、中医体质、生活习惯/喜好、家属关系），
   自动过滤寒暄、查天气、指令词等无记忆价值短句；
3. 写入 UnifiedMemoryBridge（自动去重强化），立即通过 ConsoleEventBus SSE 实时推送到网页智控台，
   并通知小智后端刷新在线会话动态上下文，下一轮立刻记住！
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

from .event_bus import event_bus
from .access import bearer_headers
from .config import settings
from .memory_bridge import memory_bridge

logger = logging.getLogger("lingshu.edge.mem_extractor")

REPO_ROOT = Path(__file__).resolve().parents[2]
XIAOZHI_CONFIG = Path(os.getenv("XIAOZHI_CONFIG_PATH") or (REPO_ROOT / "xiaozhi-esp32-server" / "data" / ".config.yaml"))

EXTRACT_SYSTEM_PROMPT = """你是居家康养机器人的「长期记忆抽取器」。
请分析用户刚说的一句话，判断是否包含值得长期记住的**个人专属信息**。
仅当用户明确自述了以下类型信息时才抽取，否则必须返回空数组 {"items": []}：
- allergy: 药物/食物/精油等过敏史或明确禁忌
- medication: 正在服用的药物、剂量、服药时间规律
- constitution: 个人体质特征（如怕冷、手脚凉、易上火、易失眠、湿气重）
- condition: 明确自述的慢性病史或持续症状（如高血压、糖尿病、老寒腿、膝盖疼、最近失眠）
- preference: 长期喜好或习惯（如喜欢听戏曲/东北话、喜欢睡前泡脚、饮食口味、作息习惯）
- family: 姓名、希望被如何称呼、子女/老伴/家属称呼与信息
- fact: 其他值得长期记住的个人生活事实

严格约束：
1. 普通寒暄（你好、谢谢、再见）、一次性指令（开热敷、换东北话、取消、查心率）、纯知识提问（失眠按什么穴位）不要抽取，返回 {"items": []}。
2. 绝不臆造、绝不下临床疾病诊断，只忠实提炼用户原话中的客观信息，每条不超过 28 字。
3. 严格只输出合法 JSON：{"items": [{"kind": "...", "content": "...", "tags": "..."}]}"""

# 明显无记忆价值的纯指令/短寒暄快速跳过，省 Token 且 0 延迟
SKIP_PATTERNS = re.compile(
    r"^(你好|您好|早安|晚安|再见|拜拜|谢谢|没事|取消|好的|嗯+|哦+|嗨|hi\s*,?\s*esp|帮我查一下心率|查心率|换.*话|换.*声|停下|急停)[。！!？?\s]*$",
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


async def extract_and_store_memories(
    user_text: str,
    speaker_name: str = "",
    xiaozhi_http_base: str = "http://127.0.0.1:8003",
) -> list[dict[str, Any]]:
    if not settings.cloud_memory_enabled:
        return []
    text = (user_text or "").strip()
    if len(text) < 4 or SKIP_PATTERNS.match(text):
        return []

    base_url, api_key, model = _get_qwen_credentials()
    if not base_url or not api_key:
        return []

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
                        {"role": "user", "content": f"用户原话{speaker_hint}：{text}"},
                    ],
                    "temperature": 0.1,
                    "max_tokens": 220,
                    "enable_thinking": False,
                },
            )
        if resp.status_code != 200:
            logger.warning("自动记忆抽取 HTTP %s: %s", resp.status_code, resp.text[:160])
            return []
        raw = resp.json()["choices"][0]["message"].get("content", "").strip()
        # 提取 JSON 对象
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        if not m:
            return []
        parsed = json.loads(m.group(0))
        items = parsed.get("items") or []
        if not isinstance(items, list) or not items:
            return []

        saved: list[dict[str, Any]] = []
        for it in items[:3]:
            if not isinstance(it, dict):
                continue
            content = str(it.get("content") or "").strip()
            kind = str(it.get("kind") or "fact").strip()
            tags = str(it.get("tags") or "").strip()
            if len(content) < 3:
                continue
            if speaker_name and speaker_name not in ("未知说话人", "用户", "") and speaker_name not in content:
                if kind in ("allergy", "medication", "constitution", "condition", "preference"):
                    tags = f"{speaker_name},{tags}".strip(",")
            rec = memory_bridge.upsert_edge_memory(
                content=content,
                kind=kind,
                tags=tags,
                source="auto_dialogue",
            )
            saved.append(rec)
            # 毫秒级 SSE 实时推给智控台前端！
            event_bus.publish("memory_added", rec)
            logger.info("对话自动抽取长期记忆 [%s] (%s)", rec["kind_label"], rec["action"])

        # 若有新记忆入库，立即通知小智后端热刷新在线设备动态上下文！
        if saved:
            try:
                async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
                    await client.post(
                        f"{xiaozhi_http_base.rstrip('/')}/api/lingshu/hot_reload", json={"refresh_context_only": True},
                        headers=bearer_headers(settings.service_token),
                    )
            except Exception:
                pass
        return saved
    except Exception as exc:
        logger.warning("对话自动记忆抽取异常（忽略不影响对话）: %r", exc)
        return []
