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
import difflib
import json
import logging
import os
import random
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

        # 分层记忆：明确区分长期重要记忆与短期临时不适（带记录时间，避免把几天前的头疼当成此刻正在发生）
        mem_text = memory_bridge.format_for_context(max_items=10)
        long_mems = memory_bridge.list_edge_memories(tier="long_term")
        short_mems = memory_bridge.list_edge_memories(tier="short_term")
        followup_symptoms = memory_bridge.list_followup_eligible_symptoms(
            min_age_minutes=20.0,
            followup_cooldown_hours=6.0,
        )

        # 今日提醒
        reminders = self.list_reminders(only_enabled=True)
        due_today = [it for it in reminders if self._is_scheduled_for_day(it, today, now.weekday())]
        rem_lines = [
            f"- {it['remind_time']} [{it['category_label']}] {it['title']}"
            f"({'已确认' if it['acked_today'] else '待执行'})"
            for it in due_today[:8]
        ]

        # 最近 10 条实际开口过的主动播报历史（用于强防复读与话题轮换）
        recent_logs = self.list_logs(limit=12)
        spoken_logs = [
            lg for lg in recent_logs
            if lg.get("delivery_status") not in ("skipped_quiet", "skipped_duplicate")
        ][:10]
        recent_topics = [
            f"{lg['created_at'][11:16]} [{lg['category'] or lg['trigger_kind']}] {lg['topic']}: {lg['speech'][:48]}"
            for lg in spoken_logs
        ]

        # 过滤出今天还没聊过的新鲜新闻标题
        spoken_blob = " ".join(f"{lg.get('topic', '')} {lg.get('speech', '')}" for lg in spoken_logs)
        fresh_news = [t for t in news if t[:8] not in spoken_blob] or news

        # 最近 4 条聊天记录
        recent_chats = utterance_store.list_chat(limit=4)
        chat_lines = [f"{c.get('role')}: {str(c.get('text',''))[:60]}" for c in recent_chats]

        return {
            "now_str": f"{today} {now.strftime('%H:%M')} ({weekday_cn})",
            "weather": weather,
            "news": news,
            "fresh_news": fresh_news,
            "ring_desc": ring_desc,
            "ring_battery": q.battery_pct,
            "sleep_desc": sleep_desc,
            "radar_desc": radar_desc,
            "memories": mem_text,
            "long_memories": long_mems,
            "short_memories": short_mems,
            "followup_symptoms": followup_symptoms,
            "today_reminders": "\n".join(rem_lines) or "今日暂无设定日程提醒",
            "recent_proactive": "\n".join(recent_topics) or "今日尚未主动开口",
            "spoken_logs": spoken_logs,
            "recent_chats": "\n".join(chat_lines) or "暂无近期对话",
            "persona_summary": (get_console_settings().get("persona_tags") or "热情贴心、自然口语的居家私人助理")[:260],
        }

    # ------------------------------------------------------------------
    # 硬防复读门控 & 多维度新鲜话题轮换（彻底杜绝反复车轱辘同一句话）
    # ------------------------------------------------------------------
    _CONCEPT_TAGS: dict[str, tuple[str, ...]] = {
        "headache": ("头疼", "头痛", "偏头痛"),
        "cold_water": ("冰水", "冷饮", "喝凉的", "凉水"),
        "warm_water": ("温水", "热姜茶", "姜枣茶", "暖暖身子", "暖饮"),
        "cold_hands": ("手脚凉", "阳虚", "怕冷", "泡脚", "寒气"),
        "neck_stretch": ("肩颈", "活动活动", "坐太久", "坐这么久", "起身"),
        "weather": ("气温", "降温", "穿衣", "下雨", "刮风", "天气"),
        "battery": ("电量", "充电"),
        "sleep": ("睡眠", "睡得好", "深睡", "早点睡"),
        "music": ("放首歌", "听歌", "音乐", "老歌"),
    }

    @classmethod
    def _extract_concepts(cls, text: str) -> set[str]:
        s = text or ""
        return {k for k, kws in cls._CONCEPT_TAGS.items() if any(w in s for w in kws)}

    @staticmethod
    def _norm_zh(text: str) -> str:
        return re.sub(r"[\s，。！？、；：:,.!?\-\(\)（）\"'《》~～]", "", (text or "").lower())

    @classmethod
    def _bigrams(cls, text: str) -> set[str]:
        s = cls._norm_zh(text)
        return {s[i : i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else ({s} if s else set())

    def _is_duplicate_proactive(
        self,
        topic: str,
        speech: str,
        spoken_logs: list[dict[str, Any]],
        *,
        window_hours: float = 6.0,
    ) -> tuple[bool, str]:
        now = _now_local()
        cand_topic = self._norm_zh(topic)
        cand_speech = self._norm_zh(speech)
        cand_bg = self._bigrams(speech)
        cand_concepts = self._extract_concepts(f"{topic} {speech}")

        for lg in spoken_logs[:10]:
            try:
                ts = dt.datetime.fromisoformat(str(lg.get("created_at") or ""))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=RING_TIMEZONE)
                age_h = (now - ts).total_seconds() / 3600.0
                if age_h > window_hours:
                    continue
            except Exception:
                age_h = 0.0

            old_topic = self._norm_zh(str(lg.get("topic") or ""))
            old_speech = self._norm_zh(str(lg.get("speech") or ""))
            if cand_topic and old_topic and (
                cand_topic == old_topic or difflib.SequenceMatcher(None, cand_topic, old_topic).ratio() >= 0.62
            ):
                return True, f"topic_dup:{lg.get('topic')}"

            seq_sim = difflib.SequenceMatcher(None, cand_speech, old_speech).ratio()
            if seq_sim >= 0.42:
                return True, f"speech_sim:{seq_sim:.2f}"

            old_bg = self._bigrams(str(lg.get("speech") or ""))
            if cand_bg and old_bg:
                jacc = len(cand_bg & old_bg) / max(1, len(cand_bg | old_bg))
                if jacc >= 0.28:
                    return True, f"bigram_jacc:{jacc:.2f}"

            if age_h <= 4.0:
                old_concepts = self._extract_concepts(f"{lg.get('topic', '')} {lg.get('speech', '')}")
                overlap = cand_concepts & old_concepts
                # 只要撞上 2 个核心概念（如头疼+冰水、手脚凉+温水），4小时内一律判重
                if len(overlap) >= 2:
                    return True, f"concept_overlap:{sorted(overlap)}"
        return False, ""

    def _pick_fresh_angle(self, ctx: dict[str, Any], *, exclude: set[str] | None = None) -> tuple[str, str, dict[str, Any] | None]:
        """按冷却与多样性挑选本次最值得开口的新鲜角度，返回 (angle_id, guidance, target_symptom)。"""
        banned = set(exclude or set())
        recent_cats = [str(lg.get("category") or "") for lg in ctx.get("spoken_logs", [])[:4]]
        recent_concepts: set[str] = set()
        for lg in ctx.get("spoken_logs", [])[:4]:
            recent_concepts |= self._extract_concepts(f"{lg.get('topic', '')} {lg.get('speech', '')}")

        # 1. 优先对尚未随访过的活跃短期不适症状温和问询一次（如“您还头疼吗，不疼了我帮您删掉记录”）
        if "symptom_followup" not in banned and ctx.get("followup_symptoms"):
            sym = ctx["followup_symptoms"][0]
            return (
                "symptom_followup",
                (
                    f"【本次优先角度：短期不适随访确认】\n"
                    f"短期记忆中有一条记录于「{sym['age_label']}」的不适：「{sym['content']}」。\n"
                    f"请温柔关心地只问这一件事：之前听您说「{sym['content']}」，现在好些了吗、还难受吗？"
                    f"并自然提一句：要是已经好利索/不疼了，告诉我一声我就把这条临时记录给您清掉！\n"
                    f"严禁扯到喝冰水、姜茶、泡脚等其他老生常谈的话题！"
                ),
                sym,
            )

        # 2. 候选新鲜角度池（跳过最近刚用过的分类与概念）
        pool: list[tuple[str, str]] = []
        bat = ctx.get("ring_battery")
        if "battery_low" not in banned and bat is not None and int(bat) <= 20 and "battery" not in recent_concepts:
            pool.append(("battery_low", f"【本次角度：指环低电量提醒】指环电量仅剩 {bat}%，简短贴心提醒记得顺手充会儿电。"))

        fresh_news = ctx.get("fresh_news") or []
        if "news_chat" not in banned and fresh_news and "news_chat" not in recent_cats[:2]:
            picked_news = random.choice(fresh_news[:4])
            pool.append(
                (
                    "news_chat",
                    f"【本次角度：分享一条刚看到的新鲜热点新闻】请围绕这条真实新闻标题「{picked_news}」用轻松聊家常的口吻随口分享并抛一个小问题，禁止扯回健康说教或喝水！",
                )
            )

        if "music_relax" not in banned and "music" not in recent_concepts and "music_relax" not in recent_cats[:2]:
            pool.append(
                (
                    "music_relax",
                    "【本次角度：轻松点歌/放松陪伴】现在支持全网在线直连放歌，请用轻松自然的口吻问问想不想听首歌放松一下（比如老歌、流行或轻音乐），不要说教健康或喝水！",
                )
            )

        if "weather_care" not in banned and "weather" not in recent_concepts and "weather_alert" not in recent_cats[:2]:
            pool.append(
                (
                    "weather_care",
                    f"【本次角度：结合当前真实天气轻松提醒】当前天气：{ctx['weather']['summary']}。结合此刻时段给出 1 句接地气的穿衣或外出小贴士，不要重复喝冰水/头疼话题。",
                )
            )

        if "fun_life_chat" not in banned and "fun_life_chat" not in recent_cats[:2]:
            pool.append(
                (
                    "fun_life_chat",
                    "【本次角度：轻松生活闲聊/趣闻解闷】抛一个跟此刻时段贴合的轻松生活话题（比如今天吃了什么好吃的、晚上想看什么剧、或者一个小冷知识），完全不要提头疼/冰水/手脚凉！",
                )
            )

        if not pool:
            # 兜底仍强迫切到未聊过的新闻或音乐陪伴
            if fresh_news:
                picked_news = random.choice(fresh_news[:4])
                return ("news_chat", f"【本次角度：新鲜热点聊两句】请围绕「{picked_news}」自然聊两句，严禁重复之前的健康提醒！", None)
            return ("music_relax", "【本次角度：听歌放松】问问想不想放首喜欢的歌解解闷，严禁重复之前的提醒！", None)

        chosen_id, chosen_guide = random.choice(pool)
        return chosen_id, chosen_guide, None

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
                        "temperature": 0.78,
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
        angle_id, angle_guide, followup_sym = self._pick_fresh_angle(ctx)
        fresh_news_str = "\n".join(f"- {t}" for t in (ctx.get("fresh_news") or [])[:4]) or "暂无"

        sys_prompt = (
            "你是桌面私人陪伴与健康管家「小灵」，请严格只输出一行合法 JSON："
            '{"topic": "全新聊天话题(8字内)", "category": "symptom_followup|sedentary_news|music_relax|fun_life_chat|sedentary_health", "speech": "主动开口话术"}。\n'
            f"说话风格：{ctx['persona_summary']}\n"
            "场景：桌前毫米波雷达发现主人静坐了一段时间，你想自然轻松地上来搭句话。\n"
            "铁律（必须严格遵守）：\n"
            "1. **严格按下方【本次优先/指定角度】展开**，不要每次都复读“喝温水/别喝冰水/姜茶/活动肩颈”！\n"
            "2. **严禁重复【最近已主动说过的内容】里的任何话题、比喻或句式**；\n"
            "3. 全程 35~85 字大白话，自然活泼不啰嗦，像真正懂分寸的好朋友。"
        )
        user_prompt = (
            f"当前时间：{ctx['now_str']}，已连续静坐约 {sed_min} 分钟\n"
            f"{angle_guide}\n"
            f"分层记忆：\n{ctx['memories'][:360]}\n"
            f"今日未聊过的新鲜新闻：\n{fresh_news_str}\n"
            f"天气：{ctx['weather']['summary']}\n"
            f"最近已主动说过的内容（严格黑名单，禁止撞题/复读）：\n{ctx['recent_proactive']}"
        )
        ai = await self._call_qwen_json(sys_prompt, user_prompt, max_tokens=240)
        speech = str(ai.get("speech") or "").strip() if ai else ""
        topic = str(ai.get("topic") or "轻松破冰闲聊") if ai else "轻松破冰闲聊"
        cat = str(ai.get("category") or angle_id) if ai else angle_id

        # 代码级硬去重校验：如果 LLM 依然复读老话题，直接切换全新未播新闻/听歌邀请
        is_dup, dup_reason = self._is_duplicate_proactive(topic, speech, ctx.get("spoken_logs", [])) if speech else (True, "empty")
        if is_dup:
            logger.info("久坐破冰触发硬防复读(%s)，自动切换全新话题", dup_reason)
            followup_sym = None
            fresh_news = ctx.get("fresh_news") or []
            if fresh_news:
                hl = fresh_news[0][:24]
                speech = f"坐了会儿啦，顺便跟你聊个新鲜事儿：今天刚看到「{hl}」，你怎么看这事儿呀？"
                topic = "新鲜热点闲聊"
                cat = "sedentary_news"
            else:
                speech = "坐了一阵子啦，要不要我直接给你在线放首好听的歌放松会儿？想听谁的歌直接点就行！"
                topic = "在线听歌解闷"
                cat = "music_relax"

        self._last_sedentary_chat_mono = time.monotonic()
        res = await self._deliver_proactive(
            trigger_kind="sedentary_companion",
            category=cat,
            topic=topic,
            speech=speech,
            halo_mode="warm_white",
            bypass_cooldown=True,
        )
        if followup_sym and res.get("delivery_status") != "busy":
            memory_bridge.mark_followup_asked(int(followup_sym["id"]))
        return res

    # ------------------------------------------------------------------
    # 场景 3：AI 自主「重要事项」巡检（硬防复读 + 短期症状闭环随访 + 多维度轮换）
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
        self._last_ai_scan_mono = time.monotonic()

        tried_angles: set[str] = set()
        max_attempts = 2 if force else 1
        chosen_payload: dict[str, Any] | None = None
        chosen_followup_sym: dict[str, Any] | None = None

        for attempt in range(max_attempts):
            angle_id, angle_guide, followup_sym = self._pick_fresh_angle(ctx, exclude=tried_angles)
            tried_angles.add(angle_id)
            fresh_news_str = "\n".join(f"- {t}" for t in (ctx.get("fresh_news") or [])[:4]) or "暂无"

            sys_prompt = (
                "你是全能桌面私人助理「小灵」（后台自主代理）。\n"
                "请严格按【本次建议切入的新鲜角度】和全部多模态上下文，判断现在是否有【不重复、真正新鲜贴心、值得开口的事】。\n"
                "严格只输出一行合法 JSON：\n"
                '{"should_speak": true/false, "category": "symptom_followup|weather_alert|battery_low|news_chat|music_relax|fun_life_chat|important_event|none", '
                '"priority": "low|normal|high", "topic": "简短新主题(8字内)", "reason": "决策依据", "speech": "主动开口的话术(30~85字，should_speak=false时留空)"}\n'
                "铁律（违反会被拦截）：\n"
                "1. **绝对禁止重复【最近已主动说过的内容黑名单】里的任何话题、关键词组合或相似句式**（例如已经提过喝冰水/头疼/手脚凉/温水，严禁再次提及！）；\n"
                "2. 区分【长期重要记忆】与【短期临时记忆】：绝不能把几天前的短期头疼记录说成“又头疼了”；只有在做【短期不适随访】时，礼貌问一句“之前说有点头疼，现在还疼吗？不疼了我帮您删掉这条记录”；\n"
                "3. 宁缺毋滥：自动巡检模式下若没有真正新鲜且不重复的事，直接返回 should_speak=false；\n"
                "4. 严禁编造指环未上报的实时心率/血氧数字；话术简短自然接地气。"
            )
            mode_note = (
                "（本次为控制台手动演练巡检，请严格按照上方【本次建议切入的新鲜角度】生成一条与历史完全不同的自然开场白，设置 should_speak=true）"
                if force
                else ""
            )
            user_prompt = (
                f"当前时间：{ctx['now_str']} {mode_note}\n"
                f"{angle_guide}\n"
                f"天气：{ctx['weather']['summary']}\n"
                f"指环：{ctx['ring_desc']}\n"
                f"睡眠：{ctx['sleep_desc']}\n"
                f"雷达：{ctx['radar_desc']}\n"
                f"今日日程/用药：\n{ctx['today_reminders']}\n"
                f"分层记忆：\n{ctx['memories'][:420]}\n"
                f"今日未聊过的新鲜新闻：\n{fresh_news_str}\n"
                f"最近聊天：\n{ctx['recent_chats']}\n"
                f"【最近已主动说过的内容黑名单（绝不重复！）】：\n{ctx['recent_proactive']}"
            )
            ai = await self._call_qwen_json(sys_prompt, user_prompt, max_tokens=280)
            if not ai:
                continue

            should_speak = bool(ai.get("should_speak"))
            speech = str(ai.get("speech") or "").strip()
            topic = str(ai.get("topic") or "AI 自主巡检")
            category = str(ai.get("category") or angle_id)
            reason = str(ai.get("reason") or "")
            priority = str(ai.get("priority") or "normal")

            if not should_speak or not speech:
                if not force:
                    self._record_log(
                        trigger_kind="ai_autonomous_scan",
                        category="none",
                        topic=topic or "巡检静默",
                        speech=f"[AI判断暂无需打扰] {reason or '当前无新的重要事项'}",
                        delivered=False,
                        delivery_status="skipped_quiet",
                        detail=reason,
                    )
                    return {"ok": True, "spoken": False, "reason": reason or "nothing_urgent", "topic": topic}
                continue

            # 硬防复读门控（代码级兜底，即使 LLM 走神复读也会立刻拦下！）
            is_dup, dup_reason = self._is_duplicate_proactive(topic, speech, ctx.get("spoken_logs", []))
            if is_dup:
                logger.info("AI 自主巡检命中硬防复读(%s, attempt=%d): topic=%s", dup_reason, attempt + 1, topic)
                if not force:
                    self._record_log(
                        trigger_kind="ai_autonomous_scan",
                        category="none",
                        topic=f"防复读静默({topic})",
                        speech=f"[防复读拦截] 与近期已播内容高度重合({dup_reason})，本轮保持安静",
                        delivered=False,
                        delivery_status="skipped_duplicate",
                        detail=dup_reason,
                    )
                    return {"ok": True, "spoken": False, "reason": f"dedup_blocked:{dup_reason}", "topic": topic}
                continue

            chosen_payload = {
                "category": category,
                "topic": topic,
                "speech": speech,
                "reason": reason,
                "priority": priority,
            }
            chosen_followup_sym = followup_sym if (followup_sym and (angle_id == "symptom_followup" or category == "symptom_followup")) else None
            break

        if chosen_payload is None:
            if not force:
                return {"ok": False, "spoken": False, "reason": "llm_unavailable"}
            # 手动强制演练兜底：保证输出一条完全不重复的新鲜话术
            if ctx.get("followup_symptoms"):
                sym = ctx["followup_symptoms"][0]
                chosen_followup_sym = sym
                chosen_payload = {
                    "category": "symptom_followup",
                    "topic": "症状随访确认",
                    "speech": f"对了，之前听您说「{sym['content']}」，现在好些了吗、还难受不？要是已经好了跟我说一声，我顺手把这条临时记录清掉！",
                    "reason": "短期不适记忆随访闭环",
                    "priority": "normal",
                }
            elif ctx.get("fresh_news"):
                hl = ctx["fresh_news"][0][:26]
                chosen_payload = {
                    "category": "news_chat",
                    "topic": "今日新鲜资讯",
                    "speech": f"刚刷到一条新鲜事儿：「{hl}」，您听说了吗？想听详情随时叫我给您念念！",
                    "reason": "未播报新鲜新闻分享",
                    "priority": "normal",
                }
            else:
                chosen_payload = {
                    "category": "music_relax",
                    "topic": "轻松听歌邀请",
                    "speech": "忙了这么一会儿，要不要我在线给您放首喜欢的歌放松放松？周杰伦、老歌、轻音乐随您点！",
                    "reason": "多元陪伴轮换",
                    "priority": "low",
                }

        halo = "amber" if chosen_payload["priority"] == "high" else "warm_white"
        res = await self._deliver_proactive(
            trigger_kind="ai_autonomous_scan",
            category=chosen_payload["category"],
            topic=chosen_payload["topic"],
            speech=chosen_payload["speech"],
            halo_mode=halo,
            bypass_cooldown=True,
        )
        if chosen_followup_sym and res.get("delivery_status") != "busy":
            memory_bridge.mark_followup_asked(int(chosen_followup_sym["id"]))
        res["reason"] = chosen_payload["reason"]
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
