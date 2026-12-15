"""Generic LX Music custom source bridge + multi-platform online search.

Allows Xiaoling to stream music directly over HTTP (zero disk downloads) using
any user-provided standard LX Music custom source script (`globalThis.lx` API),
while leaving the local `music/` directory as an automatic seamless fallback.
"""

from __future__ import annotations

import atexit
import concurrent.futures
import difflib
import html
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from config.logger import setup_logging

TAG = __name__
logger = setup_logging()

HOST_SCRIPT_PATH = Path(__file__).resolve().with_name("lx_source_host.mjs")

_NOISE_TAGS = (
    "伴奏",
    "铃声",
    "dj",
    "翻唱",
    "片段",
    "试听",
    "合集",
    "串烧",
    "直播",
    "高潮版",
    "治愈版",
    "remix",
    "cover",
    "live",
    "karaoke",
    "ktv",
    "纯音乐",
    "钢琴版",
    "吉他版",
    "慢摇",
    "电音",
    "变速",
    "女声版",
    "男声版",
    "童声",
    "版)",
    "（翻",
)

# 经典/舒缓/老少皆宜兜底随机曲单（当在线热榜接口不可达时使用）
_CURATED_RANDOM_QUERIES = [
    "周杰伦 稻香",
    "周杰伦 青花瓷",
    "周杰伦 七里香",
    "周杰伦 晴天",
    "林俊杰 江南",
    "林俊杰 修炼爱情",
    "陈奕迅 十年",
    "陈奕迅 富士山下",
    "邓丽君 甜蜜蜜",
    "邓丽君 月亮代表我的心",
    "邓丽君 但愿人长久",
    "张学友 吻别",
    "王菲 红豆",
    "毛不易 消愁",
    "毛不易 像我这样的人",
    "李健 贝加尔湖畔",
    "李健 风吹麦浪",
    "许巍 蓝莲花",
    "许巍 曾经的你",
    "朴树 平凡之路",
    "赵雷 成都",
    "张国荣 风继续吹",
    "Beyond 海阔天空",
    "蔡琴 渡口",
    "费玉清 一剪梅",
    "周深 大鱼",
    "薛之谦 演员",
    "任贤齐 心太软",
    "五月天 突然好想你",
    "梁静茹 勇气",
]

_RECENT_ONLINE_TRACKS: deque[str] = deque(maxlen=20)
_TOPLIST_CACHE: dict[str, Any] = {"ts": 0.0, "tracks": []}
_TOPLIST_LOCK = threading.Lock()


@dataclass
class TrackCandidate:
    source: str
    name: str
    singer: str
    songmid: str
    album_name: str = ""
    interval: int = 0
    extra: dict[str, Any] | None = None
    score: float = 0.0

    def key(self) -> str:
        return f"{_norm_text(self.name)}|{_norm_text(self.singer)}"

    def to_music_info(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "source": self.source,
            "name": self.name,
            "singer": self.singer,
            "songmid": self.songmid,
            "id": self.songmid,
            "albumName": self.album_name,
            "interval": self.interval,
        }
        if self.extra:
            info.update(self.extra)
        return info


@dataclass
class OnlineTrack:
    title: str
    singer: str
    source: str
    quality: str
    url: str
    duration_sec: int = 0
    size_bytes: int | None = None

    @property
    def display_name(self) -> str:
        if self.singer:
            return f"{self.title} - {self.singer}"
        return self.title


def _norm_text(text: str) -> str:
    s = html.unescape(str(text or "")).strip().lower()
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"[\s《》「」【】\(\)（）\[\]\"'.,，。！？!?·\-_+/:：、]", "", s)
    return s


def _clean_display(text: str) -> str:
    s = html.unescape(str(text or "")).strip()
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s+", " ", s)
    return s


def find_node_executable(explicit_path: str = "") -> str | None:
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path
    found = shutil.which("node")
    if found:
        return found
    if os.name == "nt":
        candidates = [
            r"C:\Program Files\nodejs\node.exe",
            r"C:\Program Files (x86)\nodejs\node.exe",
            os.path.expandvars(r"%USERPROFILE%\scoop\shims\node.exe"),
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\nodejs\node.exe"),
        ]
        for path in candidates:
            if path and os.path.isfile(path):
                return path
    return None


