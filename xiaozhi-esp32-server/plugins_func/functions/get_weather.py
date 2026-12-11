import re
from urllib.parse import quote
import httpx
from bs4 import BeautifulSoup
from config.logger import setup_logging
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from core.utils.util import get_ip_info, is_private_ip
from typing import TYPE_CHECKING, Optional, Tuple

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__
logger = setup_logging()

DEPRECATED_DEMO_QWEATHER_KEY = "a861d0d5e7bf4ee1a83d9a9e4f96d4da"

GET_WEATHER_FUNCTION_DESC = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": (
            "查询实时天气与未来几天预报。只要用户询问今天/明天/未来天气、气温、冷不冷、"
            "穿衣建议、是否下雨或任意城市天气，必须调用此工具；未指明城市时 location 留空即可自动查本地默认城市。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "location": {
                    "type": "string",
                    "description": "地点名，例如北京、上海、杭州。未指定城市时可留空或省略，默认查本地城市。",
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

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

# 内置全国主要城市精准经纬度表（直接命中免地理编码）
CN_CITY_COORDS: dict[str, Tuple[float, float, str]] = {
    "北京": (39.9042, 116.4074, "北京"),
    "上海": (31.2304, 121.4737, "上海"),
    "广州": (23.1291, 113.2644, "广州"),
    "深圳": (22.5431, 114.0579, "深圳"),
    "杭州": (30.2741, 120.1551, "杭州"),
    "成都": (30.5728, 104.0668, "成都"),
    "重庆": (29.5630, 106.5516, "重庆"),
    "武汉": (30.5928, 114.3055, "武汉"),
    "南京": (32.0603, 118.7969, "南京"),
    "西安": (34.3416, 108.9398, "西安"),
    "天津": (39.0842, 117.2009, "天津"),
    "苏州": (31.2989, 120.5853, "苏州"),
    "郑州": (34.7466, 113.6254, "郑州"),
    "长沙": (28.2282, 112.9388, "长沙"),
    "沈阳": (41.8057, 123.4315, "沈阳"),
    "青岛": (36.0671, 120.3826, "青岛"),
    "哈尔滨": (45.8038, 126.5350, "哈尔滨"),
    "济南": (36.6512, 117.1201, "济南"),
    "福州": (26.0745, 119.2965, "福州"),
    "厦门": (24.4798, 118.0894, "厦门"),
    "合肥": (31.8206, 117.2272, "合肥"),
    "昆明": (24.8801, 102.8329, "昆明"),
    "长春": (43.8171, 125.3235, "长春"),
    "大连": (38.9140, 121.6147, "大连"),
    "太原": (37.8706, 112.5489, "太原"),
    "石家庄": (38.0428, 114.5149, "石家庄"),
    "呼和浩特": (40.8426, 111.7492, "呼和浩特"),
    "兰州": (36.0611, 103.8343, "兰州"),
    "乌鲁木齐": (43.8256, 87.6168, "乌鲁木齐"),
    "拉萨": (29.6525, 91.1721, "拉萨"),
    "海口": (20.0440, 110.1983, "海口"),
    "三亚": (18.2528, 109.5120, "三亚"),
    "贵阳": (26.6477, 106.6302, "贵阳"),
    "南宁": (22.8170, 108.3665, "南宁"),
    "南昌": (28.6829, 115.8582, "南昌"),
    "银川": (38.4872, 106.2309, "银川"),
    "西宁": (36.6171, 101.7782, "西宁"),
    "香港": (22.3193, 114.1694, "香港"),
    "澳门": (22.1987, 113.5439, "澳门"),
    "台北": (25.0330, 121.5654, "台北"),
    "无锡": (31.4912, 120.3119, "无锡"),
    "宁波": (29.8683, 121.5440, "宁波"),
    "佛山": (23.0215, 113.1214, "佛山"),
    "东莞": (23.0207, 113.7518, "东莞"),
    "珠海": (22.2710, 113.5767, "珠海"),
    "烟台": (37.4638, 121.4479, "烟台"),
    "温州": (27.9938, 120.6994, "温州"),
    "保定": (38.8739, 115.4648, "保定"),
    "唐山": (39.6309, 118.1802, "唐山"),
}

