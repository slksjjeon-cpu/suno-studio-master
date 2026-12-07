import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.mobile_suno import MobileSuno, parse_mcp_result, source_id

SOURCE = "11111111-aaaa-4111-8111-111111111111"
FIRST = "22222222-aaaa-4222-8222-222222222222"
SECOND = "33333333-aaaa-4333-8333-333333333333"


class MobileSunoTests(unittest.TestCase):
    def test_source_requires_suno_song_url(self):
        self.assertEqual(source_id("https://suno.com/song/" + SOURCE), SOURCE)
        for bad in ("https://example.com/song/" + SOURCE, "https://suno.com/playlist/" + SOURCE):
            with self.assertRaises(ValueError):
                source_id(bad)

    def test_mcp_payload_accepts_structured_or_json_content(self):
        data = {"id": FIRST}
        self.assertEqual(parse_mcp_result({"structuredContent": data}), data)
        self.assertEqual(parse_mcp_result({"content": [{"type": "text", "text": json.dumps(data)}]}), data)
        with self.assertRaises(RuntimeError):
            parse_mcp_result({"isError": True, "content": [{"type": "text", "text": "bad"}]})

    def test_oauth_state_can_only_be_used_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = MobileSuno(Path(tmp), "https://studio.example", "test-client")
            state, verifier = service.new_state()
            self.assertIsNone(service.consume_state("unknown"))
            self.assertEqual(service.consume_state(state), verifier)
            self.assertIsNone(service.consume_state(state))

    def test_one_genre_two_covers_and_verified_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = MobileSuno(Path(tmp), "https://studio.example", "test-client")
            job, created = service.new_job("fixed-request", SOURCE, "Showa jazz", "test lyrics")
            self.assertTrue(created)
            self.assertFalse(service.new_job("fixed-request", SOURCE, "Showa jazz", "test lyrics")[1])
            calls = []

            def suno(name, args):
                calls.append((name, args))
                if name == "audio-covers-create":
                    return {"id": FIRST if sum(tool == name for tool, _ in calls) == 1 else SECOND}
                return {"id": args["id"], "status": "complete"}

            def start_batch(urls, authorized_audio):
                self.assertEqual(set(authorized_audio), set(urls))
                self.assertEqual(urls, [f"https://suno.com/song/{FIRST}", f"https://suno.com/song/{SECOND}"])
                return "batch_abc"

            def status_batch(batch_id):
                self.assertEqual(batch_id, "batch_abc")
                return {"status": "completed", "items": [
                    {"index": 0, "youtube_id": "videoA", "youtube_url": "https://youtu.be/videoA", "youtube_privacy": "unlisted"},
                    {"index": 1, "youtube_id": "videoB", "youtube_url": "https://youtu.be/videoB", "youtube_privacy": "private"},
                ]}

            with patch.object(service, "call", side_effect=suno), patch.object(
                service, "_audio_download", return_value="https://cdn1.suno.ai/example.mp3"
            ), patch.object(service, "_download_file"):
                service.run_job(job["id"], start_batch, status_batch)
            covers = [args for name, args in calls if name == "audio-covers-create"]
            self.assertEqual([a["style"] for a in covers], ["Showa jazz", "Showa jazz"])
            self.assertEqual([a["lyrics"] for a in covers], ["test lyrics", "test lyrics"])
            self.assertEqual(len({a["idempotency_key"] for a in covers}), 2)
            result = service.job(job["id"])
            self.assertEqual(result["status"], "review")
            self.assertEqual([i["youtube_privacy"] for i in result["outputs"]], ["unlisted", "private"])
            self.assertEqual(result["outputs"][1]["youtube_id"], "videoB")

    def test_download_credit_is_never_confirmed_without_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = MobileSuno(Path(tmp), "https://studio.example", "test-client")
            with patch.object(service, "call", return_value={"status": "requires_credit"}) as call:
                self.assertIsNone(service._audio_download(FIRST, approved=False))
                call.assert_called_once_with("audio-download", {"id": FIRST, "format": "mp3"})
            with patch.object(service, "call", side_effect=[
                {"status": "requires_credit"}, {"url": "https://cdn1.suno.ai/example.mp3"}
            ]) as call, patch("core.mobile_suno.time.sleep"):
                self.assertEqual(service._audio_download(FIRST, approved=True), "https://cdn1.suno.ai/example.mp3")
                self.assertTrue(call.call_args.args[1]["confirm"])
