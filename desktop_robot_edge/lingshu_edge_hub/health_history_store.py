"""QRing R08_1B01 全天每半小时健康历史存储与 BigData 离线缓存解析器（仿 QRing App）。

支持持久化存储（SQLite）：
- 每日 48 个半小时时段（00:00 ~ 23:30）的心率 (bpm)、血氧 (%)、步数、热量 (kcal)、距离 (m)
- 夜间睡眠分期（深睡 / 浅睡 / REM / 清醒 时长、入睡/醒来时间与分期时间轴）
- 指环硬件离线自动采集状态（0x16 心率自动巡检开关/周期、0x2C 血氧自动巡检开关、最近缓存同步时间）
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DB_PATH = DATA_DIR / "qring_health_history.db"

SLOT_LABELS = [f"{i // 2:02d}:{(i % 2) * 30:02d}" for i in range(48)]


def today_str() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d")


def current_slot_index() -> int:
    now = dt.datetime.now()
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
    payload = raw[6:] if (raw[0] == 0xBC and raw[1] == 0x2A) else raw
    result: dict[int, int] = {}

    # 格式 A（实测 R08_1B01 真机 55B = 6B头 + 49B载荷）: [day_offset(0=今天), 48B (24小时 x (min, max))]
    if len(payload) % 49 == 0 and len(payload) >= 49:
        off = 0
        while off + 49 <= len(payload):
            day_off = payload[off]
            block = payload[off + 1 : off + 49]
            if day_off == 0:
                for h in range(24):
                    v_min, v_max = block[h * 2], block[h * 2 + 1]
                    vals = [v for v in (v_min, v_max) if 70 <= v <= 100]
                    if vals:
                        result[h * 2] = round(sum(vals) / len(vals))
                break
            off += 49
        if result:
            return result

    # 格式 B: [days_count, day_offset, 48 bytes (24h x (min, max)) ...]
    if len(payload) >= 50 and 1 <= payload[0] <= 7:
        off = 1
        while off + 49 <= len(payload):
            day_off = payload[off]
            block = payload[off + 1 : off + 49]
            if day_off == 0:
                for h in range(24):
                    v_min, v_max = block[h * 2], block[h * 2 + 1]
                    vals = [v for v in (v_min, v_max) if 70 <= v <= 100]
                    if vals:
                        result[h * 2] = round(sum(vals) / len(vals))
                break
            off += 49
        if result:
            return result

    # 兼容直接 48 字节半小时序列
    if len(payload) >= 48:
        for i in range(48):
            if 70 <= payload[i] <= 100:
                result[i] = int(payload[i])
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
        # 取最新一天 (day_offset == 0 或第 1 条)
        day_off = payload[off]
        blk_len = payload[off + 1]
        if blk_len >= 6 and off + 2 + blk_len <= len(payload):
            blk = payload[off + 2 : off + 2 + blk_len]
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
            _ = day_off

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

    def set_meta(self, key: str, value: Any) -> None:
        raw = json.dumps(value, ensure_ascii=False)
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO sync_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, raw),
            )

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
        d = date_str or today_str()
        s = current_slot_index() if slot_idx is None else max(0, min(47, int(slot_idx)))
        now_iso = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                "SELECT hr_bpm, spo2_pct, steps, calories_kcal, distance_m FROM half_hour_metrics WHERE date_str=? AND slot_idx=?",
                (d, s),
            ).fetchone()
            cur_st = int(cur["steps"] or 0) if cur else 0
            cur_cal = int(cur["calories_kcal"] or 0) if cur else 0
            cur_dist = int(cur["distance_m"] or 0) if cur else 0
            new_hr = hr_bpm if (hr_bpm is not None and 30 <= hr_bpm <= 220) else (cur["hr_bpm"] if cur else None)
            new_sp = spo2_pct if (spo2_pct is not None and 70 <= spo2_pct <= 100) else (cur["spo2_pct"] if cur else None)
            new_st = max(int(steps), cur_st) if (steps is not None and steps >= 0) else cur_st
            new_cal = max(int(calories_kcal), cur_cal) if (calories_kcal is not None and calories_kcal >= 0) else cur_cal
            new_dist = max(int(distance_m), cur_dist) if (distance_m is not None and distance_m >= 0) else cur_dist
            conn.execute(
                """
                INSERT INTO half_hour_metrics(date_str, slot_idx, hr_bpm, spo2_pct, steps, calories_kcal, distance_m, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(date_str, slot_idx) DO UPDATE SET
                    hr_bpm=excluded.hr_bpm,
                    spo2_pct=excluded.spo2_pct,
                    steps=excluded.steps,
                    calories_kcal=excluded.calories_kcal,
                    distance_m=excluded.distance_m,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (d, s, new_hr, new_sp, new_st, new_cal, new_dist, source, now_iso),
            )

    def ingest_cache_sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        """接收来自 ESP32-C3 的完整指环 Flash 离线缓存同步包（心率/步数/血氧/睡眠/硬件自动设置）。"""
        d = payload.get("date") or today_str()
        now_iso = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        hr_slots = payload.get("hr_slots") or []
        spo2_slots = payload.get("spo2_slots") or []
        step_slots = payload.get("step_slots") or []
        cal_slots = payload.get("cal_slots") or []
        dist_slots = payload.get("dist_slots") or []

        # 解析 BigData 血氧缓存（若有原始十六进制）
        bd_spo2_hex = (payload.get("bigdata_spo2_hex") or "").strip()
        bd_spo2_map = parse_oudmon_bigdata_spo2(bd_spo2_hex)
        if bd_spo2_map:
            if len(spo2_slots) < 48:
                spo2_slots = list(spo2_slots) + [0] * (48 - len(spo2_slots))
            for k, v in bd_spo2_map.items():
                if 0 <= k < 48 and spo2_slots[k] == 0:
                    spo2_slots[k] = v

        # 合并 48 个半小时桶写入 SQLite（若是今天，过滤掉未来时段，防止指环循环缓存里残余的昨夜23:xx数据混入今天）
        is_today = d == today_str()
        max_slot = current_slot_index() if is_today else 47
        hr_cnt = 0
        sp_cnt = 0
        step_total = 0
        latest_hr = None
        latest_sp = None
        for i in range(48):
            if i > max_slot:
                continue
            hv = int(hr_slots[i]) if i < len(hr_slots) and hr_slots[i] else None
            sv = int(spo2_slots[i]) if i < len(spo2_slots) and spo2_slots[i] else None
            st = int(step_slots[i]) if i < len(step_slots) and step_slots[i] else None
            cl = int(cal_slots[i]) if i < len(cal_slots) and cal_slots[i] else None
            ds = int(dist_slots[i]) if i < len(dist_slots) and dist_slots[i] else None
            if hv and 30 <= hv <= 220:
                hr_cnt += 1
                latest_hr = hv
            else:
                hv = None
            if sv and 70 <= sv <= 100:
                sp_cnt += 1
                latest_sp = sv
            else:
                sv = None
            if st and st > 0:
                step_total += st
            if any(x is not None for x in (hv, sv, st, cl, ds)):
                self.record_live_point(
                    hr_bpm=hv,
                    spo2_pct=sv,
                    steps=st,
                    calories_kcal=cl,
                    distance_m=ds,
                    source="ring_flash_cache",
                    date_str=d,
                    slot_idx=i,
                )
        # 清理今天数据库中可能残余的未来时段点
        if is_today:
            with self._lock, self._conn() as conn:
                conn.execute("DELETE FROM half_hour_metrics WHERE date_str=? AND slot_idx>?", (d, max_slot))

        # 解析睡眠（支持直接结构化对象或 BigData 0xBC 0x27 原始十六进制）
        sleep_obj = payload.get("sleep")
        bd_sleep_hex = (payload.get("bigdata_sleep_hex") or "").strip()
        if not sleep_obj and bd_sleep_hex:
            sleep_obj = parse_oudmon_bigdata_sleep(bd_sleep_hex)

        sleep_saved = False
        if isinstance(sleep_obj, dict) and int(sleep_obj.get("total_minutes", 0)) > 0:
            with self._lock, self._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO daily_sleep(
                        date_str, total_minutes, deep_minutes, light_minutes, rem_minutes, awake_minutes,
                        bedtime, wakeup, score, segments_json, source, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(date_str) DO UPDATE SET
                        total_minutes=excluded.total_minutes,
                        deep_minutes=excluded.deep_minutes,
                        light_minutes=excluded.light_minutes,
                        rem_minutes=excluded.rem_minutes,
                        awake_minutes=excluded.awake_minutes,
                        bedtime=excluded.bedtime,
                        wakeup=excluded.wakeup,
                        score=excluded.score,
                        segments_json=excluded.segments_json,
                        source=excluded.source,
                        updated_at=excluded.updated_at
                    """,
                    (
                        d,
                        int(sleep_obj.get("total_minutes", 0)),
                        int(sleep_obj.get("deep_minutes", 0)),
                        int(sleep_obj.get("light_minutes", 0)),
                        int(sleep_obj.get("rem_minutes", 0)),
                        int(sleep_obj.get("awake_minutes", 0)),
                        str(sleep_obj.get("bedtime", "")),
                        str(sleep_obj.get("wakeup", "")),
                        int(sleep_obj.get("score", 0)),
                        json.dumps(sleep_obj.get("segments", []), ensure_ascii=False),
                        "ring_flash_cache",
                        now_iso,
                    ),
                )
            sleep_saved = True

        # 保存指环硬件自动记录配置与同步摘要
        self.set_meta("last_cache_sync_at", now_iso)
        self.set_meta("last_cache_sync_date", d)
        if "auto_hr_enabled" in payload:
            self.set_meta("auto_hr_enabled", bool(payload["auto_hr_enabled"]))
        if "auto_hr_interval_min" in payload:
            self.set_meta("auto_hr_interval_min", int(payload["auto_hr_interval_min"]))
        if "auto_spo2_enabled" in payload:
            self.set_meta("auto_spo2_enabled", bool(payload["auto_spo2_enabled"]))
        if "c3_mode" in payload:
            self.set_meta("c3_mode", str(payload["c3_mode"]))
        if bd_sleep_hex:
            self.set_meta("last_bd_sleep_hex_len", len(bd_sleep_hex) // 2)
        if bd_spo2_hex:
            self.set_meta("last_bd_spo2_hex_len", len(bd_spo2_hex) // 2)
        self.set_meta(
            "last_cache_counts",
            {
                "hr_points": hr_cnt,
                "spo2_points": sp_cnt,
                "steps_total": step_total,
                "sleep_found": sleep_saved,
                "bd_sleep_bytes": len(bd_sleep_hex.replace(" ", "")) // 2,
                "bd_spo2_bytes": len(bd_spo2_hex.replace(" ", "")) // 2,
            },
        )
        return {
            "date": d,
            "hr_points": hr_cnt,
            "spo2_points": sp_cnt,
            "steps_total": step_total,
            "sleep_found": sleep_saved,
            "latest_hr": latest_hr,
            "latest_spo2": latest_sp,
        }

    def get_day_dashboard(self, date_str: str | None = None) -> dict[str, Any]:
        d = date_str or today_str()
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM half_hour_metrics WHERE date_str=? ORDER BY slot_idx ASC",
                (d,),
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
