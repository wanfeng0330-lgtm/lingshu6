import os
import uuid
import edge_tts
from datetime import datetime
from core.providers.tts.base import TTSProviderBase


class TTSProvider(TTSProviderBase):
    TTS_PARAM_CONFIG = [
        ("ttsVolume", "volume", 0, 100, 50, int),
        ("ttsRate", "speech_rate", -100, 100, 0, int),
        ("ttsPitch", "pitch_rate", -100, 100, 0, int),
    ]

    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        if config.get("private_voice"):
            self.voice = config.get("private_voice")
        else:
            self.voice = config.get("voice")
        self.audio_file_type = config.get("format", "mp3")

        volume = config.get("volume", "50")
        self.volume = int(volume) if volume else 50

        speech_rate = config.get("rate", "0")
        self.speech_rate = int(speech_rate) if speech_rate else 0

        pitch_rate = config.get("pitch", "0")
        self.pitch_rate = int(pitch_rate) if pitch_rate else 0

        # 应用百分比调整
        self._apply_percentage_params(config)

        self.edge_rate = f"{self.speech_rate:+}%"
        self.edge_volume = f"{self.volume:+}%"
        self.edge_pitch = f"{self.pitch_rate:+}Hz"

    def generate_filename(self, extension=".mp3"):
        return os.path.join(
            self.output_file,
            f"tts-{datetime.now().date()}@{uuid.uuid4().hex}{extension}",
        )

    @staticmethod
    def _detect_windows_proxy() -> str | None:
        if os.name != "nt":
            return None
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as k:
                enabled, _ = winreg.QueryValueEx(k, "ProxyEnable")
                server, _ = winreg.QueryValueEx(k, "ProxyServer")
                if enabled and server:
                    # Handle "http=127.0.0.1:7897;https=..." or "127.0.0.1:7897"
                    srv = str(server).strip()
                    if "=" in srv:
                        for part in srv.split(";"):
                            if part.lower().startswith("https=") or part.lower().startswith("http="):
                                srv = part.split("=", 1)[1].strip()
                                break
                    return srv if srv.startswith(("http://", "https://")) else f"http://{srv}"
        except Exception:
            pass
        return None

    async def _stream_once(self, text: str, output_file, proxy: str | None):
        communicate = edge_tts.Communicate(
            text,
            voice=self.voice,
            rate=self.edge_rate,
            volume=self.edge_volume,
            pitch=self.edge_pitch,
            proxy=proxy,
        )
        if output_file:
            os.makedirs(os.path.dirname(output_file), exist_ok=True)
            with open(output_file, "wb"):
                pass
            with open(output_file, "ab") as f:
                async for chunk in communicate.stream():
                    if chunk["type"] == "audio":
                        f.write(chunk["data"])
            return None
        audio_bytes = b""
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio_bytes += chunk["data"]
        return audio_bytes

    async def text_to_speak(self, text, output_file):
        proxy = self._detect_windows_proxy()
        try:
            return await self._stream_once(text, output_file, proxy)
        except Exception as e:
            if proxy:
                try:
                    return await self._stream_once(text, output_file, None)
                except Exception as e2:
                    raise Exception(f"Edge TTS请求失败: {e2}")
            raise Exception(f"Edge TTS请求失败: {e}")
