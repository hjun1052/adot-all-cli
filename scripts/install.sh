#!/usr/bin/env bash
set -euo pipefail

REPO="${ADOT_GITHUB_REPO:-hjun1052/adot-all-cli}"
BRANCH="${ADOT_BRANCH:-main}"
INSTALL_DIR="${ADOT_INSTALL_DIR:-$HOME/.local/share/adot-cli}"
BIN_DIR="${ADOT_BIN_DIR:-$HOME/.local/bin}"

info() { printf '\033[1;36m[adot-cli]\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m[adot-cli]\033[0m %s\n' "$*" >&2; }

if ! command -v python3 >/dev/null 2>&1; then
  err "python3 (3.9+)가 필요합니다."
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  err "git이 필요합니다."
  exit 1
fi

mkdir -p "$(dirname "$INSTALL_DIR")" "$BIN_DIR"

if [ -d "$INSTALL_DIR/.git" ]; then
  info "기존 설치본 업데이트 중 ($INSTALL_DIR)..."
  git -C "$INSTALL_DIR" fetch origin "$BRANCH"
  git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
else
  info "GitHub 저장소($REPO) 클론 중..."
  if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
    gh repo clone "$REPO" "$INSTALL_DIR" -- --branch "$BRANCH"
  elif [ -n "${GH_TOKEN:-${GITHUB_TOKEN:-}}" ]; then
    TOKEN="${GH_TOKEN:-$GITHUB_TOKEN}"
    git clone --branch "$BRANCH" "https://x-access-token:${TOKEN}@github.com/${REPO}.git" "$INSTALL_DIR"
    # Store clean remote URL without embedded token
    git -C "$INSTALL_DIR" remote set-url origin "https://github.com/${REPO}.git"
  else
    git clone --branch "$BRANCH" "https://github.com/${REPO}.git" "$INSTALL_DIR"
  fi
fi

chmod +x "$INSTALL_DIR/bin/adot"
ln -sf "$INSTALL_DIR/bin/adot" "$BIN_DIR/adot"

info "설치 완료: $BIN_DIR/adot -> $INSTALL_DIR/bin/adot"
if ! printf '%s' ":$PATH:" | grep -q ":$BIN_DIR:"; then
  info "PATH에 $BIN_DIR 이 없습니다. 아래 줄을 ~/.zshrc 또는 ~/.bashrc에 추가하세요:"
  printf '  export PATH="%s:$PATH"\n' "$BIN_DIR"
fi

"$BIN_DIR/adot" --version
info "업데이트는 언제든 'adot update'로 실행할 수 있습니다."
