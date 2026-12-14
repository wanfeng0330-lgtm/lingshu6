"""灵枢智护 V5.5 · 主动健康与生活关怀调度引擎（Proactive AI Care & Companion Engine）。

架构参考并吸收两套已下载核验的 GitHub 开源项目核心设计，并结合灵枢本地毫米波雷达 + QRing 指环深度定制：
1. 参考 `chenyinsu/Esp32-Xiaozhi-ElderlyCare-Website`（Reminder 实体与服务）：
   - 多类型提醒模型（medication 用药 / health_check 测量喝水 / appointment 复诊 / life 通用重要事项）；
   - 重复周期（once / daily / workdays / weekends）与用药依从率（is_taken / ack_date）统计闭环；
2. 参考 `thinkwee/HiMe`（TriggerEvaluator + ScheduledFreshnessMixin + PushReportTool）：
   - 数据新鲜度门控（显式标注指环读数时效，绝不把过期数据当成当前体征误报）；
   - 无人延迟队列（雷达检测到房内无人时不空喊，缓存为 pending_presence，待人回到桌前自动补播）；
   - 周期巡检 + 事件触发 + 分级防骚扰冷却 + 双形态输出（短口语 speech 给 ESP32，完整决策日志推 SSE 控制台）。

四大主动场景：
1. 晨间雷达靠近自动播报（昨晚睡眠 + 今早心率血氧 + 真实天气 + 实时新闻 + 今日日程）；
2. 定时用药与任意重要事项闭环提醒（支持语音/控制台增删查打卡，未确认 +15min 复提醒、+30min 推家属告警）；
3. 长时间久坐主动发起对话（结合长期记忆或当天热点新闻温柔破冰聊天 + 提醒起身喝水）；
4. AI 自主重要事项巡检（综合天气突变、指环低电量、异常睡眠/心率、长期记忆与日程，由大模型自主判断是否值得开口）。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import httpx
import yaml

from .event_bus import event_bus
from .health_history_store import RING_TIMEZONE, health_history_store
from .memory_bridge import memory_bridge
from .proactive_bridge import push_proactive_speech
from .rasc_gate import evaluate_rasc
from .state_store import state_store
from .utterance_store import utterance_store
from .voice_config_manager import get_console_settings

logger = logging.getLogger("lingshu.edge.proactive_engine")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
PROACTIVE_DB_PATH = Path(os.getenv("LINGSHU_PROACTIVE_DB_PATH") or (DATA_DIR / "proactive_care.db"))
REPO_ROOT = Path(__file__).resolve().parents[2]
XIAOZHI_CONFIG = Path(os.getenv("XIAOZHI_CONFIG_PATH") or (REPO_ROOT / "xiaozhi-esp32-server" / "data" / ".config.yaml"))

VALID_CATEGORIES = ("medication", "health_check", "appointment", "life", "custom")
CATEGORY_LABELS = {
    "medication": "用药提醒",
    "health_check": "健康测量/习惯",
    "appointment": "复诊/预约",
    "life": "重要事项",
    "custom": "自定义提醒",
}
VALID_REPEATS = ("once", "daily", "workdays", "weekends")
VALID_PRIORITIES = ("low", "medium", "high", "critical")

DEFAULT_PREFS: dict[str, Any] = {
    "enabled": True,
    "morning_briefing_enabled": True,
    "morning_window_start": "06:30",
    "morning_window_end": "10:30",
    "morning_last_date": "",
    "sedentary_chat_enabled": True,
    "sedentary_threshold_min": 45,
    "ai_autonomous_scan_enabled": True,
    "ai_scan_interval_min": 30,
    "quiet_start": "22:30",
    "quiet_end": "06:30",
    "global_cooldown_min": 20,
    "sedentary_cooldown_min": 60,
    "city": "北京",
}

_WMO_CN = {
    0: "晴朗", 1: "大部晴朗", 2: "多云", 3: "阴天",
    45: "有雾", 48: "冻雾",
    51: "毛毛雨", 53: "小雨", 55: "中雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    71: "小雪", 73: "中雪", 75: "大雪",
    80: "阵雨", 81: "中阵雨", 82: "强阵雨",
    95: "雷阵雨", 96: "雷雨夹雹", 99: "强雷雨",
}


_CN_CITY_COORDS: dict[str, tuple[float, float]] = {
    "北京": (39.9042, 116.4074),
    "上海": (31.2304, 121.4737),
    "广州": (23.1291, 113.2644),
    "深圳": (22.5431, 114.0579),
    "杭州": (30.2741, 120.1551),
    "成都": (30.5728, 104.0668),
    "重庆": (29.5630, 106.5516),
    "武汉": (30.5928, 114.3055),
    "南京": (32.0603, 118.7969),
    "西安": (34.3416, 108.9398),
    "天津": (39.0842, 117.2009),
}


def _now_local() -> dt.datetime:
    return dt.datetime.now(RING_TIMEZONE)


def _today_str() -> str:
    return _now_local().strftime("%Y-%m-%d")


def _parse_hhmm(value: str, fallback: tuple[int, int]) -> tuple[int, int]:
    m = re.match(r"^\s*(\d{1,2})\s*[:：]\s*(\d{1,2})\s*$", str(value or ""))
    if not m:
        return fallback
    h, mi = int(m.group(1)), int(m.group(2))
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return h, mi
    return fallback


def _in_time_window(now_hm: tuple[int, int], start_str: str, end_str: str) -> bool:
    sh, sm = _parse_hhmm(start_str, (0, 0))
    eh, em = _parse_hhmm(end_str, (0, 0))
    cur = now_hm[0] * 60 + now_hm[1]
    st = sh * 60 + sm
    ed = eh * 60 + em
    if st == ed:
        return False
    if st < ed:
        return st <= cur <= ed
    # 跨午夜时段（如 22:30 ~ 06:30）
    return cur >= st or cur <= ed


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


def _clean_spoken_text(raw: str, max_chars: int = 120) -> str:
    txt = re.sub(r"[*#`>\[\]（）()]+", "", (raw or "").strip())
    txt = re.sub(r"\s+", " ", txt).strip()
    if len(txt) > max_chars:
        txt = txt[:max_chars].rstrip("，,、；;") + "。"
    return txt


class ProactiveCareEngine:
    """统一管理日程用药提醒、晨间雷达简报、久坐主动聊天与 AI 自主重要事项巡检。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path or PROACTIVE_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

        self._weather_cache: dict[str, Any] = {"ts": 0.0, "city": "", "data": None}
        self._news_cache: dict[str, Any] = {"ts": 0.0, "items": []}
        self._last_global_proactive_mono: float = 0.0
        self._last_sedentary_chat_mono: float = 0.0
        self._last_ai_scan_mono: float = 0.0
        self._last_user_activity_mono: float = 0.0
        self._presence_started_mono: float | None = None
        self._run_lock = asyncio.Lock()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    content TEXT DEFAULT '',
                    category TEXT DEFAULT 'life',
                    remind_time TEXT NOT NULL,
                    remind_date TEXT DEFAULT '',
                    repeat_type TEXT DEFAULT 'daily',
                    priority TEXT DEFAULT 'medium',
                    require_ack INTEGER DEFAULT 0,
                    enabled INTEGER DEFAULT 1,
                    last_fired_date TEXT DEFAULT '',
                    last_fired_at TEXT DEFAULT '',
                    ack_date TEXT DEFAULT '',
                    ack_at TEXT DEFAULT '',
                    retry_count INTEGER DEFAULT 0,
                    pending_presence INTEGER DEFAULT 0,
                    pending_since TEXT DEFAULT '',
                    created_by TEXT DEFAULT 'console',
                    created_at TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS proactive_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    trigger_kind TEXT NOT NULL,
                    category TEXT DEFAULT '',
                    topic TEXT DEFAULT '',
                    speech TEXT NOT NULL,
                    delivered INTEGER DEFAULT 0,
                    delivery_status TEXT DEFAULT '',
                    detail TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS proactive_prefs (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                """
            )
            # 写入默认配置（不覆盖已有用户配置）
            for k, v in DEFAULT_PREFS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO proactive_prefs(k, v) VALUES (?, ?)",
                    (k, json.dumps(v, ensure_ascii=False)),
                )

    # ------------------------------------------------------------------
    # 配置读写
    # ------------------------------------------------------------------
    def get_prefs(self) -> dict[str, Any]:
        out = dict(DEFAULT_PREFS)
        with self._conn() as conn:
            for row in conn.execute("SELECT k, v FROM proactive_prefs").fetchall():
                try:
                    out[row["k"]] = json.loads(row["v"])
                except Exception:
                    out[row["k"]] = row["v"]
        return out

    def update_prefs(self, updates: dict[str, Any]) -> dict[str, Any]:
        allowed = set(DEFAULT_PREFS.keys())
        with self._conn() as conn:
            for k, v in updates.items():
                if k in allowed and v is not None:
                    conn.execute(
                        "INSERT INTO proactive_prefs(k, v) VALUES (?, ?) "
                        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                        (k, json.dumps(v, ensure_ascii=False)),
                    )
        prefs = self.get_prefs()
        event_bus.publish("proactive_state_upd", {"prefs": prefs})
        return prefs

    def _set_pref(self, key: str, value: Any) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO proactive_prefs(k, v) VALUES (?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def note_user_activity(self) -> None:
        """用户刚与小灵对话过，推迟久坐破冰聊天以免显得突兀。"""
        self._last_user_activity_mono = time.monotonic()

    # ------------------------------------------------------------------
    # 提醒 / 用药计划 CRUD 与闭环打卡（吸收 ElderlyCare-Website 实体设计）
    # ------------------------------------------------------------------
    def _serialize_reminder(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        today = _today_str()
        d["category_label"] = CATEGORY_LABELS.get(d.get("category", "life"), "重要事项")
        d["require_ack"] = bool(d.get("require_ack"))
        d["enabled"] = bool(d.get("enabled"))
        d["pending_presence"] = bool(d.get("pending_presence"))
        d["fired_today"] = d.get("last_fired_date") == today
        d["acked_today"] = d.get("ack_date") == today
        return d

    def list_reminders(self, *, only_enabled: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM reminders"
        if only_enabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY remind_time ASC, id ASC"
        with self._conn() as conn:
            rows = conn.execute(sql).fetchall()
        return [self._serialize_reminder(r) for r in rows]

    def create_reminder(
        self,
        *,
        title: str,
        remind_time: str = "",
        content: str = "",
        category: str = "life",
        repeat_type: str = "daily",
        remind_date: str = "",
        priority: str = "medium",
        require_ack: bool | None = None,
        delay_minutes: int | None = None,
        created_by: str = "console",
    ) -> dict[str, Any]:
        clean_title = (title or "").strip()
        if not clean_title:
            raise ValueError("提醒标题不能为空")

        cat = category if category in VALID_CATEGORIES else "life"
        rep = repeat_type if repeat_type in VALID_REPEATS else "daily"
        prio = priority if priority in VALID_PRIORITIES else ("high" if cat == "medication" else "medium")
        if require_ack is None:
            require_ack = cat == "medication" or prio in ("high", "critical")

        now = _now_local()
        if delay_minutes is not None and int(delay_minutes) > 0:
            target = now + dt.timedelta(minutes=int(delay_minutes))
            r_time = target.strftime("%H:%M")
            r_date = target.strftime("%Y-%m-%d")
            rep = "once"
        else:
            hh, mm = _parse_hhmm(remind_time, (now.hour, now.minute))
            r_time = f"{hh:02d}:{mm:02d}"
            r_date = (remind_date or "").strip()
            if rep == "once" and not r_date:
                candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if candidate <= now:
                    candidate += dt.timedelta(days=1)
                r_date = candidate.strftime("%Y-%m-%d")
            elif r_date.lower() in ("today", "今天"):
                r_date = now.strftime("%Y-%m-%d")
            elif r_date.lower() in ("tomorrow", "明天"):
                r_date = (now + dt.timedelta(days=1)).strftime("%Y-%m-%d")

        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO reminders(
                    title, content, category, remind_time, remind_date, repeat_type,
                    priority, require_ack, enabled, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    clean_title[:80],
                    (content or "").strip()[:200],
                    cat,
                    r_time,
                    r_date,
                    rep,
                    prio,
                    1 if require_ack else 0,
                    created_by,
                    now.isoformat(timespec="seconds"),
                ),
            )
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (cur.lastrowid,)).fetchone()
        rec = self._serialize_reminder(row)
        event_bus.publish("reminder_upd", {"action": "created", "reminder": rec})
        return rec

    def delete_reminder(self, reminder_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM reminders WHERE id = ?", (int(reminder_id),))
            deleted = cur.rowcount > 0
        if deleted:
            event_bus.publish("reminder_upd", {"action": "deleted", "id": int(reminder_id)})
        return deleted

    def delete_reminder_by_keyword(self, keyword: str) -> dict[str, Any] | None:
        kw = (keyword or "").strip().lower()
        if not kw:
            return None
        for r in self.list_reminders():
            if kw in r["title"].lower() or kw in (r.get("content") or "").lower():
                self.delete_reminder(r["id"])
                return r
        return None

    def acknowledge_reminder(self, reminder_id: int | None = None, keyword: str = "") -> dict[str, Any] | None:
        """确认今日用药/提醒已完成（支持按 ID、关键词，或自动匹配最近刚触发的待确认提醒）。"""
        today = _today_str()
        now_iso = _now_local().isoformat(timespec="seconds")
        target_id = reminder_id

        with self._conn() as conn:
            if target_id is None:
                rows = conn.execute(
                    "SELECT * FROM reminders WHERE enabled = 1 ORDER BY last_fired_at DESC, remind_time ASC"
                ).fetchall()
                kw = (keyword or "").strip().lower()
                # 1. 关键词优先匹配今日未打卡项
                if kw:
                    for r in rows:
                        if r["ack_date"] != today and (kw in r["title"].lower() or kw in (r["content"] or "").lower()):
                            target_id = r["id"]
                            break
                # 2. 匹配今日刚触发且未确认的项
                if target_id is None:
                    for r in rows:
                        if r["last_fired_date"] == today and r["ack_date"] != today:
                            target_id = r["id"]
                            break
                # 3. 匹配今日任意未打卡的用药项
                if target_id is None:
                    for r in rows:
                        if r["category"] == "medication" and r["ack_date"] != today:
                            target_id = r["id"]
                            break
            if target_id is None:
                return None

            conn.execute(
                """
                UPDATE reminders
                SET ack_date = ?, ack_at = ?, pending_presence = 0, pending_since = '', retry_count = 0
                WHERE id = ?
                """,
                (today, now_iso, int(target_id)),
            )
            row = conn.execute("SELECT * FROM reminders WHERE id = ?", (int(target_id),)).fetchone()

        if row is None:
            return None
        rec = self._serialize_reminder(row)
        event_bus.publish("reminder_upd", {"action": "acked", "reminder": rec})
        return rec

    def get_adherence_summary(self) -> dict[str, Any]:
        today = _today_str()
        weekday = _now_local().weekday()
        items = self.list_reminders(only_enabled=True)
        due_today = [r for r in items if self._is_scheduled_for_day(r, today, weekday)]
        med_today = [r for r in due_today if r["category"] == "medication"]
        med_acked = [r for r in med_today if r["acked_today"]]
        rate = round(len(med_acked) / len(med_today) * 100) if med_today else 100
        return {
            "date": today,
            "total_today": len(due_today),
            "medication_total": len(med_today),
            "medication_taken": len(med_acked),
            "medication_adherence_pct": rate,
            "pending_presence_count": sum(1 for r in due_today if r["pending_presence"]),
        }

    def list_logs(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM proactive_log ORDER BY id DESC LIMIT ?",
                (max(1, min(100, int(limit))),),
            ).fetchall()
        return [dict(r) for r in rows]

    def _record_log(
        self,
        *,
        trigger_kind: str,
        category: str,
        topic: str,
        speech: str,
        delivered: bool,
        delivery_status: str,
        detail: str = "",
    ) -> dict[str, Any]:
        now_iso = _now_local().isoformat(timespec="seconds")
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO proactive_log(
                    created_at, trigger_kind, category, topic, speech, delivered, delivery_status, detail
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (now_iso, trigger_kind, category, topic, speech, 1 if delivered else 0, delivery_status, detail),
            )
            row = conn.execute("SELECT * FROM proactive_log WHERE id = ?", (cur.lastrowid,)).fetchone()
        rec = dict(row)
        event_bus.publish("proactive_engine_log", rec)
        return rec

    @staticmethod
    def _is_scheduled_for_day(r: dict[str, Any], today: str, weekday: int) -> bool:
        rep = r.get("repeat_type", "daily")
        if rep == "daily":
            return True
        if rep == "workdays":
            return weekday < 5
        if rep == "weekends":
            return weekday >= 5
        if rep == "once":
            rdate = (r.get("remind_date") or "").strip()
            return (not rdate and not r.get("last_fired_date")) or rdate == today
        return False

    # ------------------------------------------------------------------
    # 外部实时情报（Open-Meteo 零 Key 天气 + 中新网 RSS 新闻，带缓存）
    # ------------------------------------------------------------------
    async def fetch_weather_brief(self, city: str = "北京") -> dict[str, Any]:
        now = time.monotonic()
        if (
            self._weather_cache["data"] is not None
            and self._weather_cache["city"] == city
            and (now - float(self._weather_cache["ts"])) < 1800
        ):
            return self._weather_cache["data"]
        try:
            async with httpx.AsyncClient(timeout=8.0, trust_env=True) as client:
                clean_city = city.replace("市", "").strip()
                if clean_city in _CN_CITY_COORDS:
                    lat, lon = _CN_CITY_COORDS[clean_city]
                else:
                    geo = await client.get(
                        "https://geocoding-api.open-meteo.com/v1/search",
                        params={"name": clean_city or "北京", "count": 1, "language": "zh", "format": "json"},
                    )
                    results = (geo.json() or {}).get("results") or []
                    if not results:
                        lat, lon = _CN_CITY_COORDS["北京"]
                    else:
                        lat, lon = results[0]["latitude"], results[0]["longitude"]
                w = await client.get(
                    "https://api.open-meteo.com/v1/forecast",
                    params={
                        "latitude": lat,
                        "longitude": lon,
                        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
                        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                        "timezone": "Asia/Shanghai",
                        "forecast_days": 2,
                    },
                )
                wj = w.json()
                cur = wj.get("current") or {}
                daily = wj.get("daily") or {}
                code = int(cur.get("weather_code", 0) or 0)
                desc = _WMO_CN.get(code, "多云")
                temp = cur.get("temperature_2m")
                tmax = (daily.get("temperature_2m_max") or [None])[0]
                tmin = (daily.get("temperature_2m_min") or [None])[0]
                rain_prob = (daily.get("precipitation_probability_max") or [0])[0] or 0
                wind = cur.get("wind_speed_10m") or 0
                summary = (
                    f"{clean_city or city}当前{desc} {temp}°C，今日气温{tmin}~{tmax}°C，"
                    f"降水概率{rain_prob}%，风速{wind}km/h"
                )
                data = {
                    "ok": True,
                    "city": clean_city or city,
                    "desc": desc,
                    "temp": temp,
                    "tmax": tmax,
                    "tmin": tmin,
                    "rain_prob": int(rain_prob),
                    "wind": wind,
                    "summary": summary,
                }
                self._weather_cache = {"ts": now, "city": city, "data": data}
                return data
        except Exception as exc:
            logger.debug("获取 Open-Meteo 天气失败: %s", exc)
            return {"ok": False, "summary": "天气接口暂不可达"}

    async def fetch_news_headlines(self, limit: int = 5) -> list[str]:
        now = time.monotonic()
        if self._news_cache["items"] and (now - float(self._news_cache["ts"])) < 1800:
            return list(self._news_cache["items"])[:limit]
        urls = [
            "https://www.chinanews.com.cn/rss/scroll-news.xml",
            "https://www.chinanews.com.cn/rss/society.xml",
        ]
        titles: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=8.0, trust_env=True) as client:
                for u in urls:
                    r = await client.get(u, headers={"User-Agent": "Mozilla/5.0"})
                    if r.status_code != 200:
                        continue
                    root = ET.fromstring(r.content)
                    for item in root.findall(".//item")[:8]:
                        t = (item.findtext("title") or "").strip()
                        if t and t not in titles:
                            titles.append(t)
                    if len(titles) >= limit:
                        break
        except Exception as exc:
            logger.debug("获取中新网新闻 RSS 失败: %s", exc)
        if titles:
            self._news_cache = {"ts": now, "items": titles[:8]}
        return titles[:limit]

    # ------------------------------------------------------------------
    # 多模态全局快照（借鉴 HiMe build_run_context，带数据新鲜度说明）
    # ------------------------------------------------------------------
    async def build_multimodal_context(self) -> dict[str, Any]:
        prefs = self.get_prefs()
        now = _now_local()
        today = now.strftime("%Y-%m-%d")
        weekday_cn = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][now.weekday()]

        weather, news = await asyncio.gather(
            self.fetch_weather_brief(prefs.get("city", "北京")),
            self.fetch_news_headlines(limit=5),
        )

        # 指环新鲜度与今日历史
        q = state_store.qring
        hr, spo2 = q.fresh_vitals()
        day_dash = health_history_store.get_day_dashboard(date_str=today)
        sleep_info = day_dash.get("sleep") or {}
        if hr is not None or spo2 is not None:
            ring_desc = f"在线(新鲜读数): 心率{hr or '--'}bpm, 血氧{spo2 or '--'}%, 电量{q.battery_pct or '--'}%, 今日步数{q.steps_today}"
        elif q.connected or q.gateway_online():
            ring_desc = f"在线(等待下次30分周期采样): 电量{q.battery_pct or '--'}%, 今日步数{q.steps_today}"
        else:
            ring_desc = "指环当前未连接或暂无近期新鲜数据（禁止编造实时心率血氧）"

        sleep_desc = "暂无昨晚睡眠记录"
        if sleep_info and int(sleep_info.get("total_min") or 0) > 0:
            tot = int(sleep_info["total_min"])
            deep = int(sleep_info.get("deep_min") or 0)
            sleep_desc = f"昨晚睡眠共{tot // 60}小时{tot % 60}分（深睡{deep}分钟，入睡{sleep_info.get('bedtime','--')}，醒来{sleep_info.get('wakeup','--')}）"

        # 雷达状态
        r = state_store.radar
        radar_desc = (
            f"在线, {'有人在桌前' if r.presence else '房内无人'}, 距离{r.distance_cm}cm, 连续静坐{r.sedentary_minutes}分钟"
            if r.online
            else "雷达未接入/离线"
        )

        # 长期记忆
        mem_text = memory_bridge.format_for_context(max_items=10)
        xz_raw = memory_bridge.get_xiaozhi_session_memory() or {}
        if isinstance(xz_raw, dict):
            xz_parts = [str(v).strip() for v in xz_raw.values() if v and str(v).strip()]
            xz_mem = " ".join(xz_parts)
        else:
            xz_mem = str(xz_raw).strip()
        if xz_mem:
            mem_text = f"{mem_text}\n[近期聊天印象] {xz_mem[:260]}"

        # 今日提醒
        reminders = self.list_reminders(only_enabled=True)
        due_today = [it for it in reminders if self._is_scheduled_for_day(it, today, now.weekday())]
        rem_lines = [
            f"- {it['remind_time']} [{it['category_label']}] {it['title']}"
            f"({'已确认' if it['acked_today'] else '待执行'})"
            for it in due_today[:8]
        ]

        # 最近 5 条主动播报历史（防复读）
        recent_logs = self.list_logs(limit=5)
        recent_topics = [f"{lg['created_at'][11:16]} [{lg['trigger_kind']}] {lg['topic']}: {lg['speech'][:36]}" for lg in recent_logs]

        # 最近 4 条聊天记录
        recent_chats = utterance_store.list_chat(limit=4)
        chat_lines = [f"{c.get('role')}: {str(c.get('text',''))[:60]}" for c in recent_chats]

        return {
            "now_str": f"{today} {now.strftime('%H:%M')} ({weekday_cn})",
            "weather": weather,
            "news": news,
            "ring_desc": ring_desc,
            "ring_battery": q.battery_pct,
            "sleep_desc": sleep_desc,
            "radar_desc": radar_desc,
            "memories": mem_text,
            "today_reminders": "\n".join(rem_lines) or "今日暂无设定日程提醒",
            "recent_proactive": "\n".join(recent_topics) or "今日尚未主动开口",
            "recent_chats": "\n".join(chat_lines) or "暂无近期对话",
            "persona_summary": (get_console_settings().get("persona_tags") or "热情贴心、自然口语的居家私人助理")[:260],
        }

    # ------------------------------------------------------------------
    # 调用 QwenFlash 生成自然主动话术 / 自主重要性决策
    # ------------------------------------------------------------------
    async def _call_qwen_json(self, system_prompt: str, user_prompt: str, max_tokens: int = 260) -> dict[str, Any] | None:
        base_url, api_key, model = _get_qwen_credentials()
        if not base_url or not api_key:
            return None
        try:
            async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
                resp = await client.post(
                    f"{base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.55,
                        "max_tokens": max_tokens,
                        "enable_thinking": False,
                    },
                )
            if resp.status_code != 200:
                logger.warning("Proactive LLM HTTP %s: %s", resp.status_code, resp.text[:160])
                return None
            raw = resp.json()["choices"][0]["message"].get("content", "").strip()
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            if not m:
                return None
            return json.loads(m.group(0))
        except Exception as exc:
            logger.warning("Proactive LLM 调用异常: %s", exc)
            return None

    def _is_quiet_hours(self, prefs: dict[str, Any]) -> bool:
        now = _now_local()
        return _in_time_window((now.hour, now.minute), prefs.get("quiet_start", "22:30"), prefs.get("quiet_end", "06:30"))

    def _global_cooldown_ok(self, prefs: dict[str, Any]) -> bool:
        cd_sec = max(1, int(prefs.get("global_cooldown_min", 20))) * 60
        return (time.monotonic() - self._last_global_proactive_mono) >= cd_sec

    async def _deliver_proactive(
        self,
        *,
        trigger_kind: str,
        category: str,
        topic: str,
        speech: str,
        halo_mode: str = "warm_white",
        bypass_cooldown: bool = True,
    ) -> dict[str, Any]:
        clean = _clean_spoken_text(speech, max_chars=130)
        rec = await push_proactive_speech(
            event_type=trigger_kind,
            text=clean,
            halo_mode=halo_mode,
            bypass_cooldown=bypass_cooldown,
        )
        self._last_global_proactive_mono = time.monotonic()
        log_item = self._record_log(
            trigger_kind=trigger_kind,
            category=category,
            topic=topic,
            speech=clean,
            delivered=rec.delivered_to_xiaozhi,
            delivery_status=rec.delivery_status,
            detail=rec.detail,
        )
        return {
            "ok": True,
            "spoken": True,
            "trigger_kind": trigger_kind,
            "category": category,
            "topic": topic,
            "speech": clean,
            "delivered": rec.delivered_to_xiaozhi,
            "delivery_status": rec.delivery_status,
            "detail": rec.detail,
            "log": log_item,
        }

    # ------------------------------------------------------------------
    # 场景 1：晨间雷达触发简报
    # ------------------------------------------------------------------
    async def trigger_morning_briefing(self, *, force: bool = False) -> dict[str, Any]:
        prefs = self.get_prefs()
        today = _today_str()
        if not force:
            if not prefs.get("enabled") or not prefs.get("morning_briefing_enabled"):
                return {"ok": False, "skipped": "disabled"}
            if prefs.get("morning_last_date") == today:
                return {"ok": False, "skipped": "already_done_today"}
            now = _now_local()
            if not _in_time_window(
                (now.hour, now.minute),
                prefs.get("morning_window_start", "06:30"),
                prefs.get("morning_window_end", "10:30"),
            ):
                return {"ok": False, "skipped": "outside_morning_window"}

        ctx = await self.build_multimodal_context()
        sys_prompt = (
            "你是桌面私人智能健康与生活管家「小灵」，请严格只输出一行合法 JSON："
            '{"topic": "晨间简报", "speech": "播报正文"}。\n'
            f"你的说话风格参考：{ctx['persona_summary']}\n"
            "要求：\n"
            "1. 像亲近贴心的老友/晚辈，早上看到人走近桌子主动打招呼；\n"
            "2. 自然串联：今日真实天气穿衣/带伞提醒 + 1条简短今日热点新闻 + 昨晚睡眠或今日重要提醒（若数据未接入则不提、严禁编造数字！）；\n"
            "3. 全程 55~105 字纯口语，无括号/星号/英文缩写，说完让人感觉舒服温暖不啰嗦。"
        )
        user_prompt = (
            f"当前时间：{ctx['now_str']}\n"
            f"天气：{ctx['weather']['summary']}\n"
            f"今日新闻标题：{'；'.join(ctx['news'][:3]) or '暂无'}\n"
            f"睡眠：{ctx['sleep_desc']}\n"
            f"指环：{ctx['ring_desc']}\n"
            f"今日待办/吃药：\n{ctx['today_reminders']}\n"
            f"长期记忆：\n{ctx['memories'][:300]}"
        )
        ai = await self._call_qwen_json(sys_prompt, user_prompt, max_tokens=220)
        if ai and ai.get("speech"):
            speech = str(ai["speech"])
            topic = str(ai.get("topic") or "晨间简报")
        else:
            news_bit = f"今儿热点聊的是「{ctx['news'][0][:22]}」。" if ctx["news"] else ""
            speech = f"早上好呀！{ctx['weather']['summary']}，出门记得添减衣服。{news_bit}有啥需要随时叫我！"
            topic = "晨间简报"

        res = await self._deliver_proactive(
            trigger_kind="morning_briefing",
            category="morning_briefing",
            topic=topic,
            speech=speech,
            halo_mode="warm_white",
            bypass_cooldown=True,
        )
        # 若自动晨间播报时设备正忙（正在对话/放歌），暂不锁死当日标记，留待 30s 后空闲再补播
        if force or res.get("delivery_status") != "busy":
            self._set_pref("morning_last_date", today)
        return res

    # ------------------------------------------------------------------
    # 场景 2：久坐 / 长时间静坐主动发起聊天（新闻 + 记忆 + 起身喝水）
    # ------------------------------------------------------------------
    async def trigger_sedentary_companion(self, *, force: bool = False) -> dict[str, Any]:
        prefs = self.get_prefs()
        if not force:
            if not prefs.get("enabled") or not prefs.get("sedentary_chat_enabled"):
                return {"ok": False, "skipped": "disabled"}
            if self._is_quiet_hours(prefs):
                return {"ok": False, "skipped": "quiet_hours"}
            cd_sec = max(10, int(prefs.get("sedentary_cooldown_min", 60))) * 60
            if (time.monotonic() - self._last_sedentary_chat_mono) < cd_sec:
                return {"ok": False, "skipped": "sedentary_cooldown"}
            if not self._global_cooldown_ok(prefs):
                return {"ok": False, "skipped": "global_cooldown"}
            # 如果用户 15 分钟内刚跟小灵聊过天，不强行破冰
            if self._last_user_activity_mono > 0 and (time.monotonic() - self._last_user_activity_mono) < 900:
                return {"ok": False, "skipped": "recent_chat"}

        ctx = await self.build_multimodal_context()
        sed_min = state_store.radar.sedentary_minutes or int(prefs.get("sedentary_threshold_min", 45))
        sys_prompt = (
            "你是桌面私人陪伴与健康管家「小灵」，请严格只输出一行合法 JSON："
            '{"topic": "聊天话题(8字内)", "category": "sedentary_news|sedentary_memory|sedentary_health", "speech": "主动开口话术"}。\n'
            f"说话风格：{ctx['persona_summary']}\n"
            "场景：你通过桌前毫米波雷达发现主人/老人已经静坐较久且一直没说话。\n"
            "要求：\n"
            "1. 先自然温柔地提醒对方活动一下肩颈、起身喝口温水；\n"
            "2. 接着**从长期记忆里挑一个对方关心的话题，或者挑一条今天真实有趣的社会/生活新闻**，自然抛一个开放式小问题陪对方解闷聊天；\n"
            "3. 严禁与【最近已主动说过的内容】重复！全程 45~95 字大白话，热情自然不生硬。"
        )
        user_prompt = (
            f"当前时间：{ctx['now_str']}，已连续静坐约 {sed_min} 分钟\n"
            f"长期记忆：\n{ctx['memories'][:360]}\n"
            f"今日新闻：\n" + "\n".join(f"- {t}" for t in ctx["news"][:4]) + "\n"
            f"天气：{ctx['weather']['summary']}\n"
            f"指环：{ctx['ring_desc']}\n"
            f"最近已主动说过的内容（禁止重复）：\n{ctx['recent_proactive']}"
        )
        ai = await self._call_qwen_json(sys_prompt, user_prompt, max_tokens=240)
        if ai and ai.get("speech"):
            speech = str(ai["speech"])
            topic = str(ai.get("topic") or "久坐关怀闲聊")
            cat = str(ai.get("category") or "sedentary_chat")
        else:
            news_bit = f"刚刷到条消息说「{ctx['news'][0][:20]}」，您听说了吗？" if ctx["news"] else "要不我给您放首轻快的老歌解解闷？"
            speech = f"您坐这儿都快 {sed_min} 分钟啦，快站起来活动活动肩膀、喝口温水歇歇眼！{news_bit}"
            topic = "久坐关怀闲聊"
            cat = "sedentary_chat"

        self._last_sedentary_chat_mono = time.monotonic()
        return await self._deliver_proactive(
            trigger_kind="sedentary_companion",
            category=cat,
            topic=topic,
            speech=speech,
            halo_mode="warm_white",
            bypass_cooldown=True,
        )

    # ------------------------------------------------------------------
    # 场景 3：AI 自主「重要事项」巡检（不限于康养，天气突变/电量/记忆/新闻/健康全感知）
    # ------------------------------------------------------------------
    async def trigger_ai_autonomous_scan(self, *, force: bool = False) -> dict[str, Any]:
        prefs = self.get_prefs()
        if not force:
            if not prefs.get("enabled") or not prefs.get("ai_autonomous_scan_enabled"):
                return {"ok": False, "skipped": "disabled"}
            if self._is_quiet_hours(prefs):
                return {"ok": False, "skipped": "quiet_hours"}
            if not self._global_cooldown_ok(prefs):
                return {"ok": False, "skipped": "global_cooldown"}
            if state_store.radar.online and not state_store.radar.presence:
                return {"ok": False, "skipped": "room_empty"}
            if self._last_user_activity_mono > 0 and (time.monotonic() - self._last_user_activity_mono) < 600:
                return {"ok": False, "skipped": "recent_chat"}

        ctx = await self.build_multimodal_context()
        sys_prompt = (
            "你是全能桌面私人助理「小灵」（对标 OpenAI ChatGPT Dots 的后台自主代理）。\n"
            "请审视此刻的全部多模态上下文（时间、天气突变、今日新闻、长期记忆、指环电量/睡眠/体征、今日待办日程、最近聊天与已播报记录），"
            "判断现在是否有【真正重要或贴心、值得主动开口提醒或聊聊的事】（不限于康养，天气下雨降温、指环电量低于20%、重要日程临近、记忆里挂念的事、值得分享的大新闻、睡眠不足饮食提醒都算）。\n"
            "严格只输出一行合法 JSON：\n"
            '{"should_speak": true/false, "category": "weather_alert|battery_low|health_habit|memory_care|news_chat|important_event|none", '
            '"priority": "low|normal|high", "topic": "简短主题", "reason": "决策依据", "speech": "主动开口的话术(35~90字，should_speak=false时留空)"}\n'
            "原则：\n"
            "1. 宁缺毋滥：若刚提醒过同类事、或实在没啥重要新事且不是强制演练，返回 should_speak=false；\n"
            "2. 严禁编造指环未上报的实时心率/血氧数字；\n"
            "3. 若决定开口，话术要像贴心老友一样简短自然，绝不机械念报表。"
        )
        mode_note = "（本次为控制台/主动演示巡检，请挑选当前上下文中最有价值的一件事给出贴心主动提醒或开场白，尽量 should_speak=true）" if force else ""
        user_prompt = (
            f"当前时间：{ctx['now_str']} {mode_note}\n"
            f"天气：{ctx['weather']['summary']}\n"
            f"指环：{ctx['ring_desc']}\n"
            f"睡眠：{ctx['sleep_desc']}\n"
            f"雷达：{ctx['radar_desc']}\n"
            f"今日日程/用药：\n{ctx['today_reminders']}\n"
            f"长期记忆：\n{ctx['memories'][:400]}\n"
            f"今日新闻：\n" + "\n".join(f"- {t}" for t in ctx["news"][:4]) + "\n"
            f"最近聊天：\n{ctx['recent_chats']}\n"
            f"最近已主动说过的内容（绝不重复）：\n{ctx['recent_proactive']}"
        )
        self._last_ai_scan_mono = time.monotonic()
        ai = await self._call_qwen_json(sys_prompt, user_prompt, max_tokens=280)
        if not ai:
            return {"ok": False, "spoken": False, "reason": "llm_unavailable"}

        should_speak = bool(ai.get("should_speak"))
        speech = str(ai.get("speech") or "").strip()
        topic = str(ai.get("topic") or "AI 自主巡检")
        category = str(ai.get("category") or "important_event")
        reason = str(ai.get("reason") or "")
        priority = str(ai.get("priority") or "normal")

        if not should_speak or not speech:
            self._record_log(
                trigger_kind="ai_autonomous_scan",
                category="none",
                topic=topic or "巡检静默",
                speech=f"[AI判断暂无需打扰] {reason or '当前无紧急重要事项'}",
                delivered=False,
                delivery_status="skipped_quiet",
                detail=reason,
            )
            return {"ok": True, "spoken": False, "reason": reason or "nothing_urgent", "topic": topic}

        halo = "amber" if priority == "high" else "warm_white"
        res = await self._deliver_proactive(
            trigger_kind="ai_autonomous_scan",
            category=category,
            topic=topic,
            speech=speech,
            halo_mode=halo,
            bypass_cooldown=True,
        )
        res["reason"] = reason
        return res

    # ------------------------------------------------------------------
    # 场景 4：日程 & 用药提醒评估（到点 + 无人延后 + 未确认闭环复提醒）
    # ------------------------------------------------------------------
    async def evaluate_reminders(self) -> list[dict[str, Any]]:
        prefs = self.get_prefs()
        if not prefs.get("enabled"):
            return []

        now = _now_local()
        today = now.strftime("%Y-%m-%d")
        now_hm = now.strftime("%H:%M")
        weekday = now.weekday()
        quiet = self._is_quiet_hours(prefs)
        room_empty = state_store.radar.online and not state_store.radar.presence

        results: list[dict[str, Any]] = []
        reminders = self.list_reminders(only_enabled=True)

        for r in reminders:
            if not self._is_scheduled_for_day(r, today, weekday):
                continue

            rid = r["id"]
            prio = r.get("priority", "medium")
            is_urgent = prio in ("high", "critical") or r["category"] == "medication"

            # A. 到点触发（或解除 pending_presence）
            due_now = (r["remind_time"] <= now_hm) and (r["last_fired_date"] != today)
            # 防止重启后把 3 小时前已过期的普通日常提醒补发
            if due_now and not r["pending_presence"]:
                rh, rm = _parse_hhmm(r["remind_time"], (0, 0))
                diff_min = (now.hour * 60 + now.minute) - (rh * 60 + rm)
                if diff_min > 120:
                    continue

            if due_now:
                if quiet and prio != "critical":
                    continue
                if room_empty and prio != "critical":
                    # 房内无人 -> 暂存等待雷达检测到人回来再播报，绝不对空房间喊！
                    if not r["pending_presence"]:
                        with self._conn() as conn:
                            conn.execute(
                                "UPDATE reminders SET pending_presence = 1, pending_since = ? WHERE id = ?",
                                (now.isoformat(timespec="seconds"), rid),
                            )
                        event_bus.publish("reminder_upd", {"action": "deferred_empty_room", "id": rid})
                    continue

                speech = self._compose_reminder_speech(r, is_retry=False)
                res = await self._deliver_proactive(
                    trigger_kind="reminder_due",
                    category=r["category"],
                    topic=r["title"],
                    speech=speech,
                    halo_mode="amber" if is_urgent else "warm_white",
                    bypass_cooldown=True,
                )
                if res.get("delivery_status") == "busy":
                    # 设备正忙（对话或放歌中）：保留待播状态，30s 后空闲时自动补播，避免漏掉吃药/重要提醒
                    results.append(res)
                    continue
                with self._conn() as conn:
                    disable_after = 1 if (r["repeat_type"] == "once" and not r["require_ack"]) else 0
                    conn.execute(
                        """
                        UPDATE reminders
                        SET last_fired_date = ?, last_fired_at = ?, pending_presence = 0, pending_since = '',
                            retry_count = 0, enabled = CASE WHEN ? = 1 THEN 0 ELSE enabled END
                        WHERE id = ?
                        """,
                        (today, now.isoformat(timespec="seconds"), disable_after, rid),
                    )
                event_bus.publish("reminder_upd", {"action": "fired", "id": rid})
                results.append(res)
                continue

            # B. 需要确认的提醒（如吃药）：+15 分钟温和复提醒一次，+30 分钟推智控台漏服告警
            if (
                r["require_ack"]
                and r["last_fired_date"] == today
                and r["ack_date"] != today
                and r["last_fired_at"]
            ):
                try:
                    fired_dt = dt.datetime.fromisoformat(r["last_fired_at"])
                    if fired_dt.tzinfo is None:
                        fired_dt = fired_dt.replace(tzinfo=RING_TIMEZONE)
                    elapsed_min = (now - fired_dt).total_seconds() / 60.0
                except Exception:
                    elapsed_min = 0.0

                retry_cnt = int(r.get("retry_count") or 0)
                if retry_cnt == 0 and elapsed_min >= 15.0 and not room_empty and not quiet:
                    speech = self._compose_reminder_speech(r, is_retry=True)
                    res = await self._deliver_proactive(
                        trigger_kind="reminder_retry",
                        category=r["category"],
                        topic=f"复提醒：{r['title']}",
                        speech=speech,
                        halo_mode="amber",
                        bypass_cooldown=True,
                    )
                    with self._conn() as conn:
                        conn.execute("UPDATE reminders SET retry_count = 1 WHERE id = ?", (rid,))
                    event_bus.publish("reminder_upd", {"action": "retried", "id": rid})
                    results.append(res)
                elif retry_cnt == 1 and elapsed_min >= 30.0:
                    with self._conn() as conn:
                        conn.execute("UPDATE reminders SET retry_count = 2 WHERE id = ?", (rid,))
                    event_bus.publish(
                        "reminder_missed",
                        {
                            "id": rid,
                            "title": r["title"],
                            "category": r["category"],
                            "remind_time": r["remind_time"],
                            "message": f"【未确认提醒】{r['remind_time']} 的「{r['title']}」已超时 30 分钟未确认，请家属留意。",
                        },
                    )
                    self._record_log(
                        trigger_kind="reminder_missed",
                        category=r["category"],
                        topic=f"超时未确认：{r['title']}",
                        speech=f"{r['remind_time']} 的「{r['title']}」超过30分钟未确认，已通知智控台。",
                        delivered=False,
                        delivery_status="console_alert",
                        detail="missed_30min",
                    )

        return results

    @staticmethod
    def _compose_reminder_speech(r: dict[str, Any], *, is_retry: bool) -> str:
        title = r["title"]
        note = (r.get("content") or "").strip()
        note_part = f"，{note}" if note else ""
        if is_retry:
            if r["category"] == "medication":
                return f"再温柔提醒您一下，刚才到点的「{title}」{note_part}，要是已经吃完了，跟我说一声「吃完了」就行哈！"
            return f"再提醒您一声，「{title}」{note_part}，别忘啦！"
        if r["category"] == "medication":
            return f"到点啦！现在该「{title}」了{note_part}。吃完记得跟我说一声，我帮您打卡！"
        return f"贴心提醒，现在到了「{title}」的时间啦{note_part}！"

    # ------------------------------------------------------------------
    # 事件入口（雷达上报触发）+ 30 秒周期调度循环
    # ------------------------------------------------------------------
    async def on_radar_presence_update(self, *, was_present: bool, now_present: bool, distance_cm: int, sedentary_min: int) -> None:
        if state_store.manual_estop_latched or state_store.ring_sos_active:
            return
        if evaluate_rasc(state_store.qring, state_store.radar).level == "RED":
            return

        if now_present:
            if self._presence_started_mono is None:
                self._presence_started_mono = time.monotonic()
        else:
            self._presence_started_mono = None
            return

        async with self._run_lock:
            # 1. 刚回到桌前：优先补播无人时暂存的提醒（吃药/重要日程）
            if not was_present and now_present:
                await self.evaluate_reminders()

            # 2. 晨间首次靠近（< 240cm）：触发晨间播报
            if now_present and (distance_cm <= 240 or distance_cm == 999):
                prefs = self.get_prefs()
                today = _today_str()
                if prefs.get("morning_briefing_enabled") and prefs.get("morning_last_date") != today:
                    res = await self.trigger_morning_briefing(force=False)
                    if res.get("spoken"):
                        return

            # 3. 连续久坐达标（雷达上报 sedentary_minutes 或本地驻留计时 >= 阈值）：触发主动破冰聊天
            prefs = self.get_prefs()
            threshold = max(5, int(prefs.get("sedentary_threshold_min", 45)))
            local_stay_min = int((time.monotonic() - self._presence_started_mono) / 60) if self._presence_started_mono else 0
            effective_sed = max(int(sedentary_min or 0), local_stay_min)
            if effective_sed >= threshold:
                await self.trigger_sedentary_companion(force=False)

    async def periodic_tick(self) -> None:
        """每 30 秒执行一次：检查到点提醒、未确认复提醒、久坐聊天与 AI 自主重要事项巡检。"""
        if state_store.manual_estop_latched or state_store.ring_sos_active:
            return
        if evaluate_rasc(state_store.qring, state_store.radar).level == "RED":
            return

        async with self._run_lock:
            # 1. 日程与用药提醒（最高优先级）
            fired = await self.evaluate_reminders()
            if fired:
                return

            # 2. 久坐主动聊天（若人在桌前且达阈值）
            prefs = self.get_prefs()
            if state_store.radar.online and state_store.radar.presence:
                threshold = max(5, int(prefs.get("sedentary_threshold_min", 45)))
                local_stay_min = int((time.monotonic() - self._presence_started_mono) / 60) if self._presence_started_mono else 0
                if max(state_store.radar.sedentary_minutes, local_stay_min) >= threshold:
                    res = await self.trigger_sedentary_companion(force=False)
                    if res.get("spoken"):
                        return

            # 3. AI 自主重要事项周期巡检（默认每 30 分钟一次）
            scan_interval_sec = max(5, int(prefs.get("ai_scan_interval_min", 30))) * 60
            if (time.monotonic() - self._last_ai_scan_mono) >= scan_interval_sec:
                await self.trigger_ai_autonomous_scan(force=False)

    async def run_scheduler_loop(self) -> None:
        logger.info("主动健康与生活关怀调度引擎已启动（30s 巡检 + 雷达触发 + 吃药闭环 + AI自主决策）")
        # 启动后先等 15 秒让其他组件就绪
        await asyncio.sleep(15)
        while True:
            try:
                await self.periodic_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("主动调度巡检异常（不影响主服务）: %s", exc)
            await asyncio.sleep(30)


proactive_engine = ProactiveCareEngine()
