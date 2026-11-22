"""Local Qwen3-TTS and VoxCPM2 speech synthesis."""

import argparse
import os
import re
import sys
import wave
from collections.abc import Callable, Iterable
from contextlib import redirect_stdout
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from textwrap import wrap
from typing import TYPE_CHECKING, TypedDict
from uuid import uuid4

from model_runtime import cache_model
import linux_tts

if TYPE_CHECKING:
    from mlx_audio.tts.models.base import GenerationResult


PROJECT = Path(__file__).resolve().parent
CACHE_DIR = PROJECT / ".cache"
OUTPUT_DIR = PROJECT / "outputs"
MODEL_ID = "mlx-community/Qwen3-TTS-12Hz-1.7B-CustomVoice-8bit"
MODEL_REVISION = "41d3337e8b7f2843a75841595fc14e4b9a7a4b96"
MODEL_DIR = CACHE_DIR / "qwen3-tts" / MODEL_REVISION[:7]
if sys.platform == "linux":
    MODEL_ID = linux_tts.REPOSITORY
    MODEL_REVISION = linux_tts.REVISION
    MODEL_DIR = CACHE_DIR / "qwen3-tts-gguf" / MODEL_REVISION[:7]
VOXCPM2_MODEL_ID = "mlx-community/VoxCPM2-4bit"
VOXCPM2_REVISION = "dc9e5c187858da5f4a13dc4c247e297339216381"
VOXCPM2_DIR = CACHE_DIR / "voxcpm2" / VOXCPM2_REVISION[:7]
VOXCPM2_FILES = (
    "config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json",
    "special_tokens_map.json",
)
DEFAULT_VOICE = "vivian"
DEFAULT_LANGUAGE = "auto"
VOICES = (
    "vivian", "serena", "uncle_fu", "ryan", "aiden", "ono_anna", "sohee", "eric", "dylan",
)
LANGUAGES = (
    "auto", "russian", "english", "chinese", "japanese", "korean", "german",
    "french", "spanish", "italian", "portuguese",
)


class AudioFile(TypedDict):
    path: str
    mime_type: str
    duration_seconds: float
    sample_rate_hz: int


class AudioResult(AudioFile):
    voice: str
    language: str


class VoxCPM2Result(AudioFile):
    model: str


def download_model(model: str = "qwen3-tts") -> Path:
    os.environ.setdefault("HF_HOME", str(CACHE_DIR / "huggingface"))
    from huggingface_hub import snapshot_download

    if model == "voxcpm2":
        snapshot_download(
            VOXCPM2_MODEL_ID, revision=VOXCPM2_REVISION, local_dir=VOXCPM2_DIR,
            token=False, ignore_patterns=["test_*.wav"],
        )
        return VOXCPM2_DIR
    files = [linux_tts.TALKER, linux_tts.CODEC] if sys.platform == "linux" else None
    snapshot_download(MODEL_ID, revision=MODEL_REVISION, local_dir=MODEL_DIR, token=False, allow_patterns=files)
    return MODEL_DIR


@cache_model
def load_model():
    if sys.platform == "linux":
        return linux_tts.CustomVoice(CACHE_DIR, MODEL_DIR)
    required_files = (
        "config.json", "merges.txt", "vocab.json", "tokenizer_config.json",
        "model.safetensors", "speech_tokenizer/config.json", "speech_tokenizer/model.safetensors",
    )
    if not all((MODEL_DIR / name).is_file() for name in required_files):
        raise RuntimeError("Модель не загружена. Выполните .venv/bin/python voice.py download.")

    from mlx_audio.tts.utils import load_model as load_mlx_model

    return load_mlx_model(MODEL_DIR)


@cache_model
def load_voxcpm2():
    if not all((VOXCPM2_DIR / name).is_file() for name in VOXCPM2_FILES):
        raise RuntimeError("Модель не загружена. Выполните .venv/bin/python voice.py download --model voxcpm2.")

    from mlx_audio.tts.utils import load_model as load_mlx_model

    return load_mlx_model(VOXCPM2_DIR)


def split_text(text: str, width: int = 350) -> list[str]:
    chunks = []
    for paragraph in re.split(r"\n\s*\n", text.strip()):
        pending = ""
        for sentence in re.split(r"(?<=[.!?…])\s+", " ".join(paragraph.split())):
            for part in wrap(sentence, width=width, break_on_hyphens=False):
                combined = f"{pending} {part}".strip()
                if len(combined) > width:
                    chunks.append(pending)
                    pending = part
                else:
                    pending = combined
        if pending:
            chunks.append(pending)
    return chunks


def wav_destination(output: Path | None = None) -> Path:
    destination = output or OUTPUT_DIR / f"speech-{uuid4().hex}.wav"
    destination = destination.expanduser().absolute()
    if destination.suffix.lower() != ".wav":
        raise ValueError("Имя выходного файла должно заканчиваться на .wav.")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Файл уже существует: {destination}")
    return destination


class DurationExceeded(ValueError):
    """Generated audio exceeded the caller's duration budget."""


