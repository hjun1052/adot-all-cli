"""Command-line interface and interactive REPL for https://all.adot.ai."""

from __future__ import annotations

import argparse
import glob
import html as html_lib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import readline  # noqa: F401 — enables line editing & history in input()
except ImportError:
    pass

from . import __version__
from .client import AdotAPIError, AdotClient, BASE_URL, DEFAULT_AGENT_ID, ChatResult, get_default_config_dir
from .coder import FileEdit, run_coding_loop, scan_project_tree
from .markdown import StreamingMarkdownRenderer
from .mcp_server import (
    get_mcp_client_targets,
    get_mcp_install_status,
    install_mcp_clients,
    run_mcp_server,
    uninstall_mcp_clients,
)
from .server import DEFAULT_HOST, DEFAULT_PORT, run_server
from .service import (
    STDERR_LOG,
    STDOUT_LOG,
    extract_cookie_from_curl,
    install_service,
    read_clipboard,
    service_status,
    start_service,
    stop_service,
    uninstall_service,
    write_clipboard,
)
from .updater import DEFAULT_BRANCH, check_for_updates, maybe_check_update_notice, perform_update

SUBCOMMANDS = {
    "chat",
    "list",
    "ls",
    "history",
    "rename",
    "delete",
    "rm",
    "auth",
    "note",
    "memory",
    "task",
    "profile",
    "call",
    "download",
    "serve",
    "service",
    "update",
    "mcp",
    "preset",
    "cmd",
    "export",
    "code",
}

BUILTIN_PRESETS: Dict[str, str] = {
    "sum": "핵심 내용을 빠짐없이 간결한 불릿 포인트 3~5개로 요약해줘.",
    "ko": "자연스럽고 정확한 한국어로 번역해줘. 불필요한 설명 없이 번역문만 출력해줘.",
    "en": "Translate into natural, idiomatic English. Output only the translation without extra commentary.",
    "commit": "주어진 git diff를 분석해 Conventional Commits 형식(feat/fix/refactor/docs/chore)으로 간결한 커밋 메시지 1개만 제안해줘.",
    "review": "시니어 엔지니어 관점에서 버그, 보안 이슈, 엣지 케이스, 개선점을 우선순위별로 코드 리뷰해줘.",
    "explain": "이 코드 또는 개념이 어떻게 동작하는지 핵심 구조와 흐름 중심으로 알기 쉽게 설명해줘.",
}

_FILE_MENTION_RE = re.compile(r"(?<!\S)@([A-Za-z0-9_./\\~:*?-]+)")

_DANGEROUS_CMD_PATTERNS = [
    re.compile(r"\brm\s+-[^\s]*r[^\s]*f", re.IGNORECASE),
    re.compile(r"\brm\s+-[^\s]*f[^\s]*r", re.IGNORECASE),
    re.compile(r"\bsudo\s+rm\b", re.IGNORECASE),
    re.compile(r"\bmkfs\b", re.IGNORECASE),
    re.compile(r"\bdd\s+if=", re.IGNORECASE),
    re.compile(r">\s*/dev/(sd|disk|nvme)", re.IGNORECASE),
    re.compile(r"\bFormat-Volume\b", re.IGNORECASE),
    re.compile(r"\bRemove-Item\b.*-Recurse.*-Force", re.IGNORECASE),
    re.compile(r":\(\)\s*\{"),
]


def is_dangerous_command(command: str) -> bool:
    return any(p.search(command) for p in _DANGEROUS_CMD_PATTERNS)


def find_project_context(start_dir: Optional[Path] = None, max_bytes: int = 16 * 1024) -> Optional[Tuple[Path, str]]:
    """Walk up from start_dir (up to 5 levels or git root) for .adot.md or ADOT.md."""
    cur = (start_dir or Path.cwd()).resolve()
    for _ in range(6):
        for fname in (".adot.md", "ADOT.md"):
            cand = cur / fname
            if cand.is_file():
                try:
                    raw = cand.read_bytes()[:max_bytes].decode("utf-8", errors="replace").strip()
                    if raw:
                        return cand, raw
                except OSError:
                    pass
        if (cur / ".git").exists() or cur.parent == cur:
            break
        cur = cur.parent
    return None


def load_presets(config_dir: Optional[Path] = None) -> Dict[str, str]:
    presets = dict(BUILTIN_PRESETS)
    p_file = (config_dir or get_default_config_dir()) / "presets.json"
    if p_file.exists():
        try:
            custom = json.loads(p_file.read_text(encoding="utf-8"))
            if isinstance(custom, dict):
                for k, v in custom.items():
                    if isinstance(k, str) and isinstance(v, str):
                        presets[k] = v
        except Exception:
            pass
    return presets


