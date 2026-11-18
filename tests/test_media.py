import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from billing import InputError
from bot_media import make_subtitles
from voice import DurationExceeded, write_wav


class DurationLimits(unittest.TestCase):
    def test_wav_limit_includes_pauses_and_drops_partial_file(self):
        import numpy as np

        def generate(_):
            yield SimpleNamespace(audio=np.ones(400, dtype=np.float32))

        with TemporaryDirectory() as directory:
            path = Path(directory) / "test.wav"
            with self.assertRaises(DurationExceeded):
                write_wav(path, 1000, ["one", "two"], generate, 979)
            self.assertFalse(path.exists())
            result = write_wav(path, 1000, ["one", "two"], generate, 980)
            self.assertEqual(result["duration_seconds"], 0.98)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    def test_full_video_duration_checked_before_asr(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            video = folder / "input.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=16x16:d=1",
                            "-f", "lavfi", "-i", "anullsrc=r=8000", "-t", "31", "-c:v", "mpeg4",
                            "-c:a", "aac", str(video)], check=True)
            with patch("subtitles.subtitle_video_file") as recognize:
                with self.assertRaises(InputError):
                    make_subtitles(video, folder, 30_000)
                recognize.assert_not_called()
