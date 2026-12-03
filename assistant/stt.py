"""Распознавание голосовых сообщений локально через faster-whisper.

Модель загружается при первом голосовом сообщении (и скачивается при первом запуске),
поэтому бот стартует быстро и работает без неё, если голос не нужен.
"""

from __future__ import annotations

import asyncio
import io
import logging

from assistant.config import Settings

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000


def decode_audio(data: bytes, sampling_rate: int = SAMPLE_RATE):  # noqa: ANN201
    """OGG/Opus из Telegram (и любой другой формат, который понимает FFmpeg) -> моно float32 с нужной частотой.

    Декодируем сами через PyAV и отдаём модели готовый массив: встроенное декодирование
    faster-whisper 1.2 несовместимо с новыми версиями PyAV и падает на любом файле.
    """
    import av
    import numpy as np

    resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=sampling_rate)
    chunks = []
    with av.open(io.BytesIO(data), mode="r") as container:
        for frame in container.decode(audio=0):
            chunks.extend(out.to_ndarray().reshape(-1) for out in resampler.resample(frame))
        chunks.extend(out.to_ndarray().reshape(-1) for out in resampler.resample(None))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


class WhisperSTT:
    def __init__(self, model: str, device: str, compute_type: str, cpu_threads: int = 0) -> None:
        self._model_name = model
        self._device = device
        self._compute_type = compute_type
        self._cpu_threads = cpu_threads
        self._model = None
        # Одна расшифровка за раз: модель занимает процессор или видеокарту целиком.
        self._lock = asyncio.Lock()

    def _create(self, device: str, compute_type: str):  # noqa: ANN202
        from faster_whisper import WhisperModel

        return WhisperModel(self._model_name, device=device, compute_type=compute_type, cpu_threads=self._cpu_threads)

    def _switch_to_cpu(self) -> None:
        """Видеокарта не заработала (обычно нет библиотек CUDA) — дальше распознаём на процессоре."""
        log.exception("Whisper не заработал на %s, переключаюсь на процессор", self._device)
        self._device, self._compute_type = "cpu", "int8"
        self._model = self._create("cpu", "int8")

    def _decode(self, samples) -> str:  # noqa: ANN001
        segments, _info = self._model.transcribe(samples, language="ru", beam_size=5, vad_filter=True)
        # Сама расшифровка идёт здесь, при обходе сегментов.
        return " ".join(segment.text.strip() for segment in segments).strip()

    def _transcribe(self, audio: bytes) -> str:
        samples = decode_audio(audio)
        if samples.size == 0:
            return ""
        if self._model is None:
            log.info("Загружаю модель Whisper «%s» (%s); при первом запуске она скачивается...", self._model_name, self._device)
            try:
                self._model = self._create(self._device, self._compute_type)
            except Exception:  # noqa: BLE001
                if self._device == "cpu":
                    raise
                self._switch_to_cpu()
        try:
            return self._decode(samples)
        except Exception:  # noqa: BLE001
            if self._device == "cpu":
                raise
            self._switch_to_cpu()
            return self._decode(samples)

    async def transcribe(self, audio: bytes) -> str:
        async with self._lock:
            return await asyncio.to_thread(self._transcribe, audio)


def build_stt(settings: Settings) -> WhisperSTT | None:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        log.warning('Пакет faster-whisper не установлен — голосовые сообщения отключены (pip install -e ".[stt]").')
        return None
    return WhisperSTT(
        settings.whisper_model, settings.whisper_device, settings.whisper_compute_type, settings.whisper_cpu_threads
    )
