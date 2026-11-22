"""Create editable SRT files and burn subtitles into local videos."""

import html
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import fill, wrap
from typing import Literal, TypedDict
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from transcribe import (
    DEFAULT_LANGUAGE,
    SAMPLE_RATE,
    decode_audio,
    ffmpeg_binary,
    recognize_chunk,
    speech_model,
)
from voice import OUTPUT_DIR, PROJECT


class SubtitleTiming(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_chars_per_line: int = Field(36, ge=10, le=100)
    max_lines: int = Field(2, ge=1, le=4)
    max_cue_seconds: float = Field(4, ge=1, le=12)
    offset_seconds: float = Field(0, allow_inf_nan=False, description="Shift all cues on the video timeline.")


COLOR_PATTERN = r"^#[0-9a-fA-F]{6}$"
DEFAULT_FONT = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
    if sys.platform == "linux" else "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
)
SRT_TIMING = re.compile(r"(\d{2,}:[0-5][0-9]:[0-5][0-9][,.][0-9]{3})\s+-->\s+"
                        r"(\d{2,}:[0-5][0-9]:[0-5][0-9][,.][0-9]{3})(?:\s+.*)?")
SRT_TAGS = re.compile(r"</?(?:b|i|u|s|font)(?:\s+[^<>]*)?>", re.IGNORECASE)


class SubtitleStyle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    font_path: str = Field(DEFAULT_FONT, description="Path to a local TTF, OTF or TTC font.")
    font_size: int = Field(52, ge=8, le=300, description="Font size in pixels at a video height of 1080 px.")
    position: Literal["top", "center", "bottom"] = "bottom"
    vertical_margin: int = Field(64, ge=0, le=360, description="Margin in pixels at a video height of 1080 px.")
    horizontal_margin: int = Field(32, ge=0, le=360, description="Side margins in pixels at a video height of 1080 px.")
    text_color: str = Field("#FFFFFF", pattern=COLOR_PATTERN)
    outline_color: str = Field("#000000", pattern=COLOR_PATTERN)
    outline_width: int = Field(3, ge=0, le=20, description="Outline in pixels at a video height of 1080 px.")
    background_color: str = Field("#000000", pattern=COLOR_PATTERN)
    background_opacity: float = Field(0, ge=0, le=1)


class SubtitleResult(TypedDict):
    subtitles_path: str
    video_path: str | None
    cue_count: int
    duration_seconds: float
    languages: list[str]


@dataclass(frozen=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class Video:
    stream_index: int
    width: int
    height: int
    duration_ms: int
    has_audio: bool


def local_path(value: str) -> Path:
    if not value.strip():
        raise ValueError("Укажите непустой путь к файлу или каталогу.")
    return (PROJECT / Path(value).expanduser()).resolve()


def run_media(command: list[str], error_message: str) -> bytes:
    result = subprocess.run(command, capture_output=True)
    if result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"{error_message}: {error}")
    return result.stdout


def probe_video(path: Path) -> Video:
    if not path.is_file():
        raise FileNotFoundError(f"Видео не найдено: {path}")
    output = run_media(
        [ffmpeg_binary("ffprobe"), "-v", "error", "-protocol_whitelist", "file,pipe",
         "-show_streams", "-show_format", "-of", "json", str(path)],
        f"Не удалось прочитать видео {path.name!r}",
    )
    info = json.loads(output)
    streams = info.get("streams", [])
    stream = next((stream for stream in streams if stream["codec_type"] == "video"
                   and not stream["disposition"]["attached_pic"]), None)
    if stream is None:
        raise ValueError(f"В файле нет видеодорожки: {path}")
    container = info["format"]
    duration = float(container.get("duration", 0))
    if "duration" in stream:
        offset = float(stream.get("start_time", 0)) - float(container.get("start_time", 0))
        duration = offset + float(stream["duration"])
    width, height = stream["width"], stream["height"]
    if not isfinite(duration) or min(width, height, duration) <= 0:
        raise ValueError(f"Не удалось определить размер или длительность видео: {path}")
    sar = stream.get("sample_aspect_ratio", "1:1")
    if sar not in ("N/A", "0:1"):
        width *= Fraction(sar.replace(":", "/"))
    for data in stream.get("side_data_list", []):
        if abs(float(data.get("rotation", 0))) % 180 == 90:
            width, height = height, width
            break
    has_audio = any(stream["codec_type"] == "audio" for stream in streams)
    return Video(stream["index"], 2 * ceil(width / 2), 2 * ceil(height / 2),
                 max(1, round(duration * 1000)), has_audio)


