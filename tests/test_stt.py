import io
from types import SimpleNamespace

import pytest

av = pytest.importorskip("av")
np = pytest.importorskip("numpy")

from assistant.stt import WhisperSTT, decode_audio  # noqa: E402


def ogg_opus(seconds: float = 1.5, rate: int = 48000) -> bytes:
    """Настоящий OGG/Opus, как голосовое сообщение Telegram."""
    t = np.arange(int(seconds * rate)) / rate
    samples = (np.sin(2 * np.pi * 440 * t) * 12000).astype(np.int16)
    out = io.BytesIO()
    with av.open(out, mode="w", format="ogg") as container:
        stream = container.add_stream("libopus", rate=rate, layout="mono")
        frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = rate
        for packet in [*stream.encode(frame), *stream.encode(None)]:
            container.mux(packet)
    return out.getvalue()


VOICE = ogg_opus()


class FakeModel:
    def __init__(self, device: str, broken: bool) -> None:
        self.device = device
        self.broken = broken
        self.received = []

    def transcribe(self, audio, **options):  # noqa: ANN001
        self.received.append(audio)

        def segments():
            if self.broken:
                raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
            yield SimpleNamespace(text=" Поставь будильник ")
            yield SimpleNamespace(text="на семь утра")

        return segments(), None


def make(device: str, gpu_fails_on: str | None = None) -> tuple[WhisperSTT, list]:
    stt = WhisperSTT("small", device, "float16")
    created: list = []

    def create(dev: str, compute_type: str) -> FakeModel:
        if dev == "cuda" and gpu_fails_on == "load":
            created.append(f"{dev}/{compute_type}")
            raise RuntimeError("CUDA driver not found")
        model = FakeModel(dev, broken=dev == "cuda" and gpu_fails_on == "decode")
        created.append(model)
        return model

    stt._create = create
    return stt, created


def test_decodes_telegram_voice_to_16khz_mono_float():
    samples = decode_audio(VOICE)
    assert samples.dtype == np.float32 and samples.ndim == 1
    assert abs(len(samples) / 16000 - 1.5) < 0.05
    assert 0.2 < float(np.abs(samples).max()) <= 1.0
    with pytest.raises(Exception):  # noqa: B017, PT011 - мусор вместо аудио даёт ошибку декодера
        decode_audio(b"this is not audio")


async def test_model_gets_decoded_samples_not_a_file():
    stt, created = make("cpu")
    assert await stt.transcribe(VOICE) == "Поставь будильник на семь утра"
    await stt.transcribe(VOICE)
    assert len(created) == 1  # модель загружается один раз
    received = created[0].received[0]
    # Модели передаётся готовый массив: встроенное декодирование faster-whisper не вызывается.
    assert isinstance(received, np.ndarray) and received.dtype == np.float32


@pytest.mark.parametrize("stage", ["load", "decode"])
async def test_gpu_failure_falls_back_to_cpu(stage):
    stt, created = make("cuda", gpu_fails_on=stage)
    assert await stt.transcribe(VOICE) == "Поставь будильник на семь утра"
    assert len(created) == 2 and created[-1].device == "cpu"
    await stt.transcribe(VOICE)
    assert len(created) == 2  # дальше работает на процессоре без повторных попыток


async def test_cpu_failure_is_reported():
    stt, _ = make("cpu")
    stt._create = lambda dev, compute_type: FakeModel(dev, broken=True)
    with pytest.raises(RuntimeError):
        await stt.transcribe(VOICE)
