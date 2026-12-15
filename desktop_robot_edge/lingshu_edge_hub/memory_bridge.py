"""灵枢智护 · 分层记忆桥接模块（严格区分「长期重要记忆」与「短期动态/临时症状记忆」）。

设计原则：
1. 长期记忆 (`tier="long_term"`)：永久保存的重要核心档案——过敏禁忌、慢性病史、长期服药方案、
   中医体质、稳定饮食/作息偏好、本人与家人姓名称呼；
2. 短期记忆 (`tier="short_term"`)：临时身体不适（头疼/发烧/感冒/嗓子痛/拉肚子/没睡好等）与
   近期临时动态（如今天几点吃感冒药），带记录时间戳与随访状态：
   - 主动巡检可温和随访一次（如“之前听您说头疼，现在还疼吗？”），绝不反复刷屏；
   - 一旦用户答复“不疼了 / 好了 / 没事了”，自动删除对应短期记忆并实时推送到智控台；
   - 非症状类过期短期琐事超过 72 小时自动清理，避免长期污染上下文。
3. 相似去重强化：同类别高度相似内容自动合并强化 hit_count，不堆砌重复条目。
"""

from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN_LINGSHU_DB = Path(os.getenv("LINGSHU_CORE_DB") or (REPO_ROOT / "server" / "lingshu.db"))
EDGE_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
EDGE_DATA_DIR.mkdir(parents=True, exist_ok=True)
EDGE_MEMORY_FILE = EDGE_DATA_DIR / "elder_memories.json"
XIAOZHI_MEMORY_YAML = Path(
    os.getenv("XIAOZHI_MEMORY_YAML") or (REPO_ROOT / "xiaozhi-esp32-server" / "data" / ".memory.yaml")
)

KIND_LABELS = {
    "allergy": "过敏与禁忌",
    "medication": "用药提醒",
    "constitution": "中医体质",
    "condition": "慢病与症状",
    "symptom": "临时不适",
    "preference": "生活习惯偏好",
    "family": "家属与联系人",
    "fact": "健康事实",
}

TIER_LABELS = {
    "long_term": "长期记忆（重要持久）",
    "short_term": "短期记忆（临时/可随访销项）",
}

# 明确属于短期急性不适/临时状态的关键词
_SHORT_TERM_SYMPTOM_RE = re.compile(
    r"(头疼|头痛|发烧|发热|感冒|咳嗽|流鼻涕|嗓子疼|嗓子痛|喉咙痛|肚子疼|胃疼|拉肚子|腹泻|"
    r"牙疼|牙痛|恶心|头晕|耳鸣|落枕|扭伤|没睡好|睡不好|睡眠不好|失眠了|有点累|不太舒服|不舒服|上火了)"
)
_SHORT_TERM_TIME_RE = re.compile(r"(今天|今儿|昨晚|昨天|刚才|刚刚|这会儿|今晚|明天|\d{1,2}点\d{0,2}分?吃)")
_CHRONIC_LONG_TERM_RE = re.compile(
    r"(高血压|糖尿病|心脏病|冠心病|哮喘|痛风|关节炎|老寒腿|慢性|长期|一直|平时|过敏|忌口|偏好|喜欢|体质|父亲|母亲|儿子|女儿|老伴|名字|我叫)"
)

# 症状同义归一化，方便“不头疼了”精准命中“今天头痛不太舒服”
_SYMPTOM_SYNONYM_GROUPS: list[tuple[str, ...]] = [
    ("头疼", "头痛", "偏头痛", "脑袋疼"),
    ("发烧", "发热", "高烧", "低烧"),
    ("感冒", "着凉", "流鼻涕", "鼻塞", "感冒药"),
    ("咳嗽", "咳痰", "干咳"),
    ("嗓子疼", "嗓子痛", "喉咙痛", "咽痛"),
    ("肚子疼", "腹痛", "胃疼", "胃痛", "拉肚子", "腹泻"),
    ("牙疼", "牙痛"),
    ("头晕", "眩晕"),
    ("失眠", "睡眠不好", "没睡好", "睡不着"),
    ("累", "疲惫", "乏力", "不舒服"),
]


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _now_iso() -> str:
    return _now_dt().isoformat(timespec="seconds")


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(str(ts))
        if d.tzinfo is None:
            d = d.replace(tzinfo=_now_dt().tzinfo)
        return d
    except Exception:
        return None


