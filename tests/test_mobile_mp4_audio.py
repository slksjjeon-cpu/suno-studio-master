import asyncio
import base64
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import app as studio

FFMPEG = os.environ.get("STUDIO_FFMPEG_PATH") or shutil.which("ffmpeg")
FFPROBE = (str(Path(FFMPEG).with_name("ffprobe.exe" if os.name == "nt" else "ffprobe"))
           if FFMPEG else None)


@unittest.skipUnless(FFMPEG and FFPROBE and Path(FFPROBE).is_file(), "FFmpeg and ffprobe required")
class MobileMP4AudioTests(unittest.TestCase):
    def test_completed_master_mp4_has_compatible_audible_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            cover = io.BytesIO()
            Image.new("RGB", (320, 180), "#20303f").save(cover, format="PNG")
            encoded_cover = base64.b64encode(cover.getvalue()).decode("ascii")
            for extension, encoder in (("wav", "pcm_s24le"), ("mp3", "libmp3lame")):
                with self.subTest(source=extension):
                    source = output / f"full_master.{extension}"
                    subprocess.run([FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                                    "sine=frequency=997:duration=2", "-c:a", encoder, str(source)], check=True)
                    request = studio.ExportMp4Request(audio_url=f"/outputs/{source.name}",
                                                      title=f"Master {extension}", image_base64=encoded_cover)
                    with patch.object(studio, "resolve_media_path", return_value=str(source)), \
                         patch.object(studio, "OUTPUTS_DIR", str(output)):
                        answer = asyncio.run(studio.export_mp4_endpoint(request))
                    mp4 = output / answer["filename"]
                    result = subprocess.check_output([FFPROBE, "-v", "error",
                                                      "-show_streams", "-of", "json", str(mp4)])
                    streams = {stream["codec_type"]: stream for stream in json.loads(result)["streams"]}
                    self.assertEqual(streams["video"]["codec_name"], "h264")
                    self.assertEqual(streams["audio"]["codec_name"], "aac")
                    self.assertEqual(streams["audio"]["profile"], "LC")
                    self.assertEqual(streams["audio"]["sample_rate"], "48000")
                    self.assertEqual(streams["audio"]["channels"], 2)
                    audio = subprocess.check_output([FFMPEG, "-v", "error", "-i", str(mp4),
                                                     "-map", "0:a:0", "-f", "s16le", "-"])
                    self.assertGreater(len(audio), 48000)
                    self.assertNotEqual(set(audio), {0})
