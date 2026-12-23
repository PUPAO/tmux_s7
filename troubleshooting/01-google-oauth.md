# 01. Google OAuth 앱 게시 및 rclone 토큰 인증

## 시도 1: 프로덕션 앱 게시 시도
- **방법:** Google Auth 플랫폼에서 로고 없이 바로 `앱 게시` 클릭
- **결과:** 실패 ("브랜딩 페이지에서 구성을 완료해야 합니다" 경고로 잠김)
- **취소/우회 이유:** 개인용 앱이라 로고 업로드 시 불필요한 검수 대상이 됨. **테스트 중** 상태 유지 + **테스트 사용자에 본인 Gmail 추가**로 우회 (7일 만료 시 `rclone config reconnect gdrive:`로 갱신)

## 시도 2: Termux에서 rclone 토큰 직접 입력
- **방법:** `config_token>` 프롬프트에 `rclone lsd gdrive:` 입력
- **결과:** 실패 (`invalid character 'r' looking for beginning of value`)
- **원인/해결:** 명령어를 넣은 오입력. `Use web browser...`에서 `n` 선택 → 맥북에서 `rclone authorize "drive" "..."` 실행 후 발급된 `{...}` JSON 전체만 붙여넣기로 해결
