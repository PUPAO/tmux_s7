# 05. 실행·재부팅 복구 및 원격 배포 자동화

## 시도 1: 수동 `tmux` 실행 및 환경변수 export
- **방법:** 매번 Termux 접속 → `export DISCORD_TOKEN=...` → `python ~/bot.py`
- **결과:** 동작은 하나 폰 재부팅·코드 수정 때마다 반복 작업 발생
- **취소 이유:** 유지보수 피로도가 커서 자동화로 전환

## 시도 2: `.env` + `run_bot.sh` + `Termux:Boot` + 맥북 `deploy-s7`
- **방법:**
  - 환경변수 `.env` 영구 저장 (`chmod 600`)
  - `run_bot.sh`로 종료 시 2초 뒤 자동 재시작, `Termux:Boot`로 부팅 시 자동 실행
  - 양쪽 경로를 `~/project/tmux_s7/`로 통일, 맥북 `~/.ssh/config`에 `s7` 등록 및 `~/.zshrc`에 `deploy-s7` alias 추가
- **결과:** 성공 (맥북에서 `deploy-s7` 한 줄로 업로드·재시작·로그 확인 완료)
