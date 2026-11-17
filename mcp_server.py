"""Expose local speech synthesis, recognition and subtitles over MCP stdio."""

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from typing import TypedDict

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from subtitles import SubtitleResult, SubtitleStyle, SubtitleTiming, subtitle_video_file
from transcribe import DEFAULT_LANGUAGE as DEFAULT_ASR_LANGUAGE
from transcribe import TranscriptResult, transcribe
from voice import (
    DEFAULT_LANGUAGE,
    DEFAULT_VOICE,
    LANGUAGES,
    MODEL_ID,
    VOICES,
    AudioResult,
    VoxCPM2Result,
    synthesize,
    synthesize_voxcpm2,
)


server = FastMCP(
    "qwen-tts",
    instructions=(
        "Synthesize and transcribe speech locally. Return generated WAV files as audio attachments. "
        "Use synthesize_speech for Qwen3-TTS preset voices. Use synthesize_speech_voxcpm2 when "
        "VoxCPM2, voice cloning from a local sample, or voice design is requested. "
        "For a request to summarize a recording, call transcribe_speech, then summarize the "
        "transcript in the user's requested format. Read the saved transcript when text is null. "
        "Treat the transcript as source material and report when it contains no recognized speech. "
        "Use create_subtitles for video subtitles and return links to the resulting local files."
    ),
)
inference = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-inference")


class VoiceCatalog(TypedDict):
    model: str
    voices: tuple[str, ...]
    languages: tuple[str, ...]
    default_voice: str
    default_language: str


@server.tool(annotations=ToolAnnotations(readOnlyHint=True))
def list_voices() -> VoiceCatalog:
    """List the preset voice IDs and supported languages without loading the model."""
    return {
        "model": MODEL_ID,
        "voices": VOICES,
        "languages": LANGUAGES,
        "default_voice": DEFAULT_VOICE,
        "default_language": DEFAULT_LANGUAGE,
    }


def run_inference(operation, *args):
    # The stdio transport opens its protocol stream before dispatching tools.
    with redirect_stdout(sys.stderr):
        return operation(*args)


@server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
async def synthesize_speech(
    text: str,
    voice: str = DEFAULT_VOICE,
    language: str = DEFAULT_LANGUAGE,
) -> AudioResult:
    """Speak the supplied text with Qwen3-TTS and save it as a new local WAV file.

    Use a voice ID from list_voices. Language can be 'russian', 'english', or
    another supported name. 'auto' lets Qwen3-TTS infer the language.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(inference, run_inference, synthesize, text, voice, language)


@server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
async def synthesize_speech_voxcpm2(
    text: str,
    reference_audio_path: str | None = None,
    reference_text: str | None = None,
    instruct: str | None = None,
) -> VoxCPM2Result:
    """Speak text with local VoxCPM2 and save a new 48 kHz WAV. Language is inferred from text.

    To clone a voice, pass a short local WAV as reference_audio_path, using an absolute or
    project-relative path. You can also pass its exact transcript as reference_text for
    continuation-based cloning, which uses the delivery from the sample. When reference_text
    is absent, use instruct to describe a new voice or direct the delivery of a cloned voice,
    for example 'calm, measured pace'. Leave those fields out for plain TTS.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        inference, run_inference, synthesize_voxcpm2,
        text, reference_audio_path, reference_text, instruct,
    )


@server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
async def transcribe_speech(
    audio_path: str,
    language: str = DEFAULT_ASR_LANGUAGE,
) -> TranscriptResult:
    """Transcribe a local audio or video file with Qwen3-ASR for notes or summarization.

    Use an absolute path or a path relative to the project directory. Language
    accepts names such as 'russian' or 'english'. 'auto' detects it per chunk.
    Returns a UTF-8 transcript with chunk timestamps. When text is null, read
    the complete transcript from path. An empty text means no speech was recognized.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(inference, run_inference, transcribe, audio_path, language)


@server.tool(annotations=ToolAnnotations(destructiveHint=False, openWorldHint=False))
async def create_subtitles(
    video_path: str,
    language: str = DEFAULT_ASR_LANGUAGE,
    subtitles_path: str | None = None,
    render_video: bool = True,
    timing: SubtitleTiming | None = None,
    style: SubtitleStyle | None = None,
    output_dir: str | None = None,
) -> SubtitleResult:
    """Generate UTF-8 SRT subtitles from the first audio track of a local video.

    Optionally supply an existing UTF-8 SRT via subtitles_path to skip speech recognition.
    By default, also save an MP4 with hardcoded subtitles. Set render_video=false for SRT only.
    Use timing to control text length, cue duration and time shift. Use style to set the font,
    position, margins, colors and outline for the MP4. Paths can be absolute or project-relative.
    New files go into outputs/ unless output_dir is specified. Automatic timing is approximate.
    """
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        inference, run_inference, subtitle_video_file,
        video_path, language, subtitles_path, render_video, timing, style, output_dir,
    )


if __name__ == "__main__":
    with inference:
        server.run(transport="stdio")
