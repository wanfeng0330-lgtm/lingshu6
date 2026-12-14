"""QRing R08_1B01 全天每半小时健康历史存储与 BigData 离线缓存解析器（仿 QRing App）。

支持持久化存储（SQLite）：
- 每日 48 个半小时时段（00:00 ~ 23:30）的心率 (bpm)、血氧 (%)、步数、热量 (kcal)、距离 (m)
- 夜间睡眠分期（深睡 / 浅睡 / REM / 清醒 时长、入睡/醒来时间与分期时间轴）
- 指环硬件离线自动采集状态（0x16 心率自动巡检开关/周期、0x2C 血氧自动巡检开关、最近缓存同步时间）
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DB_PATH = Path(os.getenv("LINGSHU_HEALTH_DB_PATH") or (DATA_DIR / "qring_health_history.db"))

RING_TIMEZONE = dt.timezone(dt.timedelta(hours=8))

SLOT_LABELS = [f"{i // 2:02d}:{(i % 2) * 30:02d}" for i in range(48)]


def today_str() -> str:
    return dt.datetime.now(RING_TIMEZONE).strftime("%Y-%m-%d")


def current_slot_index() -> int:
    now = dt.datetime.now(RING_TIMEZONE)
    return now.hour * 2 + (1 if now.minute >= 30 else 0)


def parse_oudmon_bigdata_spo2(hex_str: str) -> dict[int, int]:
    """解析 Oudmon/Colmi BigData 0xBC 0x2A 血氧历史缓存 -> {slot_0_47: spo2_pct}。

    兼容标准 24 小时 (min/max 每小时2字节 = 48B) 与 48 半小时布局；返回有效血氧 70..100 的半小时映射。
    """
    if not hex_str:
        return {}
    try:
        raw = bytes.fromhex(hex_str.replace(" ", ""))
    except ValueError:
        return {}
    if len(raw) < 8:
        return {}

    # 剥离 6 字节 BC header: [0xBC, 0x2A, len_lo, len_hi, crc_lo, crc_hi]
    framed = raw[:2] == bytes((0xBC, 0x2A))
    payload = raw[6:] if framed else raw
    result: dict[int, int] = {}

    # 只有恰好 48 字节的无头帧才是旧版半小时序列。
    if len(payload) == 48 and not framed:
        return {i: value for i, value in enumerate(payload) if 70 <= value <= 100}

    if len(payload) >= 49 and len(payload) % 49 == 0:
        offset = 0
    elif len(payload) >= 50 and (len(payload) - 1) == payload[0] * 49:
        offset = 1
    else:
        return {}

    for i in range(offset, len(payload), 49):
        if payload[i] != 0:
            continue
        for hour in range(24):
            start = i + 1 + hour * 2
            values = [value for value in payload[start:start + 2] if 70 <= value <= 100]
            if values:
                result[hour * 2] = round(sum(values) / len(values))
        break
    return result


def parse_oudmon_bigdata_sleep(hex_str: str) -> dict[str, Any] | None:
    """解析 Oudmon/Colmi BigData 0xBC 0x27 睡眠分期缓存 -> 睡眠总览与分期段列表。"""
    if not hex_str:
        return None
    try:
        raw = bytes.fromhex(hex_str.replace(" ", ""))
    except ValueError:
        return None
    if len(raw) < 12:
        return None

    payload = raw[6:] if (raw[0] == 0xBC and raw[1] == 0x27) else raw
    # Oudmon BigData Sleep 常见头部: [days_count, day_idx, data_len, start_min_lo, start_min_hi, end_min_lo, end_min_hi, (stage, dur_min)...]
    if len(payload) < 8:
        return None

    stage_names = {1: "awake", 2: "light", 3: "deep", 4: "rem", 5: "awake", 0: "awake"}
    segments: list[dict[str, Any]] = []
    totals = {"deep": 0, "light": 0, "rem": 0, "awake": 0}

    # 尝试标准 Oudmon 协议头（days_count <= 7）
    days_cnt = payload[0]
    bedtime_str = ""
    wakeup_str = ""
    if 1 <= days_cnt <= 7 and len(payload) >= 10:
        off = 1
        for _ in range(days_cnt):
            if off + 2 > len(payload):
                return None
            day_off, blk_len = payload[off:off + 2]
            off += 2
            if blk_len < 6 or off + blk_len > len(payload):
                return None
            blk = payload[off:off + blk_len]
            off += blk_len
            if day_off != 0:
                continue
            # 字节 0..1: 入睡相对当天0点分钟数（可能 > 1440 或前一天分钟），字节 2..3: 醒来分钟数
            st_min = int.from_bytes(blk[0:2], "little") % 1440
            ed_min = int.from_bytes(blk[2:4], "little") % 1440
            bedtime_str = f"{st_min // 60:02d}:{st_min % 60:02d}"
            wakeup_str = f"{ed_min // 60:02d}:{ed_min % 60:02d}"
            cur_min = st_min
            pos = 4
            while pos + 1 < len(blk):
                st_code = blk[pos]
                dur = blk[pos + 1]
                pos += 2
                if dur == 0 or dur > 240:
                    continue
                st_key = stage_names.get(st_code, "light")
                totals[st_key] += dur
                s_h, s_m = (cur_min % 1440) // 60, (cur_min % 1440) % 60
                e_min = cur_min + dur
                e_h, e_m = (e_min % 1440) // 60, (e_min % 1440) % 60
                segments.append({
                    "stage": st_key,
                    "start": f"{s_h:02d}:{s_m:02d}",
                    "end": f"{e_h:02d}:{e_m:02d}",
                    "minutes": dur,
                })
                cur_min = e_min
            break

    total_sleep = totals["deep"] + totals["light"] + totals["rem"]
    if total_sleep <= 0:
        return None

    # 计算仿 QRing 睡眠评分（总时长 7-9h + 深睡占比 20%-35%）
    dur_score = min(60, round(total_sleep / 450.0 * 60))
    deep_ratio = totals["deep"] / max(1, total_sleep)
    deep_score = min(25, round(deep_ratio / 0.25 * 25))
    awake_penalty = min(15, totals["awake"] // 5)
    score = max(40, min(100, dur_score + deep_score + (15 - awake_penalty)))

    return {
        "total_minutes": total_sleep,
        "deep_minutes": totals["deep"],
        "light_minutes": totals["light"],
        "rem_minutes": totals["rem"],
        "awake_minutes": totals["awake"],
        "bedtime": bedtime_str or "--:--",
        "wakeup": wakeup_str or "--:--",
        "score": score,
        "segments": segments,
    }


class HealthHistoryStore:
    def __init__(self, db_path: Path | str = DB_PATH) -> None:
        self._db_path = Path(db_path)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS half_hour_metrics (
                    date_str TEXT NOT NULL,
                    slot_idx INTEGER NOT NULL,
                    hr_bpm INTEGER,
                    spo2_pct INTEGER,
                    steps INTEGER DEFAULT 0,
                    calories_kcal INTEGER DEFAULT 0,
                    distance_m INTEGER DEFAULT 0,
                    source TEXT DEFAULT 'esp32_c3_gateway',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (date_str, slot_idx)
                );
                CREATE TABLE IF NOT EXISTS daily_sleep (
                    date_str TEXT PRIMARY KEY,
                    total_minutes INTEGER DEFAULT 0,
                    deep_minutes INTEGER DEFAULT 0,
                    light_minutes INTEGER DEFAULT 0,
                    rem_minutes INTEGER DEFAULT 0,
                    awake_minutes INTEGER DEFAULT 0,
                    bedtime TEXT DEFAULT '',
                    wakeup TEXT DEFAULT '',
                    score INTEGER DEFAULT 0,
                    segments_json TEXT DEFAULT '[]',
                    source TEXT DEFAULT 'ring_flash_cache',
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sync_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(half_hour_metrics)")}
            for flag, column in (("hr_live", "hr_bpm"), ("spo2_live", "spo2_pct")):
                if flag not in columns:
                    conn.execute(f"ALTER TABLE half_hour_metrics ADD COLUMN {flag} INTEGER NOT NULL DEFAULT 0")
                    conn.execute(
                        f"UPDATE half_hour_metrics SET {flag}=1 WHERE {column} IS NOT NULL AND source!='ring_flash_cache'"
                    )

    @staticmethod
    def _write_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:
        conn.execute(
            "INSERT INTO sync_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def set_meta(self, key: str, value: Any) -> None:
        with self._lock, self._conn() as conn:
            self._write_meta(conn, key, value)

    def get_all_meta(self) -> dict[str, Any]:
        with self._lock, self._conn() as conn:
            rows = conn.execute("SELECT key, value FROM sync_meta").fetchall()
        out: dict[str, Any] = {}
        for r in rows:
            try:
                out[r["key"]] = json.loads(r["value"])
            except Exception:
                out[r["key"]] = r["value"]
        return out

    def record_live_point(
        self,
        hr_bpm: int | None = None,
        spo2_pct: int | None = None,
        steps: int | None = None,
        calories_kcal: int | None = None,
        distance_m: int | None = None,
        source: str = "esp32_c3_gateway",
        date_str: str | None = None,
        slot_idx: int | None = None,
    ) -> None:
        if all(v is None for v in (hr_bpm, spo2_pct, steps, calories_kcal, distance_m)):
            return
        now = dt.datetime.now(RING_TIMEZONE)
        day = date_str or now.date().isoformat()
        slot = now.hour * 2 + now.minute // 30 if slot_idx is None else max(0, min(47, int(slot_idx)))
        hr = hr_bpm if hr_bpm is not None and 30 <= hr_bpm <= 220 else None
        spo2 = spo2_pct if spo2_pct is not None and 70 <= spo2_pct <= 100 else None
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._conn() as conn:
            self._write_slot(conn, day, slot, (hr, spo2, steps, calories_kcal, distance_m), source, stamp)

    @staticmethod
    def _write_slot(conn: sqlite3.Connection, day: str, slot: int, values: tuple, source: str, stamp: str) -> None:
        hr, spo2, steps, calories, distance = values
        live = source != "ring_flash_cache"
        conn.execute(
            """
            INSERT INTO half_hour_metrics(
                date_str, slot_idx, hr_bpm, spo2_pct, steps, calories_kcal, distance_m, source, updated_at, hr_live, spo2_live
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date_str, slot_idx) DO UPDATE SET
                hr_bpm=CASE WHEN excluded.hr_live OR NOT hr_live THEN COALESCE(excluded.hr_bpm, hr_bpm) ELSE hr_bpm END,
                spo2_pct=CASE WHEN excluded.spo2_live OR NOT spo2_live THEN COALESCE(excluded.spo2_pct, spo2_pct) ELSE spo2_pct END,
                hr_live=MAX(hr_live, excluded.hr_live),
                spo2_live=MAX(spo2_live, excluded.spo2_live),
                steps=MAX(COALESCE(steps, 0), excluded.steps),
                calories_kcal=MAX(COALESCE(calories_kcal, 0), excluded.calories_kcal),
                distance_m=MAX(COALESCE(distance_m, 0), excluded.distance_m),
                source=CASE WHEN excluded.source='ring_flash_cache' AND (hr_live OR spo2_live) THEN source ELSE excluded.source END,
                updated_at=excluded.updated_at
            """,
            (day, slot, hr, spo2, max(0, steps or 0), max(0, calories or 0), max(0, distance or 0),
             source, stamp, int(live and hr is not None), int(live and spo2 is not None)),
        )

    def ingest_cache_sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        """校验后一次写入半小时记录、睡眠和同步摘要。"""
        now = dt.datetime.now(RING_TIMEZONE)
        today = now.date().isoformat()
        day = payload.get("date", today)
        if not isinstance(day, str) or dt.date.fromisoformat(day).isoformat() != day or day > today:
            raise ValueError("date 必须是有效且不晚于今天的 YYYY-MM-DD 日期")

        def slots(key: str) -> list[int]:
            values = payload.get(key, [])
            if not isinstance(values, list) or len(values) > 48 or any(
                type(value) is not int or not 0 <= value <= 2147483647 for value in values
            ):
                raise ValueError(f"{key} 必须是最多 48 项的非负整数数组")
            return values + [0] * (48 - len(values))

        def hex_field(key: str) -> str:
            value = payload.get(key, "")
            if not isinstance(value, str) or len(value) > 8192:
                raise ValueError(f"{key} 必须是十六进制字符串")
            return bytes.fromhex(value).hex()

        heart_rates, oxygen, step_counts, calories, distances = [
            slots(key) for key in ("hr_slots", "spo2_slots", "step_slots", "cal_slots", "dist_slots")
        ]
        spo2_hex = hex_field("bigdata_spo2_hex")
        sleep_hex = hex_field("bigdata_sleep_hex")
        for slot, spo2 in parse_oudmon_bigdata_spo2(spo2_hex).items():
            if not oxygen[slot]:
                oxygen[slot] = spo2

        sleep = payload.get("sleep")
        if sleep is not None and not isinstance(sleep, dict):
            raise ValueError("sleep 必须是对象")
        sleep = sleep or parse_oudmon_bigdata_sleep(sleep_hex)
        sleep_values = None
        if sleep:
            minutes = [sleep.get(key, 0) for key in ("total_minutes", "deep_minutes", "light_minutes", "rem_minutes", "awake_minutes")]
            score = sleep.get("score", 0)
            bedtime, wakeup = sleep.get("bedtime", ""), sleep.get("wakeup", "")
            segments = sleep.get("segments", [])
            if (any(type(value) is not int or not 0 <= value <= 1440 for value in minutes)
                or type(score) is not int or not 0 <= score <= 100
                or not all(isinstance(value, str) and len(value) <= 5 for value in (bedtime, wakeup))
                or not isinstance(segments, list) or len(segments) > 1440
                or any(not isinstance(segment, dict) for segment in segments)):
                raise ValueError("睡眠记录格式无效")
            if minutes[0] > 0:
                sleep_values = (*minutes, bedtime, wakeup, score, json.dumps(segments, ensure_ascii=False))

        meta = {}
        for key in ("auto_hr_enabled", "auto_spo2_enabled"):
            if key in payload:
                if type(payload[key]) is not bool:
                    raise ValueError(f"{key} 必须是布尔值")
                meta[key] = payload[key]
        if "auto_hr_interval_min" in payload:
            interval = payload["auto_hr_interval_min"]
            if type(interval) is not int or not 0 <= interval <= 1440:
                raise ValueError("自动测量间隔无效")
            meta["auto_hr_interval_min"] = interval
        if "c3_mode" in payload:
            if payload["c3_mode"] not in ("stay", "burst"):
                raise ValueError("C3 模式无效")
            meta["c3_mode"] = payload["c3_mode"]

        max_slot = now.hour * 2 + now.minute // 30 if day == today else 47
        records = []
        for slot in range(max_slot + 1):
            hr = heart_rates[slot] if 30 <= heart_rates[slot] <= 220 else None
            spo2 = oxygen[slot] if 70 <= oxygen[slot] <= 100 else None
            values = (hr, spo2, step_counts[slot], calories[slot], distances[slot])
            if any(values):
                records.append((slot, values))
        hr_points = [values[0] for _, values in records if values[0] is not None]
        spo2_points = [values[1] for _, values in records if values[1] is not None]
        counts = {
            "hr_points": len(hr_points), "spo2_points": len(spo2_points),
            "steps_total": sum(values[2] for _, values in records), "sleep_found": sleep_values is not None,
        }
        stamp = now.strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._conn() as conn:
            for slot, values in records:
                self._write_slot(conn, day, slot, values, "ring_flash_cache", stamp)
            if sleep_values:
                conn.execute(
                    """
                    INSERT INTO daily_sleep(
                        date_str,total_minutes,deep_minutes,light_minutes,rem_minutes,awake_minutes,
                        bedtime,wakeup,score,segments_json,source,updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,'ring_flash_cache',?)
                    ON CONFLICT(date_str) DO UPDATE SET
                        total_minutes=excluded.total_minutes, deep_minutes=excluded.deep_minutes,
                        light_minutes=excluded.light_minutes, rem_minutes=excluded.rem_minutes,
                        awake_minutes=excluded.awake_minutes, bedtime=excluded.bedtime, wakeup=excluded.wakeup,
                        score=excluded.score, segments_json=excluded.segments_json, updated_at=excluded.updated_at
                    """,
                    (day, *sleep_values, stamp),
                )
            meta.update(last_cache_sync_at=stamp, last_cache_sync_date=day,
                        last_bd_sleep_hex_len=len(sleep_hex) // 2, last_bd_spo2_hex_len=len(spo2_hex) // 2)
            meta["last_cache_counts"] = {**counts, "bd_sleep_bytes": len(sleep_hex) // 2, "bd_spo2_bytes": len(spo2_hex) // 2}
            for key, value in meta.items():
                self._write_meta(conn, key, value)
        return {"date": day, **counts, "latest_hr": hr_points[-1] if hr_points else None,
                "latest_spo2": spo2_points[-1] if spo2_points else None}

    def get_day_dashboard(self, date_str: str | None = None) -> dict[str, Any]:
        d = date_str or today_str()
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM half_hour_metrics WHERE date_str=? AND slot_idx<=? ORDER BY slot_idx ASC",
                (d, current_slot_index() if d == today_str() else 47),
            ).fetchall()
            sleep_row = conn.execute(
                "SELECT * FROM daily_sleep WHERE date_str=?",
                (d,),
            ).fetchone()
            date_rows = conn.execute(
                "SELECT DISTINCT date_str FROM half_hour_metrics ORDER BY date_str DESC LIMIT 14"
            ).fetchall()

        by_slot = {int(r["slot_idx"]): dict(r) for r in rows}
        slots: list[dict[str, Any]] = []
        hr_vals: list[int] = []
        spo2_vals: list[int] = []
        total_steps = 0
        total_cal = 0
        total_dist = 0

        for idx in range(48):
            r = by_slot.get(idx)
            hr = r["hr_bpm"] if r and r["hr_bpm"] else None
            sp = r["spo2_pct"] if r and r["spo2_pct"] else None
            st = int(r["steps"] or 0) if r else 0
            cl = int(r["calories_kcal"] or 0) if r else 0
            ds = int(r["distance_m"] or 0) if r else 0
            if hr is not None:
                hr_vals.append(hr)
            if sp is not None:
                spo2_vals.append(sp)
            total_steps += st
            total_cal += cl
            total_dist += ds
            slots.append({
                "slot": idx,
                "label": SLOT_LABELS[idx],
                "hr_bpm": hr,
                "spo2_pct": sp,
                "steps": st,
                "calories_kcal": cl,
                "distance_m": ds,
                "source": r["source"] if r else None,
            })

        sleep_data = None
        if sleep_row:
            try:
                segs = json.loads(sleep_row["segments_json"] or "[]")
            except Exception:
                segs = []
            sleep_data = {
                "total_minutes": int(sleep_row["total_minutes"] or 0),
                "deep_minutes": int(sleep_row["deep_minutes"] or 0),
                "light_minutes": int(sleep_row["light_minutes"] or 0),
                "rem_minutes": int(sleep_row["rem_minutes"] or 0),
                "awake_minutes": int(sleep_row["awake_minutes"] or 0),
                "bedtime": sleep_row["bedtime"] or "--:--",
                "wakeup": sleep_row["wakeup"] or "--:--",
                "score": int(sleep_row["score"] or 0),
                "segments": segs,
                "updated_at": sleep_row["updated_at"],
            }

        available_dates = [r["date_str"] for r in date_rows]
        if today_str() not in available_dates:
            available_dates.insert(0, today_str())

        return {
            "date": d,
            "is_today": d == today_str(),
            "available_dates": available_dates,
            "slots": slots,
            "summary": {
                "hr_avg": round(sum(hr_vals) / len(hr_vals)) if hr_vals else None,
                "hr_min": min(hr_vals) if hr_vals else None,
                "hr_max": max(hr_vals) if hr_vals else None,
                "hr_count": len(hr_vals),
                "spo2_avg": round(sum(spo2_vals) / len(spo2_vals)) if spo2_vals else None,
                "spo2_min": min(spo2_vals) if spo2_vals else None,
                "spo2_max": max(spo2_vals) if spo2_vals else None,
                "spo2_count": len(spo2_vals),
                "total_steps": total_steps,
                "step_goal": 8000,
                "total_calories_kcal": total_cal,
                "total_distance_km": round(total_dist / 1000.0, 2),
            },
            "sleep": sleep_data,
            "meta": self.get_all_meta(),
        }


health_history_store = HealthHistoryStore()
