# adot-all-cli

> **⚠️ 비공식·개인 학습 목적 프로젝트 안내 (Disclaimer)**
> 본 저장소는 **개인적인 기술 학습(HTTP/SSE 스트리밍, CLI 설계, OpenAI 호환 프록시 구현)** 을 목적으로 작성된 비공식 프로젝트입니다.
> SK텔레콤(SKT) 및 에이닷올(A.ll)과 어떠한 제휴·승인·후원 관계도 없으며, 상업적·프로덕션·대량 자동화 용도로 제작되지 않았습니다.
> 사용 전 반드시 하단의 [면책 조항 (Disclaimer)](#면책-조항-disclaimer)을 숙지하시기 바라며, 권리자의 요청 시 본 저장소는 즉시 비공개 전환 또는 삭제될 수 있습니다.

SKT **에이닷올 (`https://all.adot.ai`)** 을 macOS, Linux, Windows 터미널에서 직접 사용하고, 로컬 **OpenAI 호환 API 서버**(`/v1/chat/completions`, `/v1/responses`)로도 띄울 수 있는 크로스 플랫폼 CLI 도구입니다.

- **Zero Dependencies**: 외부 패키지 없이 Python 3.9+ 표준 라이브러리만으로 동작
- **무로그인 즉시 사용**: 공식 익명 세션 자동 발급·유지 (원하면 브라우저 로그인 쿠키 연동 가능)
- **실시간 스트리밍 & 자동 복구**: SSE 스트리밍, `Last-Event-ID` 자동 재연결, 지수 백오프 재시도, `Ctrl+C`/연결 끊김 시 상위 스트림 자동 취소(`/cancel`)
- **OpenAI 호환 로컬 서버**: `openai` SDK, Open WebUI, Continue, Cursor, `curl` 등과 바로 연동

---

## 설치 (macOS / Linux / Windows)

### 1. 원라인 설치 스크립트 (권장)

**macOS / Linux:**
```bash
curl -fsSL https://raw.githubusercontent.com/hjun1052/adot-all-cli/main/scripts/install.sh | bash
```

**Windows (PowerShell):**
```powershell
irm https://raw.githubusercontent.com/hjun1052/adot-all-cli/main/scripts/install.ps1 | iex
```

### 2. Python 패키지 설치 (`pip` / `pipx` / `uv`)

```bash
git clone https://github.com/hjun1052/adot-all-cli.git
cd adot-all-cli
pip install -e .
# 또는: pipx install . / uv tool install .
```

설치 시 Windows에는 `adot.exe`, macOS/Linux에는 `adot` 명령이 자동 등록됩니다.

### 3. 설치 없이 바로 실행

- macOS / Linux: `./bin/adot` 또는 `python3 -m adot_cli`
- Windows: `.\bin\adot.cmd` 또는 `python -m adot_cli`

---

## CLI 사용법

### 기본 대화

```bash
# 대화형 REPL 시작
adot

# 단발성 질문 (실시간 스트리밍)
adot "오늘 서울 날씨 어때?"

# 시스템 지침 (-s) · 프리셋 (-p) · @파일 멘션
adot -s "영어로 한 문장만 답해줘" "안녕하세요"
adot -p review @adot_cli/server.py
git diff | adot -p commit
adot preset list / add / remove

# 직전 대화 이어서 질문 (-c / --continue)
adot -c "그럼 내일은 어때?"

# 특정 대화 ID 지정
adot --conv <conversation_id> "이어서 질문"

# 표준입력(stdin) 파이프 연동
cat notes.txt | adot "핵심만 3줄로 요약해줘"

# JSON 출력 (스크립트/자동화 연동)
adot --json "2 + 3은?"
```

### REPL 슬래시 명령어

| 명령어 | 설명 |
| --- | --- |
| `/new` | 새 대화 시작 |
| `/attach <파일> [질문]` | 파일·이미지 첨부 후 질문 (로그인 필요) |
| `/copy` | 직전 답변을 OS 클립보드에 복사 |
| `/save <파일.md>` | 현재 대화 전체를 마크다운 파일로 저장 |
| `/download <ID\|URL> [경로]` | 드라이브 파일·생성 이미지 다운로드 |
| `/history` | 현재 대화 기록 보기 |
| `/list` | 대화 목록 보기 |
| `/use <번호\|ID>` | 다른 대화로 전환 |
| `/rename <제목>` | 현재 대화 제목 변경 |
| `/delete [ID]` | 대화 삭제 |
| `/status` | 현재 세션·대화 상태 확인 |
| `/help` / `/exit` | 도움말 / 종료 |

### 대화 관리

```bash
adot list                       # 대화 목록 조회 (로그인: 서버 목록 / 익명: 로컬 최근 목록)
adot history [conversation_id]  # 대화 내역 조회 (생략 시 마지막 대화)
adot rename <conv_id> "새 제목"  # 대화 제목 변경
adot delete <conv_id>           # 대화 삭제
```

---

## 파일 첨부 · 이미지 저장 · 에이닷올 노트

### 파일/이미지 첨부 (`-f` / `--attach`)

지원 형식: `jpg`, `jpeg`, `png`, `pdf`, `doc`, `docx`, `hwp`, `hwpx` (로그인 세션 필요)

```bash
adot -f report.pdf "핵심 내용 3줄로 요약해줘"
adot -f a.png -f b.png "두 이미지 차이점을 알려줘"
```

### 생성 이미지 저장 & 드라이브 다운로드

```bash
# 생성된 이미지를 지정 폴더에 자동 저장
adot --save-images ./images "귀여운 고양이 일러스트 그려줘"

# 드라이브 파일 직접 다운로드
adot download <drive_file_id> -o ./output.png
```

### 에이닷올 노트 (`adot note`)

로그인 세션에서 회의록/노트를 조회하고 검색할 수 있습니다 (`--json` 지원):

```bash
adot note list [--page 0 --size 10]
adot note show <note_id>
adot note transcript <note_id>
adot note search "회의"
adot note folders
adot note quota
```

---

## 인증 및 세션 관리 (`adot auth`)

기본적으로 별도 로그인 없이 익명 세션으로 바로 동작합니다.

| 기능 | 익명 세션 (기본) | 로그인 세션 |
| --- | :---: | :---: |
| 텍스트 채팅 / 스트리밍 / 웹 검색 | O | O |
| OpenAI 호환 서버 (`adot serve`) | O | O |
| 파일·이미지 첨부 (`-f`, OpenAI 파일 파트) | X | O |
| 에이닷올 노트 (`adot note`) | X | O |
| 서버 대화 목록 동기화 / 개인화 메모리 | X | O |

### 로그인 계정 연동 방법

1. `adot auth login`을 실행해 브라우저에서 에이닷올에 로그인합니다.
2. 개발자 도구(`Network` 탭)에서 `/api/me` 요청을 우클릭 → **Copy as cURL** (macOS/Linux/Windows CMD 모두 지원).
3. 아래 명령으로 클립보드에서 쿠키를 자동 추출·등록합니다:

```bash
adot auth import-curl --clipboard
```

기타 인증 명령:
```bash
adot auth status                                              # 현재 세션 상태 확인
adot auth set-cookie 'SESSION=...; DEVICE_SERIAL_NUMBER=...'  # Cookie 헤더 직접 등록
adot auth logout                                              # 저장된 쿠키 초기화
```

---

## OpenAI 호환 로컬 API 서버 (`adot serve`)

로컬 HTTP 포트를 열어 OpenAI API 호환 클라이언트에서 에이닷올을 호출할 수 있습니다.

```bash
# 기본 실행 (http://127.0.0.1:8787/v1)
adot serve

# 호스트·포트·API 키 지정
adot serve --host 127.0.0.1 --port 8787 --api-key my-secret-key
```

### 지원 엔드포인트

- `GET /ui` — 내장 로컬 웹 대시보드 (세션 상태, 실시간 요청 로그, 테스트 채팅)
- `GET /health` (`HEAD /health`) — 헬스체크
- `GET /v1/models` — 모델 목록 (`adot-all`, `b2c_core_agent`, `b2c_call_agent`)
- `POST /v1/chat/completions` — 일반 응답, SSE 스트리밍(`stream_options.include_usage`), **Tool Calling (`tools` / `tool_choice`)**, **JSON Mode (`response_format`)**
- `POST /v1/responses` — OpenAI Responses API (일반/스트리밍 및 `previous_response_id` 대화 연결)

### 주요 특징

- **자동 멀티턴 세션 이어가기**: 표준 OpenAI 클라이언트처럼 매 요청에 전체 `messages` 히스토리를 보내면 서버가 이전 대화의 `conversation_id`를 자동 매칭해 같은 에이닷올 대화방에서 이어갑니다. (`X-Adot-Conversation-Id` 헤더로 직접 고정도 가능)
- **파일/이미지 첨부**: OpenAI `image_url`(base64 data URI), `file`/`input_file`(base64), 또는 요청 바디의 `"attachments": ["./report.pdf"]`를 자동 업로드합니다 (로그인 세션 필요).

### 호출 예시

```bash
# 일반 응답
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"adot-all","messages":[{"role":"user","content":"안녕! 한 줄로 인사해줘"}]}'

# 스트리밍 응답
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"adot-all","stream":true,"messages":[{"role":"user","content":"오늘 서울 날씨 어때?"}]}'

# Responses API
curl http://127.0.0.1:8787/v1/responses \
  -H "Content-Type: application/json" \
  -d '{"model":"adot-all","input":"3+4는?"}'
```

Python `openai` SDK:
```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="not-needed")
resp = client.chat.completions.create(
    model="adot-all",
    messages=[{"role": "user", "content": "안녕하세요!"}],
)
print(resp.choices[0].message.content)
```

---

## 내장 MCP 서버 (`adot mcp`)

표준 **Model Context Protocol (MCP) stdio 서버**를 내장하고 있어, Claude Desktop · Cursor · Codex · Antigravity 같은 AI 에이전트에서 에이닷올 검색과 노트를 툴로 바로 호출할 수 있습니다.

- 제공 툴: `adot_chat`, `adot_list_conversations`, `adot_get_history`, `adot_note_list`, `adot_note_search`, `adot_note_show`

MCP 클라이언트 설정 예시 (`mcp.json` / `claude_desktop_config.json`):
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

---

## 백그라운드 상시 실행 (`adot service`)

OS 기본 서비스 관리자로 `adot serve`를 백그라운드 상시 실행할 수 있습니다.

- **macOS**: `launchd` (`~/Library/LaunchAgents/com.adot-cli.serve.plist`)
- **Linux**: `systemd --user` (`~/.config/systemd/user/adot-serve.service`)
- **Windows**: 작업 스케줄러 (`AdotCLIServe`)

```bash
adot service install --port 8787   # 서비스 등록 및 즉시 시작 (부팅/로그인 시 자동 실행)
adot service status                # 실행 상태 및 PID 확인
adot service logs                  # 서버 로그 확인
adot service stop / start          # 중지 / 재시작
adot service uninstall             # 서비스 제거
```

---

## 자동 업데이트 (`adot update`)

```bash
adot update --check   # 최신 커밋 존재 여부만 확인
adot update           # git pull --ff-only 적용 (백그라운드 서비스 실행 중이면 자동 재시작)
adot update --force   # 로컬 변경 무시하고 원격 main으로 강제 동기화
```

대화형 REPL(`adot`) 실행 시 24시간마다 한 번 최신 업데이트를 확인해 알림을 표시합니다.

---

## 환경변수 및 저장 경로

| 환경변수 | 설명 |
| --- | --- |
| `ADOT_CONFIG_DIR` | 쿠키·상태·로그 저장 경로 직접 지정 |
| `ADOT_API_KEY` | `adot serve` Bearer 인증 키 |
| `ADOT_GITHUB_REPO` | 설치/업데이트 대상 GitHub 저장소 (기본: `hjun1052/adot-all-cli`) |
| `ADOT_BRANCH` | 설치/업데이트 대상 브랜치 (기본: `main`) |
| `ADOT_AUTO_UPDATE=1` | REPL 실행 시 새 버전 감지하면 자동 업데이트 적용 |
| `ADOT_NO_UPDATE_CHECK=1` | 자동 업데이트 확인 비활성화 |
| `NO_COLOR=1` | 터미널 ANSI 컬러 출력 비활성화 |

기본 설정 폴더(쿠키 및 상태 파일은 원자적으로 저장되며 POSIX에서는 `0600` 권한 적용):
- **macOS**: `~/.config/adot-cli`
- **Linux**: `$XDG_CONFIG_HOME/adot-cli` (기본 `~/.config/adot-cli`)
- **Windows**: `%APPDATA%\adot-cli`

---

## 테스트 실행

```bash
python3 -m unittest discover -s tests -v
```

## 면책 조항 (Disclaimer)

본 소프트웨어를 다운로드, 설치 또는 실행하는 경우 아래 내용에 모두 동의하는 것으로 간주합니다.

1. **비공식·개인 학습 목적**
   - 본 프로젝트는 개인적인 프로그래밍 및 프로토콜(HTTP/SSE, OpenAI 호환 API) 학습을 목적으로 작성된 비공식 오픈소스 프로젝트입니다.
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

> This project is an **unofficial, independent software created strictly for personal educational purposes** (learning HTTP/SSE streaming, cross-platform CLI design, and OpenAI-compatible proxy architecture). It is **not affiliated with, endorsed by, or sponsored by SK Telecom Co., Ltd. or A.ll (all.adot.ai)**. All trademarks belong to their respective owners.
>
> This software is provided **"AS IS"**, without warranty of any kind. Users are solely responsible for complying with the target service's Terms of Service and applicable laws. The author assumes **no liability** for any account restrictions, rate limiting, data loss, or damages arising from the use of this tool. Do not use this tool for commercial purposes, abuse, or high-volume automation. Upon a valid request from the rights holder, this repository will be promptly made private or removed.

## 라이선스

[MIT License](./LICENSE) © 2026 hjun1052
