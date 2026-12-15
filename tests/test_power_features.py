"""Unit tests for MCP server, OpenAI tool calling/JSON mode, dashboard, presets, and @file mentions."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from adot_cli.cli import (
    expand_file_mentions,
    load_presets,
    remove_custom_preset,
    save_custom_preset,
)
from adot_cli.client import ChatResult
from adot_cli.mcp_server import AdotMCPServer
from adot_cli.server import OpenAICompatServer, clean_json_output, parse_tool_calls


class TestMCPServer(unittest.TestCase):
    def test_mcp_initialize_list_and_call(self) -> None:
        fake_client = mock.MagicMock()
        fake_client.chat.return_value = ChatResult(
            dialog_id="dlg-1",
            conversation_id="conv-mcp-1",
            text="서울은 맑아요.",
            ended="done",
            sources=[{"title": "기상청", "url": "https://weather.go.kr"}],
        )

        srv = AdotMCPServer(client=fake_client)
        in_lines = "\n".join(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "adot_chat", "arguments": {"prompt": "서울 날씨"}},
                    }
                ),
            ]
        ) + "\n"
        out_buf = io.StringIO()
        srv.serve_stdio(in_stream=io.StringIO(in_lines), out_stream=out_buf)

        responses = [json.loads(line) for line in out_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(responses), 3)  # notification produces no response
        self.assertEqual(responses[0]["id"], 1)
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "adot-all-cli")
        tool_names = [t["name"] for t in responses[1]["result"]["tools"]]
        self.assertIn("adot_chat", tool_names)
        self.assertIn("adot_note_search", tool_names)
        self.assertFalse(responses[2]["result"]["isError"])
        payload = json.loads(responses[2]["result"]["content"][0]["text"])
        self.assertEqual(payload["text"], "서울은 맑아요.")
        self.assertEqual(payload["conversation_id"], "conv-mcp-1")

    def test_mcp_client_auto_install_and_uninstall_preserves_existing(self) -> None:
        from adot_cli.mcp_server import (
            get_mcp_install_status,
            install_mcp_clients,
            uninstall_mcp_clients,
        )

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            # Pre-seed Cursor JSON and Codex TOML with existing configs
            cursor_cfg = fake_home / ".cursor" / "mcp.json"
            cursor_cfg.parent.mkdir(parents=True)
            cursor_cfg.write_text(
                json.dumps({"mcpServers": {"existing": {"command": "foo", "args": []}}}),
                encoding="utf-8",
            )

            codex_cfg = fake_home / ".codex" / "config.toml"
            codex_cfg.parent.mkdir(parents=True)
            codex_cfg.write_text('[mcp_servers.other]\ncommand = "bar"\n', encoding="utf-8")

            # Auto-detect should install into cursor & codex only
            res = install_mcp_clients(command="/usr/local/bin/adot", home=fake_home)
            installed_ids = {r[0] for r in res if r[2]}
            self.assertEqual(installed_ids, {"cursor", "codex"})

            # Existing entries must remain intact
            cursor_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
            self.assertIn("existing", cursor_data["mcpServers"])
            self.assertEqual(cursor_data["mcpServers"]["adot-all"]["command"], "/usr/local/bin/adot")

            codex_text = codex_cfg.read_text(encoding="utf-8")
            self.assertIn("[mcp_servers.other]", codex_text)
            self.assertIn("[mcp_servers.adot-all]", codex_text)

            status_map = {s["id"]: s for s in get_mcp_install_status(home=fake_home)}
            self.assertTrue(status_map["cursor"]["installed"])
            self.assertTrue(status_map["codex"]["installed"])
            self.assertFalse(status_map["antigravity"]["installed"])

            # Uninstall removes only adot-all
            un = uninstall_mcp_clients(home=fake_home)
            self.assertEqual({r[0] for r in un if r[2]}, {"cursor", "codex"})
            self.assertIn("existing", json.loads(cursor_cfg.read_text(encoding="utf-8"))["mcpServers"])
            self.assertNotIn("adot-all", json.loads(cursor_cfg.read_text(encoding="utf-8"))["mcpServers"])
            self.assertIn("[mcp_servers.other]", codex_cfg.read_text(encoding="utf-8"))
            self.assertNotIn("[mcp_servers.adot-all]", codex_cfg.read_text(encoding="utf-8"))


class TestToolCallingJsonModeAndDashboard(unittest.TestCase):
    def test_parse_tool_calls_and_clean_json(self) -> None:
        raw = '<tool_call>{"name": "get_weather", "arguments": {"city": "Seoul"}}</tool_call>'
        calls, remaining = parse_tool_calls(raw)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "get_weather")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"city": "Seoul"})
        self.assertEqual(remaining, "")

        fenced = '```json\n{"ok": true, "n": 42}\n```'
        self.assertEqual(clean_json_output(fenced), '{"ok": true, "n": 42}')

    def test_server_tool_calling_json_mode_and_ui(self) -> None:
        fake_client = mock.MagicMock()
        fake_client._me_cache = {"authenticated": False, "anonymous": True}
        fake_client.ensure_session.return_value = {"authenticated": False, "anonymous": True}
        fake_client.create_conversation.return_value = {"id": "conv-tc"}

        srv = OpenAICompatServer(("127.0.0.1", 0), client_factory=lambda: fake_client)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # 1. Dashboard /ui and /api/stats
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/ui") as r:
                self.assertEqual(r.status, 200)
                self.assertIn("adot-all-cli Local Gateway", r.read().decode("utf-8"))

            # 2. Tool calling (non-streaming)
            fake_client.chat.return_value = ChatResult(
                dialog_id="d1",
                conversation_id="conv-tc",
                text='<tool_call>{"name": "calc", "arguments": {"x": 2, "y": 3}}</tool_call>',
                ended="done",
            )
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "adot-all",
                        "messages": [{"role": "user", "content": "2+3 계산해"}],
                        "tools": [
                            {
                                "type": "function",
                                "function": {"name": "calc", "description": "Add numbers"},
                            }
                        ],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                data = json.loads(r.read())
                self.assertEqual(data["choices"][0]["finish_reason"], "tool_calls")
                tc = data["choices"][0]["message"]["tool_calls"][0]
                self.assertEqual(tc["function"]["name"], "calc")
                self.assertEqual(json.loads(tc["function"]["arguments"]), {"x": 2, "y": 3})

            # 3. JSON mode (strips ```json fences)
            fake_client.chat.return_value = ChatResult(
                dialog_id="d2",
                conversation_id="conv-tc",
                text='```json\n{"answer": 5}\n```',
                ended="done",
            )
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "adot-all",
                        "messages": [{"role": "user", "content": "json으로 답해"}],
                        "response_format": {"type": "json_object"},
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req2) as r:
                data2 = json.loads(r.read())
                self.assertEqual(json.loads(data2["choices"][0]["message"]["content"]), {"answer": 5})

            # 4. /api/stats reflects requests
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/stats") as r:
                stats = json.loads(r.read())
                self.assertGreaterEqual(stats["total_requests"], 2)
        finally:
            srv.shutdown()
            srv.server_close()


class TestPresetsAndFileMentions(unittest.TestCase):
    def test_custom_presets_crud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            self.assertIn("commit", load_presets(cfg))
            save_custom_preset("mytest", "테스트 지침", config_dir=cfg)
            self.assertEqual(load_presets(cfg)["mytest"], "테스트 지침")
            self.assertTrue(remove_custom_preset("mytest", config_dir=cfg))
            self.assertNotIn("mytest", load_presets(cfg))

    def test_expand_file_mentions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "hello.py"
            sample.write_text("print('hi')\n", encoding="utf-8")
            expanded = expand_file_mentions(f"리뷰해줘 @{sample}")
            self.assertIn("print('hi')", expanded)
            self.assertIn("### File:", expanded)

            # Non-existent @mention stays untouched
            untouched = expand_file_mentions("hello @nonexistent_user_handle")
            self.assertEqual(untouched, "hello @nonexistent_user_handle")

    def test_repl_double_ctrl_c_hint_and_exit(self) -> None:
        from adot_cli.cli import _run_repl

        fake_client = mock.MagicMock()
        fake_client.ensure_session.return_value = {"authenticated": False, "anonymous": True}
        out = io.StringIO()

        with mock.patch("builtins.input", side_effect=[KeyboardInterrupt, KeyboardInterrupt]), mock.patch(
            "sys.stdout", out
        ):
            rc = _run_repl(fake_client, conversation_id=None, agent_id="b2c_core_agent", show_progress=False)

        self.assertEqual(rc, 0)
        self.assertIn("종료하려면 Ctrl+C를 한 번 더 누르거나 Ctrl+D를 누르세요.", out.getvalue())

    def test_streaming_markdown_renderer(self) -> None:
        from adot_cli.markdown import StreamingMarkdownRenderer

        buf = io.StringIO()
        r = StreamingMarkdownRenderer(stream=buf, enabled=True)
        r.feed("## 제목\n- **굵게** 그리고 `code`\n```python\nprint(1)\n```\n")
        r.finish()
        rendered = buf.getvalue()
        self.assertIn("\033[1;36m제목\033[0m", rendered)
        self.assertIn("•", rendered)
        self.assertIn("\033[1m굵게\033[0m", rendered)
        self.assertIn("── python", rendered)
        self.assertIn("print(1)", rendered)

    def test_cmd_helpers_project_context_glob_and_html_export(self) -> None:
        from adot_cli.cli import (
            _clean_generated_command,
            _export_conversation_html,
            find_project_context,
            is_dangerous_command,
        )

        self.assertEqual(_clean_generated_command("```bash\n$ ls -la\n```"), "ls -la")
        self.assertTrue(is_dangerous_command("rm -rf /tmp/foo"))
        self.assertFalse(is_dangerous_command("ls -la"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".adot.md").write_text("항상 한국어로 간결하게 답해라.", encoding="utf-8")
            sub = root / "nested" / "src"
            sub.mkdir(parents=True)
            (sub / "a.py").write_text("x = 1\n", encoding="utf-8")
            (sub / "b.py").write_text("y = 2\n", encoding="utf-8")

            found = find_project_context(sub)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertIn("간결하게", found[1])

            glob_expanded = expand_file_mentions(f"리뷰 @{sub}/*.py")
            self.assertIn("x = 1", glob_expanded)
            self.assertIn("y = 2", glob_expanded)

            html_path = _export_conversation_html("conv-1", [("user", "안녕"), ("assistant", "반가워요")], root / "out.html")
            html_content = html_path.read_text(encoding="utf-8")
            self.assertIn("에이닷올 대화 기록", html_content)
            self.assertIn("반가워요", html_content)

    def test_memory_task_profile_cli_and_mcp(self) -> None:
        from adot_cli.cli import _handle_memory, _handle_profile, _handle_task
        from adot_cli.mcp_server import AdotMCPServer

        fake_client = mock.MagicMock()
        fake_client.ensure_session.return_value = {"authenticated": True, "anonymous": False}
        fake_client.list_memories.return_value = [
            {"memory_id": "m-1", "category": "취향", "content": "사용자는 Python CLI 개발을 선호함"}
        ]
        fake_client.get_user_settings.return_value = {"episodicMemory": True}
        fake_client.get_task_board.return_value = {
            "approval": {"items": [], "count": 0},
            "in_progress": {"items": [{"goal_id": "g-1", "title": "식당 예약 확인"}], "count": 1},
            "finished": {"items": [], "count": 0},
        }
        fake_client.get_unread_notifications.return_value = False
        fake_client.get_personas.return_value = {"personas": [{"personaId": "p-1"}]}

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            self.assertEqual(_handle_memory(fake_client, ["list"]), 0)
            self.assertEqual(_handle_memory(fake_client, ["on"]), 0)
            self.assertEqual(_handle_task(fake_client, ["list"]), 0)
            self.assertEqual(_handle_profile(fake_client, []), 0)
        out = buf.getvalue()
        self.assertIn("Python CLI", out)
        self.assertIn("식당 예약 확인", out)
        self.assertIn("에피소딕 장기기억 : ON", out)

        mcp = AdotMCPServer(client=fake_client)
        r_mem = mcp.handle_message(
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "adot_memory_list", "arguments": {}}}
        )
        assert r_mem is not None
        self.assertFalse(r_mem["result"]["isError"])
        self.assertIn("Python CLI", r_mem["result"]["content"][0]["text"])

        r_task = mcp.handle_message(
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "adot_task_board", "arguments": {}}}
        )
        assert r_task is not None
        self.assertFalse(r_task["result"]["isError"])
        self.assertIn("식당 예약 확인", r_task["result"]["content"][0]["text"])

        # Note upload / status / download-audio CLI handlers
        from adot_cli.cli import _handle_note

        fake_client.upload_note_audio.return_value = {
            "note_id": "n-99",
            "file_name": "meeting.m4a",
            "size": 1024,
            "status": 200,
        }
        fake_client.get_note_status.return_value = {"status": "CONVERTED"}
        fake_client.download_note_audio.return_value = Path("/tmp/meeting.m4a")

        nbuf = io.StringIO()
        with mock.patch("sys.stdout", nbuf):
            self.assertEqual(_handle_note(fake_client, ["upload", "meeting.m4a", "--title", "주간회의"]), 0)
            self.assertEqual(_handle_note(fake_client, ["status", "n-99"]), 0)
            self.assertEqual(_handle_note(fake_client, ["download-audio", "n-99", "-o", "/tmp"]), 0)
        nout = nbuf.getvalue()
        self.assertIn("n-99", nout)
        self.assertIn("CONVERTED", nout)
        self.assertIn("/tmp/meeting.m4a", nout)

        # Call history CLI + MCP handlers
        from adot_cli.cli import _handle_call

        fake_client.list_call_history.return_value = {
            "items": [
                {
                    "id": "call-1",
                    "title": "식당 예약 대리 통화",
                    "callee_name": "강남 식당",
                    "callee_phone": "02-1234-5678",
                    "duration": 75,
                    "created_at": "2026-12-15T08:00:00Z",
                }
            ],
            "has_more": False,
        }
        fake_client.get_conversation.return_value = fake_client.list_call_history.return_value["items"][0]
        fake_client.list_messages.return_value = [
            {"role": "assistant", "content": [{"type": "text", "text": "예약 완료했습니다."}]},
            {"role": "user", "content": [{"type": "text", "text": "7시 2명 예약해줘"}]},
        ]
        cbuf = io.StringIO()
        with mock.patch("sys.stdout", cbuf):
            self.assertEqual(_handle_call(fake_client, ["list"]), 0)
            self.assertEqual(_handle_call(fake_client, ["show", "call-1"]), 0)
        cout = cbuf.getvalue()
        self.assertIn("식당 예약 대리 통화", cout)
        self.assertIn("1분 15초", cout)
        self.assertIn("예약 완료했습니다.", cout)

        r_call = mcp.handle_message(
            {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "adot_call_history", "arguments": {}}}
        )
        assert r_call is not None
        self.assertFalse(r_call["result"]["isError"])
        self.assertIn("강남 식당", r_call["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
