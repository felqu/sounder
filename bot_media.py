"""Media preparation and local inference for Telegram requests."""

import json
import subprocess
import wave
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path

from billing import InputError
from transcribe import ffmpeg_binary
from voice import DurationExceeded, synthesize, synthesize_voxcpm2


def speech_text(text: str | Path, limit: int) -> str:
    if isinstance(text, Path):
        try:
            text = text.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as error:
            raise InputError("Сохраните .txt в кодировке UTF-8 и отправьте ещё раз.") from error
    text = text.strip()
    if not text:
        raise InputError("В сообщении нет текста для озвучки.")
    if len(text) > limit:
        raise InputError(f"Разделите текст на части до {limit} символов и отправьте по очереди.")
    return text


def reference_wav(source: Path, target: Path) -> None:
    result = subprocess.run(
        [ffmpeg_binary(), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
         "-format_whitelist", "ogg,wav,mp3,mov,aac,flac,matroska", "-i", str(source),
         "-map", "0:a:0", "-t", "15", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(target)],
        capture_output=True,
    )
    if result.returncode:
        raise InputError("Не удалось прочитать образец. Нажмите /clone и пришлите голосовое сообщение.")
    with wave.open(str(target), "rb") as wav:
        if not wav.getnframes():
            raise InputError("Образец пуст. Нажмите /clone и запишите несколько слов.")


def duration_error(max_ms: int) -> InputError:
    return InputError(f"Запрос превышает доступные {max_ms / 1000:g} с. Сократите материал и отправьте ещё раз.")


def run_job(job: dict, folder: Path) -> tuple[Path, int]:
    """Shared worker contract. Source and optional sample exist only in the job folder."""
    source = folder / "source"
    max_ms = job["max_ms"]
    if job["service"] == "subtitles":
        return make_subtitles(source, folder, max_ms)
    text = source.read_text(encoding="utf-8")
    wav = folder / "speech.wav"
    try:
        if job["service"] == "clone":
            sample = folder / "reference.wav"
            reference_wav(folder / "sample", sample)
            synthesize_voxcpm2(text, reference_audio_path=str(sample), output=wav, max_ms=max_ms)
        elif job["service"] == "speech":
            synthesize(text, voice=job["voice"], output=wav, max_ms=max_ms)
        else:
            raise ValueError("Unknown job service")
    except DurationExceeded:
        raise duration_error(max_ms) from None
    with wave.open(str(wav), "rb") as speech:
        rate = speech.getframerate()
        duration_ms = (speech.getnframes() * 1000 + rate - 1) // rate
    audio = folder / "speech.mp3"
    subprocess.run(
        [ffmpeg_binary(), "-nostdin", "-v", "error", "-i", str(wav),
         "-c:a", "libmp3lame", "-b:a", "96k", str(audio)], check=True, capture_output=True,
    )
    return audio, duration_ms


def make_subtitles(source: Path, folder: Path, max_ms: int) -> tuple[Path, int]:
    from subtitles import subtitle_video_file

    # Check the actual container before passing an uploaded file to the shared decoder.
    probe = subprocess.run(
        [ffmpeg_binary("ffprobe"), "-v", "error", "-protocol_whitelist", "file,pipe",
         "-format_whitelist", "mov", "-select_streams", "V:0", "-show_entries", "stream=index:format=duration",
         "-of", "json", str(source)], capture_output=True,
    )
    info = {} if probe.returncode else json.loads(probe.stdout)
    try:
        seconds = Decimal(info.get("format", {}).get("duration", "0"))
    except InvalidOperation:
        seconds = Decimal(0)
    if not info.get("streams") or not seconds.is_finite() or seconds <= 0:
        raise InputError("Не удалось прочитать видео. Пришлите исправный файл MP4 или MOV.")
    duration_ms = int((seconds * 1000).to_integral_value(rounding=ROUND_CEILING))
    if duration_ms > max_ms:
        raise duration_error(max_ms)
    result = subtitle_video_file(str(source), render_video=False, output_dir=str(folder))
    if not result["cue_count"]:
        raise InputError("В видео не удалось распознать речь для субтитров.")
    return Path(result["subtitles_path"]), duration_ms
