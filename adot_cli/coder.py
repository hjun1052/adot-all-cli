"""ADA-style code-block coding harness (`adot code`) for SKT A.ll."""

from __future__ import annotations

import difflib
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .client import AdotAPIError, AdotClient, DEFAULT_AGENT_ID

IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    "target",
}

FILE_BLOCK_RE = re.compile(
    r"###\s*FILE:\s*([^\n]+?)\s*\r?\n```[a-zA-Z0-9_+-]*\r?\n(.*?)```",
    re.DOTALL,
)

PATCH_BLOCK_RE = re.compile(
    r"###\s*PATCH:\s*([^\n]+?)\s*\r?\n```[a-zA-Z0-9_+-]*\r?\n(.*?)```",
    re.DOTALL,
)

SEARCH_REPLACE_RE = re.compile(
    r"<<<<<<<\s*SEARCH\r?\n(.*?)\r?\n=======\r?\n(.*?)\r?\n>>>>>>>\s*REPLACE",
    re.DOTALL,
)


@dataclass
class FileEdit:
    rel_path: str
    kind: str  # "file" or "patch"
    new_content: str
    old_content: Optional[str] = None
    error: Optional[str] = None


@dataclass
class CodeRunResult:
    conversation_id: str
    turns: int
    written_files: List[str] = field(default_factory=list)
    test_passed: Optional[bool] = None
    last_test_output: str = ""
    last_response_text: str = ""


def _safe_resolve(work_dir: Path, rel_path: str) -> Optional[Path]:
    cleaned = rel_path.strip().strip("`").strip('"').strip("'").replace("\\", "/")
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return None
    base = work_dir.resolve()
    target = (base / cleaned).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target


def scan_project_tree(work_dir: Path, max_files: int = 80) -> List[str]:
    """Return a compact list of relative file paths in work_dir."""
    base = work_dir.resolve()
    found: List[str] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE_DIRS and not d.startswith("."))
        for fname in sorted(files):
            if fname.startswith(".") and fname not in (".adot.md", ".env.example"):
                continue
            full = Path(root) / fname
            try:
                rel = full.relative_to(base).as_posix()
            except ValueError:
                continue
            found.append(rel)
            if len(found) >= max_files:
                return found
    return found


def parse_file_edits(text: str, work_dir: Path) -> List[FileEdit]:
    """Parse both `### FILE:` (full file) and `### PATCH:` (SEARCH/REPLACE) blocks."""
    edits: List[FileEdit] = []

    for m in FILE_BLOCK_RE.finditer(text):
        rel = m.group(1).strip().strip("`")
        target = _safe_resolve(work_dir, rel)
        if target is None:
            edits.append(FileEdit(rel_path=rel, kind="file", new_content="", error=f"허용되지 않은 경로: {rel}"))
            continue
        old = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
        norm_rel = target.relative_to(work_dir.resolve()).as_posix()
        edits.append(FileEdit(rel_path=norm_rel, kind="file", new_content=m.group(2), old_content=old))

    for m in PATCH_BLOCK_RE.finditer(text):
        rel = m.group(1).strip().strip("`")
        target = _safe_resolve(work_dir, rel)
        if target is None:
            edits.append(FileEdit(rel_path=rel, kind="patch", new_content="", error=f"허용되지 않은 경로: {rel}"))
            continue
        norm_rel = target.relative_to(work_dir.resolve()).as_posix()
        if not target.is_file():
            edits.append(
                FileEdit(rel_path=norm_rel, kind="patch", new_content="", error=f"패치 대상 파일이 존재하지 않음: {norm_rel}")
            )
            continue
        old = target.read_text(encoding="utf-8", errors="replace")
        updated = old
        patch_blocks = list(SEARCH_REPLACE_RE.finditer(m.group(2)))
        if not patch_blocks:
            edits.append(
                FileEdit(rel_path=norm_rel, kind="patch", new_content="", old_content=old, error="SEARCH/REPLACE 블록 형식 오류")
            )
            continue
        err: Optional[str] = None
        for pb in patch_blocks:
            search_txt = pb.group(1)
            replace_txt = pb.group(2)
            if search_txt not in updated:
                err = f"SEARCH 블록을 파일에서 찾지 못함 ({norm_rel})"
                break
            updated = updated.replace(search_txt, replace_txt, 1)
        edits.append(FileEdit(rel_path=norm_rel, kind="patch", new_content=updated, old_content=old, error=err))

    return edits


