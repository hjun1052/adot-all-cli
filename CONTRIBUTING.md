# Contributing

기여에 관심을 가져 주셔서 감사합니다. 본 프로젝트는 **Python 3.9+ 표준 라이브러리만 사용(Zero Dependencies)** 하는 원칙을 유지합니다.

## 개발 환경 및 테스트

```bash
# 단위 테스트 실행 (외부 네트워크 호출 없음)
python3 -m unittest discover -s tests -v

# 셸 설치 스크립트 문법 검사 (macOS/Linux)
bash -n scripts/install.sh
```

## PR 가이드라인

- 외부 서드파티 패키지 의존성을 추가하지 마세요.
- macOS, Linux, Windows 모두에서 동작하도록 플랫폼별 경로·인코딩(UTF-8)·줄바꿈 처리를 고려해 주세요.
- 새로운 기능이나 버그 수정에는 `tests/`에 단위 테스트를 함께 추가해 주세요.
- 실제 세션 쿠키, 토큰, 개인정보가 코드나 테스트에 포함되지 않도록 확인해 주세요.
