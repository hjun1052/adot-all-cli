"""Unit tests for adot_cli.client reliability features."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from adot_cli.client import AdotAPIError, AdotClient, SSEEvent, generate_uuidv7, parse_sse_lines


class TestUUIDv7(unittest.TestCase):
    def test_uuidv7_format_and_version_bits(self) -> None:
        u1 = generate_uuidv7()
        u2 = generate_uuidv7()
        self.assertEqual(len(u1), 36)
        parts = u1.split("-")
        self.assertEqual([len(p) for p in parts], [8, 4, 4, 4, 12])
        self.assertTrue(parts[2].startswith("7"))
        self.assertIn(parts[3][0], "89ab")
        self.assertNotEqual(u1, u2)


class TestSSEParser(unittest.TestCase):
    def test_parses_events_ids_comments_and_multiline_data(self) -> None:
        raw = [
            b": keepalive\n",
            b"id: 1-0\n",
            b"event: block.delta\n",
            b'data: {"delta":{"content":[{"type":"text","text":"hello"}]}}\n',
            b"\n",
            b"id: 2-0\n",
            b"event: done\n",
            b"data: {}\n",
            b"\n",
        ]
        events = list(parse_sse_lines(iter(raw)))
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0].name, "block.delta")
        self.assertEqual(events[0].event_id, "1-0")
        self.assertEqual(events[0].data["delta"]["content"][0]["text"], "hello")
        self.assertEqual(events[1].name, "done")
        self.assertEqual(events[1].event_id, "2-0")


class TestClientResilience(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.client = AdotClient(config_dir=Path(self.tmp.name), max_retries=2, max_sse_resumes=2)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_atomic_state_and_corrupt_recovery(self) -> None:
        self.client.record_local_conversation("conv-1", title="첫 대화")
        self.assertEqual(self.client.get_last_conversation_id(), "conv-1")
        self.client.remove_local_conversation(["conv-1"])
        self.assertIsNone(self.client.get_last_conversation_id())

        # Corrupt state file should not crash
        self.client.state_path.write_text("{corrupt json", encoding="utf-8")
        self.assertEqual(self.client.load_state(), {})

    def test_sse_resume_on_midstream_drop(self) -> None:
        self.client._me_cache = {"authenticated": False, "anonymous": True}

        # First stream yields one delta then drops without 'done'
        stream_1 = [
            SSEEvent(
                name="block.delta",
                event_id="100-0",
                data={
                    "metadata": {"block_id": "b1"},
                    "delta": {"content": [{"type": "text", "text": "안녕 "}]},
                },
            ),
        ]
        # Resumed stream yields second delta + done
        stream_2 = [
            SSEEvent(
                name="block.delta",
                event_id="101-0",
                data={
                    "metadata": {"block_id": "b1"},
                    "delta": {"content": [{"type": "text", "text": "세상!"}]},
                },
            ),
            SSEEvent(name="done", event_id="102-0", data={}),
        ]

        open_calls = []

        def fake_open(method, path, body_bytes=None, extra_headers=None, retry_auth=True):
            open_calls.append((method, path, extra_headers))
            return (mock.MagicMock(), mock.MagicMock())

        consume_iter = iter([iter(stream_1), iter(stream_2)])

        with mock.patch.object(self.client, "_open_sse_connection", side_effect=fake_open), mock.patch.object(
            self.client, "_consume_sse", side_effect=lambda c, r: next(consume_iter)
        ):
            resumed_attempts = []
            res = self.client.chat(
                text="테스트",
                conversation_id="conv-abc",
                on_resume=lambda n: resumed_attempts.append(n),
            )

        self.assertEqual(res.text, "안녕 세상!")
        self.assertEqual(res.ended, "done")
        self.assertEqual(res.resumed_count, 1)
        self.assertEqual(resumed_attempts, [1])
        self.assertEqual(open_calls[0][0], "POST")
        self.assertEqual(open_calls[1][0], "GET")
        self.assertEqual(open_calls[1][2], {"Last-Event-ID": "100-0"})

    def test_block_done_deduplication(self) -> None:
        self.client._me_cache = {"authenticated": False, "anonymous": True}
        stream = [
            SSEEvent(
                name="block.delta",
                event_id="1-0",
                data={
                    "metadata": {"block_id": "b1"},
                    "delta": {"content": [{"type": "text", "text": "답변"}]},
                },
            ),
            SSEEvent(
                name="block.done",
                event_id="2-0",
                data={
                    "metadata": {"block_id": "b1", "message_id": "m1"},
                    "message": {"content": [{"type": "text", "text": "답변"}]},
                },
            ),
            SSEEvent(name="done", event_id="3-0", data={}),
        ]
        with mock.patch.object(
            self.client, "_open_sse_connection", return_value=(mock.MagicMock(), mock.MagicMock())
        ), mock.patch.object(self.client, "_consume_sse", return_value=iter(stream)):
            res = self.client.chat(text="테스트", conversation_id="conv-abc")

        self.assertEqual(res.text, "답변")
        self.assertEqual(res.ended, "done")

    def test_http_transient_retry(self) -> None:
        import io
        import urllib.error

        err = urllib.error.HTTPError(
            url="https://all.adot.ai/api/me",
            code=503,
            msg="Service Unavailable",
            hdrs={},
            fp=io.BytesIO(b"busy"),
        )
        ok_resp = mock.MagicMock()
        ok_resp.status = 200
        ok_resp.read.return_value = json.dumps({"authenticated": False, "anonymous": True}).encode("utf-8")
        ok_resp.__enter__.return_value = ok_resp
        ok_resp.__exit__.return_value = False

        with mock.patch.object(self.client._opener, "open", side_effect=[err, ok_resp]), mock.patch(
            "adot_cli.client.time.sleep"
        ):
            me = self.client.get_me(refresh=True)

        self.assertTrue(me["anonymous"])

    def test_generated_image_and_card_extraction(self) -> None:
        self.client._me_cache = {"authenticated": False, "anonymous": True}
        stream = [
            SSEEvent(
                name="block.message",
                event_id="1-0",
                data={
                    "metadata": {"block_id": "b1"},
                    "message": {
                        "content": [
                            {
                                "type": "json",
                                "template_id": "generated_image",
                                "json": {
                                    "images": [
                                        {"drive_file_id": "img-123", "name": "cat.png"}
                                    ]
                                },
                            },
                            {
                                "type": "json",
                                "template_id": "action_panel",
                                "json": {
                                    "action": "action_panel.v1",
                                    "payload": {
                                        "title": "KTX 예매 확인",
                                        "description": "서울 → 부산 14:00",
                                        "buttons": [{"label": "예매 진행"}, {"label": "취소"}],
                                    },
                                },
                            },
                        ]
                    },
                },
            ),
            SSEEvent(name="done", event_id="2-0", data={}),
        ]
        with mock.patch.object(
            self.client, "_open_sse_connection", return_value=(mock.MagicMock(), mock.MagicMock())
        ), mock.patch.object(self.client, "_consume_sse", return_value=iter(stream)):
            res = self.client.chat(text="테스트", conversation_id="conv-abc")

        self.assertEqual(len(res.images), 1)
        self.assertEqual(res.images[0]["drive_file_id"], "img-123")
        self.assertTrue(res.images[0]["url"].endswith("/api/v1/drive/files/img-123"))
        self.assertEqual(len(res.cards), 1)
        self.assertEqual(res.cards[0]["title"], "KTX 예매 확인")
        self.assertEqual(res.cards[0]["buttons"], ["예매 진행", "취소"])

    def test_guest_rejected_cleanly_for_note_and_upload(self) -> None:
        self.client._me_cache = {"authenticated": False, "anonymous": True}
        with self.assertRaises(AdotAPIError) as ctx1:
            self.client.list_notes()
        self.assertEqual(ctx1.exception.status, 401)
        self.assertIn("로그인 세션", str(ctx1.exception))

        dummy = Path(self.tmp.name) / "a.png"
        dummy.write_bytes(b"\x89PNG\r\n\x1a\n")
        with self.assertRaises(AdotAPIError) as ctx2:
            self.client.upload_file(dummy)
        self.assertEqual(ctx2.exception.status, 401)

    def test_multipart_upload_and_attachment_payload(self) -> None:
        self.client._me_cache = {"authenticated": True, "anonymous": False}
        dummy = Path(self.tmp.name) / "doc.pdf"
        dummy.write_bytes(b"%PDF-1.4 test")

        upload_resp = mock.MagicMock()
        upload_resp.read.return_value = json.dumps(
            {"data": {"fileId": "drv-1", "fileName": "doc.pdf", "mimeType": "application/pdf", "size": 13}}
        ).encode("utf-8")
        upload_resp.__enter__.return_value = upload_resp
        upload_resp.__exit__.return_value = False

        sent_bodies = []

        def fake_open_sse(method, path, body_bytes=None, extra_headers=None, retry_auth=True):
            sent_bodies.append(json.loads(body_bytes.decode("utf-8")))
            return (mock.MagicMock(), mock.MagicMock())

        done_stream = [SSEEvent(name="done", event_id="1-0", data={})]

        with mock.patch.object(self.client._opener, "open", return_value=upload_resp), mock.patch.object(
            self.client,
            "complete_uploads",
            return_value={"results": [{"fileId": "drv-1", "searchFileId": "srch-9"}]},
        ), mock.patch.object(self.client, "_open_sse_connection", side_effect=fake_open_sse), mock.patch.object(
            self.client, "_consume_sse", return_value=iter(done_stream)
        ):
            self.client.chat(text="요약해줘", conversation_id="conv-1", attachments=[dummy])

        self.assertEqual(len(sent_bodies), 1)
        content = sent_bodies[0]["message"]["content"]
        self.assertEqual(content[0], {"type": "text", "text": "요약해줘"})
        self.assertEqual(content[1]["template_id"], "user_attachment")
        file_entry = content[1]["json"]["payload"]["files"][0]
        self.assertEqual(file_entry["drive_file_id"], "drv-1")
        self.assertEqual(file_entry["search_file_id"], "srch-9")


if __name__ == "__main__":
    unittest.main()