# WMO 天气代码中文映射 (0-99)
WMO_WEATHER_CODE_MAP: dict[int, str] = {
    0: "晴",
    1: "晴间多云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "毛毛雨",
    53: "小到中毛毛雨",
    55: "浓毛毛雨",
    56: "轻冻毛毛雨",
    57: "冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "小冻雨",
    67: "冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "小阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "大阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "强雷阵雨伴冰雹",
}

# 天气代码 https://dev.qweather.com/docs/resource/icons/#weather-icons
WEATHER_CODE_MAP = {
    "100": "晴",
    "101": "多云",
    "102": "少云",
    "103": "晴间多云",
    "104": "阴",
    "150": "晴",
    "151": "多云",
    "152": "少云",
    "153": "晴间多云",
    "300": "阵雨",
    "301": "强阵雨",
    "302": "雷阵雨",
    "303": "强雷阵雨",
    "304": "雷阵雨伴有冰雹",
    "305": "小雨",
    "306": "中雨",
    "307": "大雨",
    "308": "极端降雨",
    "309": "毛毛雨/细雨",
    "310": "暴雨",
    "311": "大暴雨",
    "312": "特大暴雨",
    "313": "冻雨",
    "314": "小到中雨",
    "315": "中到大雨",
    "316": "大到暴雨",
    "317": "暴雨到大暴雨",
    "318": "大暴雨到特大暴雨",
    "350": "阵雨",
    "351": "强阵雨",
    "399": "雨",
    "400": "小雪",
    "401": "中雪",
    "402": "大雪",
    "403": "暴雪",
    "404": "雨夹雪",
    "405": "雨雪天气",
    "406": "阵雨夹雪",
    "407": "阵雪",
    "408": "小到中雪",
    "409": "中到大雪",
    "410": "大到暴雪",
    "456": "阵雨夹雪",
    "457": "阵雪",
    "499": "雪",
    "500": "薄雾",
    "501": "雾",
    "502": "霾",
    "503": "扬沙",
    "504": "浮尘",
    "507": "沙尘暴",
    "508": "强沙尘暴",
    "509": "浓雾",
    "510": "强浓雾",
    "511": "中度霾",
    "512": "重度霾",
    "513": "严重霾",
    "514": "大雾",
    "515": "特强浓雾",
    "900": "热",
    "901": "冷",
    "999": "未知",
}


async def _http_get_with_fallback(url: str, timeout_s: float = 6.0) -> Optional[httpx.Response]:
    """先直连 (trust_env=False) 获取数据，失败再降级走环境代理 (trust_env=True)。"""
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
    logger.bind(tag=TAG).debug(f"GET {url} 两级尝试均失败: {last_err}")
    return None


def _normalize_city_name(location: str) -> str:
    clean = (location or "").strip()
    clean = re.sub(r"(特别行政区|自治区|市|省|地区|州|县|区)$", "", clean).strip()
    return clean or (location or "").strip()


async def _fetch_qweather_report(location: str, api_key: str, api_host: str) -> Optional[str]:
    """仅当用户配置了自己的有效和风天气 Key 时尝试抓取。"""
    if not api_key or api_key == DEPRECATED_DEMO_QWEATHER_KEY or "你的" in api_key:
        return None
    try:
        geo_url = f"https://{api_host}/geo/v2/city/lookup?key={api_key}&location={quote(location)}&lang=zh"
        resp = await _http_get_with_fallback(geo_url, timeout_s=5.0)
        if not resp:
            return None
        data = resp.json()
        if data.get("error") is not None or not data.get("location"):
            return None
        city_info = data["location"][0]
        page_resp = await _http_get_with_fallback(city_info["fxLink"], timeout_s=8.0)
        if not page_resp:
            return None
        soup = BeautifulSoup(page_resp.text, "html.parser")
        city_name = soup.select_one("h1.c-submenu__location").get_text(strip=True)
        current_abstract = soup.select_one(".c-city-weather-current .current-abstract")
        current_abstract = current_abstract.get_text(strip=True) if current_abstract else "未知"

        current_basic = {}
        for item in soup.select(".c-city-weather-current .current-basic .current-basic___item"):
            parts = item.get_text(strip=True, separator=" ").split(" ")
            if len(parts) == 2:
                current_basic[parts[1]] = parts[0]

        temps_list = []
        for row in soup.select(".city-forecast-tabs__row")[:7]:
            date = row.select_one(".date-bg .date").get_text(strip=True)
            weather_code = row.select_one(".date-bg .icon")["src"].split("/")[-1].split(".")[0]
            weather = WEATHER_CODE_MAP.get(weather_code, "未知")
            temps = [span.get_text(strip=True) for span in row.select(".tmp-cont .temp")]
            high_temp, low_temp = (temps[0], temps[-1]) if len(temps) >= 2 else (None, None)
            temps_list.append((date, weather, high_temp, low_temp))

        report = f"您查询的位置是：{city_name}\n\n当前天气: {current_abstract}\n"
        if current_basic:
            report += "详细参数：\n"
            for k, v in current_basic.items():
                if v != "0":
                    report += f"  · {k}: {v}\n"
        report += "\n未来7天预报：\n"
        for date, w, hi, lo in temps_list:
            report += f"{date}: {w}，气温 {lo}~{hi}\n"
        report += "\n（请严格依据以上实时气温与天气数据用自然口语回答，严禁编造与数据不符的气温或晴雨）"
        return report
    except Exception as exc:
        logger.bind(tag=TAG).warning(f"和风天气查询异常，自动降级至 Open-Meteo: {exc}")
        return None


