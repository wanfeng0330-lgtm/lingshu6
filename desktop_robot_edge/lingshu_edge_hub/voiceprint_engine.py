"""灵枢智护 · 本地离线声纹识别引擎（基于 Alibaba 3D-Speaker CAM++ ONNX + sherpa-onnx）。

功能：
- 100% 离线 CPU 推理（~25ms/次，模型仅 27MB，零 Docker，零声音隐私外传）；
- 兼容 xinnan-tech/xiaozhi-esp32-server 原生声纹协议：
    GET  /voiceprint/health?key=...
    POST /voiceprint/identify  (multipart: file + speaker_ids)
- 支持网页控制台浏览器麦克风 5 秒直录注册 / WAV 上传注册 / 多次录入均值增强 / 删除。
"""

from __future__ import annotations

import io
import json
import logging
import re
import uuid
import wave
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger("lingshu.edge.voiceprint")

MODEL_PATH = Path(__file__).resolve().parent.parent / "models" / "voiceprint" / "3dspeaker_campplus_zh.onnx"
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
STORE_PATH = DATA_DIR / "voiceprints.json"
VOICEPRINT_API_KEY = "lingshu-local-vp-key"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _decode_wav_to_16k_float32(wav_bytes: bytes) -> tuple[np.ndarray, int]:
    """将任意采样率/声道的 16-bit/8-bit/32-bit PCM WAV 转为 16kHz 单声道 float32 波形。"""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if sw == 2:
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif sw == 1:
        arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"不支持的 WAV 位深: {sw * 8} bit")

    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)

    if sr != 16000 and len(arr) > 1:
        target_len = max(1, int(round(len(arr) * 16000 / sr)))
        old_idx = np.linspace(0.0, len(arr) - 1, num=len(arr), dtype=np.float64)
        new_idx = np.linspace(0.0, len(arr) - 1, num=target_len, dtype=np.float64)
        arr = np.interp(new_idx, old_idx, arr).astype(np.float32)
        sr = 16000

    return arr.astype(np.float32), sr


