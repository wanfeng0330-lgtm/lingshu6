import httpx
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

DEFAULT_RSS_BY_KEY = {
    "default_rss_url": "https://www.chinanews.com.cn/rss/scroll-news.xml",
    "society_rss_url": "https://www.chinanews.com.cn/rss/society.xml",
    "world_rss_url": "https://www.chinanews.com.cn/rss/world.xml",
    "finance_rss_url": "https://www.chinanews.com.cn/rss/finance.xml",
    "it_rss_url": "https://www.chinanews.com.cn/rss/it.xml",
    "sports_rss_url": "https://www.chinanews.com.cn/rss/sports.xml",
    "culture_rss_url": "https://www.chinanews.com.cn/rss/culture.xml",
    "china_rss_url": "https://www.chinanews.com.cn/rss/china.xml",
}

GET_NEWS_FROM_CHINANEWS_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "get_news_from_chinanews",
        "description": (
            "获取今日或近期实时时事新闻头条（不用于历史故事、历史事件、人物传记或百科常识问答）。"
            "当用户明确询问'今天有什么新闻''最近有什么热点''来条新闻''播报今日新闻'"
            "'国际/社会/财经/科技/体育/国内新闻''换一条新闻''详细介绍这条新闻'时调用此工具。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "新闻类别，如综合、热点、社会、国际、财经、科技、体育、文化、国内。未指定时留空或填综合。",
                },
                "detail": {
                    "type": "boolean",
                    "description": "是否获取上一条新闻的详细内容，默认为false。仅当用户明确要求展开详细介绍上一条新闻时传true。",
                },
                "lang": {
                    "type": "string",
                    "description": "返回用户使用的语言code，例如zh_CN/zh_HK/en_US/ja_JP等，默认zh_CN",
                },
            },
            "required": ["lang"],
        },
    },
}


async def _http_get_with_fallback(url: str, timeout_s: float = 6.0) -> Optional[httpx.Response]:
    """先直连 (trust_env=False) 获取新闻，失败自动回退环境代理 (trust_env=True)。"""
    last_err = None
    for trust_env in (False, True):
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout_s, connect=3.0),
                follow_redirects=True,
                trust_env=trust_env,
            ) as client:
                resp = await client.get(url, headers=HEADERS)
            if resp.status_code == 200:
                return resp
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = str(exc)
    logger.bind(tag=TAG).warning(f"新闻请求失败 ({url}): {last_err}")
    return None


def _clean_html_snippet(raw_html: str) -> str:
    if not raw_html:
        return ""
    try:
        soup = BeautifulSoup(raw_html, "html.parser")
        txt = soup.get_text(" ", strip=True)
        return " ".join(txt.split())[:160]
    except Exception:
        return raw_html.strip()[:160]


async def fetch_news_from_rss(rss_url: str) -> list[dict]:
    """从 RSS 源获取最新新闻列表（按发布顺序保留最新条目）。"""
    try:
        resp = await _http_get_with_fallback(rss_url, timeout_s=6.0)
        if not resp or not resp.content:
            return []

        raw_xml = resp.content.decode("utf-8", errors="replace")
        root = ET.fromstring(raw_xml)

        news_items = []
        for item in root.findall(".//item"):
            title_el = item.find("title")
            link_el = item.find("link")
            desc_el = item.find("description")
            pub_el = item.find("pubDate")

            title = (title_el.text or "").strip() if title_el is not None else ""
            if not title:
                continue
            link = (link_el.text or "#").strip() if link_el is not None else "#"
            description = _clean_html_snippet((desc_el.text or "") if desc_el is not None else "")
            pub_date = (pub_el.text or "今日").strip() if pub_el is not None else "今日"

            news_items.append(
                {
                    "title": title,
                    "link": link,
                    "description": description or title,
                    "pubDate": pub_date,
                    "source": "中新网",
                }
            )
        return news_items
    except Exception as e:
        logger.bind(tag=TAG).error(f"解析RSS新闻失败 ({rss_url}): {e}")
        return []