def render_diff(edit: FileEdit, use_color: bool = False) -> str:
    """Render a concise unified diff for a FileEdit."""
    if edit.old_content is None:
        line_count = len(edit.new_content.splitlines())
        hdr = f"+++ {edit.rel_path} (새 파일, {line_count}줄)"
        return f"\033[32m{hdr}\033[0m" if use_color else hdr

    diff_lines = list(
        difflib.unified_diff(
            edit.old_content.splitlines(),
            edit.new_content.splitlines(),
            fromfile=f"a/{edit.rel_path}",
            tofile=f"b/{edit.rel_path}",
            lineterm="",
            n=2,
        )
    )
    if not diff_lines:
        return f"= {edit.rel_path} (변경 없음)"

    out: List[str] = []
    for line in diff_lines[:60]:
        if use_color:
            if line.startswith("+") and not line.startswith("+++"):
                out.append(f"\033[32m{line}\033[0m")
            elif line.startswith("-") and not line.startswith("---"):
                out.append(f"\033[31m{line}\033[0m")
            elif line.startswith("@@"):
                out.append(f"\033[36m{line}\033[0m")
            else:
                out.append(line)
        else:
            out.append(line)
    if len(diff_lines) > 60:
        out.append(f"... ({len(diff_lines) - 60}줄 생략)")
    return "\n".join(out)


def build_coding_prompt(
    task: str,
    work_dir: Path,
    context_files: Optional[List[Path]] = None,
    project_context: Optional[str] = None,
    test_cmd: Optional[str] = None,
) -> str:
    """Build a structured, compact coding prompt optimized for all.adot.ai."""
    sections: List[str] = [
        "[코딩 에이전트 출력 규칙]\n"
        "당신은 시니어 소프트웨어 엔지니어입니다. 요청에 맞는 완전하고 실행 가능한 코드를 작성하세요.\n"
        "파일을 생성하거나 전체 수정할 때는 반드시 아래 형식을 정확히 지키세요:\n\n"
        "### FILE: 상대경로/파일명\n"
        "```언어\n"
        "전체 파일 코드\n"
        "```\n\n"
        "기존 파일의 일부만 수정할 때는 아래 형식도 사용할 수 있습니다:\n\n"
        "### PATCH: 상대경로/파일명\n"
        "```diff\n"
        "<<<<<<< SEARCH\n"
        "기존 코드\n"
        "=======\n"
        "수정된 코드\n"
        ">>>>>>> REPLACE\n"
        "```\n\n"
        "주의:\n"
        "- 생략(`...`, `# TODO`) 없이 바로 실행 가능한 완전한 코드를 출력하세요.\n"
        "- 파일 쓰기 도구가 없다고 거절하지 말고, 위 `### FILE:` 코드 블록으로 출력하면 로컬 하네스가 자동으로 파일을 저장하고 테스트합니다.\n"
        "- 불필요한 장황한 설명은 최소화하세요."
    ]

    if project_context:
        sections.append(f"[프로젝트 지침]\n{project_context[:1500]}")

    tree = scan_project_tree(work_dir, max_files=40)
    if tree:
        sections.append("[현재 디렉터리 파일 목록]\n" + "\n".join(f"- {p}" for p in tree))

    if context_files:
        file_chunks: List[str] = []
        budget = 2200
        used = 0
        for p in context_files:
            if not p.is_file():
                continue
            try:
                raw = p.read_bytes()
                if b"\x00" in raw[:2048]:
                    continue
                txt = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            try:
                rel = p.resolve().relative_to(work_dir.resolve()).as_posix()
            except ValueError:
                rel = p.name
            remaining = budget - used
            if remaining <= 200:
                break
            snippet = txt[:remaining]
            if len(txt) > remaining:
                snippet += "\n... (truncated)"
            file_chunks.append(f"### EXISTING: {rel}\n```\n{snippet}\n```")
            used += len(snippet)
        if file_chunks:
            sections.append("[참고 파일]\n" + "\n\n".join(file_chunks))

    if test_cmd:
        sections.append(f"[검증 명령]\n코드 작성 후 로컬에서 `{test_cmd}` 명령으로 자동 검증합니다. 반드시 통과하도록 작성하세요.")

    sections.append(f"[요구사항]\n{task}")
    return "\n\n".join(sections)


