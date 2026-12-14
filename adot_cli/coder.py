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

_PATCH_MARKER_RE = re.compile(r"^(?:<<<<<<<\s*SEARCH|=======|>>>>>>>\s*REPLACE)\s*$", re.MULTILINE)
_PLAN_FILE_RE = re.compile(r"^\s*[-*]\s+`?([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)`?", re.MULTILINE)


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
        if err is None and _PATCH_MARKER_RE.search(updated) and not _PATCH_MARKER_RE.search(old):
            err = f"PATCH 마커(<<<<<<< / ======= / >>>>>>>)가 코드 본문에 섞임 ({norm_rel})"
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


def deduplicate_test_output(output: str, max_chars: int = 1800) -> str:
    """Compress repetitive unittest/pytest failure blocks by unique error signature."""
    if "======================================================================" not in output:
        return output[-max_chars:] if len(output) > max_chars else output

    parts = output.split("======================================================================")
    summary_head = parts[0].strip()
    unique_blocks: Dict[str, Tuple[int, str]] = {}
    order: List[str] = []

    for blk in parts[1:]:
        cleaned = blk.strip()
        if not cleaned:
            continue
        lines = [l for l in cleaned.splitlines() if l.strip()]
        # Signature: last non-divider error line (e.g. "SyntaxError: ..." or "AssertionError: ...")
        sig = next(
            (l.strip() for l in reversed(lines) if not l.startswith("---") and not l.startswith("Ran ") and not l.startswith("FAILED")),
            lines[-1] if lines else cleaned[:80],
        )
        if sig in unique_blocks:
            cnt, existing = unique_blocks[sig]
            unique_blocks[sig] = (cnt + 1, existing)
        else:
            unique_blocks[sig] = (1, cleaned)
            order.append(sig)

    out_parts: List[str] = []
    if summary_head:
        head_lines = summary_head.splitlines()
        out_parts.append("\n".join(head_lines[-20:]))

    for sig in order:
        cnt, blk = unique_blocks[sig]
        tag = f" [동일 에러 {cnt}건 중 대표 1건]" if cnt > 1 else ""
        out_parts.append(f"--- ERROR{tag} ---\n{blk}")

    combined = "\n\n".join(out_parts)
    if len(combined) > max_chars:
        return combined[:max_chars] + "\n... (truncated)"
    return combined


def parse_test_score(output: str) -> Optional[Tuple[int, int]]:
    """Parse (passed, total) test counts from unittest or pytest output."""
    # unittest: "Ran 17 tests in 0.003s" + "FAILED (failures=2, errors=1)" or "OK"
    m_ran = re.search(r"Ran (\d+) tests? in", output)
    if m_ran:
        total = int(m_ran.group(1))
        if total == 0:
            return (0, 0)
        m_fail = re.search(r"FAILED \(([^)]+)\)", output)
        if not m_fail:
            return (total, total)
        bad = 0
        for num in re.findall(r"(?:failures|errors)=(\d+)", m_fail.group(1)):
            bad += int(num)
        return (max(0, total - bad), total)

    # pytest: "12 passed, 2 failed"
    p_m = re.search(r"(\d+) passed", output)
    f_m = re.search(r"(\d+) failed", output)
    e_m = re.search(r"(\d+) error", output)
    if p_m or f_m or e_m:
        passed = int(p_m.group(1)) if p_m else 0
        failed = int(f_m.group(1)) if f_m else 0
        errors = int(e_m.group(1)) if e_m else 0
        return (passed, passed + failed + errors)

    return None


