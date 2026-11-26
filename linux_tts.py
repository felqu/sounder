"""Qwen3-TTS CustomVoice inference using the Linux GGML executable."""

import os
import subprocess
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from model_runtime import cuda_requested


REPOSITORY = "Serveurperso/Qwen3-TTS-GGUF"
REVISION = "b7ee2e8c7459c3bea99da23e3d178125a7d1713c"
TALKER = "qwen-talker-1.7b-customvoice-Q8_0.gguf"
CODEC = "qwen-tokenizer-12hz-Q8_0.gguf"


class CustomVoice:
    sample_rate = 24_000

    def __init__(self, cache_dir: Path, model_dir: Path):
        self.binary = cache_dir / "qwentts.cpp/build/qwen-tts"
        self.model_dir = model_dir
        if not os.access(self.binary, os.X_OK):
            raise RuntimeError("Соберите qwen-tts по инструкции для Linux в README.md.")
        if not all((model_dir / name).is_file() for name in (TALKER, CODEC)):
            raise RuntimeError("Загрузите веса командой .venv/bin/python voice.py download.")

    def generate_custom_voice(self, text: str, *, speaker: str, language: str):
        import numpy as np

        with TemporaryDirectory(prefix="qwen-tts-") as folder:
            wav_path = Path(folder) / "speech.wav"
            device_args = []
            if "VOICE_DEVICE" in os.environ:
                device_args = ["--device", "CUDA0" if cuda_requested() else "CPU"]
            subprocess.run(
                [self.binary, *device_args, "--model", self.model_dir / TALKER, "--codec", self.model_dir / CODEC,
                 "--speaker", speaker, "--lang", language, "-o", wav_path],
                input=text.encode("utf-8"), capture_output=True, check=True,
            )
            with wave.open(str(wav_path), "rb") as wav:
                if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, self.sample_rate):
                    raise RuntimeError("Неожиданный формат WAV от qwen-tts.")
                pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")
            yield SimpleNamespace(audio=pcm.astype(np.float32) / 32768)
