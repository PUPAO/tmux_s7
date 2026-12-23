# 06. `live_start` 제약, S7 용량 주의사항, `os.killpg` 전환 이유

## 1. `live_start` 모드와 `--live-from-start` 제약
- **배경:** 기존 `live` 모드(`yt-dlp -g` + `ffmpeg -f segment`)는 접속 시점의 슬라이딩 윈도우만 받아 이미 지나간 방송 구간을 소급 저장할 수 없음.
- **해결:** 유튜브 라이브 처음부터 받기 위해 `yt-dlp --live-from-start`를 직접 실행하는 `live_start` 모드 추가.
- **제약 사항:**
  - **유튜브 전용:** `YOUTUBE_RE` 검사로 숲(SOOP) 등 타 플랫폼은 차단.
  - **DVR 의존:** 채널이 되감기(DVR)를 꺼두었으면 과거 구간 수신 불가.
  - **보존 한도:** 유튜브 DVR 특성상 보통 최대 최근 약 12시간까지만 소급 가능.
  - **중간 분할 불가:** `ffmpeg -f segment`를 거치지 않고 방송 종료 시점까지 단일 다운로드 후 `.mkv`로 병합·업로드.

## 2. S7 저장공간 용량 주의사항
- **원인:** `live_start`는 1시간마다 올려 지우는 `live` 모드와 달리, **방송 전체가 끝나고 `rclone move`가 완료될 때까지** 로컬(`~/downloads/<stamp>/`)에 영상·음성 `.part` 파일과 병합 `.mkv`가 모두 남음.
- **예상 사용량:** 1080p 기준 시간당 약 1.5~3GB (병합 시 임시 여유 공간 추가 필요).
- **대응:**
  - 실행 전 `ssh s7 'df -h ~'`로 S7 여유 공간 확인.
  - `bot.py`에서 30초마다 수신 용량(`dir_size`)과 여유 공간(`shutil.disk_usage`)을 표시하도록 적용.
  - 장시간 방송이거나 용량이 부족하면 화질을 낮추거나(`height<=720`), 현재 시점부터 분할 업로드하는 `live` 모드 사용.

| 모드 | 지난 구간 저장 | 분할 업로드·삭제 | S7 용량 부담 |
| :--- | :--- | :--- | :--- |
| `live` | 불가 | 가능 (1시간 단위) | 낮음 |
| `live_start` | 가능 (DVR 범위 내) | 불가 (종료 후 일괄) | 높음 (전체+병합) |

## 3. `pkill` 대신 `os.killpg`를 사용한 이유
- **문제:** Termux 환경에서 `pkill -f "ffmpeg.*<영상ID>"` 실행 시 긴 명령줄 매칭이 제대로 걸리지 않아 `ffmpeg` 프로세스가 살아남고, `yt-dlp`만 종료하면 자식 `ffmpeg`가 고아 프로세스로 남아 CPU·용량을 계속 점유함.
- **해결:**
  - `asyncio.create_subprocess_exec(..., start_new_session=True)`로 작업마다 독립 프로세스 그룹 생성.
  - `/cancel` 시 `os.killpg(os.getpgid(proc.pid), signal.SIGTERM)`으로 문자열 매칭 없이 부모(`yt-dlp`)와 자식(`ffmpeg`) 트리를 한 번에 종료.
  - `asyncio.Event`(`done_event`)로 `finally`의 `shutil.rmtree` 정리까지 끝난 뒤 `"취소가 완료되었습니다."` 후속 알림 전송.