def _norm_content(text: str) -> str:
    return re.sub(r"[\s，。！？、；：:,.!?\-\(\)（）\"'《》]", "", (text or "").strip().lower())


def is_temporary_symptom(content: str, kind: str = "") -> bool:
    txt = (content or "").strip()
    if kind == "symptom":
        return True
    if _SHORT_TERM_SYMPTOM_RE.search(txt) and not re.search(r"(高血压|糖尿病|心脏病|慢性|长期|一直|老寒腿|体质)", txt):
        return True
    return False


def classify_memory_tier(content: str, kind: str = "fact", explicit_tier: str = "") -> str:
    t = (explicit_tier or "").strip().lower()
    if t in ("short_term", "long_term"):
        return t
    txt = (content or "").strip()
    if kind == "symptom":
        return "short_term"
    if kind in ("allergy", "constitution", "family"):
        return "long_term"
    if is_temporary_symptom(txt, kind):
        return "short_term"
    if _SHORT_TERM_TIME_RE.search(txt) and not _CHRONIC_LONG_TERM_RE.search(txt):
        return "short_term"
    return "long_term"


def _expand_symptom_terms(text: str) -> set[str]:
    found: set[str] = set()
    raw = (text or "").strip()
    for group in _SYMPTOM_SYNONYM_GROUPS:
        if any(w in raw for w in group):
            found.update(group)
    return found


def _format_age_cn(updated_at: str | None) -> str:
    dt_obj = _parse_iso(updated_at)
    if dt_obj is None:
        return "时间未知"
    delta = _now_dt() - dt_obj
    secs = max(0, int(delta.total_seconds()))
    if secs < 3600:
        return f"{max(1, secs // 60)}分钟前"
    if secs < 86400:
        return f"{secs // 3600}小时前"
    return f"{secs // 86400}天前({dt_obj.strftime('%m-%d')})"


