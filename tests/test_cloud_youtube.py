import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import youtube_uploader as uploader


class CloudYouTubeTests(unittest.TestCase):
    def test_managed_oauth_file_precedes_local_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            credentials = Path(tmp) / "client_secret.json"
            credentials.write_text("{}", encoding="utf-8")
            callback = "https://studio.example/api/youtube/oauth/callback"
            with patch.dict(os.environ, {"STUDIO_YOUTUBE_OAUTH_FILE": str(credentials)}):
                with patch.object(uploader.Flow, "from_client_secrets_file") as flow:
                    self.assertTrue(uploader.has_oauth_credentials())
                    uploader.get_oauth_flow(callback)
                    flow.assert_called_once_with(
                        str(credentials), scopes=uploader.SCOPES, redirect_uri=callback
                    )

    def test_managed_oauth_file_missing_fails_without_using_local_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            with patch.dict(os.environ, {"STUDIO_YOUTUBE_OAUTH_FILE": str(missing)}):
                self.assertFalse(uploader.has_oauth_credentials())
                with self.assertRaisesRegex(ValueError, "OAuth"):
                    uploader.get_oauth_flow("https://studio.example/callback")

    def test_cloud_rejects_wrong_channel_before_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "test.mp4"
            video.write_bytes(b"example")
            yt = MagicMock()
            yt.channels().list().execute.return_value = {"items": [{"id": "other-channel"}]}
            with patch.dict(os.environ, {"STUDIO_YOUTUBE_CHANNEL_ID": "expected-channel"}):
                with patch.object(uploader, "get_youtube_service", return_value=yt):
                    with self.assertRaisesRegex(RuntimeError, "채널"):
                        uploader.upload_video_to_youtube(str(video), "Test")
            yt.videos().insert.assert_not_called()

    @patch.object(uploader, "MediaFileUpload")
    def test_upload_result_uses_privacy_read_from_youtube(self, _media):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "test.mp4"
            video.write_bytes(b"example")
            yt = MagicMock()
            yt.channels().list().execute.return_value = {"items": [{"id": "expected-channel"}]}
            mocked_result = yt.videos().insert().next_chunk
            mocked_result.return_value = (None, {
                "id": "sample-video",
                "status": {"privacyStatus": "private"},
            })
            with patch.dict(os.environ, {"STUDIO_YOUTUBE_CHANNEL_ID": "expected-channel"}):
                with patch.object(uploader, "get_youtube_service", return_value=yt):
                    with patch.object(uploader, "get_youtube_config", return_value={}):
                        result = uploader.upload_video_to_youtube(str(video), "Test", privacy="unlisted")
            self.assertEqual(result["privacy"], "private")
            self.assertEqual(result["requested_privacy"], "unlisted")
            self.assertEqual(result["video_id"], "sample-video")
