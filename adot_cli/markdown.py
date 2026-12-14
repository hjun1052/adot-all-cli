"""Zero-dependency streaming ANSI Markdown renderer for terminal output."""

from __future__ import annotations

import re
import sys
from typing import Any, List, Optional

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_FENCE_RE = re.compile(r"^\s*```([A-Za-z0-9_+-]*)\s*$")
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+(.*)$")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")


def _render_inline(text: str) -> str:
    """Render inline markdown (**bold**, `code`, [label](url)) with ANSI codes."""
    # Protect inline code spans first so bold/link regexes don't touch inside code
    code_tokens: List[str] = []

    def _sub_code(m: re.Match) -> str:
        idx = len(code_tokens)
        code_tokens.append(f"\033[38;5;215m{m.group(1)}\033[0m")
        return f"\x00CODE{idx}\x00"

    out = _INLINE_CODE_RE.sub(_sub_code, text)
    out = _LINK_RE.sub(lambda m: f"\033[4;36m{m.group(1)}\033[0m \033[2m({m.group(2)})\033[0m", out)
    out = _BOLD_RE.sub(lambda m: f"\033[1m{m.group(1)}\033[0m", out)

    for idx, tok in enumerate(code_tokens):
        out = out.replace(f"\x00CODE{idx}\x00", tok)
    return out


class StreamingMarkdownRenderer:
    """Line-buffered streaming Markdown -> ANSI terminal renderer."""

    def __init__(self, stream: Any = None, enabled: bool = True) -> None:
        self.stream = stream if stream is not None else sys.stdout
        self.enabled = enabled
        self._buf = ""
        self._in_code_block = False
        self._code_lang = ""

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        if not self.enabled:
            self.stream.write(chunk)
            self.stream.flush()
            return

        self._buf += chunk
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._write_line(line)
        self.stream.flush()

    def finish(self) -> None:
        if not self.enabled:
            return
        if self._buf:
            self._write_line(self._buf)
            self._buf = ""
        if self._in_code_block:
            self.stream.write("\033[2m" + "─" * 40 + "\033[0m\n")
            self._in_code_block = False
        self.stream.flush()

    def _write_line(self, raw_line: str) -> None:
        line = raw_line.rstrip("\r")
        fence_m = _FENCE_RE.match(line)
        if fence_m:
            if not self._in_code_block:
                self._in_code_block = True
                self._code_lang = fence_m.group(1) or "code"
                header = f"── {self._code_lang} " + "─" * max(4, 36 - len(self._code_lang))
                self.stream.write(f"\033[2;36m{header}\033[0m\n")
            else:
                self._in_code_block = False
                self._code_lang = ""
                self.stream.write("\033[2;36m" + "─" * 40 + "\033[0m\n")
            return

        if self._in_code_block:
            self.stream.write(f"\033[36m  {line}\033[0m\n")
            return

        heading_m = _HEADING_RE.match(line)
        if heading_m:
            level = len(heading_m.group(1))
            title = _render_inline(heading_m.group(2))
            color = "1;36" if level <= 2 else "1;34"
            self.stream.write(f"\033[{color}m{title}\033[0m\n")
            return

        bullet_m = _BULLET_RE.match(line)
        if bullet_m:
            indent, body = bullet_m.group(1), bullet_m.group(2)
            self.stream.write(f"{indent}\033[36m•\033[0m {_render_inline(body)}\n")
            return

        self.stream.write(_render_inline(line) + "\n")
