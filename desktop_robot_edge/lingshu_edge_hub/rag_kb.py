"""灵枢智护 · 本地中医康养知识库 RAG 引擎（零 Docker，纯本地中文 BM25 毫秒检索）。

特性：
- 自动扫描 D:\Lingshu\desktop_robot_edge\knowledge_base\ 下的所有 .md / .txt 文档；
- 按 Markdown 标题（# / ## / ###）智能分块，保留文档名与章节路径；
- 中文字符 2-gram + 词段混合 BM25 + 标题加权检索，对中医穴位/体质/慢病禁忌召回极准（<20ms）；
- 支持网页控制台在线新增、编辑、删除文档并热重建索引（无需重启服务）。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KB_DIR = Path(__file__).resolve().parent.parent / "knowledge_base"
KB_DIR.mkdir(parents=True, exist_ok=True)


def _tokenize_zh(text: str) -> list[str]:
    """轻量高效中文 + 英文/数字混合分词（单字 + 双字 bigram + 英文词）。"""
    text = text.lower()
    tokens: list[str] = []
    # 英文/数字词
    tokens.extend(re.findall(r"[a-z0-9]+(?:\.[0-9]+)?", text))
    # 连续中文片段 -> 2-gram + 3-gram + 关键单字
    for seg in re.findall(r"[\u4e00-\u9fff]+", text):
        n = len(seg)
        if n == 1:
            tokens.append(seg)
        else:
            for i in range(n - 1):
                tokens.append(seg[i : i + 2])
            if n >= 3:
                for i in range(n - 2):
                    tokens.append(seg[i : i + 3])
    return tokens


@dataclass
class KBChunk:
    doc_name: str
    section: str
    text: str
    title_tokens: set[str]
    term_freq: dict[str, int]
    length: int


class LocalTCMKnowledgeBase:
    def __init__(self, kb_dir: Path = KB_DIR) -> None:
        self.kb_dir = kb_dir
        self.kb_dir.mkdir(parents=True, exist_ok=True)
        self.chunks: list[KBChunk] = []
        self.df: dict[str, int] = {}
        self.avgdl: float = 1.0
        self.doc_stats: list[dict[str, Any]] = []
        self.rebuild_index()

    def _chunk_markdown(self, doc_name: str, content: str) -> list[tuple[str, str]]:
        sections: list[tuple[str, str]] = []
        h1, h2, h3 = "", "", ""
        buf: list[str] = []

        def flush() -> None:
            body = "\n".join(buf).strip()
            if len(body) < 12:
                return
            sec = " / ".join(x for x in (h1, h2, h3) if x) or doc_name
            # 超长段落按 480 字切分，保留标题上下文
            if len(body) <= 520:
                sections.append((sec, body))
            else:
                step = 420
                for start in range(0, len(body), step):
                    part = body[start : start + 500].strip()
                    if len(part) >= 20:
                        sections.append((sec, part))

        for line in content.splitlines():
            s = line.strip()
            if s.startswith("### "):
                flush()
                buf = []
                h3 = s[4:].strip()
            elif s.startswith("## "):
                flush()
                buf = []
                h2 = s[3:].strip()
                h3 = ""
            elif s.startswith("# "):
                flush()
                buf = []
                h1 = s[2:].strip()
                h2 = ""
                h3 = ""
            else:
                buf.append(line)
        flush()
        return sections

    def rebuild_index(self) -> dict[str, Any]:
        chunks: list[KBChunk] = []
        df: dict[str, int] = {}
        doc_stats: list[dict[str, Any]] = []

        files = sorted(
            [p for p in self.kb_dir.iterdir() if p.is_file() and p.suffix.lower() in (".md", ".txt")],
            key=lambda p: p.name,
        )
        for fp in files:
            try:
                content = fp.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            sec_pairs = self._chunk_markdown(fp.name, content)
            doc_stats.append(
                {
                    "name": fp.name,
                    "size_bytes": fp.stat().st_size,
                    "chunks": len(sec_pairs),
                    "preview": content[:140].replace("\n", " "),
                }
            )
            for sec, body in sec_pairs:
                full = f"{sec}\n{body}"
                toks = _tokenize_zh(full)
                if not toks:
                    continue
                tf: dict[str, int] = {}
                for t in toks:
                    tf[t] = tf.get(t, 0) + 1
                for t in tf:
                    df[t] = df.get(t, 0) + 1
                chunks.append(
                    KBChunk(
                        doc_name=fp.name,
                        section=sec,
                        text=body,
                        title_tokens=set(_tokenize_zh(sec)),
                        term_freq=tf,
                        length=len(toks),
                    )
                )

        self.chunks = chunks
        self.df = df
        self.avgdl = (sum(c.length for c in chunks) / len(chunks)) if chunks else 1.0
        self.doc_stats = doc_stats
        return {"docs": len(doc_stats), "chunks": len(chunks)}

    def search(self, query: str, top_k: int = 4) -> list[dict[str, Any]]:
        q_tokens = _tokenize_zh(query)
        if not q_tokens or not self.chunks:
            return []

        N = len(self.chunks)
        k1 = 1.5
        b = 0.75
        q_unique = set(q_tokens)
        scored: list[tuple[float, KBChunk]] = []

        for ch in self.chunks:
            score = 0.0
            for t in q_tokens:
                tf = ch.term_freq.get(t, 0)
                if tf == 0:
                    continue
                n_qi = self.df.get(t, 0)
                idf = math.log((N - n_qi + 0.5) / (n_qi + 0.5) + 1.0)
                denom = tf + k1 * (1.0 - b + b * ch.length / self.avgdl)
                score += idf * (tf * (k1 + 1.0)) / denom

            if score <= 0:
                continue
            # 标题命中额外加权（对“足三里”“阳虚质”“高血压”等精准查询极有效）
            title_hits = len(q_unique & ch.title_tokens)
            if title_hits > 0:
                score *= 1.0 + 0.35 * min(title_hits, 4)
            scored.append((score, ch))

        scored.sort(key=lambda x: x[0], reverse=True)
        results: list[dict[str, Any]] = []
        seen_texts: set[str] = set()
        for sc, ch in scored:
            sig = ch.text[:60]
            if sig in seen_texts:
                continue
            seen_texts.add(sig)
            results.append(
                {
                    "score": round(sc, 3),
                    "doc_name": ch.doc_name,
                    "section": ch.section,
                    "content": ch.text,
                }
            )
            if len(results) >= top_k:
                break
        return results

    def list_docs(self) -> list[dict[str, Any]]:
        return self.doc_stats

    def _safe_path(self, name: str) -> Path:
        clean = Path(name).name
        if not clean.lower().endswith((".md", ".txt")):
            clean += ".md"
        return self.kb_dir / clean

    def read_doc(self, name: str) -> str | None:
        p = self._safe_path(name)
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8", errors="ignore")

    def save_doc(self, name: str, content: str) -> dict[str, Any]:
        p = self._safe_path(name)
        p.write_text(content, encoding="utf-8")
        stats = self.rebuild_index()
        return {"name": p.name, "size_bytes": p.stat().st_size, **stats}

    def delete_doc(self, name: str) -> bool:
        p = self._safe_path(name)
        if not p.is_file():
            return False
        p.unlink()
        self.rebuild_index()
        return True


knowledge_base = LocalTCMKnowledgeBase()
