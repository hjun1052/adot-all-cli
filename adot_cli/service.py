"""Cross-platform background service manager (macOS/Linux/Windows), clipboard, & cURL parser."""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from .client import get_default_config_dir
from .server import DEFAULT_HOST, DEFAULT_PORT

SERVICE_LABEL = "com.adot-cli.serve"
SYSTEMD_UNIT_NAME = "adot-serve.service"
WINDOWS_TASK_NAME = "AdotCLIServe"

LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
PLIST_PATH = LAUNCH_AGENTS_DIR / f"{SERVICE_LABEL}.plist"
SYSTEMD_USER_DIR = Path.home() / ".config" / "systemd" / "user"
SYSTEMD_UNIT_PATH = SYSTEMD_USER_DIR / SYSTEMD_UNIT_NAME

LOG_DIR = get_default_config_dir() / "logs"
STDOUT_LOG = LOG_DIR / "serve.log"
STDERR_LOG = LOG_DIR / "serve.err.log"
WINDOWS_RUNNER_PATH = get_default_config_dir() / "run-serve.cmd"


# ------------------------------------------------------------------
# Copy-as-cURL cookie parser (works for Chrome/Safari/Firefox/Edge on all OSes)
# ------------------------------------------------------------------


def extract_cookie_from_curl(raw_text: str) -> Optional[str]:
    """Extract Cookie header value from a browser 'Copy as cURL' snippet or raw header."""
    text = raw_text.strip()
    if not text:
        return None

    # Normalize bash (\) and Windows CMD (^) line continuations
    joined = re.sub(r"[\\^]\r?\n", " ", text)
    # Remove CMD caret-escaped quotes (^") if copied as "Copy as cURL (cmd)"
    if '^"' in joined:
        joined = joined.replace('^"', '"')

    lower = joined.lower()
    if lower.startswith("curl ") or " -h " in lower or " -b " in lower or "--cookie" in lower:
        try:
            tokens = shlex.split(joined, posix=True)
        except ValueError:
            tokens = []

        for idx, tok in enumerate(tokens):
            if tok in ("-b", "--cookie") and idx + 1 < len(tokens):
                val = tokens[idx + 1].strip()
                if "=" in val:
                    return val
            if tok in ("-H", "--header") and idx + 1 < len(tokens):
                hdr = tokens[idx + 1]
                if ":" in hdr:
                    k, v = hdr.split(":", 1)
                    if k.strip().lower() == "cookie" and "=" in v:
                        return v.strip()

    # Fallback regex for Cookie: header line
    m = re.search(r"(?im)^cookie\s*:\s*(.+)$", text)
    if m and "=" in m.group(1):
        return m.group(1).strip()

    # Raw cookie string directly (e.g. SESSION=...; DEVICE_SERIAL_NUMBER=...)
    if "=" in text and "\n" not in text and not text.lower().startswith("curl "):
        return text

    return None


# ------------------------------------------------------------------
# Cross-platform clipboard helpers (macOS / Linux / Windows)
# ------------------------------------------------------------------


