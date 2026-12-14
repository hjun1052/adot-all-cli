# adot-cli

SKT **에이닷올 (`https://all.adot.ai`)** 을 macOS, Linux, Windows 터미널에서 바로 사용할 수 있는 크로스 플랫폼 CLI 및 OpenAI 호환 로컬 서버입니다.
외부 패키지 설치 없이 Python 3.9+ 표준 라이브러리만으로 동작합니다.

## 설치 (macOS / Linux / Windows)

### 1) GitHub 설치 스크립트 (권장 — Private 레포 지원)

`gh auth login` 상태이거나 `GH_TOKEN`(또는 `GITHUB_TOKEN`) 환경변수가 있으면 프라이빗 레포에서도 그대로 설치됩니다.

- **macOS / Linux**:
```bash
gh api repos/hjun1052/adot-cli/contents/scripts/install.sh -H "Accept: application/vnd.github.raw" | bash
# 또는 클론 후 직접 실행:
./scripts/install.sh
```

- **Windows (PowerShell)**:
```powershell
gh api repos/hjun1052/adot-cli/contents/scripts/install.ps1 -H "Accept: application/vnd.github.raw" | Invoke-Expression
# 또는 클론 후 직접 실행:
.\scripts\install.ps1
```

### 2) Python 패키지 설치 (`pip` / `pipx` / `uv`)

```bash
pip install -e .
# 또는 pipx / uv 사용 시:
# pipx install .
# uv tool install .
```

설치 없이 바로 실행하려면:
- macOS / Linux: `./bin/adot` 또는 `python3 -m adot_cli`
- Windows (PowerShell / CMD): `.\bin\adot.cmd` 또는 `python -m adot_cli`

## 자동 업데이트 (`adot update`)

```bash
adot update --check   # 최신 커밋 존재 여부만 확인
adot update           # git pull --ff-only 적용 (백그라운드 서비스 실행 중이면 자동 재시작)
adot update --force   # 로컬 변경 무시하고 원격 main으로 강제 동기화
```

- 대화형 REPL(`adot`) 실행 시 24시간마다 한 번 최신 업데이트를 자동 확인해 알림을 표시합니다.
- 환경변수:
  - `ADOT_AUTO_UPDATE=1`: 새 버전 감지 시 자동 업데이트 적용
  - `ADOT_NO_UPDATE_CHECK=1`: 자동 업데이트 확인 비활성화

## 주요 기능

- **별도 로그인 없이 바로 사용**: `all.adot.ai`의 공식 익명 세션(`/login?type=anonymous`)을 자동으로 발급·유지합니다.
- **로그인 계정 연동 지원**: 브라우저 쿠키를 등록하면 파일 첨부, 에이닷올 노트, 서버 대화 목록 동기화까지 모두 사용할 수 있습니다.
- **실시간 스트리밍 & 자동 재연결**: SSE(`block.delta`) 스트리밍, 진행 상태 표시, 중간 끊김 시 `Last-Event-ID` 자동 재연결, `Ctrl+C` 즉시 중단(`/cancel`)을 지원합니다.
- **파일/이미지 첨부 및 생성 이미지 저장**: `-f/--attach`, `--save-images`, `adot download`
- **인터랙티브 카드 요약 출력**: 웹 전용 카드(`action_panel` 등)의 제목·설명·선택지를 텍스트로 요약 출력합니다.
- **에이닷올 노트 조회/검색**: `adot note list / show / transcript / search / folders / quota`

## 사용법