def save_custom_preset(name: str, prompt: str, config_dir: Optional[Path] = None) -> Path:
    p_file = (config_dir or get_default_config_dir()) / "presets.json"
    p_file.parent.mkdir(parents=True, exist_ok=True)
    custom: Dict[str, str] = {}
    if p_file.exists():
        try:
            data = json.loads(p_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                custom = {str(k): str(v) for k, v in data.items()}
        except Exception:
            pass
    custom[name] = prompt
    p_file.write_text(json.dumps(custom, ensure_ascii=False, indent=2), encoding="utf-8")
    return p_file


def remove_custom_preset(name: str, config_dir: Optional[Path] = None) -> bool:
    p_file = (config_dir or get_default_config_dir()) / "presets.json"
    if not p_file.exists():
        return False
    try:
        data = json.loads(p_file.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict) or name not in data:
        return False
    del data[name]
    p_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return True


def expand_file_mentions(text: str, max_bytes_per_file: int = 128 * 1024, max_glob_files: int = 10) -> str:
    """Expand inline @path/to/file or @src/*.py glob mentions into fenced file content blocks."""
    attached_blocks: List[str] = []
    seen: set[Path] = set()

    def _add_file(display_name: str, candidate: Path) -> bool:
        if not candidate.is_file():
            return False
        resolved = candidate.resolve()
        if resolved in seen:
            return True
        try:
            raw = resolved.read_bytes()
            if b"\x00" in raw[:4096]:
                return False
            seen.add(resolved)
            content = raw[:max_bytes_per_file].decode("utf-8", errors="replace")
            if len(raw) > max_bytes_per_file:
                content += "\n... (truncated)"
            attached_blocks.append(f"### File: {display_name}\n```\n{content}\n```")
            return True
        except OSError:
            return False

    def _replace(match: re.Match) -> str:
        raw_path = match.group(1).rstrip(".,;:!?)")
        if "*" in raw_path or "?" in raw_path:
            matches = sorted(glob.glob(os.path.expanduser(raw_path), recursive=True))
            added_any = False
            count = 0
            for m_path in matches:
                if count >= max_glob_files:
                    break
                if _add_file(m_path, Path(m_path)):
                    added_any = True
                    count += 1
            return raw_path if added_any else match.group(0)

        candidate = Path(raw_path).expanduser()
        if _add_file(raw_path, candidate):
            return raw_path
        return match.group(0)

    cleaned = _FILE_MENTION_RE.sub(_replace, text)
    if not attached_blocks:
        return text
    return cleaned + "\n\n" + "\n\n".join(attached_blocks)


_WIN_ANSI_ENABLED: Optional[bool] = None


def _configure_console() -> None:
    """Ensure UTF-8 output and ANSI escape support on Windows/Linux/macOS."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass

    global _WIN_ANSI_ENABLED
    if os.name == "nt" and _WIN_ANSI_ENABLED is None:
        _WIN_ANSI_ENABLED = False
        if os.environ.get("WT_SESSION") or os.environ.get("ANSICON") or os.environ.get("TERM_PROGRAM"):
            _WIN_ANSI_ENABLED = True
        else:
            try:
                import ctypes

                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                for handle_id in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
                    handle = kernel32.GetStdHandle(handle_id)
                    mode = ctypes.c_uint32()
                    if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
                        if kernel32.SetConsoleMode(handle, mode.value | 0x0004):
                            _WIN_ANSI_ENABLED = True
            except Exception:
                pass


def _use_color(stream: Any) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if not (hasattr(stream, "isatty") and stream.isatty()):
        return False
    if os.name == "nt":
        return bool(_WIN_ANSI_ENABLED)
    return True


def _c(text: str, code: str, stream: Any = sys.stderr) -> str:
    if not _use_color(stream):
        return text
    return f"\033[{code}m{text}\033[0m"


class ProgressLine:
    """Single-line ephemeral progress indicator on stderr."""

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled and hasattr(sys.stderr, "isatty") and sys.stderr.isatty()
        self._active = False

    def update(self, text: str, status: str) -> None:
        if not self.enabled:
            return
        if status == "done":
            self.clear()
            return
        sys.stderr.write(f"\r\033[K{_c('⋯ ' + text, '2;36', sys.stderr)}")
        sys.stderr.flush()
        self._active = True

    def clear(self) -> None:
        if self._active:
            sys.stderr.write("\r\033[K")
            sys.stderr.flush()
            self._active = False


def _run_turn(
    client: AdotClient,
    prompt: str,
    conversation_id: Optional[str],
    agent_id: str,
    attachments: Optional[List[Path]] = None,
    save_images_dir: Optional[Path] = None,
    show_progress: bool = True,
    as_json: bool = False,
    render_markdown: bool = True,
) -> ChatResult:
    progress = ProgressLine(enabled=show_progress and not as_json)
    md_renderer = StreamingMarkdownRenderer(
        stream=sys.stdout,
        enabled=(render_markdown and not as_json and _use_color(sys.stdout)),
    )
    started_text = False

    def on_progress(text: str, status: str) -> None:
        if not started_text:
            progress.update(text, status)

    def on_resume(attempt: int) -> None:
        if not started_text:
            progress.update(f"연결이 끊겨 재연결 중이에요 ({attempt})...", "in_progress")

    def on_delta(chunk: str) -> None:
        nonlocal started_text
        if not started_text:
            progress.clear()
            started_text = True
        if not as_json:
            md_renderer.feed(chunk)

    try:
        result = client.chat(
            text=prompt,
            conversation_id=conversation_id,
            agent_id=agent_id,
            attachments=attachments,
            on_delta=on_delta,
            on_progress=on_progress,
            on_resume=on_resume,
        )
    except KeyboardInterrupt:
        progress.clear()
        if not as_json:
            md_renderer.finish()
            sys.stderr.write(f"\n{_c('[취소됨]', '33', sys.stderr)}\n")
        raise
    finally:
        progress.clear()

    saved_image_paths: List[str] = []
    if save_images_dir and result.images:
        out_dir = Path(save_images_dir).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        for idx, img in enumerate(result.images, 1):
            target_ref = img.get("drive_file_id") or img.get("url") or ""
            if not target_ref:
                continue
            fname = img.get("name") or f"adot_image_{idx}.png"
            try:
                saved = client.download_file(target_ref, out_dir / fname)
                saved_image_paths.append(str(saved))
            except AdotAPIError as exc:
                if not as_json:
                    sys.stderr.write(f"{_c('이미지 저장 실패:', '33', sys.stderr)} {exc}\n")

    if as_json:
        print(
            json.dumps(
                {
                    "conversation_id": result.conversation_id,
                    "dialog_id": result.dialog_id,
                    "text": result.text,
                    "ended": result.ended,
                    "error": result.error,
                    "sources": result.sources,
                    "images": result.images,
                    "saved_images": saved_image_paths,
                    "cards": result.cards,
                    "resumed_count": result.resumed_count,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return result

    if started_text:
        if md_renderer.enabled:
            md_renderer.finish()
        elif not result.text.endswith("\n"):
            sys.stdout.write("\n")
            sys.stdout.flush()

    if result.cards:
        sys.stdout.write("\n")
        for card in result.cards:
            hdr = card.get("title") or card.get("template_id") or "카드"
            sys.stdout.write(f"{_c('[카드]', '1;35', sys.stdout)} {hdr}\n")
            if card.get("description"):
                sys.stdout.write(f"  {card['description']}\n")
            if card.get("buttons"):
                btns = " | ".join(f"[{b}]" for b in card["buttons"])
                sys.stdout.write(f"  {_c('선택지:', '2', sys.stdout)} {btns}\n")
        sys.stdout.flush()

    if result.images:
        sys.stdout.write("\n")
        sys.stdout.write(_c("생성된 이미지:", "1;36", sys.stdout) + "\n")
        for idx, img in enumerate(result.images, 1):
            label = img.get("name") or img.get("drive_file_id") or f"image-{idx}"
            sys.stdout.write(f"  [{idx}] {label} - {img['url']}\n")
        if saved_image_paths:
            sys.stdout.write(_c("저장된 경로:", "32", sys.stdout) + "\n")
            for p in saved_image_paths:
                sys.stdout.write(f"  - {p}\n")
        sys.stdout.flush()

    if result.sources:
        sys.stdout.write("\n")
        sys.stdout.write(_c("참고 링크:", "2", sys.stdout) + "\n")
        for idx, src in enumerate(result.sources, 1):
            sys.stdout.write(f"  [{idx}] {src['title']} - {src['url']}\n")
        sys.stdout.flush()

    if result.error:
        sys.stderr.write(f"{_c('오류:', '31', sys.stderr)} {result.error}\n")
    elif not started_text and not result.sources and not result.images and not result.cards:
        sys.stderr.write(
            f"{_c('안내:', '33', sys.stderr)} 텍스트 응답이 없습니다 (웹 전용 카드 응답일 수 있습니다).\n"
        )

    return result


# ------------------------------------------------------------------
# Subcommand handlers
# ------------------------------------------------------------------


def _print_conversations(client: AdotClient, agent_id: str, limit: int = 20) -> List[Dict[str, Any]]:
    server_resp = client.list_conversations(agent_id=agent_id, limit=limit)
    items: List[Dict[str, Any]] = server_resp.get("items") or []
    state = client.load_state()
    last_id = state.get("last_conversation_id")

    if items:
        print(_c("서버 대화 목록:", "1;36", sys.stdout))
        for idx, item in enumerate(items, 1):
            cid = item.get("id", "")
            title = (item.get("title") or "").strip() or "새로운 대화"
            ts = (item.get("last_message_at") or item.get("created_at") or "")[:19].replace("T", " ")
            mark = _c("*", "32", sys.stdout) if cid == last_id else " "
            print(f" {mark} {idx:2d}. {title}  {_c(cid, '2', sys.stdout)}  {_c(ts, '2', sys.stdout)}")
        return items

    recents: List[Dict[str, Any]] = state.get("recent_conversations", [])[:limit]
    if not recents:
        print("저장된 대화가 없습니다.")
        return []

    print(_c("최근 로컬 대화 목록 (익명 세션은 서버 목록 대신 로컬 기록을 표시합니다):", "1;36", sys.stdout))
    for idx, item in enumerate(recents, 1):
        cid = item.get("id", "")
        title = (item.get("title") or "").strip() or "새로운 대화"
        ts = item.get("updated_at") or ""
        mark = _c("*", "32", sys.stdout) if cid == last_id else " "
        print(f" {mark} {idx:2d}. {title}  {_c(cid, '2', sys.stdout)}  {_c(ts, '2', sys.stdout)}")
    return recents


def _print_history(client: AdotClient, conv_id: str) -> None:
    msgs = client.list_messages(conv_id)
    # API returns newest first; reverse to chronological order
    msgs = list(reversed(msgs))
    printed = 0
    for m in msgs:
        role = m.get("role")
        content = m.get("content") or []
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        text = "\n".join(t for t in texts if t).strip()
        if not text:
            continue
        label = _c("나", "1;34", sys.stdout) if role == "user" else _c("에이닷올", "1;32", sys.stdout)
        print(f"{label}: {text}\n")
        printed += 1
    if printed == 0:
        print("표시할 메시지가 없습니다.")


def _print_auth_status(client: AdotClient) -> None:
    me = client.ensure_session()
    auth_type = me.get("authentication_type", "NONE")
    authenticated = bool(me.get("authenticated"))
    anonymous = bool(me.get("anonymous"))
    print(f"서비스 URL : {client.base_url}")
    print(f"인증 상태  : {'로그인됨' if authenticated else ('익명 세션 (게스트)' if anonymous else '미인증')}")
    print(f"인증 타입  : {auth_type}")
    if authenticated:
        sub = ((me.get("introspection") or {}).get("ext") or {}).get("usr") or me.get("sub")
        if sub:
            print(f"사용자 ID  : {sub}")
    print(f"쿠키 파일  : {client.cookie_path}")


def _handle_auth(client: AdotClient, args: argparse.Namespace) -> int:
    action = args.auth_action or "status"
    if action == "status":
        _print_auth_status(client)
        return 0
    if action == "logout":
        client.clear_session()
        print("세션 쿠키를 삭제했습니다. 다음 실행 시 새 익명 세션이 자동 생성됩니다.")
        return 0
    if action == "login":
        login_url = f"{client.base_url}/login"
        print(f"브라우저에서 로그인 페이지를 엽니다: {login_url}")
        print("로그인 완료 후 개발자 도구(Network 탭 -> /api/me 요청 우클릭 -> Copy as cURL)를 복사한 뒤")
        print("아래 명령만 실행하면 쿠키가 자동 등록됩니다:")
        print("  adot auth import-curl --clipboard")
        print("(또는 Cookie 헤더만 직접 등록: adot auth set-cookie 'SESSION=...; DEVICE_SERIAL_NUMBER=...')")
        try:
            webbrowser.open(login_url)
        except Exception:
            pass
        return 0
    if action == "import-curl":
        raw_input = args.cookie
        if getattr(args, "clipboard", False):
            try:
                raw_input = read_clipboard()
            except RuntimeError as exc:
                print(str(exc), file=sys.stderr)
                return 1
        elif not raw_input:
            if not sys.stdin.isatty():
                raw_input = sys.stdin.read()
            else:
                print("브라우저에서 복사한 cURL 명령을 붙여넣고 Ctrl+D를 누르세요:")
                raw_input = sys.stdin.read()
        cookie_val = extract_cookie_from_curl(raw_input or "")
        if not cookie_val:
            print("입력에서 Cookie 헤더를 찾지 못했습니다. Copy as cURL 내용을 확인해 주세요.", file=sys.stderr)
            return 1
        me = client.set_raw_cookie_header(cookie_val)
        print("cURL에서 쿠키를 추출해 저장했습니다.")
        _print_auth_status(client)
        return 0 if (me.get("authenticated") or me.get("anonymous")) else 1
    if action == "set-cookie":
        raw_cookie = args.cookie
        if not raw_cookie:
            if not sys.stdin.isatty():
                raw_cookie = sys.stdin.read().strip()
            else:
                raw_cookie = input("Cookie 헤더 값을 붙여넣으세요: ").strip()
        if not raw_cookie:
            print("쿠키 값이 비어 있습니다.", file=sys.stderr)
            return 1
        me = client.set_raw_cookie_header(raw_cookie)
        print("쿠키를 저장했습니다.")
        _print_auth_status(client)
        return 0 if (me.get("authenticated") or me.get("anonymous")) else 1
    print(f"알 수 없는 auth 명령: {action}", file=sys.stderr)
    return 1


def _handle_memory(client: AdotClient, rest: List[str]) -> int:
    p = argparse.ArgumentParser(prog="adot memory", description="에이닷올 장기기억(메모리) 조회·삭제·설정 (로그인 필요)")
    sub = p.add_subparsers(dest="mem_cmd")

    p_list = sub.add_parser("list", help="저장된 장기기억 목록 조회")
    p_list.add_argument("--agent", default=DEFAULT_AGENT_ID)
    p_list.add_argument("--json", dest="as_json", action="store_true")

    p_del = sub.add_parser("delete", help="특정 메모리 ID 삭제 (복수 지정 가능)")
    p_del.add_argument("ids", nargs="+", help="삭제할 memory_id")
    p_del.add_argument("--agent", default=DEFAULT_AGENT_ID)

    p_clear = sub.add_parser("clear", help="저장된 장기기억 전체 삭제")
    p_clear.add_argument("--agent", default=DEFAULT_AGENT_ID)
    p_clear.add_argument("-y", "--yes", action="store_true", help="확인 프롬프트 생략")

    sub.add_parser("on", help="에피소딕 장기기억 켜기")
    sub.add_parser("off", help="에피소딕 장기기억 끄기")
    p_st = sub.add_parser("status", help="장기기억 설정 상태 확인")
    p_st.add_argument("--json", dest="as_json", action="store_true")

    if not rest:
        rest = ["list"]
    ns = p.parse_args(rest)
    cmd = ns.mem_cmd or "list"

    if cmd == "list":
        items = client.list_memories(agent_id=getattr(ns, "agent", DEFAULT_AGENT_ID))
        if getattr(ns, "as_json", False):
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return 0
        if not items:
            print("저장된 장기기억이 없습니다.")
            return 0
        for idx, m in enumerate(items, 1):
            if isinstance(m, dict):
                mid = m.get("memory_id") or m.get("id") or "-"
                content = m.get("content") or m.get("summary") or m.get("memory") or json.dumps(m, ensure_ascii=False)
                cat = m.get("category") or m.get("type") or ""
                cat_s = f"[{cat}] " if cat else ""
                print(f"{idx:2d}. {cat_s}{content}  {_c(str(mid), '2', sys.stdout)}")
            else:
                print(f"{idx:2d}. {m}")
        return 0

    if cmd == "delete":
        if len(ns.ids) == 1:
            client.delete_memory(ns.ids[0], agent_id=ns.agent)
        else:
            client.delete_memories(ns.ids, agent_id=ns.agent)
        print(f"장기기억 {len(ns.ids)}건을 삭제했습니다.")
        return 0

    if cmd == "clear":
        if not ns.yes:
            ans = input("저장된 모든 장기기억을 삭제할까요? [y/N] ").strip().lower()
            if ans not in ("y", "yes"):
                print("취소했습니다.")
                return 0
        client.delete_all_memories(agent_id=ns.agent)
        print("모든 장기기억을 삭제했습니다.")
        return 0

    if cmd in ("on", "off"):
        enabled = cmd == "on"
        client.set_episodic_memory(enabled)
        print(f"에피소딕 장기기억을 {'켰습니다' if enabled else '껐습니다'}.")
        return 0

    if cmd == "status":
        settings = client.get_user_settings()
        if getattr(ns, "as_json", False):
            print(json.dumps(settings, ensure_ascii=False, indent=2))
            return 0
        em = settings.get("episodicMemory")
        print(f"에피소딕 장기기억 : {'ON' if em else 'OFF'}")
        return 0

    return 0


def _handle_task(client: AdotClient, rest: List[str]) -> int:
    p = argparse.ArgumentParser(prog="adot task", description="에이닷올 태스크 보드 조회 (로그인 필요)")
    sub = p.add_subparsers(dest="task_cmd")

    p_list = sub.add_parser("list", help="태스크 보드 전체 또는 상태별 목록 조회")
    p_list.add_argument("--status", choices=["approval", "in_progress", "finished"], default=None)
    p_list.add_argument("--json", dest="as_json", action="store_true")

    p_show = sub.add_parser("show", help="특정 goal_id 상세 조회")
    p_show.add_argument("goal_id", help="태스크 goal_id")
    p_show.add_argument("--json", dest="as_json", action="store_true")

    if not rest:
        rest = ["list"]
    ns = p.parse_args(rest)
    cmd = ns.task_cmd or "list"

    if cmd == "show":
        data = client.get_task_goal(ns.goal_id)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if getattr(ns, "status", None):
        data = client.get_task_board_section(ns.status)
        if getattr(ns, "as_json", False):
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0
        items = data.get("items") or []
        print(_c(f"[{ns.status}] ({len(items)}건)", "1;36", sys.stdout))
        for idx, it in enumerate(items, 1):
            gid = it.get("goal_id") or it.get("id") or "-"
            title = it.get("title") or it.get("summary") or it.get("name") or str(it)
            print(f"  {idx:2d}. {title}  {_c(str(gid), '2', sys.stdout)}")
        return 0

    board = client.get_task_board()
    if getattr(ns, "as_json", False):
        print(json.dumps(board, ensure_ascii=False, indent=2))
        return 0

    labels = [("approval", "승인 대기"), ("in_progress", "진행 중"), ("finished", "완료")]
    total_shown = 0
    for key, label in labels:
        sec = board.get(key) if isinstance(board.get(key), dict) else {}
        items = sec.get("items") or []
        count = sec.get("count", len(items))
        print(_c(f"■ {label} ({count}건)", "1;36", sys.stdout))
        for idx, it in enumerate(items, 1):
            gid = it.get("goal_id") or it.get("id") or "-"
            title = it.get("title") or it.get("summary") or it.get("name") or json.dumps(it, ensure_ascii=False)
            print(f"  {idx:2d}. {title}  {_c(str(gid), '2', sys.stdout)}")
            total_shown += 1
    if total_shown == 0:
        print("표시할 태스크가 없습니다.")
    return 0


def _handle_profile(client: AdotClient, rest: List[str]) -> int:
    p = argparse.ArgumentParser(prog="adot profile", description="에이닷올 프로필·페르소나·알림 상태 조회 (로그인 필요)")
    p.add_argument("--json", dest="as_json", action="store_true")
    p.add_argument("--mark-read", action="store_true", help="미읽음 알림 전체 읽음 처리")
    ns = p.parse_args(rest)

    if ns.mark_read:
        client.mark_notifications_read()
        print("모든 알림을 읽음 처리했습니다.")
        return 0

    me = client.ensure_session()
    settings = client.get_user_settings()
    unread = client.get_unread_notifications()
    try:
        personas = client.get_personas()
    except Exception:
        personas = None

    if ns.as_json:
        print(
            json.dumps(
                {"me": me, "settings": settings, "unread_notifications": unread, "personas": personas},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(_c("에이닷올 프로필", "1;36", sys.stdout))
    print(f"  세션 상태         : {'로그인됨' if me.get('authenticated') else '익명'}")
    print(f"  에피소딕 장기기억 : {'ON' if settings.get('episodicMemory') else 'OFF'}")
    print(f"  미읽음 알림       : {'있음' if unread else '없음'}")
    if isinstance(personas, dict) and isinstance(personas.get("personas"), list):
        print(f"  등록 페르소나 수  : {len(personas['personas'])}개")
    return 0


def _format_duration(seconds: Any) -> str:
    try:
        sec = int(seconds)
    except (TypeError, ValueError):
        return ""
    if sec < 0:
        return ""
    mins, rem = divmod(sec, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}시간 {mins}분 {rem}초"
    if mins:
        return f"{mins}분 {rem}초"
    return f"{rem}초"


def _handle_call(client: AdotClient, rest: List[str]) -> int:
    p = argparse.ArgumentParser(prog="adot call", description="에이닷올 대리 통화 내역 조회 (로그인 필요)")
    sub = p.add_subparsers(dest="call_cmd")

    p_list = sub.add_parser("list", help="대리 통화 내역 목록 조회")
    p_list.add_argument("-n", "--limit", type=int, default=20, help="최대 개수 (기본 20)")
    p_list.add_argument("--json", dest="as_json", action="store_true")

    p_show = sub.add_parser("show", help="특정 대리 통화 상세 및 대화 내역 보기")
    p_show.add_argument("conv_id", help="통화 대화 ID")
    p_show.add_argument("--json", dest="as_json", action="store_true")

    if not rest:
        rest = ["list"]
    ns = p.parse_args(rest)
    cmd = ns.call_cmd or "list"
    as_json = getattr(ns, "as_json", False)

    if cmd == "list":
        res = client.list_call_history(limit=ns.limit)
        items = res.get("items") or []
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if not items:
            print("대리 통화 내역이 없습니다.")
            return 0
        for idx, it in enumerate(items, 1):
            cid = it.get("id") or "-"
            title = it.get("title") or "(제목 없음)"
            peer = " · ".join(
                x for x in (it.get("callee_name"), it.get("callee_phone")) if x
            )
            dur = _format_duration(it.get("duration"))
            ts = str(it.get("created_at") or it.get("last_message_at") or "")[:19]
            meta_parts = [x for x in (peer, dur, ts) if x]
            meta = f"  [{ ' | '.join(meta_parts) }]" if meta_parts else ""
            print(f"{idx:2d}. {title}{meta}  {_c(str(cid), '2', sys.stdout)}")
        return 0

    if cmd == "show":
        conv = client.get_conversation(ns.conv_id)
        msgs = list(reversed(client.list_messages(ns.conv_id)))
        if as_json:
            print(json.dumps({"conversation": conv, "messages": msgs}, ensure_ascii=False, indent=2))
            return 0
        if isinstance(conv, dict):
            title = conv.get("title") or "(제목 없음)"
            print(_c(str(title), "1;36", sys.stdout))
            peer = " · ".join(
                x for x in (conv.get("callee_name"), conv.get("callee_phone")) if x
            )
            if peer:
                print(f"  통화 상대 : {peer}")
            dur = _format_duration(conv.get("duration"))
            if dur:
                print(f"  통화 시간 : {dur}")
            ts = conv.get("created_at") or conv.get("last_message_at")
            if ts:
                print(f"  통화 일시 : {ts}")
            print()
        if not msgs:
            print("(대화 내용이 없습니다)")
            return 0
        for m in msgs:
            role = m.get("role", "?")
            content = m.get("content") or []
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            body = "\n".join(t for t in texts if t).strip()
            if not body:
                continue
            label = _c("나", "1;36", sys.stdout) if role == "user" else _c("에이닷올", "1;32", sys.stdout)
            print(f"[{label}] {body}\n")
        return 0

    return 1


def _handle_note(client: AdotClient, rest: List[str]) -> int:
    p = argparse.ArgumentParser(prog="adot note", description="에이닷올 노트 조회 및 검색 (로그인 필요)")
    sub = p.add_subparsers(dest="note_cmd")

    p_list = sub.add_parser("list", help="노트 목록 조회")
    p_list.add_argument("--page", type=int, default=0)
    p_list.add_argument("--size", type=int, default=10)
    p_list.add_argument("--json", dest="as_json", action="store_true")

    p_show = sub.add_parser("show", help="노트 상세 및 요약 보기")
    p_show.add_argument("note_id", help="노트 ID")
    p_show.add_argument("--json", dest="as_json", action="store_true")

    p_tr = sub.add_parser("transcript", help="노트 전체 녹취록 보기")
    p_tr.add_argument("note_id", help="노트 ID")
    p_tr.add_argument("--json", dest="as_json", action="store_true")

    p_search = sub.add_parser("search", help="노트 검색")
    p_search.add_argument("query", nargs="+", help="검색어")
    p_search.add_argument("--json", dest="as_json", action="store_true")

    p_folders = sub.add_parser("folders", help="노트 폴더 목록")
    p_folders.add_argument("--json", dest="as_json", action="store_true")

    p_quota = sub.add_parser("quota", help="노트 사용량 조회")
    p_quota.add_argument("--json", dest="as_json", action="store_true")

    p_up = sub.add_parser("upload", help="오디오 파일 업로드로 새 노트 생성")
    p_up.add_argument("audio_file", help="업로드할 오디오 파일 경로 (m4a, mp3, wav, ogg 등)")
    p_up.add_argument("--title", default=None, help="노트 제목 (기본: 파일명)")
    p_up.add_argument("--folder", dest="folder_id", default=None, help="저장할 폴더 ID")
    p_up.add_argument("--note-id", dest="note_id", default=None, help="기존 note_id에 오디오 업로드")
    p_up.add_argument("--json", dest="as_json", action="store_true")

    p_st = sub.add_parser("status", help="노트 변환/처리 상태 확인")
    p_st.add_argument("note_id", help="노트 ID")
    p_st.add_argument("--json", dest="as_json", action="store_true")

    p_dl = sub.add_parser("download-audio", help="노트 원본 오디오 다운로드")
    p_dl.add_argument("note_id", help="노트 ID")
    p_dl.add_argument("-o", "--output", default=".", help="저장 경로 (기본: 현재 폴더)")

    ns = p.parse_args(rest or ["list"])
    cmd = ns.note_cmd or "list"
    as_json = getattr(ns, "as_json", False)

    if cmd == "list":
        res = client.list_notes(page=ns.page, size=ns.size)
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        data = res.get("data") if isinstance(res, dict) else res
        items = (
            data.get("content") or data.get("notes") or data.get("items") or []
            if isinstance(data, dict)
            else (data if isinstance(data, list) else [])
        )
        if not items:
            print("저장된 노트가 없습니다.")
            return 0
        for idx, item in enumerate(items, 1):
            nid = item.get("noteId") or item.get("id") or ""
            title = item.get("title") or "제목 없음"
            created = str(item.get("createdAt") or item.get("createdDate") or "")[:19].replace("T", " ")
            print(f" {idx:2d}. {title}  {_c(str(nid), '2', sys.stdout)}  {_c(created, '2', sys.stdout)}")
        return 0

    if cmd == "show":
        res = client.get_note(ns.note_id)
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        data = res.get("data") if isinstance(res, dict) and "data" in res else res
        if not isinstance(data, dict):
            print(data)
            return 0
        print(_c(str(data.get("title") or "제목 없음"), "1;36", sys.stdout))
        reports = data.get("reports") or []
        if isinstance(reports, list) and reports:
            for rep in reports:
                if isinstance(rep, dict) and rep.get("content"):
                    rtype = rep.get("reportType") or "요약"
                    print(f"\n{_c(f'[{rtype}]', '1;32', sys.stdout)}\n{rep['content']}")
        elif data.get("summary"):
            print(f"\n{data['summary']}")
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if cmd == "transcript":
        res = client.get_note_transcript(ns.note_id)
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        data = res.get("data") if isinstance(res, dict) and "data" in res else res
        if isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict):
                    speaker = entry.get("speakerName") or entry.get("speaker") or ""
                    text = entry.get("content") or entry.get("text") or ""
                    prefix = f"{_c(str(speaker), '1;34', sys.stdout)}: " if speaker else ""
                    print(f"{prefix}{text}")
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if cmd == "search":
        q = " ".join(ns.query)
        res = client.search_notes(q)
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if cmd == "folders":
        res = client.list_note_folders()
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        data = res.get("data") if isinstance(res, dict) and "data" in res else res
        if isinstance(data, list):
            for f in data:
                if isinstance(f, dict):
                    print(f"- {f.get('name') or f.get('folderName') or f} ({f.get('folderId') or f.get('id') or ''})")
        else:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if cmd == "quota":
        res = client.get_note_quota()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if cmd == "upload":
        res = client.upload_note_audio(
            Path(ns.audio_file),
            title=ns.title,
            folder_id=ns.folder_id,
            note_id=ns.note_id,
        )
        if as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        print(f"오디오 업로드 완료: note_id={res['note_id']} ({res['file_name']}, {res['size']} bytes)")
        print(f"상태 확인: adot note status {res['note_id']}")
        return 0
    if cmd == "status":
        res = client.get_note_status(ns.note_id)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if cmd == "download-audio":
        saved = client.download_note_audio(ns.note_id, Path(ns.output))
        print(f"오디오 저장 완료: {saved}")
        return 0

    return 1


def _handle_service(rest: List[str]) -> int:
    p = argparse.ArgumentParser(
        prog="adot service",
        description="백그라운드 상시 실행 관리 (macOS launchd / Linux systemd --user / Windows 작업 스케줄러)",
    )
    sub = p.add_subparsers(dest="svc_cmd")

    p_inst = sub.add_parser("install", help="백그라운드 서비스 등록 및 즉시 시작")
    p_inst.add_argument("--host", default=DEFAULT_HOST)
    p_inst.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_inst.add_argument("--api-key", default=None)

    sub.add_parser("uninstall", help="백그라운드 서비스 중지 및 제거")
    sub.add_parser("start", help="등록된 서비스 시작/재시작")
    sub.add_parser("stop", help="실행 중인 서비스 중지")
    sub.add_parser("status", help="서비스 상태 확인")
    p_logs = sub.add_parser("logs", help="서비스 로그 보기")
    p_logs.add_argument("-n", "--lines", type=int, default=40)

    ns = p.parse_args(rest or ["status"])
    cmd = ns.svc_cmd or "status"
    adot_bin = Path(__file__).resolve().parent.parent / "bin" / "adot"

    try:
        if cmd == "install":
            plist = install_service(adot_bin=adot_bin, host=ns.host, port=ns.port, api_key=ns.api_key)
            print(f"백그라운드 서비스를 등록하고 시작했습니다: {plist}")
            print(f"  - 엔드포인트: http://{ns.host}:{ns.port}/v1")
            print(f"  - 로그 확인 : adot service logs")
            return 0
        if cmd == "uninstall":
            removed = uninstall_service()
            print("백그라운드 서비스를 제거했습니다." if removed else "등록된 서비스가 없습니다.")
            return 0
        if cmd == "start":
            start_service()
            print("서비스를 시작했습니다.")
            return 0
        if cmd == "stop":
            stop_service()
            print("서비스를 중지했습니다.")
            return 0
        if cmd == "status":
            st = service_status()
            print(f"플랫폼      : {st['backend']}")
            print(f"서비스 라벨 : {st['label']}")
            print(f"등록 여부   : {'등록됨' if st['installed'] else '미등록'}")
            pid_suffix = f" (PID {st['pid']})" if st.get("pid") else ""
            print(f"실행 상태   : {'실행 중' + pid_suffix if st['running'] else '중지됨'}")
            print(f"설정 경로   : {st['config_path']}")
            print(f"로그 파일   : {st['stdout_log']}")
            return 0
        if cmd == "logs":
            for label, path in [("stdout", STDOUT_LOG), ("stderr", STDERR_LOG)]:
                if path.exists():
                    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
                    if lines:
                        print(_c(f"=== {label}: {path} ===", "1;36", sys.stdout))
                        print("\n".join(lines[-ns.lines :]))
            if not STDOUT_LOG.exists() and not STDERR_LOG.exists():
                print("아직 생성된 서비스 로그가 없습니다.")
            return 0
    except RuntimeError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1
    return 1


def _detect_shell_env() -> Tuple[str, str]:
    if sys.platform == "darwin":
        os_name = "macOS"
        shell_name = Path(os.environ.get("SHELL") or "zsh").name
    elif sys.platform == "win32":
        os_name = "Windows"
        shell_name = "PowerShell" if os.environ.get("PSModulePath") else "cmd"
    else:
        os_name = "Linux"
        shell_name = Path(os.environ.get("SHELL") or "bash").name
    return os_name, shell_name


def _clean_generated_command(raw: str) -> str:
    txt = raw.strip()
    m = re.search(r"```(?:[a-zA-Z0-9_-]+)?\s*\n(.*?)\n```", txt, re.DOTALL)
    if m:
        txt = m.group(1).strip()
    lines = [line.strip() for line in txt.splitlines() if line.strip()]
    if not lines:
        return ""
    cmd = lines[0]
    if cmd.startswith("$ "):
        cmd = cmd[2:].strip()
    if len(cmd) >= 2 and cmd[0] == "`" and cmd[-1] == "`":
        cmd = cmd[1:-1].strip()
    return cmd


def _handle_code(rest: List[str]) -> int:
    p = argparse.ArgumentParser(
        prog="adot code",
        description="ADA 스타일 코딩 하네스: 코드 생성 -> Diff 미리보기/적용 -> 테스트 검증 -> 실패 시 자가 수정 루프",
    )
    p.add_argument("--cwd", default=".", help="작업 디렉터리 (기본값: 현재 폴더)")
    p.add_argument("-t", "--test", dest="test_cmd", default=None, help="자동 검증 명령 (예: 'python3 -m unittest -v')")
    p.add_argument("-f", "--file", dest="context_files", action="append", default=[], help="참고할 기존 파일 경로 (반복 지정 가능)")
    p.add_argument("-i", "--interactive", action="store_true", help="대화형 반복 코딩 세션 유지 (후속 수정 지시 가능)")
    p.add_argument("--max-turns", type=int, default=4, help="최대 자가 수정 턴 수 (기본값: 4)")
    p.add_argument("-y", "--yes", action="store_true", help="확인 없이 파일 변경 자동 적용")
    p.add_argument("--plan", action="store_true", help="코드 작성 전 파일 구조/인터페이스 먼저 설계")
    p.add_argument("--no-context", action="store_true", help=".adot.md 자동 주입 비활성화")
    p.add_argument("--agent", default=DEFAULT_AGENT_ID, help=f"에이전트 ID (기본값: {DEFAULT_AGENT_ID})")
    p.add_argument("task", nargs="*", help="구현할 기능 또는 수정 요청 (생략 시 대화형 모드 시작)")
    ns = p.parse_args(rest)

    work_dir = Path(ns.cwd).expanduser().resolve()
    initial_task = " ".join(ns.task).strip()
    interactive = ns.interactive or not initial_task
    base_ctx_files: List[Path] = [Path(fp).expanduser() for fp in ns.context_files]

    proj_ctx_text: Optional[str] = None
    if not ns.no_context:
        found = find_project_context(work_dir)
        if found:
            proj_ctx_text = found[1]

    client = AdotClient()
    use_color = _use_color(sys.stdout)
    test_cmd: Optional[str] = ns.test_cmd
    conv_id: Optional[str] = None
    session_written: List[Path] = []

    def _on_status(msg: str) -> None:
        print(msg, flush=True)

    def _on_confirm(edits: List[FileEdit]) -> str:
        if not sys.stdin.isatty():
            return "y"
        try:
            ans = input(_c("[y] 적용 / [a] 이후 모두 자동 적용 / [n] 취소 (기본 y): ", "1;33", sys.stdout)).strip().lower()
            return ans or "y"
        except (EOFError, KeyboardInterrupt):
            print()
            return "n"

    def _collect_ctx(task_text: str) -> List[Path]:
        ctx = list(base_ctx_files)
        for p_item in session_written:
            if p_item.is_file() and p_item not in ctx:
                ctx.append(p_item)
        for m in _FILE_MENTION_RE.finditer(task_text):
            raw_p = m.group(1).rstrip(".,;:!?)")
            if "*" in raw_p or "?" in raw_p:
                for gm in sorted(glob.glob(os.path.expanduser(raw_p), recursive=True))[:10]:
                    cand = Path(gm)
                    if cand.is_file() and cand not in ctx:
                        ctx.append(cand)
            else:
                cand = Path(raw_p).expanduser()
                if not cand.is_absolute():
                    cand = work_dir / cand
                if cand.is_file() and cand not in ctx:
                    ctx.append(cand)
        return ctx

    def _execute_task(task_text: str, use_plan: bool) -> int:
        nonlocal conv_id
        ctx = _collect_ctx(task_text)
        result = run_coding_loop(
            client=client,
            task=task_text,
            work_dir=work_dir,
            test_cmd=test_cmd,
            context_files=ctx or None,
            project_context=proj_ctx_text,
            conversation_id=conv_id,
            max_turns=max(1, ns.max_turns),
            auto_approve=ns.yes,
            plan_first=use_plan,
            agent_id=ns.agent,
            use_color=use_color,
            on_status=_on_status,
            on_confirm=_on_confirm,
        )
        conv_id = result.conversation_id or conv_id
        for rel in result.written_files:
            fp = work_dir / rel
            if fp.is_file() and fp not in session_written:
                session_written.append(fp)

        print()
        if result.written_files:
            print(_c(f"생성/수정된 파일 ({len(result.written_files)}개): {', '.join(result.written_files)}", "1;32", sys.stdout))
        if result.test_passed is True:
            print(_c(f"최종 결과: 테스트 통과 (총 {result.turns}턴)", "1;32", sys.stdout))
            return 0
        if result.test_passed is False:
            print(_c(f"최종 결과: {result.turns}턴 후에도 테스트 실패", "1;31", sys.stderr), file=sys.stderr)
            return 1
        return 0 if result.written_files else 1

    if not interactive:
        return _execute_task(initial_task, use_plan=ns.plan)

    # Interactive follow-up coding session
    print(_c(f"에이닷올 코딩 모드 ({work_dir})", "1;36", sys.stdout))
    if test_cmd:
        print(_c(f"자동 검증 명령: {test_cmd}", "2", sys.stdout))
    print(_c("명령어: /files /test <명령> /new /help /exit (Ctrl+C 두 번 또는 Ctrl+D로 종료)", "2", sys.stdout))
    print()

    if initial_task:
        _execute_task(initial_task, use_plan=ns.plan)
        print()

    last_ctrl_c: Optional[float] = None
    while True:
        try:
            line = input(_c("code> ", "1;35", sys.stdout)).strip()
            last_ctrl_c = None
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            now = time.monotonic()
            if last_ctrl_c is not None and (now - last_ctrl_c) <= 2.0:
                print()
                break
            last_ctrl_c = now
            print(f"\n{_c('종료하려면 Ctrl+C를 한 번 더 누르거나 Ctrl+D를 누르세요.', '2', sys.stdout)}")
            continue

        if not line:
            continue

        if line.startswith("/"):
            parts = line.split(maxsplit=1)
            cmd = parts[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ""
            if cmd in ("/exit", "/quit", "/q"):
                break
            elif cmd == "/help":
                print(
                    "  /files            작업 폴더 파일 목록 보기\n"
                    "  /test <명령>      자동 검증 명령 변경 (비우면 해제)\n"
                    "  /new              새 코딩 세션 시작\n"
                    "  /exit             종료"
                )
            elif cmd == "/files":
                files = scan_project_tree(work_dir)
                print("\n".join(f"  - {f}" for f in files) if files else "  (파일 없음)")
            elif cmd == "/test":
                test_cmd = arg or None
                print(f"자동 검증 명령: {test_cmd or '(해제됨)'}")
            elif cmd == "/new":
                conv_id = None
                session_written.clear()
                print(_c("새 코딩 세션을 시작합니다.", "32", sys.stdout))
            else:
                print(f"알 수 없는 명령어: {cmd} (/help 로 확인)")
            print()
            continue

        try:
            _execute_task(line, use_plan=False)
        except KeyboardInterrupt:
            print(f"\n{_c('[취소됨]', '33', sys.stderr)}")
        except AdotAPIError as exc:
            print(f"{_c('API 오류:', '31', sys.stderr)} {exc}", file=sys.stderr)
        print()

    return 0


def _handle_cmd(rest: List[str]) -> int:
    p = argparse.ArgumentParser(
        prog="adot cmd",
        description="자연어 요청을 현재 OS/셸 명령어로 변환하고 확인 후 실행 또는 복사",
    )
    p.add_argument("-y", "--yes", action="store_true", help="확인 없이 즉시 실행 (위험 명령은 제외)")
    p.add_argument("--copy", action="store_true", help="생성된 명령어를 클립보드에 자동 복사")
    p.add_argument("--dry-run", action="store_true", help="명령어만 출력하고 종료")
    p.add_argument("request", nargs="+", help="원하는 작업 설명")
    ns = p.parse_args(rest)

    os_name, shell_name = _detect_shell_env()
    user_req = " ".join(ns.request).strip()
    prompt = (
        f"[시스템 지침]\n"
        f"당신은 {os_name} ({shell_name}) 셸 전문가입니다.\n"
        f"사용자의 요청을 수행하는 정확하고 안전한 한 줄 셸 명령어만 출력하세요.\n"
        f"설명, 마크다운 코드블록(```), 앞의 '$ ' 기호 없이 오직 실행 가능한 명령어 1줄만 출력하세요.\n\n"
        f"[요청]\n{user_req}"
    )

    client = AdotClient()
    progress = ProgressLine(enabled=True)
    try:
        res = client.chat(
            text=prompt,
            on_progress=lambda t, s: progress.update(t, s),
        )
    finally:
        progress.clear()

    if res.error and not res.text:
        print(f"{_c('오류:', '31', sys.stderr)} {res.error}", file=sys.stderr)
        return 1

    command = _clean_generated_command(res.text)
    if not command:
        print("명령어를 생성하지 못했습니다.", file=sys.stderr)
        return 1

    dangerous = is_dangerous_command(command)
    print(_c(command, "1;36", sys.stdout))
    if dangerous:
        print(_c("⚠️  주의: 파일 삭제 또는 시스템 변경이 포함된 위험한 명령어일 수 있습니다!", "1;31", sys.stderr), file=sys.stderr)

    if ns.copy:
        try:
            write_clipboard(command)
            print(_c("클립보드에 복사했습니다.", "32", sys.stderr), file=sys.stderr)
        except RuntimeError as exc:
            print(f"복사 실패: {exc}", file=sys.stderr)
        if ns.dry_run:
            return 0

    if ns.dry_run or not sys.stdin.isatty():
        return 0

    if ns.yes and not dangerous:
        choice = "y"
    else:
        try:
            choice = input(_c("[y] 실행 / [c] 복사 / [n] 취소 (기본 n): ", "2", sys.stdout)).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0

    if choice == "c":
        try:
            write_clipboard(command)
            print(_c("클립보드에 복사했습니다.", "32", sys.stdout))
        except RuntimeError as exc:
            print(f"복사 실패: {exc}", file=sys.stderr)
            return 1
        return 0

    if choice == "y":
        proc = subprocess.run(command, shell=True)
        return proc.returncode

    return 0


def _export_conversation_html(conv_id: str, turns: List[Tuple[str, str]], dest: Path) -> Path:
    blocks = []
    for role, text in turns:
        cls = "user" if role == "user" else "assistant"
        label = "나" if role == "user" else "에이닷올"
        escaped = html_lib.escape(text).replace("\n", "<br>")
        blocks.append(f'<div class="msg {cls}"><div class="role">{label}</div><div class="body">{escaped}</div></div>')

    doc = (
        "<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        f"<title>에이닷올 대화 ({html_lib.escape(conv_id)})</title>"
        "<style>body{font-family:-apple-system,BlinkMacSystemFont,sans-serif;background:#0d1117;color:#e6edf3;"
        "max-width:820px;margin:32px auto;padding:0 16px;line-height:1.6}h1{font-size:20px;border-bottom:1px solid #30363d;padding-bottom:10px}"
        ".msg{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:14px 16px;margin:12px 0}"
        ".msg.user{border-left:4px solid #58a6ff}.msg.assistant{border-left:4px solid #8b5cf6}"
        ".role{font-size:12px;color:#8b949e;margin-bottom:6px;font-weight:600}</style></head><body>"
        f"<h1>에이닷올 대화 기록 (<code>{html_lib.escape(conv_id)}</code>)</h1>"
        + "\n".join(blocks)
        + "</body></html>"
    )
    out = dest.expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    return out


def _handle_export(rest: List[str]) -> int:
    p = argparse.ArgumentParser(prog="adot export", description="대화 기록을 Markdown / HTML / JSON으로 내보내기")
    p.add_argument("conv_id", nargs="?", help="대화 ID (생략 시 마지막 대화)")
    p.add_argument("-o", "--output", required=True, help="저장할 파일 경로")
    p.add_argument("--format", dest="fmt", choices=["md", "html", "json"], default=None, help="출력 형식 (생략 시 확장자 자동 판별)")
    ns = p.parse_args(rest)

    client = AdotClient()
    cid = ns.conv_id or client.get_last_conversation_id()
    if not cid:
        print("내보낼 대화 ID가 없습니다.", file=sys.stderr)
        return 1

    dest = Path(ns.output)
    fmt = ns.fmt or dest.suffix.lstrip(".").lower()
    if fmt not in ("md", "html", "json"):
        fmt = "md"

    msgs = list(reversed(client.list_messages(cid)))
    turns: List[Tuple[str, str]] = []
    for m in msgs:
        role = str(m.get("role") or "assistant")
        content = m.get("content") or []
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        text = "\n".join(t for t in texts if t).strip()
        if text:
            turns.append((role, text))

    if fmt == "json":
        dest.expanduser().parent.mkdir(parents=True, exist_ok=True)
        dest.expanduser().write_text(
            json.dumps(
                {"conversation_id": cid, "messages": [{"role": r, "content": t} for r, t in turns]},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        saved = dest.expanduser()
    elif fmt == "html":
        saved = _export_conversation_html(cid, turns, dest)
    else:
        saved = _export_conversation_markdown(client, cid, dest)

    print(f"내보내기 완료 ({fmt}): {saved}")
    return 0


def _handle_mcp(rest: List[str]) -> int:
    # Bare `adot mcp` or `adot mcp --base-url ...` runs stdio MCP server directly
    if not rest or rest[0] == "--base-url":
        p = argparse.ArgumentParser(prog="adot mcp", description="MCP(Model Context Protocol) stdio 서버 실행")
        p.add_argument("--base-url", default=BASE_URL, help=argparse.SUPPRESS)
        ns = p.parse_args(rest)
        return run_mcp_server(base_url=ns.base_url)

    known = list(get_mcp_client_targets().keys())
    p = argparse.ArgumentParser(
        prog="adot mcp",
        description="MCP stdio 서버 실행 및 클라이언트 자동 등록 (install / uninstall / status)",
    )
    sub = p.add_subparsers(dest="mcp_cmd")

    sub.add_parser("serve", help="MCP stdio 서버 실행 (기본 동작)")

    p_inst = sub.add_parser("install", help="설치된 MCP 클라이언트에 adot-all 자동 등록")
    p_inst.add_argument(
        "targets",
        nargs="*",
        help=f"대상 클라이언트 (생략 시 자동 감지): {', '.join(known)}",
    )
    p_inst.add_argument("--all", dest="install_all", action="store_true", help="미감지 클라이언트까지 모두 등록")

    p_uninst = sub.add_parser("uninstall", help="MCP 클라이언트 설정에서 adot-all 제거")
    p_uninst.add_argument("targets", nargs="*", help=f"대상 클라이언트 (생략 시 전체): {', '.join(known)}")

    sub.add_parser("status", help="MCP 클라이언트별 등록 상태 확인")

    ns = p.parse_args(rest)
    cmd = ns.mcp_cmd or "serve"

    if cmd == "serve":
        return run_mcp_server()

    if cmd == "status":
        rows = get_mcp_install_status()
        for r in rows:
            det = _c("감지됨", "36", sys.stdout) if r["detected"] else _c("미설치", "2", sys.stdout)
            inst = _c("등록됨", "32", sys.stdout) if r["installed"] else _c("미등록", "2", sys.stdout)
            print(f"  {r['id']:15s} {r['label']:15s} [{det}] [{inst}]  {_c(r['path'], '2', sys.stdout)}")
        return 0

    if cmd == "install":
        results = install_mcp_clients(targets=ns.targets or None, install_all=ns.install_all)
        if not results:
            print("감지된 MCP 클라이언트가 없습니다. 대상을 직접 지정하세요:", ", ".join(known))
            print("예: adot mcp install cursor claude-desktop")
            return 1
        any_fail = False
        for cid, path_str, ok, msg in results:
            mark = _c("✓", "32", sys.stdout) if ok else _c("✗", "31", sys.stderr)
            print(f" {mark} {msg}  {_c(path_str, '2', sys.stdout)}")
            if not ok:
                any_fail = True
        print(_c("변경 사항을 적용하려면 해당 AI 앱을 재시작하세요.", "2", sys.stdout))
        return 1 if any_fail else 0

    if cmd == "uninstall":
        results = uninstall_mcp_clients(targets=ns.targets or None)
        if not results:
            print("제거할 adot-all MCP 등록이 없습니다.")
            return 0
        any_fail = False
        for cid, path_str, ok, msg in results:
            mark = _c("✓", "32", sys.stdout) if ok else _c("✗", "31", sys.stderr)
            print(f" {mark} {msg}  {_c(path_str, '2', sys.stdout)}")
            if not ok:
                any_fail = True
        return 1 if any_fail else 0

    return 1


def _handle_preset(rest: List[str]) -> int:
    p = argparse.ArgumentParser(prog="adot preset", description="프롬프트 프리셋 관리 (-p / --preset)")
    sub = p.add_subparsers(dest="preset_cmd")
    sub.add_parser("list", help="사용 가능한 프리셋 목록")
    p_add = sub.add_parser("add", help="커스텀 프리셋 등록/수정")
    p_add.add_argument("name", help="프리셋 이름")
    p_add.add_argument("prompt", nargs="+", help="시스템 지침 내용")
    p_rm = sub.add_parser("remove", help="커스텀 프리셋 삭제")
    p_rm.add_argument("name", help="삭제할 프리셋 이름")

    ns = p.parse_args(rest or ["list"])
    cmd = ns.preset_cmd or "list"
    if cmd == "list":
        presets = load_presets()
        for k, v in presets.items():
            tag = _c("[내장]", "2", sys.stdout) if k in BUILTIN_PRESETS else _c("[사용자]", "36", sys.stdout)
            print(f"  {k:10s} {tag} {v}")
        return 0
    if cmd == "add":
        path = save_custom_preset(ns.name, " ".join(ns.prompt))
        print(f"프리셋 '{ns.name}' 저장 완료 ({path})")
        return 0
    if cmd == "remove":
        ok = remove_custom_preset(ns.name)
        print(f"프리셋 '{ns.name}' 삭제 완료" if ok else f"사용자 프리셋 '{ns.name}'을 찾을 수 없습니다.")
        return 0 if ok else 1
    return 1


def _handle_update(rest: List[str]) -> int:
    p = argparse.ArgumentParser(
        prog="adot update",
        description="GitHub 저장소에서 최신 버전 확인 및 업데이트",
    )
    p.add_argument("--check", action="store_true", help="업데이트 여부만 확인 (적용 안 함)")
    p.add_argument("--force", action="store_true", help="로컬 변경 무시하고 원격 브랜치로 강제 동기화")
    p.add_argument("--branch", default=DEFAULT_BRANCH, help=f"대상 브랜치 (기본값: {DEFAULT_BRANCH})")
    p.add_argument("--repo", default=None, help="GitHub 저장소 (예: hjun1052/adot-all-cli)")
    ns = p.parse_args(rest)

    if ns.check:
        res = check_for_updates(repo=ns.repo, branch=ns.branch)
        if res.error:
            print(f"오류: {res.error}", file=sys.stderr)
            return 1
        local_s = (res.local_sha or "unknown")[:7]
        remote_s = (res.remote_sha or "unknown")[:7]
        print(f"저장소      : {res.repo} ({res.branch})")
        print(f"현재 커밋   : {local_s}")
        print(f"최신 커밋   : {remote_s}")
        if res.update_available:
            print(_c(f"업데이트 가능 ({res.behind_count}개 커밋 뒤처짐): {res.latest_message}", "32", sys.stdout))
            print("`adot update` 명령으로 업데이트할 수 있습니다.")
        else:
            print("이미 최신 버전입니다.")
        return 0

    try:
        info = perform_update(branch=ns.branch, force=ns.force)
    except RuntimeError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1

    if not info["updated"]:
        print(f"이미 최신 버전입니다 ({info['new_sha']}).")
        return 0

    print(_c(f"업데이트 완료: {info['old_sha']} -> {info['new_sha']}", "32", sys.stdout))
    for line in info["commits"]:
        print(f"  - {line}")

    # Restart background service if it is currently running
    st = service_status()
    if st.get("running"):
        try:
            start_service()
            print(_c("실행 중인 백그라운드 서비스(adot serve)를 자동 재시작했습니다.", "36", sys.stdout))
        except RuntimeError as exc:
            print(f"백그라운드 서비스 재시작 실패 (수동 재시작 필요): {exc}", file=sys.stderr)
    return 0


def _export_conversation_markdown(client: AdotClient, conv_id: str, dest: Path) -> Path:
    msgs = list(reversed(client.list_messages(conv_id)))
    lines: List[str] = [f"# 에이닷올 대화 기록 (`{conv_id}`)\n"]
    for m in msgs:
        role = m.get("role")
        content = m.get("content") or []
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        text = "\n".join(t for t in texts if t).strip()
        if not text:
            continue
        heading = "## 나" if role == "user" else "## 에이닷올"
        lines.append(f"{heading}\n\n{text}\n")
    out = dest.expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines), encoding="utf-8")
    return out


_ADOT_LOGO_LINES = (
    "         ▄███▄          ▄███▄   ▄███▄   ",
    "        ▄█▀  ██        ▄█▀  ██ ██   ██  ",
    "        ██   ▀█▄       ██   ██ ██   ██  ",
    "   ▄▄▄▄▄█▄▄▄▄ ██       ▀█▄ ▄█▀ ██  ▄█   ",
    " ▄█▀▀▀▀██▀▀▀   ██       ██▄█▀   ██▄█▀   ",
    "██   ▄██       ▀█▄  ▄▄▄  ▀██▄  ▄▄██▄▄   ",
    " ▀███▀▀          ▀▀ ▀▀▀    ▀▀▀▀▀▀  ▀▀▀▀▀",
)

_ADOT_GRADIENT_STOPS = (
    (0.00, (23, 85, 245)),   # #1755F5
    (0.52, (34, 77, 244)),   # #224DF4
    (0.78, (81, 70, 244)),   # #5146F4
    (1.00, (135, 66, 245)),  # #8742F5
)


def _gradient_rgb(t: float) -> Tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    for i in range(len(_ADOT_GRADIENT_STOPS) - 1):
        t0, c0 = _ADOT_GRADIENT_STOPS[i]
        t1, c1 = _ADOT_GRADIENT_STOPS[i + 1]
        if t <= t1:
            local = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
            return (
                int(round(c0[0] + (c1[0] - c0[0]) * local)),
                int(round(c0[1] + (c1[1] - c0[1]) * local)),
                int(round(c0[2] + (c1[2] - c0[2]) * local)),
            )
    return _ADOT_GRADIENT_STOPS[-1][1]


def _render_adot_logo(stream: Any = None, indent: str = "  ") -> str:
    target = stream or sys.stdout
    encoding = (getattr(target, "encoding", None) or "utf-8").lower()
    use_unicode = "utf" in encoding
    lines = _ADOT_LOGO_LINES
    if not use_unicode:
        trans = str.maketrans({"█": "#", "▀": "^", "▄": "."})
        lines = tuple(line.translate(trans) for line in lines)

    width = max(len(line) for line in lines)
    color_on = _use_color(target)
    rendered: List[str] = []
    for line in lines:
        trimmed = line.rstrip()
        if not color_on:
            rendered.append(indent + trimmed)
            continue
        parts: List[str] = [indent]
        for idx, ch in enumerate(trimmed):
            if ch == " ":
                parts.append(" ")
            else:
                r, g, b = _gradient_rgb(idx / max(1, width - 1))
                parts.append(f"\033[38;2;{r};{g};{b}m{ch}")
        parts.append("\033[0m")
        rendered.append("".join(parts))
    return "\n".join(rendered)


def _run_repl(
    client: AdotClient,
    conversation_id: Optional[str],
    agent_id: str,
    show_progress: bool,
    save_images_dir: Optional[Path] = None,
    system_prompt: Optional[str] = None,
) -> int:
    me = client.ensure_session()
    mode_label = "로그인 세션" if me.get("authenticated") else "익명 세션"
    print()
    print(_render_adot_logo(sys.stdout))
    print()
    print("  " + _c(f"에이닷올 CLI v{__version__}", "1;36", sys.stdout) + f" ({mode_label})")
    notice = maybe_check_update_notice(client)
    if notice:
        print(_c(f"↑ {notice}", "33", sys.stdout))
    print(_c("명령어: /new /attach /copy /save /download /history /list /use /rename /delete /status /help /exit", "2", sys.stdout))
    if conversation_id:
        print(_c(f"이어서 대화 중: {conversation_id}", "2", sys.stdout))
    print()

    cached_list: List[Dict[str, Any]] = []
    last_answer = ""
    sent_system = False
    last_ctrl_c_at: Optional[float] = None

    while True:
        try:
            prompt = input(_c("you> ", "1;34", sys.stdout)).strip()
            last_ctrl_c_at = None
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            now = time.monotonic()
            if last_ctrl_c_at is not None and (now - last_ctrl_c_at) <= 2.0:
                print()
                break
            last_ctrl_c_at = now
            print(f"\n{_c('종료하려면 Ctrl+C를 한 번 더 누르거나 Ctrl+D를 누르세요.', '2', sys.stdout)}")
            continue

        if not prompt:
            continue

        if prompt.startswith("/"):
            parts = prompt.split(maxsplit=1)
            cmd = parts[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ""

            if cmd in ("/exit", "/quit", "/q"):
                break
            elif cmd == "/help":
                print(
                    "  /new                     새 대화 시작\n"
                    "  /attach <파일> [질문]     파일/이미지 첨부 후 질문 (로그인 필요)\n"
                    "  /copy                    직전 답변을 클립보드(pbcopy)에 복사\n"
                    "  /save <파일.md>          현재 대화를 마크다운 파일로 저장\n"
                    "  /download <ID> [경로]     드라이브 파일 다운로드\n"
                    "  /history                 현재 대화 기록 보기\n"
                    "  /list                    대화 목록 보기\n"
                    "  /use <번호|ID>           목록 번호 또는 대화 ID로 전환\n"
                    "  /rename <제목>           현재 대화 제목 변경\n"
                    "  /delete [ID]             대화 삭제 (생략 시 현재 대화)\n"
                    "  /status                  인증/세션 상태 보기\n"
                    "  /exit                    종료"
                )
            elif cmd == "/copy":
                if not last_answer:
                    print("복사할 직전 답변이 없습니다.")
                else:
                    try:
                        write_clipboard(last_answer)
                        print(_c("직전 답변을 클립보드에 복사했습니다.", "32", sys.stdout))
                    except RuntimeError as exc:
                        print(f"클립보드 복사 실패: {exc}", file=sys.stderr)
            elif cmd == "/save":
                if not conversation_id or not arg:
                    print("사용법: /save <파일경로.md> (대화가 시작된 상태에서 사용)")
                else:
                    try:
                        saved = _export_conversation_markdown(client, conversation_id, Path(arg))
                        print(_c(f"대화 기록 저장 완료: {saved}", "32", sys.stdout))
                    except AdotAPIError as exc:
                        print(f"저장 실패: {exc}", file=sys.stderr)
            elif cmd == "/attach":
                if not arg:
                    print("사용법: /attach <파일경로> [질문]")
                    continue
                try:
                    tokens = shlex.split(arg, posix=(os.name != "nt"))
                except ValueError:
                    tokens = arg.split(maxsplit=1)
                file_path = Path(tokens[0].strip('"').strip("'"))
                attach_prompt = " ".join(tokens[1:]).strip()
                try:
                    res = _run_turn(
                        client=client,
                        prompt=attach_prompt,
                        conversation_id=conversation_id,
                        agent_id=agent_id,
                        attachments=[file_path],
                        save_images_dir=save_images_dir,
                        show_progress=show_progress,
                        as_json=False,
                    )
                    conversation_id = res.conversation_id
                except KeyboardInterrupt:
                    pass
                except AdotAPIError as exc:
                    print(f"{_c('오류:', '31', sys.stderr)} {exc}", file=sys.stderr)
            elif cmd == "/download":
                if not arg:
                    print("사용법: /download <drive_file_id|URL> [저장경로]")
                    continue
                tokens = arg.split(maxsplit=1)
                ref = tokens[0]
                dest = Path(tokens[1]) if len(tokens) > 1 else Path.cwd()
                try:
                    saved = client.download_file(ref, dest)
                    print(_c(f"저장 완료: {saved}", "32", sys.stdout))
                except AdotAPIError as exc:
                    print(f"{_c('다운로드 실패:', '31', sys.stderr)} {exc}", file=sys.stderr)
            elif cmd == "/new":
                conversation_id = None
                sent_system = False
                print(_c("새 대화를 시작합니다.", "32", sys.stdout))
            elif cmd == "/status":
                _print_auth_status(client)
                print(f"현재 대화  : {conversation_id or '(새 대화)'}")
            elif cmd == "/list":
                cached_list = _print_conversations(client, agent_id=agent_id)
            elif cmd == "/use":
                if not arg:
                    print("사용법: /use <번호|대화ID>")
                    continue
                if arg.isdigit():
                    idx = int(arg) - 1
                    if not cached_list:
                        cached_list = _print_conversations(client, agent_id=agent_id)
                    if 0 <= idx < len(cached_list):
                        conversation_id = cached_list[idx]["id"]
                        print(_c(f"대화 전환됨: {conversation_id}", "32", sys.stdout))
                    else:
                        print("유효하지 않은 번호입니다.")
                else:
                    conversation_id = arg
                    print(_c(f"대화 전환됨: {conversation_id}", "32", sys.stdout))
            elif cmd == "/history":
                if not conversation_id:
                    print("아직 시작된 대화가 없습니다.")
                else:
                    _print_history(client, conversation_id)
            elif cmd == "/rename":
                if not conversation_id or not arg:
                    print("사용법: /rename <새 제목> (대화가 시작된 상태에서 사용)")
                else:
                    try:
                        client.rename_conversation(conversation_id, arg)
                        client.record_local_conversation(conversation_id, title=arg, agent_id=agent_id)
                        print(_c(f"제목이 변경되었습니다: {arg}", "32", sys.stdout))
                    except AdotAPIError as exc:
                        print(f"제목 변경 실패: {exc}", file=sys.stderr)
            elif cmd == "/delete":
                target = arg or conversation_id
                if not target:
                    print("삭제할 대화가 없습니다.")
                else:
                    try:
                        client.delete_conversations([target], agent_id=agent_id)
                        if target == conversation_id:
                            conversation_id = None
                        print(_c(f"삭제되었습니다: {target}", "32", sys.stdout))
                    except AdotAPIError as exc:
                        print(f"삭제 실패: {exc}", file=sys.stderr)
            else:
                print(f"알 수 없는 명령어: {cmd} (/help 로 확인)")
            print()
            continue

        turn_prompt = prompt
        if system_prompt and not sent_system and not conversation_id:
            turn_prompt = f"[시스템 지침]\n{system_prompt}\n\n[질문]\n{prompt}"
            sent_system = True

        try:
            res = _run_turn(
                client=client,
                prompt=turn_prompt,
                conversation_id=conversation_id,
                agent_id=agent_id,
                save_images_dir=save_images_dir,
                show_progress=show_progress,
                as_json=False,
            )
            conversation_id = res.conversation_id
            if res.text:
                last_answer = res.text
        except KeyboardInterrupt:
            pass
        except AdotAPIError as exc:
            print(f"{_c('API 오류:', '31', sys.stderr)} {exc}", file=sys.stderr)
        print()

    return 0


# ------------------------------------------------------------------
# Entry point & argument parsing
# ------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="adot",
        description="SKT 에이닷올 (https://all.adot.ai) CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "사용 예시:\n"
            "  adot                                  대화형 REPL 시작\n"
            '  adot "오늘 서울 날씨 어때?"             단발성 질문\n'
            '  adot -c "내일은 어때?"                  직전 대화 이어서 질문\n'
            '  adot -f report.pdf "핵심만 요약해줘"    파일/이미지 첨부 (로그인 필요)\n'
            '  adot --save-images ./out "고양이 그려줘" 생성 이미지 자동 저장\n'
            '  cat note.txt | adot "요약해줘"          표준입력 파이프 연동\n'
            "  adot serve --port 8787                OpenAI 호환 로컬 API 서버 실행\n"
            "  adot list / history / download / note  대화·파일·노트(음성 업로드 포함) 관리\n"
            "  adot memory / task / call / profile    장기기억·태스크·대리통화·프로필 관리\n"
            "  adot auth status                      세션/인증 상태 확인\n"
        ),
    )
    parser.add_argument("-v", "--version", action="version", version=f"adot-cli {__version__}")
    parser.add_argument("-c", "--continue", dest="cont", action="store_true", help="직전 대화를 이어서 진행")
    parser.add_argument("-s", "--system", dest="system_prompt", help="시스템 지침 프롬프트 지정")
    parser.add_argument("-p", "--preset", dest="preset", help="프롬프트 프리셋 사용 (adot preset list로 확인)")
    parser.add_argument("--conv", dest="conv_id", help="사용할 대화 ID 지정")
    parser.add_argument(
        "-f",
        "--attach",
        dest="attachments",
        action="append",
        default=[],
        help="첨부할 파일/이미지 경로 (반복 지정 가능, 로그인 필요)",
    )
    parser.add_argument("--save-images", dest="save_images_dir", help="생성된 이미지를 저장할 디렉터리")
    parser.add_argument("--agent", default=DEFAULT_AGENT_ID, help=f"에이전트 ID (기본값: {DEFAULT_AGENT_ID})")
    parser.add_argument("--no-progress", action="store_true", help="진행 상태 메시지 숨김")
    parser.add_argument("--raw", action="store_true", help="마크다운 ANSI 렌더링 끄고 원문 그대로 출력")
    parser.add_argument("--no-context", action="store_true", help="현재 폴더의 .adot.md / ADOT.md 자동 주입 비활성화")
    parser.add_argument("--json", dest="as_json", action="store_true", help="JSON 형식으로 결과 출력")
    parser.add_argument("--base-url", default=BASE_URL, help=argparse.SUPPRESS)
    parser.add_argument("prompt", nargs="*", help="질문 내용 또는 서브커맨드 (chat, serve, list, history, rename, delete, note, memory, task, call, profile, download, auth)")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _configure_console()
    try:
        return _main_inner(argv)
    except BrokenPipeError:
        # Clean exit when piped to head/less/etc.
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        return 0
    except KeyboardInterrupt:
        return 130
    except AdotAPIError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1


def _main_inner(argv: Optional[List[str]] = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)

    # Dispatch explicit subcommands before the default prompt parser
    if args_list and args_list[0] in SUBCOMMANDS:
        sub = args_list[0]
        rest = args_list[1:]
        if sub in ("list", "ls"):
            p = argparse.ArgumentParser(prog="adot list", description="대화 목록 조회")
            p.add_argument("-n", "--limit", type=int, default=20, help="최대 개수")
            p.add_argument("--agent", default=DEFAULT_AGENT_ID)
            ns = p.parse_args(rest)
            client = AdotClient()
            _print_conversations(client, agent_id=ns.agent, limit=ns.limit)
            return 0
        if sub == "history":
            p = argparse.ArgumentParser(prog="adot history", description="대화 내역 조회")
            p.add_argument("conv_id", nargs="?", help="대화 ID (생략 시 마지막 대화)")
            ns = p.parse_args(rest)
            client = AdotClient()
            cid = ns.conv_id or client.get_last_conversation_id()
            if not cid:
                print("조회할 대화 ID가 없습니다. 먼저 대화를 시작하거나 ID를 지정하세요.", file=sys.stderr)
                return 1
            _print_history(client, cid)
            return 0
        if sub == "rename":
            p = argparse.ArgumentParser(prog="adot rename", description="대화 제목 변경")
            p.add_argument("conv_id", help="대화 ID")
            p.add_argument("title", nargs="+", help="새 제목")
            ns = p.parse_args(rest)
            title = " ".join(ns.title)
            client = AdotClient()
            client.rename_conversation(ns.conv_id, title)
            client.record_local_conversation(ns.conv_id, title=title)
            print(f"제목이 변경되었습니다: {title}")
            return 0
        if sub in ("delete", "rm"):
            p = argparse.ArgumentParser(prog="adot delete", description="대화 삭제")
            p.add_argument("ids", nargs="+", help="삭제할 대화 ID(들)")
            p.add_argument("--agent", default=DEFAULT_AGENT_ID)
            ns = p.parse_args(rest)
            client = AdotClient()
            client.delete_conversations(ns.ids, agent_id=ns.agent)
            print(f"삭제 완료: {', '.join(ns.ids)}")
            return 0
        if sub == "auth":
            p = argparse.ArgumentParser(prog="adot auth", description="인증/세션 관리")
            p.add_argument(
                "auth_action",
                nargs="?",
                default="status",
                choices=["status", "login", "set-cookie", "import-curl", "logout"],
                help="status | login | set-cookie | import-curl | logout",
            )
            p.add_argument("cookie", nargs="?", help="set-cookie 또는 import-curl 시 전달할 문자열")
            p.add_argument("--clipboard", action="store_true", help="import-curl 시 클립보드(pbpaste)에서 자동 읽기")
            ns = p.parse_args(rest)
            client = AdotClient()
            return _handle_auth(client, ns)
        if sub == "service":
            return _handle_service(rest)
        if sub == "update":
            return _handle_update(rest)
        if sub == "preset":
            return _handle_preset(rest)
        if sub == "cmd":
            return _handle_cmd(rest)
        if sub == "code":
            return _handle_code(rest)
        if sub == "export":
            return _handle_export(rest)
        if sub == "mcp":
            return _handle_mcp(rest)
        if sub == "serve":
            p = argparse.ArgumentParser(
                prog="adot serve",
                description="OpenAI 호환 로컬 HTTP API 서버 실행 (/v1/models, /v1/chat/completions)",
            )
            p.add_argument("--host", default=DEFAULT_HOST, help=f"바인딩 호스트 (기본값: {DEFAULT_HOST})")
            p.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"포트 번호 (기본값: {DEFAULT_PORT})")
            p.add_argument("--api-key", default=None, help="Bearer 인증 키 (미지정 시 ADOT_API_KEY 또는 오픈)")
            p.add_argument("--agent", default=DEFAULT_AGENT_ID, help=f"기본 에이전트 ID (기본값: {DEFAULT_AGENT_ID})")
            p.add_argument("--base-url", default=BASE_URL, help=argparse.SUPPRESS)
            ns = p.parse_args(rest)
            return run_server(
                host=ns.host,
                port=ns.port,
                base_url=ns.base_url,
                default_agent_id=ns.agent,
                api_key=ns.api_key,
            )
        if sub == "note":
            client = AdotClient()
            return _handle_note(client, rest)
        if sub == "memory":
            client = AdotClient()
            return _handle_memory(client, rest)
        if sub == "task":
            client = AdotClient()
            return _handle_task(client, rest)
        if sub == "profile":
            client = AdotClient()
            return _handle_profile(client, rest)
        if sub == "call":
            client = AdotClient()
            return _handle_call(client, rest)
        if sub == "download":
            p = argparse.ArgumentParser(prog="adot download", description="드라이브 파일/이미지 다운로드")
            p.add_argument("target", help="drive_file_id 또는 전체 URL")
            p.add_argument("-o", "--output", default=".", help="저장할 파일 또는 디렉터리 경로 (기본: 현재 폴더)")
            ns = p.parse_args(rest)
            client = AdotClient()
            saved = client.download_file(ns.target, Path(ns.output))
            print(f"저장 완료: {saved}")
            return 0
        if sub == "chat":
            p = argparse.ArgumentParser(prog="adot chat", description="대화형 REPL 시작")
            p.add_argument("-c", "--continue", dest="cont", action="store_true")
            p.add_argument("--conv", dest="conv_id")
            p.add_argument("--save-images", dest="save_images_dir")
            p.add_argument("--agent", default=DEFAULT_AGENT_ID)
            p.add_argument("--no-progress", action="store_true")
            ns = p.parse_args(rest)
            client = AdotClient()
            cid = ns.conv_id or (client.get_last_conversation_id() if ns.cont else None)
            save_dir = Path(ns.save_images_dir) if ns.save_images_dir else None
            return _run_repl(
                client,
                cid,
                agent_id=ns.agent,
                show_progress=not ns.no_progress,
                save_images_dir=save_dir,
            )

    parser = _build_parser()
    ns = parser.parse_args(args_list)
    client = AdotClient(base_url=ns.base_url)

    conv_id = ns.conv_id
    if not conv_id and ns.cont:
        conv_id = client.get_last_conversation_id()

    stdin_text = ""
    if not sys.stdin.isatty():
        stdin_text = sys.stdin.read().strip()

    prompt_arg = " ".join(ns.prompt).strip()

    attachments = [Path(p) for p in ns.attachments]
    save_dir = Path(ns.save_images_dir) if ns.save_images_dir else None

    system_prompt = ns.system_prompt
    if not ns.no_context:
        proj_ctx = find_project_context()
        if proj_ctx:
            _, ctx_text = proj_ctx
            system_prompt = f"[프로젝트 컨텍스트]\n{ctx_text}\n\n{system_prompt}" if system_prompt else f"[프로젝트 컨텍스트]\n{ctx_text}"

    if ns.preset:
        presets = load_presets()
        if ns.preset not in presets:
            print(
                f"알 수 없는 프리셋: '{ns.preset}' (`adot preset list`로 목록을 확인하세요)",
                file=sys.stderr,
            )
            return 1
        preset_text = presets[ns.preset]
        system_prompt = f"{preset_text}\n\n{system_prompt}" if system_prompt else preset_text

    if prompt_arg:
        prompt_arg = expand_file_mentions(prompt_arg)

    if prompt_arg and stdin_text:
        full_prompt = f"{prompt_arg}\n\n{stdin_text}"
    elif prompt_arg:
        full_prompt = prompt_arg
    elif stdin_text:
        full_prompt = stdin_text
    elif attachments:
        full_prompt = ""
    else:
        return _run_repl(
            client=client,
            conversation_id=conv_id,
            agent_id=ns.agent,
            show_progress=not ns.no_progress,
            save_images_dir=save_dir,
            system_prompt=system_prompt,
        )

    if system_prompt and full_prompt:
        full_prompt = f"[시스템 지침]\n{system_prompt}\n\n[질문]\n{full_prompt}"

    try:
        res = _run_turn(
            client=client,
            prompt=full_prompt,
            conversation_id=conv_id,
            agent_id=ns.agent,
            attachments=attachments or None,
            save_images_dir=save_dir,
            show_progress=not ns.no_progress,
            as_json=ns.as_json,
            render_markdown=not ns.raw,
        )
        return 1 if res.error else 0
    except AdotAPIError as exc:
        if exc.status == 404 and ns.cont and not ns.conv_id:
            # Saved last conversation expired; fall back to a fresh conversation
            sys.stderr.write(
                f"{_c('안내:', '33', sys.stderr)} 직전 대화가 만료되어 새 대화로 다시 시도합니다.\n"
            )
            res = _run_turn(
                client=client,
                prompt=full_prompt,
                conversation_id=None,
                agent_id=ns.agent,
                attachments=attachments or None,
                save_images_dir=save_dir,
                show_progress=not ns.no_progress,
                as_json=ns.as_json,
            )
            return 1 if res.error else 0
        raise


if __name__ == "__main__":
    raise SystemExit(main())
