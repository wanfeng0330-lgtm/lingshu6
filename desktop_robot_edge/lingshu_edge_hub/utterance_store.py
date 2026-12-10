"""灵枢智护 · ESP32-S3 历史语音录音库与实时对话流管理（对标 xiaozhi.me 历史语音一键录声纹）。

功能：
- 自动保存用户对 ESP32-S3 说的最近 50 段 16kHz 原始 WAV 语音及识别文本、声纹匹配结果；
- 智控台可直接在线试听原声，确认单人清晰语音后 1 键将该段历史语音注册为某家庭成员声纹；
- 同步维护实时聊天记录流（用户语音/文字 + 灵枢助手回复）。
"""

from __future__ import annotations

import io
import json
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
UTT_DIR = DATA_DIR / "utterances"
UTT_DIR.mkdir(parents=True, exist_ok=True)
UTT_INDEX = DATA_DIR / "utterances_index.json"
CHAT_LOG_FILE = DATA_DIR / "chat_history.json"
MAX_UTTERANCES = 50
MAX_CHAT_ITEMS = 120


def _now_local_str() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _wav_duration_sec(wav_bytes: bytes) -> float:
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            sr = wf.getframerate() or 16000
            return round(wf.getnframes() / sr, 2)
    except Exception:
        return 0.0


class UtteranceAndChatStore:
    def __init__(self) -> None:
        self.utterances: list[dict[str, Any]] = self._load_json(UTT_INDEX, [])
        self.chat_history: list[dict[str, Any]] = self._load_json(CHAT_LOG_FILE, [])

    @staticmethod
    def _load_json(path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, type(default)) else default
        except Exception:
            return default

    def _save_utterances(self) -> None:
        UTT_INDEX.write_text(json.dumps(self.utterances, ensure_ascii=False, indent=2), encoding="utf-8")

    def _save_chat(self) -> None:
        CHAT_LOG_FILE.write_text(json.dumps(self.chat_history, ensure_ascii=False, indent=2), encoding="utf-8")

    def add_utterance(
        self,
        *,
        text: str,
        wav_bytes: bytes | None = None,
        speaker_name: str = "",
        device_id: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        utt_id = f"utt_{datetime.now().strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}"
        has_audio = False
        duration_sec = 0.0
        if wav_bytes and len(wav_bytes) > 44:
            wav_path = UTT_DIR / f"{utt_id}.wav"
            wav_path.write_bytes(wav_bytes)
            has_audio = True
            duration_sec = _wav_duration_sec(wav_bytes)

        rec = {
            "id": utt_id,
            "timestamp": _now_local_str(),
            "device_id": device_id or "esp32-s3",
            "session_id": session_id,
            "text": text.strip(),
            "speaker_name": speaker_name.strip() or "未知说话人",
            "has_audio": has_audio,
            "duration_sec": duration_sec,
            "audio_url": f"/api/utterances/{utt_id}/audio" if has_audio else None,
        }
        if has_audio:
            self.utterances.insert(0, rec)
            # 清理超过上限的旧录音文件
            while len(self.utterances) > MAX_UTTERANCES:
                old = self.utterances.pop()
                old_wav = UTT_DIR / f"{old['id']}.wav"
                if old_wav.exists():
                    try:
                        old_wav.unlink()
                    except Exception:
                        pass
            self._save_utterances()

        # 同步写入实时聊天流
        self.add_chat_message(
            role="user",
            text=rec["text"],
            speaker_name=rec["speaker_name"],
            utterance_id=utt_id if has_audio else None,
            audio_url=rec["audio_url"],
            duration_sec=duration_sec,
        )
        return rec

    def add_chat_message(
        self,
        *,
        role: str,
        text: str,
        speaker_name: str = "",
        utterance_id: str | None = None,
        audio_url: str | None = None,
        duration_sec: float = 0.0,
    ) -> dict[str, Any]:
        clean = (text or "").strip()
        if not clean:
            return {}
        msg = {
            "id": f"msg_{uuid.uuid4().hex[:8]}",
            "timestamp": _now_local_str(),
            "role": role,
            "text": clean,
            "speaker_name": speaker_name or ("灵枢智护" if role == "assistant" else "用户"),
            "utterance_id": utterance_id,
            "audio_url": audio_url,
            "duration_sec": duration_sec,
        }
        self.chat_history.append(msg)
        if len(self.chat_history) > MAX_CHAT_ITEMS:
            self.chat_history = self.chat_history[-MAX_CHAT_ITEMS:]
        self._save_chat()
        return msg

    def get_utterance_wav(self, utt_id: str) -> bytes | None:
        safe = Path(utt_id).name
        p = UTT_DIR / f"{safe}.wav"
        return p.read_bytes() if p.is_file() else None

    def get_utterance(self, utt_id: str) -> dict[str, Any] | None:
        for u in self.utterances:
            if u["id"] == utt_id:
                return u
        return None

    def list_utterances(self, limit: int = 30) -> list[dict[str, Any]]:
        return self.utterances[:limit]

    def list_chat(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.chat_history[-limit:]

    def clear_chat(self) -> None:
        self.chat_history = []
        self._save_chat()


utterance_store = UtteranceAndChatStore()
