"""开源对话轮次语义/声学判停器：基于 GitHub `pipecat-ai/smart-turn` v3.2 (Whisper Tiny + ONNX)。

纯 NumPy + ONNXRuntime CPU 推理（零 PyTorch/Transformers 依赖），在静音尾端判断说话人是否真的讲完，
防止老人说话缓慢、句中停顿思考时被误打断抢话。
"""

from __future__ import annotations

import math
import threading
import time
from pathlib import Path
from typing import Tuple

import numpy as np

SAMPLE_RATE = 16000
MAX_SECONDS = 8
MAX_SAMPLES = SAMPLE_RATE * MAX_SECONDS  # 128000 samples -> 800 mel frames @ hop 160
N_FFT = 400
HOP_LENGTH = 160
N_MELS = 80
DEFAULT_MODEL_PATH = (
    Path(__file__).resolve().parents[2] / "models" / "smart_turn" / "smart-turn-v3.2-cpu.onnx"
)


def _hertz_to_mel_slaney(freq: np.ndarray | float) -> np.ndarray | float:
    min_log_hertz = 1000.0
    min_log_mel = 15.0
    logstep = 27.0 / math.log(6.4)
    if isinstance(freq, (int, float)):
        return (min_log_mel + math.log(freq / min_log_hertz) * logstep) if freq >= min_log_hertz else (3.0 * freq / 200.0)
    mels = 3.0 * freq / 200.0
    mask = freq >= min_log_hertz
    mels = np.where(mask, min_log_mel + np.log(np.maximum(freq, 1e-12) / min_log_hertz) * logstep, mels)
    return mels


def _mel_to_hertz_slaney(mels: np.ndarray) -> np.ndarray:
    min_log_hertz = 1000.0
    min_log_mel = 15.0
    logstep = math.log(6.4) / 27.0
    freqs = 200.0 * mels / 3.0
    mask = mels >= min_log_mel
    return np.where(mask, min_log_hertz * np.exp(logstep * (mels - min_log_mel)), freqs)


def _build_whisper_mel_filters() -> np.ndarray:
    """精确复刻 WhisperFeatureExtractor 的 Slaney 等面积 Mel 滤波器组 (n_fft=400, n_mels=80)。"""
    n_freqs = N_FFT // 2 + 1  # 201
    fft_freqs = np.linspace(0.0, SAMPLE_RATE / 2.0, n_freqs, dtype=np.float64)
    mel_min = _hertz_to_mel_slaney(0.0)
    mel_max = _hertz_to_mel_slaney(8000.0)
    mel_pts = np.linspace(mel_min, mel_max, N_MELS + 2, dtype=np.float64)
    filter_freqs = _mel_to_hertz_slaney(mel_pts)
    filter_diff = np.diff(filter_freqs)

    slopes = np.expand_dims(filter_freqs, 0) - np.expand_dims(fft_freqs, 1)
    down_slopes = -slopes[:, :-2] / filter_diff[:-1]
    up_slopes = slopes[:, 2:] / filter_diff[1:]
    mel_filters = np.maximum(0.0, np.minimum(down_slopes, up_slopes))
    enorm = 2.0 / (filter_freqs[2 : N_MELS + 2] - filter_freqs[:N_MELS])
    mel_filters *= np.expand_dims(enorm, 0)
    return mel_filters.T.astype(np.float32)  # shape (80, 201)


_HANN_WINDOW = np.hanning(N_FFT + 1)[:-1].astype(np.float32)  # periodic Hann(400)
_MEL_FILTERS = _build_whisper_mel_filters()