async def fetch_news_from_newsnow(source_id: str = "thepaper") -> list[dict]:
    """自动兜底源：NewsNow 澎湃新闻/财联社实时热榜。"""
    try:
        url = f"https://newsnow.busiyi.world/api/s?id={source_id}"
        resp = await _http_get_with_fallback(url, timeout_s=6.0)
        if not resp:
            return []
        data = resp.json()
        items = data.get("items") or []
        results = []
        for it in items:
            title = str(it.get("title") or "").strip()
            if not title:
                continue
            link = str(it.get("url") or it.get("mobileUrl") or "#").strip()
            extra = it.get("extra") if isinstance(it.get("extra"), dict) else {}
            hover = str(extra.get("hover") or it.get("description") or "").strip()
            results.append(
                {
                    "title": title,
                    "link": link,
                    "description": _clean_html_snippet(hover) or title,
                    "pubDate": "今日实时",
                    "source": "澎湃新闻" if source_id == "thepaper" else "实时热点",
                }
            )
        return results
    except Exception as e:
        logger.bind(tag=TAG).error(f"NewsNow 兜底获取失败: {e}")
        return []


async def fetch_news_detail(url: str) -> str:
    """获取新闻详情页正文内容并总结"""
    try:
        resp = await _http_get_with_fallback(url, timeout_s=10.0)
        if not resp:
            return "无法获取详细内容"

        soup = BeautifulSoup(resp.content, "html.parser")
        content_div = soup.select_one(
            ".content_desc, .content, .left_zw, article, .article-content"
        )
        if content_div:
            paragraphs = content_div.find_all("p")
            content = "\n".join(
                [p.get_text().strip() for p in paragraphs if p.get_text().strip()]
            )
            return content[:2000] if content else "无法获取详细内容"
        paragraphs = soup.find_all("p")
        content = "\n".join(
            [p.get_text().strip() for p in paragraphs if p.get_text().strip()]
        )
        return content[:2000] if content else "无法获取详细内容"
    except Exception as e:
        logger.bind(tag=TAG).error(f"获取新闻详情失败: {e}")
        return "无法获取详细内容"


def map_category(category_text: Optional[str]) -> Optional[str]:
    """将用户输入的中文新闻类别映射到配置键名"""
    if not category_text:
        return None

    category_map = {
        "综合": "default_rss_url",
        "热点": "default_rss_url",
        "头条": "default_rss_url",
        "最新": "default_rss_url",
        "今日": "default_rss_url",
        "即时": "default_rss_url",
        "社会": "society_rss_url",
        "社会新闻": "society_rss_url",
        "民生": "society_rss_url",
        "国际": "world_rss_url",
        "国际新闻": "world_rss_url",
        "世界": "world_rss_url",
        "财经": "finance_rss_url",
        "财经新闻": "finance_rss_url",
        "金融": "finance_rss_url",
        "经济": "finance_rss_url",
        "股市": "finance_rss_url",
        "科技": "it_rss_url",
        "科技新闻": "it_rss_url",
        "数码": "it_rss_url",
        "互联网": "it_rss_url",
        "ai": "it_rss_url",
        "体育": "sports_rss_url",
        "体育新闻": "sports_rss_url",
        "文化": "culture_rss_url",
        "文娱": "culture_rss_url",
        "国内": "china_rss_url",
        "时政": "china_rss_url",
        "国内新闻": "china_rss_url",
    }

    normalized = category_text.lower().strip()
    if normalized in category_map:
        return category_map[normalized]
    for key, val in category_map.items():
        if key in normalized:
            return val
    return category_text