class LxSourceWorker:
    """Thread-safe resident Node.js sandbox worker hosting one LX custom source JS file."""

    def __init__(self, script_path: str, node_path: str = ""):
        self.script_path = os.path.abspath(script_path)
        self.node_path = node_path
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._mtime: float = 0.0
        self._req_id: int = 0
        self.sources: dict[str, dict[str, Any]] = {}
        self.meta: dict[str, Any] = {}
        self._last_error: str = ""
        self._last_start_fail_ts: float = 0.0

    def _is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def close(self) -> None:
        with self._lock:
            self._terminate_locked()

    def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.write('{"id":0,"cmd":"shutdown"}\n')
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.5)
            except Exception:
                pass

    def _ensure_started_locked(self) -> bool:
        if not os.path.isfile(self.script_path):
            self._last_error = f"音源脚本不存在: {self.script_path}"
            return False
        if not HOST_SCRIPT_PATH.is_file():
            self._last_error = f"缺少宿主脚本: {HOST_SCRIPT_PATH}"
            return False

        cur_mtime = os.path.getmtime(self.script_path)
        if self._is_alive() and abs(cur_mtime - self._mtime) < 0.01:
            return True

        # 避免短时间内连续失败造成阻塞风暴（失败冷却 8 秒）
        if not self._is_alive() and self._last_start_fail_ts and (time.monotonic() - self._last_start_fail_ts) < 8.0:
            return False

        self._terminate_locked()
        node_exe = find_node_executable(self.node_path)
        if not node_exe:
            self._last_error = "未找到 Node.js 可执行文件"
            self._last_start_fail_ts = time.monotonic()
            logger.bind(tag=TAG).warning(f"[LX-Music] {self._last_error}")
            return False

        kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        t0 = time.perf_counter()
        try:
            proc = subprocess.Popen(
                [node_exe, str(HOST_SCRIPT_PATH), self.script_path],
                **kwargs,
            )
        except Exception as exc:
            self._last_error = f"启动 Node 宿主失败: {exc}"
            self._last_start_fail_ts = time.monotonic()
            logger.bind(tag=TAG).error(f"[LX-Music] {self._last_error}")
            return False

        # 等待 ready JSON 行（最多 16 秒）
        ready_line = _readline_with_timeout(proc.stdout, timeout=16.0)
        if not ready_line:
            self._last_error = "LX 音源初始化超时或无响应"
            self._last_start_fail_ts = time.monotonic()
            self._proc = proc
            self._terminate_locked()
            logger.bind(tag=TAG).warning(f"[LX-Music] {self._last_error}")
            return False

        try:
            msg = json.loads(ready_line)
        except Exception as exc:
            self._last_error = f"LX 音源初始化响应非法: {exc}"
            self._last_start_fail_ts = time.monotonic()
            self._proc = proc
            self._terminate_locked()
            return False

        if msg.get("type") != "ready":
            self._last_error = str(msg.get("error") or "LX 音源初始化失败")
            self._last_start_fail_ts = time.monotonic()
            self._proc = proc
            self._terminate_locked()
            logger.bind(tag=TAG).warning(f"[LX-Music] 初始化失败: {self._last_error}")
            return False

        self._proc = proc
        self._mtime = cur_mtime
        self.sources = msg.get("sources") or {}
        self.meta = msg.get("meta") or {}
        self._last_error = ""
        self._last_start_fail_ts = 0.0
        # 后台排空 stderr 避免管道塞满阻塞
        threading.Thread(target=_drain_stream, args=(proc.stderr,), daemon=True).start()
        logger.bind(tag=TAG).info(
            f"[LX-Music] 在线音源已就绪 ({(time.perf_counter() - t0) * 1000:.0f}ms): "
            f"name={self.meta.get('name') or Path(self.script_path).name} "
            f"sources={list(self.sources.keys())}"
        )
        return True

    def ensure_ready(self) -> bool:
        with self._lock:
            return self._ensure_started_locked()

    def get_supported_sources(self) -> list[str]:
        with self._lock:
            if not self._ensure_started_locked():
                return []
            return list(self.sources.keys())

    def get_supported_qualities(self, source: str) -> list[str]:
        with self._lock:
            info = self.sources.get(source) or {}
            return list(info.get("qualitys") or ["128k", "320k"])

    def resolve_music_url(
        self,
        source: str,
        music_info: dict[str, Any],
        quality: str = "128k",
        timeout_sec: float = 7.0,
    ) -> tuple[str | None, str]:
        with self._lock:
            if not self._ensure_started_locked():
                return None, self._last_error or "worker_not_ready"
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            self._req_id += 1
            req_id = self._req_id
            payload = {
                "id": req_id,
                "source": source,
                "action": "musicUrl",
                "type": quality,
                "musicInfo": music_info,
                "timeoutMs": int(timeout_sec * 1000),
            }
            try:
                self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                self._proc.stdin.flush()
            except Exception as exc:
                self._terminate_locked()
                return None, f"write_failed: {exc}"

            deadline = time.monotonic() + timeout_sec + 1.5
            while time.monotonic() < deadline:
                remain = max(0.2, deadline - time.monotonic())
                line = _readline_with_timeout(self._proc.stdout, timeout=remain)
                if not line:
                    self._terminate_locked()
                    return None, "worker_timeout_or_eof"
                try:
                    resp = json.loads(line)
                except Exception:
                    continue
                if resp.get("id") != req_id:
                    continue
                if resp.get("ok") and resp.get("url"):
                    return str(resp["url"]).strip(), ""
                return None, str(resp.get("error") or "resolve_failed")
            self._terminate_locked()
            return None, "resolve_deadline_exceeded"


