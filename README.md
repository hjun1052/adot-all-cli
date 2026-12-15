<p align="center">
  <img src="./assets/banner.svg" alt="A.ll to CLI" width="540" />
</p>

# adot-all-cli

[![CI](https://github.com/hjun1052/adot-all-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/hjun1052/adot-all-cli/actions/workflows/ci.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Dependencies: Zero](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-2ea44f)](./pyproject.toml)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux%20%7C%20Windows-lightgrey)](#설치)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

**API 키·결제·로그인 없이** 터미널·스크립트·AI 에이전트(MCP)에 바로 붙이는 **무료 한국어 AI 브리지**입니다.
외부 패키지 **0개(Python 3.9+ 표준 라이브러리)** 로 SKT **에이닷올 (`all.adot.ai`)** 을 **CLI · 로컬 OpenAI 호환 서버 · MCP 서버**로 연결합니다.

> ⚠️ **비공식·개인 학습 목적 프로젝트**: SK텔레콤(SKT) 및 에이닷올(A.ll)과 무관합니다. 사용 전 [면책 조항 (Disclaimer)](#면책-조항-disclaimer)을 확인해 주세요.

> **3사 통합 버전이 필요하신가요?** SKT 에이닷올 · 다음 이음큐브 · 카카오 톡톡박사를 하나의 OpenRouter급 API + 웹 대시보드로 묶은 **[ModooRouter (모두라우터)](https://github.com/hjun1052/modu-ai-cli)**도 함께 사용해 보세요!
>
> <a href="https://github.com/hjun1052/modu-ai-cli"><img src="https://raw.githubusercontent.com/hjun1052/modu-ai-cli/main/assets/banner.svg" alt="ModooRouter (모두라우터) — 한국 무료 AI 통합 API & CLI" width="680" /></a>

### 어디에 쓰나요?

1. **API 키 없이 스크립트·봇·토이 프로젝트에 OpenAI SDK 붙일 때** (`adot serve` → `http://127.0.0.1:8787/v1`)
2. **Claude Desktop / Cursor / Codex에 한국어 실시간 검색 & 에이닷올 노트(회의록) 툴을 붙일 때** (`adot mcp install`)
3. **터미널 작업 중 브라우저 없이 빠르게 질문·요약·명령어 생성할 때** (`adot`, `git diff | adot -p commit`, `adot cmd`)

```bash
# 1) 로그인 없이 5초 만에 터미널에서 실시간 한국어 검색·질문
$ adot "오늘 서울 날씨 어때?"
⋯ 날씨를 찾아보고 있어요
오늘 서울은 맑고 기온은 6.8도예요. 🌤

# 2) 파이프 · 프리셋 · 셸 명령어 생성
$ git diff | adot -p commit
$ adot cmd "최근 7일간 바뀐 10MB 이상 파일 찾아줘"

# 3) 로컬 OpenAI 호환 서버 + 내장 웹 대시보드 (/ui)
$ adot serve --port 8787

# 4) Claude Desktop / Cursor / Codex에 MCP 원클릭 등록
$ adot mcp install
```

---

## 핵심 특징

- **Zero Dependencies**: `pip` 외부 라이브러리 없이 Python 3.9+ 표준 라이브러리만으로 즉시 실행 (macOS · Linux · Windows CI 전체 검증)
- **무로그인 즉시 시작**: 공식 익명 세션 자동 발급·유지 (필요 시 `Copy as cURL` 한 줄로 개인 계정 연동)
- **Drop-in OpenAI 호환 게이트웨이 + 하네스 번역 레이어**: `/v1/chat/completions`, `/v1/responses`, RFC 9112 청크 SSE 스트리밍, `stream_options.include_usage`, **Tool Calling (`read`/`write`/`edit`/`bash` 코드블록·diff 자동 합성 + 거절 우회 리프레이밍 + 무음 복구 재시도)**, **JSON Mode**, **자동 멀티턴 세션 이어가기**, 내장 `/ui` 대시보드
- **내장 MCP 서버 (`adot mcp`)**: 다른 AI 에이전트에서 에이닷올 실시간 한국어 웹검색과 노트를 표준 MCP 툴로 바로 호출 (`adot mcp install` 원클릭 등록)
- **실전 안정성 & 터미널 UX**: 24-bit TrueColor 유니코드 하프블록 `A.ll` REPL 배너, SSE `Last-Event-ID` 자동 재연결, 지수 백오프 재시도, 연결 끊김 시 상위 스트림 자동 취소(`/cancel`), 원자적 쿠키/상태 저장

---

## 설치

### 원라인 설치 (권장)

**macOS / Linux:**
```bash
curl -fsSL https://raw.githubusercontent.com/hjun1052/adot-all-cli/main/scripts/install.sh | bash
```

**Windows (PowerShell):**
```powershell
irm https://raw.githubusercontent.com/hjun1052/adot-all-cli/main/scripts/install.ps1 | iex
```

### Python 패키지 설치 (`pip` / `pipx` / `uv`)

```bash
git clone https://github.com/hjun1052/adot-all-cli.git
cd adot-all-cli
pip install -e .
# 또는: pipx install . / uv tool install .
```

설치 없이 바로 실행: macOS/Linux `./bin/adot` · Windows `.\bin\adot.cmd` · 공통 `python -m adot_cli`

---

## 다른 AI 도구와 바로 연동하기 (복붙 가이드)

먼저 로컬 게이트웨이를 띄웁니다 (`adot service install`을 쓰면 백그라운드 상시 실행):
```bash
adot serve --port 8787
```

### 1. Claude Desktop / Cursor / Claude Code / Codex / Antigravity (MCP 자동 등록)

한 줄로 설치된 AI 앱을 자동 감지해 `adot-all` MCP 서버를 등록할 수 있습니다 (기존 MCP 설정은 그대로 보존됩니다):

```bash
adot mcp install                    # 설치된 MCP 클라이언트 자동 감지 & 일괄 등록
adot mcp install cursor codex       # 특정 클라이언트만 선택 등록
adot mcp status                     # 클라이언트별 등록 상태 확인
adot mcp uninstall                  # 등록 해제
```

등록 시 `adot_chat`, `adot_list_conversations`, `adot_get_history`, `adot_note_list`, `adot_note_search`, `adot_note_show`, `adot_memory_list`, `adot_task_board`, `adot_call_history` 9개 툴이 활성화됩니다. (수동 설정이 필요하면 아래 JSON 사용):

```json
{
  "mcpServers": {
    "adot-all": {
      "command": "adot",
      "args": ["mcp"]
    }
  }
}
```

### 2. Open WebUI

```bash
# Open WebUI 환경변수 또는 Admin Settings -> Connections -> OpenAI API
OPENAI_API_BASE_URL=http://127.0.0.1:8787/v1
OPENAI_API_KEY=not-needed
```
모델 목록에서 `adot-all`을 선택하면 멀티턴 세션이 자동 유지됩니다.

### 3. Continue / Cline / Cursor (OpenAI Compatible)

- **Provider**: `OpenAI Compatible`
- **Base URL**: `http://127.0.0.1:8787/v1`
- **Model**: `adot-all`
- **API Key**: 임의 문자열 (또는 `adot serve --api-key`로 설정한 값)

### 4. Python `openai` SDK

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="not-needed")

# Chat Completions (스트리밍 / Tool Calling / JSON Mode 지원)
resp = client.chat.completions.create(
    model="adot-all",
    messages=[{"role": "user", "content": "오늘 서울 날씨 한 줄로 알려줘"}],
)
print(resp.choices[0].message.content)

# Responses API (/v1/responses + previous_response_id 지원)
r = client.responses.create(model="adot-all", input="3+4는?")
print(r.output_text)
```

---

## CLI 사용법

### 기본 대화 · 프리셋 · `@파일` 멘션

```bash
adot                                        # 대화형 REPL 시작
adot "오늘 서울 날씨 어때?"                   # 단발성 질문 (실시간 스트리밍)
adot -c "그럼 내일은 어때?"                   # 직전 대화 이어서 질문
adot --conv <conversation_id> "이어서 질문"   # 특정 대화 ID 지정
adot -s "영어로 한 문장만 답해줘" "안녕하세요" # 시스템 지침 지정
adot -p review @adot_cli/*.py               # 프리셋 + @파일/글롭 내용 자동 첨부
git diff | adot -p commit                   # stdin 파이프 + 커밋 메시지 프리셋
adot cmd "포트 8787 쓰는 프로세스 찾아줘"      # OS/셸 맞춤 명령어 생성 & 확인 후 실행/복사
adot --raw "마크다운 원문 출력"               # 터미널 ANSI 마크다운 렌더링 비활성화
adot --json "2 + 3은?"                      # JSON 출력 (스크립트 연동)
```

> **프로젝트 컨텍스트 자동 주입**: 현재 폴더(또는 상위 Git 루트)에 `.adot.md` 또는 `ADOT.md`가 있으면 자동으로 프로젝트 지침으로 주입됩니다 (`--no-context`로 비활성화).

### 프롬프트 프리셋 관리 (`adot preset`)

내장 프리셋: `sum` (요약), `ko` (한글 번역), `en` (영문 번역), `commit` (커밋 메시지), `review` (코드 리뷰), `explain` (설명)

```bash
adot preset list
adot preset add sql "PostgreSQL 전문가로서 쿼리를 최적화해줘."
adot preset remove sql
```

### REPL 슬래시 명령어

| 명령어 | 설명 |
| --- | --- |
| `/new` | 새 대화 시작 |
| `/attach <파일> [질문]` | 파일·이미지 첨부 후 질문 (로그인 필요) |
| `/copy` | 직전 답변을 OS 클립보드에 복사 (`pbcopy` / `wl-copy` / `xclip` / PowerShell) |
| `/save <파일.md>` | 현재 대화 전체를 마크다운 파일로 저장 |
| `/download <ID\|URL> [경로]` | 드라이브 파일·생성 이미지 다운로드 |
| `/history` / `/list` / `/use <번호\|ID>` | 대화 기록 조회·목록·전환 |
| `/rename <제목>` / `/delete [ID]` | 대화 제목 변경·삭제 |
| `/status` / `/help` / `/exit` | 세션 상태·도움말·종료 |

### 대화 관리 · 파일 첨부 · 에이닷올 노트

```bash
# 대화 관리 및 내보내기 (Markdown / HTML / JSON)
adot list
adot history [conversation_id]
adot export [conversation_id] -o chat.html
adot rename <conv_id> "새 제목"
adot delete <conv_id>

# (실험적) 소규모 스크립트/유틸 자가수정 코딩 루프
adot code --test "python3 -m unittest -v" "todo.py 만들어줘"
adot code -i  # 대화형 반복 코딩 세션 (code> )

# 파일/이미지 첨부 (jpg, jpeg, png, pdf, doc, docx, hwp, hwpx — 로그인 필요)
adot -f report.pdf "핵심 내용 3줄로 요약해줘"
adot --save-images ./images "귀여운 고양이 일러스트 그려줘"
adot download <drive_file_id> -o ./output.png

# 에이닷올 노트 조회·검색·음성 업로드 (로그인 필요, --json 지원)
adot note list [--page 0 --size 10]
adot note show <note_id>
adot note transcript <note_id>
adot note search "회의"
adot note upload meeting.m4a --title "주간 회의"   # 오디오 업로드 -> AI 요약 노트 생성
adot note status <note_id>                        # 변환/요약 처리 상태 확인
adot note download-audio <note_id> -o out.m4a     # 원본 오디오 다운로드
adot note folders
adot note quota

# 장기기억(메모리) · 태스크 보드 · 대리 통화 내역 · 프로필 (로그인 필요)
adot memory list                                  # 저장된 장기기억 목록
adot memory on | off | status                     # 에피소딕 메모리 토글/상태
adot memory delete <memory_id>                    # 특정 메모리 삭제 (clear: 전체 삭제)
adot task list                                    # 맡긴 일(태스크 보드) 조회
adot task show <goal_id>                          # 특정 목표 상세 조회
adot call list                                    # AI 대리 통화 내역 목록
adot call show <conversation_id>                  # 대리 통화 상세 및 대화 내역
adot profile [--mark-read]                        # 프로필·설정·미읽음 알림 조회/읽음 처리
```

---

## 인증 및 세션 관리 (`adot auth`)

| 기능 | 익명 세션 (기본) | 로그인 세션 |
| --- | :---: | :---: |
| 텍스트 채팅 / 스트리밍 / 실시간 웹 검색 | O | O |
| OpenAI 호환 서버 (`adot serve`) / MCP (`adot mcp`) | O | O |
| 파일·이미지 첨부 (`-f`, OpenAI 파일 파트) | X | O |
| 에이닷올 노트 조회·음성 업로드 (`adot note`) | X | O |
| 장기기억·태스크·대리통화·프로필 (`memory`, `task`, `call`, `profile`) | X | O |
| 서버 대화 목록 동기화 | X | O |

로그인 계정 연동 (macOS · Linux · Windows CMD `Copy as cURL` 모두 지원):
```bash
adot auth login                    # 브라우저에서 로그인 페이지 열기
# 개발자 도구(Network 탭) -> /api/me 우클릭 -> Copy as cURL 복사 후:
adot auth import-curl --clipboard  # 클립보드에서 쿠키 자동 추출·등록
adot auth status                   # 현재 세션 상태 확인
adot auth logout                   # 쿠키 초기화
```

---

## OpenAI 호환 서버 (`adot serve`) · 백그라운드 상시 실행 (`adot service`)

### 지원 엔드포인트
- `GET /ui` — 내장 로컬 웹 대시보드 (세션 상태, 실시간 요청 로그, 테스트 채팅)
- `GET /health` (`HEAD /health`) — 헬스체크
- `GET /v1/models` — 모델 목록 (`adot-all`, `b2c_core_agent`, `b2c_call_agent`, `b2c_front_call_agent`, `b2c_front_sms_agent`)
- `POST /v1/chat/completions` — 일반/스트리밍, `stream_options.include_usage`, **Tool Calling (`tools` / `tool_choice`)**, **JSON Mode (`response_format`)**, 파일/이미지 첨부(`image_url`, `file`, `attachments`), 자동 멀티턴 세션 이어가기
- `POST /v1/responses` — OpenAI Responses API (일반/스트리밍, `previous_response_id`)

### 백그라운드 상시 실행 (`adot service`)
- **macOS**: `launchd` (`~/Library/LaunchAgents/com.adot-cli.serve.plist`)
- **Linux**: `systemd --user` (`~/.config/systemd/user/adot-serve.service`)
- **Windows**: 작업 스케줄러 (`AdotCLIServe`)

```bash
adot service install --port 8787   # 서비스 등록 및 즉시 시작 (부팅 시 자동 실행)
adot service status                # 실행 상태 및 PID 확인
adot service logs                  # 서버 로그 확인
adot service stop / start          # 중지 / 재시작
adot service uninstall             # 서비스 제거
```

### 자동 업데이트 (`adot update`)
```bash
adot update --check   # 최신 커밋 확인
adot update           # git pull --ff-only 적용 (실행 중인 백그라운드 서비스 자동 재시작)
adot update --force   # 원격 main으로 강제 동기화
```

---

## 환경변수 및 저장 경로

| 환경변수 | 설명 |
| --- | --- |
| `ADOT_CONFIG_DIR` | 쿠키·상태·프리셋·로그 저장 경로 직접 지정 |
| `ADOT_API_KEY` | `adot serve` Bearer 인증 키 |
| `ADOT_GITHUB_REPO` | 설치/업데이트 대상 GitHub 저장소 (기본: `hjun1052/adot-all-cli`) |
| `ADOT_BRANCH` | 설치/업데이트 대상 브랜치 (기본: `main`) |
| `ADOT_AUTO_UPDATE=1` | REPL 실행 시 새 버전 감지하면 자동 업데이트 적용 |
| `ADOT_UPDATE_CHECK_INTERVAL` | 자동 업데이트 확인 주기(초, 기본: `1800` = 30분, `0`이면 매번 확인) |
| `ADOT_NO_UPDATE_CHECK=1` | 자동 업데이트 알림 비활성화 |
| `NO_COLOR=1` | 터미널 ANSI 컬러 출력 비활성화 |

기본 설정 경로 (원자적 저장, POSIX `0600` 권한):
- **macOS**: `~/.config/adot-cli` · **Linux**: `$XDG_CONFIG_HOME/adot-cli` · **Windows**: `%APPDATA%\adot-cli`

### 테스트 실행

```bash
python3 -m unittest discover -s tests -v
```

---

## 면책 조항 (Disclaimer)

본 소프트웨어를 다운로드, 설치 또는 실행하는 경우 아래 내용에 모두 동의하는 것으로 간주합니다.

1. **비공식·개인 학습 목적**
   - 본 프로젝트는 개인적인 프로그래밍 및 프로토콜(HTTP/SSE, OpenAI 호환 API, MCP) 학습을 목적으로 작성된 비공식 오픈소스 프로젝트입니다.
   - SK텔레콤 주식회사(SK Telecom Co., Ltd.), 에이닷(A.), 에이닷올(A.ll) 및 관련 계열사와 어떠한 제휴, 승인, 보증, 후원 관계도 없습니다.
   - 문서 및 코드에 언급된 모든 서비스명·상표·로고에 대한 권리는 각 권리자에게 귀속됩니다.
2. **이용약관 및 관련 법령 준수**
   - 사용자는 본 도구를 사용하기 전에 대상 서비스의 이용약관, 운영정책 및 관련 법령을 스스로 확인하고 준수해야 합니다.
   - 상업적 이용·재배포·재판매, 대량 자동화 호출, 크롤링, 어뷰징, 서비스 부하 유발, 타인의 계정 또는 인증 정보 무단 사용 등 대상 서비스의 정책이나 법령에 위배되는 행위를 엄격히 금합니다.
3. **무보증 (AS-IS) 및 책임의 제한**
   - 본 소프트웨어는 어떠한 명시적·묵시적 보증(상품성, 특정 목적 적합성, 비침해성, 지속적 가용성 포함) 없이 **"있는 그대로(AS-IS)"** 제공됩니다.
   - 본 도구의 사용 또는 사용 불가로 인해 발생하는 모든 직·간접적 손해(계정 제한·정지, 레이트 리밋, 접근 차단, 데이터 손실, 오작동, 법적 분쟁 등)에 대한 책임은 전적으로 사용자 본인에게 있으며, 제작자 및 기여자는 일체의 법적·재정적 책임을 지지 않습니다.
4. **인증 정보 및 개인정보 관리**
   - 사용자가 직접 등록하는 세션 쿠키(`SESSION`, `DEVICE_SERIAL_NUMBER`) 및 로컬 상태 파일은 사용자 본인의 기기에만 저장되며, 제작자나 제3자 서버로 수집·전송되지 않습니다.
   - 인증 정보의 보관, 권한 관리, 유출 방지에 대한 모든 책임은 사용자 본인에게 있습니다.
5. **서비스 변경에 따른 중단 및 권리자 요청 대응**
   - 본 도구는 공식 공개 API가 아닌 웹 클라이언트의 동작을 학습 목적으로 연동한 것이므로, 대상 서비스의 정책·인증·API 변경 시 사전 예고 없이 일부 또는 전체 기능이 중단될 수 있습니다.
   - 권리자(SK텔레콤 등)로부터 정당한 중단·삭제 요청이 접수될 경우, 본 저장소는 즉시 비공개 전환 또는 영구 삭제됩니다.
6. **기능적 제약**
   - 웹 전용 인터랙티브 카드(KTX 예매, 전화 대신 걸기, 공공 증명서 발급 등)는 텍스트 요약 및 선택지 표시까지만 지원합니다.

### English Disclaimer

> This project is an **unofficial, independent software created strictly for personal educational purposes** (learning HTTP/SSE streaming, cross-platform CLI design, OpenAI-compatible proxy architecture, and MCP). It is **not affiliated with, endorsed by, or sponsored by SK Telecom Co., Ltd. or A.ll (all.adot.ai)**. All trademarks belong to their respective owners.
>
> This software is provided **"AS IS"**, without warranty of any kind. Users are solely responsible for complying with the target service's Terms of Service and applicable laws. The author assumes **no liability** for any account restrictions, rate limiting, data loss, or damages arising from the use of this tool. Do not use this tool for commercial purposes, abuse, or high-volume automation. Upon a valid request from the rights holder, this repository will be promptly made private or removed.

## 라이선스

[MIT License](./LICENSE) © 2026 hjun1052
