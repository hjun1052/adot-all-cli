"""HTTP & SSE client for https://all.adot.ai (SKT 에이닷올)."""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import mimetypes
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

BASE_URL = "https://all.adot.ai"
DEFAULT_AGENT_ID = "b2c_core_agent"


def get_default_config_dir() -> Path:
    """Resolve platform-appropriate config directory (macOS/Linux/Windows)."""
    env_override = os.environ.get("ADOT_CONFIG_DIR")
    if env_override:
        return Path(env_override).expanduser()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "adot-cli"
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            return Path(xdg).expanduser() / "adot-cli"
    return Path.home() / ".config" / "adot-cli"


DEFAULT_CONFIG_DIR = get_default_config_dir()
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}
DEFAULT_CONNECT_TIMEOUT = 15
DEFAULT_IDLE_TIMEOUT = 180
MAX_HTTP_RETRIES = 3
MAX_SSE_RESUME_ATTEMPTS = 3
ME_CACHE_TTL_SECONDS = 300
ALLOWED_UPLOAD_EXTS = {"jpg", "jpeg", "png", "pdf", "doc", "docx", "hwp", "hwpx"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024


def generate_uuidv7() -> str:
    """Generate a RFC 9562 UUIDv7 string (required by all.adot.ai dialog_id)."""
    ts_ms = int(time.time() * 1000)
    raw = bytearray(16)
    raw[0:6] = ts_ms.to_bytes(6, "big")
    raw[6:16] = os.urandom(10)
    raw[6] = (raw[6] & 0x0F) | 0x70
    raw[8] = (raw[8] & 0x3F) | 0x80
    h = raw.hex()
    return f"{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def _atomic_write_text(path: Path, content: str, mode: int = 0o600) -> None:
    """Atomically write text to path via a temp file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        if os.name != "nt":
            os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@dataclass
class SSEEvent:
    name: str
    event_id: Optional[str]
    data: Dict[str, Any]
    raw_data: str = ""


@dataclass
class ChatResult:
    dialog_id: str
    conversation_id: str
    text: str
    ended: str = "done"
    error: Optional[str] = None
    sources: List[Dict[str, str]] = field(default_factory=list)
    images: List[Dict[str, str]] = field(default_factory=list)
    cards: List[Dict[str, Any]] = field(default_factory=list)
    resumed_count: int = 0


class AdotAPIError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None, payload: Any = None):
        super().__init__(message)
        self.status = status
        self.payload = payload


def parse_sse_lines(lines: Iterator[bytes]) -> Iterator[SSEEvent]:
    """Parse raw byte lines from an HTTP response into SSEEvent objects."""
    event_name = "message"
    event_id: Optional[str] = None
    data_lines: List[str] = []

    def _flush() -> Optional[SSEEvent]:
        nonlocal event_name, event_id, data_lines
        if not data_lines and event_name == "message":
            return None
        raw_data = "\n".join(data_lines)
        parsed_data: Dict[str, Any] = {}
        if raw_data:
            try:
                obj = json.loads(raw_data)
                if isinstance(obj, dict):
                    parsed_data = obj
            except json.JSONDecodeError:
                parsed_data = {"raw": raw_data}
        ev = SSEEvent(
            name=event_name,
            event_id=event_id,
            data=parsed_data,
            raw_data=raw_data,
        )
        event_name = "message"
        event_id = None
        data_lines = []
        return ev

    for raw_line in lines:
        if not raw_line:
            break
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            ev = _flush()
            if ev is not None:
                yield ev
                if ev.name in ("done", "canceled"):
                    return
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            field_name, field_val = line.split(":", 1)
            if field_val.startswith(" "):
                field_val = field_val[1:]
        else:
            field_name, field_val = line, ""

        if field_name == "event":
            event_name = field_val
        elif field_name == "id":
            event_id = field_val
        elif field_name == "data":
            data_lines.append(field_val)

    ev = _flush()
    if ev is not None:
        yield ev


class AdotClient:
    """Resilient HTTP & SSE client for SKT all.adot.ai web gateway."""

    def __init__(
        self,
        base_url: str = BASE_URL,
        config_dir: Optional[Path] = None,
        connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
        idle_timeout: int = DEFAULT_IDLE_TIMEOUT,
        max_retries: int = MAX_HTTP_RETRIES,
        max_sse_resumes: int = MAX_SSE_RESUME_ATTEMPTS,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.config_dir = Path(config_dir) if config_dir else get_default_config_dir()
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.cookie_path = self.config_dir / "cookies.txt"
        self.state_path = self.config_dir / "state.json"
        self.connect_timeout = connect_timeout
        self.idle_timeout = idle_timeout
        self.max_retries = max_retries
        self.max_sse_resumes = max_sse_resumes

        self.cookie_jar = http.cookiejar.MozillaCookieJar(str(self.cookie_path))
        if self.cookie_path.exists():
            try:
                self.cookie_jar.load(ignore_discard=True, ignore_expires=True)
            except Exception:
                # Corrupt cookie file; start fresh
                self.cookie_jar.clear()

        self._ssl_ctx = ssl.create_default_context()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self._ssl_ctx),
            urllib.request.HTTPCookieProcessor(self.cookie_jar),
        )
        self._me_cache: Optional[Dict[str, Any]] = None
        self._me_fetched_at: float = 0.0
        self._session_lock = threading.Lock()
        self._io_lock = threading.Lock()

    # ------------------------------------------------------------------
    # State & Cookie persistence (atomic)
    # ------------------------------------------------------------------

    def save_cookies(self) -> None:
        with self._io_lock:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".cookies.", dir=str(self.config_dir))
            os.close(fd)
            try:
                self.cookie_jar.save(filename=tmp_name, ignore_discard=True, ignore_expires=True)
                if os.name != "nt":
                    os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, self.cookie_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    def load_state(self) -> Dict[str, Any]:
        with self._io_lock:
            if not self.state_path.exists():
                return {}
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

    def save_state(self, state: Dict[str, Any]) -> None:
        with self._io_lock:
            _atomic_write_text(
                self.state_path,
                json.dumps(state, ensure_ascii=False, indent=2),
                mode=0o600,
            )

    def record_local_conversation(
        self, conv_id: str, title: Optional[str] = None, agent_id: str = DEFAULT_AGENT_ID
    ) -> None:
        state = self.load_state()
        state["last_conversation_id"] = conv_id
        recents: List[Dict[str, Any]] = state.get("recent_conversations", [])
        if not isinstance(recents, list):
            recents = []
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        existing = next((c for c in recents if isinstance(c, dict) and c.get("id") == conv_id), None)
        if existing:
            existing["updated_at"] = now_str
            if title and (not existing.get("title") or existing.get("title") == "새로운 대화"):
                existing["title"] = title
            recents = [existing] + [c for c in recents if isinstance(c, dict) and c.get("id") != conv_id]
        else:
            recents.insert(
                0,
                {
                    "id": conv_id,
                    "title": title or "새로운 대화",
                    "agent_id": agent_id,
                    "updated_at": now_str,
                },
            )
        state["recent_conversations"] = recents[:50]
        self.save_state(state)

    def remove_local_conversation(self, conv_ids: List[str]) -> None:
        state = self.load_state()
        id_set = set(conv_ids)
        recents = state.get("recent_conversations", [])
        if isinstance(recents, list):
            state["recent_conversations"] = [
                c for c in recents if isinstance(c, dict) and c.get("id") not in id_set
            ]
        if state.get("last_conversation_id") in id_set:
            remaining = state.get("recent_conversations") or []
            state["last_conversation_id"] = remaining[0]["id"] if remaining else None
        self.save_state(state)

    def get_last_conversation_id(self) -> Optional[str]:
        val = self.load_state().get("last_conversation_id")
        return str(val) if val else None

    def _absorb_response_cookies(self, url: str, resp: http.client.HTTPResponse) -> None:
        """Extract any Set-Cookie headers from a raw http.client response into cookie_jar."""
        set_cookies = resp.headers.get_all("Set-Cookie")
        if not set_cookies:
            return
        req = urllib.request.Request(url)
        # Build a lightweight adapter exposing info() for cookiejar.extract_cookies
        class _RespAdapter:
            def __init__(self, headers: Any) -> None:
                self._headers = headers

            def info(self) -> Any:
                return self._headers

        self.cookie_jar.extract_cookies(_RespAdapter(resp.headers), req)
        try:
            self.save_cookies()
        except OSError:
            pass

    def set_raw_cookie_header(self, cookie_header: str) -> Dict[str, Any]:
        """Import a Cookie header string (e.g. 'SESSION=...; DEVICE_SERIAL_NUMBER=...')."""
        parsed = urllib.parse.urlparse(self.base_url)
        domain = parsed.hostname or "all.adot.ai"
        self.cookie_jar.clear()
        for part in cookie_header.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            value = value.strip()
            if not name:
                continue
            cookie = http.cookiejar.Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=False,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=True,
                expires=int(time.time()) + 86400 * 365,
                discard=False,
                comment=None,
                comment_url=None,
                rest={"HttpOnly": None},
                rfc2109=False,
            )
            self.cookie_jar.set_cookie(cookie)
        self.save_cookies()
        self._me_cache = None
        return self.get_me(refresh=True)

    def clear_session(self) -> None:
        self.cookie_jar.clear()
        if self.cookie_path.exists():
            try:
                self.cookie_path.unlink()
            except OSError:
                pass
        self._me_cache = None

    # ------------------------------------------------------------------
    # Low-level HTTP helpers with retry & backoff
    # ------------------------------------------------------------------

    def _base_headers(self, accept: str = "application/json", include_origin: bool = False) -> Dict[str, str]:
        hdrs = {
            "Accept": accept,
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
            "User-Agent": USER_AGENT,
            "Referer": f"{self.base_url}/",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }
        if include_origin:
            hdrs["Origin"] = self.base_url
        return hdrs

    def _cookie_header_for(self, url: str) -> str:
        with self._io_lock:
            req = urllib.request.Request(url)
            self.cookie_jar.add_cookie_header(req)
            return req.get_header("Cookie") or ""

    def _retry_delay(self, attempt: int, headers: Any = None) -> float:
        if headers is not None:
            ra = headers.get("Retry-After")
            if ra and ra.isdigit():
                return min(float(ra), 15.0)
        return min(0.5 * (2 ** attempt), 8.0)

    def _request_json(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        retry_auth: bool = True,
    ) -> Any:
        url = f"{self.base_url}{path}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = self._base_headers(
            accept="application/json",
            include_origin=(method.upper() != "GET"),
        )
        if data is not None:
            headers["Content-Type"] = "application/json"

        last_exc: Optional[Exception] = None
        auth_retried = False

        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=self.connect_timeout) as resp:
                    self.save_cookies()
                    if resp.status == 204:
                        return True
                    raw = resp.read().decode("utf-8", errors="replace").strip()
                    if not raw:
                        return None
                    try:
                        return json.loads(raw)
                    except json.JSONDecodeError:
                        return raw
            except urllib.error.HTTPError as exc:
                try:
                    if exc.code == 401 and retry_auth and not auth_retried:
                        auth_retried = True
                        self.ensure_session(force_refresh=True)
                        continue
                    if exc.code in TRANSIENT_HTTP_STATUSES and attempt < self.max_retries:
                        delay = self._retry_delay(attempt, exc.headers)
                        last_exc = exc
                        time.sleep(delay)
                        continue
                    err_body = ""
                    try:
                        err_body = exc.read().decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    payload = None
                    try:
                        payload = json.loads(err_body) if err_body else None
                    except json.JSONDecodeError:
                        payload = err_body
                    raise AdotAPIError(
                        _format_http_error(exc.code, method, path, err_body),
                        status=exc.code,
                        payload=payload,
                    ) from exc
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(self._retry_delay(attempt))
                    continue
                raise AdotAPIError(f"네트워크 오류 ({method} {path}): {exc}") from exc

        raise AdotAPIError(f"요청 실패 ({method} {path}): {last_exc}")

    # ------------------------------------------------------------------
    # Authentication / Session
    # ------------------------------------------------------------------

    def get_me(self, refresh: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        if (
            self._me_cache is not None
            and not refresh
            and (self._me_fetched_at == 0.0 or (now - self._me_fetched_at) < ME_CACHE_TTL_SECONDS)
        ):
            return self._me_cache
        res = self._request_json("GET", "/api/me", retry_auth=False)
        if not isinstance(res, dict):
            res = {"authenticated": False, "anonymous": False, "authentication_type": "NONE"}
        self._me_cache = res
        self._me_fetched_at = time.monotonic()
        return res

    def ensure_session(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Ensure we have either an authenticated or anonymous session (thread-safe)."""
        if not force_refresh and self._me_cache is not None:
            now = time.monotonic()
            if (self._me_cache.get("authenticated") or self._me_cache.get("anonymous")) and (
                self._me_fetched_at == 0.0 or (now - self._me_fetched_at) < ME_CACHE_TTL_SECONDS
            ):
                return self._me_cache

        with self._session_lock:
            me = self.get_me(refresh=force_refresh)
            if me.get("authenticated") or me.get("anonymous"):
                return me

            # Trigger official anonymous session flow with retries
            url = f"{self.base_url}/login?type=anonymous&redirect_uri=%2Fapi%2Fme"
            last_exc: Optional[Exception] = None
            for attempt in range(self.max_retries + 1):
                req = urllib.request.Request(
                    url,
                    headers=self._base_headers(accept="application/json"),
                    method="GET",
                )
                try:
                    with self._opener.open(req, timeout=self.connect_timeout) as resp:
                        raw = resp.read().decode("utf-8", errors="replace").strip()
                        self.save_cookies()
                        try:
                            me = json.loads(raw)
                        except json.JSONDecodeError:
                            me = self.get_me(refresh=True)
                    self._me_cache = me
                    self._me_fetched_at = time.monotonic()
                    return me
                except (urllib.error.HTTPError, urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
                    if isinstance(exc, urllib.error.HTTPError):
                        try:
                            exc.close()
                        except Exception:
                            pass
                    last_exc = exc
                    if attempt < self.max_retries:
                        time.sleep(self._retry_delay(attempt))
                        continue
                    raise AdotAPIError(f"익명 세션 발급 실패: {exc}") from exc
            raise AdotAPIError(f"익명 세션 발급 실패: {last_exc}")

    @property
    def is_guest(self) -> bool:
        me = self._me_cache or {}
        return not bool(me.get("authenticated"))

    # ------------------------------------------------------------------
    # Conversations
    # ------------------------------------------------------------------

    def create_conversation(self, agent_id: str = DEFAULT_AGENT_ID) -> Dict[str, Any]:
        self.ensure_session()
        res = self._request_json("POST", "/api/v1/conversations", body={"agent_id": agent_id})
        if not isinstance(res, dict) or not res.get("id"):
            raise AdotAPIError(f"대화 생성 실패: {res}")
        return res

    def get_conversation(self, conv_id: str) -> Optional[Dict[str, Any]]:
        self.ensure_session()
        return self._request_json("GET", f"/api/v1/conversations/{urllib.parse.quote(conv_id, safe='')}")

    def list_conversations(
        self,
        agent_id: str = DEFAULT_AGENT_ID,
        limit: int = 20,
        after_id: Optional[str] = None,
        channel: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.ensure_session()
        params = {"agent_id": agent_id, "limit": str(limit)}
        if after_id:
            params["after_id"] = after_id
        if channel:
            params["channel"] = channel
        qs = urllib.parse.urlencode(params)
        res = self._request_json("GET", f"/api/v1/conversations?{qs}")
        if not isinstance(res, dict):
            return {"items": [], "has_more": False}
        return res

    def list_call_history(
        self, limit: int = 20, after_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """List AI proxy call history (`b2c_call_agent`, `channel=call`)."""
        self._require_authenticated("대리 통화 내역")
        return self.list_conversations(
            agent_id="b2c_call_agent",
            limit=limit,
            after_id=after_id,
            channel="call",
        )

    def list_messages(self, conv_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        self.ensure_session()
        items: List[Dict[str, Any]] = []
        after_id: Optional[str] = None
        for _ in range(20):
            params = {"limit": str(limit)}
            if after_id:
                params["after_id"] = after_id
            qs = urllib.parse.urlencode(params)
            res = self._request_json(
                "GET", f"/api/v1/conversations/{urllib.parse.quote(conv_id, safe='')}/messages?{qs}"
            )
            if not isinstance(res, dict):
                break
            batch = res.get("items") or []
            items.extend(batch)
            if not res.get("has_more") or not res.get("last_id"):
                break
            after_id = res["last_id"]
        return items

    def rename_conversation(self, conv_id: str, title: str) -> Any:
        self.ensure_session()
        return self._request_json(
            "PATCH", f"/api/v1/conversations/{urllib.parse.quote(conv_id, safe='')}", body={"title": title}
        )

    def delete_conversations(
        self, ids: List[str], agent_id: str = DEFAULT_AGENT_ID
    ) -> Any:
        self.ensure_session()
        res = self._request_json(
            "DELETE",
            "/api/v1/conversations",
            body={"agent_id": agent_id, "ids": ids},
        )
        self.remove_local_conversation(ids)
        return res

    # ------------------------------------------------------------------
    # Drive / File Attachments & Downloads
    # ------------------------------------------------------------------

    def _require_authenticated(self, feature_name: str) -> None:
        me = self.ensure_session()
        if not me.get("authenticated"):
            raise AdotAPIError(
                f"{feature_name} 기능은 로그인 세션이 필요합니다. "
                "`adot auth login` 안내에 따라 `adot auth set-cookie`로 쿠키를 등록해 주세요.",
                status=401,
            )

    def get_upload_quota(self) -> Optional[Dict[str, Any]]:
        self._require_authenticated("파일 업로드")
        res = self._request_json("GET", "/api/v1/drive/api/uploads/quota")
        return res.get("data") if isinstance(res, dict) else None

    def upload_file(self, file_path: Path, agent_id: str = DEFAULT_AGENT_ID) -> Dict[str, Any]:
        """Upload a local file via multipart/form-data to /api/v1/drive/files."""
        self._require_authenticated("파일 첨부")
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise AdotAPIError(f"파일을 찾을 수 없습니다: {path}")

        ext = path.suffix.lstrip(".").lower()
        if ext not in ALLOWED_UPLOAD_EXTS:
            raise AdotAPIError(
                f"지원하지 않는 파일 형식입니다 (.{ext}). "
                f"지원 형식: {', '.join(sorted(ALLOWED_UPLOAD_EXTS))}"
            )

        data = path.read_bytes()
        is_image = ext in {"jpg", "jpeg", "png"}
        limit = MAX_IMAGE_BYTES if is_image else MAX_FILE_BYTES
        if len(data) > limit:
            raise AdotAPIError(
                f"파일 크기가 제한({limit // (1024 * 1024)}MB)을 초과했습니다: {path.name}"
            )

        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        boundary = f"----AdotCLIBoundary{uuid.uuid4().hex}"
        body = _encode_multipart(
            boundary=boundary,
            fields={"agentId": agent_id},
            files=[("files", path.name, mime_type, data)],
        )

        url = f"{self.base_url}/api/v1/drive/files"
        headers = {
            **self._base_headers(accept="application/json", include_origin=True),
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        }
        parsed: Any = {}
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with self._opener.open(req, timeout=self.idle_timeout) as resp:
                    self.save_cookies()
                    raw = resp.read().decode("utf-8", errors="replace").strip()
                    parsed = json.loads(raw) if raw else {}
                break
            except urllib.error.HTTPError as exc:
                try:
                    if exc.code in TRANSIENT_HTTP_STATUSES and attempt < self.max_retries:
                        delay = self._retry_delay(attempt, exc.headers)
                        last_exc = exc
                        time.sleep(delay)
                        continue
                    err_body = ""
                    try:
                        err_body = exc.read().decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    raise AdotAPIError(
                        _format_http_error(exc.code, "POST", "/api/v1/drive/files", err_body),
                        status=exc.code,
                        payload=err_body,
                    ) from exc
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(self._retry_delay(attempt))
                    continue
                raise AdotAPIError(f"파일 업로드 네트워크 오류: {exc}") from exc
        else:
            raise AdotAPIError(f"파일 업로드 실패: {last_exc}")

        uploaded = parsed.get("data") if isinstance(parsed, dict) else None
        if not uploaded:
            raise AdotAPIError(f"파일 업로드 응답이 비어 있습니다: {parsed}")
        if isinstance(uploaded, list):
            uploaded = uploaded[0]
        drive_file_id = (
            uploaded.get("drive_file_id")
            or uploaded.get("fileId")
            or uploaded.get("id")
            or ""
        )
        return {
            "drive_file_id": str(drive_file_id),
            "name": uploaded.get("name") or uploaded.get("fileName") or path.name,
            "mime_type": uploaded.get("mime_type") or uploaded.get("mimeType") or mime_type,
            "size": uploaded.get("size") or len(data),
            "raw": uploaded,
        }

    def complete_uploads(
        self,
        conversation_id: str,
        file_ids: List[str],
        query: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"conversationId": conversation_id, "fileIds": file_ids}
        if query:
            body["query"] = query
        res = self._request_json("POST", "/api/v1/drive/api/uploads/complete", body=body)
        if not isinstance(res, dict) or not res.get("data"):
            raise AdotAPIError(f"파일 업로드 완료 처리 실패: {res}")
        return res["data"]

    def drive_file_url(self, drive_file_id: str) -> str:
        return f"{self.base_url}/api/v1/drive/files/{urllib.parse.quote(drive_file_id, safe='')}"

    def download_file(self, file_id_or_url: str, dest_path: Path) -> Path:
        """Download a drive file (by ID or full URL) to dest_path using session cookies."""
        self.ensure_session()
        if file_id_or_url.startswith(("https://", "http://")):
            url = file_id_or_url
        else:
            url = self.drive_file_url(file_id_or_url)

        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
        try:
            with self._opener.open(req, timeout=self.idle_timeout) as resp:
                self.save_cookies()
                content = resp.read()
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            try:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                raise AdotAPIError(
                    _format_http_error(exc.code, "GET", url, err_body),
                    status=exc.code,
                    payload=err_body,
                ) from exc
            finally:
                try:
                    exc.close()
                except Exception:
                    pass

        dest = Path(dest_path).expanduser()
        if dest.is_dir():
            ext = mimetypes.guess_extension(ctype.split(";")[0].strip()) or ".bin"
            name = Path(urllib.parse.urlparse(url).path).name or "adot_file"
            if "." not in name:
                name += ext
            dest = dest / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        return dest

    # ------------------------------------------------------------------
    # 에이닷올 노트 (/api/note & /api/note-search)
    # ------------------------------------------------------------------

    def list_notes(self, page: int = 0, size: int = 10) -> Any:
        self._require_authenticated("에이닷올 노트")
        qs = urllib.parse.urlencode({"page": str(page), "size": str(size)})
        return self._request_json("GET", f"/api/note/v1/notes?{qs}")

    def get_note(self, note_id: str) -> Any:
        self._require_authenticated("에이닷올 노트")
        return self._request_json("GET", f"/api/note/v2/notes/{urllib.parse.quote(note_id, safe='')}")

    def get_note_transcript(self, note_id: str) -> Any:
        self._require_authenticated("에이닷올 노트")
        return self._request_json(
            "GET", f"/api/note/v1/notes/{urllib.parse.quote(note_id, safe='')}/transcripts/all"
        )

    def search_notes(self, query: str) -> Any:
        self._require_authenticated("에이닷올 노트")
        qs = urllib.parse.urlencode({"query": query})
        return self._request_json("GET", f"/api/note-search/search?{qs}")

    def list_note_folders(self) -> Any:
        self._require_authenticated("에이닷올 노트")
        return self._request_json("GET", "/api/note/v1/folders")

    def get_note_quota(self) -> Any:
        self._require_authenticated("에이닷올 노트")
        return self._request_json("GET", "/api/note/v1/user/quota")

    def create_note(self, title: Optional[str] = None, folder_id: Optional[str] = None) -> Dict[str, Any]:
        self._require_authenticated("에이닷올 노트 생성")
        body: Dict[str, Any] = {}
        if title:
            body["title"] = title
        if folder_id:
            body["folderId"] = folder_id
        res = self._request_json("POST", "/api/note/v2/notes", body=body)
        if isinstance(res, dict) and isinstance(res.get("data"), dict):
            return res["data"]
        if isinstance(res, dict):
            return res
        raise AdotAPIError(f"노트 생성 실패: {res}")

    def get_note_status(self, note_id: str) -> Any:
        self._require_authenticated("에이닷올 노트")
        return self._request_json("GET", f"/api/note/v1/notes/{urllib.parse.quote(note_id, safe='')}/status")

    def upload_note_audio(
        self,
        audio_path: Path,
        title: Optional[str] = None,
        folder_id: Optional[str] = None,
        note_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create a note (or reuse note_id) and upload an audio file via signed URL."""
        self._require_authenticated("에이닷올 노트 음성 업로드")
        path = Path(audio_path).expanduser()
        if not path.is_file():
            raise AdotAPIError(f"오디오 파일을 찾을 수 없습니다: {path}")

        if not note_id:
            created = self.create_note(title=title or path.stem, folder_id=folder_id)
            note_id = str(created.get("noteId") or created.get("id") or "")
            if not note_id:
                raise AdotAPIError(f"노트 ID를 받지 못했습니다: {created}")

        signed_res = self._request_json(
            "POST",
            "/api/note/v1/files/upload/signed-url",
            body={"noteId": note_id, "fileType": "audio"},
        )
        signed_url = ""
        if isinstance(signed_res, dict):
            data_obj = signed_res.get("data") if isinstance(signed_res.get("data"), dict) else signed_res
            signed_url = str(data_obj.get("signedUrl") or "")
        if not signed_url or not signed_url.startswith(("https://", "http://")):
            raise AdotAPIError(f"오디오 업로드 서명 URL 발급 실패: {signed_res}")

        raw_bytes = path.read_bytes()
        mime_type = mimetypes.guess_type(path.name)[0] or "audio/mpeg"
        boundary = f"----AdotNoteAudio{uuid.uuid4().hex}"
        body = _encode_multipart(
            boundary=boundary,
            fields={},
            files=[("file", path.name, mime_type, raw_bytes)],
        )
        headers = {
            "User-Agent": USER_AGENT,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        }
        req = urllib.request.Request(signed_url, data=body, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=self.idle_timeout) as resp:
                resp_raw = resp.read().decode("utf-8", errors="replace").strip()
                upload_status = resp.status
        except urllib.error.HTTPError as exc:
            try:
                err_txt = exc.read().decode("utf-8", errors="replace")
                raise AdotAPIError(
                    _format_http_error(exc.code, "POST", signed_url, err_txt),
                    status=exc.code,
                    payload=err_txt,
                ) from exc
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AdotAPIError(f"오디오 업로드 네트워크 오류: {exc}") from exc

        try:
            upload_data = json.loads(resp_raw) if resp_raw else {}
        except json.JSONDecodeError:
            upload_data = {"raw": resp_raw}

        return {
            "note_id": note_id,
            "file_name": path.name,
            "size": len(raw_bytes),
            "status": upload_status,
            "upload_response": upload_data,
        }

    def download_note_audio(self, note_id: str, dest_path: Path) -> Path:
        """Download the original audio recording of a note via signed URL."""
        self._require_authenticated("에이닷올 노트 오디오 다운로드")
        signed_res = self._request_json(
            "POST",
            "/api/note/v1/files/download/signed-url",
            body={"noteId": note_id, "fileType": "audio"},
        )
        signed_url = ""
        if isinstance(signed_res, dict):
            data_obj = signed_res.get("data") if isinstance(signed_res.get("data"), dict) else signed_res
            signed_url = str(data_obj.get("signedUrl") or "")
        if not signed_url or not signed_url.startswith(("https://", "http://")):
            raise AdotAPIError(f"오디오 다운로드 서명 URL 발급 실패: {signed_res}")
        return self.download_file(signed_url, dest_path)

    # ------------------------------------------------------------------
    # 장기기억 (Agentic / Episodic Memory)
    # ------------------------------------------------------------------

    def list_memories(self, agent_id: str = DEFAULT_AGENT_ID) -> List[Dict[str, Any]]:
        self._require_authenticated("장기기억(메모리)")
        aid = urllib.parse.quote(agent_id, safe='')
        res = self._request_json("GET", f"/api/apollo-api/agentic-memory-api/v1/summary/agents/{aid}/user/memories")
        if isinstance(res, dict):
            data = res.get("data")
            if isinstance(data, list):
                return data
        if isinstance(res, list):
            return res
        return []

    def delete_memory(self, memory_id: str, agent_id: str = DEFAULT_AGENT_ID) -> Any:
        self._require_authenticated("장기기억(메모리)")
        aid = urllib.parse.quote(agent_id, safe='')
        mid = urllib.parse.quote(memory_id, safe='')
        return self._request_json("DELETE", f"/api/apollo-api/agentic-memory-api/v1/agents/{aid}/user/memories/{mid}")

    def delete_memories(self, memory_ids: List[str], agent_id: str = DEFAULT_AGENT_ID) -> Any:
        self._require_authenticated("장기기억(메모리)")
        aid = urllib.parse.quote(agent_id, safe='')
        return self._request_json(
            "POST",
            f"/api/apollo-api/agentic-memory-api/v1/agents/{aid}/user/memories/bulk-delete",
            body={"memory_ids": memory_ids},
        )

    def delete_all_memories(self, agent_id: str = DEFAULT_AGENT_ID) -> Any:
        self._require_authenticated("장기기억(메모리)")
        aid = urllib.parse.quote(agent_id, safe='')
        return self._request_json("DELETE", f"/api/apollo-api/agentic-memory-api/v1/agents/{aid}/user/memories")

    def get_user_settings(self) -> Dict[str, Any]:
        self._require_authenticated("프로필 설정")
        res = self._request_json("GET", "/api/apollo-api/userProfile/settings")
        if isinstance(res, dict) and isinstance(res.get("data"), dict):
            return res["data"]
        return res if isinstance(res, dict) else {}

    def set_episodic_memory(self, enabled: bool) -> Any:
        self._require_authenticated("장기기억(메모리) 설정")
        return self._request_json(
            "POST",
            "/api/apollo-api/userProfile/setting/episodic-memory",
            body={"episodicMemory": bool(enabled)},
        )

    # ------------------------------------------------------------------
    # 태스크 보드 (/api/task-board)
    # ------------------------------------------------------------------

    def get_task_board(self) -> Dict[str, Any]:
        self._require_authenticated("태스크 보드")
        res = self._request_json("GET", "/api/task-board/board")
        return res if isinstance(res, dict) else {}

    def get_task_board_section(self, status: str, cursor: Optional[str] = None) -> Dict[str, Any]:
        self._require_authenticated("태스크 보드")
        st = urllib.parse.quote(status, safe='')
        qs = f"?cursor={urllib.parse.quote(cursor, safe='')}" if cursor else ""
        res = self._request_json("GET", f"/api/task-board/board/{st}{qs}")
        return res if isinstance(res, dict) else {}

    def get_task_goal(self, goal_id: str) -> Dict[str, Any]:
        self._require_authenticated("태스크 보드")
        gid = urllib.parse.quote(goal_id, safe='')
        res = self._request_json("GET", f"/api/task-board/board/goals/{gid}")
        return res if isinstance(res, dict) else {}

    # ------------------------------------------------------------------
    # 페르소나 & 알림 센터
    # ------------------------------------------------------------------

    def get_personas(self) -> Any:
        self._require_authenticated("페르소나")
        res = self._request_json("GET", "/api/user-profile/v1/personas/mdn-persona/list")
        if isinstance(res, dict) and "data" in res:
            return res["data"]
        return res

    def get_unread_notifications(self) -> bool:
        self._require_authenticated("알림")
        res = self._request_json("GET", "/api/apollo-notification-center/v1/messages/unread")
        if isinstance(res, dict):
            data = res.get("data")
            if isinstance(data, dict):
                return bool(data.get("unread"))
            return bool(res.get("unread"))
        return False

    def mark_notifications_read(self) -> Any:
        self._require_authenticated("알림")
        return self._request_json("PUT", "/api/apollo-notification-center/v1/messages")

    # ------------------------------------------------------------------
    # SSE Chat Streaming with automatic Last-Event-ID resume
    # ------------------------------------------------------------------

    def cancel_dialog(
        self,
        dialog_id: str,
        conversation_id: Optional[str] = None,
        agent_id: str = DEFAULT_AGENT_ID,
    ) -> bool:
        qs = urllib.parse.urlencode({"agent_id": agent_id}) if agent_id else ""
        path = f"/api/v1/events/{urllib.parse.quote(dialog_id, safe='')}/cancel"
        if qs:
            path = f"{path}?{qs}"
        meta: Dict[str, Any] = {}
        if conversation_id:
            meta["conversation_id"] = conversation_id
        if agent_id:
            meta["agent_id"] = agent_id
        try:
            self._request_json("POST", path, body={"metadata": meta}, retry_auth=False)
            return True
        except Exception:
            return False

    def _open_sse_connection(
        self,
        method: str,
        path: str,
        body_bytes: Optional[bytes] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        retry_auth: bool = True,
    ) -> Tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        parsed = urllib.parse.urlparse(self.base_url)
        host = parsed.hostname or "all.adot.ai"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        full_url = f"{self.base_url}{path}"

        cookie_hdr = self._cookie_header_for(full_url)
        headers: Dict[str, str] = {
            "Host": host,
            **self._base_headers(
                accept="text/event-stream",
                include_origin=(method.upper() != "GET"),
            ),
            "Cache-Control": "no-cache",
        }
        if body_bytes is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body_bytes))
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        if extra_headers:
            headers.update(extra_headers)

        conn: http.client.HTTPConnection
        if parsed.scheme == "https":
            conn = http.client.HTTPSConnection(
                host, port, timeout=self.connect_timeout, context=self._ssl_ctx
            )
        else:
            conn = http.client.HTTPConnection(host, port, timeout=self.connect_timeout)

        try:
            conn.request(method, path, body=body_bytes, headers=headers)
            resp = conn.getresponse()
        except Exception:
            conn.close()
            raise

        self._absorb_response_cookies(full_url, resp)

        if resp.status == 401 and retry_auth:
            resp.read()
            conn.close()
            self.ensure_session(force_refresh=True)
            return self._open_sse_connection(
                method, path, body_bytes=body_bytes, extra_headers=extra_headers, retry_auth=False
            )

        if resp.status >= 400:
            err_txt = resp.read().decode("utf-8", errors="replace")
            conn.close()
            raise AdotAPIError(
                _format_http_error(resp.status, method, path, err_txt),
                status=resp.status,
                payload=err_txt,
            )

        # Switch socket to idle timeout for streaming reads
        if conn.sock is not None:
            try:
                conn.sock.settimeout(self.idle_timeout)
            except OSError:
                pass

        return conn, resp

    def _consume_sse(
        self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse
    ) -> Iterator[SSEEvent]:
        def _raw_lines() -> Iterator[bytes]:
            while True:
                line = resp.readline()
                if not line:
                    break
                yield line

        try:
            yield from parse_sse_lines(_raw_lines())
        finally:
            try:
                resp.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def chat(
        self,
        text: str,
        conversation_id: Optional[str] = None,
        agent_id: str = DEFAULT_AGENT_ID,
        attachments: Optional[List[Path]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[str, str], None]] = None,
        on_raw_event: Optional[Callable[[SSEEvent], None]] = None,
        on_resume: Optional[Callable[[int], None]] = None,
    ) -> ChatResult:
        """Send a message (with optional file attachments) and stream the response."""
        me = self.ensure_session()
        if not conversation_id:
            conv = self.create_conversation(agent_id=agent_id)
            conversation_id = conv["id"]

        # Upload & complete attachments if provided
        json_parts: List[Dict[str, Any]] = []
        if attachments:
            uploaded_files: List[Dict[str, Any]] = []
            for path in attachments:
                if on_progress:
                    on_progress(f"파일 업로드 중: {Path(path).name}", "in_progress")
                uploaded_files.append(self.upload_file(path, agent_id=agent_id))
            file_ids = [f["drive_file_id"] for f in uploaded_files if f.get("drive_file_id")]
            if file_ids:
                comp = self.complete_uploads(conversation_id, file_ids, query=text or None)
                search_map = {
                    str(r["fileId"]): str(r["searchFileId"])
                    for r in (comp.get("results") or [])
                    if isinstance(r, dict) and r.get("fileId") and r.get("searchFileId")
                }
                payload_files = []
                for f in uploaded_files:
                    entry: Dict[str, Any] = {
                        "drive_file_id": f["drive_file_id"],
                        "name": f["name"],
                        "mime_type": f["mime_type"],
                        "size": f["size"],
                    }
                    if f["drive_file_id"] in search_map:
                        entry["search_file_id"] = search_map[f["drive_file_id"]]
                    payload_files.append(entry)
                json_parts.append(
                    {
                        "template_id": "user_attachment",
                        "json": {
                            "action": "attachment.v1",
                            "payload": {"files": payload_files},
                        },
                    }
                )

        title_hint = (text.strip() or (Path(attachments[0]).name if attachments else "새로운 대화")).replace("\n", " ")[:40]
        self.record_local_conversation(conversation_id, title=title_hint, agent_id=agent_id)

        dialog_id = generate_uuidv7()
        is_guest = not bool(me.get("authenticated"))
        qs = urllib.parse.urlencode({"agent_id": agent_id}) if agent_id else ""
        post_path = f"/api/v1/events?{qs}" if qs else "/api/v1/events"
        resume_path = (
            f"/api/v1/events/{urllib.parse.quote(dialog_id, safe='')}/stream?{qs}"
            if qs
            else f"/api/v1/events/{urllib.parse.quote(dialog_id, safe='')}/stream"
        )

        msg_content: List[Dict[str, Any]] = []
        if text:
            msg_content.append({"type": "text", "text": text})
        for jp in json_parts:
            msg_content.append({"type": "json", **jp})

        payload = {
            "dialog_id": dialog_id,
            "metadata": {
                "conversation_id": conversation_id,
                "agent_id": agent_id,
            },
            "context": {
                "client": {"channel": "web"},
                "member": {"is_guest": is_guest},
            },
            "message": {
                "role": "user",
                "content": msg_content,
            },
        }
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        block_has_delta: Dict[str, bool] = {}
        seen_done_msg_ids: Set[str] = set()
        chunks: List[str] = []
        sources: List[Dict[str, str]] = []
        seen_urls: Set[str] = set()
        images: List[Dict[str, str]] = []
        seen_images: Set[str] = set()
        cards: List[Dict[str, Any]] = []
        seen_cards: Set[str] = set()
        cursor: Optional[str] = None
        terminal: Optional[str] = None
        error_msg: Optional[str] = None
        accepted = False
        resumed_count = 0

        def _handle_event(ev: SSEEvent) -> bool:
            nonlocal cursor, terminal, error_msg
            if ev.event_id:
                cursor = ev.event_id
            if on_raw_event:
                on_raw_event(ev)

            if ev.name in ("history", "ping", "block.template", "start", "block.start"):
                return True

            meta = ev.data.get("metadata") or {}
            block_id = str(meta.get("block_id") or "default")
            msg_id = meta.get("message_id") or ev.data.get("message_id")

            if ev.name == "block.done" and msg_id:
                if msg_id in seen_done_msg_ids:
                    return True
                seen_done_msg_ids.add(str(msg_id))

            if ev.name == "block.delta":
                content = (
                    (ev.data.get("delta") or {}).get("content")
                    or (ev.data.get("message") or {}).get("content")
                    or []
                )
                delta_text = _extract_text(content)
                if delta_text:
                    block_has_delta[block_id] = True
                    chunks.append(delta_text)
                    if on_delta:
                        on_delta(delta_text)
                _collect_sources(content, sources, seen_urls)
                _collect_images(content, images, seen_images, self.drive_file_url)
                _collect_cards(content, cards, seen_cards)

            elif ev.name in ("block.message", "block.done"):
                content = (
                    (ev.data.get("message") or {}).get("content")
                    or (ev.data.get("delta") or {}).get("content")
                    or []
                )
                for item in content:
                    if not isinstance(item, dict) or item.get("type") != "json":
                        continue
                    j = item.get("json") or {}
                    if j.get("action") == "progress_message.v1" or item.get("template_id") in (
                        "progress_message",
                        "call_progress_message",
                    ):
                        payload_obj = j.get("payload") or {}
                        p_text = str(payload_obj.get("text") or "").strip()
                        p_status = str(payload_obj.get("status") or "in_progress")
                        if p_text and on_progress:
                            on_progress(p_text, p_status)

                _collect_sources(content, sources, seen_urls)
                _collect_images(content, images, seen_images, self.drive_file_url)
                _collect_cards(content, cards, seen_cards)

                msg_text = _extract_text(content)
                if msg_text and not block_has_delta.get(block_id):
                    if chunks and not chunks[-1].endswith("\n"):
                        sep = "\n\n"
                        chunks.append(sep)
                        if on_delta:
                            on_delta(sep)
                    block_has_delta[block_id] = True
                    chunks.append(msg_text)
                    if on_delta:
                        on_delta(msg_text)

            elif ev.name == "error":
                terminal = "error"
                msg_content = (ev.data.get("message") or {}).get("content")
                if msg_content:
                    error_msg = _extract_text(msg_content)
                if not error_msg:
                    error_msg = str(
                        (ev.data.get("error") or {}).get("message")
                        or "잠시 문제가 발생했어요. 다시 시도해 주세요."
                    )
                return False

            elif ev.name in ("done", "canceled"):
                terminal = ev.name
                return False

            return True

        try:
            # 1. Initial POST /api/v1/events (retry only if connection failed before acceptance)
            for post_attempt in range(self.max_retries + 1):
                try:
                    conn, resp = self._open_sse_connection("POST", post_path, body_bytes=body_bytes)
                    accepted = True
                    for ev in self._consume_sse(conn, resp):
                        if not _handle_event(ev):
                            break
                    break
                except AdotAPIError as exc:
                    if not accepted and exc.status in TRANSIENT_HTTP_STATUSES and post_attempt < self.max_retries:
                        time.sleep(self._retry_delay(post_attempt))
                        continue
                    if not accepted and not cursor:
                        raise
                    break
                except (socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException):
                    if not accepted and post_attempt < self.max_retries:
                        time.sleep(self._retry_delay(post_attempt))
                        continue
                    if not accepted and not cursor:
                        raise AdotAPIError("서버 연결에 실패했습니다. 네트워크 상태를 확인해 주세요.")
                    break

            # 2. If stream ended without terminal event, resume via GET /api/v1/events/{dialogId}/stream
            for attempt in range(1, self.max_sse_resumes + 1):
                if terminal is not None:
                    break
                resumed_count += 1
                if on_resume:
                    on_resume(attempt)
                extra_hdrs = {"Last-Event-ID": cursor} if cursor else None
                try:
                    conn, resp = self._open_sse_connection(
                        "GET", resume_path, extra_headers=extra_hdrs
                    )
                    for ev in self._consume_sse(conn, resp):
                        if not _handle_event(ev):
                            break
                except AdotAPIError as exc:
                    if exc.status == 404:
                        terminal = "lost"
                        break
                    if exc.status == 503:
                        break
                    time.sleep(0.5 * attempt)
                except (socket.timeout, TimeoutError, ConnectionError, http.client.HTTPException):
                    time.sleep(0.5 * attempt)

        except (KeyboardInterrupt, BrokenPipeError, ConnectionResetError):
            self.cancel_dialog(dialog_id, conversation_id=conversation_id, agent_id=agent_id)
            raise

        ended = terminal or "dropped"
        if ended == "dropped" and not error_msg and not chunks:
            error_msg = "스트림 연결이 예기치 않게 종료되었습니다."

        return ChatResult(
            dialog_id=dialog_id,
            conversation_id=conversation_id,
            text="".join(chunks),
            ended=ended,
            error=error_msg,
            sources=sources,
            images=images,
            cards=cards,
            resumed_count=resumed_count,
        )


def _format_http_error(status: int, method: str, path: str, body: str) -> str:
    if status == 401:
        return "인증이 만료되었습니다. `adot auth status` 또는 `adot auth logout` 후 다시 시도해 주세요."
    if status == 403:
        return "접근 권한이 없습니다 (HTTP 403). 세션 상태를 확인하거나 잠시 후 다시 시도해 주세요."
    if status == 404:
        return f"대상을 찾을 수 없습니다 (HTTP 404: {path}). 대화 ID가 유효한지 확인해 주세요."
    if status == 429:
        return "요청이 너무 많습니다 (HTTP 429). 잠시 후 다시 시도해 주세요."
    if status == 503:
        return "에이닷올 서비스가 점검 중이거나 일시적으로 응답할 수 없습니다 (HTTP 503)."
    snippet = body.strip()[:200]
    return f"HTTP {status} ({method} {path})" + (f": {snippet}" if snippet else "")


def _extract_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    parts: List[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            t = item.get("text")
            if isinstance(t, str):
                parts.append(t)
    return "".join(parts)


def _collect_sources(
    content: Any, out: List[Dict[str, str]], seen_urls: Set[str]
) -> None:
    """Recursively look for web citation links inside json content payloads."""
    if not isinstance(content, list):
        return

    def _walk(obj: Any) -> None:
        if isinstance(obj, list):
            for x in obj:
                _walk(x)
        elif isinstance(obj, dict):
            url = obj.get("url")
            if isinstance(url, str) and url.startswith(("https://", "http://")):
                title = (
                    obj.get("title")
                    or obj.get("site_name")
                    or obj.get("cp_name")
                    or obj.get("siteName")
                    or url
                )
                if url not in seen_urls:
                    seen_urls.add(url)
                    out.append({"title": str(title).strip(), "url": url})
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    _walk(v)

    for item in content:
        if isinstance(item, dict) and item.get("type") == "json":
            _walk(item.get("json"))


def _collect_images(
    content: Any,
    out: List[Dict[str, str]],
    seen: Set[str],
    drive_url_fn: Callable[[str], str],
) -> None:
    """Extract generated_image or drive-backed image entries from JSON payloads."""
    if not isinstance(content, list):
        return

    def _add(url: str, name: str = "", file_id: str = "") -> None:
        key = file_id or url
        if not key or key in seen:
            return
        seen.add(key)
        entry = {"url": url, "name": name}
        if file_id:
            entry["drive_file_id"] = file_id
        out.append(entry)

    def _walk(obj: Any, is_img_ctx: bool = False) -> None:
        if isinstance(obj, list):
            for x in obj:
                _walk(x, is_img_ctx=is_img_ctx)
        elif isinstance(obj, dict):
            dfid = obj.get("drive_file_id")
            mime = str(obj.get("mime_type") or "")
            if isinstance(dfid, str) and (is_img_ctx or mime.startswith("image/")):
                _add(drive_url_fn(dfid), str(obj.get("name") or ""), dfid)
            elif is_img_ctx and isinstance(obj.get("url"), str) and obj["url"].startswith(("https://", "http://")):
                _add(obj["url"], str(obj.get("name") or ""))
            for k, v in obj.items():
                if isinstance(v, (dict, list)):
                    _walk(v, is_img_ctx=is_img_ctx or k in ("images", "image", "generated_image"))

    for item in content:
        if not isinstance(item, dict) or item.get("type") != "json":
            continue
        tpl = str(item.get("template_id") or "")
        is_gen = tpl == "generated_image"
        _walk(item.get("json"), is_img_ctx=is_gen)


_IGNORED_CARD_TEMPLATES = {"progress_message", "call_progress_message", "user_attachment", "generated_image"}
_IGNORED_CARD_ACTIONS = {"progress_message.v1", "core.llm_message.v1", "attachment.v1", "error.v1"}


def _collect_cards(
    content: Any,
    out: List[Dict[str, Any]],
    seen: Set[str],
) -> None:
    """Extract human-readable summary of interactive cards (action_panel, buttons, etc.)."""
    if not isinstance(content, list):
        return

    for item in content:
        if not isinstance(item, dict) or item.get("type") != "json":
            continue
        tpl = str(item.get("template_id") or "")
        j = item.get("json")
        if not isinstance(j, dict):
            continue
        action = str(j.get("action") or "")
        if tpl in _IGNORED_CARD_TEMPLATES or action in _IGNORED_CARD_ACTIONS:
            continue

        payload = j.get("payload") if isinstance(j.get("payload"), dict) else j
        title = str(payload.get("title") or payload.get("header") or "").strip()
        desc = str(payload.get("description") or payload.get("subtitle") or payload.get("text") or "").strip()

        buttons: List[str] = []
        raw_btns = payload.get("buttons") or payload.get("actions") or payload.get("chips") or []
        if isinstance(payload.get("button"), dict):
            raw_btns = [payload["button"], *raw_btns] if isinstance(raw_btns, list) else [payload["button"]]
        if isinstance(raw_btns, list):
            for b in raw_btns:
                if isinstance(b, dict):
                    lbl = str(b.get("label") or b.get("text") or b.get("title") or "").strip()
                    if lbl:
                        buttons.append(lbl)

        if not title and not desc and not buttons:
            continue

        sig = f"{tpl}|{action}|{title}|{desc}|{'/'.join(buttons)}"
        if sig in seen:
            continue
        seen.add(sig)
        out.append(
            {
                "template_id": tpl or action or "card",
                "title": title,
                "description": desc,
                "buttons": buttons,
            }
        )


def _encode_multipart(
    boundary: str,
    fields: Dict[str, str],
    files: List[Tuple[str, str, str, bytes]],
) -> bytes:
    """Encode fields and binary files into a multipart/form-data payload."""
    parts: List[bytes] = []
    b_bound = boundary.encode("ascii")
    for name, val in fields.items():
        parts.append(b"--" + b_bound + b"\r\n")
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        parts.append(str(val).encode("utf-8") + b"\r\n")
    for field_name, filename, content_type, data in files:
        safe_name = filename.replace('"', "_")
        parts.append(b"--" + b_bound + b"\r\n")
        parts.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("utf-8")
        )
        parts.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        parts.append(data + b"\r\n")
    parts.append(b"--" + b_bound + b"--\r\n")
    return b"".join(parts)
