"""Local Qwen3-ASR transcription for audio recordings."""

import argparse
import os
import shutil
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypedDict
from uuid import uuid4

from model_runtime import cache_model
from voice import CACHE_DIR, OUTPUT_DIR, PROJECT


MODEL_ID = "mlx-community/Qwen3-ASR-0.6B-8bit"
MODEL_REVISION = "89e96d92ba34aca20b3e29fb10cc284097d1219f"
MODEL_DIR = CACHE_DIR / "qwen3-asr" / MODEL_REVISION[:7]
DEFAULT_LANGUAGE = "auto"
SAMPLE_RATE = 16_000
CHUNK_SECONDS = 60
CHUNK_TOKEN_LIMIT = 2_048
INLINE_TEXT_LIMIT = 12_000


class TranscriptResult(TypedDict):
    path: str
    text: str | None
    languages: list[str]
    duration_seconds: float


def download_model() -> Path:
    os.environ.setdefault("HF_HOME", str(CACHE_DIR / "huggingface"))
    from huggingface_hub import snapshot_download

    snapshot_download(MODEL_ID, revision=MODEL_REVISION, local_dir=MODEL_DIR, token=False)
    return MODEL_DIR


@cache_model
def load_model():
    required_files = (
        "config.json", "merges.txt", "vocab.json", "tokenizer_config.json",
        "preprocessor_config.json", "model.safetensors",
    )
    if not all((MODEL_DIR / name).is_file() for name in required_files):
        raise RuntimeError("Модель не загружена. Выполните .venv/bin/python transcribe.py download.")

    from mlx_audio.stt import load

    return load(MODEL_DIR, strict=True)


def ffmpeg_binary(name: str = "ffmpeg") -> str:
    if executable := shutil.which(name):
        return executable
    homebrew = Path("/opt/homebrew/bin") / name
    if homebrew.is_file():
        return str(homebrew)
    raise RuntimeError("Установите FFmpeg и добавьте ffmpeg и ffprobe в PATH.")


def decode_audio(source: Path, *, sync_timestamps: bool = False):
    import numpy as np

    filters = ["-af", "aresample=async=1:first_pts=0"] if sync_timestamps else []
    decoded = subprocess.run(
        [
            ffmpeg_binary(), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
            "-i", str(source), "-map", "0:a:0", *filters, "-ac", "1", "-ar", str(SAMPLE_RATE),
            "-f", "f32le", "pipe:1",
        ],
        capture_output=True,
    )
    if decoded.returncode:
        error = decoded.stderr.decode(errors="replace").strip()
        raise ValueError(f"Не удалось прочитать аудиодорожку {source.name!r}: {error}")
    if not decoded.stdout:
        raise ValueError("В файле нет аудиоданных.")
    audio = np.frombuffer(decoded.stdout, dtype="<f4")
    if not np.isfinite(audio).all():
        raise ValueError("В файле есть некорректные аудиоданные.")
    return audio


def speech_model(language: str):
    model = load_model()
    language = language.strip().lower()
    supported = {name.lower(): name for name in model.config.support_languages}
    if language != DEFAULT_LANGUAGE and language not in supported:
        raise ValueError(f"Неизвестный язык {language!r}. Доступны auto, {', '.join(supported)}.")
    return model, supported.get(language)


def recognize_chunk(model, samples, language: str | None, start: float):
    result = model.generate(samples, language=language, max_tokens=CHUNK_TOKEN_LIMIT)
    if result.generation_tokens >= CHUNK_TOKEN_LIMIT:
        raise RuntimeError(f"Модель не завершила распознавание фрагмента с {start:.1f} с.")
    return result


def transcribe(audio_path: str, language: str = DEFAULT_LANGUAGE) -> TranscriptResult:
    if not audio_path.strip():
        raise ValueError("Укажите путь к аудиофайлу.")
    source = (PROJECT / Path(audio_path).expanduser()).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Аудиофайл не найден: {source}")

    model, model_language = speech_model(language)

    from mlx_audio.stt.models.qwen3_asr.qwen3_asr import split_audio_into_chunks

    audio = decode_audio(source)
    duration = len(audio) / SAMPLE_RATE
    chunks = split_audio_into_chunks(audio, SAMPLE_RATE, chunk_duration=CHUNK_SECONDS)
    end_times = [offset for _, offset in chunks[1:]] + [duration]
    paragraphs = []
    languages = []
    for (samples, start), end in zip(chunks, end_times):
        if not samples.any():
            continue
        result = recognize_chunk(model, samples, model_language, start)
        if text := result.text.strip():
            start_time = timedelta(seconds=round(start))
            end_time = timedelta(seconds=round(end))
            paragraphs.append(f"[{start_time} – {end_time}]\n{text}")
            languages.extend(result.language)

    text = "\n\n".join(paragraphs)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    destination = OUTPUT_DIR / f"transcript-{uuid4().hex}.txt"
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=OUTPUT_DIR, suffix=".tmp") as temporary:
        temporary.write(text + "\n" if text else "")
        temporary.flush()
        os.link(temporary.name, destination)

    return {
        "path": str(destination),
        "text": text if len(text) <= INLINE_TEXT_LIMIT else None,
        "languages": list(dict.fromkeys(languages)),
        "duration_seconds": round(duration, 3),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Локальная расшифровка аудио через Qwen3-ASR.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("download", help="Скачать веса модели в папку проекта.")
    recognize = commands.add_parser("recognize", help="Распознать речь и сохранить расшифровку.")
    recognize.add_argument("audio_path", help="Путь к локальной записи.")
    recognize.add_argument("--language", default=DEFAULT_LANGUAGE, help="Язык, например russian, или auto.")
    args = parser.parse_args()

    try:
        if args.command == "download":
            print(download_model())
        else:
            with redirect_stdout(sys.stderr):
                result = transcribe(args.audio_path, args.language)
            print(result["path"])
    except Exception as error:
        parser.exit(1, f"Ошибка: {error}\n")


if __name__ == "__main__":
    main()