def check_python_syntax(rel_path: str, content: str) -> Optional[str]:
    """Validate Python syntax before writing to disk; return formatted error or None."""
    if not rel_path.endswith(".py"):
        return None
    try:
        compile(content, rel_path, "exec")
        return None
    except SyntaxError as exc:
        line_no = exc.lineno or 0
        lines = content.splitlines()
        snippet = ""
        if 1 <= line_no <= len(lines):
            start = max(1, line_no - 2)
            end = min(len(lines), line_no + 2)
            snippet = "\n".join(f"{i:4d}: {lines[i - 1]}" for i in range(start, end + 1))
        return f"{rel_path}:{line_no} SyntaxError: {exc.msg}\n{snippet}".strip()


def extract_error_context(output: str, work_dir: Path) -> Tuple[List[str], str]:
    """Extract failing project filenames and numbered code snippets around traceback lines."""
    base = work_dir.resolve()
    tb_re = re.compile(r'File "([^"]+)", line (\d+)')
    failing_files: List[str] = []
    snippets: List[str] = []
    seen_pairs: set[Tuple[str, int]] = set()

    for m in tb_re.finditer(output):
        raw_path, line_str = m.group(1), m.group(2)
        line_no = int(line_str)
        p = Path(raw_path)
        if not p.is_absolute():
            p = (base / p).resolve()
        else:
            p = p.resolve()
        try:
            rel = p.relative_to(base).as_posix()
        except ValueError:
            continue
        if rel not in failing_files:
            failing_files.append(rel)
        if (rel, line_no) in seen_pairs or not p.is_file():
            continue
        seen_pairs.add((rel, line_no))
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(1, line_no - 5)
            end = min(len(lines), line_no + 5)
            ctx = "\n".join(f"{i:4d}: {lines[i - 1]}" for i in range(start, end + 1))
            snippets.append(f"### ERROR CONTEXT: {rel} (around line {line_no})\n```python\n{ctx}\n```")
        except OSError:
            pass

    return failing_files, "\n\n".join(snippets[:3])