```bash
# 대화형 REPL 모드 (/new, /attach, /download, /history, /list, /use, /rename, /delete, /status, /exit)
adot

# 단발성 질문 (시스템 지침 지정 가능)
adot "오늘 서울 날씨 어때?"
adot -s "영어로 한 문장만 답해줘" "안녕하세요"

# 직전 대화 이어서 질문 (-c / --continue)
adot -c "그럼 내일은?"

# 파일/이미지 첨부 (jpg, jpeg, png, pdf, doc, docx, hwp, hwpx — 로그인 필요)
adot -f report.pdf "핵심 내용 3줄로 요약해줘"
adot -f a.png -f b.png "두 이미지 차이점 알려줘"

# 생성된 이미지 자동 저장
adot --save-images ./images "귀여운 고양이 일러스트 그려줘"

# 드라이브 파일 직접 다운로드
adot download <drive_file_id> -o ./out.png

# 표준입력(stdin) 파이프 연동
cat README.md | adot "3줄로 요약해줘"

# JSON 출력 (스크립트 연동용)
adot --json "2 + 3은?"

# 대화 목록 및 내역 조회
adot list
adot history
adot rename <conversation_id> "새 제목"
adot delete <conversation_id>

# 에이닷올 노트 (로그인 필요)
adot note list
adot note show <note_id>
adot note transcript <note_id>
adot note search "회의"
adot note folders
adot note quota
```

## OpenAI 호환 로컬 API 서버 (`adot serve`)

로컬 포트를 열어 `OpenAI SDK`, `curl`, `Continue`, `Open WebUI` 등 OpenAI 호환 클라이언트에서 바로 에이닷올을 호출할 수 있습니다.

```bash
# 기본 실행 (http://127.0.0.1:8787/v1)
adot serve

# 포트 및 API 키 지정
adot serve --host 127.0.0.1 --port 8787 --api-key my-secret-key
```

호출 예시 (`curl`):
```bash
# 모델 목록
curl http://127.0.0.1:8787/v1/models

# 일반 응답
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"adot-all","messages":[{"role":"user","content":"안녕! 한 줄로 인사해줘"}]}'

# 스트리밍 응답
curl -N http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"adot-all","stream":true,"messages":[{"role":"user","content":"오늘 서울 날씨 어때?"}]}'

# 이미지/파일 첨부 (로그인 세션 필요: OpenAI image_url/file 파트 또는 attachments 배열 지원)
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"adot-all","attachments":["./report.pdf"],"messages":[{"role":"user","content":"요약해줘"}]}'

# OpenAI Responses API (/v1/responses — stream 및 previous_response_id 지원)
curl http://127.0.0.1:8787/v1/responses \
  -H "Content-Type: application/json" \
  -d '{"model":"adot-all","input":"안녕! 한 줄로 인사해줘"}'
```

- **자동 세션 이어가기**: 표준 OpenAI 클라이언트처럼 매 요청에 전체 `messages` 히스토리를 보내면 서버가 이전 대화의 `conversation_id`를 자동으로 매칭해 같은 `all.adot.ai` 대화방에서 계속 이어갑니다 (`X-Adot-Conversation-Id` 헤더로 직접 지정할 수도 있습니다).

Python `openai` SDK 예시:
```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="not-needed")
resp = client.chat.completions.create(
    model="adot-all",
    messages=[{"role": "user", "content": "안녕하세요!"}],
)
print(resp.choices[0].message.content)
```

## 백그라운드 상시 실행 (`adot service`)

- **macOS**: `launchd` (`~/Library/LaunchAgents/com.adot-cli.serve.plist`)
- **Linux**: `systemd --user` (`~/.config/systemd/user/adot-serve.service`)
- **Windows**: 작업 스케줄러 (`AdotCLIServe`)

```bash
adot service install --port 8787   # 백그라운드 서비스 등록 및 즉시 시작
adot service status                # 실행 상태 확인
adot service logs                  # 서버 로그 확인
adot service stop / start          # 중지 / 재시작
adot service uninstall             # 서비스 제거
```

## 인증 / 세션 관리

```bash
adot auth status                       # 현재 세션 상태 확인
adot auth login                        # 로그인 안내 및 브라우저 열기
adot auth import-curl --clipboard      # 브라우저 'Copy as cURL' 클립보드에서 쿠키 자동 등록
adot auth set-cookie 'SESSION=...; DEVICE_SERIAL_NUMBER=...'
adot auth logout                       # 세션 초기화 (쿠키 삭제)
```

쿠키와 최근 대화 상태는 OS별 설정 폴더(`macOS`: `~/.config/adot-cli`, `Linux`: `$XDG_CONFIG_HOME/adot-cli`, `Windows`: `%APPDATA%\adot-cli`, 또는 `ADOT_CONFIG_DIR`)에 원자적(atomic)으로 저장됩니다.
