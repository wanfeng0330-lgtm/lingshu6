import httpx
from config.logger import setup_logging
from plugins_func.register import (
    register_function,
    ToolType,
    ActionResponse,
    Action,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

_DEFAULT_DESCRIPTION = (
    "实时联网搜索工具。用于查询最新实时数据（如今日金价、股价/大盘指数、汇率、油价、比赛比分、最新电影或政策）、"
    "具体外部机构/学校/景点/产品最新资料，或用户明确要求‘上网查一下/搜一下’时调用。"
    "注意：查天气用 get_weather，听泛泛的今日头条新闻用 get_news_from_chinanews，常规历史常识和闲聊不要调用此工具。"
)

WEB_SEARCH_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": _DEFAULT_DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词或清晰问题",
                }
            },
            "required": ["query"],
        },
    },
}


def _resolve_qwen_search_creds(conn: "ConnectionHandler", web_search_config: dict) -> tuple[str, str, str]:
    llm_map = conn.config.get("LLM", {}) or {}
    sel_llm = (conn.config.get("selected_module", {}) or {}).get("LLM") or ""
    qwen_cfg = llm_map.get("QwenFlash") or (llm_map.get(sel_llm) if isinstance(llm_map.get(sel_llm), dict) else {}) or {}

    base_url = (
        web_search_config.get("base_url")
        or qwen_cfg.get("base_url")
        or qwen_cfg.get("url")
        or "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1"
    ).rstrip("/")
    cfg_key = str(web_search_config.get("api_key") or "").strip()
    # 忽略 config.yaml 默认占位符 (如 mk-xxx / tvly-xxx / YOUR_xxx)，自动复用千问真实 Key
    if not cfg_key or cfg_key.endswith("-xxx") or "你的" in cfg_key or "YOUR_" in cfg_key:
        api_key = str(qwen_cfg.get("api_key") or "").strip()
    else:
        api_key = cfg_key
    model_name = web_search_config.get("model_name") or qwen_cfg.get("model_name") or "qwen-flash"
    return base_url, api_key, model_name


async def _search_qwen(base_url: str, api_key: str, model_name: str, query: str) -> str:
    """复用千问原生联网搜索 (enable_search + forced_search)，零新增密钥。"""
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model_name,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是一个精准的实时联网信息检索助手。请完全基于联网搜索到的最新网页结果，"
                    "用简洁准确的中文要点回答用户问题（保留关键数字、日期、机构或来源名称，总字数控制在 180 字以内）。"
                    "如果联网未搜到确切信息，直接回答“未查到确切最新数据”，严禁猜测或编造。"
                ),
            },
            {"role": "user", "content": query},
        ],
        "temperature": 0.2,
        "max_tokens": 320,
        "enable_thinking": False,
        "enable_search": True,
        "search_options": {"forced_search": True, "search_strategy": "turbo"},
    }
    logger.bind(tag=TAG).debug(f"千问联网搜索请求 | URL: {url} | model={model_name} | query={query}")
    response = None
    last_exc = None
    for attempt in range(2):
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(25.0, connect=10.0),
                trust_env=False,
            ) as client:
                response = await client.post(url, json=payload, headers=headers)
            break
        except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
            last_exc = exc
            if attempt == 0:
                logger.bind(tag=TAG).warning(f"千问联网搜索建连超时，立即重试一次: {exc}")
                continue
            raise
    if response is None and last_exc is not None:
        raise last_exc

    if response.status_code != 200:
        logger.bind(tag=TAG).error(
            f"千问联网搜索失败 | status={response.status_code} | body={response.text[:240]}"
        )
        return "抱歉，实时联网搜索暂时没有返回成功，请坦白告诉用户当前暂时查不到，严禁编造结果。"

    data = response.json()
    choices = data.get("choices") or []
    answer = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
    if not answer:
        return "抱歉，联网搜索暂未查到有效结果，请坦白告诉用户未查到，严禁编造内容。"

    return (
        f"【实时联网搜索结果】\n"
        f"查询：{query}\n"
        f"结果：{answer}\n\n"
        f"（请严格基于以上联网搜索到的真实信息用自然口语简短回复用户，严禁编造或篡改数字与事实）"
    )


