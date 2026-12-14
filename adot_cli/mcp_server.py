"""Zero-dependency Model Context Protocol (MCP) stdio server for adot-all-cli."""

from __future__ import annotations

import json
import sys
from typing import Any, Callable, Dict, List, Optional

from . import __version__
from .client import AdotAPIError, AdotClient, BASE_URL, DEFAULT_AGENT_ID

MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "adot_chat",
        "description": (
            "Ask SKT A.ll (all.adot.ai) a question. Supports real-time Korean web search, "
            "weather, local info, and multi-turn conversations via conversation_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "User question or instruction"},
                "conversation_id": {
                    "type": "string",
                    "description": "Optional existing conversation_id to continue a thread",
                },
                "agent_id": {
                    "type": "string",
                    "description": f"Optional agent_id (default: {DEFAULT_AGENT_ID})",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "adot_list_conversations",
        "description": "List recent A.ll conversations (server list if logged in, local list otherwise).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Maximum conversations to return (default: 20)"},
            },
        },
    },
    {
        "name": "adot_get_history",
        "description": "Fetch message history for a given A.ll conversation_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {"type": "string", "description": "Conversation ID"},
            },
            "required": ["conversation_id"],
        },
    },
    {
        "name": "adot_note_list",
        "description": "List A.ll Notes (meeting recordings & summaries). Requires a logged-in session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "page": {"type": "integer", "description": "Page index (default: 0)"},
                "size": {"type": "integer", "description": "Page size (default: 10)"},
            },
        },
    },
    {
        "name": "adot_note_search",
        "description": "Search A.ll Notes by keyword. Requires a logged-in session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "adot_note_show",
        "description": "Get detailed AI summary and optional transcript for an A.ll Note. Requires a logged-in session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "Note ID"},
                "include_transcript": {
                    "type": "boolean",
                    "description": "Also include full STT transcript (default: false)",
                },
            },
            "required": ["note_id"],
        },
    },
]


class AdotMCPServer:
    """JSON-RPC 2.0 MCP server over stdio."""

    def __init__(
        self,
        client: Optional[AdotClient] = None,
        base_url: str = BASE_URL,
    ) -> None:
        self.client = client or AdotClient(base_url=base_url)

    def handle_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Process a single JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications have no id and expect no response
        if req_id is None and method.startswith("notifications/"):
            return None

        if method == "initialize":
            return _ok(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "adot-all-cli", "version": __version__},
                },
            )

        if method == "ping":
            return _ok(req_id, {})

        if method == "tools/list":
            return _ok(req_id, {"tools": MCP_TOOLS})

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            try:
                text_out = self._dispatch_tool(tool_name, tool_args)
                return _ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": text_out}],
                        "isError": False,
                    },
                )
            except (AdotAPIError, ValueError) as exc:
                return _ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                )
            except Exception as exc:
                return _ok(
                    req_id,
                    {
                        "content": [{"type": "text", "text": f"Internal error: {exc}"}],
                        "isError": True,
                    },
                )

        if req_id is None:
            return None
        return _err(req_id, -32601, f"Method not found: {method}")

    def _dispatch_tool(self, name: str, args: Dict[str, Any]) -> str:
        if name == "adot_chat":
            prompt = str(args.get("prompt") or "").strip()
            if not prompt:
                raise ValueError("'prompt' is required.")
            conv_id = str(args.get("conversation_id") or "").strip() or None
            agent_id = str(args.get("agent_id") or DEFAULT_AGENT_ID).strip() or DEFAULT_AGENT_ID
            res = self.client.chat(text=prompt, conversation_id=conv_id, agent_id=agent_id)
            out = {
                "conversation_id": res.conversation_id,
                "dialog_id": res.dialog_id,
                "text": res.text,
                "sources": res.sources,
                "images": res.images,
                "cards": res.cards,
                "error": res.error,
            }
            return json.dumps(out, ensure_ascii=False, indent=2)

        if name == "adot_list_conversations":
            limit = int(args.get("limit") or 20)
            server_resp = self.client.list_conversations(limit=limit)
            items = server_resp.get("items") or []
            if not items:
                items = (self.client.load_state().get("recent_conversations") or [])[:limit]
            return json.dumps({"items": items}, ensure_ascii=False, indent=2)

        if name == "adot_get_history":
            conv_id = str(args.get("conversation_id") or "").strip()
            if not conv_id:
                raise ValueError("'conversation_id' is required.")
            msgs = list(reversed(self.client.list_messages(conv_id)))
            simplified = []
            for m in msgs:
                content = m.get("content") or []
                texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                joined = "\n".join(t for t in texts if t).strip()
                if joined:
                    simplified.append({"role": m.get("role"), "text": joined})
            return json.dumps({"conversation_id": conv_id, "messages": simplified}, ensure_ascii=False, indent=2)

        if name == "adot_note_list":
            page = int(args.get("page") or 0)
            size = int(args.get("size") or 10)
            return json.dumps(self.client.list_notes(page=page, size=size), ensure_ascii=False, indent=2)

        if name == "adot_note_search":
            query = str(args.get("query") or "").strip()
            if not query:
                raise ValueError("'query' is required.")
            return json.dumps(self.client.search_notes(query), ensure_ascii=False, indent=2)

        if name == "adot_note_show":
            note_id = str(args.get("note_id") or "").strip()
            if not note_id:
                raise ValueError("'note_id' is required.")
            detail = self.client.get_note(note_id)
            out_obj: Dict[str, Any] = {"note": detail}
            if bool(args.get("include_transcript", False)):
                out_obj["transcript"] = self.client.get_note_transcript(note_id)
            return json.dumps(out_obj, ensure_ascii=False, indent=2)

        raise ValueError(f"Unknown tool: {name}")

    def serve_stdio(
        self,
        in_stream: Any = None,
        out_stream: Any = None,
    ) -> int:
        reader = in_stream or sys.stdin
        writer = out_stream or sys.stdout

        if in_stream is None and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
            print(
                "adot-all-cli MCP 서버 (stdio)가 JSON-RPC 입력을 대기 중입니다.\n"
                "이 명령은 Claude Desktop / Cursor / Codex 등의 MCP 클라이언트 설정에서 실행하세요. (종료: Ctrl+C)",
                file=sys.stderr,
                flush=True,
            )

        try:
            for raw_line in reader:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    resp = _err(None, -32700, f"Parse error: {exc}")
                    writer.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    writer.flush()
                    continue

                if not isinstance(msg, dict):
                    resp = _err(None, -32600, "Invalid Request")
                    writer.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    writer.flush()
                    continue

                resp = self.handle_message(msg)
                if resp is not None:
                    writer.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    writer.flush()
        except KeyboardInterrupt:
            return 0
        return 0


def _ok(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def run_mcp_server(base_url: str = BASE_URL) -> int:
    server = AdotMCPServer(base_url=base_url)
    return server.serve_stdio()