def extract_planned_files(plan_text: str) -> List[str]:
    """Extract ordered file paths listed in a planning response."""
    files: List[str] = []
    for m in _PLAN_FILE_RE.finditer(plan_text):
        rel = m.group(1).strip().lstrip("/")
        if rel and rel not in files and ".." not in Path(rel).parts:
            files.append(rel)
    return files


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
    conversation_id: Optional[str] = None,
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

    conv_id: Optional[str] = conversation_id
    all_written: List[str] = []
    last_test_out = ""
    test_passed: Optional[bool] = None
    last_resp_text = ""
    always_apply = auto_approve
    best_passed = -1
    best_snapshot: Dict[str, str] = {}

    def _snapshot_files() -> Dict[str, str]:
        snap: Dict[str, str] = {}
        for rel in all_written:
            p = work_dir / rel
            if p.is_file():
                try:
                    snap[rel] = p.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
        return snap

    def _restore_snapshot(snap: Dict[str, str]) -> None:
        for rel, content in snap.items():
            p = work_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

    # Optional planning phase + sequential 1-file-at-a-time generation
    planned_files: List[str] = []
    if plan_first:
        _say("설계 단계: 파일 구조와 핵심 인터페이스를 먼저 계획 중...")
        plan_prompt = (
            "아래 요구사항을 구현하기 전에, 생성할 파일 목록과 각 파일의 핵심 클래스/함수 시그니처만 "
            "간결하게 설계해줘 (코드는 아직 쓰지 마).\n"
            "파일 목록은 반드시 `- 파일명` 형식으로 먼저 적어줘:\n\n" + task
        )
        plan_res = client.chat(text=plan_prompt, agent_id=agent_id)
        conv_id = plan_res.conversation_id
        _say(f"설계 완료:\n{plan_res.text.strip()}\n")
        planned_files = extract_planned_files(plan_res.text)

    # Sequential generation when >=2 planned files (dramatically reduces syntax typos on multi-file tasks)
    if len(planned_files) >= 2 and always_apply:
        _say(f"순차 생성 모드 ({len(planned_files)}개 파일): {', '.join(planned_files)}")
        for target_file in planned_files:
            _say(f"[생성] {target_file} 작성 중...")
            existing_ctx = [work_dir / rel for rel in all_written if (work_dir / rel).is_file()]
            file_prompt = build_coding_prompt(
                task=(
                    f"앞서 설계한 계획에 따라 오직 `{target_file}` 파일 1개만 완전하게 작성해줘.\n"
                    f"다른 파일은 출력하지 말고 `### FILE: {target_file}` 블록만 출력해줘.\n\n"
                    f"전체 요구사항 참고:\n{task}"
                ),
                work_dir=work_dir,
                context_files=existing_ctx or context_files,
                project_context=project_context,
                test_cmd=test_cmd,
            )
            for _retry in range(2):
                f_res = client.chat(text=file_prompt, conversation_id=conv_id, agent_id=agent_id)
                conv_id = f_res.conversation_id
                last_resp_text = f_res.text
                f_edits = [e for e in parse_file_edits(f_res.text, work_dir) if not e.error]
                if not f_edits:
                    file_prompt = f"`### FILE: {target_file}` 형식으로 전체 코드를 출력해 주세요."
                    continue
                syn_errs: List[str] = []
                for ed in f_edits:
                    se = check_python_syntax(ed.rel_path, ed.new_content)
                    if se:
                        syn_errs.append(se)
                        continue
                    dest = work_dir / ed.rel_path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(ed.new_content, encoding="utf-8")
                    if ed.rel_path not in all_written:
                        all_written.append(ed.rel_path)
                    _say(render_diff(ed, use_color=use_color))
                if not syn_errs:
                    break
                _say(f"문법 오류 감지 — {target_file} 즉시 재수정 중...")
                file_prompt = (
                    f"`{target_file}`에 문법 오류가 있어 다시 작성해 주세요 (`### FILE: {target_file}`):\n\n"
                    f"```\n{syn_errs[0]}\n```"
                )

        # Run initial test immediately after sequential generation
        if test_cmd and all_written:
            _say(f"초기 검증 실행 중: {test_cmd}")
            rc, output = run_test_command(test_cmd, work_dir)
            last_test_out = output
            score = parse_test_score(output)
            if score is not None:
                best_passed = score[0]
                best_snapshot = _snapshot_files()
                _say(f"초기 테스트 점수: {score[0]}/{score[1]}")
            if rc == 0:
                _say("초기 검증 바로 통과! (exit 0)")
                return CodeRunResult(
                    conversation_id=conv_id or "",
                    turns=1,
                    written_files=all_written,
                    test_passed=True,
                    last_test_output=output,
                    last_response_text=last_resp_text,
                )
            deduped = deduplicate_test_output(output)
            failing_files, err_snippets = extract_error_context(output, work_dir)
            target_hint = (
                f"정상인 다른 파일은 절대 다시 출력하지 말고, 오류가 발생한 파일({', '.join(failing_files)})만 "
                if failing_files
                else "문제가 있는 파일만 "
            )
            current_prompt = (
                f"검증 명령 `{test_cmd}`가 실패했습니다 (exit {rc}).\n"
                f"{target_hint}`### PATCH: 파일명` (SEARCH/REPLACE) 또는 `### FILE: 파일명`으로 수정해 주세요.\n\n"
                + (f"{err_snippets}\n\n" if err_snippets else "")
                + f"[중복 제거된 에러 로그]\n```\n{deduped}\n```"
            )
        else:
            return CodeRunResult(
                conversation_id=conv_id or "",
                turns=1,
                written_files=all_written,
                test_passed=None,
                last_response_text=last_resp_text,
            )
    else:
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
        score = parse_test_score(output)
        rollback_note = ""
        if score is not None:
            cur_passed, cur_total = score
            _say(f"테스트 점수: {cur_passed}/{cur_total} (최고 기록: {max(best_passed, cur_passed)}/{cur_total})")
            if cur_passed > best_passed:
                best_passed = cur_passed
                best_snapshot = _snapshot_files()
            elif best_snapshot and cur_passed < best_passed:
                _restore_snapshot(best_snapshot)
                _say(f"점수 퇴보 감지 ({best_passed} -> {cur_passed}) — 이전 최고 상태로 자동 롤백!")
                rollback_note = (
                    f"주의: 방금 수정으로 테스트 통과 수가 {best_passed}개에서 {cur_passed}개로 줄어 "
                    "이전 최고 상태로 롤백했습니다. 기존 통과 테스트를 깨뜨리지 않도록 수정하세요.\n"
                )

        deduped = deduplicate_test_output(output)
        failing_files, err_snippets = extract_error_context(output, work_dir)
        target_hint = (
            f"정상인 다른 파일은 절대 다시 출력하지 말고, 오류가 발생한 파일({', '.join(failing_files)})만 "
            if failing_files
            else "문제가 있는 파일만 "
        )
        _say(f"검증 실패 (exit {rc}) — 자가 수정 시도 중...\n{deduped[:400]}")
        current_prompt = (
            f"검증 명령 `{test_cmd}`가 실패했습니다 (exit {rc}).\n"
            f"{rollback_note}"
            f"{target_hint}`### PATCH: 파일명` (SEARCH/REPLACE) 또는 `### FILE: 파일명`으로 수정해 주세요.\n\n"
            + (f"{err_snippets}\n\n" if err_snippets else "")
            + f"[중복 제거된 에러 로그]\n```\n{deduped}\n```"
        )

    return CodeRunResult(
        conversation_id=conv_id or "",
        turns=max_turns,
        written_files=all_written,
        test_passed=test_passed,
        last_test_output=last_test_out,
        last_response_text=last_resp_text,
    )