async def _search_metaso(api_key: str, query: str, max_results: int) -> str:
    """调用秘塔搜索API"""
    url = "https://metaso.cn/api/v1/search"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "q": query,
        "size": max_results,
        "stream": False,
        "scope": "webpage",
        "includeSummary": True,
        "includeRawContent": False,
        "conciseSnippet": False,
    }
    logger.bind(tag=TAG).debug(f"秘塔搜索请求 | URL: {url} | payload: {payload}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(18.0, connect=8.0)) as client:
        response = await client.post(url, json=payload, headers=headers)
    data = response.json()
    logger.bind(tag=TAG).debug(f"秘塔搜索响应 | status: {response.status_code}")

    webpages = data.get("webpages", [])
    if not webpages:
        return "未找到相关搜索结果。"

    lines = ["【联网搜索结果】"]
    for i, item in enumerate(webpages, 1):
        title = item.get("title", "无标题")
        snippet = item.get("summary", "")
        date = item.get("date", "")
        lines.append(f"{i}. 标题：{title}")
        if date:
            lines.append(f"   日期：{date}")
        if snippet:
            lines.append(f"   摘要：{snippet}")

    return "\n".join(lines)


async def _search_tavily(api_key: str, query: str, max_results: int) -> str:
    """调用Tavily搜索API"""
    url = "https://api.tavily.com/search"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "query": query,
        "max_results": max_results,
        "search_depth": "advanced",
        "include_answer": "advanced",
    }
    logger.bind(tag=TAG).debug(f"Tavily搜索请求 | URL: {url} | payload: {payload}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(18.0, connect=8.0)) as client:
        response = await client.post(url, json=payload, headers=headers)
    data = response.json()
    logger.bind(tag=TAG).debug(f"Tavily搜索响应 | status: {response.status_code} | data: {data}")

    results = data.get("results", [])
    if not results:
        return "未找到相关搜索结果。"

    answer = data.get("answer", "")
    lines = [f"【联网搜索结果】\n总结：{answer}"]
    return "\n".join(lines)


async def _search_serply(api_key: str, query: str, max_results: int) -> str:
    """调用Serply搜索API"""
    url = "https://api.serply.io/v1/search"
    headers = {
        "X-Api-Key": api_key,
        "User-Agent": "xiaozhi-esp32-server",
    }
    params = {"q": query, "num": min(max_results, 10)}
    logger.bind(tag=TAG).debug(f"Serply搜索请求 | URL: {url} | params: {params}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(18.0, connect=8.0)) as client:
        response = await client.get(url, params=params, headers=headers)
    data = response.json()
    logger.bind(tag=TAG).debug(f"Serply搜索响应 | status: {response.status_code}")

    if response.status_code != 200:
        detail = data.get("detail", "") if isinstance(data, dict) else ""
        logger.bind(tag=TAG).error(
            f"Serply搜索失败 | status: {response.status_code} | detail: {detail}"
        )
        return "联网搜索请求失败，请检查API Key是否正确。"

    results = data.get("results", [])
    if not results:
        return "未找到相关搜索结果。"

    lines = ["【联网搜索结果】"]
    for i, item in enumerate(results[:max_results], 1):
        title = item.get("title", "无标题")
        snippet = item.get("description", "")
        lines.append(f"{i}. 标题：{title}")
        if snippet:
            lines.append(f"   摘要：{snippet}")

    return "\n".join(lines)


@register_function("web_search", WEB_SEARCH_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def web_search(conn: "ConnectionHandler", query: str = None):
    logger.bind(tag=TAG).info(f"web_search 被调用 | query={query}")
    if not query or not str(query).strip():
        return ActionResponse(Action.REQLLM, "请提供要上网查询的问题或关键词。", None)

    web_search_config = conn.config.get("plugins", {}).get("web_search", {}) or {}
    provider = (web_search_config.get("provider") or "qwen_search").lower()
    max_results = int(web_search_config.get("max_results", 3))
    logger.bind(tag=TAG).info(f"web_search 配置 | provider={provider} | query={query!r}")

    try:
        if provider in ("qwen_search", "qwen", "dashscope"):
            base_url, api_key, model_name = _resolve_qwen_search_creds(conn, web_search_config)
            if not api_key or "你的" in api_key:
                return ActionResponse(
                    Action.REQLLM,
                    "联网搜索功能尚未配置有效的千问 API Key，请检查配置。",
                    None,
                )
            result_text = await _search_qwen(base_url, api_key, model_name, str(query).strip())
        else:
            api_key = web_search_config.get("api_key", "")
            if not api_key:
                return ActionResponse(
                    Action.REQLLM,
                    "联网搜索功能未配置API Key，请在配置文件中填写。",
                    None,
                )
            if provider == "metaso":
                result_text = await _search_metaso(api_key, query, max_results)
            elif provider == "tavily":
                result_text = await _search_tavily(api_key, query, max_results)
            elif provider == "serply":
                result_text = await _search_serply(api_key, query, max_results)
            else:
                return ActionResponse(
                    Action.REQLLM,
                    f"联网搜索功能未配置或配置的搜索源无效（当前：{provider}），请检查配置。",
                    None,
                )
        logger.bind(tag=TAG).info(f"搜索结果组装完成:\n{result_text}")
    except httpx.TimeoutException:
        logger.bind(tag=TAG).error("联网搜索请求超时")
        result_text = "联网搜索请求超时，请坦白告诉用户网络一时没连上，严禁编造答案。"
    except httpx.HTTPStatusError as e:
        logger.bind(tag=TAG).error(f"联网搜索请求失败: {e}")
        result_text = "联网搜索请求失败，请坦白告诉用户暂时查不到，严禁编造答案。"
    except Exception as e:
        logger.bind(tag=TAG).error(f"联网搜索异常: {e}")
        result_text = "联网搜索出现异常，请坦白告诉用户暂时查不到，严禁编造答案。"

    return ActionResponse(Action.REQLLM, result_text, None)
