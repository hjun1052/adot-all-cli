"""Zero-dependency Model Context Protocol (MCP) stdio server for adot-all-cli."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import __version__
from .client import AdotAPIError, AdotClient, BASE_URL, DEFAULT_AGENT_ID, _atomic_write_text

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
    {
        "name": "adot_memory_list",
        "description": "List the user's long-term Agentic Memories stored in SKT A.ll. Requires a logged-in session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": f"Optional agent_id (default: {DEFAULT_AGENT_ID})",
                },
            },
        },
    },
    {
        "name": "adot_task_board",
        "description": "Retrieve the user's A.ll Task Board (approval, in_progress, finished goals). Requires a logged-in session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal_id": {
                    "type": "string",
                    "description": "Optional specific goal_id to fetch detailed status",
                },
            },
        },
    },
    {
        "name": "adot_call_history",
        "description": "List SKT A.ll AI proxy call history or inspect a specific call conversation. Requires a logged-in session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conversation_id": {
                    "type": "string",
                    "description": "Optional specific call conversation_id to fetch detail and messages",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max number of call records to return when listing (default: 20)",
                },
            },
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

        if name == "adot_memory_list":
            agent_id = str(args.get("agent_id") or DEFAULT_AGENT_ID).strip()
            memories = self.client.list_memories(agent_id=agent_id)
            return json.dumps({"agent_id": agent_id, "memories": memories}, ensure_ascii=False, indent=2)

        if name == "adot_task_board":
            goal_id = str(args.get("goal_id") or "").strip()
            if goal_id:
                return json.dumps(self.client.get_task_goal(goal_id), ensure_ascii=False, indent=2)
            return json.dumps(self.client.get_task_board(), ensure_ascii=False, indent=2)

        if name == "adot_call_history":
            conv_id = str(args.get("conversation_id") or "").strip()
            if conv_id:
                conv = self.client.get_conversation(conv_id)
                msgs = list(reversed(self.client.list_messages(conv_id)))
                return json.dumps({"conversation": conv, "messages": msgs}, ensure_ascii=False, indent=2)
            limit = int(args.get("limit") or 20)
            return json.dumps(self.client.list_call_history(limit=limit), ensure_ascii=False, indent=2)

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


# ------------------------------------------------------------------
# Cross-platform MCP client auto-installer (install / uninstall / status)
# ------------------------------------------------------------------

MCP_SERVER_KEY = "adot-all"


def resolve_adot_command() -> str:
    """Resolve the best absolute path to the `adot` executable for GUI MCP clients."""
    found = shutil.which("adot")
    if found:
        return str(Path(found).expanduser())
    root = Path(__file__).resolve().parent.parent
    if sys.platform == "win32":
        cand = root / "bin" / "adot.cmd"
        if cand.exists():
            return str(cand)
        return sys.executable
    cand = Path.home() / ".local" / "bin" / "adot"
    if cand.exists():
        return str(cand)
    return str(root / "bin" / "adot")


def get_mcp_client_targets(home: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    """Return known MCP client config paths across macOS, Linux, and Windows."""
    h = home or Path.home()
    if sys.platform == "darwin":
        claude_desktop_cfg = h / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    elif sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA") or (h / "AppData" / "Roaming"))
        claude_desktop_cfg = appdata / "Claude" / "claude_desktop_config.json"
    else:
        xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (h / ".config"))
        claude_desktop_cfg = xdg / "Claude" / "claude_desktop_config.json"

    return {
        "claude-desktop": {
            "label": "Claude Desktop",
            "path": claude_desktop_cfg,
            "detect_path": claude_desktop_cfg.parent,
            "format": "json",
        },
        "cursor": {
            "label": "Cursor",
            "path": h / ".cursor" / "mcp.json",
            "detect_path": h / ".cursor",
            "format": "json",
        },
        "claude-code": {
            "label": "Claude Code",
            "path": h / ".claude.json",
            "detect_path": h / ".claude",
            "format": "json",
        },
        "codex": {
            "label": "Codex CLI",
            "path": h / ".codex" / "config.toml",
            "detect_path": h / ".codex",
            "format": "toml",
        },
        "antigravity": {
            "label": "Antigravity",
            "path": h / ".gemini" / "antigravity" / "mcp_config.json",
            "detect_path": h / ".gemini" / "antigravity",
            "format": "json",
        },
    }


def _install_json_mcp(cfg_path: Path, command: str) -> None:
    data: Dict[str, Any] = {}
    if cfg_path.exists():
        raw = cfg_path.read_text(encoding="utf-8").strip()
        if raw:
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError(f"JSON 루트가 객체가 아닙니다: {cfg_path}")
            data = parsed
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers
    servers[MCP_SERVER_KEY] = {"command": command, "args": ["mcp"]}
    _atomic_write_text(cfg_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)


def _uninstall_json_mcp(cfg_path: Path) -> bool:
    if not cfg_path.exists():
        return False
    raw = cfg_path.read_text(encoding="utf-8").strip()
    if not raw:
        return False
    data = json.loads(raw)
    if not isinstance(data, dict):
        return False
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or MCP_SERVER_KEY not in servers:
        return False
    del servers[MCP_SERVER_KEY]
    _atomic_write_text(cfg_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    return True


def _is_installed_json_mcp(cfg_path: Path) -> bool:
    if not cfg_path.exists():
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and isinstance(data.get("mcpServers"), dict) and MCP_SERVER_KEY in data["mcpServers"]
    except Exception:
        return False


_TOML_SECTION_RE = re.compile(
    rf"(?ms)^\[mcp_servers\.{re.escape(MCP_SERVER_KEY)}\]\r?\n.*?(?=^\[|\Z)"
)


def _install_toml_mcp(cfg_path: Path, command: str) -> None:
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    cleaned = _TOML_SECTION_RE.sub("", existing).rstrip()
    escaped_cmd = command.replace("\\", "\\\\").replace('"', '\\"')
    block = f'[mcp_servers.{MCP_SERVER_KEY}]\ncommand = "{escaped_cmd}"\nargs = ["mcp"]\n'
    new_text = f"{cleaned}\n\n{block}" if cleaned else block
    _atomic_write_text(cfg_path, new_text, mode=0o600)


def _uninstall_toml_mcp(cfg_path: Path) -> bool:
    if not cfg_path.exists():
        return False
    existing = cfg_path.read_text(encoding="utf-8")
    if not _TOML_SECTION_RE.search(existing):
        return False
    cleaned = _TOML_SECTION_RE.sub("", existing).rstrip()
    _atomic_write_text(cfg_path, (cleaned + "\n") if cleaned else "", mode=0o600)
    return True


def _is_installed_toml_mcp(cfg_path: Path) -> bool:
    if not cfg_path.exists():
        return False
    try:
        return bool(_TOML_SECTION_RE.search(cfg_path.read_text(encoding="utf-8")))
    except Exception:
        return False


def get_mcp_install_status(home: Optional[Path] = None) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for key, info in get_mcp_client_targets(home=home).items():
        cfg_path: Path = info["path"]
        detect_path: Path = info["detect_path"]
        detected = cfg_path.exists() or detect_path.exists()
        installed = (
            _is_installed_toml_mcp(cfg_path)
            if info["format"] == "toml"
            else _is_installed_json_mcp(cfg_path)
        )
        rows.append(
            {
                "id": key,
                "label": info["label"],
                "path": str(cfg_path),
                "detected": detected,
                "installed": installed,
            }
        )
    return rows


def install_mcp_clients(
    targets: Optional[List[str]] = None,
    install_all: bool = False,
    command: Optional[str] = None,
    home: Optional[Path] = None,
) -> List[Tuple[str, str, bool, str]]:
    """Install adot-all MCP entry into selected or auto-detected clients.

    Returns list of (client_id, path_str, ok, message).
    """
    all_targets = get_mcp_client_targets(home=home)
    cmd = command or resolve_adot_command()

    if targets:
        chosen = targets
    elif install_all:
        chosen = list(all_targets.keys())
    else:
        chosen = [
            k for k, info in all_targets.items()
            if info["path"].exists() or info["detect_path"].exists()
        ]

    results: List[Tuple[str, str, bool, str]] = []
    for key in chosen:
        if key not in all_targets:
            results.append((key, "", False, f"알 수 없는 클라이언트: {key}"))
            continue
        info = all_targets[key]
        cfg_path: Path = info["path"]
        try:
            if info["format"] == "toml":
                _install_toml_mcp(cfg_path, cmd)
            else:
                _install_json_mcp(cfg_path, cmd)
            results.append((key, str(cfg_path), True, f"{info['label']} 등록 완료"))
        except Exception as exc:
            results.append((key, str(cfg_path), False, f"{info['label']} 등록 실패: {exc}"))
    return results


def uninstall_mcp_clients(
    targets: Optional[List[str]] = None,
    home: Optional[Path] = None,
) -> List[Tuple[str, str, bool, str]]:
    all_targets = get_mcp_client_targets(home=home)
    chosen = targets if targets else list(all_targets.keys())
    results: List[Tuple[str, str, bool, str]] = []
    for key in chosen:
        if key not in all_targets:
            results.append((key, "", False, f"알 수 없는 클라이언트: {key}"))
            continue
        info = all_targets[key]
        cfg_path: Path = info["path"]
        try:
            removed = (
                _uninstall_toml_mcp(cfg_path)
                if info["format"] == "toml"
                else _uninstall_json_mcp(cfg_path)
            )
            if removed:
                results.append((key, str(cfg_path), True, f"{info['label']} 제거 완료"))
        except Exception as exc:
            results.append((key, str(cfg_path), False, f"{info['label']} 제거 실패: {exc}"))
    return results