def read_clipboard() -> str:
    """Read text from the OS clipboard (macOS / Linux / Windows)."""
    if sys.platform == "darwin":
        proc = subprocess.run(["pbpaste"], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return proc.stdout
        raise RuntimeError(f"pbpaste 실행 실패: {proc.stderr.strip()}")

    if sys.platform == "win32":
        for exe in ("pwsh", "powershell"):
            if shutil.which(exe):
                proc = subprocess.run(
                    [exe, "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if proc.returncode == 0:
                    return proc.stdout
        raise RuntimeError("Windows 클립보드 읽기 실패 (PowerShell 필요)")

    # Linux (Wayland / X11)
    candidates = [
        ["wl-paste", "--no-newline"],
        ["xclip", "-selection", "clipboard", "-o"],
        ["xsel", "--clipboard", "--output"],
    ]
    for cmd in candidates:
        if shutil.which(cmd[0]):
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                return proc.stdout
    raise RuntimeError("Linux 클립보드 도구를 찾을 수 없습니다 (wl-clipboard, xclip 또는 xsel 설치 필요)")


def write_clipboard(text: str) -> None:
    """Write text to the OS clipboard (macOS / Linux / Windows)."""
    if sys.platform == "darwin":
        proc = subprocess.run(["pbcopy"], input=text, text=True, capture_output=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"pbcopy 실행 실패: {proc.stderr.strip()}")
        return

    if sys.platform == "win32":
        for exe in ("pwsh", "powershell"):
            if shutil.which(exe):
                proc = subprocess.run(
                    [
                        exe,
                        "-NoProfile",
                        "-Command",
                        "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
                        "$input | Out-String -NoNewline | Set-Clipboard",
                    ],
                    input=text,
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    check=False,
                )
                if proc.returncode == 0:
                    return
        raise RuntimeError("Windows 클립보드 복사 실패 (PowerShell 필요)")

    # Linux (Wayland / X11)
    candidates = [
        ["wl-copy"],
        ["xclip", "-selection", "clipboard"],
        ["xsel", "--clipboard", "--input"],
    ]
    for cmd in candidates:
        if shutil.which(cmd[0]):
            proc = subprocess.run(cmd, input=text, text=True, capture_output=True, check=False)
            if proc.returncode == 0:
                return
    raise RuntimeError("Linux 클립보드 도구를 찾을 수 없습니다 (wl-clipboard, xclip 또는 xsel 설치 필요)")


# ------------------------------------------------------------------
# Service definition builders (pure functions, unit-testable on any OS)
# ------------------------------------------------------------------


def build_launchd_plist(
    adot_bin: Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    api_key: Optional[str] = None,
    label: str = SERVICE_LABEL,
    stdout_log: Path = STDOUT_LOG,
    stderr_log: Path = STDERR_LOG,
) -> Dict[str, Any]:
    program_args: List[str] = [
        sys.executable,
        str(adot_bin),
        "serve",
        "--host",
        host,
        "--port",
        str(port),
    ]
    env_vars: Dict[str, str] = {
        "PYTHONUNBUFFERED": "1",
        "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    }
    if api_key:
        env_vars["ADOT_API_KEY"] = api_key

    return {
        "Label": label,
        "ProgramArguments": program_args,
        "EnvironmentVariables": env_vars,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(stdout_log),
        "StandardErrorPath": str(stderr_log),
    }


def build_systemd_unit(
    adot_bin: Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    api_key: Optional[str] = None,
    stdout_log: Path = STDOUT_LOG,
    stderr_log: Path = STDERR_LOG,
) -> str:
    exec_cmd = f'"{sys.executable}" "{adot_bin}" serve --host {host} --port {port}'
    env_lines = ['Environment="PYTHONUNBUFFERED=1"']
    if api_key:
        safe_key = api_key.replace('"', '\\"')
        env_lines.append(f'Environment="ADOT_API_KEY={safe_key}"')
    env_block = "\n".join(env_lines)
    return (
        "[Unit]\n"
        "Description=SKT Adot All OpenAI-Compatible Local Server\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"{env_block}\n"
        f"ExecStart={exec_cmd}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        f"StandardOutput=append:{stdout_log}\n"
        f"StandardError=append:{stderr_log}\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def build_windows_runner_cmd(
    adot_bin: Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    api_key: Optional[str] = None,
    stdout_log: Path = STDOUT_LOG,
    stderr_log: Path = STDERR_LOG,
) -> str:
    lines = [
        "@echo off",
        "set PYTHONUNBUFFERED=1",
        "set PYTHONUTF8=1",
    ]
    if api_key:
        lines.append(f"set ADOT_API_KEY={api_key}")
    lines.append(
        f'"{sys.executable}" "{adot_bin}" serve --host {host} --port {port} '
        f'>> "{stdout_log}" 2>> "{stderr_log}"'
    )
    return "\r\n".join(lines) + "\r\n"


# ------------------------------------------------------------------
# Platform service lifecycle operations
# ------------------------------------------------------------------


def _run(cmd: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _mac_domain() -> str:
    return f"gui/{os.getuid()}"


def install_service(
    adot_bin: Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    api_key: Optional[str] = None,
) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    if sys.platform == "darwin":
        PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
        plist_data = build_launchd_plist(adot_bin=adot_bin, host=host, port=port, api_key=api_key)
        with open(PLIST_PATH, "wb") as f:
            plistlib.dump(plist_data, f)
        try:
            os.chmod(PLIST_PATH, 0o600)
        except OSError:
            pass
        _run(["launchctl", "bootout", _mac_domain(), str(PLIST_PATH)])
        res = _run(["launchctl", "bootstrap", _mac_domain(), str(PLIST_PATH)])
        if res.returncode != 0:
            res2 = _run(["launchctl", "load", "-w", str(PLIST_PATH)])
            if res2.returncode != 0:
                raise RuntimeError(f"launchctl 등록 실패: {res.stderr.strip() or res2.stderr.strip()}")
        return PLIST_PATH

    if sys.platform.startswith("linux"):
        SYSTEMD_UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        unit_text = build_systemd_unit(adot_bin=adot_bin, host=host, port=port, api_key=api_key)
        SYSTEMD_UNIT_PATH.write_text(unit_text, encoding="utf-8")
        try:
            os.chmod(SYSTEMD_UNIT_PATH, 0o600)
        except OSError:
            pass
        _run(["systemctl", "--user", "daemon-reload"])
        res = _run(["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME])
        if res.returncode != 0:
            raise RuntimeError(f"systemd --user 등록 실패: {res.stderr.strip()}")
        return SYSTEMD_UNIT_PATH

    if sys.platform == "win32":
        WINDOWS_RUNNER_PATH.parent.mkdir(parents=True, exist_ok=True)
        WINDOWS_RUNNER_PATH.write_text(
            build_windows_runner_cmd(adot_bin=adot_bin, host=host, port=port, api_key=api_key),
            encoding="utf-8",
        )
        res = _run(
            [
                "schtasks",
                "/Create",
                "/F",
                "/SC",
                "ONLOGON",
                "/TN",
                WINDOWS_TASK_NAME,
                "/TR",
                f'cmd.exe /c "{WINDOWS_RUNNER_PATH}"',
            ]
        )
        if res.returncode != 0:
            raise RuntimeError(f"Windows 작업 스케줄러 등록 실패: {res.stderr.strip() or res.stdout.strip()}")
        _run(["schtasks", "/Run", "/TN", WINDOWS_TASK_NAME])
        return WINDOWS_RUNNER_PATH

    raise RuntimeError(f"지원하지 않는 OS 플랫폼입니다: {sys.platform}")


def uninstall_service() -> bool:
    if sys.platform == "darwin":
        _run(["launchctl", "bootout", _mac_domain(), str(PLIST_PATH)])
        _run(["launchctl", "unload", "-w", str(PLIST_PATH)])
        if PLIST_PATH.exists():
            PLIST_PATH.unlink()
            return True
        return False

    if sys.platform.startswith("linux"):
        _run(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME])
        removed = False
        if SYSTEMD_UNIT_PATH.exists():
            SYSTEMD_UNIT_PATH.unlink()
            removed = True
        _run(["systemctl", "--user", "daemon-reload"])
        return removed

    if sys.platform == "win32":
        _run(["schtasks", "/End", "/TN", WINDOWS_TASK_NAME])
        res = _run(["schtasks", "/Delete", "/F", "/TN", WINDOWS_TASK_NAME])
        removed = res.returncode == 0
        if WINDOWS_RUNNER_PATH.exists():
            WINDOWS_RUNNER_PATH.unlink()
            removed = True
        return removed

    raise RuntimeError(f"지원하지 않는 OS 플랫폼입니다: {sys.platform}")


def start_service() -> None:
    if sys.platform == "darwin":
        res = _run(["launchctl", "kickstart", "-k", f"{_mac_domain()}/{SERVICE_LABEL}"])
        if res.returncode != 0:
            res2 = _run(["launchctl", "start", SERVICE_LABEL])
            if res2.returncode != 0:
                raise RuntimeError(f"서비스 시작 실패 (`adot service install` 먼저 실행): {res.stderr.strip()}")
        return

    if sys.platform.startswith("linux"):
        res = _run(["systemctl", "--user", "restart", SYSTEMD_UNIT_NAME])
        if res.returncode != 0:
            raise RuntimeError(f"systemd 서비스 시작 실패: {res.stderr.strip()}")
        return

    if sys.platform == "win32":
        res = _run(["schtasks", "/Run", "/TN", WINDOWS_TASK_NAME])
        if res.returncode != 0:
            raise RuntimeError(f"작업 스케줄러 시작 실패: {res.stderr.strip() or res.stdout.strip()}")
        return

    raise RuntimeError(f"지원하지 않는 OS 플랫폼입니다: {sys.platform}")


def stop_service() -> None:
    if sys.platform == "darwin":
        res = _run(["launchctl", "bootout", _mac_domain(), str(PLIST_PATH)])
        if res.returncode != 0:
            _run(["launchctl", "stop", SERVICE_LABEL])
        return

    if sys.platform.startswith("linux"):
        _run(["systemctl", "--user", "stop", SYSTEMD_UNIT_NAME])
        return

    if sys.platform == "win32":
        _run(["schtasks", "/End", "/TN", WINDOWS_TASK_NAME])
        return

    raise RuntimeError(f"지원하지 않는 OS 플랫폼입니다: {sys.platform}")


def service_status() -> Dict[str, Any]:
    if sys.platform == "darwin":
        installed = PLIST_PATH.exists()
        running = False
        pid: Optional[int] = None
        if installed:
            res = _run(["launchctl", "print", f"{_mac_domain()}/{SERVICE_LABEL}"])
            if res.returncode == 0:
                m = re.search(r"\bpid\s*=\s*(\d+)", res.stdout)
                if m:
                    pid = int(m.group(1))
                    running = True
                elif "state = running" in res.stdout:
                    running = True
        return {
            "backend": "macOS launchd",
            "label": SERVICE_LABEL,
            "installed": installed,
            "running": running,
            "pid": pid,
            "config_path": str(PLIST_PATH),
            "stdout_log": str(STDOUT_LOG),
            "stderr_log": str(STDERR_LOG),
        }

    if sys.platform.startswith("linux"):
        installed = SYSTEMD_UNIT_PATH.exists()
        running = False
        pid = None
        if installed:
            res = _run(["systemctl", "--user", "show", SYSTEMD_UNIT_NAME, "-p", "ActiveState", "-p", "MainPID"])
            if res.returncode == 0:
                running = "ActiveState=active" in res.stdout
                m = re.search(r"MainPID=(\d+)", res.stdout)
                if m and int(m.group(1)) > 0:
                    pid = int(m.group(1))
        return {
            "backend": "Linux systemd --user",
            "label": SYSTEMD_UNIT_NAME,
            "installed": installed,
            "running": running,
            "pid": pid,
            "config_path": str(SYSTEMD_UNIT_PATH),
            "stdout_log": str(STDOUT_LOG),
            "stderr_log": str(STDERR_LOG),
        }

    if sys.platform == "win32":
        res = _run(["schtasks", "/Query", "/TN", WINDOWS_TASK_NAME, "/FO", "LIST"])
        installed = res.returncode == 0
        running = installed and ("Running" in res.stdout or "실행 중" in res.stdout)
        return {
            "backend": "Windows Task Scheduler",
            "label": WINDOWS_TASK_NAME,
            "installed": installed,
            "running": running,
            "pid": None,
            "config_path": str(WINDOWS_RUNNER_PATH),
            "stdout_log": str(STDOUT_LOG),
            "stderr_log": str(STDERR_LOG),
        }

    return {
        "backend": sys.platform,
        "label": SERVICE_LABEL,
        "installed": False,
        "running": False,
        "pid": None,
        "config_path": "",
        "stdout_log": str(STDOUT_LOG),
        "stderr_log": str(STDERR_LOG),
    }