def _extract_whisper_log_mel(pcm_int16_bytes: bytes) -> np.ndarray:
    """将最近 8 秒 16kHz mono int16 PCM 转为 Whisper Log-Mel 张量 (1, 80, 800) float32。"""
    usable = len(pcm_int16_bytes) - (len(pcm_int16_bytes) % 2)
    if usable <= 0:
        audio = np.zeros(MAX_SAMPLES, dtype=np.float32)
    else:
        wav = np.frombuffer(pcm_int16_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
        if len(wav) >= MAX_SAMPLES:
            audio = wav[-MAX_SAMPLES:]
        else:
            audio = np.zeros(MAX_SAMPLES, dtype=np.float32)
            audio[-len(wav) :] = wav

    pad = N_FFT // 2
    padded = np.pad(audio, (pad, pad), mode="reflect")
    # 128000 samples -> 801 centered frames; slice :-1 => exact 800 frames
    n_frames = 1 + (len(padded) - N_FFT) // HOP_LENGTH
    frames = np.lib.stride_tricks.sliding_window_view(padded, N_FFT)[::HOP_LENGTH][:n_frames]
    windowed = frames * _HANN_WINDOW
    magnitudes = np.abs(np.fft.rfft(windowed, axis=-1))[:, : N_FFT // 2 + 1] ** 2
    stft_power = magnitudes[:800].T  # (201, 800)

    mel_spec = _MEL_FILTERS @ stft_power  # (80, 800)
    log_spec = np.log10(np.clip(mel_spec, a_min=1e-10, a_max=None))
    max_val = log_spec.max()
    log_spec = np.maximum(log_spec, max_val - 8.0)
    log_spec = (log_spec + 4.0) / 4.0
    return np.expand_dims(log_spec.astype(np.float32), axis=0)


class SmartTurnDetector:
    """pipecat-ai/smart-turn v3.2 本地 CPU ONNX 推理封装。"""

    def __init__(self, model_path: Path | str = DEFAULT_MODEL_PATH) -> None:
        self.model_path = Path(model_path)
        self.ready = False
        self._session = None
        self._input_name = "input_features"
        if not self.model_path.exists():
            return
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            opts.inter_op_num_threads = 1
            self._session = ort.InferenceSession(
                str(self.model_path),
                providers=["CPUExecutionProvider"],
                sess_options=opts,
            )
            inputs = self._session.get_inputs()
            if inputs:
                self._input_name = inputs[0].name
            self.ready = True
        except Exception:
            self._session = None
            self.ready = False

    def predict(
        self, pcm_int16_bytes: bytes, trailing_silence_ms: int = 0
    ) -> Tuple[float, int]:
        """返回 (turn_completed_probability, inference_latency_ms)。

        参照 Pipecat LocalSmartTurnAnalyzerV3：若尾部静音超过 220ms，裁剪多余静音至 ~200ms，
        让 Whisper Tiny 编码器聚焦在说话末尾语调上，避免长静音拉偏完成概率。
        """
        if not self.ready or self._session is None:
            return 1.0, 0
        t0 = time.monotonic()
        audio_bytes = pcm_int16_bytes
        if trailing_silence_ms > 220 and audio_bytes:
            excess_ms = trailing_silence_ms - 200
            trim_bytes = int(excess_ms * (SAMPLE_RATE * 2) / 1000)
            trim_bytes -= trim_bytes % 2
            if trim_bytes > 0 and len(audio_bytes) - trim_bytes >= SAMPLE_RATE // 2 * 2:
                audio_bytes = audio_bytes[:-trim_bytes]
        feats = _extract_whisper_log_mel(audio_bytes)
        out = self._session.run(None, {self._input_name: feats})[0]
        raw_val = float(np.asarray(out).reshape(-1)[0])
        if raw_val < 0.0 or raw_val > 1.0:
            prob = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, raw_val))))
        else:
            prob = raw_val
        ms = int((time.monotonic() - t0) * 1000)
        return prob, ms


_LOCK = threading.Lock()
_SINGLETON: SmartTurnDetector | None = None


def get_smart_turn_detector() -> SmartTurnDetector:
    global _SINGLETON
    if _SINGLETON is None:
        with _LOCK:
            if _SINGLETON is None:
                _SINGLETON = SmartTurnDetector()
    return _SINGLETON