def write_wav(
    destination: Path,
    sample_rate: int,
    chunks: list[str],
    generate: Callable[[str], Iterable["GenerationResult"]],
    max_ms: int | None = None,
) -> AudioFile:
    import numpy as np

    pause = bytes(round(sample_rate * 0.18) * 2)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, suffix=".tmp") as temporary:
        with wave.open(temporary, "wb") as wav:
            wav.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
            for index, chunk in enumerate(chunks):
                if index:
                    wav.writeframesraw(pause)
                before = wav.getnframes()
                for result in generate(chunk):
                    samples = np.asarray(result.audio, dtype=np.float32).reshape(-1)
                    if not np.isfinite(samples).all():
                        raise RuntimeError("Модель вернула некорректные аудиоданные.")
                    pcm = np.rint(np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
                    if max_ms is not None and (wav.getnframes() + len(pcm)) * 1000 > max_ms * sample_rate:
                        raise DurationExceeded
                    wav.writeframesraw(pcm.tobytes())
                if wav.getnframes() == before:
                    raise RuntimeError("Модель не сгенерировала аудио для фрагмента текста.")
            frames = wav.getnframes()
        temporary.flush()
        os.link(temporary.name, destination)

    return {
        "path": str(destination),
        "mime_type": "audio/wav",
        "duration_seconds": round(frames / sample_rate, 3),
        "sample_rate_hz": sample_rate,
    }


def synthesize(
    text: str,
    voice: str = DEFAULT_VOICE,
    language: str = DEFAULT_LANGUAGE,
    output: Path | None = None,
    *,
    max_ms: int | None = None,
) -> AudioResult:
    chunks = split_text(text)
    if not chunks:
        raise ValueError("Введите текст для озвучки.")
    voice, language = voice.strip().lower(), language.strip().lower()
    if voice not in VOICES:
        raise ValueError(f"Неизвестный голос {voice!r}. Доступны {', '.join(VOICES)}.")
    if language not in LANGUAGES:
        raise ValueError(f"Неизвестный язык {language!r}. Доступны {', '.join(LANGUAGES)}.")

    destination = wav_destination(output)
    model = load_model()
    generate = partial(model.generate_custom_voice, speaker=voice, language=language)
    return {**write_wav(destination, model.sample_rate, chunks, generate, max_ms), "voice": voice, "language": language}


def synthesize_voxcpm2(
    text: str,
    reference_audio_path: str | None = None,
    reference_text: str | None = None,
    instruct: str | None = None,
    *,
    output: Path | None = None,
    max_ms: int | None = None,
) -> VoxCPM2Result:
    chunks = split_text(text)
    if not chunks:
        raise ValueError("Введите текст для озвучки.")

    reference_audio = None
    reference_text = (reference_text or "").strip() or None
    instruct = (instruct or "").strip() or None
    if reference_audio_path is not None:
        if not reference_audio_path.strip():
            raise ValueError("Укажите путь к образцу голоса.")
        source = (PROJECT / Path(reference_audio_path).expanduser()).resolve()
        if not source.is_file():
            raise FileNotFoundError(f"Аудиофайл не найден: {source}")
        reference_audio = str(source)
    elif reference_text:
        raise ValueError("Для расшифровки образца укажите reference_audio_path.")

    destination = wav_destination(output)
    model = load_voxcpm2()
    # MLX concatenates the transcript and target text directly.
    prompt_text = f"{reference_text} " if reference_text else None
    prompt_audio = reference_audio if reference_text else None
    style = None if reference_text else instruct

    def generate(chunk: str):
        nonlocal reference_audio
        for result in model.generate(
            chunk, ref_audio=reference_audio, prompt_audio=prompt_audio,
            prompt_text=prompt_text, instruct=style,
        ):
            # Use the first generated phrase to keep the voice consistent across chunks.
            if reference_audio is None and len(chunks) > 1:
                reference_audio = result.audio[:model.sample_rate * 8]
            yield result

    return {**write_wav(destination, model.sample_rate, chunks, generate, max_ms), "model": VOXCPM2_MODEL_ID}


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальная озвучка текста через Qwen3-TTS.")
    commands = parser.add_subparsers(dest="command", required=True)
    download = commands.add_parser("download", help="Скачать веса модели в папку проекта.")
    download.add_argument("--model", choices=("qwen3-tts", "voxcpm2"), default="qwen3-tts")
    commands.add_parser("voices", help="Показать доступные голоса и языки.")
    speak = commands.add_parser("speak", help="Озвучить текст и сохранить WAV.")
    source = speak.add_mutually_exclusive_group(required=True)
    source.add_argument("text", nargs="?", help="Текст для озвучки.")
    source.add_argument("-f", "--file", help="Текстовый файл UTF-8 или - для stdin.")
    speak.add_argument("-o", "--output", type=Path, help="Путь к новому WAV-файлу.")
    speak.add_argument("--voice", type=str.lower, choices=VOICES, default=DEFAULT_VOICE)
    speak.add_argument("--language", type=str.lower, choices=LANGUAGES, default=DEFAULT_LANGUAGE)
    args = parser.parse_args()

    try:
        if args.command == "download":
            print(download_model(args.model))
        elif args.command == "voices":
            print("Голоса: " + ", ".join(VOICES))
            print("Языки: " + ", ".join(LANGUAGES))
        else:
            text = args.text
            if args.file == "-":
                text = sys.stdin.read()
            elif args.file is not None:
                text = Path(args.file).read_text(encoding="utf-8-sig")
            with redirect_stdout(sys.stderr):
                result = synthesize(text, args.voice, args.language, args.output)
            print(result["path"])
    except Exception as error:
        parser.exit(1, f"Ошибка: {error}\n")


if __name__ == "__main__":
    main()
