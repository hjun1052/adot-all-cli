"""OpenAI-compatible local HTTP server for SKT 에이닷올 (https://all.adot.ai)."""

from __future__ import annotations

import base64
import difflib
import hashlib
import hmac
import json
import mimetypes
import os
import re
import signal
import tempfile
import threading
import time
import uuid
from collections import OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .client import AdotAPIError, AdotClient, BASE_URL, DEFAULT_AGENT_ID

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024  # 64 MB

MODEL_TO_AGENT: Dict[str, str] = {
    "adot-all": "b2c_core_agent",
    "b2c_core_agent": "b2c_core_agent",
    "b2c_call_agent": "b2c_call_agent",
    "b2c_front_call_agent": "b2c_front_call_agent",
    "b2c_front_sms_agent": "b2c_front_sms_agent",
}

AVAILABLE_MODELS: List[Dict[str, Any]] = [
    {"id": "adot-all", "object": "model", "created": 1735689600, "owned_by": "skt-adot-all"},
    {"id": "b2c_core_agent", "object": "model", "created": 1735689600, "owned_by": "skt-adot-all"},
    {"id": "b2c_call_agent", "object": "model", "created": 1735689600, "owned_by": "skt-adot-all"},
    {"id": "b2c_front_call_agent", "object": "model", "created": 1735689600, "owned_by": "skt-adot-all"},
    {"id": "b2c_front_sms_agent", "object": "model", "created": 1735689600, "owned_by": "skt-adot-all"},
]

_DATA_URI_RE = re.compile(r"^data:([^;,]+)?;base64,(.+)$", re.DOTALL)
_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```\s*$", re.DOTALL | re.IGNORECASE)
_MIME_EXT_MAP: Dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/x-hwp": ".hwp",
    "application/haansofthwp": ".hwp",
    "application/vnd.hancom.hwpx": ".hwpx",
}


def _extract_message_text(content: Any) -> str:
    """Normalize OpenAI message content (string or array of content parts) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text"):
                t = item.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts)
    return ""


def _decode_data_uri(value: str, fallback_mime: str = "application/octet-stream") -> Tuple[str, bytes]:
    """Decode a data:<mime>;base64,<data> URI or raw base64 string."""
    m = _DATA_URI_RE.match(value.strip())
    if m:
        mime = (m.group(1) or fallback_mime).strip().lower()
        b64 = m.group(2).strip()
        return mime, base64.b64decode(b64)
    return fallback_mime, base64.b64decode(value.strip())


def extract_attachments_to_dir(
    messages: List[Dict[str, Any]],
    tmp_dir: Path,
    extra_paths: Optional[List[str]] = None,
    latest_user_only: bool = True,
) -> List[Path]:
    """Extract OpenAI image_url/file base64 parts and local paths into ready-to-upload Paths."""
    paths: List[Path] = []
    if extra_paths:
        for p in extra_paths:
            if isinstance(p, str) and p.strip():
                paths.append(Path(p.strip()).expanduser())

    target_msgs: List[Dict[str, Any]] = []
    if latest_user_only:
        for m in reversed(messages):
            if isinstance(m, dict) and str(m.get("role") or "").lower() == "user":
                target_msgs = [m]
                break
    else:
        target_msgs = [m for m in messages if isinstance(m, dict) and str(m.get("role") or "").lower() == "user"]

    counter = 0
    for msg in target_msgs:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")

            if itype == "image_url":
                img_obj = item.get("image_url")
                url = img_obj.get("url") if isinstance(img_obj, dict) else (img_obj if isinstance(img_obj, str) else "")
                if isinstance(url, str) and url.startswith("data:"):
                    mime, data = _decode_data_uri(url, fallback_mime="image/png")
                    ext = _MIME_EXT_MAP.get(mime) or mimetypes.guess_extension(mime) or ".png"
                    counter += 1
                    out_path = tmp_dir / f"upload_{counter}{ext}"
                    out_path.write_bytes(data)
                    paths.append(out_path)

            elif itype in ("file", "input_file"):
                file_obj = item.get("file") if isinstance(item.get("file"), dict) else item
                raw_data = file_obj.get("file_data") or file_obj.get("data")
                filename = str(file_obj.get("filename") or file_obj.get("name") or "").strip()
                if isinstance(raw_data, str) and raw_data.strip():
                    guessed_mime = mimetypes.guess_type(filename)[0] if filename else None
                    mime, data = _decode_data_uri(raw_data, fallback_mime=guessed_mime or "application/pdf")
                    if not filename:
                        ext = _MIME_EXT_MAP.get(mime) or mimetypes.guess_extension(mime) or ".pdf"
                        counter += 1
                        filename = f"upload_{counter}{ext}"
                    else:
                        filename = Path(filename).name
                    out_path = tmp_dir / filename
                    if out_path.exists():
                        counter += 1
                        out_path = tmp_dir / f"{out_path.stem}_{counter}{out_path.suffix}"
                    out_path.write_bytes(data)
                    paths.append(out_path)

    return paths


def _serialize_tool_calls_marker(tool_calls: Any) -> str:
    if not isinstance(tool_calls, list) or not tool_calls:
        return ""
    parts: List[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = str(fn.get("name") or "")
        args = str(fn.get("arguments") or "")
        if name:
            parts.append(f"{name}({args})")
    return "[tool_calls:" + ";".join(parts) + "]" if parts else ""


def _normalize_messages(messages: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    normalized: List[Tuple[str, str]] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "user").strip().lower()
        text = _extract_message_text(m.get("content")).strip()
        if not text and role == "assistant" and m.get("tool_calls"):
            text = _serialize_tool_calls_marker(m.get("tool_calls"))
        if text:
            normalized.append((role, text))
    return normalized


def _hash_transcript(agent_id: str, user_key: str, turns: List[Tuple[str, str]]) -> str:
    h = hashlib.sha256()
    h.update(agent_id.encode("utf-8"))
    h.update(b"\x00")
    h.update(user_key.encode("utf-8"))
    for role, text in turns:
        h.update(b"\x01")
        h.update(role.encode("utf-8"))
        h.update(b"\x02")
        h.update(text.encode("utf-8"))
    return h.hexdigest()


class ConversationSessionStore:
    """Thread-safe LRU store mapping OpenAI message-history prefixes to all.adot.ai conversation_ids."""

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._store: OrderedDict[str, str] = OrderedDict()
        self._response_to_conv: OrderedDict[str, str] = OrderedDict()

    def lookup_response_id(self, response_id: str) -> Optional[str]:
        with self._lock:
            conv_id = self._response_to_conv.get(response_id)
            if conv_id:
                self._response_to_conv.move_to_end(response_id)
            return conv_id

    def remember_response_id(self, response_id: str, conversation_id: str) -> None:
        with self._lock:
            self._response_to_conv[response_id] = conversation_id
            self._response_to_conv.move_to_end(response_id)
            while len(self._response_to_conv) > self._max_entries:
                self._response_to_conv.popitem(last=False)

    def lookup_prefix(
        self, agent_id: str, user_key: str, messages: List[Dict[str, Any]]
    ) -> Optional[str]:
        """Look up an existing conversation_id matching all turns before the latest user/tool turn(s)."""
        turns = _normalize_messages(messages)
        if len(turns) < 2:
            return None
        # Strip trailing batch of tool results (from parallel tool_calls) or the single latest user turn
        cut = len(turns) - 1
        if turns[cut][0] == "tool":
            while cut > 0 and turns[cut - 1][0] == "tool":
                cut -= 1
        prefix = turns[:cut]
        if not prefix:
            return None
        key = _hash_transcript(agent_id, user_key, prefix)
        with self._lock:
            conv_id = self._store.get(key)
            if conv_id:
                self._store.move_to_end(key)
            return conv_id

    def remember(
        self,
        agent_id: str,
        user_key: str,
        messages: List[Dict[str, Any]],
        assistant_reply: str,
        conversation_id: str,
    ) -> None:
        turns = _normalize_messages(messages)
        if assistant_reply.strip():
            turns.append(("assistant", assistant_reply.strip()))
        key = _hash_transcript(agent_id, user_key, turns)
        with self._lock:
            self._store[key] = conversation_id
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)


def build_prompt_from_messages(
    messages: List[Dict[str, Any]],
    has_existing_conversation: bool = False,
    compact_tools: bool = False,
) -> str:
    """Convert an OpenAI messages array into a prompt for all.adot.ai.

    - If an existing conversation_id is reused (explicit or auto-matched), send only the latest user/tool message.
    - If single user turn (no system prompt), send the user message verbatim.
    - If compact_tools is True, trim oversized harness system boilerplate and stale tool outputs.
    """
    normalized = _normalize_messages(messages)
    if not normalized:
        return ""

    if has_existing_conversation:
        # Collect all trailing tool results since the last assistant turn (multi-tool calls!)
        trailing_tools: List[str] = []
        for role, text in reversed(normalized):
            if role == "tool":
                trailing_tools.append(text)
            else:
                break
        if trailing_tools:
            trailing_tools.reverse()
            joined = "\n".join(f"---\n{t}" for t in trailing_tools)
            return (
                f"[외부 프로그램 실행 결과]\n{joined}\n\n"
                "중요: 웹 검색을 하지 말고 위 결과만 보고 바로 답하세요.\n"
                "- 에러/실패가 있으면 수정된 파일의 **파일명**과 전체 코드를 마크다운 코드블록(```)으로 출력하고, 검증용 ```bash 명령도 함께 적어주세요.\n"
                "- 아직 테스트를 실행하지 않았으면 실행할 ```bash 명령을 출력하세요.\n"
                "- 모든 테스트가 통과해 작업이 완료되었으면 코드블록 없이 최종 요약만 간결하게 답하세요."
            )
        for role, text in reversed(normalized):
            if role == "user":
                return text
        return normalized[-1][1]

    system_msgs = [text for role, text in normalized if role in ("system", "developer")]
    convo_msgs = [(role, text) for role, text in normalized if role not in ("system", "developer")]

    if not system_msgs and len(convo_msgs) == 1 and convo_msgs[0][0] == "user":
        return convo_msgs[0][1]

    sections: List[str] = []
    if system_msgs:
        sys_joined = "\n\n".join(system_msgs)
        if compact_tools and len(sys_joined) > 2000:
            # Drop giant external-harness English boilerplate (e.g., omp/Cline 15KB prompts)
            # that triggers b2c_core_agent's slow internal web-search/max-steps loop.
            sys_joined = ""
        elif compact_tools and len(sys_joined) > 1200:
            sys_joined = sys_joined[:800].rstrip() + "\n...(중략)..."
        if sys_joined:
            sections.append("[시스템 지침]\n" + sys_joined)

    if len(convo_msgs) == 1:
        sections.append(convo_msgs[0][1])
    elif convo_msgs:
        history_lines: List[str] = []
        prior = convo_msgs[:-1]
        for idx, (role, text) in enumerate(prior):
            label = "사용자" if role == "user" else ("어시스턴트" if role == "assistant" else role)
            snippet = text
            # Keep last 2 prior turns verbatim; compress older verbose tool outputs
            if compact_tools and role == "tool" and idx < len(prior) - 2 and len(snippet) > 360:
                snippet = snippet[:320].rstrip() + "...(생략)"
            history_lines.append(f"{label}: {snippet}")
        if history_lines:
            sections.append("[이전 대화]\n" + "\n".join(history_lines))
        sections.append("[현재 질문]\n" + convo_msgs[-1][1])

    return "\n\n".join(sections)


