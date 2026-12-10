"""灵枢智护 · 统一长期记忆桥接模块（打通原有 lingshu.db 慢病长期记忆 + 小智 data/.memory.yaml）。

设计原则（与主后端 D:\Lingshu\server\app\routers\memory.py 一脉相承）：
- 透明可控：记忆不是黑盒，可在智控台随时查看、新增、删除；
- 去重强化：相同事实再次提及只增加 hit_count，不堆砌重复条目；
- 自动注入：每次语音对话通过 /api/context 自动把最重要的长期健康记忆注入大模型 Prompt。
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MAIN_LINGSHU_DB = Path(os.getenv("LINGSHU_CORE_DB") or (REPO_ROOT / "server" / "lingshu.db"))
EDGE_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
EDGE_DATA_DIR.mkdir(parents=True, exist_ok=True)
EDGE_MEMORY_FILE = EDGE_DATA_DIR / "elder_memories.json"
XIAOZHI_MEMORY_YAML = Path(os.getenv("XIAOZHI_MEMORY_YAML") or (REPO_ROOT / "xiaozhi-esp32-server" / "data" / ".memory.yaml"))

KIND_LABELS = {
    "allergy": "过敏与禁忌",
    "medication": "用药提醒",
    "constitution": "中医体质",
    "condition": "慢病与症状",
    "preference": "生活习惯偏好",
    "family": "家属与联系人",
    "fact": "健康事实",
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class UnifiedMemoryBridge:
    def __init__(self) -> None:
        self._ensure_edge_store()

    def _ensure_edge_store(self) -> None:
        if not EDGE_MEMORY_FILE.exists():
            seed = [
                {
                    "id": 1,
                    "kind": "constitution",
                    "content": "平时手脚偏凉、怕吹空调，偏阳虚体质，晚间适合温水泡脚与40度温和热敷",
                    "tags": "阳虚,怕冷",
                    "source": "lingshu_profile_sync",
                    "hit_count": 2,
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

    def list_edge_memories(self) -> list[dict[str, Any]]:
        items = self._load_edge_items()
        for it in items:
            it["kind_label"] = KIND_LABELS.get(it.get("kind", "fact"), "健康事实")
        return sorted(items, key=lambda x: (x.get("hit_count", 1), x.get("updated_at", "")), reverse=True)

    def upsert_edge_memory(
        self,
        content: str,
        kind: str = "fact",
        tags: str = "",
        source: str = "voice_note",
    ) -> dict[str, Any]:
        text = content.strip()
        if not text:
            raise ValueError("记忆内容不能为空")
        if kind not in KIND_LABELS:
            kind = "fact"
        items = self._load_edge_items()
        for it in items:
            if it.get("content", "").strip() == text:
                it["hit_count"] = int(it.get("hit_count", 1)) + 1
                it["updated_at"] = _now_iso()
                if tags:
                    it["tags"] = tags
                self._save_edge_items(items)
                return {**it, "kind_label": KIND_LABELS[it["kind"]], "action": "reinforced"}

        new_id = max((int(it.get("id", 0)) for it in items), default=0) + 1
        rec = {
            "id": new_id,
            "kind": kind,
            "content": text,
            "tags": tags,
            "source": source,
            "hit_count": 1,
            "updated_at": _now_iso(),
        }
        items.append(rec)
        self._save_edge_items(items)
        return {**rec, "kind_label": KIND_LABELS[kind], "action": "created"}

    def delete_edge_memory(self, mem_id: int) -> bool:
        items = self._load_edge_items()
        new_items = [it for it in items if int(it.get("id", -1)) != mem_id]
        if len(new_items) == len(items):
            return False
        self._save_edge_items(new_items)
        return True

    def list_main_db_memories(self, limit: int = 20) -> list[dict[str, Any]]:
        """只读拉取既有 D:\Lingshu\server\lingshu.db 问诊归档的长期记忆（去重展示）。"""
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

    def format_for_context(self, max_items: int = 8) -> str:
        """拼接最重要的居家健康记忆，通过 /api/context 自动注入大模型系统提示词。"""
        edge = self.list_edge_memories()
        db_mems = self.list_main_db_memories(limit=4)
        lines: list[str] = []
        seen: set[str] = set()
        for it in edge + db_mems:
            c = it["content"]
            if c in seen:
                continue
            seen.add(c)
            lines.append(f"[{it['kind_label']}] {c}")
            if len(lines) >= max_items:
                break
        return "；".join(lines) if lines else "暂无专属健康记忆"


memory_bridge = UnifiedMemoryBridge()