def parse_timestamp(timestamp: str) -> int:
    hours, minutes, seconds, millis = map(int, re.split(r"[:,.]", timestamp))
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + millis


def read_srt(path: Path) -> list[Cue]:
    if path.suffix.lower() != ".srt":
        raise ValueError("Для готовых субтитров укажите файл .srt в кодировке UTF-8.")
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
    except UnicodeDecodeError as error:
        raise ValueError("Файл SRT должен быть в кодировке UTF-8.") from error

    cues = []
    for index, block in enumerate(re.split(r"\n[ \t]*\n", text), 1):
        if not block.strip():
            continue
        lines = block.splitlines()
        if lines[0].strip().isdecimal():
            lines = lines[1:]
        match = SRT_TIMING.fullmatch(lines[0].strip()) if lines else None
        caption = "\n".join(line.strip() for line in lines[1:]).strip()
        if not match or not caption:
            raise ValueError(f"Некорректный блок SRT №{index}.")
        start, end = map(parse_timestamp, match.groups())
        if end <= start:
            raise ValueError(f"В блоке SRT №{index} конец должен быть позже начала.")
        cues.append(Cue(start, end, caption))
    return cues


def format_timestamp(value: int) -> str:
    seconds, milliseconds = divmod(value, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{milliseconds:03}"


def write_srt(path: Path, cues: list[Cue]) -> None:
    with path.open("w", encoding="utf-8") as output:
        for index, cue in enumerate(cues, 1):
            output.write(f"{index}\n{format_timestamp(cue.start_ms)} --> {format_timestamp(cue.end_ms)}\n{cue.text}\n\n")


def shift_cues(cues: list[Cue], offset_ms: int, duration_ms: int) -> list[Cue]:
    shifted = []
    for cue in sorted(cues, key=lambda cue: cue.start_ms):
        start = max(0, cue.start_ms + offset_ms)
        end = min(duration_ms, cue.end_ms + offset_ms)
        if start < end:
            shifted.append(Cue(start, end, cue.text))
    return shifted


def speech_ranges(audio):
    import numpy as np

    # Measure energy every 20 ms, bridge short gaps and give the model some context.
    frame_size = SAMPLE_RATE // 50
    padded = np.pad(audio, (0, -len(audio) % frame_size)).reshape(-1, frame_size)
    rms = np.sqrt(np.mean(padded ** 2, axis=1))
    threshold = max(0.00001, min(0.004, float(rms.max()) / 8))
    active = np.flatnonzero(rms >= threshold)
    groups = np.split(active, np.flatnonzero(np.diff(active) > 20) + 1)
    for frames in groups:
        if len(frames) >= 5:
            start = max(0, (int(frames[0]) - 5) * frame_size)
            end = min(len(audio), (int(frames[-1]) + 6) * frame_size)
            yield start, end


def captions_for_text(text: str, start_ms: int, end_ms: int, timing: SubtitleTiming) -> list[Cue]:
    max_duration = round(timing.max_cue_seconds * 1000)
    target_count = ceil((end_ms - start_ms) / max_duration)
    max_chars = timing.max_chars_per_line * timing.max_lines
    cue_width = max(timing.max_chars_per_line, min(max_chars, ceil(len(text) / target_count)))
    parts = wrap(text, width=cue_width, break_on_hyphens=False)
    # Words can leave short lines, so check the line count again inside each cue.
    line_groups = []
    for part in parts:
        lines = wrap(part, width=timing.max_chars_per_line, break_on_hyphens=False)
        for index in range(0, len(lines), timing.max_lines):
            line_groups.append("\n".join(lines[index:index + timing.max_lines]))

    total = sum(map(len, line_groups))
    cues = []
    elapsed = 0
    for caption in line_groups:
        start = start_ms + (end_ms - start_ms) * elapsed // total
        elapsed += len(caption)
        end = min(start + max_duration, start_ms + (end_ms - start_ms) * elapsed // total)
        if end > start:
            cues.append(Cue(start, end, caption))
    return cues


def recognize_subtitles(path: Path, language: str, timing: SubtitleTiming) -> tuple[list[Cue], list[str]]:
    audio = decode_audio(path, sync_timestamps=True)
    ranges = list(speech_ranges(audio))
    if not ranges:
        return [], []

    model, model_language = speech_model(language)
    from mlx_audio.stt.models.qwen3_asr.qwen3_asr import split_audio_into_chunks

    cues = []
    languages = []
    for start_sample, end_sample in ranges:
        start_time = start_sample / SAMPLE_RATE
        end_time = end_sample / SAMPLE_RATE
        chunks = split_audio_into_chunks(audio[start_sample:end_sample], SAMPLE_RATE,
                                         chunk_duration=12, search_expand_sec=2)
        ends = [start_time + offset for _, offset in chunks[1:]] + [end_time]
        for (samples, offset), end in zip(chunks, ends):
            start = start_time + offset
            result = recognize_chunk(model, samples, model_language, start)
            if text := " ".join(result.text.split()):
                cues.extend(captions_for_text(text, round(start * 1000), round(end * 1000), timing))
                languages.extend(name for name in result.language if name)
    return cues, list(dict.fromkeys(languages))


class CaptionRenderer:
    def __init__(self, video: Video, style: SubtitleStyle):
        from PIL import Image, ImageDraw, ImageFont

        self.image = Image
        self.draw = ImageDraw
        self.font_class = ImageFont
        self.size = (video.width, video.height)
        self.style = style
        self.font_path = local_path(style.font_path)
        if not self.font_path.is_file():
            raise FileNotFoundError(f"Шрифт не найден: {self.font_path}")

    def save(self, path: Path, text: str = "") -> None:
        image = self.image.new("RGBA", self.size)
        if text:
            self.paint(image, text)
        image.save(path, compress_level=1)

    def paint(self, image, text: str) -> None:
        draw = self.draw.Draw(image)
        width, height = self.size
        style = self.style
        scale = height / 1080
        margin_x = min(round(style.horizontal_margin * scale), width // 3)
        margin_y = 0 if style.position == "center" else round(style.vertical_margin * scale)
        stroke = round(style.outline_width * scale)
        font_size = max(1, round(style.font_size * scale))
        while font_size >= 1:
            font = self.font_class.truetype(str(self.font_path), font_size)
            spacing = max(1, font_size // 5)
            padding = max(1, font_size // 4) if style.background_opacity else 0
            # Estimate line length from average glyph width, then verify the actual bounds.
            lines = []
            available = max(1, width - 2 * (margin_x + padding + stroke))
            for line in text.split("\n"):
                length = draw.textlength(line, font=font)
                limit = max(1, int(len(line) * available / length)) if length > available else len(line)
                lines.append(fill(line, max(1, limit), break_on_hyphens=False))
            wrapped = "\n".join(lines)
            left, top, right, bottom = draw.multiline_textbbox(
                (0, 0), wrapped, font=font, spacing=spacing, align="center", stroke_width=stroke,
            )
            text_width, text_height = right - left, bottom - top
            if text_width + 2 * padding <= width - 2 * margin_x and text_height + 2 * padding <= height - 2 * margin_y:
                break
            font_size -= max(1, font_size // 10)
        else:
            raise ValueError("Текст субтитров не помещается в кадр.")

        x = (width - text_width) // 2
        match style.position:
            case "top":
                y = margin_y + padding
            case "center":
                y = (height - text_height) // 2
            case "bottom":
                y = height - margin_y - padding - text_height
        if padding:
            opacity = round(255 * style.background_opacity)
            draw.rounded_rectangle(
                (x - padding, y - padding, x + text_width + padding, y + text_height + padding),
                radius=padding, fill=f"{style.background_color}{opacity:02x}",
            )
        draw.multiline_text(
            (x - left, y - top), wrapped, font=font, spacing=spacing, align="center",
            fill=style.text_color, stroke_width=stroke, stroke_fill=style.outline_color,
        )


def write_overlay(directory: Path, cues: list[Cue], renderer: CaptionRenderer) -> Path:
    events = defaultdict(dict)
    for index, cue in enumerate(cues):
        text = html.unescape(SRT_TAGS.sub("", cue.text)).strip()
        events[cue.start_ms][index] = text
        events[cue.end_ms][index] = None

    renderer.save(directory / "blank.png")
    manifest = directory / "overlay.ffconcat"
    with manifest.open("w", encoding="ascii") as output:
        output.write("ffconcat version 1.0\n")
        active = {}
        previous = 0
        for time, changes in sorted(events.items()):
            if time > previous:
                name = "blank.png"
                if caption := "\n".join(active[index] for index in sorted(active) if active[index]):
                    name = f"caption{previous}.png"
                    renderer.save(directory / name, caption)
                output.write(f"file '{name}'\noption framerate 1000\nduration {(time - previous) / 1000:.3f}\n")
            for index, caption in changes.items():
                if caption is None:
                    active.pop(index)
                else:
                    active[index] = caption
            previous = time
        output.write("file 'blank.png'\noption framerate 1000\n")
    return manifest


def burn_subtitles(path: Path, video: Video, cues: list[Cue], style: SubtitleStyle, output: Path) -> None:
    with TemporaryDirectory(prefix="subtitle-overlay-", dir=output.parent) as directory:
        manifest = write_overlay(Path(directory), cues, CaptionRenderer(video, style))
        graph = (f"[0:{video.stream_index}]scale={video.width}:{video.height},setsar=1[base];"
                 "[base][1:v]overlay[out]")
        run_media(
            [ffmpeg_binary(), "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", "-i", str(path),
             "-protocol_whitelist", "file,pipe", "-f", "concat", "-safe", "0", "-i", str(manifest),
             "-filter_complex", graph, "-map", "[out]", "-map", "0:a?", "-fps_mode", "passthrough",
             "-c:v", "libx264", "-enc_time_base", "filter", "-preset", "fast", "-crf", "18",
             "-pix_fmt", "yuv420p", "-c:a", "aac",
             "-b:a", "192k", "-movflags", "+faststart", "-n", str(output)],
            "Не удалось вшить субтитры через FFmpeg",
        )


def subtitle_video_file(
    video_path: str,
    language: str = DEFAULT_LANGUAGE,
    subtitles_path: str | None = None,
    render_video: bool = True,
    timing: SubtitleTiming | None = None,
    style: SubtitleStyle | None = None,
    output_dir: str | None = None,
) -> SubtitleResult:
    path = local_path(video_path)
    video = probe_video(path)
    timing = timing or SubtitleTiming()
    if subtitles_path is not None:
        cues, languages = read_srt(local_path(subtitles_path)), []
    elif video.has_audio:
        cues, languages = recognize_subtitles(path, language, timing)
    else:
        cues, languages = [], []
    cues = shift_cues(cues, round(timing.offset_seconds * 1000), video.duration_ms)
    render_video = bool(render_video and cues)

    root = local_path(output_dir) if output_dir is not None else OUTPUT_DIR
    root.mkdir(parents=True, exist_ok=True)
    destination = root / f"subtitles-{uuid4().hex}"
    with TemporaryDirectory(prefix=".subtitles-", dir=root) as temporary:
        staging = Path(temporary) / "result"
        staging.mkdir()
        write_srt(staging / "subtitles.srt", cues)
        if render_video:
            burn_subtitles(path, video, cues, style or SubtitleStyle(), staging / "video.mp4")
        os.rename(staging, destination)

    return {
        "subtitles_path": str(destination / "subtitles.srt"),
        "video_path": str(destination / "video.mp4") if render_video else None,
        "cue_count": len(cues),
        "duration_seconds": video.duration_ms / 1000,
        "languages": languages,
    }