class LocalVoiceprintEngine:
    def __init__(self, model_path: Path = MODEL_PATH) -> None:
        self.model_path = model_path
        self._extractor: Any = None
        self._init_error: str | None = None
        self.speakers: dict[str, dict[str, Any]] = {}
        self._load_store()
        self._init_model()

    def _init_model(self) -> None:
        if not self.model_path.exists():
            self._init_error = f"未找到声纹模型: {self.model_path}"
            logger.warning(self._init_error)
            return
        try:
            import sherpa_onnx

            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(self.model_path),
                num_threads=2,
                debug=False,
                provider="cpu",
            )
            if not cfg.validate():
                raise RuntimeError("SpeakerEmbeddingExtractorConfig 校验失败")
            self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
            self._init_error = None
            logger.info(
                "3D-Speaker 离线声纹模型加载成功 | dim=%d, 已注册说话人=%d",
                self._extractor.dim,
                len(self.speakers),
            )
        except Exception as exc:
            self._init_error = str(exc)
            logger.error("声纹模型初始化失败: %s", exc)

    def _load_store(self) -> None:
        if not STORE_PATH.exists():
            self.speakers = {}
            return
        try:
            data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
            self.speakers = data if isinstance(data, dict) else {}
        except Exception:
            self.speakers = {}

    def _save_store(self) -> None:
        STORE_PATH.write_text(json.dumps(self.speakers, ensure_ascii=False, indent=2), encoding="utf-8")

    @property
    def ready(self) -> bool:
        return self._extractor is not None

    def extract_embedding(self, wav_bytes: bytes, min_sec: float = 0.75) -> tuple[np.ndarray, float]:
        if not self._extractor:
            raise RuntimeError(self._init_error or "声纹模型未初始化")
        samples, sr = _decode_wav_to_16k_float32(wav_bytes)
        dur = len(samples) / float(sr) if sr else 0.0
        if dur < min_sec:
            raise ValueError(f"有效录音时长过短（{dur:.2f}s < {min_sec:.2f}s）")
        # 温和去直流漂移（不破坏 CAM++ 时序特征）
        samples = (samples - float(np.mean(samples))).astype(np.float32)
        stream = self._extractor.create_stream()
        stream.accept_waveform(sample_rate=sr, waveform=samples)
        stream.input_finished()
        if not self._extractor.is_ready(stream):
            raise ValueError("音频特征不足，请靠近麦克风清晰朗读 2~5 秒")
        emb = np.array(self._extractor.compute(stream), dtype=np.float32)
        norm = float(np.linalg.norm(emb))
        if norm > 1e-8:
            emb = emb / norm
        return emb, dur

    def register_speaker(
        self,
        name: str,
        wav_bytes: bytes,
        description: str = "",
        speaker_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("说话人姓名不能为空")
        emb, _dur = self.extract_embedding(wav_bytes, min_sec=0.6)
        sid = (speaker_id or "").strip()
        if not sid:
            # 复用同名说话人或生成安全 ID
            for existing_id, info in self.speakers.items():
                if info.get("name") == clean_name:
                    sid = existing_id
                    break
        if not sid:
            slug = re.sub(r"[^a-zA-Z0-9_-]", "", clean_name)
            sid = slug if len(slug) >= 2 else f"spk_{uuid.uuid4().hex[:6]}"

        if sid in self.speakers:
            old = self.speakers[sid]
            sample_embs = list(old.get("sample_embeddings") or [old["embedding"]])
            sample_embs.append(emb.tolist())
            if len(sample_embs) > 6:
                sample_embs = sample_embs[-6:]
            merged = np.mean(np.array(sample_embs, dtype=np.float32), axis=0)
            norm = float(np.linalg.norm(merged))
            if norm > 1e-8:
                merged = merged / norm
            self.speakers[sid] = {
                "speaker_id": sid,
                "name": clean_name,
                "description": description.strip() or old.get("description", ""),
                "samples_count": len(sample_embs),
                "embedding": merged.tolist(),
                "sample_embeddings": sample_embs,
                "updated_at": _now_iso(),
            }
        else:
            self.speakers[sid] = {
                "speaker_id": sid,
                "name": clean_name,
                "description": description.strip() or f"家庭成员 {clean_name}",
                "samples_count": 1,
                "embedding": emb.tolist(),
                "sample_embeddings": [emb.tolist()],
                "updated_at": _now_iso(),
            }
        self._save_store()
        return self._public_info(self.speakers[sid])

    def _configured_threshold(self) -> float:
        try:
            from .voice_config_manager import get_console_settings

            val = float(get_console_settings().get("voiceprint_threshold", 0.36))
            if 0.05 <= val <= 0.99:
                return val
        except Exception:
            pass
        return 0.36

    def identify(
        self,
        wav_bytes: bytes,
        candidate_ids: list[str] | None = None,
        min_score: float | None = None,
    ) -> dict[str, Any]:
        if not self.speakers:
            return {"speaker_id": "", "speaker_name": "", "score": 0.0, "matched": False, "reason": "no_speakers", "message": "尚未注册任何声纹"}
        try:
            emb, dur = self.extract_embedding(wav_bytes, min_sec=0.75)
        except ValueError as exc:
            logger.info("声纹跳过识别（音频过短/无效）: %s", exc)
            return {"speaker_id": "", "speaker_name": "", "score": 0.0, "matched": False, "reason": "too_short", "message": str(exc)}

        scores: list[dict[str, Any]] = []
        allow_set = {s.strip() for s in candidate_ids if s.strip()} if candidate_ids else None
        use_filter = allow_set is not None and len(allow_set & set(self.speakers.keys())) > 0

        for sid, info in self.speakers.items():
            if use_filter and sid not in allow_set:
                continue
            ref = np.array(info["embedding"], dtype=np.float32)
            centroid_sim = float(np.dot(emb, ref))
            sample_embs = info.get("sample_embeddings")
            if sample_embs and len(sample_embs) >= 2:
                max_sample_sim = max(float(np.dot(emb, np.array(se, dtype=np.float32))) for se in sample_embs)
                score = 0.65 * centroid_sim + 0.35 * max_sample_sim
            else:
                score = centroid_sim
            scores.append({
                "speaker_id": sid,
                "name": info["name"],
                "description": info.get("description", ""),
                "score": round(score, 4),
            })

        if not scores:
            return {"speaker_id": "", "speaker_name": "", "score": 0.0, "matched": False, "reason": "no_candidates"}

        scores.sort(key=lambda x: x["score"], reverse=True)
        top1 = scores[0]
        best_score = float(top1["score"])
        margin = round(best_score - float(scores[1]["score"]), 4) if len(scores) >= 2 else 1.0

        # 1. 相似度阈值护栏（与小智端 similarity_threshold 保持一致，默认 0.36）
        # 2. 多说话人防串人/防陌生人夹心护栏：若前两名分差过小 (<0.045) 且非极高置信度 (<0.72)，判为模糊/未知说话人
        threshold = float(min_score) if min_score is not None else self._configured_threshold()
        matched = True
        reason = "ok"
        if best_score < threshold:
            matched = False
            reason = f"below_threshold<{threshold:.2f}"
        elif len(scores) >= 2 and margin < 0.045 and best_score < 0.72:
            matched = False
            reason = "ambiguous_margin"

        cand_brief = ", ".join(f"{c['name']}:{c['score']:.3f}" for c in scores[:3])
        logger.info(
            "声纹比对 | dur=%.2fs | top1=%s(%.3f) | thr=%.2f | margin=%.3f | matched=%s(%s) | [%s]",
            dur, top1["name"], best_score, threshold, margin, matched, reason, cand_brief,
        )
        return {
            "speaker_id": top1["speaker_id"] if matched else "",
            "speaker_name": top1["name"] if matched else "",
            "description": top1["description"] if matched else "",
            "score": round(max(best_score, 0.0), 4),
            "margin": margin,
            "matched": matched,
            "reason": reason,
            "candidates": [{"speaker_id": c["speaker_id"], "name": c["name"], "score": c["score"]} for c in scores[:5]],
        }

    def list_speakers(self) -> list[dict[str, Any]]:
        return [self._public_info(v) for v in self.speakers.values()]

    def delete_speaker(self, speaker_id: str) -> bool:
        if speaker_id not in self.speakers:
            return False
        del self.speakers[speaker_id]
        self._save_store()
        return True

    def format_xiaozhi_speakers(self) -> list[str]:
        """生成小智 config.yaml 所需的 speakers 列表格式: 'id,name,description'。"""
        out = []
        for sid, info in self.speakers.items():
            desc = (info.get("description") or "家庭成员").replace(",", "，")
            out.append(f"{sid},{info['name']},{desc}")
        return out

    @staticmethod
    def _public_info(info: dict[str, Any]) -> dict[str, Any]:
        return {
            "speaker_id": info["speaker_id"],
            "name": info["name"],
            "description": info.get("description", ""),
            "samples_count": info.get("samples_count", 1),
            "updated_at": info.get("updated_at", ""),
        }


voiceprint_engine = LocalVoiceprintEngine()