def _readline_with_timeout(stream, timeout: float) -> str | None:
    result: list[str | None] = [None]

    def _reader():
        try:
            result[0] = stream.readline()
        except Exception:
            result[0] = None

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        return None
    return result[0]


def _drain_stream(stream) -> None:
    if stream is None:
        return
    try:
        for _ in stream:
            pass
    except Exception:
        pass


_WORKERS_LOCK = threading.Lock()
_WORKERS: dict[str, LxSourceWorker] = {}


def get_lx_worker(script_path: str, node_path: str = "") -> LxSourceWorker | None:
    path = (script_path or "").strip()
    if not path:
        return None
    abs_path = os.path.abspath(path)
    if not os.path.isfile(abs_path):
        return None
    with _WORKERS_LOCK:
        worker = _WORKERS.get(abs_path)
        if worker is None:
            worker = LxSourceWorker(abs_path, node_path=node_path)
            _WORKERS[abs_path] = worker
        return worker


def prewarm_lx_worker(script_path: str, node_path: str = "") -> None:
    """Non-blocking background warmup so the first voice music command has zero cold-start lag."""
    worker = get_lx_worker(script_path, node_path=node_path)
    if worker is None:
        return
    threading.Thread(target=worker.ensure_ready, daemon=True, name="lx-music-warmup").start()


def _shutdown_all_workers() -> None:
    with _WORKERS_LOCK:
        for w in list(_WORKERS.values()):
            try:
                w.close()
            except Exception:
                pass
        _WORKERS.clear()


atexit.register(_shutdown_all_workers)


# ---------------------------------------------------------------------------
# Multi-platform open public metadata search (Kuwo / Kugou / NetEase)
# ---------------------------------------------------------------------------
def _parse_kuwo_json(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except Exception:
        pass
    # Kuwo r.s 常见返回使用单引号包裹 key/value，先安全替换结构单引号再解析
    fixed = re.sub(r"(?<=[\{\[,:])\s*'", '"', text)
    fixed = re.sub(r"'\s*(?=[\}\],:])", '"', fixed)
    try:
        return json.loads(fixed)
    except Exception:
        try:
            return json.loads(text.replace("'", '"'))
        except Exception:
            return {}


def _search_kuwo(query: str, limit: int = 8, timeout: float = 4.5) -> list[TrackCandidate]:
    url = "https://search.kuwo.cn/r.s"
    params = {
        "client": "kt",
        "all": query,
        "pn": "0",
        "rn": str(limit),
        "uid": "794762570",
        "ver": "kwplayer_ar_9.2.2.1",
        "vipver": "1",
        "show_copyright_off": "1",
        "newver": "1",
        "ft": "music",
        "cluster": "0",
        "strategy": "2012",
        "encoding": "utf8",
        "rformat": "json",
        "vermerge": "1",
        "mobi": "1",
        "issubtitle": "1",
    }
    with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=True) as client:
        r = client.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        data = _parse_kuwo_json(r.text)
    out: list[TrackCandidate] = []
    for item in data.get("abslist") or []:
        rid = str(item.get("MUSICRID") or "").replace("MUSIC_", "").strip()
        name = _clean_display(item.get("SONGNAME") or item.get("NAME") or "")
        singer = _clean_display(item.get("ARTIST") or "").replace("&", "、")
        if not rid or not name:
            continue
        try:
            dur = int(float(item.get("DURATION") or 0))
        except Exception:
            dur = 0
        out.append(
            TrackCandidate(
                source="kw",
                name=name,
                singer=singer,
                songmid=rid,
                album_name=_clean_display(item.get("ALBUM") or ""),
                interval=dur,
            )
        )
    return out


