"""GitHub-based update checker and self-updater for adot-cli."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .client import AdotClient, USER_AGENT

DEFAULT_GITHUB_REPO = "hjun1052/adot-all-cli"
DEFAULT_BRANCH = "main"
UPDATE_CHECK_INTERVAL_SECONDS = 1800  # 30 minutes


@dataclass
class UpdateCheckResult:
    update_available: bool
    local_sha: Optional[str]
    remote_sha: Optional[str]
    behind_count: int = 0
    latest_message: str = ""
    repo: str = DEFAULT_GITHUB_REPO
    branch: str = DEFAULT_BRANCH
    is_git_repo: bool = False
    error: Optional[str] = None


def get_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _run_git(args: List[str], cwd: Path, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _get_github_token() -> Optional[str]:
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        val = os.environ.get(key)
        if val and val.strip():
            return val.strip()
    gh_bin = shutil.which("gh") or ("/opt/homebrew/bin/gh" if Path("/opt/homebrew/bin/gh").exists() else None)
    if gh_bin:
        try:
            proc = subprocess.run(
                [gh_bin, "auth", "token"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:
            pass
    return None


def _detect_git_repo_slug(repo_root: Path) -> str:
    env_repo = os.environ.get("ADOT_GITHUB_REPO")
    if env_repo and env_repo.strip():
        return env_repo.strip()
    if (repo_root / ".git").exists():
        res = _run_git(["remote", "get-url", "origin"], cwd=repo_root)
        if res.returncode == 0:
            url = res.stdout.strip()
            # Match github.com[:/]owner/repo(.git)?
            for marker in ("github.com/", "github.com:"):
                if marker in url:
                    slug = url.split(marker, 1)[1].strip()
                    if slug.endswith(".git"):
                        slug = slug[:-4]
                    if "/" in slug:
                        return slug
    return DEFAULT_GITHUB_REPO


def _fetch_remote_head_via_api(repo: str, branch: str, timeout: int = 8) -> Tuple[Optional[str], str]:
    url = f"https://api.github.com/repos/{repo}/commits/{branch}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    token = _get_github_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    sha = str(data.get("sha") or "") or None
    msg = str(((data.get("commit") or {}).get("message")) or "").splitlines()[0] if isinstance(data, dict) else ""
    return sha, msg


def check_for_updates(
    repo_root: Optional[Path] = None,
    repo: Optional[str] = None,
    branch: str = DEFAULT_BRANCH,
    timeout: int = 15,
) -> UpdateCheckResult:
    root = repo_root or get_repo_root()
    slug = repo or _detect_git_repo_slug(root)
    is_git = (root / ".git").exists() and shutil.which("git") is not None

    local_sha: Optional[str] = None
    if is_git:
        r_head = _run_git(["rev-parse", "HEAD"], cwd=root, timeout=timeout)
        if r_head.returncode == 0:
            local_sha = r_head.stdout.strip()

        # Check if origin remote exists; if so, fetch via git
        r_remote = _run_git(["remote", "get-url", "origin"], cwd=root, timeout=timeout)
        if r_remote.returncode == 0:
            r_fetch = _run_git(["fetch", "--quiet", "origin", branch], cwd=root, timeout=timeout)
            if r_fetch.returncode == 0:
                r_rhead = _run_git(["rev-parse", f"origin/{branch}"], cwd=root, timeout=timeout)
                remote_sha = r_rhead.stdout.strip() if r_rhead.returncode == 0 else None
                behind = 0
                if local_sha and remote_sha and local_sha != remote_sha:
                    r_cnt = _run_git(
                        ["rev-list", "--count", f"HEAD..origin/{branch}"], cwd=root, timeout=timeout
                    )
                    if r_cnt.returncode == 0 and r_cnt.stdout.strip().isdigit():
                        behind = int(r_cnt.stdout.strip())
                r_msg = _run_git(["log", "-1", "--pretty=%s", f"origin/{branch}"], cwd=root, timeout=timeout)
                latest_msg = r_msg.stdout.strip() if r_msg.returncode == 0 else ""
                return UpdateCheckResult(
                    update_available=bool(local_sha and remote_sha and local_sha != remote_sha and behind > 0),
                    local_sha=local_sha,
                    remote_sha=remote_sha,
                    behind_count=behind,
                    latest_message=latest_msg,
                    repo=slug,
                    branch=branch,
                    is_git_repo=True,
                )

    # Fallback: GitHub REST API check
    try:
        remote_sha, latest_msg = _fetch_remote_head_via_api(slug, branch, timeout=min(timeout, 8))
    except urllib.error.HTTPError as exc:
        return UpdateCheckResult(
            update_available=False,
            local_sha=local_sha,
            remote_sha=None,
            repo=slug,
            branch=branch,
            is_git_repo=is_git,
            error=f"GitHub API 조회 실패 (HTTP {exc.code}) — private 레포는 `gh auth login` 또는 GH_TOKEN이 필요합니다.",
        )
    except Exception as exc:
        return UpdateCheckResult(
            update_available=False,
            local_sha=local_sha,
            remote_sha=None,
            repo=slug,
            branch=branch,
            is_git_repo=is_git,
            error=f"업데이트 확인 실패: {exc}",
        )

    return UpdateCheckResult(
        update_available=bool(local_sha and remote_sha and local_sha != remote_sha),
        local_sha=local_sha,
        remote_sha=remote_sha,
        behind_count=1 if (local_sha and remote_sha and local_sha != remote_sha) else 0,
        latest_message=latest_msg,
        repo=slug,
        branch=branch,
        is_git_repo=is_git,
    )


def perform_update(
    repo_root: Optional[Path] = None,
    branch: str = DEFAULT_BRANCH,
    force: bool = False,
) -> Dict[str, Any]:
    """Pull latest commits from origin/<branch> and report summary."""
    root = repo_root or get_repo_root()
    if not (root / ".git").exists():
        raise RuntimeError(
            f"Git 설치본이 아닙니다 ({root}). `pip install --upgrade git+https://github.com/{DEFAULT_GITHUB_REPO}.git` 또는 설치 스크립트를 사용해 주세요."
        )
    if not shutil.which("git"):
        raise RuntimeError("`git` 명령을 찾을 수 없습니다.")

    r_remote = _run_git(["remote", "get-url", "origin"], cwd=root)
    if r_remote.returncode != 0:
        raise RuntimeError(
            f"Git 원격 저장소(origin)가 설정되어 있지 않습니다. 먼저 `git remote add origin https://github.com/{DEFAULT_GITHUB_REPO}.git`을 설정해 주세요."
        )

    if not force:
        r_dirty = _run_git(["status", "--porcelain"], cwd=root)
        if r_dirty.stdout.strip():
            raise RuntimeError(
                "로컬에 커밋되지 않은 변경 사항이 있습니다. 커밋/스태시 후 다시 시도하거나 `--force`를 사용하세요."
            )

    old_sha = _run_git(["rev-parse", "--short", "HEAD"], cwd=root).stdout.strip()
    r_fetch = _run_git(["fetch", "origin", branch], cwd=root, timeout=30)
    if r_fetch.returncode != 0:
        raise RuntimeError(f"git fetch 실패: {r_fetch.stderr.strip()}")

    if force:
        r_pull = _run_git(["reset", "--hard", f"origin/{branch}"], cwd=root, timeout=30)
    else:
        r_pull = _run_git(["pull", "--ff-only", "origin", branch], cwd=root, timeout=30)

    if r_pull.returncode != 0:
        raise RuntimeError(f"업데이트 적용 실패: {r_pull.stderr.strip() or r_pull.stdout.strip()}")

    new_sha = _run_git(["rev-parse", "--short", "HEAD"], cwd=root).stdout.strip()
    changed = old_sha != new_sha
    commits: List[str] = []
    if changed:
        r_log = _run_git(["log", "--oneline", f"{old_sha}..{new_sha}"], cwd=root)
        if r_log.returncode == 0:
            commits = [line.strip() for line in r_log.stdout.splitlines() if line.strip()]

    return {
        "updated": changed,
        "old_sha": old_sha,
        "new_sha": new_sha,
        "commits": commits,
        "repo_root": str(root),
    }


def maybe_check_update_notice(client: AdotClient) -> Optional[str]:
    """Rate-limited (default 30m) update check for interactive sessions; returns a one-line notice or None."""
    if os.environ.get("ADOT_NO_UPDATE_CHECK") == "1":
        return None
    interval = UPDATE_CHECK_INTERVAL_SECONDS
    env_interval = os.environ.get("ADOT_UPDATE_CHECK_INTERVAL")
    if env_interval and env_interval.isdigit():
        interval = int(env_interval)
    state = client.load_state()
    now = int(time.time())
    last_check = int(state.get("last_update_check_at") or 0)
    if interval > 0 and (now - last_check) < interval:
        return None

    state["last_update_check_at"] = now
    try:
        client.save_state(state)
    except Exception:
        pass

    res = check_for_updates(timeout=4)
    if res.update_available:
        if os.environ.get("ADOT_AUTO_UPDATE") == "1":
            try:
                upd = perform_update()
                if upd.get("updated"):
                    return f"자동 업데이트 완료 ({upd['old_sha']} -> {upd['new_sha']})."
            except Exception:
                pass
        short_remote = (res.remote_sha or "")[:7]
        return f"새 업데이트가 있습니다 ({short_remote}: {res.latest_message}). `adot update`로 업데이트하세요."
    return None