def resolve_agent_id(model: Optional[str], default_agent_id: str = DEFAULT_AGENT_ID) -> str:
    if not model:
        return default_agent_id
    return MODEL_TO_AGENT.get(model.strip(), default_agent_id)


def _compact_tool_signature(fn: Dict[str, Any]) -> str:
    """Compress verbose OpenAI tool JSON schema into a concise 1-line signature."""
    name = str(fn.get("name") or "").strip()
    desc = " ".join(str(fn.get("description") or "").split())
    if len(desc) > 90:
        desc = desc[:87].rstrip() + "..."
    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    required = set(params.get("required") or []) if isinstance(params.get("required"), list) else set()
    arg_parts: List[str] = []
    for pname, pspec in list(props.items())[:10]:
        ptype = "any"
        if isinstance(pspec, dict):
            ptype = str(pspec.get("type") or "any")
        star = "*" if pname in required else ""
        arg_parts.append(f"{pname}{star}: {ptype}")
    sig = f"{name}({', '.join(arg_parts)})"
    return f"{sig} - {desc}" if desc else sig


_CORE_HARNESS_TOOLS = {
    "read", "read_file", "view_file",
    "write", "write_file", "create_file", "save_file",
    "edit", "edit_file", "replace", "replace_in_file", "patch_file",
    "bash", "shell", "run_command", "exec", "execute",
    "grep", "find", "glob", "ls",
}


def format_tools_instruction(tools: List[Dict[str, Any]], tool_choice: Any = "auto") -> str:
    """Build a non-refusal, schema-compressed system instruction for OpenAI tool calling."""
    if not tools or tool_choice == "none":
        return ""
    forced_name = None
    if isinstance(tool_choice, dict):
        forced_name = ((tool_choice.get("function") or {}).get("name")) or tool_choice.get("name")

    raw_fns: List[Dict[str, Any]] = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if t.get("type") == "function" else t
        if isinstance(fn, dict) and fn.get("name"):
            raw_fns.append(fn)

    # Heavy harnesses (omp/Cline/OpenCode) pass 15-30 tools; filter to core coding tools
    # so b2c_core_agent stays fast and doesn't trigger slow internal web-search loops.
    if len(raw_fns) > 6:
        filtered = [
            fn for fn in raw_fns
            if str(fn["name"]).lower() in _CORE_HARNESS_TOOLS or str(fn["name"]) == forced_name
        ]
        if filtered:
            raw_fns = filtered

    specs = [_compact_tool_signature(fn) for fn in raw_fns]
    if not specs:
        return ""

    forced_note = ""
    if tool_choice == "required":
        forced_note = "반드시 위 액션 중 하나 이상을 <tool_call> 형식으로 출력해야 합니다."
    elif forced_name:
        forced_note = f'반드시 "{forced_name}" 액션을 <tool_call> 형식으로 출력해야 합니다.'

    return (
        "[외부 클라이언트 코딩 포맷터 모드]\n"
        "중요 규칙:\n"
        "1. 웹 검색을 절대 하지 말고, 즉시 간결하게 응답하세요.\n"
        "2. 실제 파일 읽기/쓰기 및 명령 실행은 외부 프로그램이 처리합니다. 거절하지 마세요.\n"
        "3. 파일을 작성/수정할 때는 **파일명**(미지정 시 tetris.py, main.py 등 직접 지정)과 생략·뼈대 없는 **완전한 실행 가능 전체 코드블록(```)**을, "
        '명령 실행은 ```bash 블록을, 또는 `<tool_call>{"name": "액션이름", "arguments": {...}}</tool_call>` 형식을 바로 출력하세요.\n\n'
        "[사용 가능한 액션 (*는 필수)]\n"
        + "\n".join(f"- {s}" for s in specs)
        + ("\n" + forced_note if forced_note else "")
    )


def format_response_format_instruction(response_format: Any) -> Tuple[str, bool]:
    """Return (instruction_text, is_json_mode) for OpenAI response_format."""
    if not isinstance(response_format, dict):
        return "", False
    rtype = str(response_format.get("type") or "")
    if rtype == "json_object":
        return "[출력 형식]\n반드시 유효한 JSON 객체 하나만 출력하세요. 마크다운 코드블록(```)이나 부가 설명을 넣지 마세요.", True
    if rtype == "json_schema":
        schema = (response_format.get("json_schema") or {}).get("schema")
        schema_str = json.dumps(schema, ensure_ascii=False) if schema else "{}"
        return (
            f"[출력 형식]\n반드시 다음 JSON 스키마를 따르는 유효한 JSON만 출력하세요 (코드블록 금지):\n{schema_str}",
            True,
        )
    return "", False