def _search_kugou(query: str, limit: int = 8, timeout: float = 4.5) -> list[TrackCandidate]:
    url = "https://songsearch.kugou.com/song_search_v2"
    params = {
        "keyword": query,
        "page": "1",
        "pagesize": str(limit),
        "platform": "WebFilter",
    }
    with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=True) as client:
        r = client.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        data = r.json()
    out: list[TrackCandidate] = []
    for item in ((data.get("data") or {}).get("lists") or []):
        file_hash = str(item.get("FileHash") or "").strip()
        name = _clean_display(item.get("SongName") or "")
        singer = _clean_display(item.get("SingerName") or "")
        if not file_hash or not name:
            continue
        try:
            dur = int(item.get("Duration") or 0)
        except Exception:
            dur = 0
        out.append(
            TrackCandidate(
                source="kg",
                name=name,
                singer=singer,
                songmid=file_hash,
                album_name=_clean_display(item.get("AlbumName") or ""),
                interval=dur,
                extra={
                    "hash": file_hash,
                    "albumId": str(item.get("AlbumID") or ""),
                },
            )
        )
    return out


def _search_netease(query: str, limit: int = 8, timeout: float = 4.5) -> list[TrackCandidate]:
    url = "https://music.163.com/api/search/get/web"
    params = {"s": query, "type": "1", "limit": str(limit), "offset": "0"}
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"}
    with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=True) as client:
        r = client.get(url, params=params, headers=headers)
        r.raise_for_status()
        data = r.json()
    out: list[TrackCandidate] = []
    for item in ((data.get("result") or {}).get("songs") or []):
        sid = str(item.get("id") or "").strip()
        name = _clean_display(item.get("name") or "")
        singer = "、".join(_clean_display(a.get("name") or "") for a in (item.get("artists") or []) if a.get("name"))
        if not sid or not name:
            continue
        try:
            dur = int(round(int(item.get("duration") or 0) / 1000))
        except Exception:
            dur = 0
        out.append(
            TrackCandidate(
                source="wy",
                name=name,
                singer=singer,
                songmid=sid,
                album_name=_clean_display(((item.get("album") or {}).get("name") or "")),
                interval=dur,
            )
        )
    return out


_SEARCHERS = {
    "kw": _search_kuwo,
    "kg": _search_kugou,
    "wy": _search_netease,
}


def _fetch_random_toplist_tracks(timeout: float = 4.0) -> list[TrackCandidate]:
    """Fetch NetEase hot chart (cached 30 min) for rich online random playback."""
    now = time.monotonic()
    with _TOPLIST_LOCK:
        if _TOPLIST_CACHE["tracks"] and (now - _TOPLIST_CACHE["ts"]) < 1800:
            return list(_TOPLIST_CACHE["tracks"])

    tracks: list[TrackCandidate] = []
    try:
        with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=True) as client:
            r = client.get(
                "https://music.163.com/api/playlist/detail",
                params={"id": "3778678"},
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"},
            )
            r.raise_for_status()
            data = r.json()
        for item in ((data.get("result") or {}).get("tracks") or [])[:120]:
            sid = str(item.get("id") or "").strip()
            name = _clean_display(item.get("name") or "")
            singer = "、".join(_clean_display(a.get("name") or "") for a in (item.get("artists") or []) if a.get("name"))
            dur = int(round(int(item.get("duration") or 0) / 1000))
            if not sid or not name or (dur and dur < 75):
                continue
            tracks.append(
                TrackCandidate(
                    source="wy",
                    name=name,
                    singer=singer,
                    songmid=sid,
                    album_name=_clean_display(((item.get("album") or {}).get("name") or "")),
                    interval=dur,
                )
            )
    except Exception as exc:
        logger.bind(tag=TAG).debug(f"[LX-Music] 拉取在线热歌榜失败（将回退经典曲单）: {exc}")

    if tracks:
        with _TOPLIST_LOCK:
            _TOPLIST_CACHE["ts"] = now
            _TOPLIST_CACHE["tracks"] = tracks
    return tracks


