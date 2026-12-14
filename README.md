# adot-all-cli

> **⚠️ 비공식 개인 학습 목적 프로젝트 안내**
> 본 프로젝트는 **개인적인 기술 학습**을 목적으로 제작된 비공식 프로젝트입니다.
> SK텔레콤(SKT) 및 에이닷올(A.ll)과 어떠한 제휴·승인·후원 관계도 없으며, 프로덕션·상업적·대량 자동화 용도로 제작되지 않았습니다. 사용 전 하단의 [면책 조항](#면책-조항-disclaimer)을 반드시 확인해 주세요.

SKT **에이닷올 (`https://all.adot.ai`)** 을 macOS, Linux, Windows 터미널에서 직접 사용하고, 로컬 **OpenAI 호환 API 서버**(`/v1/chat/completions`, `/v1/responses`)로도 띄울 수 있는 크로스 플랫폼 CLI 도구입니다.

- **Zero Dependencies**: 외부 패키지 없이 Python 3.9+ 표준 라이브러리만으로 동작
- **무로그인 즉시 사용**: 공식 익명 세션 자동 발급·유지 (원하면 브라우저 로그인 쿠키 연동 가능)
- **실시간 스트리밍 & 자동 복구**: SSE 스트리밍, `Last-Event-ID` 자동 재연결, 지수 백오프 재시도, `Ctrl+C`/연결 끊김 시 상위 스트림 자동 취소(`/cancel`)
- **OpenAI 호환 로컬 서버**: `openai` SDK, Open WebUI, Continue, Cursor, `curl` 등과 바로 연동

---

## 설치 (macOS / Linux / Windows)

### 1. GitHub 설치 스크립트 (권장 — Private 레포 지원)

`gh auth login` 상태이거나 `GH_TOKEN`(또는 `GITHUB_TOKEN`) 환경변수가 있으면 프라이빗 레포에서도 바로 설치됩니다.

**macOS / Linux:**
```bash
gh api repos/hjun1052/adot-all-cli/contents/scripts/install.sh -H "Accept: application/vnd.github.raw" | bash
```

**Windows (PowerShell):**
```powershell
gh api repos/hjun1052/adot-all-cli/contents/scripts/install.ps1 -H "Accept: application/vnd.github.raw" | Invoke-Expression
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

# 시스템 지침 지정 (-s / --system)
adot -s "영어로 한 문장만 답해줘" "안녕하세요"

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

- `GET /health` (`HEAD /health`) — 헬스체크
- `GET /v1/models` — 모델 목록 (`adot-all`, `b2c_core_agent`, `b2c_call_agent`)
- `POST /v1/chat/completions` — 일반 응답 및 SSE 스트리밍(`stream: true`, `stream_options.include_usage: true`)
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

- **비공식·개인 학습 목적**: 본 프로젝트는 개인적인 기술 학습을 목적으로 작성된 비공식 프로젝트이며, SK텔레콤(SK Telecom Co., Ltd.) 또는 에이닷올(A.ll) 공식 서비스와 무관합니다. 상표권 및 서비스에 대한 모든 권리는 각 권리자에게 있습니다.
- **무보증 (AS-IS)**: 본 소프트웨어는 "있는 그대로(AS-IS)" 제공되며, 상품성·특정 목적 적합성·지속적 동작 여부에 대해 명시적 또는 묵시적 어떠한 보증도 하지 않습니다.
- **서비스 변경에 따른 중단**: 공식 공개 API가 아닌 `all.adot.ai` 웹 클라이언트의 내부 엔드포인트를 기반으로 동작하므로, 서비스 측 정책·인증·API 구조 변경 시 사전 예고 없이 일부 또는 전체 기능이 작동하지 않을 수 있습니다.
- **사용자 책임**: 본 도구의 사용으로 인해 발생하는 모든 결과(서비스 이용약관 위반 여부, 계정 제한/정지, 레이트 리밋, 데이터 손실, 오작동 등)에 대한 책임은 전적으로 사용자 본인에게 있으며, 작성자는 어떠한 직·간접적 손해에 대해서도 책임을 지지 않습니다.
- **적절한 사용 권장**: 대량 요청·자동화 크롤링·어뷰징·상업적 재배포 용도로 사용하지 마시고, 개인적인 학습 범위 내에서 서비스 이용약관과 관련 법령을 준수해 사용해 주세요.
- **기능 제약**: 웹 전용 인터랙티브 카드(KTX 예매, 전화 대신 걸기, 공공 증명서 발급 등)는 텍스트 요약 및 선택지 표시까지만 지원합니다.

## 라이선스

[MIT License](./LICENSE) © 2026 hjun1052
