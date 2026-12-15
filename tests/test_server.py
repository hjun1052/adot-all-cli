"""Unit tests for adot_cli.server (OpenAI-compatible HTTP proxy)."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

from adot_cli.client import ChatResult
from adot_cli.server import (
    OpenAICompatServer,
    build_prompt_from_messages,
    extract_attachments_to_dir,
)


class TestPromptBuilder(unittest.TestCase):
    def test_single_user_message(self) -> None:
        p = build_prompt_from_messages([{"role": "user", "content": "안녕"}])
        self.assertEqual(p, "안녕")

    def test_multiturn_with_system(self) -> None:
        p = build_prompt_from_messages(
            [
                {"role": "system", "content": "간결하게 답해"},
                {"role": "user", "content": "1+1?"},
                {"role": "assistant", "content": "2"},
                {"role": "user", "content": "거기에 3 더하면?"},
            ]
        )
        self.assertIn("[시스템 지침]", p)
        self.assertIn("[이전 대화]", p)
        self.assertIn("거기에 3 더하면?", p)

    def test_existing_conversation_uses_latest_user(self) -> None:
        p = build_prompt_from_messages(
            [
                {"role": "user", "content": "첫 질문"},
                {"role": "assistant", "content": "첫 답변"},
                {"role": "user", "content": "후속 질문"},
            ],
            has_existing_conversation=True,
        )
        self.assertEqual(p, "후속 질문")


class TestOpenAICompatServer(unittest.TestCase):
    def setUp(self) -> None:
        self.fake_client = mock.MagicMock()
        self.fake_client.ensure_session.return_value = {"authenticated": False, "anonymous": True}
        self.fake_client.create_conversation.return_value = {"id": "conv-test-1"}

        def fake_chat(text, conversation_id=None, agent_id="b2c_core_agent", on_delta=None, **kwargs):
            if on_delta:
                on_delta("안녕 ")
                on_delta("세상!")
            return ChatResult(
                dialog_id="dlg-1",
                conversation_id=conversation_id or "conv-test-1",
                text="안녕 세상!",
                ended="done",
            )

        self.fake_client.chat.side_effect = fake_chat

        self.server = OpenAICompatServer(
            ("127.0.0.1", 0),
            api_key="test-secret",
            client_factory=lambda: self.fake_client,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_health_and_auth_check(self) -> None:
        with urllib.request.urlopen(self._url("/health")) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(json.loads(resp.read()), {"status": "ok"})

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self._url("/v1/models"))
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

    def test_models_list(self) -> None:
        req = urllib.request.Request(
            self._url("/v1/models"),
            headers={"Authorization": "Bearer test-secret"},
        )
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
            self.assertEqual(data["object"], "list")
            ids = [m["id"] for m in data["data"]]
            self.assertIn("adot-all", ids)

    def test_non_streaming_completion(self) -> None:
        body = json.dumps(
            {
                "model": "adot-all",
                "messages": [{"role": "user", "content": "인사해줘"}],
                "stream": False,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=body,
            headers={
                "Authorization": "Bearer test-secret",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("X-Adot-Conversation-Id"), "conv-test-1")
            data = json.loads(resp.read())
            self.assertEqual(data["object"], "chat.completion")
            self.assertEqual(data["choices"][0]["message"]["content"], "안녕 세상!")
            self.assertEqual(data["choices"][0]["finish_reason"], "stop")

    def test_streaming_completion(self) -> None:
        body = json.dumps(
            {
                "model": "adot-all",
                "messages": [{"role": "user", "content": "인사해줘"}],
                "stream": True,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=body,
            headers={
                "Authorization": "Bearer test-secret",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
            raw = resp.read().decode("utf-8")

        data_lines = [line[6:] for line in raw.splitlines() if line.startswith("data: ")]
        self.assertEqual(data_lines[-1], "[DONE]")
        chunks = [json.loads(x) for x in data_lines[:-1]]
        assembled = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
        self.assertEqual(assembled, "안녕 세상!")
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "stop")

    def test_auto_session_pinning_across_turns(self) -> None:
        calls = []

        def recording_chat(text, conversation_id=None, agent_id="b2c_core_agent", on_delta=None, **kwargs):
            calls.append((text, conversation_id))
            cid = conversation_id or "conv-auto-99"
            reply = f"reply:{text}"
            return ChatResult(dialog_id="d", conversation_id=cid, text=reply, ended="done")

        self.fake_client.chat.side_effect = recording_chat

        # Turn 1
        req1 = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=json.dumps(
                {"model": "adot-all", "messages": [{"role": "user", "content": "첫 질문"}]}
            ).encode("utf-8"),
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req1) as resp1:
            d1 = json.loads(resp1.read())
            self.assertEqual(resp1.headers.get("X-Adot-Conversation-Id"), "conv-auto-99")
            reply1 = d1["choices"][0]["message"]["content"]

        # Turn 2: no X-Adot-Conversation-Id header, standard OpenAI messages history
        req2 = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=json.dumps(
                {
                    "model": "adot-all",
                    "messages": [
                        {"role": "user", "content": "첫 질문"},
                        {"role": "assistant", "content": reply1},
                        {"role": "user", "content": "두 번째 질문"},
                    ],
                }
            ).encode("utf-8"),
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req2) as resp2:
            self.assertEqual(resp2.headers.get("X-Adot-Conversation-Id"), "conv-auto-99")

        # Turn 2 should reuse conv-auto-99 and send ONLY the new user message!
        self.assertEqual(calls[0], ("첫 질문", None))
        self.assertEqual(calls[1], ("두 번째 질문", "conv-auto-99"))

    def test_openai_image_and_file_attachments(self) -> None:
        import base64

        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
        pdf_b64 = base64.b64encode(b"%PDF-1.4 fake").decode("ascii")
        received_attachments = []

        def attach_chat(text, conversation_id=None, attachments=None, **kwargs):
            received_attachments.append([p.name for p in (attachments or [])])
            return ChatResult(dialog_id="d", conversation_id="conv-att", text="분석 완료", ended="done")

        self.fake_client.chat.side_effect = attach_chat

        body = {
            "model": "adot-all",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "이 파일들 분석해줘"},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png_b64}"}},
                        {
                            "type": "file",
                            "file": {"filename": "report.pdf", "file_data": f"data:application/pdf;base64,{pdf_b64}"},
                        },
                    ],
                }
            ],
        }
        req = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())
            self.assertEqual(data["choices"][0]["message"]["content"], "분석 완료")

        self.assertEqual(len(received_attachments), 1)
        self.assertEqual(len(received_attachments[0]), 2)
        self.assertTrue(received_attachments[0][0].endswith(".png"))
        self.assertEqual(received_attachments[0][1], "report.pdf")

    def test_streaming_include_usage_and_head_health(self) -> None:
        head_req = urllib.request.Request(self._url("/health"), method="HEAD")
        with urllib.request.urlopen(head_req) as resp:
            self.assertEqual(resp.status, 200)

        body = json.dumps(
            {
                "model": "adot-all",
                "messages": [{"role": "user", "content": "안녕"}],
                "stream": True,
                "stream_options": {"include_usage": True},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=body,
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode("utf-8")

        data_lines = [line[6:] for line in raw.splitlines() if line.startswith("data: ")]
        self.assertEqual(data_lines[-1], "[DONE]")
        usage_chunk = json.loads(data_lines[-2])
        self.assertEqual(usage_chunk["choices"], [])
        self.assertIn("usage", usage_chunk)
        self.assertGreater(usage_chunk["usage"]["total_tokens"], 0)

    def test_responses_endpoint_and_previous_response_id(self) -> None:
        calls = []

        def rec_chat(text, conversation_id=None, **kwargs):
            calls.append((text, conversation_id))
            return ChatResult(
                dialog_id="d",
                conversation_id=conversation_id or "conv-resp-1",
                text=f"ans:{text}",
                ended="done",
            )

        self.fake_client.chat.side_effect = rec_chat

        # Turn 1: /v1/responses non-streaming
        req1 = urllib.request.Request(
            self._url("/v1/responses"),
            data=json.dumps({"model": "adot-all", "input": "첫 번째", "instructions": "간결하게"}).encode("utf-8"),
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req1) as r1:
            d1 = json.loads(r1.read())
            self.assertEqual(d1["object"], "response")
            self.assertEqual(d1["status"], "completed")
            self.assertIn("ans:", d1["output_text"])
            resp_id_1 = d1["id"]

        # Turn 2: chain via previous_response_id (streaming)
        req2 = urllib.request.Request(
            self._url("/v1/responses"),
            data=json.dumps(
                {"model": "adot-all", "input": "두 번째", "previous_response_id": resp_id_1, "stream": True}
            ).encode("utf-8"),
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req2) as r2:
            raw = r2.read().decode("utf-8")

        self.assertIn("event: response.created", raw)
        self.assertIn("event: response.completed", raw)
        self.assertEqual(calls[1], ("두 번째", "conv-resp-1"))

    def test_harness_codeblock_to_write_tool_call_synthesizer(self) -> None:
        from adot_cli.server import parse_tool_calls

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "write",
                    "description": "Write file to disk",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["path", "content"],
                    },
                },
            }
        ]
        # Model ignored <tool_call> and outputted a normal python fenced block
        reply = "아래 코드를 작성했습니다.\n\n```python\ndef add(a, b):\n    return a + b\n```\n"
        tcs, rem = parse_tool_calls(reply, tools=tools, user_hint="calc.py 만들어줘")
        self.assertEqual(len(tcs), 1)
        self.assertEqual(tcs[0]["function"]["name"], "write")
        args = json.loads(tcs[0]["function"]["arguments"])
        self.assertEqual(args["path"], "calc.py")
        self.assertIn("def add(a, b):", args["content"])
        self.assertEqual(rem, "")

    def test_harness_bold_multi_file_and_bash_synthesis(self) -> None:
        from adot_cli.server import parse_tool_calls

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "write",
                    "description": "Write file",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Run shell command",
                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                },
            },
        ]
        reply = (
            "**calc.py**\n```python\ndef add(a, b):\n    return a + b\n```\n\n"
            "**test_calc.py**\n```python\nimport unittest\n```\n\n"
            "```bash\n$ python3 -m unittest -v\n```\n"
        )
        tcs, rem = parse_tool_calls(reply, tools=tools)
        self.assertEqual([tc["function"]["name"] for tc in tcs], ["write", "write", "bash"])
        self.assertEqual(json.loads(tcs[0]["function"]["arguments"])["path"], "calc.py")
        self.assertEqual(json.loads(tcs[1]["function"]["arguments"])["path"], "test_calc.py")
        self.assertEqual(json.loads(tcs[2]["function"]["arguments"])["command"], "python3 -m unittest -v")
        self.assertEqual(rem, "")

    def test_harness_edit_search_replace_and_minimal_diff_synthesis(self) -> None:
        from adot_cli.server import parse_tool_calls

        edit_only_tools = [
            {
                "type": "function",
                "function": {
                    "name": "edit",
                    "description": "Edit a file by replacing old_string with new_string",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "old_string": {"type": "string"},
                            "new_string": {"type": "string"},
                        },
                        "required": ["path", "old_string", "new_string"],
                    },
                },
            }
        ]

        # 1) Explicit SEARCH/REPLACE block
        sr_reply = (
            "**app.py**\n"
            "<<<<<<< SEARCH\n"
            "return x + 1\n"
            "=======\n"
            "return x + 2\n"
            ">>>>>>> REPLACE\n"
        )
        tcs, _ = parse_tool_calls(sr_reply, tools=edit_only_tools)
        self.assertEqual(len(tcs), 1)
        self.assertEqual(tcs[0]["function"]["name"], "edit")
        args = json.loads(tcs[0]["function"]["arguments"])
        self.assertEqual(args["path"], "app.py")
        self.assertEqual(args["old_string"], "return x + 1")
        self.assertEqual(args["new_string"], "return x + 2")

        # 2) Full code block with prior_files -> minimal diff edit synthesis
        prior = {"app.py": "def a():\n    return 1\n\ndef b():\n    return 2\n\ndef c():\n    return 3\n"}
        full_reply = "**app.py**\n```python\ndef a():\n    return 1\n\ndef b():\n    return 20\n\ndef c():\n    return 3\n```\n"
        tcs2, _ = parse_tool_calls(full_reply, tools=edit_only_tools, prior_files=prior)
        self.assertEqual(len(tcs2), 1)
        args2 = json.loads(tcs2[0]["function"]["arguments"])
        self.assertEqual(args2["path"], "app.py")
        self.assertIn("return 2", args2["old_string"])
        self.assertIn("return 20", args2["new_string"])
        # Verify applying the minimal patch yields exact target
        patched = prior["app.py"].replace(args2["old_string"], args2["new_string"], 1)
        self.assertIn("return 20", patched)
        self.assertNotIn("return 2\n", patched)

    def test_streaming_tool_calls_chunk_spec(self) -> None:
        self.fake_client.chat.side_effect = None
        self.fake_client.chat.return_value = ChatResult(
            dialog_id="d-st",
            conversation_id="conv-st",
            text='<tool_call>{"name": "bash", "arguments": {"command": "echo ok"}}</tool_call>',
            ended="done",
        )
        body = {
            "model": "adot-all",
            "stream": True,
            "messages": [{"role": "user", "content": "echo ok 실행해줘"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "description": "Run shell command",
                        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                    },
                }
            ],
        }
        req = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode("utf-8")

        # Accumulate OpenAI streaming deltas just like openai SDK / Cline / OpenCode
        acc_name = ""
        acc_args = ""
        finish_reason = None
        for line in raw.splitlines():
            if not line.startswith("data: "):
                continue
            payload = line[6:].strip()
            if payload == "[DONE]":
                break
            chunk = json.loads(payload)
            ch = chunk["choices"][0]
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
            delta = ch.get("delta") or {}
            for tc in delta.get("tool_calls") or []:
                fn = tc.get("function") or {}
                if fn.get("name"):
                    acc_name += fn["name"]
                if fn.get("arguments"):
                    acc_args += fn["arguments"]

        self.assertEqual(finish_reason, "tool_calls")
        self.assertEqual(acc_name, "bash")
        self.assertEqual(json.loads(acc_args), {"command": "echo ok"})

    def test_omp_regression_guards(self) -> None:
        from adot_cli.server import _dedupe_repetition, _FILENAME_HINT_RE, parse_tool_calls

        # 1) Korean particle directly attached to filename
        self.assertEqual(
            _FILENAME_HINT_RE.findall("현재 폴더의 ledger.py와 test_ledger.py를 확인해줘"),
            ["ledger.py", "test_ledger.py"],
        )

        # 2) Snippet-clobber guard & Python syntax guard
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "write",
                    "description": "Write file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}},
                },
            }
        ]
        prior = {"test_todo.py": "\n".join(f"line_{i} = {i}" for i in range(10))}
        # 1-line snippet must NOT clobber existing 10-line file
        tcs, _ = parse_tool_calls("**test_todo.py**\n```python\nfrom unittest.mock import patch\n```", tools=tools, prior_files=prior)
        self.assertEqual(tcs, [])
        # Broken Python syntax must NOT synthesize write
        tcs_bad, _ = parse_tool_calls("**broken.py**\n```python\ndef f(:\n    pass\n```", tools=tools)
        self.assertEqual(tcs_bad, [])

        # 3) allow_codeblock_synthesis=False stops post-OK bash loop
        bash_tools = [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object", "properties": {"command": {"type": "string"}}}}}]
        tcs_done, _ = parse_tool_calls("완료! ```bash\npython3 -m unittest -v\n```", tools=bash_tools, allow_codeblock_synthesis=False)
        self.assertEqual(tcs_done, [])

        # 4) Runaway repetition collapse
        loop_text = " ".join(["clear_lines 들여쓰기와 인덱스 순서를 고쳐서 실행 가능하게 다시 써볼게요."] * 8)
        deduped = _dedupe_repetition(loop_text)
        self.assertLess(len(deduped), len(loop_text) // 3)

        # 5) Path traversal & absolute path rejection in synthesized write/read tool calls
        tcs_trav, _ = parse_tool_calls("**../../evil.py**\n```python\nprint(1)\n```", tools=tools)
        self.assertEqual(tcs_trav, [])
        tcs_abs, _ = parse_tool_calls("**/etc/hosts.py**\n```python\nprint(1)\n```", tools=tools)
        self.assertEqual(tcs_abs, [])

    def test_auto_continue_stiches_truncated_code_and_synthesizes_write(self) -> None:
        from adot_cli.server import _has_unclosed_code_fence, _stitch_continuation

        part1 = "**app.py**\n```python\ndef add(a, b):\n    return a + b\n\ndef mul(a, b):"
        part2 = "이어서 작성할게요.\n```python\ndef mul(a, b):\n    return a * b\n```"

        self.assertTrue(_has_unclosed_code_fence(part1))
        stitched = _stitch_continuation(part1, part2)
        self.assertFalse(_has_unclosed_code_fence(stitched))
        # Overlap line 'def mul(a, b):' must appear only once!
        self.assertEqual(stitched.count("def mul(a, b):"), 1)
        self.assertIn("return a * b", stitched)

        # Edge case: mid-line truncation + short continuation ending with closing ```
        mid1 = '**b.py**\n```python\ndef hello():\n    msg = "hel'
        mid2 = 'lo world"\n    return msg\n```'
        stitched_mid = _stitch_continuation(mid1, mid2)
        self.assertFalse(_has_unclosed_code_fence(stitched_mid))
        mid_code = stitched_mid.split("```python\n", 1)[1].rsplit("```", 1)[0]
        compile(mid_code, "b.py", "exec")
        self.assertIn('msg = "hello world"', mid_code)

        # End-to-end via OpenAICompatServer: Turn 1 truncated -> automatic continue -> valid write tool_call
        calls = {"n": 0}

        def truncated_then_continue(text, conversation_id=None, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return ChatResult(dialog_id="d1", conversation_id="conv-cont-1", text=part1, ended="done")
            return ChatResult(dialog_id="d2", conversation_id="conv-cont-1", text=part2, ended="done")

        self.fake_client.chat.side_effect = truncated_then_continue
        body = {
            "model": "adot-all",
            "messages": [{"role": "user", "content": "app.py 만들어줘"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "write",
                        "description": "Write file",
                        "parameters": {
                            "type": "object",
                            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                            "required": ["path", "content"],
                        },
                    },
                }
            ],
        }
        req = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())

        self.assertEqual(calls["n"], 2)
        choice = data["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        tc = choice["message"]["tool_calls"][0]
        self.assertEqual(tc["function"]["name"], "write")
        args = json.loads(tc["function"]["arguments"])
        self.assertEqual(args["path"], "app.py")
        compile(args["content"], "app.py", "exec")
        self.assertEqual(args["content"].count("def mul(a, b):"), 1)

    def test_filenameless_creation_prompt_infers_filename_and_catches_refusal(self) -> None:
        from adot_cli.server import _is_capability_refusal, parse_tool_calls

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "write",
                    "description": "Write file",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}},
                },
            }
        ]
        bare_code = (
            "```python\n"
            "import pygame\n"
            "pygame.init()\n"
            "screen = pygame.display.set_mode((300, 600))\n"
            "running = True\n"
            "while running:\n"
            "    running = False\n"
            "pygame.quit()\n"
            "```\n"
        )
        # 1) Creation intent without explicit filename infers tetris.py
        calls, _ = parse_tool_calls(bare_code, tools=tools, user_hint="파이썬으로 테트리스 만들어서 띄워줘")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "write")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"])["path"], "tetris.py")

        # 2) Pure Q&A prompt must NOT synthesize a file write
        calls_qa, _ = parse_tool_calls(bare_code, tools=tools, user_hint="파이썬 pygame 기본 구조가 뭐야?")
        self.assertEqual(calls_qa, [])

        # 3) Refusal phrasing caught
        self.assertTrue(_is_capability_refusal("파이썬 테트리스 코드를 직접 파일로 만들거나 실행해 드리기는 어려워요."))

    def test_harness_raw_json_tool_call_fallback(self) -> None:
        from adot_cli.server import parse_tool_calls

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": "Run shell command",
                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                },
            }
        ]
        reply = '```json\n{"name": "bash", "arguments": {"command": "pytest -q"}}\n```'
        tcs, rem = parse_tool_calls(reply, tools=tools)
        self.assertEqual(len(tcs), 1)
        self.assertEqual(tcs[0]["function"]["name"], "bash")
        self.assertEqual(json.loads(tcs[0]["function"]["arguments"])["command"], "pytest -q")

    def test_harness_silent_refusal_repair_retry(self) -> None:
        attempts = {"n": 0}

        def refusal_then_code(text, conversation_id=None, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return ChatResult(
                    dialog_id="d1",
                    conversation_id="conv-repair-1",
                    text="죄송합니다. 저는 로컬 파일에 직접 접근할 수 없습니다.",
                    ended="done",
                )
            return ChatResult(
                dialog_id="d2",
                conversation_id="conv-repair-1",
                text='```python\nprint("hello")\n```',
                ended="done",
            )

        self.fake_client.chat.side_effect = refusal_then_code
        body = {
            "model": "adot-all",
            "messages": [{"role": "user", "content": "hello.py 만들어줘"}],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "write",
                        "description": "Write file",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "content": {"type": "string"},
                            },
                            "required": ["path", "content"],
                        },
                    },
                }
            ],
        }
        req = urllib.request.Request(
            self._url("/v1/chat/completions"),
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": "Bearer test-secret", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())

        self.assertEqual(attempts["n"], 2)
        choice = data["choices"][0]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        tc = choice["message"]["tool_calls"][0]
        self.assertEqual(tc["function"]["name"], "write")
        self.assertEqual(json.loads(tc["function"]["arguments"])["path"], "hello.py")


class TestServiceAndCurlParser(unittest.TestCase):
    def test_extract_cookie_from_curl_variants(self) -> None:
        from adot_cli.service import (
            build_launchd_plist,
            build_systemd_unit,
            build_windows_runner_cmd,
            extract_cookie_from_curl,
        )
        from pathlib import Path

        curl_h = (
            "curl 'https://all.adot.ai/api/me' \\\n"
            "  -H 'accept: application/json' \\\n"
            "  -H 'cookie: SESSION=abc-123; DEVICE_SERIAL_NUMBER=xyz'"
        )
        self.assertEqual(extract_cookie_from_curl(curl_h), "SESSION=abc-123; DEVICE_SERIAL_NUMBER=xyz")

        curl_b = "curl 'https://all.adot.ai/api/me' -b 'SESSION=def-456; DEVICE_SERIAL_NUMBER=uvw'"
        self.assertEqual(extract_cookie_from_curl(curl_b), "SESSION=def-456; DEVICE_SERIAL_NUMBER=uvw")

        # Windows Chrome "Copy as cURL (cmd)" format with ^ line continuations & ^" quotes
        curl_cmd = (
            'curl ^"https://all.adot.ai/api/me^" ^\r\n'
            '  -H ^"cookie: SESSION=win-789; DEVICE_SERIAL_NUMBER=wxyz^"'
        )
        self.assertEqual(extract_cookie_from_curl(curl_cmd), "SESSION=win-789; DEVICE_SERIAL_NUMBER=wxyz")

        plist = build_launchd_plist(Path("/usr/local/bin/adot"), port=9000, api_key="k1")
        self.assertEqual(plist["Label"], "com.adot-cli.serve")
        self.assertIn("9000", plist["ProgramArguments"])
        self.assertEqual(plist["EnvironmentVariables"]["ADOT_API_KEY"], "k1")

        unit = build_systemd_unit(Path("/usr/local/bin/adot"), port=9001, api_key="k2")
        self.assertIn("--port 9001", unit)
        self.assertIn('ADOT_API_KEY=k2', unit)
        self.assertIn("WantedBy=default.target", unit)

        win_cmd = build_windows_runner_cmd(Path("C:/adot/bin/adot"), port=9002, api_key="k3")
        self.assertIn("set PYTHONUTF8=1", win_cmd)
        self.assertIn("set ADOT_API_KEY=k3", win_cmd)
        self.assertIn("--port 9002", win_cmd)

    def test_cross_platform_config_dir_resolution(self) -> None:
        import os
        from pathlib import Path
        from adot_cli.client import get_default_config_dir

        with mock.patch.dict(os.environ, {"ADOT_CONFIG_DIR": "/tmp/custom-adot"}, clear=False):
            self.assertEqual(get_default_config_dir(), Path("/tmp/custom-adot"))

        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/tmp/xdg"}, clear=False):
            env_without_override = {k: v for k, v in os.environ.items() if k != "ADOT_CONFIG_DIR"}
            with mock.patch.dict(os.environ, env_without_override, clear=True), mock.patch(
                "adot_cli.client.sys.platform", "linux"
            ):
                self.assertEqual(get_default_config_dir(), Path("/tmp/xdg") / "adot-cli")

        with mock.patch.dict(os.environ, {"APPDATA": "/tmp/AppData/Roaming"}, clear=False):
            env_without_override = {k: v for k, v in os.environ.items() if k != "ADOT_CONFIG_DIR"}
            with mock.patch.dict(os.environ, env_without_override, clear=True), mock.patch(
                "adot_cli.client.sys.platform", "win32"
            ):
                self.assertEqual(get_default_config_dir(), Path("/tmp/AppData/Roaming") / "adot-cli")

    def test_updater_check_and_pull_on_local_bare_remote(self) -> None:
        import subprocess
        import tempfile
        from pathlib import Path
        from adot_cli.updater import check_for_updates, perform_update

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "remote.git"
            work_a = base / "work_a"
            work_b = base / "work_b"

            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(remote), str(work_a)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work_a), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(work_a), "config", "user.name", "Test"], check=True)
            (work_a / "hello.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work_a), "add", "."], check=True)
            subprocess.run(["git", "-C", str(work_a), "commit", "-m", "v1"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work_a), "push", "-u", "origin", "main"], check=True, capture_output=True)

            # Clone work_b at v1
            subprocess.run(["git", "clone", str(remote), str(work_b)], check=True, capture_output=True)

            # Push v2 from work_a
            (work_a / "hello.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work_a), "add", "."], check=True)
            subprocess.run(["git", "-C", str(work_a), "commit", "-m", "feat: v2 update"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work_a), "push", "origin", "main"], check=True, capture_output=True)

            # Check for updates in work_b
            chk = check_for_updates(repo_root=work_b, branch="main")
            self.assertTrue(chk.update_available)
            self.assertEqual(chk.behind_count, 1)
            self.assertEqual(chk.latest_message, "feat: v2 update")

            # Perform update in work_b
            res = perform_update(repo_root=work_b, branch="main")
            self.assertTrue(res["updated"])
            self.assertEqual((work_b / "hello.txt").read_text(encoding="utf-8"), "v2\n")

            # Second check should report up to date
            chk2 = check_for_updates(repo_root=work_b, branch="main")
            self.assertFalse(chk2.update_available)


if __name__ == "__main__":
    unittest.main()