def _normalize_search_query(raw_query: str) -> tuple[str, str, str]:
    """Return (search_keyword, artist_hint, title_hint)."""
    q = (raw_query or "").strip()
    q = re.sub(r"^(?:给我|帮我|请)?(?:放|播|播放|点|来|听)?(?:一首|首|个|一下|一曲)?\s*", "", q)
    q = re.sub(r"(?:的歌|的歌曲|歌曲|音乐|曲子|歌)$", "", q).strip()
    q = re.sub(r"[《》「」\"'.,，。！？!?]", " ", q).strip()
    q = re.sub(r"\s+", " ", q)

    artist_hint = ""
    title_hint = ""
    if "的" in q and len(q.split("的")) == 2:
        left, right = [p.strip() for p in q.split("的", 1)]
        if left and right:
            artist_hint, title_hint = left, right
            q = f"{left} {right}"
    elif " " in q:
        parts = [p.strip() for p in q.split(" ") if p.strip()]
        if len(parts) == 2:
            artist_hint, title_hint = parts[0], parts[1]
    return q, artist_hint, title_hint


def _score_candidate(
    cand: TrackCandidate,
    raw_query: str,
    artist_hint: str,
    title_hint: str,
    source_order: list[str],
) -> float:
    q_norm = _norm_text(raw_query)
    name_norm = _norm_text(cand.name)
    singer_norm = _norm_text(cand.singer)
    combined = f"{singer_norm}{name_norm}"
    score = 0.0

    # Source preference tiny tie-breaker (kw -> kg -> wy)
    if cand.source in source_order:
        score += max(0, 6 - source_order.index(cand.source) * 2)

    if artist_hint and title_hint:
        a_norm = _norm_text(artist_hint)
        t_norm = _norm_text(title_hint)
        # Try both (artist, title) and (title, artist) orderings
        if t_norm == name_norm and a_norm in singer_norm:
            score += 120
        elif a_norm == name_norm and t_norm in singer_norm:
            score += 120
        else:
            if t_norm and t_norm in name_norm:
                score += 65
            if a_norm and a_norm in singer_norm:
                score += 45
            if a_norm and a_norm in name_norm and t_norm and t_norm in singer_norm:
                score += 95
    else:
        if q_norm == name_norm:
            score += 110
        elif q_norm == singer_norm:
            score += 85
        elif q_norm and q_norm in name_norm:
            score += 75
        elif q_norm and q_norm in singer_norm:
            score += 65
        elif q_norm and name_norm and name_norm in q_norm:
            score += 50
        else:
            score += difflib.SequenceMatcher(None, q_norm, name_norm).ratio() * 55
            score += difflib.SequenceMatcher(None, q_norm, combined).ratio() * 25

    # Penalize cover / DJ / karaoke / ringtone / remix unless user explicitly requested it
    lower_name = cand.name.lower()
    lower_q = raw_query.lower()
    for tag in _NOISE_TAGS:
        if tag in lower_name and tag not in lower_q:
            score -= 48
            break

    # Penalize very short clips (< 60s) which are often previews or ringtones
    if 0 < cand.interval < 60:
        score -= 45
    elif 90 <= cand.interval <= 480:
        score += 8

    # Slight penalty for recently played tracks to diversify repeated queries
    if cand.key() in _RECENT_ONLINE_TRACKS:
        score -= 18

    return score