async def _resolve_coords_open_meteo(location: str) -> Optional[Tuple[float, float, str]]:
    clean = _normalize_city_name(location)
    if clean in CN_CITY_COORDS:
        return CN_CITY_COORDS[clean]
    if location in CN_CITY_COORDS:
        return CN_CITY_COORDS[location]

    for query_name in (clean, location):
        if not query_name:
            continue
        url = f"https://geocoding-api.open-meteo.com/v1/search?name={quote(query_name)}&count=1&language=zh"
        resp = await _http_get_with_fallback(url, timeout_s=6.0)
        if not resp:
            continue
        try:
            data = resp.json()
            results = data.get("results") or []
            if results:
                r0 = results[0]
                return (
                    float(r0["latitude"]),
                    float(r0["longitude"]),
                    str(r0.get("name") or query_name),
                )
        except Exception:
            continue
    return None


async def _fetch_open_meteo_report(location: str) -> Optional[str]:
    coords = await _resolve_coords_open_meteo(location)
    if not coords:
        return None
    lat, lon, display_city = coords
    url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat:.4f}&longitude={lon:.4f}"
        f"&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m"
        f"&daily=weather_code,temperature_2m_max,temperature_2m_min"
        f"&timezone=Asia%2FShanghai&forecast_days=7"
    )
    resp = await _http_get_with_fallback(url, timeout_s=7.0)
    if not resp:
        return None
    try:
        data = resp.json()
        cur = data.get("current") or {}
        daily = data.get("daily") or {}
        wmo = int(cur.get("weather_code", -1))
        cur_weather = WMO_WEATHER_CODE_MAP.get(wmo, "多云")
        temp_c = cur.get("temperature_2m")
        feels_c = cur.get("apparent_temperature")
        humidity = cur.get("relative_humidity_2m")
        wind_kmh = cur.get("wind_speed_10m")

        report = (
            f"您查询的位置是：{display_city}\n\n"
            f"当前天气: {cur_weather}，实时气温 {temp_c}℃"
        )
        if feels_c is not None:
            report += f"（体感温度 {feels_c}℃）"
        report += "\n详细参数：\n"
        if humidity is not None:
            report += f"  · 相对湿度: {humidity}%\n"
        if wind_kmh is not None:
            report += f"  · 风速: {wind_kmh} km/h\n"

        dates = daily.get("time") or []
        codes = daily.get("weather_code") or []
        tmaxs = daily.get("temperature_2m_max") or []
        tmins = daily.get("temperature_2m_min") or []
        if dates:
            report += "\n未来7天预报：\n"
            for idx, d in enumerate(dates[:7]):
                dw = WMO_WEATHER_CODE_MAP.get(int(codes[idx]), "未知") if idx < len(codes) else "未知"
                hi = tmaxs[idx] if idx < len(tmaxs) else "--"
                lo = tmins[idx] if idx < len(tmins) else "--"
                report += f"{d}: {dw}，气温 {lo}℃~{hi}℃\n"

        report += "\n（请严格依据以上实时气温与天气数据用自然口语回答，严禁编造与数据不符的气温或晴雨）"
        return report
    except Exception as exc:
        logger.bind(tag=TAG).warning(f"Open-Meteo 解析失败: {exc}")
        return None


