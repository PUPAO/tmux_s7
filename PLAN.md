# S7 홈서버 유튜브·숲 자동 아카이빙 기획서

## 1. 개요 및 목적
- **목적:** 유휴 갤럭시 S7을 저전력 홈서버로 활용해, 외부에서 Discord 명령어로 영상을 백업
- **원칙:** 서버 유지비 0원, 로컬 저장공간(22GB) 점유 최소화, 본인에게만 알림 표시

## 2. 시스템 아키텍처
![시스템 아키텍처](./images/architecture.png)
<!-- 캡처/다이어그램 삽입: Discord ↔ S7(Termux) ↔ Google Drive -->

## 3. 핵심 기능 (요약)
| 기능 | 동작 | 비고 |
|---|---|---|
| `/moniter` 수신 | `url`, `mode(vod/live)` 입력받아 처리 | `ephemeral=True`로 본인에게만 표시 |
| 영상 추출·변환 | `yt-dlp` + `deno` (YouTube/SOOP) | vod: `.mp4`, live: `.mkv` |
| 업로드·정리 | `rclone move`로 `gdrive:video_archive` 전송 | 업로드 즉시 로컬 파일 삭제 |
| 상시 가동 | `run_bot.sh` + `tmux` + `Termux:Boot` | 오류 종료·재부팅 시 자동 복구 |
| 원격 배포 | 맥북에서 `deploy-s7` alias 실행 | `scp` 업로드 → 프로세스 재시작 → 로그 확인 |

## 4. 트러블슈팅 요약
- **YouTube `403 Forbidden`:** JS 런타임 부재 → `deno` 설치 및 `--remote-components ejs:github` 적용
- **Google OAuth 게시 막힘:** 로고 대신 필수 항목 저장 및 테스트 사용자 등록으로 우회
- **응답 공개 문제:** `channel.send` 제거 → `ephemeral=True` (15분 초과 시 DM 폴백)

## 5. 디렉터리 및 운영
- **경로:** 맥북·S7 모두 `~/project/tmux_s7/` (`bot.py`, `run_bot.sh`, `.env`, `bot.log`, `bot.pid`)
- **제어:** `deploy-s7` (배포), `ssh s7 'tail -f ~/project/tmux_s7/bot.log'` (로그)