@register_function(
    "get_news_from_chinanews",
    GET_NEWS_FROM_CHINANEWS_FUNCTION_DESC,
    ToolType.SYSTEM_CTL,
)
async def get_news_from_chinanews(
    conn: "ConnectionHandler",
    category: str = None,
    detail: bool = False,
    lang: str = "zh_CN",
):
    """获取最新实时头条新闻并播报 2~3 条，或查询上一条新闻详情。"""
    try:
        is_detail = detail if isinstance(detail, bool) else str(detail).lower() == "true"
        if is_detail:
            if (
                not hasattr(conn, "last_news_link")
                or not conn.last_news_link
                or "link" not in conn.last_news_link
            ):
                return ActionResponse(
                    Action.REQLLM,
                    "抱歉，没有找到最近查询的新闻，请先获取最新新闻。",
                    None,
                )

            link = conn.last_news_link.get("link")
            title = conn.last_news_link.get("title", "未知标题")
            if not link or link == "#":
                return ActionResponse(
                    Action.REQLLM, "抱歉，该新闻没有可用的链接获取详细内容。", None
                )

            detail_content = await fetch_news_detail(link)
            if not detail_content or detail_content == "无法获取详细内容":
                return ActionResponse(
                    Action.REQLLM,
                    f"抱歉，暂时没法打开《{title}》的原文详情页，只能为你播报标题与摘要。",
                    None,
                )

            detail_report = (
                f"根据下列真实新闻详情，用{lang}回应用户：\n\n"
                f"新闻标题: {title}\n"
                f"详细内容: {detail_content}\n\n"
                "（请提取关键事实用自然口语总结播报，严禁编造原文未提及的信息）"
            )
            return ActionResponse(Action.REQLLM, detail_report, None)

        rss_config = conn.config.get("plugins", {}).get("get_news_from_chinanews", {})
        mapped_key = map_category(category) or "default_rss_url"
        rss_url = (
            rss_config.get(mapped_key)
            or DEFAULT_RSS_BY_KEY.get(mapped_key)
            or rss_config.get("default_rss_url")
            or DEFAULT_RSS_BY_KEY["default_rss_url"]
        )

        logger.bind(tag=TAG).info(
            f"获取实时新闻: 类别={category or '综合'}, key={mapped_key}, URL={rss_url}"
        )

        news_items = await fetch_news_from_rss(rss_url)
        if not news_items and rss_url != DEFAULT_RSS_BY_KEY["default_rss_url"]:
            news_items = await fetch_news_from_rss(DEFAULT_RSS_BY_KEY["default_rss_url"])

        if not news_items:
            fallback_src = "cls-depth" if mapped_key == "finance_rss_url" else "thepaper"
            logger.bind(tag=TAG).info(f"中新网 RSS 为空，自动切换澎湃/NewsNow 兜底 ({fallback_src})")
            news_items = await fetch_news_from_newsnow(fallback_src)

        if not news_items:
            return ActionResponse(
                Action.REQLLM,
                "抱歉，实时新闻接口暂时连不上。（请坦白告诉用户当前暂时拉取不到新闻，严禁编造任何新闻）",
                None,
            )

        # 按最新顺序取 3 条，同连接连续追问“换一条/还有吗”自动顺延翻页
        cursor_map = getattr(conn, "_news_cursor_map", None)
        if not isinstance(cursor_map, dict):
            cursor_map = {}
            conn._news_cursor_map = cursor_map
        cursor = int(cursor_map.get(mapped_key, 0))
        if cursor >= len(news_items):
            cursor = 0
        selected_batch = news_items[cursor : cursor + 3]
        if not selected_batch:
            selected_batch = news_items[:3]
            cursor = 0
        cursor_map[mapped_key] = (cursor + len(selected_batch)) % max(1, len(news_items))

        first_news = selected_batch[0]
        conn.last_news_link = {
            "link": first_news.get("link", "#"),
            "title": first_news.get("title", "未知标题"),
        }

        lines = [
            f"以下是刚刚从{first_news.get('source', '实时新闻源')}获取的今日最新新闻列表（类别：{category or '综合头条'}）：",
            "",
        ]
        for i, item in enumerate(selected_batch, 1):
            lines.append(f"{i}. 标题：{item['title']}")
            if item.get("pubDate"):
                lines.append(f"   发布时间：{item['pubDate']}")
            if item.get("description") and item["description"] != item["title"]:
                lines.append(f"   摘要：{item['description']}")

        lines.append(
            "\n（请严格基于以上实时新闻列表，挑选 2 到 3 条用自然简短口语向用户播报，"
            "严禁编造未出现在上方列表中的新闻！若用户想深入了解第一条，可告知可以说‘详细介绍第一条’）"
        )
        return ActionResponse(Action.REQLLM, "\n".join(lines), None)

    except Exception as e:
        logger.bind(tag=TAG).error(f"获取新闻出错: {e}")
        return ActionResponse(
            Action.REQLLM,
            "抱歉，获取新闻时发生异常，请稍后再试。（请如实告知用户，严禁编造新闻）",
            None,
        )