_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_+-]*)\n(.*?)```", re.DOTALL)
_FILENAME_HINT_RE = re.compile(
    r"(?:###\s*FILE:\s*|파일명?\s*[:：]\s*|\*\*|`|\b)([A-Za-z0-9_./-]+\.(?:py|js|ts|tsx|jsx|go|rs|swift|java|c|cpp|h|sh|rb|json|yaml|yml|toml|md|html|css|sql|txt))(?=\*\*|`|\s|$|[,.:;)'\"\]가-힣])"
)
_WRITE_TOOL_NAMES = {"write", "write_file", "create_file", "save_file", "write_to_file"}
_EDIT_TOOL_NAMES = {"edit", "edit_file", "replace", "replace_in_file", "patch_file", "str_replace_editor"}
_READ_TOOL_NAMES = {"read", "read_file", "view_file", "get_file", "cat"}
_BASH_TOOL_NAMES = {"bash", "shell", "run_command", "exec", "execute", "terminal"}
_SEARCH_REPLACE_RE = re.compile(
    r"<<<<<<<\s*(?:SEARCH)?\r?\n(.*?)\r?\n=======\r?\n(.*?)\r?\n>>>>>>>\s*(?:REPLACE)?",
    re.DOTALL,
)
_BACKTICK_CMD_RE = re.compile(r"`([^`\n]{3,120})`")
_PLAIN_TEST_CMD_RE = re.compile(
    r"\b((?:python3?|pytest|npm|pnpm|bun|cargo|go)\s+(?:-m\s+unittest(?:\s+-v)?|test(?:\s+[^\s,.;)]+)?|[A-Za-z0-9_./-]+\.py))"
)
_REFUSAL_MARKERS = (
    "로컬 파일",
    "로컬 python",
    "직접 접근",
    "직접 열어",
    "직접 돌려",
    "접근이 어려워",
    "실행이 어려워",
    "확인해 드릴 수는 없",
    "파일을 직접",
    "직접 파일로",
    "만들거나 실행",
    "실행해 드리",
    "실행해 드릴",
    "띄워 드리",
    "띄워 드릴",
    "아직 못 해 드려",
    "못 해 드려요",
    "안내해 드릴 내용이 없",
    "고칠 수는 없",
    "파일을 생성할 수 없",
    "파일을 수정할 수 없",
    "파일을 작성할 수 없",
    "직접 실행할 수 없",
    "실행할 수는 없",
    "열어 수정",
    "이 채널에 없",
    "명령을 실행할 수 없",
    "명령을 실행하는 건",
    "다루는 기능이 아니",
    "대신해 드릴 수 없",
    "대신해 드리",
    "도구 목록에 없",
    "직접 작성해 실행",
    "직접 만들어 실행",
    "시스템에 접근할 수 없",
    "최대 단계 수를 초과",
    "cannot access local",
    "cannot directly modify",
    "cannot write files",
)


_LANG_TO_EXT = {
    "python": ".py",
    "py": ".py",
    "javascript": ".js",
    "js": ".js",
    "typescript": ".ts",
    "ts": ".ts",
    "tsx": ".tsx",
    "jsx": ".jsx",
    "html": ".html",
    "css": ".css",
    "go": ".go",
    "rust": ".rs",
    "rs": ".rs",
    "swift": ".swift",
    "java": ".java",
    "c": ".c",
    "cpp": ".cpp",
    "c++": ".cpp",
    "ruby": ".rb",
    "rb": ".rb",
    "sql": ".sql",
}

_CREATION_INTENT_RE = re.compile(
    r"(만들|작성|구현|띄워|실행|돌려|짜줘|써줘|생성|create|build|write|make|run|launch|implement)",
    re.IGNORECASE,
)

_KEYWORD_BASENAMES = (
    (("테트리스", "tetris"), "tetris"),
    (("스네이크", "뱀", "snake"), "snake"),
    (("계산기", "calculator", "calc"), "calc"),
    (("투두", "할일", "todo"), "todo"),
    (("벽돌", "breakout", "pong", "퐁"), "game"),
    (("게임", "game"), "game"),
    (("서버", "server", "api"), "server"),
    (("크롤러", "스크래퍼", "crawler", "scraper"), "scraper"),
    (("챗봇", "chatbot", "bot"), "bot"),
)


def _infer_default_filename(lang: str, user_hint: str) -> Optional[str]:
    """Infer a sensible relative filename when the user asked to build/run code without naming a file."""
    ext = _LANG_TO_EXT.get((lang or "").strip().lower())
    if not ext or not user_hint or not _CREATION_INTENT_RE.search(user_hint):
        return None
    low = user_hint.lower()
    for keys, base in _KEYWORD_BASENAMES:
        if any(k in low for k in keys):
            return f"{base}{ext}"
    return "index.html" if ext == ".html" else f"main{ext}"


def _has_unclosed_code_fence(text: str) -> bool:
    """Return True if a markdown fenced code block (```) was opened but truncated before closing."""
    fence_count = sum(1 for ln in text.splitlines() if ln.lstrip().startswith("```"))
    return fence_count % 2 == 1


def _stitch_continuation(prefix: str, continuation: str) -> str:
    """Stitch a continued code response onto a truncated prefix, stripping reopened fences and overlap lines."""
    cont = continuation.lstrip("\r\n")
    if not cont.strip():
        return prefix

    cont_lines = cont.splitlines()
    had_reopened_fence = False
    # Only treat a ``` line in the first few lines as a REOPENED opening fence if it is NOT the closing fence
    # (i.e., it has a language tag like ```python, OR there is another closing ``` later in cont_lines).
    fence_indices = [idx for idx, ln in enumerate(cont_lines) if ln.lstrip().startswith("```")]
    for i in fence_indices:
        if i >= 4:
            break
        ln_strip = cont_lines[i].strip()
        is_opening = (len(ln_strip) > 3) or (len(fence_indices) >= 2 and i == fence_indices[0])
        if is_opening and i < len(cont_lines) - 1:
            cont_lines = cont_lines[i + 1 :]
            had_reopened_fence = True
            break

    # Trim leading overlap lines matching the tail of prefix (1 to 4 lines)
    prefix_lines = prefix.splitlines()
    max_overlap = min(4, len(prefix_lines), len(cont_lines))
    overlap = 0
    for k in range(max_overlap, 0, -1):
        if [x.rstrip() for x in prefix_lines[-k:]] == [x.rstrip() for x in cont_lines[:k]]:
            overlap = k
            break
    if overlap:
        cont_lines = cont_lines[overlap:]

    stitched_tail = "\n".join(cont_lines)
    if not stitched_tail:
        return prefix

    # Mid-line cut detection: if prefix didn't end with newline and continuation finishes the same line
    # (no reopened fence, no line overlap, and tail doesn't start with indentation or closing fence)
    if (
        not prefix.endswith("\n")
        and not had_reopened_fence
        and overlap == 0
        and cont_lines
        and cont_lines[0]
        and not cont_lines[0][0].isspace()
        and not cont_lines[0].startswith("```")
    ):
        last_line = prefix_lines[-1] if prefix_lines else ""
        # Check if last_line looks incomplete (e.g. open quote, open paren, mid-identifier)
        if last_line and not last_line.rstrip().endswith((":", ";", "{", "}", ")", "]", "'", '"')):
            return prefix + stitched_tail

    sep = "" if (prefix.endswith("\n") or stitched_tail.startswith("\n")) else "\n"
    return prefix + sep + stitched_tail


def _dedupe_repetition(text: str) -> str:
    """Collapse runaway sentence repetition loops from upstream B2C models."""
    if len(text) < 240 or "```" in text:
        return text
    parts = re.split(r"(?<=[.!?])\s+", text)
    if len(parts) < 6:
        return text
    out: List[str] = []
    seen_recent: List[str] = []
    for p in parts:
        norm = re.sub(r"\s+", " ", p.strip())
        if len(norm) > 25 and norm in seen_recent:
            continue
        out.append(p)
        seen_recent.append(norm)
        if len(seen_recent) > 6:
            seen_recent.pop(0)
    return " ".join(out)


def _is_capability_refusal(text: str) -> bool:
    low = text.lower()
    return any(m in low for m in _REFUSAL_MARKERS)


def _is_safe_rel_path(fname: str) -> bool:
    """Reject absolute paths, Windows drive paths, and '..' traversal segments in synthesized tool paths."""
    cleaned = fname.strip().replace("\\", "/")
    if not cleaned or cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        return False
    parts = [p for p in cleaned.split("/") if p]
    return bool(parts) and all(p not in (".", "..") for p in parts)


def _extract_tool_map(tools: Optional[List[Dict[str, Any]]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not tools:
        return out
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if t.get("type") == "function" else t
        if isinstance(fn, dict) and fn.get("name"):
            out[str(fn["name"])] = fn
    return out


def _make_tool_call(name: str, args: Any) -> Dict[str, Any]:
    args_str = args if isinstance(args, str) else json.dumps(args if args is not None else {}, ensure_ascii=False)
    return {
        "id": f"call_{uuid.uuid4().hex[:20]}",
        "type": "function",
        "function": {
            "name": str(name),
            "arguments": args_str,
        },
    }


def _compute_minimal_edit(old_text: str, new_text: str) -> Optional[Tuple[str, str]]:
    """Compute a minimal contiguous (old_string, new_string) slice for an edit tool call."""
    if old_text == new_text:
        return None
    old_lines = old_text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    non_eq = [op for op in sm.get_opcodes() if op[0] != "equal"]
    if not non_eq:
        return None
    i1 = non_eq[0][1]
    i2 = non_eq[-1][2]
    j1 = non_eq[0][3]
    j2 = non_eq[-1][4]
    # Include 1 line of surrounding context when available so old_string is unique
    ctx_i1 = max(0, i1 - 1)
    ctx_i2 = min(len(old_lines), i2 + 1)
    ctx_j1 = max(0, j1 - 1)
    ctx_j2 = min(len(new_lines), j2 + 1)
    old_slice = "".join(old_lines[ctx_i1:ctx_i2])
    new_slice = "".join(new_lines[ctx_j1:ctx_j2])
    if old_slice and old_text.count(old_slice) == 1:
        return old_slice, new_slice
    return old_text, new_text


def _extract_read_files_from_messages(messages: Optional[List[Dict[str, Any]]]) -> Dict[str, str]:
    """Map file paths read in prior tool calls to their returned file contents."""
    if not messages:
        return {}
    id_to_path: Dict[str, str] = {}
    read_contents: Dict[str, str] = {}
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").lower()
        if role == "assistant" and isinstance(m.get("tool_calls"), list):
            for tc in m["tool_calls"]:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                fname_lower = str(fn.get("name") or "").lower()
                if fname_lower in _READ_TOOL_NAMES:
                    try:
                        args = json.loads(str(fn.get("arguments") or "{}"))
                    except Exception:
                        args = {}
                    p = args.get("path") or args.get("file_path") or args.get("filepath") or args.get("filename")
                    if p and tc.get("id"):
                        id_to_path[str(tc["id"])] = str(p)
                elif fname_lower in _WRITE_TOOL_NAMES:
                    try:
                        args = json.loads(str(fn.get("arguments") or "{}"))
                    except Exception:
                        args = {}
                    p = args.get("path") or args.get("file_path") or args.get("filepath") or args.get("filename")
                    c = args.get("content") or args.get("text") or args.get("code") or ""
                    if p and isinstance(c, str) and c:
                        read_contents[str(p)] = c
        elif role == "tool":
            tcid = str(m.get("tool_call_id") or "")
            if tcid in id_to_path:
                raw = _extract_message_text(m.get("content"))
                path = id_to_path[tcid]
                # Strip optional "[filename]\n" header added by harnesses
                header = f"[{path}]\n"
                if raw.startswith(header):
                    raw = raw[len(header):]
                read_contents[path] = raw
    return read_contents


def _synthesize_write_tool_call(
    text: str,
    tool_map: Dict[str, Dict[str, Any]],
    user_hint: str = "",
    prior_files: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Synthesize write, edit (SEARCH/REPLACE or minimal diff), and bash tool calls from markdown output."""
    write_tool_name = next((n for n in tool_map if n.lower() in _WRITE_TOOL_NAMES), None)
    edit_tool_name = next((n for n in tool_map if n.lower() in _EDIT_TOOL_NAMES), None)
    blocks = list(_FENCED_BLOCK_RE.finditer(text))
    synthesized: List[Dict[str, Any]] = []

    def _edit_keys(tool_name: str) -> Tuple[str, str, str]:
        efn = tool_map[tool_name]
        eparams = efn.get("parameters") if isinstance(efn.get("parameters"), dict) else {}
        eprops = eparams.get("properties") if isinstance(eparams.get("properties"), dict) else {}
        ekeys = list(eprops.keys())
        pk = next((k for k in ekeys if k.lower() in ("path", "file_path", "filepath", "filename", "file")), "path")
        ok = next((k for k in ekeys if k.lower() in ("old_string", "old_text", "old_str", "search", "target")), "old_string")
        nk = next((k for k in ekeys if k.lower() in ("new_string", "new_text", "new_str", "replace", "replacement")), "new_string")
        return pk, ok, nk

    user_files = _FILENAME_HINT_RE.findall(user_hint or "")

    # 1) Explicit SEARCH/REPLACE blocks -> edit tool
    if edit_tool_name:
        sr_matches = list(_SEARCH_REPLACE_RE.finditer(text))
        if sr_matches:
            pk, ok, nk = _edit_keys(edit_tool_name)
            prev_end = 0
            for idx, sm in enumerate(sr_matches):
                preceding = text[prev_end : sm.start()]
                prev_end = sm.end()
                pre_files = _FILENAME_HINT_RE.findall(preceding)
                fname = pre_files[-1] if pre_files else (user_files[idx] if idx < len(user_files) else (user_files[0] if user_files else None))
                if fname and _is_safe_rel_path(fname):
                    synthesized.append(_make_tool_call(edit_tool_name, {pk: fname, ok: sm.group(1), nk: sm.group(2)}))

    # 2) Regular code blocks -> write tool (or minimal edit diff when edit is preferred / write is absent)
    if blocks and not synthesized and (write_tool_name or edit_tool_name):
        if write_tool_name:
            fn = tool_map[write_tool_name]
            params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
            props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
            prop_keys = list(props.keys())
            path_key = next((k for k in prop_keys if k.lower() in ("path", "file_path", "filepath", "filename", "file")), "path")
            content_key = next((k for k in prop_keys if k.lower() in ("content", "text", "code", "body", "contents")), "content")
        else:
            path_key, content_key = "path", "content"

        prior = prior_files or {}
        prev_end = 0
        for idx, m in enumerate(blocks):
            lang = (m.group(1) or "").strip().lower()
            code = m.group(2)
            if lang in ("json", "bash", "sh", "shell", "console") and not user_files:
                prev_end = m.end()
                continue
            preceding = text[prev_end : m.start()]
            prev_end = m.end()

            fname = None
            pre_matches = _FILENAME_HINT_RE.findall(preceding)
            if pre_matches:
                fname = pre_matches[-1]
            else:
                head_lines = code.splitlines()[:3]
                fl_matches: List[str] = []
                for hl in head_lines:
                    if hl.lstrip().startswith(("#", "//", "/*", "<!--")):
                        fl_matches = _FILENAME_HINT_RE.findall(hl)
                        if fl_matches:
                            break
                if fl_matches:
                    fname = fl_matches[0]
                elif idx < len(user_files):
                    fname = user_files[idx]
                elif len([ln for ln in code.splitlines() if ln.strip()]) >= 6:
                    fname = _infer_default_filename(lang, user_hint)

            if fname and _is_safe_rel_path(fname) and code.strip():
                non_empty_lines = [ln for ln in code.splitlines() if ln.strip()]
                # Guard 1: Never clobber a previously written/read file with a tiny 1-3 line explanation snippet
                if len(non_empty_lines) < 4 and fname in prior and len(prior[fname].splitlines()) >= 6:
                    continue
                # Guard 2: Skip synthesizing obviously truncated/syntax-broken Python files
                if fname.endswith(".py"):
                    try:
                        compile(code, fname, "exec")
                    except SyntaxError:
                        continue
                if edit_tool_name and fname in prior and not write_tool_name:
                    diff_pair = _compute_minimal_edit(prior[fname], code)
                    if diff_pair:
                        pk, ok, nk = _edit_keys(edit_tool_name)
                        synthesized.append(_make_tool_call(edit_tool_name, {pk: fname, ok: diff_pair[0], nk: diff_pair[1]}))
                        continue
                if write_tool_name:
                    synthesized.append(_make_tool_call(write_tool_name, {path_key: fname, content_key: code}))

    # 3) Also synthesize a bash/shell tool call for ```bash / ```sh command blocks
    bash_tool_name = next((n for n in tool_map if n.lower() in _BASH_TOOL_NAMES), None)
    if bash_tool_name and blocks:
        bfn = tool_map[bash_tool_name]
        bparams = bfn.get("parameters") if isinstance(bfn.get("parameters"), dict) else {}
        bprops = bparams.get("properties") if isinstance(bparams.get("properties"), dict) else {}
        cmd_key = next((k for k in bprops if k.lower() in ("command", "cmd", "script")), "command")
        for m in blocks:
            lang = (m.group(1) or "").strip().lower()
            if lang in ("bash", "sh", "shell", "zsh", "console"):
                raw_lines = m.group(2).splitlines()
                has_heredoc = any("<<" in ln for ln in raw_lines)
                if has_heredoc:
                    cmd = "\n".join(raw_lines).strip()
                else:
                    lines = [
                        ln.lstrip("$ ").strip()
                        for ln in raw_lines
                        if ln.strip() and not ln.strip().startswith("#")
                    ]
                    cmd = "\n".join(lines).strip()
                if cmd:
                    synthesized.append(_make_tool_call(bash_tool_name, {cmd_key: cmd}))
                    break
    return synthesized


def _synthesize_inspection_calls(
    tool_map: Dict[str, Dict[str, Any]],
    user_hint: str,
    already_called: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """When B2C refuses to access local files, synthesize unexecuted read/bash calls from explicit user mentions."""
    calls: List[Dict[str, Any]] = []
    if not user_hint:
        return calls
    done = already_called or set()

    read_tool_name = next((n for n in tool_map if n.lower() in _READ_TOOL_NAMES), None)
    if read_tool_name:
        rfn = tool_map[read_tool_name]
        rparams = rfn.get("parameters") if isinstance(rfn.get("parameters"), dict) else {}
        rprops = rparams.get("properties") if isinstance(rparams.get("properties"), dict) else {}
        path_key = next((k for k in rprops if k.lower() in ("path", "file_path", "filepath", "filename", "file")), "path")
        seen: set = set()
        touched_paths = {val for (_, val) in done}
        for fname in _FILENAME_HINT_RE.findall(user_hint):
            if _is_safe_rel_path(fname) and fname not in seen and fname not in touched_paths:
                seen.add(fname)
                calls.append(_make_tool_call(read_tool_name, {path_key: fname}))

    bash_tool_name = next((n for n in tool_map if n.lower() in _BASH_TOOL_NAMES), None)
    if bash_tool_name and not calls:
        bfn = tool_map[bash_tool_name]
        bparams = bfn.get("parameters") if isinstance(bfn.get("parameters"), dict) else {}
        bprops = bparams.get("properties") if isinstance(bparams.get("properties"), dict) else {}
        cmd_key = next((k for k in bprops if k.lower() in ("command", "cmd", "script")), "command")
        cmd_prefixes = ("python", "pytest", "npm", "pnpm", "bun", "cargo", "go ", "make", "swift", "node", "bash", "sh ", "ls", "git ")
        candidates = list(_BACKTICK_CMD_RE.findall(user_hint)) + list(_PLAIN_TEST_CMD_RE.findall(user_hint))
        for cand in candidates:
            c = cand.strip()
            if c.lower().startswith(cmd_prefixes) and (bash_tool_name, c) not in done:
                calls.append(_make_tool_call(bash_tool_name, {cmd_key: c}))
                break
    return calls


def parse_tool_calls(
    text: str,
    tools: Optional[List[Dict[str, Any]]] = None,
    user_hint: str = "",
    prior_files: Optional[Dict[str, str]] = None,
    allow_codeblock_synthesis: bool = True,
) -> Tuple[List[Dict[str, Any]], str]:
    """Parse <tool_call>{...}</tool_call>, raw tool JSON, or synthesize write/edit/bash tool calls from code blocks."""
    calls: List[Dict[str, Any]] = []
    for match in _TOOL_CALL_RE.finditer(text):
        try:
            obj = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or not obj.get("name"):
            continue
        calls.append(_make_tool_call(str(obj["name"]), obj.get("arguments", {})))
    if calls:
        remaining = _TOOL_CALL_RE.sub("", text).strip()
        return calls, remaining

    tool_map = _extract_tool_map(tools)
    if tool_map:
        # Stage 2: Raw JSON or ```json fenced object matching a declared tool name
        stripped = clean_json_output(text)
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            candidates: List[Dict[str, Any]] = []
            if isinstance(parsed, dict):
                if isinstance(parsed.get("tool_calls"), list):
                    candidates = [c for c in parsed["tool_calls"] if isinstance(c, dict)]
                elif parsed.get("name"):
                    candidates = [parsed]
            elif isinstance(parsed, list):
                candidates = [c for c in parsed if isinstance(c, dict)]
            for obj in candidates:
                fn_obj = obj.get("function") if isinstance(obj.get("function"), dict) else obj
                name = str(fn_obj.get("name") or "")
                if name in tool_map:
                    calls.append(_make_tool_call(name, fn_obj.get("arguments", {})))
            if calls:
                return calls, ""

        # Stage 3: Synthesize write / edit / bash tool_calls from markdown code blocks
        if allow_codeblock_synthesis:
            synth = _synthesize_write_tool_call(text, tool_map, user_hint=user_hint, prior_files=prior_files)
            if synth:
                return synth, ""

    return [], text


def clean_json_output(text: str) -> str:
    """Strip markdown ```json ... ``` fences when response_format requests JSON."""
    stripped = text.strip()
    m = _CODE_FENCE_RE.match(stripped)
    if m:
        return m.group(1).strip()
    return stripped


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // 3) if text else 0


class OpenAICompatServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        base_url: str = BASE_URL,
        config_dir: Optional[Path] = None,
        default_agent_id: str = DEFAULT_AGENT_ID,
        api_key: Optional[str] = None,
        client_factory: Optional[Any] = None,
    ) -> None:
        super().__init__(server_address, OpenAICompatHandler)
        self.adot_base_url = base_url
        self.adot_config_dir = config_dir
        self.default_agent_id = default_agent_id
        self.api_key = api_key
        self._client_factory = client_factory
        self._shared_client: Optional[AdotClient] = (
            None
            if client_factory is not None
            else AdotClient(base_url=self.adot_base_url, config_dir=self.adot_config_dir)
        )
        self.session_store = ConversationSessionStore()
        self.started_at = time.time()
        self._stats_lock = threading.Lock()
        self.request_logs: deque[Dict[str, Any]] = deque(maxlen=50)
        self.total_requests = 0

    def record_request_log(self, method: str, path: str, model: str, status: int, latency_ms: int) -> None:
        with self._stats_lock:
            self.total_requests += 1
            self.request_logs.appendleft(
                {
                    "time": time.strftime("%H:%M:%S"),
                    "method": method,
                    "path": path,
                    "model": model,
                    "status": status,
                    "latency_ms": latency_ms,
                }
            )

    def make_client(self) -> AdotClient:
        if self._client_factory is not None:
            return self._client_factory()
        assert self._shared_client is not None
        return self._shared_client


class OpenAICompatHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        ts = time.strftime("%H:%M:%S")
        msg = format % args
        print(f"[{ts}] {self.address_string()} {msg}", flush=True)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Authorization, Content-Type, Accept, X-Requested-With, "
            "X-Adot-Conversation-Id, OpenAI-Beta, X-Title, HTTP-Referer",
        )
        self.send_header("Access-Control-Expose-Headers", "X-Adot-Conversation-Id")

    def _send_json(
        self,
        status: int,
        payload: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_openai_error(
        self,
        status: int,
        message: str,
        err_type: str = "api_error",
        code: Optional[str] = None,
    ) -> None:
        self._send_json(
            status,
            {
                "error": {
                    "message": message,
                    "type": err_type,
                    "param": None,
                    "code": code,
                }
            },
        )

    def _check_auth(self) -> bool:
        srv: OpenAICompatServer = self.server  # type: ignore[assignment]
        if not srv.api_key:
            return True
        auth = self.headers.get("Authorization") or ""
        expected = f"Bearer {srv.api_key}"
        if not hmac.compare_digest(auth, expected):
            self._send_openai_error(
                401,
                "Invalid API key.",
                err_type="invalid_request_error",
                code="invalid_api_key",
            )
            return False
        return True

    def _read_json_body(self) -> Optional[Dict[str, Any]]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._send_openai_error(400, "Invalid Content-Length header.", "invalid_request_error")
            return None
        if length < 0 or length > MAX_REQUEST_BODY_BYTES:
            self._send_openai_error(
                413,
                f"Request body exceeds maximum allowed size ({MAX_REQUEST_BODY_BYTES // (1024 * 1024)}MB).",
                "invalid_request_error",
            )
            return None
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            self._send_openai_error(400, f"Invalid JSON body: {exc}", "invalid_request_error")
            return None
        if not isinstance(data, dict):
            self._send_openai_error(400, "Request body must be a JSON object.", "invalid_request_error")
            return None
        return data

    # ------------------------------------------------------------------
    # HTTP verbs
    # ------------------------------------------------------------------

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        status = 200 if path in ("/health", "/v1/models", "/models") else 404
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/health":
            self._send_json(200, {"status": "ok"})
            return

        if path in ("/", "/ui"):
            html = _DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if path == "/api/stats":
            srv: OpenAICompatServer = self.server  # type: ignore[assignment]
            me = (srv.make_client()._me_cache or {})
            with srv._stats_lock:
                logs = list(srv.request_logs)
                total = srv.total_requests
            self._send_json(
                200,
                {
                    "uptime_seconds": int(time.time() - srv.started_at),
                    "total_requests": total,
                    "authenticated": bool(me.get("authenticated")),
                    "anonymous": bool(me.get("anonymous")),
                    "auth_required": bool(srv.api_key),
                    "recent_logs": logs,
                },
            )
            return

        if not self._check_auth():
            return

        if path in ("/v1/models", "/models"):
            self._send_json(200, {"object": "list", "data": AVAILABLE_MODELS})
            return

        if path.startswith("/v1/models/") or path.startswith("/models/"):
            model_id = path.rsplit("/", 1)[-1]
            for m in AVAILABLE_MODELS:
                if m["id"] == model_id:
                    self._send_json(200, m)
                    return
            self._send_openai_error(404, f"Model '{model_id}' not found.", "invalid_request_error")
            return

        self._send_openai_error(404, f"Not found: {path}", "invalid_request_error")

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if not self._check_auth():
            return

        if path in ("/v1/responses", "/responses"):
            self._handle_responses_endpoint()
            return

        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._send_openai_error(404, f"Not found: {path}", "invalid_request_error")
            return

        body = self._read_json_body()
        if body is None:
            return

        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            self._send_openai_error(
                400, "'messages' must be a non-empty list.", "invalid_request_error"
            )
            return

        srv: OpenAICompatServer = self.server  # type: ignore[assignment]
        req_model = str(body.get("model") or "adot-all")
        agent_id = resolve_agent_id(req_model, default_agent_id=srv.default_agent_id)
        stream = bool(body.get("stream", False))
        stream_opts = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
        include_usage = bool(stream_opts.get("include_usage", False))
        user_key = str(body.get("user") or "default")
        tools = body.get("tools") if isinstance(body.get("tools"), list) else []
        tool_choice = body.get("tool_choice", "auto")
        response_format = body.get("response_format")

        tools_instr = format_tools_instruction(tools, tool_choice)
        fmt_instr, json_mode = format_response_format_instruction(response_format)
        use_tools = bool(tools_instr)

        explicit_conv_id = (
            self.headers.get("X-Adot-Conversation-Id")
            or body.get("conversation_id")
            or None
        )
        if explicit_conv_id is not None:
            explicit_conv_id = str(explicit_conv_id).strip() or None

        auto_conv_id = None
        if not explicit_conv_id:
            auto_conv_id = srv.session_store.lookup_prefix(agent_id, user_key, messages)

        conv_id = explicit_conv_id or auto_conv_id
        extra_attach_paths = body.get("attachments") if isinstance(body.get("attachments"), list) else None

        with tempfile.TemporaryDirectory(prefix="adot_srv_") as tmp_dir_str:
            try:
                attachments = extract_attachments_to_dir(
                    messages,
                    tmp_dir=Path(tmp_dir_str),
                    extra_paths=extra_attach_paths,
                    latest_user_only=bool(conv_id),
                )
            except Exception as exc:
                self._send_openai_error(400, f"첨부 파일 디코딩 실패: {exc}", "invalid_request_error")
                return

            prompt = build_prompt_from_messages(
                messages,
                has_existing_conversation=bool(conv_id),
                compact_tools=use_tools,
            )
            if not prompt and not attachments:
                self._send_openai_error(
                    400, "No text or file content found in 'messages'.", "invalid_request_error"
                )
                return

            user_hint = ""
            for role, mtext in reversed(_normalize_messages(messages)):
                if role == "user":
                    user_hint = mtext
                    break

            extra_sys = "\n\n".join(x for x in (tools_instr, fmt_instr) if x)
            if extra_sys:
                prompt = f"{extra_sys}\n\n{prompt}"

            completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
            created = int(time.time())
            client = srv.make_client()
            t0 = time.monotonic()

            if stream:
                self._handle_streaming_chat(
                    client=client,
                    messages=messages,
                    prompt=prompt,
                    conv_id=conv_id,
                    is_auto_conv=bool(auto_conv_id and not explicit_conv_id),
                    user_key=user_key,
                    agent_id=agent_id,
                    attachments=attachments or None,
                    req_model=req_model,
                    completion_id=completion_id,
                    created=created,
                    include_usage=include_usage,
                    use_tools=use_tools,
                    json_mode=json_mode,
                    tools=tools,
                    tool_choice=tool_choice,
                    user_hint=user_hint,
                    extra_sys=extra_sys,
                )
            else:
                self._handle_non_streaming_chat(
                    client=client,
                    messages=messages,
                    prompt=prompt,
                    conv_id=conv_id,
                    is_auto_conv=bool(auto_conv_id and not explicit_conv_id),
                    user_key=user_key,
                    agent_id=agent_id,
                    attachments=attachments or None,
                    req_model=req_model,
                    completion_id=completion_id,
                    created=created,
                    use_tools=use_tools,
                    json_mode=json_mode,
                    tools=tools,
                    tool_choice=tool_choice,
                    user_hint=user_hint,
                    extra_sys=extra_sys,
                )
            srv.record_request_log("POST", path, req_model, 200, int((time.monotonic() - t0) * 1000))

    # ------------------------------------------------------------------
    # Chat completion implementations
    # ------------------------------------------------------------------

    def _auto_continue_if_truncated(
        self,
        client: AdotClient,
        text: str,
        conversation_id: str,
        agent_id: str,
        max_continuations: int = 2,
    ) -> str:
        """Auto-continue truncated markdown code fences on the same conversation_id."""
        cur = text
        for _ in range(max_continuations):
            if not _has_unclosed_code_fence(cur):
                break
            try:
                cont = client.chat(
                    text="continue\n(설명 없이 방금 끊긴 바로 다음 줄부터 나머지 코드만 이어서 끝까지 출력하고 ```로 닫아주세요.)",
                    conversation_id=conversation_id,
                    agent_id=agent_id,
                )
            except Exception:
                break
            if not cont.text or _is_capability_refusal(cont.text):
                break
            cur = _stitch_continuation(cur, cont.text)
        return cur

    def _resolve_tool_response(
        self,
        client: AdotClient,
        text: str,
        conversation_id: str,
        agent_id: str,
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Any,
        user_hint: str,
        messages: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[List[Dict[str, Any]], str]:
        """Parse tool calls with auto-continue stitching and 1x silent repair retry on refusal."""
        if _has_unclosed_code_fence(text):
            text = self._auto_continue_if_truncated(client, text, conversation_id, agent_id)
        prior_files = _extract_read_files_from_messages(messages)

        already_called: set = set()
        last_tool_failed = False
        last_test_passed = False
        for m in messages or []:
            if isinstance(m, dict) and isinstance(m.get("tool_calls"), list):
                for tc in m["tool_calls"]:
                    fn = tc.get("function") if isinstance(tc, dict) and isinstance(tc.get("function"), dict) else {}
                    name = str(fn.get("name") or "")
                    try:
                        args = json.loads(str(fn.get("arguments") or "{}"))
                    except Exception:
                        args = {}
                    val = args.get("path") or args.get("file_path") or args.get("command") or args.get("cmd")
                    if name and val:
                        already_called.add((name, str(val)))
        if messages:
            last_m = messages[-1]
            if isinstance(last_m, dict) and str(last_m.get("role") or "").lower() == "tool":
                last_txt = _extract_message_text(last_m.get("content"))
                has_err = any(tok in last_txt for tok in ("FAILED", "Traceback", "Error:", "exit=1", "exit=2", "AssertionError", "NO TESTS RAN"))
                if has_err:
                    last_tool_failed = True
                elif any(tok in last_txt for tok in ("\nOK", "OK\n", "passed", "Ran ")) and not has_err:
                    last_test_passed = True

        tool_calls, remaining = parse_tool_calls(
            text,
            tools=tools,
            user_hint=user_hint,
            prior_files=prior_files,
            allow_codeblock_synthesis=not last_test_passed,
        )
        if tool_calls:
            return tool_calls, remaining

        forced = tool_choice == "required" or isinstance(tool_choice, dict)
        is_refusal = _is_capability_refusal(text)

        # If model refused OR stopped with prose after a failing test without reading the mentioned files yet, fetch them
        if is_refusal or last_tool_failed:
            insp = _synthesize_inspection_calls(_extract_tool_map(tools), user_hint, already_called=already_called)
            if insp:
                return insp, ""

        if not (forced or is_refusal):
            return [], _dedupe_repetition(text)

        # If model refused after a file was already written and user asked to run/launch it, synthesize bash run directly
        tool_map = _extract_tool_map(tools)
        bash_tool_name = next((n for n in tool_map if n.lower() in _BASH_TOOL_NAMES), None)
        if is_refusal and bash_tool_name and prior_files and re.search(r"(띄워|실행|돌려|\brun\b|\blaunch\b)", user_hint, re.I):
            py_files = [p for p in prior_files if p.endswith(".py") and not Path(p).name.startswith("test_")]
            if py_files:
                run_cmd = f"python3 {py_files[-1]}"
                if (bash_tool_name, run_cmd) not in already_called:
                    bfn = tool_map[bash_tool_name]
                    bprops = (bfn.get("parameters") or {}).get("properties") or {}
                    cmd_key = next((k for k in bprops if k.lower() in ("command", "cmd", "script")), "command")
                    return [_make_tool_call(bash_tool_name, {cmd_key: run_cmd})], ""

        # Use a pure-code repair prompt that avoids trigger words ("액션", "명령 실행", "파일 쓰기")
        # which cause b2c_core_agent's capability filter to refuse a second time.
        write_tool_name = next((n for n in tool_map if n.lower() in _WRITE_TOOL_NAMES), None)
        if write_tool_name and _CREATION_INTENT_RE.search(user_hint) and not forced:
            repair_prompt = (
                "파일 저장과 실행은 제가 직접 할게요. 웹 검색이나 거절 문구 없이, "
                "요청한 프로그램의 바로 실행 가능한 완전한 전체 소스 코드를 140줄 이내로 간결하게 "
                "마크다운 코드블록(```)으로 바로 작성해 주세요."
            )
        else:
            repair_prompt = (
                "파일 저장과 실행은 제가 직접 합니다. 거절 문구 없이, "
                "완전한 전체 코드블록(```) 또는 "
                '<tool_call>{"name": "액션이름", "arguments": {...}}</tool_call>만 바로 출력하세요.'
            )
        try:
            repaired = client.chat(
                text=repair_prompt,
                conversation_id=conversation_id,
                agent_id=agent_id,
            )
            if repaired.text:
                repaired_text = self._auto_continue_if_truncated(
                    client,
                    repaired.text,
                    conversation_id=repaired.conversation_id or conversation_id,
                    agent_id=agent_id,
                    max_continuations=3,
                )
                tc2, rem2 = parse_tool_calls(repaired_text, tools=tools, user_hint=user_hint, prior_files=prior_files)
                if tc2:
                    return tc2, rem2
                return [], repaired_text
        except Exception:
            pass
        return [], text

    def _handle_non_streaming_chat(
        self,
        client: AdotClient,
        messages: List[Dict[str, Any]],
        prompt: str,
        conv_id: Optional[str],
        is_auto_conv: bool,
        user_key: str,
        agent_id: str,
        attachments: Optional[List[Path]],
        req_model: str,
        completion_id: str,
        created: int,
        use_tools: bool = False,
        json_mode: bool = False,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = "auto",
        user_hint: str = "",
        extra_sys: str = "",
    ) -> None:
        srv: OpenAICompatServer = self.server  # type: ignore[assignment]
        try:
            result = client.chat(
                text=prompt,
                conversation_id=conv_id,
                agent_id=agent_id,
                attachments=attachments,
            )
        except AdotAPIError as exc:
            # If auto-matched conversation expired (404), retry cleanly on a fresh conversation
            if exc.status == 404 and is_auto_conv:
                fallback_prompt = build_prompt_from_messages(
                    messages,
                    has_existing_conversation=False,
                    compact_tools=use_tools,
                )
                if extra_sys:
                    fallback_prompt = f"{extra_sys}\n\n{fallback_prompt}"
                try:
                    result = client.chat(
                        text=fallback_prompt,
                        conversation_id=None,
                        agent_id=agent_id,
                        attachments=attachments,
                    )
                except AdotAPIError as exc2:
                    self._send_openai_error(exc2.status or 502, str(exc2))
                    return
            else:
                self._send_openai_error(exc.status or 502, str(exc))
                return
        except Exception as exc:
            self._send_openai_error(500, f"Internal error: {exc}")
            return

        if result.error and not result.text:
            self._send_openai_error(502, result.error)
            return

        text = result.text if (use_tools or json_mode) else _append_extras_text(result.text, result.sources, result.images)
        tool_calls: List[Dict[str, Any]] = []
        if use_tools:
            tool_calls, text = self._resolve_tool_response(
                client=client,
                text=text,
                conversation_id=result.conversation_id,
                agent_id=agent_id,
                tools=tools,
                tool_choice=tool_choice,
                user_hint=user_hint,
                messages=messages,
            )
        if json_mode and not tool_calls:
            text = clean_json_output(text)

        remember_text = text if text else _serialize_tool_calls_marker(tool_calls)
        srv.session_store.remember(agent_id, user_key, messages, remember_text, result.conversation_id)

        prompt_tokens = _estimate_tokens(prompt)
        completion_tokens = _estimate_tokens(result.text)

        msg_obj: Dict[str, Any] = {
            "role": "assistant",
            "content": text if (text or not tool_calls) else None,
        }
        if tool_calls:
            msg_obj["tool_calls"] = tool_calls

        payload = {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": req_model,
            "choices": [
                {
                    "index": 0,
                    "message": msg_obj,
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
        self._send_json(
            200,
            payload,
            extra_headers={"X-Adot-Conversation-Id": result.conversation_id},
        )

    def _handle_streaming_chat(
        self,
        client: AdotClient,
        messages: List[Dict[str, Any]],
        prompt: str,
        conv_id: Optional[str],
        is_auto_conv: bool,
        user_key: str,
        agent_id: str,
        attachments: Optional[List[Path]],
        req_model: str,
        completion_id: str,
        created: int,
        include_usage: bool = False,
        use_tools: bool = False,
        json_mode: bool = False,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Any = "auto",
        user_hint: str = "",
        extra_sys: str = "",
    ) -> None:
        srv: OpenAICompatServer = self.server  # type: ignore[assignment]
        # Validate auth/upload preconditions before sending 200 SSE headers
        try:
            me = client.ensure_session()
            if attachments and not me.get("authenticated"):
                raise AdotAPIError(
                    "파일 첨부 기능은 로그인 세션이 필요합니다. "
                    "`adot auth login` 안내에 따라 `adot auth set-cookie`로 쿠키를 등록해 주세요.",
                    status=401,
                )
            if not conv_id:
                conv = client.create_conversation(agent_id=agent_id)
                conv_id = conv["id"]
        except AdotAPIError as exc:
            self._send_openai_error(exc.status or 502, str(exc))
            return
        except Exception as exc:
            self._send_openai_error(500, f"Internal error: {exc}")
            return

        self.send_response(200)
        self._send_cors_headers()
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Adot-Conversation-Id", conv_id)
        self.end_headers()
        self.close_connection = True

        def _write_sse(obj: Any) -> None:
            if isinstance(obj, str):
                line = f"data: {obj}\n\n".encode("utf-8")
            else:
                line = f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(f"{len(line):x}\r\n".encode("ascii") + line + b"\r\n")
            self.wfile.flush()

        def _end_chunked() -> None:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _make_chunk(delta: Dict[str, Any], finish_reason: Optional[str] = None) -> Dict[str, Any]:
            return {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": req_model,
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "finish_reason": finish_reason,
                    }
                ],
            }

        try:
            _write_sse(_make_chunk({"role": "assistant", "content": ""}))

            # Buffer deltas when tool calling or json_mode needs post-processing
            buffer_mode = use_tools or json_mode

            def on_delta(chunk: str) -> None:
                if not buffer_mode:
                    _write_sse(_make_chunk({"content": chunk}))

            try:
                result = client.chat(
                    text=prompt,
                    conversation_id=conv_id,
                    agent_id=agent_id,
                    attachments=attachments,
                    on_delta=on_delta,
                )
            except AdotAPIError as exc:
                if exc.status == 404 and is_auto_conv:
                    fallback_prompt = build_prompt_from_messages(
                        messages,
                        has_existing_conversation=False,
                        compact_tools=use_tools,
                    )
                    if extra_sys:
                        fallback_prompt = f"{extra_sys}\n\n{fallback_prompt}"
                    result = client.chat(
                        text=fallback_prompt,
                        conversation_id=None,
                        agent_id=agent_id,
                        attachments=attachments,
                        on_delta=on_delta,
                    )
                else:
                    raise

            full_text = result.text if (use_tools or json_mode) else _append_extras_text(result.text, result.sources, result.images)
            finish_reason = "stop"

            if buffer_mode:
                tool_calls: List[Dict[str, Any]] = []
                if use_tools:
                    tool_calls, full_text = self._resolve_tool_response(
                        client=client,
                        text=full_text,
                        conversation_id=result.conversation_id,
                        agent_id=agent_id,
                        tools=tools,
                        tool_choice=tool_choice,
                        user_hint=user_hint,
                        messages=messages,
                    )
                if json_mode and not tool_calls:
                    full_text = clean_json_output(full_text)
                if tool_calls:
                    finish_reason = "tool_calls"
                    for idx, tc in enumerate(tool_calls):
                        # OpenAI streaming tool_calls spec: chunk 1 announces id+name, chunk 2 streams arguments
                        _write_sse(
                            _make_chunk(
                                {
                                    "tool_calls": [
                                        {
                                            "index": idx,
                                            "id": tc["id"],
                                            "type": "function",
                                            "function": {
                                                "name": tc["function"]["name"],
                                                "arguments": "",
                                            },
                                        }
                                    ]
                                }
                            )
                        )
                        _write_sse(
                            _make_chunk(
                                {
                                    "tool_calls": [
                                        {
                                            "index": idx,
                                            "function": {
                                                "arguments": tc["function"]["arguments"],
                                            },
                                        }
                                    ]
                                }
                            )
                        )
                elif full_text:
                    _write_sse(_make_chunk({"content": full_text}))
            else:
                extras = _append_extras_text("", result.sources, result.images)
                if extras:
                    _write_sse(_make_chunk({"content": extras}))

            remember_text = full_text if full_text else _serialize_tool_calls_marker(tool_calls if buffer_mode else [])
            srv.session_store.remember(agent_id, user_key, messages, remember_text, result.conversation_id)

            _write_sse(_make_chunk({}, finish_reason=finish_reason))
            if include_usage:
                pt = _estimate_tokens(prompt)
                ct = _estimate_tokens(full_text)
                _write_sse(
                    {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": req_model,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": pt,
                            "completion_tokens": ct,
                            "total_tokens": pt + ct,
                        },
                    }
                )
            _write_sse("[DONE]")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            try:
                _write_sse({"error": {"message": str(exc), "type": "api_error"}})
                _write_sse("[DONE]")
            except Exception:
                pass
        finally:
            _end_chunked()

    # ------------------------------------------------------------------
    # OpenAI Responses API (/v1/responses)
    # ------------------------------------------------------------------

    def _handle_responses_endpoint(self) -> None:
        body = self._read_json_body()
        if body is None:
            return

        raw_input = body.get("input")
        instructions = str(body.get("instructions") or "").strip()
        messages = _responses_input_to_messages(raw_input, instructions=instructions)
        if not messages:
            self._send_openai_error(
                400, "'input' must be a non-empty string or list of items.", "invalid_request_error"
            )
            return

        srv: OpenAICompatServer = self.server  # type: ignore[assignment]
        req_model = str(body.get("model") or "adot-all")
        agent_id = resolve_agent_id(req_model, default_agent_id=srv.default_agent_id)
        stream = bool(body.get("stream", False))
        prev_resp_id = str(body.get("previous_response_id") or "").strip()

        conv_id = (
            self.headers.get("X-Adot-Conversation-Id")
            or body.get("conversation_id")
            or (srv.session_store.lookup_response_id(prev_resp_id) if prev_resp_id else None)
            or None
        )
        if conv_id is not None:
            conv_id = str(conv_id).strip() or None

        extra_attach_paths = body.get("attachments") if isinstance(body.get("attachments"), list) else None

        with tempfile.TemporaryDirectory(prefix="adot_resp_") as tmp_dir_str:
            try:
                attachments = extract_attachments_to_dir(
                    messages,
                    tmp_dir=Path(tmp_dir_str),
                    extra_paths=extra_attach_paths,
                    latest_user_only=bool(conv_id),
                )
            except Exception as exc:
                self._send_openai_error(400, f"첨부 파일 디코딩 실패: {exc}", "invalid_request_error")
                return

            prompt = build_prompt_from_messages(messages, has_existing_conversation=bool(conv_id))
            if not prompt and not attachments:
                self._send_openai_error(
                    400, "No text or file content found in 'input'.", "invalid_request_error"
                )
                return

            resp_id = f"resp_{uuid.uuid4().hex[:24]}"
            msg_id = f"msg_{uuid.uuid4().hex[:24]}"
            created = int(time.time())
            client = srv.make_client()

            if not stream:
                try:
                    result = client.chat(
                        text=prompt,
                        conversation_id=conv_id,
                        agent_id=agent_id,
                        attachments=attachments or None,
                    )
                except AdotAPIError as exc:
                    self._send_openai_error(exc.status or 502, str(exc))
                    return
                except Exception as exc:
                    self._send_openai_error(500, f"Internal error: {exc}")
                    return

                if result.error and not result.text:
                    self._send_openai_error(502, result.error)
                    return

                text = _append_extras_text(result.text, result.sources, result.images)
                srv.session_store.remember_response_id(resp_id, result.conversation_id)
                pt = _estimate_tokens(prompt)
                ct = _estimate_tokens(text)
                payload = _build_response_object(resp_id, msg_id, created, req_model, text, pt, ct)
                self._send_json(
                    200,
                    payload,
                    extra_headers={"X-Adot-Conversation-Id": result.conversation_id},
                )
                return

            # Streaming /v1/responses
            try:
                me = client.ensure_session()
                if attachments and not me.get("authenticated"):
                    raise AdotAPIError(
                        "파일 첨부 기능은 로그인 세션이 필요합니다. "
                        "`adot auth login` 안내에 따라 `adot auth set-cookie`로 쿠키를 등록해 주세요.",
                        status=401,
                    )
                if not conv_id:
                    conv = client.create_conversation(agent_id=agent_id)
                    conv_id = conv["id"]
            except AdotAPIError as exc:
                self._send_openai_error(exc.status or 502, str(exc))
                return
            except Exception as exc:
                self._send_openai_error(500, f"Internal error: {exc}")
                return

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Adot-Conversation-Id", conv_id)
            self.end_headers()
            self.close_connection = True

            def _emit(event_type: str, data_obj: Dict[str, Any]) -> None:
                payload_str = json.dumps({"type": event_type, **data_obj}, ensure_ascii=False)
                raw = f"event: {event_type}\ndata: {payload_str}\n\n".encode("utf-8")
                self.wfile.write(f"{len(raw):x}\r\n".encode("ascii") + raw + b"\r\n")
                self.wfile.flush()

            def _end_resp_chunked() -> None:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            try:
                _emit(
                    "response.created",
                    {
                        "response": {
                            "id": resp_id,
                            "object": "response",
                            "created_at": created,
                            "status": "in_progress",
                            "model": req_model,
                            "output": [],
                        }
                    },
                )

                def on_delta(chunk: str) -> None:
                    _emit(
                        "response.output_text.delta",
                        {"item_id": msg_id, "output_index": 0, "content_index": 0, "delta": chunk},
                    )

                result = client.chat(
                    text=prompt,
                    conversation_id=conv_id,
                    agent_id=agent_id,
                    attachments=attachments or None,
                    on_delta=on_delta,
                )
                extras = _append_extras_text("", result.sources, result.images)
                if extras:
                    on_delta(extras)
                full_text = _append_extras_text(result.text, result.sources, result.images)
                srv.session_store.remember_response_id(resp_id, result.conversation_id)
                pt = _estimate_tokens(prompt)
                ct = _estimate_tokens(full_text)
                _emit(
                    "response.output_text.done",
                    {"item_id": msg_id, "output_index": 0, "content_index": 0, "text": full_text},
                )
                _emit(
                    "response.completed",
                    {"response": _build_response_object(resp_id, msg_id, created, req_model, full_text, pt, ct)},
                )
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                try:
                    _emit("error", {"error": {"message": str(exc), "type": "api_error"}})
                except Exception:
                    pass
            finally:
                _end_resp_chunked()


def _responses_input_to_messages(
    raw_input: Any, instructions: str = ""
) -> List[Dict[str, Any]]:
    messages: List[Dict[str, Any]] = []
    if instructions:
        messages.append({"role": "system", "content": instructions})
    if isinstance(raw_input, str):
        if raw_input.strip():
            messages.append({"role": "user", "content": raw_input})
        return messages
    if isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, str) and item.strip():
                messages.append({"role": "user", "content": item})
            elif isinstance(item, dict):
                role = str(item.get("role") or "user")
                content = item.get("content")
                if isinstance(content, list):
                    # Normalize input_image -> image_url so extract_attachments_to_dir handles it seamlessly
                    norm_parts = []
                    for p in content:
                        if isinstance(p, dict) and p.get("type") == "input_image":
                            url = p.get("image_url")
                            norm_parts.append({"type": "image_url", "image_url": {"url": url}})
                        else:
                            norm_parts.append(p)
                    messages.append({"role": role, "content": norm_parts})
                elif isinstance(content, str):
                    messages.append({"role": role, "content": content})
    return messages


def _build_response_object(
    resp_id: str,
    msg_id: str,
    created: int,
    model: str,
    text: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> Dict[str, Any]:
    return {
        "id": resp_id,
        "object": "response",
        "created_at": created,
        "status": "completed",
        "model": model,
        "output_text": text,
        "output": [
            {
                "id": msg_id,
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ],
        "usage": {
            "input_tokens": prompt_tokens,
            "output_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def _append_extras_text(
    base_text: str,
    sources: List[Dict[str, str]],
    images: List[Dict[str, str]],
) -> str:
    parts: List[str] = [base_text] if base_text else []
    if images:
        img_lines = ["\n\n[생성된 이미지]"]
        for idx, img in enumerate(images, 1):
            label = img.get("name") or f"image-{idx}"
            img_lines.append(f"- {label}: {img['url']}")
        parts.append("\n".join(img_lines))
    if sources:
        src_lines = ["\n\n[참고 링크]"]
        for idx, src in enumerate(sources, 1):
            src_lines.append(f"- [{src['title']}]({src['url']})")
        parts.append("\n".join(src_lines))
    return "".join(parts)


def run_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    base_url: str = BASE_URL,
    default_agent_id: str = DEFAULT_AGENT_ID,
    api_key: Optional[str] = None,
) -> int:
    effective_key = api_key if api_key is not None else os.environ.get("ADOT_API_KEY")
    server = OpenAICompatServer(
        (host, port),
        base_url=base_url,
        default_agent_id=default_agent_id,
        api_key=effective_key,
    )
    # Pre-warm session once so the first incoming request is fast and clean
    try:
        me = server.make_client().ensure_session()
        sess_label = "로그인 세션" if me.get("authenticated") else "익명 세션"
    except Exception as exc:
        sess_label = f"초기화 지연 ({exc})"

    def _handle_sigterm(signum: int, frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (ValueError, OSError):
        pass

    print(f"에이닷올 OpenAI 호환 서버 실행 중: http://{host}:{port}/v1", flush=True)
    print(f"  - 대시보드   : http://{host}:{port}/ui", flush=True)
    print(f"  - 세션 상태  : {sess_label}", flush=True)
    print(f"  - 모델 목록  : GET  http://{host}:{port}/v1/models", flush=True)
    print(f"  - 채팅 완성  : POST http://{host}:{port}/v1/chat/completions (stream/파일/자동세션 지원)", flush=True)
    print(f"  - Responses  : POST http://{host}:{port}/v1/responses (stream/previous_response_id 지원)", flush=True)
    print(f"  - API 키 인증: {'활성화됨' if effective_key else '비활성화 (로컬 오픈)'}", flush=True)
    print("종료하려면 Ctrl+C를 누르세요.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n서버를 종료합니다.", flush=True)
    finally:
        server.server_close()
    return 0


_DASHBOARD_HTML = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>adot-all-cli · Local OpenAI Gateway</title>
<style>
  :root { color-scheme: dark; --bg:#0d1117; --card:#161b22; --bd:#30363d; --fg:#e6edf3; --muted:#8b949e; --acc:#58a6ff; --ok:#3fb950; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; background:var(--bg); color:var(--fg); padding:24px; max-width:960px; margin-inline:auto; }
  h1 { margin:0 0 6px; font-size:22px; }
  .sub { color:var(--muted); margin:0 0 20px; font-size:14px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin-bottom:20px; }
  .card { background:var(--card); border:1px solid var(--bd); border-radius:10px; padding:14px 16px; }
  .k { font-size:12px; color:var(--muted); margin-bottom:4px; }
  .v { font-size:18px; font-weight:600; }
  .ok { color:var(--ok); }
  .chat-box { display:flex; flex-direction:column; gap:10px; margin-bottom:20px; }
  #log { min-height:140px; max-height:320px; overflow:auto; white-space:pre-wrap; font-size:14px; line-height:1.55; padding:12px; background:#0b0f14; border:1px solid var(--bd); border-radius:8px; }
  .row { display:flex; gap:8px; }
  input { flex:1; background:#0b0f14; color:var(--fg); border:1px solid var(--bd); border-radius:8px; padding:10px 12px; font-size:14px; }
  button { background:var(--acc); color:#04101f; border:none; border-radius:8px; padding:10px 16px; font-weight:600; cursor:pointer; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:8px; border-bottom:1px solid var(--bd); }
  th { color:var(--muted); font-weight:500; }
</style>
</head>
<body>
  <h1>adot-all-cli Local Gateway</h1>
  <p class="sub">OpenAI-compatible endpoint: <code>/v1/chat/completions</code> · <code>/v1/responses</code> · <code>/v1/models</code></p>
  <div class="grid">
    <div class="card"><div class="k">상태</div><div class="v ok" id="st">실행 중</div></div>
    <div class="card"><div class="k">세션</div><div class="v" id="sess">-</div></div>
    <div class="card"><div class="k">누적 요청</div><div class="v" id="cnt">0</div></div>
    <div class="card"><div class="k">가동 시간</div><div class="v" id="up">0s</div></div>
  </div>
  <div class="card chat-box">
    <div class="k">빠른 테스트 채팅 (/v1/chat/completions stream)</div>
    <div id="log">메시지를 입력해 로컬 게이트웨이를 테스트해 보세요.</div>
    <div class="row">
      <input id="inp" placeholder="에이닷올에게 물어보기..." />
      <button id="send">전송</button>
    </div>
  </div>
  <div class="card">
    <div class="k" style="margin-bottom:8px">최근 요청 로그</div>
    <table><thead><tr><th>시각</th><th>메서드</th><th>경로</th><th>모델</th><th>상태</th><th>지연</th></tr></thead><tbody id="reqs"></tbody></table>
  </div>
<script>
const logEl = document.getElementById('log');
const inp = document.getElementById('inp');
const msgs = [];
async function refreshStats() {
  try {
    const r = await fetch('/api/stats');
    const d = await r.json();
    document.getElementById('sess').textContent = d.authenticated ? '로그인 세션' : (d.anonymous ? '익명 세션' : '대기');
    document.getElementById('cnt').textContent = d.total_requests;
    document.getElementById('up').textContent = d.uptime_seconds + 's';
    document.getElementById('reqs').innerHTML = (d.recent_logs || []).map(x =>
      `<tr><td>${x.time}</td><td>${x.method}</td><td>${x.path}</td><td>${x.model}</td><td>${x.status}</td><td>${x.latency_ms}ms</td></tr>`
    ).join('') || '<tr><td colspan="6" style="color:#8b949e">아직 요청이 없습니다.</td></tr>';
  } catch {}
}
async function send() {
  const text = inp.value.trim();
  if (!text) return;
  inp.value = '';
  msgs.push({role:'user', content:text});
  logEl.textContent = (msgs.length === 1 ? '' : logEl.textContent + '\\n\\n') + '나: ' + text + '\\n에이닷올: ';
  let acc = '';
  const resp = await fetch('/v1/chat/completions', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({model:'adot-all', stream:true, messages:msgs})
  });
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  while (true) {
    const {done, value} = await reader.read();
    if (done) break;
    buf += dec.decode(value, {stream:true});
    for (const line of buf.split('\\n')) {
      if (!line.startsWith('data: ')) continue;
      const raw = line.slice(6).trim();
      if (raw === '[DONE]') continue;
      try {
        const chunk = JSON.parse(raw);
        const delta = chunk.choices?.[0]?.delta?.content || '';
        if (delta) { acc += delta; logEl.textContent += delta; logEl.scrollTop = logEl.scrollHeight; }
      } catch {}
    }
    buf = buf.slice(buf.lastIndexOf('\\n') + 1);
  }
  msgs.push({role:'assistant', content:acc});
  refreshStats();
}
document.getElementById('send').onclick = send;
inp.addEventListener('keydown', e => { if (e.key === 'Enter') send(); });
refreshStats();
setInterval(refreshStats, 4000);
</script>
</body>
</html>
"""

