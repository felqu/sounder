"""Media preparation and local inference for Telegram requests."""

import subprocess
import wave
from pathlib import Path

from subtitles import subtitle_video_file
from transcribe import ffmpeg_binary
from voice import synthesize, synthesize_voxcpm2


class InputError(ValueError):
    """A message the bot can show to the person who sent the file."""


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


def make_speech(text: str | Path, reference: Path | None, folder: Path, limit: int) -> Path:
    text = speech_text(text, limit)
    wav = folder / "speech.wav"
    if reference is None:
        synthesize(text, output=wav)
    else:
        sample = folder / "reference.wav"
        reference_wav(reference, sample)
        synthesize_voxcpm2(text, reference_audio_path=str(sample), output=wav)

    audio = folder / "speech.mp3"
    subprocess.run(
        [ffmpeg_binary(), "-nostdin", "-v", "error", "-i", str(wav),
         "-c:a", "libmp3lame", "-b:a", "96k", str(audio)], check=True, capture_output=True,
    )
    return audio


def make_subtitles(source: Path, folder: Path) -> Path:
    # Check the actual container before passing an uploaded file to the shared decoder.
    probe = subprocess.run(
        [ffmpeg_binary("ffprobe"), "-v", "error", "-protocol_whitelist", "file,pipe",
         "-format_whitelist", "mov", "-select_streams", "V:0", "-show_entries", "stream=index",
         "-of", "csv=p=0", str(source)], capture_output=True,
    )
    if probe.returncode or not probe.stdout.strip():
        raise InputError("Не удалось прочитать видео. Пришлите исправный файл MP4 или MOV.")
    result = subtitle_video_file(str(source), render_video=False, output_dir=str(folder))
    if not result["cue_count"]:
        raise InputError("В видео не удалось распознать речь для субтитров.")
    return Path(result["subtitles_path"])