async def _fetch_wttr_report(location: str) -> Optional[str]:
    clean = _normalize_city_name(location)
    url = f"https://wttr.in/{quote(clean)}?format=j1&lang=zh"
    resp = await _http_get_with_fallback(url, timeout_s=7.0)
    if not resp:
        return None
    try:
        data = resp.json()
        cur_list = data.get("current_condition") or []
        if not cur_list:
            return None
        cur = cur_list[0]
        temp_c = cur.get("temp_C")
        feels_c = cur.get("FeelsLikeC")
        humidity = cur.get("humidity")
        wind_kmh = cur.get("windspeedKmph")
        desc = (
            (cur.get("lang_zh") or [{}])[0].get("value")
            or (cur.get("weatherDesc") or [{}])[0].get("value")
            or "未知"
        )
        report = (
            f"您查询的位置是：{clean}\n\n"
            f"当前天气: {desc}，实时气温 {temp_c}℃（体感温度 {feels_c}℃）\n"
            f"详细参数：\n  · 相对湿度: {humidity}%\n  · 风速: {wind_kmh} km/h\n"
        )
        weather_days = data.get("weather") or []
        if weather_days:
            report += "\n未来预报：\n"
            for day in weather_days[:3]:
                d = day.get("date", "")
                lo = day.get("mintempC", "--")
                hi = day.get("maxtempC", "--")
                report += f"{d}: 气温 {lo}℃~{hi}℃\n"
        report += "\n（请严格依据以上实时气温与天气数据用自然口语回答，严禁编造与数据不符的气温或晴雨）"
        return report
    except Exception as exc:
        logger.bind(tag=TAG).warning(f"wttr.in 解析失败: {exc}")
        return None


@register_function("get_weather", GET_WEATHER_FUNCTION_DESC, ToolType.SYSTEM_CTL)
async def get_weather(conn: "ConnectionHandler", location: str = None, lang: str = "zh_CN"):
    from core.utils.cache.manager import cache_manager, CacheType

    weather_config = conn.config.get("plugins", {}).get("get_weather", {})
    api_host = weather_config.get("api_host", "mj7p3y7naa.re.qweatherapi.com")
    api_key = weather_config.get("api_key", "")
    default_location = weather_config.get("default_location", "北京") or "北京"
    client_ip = getattr(conn, "client_ip", "") or ""

    loc = (location or "").strip()
    if not loc:
        if client_ip and not is_private_ip(client_ip):
            cached_ip_info = cache_manager.get(CacheType.IP_INFO, client_ip)
            if cached_ip_info:
                loc = (cached_ip_info.get("city") or "").strip()
            else:
                ip_info = get_ip_info(client_ip, logger)
                if ip_info:
                    cache_manager.set(CacheType.IP_INFO, client_ip, ip_info)
                    loc = (ip_info.get("city") or "").strip()
        if not loc:
            loc = default_location

    loc = _normalize_city_name(loc) or default_location

    weather_cache_key = f"full_weather_{loc}_{lang}"
    cached_weather_report = cache_manager.get(CacheType.WEATHER, weather_cache_key)
    if cached_weather_report:
        return ActionResponse(Action.REQLLM, cached_weather_report, None)

    weather_report = await _fetch_qweather_report(loc, api_key, api_host)
    if not weather_report:
        weather_report = await _fetch_open_meteo_report(loc)
    if not weather_report:
        weather_report = await _fetch_wttr_report(loc)

    if not weather_report:
        return ActionResponse(
            Action.REQLLM,
            f"抱歉，暂时未能获取到{loc}的实时天气数据，请稍后再试或告知我再查一次。（请坦白告诉用户当前天气接口暂时连不上，严禁编造气温和天气）",
            None,
        )

    cache_manager.set(CacheType.WEATHER, weather_cache_key, weather_report)
    logger.bind(tag=TAG).info(f"实时天气获取成功: location={loc}")
    return ActionResponse(Action.REQLLM, weather_report, None)
