# Security Policy

## 민감 정보 취급 주의

- 로그인 세션 쿠키(`SESSION`, `DEVICE_SERIAL_NUMBER`)가 저장되는 `cookies.txt`와 `state.json`은 **절대 Git 저장소에 커밋하거나 외부에 공유하지 마세요.**
- `adot serve`를 기본값(`127.0.0.1`) 외의 네트워크 인터페이스(`0.0.0.0`)에 바인딩할 때는 반드시 `--api-key`(또는 `ADOT_API_KEY`)를 설정해 무단 접근을 차단하세요.
- `adot auth import-curl` 또는 `set-cookie`로 등록한 쿠키는 로컬 설정 폴더에만 저장되며(`POSIX 0600`), 외부 서버로 전송되지 않습니다.

## 보안 취약점 제보

보안 관련 문제를 발견하신 경우 공개 이슈에 민감 정보(쿠키, 토큰, 개인 계정 정보 등)를 올리지 마시고, GitHub Private Security Advisory(또는 저장소 관리자에게 비공개 연락)를 통해 제보해 주세요.