def _probe_audio_url(url: str, timeout: float = 3.5) -> tuple[bool, int | None, str]:
    """Quickly verify the resolved URL serves real audio (not HTML/403) and estimate total bytes."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Range": "bytes=0-2047",
    }
    try:
        with httpx.Client(trust_env=False, timeout=timeout, follow_redirects=True) as client:
            r = client.get(url, headers=headers)
            if r.status_code not in (200, 206):
                return False, None, f"http_{r.status_code}"
            ct = (r.headers.get("content-type") or "").lower()
            if any(bad in ct for bad in ("text/html", "application/json", "text/plain", "application/xml")):
                return False, None, f"bad_ct:{ct}"
            sample = r.content[:64]
            if len(sample) < 32:
                return False, None, "empty_body"
            if sample.lstrip().startswith((b"<html", b"<!doctype", b'{"code"', b'{"error"')):
                return False, None, "html_or_json_payload"

            total_size: int | None = None
            cr = r.headers.get("content-range") or ""
            m = re.search(r"/(\d+)\s*$", cr)
            if m:
                total_size = int(m.group(1))
            elif r.status_code == 200 and r.headers.get("content-length"):
                try:
                    total_size = int(r.headers["content-length"])
                except Exception:
                    total_size = None
            return True, total_size, ""
    except Exception as exc:
        return False, None, str(exc)


def _parallel_search(
    query: str,
    sources: list[str],
    limit_per_source: int = 8,
    timeout: float = 3.2,
) -> list[TrackCandidate]:
    active = [s for s in sources if s in _SEARCHERS]
    if not active:
        return []
    results: list[TrackCandidate] = []
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=len(active))
    fut_map = {ex.submit(_SEARCHERS[s], query, limit_per_source, timeout): s for s in active}
    try:
        for fut in concurrent.futures.as_completed(fut_map, timeout=timeout + 0.6):
            src = fut_map[fut]
            try:
                items = fut.result()
                results.extend(items)
            except Exception as exc:
                logger.bind(tag=TAG).debug(f"[LX-Music] 搜索源 {src} 异常: {exc}")
    except concurrent.futures.TimeoutError:
        logger.bind(tag=TAG).debug(f"[LX-Music] 部分搜索源超时，使用已返回候选 ({len(results)} 条)")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return results


def resolve_online_track(
    query: str,
    lx_source_path: str,
    *,
    is_random: bool = False,
    node_path: str = "",
    preferred_sources: list[str] | None = None,
    preferred_qualities: list[str] | None = None,
    max_resolve_attempts: int = 5,
    total_budget_sec: float = 8.5,
) -> OnlineTrack | None:
    """Search and resolve a verified direct-streamable HTTP audio URL via LX custom source.

    Returns OnlineTrack on success, or None if unavailable/offline (caller should fall back
    seamlessly to local music directory).
    """
    worker = get_lx_worker(lx_source_path, node_path=node_path)
    if worker is None:
        return None
    supported = worker.get_supported_sources()
    if not supported:
        return None

    source_order = [s for s in (preferred_sources or ["kw", "kg", "wy"]) if s in supported and s in _SEARCHERS]
    if not source_order:
        source_order = [s for s in ("kw", "kg", "wy") if s in supported]
    if not source_order:
        return None

    qualities_pref = preferred_qualities or ["128k", "320k"]
    deadline = time.monotonic() + total_budget_sec

    candidates: list[TrackCandidate] = []
    if is_random:
        # 50% 走实时热歌榜（若 wy 可用且能拉到），50% 走经典金曲池，避免每次重复同几首
        toplist = _fetch_random_toplist_tracks(timeout=3.5) if "wy" in source_order else []
        if toplist and random.random() < 0.55:
            fresh = [t for t in toplist if t.key() not in _RECENT_ONLINE_TRACKS] or toplist
            random.shuffle(fresh)
            candidates = fresh[:8]
        if not candidates:
            pick_queries = list(_CURATED_RANDOM_QUERIES)
            random.shuffle(pick_queries)
            for rq in pick_queries[:2]:
                hits = _parallel_search(rq, source_order, limit_per_source=4, timeout=4.0)
                if hits:
                    q_clean, a_h, t_h = _normalize_search_query(rq)
                    for h in hits:
                        h.score = _score_candidate(h, q_clean, a_h, t_h, source_order)
                    hits.sort(key=lambda c: c.score, reverse=True)
                    candidates.extend(hits[:4])
                    break
    else:
        search_q, artist_hint, title_hint = _normalize_search_query(query)
        if not search_q:
            return None
        hits = _parallel_search(search_q, source_order, limit_per_source=8, timeout=3.2)
        if not hits:
            logger.bind(tag=TAG).info(f"[LX-Music] 在线未搜到相关曲目: {search_q!r}")
            return None
        for h in hits:
            h.score = _score_candidate(h, search_q, artist_hint, title_hint, source_order)
        hits.sort(key=lambda c: c.score, reverse=True)

        # 若用户只点了歌手名（如“林俊杰”），从该歌手高分曲目中随机挑首未刚放过的
        q_norm = _norm_text(search_q)
        singer_only_pool = [
            h for h in hits
            if q_norm and (q_norm == _norm_text(h.singer) or q_norm in _norm_text(h.singer))
            and q_norm not in _norm_text(h.name)
            and h.score >= 55
        ]
        if not artist_hint and not title_hint and len(singer_only_pool) >= 2 and hits[0].score < 105:
            fresh_pool = [h for h in singer_only_pool if h.key() not in _RECENT_ONLINE_TRACKS] or singer_only_pool
            top_slice = fresh_pool[:8]
            random.shuffle(top_slice)
            candidates = top_slice + [h for h in hits if h not in top_slice][:4]
        else:
            candidates = hits[:10]

    if not candidates:
        return None

    # 逐个候选解析直链并探活（跳过 30s VIP 试听短片，优先完整歌曲）
    backup_short: OnlineTrack | None = None
    attempts = 0
    seen_ids: set[tuple[str, str]] = set()

    for cand in candidates:
        if attempts >= max_resolve_attempts or time.monotonic() >= deadline:
            break
        pair = (cand.source, cand.songmid)
        if pair in seen_ids:
            continue
        seen_ids.add(pair)
        attempts += 1

        avail_q = worker.get_supported_qualities(cand.source)
        q_try = [q for q in qualities_pref if q in avail_q] or avail_q[:1] or ["128k"]

        for qual in q_try:
            remain = deadline - time.monotonic()
            if remain <= 1.0:
                break
            url, err = worker.resolve_music_url(
                cand.source,
                cand.to_music_info(),
                quality=qual,
                timeout_sec=min(5.0, remain),
            )
            if not url:
                logger.bind(tag=TAG).debug(
                    f"[LX-Music] 解析失败 ({cand.source}/{qual}) {cand.name}-{cand.singer}: {err}"
                )
                continue

            ok, total_size, probe_err = _probe_audio_url(url, timeout=min(3.5, max(1.5, deadline - time.monotonic())))
            if not ok:
                logger.bind(tag=TAG).debug(
                    f"[LX-Music] 直链探活失败 ({cand.source}/{qual}) {cand.name}: {probe_err}"
                )
                continue

            track = OnlineTrack(
                title=cand.name,
                singer=cand.singer,
                source=cand.source,
                quality=qual,
                url=url,
                duration_sec=cand.interval,
                size_bytes=total_size,
            )
            # 小于 550KB 且原曲大于 60 秒大概率为 30 秒试听片段，先暂存兜底，继续尝试其他源完整版
            if total_size is not None and total_size < 550_000 and (cand.interval == 0 or cand.interval >= 60):
                if backup_short is None:
                    backup_short = track
                logger.bind(tag=TAG).info(
                    f"[LX-Music] 跳过疑似试听片段 ({cand.source}/{qual}, {total_size // 1024}KB): {track.display_name}"
                )
                break

            _RECENT_ONLINE_TRACKS.append(cand.key())
            size_mb = f"{total_size / (1024 * 1024):.2f}MB" if total_size else "stream"
            logger.bind(tag=TAG).info(
                f"[LX-Music] 在线直链就绪 ({cand.source}/{qual}, {size_mb}): {track.display_name}"
            )
            return track

    if backup_short is not None:
        _RECENT_ONLINE_TRACKS.append(f"{_norm_text(backup_short.title)}|{_norm_text(backup_short.singer)}")
        logger.bind(tag=TAG).info(
            f"[LX-Music] 使用备用在线直链 ({backup_short.source}/{backup_short.quality}): {backup_short.display_name}"
        )
        return backup_short

    return None
