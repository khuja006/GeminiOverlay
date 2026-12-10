import array
from dataclasses import dataclass
import io
import logging
import math
import threading
import wave
from typing import Callable, Optional

try:
    import sounddevice as sd
except ImportError:
    sd = None

logger = logging.getLogger("GeminiOverlay")


@dataclass(frozen=True)
class RecordingResult:
    """Ovoz yozish yakuniy natijasi (WAV baytlari, davomiylik va ovoz balandligi)."""

    wav_bytes: Optional[bytes]
    duration_sec: float
    rms: float
    reason: str = ""
    limit_reached: bool = False


class VoiceRecorder:
    """Mikrofondan 16kHz mono PCM WAV yozuvchi, RAM-limit va sukunat filtrli modul."""

    def __init__(
        self,
        sample_rate: int = 16000,
        max_duration_sec: float = 45.0,
        min_duration_sec: float = 0.35,
        min_rms: float = 95.0,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.max_duration_sec = float(max_duration_sec)
        self.min_duration_sec = float(min_duration_sec)
        self.min_rms = float(min_rms)

        self._lock = threading.Lock()
        self._is_recording = False
        self._limit_reached = False
        self._frames: list[bytes] = []
        self._recorded_bytes = 0
        self._max_bytes = int(self.sample_rate * 2 * self.max_duration_sec)
        self._stream = None
        self._on_auto_stop: Optional[Callable[[], None]] = None

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._is_recording

    @staticmethod
    def is_available() -> bool:
        return sd is not None

    def start(self, on_auto_stop: Optional[Callable[[], None]] = None) -> None:
        if sd is None:
            raise RuntimeError(
                "'sounddevice' o'rnatilmagan. Terminalda 'pip install sounddevice' buyrug'ini bering."
            )

        with self._lock:
            if self._is_recording:
                return
            self._frames = []
            self._recorded_bytes = 0
            self._limit_reached = False
            self._on_auto_stop = on_auto_stop
            self._is_recording = True

            def callback(indata, _frames_count, _time_info, status) -> None:
                if status:
                    logger.debug("Mikrofon oqimi holati: %s", status)

                trigger_cb: Optional[Callable[[], None]] = None
                chunk = bytes(indata)

                with self._lock:
                    if not self._is_recording:
                        return
                    remaining = self._max_bytes - self._recorded_bytes
                    if remaining <= 0:
                        self._is_recording = False
                        self._limit_reached = True
                        trigger_cb = self._on_auto_stop
                        self._on_auto_stop = None
                    else:
                        if len(chunk) >= remaining:
                            self._frames.append(chunk[:remaining])
                            self._recorded_bytes += remaining
                            self._is_recording = False
                            self._limit_reached = True
                            trigger_cb = self._on_auto_stop
                            self._on_auto_stop = None
                        else:
                            self._frames.append(chunk)
                            self._recorded_bytes += len(chunk)

                if trigger_cb is not None:
                    threading.Thread(target=trigger_cb, daemon=True).start()

            try:
                stream = sd.RawInputStream(
                    samplerate=self.sample_rate,
                    channels=1,
                    dtype="int16",
                    blocksize=1024,
                    callback=callback,
                )
                stream.start()
                self._stream = stream
            except Exception:
                self._is_recording = False
                self._stream = None
                self._on_auto_stop = None
                raise

    @staticmethod
    def _close_stream_safely(stream) -> None:
        if stream is None:
            return
        try:
            stream.stop()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass

    @staticmethod
    def _compute_rms(raw_pcm: bytes, sample_rate: int = 16000) -> float:
        """Har 0.2s bo'lak bo'yicha eng baland (peak) RMS ni hisoblaydi."""
        usable_len = len(raw_pcm) - (len(raw_pcm) % 2)
        if usable_len < 2:
            return 0.0
        samples = array.array("h")
        samples.frombytes(raw_pcm[:usable_len])
        if not samples:
            return 0.0

        win = max(1, int(sample_rate * 0.2))
        peak_rms = 0.0
        for i in range(0, len(samples), win):
            chunk = samples[i : i + win : 2]
            if not chunk:
                continue
            rms = math.sqrt(sum(s * s for s in chunk) / float(len(chunk)))
            if rms > peak_rms:
                peak_rms = rms
        return peak_rms

    def discard(self) -> None:
        with self._lock:
            self._is_recording = False
            self._limit_reached = False
            self._on_auto_stop = None
            self._frames = []
            self._recorded_bytes = 0
            stream = self._stream
            self._stream = None

        self._close_stream_safely(stream)

    def stop_and_get_result(self) -> RecordingResult:
        with self._lock:
            was_active = self._is_recording or bool(self._frames)
            self._is_recording = False
            self._on_auto_stop = None
            limit_reached = self._limit_reached
            self._limit_reached = False
            frames = self._frames
            self._frames = []
            self._recorded_bytes = 0
            stream = self._stream
            self._stream = None

        self._close_stream_safely(stream)

        if not was_active or not frames:
            return RecordingResult(
                wav_bytes=None,
                duration_sec=0.0,
                rms=0.0,
                reason="Ovoz yozilmadi.",
                limit_reached=limit_reached,
            )

        raw_pcm = b"".join(frames)
        duration_sec = len(raw_pcm) / float(self.sample_rate * 2)
        rms = self._compute_rms(raw_pcm, self.sample_rate)

        if duration_sec < self.min_duration_sec:
            return RecordingResult(
                wav_bytes=None,
                duration_sec=duration_sec,
                rms=rms,
                reason="Yozuv juda qisqa (kamida 0.4 soniya gapiring).",
                limit_reached=limit_reached,
            )

        if rms < self.min_rms:
            return RecordingResult(
                wav_bytes=None,
                duration_sec=duration_sec,
                rms=rms,
                reason="Ovoz eshitilmadi (mikrofon o'chiq yoki juda past).",
                limit_reached=limit_reached,
            )

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.sample_rate)
            wf.writeframes(raw_pcm)

        return RecordingResult(
            wav_bytes=buf.getvalue(),
            duration_sec=duration_sec,
            rms=rms,
            reason="",
            limit_reached=limit_reached,
        )

    def stop_and_get_wav(self) -> Optional[bytes]:
        return self.stop_and_get_result().wav_bytes