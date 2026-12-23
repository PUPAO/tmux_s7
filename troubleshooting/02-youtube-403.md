# 02. YouTube 다운로드 403 Forbidden

## 시도 1: yt-dlp 기본 실행
- **방법:** JavaScript 런타임 없이 `yt-dlp`로 YouTube 링크 다운로드
- **결과:** 실패 (`No supported JavaScript runtime could be found`, `HTTP Error 403: Forbidden`)
- **원인:** YouTube 추출 시 JS 챌린지 해제가 필수로 변경됨

## 시도 2: deno 설치 및 remote-components 설정
- **방법:** Termux에 `deno` 설치 후 `~/.config/yt-dlp/config`에 `--remote-components ejs:github` 추가
- **결과:** 성공 (1080p `.mp4`/`.webm` 정상 병합, 약 17 MiB/s)
- **비고:** `nodejs-lts` 대체안은 `deno`가 정상 동작해 사용하지 않음