def run_test_command(test_cmd: str, work_dir: Path, timeout: int = 60) -> Tuple[int, str]:
    try:
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run(
            test_cmd,
            shell=True,
            cwd=str(work_dir),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return proc.returncode, combined.strip()
    except subprocess.TimeoutExpired:
        return 124, f"테스트 명령 타임아웃 ({timeout}초 초과): {test_cmd}"


def run_coding_loop(
    client: AdotClient,
    task: str,
    work_dir: Path,
    test_cmd: Optional[str] = None,
    context_files: Optional[List[Path]] = None,
    project_context: Optional[str] = None,
    max_turns: int = 4,
    auto_approve: bool = False,
    plan_first: bool = False,
    agent_id: str = DEFAULT_AGENT_ID,
    use_color: bool = False,
    on_status: Optional[Callable[[str], None]] = None,
    on_confirm: Optional[Callable[[List[FileEdit]], str]] = None,
) -> CodeRunResult:
    """Execute the multi-turn generate -> apply -> verify -> self-heal coding loop."""
    work_dir = work_dir.resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    def _say(msg: str) -> None:
        if on_status:
            on_status(msg)

    conv_id: Optional[str] = None
    all_written: List[str] = []
    last_test_out = ""
    test_passed: Optional[bool] = None
    last_resp_text = ""
    always_apply = auto_approve

    # Optional planning phase for complex multi-file architectures
    if plan_first:
        _say("설계 단계: 파일 구조와 핵심 인터페이스를 먼저 계획 중...")
        plan_prompt = (
            "아래 요구사항을 구현하기 전에, 생성할 파일 목록과 각 파일의 핵심 클래스/함수 시그니처만 "
            "간결하게 10줄 이내로 설계해줘 (코드는 아직 쓰지 마):\n\n" + task
        )
        plan_res = client.chat(text=plan_prompt, agent_id=agent_id)
        conv_id = plan_res.conversation_id
        _say(f"설계 완료:\n{plan_res.text.strip()}\n")

    current_prompt = build_coding_prompt(
        task=task,
        work_dir=work_dir,
        context_files=context_files,
        project_context=project_context,
        test_cmd=test_cmd,
    )

    for turn in range(1, max_turns + 1):
        _say(f"[Turn {turn}/{max_turns}] 코드 생성 중...")
        res = client.chat(
            text=current_prompt,
            conversation_id=conv_id,
            agent_id=agent_id,
        )
        conv_id = res.conversation_id
        last_resp_text = res.text

        edits = parse_file_edits(res.text, work_dir)
        valid_edits = [e for e in edits if not e.error]
        failed_edits = [e for e in edits if e.error]

        if not valid_edits:
            if turn < max_turns:
                err_hint = "; ".join(e.error or "" for e in failed_edits) or "### FILE: 블록이 발견되지 않음"
                _say(f"파일 블록 파싱 실패 ({err_hint}) — 형식 재요청 중...")
                current_prompt = (
                    f"응답에서 적용 가능한 파일 블록을 찾지 못했습니다 ({err_hint}).\n"
                    "반드시 `### FILE: 파일명` 바로 다음 줄에 코드 블록(```)으로 전체 코드를 출력해 주세요."
                )
                continue
            break

        for ed in valid_edits:
            _say(render_diff(ed, use_color=use_color))

        apply_now = always_apply
        if not apply_now and on_confirm is not None:
            decision = on_confirm(valid_edits)
            if decision == "a":
                always_apply = True
                apply_now = True
            elif decision == "y":
                apply_now = True
            else:
                _say("변경 사항 적용을 취소했습니다.")
                return CodeRunResult(
                    conversation_id=conv_id or "",
                    turns=turn,
                    written_files=all_written,
                    test_passed=test_passed,
                    last_test_output=last_test_out,
                    last_response_text=last_resp_text,
                )

        if apply_now:
            syntax_errors: List[str] = []
            applied_now: List[str] = []
            for ed in valid_edits:
                syn_err = check_python_syntax(ed.rel_path, ed.new_content)
                if syn_err:
                    syntax_errors.append(syn_err)
                    _say(f"문법 오류 감지 (덮어쓰기 차단): {ed.rel_path}")
                    continue
                target = work_dir / ed.rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(ed.new_content, encoding="utf-8")
                applied_now.append(ed.rel_path)
                if ed.rel_path not in all_written:
                    all_written.append(ed.rel_path)
            if applied_now:
                _say(f"적용 완료: {', '.join(applied_now)}")
            if syntax_errors:
                err_block = "\n\n".join(syntax_errors)
                _say(f"문법 오류 자가 수정 요청 중...\n{err_block[:400]}")
                current_prompt = (
                    "방금 출력한 파일에 Python 문법 오류(SyntaxError)가 있어 적용을 보류했습니다.\n"
                    "정상인 다른 파일은 절대 다시 출력하지 말고, **아래 오류가 난 파일만** 수정해서 "
                    "`### PATCH: 파일명` (또는 `### FILE: 파일명`)으로 출력해 주세요:\n\n"
                    f"```\n{err_block}\n```"
                )
                continue

        if not test_cmd:
            test_passed = None
            return CodeRunResult(
                conversation_id=conv_id or "",
                turns=turn,
                written_files=all_written,
                test_passed=None,
                last_response_text=last_resp_text,
            )

        _say(f"검증 실행 중: {test_cmd}")
        rc, output = run_test_command(test_cmd, work_dir)
        last_test_out = output
        if rc == 0:
            test_passed = True
            _say("검증 통과! (exit 0)")
            return CodeRunResult(
                conversation_id=conv_id or "",
                turns=turn,
                written_files=all_written,
                test_passed=True,
                last_test_output=output,
                last_response_text=last_resp_text,
            )

        test_passed = False
        tail = output[-1600:] if len(output) > 1600 else output
        failing_files, err_snippets = extract_error_context(output, work_dir)
        target_hint = (
            f"정상인 다른 파일은 절대 다시 출력하지 말고, 오류가 발생한 파일({', '.join(failing_files)})만 "
            if failing_files
            else "문제가 있는 파일만 "
        )
        _say(f"검증 실패 (exit {rc}) — 자가 수정 시도 중...\n{tail[:400]}")
        current_prompt = (
            f"검증 명령 `{test_cmd}`가 실패했습니다 (exit {rc}).\n"
            f"{target_hint}`### PATCH: 파일명` (SEARCH/REPLACE) 또는 `### FILE: 파일명`으로 수정해 주세요.\n\n"
            + (f"{err_snippets}\n\n" if err_snippets else "")
            + f"[에러 로그]\n```\n{tail}\n```"
        )

    return CodeRunResult(
        conversation_id=conv_id or "",
        turns=max_turns,
        written_files=all_written,
        test_passed=test_passed,
        last_test_output=last_test_out,
        last_response_text=last_resp_text,
    )
