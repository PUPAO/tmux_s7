import asyncio
import os
import re
from pathlib import Path

import discord

TOKEN = os.environ.get("DISCORD_TOKEN")
if not TOKEN:
    raise SystemExit("DISCORD_TOKEN 환경변수가 없습니다.")

GUILD_ID = os.environ.get("DISCORD_GUILD_ID")
ADMIN_ID = os.environ.get("DISCORD_ADMIN_ID")
REMOTE = "gdrive:video_archive"
BASE_DIR = Path.home() / "downloads"

SEGMENT_SECONDS = 3600
WAIT_POLL_SECONDS = 60
MAX_WAIT_SECONDS = 24 * 3600
STATUS_INTERVAL_SEC = 20
SQ_CATCHUP_CONCURRENCY = 4
MIN_FREE_WAIT_BYTES = int(1.5 * 1024**3)
MIN_FREE_STOP_BYTES = int(0.8 * 1024**3)
EDGE_STATUS_CHECK_SEC = 30
EDGE_IDLE_MAX_SEC = 180

URL_RE = re.compile(
    r'https?://[^\s<>"]*(?:youtube\.com|youtu\.be|sooplive\.co\.kr|sooplive\.com|afreecatv\.com)[^\s<>"]*'
)
YOUTUBE_RE = re.compile(r"(?:youtube\.com|youtu\.be)")

lock = asyncio.Lock()
active_job: dict | None = None

intents = discord.Intents.default()
intents.message_content = True
