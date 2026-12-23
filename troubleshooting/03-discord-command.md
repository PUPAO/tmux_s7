# 03. Discord 명령어 수신 방식 (/moniter)

## 시도 1: 일반 채팅 URL 감지 (`on_message`)
- **방법:** 채널에 올린 텍스트에서 정규식으로 URL만 추출해 다운로드
- **결과:** 성공했으나 `/mode`·`/moniter` 같은 슬래시 명령어 미지원 및 모드(`vod`/`live`) 분기 불가
- **취소 이유:** 기존에 만들어 둔 `/moniter` 명령어 규격에 맞추기 위해 폐기

## 시도 2: `app_commands` 기반 `/moniter` 슬래시 명령어
- **방법:** `discord.py` `CommandTree`에 `/moniter(url, mode)` 등록 (`DISCORD_GUILD_ID`로 즉시 동기화)
- **결과:** 성공 (자동완성 및 `vod`/`live` 분기 정상 동작)