class UnifiedMemoryBridge:
    def __init__(self) -> None:
        self._ensure_edge_store()
        self._migrate_existing_items()

    def _ensure_edge_store(self) -> None:
        if not EDGE_MEMORY_FILE.exists():
            seed = [
                {
                    "id": 1,
                    "tier": "long_term",
                    "kind": "constitution",
                    "content": "平时手脚偏凉、怕吹空调，偏阳虚体质，晚间适合温水泡脚与40度温和热敷",
                    "tags": "阳虚,怕冷",
                    "source": "lingshu_profile_sync",
                    "hit_count": 2,
                    "is_symptom": False,
                    "followup_count": 0,
                    "last_followup_at": "",
                    "updated_at": _now_iso(),
                }
            ]
            EDGE_MEMORY_FILE.write_text(json.dumps(seed, ensure_ascii=False, indent=2), encoding="utf-8")

    def _load_edge_items(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(EDGE_MEMORY_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_edge_items(self, items: list[dict[str, Any]]) -> None:
        EDGE_MEMORY_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def _normalize_item(self, it: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        changed = False
        kind = it.get("kind", "fact")
        if kind not in KIND_LABELS:
            kind = "fact"
            it["kind"] = kind
            changed = True
        tier = it.get("tier")
        if tier not in ("long_term", "short_term"):
            it["tier"] = classify_memory_tier(it.get("content", ""), kind)
            changed = True
        want_symptom = bool(it.get("is_symptom")) if "is_symptom" in it else is_temporary_symptom(it.get("content", ""), kind)
        if it.get("is_symptom") != want_symptom:
            it["is_symptom"] = want_symptom
            changed = True
        if "followup_count" not in it:
            it["followup_count"] = 0
            changed = True
        if "last_followup_at" not in it:
            it["last_followup_at"] = ""
            changed = True
        return it, changed

    def _migrate_existing_items(self) -> None:
        items = self._load_edge_items()
        dirty = False
        cleaned: list[dict[str, Any]] = []
        now = _now_dt()
        for raw in items:
            if not isinstance(raw, dict) or not str(raw.get("content") or "").strip():
                dirty = True
                continue
            it, ch = self._normalize_item(raw)
            if ch:
                dirty = True
            # 自动清理超过 72 小时的非症状短期琐事（如一次性“10点06吃感冒药”）
            if it["tier"] == "short_term" and not it["is_symptom"]:
                ts = _parse_iso(it.get("updated_at"))
                if ts and (now - ts) > timedelta(hours=72):
                    dirty = True
                    continue
            cleaned.append(it)
        if dirty:
            self._save_edge_items(cleaned)

    def _enrich(self, it: dict[str, Any]) -> dict[str, Any]:
        out = dict(it)
        out["tier"] = out.get("tier") if out.get("tier") in ("long_term", "short_term") else classify_memory_tier(out.get("content", ""), out.get("kind", "fact"))
        out["tier_label"] = TIER_LABELS[out["tier"]]
        out["kind_label"] = KIND_LABELS.get(out.get("kind", "fact"), "健康事实")
        out["is_symptom"] = bool(out.get("is_symptom", is_temporary_symptom(out.get("content", ""), out.get("kind", ""))))
        out["age_label"] = _format_age_cn(out.get("updated_at"))
        return out

    def list_edge_memories(self, tier: str | None = None) -> list[dict[str, Any]]:
        self._migrate_existing_items()
        items = [self._enrich(it) for it in self._load_edge_items()]
        if tier in ("long_term", "short_term"):
            items = [it for it in items if it["tier"] == tier]
        # 短期记忆优先按最新时间排序，长期记忆按强化次数与时间排序
        return sorted(
            items,
            key=lambda x: (
                0 if x["tier"] == "short_term" else 1,
                -int(x.get("hit_count", 1)),
                -(_parse_iso(x.get("updated_at")).timestamp() if _parse_iso(x.get("updated_at")) else 0.0),
            ),
        )

    def upsert_edge_memory(
        self,
        content: str,
        kind: str = "fact",
        tags: str = "",
        source: str = "voice_note",
        tier: str = "",
    ) -> dict[str, Any]:
        text = (content or "").strip()
        if not text:
            raise ValueError("记忆内容不能为空")
        if kind not in KIND_LABELS:
            kind = "fact"
        resolved_tier = classify_memory_tier(text, kind, explicit_tier=tier)
        symptom_flag = is_temporary_symptom(text, kind) if resolved_tier == "short_term" else False
        if symptom_flag and kind == "fact":
            kind = "symptom"

        items = self._load_edge_items()
        norm_new = _norm_content(text)
        new_sym_terms = _expand_symptom_terms(text)

        for it in items:
            self._normalize_item(it)
            norm_old = _norm_content(it.get("content", ""))
            exact_or_sub = (
                norm_old == norm_new
                or (len(norm_new) >= 4 and norm_new in norm_old and it.get("tier") == resolved_tier and it.get("kind") == kind)
                or (len(norm_old) >= 4 and norm_old in norm_new and it.get("tier") == resolved_tier and it.get("kind") == kind)
            )
            high_sim = (
                it.get("tier") == resolved_tier
                and it.get("kind") == kind
                and difflib.SequenceMatcher(None, norm_old, norm_new).ratio() >= 0.76
            )
            same_short_symptom = (
                resolved_tier == "short_term"
                and it.get("tier") == "short_term"
                and symptom_flag
                and bool(new_sym_terms & _expand_symptom_terms(it.get("content", "")))
            )
            if exact_or_sub or high_sim or same_short_symptom:
                # 保留信息量更完整的新表述，避免堆砌 3 条“喝冰水”或重复“头疼”
                if len(text) > len(it.get("content", "")) or same_short_symptom:
                    it["content"] = text
                it["hit_count"] = int(it.get("hit_count", 1)) + 1
                it["updated_at"] = _now_iso()
                it["tier"] = resolved_tier
                it["is_symptom"] = symptom_flag
                if tags:
                    it["tags"] = tags
                self._save_edge_items(items)
                return {**self._enrich(it), "action": "reinforced"}

        new_id = max((int(it.get("id", 0)) for it in items), default=0) + 1
        rec = {
            "id": new_id,
            "tier": resolved_tier,
            "kind": kind,
            "content": text,
            "tags": tags,
            "source": source,
            "hit_count": 1,
            "is_symptom": symptom_flag,
            "followup_count": 0,
            "last_followup_at": "",
            "updated_at": _now_iso(),
        }
        items.append(rec)
        self._save_edge_items(items)
        return {**self._enrich(rec), "action": "created"}

    def delete_edge_memory(self, mem_id: int) -> bool:
        items = self._load_edge_items()
        new_items = [it for it in items if int(it.get("id", -1)) != int(mem_id)]
        if len(new_items) == len(items):
            return False
        self._save_edge_items(new_items)
        return True

    def get_edge_memory(self, mem_id: int) -> dict[str, Any] | None:
        for it in self._load_edge_items():
            if int(it.get("id", -1)) == int(mem_id):
                self._normalize_item(it)
                return self._enrich(it)
        return None

    def mark_followup_asked(self, mem_id: int) -> dict[str, Any] | None:
        items = self._load_edge_items()
        for it in items:
            if int(it.get("id", -1)) == int(mem_id):
                self._normalize_item(it)
                it["followup_count"] = int(it.get("followup_count", 0)) + 1
                it["last_followup_at"] = _now_iso()
                self._save_edge_items(items)
                return self._enrich(it)
        return None

    def list_followup_eligible_symptoms(
        self,
        *,
        min_age_minutes: float = 20.0,
        followup_cooldown_hours: float = 6.0,
        max_followups: int = 3,
    ) -> list[dict[str, Any]]:
        """返回适合主动温柔随访（如“您还头疼吗”）的活跃短期不适记忆。"""
        now = _now_dt()
        out: list[dict[str, Any]] = []
        for it in self.list_edge_memories(tier="short_term"):
            if not it.get("is_symptom"):
                continue
            if int(it.get("followup_count", 0)) >= max_followups:
                continue
            updated = _parse_iso(it.get("updated_at"))
            if updated and (now - updated) < timedelta(minutes=min_age_minutes):
                continue
            last_fu = _parse_iso(it.get("last_followup_at"))
            if last_fu and (now - last_fu) < timedelta(hours=followup_cooldown_hours):
                continue
            out.append(it)
        return out

    def get_recent_asked_symptom(self, within_minutes: float = 45.0) -> dict[str, Any] | None:
        """获取最近刚被小灵主动随访问过的短期症状记忆（用于识别用户简短回复“不疼了/好了”）。"""
        now = _now_dt()
        best: tuple[float, dict[str, Any]] | None = None
        for it in self.list_edge_memories(tier="short_term"):
            if not it.get("is_symptom"):
                continue
            last_fu = _parse_iso(it.get("last_followup_at"))
            if not last_fu:
                continue
            age_min = (now - last_fu).total_seconds() / 60.0
            if 0.0 <= age_min <= within_minutes:
                if best is None or age_min < best[0]:
                    best = (age_min, it)
        return best[1] if best else None

    def resolve_memories(
        self,
        *,
        mem_ids: list[int] | None = None,
        keyword: str = "",
        short_term_only: bool = False,
        fallback_recent_asked: bool = False,
    ) -> list[dict[str, Any]]:
        """按 ID 或症状/关键词删除已恢复/已结束的记忆，返回被删除的条目列表。"""
        items = self._load_edge_items()
        id_set = {int(x) for x in (mem_ids or [])}
        kw = (keyword or "").strip()
        kw_norm = _norm_content(kw)
        kw_syns = _expand_symptom_terms(kw)

        to_delete: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []

        for raw in items:
            self._normalize_item(raw)
            mid = int(raw.get("id", -1))
            hit = False
            if mid in id_set:
                hit = True
            elif kw:
                if short_term_only and raw.get("tier") != "short_term":
                    hit = False
                else:
                    c_raw = str(raw.get("content") or "")
                    c_tags = str(raw.get("tags") or "")
                    c_norm = _norm_content(c_raw + c_tags)
                    c_syns = _expand_symptom_terms(c_raw + c_tags)
                    if (kw_norm and len(kw_norm) >= 2 and kw_norm in c_norm) or bool(kw_syns & c_syns):
                        hit = True
            if hit:
                to_delete.append(self._enrich(raw))
            else:
                kept.append(raw)

        # 若未直接命中关键词，但用户是在简短回复刚问过的短期症状（如“不疼了/早好了”）
        if not to_delete and fallback_recent_asked:
            recent = self.get_recent_asked_symptom(within_minutes=45.0)
            if recent:
                rid = int(recent["id"])
                new_kept = []
                for raw in kept:
                    if int(raw.get("id", -1)) == rid:
                        to_delete.append(self._enrich(raw))
                    else:
                        new_kept.append(raw)
                kept = new_kept

        if to_delete:
            self._save_edge_items(kept)
        return to_delete

    def list_main_db_memories(self, limit: int = 20) -> list[dict[str, Any]]:
        """只读拉取既有 D:\\Lingshu\\server\\lingshu.db 问诊归档的长期记忆（去重展示）。"""
        if not MAIN_LINGSHU_DB.exists():
            return []
        try:
            conn = sqlite3.connect(str(MAIN_LINGSHU_DB))
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, user_id, kind, content, tags, source, hit_count, updated_at "
                "FROM memory_items ORDER BY updated_at DESC LIMIT ?",
                (limit * 3,),
            ).fetchall()
            conn.close()
            out: list[dict[str, Any]] = []
            seen: set[str] = set()
            for r in rows:
                c = (r["content"] or "").strip()
                if not c or c in seen:
                    continue
                seen.add(c)
                out.append(
                    {
                        "id": r["id"],
                        "user_id": r["user_id"],
                        "tier": "long_term",
                        "tier_label": TIER_LABELS["long_term"],
                        "kind": r["kind"],
                        "kind_label": KIND_LABELS.get(r["kind"], r["kind"]),
                        "content": c,
                        "tags": r["tags"] or "",
                        "source": r["source"] or "lingshu_db",
                        "hit_count": r["hit_count"] or 1,
                        "updated_at": r["updated_at"] or "",
                    }
                )
                if len(out) >= limit:
                    break
            return out
        except Exception:
            return []

    def get_xiaozhi_session_memory(self) -> dict[str, Any]:
        """读取小智后端 data/.memory.yaml 自动总结的对话记忆。"""
        if not XIAOZHI_MEMORY_YAML.exists():
            return {}
        try:
            raw = yaml.safe_load(XIAOZHI_MEMORY_YAML.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def clear_xiaozhi_session_memory(self) -> bool:
        if XIAOZHI_MEMORY_YAML.exists():
            XIAOZHI_MEMORY_YAML.write_text("{}\n", encoding="utf-8")
            return True
        return False

    def format_for_context(self, max_items: int = 10) -> str:
        """分层拼接记忆注入上下文：明确区分「长期重要记忆」与「短期动态/待随访记忆（带记录时间）」。"""
        long_items = self.list_edge_memories(tier="long_term")
        short_items = self.list_edge_memories(tier="short_term")
        db_mems = self.list_main_db_memories(limit=4)

        long_lines: list[str] = []
        seen: set[str] = set()
        for it in long_items + db_mems:
            c = it["content"]
            norm = _norm_content(c)
            if norm in seen:
                continue
            seen.add(norm)
            long_lines.append(f"[{it['kind_label']}] {c}")
            if len(long_lines) >= max(4, max_items - 3):
                break

        short_lines: list[str] = []
        for it in short_items[:4]:
            c = it["content"]
            norm = _norm_content(c)
            if norm in seen:
                continue
            seen.add(norm)
            fu_hint = "，已随访待确认" if it.get("last_followup_at") else ""
            short_lines.append(f"[短期·{it['age_label']}{fu_hint}] {c}")

        parts: list[str] = []
        if long_lines:
            parts.append("【长期重要记忆】" + "；".join(long_lines))
        if short_lines:
            parts.append(
                "【短期临时记忆（注意记录时间，切勿把几天前的临时不适说成此刻正在发生；若用户表示已不疼/已好转，请立刻调用删除记忆工具清掉）】"
                + "；".join(short_lines)
            )
        return "\n".join(parts) if parts else "暂无专属健康记忆"


memory_bridge = UnifiedMemoryBridge()
